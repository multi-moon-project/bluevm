# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Tests of virtinst/bluevm/provisioning.py (Phase 3, slice W1): the setup
record, the checklist, the start gate and the lifecycle actions. Only
libvirt test-driver connections (bluevm-wizard.xml) and fake host trees
under tmp_path are used; static fixture domains are never changed.
"""

import dataclasses
import io
import logging
import os
import re
import stat
import subprocess
import sys
import types
import xml.etree.ElementTree as ET

import libvirt
import pytest

from tests import bluevm_fakes as fakes
from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from tests.bluevm_testutil import (
    COMPAREDIR,
    EXISTING_DISK,
    FORBIDDEN_TEXT,
    FORBIDDEN_XPATHS,
    IMAGES,
    OTHER_ISO,
    SHARED_DISK,
    STATIC_UUIDS,
    VARIANT_MAIN,
    VARIANT_NONQEMU,
    VARIANT_REMOTE,
    VARIANT_SESSION,
    VIRTIO_WIN_ISO,
    WINDOWS_ISO,
    FailingDomain,
    FakeHostTree,
    RecordingDomain,
    RecordingHostFS,
    counting,
    forbid_real_access,
    libvirt_error,
    reference_options,
    state_snapshot,
    wizard_conn,
    wizard_uri,
)
from tests.bluevm_testutil import xml_backend_fixture  # noqa: F401  # pylint: disable=unused-import

from virtinst import DeviceDisk, Guest, StoragePool, StorageVolume
from virtinst.bluevm import hooks, hostcheck, provisioning, qemuhook
from virtinst.bluevm.detect import PCIAddress, read_pci_devices
from virtinst.bluevm.hostcheck import (
    STATUS_ERROR,
    STATUS_INFO,
    STATUS_OK,
    STATUS_WARNING,
    CheckResult,
)
from virtinst.bluevm.hostfs import HostFS
from virtinst.bluevm.profile import BLUEVM_XMLNS, build_guest, parse_guest
from virtinst.bluevm.provisioning import (
    ACTION_CONSOLE,
    ACTION_FINALIZE,
    ACTION_FORCE_OFF,
    ACTION_RESET_RECORD,
    ACTION_RESTORE_DISPLAY,
    ACTION_START,
    ACTION_START_OVER,
    CHANGE_REMOVE_CDROM,
    CHANGE_VIDEO_NONE,
    CHECK_HOOK,
    DISPLAY_DIRECT,
    DISPLAY_LG,
    KIND_ACTION,
    KIND_CONFIRM,
    KIND_REPORT,
    KIND_RESULT,
    MAX_BUILD_CHARS,
    MAX_ERROR_CHARS,
    PROVISIONING_PREFIX,
    PROVISIONING_XMLNS,
    RECORD_INVALID,
    RECORD_MISMATCH,
    RECORD_NONE,
    RECORD_OK,
    RECORD_TOO_NEW,
    RECORD_VERSION,
    REPORT_OFF,
    REPORT_ON,
    REPORT_UNKNOWN,
    RESULT_FAIL,
    RESULT_PASS,
    RESULT_SKIP,
    ROLE_VIRTIO_WIN,
    ROLE_WINDOWS,
    SETUP_VIDEO_VGA,
    STAGE_DISPLAY,
    STAGE_DONE,
    STAGE_DRIVERS,
    STAGE_FINALIZE,
    STAGE_INSTALL,
    STAGE_TESTING,
    STAGES,
    STATE_CRASHED,
    STATE_PAUSED,
    STATE_RUNNING,
    STATE_SHUTOFF,
    STATE_STOPPING,
    STATE_SUSPENDED,
    STEP_FINALIZE,
    STEP_RESTORE_DISPLAY,
    STEP_START_INSTALL,
    STEP_WINDOWS_INSTALLED,
    UNDEFINE_FULL,
    UNDEFINE_PLAIN,
    UNDEFINE_REDUCED,
    VALUE_DONE,
    AccessFix,
    AccessProblem,
    ActionError,
    CreatedVolume,
    FinalizationPlan,
    GateChanged,
    GateItem,
    HugepageStatus,
    InstallMedia,
    NotBlueVMError,
    ProvisioningRecord,
    RecordError,
    RecordTooNew,
    StartGate,
    access_fix_lines,
    adopt_record,
    apply_finalization,
    apply_plan,
    boot_vga_state,
    console_confirmation,
    describe_finalization,
    device_keys,
    discard_vm,
    display_mode,
    domain_state,
    evaluate,
    evaluate_start_gate,
    final_options,
    finalize_confirmation,
    force_off,
    force_off_confirmation,
    gpu_handoff_text,
    has_emulated_display,
    hook_reason,
    hostdev_address,
    hugepage_status,
    is_finalized,
    list_setup_vms,
    meminfo_value_kib,
    new_record,
    plan_finalization,
    read_record,
    read_record_state,
    readiness_items,
    record_from_domain_xml,
    record_from_xml,
    record_to_xml,
    relevant_results,
    require_bluevm_domain,
    reset_record,
    reset_record_confirmation,
    restore_display_confirmation,
    restore_setup_display,
    stage_title,
    start_confirmation,
    start_over_allowed,
    start_over_confirmation,
    start_paths_unguarded,
    start_vm,
    step_definitions,
    update_record,
    write_record,
)

NOW = "2026-12-21T10:00:00Z"
LATER = "2026-12-21T11:00:00Z"
PREDICTABLE_UUID = "00000000-1111-2222-3333-444444444444"
OTHER_UUID = "b1e0a000-0000-4000-8000-0000000000ff"
COPY_UUID = "b1e0a000-0000-4000-8000-0000000000a1"
COPY_UUID_2 = "b1e0a000-0000-4000-8000-0000000000a2"
COPY_UUID_3 = "b1e0a000-0000-4000-8000-0000000000a3"
BASE_DISK = IMAGES + "base.qcow2"
NVRAM_PATH = "/bluevm-nvram/win11-nvidia_VARS.fd"
# A VM whose name contains the one of _define_vm()
OTHER_VM = "win11-nvidia-2"
GPU = "0000:01:00.0"
GPU_AUDIO = "0000:01:00.1"
IGPU = "0000:0a:00.0"
IGPU_AUDIO = "0000:0a:00.1"
NVME = "0000:02:00.0"
USB = "0000:05:00.0"
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_NO_VIDEO = '<model type="none"/>'

_INACTIVE = libvirt.VIR_DOMAIN_XML_INACTIVE
_SECURE = libvirt.VIR_DOMAIN_XML_INACTIVE | libvirt.VIR_DOMAIN_XML_SECURE
_ELEMENT = libvirt.VIR_DOMAIN_METADATA_ELEMENT
_CONFIG = libvirt.VIR_DOMAIN_AFFECT_CONFIG
_LIVE = libvirt.VIR_DOMAIN_AFFECT_LIVE
_ANSWERS = {
    KIND_ACTION: VALUE_DONE,
    KIND_CONFIRM: VALUE_DONE,
    KIND_REPORT: REPORT_ON,
    KIND_RESULT: RESULT_PASS,
}


@pytest.fixture(autouse=True)
def _forbid_real_access_fixture(monkeypatch):
    """T-09: no test reaches upstream's real path access check or fix"""
    forbid_real_access(monkeypatch)


###########
# Helpers #
###########


def _replace_once(text, old, new):
    assert text.count(old) == 1, old
    return text.replace(old, new)


def _no_host_checks(_conn, **_kwargs):
    return []


def _kind(step_id):
    for mode in (DISPLAY_LG, DISPLAY_DIRECT):
        for definition in step_definitions(mode):
            if definition.step_id == step_id:
                return definition.kind
    raise KeyError(step_id)


# What start_over_confirmation() says where Start Over is allowed, and where
# it is not; neither claims that no Windows data is lost (RV-4)
_NOT_SHOWN = (
    "The setup steps do not show that Windows is installed. If it is, what Windows keeps "
    "there is lost too, for example the TPM keys of BitLocker and Windows Hello."
)
_MAY_BE_INSTALLED = (
    "If Windows is installed in this VM, what Windows keeps there is lost too, for example "
    "the TPM keys of BitLocker and Windows Hello."
)


def _assert_start_over_text(guest, record, expected):
    """The confirmation has ``expected``, not the other sentence, and promises nothing"""
    text = _all_text(start_over_confirmation(guest, record))
    assert expected in text
    assert (_NOT_SHOWN in text) + (_MAY_BE_INSTALLED in text) == 1
    assert "its firmware variables (NVRAM) and its TPM state" in text
    for claim in ("not installed yet", "no Windows data"):
        assert claim not in text


def _answered(record, step_ids):
    """``record`` with each step answered as working"""
    for step_id in step_ids:
        record = record.with_step(step_id, _ANSWERS[_kind(step_id)], NOW)
    return record


def _steps_before(stage, mode=DISPLAY_LG):
    """The step ids of the stages before ``stage`` in ``mode``, without finalize"""
    limit = STAGES.index(stage) if stage in STAGES else len(STAGES)
    return [
        definition.step_id
        for definition in step_definitions(mode)
        if STAGES.index(definition.stage) < limit and definition.step_id != STEP_FINALIZE
    ]


def _step(view, step_id):
    for stage in view.stages:
        for step in stage.steps:
            if step.definition.step_id == step_id:
                return step
    raise KeyError(step_id)


def _item(items, check_id):
    found = [item for item in items if item.check_id == check_id]
    assert len(found) == 1, (check_id, [item.check_id for item in items])
    return found[0]


def _install_xml(conn, looking_glass=True, **overrides):
    return build_guest(conn, reference_options(looking_glass, **overrides)).get_xml()


def _install_guest(conn, looking_glass=True):
    """(guest, record) of the reference install build, parsed and not defined"""
    options = reference_options(looking_glass)
    guest = parse_guest(conn, build_guest(conn, options).get_xml())
    return guest, new_record(guest, options, now=NOW)


def _finalize(guest, record):
    apply_plan(guest, plan_finalization(guest, record))
    return guest


def _created(conn, path):
    vol = conn.storageVolLookupByPath(path)
    return CreatedVolume(vol.storagePoolLookupByVolume().name(), vol.name(), vol.key(), path)


def _volume_exists(conn, path):
    try:
        conn.storageVolLookupByPath(path)
    except libvirt.libvirtError:
        return False
    return True


def _gone(conn, uuid):
    try:
        conn.lookupByUUIDString(uuid)
    except libvirt.libvirtError as e:
        return e.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN
    return False


def _record_text(dom, flags=_CONFIG):
    return dom.metadata(_ELEMENT, PROVISIONING_XMLNS, flags)


def _plant_record(dom, record):
    """Store ``record`` without blueVM's checks, as another client could"""
    dom.setMetadata(
        _ELEMENT, record_to_xml(record), PROVISIONING_PREFIX, PROVISIONING_XMLNS, _CONFIG
    )


class _VM:
    """A runtime blueVM VM on a test connection, with its options and record"""

    def __init__(self, conn, dom, options, record):
        self.conn = conn
        self.dom = dom
        self.options = options
        self.record = record

    @property
    def uuid(self):
        return self.dom.UUIDString()

    def guest(self):
        return parse_guest(self.conn, self.dom.XMLDesc(_INACTIVE))

    def secure_xml(self):
        return self.dom.XMLDesc(_SECURE)

    def read(self):
        return read_record(self.conn, self.dom)

    def view(self):
        dom = self.conn.lookupByUUIDString(self.uuid)
        state, active = domain_state(dom)
        record, record_state = read_record_state(self.conn, dom)
        guest = parse_guest(self.conn, dom.XMLDesc(_INACTIVE))
        return evaluate(guest, record, state, active, record_state=record_state)


def _define_vm(
    conn,
    looking_glass=True,
    *,
    record=True,
    uuid=None,
    steps=(),
    edit=None,
    created_volume=None,
    **overrides,
):
    """
    Define the reference build (on the main URI: as the test driver stores
    it) and write a new record with ``steps`` answered.
    """
    options = reference_options(looking_glass, **overrides)
    guest = build_guest(conn, options)
    if uuid:
        guest.uuid = uuid
    xml = guest.get_xml()
    if edit:
        xml = edit(xml)
    dom = conn.defineXML(xml)
    written = None
    if record:
        stored = parse_guest(conn, dom.XMLDesc(_INACTIVE))
        written = _answered(new_record(stored, options, created_volume, now=NOW), steps)
        written = write_record(conn, dom, written, now=NOW)
    return _VM(conn, dom, options, written)


def _copy_static(conn, name, new_name, new_uuid):
    """A runtime copy of a static fixture domain, which stays unchanged"""
    xml = conn.lookupByName(name).XMLDesc(_SECURE)
    xml = _replace_once(xml, "<name>%s</name>" % name, "<name>%s</name>" % new_name)
    xml = _replace_once(xml, "<uuid>%s</uuid>" % STATIC_UUIDS[name], "<uuid>%s</uuid>" % new_uuid)
    return conn.defineXML(xml)


def _checker(closed=None, asked=None):
    """
    A stand-in for DeviceDisk.check_path_search: ``closed`` maps a path to
    the folders that QEMU cannot search, and ``asked`` gets every path
    """

    def check(_conn, path):
        if asked is not None:
            asked.append(path)
        return types.SimpleNamespace(user="qemu", uid=107, fixlist=(closed or {}).get(path, []))

    return check


def _hostdev_xml(address, managed=True):
    pci = PCIAddress.from_string(address)
    return (
        "<hostdev mode='subsystem' type='pci' managed='%s'><source>"
        "<address domain='0x%04x' bus='0x%02x' slot='0x%02x' function='0x%x'/>"
        "</source></hostdev>"
        % ("yes" if managed else "no", pci.domain, pci.bus, pci.slot, pci.function)
    )


def _mini_guest(conn, devices="", hugepages=False, memory_kib=4194304, marker=True):
    """A small parsed guest with ``devices`` (XML text), for readiness checks"""
    metadata = ""
    if marker:
        metadata = "<metadata><bluevm:vm xmlns:bluevm='%s' version='1'/></metadata>" % BLUEVM_XMLNS
    backing = "<memoryBacking><hugepages/></memoryBacking>" if hugepages else ""
    xml = (
        "<domain type='kvm'><name>mini</name><uuid>%s</uuid>%s"
        "<memory unit='KiB'>%d</memory>%s"
        "<os><type arch='x86_64' machine='q35'>hvm</type></os>"
        "<devices>%s</devices></domain>" % (OTHER_UUID, metadata, memory_kib, backing, devices)
    )
    return parse_guest(conn, xml)


def _strip_marker(xml):
    stripped = re.sub(r"\s*<bluevm:vm [^>]*/>", "", xml)
    assert stripped != xml
    return stripped


def _strip_record(xml):
    stripped = re.sub(
        r"\s*<bluevmprov:provisioning .*?</bluevmprov:provisioning>", "", xml, flags=re.S
    )
    assert stripped != xml
    return stripped


def _change_sound(xml):
    changed = re.sub(r"<sound model=(['\"])ich9\1", r"<sound model=\1ac97\1", xml)
    assert changed != xml
    return changed


def _with_password(xml):
    changed = re.sub(
        r"<graphics type=(['\"])spice\1", r"<graphics type=\1spice\1 passwd=\1s3cret\1", xml
    )
    assert changed != xml
    return changed


def _with_nvram(xml):
    return _replace_once(xml, "</os>", "  <nvram>%s</nvram>\n  </os>" % NVRAM_PATH)


def _with_managed(guest, managed):
    """
    ``guest`` with the managed attribute of every hostdev set explicitly,
    so a test does not depend on what the profile writes (O-W17, W0)
    """
    assert guest.devices.hostdev
    for hostdev in guest.devices.hostdev:
        hostdev.managed = managed
    return guest


def _without_element(xml, tag):
    changed = re.sub(r"\s*<%s .*?</%s>" % (tag, tag), "", xml, flags=re.S)
    assert changed != xml
    return changed


def _without_hostdevs(xml):
    return _without_element(xml, "hostdev")


def _without_tpm(xml):
    return _without_element(xml, "tpm")


def _plant_text(dom, text):
    """Store the record text ``text`` without any check, as another client could"""
    dom.setMetadata(_ELEMENT, text, PROVISIONING_PREFIX, PROVISIONING_XMLNS, _CONFIG)


def _tamper_define(monkeypatch, conn, edit):
    """
    conn.defineXML applies ``edit`` to the first XML it defines only, as a
    buggy libvirt could. Returns the list of the XML texts it defined.
    """
    original = conn.defineXML
    defined = []

    def define(xml):
        if not defined:
            xml = edit(xml)
        defined.append(xml)
        return original(xml)

    monkeypatch.setattr(conn, "defineXML", define)
    return defined


class _ScriptedDomain(RecordingDomain):
    """
    A RecordingDomain whose XMLDesc() passes the text through
    ``xml_edit(call_number, xml)``, and whose isActive() returns the
    values of ``active`` in turn before it asks libvirt.
    """

    def __init__(self, dom, xml_edit=None, active=()):
        RecordingDomain.__init__(self, dom)
        self.xml_calls = 0
        self.xml_edit = xml_edit
        self.active = list(active)

    def XMLDesc(self, flags=0):
        self.xml_calls += 1
        xml = self.dom.XMLDesc(flags)
        if self.xml_edit:
            xml = self.xml_edit(self.xml_calls, xml)
        return xml

    def isActive(self):
        if self.active:
            return self.active.pop(0)
        return self.dom.isActive()


class _FailsAfterDefine(RecordingDomain):
    """
    A RecordingDomain whose ``method`` raises a libvirtError once a define
    happened (``defined`` is not empty): the post-check's read-back fails.
    """

    def __init__(self, dom, defined, method):
        RecordingDomain.__init__(self, dom)
        self.defined = defined
        self.method = method

    def __getattr__(self, name):
        call = RecordingDomain.__getattr__(self, name)
        if name != self.method:
            return call

        def fail_after_define(*args):
            if self.defined:
                raise libvirt_error(message="synthetic read failure")
            return call(*args)

        return fail_after_define


class _Untouchable:
    """A domain that fails the test on any use"""

    def __getattr__(self, name):
        pytest.fail("the domain was used: %s" % name)


class _StartsOnUndefine(RecordingDomain):
    """Another client starts the VM right before each undefineFlags() (SAF-06)"""

    def __getattr__(self, name):
        call = RecordingDomain.__getattr__(self, name)
        if name != "undefineFlags":
            return call

        def start_then_undefine(*args):
            if not self.dom.isActive():
                self.dom.create()
            return call(*args)

        return start_then_undefine


class _NameTakenOnUndefine(RecordingDomain):
    """Another client defines a VM of the same name right after the undefine"""

    def __init__(self, dom, conn, other_xml):
        RecordingDomain.__init__(self, dom)
        self.other_conn = conn
        self.other_xml = other_xml

    def __getattr__(self, name):
        call = RecordingDomain.__getattr__(self, name)
        if name not in ("undefineFlags", "undefine"):
            return call

        def undefine_then_define(*args):
            result = call(*args)
            self.other_conn.defineXML(self.other_xml)
            return result

        return undefine_then_define


class _FailsAfterUndefine(RecordingDomain):
    """
    Lists the libvirt calls after the undefine in ``calls_after``, and lets
    the call ``number`` of them raise an error. ``patch`` undoes it.
    """

    _CLASSES = (
        libvirt.virConnect,
        libvirt.virDomain,
        libvirt.virStoragePool,
        libvirt.virStorageVol,
    )

    def __init__(self, dom, patch, number):
        RecordingDomain.__init__(self, dom)
        self.patch = patch
        self.number = number
        self.calls_after = []

    def __getattr__(self, name):
        call = RecordingDomain.__getattr__(self, name)
        if name != "undefineFlags":
            return call

        def undefine_then_count(*args):
            result = call(*args)
            for cls in self._CLASSES:
                for method, original in list(vars(cls).items()):
                    if callable(original) and not method.startswith("_"):
                        self.patch.setattr(cls, method, self._counted(method, original))
            return result

        return undefine_then_count

    def _counted(self, method, original):
        def counted(*args, **kwargs):
            self.calls_after.append(method)
            if len(self.calls_after) == self.number:
                raise libvirt_error()
            return original(*args, **kwargs)

        return counted


##########
# Record #
##########

_VALID_RECORD = (
    '<provisioning version="1" uuid="b1e0a000-0000-4000-8000-000000000011" '
    'created="2026-12-21T09:00:00Z" updated="2026-12-21T09:40:00Z">'
    '<install setup-video="vga">'
    '<media role="windows" bus="sata" target="sda" source="/i/Win11.iso"/>'
    '<media role="virtio-win" bus="sata" target="sdb" source="/i/virtio-win.iso"/>'
    "</install>"
    '<created-volume pool="default" name="win.qcow2" key="/i/win.qcow2" path="/i/win.qcow2"/>'
    '<access-fix dir="/home/user" user="qemu"/>'
    '<step id="start-install" value="done" at="2026-12-21T09:01:00Z"/>'
    '<step id="tpm" value="on" at="2026-12-21T09:02:00Z" build="26100.2605"/>'
    '<error action="start" at="2026-12-21T09:03:00Z">QEMU failed</error>'
    "</provisioning>"
)
_EXTRA_STEP = '<step id="boot-from-dvd" value="%s" at="2026-12-21T09:04:00Z"%s/>'
_LATER_STEP = '<step id="later" value="Not Done" at="2026-12-21T09:06:00Z"/>'
_END = "</provisioning>"

# (id, [(old, new), ...]) applied to _VALID_RECORD
_INVALID_RECORDS = [
    ("wrong-root", [("<provisioning ", "<record "), (_END, "</record>")]),
    ("no-version", [('version="1" ', "")]),
    ("zero-version", [('version="1"', 'version="0"')]),
    ("text-version", [('version="1"', 'version="one"')]),
    ("padded-version", [('version="1"', 'version="01"')]),
    ("no-uuid", [('uuid="b1e0a000-0000-4000-8000-000000000011" ', "")]),
    ("bad-uuid", [('uuid="b1e0a000', 'uuid="B1E0A000')]),
    ("short-uuid", [('uuid="b1e0a000-0000-4000-8000-000000000011"', 'uuid="b1e0a000"')]),
    ("bad-time", [('created="2026-12-21T09:00:00Z"', 'created="2026-13-21T09:00:00Z"')]),
    ("unknown-element", [(_END, "<checkpoint/>" + _END)]),
    ("unknown-attribute", [("<provisioning ", '<provisioning owner="x" ')]),
    ("unknown-media-attribute", [('<media role="windows"', '<media boot="1" role="windows"')]),
    ("media-text", [('source="/i/Win11.iso"/>', 'source="/i/Win11.iso">x</media>')]),
    ("media-child", [('source="/i/Win11.iso"/>', 'source="/i/Win11.iso"><x/></media>')]),
    ("adopted-no", [("<provisioning ", '<provisioning adopted="no" ')]),
    ("text-in-root", [("<install ", "text<install ")]),
    ("second-install", [(_END, '<install setup-video="vga"/>' + _END)]),
    ("malformed", [(_END, "</provisioning")]),
    ("doctype", [("<provisioning ", '<!DOCTYPE provisioning [<!ENTITY a "b">]><provisioning ')]),
    ("setup-video-qxl", [('setup-video="vga"', 'setup-video="qxl"')]),
    ("role-other", [('role="virtio-win"', 'role="other"')]),
    ("second-windows", [('role="virtio-win"', 'role="windows"')]),
    ("bus-virtio", [('bus="sata" target="sda"', 'bus="virtio" target="sda"')]),
    ("target-vda", [('target="sda"', 'target="vda"')]),
    ("same-target", [('target="sdb"', 'target="sda"')]),
    ("source-tab", [('source="/i/Win11.iso"', 'source="/i/Win11&#9;.iso"')]),
    ("source-c1-control", [('source="/i/Win11.iso"', 'source="/i/Win11&#x85;.iso"')]),
    ("relative-volume-path", [('path="/i/win.qcow2"', 'path="i/win.qcow2"')]),
    ("volume-name-slash", [('name="win.qcow2"', 'name="a/win.qcow2"')]),
    ("relative-access-dir", [('dir="/home/user"', 'dir="home/user"')]),
    ("user-root-semicolon", [('user="qemu"', 'user="root;x"')]),
    ("duplicate-step", [(_END, '<step id="tpm" value="off" at="2026-12-21T09:05:00Z"/>' + _END)]),
    ("report-maybe", [('value="on"', 'value="maybe"')]),
    ("confirm-on", [(_END, _EXTRA_STEP % ("on", "") + _END)]),
    ("confirm-build", [(_END, _EXTRA_STEP % ("done", ' build="26100"') + _END)]),
    ("unknown-step-value", [(_END, _LATER_STEP + _END)]),
    ("step-content", [('build="26100.2605"/>', 'build="26100.2605">x</step>')]),
    ("error-action", [('action="start"', 'action="explode"')]),
    ("error-too-long", [("QEMU failed", "x" * (MAX_ERROR_CHARS + 1))]),
    ("error-child", [("QEMU failed", "<b>QEMU</b>")]),
]


def _variant(changes):
    text = _VALID_RECORD
    for old, new in changes:
        text = _replace_once(text, old, new)
    return text


def _full_record():
    record = ProvisioningRecord(
        version=RECORD_VERSION,
        uuid=PREDICTABLE_UUID,
        created=NOW,
        updated=LATER,
        setup_video=SETUP_VIDEO_VGA,
        media=[
            InstallMedia(ROLE_WINDOWS, "sata", "sda", WINDOWS_ISO),
            InstallMedia(ROLE_VIRTIO_WIN, "sata", "sdb", VIRTIO_WIN_ISO),
        ],
        created_volume=CreatedVolume("default", "win11.qcow2", "/k/win11.qcow2", "/v/win11.qcow2"),
        access_fixes=[AccessFix("/home/user", "qemu"), AccessFix("/home/user/My ISOs", "qemu")],
        adopted=True,
    )
    record = record.with_step("test-gpu", RESULT_FAIL, LATER)
    record = record.with_step("secure-boot", REPORT_ON, NOW, build="26100.2605")
    record = record.with_step(STEP_START_INSTALL, VALUE_DONE, NOW)
    record = record.with_step("future-step", "later", NOW)
    record = record.with_step("boot-from-dvd", VALUE_DONE, NOW, build="ignored")
    record = record.with_step(STEP_RESTORE_DISPLAY, VALUE_DONE, LATER)
    return record.with_error(ACTION_START, 'QEMU said <no> & "stop"', LATER)


def test_bluevm_provisioning_record_round_trip():
    record = _full_record()
    text = record_to_xml(record)
    assert record_from_xml(text) == record
    # setMetadata() adds the prefix and the namespace itself
    assert "bluevmprov" not in text
    assert "xmlns" not in text
    assert PROVISIONING_XMLNS not in text

    # A fixed order: attributes and elements as written, steps in catalogue
    # order with restore-display after them and unknown ids last
    root = ET.fromstring(text)
    assert list(root.attrib) == ["version", "uuid", "created", "updated", "adopted"]
    assert [child.tag for child in root] == (
        ["install", "created-volume", "access-fix", "access-fix"] + ["step"] * 6 + ["error"]
    )
    assert [step.get("id") for step in root.findall("step")] == [
        STEP_START_INSTALL,
        "boot-from-dvd",
        "secure-boot",
        "test-gpu",
        STEP_RESTORE_DISPLAY,
        "future-step",
    ]
    reordered = dataclasses.replace(record, steps=dict(reversed(list(record.steps.items()))))
    assert record_to_xml(reordered) == text
    assert record_to_xml(record_from_xml(text)) == text

    # build is kept on report steps only; the error text is escaped
    assert record.step("secure-boot").build == "26100.2605"
    assert record.step("boot-from-dvd").build is None
    assert "&lt;no&gt; &amp;" in text
    assert record_from_xml(text).last_error.text == 'QEMU said <no> & "stop"'

    # A record without the optional parts
    small = ProvisioningRecord(RECORD_VERSION, PREDICTABLE_UUID, NOW, NOW)
    assert record_to_xml(small) == (
        '<provisioning version="1" uuid="%s" created="%s" updated="%s" />'
        % (PREDICTABLE_UUID, NOW, NOW)
    )
    assert record_from_xml(record_to_xml(small)) == small


def test_bluevm_provisioning_record_text_limits():
    record = ProvisioningRecord(RECORD_VERSION, PREDICTABLE_UUID, NOW, NOW)
    text = "line1\nline2\x00\x85\u2028" + "x" * (MAX_ERROR_CHARS + 50)
    error = record.with_error(ACTION_FINALIZE, text, LATER).last_error
    assert error.at == LATER
    assert len(error.text) == MAX_ERROR_CHARS
    assert error.text.endswith("\u2026")
    assert error.text.startswith("line1 line2")
    assert not re.search(r"[\x00-\x1f\x7f-\x9f]", error.text)

    build = record.with_step("tpm", REPORT_ON, NOW, build="\t" + "9" * 100).step("tpm").build
    assert len(build) == MAX_BUILD_CHARS
    assert build.endswith("\u2026")
    assert not build.startswith("\t")

    cut = record.with_error(ACTION_START, text, NOW).with_step("tpm", REPORT_ON, NOW, build=build)
    assert record_from_xml(record_to_xml(cut)) == cut

    # Values that do not fit
    for step_id, value in (("tpm", "maybe"), ("boot-from-dvd", REPORT_ON), ("Bad Id", "done")):
        with pytest.raises(RecordError):
            record.with_step(step_id, value, NOW)
    with pytest.raises(RecordError):
        record.with_error("explode", "text", NOW)
    with pytest.raises(ValueError):
        record.with_step("tpm", REPORT_ON, "yesterday")

    # Copies: the original record does not change
    changed = record.with_step("tpm", REPORT_OFF, NOW).with_error(ACTION_START, "x", NOW)
    assert record.steps == {}
    assert record.last_error is None
    assert changed.without_step("tpm").without_error() == record


@pytest.mark.parametrize(
    "changes",
    [pytest.param(changes, id=case) for case, changes in _INVALID_RECORDS],
)
def test_bluevm_provisioning_record_invalid(changes):
    assert record_from_xml(_VALID_RECORD).uuid == STATIC_UUIDS["win11-recorded"]
    with pytest.raises(RecordError):
        record_from_xml(_variant(changes))


def test_bluevm_provisioning_record_invalid_fields():
    """record_to_xml() and write paths validate a record built in memory"""
    good = record_from_xml(_VALID_RECORD)
    bad = [
        dataclasses.replace(good, version=0),
        dataclasses.replace(good, version=True),
        dataclasses.replace(good, uuid="not-a-uuid"),
        dataclasses.replace(good, updated="2026-12-21 10:00"),
        dataclasses.replace(good, adopted="yes"),
        dataclasses.replace(good, setup_video="qxl"),
        dataclasses.replace(good, media=[InstallMedia(ROLE_WINDOWS, "sata", "sda", "")]),
        dataclasses.replace(good, created_volume=CreatedVolume("", "a", "k", "/p")),
        dataclasses.replace(good, access_fixes=[AccessFix("/home/user", "Qemu")]),
    ]
    for record in bad:
        with pytest.raises(RecordError):
            record_to_xml(record)
    with pytest.raises(RecordError):
        record_from_xml(None)
    assert record_from_domain_xml("<domain><metadata/></domain>") is None
    # Two records in one domain are not a record
    prefixed = _VALID_RECORD.replace(
        "<provisioning ", '<p:provisioning xmlns:p="%s" ' % PROVISIONING_XMLNS
    ).replace(_END, "</p:provisioning>")
    with pytest.raises(RecordError):
        record_from_domain_xml("<domain><metadata>%s%s</metadata></domain>" % (prefixed, prefixed))
    one = record_from_domain_xml("<domain><metadata>%s</metadata></domain>" % prefixed)
    assert one == good


