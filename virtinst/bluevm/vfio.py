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
import errno
import fnmatch
import functools
import hashlib
import math
import os
import re
import shlex
import stat

from ..logger import log
from . import bootargs
from . import detect
from . import hostcli
from . import hostinspect
from . import hostrun
from . import qemuhook
from . import setupcheck
from . import txn
from . import txncmd
from .hostcheck import STATUS_ERROR, STATUS_INFO, STATUS_OK, STATUS_WARNING, CheckResult
from .hostrun import printable
from .hostwrite import (
    TEMP_PREFIX,
    TEMP_SUFFIX,
    FileState,
    HostWriteError,
    boot_read_only,
    read_only_advice,
    room_error,
    thaw_commands,
)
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

# The other configuration of dracut. The .conf files of the directories
# count in the order of their names, and of two with one name only the first.
DRACUT_FILE = "/etc/dracut.conf"
DRACUT_DIRS = ("/etc/dracut.conf.d", "/usr/lib/dracut/dracut.conf.d")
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
# An image with the firmware of two graphics cards, where no other is known
_LARGE_IMAGE = 200 * _MIB

_MODULE_FILE_RE = re.compile(r"([^/\s]+)\.ko(?:\.[a-z0-9]+)?$")
_MODULE_DIR_RE = re.compile(r"\blib/modules/([^/\s]+)/")
# The type, link count, size and path of a file or a link in the listing of
# lsinitrd
_LISTED_RE = re.compile(r"([-l])\S+ +(\d+) +\S+ +\S+ +(\d+) +\S+ +\d+ +\S+ +(.+)")
# lsinitrd passes the path to cpio as a pattern, whose "*" matches "/" too
_PATTERN_RE = re.compile(r"[*?\[\\]")
_ALL_MODPROBE_CONF = "*/modprobe.d/*.conf"
_DRACUT_ERROR_RE = re.compile(r"dracut\[E\]|dracut-install: ERROR")
# Fedora's own kernels, each in a package kernel-core-<version>. Debug kernels
# and those of others are in packages with other names.
_FEDORA_KVER_RE = re.compile(r"[0-9.]+-[0-9]+\.fc[0-9]+\.[0-9A-Za-z_]+")
# dracut omits what this names, whatever needs it
_OMIT_DRIVERS_RE = re.compile(r"""(?m)^[ \t]*omit_drivers\+?=("[^"]*"|'[^']*'|\S*)""")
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
        argv = [hostrun.resolve_tool(env, "lsinitrd"), *args]
        # After a build, its own line covers the look at the new image
        env.progress(_("Reading the boot images; this can take a minute."), first=True)
        return env.runner.run(argv, check=False)
    except (hostrun.ToolMissing, hostrun.CommandError, OSError) as e:
        log.info("lsinitrd %s: %s", " ".join(args), e)
        return None


def _image_text(env, image, pattern):
    """The files in ``image`` that match a pattern of cpio, joined; None when it is unreadable"""
    result = _lsinitrd(env, "-f", pattern, image)
    if result is None or result.returncode != 0:
        return None
    return result.stdout


def image_file(env, image, path):
    """
    The text of ``path`` in the initramfs image ``image``: "" when the
    image does not have that file, None when lsinitrd cannot read the image
    """
    return _image_text(env, image, _PATTERN_RE.sub(r"\\\g<0>", path))


def image_listing(env, image):
    """The lines that lsinitrd prints about ``image``, or None when it cannot read it"""
    result = _lsinitrd(env, image)
    if result is None or result.returncode != 0:
        return None
    return result.stdout.splitlines()


def _listed_modules(lines):
    """The names of the kernel modules in a listing, with "_" for "-" """
    found = (_MODULE_FILE_RE.search(line) for line in lines)
    return {_module_name(match.group(1)) for match in found if match}


def _listed_files(lines):
    """
    ({path: size} of the files, {path: target} of the links) in a listing.
    The size is None for a hard link of which cpio has the text with a later
    name only: it lists such a file as empty and prints nothing for it.
    """
    files, links = {}, {}
    for match in filter(None, map(_LISTED_RE.fullmatch, lines)):
        kind, count, size, path = match.groups()
        if kind == "l":
            path, _arrow, target = path.partition(" -> ")
            links["/" + path] = target
        else:
            files["/" + path] = None if count != "1" and size == "0" else int(size)
    return files, links


def _followed(links, path):
    """Where ``path`` leads with the ``links`` of a listing, or None for a loop"""
    found, left = [], path.split("/")[::-1]
    for _step in range(1000):
        if not left:
            return "/" + "/".join(found)
        part = left.pop()
        if part in ("", "."):
            continue
        if part == "..":
            found = found[:-1]
            continue
        target = links.get("/".join(["", *found, part]))
        if target is None:
            found.append(part)
        else:
            found = [] if target.startswith("/") else found
            left += target.split("/")[::-1]
    return None


def _module_name(name):
    return name.replace("-", "_")


def _needed_modules(hostfs, kver):
    """
    The modules without which vfio-pci does not load on the kernel ``kver``:
    what depmod found, which does not count those built into the kernel
    """
    for line in (hostfs.read_text("/lib/modules/%s/modules.dep" % kver) or "").splitlines():
        path, _sep, others = line.partition(":")
        if _listed_modules([path]) == {_VFIO_MODULE}:
            return _listed_modules(others.split())
    return {"vfio", "vfio_pci_core"} - _builtin_modules(hostfs, [kver])


def _missing_modules(hostfs, lines):
    """Those of vfio-pci and _needed_modules() that the listing of an image does not have"""
    kvers = {match.group(1) for match in map(_MODULE_DIR_RE.search, lines) if match}
    needed = {_VFIO_MODULE}
    for kver in filter(hostinspect.valid_kver, kvers):
        needed |= _needed_modules(hostfs, kver)
    return needed - _listed_modules(lines)


def _left_out(hostfs, modules):
    """
    {path: words} for the omit_drivers lines in the configuration of dracut
    that keep one of ``modules`` out of every image
    """
    found = _config_files(DRACUT_DIRS, hostfs.listdir)
    left_out = {}
    for path in [DRACUT_FILE, *(found[name] for name in sorted(found))]:
        for value in _OMIT_DRIVERS_RE.findall(config_text(hostfs, path) or ""):
            for word in value.strip("\"'").replace("\\\n", "").split():
                if any(_omits(word, each) for each in modules):
                    left_out.setdefault(path, {})[word] = True
    return {path: list(words) for path, words in left_out.items()}


def _omits(word, module):
    """dracut takes every word of omit_drivers as a regular expression"""
    try:
        return re.fullmatch(_module_name(word), module) is not None
    except re.error:
        return False


def _left_out_text(left_out):
    """Which files are the reason in _left_out(), as sentences"""
    text = _("%(path)s tells dracut to leave out %(words)s.")
    names = [{"path": path, "words": _joined(words)} for path, words in left_out.items()]
    return " ".join(text % each for each in names)


def _left_out_advice(left_out):
    """What to do about it before the images are built, as sentences"""
    text = _("First remove %(words)s from the omit_drivers line in %(path)s.")
    return [text % {"path": path, "words": _joined(words)} for path, words in left_out.items()]


class ImageFacts:
    """
    What lsinitrd reads in an initramfs image: the text of its copies of
    MODPROBE_CONF and FORCE_DRIVERS_CONF, "" for a file it does not have,
    the names of its modules, and the OtherSettings in the other modprobe
    files that dracut copied into it. The first three are None for an
    unreadable image. missing: the modules without which vfio-pci cannot
    start from the image, and in left_out what _left_out() says of them.
    """

    __slots__ = ("config", "force_drivers", "modules", "settings", "missing", "left_out")

    def __init__(self, config, force_drivers, modules, settings=(), missing=(), left_out=None):
        self.config = config
        self.force_drivers = force_drivers
        self.modules = modules
        self.settings = list(settings)
        self.missing = sorted(missing)
        self.left_out = left_out or {}

    def __repr__(self):
        return "<ImageFacts config=%r force_drivers=%r>" % (self.config, self.force_drivers)

    @property
    def readable(self):
        return None not in (self.config, self.force_drivers, self.modules)

    @property
    def forces_vfio(self):
        """True when the image loads vfio-pci before any other driver"""
        return FORCE_DRIVERS_LINE in (self.force_drivers or "").splitlines()

    @property
    def keeps_display(self):
        """
        True when the image has the host's graphics driver, which then takes
        the GPU's display function before the files in /etc count
        """
        return bool(self.modules & _HOST_DRM_MODULES)

    @property
    def lacks_vfio(self):
        """
        True when vfio-pci starts from the root file system, with the files
        in /etc: one that the image loads keeps the ids that it got there
        """
        return _VFIO_MODULE not in self.modules

    @property
    def replacing(self):
        """The settings because of which vfio-pci takes other devices than ``config`` names"""
        own = _config_ids(self.config or "")
        return [each for each in self.settings if each.replaces and set(each.ids or ()) != own]

    def takes(self, ids):
        """True when the image can give vfio-pci one of the devices ``ids``"""
        named = (each.ids is None or ids & set(each.ids) for each in self.settings)
        return bool(self.config) or any(named)


def image_facts(env, image):
    """The ImageFacts of ``image``; without root every image is unreadable"""
    config = image_file(env, image, MODPROBE_CONF)
    drivers = None if config is None else image_file(env, image, FORCE_DRIVERS_CONF)
    lines = None if drivers is None else image_listing(env, image)
    settings = None if lines is None else _image_settings(env, image, lines, config)
    if settings is None:
        return ImageFacts(None, None, None)
    missing = _missing_modules(env.hostfs, lines)
    left_out = _left_out(env.hostfs, missing)
    return ImageFacts(config, drivers, _listed_modules(lines), settings, missing, left_out)


