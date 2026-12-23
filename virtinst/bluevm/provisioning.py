# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Resumable provisioning of a blueVM Windows VM, without GTK: the setup
record, the checklist and its stages, host readiness and the start gate,
and the lifecycle actions start, force off, finalize, restore the setup
display, discard ("Start Over") and reset the record.

The setup record is one element in the domain <metadata>, in its own
namespace PROVISIONING_XMLNS next to the blueVM marker. It holds what
blueVM did and what the user answered about Windows; blueVM checks
nothing inside Windows. Host readiness is never stored: it is measured
again before every start.

Every action that changes a VM first reads its inactive XML and checks
that it is a persistent domain with a supported blueVM marker and the
UUID the record expects (require_bluevm_domain()). A VM without the
marker is never changed. Finalize and restore change the devices with one
defineXML of the parsed SECURE inactive XML while the VM is shut off,
check the stored result, and define libvirt's own text again when the
check fails.

Functions take a virtinst connection (in virt-manager:
vmmConnection.get_backend()) and a libvirt virDomain. They block on
libvirt calls, so a UI calls them from a worker thread.
"""

import collections
import copy
import dataclasses
import datetime
import os
import re
import shlex
import typing
import xml.etree.ElementTree as ET

import libvirt

from ..devices import DeviceDisk, DeviceVideo
from ..logger import log
from . import hostcheck, qemuhook
from .detect import (
    VENDOR_NVIDIA,
    PCIAddress,
    is_host_usb,
    read_pci_devices,
    sysfs_class_lookup,
    sysfs_driver_lookup,
    usb_card_reason,
)
from .diskusers import disk_users, is_host_device, same_file
from .hostfs import local_hostfs
from .profile import LOOKING_GLASS_SHMEM_NAME, is_bluevm_guest, marker_version, parse_guest

# Owner decision O-W1, together with the marker namespace of profile.py
PROVISIONING_XMLNS = "urn:bluevm:libvirt:provisioning:1.0"
PROVISIONING_PREFIX = "bluevmprov"
RECORD_VERSION = 1
# profile.MARKER_VERSION values that this module may change
SUPPORTED_MARKER_VERSIONS = (1,)
MAX_ERROR_CHARS = 1000
MAX_BUILD_CHARS = 64
MAX_PATH_CHARS = 4096
_MAX_NAME_CHARS = 255

# Version N -> function that turns a version N <provisioning> element
# (namespace removed) into a version N + 1 element. RECORD_VERSION,
# SUPPORTED_MARKER_VERSIONS and _MIGRATIONS are read at call time, never
# bound in default arguments, so tests can change them.
_MIGRATIONS = {}

ROLE_WINDOWS = "windows"
ROLE_VIRTIO_WIN = "virtio-win"
_ROLES = (ROLE_WINDOWS, ROLE_VIRTIO_WIN)
_MEDIA_BUS = "sata"
SETUP_VIDEO_VGA = "vga"

STAGE_INSTALL = "install"
STAGE_DRIVERS = "drivers"
STAGE_DISPLAY = "display"
STAGE_SECURITY = "security"
STAGE_FINALIZE = "finalize"
STAGE_TESTING = "testing"
STAGE_DONE = "done"
STAGES = (
    STAGE_INSTALL,
    STAGE_DRIVERS,
    STAGE_DISPLAY,
    STAGE_SECURITY,
    STAGE_FINALIZE,
    STAGE_TESTING,
)

KIND_ACTION = "action"
KIND_CONFIRM = "confirm"
KIND_REPORT = "report"
KIND_RESULT = "result"
VALUE_DONE = "done"
REPORT_ON = "on"
REPORT_OFF = "off"
REPORT_UNKNOWN = "unknown"
RESULT_PASS = "pass"
RESULT_FAIL = "fail"
RESULT_SKIP = "skip"
DISPLAY_LG = "looking-glass"
DISPLAY_DIRECT = "direct"

_KIND_VALUES = {
    KIND_ACTION: (VALUE_DONE,),
    KIND_CONFIRM: (VALUE_DONE,),
    KIND_REPORT: (REPORT_ON, REPORT_OFF, REPORT_UNKNOWN),
    KIND_RESULT: (RESULT_PASS, RESULT_FAIL, RESULT_SKIP),
}

STEP_START_INSTALL = "start-install"
STEP_WINDOWS_INSTALLED = "windows-installed"
STEP_FINALIZE = "finalize"
# Written by restore_setup_display(); not a checklist step
STEP_RESTORE_DISPLAY = "restore-display"

_BOTH = (DISPLAY_LG, DISPLAY_DIRECT)
_LG = (DISPLAY_LG,)
_DIRECT = (DISPLAY_DIRECT,)

# The checklist in display order: step id, stage, kind, display modes.
# step_definitions() adds the translated texts.
_CATALOGUE = (
    (STEP_START_INSTALL, STAGE_INSTALL, KIND_ACTION, _BOTH),
    ("boot-from-dvd", STAGE_INSTALL, KIND_CONFIRM, _BOTH),
    ("storage-driver", STAGE_INSTALL, KIND_CONFIRM, _BOTH),
    (STEP_WINDOWS_INSTALLED, STAGE_INSTALL, KIND_CONFIRM, _BOTH),
    ("guest-tools", STAGE_DRIVERS, KIND_CONFIRM, _BOTH),
    ("nvidia-driver", STAGE_DRIVERS, KIND_CONFIRM, _BOTH),
    ("windows-update", STAGE_DRIVERS, KIND_CONFIRM, _BOTH),
    ("lg-host", STAGE_DISPLAY, KIND_CONFIRM, _LG),
    ("lg-client", STAGE_DISPLAY, KIND_CONFIRM, _LG),
    ("monitor", STAGE_DISPLAY, KIND_CONFIRM, _DIRECT),
    ("secure-boot", STAGE_SECURITY, KIND_REPORT, _BOTH),
    ("tpm", STAGE_SECURITY, KIND_REPORT, _BOTH),
    ("vbs", STAGE_SECURITY, KIND_REPORT, _BOTH),
    ("hvci", STAGE_SECURITY, KIND_REPORT, _BOTH),
    (STEP_FINALIZE, STAGE_FINALIZE, KIND_ACTION, _BOTH),
    ("test-display", STAGE_TESTING, KIND_RESULT, _BOTH),
    ("test-input", STAGE_TESTING, KIND_RESULT, _BOTH),
    ("test-audio", STAGE_TESTING, KIND_RESULT, _BOTH),
    ("test-network", STAGE_TESTING, KIND_RESULT, _BOTH),
    ("test-clipboard", STAGE_TESTING, KIND_RESULT, _LG),
    ("test-gpu", STAGE_TESTING, KIND_RESULT, _BOTH),
    ("test-restart", STAGE_TESTING, KIND_RESULT, _BOTH),
    ("test-cold-start", STAGE_TESTING, KIND_RESULT, _BOTH),
)
_CATALOGUE_IDS = tuple(row[0] for row in _CATALOGUE)
_STEP_KINDS = dict((row[0], row[2]) for row in _CATALOGUE)
_STEP_KINDS[STEP_RESTORE_DISPLAY] = KIND_ACTION
# The order of <step> elements in the record XML; unknown ids follow, sorted
_STEP_ORDER = _CATALOGUE_IDS + (STEP_RESTORE_DISPLAY,)

ACTION_START = "start"
ACTION_CONSOLE = "open-console"
ACTION_FORCE_OFF = "force-off"
ACTION_FINALIZE = "finalize"
ACTION_RESTORE_DISPLAY = "restore-display"
ACTION_RESET_RECORD = "reset-record"
ACTION_START_OVER = "start-over"
ACTION_DISCARD = "discard"
# The actions an <error> of the record may name
_ERROR_ACTIONS = (
    ACTION_START,
    ACTION_FORCE_OFF,
    ACTION_FINALIZE,
    ACTION_RESTORE_DISPLAY,
    ACTION_DISCARD,
)

STATE_SHUTOFF = "shutoff"
STATE_RUNNING = "running"
STATE_PAUSED = "paused"
STATE_SUSPENDED = "suspended"
STATE_STOPPING = "stopping"
STATE_CRASHED = "crashed"
STATE_OTHER = "other"

RECORD_OK = "ok"
RECORD_NONE = "none"
RECORD_INVALID = "invalid"
RECORD_TOO_NEW = "too-new"
RECORD_MISMATCH = "mismatch"

CHANGE_REMOVE_CDROM = "remove-cdrom"
CHANGE_VIDEO_NONE = "video-none"

UNDEFINE_FULL = "full"
UNDEFINE_REDUCED = "reduced"
UNDEFINE_PLAIN = "plain"

# The Host Check result of Phase 4's installed libvirt hook
CHECK_HOOK = "hook"
# How the line begins in which that hook says why it refuses a start
_HOOK_PREFIX = "blueVM hook: "
_PREFIX_GPU_DRIVER = "start-gpu-driver:"
_ITEM_MEMORY = "start-memory"
_HOOK_SAFE_STATUS = hostcheck.STATUS_OK
_STATUSES = (
    hostcheck.STATUS_OK,
    hostcheck.STATUS_WARNING,
    hostcheck.STATUS_ERROR,
    hostcheck.STATUS_INFO,
)

_PCI_DEVICES_DIR = "/sys/bus/pci/devices/"
_BASE_CLASS_DISPLAY = 0x03
_SUBCLASS_AUDIO = 0x0403
_HUGEPAGE_2M_KIB = 2048
_GIB_KIB = 1024 * 1024
_LOCAL_RECOVERY_URI = "qemu:///system"

_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_TIME_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_VERSION_RE = re.compile(r"[1-9][0-9]{0,8}")
_TARGET_RE = re.compile(r"sd[a-z]{1,2}")
_USER_RE = re.compile(r"[a-z_][a-z0-9_.-]{0,31}")
# The start of a VM name that virsh takes for no option and no id, and
# characters that need no quotes in a shell
_VIRSH_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9._-]*")
_STEP_ID_RE = re.compile(r"[a-z0-9-]{1,40}")
_STEP_VALUE_RE = re.compile(r"[a-z0-9-]{1,32}")
# C0 and C1 controls, surrogates and the non-characters U+FFFE/U+FFFF
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff\ufffe\uffff]")

# Sizes of the units libvirt accepts for <shmem><size>, in bytes
_SIZE_UNITS = {
    "b": 1,
    "bytes": 1,
    "kb": 1000,
    "k": 1024,
    "kib": 1024,
    "mb": 1000**2,
    "m": 1024**2,
    "mib": 1024**2,
    "gb": 1000**3,
    "g": 1024**3,
    "gib": 1024**3,
    "tb": 1000**4,
    "t": 1024**4,
    "tib": 1024**4,
}


##########
# Errors #
##########


class RecordError(ValueError):
    """The setup record is malformed or invalid (the VM is then read-only)."""


class RecordTooNew(RecordError):
    """The setup record has a version above RECORD_VERSION (read-only)."""


class NotBlueVMError(ValueError):
    """
    The domain is not one that blueVM may change: transient, without a
    supported blueVM marker, or with another UUID than the record.
    """


class ActionError(Exception):
    """
    A lifecycle action failed or was refused. ``message`` is a short
    translated summary, ``details`` translated text or libvirt's message
    (never None).
    """

    def __init__(self, message, details=""):
        Exception.__init__(self, message)
        self.message = message
        self.details = details or ""


class GateChanged(ActionError):
    """
    The start gate measured right before the start differs from the one
    the user confirmed. ``gate`` is the new StartGate: check again, and ask
    a second time.
    """

    def __init__(self, gate):
        ActionError.__init__(
            self,
            _(
                "The host changed since you confirmed the start. Check the new list and "
                "confirm again."
            ),
        )
        self.gate = gate


################
# Record model #
################


@dataclasses.dataclass(frozen=True)
class InstallMedia:
    """An installation DVD drive that blueVM attached: role, bus, target, ISO path"""

    role: str
    bus: str
    target: str
    source: str


@dataclasses.dataclass(frozen=True)
class CreatedVolume:
    """The disk volume that blueVM created for the VM"""

    pool: str
    name: str
    key: str
    path: str


@dataclasses.dataclass(frozen=True)
class AccessFix:
    """A folder that QEMU's user ``user`` may search since blueVM's fix"""

    dir: str
    user: str


@dataclasses.dataclass(frozen=True)
class StepEntry:
    """One answer or action of the checklist; ``build`` only on report steps"""

    step_id: str
    value: str
    at: str
    build: typing.Optional[str] = None


@dataclasses.dataclass(frozen=True)
class LastError:
    """The last failed action, shown until the next successful action"""

    action: str
    at: str
    text: str


@dataclasses.dataclass
class ProvisioningRecord:
    """
    The setup record of one VM. Change it with the with_*/without_*
    methods, which return a changed copy. Times are UTC text in the form
    YYYY-MM-DDTHH:MM:SSZ; ``now`` arguments take None (the current time),
    a datetime or such a text.
    """

    version: int
    uuid: str
    created: str
    updated: str
    setup_video: typing.Optional[str] = None
    media: typing.List[InstallMedia] = dataclasses.field(default_factory=list)
    created_volume: typing.Optional[CreatedVolume] = None
    access_fixes: typing.List[AccessFix] = dataclasses.field(default_factory=list)
    steps: typing.Dict[str, StepEntry] = dataclasses.field(default_factory=dict)
    last_error: typing.Optional[LastError] = None
    adopted: bool = False

    def copy(self):
        return dataclasses.replace(
            self,
            media=list(self.media),
            access_fixes=list(self.access_fixes),
            steps=dict(self.steps),
        )

    def step(self, step_id):
        """The StepEntry of ``step_id``, or None"""
        return self.steps.get(step_id)

    def with_step(self, step_id, value, now=None, build=None):
        """
        A copy with the step set to ``value``. ``build`` (the Windows
        version text the user typed) is kept on report steps only, cleaned
        of control characters and cut to MAX_BUILD_CHARS. Raises
        RecordError for a value that does not fit the step.
        """
        kind = _STEP_KINDS.get(step_id)
        if not _valid_step_value(step_id, kind, value):
            raise _invalid("step/@value")
        build = _clean_text(build, MAX_BUILD_CHARS) if kind == KIND_REPORT else ""
        record = self.copy()
        record.steps[step_id] = StepEntry(step_id, value, _timestamp(now), build or None)
        return record

    def without_step(self, step_id):
        record = self.copy()
        record.steps.pop(step_id, None)
        return record

    def with_access_fixes(self, fixes):
        """A copy that also has the AccessFix list ``fixes``, each folder once"""
        record = self.copy()
        record.access_fixes = list(dict.fromkeys(record.access_fixes + list(fixes)))
        return record

    def with_error(self, action, text, now=None):
        """A copy with the error of ``action``, cleaned and cut to MAX_ERROR_CHARS"""
        if action not in _ERROR_ACTIONS:
            raise _invalid("error action")
        record = self.copy()
        record.last_error = LastError(action, _timestamp(now), _clean_text(text, MAX_ERROR_CHARS))
        return record

    def without_error(self):
        record = self.copy()
        record.last_error = None
        return record


def _invalid(what):
    return RecordError(_("The setup record is not valid: %s.") % what)


def _timestamp(now=None):
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    if isinstance(now, str):
        if not _valid_time(now):
            raise ValueError("Invalid time text %r" % (now,))
        return now
    if now.tzinfo is not None:
        now = now.astimezone(datetime.timezone.utc)
    return now.strftime(_TIME_FORMAT)


def _valid_time(text):
    if not isinstance(text, str) or not _TIME_RE.fullmatch(text):
        return False
    try:
        datetime.datetime.strptime(text, _TIME_FORMAT)
    except ValueError:
        return False
    return True


def _clean_text(text, limit):
    """``text`` without control characters, cut to ``limit`` characters"""
    text = _CONTROL_RE.sub(" ", str(text or "")).strip()
    if len(text) > limit:
        text = text[: limit - 1] + "\u2026"
    return text


def _valid_text(text, limit, allow_empty=False):
    if not isinstance(text, str) or len(text) > limit or _CONTROL_RE.search(text):
        return False
    return allow_empty or bool(text)


def _valid_path(path, absolute=False):
    if not _valid_text(path, MAX_PATH_CHARS):
        return False
    return path.startswith("/") or not absolute


def _valid_step_value(step_id, kind, value):
    if not isinstance(step_id, str) or not _STEP_ID_RE.fullmatch(step_id):
        return False
    if not isinstance(value, str):
        return False
    if kind is None:
        return bool(_STEP_VALUE_RE.fullmatch(value))
    return value in _KIND_VALUES[kind]


def _check_media(media):
    roles = set()
    targets = set()
    for medium in media:
        if not isinstance(medium, InstallMedia):
            raise _invalid("install/media")
        if medium.role not in _ROLES or medium.role in roles:
            raise _invalid("install/media/@role")
        if medium.bus != _MEDIA_BUS:
            raise _invalid("install/media/@bus")
        if not isinstance(medium.target, str) or not _TARGET_RE.fullmatch(medium.target):
            raise _invalid("install/media/@target")
        if medium.target in targets:
            raise _invalid("install/media/@target")
        if not _valid_path(medium.source):
            raise _invalid("install/media/@source")
        roles.add(medium.role)
        targets.add(medium.target)


def _check_created_volume(volume):
    if volume is None:
        return
    if not isinstance(volume, CreatedVolume):
        raise _invalid("created-volume")
    if not _valid_text(volume.pool, _MAX_NAME_CHARS):
        raise _invalid("created-volume/@pool")
    if not _valid_text(volume.name, _MAX_NAME_CHARS) or "/" in volume.name:
        raise _invalid("created-volume/@name")
    if not _valid_text(volume.key, MAX_PATH_CHARS):
        raise _invalid("created-volume/@key")
    if not _valid_path(volume.path, absolute=True):
        raise _invalid("created-volume/@path")


def _check_steps(steps):
    for step_id, entry in steps.items():
        if not isinstance(entry, StepEntry) or entry.step_id != step_id:
            raise _invalid("step")
        kind = _STEP_KINDS.get(step_id)
        if not _valid_step_value(step_id, kind, entry.value):
            raise _invalid("step/@value")
        if not _valid_time(entry.at):
            raise _invalid("step/@at")
        if entry.build is not None:
            if kind != KIND_REPORT or not _valid_text(entry.build, MAX_BUILD_CHARS):
                raise _invalid("step/@build")


def _validate_record(record):
    """Raise RecordError unless ``record`` follows the field rules"""
    version = record.version
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise _invalid("@version")
    if not isinstance(record.uuid, str) or not _UUID_RE.fullmatch(record.uuid):
        raise _invalid("@uuid")
    for name in ("created", "updated"):
        if not _valid_time(getattr(record, name)):
            raise _invalid("@" + name)
    if not isinstance(record.adopted, bool):
        raise _invalid("@adopted")
    if record.setup_video not in (None, SETUP_VIDEO_VGA):
        raise _invalid("install/@setup-video")
    _check_media(record.media)
    _check_created_volume(record.created_volume)
    for fix in record.access_fixes:
        if not isinstance(fix, AccessFix) or not _valid_path(fix.dir, absolute=True):
            raise _invalid("access-fix/@dir")
        if not isinstance(fix.user, str) or not _USER_RE.fullmatch(fix.user):
            raise _invalid("access-fix/@user")
    _check_steps(record.steps)
    error = record.last_error
    if error is not None:
        if not isinstance(error, LastError) or error.action not in _ERROR_ACTIONS:
            raise _invalid("error/@action")
        if not _valid_time(error.at):
            raise _invalid("error/@at")
        if not _valid_text(error.text, MAX_ERROR_CHARS, allow_empty=True):
            raise _invalid("error")


##############
# Record XML #
##############


def _ordered_steps(steps):
    order = {step_id: index for index, step_id in enumerate(_STEP_ORDER)}
    return sorted(steps.values(), key=lambda e: (order.get(e.step_id, len(order)), e.step_id))


def record_to_xml(record):
    """
    The record as unprefixed XML text without a namespace, as setMetadata()
    takes it: attributes and children in a fixed order. Raises RecordError
    for an invalid record.
    """
    _validate_record(record)
    root = ET.Element("provisioning")
    root.set("version", str(record.version))
    root.set("uuid", record.uuid)
    root.set("created", record.created)
    root.set("updated", record.updated)
    if record.adopted:
        root.set("adopted", "yes")
    if record.setup_video is not None or record.media:
        install = ET.SubElement(root, "install")
        if record.setup_video is not None:
            install.set("setup-video", record.setup_video)
        for medium in record.media:
            element = ET.SubElement(install, "media")
            element.set("role", medium.role)
            element.set("bus", medium.bus)
            element.set("target", medium.target)
            element.set("source", medium.source)
    volume = record.created_volume
    if volume is not None:
        element = ET.SubElement(root, "created-volume")
        element.set("pool", volume.pool)
        element.set("name", volume.name)
        element.set("key", volume.key)
        element.set("path", volume.path)
    for fix in record.access_fixes:
        element = ET.SubElement(root, "access-fix")
        element.set("dir", fix.dir)
        element.set("user", fix.user)
    for entry in _ordered_steps(record.steps):
        element = ET.SubElement(root, "step")
        element.set("id", entry.step_id)
        element.set("value", entry.value)
        element.set("at", entry.at)
        if entry.build is not None:
            element.set("build", entry.build)
    if record.last_error is not None:
        element = ET.SubElement(root, "error")
        element.set("action", record.last_error.action)
        element.set("at", record.last_error.at)
        element.text = record.last_error.text
    return ET.tostring(root, encoding="unicode")


def _parse_xml(text):
    if not isinstance(text, str):
        raise _invalid("no XML text")
    # libvirt never returns a document type declaration in domain XML
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise _invalid("document type declaration")
    try:
        return ET.fromstring(text)
    except ET.ParseError as e:
        raise RecordError(_("The setup record is not valid XML: %s") % e) from e


def _strip_namespace(root):
    """Remove the provisioning namespace from the element names in place"""
    prefix = "{%s}" % PROVISIONING_XMLNS
    for element in root.iter():
        if isinstance(element.tag, str) and element.tag.startswith(prefix):
            element.tag = element.tag[len(prefix) :]


def _parse_version(text):
    if not isinstance(text, str) or not _VERSION_RE.fullmatch(text):
        raise _invalid("@version")
    return int(text)


def _check_attributes(element, allowed, required):
    for name in element.attrib:
        if name not in allowed:
            raise _invalid("unknown attribute of <%s>" % element.tag)
    for name in required:
        if name not in element.attrib:
            raise _invalid("missing attribute %s of <%s>" % (name, element.tag))


def _blank(text):
    return text is None or not text.strip()


def _check_children_text(element):
    if not _blank(element.text):
        raise _invalid("text in <%s>" % element.tag)
    for child in element:
        if not _blank(child.tail):
            raise _invalid("text in <%s>" % element.tag)


def _check_leaf(element):
    if len(element) or not _blank(element.text):
        raise _invalid("content in <%s>" % element.tag)


def _parse_install(element, record):
    _check_attributes(element, ("setup-video",), ())
    _check_children_text(element)
    record.setup_video = element.get("setup-video")
    for child in element:
        if child.tag != "media":
            raise _invalid("unknown element in <install>")
        names = ("role", "bus", "target", "source")
        _check_attributes(child, names, names)
        _check_leaf(child)
        record.media.append(InstallMedia(*[child.get(name) for name in names]))


def _parse_record(root, version):
    _check_attributes(
        root,
        ("version", "uuid", "created", "updated", "adopted"),
        ("version", "uuid", "created", "updated"),
    )
    _check_children_text(root)
    adopted = root.get("adopted")
    if adopted not in (None, "yes"):
        raise _invalid("@adopted")
    record = ProvisioningRecord(
        version=version,
        uuid=root.get("uuid"),
        created=root.get("created"),
        updated=root.get("updated"),
        adopted=adopted == "yes",
    )
    single = set()
    for child in root:
        tag = child.tag
        if tag in ("install", "created-volume", "error"):
            if tag in single:
                raise _invalid("second <%s>" % tag)
            single.add(tag)
        if tag == "install":
            _parse_install(child, record)
        elif tag == "created-volume":
            names = ("pool", "name", "key", "path")
            _check_attributes(child, names, names)
            _check_leaf(child)
            record.created_volume = CreatedVolume(*[child.get(name) for name in names])
        elif tag == "access-fix":
            _check_attributes(child, ("dir", "user"), ("dir", "user"))
            _check_leaf(child)
            record.access_fixes.append(AccessFix(child.get("dir"), child.get("user")))
        elif tag == "step":
            _check_attributes(child, ("id", "value", "at", "build"), ("id", "value", "at"))
            _check_leaf(child)
            step_id = child.get("id")
            if step_id in record.steps:
                raise _invalid("second <step> with one id")
            record.steps[step_id] = StepEntry(
                step_id, child.get("value"), child.get("at"), child.get("build")
            )
        elif tag == "error":
            _check_attributes(child, ("action", "at"), ("action", "at"))
            if len(child):
                raise _invalid("content in <error>")
            record.last_error = LastError(child.get("action"), child.get("at"), child.text or "")
        else:
            raise _invalid("unknown element")
    _validate_record(record)
    return record


def _record_from_root(root):
    _strip_namespace(root)
    if root.tag != "provisioning":
        raise _invalid("root element")
    version = _parse_version(root.get("version"))
    if version > RECORD_VERSION:
        raise RecordTooNew(
            _(
                "This VM's setup record was written by a newer blueVM (record version "
                "%(version)d). This version will not change it."
            )
            % {"version": version}
        )
    while version < RECORD_VERSION:
        migrate = _MIGRATIONS.get(version)
        if migrate is None:
            raise RecordError(
                _("blueVM cannot update a setup record of version %(version)d.")
                % {"version": version}
            )
        root = migrate(root)
        if root is None or root.tag != "provisioning":
            raise _invalid("migration result")
        if _parse_version(root.get("version")) != version + 1:
            raise _invalid("migration result version")
        version += 1
    return _parse_record(root, version)


def record_from_xml(text):
    """
    Parse the record text that dom.metadata() returns: check the root and
    the version, raise RecordTooNew above RECORD_VERSION, apply the
    migrations up to RECORD_VERSION in memory and validate the result.
    Raises RecordError for anything that is not a valid record.
    """
    return _record_from_root(_parse_xml(text))


def record_from_domain_xml(domain_xml):
    """
    The record in the <metadata> of a domain XML text, or None when there
    is none. Raises RecordError like record_from_xml().
    """
    root = _parse_xml(domain_xml)
    found = root.findall("./metadata/{%s}provisioning" % PROVISIONING_XMLNS)
    if not found:
        return None
    if len(found) > 1:
        raise _invalid("second <provisioning>")
    return _record_from_root(copy.deepcopy(found[0]))


def _sata_cdroms(guest):
    """The cdrom disks with a source that a record can name"""
    found = []
    for disk in guest.devices.disk:
        if not disk.is_cdrom() or disk.bus != _MEDIA_BUS:
            continue
        source = disk.get_source_path()
        if source and isinstance(disk.target, str) and _TARGET_RE.fullmatch(disk.target):
            found.append(disk)
    return found


def _same_path(conn, first, second):
    return bool(first and second) and same_file(conn, first, second)


def _install_media(guest, options):
    cdroms = _sata_cdroms(guest)
    if options is None:
        pairs = zip(_ROLES, cdroms)
    else:
        wanted = ((ROLE_WINDOWS, options.install_iso), (ROLE_VIRTIO_WIN, options.virtio_win_iso))
        pairs = []
        for role, path in wanted:
            for disk in cdroms:
                if _same_path(guest.conn, disk.get_source_path(), path):
                    pairs.append((role, disk))
                    break
    return [
        InstallMedia(role, _MEDIA_BUS, disk.target, disk.get_source_path()) for role, disk in pairs
    ]


def _setup_video(guest):
    videos = guest.devices.video
    if len(videos) == 1 and videos[0].model == SETUP_VIDEO_VGA:
        return SETUP_VIDEO_VGA
    return None


def _make_record(guest, options, created_volume, now, access_fixes, adopted):
    stamp = _timestamp(now)
    record = ProvisioningRecord(
        version=RECORD_VERSION,
        uuid=guest.uuid,
        created=stamp,
        updated=stamp,
        setup_video=_setup_video(guest),
        media=_install_media(guest, options),
        created_volume=created_volume,
        access_fixes=list(access_fixes or ()),
        adopted=adopted,
    )
    _validate_record(record)
    return record


def new_record(guest, options=None, created_volume=None, now=None, access_fixes=()):
    """
    The record of a VM that blueVM just defined. ``guest`` is parsed from
    the stored XML. The SATA cdroms whose source is options.install_iso or
    options.virtio_win_iso become the install media; ``setup_video`` is
    "vga" when the only video device has that model. Security steps are
    never filled in from the XML: only the user reports them. Raises
    RecordError when a value cannot be stored, for example a path with a
    control character.
    """
    return _make_record(guest, options, created_volume, now, access_fixes, False)


def adopt_record(guest, now=None):
    """
    A record for a blueVM VM without a usable one: the first SATA cdrom
    with a source is the Windows DVD and the second the virtio-win DVD.
    """
    return _make_record(guest, None, None, now, (), True)


###########################
# Store and marker check  #
###########################


class CheckedDomain:
    """A checked blueVM domain: ``guest`` is parsed from ``raw_xml``, libvirt's text"""

    def __init__(self, guest, raw_xml):
        self.guest = guest
        self.raw_xml = raw_xml