def test_bluevm_provisioning_unknown_step_kept():
    """T-20: a step id from a newer blueVM survives a rewrite"""
    conn = wizard_conn()
    vm = _define_vm(conn)
    future = vm.record.with_step("future-step", "later", NOW)
    _plant_record(vm.dom, future)
    # The checklist ignores it: it does not imply the first start
    view = vm.view()
    assert not _step(view, STEP_START_INSTALL).done
    assert view.current_stage == STAGE_INSTALL

    update_record(conn, vm.dom, lambda record: _answered(record, ["boot-from-dvd"]), now=LATER)
    stored = vm.read()
    assert stored.step("future-step").value == "later"
    assert stored.step("boot-from-dvd").value == VALUE_DONE
    assert '<step id="future-step" value="later"' in _record_text(vm.dom)


def test_bluevm_provisioning_record_too_new():
    with pytest.raises(RecordTooNew):
        record_from_xml(_VALID_RECORD.replace('version="1"', 'version="%d"' % (RECORD_VERSION + 1)))

    conn = wizard_conn()
    dom = conn.lookupByName("win11-futurerecord")
    with pytest.raises(RecordTooNew):
        read_record(conn, dom)
    assert read_record_state(conn, dom) == (None, RECORD_TOO_NEW)

    vm = _define_vm(conn)
    wrapped = RecordingDomain(vm.dom)
    for version in (RECORD_VERSION + 1, RECORD_VERSION + 2):
        with pytest.raises(RecordError):
            write_record(conn, wrapped, dataclasses.replace(vm.record, version=version), now=LATER)
    assert not wrapped.calls
    assert vm.read() == vm.record


def _migrate_1_to_2(root):
    root.set("version", "2")
    return root


def test_bluevm_provisioning_record_migration(monkeypatch):
    conn = wizard_conn()
    vm = _define_vm(conn)
    monkeypatch.setattr(provisioning, "RECORD_VERSION", 2)
    monkeypatch.setattr(provisioning, "_MIGRATIONS", {1: _migrate_1_to_2})

    # A v1 record reads as v2, and the read writes nothing
    wrapped = RecordingDomain(vm.dom)
    record = read_record(conn, wrapped)
    assert record.version == 2
    assert record.steps == vm.record.steps
    assert not wrapped.calls
    assert ET.fromstring(_record_text(vm.dom)).get("version") == "1"

    # The next write stores v2, and new records are v2
    write_record(conn, vm.dom, _answered(record, ["boot-from-dvd"]), now=LATER)
    assert ET.fromstring(_record_text(vm.dom)).get("version") == "2"
    assert vm.read().step("boot-from-dvd").value == VALUE_DONE
    assert new_record(vm.guest(), vm.options, now=NOW).version == 2
    assert adopt_record(vm.guest(), now=NOW).version == 2
    with pytest.raises(RecordError):
        write_record(conn, vm.dom, dataclasses.replace(record, version=1), now=LATER)

    # A missing link in the chain
    monkeypatch.setattr(provisioning, "RECORD_VERSION", 3)
    for read in (lambda: read_record(conn, vm.dom), lambda: record_from_xml(_VALID_RECORD)):
        with pytest.raises(RecordError) as error:
            read()
        assert not isinstance(error.value, RecordTooNew)

    # A migration that returns no record element
    monkeypatch.setattr(provisioning, "RECORD_VERSION", 2)
    monkeypatch.setattr(provisioning, "_MIGRATIONS", {1: lambda root: ET.Element("other")})
    with pytest.raises(RecordError):
        record_from_xml(_VALID_RECORD)

    # A result that is a valid v2 record in all but its root element, and
    # results with the wrong version: unchanged, or one step too far
    def renamed(root):
        root = _migrate_1_to_2(root)
        root.tag = "other"
        return root

    def too_far(root):
        root.set("version", "3")
        return root

    for migrate in (renamed, lambda root: root, too_far):
        monkeypatch.setattr(provisioning, "_MIGRATIONS", {1: migrate})
        with pytest.raises(RecordError) as error:
            record_from_xml(_VALID_RECORD)
        assert "migration result" in str(error.value)


#########
# Store #
#########


def test_bluevm_provisioning_store_shutoff():
    conn = wizard_conn()
    vm = _define_vm(conn, record=False)
    marker = vm.dom.metadata(_ELEMENT, BLUEVM_XMLNS, _CONFIG)
    # A missing record (libvirt's code 80)
    assert read_record(conn, vm.dom) is None
    assert read_record_state(conn, vm.dom) == (None, RECORD_NONE)

    record = new_record(vm.guest(), vm.options, now=NOW)
    wrapped = RecordingDomain(vm.dom)
    written = write_record(conn, wrapped, record, now=LATER)
    assert written is record
    assert record.created == NOW
    assert record.updated == LATER
    assert wrapped.calls == [
        (
            "setMetadata",
            _ELEMENT,
            record_to_xml(record),
            PROVISIONING_PREFIX,
            PROVISIONING_XMLNS,
            _CONFIG,
        )
    ]
    assert read_record(conn, vm.dom) == record
    assert read_record_state(conn, vm.dom) == (record, RECORD_OK)
    assert vm.dom.metadata(_ELEMENT, BLUEVM_XMLNS, _CONFIG) == marker
    assert "<bluevmprov:provisioning " in vm.dom.XMLDesc(_INACTIVE)


def test_bluevm_provisioning_store_running():
    conn = wizard_conn()
    vm = _define_vm(conn)
    vm.dom.create()
    changed = _answered(vm.record, [STEP_START_INSTALL])
    wrapped = RecordingDomain(vm.dom)
    write_record(conn, wrapped, changed, now=LATER)
    assert wrapped.calls[0][-1] == _CONFIG | _LIVE
    assert read_record(conn, vm.dom) == changed
    assert record_from_xml(_record_text(vm.dom, _LIVE)) == changed

    # The persistent configuration counts, not the current one: a record
    # another client wrote only into the running VM is not read
    live_only = _answered(changed, ["boot-from-dvd", "storage-driver"])
    vm.dom.setMetadata(
        _ELEMENT, record_to_xml(live_only), PROVISIONING_PREFIX, PROVISIONING_XMLNS, _LIVE
    )
    assert record_from_xml(_record_text(vm.dom, _LIVE)) == live_only
    assert read_record(conn, vm.dom) == changed
    assert read_record_state(conn, vm.dom) == (changed, RECORD_OK)

    # update_record() reads the stored record again
    update_record(conn, vm.dom, lambda record: _answered(record, ["boot-from-dvd"]), now=LATER)
    assert sorted(vm.read().steps) == ["boot-from-dvd", STEP_START_INSTALL]


def test_bluevm_provisioning_update_without_record():
    conn = wizard_conn()
    vm = _define_vm(conn, record=False)
    wrapped = RecordingDomain(vm.dom)
    with pytest.raises(RecordError):
        update_record(conn, wrapped, lambda record: record, now=LATER)
    assert not wrapped.calls


@pytest.mark.usefixtures("xml_backend")
def test_bluevm_provisioning_store_upstream_redefine():
    """virt-manager's XML editor and blueVM's own parser keep the record"""
    conn = wizard_conn()
    vm = _define_vm(conn, steps=[STEP_START_INSTALL])
    conn.defineXML(Guest(conn, parsexml=vm.secure_xml()).get_xml())
    assert vm.read() == vm.record
    conn.defineXML(parse_guest(conn, vm.secure_xml()).get_xml())
    assert vm.read() == vm.record
    assert record_from_domain_xml(vm.dom.XMLDesc(_INACTIVE)) == vm.record


def test_bluevm_provisioning_record_from_domain_xml():
    conn = wizard_conn()
    for name in ("win11-recorded", "win11-norecord", "win11-mismatch"):
        dom = conn.lookupByName(name)
        assert record_from_domain_xml(dom.XMLDesc(_INACTIVE)) == read_record(conn, dom)
    for name, error in (("win11-badrecord", RecordError), ("win11-futurerecord", RecordTooNew)):
        xml = conn.lookupByName(name).XMLDesc(_INACTIVE)
        with pytest.raises(error):
            record_from_domain_xml(xml)

    record = read_record(conn, conn.lookupByName("win11-recorded"))
    assert record.uuid == STATIC_UUIDS["win11-recorded"]
    assert record.setup_video == SETUP_VIDEO_VGA
    assert record.media == [
        InstallMedia(ROLE_WINDOWS, "sata", "sda", WINDOWS_ISO),
        InstallMedia(ROLE_VIRTIO_WIN, "sata", "sdb", VIRTIO_WIN_ISO),
    ]
    assert sorted(record.steps) == [
        "boot-from-dvd",
        STEP_START_INSTALL,
        "storage-driver",
        STEP_WINDOWS_INSTALLED,
    ]


###################
# Refusal matrix  #
###################


def _refused_update(conn, dom, _record):
    return update_record(conn, dom, lambda record: _answered(record, ["boot-from-dvd"]), now=LATER)


_REFUSED = {
    "apply_finalization": lambda conn, dom, record: apply_finalization(
        conn, dom, record, now=LATER
    ),
    "discard_vm": lambda conn, dom, record: discard_vm(conn, dom, record, delete_volume=True),
    "force_off": force_off,
    "reset_record": lambda conn, dom, _record: reset_record(conn, dom, now=LATER),
    "restore_setup_display": lambda conn, dom, record: restore_setup_display(
        conn, dom, record, now=LATER
    ),
    "start_vm": lambda conn, dom, record: start_vm(
        conn, dom, record, StartGate(items=[]), now=LATER
    ),
    "update_record": _refused_update,
    "write_record": lambda conn, dom, record: write_record(conn, dom, record, now=LATER),
}
_REFUSAL_TARGETS = ("plain-vm", "win11-newer", "transient", "uuid-mismatch")
_REFUSAL_CASES = [
    (action, target)
    for action in sorted(_REFUSED)
    for target in _REFUSAL_TARGETS
    # Reset Setup Record exists to repair a record of another VM
    if not (action == "reset_record" and target == "uuid-mismatch")
]


def _refusal_target(conn, target):
    """(domain, record) of a refusal case"""
    if target in ("plain-vm", "win11-newer"):
        dom = conn.lookupByName(target)
        return dom, adopt_record(parse_guest(conn, dom.XMLDesc(_INACTIVE)), now=NOW)
    if target == "transient":
        guest = build_guest(conn, reference_options(name="win11-transient"))
        guest.uuid = COPY_UUID
        dom = conn.createXML(guest.get_xml(), 0)
        assert not dom.isPersistent()
        return dom, adopt_record(parse_guest(conn, dom.XMLDesc(0)), now=NOW)
    # A blueVM VM with the record of another VM, as a copy carries it
    vm = _define_vm(conn, record=False)
    copied = dataclasses.replace(new_record(vm.guest(), vm.options, now=NOW), uuid=OTHER_UUID)
    _plant_record(vm.dom, copied)
    return vm.dom, copied


@pytest.mark.parametrize(("action", "target"), _REFUSAL_CASES)
def test_bluevm_provisioning_refusal_matrix(monkeypatch, action, target):
    """T-07, W-D4: no action changes a VM that blueVM may not change"""
    monkeypatch.setattr(hostcheck, "run_host_checks", _no_host_checks)
    conn = wizard_conn()
    dom, record = _refusal_target(conn, target)
    uuid = dom.UUIDString()
    before = state_snapshot(conn)
    wrapped = RecordingDomain(dom)
    with pytest.raises(NotBlueVMError):
        _REFUSED[action](conn, wrapped, record)
    assert not wrapped.calls
    assert state_snapshot(conn) == before
    assert conn.lookupByUUIDString(uuid).UUIDString() == uuid


def test_bluevm_provisioning_refusal_messages():
    conn = wizard_conn()
    texts = {}
    for target in _REFUSAL_TARGETS:
        dom, record = _refusal_target(conn, target)
        with pytest.raises(NotBlueVMError) as error:
            require_bluevm_domain(conn, dom, record.uuid)
        texts[target] = str(error.value)
    assert "not created by blueVM" in texts["plain-vm"]
    assert "newer blueVM (marker version 2)" in texts["win11-newer"]
    assert "not a persistent libvirt domain" in texts["transient"]
    assert OTHER_UUID in texts["uuid-mismatch"]
    # A marker whose version is no number
    vm = _define_vm(
        conn,
        record=False,
        name="win11-badmarker",
        uuid=COPY_UUID_2,
        edit=lambda xml: _replace_once(xml, 'version="1" profile', 'version="x" profile'),
    )
    with pytest.raises(NotBlueVMError) as error:
        require_bluevm_domain(conn, vm.dom)
    assert "marker of the VM 'win11-badmarker' is not valid" in str(error.value)


def test_bluevm_provisioning_start_running_refused(monkeypatch):
    """A non-blocking gate does not start a VM that runs already"""
    monkeypatch.setattr(hostcheck, "run_host_checks", _no_host_checks)
    conn = wizard_conn()
    vm = _define_vm(conn)
    vm.dom.create()
    wrapped = RecordingDomain(vm.dom)
    with pytest.raises(ActionError) as error:
        start_vm(conn, wrapped, vm.record, StartGate(items=[]), now=LATER)
    assert error.value.message == "The VM is already running."
    assert not wrapped.calls
    assert vm.read() == vm.record


def test_bluevm_provisioning_store_start_error():
    """
    gui-19: a VM that runs was started since the error of a start, for
    example in the main window. The next write forgets that error.
    """
    conn = wizard_conn()
    vm = _define_vm(conn)
    failed = vm.record.with_error(ACTION_START, "earlier", NOW)
    write_record(conn, vm.dom, failed, now=NOW)

    def answer(record):
        return record.with_step("boot-from-dvd", VALUE_DONE, NOW)

    # Shut off it stays, whatever else is stored
    assert update_record(conn, vm.dom, answer, now=LATER).last_error == failed.last_error
    assert vm.read().last_error == failed.last_error
    vm.dom.create()
    assert update_record(conn, vm.dom, answer, now=LATER).last_error is None
    assert vm.read().last_error is None
    assert record_from_xml(_record_text(vm.dom, _LIVE)).last_error is None

    # The VM runs in spite of the error of another action
    other = vm.record.with_error(ACTION_FORCE_OFF, "later", NOW)
    write_record(conn, vm.dom, other, now=LATER)
    assert vm.read().last_error == other.last_error


############
# evaluate #
############


@pytest.mark.parametrize(
    "action",
    provisioning._ERROR_ACTIONS,  # pylint: disable=protected-access
)
def test_bluevm_provisioning_evaluate_last_error(action):
    """gui-19: the page shows no error of a start while the VM runs"""
    conn = wizard_conn()
    guest, record = _install_guest(conn)
    record = record.with_error(action, "earlier", NOW)
    assert evaluate(guest, record, STATE_SHUTOFF, False).last_error == record.last_error
    for state in (STATE_RUNNING, STATE_PAUSED):
        shown = evaluate(guest, record, state, True).last_error
        assert shown == (None if action == ACTION_START else record.last_error)


def test_bluevm_provisioning_evaluate_first_start():
    conn = wizard_conn()
    guest, record = _install_guest(conn)
    view = evaluate(guest, record, STATE_SHUTOFF, False)
    assert view.name == "win11-nvidia"
    assert view.uuid == PREDICTABLE_UUID
    assert view.mode == DISPLAY_LG
    assert view.read_only_reason is None
    assert view.current_stage == STAGE_INSTALL
    assert [stage.stage for stage in view.stages] == list(STAGES)
    assert [stage.title for stage in view.stages] == [stage_title(stage) for stage in STAGES]
    start = view.actions[ACTION_START]
    assert start.visible
    assert start.enabled
    assert start.label == "Start Windows Installation..."
    assert not view.actions[ACTION_CONSOLE].visible
    assert not view.actions[ACTION_FORCE_OFF].visible
    assert not view.actions[ACTION_FINALIZE].visible
    assert not view.actions[ACTION_RESET_RECORD].visible
    assert view.actions[ACTION_START_OVER].enabled
    assert len(view.finalization.changes) == 3
    assert view.last_error is None
    assert view.banner is None
    assert view.display_hint is None
    assert not view.access_fix_text
    assert view.state_text == "The VM is shut off."
    for stage in view.stages:
        for step in stage.steps:
            assert step.enabled == (stage.stage == STAGE_INSTALL)
            assert not step.done

    started = _answered(record, [STEP_START_INSTALL])
    assert evaluate(guest, started, STATE_SHUTOFF, False).actions[ACTION_START].label == (
        "Start VM..."
    )


@pytest.mark.parametrize("looking_glass", [True, False], ids=["lg", "direct"])
def test_bluevm_provisioning_evaluate_walk(looking_glass):
    """A walk through every stage, answering each step in order"""
    conn = wizard_conn()
    guest, record = _install_guest(conn, looking_glass)
    mode = DISPLAY_LG if looking_glass else DISPLAY_DIRECT
    assert display_mode(guest) == mode
    seen = []
    for definition in step_definitions(mode):
        view = evaluate(guest, record, STATE_SHUTOFF, False)
        assert view.current_stage == definition.stage
        step = _step(view, definition.step_id)
        assert step.enabled
        assert not step.done
        if definition.stage not in seen:
            seen.append(definition.stage)
        if definition.step_id == STEP_FINALIZE:
            assert view.actions[ACTION_FINALIZE].enabled
            _finalize(guest, record)
        else:
            record = _answered(record, [definition.step_id])
    view = evaluate(guest, record, STATE_SHUTOFF, False)
    assert seen == list(STAGES)
    assert view.current_stage == STAGE_DONE
    assert all(stage.complete for stage in view.stages)
    assert view.result_text.startswith("Setup finished.")
    assert not view.actions[ACTION_FINALIZE].visible

    ids = [definition.step_id for definition in step_definitions(mode)]
    assert ("lg-host" in ids) == looking_glass
    assert ("test-clipboard" in ids) == looking_glass
    assert ("monitor" in ids) == (not looking_glass)


@pytest.mark.parametrize("mode", [DISPLAY_LG, DISPLAY_DIRECT])
def test_bluevm_provisioning_driver_steps(mode):
    """gui-22: the steps that install a driver say where it is, not only what"""
    helps = {definition.step_id: definition.help_text for definition in step_definitions(mode)}
    assert helps["guest-tools"] == (
        "In Windows, open the DVD drive virtio-win in Explorer and run virtio-win-guest-tools.exe."
    )
    assert helps["nvidia-driver"] == (
        "In Windows, download the driver for your card from nvidia.com and install it. Device "
        "Manager then shows the GPU without an error."
    )


@pytest.mark.parametrize("mode", [DISPLAY_LG, DISPLAY_DIRECT])
def test_bluevm_provisioning_windows_setup_steps(mode):
    """
    The steps in Windows Setup use its own words (Windows 11 26H2), and Enter for
    the prompt of the DVD: with the virtio keyboard of the profile the firmware
    passes no other character on.
    """
    helps = {definition.step_id: definition.help_text for definition in step_definitions(mode)}
    assert helps["boot-from-dvd"].startswith(
        'Press Enter at "Press any key to boot from CD or DVD": other keys do nothing there, '
        "and the line stays only a few seconds. If you missed it, use Force Off, then Start again."
    )
    assert helps["storage-driver"] == (
        "Select location to install Windows 11 > Load Driver > Browse > the virtio-win DVD > "
        "viostor > w11 > amd64. Load NetKVM > w11 > amd64 the same way: it is the driver for "
        "the network."
    )
    assert helps[STEP_WINDOWS_INSTALLED] == (
        "If Windows asks for a network and finds none: Install driver > the virtio-win DVD > "
        "NetKVM > w11 > amd64."
    )
    guest, _record = _install_guest(wizard_conn(), looking_glass=mode == DISPLAY_LG)
    assert "keyboard" in [dev.type for dev in guest.devices.input if dev.bus == "virtio"]


def test_bluevm_provisioning_evaluate_going_back():
    conn = wizard_conn()
    guest, record = _install_guest(conn)
    record = _answered(record, _steps_before(STAGE_DISPLAY))
    assert evaluate(guest, record, STATE_SHUTOFF, False).current_stage == STAGE_DISPLAY

    back = record.without_step("storage-driver")
    view = evaluate(guest, back, STATE_SHUTOFF, False)
    assert view.current_stage == STAGE_INSTALL
    for stage in view.stages:
        for step in stage.steps:
            assert step.enabled == (stage.stage == STAGE_INSTALL), step.definition.step_id
    # Later answers stay in the record and show as done
    assert _step(view, "guest-tools").done
    assert not _step(view, "guest-tools").enabled


def test_bluevm_provisioning_evaluate_implied_start():
    conn = wizard_conn()
    guest, record = _install_guest(conn)
    view = evaluate(guest, record, STATE_RUNNING, True)
    step = _step(view, STEP_START_INSTALL)
    assert step.done
    assert step.entry is None
    assert view.current_stage == STAGE_INSTALL
    start = view.actions[ACTION_START]
    assert start.visible
    assert not start.enabled
    assert start.reason == "The VM is running."

    later = _answered(record, ["boot-from-dvd"])
    assert _step(evaluate(guest, later, STATE_SHUTOFF, False), STEP_START_INSTALL).done
    assert not _step(evaluate(guest, record, STATE_SHUTOFF, False), STEP_START_INSTALL).done


def test_bluevm_provisioning_evaluate_finalize_from_xml():
    """Finalize is derived from the XML: a crash after the define counts"""
    conn = wizard_conn()
    guest, record = _install_guest(conn)
    answered = _answered(record, _steps_before(STAGE_FINALIZE))
    view = evaluate(guest, answered, STATE_SHUTOFF, False)
    assert view.current_stage == STAGE_FINALIZE
    assert view.actions[ACTION_FINALIZE].enabled

    claimed = answered.with_step(STEP_FINALIZE, VALUE_DONE, NOW)
    view = evaluate(guest, claimed, STATE_SHUTOFF, False)
    assert view.current_stage == STAGE_FINALIZE
    assert not _step(view, STEP_FINALIZE).done

    final = _finalize(parse_guest(conn, guest.get_xml()), answered)
    view = evaluate(final, answered, STATE_SHUTOFF, False)
    assert view.current_stage == STAGE_TESTING
    assert _step(view, STEP_FINALIZE).done
    assert view.finalization.is_empty
    assert is_finalized(final, answered)
    assert not is_finalized(guest, answered)


_STATES = [
    (STATE_RUNNING, True),
    (STATE_PAUSED, True),
    (STATE_SUSPENDED, True),
    (STATE_STOPPING, True),
    (STATE_CRASHED, True),
    (STATE_SHUTOFF, False),
]


@pytest.mark.parametrize(("state", "active"), _STATES)
def test_bluevm_provisioning_evaluate_states(state, active):
    """SAF-16: which actions each state allows"""
    conn = wizard_conn()
    guest, record = _install_guest(conn)
    record = _answered(record, _steps_before(STAGE_FINALIZE))
    view = evaluate(guest, record, state, active)
    actions = view.actions
    assert view.state == state
    assert view.active == active
    assert actions[ACTION_START].visible
    assert actions[ACTION_START].enabled == (not active)
    assert actions[ACTION_FORCE_OFF].visible == active
    assert actions[ACTION_FORCE_OFF].enabled == active
    assert actions[ACTION_CONSOLE].enabled == active
    assert actions[ACTION_FINALIZE].visible
    assert actions[ACTION_FINALIZE].enabled == (not active)
    if active:
        assert actions[ACTION_FINALIZE].reason.startswith("Shut down Windows first")
    if state == STATE_PAUSED:
        assert "paused" in view.state_text
        assert "disk space" in view.state_text
    assert view.state_text


def test_bluevm_provisioning_domain_state():
    conn = wizard_conn()
    vm = _define_vm(conn)
    assert domain_state(vm.dom) == (STATE_SHUTOFF, False)
    vm.dom.create()
    assert domain_state(vm.dom) == (STATE_RUNNING, True)
    vm.dom.suspend()
    assert domain_state(vm.dom) == (STATE_PAUSED, True)
    assert vm.view().actions[ACTION_FORCE_OFF].enabled


def test_bluevm_provisioning_evaluate_start_over():
    """SAF-07: Start Over only before Windows is installed and finalized"""
    conn = wizard_conn()
    guest, record = _install_guest(conn)
    early = _answered(record, [STEP_START_INSTALL, "boot-from-dvd"])
    action = evaluate(guest, early, STATE_SHUTOFF, False).actions[ACTION_START_OVER]
    assert action.visible
    assert action.enabled
    assert action.reason is None
    assert start_over_allowed(guest, early)

    running = evaluate(guest, early, STATE_RUNNING, True).actions[ACTION_START_OVER]
    assert running.visible
    assert not running.enabled
    assert running.reason == "Shut down the VM first."

    installed = _answered(early, ["storage-driver", STEP_WINDOWS_INSTALLED])
    with_entry = early.with_step(STEP_FINALIZE, VALUE_DONE, NOW)
    final = _finalize(parse_guest(conn, guest.get_xml()), record)
    # O-W19: an adopted record has no answers, so it cannot show that
    # Windows is not installed, even on an install XML
    adopted = adopt_record(guest, now=NOW)
    assert adopted.adopted
    assert not adopted.steps
    assert not is_finalized(guest, adopted)
    cases = ((guest, installed), (guest, with_entry), (final, early), (guest, adopted))
    for target, target_record in cases:
        action = evaluate(target, target_record, STATE_SHUTOFF, False).actions[ACTION_START_OVER]
        assert not action.visible
        assert not action.enabled
        assert "Delete in the virt-manager main window" in action.reason
        assert not start_over_allowed(target, target_record)

    for record_state in (RECORD_NONE, RECORD_INVALID, RECORD_TOO_NEW, RECORD_MISMATCH):
        view = evaluate(guest, None, STATE_SHUTOFF, False, record_state=record_state)
        assert not view.actions[ACTION_START_OVER].visible
    assert not start_over_allowed(guest, None)


def test_bluevm_provisioning_start_over_later_answers():
    """
    SAF-07, O-W19: only the steps before windows-installed allow Start
    Over. The steps of earlier stages stay enabled, so windows-installed
    can be unticked after later steps were answered: every later answer,
    finalize, restore-display and an id this version does not know show
    that Windows was installed (W1F-V1)
    """
    conn = wizard_conn()
    guest, record = _install_guest(conn)
    pre_install = [STEP_START_INSTALL, "boot-from-dvd", "storage-driver"]
    allowed = _answered(record, pre_install)
    assert start_over_allowed(guest, allowed)
    action = evaluate(guest, allowed, STATE_SHUTOFF, False).actions[ACTION_START_OVER]
    assert action.visible
    assert action.enabled
    _assert_start_over_text(guest, allowed, _NOT_SHOWN)

    later = {
        definition.step_id
        for mode in (DISPLAY_LG, DISPLAY_DIRECT)
        for definition in step_definitions(mode)
    } - set(pre_install)
    assert {STEP_WINDOWS_INSTALLED, STEP_FINALIZE, "guest-tools", "test-cold-start"} <= later
    entries = [
        allowed.with_step(step_id, _ANSWERS[_kind(step_id)], NOW) for step_id in sorted(later)
    ]
    entries.append(allowed.with_step(STEP_RESTORE_DISPLAY, VALUE_DONE, NOW))
    entries.append(allowed.with_step("future-step", "later", NOW))
    # Windows finished installing, the drivers were answered, and then the
    # first answer was unticked again
    unticked = _answered(allowed, [STEP_WINDOWS_INSTALLED, "guest-tools", "nvidia-driver"])
    entries.append(unticked.without_step(STEP_WINDOWS_INSTALLED))
    assert len(entries) == len(later) + 3
    for entry in entries:
        assert set(entry.steps) - set(pre_install)
        assert not is_finalized(guest, entry)
        assert not start_over_allowed(guest, entry), sorted(entry.steps)
        action = evaluate(guest, entry, STATE_SHUTOFF, False).actions[ACTION_START_OVER]
        assert not action.visible
        assert not action.enabled
        assert "Delete in the virt-manager main window" in action.reason
        _assert_start_over_text(guest, entry, _MAY_BE_INSTALLED)

    # RV-4: with every later answer unticked too, the record is as before
    # the installation and Start Over is back, but Windows may well be
    # there: the confirmation says so
    for step_id in (STEP_WINDOWS_INSTALLED, "guest-tools", "nvidia-driver"):
        unticked = unticked.without_step(step_id)
    assert unticked.steps == allowed.steps
    assert evaluate(guest, unticked, STATE_SHUTOFF, False).actions[ACTION_START_OVER].visible
    _assert_start_over_text(guest, unticked, _NOT_SHOWN)


def test_bluevm_provisioning_evaluate_restore_display():
    """SAF-17: Restore Setup Display on a finalized Looking Glass XML only"""
    conn = wizard_conn()
    guest, record = _install_guest(conn)
    record = _answered(record, _steps_before(STAGE_FINALIZE))
    assert not evaluate(guest, record, STATE_SHUTOFF, False).actions[ACTION_RESTORE_DISPLAY].visible
    final = _finalize(guest, record)
    action = evaluate(final, record, STATE_SHUTOFF, False).actions[ACTION_RESTORE_DISPLAY]
    assert action.visible
    assert action.enabled
    running = evaluate(final, record, STATE_RUNNING, True).actions[ACTION_RESTORE_DISPLAY]
    assert running.visible
    assert not running.enabled
    assert running.reason.startswith("Shut down Windows first")

    adopted = adopt_record(final, now=NOW)
    assert adopted.setup_video is None
    assert evaluate(final, adopted, STATE_SHUTOFF, False).actions[ACTION_RESTORE_DISPLAY].visible

    direct, direct_record = _install_guest(conn, looking_glass=False)
    _finalize(direct, direct_record)
    view = evaluate(direct, direct_record, STATE_SHUTOFF, False)
    assert not view.actions[ACTION_RESTORE_DISPLAY].visible
    no_video = parse_guest(
        conn, _replace_once(direct.get_xml(), '<model type="vga"/>', '<model type="none"/>')
    )
    assert display_mode(no_video) == DISPLAY_DIRECT
    view = evaluate(no_video, direct_record, STATE_SHUTOFF, False)
    assert not view.actions[ACTION_RESTORE_DISPLAY].visible


def test_bluevm_provisioning_has_emulated_display():
    """L2a of FASE5, gui-13: with which video devices the console window shows a picture"""
    conn = wizard_conn()
    guest, record = _install_guest(conn)
    assert has_emulated_display(guest)
    assert not has_emulated_display(_finalize(guest, record))
    vga, none = '<video><model type="vga"/></video>', '<video><model type="none"/></video>'
    for videos, expected in [
        (vga, True),
        (none, False),
        ('<video><model type="virtio" heads="1"/></video>', True),
        (vga + vga, True),
        (vga + none, True),
        (none + vga, True),
        (none + none, False),
        ("", False),
    ]:
        xml = "<domain type='kvm'><devices>%s</devices></domain>" % videos
        assert has_emulated_display(parse_guest(conn, xml)) is expected, videos


