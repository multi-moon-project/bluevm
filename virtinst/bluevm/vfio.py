# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
The commands "setup-vfio" and "remove-vfio" of bluevm-host, which bind the
passthrough GPU to vfio-pci from boot or stop that, and the setup check
"gpu-binding".

vfio-pci gets the GPU only when the initramfs image loads it, with the
GPU's ids, before the graphics driver. So setup-vfio writes a modprobe and
a dracut configuration file and has dracut build the images of the
installed kernels again. One way to boot without early binding stays when
there is one: the rescue image, which is never written, or the image of
one kernel. InitramfsStep keeps a backup of every image it replaces and can
put it back after a failure, a signal or a crash at any point.

An image that lsinitrd cannot read is a third answer besides "holds the
configuration" and "does not hold it": nothing is concluded from it.

docs/rancangan/FASE4-BLUEVM-HOST.md, sections 4.2 (check 5), 5 and 6.2,
has the design.
"""

import datetime
import functools
import hashlib
import math
import os
import re
import shlex
import stat

from ..logger import log
from . import detect
from . import hostcli
from . import hostinspect
from . import hostrun
from . import qemuhook
from . import txn
from . import txncmd
from .hostcheck import STATUS_ERROR, STATUS_INFO, STATUS_OK, STATUS_WARNING, CheckResult
from .hostrun import printable
from .hostwrite import TEMP_PREFIX, TEMP_SUFFIX, FileState, HostWriteError
from .txn import Change, FileStep, Plan, RecordInvalid, Refusal, StepFailed

SETUP = "setup-vfio"
REMOVE = "remove-vfio"
OPERATIONS = (SETUP, REMOVE)

MODPROBE_CONF = "/etc/modprobe.d/bluevm-vfio.conf"
DRACUT_CONF = "/etc/dracut.conf.d/bluevm-vfio.conf"
CONFIG_PATHS = (MODPROBE_CONF, DRACUT_CONF)
# The first words of every file that is ours
MARKER = "# Managed by bluevm-host"
_HEADER = MARKER + '. Run "bluevm-host remove-vfio" to undo.\n# bluevm-format: 1\n'
_CONFIG_MODE = 0o644

# Where dracut writes what force_drivers names, and the line for vfio-pci
FORCE_DRIVERS_CONF = "/etc/cmdline.d/20-force_drivers.conf"
FORCE_DRIVERS_LINE = "rd.driver.pre=vfio_pci"

VFIO_DRIVER = "vfio-pci"
_VFIO_MODULE = "vfio_pci"
# The DRM driver that a boot without early binding needs for the display
_HOST_DRM_MODULES = frozenset(["nouveau"])

# The record's "fallback" when the rescue entry is the way to boot without
# early binding
RESCUE = "rescue"
_RESCUE_PREFIX = "vmlinuz-0-rescue-"
_KERNEL_PREFIX = "/boot/vmlinuz-"
# The change id of the image of a kernel
_CHANGE_ID = "initramfs:"

# How long an undo waits for a dracut or kernel-install of someone else
BUILDER_WAIT_SECONDS = 300
# A temp image younger than this may belong to a build that a scan missed
LEFTOVER_AGE_SECONDS = 60

_MIB = 1 << 20
_GIB = 1 << 30
# dracut unpacks the new image in /var/tmp: 379 MiB for one of 174 MB
_TMP_FACTOR = 2.3

_MODULE_FILE_RE = re.compile(r"([^/\s]+)\.ko(?:\.[a-z0-9]+)?$")
_DRACUT_ERROR_RE = re.compile(r"dracut\[E\]|dracut-install: ERROR")
# dracut also writes this line when all is well and root has no journal
_DRACUT_HARMLESS = "No '/dev/log' or 'logger' included for syslog logging"
_DRACUT_DIR_RE = re.compile(r"dracut\.d[0-9A-Za-z]{6}")


####################
# Initramfs images #
####################


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _lsinitrd(env, *args):
    """The result of lsinitrd, or None when it did not run or did not finish"""
    try:
        return env.runner.run([hostrun.resolve_tool(env, "lsinitrd"), *args], check=False)
    except (hostrun.ToolMissing, hostrun.CommandError, OSError) as e:
        log.info("lsinitrd %s: %s", " ".join(args), e)
        return None


def image_file(env, image, path):
    """
    The text of ``path`` in the initramfs image ``image``: "" when the
    image does not have that file, None when lsinitrd cannot read the image
    """
    result = _lsinitrd(env, "-f", path, image)
    if result is None or result.returncode != 0:
        return None
    return result.stdout


def image_modules(env, image):
    """The names of the kernel modules in ``image``, with "_" for "-", or None when unreadable"""
    result = _lsinitrd(env, image)
    if result is None or result.returncode != 0:
        return None
    found = (_MODULE_FILE_RE.search(line) for line in result.stdout.splitlines())
    return {_module_name(match.group(1)) for match in found if match}


def _module_name(name):
    return name.replace("-", "_")


class ImageFacts:
    """
    What lsinitrd reads in an initramfs image: the text of its copies of
    MODPROBE_CONF and FORCE_DRIVERS_CONF, "" for a file it does not have,
    and the names of its modules. All are None for an unreadable image.
    """

    __slots__ = ("config", "force_drivers", "modules")

    def __init__(self, config, force_drivers, modules):
        self.config = config
        self.force_drivers = force_drivers
        self.modules = modules

    def __repr__(self):
        return "<ImageFacts config=%r force_drivers=%r>" % (self.config, self.force_drivers)

    @property
    def readable(self):
        return None not in (self.config, self.force_drivers, self.modules)

    @property
    def forces_vfio(self):
        """True when the image loads vfio-pci before any other driver"""
        return FORCE_DRIVERS_LINE in (self.force_drivers or "").splitlines()


def image_facts(env, image):
    """The ImageFacts of ``image``; without root every image is unreadable"""
    config = image_file(env, image, MODPROBE_CONF)
    drivers = None if config is None else image_file(env, image, FORCE_DRIVERS_CONF)
    modules = None if drivers is None else image_modules(env, image)
    if modules is None:
        return ImageFacts(None, None, None)
    return ImageFacts(config, drivers, modules)


def image_problems(facts, image, config_sha256):
    """
    Why ``image`` does not do what the configuration says, as translated
    sentences: it must hold the MODPROBE_CONF with this hash and load
    vfio-pci first. With ``config_sha256`` None it must not hold any.
    """
    names = {"image": image, "path": MODPROBE_CONF}
    if not facts.readable:
        return [_("lsinitrd cannot read %(image)s.") % names]
    if config_sha256 is None:
        return [_("%(image)s still holds %(path)s.") % names] if facts.config else []
    problems = []
    if not facts.config:
        problems.append(_("%(image)s does not hold %(path)s.") % names)
    elif _sha256(facts.config) != config_sha256:
        problems.append(_("%(image)s holds another version of %(path)s.") % names)
    if not facts.forces_vfio:
        problems.append(_("%(image)s does not load vfio-pci before the other drivers.") % names)
    if _VFIO_MODULE not in facts.modules:
        problems.append(_("%(image)s does not hold the module vfio-pci.") % names)
    return problems


def _image_of(kver):
    return "/boot/initramfs-%s.img" % kver


def leftover_stale(mtime, now):
    """
    True for a temp image that no running dracut writes any more. ``mtime``
    is in seconds since the epoch, ``now`` the aware datetime of env.clock().
    """
    return mtime < now.timestamp() - LEFTOVER_AGE_SECONDS


class Leftover:
    """The temp image that an interrupted dracut run left next to an image"""

    __slots__ = ("path", "size", "mtime")

    def __init__(self, path, size, mtime):
        self.path = path
        self.size = size
        self.mtime = mtime

    def __repr__(self):
        return "<Leftover %s>" % self.path


def find_leftover(env, image):
    """The Leftover of ``image``, or None; anything but a regular file of root is not dracut's"""
    path = image + ".tmp"
    try:
        st = env.hostfs.lstat(path)
    except (OSError, ValueError):
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != env.trusted_uid:
        return None
    return Leftover(path, st.st_size, st.st_mtime)


def _remove_leftover_command(path):
    return "pgrep -x dracut || sudo rm -f " + shlex.quote(path)


def _half_copied(hostfs, image):
    """The temp files of a backup that HostWriter was copying back to ``image`` at a crash"""
    start = TEMP_PREFIX + os.path.basename(image) + "."
    names = [name for name in hostfs.listdir("/boot") if name.startswith(start)]
    return ["/boot/" + name for name in names if name.endswith(TEMP_SUFFIX)]


def _builders(env):
    """The running programs that write images, as (pid, comm) pairs"""
    busy = hostinspect.package_managers(env).busy
    return [(pid, comm) for pid, comm, _exe in busy if comm != "grubby"]


def _size_text(size):
    """A size in bytes for people"""
    if size >= _GIB:
        return "%.1f GiB" % (size / _GIB)
    return "%.1f MiB" % (size / _MIB)


def _dracut_output(text):
    """The lines that dracut wrote, without the one that means nothing"""
    lines = (line.strip() for line in text.splitlines())
    return [line for line in lines if line and _DRACUT_HARMLESS not in line]


def _one_line(lines, limit=600):
    """Lines of a tool as one; of a long one the end, where the cause is"""
    line = "; ".join(lines)
    return line if len(line) <= limit else "..." + line[-limit:]


##############################
# Other settings of vfio-pci #
##############################

# modprobe reads the .conf files of these directories in the order of their
# names. Of two files with one name only the first counts.
MODPROBE_DIRS = (
    "/etc/modprobe.d",
    "/run/modprobe.d",
    "/usr/local/lib/modprobe.d",
    "/usr/lib/modprobe.d",
)


class OtherSetting:
    """
    A setting that blueVM did not make and that tells vfio-pci which
    devices to take. The module uses only the last ids= that it gets, so
    one such setting can replace blueVM's. It can also have been without
    effect for years, because nothing loaded vfio-pci, until early binding
    loads it: a setting for the disk controller then stops the start of the
    computer.

    place: where it is, translated. text: the line or the argument.
    ids: the devices it names, as "10de:2482". replaces: True when modprobe
    passes it after the ids in MODPROBE_CONF.
    """

    __slots__ = ("place", "text", "ids", "replaces")

    def __init__(self, place, text, ids, replaces):
        self.place = place
        self.text = text
        self.ids = ids
        self.replaces = replaces

    def __repr__(self):
        return "<OtherSetting %s: %s>" % (self.place, self.text)


def _config_lines(text):
    """
    (line number, line) of a modprobe configuration file, read as kmod
    does: a backslash joins two lines, and before any other character it is
    dropped
    """
    line, first, number = "", 1, 1
    chars = iter(text)
    for char in chars:
        if char == "\n":
            yield first, line
            number += 1
            line, first = "", number
            continue
        if char == "\\":
            char = next(chars, "")
            if char == "\n":
                number += 1
                continue
        line += char
    if line:
        yield first, line


def _device_ids(value):
    """The "10de:2482" of each entry in an ids= value; an entry can also name subsystem and class"""
    found = []
    for item in value.split(","):
        try:
            vendor, device = [int(part, 16) for part in item.split(":")[:2]]
        except ValueError:
            continue
        found.append("%04x:%04x" % (vendor, device))
    return found


def _ids_arguments(args, prefix=""):
    """(argument, ids) of the arguments that set the ids of vfio-pci"""
    for arg in args:
        name, _sep, value = arg.partition("=")
        if _module_name(name) == prefix + "ids":
            yield arg, _device_ids(value)


def vfio_lines(text):
    """
    (line number, line, ids) of the lines in a modprobe configuration file
    that decide what vfio-pci does with devices. ids is None for a command
    that runs instead of the module.
    """
    for number, line in _config_lines(text):
        words = [word for word in re.split(r"[\t ]+", line, maxsplit=3) if word]
        if line.startswith("#") or len(words) < 3 or _module_name(words[1]) != _VFIO_MODULE:
            continue
        if words[0] == "install":
            yield number, line, None
        elif words[0] == "options":
            # The rest of the line, with the quotes that the kernel knows
            rest = line.split(words[1], 1)[1]
            for _arg, ids in _ids_arguments(hostinspect.parse_cmdline(rest)):
                yield number, line, ids


def _modprobe_files(hostfs):
    """The configuration files that modprobe uses, in its order, without MODPROBE_CONF"""
    found = {}
    for directory in MODPROBE_DIRS:
        for name in hostfs.listdir(directory):
            if name.endswith(".conf") and not name.startswith(".") and len(name) > 5:
                found.setdefault(name, directory + "/" + name)
    found.pop(os.path.basename(MODPROBE_CONF), None)
    return [found[name] for name in sorted(found)]


def _config_text(hostfs, path):
    """The text of a configuration file, "" for a link to nothing, None when it cannot be read"""
    try:
        st = hostfs.lstat(hostfs.resolve(path))
        if stat.S_ISCHR(st.st_mode):
            # A link to /dev/null switches a file off
            return ""
        if not stat.S_ISREG(st.st_mode):
            return None
        return hostfs.read_bytes(path).decode("utf-8", errors="replace")
    except FileNotFoundError:
        return ""
    except (OSError, ValueError) as e:
        log.info("Could not read %s: %s", path, e)
        return None


