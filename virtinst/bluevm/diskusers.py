# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
The users of a disk image, and the comparison of storage paths.

A VM can name an image with extra slashes in the path, through a link, by
pool and volume, in an argument for QEMU, or only as the backing file of its
own image. Writing to the image or deleting it destroys the data of that VM
all the same. So the setup wizard and Start Over share one search,
disk_users(), and compare storage paths only with same_file() and
is_host_device().

On a remote connection only the text of a path is compared: links there
cannot be followed from this computer.

Everything here only reads. Functions take a virtinst connection (in
virt-manager: vmmConnection.get_backend()). They block on libvirt calls and
file reads, so a UI calls them from a worker thread.
"""

import dataclasses
import os
import stat
import typing
import xml.etree.ElementTree as ET

import libvirt

from .. import diskbackend
from ..devices import DeviceDisk
from ..guest import Guest
from ..logger import log
from ..storage import StoragePool, StorageVolume


@dataclasses.dataclass
class DiskUsers:
    """
    Who uses a disk image: the VMs with it, or with an image built on it,
    as a disk, or with it in an argument for QEMU; those of them that are
    active; and whether it is the backing file of a pool volume or, as far as
    libvirt says, of a VM's disk.
    """

    names: typing.List[str]
    running: typing.List[str]
    is_backing_file: bool


#########
# Paths #
#########


def volume_at(conn, path):
    """The virStorageVol that libvirt knows by ``path``, or None"""
    try:
        return conn.storageVolLookupByPath(path)
    except (libvirt.libvirtError, ValueError) as e:
        # ValueError: a path that is not UTF-8 cannot be a volume path
        log.debug("%r is no volume of an active pool: %s", path, e)
        return None


def storage_path(conn, path):
    """
    ``path`` as build_guest() looks it up: without file://, and absolute on
    a local connection unless it is a URL or a volume as it is. None for an
    empty path. The setup record and the checks compare this form.
    """
    if not path:
        return None
    path = path.removeprefix("file://")
    if conn.is_remote() or diskbackend.path_is_url(path):
        return path
    absolute = os.path.abspath(path)
    # volume_at() hides a libvirt error, so ask only when the answer matters
    if path != absolute and volume_at(conn, path) is not None:
        return path
    return absolute


def _normal_path(path):
    """os.path.normpath(), and without the second slash at the start that it keeps"""
    path = os.path.normpath(path)
    return path[1:] if path.startswith("//") else path


def same_file(conn, first, second):
    """True when two paths name one file, on a local connection also through links"""
    if first == second:
        return True
    if conn.is_remote():
        return _normal_path(first) == _normal_path(second)
    try:
        return os.path.samefile(first, second)
    except (OSError, ValueError):
        return os.path.realpath(first) == os.path.realpath(second)


def is_within(path, folder):
    """True for ``folder`` and every path below it, comparing only the text"""
    path = _normal_path(path)
    folder = _normal_path(folder)
    return path == folder or path.startswith(os.path.join(folder, ""))


def is_host_device(path, remote):
    """
    True for a path under /dev, and on a local connection also for a link
    to one and for a device node elsewhere: a directory pool lists both as
    file volumes.
    """
    real = _normal_path(path) if remote else os.path.realpath(path)
    if real == "/dev" or real.startswith("/dev/"):
        return True
    if remote:
        return False
    try:
        mode = os.stat(real).st_mode
    except OSError:
        return False
    return stat.S_ISBLK(mode) or stat.S_ISCHR(mode)


##############
# Disk users #
##############


class _FreshLists:
    """
    ``conn`` for one search, with the VMs, pools and volumes that libvirt has
    now behind those of its own lists. The own lists can be older than a VM
    or an image that another program made, and upstream only logs a libvirt
    error while it makes them. Here the error is raised. A running VM is
    listed again as it is stored for its next start.

    The VMs are read last: there can be many volumes, and a VM that another
    program defines while they are read must not be missed.
    """

    def __init__(self, conn):
        self._conn = conn
        self._pools = list(conn.fetch_all_pools())
        self._vols = list(conn.fetch_all_vols())
        for pool in conn.listAllStoragePools():
            self._pools.append(StoragePool(conn, parsexml=pool.XMLDesc(0)))
            vols = pool.listAllVolumes() if pool.isActive() else []
            self._vols += [StorageVolume(conn, parsexml=vol.XMLDesc(0)) for vol in vols]
        self._domains = list(conn.fetch_all_domains())
        for dom in conn.listAllDomains():
            flags = [0, libvirt.VIR_DOMAIN_XML_INACTIVE] if dom.isActive() else [0]
            self._domains += [Guest(conn, parsexml=dom.XMLDesc(flag)) for flag in flags]

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def fetch_all_domains(self):
        return self._domains

    def fetch_all_pools(self):
        return self._pools

    def fetch_all_vols(self):
        return self._vols


def _pool_folders(conn):
    """The folder of each storage pool by its name, also of inactive pools"""
    return {pool.name: pool.target_path for pool in conn.fetch_all_pools()}


def _nested_files(guest, folders):
    """
    The files behind the disk images of ``guest``: backing files, data files
    and the target of a copy, also one that is named by pool and volume.
    libvirt adds them to the XML of a running VM. Each disk is parsed on its
    own, because virtinst's etree backend can write the metadata of another
    program as invalid XML.
    """
    files = []
    for disk in guest.devices.disk:
        for source in ET.fromstring(disk.get_xml()).iterfind("./*//source"):
            files.append(source.get("file"))
            folder = folders.get(source.get("pool"))
            if folder and source.get("volume"):
                files.append(os.path.join(folder, source.get("volume")))
    return files


def _known_paths(conn, path, backing):
    """
    ``path`` and the other names that the VMs and the ``backing`` files have
    for the same file: upstream compares only the text, and a VM can have the
    image through a link or with extra slashes in the path.
    """
    candidates = list(backing)
    for guest in conn.fetch_all_domains():
        candidates += [guest.os.kernel, guest.os.initrd, guest.os.dtb]
        candidates += [disk.get_source_path() for disk in guest.devices.disk]
    paths = [path]
    for other in candidates:
        if other and other not in paths and same_file(conn, path, other):
            paths.append(other)
    return paths


def _is_backing_loop(volmap, path):
    """
    True when the images that are built on ``path`` lead back to one of
    them: a broken image can do that, and so can the old and the new lists of
    _FreshLists together. Upstream's path_in_use_by() would never end then.
    """
    seen = []
    while path in volmap and path not in seen:
        seen.append(path)
        path = volmap[path].target_path
    return path in seen


def _volume_disk_users(conn, path, folders):
    """
    The VMs that name ``path`` by its pool and volume. Such a disk has no
    path while the volume is missing or the pool is not active.
    """
    names = []
    for guest in conn.fetch_all_domains():
        for disk in guest.devices.disk:
            folder = folders.get(disk.source.pool)
            volume = disk.source.volume
            if folder and volume and same_file(conn, path, os.path.join(folder, volume)):
                names.append(guest.name)
    return names


def _command_line_users(conn, path):
    """
    The VMs with ``path`` in an argument that their XML adds to the command
    line of QEMU. For libvirt that is no disk. The arguments can have any
    form, so only the text is searched, and a longer path that contains it
    counts too.
    """
    return [
        guest.name
        for guest in conn.fetch_all_domains()
        if any(path in (arg.value or "") for arg in guest.xmlns_qemu.args)
    ]


def disk_users(conn, path, *, fresh=False):
    """
    The DiskUsers of the disk image ``path``, or of the planned path of one.
    An overlay outside the storage pools is found only through the XML of its
    VM, which normally names the backing files only while the VM runs. A
    libvirtError of the search is raised: no answer does not mean no user.
    With ``fresh`` the search does not rely on the lists that ``conn`` has
    (_FreshLists). The last check before a deletion or a write needs that.
    """
    if fresh:
        conn = _FreshLists(conn)
    path = storage_path(conn, path)
    folders = _pool_folders(conn)
    volmap = DeviceDisk.get_volmap(conn)
    backing = list(volmap)
    for guest in conn.fetch_all_domains():
        backing += _nested_files(guest, folders)
    names = []
    is_backing_file = False
    for known in _known_paths(conn, path, backing):
        is_backing_file = is_backing_file or known in backing
        # In a loop ``known`` is a backing file: no caller uses or deletes it,
        # whoever else has it
        if not _is_backing_loop(volmap, known):
            names += DeviceDisk.path_in_use_by(conn, known)
        names += _command_line_users(conn, known)
    names = list(dict.fromkeys(names + _volume_disk_users(conn, path, folders)))
    running = []
    for name in names:
        try:
            if conn.lookupByName(name).isActive():
                running.append(name)
        except libvirt.libvirtError as e:
            # Undefined since libvirt listed it. Any other error could hide
            # a running VM.
            if e.get_error_code() != libvirt.VIR_ERR_NO_DOMAIN:
                raise
    return DiskUsers(names, running, is_backing_file)