def test_bluevm_provisioning_evaluate_result_wording():
    """SAF-19: "Setup finished" only when every report and test is good"""
    conn = wizard_conn()
    guest, record = _install_guest(conn)
    assert evaluate(guest, record, STATE_SHUTOFF, False).result_text.startswith(
        "Current stage: Install Windows."
    )
    final = _finalize(guest, record)
    every = _answered(record, _steps_before(STAGE_DONE))
    view = evaluate(final, every, STATE_SHUTOFF, False)
    assert view.current_stage == STAGE_DONE
    assert not view.open_items
    assert view.result_text.startswith("Setup finished.")
    assert "blueVM did not check anything inside Windows" in view.result_text

    one = every.with_step("vbs", REPORT_OFF, NOW)
    view = evaluate(final, one, STATE_SHUTOFF, False)
    assert view.current_stage == STAGE_DONE
    assert view.open_items == ["Virtualization-based security: off"]
    assert "but 1 item is not confirmed as working:" in view.result_text
    assert "Setup finished" not in view.result_text

    four = (
        one.with_step("hvci", REPORT_UNKNOWN, NOW)
        .with_step("test-gpu", RESULT_FAIL, NOW)
        .with_step("test-audio", RESULT_SKIP, NOW)
    )
    view = evaluate(final, four, STATE_SHUTOFF, False)
    assert view.open_items == [
        "Virtualization-based security: off",
        "Memory integrity: unknown",
        "Sound: not tested",
        "A game or 3D application runs on the NVIDIA GPU: not working",
    ]
    assert "but 4 items are not confirmed as working:" in view.result_text
    assert "\n- Sound: not tested" in view.result_text
    assert "Setup finished" not in view.result_text

    # gui-14: nobody has said that one of these does not work
    open_ones = every.with_step("hvci", REPORT_UNKNOWN, NOW).with_step(
        "test-audio", RESULT_SKIP, NOW
    )
    view = evaluate(final, open_ones, STATE_SHUTOFF, False)
    assert view.result_text.split("\n\n")[0] == (
        "All steps are answered, but 2 items are not confirmed as working:\n"
        "- Memory integrity: unknown\n"
        "- Sound: not tested"
    )


def test_bluevm_provisioning_evaluate_banner():
    """SAF-03: the unguarded-start banner"""
    conn = wizard_conn()
    guest, record = _install_guest(conn)
    # Both variants explicitly, whatever the profile writes (O-W17)
    managed = _with_managed(parse_guest(conn, guest.get_xml()), True)
    unmanaged = _with_managed(parse_guest(conn, guest.get_xml()), False)
    assert start_paths_unguarded(managed, [])
    assert not start_paths_unguarded(unmanaged, [])

    readiness = [
        GateItem("start-gpu-driver:" + GPU, STATUS_ERROR, "PCI device", "busy", driver="nouveau")
    ]
    hook = CheckResult(CHECK_HOOK, STATUS_OK, "Hook", "The blueVM hook is installed.")
    view = evaluate(managed, record, STATE_SHUTOFF, False, readiness=readiness, results=[])
    assert "The host driver nouveau still uses the GPU" in view.banner
    assert "virt-manager's Run button" in view.banner
    assert (
        evaluate(managed, record, STATE_SHUTOFF, False, readiness=readiness, results=[hook]).banner
        is None
    )
    assert evaluate(managed, record, STATE_SHUTOFF, False, results=[]).banner is None
    warning = [GateItem("start-gpu-driver:" + GPU, STATUS_WARNING, "PCI device", "busy")]
    assert (
        evaluate(managed, record, STATE_SHUTOFF, False, readiness=warning, results=[]).banner
        is None
    )
    # Only a GPU driver ERROR means that the host still uses the GPU
    disk = [GateItem("start-disk:vdb", STATUS_ERROR, "Disk vdb", "The VM's disk vdb is /dev/sdb.")]
    view = evaluate(managed, record, STATE_SHUTOFF, False, readiness=disk, results=[])
    assert view.banner is None

    view = evaluate(unmanaged, record, STATE_SHUTOFF, False, readiness=readiness, results=[])
    assert view.banner is None


def test_bluevm_provisioning_evaluate_display_hint():
    """SAF-18: the Looking Glass client's SPICE address from the live XML"""
    conn = wizard_conn()
    guest, record = _install_guest(conn)
    xml = guest.get_xml()
    graphics = 'port="-1" tlsPort="-1" autoport="yes">'
    live = parse_guest(
        conn,
        _replace_once(
            xml,
            graphics,
            'port="5900" autoport="yes">\n      <listen type="address" address="192.0.2.10"/>',
        ),
    )
    view = evaluate(guest, record, STATE_RUNNING, True, live_guest=live)
    assert view.display_hint == "Looking Glass client: SPICE at 192.0.2.10, port 5900"
    attribute = parse_guest(
        conn, _replace_once(xml, graphics, 'port="5901" autoport="no" listen="198.51.100.7">')
    )
    view = evaluate(guest, record, STATE_RUNNING, True, live_guest=attribute)
    assert view.display_hint == "Looking Glass client: SPICE at 198.51.100.7, port 5901"
    default = parse_guest(conn, _replace_once(xml, graphics, 'port="5902" autoport="no">'))
    view = evaluate(guest, record, STATE_RUNNING, True, live_guest=default)
    assert view.display_hint == "Looking Glass client: SPICE at 127.0.0.1, port 5902"

    # What the VM runs with counts, and not what its next start will have
    final = _finalize(parse_guest(conn, xml), record)
    view = evaluate(final, record, STATE_RUNNING, True, live_guest=live)
    assert "console window" not in view.display_hint
    dark = parse_guest(conn, _replace_once(live.get_xml(), '<model type="vga"/>', _NO_VIDEO))
    view = evaluate(guest, record, STATE_RUNNING, True, live_guest=dark)
    assert view.display_hint == (
        "Looking Glass client: SPICE at 192.0.2.10, port 5900\n"
        'The console window has no picture now and only says "Connecting to graphical console for '
        'guest". Windows shows in the Looking Glass client.'
    )
    # The console window of virt-manager says it with the same text, and so
    # in the same language
    with open(os.path.join(REPO, "virtManager", "details", "console.py"), encoding="utf-8") as f:
        assert '_("Connecting to graphical console for guest")' in f.read()

    assert evaluate(guest, record, STATE_SHUTOFF, False, live_guest=live).display_hint is None
    assert evaluate(guest, record, STATE_RUNNING, True).display_hint is None
    # The inactive XML has no port yet (-1)
    assert evaluate(guest, record, STATE_RUNNING, True, live_guest=guest).display_hint is None
    direct, direct_record = _install_guest(conn, looking_glass=False)
    view = evaluate(direct, direct_record, STATE_RUNNING, True, live_guest=live)
    assert view.display_hint is None


def test_bluevm_provisioning_console_after_start():
    """
    gui-13: the console opens after a start as long as the VM has an
    emulated display. Without Looking Glass it always keeps one.
    """
    conn = wizard_conn()
    for looking_glass in (True, False):
        guest, record = _install_guest(conn, looking_glass)
        assert evaluate(guest, record, STATE_SHUTOFF, False).console_after_start is True
        final = _finalize(parse_guest(conn, guest.get_xml()), record)
        view = evaluate(final, record, STATE_SHUTOFF, False)
        assert view.console_after_start is not looking_glass
        # While the VM runs, what it runs with counts
        view = evaluate(final, record, STATE_RUNNING, True, live_guest=guest)
        assert view.console_after_start is True
        view = evaluate(guest, record, STATE_RUNNING, True, live_guest=final)
        assert view.console_after_start is not looking_glass
        assert evaluate(guest, record, STATE_RUNNING, True).console_after_start is True
        # Also for a VM that blueVM only reads
        view = evaluate(final, None, STATE_SHUTOFF, False)
        assert view.console_after_start is not looking_glass


def test_bluevm_provisioning_evaluate_read_only():
    conn = wizard_conn()
    guest, record = _install_guest(conn)
    # A record passed with a state that is not "ok" is not used at all
    record = _answered(record, [STEP_START_INSTALL]).with_error(ACTION_START, "earlier", NOW)
    reasons = {
        RECORD_TOO_NEW: "written by a newer blueVM",
        RECORD_INVALID: "is not valid",
        RECORD_MISMATCH: "belongs to another VM",
        RECORD_NONE: "no setup record",
    }
    for record_state, words in reasons.items():
        view = evaluate(guest, record, STATE_SHUTOFF, False, record_state=record_state)
        assert words in view.read_only_reason
        assert not view.actions[ACTION_START].visible
        assert not view.actions[ACTION_FINALIZE].visible
        assert view.last_error is None
        assert not _step(view, STEP_START_INSTALL).done
        assert all(not step.enabled for stage in view.stages for step in stage.steps)
        reset = view.actions[ACTION_RESET_RECORD]
        assert reset.visible == (record_state != RECORD_TOO_NEW)
        if record_state == RECORD_NONE:
            assert reset.label == "Set Up This VM..."
        elif reset.visible:
            assert reset.label == "Reset Setup Record..."
    # Force off stays possible while a read-only VM runs
    view = evaluate(guest, None, STATE_RUNNING, True, record_state=RECORD_INVALID)
    assert view.actions[ACTION_FORCE_OFF].enabled

    plain = parse_guest(conn, conn.lookupByName("plain-vm").XMLDesc(_INACTIVE))
    view = evaluate(plain, None, STATE_RUNNING, True)
    assert "was not created by blueVM" in view.read_only_reason
    assert not view.actions[ACTION_FORCE_OFF].visible
    assert not view.actions[ACTION_RESET_RECORD].visible
    newer = parse_guest(conn, conn.lookupByName("win11-newer").XMLDesc(_INACTIVE))
    view = evaluate(newer, None, STATE_SHUTOFF, False, record_state=RECORD_NONE)
    assert "newer blueVM (marker version 2)" in view.read_only_reason
    assert not view.actions[ACTION_RESET_RECORD].visible

    # A VM that blueVM does not change offers no Start Over, also with a
    # valid record that allows it on its install XML (W1F-V6)
    newer_install = parse_guest(
        conn, _replace_once(guest.get_xml(), 'version="1" profile=', 'version="2" profile=')
    )
    assert start_over_allowed(newer_install, record)
    view = evaluate(newer_install, record, STATE_SHUTOFF, False, record_state=RECORD_OK)
    assert "newer blueVM (marker version 2)" in view.read_only_reason
    start_over = view.actions[ACTION_START_OVER]
    assert not start_over.visible
    assert not start_over.enabled
    assert start_over.reason is None


def test_bluevm_provisioning_access_fix_lines():
    conn = wizard_conn()
    guest, record = _install_guest(conn)
    fixed = dataclasses.replace(record, access_fixes=[AccessFix("/home/user/My ISOs", "qemu")])
    view = evaluate(guest, fixed, STATE_SHUTOFF, False)
    assert view.access_fix_text == access_fix_lines(fixed)
    assert view.access_fix_text == [
        "/home/user/My ISOs: blueVM let the user qemu search this folder. To undo: "
        "setfacl -x user:qemu '/home/user/My ISOs', and chmod o-x '/home/user/My ISOs' "
        "if 'ls -ld' shows that other users can search it now."
    ]
    assert not access_fix_lines(None)

    # The Setup tab adds the folders that it opened later, each one once
    more = [AccessFix("/home/user", "qemu"), AccessFix("/home/user/My ISOs", "qemu")]
    both = fixed.with_access_fixes(more)
    assert [fix.dir for fix in both.access_fixes] == ["/home/user/My ISOs", "/home/user"]
    assert both.with_access_fixes(more) == both
    assert [fix.dir for fix in fixed.access_fixes] == ["/home/user/My ISOs"]
    assert record_from_xml(record_to_xml(both)) == both


##############################
# Readiness and start gate   #
##############################


class _ActionResult(CheckResult):
    """A Phase 4 Host Check result with an action"""

    def __init__(self, *args, action=None, **kwargs):
        CheckResult.__init__(self, *args, **kwargs)
        self.action = action


def test_bluevm_provisioning_relevant_results():
    plain = CheckResult(hostcheck.CHECK_IOMMU, STATUS_OK, "IOMMU", "on")
    mine = CheckResult(hostcheck.CHECK_GPU_IOMMU_PREFIX + GPU, STATUS_OK, "GPU", "ready")
    other = CheckResult(hostcheck.CHECK_GPU_IOMMU_PREFIX + "0000:04:00.0", STATUS_ERROR, "GPU", "x")
    unknown = CheckResult("x:y", STATUS_INFO, "Later", "?")
    results = [plain, mine, other, unknown]
    assert relevant_results(results, [PCIAddress(0, 1, 0, 0)]) == [plain, mine, unknown]
    assert relevant_results(results, ["0000:04:00.0"]) == [plain, other, unknown]
    assert not relevant_results(None, [GPU])


def test_bluevm_provisioning_gate_host_check_items():
    conn = wizard_conn()
    vm = _define_vm(conn)
    results = [
        CheckResult(hostcheck.CHECK_IOMMU, STATUS_OK, "IOMMU", "on"),
        CheckResult("weird", "purple", "Weird", "A status from a newer blueVM"),
        _ActionResult(
            "gpu-binding:" + GPU, STATUS_WARNING, "GPU binding", "nouveau", action="bind it"
        ),
        CheckResult(hostcheck.CHECK_GPU_IOMMU_PREFIX + "0000:04:00.0", STATUS_ERROR, "GPU", "x"),
    ]
    gate = evaluate_start_gate(conn, vm.dom, vm.guest(), vm.record, results)
    assert _item(gate.items, "weird").status == STATUS_WARNING
    assert _item(gate.items, "gpu-binding:" + GPU).action == "bind it"
    assert _item(gate.items, hostcheck.CHECK_IOMMU).action is None
    assert not [item for item in gate.items if item.check_id.endswith("0000:04:00.0")]
    assert gate.can_start


def test_bluevm_provisioning_gate_connection_and_state():
    main = wizard_conn()
    assert _item(readiness_items(main, _mini_guest(main), []), "start-connection").status == (
        STATUS_OK
    )
    session = wizard_conn(VARIANT_SESSION)
    item = _item(readiness_items(session, _mini_guest(session), []), "start-connection")
    assert item.status == STATUS_ERROR
    assert "user session" in item.detail
    nonqemu = wizard_conn(VARIANT_NONQEMU)
    item = _item(readiness_items(nonqemu, _mini_guest(nonqemu), []), "start-connection")
    assert item.status == STATUS_ERROR
    assert "blueVM creates QEMU/KVM VMs" in item.detail

    vm = _define_vm(main)
    gate = evaluate_start_gate(main, vm.dom, vm.guest(), vm.record, [])
    assert _item(gate.items, "start-vm-state").status == STATUS_OK
    vm.dom.create()
    gate = evaluate_start_gate(main, vm.dom, vm.guest(), vm.record, [])
    assert _item(gate.items, "start-vm-state").status == STATUS_ERROR
    assert not gate.can_start


def test_bluevm_provisioning_gate_networks():
    """SAF-24: the networks of the guest's interfaces"""
    conn = wizard_conn()
    devices = "".join(
        "<interface type='network'><source network='%s'/></interface>" % name
        for name in ("default", "isolated", "missing", "default")
    )
    devices += "<interface type='user'/>"
    items = readiness_items(conn, _mini_guest(conn, devices), [])
    networks = [item for item in items if item.check_id.startswith("start-network:")]
    assert [(item.check_id, item.status) for item in networks] == [
        ("start-network:default", STATUS_OK),
        ("start-network:isolated", STATUS_ERROR),
        ("start-network:missing", STATUS_ERROR),
    ]
    assert "is not active" in networks[1].detail
    assert "does not exist" in networks[2].detail
    assert not conn.networkLookupByName("isolated").isActive()


def test_bluevm_provisioning_gate_media(tmp_path):
    """T-20: the recorded ISOs that are still attached"""
    conn = wizard_conn()
    vm = _define_vm(conn)
    gate = evaluate_start_gate(conn, vm.dom, vm.guest(), vm.record, [])
    assert _item(gate.items, "start-media:sda").status == STATUS_OK
    assert _item(gate.items, "start-media:sdb").status == STATUS_OK

    # An ISO outside the pools, on a local connection
    local_iso = "/isos/Win11.iso"
    local = _define_vm(
        conn,
        record=False,
        name="win11-local",
        uuid=COPY_UUID,
        edit=lambda xml: _replace_once(xml, WINDOWS_ISO, local_iso),
    )
    record = write_record(conn, local.dom, new_record(local.guest(), now=NOW), now=NOW)
    assert record.media[0] == InstallMedia(ROLE_WINDOWS, "sata", "sda", local_iso)
    tree = FakeHostTree(tmp_path)
    gate = evaluate_start_gate(conn, local.dom, local.guest(), record, [], hostfs=tree.hostfs)
    item = _item(gate.items, "start-media:sda")
    assert item.status == STATUS_ERROR
    assert "The Windows ISO /isos/Win11.iso is gone" in item.detail
    assert _item(gate.items, "start-media:sdb").status == STATUS_OK
    tree.write(local_iso)
    gate = evaluate_start_gate(
        conn, local.dom, local.guest(), record, [], hostfs=tree.hostfs, checker=_checker()
    )
    assert _item(gate.items, "start-media:sda").status == STATUS_OK
    # A local test connection without a HostFS cannot tell
    gate = evaluate_start_gate(conn, local.dom, local.guest(), record, [])
    assert _item(gate.items, "start-media:sda").status == STATUS_INFO

    # On a remote connection the ISO must be a volume
    remote = wizard_conn(VARIANT_REMOTE)
    far = _define_vm(
        remote, record=False, edit=lambda xml: _replace_once(xml, WINDOWS_ISO, local_iso)
    )
    record = write_record(remote, far.dom, new_record(far.guest(), now=NOW), now=NOW)
    gate = evaluate_start_gate(remote, far.dom, far.guest(), record, [], hostfs=RecordingHostFS())
    assert _item(gate.items, "start-media:sda").status == STATUS_ERROR
    assert _item(gate.items, "start-media:sdb").status == STATUS_OK

    # A drive that holds another ISO now is not checked
    vm2 = _define_vm(conn, name="win11-other", uuid=COPY_UUID_2)
    assert [medium.target for medium in vm2.record.media] == ["sda", "sdb"]
    changed = _replace_once(vm2.secure_xml(), "'%s'" % VIRTIO_WIN_ISO, "'%s'" % OTHER_ISO)
    vm2.dom = conn.defineXML(changed)
    assert vm2.read() == vm2.record
    gate = evaluate_start_gate(conn, vm2.dom, vm2.guest(), vm2.record, [])
    assert not [item for item in gate.items if item.check_id == "start-media:sdb"]
    assert _item(gate.items, "start-media:sda").status == STATUS_OK


def test_bluevm_provisioning_gate_access(tmp_path, monkeypatch):
    """gui-10: the folders of every disk and DVD of the VM, before QEMU finds them closed"""
    monkeypatch.setattr(hostcheck, "run_host_checks", _no_host_checks)
    conn = wizard_conn()
    vm = _define_vm(conn)
    paths = [disk.get_source_path() for disk in vm.guest().devices.disk]
    disk, windows, drivers = paths
    assert (windows, drivers) == (WINDOWS_ISO, VIRTIO_WIN_ISO)
    tree = FakeHostTree(tmp_path)
    for address in (GPU, GPU_AUDIO):
        tree.pci_device(address, driver="vfio-pci")
    closed = {disk: ["/home/user", "/home/user/VMs"], windows: ["/home/user"], drivers: []}

    def gate_with(checker):
        return evaluate_start_gate(
            conn, vm.dom, vm.guest(), vm.record, [], hostfs=tree.hostfs, checker=checker
        )

    # A file that is gone is no matter of permissions
    asked = []
    gate = gate_with(_checker(closed, asked))
    assert not asked
    assert gate.can_start
    assert not gate.access_problems

    for path in paths:
        tree.write(path)
    gate = gate_with(_checker(closed, asked))
    assert asked == paths
    assert [item.check_id for item in gate.blocking] == ["start-access:vda", "start-access:sda"]
    for item, title, path, dirs in zip(
        gate.blocking,
        ["Disk vda", "DVD drive sda"],
        [disk, windows],
        ["/home/user, /home/user/VMs", "/home/user"],
    ):
        assert item.status == STATUS_ERROR
        assert item.title == title
        assert item.detail == (
            "QEMU runs as user qemu and cannot open %s, because it may not search these folders: "
            "%s." % (path, dirs)
        )
        assert item.advice == "Click Fix Permissions to let QEMU search these folders."
    assert gate.access_problems == [
        AccessProblem(disk, "qemu", ["/home/user", "/home/user/VMs"]),
        AccessProblem(windows, "qemu", ["/home/user"]),
    ]

    # The start looks again: a folder can be closed since the question
    wrapped = RecordingDomain(vm.dom)
    shown = gate_with(_checker())
    assert shown.can_start
    assert not shown.access_problems
    with pytest.raises(ActionError) as error:
        start_vm(
            conn,
            wrapped,
            vm.record,
            shown,
            hostfs=tree.hostfs,
            checker=_checker(closed),
            now=LATER,
        )
    assert error.value.message == "The VM cannot start yet."
    assert "Disk vda: QEMU runs as user qemu and cannot open %s" % disk in error.value.details
    assert not wrapped.calls
    start_vm(
        conn, vm.dom, vm.record, shown, hostfs=tree.hostfs, checker=_checker({}, asked), now=LATER
    )
    assert vm.dom.isActive()
    assert asked == paths * 2


def test_bluevm_provisioning_gate_access_hidden(tmp_path):
    """
    gui-10: a folder that keeps the user out too hides the VM's files, so
    blueVM cannot look whether they exist. It still sees that this folder is
    closed for QEMU, but nothing about the folders in it.
    """
    folder, inner = "/private", "/private/vms"
    disk, iso = inner + "/win11.qcow2", folder + "/win11.iso"
    conn = wizard_conn()
    vm = _define_vm(
        conn,
        record=False,
        edit=lambda xml: _replace_once(_replace_once(xml, EXISTING_DISK, disk), WINDOWS_ISO, iso),
    )
    record = write_record(conn, vm.dom, new_record(vm.guest(), now=NOW), now=NOW)
    tree = FakeHostTree(tmp_path)
    for address in (GPU, GPU_AUDIO):
        tree.pci_device(address, driver="vfio-pci")
    tree.write(disk)
    tree.write(iso)
    hidden = HostFS(tree.root, deny=[(folder, "dir")])

    def gate_with(closed):
        return evaluate_start_gate(
            conn, vm.dom, vm.guest(), record, [], hostfs=hidden, checker=_checker(closed)
        )

    # The check of upstream calls every folder closed that the user cannot look at
    gate = gate_with({disk: [folder, inner], iso: [folder]})
    assert [item.check_id for item in gate.blocking] == ["start-access:vda", "start-access:sda"]
    assert gate.access_problems == [
        AccessProblem(disk, "qemu", [folder, inner]),
        AccessProblem(iso, "qemu", [folder]),
    ]
    # Nobody but root knows whether the ISO is gone
    assert _item(gate.items, "start-media:sda").status == STATUS_INFO

    # It still says so after QEMU got access, and that must not block the start for ever
    gate = gate_with({disk: [inner]})
    assert gate.can_start
    assert not gate.access_problems
    text = (
        "Not checked: DVD drive sda. blueVM may not look into the folder of /private/win11.iso, "
        "so it cannot tell whether the file is there."
    )
    assert text in start_confirmation(vm.guest(), None, gate).details


def test_bluevm_provisioning_gate_access_not_checked():
    """gui-10: without the files of this computer nothing is asked"""
    asked = []
    for conn, hostfs in ((wizard_conn(), None), (wizard_conn(VARIANT_REMOTE), RecordingHostFS())):
        vm = _define_vm(conn)
        closed = {disk.get_source_path(): ["/home/user"] for disk in vm.guest().devices.disk}
        gate = evaluate_start_gate(
            conn,
            vm.dom,
            vm.guest(),
            vm.record,
            [],
            hostfs=hostfs,
            checker=_checker(closed, asked),
        )
        assert not asked
        assert not gate.access_problems
        assert not [item for item in gate.items if item.check_id.startswith("start-access")]


@pytest.mark.usefixtures("xml_backend")
@pytest.mark.parametrize("variant", [VARIANT_MAIN, VARIANT_REMOTE])
def test_bluevm_provisioning_media_names(tmp_path, variant):
    """
    A drive holds the recorded ISO under any of its names: when Create makes
    the record, at the start gate and in the finalization
    """
    image = tmp_path / "images" / "win.iso"
    image.parent.mkdir()
    image.write_bytes(b"data")
    link = tmp_path / "link.iso"
    link.symlink_to(image)
    other = tmp_path / "other.iso"
    other.write_bytes(b"data")
    conn = wizard_conn(variant)
    xml = _install_xml(conn)
    dom = conn.defineXML(xml)

    def holding(path):
        """The install build with ``path`` in the Windows drive sda"""
        return parse_guest(conn, _replace_once(xml, 'file="%s"' % WINDOWS_ISO, 'file="%s"' % path))

    def check(first, second, same):
        targets = ["sda", "sdb"] if same else ["sdb"]
        # The user chose ``first``, and the drive holds ``second``
        guest = holding(second)
        record = new_record(guest, reference_options(install_iso=str(first)), now=NOW)
        assert [medium.target for medium in record.media] == targets
        # The record names ``first``, and the drive holds ``second`` now
        record = new_record(holding(first), now=NOW)
        assert [medium.target for medium in record.media] == ["sda", "sdb"]
        items = evaluate_start_gate(conn, dom, guest, record, []).items
        found = [item.check_id for item in items if item.check_id.startswith("start-media:")]
        assert found == ["start-media:" + target for target in targets]
        plan = plan_finalization(guest, record)
        removals = [change for change in plan.changes if change.kind == CHANGE_REMOVE_CDROM]
        assert [change.device.target for change in removals] == targets
        kept = [text for text in plan.notices if "not the ISO blueVM attached" in text]
        assert len(kept) == (0 if same else 1)

    for name in (WINDOWS_ISO, "/" + WINDOWS_ISO, IMAGES + "/Win11_24H2_x64.iso"):
        check(WINDOWS_ISO, name, True)
        check(name, WINDOWS_ISO, True)
    check(WINDOWS_ISO, OTHER_ISO, False)
    check(image, other, False)
    # The links of this computer say nothing about a remote host
    check(image, link, variant == VARIANT_MAIN)
    check(link, image, variant == VARIANT_MAIN)


def _pci_case(case_id, functions, check_id, status):
    return pytest.param(functions, check_id, status, id=case_id)


_VFIO_GPU = (GPU, "vfio-pci", "0", True)

# functions: (address, driver, boot_vga, managed), with the vendor and class
# of PCI_FUNCTIONS. A driver of None leaves the device out of sysfs, and ""
# leaves its driver link out.
_PCI_TABLE = [
    _pci_case(
        "display-nouveau-managed",
        [(GPU, "nouveau", "0", True)],
        "start-gpu-driver:" + GPU,
        STATUS_ERROR,
    ),
    _pci_case("display-vfio", [_VFIO_GPU], "start-hostdev:" + GPU, STATUS_OK),
    _pci_case(
        "slot-audio-managed",
        [_VFIO_GPU, (GPU_AUDIO, "snd_hda_intel", None, True)],
        "start-hostdev:" + GPU_AUDIO,
        STATUS_WARNING,
    ),
    _pci_case(
        "slot-audio-unmanaged",
        [(GPU, "vfio-pci", "0", False), (GPU_AUDIO, "snd_hda_intel", None, False)],
        "start-hostdev:" + GPU_AUDIO,
        STATUS_ERROR,
    ),
    _pci_case("igpu-amdgpu", [(IGPU, "amdgpu", "0", True)], "start-hostdev:" + IGPU, STATUS_ERROR),
    _pci_case(
        "igpu-amdgpu-unmanaged",
        [(IGPU, "amdgpu", "0", False)],
        "start-hostdev:" + IGPU,
        STATUS_ERROR,
    ),
    _pci_case(
        "igpu-audio-outside-gpu-slot",
        [_VFIO_GPU, (IGPU_AUDIO, "snd_hda_intel", None, True)],
        "start-hostdev:" + IGPU_AUDIO,
        STATUS_ERROR,
    ),
    _pci_case("nvme", [(NVME, "nvme", None, True)], "start-hostdev:" + NVME, STATUS_ERROR),
    _pci_case(
        "nvme-unmanaged", [(NVME, "nvme", None, False)], "start-hostdev:" + NVME, STATUS_ERROR
    ),
    _pci_case(
        "usb-controller", [(USB, "xhci_hcd", None, True)], "start-hostdev:" + USB, STATUS_ERROR
    ),
    _pci_case("no-driver-managed", [(GPU, "", "0", True)], "start-hostdev:" + GPU, STATUS_OK),
    _pci_case("no-driver-unmanaged", [(GPU, "", "0", False)], "start-hostdev:" + GPU, STATUS_ERROR),
    _pci_case(
        "pci-stub-managed", [(GPU, "pci-stub", "0", True)], "start-hostdev:" + GPU, STATUS_OK
    ),
    _pci_case(
        "display-unmanaged-host-driver",
        [(GPU, "nouveau", "0", False)],
        "start-gpu-driver:" + GPU,
        STATUS_ERROR,
    ),
    _pci_case("boot-vga", [(GPU, "vfio-pci", "1", True)], "start-boot-vga:" + GPU, STATUS_ERROR),
    _pci_case("missing-in-sysfs", [(GPU, None, None, True)], "start-hostdev:" + GPU, STATUS_ERROR),
]


@pytest.mark.parametrize(("functions", "check_id", "status"), _PCI_TABLE)
def test_bluevm_provisioning_gate_pci_functions(tmp_path, functions, check_id, status):
    """SAF-02: what each PCI function of the VM means for the host"""
    conn = wizard_conn()
    tree = FakeHostTree(tmp_path)
    devices = ""
    for address, driver, boot_vga, managed in functions:
        if driver is not None:
            tree.fixture_device(address, driver, boot_vga)
        devices += _hostdev_xml(address, managed)
    items = readiness_items(conn, _mini_guest(conn, devices), [], hostfs=tree.hostfs)
    item = _item(items, check_id)
    assert item.status == status, item.detail
    if check_id.startswith("start-gpu-driver:"):
        assert item.driver == functions[0][1]
        assert "bound to vfio-pci" in item.advice
    # Only the NVIDIA GPU's slot is ever advised to go to vfio-pci: the
    # host's iGPU, disks and USB controllers stay with the host
    for found in items:
        if not found.check_id.endswith(("0000:01:00.0", "0000:01:00.1")):
            assert "vfio-pci" not in (found.advice or ""), found.check_id
            assert "at boot" not in found.detail, found.check_id


_CARD = "NVIDIA GeForce RTX 3070 Ti (0000:01:00)"
_BIND = (
    "Run 'sudo bluevm-host setup-vfio' in a terminal, then restart the computer. The blueVM guide "
    "explains the step in 'Prepare the GPU for the VM'."
)