def other_settings(env, entries=None):
    """
    (settings, unreadable): every OtherSetting on this host, and the files
    that could not be read. ``entries`` are the boot entries, which only
    root can read.
    """
    hostfs = env.hostfs
    settings, unreadable = [], []
    own = os.path.basename(MODPROBE_CONF)
    for path in _modprobe_files(hostfs):
        text = _config_text(hostfs, path)
        if text is None:
            unreadable.append(path)
            continue
        for number, line, ids in vfio_lines(text):
            place = _("%(path)s, line %(number)d") % {"path": path, "number": number}
            replaces = ids is None or os.path.basename(path) > own
            settings.append(OtherSetting(place, line.strip(), ids or [], replaces))
    places = []
    for path, args in (
        ("/proc/cmdline", hostinspect.kernel_cmdline(hostfs)),
        ("/etc/kernel/cmdline", hostinspect.etc_cmdline(hostfs)),
        ("/etc/default/grub", hostinspect.mkconfig_cmdline(hostfs)),
    ):
        text = hostfs.read_text(path)
        broken = path == "/etc/default/grub" and hostinspect.grub_cmdline(hostfs) is None
        if text is None and (path == "/proc/cmdline" or hostfs.exists(path)) or text and broken:
            unreadable.append(path)
        places.append((path, args or []))
    for entry in entries or ():
        name = printable(entry.title or entry.kernel or entry.index)
        places.append((_('the boot entry "%s"') % name, entry.args or []))
    for place, args in places:
        for arg, ids in _ids_arguments(args, _VFIO_MODULE + "."):
            settings.append(OtherSetting(place, arg, ids, True))
    return settings, unreadable


def _taken_devices(settings, devices, inventory):
    """
    (addresses, storage): the PCI functions that ``settings`` would give to
    vfio-pci, and those among them that hold file systems of this host
    """
    wanted = {each for setting in settings for each in setting.ids}
    taken = sorted(
        str(address)
        for address, info in devices.items()
        if None not in (info.vendor_id, info.product_id)
        and "%04x:%04x" % (info.vendor_id, info.product_id) in wanted
    )
    return taken, [address for address in taken if address in inventory.storage_pci]


def _settings_text(settings, devices, inventory):
    """What is wrong with other settings of vfio-pci, for people"""
    places = "; ".join(
        '%s: "%s"' % (setting.place, printable(setting.text)[:200]) for setting in settings
    )
    text = _(
        "Something else already tells vfio-pci which devices to take: %(places)s. With early "
        "binding, vfio-pci takes such devices from this computer at the next start, and they can "
        "replace the ones that blueVM names."
    ) % {"places": places}
    taken, storage = _taken_devices(settings, devices, inventory)
    if storage:
        text += " " + _(
            "%(devices)s holds file systems of this computer, so it might not start any more."
        ) % {"devices": ", ".join(storage)}
    elif taken:
        text += " " + _("Here that would be %(devices)s.") % {"devices": ", ".join(taken)}
    return text


def _unreadable_text(paths):
    text = _("These files could not be read, and they can hold ids for vfio-pci: %s")
    return text % ", ".join(paths)


def _settings_advice():
    return _(
        "Remove these lines, or these arguments from the kernel command line, restart, then run "
        "the command again."
    )


#################
# InitramfsStep #
#################

CONFIGURE = "configure"
REGENERATE = "regenerate"

PENDING = "pending"
SKIPPED = "skipped"
APPLYING = "applying"
APPLIED = "applied"
UNDONE = "undone"
GONE = "gone"
ADDED_AFTER = "added-after"
UNDO_FAILED = "undo-failed"
KERNEL_STATUSES = (
    PENDING,
    SKIPPED,
    APPLYING,
    APPLIED,
    UNDONE,
    GONE,
    ADDED_AFTER,
    UNDO_FAILED,
)

# What an undo does with an image
_KEEP = "done"
_RESTORE = "restore"
_REMOVE = "remove"
_REBUILD = "rebuild"


class KernelBuild:
    """
    One kernel of an InitramfsStep, as the record keeps it.

    before, after: the FileState of the image around the change. after is
    None until dracut has finished and the image was checked.
    backup: the copy of the earlier image, relative to the transaction's
    directory; pruned says that a later transaction made it superfluous.
    building: a dracut call of this step was started, and its end is not
    in the record: the image and its temp file are ours, whatever they hold.
    regenerate: the undo has to build the image again.
    output: what dracut wrote to stderr; a good run writes nothing.
    """

    __slots__ = (
        "kver",
        "image",
        "status",
        "before",
        "after",
        "backup",
        "pruned",
        "building",
        "regenerate",
        "output",
    )

    def __init__(self, kver, status=PENDING):
        self.kver = kver
        self.image = _image_of(kver)
        self.status = status
        self.before = None
        self.after = None
        self.backup = None
        self.pruned = False
        self.building = False
        self.regenerate = False
        self.output = None

    def __repr__(self):
        return "<KernelBuild %s %s>" % (self.kver, self.status)

    def to_json(self):
        data = {name: getattr(self, name) for name in self.__slots__}
        for name in ("before", "after"):
            if data[name] is not None:
                data[name] = data[name].to_json()
        return data

    @classmethod
    def from_json(cls, data):
        kernel = cls(data["kver"], data.get("status"))
        if kernel.status not in KERNEL_STATUSES:
            raise RecordInvalid(_("a kernel has an unknown status."))
        if data.get("image") != kernel.image:
            raise RecordInvalid(_("a kernel has the image of another one."))
        for name in ("pruned", "building", "regenerate"):
            if not isinstance(data.get(name), bool):
                raise RecordInvalid(_("a kernel does not say how far its image came."))
            setattr(kernel, name, data[name])
        for name in ("before", "after"):
            if data.get(name) is not None:
                setattr(kernel, name, FileState.from_json(data[name]))
        kernel.backup = data.get("backup")
        kernel.output = data.get("output")
        if not isinstance(kernel.output, (str, type(None))):
            raise RecordInvalid(_("the output of dracut is not a text."))
        kernel.check()
        return kernel

    def check(self):
        """RecordInvalid when an undo could not tell what was there before"""
        before = self.before
        if before is None:
            # A kernel that was added after the change is only ever built again
            building = self.building and not self.regenerate
            if self.status in (SKIPPED, APPLYING, APPLIED) or building:
                raise RecordInvalid(_("a kernel does not say what its image was before."))
            return
        if before.exists and before.ftype != "file":
            raise RecordInvalid(_("the earlier image of a kernel was not a regular file."))
        replaced = self.building or self.status in (APPLYING, APPLIED)
        if before.exists and replaced and self.backup is None and not self.pruned:
            raise RecordInvalid(_("a kernel has no backup of its earlier image."))


