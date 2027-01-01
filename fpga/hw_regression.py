#!/usr/bin/env python3

#    Copyright 2026 Two Sigma Open Source, LLC
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

"""Run board applications and Linux boots, then check DDR ECC state.

Apps rebuild and load through JTAG; UART checks and score gates determine pass.
CoreMark runs both data sets for each compiler setting and environment. Record
sessions make three passes over the table and retain every run. In each pass,
the Debian variants follow the boot and its checks.
Interactive diagnostics and apps needing a 10G link partner are excluded.
The ``debug_port`` stage checks DMI hard reset, halt, dpc and resume through
OpenOCD (requiring a DTM that clears DMI capture on ``dmihardreset``),
and confirms the hart is running in a separate OpenOCD process. The stage runs
when ``FROST_JTAG_SERIAL`` names the JTAG cable and reports skipped otherwise.
``perf_off_test`` requires a bitstream built without ``--perf-counters``.
``irq_take_hold_test`` checks timer interrupt progress and LR/SC in low BRAM.
It uses the normal UART verdict and stage timeout.

Linux preflight reads ``fpga/site.env`` and environment overrides before board
access, unpacks the initramfs with ``unmkinitramfs``, and requires every
``frost_net10g`` module copy inside it to report the expected version via
``modinfo -F version``. Setup errors report ``ENV_FAIL``. Where the
controller has a JTAG ECC window, the last stage checks it after all
traffic.

Run natively: ``./fpga/hw_regression.py --board x3 [stage ...]``.
See ``fpga/README.md`` and ``docs/ubuntu_nfsroot.md`` for setup and limits.
"""

import argparse
import collections
import fcntl
import hashlib
import ipaddress
import os
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_DEFAULT = SCRIPT_DIR.parent

sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(SCRIPT_DIR / "common"))
sys.path.insert(0, str(SCRIPT_DIR / "load_software"))
sys.path.insert(0, str(REPO_DEFAULT / "sw" / "apps"))
sys.path.insert(0, str(REPO_DEFAULT / "linux"))
sys.path.insert(0, str(REPO_DEFAULT))
from fpga import coremark_results as cm  # noqa: E402
from ddr_ecc.ddr_ecc_status import ECC_WINDOW_DESIGNS  # noqa: E402
from debian_kernel import (  # noqa: E402
    INITRAMFS_COUNTER_TOKEN,
    KERNEL_BANNER,
    KERNEL_RELEASE,
    MEMERR,
    build_module_bytes,
    kernel_image,
)
from hw_defaults import (  # noqa: E402
    CPU_ECC_READER_BOARDS,
    DEFAULT_SERIALS,
    DEFAULT_TARGETS,
    DEFAULT_TIMEOUTS,
)
from fpga.load_software.load_software import (  # noqa: E402
    BOARD_CONFIG,
    CPU_CLK_ENV,
    MATRIX_TEST_APPS,
    SUPPORTED_VEC_STATE_VLENS,
    SUPPORTED_VECTOR_VLENS,
    VEC_ADVERTISE_APPS,
    VEC_VLEN_APPS,
    VECTOR_UNIT_APPS,
    board_clock_freq,
    board_vector_config,
    enabled_matrix_tests,
    valid_apps_for_board,
)
from software_registry import COREMARK_PRO_APP_NAMES  # noqa: E402
from sw.apps.coremark_report import CRCS  # noqa: E402
from fpga.coremark_console import (  # noqa: E402
    CoreMarkReport,
    parse_bare_coremark_report,
    parse_linux_coremark_report,
)
from sweep_coremark_pro import (  # noqa: E402
    LOAD_COMPLETE_SENTINEL,
    configure_serial,
    drain,
    finish_loader,
    read_available,
    serial_holders,
)
import zvvm  # noqa: E402
from vcu118_metadata import (  # noqa: E402
    DEFAULT_RVY,
    VCU118_VECTOR_CLOCK_FREQ,
    fdt_cpu_isa_info,
    read_vcu118_bitstream_metadata,
    verify_dtb_vector_config,
)

# CoreMark-PRO totals keyed by (board, CPU clock in Hz).
BASELINE_SCORES: dict[tuple[str, int], float] = {
    ("x3", 161_132_812): 139.92,
    # The 2026-10-13 measurement on f88a828521 is a lower bound for the
    # current design.
    ("x3", 322_265_625): 91.15,
}

# Allow for predictor state across resets. Linux also measures scheduling
# and interrupt time.
BARE_COREMARK_TOLERANCE_PCT = 0.5
DEFAULT_SCORE_TOLERANCE_PCT = 1.0

# Stages that need special handling in the runner.
SWEEP_STAGE = "coremark_pro"
LINUX_STAGE = "linux_boot"
WALK_STAGE = "ddr_walk"
ECC_STAGE = "ddr_ecc"
DEBUG_STAGE = "debug_port"

# The debug transport check runs OpenOCD against the board's JTAG cable and
# needs the cable's serial number (the two FT4232H bridges on the X3 look
# alike), so it runs only when FROST_JTAG_SERIAL is set and is reported as
# skipped otherwise. OpenOCD and Vivado's hw_server cannot share the cable;
# hw_server exits on its own a while after its last client.
JTAG_SERIAL_ENV = "FROST_JTAG_SERIAL"
OPENOCD_ENV = "OPENOCD"
DEBUG_CONFIGS = {"x3": Path("fpga/debug/openocd_x3.cfg")}
DEBUG_SCRIPT = Path("fpga/debug/hw_debug_check.tcl")
DEBUG_TIMEOUT_S = 60.0
DEBUG_RECOVERY_TIMEOUT_S = 30.0
DEBUG_CABLE_WAIT_S = 180.0
DEBUG_LOCK = Path(tempfile.gettempdir()) / "frost_cache_counters.lock"
SKIP_STATUS = "SKIPPED"
# dtmcs: version 1 (spec 0.13/1.0 DTM), 7 address bits, no sticky DMI error.
DTMCS_EXPECTED = (1, 7, 0)
# hartinfo: nscratch 2, dataaccess 0, datasize 1, dataaddr 0x7b4 (debug_module.sv).
HARTINFO_EXPECTED = 0x002017B4

# Read the DDR4 controller over JTAG after all application traffic. A clean
# report means checking is enabled and no ECC errors are recorded. A dirty
# report includes the first captured failing address.
ECC_STAGE_SCRIPT = "./fpga/ddr_ecc/ddr_ecc_status.py"
ECC_STAGE_TIMEOUT_S = 600.0
# ddr_ecc_status.py exits 2 for a dirty report and 1 for a read that failed.
ECC_DIRTY_EXIT = 2

# Two greetings prove boot and the one-second timer; no pass marker is printed.
HELLO_GREETING = "Frost: Hello, world!"
HELLO_MIN_GREETINGS = 2

# A returned probe proves every byte crossed UART RX and TX.
ECHO_PROMPT = "frost> "
ECHO_PROBE = "FROST_HW_REGRESSION_ECHO_PROBE"
ECHO_EXPECTED = f'You typed: "{ECHO_PROBE}" ({len(ECHO_PROBE)} chars)'

# Include building/loading the ROM, DDR preparation, flash reads and CRC checks.
BOOTROM_TIMEOUT_S = 600.0
BOOTROM_START = "FROST Core Boot ROM v1.0 (On-Chip BRAM @ 0x00000000)"
BOOTROM_MILESTONES = (
    (
        "ROM FSBL CRC verification",
        re.compile(
            r"^\[BOOTROM\] FSBL CRC-32 verified \(0x[0-9a-fA-F]{8}\)\. "
            r"Jumping to 0x00004000\.\.\.\n",
            re.MULTILINE,
        ),
    ),
    (
        "FSBL verified boot chain",
        re.compile(
            r"^\[FSBL\] Boot chain ready: OpenSBI @ 0x80000000 -> "
            r"U-Boot @ 0x80200000 \(DTB @ 0x82200000\)\n",
            re.MULTILINE,
        ),
    ),
    (
        "FSBL handoff",
        re.compile(
            r"^\[FSBL\] Handing off to OpenSBI \+ U-Boot Proper in DRAM\.\.\.\n",
            re.MULTILINE,
        ),
    ),
    ("U-Boot banner", re.compile(r"^U-Boot \d{4}\.\d{2}[^\n]*\n", re.MULTILINE)),
    ("U-Boot prompt", re.compile(r"^frost=> \Z", re.MULTILINE)),
)
BOOTROM_FAILURE_RE = re.compile(
    r"(?:\[(?:BOOTROM|FSBL)\] HALT:"
    r"|\[BOOTROM\] (?:No valid FSBL header|Invalid FSBL bounds|FSBL CRC-32 mismatch!)"
    r"|\[FSBL\] (?:DRAM verify failed|Invalid (?:OpenSBI|DeviceTree|U-Boot) header)"
    r"|\[FSBL\] Loading [^\r\n]* FAIL \(exp="
    r"|<<FAIL>>|<<TRAP>>|### ERROR ### Please RESET the board ###"
    r"|\bsbi_trap_error:|Unhandled exception(?: code)?:"
    r"|\binit_coldboot: [^\r\n]* failed \(error "
    r"|\bError -?\d+ getting MISA XLEN)"
    r"[^\r\n]*"
)

# --- Linux stage: Ubuntu and Debian NFS roots over the NIC -------------------
#
# The Linux regression boots a named root over NFS. CI uses the test initramfs.
#
# The site supplies the NFS export and board IP in SITE_ENV_FILE or the
# environment, which takes precedence. Default kernel and initramfs paths use
# the pinned release. See docs/ubuntu_nfsroot.md for root setup.
LINUX_NFSROOT_ENV = "FROST_LINUX_NFSROOT"
LINUX_IP_ENV = "FROST_LINUX_IP"
LINUX_KERNEL_ENV = "FROST_LINUX_KERNEL"
LINUX_INITRD_ENV = "FROST_LINUX_INITRD"
LINUX_DTB_ENV = "FROST_LINUX_DTB"
LINUX_EXTRA_BOOTARGS_ENV = "FROST_LINUX_EXTRA_BOOTARGS"
UBUNTU_RELEASE = "7.0.0-43-generic"
LINUX_DISTRIBUTIONS = {"ubuntu": "Ubuntu 26.04", "debian": "Debian GNU/Linux"}
LINUX_NAMED_TIMEOUTS = {"ubuntu": 2200.0, "debian": 2100.0}
LINUX_SYSTEM_MARKER = "FROST_LINUX_SYSTEM"
# Masked on the kernel command line so periodic jobs stay off CoreMark.
LINUX_MASKED_UNITS = (
    "apt-daily.timer",
    "apt-daily-upgrade.timer",
    "dpkg-db-backup.timer",
    "e2scrub_all.timer",
    "fstrim.timer",
    "logrotate.timer",
    "systemd-tmpfiles-clean.timer",
    "cron.service",
    "crond.service",
    "atd.service",
    "anacron.service",
    "anacron.timer",
)
# Required site settings; kernel, initramfs, and DTB paths have defaults.
LINUX_ROOT_ENV_VARS = (
    LINUX_NFSROOT_ENV,
    LINUX_IP_ENV,
)
LINUX_DERIVED_ENV_VARS = (
    LINUX_KERNEL_ENV,
    LINUX_INITRD_ENV,
    LINUX_DTB_ENV,
)
LINUX_SYSTEM_VARS = (
    *LINUX_ROOT_ENV_VARS,
    *LINUX_DERIVED_ENV_VARS,
    "FROST_LINUX_NET10G_VERSION",
    "FROST_LINUX_MEMERR_VERSION",
)
SITE_ENV_FILE = SCRIPT_DIR / "site.env"


def linux_system_var(system: str, key: str) -> str:
    """Give a setting its distribution-specific environment key."""
    return f"FROST_LINUX_{system.upper()}_{key.removeprefix('FROST_LINUX_')}"


def read_site_env(path: Path | None = None) -> dict[str, str]:
    """Read allowed ``NAME=value`` settings from the optional site file.

    Accept the common and per-system Linux settings. Ignore blank lines,
    comments, malformed lines, and other names.
    """
    # Resolved per call, not bound as a default, so SITE_ENV_FILE can be
    # pointed elsewhere.
    path = SITE_ENV_FILE if path is None else path
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    wanted = set(LINUX_ROOT_ENV_VARS) | set(LINUX_DERIVED_ENV_VARS)
    wanted.update(
        linux_system_var(system, key)
        for system in LINUX_DISTRIBUTIONS
        for key in LINUX_SYSTEM_VARS
    )
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, separator, value = line.partition("=")
        name = name.strip()
        if separator and name in wanted:
            values[name] = value.strip().strip('"').strip("'")
    return values


# Report setup failures as ENV_FAIL so they cannot be mistaken for RTL failures.
ENV_NOT_READY = "environment not ready (not a board failure)"
ENV_FAIL_STATUS = "ENV_FAIL"


class LinuxEnvironmentError(RuntimeError):
    """The operator's NFS root cannot be booted from this host.

    Raised by ``linux_root_from_env`` and ``linux_root_preflight``; the message
    starts with ``ENV_NOT_READY`` and names the fix. The message never carries
    the configured JTAG cable serial.
    """

    def __init__(self, message: object = "", *args: object) -> None:
        """Store the message with the cable serial masked."""
        super().__init__(mask_serial(str(message)), *args)


# Strip terminal escapes before matching console output: bracketed-paste
# controls and systemd colours can precede the text an anchored pattern needs.
# Match CSI, OSC, and two-character escapes. Stop OSC at a newline so an
# incomplete escape cannot swallow the next line.
ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b\n]*(?:\x07|\x1b\\)?|[@-Z\\-_])"
)


def console_text(serial_buf: str) -> str:
    """Return a UART capture with terminal escape sequences removed."""
    return ANSI_ESCAPE_RE.sub("", serial_buf)


# Healthy kernel logs can contain ERROR. Require the pinned kernel banner,
# Debian's name, and a console login instead of the bare-metal word rule.
# The banner's trailing space prevents matching a longer release with the
# same prefix. Match the distribution name alone so ANSI greeting escapes
# do not affect detection; systemd readiness is checked separately.
DEBIAN_OS_NAME = "Debian GNU/Linux"
LINUX_LOGIN_PROMPT = "login: "
LINUX_SUCCESS_MARKERS = (KERNEL_BANNER, DEBIAN_OS_NAME, LINUX_LOGIN_PROMPT)
LINUX_FAILURE_MARKERS = ("<<TRAP>>", "Kernel panic", "Oops", "BUG:", "Kernel BUG")
LINUX_SHELL_PROMPT = "# "

# Quiet modprobe leaves the driver's probe message (frost_net10g.c, netdev_info)
# as the load check before login. It does not identify the kernel release on its
# own, so also check the boot banner.
LINUX_DRIVER_LINE = "FROST net10g, IRQ "
# Authoritative runtime driver check: read /sys/module/frost_net10g/version from
# the booted system after the prompt and before the network test. printf keeps
# ``FROST_DRIVER_VERSION=`` out of the echoed command so terminal wraps never
# match it.
LINUX_DRIVER_VERSION_PATH = "/sys/module/frost_net10g/version"
LINUX_DRIVER_VERSION_TOKEN = "FROST_DRIVER_VERSION"
LINUX_DRIVER_VERSION_MISSING = "MISSING"
LINUX_DRIVER_VERSION_COMMAND = (
    f"v=$(cat {LINUX_DRIVER_VERSION_PATH} 2>/dev/null) && "
    f'printf "%s=%s\\n" {LINUX_DRIVER_VERSION_TOKEN} "$v" || '
    f'printf "%s={LINUX_DRIVER_VERSION_MISSING}\\n" {LINUX_DRIVER_VERSION_TOKEN}'
)
LINUX_DRIVER_VERSION_RE = re.compile(
    r"^\r*" + LINUX_DRIVER_VERSION_TOKEN + r"=([^\r\n]*)\r*\n", re.MULTILINE
)

# The stress payload. Debian's root does not start it, so the stage types it at
# the shell and requires the token after the login prompt. Use the absolute
# path to select the program installed by preflight.
LINUX_TOKEN = "FROST_USERSPACE_STRESS_PASS"
LINUX_TOKEN_FAIL = "FROST_USERSPACE_STRESS_FAIL"
LINUX_ROOT_BIN = "/usr/local/bin"
LINUX_STRESS_COMMAND = f"{LINUX_ROOT_BIN}/frost_stress --boot"

# Require the packed export as / over NFSv3. Parse raw fstype, source, and
# comma-separated options; ``vers=3`` must be a whole option, not ``mountvers=3``.
LINUX_ROOT_MOUNT_COMMAND = "findmnt -rno FSTYPE,SOURCE,OPTIONS /"
# Require a newline; ``$`` would also match an incomplete line at the buffer end.
LINUX_ROOT_MOUNT_RE = re.compile(
    r"^\r*(nfs\d*)[ \t]+(\S+)[ \t]+(\S+)[ \t\r]*\n", re.MULTILINE
)
LINUX_ROOT_MOUNT_VERS = "vers=3"
# Bound systemd startup, then print failed units, their results and the state.
# ``state=`` distinguishes output from the echoed ``state=$(...)`` command,
# even when the terminal wraps it.
LINUX_SYSTEMD_WAIT_S = 300
# ``--no-pager``, because a long enough list of failed units would otherwise
# open a pager on this console, which reads the input the stage has typed ahead.
# The sentinel permits a unit count only after the entire listing is consumed.
LINUX_SYSTEMD_COMMAND = (
    f"timeout {LINUX_SYSTEMD_WAIT_S} systemctl is-system-running --wait "
    ">/dev/null; "
    "echo systemd-check; "
    "failed=$(systemctl --failed --no-legend --plain --no-pager); listed=$?; "
    "printf '%s\\n' \"$failed\"; "
    "printf '%s\\n' \"$failed\" systemd-list-end | { "
    "count=0; while read -r unit rest; do "
    '[ "$unit" = systemd-list-end ] && break; '
    '[ -z "$unit" ] && continue; '
    "count=$((count+1)); "
    'result=$(systemctl show -p Result --value "$unit") || result=unknown; '
    'echo failed_unit="$unit" result="$result"; done; '
    '[ "$unit" = systemd-list-end ] && echo failed_count=$count; }; '
    "echo failed_list_status=$listed; "
    "echo state=$(systemctl is-system-running)"
)
LINUX_SYSTEMD_RUNNING = "running"
# Degraded is accepted only for session scopes whose result is resources.
# Require a newline so a partial ``state=running`` cannot be read as ``state=r``.
LINUX_SYSTEMD_STATE_RE = re.compile(r"^\r*state=(\w+)[ \t\r]*\n", re.MULTILINE)

# frost_stress reads SBI PMU cycle and instret counters through perf_event_open,
# measuring a child from exec to exit without a target ``perf`` binary.
LINUX_COUNTER_EVENTS = ("cycles", "instret")
LINUX_COUNTER_COMMAND = f"{LINUX_ROOT_BIN}/frost_stress --counters"
LINUX_COUNTER_LINE = f"{INITRAMFS_COUNTER_TOKEN}:"
LINUX_COUNTER_RE = re.compile(
    LINUX_COUNTER_LINE + r"((?: \w+=[\w.+-]+)+) verdict=PASS", re.MULTILINE
)
# End capture on counter failure instead of waiting for a pass until timeout.
LINUX_COUNTER_FAIL_RE = re.compile(
    LINUX_COUNTER_LINE + r"(?: \w+=[\w.+-]+)* verdict=FAIL", re.MULTILINE
)

# The unqualified Debian setup stages the memory error module beside its
# programs. Named roots use their DKMS module. Check the scrub self-test and
# an accelerated RAM patrol, allowing up to LINUX_MEMERR_PATROL_WAITS
# one-second sleeps for a pass, then reload with the daily default.
# Hardware error counts must stay zero. The self-test accounts for 64 scrubbed
# lines and one skipped MMIO request on the pinned kernel's 4 KiB pages.
# Collect both raw poll counts. The counter stops at its maximum even while
# the reader remains active.
# Digits after ``active=`` distinguish output from the echoed command.
LINUX_MEMERR_TOKEN = "FROST_MEMERR"
LINUX_MEMERR_POLL_MAX = (1 << 32) - 1
# The batch and time limits stretch an accelerated pass over the X3's 1 GiB to
# about 80 s.
LINUX_MEMERR_PATROL_WAITS = 150
LINUX_MEMERR_SELFTEST_PASS = "FROST_MEMERR_SELFTEST_PASS"
LINUX_MEMERR_SELFTEST_RE = re.compile(
    r"^\r*" + LINUX_MEMERR_SELFTEST_PASS + r"[ \t\r]*\n", re.MULTILINE
)
LINUX_MEMERR_MODULE = f"{LINUX_ROOT_BIN}/{MEMERR.name}.ko"
LINUX_MEMERR_DEVICE = (
    f"/sys/bus/platform/drivers/{MEMERR.name}/40021000.memory-controller"
)
LINUX_MEMERR_COMMAND = (
    f"rmmod {MEMERR.name} 2>/dev/null; "
    f"if insmod {LINUX_MEMERR_MODULE} patrol_seconds=10; then "
    "mountpoint -q /sys/kernel/debug || mount -t debugfs debugfs /sys/kernel/debug; "
    f"d={LINUX_MEMERR_DEVICE}; p=$(cat $d/ecc_polls); "
    "l=$(cat $d/patrol_lines); b=$(cat $d/patrol_passes); "
    f"cat /sys/kernel/debug/{MEMERR.name}/selftest; n=0; "
    'while [ "$(cat $d/patrol_passes)" -le "$b" ] && '
    f'[ "$n" -lt {LINUX_MEMERR_PATROL_WAITS} ]; do '
    "sleep 1; n=$((n+1)); done; "
    'm="active=$(cat $d/ecc_active) '
    "polls=$p,$(cat $d/ecc_polls) ce=$(cat $d/ce_count) ue=$(cat $d/ue_count) "
    "rd=$(cat $d/axi_read_errors) wr=$(cat $d/axi_write_errors) "
    "scrubbed=$(cat $d/scrubbed_lines) skipped=$(cat $d/scrub_skipped) "
    'patrol=$l,$(cat $d/patrol_lines) passes=$b,$(cat $d/patrol_passes)"; '
    f'rmmod {MEMERR.name} && insmod {LINUX_MEMERR_MODULE} && test -r "$d/patrol_lines"; r=$?; '
    f"echo {LINUX_MEMERR_TOKEN} $m restore=$r; "
    "else echo FROST_MEMERR_LOAD_FAIL; fi"
)
LINUX_MEMERR_FIELDS = (
    "active",
    "polls_before",
    "polls_after",
    "ce",
    "ue",
    "rd",
    "wr",
    "scrubbed",
    "skipped",
    "patrol_before",
    "patrol_after",
    "passes_before",
    "passes_after",
    "restore",
)
LINUX_MEMERR_RE = re.compile(
    r"^\r*" + LINUX_MEMERR_TOKEN + r" active=(\d+) polls=(\d+),(\d+) ce=(\d+) "
    r"ue=(\d+) rd=(\d+) wr=(\d+) scrubbed=(\d+) skipped=(\d+) "
    r"patrol=(\d+),(\d+) passes=(\d+),(\d+) restore=(\d+)[ \t\r]*\n",
    re.MULTILINE,
)

# frost_nettest checks NIC or PMA loopback. nettest_command restores the link
# afterward because this interface also carries the root filesystem.
LINUX_NET_COMMAND = "frost_nettest"
LINUX_NET_TOKEN = "FROST_NET_LOOPBACK_PASS"
LINUX_NET_TOKEN_FAIL = "FROST_NET_LOOPBACK_FAIL"
LINUX_NET_INTERFACE_RE = re.compile(
    r"^\r*FROST_NET_LOOPBACK: ([^\s:]+): driver frost_net10g,", re.MULTILINE
)
# For diagnosis, FROST_HW_NETTEST_REPEAT=<n> runs the test n times in one
# boot. Every repetition but the last prints its verdict under this marker,
# which ends no capture, so the log keeps every repetition's output.
NETTEST_REPEAT_ENV = "FROST_HW_NETTEST_REPEAT"
NETTEST_REPEAT_MAX = 20
# For diagnosis, FROST_HW_NETTEST_POKE_NFS=<seconds> makes the root's NFS
# client send a request that many seconds into each run of the test, while
# the test holds the link down.
NETTEST_POKE_ENV = "FROST_HW_NETTEST_POKE_NFS"
NETTEST_POKE_MAX_S = 300
# The poke gives up this long after it fires; the request it sent finishes
# once the link is restored, normally long before.
NETTEST_POKE_GRACE_S = 300
LINUX_NET_DIAG_RE = re.compile(
    r"^\r*FROST_NET_DIAG_(PASS|FAIL) rep=(\d+)([^\r\n]*)[\r]*\n", re.MULTILINE
)
# A tmpfs on the root, mounted by systemd before any login.
LINUX_TMPFS = "/dev/shm"
# The interface the initramfs configures when ``ip=`` names none, and the name
# the docs' root keeps by masking udev's predictable naming.
DEFAULT_NIC_INTERFACE = "eth0"
# Create a file after loopback to require a server round trip; sync alone may
# have nothing to flush. Bound the check and follow with a kill for hard-mount
# waits. The numeric status cannot match the echoed command's ``=$?``.
LINUX_ROOT_ALIVE_TOKEN = "FROST_ROOT_ALIVE"
LINUX_ROOT_ALIVE_FILE = "/root/.frost_alive"
LINUX_ROOT_ALIVE_RE = re.compile(
    r"^\r*" + LINUX_ROOT_ALIVE_TOKEN + r"=(\d+)[ \t\r]*\n", re.MULTILINE
)
LINUX_ROOT_SYNC_S = 120
# A failure line arrives in pieces; read up to this long for its end.
LINUX_FAILURE_LINE_GRACE_S = 2.0
# After an ISA probe case FAIL line, keep reading the console for this long
# before ending the session so cleanup, later cases, kernel diagnostics, and
# the exit line are recorded.
LINUX_ISA_FAILURE_WAIT_S = 60.0

# Covers a warm rebuild, the JTAG load of the DDR image (Debian's kernel and
# initramfs, several minutes), boot through the NFS mount to a login, systemd's
# startup, and the commands the stage types, whose waits are all bounded.
DEFAULT_LINUX_TIMEOUT = 1200.0

# The FROST CoreMark port prints "Total 64-bit ticks : N" and the score formula
# iterations * CPU clock / ticks, which coremark_judge applies.
COREMARK_TICKS_RE = re.compile(r"Total 64-bit ticks : ([0-9]{1,20})")


def check_coremark_pro_score(
    board: str,
    measured: float,
    tolerance_pct: float,
    *,
    vector: bool | None = None,
) -> tuple[bool, str]:
    """Judge the sweep total against the baseline for this board and CPU clock."""
    clock_hz, _ = board_clock_freq(board, vector=bool(vector))
    baseline = BASELINE_SCORES.get((board, clock_hz))
    if baseline is None:
        return True, (
            f"WARNING: no CoreMark-PRO baseline for {board} at {clock_hz} Hz. "
            f"Score {measured:.2f} is informational."
        )
    score_note = f"CoreMark-PRO score {measured:.2f} at {clock_hz} Hz"
    delta_pct = (measured - baseline) / baseline * 100.0
    if measured < baseline * (1.0 - tolerance_pct / 100.0):
        return False, (
            f"{score_note} regressed vs baseline {baseline:.2f} "
            f"({delta_pct:+.2f}%, tolerance -{tolerance_pct:g}%)"
        )
    return True, f"{score_note} vs baseline {baseline:.2f} ({delta_pct:+.2f}%)"