def image_problems(facts, image, config_sha256):
    """
    Why ``image`` does not do what the configuration says, as translated
    sentences: it must hold the MODPROBE_CONF with this hash, nothing that
    counts instead of it, and load vfio-pci first, with every module that
    vfio-pci needs. With ``config_sha256`` None it must not hold any; the
    user's own settings are no problem then.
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
    if facts.config and facts.replacing:
        text = _("%(image)s holds another setting of vfio-pci that replaces blueVM's: %(places)s.")
        problems.append(text % dict(names, places=_places(facts.replacing)))
    if not facts.forces_vfio:
        problems.append(_("%(image)s does not load vfio-pci before the other drivers.") % names)
    if facts.lacks_vfio:
        problems.append(_("%(image)s does not hold the module vfio-pci.") % names)
    elif facts.missing:
        text = _("%(image)s lacks modules that vfio-pci needs: %(modules)s.")
        problems.append(text % dict(names, modules=", ".join(facts.missing)))
    if facts.left_out:
        problems.append(_left_out_text(facts.left_out))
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


def _dracut_command(kernel):
    """The command that builds the image of ``kernel`` again by hand"""
    return "sudo dracut --force %s %s" % (shlex.quote(kernel.image), shlex.quote(kernel.kver))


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


def _read_only_refusal():
    text = _("/boot is mounted read-only, so the boot images cannot be changed.")
    return Refusal("boot-read-only", text, read_only_advice())


def _room_advice(path, lacking, spare=(), then=None):
    """
    How to make room for ``lacking`` more bytes in the file system of
    ``path``. ``spare`` are the versions of kernels that can go.
    """
    mib = math.ceil(lacking / _MIB)
    size = "%d MiB" % mib if mib < 1024 else "%.1f GiB" % (math.ceil(mib / 102.4) / 10)
    if path != "/boot":
        text = _("Free some space on the disk that holds %(path)s: %(size)s more is needed.")
    elif spare:
        text = _("Remove an old kernel with 'sudo dnf remove kernel-core-%(kver)s'.")
    else:
        text = _("Free some space in %(path)s: %(size)s more is needed.")
    names = {"path": path, "size": size, "kver": next(iter(spare), None)}
    return "%s %s" % (text % names, then or _("Then run the command again."))


def _space_refusal(message, path, free, need, reserve=0, spare=(), then=None):
    """The Refusal for ``need`` bytes that do not fit or that leave less than ``reserve`` free"""
    names = {"free": free, "need": need, "reserve": reserve}
    names = {name: _size_text(size) for name, size in names.items()}
    advice = _room_advice(path, need + reserve - free, spare, then)
    return Refusal("disk-space", message % dict(names, path=path), advice)


def _spare_kernels(hostfs, kernels, running):
    """
    The versions of the installed ``kernels`` that can be removed, the oldest
    first: neither the newest nor the running one, nor the one that a rescue
    entry needs to start, nor one whose package has another name
    """
    if running is None:
        return []
    used = {each.kver for each in hostinspect.rescue_entries(hostfs, None) if each.starts}
    found = [each.kver for each in reversed(kernels[1:]) if each.kver not in used | {running}]
    return [kver for kver in found if _FEDORA_KVER_RE.fullmatch(kver)]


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


# Where an OtherSetting is: a line in a file, an argument of this start of
# the computer, which stays until the next one, or one of a later start
IN_FILE = "file"
AT_START = "start"
IN_ENTRY = "entry"


class OtherSetting:
    """
    A setting that blueVM did not make and that tells vfio-pci which
    devices to take. The module uses only the last ids= that it gets, so
    one such setting can replace blueVM's. It can also have been without
    effect for years, because nothing loaded vfio-pci, until early binding
    loads it: a setting for the disk controller then stops the start of the
    computer.

    place: where it is, translated. text: the line or the argument.
    ids: the devices it names, as "10de:2482", or None for a command that
    runs instead of the module, which can bind any device. replaces: True
    when modprobe uses it instead of the ids in MODPROBE_CONF.
    source: IN_FILE, AT_START or IN_ENTRY.
    """

    __slots__ = ("place", "text", "ids", "replaces", "source")

    def __init__(self, place, text, ids, replaces, source=IN_FILE):
        self.place = place
        self.text = text
        self.ids = ids
        self.replaces = replaces
        self.source = source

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


def _config_ids(text):
    """The devices that the vfio-pci lines of a modprobe configuration file name, as a set"""
    return {each for _number, _line, ids in vfio_lines(text) for each in ids or ()}


def _config_files(directories, listdir):
    """
    {name: path} of the .conf files in ``directories``, of two with one name
    the first. ``listdir`` returns the names in a directory.
    """
    found = {}
    for directory in directories:
        for name in listdir(directory):
            if name.endswith(".conf") and not name.startswith(".") and len(name) > 5:
                found.setdefault(name, directory + "/" + name)
    return found


def _modprobe_files(listdir):
    """The configuration files that modprobe uses, in its order, without MODPROBE_CONF"""
    found = _config_files(MODPROBE_DIRS, listdir)
    found.pop(os.path.basename(MODPROBE_CONF), None)
    return [found[name] for name in sorted(found)]


def _file_settings(path, text):
    """The OtherSettings in ``text``, the modprobe configuration file ``path``"""
    settings = []
    for number, line, ids in vfio_lines(text):
        place = _("%(path)s, line %(number)d") % {"path": path, "number": number}
        replaces = ids is None or os.path.basename(path) > os.path.basename(MODPROBE_CONF)
        settings.append(OtherSetting(place, line.strip(), ids, replaces))
    return settings


def _image_settings(env, image, lines, config):
    """
    The OtherSettings in the modprobe files that dracut copied into
    ``image``, None when one of them cannot be read. ``lines`` is the
    listing of the image and ``config`` its copy of MODPROBE_CONF.
    """
    files, links = _listed_files(lines)
    names = {}
    for path in [*files, *links]:
        directory, name = os.path.split(path)
        names.setdefault(directory, []).append(name)
    paths = _modprobe_files(lambda directory: names.get(directory, ()))
    # Each call unpacks the whole image, and Fedora has a dozen of these
    # files. So one call reads all of them, and as long as only blueVM's
    # own mentions vfio-pci, it does not matter which text is whose.
    joined = _image_text(env, image, _ALL_MODPROBE_CONF)
    if joined is None:
        return None
    sizes = [
        size or 0 for path, size in files.items() if fnmatch.fnmatchcase(path, _ALL_MODPROBE_CONF)
    ]
    if (joined or config) and not sizes:
        log.info("lsinitrd lists none of the files that it prints from %s", image)
        return None
    whole = len(joined.encode("utf-8")) == sum(sizes) and not any(path in links for path in paths)
    if whole and _mentions(joined) == _mentions(config):
        return []
    settings = []
    for path in paths:
        target = _followed(links, path)
        if files.get(target, 0) == 0:
            # Empty, or a link to nothing or to /dev/null
            continue
        text = image_file(env, image, target)
        if not text:
            log.info("lsinitrd lists %s in %s but does not print it", target, image)
            return None
        settings += _file_settings(path, text)
    return settings


def _mentions(text):
    """How often ``text`` names vfio, without the backslashes that kmod drops"""
    return text.replace("\\\n", "").replace("\\", "").count("vfio")


def config_text(hostfs, path):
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
    for path in _modprobe_files(hostfs.listdir):
        text = config_text(hostfs, path)
        if text is None:
            unreadable.append(path)
        else:
            settings += _file_settings(path, text)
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
        source = AT_START if place == "/proc/cmdline" else IN_ENTRY
        for arg, ids in _ids_arguments(args, _VFIO_MODULE + "."):
            settings.append(OtherSetting(place, arg, ids, True, source))
    return settings, unreadable


def _taken_devices(settings, devices, inventory):
    """
    (addresses, storage): the PCI functions that ``settings`` would give to
    vfio-pci, and those among them that hold file systems of this host
    """
    wanted = {each for setting in settings for each in setting.ids or ()}
    taken = sorted(
        str(address)
        for address, info in devices.items()
        if None not in (info.vendor_id, info.product_id)
        and "%04x:%04x" % (info.vendor_id, info.product_id) in wanted
    )
    return taken, [address for address in taken if address in inventory.storage_pci]


def _places(settings):
    """Every one of ``settings`` with its place, for a sentence"""
    return "; ".join(
        '%s: "%s"' % (setting.place, printable(setting.text)[:200]) for setting in settings
    )


def _storage_text(storage):
    text = _("%(devices)s holds file systems of this computer, so it might not start any more.")
    return text % {"devices": ", ".join(storage)}


def _settings_text(settings, devices, inventory):
    """What is wrong with other settings of vfio-pci, for people"""
    text = _(
        "Something else already tells vfio-pci which devices to take: %(places)s. With early "
        "binding, vfio-pci takes such devices from this computer at the next start, and they can "
        "replace the ones that blueVM names."
    ) % {"places": _places(settings)}
    taken, storage = _taken_devices(settings, devices, inventory)
    if storage:
        text += " " + _storage_text(storage)
    elif taken:
        text += " " + _("Here that would be %(devices)s.") % {"devices": ", ".join(taken)}
    return text


def _unreadable_text(paths):
    text = _("These files could not be read, and they can hold ids for vfio-pci: %s")
    return text % ", ".join(paths)


def _restart_first(settings, configured):
    """
    What has to come after ``settings`` were removed and before setup-vfio,
    as sentences: only a restart takes an argument of this start away. But
    dracut can have copied the lines of a file into an image. While early
    binding is set up (``configured``), a start with that image can take a
    disk controller, so such a restart needs images without both.
    """
    sources = {setting.source for setting in settings}
    if AT_START not in sources:
        return []
    if configured and IN_FILE in sources:
        return [_("Run 'sudo bluevm-host remove-vfio' and restart the computer.")]
    return [_("Restart the computer.")]


def _settings_advice(settings, configured, then=None):
    """How to get rid of ``settings``; ``then`` is a sentence about the command that follows"""
    sentences = [_("Remove these lines, or these arguments from the kernel command line.")]
    sentences += _restart_first(settings, configured)
    return " ".join(sentences + ([then] if then else []))


def _unreadable_advice(then=None):
    text = _("Look at these files: repair or move away what blueVM cannot read.")
    return "%s %s" % (text, then) if then else text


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

# What an undo does with an image. One that stays is not the earlier one.
_KEEP = "done"
_STAY = "stay"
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
    around the change, None without that file. ``after_restart`` holds the
    restart_lines() of an apply, which are not recorded.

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
        after_restart=(),
    ):
        super().__init__()
        if purpose not in (CONFIGURE, REGENERATE):
            raise ValueError("Unknown purpose: %s" % purpose)
        self.purpose = purpose
        self.config_created = bool(config_created)
        self.before_sha256 = before_sha256
        self.after_sha256 = after_sha256
        self.after_restart = list(after_restart)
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
        # True when the computer was started with the files of a change that
        # stopped before this step
        self._in_effect = False
        # The result of _plain_kernels()
        self._fallbacks = None
        # True when the undo of a remove-vfio brings early binding back
        self._binds_again = None
        # Seconds spent waiting for other builders
        self._waited = 0
        # True when an undo has said what to do about a full or read-only disk
        self._advised = False
        # (image, its sha256, that of the configuration) of images that agree
        self._checked = set()
        # Which dracut run comes next, and of how many
        self._build_number = (1, 1)

    @property
    def target(self):
        return "/boot"

    @property
    def restart_required(self):
        """
        False for an undo that only takes configuration files back, because
        the change stopped before this step, and neither did anybody build
        an image since nor did the computer start with these files
        """
        built = [each for each in self.kernels if self._is_added(each)]
        return self.others is not None or bool(built or self._later or self._in_effect)

    def change(self):
        raise NotImplementedError("The planner makes one Change per kernel")

    def is_started(self):
        """
        Also when the snapshot failed, because somebody can have built the
        very images that it looked at, and after a crash when only a
        configuration file was changed: a kernel that was installed since
        has an image from that file. In the run that writes the files
        nobody has the time for that before the snapshot.
        """
        return (
            super().is_started()
            or self.others is not None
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
        env.progress(
            _(
                "Another program is working on the boot files. Waiting until it has finished, at "
                "most five minutes."
            ),
            once=True,
        )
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

    def _created(self):
        """When the transaction was made, in seconds since the epoch"""
        created = datetime.datetime.strptime(self.transaction.created, "%Y-%m-%dT%H:%M:%SZ")
        return created.replace(tzinfo=datetime.timezone.utc).timestamp()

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

    def _again(self):
        text = _("Then run 'sudo bluevm-host rollback %(txid)s' again.")
        return text % {"txid": self.transaction.txid}

    def _other_settings(self, env):
        """
        The refusal "foreign-vfio-ids" once more, for a setting that
        appeared after the plan was made: no image may be built with it.
        The advice is that of a rollback.
        """
        settings, unreadable = other_settings(env, hostinspect.boot_snapshot(env).entries)
        again = self._again()
        refusals = []
        if settings:
            devices = hostinspect.pci_devices(env.hostfs)
            text = _settings_text(settings, devices, qemuhook.host_inventory(env.hostfs))
            advice = _settings_advice(settings, False, again)
            refusals.append(Refusal("drift", text, advice))
        if unreadable:
            text = _unreadable_text(unreadable)
            refusals.append(Refusal("drift", text, _unreadable_advice(again)))
        return refusals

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
            raise StepFailed(txn.busy_refusal(busy).message)
        self._sweep(env)
        waiting = [kernel for kernel in self.kernels if kernel.status != SKIPPED]
        for number, kernel in enumerate(waiting, 1):
            self._build_number = (number, len(waiting))
            env.check_cancel()
            if not self._image_state(env, kernel.image).same_as(kernel.before):
                raise StepFailed(self._changed_text(kernel.image))
            kernel.status = APPLYING
            kernel.after = self._build(env, kernel, self.after_sha256, self.transaction.save)
            kernel.building = False
            kernel.status = APPLIED
            self.transaction.save()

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

    def _announce_build(self, env, kernel):
        """Say what the next minutes bring, and what a signal does in them"""
        env.cancel_note = _(
            "Waiting for dracut to finish, then the boot images are restored. Please wait."
        )
        number, count = self._build_number
        text = _(
            "Building the boot image for %(kver)s. This can take several minutes. Do not switch "
            "the computer off."
        )
        if count > 1:
            text = _(
                "Building the boot image for %(kver)s (%(number)d of %(count)d). This can take "
                "several minutes. Do not switch the computer off."
            )
        env.progress(text % {"kver": kernel.kver, "number": number, "count": count})
        if env.cancel:
            # The signal came before dracut, which starts all the same
            env.progress(env.cancel_note, once=True)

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
        self._announce_build(env, kernel)
        try:
            result = env.runner.run([dracut, "--force", kernel.image, kernel.kver], mutating=True)
        except hostrun.CommandError as e:
            kernel.output = _one_line(_dracut_output(e.result.stderr)) or None
            raise StepFailed(self._dracut_failure(kernel, e)) from e
        finally:
            env.cancel_note = None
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
            needed = _needed_modules(env.hostfs, kernel.kver)
            advice = _left_out_advice(_left_out(env.hostfs, needed))
            if advice:
                problems += [*advice, _("Then run the command again.")]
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

    def _dracut_failure(self, kernel, error):
        result = error.result
        names = {"image": kernel.image, "status": result.returncode}
        timeout = isinstance(error, hostrun.CommandTimeout)
        if result.returncode < 0 and not timeout:
            names["signal"] = hostrun.signal_name(-result.returncode)
            text = _("dracut could not build %(image)s: it was ended by the signal %(signal)s.")
            return " ".join([text % names, self._dracut_said(kernel)]).strip()
        if timeout or kernel.output:
            # dracut can write a hundred lines when a disk is full
            said = [result.argv, result.returncode, "", kernel.output or "", result.duration]
            names["error"] = type(error)(hostrun.CommandResult(*said))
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
        others = self._other_settings(env) if self.purpose == CONFIGURE else []
        problems = [refusal.message for refusal in others]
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
        such once it fits the restored files. One of _plain_kernels() is not
        built again as long as there is an image without early binding: it
        stays, or the backup comes back.
        """
        if not hostinspect.kernel_present(env.hostfs, kernel.kver):
            return GONE
        state = self._image_state(env, kernel.image)
        if self._same_content(state, kernel.before):
            return _KEEP
        ours = kernel.building or self._same_content(state, kernel.after)
        if kernel.before is None or kernel.regenerate:
            ours = False
        if ours and not kernel.before.exists:
            return _REMOVE
        good = self._good_backup(env, self.transaction.txdir, kernel)
        replaced = kernel.backup is not None and (ours or not state.exists)
        if replaced and good:
            return _RESTORE
        if kernel.kver in self._plain_kernels():
            if self._is_plain(env, kernel.image):
                return _STAY
            if good:
                return _RESTORE
        # Without a good backup the restore fails and says so
        return _RESTORE if replaced and not self._agrees(env, kernel.image) else _REBUILD

    def _plain_kernels(self):
        """
        The versions that may have an image without early binding although
        it is set up once the undo is done: the fallback of this change,
        and that of the setup-vfio before it
        """
        if self.before_sha256 is None:
            return set()
        if self._fallbacks is None:
            record, store = self.transaction.record, self.transaction.store
            earlier = [each for each in store.records() if each["txid"] != record["txid"]]
            found = (record, _applied_setup(earlier) or {})
            self._fallbacks = {each.get("fallback") for each in found} - {None, RESCUE}
        return self._fallbacks

    @staticmethod
    def _is_plain(env, image):
        """True when lsinitrd shows that ``image`` gives no device to vfio-pci"""
        facts = image_facts(env, image)
        named = any(setting.ids is None or setting.ids for setting in facts.settings)
        return facts.readable and not facts.config and not named

    def _forced_before(self, env):
        """True when DRACUT_CONF is there once the files are restored, also before they are"""
        for step in self.transaction.steps:
            if step.target == DRACUT_CONF and step.before is not None:
                return step.before.exists
        return env.writer.state(DRACUT_CONF).exists

    def _agrees(self, env, image):
        """True when dracut would build ``image`` from the restored files as it is now"""
        facts = image_facts(env, image)
        if facts.left_out:
            # Built once more it would lack the same modules
            facts.missing, facts.left_out = [], {}
        # Without the ids it does not matter what loads vfio-pci first: a
        # dracut file of the user can do that too
        if self.before_sha256 is None or self._forced_before(env):
            return not image_problems(facts, image, self.before_sha256)
        return (
            facts.readable
            and _sha256(facts.config) == self.before_sha256
            and not facts.replacing
            and not facts.forces_vfio
        )

    @staticmethod
    def _is_added(kernel):
        """True for a kernel that an undo has found with _added()"""
        return kernel.before is None and kernel.status != PENDING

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
        old = (self.others or {}).get(kernel.kver)
        if old is not None and env.writer.state(kernel.image).sha256 == old:
            return True
        untouched = waiting and not self._built_since(env, kernel.image)
        if untouched and not self.from_record:
            # The snapshot stopped before it came to this image
            return True
        config = image_file(env, kernel.image, MODPROBE_CONF)
        if self.before_sha256 is None:
            return None if config is None else not config
        if untouched and config == "":
            # It can be the image that has no early binding on purpose
            return True
        if kernel.kver in self._plain_kernels() and self._is_plain(env, kernel.image):
            return True
        if config and _sha256(config) == self.before_sha256:
            facts = image_facts(env, kernel.image)
            return not facts.replacing if facts.readable else None
        return None if config is None else False

    def _built_since(self, env, image):
        """True when somebody may have written ``image`` after the transaction was made"""
        try:
            return env.hostfs.lstat(image).st_mtime >= self._created()
        except OSError as e:
            log.info("%s: %s", image, e)
            return True

    def drift(self, env):
        """
        Only what an undo cannot replace: an image that another program
        built since is built again. When the undo leaves early binding in
        place, no other setting of vfio-pci may have appeared. Without
        /boot every kernel of the record would count as removed. And the
        images have to fit: the undo would take the configuration files
        back all the same.
        """
        if not hostinspect.installed_kernels(env.hostfs):
            text = _("No installed kernel was found. If /boot is not mounted, mount it first.")
            advice = _("Mount /boot, then run 'sudo bluevm-host rollback %(txid)s' again.")
            return [Refusal("drift", text, advice % {"txid": self.transaction.txid})]
        problems = self._other_settings(env) if self.before_sha256 is not None else []
        for kernel in self.kernels:
            if kernel.before is None:
                continue
            try:
                self._image_state(env, kernel.image)
            except (HostWriteError, StepFailed) as e:
                problems.append(str(e))
        # These two decide whether the undo needs a restart
        self._later = self._added(env)[0]
        btime = hostinspect.boot_time(env.hostfs)
        started = btime is None or btime >= self._created()
        self._in_effect = self.config_created and started
        return problems or self._obstacles(env)

    def _writes(self, env):
        """
        What the undo writes below /boot, in its order, as pairs: the bytes
        that must be free for it, and those that it frees afterwards. And
        the sizes of the images that dracut builds.
        """

        def size(path):
            try:
                return env.hostfs.lstat(path).st_size
            except OSError:
                return 0

        writes, queued = [], self._queued_after(env) + self._later
        for kernel in reversed(self.kernels):
            if kernel.before is None:
                continue
            removed = _half_copied(env.hostfs, kernel.image)
            if kernel.building and find_leftover(env, kernel.image) is not None:
                removed.append(kernel.image + ".tmp")
            action = self._undo_action(env, kernel)
            if action == _REMOVE:
                removed.append(kernel.image)
            writes += [(0, size(path)) for path in removed]
            if action == _RESTORE:
                writes.append((kernel.before.size or 0, size(kernel.image)))
            elif action == _REBUILD:
                queued.append(kernel)
        images = [each.image for each in queued if not self._agrees(env, each.image)]
        # Nobody knows how large an image will be. The present one says it best.
        largest = max(map(size, self._images(env)), default=0)
        built = [size(image) or largest for image in images]
        return writes + [(new, size(image)) for new, image in zip(built, images)], built

    def _obstacles(self, env):
        """Why the images cannot be put back now, as Refusals: a read-only /boot or a full disk"""
        writes, built = self._writes(env)
        if writes and boot_read_only(env.hostfs):
            return [_read_only_refusal()]
        need = gained = 0
        for new, freed in writes:
            need = max(need, new - gained)
            gained += freed - new
        boot, tmp = DiskSpace(env, "/boot"), DiskSpace(env, "/var/tmp", "/var")
        refusals = []
        # An undo is not refused on a guess, and it can take the reserve of root
        if boot.free is not None and boot.free + boot.reserved < need:
            message = _("%(path)s has %(free)s free, but putting the images back needs %(need)s.")
            sizes = (boot.free + boot.reserved, need)
            names = {"spare": self._spare(env), "then": self._again()}
            refusals.append(_space_refusal(message, boot.path, *sizes, **names))
        need = math.ceil(max(built, default=0) * _TMP_FACTOR)
        if tmp.free is not None and tmp.free < need:
            message = _("%(path)s has %(free)s free, but dracut needs %(need)s there.")
            refusal = _space_refusal(message, tmp.path, tmp.free, need, then=self._again())
            refusals.append(refusal)
        return refusals

    def _spare(self, env):
        """The _spare_kernels() that are no way to start without early binding either"""
        kept = self._plain_kernels() | {self.transaction.record.get("fallback")}
        kernels = hostinspect.installed_kernels(env.hostfs)
        found = _spare_kernels(env.hostfs, kernels, running_kernel(env.hostfs))
        return [kver for kver in found if kver not in kept]

    def _undo_failed(self, env, problems, errors):
        """
        The StepFailed for the texts ``problems``. When a read-only or a full
        file system is behind one of the ``errors``, it says once what to do
        about that.
        """
        causes = {room_error(error) for error in errors} - {None}
        # A /boot that stays frozen stops every image with the same text
        problems = list(dict.fromkeys(problems))
        if causes and not self._advised:
            self._advised = True
            ended = [text if text.endswith(".") else text + "." for text in problems]
            problems = ended + self._remedy(env, errno.EROFS in causes)
        return StepFailed(" ".join(problems))

    def _remedy(self, env, read_only):
        """
        What to do about a full, or with ``read_only`` a read-only file
        system, and how the computer starts until then, as sentences
        """
        option = boot_read_only(env.hostfs)
        if read_only or option:
            sentences = [read_only_advice(self.transaction.txid)]
        else:
            try:
                # The next run finds the others
                sentences = [refusal.advice for refusal in self._obstacles(env)][:1]
            except Exception as e:
                log.info("The missing space is not known: %s", e)
                sentences = []
        if not sentences:
            sentences = [_("Free some space in /boot and /var/tmp."), self._again()]
        # After an error of its file system /boot can be damaged
        if option != "emergency_ro" and self._still_bound(env):
            sentences.append(
                _("The computer still starts; the GPU stays on vfio-pci until this is finished.")
            )
        return sentences

    def _still_bound(self, env):
        """
        True when the rollback of a setup-vfio has changed no image yet: the
        next start is like this one, with the GPU on vfio-pci
        """
        if self.purpose != CONFIGURE or self.before_sha256 is not None:
            return False
        if self.transaction.record["state"] != "rolling-back":
            return False
        if not all(each.image_exists for each in hostinspect.installed_kernels(env.hostfs)):
            return False
        for kernel in self.kernels:
            wanted = kernel.before if kernel.status == SKIPPED else kernel.after
            if hostinspect.kernel_present(env.hostfs, kernel.kver):
                if not self._same_content(env.writer.state(kernel.image), wanted):
                    return False
        gpus = _nvidia_gpus(detect.gpus_from_devices(hostinspect.pci_devices(env.hostfs)))
        states = (
            hostinspect.function_state(env.hostfs, address)
            for gpu in gpus
            for address in gpu.passthrough_addresses
        )
        return any(state is not None and state.driver == VFIO_DRIVER for state in states)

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
        if action == _STAY:
            text = _("Keep %(image)s: it has no early binding and stays the fallback") % names
            return self._line(kernel, "ensure", _STAY, text)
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
        notes = []
        if self.purpose == CONFIGURE and self.restart_required:
            text = _("The configuration files stay.") + " " + _open_driver_note()
            notes += host_driver_notes() if self.config_created else [text]
        if self.purpose == REGENERATE and self.restart_required:
            notes.append(self._removal_undone_note(env))
        plain = self._plain_kernels()
        built = {each.kver for each in self._queued_after(env) + self._later}
        for kernel in self.kernels:
            if kernel.kver in plain and kernel.before is not None:
                if self._undo_action(env, kernel) == _REBUILD:
                    built.add(kernel.kver)
        text = _("%(kver)s is no fallback any more: its image gets early binding too.")
        return notes + [text % {"kver": kver} for kver in sorted(plain & built)]

    def _earlier_images(self, env):
        """The paths where the images from before the change are, for those that come back"""
        for kernel in self.kernels:
            action = self._undo_action(env, kernel)
            if action == _KEEP:
                yield kernel.image
            elif action == _RESTORE:
                yield self.transaction.txdir + "/" + kernel.backup

    def _removal_undone_note(self, env):
        """
        The note for the undo of a remove-vfio. The configuration comes back
        with its file, or with an image that held it without the file. The
        preview looks: after the undo the backups are gone.
        """
        if self._binds_again is None:
            self._binds_again = self.before_sha256 is not None or any(
                image_file(env, image, MODPROBE_CONF) for image in self._earlier_images(env)
            )
        return _bound_again_note() if self._binds_again else _open_driver_note()

    def undo(self, env, txdir):
        self._waited = 0
        self._advised = False
        # What still runs can make the image of a kernel that is new here
        busy = not self._wait_for_builders(env)
        problems, errors = self._find_added(env), []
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
                    errors.append(e)
            self._save_progress()
        if busy:
            problems.append(self._busy_text())
        else:
            self._clear_leftovers(env)
        if problems:
            raise self._undo_failed(env, problems, errors)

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
        touched = self._touched(kernel)
        if touched:
            self._settle(env)
        if kernel.building:
            # That call has ended, and no other builder runs. First of all:
            # the record must say "building" as long as the file is there.
            self._remove_leftover(env, kernel.image)
        action = self._undo_action(env, kernel)
        env.writer.remove_temp_files(kernel.image)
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

    def _settle(self, env):
        """
        Before a backup is copied back: a dracut call or an undo that was cut
        short can have replaced an image without the freeze that follows, and
        the copy may not get the blocks in which GRUB still looks for it
        """
        env.writer.settle(self.target)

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
        env.progress(_("Restoring the boot image of %(kver)s.") % {"kver": kernel.kver})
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
        since = self._created() - LEFTOVER_AGE_SECONDS
        images = {kernel.image for kernel in self.kernels}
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
        problems, errors = [], []
        for number, kernel in enumerate(queued, 1):
            self._build_number = (number, len(queued))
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
                    errors.append(e)
            self._save_progress()
        if problems:
            raise self._undo_failed(env, problems, errors)

    def _regenerate(self, env, txdir, kernel):
        """Build the image of a queued kernel from the restored configuration files"""
        status = UNDONE
        if not hostinspect.kernel_present(env.hostfs, kernel.kver):
            status = GONE
        elif not self._agrees(env, kernel.image):
            env.writer.remove_temp_files(kernel.image)
            others = self._other_settings(env) if self.before_sha256 is not None else []
            if others:
                texts = ["%s %s" % (refusal.message, refusal.advice) for refusal in others]
                raise StepFailed(" ".join(texts))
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
        self._settle(env)
        self._remove_leftover(env, kernel.image)
        kernel.building = False
        if not env.writer.state(kernel.image).exists and self._good_backup(env, txdir, kernel):
            self._restore(env, txdir, kernel)

    def verify_undone(self, env):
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
        rolled_back = self.transaction.record["state"] == "rolling-back"
        if rolled_back and self.before_sha256 is None and not problems:
            found = _bound_rescue(env)
            self.messages += _bound_rescue_notes(found[0]) if found is not None else []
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
        commands = thaw_commands(env) + [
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
                commands.append(_dracut_command(kernel))
        for each in self._queued_after(env) + self._added_or_unreadable(env):
            commands.append(_dracut_command(each))
        return commands + _dracut_directories(env)

    def _added_or_unreadable(self, env):
        added, unreadable = self._added(env)
        return added + unreadable

    def _manual_kernel(self, env, txdir, kernel):
        action = self._undo_action(env, kernel)
        image = shlex.quote(kernel.image)
        if action in (GONE, _KEEP, _STAY):
            return []
        if action == _REMOVE:
            return ["sudo rm -f " + image]
        if action == _RESTORE and self._good_backup(env, txdir, kernel):
            backup = shlex.quote(txdir + "/" + kernel.backup)
            return ["sudo cp -T %s %s && sudo restorecon %s" % (backup, image, image)]
        if action == _REBUILD and self._agrees(env, kernel.image):
            return []
        # Never a backup that is not the recorded image: the kernel might
        # not start with it
        return [_dracut_command(kernel)]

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

    def restart_lines(self, env):
        if self.purpose == REGENERATE and self.status == "undone":
            return [self._removal_undone_note(env)]
        if self.status != "applied":
            return []
        if not self.from_record:
            return self.after_restart
        config = None if self.purpose == REGENERATE else env.hostfs.read_text(MODPROBE_CONF)
        if config is None:
            # A later remove-vfio has given the GPU back
            return []
        boot = hostinspect.boot_snapshot(env)
        fallback = self.transaction.record.get("fallback")
        look = functools.partial(image_facts, env)
        return _recovery_lines(boot, _rescue_of(env, boot), fallback, _config_ids(config), look)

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
            "A VM made by hand with managed='yes' can still take the card from its host driver; "
            "'bluevm-host check' lists such VMs."
        ),
    ]