class InitramfsStep(txn.Step):
    """
    Have dracut build the images of the kernels ``kvers`` again, one after
    the other, each with a backup of the image it replaces.

    With the ``purpose`` "configure" an image must then hold the
    configuration files, and one that already does is skipped; with
    "regenerate" it must not hold them. ``config_created``: the transaction
    created a configuration file, so its rollback removes it.
    ``before_sha256`` and ``after_sha256`` are the hashes of MODPROBE_CONF
    around the change, None without that file. ``after_apply`` holds
    translated lines for the result of apply(), which are not recorded.

    The undo needs no backup to end in a good state: an image that someone
    else built after the change, a pruned backup, and a kernel that was
    installed in the meantime all end with an image that dracut builds from
    the restored files, in after_undo_all(). That includes the time after a
    crash that left the configuration files behind, but came before this
    step: see is_started().
    """

    kind = "initramfs"
    derived = True

    def __init__(
        self,
        kvers,
        purpose,
        config_created=False,
        before_sha256=None,
        after_sha256=None,
        after_apply=(),
    ):
        super().__init__()
        if purpose not in (CONFIGURE, REGENERATE):
            raise ValueError("Unknown purpose: %s" % purpose)
        self.purpose = purpose
        self.config_created = bool(config_created)
        self.before_sha256 = before_sha256
        self.after_sha256 = after_sha256
        self.after_apply = list(after_apply)
        self.kernels = [KernelBuild(kver) for kver in kvers]
        # The images that this step leaves alone, as {kver: sha256}; None
        # until its snapshot starts
        self.others = None
        # True for a step of a record. Since that was written others can
        # have built images, from the files that they found.
        self.from_record = False
        # The temp images that apply() removed: path, size and mtime
        self.leftovers = []
        # What _added() found when an undo was planned
        self._later = []
        # Seconds spent waiting for other builders
        self._waited = 0
        # (image, its sha256, that of the configuration) of images that agree
        self._checked = set()

    @property
    def target(self):
        return "/boot"

    @property
    def restart_required(self):
        """
        False for an undo that only takes configuration files back, because
        the change stopped before this step and nobody built an image since
        """
        built = [each for each in self.kernels if self._is_added(each)]
        return self.others is not None or bool(built or self._later)

    def change(self):
        raise NotImplementedError("The planner makes one Change per kernel")

    def is_started(self):
        """
        After a crash also when only a configuration file was changed: a
        kernel that was installed since has an image from that file
        """
        return (
            super().is_started()
            or self.from_record
            and any(
                step.is_started() for step in self.transaction.steps if step.target in CONFIG_PATHS
            )
        )

    # Helpers

    def _save_progress(self):
        """Save the record during an undo, which a full disk must not stop"""
        try:
            self.transaction.save()
        except Exception as e:
            log.info("Could not save the progress of the undo: %s", e)

    def _wait_for_builders(self, env, cancellable=False):
        """
        Wait until no dracut or kernel-install of someone else runs: no
        lock stops them, and each of them can delete or replace an image
        when it ends. False when one still runs after BUILDER_WAIT_SECONDS,
        counted over all waits of an undo.
        """
        found = _builders(env)
        if not found:
            return True
        log.info("Waiting for %s", found)
        start = env.monotonic()
        try:
            while _builders(env):
                if self._waited + env.monotonic() - start >= BUILDER_WAIT_SECONDS:
                    return False
                if cancellable:
                    env.check_cancel()
                env.sleep(1)
            return True
        finally:
            self._waited += env.monotonic() - start

    def _busy_text(self):
        return _(
            "Another dracut or kernel-install is still running, so blueVM left the initramfs "
            "images alone. Wait until 'pgrep -x dracut' and 'pgrep -x kernel-install' print "
            "nothing, then run 'sudo bluevm-host rollback %(txid)s' again."
        ) % {"txid": self.transaction.txid}

    @staticmethod
    def _image_state(env, image):
        state = env.writer.state(image)
        if state.exists and state.ftype != "file":
            raise StepFailed(_("%(path)s is not a regular file.") % {"path": image})
        return state

    @staticmethod
    def _changed_text(image):
        return _("%(path)s was changed by another program.") % {"path": image}

    def _problems(self, env, image, sha256, config_sha256):
        """image_problems() of the image with the hash ``sha256``, asked once per content"""
        key = (image, sha256, config_sha256)
        if key in self._checked:
            return []
        problems = image_problems(image_facts(env, image), image, config_sha256)
        if not problems:
            self._checked.add(key)
        return problems

    @staticmethod
    def _other_settings(env):
        """
        The refusal "foreign-vfio-ids" once more, for a setting that
        appeared after the plan was made: no image may be built with it
        """
        settings, unreadable = other_settings(env, hostinspect.boot_snapshot(env).entries)
        problems = []
        if settings:
            devices = hostinspect.pci_devices(env.hostfs)
            inventory = qemuhook.host_inventory(env.hostfs)
            problems.append(_settings_text(settings, devices, inventory))
        if unreadable:
            problems.append(_unreadable_text(unreadable))
        return problems

    # Snapshot and apply

    def snapshot(self, env, txdir):
        kvers = {kernel.kver for kernel in self.kernels}
        others = [
            each
            for each in hostinspect.installed_kernels(env.hostfs)
            if each.kver not in kvers and each.image_exists
        ]
        self.others = {each.kver: self._image_state(env, each.image).sha256 for each in others}
        env.writer.make_dir(txdir + "/initramfs", 0o700)
        for kernel in self.kernels:
            env.check_cancel()
            self._snapshot_kernel(env, txdir, kernel)

    def _snapshot_kernel(self, env, txdir, kernel):
        state = self._image_state(env, kernel.image)
        if state.exists:
            if self.purpose == CONFIGURE and not self._problems(
                env, kernel.image, state.sha256, self.after_sha256
            ):
                log.info("%s already holds the configuration", kernel.image)
                kernel.status = SKIPPED
            else:
                backup = "initramfs/%s.img" % kernel.kver
                copy = env.writer.copy_out(kernel.image, txdir + "/" + backup)
                if copy.sha256 != state.sha256:
                    raise StepFailed(self._changed_text(kernel.image))
                kernel.backup = backup
        kernel.before = state

    def apply(self, env, txdir):
        busy = hostinspect.package_managers(env).busy
        if busy:
            pid, comm, _exe = busy[0]
            text = _("%(name)s (pid %(pid)d) is changing the boot files now.")
            raise StepFailed(text % {"name": printable(comm), "pid": pid})
        self._sweep(env)
        for kernel in self.kernels:
            if kernel.status == SKIPPED:
                continue
            env.check_cancel()
            if not self._image_state(env, kernel.image).same_as(kernel.before):
                raise StepFailed(self._changed_text(kernel.image))
            kernel.status = APPLYING
            kernel.after = self._build(env, kernel, self.after_sha256, self.transaction.save)
            kernel.building = False
            kernel.status = APPLIED
            self.transaction.save()
        self.messages += self.after_apply

    def _sweep(self, env):
        """Remove the temp images of interrupted builds for good: they only fill /boot"""
        now = env.clock()
        for each in hostinspect.installed_kernels(env.hostfs):
            found = find_leftover(env, each.image)
            if found is None or not leftover_stale(found.mtime, now):
                continue
            env.writer.remove(found.path)
            log.info("Removed %s, left by an interrupted dracut run", found.path)
            self.leftovers.append(
                {"path": found.path, "size": found.size, "mtime": int(found.mtime)}
            )
            self.transaction.save()

    def _run_dracut(self, env, kernel, save):
        """
        Have dracut write the image of ``kernel``. Returns its FileState and
        the lines that dracut wrote.
        """
        dracut = hostrun.resolve_tool(env, "dracut")
        # In the record before the call: after a crash the image and its
        # temp file count as ours until the call is known to have ended well
        kernel.building = True
        save()
        kernel.output = None
        try:
            result = env.runner.run([dracut, "--force", kernel.image, kernel.kver], mutating=True)
        except hostrun.CommandError as e:
            kernel.output = _one_line(_dracut_output(e.result.stderr)) or None
            raise StepFailed(self._dracut_failure(kernel, e)) from e
        said = _dracut_output(result.stderr)
        kernel.output = _one_line(said) or None
        state = self._image_state(env, kernel.image)
        if not state.exists:
            raise StepFailed(_("dracut made no %(image)s.") % {"image": kernel.image})
        # dracut does that itself, but only where systemd runs: not in a chroot
        env.writer.sync(kernel.image)
        return state, said

    def _build(self, env, kernel, config_sha256, save):
        """
        Have dracut write the image of ``kernel``, which must agree with the
        configuration of this hash. Returns its FileState.
        """
        state, said = self._run_dracut(env, kernel, save)
        problems = self._problems(env, kernel.image, state.sha256, config_sha256)
        if problems:
            raise StepFailed(" ".join(problems + [self._dracut_said(kernel)]).strip())
        errors = [line for line in said if _DRACUT_ERROR_RE.search(line)]
        if errors:
            self.messages.append(
                _("dracut built %(image)s but could not install everything: %(output)s")
                % {"image": kernel.image, "output": _one_line(errors)}
            )
        return state

    @staticmethod
    def _dracut_said(kernel):
        return _("dracut wrote: %s") % kernel.output if kernel.output else ""

    @staticmethod
    def _dracut_failure(kernel, error):
        names = {"image": kernel.image, "error": error, "status": error.result.returncode}
        if isinstance(error, hostrun.CommandTimeout) or kernel.output:
            return _("dracut could not build %(image)s: %(error)s") % names
        return (
            _(
                "dracut could not build %(image)s: it ended with status %(status)s and gave no "
                "reason. It does that when the new image did not reach the disk completely."
            )
            % names
        )

    def verify_applied(self, env):
        self._waited = 0
        if not self._wait_for_builders(env, cancellable=True):
            return [_("Another dracut or kernel-install is still writing initramfs images.")]
        problems = self._other_settings(env) if self.purpose == CONFIGURE else []
        for kernel in self.kernels:
            wanted = kernel.before if kernel.status == SKIPPED else kernel.after
            state = self._image_state(env, kernel.image)
            if not state.same_as(wanted):
                problems.append(self._changed_text(kernel.image))
            else:
                problems += self._problems(env, kernel.image, state.sha256, self.after_sha256)
        return problems

    # The way back

    def _touched(self, kernel):
        """True when a dracut call of this step may have replaced the image"""
        return kernel.status not in (PENDING, SKIPPED)

    @staticmethod
    def _same_content(state, other):
        return other is not None and (state.exists, state.sha256) == (other.exists, other.sha256)

    def _undo_action(self, env, kernel):
        """
        What takes the image of ``kernel`` back: GONE without the kernel,
        _KEEP when it is as it was, _REMOVE, _RESTORE, or _REBUILD when
        blueVM did not make the present image or has no backup. An image
        that somebody built by hand because the backup is damaged counts as
        such once it fits the restored files.
        """
        if not hostinspect.kernel_present(env.hostfs, kernel.kver):
            return GONE
        state = self._image_state(env, kernel.image)
        if self._same_content(state, kernel.before):
            return _KEEP
        ours = kernel.building or self._same_content(state, kernel.after)
        if kernel.before is None or kernel.regenerate:
            ours = False
        if kernel.backup is not None and (ours or not state.exists):
            good = self._good_backup(env, self.transaction.txdir, kernel)
            return _RESTORE if good or not self._agrees(env, kernel.image) else _REBUILD
        if ours and not kernel.before.exists:
            return _REMOVE
        return _REBUILD

    def _forced_before(self, env):
        """True when DRACUT_CONF is there once the files are restored, also before they are"""
        for step in self.transaction.steps:
            if step.target == DRACUT_CONF and step.before is not None:
                return step.before.exists
        return env.writer.state(DRACUT_CONF).exists

    def _agrees(self, env, image):
        """True when dracut would build ``image`` from the restored files as it is now"""
        facts = image_facts(env, image)
        if not facts.readable:
            return False
        forced = self._forced_before(env)
        if self.before_sha256 is not None and forced:
            return not image_problems(facts, image, self.before_sha256)
        return self._config_agrees(facts.config) and facts.forces_vfio == forced

    def _config_agrees(self, config):
        """True when an image with this MODPROBE_CONF, "" for none, fits the restored files"""
        return (_sha256(config) if config else None) == self.before_sha256

    @staticmethod
    def _is_added(kernel):
        """True for a kernel that an undo has found with _added()"""
        return kernel.before is None and kernel.status != PENDING

    def _nothing_built(self):
        """True when no image can have changed: this step did not start, and nobody had the time"""
        return self.others is None and not self.from_record

    def _added(self, env):
        """
        The kernels that the undo must build again although the record does
        not say what their images were before, and those among the others
        whose image lsinitrd cannot read. A kernel of the first kind was
        installed after the change, or somebody built its image after a
        crash that came before this step: such images follow the
        configuration that the undo takes back.
        """
        known = {
            kernel.kver for kernel in self.kernels if kernel.before is not None or kernel.regenerate
        }
        added, unreadable = [], []
        for each in hostinspect.installed_kernels(env.hostfs):
            if each.kver in known or not each.image_exists:
                continue
            fits = self._fits(env, each)
            if fits is None:
                unreadable.append(each)
            elif not fits:
                added.append(each)
        return added, unreadable

    def _fits(self, env, kernel):
        """
        True when an image that this step did not change may stay, None when
        lsinitrd cannot read it
        """
        waiting = any(
            each.kver == kernel.kver and each.before is None and each.status == PENDING
            for each in self.kernels
        )
        if self._is_kept(env, kernel) or waiting and not self.from_record:
            return True
        config = image_file(env, kernel.image, MODPROBE_CONF)
        if waiting and config == "":
            # It can be the image that has no early binding on purpose
            return True
        return None if config is None else self._config_agrees(config)

    def _is_kept(self, env, kernel):
        """
        True for a kernel whose image the change left alone on purpose: it
        is still the same image, or it is the fallback of a configuration
        that the undo keeps
        """
        if self.before_sha256 is not None:
            if kernel.kver == self.transaction.record.get("fallback"):
                return True
        old = (self.others or {}).get(kernel.kver)
        return old is not None and env.writer.state(kernel.image).sha256 == old

    def drift(self, env):
        """
        Only what an undo cannot replace: an image that another program
        built since is built again. When the undo leaves early binding in
        place, no other setting of vfio-pci may have appeared. Without
        /boot every kernel of the record would count as removed.
        """
        if not hostinspect.installed_kernels(env.hostfs):
            return [_("No installed kernel was found. If /boot is not mounted, mount it first.")]
        problems = self._other_settings(env) if self.before_sha256 is not None else []
        for kernel in self.kernels:
            if kernel.before is None:
                continue
            try:
                self._image_state(env, kernel.image)
            except (HostWriteError, StepFailed) as e:
                problems.append(str(e))
        # It decides whether the undo needs a restart
        self._later = self._added(env)[0]
        return problems

    def preview_undo(self, env):
        changes = []
        for kernel in reversed(self.kernels):
            if kernel.status == ADDED_AFTER or (kernel.before is None):
                continue
            action = self._undo_action(env, kernel)
            if action != _KEEP or self._touched(kernel):
                changes.append(self._undo_change(kernel, action))
        added, unreadable = self._added(env)
        for each in self._queued_after(env) + added:
            text = _("Rebuild %(kver)s (installed after the change)") % {"kver": each.kver}
            if _CHANGE_ID + each.kver in self.transaction.record["change_ids"]:
                text = self._rebuild_text(each)
            changes.append(self._line(each, "update", _REBUILD, text))
        for each in unreadable:
            text = _("Keep %(image)s: lsinitrd cannot read it") % {"image": each.image}
            changes.append(self._line(each, "ensure", "unknown", text))
        return changes

    def _queued_after(self, env):
        """The kernels of _added() that an earlier, unfinished undo has in the record"""
        return [
            kernel
            for kernel in self.kernels
            if kernel.before is None
            and kernel.regenerate
            and hostinspect.kernel_present(env.hostfs, kernel.kver)
        ]

    def _line(self, kernel, action, decision, summary, **params):
        params["undo"] = decision
        change_id = _CHANGE_ID + kernel.kver
        return Change(change_id, self.kind, action, kernel.image, params, summary)

    @staticmethod
    def _rebuild_text(kernel):
        text = _("Rebuild %(image)s for %(kver)s (built again since the change)")
        return text % {"image": kernel.image, "kver": kernel.kver}

    def _undo_change(self, kernel, action):
        names = {
            "kver": kernel.kver,
            "image": kernel.image,
            "date": self.transaction.created[:10],
        }
        if action == GONE:
            text = _("Skip %(kver)s (kernel removed since the change)") % names
            return self._line(kernel, "ensure", GONE, text)
        if action == _KEEP:
            return self._line(kernel, "ensure", _KEEP, _("Already undone: %(image)s") % names)
        if action == _REMOVE:
            text = _("Remove %(image)s (there was none before the change)") % names
            return self._line(kernel, "remove", _REMOVE, text)
        if action == _RESTORE:
            text = _("Restore %(image)s from the backup taken on %(date)s (byte-exact)") % names
            sha256 = kernel.before.sha256
            return self._line(kernel, "update", _RESTORE, text, sha256=sha256)
        text = self._rebuild_text(kernel)
        if kernel.pruned:
            text = _("Rebuild %(image)s for %(kver)s (backup pruned)") % names
        return self._line(kernel, "update", _REBUILD, text)

    def undo_notes(self, env):
        if self.purpose != CONFIGURE or not self.restart_required:
            return []
        if self.config_created:
            return host_driver_notes()
        return [
            _(
                "The configuration files stay. After the restart, 'bluevm-host check' shows "
                "which driver the GPU has."
            )
        ]

    def undo(self, env, txdir):
        if self._nothing_built():
            return
        self._waited = 0
        problems = self._find_added(env)
        busy = False
        for kernel in reversed(self.kernels):
            if kernel.before is None:
                continue
            busy = busy or not self._wait_for_builders(env)
            if busy:
                kernel.status = UNDO_FAILED
            else:
                try:
                    self._undo_kernel(env, txdir, kernel)
                except Exception as e:
                    log.info("Could not take %s back: %s", kernel.image, e, exc_info=True)
                    kernel.status = UNDO_FAILED
                    problems.append(str(e) or type(e).__name__)
            self._save_progress()
        if busy:
            problems.append(self._busy_text())
        else:
            self._clear_leftovers(env)
        if problems:
            raise StepFailed(" ".join(problems))

    def _find_added(self, env):
        """Put the kernels of _added() into the record, before anything is undone"""
        added, unreadable = self._added(env)
        listed = {kernel.kver: kernel for kernel in self.kernels}
        for each in added:
            kernel = listed.get(each.kver)
            if kernel is None:
                kernel = KernelBuild(each.kver)
                self.kernels.append(kernel)
            kernel.status = ADDED_AFTER
            kernel.regenerate = True
            log.info("Somebody built %s after the change; it is built again", each.image)
        if added:
            self._save_progress()
        return [
            _(
                "lsinitrd cannot read %(image)s, which blueVM did not make, so blueVM left it as "
                "it is."
            )
            % {"image": each.image}
            for each in unreadable
        ]

    def _undo_kernel(self, env, txdir, kernel):
        if kernel.building:
            # That call has ended, and no other builder runs. First of all:
            # the record must say "building" as long as the file is there.
            self._remove_leftover(env, kernel.image)
        action = self._undo_action(env, kernel)
        env.writer.remove_temp_files(kernel.image)
        touched = self._touched(kernel)
        if action == _REBUILD:
            kernel.regenerate = True
            kernel.building = False
            return
        if action == _REMOVE:
            env.writer.remove(kernel.image)
        elif action == _RESTORE:
            self._restore(env, txdir, kernel)
        elif action == _KEEP and touched:
            self._fix_label(env, kernel)
        kernel.building = False
        kernel.regenerate = False
        if action == GONE:
            kernel.status = GONE
        elif touched or action != _KEEP:
            kernel.status = UNDONE

    @staticmethod
    def _remove_leftover(env, image):
        found = find_leftover(env, image)
        if found is not None:
            env.writer.remove(found.path)
            log.info("Removed %s", found.path)

    @staticmethod
    def _good_backup(env, txdir, kernel):
        """True when the backup is there and is the image from before the change"""
        if kernel.backup is None:
            return False
        return env.writer.state(txdir + "/" + kernel.backup).sha256 == kernel.before.sha256

    def _restore(self, env, txdir, kernel):
        backup = txdir + "/" + kernel.backup
        if not self._good_backup(env, txdir, kernel):
            raise StepFailed(_("The backup %(path)s is missing or damaged.") % {"path": backup})
        before = kernel.before
        env.writer.atomic_copy_in(backup, kernel.image, before.mode, owner=(before.uid, before.gid))

    @staticmethod
    def _label_is_good(env, kernel, state):
        if not state.exists or not env.labeler.enabled():
            return True
        if state.context and state.context == kernel.before.context:
            return True
        return env.labeler.check(kernel.image)

    def _fix_label(self, env, kernel):
        """An undo that stopped between its copy and its restorecon left another label"""
        if not self._label_is_good(env, kernel, env.writer.state(kernel.image)):
            env.labeler.restore(kernel.image)

    def _clear_leftovers(self, env):
        """
        Remove the temp images that appeared during the transaction and are
        too old for a build that still runs; name every other one
        """
        now = env.clock()
        created = datetime.datetime.strptime(self.transaction.created, "%Y-%m-%dT%H:%M:%SZ")
        since = created.replace(tzinfo=datetime.timezone.utc).timestamp() - LEFTOVER_AGE_SECONDS
        images = {kernel.image for kernel in self.kernels if kernel.before is not None}
        for image in self._images(env):
            found = find_leftover(env, image)
            if found is None:
                continue
            if image in images and found.mtime > since and leftover_stale(found.mtime, now):
                try:
                    env.writer.remove(found.path)
                    log.info("Removed %s", found.path)
                    continue
                except Exception as e:
                    # The images are back; this only wastes space
                    log.info("Could not remove %s: %s", found.path, e)
            self.messages.append(
                _("%(path)s was left by another dracut run; remove it with: %(command)s")
                % {"path": found.path, "command": _remove_leftover_command(found.path)}
            )

    def _images(self, env):
        """The images of the kernels in the record and of the installed ones"""
        images = [kernel.image for kernel in self.kernels]
        images += [each.image for each in hostinspect.installed_kernels(env.hostfs)]
        return list(dict.fromkeys(images))

    def after_undo_all(self, env, txdir):
        queued = [kernel for kernel in self.kernels if kernel.regenerate]
        if not queued:
            return
        for step in self.transaction.steps:
            if step is not self and step.status == "undo-failed":
                for kernel in queued:
                    kernel.status = UNDO_FAILED
                raise StepFailed(
                    _(
                        "The configuration files are not back, so these images were not built "
                        "again: %(images)s"
                    )
                    % {"images": ", ".join(kernel.image for kernel in queued)}
                )
        problems = []
        for kernel in queued:
            if not self._wait_for_builders(env):
                kernel.status = UNDO_FAILED
                if self._busy_text() not in problems:
                    problems.append(self._busy_text())
            else:
                try:
                    self._regenerate(env, txdir, kernel)
                except Exception as e:
                    log.info("Could not build %s: %s", kernel.image, e, exc_info=True)
                    kernel.status = UNDO_FAILED
                    problems.append(str(e) or type(e).__name__)
            self._save_progress()
        if problems:
            raise StepFailed(" ".join(problems))

    def _regenerate(self, env, txdir, kernel):
        """Build the image of a queued kernel from the restored configuration files"""
        status = UNDONE
        if not hostinspect.kernel_present(env.hostfs, kernel.kver):
            status = GONE
        elif not self._agrees(env, kernel.image):
            env.writer.remove_temp_files(kernel.image)
            others = self._other_settings(env) if self.before_sha256 is not None else []
            if others:
                raise StepFailed(" ".join(others))
            try:
                self._build_restored(env, kernel)
            except Exception:
                self._after_failed_build(env, txdir, kernel)
                if not self._same_content(env.writer.state(kernel.image), kernel.before):
                    raise
        kernel.building = False
        kernel.regenerate = False
        kernel.status = status

    def _build_restored(self, env, kernel):
        # dracut does not have to load vfio-pci first without DRACUT_CONF
        if self.before_sha256 is None or self._forced_before(env):
            self._build(env, kernel, self.before_sha256, self._save_progress)
        else:
            self._run_dracut(env, kernel, self._save_progress)

    def _after_failed_build(self, env, txdir, kernel):
        """
        Leave no temp image behind, and no kernel without an image: when
        dracut deleted it, the backup is better than nothing
        """
        if not self._wait_for_builders(env):
            return
        self._remove_leftover(env, kernel.image)
        kernel.building = False
        if not env.writer.state(kernel.image).exists and self._good_backup(env, txdir, kernel):
            self._restore(env, txdir, kernel)

    def verify_undone(self, env):
        if self._nothing_built():
            return []
        if not self._wait_for_builders(env):
            return [self._busy_text()]
        recorded = {kernel.kver: kernel for kernel in self.kernels if kernel.before is not None}
        problems = []
        for each in hostinspect.installed_kernels(env.hostfs):
            kernel = recorded.get(each.kver)
            state = env.writer.state(each.image) if kernel is not None else None
            if state is not None and self._same_content(state, kernel.before):
                if self._touched(kernel) and not self._label_is_good(env, kernel, state):
                    problems.append(
                        _("%(path)s does not have the SELinux label of the policy.")
                        % {"path": each.image}
                    )
            elif each.image_exists:
                problems += self._misfits(each.image, self._fits(env, each))
            elif kernel is not None:
                problems.append(_("%(image)s is missing.") % {"image": each.image})
        return problems

    @staticmethod
    def _misfits(image, fits):
        """What _fits() says about an image, as problems"""
        if fits is None:
            return [_("lsinitrd cannot read %(image)s.") % {"image": image}]
        if fits:
            return []
        return [
            _("%(image)s does not agree with the restored configuration files.") % {"image": image}
        ]

    # Commands and lines for people

    def manual_undo(self, env, txdir):
        if self._nothing_built():
            return []
        commands = [
            _remove_leftover_command(found.path)
            for found in (find_leftover(env, image) for image in self._images(env))
            if found is not None
        ]
        for image in self._images(env):
            commands += ["sudo rm -f " + shlex.quote(p) for p in _half_copied(env.hostfs, image)]
        for kernel in reversed(self.kernels):
            if kernel.before is None:
                continue
            try:
                commands += self._manual_kernel(env, txdir, kernel)
            except (HostWriteError, StepFailed, OSError) as e:
                log.info("%s: %s", kernel.image, e)
                commands.append(self._dracut_command(kernel))
        for each in self._queued_after(env) + self._added_or_unreadable(env):
            commands.append(self._dracut_command(each))
        return commands + _dracut_directories(env)

    def _added_or_unreadable(self, env):
        added, unreadable = self._added(env)
        return added + unreadable

    @staticmethod
    def _dracut_command(kernel):
        return "sudo dracut --force %s %s" % (shlex.quote(kernel.image), shlex.quote(kernel.kver))

    def _manual_kernel(self, env, txdir, kernel):
        action = self._undo_action(env, kernel)
        image = shlex.quote(kernel.image)
        if action in (GONE, _KEEP):
            return []
        if action == _REMOVE:
            return ["sudo rm -f " + image]
        if action == _RESTORE and self._good_backup(env, txdir, kernel):
            backup = shlex.quote(txdir + "/" + kernel.backup)
            return ["sudo cp %s %s && sudo restorecon %s" % (backup, image, image)]
        if action == _REBUILD and self._agrees(env, kernel.image):
            return []
        # Never a backup that is not the recorded image: the kernel might
        # not start with it
        return [self._dracut_command(kernel)]

    def state_lines(self, env):
        lines = []
        for kernel in self.kernels:
            lines.append("%s: %s" % (kernel.kver, kernel.status))
            now = env.writer.state(kernel.image)
            for text, state in (
                (_("Now: %s"), now),
                (_("Before the change: %s"), kernel.before),
                (_("After the change: %s"), kernel.after),
            ):
                shown = txn.state_text(None if state is None else state.to_json())
                lines.append("  " + text % shown)
        return lines

    def history_lines(self):
        lines = [
            _("Removed %(path)s (%(size)s), left by an interrupted dracut run")
            % {"path": each["path"], "size": _size_text(each["size"])}
            for each in self.leftovers
        ]
        for kernel in self.kernels:
            if kernel.output:
                lines.append("%s: %s" % (kernel.kver, self._dracut_said(kernel)))
        return lines

    # The record

    def to_json(self):
        data = super().to_json()
        others = self.others
        if others is not None:
            others = [{"kver": kver, "sha256": others[kver]} for kver in sorted(others)]
        data.update(
            purpose=self.purpose,
            config_created=self.config_created,
            before_sha256=self.before_sha256,
            after_sha256=self.after_sha256,
            others=others,
            leftovers=[dict(each) for each in self.leftovers],
            kernels=[kernel.to_json() for kernel in self.kernels],
        )
        return data

    @classmethod
    def from_json(cls, data):
        purpose = data.get("purpose")
        if purpose not in (CONFIGURE, REGENERATE):
            raise RecordInvalid(_("a step does not say why it builds images."))
        if not isinstance(data.get("config_created"), bool):
            raise RecordInvalid(_("a step does not say whether it created the configuration."))
        if not isinstance(data.get("kernels"), list) or not data["kernels"]:
            raise RecordInvalid(_("a step does not list its kernels."))
        step = cls(
            [],
            purpose,
            data["config_created"],
            data.get("before_sha256"),
            data.get("after_sha256"),
        )
        step.from_record = True
        if purpose == CONFIGURE and step.after_sha256 is None:
            raise RecordInvalid(_("a step does not say which configuration it set up."))
        step.kernels = [KernelBuild.from_json(item) for item in data["kernels"]]
        if len({kernel.kver for kernel in step.kernels}) != len(step.kernels):
            raise RecordInvalid(_("a step lists a kernel twice."))
        if data.get("others") is not None:
            step.others = {item["kver"]: item["sha256"] for item in data["others"]}
        elif any(kernel.before is not None for kernel in step.kernels):
            raise RecordInvalid(_("a step does not list the images that it left alone."))
        step.leftovers = [_checked_leftover(item) for item in data.get("leftovers") or ()]
        step.load_status(data)
        if step.status in ("snapshotted", "applying", "applied"):
            if any(kernel.before is None for kernel in step.kernels):
                raise RecordInvalid(_("a step does not say what was there before."))
        return step