def marker_verdict(serial_buf: str) -> tuple[bool, str]:
    """Apply the sweep's strict pass rule to a captured UART buffer.

    Pass = <<PASS>> present, no <<FAIL>>/<<TRAP>>, no standalone ERROR word,
    and every ":fails=N" counter zero.
    """
    problems = []
    if "<<PASS>>" not in serial_buf:
        problems.append("no <<PASS>>")
    if "<<FAIL>>" in serial_buf:
        problems.append("<<FAIL>> present")
    if "<<TRAP>>" in serial_buf:
        problems.append("<<TRAP>> present")
    if re.search(r"\bERROR\b", serial_buf):
        problems.append("ERROR in output")
    if any(int(x) != 0 for x in re.findall(r":fails=(\d+)", serial_buf)):
        problems.append("nonzero :fails counter")
    if problems:
        return False, ", ".join(problems)
    return True, ""


def _default_failure_done(serial_buf: str) -> bool:
    return "<<FAIL>>" in serial_buf or "<<TRAP>>" in serial_buf


@dataclass
class UartStage:
    """UART completion predicates, result checks, and optional stimuli.

    Done predicates end capture; ``judge`` checks all post-sentinel output.
    ``success_quiet_s`` requires UART silence after successful output.
    Send each ``(trigger, text)`` stimulus once, in order, searching after the
    previous trigger's end.
    """

    app: str
    success_done: Callable[[str], bool]
    failure_done: Callable[[str], bool]
    judge: Callable[[str], tuple[bool, str]]
    stimuli: tuple[tuple[str, str], ...] = ()
    success_quiet_s: float = 0.0
    # After a failure ends capture, keep reading this long at most for the
    # rest of the line, so a failure reason is not cut where a read ended.
    failure_line_grace_s: float = 0.0
    # Optional callback returning additional seconds to keep reading and
    # recording console output after ``failure_done`` triggers (0.0 for none).
    failure_post_wait_s: Callable[[str], float] | None = None


def next_stimulus(
    stage: UartStage, serial_buf: str, sent: int, search_from: int
) -> tuple[str, int] | None:
    """Return the next stimulus text to type and the offset to search after.

    ``sent`` stimuli have been typed already; the next trigger is searched in
    ``serial_buf`` from ``search_from``, the end of the previous trigger, so a
    prompt that appeared earlier in the boot log cannot fire it.
    """
    if sent >= len(stage.stimuli):
        return None
    trigger, text = stage.stimuli[sent]
    hit = serial_buf.find(trigger, search_from)
    if hit < 0:
        return None
    return text, hit + len(trigger)


def build_stage(
    app: str,
    board: str,
    *,
    vector: bool | None = None,
    coremark_seed: str | None = None,
    reports: list[CoreMarkReport] | None = None,
) -> UartStage:
    """Build the UART rules for one app stage."""
    if app == WALK_STAGE:
        # Reject a reduced simulation image, the other board's map and stale
        # markers from unrelated applications.
        expected = (
            "bytes=1073741824 zero_lines=16777216 patterns=12288"
            if board == "x3"
            else "bytes=2147483648 zero_lines=0 patterns=0"
        )
        summary = re.compile(
            rf"^DDR_WALK {expected} tags=256 cycles=([1-9][0-9]*) us=([0-9]+)\r*\n<<PASS>>",
            re.MULTILINE,
        )

        def walk_judge(serial_buf: str) -> tuple[bool, str]:
            """Require the selected capacity and all completed phases."""
            ok, note = marker_verdict(serial_buf)
            if not ok:
                return ok, note
            match = summary.search(serial_buf)
            if not match:
                return False, f"missing {board} DDR walk summary"
            return True, f"DDR walk took {match[1]} cycles ({match[2]} us)"

        return UartStage(
            app,
            success_done=lambda buf: "<<PASS>>" in buf,
            failure_done=_default_failure_done,
            judge=walk_judge,
        )

    if board == "vcu118" and app == "bootrom":

        def bootrom_judge(serial_buf: str) -> tuple[bool, str]:
            """Require verified flash stages and the interactive U-Boot prompt."""
            text = console_text(serial_buf).replace("\r", "")
            failure = BOOTROM_FAILURE_RE.search(text)
            if failure:
                return False, failure.group(0)
            latest_start = text.rfind(BOOTROM_START)
            if latest_start >= 0:
                text = text[latest_start:]
            after = 0
            for name, pattern in BOOTROM_MILESTONES:
                match = pattern.search(text, after)
                if match is None:
                    return False, f"missing {name} in boot order"
                after = match.end()
            return True, "ROM and FSBL verified flash images; U-Boot prompt reached"

        return UartStage(
            app,
            success_done=lambda buf: bootrom_judge(buf)[0],
            failure_done=lambda buf: (
                BOOTROM_FAILURE_RE.search(console_text(buf)) is not None
            ),
            judge=bootrom_judge,
            success_quiet_s=1.0,
        )

    if app == "hello_world":

        def hello_judge(serial_buf: str) -> tuple[bool, str]:
            """Pass when the once-per-second greeting proves boot + timer."""
            greetings = serial_buf.count(HELLO_GREETING)
            if _default_failure_done(serial_buf) or re.search(r"\bERROR\b", serial_buf):
                return False, "failure marker in output"
            if greetings < HELLO_MIN_GREETINGS:
                return False, (
                    f"only {greetings} greeting(s); "
                    f"need {HELLO_MIN_GREETINGS} to prove the timer tick"
                )
            return True, f"{greetings} greetings observed"

        return UartStage(
            app,
            success_done=lambda buf: buf.count(HELLO_GREETING) >= HELLO_MIN_GREETINGS,
            failure_done=_default_failure_done,
            judge=hello_judge,
        )

    if app == "uart_echo":

        def echo_judge(serial_buf: str) -> tuple[bool, str]:
            """Pass when the typed probe line was echoed back verbatim."""
            if _default_failure_done(serial_buf):
                return False, "failure marker in output"
            if ECHO_EXPECTED in serial_buf:
                return True, (
                    f"probe line round-tripped ({len(ECHO_PROBE)} chars echoed)"
                )
            if ECHO_PROMPT not in serial_buf:
                return False, "no 'frost> ' prompt seen -- program never started"
            return False, "prompt seen but probe response missing -- UART RX broken?"

        return UartStage(
            app,
            success_done=lambda buf: ECHO_EXPECTED in buf,
            failure_done=_default_failure_done,
            judge=echo_judge,
            stimuli=((ECHO_PROMPT, ECHO_PROBE + "\r"),),
        )

    if app == "coremark":
        seed_set = coremark_seed or os.environ.get("COREMARK_SEED_SET", "performance")

        def coremark_judge(serial_buf: str) -> tuple[bool, str]:
            """Validate the selected data set and time before scoring performance."""
            ok, note = marker_verdict(serial_buf)
            if not ok:
                return False, note
            try:
                report = parse_bare_coremark_report(serial_buf, seed_set)
                clock_hz, _ = board_clock_freq(board, vector=vector)
            except ValueError as error:
                return False, str(error)
            tick_lines = [
                line
                for line in re.split(r"[\r\n]", serial_buf)
                if line.lstrip().startswith("Total 64-bit ticks")
                or "Total 64-bit ticks :" in line
            ]
            if len(tick_lines) != 1 or not COREMARK_TICKS_RE.fullmatch(tick_lines[0]):
                return False, "Expected one complete positive 64-bit tick count"
            if report.clock_hz != clock_hz:
                return (
                    False,
                    f"CoreMark image assumes {report.clock_hz} Hz, expected {clock_hz} Hz",
                )
            if report.ticks < 10 * clock_hz:
                return False, "CoreMark must execute for at least 10 seconds"
            if reports is not None:
                reports.append(report)
            if report.seed_set == "validation":
                return True, "CoreMark validation data set passed"
            score = report.iterations * clock_hz / report.ticks
            return (
                True,
                f"{score:.2f} iterations/s, {score * 1e6 / clock_hz:.4f} CoreMark/MHz",
            )

        return UartStage(
            app,
            success_done=lambda buf: "<<PASS>>" in buf,
            failure_done=_default_failure_done,
            judge=coremark_judge,
        )

    return UartStage(
        app,
        success_done=lambda buf: "<<PASS>>" in buf,
        failure_done=_default_failure_done,
        judge=marker_verdict,
    )


@dataclass(frozen=True)
class LinuxRoot:
    """The operator's NFS root, as the four environment variables describe it.

    ``nfsroot`` is ``<server>:<path>`` exactly as the loader packs it into the
    bootargs, ``export`` that path as a directory on this host, ``ip`` the
    kernel's ``ip=`` parameter, ``interface`` the device it names, and
    ``kernel`` and ``initrd`` the files the packer loads.
    """

    nfsroot: str
    server: str
    export: Path
    ip: str
    interface: str
    kernel: Path
    initrd: Path
    dtb: Path | None = None
    system: str = "debian"
    release: str | None = None
    net10g_version: str | None = None
    memerr_version: str | None = None


def nfs_interface(ip_spec: str) -> str:
    """Return the interface ``ip=`` names, or the default when it names none.

    The kernel's syntax is
    ``<client>:<server>:<gateway>:<netmask>:<hostname>:<device>:<autoconf>``.
    ``dhcp``, and a spec that leaves the device field empty, let the initramfs
    choose, which selects the kernel's first Ethernet interface.
    """
    fields = ip_spec.split(":")
    if len(fields) >= 6 and fields[5]:
        return fields[5]
    return DEFAULT_NIC_INTERFACE


def linux_root_from_env(
    environment: Mapping[str, str] = os.environ,
    site: Mapping[str, str] | None = None,
    *,
    dtb_override: Path | None = None,
    system: str | None = None,
) -> LinuxRoot:
    """Resolve the NFS root from environment settings, then site-file values.

    Named roots use distribution-specific settings and share the common board
    IP unless overridden. Unqualified settings describe the Debian root.
    """
    remember_serial(environment)
    site = read_site_env() if site is None else site

    def setting(name: str) -> str:
        return (environment.get(name, "") or site.get(name, "")).strip()

    legacy = system is None or (
        system == "debian" and not setting(linux_system_var(system, LINUX_NFSROOT_ENV))
    )
    values = {}
    for name in LINUX_SYSTEM_VARS:
        value = setting(linux_system_var(system, name)) if system else ""
        if not value and (legacy or name == LINUX_IP_ENV):
            value = setting(name)
        values[name] = value
    missing = [name for name in LINUX_ROOT_ENV_VARS if not values[name]]
    if missing:
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {', '.join(linux_system_var(system, name) if system else name for name in missing)} unset. "
            f"Set the NFS export and board IP in {SITE_ENV_FILE.name} or the "
            "environment as docs/ubuntu_nfsroot.md describes."
        )
    nfsroot = values[LINUX_NFSROOT_ENV]
    server, separator, path = nfsroot.partition(":")
    if not separator or not server or not path.startswith("/"):
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {LINUX_NFSROOT_ENV}={nfsroot!r} is not "
            "<server-ip>:/<path>, the form the bootargs and the initramfs's "
            "nfsmount take."
        )
    ip_spec = values[LINUX_IP_ENV]
    export = Path(path)
    release = UBUNTU_RELEASE if system == "ubuntu" else KERNEL_RELEASE
    image_name = f"Image-{release}" if system == "ubuntu" else f"vmlinux-{release}"
    named_versions = [
        values[key] or None
        for key in ("FROST_LINUX_NET10G_VERSION", "FROST_LINUX_MEMERR_VERSION")
    ]
    if system and any(
        version and not re.fullmatch(r"[0-9]+(?:\.[0-9]+)+", version)
        for version in named_versions
    ):
        raise LinuxEnvironmentError(f"{ENV_NOT_READY}: invalid {system} driver version")
    kernel = (
        Path(values[LINUX_KERNEL_ENV])
        if values[LINUX_KERNEL_ENV]
        else kernel_image()
        if legacy
        else export / "boot" / image_name
    )
    initrd = (
        Path(values[LINUX_INITRD_ENV])
        if values[LINUX_INITRD_ENV]
        else export / "boot" / f"initrd.img-{release}"
    )
    dtb = (
        dtb_override.resolve()
        if dtb_override is not None
        else (Path(values[LINUX_DTB_ENV]).resolve() if values[LINUX_DTB_ENV] else None)
    )
    return LinuxRoot(
        nfsroot=nfsroot,
        server=server,
        export=export,
        ip=ip_spec,
        interface=nfs_interface(ip_spec),
        kernel=kernel,
        initrd=initrd,
        dtb=dtb,
        system=system or "debian",
        release=release if system else None,
        net10g_version=named_versions[0] if system else None,
        memerr_version=named_versions[1] if system else None,
    )


def linux_system_selection(
    requested: Sequence[str],
    vector: bool,
    environment: Mapping[str, str],
    site: Mapping[str, str],
) -> tuple[str | None, ...]:
    """Select the configured roots in Ubuntu, Debian order."""
    if requested:
        return tuple(system for system in LINUX_DISTRIBUTIONS if system in requested)

    def configured(key: str) -> bool:
        return bool((environment.get(key, "") or site.get(key, "")).strip())

    ubuntu = configured(linux_system_var("ubuntu", LINUX_NFSROOT_ENV))
    debian = configured(linux_system_var("debian", LINUX_NFSROOT_ENV))
    legacy = configured(LINUX_NFSROOT_ENV)
    if ubuntu and vector:
        return ("ubuntu", "debian") if debian or legacy else ("ubuntu",)
    if debian:
        return ("debian",)
    if legacy or not ubuntu:
        return (None,)
    return ("ubuntu",)


def linux_quiet_bootargs() -> str:
    """Return systemd.mask= arguments that disable periodic jobs for one boot."""
    return " ".join(f"systemd.mask={unit}" for unit in LINUX_MASKED_UNITS)


def linux_loader_env(root: LinuxRoot) -> dict[str, str]:
    """Return the FROST_LINUX_* variables the loader packs this root from."""
    env = {
        LINUX_NFSROOT_ENV: root.nfsroot,
        LINUX_IP_ENV: root.ip,
        LINUX_KERNEL_ENV: str(root.kernel),
        LINUX_INITRD_ENV: str(root.initrd),
    }
    if root.dtb is not None:
        env[LINUX_DTB_ENV] = str(root.dtb)
        env[LINUX_EXTRA_BOOTARGS_ENV] = ""
    else:
        if root.release:
            env[LINUX_DTB_ENV] = ""
        env[LINUX_EXTRA_BOOTARGS_ENV] = linux_quiet_bootargs()
    return env


# Probe NFSv3 with ONC RPC NULL, without NFS client tools, an export mount,
# or a privileged source port.
NFS_PROGRAM = 100003
NFS_VERSION = 3
NFS_PORT = 2049
RPC_XID = 0x4652_4F53  # "FROS"
RPC_REPLY = 1
RPC_MSG_ACCEPTED = 0
RPC_SUCCESS = 0
RPC_PROG_MISMATCH = 2
# An accepted reply has xid, message type, reply status, verifier flavor and
# length, padded verifier data, and acceptance status. Bound reads and decoding.
RPC_REPLY_HEAD = 24
RPC_REPLY_MAX = 128
RPC_LAST_FRAGMENT = 0x8000_0000
RPC_FRAGMENT_SIZE = 0x7FFF_FFFF


def _recv_exactly(sock: socket.socket, count: int, deadline: float) -> bytes:
    """Read up to ``count`` bytes until the peer closes or ``deadline`` passes.

    Use one deadline for the probe so a trickling peer cannot extend the wait.
    """
    chunks: list[bytes] = []
    have = 0
    while have < count:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        sock.settimeout(remaining)
        chunk = sock.recv(count - have)
        if not chunk:
            break
        chunks.append(chunk)
        have += len(chunk)
    return b"".join(chunks)


def probe_nfs3_tcp(
    server: str, port: int = NFS_PORT, timeout_s: float = 5.0
) -> str | None:
    """Return None if the server answers an NFSv3 NULL call over TCP.

    Otherwise return an operator-facing reason to distinguish setup failures
    from board failures.
    """
    call = struct.pack(
        ">10I",
        RPC_XID,
        0,  # message type: CALL
        2,  # RPC version
        NFS_PROGRAM,
        NFS_VERSION,
        0,  # procedure: NULL
        0,  # credential: AUTH_NONE ...
        0,  # ... of length 0
        0,  # verifier: AUTH_NONE ...
        0,  # ... of length 0
    )
    try:
        deadline = time.monotonic() + timeout_s
        with socket.create_connection((server, port), timeout_s) as sock:
            sock.settimeout(timeout_s)
            # Record marking: one final fragment holding the whole call.
            sock.sendall(struct.pack(">I", RPC_LAST_FRAGMENT | len(call)) + call)
            header = _recv_exactly(sock, 4, deadline)
            if len(header) < 4:
                return (
                    f"{server}:{port} accepted the connection but answered no "
                    "NFSv3 NULL call -- is nfsd running, or is something else "
                    "on that port?"
                )
            marker = struct.unpack(">I", header)[0]
            wanted = marker & RPC_FRAGMENT_SIZE
            body = _recv_exactly(sock, min(wanted, RPC_REPLY_MAX), deadline)
    except OSError as error:
        return (
            f"{server}:{port} did not answer ({error}). The export must be "
            "served by nfs-kernel-server over TCP, reachable from this host."
        )
    # Accept only a bounded final fragment. Reject short or split records before
    # decoding so they cannot cause a traceback.
    if (
        not marker & RPC_LAST_FRAGMENT
        or not RPC_REPLY_HEAD <= wanted <= RPC_REPLY_MAX
        or len(body) < wanted
    ):
        record = "final" if marker & RPC_LAST_FRAGMENT else "continued"
        return (
            f"{server}:{port} answered {len(body)} bytes of a {wanted}-byte "
            f"{record} record, which is not an NFSv3 NULL reply"
        )
    xid, message_type, reply_stat = struct.unpack(">3I", body[:12])
    if xid != RPC_XID:
        return f"{server}:{port} answered another call (xid {xid:#x})"
    if message_type != RPC_REPLY or reply_stat != RPC_MSG_ACCEPTED:
        return (
            f"{server}:{port} denied the NFSv3 NULL call (RPC reply_stat "
            f"{reply_stat}); check the server's authentication and firewall"
        )
    # XDR pads the opaque verifier to a multiple of four bytes; the acceptance
    # status follows the padded data.
    verifier_length = struct.unpack(">I", body[16:20])[0]
    accept_at = 20 + ((verifier_length + 3) & ~3)
    if len(body) < accept_at + 4:
        return (
            f"{server}:{port} answered a reply whose {verifier_length}-byte "
            "verifier leaves no acceptance status"
        )
    accept_stat = struct.unpack(">I", body[accept_at : accept_at + 4])[0]
    if accept_stat == RPC_SUCCESS:
        return None
    if accept_stat == RPC_PROG_MISMATCH:
        return (
            f"{server}:{port} serves NFS but not version 3, and version 3 is "
            "the only one besides 2 that the initramfs's nfsmount speaks: set "
            "vers3=y under [nfsd] in /etc/nfs.conf and restart nfs-server"
        )
    return f"{server}:{port} refused the NFSv3 NULL call (accept_stat {accept_stat})"


# Build current sources statically for Debian: the Buildroot copies need musl,
# and frost_nettest must run while its NFS root's link is down.
ROOT_PROGRAM_SRC = Path("linux/buildroot-external/package/frost-stress/src")
ROOT_PROGRAMS = (
    "frost_stress",
    "frost_nettest",
    "frost_isa_probe",
    "frost_supm_probe",
)
ROOT_PROGRAM_EXTRA_SOURCES: dict[str, tuple[str, ...]] = {
    "frost_isa_probe": ("frost_isa_probe_asm.S",),
}
ROOT_PROGRAM_EXTRA_CFLAGS: dict[str, tuple[str, ...]] = {
    # Keep the RV64G target of the pinned toolchain and name the time CSR extension.
    "frost_stress": ("-march=rv64g_zicntr", "-mabi=lp64d"),
    "frost_isa_probe": (
        "-no-pie",
        "-march=rv64gc",
        "-mabi=lp64d",
        "-fno-tree-vectorize",
        "-fno-builtin",
    ),
    "frost_supm_probe": (
        "-march=rv64gc",
        "-mabi=lp64d",
        "-fno-tree-vectorize",
        "-fno-builtin",
    ),
}
# Explicit named exception for the pre-session scalar binary scan: only
# frost_isa_probe's assembly leaf routines (prefix isa_probe_) may hold
# vector encodings. Every other function and root program must remain
# scalar, including the time counter reads in frost_stress.
ROOT_PROGRAM_EXT_LEAF_PREFIXES: dict[str, tuple[str, ...]] = {
    "frost_isa_probe": ("isa_probe_",),
}
ROOT_PROGRAM_CFLAGS = ("-O2", "-static")
# Match Tag_RISCV_arch attribute strings emitted by readelf -A and symbols/words
# emitted by objdump -d -M no-aliases.
_RISCV_ARCH_TAG_RE = re.compile(r'Tag_RISCV_arch:\s*"([^"]+)"')
_ELF_FUNC_RE = re.compile(r"^[0-9a-fA-F]+ <([^>]+)>:")
_OBJDUMP_INSN_RE = re.compile(r"^\s*([0-9a-fA-F]+):\s+([0-9a-fA-F]{4,16})\s+(\S+)")
_EXT_CSR_NUMS = frozenset((0x008, 0x009, 0x00A, 0x00F, 0xC20, 0xC21, 0xC22))
# Cross prefixes, in order: FROST_LINUX_CROSS_COMPILE (the Docker image sets
# it), the one Buildroot's own build produced (this stage's loader builds it),
# then Debian's cross gcc.
CROSS_COMPILE_ENV = "FROST_LINUX_CROSS_COMPILE"
BUILDROOT_CROSS = Path("linux/build-mmu/host/bin/riscv64-linux-")
DEBIAN_CROSS = "riscv64-linux-gnu-"


def resolve_cross_compile(
    repo: Path, environment: Mapping[str, str] = os.environ
) -> str:
    """Return the riscv64 Linux cross prefix that builds the root's programs."""
    configured = environment.get(CROSS_COMPILE_ENV, "").strip()
    candidates = [*([configured] if configured else []), str(repo / BUILDROOT_CROSS)]
    candidates.append(DEBIAN_CROSS)
    for prefix in candidates:
        if shutil.which(prefix + "gcc"):
            return prefix
    raise LinuxEnvironmentError(
        f"{ENV_NOT_READY}: no riscv64 Linux cross compiler for the root's "
        f"{', '.join(ROOT_PROGRAMS)}. Tried "
        f"{', '.join(prefix + 'gcc' for prefix in candidates)}. Install one "
        f"(Debian: gcc-riscv64-linux-gnu), set {CROSS_COMPILE_ENV} to a prefix, "
        "or build Buildroot once (make -C sw/apps/linux_boot), whose own "
        "toolchain is the second candidate."
    )


def _is_non_scalar_riscv_insn(word_hex: str, mnemonic: str) -> bool:
    """Return True if a disassembled 32-bit instruction is a non-RV64GC vector encoding."""
    if len(word_hex) != 8:
        return False
    word = int(word_hex, 16)
    opcode = word & 0x7F
    funct3 = (word >> 12) & 0x7
    csr = word >> 20
    return (
        mnemonic.startswith("v")
        or opcode in (0x57, 0x77)
        or (opcode in (0x07, 0x27) and funct3 in (0, 5, 6, 7))
        or (opcode == 0x73 and funct3 != 0 and csr in _EXT_CSR_NUMS)
    )


def _check_scalar_static_binary(cross: str, built: Path, name: str) -> None:
    """Check a static root program for vector attributes and instructions.

    Fail closed when ``readelf`` or ``objdump`` is missing, exits nonzero, or
    produces no verifiable output. Only programs listed in
    ``ROOT_PROGRAM_EXT_LEAF_PREFIXES`` may carry vector encodings, and only
    inside functions matching their declared leaf-routine prefixes.
    """
    readelf = shutil.which(cross + "readelf")
    if readelf is None:
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {cross}readelf is not on PATH; cannot verify "
            f"Tag_RISCV_arch for {name}"
        )
    done = subprocess.run([readelf, "-A", str(built)], capture_output=True, text=True)
    if done.returncode != 0:
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {readelf} -A failed for {name} (exit "
            f"{done.returncode}): {done.stderr.strip()[-500:]}"
        )
    match = _RISCV_ARCH_TAG_RE.search(done.stdout)
    if match is None:
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {readelf} -A reported no Tag_RISCV_arch for {name}"
        )
    arch = match.group(1).lower()
    head, _, rest = arch.partition("_")
    tokens = set(re.findall(r"[a-z]", head.removeprefix("rv64").removeprefix("rv32")))
    for token in rest.split("_"):
        if token:
            tokens.add(re.sub(r"\d+p\d+$", "", token))
    if "v" in tokens or any(tok.startswith("zve") for tok in tokens):
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {cross}gcc linked {name} against a static C library "
            f"whose Tag_RISCV_arch ({match.group(1)}) includes extensions beyond "
            f"RV64GC. Set {CROSS_COMPILE_ENV} to an RV64GC static toolchain (such as "
            "linux/build-mmu/host/bin/riscv64-linux-)."
        )

    objdump = shutil.which(cross + "objdump")
    if objdump is None:
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {cross}objdump is not on PATH; cannot scan "
            f"instructions of {name}"
        )
    dis = subprocess.run(
        [objdump, "-d", "-M", "no-aliases", str(built)], capture_output=True, text=True
    )
    if dis.returncode != 0:
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {objdump} -d failed for {name} (exit "
            f"{dis.returncode}): {dis.stderr.strip()[-500:]}"
        )
    allowed_prefixes = ROOT_PROGRAM_EXT_LEAF_PREFIXES.get(name, ())
    current_symbol = ""
    instructions = 0
    bad_insns: list[str] = []
    for line in dis.stdout.splitlines():
        fn_match = _ELF_FUNC_RE.match(line)
        if fn_match is not None:
            current_symbol = fn_match.group(1)
            continue
        insn_match = _OBJDUMP_INSN_RE.match(line)
        if insn_match is None:
            continue
        instructions += 1
        if _is_non_scalar_riscv_insn(insn_match.group(2), insn_match.group(3)):
            if any(current_symbol.startswith(prefix) for prefix in allowed_prefixes):
                continue
            if len(bad_insns) < 4:
                bad_insns.append(f"{current_symbol or '<unknown>'}: {line.strip()}")
    if instructions == 0:
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {objdump} -d disassembled no instructions for {name}"
        )
    if bad_insns:
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {name} contains non-RV64GC encoding(s) outside "
            f"allowed leaf routines: {'; '.join(bad_insns)}"
        )


def install_root_programs(repo: Path, export: Path, cross: str) -> str:
    """Build the programs statically, install them in the export, and return a note.

    The caller must be able to write ``usr/local/bin``. Stage each program
    beside its target and rename atomically so boards cannot see partial files.
    """
    target = export / LINUX_ROOT_BIN.lstrip("/")
    if not target.is_dir():
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {target} is not a directory. The stage installs "
            f"{', '.join(ROOT_PROGRAMS)} there, in root's "
            "PATH on the root filesystem."
        )
    if not os.access(target, os.W_OK):
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {target} is not writable by this user, so the "
            "stage cannot install the programs it types. The export tree "
            "belongs to root; give this user that one directory, for example "
            f"'install -d -m 755 -o {os.environ.get('USER', '<user>')} {target}' "
            "on the server."
        )
    names = []
    with tempfile.TemporaryDirectory() as scratch:
        for name in ROOT_PROGRAMS:
            built = Path(scratch) / name
            sources = [
                str(repo / ROOT_PROGRAM_SRC / f"{name}.c"),
                *(
                    str(repo / ROOT_PROGRAM_SRC / extra)
                    for extra in ROOT_PROGRAM_EXTRA_SOURCES.get(name, ())
                ),
            ]
            command = [
                cross + "gcc",
                *ROOT_PROGRAM_CFLAGS,
                *ROOT_PROGRAM_EXTRA_CFLAGS.get(name, ()),
                "-o",
                str(built),
                *sources,
            ]
            done = subprocess.run(command, capture_output=True, text=True)
            if done.returncode != 0:
                raise LinuxEnvironmentError(
                    f"{ENV_NOT_READY}: {' '.join(command)} exited "
                    f"{done.returncode}:\n{done.stderr.strip()[-1000:]}"
                )
            _install_root_binary(cross, built, target)
            names.append(name)
    return f"installed {', '.join(names)} in {target} ({cross}gcc, static)"