def _bound_again_note():
    """The note for the rollback of remove-vfio"""
    return _(
        "After the restart the GPU goes to vfio-pci again. To give it back to the host, run 'sudo "
        "bluevm-host remove-vfio' before you restart."
    )


def _open_driver_note():
    """The note for a rollback that does not decide which driver the GPU gets"""
    return _("After the restart, 'bluevm-host check' shows which driver the GPU has.")


def _fallback_title(boot, rescue, fallback, ids, look):
    """
    The title of the boot entry of ``fallback``, or None when it does not
    start or its image does not leave the GPU, with the ``ids``, to the host.
    ``look(image)`` returns the ImageFacts of an image, or None.
    """
    kernel = _KERNEL_PREFIX + fallback if fallback not in (None, RESCUE) else None
    if fallback == RESCUE and rescue is not None and rescue.starts:
        kernel = rescue.kernel
    titles = [entry.title for entry in boot.entries or () if kernel and entry.kernel == kernel]
    if not any(titles):
        return None
    facts = look(_image_of(kernel[len(_KERNEL_PREFIX) :]))
    if facts is None or not facts.readable or facts.takes(ids) or not facts.keeps_display:
        return None
    return printable(next(filter(None, titles)))


def _recovery_lines(boot, rescue, fallback, ids, look):
    """
    The way back when the desktop does not come up after setup-vfio, step by
    step; the arguments are those of _fallback_title()
    """
    title = _fallback_title(boot, rescue, fallback, ids, look)
    second = "2. " + escape_advice()
    if title is not None:
        second = _(
            '2. Choose "%(title)s"; with it Fedora drives the GPU itself, as before the change.'
        ) % {"title": title}
    return [
        _("If the desktop does not come up after the restart:"),
        bootargs.boot_menu_step(),
        second,
        _('3. After logging in, run "sudo bluevm-host remove-vfio" and restart.'),
    ]


