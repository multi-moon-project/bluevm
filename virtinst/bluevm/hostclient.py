# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
The client of bluevm-host for the GUI, without GTK.

The GUI never runs as root. preview() runs bluevm-host as the user, or
through pkexec for what only root can read, and never changes the host.
apply() runs it through pkexec to make the change whose plan the user has
seen. Both return when bluevm-host has ended, so the GUI calls them in a
worker thread, which must live until they return.

The command line is a list of arguments, never a shell command, and holds
only the commands and options of SUBCOMMAND_ARGS, with every value checked
by the validators of hostcli. Anything else raises ValueError before a
program starts.

docs/rancangan/FASE4-BLUEVM-HOST.md, section 9.2, has the design.
"""

import argparse
import json
import os
import stat
import subprocess
import types

import virtinst

from ..buildconfig import BuildConfig
from ..logger import log
from . import hostcheck
from . import hostcli
from . import hostrun
from . import txn
from .hostfs import HostAccessForbidden, HostFS, tripwire_armed
from .hostrun import printable
from .hugepagecmd import PAGE_SIZES
from .plan import PROFILE_BALANCED, PROFILE_DEFAULT

PKEXEC = "/usr/bin/pkexec"
# Seconds. Only runs without root have a limit: ending bluevm-host while it
# changes the boot configuration could leave a host that does not start.
PREVIEW_TIMEOUT = 120

# The exit statuses of pkexec itself, which bluevm-host never uses
_EXIT_DISMISSED = 126
_EXIT_NOT_AUTHORIZED = 127
# The last line of some errors of pkexec; the one before it says what is wrong
_PKEXEC_CLOSING_LINE = "This incident has been reported."


def _one_of(*choices):
    """A validator that accepts only these texts"""

    def check(text):
        if text not in choices:
            raise argparse.ArgumentTypeError("%r is not one of %s" % (text, ", ".join(choices)))
        return text

    return check


# What the GUI may pass to each subcommand: option -> the validator of its
# value, None for a flag. "TXID" stands for the argument without an option,
# and "hugepages" has one table for each of its actions.
SUBCOMMAND_ARGS = {
    "check": {"--setup-only": None},
    "history": {"TXID": hostcli.txid_arg},
    "hugepages": {
        "status": {},
        "alloc": {
            "--profile": _one_of(PROFILE_DEFAULT, PROFILE_BALANCED),
            "--gib": hostcli.gib_arg,
            "--page-size": _one_of(*PAGE_SIZES),
        },
        "free": {"--stale": None},
    },
    "install-hooks": {},
    "remove-hooks": {},
    "remove-vfio": {},
    "rollback": {"TXID": hostcli.txid_arg, "--last": None, "--abandon": None},
    "setup-iommu": {"--iommu-pt": None},
    "setup-looking-glass": {},
    "setup-vfio": {"--gpu": hostcli.bdf_arg},
}
# These commands need exactly one of the arguments
_EXACTLY_ONE = {"hugepages alloc": ("--profile", "--gib"), "rollback": ("TXID", "--last")}
# These commands only read. They make no plan and have no --dry-run or --yes
_READ_ONLY = ("check", "history", "hugepages status")
# ... and this is what they can do without root
_UNPRIVILEGED_READS = (["check", "--setup-only"], ["history"], ["hugepages", "status"])

# CheckResult.action -> True when the GUI may offer to run that command.
# setup-vfio waits until the way back from a host without a display has been
# tried on real hardware (H-9, SEC-21). No check offers setup-looking-glass:
# the owner starts it in a terminal (FASE5 section 6).
GUI_ACTIONS = {
    "install-hooks": True,
    "rollback": True,
    "setup-iommu": True,
    "setup-looking-glass": False,
    "setup-vfio": False,
}


class HelperUnavailable(Exception):
    """bluevm-host cannot run, or gave no answer in time; the text is translated"""


class HelperResult:
    """
    How a run of bluevm-host ended. ``data`` is the JSON object that it
    printed, or None. ``cancelled`` and ``not_authorized`` mean that pkexec
    did not start it, so nothing has changed. The GUI shows ``message``
    first, when there is one: an exit status of 0 alone is no success.
    """

    __slots__ = ("exit_code", "data", "stderr", "cancelled", "not_authorized")

    def __init__(self, exit_code, data=None, stderr="", cancelled=False, not_authorized=False):
        self.exit_code = exit_code
        self.data = data
        self.stderr = stderr
        self.cancelled = cancelled
        self.not_authorized = not_authorized

    def __repr__(self):
        return "<HelperResult exit_code=%s cancelled=%s not_authorized=%s>" % (
            self.exit_code,
            self.cancelled,
            self.not_authorized,
        )

    @property
    def message(self):
        """
        The translated text that says why there is no answer, or the error
        that the answer holds; None for an answer without an error. What a
        plan refuses is no error: the plan lists it.
        """
        if self.cancelled:
            return _("Authentication was cancelled.")
        if self.not_authorized:
            text = _("Not authorized, or pkexec is missing.")
        elif self.data is None:
            text = _("bluevm-host gave no usable answer (exit status %d).") % self.exit_code
        else:
            return (self.data.get("error") or {}).get("message")
        line = _last_line(self.stderr)
        if not line:
            return text
        return _("%(problem)s Details: %(line)s") % {"problem": text, "line": line}


def _last_line(stderr):
    """The last line of ``stderr`` that can be a reason, or an empty text"""
    lines = [line.strip() for line in hostcli.text_lines(stderr)]
    lines = [line for line in lines if line and line != _PKEXEC_CLOSING_LINE]
    lines = [line for line in lines if not line.startswith(hostcli.PROGRESS_PREFIX)]
    return printable(lines[-1]) if lines else ""


################
# Command line #
################


def helper_path(privileged, srcdir=None, prefix=None, trusted_uid=0, environ=None, fs=None):
    """
    (path, from_source) of the bluevm-host that belongs to this blueVM, or
    HelperUnavailable.

    In a source tree (``srcdir``, by default the one that virtinst comes
    from) it is ./bluevm-host. Whoever can write there would be root with
    it, so a privileged run needs the opt-in of the developer. Otherwise it
    is <prefix>/bin/bluevm-host, which only root may be able to change.
    """
    if srcdir is None and prefix is None and BuildConfig.running_from_srcdir:
        srcdir = os.path.dirname(os.path.dirname(os.path.abspath(virtinst.__file__)))
    if srcdir is not None:
        environ = os.environ if environ is None else environ
        if privileged and environ.get("BLUEVM_DEV_PKEXEC") != "1":
            raise HelperUnavailable(
                _(
                    "blueVM is running from a source tree; set BLUEVM_DEV_PKEXEC=1 to run "
                    "this checkout as root."
                )
            )
        return os.path.join(srcdir, "bluevm-host"), True

    path = os.path.join(BuildConfig.prefix if prefix is None else prefix, "bin", "bluevm-host")
    # The two fields of a HostEnv that code_trusted() looks at
    env = types.SimpleNamespace(hostfs=HostFS("/") if fs is None else fs, trusted_uid=trusted_uid)
    try:
        mode = env.hostfs.lstat(path).st_mode
    except (OSError, ValueError):
        mode = 0
    executable = mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    if not stat.S_ISREG(mode) or not executable or not hostrun.code_trusted(env, path):
        raise HelperUnavailable(
            _("%(path)s is missing, or it is not a program that only root can change.")
            % {"path": path}
        )
    return path, False


def _checked_value(name, check, text):
    """What the validator ``check`` makes of ``text``, or ValueError"""
    try:
        return str(check(text))
    except (argparse.ArgumentTypeError, TypeError) as e:
        raise ValueError("%s: %s" % (name, e)) from None


def _command_line(subcommand, args):
    """
    (command, words): the command, such as "check" or "hugepages alloc", and
    its command line with every value checked. ValueError for anything that
    SUBCOMMAND_ARGS does not hold.
    """
    args = list(args)
    words = [subcommand]
    if not all(isinstance(word, str) for word in words + args):
        raise ValueError("bluevm-host takes only texts: %r" % (words + args))
    options = SUBCOMMAND_ARGS.get(subcommand)
    if subcommand == "hugepages":
        words += args[:1]
        options = options.get("".join(args[:1]))
        args = args[1:]
    command = " ".join(words)
    if options is None:
        raise ValueError("%r is no command of bluevm-host" % command)
    given = set()
    rest = iter(args)
    for word in rest:
        name = word if word.startswith("-") else "TXID"
        if name not in options or name in given:
            raise ValueError("bluevm-host %s does not take %r here" % (command, word))
        given.add(name)
        check = options[name]
        if name != "TXID":
            words.append(name)
            # No validator accepts the empty text that stands for a missing value
            word = next(rest, "") if check else word
        if check:
            words.append(_checked_value(name, check, word))
    choices = _EXACTLY_ONE.get(command)
    if choices and len(given.intersection(choices)) != 1:
        raise ValueError("bluevm-host %s needs one of %s" % (command, ", ".join(choices)))
    return command, words


def build_argv(subcommand, args, privileged, digest=None, helper=None):
    """
    The argument list that runs ``subcommand`` with ``args``, through pkexec
    when ``privileged``. With ``digest`` it changes the host if the plan
    still has that digest; without one it never does. ValueError for a run
    that the GUI may not start.
    """
    command, words = _command_line(subcommand, args)
    if digest is not None:
        if command in _READ_ONLY or not privileged:
            raise ValueError("There is no plan to confirm in %r" % " ".join(words))
        digest = _checked_value("--expect-plan", hostcli.digest_arg, digest)
        words += ["--yes", "--json", "--expect-plan", digest]
    elif command not in _READ_ONLY:
        words += ["--dry-run", "--json"]
    elif privileged or words in _UNPRIVILEGED_READS:
        words += ["--json"]
    else:
        raise ValueError("%r needs root" % " ".join(words))
    if helper is None:
        helper, _from_source = helper_path(privileged)
    if privileged:
        # Without its own agent pkexec never asks on the terminal of the GUI
        return [PKEXEC, "--disable-internal-agent", helper] + words
    return [helper] + words


###########
# Running #
###########


def _child_environ():
    """
    The whole environment of bluevm-host: a fixed PATH and the locale of
    the caller. pkexec does not run at all with a value that holds "/", "%"
    or "..", so such a value is left out.
    """
    environ = {"PATH": "/usr/bin:/bin"}
    for name, value in os.environ.items():
        if name in ("LANG", "LANGUAGE") or name.startswith("LC_"):
            if not any(part in value for part in ("/", "%", "..")):
                environ[name] = value
    return environ


def default_spawn(argv, **kwargs):
    """subprocess.run(), except in the test suite, where each test passes its own spawn"""
    if tripwire_armed():
        raise HostAccessForbidden("The default spawn of hostclient would start %s" % argv[0])
    return subprocess.run(argv, check=False, **kwargs)


def _run(argv, privileged, spawn):
    """The HelperResult of ``argv``, or HelperUnavailable when it did not start or answer"""
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": _child_environ(),
    }
    if not privileged:
        kwargs["timeout"] = PREVIEW_TIMEOUT
    log.debug("Running %s", " ".join(argv))
    try:
        proc = (spawn or default_spawn)(argv, **kwargs)
    except subprocess.TimeoutExpired:
        raise HelperUnavailable(
            _("bluevm-host did not answer within %d seconds.") % PREVIEW_TIMEOUT
        ) from None
    except OSError as e:
        if isinstance(e, PermissionError) and e.filename is None:
            # Not about the program file: the client failed while it waited, and
            # subprocess.run() could not end the helper, which runs as root.
            # The helper ran to its end, but its answer is lost.
            raise
        if privileged and isinstance(e, FileNotFoundError):
            return HelperResult(_EXIT_NOT_AUTHORIZED, stderr=str(e), not_authorized=True)
        raise HelperUnavailable(_("Could not start bluevm-host: %s") % printable(e)) from e
    stderr = proc.stderr.decode("utf-8", "replace")
    log.debug("bluevm-host ended with exit status %s, stderr %r", proc.returncode, stderr)
    if privileged and proc.returncode in (_EXIT_DISMISSED, _EXIT_NOT_AUTHORIZED):
        return HelperResult(
            proc.returncode,
            stderr=stderr,
            cancelled=proc.returncode == _EXIT_DISMISSED,
            not_authorized=proc.returncode == _EXIT_NOT_AUTHORIZED,
        )
    return HelperResult(proc.returncode, data=_answer(proc.stdout), stderr=stderr)


def _answer(stdout):
    """The JSON object that bluevm-host printed, or None"""
    try:
        data = json.loads(stdout)
    except (ValueError, RecursionError) as e:
        log.debug("No JSON from bluevm-host: %s", e)
        return None
    if not isinstance(data, dict) or data.get("format") != hostcli.JSON_FORMAT:
        log.debug("Unknown JSON from bluevm-host")
        return None
    return data


def preview(subcommand, args, spawn=None, privileged=False):
    """
    Run a command that only reads, or the dry run of one that changes the
    host, and return its HelperResult. ``privileged`` runs it through
    pkexec, which asks for the password, for what a normal user cannot
    read: "check" with the hook, or the plan of a rollback.
    """
    return _run(build_argv(subcommand, args, privileged), privileged, spawn)


def apply(subcommand, args, digest, spawn=None):
    """
    Change the host through pkexec and return the HelperResult. ``digest``
    is that of the plan that the user has seen; if the plan is another one
    now, nothing changes, the exit status is 10 and the answer has the new
    plan. There is no time limit, and nothing here ends the helper.

    After ValueError or HelperUnavailable nothing has changed. After any
    other error, such as a PermissionError, the outcome is unknown: the
    client failed while it waited, and when the error arrives the helper
    has ended and its answer is lost. The journal (read_history()) tells
    what happened; "hugepages" is not in it, but has its own "status".
    """
    if digest is None:
        raise ValueError("A change needs the digest of its plan")
    return _run(build_argv(subcommand, args, True, digest=digest), True, spawn)


def check_results(data):
    """
    The CheckResults in ``data``, the answer to "check", so that the GUI
    can count them together with its own. KeyError for an answer without
    results, which has a HelperResult.message instead.
    """
    return [
        hostcheck.CheckResult(
            item["id"],
            item["status"],
            item["title"],
            item["detail"],
            advice=item["advice"],
            action=item["action"],
            note=item["note"],
        )
        for item in data["results"]
    ]


def read_history(hostfs):
    """
    The transactions in the journal as txn.parse_journal() gives them, []
    when there is no journal. It needs no root. txn.JournalUnreadable when
    the journal cannot be read.
    """
    try:
        data = hostfs.read_bytes(txn.JOURNAL)
    except (FileNotFoundError, NotADirectoryError):
        return []
    except (OSError, ValueError) as e:
        raise txn.JournalUnreadable(
            _("%(path)s cannot be read: %(error)s") % {"path": txn.JOURNAL, "error": printable(e)}
        ) from e
    return txn.parse_journal(data)