def _checked_leftover(item):
    path, size, mtime = item["path"], item["size"], item["mtime"]
    if not isinstance(path, str) or not all(isinstance(value, int) for value in (size, mtime)):
        raise RecordInvalid(_("a step does not say which leftovers it removed."))
    return {"path": path, "size": size, "mtime": mtime}


def _dracut_directories(env):
    """The command that removes what a killed dracut left in /var/tmp; it can be 400 MB"""
    found = []
    for name in env.hostfs.listdir("/var/tmp"):
        path = "/var/tmp/" + name
        if not _DRACUT_DIR_RE.fullmatch(name):
            continue
        try:
            st = env.hostfs.lstat(path)
        except (OSError, ValueError):
            continue
        if stat.S_ISDIR(st.st_mode) and st.st_uid == env.trusted_uid:
            found.append(shlex.quote(path))
    return ["pgrep -x dracut || sudo rm -rf " + " ".join(found)] if found else []


def host_driver_notes():
    """The notes for a change that gives the GPU back to its host driver"""
    return [
        _(
            "After the restart the GPU goes back to its host driver, and blueVM VMs that use it "
            "will not start until setup-vfio runs again and the host restarts."
        ),
        _(
            "A VM whose GPU hostdevs still say managed='yes' may instead make libvirt take the "
            "card from its host driver when it starts; 'bluevm-host check' lists such VMs under "
            "domain-guard."
        ),
    ]


##############
# Inspection #
##############


class ConfigFile:
    """
    One of CONFIG_PATHS as it is now. ``data`` is its content, None when it
    does not exist or cannot be read. ``problem`` says why blueVM may not
    touch it, else None. ``good_mode``: its mode and owner are right.
    """

    __slots__ = ("path", "exists", "data", "problem", "good_mode")

    def __init__(self, path, exists=False, data=None, problem=None, good_mode=True):
        self.path = path
        self.exists = exists
        self.data = data
        self.problem = problem
        self.good_mode = good_mode

    @property
    def ours(self):
        return self.exists and self.problem is None

    def is_current(self, text):
        return self.ours and self.good_mode and self.data == text.encode("utf-8")


def read_config(env, path):
    """The ConfigFile of ``path``"""
    names = {"path": path}
    try:
        st = env.hostfs.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            problem = _("%(path)s is not a regular file.") % names
            return ConfigFile(path, True, None, problem, False)
        data = env.hostfs.read_bytes(path)
    except FileNotFoundError:
        return ConfigFile(path)
    except (OSError, ValueError) as e:
        problem = _("%(path)s cannot be read: %(error)s") % dict(names, error=printable(e))
        return ConfigFile(path, True, None, problem, False)
    problem = None
    if not txn.has_marker(data, MARKER):
        problem = _("%(path)s was not written by bluevm-host.") % names
    owner = (st.st_uid, st.st_gid) == (env.trusted_uid, env.trusted_gid)
    good_mode = owner and stat.S_IMODE(st.st_mode) == _CONFIG_MODE
    return ConfigFile(path, True, data, problem, good_mode)


def running_kernel(hostfs):
    """The version of the running kernel, or None when it is not a valid one"""
    kver = hostfs.read_text("/proc/sys/kernel/osrelease") or ""
    return kver if hostinspect.valid_kver(kver) else None


def _entries(env):
    """The transactions, oldest first: the records for root, else the journal"""
    store = txn.TxStore(env)
    try:
        return store.entries() if env.privileged else store.journal()
    except txn.JournalUnreadable as e:
        # The check "setup-transactions" reports it
        log.info("%s", e)
        return []


def _journal(env):
    """
    The journal, also for root: a plan that everybody can compute must not
    depend on what only the records say
    """
    try:
        return txn.TxStore(env).journal()
    except txn.JournalUnreadable as e:
        log.info("%s", e)
        return []


def _applied_setup(entries):
    """The setup-vfio transaction that was applied last and still is, or None"""
    return txn.latest_change([each for each in entries if each["state"] == "applied"], (SETUP,))


def _unfinished(entries):
    """The newest setup-vfio or remove-vfio whose record is open or invalid, or None"""
    found = [
        each
        for each in entries
        if each["operation"] in OPERATIONS and each["state"] in txn.OPEN_STATES + ("invalid",)
    ]
    return found[-1] if found else None