def _marker_problem(guest):
    """Translated reason why blueVM must not change ``guest``, or None"""
    if not is_bluevm_guest(guest):
        return (
            _("The VM '%s' was not created by blueVM, so blueVM does not change it.") % guest.name
        )
    version = marker_version(guest)
    if version is None:
        return _("The blueVM marker of the VM '%s' is not valid, so blueVM does not change it.") % (
            guest.name
        )
    if version not in SUPPORTED_MARKER_VERSIONS:
        return _(
            "The VM '%(name)s' was created by a newer blueVM (marker version %(version)d). "
            "This version does not change it."
        ) % {"name": guest.name, "version": version}
    return None


def require_bluevm_domain(conn, dom, expected_uuid=None, *, secure=False):
    """
    Read the inactive XML of ``dom`` (SECURE with ``secure``, required
    whenever the XML feeds a define) and return a CheckedDomain. Raises
    NotBlueVMError when the domain is transient, has no blueVM marker of
    a supported version, or does not have ``expected_uuid``.
    """
    flags = libvirt.VIR_DOMAIN_XML_INACTIVE
    if secure:
        flags |= libvirt.VIR_DOMAIN_XML_SECURE
    raw = dom.XMLDesc(flags)
    guest = parse_guest(conn, raw)
    if not dom.isPersistent():
        raise NotBlueVMError(
            _(
                "The VM '%s' is not a persistent libvirt domain. blueVM changes only VMs "
                "that libvirt keeps defined."
            )
            % guest.name
        )
    problem = _marker_problem(guest)
    if problem:
        raise NotBlueVMError(problem)
    if expected_uuid is not None and expected_uuid != guest.uuid:
        raise NotBlueVMError(
            _(
                "The setup record belongs to the VM with UUID %(expected)s, but this VM has "
                "the UUID %(uuid)s. blueVM does not change it with that record."
            )
            % {"expected": expected_uuid, "uuid": guest.uuid}
        )
    return CheckedDomain(guest, raw)


