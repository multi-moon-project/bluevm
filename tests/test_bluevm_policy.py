# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
What the package installs for bluevm-host: the polkit policy, the entry
point and the runtime directories (sections 9.1, 11 and 12.3 of
docs/rancangan/FASE4-BLUEVM-HOST.md).

tests/test_bluevm_registration.py reads the source files. Here the files are
checked as the package has them, with their placeholders replaced: once as
data/bluevm/meson.build describes them, and, where meson is available, as
two real builds install them. A build writes below tmp_path only.
"""

import ast
import glob
import importlib.util
import os
import re
import shutil
import stat
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

from tests import bluevm_fakes as fakes
from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from virtinst.bluevm import hostcli, hostclient, qemuhook, txn

TOPDIR = utils.TOPDIR
PYTHON = "/usr/bin/python3"
# The directories of a Fedora package, as meson.build names them
DIRECTORIES = {
    "prefix": "/usr",
    "bindir": "/usr/bin",
    "datadir": "/usr/share",
    "pkgdir": "/usr/share/virt-manager",
}
# ... and as the macros of the spec file do
MACROS = {
    "%{_prefix}": "/usr",
    "%{_bindir}": "/usr/bin",
    "%{_datadir}": "/usr/share",
    "%{_mandir}": "/usr/share/man",
    "%{name}": "virt-manager",
}
COMMON = "%files common -f %{name}.lang"

HELPER = "/usr/bin/bluevm-host"
POLICY = "/usr/share/polkit-1/actions/org.bluevm.host.policy"
TMPFILES = "/usr/lib/tmpfiles.d/bluevm.conf"

EXEC = "org.freedesktop.policykit.exec"
POLICY_START = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE policyconfig PUBLIC
 "-//freedesktop//DTD polkit Policy Configuration 1.0//EN"
 "http://www.freedesktop.org/software/polkit/policyconfig-1.dtd">
"""


def _read(relpath):
    with open(os.path.join(TOPDIR, relpath), encoding="utf-8") as f:
        return f.read()


def _rendered(name, **values):
    """The template ``name`` of data/bluevm with ``values`` for exactly its placeholders"""
    text = _read("data/bluevm/" + name)
    assert set(re.findall(r"@([A-Z]+)@", text)) == set(values)
    for key, value in values.items():
        text = text.replace("@%s@" % key, value)
    return text


def _package_files():
    """Host path -> (mode, content) of the three files in a Fedora package"""
    script = _rendered("bluevm-host.in", PYTHON=PYTHON, PKGDIR=DIRECTORIES["pkgdir"])
    policy = _rendered("org.bluevm.host.policy.in", BINDIR=DIRECTORIES["bindir"])
    return {
        HELPER: (0o755, script),
        POLICY: (0o644, policy),
        TMPFILES: (0o644, _rendered("bluevm.tmpfiles.conf")),
    }


##########
# Policy #
##########


def _actions():
    """Action id -> its element in the installed policy"""
    root = ET.fromstring(_package_files()[POLICY][1].encode("utf-8"))
    actions = {action.get("id"): action for action in root.iter("action")}
    assert len(actions) == len(list(root.iter("action")))
    return actions


def _annotations(action):
    return {item.get("key"): item.text for item in action.iter("annotate")}


def test_bluevm_policy_header():
    # The DTD that polkit names (SEC-22), and no other declaration
    text = _package_files()[POLICY][1]
    assert text.startswith(POLICY_START)
    assert text.count("<!DOCTYPE") == 1
    assert "<!ENTITY" not in text
    # English only: no translated element (DV-8)
    assert "xml:lang" not in text
    assert text.isascii()
    assert ET.fromstring(text.encode("utf-8")).findtext("vendor") == "blueVM"


def test_bluevm_policy_actions():
    # One action for each subcommand of bluevm-host and of the client
    actions = _actions()
    assert set(hostclient.SUBCOMMAND_ARGS) == set(hostcli.SUBCOMMANDS)
    assert set(actions) == {"org.bluevm.host." + name for name in hostcli.SUBCOMMANDS}
    for name in hostcli.SUBCOMMANDS:
        action = actions["org.bluevm.host." + name]
        assert re.fullmatch(r"[a-z0-9.-]+", action.get("id"))
        # Exactly these two: no allow_gui, and no other annotation of pkexec
        assert _annotations(action) == {EXEC + ".path": HELPER, EXEC + ".argv1": name}
        # The administrator's password, every time, and only at the computer
        assert {item.tag: item.text for item in action.find("defaults")} == {
            "allow_any": "no",
            "allow_inactive": "no",
            "allow_active": "auth_admin",
        }
    # The dialog shows the message, so each one says what happens
    for tag in ("description", "message"):
        texts = [action.findtext(tag).strip() for action in actions.values()]
        assert len(set(texts)) == len(actions)
        assert all(texts)
    for action in actions.values():
        assert action.findtext("message").startswith("Authentication is required to ")