def choose_fallback(kernels, rescue, running, recorded):
    """
    How this host can still boot without early binding afterwards: RESCUE,
    the version of the one kernel that keeps its image, or None. The running
    kernel never is that one, because its boot entry is normally the default
    one; ``recorded``, the earlier choice, stays when it can.
    """
    if rescue is not None and rescue.image_exists:
        return RESCUE
    if len(kernels) < 2:
        return None
    others = [each.kver for each in kernels if each.image_exists and each.kver != running]
    if recorded in others:
        return recorded
    return others[-1] if others else None


def _rescue_image(rescue):
    return _image_of(rescue.kernel[len(_KERNEL_PREFIX) :])


def _fallback_image(fallback, rescue):
    """The image that ``fallback`` boots with"""
    return _rescue_image(rescue) if fallback == RESCUE else _image_of(fallback)


def _builtin_modules(hostfs, kernels):
    """The modules that are built into one of ``kernels``"""
    found = set()
    for kernel in kernels:
        text = hostfs.read_text("/lib/modules/%s/modules.builtin" % kernel.kver) or ""
        names = (os.path.basename(line.strip()) for line in text.splitlines())
        found.update(_module_name(name[:-3]) for name in names if name.endswith(".ko"))
    return found


class NativeDrivers:
    """
    The host drivers of a PCI function: ``modules`` that modprobe or the
    present binding names, and in ``builtin`` those that no initramfs image
    can hold back. ``problem``: why they are not known, else None.
    """

    __slots__ = ("modules", "builtin", "problem")

    def __init__(self, modules=(), builtin=(), problem=None):
        self.modules = sorted(modules)
        self.builtin = sorted(builtin)
        self.problem = problem


def native_drivers(env, state, builtin):
    """The NativeDrivers of a FunctionState; ``builtin`` comes from _builtin_modules()"""
    if state is None or None in (state.vendor_id, state.device_id, state.pci_class):
        return NativeDrivers(problem=_("sysfs shows no valid ids for it."))
    if state.modalias is None:
        return NativeDrivers(problem=_("sysfs shows no valid modalias for it."))
    try:
        modprobe = hostrun.resolve_tool(env, "modprobe")
        result = env.runner.run([modprobe, "-R", state.modalias], check=False)
    except (hostrun.ToolMissing, hostrun.CommandError, OSError) as e:
        return NativeDrivers(problem=str(e))
    names = result.stdout.splitlines()
    # Status 1 without a name is the answer that no module fits
    if result.returncode not in (0, 1) or (result.returncode == 1 and names):
        return NativeDrivers(problem=str(hostrun.CommandError(result)))
    for name in names:
        if not hostinspect.MODULE_RE.fullmatch(name):
            text = _('modprobe printed "%s", which is not the name of a module.')
            return NativeDrivers(problem=text % printable(name)[:200])
    modules = {_module_name(name) for name in names}
    unnamed = set()
    if state.driver and state.driver not in detect.HOLDING_DRIVERS:
        if state.module:
            modules.add(_module_name(state.module))
        elif not modules:
            unnamed.add(printable(state.driver))
    modules -= {_module_name(name) for name in detect.HOLDING_DRIVERS}
    return NativeDrivers(modules, (modules & builtin) | unnamed)


class DiskSpace:
    """The free and total bytes of the file system of ``path``; free is None when not known"""

    __slots__ = ("path", "free", "total", "error")

    def __init__(self, env, *paths):
        self.path = next((path for path in paths if env.hostfs.isdir(path)), paths[-1])
        self.free = self.total = self.error = None
        try:
            self.free, self.total = env.disk_free(self.path)
        except OSError as e:
            self.error = printable(e)


class VfioSnapshot:
    """
    What the planners of setup-vfio and remove-vfio know about the host.

    privileged, container (a Refusal or None), kernels, rescue, running,
    boot (a BootSnapshot), configs (the ConfigFile of each CONFIG_PATHS),
    missing (texts about tools and directories), busy (pid and comm of
    programs that work on boot files), leftovers with now, and disk
    (boot, store and tmp as DiskSpace).
    unfinished: a setup-vfio or remove-vfio is open or invalid.
    images: {image: ImageFacts}, for root and only as far as a plan needs
    them.
    Only inspect_setup() fills the rest: devices, gpus, functions and
    drivers by address, connectors, group_count, recorded (the fallback of
    the last setup-vfio), settings and unreadable of other_settings(), and
    inventory.
    """

    def __init__(self, env):
        self.privileged = env.privileged
        self.container = txn.container_refusal(env)
        self.boot = hostinspect.boot_snapshot(env)
        self.kernels = self.boot.kernels
        self.rescue = self.boot.rescue
        self.running = running_kernel(env.hostfs)
        self.configs = [read_config(env, path) for path in CONFIG_PATHS]
        self.missing = _missing_tools(env)
        self.busy = [(pid, comm) for pid, comm, _exe in hostinspect.package_managers(env).busy]
        leftovers = (find_leftover(env, kernel.image) for kernel in self.kernels)
        self.leftovers = [found for found in leftovers if found is not None]
        self.now = env.clock()
        self.disk = (
            DiskSpace(env, "/boot"),
            DiskSpace(env, txn.STATE_DIR, "/var/lib"),
            DiskSpace(env, "/var/tmp", "/var"),
        )
        self.unfinished = _unfinished(_entries(env)) is not None
        self.images = {}
        self.devices = {}
        self.gpus = []
        self.functions = {}
        self.drivers = {}
        self.connectors = []
        self.group_count = 0
        self.recorded = None
        self.settings = []
        self.unreadable = []
        self.inventory = None

    @property
    def configured(self):
        """True when both configuration files are there and blueVM's"""
        return all(config.ours for config in self.configs)

    def read_images(self, env, images):
        """Look into ``images``, which only root can"""
        if self.privileged:
            self.images.update((image, image_facts(env, image)) for image in images)


def _missing_tools(env, directories=()):
    """Why dracut and lsinitrd cannot do their work here, as translated sentences"""
    problems = []
    for tool in ("dracut", "lsinitrd"):
        try:
            hostrun.resolve_tool(env, tool)
        except hostrun.ToolMissing as e:
            problems.append(str(e))
    for path in directories:
        if not env.hostfs.isdir(path):
            problems.append(_("The directory %(path)s does not exist.") % {"path": path})
    return problems


def inspect_setup(env, _args=None):
    """The VfioSnapshot for setup-vfio"""
    hostfs = env.hostfs
    snapshot = VfioSnapshot(env)
    snapshot.missing = _missing_tools(env, [os.path.dirname(path) for path in CONFIG_PATHS])
    snapshot.devices = hostinspect.pci_devices(hostfs)
    snapshot.gpus = detect.gpus_from_devices(snapshot.devices)
    snapshot.connectors = hostinspect.drm_connectors(hostfs)
    snapshot.group_count = hostinspect.iommu_state(hostfs).group_count
    snapshot.inventory = qemuhook.host_inventory(hostfs)
    snapshot.settings, snapshot.unreadable = other_settings(env, snapshot.boot.entries)
    snapshot.recorded = (_applied_setup(_journal(env)) or {}).get("fallback")
    builtin = _builtin_modules(hostfs, snapshot.kernels)
    for gpu in _nvidia_gpus(snapshot.gpus):
        for address in gpu.passthrough_addresses:
            state = hostinspect.function_state(hostfs, address)
            snapshot.functions[address] = state
            snapshot.drivers[address] = native_drivers(env, state, builtin)
    images = []
    if snapshot.configured:
        images += [kernel.image for kernel in snapshot.kernels if kernel.image_exists]
    fallback = choose_fallback(
        snapshot.kernels, snapshot.rescue, snapshot.running, snapshot.recorded
    )
    if fallback is not None:
        images.append(_fallback_image(fallback, snapshot.rescue))
    snapshot.read_images(env, dict.fromkeys(images))
    return snapshot


def inspect_remove(env, _args=None):
    """The VfioSnapshot for remove-vfio"""
    snapshot = VfioSnapshot(env)
    images = []
    if snapshot.rescue is not None and snapshot.rescue.image_exists:
        images.append(_rescue_image(snapshot.rescue))
    if not any(config.exists for config in snapshot.configs):
        images += [kernel.image for kernel in snapshot.kernels if kernel.image_exists]
    snapshot.read_images(env, images)
    return snapshot


############
# Planners #
############


def _nvidia_gpus(gpus):
    """The NVIDIA GPUs, one per slot: a second display function there goes with the first"""
    found = {}
    for gpu in gpus:
        if gpu.kind == detect.GPU_NVIDIA:
            found.setdefault(gpu.address.slot_key, gpu)
    return list(found.values())


def _joined(names):
    """ "a", "a and b" or "a, b and c" """
    names = [str(name) for name in names]
    if len(names) < 2:
        return "".join(names)
    return _("%(first)s and %(last)s") % {"first": ", ".join(names[:-1]), "last": names[-1]}


def _id_of(state):
    return "%04x:%04x" % (state.vendor_id, state.device_id)


def modprobe_text(address, functions, modules):
    """
    The content of MODPROBE_CONF for the GPU at ``address``: ``functions``
    are its (address, "vendor:device") pairs, ``modules`` the host drivers
    that must not come first
    """
    lines = [
        "# GPU %s: %s" % (address, ", ".join("%s %s" % function for function in functions)),
        "options vfio-pci ids=" + ",".join(sorted({ids for _address, ids in functions})),
    ]
    lines += ["softdep %s pre: vfio-pci" % module for module in sorted(modules)]
    return _HEADER + "".join(line + "\n" for line in lines)


DRACUT_TEXT = (
    _HEADER + 'force_drivers+=" vfio-pci "\ninstall_items+=" /etc/modprobe.d/bluevm-vfio.conf "\n'
)


def _general_refusals(snapshot):
    """What stops setup-vfio and remove-vfio alike, whatever they would change"""
    refusals = []
    if snapshot.container is not None:
        refusals.append(snapshot.container)
    for config in snapshot.configs:
        if config.problem is not None:
            advice = _("Look at the file, and move it away if it is not needed.")
            refusals.append(Refusal("foreign-file", config.problem, advice))
    for problem in snapshot.missing:
        advice = _("Install it with 'sudo dnf install dracut'.")
        refusals.append(Refusal("no-dracut", problem, advice))
    for pid, comm in snapshot.busy:
        message = _("%(name)s (pid %(pid)d) is changing the boot files now.") % {
            "name": printable(comm),
            "pid": pid,
        }
        advice = _("Wait until it has finished, then run the command again.")
        refusals.append(Refusal("package-manager", message, advice))
    return refusals


def _disk_refusals(snapshot, rebuilt, backup_bytes, emergency=False):
    """
    Refuse a change that would fill a file system. dracut writes the new
    image next to the old one and unpacks it in /var/tmp. An ``emergency``
    exit only has to fit; it needs no reserve.
    """
    boot, store, tmp = snapshot.disk
    refusals = []
    advice = _("Free some space there, then run the command again.")

    def refuse(message, **names):
        texts = {name: _size_text(size) for name, size in names.items() if name != "path"}
        refusals.append(Refusal("disk-space", message % dict(names, **texts), advice))

    for space in snapshot.disk:
        if space.error is not None:
            message = _("The free space of %(path)s is not known: %(error)s")
            names = {"path": space.path, "error": space.error}
            refusals.append(Refusal("disk-space", message % names))
    if refusals:
        return refusals

    sizes = [kernel.size for kernel in snapshot.kernels if kernel.image_exists]
    largest = max(sizes, default=0)
    without = len([kernel for kernel in rebuilt if not kernel.image_exists])
    boot_need = largest if emergency else math.ceil(largest * 12 / 10) + 16 * _MIB
    boot_need += without * largest
    swept = [each for each in snapshot.leftovers if leftover_stale(each.mtime, snapshot.now)]
    boot_free = boot.free + sum(each.size for each in swept)
    if boot_free < boot_need:
        message = _("%(path)s has %(free)s free, but building the images there needs %(need)s.")
        refuse(message, path=boot.path, free=boot_free, need=boot_need)

    tmp_need = math.ceil(largest * _TMP_FACTOR)
    if tmp.free < tmp_need:
        message = _("%(path)s has %(free)s free, but dracut needs %(need)s there.")
        refuse(message, path=tmp.path, free=tmp.free, need=tmp_need)
    # Two paths with file systems of the same size are on the same one,
    # also on btrfs, where each subvolume has a device number of its own
    store_need = backup_bytes
    store_need += tmp_need if tmp.total == store.total else 0
    store_need += boot_need if boot.total == store.total else 0
    reserve = 0 if emergency else max(_GIB, math.ceil(store.total / 20))
    if store.free - store_need < reserve:
        message = _(
            "The file system of %(path)s has %(free)s free. The backups and dracut need "
            "%(need)s of it, and %(reserve)s must stay free."
        )
        refuse(message, path=store.path, free=store.free, need=store_need, reserve=reserve)
    return refusals


def _backup_note(images):
    """The line about the backups, or None; ``images`` are the KernelImages that get one"""
    if not images:
        return None
    return ngettext(
        "Back up %(count)d initramfs image (%(size)s) to %(path)s",
        "Back up %(count)d initramfs images (%(size)s) to %(path)s",
        len(images),
    ) % {
        "count": len(images),
        "size": _size_text(sum(kernel.size for kernel in images)),
        "path": txn.TRANSACTIONS + "/<txid>/",
    }


def _leftover_notes(snapshot, sweep):
    """
    Lines about temp images of interrupted dracut runs: with ``sweep`` those
    that the first step removes, else the command for every one of them
    """
    notes = []
    for found in snapshot.leftovers:
        names = {"path": found.path, "size": _size_text(found.size)}
        if not sweep:
            text = _(
                "Leftover %(path)s (%(size)s) of an interrupted dracut run; remove it with: "
                "%(command)s"
            )
            notes.append(text % dict(names, command=_remove_leftover_command(found.path)))
        elif leftover_stale(found.mtime, snapshot.now):
            text = _(
                "The leftover %(path)s (%(size)s) of an interrupted dracut run is removed before "
                "the first rebuild"
            )
            notes.append(text % names)
    return notes