def coremark_build_options(mode: str) -> dict[str, str]:
    """Map a compiler setting to the app options shared by both ports."""
    if mode not in ("pgo", "tuned", "o3", "o3-rvc"):
        raise ValueError(f"unknown CoreMark compiler setting: {mode}")
    return {
        "COREMARK_PGO": "1" if mode == "pgo" else "0",
        "COREMARK_PLAIN": "1" if mode in ("o3", "o3-rvc") else "0",
        "COREMARK_COMPRESSED": "1" if mode == "o3-rvc" else "0",
        "FROST_DEBUG": "0",
    }


def _install_root_binary(cross: str, built: Path, target: Path) -> None:
    """Check one scalar program and atomically replace the copy in the export."""
    _check_scalar_static_binary(cross, built, built.name)
    handle, staged_name = tempfile.mkstemp(dir=target, prefix=f".{built.name}.")
    os.close(handle)
    staged = Path(staged_name)
    try:
        shutil.copyfile(built, staged)
        staged.chmod(0o755)
        staged.replace(target / built.name)
    finally:
        staged.unlink(missing_ok=True)


@dataclass(frozen=True)
class LinuxCoreMark:
    """Identity of a static CoreMark executable installed in a Linux root."""

    name: str
    sha256: str
    flags: str
    port_flags: str
    compiler_target: str


def _is_reference_gcc(repo: Path, baseline: cm.Record) -> bool:
    """Return whether the Linux compiler has the reference record's GCC version."""
    version = subprocess.run(
        [f"{resolve_cross_compile(repo)}gcc", "-dumpfullversion"],
        text=True,
        capture_output=True,
    )
    return version.stdout.strip() == cm.gcc_version(baseline.measurements[0].compiler)


def install_linux_coremark(
    repo: Path, export: Path, cross: str, mode: str
) -> LinuxCoreMark:
    """Build the POSIX port and install it with the other static programs."""
    with tempfile.TemporaryDirectory() as scratch:
        built = Path(scratch) / f"frost_coremark_{mode.replace('-', '_')}"
        command = [
            "make",
            "-s",
            "--no-print-directory",
            "linux",
            f"RISCV_PREFIX={cross}",
            f"COREMARK_LINUX_OUTPUT={built}",
            "COREMARK_DDR_STACK=0",
            "COREMARK_SV39=0",
            *(f"{key}={value}" for key, value in coremark_build_options(mode).items()),
        ]
        result = subprocess.run(
            command,
            cwd=repo / "sw/apps/coremark",
            text=True,
            capture_output=True,
            timeout=180,
        )
        lines = result.stdout.splitlines()
        if result.returncode or len(lines) != 3 or not all(lines):
            raise LinuxEnvironmentError(
                f"{ENV_NOT_READY}: {built.name} build failed: {result.stderr[-1000:]}"
            )
        _install_root_binary(cross, built, export / LINUX_ROOT_BIN.lstrip("/"))
        return LinuxCoreMark(
            built.name,
            hashlib.sha256(built.read_bytes()).hexdigest(),
            lines[0],
            lines[1],
            lines[2],
        )


def build_linux_firmware(repo: Path) -> None:
    """Build or reuse the test userspace and firmware that the loader packs later.

    The image's own rules report a missing submodule, a Buildroot output of
    another checkout or a failed download before any stage uses the board.
    """
    if shutil.which("dtc") is None:
        raise LinuxEnvironmentError(f"{ENV_NOT_READY}: dtc is not on PATH")
    if os.environ.get("FROST_LINUX_PREBUILT") == "1":
        return
    if not (repo / "linux/buildroot/Makefile").is_file():
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: buildroot submodule not initialized. "
            "Run: git submodule update --init linux/buildroot"
        )
    print("Building or reusing the Linux test userspace and firmware", flush=True)
    firmware = (repo / "linux/build-mmu/images/fw_jump.bin").resolve()
    result = subprocess.run(
        ["make", "--no-print-directory", str(firmware)],
        cwd=repo / "sw/apps" / LINUX_STAGE,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if result.returncode:
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: the Linux firmware build failed:\n{result.stdout[-1500:]}"
        )


def install_root_module(
    export: Path, cross: str, environment: Mapping[str, str] = os.environ
) -> str:
    """Install the memory error module at the guest's insmod path and return a note.

    Build it for the pinned kernel with linux/debian_kernel.py unless the
    environment names a prebuilt one (``FROST_MEMERR_MODULE``). In either case,
    atomically replace ``LINUX_MEMERR_MODULE`` in the export.
    """
    destination = export / LINUX_MEMERR_MODULE.lstrip("/")
    named = environment.get(MEMERR.env)
    if named:
        module = Path(named)
        if not module.is_file():
            raise LinuxEnvironmentError(
                f"{ENV_NOT_READY}: {MEMERR.env}={module} is not a file"
            )
        module_bytes = module.read_bytes()
    else:
        try:
            module_bytes = build_module_bytes(None, cross, MEMERR)
        except (OSError, RuntimeError, subprocess.CalledProcessError) as failure:
            raise LinuxEnvironmentError(
                f"{ENV_NOT_READY}: building {destination.name} for {KERNEL_RELEASE} "
                f"failed: {failure}"
            ) from failure
    handle, staged_name = tempfile.mkstemp(
        dir=destination.parent, prefix=f".{MEMERR.name}."
    )
    os.close(handle)
    staged = Path(staged_name)
    try:
        staged.write_bytes(module_bytes)
        staged.chmod(0o644)
        staged.replace(destination)
    except OSError:
        staged.unlink(missing_ok=True)
        raise
    origin = MEMERR.env if named else f"built for {KERNEL_RELEASE}"
    return f"installed {destination.name} in {destination.parent} ({origin})"


def memerr_values(serial_buf: str) -> dict[str, int] | None:
    """Return the last memory error readback's fields, or None without one."""
    matches = list(LINUX_MEMERR_RE.finditer(serial_buf))
    if not matches:
        return None
    match = matches[-1]
    values = (int(value) for value in match.groups())
    result = dict(zip(LINUX_MEMERR_FIELDS, values, strict=True))
    # A previous command's pass cannot validate a later readback.
    start = matches[-2].end() if len(matches) > 1 else 0
    result["selftest"] = int(
        LINUX_MEMERR_SELFTEST_RE.search(serial_buf, start, match.start()) is not None
    )
    return result


def memerr_problems(
    values: Mapping[str, int], *, has_ecc_reader: bool = True
) -> list[str]:
    """Return what the memory error readback shows wrong."""
    problems = []
    if has_ecc_reader:
        if values["active"] != 1:
            problems.append("the ECC reader is not active")
        if values["polls_after"] == LINUX_MEMERR_POLL_MAX:
            problems.append("ECC poll counter saturated, reader liveness unknown")
        elif values["polls_after"] <= values["polls_before"]:
            problems.append(
                f"ECC polls did not advance ({values['polls_before']} then "
                f"{values['polls_after']})"
            )
    elif values["active"] or values["polls_before"] or values["polls_after"]:
        problems.append("unexpected CPU-visible ECC reader activity")
    for name, label in (
        ("ce", "corrected errors"),
        ("ue", "uncorrectable errors"),
        ("rd", "DDR read error responses"),
        ("wr", "DDR write error responses"),
    ):
        if values[name]:
            problems.append(f"{values[name]} {label}")
    if not values["selftest"]:
        problems.append(f"no {LINUX_MEMERR_SELFTEST_PASS} line")
    if values["scrubbed"] < 64 or values["skipped"] != 1:
        problems.append("scrub counters do not include the page and MMIO self-test")
    if values["patrol_after"] <= values["patrol_before"]:
        problems.append("RAM patrol lines did not advance")
    if values["passes_after"] <= values["passes_before"]:
        problems.append("RAM patrol did not complete a pass")
    if values["restore"]:
        problems.append("reloading the daily patrol failed")
    return problems


# Match the console's kernel release before loading the flat Image. The trailing
# space prevents a read ending at a chunk boundary from matching half a release.
KERNEL_BANNER_RE = re.compile(rb"Linux version (\d[\w.+~-]*) ")
KERNEL_SCAN_OVERLAP = 256


def kernel_image_release(image: Path, limit: int = 128 << 20) -> str | None:
    """Return the release from the first Linux version banner within the limit.

    Flat Images contain a readable banner; compressed images may hide it.
    Return None if no banner is found. This does not validate the image format.
    """
    window = b""
    with image.open("rb") as handle:
        read = 0
        while read < limit:
            chunk = handle.read(1 << 20)
            if not chunk:
                break
            read += len(chunk)
            window += chunk
            found = KERNEL_BANNER_RE.search(window)
            if found is not None:
                return found.group(1).decode("ascii", errors="replace")
            window = window[-KERNEL_SCAN_OVERLAP:]
    return None


DRIVER_MODULE = "frost_net10g"


def initrd_driver_note(initrd: Path, limit: int = 8 << 20) -> list[str]:
    """Report a NIC module name visible in the initramfs, without failing preflight.

    initramfs-tools can put compressed modules in an uncompressed cpio segment,
    leaving their names readable. Absence here is inconclusive; use the
    ``lsinitramfs`` check in docs/ubuntu_nfsroot.md.
    """
    with initrd.open("rb") as handle:
        head = handle.read(limit)
    if DRIVER_MODULE.encode() in head:
        return [f"the initramfs names {DRIVER_MODULE}"]
    return []


DRIVER_SOURCE = Path("linux/frost-net10g/frost_net10g.c")
DRIVER_VERSION_RE = re.compile(r'MODULE_VERSION\("([^"]+)"\)')
DRIVER_REBUILD_REMEDY = (
    "rebuild it from this tree (docs/ubuntu_nfsroot.md; dkms add, "
    "build and install frost-net10g/<version> for the root's kernel, then "
    "update-initramfs -u -k <kernel>)"
)
DRIVER_MODULE_FILENAMES = frozenset(
    {
        f"{DRIVER_MODULE}.ko",
        f"{DRIVER_MODULE}.ko.xz",
        f"{DRIVER_MODULE}.ko.zst",
        f"{DRIVER_MODULE}.ko.gz",
    }
)
UNMKINITRAMFS_TOOL = "unmkinitramfs"
MODINFO_TOOL = "modinfo"
UNMKINITRAMFS_TIMEOUT_S = 120.0
MODINFO_TIMEOUT_S = 30.0
MAX_REPORTED_VERSION_LEN = 80


def source_driver_version(repo: Path, driver: Path = DRIVER_SOURCE) -> str:
    """Return the ``MODULE_VERSION`` declared by a driver."""
    source = repo / driver
    try:
        text = source.read_text(errors="replace")
    except OSError as error:
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: cannot read the driver source {source}: {error}"
        ) from error
    found = DRIVER_VERSION_RE.search(text)
    if found is None:
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {source} has no MODULE_VERSION line"
        )
    return found.group(1)


_SEEN_SERIALS: set[str] = set()


def remember_serial(environment: Mapping[str, str] | None) -> None:
    """Note the cable serial of an environment mapping, to be masked everywhere."""
    if environment is not None:
        serial = environment.get(JTAG_SERIAL_ENV, "").strip()
        if serial:
            _SEEN_SERIALS.add(serial)


def mask_serial(text: str, environment: Mapping[str, str] | None = None) -> str:
    """Replace every known JTAG cable serial in text meant for a log.

    Known serials are the process environment's, those of any environment the
    runner was given, and the one passed here. Matching is case-insensitive.
    """
    remember_serial(environment)
    serials = set(_SEEN_SERIALS)
    serials.add(os.environ.get(JTAG_SERIAL_ENV, "").strip())
    for serial in sorted(serials - {""}, key=len, reverse=True):
        text = re.sub(re.escape(serial), "<cable serial>", text, flags=re.IGNORECASE)
    return text


def _remove_tree(path: Path) -> None:
    """Remove a temporary directory tree even if unpacked entries are read-only."""
    if not path.exists():
        return
    try:
        shutil.rmtree(path)
        return
    except PermissionError:
        pass
    for root, dirs, _ in os.walk(path, topdown=True, followlinks=False):
        root_path = Path(root)
        if not root_path.is_symlink():
            try:
                os.chmod(root_path, 0o700)
            except OSError:
                pass
        for name in dirs:
            entry = root_path / name
            if not entry.is_symlink():
                try:
                    os.chmod(entry, 0o700)
                except OSError:
                    pass
    shutil.rmtree(path)


def _raise_oserror(error: OSError) -> None:
    """Fail closed when walking an unpacked initramfs directory fails."""
    raise error


def _format_version_token(version: str, limit: int = MAX_REPORTED_VERSION_LEN) -> str:
    """Return a length-bounded, escaped rendering of a tool-reported version."""
    if len(version) > limit:
        return f"{version[:limit]!r}... ({len(version)} chars)"
    if version != version.strip() or any(ord(c) < 32 or ord(c) >= 127 for c in version):
        return repr(version)
    return version


def _last_nonempty_line(text: str, limit: int = 160) -> str:
    """Return the last non-empty line in text, bounded and escaped if needed."""
    for line in reversed(text.splitlines()):
        cleaned = line.strip()
        if cleaned:
            return _format_version_token(cleaned, limit=limit)
    return ""


def _run_initrd_tool(
    tool: str,
    args: Sequence[str],
    timeout_s: float,
    target: str,
    wanted: str,
    rebuild: str,
) -> str:
    """Run ``unmkinitramfs`` or ``modinfo`` without a shell and return stdout."""
    executable = shutil.which(tool)
    if executable is None:
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {tool} is not installed on PATH (needed to check "
            f"{DRIVER_MODULE} in {target}; this tree's driver is version {wanted}); "
            f"install {tool} or {rebuild}."
        )
    try:
        done = subprocess.run(
            [executable, *args],
            capture_output=True,
            check=False,
            timeout=timeout_s,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as error:
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {tool} timed out after {timeout_s:g}s while checking "
            f"{target} (this tree's driver is version {wanted}); {rebuild}."
        ) from error
    except OSError as error:
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: cannot run {tool} while checking {target}: {error} "
            f"(this tree's driver is version {wanted}); {rebuild}."
        ) from error
    stdout = (done.stdout or b"").decode("utf-8", errors="replace")
    stderr = (done.stderr or b"").decode("utf-8", errors="replace")
    if done.returncode != 0:
        detail = _last_nonempty_line(stderr) or _last_nonempty_line(stdout)
        suffix = f": {detail}" if detail else ""
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {tool} exited {done.returncode} while checking "
            f"{target}{suffix} (this tree's driver is version {wanted}); {rebuild}."
        )
    return stdout


def _parse_modinfo_version(stdout: str, target: str, wanted: str, rebuild: str) -> str:
    """Return the single newline-ended version line from ``modinfo -F version``."""
    if not stdout or not stdout.strip():
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {MODINFO_TOOL} printed no version for {target} "
            f"(version unknown), and this tree's driver (MODULE_VERSION in "
            f"{DRIVER_SOURCE}) is version {wanted}; {rebuild}."
        )
    if not stdout.endswith("\n"):
        shown = _format_version_token(stdout)
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {MODINFO_TOOL} output for {target} did not end with "
            f"a newline ({shown}), and this tree's driver (MODULE_VERSION in "
            f"{DRIVER_SOURCE}) is version {wanted}; {rebuild}."
        )
    lines = stdout[:-1].split("\n")
    if len(lines) != 1:
        sample = [
            _format_version_token(line) if line else repr("") for line in lines[:3]
        ]
        reported = ", ".join(sample)
        if len(lines) > 3:
            reported += f", ... ({len(lines)} lines total)"
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {MODINFO_TOOL} reported multiple versions "
            f"({reported}) for {target}, and this tree's driver "
            f"(MODULE_VERSION in {DRIVER_SOURCE}) is version {wanted}; {rebuild}."
        )
    return lines[0]


def check_initrd_driver_version(
    initrd: Path, repo: Path, *, wanted: str | None = None
) -> list[str]:
    """Fail unless every unpacked ``frost_net10g`` module matches the tree.

    Unpacks the initramfs into a private temporary directory with
    ``unmkinitramfs`` (which extracts the early section and the first
    compressed archive, the layout produced by ``update-initramfs``), finds
    every regular file named ``frost_net10g.ko`` (or with ``.xz``, ``.zst``,
    or ``.gz``), and reads each copy's version with ``modinfo -F version``.
    Passes only if at least one copy exists and every copy reports the tree's
    exact ``MODULE_VERSION``. The Linux stage also verifies the loaded
    driver's version directly from ``/sys/module/frost_net10g/version`` after
    boot.
    """
    wanted = wanted or source_driver_version(repo)
    rebuild = DRIVER_REBUILD_REMEDY
    for tool in (UNMKINITRAMFS_TOOL, MODINFO_TOOL):
        if shutil.which(tool) is None:
            raise LinuxEnvironmentError(
                f"{ENV_NOT_READY}: {tool} is not installed on PATH (needed to check "
                f"{DRIVER_MODULE} in {initrd}; this tree's driver is version "
                f"{wanted}); install {tool} or {rebuild}."
            )
    tmpdir: Path | None = None
    try:
        tmpdir = Path(tempfile.mkdtemp(prefix="frost-initrd-"))
        _run_initrd_tool(
            UNMKINITRAMFS_TOOL,
            [os.path.abspath(initrd), str(tmpdir)],
            UNMKINITRAMFS_TIMEOUT_S,
            str(initrd),
            wanted,
            rebuild,
        )
        modules: list[Path] = []
        for root, dirs, files in os.walk(
            tmpdir, followlinks=False, onerror=_raise_oserror
        ):
            dirs.sort()
            files.sort()
            root_path = Path(root)
            for name in dirs:
                if name in DRIVER_MODULE_FILENAMES and (root_path / name).is_symlink():
                    rel = (root_path / name).relative_to(tmpdir).as_posix()
                    raise LinuxEnvironmentError(
                        f"{ENV_NOT_READY}: {initrd} ({rel}) is a symbolic link, not "
                        f"a regular {DRIVER_MODULE} module; this tree's driver "
                        f"(MODULE_VERSION in {DRIVER_SOURCE}) is version {wanted}; "
                        f"{rebuild}."
                    )
            for name in files:
                if name not in DRIVER_MODULE_FILENAMES:
                    continue
                entry = root_path / name
                if not stat.S_ISREG(entry.lstat().st_mode):
                    rel = entry.relative_to(tmpdir).as_posix()
                    raise LinuxEnvironmentError(
                        f"{ENV_NOT_READY}: {initrd} ({rel}) is not a regular "
                        f"{DRIVER_MODULE} module; this tree's driver "
                        f"(MODULE_VERSION in {DRIVER_SOURCE}) is version {wanted}; "
                        f"{rebuild}."
                    )
                modules.append(entry)
        if not modules:
            raise LinuxEnvironmentError(
                f"{ENV_NOT_READY}: {initrd} carries no {DRIVER_MODULE} module, and "
                f"this tree's driver (MODULE_VERSION in {DRIVER_SOURCE}) is version "
                f"{wanted}; {rebuild}."
            )
        for module_path in modules:
            rel = module_path.relative_to(tmpdir).as_posix()
            target = f"{initrd} ({rel})"
            stdout = _run_initrd_tool(
                MODINFO_TOOL,
                ["-F", "version", str(module_path)],
                MODINFO_TIMEOUT_S,
                target,
                wanted,
                rebuild,
            )
            found_version = _parse_modinfo_version(stdout, target, wanted, rebuild)
            if found_version != wanted:
                shown = _format_version_token(found_version)
                raise LinuxEnvironmentError(
                    f"{ENV_NOT_READY}: {target} has {DRIVER_MODULE} version {shown}, "
                    f"and this tree's driver (MODULE_VERSION in {DRIVER_SOURCE}) is "
                    f"version {wanted}; {rebuild}."
                )
        return [
            f"the initramfs carries {DRIVER_MODULE} version {wanted} "
            "(checked: the early section and the first compressed archive)"
        ]
    except LinuxEnvironmentError:
        raise
    except Exception as error:  # noqa: BLE001 - one boundary for any check failure
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: cannot check the {DRIVER_MODULE} version in "
            f"{initrd}: {type(error).__name__}: {error}. The initramfs has to carry "
            f"version {wanted}; {rebuild}."
        ) from error
    finally:
        if tmpdir is not None:
            _remove_tree(tmpdir)


def subnet_note(root: LinuxRoot) -> list[str]:
    """Report whether the NFS server shares the board's subnet.

    After loopback drops the link, the connected route returns automatically;
    a gateway route may not. ``nettest_command`` checks root access afterward.
    """
    fields = root.ip.split(":")
    if len(fields) < 4:
        return []  # dhcp, or no netmask to compare against
    try:
        board = ipaddress.ip_interface(f"{fields[0]}/{fields[3]}")
        server = ipaddress.ip_address(root.server)
    except ValueError:
        return []
    if server in board.network:
        return [f"the server shares the board's subnet ({board.network})"]
    return [
        f"the server {server} is outside the board's subnet {board.network}: "
        f"{LINUX_NET_COMMAND} takes the root's interface down, and only its "
        "connected route comes back, so the root may not"
    ]


# The roots have no usable root password, so the console login needs a getty
# autologin. The drop-in is in docs/ubuntu_nfsroot.md, "Configure the root".
CONSOLE_UNIT = "serial-getty@ttyS0.service"
CONSOLE_AUTOLOGIN = "--autologin"


def console_autologin_files(export: Path) -> list[Path]:
    """Return the export's console overrides that configure an autologin."""
    unit_dir = export / "etc/systemd/system"
    candidates = [
        unit_dir / CONSOLE_UNIT,
        *sorted((unit_dir / f"{CONSOLE_UNIT}.d").glob("*.conf")),
    ]
    found = []
    for candidate in candidates:
        try:
            text = candidate.read_text(errors="replace")
        except OSError:
            continue
        # A commented-out drop-in does not enable autologin.
        live = [
            line
            for line in text.splitlines()
            if not line.lstrip().startswith(("#", ";"))
        ]
        if any(CONSOLE_AUTOLOGIN in line for line in live):
            found.append(candidate)
    return found


def linux_root_preflight(
    root: LinuxRoot, repo: Path, environment: Mapping[str, str] = os.environ
) -> list[str]:
    """Check the NFS root, install test programs, and return diagnostic notes.

    Raise ``LinuxEnvironmentError`` with an ``ENV_NOT_READY`` message for setup
    failures so they are not reported as RTL regressions. This is the one
    boundary of the preflight: any other exception from inside it becomes the
    same error, with its message masked, so no traceback reaches the user.
    """
    remember_serial(environment)
    try:
        return _linux_root_preflight(root, repo, environment)
    except LinuxEnvironmentError:
        raise
    except Exception as error:  # noqa: BLE001
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: the preflight failed unexpectedly "
            f"({type(error).__name__}: {error})"
        ) from None


def _linux_root_preflight(
    root: LinuxRoot, repo: Path, environment: Mapping[str, str]
) -> list[str]:
    """Run the preflight checks; see ``linux_root_preflight``."""
    notes = []
    if not root.export.is_dir():
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: the export {root.export} is not a directory on "
            f"this host. {LINUX_NFSROOT_ENV} names the server's export, and the "
            "stage installs into it and reads the tree's console configuration, "
            "so the loader has to run where that directory is."
        )
    reason = probe_nfs3_tcp(root.server)
    if reason is not None:
        raise LinuxEnvironmentError(f"{ENV_NOT_READY}: {reason}")
    notes.append(f"{root.nfsroot} answers an NFSv3 NULL call over TCP")
    for name, path in (
        (LINUX_KERNEL_ENV, root.kernel),
        (LINUX_INITRD_ENV, root.initrd),
    ):
        if not path.is_file():
            raise LinuxEnvironmentError(
                f"{ENV_NOT_READY}: {name}={path} is not a file on this host. "
                "The loader packs the kernel and the initramfs by path; copy "
                "both to this host if it is not the server."
            )
        if path.stat().st_size == 0:
            raise LinuxEnvironmentError(f"{ENV_NOT_READY}: {name}={path} is empty")
    release = kernel_image_release(root.kernel)
    if release is None:
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {LINUX_KERNEL_ENV}={root.kernel} carries no "
            "'Linux version' banner, so it is not an uncompressed flat Image. "
            "See docs/ubuntu_nfsroot.md for extracting the Ubuntu vmlinuz payload."
        )
    expected = root.release or KERNEL_RELEASE
    if release != expected:
        pin = (
            "docs/ubuntu_nfsroot.md"
            if root.system == "ubuntu"
            else "linux/debian_kernel.py"
        )
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: {LINUX_KERNEL_ENV}={root.kernel} is "
            f"{release}, and this tree pins {expected} for {root.system} ({pin}). "
            "Install that kernel and its matching initramfs."
        )
    initrd_mib = root.initrd.stat().st_size / (1 << 20)
    notes.append(
        f"kernel {root.kernel} ({release}), initramfs {root.initrd} "
        f"({initrd_mib:.1f} MiB)"
    )
    if root.dtb is not None:
        if not root.dtb.is_file():
            raise LinuxEnvironmentError(
                f"{ENV_NOT_READY}: {LINUX_DTB_ENV}={root.dtb} is not a file on this host"
            )
        dtb_bytes = root.dtb.read_bytes()
        if len(dtb_bytes) < 40:
            raise LinuxEnvironmentError(
                f"{ENV_NOT_READY}: {LINUX_DTB_ENV}={root.dtb} is shorter than an FDT header"
            )
        magic, totalsize = struct.unpack_from(">2I", dtb_bytes, 0)
        if magic != 0xD00DFEED or totalsize != len(dtb_bytes):
            raise LinuxEnvironmentError(
                f"{ENV_NOT_READY}: {LINUX_DTB_ENV}={root.dtb} is not a valid compiled DTB"
            )
        if totalsize + 0x2000 > 0x10000:
            raise LinuxEnvironmentError(
                f"{ENV_NOT_READY}: {LINUX_DTB_ENV}={root.dtb} ({totalsize} B) "
                "exceeds the boot DTB slot"
            )
        notes.append(f"device tree {root.dtb} ({totalsize} B)")
    notes.extend(initrd_driver_note(root.initrd))
    if root.net10g_version:
        notes.extend(
            check_initrd_driver_version(root.initrd, repo, wanted=root.net10g_version)
        )
    else:
        notes.extend(check_initrd_driver_version(root.initrd, repo))
    if root.release:
        notes.extend(check_root_dkms(root, repo))
    notes.extend(subnet_note(root))
    consoles = console_autologin_files(root.export)
    if not consoles:
        raise LinuxEnvironmentError(
            f"{ENV_NOT_READY}: no {CONSOLE_AUTOLOGIN} in the export's "
            f"{CONSOLE_UNIT} override. The stage logs in on the UART, and "
            "the root has no usable password, so the console getty has to "
            "log root in by itself; add the drop-in from "
            'docs/ubuntu_nfsroot.md, "Configure the root".'
        )
    notes.append(f"console autologin from {consoles[0]}")
    cross = resolve_cross_compile(repo, environment)
    notes.append(install_root_programs(repo, root.export, cross))
    if not root.release:
        notes.append(install_root_module(root.export, cross, environment))
    return notes


