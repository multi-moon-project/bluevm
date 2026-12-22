# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
CPU list helpers.

A CPU list is the text format of Linux sysfs files such as
/sys/devices/cpu_core/cpus and of libvirt cpuset attributes, for example
"0-3,8,10-11". libvirt also accepts "^N" to remove CPUs from the set.
"""

import re

# A CPU number: ASCII digits only. int() alone would also take "+3", "1_0",
# " 3" and non-ASCII digits.
_NUMBER_RE = re.compile(r"[0-9]+")
# str.strip() without arguments would also drop non-ASCII spaces
_SPACES = " \t\n\r\x0b\x0c"


def _invalid(text):
    return ValueError(_("Invalid CPU list '%s'") % text)


def _parse_number(number, text):
    if not _NUMBER_RE.fullmatch(number):
        raise _invalid(text)
    return int(number)


def _parse_range(part, text):
    start, sep, end = part.partition("-")
    if not sep:
        end = start
    first = _parse_number(start, text)
    last = _parse_number(end, text)
    if last < first:
        raise _invalid(text)
    return range(first, last + 1)


def parse_cpulist(text):
    """
    Parse a CPU list and return the CPU ids as a sorted list without
    duplicates.

    Items are separated by commas and can be "N", "N-M", "^N" or "^N-M",
    where N and M are ASCII decimal numbers. Exclusions apply to the whole
    list, wherever they appear. Whitespace around the text and around items
    is ignored, and an empty or None text gives [].
    Anything else raises ValueError, including the Linux stride syntax
    "N-M:S" and whitespace inside an item such as "1- 3".
    """
    text = (text or "").strip(_SPACES)
    if not text:
        return []

    included = set()
    excluded = set()
    for part in text.split(","):
        part = part.strip(_SPACES)
        target = included
        if part.startswith("^"):
            target = excluded
            part = part[1:]
        if not part:
            raise _invalid(text)
        target.update(_parse_range(part, text))
    return sorted(included - excluded)


def format_cpulist(cpus):
    """
    Format CPU ids as a compact CPU list: [0, 1, 2, 3, 8] gives "0-3,8".
    Duplicates are dropped and the output is sorted. No CPUs gives "".
    """
    ranges = []
    for cpu in sorted({int(cpu) for cpu in cpus}):
        if ranges and cpu == ranges[-1][1] + 1:
            ranges[-1][1] = cpu
        else:
            ranges.append([cpu, cpu])
    return ",".join(
        str(first) if first == last else "%d-%d" % (first, last) for first, last in ranges
    )