def test_bluevm_provisioning_gate_pci_details(tmp_path):
    conn = wizard_conn()
    tree = FakeHostTree(tmp_path)
    tree.fixture_device(GPU, "nouveau", "0")
    tree.fixture_device(IGPU, "amdgpu", "1")
    incomplete = (
        "<hostdev mode='subsystem' type='pci' managed='yes'><source>"
        "<address domain='0x0000' bus='0x07' function='0x0'/></source></hostdev>"
    )
    guest = _mini_guest(conn, _hostdev_xml(GPU) + _hostdev_xml(IGPU) + incomplete)
    items = readiness_items(conn, guest, [], hostfs=tree.hostfs)
    assert _item(items, "start-hostdev:invalid").status == STATUS_ERROR
    item = _item(items, "start-gpu-driver:" + GPU)
    assert "The host driver nouveau uses the GPU function 0000:01:00.0" in item.detail
    assert item.title == _CARD
    assert item.advice.startswith(
        "The host driver nouveau uses the NVIDIA card. Before the VM can start"
    )
    igpu = _item(items, "start-hostdev:" + IGPU)
    assert igpu.title == "PCI device 0000:0a:00.0"
    assert "The host driver amdgpu uses 0000:0a:00.0 (PCI class 0x030000)" in igpu.detail
    assert "Remove it in the VM details." in igpu.detail
    assert igpu.advice is None
    boot = _item(items, "start-boot-vga:" + IGPU)
    assert boot.status == STATUS_ERROR
    assert "Make the integrated GPU the primary display" in boot.detail

    # The Host Check's advice for the GPU's slot replaces the guide's step
    binding = _ActionResult("gpu-binding:" + GPU_AUDIO, STATUS_WARNING, "GPU", "x", action="do it")
    items = readiness_items(conn, guest, [binding], hostfs=tree.hostfs)
    assert _item(items, "start-gpu-driver:" + GPU).advice == (
        "The host driver nouveau uses the NVIDIA card. "
        "The Host Check shows how to change that: do it"
    )
    # Without a HostFS nothing is read: one INFO item per function
    pair = _mini_guest(conn, _hostdev_xml(GPU) + _hostdev_xml(GPU_AUDIO))
    items = readiness_items(conn, pair, [])
    assert _item(items, "start-hostdev:" + GPU).status == STATUS_INFO
    assert _item(items, "start-hostdev:" + GPU_AUDIO).status == STATUS_INFO


@pytest.mark.parametrize(
    ("driver", "audio_driver", "managed", "details"),
    [
        (
            "nouveau",
            "snd_hda_intel",
            False,
            [
                "The host driver nouveau uses 0000:01:00.0, and libvirt does not take it for this "
                "VM.",
                "The host driver snd_hda_intel uses 0000:01:00.1, and libvirt does not take it for "
                "this VM.",
            ],
        ),
        (
            "nouveau",
            "vfio-pci",
            True,
            [
                "The host driver nouveau uses the GPU function 0000:01:00.0. libvirt would unbind "
                "it when the VM starts, and doing that while the desktop runs can freeze the host.",
            ],
        ),
        (
            "",
            "",
            False,
            [
                "libvirt does not bind 0000:01:00.0 to vfio-pci for this VM.",
                "libvirt does not bind 0000:01:00.1 to vfio-pci for this VM.",
            ],
        ),
    ],
    ids=["unmanaged", "managed", "no-driver"],
)
def test_bluevm_provisioning_gate_card(tmp_path, driver, audio_driver, managed, details):
    """gui-9: the start check names the card and the command, and does it once for all functions"""
    conn = wizard_conn()
    vm = _define_vm(conn)
    tree = FakeHostTree(tmp_path)
    tree.fixture_device(GPU, driver, "0")
    tree.fixture_device(GPU_AUDIO, audio_driver)
    tree.fixture_device(USB, "xhci_hcd")
    guest = vm.guest()
    for hostdev in guest.devices.hostdev:
        hostdev.managed = managed

    def errors(results=()):
        gate = evaluate_start_gate(
            conn, vm.dom, guest, vm.record, list(results), hostfs=tree.hostfs, checker=_checker()
        )
        return [item for item in gate.blocking if item.check_id.endswith((GPU, GPU_AUDIO))]

    items = errors()
    assert [item.detail for item in items] == details
    assert {(item.title, item.advice) for item in items} == {(_CARD, _BIND)}
    # The Host Check knows better, for example which card to name
    binding = CheckResult("gpu-binding:" + GPU, STATUS_WARNING, "GPU", "x", "Run the step.")
    assert all(item.advice.endswith(": Run the step.") for item in errors([binding]))


@pytest.mark.parametrize(
    ("name", "title"),
    [
        ("GA104 [GeForce RTX 3070 Ti]", _CARD),
        ("GeForce RTX Graphics", "NVIDIA GeForce RTX Graphics (0000:01:00)"),
        (None, "NVIDIA 10de:2482 (0000:01:00)"),
        # libvirt does not list the card
        ("", "PCI device 0000:01:00.1"),
    ],
    ids=["box", "one-name", "no-name", "not-listed"],
)
def test_bluevm_provisioning_gate_card_name(tmp_path, monkeypatch, name, title):
    """gui-9: the name on the box of the card, also for its audio function"""
    conn = wizard_conn()
    tree = FakeHostTree(tmp_path)
    tree.fixture_device(GPU, "vfio-pci", "0")
    tree.fixture_device(GPU_AUDIO, "snd_hda_intel")
    devices = read_pci_devices(conn)
    gpu = devices[PCIAddress.from_string(GPU)]
    if name == "":
        del devices[gpu.address]
    else:
        gpu.product_name = name
    monkeypatch.setattr(provisioning, "read_pci_devices", lambda _conn: devices)
    guest = _mini_guest(conn, _hostdev_xml(GPU, False) + _hostdev_xml(GPU_AUDIO, False))
    items = readiness_items(conn, guest, [], hostfs=tree.hostfs)
    assert _item(items, "start-hostdev:" + GPU_AUDIO).title == title


@pytest.mark.parametrize("variant", [VARIANT_MAIN, VARIANT_REMOTE])
def test_bluevm_provisioning_gate_card_user(variant):
    """
    gui-18: libvirt refuses a start while another VM runs with the card, and
    nothing said which VM that is
    """
    conn = wizard_conn(variant)
    vm = _define_vm(conn)
    card = _hostdev_xml(GPU) + _hostdev_xml(GPU_AUDIO)
    user = _define_other_vm(conn, card, name="win11-b")

    def users():
        gate = evaluate_start_gate(conn, vm.dom, vm.guest(), vm.record, [])
        return [item for item in gate.items if item.check_id.startswith("start-card-user:")]

    # It has the card, but it does not run with it
    assert users() == []
    user.create()
    # Once for the card, not once for each of its functions
    [item] = users()
    assert item == GateItem(
        "start-card-user:" + GPU,
        STATUS_ERROR,
        _CARD,
        "The VM win11-b uses this card and runs now. Shut it down first.",
    )
    # The VM itself is no other VM
    vm.dom.create()
    assert len(users()) == 1
    user.destroy()
    assert users() == []
    # One function is enough, and each VM that has one is named
    for name, uuid, address in (("win11-b", OTHER_UUID, GPU), ("win11-c", COPY_UUID, GPU_AUDIO)):
        xml = _other_vm_xml(_hostdev_xml(address), name).replace(OTHER_UUID, uuid)
        conn.defineXML(xml).create()
    assert sorted(item.detail for item in users()) == [
        "The VM win11-b uses this card and runs now. Shut it down first.",
        "The VM win11-c uses this card and runs now. Shut it down first.",
    ]


def test_bluevm_provisioning_gate_card_user_others(monkeypatch):
    """gui-18: a VM that runs with another device, or is gone meanwhile, does not count"""
    conn = wizard_conn()
    vm = _define_vm(conn)
    other = _define_other_vm(conn, _hostdev_xml(USB), running=True)
    gate = evaluate_start_gate(conn, vm.dom, vm.guest(), vm.record, [])
    assert "start-card-user:" not in " ".join(item.check_id for item in gate.items)

    other.destroy()
    _define_other_vm(conn, _hostdev_xml(GPU_AUDIO), running=True)
    gate = evaluate_start_gate(conn, vm.dom, vm.guest(), vm.record, [])
    # One function is enough
    assert _item(gate.items, "start-card-user:" + GPU_AUDIO).status == STATUS_ERROR
    describe = libvirt.virDomain.XMLDesc

    def gone(dom, *args):
        if dom.name() == OTHER_VM:
            raise libvirt_error(libvirt.VIR_ERR_NO_DOMAIN, "no domain")
        return describe(dom, *args)

    monkeypatch.setattr(libvirt.virDomain, "XMLDesc", gone)
    gate = evaluate_start_gate(conn, vm.dom, vm.guest(), vm.record, [])
    assert "start-card-user:" not in " ".join(item.check_id for item in gate.items)


# S7N-01: what replaces the way to vfio-pci for a card with a USB controller
USB_ADVICE = (
    "This card has a USB controller of its own, which some cards use for a USB-C port. The host "
    "takes the controller at every boot, so a restart does not help, and blueVM cannot give such a "
    "card to a VM yet. Take this card out of the VM: in the VM details, remove every PCI device "
    "whose address starts with 0000:01:00."
)
GPU_USB, GPU_SERIAL = "0000:01:00.2", "0000:01:00.3"


def _usb_card(tree, driver="xhci_hcd", others=("nouveau", "snd_hda_intel"), pci_class=0x0C0330):
    """A GPU with four functions, as cards with a USB-C port have"""
    for address, name in zip((GPU, GPU_AUDIO), others):
        tree.fixture_device(address, name)
    tree.pci_device(GPU_USB, pci_class, driver, None, 0x10DE)
    tree.pci_device(GPU_SERIAL, 0x0C8000, "nvidia-gpu", None, 0x10DE)


def _slot_items(conn, tree, managed, addresses=(GPU, GPU_AUDIO, GPU_USB, GPU_SERIAL), results=()):
    """{address: (kind of the id, status, detail, advice)} of the PCI devices of a VM"""
    guest = _mini_guest(conn, "".join(_hostdev_xml(address, managed) for address in addresses))
    found = {}
    for item in readiness_items(conn, guest, list(results), hostfs=tree.hostfs):
        kind, _sep, address = item.check_id.partition(":")
        if kind in ("start-gpu-driver", "start-hostdev"):
            found[address] = (kind, item.status, item.detail, item.advice)
    assert list(found) == list(addresses)
    return found


def test_bluevm_provisioning_gate_usb_card(tmp_path):
    """
    S7N-01: nobody binds a GPU with a USB controller at boot, and without
    that controller the IOMMU group cannot be used. So neither setup-vfio nor
    the removal of one function is a way out.
    """
    conn = wizard_conn()
    tree = FakeHostTree(tmp_path)
    _usb_card(tree)
    text = "The host driver %s uses %s, and libvirt does not take it for this VM."
    binding = CheckResult("gpu-binding:" + GPU, STATUS_ERROR, "GPU", "x", "Buy another.", "a")
    for results in ((), [binding]):
        assert _slot_items(conn, tree, False, results=results) == {
            address: (kind, STATUS_ERROR, text % (driver, address), USB_ADVICE)
            for address, kind, driver in (
                (GPU, "start-gpu-driver", "nouveau"),
                (GPU_AUDIO, "start-hostdev", "snd_hda_intel"),
                (GPU_USB, "start-hostdev", "xhci_hcd"),
                (GPU_SERIAL, "start-hostdev", "nvidia-gpu"),
            )
        }
    # Two functions that the VM leaves out count as well
    found = _slot_items(conn, tree, False, (GPU, GPU_AUDIO))
    assert [advice for _kind, _status, _detail, advice in found.values()] == [USB_ADVICE] * 2

    # A VM from before slice W0, or one edited by hand. Its audio function is
    # not what keeps it from starting.
    found = _slot_items(conn, tree, True)
    text = (
        "The host driver %s uses %s (PCI class 0x%06x). It may hold this computer's display, disk, "
        "keyboard or network, so blueVM does not give it to the VM."
    )
    assert found[GPU][:2] == ("start-gpu-driver", STATUS_ERROR)
    assert found[GPU][2].endswith("doing that while the desktop runs can freeze the host.")
    assert found[GPU][3] == USB_ADVICE
    assert (found[GPU_AUDIO][1], found[GPU_AUDIO][3]) == (STATUS_WARNING, None)
    for address, driver, pci_class in (
        (GPU_USB, "xhci_hcd", 0x0C0330),
        (GPU_SERIAL, "nvidia-gpu", 0x0C8000),
    ):
        detail = text % (driver, address, pci_class)
        assert found[address] == ("start-hostdev", STATUS_ERROR, detail, USB_ADVICE)

    # U-2: the controller can be any function of the card
    tree.remove("/sys/bus/pci/devices/" + GPU_USB)
    tree.pci_device("0000:01:00.7", 0x0C0330, "xhci_hcd", None, 0x10DE)
    assert _slot_items(conn, tree, False, (GPU,))[GPU][3] == USB_ADVICE


def test_bluevm_provisioning_gate_boot_display(tmp_path):
    """
    U-1: the firmware settings are the way out for a card on which the
    computer shows its picture, but not for one that no VM can have
    """
    conn = wizard_conn()
    tree = FakeHostTree(tmp_path)
    must_stay = "The firmware uses 0000:01:00.0 as its boot display. It must stay with the host."
    setting = " Make the integrated GPU the primary display in the firmware setup."

    def boot_display():
        tree.fixture_device(GPU, "vfio-pci", "1")
        guest = _mini_guest(conn, _hostdev_xml(GPU, False))
        items = readiness_items(conn, guest, [], hostfs=tree.hostfs)
        item = _item(items, "start-boot-vga:" + GPU)
        assert (item.status, item.title) == (STATUS_ERROR, "Boot display " + GPU)
        return item.detail, item.advice

    assert boot_display() == (must_stay + setting, None)
    _usb_card(tree)
    assert boot_display() == (must_stay, USB_ADVICE)
    _usb_card(tree, "vfio-pci")
    assert boot_display() == (must_stay + setting, None)


@pytest.mark.parametrize("driver", ["xhci_hcd", "pci-stub", None])
def test_bluevm_provisioning_gate_usb_card_drivers(tmp_path, driver):
    """
    The next boot gives the controller to the host again, also when nothing
    or pci-stub has it now. libvirt can take it from there all the same.
    """
    conn = wizard_conn()
    tree = FakeHostTree(tmp_path)
    _usb_card(tree, driver, others=("vfio-pci", None))
    bound = ("start-hostdev", STATUS_OK, "The device is bound to vfio-pci.", None)
    not_bound = "libvirt does not bind %s to vfio-pci for this VM."
    if driver == "xhci_hcd":
        port = "The host driver xhci_hcd uses %s, and libvirt does not take it for this VM."
    else:
        port = not_bound
    assert _slot_items(conn, tree, False, (GPU, GPU_AUDIO, GPU_USB)) == {
        GPU: bound,
        GPU_AUDIO: ("start-hostdev", STATUS_ERROR, not_bound % GPU_AUDIO, USB_ADVICE),
        GPU_USB: ("start-hostdev", STATUS_ERROR, port % GPU_USB, USB_ADVICE),
    }
    if driver != "xhci_hcd":
        free = "No host driver uses the device. libvirt binds it to vfio-pci when the VM starts."
        free = ("start-hostdev", STATUS_OK, free, None)
        assert _slot_items(conn, tree, True, (GPU, GPU_AUDIO, GPU_USB)) == {
            GPU: bound,
            GPU_AUDIO: free,
            GPU_USB: free,
        }


def test_bluevm_provisioning_gate_no_usb_card(tmp_path):
    """Cards that setup-vfio can bind keep the way there, whatever is beside them"""
    conn = wizard_conn()
    tree = FakeHostTree(tmp_path)
    guide = gpu_handoff_text((), GPU, "nouveau")
    remove = (
        "The host driver %s uses %s (PCI class 0x%06x). It may hold this computer's display, disk, "
        "keyboard or network, so blueVM does not give it to the VM. Remove it in the VM details."
    )

    def advice():
        return _slot_items(conn, tree, False, (GPU,))[GPU][3]

    # A USB controller of the computer
    tree.fixture_device(GPU, "nouveau")
    tree.fixture_device(USB, "xhci_hcd")
    assert advice() == guide
    # Somebody else has bound that of the card, or it is none
    _usb_card(tree, "vfio-pci")
    assert advice() == guide
    _usb_card(tree, pci_class=0x0C8000)
    assert advice() == guide
    # Its other functions go one by one, in a VM from before slice W0
    detail = remove % ("nvidia-gpu", GPU_SERIAL, 0x0C8000)
    found = _slot_items(conn, tree, True, (GPU, GPU_SERIAL))[GPU_SERIAL]
    assert found == ("start-hostdev", STATUS_ERROR, detail, None)
    # A card of another maker, which has no way there at all
    _usb_card(tree)
    assert advice() == USB_ADVICE
    tree.pci_device(GPU, 0x030000, "amdgpu", None, 0x1002)
    detail = remove % ("amdgpu", GPU, 0x030000)
    found = _slot_items(conn, tree, False, (GPU,))[GPU]
    assert found == ("start-hostdev", STATUS_ERROR, detail, None)


def test_bluevm_provisioning_gpu_handoff_text():
    iommu = CheckResult(hostcheck.CHECK_GPU_IOMMU_PREFIX + GPU, STATUS_OK, "GPU", "ready", "advice")
    binding = CheckResult("gpu-binding:" + GPU, STATUS_WARNING, "GPU", "x", "Run the step.")
    other = CheckResult("gpu-binding:0000:04:00.0", STATUS_WARNING, "GPU", "x", "Not this one.")
    text = gpu_handoff_text([iommu, other, binding], GPU_AUDIO, "nouveau")
    assert text == (
        "The host driver nouveau uses the NVIDIA card. The Host Check shows how to change that: "
        "Run the step."
    )
    guide = gpu_handoff_text([iommu, other], GPU, None)
    assert guide.startswith("Before the VM can start, the card must be bound to vfio-pci")
    assert "run 'sudo bluevm-host setup-vfio' in a terminal on the host" in guide
    assert "'Prepare the GPU for the VM'" in guide
    assert gpu_handoff_text(None, "not an address", "") == guide
    # The start check names the driver itself (gui-9)
    assert gpu_handoff_text([iommu, other], GPU, "nouveau", created=True) == _BIND
    assert gpu_handoff_text([binding], GPU, "nouveau", created=True) == text
    # A card that nothing binds at boot, whatever a result says
    assert gpu_handoff_text([binding], GPU_AUDIO, "nouveau", host_usb=True) == USB_ADVICE


def test_bluevm_provisioning_gate_remote_reads_nothing(monkeypatch):
    """T-10: a remote connection reads no host file and needs the acknowledgement"""

    def no_local_hostfs(*args, **kwargs):
        pytest.fail("local_hostfs() was called for a remote connection: %r %r" % (args, kwargs))

    monkeypatch.setattr(provisioning, "local_hostfs", no_local_hostfs)
    conn = wizard_conn(VARIANT_REMOTE)
    vm = _define_vm(conn)
    recording = RecordingHostFS()
    guest = vm.guest()
    items = readiness_items(conn, guest, [], hostfs=recording)
    gate = evaluate_start_gate(conn, vm.dom, guest, vm.record, [], hostfs=recording)
    status = hugepage_status(conn, hostfs=recording)
    assert not recording.calls
    assert _item(items, "start-hostdev-remote").status == STATUS_INFO
    assert _item(gate.items, "start-hostdev-remote").status == STATUS_INFO
    assert gate.needs_ack
    assert status == HugepageStatus(2048, 7, "freepages")

    seen = []

    def host_checks(_conn, hostfs="unset"):
        seen.append(hostfs)
        return []

    monkeypatch.setattr(hostcheck, "run_host_checks", host_checks)
    start_vm(conn, vm.dom, vm.record, gate, acknowledged=True, hostfs=recording, now=LATER)
    assert seen == [None]
    assert not recording.calls
    assert vm.dom.isActive()


@pytest.mark.parametrize(
    ("free", "reserved", "status"),
    [
        (12288, 0, STATUS_OK),
        (12287, 0, STATUS_WARNING),
        (12388, 101, STATUS_WARNING),
        (12388, 100, STATUS_OK),
    ],
)
def test_bluevm_provisioning_gate_hugepages(tmp_path, free, reserved, status):
    """24 GiB in 2 MiB pages is 12288 pages; reserved pages are not free"""
    conn = wizard_conn()
    tree = FakeHostTree(tmp_path, free_pages=free, resv_pages=reserved)
    guest = _mini_guest(conn, hugepages=True, memory_kib=24 * 1024 * 1024)
    item = _item(readiness_items(conn, guest, [], hostfs=tree.hostfs), "start-hugepages")
    assert item.status == status
    assert "the VM needs 24 GiB." in item.detail
    # gui-4: right with and without the hook, which only root can see
    text = (
        " The blueVM hook reserves them when the VM starts. If it is not installed yet, run "
        "'sudo bluevm-host install-hooks' once."
    )
    assert item.detail.endswith(text) == (status == STATUS_WARNING)
    hook = CheckResult(CHECK_HOOK, STATUS_OK, "Hook", "installed")
    item = _item(readiness_items(conn, guest, [hook], hostfs=tree.hostfs), "start-hugepages")
    assert item.status == (STATUS_OK if status == STATUS_OK else STATUS_INFO)
    assert "install" not in item.detail


@pytest.mark.parametrize("state", ["missing", "installed", "old", "unknown"])
def test_bluevm_provisioning_gate_hugepages_hook(tmp_path, state):
    """gui-4: what the check of the hook as root says decides the text"""
    conn = wizard_conn()
    env = fakes.make_env(tmp_path / "host", euid=1000 if state == "unknown" else 0)
    build = fakes.SysfsBuilder(env.root, env)
    path = os.path.join(REPO, "virtinst", "bluevm", "qemuhook.py")
    with open(path, "rb") as f:
        data = f.read()
    if state in ("installed", "old"):
        build.write(hooks.HOOK_PATH, data + (b"# old\n" if state == "old" else b""), 0o755)
    elif state == "unknown":
        build.mkdir("/etc/libvirt", 0o700)
    results = hooks.check_hook(env, None)
    tree = FakeHostTree(tmp_path / "tree")
    guest = _mini_guest(conn, hugepages=True, memory_kib=24 * 1024 * 1024)
    item = _item(readiness_items(conn, guest, results, hostfs=tree.hostfs), "start-hugepages")
    start = (
        "The host has 0 bytes free in huge pages; the VM needs 24 GiB. The blueVM hook reserves "
        "them when the VM starts"
    )
    if state == "missing":
        assert (item.status, item.detail) == (STATUS_ERROR, start + ", but it is not installed.")
        assert item.advice == "Run 'sudo bluevm-host install-hooks' once in a terminal."
    elif state == "installed":
        assert (item.status, item.detail, item.advice) == (STATUS_INFO, start + ".", None)
    else:
        assert item.status == STATUS_WARNING
        assert item.detail == (
            start + ". If it is not installed yet, run 'sudo bluevm-host install-hooks' once."
        )


def test_bluevm_provisioning_gate_hugepages_sources(tmp_path, monkeypatch):
    conn = wizard_conn()
    guest = _mini_guest(conn, hugepages=True, memory_kib=24 * 1024 * 1024)
    # The test driver: one NUMA cell with 7 free 2 MiB pages (T-12)
    assert conn.getInfo()[4] == 1
    pages = counting(conn, "getFreePages", monkeypatch)
    item = _item(readiness_items(conn, guest, []), "start-hugepages")
    assert item.status == STATUS_WARNING
    assert "The host has 14 MiB free in huge pages" in item.detail
    assert "blueVM counts 2 MiB pages here." in item.detail
    assert pages.calls == [([2048], 0, 1)]
    assert hugepage_status(conn) == HugepageStatus(2048, 7, "freepages")
    # blueVM installs its hook on this computer only: a remote host needs the
    # pages first, in whole GiB, and never less than the VM needs
    remote = wizard_conn(VARIANT_REMOTE)
    for more, gib in ((0, 24), (2048, 25)):
        guest = _mini_guest(remote, hugepages=True, memory_kib=24 * 1024 * 1024 + more)
        item = _item(readiness_items(remote, guest, []), "start-hugepages")
        assert item.status == STATUS_WARNING
        assert "'sudo bluevm-host hugepages alloc --gib %d' on the host" % gib in item.detail
        assert "hook" not in item.detail
    guest = _mini_guest(conn, hugepages=True, memory_kib=24 * 1024 * 1024)

    # Every NUMA cell of getInfo() counts: 100 + 101 free pages in two cells
    info = list(conn.getInfo())

    def per_cell(sizes, start, cells):
        return {cell: {sizes[0]: 100 + cell} for cell in range(start, start + cells)}

    monkeypatch.setattr(conn, "getInfo", lambda: info[:4] + [2] + info[5:])
    monkeypatch.setattr(conn, "getFreePages", per_cell)
    assert hugepage_status(conn) == HugepageStatus(2048, 201, "freepages")
    monkeypatch.setattr(conn, "getInfo", lambda: info)

    def no_pages(*args):
        raise libvirt_error(libvirt.VIR_ERR_NO_SUPPORT, "no free pages: %r" % (args,))

    monkeypatch.setattr(conn, "getFreePages", no_pages)
    assert _item(readiness_items(conn, guest, []), "start-hugepages").status == STATUS_INFO
    assert hugepage_status(conn) is None

    # A fake tree without Hugepagesize cannot tell either
    tree = FakeHostTree(tmp_path, free_pages=20000, hugepage_kib=None)
    item = _item(readiness_items(conn, guest, [], hostfs=tree.hostfs), "start-hugepages")
    assert item.status == STATUS_INFO
    # A 1 GiB page size
    tree = FakeHostTree(tmp_path / "1g", free_pages=24, hugepage_kib=1024 * 1024)
    assert hugepage_status(conn, tree.hostfs) == HugepageStatus(1024 * 1024, 24, "sysfs")
    item = _item(readiness_items(conn, guest, [], hostfs=tree.hostfs), "start-hugepages")
    assert item.status == STATUS_OK
    # A VM without huge pages
    item = _item(
        readiness_items(conn, _mini_guest(conn), [], hostfs=tree.hostfs), "start-hugepages"
    )
    assert item.status == STATUS_OK
    assert item.detail == "The VM does not use huge pages."


_GIB = 1024 * 1024


def _memory_host(tmp_path, total, available, free_pages=0):
    """A HostEnv with these sizes in KiB and this many free huge pages of 2 MiB"""
    env = fakes.make_env(tmp_path)
    build = fakes.SysfsBuilder(env.root, env)
    build.mkdir("/run")
    build.meminfo(total, available)
    build.hugepage_pool(2048, free_pages, free_pages)
    return env


@pytest.mark.parametrize("free_pages", [0, 1, 6144, 12287, 12288, 20000])
@pytest.mark.parametrize(("total", "available"), [(0, 0), (-1, 0), (0, -1), (0, -2049), (-1, -1)])
def test_bluevm_provisioning_gate_memory(tmp_path, total, available, free_pages):
    """
    gui-4: with the numbers around both limits, the gate says beforehand
    exactly what the hook says when the VM starts
    """
    conn = wizard_conn()
    vm = _define_vm(conn)
    domain = qemuhook.parse_domain(vm.dom.XMLDesc(0))
    # The least that a VM of 24 GiB starts with, without huge pages before
    needs = 24 * _GIB + domain.overhead_kib
    env = _memory_host(
        tmp_path,
        needs + qemuhook.HOST_MIN_KIB + total,
        needs + qemuhook.MIN_AVAILABLE_AFTER_KIB + available,
        free_pages,
    )
    gate = evaluate_start_gate(conn, vm.dom, vm.guest(), vm.record, [], hostfs=env.hostfs)
    try:
        qemuhook.prepare_pages(domain, env.pool_io, env.ledger, fakes.ListLog())
        code = None
    except qemuhook.HookError as e:
        code = e.code
    expected = {
        None: [],
        "low-memory": [("Memory", STATUS_WARNING)],
        "host-too-small": [("Memory", STATUS_ERROR)],
    }[code]
    found = [item for item in gate.items if item.check_id == "start-memory"]
    assert [(item.title, item.status) for item in found] == expected
    # Each refusal happens here, and none where the numbers fit
    if total < 0:
        assert code == "host-too-small"
    elif not available or free_pages >= 12288:
        assert code is None
    elif not free_pages:
        assert code == "low-memory"


def test_bluevm_provisioning_gate_memory_texts(tmp_path):
    """gui-4: how much is needed and there, and a way out that works"""
    conn = wizard_conn()
    vm = _define_vm(conn)

    def item(name, total, available, guest=None):
        env = _memory_host(tmp_path / name, total, available)
        gate = evaluate_start_gate(
            conn, vm.dom, guest or vm.guest(), vm.record, [], hostfs=env.hostfs
        )
        return _item(gate.items, "start-memory")

    # The reference host, with a browser open
    low = item("low", 32559108, 25 * _GIB)
    assert low.detail == ("The start needs 26.6 GiB of free memory, and only 25.0 GiB is free now.")
    assert low.advice == (
        "Close applications, for example the web browser, or restart the computer. Otherwise the "
        "start fails."
    )
    # One KiB is missing: the numbers differ all the same
    domain = qemuhook.parse_domain(vm.dom.XMLDesc(0))
    needs = 24 * _GIB + domain.overhead_kib + 2 * _GIB
    low = item("least", 32559108, needs - 1)
    assert low.detail == ("The start needs 26.6 GiB of free memory, and only 26.5 GiB is free now.")

    small = item("small", 24 * _GIB - 200000, 20 * _GIB)
    assert small.detail == (
        "The VM needs 24.0 GiB of memory, and QEMU about 0.6 GiB more. This computer has 23.8 GiB "
        "and must keep 4 GiB for itself, so the VM cannot start."
    )
    assert small.advice == (
        "In the VM details under Memory, lower Current allocation and then Maximum allocation to "
        "19456 MiB (19 GiB) or less."
    )
    # The hook takes that size, and no GiB more, also where one KiB decides
    edge = 24 * _GIB + domain.overhead_kib
    for total, fits in ((24 * _GIB - 200000, 19), (edge - 1, 19), (edge, 20)):
        advice = item(str(total), total, 20 * _GIB).advice
        assert advice.endswith(" to %d MiB (%d GiB) or less." % (fits * 1024, fits))
        for gib, refusal in ((fits, None), (fits + 1, "host-too-small")):
            numbers = qemuhook.capacity(
                {"MemTotal": total, "MemAvailable": total},
                qemuhook.Pool(0, 0, 0, 0, 0),
                qemuhook.pages_needed(gib * _GIB, 2048),
                2048,
                domain.overhead_kib,
            )
            assert numbers["refusal"] == refusal
    # No size fits
    assert item("tiny", 4 * _GIB, 3 * _GIB).advice is None


def test_bluevm_provisioning_gate_memory_unknown(tmp_path):
    """gui-4: without a number of the hook's rule the gate says nothing about it"""

    def items(conn, guest, tree):
        gate = evaluate_start_gate(conn, vm.dom, guest, vm.record, [], hostfs=tree.hostfs)
        return [item for item in gate.items if item.check_id == "start-memory"]

    conn = wizard_conn()
    vm = _define_vm(conn)
    tree = FakeHostTree(tmp_path)
    # Both numbers are too small for the VM
    full = "MemTotal: 1024 kB\nMemAvailable: 1024 kB\nHugepagesize: 2048 kB\n"
    tree.write("/proc/meminfo", full)
    assert len(items(conn, vm.guest(), tree)) == 1
    for name in ("MemTotal", "MemAvailable", "Hugepagesize"):
        tree.write("/proc/meminfo", full.replace(name, "Other"))
        assert not items(conn, vm.guest(), tree)
    tree.write("/proc/meminfo", full)
    # The hook looks at no VM without huge pages
    assert not items(conn, _mini_guest(conn), tree)
    # Pages of another size, whose pool this is not
    guest = vm.guest()
    xml = _replace_once(
        guest.get_xml(), "<hugepages/>", "<hugepages><page size='1' unit='G'/></hugepages>"
    )
    assert not items(conn, parse_guest(conn, xml), tree)
    # Another computer
    remote = wizard_conn(VARIANT_REMOTE)
    vm = _define_vm(remote)
    assert not items(remote, vm.guest(), tree)