##############
# Inspection #
##############


class ConfigFile:
    """
    One of CONFIG_PATHS as it is now. ``data`` is its content, None when it
    does not exist or cannot be read. ``problem`` says why blueVM may not
    touch it, else None. ``good_mode``: its mode and owner are right.
    ``denied``: this user may not read it.
    """

    __slots__ = ("path", "exists", "data", "problem", "good_mode", "denied")

    def __init__(self, path, exists=False, data=None, problem=None, good_mode=True, denied=False):
        self.path = path
        self.exists = exists
        self.data = data
        self.problem = problem
        self.good_mode = good_mode
        self.denied = denied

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
        return ConfigFile(path, True, None, problem, False, isinstance(e, PermissionError))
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


def _rescue_of(env, boot):
    """
    The RescueEntry that can be the way back, or None. Of several rescue
    kernels one that starts comes first: which one has a boot entry only
    root sees, and everybody must get the same plan.
    """

    def rank(each):
        return each.starts, each.image_exists, each.entry_id is not None

    return max(hostinspect.rescue_entries(env.hostfs, boot.entries), key=rank, default=None)


def _fallbacks(kernels, rescue, running):
    """
    What can start this host without early binding, the best first: RESCUE
    when that entry starts, then the kernels, the oldest first. The running
    one is not among them, because its boot entry is normally the default
    one, and a single kernel never is.
    """
    found = [RESCUE] if rescue is not None and rescue.starts else []
    if len(kernels) > 1:
        others = [each.kver for each in kernels if each.image_exists and each.kver != running]
        found += reversed(others)
    return found