def read_record(conn, dom):  # pylint: disable=unused-argument
    """
    The record of ``dom`` from its persistent configuration, or None when it
    has none. Raises RecordError (or RecordTooNew) for an invalid record.
    A read never writes, also not after a migration.
    """
    try:
        text = dom.metadata(
            libvirt.VIR_DOMAIN_METADATA_ELEMENT,
            PROVISIONING_XMLNS,
            libvirt.VIR_DOMAIN_AFFECT_CONFIG,
        )
    except libvirt.libvirtError as e:
        if e.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN_METADATA:
            return None
        raise
    return record_from_xml(text)


def read_record_state(conn, dom):
    """
    (record, record_state) for evaluate(): the record when it is valid and
    names this domain, and one of RECORD_OK, RECORD_NONE, RECORD_INVALID,
    RECORD_TOO_NEW or RECORD_MISMATCH.
    """
    try:
        record = read_record(conn, dom)
    except RecordTooNew:
        return None, RECORD_TOO_NEW
    except RecordError:
        return None, RECORD_INVALID
    if record is None:
        return None, RECORD_NONE
    if record.uuid != dom.UUIDString():
        return None, RECORD_MISMATCH
    return record, RECORD_OK


def _current_error(record, active):
    """The last error of ``record``, but not that of a start while the VM runs (``active``)"""
    error = record.last_error if record else None
    return None if active and error and error.action == ACTION_START else error


def write_record(conn, dom, record, now=None):
    """
    Store ``record`` in the persistent configuration of ``dom``, and in
    the live one while it runs. Checks the marker and the UUID first, and
    refuses a record whose version is not RECORD_VERSION. Sets
    record.updated and returns the record. While the VM runs, the error of
    a start goes: another start worked since then.
    """
    require_bluevm_domain(conn, dom, record.uuid)
    if record.version != RECORD_VERSION:
        raise RecordError(
            _(
                "blueVM writes setup records of version %(version)d only; this record has "
                "version %(record)d."
            )
            % {"version": RECORD_VERSION, "record": record.version}
        )
    stamp = _timestamp(now)
    active = dom.isActive()
    error = _current_error(record, active)
    xml = record_to_xml(dataclasses.replace(record, updated=stamp, last_error=error))
    flags = libvirt.VIR_DOMAIN_AFFECT_CONFIG
    if active:
        flags |= libvirt.VIR_DOMAIN_AFFECT_LIVE
    dom.setMetadata(
        libvirt.VIR_DOMAIN_METADATA_ELEMENT,
        xml,
        PROVISIONING_PREFIX,
        PROVISIONING_XMLNS,
        flags,
    )
    record.updated = stamp
    record.last_error = error
    return record


def update_record(conn, dom, change, now=None):
    """
    Read the record again, apply ``change(record) -> record`` and write the
    result. libvirt has no compare-and-swap for metadata: a concurrent
    client loses at most one change. Raises RecordError without a record.
    """
    require_bluevm_domain(conn, dom)
    record = read_record(conn, dom)
    if record is None:
        raise RecordError(_("This VM has no setup record."))
    return write_record(conn, dom, change(record), now)


#####################
# Stages and steps  #
#####################


StepDef = collections.namedtuple("StepDef", "step_id stage kind modes label help_text")


def display_mode(guest):
    """DISPLAY_LG when the guest has the Looking Glass shared memory, else DISPLAY_DIRECT"""
    for shmem in guest.devices.shmem:
        if shmem.name == LOOKING_GLASS_SHMEM_NAME:
            return DISPLAY_LG
    return DISPLAY_DIRECT


def has_emulated_display(guest):
    """
    True when the console window can show a picture: the guest has a video
    device with another model than "none". ``guest`` is parsed from the live
    XML while the VM runs, else from the stored one.
    """
    return any(model != "none" for model in _video_models(guest))


def _step_texts(mode):
    """step id -> (label, help text); built at call time so that _() applies"""
    lg = mode == DISPLAY_LG
    texts = {
        STEP_START_INSTALL: (
            _("Start the VM for the Windows installation"),
            _("blueVM checks the host first. The console window opens when the VM runs."),
        ),
        # Only Enter: the firmware passes no other character of the virtio keyboard on
        "boot-from-dvd": (
            _("Windows Setup started from the DVD"),
            _(
                'Press Enter at "Press any key to boot from CD or DVD": other keys do nothing '
                "there, and the line stays only a few seconds. If you missed it, use Force Off, "
                "then Start again. If the console stays black, look at the monitor on the NVIDIA "
                "card: the firmware may show its screens there."
            ),
        ),
        "storage-driver": (
            _("The disk appeared after loading the storage driver"),
            _(
                "Select location to install Windows 11 > Load Driver > Browse > the virtio-win "
                "DVD > viostor > w11 > amd64. Load NetKVM > w11 > amd64 the same way: it is the "
                "driver for the network."
            ),
        ),
        STEP_WINDOWS_INSTALLED: (
            _("Windows finished installing and shows the desktop"),
            _(
                "If Windows asks for a network and finds none: Install driver > the virtio-win "
                "DVD > NetKVM > w11 > amd64."
            ),
        ),
        "guest-tools": (
            _("Installed the virtio-win guest tools from the virtio-win DVD"),
            _(
                "In Windows, open the DVD drive virtio-win in Explorer and run "
                "virtio-win-guest-tools.exe."
            ),
        ),
        "nvidia-driver": (
            _("Installed the official NVIDIA driver"),
            _(
                "In Windows, download the driver for your card from nvidia.com and install it. "
                "Device Manager then shows the GPU without an error."
            ),
        ),
        "windows-update": (_("Installed the Windows updates and restarted Windows"), None),
        "lg-host": (
            _("Installed the Looking Glass host application in Windows"),
            _(
                "Use the same version as the client on this computer. A monitor or a dummy "
                "plug must be connected to the NVIDIA card."
            ),
        ),
        "lg-client": (
            _("The Looking Glass client on this computer shows Windows"),
            _(
                "The client connects to the VM's SPICE address and port, which the Setup tab "
                "shows while the VM runs. The shared memory file /dev/shm/looking-glass must "
                "be writable for your user, a host preparation step that the guide describes."
            ),
        ),
        "monitor": (
            _("A monitor on the NVIDIA card shows Windows"),
            _(
                "Windows also shows the emulated display in the console window. Set the NVIDIA "
                "monitor as the main display in Settings > System > Display."
            ),
        ),
        "secure-boot": (_("Secure Boot"), _("System Information: Secure Boot State")),
        "tpm": (_("TPM 2.0"), _("tpm.msc: The TPM is ready for use, version 2.0")),
        "vbs": (
            _("Virtualization-based security"),
            _("System Information: Virtualization-based security: Running"),
        ),
        "hvci": (
            _("Memory integrity"),
            _("Windows Security > Device security > Core isolation"),
        ),
        STEP_FINALIZE: (
            (
                _("Remove the installation DVD drives and switch off the emulated display")
                if lg
                else _("Remove the installation DVD drives")
            ),
            (
                _("The picture then comes only from the NVIDIA GPU through Looking Glass.")
                if lg
                else _(
                    "The emulated display stays: the console window is the keyboard and mouse "
                    "path."
                )
            ),
        ),
        "test-display": (
            _("Picture"),
            (
                _("Looking Glass shows Windows at the chosen resolution.")
                if lg
                else _("The monitor on the NVIDIA card shows Windows.")
            ),
        ),
        "test-input": (
            _("Keyboard and mouse"),
            _("In the Looking Glass client.") if lg else _("In the console window."),
        ),
        "test-audio": (
            _("Sound"),
            (
                _("Through the Looking Glass client.")
                if lg
                else _("Through the HDMI or DisplayPort audio of the monitor.")
            ),
        ),
        "test-network": (_("A web page loads in Windows"), None),
        "test-clipboard": (_("Copy and paste between Windows and this computer"), None),
        "test-gpu": (
            _("A game or 3D application runs on the NVIDIA GPU"),
            _("Task Manager > Performance > GPU"),
        ),
        "test-restart": (_("Restart Windows from the Start menu; it comes back"), None),
        "test-cold-start": (
            _("Shut down Windows, then start the VM again from the Setup tab"),
            None,
        ),
    }
    return texts


def step_definitions(mode):
    """The checklist steps for the display ``mode``, in order, with translated texts"""
    texts = _step_texts(mode)
    return [
        StepDef(step_id, stage, kind, modes, texts[step_id][0], texts[step_id][1])
        for step_id, stage, kind, modes in _CATALOGUE
        if mode in modes
    ]


def stage_title(stage):
    """The translated title of a stage, or of STAGE_DONE"""
    titles = {
        STAGE_INSTALL: _("Install Windows"),
        STAGE_DRIVERS: _("Drivers and updates"),
        STAGE_DISPLAY: _("Display"),
        STAGE_SECURITY: _("Security"),
        STAGE_FINALIZE: _("Finalize"),
        STAGE_TESTING: _("Testing"),
        STAGE_DONE: _("Done"),
    }
    return titles[stage]


#########################
# Evaluation and views  #
#########################


@dataclasses.dataclass
class StepView:
    """A checklist step; ``done`` includes steps derived from the VM"""

    definition: StepDef
    entry: typing.Optional[StepEntry]
    enabled: bool
    done: bool


@dataclasses.dataclass
class StageView:
    stage: str
    title: str
    steps: typing.List[StepView]
    complete: bool


@dataclasses.dataclass
class ActionView:
    """``reason`` explains a hidden or disabled action (a tooltip), or is None"""

    action: str
    visible: bool
    enabled: bool
    reason: typing.Optional[str]
    label: str


@dataclasses.dataclass
class SetupView:
    name: str
    uuid: str
    state: str
    active: bool
    state_text: str
    mode: str
    stages: typing.List[StageView]
    current_stage: str
    actions: typing.Dict[str, ActionView]
    read_only_reason: typing.Optional[str]
    open_items: typing.List[str]
    result_text: str
    finalization: "FinalizationPlan"
    last_error: typing.Optional[LastError]
    banner: typing.Optional[str]
    display_hint: typing.Optional[str]
    access_fix_text: typing.List[str]
    console_after_start: bool


def domain_state(dom):
    """(STATE_*, active) of a virDomain"""
    states = {
        libvirt.VIR_DOMAIN_RUNNING: STATE_RUNNING,
        libvirt.VIR_DOMAIN_BLOCKED: STATE_RUNNING,
        libvirt.VIR_DOMAIN_PAUSED: STATE_PAUSED,
        libvirt.VIR_DOMAIN_PMSUSPENDED: STATE_SUSPENDED,
        libvirt.VIR_DOMAIN_SHUTDOWN: STATE_STOPPING,
        libvirt.VIR_DOMAIN_SHUTOFF: STATE_SHUTOFF,
        libvirt.VIR_DOMAIN_CRASHED: STATE_CRASHED,
    }
    return states.get(dom.state()[0], STATE_OTHER), bool(dom.isActive())


def _state_text(state):
    texts = {
        STATE_RUNNING: _("The VM is running."),
        STATE_PAUSED: _(
            "The VM is paused. A VM often pauses when the host runs out of disk space. Free "
            "space on the host, then resume the VM in its window, or force it off."
        ),
        STATE_SUSPENDED: _("The VM is suspended. Wake it in its window, or force it off."),
        STATE_STOPPING: _("The VM is shutting down."),
        STATE_SHUTOFF: _("The VM is shut off."),
        STATE_CRASHED: _("The VM stopped after a crash."),
    }
    return texts.get(state, _("The VM is in an unusual state."))


def _read_only_reason(guest, record_state):
    problem = _marker_problem(guest)
    if problem:
        return problem
    texts = {
        RECORD_NONE: _("blueVM has no setup record for this VM yet. Set Up This VM starts one."),
        RECORD_INVALID: _(
            "This VM's setup record is not valid. Reset Setup Record starts a new one; the VM "
            "itself does not change."
        ),
        RECORD_TOO_NEW: _(
            "This VM's setup record was written by a newer blueVM. This version will not "
            "change it."
        ),
        RECORD_MISMATCH: _(
            "This setup record belongs to another VM, usually because this VM was copied from "
            "it. Reset Setup Record starts a new one for this VM."
        ),
    }
    if record_state == RECORD_OK:
        return None
    return texts.get(record_state, texts[RECORD_INVALID])


def _entry_done(kind, entry):
    return entry is not None and entry.value in _KIND_VALUES[kind]


def _attached_media(guest, record):
    """The recorded install media whose drive still holds the recorded ISO"""
    attached = []
    for medium in record.media if record else ():
        for disk in guest.devices.disk:
            if (
                disk.is_cdrom()
                and disk.bus == medium.bus
                and disk.target == medium.target
                and _same_path(guest.conn, disk.get_source_path(), medium.source)
            ):
                attached.append(medium)
                break
    return attached


def is_finalized(guest, record):
    """
    True when the XML of ``guest`` needs no finalization: the plan has no
    changes and no recorded install medium is still attached. Derived from
    the XML, so a crash between the define and the record write still
    counts as finalized.
    """
    return plan_finalization(guest, record).is_empty and not _attached_media(guest, record)


# The checklist steps before "Windows finished installing": the only
# entries of a record that still allows Start Over (SAF-07)
_PRE_INSTALL_STEPS = _CATALOGUE_IDS[: _CATALOGUE_IDS.index(STEP_WINDOWS_INSTALLED)]


def start_over_allowed(guest, record):
    """
    The Start Over rule (SAF-07, O-W19): the record blueVM wrote when it
    created the VM shows that Windows is not installed, and the VM was
    never finalized. The record has no entry but the steps before
    windows-installed (_PRE_INSTALL_STEPS). An adopted record never
    allows it.
    """
    if record is None:
        return False
    # An adopted record (Set Up This VM, Reset Setup Record) starts without
    # answers, so it cannot show that Windows is not installed: the VM may
    # hold an installed Windows with its keys in the TPM state and NVRAM
    if record.adopted:
        return False
    # windows-installed, every later answer, finalize, restore-display and
    # ids this version does not know show that Windows was installed: the
    # steps of earlier stages stay enabled, so windows-installed can be
    # unticked after later steps were answered
    if any(step_id not in _PRE_INSTALL_STEPS for step_id in record.steps):
        return False
    return not is_finalized(guest, record)


def _stages(guest, record, mode, active, read_only):
    """(stage views, current stage, start-install done)"""
    entries = record.steps if record else {}
    started = (
        bool(active)
        or STEP_START_INSTALL in entries
        or any(step_id in _CATALOGUE_IDS and step_id != STEP_START_INSTALL for step_id in entries)
    )
    views = []
    current = STAGE_DONE
    definitions = step_definitions(mode)
    for stage in STAGES:
        steps = []
        for definition in definitions:
            if definition.stage != stage:
                continue
            entry = entries.get(definition.step_id)
            done = _entry_done(definition.kind, entry)
            if definition.step_id == STEP_FINALIZE:
                done = is_finalized(guest, record)
            elif definition.step_id == STEP_START_INSTALL:
                done = done or started
            steps.append(StepView(definition, entry, False, done))
        complete = all(view.done for view in steps)
        if not complete and current == STAGE_DONE:
            current = stage
        views.append(StageView(stage, stage_title(stage), steps, complete))
    reached = True
    for view in views:
        for step in view.steps:
            step.enabled = reached and not read_only
        if view.stage == current:
            reached = False
    return views, current, started