def test_bluevm_provisioning_meminfo_and_boot_vga(tmp_path):
    text = "MemTotal:       32559108 kB\nHugepagesize:       2048 kB\nBroken:\nOdd: x kB\n"
    assert meminfo_value_kib(text, "Hugepagesize") == 2048
    assert meminfo_value_kib(text, "MemTotal") == 32559108
    assert meminfo_value_kib(text, "Broken") is None
    assert meminfo_value_kib(text, "Odd") is None
    assert meminfo_value_kib(text, "Missing") is None
    assert meminfo_value_kib(None, "MemTotal") is None

    tree = FakeHostTree(tmp_path)
    tree.pci_device(PCIAddress(0, 1, 0, 0), 0x030000, "vfio-pci", "1")
    tree.pci_device(PCIAddress(0, 0x0A, 0, 0), 0x030000, "amdgpu", "0")
    tree.pci_device(PCIAddress(0, 1, 0, 1), 0x040300, "snd_hda_intel", None)
    assert boot_vga_state(tree.hostfs, PCIAddress(0, 1, 0, 0)) is True
    assert boot_vga_state(tree.hostfs, PCIAddress(0, 0x0A, 0, 0)) is False
    assert boot_vga_state(tree.hostfs, PCIAddress(0, 1, 0, 1)) is False
    assert boot_vga_state(tree.hostfs, PCIAddress(0, 9, 0, 0)) is None
    assert boot_vga_state(None, PCIAddress(0, 1, 0, 0)) is None


def test_bluevm_provisioning_gate_disks(monkeypatch, tmp_path):
    """SAF-01: no start with a disk or partition of the host"""
    conn = wizard_conn()
    link = str(tmp_path / "disk.img")
    devices = (
        "<disk type='block' device='disk'><source dev='/dev/nvme0n1'/>"
        "<target dev='vdb' bus='virtio'/></disk>"
        "<disk type='file' device='disk'><source file='/dev/bluevm-vg/winpart'/>"
        "<target dev='vdc' bus='virtio'/></disk>"
        "<disk type='block' device='disk'><source dev='/dev/sr0'/>"
        "<target dev='vdd' bus='virtio'/><readonly/></disk>"
        "<disk type='file' device='disk'><source file='%s'/>"
        "<target dev='vde' bus='virtio'/></disk>"
        "<disk type='file' device='disk'><source file='%s'/>"
        "<target dev='vda' bus='virtio'/></disk>"
        "<disk type='block' device='lun'><source dev='/dev/sdb'/>"
        "<target dev='sdc' bus='scsi'/></disk>"
        "<disk type='block' device='cdrom'><source dev='/dev/sr1'/>"
        "<target dev='sdd' bus='sata'/><readonly/></disk>"
        "<hostdev mode='subsystem' type='scsi'><source><adapter name='scsi_host0'/>"
        "<address bus='0' target='0' unit='0'/></source></hostdev>"
        "<hostdev mode='capabilities' type='storage'><source><block>/dev/sdf1</block>"
        "</source></hostdev>"
        "<hostdev mode='subsystem' type='scsi_host'><source protocol='vhost' "
        "wwpn='naa.5001405df3e54061'/></hostdev>"
        "<hostdev mode='subsystem' type='usb'><source><vendor id='0x046d'/>"
        "<product id='0xc52b'/></source></hostdev>"
    ) % (link, EXISTING_DISK)
    real_realpath = os.path.realpath

    def realpath(path, *args, **kwargs):
        # A symlink to a partition, without touching the real /dev
        if path == link:
            return "/dev/nvme0n1p3"
        return real_realpath(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", realpath)
    guest = _mini_guest(conn, devices)
    items = readiness_items(conn, guest, [])
    disks = [item for item in items if item.check_id.startswith("start-disk:")]
    assert sorted(item.check_id for item in disks) == [
        "start-disk:scsi-1",
        "start-disk:scsi_host-3",
        "start-disk:sdc",
        "start-disk:storage-2",
        "start-disk:vdb",
        "start-disk:vdc",
        "start-disk:vde",
    ]
    assert all(item.status == STATUS_ERROR for item in disks)
    assert "can destroy Fedora" in _item(items, "start-disk:vdb").detail
    # SCSI and storage host devices count too (SAF-01)
    for kind, number in (("scsi", 1), ("storage", 2), ("scsi_host", 3)):
        detail = _item(items, "start-disk:%s-%d" % (kind, number)).detail
        assert "The VM has a %s host device." % kind in detail
        assert "can destroy Fedora" in detail
    usb = _item(items, "start-usb:0x046d:0xc52b")
    assert usb.status == STATUS_WARNING

    # On a remote connection only the text of the path counts
    remote = wizard_conn(VARIANT_REMOTE)
    items = readiness_items(remote, parse_guest(remote, guest.get_xml()), [])
    remote_disks = sorted(
        item.check_id for item in items if item.check_id.startswith("start-disk:")
    )
    assert remote_disks == [
        "start-disk:scsi-1",
        "start-disk:scsi_host-3",
        "start-disk:sdc",
        "start-disk:storage-2",
        "start-disk:vdb",
        "start-disk:vdc",
    ]


def _start_disk_errors(conn, devices):
    """The targets of the disks that keep the VM from starting"""
    items = readiness_items(conn, _mini_guest(conn, devices), [])
    items = [item for item in items if item.check_id.startswith("start-disk:")]
    assert all(item.status == STATUS_ERROR for item in items)
    return [item.check_id.partition(":")[2] for item in items]


@pytest.mark.usefixtures("xml_backend")
def test_bluevm_provisioning_gate_disk_spellings(tmp_path, monkeypatch):
    """SAF-01: a device is one under any name, and another path is not"""
    link = tmp_path / "disk.img"
    link.symlink_to("/dev/bluevm-no-such-disk")
    folder = tmp_path / "devices"
    folder.symlink_to("/dev")
    image = tmp_path / "image.qcow2"
    image.write_bytes(b"data")
    for conn in (wizard_conn(), wizard_conn(VARIANT_REMOTE)):
        for path in ("/dev", "//dev/sdz9", "/dev//sdz9", "/dev/./sdz9", "/x/../dev/sdz9"):
            assert _start_disk_errors(conn, _disk_xml(path)) == ["vda"], path
        for path in ("/devel/x.img", "/images/dev/sdz9", "/dev/../images/x.img", image):
            assert _start_disk_errors(conn, _disk_xml(path)) == [], path
        # The links of this computer say nothing about a remote host
        expected = [] if conn.is_remote() else ["vda"]
        for path in (link, folder / "bluevm-no-such-disk"):
            assert _start_disk_errors(conn, _disk_xml(path)) == expected, path
        # A disk without a path is no device yet
        empty = "<disk type='file' device='disk'><target dev='vda' bus='virtio'/></disk>"
        assert _start_disk_errors(conn, empty) == []

    # A device node outside /dev; making a real one needs root
    for kind in ("S_ISBLK", "S_ISCHR"):
        with monkeypatch.context() as patch:
            patch.setattr(stat, kind, stat.S_ISREG)
            assert _start_disk_errors(wizard_conn(), _disk_xml(image)) == ["vda"]
            assert _start_disk_errors(wizard_conn(VARIANT_REMOTE), _disk_xml(image)) == []


@pytest.mark.parametrize(
    ("managed", "hook", "expected"),
    [(True, False, True), (True, True, False), (False, False, False), (False, True, False)],
)
def test_bluevm_provisioning_start_paths_unguarded(managed, hook, expected):
    conn = wizard_conn()
    guest = _mini_guest(conn, _hostdev_xml(GPU, managed) + _hostdev_xml(GPU_AUDIO, managed))
    results = [CheckResult(CHECK_HOOK, STATUS_OK if hook else STATUS_WARNING, "Hook", "x")]
    assert start_paths_unguarded(guest, results) == expected
    assert start_paths_unguarded(guest, None) == managed
    assert not start_paths_unguarded(_mini_guest(conn), [])


def test_bluevm_provisioning_gate_signature():
    ok = GateItem("start-connection", STATUS_OK, "Connection", "ok")
    warning = GateItem("start-hugepages", STATUS_WARNING, "Huge pages", "few")
    info = GateItem("start-hostdev:" + GPU, STATUS_INFO, "PCI", "?")
    error = GateItem("start-vm-state", STATUS_ERROR, "VM", "runs")
    gate = StartGate([ok, warning, info])
    assert gate.can_start
    assert gate.warnings == [warning]
    assert gate.unknown == [info]
    assert gate.signature() == StartGate([info, warning, ok]).signature()
    assert gate.signature() != StartGate([ok, warning]).signature()
    assert gate.signature() != StartGate([ok, warning, info], needs_ack=True).signature()
    # The memory in use changes from one second to the next: no reason to ask
    # again, because the hook looks at it when the VM starts
    memory = GateItem("start-memory", STATUS_WARNING, "Memory", "x")
    assert gate.signature() == StartGate([ok, warning, info, memory]).signature()
    assert StartGate([ok, error]).blocking == [error]
    assert not StartGate([ok, error]).can_start


#############
# Lifecycle #
#############


def test_bluevm_provisioning_start_blocked(monkeypatch):
    monkeypatch.setattr(hostcheck, "run_host_checks", _no_host_checks)
    conn = wizard_conn()
    vm = _define_vm(
        conn,
        edit=lambda xml: _replace_once(
            xml, '<source network="default"/>', '<source network="isolated"/>'
        ),
    )
    gate = evaluate_start_gate(conn, vm.dom, vm.guest(), vm.record, [])
    assert not gate.can_start
    wrapped = RecordingDomain(vm.dom)
    with pytest.raises(ActionError) as error:
        start_vm(conn, wrapped, vm.record, gate, now=LATER)
    assert error.value.message == "The VM cannot start yet."
    problem, hint = error.value.details.split("\n\n")
    assert problem.startswith("Virtual network 'isolated': ")
    assert hint == "The Setup tab lists what keeps the VM from starting, and how to fix it."
    assert not wrapped.calls
    assert not vm.dom.isActive()
    assert vm.read() == vm.record


def test_bluevm_provisioning_start(monkeypatch):
    monkeypatch.setattr(hostcheck, "run_host_checks", _no_host_checks)
    conn = wizard_conn()
    vm = _define_vm(conn)
    record = write_record(conn, vm.dom, vm.record.with_error(ACTION_START, "earlier", NOW), now=NOW)
    gate = evaluate_start_gate(conn, vm.dom, vm.guest(), record, [])
    assert gate.can_start
    assert gate.warnings
    result = start_vm(conn, vm.dom, record, gate, now=LATER)
    assert vm.dom.isActive()
    # The test driver refuses VIR_DOMAIN_START_RESET_NVRAM (code 8)
    assert result.reset_nvram is False
    assert len(result.notices) == 1
    assert "cannot reset the firmware variables" in result.notices[0]
    stored = vm.read()
    assert stored == result.record
    assert stored.step(STEP_START_INSTALL).value == VALUE_DONE
    assert stored.step(STEP_START_INSTALL).at == LATER
    assert stored.last_error is None


def test_bluevm_provisioning_start_gate_changed(monkeypatch):
    """SAF-10: the gate is measured again right before the start"""
    conn = wizard_conn()
    vm = _define_vm(conn)
    shown = evaluate_start_gate(conn, vm.dom, vm.guest(), vm.record, [])
    wrapped = RecordingDomain(vm.dom)

    blocking = CheckResult(hostcheck.CHECK_IOMMU, STATUS_ERROR, "IOMMU", "off")
    monkeypatch.setattr(hostcheck, "run_host_checks", lambda _conn, **_kwargs: [blocking])
    with pytest.raises(ActionError) as error:
        start_vm(conn, wrapped, vm.record, shown, now=LATER)
    assert not isinstance(error.value, GateChanged)
    assert error.value.message == "The VM cannot start yet."
    assert "IOMMU: off" in error.value.details

    warning = CheckResult(hostcheck.CHECK_VFIO, STATUS_WARNING, "VFIO", "not loaded")
    monkeypatch.setattr(hostcheck, "run_host_checks", lambda _conn, **_kwargs: [warning])
    with pytest.raises(GateChanged) as changed:
        start_vm(conn, wrapped, vm.record, shown, now=LATER)
    assert _item(changed.value.gate.items, hostcheck.CHECK_VFIO).status == STATUS_WARNING
    assert "confirm again" in changed.value.message
    assert not wrapped.calls
    assert not vm.dom.isActive()

    # Confirming the new gate starts the VM
    start_vm(conn, wrapped, vm.record, changed.value.gate, now=LATER)
    assert vm.dom.isActive()


def test_bluevm_provisioning_start_remote_ack(monkeypatch):
    """T-10: on a remote host the user confirms what blueVM cannot see"""
    monkeypatch.setattr(hostcheck, "run_host_checks", _no_host_checks)
    conn = wizard_conn(VARIANT_REMOTE)
    vm = _define_vm(conn)
    gate = evaluate_start_gate(conn, vm.dom, vm.guest(), vm.record, [])
    assert gate.needs_ack
    wrapped = RecordingDomain(vm.dom)
    with pytest.raises(ActionError) as error:
        start_vm(conn, wrapped, vm.record, gate, now=LATER)
    assert "needs your confirmation" in error.value.message
    assert not wrapped.calls
    assert not vm.dom.isActive()
    # The refusal comes before any libvirt call (step 0)
    with pytest.raises(ActionError) as error:
        start_vm(conn, _Untouchable(), vm.record, gate, now=LATER)
    assert error.value.message == (
        "The start needs your confirmation that the remote host keeps its display, disks and "
        "input."
    )
    # A shown gate without the acknowledgement differs from the fresh one
    unacked = StartGate(gate.items, needs_ack=False)
    with pytest.raises(GateChanged):
        start_vm(conn, wrapped, vm.record, unacked, now=LATER)
    assert not wrapped.calls

    start_vm(conn, wrapped, vm.record, gate, acknowledged=True, now=LATER)
    assert vm.dom.isActive()

    # Without PCI devices there is nothing the user has to confirm
    plain = _define_vm(conn, name="win11-nogpu", uuid=COPY_UUID, edit=_without_hostdevs)
    assert not plain.guest().devices.hostdev
    gate = evaluate_start_gate(conn, plain.dom, plain.guest(), plain.record, [])
    assert not gate.needs_ack
    assert not [item for item in gate.items if item.check_id == "start-hostdev-remote"]
    assert gate.can_start
    start_vm(conn, plain.dom, plain.record, gate, now=LATER)
    assert plain.dom.isActive()


def test_bluevm_provisioning_first_start_reset_nvram(monkeypatch):
    """SAF-15: the first start asks for a fresh firmware variable store"""
    monkeypatch.setattr(hostcheck, "run_host_checks", _no_host_checks)
    conn = wizard_conn()
    vm = _define_vm(conn)
    gate = evaluate_start_gate(conn, vm.dom, vm.guest(), vm.record, [])
    wrapped = RecordingDomain(vm.dom, accept={"createWithFlags"})
    result = start_vm(conn, wrapped, vm.record, gate, now=LATER)
    assert result.reset_nvram is True
    assert not result.notices
    assert wrapped.calls[0] == ("createWithFlags", libvirt.VIR_DOMAIN_START_RESET_NVRAM)
    assert "create" not in wrapped.names()
    assert vm.dom.isActive()

    # Another error than "not supported" is a failed start
    vm.dom.destroy()
    other = RecordingDomain(vm.dom, fail={"createWithFlags": libvirt_error(message="no memory")})
    fresh = write_record(conn, vm.dom, dataclasses.replace(vm.read(), steps={}), now=LATER)
    with pytest.raises(ActionError) as error:
        start_vm(conn, other, fresh, gate, now=LATER)
    assert "no memory" in error.value.details
    assert "create" not in other.names()


@pytest.mark.parametrize("kind", ["adopted", "steps"])
def test_bluevm_provisioning_later_start_plain_create(monkeypatch, kind):
    monkeypatch.setattr(hostcheck, "run_host_checks", _no_host_checks)
    conn = wizard_conn()
    vm = _define_vm(conn)
    if kind == "adopted":
        record = write_record(conn, vm.dom, adopt_record(vm.guest(), now=NOW), now=NOW)
    else:
        record = write_record(conn, vm.dom, _answered(vm.record, ["boot-from-dvd"]), now=NOW)
    gate = evaluate_start_gate(conn, vm.dom, vm.guest(), record, [])
    wrapped = RecordingDomain(vm.dom)
    result = start_vm(conn, wrapped, record, gate, now=LATER)
    assert wrapped.names() == ["create", "setMetadata"]
    assert result.reset_nvram is False
    assert not result.notices
    assert vm.dom.isActive()


def test_bluevm_provisioning_start_failed(monkeypatch):
    """T-14 b: a failed start is written to the record"""
    monkeypatch.setattr(hostcheck, "run_host_checks", _no_host_checks)
    conn = wizard_conn()
    vm = _define_vm(conn, steps=[STEP_START_INSTALL])
    gate = evaluate_start_gate(conn, vm.dom, vm.guest(), vm.record, [])
    failing = FailingDomain(vm.dom, "create", libvirt_error(message="synthetic start failure"))
    with pytest.raises(ActionError) as error:
        start_vm(conn, failing, vm.record, gate, now=LATER)
    assert error.value.message == "The VM did not start."
    # gui-5: the Host Check found nothing, so no text sends the user there
    assert error.value.details == "synthetic start failure"
    assert not vm.dom.isActive()
    stored = vm.read()
    assert stored.last_error.action == ACTION_START
    assert stored.last_error.at == LATER
    assert "synthetic start failure" in stored.last_error.text
    assert vm.view().last_error == stored.last_error

    both = RecordingDomain(
        vm.dom,
        fail={
            "create": libvirt_error(message="second start failure"),
            "setMetadata": libvirt_error(message="synthetic metadata failure"),
        },
    )
    with pytest.raises(ActionError) as error:
        start_vm(conn, both, stored, gate, now=LATER)
    assert error.value.message == "The VM did not start."
    assert "second start failure" in error.value.details
    assert "could not save the error in its record: synthetic metadata failure" in (
        error.value.details
    )
    assert vm.read() == stored


@pytest.mark.parametrize(
    ("results", "expected"),
    [
        ([], False),
        ([("kvm", STATUS_OK), ("nested", STATUS_INFO)], False),
        ([("iommu", STATUS_WARNING)], True),
        # A status of a newer check
        ([("iommu", "fatal")], True),
        # A GPU that this VM does not have
        ([("gpu-iommu:0000:04:00.0", STATUS_WARNING)], False),
        ([("gpu-iommu:" + GPU, STATUS_WARNING)], True),
    ],
)
def test_bluevm_provisioning_start_failed_next_step(monkeypatch, results, expected):
    """
    gui-5: after a failed start the text names the Host Check page only when
    that page shows more than OK and information about this VM. The gate has
    a warning of its own each time, which that page does not show.
    """
    results = [CheckResult(check_id, status, "Title", "x") for check_id, status in results]
    monkeypatch.setattr(hostcheck, "run_host_checks", lambda _conn, **_kwargs: results)
    conn = wizard_conn()
    vm = _define_vm(conn, steps=[STEP_START_INSTALL])
    gate = evaluate_start_gate(conn, vm.dom, vm.guest(), vm.record, results)
    assert "start-hugepages" in [item.check_id for item in gate.warnings]
    failing = FailingDomain(vm.dom, "create", libvirt_error(message="synthetic start failure"))
    with pytest.raises(ActionError) as error:
        start_vm(conn, failing, vm.record, gate, now=LATER)
    text = "synthetic start failure"
    assert vm.read().last_error.text == text
    if expected:
        text += "\n\nThe Host Check page shows what the host still needs."
    assert error.value.details == text


# What libvirt puts before the text of a hook that refuses (FASE4 F4.5)
_HOOK_FAILED = (
    "Hook script execution failed: internal error: Child process (LC_ALL=C PATH=/usr/bin HOME=/ "
    "USER=root LOGNAME=root /etc/libvirt/hooks/qemu.d/bluevm win11-nvidia prepare begin -) "
    "unexpected exit status 1: "
)


def test_bluevm_provisioning_hook_reason():
    """gui-3: only what the hook says, up to the end of its line"""
    assert hook_reason(None) is None
    assert hook_reason("") is None
    assert hook_reason("operation failed: no QEMU") is None
    assert hook_reason(_HOOK_FAILED + "blueVM hook: \nmore") is None
    assert hook_reason(_HOOK_FAILED + "blueVM hook: it is full.\nblueVM hook: no") == "It is full."
    # An error may have more fields than its message names
    fields = dict.fromkeys(re.findall(r"{(\w+)}", str(qemuhook.MESSAGES)), "a\nb")
    for code in qemuhook.MESSAGES:
        message = qemuhook.HookError(code, **fields).message()
        reason = hook_reason(_HOOK_FAILED + "blueVM hook: %s\n" % message)
        assert reason == message[0].upper() + message[1:]


def test_bluevm_provisioning_start_refused_by_hook(tmp_path, monkeypatch, capsys):
    """
    gui-3, gui-5: the real hook refuses. The record gets its sentence alone,
    and the details the whole text of libvirt. The hook says what to do, so
    nothing sends the user to the Host Check, whatever that found.
    """
    results = [CheckResult(hostcheck.CHECK_IOMMU, STATUS_WARNING, "IOMMU", "x")]
    monkeypatch.setattr(hostcheck, "run_host_checks", lambda _conn, **_kwargs: results)
    conn = wizard_conn()
    vm = _define_vm(conn)
    env = _memory_host(tmp_path, 32559108, 20 * _GIB)
    xml = _strip_devices(vm.dom.XMLDesc(0))
    argv = ["qemu", "win11-nvidia", "prepare", "begin", "-"]
    streams = {"io": env.pool_io, "ledger": env.ledger, "log": fakes.ListLog()}
    assert qemuhook.run_hook(argv, io.BytesIO(xml.encode("utf-8")), **streams) == 1
    printed = capsys.readouterr().err
    assert printed.startswith("blueVM hook: ")
    said = printed.removeprefix("blueVM hook: ").rstrip("\n")
    failing = FailingDomain(
        vm.dom, "createWithFlags", libvirt_error(message=_HOOK_FAILED + printed + "A second line")
    )
    gate = evaluate_start_gate(conn, vm.dom, vm.guest(), vm.record, results)
    with pytest.raises(ActionError) as error:
        start_vm(conn, failing, vm.record, gate, now=LATER)
    assert error.value.message == "The VM did not start."
    assert error.value.details == _HOOK_FAILED + printed + "A second line"
    reason = vm.read().last_error.text
    assert reason == said[0].upper() + said[1:]
    assert "VM 'win11-nvidia' needs " in reason

    # The record cannot be written: the reason is still the first thing
    both = RecordingDomain(
        vm.dom,
        fail={
            "createWithFlags": libvirt_error(message=_HOOK_FAILED + printed),
            "setMetadata": libvirt_error(message="synthetic metadata failure"),
        },
    )
    with pytest.raises(ActionError) as error:
        start_vm(conn, both, vm.record, gate, now=LATER)
    assert hook_reason(error.value.details) == reason
    assert error.value.details.endswith(
        "blueVM could not save the error in its record: synthetic metadata failure"
    )


def test_bluevm_provisioning_started_record_write_failed(monkeypatch):
    """T-14 a: the VM runs although the checklist could not be updated"""
    monkeypatch.setattr(hostcheck, "run_host_checks", _no_host_checks)
    conn = wizard_conn()
    vm = _define_vm(conn, steps=[STEP_START_INSTALL])
    gate = evaluate_start_gate(conn, vm.dom, vm.guest(), vm.record, [])
    wrapped = RecordingDomain(
        vm.dom, fail={"setMetadata": libvirt_error(message="synthetic metadata failure")}
    )
    result = start_vm(conn, wrapped, vm.record, gate, now=LATER)
    assert vm.dom.isActive()
    assert result.record is None
    assert result.notices == [
        "The VM runs, but blueVM could not update its checklist: synthetic metadata failure"
    ]
    assert vm.read() == vm.record


@pytest.mark.parametrize("paused", [False, True], ids=["running", "paused"])
def test_bluevm_provisioning_force_off(paused):
    conn = wizard_conn()
    vm = _define_vm(conn)
    vm.dom.create()
    if paused:
        vm.dom.suspend()
        assert domain_state(vm.dom) == (STATE_PAUSED, True)
    force_off(conn, vm.dom, vm.record)
    assert domain_state(vm.dom) == (STATE_SHUTOFF, False)
    with pytest.raises(ActionError) as error:
        force_off(conn, vm.dom, vm.record)
    assert error.value.message == "The VM is not running."

    vm.dom.create()
    failing = FailingDomain(vm.dom, "destroy", libvirt_error(message="synthetic destroy failure"))
    with pytest.raises(ActionError) as error:
        force_off(conn, failing, None)
    assert error.value.details == "synthetic destroy failure"
    assert vm.dom.isActive()


def test_bluevm_provisioning_force_off_refuses_unmarked():
    conn = wizard_conn()
    for name in ("busy-vm", "plain-vm"):
        dom = conn.lookupByName(name)
        active = dom.isActive()
        wrapped = RecordingDomain(dom)
        with pytest.raises(NotBlueVMError):
            force_off(conn, wrapped, None)
        assert not wrapped.calls
        assert dom.isActive() == active
    assert conn.lookupByName("busy-vm").isActive()


###########
# Discard #
###########

_FULL_UNDEFINE = (
    libvirt.VIR_DOMAIN_UNDEFINE_MANAGED_SAVE
    | libvirt.VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA
    | libvirt.VIR_DOMAIN_UNDEFINE_CHECKPOINTS_METADATA
    | libvirt.VIR_DOMAIN_UNDEFINE_TPM
)
_DELETED = "The VM 'win11-nvidia' was deleted."
_DISK_KEPT = (
    "The disk %s was kept. To use it again, click New Windows VM and choose 'Use an existing disk "
    "image file'."
)


@pytest.mark.parametrize("nvram", [False, True], ids=["no-nvram", "nvram"])
def test_bluevm_provisioning_discard_flags(nvram):
    """T-04: the first undefine asks for every cleanup"""
    conn = wizard_conn()
    vm = _define_vm(conn, edit=_with_nvram if nvram else None)
    assert (vm.guest().os.nvram == NVRAM_PATH) == nvram
    wrapped = RecordingDomain(vm.dom, accept={"undefineFlags"})
    result = discard_vm(conn, wrapped, vm.record)
    expected = _FULL_UNDEFINE | (libvirt.VIR_DOMAIN_UNDEFINE_NVRAM if nvram else 0)
    assert wrapped.calls == [("undefineFlags", expected)]
    assert result.undefined
    assert result.undefine_level == UNDEFINE_FULL
    assert not result.may_remain
    assert result.notices == [_DELETED, _DISK_KEPT % EXISTING_DISK]
    assert not result.access_fix_text
    assert _gone(conn, vm.uuid)


def test_bluevm_provisioning_discard_test_driver_levels():
    """[V] The test driver refuses the TPM and NVRAM undefine flags"""
    tpm = "the emulated TPM state of the VM with the UUID %s" % PREDICTABLE_UUID
    conn = wizard_conn()
    vm = _define_vm(conn)
    wrapped = RecordingDomain(vm.dom)
    result = discard_vm(conn, wrapped, vm.record)
    assert result.undefine_level == UNDEFINE_REDUCED
    assert result.may_remain == [tpm]
    assert wrapped.names() == ["undefineFlags", "undefineFlags"]
    assert _gone(conn, vm.uuid)

    conn = wizard_conn()
    vm = _define_vm(conn, edit=_with_nvram)
    wrapped = RecordingDomain(vm.dom)
    result = discard_vm(conn, wrapped, vm.record)
    assert result.undefine_level == UNDEFINE_PLAIN
    assert result.may_remain == [tpm, NVRAM_PATH]
    assert wrapped.names() == ["undefineFlags", "undefineFlags", "undefine"]
    assert _gone(conn, vm.uuid)

    # Without an emulated TPM no TPM state can remain
    conn = wizard_conn()
    vm = _define_vm(conn, edit=_without_tpm)
    assert not vm.guest().devices.tpm
    result = discard_vm(conn, vm.dom, vm.record)
    assert result.undefine_level == UNDEFINE_REDUCED
    assert not result.may_remain
    assert _gone(conn, vm.uuid)


def test_bluevm_provisioning_discard_all_steps_fail():
    conn = wizard_conn()
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    error = libvirt_error(message="synthetic undefine failure")
    wrapped = RecordingDomain(vm.dom, fail={"undefineFlags": error, "undefine": error})
    result = discard_vm(conn, wrapped, vm.record, delete_volume=True)
    assert not result.undefined
    assert result.undefine_level is None
    assert not result.volume_deleted
    assert result.notices == ["The VM 'win11-nvidia' is still defined."]
    assert wrapped.names() == ["undefineFlags", "undefineFlags", "undefine"]
    assert not _gone(conn, vm.uuid)
    assert _volume_exists(conn, EXISTING_DISK)


def test_bluevm_provisioning_discard_started_meanwhile():
    """SAF-06: a VM started during the delete keeps its disk"""
    conn = wizard_conn()
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    wrapped = _StartsOnUndefine(vm.dom)
    result = discard_vm(conn, wrapped, vm.record, delete_volume=True)
    assert result.undefined
    assert not result.volume_deleted
    assert len(result.notices) == 1
    assert "It runs until it stops; its disk was kept." in result.notices[0]
    dom = conn.lookupByUUIDString(vm.uuid)
    assert dom.isActive()
    assert not dom.isPersistent()
    assert _volume_exists(conn, EXISTING_DISK)


def test_bluevm_provisioning_discard_kept_disks():
    """gui-12: the notice names each disk image of the VM that stays, and nothing else"""
    more = (
        "<disk type='file' device='disk'><source file='/bluevm-images/games.qcow2'/>"
        "<target dev='vdb' bus='virtio'/></disk>"
        "<disk type='block' device='disk'><source dev='/dev/sdb'/>"
        "<target dev='vdc' bus='virtio'/></disk>"
        "<disk type='file' device='cdrom'><target dev='sdd' bus='sata'/><readonly/></disk>"
        "</devices>"
    )
    conn = wizard_conn()
    vm = _define_vm(
        conn,
        created_volume=_created(conn, EXISTING_DISK),
        edit=lambda xml: _replace_once(xml, "</devices>", more),
    )
    result = discard_vm(conn, vm.dom, vm.record, delete_volume=True)
    assert result.volume_deleted
    assert result.notices == [
        _DELETED,
        "blueVM deleted the volume %s." % EXISTING_DISK,
        _DISK_KEPT % "/bluevm-images/games.qcow2",
    ]


def test_bluevm_provisioning_discard_access_fixes():
    """
    gui-11: the folders stay open for QEMU, but the record that has the
    commands to undo that goes with the VM
    """
    conn = wizard_conn()
    vm = _define_vm(conn)
    fixes = [AccessFix("/home/user", "qemu"), AccessFix("/home/user/My ISOs", "qemu")]
    record = write_record(conn, vm.dom, dataclasses.replace(vm.record, access_fixes=fixes))
    lines = access_fix_lines(record)
    assert len(lines) == 2

    # While the VM is there, the page has them
    error = libvirt_error(message="synthetic undefine failure")
    failing = RecordingDomain(vm.dom, fail={"undefineFlags": error, "undefine": error})
    assert not discard_vm(conn, failing, record).access_fix_text
    assert discard_vm(conn, vm.dom, record).access_fix_text == lines

    vm = _define_vm(conn)
    write_record(conn, vm.dom, dataclasses.replace(vm.record, access_fixes=fixes))
    result = discard_vm(conn, _StartsOnUndefine(vm.dom), vm.read())
    assert "It runs until it stops" in result.notices[0]
    assert result.access_fix_text == lines


def test_bluevm_provisioning_discard_name_taken(monkeypatch):
    """A VM of the same name defined during the delete keeps the volume"""

    def fail(*_args, **_kwargs):
        raise libvirt_error()

    conn = wizard_conn()
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    other = (
        "<domain type='test'><name>win11-nvidia</name><uuid>%s</uuid>"
        "<memory>1048576</memory><os><type>hvm</type></os></domain>" % OTHER_UUID
    )
    wrapped = _NameTakenOnUndefine(vm.dom, conn, other)
    with monkeypatch.context() as patch:
        # The search for users comes later: it cannot hide this reason
        patch.setattr(provisioning, "disk_users", fail)
        result = discard_vm(conn, wrapped, vm.record, delete_volume=True)
    assert result.undefined
    assert not result.volume_deleted
    assert result.notices == [
        _DELETED,
        "blueVM kept the volume %s: a VM named 'win11-nvidia' exists." % EXISTING_DISK,
    ]
    assert _volume_exists(conn, EXISTING_DISK)

    # Only "no such domain" counts as gone: another lookup error keeps it
    conn = wizard_conn()
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    monkeypatch.setattr(conn, "lookupByName", fail)
    result = discard_vm(conn, vm.dom, vm.record, delete_volume=True)
    assert result.undefined
    assert _gone(conn, vm.uuid)
    assert not result.volume_deleted
    assert _volume_exists(conn, EXISTING_DISK)


def test_bluevm_provisioning_discard_deletes_created_volume(monkeypatch):
    conn = wizard_conn()
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    result = discard_vm(conn, vm.dom, vm.record, delete_volume=True)
    assert result.undefined
    assert result.volume_deleted
    assert result.notices == [_DELETED, "blueVM deleted the volume %s." % EXISTING_DISK]
    assert not _volume_exists(conn, EXISTING_DISK)
    assert _gone(conn, vm.uuid)

    # virt-manager's list may still name the deleted VM for a moment: its
    # own name does not keep the volume (SAF-06)
    conn = wizard_conn()
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    users = []

    def in_use_by(_conn, path, *_args, **_kwargs):
        users.append(path)
        return ["win11-nvidia"]

    with monkeypatch.context() as patch:
        patch.setattr(DeviceDisk, "path_in_use_by", staticmethod(in_use_by))
        result = discard_vm(conn, vm.dom, vm.record, delete_volume=True)
    assert users == [EXISTING_DISK]
    assert result.volume_deleted
    assert not _volume_exists(conn, EXISTING_DISK)

    # gui-12: without the tick the volume stays, and the notice names it
    conn = wizard_conn()
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    result = discard_vm(conn, vm.dom, vm.record)
    assert not result.volume_deleted
    assert result.notices == [_DELETED, _DISK_KEPT % EXISTING_DISK]
    assert _volume_exists(conn, EXISTING_DISK)


def test_bluevm_provisioning_discard_user_storage():
    """User-chosen storage is never deleted"""
    conn = wizard_conn()
    vm = _define_vm(conn)
    assert vm.record.created_volume is None
    result = discard_vm(conn, vm.dom, vm.record, delete_volume=True)
    assert result.undefined
    assert not result.volume_deleted
    # The ISOs are no disks that the user would look for
    assert result.notices == [_DELETED, _DISK_KEPT % EXISTING_DISK]
    assert _volume_exists(conn, EXISTING_DISK)
    assert _volume_exists(conn, WINDOWS_ISO)
    assert _volume_exists(conn, VIRTIO_WIN_ISO)


@pytest.mark.parametrize(
    "case", ["in-use", "key-mismatch", "path-mismatch", "disk-elsewhere", "not-found"]
)
def test_bluevm_provisioning_discard_keeps_volume(case):
    """T-15: the created volume is deleted only when every condition holds"""
    conn = wizard_conn()
    if case == "in-use":
        path = SHARED_DISK
        vm = _define_vm(conn, disk_path=SHARED_DISK, created_volume=_created(conn, SHARED_DISK))
        reason = "the VMs 'clone-vm' use it."
    elif case == "key-mismatch":
        path = EXISTING_DISK
        created = dataclasses.replace(_created(conn, EXISTING_DISK), key="/bluevm-images/old")
        vm = _define_vm(conn, created_volume=created)
        reason = "it is not the volume blueVM created."
    elif case == "path-mismatch":
        # The pool, name and key are those of clone-vm's disk, so a search
        # for the users of the path finds none
        path = EXISTING_DISK
        created = dataclasses.replace(_created(conn, SHARED_DISK), path=EXISTING_DISK)
        vm = _define_vm(conn, created_volume=created)
        reason = "it is not the volume blueVM created."
    elif case == "disk-elsewhere":
        path = BASE_DISK
        vm = _define_vm(conn, created_volume=_created(conn, BASE_DISK))
        reason = "the VM's disk was another file."
    else:
        path = EXISTING_DISK
        created = dataclasses.replace(_created(conn, EXISTING_DISK), pool="gone")
        vm = _define_vm(conn, created_volume=created)
        reason = "it was not found in its pool."
    result = discard_vm(conn, vm.dom, vm.record, delete_volume=True)
    assert result.undefined
    assert not result.volume_deleted
    # One sentence for each file: the first one names the created volume
    others = [_DISK_KEPT % EXISTING_DISK] if case == "disk-elsewhere" else []
    kept = "blueVM kept the volume %s: %s" % (path, reason)
    assert result.notices == [_DELETED, kept, *others]
    assert _volume_exists(conn, path)
    assert _volume_exists(conn, SHARED_DISK)
    assert _gone(conn, vm.uuid)


def test_bluevm_provisioning_discard_delete_fails(monkeypatch):
    conn = wizard_conn()
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))

    def fail_delete(_vol, _flags=0):
        raise libvirt_error(message="synthetic delete failure")

    monkeypatch.setattr(libvirt.virStorageVol, "delete", fail_delete)
    result = discard_vm(conn, vm.dom, vm.record, delete_volume=True)
    assert result.undefined
    assert not result.volume_deleted
    assert result.notices == [
        _DELETED,
        "blueVM could not delete the volume %s: synthetic delete failure" % EXISTING_DISK,
    ]
    assert _gone(conn, vm.uuid)