def _pkexec_actions(argv):
    """
    The actions between which pkexec chooses for ``argv``: those with the
    program as exec.path whose exec.argv1, if any, is the first argument,
    else the generic one (find_action_for_path() in pkexec.c) [F: 6.2]
    """
    assert argv[:2] == ["/usr/bin/pkexec", "--disable-internal-agent"]
    found = []
    for action_id, action in _actions().items():
        keys = _annotations(action)
        if keys.get(EXEC + ".path") == argv[2] and keys.get(EXEC + ".argv1") in (None, argv[3]):
            found.append(action_id)
    return found or [EXEC]


def test_bluevm_policy_client():
    # Each command line of the client gets the action, and so the message,
    # of its own command; a checkout gets the generic one (section 9.1)
    arguments = {"hugepages": ["status"], "rollback": ["--last"]}
    digest = "sha256:" + "0" * 64
    for name in hostcli.SUBCOMMANDS:
        args = arguments.get(name, [])
        argvs = [hostclient.build_argv(name, args, True, helper=HELPER)]
        if name not in ("check", "history"):
            args = ["free"] if name == "hugepages" else args
            argvs.append(hostclient.build_argv(name, args, True, digest=digest, helper=HELPER))
        for argv in argvs:
            assert _pkexec_actions(argv) == ["org.bluevm.host." + name]
            checkout = argv[:2] + ["/home/user/bluevm/bluevm-host"] + argv[3:]
            assert _pkexec_actions(checkout) == [EXEC]
            # Why the client has no option of its own in front
            assert _pkexec_actions(argv[:3] + ["--debug"] + argv[3:]) == [EXEC]


#######################
# Runtime directories #
#######################


def test_bluevm_policy_tmpfiles(tmp_path):
    lines = _package_files()[TMPFILES][1].splitlines()
    assert lines[0].startswith("# blueVM:")
    assert lines[1:] == [
        "d /run/bluevm 0755 root root -",
        "d /run/bluevm/hugepages 0700 root root -",
    ]
    # systemd-tmpfiles makes the directories that the code makes itself when
    # they are missing, with the same modes
    env = fakes.make_env(tmp_path)
    build = fakes.SysfsBuilder(env.root)
    for path in ("/run", "/var/lib"):
        build.mkdir(path)
    txn.TxStore(env).ensure_layout()
    with env.ledger.lock(1):
        pass
    for line in lines[1:]:
        path, mode = line.split()[1:3]
        assert stat.S_IMODE(os.lstat(env.root + path).st_mode) == int(mode, 8), path
    assert txn.RUN_DIR == qemuhook.RUN_DIR == "/run/bluevm"


################
# Installation #
################


def _mode_number(text):
    """0o755 for "rwxr-xr-x" """
    assert re.fullmatch(r"([r-][w-][x-]){3}", text)
    return int("".join("0" if char == "-" else "1" for char in text), 2)


def _install_by_hand(dest):
    """Install to ``dest`` what the text of data/bluevm/meson.build says"""
    values = dict(DIRECTORIES, bluevm_python=PYTHON)
    text = _read("data/bluevm/meson.build")
    for call, body in re.findall(r"^(configure_file|install_data)\(\n(.*?)^\)", text, re.M | re.S):
        fields = dict(re.findall(r"^  (\w+): (.*),$", body, re.M))
        if call == "install_data":
            fields["input"] = re.search(r"^  ('.*'),$", body, re.M).group(1)
            fields["output"] = fields["rename"]
        else:
            assert fields["install"] == "true"
        data = _read("data/bluevm/" + fields["input"].strip("'"))
        for key, name in re.findall(r"'(\w+)': (\w+)", fields.get("configuration", "")):
            data = data.replace("@%s@" % key, values[name])
        names = fields["install_dir"].split(" / ") + [fields["output"]]
        path = dest + "/".join(values.get(name) or name.strip("'") for name in names)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(data)
        os.chmod(path, _mode_number(fields["install_mode"].strip("'")))