def memerr_source_version(repo: Path) -> str:
    """Read the memory error driver's version from its module source."""
    return source_driver_version(repo, Path("linux/frost-memerr/frost_memerr.c"))


def check_root_dkms(root: LinuxRoot, repo: Path) -> list[str]:
    """Verify the selected modules' versions and ABI inside a named root."""
    versions = {
        DRIVER_MODULE: root.net10g_version or source_driver_version(repo),
        MEMERR.name: root.memerr_version or memerr_source_version(repo),
    }
    notes = []
    for module, expected in versions.items():
        target = f"{root.system} {module}"
        remedy = "install the DKMS module for this root and rebuild its initramfs"
        args = ["-b", str(root.export), "-k", root.release or KERNEL_RELEASE]
        version = _run_initrd_tool(
            MODINFO_TOOL,
            [*args, "-F", "version", module],
            MODINFO_TIMEOUT_S,
            target,
            expected,
            remedy,
        ).splitlines()
        magic = _run_initrd_tool(
            MODINFO_TOOL,
            [*args, "-F", "vermagic", module],
            MODINFO_TIMEOUT_S,
            target,
            expected,
            remedy,
        ).split()
        if version != [expected] or magic[:1] != [root.release]:
            raise LinuxEnvironmentError(
                f"{ENV_NOT_READY}: {target} must be version {expected} for "
                f"{root.release}; {remedy}"
            )
        notes.append(f"{target} version {expected} for {root.release}")
    return notes


def nettest_repeat(environment: Mapping[str, str] = os.environ) -> int:
    """Return the number of network test repetitions ``NETTEST_REPEAT_ENV`` asks for."""
    text = environment.get(NETTEST_REPEAT_ENV, "").strip()
    if not text:
        return 1
    if not text.isdigit() or not 1 <= int(text) <= NETTEST_REPEAT_MAX:
        raise ValueError(
            f"{NETTEST_REPEAT_ENV}={text!r}: give a whole number from 1 to "
            f"{NETTEST_REPEAT_MAX}"
        )
    return int(text)


def nettest_poke(environment: Mapping[str, str] = os.environ) -> int:
    """Return the seconds into the test ``NETTEST_POKE_ENV`` asks for, or 0."""
    text = environment.get(NETTEST_POKE_ENV, "").strip()
    if not text:
        return 0
    if not text.isdigit() or not 1 <= int(text) <= NETTEST_POKE_MAX_S:
        raise ValueError(
            f"{NETTEST_POKE_ENV}={text!r}: give a whole number of seconds from 1 "
            f"to {NETTEST_POKE_MAX_S}"
        )
    return int(text)


def nettest_poke_command(poke_s: int, tag: str) -> str:
    """Return the shell text that schedules one NFS request ``poke_s`` seconds on.

    A subshell starts ``timeout`` and ``sleep`` while the root is reachable,
    detached so the test starts at once and the interactive shell neither
    waits for it nor reports it; init reaps it. When the sleep ends, the shell
    builtin ``[ -e ]`` looks up a name in the root's ``/root`` that has never
    existed (``tag`` makes it unique), so no dentry, positive or negative, can
    answer it: the client must send a LOOKUP to the server. On the ``hard``
    mount that request waits until the link is back. Its output is discarded
    and the descriptors that restore the link are closed in it.
    """
    probe = LINUX_ROOT_ALIVE_FILE.rsplit("/", 1)[0] + f"/.frost_poke.{tag}"
    return (
        f"( timeout -k 5 {poke_s + NETTEST_POKE_GRACE_S} sh -c "
        f'"sleep {poke_s}; [ -e {probe} ]" > /dev/null 2>&1 3>&- 4>&- 5>&- & ); '
        f"echo FROST_NET_DIAG: nfs poke scheduled at +{poke_s} s; "
    )


def nettest_command(interface: str, repeat: int = 1, poke_s: int = 0) -> str:
    """Return a shell command that runs frost_nettest and restores the root's link.

    Copy the static binary to tmpfs so instruction or library faults cannot
    block on the root while loopback takes the link down. Disable IPv6 during
    the test: autoconfiguration traffic returning through loopback fails idle
    checks. IPv4 ARP requests for the NFS server can still go out while the
    interface is looped; the test captures them and accounts for them.
    Require a successful dentry and inode cache drop before the test.
    The test opens its sysfs descriptors before taking the interface down.
    Hold it down for 65 seconds to expire NFS's default directory attribute
    cache: dropping caches alone allows pathname lookups before interface-down
    to refresh it.
    The test leaves the interface down with loopback off.

    Open restoration files while the link is up. Restore the saved MTU and
    flags using shell built-ins and those descriptors, then enable IPv6.
    Absolute sysfs and proc lookups can revalidate the NFS root. The login
    shell maps the NFS root; reclaim of its pages can block recovery.
    The bounded helper's exec can also block if the link stays down,
    causing a stage TIMEOUT.

    Create a file on the root, sync, and remove it under a timeout. The printed
    status checks that the link, route, server access, and writes recovered.

    With ``repeat`` above 1, run all of that ``repeat`` times in one loop:
    each repetition restores the link and checks the root before the next.
    The test learns its repetition from ``FROST_NETTEST_REPETITION`` and
    prints the verdicts of all but the last under ``FROST_NET_DIAG``. A root
    that does not come back ends the loop.

    With ``poke_s`` above 0, each run of the test is preceded, after the cache
    drop, by ``nettest_poke_command``: an NFS request ``poke_s`` seconds into
    the test, inside its link hold-down.
    """
    sysfs = shlex.quote(f"/sys/class/net/{interface}")
    ipv6 = shlex.quote(f"/proc/sys/net/ipv6/conf/{interface}/disable_ipv6")
    run_nettest = (
        f"FROST_NETTEST_EXPIRE_NFS_CACHE=1 {LINUX_TMPFS}/{LINUX_NET_COMMAND} "
        f"{shlex.quote(interface)}"
    )
    if repeat > 1:
        poke = nettest_poke_command(poke_s, "$$.$r") if poke_s else ""
        return (
            f"r=1; while [ $r -le {repeat} ]; do "
            f'if [ $r -lt {repeat} ]; then t=FROST_NET_DIAG; d=" rep=$r"; '
            "else t=FROST_NET_LOOPBACK; d=; fi; "
            f"m=$(cat {sysfs}/mtu); f=$(cat {sysfs}/flags); echo 1 > {ipv6}; "
            f"cp {LINUX_ROOT_BIN}/{LINUX_NET_COMMAND} {LINUX_TMPFS}/; "
            "{ if echo 2 > /proc/sys/vm/drop_caches; then "
            f"{poke}"
            f"FROST_NETTEST_REPETITION=$r/{repeat} "
            f"{run_nettest}; "
            'else echo "$t"_FAIL"$d" drop_caches; fi; '
            "echo $m >&3; echo $f >&4; echo 0 >&5; "
            f"}} 3> {sysfs}/mtu 4> {sysfs}/flags 5> {ipv6}; "
            f"timeout -k 5 {LINUX_ROOT_SYNC_S} sh -c "
            f'"echo frost > {LINUX_ROOT_ALIVE_FILE} && sync && '
            f'rm -f {LINUX_ROOT_ALIVE_FILE}"; '
            f"s=$?; echo {LINUX_ROOT_ALIVE_TOKEN}=$s; [ $s = 0 ] || break; "
            "r=$((r+1)); done"
        )
    poke = nettest_poke_command(poke_s, "$$") if poke_s else ""
    return (
        f"m=$(cat {sysfs}/mtu); f=$(cat {sysfs}/flags); echo 1 > {ipv6}; "
        f"cp {LINUX_ROOT_BIN}/{LINUX_NET_COMMAND} {LINUX_TMPFS}/; "
        "{ if echo 2 > /proc/sys/vm/drop_caches; then "
        f"{poke}"
        f"{run_nettest}; "
        "else echo FROST_NET_LOOPBACK'_'FAIL drop_caches; fi; "
        "echo $m >&3; echo $f >&4; echo 0 >&5; "
        f"}} 3> {sysfs}/mtu 4> {sysfs}/flags 5> {ipv6}; "
        f"timeout -k 5 {LINUX_ROOT_SYNC_S} sh -c "
        f'"echo frost > {LINUX_ROOT_ALIVE_FILE} && sync && '
        f'rm -f {LINUX_ROOT_ALIVE_FILE}"; '
        f"echo {LINUX_ROOT_ALIVE_TOKEN}=$?"
    )


def counter_values(serial_buf: str) -> dict[str, str]:
    """Return fields from passing ``frost_stress --counters`` lines.

    The format is ``FROST_COUNTERS: scope=exec-child cycles=N instret=N time=N
    ipc_x1000=N verdict=PASS``. ``LINUX_COUNTER_FAIL_RE`` handles unavailable
    counters and other failures.
    """
    counts: dict[str, str] = {}
    for fields in LINUX_COUNTER_RE.findall(serial_buf):
        counts.update(field.split("=", 1) for field in fields.split())
    return counts


def tolerated_systemd_units(serial_buf: str) -> list[str]:
    """Return session scopes when they alone explain the last degraded state.

    A complete successful listing and Result=resources for every failed unit
    are required. Missing results, an empty listing and other failures fail
    the systemd check.
    """
    states = list(LINUX_SYSTEMD_STATE_RE.finditer(serial_buf))
    if not states or states[-1].group(1) != "degraded":
        return []
    checks = list(re.finditer(r"^\r*systemd-check[\r]*\n", serial_buf, re.MULTILINE))
    if not checks or checks[-1].end() > states[-1].start():
        return []
    check = serial_buf[checks[-1].end() : states[-1].start()]
    statuses = re.findall(
        r"^\r*failed_list_status=([^\r\n]*)[\r]*\n", check, re.MULTILINE
    )
    if statuses != ["0"]:
        return []
    units = re.findall(
        r"^\r*failed_unit=(\S+) result=([^\r\n]*)[\r]*\n", check, re.MULTILINE
    )
    counts = re.findall(r"^\r*failed_count=([^\r\n]*)[\r]*\n", check, re.MULTILINE)
    if (
        counts != [str(len(units))]
        or not units
        or any(
            not re.fullmatch(r"session-[0-9]+\.scope", unit) or result != "resources"
            for unit, result in units
        )
    ):
        return []
    return [unit for unit, _ in units]


def systemd_state(serial_buf: str) -> str | None:
    """Return the last state, accepting only logind session resource failures."""
    states = LINUX_SYSTEMD_STATE_RE.findall(serial_buf)
    if tolerated_systemd_units(serial_buf):
        return LINUX_SYSTEMD_RUNNING
    return states[-1] if states else None


def root_alive_status(serial_buf: str) -> int | None:
    """Return the last post-loopback root-access status, or None if absent.

    Zero means the file creation, sync, and removal all succeeded.
    """
    matches = LINUX_ROOT_ALIVE_RE.findall(serial_buf)
    return int(matches[-1]) if matches else None


def root_mount_verdict(
    serial_buf: str, nfsroot: str, *, tcp: bool = False
) -> tuple[bool, str]:
    """Require ``findmnt`` to report the packed NFS export mounted with ``vers=3``."""
    match = LINUX_ROOT_MOUNT_RE.search(serial_buf)
    if match is None:
        return False, f"{LINUX_ROOT_MOUNT_COMMAND}: no nfs line for '/'"
    fstype, source, options = match.groups()
    want_server, _, want_path = nfsroot.partition(":")
    got_server, _, got_path = source.partition(":")
    if got_path.rstrip("/") != want_path.rstrip("/"):
        return False, (f"/ is {fstype} from {source}, not the packed export {nfsroot}")
    if got_server != want_server:
        # Require an exact server match, including hostname versus address.
        return False, (
            f"/ is {fstype} from {source}, and {LINUX_NFSROOT_ENV} names that "
            f"server {want_server}; give it as the address the mount shows"
        )
    required = (LINUX_ROOT_MOUNT_VERS, "proto=tcp") if tcp else (LINUX_ROOT_MOUNT_VERS,)
    missing = next(
        (option for option in required if option not in options.split(",")), None
    )
    if missing:
        return False, (f"/ is {fstype} from {source} without {missing}: {options}")
    return True, f"/ on {source} ({fstype},{options})"


def nettest_diag_verdicts(serial_buf: str) -> dict[int, tuple[str, str]]:
    """Return each diagnostic repetition's verdict and reason, by repetition."""
    return {
        int(rep): (verdict, reason.strip())
        for verdict, rep, reason in LINUX_NET_DIAG_RE.findall(serial_buf)
    }


def nettest_diag_problems(serial_buf: str, repeat: int) -> list[str]:
    """Name the diagnostic repetitions that failed or printed no verdict."""
    verdicts = nettest_diag_verdicts(serial_buf)
    problems = []
    for rep in range(1, repeat):
        verdict, reason = verdicts.get(rep, ("", ""))
        if not verdict:
            problems.append(f"repetition {rep}: no verdict")
        elif verdict == "FAIL":
            problems.append(f"repetition {rep}: {reason}")
    return problems


def driver_version_verdict(serial_buf: str, expected: str) -> tuple[bool, str]:
    """Require ``/sys/module/frost_net10g/version`` to equal ``expected``."""
    prompt_at = serial_buf.find(LINUX_LOGIN_PROMPT)
    region = serial_buf[prompt_at:] if prompt_at >= 0 else serial_buf
    matches = LINUX_DRIVER_VERSION_RE.findall(region)
    if not matches:
        return (
            False,
            f"{LINUX_DRIVER_VERSION_PATH}: no {LINUX_DRIVER_VERSION_TOKEN}= line "
            f"after login; expected {DRIVER_MODULE} version {expected}; "
            f"{DRIVER_REBUILD_REMEDY}",
        )
    if len(matches) != 1:
        return (
            False,
            f"{LINUX_DRIVER_VERSION_PATH}: multiple {LINUX_DRIVER_VERSION_TOKEN}= "
            f"lines after login; expected {DRIVER_MODULE} version {expected}; "
            f"{DRIVER_REBUILD_REMEDY}",
        )
    got = matches[0]
    if not got or got == LINUX_DRIVER_VERSION_MISSING:
        return (
            False,
            f"{LINUX_DRIVER_VERSION_PATH} is missing or unreadable on the running "
            f"system; expected {DRIVER_MODULE} version {expected}; "
            f"{DRIVER_REBUILD_REMEDY}",
        )
    if got != expected:
        shown = _format_version_token(got)
        return (
            False,
            f"loaded {DRIVER_MODULE} ({LINUX_DRIVER_VERSION_PATH}) is version "
            f"{shown}, and this tree's driver (MODULE_VERSION in {DRIVER_SOURCE}) "
            f"is version {expected}; {DRIVER_REBUILD_REMEDY}",
        )
    return True, f"NIC driver {expected}"


LINUX_ISA_PROBE_PROGRAM = "frost_isa_probe"
LINUX_ISA_PROBE_TOKEN = "FROST_ISA_PROBE"
LINUX_ISA_PROBE_SUMMARY_TOKEN = "FROST_ISA_PROBE_SUMMARY"
LINUX_ISA_PROBE_EXIT_TOKEN = "FROST_ISA_PROBE_EXIT"
LINUX_ISA_EXPECT_CHOICES = ("absent", "present")
LINUX_ISA_EXPECT_DEFAULT = "absent"
LINUX_ISA_PROBE_MIN_VLENB = 16
LINUX_ISA_PROBE_MAX_VLENB = 256
LINUX_ISA_PROBE_TIMEOUT_S = {"absent": 45, "present": 420}
LINUX_ISA_PROBE_CASES: dict[str, tuple[str, ...]] = {
    "absent": ("discover", "zvvm", "illegal", "signal", "ptrace"),
    "present": (
        "discover",
        "zvvm",
        "switch",
        "signal",
        "ptrace",
        "core",
        "fork",
        "exec",
        "first-use",
    ),
}
LINUX_ISA_CASE_RE = re.compile(
    r"^\r*"
    + LINUX_ISA_PROBE_TOKEN
    + r" id=([0-9a-fA-F]+) case=([a-z-]+) verdict=(PASS|FAIL)((?: [a-z0-9_]+=\S+)*)[ \t\r]*\n",
    re.MULTILINE,
)
LINUX_ISA_SUMMARY_RE = re.compile(
    r"^\r*"
    + LINUX_ISA_PROBE_SUMMARY_TOKEN
    + r" id=([0-9a-fA-F]+) mode=(present|absent|unknown) passed=(\d+) failed=(\d+) "
    r"verdict=(PASS|FAIL)[ \t\r]*\n",
    re.MULTILINE,
)
LINUX_ISA_EXIT_RE = re.compile(
    r"^\r*" + LINUX_ISA_PROBE_EXIT_TOKEN + r" id=([0-9a-fA-F]+) rc=(\d+)[ \t\r]*\n",
    re.MULTILINE,
)
_ZVL_EXT_RE = re.compile(r"^zvl(\d+)b$")


def default_linux_isa_expect(
    board: str, *, vector: bool = False, vlen: int | None = None
) -> str:
    """Choose the CLI probe mode for the selected target and vector options."""
    if vlen == 0:
        return "absent"
    return "present" if board == "x3" or vector else "absent"


def _is_supported_vlenb(vlenb: int) -> bool:
    """Return True if ``vlenb`` is a supported power-of-two register byte width."""
    return (
        LINUX_ISA_PROBE_MIN_VLENB <= vlenb <= LINUX_ISA_PROBE_MAX_VLENB
        and (vlenb & (vlenb - 1)) == 0
    )


def _max_zvl_vlenb_from_tokens(tokens: list[str]) -> int | None:
    """Return the byte width of the widest ``zvl<N>b`` token, or None."""
    widest_bits = 0
    for token in tokens:
        match = _ZVL_EXT_RE.match(token.strip().lower())
        if match is None:
            continue
        bits = int(match.group(1))
        if bits >= 128 and (bits & (bits - 1)) == 0 and bits > widest_bits:
            widest_bits = bits
    if widest_bits == 0:
        return None
    vlenb = widest_bits // 8
    return vlenb if _is_supported_vlenb(vlenb) else None


def dtb_isa_vlenb(dtb: Path) -> int | None:
    """Return the ``vlenb`` advertised by enabled hart 0, or None."""
    try:
        info = fdt_cpu_isa_info(dtb.read_bytes())
    except (OSError, ValueError):
        return None
    return _max_zvl_vlenb_from_tokens(
        (info["isa_tokens"] or []) + (info["ext_tokens"] or [])
    )