def _disk_xml(path, after="", target="vda"):
    return (
        "<disk type='file' device='disk'><source file='%s'/>%s<target dev='%s' bus='virtio'/>"
        "</disk>" % (path, after, target)
    )


def _volume_disk_xml(pool, volume, target="vda"):
    return (
        "<disk type='volume' device='disk'><source pool='%s' volume='%s'/>"
        "<target dev='%s' bus='virtio'/></disk>" % (pool, volume, target)
    )


def _backing_xml(path):
    return "<backingStore type='file'><format type='qcow2'/><source file='%s'/></backingStore>" % (
        path
    )


_BACKING_VOLUME = (
    "<backingStore type='volume'><format type='qcow2'/>"
    "<source pool='default' volume='existing.qcow2'/></backingStore>"
)
_OUTSIDE = "/outside/top.qcow2"
# Metadata that virtinst's etree backend writes as invalid XML
_UNRAID = "<metadata><vmtemplate xmlns='unraid' name='Windows 11' icon='w.png'/></metadata>"


def _pool_xml(name, folder):
    return "<pool type='dir'><name>%s</name><target><path>%s</path></target></pool>" % (
        name,
        folder,
    )


def _other_vm_xml(devices, name=OTHER_VM, metadata=""):
    return (
        "<domain type='test'><name>%s</name><uuid>%s</uuid>%s<memory>1048576</memory>"
        "<os><type>hvm</type></os><devices>%s</devices></domain>"
        % (name, OTHER_UUID, metadata, devices)
    )


def _define_other_vm(conn, devices, name=OTHER_VM, metadata="", running=False):
    dom = conn.defineXML(_other_vm_xml(devices, name, metadata))
    if running:
        dom.create()
    return dom


def _list_also(conn, *guests):
    """
    Let the own list of ``conn`` have ``guests`` too, as virt-manager's list
    of VMs can for a moment. The suite caches the lists of the fixture, so
    what a test defines is otherwise only in the lists that libvirt has now.
    """
    listed = conn.fetch_all_domains() + list(guests)
    conn.cb_fetch_all_domains = lambda: listed


def _assert_kept(conn, vm, reason):
    """Start Over deletes ``vm``, and keeps its created volume for this reason"""
    path = vm.record.created_volume.path
    name = vm.dom.name()
    result = discard_vm(conn, vm.dom, vm.record, delete_volume=True)
    assert result.undefined
    assert _gone(conn, vm.uuid)
    assert not result.volume_deleted
    kept = "blueVM kept the volume %s: %s" % (path, reason)
    assert result.notices[:2] == ["The VM '%s' was deleted." % name, kept]
    # The reason is all that is said about this file
    assert _DISK_KEPT % path not in result.notices
    assert _volume_exists(conn, path)


def _assert_deleted(conn, vm):
    """Start Over deletes ``vm`` and its created volume, and no other volume"""
    path = vm.record.created_volume.path
    name = vm.dom.name()
    before = state_snapshot(conn)
    result = discard_vm(conn, vm.dom, vm.record, delete_volume=True)
    assert result.undefined
    assert result.volume_deleted
    # Nothing says that a disk was kept, whatever the VM called the file
    assert result.notices == [
        "The VM '%s' was deleted." % name,
        "blueVM deleted the volume %s." % path,
    ]
    del before["domains"][vm.uuid]
    before["pools"][vm.record.created_volume.pool][3].remove(vm.record.created_volume.name)
    assert state_snapshot(conn) == before


both_connections = pytest.mark.parametrize("variant", [VARIANT_MAIN, VARIANT_REMOTE])
other_vm_states = pytest.mark.parametrize("running", [False, True], ids=["shut-off", "running"])


@pytest.mark.usefixtures("xml_backend")
@both_connections
@other_vm_states
@pytest.mark.parametrize(
    "disk",
    [
        pytest.param(_disk_xml(EXISTING_DISK), id="same-text"),
        pytest.param(_disk_xml("/" + EXISTING_DISK), id="slash-first"),
        pytest.param(_disk_xml(IMAGES + "/existing.qcow2"), id="slash-inside"),
        pytest.param(_disk_xml("/x/.." + IMAGES + "./existing.qcow2"), id="dots"),
        pytest.param(_volume_disk_xml("default", "existing.qcow2"), id="volume"),
        # The pool is stopped, so libvirt has no path for the disk
        pytest.param(_volume_disk_xml("stopped", "existing.qcow2"), id="volume-no-path"),
    ],
)
def test_bluevm_provisioning_discard_other_user(variant, running, disk):
    """W2R-1: a VM that names the created volume in any way keeps it"""
    conn = wizard_conn(variant)
    conn.storagePoolDefineXML(_pool_xml("stopped", "//bluevm-images"), 0)
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    _define_other_vm(conn, disk, metadata=_UNRAID, running=running)
    _assert_kept(conn, vm, "the VMs '%s' use it." % OTHER_VM)


@pytest.mark.usefixtures("xml_backend")
@pytest.mark.parametrize("name", [OTHER_VM, "win11", "my-win11-nvidia", "Win11-NVIDIA"])
def test_bluevm_provisioning_discard_still_listed(name):
    """
    SAF-06: virt-manager can list the deleted VM for a moment. Its own name
    does not keep the volume, but every other name does
    """
    conn = wizard_conn()
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    _list_also(conn, vm.guest())
    _assert_deleted(conn, vm)

    conn = wizard_conn()
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    _define_other_vm(conn, _disk_xml("/" + EXISTING_DISK), name=name)
    _list_also(conn, vm.guest())
    _assert_kept(conn, vm, "the VMs '%s' use it." % name)


def _overlay_xml(backing):
    return (
        "<volume><name>top.qcow2</name><capacity>1024</capacity>"
        "<target><path>/bluevm-images/top.qcow2</path><format type='qcow2'/></target>"
        "<backingStore><path>%s</path><format type='qcow2'/></backingStore></volume>" % backing
    )


@pytest.mark.usefixtures("xml_backend")
@pytest.mark.parametrize("listed", ["vm", "pool", "overlay"])
def test_bluevm_provisioning_discard_own_lists(listed):
    """What only the connection's own lists have keeps the volume too"""
    conn = wizard_conn()
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    reason = "the VMs '%s' use it." % OTHER_VM
    disk = _volume_disk_xml("other", "existing.qcow2") if listed == "pool" else None
    guest = Guest(conn, parsexml=_other_vm_xml(disk or _disk_xml(EXISTING_DISK)))
    if listed == "overlay":
        reason = "it is the backing file of another disk image."
        vols = [StorageVolume(conn, parsexml=_overlay_xml(EXISTING_DISK))]
        conn.cb_fetch_all_vols = lambda: vols
    else:
        _list_also(conn, guest)
    if listed == "pool":
        pools = [StoragePool(conn, parsexml=_pool_xml("other", IMAGES))]
        conn.cb_fetch_all_pools = lambda: pools
    _assert_kept(conn, vm, reason)


@pytest.mark.usefixtures("xml_backend")
@both_connections
@pytest.mark.parametrize(
    "backing", [EXISTING_DISK, "/" + EXISTING_DISK, IMAGES + "/existing.qcow2"]
)
def test_bluevm_provisioning_discard_overlay_in_pool(variant, backing):
    """An image in a pool is built on the volume, whether a VM uses that image or not"""
    for user in (False, True):
        conn = wizard_conn(variant)
        vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
        conn.storagePoolLookupByName("default").createXML(_overlay_xml(backing), 0)
        if user:
            _define_other_vm(conn, _disk_xml(IMAGES + "top.qcow2"))
        reason = "it is the backing file of another disk image."
        _assert_kept(conn, vm, "the VMs '%s' use it." % OTHER_VM if user else reason)


@pytest.mark.usefixtures("xml_backend")
@both_connections
def test_bluevm_provisioning_discard_still_listed_overlay(variant):
    """
    SAF-06: while virt-manager still lists the deleted VM, its name is no
    reason to keep the volume, but an image that is built on the volume is
    """
    conn = wizard_conn(variant)
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    conn.storagePoolLookupByName("default").createXML(_overlay_xml(EXISTING_DISK), 0)
    _list_also(conn, vm.guest())
    _assert_kept(conn, vm, "it is the backing file of another disk image.")


@pytest.mark.usefixtures("xml_backend")
def test_bluevm_provisioning_discard_overlay_in_new_pool():
    """The image that is built on the volume is in a pool that only libvirt lists yet"""
    conn = wizard_conn()
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    pool = conn.storagePoolDefineXML(_pool_xml("new", "/new"), 0)
    pool.create(0)
    pool.createXML(_overlay_xml(EXISTING_DISK), 0)
    assert "new" not in [own.name for own in conn.fetch_all_pools()]
    _assert_kept(conn, vm, "it is the backing file of another disk image.")


@pytest.mark.usefixtures("xml_backend")
@pytest.mark.parametrize("behind", [False, True], ids=["disk", "backing-file"])
def test_bluevm_provisioning_discard_pool_moved(behind):
    """The folder that a pool has now counts, not the old one of the connection's own list"""
    conn = wizard_conn()
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    pools = conn.fetch_all_pools() + [StoragePool(conn, parsexml=_pool_xml("moved", "/old"))]
    conn.cb_fetch_all_pools = lambda: pools
    conn.storagePoolDefineXML(_pool_xml("moved", "//bluevm-images"), 0)
    if behind:
        disk = _disk_xml(_OUTSIDE, _BACKING_VOLUME.replace("default", "moved"))
        reason = "it is the backing file of another disk image."
    else:
        disk = _volume_disk_xml("moved", "existing.qcow2")
        reason = "the VMs '%s' use it." % OTHER_VM
    _define_other_vm(conn, disk)
    _assert_kept(conn, vm, reason)


@pytest.mark.usefixtures("xml_backend")
@both_connections
@pytest.mark.parametrize(
    "backing",
    [
        pytest.param(_backing_xml(EXISTING_DISK), id="file"),
        pytest.param(_backing_xml("/" + EXISTING_DISK), id="slash-first"),
        pytest.param(_BACKING_VOLUME, id="volume"),
    ],
)
def test_bluevm_provisioning_discard_overlay_of_vm(variant, backing):
    """
    An overlay outside the pools is not listed. libvirt adds its backing
    files to the XML of a running VM, and keeps those that the XML names
    """
    reason = "it is the backing file of another disk image."
    conn = wizard_conn(variant)
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    other = _define_other_vm(conn, _disk_xml(_OUTSIDE, backing), running=True)
    conn.defineXML(_other_vm_xml(_disk_xml(_OUTSIDE)))
    assert "existing.qcow2" in other.XMLDesc(0)
    assert "existing.qcow2" not in other.XMLDesc(_INACTIVE)
    _assert_kept(conn, vm, reason)

    conn = wizard_conn(variant)
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    _define_other_vm(conn, _disk_xml(_OUTSIDE, backing))
    _assert_kept(conn, vm, reason)


@pytest.mark.usefixtures("xml_backend")
@both_connections
@pytest.mark.parametrize(
    ("disk", "reason"),
    [
        pytest.param(_disk_xml("/" + EXISTING_DISK), "the VMs '%s' use it." % OTHER_VM, id="disk"),
        pytest.param(
            _volume_disk_xml("default", "existing.qcow2"),
            "the VMs '%s' use it." % OTHER_VM,
            id="volume",
        ),
        pytest.param(
            _disk_xml(_OUTSIDE, _backing_xml(EXISTING_DISK)),
            "it is the backing file of another disk image.",
            id="backing",
        ),
    ],
)
def test_bluevm_provisioning_discard_next_start(variant, disk, reason):
    """A running VM can have the volume only in its definition for the next start"""
    conn = wizard_conn(variant)
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    other = _define_other_vm(conn, _disk_xml(_OUTSIDE), running=True)
    conn.defineXML(_other_vm_xml(disk))
    assert "existing.qcow2" not in other.XMLDesc(0)
    assert "existing.qcow2" in other.XMLDesc(_INACTIVE)
    _assert_kept(conn, vm, reason)


def _linked_images(tmp_path):
    """The folder "images" with win11.qcow2, a link to the folder, and one to the file"""
    images = tmp_path / "images"
    images.mkdir()
    (images / "win11.qcow2").write_bytes(b"data")
    (tmp_path / "linked").symlink_to(images)
    (tmp_path / "alias.qcow2").symlink_to(images / "win11.qcow2")


def _define_vm_in(conn, folder, **kwargs):
    """A blueVM VM with a created volume win11.qcow2 in a new pool on ``folder``"""
    pool = conn.storagePoolDefineXML(_pool_xml("vms", folder), 0)
    pool.create(0)
    volume = "<volume><name>win11.qcow2</name><capacity>1024</capacity></volume>"
    path = pool.createXML(volume, 0).path()
    return _define_vm(conn, disk_path=path, created_volume=_created(conn, path), **kwargs)


# (folder of the pool, what the other name of the volume is): the link is
# on either side
_LINKS = [("images", "linked/win11.qcow2"), ("linked", "images/win11.qcow2")] + [
    (folder, "alias.qcow2") for folder in ("images", "linked")
]


@pytest.mark.usefixtures("xml_backend")
@other_vm_states
@pytest.mark.parametrize(("folder", "named"), _LINKS)
def test_bluevm_provisioning_discard_links(tmp_path, running, folder, named):
    """W2R-1: a VM can have the volume through a link to its folder or to the file"""
    _linked_images(tmp_path)
    for disk in (_disk_xml(tmp_path / named), None):
        conn = wizard_conn()
        vm = _define_vm_in(conn, tmp_path / folder)
        if disk:
            reason = "the VMs '%s' use it." % OTHER_VM
        else:
            # The backing file of the other VM's image
            disk = _disk_xml(_OUTSIDE, _backing_xml(tmp_path / named))
            reason = "it is the backing file of another disk image."
        _define_other_vm(conn, disk, running=running)
        _assert_kept(conn, vm, reason)


def test_bluevm_provisioning_discard_links_remote(tmp_path, monkeypatch):
    """The links of this computer say nothing about a remote host, and are not read"""
    _linked_images(tmp_path)
    conn = wizard_conn(VARIANT_REMOTE)
    vm = _define_vm_in(conn, tmp_path / "images")
    _define_other_vm(conn, _disk_xml(tmp_path / "linked" / "win11.qcow2"))

    def fail(*args, **_kwargs):
        pytest.fail("a path of the remote host was looked up here: %r" % (args,))

    with monkeypatch.context() as patch:
        for module, name in ((os, "stat"), (os, "lstat"), (os.path, "samefile")):
            patch.setattr(module, name, fail)
        patch.setattr(os.path, "realpath", fail)
        _assert_deleted(conn, vm)


@pytest.mark.usefixtures("xml_backend")
def test_bluevm_provisioning_discard_own_disk_names(tmp_path):
    """The deleted VM, too, can name its created volume in another way"""
    for variant in (VARIANT_MAIN, VARIANT_REMOTE):
        for name in ("/" + EXISTING_DISK, IMAGES + "/existing.qcow2"):
            conn = wizard_conn(variant)
            vm = _define_vm(
                conn,
                created_volume=_created(conn, EXISTING_DISK),
                edit=lambda xml, name=name: _replace_once(xml, EXISTING_DISK, name),
            )
            assert vm.guest().devices.disk[0].get_source_path() == name
            _list_also(conn, vm.guest())
            _assert_deleted(conn, vm)

    _linked_images(tmp_path)
    real = str(tmp_path / "images")
    linked = str(tmp_path / "linked")
    for variant in (VARIANT_MAIN, VARIANT_REMOTE):
        conn = wizard_conn(variant)
        vm = _define_vm_in(conn, real, edit=lambda xml: _replace_once(xml, real, linked))
        assert vm.guest().devices.disk[0].get_source_path() == linked + "/win11.qcow2"
        if variant == VARIANT_MAIN:
            _assert_deleted(conn, vm)
        else:
            _assert_kept(conn, vm, "the VM's disk was another file.")


@pytest.mark.usefixtures("xml_backend")
@both_connections
def test_bluevm_provisioning_discard_unrelated_vm(variant):
    """The plain case: names that only look alike do not keep the volume"""
    conn = wizard_conn(variant)
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    disks = [
        _disk_xml(EXISTING_DISK + ".bak", _backing_xml(SHARED_DISK), target="vda"),
        _disk_xml("/other" + EXISTING_DISK, target="vdb"),
        _volume_disk_xml("default", "existing", target="vdc"),
        # The same volume name in another pool, and in one that is gone
        _volume_disk_xml("offline", "existing.qcow2", target="vdd"),
        _volume_disk_xml("gone", "existing.qcow2", target="vde"),
        "<disk type='file' device='cdrom'><target dev='sda' bus='sata'/><readonly/></disk>",
    ]
    _define_other_vm(conn, "".join(disks), metadata=_UNRAID, running=True)
    _assert_deleted(conn, vm)


@pytest.mark.usefixtures("xml_backend")
@both_connections
def test_bluevm_provisioning_discard_command_line(variant):
    """W1B-5: a VM has the volume only in an argument for QEMU, which is no disk for libvirt"""
    conn = wizard_conn(variant)
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    guest = Guest(conn, parsexml=_other_vm_xml(""))
    for value in ("-drive", "file=%s,if=none,id=drive0" % EXISTING_DISK):
        guest.xmlns_qemu.args.add_new().value = value
    # The test driver does not store such arguments
    _list_also(conn, guest)
    _assert_kept(conn, vm, "the VMs '%s' use it." % OTHER_VM)


@pytest.mark.parametrize("name", ["win11-nvidia", OTHER_VM])
@pytest.mark.parametrize(
    ("owner", "call"),
    [
        (libvirt.virConnect, "listAllStoragePools"),
        (libvirt.virStoragePool, "listAllVolumes"),
        (libvirt.virConnect, "listAllDomains"),
    ],
)
def test_bluevm_provisioning_discard_defined_meanwhile(monkeypatch, owner, call, name):
    """
    W1B-3: another program defines a VM with the volume while Start Over
    searches. It can have the name of the deleted VM
    """
    conn = wizard_conn()
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    original = getattr(owner, call)
    others = []

    def define_first(*args):
        if not others and _gone(conn, vm.uuid):
            others.append(_define_other_vm(conn, _disk_xml(EXISTING_DISK), name=name))
        return original(*args)

    monkeypatch.setattr(owner, call, define_first)
    if name == OTHER_VM:
        reason = "the VMs '%s' use it." % OTHER_VM
    else:
        reason = "a VM named 'win11-nvidia' exists."
    _assert_kept(conn, vm, reason)
    assert others[0].name() == name


_NO_ANSWER = (
    "it could not check whether another VM uses it. If none does, you can delete the volume in "
    "Connection Details > Storage. The error was: %s"
)


@pytest.mark.parametrize("call", ["fetch_all_pools", "fetch_all_vols", "fetch_all_domains"])
def test_bluevm_provisioning_discard_search_fails(monkeypatch, call):
    """Without an answer another VM may use the volume, so it is kept"""
    for error in (libvirt_error(), ValueError("synthetic parse failure")):
        conn = wizard_conn()
        vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))

        def fail(error=error):
            raise error

        monkeypatch.setattr(conn, call, fail)
        _assert_kept(conn, vm, _NO_ANSWER % error)


@pytest.mark.usefixtures("xml_backend")
@pytest.mark.parametrize("missing", ["other.iso", "top.qcow2"])
def test_bluevm_provisioning_discard_missing_file(monkeypatch, missing):
    """
    W1B-2: libvirt still lists a volume whose file is away. It can have been
    deleted by hand, but it can also be an image on an unplugged disk that is
    built on the created volume. So the search does not pass over it
    """
    conn = wizard_conn()
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    if missing == "top.qcow2":
        conn.storagePoolLookupByName("default").createXML(_overlay_xml(EXISTING_DISK), 0)
    describe = libvirt.virStorageVol.XMLDesc

    def broken(vol, *args):
        if vol.name() == missing:
            raise libvirt_error(libvirt.VIR_ERR_NO_STORAGE_VOL, "no storage vol")
        return describe(vol, *args)

    monkeypatch.setattr(libvirt.virStorageVol, "XMLDesc", broken)
    _assert_kept(conn, vm, _NO_ANSWER % "no storage vol")


@pytest.mark.parametrize("call", ["lookupByName", "isActive"])
def test_bluevm_provisioning_discard_user_state_unknown(monkeypatch, call):
    """An error about a VM that was found does not make it vanish"""
    conn = wizard_conn()
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    _define_other_vm(conn, _disk_xml(EXISTING_DISK))
    lookup = conn.lookupByName

    class Broken:
        def isActive(self):
            raise libvirt_error()

    def broken_lookup(name):
        if name != OTHER_VM:
            return lookup(name)
        if call == "isActive":
            return Broken()
        raise libvirt_error()

    monkeypatch.setattr(conn, "lookupByName", broken_lookup)
    _assert_kept(conn, vm, _NO_ANSWER % "synthetic test failure")


def test_bluevm_provisioning_discard_every_call_fails(monkeypatch):
    """
    Whichever libvirt call fails after the undefine, the volume is not
    deleted. Upstream only logs an error in the calls that list the VMs, the
    pools and the volumes, so the search makes them itself.
    """

    def discard(number):
        conn = wizard_conn()
        vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
        with monkeypatch.context() as patch:
            dom = _FailsAfterUndefine(vm.dom, patch, number)
            result = discard_vm(conn, dom, vm.record, delete_volume=True)
        assert result.undefined
        # The last one says what became of the disk
        assert "deleted" in result.notices[0]
        assert "disk" in result.notices[-1] or EXISTING_DISK in result.notices[-1]
        assert _volume_exists(conn, EXISTING_DISK) != result.volume_deleted
        return result.volume_deleted, dom.calls_after

    # Without a failure the volume goes, and these are the calls
    deleted, calls = discard(None)
    assert deleted
    assert calls[-1] == "delete"
    assert {"lookupByUUIDString", "lookupByName", "XMLDesc", "key", "path"} <= set(calls)
    assert {"listAllDomains", "listAllStoragePools", "listAllVolumes"} <= set(calls)
    for number in range(1, len(calls) + 1):
        deleted, seen = discard(number)
        assert len(seen) >= number
        assert not deleted, (number, seen[number - 1])


# The refusal of discard_vm() when the record passed in does not allow
# Start Over, and when the record stored in the VM does not (W1F-V2)
_RULE_REFUSAL = (
    "Windows is installed in this VM, or its setup was finalized. To delete it, use Delete in "
    "the virt-manager main window, which asks about each disk."
)
_STORED_REFUSAL = (
    "The setup record stored in this VM does not allow Start Over: Windows may be installed "
    "in it. Nothing was deleted. To delete the VM, use Delete in the virt-manager main window, "
    "which asks about each disk."
)


def _untick_installed(vm, restore):
    """
    The record of ``vm`` (answered up to the finalize stage) after the user
    unticked "Windows finished installing"; with ``restore`` after a
    finalization and Restore Setup Display too (the verifier's e1 and e2)
    """
    if restore:
        apply_finalization(vm.conn, vm.dom, vm.record, now=LATER)
    record = update_record(
        vm.conn, vm.dom, lambda current: current.without_step(STEP_WINDOWS_INSTALLED), now=LATER
    )
    if restore:
        restore_setup_display(vm.conn, vm.dom, record, now=LATER)
        record = vm.read()
        assert record.step(STEP_FINALIZE) is None
        assert record.step(STEP_RESTORE_DISPLAY).value == VALUE_DONE
    assert record.step(STEP_WINDOWS_INSTALLED) is None
    assert record.step("guest-tools")
    return record


@pytest.mark.parametrize("delete_volume", [False, True], ids=["keep-volume", "delete-volume"])
@pytest.mark.parametrize(
    "case", ["windows-installed", "finalized-xml", "unticked", "unticked-restored"]
)
def test_bluevm_provisioning_discard_refused_after_install(case, delete_volume):
    """
    SAF-07: Start Over only before Windows is installed and finalized,
    with and without the volume tick, also after "Windows finished
    installing" was unticked while later answers stay (W1F-V1, W1F-V3)
    """
    conn = wizard_conn()
    created = _created(conn, EXISTING_DISK)
    if case == "windows-installed":
        vm = _define_vm(conn, steps=_steps_before(STAGE_DRIVERS), created_volume=created)
        record = vm.record
    elif case == "finalized-xml":
        vm = _define_vm(conn, created_volume=created)
        record = vm.record
        apply_finalization(conn, vm.dom, record, now=LATER)
        assert record.step(STEP_FINALIZE) is None
    else:
        vm = _define_vm(conn, steps=_steps_before(STAGE_FINALIZE), created_volume=created)
        record = _untick_installed(vm, case == "unticked-restored")
        guest = vm.guest()
        assert not is_finalized(guest, record)
        view = vm.view()
        assert view.current_stage == STAGE_INSTALL
        assert not view.actions[ACTION_START_OVER].visible
        assert "Delete in the virt-manager main window" in view.actions[ACTION_START_OVER].reason
        _assert_start_over_text(guest, record, _MAY_BE_INSTALLED)
    assert record.created_volume == created
    before = state_snapshot(conn)
    wrapped = RecordingDomain(vm.dom)
    with pytest.raises(ActionError) as error:
        discard_vm(conn, wrapped, record, delete_volume=delete_volume)
    assert error.value.message == _RULE_REFUSAL
    assert not wrapped.calls
    assert not _gone(conn, vm.uuid)
    assert _volume_exists(conn, EXISTING_DISK)
    assert state_snapshot(conn) == before