def _open_items(stages):
    items = []
    words = {
        REPORT_OFF: _("off"),
        REPORT_UNKNOWN: _("unknown"),
        RESULT_FAIL: _("not working"),
        RESULT_SKIP: _("not tested"),
    }
    for view in stages:
        for step in view.steps:
            entry = step.entry
            kind = step.definition.kind
            if entry is None or kind not in (KIND_REPORT, KIND_RESULT):
                continue
            if entry.value in (REPORT_ON, RESULT_PASS):
                continue
            items.append(
                _("%(item)s: %(state)s")
                % {"item": step.definition.label, "state": words[entry.value]}
            )
    return items


def _result_text(current, open_items):
    if current == STAGE_DONE and not open_items:
        text = _("Setup finished. Everything you checked was reported working.")
    elif current == STAGE_DONE:
        count = len(open_items)
        text = ngettext(
            "All steps are answered, but %(count)d item is not confirmed as working:",
            "All steps are answered, but %(count)d items are not confirmed as working:",
            count,
        ) % {"count": count}
        text += "".join("\n- " + item for item in open_items)
    else:
        text = _("Current stage: %(stage)s.") % {"stage": stage_title(current)}
    return (
        text + "\n\n" + _("blueVM did not check anything inside Windows; these are your answers.")
    )


def _gpu_driver_errors(readiness):
    return [
        item
        for item in readiness or ()
        if item.status == hostcheck.STATUS_ERROR and item.check_id.startswith(_PREFIX_GPU_DRIVER)
    ]


def _banner(guest, readiness, results):
    if readiness is None or not start_paths_unguarded(guest, results):
        return None
    errors = _gpu_driver_errors(readiness)
    if not errors:
        return None
    return _(
        "Do not start this VM with virt-manager's Run button, virsh or autostart: they skip "
        "blueVM's checks. The host driver %(driver)s still uses the GPU, and a start now can "
        "freeze the desktop. Use the Start button on this page."
    ) % {"driver": errors[0].driver or _("of the host")}


def _spice_address(graphics):
    if graphics.listen:
        return graphics.listen
    for listen in graphics.listens:
        if listen.address:
            return listen.address
    return "127.0.0.1"


def _display_hint(mode, active, live_guest):
    if mode != DISPLAY_LG or not active or live_guest is None:
        return None
    for graphics in live_guest.devices.graphics:
        if graphics.type != "spice" or not graphics.port or graphics.port <= 0:
            continue
        hint = _("Looking Glass client: SPICE at %(address)s, port %(port)s") % {
            "address": _spice_address(graphics),
            "port": graphics.port,
        }
        if not has_emulated_display(live_guest):
            # What virt-manager's console says then, in the language of the user
            waiting = _("Connecting to graphical console for guest")
            hint += "\n" + _(
                'The console window has no picture now and only says "%(text)s". Windows shows in '
                "the Looking Glass client."
            ) % {"text": waiting}
        return hint
    return None


def access_fix_lines(record):
    """One line per recorded folder fix, with both undo commands"""
    lines = []
    for fix in record.access_fixes if record else ():
        lines.append(
            _(
                "%(dir)s: blueVM let the user %(user)s search this folder. To undo: "
                "%(acl)s, and %(chmod)s if 'ls -ld' shows that other users can search it now."
            )
            % {
                "dir": fix.dir,
                "user": fix.user,
                "acl": "setfacl -x %s %s" % (shlex.quote("user:" + fix.user), shlex.quote(fix.dir)),
                "chmod": "chmod o-x %s" % shlex.quote(fix.dir),
            }
        )
    return lines


def _video_models(guest):
    return [video.model for video in guest.devices.video]


def _actions(guest, record, record_state, current, active, read_only, mode, start_done):
    actions = {}

    def add(action, visible, enabled, reason, label):
        actions[action] = ActionView(
            action, bool(visible), bool(visible and enabled), reason, label
        )

    shut_down_first = _("Shut down Windows first (Start > Power > Shut down).")
    add(
        ACTION_START,
        not read_only,
        not active,
        _("The VM is running.") if active else None,
        _("Start VM...") if start_done else _("Start Windows Installation..."),
    )
    marker_ok = _marker_problem(guest) is None
    add(ACTION_CONSOLE, active, True, None, _("Open Console"))
    add(ACTION_FORCE_OFF, active and marker_ok, True, None, _("Force Off..."))
    add(
        ACTION_FINALIZE,
        not read_only and current == STAGE_FINALIZE,
        not active,
        shut_down_first if active else None,
        _("Finalize..."),
    )
    add(
        ACTION_RESTORE_DISPLAY,
        not read_only and mode == DISPLAY_LG and _video_models(guest) == ["none"],
        not active,
        shut_down_first if active else None,
        _("Restore Setup Display..."),
    )
    add(
        ACTION_RESET_RECORD,
        marker_ok and record_state in (RECORD_NONE, RECORD_INVALID, RECORD_MISMATCH),
        True,
        None,
        _("Set Up This VM...") if record_state == RECORD_NONE else _("Reset Setup Record..."),
    )
    allowed = not read_only and start_over_allowed(guest, record)
    reason = None
    if not read_only and not allowed:
        reason = _(
            "Windows is installed in this VM. To delete it, use Delete in the virt-manager "
            "main window, which asks about each disk."
        )
    elif allowed and active:
        reason = _("Shut down the VM first.")
    add(ACTION_START_OVER, allowed, not active, reason, _("Start Over..."))
    return actions


def evaluate(
    guest,
    record,
    state,
    active,
    *,
    record_state=RECORD_OK,
    readiness=None,
    results=None,
    live_guest=None,
):
    """
    The Setup tab's view of a VM. ``guest`` is parsed from the inactive
    XML; ``record`` and ``record_state`` come from read_record_state();
    ``state`` and ``active`` from domain_state(). ``readiness`` (GateItem
    list) and ``results`` (Host Check results) drive the unguarded-start
    banner; ``live_guest`` (parsed live XML) the Looking Glass hint and
    whether the console has a picture.
    """
    if record is None and record_state == RECORD_OK:
        record_state = RECORD_NONE
    reason = _read_only_reason(guest, record_state)
    usable = record if record_state == RECORD_OK else None
    read_only = reason is not None
    mode = display_mode(guest)
    use_live = bool(active) and live_guest is not None
    stages, current, start_done = _stages(guest, usable, mode, active, read_only)
    open_items = _open_items(stages)
    return SetupView(
        name=guest.name,
        uuid=guest.uuid,
        state=state,
        active=bool(active),
        state_text=_state_text(state),
        mode=mode,
        stages=stages,
        current_stage=current,
        actions=_actions(guest, usable, record_state, current, active, read_only, mode, start_done),
        read_only_reason=reason,
        open_items=open_items,
        result_text=_result_text(current, open_items),
        finalization=plan_finalization(guest, usable),
        last_error=_current_error(usable, active),
        banner=_banner(guest, readiness, results),
        display_hint=_display_hint(mode, active, live_guest),
        access_fix_text=access_fix_lines(usable),
        console_after_start=has_emulated_display(live_guest if use_live else guest),
    )


###############################
# Readiness and the start gate #
###############################


@dataclasses.dataclass
class GateItem:
    """
    One start check. ``action`` is the Host Check result's action (Phase 4),
    ``driver`` the host driver that a start-gpu-driver item names.
    """

    check_id: str
    status: str
    title: str
    detail: str
    advice: typing.Optional[str] = None
    action: typing.Optional[str] = None
    driver: typing.Optional[str] = None


@dataclasses.dataclass
class AccessProblem:
    """The folders of ``path``, outermost first, that QEMU's user may not search"""

    path: str
    user: str
    dirs: typing.List[str]


class StartGate:
    """
    The start checks of one VM. ``needs_ack``: the user confirms what blueVM
    cannot see. ``access_problems``: the AccessProblems behind the items, for
    wizard.fix_access().
    """

    def __init__(self, items=(), needs_ack=False, access_problems=()):
        self.items = list(items)
        self.needs_ack = bool(needs_ack)
        self.access_problems = list(access_problems)

    def _with_status(self, status):
        return [item for item in self.items if item.status == status]

    @property
    def blocking(self):
        return self._with_status(hostcheck.STATUS_ERROR)

    @property
    def warnings(self):
        return self._with_status(hostcheck.STATUS_WARNING)

    @property
    def unknown(self):
        return self._with_status(hostcheck.STATUS_INFO)

    @property
    def can_start(self):
        return not self.blocking

    def signature(self):
        """
        The ids and states of the non-OK items, and needs_ack. The memory in
        use does not count: it changes all the time, and the hook of blueVM
        looks at it again.
        """
        changed = sorted(
            (item.check_id, item.status)
            for item in self.items
            if item.status != hostcheck.STATUS_OK and item.check_id != _ITEM_MEMORY
        )
        return (tuple(changed), self.needs_ack)


@dataclasses.dataclass
class HugepageStatus:
    page_kib: int
    available_pages: int
    source: str


def meminfo_value_kib(text, key):
    """The number of ``key`` in /proc/meminfo text (kB for sizes), or None"""
    for line in (text or "").splitlines():
        name, sep, rest = line.partition(":")
        if not sep or name.strip() != key:
            continue
        fields = rest.split()
        if fields and fields[0].isdigit():
            return int(fields[0])
        return None
    return None


def _device_dir(address):
    # str(): a PCIAddress is a tuple, so "%s" % address would unpack it
    return _PCI_DEVICES_DIR + str(address)


def boot_vga_state(hfs, address):
    """
    True when sysfs marks the PCI function as the firmware's boot display,
    False when its boot_vga file is missing (the kernel creates it only for
    VGA devices) or not "1", None without ``hfs`` or a sysfs directory.
    """
    if hfs is None:
        return None
    devdir = _device_dir(address)
    if not hfs.isdir(devdir):
        return None
    text = hfs.read_text(devdir + "/boot_vga")
    if text is None:
        return False
    return text.strip() == "1"


def _as_address(value):
    if isinstance(value, PCIAddress):
        return value
    try:
        return PCIAddress.from_string(str(value))
    except ValueError:
        return None


def relevant_results(results, vm_addresses):
    """
    The Host Check results that concern a VM with the PCI functions
    ``vm_addresses``: every result whose id has no ":"; a result whose id
    ends in a PCI address only for one of the VM's addresses; and every
    other ":" id, so that unknown ids are shown.
    """
    wanted = {address for address in map(_as_address, vm_addresses or ()) if address}
    kept = []
    for result in results or ():
        check_id = result.check_id
        if ":" not in check_id:
            kept.append(result)
            continue
        address = _as_address(check_id.split(":", 1)[1])
        if address is None or address in wanted:
            kept.append(result)
    return kept


def _hook_ok(results):
    return any(
        result.check_id == CHECK_HOOK and result.status == _HOOK_SAFE_STATUS
        for result in results or ()
    )


def _hook_missing(results):
    """True when Host Check says that the hook is not there, which only root can see"""
    # How hooks.check_hook() begins then
    missing = _("The hook of blueVM is not installed.")
    return any(
        result.check_id == CHECK_HOOK and (result.detail or "").startswith(missing)
        for result in results or ()
    )


def _read_int(hfs, path):
    text = hfs.read_text(path)
    if text is None or not text.strip().isdigit():
        return None
    return int(text.strip())


def _sysfs_hugepages(hfs):
    size = meminfo_value_kib(hfs.read_text("/proc/meminfo"), "Hugepagesize")
    if not size:
        return None
    base = "/sys/kernel/mm/hugepages/hugepages-%dkB/" % size
    free = _read_int(hfs, base + "free_hugepages")
    if free is None:
        return None
    reserved = _read_int(hfs, base + "resv_hugepages") or 0
    return HugepageStatus(size, max(0, free - reserved), "sysfs")


def _freepages(conn):
    try:
        cells = max(1, int(conn.getInfo()[4]))
        pages = conn.getFreePages([_HUGEPAGE_2M_KIB], 0, cells)
        available = sum(int(cell.get(_HUGEPAGE_2M_KIB, 0)) for cell in pages.values())
    except Exception as e:
        log.debug("Cannot read the free huge pages: %s", e)
        return None
    return HugepageStatus(_HUGEPAGE_2M_KIB, available, "freepages")


def _hugepage_status(conn, remote, hfs):
    if not remote and hfs is not None:
        try:
            return _sysfs_hugepages(hfs)
        except Exception as e:
            log.debug("Cannot read the huge pages from sysfs: %s", e)
            return None
    return _freepages(conn)


def hugepage_status(conn, hostfs=None):
    """
    The free huge pages of the host: from /proc/meminfo and sysfs on a
    local connection with a HostFS, else from libvirt's free page counts,
    assuming 2 MiB pages. None when blueVM cannot tell.
    """
    remote = conn.is_remote()
    hfs = None if remote else local_hostfs(conn, hostfs)
    return _hugepage_status(conn, remote, hfs)