def resolve_isa_vlenb(
    repo: Path,
    board: str = "x3",
    dtb: Path | None = None,
    *,
    vector: bool | None = None,
    vlen: int | None = None,
) -> int | None:
    """Derive expected ``vlenb`` from the supplied DTB, VCU118 options/metadata, or RTL."""
    if dtb is not None:
        from_dtb = dtb_isa_vlenb(dtb)
        if from_dtb is not None:
            return from_dtb
    if board == "vcu118" and vector:
        if vlen is not None and vlen > 0:
            bits = vlen
        else:
            meta = read_vcu118_bitstream_metadata(repo)
            bits = int(meta["vlen"]) if (meta is not None and meta["vector"]) else 0
        if bits > 0 and bits % 8 == 0 and _is_supported_vlenb(bits // 8):
            return bits // 8
    # The full board wrapper may forward a named parameter rather than a literal.
    # Keep the source-only fallback for archived tops without a subsystem file.
    try:
        bits, _ = board_vector_config(board, repo, vector=bool(vector))
    except (OSError, ValueError):
        bits = 0
    if bits:
        return bits // 8
    for path, pattern in (
        (repo / f"boards/{board}/{board}_frost.sv", r"\.VLEN\(\s*(\d+)\s*\)"),
        (repo / "hw/rtl/frost.sv", r"\bVLEN\s*=\s*(\d+)"),
    ):
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        match = re.search(pattern, text)
        if match is not None:
            bits = int(match.group(1))
            if bits % 8 == 0 and _is_supported_vlenb(bits // 8):
                return bits // 8
    return None


def isa_probe_command(
    run_id: str,
    expect: str = LINUX_ISA_EXPECT_DEFAULT,
    vlenb: int | None = None,
    zvvm_mask: int | None = None,
) -> str:
    """Return one shell command that runs frost_isa_probe and prints its exit line."""
    limit = LINUX_ISA_PROBE_TIMEOUT_S[expect]
    vlenb_arg = f"--vlenb {vlenb} " if vlenb is not None else ""
    if zvvm_mask is not None:
        if type(zvvm_mask) is not int or not 0 <= zvvm_mask <= 7:
            raise ValueError("Expected a three-bit Zvvm mask")
        vlenb_arg += f"--zvvm-mask {zvvm_mask} "
    return (
        f"timeout -k 5 {limit} {LINUX_ROOT_BIN}/{LINUX_ISA_PROBE_PROGRAM} "
        f"suite {vlenb_arg}--run-id {run_id}; "
        f"printf '{LINUX_ISA_PROBE_EXIT_TOKEN} id=%s rc=%s\\n' {run_id} \"$?\""
    )


def _isa_case_problems(
    case: str,
    fields: Mapping[str, str],
    expect: str,
    vlenb: int | None,
    zvvm_mask: int | None = None,
    zvvm_state: bool | None = None,
) -> list[str]:
    """Validate required positive coverage fields for one passing case record."""

    def want_int(key: str) -> int | None:
        raw = fields.get(key)
        return int(raw) if raw is not None and raw.isdigit() else None

    problems: list[str] = []
    if case == "zvvm":
        hw = want_int("hw_mask")
        dt = want_int("dt_mask")
        state = want_int("state")
        if hw is None or hw > 7 or (zvvm_mask is not None and hw != zvvm_mask):
            return [f"zvvm hw_mask={hw}"]
        # The general Linux probe also accepts wider VLENs. Matrix state
        # requires a width supported by the vector hardware.
        matrix_width = vlenb is not None and 8 * vlenb in SUPPORTED_VECTOR_VLENS
        if (
            state not in (0, 1)
            or (hw and not state)
            or ((expect == "absent" or not matrix_width) and (hw or state))
            or (zvvm_state is not None and state != int(zvvm_state))
        ):
            problems.append(f"zvvm state={state}")
        # Four tile operations, three integer dot widths and one BF16 form.
        checked = (
            (15 if hw & 1 else 0) | (112 if hw & 2 else 0) | (128 if hw & 4 else 0)
        )
        allowed = (48 if hw & 1 else 0) | (14 if hw & 2 else 0) | (1 if hw & 4 else 0)
        if dt is None or dt & ~allowed:
            problems.append(f"zvvm dt_mask={dt}")
        for key, expected in (
            ("checked", checked),
            ("absent", 255 ^ checked),
            ("pc_match", 255 ^ checked),
        ):
            if want_int(key) != expected:
                problems.append(f"zvvm {key}={fields.get(key)!r}")
        return problems
    if expect == "absent":
        if case == "discover" and fields.get("mode") != "absent":
            problems.append(f"discover mode={fields.get('mode')!r}")
        elif case == "illegal":
            for key in ("sigill", "pc_match", "scalar_pre"):
                if (want_int(key) or 0) < 1:
                    problems.append(f"illegal {key}={fields.get(key)!r}")
        elif case == "signal":
            if (want_int("rounds") or 0) < 1:
                problems.append(f"signal rounds={fields.get('rounds')!r}")
            if want_int("end_magic") != 0 or want_int("end_size") != 0:
                problems.append(
                    f"signal end=({fields.get('end_magic')},{fields.get('end_size')})"
                )
        elif case == "ptrace":
            for key in ("gpr_ok", "einval"):
                if (want_int(key) or 0) < 1:
                    problems.append(f"ptrace {key}={fields.get(key)!r}")
        return problems

    regset_bytes = (40 + 32 * vlenb) if vlenb is not None else None
    if case == "discover":
        if fields.get("mode") != "present":
            problems.append(f"discover mode={fields.get('mode')!r}")
        got_vlenb = want_int("vlenb")
        if vlenb is not None:
            if got_vlenb != vlenb:
                problems.append(f"discover vlenb={fields.get('vlenb')!r}")
        elif got_vlenb is None or not _is_supported_vlenb(got_vlenb):
            problems.append(f"discover vlenb={fields.get('vlenb')!r}")
        if (want_int("smoke") or 0) < 1:
            problems.append(f"discover smoke={fields.get('smoke')!r}")
    elif case == "first-use":
        if want_int("traps_before") != 0:
            problems.append(f"first-use traps_before={fields.get('traps_before')!r}")
        if want_int("traps_phase1") != 1 or want_int("traps_phase2") != 1:
            problems.append(
                f"first-use traps=({fields.get('traps_phase1')},{fields.get('traps_phase2')})"
            )
        if want_int("missed") != 0 or (want_int("init_zero") or 0) < 1:
            problems.append(
                f"first-use missed={fields.get('missed')} init_zero={fields.get('init_zero')}"
            )
    elif case == "switch":
        if (want_int("rounds_a") or 0) < 64 or (want_int("rounds_b") or 0) < 64:
            problems.append(
                f"switch rounds=({fields.get('rounds_a')},{fields.get('rounds_b')})"
            )
    elif case == "signal":
        if (
            (want_int("normal_rounds") or 0) < 8
            or (want_int("alt_rounds") or 0) < 8
            or (want_int("clobbers") or 0) < 16
        ):
            problems.append(
                f"signal rounds=({fields.get('normal_rounds')},{fields.get('alt_rounds')}) "
                f"clobbers={fields.get('clobbers')}"
            )
    elif case == "ptrace":
        if (
            (want_int("inactive_einval") or 0) < 1
            or regset_bytes is None
            or want_int("active_bytes") != regset_bytes
            or (want_int("setregset_ok") or 0) < 1
            or (want_int("resumed_ok") or 0) < 1
        ):
            problems.append(
                f"ptrace inactive={fields.get('inactive_einval')} "
                f"bytes={fields.get('active_bytes')} "
                f"setregset={fields.get('setregset_ok')} "
                f"resumed={fields.get('resumed_ok')}"
            )
    elif case == "core":
        if (
            (want_int("scalar_ok") or 0) < 1
            or regset_bytes is None
            or want_int("note_bytes") != regset_bytes
            or (want_int("restored") or 0) < 1
        ):
            problems.append(
                f"core scalar={fields.get('scalar_ok')} "
                f"bytes={fields.get('note_bytes')} restored={fields.get('restored')}"
            )
    elif case == "fork":
        for key in ("ctrl_ok", "inactive_einval", "init_zero", "isolated"):
            if (want_int(key) or 0) < 1:
                problems.append(f"fork {key}={fields.get(key)!r}")
    elif case == "exec":
        for key in ("on_ok", "off_sigill"):
            if (want_int(key) or 0) < 1:
                problems.append(f"exec {key}={fields.get(key)!r}")
    return problems


def isa_probe_verdict(
    serial_buf: str,
    run_id: str,
    expect: str = LINUX_ISA_EXPECT_DEFAULT,
    vlenb: int | None = None,
    zvvm_mask: int | None = None,
    zvvm_state: bool | None = None,
) -> tuple[bool, bool, str]:
    """Return ``(terminal_failure, passed, note)`` for ``frost_isa_probe`` output.

    Match only complete anchored lines after login carrying ``run_id``.
    """
    prompt_at = serial_buf.find(LINUX_LOGIN_PROMPT)
    if prompt_at < 0:
        return False, False, f"{LINUX_ISA_PROBE_PROGRAM}: no login prompt"
    region = serial_buf[prompt_at:]

    cases: dict[str, tuple[str, dict[str, str]]] = {}
    duplicates: list[str] = []
    failed_cases: list[str] = []
    for match in LINUX_ISA_CASE_RE.finditer(region):
        rid, case, verdict, raw_fields = match.groups()
        if rid != run_id:
            continue
        fields = dict(field.split("=", 1) for field in raw_fields.split())
        if verdict == "FAIL":
            reason = fields.get("reason", "unknown")
            failed_cases.append(f"{case}: FAIL ({reason})")
            continue
        if case in cases:
            duplicates.append(case)
        cases[case] = (verdict, fields)
    if failed_cases:
        return True, False, f"{LINUX_ISA_PROBE_PROGRAM} " + "; ".join(failed_cases)

    summaries = [
        match.groups()
        for match in LINUX_ISA_SUMMARY_RE.finditer(region)
        if match.group(1) == run_id
    ]
    exits = [
        int(match.group(2))
        for match in LINUX_ISA_EXIT_RE.finditer(region)
        if match.group(1) == run_id
    ]

    if summaries:
        _, obs_mode, passed_s, failed_s, sum_verdict = summaries[-1]
        if sum_verdict != "PASS" or int(failed_s) != 0:
            return (
                True,
                False,
                f"{LINUX_ISA_PROBE_PROGRAM}: summary verdict={sum_verdict} "
                f"mode={obs_mode} passed={passed_s} failed={failed_s}",
            )
        if obs_mode != expect:
            return (
                True,
                False,
                f"{LINUX_ISA_PROBE_PROGRAM}: observed mode {obs_mode!r}, "
                f"expected {expect!r}",
            )

    if exits:
        rc = exits[-1]
        if rc != 0:
            return (
                True,
                False,
                f"{LINUX_ISA_PROBE_PROGRAM}: exited {rc} (id={run_id})",
            )

    if not exits:
        return (
            False,
            False,
            f"{LINUX_ISA_PROBE_PROGRAM}: no {LINUX_ISA_PROBE_EXIT_TOKEN} line",
        )
    if not summaries:
        return (
            True,
            False,
            f"{LINUX_ISA_PROBE_PROGRAM}: exited 0 without {LINUX_ISA_PROBE_SUMMARY_TOKEN}",
        )
    if duplicates:
        return (
            True,
            False,
            f"{LINUX_ISA_PROBE_PROGRAM}: duplicate case record(s): {', '.join(duplicates)}",
        )

    expected_cases = LINUX_ISA_PROBE_CASES[expect]
    _, obs_mode, passed_s, _, _ = summaries[-1]
    if int(passed_s) != len(expected_cases):
        return (
            True,
            False,
            f"{LINUX_ISA_PROBE_PROGRAM}: summary passed={passed_s}, expected {len(expected_cases)}",
        )
    missing = [c for c in expected_cases if c not in cases]
    extra = [c for c in cases if c not in expected_cases]
    if missing or extra:
        parts = []
        if missing:
            parts.append(f"missing {', '.join(missing)}")
        if extra:
            parts.append(f"unexpected {', '.join(extra)}")
        return True, False, f"{LINUX_ISA_PROBE_PROGRAM}: " + "; ".join(parts)

    effective_vlenb = vlenb
    if expect == "present" and effective_vlenb is None:
        raw_vlenb = cases["discover"][1].get("vlenb", "")
        if raw_vlenb.isdigit() and _is_supported_vlenb(int(raw_vlenb)):
            effective_vlenb = int(raw_vlenb)

    bad: list[str] = []
    for case in expected_cases:
        _, fields = cases[case]
        bad.extend(
            _isa_case_problems(
                case, fields, expect, effective_vlenb, zvvm_mask, zvvm_state
            )
        )
    if bad:
        return True, False, f"{LINUX_ISA_PROBE_PROGRAM}: " + "; ".join(bad)

    return (
        False,
        True,
        f"isa probe {obs_mode} ({len(expected_cases)}/{len(expected_cases)} cases)",
    )


LINUX_SUPM_PROBE_PROGRAM = "frost_supm_probe"
LINUX_SUPM_PROBE_TOKEN = "FROST_SUPM_PROBE"
LINUX_SUPM_PROBE_SUMMARY_TOKEN = "FROST_SUPM_PROBE_SUMMARY"
LINUX_SUPM_PROBE_EXIT_TOKEN = "FROST_SUPM_PROBE_EXIT"
LINUX_SUPM_PROBE_TIMEOUT_S = 30
LINUX_SUPM_PROBE_CASES: tuple[str, ...] = (
    "discover",
    "pmlen7",
    "pmlen16",
    "disable-fault",
)
LINUX_SUPM_CASE_RE = re.compile(
    r"^\r*"
    + LINUX_SUPM_PROBE_TOKEN
    + r" id=([0-9a-fA-F]+) case=([a-z0-9-]+) verdict=(PASS|FAIL)((?: [a-z0-9_]+=\S+)*)[ \t\r]*\n",
    re.MULTILINE,
)
LINUX_SUPM_SUMMARY_RE = re.compile(
    r"^\r*"
    + LINUX_SUPM_PROBE_SUMMARY_TOKEN
    + r" id=([0-9a-fA-F]+) passed=(\d+) failed=(\d+) verdict=(PASS|FAIL)[ \t\r]*\n",
    re.MULTILINE,
)
LINUX_SUPM_EXIT_RE = re.compile(
    r"^\r*" + LINUX_SUPM_PROBE_EXIT_TOKEN + r" id=([0-9a-fA-F]+) rc=(\d+)[ \t\r]*\n",
    re.MULTILINE,
)


def supm_probe_command(run_id: str) -> str:
    """Return one shell command that runs frost_supm_probe and prints its exit line."""
    return (
        f"timeout -k 5 {LINUX_SUPM_PROBE_TIMEOUT_S} "
        f"{LINUX_ROOT_BIN}/{LINUX_SUPM_PROBE_PROGRAM} --run-id {run_id}; "
        f"printf '{LINUX_SUPM_PROBE_EXIT_TOKEN} id=%s rc=%s\\n' {run_id} \"$?\""
    )


def _supm_case_problems(case: str, fields: Mapping[str, str]) -> list[str]:
    """Validate required positive coverage fields for one passing Supm case."""

    def want_int(key: str) -> int | None:
        raw = fields.get(key)
        return int(raw) if raw is not None and raw.isdigit() else None

    problems: list[str] = []
    if case == "discover":
        if (
            want_int("hwprobe") != 1
            or want_int("cpuinfo") != 1
            or want_int("init_ctrl") != 0
        ):
            problems.append(
                f"discover hwprobe={fields.get('hwprobe')} "
                f"cpuinfo={fields.get('cpuinfo')} init_ctrl={fields.get('init_ctrl')}"
            )
    elif case == "pmlen7":
        if (
            (want_int("pmlen") or 0) < 7
            or (want_int("loads") or 0) < 1
            or (want_int("stores") or 0) < 1
        ):
            problems.append(
                f"pmlen7 pmlen={fields.get('pmlen')} "
                f"loads={fields.get('loads')} stores={fields.get('stores')}"
            )
    elif case == "pmlen16":
        if (
            want_int("pmlen") != 16
            or want_int("req8_pmlen") != 16
            or (want_int("loads") or 0) < 1
            or (want_int("stores") or 0) < 1
            or want_int("syscall") != 1
            or want_int("reject_pmlen32") != 1
        ):
            problems.append(
                f"pmlen16 pmlen={fields.get('pmlen')} "
                f"req8_pmlen={fields.get('req8_pmlen')} "
                f"loads={fields.get('loads')} stores={fields.get('stores')} "
                f"syscall={fields.get('syscall')} "
                f"reject_pmlen32={fields.get('reject_pmlen32')}"
            )
    elif case == "disable-fault":
        for key in (
            "ctrl_off",
            "untagged_ok",
            "load_sigsegv",
            "store_sigsegv",
            "store_unmodified",
        ):
            if want_int(key) != 1:
                problems.append(f"disable-fault {key}={fields.get(key)!r}")
    return problems


def supm_probe_verdict(serial_buf: str, run_id: str) -> tuple[bool, bool, str]:
    """Return ``(terminal_failure, passed, note)`` for ``frost_supm_probe`` output.

    Match only complete anchored lines after login carrying ``run_id``.
    """
    prompt_at = serial_buf.find(LINUX_LOGIN_PROMPT)
    if prompt_at < 0:
        return False, False, f"{LINUX_SUPM_PROBE_PROGRAM}: no login prompt"
    region = serial_buf[prompt_at:]

    cases: dict[str, tuple[str, dict[str, str]]] = {}
    duplicates: list[str] = []
    failed_cases: list[str] = []
    for match in LINUX_SUPM_CASE_RE.finditer(region):
        rid, case, verdict, raw_fields = match.groups()
        if rid != run_id:
            continue
        fields = dict(field.split("=", 1) for field in raw_fields.split())
        if verdict == "FAIL":
            reason = fields.get("reason", "unknown")
            failed_cases.append(f"{case}: FAIL ({reason})")
            continue
        if case in cases:
            duplicates.append(case)
        cases[case] = (verdict, fields)
    if failed_cases:
        return True, False, f"{LINUX_SUPM_PROBE_PROGRAM} " + "; ".join(failed_cases)

    summaries = [
        match.groups()
        for match in LINUX_SUPM_SUMMARY_RE.finditer(region)
        if match.group(1) == run_id
    ]
    exits = [
        int(match.group(2))
        for match in LINUX_SUPM_EXIT_RE.finditer(region)
        if match.group(1) == run_id
    ]

    if summaries:
        _, passed_s, failed_s, sum_verdict = summaries[-1]
        if sum_verdict != "PASS" or int(failed_s) != 0:
            return (
                True,
                False,
                f"{LINUX_SUPM_PROBE_PROGRAM}: summary verdict={sum_verdict} "
                f"passed={passed_s} failed={failed_s}",
            )

    if exits:
        rc = exits[-1]
        if rc != 0:
            return (
                True,
                False,
                f"{LINUX_SUPM_PROBE_PROGRAM}: exited {rc} (id={run_id})",
            )

    if not exits:
        return (
            False,
            False,
            f"{LINUX_SUPM_PROBE_PROGRAM}: no {LINUX_SUPM_PROBE_EXIT_TOKEN} line",
        )
    if not summaries:
        return (
            True,
            False,
            f"{LINUX_SUPM_PROBE_PROGRAM}: exited 0 without {LINUX_SUPM_PROBE_SUMMARY_TOKEN}",
        )
    if duplicates:
        return (
            True,
            False,
            f"{LINUX_SUPM_PROBE_PROGRAM}: duplicate case record(s): {', '.join(duplicates)}",
        )

    _, passed_s, _, _ = summaries[-1]
    if int(passed_s) != len(LINUX_SUPM_PROBE_CASES):
        return (
            True,
            False,
            f"{LINUX_SUPM_PROBE_PROGRAM}: summary passed={passed_s}, "
            f"expected {len(LINUX_SUPM_PROBE_CASES)}",
        )
    missing = [c for c in LINUX_SUPM_PROBE_CASES if c not in cases]
    extra = [c for c in cases if c not in LINUX_SUPM_PROBE_CASES]
    if missing or extra:
        parts = []
        if missing:
            parts.append(f"missing {', '.join(missing)}")
        if extra:
            parts.append(f"unexpected {', '.join(extra)}")
        return True, False, f"{LINUX_SUPM_PROBE_PROGRAM}: " + "; ".join(parts)

    bad: list[str] = []
    for case in LINUX_SUPM_PROBE_CASES:
        _, fields = cases[case]
        bad.extend(_supm_case_problems(case, fields))
    if bad:
        return True, False, f"{LINUX_SUPM_PROBE_PROGRAM}: " + "; ".join(bad)

    count = len(LINUX_SUPM_PROBE_CASES)
    return False, True, f"supm probe ({count}/{count} cases)"


def dkms_memerr_command() -> str:
    """Run the patrol with DKMS and print both loaded module versions."""
    load = f"modprobe --first-time {MEMERR.name}"
    command = LINUX_MEMERR_COMMAND.replace(f"insmod {LINUX_MEMERR_MODULE}", load)
    accelerated = f"{load} patrol_seconds=10; then "
    read_version = f"mv=$(cat /sys/module/{MEMERR.name}/version 2>/dev/null); "
    return (
        command.replace(
            accelerated,
            accelerated
            + read_version
            + 'printf "FROST_MEMERR_PATROL_VERSION=%s\\n" "$mv"; ',
            1,
        )
        + "; "
        + read_version
        + 'printf "FROST_MEMERR_VERSION=%s\\n" "$mv"'
    )


def linux_stage(
    root: LinuxRoot,
    net_repeat: int = 1,
    net_poke_s: int = 0,
    driver_version: str | None = None,
    *,
    memerr_version: str | None = None,
    board: str = "x3",
    isa_expect: str = LINUX_ISA_EXPECT_DEFAULT,
    isa_run_id: str | None = None,
    isa_vlenb: int | None = None,
    isa_zvvm_mask: int | None = None,
    isa_zvvm_state: bool | None = None,
) -> UartStage:
    """Build UART checks for a distribution booting from its NFS root.

    Require the pinned kernel and driver before login. After login, check the
    NFSv3 mount, the loaded ``frost_net10g`` module version from
    ``/sys/module/frost_net10g/version``, systemd startup (allowing only
    session scope resource failures), stress result, nonzero counters, the
    selected board's memory error readback, scrub self-test, RAM patrol,
    ISA probe verdicts, and loopback with root access restored. Explicit
    failures end capture immediately.

    ``net_repeat`` above 1 runs the network test that many times (see
    ``nettest_command``); a failed earlier repetition fails the stage too.
    ``net_poke_s`` above 0 schedules an NFS request inside each run's link
    hold-down (see ``nettest_poke_command``).
    """
    expected_driver = (
        source_driver_version(REPO_DEFAULT)
        if driver_version is None
        else driver_version
    )
    release = root.release or KERNEL_RELEASE
    success_markers = (
        (
            f"Linux version {release} ",
            LINUX_DISTRIBUTIONS[root.system],
            LINUX_LOGIN_PROMPT,
        )
        if root.release
        else LINUX_SUCCESS_MARKERS
    )
    if isa_expect not in LINUX_ISA_EXPECT_CHOICES:
        raise ValueError(
            f"isa_expect must be one of {LINUX_ISA_EXPECT_CHOICES}, got {isa_expect!r}"
        )
    run_id = secrets.token_hex(4) if isa_run_id is None else isa_run_id
    # Distribution initramfs images use their own scripts. Require the
    # driver's own probe message before login.
    boot_lines = ((LINUX_DRIVER_LINE, re.compile(re.escape(LINUX_DRIVER_LINE))),)
    has_ecc_reader = board in CPU_ECC_READER_BOARDS

    def lx_login(serial_buf: str) -> bool:
        """Return True once the kernel and login markers have been captured."""
        return all(marker in serial_buf for marker in success_markers)

    def lx_reasons(serial_buf: str) -> list[str]:
        """Return every terminal failure the output shows, most specific first."""
        hit = linux_failure_markers(serial_buf) + [
            token
            for token in (LINUX_TOKEN_FAIL, LINUX_NET_TOKEN_FAIL)
            if token in serial_buf
        ]
        counter_fail = LINUX_COUNTER_FAIL_RE.search(serial_buf)
        if counter_fail:
            hit.append(counter_fail.group(0).strip())
        # Anchor these too: the load-failure token is in the typed command.
        for token in ("FROST_MEMERR_SELFTEST_FAIL", "FROST_MEMERR_LOAD_FAIL"):
            if re.search(r"^\r*" + token + r"[ \t\r]*\n", serial_buf, re.MULTILINE):
                hit.append(token)
        prompt_at = serial_buf.find(LINUX_LOGIN_PROMPT)
        if prompt_at >= 0 and LINUX_DRIVER_VERSION_RE.search(serial_buf[prompt_at:]):
            driver_ok, driver_note = driver_version_verdict(serial_buf, expected_driver)
            if not driver_ok:
                hit.append(driver_note)
        state = systemd_state(serial_buf)
        if state is not None and state != LINUX_SYSTEMD_RUNNING:
            hit.append(f"systemd is {state}, not {LINUX_SYSTEMD_RUNNING}")
        alive = root_alive_status(serial_buf)
        if alive is not None and alive != 0:
            hit.append(
                f"the root did not come back after {LINUX_NET_COMMAND}: "
                f"sync exited {alive}"
            )
        isa_fail, _, isa_note = isa_probe_verdict(
            serial_buf, run_id, isa_expect, isa_vlenb, isa_zvvm_mask, isa_zvvm_state
        )
        if isa_fail:
            hit.append(isa_note)
        supm_fail, _, supm_note = supm_probe_verdict(serial_buf, run_id)
        if supm_fail:
            hit.append(supm_note)
        return hit

    def lx_success(raw_buf: str) -> bool:
        """Login, driver version, systemd, counters, ISA and Supm probes, loopback, and root access."""
        serial_buf = console_text(raw_buf)
        if not lx_login(serial_buf):
            return False
        if not driver_version_verdict(serial_buf, expected_driver)[0]:
            return False
        if systemd_state(serial_buf) != LINUX_SYSTEMD_RUNNING:
            return False
        if not set(counter_values(serial_buf)) >= set(LINUX_COUNTER_EVENTS):
            return False
        if not isa_probe_verdict(
            serial_buf, run_id, isa_expect, isa_vlenb, isa_zvvm_mask, isa_zvvm_state
        )[1]:
            return False
        if not supm_probe_verdict(serial_buf, run_id)[1]:
            return False
        if LINUX_NET_TOKEN not in serial_buf:
            return False
        # The capture ends after the link is back, not at the pass token: the
        # test leaves the root's interface down, and the line that follows it
        # brings the link back and flushes. Only a status after the token
        # counts: an earlier repetition's does not cover the last one.
        after = serial_buf[serial_buf.rindex(LINUX_NET_TOKEN) :]
        return root_alive_status(after) == 0

    def lx_failure(raw_buf: str) -> bool:
        """Return True once ``lx_reasons`` finds any terminal failure."""
        return bool(lx_reasons(console_text(raw_buf)))

    def lx_failure_post_wait(raw_buf: str) -> float:
        """Keep reading after an ISA probe case FAIL line before ending the stage."""
        serial_buf = console_text(raw_buf)
        prompt_at = serial_buf.find(LINUX_LOGIN_PROMPT)
        if prompt_at < 0:
            return 0.0
        region = serial_buf[prompt_at:]
        for match in LINUX_ISA_CASE_RE.finditer(region):
            rid, _, verdict, _ = match.groups()
            if rid == run_id and verdict == "FAIL":
                return LINUX_ISA_FAILURE_WAIT_S
        return 0.0

    def lx_judge(raw_buf: str) -> tuple[bool, str]:
        """Fail on a failure marker, else require every marker, line and count."""
        serial_buf = console_text(raw_buf)
        hit = lx_reasons(serial_buf)
        if hit:
            note = f"failure marker: {', '.join(hit)}"
            if net_repeat > 1:
                verdicts = nettest_diag_verdicts(serial_buf)
                done = ", ".join(
                    f"{rep} {verdicts[rep][0]}" for rep in sorted(verdicts)
                )
                note += f"; {LINUX_NET_COMMAND} repetitions before the last: "
                note += done or "none finished"
            return False, note
        missing = [m for m in success_markers if m not in serial_buf]
        if missing:
            return False, f"missing: {', '.join(repr(m) for m in missing)}"
        prompt_at = serial_buf.find(LINUX_LOGIN_PROMPT)
        for line, pattern in boot_lines:
            if not pattern.search(serial_buf[:prompt_at]):
                return False, f"{line!r} not printed before the login prompt"
        mounted, mount_note = root_mount_verdict(
            serial_buf, root.nfsroot, tcp=bool(root.release)
        )
        if not mounted:
            return False, mount_note
        driver_ok, driver_note = driver_version_verdict(serial_buf, expected_driver)
        if not driver_ok:
            return False, driver_note
        if systemd_state(serial_buf) != LINUX_SYSTEMD_RUNNING:
            return False, (
                f"systemctl is-system-running: no {LINUX_SYSTEMD_RUNNING!r} line"
            )
        # After the prompt: the initramfs cannot have printed it, so the token
        # is evidence of the payload the stage typed on the real root.
        if LINUX_TOKEN not in serial_buf[prompt_at:]:
            return False, f"{LINUX_STRESS_COMMAND}: no {LINUX_TOKEN!r} after the login"
        counts = counter_values(serial_buf)
        bad = []
        for event in LINUX_COUNTER_EVENTS:
            count = counts.get(event)
            if count is None:
                bad.append(f"{event}: no {LINUX_COUNTER_LINE} count")
            elif not count.isdigit() or int(count) == 0:
                bad.append(f"{event}: {count}")
        if bad:
            return False, f"{LINUX_COUNTER_COMMAND}: " + "; ".join(bad)
        memerr = memerr_values(serial_buf)
        if memerr is None:
            return False, (
                f"no {LINUX_MEMERR_TOKEN} line with counts: {MEMERR.name} did not "
                "load or bind"
            )
        memerr_bad = memerr_problems(memerr, has_ecc_reader=has_ecc_reader)
        if memerr_bad:
            return False, f"{LINUX_MEMERR_TOKEN}: " + "; ".join(memerr_bad)
        if memerr_version:
            for token in ("FROST_MEMERR_PATROL_VERSION", "FROST_MEMERR_VERSION"):
                versions = re.findall(
                    rf"^\r*{token}=([^\r\n]*)\r*\n", serial_buf[prompt_at:], re.M
                )
                if versions != [memerr_version]:
                    return False, f"expected {token}={memerr_version}"
        _, isa_ok, isa_note = isa_probe_verdict(
            serial_buf, run_id, isa_expect, isa_vlenb, isa_zvvm_mask, isa_zvvm_state
        )
        if not isa_ok:
            return False, isa_note
        _, supm_ok, supm_note = supm_probe_verdict(serial_buf, run_id)
        if not supm_ok:
            return False, supm_note
        if LINUX_NET_TOKEN not in serial_buf:
            return False, f"{LINUX_NET_COMMAND}: no {LINUX_NET_TOKEN!r}"
        if root_alive_status(serial_buf) is None:
            return False, (
                f"{LINUX_NET_COMMAND}: no {LINUX_ROOT_ALIVE_TOKEN}= status, so "
                "nothing says the root came back with its link"
            )
        net_note = LINUX_NET_COMMAND
        if net_repeat > 1:
            problems = nettest_diag_problems(serial_buf, net_repeat)
            if problems:
                return False, (
                    f"{LINUX_NET_COMMAND} passed its last repetition of "
                    f"{net_repeat}, but " + "; ".join(problems)
                )
            net_note = f"{LINUX_NET_COMMAND} {net_repeat} times"
        net_end = serial_buf.rindex(LINUX_NET_TOKEN)
        interfaces = LINUX_NET_INTERFACE_RE.findall(serial_buf, prompt_at, net_end)
        if interfaces != [root.interface] * net_repeat:
            reported = ", ".join(interfaces) or "none"
            return False, (
                f"{LINUX_NET_COMMAND}: expected {net_repeat} run(s) on "
                f"{root.interface}, found {reported}"
            )
        summary = " ".join(f"{event}={counts[event]}" for event in LINUX_COUNTER_EVENTS)
        memory_note = "no DDR AXI error responses"
        if has_ecc_reader:
            polls = memerr["polls_after"] - memerr["polls_before"]
            memory_note = f"no memory errors ({polls} ECC polls)"
        if memerr_version:
            memory_note += f", {MEMERR.name} {memerr_version}"
        patrol = memerr["patrol_after"] - memerr["patrol_before"]
        tolerated = tolerated_systemd_units(serial_buf)
        systemd_note = LINUX_SYSTEMD_RUNNING
        if tolerated:
            systemd_note += f" (tolerated {', '.join(tolerated)}: resources)"
        return True, (
            f"{release}, {driver_note}, {mount_note}, systemd "
            f"{systemd_note}, login, stress token, counters "
            f"{summary}, {memory_note}, scrub self-test, "
            f"RAM patrol ({patrol} lines, a full pass), {isa_note}, "
            f"{supm_note}, {net_note}, root alive"
        )

    return UartStage(
        LINUX_STAGE,
        success_done=lx_success,
        failure_done=lx_failure,
        judge=lx_judge,
        stimuli=(
            (LINUX_LOGIN_PROMPT, "root\r"),
            (LINUX_SHELL_PROMPT, LINUX_ROOT_MOUNT_COMMAND + "\r"),
            (LINUX_SHELL_PROMPT, LINUX_DRIVER_VERSION_COMMAND + "\r"),
            (LINUX_SHELL_PROMPT, LINUX_SYSTEMD_COMMAND + "\r"),
            (LINUX_SHELL_PROMPT, LINUX_STRESS_COMMAND + "\r"),
            (LINUX_SHELL_PROMPT, LINUX_COUNTER_COMMAND + "\r"),
            (
                LINUX_SHELL_PROMPT,
                (dkms_memerr_command() if memerr_version else LINUX_MEMERR_COMMAND)
                + "\r",
            ),
            (
                LINUX_SHELL_PROMPT,
                isa_probe_command(run_id, isa_expect, isa_vlenb, isa_zvvm_mask) + "\r",
            ),
            (
                LINUX_SHELL_PROMPT,
                supm_probe_command(run_id) + "\r",
            ),
            (
                LINUX_SHELL_PROMPT,
                nettest_command(root.interface, net_repeat, net_poke_s) + "\r",
            ),
        ),
        failure_line_grace_s=LINUX_FAILURE_LINE_GRACE_S,
        failure_post_wait_s=lx_failure_post_wait,
    )


def send_uart_probe(serial_fd: int, text: str) -> None:
    """Pace bytes so ``uart_echo`` never overfills its RX FIFO."""
    for byte in text.encode():
        os.write(serial_fd, bytes([byte]))
        time.sleep(0.002)


def run_ecc_stage(
    repo: Path, board: str, target: str, timeout_s: float, *, check_walk: bool = False
) -> dict[str, Any]:
    """Read DDR ECC state over JTAG after application traffic.

    Use ddr_ecc_status.py's exit code to decide whether the report is clean.
    """
    started = time.monotonic()
    # ``target`` is a pattern here, the same one the loader stages take, so it
    # is passed as one: an index or a serial substring has to keep working.
    command = [ECC_STAGE_SCRIPT, board, "--target", target, "--non-interactive"]
    if check_walk:
        command.append("--check-walk")
    try:
        proc = subprocess.run(
            command,
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "stage": ECC_STAGE,
            "status": "TIMEOUT",
            "elapsed": time.monotonic() - started,
            "note": f"{ECC_STAGE_SCRIPT} did not finish in {timeout_s:.0f}s",
        }
    output = (proc.stdout or "") + (proc.stderr or "")
    print(output, end="", flush=True)
    if proc.returncode == 0:
        note = ""
    else:
        prefix = (
            "Not clean:" if proc.returncode == ECC_DIRTY_EXIT else "ECC read failed:"
        )
        note = (
            "; ".join(
                line.strip()
                for line in output.splitlines()
                if line.strip().startswith(prefix)
            )
            or f"{ECC_STAGE_SCRIPT} exited {proc.returncode}"
        )
    return {
        "stage": ECC_STAGE,
        "status": "PASS" if proc.returncode == 0 else "FAIL",
        "elapsed": time.monotonic() - started,
        "note": note,
    }


DEBUG_PREFIX = "FROST_DEBUG"
DEBUG_END = "FROST_DEBUG_DONE"
_HEX8 = r"0x[0-9a-f]{8}"
# The transcript of hw_debug_check.tcl's frost_debug_check, line by line: the
# key and the exact form of its value. Nothing else is accepted.
DEBUG_SEQUENCE: tuple[tuple[str, str], ...] = (
    ("dtmcs", _HEX8),
    ("dmstatus", _HEX8),
    ("hartinfo", _HEX8),
    ("state_before", r"[a-z]+"),
    ("state_halted", r"[a-z]+"),
    ("dmstatus_halted", _HEX8),
    ("dpc", r"0x[0-9a-f]{1,16}"),
    ("state_after_resume", r"[a-z]+"),
    ("dmstatus_running", _HEX8),
    ("dtmcs_after", _HEX8),
    ("hartinfo_after", _HEX8),
    ("state_left", r"[a-z]+"),
)
# The confirmation procedure's transcript: only running is accepted.
RECOVERY_SEQUENCE = (("state_left", "running"),)
RECOVERY_COMMAND = "./fpga/debug/cache_counters.py resume"


def _find_error_marker(text: str) -> str | None:
    """Return the last OpenOCD or script error marker in text, or None."""
    found: str | None = None
    for line in text.split("\n"):
        stripped = line.rstrip("\r")
        if stripped.startswith("Error:"):
            detail = stripped[len("Error:") :].strip()
            found = detail or "Error:"
        elif stripped.startswith("FROST_DEBUG_ERR:"):
            detail = stripped[len("FROST_DEBUG_ERR:") :].strip()
            found = detail or "FROST_DEBUG_ERR:"
    return found


def _quote(line: str) -> str:
    """Return a line shortened and quoted for a message (masked by the caller)."""
    return repr(line[:80])


def parse_transcript(
    output: str, sequence: Sequence[tuple[str, str]] = DEBUG_SEQUENCE
) -> tuple[dict[str, str] | None, str]:
    """Match output against a transcript sequence exactly.

    Return the values by key and an empty string when the whole output is that
    sequence followed by the end marker, each line ending in a newline and
    nothing before, between or after. Otherwise return None and a message
    quoting the first offending line.
    """
    lines = output.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    elif lines:
        return None, f"the output does not end with a newline after {_quote(lines[-1])}"
    patterns = [
        re.compile(rf"{DEBUG_PREFIX} {key}=({pattern})") for key, pattern in sequence
    ]
    values: dict[str, str] = {}
    for index, pattern in enumerate(patterns):
        if index >= len(lines):
            return None, f"the output ends before the {sequence[index][0]} line"
        match = pattern.fullmatch(lines[index])
        if match is None:
            return None, f"unexpected line {_quote(lines[index])}"
        values[sequence[index][0]] = match.group(1)
    if len(lines) == len(patterns):
        return None, f"the output ends before {DEBUG_END}"
    if lines[len(patterns)] != DEBUG_END:
        return None, f"unexpected line {_quote(lines[len(patterns)])}"
    if len(lines) > len(patterns) + 1:
        return None, f"text after {DEBUG_END}: {_quote(lines[len(patterns) + 1])}"
    return values, ""


def debug_values(output: str) -> dict[str, str]:
    """Return the key/value pairs of every well-formed ``FROST_DEBUG`` line."""
    found = {}
    for line in output.split("\n"):
        match = re.fullmatch(rf"{DEBUG_PREFIX} (\w+)=([0-9a-z]+)", line)
        if match:
            found[match.group(1)] = match.group(2)
    return found


def _is_state(dmstatus: int, halted: bool) -> bool:
    """Return whether dmstatus says halted (or running) and nothing else odd.

    This target has one hart, so anyhalted/allhalted (bits 8, 9) and
    anyrunning/allrunning (bits 10, 11) must agree and exclude each other, no
    hart is unavailable or nonexistent (bits 12 to 15), the version is 2, the
    debugger is authenticated, and the reserved bits are zero.
    """
    halted_bits, running_bits = (dmstatus >> 8) & 0x3, (dmstatus >> 10) & 0x3
    if (halted_bits, running_bits) != ((3, 0) if halted else (0, 3)):
        return False
    if (dmstatus >> 12) & 0xF:
        return False
    if dmstatus & 0xF != 2 or not (dmstatus >> 7) & 1:
        return False
    return not (dmstatus & DMSTATUS_RESERVED)


# dmstatus bits 21:20 and 31:25 are reserved (debug spec 1.0, section 3.12.2).
DMSTATUS_RESERVED = 0x00300000 | 0xFE000000
# dmstatus bits that describe the debug module, not the hart's moment: impebreak
# and the low byte.
DMSTATUS_STATIC = 0x004000FF
# dtmcs bits 31:15 read as zero here (dmireset and dmihardreset are write-only).
DTMCS_RESERVED = 0xFFFF8000


def judge_debug_output(output: str) -> tuple[bool, str]:
    """Judge the output of ``frost_debug_check``.

    Return whether the debug transport passed and a one-line note. The first
    transcript never decides whether the hart was left running; a separate
    confirmation process always checks that.
    """
    ok, note = _judge(output)
    return ok, mask_serial(note)


def _judge(output: str) -> tuple[bool, str]:
    values, problem = parse_transcript(output)
    if values is None:
        errors = [
            line[len("FROST_DEBUG_ERR: ") :]
            for line in output.split("\n")
            if line.startswith("FROST_DEBUG_ERR: ")
        ]
        detail = f"; the script reported: {_quote(errors[-1])}" if errors else ""
        if not output.strip():
            return False, "no output from OpenOCD"
        return False, f"{problem}{detail}"

    def number(key: str) -> int:
        return int(values[key], 16)

    dtmcs = number("dtmcs")
    got = (dtmcs & 0xF, (dtmcs >> 4) & 0x3F, (dtmcs >> 10) & 0x3)
    if got != DTMCS_EXPECTED or dtmcs & DTMCS_RESERVED:
        return (
            False,
            f"unexpected dtmcs=0x{dtmcs:08x} (version {got[0]}, abits {got[1]}, "
            f"status {got[2]}; expected {DTMCS_EXPECTED}, reserved bits zero)",
        )
    if number("dtmcs_after") != dtmcs:
        return (
            False,
            f"dtmcs changed from 0x{dtmcs:08x} to 0x{number('dtmcs_after'):08x}",
        )
    hartinfo = number("hartinfo")
    if hartinfo != HARTINFO_EXPECTED:
        return (
            False,
            f"unexpected hartinfo=0x{hartinfo:08x}, expected 0x{HARTINFO_EXPECTED:08x}",
        )
    if number("hartinfo_after") != hartinfo:
        return False, "hartinfo changed during the run"
    before = values["state_before"]
    if before not in ("running", "halted"):
        return False, f"the hart was {before} before the check"
    dmstatus = number("dmstatus")
    if not _is_state(dmstatus, halted=before == "halted"):
        return False, f"dmstatus=0x{dmstatus:08x} does not report the hart {before}"
    if values["state_halted"] != "halted":
        return False, f"halt was refused or timed out (state {values['state_halted']})"
    halted_status = number("dmstatus_halted")
    if not _is_state(halted_status, halted=True):
        return (
            False,
            f"dmstatus=0x{halted_status:08x} does not report the hart halted",
        )
    if values["state_after_resume"] != "running":
        return False, "the hart did not resume"
    running_status = number("dmstatus_running")
    if not _is_state(running_status, halted=False):
        return (
            False,
            f"dmstatus=0x{running_status:08x} does not report the hart running",
        )
    if (
        len({d & DMSTATUS_STATIC for d in (dmstatus, halted_status, running_status)})
        != 1
    ):
        return False, "dmstatus changed in its static bits during the run"
    left = values["state_left"]
    if left != "running":
        return False, f"the hart was left {left}"
    dpc = number("dpc")
    return (
        True,
        f"dtmcs 0x{dtmcs:08x}, dpc 0x{dpc:x}, hart {before} then halted, "
        "resumed and running",
    )


def judge_debug_recovery(
    stdout: str, stderr: str, timed_out: bool, exit_code: int | None
) -> tuple[bool, str]:
    """Judge the separate confirmation run (``frost_debug_recover``).

    Confirmation counts only when the process finished within its time limit,
    exited 0, printed no error marker on stdout or stderr, and printed exactly
    the single running line followed by ``DEBUG_END``.
    """
    if timed_out:
        return (
            False,
            f"confirmation timed out after {DEBUG_RECOVERY_TIMEOUT_S:.0f}s",
        )
    if exit_code != 0:
        err = _find_error_marker(stderr) or _find_error_marker(stdout)
        detail = f": {mask_serial(err)}" if err is not None else ""
        return False, f"confirmation exited {exit_code}{detail}"
    err = _find_error_marker(stderr) or _find_error_marker(stdout)
    if err is not None:
        return False, f"confirmation reported an error: {mask_serial(err)}"
    values, problem = parse_transcript(stdout, RECOVERY_SEQUENCE)
    if values is None:
        return False, f"confirmation output invalid: {mask_serial(problem)}"
    return True, "hart confirmed running"


def hw_server_running() -> bool:
    """Return whether Vivado's hw_server (which owns the JTAG cable) is running."""
    try:
        done = subprocess.run(
            ["pgrep", "-x", "hw_server"], capture_output=True, check=False
        )
    except OSError:
        return False
    return done.returncode == 0


def wait_for_cable(
    timeout_s: float,
    running: Callable[[], bool] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    poll_s: float = 3.0,
) -> bool:
    """Wait for hw_server to exit; it never is stopped here. Return whether it did."""
    running = running or hw_server_running
    waited = 0.0
    while running():
        if waited >= timeout_s:
            return False
        sleep(poll_s)
        waited += poll_s
    return True


def debug_openocd_command(
    openocd: str,
    repo: Path,
    config: Path,
    procedure: str,
    setup: Sequence[str] = (),
) -> list[str]:
    """Return the OpenOCD command line that runs one hw_debug_check.tcl procedure.

    ``setup`` commands run before the configuration (the simulation bench's
    server port, for one).
    """
    command = [openocd, "-s", str(repo)]
    for text in ("gdb_port disabled", "telnet_port disabled", "tcl_port disabled"):
        command += ["-c", text]
    for text in setup:
        command += ["-c", text]
    command += ["-f", str(repo / config), "-f", str(repo / DEBUG_SCRIPT)]
    command += ["-c", "init", "-c", procedure, "-c", "shutdown"]
    return command


def run_openocd_procedure(
    command: list[str], timeout_s: float, environment: Mapping[str, str]
) -> tuple[str, str, bool, int | None]:
    """Run OpenOCD and return its stdout, stderr, timeout flag and exit status.

    The flag says whether the timeout stopped it. The script's transcript is on
    stdout and OpenOCD's own log is on stderr; both are decoded with
    replacement, so no byte can raise. ``OSError`` from starting the program is
    the caller's to report.
    """
    try:
        done = subprocess.run(
            command,
            capture_output=True,
            timeout=timeout_s,
            check=False,
            env=dict(environment),
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as expired:
        return (
            (expired.stdout or b"").decode("utf-8", errors="replace"),
            (expired.stderr or b"").decode("utf-8", errors="replace"),
            True,
            None,
        )
    return (
        (done.stdout or b"").decode("utf-8", errors="replace"),
        (done.stderr or b"").decode("utf-8", errors="replace"),
        False,
        done.returncode,
    )


class _StageTerminated(BaseException):
    """Raised inside ``run_debug_stage`` when SIGTERM arrives."""


def _install_sigterm_handler() -> tuple[bool, Any]:
    """Turn SIGTERM into ``_StageTerminated`` on the main thread."""

    def _handle(signum: int, frame: Any) -> None:
        raise _StageTerminated("terminated by SIGTERM")

    try:
        previous = signal.signal(signal.SIGTERM, _handle)
    except ValueError:
        return False, None
    return True, previous


def run_debug_stage(
    repo: Path,
    board: str,
    environment: Mapping[str, str] = os.environ,
    cable_wait_s: float = DEBUG_CABLE_WAIT_S,
) -> dict[str, Any]:
    """Check the debug transport through OpenOCD and confirm the core runs.

    Read dtmcs and DMI registers, halt, read dpc and resume. Skipped unless
    ``FROST_JTAG_SERIAL`` names the cable.

    Whenever OpenOCD was started, the stage always ends by running a separate
    ``frost_debug_recover`` process under the board lock to resume the hart if
    needed and confirm it is running. The first transcript never decides the
    hart's state. Anything short of a clean confirmation reports ``FAIL`` with
    the hart's state ``UNKNOWN`` and the manual recovery command. Interrupts
    (``SIGINT``/``KeyboardInterrupt``) and ``SIGTERM`` still run the
    confirmation under the lock and re-raise afterwards; if confirmation itself
    is interrupted, a single masked line reports the hart state as ``UNKNOWN``
    with the manual recovery command. Non-signal exceptions become ``FAIL``
    with a masked message.
    """
    started = time.monotonic()
    run_env = {
        **environment,
        JTAG_SERIAL_ENV: environment.get(JTAG_SERIAL_ENV, "").strip(),
    }

    def result(status: str, note: str) -> dict[str, Any]:
        return {
            "stage": DEBUG_STAGE,
            "status": status,
            "elapsed": time.monotonic() - started,
            "note": mask_serial(note, environment),
        }

    def show(text: str) -> None:
        print(mask_serial(text, run_env), end="", flush=True)

    installed_sigterm, previous_sigterm = _install_sigterm_handler()
    try:
        remember_serial(environment)
        return _debug_stage(
            repo, board, environment, run_env, cable_wait_s, result, show
        )
    except Exception as error:  # noqa: BLE001 - the stage's one boundary
        return result("FAIL", f"unexpected {type(error).__name__}: {error}")
    finally:
        if installed_sigterm:
            signal.signal(signal.SIGTERM, previous_sigterm)


def _debug_stage(
    repo: Path,
    board: str,
    environment: Mapping[str, str],
    run_env: Mapping[str, str],
    cable_wait_s: float,
    result: Callable[[str, str], dict[str, Any]],
    show: Callable[[str], None],
) -> dict[str, Any]:
    """Run the stage body that ``run_debug_stage`` guards."""
    if not run_env[JTAG_SERIAL_ENV]:
        return result(
            SKIP_STATUS,
            f"{JTAG_SERIAL_ENV} is not set; it selects the JTAG cable for OpenOCD",
        )
    config = DEBUG_CONFIGS.get(board)
    if config is None:
        return result(SKIP_STATUS, f"no OpenOCD configuration for {board}")
    openocd = environment.get(OPENOCD_ENV, "").strip() or "openocd"
    if shutil.which(openocd) is None:
        return result(
            ENV_FAIL_STATUS,
            f"{ENV_NOT_READY}: {openocd} is not installed ({OPENOCD_ENV} names it)",
        )
    if not wait_for_cable(cable_wait_s):
        return result(
            "FAIL",
            f"hw_server still owns the JTAG cable after {cable_wait_s:.0f}s; "
            "OpenOCD needs the cable to itself",
        )

    def command(procedure: str) -> list[str]:
        return debug_openocd_command(openocd, repo, config, procedure)

    def report_unknown(reason: str) -> None:
        """Print one masked line saying the hart state is UNKNOWN and how to recover."""
        line = (
            f"{DEBUG_STAGE}: hart state UNKNOWN ({reason}); "
            f"recover by hand with: {RECOVERY_COMMAND}"
        )
        print(mask_serial(line, run_env), file=sys.stderr, flush=True)

    def confirm() -> tuple[bool, str]:
        """Run the separate confirmation process and judge its result."""
        try:
            rec_out, rec_err, rec_timed_out, rec_exit = run_openocd_procedure(
                command("frost_debug_recover"), DEBUG_RECOVERY_TIMEOUT_S, run_env
            )
        except Exception as error:  # noqa: BLE001
            return (
                False,
                f"confirmation could not run ({type(error).__name__}: {error})",
            )
        try:
            show(rec_out + rec_err)
        except Exception as error:  # noqa: BLE001
            return (
                False,
                f"confirmation output failed ({type(error).__name__}: {error})",
            )
        try:
            return judge_debug_recovery(rec_out, rec_err, rec_timed_out, rec_exit)
        except Exception as error:  # noqa: BLE001
            return (
                False,
                f"confirmation judge failed ({type(error).__name__}: {error})",
            )

    try:
        lock = DEBUG_LOCK.open("a")
    except OSError as error:
        return result(
            ENV_FAIL_STATUS,
            f"{ENV_NOT_READY}: cannot open the host lock {DEBUG_LOCK}: {error}",
        )
    with lock:
        # Runs on one host take turns, as cache_counters.py's do.
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError as error:
            return result(
                ENV_FAIL_STATUS,
                f"{ENV_NOT_READY}: cannot lock the host lock {DEBUG_LOCK}: {error}",
            )
        started = False
        interrupted = False
        primary_status = "FAIL"
        note = ""
        confirmed = False
        confirm_note = ""
        try:
            started = True
            try:
                stdout, stderr, timed_out, exit_code = run_openocd_procedure(
                    command("frost_debug_check"), DEBUG_TIMEOUT_S, run_env
                )
            except OSError as error:
                started = False
                return result(
                    ENV_FAIL_STATUS,
                    f"{ENV_NOT_READY}: cannot run {openocd} ({OPENOCD_ENV} names "
                    f"it): {error}",
                )
            except Exception as error:  # noqa: BLE001
                primary_status = "FAIL"
                note = f"unexpected {type(error).__name__}: {error}"
            else:
                try:
                    show(stdout + stderr)
                    ok, note = judge_debug_output(stdout)
                    err_marker = _find_error_marker(stderr)
                    if timed_out:
                        primary_status = "TIMEOUT"
                        note = f"OpenOCD did not finish in {DEBUG_TIMEOUT_S:.0f}s"
                    elif exit_code != 0:
                        primary_status = "FAIL"
                        exited = f"OpenOCD exited {exit_code}"
                        if err_marker is not None:
                            exited += f": {err_marker}"
                        note = exited if ok else f"{exited}; {note}"
                    elif err_marker is not None:
                        primary_status = "FAIL"
                        err_note = f"OpenOCD reported an error: {err_marker}"
                        note = err_note if ok else f"{err_note}; {note}"
                    elif ok:
                        primary_status = "PASS"
                    else:
                        primary_status = "FAIL"
                except Exception as error:  # noqa: BLE001
                    primary_status = "FAIL"
                    note = f"unexpected {type(error).__name__}: {error}"
        except BaseException:
            interrupted = True
            raise
        finally:
            # Whenever OpenOCD was started, a separate process always confirms
            # the hart is running while the board lock is still held, including
            # when interrupted by SIGINT or SIGTERM.
            if started:
                try:
                    confirmed, confirm_note = confirm()
                except BaseException:
                    report_unknown("confirmation interrupted")
                    raise
                if interrupted:
                    if confirmed:
                        print(
                            mask_serial(
                                f"{DEBUG_STAGE}: interrupted; {confirm_note}",
                                run_env,
                            ),
                            file=sys.stderr,
                            flush=True,
                        )
                    else:
                        report_unknown(confirm_note)
    if confirmed:
        return result(primary_status, f"{note}; {confirm_note}")
    return result(
        "FAIL",
        f"{note}; hart state UNKNOWN ({confirm_note}); "
        f"recover by hand with: {RECOVERY_COMMAND}",
    )


def linux_failure_markers(text: str) -> list[str]:
    """Return the ``LINUX_FAILURE_MARKERS`` found in ``text``.

    Ignore ``BUG:`` immediately after ``DE`` to filter ``DEBUG:`` output. An
    echoed ``DE`` joined to a kernel ``BUG:`` has the same bytes and is also
    ignored. Other markers can follow an unfinished command echo on its line.
    """
    found = [marker for marker in LINUX_FAILURE_MARKERS if marker in text]
    if "BUG:" in found and not re.search(r"(?<!DE)BUG:", text):
        found.remove("BUG:")
    return found


class LinuxFailureScanner:
    """Track failure markers split across reads of one Linux console."""

    def __init__(self) -> None:
        """Start with no pending line and no detected marker."""
        self._pending = ""
        self.matched = False

    def reset(self) -> None:
        """Clear pending text and match state when a new Linux boot starts."""
        self._pending = ""
        self.matched = False

    def feed(self, chunk: str) -> bool:
        """Search ``chunk`` joined to the unfinished line after escape removal."""
        raw = self._pending + chunk
        cleaned = console_text(raw)
        if linux_failure_markers(cleaned):
            self.matched = True
        self._pending = raw.rpartition("\n")[2]
        return self.matched


_linux_console_scanner = LinuxFailureScanner()


LINUX_FAILURE_NOTE = "Linux failure while running CoreMark"

# Limits of the last read of the console when a Linux time limit has ended.
LINUX_LAST_READ_S = 2.0
LINUX_LAST_READ_QUIET_S = 0.2
LINUX_LAST_READ_BYTES = 1 << 16


def scan_unread_console(serial_fd: int) -> bool:
    """Search the unread console output for a kernel failure.

    Call this only when a time limit has ended. It stops at the first kernel
    failure, after ``LINUX_LAST_READ_QUIET_S`` of silence, or after
    ``LINUX_LAST_READ_S`` or ``LINUX_LAST_READ_BYTES``. Each piece is searched
    before the next read, so a read error loses nothing already read. Return
    True if the console has shown a kernel failure.
    """
    deadline = time.monotonic() + LINUX_LAST_READ_S
    left = LINUX_LAST_READ_BYTES
    while left > 0 and not _linux_console_scanner.matched:
        wait = min(deadline - time.monotonic(), LINUX_LAST_READ_QUIET_S)
        if wait <= 0:
            break
        try:
            if not select.select([serial_fd], [], [], wait)[0]:
                break
            data = os.read(serial_fd, min(left, 4096))
        except BlockingIOError:
            continue
        except OSError as error:
            print(f"\nLinux console read failed: {error}", flush=True)
            break
        if not data:
            break
        left -= len(data)
        chunk = data.decode("utf-8", errors="replace")
        _linux_console_scanner.feed(chunk)
        sys.stdout.write(chunk)
        sys.stdout.flush()
    return _linux_console_scanner.matched


def finish_line(
    serial_fd: int, serial_buf: str, grace_s: float, *, scan: bool = False
) -> str:
    """Read the rest of the buffer's last line, for ``grace_s`` at most.

    Return the text read (echoed like the rest of the capture).
    """
    deadline = time.monotonic() + grace_s
    text = ""
    while not (serial_buf + text).endswith("\n"):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if not select.select([serial_fd], [], [], min(remaining, 0.1))[0]:
            continue
        data = read_available(serial_fd)
        if data:
            chunk = data.decode("utf-8", errors="replace")
            if scan:
                _linux_console_scanner.feed(chunk)
            text += chunk
            sys.stdout.write(chunk)
            sys.stdout.flush()
    return text


def read_for_duration(serial_fd: int, duration_s: float, *, scan: bool = False) -> str:
    """Keep reading and echoing UART output for ``duration_s`` seconds.

    Return every chunk read during the window so callers can record and judge it.
    """
    deadline = time.monotonic() + duration_s
    text = ""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if not select.select([serial_fd], [], [], min(remaining, 0.1))[0]:
            continue
        data = read_available(serial_fd)
        if not data:
            if hasattr(time, "sleep"):
                time.sleep(min(remaining, 0.05))
            continue
        chunk = data.decode("utf-8", errors="replace")
        if scan:
            _linux_console_scanner.feed(chunk)
        text += chunk
        sys.stdout.write(chunk)
        sys.stdout.flush()
    return text


@dataclass
class CoreMarkTimer:
    """Time only the interval between the console banner and the report."""

    banner: str
    started: float | None = None
    elapsed: float | None = None

    def observe(self, output: str) -> None:
        """Use accumulated text so a banner can span multiple reads."""
        _, banner, report = output.partition(self.banner)
        if not banner or self.elapsed is not None:
            return
        if self.started is None:
            self.started = time.monotonic()
        if "Total ticks" in report:
            self.elapsed = time.monotonic() - self.started


def _check_host_time(report: CoreMarkReport, elapsed: float | None) -> None:
    """Catch an incorrect CPU clock even when the UART is still readable."""
    seconds = report.ticks / report.clock_hz
    if elapsed is None:
        raise ValueError("no CoreMark start or end seen, host time unknown")
    if abs(elapsed - seconds) > 0.2 * seconds:
        raise ValueError(
            f"CoreMark reports {seconds:.1f} s, the host measured {elapsed:.1f} s. "
            f"Check {CPU_CLK_ENV} and whether the host stalled"
        )


def run_uart_stage(
    repo: Path,
    serial_fd: int,
    board: str,
    stage: UartStage,
    timeout_s: float,
    loader_extra: list[str],
    target: str,
    loader_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build and load one app, then capture UART to completion or timeout.

    A raw nonblocking loader fd avoids buffering the load sentinel. UART output
    before ``FROST_LOAD_COMPLETE`` belongs to the previous program and is
    discarded. The loader must exit zero before the stage deadline. An exit
    without the sentinel ends the capture immediately.
    ``loader_env`` is added to this process's environment for the
    loader, which is how the Linux stage names the NFS root it packs.
    Before reporting TIMEOUT after the Linux load marker, the runner searches
    unread console output for a kernel failure.
    """
    scanner = _linux_console_scanner if stage.app == LINUX_STAGE else None
    if scanner is not None:
        scanner.reset()
    drain(serial_fd)
    cmd = [
        "./fpga/load_software/load_software.py",
        board,
        stage.app,
        "--target",
        target,
        *loader_extra,
    ]
    proc = subprocess.Popen(
        cmd,
        cwd=repo,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env={**os.environ, **loader_env} if loader_env else None,
    )
    loader_fd = proc.stdout.fileno() if proc.stdout is not None else None
    if loader_fd is not None:
        os.set_blocking(loader_fd, False)

    loader_tail: collections.deque[str] = collections.deque(maxlen=80)
    loader_line_buf = ""
    serial_buf = ""
    post_failure_output: str | None = None
    loader_done = False
    program_started = False
    stimuli_sent = 0
    stimulus_from = 0
    start = time.monotonic()
    deadline = start + timeout_s
    last_uart_at = start
    timer = CoreMarkTimer("Baremetal Coremark ") if stage.app == "coremark" else None

    def success_ready() -> bool:
        """Require the stage's success predicate and optional quiet interval."""
        if not stage.success_done(serial_buf):
            return False
        if stage.success_quiet_s:
            if min(time.monotonic(), deadline) - last_uart_at < stage.success_quiet_s:
                return False
            # Console writes can block while UART bytes accumulate.
            return not select.select([serial_fd], [], [], 0)[0]
        return True

    def consume_loader(text: str) -> None:
        """Split loader stdout into lines; reset capture at the load sentinel."""
        nonlocal loader_line_buf, program_started, serial_buf
        loader_line_buf += text
        while "\n" in loader_line_buf:
            line, loader_line_buf = loader_line_buf.split("\n", 1)
            loader_tail.append(line)
            if not program_started and line.strip() == LOAD_COMPLETE_SENTINEL:
                # Drop UART output from the previous image.
                program_started = True
                serial_buf = ""
                if scanner is not None:
                    scanner.reset()

    while time.monotonic() < deadline:
        rlist: list[Any] = [serial_fd]
        if loader_fd is not None and not loader_done:
            rlist.append(loader_fd)
        readable, _, _ = select.select(rlist, [], [], 0.1)
        for item in readable:
            if item == serial_fd:
                data = read_available(serial_fd)
                if data:
                    text = data.decode("utf-8", errors="replace")
                    if scanner is not None and program_started:
                        scanner.feed(text)
                    serial_buf += text
                    if program_started and timer is not None:
                        timer.observe(serial_buf)
                    if stage.success_quiet_s:
                        last_uart_at = time.monotonic()
                    sys.stdout.write(text)
                    sys.stdout.flush()
            else:
                data = read_available(loader_fd)
                if data:
                    consume_loader(data.decode("utf-8", errors="replace"))

        if program_started:
            pending = next_stimulus(stage, serial_buf, stimuli_sent, stimulus_from)
            if pending is not None:
                text, stimulus_from = pending
                shown = text.rstrip("\r\n")
                print(f"\n[hw_regression] typing UART input: {shown}", flush=True)
                send_uart_probe(serial_fd, text)
                stimuli_sent += 1

        if not loader_done and proc.poll() is not None:
            loader_done = time.monotonic() < deadline
            if loader_fd is not None:
                while True:
                    data = read_available(loader_fd)
                    if not data:
                        break
                    consume_loader(data.decode("utf-8", errors="replace"))
                if loader_line_buf:
                    consume_loader("\n")
            if not loader_done or proc.returncode != 0 or not program_started:
                break

        # Require loader completion and the sentinel before judging the new image.
        if (
            loader_done
            and program_started
            and (
                success_ready()
                or stage.failure_done(serial_buf)
                or (scanner is not None and scanner.matched)
            )
        ):
            if not success_ready():
                if stage.failure_line_grace_s:
                    serial_buf += finish_line(
                        serial_fd,
                        serial_buf,
                        stage.failure_line_grace_s,
                        scan=scanner is not None,
                    )
                post_wait_s = (
                    stage.failure_post_wait_s(serial_buf)
                    if stage.failure_post_wait_s is not None
                    else 0.0
                )
                if post_wait_s > 0.0:
                    print(
                        f"\n[hw_regression] failure detected; reading console for "
                        f"{post_wait_s:.0f}s before ending stage",
                        flush=True,
                    )
                    post_failure_output = read_for_duration(
                        serial_fd, post_wait_s, scan=scanner is not None
                    )
                    serial_buf += post_failure_output
            break

    loader_failure = finish_loader(proc, loader_done)
    elapsed = time.monotonic() - start
    if loader_failure:
        status = loader_failure
        note = (
            f"load_software.py exited {proc.returncode}"
            if loader_failure == "LOAD_FAIL"
            else f"loader did not finish within {timeout_s:.0f}s"
        )
    elif not program_started:
        status = "LOAD_FAIL"
        note = f"load_software.py exited without {LOAD_COMPLETE_SENTINEL}"
    elif scanner is not None and scanner.matched and not stage.failure_done(serial_buf):
        status = "FAIL"
        note = "Linux failure marker on console"
    elif success_ready() or stage.failure_done(serial_buf):
        ok, note = stage.judge(serial_buf)
        status = "PASS" if ok else "FAIL"
    else:
        status = "TIMEOUT"
        note = f"no terminal UART output within {timeout_s:.0f}s"

    # Once the new image has started, a kernel failure outranks a time-out and a
    # loader error. A time limit can leave the kernel's report still unread.
    if scanner is not None and program_started and status in ("TIMEOUT", "LOAD_FAIL"):
        if status == "TIMEOUT":
            scan_unread_console(serial_fd)
            elapsed = time.monotonic() - start
        if scanner.matched:
            status = "FAIL"
            loader_note = f"; {note}" if loader_failure else ""
            note = f"Linux failure marker on console{loader_note}"

    result: dict[str, Any] = {
        "stage": stage.app,
        "status": status,
        "elapsed": elapsed,
        "note": note,
        "loader_exit": proc.returncode,
        "loader_failure": loader_failure,
        "loader_tail": list(loader_tail),
    }
    if timer is not None:
        result["coremark_seconds"] = timer.elapsed
    if post_failure_output is not None:
        result["post_failure_output"] = post_failure_output
    return result


def coremark_iterations(board: str, hz: int) -> int:
    """Allow ten seconds at eight iterations/s/MHz on either port."""
    minimum = max(BOARD_CONFIG[board]["coremark_iterations"], (hz + 12499) // 12500)
    iterations = int(os.environ.get("ITERATIONS", minimum))
    if not 0 < iterations < 2**31:
        raise ValueError("ITERATIONS must be a positive 32-bit count")
    return iterations


def _linux_coremark_report(
    fd: int, binary: LinuxCoreMark, dataset: str, timeout: float, iterations: int
) -> CoreMarkReport:
    """Run one checked executable on the logged-in console, without reloading Linux."""
    # The guest timeout and its kill grace period take at most 185 seconds.
    timeout = min(timeout, 240.0)
    tag = "CM_" + secrets.token_hex(8)
    timer = CoreMarkTimer(f"\n{tag} start\n")
    path = f"{LINUX_ROOT_BIN}/{binary.name}"
    seeds = "0 0" if dataset == "performance" else "0x3415 0x3415"
    # Keep the markers out of the terminal echo and limit a stalled process
    # so the shell can accept the next data set after a failure.
    command = (
        f"printf '\\n%s begin\\n' {tag}; sha256sum {path} && "
        f"printf '%s start\\n' {tag} && "
        f"LC_ALL=C timeout -k 5 180 taskset -c 0 {path} {seeds} 0x66 {iterations} 7 1 2000; "
        f"printf '\\n%s exit=%d\\n' {tag} \"$?\"\r"
    )
    print(
        f"{path} SHA256={binary.sha256} flags={binary.flags} {binary.port_flags}",
        flush=True,
    )
    deadline = time.monotonic() + timeout
    send_uart_probe(fd, command)
    output = ""

    def receive(data: bytes) -> None:
        nonlocal output
        chunk = data.decode(errors="replace")
        print(chunk, end="", flush=True)
        output += chunk
        if _linux_console_scanner.feed(chunk):
            raise ValueError(LINUX_FAILURE_NOTE)

    while time.monotonic() < deadline:
        if not select.select([fd], [], [], 0.2)[0]:
            continue
        receive(read_available(fd, on_partial=receive))
        text = console_text(output).replace("\r", "")
        timer.observe(text)
        end = re.search(rf"^{tag} exit=(\d+)\n", text, re.M)
        if end is None:
            continue
        if int(end[1]) != 0:
            raise ValueError(f"{binary.name} guest exit {end[1]}")
        parts = text[: end.start()].split(f"\n{tag} begin\n")
        if len(parts) != 2 or not parts[1].startswith(f"{binary.sha256}  {path}\n"):
            raise ValueError(f"{binary.name} missing or incorrect guest SHA-256")
        report = parse_linux_coremark_report(parts[1], dataset)
        _check_host_time(report, timer.elapsed)
        if report.iterations != iterations:
            raise ValueError(f"unexpected iteration count {report.iterations}")
        if report.flags != binary.flags:
            raise ValueError(
                f"{binary.name} compiler flags disagree with installed binary"
            )
        # GCC's __VERSION__ omits the target and therefore the C library.
        return replace(report, compiler=f"{report.compiler} ({binary.compiler_target})")
    if scan_unread_console(fd):
        raise ValueError(LINUX_FAILURE_NOTE)
    raise TimeoutError(f"no exit status from {binary.name} after {timeout:g}s")


def _bare_coremark_report(
    repo: Path,
    fd: int,
    board: str,
    variant: str,
    dataset: str,
    timeout: float,
    target: str,
    extra: list[str],
    vector: bool | None,
) -> CoreMarkReport:
    """Load a fresh image and collect exactly one validated UART report."""
    place, mode = variant.split("-", 1)
    ddr = place != "bram"
    hz, _ = board_clock_freq(board, vector=vector)
    iterations = coremark_iterations(board, hz)
    env = {
        **coremark_build_options(mode),
        "MEM_CONFIG": "ddr" if ddr else "bram",
        "COREMARK_DDR_STACK": "1" if ddr else "0",
        "COREMARK_SV39": "1" if place == "sv39" else "0",
        "COREMARK_SEED_SET": dataset,
        "ITERATIONS": str(iterations),
    }
    reports: list[CoreMarkReport] = []
    stage = build_stage(
        "coremark", board, vector=vector, coremark_seed=dataset, reports=reports
    )
    args = stage_loader_extra("coremark", extra, board=board, vector=vector)
    if ddr:
        args.append("--ddr")
    result = run_uart_stage(repo, fd, board, stage, timeout, args, target, env)
    if result["status"] != "PASS":
        if result.get("loader_tail"):
            print("\n".join(result["loader_tail"]), flush=True)
        raise ValueError(f"{result['status']}: {result['note']}")
    (report,) = reports
    _check_host_time(report, result.get("coremark_seconds"))
    if report.memory_location != cm.LOCATIONS[place]:
        raise ValueError(
            f"{variant} reports wrong memory location {report.memory_location!r}"
        )
    if report.iterations != iterations:
        raise ValueError(f"unexpected iteration count {report.iterations}")
    return report


def run_coremark_variant(
    repo: Path,
    fd: int,
    variant: str,
    timeout: float,
    target: str,
    extra: list[str],
    vector: bool | None,
    linux: LinuxCoreMark | str | None,
    record: cm.Record,
    baseline: cm.Record,
    tolerance: float | None,
    keep_going: bool,
    *,
    round_number: int | None = None,
    match_baseline_program: bool = False,
) -> dict[str, Any]:
    """Measure one pair and apply the score floors when its evidence is ready."""
    start = time.monotonic()
    status = "PASS"
    notes = []
    timed_out = False
    env_error: str | None = None
    linux_variant = variant.startswith("linux-")
    repeats = None
    pair: dict[str, cm.Measurement] = {}
    if round_number is not None:
        assert record.repetitions is not None
        repeats = record.repetitions.setdefault(variant, cm.Repetitions())
        expected = len(repeats.runs) + 1
        if round_number != expected or round_number > cm.RECORD_RUNS:
            note = f"expected CoreMark round {expected} of {cm.RECORD_RUNS}, got {round_number}"
            return {
                "stage": f"coremark-{variant}",
                "status": "FAIL",
                "elapsed": time.monotonic() - start,
                "note": "; ".join(
                    [note, *(f"{d} {repeats.describe(d)}" for d in CRCS)]
                ),
            }
        repeats.runs.append(pair)
    if tolerance is None:
        tolerance = (
            DEFAULT_SCORE_TOLERANCE_PCT
            if linux_variant
            else BARE_COREMARK_TOLERANCE_PCT
        )
    for dataset in CRCS:
        label = f" round {round_number}/{cm.RECORD_RUNS}" if round_number else ""
        print(f"\nCoreMark {variant} {dataset}{label}", flush=True)
        ran_report = not linux_variant or isinstance(linux, LinuxCoreMark)
        try:
            if linux_variant:
                if not isinstance(linux, LinuxCoreMark):
                    raise LinuxEnvironmentError(linux or "Linux checks did not pass")
                iterations = coremark_iterations(
                    record.board, round(record.cpu_mhz * 1e6)
                )
                report = _linux_coremark_report(fd, linux, dataset, timeout, iterations)
                hashes = {"elf": linux.sha256}
                options = linux.port_flags
            else:
                report = _bare_coremark_report(
                    repo,
                    fd,
                    record.board,
                    variant,
                    dataset,
                    timeout,
                    target,
                    extra,
                    vector,
                )
                hashes, options = cm.bare_build(
                    repo / "sw/apps/coremark", variant, report
                )
            if repeats is not None:
                measured = record.measure(
                    variant, report, hashes, options, round_number=round_number
                )
                pair[dataset] = measured
                if round_number == 1 and match_baseline_program:
                    reference = next(
                        m
                        for m in baseline.measurements
                        if (m.variant, m.dataset) == (variant, dataset)
                    )
                    if (measured.sha256, measured.iterations) != (
                        reference.sha256,
                        reference.iterations,
                    ):
                        raise ValueError(
                            "program or iterations differ from the repeat baseline"
                        )
                continue
            measured = record.add(variant, report, hashes, options)
            ok, note = record.compare(measured, baseline, tolerance)
            if not ok:
                status = "FAIL"
                note = "regression: " + note
        except TimeoutError as error:
            timed_out = True
            if status == "PASS":
                status = "TIMEOUT"
                notes.append(f"{dataset} {error}")
            else:
                notes.append(f"{dataset} TIMEOUT: {error}")
            break
        except (
            OSError,
            ValueError,
            KeyError,
            LinuxEnvironmentError,
            subprocess.SubprocessError,
        ) as error:
            is_env = isinstance(error, LinuxEnvironmentError)
            if ran_report and (is_env or error.args == (LINUX_FAILURE_NOTE,)):
                env_error = str(error)
            if not is_env:
                status = "FAIL"
                note = str(error)
            elif status == "PASS":
                status = ENV_FAIL_STATUS
                note = str(error)
            else:
                note = f"{ENV_FAIL_STATUS}: {error}"
        notes.append(f"{dataset} {note}")
        if status != "PASS" and (
            not keep_going or status == ENV_FAIL_STATUS or env_error is not None
        ):
            break
    if repeats is not None and round_number == cm.RECORD_RUNS:
        if status == "PASS":
            try:
                middle, selected = repeats.select(variant, record.image_sha256)
            except ValueError as error:
                status = "FAIL"
                notes.append(str(error))
            else:
                print(
                    f"CoreMark {variant} median performance is round {middle}/{cm.RECORD_RUNS}",
                    flush=True,
                )
                record.measurements.extend(selected.values())
                for dataset, measured in selected.items():
                    ok, note = record.compare(measured, baseline, tolerance)
                    if not ok:
                        status = "FAIL"
                        note = "regression: " + note
                    notes.append(f"{dataset} {note}, selected round {middle}")
        for dataset, spread in repeats.unstable(variant).items():
            status = "FAIL"
            scores = {
                i: run[dataset].coremark_per_mhz
                for i, run in enumerate(repeats.runs, 1)
                if dataset in run
            }
            slowest = min(scores, key=scores.__getitem__)
            fastest = max(scores, key=scores.__getitem__)
            notes.append(
                f"{dataset} unstable: {spread:.4g}% spread "
                f"(limit {cm.spread_limit_pct(variant):g}%), "
                f"round {slowest} compared with fastest round {fastest}"
            )
    if repeats is not None and status != "PASS":
        notes.extend(f"{dataset} runs: {repeats.describe(dataset)}" for dataset in CRCS)
    result: dict[str, Any] = {
        "stage": f"coremark-{variant}",
        "status": status,
        "elapsed": time.monotonic() - start,
        "note": "; ".join(notes),
    }
    if timed_out:
        result["timed_out"] = True
    if env_error is not None:
        result["env_error"] = env_error
    return result


def _coremark_schedule(
    stages: list[str], *, record: bool
) -> list[tuple[str, int | None]]:
    """Keep each complete record pass together, including its Linux boot."""
    schedule: list[tuple[str, int | None]] = [(stage, None) for stage in stages]
    if record:
        boot = stages.index(LINUX_STAGE)
        bare = [f"coremark-{v}" for v in cm.VARIANTS if not v.startswith("linux-")]
        linux = [f"coremark-{v}" for v in cm.VARIANTS if v.startswith("linux-")]
        schedule[boot : boot + 1] = [
            (stage, number)
            for number in range(1, cm.RECORD_RUNS + 1)
            for stage in (*bare, LINUX_STAGE, *linux)
        ]
    return schedule


def run_sweep_stage(
    repo: Path,
    board: str,
    serial: str,
    target: str,
    timeout_s: float,
    loader_extra: list[str],
    tolerance_pct: float,
    *,
    vector: bool | None = None,
) -> dict[str, Any]:
    """Check the status and estimate from one -v0 CoreMark-PRO sweep.

    The sweep holds the UART exclusively. Each workload's registry minimum can
    raise the base timeout. The mark is checked against the baseline for the
    configured board and CPU clock.
    """
    cmd = [
        "./fpga/sweep_coremark_pro.py",
        "--board",
        board,
        "-v0",
        "--serial",
        serial,
        "--target",
        target,
        "--timeout",
        str(timeout_s),
    ]
    for extra in loader_extra:
        cmd.append(f"--loader-extra={extra}")
    start = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        cwd=repo,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    captured: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        captured.append(line)
    returncode = proc.wait()
    elapsed = time.monotonic() - start
    output = "".join(captured)

    if returncode != 0:
        return {
            "stage": SWEEP_STAGE,
            "status": "FAIL",
            "elapsed": elapsed,
            "note": f"sweep exited {returncode}; not all nine workloads passed",
        }
    score_match = re.search(
        r"CoreMark-PRO score \(single context\): ([0-9]+(?:\.[0-9]+)?)", output
    )
    if not score_match:
        return {
            "stage": SWEEP_STAGE,
            "status": "FAIL",
            "elapsed": elapsed,
            "note": "sweep passed but printed no CoreMark-PRO estimate",
        }
    ok, note = check_coremark_pro_score(
        board,
        float(score_match.group(1)),
        tolerance_pct,
        vector=vector,
    )
    return {
        "stage": SWEEP_STAGE,
        "status": "PASS" if ok else "FAIL",
        "elapsed": elapsed,
        "note": note,
    }


# debug_target waits for a debugger to write its flag, so UART-only runs time out.
# Keep it loadable through VALID_APPS, but exclude it from regression.
DEBUGGER_DRIVEN_APPS = frozenset({"debug_target"})

# Long measurement programs run only when explicitly selected.
MEASUREMENT_STAGES = frozenset({"copy_pair", "dram_timing"})

# These applications require an external link. Keep them loadable through VALID_APPS;
# use nic_loopback for unattended regression.
EXTERNAL_LINK_APPS = frozenset({"nic_bench", "nic_echo"})

# These applications report observations without an acceptance limit on VCU118.
VCU118_MEASUREMENT_APPS = frozenset(
    {"bpred_probe", "fplat_probe", "mispen_probe", "print_clock_speed", "tomasulo_perf"}
)


def _loader_extra_has_option(
    loader_extra: Sequence[str], option_names: tuple[str, ...]
) -> bool:
    """Return True if any loader-extra token passes one of ``option_names``."""
    return any(
        token in option_names
        or any(token.startswith(f"{name}=") for name in option_names)
        for token in loader_extra
    )


def stage_loader_extra(
    stage_name: str,
    loader_extra: Sequence[str],
    *,
    vlen: int | None = None,
    vec_advertise: bool | None = None,
    board: str | None = None,
    vector: bool | None = None,
) -> list[str]:
    """Return load_software.py extra arguments for one regression stage."""
    extra = list(loader_extra)
    if board == "vcu118" and vector is not None:
        extra.append("--vector" if vector else "--no-vector")
    if vlen is not None and (
        stage_name in VEC_VLEN_APPS
        or (stage_name == LINUX_STAGE and board == "vcu118" and vector)
    ):
        extra.extend(["--vlen", str(vlen)])
    if vec_advertise is not None and stage_name in VEC_ADVERTISE_APPS:
        extra.append("--vec-advertise" if vec_advertise else "--no-vec-advertise")
    return extra


def unavailable_matrix_tests(
    vlen: int | None, metadata: dict[str, Any] | None
) -> frozenset[str]:
    """Use the loader's effective width and installed datapaths."""
    if vlen is None:
        vlen = int(metadata["vlen"]) if metadata else 256
    if vlen == 0:
        return MATRIX_TEST_APPS
    switches = zvvm.recorded_switches(metadata) if metadata else {}
    profile = zvvm.Profile.from_env(switches or os.environ, True, vlen)
    return MATRIX_TEST_APPS - enabled_matrix_tests(profile)


def regression_stages(board: str, *, vector: bool = False) -> list[str]:
    """Return the selected board's stages in order.

    Start with hello_world and the debug port where configured. The DDR
    initialization check needs a fresh image and runs only on request.
    Exclude apps for other boards, interactive diagnostics and those needing an
    external link partner. The runner expands CoreMark into compiler and
    memory variants after stage selection. Optional probes need explicit selection.
    VCU118 omits additional measurement-only applications.
    The ECC demand-read diagnostic uses an interactive fixture.
    Keep ECC last so it covers all earlier traffic.
    """
    phase1 = [
        app
        for app in valid_apps_for_board(board, vector=vector)
        # The capture diagnostic needs its own UART and JTAG driver.
        if app not in (LINUX_STAGE, WALK_STAGE, "x3_ecc_capture_order")
        and app not in COREMARK_PRO_APP_NAMES
        and app not in DEBUGGER_DRIVEN_APPS
        and app not in EXTERNAL_LINK_APPS
        and app != "x3_ue_each_ddr_read"
        and app not in MEASUREMENT_STAGES
        and (board != "vcu118" or app not in VCU118_MEASUREMENT_APPS)
    ]
    phase1.remove("hello_world")
    phase1.insert(0, "hello_world")
    if board in DEBUG_CONFIGS:
        phase1.insert(1, DEBUG_STAGE)
    stages = [*phase1, SWEEP_STAGE, LINUX_STAGE]
    if board in ECC_WINDOW_DESIGNS:
        stages.append(ECC_STAGE)
    return stages


class _MaskedStream:
    """Write to a text stream with the configured cable serial masked."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def write(self, text: str) -> int:
        return self._stream.write(mask_serial(text))

    def writelines(self, lines: Any) -> None:
        for line in lines:
            self.write(line)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def main() -> int:
    """Run the selected stages; everything printed or raised masks the serial.

    This is the one place that guarantees it: stdout and stderr are wrapped,
    and an exception that escapes is printed masked instead of as a traceback
    that could carry the serial.
    """
    import traceback

    real_out, real_err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = _MaskedStream(real_out), _MaskedStream(real_err)
    try:
        return _main()
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001
        print(traceback.format_exc(), file=sys.stderr)
        return 1
    finally:
        sys.stdout, sys.stderr = real_out, real_err


@dataclass
class LinuxRun:
    """One root's preflight and results that may affect its CoreMark stages."""

    name: str | None
    root: LinuxRoot | None = None
    setup_error: str | None = None
    error: str | None = None
    ready: bool = False
    programs: dict[str, LinuxCoreMark | str] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)


def prepare_linux_run(
    run: LinuxRun,
    args: argparse.Namespace,
    vector: bool,
    *,
    keep_going: bool,
    variants: Sequence[str],
    baseline: cm.Record | None,
    repeat_coremark: bool,
    check_dtb: Callable[[Path], None] | None = None,
) -> bool:
    """Prepare one root before any load and report setup errors for that root."""
    label = f"{LINUX_STAGE}-{run.name}" if run.name else LINUX_STAGE
    try:
        if run.name == "ubuntu" and not vector:
            raise LinuxEnvironmentError(
                f"{ENV_NOT_READY}: Ubuntu requires a vector build"
            )
        options: dict[str, Any] = {}
        if args.linux_dtb is not None:
            options["dtb_override"] = args.linux_dtb
        if run.name is not None:
            options["system"] = run.name
        root = linux_root_from_env(**options)
        run.root = root
        if check_dtb is not None and root.dtb is not None:
            check_dtb(root.dtb)
        build_linux_firmware(args.repo)
        for note in linux_root_preflight(root, args.repo):
            print(f"[hw_regression] {label}: {mask_serial(note)}", flush=True)
    except Exception as error:  # noqa: BLE001 - host and export errors belong to preflight
        run.setup_error = mask_serial(
            str(error)
            if isinstance(error, LinuxEnvironmentError)
            else f"{ENV_NOT_READY}: {error}"
        )
        if "coremark" in args.stages:
            run.setup_error += (
                "\nFor the on-chip check alone use --coremark-variant bram-pgo"
            )
        print(f"\nERROR: {label}: {run.setup_error}", file=sys.stderr)
        return keep_going
    for variant in variants:
        try:
            binary = install_linux_coremark(
                args.repo,
                root.export,
                resolve_cross_compile(args.repo),
                variant.split("-", 1)[1],
            )
            run.programs[variant] = binary
            print(
                f"installed {binary.name} SHA256={binary.sha256} flags={binary.flags} {binary.port_flags}",
                flush=True,
            )
        except (
            OSError,
            ValueError,
            LinuxEnvironmentError,
            subprocess.SubprocessError,
        ) as error:
            assert baseline is not None
            # Only another GCC version excuses a failed optional default build.
            if (
                not repeat_coremark
                and not args.stages
                and not _is_reference_gcc(args.repo, baseline)
            ):
                run.skipped[variant] = (
                    f"{error}. Add --skip-coremark or use Buildroot's GCC 16.2"
                )
                print(
                    f"{SKIP_STATUS}: {label} coremark-{variant}: {run.skipped[variant]}",
                    file=sys.stderr,
                )
                continue
            run.programs[variant] = str(error)
            print(
                f"ERROR: {label} coremark-{variant}: {error}. Check the Linux compiler or pass --skip-coremark for the other checks.",
                file=sys.stderr,
            )
            if not keep_going:
                return False
    return True


def schedule_linux(
    stages: list[str],
    runs: Sequence[LinuxRun],
    variants: Sequence[str],
    *,
    record: bool,
) -> list[tuple[str, int | None, LinuxRun | None]]:
    """Place every Linux score directly after its own system's boot."""
    schedule = _coremark_schedule(stages, record=record)
    if record:
        (run,) = runs
        return [
            (
                stage,
                number,
                run
                if stage == LINUX_STAGE or stage.startswith("coremark-linux-")
                else None,
            )
            for stage, number in schedule
        ]
    if not runs:
        return [(stage, number, None) for stage, number in schedule]
    boot = stages.index(LINUX_STAGE)
    end = boot + 1 + len(variants)
    return [
        *((stage, number, None) for stage, number in schedule[:boot]),
        *((stage, number, run) for run in runs for stage, number in schedule[boot:end]),
        *((stage, number, None) for stage, number in schedule[end:]),
    ]


def coremark_outputs(
    path: Path, records: Mapping[str, cm.Record]
) -> list[tuple[Path, cm.Record]]:
    """Separate Linux records and include the common bare-metal measurements."""
    if len(records) < 2:
        return [(path, record) for record in records.values()]
    first = next(iter(records.values()))
    bare = [row for row in first.measurements if row.system is None]
    return [
        (
            path.with_stem(f"{path.stem}-{system}"),
            record
            if record is first
            else replace(record, measurements=[*bare, *record.measurements]),
        )
        for system, record in records.items()
    ]


def _main() -> int:
    """Run the selected stages in order and print the final summary."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--board",
        required=True,
        choices=list(BOARD_CONFIG),
        help="Target FPGA board",
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=REPO_DEFAULT,
        help=f"FROST repo root (default: {REPO_DEFAULT})",
    )
    parser.add_argument(
        "--serial",
        default=None,
        help="Board UART device (default: per --board, see shared hardware defaults)",
    )
    parser.add_argument(
        "--target",
        default=None,
        help="JTAG hardware target pattern (default: per --board)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help=(
            "Base per-app timeout in seconds, build included; bootrom and the "
            "sweep apply application-specific minimums (default: per --board)"
        ),
    )
    parser.add_argument(
        "--linux-timeout",
        type=float,
        help=(
            "Override each Linux boot and check timeout in seconds. "
            f"The unqualified Debian default is {DEFAULT_LINUX_TIMEOUT:.0f}. The initial firmware preparation "
            "and NFS root preflight run before the Linux stage timer starts. "
            "The stage timeout covers the loader's firmware check, image "
            "packing and JTAG load, Linux boot through the NFS mount, "
            "systemd startup, and the stage tests. Extra repetitions and "
            "slower images can take longer."
        ),
    )
    parser.add_argument(
        "--linux-system",
        choices=tuple(LINUX_DISTRIBUTIONS),
        action="append",
        help=(
            "Select a Linux system (repeat for both). Configured systems run by "
            "default. A full CoreMark record selects one, using the reference's "
            "system when both are configured."
        ),
    )
    parser.add_argument(
        "--linux-dtb",
        type=Path,
        default=None,
        help=(
            "Compiled device tree blob (.dtb) to pack for linux_boot instead "
            f"of generating one (overrides {LINUX_DTB_ENV})"
        ),
    )
    parser.add_argument(
        "--linux-isa-expect",
        choices=LINUX_ISA_EXPECT_CHOICES,
        default=None,
        help=(
            "Expected ISA extension probe mode during linux_boot. Defaults to "
            "present on x3 and vcu118 --vector, absent on scalar vcu118 "
            "or with --vlen 0"
        ),
    )
    parser.add_argument(
        "--score-tolerance",
        type=float,
        metavar="PCT",
        help=(
            "Allowed percent drop below a reference score (0 <= PCT < 100, "
            f"defaults: {BARE_COREMARK_TOLERANCE_PCT:g}%% bare CoreMark, "
            f"{DEFAULT_SCORE_TOLERANCE_PCT:g}%% Linux and CoreMark-PRO). "
            "A new CoreMark record may also fall as far as its reference's slowest kept run."
        ),
    )
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--skip-coremark",
        action="store_true",
        help="Omit the CoreMark matrix, leaving CoreMark-PRO and Linux checks enabled",
    )
    selection.add_argument(
        "--coremark-variant",
        choices=cm.VARIANTS,
        action="append",
        help="Run this CoreMark pair only (repeat to select several)",
    )
    parser.add_argument(
        "--coremark-json",
        type=Path,
        help=(
            "Write a record to this path. A full CoreMark selection takes three "
            "runs per data set when this option is supplied."
        ),
    )
    parser.add_argument(
        "--coremark-baseline",
        type=Path,
        help=(
            "Complete measured CoreMark reference for this configuration. "
            "A full selection takes three runs per data set and requires "
            "matching programs when confirming the same revision at matching clocks."
        ),
    )
    parser.add_argument(
        "--coremark-image-sha256",
        metavar="SHA256",
        help="Digest of the programmed FPGA image, required for a full record",
    )
    parser.add_argument(
        "--keep-going",
        action="store_true",
        help="Run every stage even after a failure (default: stop at the first)",
    )
    parser.add_argument(
        "--loader-extra",
        action="append",
        default=[],
        help=(
            "Extra argument appended to every load_software.py invocation "
            "(also forwarded to the sweep)"
        ),
    )
    parser.add_argument(
        "--vlen",
        type=int,
        choices=SUPPORTED_VEC_STATE_VLENS,
        default=None,
        metavar="BITS",
        help=(
            "Vector length in bits (128, 256, or 512; or 0 for scalar "
            "vec_state_test) forwarded to vector-width application stages "
            "(default: match the selected board's RTL)"
        ),
    )
    parser.add_argument(
        "--vec-advertise",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Override whether vec_state_test expects misa.V to be set "
            "(default: match the selected board's RTL, or off when --vlen 0)"
        ),
    )
    parser.add_argument(
        "--vector",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            f"The image has the vector unit ({VCU118_VECTOR_CLOCK_FREQ} Hz CPU clock "
            "with --no-rvy-hybrid, vector stages enabled, --vector forwarded to "
            "load_software.py; default: the recorded VCU118 image's setting, else "
            "on, but off for vcu118 with --no-rvy-hybrid)"
        ),
    )
    parser.add_argument(
        "--rvy-hybrid",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "The image has the RVY hybrid design, build.py's default, and runs at "
            "that design's default clock unless the image's metadata or "
            f"{CPU_CLK_ENV} says otherwise (default: the recorded VCU118 image's "
            "setting, else on). Pass --no-rvy-hybrid for an image built with "
            "--no-rvy"
        ),
    )
    parser.add_argument(
        "stages",
        nargs="*",
        help=(
            "Optional subset of stages to run, always in regression order (app "
            f"names plus '{DEBUG_STAGE}', '{SWEEP_STAGE}', '{LINUX_STAGE}' and "
            f"'{ECC_STAGE}' where supported. Request {WALK_STAGE} explicitly "
            "immediately after initialization to check DDR before other stages)"
        ),
    )
    args = parser.parse_args()
    if args.score_tolerance is not None and not 0 <= args.score_tolerance < 100:
        parser.error("--score-tolerance must be finite and in the range 0 <= PCT < 100")

    board = args.board
    target = args.target if args.target else DEFAULT_TARGETS[board]
    serial = args.serial if args.serial else DEFAULT_SERIALS[board]
    timeout = args.timeout if args.timeout is not None else DEFAULT_TIMEOUTS[board]
    try:
        net_repeat = nettest_repeat()
        net_poke_s = nettest_poke()
    except ValueError as error:
        parser.error(str(error))

    if board == "x3" and args.vector is False:
        parser.error("--no-vector is only supported for vcu118")
    if _loader_extra_has_option(args.loader_extra, ("--vector", "--no-vector")):
        parser.error(
            "pass --vector/--no-vector directly so the loader and judge use the same clock"
        )
    if _loader_extra_has_option(args.loader_extra, ("--rvy-hybrid", "--no-rvy-hybrid")):
        parser.error(
            "pass --rvy-hybrid/--no-rvy-hybrid directly so the loader and judge use "
            "the same clock"
        )
    # The recorded image's design is the default; without a record it is
    # build.py's.
    vcu118_meta: dict[str, Any] | None = None
    if board == "vcu118":
        try:
            vcu118_meta = read_vcu118_bitstream_metadata(args.repo)
        except ValueError as error:
            parser.error(str(error))
    if args.vector is None and board == "vcu118":
        if vcu118_meta is not None:
            args.vector = bool(vcu118_meta["vector"])
        else:
            args.vector = DEFAULT_RVY if args.rvy_hybrid is None else args.rvy_hybrid
    vcu118_vector = board == "vcu118" and bool(args.vector)

    if args.vlen == 0 and args.vec_advertise:
        parser.error("--vec-advertise requires a nonzero --vlen")
    if args.vlen is not None and _loader_extra_has_option(
        args.loader_extra, ("--vlen",)
    ):
        parser.error("--vlen cannot also be passed through --loader-extra")
    if args.vec_advertise is not None and _loader_extra_has_option(
        args.loader_extra, ("--vec-advertise", "--no-vec-advertise")
    ):
        parser.error(
            "--vec-advertise/--no-vec-advertise cannot also be passed through "
            "--loader-extra"
        )

    all_stages = regression_stages(board, vector=vcu118_vector)

    if args.coremark_variant:
        args.stages.append("coremark")
    record_requested = (
        args.coremark_json is not None or args.coremark_baseline is not None
    )
    if args.coremark_json is None:
        args.coremark_json = args.repo / cm.BASELINE.with_name(
            f"coremark-results-{board}.json"
        )
    if args.skip_coremark and "coremark" in args.stages:
        parser.error("cannot select coremark with --skip-coremark")
    variants = [
        v
        for v in cm.VARIANTS
        if not args.coremark_variant or v in args.coremark_variant
    ]
    if args.stages:
        all_stages += sorted(
            MEASUREMENT_STAGES & set(valid_apps_for_board(board, vector=vcu118_vector))
        )
        if board in ECC_WINDOW_DESIGNS:
            all_stages.insert(0, WALK_STAGE)
        requested = set(args.stages)
        if "coremark" in requested and any(v.startswith("linux-") for v in variants):
            requested.add(LINUX_STAGE)
        excluded = sorted(requested & (DEBUGGER_DRIVEN_APPS | EXTERNAL_LINK_APPS))
        if excluded:
            parser.error(
                f"not a regression stage: {', '.join(excluded)} (debug_target needs "
                "a debugger; nic_echo needs a link partner sending the cocotb wire "
                "peer's frames; nic_bench needs an external loopback; "
                "load_software.py can still run them)"
            )
        unknown = sorted(requested - set(all_stages))
        if unknown:
            parser.error(
                f"unknown stage(s): {', '.join(unknown)}\n"
                f"valid stages: {', '.join(all_stages)}"
            )
        selected = [stage for stage in all_stages if stage in requested]
        # Cross-check the walk through JTAG before another program changes
        # DDR. A separately requested closing ECC check still covers later apps.
        if WALK_STAGE in selected and selected[:2] != [WALK_STAGE, ECC_STAGE]:
            selected.insert(1, ECC_STAGE)
    else:
        selected = all_stages

    if args.skip_coremark or "coremark" not in selected:
        variants = []
    repeat_coremark = record_requested and len(variants) == len(cm.VARIANTS)
    if repeat_coremark:
        if not cm.valid_image_digest(args.coremark_image_sha256):
            parser.error("a full CoreMark record requires --coremark-image-sha256")
        selected.remove("coremark")
    elif "coremark" in selected:
        i = selected.index("coremark")
        selected[i : i + 1] = [
            f"coremark-{v}" for v in variants if not v.startswith("linux-")
        ]
        if LINUX_STAGE in selected:
            i = selected.index(LINUX_STAGE) + 1
            selected[i:i] = [
                f"coremark-{v}" for v in variants if v.startswith("linux-")
            ]

    if args.vlen == 0:
        if vcu118_vector and LINUX_STAGE in selected:
            parser.error("--vlen 0 cannot run linux_boot with --vector")
        vector_only = [stage for stage in selected if stage in VECTOR_UNIT_APPS]
        if vector_only:
            parser.error(
                f"--vlen 0 cannot run vector-unit stages: {', '.join(vector_only)}"
            )
    if board == "vcu118":
        if vcu118_meta is not None:
            recorded_hybrid = bool(vcu118_meta.get("rvy_hybrid", False))
            if (
                vcu118_meta.get("rvy", False)
                and not recorded_hybrid
                and os.environ.get("FROST_PURECAP", "").strip() != "1"
            ):
                parser.error(
                    "recorded VCU118 bitstream is the purecap-only RVY design, which "
                    "runs purecap code only: set FROST_PURECAP=1 and FROST_RVY_LLVM, "
                    "and select stages that build purecap"
                )
            if args.rvy_hybrid not in (None, recorded_hybrid):
                parser.error(
                    "recorded VCU118 bitstream is "
                    + (
                        "an RVY hybrid build; pass --rvy-hybrid"
                        if recorded_hybrid
                        else "not an RVY hybrid build; pass --no-rvy-hybrid"
                    )
                )
            args.rvy_hybrid = recorded_hybrid
            if vcu118_meta["vector"] and not vcu118_vector:
                parser.error(
                    f"recorded VCU118 bitstream is a vector build "
                    f"(VLEN={vcu118_meta['vlen']}); pass --vector"
                )
            if not vcu118_meta["vector"] and vcu118_vector:
                parser.error(
                    "recorded VCU118 bitstream is scalar (not built with --vector); "
                    "pass --no-vector"
                )
            if (
                vcu118_meta["vector"]
                and args.vlen is not None
                and args.vlen != 0
                and args.vlen != vcu118_meta["vlen"]
            ):
                parser.error(
                    f"--vlen {args.vlen} does not match recorded VCU118 bitstream "
                    f"VLEN {vcu118_meta['vlen']}"
                )
            # The stages and the loader they run take the design's clock.
            recorded = int(vcu118_meta["cpu_clock_hz"])
            try:
                board_clock_freq(board, vector=vcu118_vector, recorded=recorded)
            except ValueError as error:
                parser.error(str(error))
            if (
                args.rvy_hybrid
                or recorded != board_clock_freq(board, {}, vector=vcu118_vector)[0]
            ):
                os.environ[CPU_CLK_ENV] = str(recorded)
    # The loader takes the design from this variable. The score judges read the
    # CPU clock from FROST_CPU_CLK_HZ, so the VCU118 RVY design's own clock is
    # passed on in it.
    if args.rvy_hybrid is None:
        args.rvy_hybrid = DEFAULT_RVY
    os.environ["FROST_LINUX_RVY_HYBRID"] = "1" if args.rvy_hybrid else "0"
    if (
        args.rvy_hybrid
        and board == "vcu118"
        and not os.environ.get(CPU_CLK_ENV, "").strip()
    ):
        os.environ[CPU_CLK_ENV] = str(
            board_clock_freq(board, {}, vector=vcu118_vector, rvy_hybrid=True)[0]
        )
    if MATRIX_TEST_APPS.intersection(selected):
        try:
            unavailable = unavailable_matrix_tests(args.vlen, vcu118_meta)
        except ValueError as error:
            parser.error(str(error))
        rejected = sorted(unavailable.intersection(selected))
        if rejected and args.stages:
            parser.error(
                "matrix stage(s) unavailable on this image: " + ", ".join(rejected)
            )
        selected = [stage for stage in selected if stage not in unavailable]
    if args.vec_advertise and args.vlen is None and "vec_state_test" in selected:
        try:
            board_vlen, _ = board_vector_config(
                board, project_root=args.repo, vector=vcu118_vector
            )
        except (OSError, ValueError) as error:
            parser.error(str(error))
        if board_vlen == 0:
            parser.error("--vec-advertise requires a nonzero --vlen")

    linux_vector = board == "x3" or vcu118_vector
    linux_runs = (
        [
            LinuxRun(system)
            for system in linux_system_selection(
                args.linux_system or (), linux_vector, os.environ, read_site_env()
            )
        ]
        if LINUX_STAGE in selected
        else []
    )
    linux_variants = [variant for variant in variants if variant.startswith("linux-")]
    linux_profile = None
    expected_linux_vlen = 0
    if linux_runs:
        if linux_vector:
            if board == "vcu118" and args.vlen is not None:
                expected_linux_vlen = args.vlen
            elif vcu118_meta is not None and vcu118_meta["vector"]:
                expected_linux_vlen = int(vcu118_meta["vlen"])
            else:
                expected_linux_vlen = 256
        try:
            switches = zvvm.recorded_switches(vcu118_meta) if vcu118_meta else {}
            linux_profile = zvvm.Profile.from_env(
                switches or os.environ, linux_vector, expected_linux_vlen or 256
            )
        except ValueError as error:
            parser.error(str(error))

    def verify_linux_dtb(path: Path) -> None:
        """Check a root's DTB against the hardware configuration in use."""
        assert linux_profile is not None
        verify_dtb_vector_config(
            path.read_bytes(),
            expected_vector=linux_vector,
            expected_vlen=expected_linux_vlen,
            source=f"linux_dtb ({path})",
            matrix=linux_profile,
            zvvm_policy=zvvm.publication_policy(os.environ),
        )

    record = baseline = None
    records: dict[str, cm.Record] = {}
    match_baseline_program = False
    if variants:
        if _loader_extra_has_option(
            args.loader_extra, ("--ddr", "--debug", "--skip-build", "--build-only")
        ):
            parser.error(
                "Remove the loader override for the CoreMark build and memory layout or pass --skip-coremark"
            )
        for key in (
            "APP_TUNE_FLAGS",
            "COREMARK_EXTRA_CFLAGS",
            "COREMARK_EXTRA_LDFLAGS",
            "COREMARK_MEM_METHOD",
            "COREMARK_MEM_LOCATION",
            "COREMARK_SOURCE_ORDER",
            "COREMARK_PGO",
            "COREMARK_PLAIN",
            "COREMARK_COMPRESSED",
            "COREMARK_SEED_SET",
            "COREMARK_DDR_STACK",
            "COREMARK_SV39",
            "MEM_CONFIG",
            "OPT_LEVEL",
            "UNROLL_LOOPS",
        ):
            if key in os.environ:
                parser.error(
                    f"unset {key} to run the standard CoreMark variants or pass --skip-coremark"
                )
        try:
            baseline = cm.Record.read(args.coremark_baseline or args.repo / cm.BASELINE)
            if repeat_coremark and len(linux_runs) > 1:
                if args.linux_system:
                    parser.error("a full CoreMark record requires one --linux-system")
                linux_runs = [
                    run for run in linux_runs if run.name == baseline.linux_system
                ]
            if (
                args.coremark_baseline
                and linux_variants
                and not any(
                    (run.name or "debian") == baseline.linux_system
                    for run in linux_runs
                )
            ):
                parser.error("CoreMark baseline names a different Linux system")
            has_rvy = bool(args.rvy_hybrid) or (
                bool(vcu118_meta["rvy"])
                if vcu118_meta is not None and "rvy" in vcu118_meta
                else os.environ.get("FROST_PURECAP", "").strip() == "1"
            )
            hz, _ = board_clock_freq(
                board, vector=args.vector, rvy_hybrid=args.rvy_hybrid, rvy=has_rvy
            )
            vector = board == "x3" or vcu118_vector
            ddr_mhz = cm.ddr_clock_mhz(board)
            coremark_iterations(board, hz)
            if args.coremark_baseline and (
                (baseline.board, baseline.vector) != (board, vector)
                or (
                    any(not v.startswith("bram-") for v in variants)
                    and not baseline.same_clocks(hz / 1e6, ddr_mhz)
                )
            ):
                parser.error("CoreMark baseline does not match this board or clock")
            commit = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=args.repo,
                text=True,
                capture_output=True,
                check=True,
                timeout=10,
            ).stdout.strip()
            record = cm.Record(
                commit,
                board,
                vector,
                hz / 1e6,
                ddr_mhz,
                repetitions={} if repeat_coremark else None,
                image_sha256=args.coremark_image_sha256 if repeat_coremark else None,
                linux_system=(linux_runs[0].name or "debian")
                if linux_runs
                else "debian",
            )
            records[record.linux_system] = record
            for run in linux_runs[1:]:
                assert run.name is not None
                records[run.name] = replace(
                    record, linux_system=run.name, measurements=[]
                )
            match_baseline_program = (
                repeat_coremark
                and args.coremark_baseline is not None
                and baseline.commit == record.commit
                and record.same_clocks(baseline.cpu_mhz, baseline.ddr_mhz)
            )
        except (
            OSError,
            KeyError,
            ValueError,
            TypeError,
            subprocess.SubprocessError,
        ) as error:
            parser.error(
                f"CoreMark setup: {error}\nFix the configuration or pass --skip-coremark"
            )
        print(
            f"CoreMark checkout is at FROST revision {record.commit}. "
            f"The measured reference uses {baseline.commit}.",
            flush=True,
        )

    multi_linux = len(linux_runs) > 1
    if multi_linux and args.linux_dtb is not None:
        parser.error("configure each system's DTB separately for multiple Linux roots")
    jobs = schedule_linux(selected, linux_runs, linux_variants, record=repeat_coremark)
    labels = []
    for stage, number, run in jobs:
        label = f"{stage}-{run.name}" if multi_linux and run and run.name else stage
        labels.append(f"{label}-round-{number}" if number is not None else label)

    # The debug and ECC stages use JTAG only; the UART check matters to the rest.
    uses_uart = any(stage not in (DEBUG_STAGE, ECC_STAGE) for stage in selected)
    holders = serial_holders(serial) if uses_uart else []
    if holders:
        print(
            f"ERROR: {serial} is already open in another process, which would "
            "steal chunks of the UART capture:",
            file=sys.stderr,
        )
        for holder in holders:
            print(f"  {holder}", file=sys.stderr)
        print("Close it (or pass another --serial) and re-run.", file=sys.stderr)
        return 1

    for linux_run in linux_runs:
        if not prepare_linux_run(
            linux_run,
            args,
            linux_vector,
            keep_going=args.keep_going or multi_linux,
            variants=linux_variants,
            baseline=baseline,
            repeat_coremark=repeat_coremark,
            check_dtb=verify_linux_dtb if multi_linux else None,
        ):
            return 1

    results: list[dict[str, Any]] = []
    serial_fd: int | None = None
    stages_finished = False
    last_linux = None
    try:
        for index, (stage_name, round_number, linux_run) in enumerate(jobs, start=1):
            label = labels[index - 1]
            system = linux_run.name if linux_run else None
            if system != last_linux:
                print(f"{LINUX_SYSTEM_MARKER} {system or 'none'}", flush=True)
                last_linux = system
            print(
                f"\n===== {board} {label} [{index}/{len(jobs)}] =====",
                flush=True,
            )
            if stage_name == LINUX_STAGE and linux_run:
                linux_run.error = linux_run.setup_error
            if stage_name == LINUX_STAGE and linux_run and linux_run.error is not None:
                result = {
                    "stage": LINUX_STAGE,
                    "status": ENV_FAIL_STATUS,
                    "elapsed": 0.0,
                    "note": linux_run.error,
                }
            elif stage_name.startswith("coremark-"):
                assert record is not None and baseline is not None
                if serial_fd is None and (linux_run is None or linux_run.ready):
                    serial_fd = configure_serial(serial)
                variant = stage_name.removeprefix("coremark-")
                if linux_run and variant in linux_run.skipped:
                    result = dict(
                        stage=stage_name,
                        status=SKIP_STATUS,
                        elapsed=0.0,
                        note=linux_run.skipped[variant],
                    )
                else:
                    program = None
                    variant_record = record
                    if linux_run:
                        program = (
                            linux_run.programs.get(variant)
                            if linux_run.ready
                            else linux_run.error
                        )
                        variant_record = records[system or "debian"]
                    result = run_coremark_variant(
                        args.repo,
                        serial_fd if serial_fd is not None else -1,
                        variant,
                        timeout,
                        target,
                        args.loader_extra,
                        args.vector,
                        program,
                        variant_record,
                        baseline,
                        args.score_tolerance,
                        args.keep_going,
                        round_number=round_number,
                        match_baseline_program=match_baseline_program,
                    )
                    if linux_run:
                        if result.get("timed_out"):
                            linux_run.ready = False
                            linux_run.error = "Linux console timed out"
                        elif result.get("env_error") is not None:
                            linux_run.ready = False
                            linux_run.error = str(result["env_error"])
            elif stage_name == ECC_STAGE:
                check_walk = index > 1 and jobs[index - 2][0] == WALK_STAGE
                result = run_ecc_stage(
                    args.repo, board, target, ECC_STAGE_TIMEOUT_S, check_walk=check_walk
                )
            elif stage_name == DEBUG_STAGE:
                result = run_debug_stage(args.repo, board)
            elif stage_name == SWEEP_STAGE:
                # Release the UART before the sweep requests exclusive access.
                if serial_fd is not None:
                    os.close(serial_fd)
                    serial_fd = None
                sweep_loader_extra = list(args.loader_extra)
                sweep_kwargs: dict[str, Any] = {}
                if board == "vcu118" and args.vector is not None:
                    sweep_loader_extra.append(
                        "--vector" if args.vector else "--no-vector"
                    )
                    sweep_kwargs["vector"] = args.vector
                result = run_sweep_stage(
                    args.repo,
                    board,
                    serial,
                    target,
                    timeout,
                    sweep_loader_extra,
                    args.score_tolerance
                    if args.score_tolerance is not None
                    else DEFAULT_SCORE_TOLERANCE_PCT,
                    **sweep_kwargs,
                )
            else:
                if serial_fd is None:
                    serial_fd = configure_serial(serial)
                loader_env = None
                if stage_name == LINUX_STAGE:
                    _linux_console_scanner.reset()
                    assert linux_run is not None and linux_run.root is not None
                    linux_root = linux_run.root
                    isa_expect = args.linux_isa_expect
                    if isa_expect is None:
                        isa_expect = default_linux_isa_expect(
                            board, vector=vcu118_vector, vlen=args.vlen
                        )
                    assert linux_profile is not None
                    if linux_root.dtb is not None and not multi_linux:
                        try:
                            verify_linux_dtb(linux_root.dtb)
                        except (OSError, ValueError) as error:
                            parser.error(str(error))
                    stage = linux_stage(
                        linux_root,
                        net_repeat,
                        net_poke_s,
                        driver_version=(
                            (linux_root.net10g_version if system else None)
                            or source_driver_version(args.repo)
                        ),
                        memerr_version=(
                            linux_root.memerr_version
                            or memerr_source_version(args.repo)
                        )
                        if system
                        else None,
                        board=board,
                        isa_expect=isa_expect,
                        isa_zvvm_mask=linux_profile.mask,
                        isa_zvvm_state=linux_profile.has_state,
                        isa_vlenb=resolve_isa_vlenb(
                            args.repo,
                            board,
                            linux_root.dtb,
                            vector=vcu118_vector,
                            vlen=args.vlen,
                        ),
                    )
                    stage_timeout = (
                        args.linux_timeout
                        if args.linux_timeout is not None
                        else LINUX_NAMED_TIMEOUTS.get(
                            system or "", DEFAULT_LINUX_TIMEOUT
                        )
                    )
                    if linux_root.dtb is not None:
                        print(
                            "[hw_regression] Using the boot arguments in the "
                            "supplied DTB.",
                            flush=True,
                        )
                    loader_env = linux_loader_env(linux_root)
                else:
                    stage_kwargs: dict[str, Any] = (
                        {"vector": args.vector}
                        if board == "vcu118" and args.vector is not None
                        else {}
                    )
                    stage = build_stage(
                        stage_name,
                        board,
                        **stage_kwargs,
                    )
                    stage_timeout = timeout
                    if board == "vcu118" and stage_name == "bootrom":
                        stage_timeout = max(timeout, BOOTROM_TIMEOUT_S)
                result = run_uart_stage(
                    args.repo,
                    serial_fd,
                    board,
                    stage,
                    stage_timeout,
                    stage_loader_extra(
                        stage_name,
                        args.loader_extra,
                        vlen=args.vlen,
                        vec_advertise=args.vec_advertise,
                        board=board,
                        vector=args.vector,
                    ),
                    target,
                    loader_env,
                )
            if stage_name == LINUX_STAGE:
                assert linux_run is not None
                linux_run.ready = result["status"] == "PASS"
            if round_number is not None or (multi_linux and system):
                result["stage"] = label
            results.append(result)

            note = f" -- {result['note']}" if result["note"] else ""
            print(
                f"\nRESULT {board} {result['stage']}: {result['status']} "
                f"time={result['elapsed']:.1f}s{note}",
                flush=True,
            )
            # A kernel failure can be the verdict of a run whose loader failed too.
            load_failed = result["status"] in ("LOAD_FAIL", "TIMEOUT") or result.get(
                "loader_failure"
            )
            if load_failed and result.get("loader_tail"):
                print("loader tail:", flush=True)
                print("\n".join(result["loader_tail"]), flush=True)

            if (
                result["status"] not in ("PASS", SKIP_STATUS)
                and not args.keep_going
                and not (
                    multi_linux
                    and linux_run
                    and jobs[index : index + 1]
                    and jobs[index][2] is not None
                )
            ):
                break
        stages_finished = True
    finally:
        if serial_fd is not None:
            os.close(serial_fd)
        if not stages_finished:
            for path, sample in coremark_outputs(args.coremark_json, records):
                if sample.measurements or sample.repetitions:
                    destination = sample.write(path, success=False)
                    print(f"CoreMark record: {destination}", flush=True)

    skipped = labels[len(results) :]
    bad = [r for r in results if r["status"] not in ("PASS", SKIP_STATUS)]
    not_run = [r for r in results if r["status"] == SKIP_STATUS]

    print(f"\nSUMMARY ({board})")
    name_width = max(len(r["stage"]) for r in results) if results else 12
    for r in results:
        note = f"  {r['note']}" if r["note"] else ""
        loader = f" loader_exit={r['loader_exit']}" if "loader_exit" in r else ""
        print(
            f"  {r['stage']:<{name_width}} {r['status']:>9} {r['elapsed']:>8.1f}s{loader}{note}"
        )
    if skipped:
        print(f"  skipped after failure: {', '.join(skipped)}")

    passed = len(results) - len(bad) - len(not_run)
    # A skipped stage is neither a pass nor a failure; all-skipped checked nothing.
    verdict = "PASS" if passed and not bad and not skipped else "FAIL"
    tail = f", {len(not_run)} skipped" if not_run else ""
    for path, sample in coremark_outputs(args.coremark_json, records):
        try:
            destination = sample.write(path, success=verdict == "PASS")
        except ValueError as error:
            print(f"ERROR: invalid CoreMark record: {error}", file=sys.stderr)
            verdict = "FAIL"
            tail += ", invalid CoreMark record"
            destination = sample.write(path, success=False)
        print(f"CoreMark record: {destination}")
        if sample.complete:
            print("\nCoreMark/MHz (performance)\n")
            print(sample.table(summary=True))
            print("\nIterations/s/MHz (both data sets)\n")
            print(sample.table())
    print(f"\nREGRESSION {verdict}: {passed}/{len(jobs)} stages passed{tail}")
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
