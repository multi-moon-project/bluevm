# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Read-only domain-artifact inventory for hardware-coherence development.

This module parses supplied domain XML. It does not open a connection,
read host files, invoke guest tools, or change a virtual machine. Findings
are measurement directions, not evidence that Windows or an application
will accept the VM. See docs/TEKNIK-DESKTOP.md, milestones T0-A/T0-B.
"""

import hashlib
import re
from collections import Counter
from xml.etree import ElementTree as ET

AUDIT_SCHEMA_VERSION = 1
CONFIDENCE_CONFIG_ONLY = "configuration-observed"

_REDACTED_UUID = "[redacted-uuid]"
_REDACTED_MAC = "[redacted-mac]"
_UUID = re.compile(r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b", re.I)
_MAC = re.compile(r"\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b", re.I)
_SENSITIVE = re.compile(
    r"(?:^|_)(?:serial|path|file|dev|wwn|wwid|uri|rombar|romfile|password|secret)$",
    re.I,
)


def redact_text(value):
    """Redact identifiers, not human-readable hardware model names."""
    value = _UUID.sub(_REDACTED_UUID, str(value))
    return _MAC.sub("[redacted-mac]", value)


def redact(value):
    """Make a JSON-compatible report safe to export by default.

    Key context distinguishes meaningful models (QEMU USB, a virtio NIC)
    from user-owned serials and paths. Addresses stay available for the
    reviewer's hardware discussion and can be redacted again by a caller.
    """
    if isinstance(value, ArtifactFinding):
        value = {
            key: child for key, child in value.__dict__.items() if not key.startswith("_")
        }
    if isinstance(value, dict):
        result = {}
        for key, child in value.items():
            if _SENSITIVE.search(str(key)):
                child = "[redacted]"
            else:
                child = redact(child)
            result[key] = child
        return result
    if isinstance(value, (tuple, list)):
        return [redact(child) for child in value]
    if isinstance(value, str):
        return redact_text(value)
    if value is None or isinstance(value, (int, float, bool)):
        return value
    raise TypeError("Unsupported artifact-export value: %s" % type(value))


def storage_signature(observation):
    """Exportable comparison signature containing semantic storage fields."""
    return (
        observation.get("bus"),
        observation.get("driver_name"),
        observation.get("source_kind"),
    )


class ArtifactFinding:
    """A named configuration surface, not a pass/fail compatibility claim."""

    def __init__(self, surface, observation, measurement, severity, present):
        self.surface = surface
        self.observation = observation
        self.expected = "Measure on approved hardware before choosing a configuration change."
        self.control = "domain-library-configuration"
        self.reproducer = measurement
        self.severity = severity
        self.confidence = CONFIDENCE_CONFIG_ONLY
        self.before = {
            "present": bool(present),
            "confidence": CONFIDENCE_CONFIG_ONLY,
            "statement": "Observed in supplied domain XML."
            if present
            else "Not present in supplied domain XML.",
        }
        self.after = {
            "present": None,
            "confidence": "not-measured",
            "statement": "No post-change guest measurements have been collected.",
        }

    @property
    def comparison_signature(self):
        if self.surface.startswith("passthrough."):
            return self.surface
        if self.surface.startswith("storage."):
            return storage_signature(self.observation)
        # The declaration (CPU mode, Hyper-V flags, bus model, and so on)
        # is safe comparison material and does not include a whole XML file.
        return repr(redact(self.observation))

    def __repr__(self):
        return "<ArtifactFinding %s present=%s>" % (self.surface, self.before["present"])


class DomainArtifactAudit:
    """Comparable inventory for one input domain document."""

    def __init__(self, finding_id, findings):
        self.finding_id = finding_id
        self.findings = tuple(sorted(findings, key=lambda finding: finding.surface))

    @property
    def by_surface(self):
        return {finding.surface: finding for finding in self.findings}

    def __len__(self):
        return len(self.findings)

    def counts(self):
        return dict(
            Counter(finding.severity for finding in self.findings if finding.before["present"])
        )

    def compare(self, after):
        """Surface-by-surface comparison, useful before guest measurement."""
        if not isinstance(after, DomainArtifactAudit):
            raise TypeError("Domain audit comparison requires another DomainArtifactAudit.")
        changed = []
        comparisons = []
        for finding in self.findings:
            other = after.by_surface.get(finding.surface)
            same = (
                other is not None
                and finding.before["present"] == other.before["present"]
                and finding.comparison_signature == other.comparison_signature
            )
            if not same:
                changed.append(finding.surface)
            comparisons.append(
                {
                    "surface": finding.surface,
                    "before": finding.before,
                    "after_changed": not same,
                    "confidence": CONFIDENCE_CONFIG_ONLY,
                }
            )
        return {
            "changed_surfaces": changed,
            "unchanged_count": len(self) - len(changed),
            "comparison": comparisons,
        }


def _pci_address(hostdev):
    address = hostdev.find("./source/address")
    if address is None:
        return None
    values = []
    try:
        for field, maximum in (("domain", 0xFFFFFFFF), ("bus", 0xFF), ("slot", 31), ("function", 7)):
            text = address.get(field)
            if text is None:
                return None
            value = int(text, 0)
            if not 0 <= value <= maximum:
                return None
            values.append(value)
    except ValueError:
        return None
    return "%04x:%02x:%02x.%x" % tuple(values)


def _cpu_finding(root):
    cpu = root.find("./cpu")
    if cpu is None:
        observation = {"declared": False}
    else:
        topology = cpu.find("topology")
        observation = {
            "declared": True,
            "mode": cpu.get("mode"),
            "topology": None if topology is None else dict(topology.attrib),
            "feature_names": sorted(
                feature.get("name") for feature in cpu.findall("feature") if feature.get("name")
            ),
        }
    return ArtifactFinding(
        "cpu-model-topology",
        observation,
        "Compare CPUID cache/topology/frequency and CPU instruction-set behavior with native Windows.",
        "needs-measurement",
        cpu is not None,
    )


def _hypervisor_findings(root):
    findings = []
    for name in ("kvm", "hyperv"):
        declared = root.find("./features/" + name)
        features = {}
        if declared is not None:
            features = {child.tag: child.attrib for child in declared}
        findings.append(
            ArtifactFinding(
                "hypervisor-" + name,
                {"declared": declared is not None, "features": features},
                "Read CPUID hypervisor leaves and feature behavior before and after an explicit option change.",
                "needs-measurement",
                declared is not None,
            )
        )
    return findings


def _storage_findings(root):
    findings = []
    for index, disk in enumerate(root.findall("./devices/disk"), 1):
        target = disk.find("target")
        driver = disk.find("driver")
        observation = {
            "device": disk.get("device"),
            "bus": None if target is None else target.get("bus"),
            "target": None if target is None else target.get("dev"),
            "driver_name": None if driver is None else driver.get("name"),
            "source_kind": "not-declared",
        }
        for source in disk.findall("source"):
            for kind in ("file", "dev", "name", "volume", "pool"):
                if source.get(kind):
                    observation[kind if kind == "dev" else "source_" + kind] = source.get(kind)
                    observation["source_kind"] = kind
        findings.append(
            ArtifactFinding(
                "storage.%d" % index,
                observation,
                "Compare storage model/cache/flush/TRIM/queue behavior and native driver evidence. Guard every host boot device before passthrough.",
                "declared-installation-media"
                if observation["device"] == "cdrom"
                else "needs-measurement",
                True,
            )
        )
    if not findings:
        findings.append(
            ArtifactFinding(
                "storage.absent",
                {"declared": False},
                "No final storage is declared in this input. Storage guest measurement is not-tested.",
                "declared-installation-media",
                False,
            )
        )
    return findings


def _passthrough_findings(root):
    findings = []
    for index, hostdev in enumerate(root.findall("./devices/hostdev"), 1):
        pci = _pci_address(hostdev)
        findings.append(
            ArtifactFinding(
                "passthrough.%s" % (pci or index),
                {"bus": hostdev.get("type"), "pci_address": pci, "managed": hostdev.get("managed")},
                "Measure hardware/ROM/multifunction layout, IOMMU ownership, host resource release, and recovery separately.",
                "declared-passthrough",
                True,
            )
        )
    return findings


# label, declaration category, XML selector
_DECLARATIONS = (
    ("display-service", "transport", "./devices/graphics"),
    ("display-virtual", "device-model", "./devices/video/model"),
    ("audio-virtual", "device-model", "./devices/sound"),
    ("network-virtual", "device-model", "./devices/interface/model"),
    ("usb-controller", "bus-device", "./devices/controller[@type='usb']"),
    ("input-virtual", "device-model", "./devices/input"),
    ("redirection-service", "transport", "./devices/redirdev"),
    ("shared-memory-device", "device-model", "./devices/shmem"),
    ("virtual-rng", "entropy-device", "./devices/rng"),
    ("management-bluevm-profile", "libvirt-management-only", "./metadata"),
    ("firmware-secure-boot-feature", "domain-fw-control", "./os/firmware/feature[@name='secure-boot']"),
    ("tpm-hardware-or-emulator", "security-state-not-inferred", "./devices/tpm"),
)


def _declared_findings(root):
    findings = []
    for label, category, xpath in _DECLARATIONS:
        emitted = root.find(xpath) is not None
        findings.append(
            ArtifactFinding(
                label,
                {"declared": emitted, "category": category},
                "Compare guest device/driver inventory with the declared purpose; absence here is not proof of guest absence.",
                "needs-measurement",
                emitted,
            )
        )
    firmware_tags = ("sysinfo", "os/loader", "os/nvram")
    firmware = {tag: root.find(tag) is not None for tag in firmware_tags}
    findings.append(
        ArtifactFinding(
            "firmware-declared-table-sources",
            firmware,
            "Collect SMBIOS/ACPI tables, OVMF hash, Secure Boot, TPM attestation, and VBS on a fresh-stable guest.",
            "needs-measurement",
            any(firmware.values()),
        )
    )
    return findings


def audit_domain_xml(xml):
    """Parse literal domain XML; explicitly refuse paths or connection objects."""
    if isinstance(xml, bytes):
        try:
            text = xml.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("Domain XML must be valid UTF-8 text.") from exc
    elif isinstance(xml, str):
        text = xml
    else:
        raise TypeError("audit_domain_xml expects literal XML text, not a path or connection.")
    if not text.lstrip().startswith("<"):
        raise TypeError("audit_domain_xml expects literal XML text, not a path or connection.")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValueError("Domain XML is malformed: %s" % exc) from exc
    if root.tag != "domain":
        raise ValueError("Artifact audit requires a libvirt <domain> document.")
    material = ET.tostring(root, encoding="utf-8")
    finding_id = "domain-a-%s" % hashlib.sha256(material).hexdigest()[:16]
    findings = (
        [_cpu_finding(root)]
        + _hypervisor_findings(root)
        + _declared_findings(root)
        + _storage_findings(root)
        + _passthrough_findings(root)
    )
    return DomainArtifactAudit(finding_id, findings)


def make_report(before, after=None):
    """Structured report with stable keys and synthetic config-only evidence."""
    if not isinstance(before, DomainArtifactAudit):
        raise TypeError("Artifact report requires a DomainArtifactAudit.")
    return {
        "schema_version": AUDIT_SCHEMA_VERSION,
        "audit_id": before.finding_id,
        "kind": "domain-artifact-audit",
        "confidence": CONFIDENCE_CONFIG_ONLY,
        "application_verdict": "not-tested",
        "host_mutations_performed": False,
        "guest_channels_used": False,
        "finding_count": len(before),
        "present_counts": before.counts(),
        "declared_findings": list(before.findings),
        "present_findings": [
            finding for finding in before.findings if finding.before["present"]
        ],
        "comparison": before.compare(after) if after is not None else None,
    }


def report_text(report):
    """Text rendering redacts the structured report; raw XML is never echoed."""
    safe_report = redact(report)
    lines = [
        "blueVM domain artifact audit",
        "Observation only; application compatibility: not tested.",
        "%d declared surfaces; %s observed by category."
        % (
            safe_report["finding_count"],
            ", ".join("%s=%d" % pair for pair in sorted(safe_report["present_counts"].items()))
            or "none",
        ),
    ]
    for finding in safe_report["declared_findings"]:
        state = "observed" if finding.before["present"] else "absent"
        lines.append("- [%s] %s: %s" % (finding.severity, finding.surface, state))
    return "\n".join(lines) + "\n"