# How the record stored in the VM differs from the one the caller shows,
# which allows Start Over (W1F-V2)
_STORED_CHANGES = ["adopted", "invalid", "missing", "other-vm", "too-new", "windows-installed"]


def _change_stored_record(vm, shown, change):
    if change == "windows-installed":
        # Ticked in another window, or by another client, since
        update_record(
            vm.conn,
            vm.dom,
            lambda current: _answered(current, ["storage-driver", STEP_WINDOWS_INSTALLED]),
            now=LATER,
        )
    elif change == "adopted":
        _plant_record(vm.dom, adopt_record(vm.guest(), now=LATER))
    elif change == "invalid":
        _plant_text(vm.dom, record_to_xml(shown).replace('value="done"', 'value="maybe"', 1))
    elif change == "missing":
        vm.dom.setMetadata(_ELEMENT, None, None, PROVISIONING_XMLNS, _CONFIG)
    elif change == "other-vm":
        _plant_record(vm.dom, dataclasses.replace(shown, uuid=OTHER_UUID))
    else:
        text = record_to_xml(shown)
        newer = 'version="%d"' % (RECORD_VERSION + 1)
        _plant_text(vm.dom, _replace_once(text, 'version="%d"' % RECORD_VERSION, newer))


@pytest.mark.parametrize("given", ["shown", "none"])
@pytest.mark.parametrize("change", _STORED_CHANGES)
def test_bluevm_provisioning_discard_stored_record(change, given):
    """
    W1F-V2: discard_vm() checks the record stored in the VM too, so a record
    shown before another window or client changed it deletes nothing. The
    Create rollback (no record) deletes only a VM without a record or with
    a record that allows Start Over.
    """
    conn = wizard_conn()
    vm = _define_vm(
        conn,
        steps=[STEP_START_INSTALL, "boot-from-dvd"],
        created_volume=_created(conn, EXISTING_DISK),
    )
    shown = vm.read()
    assert start_over_allowed(vm.guest(), shown)
    _change_stored_record(vm, shown, change)
    expected_state = {
        "adopted": RECORD_OK,
        "invalid": RECORD_INVALID,
        "missing": RECORD_NONE,
        "other-vm": RECORD_MISMATCH,
        "too-new": RECORD_TOO_NEW,
        "windows-installed": RECORD_OK,
    }
    assert read_record_state(conn, vm.dom)[1] == expected_state[change]
    record = shown if given == "shown" else None
    before = state_snapshot(conn)
    wrapped = RecordingDomain(vm.dom)
    if change == "missing" and record is None:
        # As before Create wrote the record
        result = discard_vm(conn, wrapped, None)
        assert result.undefined
        assert _gone(conn, vm.uuid)
        return
    with pytest.raises(ActionError) as error:
        discard_vm(conn, wrapped, record, delete_volume=True)
    assert error.value.message == _STORED_REFUSAL
    assert not wrapped.calls
    assert state_snapshot(conn) == before
    assert not _gone(conn, vm.uuid)
    assert _volume_exists(conn, EXISTING_DISK)


class _UnreadableRecord(RecordingDomain):
    """A RecordingDomain whose stored record libvirt cannot read"""

    def metadata(self, *_args):
        raise libvirt_error(message="cannot read the metadata")


@pytest.mark.parametrize("given", ["shown", "none"])
def test_bluevm_provisioning_discard_record_unreadable(given):
    """
    RV-3: a libvirt error while discard_vm() reads the stored record is
    not "no record": it reaches the caller, and nothing was undefined
    """
    conn = wizard_conn()
    vm = _define_vm(conn, created_volume=_created(conn, EXISTING_DISK))
    record = vm.read() if given == "shown" else None
    before = state_snapshot(conn)
    wrapped = _UnreadableRecord(vm.dom)
    with pytest.raises(libvirt.libvirtError, match="cannot read the metadata"):
        discard_vm(conn, wrapped, record, delete_volume=True)
    assert not wrapped.calls
    assert state_snapshot(conn) == before
    assert not _gone(conn, vm.uuid)
    assert _volume_exists(conn, EXISTING_DISK)


@pytest.mark.parametrize("stored", ["none", "new"])
def test_bluevm_provisioning_discard_create_rollback(stored):
    """
    W2's Create rollback passes no record (design section 3.10): it
    deletes the VM that Create defined, before and after Create wrote its
    new record
    """
    conn = wizard_conn()
    vm = _define_vm(conn, record=stored == "new")
    assert (vm.read() is None) == (stored == "none")
    wrapped = RecordingDomain(vm.dom)
    result = discard_vm(conn, wrapped, None)
    assert result.undefined
    assert wrapped.names()[-1] in ("undefineFlags", "undefine")
    assert _gone(conn, vm.uuid)
    assert not result.volume_deleted
    assert _volume_exists(conn, EXISTING_DISK)


def _clone_with_record(vm, name, uuid):
    """A copy of ``vm`` with another name and UUID that keeps its metadata, as virt-clone"""
    xml = _replace_once(vm.secure_xml(), "<uuid>%s</uuid>" % vm.uuid, "<uuid>%s</uuid>" % uuid)
    xml = _replace_once(xml, "<name>win11-nvidia</name>", "<name>%s</name>" % name)
    return vm.conn.defineXML(xml)


# How a VM with Windows installed gets an adopted record: (record state
# before, the label of the reset action)
_ADOPTIONS = {
    # The record is gone (another client, an older blueVM): Set Up This VM
    "set-up": (RECORD_NONE, "Set Up This VM..."),
    # A copy carries the record of its source VM: Reset Setup Record
    "reset-mismatch": (RECORD_MISMATCH, "Reset Setup Record..."),
    # The record is not valid any more: Reset Setup Record
    "reset-invalid": (RECORD_INVALID, "Reset Setup Record..."),
}


def _assert_start_over_refused(conn, dom, guest, record, delete_volume):
    """Start Over is hidden for ``record``, and discard_vm() refuses it before any change"""
    view = evaluate(guest, record, *domain_state(dom), record_state=RECORD_OK)
    assert view.read_only_reason is None
    action = view.actions[ACTION_START_OVER]
    assert not action.visible
    assert not action.enabled
    assert "Delete in the virt-manager main window" in action.reason
    assert not start_over_allowed(guest, record)
    _assert_start_over_text(guest, record, _MAY_BE_INSTALLED)
    before = state_snapshot(conn)
    wrapped = RecordingDomain(dom)
    with pytest.raises(ActionError) as error:
        discard_vm(conn, wrapped, record, delete_volume=delete_volume)
    assert error.value.message == _RULE_REFUSAL
    assert not wrapped.calls
    assert state_snapshot(conn) == before


@pytest.mark.parametrize("delete_volume", [False, True], ids=["keep-volume", "delete-volume"])
@pytest.mark.parametrize("adoption", sorted(_ADOPTIONS))
def test_bluevm_provisioning_start_over_adopted(adoption, delete_volume):
    """
    O-W19, SAF-07: a record that Set Up This VM or Reset Setup Record
    wrote never allows Start Over, also once it has answers, so the TPM
    state and NVRAM of an installed Windows are never deleted by it
    """
    conn = wizard_conn()
    vm = _define_vm(conn, steps=_steps_before(STAGE_DRIVERS))
    assert vm.record.step(STEP_WINDOWS_INSTALLED)
    dom = vm.dom
    if adoption == "set-up":
        dom.setMetadata(_ELEMENT, None, None, PROVISIONING_XMLNS, _CONFIG)
    elif adoption == "reset-mismatch":
        dom = _clone_with_record(vm, "win11-clone", COPY_UUID)
    else:
        _plant_text(dom, record_to_xml(vm.record).replace('value="done"', 'value="maybe"', 1))
    record_state, label = _ADOPTIONS[adoption]
    uuid = dom.UUIDString()
    guest = parse_guest(conn, dom.XMLDesc(_INACTIVE))
    assert read_record_state(conn, dom) == (None, record_state)
    view = evaluate(guest, None, STATE_SHUTOFF, False, record_state=record_state)
    assert view.actions[ACTION_RESET_RECORD].visible
    assert view.actions[ACTION_RESET_RECORD].label == label
    assert not view.actions[ACTION_START_OVER].visible

    adopted = reset_record(conn, dom, now=LATER)
    assert adopted.adopted
    assert not adopted.steps
    record, state = read_record_state(conn, dom)
    assert (record, state) == (adopted, RECORD_OK)
    view = evaluate(guest, record, *domain_state(dom), record_state=state)
    assert view.current_stage == STAGE_INSTALL
    _assert_start_over_refused(conn, dom, guest, record, delete_volume)

    # The next Start in blueVM writes start-install and the user ticks
    # boot-from-dvd: the record stays adopted and still refuses (W1F-V4)
    answered = update_record(
        conn,
        dom,
        lambda current: _answered(current, [STEP_START_INSTALL, "boot-from-dvd"]),
        now=LATER,
    )
    assert answered.adopted
    assert sorted(answered.steps) == ["boot-from-dvd", STEP_START_INSTALL]
    assert read_record_state(conn, dom) == (answered, RECORD_OK)
    _assert_start_over_refused(conn, dom, guest, answered, delete_volume)

    # Without a record, as the wizard's Create rollback calls it, the
    # adopted record stored in the VM refuses too (W1F-V2)
    before = state_snapshot(conn)
    wrapped = RecordingDomain(dom)
    with pytest.raises(ActionError) as error:
        discard_vm(conn, wrapped, None, delete_volume=delete_volume)
    assert error.value.message == _STORED_REFUSAL
    assert not wrapped.calls
    assert state_snapshot(conn) == before
    assert not _gone(conn, uuid)


def test_bluevm_provisioning_discard_running_refused():
    conn = wizard_conn()
    vm = _define_vm(conn)
    vm.dom.create()
    wrapped = RecordingDomain(vm.dom)
    with pytest.raises(ActionError):
        discard_vm(conn, wrapped, vm.record)
    assert not wrapped.calls
    assert vm.dom.isActive()


################
# Finalization #
################


@pytest.mark.parametrize("looking_glass", [True, False], ids=["lg", "direct"])
def test_bluevm_provisioning_plan_install_build(looking_glass):
    conn = wizard_conn()
    guest, record = _install_guest(conn, looking_glass)
    plan = plan_finalization(guest, record)
    changes = [(change.kind, getattr(change.device, "target", None)) for change in plan.changes]
    removals = [(CHANGE_REMOVE_CDROM, "sda"), (CHANGE_REMOVE_CDROM, "sdb")]
    texts = describe_finalization(plan)
    if looking_glass:
        assert changes == removals + [(CHANGE_VIDEO_NONE, None)]
        assert not plan.notices
        assert texts[2].startswith("Switch off the emulated VGA display")
    else:
        # SAF-04: monitor mode keeps the emulated display
        assert changes == removals
        assert len(plan.notices) == 1
        assert "In monitor mode the emulated display stays." in plan.notices[0]
        adopted = adopt_record(guest, now=NOW)
        for any_record in (record, adopted, None):
            kinds = [change.kind for change in plan_finalization(guest, any_record).changes]
            assert CHANGE_VIDEO_NONE not in kinds
    assert texts[0] == "Remove the Windows installation DVD drive (sda, Win11_24H2_x64.iso)."
    assert texts[1] == "Remove the virtio-win driver DVD drive (sdb, virtio-win.iso)."
    assert texts[len(plan.changes) :] == plan.notices
    # Planning does not change the guest
    assert len(guest.devices.disk) == 3


def _strip_devices(xml):
    root = ET.fromstring(xml)
    root.remove(root.find("devices"))
    return ET.tostring(root, encoding="unicode")


def test_bluevm_provisioning_plan_edge_cases():
    conn = wizard_conn()
    options = reference_options()
    xml = _install_xml(conn)
    record = new_record(parse_guest(conn, xml), options, now=NOW)
    windows_source = '<source file="%s"/>' % WINDOWS_ISO

    def plan_of(text):
        plan = plan_finalization(parse_guest(conn, text), record)
        return [getattr(change.device, "target", change.kind) for change in plan.changes], plan

    # A changed source is kept, with a notice
    targets, plan = plan_of(_replace_once(xml, windows_source, '<source file="%s"/>' % OTHER_ISO))
    assert targets == ["sdb", CHANGE_VIDEO_NONE]
    assert plan.notices == [
        "The DVD drive sda now holds %s, not the ISO blueVM attached. "
        "blueVM leaves it in place." % OTHER_ISO
    ]
    # An ejected drive is removed
    targets, plan = plan_of(_replace_once(xml, windows_source, ""))
    assert targets == ["sda", "sdb", CHANGE_VIDEO_NONE]
    assert "(sda, empty)" in plan.changes[0].text
    # A drive that is gone already is ignored
    guest = parse_guest(conn, xml)
    guest.remove_device([disk for disk in guest.devices.disk if disk.target == "sdb"][0])
    targets, plan = plan_of(guest.get_xml())
    assert targets == ["sda", CHANGE_VIDEO_NONE]
    assert not plan.notices
    # The user's own DVD drive stays
    extra = (
        '<disk type="file" device="cdrom"><source file="%s"/>'
        '<target dev="sdc" bus="sata"/><readonly/></disk></devices>' % OTHER_ISO
    )
    targets, plan = plan_of(_replace_once(xml, "</devices>", extra))
    assert targets == ["sda", "sdb", CHANGE_VIDEO_NONE]
    # A drive with the recorded target on another bus is not the one blueVM
    # attached, even with the same ISO: the user may have reused it
    moved = _replace_once(xml, '<target dev="sda" bus="sata"/>', '<target dev="sda" bus="scsi"/>')
    targets, plan = plan_of(moved)
    assert targets == ["sdb", CHANGE_VIDEO_NONE]
    assert not plan.notices
    # Another display model, or two displays, stay with a notice
    targets, plan = plan_of(_replace_once(xml, '<model type="vga"/>', '<model type="qxl"/>'))
    assert targets == ["sda", "sdb"]
    assert plan.notices == [
        "The emulated display is qxl, not the vga display blueVM added. blueVM leaves it in place."
    ]
    two = _replace_once(xml, "</devices>", '<video><model type="virtio"/></video></devices>')
    targets, plan = plan_of(two)
    assert targets == ["sda", "sdb"]
    assert plan.notices == [
        "The VM has 2 emulated displays. blueVM switches off only a single setup display, "
        "so it leaves them in place."
    ]
    # A record without a setup display leaves the display alone
    targets, plan = plan_of(xml)
    assert targets == ["sda", "sdb", CHANGE_VIDEO_NONE]
    no_setup = dataclasses.replace(record, setup_video=None)
    assert [c.kind for c in plan_finalization(parse_guest(conn, xml), no_setup).changes] == [
        CHANGE_REMOVE_CDROM,
        CHANGE_REMOVE_CDROM,
    ]
    assert plan_finalization(parse_guest(conn, xml), None).is_empty

    # Nothing outside <devices> changes
    guest = parse_guest(conn, xml)
    apply_plan(guest, plan_finalization(guest, record))
    assert _strip_devices(guest.get_xml()) == _strip_devices(xml)
    assert [video.model for video in guest.devices.video] == ["none"]
    assert len(guest.devices.graphics) == 1
    with pytest.raises(ValueError):
        apply_plan(guest, FinalizationPlan([provisioning.DeviceChange("other", None, "x")]))


@pytest.mark.parametrize("looking_glass", [True, False], ids=["lg", "direct"])
def test_bluevm_provisioning_apply_finalization(monkeypatch, xml_backend, looking_glass):
    """Finalize on a shut-off VM: one define, the final build's devices"""
    mode = DISPLAY_LG if looking_glass else DISPLAY_DIRECT
    conn = wizard_conn()
    vm = _define_vm(conn, looking_glass, steps=_steps_before(STAGE_FINALIZE, mode))
    before = vm.guest()
    assert isinstance(before._xmlstate.xmlapi, xml_backend)  # pylint: disable=protected-access
    marker = vm.dom.metadata(_ELEMENT, BLUEVM_XMLNS, _CONFIG)
    result = apply_finalization(conn, vm.dom, vm.record, now=LATER)
    assert result.changed
    assert result.notices == plan_finalization(before, vm.record).notices

    after = vm.guest()
    assert after.uuid == before.uuid
    assert [iface.macaddr for iface in after.devices.interface] == ["00:11:22:33:44:55"]
    assert vm.dom.metadata(_ELEMENT, BLUEVM_XMLNS, _CONFIG) == marker
    stored = vm.read()
    assert stored.step(STEP_FINALIZE).value == VALUE_DONE
    assert stored.step(STEP_FINALIZE).at == LATER
    assert stored.without_step(STEP_FINALIZE) == dataclasses.replace(
        vm.record, updated=stored.updated
    )
    assert [disk.target for disk in after.devices.disk] == ["vda"]
    assert [video.model for video in after.devices.video] == (
        ["none"] if looking_glass else ["vga"]
    )

    # T-03: the devices of a fresh final build, which is not defined
    fresh = utils.URIs.openconn(wizard_uri())
    assert device_keys(after) == device_keys(build_guest(fresh, final_options(vm.options)))
    assert device_keys(after) != device_keys(before)

    view = vm.view()
    assert view.current_stage == STAGE_TESTING
    assert _step(view, STEP_FINALIZE).done

    # A second run defines nothing
    defines = counting(conn, "defineXML", monkeypatch)
    again = apply_finalization(conn, vm.dom, stored, now=LATER)
    assert not again.changed
    assert defines.count == 0
    assert vm.read() == stored


def test_bluevm_provisioning_final_options():
    for looking_glass in (True, False):
        options = reference_options(looking_glass)
        final = final_options(options)
        assert final is not options
        assert final.install_iso is None
        assert final.virtio_win_iso is None
        assert final.setup_display == (not looking_glass)
        assert final.disk_path == options.disk_path
        assert options.install_iso == WINDOWS_ISO
        assert options.setup_display


def test_bluevm_provisioning_device_keys():
    conn = wizard_conn()
    # managed is set explicitly, whatever the profile writes (O-W17)
    xml = _with_managed(parse_guest(conn, _install_xml(conn)), True).get_xml()
    keys = device_keys(parse_guest(conn, xml))
    assert keys[("hostdev", "pci", GPU, True)] == 1
    assert keys[("shmem", "looking-glass", "ivshmem-plain", 32 * 1024 * 1024)] == 1
    assert keys[("disk", "cdrom", "sata", "sda", WINDOWS_ISO)] == 1
    assert not [key for key in keys if key[0] == "controller"]
    # Addresses and controller changes do not count; the shmem size unit does not either
    addressed = parse_guest(
        conn,
        _replace_once(xml, '<size unit="M">32</size>', '<size unit="KiB">32768</size>').replace(
            '<controller type="pci" model="pcie-root-port"/>', ""
        ),
    )
    assert device_keys(addressed) == keys
    unmanaged = parse_guest(conn, xml)
    unmanaged.devices.hostdev[0].managed = False
    assert device_keys(unmanaged) != keys
    assert device_keys(unmanaged)[("hostdev", "pci", GPU, False)] == 1
    assert hostdev_address(parse_guest(conn, xml).devices.hostdev[1]) == PCIAddress(0, 1, 0, 1)


def test_bluevm_provisioning_finalize_refusals(monkeypatch):
    conn = wizard_conn()
    vm = _define_vm(conn, steps=_steps_before(STAGE_FINALIZE))
    xml = vm.secure_xml()
    defines = counting(conn, "defineXML", monkeypatch)

    vm.dom.create()
    with pytest.raises(ActionError) as error:
        apply_finalization(conn, vm.dom, vm.record, now=LATER)
    assert error.value.message.startswith("Shut down Windows first")
    vm.dom.destroy()

    # SAF-12: the XML changed between the read and the define
    def edited_later(call, text):
        if call == 1:
            return text
        return text.replace("</name>", "</name>\n  <description>edited</description>", 1)

    with pytest.raises(ActionError) as error:
        apply_finalization(
            conn, _ScriptedDomain(vm.dom, xml_edit=edited_later), vm.record, now=LATER
        )
    assert error.value.message == "The VM changed while blueVM prepared the change. Try again."

    # The marker is gone at the second read: the VM is no longer blueVM's
    def unmarked_later(call, text):
        return text if call == 1 else _strip_marker(text)

    with pytest.raises(NotBlueVMError):
        apply_finalization(
            conn, _ScriptedDomain(vm.dom, xml_edit=unmarked_later), vm.record, now=LATER
        )

    # T-14 e: the VM starts between the read and the define
    with pytest.raises(ActionError) as error:
        apply_finalization(conn, _ScriptedDomain(vm.dom, active=[0, 1]), vm.record, now=LATER)
    assert error.value.message.startswith("Shut down Windows first")

    assert defines.count == 0
    assert vm.secure_xml() == xml
    assert vm.read() == vm.record


class _OtherUUIDAfterDefine(RecordingDomain):
    """XMLDesc() reports another UUID once a define happened (tamper case 5)"""

    def __init__(self, dom, defined):
        RecordingDomain.__init__(self, dom)
        self.defined = defined

    def XMLDesc(self, flags=0):
        xml = self.dom.XMLDesc(flags)
        if self.defined:
            xml = xml.replace(self.dom.UUIDString(), OTHER_UUID)
        return xml


def _record_of_other_vm(xml):
    """The stored record names another VM's UUID"""
    changed = re.sub(
        r"(<bluevmprov:provisioning [^>]*uuid=)(['\"])[0-9a-f-]+\2",
        r"\g<1>\g<2>%s\g<2>" % OTHER_UUID,
        xml,
    )
    assert changed != xml
    return changed


def _record_not_valid(xml):
    """The stored record has a step value that no step takes"""
    changed = re.sub(
        r"(<bluevmprov:step [^>]*value=)(['\"])done\2", r"\g<1>\g<2>maybe\g<2>", xml, count=1
    )
    assert changed != xml
    return changed


_TAMPERS = {
    "marker": _strip_marker,
    "record": _strip_record,
    "record-invalid": _record_not_valid,
    "record-uuid": _record_of_other_vm,
    "sound": _change_sound,
    "plan": None,
    "uuid": None,
}
# The failed condition that the ActionError of a tamper names
_TAMPER_DETAILS = {
    "marker": "was not created by blueVM",
    "record": "The setup record is missing after the change.",
    "record-invalid": "The setup record is not valid: step/@value.",
    "record-uuid": "The setup record is missing after the change.",
    "sound": "The devices that libvirt stored differ from the planned ones.",
    "plan": "The stored VM still has installation devices.",
    "uuid": "The setup record belongs to the VM with UUID",
}


@pytest.mark.parametrize("tamper", sorted(_TAMPERS))
def test_bluevm_provisioning_finalize_post_check(monkeypatch, tamper):
    """T-05: a stored result that differs from the plan is rolled back"""
    conn = wizard_conn()
    vm = _define_vm(conn, steps=_steps_before(STAGE_FINALIZE))
    before = vm.secure_xml()
    defined = _tamper_define(monkeypatch, conn, _TAMPERS[tamper] or (lambda xml: xml))
    dom = vm.dom
    if tamper == "plan":
        real_apply_plan = provisioning.apply_plan

        def without_video(guest, plan):
            kept = [change for change in plan.changes if change.kind != CHANGE_VIDEO_NONE]
            real_apply_plan(guest, FinalizationPlan(kept, plan.notices))

        monkeypatch.setattr(provisioning, "apply_plan", without_video)
    elif tamper == "uuid":
        dom = _OtherUUIDAfterDefine(vm.dom, defined)

    with pytest.raises(ActionError) as error:
        apply_finalization(conn, dom, vm.record, now=LATER)
    assert error.value.message == "The change did not work as planned. blueVM undid it."
    assert _TAMPER_DETAILS[tamper] in error.value.details
    assert len(defined) == 2
    assert defined[1] == before
    assert vm.secure_xml() == before
    assert vm.read().step(STEP_FINALIZE) is None
    assert vm.read() == vm.record


class _GarbageAfterDefine(RecordingDomain):
    """XMLDesc() returns text that is not XML once a define happened"""

    def __init__(self, dom, defined):
        RecordingDomain.__init__(self, dom)
        self.defined = defined

    def XMLDesc(self, flags=0):
        if self.defined:
            return "<domain><broken"
        return self.dom.XMLDesc(flags)


@pytest.mark.usefixtures("xml_backend")
@pytest.mark.parametrize("method", ["metadata", "XMLDesc", "XMLDesc-garbage"])
@pytest.mark.parametrize("action", ["finalize", "restore"])
def test_bluevm_provisioning_post_check_raises(monkeypatch, action, method):
    """
    T-05: any exception while the post-check reads the record (metadata)
    or the XML back is a failed condition: a libvirt error, or the parse
    error of text that is not XML (W1F-V5). Rolled back, ActionError, and
    no second exception.
    """
    conn = wizard_conn()
    vm = _define_vm(conn, steps=_steps_before(STAGE_FINALIZE))
    if action == "restore":
        apply_finalization(conn, vm.dom, vm.record, now=LATER)
    record = vm.read()
    before = vm.secure_xml()
    defined = _tamper_define(monkeypatch, conn, lambda xml: xml)
    if method == "XMLDesc-garbage":
        dom = _GarbageAfterDefine(vm.dom, defined)
    else:
        dom = _FailsAfterDefine(vm.dom, defined, method)
    run = apply_finalization if action == "finalize" else restore_setup_display
    with pytest.raises(ActionError) as error:
        run(conn, dom, record, now=LATER)
    assert error.value.message == "The change did not work as planned. blueVM undid it."
    if method == "XMLDesc-garbage":
        assert error.value.details.startswith("blueVM could not check the stored VM: ")
    else:
        assert error.value.details == (
            "blueVM could not check the stored VM: synthetic read failure"
        )
    assert len(defined) == 2
    assert defined[1] == before
    assert not dom.calls
    assert vm.secure_xml() == before
    assert vm.read() == record


@pytest.mark.parametrize("restore", [False, True], ids=["finalize", "restore"])
@pytest.mark.parametrize(
    ("uri", "command"),
    [
        ("qemu:///system", "virsh -c qemu:///system edit win11-nvidia"),
        (
            "qemu+ssh://host.example.com/system?no_tty=1",
            "virsh -c 'qemu+ssh://host.example.com/system?no_tty=1' edit win11-nvidia",
        ),
    ],
    ids=["local", "remote"],
)
def test_bluevm_provisioning_rollback_fails(monkeypatch, uri, command, restore):
    """
    The command to check the devices names the connection: virsh run by a
    user without -c usually connects to qemu:///session, which has no such VM
    """
    conn = wizard_conn()
    monkeypatch.setattr(conn, "getURI", lambda: uri)
    vm = _define_vm(conn, steps=_steps_before(STAGE_FINALIZE))
    action = apply_finalization
    if restore:
        apply_finalization(conn, vm.dom, vm.record, now=LATER)
        action = restore_setup_display
    record = vm.read()
    original = conn.defineXML
    defined = []

    def define(xml):
        defined.append(xml)
        if len(defined) == 1:
            return original(_change_sound(xml))
        raise libvirt_error(message="synthetic rollback failure")

    monkeypatch.setattr(conn, "defineXML", define)
    with pytest.raises(ActionError) as error:
        action(conn, vm.dom, record, now=LATER)
    assert error.value.message == (
        "The change did not work as planned, and blueVM could not undo it."
    )
    assert error.value.details.endswith("\n\nCheck the devices with '%s'." % command)
    assert "synthetic rollback failure" in error.value.details
    assert isinstance(error.value.__cause__, libvirt.libvirtError)
    assert len(defined) == 2


def test_bluevm_provisioning_finalize_define_fails(monkeypatch):
    conn = wizard_conn()
    vm = _define_vm(conn, steps=_steps_before(STAGE_FINALIZE))
    before = vm.secure_xml()
    defined = []

    def define(xml):
        defined.append(xml)
        raise libvirt_error(message="synthetic define failure")

    monkeypatch.setattr(conn, "defineXML", define)
    with pytest.raises(ActionError) as error:
        apply_finalization(conn, vm.dom, vm.record, now=LATER)
    assert error.value.message == "libvirt did not accept the change. Nothing was changed."
    assert error.value.details == "synthetic define failure"
    assert len(defined) == 1
    assert vm.secure_xml() == before
    assert vm.read() == vm.record


def test_bluevm_provisioning_finalize_record_write_fails():
    """T-14 c: the define stays, and finalize is derived from the XML"""
    conn = wizard_conn()
    vm = _define_vm(conn, steps=_steps_before(STAGE_FINALIZE))
    wrapped = RecordingDomain(
        vm.dom, fail={"setMetadata": libvirt_error(message="synthetic metadata failure")}
    )
    result = apply_finalization(conn, wrapped, vm.record, now=LATER)
    assert result.changed
    assert result.notices == [
        "The devices were changed, but blueVM could not update its checklist: "
        "synthetic metadata failure"
    ]
    assert vm.read() == vm.record
    view = vm.view()
    assert _step(view, STEP_FINALIZE).done
    assert view.current_stage == STAGE_TESTING


def test_bluevm_provisioning_secure_xml(monkeypatch, caplog, xml_backend):
    """T-06: defines use SECURE XML, and no secret reaches the log"""
    # tests/__init__.py leaves the logger at ERROR, which would hide the records
    caplog.set_level(logging.DEBUG, logger="virtinst")
    conn = wizard_conn()
    vm = _define_vm(conn, steps=_steps_before(STAGE_FINALIZE))
    conn.defineXML(_with_password(vm.secure_xml()))
    assert "s3cret" in vm.secure_xml()
    assert "s3cret" not in vm.dom.XMLDesc(_INACTIVE)
    assert isinstance(vm.guest()._xmlstate.xmlapi, xml_backend)  # pylint: disable=protected-access

    apply_finalization(conn, vm.dom, vm.record, now=LATER)
    assert "s3cret" in vm.secure_xml()
    restore_setup_display(conn, vm.dom, vm.read(), now=LATER)
    assert "s3cret" in vm.secure_xml()
    _tamper_define(monkeypatch, conn, _change_sound)
    with pytest.raises(ActionError):
        apply_finalization(conn, vm.dom, vm.read(), now=LATER)
    assert "s3cret" in vm.secure_xml()
    # And a forced rollback of restore
    apply_finalization(conn, vm.dom, vm.read(), now=LATER)
    assert "s3cret" in vm.secure_xml()
    _tamper_define(monkeypatch, conn, _change_sound)
    with pytest.raises(ActionError):
        restore_setup_display(conn, vm.dom, vm.read(), now=LATER)
    assert "s3cret" in vm.secure_xml()
    assert caplog.records
    assert not [record for record in caplog.records if "s3cret" in record.getMessage()]


@pytest.mark.usefixtures("xml_backend")
def test_bluevm_provisioning_restore_display():
    conn = wizard_conn()
    vm = _define_vm(conn, steps=_steps_before(STAGE_FINALIZE))
    apply_finalization(conn, vm.dom, vm.record, now=LATER)
    view = vm.view()
    assert view.current_stage == STAGE_TESTING
    assert view.actions[ACTION_RESTORE_DISPLAY].enabled

    result = restore_setup_display(conn, vm.dom, vm.read(), now=LATER)
    assert result.model == SETUP_VIDEO_VGA
    assert not result.notices
    assert [video.model for video in vm.guest().devices.video] == [SETUP_VIDEO_VGA]
    stored = vm.read()
    assert stored.step(STEP_FINALIZE) is None
    assert stored.step(STEP_RESTORE_DISPLAY).value == VALUE_DONE
    view = vm.view()
    assert view.current_stage == STAGE_FINALIZE
    assert view.actions[ACTION_FINALIZE].enabled
    assert not view.actions[ACTION_RESTORE_DISPLAY].visible
    assert [change.kind for change in view.finalization.changes] == [CHANGE_VIDEO_NONE]

    # Finalize again
    apply_finalization(conn, vm.dom, stored, now=LATER)
    assert vm.view().current_stage == STAGE_TESTING
    assert [video.model for video in vm.guest().devices.video] == ["none"]