def default_entry(boot):
    """The boot entry that GRUB starts by itself, or None when it is not known"""
    for entry in boot.entries or ():
        if entry.index == boot.default_index:
            return entry
    return None


def _is_rescue(kernel):
    return os.path.basename(kernel or "").startswith(_RESCUE_PREFIX)


def _build_order(snapshot, kernels):
    """The versions of ``kernels`` with the one that GRUB starts by itself last"""
    entry = default_entry(snapshot.boot)
    last = entry.kernel if entry is not None else None
    return [
        kernel.kver
        for kernel in sorted(kernels, key=lambda each: _KERNEL_PREFIX + each.kver == last)
    ]


def _image_change(kernel, wanted, summary):
    names = {"image": kernel.image, "kver": kernel.kver}
    change_id = _CHANGE_ID + kernel.kver
    return Change(
        change_id, InitramfsStep.kind, "ensure", kernel.image, {"vfio": wanted}, summary % names
    )


def _select_gpu(snapshot, wanted):
    """(the GPU that ``wanted``, a PCI address or None, means, or None; the refusals)"""
    gpus = _nvidia_gpus(snapshot.gpus)
    candidates = ", ".join(str(gpu.address) for gpu in gpus)
    if wanted is None:
        if len(gpus) == 1:
            return gpus[0], []
        if not gpus:
            return None, [Refusal("gpu-missing", _("This computer has no NVIDIA GPU."))]
        message = _("This computer has several NVIDIA GPUs: %s") % candidates
        advice = _("Choose the one for the virtual machine with --gpu.")
        return None, [Refusal("gpu-ambiguous", message, advice)]
    for gpu in gpus:
        if wanted in map(str, gpu.passthrough_addresses):
            return gpu, []
    message = _("%(bdf)s is not an NVIDIA GPU of this computer.") % {"bdf": wanted}
    advice = _("The NVIDIA GPUs are: %s") % candidates if candidates else None
    return None, [Refusal("gpu-missing", message, advice)]


# The classes that a GPU function can have: display, audio, USB, serial bus
_FUNCTION_CLASSES = (0x0403, 0x0C03, 0x0C80)


def _function_refusals(snapshot, gpu):
    """What is wrong with single functions of the GPU"""
    refusals = []
    for address in gpu.passthrough_addresses:
        state, drivers = snapshot.functions[address], snapshot.drivers[address]
        names = {"bdf": address}
        if state is not None and state.boot_vga:
            message = _("The firmware uses %(bdf)s as the primary display.") % names
            advice = _("Make the integrated graphics the primary display in the firmware settings.")
            refusals.append(Refusal("boot-vga", message, advice))
        if drivers.problem is not None:
            message = _("%(bdf)s: %(problem)s") % dict(names, problem=drivers.problem)
            refusals.append(Refusal("bad-tool-output", message))
            continue
        kind = state.pci_class >> 8
        if kind >> 8 != 0x03 and kind not in _FUNCTION_CLASSES:
            message = _(
                "%(bdf)s has the PCI class %(class)06x, which is no function of a graphics card "
                "that blueVM knows."
            )
            names["class"] = state.pci_class
            refusals.append(Refusal("function-class", message % names))
        for driver in drivers.builtin:
            message = _(
                "The driver %(driver)s of %(bdf)s is built into the kernel, so it takes the "
                "device before vfio-pci can. Such a card has to be bound while the computer "
                "runs, which blueVM cannot do yet."
            )
            refusals.append(Refusal("builtin-driver", message % dict(names, driver=driver)))
    return refusals


def _inventory_refusals(snapshot, gpu):
    """The host's own keyboard or disk behind a function of the slot"""
    refusals = []
    for address in map(str, gpu.passthrough_addresses):
        for found, code, message in (
            (
                snapshot.inventory.input_pci,
                "usb-input",
                _("A keyboard of this computer is connected to %(bdf)s: %(what)s"),
            ),
            (
                snapshot.inventory.storage_pci,
                "host-storage",
                _("%(bdf)s holds file systems of this computer: %(what)s"),
            ),
        ):
            if address in found:
                names = {"bdf": address, "what": printable(", ".join(found[address]))}
                advice = _("Connect it to another port of the computer.")
                refusals.append(Refusal(code, message % names, advice))
    return refusals


def _slot_refusals(snapshot, gpu):
    """What is wrong with the GPU's place in this computer"""
    refusals = []
    if not snapshot.group_count:
        message = _("The IOMMU is off: this computer has no IOMMU groups.")
        advice = _("Run 'sudo bluevm-host setup-iommu' and restart first.")
        refusals.append(Refusal("iommu-off", message, advice))
    elif gpu.iommu_status != detect.IOMMU_READY:
        peers = ", ".join(
            "%s (%s)" % (each.address, (each.device.driver if each.device else None) or each.code)
            for each in gpu.problems
            if each.blocking
        )
        message = _("The IOMMU group of the GPU is not usable, because of: %s") % printable(peers)
        advice = _("'bluevm-host check' explains what can be done about the group.")
        refusals.append(Refusal("iommu-group", message, advice))
    refusals += _function_refusals(snapshot, gpu)
    refusals += _inventory_refusals(snapshot, gpu)
    slot = gpu.address.slot_key
    ids = {
        _id_of(state)
        for state in (snapshot.functions[address] for address in gpu.passthrough_addresses)
        if state is not None and None not in (state.vendor_id, state.device_id)
    }
    for address, info in snapshot.devices.items():
        if address.slot_key == slot or None in (info.vendor_id, info.product_id):
            continue
        if "%04x:%04x" % (info.vendor_id, info.product_id) in ids:
            message = _(
                "%(other)s has the same id as a function of the GPU, so vfio-pci would take it "
                "as well."
            )
            refusals.append(Refusal("ids-shared", message % {"other": address}))
    if not any(_shows_host(snapshot, connector, slot) for connector in snapshot.connectors):
        message = _("No monitor is connected to another graphics card than this one.")
        advice = _("Connect the monitor to the motherboard output, then run the command again.")
        refusals.append(Refusal("no-host-display", message, advice))
    return refusals


def _shows_host(snapshot, connector, slot):
    """True for a connected monitor on a GPU outside ``slot`` that a host driver runs"""
    if connector.status != "connected" or connector.address is None:
        return False
    info = snapshot.devices.get(connector.address)
    driver = info.driver if info is not None else None
    held = driver is None or driver in detect.HOLDING_DRIVERS
    return connector.address.slot_key != slot and not held


def _setting_refusals(snapshot):
    """Refusal "foreign-vfio-ids": see OtherSetting"""
    refusals = []
    if snapshot.settings:
        text = _settings_text(snapshot.settings, snapshot.devices, snapshot.inventory)
        refusals.append(Refusal("foreign-vfio-ids", text, _settings_advice()))
    if snapshot.unreadable and snapshot.privileged:
        refusals.append(Refusal("foreign-vfio-ids", _unreadable_text(snapshot.unreadable)))
    return refusals


def _boot_refusals(snapshot, fallback, config_sha256):
    """
    Whether the next normal start can get early binding: the kind of boot
    setup, and for root the default boot entry
    """
    boot = snapshot.boot
    if boot.backend != hostinspect.BACKEND_GRUBBY_BLS or not snapshot.kernels:
        reasons = ", ".join(boot.reasons) or _("no installed kernel was found")
        message = _("bluevm-host cannot rebuild the boot images here: %s") % reasons
        advice = _("'bluevm-host check' explains it under boot-backend.")
        return [Refusal("backend", message, advice)]
    if not snapshot.privileged:
        return []
    entry = default_entry(boot)
    if entry is None:
        message = _("The default boot entry could not be read: %s") % printable(
            boot.default_error or _("it is not in the list of grubby")
        )
        advice = _default_advice(boot, _check_default_text(snapshot))
        return [Refusal("default-entry-unknown", message, advice)]
    kernel = entry.kernel or ""
    if _is_rescue(kernel) or (fallback and kernel == _KERNEL_PREFIX + fallback):
        image = _image_of(kernel[len(_KERNEL_PREFIX) :])
        facts = snapshot.images.get(image)
        if facts is not None and not image_problems(facts, image, config_sha256):
            return []
        return [_fallback_refusal(snapshot, kernel)]
    if kernel not in [_KERNEL_PREFIX + each.kver for each in snapshot.kernels]:
        message = _("The default boot entry starts %s, which is no installed kernel.")
        text = message % (printable(kernel) or _("no kernel"))
        return [Refusal("default-entry-unknown", text, _check_default_text(snapshot))]
    return []


def _set_default_text(snapshot):
    return _(
        "The default entry changes with 'sudo grubby --set-default=%(kernel)s'; check it with "
        "'sudo grubby --default-index'."
    ) % {"kernel": _KERNEL_PREFIX + snapshot.kernels[0].kver}


def _default_advice(boot, commands):
    """
    What to do about a default entry that is not known: ``commands`` of
    grubby, unless GRUB ignores the entry that they set. The snapshot then
    has its own advice, about /etc/default/grub.
    """
    return getattr(boot, "default_advice", None) or commands


def _check_default_text(snapshot):
    return (
        _(
            "Check 'sudo grubby --default-index' and 'sudo grubby --info=ALL', then run "
            "setup-vfio again."
        )
        + " "
        + _set_default_text(snapshot)
    )


def _fallback_refusal(snapshot, kernel):
    if _is_rescue(kernel):
        message = _(
            "The default boot entry is the rescue entry, which keeps the host driver, so a "
            "normal start would not get early binding."
        )
        advice = _("Make a normal kernel entry the default boot entry, then run setup-vfio again.")
    else:
        message = _(
            "The default boot entry starts %(kernel)s, whose image stays as the fallback, so a "
            "normal start would not get early binding."
        ) % {"kernel": printable(kernel)}
        advice = _("Restart into the default boot entry, then run setup-vfio again.")
    return Refusal("fallback-default", message, advice + " " + _set_default_text(snapshot))


def _checked_fallback(snapshot, fallback):
    """
    (fallback for the record, warnings): as root, whether the image that
    stays really boots without early binding
    """
    none_left = _("No boot entry is left without early binding.")
    if fallback is None:
        return None, [none_left]
    if not snapshot.privileged:
        return fallback, []
    image = _fallback_image(fallback, snapshot.rescue)
    facts = snapshot.images.get(image) or ImageFacts(None, None, None)
    names = {"image": image}
    if not facts.readable:
        return None, [_("lsinitrd cannot read %(image)s.") % names, none_left]
    if facts.config or facts.forces_vfio:
        return None, [_("%(image)s has early binding already.") % names, none_left]
    if fallback == RESCUE and snapshot.boot.entries is not None:
        if snapshot.rescue.entry_id is None:
            return None, [_("No boot entry starts the rescue kernel."), none_left]
    if not facts.modules & _HOST_DRM_MODULES:
        text = _(
            "%(image)s does not hold the host's graphics driver, so with it vfio-pci takes the "
            "whole GPU too."
        )
        return fallback, [text % names]
    return fallback, []


def _restart_note(states):
    """What the restart changes, or None when vfio-pci has the whole GPU already"""
    if all(state.driver == VFIO_DRIVER for state in states):
        return None
    drivers = [state.driver for state in states if state.pci_class >> 16 == 0x03 and state.driver]
    return _(
        "Restart to bind %(functions)s to vfio-pci. Until then the GPU stays with %(driver)s and "
        "blueVM VMs that use it will not start."
    ) % {
        "functions": _joined(state.address for state in states),
        "driver": printable(drivers[0]) if drivers else _("its host driver"),
    }


def _unchanged_note():
    return _(
        "The integrated GPU, the boot disk, the rescue boot entry and the kernel command line are "
        "not changed."
    )


def _monitor_note():
    return _(
        "Keep the monitor on the motherboard output. If the firmware ever makes the NVIDIA card "
        "the primary display (for example after a CMOS reset), this host may show no picture; "
        "keep another way to log in, such as SSH, and run 'sudo bluevm-host remove-vfio' there."
    )


def _fallback_notes(fallback):
    """(what the plan says about the way back, what the result repeats)"""
    if fallback is None:
        return [], [_("No boot entry is left without early binding.")]
    if fallback == RESCUE:
        text = _(
            "The rescue boot entry stays as a fallback: with it the display function of the GPU "
            "keeps its host driver, and the other functions go to vfio-pci."
        )
        return [text], []
    names = {"kver": fallback}
    text = _(
        "%(kver)s keeps its current image as a fallback; when it boots, the display function of "
        "the GPU stays with the host driver, and the other functions go to vfio-pci."
    )
    lasts = _(
        "%(kver)s keeps the host driver as a fallback until a kernel update removes it; "
        "'bluevm-host check' warns when no such boot entry remains."
    )
    return [text % names, lasts % names], [lasts % names]