def _meson(tmp_path, path, *args):
    """Run the meson of this computer with ``path`` as PATH and nothing else of the caller"""
    env = {"PATH": path, "HOME": str(tmp_path), "LC_ALL": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.run(
        [sys.executable, "-m", "mesonbuild.mesonmain", *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        cwd=tmp_path,
        timeout=900,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout.decode("utf-8", "replace")


def _can_build(path):
    """True when meson and the programs that this project's build needs are here"""
    tools = ("ninja", "msgfmt", "rst2man")
    found = [shutil.which(tool, path=path) for tool in tools]
    return importlib.util.find_spec("mesonbuild") is not None and all(found)


def _file_lists():
    """%files line -> its entries in the spec file, with the macros replaced"""
    lists = {}
    entries = None
    for line in _read("virt-manager.spec.in").splitlines():
        if line.startswith("%files"):
            entries = lists.setdefault(line, [])
        elif entries is not None and line and not line.startswith("#"):
            for macro, value in MACROS.items():
                line = line.replace(macro, value)
            assert "%{" not in line, line
            entries.append(line)
    # %find_lang puts the translations into the list that "-f" adds
    lists[COMMON].append("/usr/share/locale/*/LC_MESSAGES/virt-manager.mo")
    return lists


def _user_texts():
    """[(file, string)] of every blueVM file with texts for a user, without the docstrings"""
    names = [name for name in _read("po/POTFILES").split() if "bluevm" in name]
    # The hook has texts of its own, and so has the window of polkit
    names += ["virtinst/bluevm/qemuhook.py", "data/bluevm/org.bluevm.host.policy.in"]
    texts = []
    for name in names:
        if not name.endswith(".py"):
            texts.append((name, _read(name)))
            continue
        nodes = list(ast.walk(ast.parse(_read(name))))
        first = [
            node.body[0].value
            for node in nodes
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef))
            and isinstance(node.body[0], ast.Expr)
        ]
        texts += [
            (name, node.value)
            for node in nodes
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and not any(node is docstring for docstring in first)
        ]
    return texts


def _owners(dest):
    """
    Installed path -> the %files lists that hold it, as rpmbuild sees them:
    an entry is a pattern, and a directory stands for all that is in it.
    Every entry must have something to pack.
    """
    owners = {}
    for directory, _names, files in os.walk(dest):
        for name in files:
            owners["/" + os.path.relpath(os.path.join(directory, name), dest)] = []
    for package, entries in _file_lists().items():
        for entry in entries:
            if entry.startswith(("%license ", "%doc ")):
                # From the source directory, not from the installation
                continue
            if entry.startswith("%dir "):
                assert os.path.isdir(dest + entry[len("%dir ") :]), entry
                continue
            matches = [name[len(dest) :] for name in glob.glob(glob.escape(dest) + entry)]
            packed = [
                path
                for path in owners
                if any(path == match or path.startswith(match + "/") for match in matches)
            ]
            assert packed, "%s: nothing is installed for %s" % (package, entry)
            for path in packed:
                owners[path].append(package)
    return owners


def _check_files(dest):
    """The three files are in place, with their modes and contents"""
    for path, (mode, text) in _package_files().items():
        st = os.lstat(dest + path)
        assert stat.S_ISREG(st.st_mode), path
        assert stat.S_IMODE(st.st_mode) == mode, path
        with open(dest + path, encoding="utf-8") as f:
            assert f.read() == text, path
    with open(dest + HELPER, encoding="utf-8") as f:
        assert f.readline() == "#!/usr/bin/python3 -IB\n"


def test_bluevm_policy_file_lists():
    # rpmbuild packs what these lists name; the helper goes with the files
    # that virt-manager and virt-install share
    lists = _file_lists()
    assert len(lists) == 3
    entries = lists[COMMON]
    start = entries.index(HELPER)
    assert entries[start : start + 3] == [HELPER, POLICY, TMPFILES]
    for package, others in lists.items():
        for path in _package_files():
            assert others.count(path) == (1 if package == COMMON else 0), (package, path)
    # In the file they follow the one comment about blueVM
    lines = _read("virt-manager.spec.in").splitlines()
    start = lines.index("%{_bindir}/bluevm-host")
    assert lines[start - 1].startswith("# blueVM: ")
    assert lines.index(COMMON) < start < lines.index("%files -n virt-install")


def test_bluevm_policy_guide():
    # guide-7: where bluevm-host sends a user whose record is gone. The guide
    # comes with the package, for the owner has nothing else, and it has the
    # section that the sentence names.
    match = re.fullmatch(
        r"See '(.+)' in (\S+\.md); the package puts it below /usr/share/doc\.",
        txn.removal_guide_text(),
    )
    heading, name = match.groups()
    names = [name, "BLUEVM-HOST-LAMPIRAN.md", "PANDUAN-WIZARD.md"]
    lines = [entry.split() for entry in _file_lists()[COMMON] if entry.startswith("%doc ")]
    assert ["%doc"] + ["docs/" + each for each in names] in lines
    guide, appendix, wizard = [_read("docs/" + each) for each in names]
    assert len(re.findall("^## .*%s" % re.escape(heading), guide, re.MULTILINE)) == 1
    # rpmbuild puts all into one directory, so the links between them work
    assert "](%s#" % names[1] in guide
    assert "](%s)" % names[0] in appendix
    assert "](%s)" % names[2] in guide
    assert "](%s#" % names[0] in wizard
    # One sentence for all: each place that names the section uses it
    assert [name for name, text in _user_texts() if heading in text] == ["virtinst/bluevm/txn.py"]


def test_bluevm_policy_rollback_last():
    # owner-09: which change --last means depends on what was done after it,
    # so no text sends a user there. remove-vfio is what gives the card back.
    texts = [text for _name, text in _user_texts()]
    assert {text for text in texts if "--last" in text} == {"--last"}
    assert any("sudo bluevm-host remove-vfio" in text for text in texts)


def test_bluevm_policy_install_text(tmp_path):
    # What data/bluevm/meson.build says, also on a computer without meson
    dest = str(tmp_path / "dest")
    _install_by_hand(dest)
    _check_files(dest)
    installed = [
        "/" + os.path.relpath(os.path.join(directory, name), dest)
        for directory, _names, files in os.walk(dest)
        for name in files
    ]
    assert sorted(installed) == sorted(_package_files())


@pytest.mark.parametrize("sbin_first", [False, True], ids=["usual PATH", "/usr/sbin first"])
def test_bluevm_policy_install_meson(tmp_path, sbin_first):
    # The PATH of root, and of an RPM build in a container, finds python3 in
    # /usr/sbin, which is a link to bin. No package provides that name, so a
    # wrapper that starts with it made the package impossible to install.
    path = "/usr/bin:/bin"
    if sbin_first:
        # Where /usr/sbin is a directory of its own, a link plays its part
        links = tmp_path / "sbin"
        links.mkdir()
        (links / "python3").symlink_to(PYTHON)
        path = "/usr/sbin:%s:%s" % (links, path)
    dest = str(tmp_path / "dest")
    if not _can_build(path):
        _install_by_hand(dest)
        _check_files(dest)
        return
    found = shutil.which("python3", path=path)
    assert os.path.samefile(found, PYTHON)
    assert (found == PYTHON) is not sbin_first

    build = str(tmp_path / "build")
    options = ["-Dtests=disabled", "-Dupdate-icon-cache=false", "-Dcompile-schemas=false"]
    _meson(tmp_path, path, "setup", build, TOPDIR, "--prefix=/usr", *options)
    _meson(tmp_path, path, "install", "-C", build, "--destdir", dest)
    _check_files(dest)
    # Every installed file belongs to exactly one package, and no list names
    # a file that is not there: rpmbuild refuses both
    owners = _owners(dest)
    assert not {name: lists for name, lists in owners.items() if len(lists) != 1}
    for name in _package_files():
        assert owners[name] == [COMMON]
    _check_installed_program(tmp_path, dest)
    for directory in (build, dest):
        shutil.rmtree(directory)


def _check_installed_program(tmp_path, dest):
    """bluevm-host starts from the installed files alone, with every subcommand's module"""
    pkgdir = DIRECTORIES["pkgdir"]
    with open(dest + HELPER, encoding="utf-8") as f:
        text = f.read()
    assert text.count('"%s"' % pkgdir) == 1
    script = tmp_path / "installed-bluevm-host"
    script.write_text(text.replace(pkgdir, dest + pkgdir), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-IB", str(script), "--version"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"},
        check=False,
    )
    # The version comes from the installed build.cfg; a checkout has none
    version = re.search(r"^  version: '([^']+)',$", _read("meson.build"), re.M).group(1)
    assert proc.stdout.decode("utf-8", "replace") == "bluevm-host %s\n" % version
    assert proc.returncode == 0