def test_bluevm_provisioning_restore_refusals():
    conn = wizard_conn()
    vm = _define_vm(conn)
    wrapped = RecordingDomain(vm.dom)
    with pytest.raises(ActionError) as error:
        restore_setup_display(conn, wrapped, vm.record, now=LATER)
    assert error.value.message == "The VM has no switched-off display to restore."

    direct = _define_vm(conn, False, name="win11-direct", uuid=COPY_UUID)
    apply_finalization(conn, direct.dom, direct.record, now=LATER)
    with pytest.raises(ActionError) as error:
        restore_setup_display(conn, RecordingDomain(direct.dom), direct.read(), now=LATER)
    assert error.value.message == "Only a Looking Glass VM switches off its emulated display."

    apply_finalization(conn, vm.dom, vm.record, now=LATER)
    vm.dom.create()
    with pytest.raises(ActionError) as error:
        restore_setup_display(conn, wrapped, vm.read(), now=LATER)
    assert error.value.message.startswith("Shut down Windows first")
    assert not wrapped.calls


def _restored_video_qxl(xml):
    changed = re.sub(r"<model type=(['\"])vga\1", r"<model type=\1qxl\1", xml)
    assert changed != xml
    return changed


_RESTORE_TAMPERS = {
    "marker": _strip_marker,
    "record": _strip_record,
    "record-invalid": _record_not_valid,
    "record-uuid": _record_of_other_vm,
    "sound": _change_sound,
    "video": _restored_video_qxl,
}


@pytest.mark.parametrize("tamper", sorted(_RESTORE_TAMPERS))
def test_bluevm_provisioning_restore_post_check(monkeypatch, tamper):
    """T-14 d: restore checks and rolls back like finalize"""
    conn = wizard_conn()
    vm = _define_vm(conn, steps=_steps_before(STAGE_FINALIZE))
    apply_finalization(conn, vm.dom, vm.record, now=LATER)
    record = vm.read()
    before = vm.secure_xml()
    if tamper == "video":
        # The device identities cover the video model too: take them out to
        # show that the video condition alone also rolls back
        monkeypatch.setattr(provisioning, "device_keys", lambda guest: {})
    defined = _tamper_define(monkeypatch, conn, _RESTORE_TAMPERS[tamper])
    with pytest.raises(ActionError) as error:
        restore_setup_display(conn, vm.dom, record, now=LATER)
    assert error.value.message == "The change did not work as planned. blueVM undid it."
    if tamper == "video":
        assert error.value.details == "The stored VM does not have the restored display."
    else:
        assert _TAMPER_DETAILS[tamper] in error.value.details
    assert len(defined) == 2
    assert vm.secure_xml() == before
    assert vm.read() == record


def test_bluevm_provisioning_restore_adopted():
    """
    SAF-17: an adopted final XML gets the standard vga display, and the
    record names it, so that the VM can be finalized again
    """
    conn = wizard_conn()
    vm = _define_vm(conn, steps=_steps_before(STAGE_FINALIZE))
    apply_finalization(conn, vm.dom, vm.record, now=LATER)
    record = write_record(conn, vm.dom, adopt_record(vm.guest(), now=LATER), now=LATER)
    assert record.adopted
    assert record.setup_video is None
    assert not record.media
    view = vm.view()
    assert view.actions[ACTION_RESTORE_DISPLAY].visible
    assert _step(view, STEP_FINALIZE).done
    result = restore_setup_display(conn, vm.dom, record, now=LATER)
    assert result.model == SETUP_VIDEO_VGA
    assert not result.notices
    assert [video.model for video in vm.guest().devices.video] == [SETUP_VIDEO_VGA]

    # The record names the restored display now: finalize plans to switch
    # it off again and is no longer derived done
    stored = vm.read()
    assert stored.setup_video == SETUP_VIDEO_VGA
    assert stored.adopted
    assert stored.step(STEP_RESTORE_DISPLAY).value == VALUE_DONE
    view = vm.view()
    assert [change.kind for change in view.finalization.changes] == [CHANGE_VIDEO_NONE]
    assert not _step(view, STEP_FINALIZE).done
    assert not view.actions[ACTION_RESTORE_DISPLAY].visible
    # The adopted record starts without answers: once the user answers the
    # earlier stages again, finalize is the current stage
    stored = update_record(
        conn, vm.dom, lambda current: _answered(current, _steps_before(STAGE_FINALIZE)), now=LATER
    )
    view = vm.view()
    assert view.current_stage == STAGE_FINALIZE
    assert view.actions[ACTION_FINALIZE].visible
    assert view.actions[ACTION_FINALIZE].enabled

    # Finalizing again switches the display off
    again = apply_finalization(conn, vm.dom, stored, now=LATER)
    assert again.changed
    assert [video.model for video in vm.guest().devices.video] == ["none"]
    view = vm.view()
    assert view.current_stage == STAGE_TESTING
    assert view.actions[ACTION_RESTORE_DISPLAY].visible


_WRITE_FAILURE = "synthetic metadata failure"


class _SecondWriteFails(RecordingDomain):
    """A RecordingDomain whose first setMetadata() works and every later one raises"""

    def __getattr__(self, name):
        call = RecordingDomain.__getattr__(self, name)
        if name != "setMetadata":
            return call

        def write(*args):
            if "setMetadata" in self.names():
                self.fail[name] = libvirt_error(message=_WRITE_FAILURE)
            return call(*args)

        return write


@pytest.mark.parametrize("case", ["restored", "writes-fail", "second-write-fails", "stale"])
@pytest.mark.parametrize("adopted", [False, True], ids=["created", "adopted"])
def test_bluevm_provisioning_restore_names_display(monkeypatch, adopted, case):
    """
    SAF-17: a record that names no setup display, adopted or not (W1F-V7),
    gets the restored display stored before the define. When that write
    fails nothing changes; when the write after the define fails, the
    record still names the display, so finalize plans to switch it off
    again (W1F-V9). A stale record that still names the display while the
    stored one does not gets it stored after the define.
    """
    conn = wizard_conn()
    vm = _define_vm(conn, steps=_steps_before(STAGE_FINALIZE))
    apply_finalization(conn, vm.dom, vm.record, now=LATER)
    if adopted:
        unnamed = adopt_record(vm.guest(), now=LATER)
    else:
        unnamed = dataclasses.replace(vm.read(), setup_video=None)
    record = write_record(conn, vm.dom, unnamed, now=LATER)
    assert record.setup_video is None
    assert record.adopted == adopted
    before = vm.secure_xml()
    view = vm.view()
    assert view.finalization.is_empty
    assert view.actions[ACTION_RESTORE_DISPLAY].visible
    defined = _tamper_define(monkeypatch, conn, lambda xml: xml)

    if case == "writes-fail":
        wrapped = RecordingDomain(
            vm.dom, fail={"setMetadata": libvirt_error(message=_WRITE_FAILURE)}
        )
        with pytest.raises(ActionError) as error:
            restore_setup_display(conn, wrapped, record, now=LATER)
        assert error.value.message == (
            "blueVM could not update the setup record. Nothing was changed."
        )
        assert error.value.details == _WRITE_FAILURE
        assert wrapped.names() == ["setMetadata"]
        assert not defined
        assert vm.secure_xml() == before
        assert vm.read() == record
        return

    if case == "stale":
        # Shown while the stored record still named the display
        shown = dataclasses.replace(record, setup_video=SETUP_VIDEO_VGA)
        wrapped = RecordingDomain(vm.dom)
        result = restore_setup_display(conn, wrapped, shown, now=LATER)
        assert wrapped.names() == ["setMetadata"]
        assert not result.notices
    elif case == "second-write-fails":
        wrapped = _SecondWriteFails(vm.dom)
        result = restore_setup_display(conn, wrapped, record, now=LATER)
        assert wrapped.names() == ["setMetadata", "setMetadata"]
        assert result.notices == [
            "The display was restored, but blueVM could not update its checklist: " + _WRITE_FAILURE
        ]
    else:
        wrapped = RecordingDomain(vm.dom)
        result = restore_setup_display(conn, wrapped, record, now=LATER)
        assert wrapped.names() == ["setMetadata", "setMetadata"]
        assert not result.notices
    assert result.model == SETUP_VIDEO_VGA
    assert len(defined) == 1
    assert [video.model for video in vm.guest().devices.video] == [SETUP_VIDEO_VGA]
    stored = vm.read()
    assert stored.setup_video == SETUP_VIDEO_VGA
    assert stored.adopted == adopted
    restored = case != "second-write-fails"
    assert (stored.step(STEP_RESTORE_DISPLAY) is not None) == restored
    view = vm.view()
    assert [change.kind for change in view.finalization.changes] == [CHANGE_VIDEO_NONE]
    assert not _step(view, STEP_FINALIZE).done
    assert not view.actions[ACTION_RESTORE_DISPLAY].visible

    # Once the stages before finalize are answered, finalizing again
    # switches the display off
    stored = update_record(
        conn, vm.dom, lambda current: _answered(current, _steps_before(STAGE_FINALIZE)), now=LATER
    )
    assert vm.view().current_stage == STAGE_FINALIZE
    assert apply_finalization(conn, vm.dom, stored, now=LATER).changed
    assert [video.model for video in vm.guest().devices.video] == ["none"]


def _assert_no_disguise(xml):
    root = ET.fromstring(xml)
    for xpath in FORBIDDEN_XPATHS:
        assert root.find(xpath) is None, xpath
    for text in FORBIDDEN_TEXT:
        assert text not in xml, text


@pytest.mark.usefixtures("xml_backend")
def test_bluevm_provisioning_compare_files():
    conn = wizard_conn()
    install = _install_xml(conn)
    utils.diff_compare(install, os.path.join(COMPAREDIR, "wizard-install.xml"))
    _assert_no_disguise(install)
    for looking_glass, filename in ((True, "wizard-final.xml"), (False, "wizard-final-direct.xml")):
        options = reference_options(looking_glass)
        guest = parse_guest(conn, build_guest(conn, options).get_xml())
        apply_plan(guest, plan_finalization(guest, new_record(guest, options, now=NOW)))
        final = guest.get_xml()
        utils.diff_compare(final, os.path.join(COMPAREDIR, filename))
        _assert_no_disguise(final)


#####################
# Adopt and listing #
#####################


def test_bluevm_provisioning_adopt_record():
    conn = wizard_conn()
    guest, record = _install_guest(conn)
    adopted = adopt_record(guest, now=NOW)
    assert adopted.adopted
    assert adopted.uuid == PREDICTABLE_UUID
    assert adopted.setup_video == SETUP_VIDEO_VGA
    assert adopted.media == [
        InstallMedia(ROLE_WINDOWS, "sata", "sda", WINDOWS_ISO),
        InstallMedia(ROLE_VIRTIO_WIN, "sata", "sdb", VIRTIO_WIN_ISO),
    ]
    assert adopted.created_volume is None
    assert not adopted.access_fixes
    assert record.media == adopted.media
    assert not record.adopted

    # T-20: no security answer is taken from the XML, which has a TPM and
    # Secure Boot firmware
    assert guest.devices.tpm
    assert 'name="secure-boot"' in guest.get_xml()
    assert adopted.steps == {}
    assert record.steps == {}

    final = _finalize(guest, record)
    adopted = adopt_record(final, now=NOW)
    assert adopted.setup_video is None
    assert not adopted.media

    # A setup display is a single vga device: not the first of several
    two = parse_guest(
        conn,
        _replace_once(
            _install_xml(conn), "</devices>", '<video><model type="virtio"/></video></devices>'
        ),
    )
    assert [video.model for video in two.devices.video] == [SETUP_VIDEO_VGA, "virtio"]
    assert adopt_record(two, now=NOW).setup_video is None
    assert new_record(two, reference_options(), now=NOW).setup_video is None

    # new_record() names the media by the chosen ISOs
    options = reference_options()
    options.install_iso, options.virtio_win_iso = VIRTIO_WIN_ISO, WINDOWS_ISO
    swapped = new_record(parse_guest(conn, _install_xml(conn)), options, now=NOW)
    assert [(medium.role, medium.target) for medium in swapped.media] == [
        (ROLE_WINDOWS, "sdb"),
        (ROLE_VIRTIO_WIN, "sda"),
    ]
    fixes = [AccessFix("/home/user", "qemu")]
    created = CreatedVolume("default", "a.qcow2", "/k", "/v/a.qcow2")
    full = new_record(parse_guest(conn, _install_xml(conn)), options, created, NOW, fixes)
    assert full.created_volume == created
    assert full.access_fixes == fixes
    with pytest.raises(RecordError):
        new_record(
            parse_guest(conn, _install_xml(conn)), options, access_fixes=[AccessFix("x", "qemu")]
        )


def test_bluevm_provisioning_reset_record():
    conn = wizard_conn()
    cases = (
        ("win11-mismatch", COPY_UUID, RECORD_MISMATCH),
        ("win11-norecord", COPY_UUID_2, RECORD_NONE),
        ("win11-badrecord", COPY_UUID_3, RECORD_INVALID),
    )
    for name, uuid, state in cases:
        dom = _copy_static(conn, name, name + "-copy", uuid)
        assert read_record_state(conn, dom) == (None, state)
        record = reset_record(conn, dom, now=LATER)
        assert record.uuid == uuid
        assert record.adopted
        assert record.created == LATER
        assert read_record_state(conn, dom) == (record, RECORD_OK)
        # The adopted record never offers Start Over (O-W19), although the
        # install XML is not finalized
        guest = parse_guest(conn, dom.XMLDesc(_INACTIVE))
        assert not is_finalized(guest, record)
        view = evaluate(guest, record, *domain_state(dom))
        assert not view.actions[ACTION_START_OVER].visible
        assert "Delete in the virt-manager main window" in view.actions[ACTION_START_OVER].reason

    for name in ("win11-recorded", "win11-futurerecord"):
        dom = conn.lookupByName(name)
        before = state_snapshot(conn)
        wrapped = RecordingDomain(dom)
        with pytest.raises(ActionError):
            reset_record(conn, wrapped, now=LATER)
        assert not wrapped.calls
        assert state_snapshot(conn) == before


def test_bluevm_provisioning_list_setup_vms():
    conn = wizard_conn()
    _copy_static(conn, "win11-recorded", "win11-clone", COPY_UUID)
    # A marked transient domain is not listed: blueVM changes only VMs that
    # libvirt keeps defined
    transient = build_guest(conn, reference_options(name="win11-transient"))
    transient.uuid = COPY_UUID_2
    assert not conn.createXML(transient.get_xml(), 0).isPersistent()
    before = state_snapshot(conn)
    found = list_setup_vms(conn)
    assert state_snapshot(conn) == before
    assert [vm.name for vm in found] == [
        "win11-badrecord",
        "win11-clone",
        "win11-futurerecord",
        "win11-mismatch",
        "win11-newer",
        "win11-norecord",
        "win11-recorded",
    ]
    listed = {vm.name: vm for vm in found}
    expected = {
        "win11-recorded": (RECORD_OK, STAGE_DRIVERS, 1),
        "win11-norecord": (RECORD_NONE, STAGE_INSTALL, 1),
        "win11-badrecord": (RECORD_INVALID, STAGE_INSTALL, 1),
        "win11-futurerecord": (RECORD_TOO_NEW, STAGE_INSTALL, 1),
        "win11-mismatch": (RECORD_MISMATCH, STAGE_INSTALL, 1),
        "win11-clone": (RECORD_MISMATCH, STAGE_INSTALL, 1),
        "win11-newer": (RECORD_NONE, STAGE_INSTALL, 2),
    }
    for name, (record_state, stage, marker) in expected.items():
        vm = listed[name]
        assert (vm.record_state, vm.stage, vm.marker_version) == (record_state, stage, marker), name
        assert (vm.read_only_reason is None) == (record_state == RECORD_OK), name
    assert listed["win11-recorded"].uuid == STATIC_UUIDS["win11-recorded"]
    assert listed["win11-clone"].uuid == COPY_UUID
    assert "newer blueVM (marker version 2)" in listed["win11-newer"].read_only_reason


##########
# Resume #
##########


def test_bluevm_provisioning_resume_same_connection():
    """T-11: everything comes back from libvirt after the objects are gone"""
    conn = wizard_conn()
    vm = _define_vm(conn, steps=_steps_before(STAGE_DRIVERS) + ["guest-tools"])
    uuid = vm.uuid
    del vm

    def stage_of(active):
        dom = conn.lookupByUUIDString(uuid)
        record, record_state = read_record_state(conn, dom)
        state, is_active = domain_state(dom)
        assert is_active == active
        view = evaluate(parse_guest(conn, dom.XMLDesc(_INACTIVE)), record, state, is_active)
        assert record_state == RECORD_OK
        return view.current_stage

    assert stage_of(False) == STAGE_DRIVERS
    conn.lookupByUUIDString(uuid).create()
    assert stage_of(True) == STAGE_DRIVERS


def test_bluevm_provisioning_resume_restart():
    """A second connection, as after a reboot, sees the static record"""
    for _attempt in range(2):
        conn = wizard_conn()
        dom = conn.lookupByName("win11-recorded")
        record, record_state = read_record_state(conn, dom)
        guest = parse_guest(conn, dom.XMLDesc(_INACTIVE))
        view = evaluate(guest, record, *domain_state(dom), record_state=record_state)
        assert view.current_stage == STAGE_DRIVERS
        assert view.actions[ACTION_START].label == "Start VM..."


_FAILURES = [
    "first-start",
    "start-record-write",
    "finalize-define",
    "finalize-post-check",
    "restore",
]


@pytest.mark.parametrize("failure", _FAILURES)
def test_bluevm_provisioning_fail_and_resume(monkeypatch, failure):
    """A failed action leaves the stage and the action as they were"""
    monkeypatch.setattr(hostcheck, "run_host_checks", _no_host_checks)
    conn = wizard_conn()
    if failure in ("first-start", "start-record-write"):
        vm = _define_vm(conn)
        stage, action = STAGE_INSTALL, ACTION_START
    else:
        vm = _define_vm(conn, steps=_steps_before(STAGE_FINALIZE))
        stage, action = STAGE_FINALIZE, ACTION_FINALIZE
    assert vm.view().current_stage == stage

    if failure == "first-start":
        failing = FailingDomain(vm.dom, "create", libvirt_error(message="no start"))
        gate = evaluate_start_gate(conn, vm.dom, vm.guest(), vm.record, [])
        with pytest.raises(ActionError):
            start_vm(conn, failing, vm.record, gate, now=LATER)
    elif failure == "start-record-write":
        failing = FailingDomain(vm.dom, "setMetadata", libvirt_error(message="no record"))
        gate = evaluate_start_gate(conn, vm.dom, vm.guest(), vm.record, [])
        assert start_vm(conn, failing, vm.record, gate, now=LATER).notices
        force_off(conn, vm.dom, vm.record)
    elif failure == "finalize-define":

        def define(_xml):
            raise libvirt_error(message="no define")

        monkeypatch.setattr(conn, "defineXML", define)
        with pytest.raises(ActionError):
            apply_finalization(conn, vm.dom, vm.record, now=LATER)
    elif failure == "finalize-post-check":
        _tamper_define(monkeypatch, conn, _change_sound)
        with pytest.raises(ActionError):
            apply_finalization(conn, vm.dom, vm.record, now=LATER)
    else:
        apply_finalization(conn, vm.dom, vm.record, now=LATER)
        stage, action = STAGE_TESTING, ACTION_RESTORE_DISPLAY
        _tamper_define(monkeypatch, conn, _change_sound)
        with pytest.raises(ActionError):
            restore_setup_display(conn, vm.dom, vm.read(), now=LATER)

    view = vm.view()
    assert view.current_stage == stage
    assert view.actions[action].visible
    assert view.actions[action].enabled


#################
# Confirmations #
#################


def _all_text(confirmation):
    return "\n".join([confirmation.text] + confirmation.details + [confirmation.checkbox or ""])


def test_bluevm_provisioning_start_confirmation():
    conn = wizard_conn()
    guest, _record = _install_guest(conn)
    gate = StartGate(
        [
            GateItem("start-connection", STATUS_OK, "Connection", "fine"),
            GateItem("start-hugepages", STATUS_WARNING, "Huge pages", "The host has 14 MiB free."),
            GateItem("start-hostdev:" + GPU, STATUS_INFO, "PCI device " + GPU, "Not read."),
        ]
    )
    confirmation = start_confirmation(guest, "8 GiB", gate)
    text = _all_text(confirmation)
    assert confirmation.text == "Start 'win11-nvidia' and give it the NVIDIA GPU?"
    assert "libvirt gives the GPU functions 0000:01:00.0, 0000:01:00.1 to the VM" in text
    assert "24 GiB of memory is locked in huge pages while the VM runs." in text
    assert "The host keeps about 8 GiB." in text
    assert "Huge pages: The host has 14 MiB free." in text
    assert "Not checked: PCI device 0000:01:00.0. Not read." in text
    assert "If the start fails, the VM stays shut off and you can try again." in text
    assert "fine" not in text
    assert confirmation.checkbox is None
    assert not confirmation.checkbox_required
    # SAF-11: a command that a person can write down and type (gui-6)
    [recovery] = [line for line in confirmation.details if "virsh" in line]
    assert recovery == (
        "If the host desktop stops responding: switch to a text console (Ctrl+Alt+F3), log in, "
        "and run 'sudo virsh -c qemu:///system destroy win11-nvidia'. Write it down before the "
        "first start."
    )
    assert "The host keeps" not in _all_text(start_confirmation(guest, None, gate))

    remote = wizard_conn(VARIANT_REMOTE)
    far = parse_guest(remote, guest.get_xml())
    confirmation = start_confirmation(far, None, StartGate(gate.items, needs_ack=True))
    assert confirmation.checkbox_required
    assert "keeps its own display, disks and input" in confirmation.checkbox
    assert (
        "If the remote host stops responding, use that host's own console and run 'sudo virsh -c "
        "qemu:///system destroy win11-nvidia' there. Write it down before the first start."
    ) in confirmation.details


@pytest.mark.parametrize(
    ("name", "typed"),
    [
        ("win11-nvidia", True),
        ("Win_11.x", True),
        ("w", True),
        # virsh reads it as the id of a VM or as an option
        ("11", False),
        ("11-win", False),
        ("-win11", False),
        ("--help", False),
        # Nothing that a shell or a person could read in another way
        (".win11", False),
        ("_win11", False),
        ("win 11", False),
        ("win11;x", False),
        ("win'11", False),
        ("w\u00edn11", False),
        ("win11\n", False),
        # virsh looks for a VM with that UUID first
        ("abcdef01-2345-6789-abcd-ef0123456789", False),
        ("ABCDEF01-2345-6789-ABCD-EF0123456789", False),
        ("abcdef0123456789abcdef0123456789", False),
        # Not in the form of a UUID
        ("abcdef01-2345-6789-abcd-ef012345678", True),
        ("abcdeg01-2345-6789-abcd-ef0123456789", True),
    ],
)
def test_bluevm_provisioning_start_confirmation_name(name, typed):
    """gui-6: the command has the name of the VM, or the UUID where virsh could misread it"""
    for variant, command in (
        (VARIANT_MAIN, "'sudo virsh -c qemu:///system destroy %s'"),
        (VARIANT_REMOTE, "'sudo virsh -c qemu:///system destroy %s' there"),
    ):
        guest, _record = _install_guest(wizard_conn(variant))
        guest.name = name
        text = _all_text(start_confirmation(guest, None, StartGate([])))
        assert command % (name if typed else PREDICTABLE_UUID) in text


def test_bluevm_provisioning_start_confirmation_advice():
    """
    The warnings and the unchecked items come with their advice, after how
    to recover: a long list must not push that out of sight
    """
    conn = wizard_conn()
    guest, _record = _install_guest(conn)
    gate = StartGate(
        [
            GateItem(
                "start-hugepages", STATUS_WARNING, "Huge pages", "Too few.", "Reserve <them>."
            ),
            GateItem("start-hostdev:" + GPU, STATUS_INFO, "PCI device", "Not read.", "Look at it."),
            GateItem("start-usb:1:2", STATUS_WARNING, "USB device", "Not known."),
            GateItem("start-network:x", STATUS_ERROR, "Network", "It is off.", "Start it."),
        ]
    )
    for other in (conn, wizard_conn(VARIANT_REMOTE)):
        details = start_confirmation(parse_guest(other, guest.get_xml()), None, gate).details
        assert details[-3:] == [
            "Huge pages: Too few.\nHow to fix: Reserve <them>.",
            "USB device: Not known.",
            "Not checked: PCI device. Not read.\nHow to fix: Look at it.",
        ]
        (recovery,) = [index for index, text in enumerate(details) if "virsh" in text]
        assert recovery == len(details) - 5
        assert details[-4].startswith("If the start fails, the VM stays shut off")


def test_bluevm_provisioning_start_confirmation_unknown_host(monkeypatch):
    """What blueVM cannot read of the host says "Not checked" once, not twice"""
    monkeypatch.setattr(provisioning, "_hugepage_status", lambda *_args: None)
    conn = wizard_conn()
    vm = _define_vm(
        conn, record=False, edit=lambda xml: _replace_once(xml, WINDOWS_ISO, "/isos/Win11.iso")
    )
    record = write_record(conn, vm.dom, new_record(vm.guest(), now=NOW), now=NOW)
    gate = evaluate_start_gate(conn, vm.dom, vm.guest(), record, [])
    lines = start_confirmation(vm.guest(), None, gate).details
    assert [line for line in lines if "Not checked" in line] == [
        "Not checked: PCI device 0000:01:00.0. blueVM cannot read the host's PCI devices here.",
        "Not checked: PCI device 0000:01:00.1. blueVM cannot read the host's PCI devices here.",
        "Not checked: Huge pages. blueVM cannot read the free huge pages of the host.",
        "Not checked: DVD drive sda. blueVM cannot read the host's files here.",
    ]


def test_bluevm_provisioning_confirmations():
    conn = wizard_conn()
    guest, record = _install_guest(conn)
    plan = plan_finalization(guest, record)
    confirmation = finalize_confirmation(guest, plan)
    text = _all_text(confirmation)
    assert confirmation.text == "Change the devices of 'win11-nvidia'?"
    for change in plan.changes:
        assert change.text in confirmation.details
    assert "Its UUID, firmware variables (NVRAM) and TPM state are not changed." in text
    assert "BitLocker" in text
    assert "Restore Setup Display undoes the display change." in text
    direct, direct_record = _install_guest(conn, looking_glass=False)
    text = _all_text(finalize_confirmation(direct, plan_finalization(direct, direct_record)))
    assert "Restore Setup Display" not in text
    assert "In monitor mode the emulated display stays." in text

    confirmation = restore_display_confirmation(guest, None)
    assert confirmation.text == "Give 'win11-nvidia' the emulated vga display again?"
    assert "Finalize again afterwards." in _all_text(confirmation)
    assert "the setup record does not name one" in _all_text(confirmation)
    assert "does not name one" not in _all_text(restore_display_confirmation(guest, "vga"))

    assert "pulling the power cable" in _all_text(force_off_confirmation(guest))
    confirmation = console_confirmation(guest)
    assert confirmation.text == "Open the console of 'win11-nvidia'?"
    assert confirmation.details == [
        "The console has no picture now, and it takes keyboard and mouse away from Looking Glass "
        "if that is open."
    ]
    assert confirmation.checkbox is None
    assert reset_record_confirmation(guest, RECORD_NONE).text == (
        "Start a setup record for 'win11-nvidia'?"
    )
    assert "forgets the checklist answers" in reset_record_confirmation(guest, RECORD_INVALID).text
    assert "The VM itself does not change." in _all_text(
        reset_record_confirmation(guest, RECORD_NONE)
    )

    confirmation = start_over_confirmation(guest, record)
    assert confirmation.text == "Delete the VM 'win11-nvidia'?"
    _assert_start_over_text(guest, record, _NOT_SHOWN)
    assert "blueVM never deletes disk images you chose yourself." in confirmation.details
    assert confirmation.checkbox is None
    installed = _answered(record, _steps_before(STAGE_DRIVERS))
    for other in (adopt_record(guest, now=NOW), installed, None):
        _assert_start_over_text(guest, other, _MAY_BE_INSTALLED)
    created = dataclasses.replace(record, created_volume=_created(conn, EXISTING_DISK))
    confirmation = start_over_confirmation(guest, created)
    assert confirmation.checkbox == (
        "Also delete the disk volume blueVM created: %s" % EXISTING_DISK
    )
    assert not confirmation.checkbox_required


def test_bluevm_provisioning_confirmation_names():
    """A name with a space appears only in quoted prose, never in a command"""
    conn = wizard_conn()
    guest, record = _install_guest(conn)
    guest.name = "win 11; rm -rf ~"
    gate = StartGate([GateItem("start-hugepages", STATUS_WARNING, "Huge pages", "few")])
    texts = [
        start_confirmation(guest, "8 GiB", gate),
        finalize_confirmation(guest, plan_finalization(guest, record)),
        restore_display_confirmation(guest),
        force_off_confirmation(guest),
        console_confirmation(guest),
        reset_record_confirmation(guest, RECORD_MISMATCH),
        start_over_confirmation(guest, record),
    ]
    for confirmation in texts:
        text = _all_text(confirmation)
        assert text.count("win 11; rm -rf ~") == text.count("'win 11; rm -rf ~'")
        for line in text.splitlines():
            if "virsh" in line:
                assert "win 11" not in line


##################
# No side effects #
##################


def test_bluevm_provisioning_reads_change_nothing(tmp_path):
    """T-13: evaluating, reading and the gate change no libvirt state"""
    conn = wizard_conn()
    vm = _define_vm(conn)
    tree = FakeHostTree(tmp_path)
    before = state_snapshot(conn)
    wrapped = RecordingDomain(vm.dom)
    guest = vm.guest()
    readiness = readiness_items(conn, guest, [], hostfs=tree.hostfs)
    evaluate(guest, vm.record, STATE_SHUTOFF, False, readiness=readiness, results=[])
    evaluate_start_gate(conn, wrapped, guest, vm.record, [], hostfs=tree.hostfs)
    list_setup_vms(conn)
    read_record(conn, wrapped)
    read_record_state(conn, wrapped)
    for name in STATIC_UUIDS:
        read_record_state(conn, conn.lookupByName(name))
    hugepage_status(conn, tree.hostfs)
    assert not wrapped.calls
    assert state_snapshot(conn) == before
    assert not conn.storagePoolLookupByName("offline").isActive()
    assert not conn.networkLookupByName("isolated").isActive()


def test_bluevm_provisioning_import_hygiene():
    """The pure module loads neither virtManager nor Gtk"""
    code = (
        "import sys\n"
        "import virtinst.bluevm.provisioning\n"
        "bad = [name for name in sys.modules if name == 'virtManager'\n"
        "       or name.startswith('virtManager.') or name == 'gi.repository.Gtk']\n"
        "print(','.join(sorted(bad)))\n"
    )
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == ""