def plan_setup_vfio(snapshot, gpu=None):
    """
    The Plan of setup-vfio for the GPU at the address ``gpu``, or for the
    only NVIDIA GPU. A refused plan has its changes too, so that root and a
    normal user, who sees fewer refusals, get the same digest.
    """
    found, refusals = _select_gpu(snapshot, gpu)
    if found is None:
        return Plan(SETUP, refusals=_general_refusals(snapshot) + refusals)
    refusals = _slot_refusals(snapshot, found)
    states = [snapshot.functions[address] for address in found.passthrough_addresses]
    drivers = [snapshot.drivers[address] for address in found.passthrough_addresses]
    if any(each.problem is not None for each in drivers):
        # Without the ids there is no configuration to show
        return Plan(SETUP, refusals=_general_refusals(snapshot) + refusals)

    text = modprobe_text(
        found.address,
        [(state.address, _id_of(state)) for state in states],
        {module for each in drivers for module in each.modules},
    )
    sha256 = _sha256(text)
    changes, steps = [], []
    for config, content in zip(snapshot.configs, (text, DRACUT_TEXT)):
        if not config.is_current(content):
            step = FileStep(config.path, content, _CONFIG_MODE, marker=MARKER)
            steps.append(step)
            changes.append(step.change((config.data or b"") if config.exists else None))
    fallback = choose_fallback(
        snapshot.kernels, snapshot.rescue, snapshot.running, snapshot.recorded
    )
    rebuilt = [kernel for kernel in snapshot.kernels if kernel.kver != fallback]
    summary = _("Rebuild %(image)s for %(kver)s with early binding")
    changes += [_image_change(kernel, True, summary) for kernel in rebuilt]
    waiting = [kernel for kernel in rebuilt if steps or not _is_complete(snapshot, kernel, sha256)]
    saved = [kernel for kernel in waiting if kernel.image_exists]
    backup_bytes = sum(kernel.size for kernel in saved)

    refusals += _setting_refusals(snapshot) + _general_refusals(snapshot)
    refusals += _boot_refusals(snapshot, fallback, sha256)
    refusals += _disk_refusals(snapshot, waiting, backup_bytes) if waiting else []
    recorded, warnings = _checked_fallback(snapshot, fallback)
    # While another change of these files is unfinished, the engine has to
    # say so, whatever the files and images look like
    satisfied = snapshot.privileged and not snapshot.unfinished and not waiting and not refusals
    restart = _restart_note(states)
    plan_lines, result_lines = _fallback_notes(recorded)
    if satisfied:
        notes = [restart] + warnings + _leftover_notes(snapshot, sweep=False)
    else:
        notes = [_backup_note(saved), restart]
        notes += _leftover_notes(snapshot, sweep=True)
        notes += [_unchanged_note()] + plan_lines + [_monitor_note()]
        if not snapshot.privileged:
            notes += _unseen_notes(snapshot)
    after_apply = [restart, _unchanged_note()] + result_lines + [_monitor_note()]
    if rebuilt:
        steps.append(
            InitramfsStep(
                _build_order(snapshot, rebuilt),
                CONFIGURE,
                config_created=not all(config.exists for config in snapshot.configs),
                before_sha256=_content_sha256(snapshot.configs[0]),
                after_sha256=sha256,
                after_apply=[line for line in after_apply if line],
            )
        )
    return Plan(
        SETUP,
        changes=changes,
        steps=steps,
        notes=[note for note in notes if note],
        warnings=warnings,
        refusals=refusals,
        reboot_required=not satisfied,
        complete_view=snapshot.privileged,
        backup_bytes=0 if satisfied else backup_bytes,
        satisfied=satisfied,
        record_fields={"fallback": recorded},
    )


def _content_sha256(config):
    return None if config.data is None else hashlib.sha256(config.data).hexdigest()


def _is_complete(snapshot, kernel, sha256):
    """True when root saw that the image of ``kernel`` agrees with the configuration already"""
    facts = snapshot.images.get(kernel.image) if kernel.image_exists else None
    return facts is not None and not image_problems(facts, kernel.image, sha256)


def _unseen_notes(snapshot):
    """What a normal user cannot see and root checks before the change"""
    notes = [
        _("Needs root to check: the default boot entry, and what the initramfs images hold now.")
    ]
    if snapshot.unreadable:
        text = _("Needs root to check: ids for vfio-pci in %s")
        notes.append(text % ", ".join(snapshot.unreadable))
    return notes


def plan_remove_vfio(snapshot):
    """The Plan of remove-vfio: an emergency exit, so it needs neither the GPU nor any history"""
    changes, steps = [], []
    for config in snapshot.configs:
        if config.exists:
            step = FileStep(config.path, marker=MARKER, remove=True)
            steps.append(step)
            changes.append(step.change())
    summary = _("Rebuild %(image)s for %(kver)s without early binding")
    changes += [_image_change(kernel, False, summary) for kernel in snapshot.kernels]
    saved = [kernel for kernel in snapshot.kernels if kernel.image_exists]
    backup_bytes = sum(kernel.size for kernel in saved)

    refusals = _general_refusals(snapshot)
    facts = [snapshot.images.get(kernel.image) for kernel in saved]
    clean = all(each is not None and each.readable and not each.config for each in facts)
    satisfied = snapshot.privileged and not steps and clean
    satisfied = satisfied and not snapshot.unfinished and not refusals
    if not satisfied:
        refusals += _disk_refusals(snapshot, snapshot.kernels, backup_bytes, emergency=True)
    warnings = []
    if snapshot.rescue is not None and snapshot.rescue.image_exists:
        image = _rescue_image(snapshot.rescue)
        found = snapshot.images.get(image)
        if found is not None and found.config:
            warnings.append(
                _(
                    "The rescue image %(image)s holds the configuration too, and blueVM never "
                    "changes it: the rescue entry still gives the GPU to vfio-pci."
                )
                % {"image": image}
            )
    if not snapshot.kernels:
        warnings.append(
            _(
                "No installed kernel was found, so no initramfs image is built again. If /boot is "
                "not mounted, mount it and run remove-vfio again."
            )
        )
    if satisfied:
        notes = warnings + _leftover_notes(snapshot, sweep=False)
    else:
        notes = [_backup_note(saved)] + _leftover_notes(snapshot, sweep=True)
        notes += host_driver_notes() if snapshot.kernels else []
    if snapshot.kernels:
        steps.append(
            InitramfsStep(
                _build_order(snapshot, snapshot.kernels),
                REGENERATE,
                before_sha256=_content_sha256(snapshot.configs[0]),
                after_apply=host_driver_notes(),
            )
        )
    return Plan(
        REMOVE,
        changes=changes,
        steps=steps,
        notes=[note for note in notes if note],
        warnings=warnings,
        refusals=refusals,
        reboot_required=not satisfied,
        complete_view=snapshot.privileged,
        backup_bytes=0 if satisfied else backup_bytes,
        satisfied=satisfied,
    )


##############
# Operations #
##############


def setup_vfio_operation():
    """The Operation of "setup-vfio" (section 6.2)"""
    return hostcli.Operation(
        SETUP,
        _("Give the passthrough GPU to vfio-pci from the start of the computer"),
        inspect=inspect_setup,
        plan=lambda snapshot, args: plan_setup_vfio(snapshot, args.gpu),
        add_arguments=_setup_arguments,
        examples=((), ("--gpu", "0000:01:00.0", "--dry-run")),
    )


def _setup_arguments(parser):
    parser.add_argument(
        "--gpu",
        metavar="ADDRESS",
        type=hostcli.bdf_arg,
        help=_("PCI address of the GPU, when there are several"),
    )


def remove_vfio_operation():
    """The Operation of "remove-vfio" (section 6.2)"""
    return hostcli.Operation(
        REMOVE,
        _("Give the GPU back to the host from the next start of the computer"),
        inspect=inspect_remove,
        plan=lambda snapshot, _args: plan_remove_vfio(snapshot),
        examples=((), ("--dry-run",)),
    )


###############
# gpu-binding #
###############

CHECK_GPU_BINDING_PREFIX = "gpu-binding:"


def _no_detach():
    return _(
        "Do not detach the card by hand ('virsh nodedev-detach') while the host runs; that is the "
        "runtime detach blueVM avoids. Follow the advice of this check and restart."
    )


class _Cause:
    """Why early binding has no effect: a sentence, what to do, and the command that does it"""

    __slots__ = ("text", "advice", "action")

    def __init__(self, text, advice, action=None):
        self.text = text
        self.advice = advice
        self.action = action


class _Slot:
    """An NVIDIA GPU with the FunctionStates of its slot"""

    def __init__(self, env, gpu):
        states = (
            hostinspect.function_state(env.hostfs, address) for address in gpu.passthrough_addresses
        )
        self.address = str(gpu.address)
        self.states = [state for state in states if state is not None]
        self.unbound = [state for state in self.states if state.driver != VFIO_DRIVER]
        self.ids = {
            _id_of(state) for state in self.states if None not in (state.vendor_id, state.device_id)
        }

    @property
    def drivers(self):
        """The host drivers that hold functions of the slot, for a title"""
        names = [printable(state.driver) for state in self.unbound if state.driver]
        return ", ".join(dict.fromkeys(names)) or _("none")

    def result(self, status, title, lines, advice=None, action=None, note=False):
        return CheckResult(
            CHECK_GPU_BINDING_PREFIX + self.address,
            status,
            title,
            "\n".join(lines),
            advice,
            action,
            note,
        )


class _Host:
    """What the check reads once for every GPU, each thing when it is first needed"""

    def __init__(self, env, several):
        self.env = env
        self.privileged = env.privileged
        self.several = several
        self.configs = [read_config(env, path) for path in CONFIG_PATHS]
        self.entries = _entries(env)
        self.unfinished = _unfinished(self.entries)
        self.kernels = hostinspect.installed_kernels(env.hostfs)
        self.running = running_kernel(env.hostfs)
        self.args = hostinspect.kernel_cmdline(env.hostfs)
        self.devices = hostinspect.pci_devices(env.hostfs)
        self._images = {}

    @functools.cached_property
    def boot(self):
        return hostinspect.boot_snapshot(self.env)

    @functools.cached_property
    def other(self):
        """other_settings(), with those of the boot entries for root"""
        entries = self.boot.entries if self.privileged else None
        return other_settings(self.env, entries)

    @functools.cached_property
    def inventory(self):
        return qemuhook.host_inventory(self.env.hostfs)

    @functools.cached_property
    def fallback(self):
        """
        What the last applied setup-vfio left as the way back. Without a
        record the rescue image, when there is one.
        """
        entry = _applied_setup(self.entries)
        if entry is not None:
            return entry.get("fallback")
        rescue = self.boot.rescue
        return RESCUE if rescue is not None and rescue.image_exists else None

    @property
    def config_sha256(self):
        return _content_sha256(self.configs[0])

    def image(self, image):
        """The ImageFacts of ``image``, asked once"""
        if image not in self._images:
            self._images[image] = image_facts(self.env, image)
        return self._images[image]

    def covers(self, slot):
        """True when both files are there and name every function of ``slot``"""
        if not slot.ids or not all(config.ours for config in self.configs):
            return False
        text = self.configs[0].data.decode("utf-8", errors="replace")
        ids = [each for _number, _line, found in vfio_lines(text) for each in found or ()]
        return slot.ids <= set(ids)


def check_gpu_binding(env, _conn):
    """The setup check "gpu-binding" (section 4.2, check 5), one set of results per NVIDIA GPU"""
    gpus = _nvidia_gpus(detect.gpus_from_devices(hostinspect.pci_devices(env.hostfs)))
    if not gpus:
        return []
    host = _Host(env, len(gpus) > 1)
    results = []
    for gpu in gpus:
        slot = _Slot(env, gpu)
        results.append(_binding_result(host, slot))
        results += _boot_vga_results(host, slot)
        # Files and images may be half changed while a change is unfinished
        if host.covers(slot) and host.unfinished is None:
            results += _image_results(host, slot)
            results += _default_results(host, slot)
            results += _setting_results(host, slot)
            results.append(_fallback_result(host, slot))
    return results


def _kind_text(state):
    if state.pci_class is None:
        return _("unknown class")
    names = {0x0403: _("audio"), 0x0C03: _("USB"), 0x0C80: _("serial bus")}
    if state.pci_class >> 16 == 0x03:
        return _("display")
    return names.get(state.pci_class >> 8) or _("class %06x") % state.pci_class


def _function_lines(host, slot):
    """One line per function: what it is, its driver and its device nodes; for root who uses them"""
    lines = []
    for state in slot.states:
        ids = _id_of(state) if None not in (state.vendor_id, state.device_id) else _("unknown id")
        names = {
            "bdf": state.address,
            "kind": _kind_text(state),
            "ids": ids,
            "driver": printable(state.driver),
            "nodes": _joined(state.dev_nodes),
        }
        if state.driver is None:
            text = _("%(bdf)s (%(kind)s, %(ids)s): no driver.")
        elif not state.dev_nodes:
            text = _("%(bdf)s (%(kind)s, %(ids)s): driver %(driver)s.")
        elif len(state.dev_nodes) == 1:
            text = _("%(bdf)s (%(kind)s, %(ids)s): driver %(driver)s; %(nodes)s exists.")
        else:
            text = _("%(bdf)s (%(kind)s, %(ids)s): driver %(driver)s; %(nodes)s exist.")
        lines.append(text % names)
    nodes = [node for state in slot.states for node in state.dev_nodes]
    for holder in (hostinspect.holders(host.env, nodes) or ()) if nodes else ():
        text = _("%(comm)s (pid %(pid)d) has %(path)s open.")
        comm = printable(holder.comm or _("unknown"))
        names = {"comm": comm, "pid": holder.pid, "path": holder.path}
        lines.append(text % names)
    return lines