def choose_fallback(kernels, rescue, running, recorded):
    """
    How this host can still boot without early binding afterwards: RESCUE,
    the version of the one kernel that keeps its image, or None. A kernel
    in ``recorded``, the earlier choice, stays when it can.
    """
    found = _fallbacks(kernels, rescue, running)
    if RESCUE not in found and recorded in found:
        return recorded
    return found[0] if found else None


def _rescue_image(rescue):
    return _image_of(rescue.kernel[len(_KERNEL_PREFIX) :])


def _fallback_image(fallback, rescue):
    """The image that ``fallback`` boots with"""
    return _rescue_image(rescue) if fallback == RESCUE else _image_of(fallback)


def _builtin_modules(hostfs, kvers):
    """The modules that are built into one of the kernels ``kvers``"""
    found = set()
    for kver in kvers:
        text = hostfs.read_text("/lib/modules/%s/modules.builtin" % kver) or ""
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
    """
    The free and total bytes of the file system of ``path``, and in
    ``reserved`` what root can use besides; all are None when not known
    """

    __slots__ = ("path", "free", "total", "reserved", "error")

    def __init__(self, env, *paths):
        self.path = next((path for path in paths if env.hostfs.isdir(path)), paths[-1])
        self.free = self.total = self.reserved = self.error = None
        try:
            space = hostrun.DiskFree(*env.disk_free(self.path))
            self.free, self.total, self.reserved = space
        except OSError as e:
            self.error = printable(e)


class VfioSnapshot:
    """
    What the planners of setup-vfio and remove-vfio know about the host.

    privileged, container (a Refusal or None), kernels, rescue, running,
    boot (a BootSnapshot), configs (the ConfigFile of each CONFIG_PATHS),
    missing (Refusals about tools and directories), busy (that of
    PackageManagers), leftovers with now, disk (boot, store and tmp as
    DiskSpace), read_only for /boot, and spare (the _spare_kernels()).
    unfinished: a setup-vfio or remove-vfio is open or invalid.
    recorded: the fallback of the last setup-vfio.
    images: {image: ImageFacts}, for root and only as far as a plan needs
    them.
    Only inspect_setup() fills the rest: devices, gpus, functions and
    drivers by address, connectors, group_count and remaps_interrupts of
    IOMMUState, settings and unreadable of other_settings(), and inventory.
    """

    def __init__(self, env):
        self.privileged = env.privileged
        self.container = txn.container_refusal(env)
        self.boot = hostinspect.boot_snapshot(env)
        self.kernels = self.boot.kernels
        self.rescue = _rescue_of(env, self.boot)
        self.running = running_kernel(env.hostfs)
        self.configs = [read_config(env, path) for path in CONFIG_PATHS]
        self.missing = _missing_tools(env)
        self.busy = hostinspect.package_managers(env).busy
        leftovers = (find_leftover(env, kernel.image) for kernel in self.kernels)
        self.leftovers = [found for found in leftovers if found is not None]
        self.now = env.clock()
        self.disk = (
            DiskSpace(env, "/boot"),
            DiskSpace(env, txn.STATE_DIR, "/var/lib"),
            DiskSpace(env, "/var/tmp", "/var"),
        )
        self.read_only = boot_read_only(env.hostfs) is not None
        self.spare = _spare_kernels(env.hostfs, self.kernels, self.running)
        self.unfinished = _unfinished(_entries(env)) is not None
        self.recorded = (_applied_setup(_journal(env)) or {}).get("fallback")
        self.images = {}
        self.devices = {}
        self.gpus = []
        self.functions = {}
        self.drivers = {}
        self.connectors = []
        self.group_count = 0
        self.remaps_interrupts = None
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
    """Why dracut and lsinitrd cannot do their work here, as Refusals"""
    refusals = []
    for tool in ("dracut", "lsinitrd"):
        try:
            hostrun.resolve_tool(env, tool)
        except hostrun.ToolMissing as e:
            advice = _("Install it with 'sudo dnf install dracut'.")
            refusals.append(Refusal("no-dracut", str(e), advice))
    for path in directories:
        if not env.hostfs.isdir(path):
            message = _("The directory %(path)s does not exist.") % {"path": path}
            advice = _("Create it with 'sudo mkdir %(path)s && sudo restorecon %(path)s'.")
            refusals.append(Refusal("no-dracut", message, advice % {"path": path}))
    return refusals


def inspect_setup(env, _args=None):
    """The VfioSnapshot for setup-vfio"""
    hostfs = env.hostfs
    snapshot = VfioSnapshot(env)
    snapshot.missing = _missing_tools(env, [os.path.dirname(path) for path in CONFIG_PATHS])
    snapshot.devices = hostinspect.pci_devices(hostfs)
    snapshot.gpus = detect.gpus_from_devices(snapshot.devices)
    snapshot.connectors = hostinspect.drm_connectors(hostfs)
    iommu = hostinspect.iommu_state(hostfs)
    snapshot.group_count = iommu.group_count
    snapshot.remaps_interrupts = getattr(iommu, "remaps_interrupts", None)
    snapshot.inventory = qemuhook.host_inventory(hostfs)
    snapshot.settings, snapshot.unreadable = other_settings(env, snapshot.boot.entries)
    builtin = _builtin_modules(hostfs, [kernel.kver for kernel in snapshot.kernels])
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