def _format_kib(kib):
    if kib <= 0:
        return _("0 bytes")
    if kib % _GIB_KIB == 0:
        return "%d GiB" % (kib // _GIB_KIB)
    if kib >= _GIB_KIB:
        return "%.1f GiB" % (kib / _GIB_KIB)
    if kib % 1024 == 0:
        return "%d MiB" % (kib // 1024)
    return "%d KiB" % kib


def _tenths_text(kib, up=False):
    """
    ``kib`` in GiB with one digit, rounded down, or up with ``up``: what is
    needed never looks like less than what is there
    """
    tenths = -(-kib * 10 // _GIB_KIB) if up else kib * 10 // _GIB_KIB
    return "%d.%d GiB" % divmod(tenths, 10)


def gpu_handoff_text(results, address, driver, created=False, host_usb=False):
    """
    What to do when the host driver ``driver`` (None or "" for none) holds
    the GPU function ``address``: the Host Check's advice when a result
    for a function of that slot carries advice or an action (Phase 4's
    gpu-binding:<addr>), else the command of bluevm-host and the guide.
    For a VM that is ``created`` that is short: its start check says what
    is wrong, function by function. ``host_usb`` says that is_host_usb()
    holds in that slot: then nothing brings the card to vfio-pci, and all
    of it has to leave the VM.
    """
    slot = _as_address(address)
    if host_usb:
        text = _(
            "Take this card out of the VM: in the VM details, remove every PCI device whose "
            "address starts with %(slot)s."
        )
        return usb_card_reason() + " " + text % {"slot": str(slot).rpartition(".")[0]}
    intro = ""
    if driver:
        intro = _("The host driver %(driver)s uses the NVIDIA card.") % {"driver": driver} + " "
    for result in results or ():
        check_id = result.check_id
        if ":" not in check_id or check_id.startswith(hostcheck.CHECK_GPU_IOMMU_PREFIX):
            continue
        found = _as_address(check_id.split(":", 1)[1])
        if slot is None or found is None or found.slot_key != slot.slot_key:
            continue
        advice = result.advice or getattr(result, "action", None)
        if advice:
            return intro + _("The Host Check shows how to change that: %(advice)s") % {
                "advice": advice
            }
    if created:
        return _(
            "Run 'sudo bluevm-host setup-vfio' in a terminal, then restart the computer. The "
            "blueVM guide explains the step in 'Prepare the GPU for the VM'."
        )
    return intro + _(
        "Before the VM can start, the card must be bound to vfio-pci when the computer boots, "
        "so that the host desktop never uses it. To set this up, run 'sudo bluevm-host "
        "setup-vfio' in a terminal on the host, then restart the host. The blueVM guide explains "
        "the step in 'Prepare the GPU for the VM'. The VM can be created without it, but it "
        "cannot start."
    )


def _connection_item(conn):
    title = _("Connection")
    if conn.is_qemu_privileged():
        return GateItem(
            "start-connection",
            hostcheck.STATUS_OK,
            title,
            _("The connection uses the system libvirt daemon."),
        )
    if not conn.is_qemu():
        detail = _("blueVM creates QEMU/KVM VMs. Connect to qemu:///system.")
    else:
        detail = _(
            "PCI passthrough of the GPU needs the system libvirt daemon (qemu:///system). This "
            "connection is a user session."
        )
    return GateItem("start-connection", hostcheck.STATUS_ERROR, title, detail)


def _network_items(conn, guest):
    items = []
    seen = set()
    for iface in guest.devices.interface:
        name = iface.source
        if iface.type != "network" or not name or name in seen:
            continue
        seen.add(name)
        check_id = "start-network:%s" % name
        title = _("Virtual network '%s'") % name
        try:
            active = conn.networkLookupByName(name).isActive()
        except libvirt.libvirtError:
            items.append(
                GateItem(
                    check_id,
                    hostcheck.STATUS_ERROR,
                    title,
                    _(
                        "The VM uses the virtual network '%s', which does not exist. libvirt "
                        "refuses to start the VM."
                    )
                    % name,
                    _(
                        "Create the network in Connection Details > Virtual Networks, or choose "
                        "another network in the VM details."
                    ),
                )
            )
            continue
        if active:
            items.append(
                GateItem(check_id, hostcheck.STATUS_OK, title, _("The network is active."))
            )
        else:
            items.append(
                GateItem(
                    check_id,
                    hostcheck.STATUS_ERROR,
                    title,
                    _("The virtual network '%s' is not active. libvirt refuses to start the VM.")
                    % name,
                    _("Start the network in Connection Details > Virtual Networks."),
                )
            )
    return items


def _parse_hostdev_field(value):
    if value is None:
        return None
    text = str(value).strip().lower()
    try:
        return int(text, 16) if text.startswith("0x") else int(text, 10)
    except ValueError:
        return None


def hostdev_address(hostdev):
    """The PCIAddress of a PCI <hostdev>, or None when it is incomplete"""
    fields = [
        _parse_hostdev_field(value)
        for value in (hostdev.domain or "0", hostdev.bus, hostdev.slot, hostdev.function)
    ]
    if None in fields:
        return None
    return PCIAddress(*fields)


def _pci_hostdevs(guest):
    return [
        hostdev
        for hostdev in guest.devices.hostdev
        if hostdev.type == "pci" and hostdev.mode in (None, "subsystem")
    ]


def _is_managed(hostdev):
    # libvirt writes managed explicitly; anything but "no" counts as managed
    return hostdev.managed is not False


def _class_text(pci_class):
    if pci_class is None:
        return _("unknown PCI class")
    return _("PCI class 0x%06x") % pci_class


def _sysfs_vendor(hfs, address):
    """The PCI vendor id from sysfs, or None when it is missing or invalid"""
    text = hfs.read_text(_device_dir(address) + "/vendor")
    try:
        return int(text, 16) if text else None
    except ValueError:
        return None


def _card_title(conn, address):
    """
    The title of an entry about the card with the PCI function ``address``:
    the name on the box of an NVIDIA card and its slot, such as "NVIDIA
    GeForce RTX 3070 Ti (0000:01:00)", or else the function
    """
    for info in read_pci_devices(conn).values():
        is_card = info.is_display and info.vendor_id == VENDOR_NVIDIA
        if not is_card or info.address.slot_key != address.slot_key:
            continue
        name = info.product_name or "%04x:%04x" % (info.vendor_id, info.product_id or 0)
        # libvirt names the chip too: "GA104 [GeForce RTX 3070 Ti]"
        on_box = re.search(r"\[(.+)\]", name)
        slot = str(address).rpartition(".")[0]
        return "NVIDIA %s (%s)" % (on_box.group(1) if on_box else name, slot)
    return _("PCI device %s") % str(address)


def _slot_has_host_usb(address, class_of, driver_of):
    """is_host_usb() for any function in the slot of ``address``"""
    functions = [address._replace(function=number) for number in range(8)]
    return any(is_host_usb(class_of(each), driver_of(each)) for each in functions)


def _classify_function(address, managed, pci_class, driver, gpu_slots, results, created=False):
    """
    GateItem for one PCI hostdev function on a local host (SAF-02).
    ``gpu_slots`` holds the slots of the VM's NVIDIA display functions, each
    with its _slot_has_host_usb(): only there does blueVM advise binding to
    vfio-pci, or to take the whole card out of the VM. Any other function
    that a host driver uses, the host's own iGPU included, must stay with the
    host.
    """
    title = _("PCI device %s") % str(address)
    hostdev_id = "start-hostdev:" + str(address)
    names = {"address": str(address), "driver": driver, "class": _class_text(pci_class)}
    display = pci_class is not None and pci_class >> 16 == _BASE_CLASS_DISPLAY
    audio = pci_class is not None and pci_class >> 8 == _SUBCLASS_AUDIO
    in_gpu_slot = address.slot_key in gpu_slots
    host_usb = in_gpu_slot and gpu_slots[address.slot_key]
    error = hostcheck.STATUS_ERROR
    if driver is None:
        return GateItem(
            hostdev_id,
            error,
            title,
            _("The PCI device %(address)s does not exist on this host.") % names,
        )
    if driver == "vfio-pci":
        return GateItem(
            hostdev_id, hostcheck.STATUS_OK, title, _("The device is bound to vfio-pci.")
        )
    handoff = None
    if in_gpu_slot:
        handoff = gpu_handoff_text(results, address, driver, created, host_usb)
    if driver in ("", "pci-stub"):
        if managed:
            return GateItem(
                hostdev_id,
                hostcheck.STATUS_OK,
                title,
                _(
                    "No host driver uses the device. libvirt binds it to vfio-pci when the VM "
                    "starts."
                ),
            )
        text = _("libvirt does not bind %(address)s to vfio-pci for this VM.") % names
        if not in_gpu_slot:
            text += " " + _("Bind it to vfio-pci first.")
        return GateItem(hostdev_id, error, title, text, handoff)
    if in_gpu_slot and not managed:
        return GateItem(
            (_PREFIX_GPU_DRIVER + str(address)) if display else hostdev_id,
            error,
            title,
            _(
                "The host driver %(driver)s uses %(address)s, and libvirt does not take it for "
                "this VM."
            )
            % names,
            handoff,
            driver=driver,
        )
    if in_gpu_slot and display:
        return GateItem(
            _PREFIX_GPU_DRIVER + str(address),
            error,
            title,
            _(
                "The host driver %(driver)s uses the GPU function %(address)s. libvirt would "
                "unbind it when the VM starts, and doing that while the desktop runs can freeze "
                "the host."
            )
            % names,
            handoff,
            driver=driver,
        )
    if in_gpu_slot and audio:
        return GateItem(
            hostdev_id,
            hostcheck.STATUS_WARNING,
            title,
            _(
                "libvirt takes %(address)s (%(driver)s) from the host when the VM starts and gives "
                "it back when the VM stops. It is the HDMI audio of the GPU; the host does not "
                "need it."
            )
            % names,
            driver=driver,
        )
    text = (
        _(
            "The host driver %(driver)s uses %(address)s (%(class)s). It may hold this "
            "computer's display, disk, keyboard or network, so blueVM does not give it to the VM."
        )
        % names
    )
    if not host_usb:
        # Else the whole card has to go
        text += " " + _("Remove it in the VM details.")
    return GateItem(hostdev_id, error, title, text, handoff if host_usb else None, driver=driver)


def _pci_items(conn, guest, results, remote, hfs, created):
    hostdevs = _pci_hostdevs(guest)
    if not hostdevs:
        return []
    if remote:
        return [
            GateItem(
                "start-hostdev-remote",
                hostcheck.STATUS_INFO,
                _("PCI devices on the remote host"),
                _("blueVM cannot see the drivers, boot display and disks of the remote host."),
            )
        ]
    functions = []
    items = []
    for hostdev in hostdevs:
        address = hostdev_address(hostdev)
        if address is None:
            items.append(
                GateItem(
                    "start-hostdev:invalid",
                    hostcheck.STATUS_ERROR,
                    _("PCI device"),
                    _(
                        "A PCI device of the VM has an incomplete address. Remove it in the VM "
                        "details."
                    ),
                )
            )
            continue
        functions.append((address, _is_managed(hostdev)))
    if hfs is None:
        return items + [
            GateItem(
                "start-hostdev:" + str(address),
                hostcheck.STATUS_INFO,
                _("PCI device %s") % str(address),
                _("blueVM cannot read the host's PCI devices here."),
            )
            for address, _managed in functions
        ]
    class_of = sysfs_class_lookup(hfs)
    driver_of = sysfs_driver_lookup(hfs)
    classes = {address: class_of(address) for address, _managed in functions}
    # The slots of the VM's NVIDIA GPUs, from the VM's own functions: no
    # record field is needed, so this works for adopted records too. A USB
    # controller there counts also when the VM leaves it out.
    gpu_slots = {
        address.slot_key: _slot_has_host_usb(address, class_of, driver_of)
        for address, pci_class in classes.items()
        if pci_class is not None
        and pci_class >> 16 == _BASE_CLASS_DISPLAY
        and _sysfs_vendor(hfs, address) == VENDOR_NVIDIA
    }
    for address, managed in functions:
        if boot_vga_state(hfs, address) is True:
            text = _("The firmware uses %s as its boot display. It must stay with the host.")
            advice = None
            if gpu_slots.get(address.slot_key):
                # No setting of the firmware helps a card that no VM can have
                advice = gpu_handoff_text(results, address, None, host_usb=True)
            else:
                text += " " + _(
                    "Make the integrated GPU the primary display in the firmware setup."
                )
            items.append(
                GateItem(
                    "start-boot-vga:" + str(address),
                    hostcheck.STATUS_ERROR,
                    _("Boot display %s") % str(address),
                    text % str(address),
                    advice,
                )
            )
        item = _classify_function(
            address, managed, classes[address], driver_of(address), gpu_slots, results, created
        )
        if item.advice:
            # The hand-off is for the whole card, whatever the function
            item.title = _card_title(conn, address)
        items.append(item)
    return items


def _card_user_items(conn, guest):
    """
    An error for each VM that runs with a PCI device of ``guest`` now, once
    for all functions of a card: libvirt would refuse the start
    """
    addresses = [hostdev_address(hostdev) for hostdev in _pci_hostdevs(guest)]
    items = {}
    for dom in conn.listAllDomains(libvirt.VIR_CONNECT_LIST_DOMAINS_ACTIVE):
        try:
            other = parse_guest(conn, dom.XMLDesc(0))
        except libvirt.libvirtError as e:
            log.debug("Skipping a VM that is gone: %s", e)
            continue
        if other.uuid == guest.uuid:
            continue
        taken = [hostdev_address(hostdev) for hostdev in _pci_hostdevs(other)]
        for address in addresses:
            if address is None or address not in taken:
                continue
            item = GateItem(
                "start-card-user:" + str(address),
                hostcheck.STATUS_ERROR,
                _card_title(conn, address),
                _("The VM %(name)s uses this card and runs now. Shut it down first.")
                % {"name": other.name},
            )
            items.setdefault((other.uuid, address.slot_key), item)
    return list(items.values())


def _disk_items(guest, remote):
    items = []
    for disk in guest.devices.disk:
        if disk.device not in (DeviceDisk.DEVICE_DISK, DeviceDisk.DEVICE_LUN):
            continue
        if disk.read_only:
            continue
        path = disk.get_source_path()
        if disk.type == DeviceDisk.TYPE_FILE and not (path and is_host_device(path, remote)):
            continue
        items.append(
            GateItem(
                "start-disk:%s" % disk.target,
                hostcheck.STATUS_ERROR,
                _("Disk %s") % disk.target,
                _(
                    "The VM's disk %(target)s is the host device %(path)s. blueVM does not start "
                    "a VM that writes to a disk or partition of this computer, because that can "
                    "destroy Fedora, a native Windows installation or the shared EFI system "
                    "partition. Remove the disk in the VM details."
                )
                % {"target": disk.target, "path": path or disk.type},
            )
        )
    count = 0
    for hostdev in guest.devices.hostdev:
        storage = hostdev.mode == "capabilities" and hostdev.type == "storage"
        if hostdev.type not in ("scsi", "scsi_host") and not storage:
            continue
        count += 1
        items.append(
            GateItem(
                "start-disk:%s-%d" % (hostdev.type, count),
                hostcheck.STATUS_ERROR,
                _("Host device %(kind)s %(count)d") % {"kind": hostdev.type, "count": count},
                _(
                    "The VM has a %(kind)s host device. blueVM does not start a VM that writes to "
                    "a disk or partition of this computer, because that can destroy Fedora, a "
                    "native Windows installation or the shared EFI system partition. Remove the "
                    "device in the VM details."
                )
                % {"kind": hostdev.type},
            )
        )
    return items


def _usb_items(guest):
    items = []
    for hostdev in guest.devices.hostdev:
        if hostdev.type != "usb":
            continue
        ident = "%s:%s" % (hostdev.vendor or "?", hostdev.product or "?")
        items.append(
            GateItem(
                "start-usb:%s" % ident,
                hostcheck.STATUS_WARNING,
                _("USB device %s") % ident,
                _(
                    "blueVM does not check USB devices yet. Make sure the host keeps its own "
                    "keyboard and mouse."
                ),
            )
        )
    return items


def _hugepage_item(conn, guest, results, remote, hfs):
    title = _("Huge pages")
    if not guest.memoryBacking.hugepages:
        return GateItem(
            "start-hugepages", hostcheck.STATUS_OK, title, _("The VM does not use huge pages.")
        )
    status = _hugepage_status(conn, remote, hfs)
    if status is None:
        return GateItem(
            "start-hugepages",
            hostcheck.STATUS_INFO,
            title,
            _("blueVM cannot read the free huge pages of the host."),
        )
    need = int(guest.memory or 0)
    free = status.available_pages * status.page_kib
    names = {
        "free": _format_kib(free),
        "need": _format_kib(need),
        # bluevm-host reserves whole GiB
        "gib": -(-need // _GIB_KIB),
    }
    assumption = ""
    if status.source == "freepages":
        assumption = " " + _("blueVM counts 2 MiB pages here.")
    if free >= need:
        return GateItem(
            "start-hugepages",
            hostcheck.STATUS_OK,
            title,
            _("The host has %(free)s free in huge pages; the VM needs %(need)s.") % names
            + assumption,
        )
    if _hook_ok(results):
        return GateItem(
            "start-hugepages",
            hostcheck.STATUS_INFO,
            title,
            _(
                "The host has %(free)s free in huge pages; the VM needs %(need)s. The blueVM "
                "hook reserves them when the VM starts."
            )
            % names
            + assumption,
        )
    if remote:
        return GateItem(
            "start-hugepages",
            hostcheck.STATUS_WARNING,
            title,
            _(
                "The host has %(free)s free in huge pages; the VM needs %(need)s. The start fails "
                "unless the pages are reserved first, for example with 'sudo bluevm-host hugepages "
                "alloc --gib %(gib)d' on the host; the guide explains the step."
            )
            % names
            + assumption,
        )
    if _hook_missing(results):
        return GateItem(
            "start-hugepages",
            hostcheck.STATUS_ERROR,
            title,
            _(
                "The host has %(free)s free in huge pages; the VM needs %(need)s. The blueVM hook "
                "reserves them when the VM starts, but it is not installed."
            )
            % names
            + assumption,
            _("Run 'sudo bluevm-host install-hooks' once in a terminal."),
        )
    # Only root can see the hook
    return GateItem(
        "start-hugepages",
        hostcheck.STATUS_WARNING,
        title,
        _(
            "The host has %(free)s free in huge pages; the VM needs %(need)s. The blueVM hook "
            "reserves them when the VM starts. If it is not installed yet, run 'sudo bluevm-host "
            "install-hooks' once."
        )
        % names
        + assumption,
    )


def _memory_items(guest, hfs):
    """
    A GateItem when the hook would refuse the VM for the memory of this
    computer. The numbers and the rule are those of the hook; without one of
    them blueVM cannot tell and says nothing.
    """
    if hfs is None or not guest.memoryBacking.hugepages:
        return []
    pages = _hugepage_status(guest.conn, False, hfs)
    try:
        meminfo = qemuhook.read_meminfo(hfs)
        domain = qemuhook.parse_domain(guest.get_xml())
    except (OSError, qemuhook.HookError) as e:
        log.debug("Cannot tell what the hook says about the memory: %s", e)
        return []
    if pages is None or domain.page_kib not in (None, pages.page_kib):
        return []
    pool = qemuhook.Pool(pages.available_pages, pages.available_pages, 0, 0, 0)
    overhead = domain.overhead_kib
    needed = qemuhook.pages_needed(domain.memory_kib, pages.page_kib)
    numbers = qemuhook.capacity(meminfo, pool, needed, pages.page_kib, overhead)
    if numbers["refusal"] is None:
        return []
    if numbers["refusal"] == "low-memory":
        need = numbers["shortfall"] * pages.page_kib + overhead + qemuhook.MIN_AVAILABLE_AFTER_KIB
        text = _("The start needs %(need)s of free memory, and only %(free)s is free now.")
        names = {
            "need": _tenths_text(need, up=True),
            "free": _tenths_text(meminfo["MemAvailable"]),
        }
        advice = _(
            "Close applications, for example the web browser, or restart the computer. Otherwise "
            "the start fails."
        )
        return [GateItem(_ITEM_MEMORY, hostcheck.STATUS_WARNING, _("Memory"), text % names, advice)]
    text = _(
        "The VM needs %(need)s of memory, and QEMU about %(overhead)s more. This computer has "
        "%(total)s and must keep %(floor)s for itself, so the VM cannot start."
    )
    names = {
        "need": _tenths_text(needed * pages.page_kib, up=True),
        "overhead": _tenths_text(overhead, up=True),
        "total": _tenths_text(meminfo["MemTotal"]),
        "floor": _format_kib(qemuhook.HOST_MIN_KIB),
    }
    advice = None
    most = (meminfo["MemTotal"] - qemuhook.HOST_MIN_KIB - overhead) // _GIB_KIB
    if most > 0:
        # virt-manager keeps the maximum from going below the current allocation
        advice = _(
            "In the VM details under Memory, lower Current allocation and then Maximum "
            "allocation to %(mib)d MiB (%(gib)d GiB) or less."
        ) % {"mib": most * 1024, "gib": most}
    return [GateItem(_ITEM_MEMORY, hostcheck.STATUS_ERROR, _("Memory"), text % names, advice)]


def _readiness(conn, guest, results, remote, hfs, created):
    items = [_connection_item(conn)]
    items += _network_items(conn, guest)
    items += _pci_items(conn, guest, results, remote, hfs, created)
    items += _disk_items(guest, remote)
    items += _usb_items(guest)
    items.append(_hugepage_item(conn, guest, results, remote, hfs))
    return items


def readiness_items(conn, guest, results, hostfs=None):
    """
    The start checks that need no domain: the connection, the VM's
    networks, its PCI functions (driver, class, boot display), disks that
    are host devices, USB devices and huge pages. On a remote connection
    no host file is read; else host files come from
    local_hostfs(conn, hostfs). Reads only.
    """
    remote = conn.is_remote()
    hfs = None if remote else local_hostfs(conn, hostfs)
    return _readiness(conn, guest, results, remote, hfs, False)


def start_paths_unguarded(guest, results):
    """
    True when another start path (virt-manager's Run button, virsh,
    autostart) would start the VM without blueVM's checks while a host
    driver may hold the GPU: a PCI hostdev is managed and Host Check has
    no "hook" result with STATUS_OK.
    """
    managed = any(_is_managed(hostdev) for hostdev in _pci_hostdevs(guest))
    return managed and not _hook_ok(results)


def _vm_state_item(dom):
    title = _("VM state")
    if dom.isActive():
        return GateItem(
            "start-vm-state", hostcheck.STATUS_ERROR, title, _("The VM is already running.")
        )
    return GateItem("start-vm-state", hostcheck.STATUS_OK, title, _("The VM is shut off."))


def _is_there(hfs, path):
    """
    Whether ``path`` exists. None when blueVM cannot tell: without ``hfs``,
    or when a folder on the way to it keeps the user out.
    """
    if hfs is None:
        return None
    try:
        hfs.resolve(path)
    except PermissionError:
        return None
    except (OSError, ValueError):
        return False
    return True


def _media_items(conn, guest, record, remote, hfs):
    items = []
    for medium in _attached_media(guest, record):
        check_id = "start-media:%s" % medium.target
        title = _("DVD drive %s") % medium.target
        names = {"path": medium.source, "target": medium.target}
        there = _is_there(hfs, medium.source)
        try:
            conn.storageVolLookupByPath(medium.source)
            found = True
        except libvirt.libvirtError:
            found = False
        if found:
            items.append(
                GateItem(check_id, hostcheck.STATUS_OK, title, _("The ISO is a storage volume."))
            )
        elif remote:
            items.append(
                GateItem(
                    check_id,
                    hostcheck.STATUS_ERROR,
                    title,
                    _(
                        "On a remote connection the ISO must be a volume of an active storage "
                        "pool, and %(path)s is not one."
                    )
                    % names,
                )
            )
        elif there:
            items.append(GateItem(check_id, hostcheck.STATUS_OK, title, _("The ISO exists.")))
        elif there is False:
            if medium.role == ROLE_WINDOWS:
                detail = _(
                    "The Windows ISO %(path)s is gone. Put it back, or remove the DVD drive "
                    "%(target)s in the VM details."
                )
            else:
                detail = _(
                    "The virtio-win ISO %(path)s is gone. Put it back, or remove the DVD drive "
                    "%(target)s in the VM details."
                )
            items.append(GateItem(check_id, hostcheck.STATUS_ERROR, title, detail % names))
        elif hfs is not None:
            items.append(
                GateItem(
                    check_id,
                    hostcheck.STATUS_INFO,
                    title,
                    _(
                        "blueVM may not look into the folder of %(path)s, so it cannot tell "
                        "whether the file is there."
                    )
                    % names,
                )
            )
        else:
            items.append(
                GateItem(
                    check_id,
                    hostcheck.STATUS_INFO,
                    title,
                    _("blueVM cannot read the host's files here."),
                )
            )
    return items


def find_access_problems(conn, paths, *, checker=None):
    """
    The paths that QEMU's user cannot reach, because it may not search a
    folder above them. ``checker(conn, path)`` defaults to
    DeviceDisk.check_path_search, which reads the real file system with
    os.stat() and getfacl. A remote connection is never checked.
    """
    if conn.is_remote():
        return []
    if checker is None:
        checker = DeviceDisk.check_path_search
    problems = []
    for path in paths:
        if not path:
            continue
        found = checker(conn, path)
        if found.fixlist:
            problems.append(AccessProblem(path, found.user, list(found.fixlist)))
    return problems


def _access_items(conn, guest, hfs, checker):
    """(GateItems, AccessProblems) for the disks and ISOs that QEMU cannot open"""
    items = []
    found = []
    for disk in guest.devices.disk:
        path = disk.get_source_path()
        if hfs is None or not path:
            continue
        there = _is_there(hfs, path)
        if there is False:
            # A folder that is gone too would look like a closed one
            continue
        for problem in find_access_problems(conn, [path], checker=checker):
            # So does a folder that the user cannot look at, also when QEMU
            # can search it. One that is closed for certain has to be among them.
            if there is None and not any(_is_there(hfs, folder) for folder in problem.dirs):
                continue
            found.append(problem)
            title = _("DVD drive %s") if disk.is_cdrom() else _("Disk %s")
            items.append(
                GateItem(
                    "start-access:%s" % disk.target,
                    hostcheck.STATUS_ERROR,
                    title % disk.target,
                    _(
                        "QEMU runs as user %(user)s and cannot open %(path)s, because it may not "
                        "search these folders: %(dirs)s."
                    )
                    % {"user": problem.user, "path": path, "dirs": ", ".join(problem.dirs)},
                    _("Click Fix Permissions to let QEMU search these folders."),
                )
            )
    return items, found


def _host_check_items(results, addresses):
    items = []
    for result in relevant_results(results, addresses):
        status = result.status if result.status in _STATUSES else hostcheck.STATUS_WARNING
        items.append(
            GateItem(
                result.check_id,
                status,
                result.title,
                result.detail,
                result.advice,
                getattr(result, "action", None),
            )
        )
    return items


def evaluate_start_gate(conn, dom, guest, record, results, hostfs=None, checker=None):
    """
    The start gate of a VM: readiness_items(), other VMs that run with its
    card, the memory that the hook wants on this computer, the VM state, the
    recorded install ISOs that are still attached, the folders of the VM's
    files, and the relevant Host Check results (an unknown status counts as
    WARNING). ``checker`` goes to find_access_problems(). Reads only.
    """
    remote = conn.is_remote()
    hfs = None if remote else local_hostfs(conn, hostfs)
    items = _readiness(conn, guest, results, remote, hfs, True)
    items += _card_user_items(conn, guest)
    items += _memory_items(guest, hfs)
    items.append(_vm_state_item(dom))
    items += _media_items(conn, guest, record, remote, hfs)
    access_items, access_problems = _access_items(conn, guest, hfs, checker)
    items += access_items
    addresses = [hostdev_address(hostdev) for hostdev in _pci_hostdevs(guest)]
    items += _host_check_items(results, [address for address in addresses if address])
    needs_ack = remote and bool(_pci_hostdevs(guest))
    return StartGate(items, needs_ack, access_problems)


#####################
# Lifecycle actions #
#####################


@dataclasses.dataclass
class StartResult:
    record: typing.Optional[ProvisioningRecord]
    notices: typing.List[str]
    reset_nvram: bool


@dataclasses.dataclass
class DiscardResult:
    """
    What discard_vm() did. ``access_fix_text``: access_fix_lines() of the
    record, because the folders stay open after the record is gone
    """

    undefined: bool
    undefine_level: typing.Optional[str]
    may_remain: typing.List[str]
    volume_deleted: bool
    notices: typing.List[str]
    access_fix_text: typing.List[str] = dataclasses.field(default_factory=list)


def _ack_text():
    return _(
        "The start needs your confirmation that the remote host keeps its display, disks and "
        "input."
    )


def _item_lines(items):
    return "\n".join("%s: %s" % (item.title, item.detail) for item in items)


def hook_reason(text):
    """
    Why the hook of blueVM refused a start, from the error ``text`` of
    libvirt, which has the whole command of the hook before the reason and
    may have more lines after it. None when the hook did not refuse.
    """
    reason = (text or "").partition(_HOOK_PREFIX)[2].split("\n")[0].strip()
    return reason[:1].upper() + reason[1:] or None


def _host_has_warnings(gate, results):
    """True when the Host Check behind ``gate`` found more than OK and information"""
    checks = {result.check_id for result in results}
    return any(item.check_id in checks for item in gate.warnings)


def _start_domain(dom, record):
    """Start ``dom``; returns (reset_nvram, notices)"""
    # Documented edge (T-14): "first start" is read from the record alone.
    # The record still has no steps when the record write after the first
    # start failed, and also when the VM was first started outside blueVM
    # (virt-manager's Run button, virsh or autostart, SAF-03). The next
    # start here then resets the firmware variables again, which drops the
    # Windows boot entry among others; Windows Setup or Windows is then
    # expected to boot through the fallback path [U].
    if record.adopted or record.steps:
        dom.create()
        return False, []
    flag = getattr(libvirt, "VIR_DOMAIN_START_RESET_NVRAM", 0)
    if flag:
        try:
            dom.createWithFlags(flag)
            return True, []
        except libvirt.libvirtError as e:
            if e.get_error_code() not in (libvirt.VIR_ERR_INVALID_ARG, libvirt.VIR_ERR_NO_SUPPORT):
                raise
            log.debug("Start with a fresh variable store refused: %s", e)
    dom.create()
    return False, [
        _(
            "This libvirt cannot reset the firmware variables. If an older VM of the same name "
            "left them, this VM uses them."
        )
    ]


def start_vm(
    conn, dom, record, shown_gate, *, acknowledged=False, hostfs=None, checker=None, now=None
):
    """
    Start the VM after a fresh start gate. ``shown_gate`` is the gate the
    user confirmed: a gate that now blocks raises ActionError, a changed
    one GateChanged, and on a remote host the start needs
    ``acknowledged``. The first start of a VM blueVM created asks libvirt
    for a fresh firmware variable store. A failed start is written to the
    record; a start whose record write fails still succeeds, with a notice.
    """
    if shown_gate.needs_ack and not acknowledged:
        raise ActionError(_ack_text())
    checked = require_bluevm_domain(conn, dom, record.uuid)
    if dom.isActive():
        raise ActionError(_("The VM is already running."))
    remote = conn.is_remote()
    results = hostcheck.run_host_checks(conn, hostfs=None if remote else hostfs)
    gate = evaluate_start_gate(
        conn, dom, checked.guest, record, results, hostfs=hostfs, checker=checker
    )
    if gate.blocking:
        hint = _("The Setup tab lists what keeps the VM from starting, and how to fix it.")
        raise ActionError(_("The VM cannot start yet."), _item_lines(gate.blocking) + "\n\n" + hint)
    # needs_ack is part of the signature: an equal gate needs the
    # acknowledgement exactly when the shown one did, checked above
    if gate.signature() != shown_gate.signature():
        raise GateChanged(gate)

    try:
        reset_nvram, notices = _start_domain(dom, record)
    except libvirt.libvirtError as e:
        details = str(e)
        reason = hook_reason(details)
        text = reason or details
        try:
            update_record(
                conn, dom, lambda current: current.with_error(ACTION_START, text, now), now
            )
        except Exception as write_error:
            details += "\n\n" + _("blueVM could not save the error in its record: %(error)s") % {
                "error": write_error
            }
        # The hook says itself what to do
        if reason is None and _host_has_warnings(gate, results):
            details += "\n\n" + _("The Host Check page shows what the host still needs.")
        raise ActionError(_("The VM did not start."), details) from e

    def started(current):
        if current.step(STEP_START_INSTALL) is None:
            current = current.with_step(STEP_START_INSTALL, VALUE_DONE, now)
        return current.without_error()

    try:
        written = update_record(conn, dom, started, now)
    except Exception as e:
        written = None
        notices.append(
            _("The VM runs, but blueVM could not update its checklist: %(error)s") % {"error": e}
        )
    return StartResult(written, notices, reset_nvram)


def force_off(conn, dom, record):
    """Stop the VM at once (virDomainDestroy), in any active state"""
    require_bluevm_domain(conn, dom, record.uuid if record else None)
    if not dom.isActive():
        raise ActionError(_("The VM is not running."))
    try:
        dom.destroy()
    except libvirt.libvirtError as e:
        raise ActionError(_("blueVM could not force off the VM."), str(e)) from e


def _shut_down_first():
    return _(
        "Shut down Windows first. Changes made while the VM runs apply only at the next full "
        "stop and start."
    )


def _rollback(conn, guest, before_raw, reason):
    """Define libvirt's own text again after a failed post-check; always raises"""
    try:
        conn.defineXML(before_raw)
    except Exception as e:
        # Without -c, virsh of a user usually connects to qemu:///session
        command = "virsh -c %s edit %s" % (shlex.quote(conn.getURI()), _virsh_name(guest))
        raise ActionError(
            _("The change did not work as planned, and blueVM could not undo it."),
            reason
            + "\n\n"
            + _("libvirt refused the old definition: %(error)s") % {"error": e}
            + "\n\n"
            + _("Check the devices with '%(command)s'.") % {"command": command},
        ) from e
    raise ActionError(_("The change did not work as planned. blueVM undid it."), reason)


def _recheck(conn, dom, record, before_raw):
    """Refuse when the XML changed since it was read, or the VM runs now"""
    again = require_bluevm_domain(conn, dom, record.uuid, secure=True)
    if again.raw_xml != before_raw:
        raise ActionError(_("The VM changed while blueVM prepared the change. Try again."))
    if dom.isActive():
        raise ActionError(_shut_down_first())


def _define(conn, new_xml):
    try:
        conn.defineXML(new_xml)
    except libvirt.libvirtError as e:
        raise ActionError(
            _("libvirt did not accept the change. Nothing was changed."), str(e)
        ) from e


def _post_check_failure(error):
    """The failed condition when the post-check itself raised ``error``"""
    return _("blueVM could not check the stored VM: %(error)s") % {"error": error}


def _verify_common(conn, dom, record, expected):
    """The post-check conditions of every device change, or None when they hold"""
    try:
        after = require_bluevm_domain(conn, dom, record.uuid)
    except NotBlueVMError as e:
        return None, str(e)
    if device_keys(after.guest) != expected:
        return after, _("The devices that libvirt stored differ from the planned ones.")
    return after, None


def _verify_record(conn, dom, record):
    try:
        stored = read_record(conn, dom)
    except RecordError as e:
        return str(e)
    if stored is None or stored.uuid != record.uuid:
        return _("The setup record is missing after the change.")
    return None


def _verify_finalized(conn, dom, record, expected):
    """
    The post-check of apply_finalization(): the marker and UUID, the
    device identities, an empty plan and the record. Returns the failed
    condition as text, or None.
    """
    after, problem = _verify_common(conn, dom, record, expected)
    if problem:
        return problem
    if not plan_finalization(after.guest, record).is_empty:
        return _("The stored VM still has installation devices.")
    return _verify_record(conn, dom, record)


def apply_finalization(conn, dom, record, *, now=None):
    """
    Remove the install DVD drives and, in Looking Glass mode, switch off
    the setup display, with one define of the parsed SECURE inactive XML
    while the VM is shut off. Checks the stored result and defines
    libvirt's previous text again when it differs. Never calls
    set_defaults().
    """
    checked = require_bluevm_domain(conn, dom, record.uuid, secure=True)
    if dom.isActive():
        raise ActionError(_shut_down_first())
    plan = plan_finalization(checked.guest, record)
    if plan.is_empty:
        return FinalizationResult(False, list(plan.notices))
    before_raw = checked.raw_xml
    apply_plan(checked.guest, plan)
    new_xml = checked.guest.get_xml()
    expected = device_keys(checked.guest)
    _recheck(conn, dom, record, before_raw)
    _define(conn, new_xml)
    # A check that fails itself (a libvirt error while reading back) is a
    # failed condition too: the define is undone, and no second exception
    # escapes (T-05)
    try:
        problem = _verify_finalized(conn, dom, record, expected)
    except Exception as e:
        problem = _post_check_failure(e)
    if problem:
        _rollback(conn, checked.guest, before_raw, problem)
    notices = list(plan.notices)
    try:
        update_record(
            conn,
            dom,
            lambda current: current.with_step(STEP_FINALIZE, VALUE_DONE, now).without_error(),
            now,
        )
    except Exception as e:
        notices.append(
            _("The devices were changed, but blueVM could not update its checklist: %(error)s")
            % {"error": e}
        )
    return FinalizationResult(True, notices)


def _verify_restored(conn, dom, record, expected, model):
    after, problem = _verify_common(conn, dom, record, expected)
    if problem:
        return problem
    if _video_models(after.guest) != [model]:
        return _("The stored VM does not have the restored display.")
    return _verify_record(conn, dom, record)


def _restore_target(conn, dom, record):
    """
    The SECURE read and the checks of restore_setup_display(): a shut off
    Looking Glass VM whose only video device is switched off
    """
    checked = require_bluevm_domain(conn, dom, record.uuid, secure=True)
    if dom.isActive():
        raise ActionError(_shut_down_first())
    if display_mode(checked.guest) != DISPLAY_LG:
        raise ActionError(_("Only a Looking Glass VM switches off its emulated display."))
    if _video_models(checked.guest) != ["none"]:
        raise ActionError(_("The VM has no switched-off display to restore."))
    return checked


def _name_setup_display(conn, dom, model, now):
    """Store ``model`` as the setup display of a record that names none"""
    try:
        update_record(
            conn,
            dom,
            lambda current: dataclasses.replace(current, setup_video=current.setup_video or model),
            now,
        )
    except Exception as e:
        raise ActionError(
            _("blueVM could not update the setup record. Nothing was changed."), str(e)
        ) from e


def restore_setup_display(conn, dom, record, *, now=None):
    """
    Give a finalized Looking Glass VM its emulated setup display again
    (record.setup_video, or vga), with the same checks and rollback as
    apply_finalization(). The record names that display as its setup
    display, so that finalization plans to switch it off again (SAF-17).
    A record that names none, such as an adopted record of a final XML,
    gets the display stored first; when that write fails, nothing is
    changed, because a restored display that the record does not name
    would never be planned off again. The finalize stage is current again
    once the stages before it are answered; an adopted record starts
    without answers.
    """
    checked = _restore_target(conn, dom, record)
    model = record.setup_video or SETUP_VIDEO_VGA
    if record.setup_video is None:
        _name_setup_display(conn, dom, model, now)
        # The record is part of the domain XML: read it again, so that the
        # check before the define compares with the stored text
        checked = _restore_target(conn, dom, record)
    guest = checked.guest
    videos = guest.devices.video
    before_raw = checked.raw_xml
    guest.remove_device(videos[0])
    video = DeviceVideo(guest.conn)
    video.model = model
    guest.add_device(video)
    new_xml = guest.get_xml()
    expected = device_keys(guest)
    _recheck(conn, dom, record, before_raw)
    _define(conn, new_xml)
    try:
        problem = _verify_restored(conn, dom, record, expected, model)
    except Exception as e:
        problem = _post_check_failure(e)
    if problem:
        _rollback(conn, guest, before_raw, problem)

    def restored(current):
        changed = (
            current.with_step(STEP_RESTORE_DISPLAY, VALUE_DONE, now)
            .without_step(STEP_FINALIZE)
            .without_error()
        )
        # The stored record may name no setup display although the one
        # passed in did, when another window or client replaced it since:
        # name the restored one, so that finalize plans to switch it off
        # again (SAF-17)
        return dataclasses.replace(changed, setup_video=current.setup_video or model)

    notices = []
    try:
        update_record(conn, dom, restored, now)
    except Exception as e:
        notices.append(
            _("The display was restored, but blueVM could not update its checklist: %(error)s")
            % {"error": e}
        )
    return RestoreResult(model, notices)


def _flag(name):
    return getattr(libvirt, name, 0)


def _undefine(dom, has_nvram):
    """Undefine with the most cleanup that libvirt supports; the level or None"""
    nvram = _flag("VIR_DOMAIN_UNDEFINE_NVRAM") if has_nvram else 0
    reduced = (
        _flag("VIR_DOMAIN_UNDEFINE_MANAGED_SAVE")
        | _flag("VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA")
        | nvram
    )
    full = (
        reduced
        | _flag("VIR_DOMAIN_UNDEFINE_CHECKPOINTS_METADATA")
        | _flag("VIR_DOMAIN_UNDEFINE_TPM")
    )
    for level, flags in ((UNDEFINE_FULL, full), (UNDEFINE_REDUCED, reduced)):
        try:
            dom.undefineFlags(flags)
            return level
        except libvirt.libvirtError as e:
            log.debug("Undefine level %s failed: %s", level, e)
    try:
        dom.undefine()
        return UNDEFINE_PLAIN
    except libvirt.libvirtError as e:
        log.debug("Plain undefine failed: %s", e)
    return None


def _domain_gone(lookup, key):
    """True when ``lookup(key)`` fails with VIR_ERR_NO_DOMAIN"""
    try:
        lookup(key)
    except libvirt.libvirtError as e:
        return e.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN
    return False


def _delete_created_volume(conn, created, name, disk_paths):
    """Delete the volume blueVM created when every condition holds; (deleted, notice)"""
    names = {"path": created.path, "name": name}
    if not any(_same_path(conn, created.path, path) for path in disk_paths):
        return False, _("blueVM kept the volume %(path)s: the VM's disk was another file.") % names
    name_taken = _("blueVM kept the volume %(path)s: a VM named '%(name)s' exists.") % names
    if not _domain_gone(conn.lookupByName, name):
        return False, name_taken
    try:
        found = disk_users(conn, created.path, fresh=True)
    except Exception as e:
        # The VM is gone already, so every failure must still tell the user
        # that the volume was kept
        log.debug("Cannot search the users of %s", created.path, exc_info=True)
        return False, _(
            "blueVM kept the volume %(path)s: it could not check whether another VM uses it. If "
            "none does, you can delete the volume in Connection Details > Storage. The error was: "
            "%(error)s"
        ) % {"path": created.path, "error": e}
    # Another program can have defined a VM of that name during the search,
    # and the next check takes the name for the deleted VM
    if not _domain_gone(conn.lookupByName, name):
        return False, name_taken
    # The list of VMs can still have the deleted one for a moment
    users = [user for user in found.names if user != name]
    if users:
        return False, _("blueVM kept the volume %(path)s: the VMs %(users)s use it.") % {
            "path": created.path,
            "users": ", ".join("'%s'" % user for user in users),
        }
    if found.is_backing_file:
        return (
            False,
            _("blueVM kept the volume %(path)s: it is the backing file of another disk image.")
            % names,
        )
    try:
        vol = conn.storagePoolLookupByName(created.pool).storageVolLookupByName(created.name)
        key = vol.key()
        path = vol.path()
    except libvirt.libvirtError as e:
        log.debug("Volume lookup failed: %s", e)
        return False, _("blueVM kept the volume %(path)s: it was not found in its pool.") % names
    # Also the path, because the checks above were made for it
    if key != created.key or path != created.path:
        return (
            False,
            _("blueVM kept the volume %(path)s: it is not the volume blueVM created.") % names,
        )
    try:
        vol.delete(0)
    except libvirt.libvirtError as e:
        return False, _("blueVM could not delete the volume %(path)s: %(error)s") % {
            "path": created.path,
            "error": e,
        }
    return True, _("blueVM deleted the volume %(path)s.") % names


def _stored_record_allows_discard(conn, dom, guest, record):
    """
    True when the record stored in ``dom`` now allows discard_vm(). The
    record the caller passes may be older than the stored one: another
    window or client may have ticked "Windows finished installing" since
    the confirmation was shown. With ``record``, the stored record must
    be a valid record of this VM that allows Start Over. Without one (the
    wizard's Create rollback), the VM must have no record, as before
    Create wrote it, or a valid one of this VM that allows Start Over, as
    the new record of a VM that Create just defined does.
    """
    try:
        stored = read_record(conn, dom)
    except RecordError:
        return False
    if stored is None:
        return record is None
    return stored.uuid == guest.uuid and start_over_allowed(guest, stored)


def _kept_disk_text(path):
    # The last words are the option of the wizard
    return _(
        "The disk %(path)s was kept. To use it again, click New Windows VM and choose 'Use an "
        "existing disk image file'."
    ) % {"path": path}


def discard_vm(conn, dom, record, *, delete_volume=False):
    """
    Delete a blueVM VM that is shut off (Start Over), with its firmware
    variables and TPM state where libvirt can. With a record, only when
    start_over_allowed() holds for it and for the record stored in the
    VM: before Windows is installed and before finalization, and never
    with an adopted record. The notices then name the VM and every disk
    image that stays. Without a record (the wizard's Create rollback),
    only when the VM has no stored record or one that allows Start Over
    (_stored_record_allows_discard()). With ``delete_volume``, the volume
    blueVM created is deleted only when the VM used it, the VM is gone,
    disk_users() finds no other VM and no image built on it, and its key
    and path match. Every doubt, also a libvirt error, keeps it. Disk
    images the user chose are never deleted.
    """
    checked = require_bluevm_domain(conn, dom, record.uuid if record else None)
    if dom.isActive():
        raise ActionError(_("Shut down the VM first: blueVM deletes only a VM that is shut off."))
    guest = checked.guest
    if record is not None and not start_over_allowed(guest, record):
        raise ActionError(
            _(
                "Windows is installed in this VM, or its setup was finalized. To delete it, use "
                "Delete in the virt-manager main window, which asks about each disk."
            )
        )
    if not _stored_record_allows_discard(conn, dom, guest, record):
        raise ActionError(
            _(
                "The setup record stored in this VM does not allow Start Over: Windows may be "
                "installed in it. Nothing was deleted. To delete the VM, use Delete in the "
                "virt-manager main window, which asks about each disk."
            )
        )
    name = guest.name
    uuid = guest.uuid
    nvram = guest.os.nvram
    disk_paths = [disk.get_source_path() for disk in guest.devices.disk if disk.get_source_path()]
    has_tpm = any(tpm.type == "emulator" for tpm in guest.devices.tpm)
    access_fix_text = access_fix_lines(record)

    level = _undefine(dom, bool(nvram))
    if level is None:
        return DiscardResult(False, None, [], False, [_("The VM '%s' is still defined.") % name])
    may_remain = []
    if level != UNDEFINE_FULL and has_tpm:
        may_remain.append(_("the emulated TPM state of the VM with the UUID %s") % uuid)
    if level == UNDEFINE_PLAIN and nvram:
        may_remain.append(nvram)
    if not _domain_gone(conn.lookupByUUIDString, uuid):
        return DiscardResult(
            True,
            level,
            may_remain,
            False,
            [
                _(
                    "The VM '%s' was started while blueVM deleted it. It runs until it stops; "
                    "its disk was kept."
                )
                % name
            ],
            access_fix_text,
        )
    if record is None:
        # The rollback of the wizard says itself what is left
        return DiscardResult(True, level, may_remain, False, [])
    notices = [_("The VM '%s' was deleted.") % name]
    deleted = False
    named = None
    if delete_volume and record.created_volume is not None:
        named = record.created_volume.path
        deleted, notice = _delete_created_volume(conn, record.created_volume, name, disk_paths)
        notices.append(notice)
    for disk in guest.devices.disk:
        path = disk.get_source_path()
        is_image = disk.device == DeviceDisk.DEVICE_DISK and disk.type == DeviceDisk.TYPE_FILE
        if is_image and path and not _same_path(conn, named, path):
            notices.append(_kept_disk_text(path))
    return DiscardResult(True, level, may_remain, deleted, notices, access_fix_text)


def reset_record(conn, dom, now=None):
    """
    Replace a missing, invalid or mismatched record with an adopted one.
    Refuses a valid record of this VM and a record that is too new.
    """
    checked = require_bluevm_domain(conn, dom)
    try:
        current = read_record(conn, dom)
    except RecordTooNew as e:
        raise ActionError(str(e)) from e
    except RecordError:
        current = None
    if current is not None and current.uuid == checked.guest.uuid:
        raise ActionError(_("This VM already has a valid setup record."))
    return write_record(conn, dom, adopt_record(checked.guest, now), now)


################
# Finalization #
################


class DeviceChange:
    """One planned change: ``device`` belongs to the guest the plan was made from"""

    def __init__(self, kind, device, text):
        self.kind = kind
        self.device = device
        self.text = text

    def __repr__(self):
        return "<DeviceChange %s %s>" % (self.kind, self.text)


class FinalizationPlan:
    """The changes of finalization, and what blueVM leaves alone (``notices``)"""

    def __init__(self, changes=None, notices=None):
        self.changes = list(changes or [])
        self.notices = list(notices or [])

    @property
    def is_empty(self):
        return not self.changes


@dataclasses.dataclass
class FinalizationResult:
    changed: bool
    notices: typing.List[str]


@dataclasses.dataclass
class RestoreResult:
    model: str
    notices: typing.List[str]


def _direct_notice():
    return _(
        "In monitor mode the emulated display stays. The console window is the only keyboard "
        "and mouse path until blueVM can pass USB devices through. Windows shows two displays; "
        "set the NVIDIA monitor as the main display in Settings > System > Display."
    )


def _cdrom_text(medium, source):
    names = {
        "target": medium.target,
        "name": os.path.basename(source) if source else _("empty"),
    }
    if medium.role == ROLE_WINDOWS:
        return _("Remove the Windows installation DVD drive (%(target)s, %(name)s).") % names
    return _("Remove the virtio-win driver DVD drive (%(target)s, %(name)s).") % names


def plan_finalization(guest, record):
    """
    The change from the install XML to the final one, without changing
    ``guest``: remove each recorded install DVD drive that still holds its
    ISO or is empty, and in Looking Glass mode switch the recorded setup
    display to model none. Nothing else changes.
    """
    changes = []
    notices = []
    planned = []
    for medium in record.media if record else ():
        for disk in guest.devices.disk:
            if not disk.is_cdrom() or disk.bus != medium.bus or disk.target != medium.target:
                continue
            if any(disk is other for other in planned):
                continue
            source = disk.get_source_path()
            if not source or _same_path(guest.conn, source, medium.source):
                planned.append(disk)
                changes.append(DeviceChange(CHANGE_REMOVE_CDROM, disk, _cdrom_text(medium, source)))
            else:
                notices.append(
                    _(
                        "The DVD drive %(target)s now holds %(path)s, not the ISO blueVM attached. "
                        "blueVM leaves it in place."
                    )
                    % {"target": medium.target, "path": source}
                )
    if display_mode(guest) == DISPLAY_LG:
        setup = record.setup_video if record else None
        videos = guest.devices.video
        models = _video_models(guest)
        if setup and models == [setup]:
            changes.append(
                DeviceChange(
                    CHANGE_VIDEO_NONE,
                    videos[0],
                    _(
                        "Switch off the emulated VGA display used during installation. The picture "
                        "then comes only from the NVIDIA GPU through Looking Glass."
                    ),
                )
            )
        elif setup and models != ["none"]:
            if len(models) == 1:
                notices.append(
                    _(
                        "The emulated display is %(model)s, not the %(setup)s display blueVM "
                        "added. blueVM leaves it in place."
                    )
                    % {"model": models[0], "setup": setup}
                )
            else:
                notices.append(
                    ngettext(
                        "The VM has %(count)d emulated display. blueVM switches off only a single "
                        "setup display, so it leaves it in place.",
                        "The VM has %(count)d emulated displays. blueVM switches off only a single "
                        "setup display, so it leaves them in place.",
                        len(models),
                    )
                    % {"count": len(models)}
                )
    else:
        notices.append(_direct_notice())
    return FinalizationPlan(changes, notices)


def apply_plan(guest, plan):
    """
    Apply ``plan`` to the guest it was made from: remove the DVD drives,
    and replace the setup display with a fresh video device of model none
    (no stale address; libvirt would add a default video without one).
    SPICE graphics are never removed.
    """
    for change in plan.changes:
        if change.kind == CHANGE_REMOVE_CDROM:
            guest.remove_device(change.device)
        elif change.kind == CHANGE_VIDEO_NONE:
            guest.remove_device(change.device)
            video = DeviceVideo(guest.conn)
            video.model = "none"
            guest.add_device(video)
        else:
            raise ValueError("Unknown change %r" % (change.kind,))


def describe_finalization(plan):
    """The plan's change texts followed by its notices"""
    return [change.text for change in plan.changes] + list(plan.notices)


def final_options(options):
    """
    A copy of the install ProfileOptions for the final build: no ISOs, and
    the emulated display only in monitor (direct) mode.
    """
    final = copy.copy(options)
    final.install_iso = None
    final.virtio_win_iso = None
    final.setup_display = not options.looking_glass
    return final


def _shmem_size(shmem):
    unit = (shmem.size_unit or "M").lower()
    if shmem.size is None or unit not in _SIZE_UNITS:
        return (shmem.size, shmem.size_unit)
    return shmem.size * _SIZE_UNITS[unit]


def _device_key(dev):
    kind = dev.DEVICE_TYPE
    if kind == "disk":
        source = dev.get_source_path()
        return (kind, dev.device, dev.bus, dev.target, os.path.normpath(source) if source else None)
    if kind == "hostdev":
        address = hostdev_address(dev) if dev.type == "pci" else None
        return (kind, dev.type, str(address) if address else None, _is_managed(dev))
    if kind == "interface":
        return (kind, dev.type, dev.source, dev.model, dev.macaddr)
    if kind in ("video", "sound", "memballoon"):
        return (kind, dev.model)
    if kind in ("graphics", "console", "serial"):
        return (kind, dev.type)
    if kind == "audio":
        return (kind, dev.type, dev.id)
    if kind == "input":
        return (kind, dev.type, dev.bus)
    if kind == "shmem":
        return (kind, dev.name, dev.type, _shmem_size(dev))
    if kind == "tpm":
        return (kind, dev.model, dev.type, dev.version)
    if kind == "channel":
        return (kind, dev.type, dev.target_name)
    if kind == "redirdev":
        return (kind, dev.bus, dev.type)
    return (kind, getattr(dev, "model", None) or getattr(dev, "type", None))


def device_keys(guest):
    """
    A multiset of the device identities of ``guest``. Controllers,
    addresses, aliases and boot orders are left out: libvirt adds or
    changes them at define.
    """
    keys = collections.Counter()
    for dev in guest.devices.get_all():
        if dev.DEVICE_TYPE == "controller":
            continue
        keys[_device_key(dev)] += 1
    return keys


#####################
# Listing (resume)  #
#####################


@dataclasses.dataclass
class SetupVM:
    name: str
    uuid: str
    marker_version: typing.Optional[int]
    record_state: str
    stage: str
    read_only_reason: typing.Optional[str]


def _record_state_from_xml(guest, xml):
    try:
        record = record_from_domain_xml(xml)
    except RecordTooNew:
        return None, RECORD_TOO_NEW
    except RecordError:
        return None, RECORD_INVALID
    if record is None:
        return None, RECORD_NONE
    if record.uuid != guest.uuid:
        return None, RECORD_MISMATCH
    return record, RECORD_OK


def list_setup_vms(conn):
    """
    Every persistent VM with a blueVM marker, sorted by name, with the
    state of its record and its current stage. Reads only.
    """
    found = []
    for dom in conn.listAllDomains(libvirt.VIR_CONNECT_LIST_DOMAINS_PERSISTENT):
        try:
            xml = dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)
            state, active = domain_state(dom)
        except libvirt.libvirtError as e:
            log.debug("Skipping a domain that disappeared: %s", e)
            continue
        guest = parse_guest(conn, xml)
        if not is_bluevm_guest(guest):
            continue
        record, record_state = _record_state_from_xml(guest, xml)
        view = evaluate(guest, record, state, active, record_state=record_state)
        found.append(
            SetupVM(
                guest.name,
                guest.uuid,
                marker_version(guest),
                record_state,
                view.current_stage,
                view.read_only_reason,
            )
        )
    return sorted(found, key=lambda vm: vm.name)


#################
# Confirmations #
#################


@dataclasses.dataclass
class Confirmation:
    """
    The texts of a confirmation dialog. With ``checkbox_required``, OK
    without the tick does nothing (and the action refuses anyway).
    """

    text: str
    details: typing.List[str]
    checkbox: typing.Optional[str] = None
    checkbox_required: bool = False


def _with_advice(text, item):
    """``text`` about a GateItem, and its advice on a line of its own"""
    advice = hostcheck.advice_text(item)
    return "%s\n%s" % (text, advice) if advice else text


def _virsh_name(guest):
    """
    The VM in a virsh command that the user types by hand: its name, which
    is shorter than the UUID, unless virsh or the shell could take that for
    something else, such as the UUID of another VM
    """
    name = guest.name
    is_uuid = re.fullmatch(r"[0-9A-Fa-f]{32}", name.replace("-", ""))
    return name if _VIRSH_NAME_RE.fullmatch(name) and not is_uuid else guest.uuid


def start_confirmation(guest, host_keeps_text, gate):
    """
    The Start confirmation: what libvirt does with the GPU and the memory,
    how to recover, and then the gate's warnings and unchecked items with
    their advice. The recovery comes first: a long list must not push it
    out of sight. ``host_keeps_text`` is the memory the host keeps, as
    text, or None.
    """
    names = {"name": guest.name, "vm": _virsh_name(guest), "uri": _LOCAL_RECOVERY_URI}
    addresses = [hostdev_address(hostdev) for hostdev in _pci_hostdevs(guest)]
    details = []
    if addresses:
        details.append(
            _(
                "libvirt gives the GPU functions %(addresses)s to the VM while it runs. The GPU "
                "stays reserved for VMs (vfio-pci) afterwards; the host display is not affected."
            )
            % {"addresses": ", ".join(str(address) for address in addresses if address)}
        )
    if guest.memoryBacking.hugepages:
        text = _("%(gib)d GiB of memory is locked in huge pages while the VM runs.") % {
            "gib": int(guest.memory or 0) // _GIB_KIB
        }
        if host_keeps_text:
            text += " " + _("The host keeps about %(host)s.") % {"host": host_keeps_text}
        details.append(text)
    remote = guest.conn.is_remote()
    if remote:
        details.append(
            _(
                "If the remote host stops responding, use that host's own console and run "
                "'sudo virsh -c %(uri)s destroy %(vm)s' there. Write it down before the first "
                "start."
            )
            % names
        )
    else:
        details.append(
            _(
                "If the host desktop stops responding: switch to a text console (Ctrl+Alt+F3), "
                "log in, and run 'sudo virsh -c %(uri)s destroy %(vm)s'. Write it down before the "
                "first start."
            )
            % names
        )
    details.append(_("If the start fails, the VM stays shut off and you can try again."))
    for item in gate.warnings:
        details.append(_with_advice("%s: %s" % (item.title, item.detail), item))
    for item in gate.unknown:
        text = _("Not checked: %(title)s. %(detail)s") % {
            "title": item.title,
            "detail": item.detail,
        }
        details.append(_with_advice(text, item))
    checkbox = None
    if gate.needs_ack:
        checkbox = _(
            "I checked on the remote host that it keeps its own display, disks and input, and "
            "that no host driver uses these devices"
        )
    return Confirmation(
        _("Start '%(name)s' and give it the NVIDIA GPU?") % names,
        details,
        checkbox,
        checkbox is not None,
    )


def finalize_confirmation(guest, plan):
    details = describe_finalization(plan)
    details.append(
        _(
            "The VM must stay shut off. Its UUID, firmware variables (NVRAM) and TPM state are "
            "not changed."
        )
    )
    details.append(
        _(
            "If Windows uses BitLocker, it may ask for the recovery key after this change "
            "(unverified); keep the key at hand."
        )
    )
    if display_mode(guest) == DISPLAY_LG:
        details.append(_("Restore Setup Display undoes the display change."))
    return Confirmation(_("Change the devices of '%(name)s'?") % {"name": guest.name}, details)


def restore_display_confirmation(guest, model=None):
    """``model`` is record.setup_video; None means the standard vga"""
    details = [
        _(
            "Use it when the NVIDIA picture does not work, for example to reach the firmware "
            "setup. Finalize again afterwards."
        )
    ]
    if not model:
        details.append(
            _("blueVM uses a standard VGA display, because the setup record does not name one.")
        )
    return Confirmation(
        _("Give '%(name)s' the emulated %(model)s display again?")
        % {"name": guest.name, "model": model or SETUP_VIDEO_VGA},
        details,
    )


def force_off_confirmation(guest):
    return Confirmation(
        _("Force off '%(name)s'?") % {"name": guest.name},
        [
            _(
                "Force off ends the VM at once, like pulling the power cable. Unsaved work in "
                "Windows is lost. Use it before Windows Setup copies files, when Windows does "
                "not respond, or when the VM is paused."
            )
        ],
    )


def console_confirmation(guest):
    """The question before the console window opens without an emulated display"""
    return Confirmation(
        _("Open the console of '%(name)s'?") % {"name": guest.name},
        [
            _(
                "The console has no picture now, and it takes keyboard and mouse away from "
                "Looking Glass if that is open."
            )
        ],
    )


def reset_record_confirmation(guest, record_state):
    names = {"name": guest.name}
    if record_state == RECORD_NONE:
        text = _("Start a setup record for '%(name)s'?") % names
    else:
        text = _(
            "Start a new setup record for '%(name)s'? blueVM forgets the checklist answers."
        ) % (names)
    return Confirmation(text, [_("The VM itself does not change.")])


def start_over_confirmation(guest, record):
    """
    The Start Over confirmation. It never says that no Windows data is
    lost, also where start_over_allowed() holds: the record has the user's
    answers, and "Windows finished installing" may never have been ticked,
    or have been unticked again after everything later (RV-4).
    """
    if start_over_allowed(guest, record):
        effect = _(
            "This deletes its definition, its firmware variables (NVRAM) and its TPM state. "
            "The setup steps do not show that Windows is installed. If it is, what Windows "
            "keeps there is lost too, for example the TPM keys of BitLocker and Windows Hello."
        )
    else:
        effect = _(
            "This deletes its definition, its firmware variables (NVRAM) and its TPM state. "
            "If Windows is installed in this VM, what Windows keeps there is lost too, for "
            "example the TPM keys of BitLocker and Windows Hello."
        )
    details = [effect, _("blueVM never deletes disk images you chose yourself.")]
    checkbox = None
    if record is not None and record.created_volume is not None:
        checkbox = _("Also delete the disk volume blueVM created: %(path)s") % {
            "path": record.created_volume.path
        }
    return Confirmation(_("Delete the VM '%(name)s'?") % {"name": guest.name}, details, checkbox)