def _binding_result(host, slot):
    """The main result: does vfio-pci have the GPU, and if not, why and what now"""
    lines = _function_lines(host, slot)
    title = _("Passthrough GPU binding at %(bdf)s") % {"bdf": slot.address}
    if slot.states and not slot.unbound:
        return slot.result(STATUS_OK, title, lines)
    lines.append(
        _("blueVM VMs that use this GPU do not start until every function is on vfio-pci.")
    )
    if host.unfinished is not None:
        return _unfinished_result(host, slot, lines)
    for config in host.configs:
        if config.problem is not None:
            advice = _("Look at the file. Move it away if it is not needed, then run setup-vfio.")
            if not host.privileged:
                advice += " " + _("'sudo bluevm-host check' can read every file.")
            lines += [config.problem, _no_detach()]
            return slot.result(STATUS_ERROR, title, lines, advice)
    if not host.covers(slot):
        return _unconfigured_result(host, slot, title, lines)

    entry = _deciding_entry(host.entries)
    placed = entry is not None and (entry["operation"], entry["state"]) in (
        (SETUP, "applied"),
        (REMOVE, "rolled-back"),
    )
    lines += _default_error_lines(host)
    if placed and txn.restart_pending([entry], hostinspect.boot_time(host.env.hostfs)):
        title = _("Restart to apply the early binding of %(bdf)s") % {"bdf": slot.address}
        return slot.result(STATUS_WARNING, title, lines, _("Restart the computer."))

    cause = _find_cause(host, slot)
    lines.append(cause.text)
    if not placed:
        lines.append(
            _(
                "No record shows when the configuration was written; if that was after the last "
                "restart, restart first."
            )
        )
    lines.append(_no_detach())
    title = _("Early binding did not take effect for %(bdf)s (driver: %(driver)s)") % {
        "bdf": slot.address,
        "driver": slot.drivers,
    }
    return slot.result(STATUS_ERROR, title, lines, cause.advice, cause.action)


def _unfinished_result(host, slot, lines):
    """While a change of the binding is unfinished, only finishing it helps"""
    txid = host.unfinished["txid"]
    advice = action = None
    for result in txncmd.check_transactions(host.env, None):
        if result.status == STATUS_ERROR and txid in "%s %s" % (result.title, result.advice):
            lines.append(result.detail)
            advice, action = result.advice, result.action
    if not host.privileged:
        note = _("Run 'sudo bluevm-host check' first: it reads the record itself.")
        advice = "%s %s" % (note, advice) if advice else note
    lines.append(_no_detach())
    title = _("%(bdf)s is not on vfio-pci while %(txid)s is unfinished")
    names = {"bdf": slot.address, "txid": txid}
    return slot.result(STATUS_ERROR, title % names, lines, advice, action)


def _setup_command(host, slot):
    return "sudo bluevm-host setup-vfio" + (" --gpu " + slot.address if host.several else "")


def _before_setup(host):
    """What has to be finished before setup-vfio runs, as sentences; it is refused until then"""
    sentences = []
    for entry in host.entries:
        if entry["state"] in txn.OPEN_STATES:
            command = "sudo bluevm-host rollback " + entry["txid"]
        elif entry["state"] == "invalid":
            command = "sudo bluevm-host rollback %s --abandon" % entry["txid"]
        else:
            continue
        text = _("First finish %(txid)s with '%(command)s'.")
        sentences.append(text % {"txid": entry["txid"], "command": command})
    if host.other[0]:
        sentences.append(_("First remove the other settings of vfio-pci that are named here."))
    return sentences


def _other_lines(host):
    settings, unreadable = host.other
    lines = [_settings_text(settings, host.devices, host.inventory)] if settings else []
    if unreadable:
        lines.append(_unreadable_text(unreadable))
    return lines


def _unconfigured_result(host, slot, title, lines):
    if any(config.exists for config in host.configs):
        lines.append(_("The configuration files of blueVM do not cover this GPU completely."))
    lines += _other_lines(host)
    lines.append(_no_detach())
    advice = _('Run "%(command)s" and restart. The integrated GPU keeps driving the desktop.') % {
        "command": _setup_command(host, slot)
    }
    advice = " ".join(_before_setup(host) + [advice])
    return slot.result(STATUS_ERROR, title, lines, advice, SETUP)


def _deciding_entry(entries):
    """
    The transaction that decides whether the configuration in place waits
    for a restart. A setup-vfio that was rolled back does not: it took its
    files away, or it had only built images again. Neither does a rolled
    back change that never came to an image.
    """
    return txn.latest_change(
        [
            entry
            for entry in entries
            if entry["state"] != "rolled-back"
            or (entry["operation"] != SETUP and entry.get("reboot_required"))
        ],
        OPERATIONS,
    )


def _default_error_lines(host):
    """For root, that grubby does not tell what the next normal start will be"""
    if not host.privileged or default_entry(host.boot) is not None:
        return []
    names = {
        "reason": printable(host.boot.default_error or _("it is not in the list of grubby")),
        "advice": _default_advice(host.boot, None),
    }
    if names["advice"]:
        return [_("The default boot entry could not be read (%(reason)s). %(advice)s") % names]
    text = _(
        "The default boot entry could not be read (%(reason)s); check 'sudo grubby "
        "--default-index'."
    )
    return [text % names]


def _blacklisted(args):
    """
    True when the kernel refuses to load vfio-pci. The last
    module_blacklist= counts, and only the name with the underscore works.
    """
    values = [arg.partition("=")[2] for arg in args if arg.startswith("module_blacklist=")]
    return bool(values) and _VFIO_MODULE in values[-1].split(",")


def _booted_rescue(args):
    """True after a start with the rescue entry: GRUB passes the path of the kernel"""
    images = [arg.partition("=")[2] for arg in args if arg.startswith("BOOT_IMAGE=")]
    return bool(images) and images[0].rsplit("/", 1)[-1].startswith(_RESCUE_PREFIX)


def _has_binding(host, image):
    """True when root sees that ``image`` binds the GPU as the configuration says"""
    if not host.privileged:
        return False
    return not image_problems(host.image(image), image, host.config_sha256)


def _setup_cause(host, slot, text, advice=None):
    """A _Cause that setup-vfio removes"""
    default = _("Run '%(command)s', then restart.") % {"command": _setup_command(host, slot)}
    return _Cause(text, " ".join(_before_setup(host) + [advice or default]), SETUP)


def _default_cause(host, slot):
    """For root: why a normal start gives no early binding, as a _Cause, or None"""
    entry = default_entry(host.boot) if host.privileged else None
    if entry is None:
        return None
    kernel = entry.kernel or ""
    if _blacklisted(entry.args or []):
        return _Cause(
            _("The default boot entry has vfio_pci in its module_blacklist= argument."),
            _(
                "The default boot entry blacklists vfio_pci; remove vfio_pci from its "
                "module_blacklist= argument, then restart."
            ),
        )
    kver = kernel[len(_KERNEL_PREFIX) :]
    if _is_rescue(kernel) and not _has_binding(host, _image_of(kver)):
        return _Cause(
            _("The default boot entry is the rescue entry."),
            _(
                "The default boot entry is the rescue entry, which keeps the host driver; make a "
                "normal kernel entry the default boot entry, then restart."
            ),
        )
    if host.fallback and kver == host.fallback and not _has_binding(host, _image_of(kver)):
        advice = _(
            "The default boot entry starts the fallback kernel %(kver)s. Run '%(command)s' again "
            "from a boot of that entry, which then rebuilds its image with early binding, and "
            "restart."
        ) % {"kver": kver, "command": _setup_command(host, slot)}
        text = _("The default boot entry starts the fallback kernel %(kver)s.") % {"kver": kver}
        return _setup_cause(host, slot, text, advice)
    return None


def _boot_cause(host, text):
    """A _Cause that lies in the boot entry that was chosen for this start"""
    advice = _("Restart into the default boot entry.")
    if not host.privileged:
        advice += " " + _(
            "If the default boot entry starts this boot again, run 'sudo bluevm-host check' for "
            "the reason."
        )
    return _Cause(text, advice)


def _find_cause(host, slot):
    """The first reason, looked up on the host, why the files had no effect at this start"""
    text = None
    if _blacklisted(host.args):
        text = _("This start had vfio_pci in the module_blacklist= argument of the kernel.")
    elif _booted_rescue(host.args):
        text = _("The rescue entry was started, whose image has no early binding.")
    elif host.running is not None and host.running == host.fallback:
        if not _has_binding(host, _image_of(host.running)):
            text = _(
                "The fallback kernel %(kver)s is running, whose image has no early binding."
            ) % {"kver": host.running}
    if text is not None:
        default = _default_cause(host, slot)
        if default is not None:
            return _Cause(text, default.advice, default.action)
        return _boot_cause(host, text)

    settings = [each for each in host.other[0] if each.replaces and not slot.ids <= set(each.ids)]
    if settings:
        text = _settings_text(settings, host.devices, host.inventory)
        return _Cause(text, _settings_advice())
    if not hostinspect.iommu_state(host.env.hostfs).group_count:
        off = [arg for arg in host.args if arg in _IOMMU_OFF_ARGUMENTS]
        text = _("The IOMMU is off: this computer has no IOMMU groups.")
        if off:
            text += " " + _("The kernel command line has %s.") % ", ".join(off)
        advice = _("Do what the check of the IOMMU parameters says, then restart.")
        return _Cause(text, advice)
    if host.privileged and host.running is not None:
        image = _image_of(host.running)
        problems = image_problems(host.image(image), image, host.config_sha256)
        if problems:
            return _setup_cause(host, slot, " ".join(problems))
    advice = _("Look at '%(lspci)s' and '%(journal)s' for the reason.") % {
        "lspci": "lspci -nnk -s " + slot.address.rsplit(".", 1)[0],
        "journal": "journalctl -k -b | grep -i vfio",
    }
    if not host.privileged:
        advice += " " + _(
            "Run 'sudo bluevm-host check' to test the running kernel's initramfs image."
        )
    return _Cause(_("The configuration files are in place, but they had no effect."), advice)


# Each of them leaves the computer without IOMMU groups
_IOMMU_OFF_ARGUMENTS = ("amd_iommu=off", "iommu=off", "intel_iommu=off")


def _safe_display_advice():
    return _(
        "Keep the monitor on the motherboard output and keep another way to log in, such as SSH."
    )


def _boot_vga_results(host, slot):
    if not any(state.boot_vga for state in slot.states):
        return []
    title = _("%(bdf)s is the primary display of the firmware") % {"bdf": slot.address}
    lines = [
        _(
            "The firmware shows its picture on the passthrough GPU (boot_vga). When vfio-pci has "
            "that GPU, this computer may show no picture."
        )
    ]
    advice = _("Make the integrated graphics the primary display in the firmware settings.")
    if host.covers(slot):
        advice += " " + _safe_display_advice()
    return [slot.result(STATUS_ERROR, title, lines, advice)]


def _image_results(host, slot):
    """For root: installed kernels that start without early binding although they should not"""
    if not host.privileged:
        return []
    lacking, lines = [], []
    for kernel in host.kernels:
        if kernel.kver == host.fallback:
            continue
        problems = [_("%(image)s does not exist.") % {"image": kernel.image}]
        if kernel.image_exists:
            problems = image_problems(host.image(kernel.image), kernel.image, host.config_sha256)
        if problems:
            lacking.append(kernel.kver)
            lines += problems
    if not lacking:
        return []
    title = _("%(kvers)s would start without early binding of %(bdf)s") % {
        "kvers": _joined(lacking),
        "bdf": slot.address,
    }
    advice = _setup_cause(host, slot, "").advice
    return [slot.result(STATUS_WARNING, title, lines, advice, SETUP)]


def _default_results(host, slot):
    """For root: a normal start that gives no early binding, whatever is bound now"""
    cause = _default_cause(host, slot)
    if cause is None:
        return []
    title = _("After a normal restart %(bdf)s stays with its host driver.") % {"bdf": slot.address}
    return [slot.result(STATUS_WARNING, title, [cause.text], cause.advice, cause.action)]


def _setting_results(host, slot):
    """Other settings of vfio-pci, also while the GPU is still bound as it should be"""
    lines = _other_lines(host)
    if not host.other[0]:
        # Only files that could not be read; root is told about them
        if not lines or not host.privileged:
            return []
    title = _("Another setting tells vfio-pci which devices to take")
    return [slot.result(STATUS_WARNING, title, lines, _settings_advice())]


def _fallback_result(host, slot):
    """Whether a boot entry without early binding is left, and which"""
    problem = _fallback_problem(host)
    if problem is not None:
        title = _("No boot entry without early binding remains")
        return slot.result(STATUS_WARNING, title, [problem], _safe_display_advice())
    if host.fallback == RESCUE:
        title = _("The rescue entry is the fallback")
        lines = []
    else:
        names = {"kver": host.fallback}
        title = _(
            "%(kver)s is the fallback kernel: it keeps the host driver until a kernel update "
            "removes it"
        )
        title, lines = title % names, []
    lines.append(
        _(
            "When it is started, the display function of %(bdf)s keeps its host driver. The other "
            "functions go to vfio-pci, because the files in /etc apply there as well."
        )
        % {"bdf": slot.address}
    )
    if not host.privileged:
        lines.append(_("Needs root to check: whether its image still has no early binding."))
    else:
        modules = host.image(_fallback_image(host.fallback, host.boot.rescue)).modules
        if not modules & _HOST_DRM_MODULES:
            text = _("Its image does not hold the host's graphics driver: vfio-pci takes it all.")
            lines.append(text)
    return slot.result(STATUS_INFO, title, lines, note=host.privileged)


def _fallback_problem(host):
    """Why the recorded fallback is no way back any more, or None"""
    fallback, rescue = host.fallback, host.boot.rescue
    if fallback is None:
        return _("setup-vfio found no boot entry that could stay without early binding.")
    if fallback == RESCUE:
        if rescue is None or not rescue.image_exists:
            return _("The rescue entry has no initramfs image any more.")
        if host.privileged and host.boot.entries is not None and rescue.entry_id is None:
            return _("No boot entry starts the rescue kernel any more.")
    elif fallback not in [kernel.kver for kernel in host.kernels if kernel.image_exists]:
        names = {"kver": fallback}
        return _("The fallback kernel %(kver)s is not installed any more.") % names
    if not host.privileged:
        return None
    image = _fallback_image(fallback, rescue)
    facts = host.image(image)
    if not facts.readable:
        return _("lsinitrd cannot read %(image)s.") % {"image": image}
    if facts.config or facts.forces_vfio:
        return _("%(image)s has early binding as well.") % {"image": image}
    return None