_joined = txn.joined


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
    refusals += snapshot.missing
    if snapshot.busy:
        refusals.append(txn.busy_refusal(snapshot.busy))
    return refusals


def _disk_refusals(snapshot, rebuilt, backup_bytes, fallback, emergency=False):
    """
    Refuse a change that cannot write to /boot or would fill a file system.
    dracut writes the new image next to the old one and unpacks it in
    /var/tmp. An ``emergency`` exit only has to fit; it needs no reserve,
    and takes the one that a file system has for root. The advice never
    names the kernel ``fallback``.
    """
    if snapshot.read_only and rebuilt:
        return [_read_only_refusal()]
    boot, store, tmp = snapshot.disk
    refusals = []
    for space in snapshot.disk:
        if space.error is not None:
            message = _("The free space of %(path)s is not known: %(error)s")
            names = {"path": space.path, "error": space.error}
            refusals.append(Refusal("disk-space", message % names))
    if refusals:
        return refusals

    # Without any image to go by the emergency exit is not refused on a guess
    sizes = [kernel.size for kernel in snapshot.kernels if kernel.image_exists]
    largest = max(sizes, default=0 if emergency else _LARGE_IMAGE)
    without = len([kernel for kernel in rebuilt if not kernel.image_exists])
    boot_need = largest if emergency else math.ceil(largest * 12 / 10) + 16 * _MIB
    boot_need += without * largest
    swept = [each for each in snapshot.leftovers if leftover_stale(each.mtime, snapshot.now)]
    boot_free = boot.free + sum(each.size for each in swept)
    boot_free += boot.reserved if emergency else 0
    if boot_free < boot_need:
        message = _("%(path)s has %(free)s free, but building the images there needs %(need)s.")
        spare = [kver for kver in snapshot.spare if kver not in (fallback, snapshot.recorded)]
        refusals.append(_space_refusal(message, boot.path, boot_free, boot_need, spare=spare))

    tmp_need = math.ceil(largest * _TMP_FACTOR)
    if tmp.free < tmp_need:
        message = _("%(path)s has %(free)s free, but dracut needs %(need)s there.")
        refusals.append(_space_refusal(message, tmp.path, tmp.free, tmp_need))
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
        refusals.append(_space_refusal(message, store.path, store.free, store_need, reserve))
    return refusals


def _disk_notes(refusals):
    """
    The refusals of _disk_refusals() as notes, for a normal user who would
    change no file: only root sees whether any image is built at all
    """
    text = _("Needs root to check: whether an image has to be built again. If so: %s")
    return [text % refusal.message for refusal in refusals]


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
        if gpu.iommu_status == detect.IOMMU_NONE:
            message = _("The GPU is in no IOMMU group, although other devices are in one.")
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
    then = _("Then run the command again.")
    if snapshot.settings:
        text = _settings_text(snapshot.settings, snapshot.devices, snapshot.inventory)
        advice = _settings_advice(snapshot.settings, snapshot.configured, then)
        refusals.append(Refusal("foreign-vfio-ids", text, advice))
    if snapshot.unreadable and snapshot.privileged:
        text = _unreadable_text(snapshot.unreadable)
        refusals.append(Refusal("foreign-vfio-ids", text, _unreadable_advice(then)))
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
        advice = _("'bluevm-host check' explains it under '%(title)s'.") % {
            "title": setupcheck.boot_backend_title()
        }
        return [Refusal("backend", message, advice)]
    if not snapshot.privileged:
        return []
    entry = default_entry(boot)
    if entry is None:
        message = _("The default boot entry could not be read: %s") % printable(
            boot.default_error or _("it is not in the list of grubby")
        )
        # GRUB can ignore the entry that grubby sets; the snapshot says so
        advice = boot.default_advice or _check_default_text(snapshot)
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
    if kernel != _KERNEL_PREFIX + snapshot.kernels[0].kver:
        advice += " " + _set_default_text(snapshot)
    return Refusal("fallback-default", message, advice)


def _checked_fallback(snapshot, fallback, ids):
    """
    (fallback for the record, warnings): as root, whether the image that
    stays really boots without giving the GPU, with the ``ids``, to vfio-pci
    """
    none_left = _("No boot entry is left without early binding.") + " " + _dark_screen_text()
    if fallback is None:
        return None, [none_left]
    if not snapshot.privileged:
        return fallback, []
    image = _fallback_image(fallback, snapshot.rescue)
    facts = snapshot.images.get(image) or ImageFacts(None, None, None)
    names = {"image": image}
    if not facts.readable:
        return None, [_("lsinitrd cannot read %(image)s.") % names, none_left]
    if facts.takes(ids):
        return None, [_("%(image)s has early binding already.") % names, none_left]
    if fallback == RESCUE and snapshot.boot.entries is not None:
        if snapshot.rescue.entry_id is None:
            return None, [_("No boot entry starts the rescue kernel."), none_left]
    if not facts.keeps_display:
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


def _interrupts_warning(snapshot):
    """The warning about what the Host Check reports as an error of the IOMMU, as a list"""
    if snapshot.remaps_interrupts is not False:
        return []
    text = _("Interrupt remapping is off, so no PCI device can be given to a VM.")
    advice = _(
        "Update the firmware (BIOS) of the motherboard. If it worked before a kernel update, "
        "choose the previous kernel in the boot menu."
    )
    return ["%s %s" % (text, advice)]


def _after_restart(snapshot, fallback, ids):
    """The end of the result: what to do before the restart, and the way back"""
    monitor = _(
        "Before you restart, check that the monitor is plugged into the motherboard. The graphics "
        "card will not show a picture any more."
    )
    look = snapshot.images.get
    return [monitor] + _recovery_lines(snapshot.boot, snapshot.rescue, fallback, ids, look)


def _monitor_note():
    return _(
        "Keep the monitor on the motherboard output. If the firmware ever makes the NVIDIA card "
        "the primary display (for example after a CMOS reset), this host may show no picture; "
        "keep another way to log in, such as SSH, and run 'sudo bluevm-host remove-vfio' there."
    )


def _fallback_notes(snapshot, fallback):
    """What the plan says about the way back; without one, a warning does"""
    if fallback is None:
        return []
    names = {"kver": fallback}
    facts = snapshot.images.get(_fallback_image(fallback, snapshot.rescue))
    if facts is not None and not (facts.keeps_display and facts.lacks_vfio):
        if fallback == RESCUE:
            return [_("The rescue boot entry stays as a fallback.")]
        text = _("%(kver)s keeps its current image as a fallback until a kernel update removes it.")
        return [text % names]
    if fallback == RESCUE:
        text = _(
            "The rescue boot entry stays as a fallback: with it the display function of the GPU "
            "keeps its host driver, and the other functions go to vfio-pci."
        )
        return [text]
    text = _(
        "%(kver)s keeps its current image as a fallback; when it boots, the display function of "
        "the GPU stays with the host driver, and the other functions go to vfio-pci."
    )
    lasts = _(
        "%(kver)s keeps the host driver as a fallback until a kernel update removes it; "
        "'bluevm-host check' warns when no such boot entry remains."
    )
    return [text % names, lasts % names]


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
    no_space = _disk_refusals(snapshot, waiting, backup_bytes, fallback) if waiting else []
    refusals += no_space if steps or snapshot.privileged else []
    ids = {_id_of(state) for state in states}
    recorded, warnings = _checked_fallback(snapshot, fallback, ids)
    warnings = _interrupts_warning(snapshot) + warnings
    # While another change of these files is unfinished, the engine has to
    # say so, whatever the files and images look like
    satisfied = snapshot.privileged and not snapshot.unfinished and not waiting and not refusals
    restart = _restart_note(states)
    if satisfied:
        notes = [restart] + warnings + _leftover_notes(snapshot, sweep=False)
    else:
        notes = [_backup_note(saved), restart]
        notes += _leftover_notes(snapshot, sweep=True)
        notes += [_unchanged_note()] + _fallback_notes(snapshot, recorded) + [_monitor_note()]
        if not snapshot.privileged:
            notes += _unseen_notes(snapshot) + ([] if steps else _disk_notes(no_space))
    if rebuilt:
        steps.append(
            InitramfsStep(
                _build_order(snapshot, rebuilt),
                CONFIGURE,
                config_created=not all(config.exists for config in snapshot.configs),
                before_sha256=_content_sha256(snapshot.configs[0]),
                after_sha256=sha256,
                after_restart=_after_restart(snapshot, recorded, ids),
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
    no_space = _disk_refusals(snapshot, snapshot.kernels, backup_bytes, None, emergency=True)
    unsure = not steps and not snapshot.privileged
    if not satisfied and not unsure:
        refusals += no_space
    warnings, rescue_notes = [], []
    if snapshot.rescue is not None and snapshot.rescue.image_exists:
        image = _rescue_image(snapshot.rescue)
        found = snapshot.images.get(image)
        if found is not None and found.config:
            rescue_notes = _bound_rescue_notes(image)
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
        notes = warnings + rescue_notes[1:] + _leftover_notes(snapshot, sweep=False)
    else:
        notes = [_backup_note(saved)] + _leftover_notes(snapshot, sweep=True)
        notes += [_("Restart required.")] + host_driver_notes() if snapshot.kernels else []
        notes += _disk_notes(no_space) if unsure else []
    if snapshot.kernels:
        steps.append(
            InitramfsStep(
                _build_order(snapshot, snapshot.kernels),
                REGENERATE,
                before_sha256=_content_sha256(snapshot.configs[0]),
                after_restart=rescue_notes,
            )
        )
    return Plan(
        REMOVE,
        changes=changes,
        steps=steps,
        notes=[note for note in notes if note],
        warnings=warnings,
        refusals=refusals,
        # Without a new image a restart gives nothing back; check reads this
        reboot_required=not satisfied and bool(snapshot.kernels),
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


def escape_advice():
    """How to start once without early binding when no boot entry does; it needs no rescue entry"""
    return _(
        'Select the normal entry in the boot menu, press e, add "module_blacklist=vfio_pci" to '
        'the end of the line that starts with "linux", and press Ctrl+X: this one start has no '
        "early binding."
    )


def _dark_screen_text():
    """What to do about early binding that no boot entry goes without"""
    text = _(
        "If the screen stays dark after a start: %(advice)s Then run 'sudo bluevm-host "
        "remove-vfio'."
    )
    return text % {"advice": escape_advice()}


def rescue_commands():
    """
    How to make a new rescue entry from the running kernel. Its image gets
    early binding too while that is set up. There need not be one before.
    """
    return [
        "sudo rm -f /boot/vmlinuz-0-rescue-* /boot/initramfs-0-rescue-*.img",
        'sudo sh -c "rm -f /boot/loader/entries/*-0-rescue.conf"',
        'sudo kernel-install add "$(uname -r)" "/lib/modules/$(uname -r)/vmlinuz"',
    ]


def _new_rescue_lines(how):
    """What a new rescue entry needs, the sentence ``how``, and the commands"""
    needs = _(
        "A new rescue entry needs about 400 MB of free space in /boot; 'df -h /boot' shows how "
        "much is left."
    )
    return ["%s %s" % (needs, how), *rescue_commands()]


def _bound_rescue(env):
    """
    (a rescue image that holds the configuration of blueVM, that
    configuration), or None. Only root can look.
    """
    for rescue in hostinspect.rescue_entries(env.hostfs, None):
        if rescue.image_exists:
            config = image_file(env, _rescue_image(rescue), MODPROBE_CONF)
            if config:
                return _rescue_image(rescue), config
    return None


def _bound_rescue_advice():
    """How to get rid of that image while early binding is off, as lines"""
    return _new_rescue_lines(_("To make one, run these commands, which take a few minutes:"))


def _bound_rescue_notes(image):
    """The same for the result of a command that has switched early binding off"""
    text = _("The rescue entry still has early binding: %(image)s was made while that was on.")
    return [text % {"image": image}, *_bound_rescue_advice()]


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
        self.key = gpu.address.slot_key
        self.has_host_usb = gpu.has_host_usb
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
        self.connectors = hostinspect.drm_connectors(env.hostfs)
        self._images = {}

    @functools.cached_property
    def boot(self):
        return hostinspect.boot_snapshot(self.env)

    @functools.cached_property
    def rescue(self):
        return _rescue_of(self.env, self.boot)

    @functools.cached_property
    def other(self):
        """other_settings(), with those of the boot entries for root"""
        entries = self.boot.entries if self.privileged else None
        return other_settings(self.env, entries)

    @functools.cached_property
    def inventory(self):
        return qemuhook.host_inventory(self.env.hostfs)

    @functools.cached_property
    def recorded(self):
        """
        What the last applied setup-vfio left as the way back. Without a
        record the rescue image, when there is one.
        """
        entry = _applied_setup(self.entries)
        if entry is not None:
            return entry.get("fallback")
        return RESCUE if self.rescue is not None and self.rescue.image_exists else None

    @functools.cached_property
    def fallback(self):
        """
        The way back: ``recorded`` while it is one, else another that is
        there now, such as a rescue entry that was made later. Without any
        ``recorded`` again, so that _fallback_problem() tells what became of
        it.
        """
        # The first one is what setup-vfio would leave alone now
        found = _fallbacks(self.kernels, self.rescue, self.running)
        entry = default_entry(self.boot) if self.privileged else None
        if not self.privileged:
            # What the image of a kernel holds only root sees
            found = [each for each in found if each == RESCUE]
        elif entry is not None:
            # A normal start is no way back, but this start can be one
            others = [*found[1:], self.running or ""]
            found[1:] = [each for each in others if _KERNEL_PREFIX + each != entry.kernel]
        for each in [self.recorded, *found]:
            if _fallback_problem(self, each) is None:
                return each
        return self.recorded

    @property
    def untouched(self):
        """
        The version of the kernel whose image setup-vfio would leave alone
        now. It need not be the fallback: when that image could not be one,
        the record has none.
        """
        return choose_fallback(self.kernels, self.rescue, self.running, self.recorded)

    @property
    def config_sha256(self):
        return _content_sha256(self.configs[0])

    @functools.cached_property
    def ids(self):
        """The devices that the configuration of blueVM names"""
        return _config_ids((self.configs[0].data or b"").decode("utf-8", errors="replace"))

    @functools.cached_property
    def left_out(self):
        """What _left_out() says about the modules that vfio-pci needs on the installed kernels"""
        needed = (_needed_modules(self.env.hostfs, kernel.kver) for kernel in self.kernels)
        return _left_out(self.env.hostfs, set().union(*needed))

    @functools.cached_property
    def bound_rescue(self):
        return _bound_rescue(self.env)

    @property
    def started_bound(self):
        """True when root sees blueVM's configuration in the image of the running kernel"""
        if not self.privileged or self.running is None:
            return False
        return bool(image_file(self.env, _image_of(self.running), MODPROBE_CONF))

    def binds_otherwise(self, slot):
        """
        True when something else than blueVM can have given ``slot`` to
        vfio-pci: a setting of its ids, one that nobody here can read, a
        dracut file about vfio, or the driver override of sysfs, which
        driverctl and libvirt use
        """
        settings, unreadable = self.other
        if unreadable or any(each.ids is None or slot.ids & set(each.ids) for each in settings):
            return True
        hostfs = self.env.hostfs
        paths = {DRACUT_FILE, *_config_files(DRACUT_DIRS, hostfs.listdir).values()}
        if any("vfio" in (config_text(hostfs, path) or "") for path in paths - {DRACUT_CONF}):
            return True
        paths = [
            "/sys/bus/pci/devices/%s/driver_override" % (each.address,) for each in slot.states
        ]
        return any((hostfs.read_text(path) or "").strip() == VFIO_DRIVER for path in paths)

    def shows_elsewhere(self, slot):
        """True when a monitor is connected to another graphics card; else setup-vfio is refused"""
        return any(_shows_host(self, connector, slot.key) for connector in self.connectors)

    def image(self, image):
        """The ImageFacts of ``image``, asked once"""
        if image not in self._images:
            self._images[image] = image_facts(self.env, image)
        return self._images[image]

    def covers(self, slot):
        """True when both files are there and name every function of ``slot``"""
        if not slot.ids or not all(config.ours for config in self.configs):
            return False
        return slot.ids <= self.ids


def check_gpu_binding(env, _conn):
    """The setup check "gpu-binding" (section 4.2, check 5), one set of results per NVIDIA GPU"""
    gpus = _nvidia_gpus(detect.gpus_from_devices(hostinspect.pci_devices(env.hostfs)))
    if not gpus:
        return []
    host = _Host(env, len(gpus) > 1)
    results = []
    slots = [_Slot(env, gpu) for gpu in gpus]
    for slot in slots:
        kept = _host_card_text(host, slot, slots)
        if kept is not None:
            title, reasons = kept
            lines = _function_lines(host, slot) + reasons
            results.append(slot.result(STATUS_INFO, title, lines, note=True))
            continue
        results.append(_binding_result(host, slot))
        if slot.has_host_usb and host.unfinished is None:
            # The advice of the results below does not help such a card
            continue
        results += _boot_vga_results(host, slot)
        # Files and images may be half changed while a change is unfinished
        if host.covers(slot) and host.unfinished is None:
            results += _image_results(host, slot)
            results += _default_results(host, slot)
            results += _setting_results(host, slot)
            results.append(_fallback_result(host, slot))
        results += _bound_rescue_results(host, slot)
    return results


def _host_card_text(host, slot, slots):
    """
    (title, lines) for a card that this computer keeps for itself, or None.
    A single card is always meant for the virtual machine: when the monitor
    is on it, the user has to connect that elsewhere. With several, only the
    configuration says which one is meant.
    """
    if len(slots) < 2 or not slot.unbound or host.covers(slot):
        return None
    names = {"bdf": slot.address, "command": _setup_command(host, slot)}
    if any(host.covers(each) for each in slots):
        return (
            _("%(bdf)s is not the passthrough GPU") % names,
            [_("The configuration files of blueVM name another NVIDIA GPU.")],
        )
    connected = [each.address for each in host.connectors if each.status == "connected"]
    here = any(address is not None and address.slot_key == slot.key for address in connected)
    if not here or host.shows_elsewhere(slot):
        return None
    way_on = _(
        "To give this card to a virtual machine, connect the monitor to another graphics card "
        "first, then run '%(command)s'."
    )
    return (
        _("%(bdf)s drives the monitor of this computer") % names,
        [_("It is the only graphics card that a monitor is connected to."), way_on % names],
    )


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
        return _bound_result(host, slot, title, lines)
    lines.append(
        _("blueVM VMs that use this GPU do not start until every function is on vfio-pci.")
    )
    if host.unfinished is not None:
        return _unfinished_result(host, slot, lines)
    if slot.has_host_usb:
        # setup-vfio refuses the card, and no other advice below helps it
        lines += [
            detect.usb_card_reason(),
            _(
                "Do not detach the card by hand ('virsh nodedev-detach') while the host runs; that "
                "is the runtime detach blueVM avoids."
            ),
        ]
        return slot.result(STATUS_ERROR, title, lines, detect.usb_gpu_advice())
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
        # Not with one half of another change
        advice = " ".join(_unfinished_first(host) + [_("Restart the computer.")])
        return slot.result(STATUS_WARNING, title, lines, advice)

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


def _bound_result(host, slot, title, lines):
    """
    The main result for a GPU that vfio-pci has: whether that is what the
    host is set up for
    """
    done = slot.result(STATUS_OK, title, lines)
    if host.configs[0].exists or host.unfinished is not None:
        return done
    entry = txn.latest_change(host.entries, OPERATIONS)
    if host.binds_otherwise(slot) or not (entry or host.started_bound):
        return done
    change = (entry["operation"], entry["state"]) if entry else None
    if entry and txn.restart_pending([entry], hostinspect.boot_time(host.env.hostfs)):
        if change in ((REMOVE, "applied"), (SETUP, "rolled-back")):
            lines.append(_("After the next restart its host driver should have the card again."))
        return slot.result(STATUS_OK, title, lines)
    title = _("The card is on vfio-pci, but blueVM's configuration is gone.")
    if change == (REMOVE, "applied") and not entry["reboot_required"]:
        lines.append(
            _(
                "remove-vfio found no installed kernel, so it built no boot image without early "
                "binding."
            )
        )
        advice = _(
            "If /boot is not mounted, run 'sudo mount /boot'. Then run 'sudo bluevm-host "
            "remove-vfio' again and restart the computer."
        )
    else:
        lines.append(_("This start used an older boot image, which still had early binding."))
        advice = _(
            "Restart the computer. If the card is still on vfio-pci then, run 'sudo bluevm-host "
            "remove-vfio'."
        )
    return slot.result(STATUS_WARNING, title, lines, advice)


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


def _unfinished_first(host):
    """The records that have to be closed before setup-vfio runs, as sentences"""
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
    return sentences


def _settings_first(host):
    """The same about other settings of vfio-pci"""
    settings = host.other[0]
    if not settings:
        return []
    configured = all(config.ours for config in host.configs)
    text = _("First remove the other settings of vfio-pci that are named here.")
    return [text] + _restart_first(settings, configured)


def _before_setup(host):
    """What has to be done before setup-vfio runs, as sentences; it does nothing until then"""
    return _unfinished_first(host) + _settings_first(host) + _left_out_advice(host.left_out)


def _removal_advice(host, slot, settings):
    """How to get rid of ``settings`` while the configuration of blueVM is in place"""
    if not any(setting.source == IN_FILE for setting in settings):
        return _settings_advice(settings, True)
    # An image can hold the lines of a file
    then = _("Then run '%(command)s' and restart the computer.") % {
        "command": _setup_command(host, slot)
    }
    return " ".join(_unfinished_first(host) + [_settings_advice(settings, True, then)])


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
    sentences = _before_setup(host)
    if not host.shows_elsewhere(slot):
        sentences.append(_("First connect the monitor to the motherboard output."))
    advice = _('Run "%(command)s" and restart. The integrated GPU keeps driving the desktop.') % {
        "command": _setup_command(host, slot)
    }
    return slot.result(STATUS_ERROR, title, lines, " ".join(sentences + [advice]), SETUP)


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
        "advice": host.boot.default_advice,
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
    advice = _(
        "Restart into the default boot entry. If its screen stays dark, run "
        '"sudo bluevm-host remove-vfio" here first.'
    )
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

    settings = [
        each
        for each in host.other[0]
        if each.replaces and (each.ids is None or not slot.ids <= set(each.ids))
    ]
    if settings:
        text = _settings_text(settings, host.devices, host.inventory)
        return _Cause(text, _removal_advice(host, slot, settings))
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
    elif host.left_out:
        text = _("The boot images can lack modules that vfio-pci needs.")
        return _setup_cause(host, slot, "%s %s" % (text, _left_out_text(host.left_out)))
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
    lacking = [
        kernel
        for kernel in host.kernels
        if kernel.kver != host.fallback and _kernel_problems(host, kernel)
    ]
    kept = [kernel for kernel in lacking if kernel.kver == host.untouched]
    rebuilt = [kernel for kernel in lacking if kernel not in kept]
    results = []
    if rebuilt:
        advice = _setup_cause(host, slot, "").advice
        results.append(_image_result(host, slot, rebuilt, advice, SETUP))
    if kept:
        advice = _("setup-vfio leaves this image alone, so build it with '%(command)s'.") % {
            "command": _dracut_command(kept[0])
        }
        first = _left_out_advice(host.left_out)
        if any(setting.source == IN_FILE for setting in host.other[0]):
            first.insert(0, _settings_first(host)[0])
        results.append(_image_result(host, slot, kept, " ".join(first + [advice])))
    return results


def _kernel_problems(host, kernel):
    """Why ``kernel`` starts without early binding, as sentences"""
    if not kernel.image_exists:
        return [_("%(image)s does not exist.") % {"image": kernel.image}]
    return image_problems(host.image(kernel.image), kernel.image, host.config_sha256)


def _image_result(host, slot, kernels, advice, action=None):
    lines = [problem for kernel in kernels for problem in _kernel_problems(host, kernel)]
    facts = [host.image(kernel.image) for kernel in kernels if kernel.image_exists]
    replacing = [setting for each in facts for setting in each.replacing]
    storage = _taken_devices(replacing, host.devices, host.inventory)[1]
    if storage:
        lines.append(_storage_text(storage))
    title = _("%(kvers)s would start without the early binding that is set up for %(bdf)s") % {
        "kvers": _joined(kernel.kver for kernel in kernels),
        "bdf": slot.address,
    }
    return slot.result(STATUS_WARNING, title, lines, advice, action)


def _default_results(host, slot):
    """For root: a normal start that gives no early binding, whatever is bound now"""
    cause = _default_cause(host, slot)
    if cause is None:
        return []
    title = _("After a normal restart %(bdf)s stays with its host driver.") % {"bdf": slot.address}
    return [slot.result(STATUS_WARNING, title, [cause.text], cause.advice, cause.action)]


def _setting_results(host, slot):
    """Other settings of vfio-pci, also while the GPU is still bound as it should be"""
    settings, unreadable = host.other
    if settings:
        title = _("Another setting tells vfio-pci which devices to take")
        advice = _removal_advice(host, slot, settings)
    elif unreadable and host.privileged:
        title = _("Files that can tell vfio-pci which devices to take cannot be read")
        advice = _unreadable_advice()
    else:
        # A normal user cannot read every file
        return []
    return [slot.result(STATUS_WARNING, title, _other_lines(host), advice)]


def _bound_rescue_results(host, slot):
    """For root: a rescue entry that still has early binding although it is not set up any more"""
    if not host.privileged or host.unfinished or host.configs[0].exists:
        return []
    image, config = host.bound_rescue or (None, "")
    if not slot.ids & _config_ids(config):
        return []
    title = _("The rescue entry still has early binding.")
    text = _("%(image)s was made while early binding was on, so it gives this GPU to vfio-pci.")
    lines = [text % {"image": image}]
    return [slot.result(STATUS_WARNING, title, lines, "\n".join(_bound_rescue_advice()))]


def _fallback_result(host, slot):
    """Whether a boot entry without early binding is left, and which"""
    if not host.kernels:
        title = _("No kernel was found in /boot")
        lines = [_("/boot is empty or not mounted, so the boot entries are not known.")]
        advice = _("If /boot is not mounted, run 'sudo mount /boot', then run this check again.")
        return slot.result(STATUS_WARNING, title, lines, advice)
    problem = _fallback_problem(host, host.fallback)
    if problem is not None and _may_have_fallback(host):
        title = _("Only root can see whether a boot entry without early binding remains")
        lines = [problem] if host.recorded is not None else []
        lines.append(
            _(
                "Another installed kernel may start without early binding, but only root can look "
                "into its image."
            )
        )
        return slot.result(STATUS_INFO, title, lines, _("Run 'sudo bluevm-host check'."))
    if problem is not None:
        title = _("No boot entry without early binding remains")
        return slot.result(STATUS_WARNING, title, [problem], _no_fallback_advice())
    facts = None
    if host.privileged:
        facts = host.image(_fallback_image(host.fallback, host.rescue))
    names = {"kver": host.fallback, "bdf": slot.address}
    keeps = facts is None or facts.keeps_display
    if host.fallback == RESCUE:
        title = _("The rescue entry is the fallback")
    elif keeps:
        title = _(
            "%(kver)s is the fallback kernel: it keeps the host driver until a kernel update "
            "removes it"
        )
    else:
        title = _("%(kver)s is the fallback kernel until a kernel update removes it")
    if keeps:
        text = _("When it is started, the display function of %(bdf)s keeps its host driver.")
        lines = [text % names]
        if facts is None or facts.lacks_vfio:
            lines[0] += " " + _(
                "The other functions go to vfio-pci, because the files in /etc apply there as "
                "well."
            )
    else:
        lines = [_("Its image does not hold the host's graphics driver: vfio-pci takes it all.")]
    if not host.privileged:
        lines.append(_("Needs root to check: whether its image still has no early binding."))
    return slot.result(STATUS_INFO, title % names, lines, note=host.privileged)


def _fallback_problem(host, fallback):
    """Why ``fallback``, a value as in the record, is no way back, or None"""
    rescue = host.rescue
    if fallback is None:
        return _("setup-vfio found no boot entry that could stay without early binding.")
    if fallback == RESCUE:
        if rescue is None or not rescue.image_exists:
            return _("The rescue entry has no initramfs image any more.")
        if rescue.kver is None:
            return _(
                "The rescue entry has no kernel version that blueVM can read, so it does not count "
                "as a way back."
            )
        if not rescue.starts:
            text = _(
                "The rescue entry no longer starts: the kernel %(kver)s it was made from has been "
                "removed."
            )
            return text % {"kver": rescue.kver}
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
    if facts.takes(host.ids):
        return _("%(image)s has early binding as well.") % {"image": image}
    return None


def _may_have_fallback(host):
    """
    For a normal user: True when a kernel can be the way back. A setup-vfio
    that counted on the rescue entry, or on nothing, has built the images of
    them all, but without its record nobody knows.
    """
    if host.privileged or not _fallbacks(host.kernels, None, host.running):
        return False
    return _applied_setup(host.entries) is None or host.recorded not in (None, RESCUE)


def _no_fallback_advice():
    """What to do while every boot entry has early binding, with each command on a line"""
    # A rescue image that is built now would get early binding too
    how = _(
        "To make one, run 'sudo bluevm-host remove-vfio', then these commands, which take a few "
        "minutes, and then 'sudo bluevm-host setup-vfio':"
    )
    return "\n".join([_safe_display_advice(), *_new_rescue_lines(how), _dark_screen_text()])
