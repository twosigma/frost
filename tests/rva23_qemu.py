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

"""Stage, supervise and independently replay paired state receipts from one root."""

from __future__ import annotations

import argparse
import base64
import errno
import gzip
import hashlib
import json
import re
import secrets
import shutil
import struct
import subprocess
import time
import zlib
from pathlib import Path, PurePosixPath
from typing import Any

from rva23_linux import (
    FIXTURE,
    LOADERS,
    MATRIX,
    ROOT,
    _load_strict_json,
    _loads_strict_json,
    debian_kernel as kernel,
    digest,
)
from cocotb_tests.rva23_u_state import owner_bytes

EXPECTED_LOADER_SEQUENCE = (0, 1, 0, 0, 2, 0, 0)
FIXTURE_SYMBOLS = ("state_ready",)

QEMU = Path("/usr/local/bin/qemu-system-riscv64")
CELLS = ["-".join(cell) for cell in MATRIX]
IMAGE = ROOT / "linux/build-mmu/images"
BASE = "rv64,sv57=off,sv48=off,zicbom=false,zicboz=true,cboz_blocksize=64,ssnpm=true,h=false,sscofpmf=true,smcntrpmf=false,pmu-mask=0x7f8,"
LIMITS = {"on": 3600, "off": 300}
INIT = """#!/bin/sh
set -eu
export PATH=/bin:/sbin:/usr/bin:/usr/sbin LC_ALL=C
mount -t devtmpfs devtmpfs /dev || test -c /dev/null
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t tracefs tracefs /sys/kernel/tracing
mount -t tmpfs tmpfs /tmp
test "$(uname -r)" = 7.3.4+deb13-riscv64
cd /rva23
leg=
for arg in $(cat /proc/cmdline); do
    case "$arg" in frost_q1=on|frost_q1=off)
        test -z "$leg"
        leg=${arg#*=}
    esac
done
test -n "$leg"
export FROST_RVA23_MODE=qemu-$leg
echo "FDT $(sha256sum /sys/firmware/fdt)"
rc=0
./frost_rva23_launch --suite rva23_u_state --manifest ./build.json >/tmp/data || rc=$?
gzip -c /tmp/data | base64 | awk '{print "Q1", NR, $0} END {print "COUNT", NR}'
echo "END $(sha256sum /tmp/data)"
echo "exit=$rc"
poweroff -f
"""


def cpu(leg: str) -> str:
    """Use the same platform with only the V property varied."""
    return BASE + {"on": "v=true,vlen=256,elen=64", "off": "v=false"}[leg]


def command(leg: str) -> list[str]:
    """Construct the complete system emulator invocation."""
    return [
        str(QEMU),
        *"-m 256M -smp 1 -nographic -nic none -seed 1 -cpu".split(),
        cpu(leg),
        "-bios",
        "./fw_jump.bin",
        "-rtc",
        "base=2026-01-01T00:00:00,clock=vm",
        "-M",
        "virt",
        "-icount",
        "shift=0,align=off,sleep=off",
        "-initrd",
        "./initrd",
        "-kernel",
        "./Image-debian",
        "-append",
        f"earlycon console=ttyS0 rdinit=/rva23-init ipv6.disable=1 frost_q1={leg}",
    ]


def supervise(out: Path, leg: str) -> dict[str, Any]:
    """Retain the actual child status even after the independent wall deadline."""
    argv = command(leg)
    deadline = LIMITS[leg]
    start = time.time_ns()
    expired = False
    with (out / "console").open("wb") as stdout, (out / "stderr").open("wb") as stderr:
        child = subprocess.Popen(
            argv, cwd=out.parent, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr
        )
        try:
            child.wait(timeout=deadline)
        except subprocess.TimeoutExpired:
            expired = True
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
    rc = child.returncode
    return dict(
        argv=argv,
        start=start,
        end=time.time_ns(),
        timeout=expired,
        exit=rc if rc >= 0 else None,
        signal=-rc if rc < 0 else None,
    )


def canonical(obj: Any) -> bytes:
    """Stable encoding for metadata without an existing file."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def sha(b: bytes) -> str:
    """Hash a stream without adding a newline."""
    return hashlib.sha256(b).hexdigest()


def file_info(path: Path) -> dict[str, Any]:
    """Bind the size and exact bytes of each external input."""
    assert path.is_file() and path.stat().st_size, path
    return dict(path=str(path), size=path.stat().st_size, sha256=digest(path))


def bundle(manifest: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Require a closed artifact set and the canonical v2 dispatch encoding."""
    b = manifest.parent
    data = _load_strict_json(manifest)
    assert isinstance(data, dict), "manifest must be an object"
    assert data["libc"] in LOADERS
    expected = dict(
        version=2,
        suite="rva23_u_state",
        libc=data["libc"],
        launcher=digest(b / "frost_rva23_launch"),
        audit=digest(b / "audit.json"),
        fixture=digest(b / "libstatefixture.so"),
        cells={n: digest(b / n) for n in CELLS},
    )
    assert (
        manifest.read_bytes() == json.dumps(expected, separators=(",", ":")).encode()
    ), "manifest"
    audit = _load_strict_json(b / "audit.json")
    assert isinstance(audit, dict), "audit must be an object"
    assert (
        audit["suite"] == data["suite"]
        and audit["libc"] == data["libc"]
        and audit["version"] == 2
    )
    assert set(audit["artifacts"]) == set(CELLS)
    assert set(audit["objects"]) == {
        f"{cell}.{ext}.o" for cell in CELLS for ext in ("c", "S")
    }
    assert audit["launcher"]["sha256"] == data["launcher"]
    for name, path in audit["crt"].items():
        assert digest(Path(path)) == audit["crt_hashes"][name]
    for name, entry in (audit["objects"] | audit["artifacts"]).items():
        assert Path(name).name == name and entry["sha256"] == digest(b / name)
        if name in CELLS:
            assert entry["objects"] == [f"{name}.{ext}.o" for ext in ("c", "S")]
        else:
            assert digest(b / (name + ".d")) == entry["deps"]
    for key, value in audit["inputs"].items():
        assert digest(ROOT / key) == value, key
    for tool in audit["tools"].values():
        assert digest(Path(tool["path"])) == tool["sha256"] and tool["version"]
    return data, audit


def stage(manifest: Path, work: Path, root: Path, pair: str) -> dict[str, Any]:
    """Lock all boot inputs before either process can observe the archive."""
    data, audit = bundle(manifest)
    if data["libc"] == "musl":
        assert root == IMAGE / "rootfs-frost.cpio"
    version = subprocess.check_output([str(QEMU), "--version"], text=True, timeout=15)
    assert "11.1.2" in version
    kernel.fetch()
    config = kernel.kernel_image().with_name("config")
    packages = {}
    for pkg in (kernel.KERNEL_PACKAGE, kernel.KERNEL_BASE_PACKAGE):
        archive = kernel.download(pkg, kernel.cache_dir() / "dl")
        assert digest(archive) == pkg.sha256
        packages[pkg.filename] = pkg.sha256
    archive_data = root.read_bytes()
    files = {
        name.removeprefix("./"): (mode, body)
        for name, mode, body in kernel.cpio_members(archive_data)
    }
    assert not any(n.startswith("rva23") for n in files)
    assert "etc/os-release" in files
    inventory = {
        n: [m, sha(body), body.decode() if m & 0o170000 == 0o120000 else None]
        for n, (m, body) in files.items()
    }
    for lib, expected in audit["libraries"].items():
        assert any(v[1] == expected for v in inventory.values()), lib
    overlay = kernel.cpio_entry("rva23", 0o40755)
    overlay += kernel.cpio_entry("rva23-init", 0o100755, INIT.encode())
    overlay += kernel.cpio_entry("rva23/pair", 0o100444, pair.encode())
    for name in [
        manifest.name,
        "audit.json",
        "frost_rva23_launch",
        "libstatefixture.so",
        *CELLS,
    ]:
        overlay += kernel.cpio_entry(
            "rva23/" + name, 0o100755, (manifest.parent / name).read_bytes()
        )
    cfg = "boot/config-" + kernel.KERNEL_RELEASE
    if cfg in files:
        assert files[cfg][1] == config.read_bytes()
    else:
        if "boot" not in files:
            overlay += kernel.cpio_entry("boot", 0o40755)
        overlay += kernel.cpio_entry(cfg, 0o100444, config.read_bytes())
    overlay += kernel.cpio_entry(kernel.CPIO_TRAILER, 0)
    (work / "initrd").write_bytes(archive_data + overlay)
    (work / "inventory.json").write_bytes(canonical(inventory))
    firmware = IMAGE / "fw_jump.bin"
    shutil.copyfile(firmware, work / "fw_jump.bin")
    shutil.copyfile(kernel.kernel_image(), work / "Image-debian")
    sources = [
        manifest,
        root,
        firmware,
        kernel.kernel_image(),
        config,
        QEMU,
        ROOT / "linux/buildroot-external/configs/frost_rv64_defconfig",
        *[
            work / n
            for n in ("fw_jump.bin", "Image-debian", "initrd", "inventory.json")
        ],
    ]
    return dict(
        pair=pair,
        libc=data["libc"],
        cells=data["cells"],
        files=[file_info(p) for p in sources],
        packages=packages,
        release=kernel.KERNEL_RELEASE,
        version=version,
        cwd=str(work),
        emulator_source="731b5681e4bb18be313231579b8efd0296c5b015fa36dc533874b639ba838016",
        opensbi="cbf9f6734dd85a982c63e3cb5db7ffe09da839ca",
        buildroot="7fdeadb3b9f12f78e5fccca914d7fef47090ab9a",
        init=sha(INIT.encode()),
        overlay=sha(overlay),
    )


def extract(stdout: bytes) -> bytes:
    """Separate sequence-framed stdout from console noise and detect truncation."""
    lines = stdout.decode(errors="replace").splitlines()
    assert kernel.KERNEL_RELEASE in str(lines) and "OpenSBI" in str(lines)
    assert "reboot: Power down" in str(lines) and "Kernel panic" not in str(lines)
    assert [s for s in lines if s.startswith("exit=")] == ["exit=0"]
    assert (
        len(
            [
                s
                for s in lines
                if re.fullmatch(r"FDT [a-f0-9]{64}  /sys/firmware/fdt", s)
            ]
        )
        == 1
    )
    chunks = [s.split() for s in lines if s.startswith("Q1 ")]
    assert [int(c[1]) for c in chunks] == list(range(1, len(chunks) + 1))
    assert [s for s in lines if s.startswith("COUNT ")] == [f"COUNT {len(chunks)}"]
    raw = gzip.decompress(
        base64.b64decode("".join(c[2] for c in chunks), validate=True)
    )
    assert [s for s in lines if s.startswith("END ")] == [f"END {sha(raw)}  /tmp/data"]
    return raw


def frame(record: list[str], vlenb: int, *, matrix_state: bool = False) -> None:
    """Validate the native siginfo prefix, descriptor and bounded V data span."""
    n, sender, sp, ra, pc, lo, hi, orig = map(int, record[1:9])
    buf, trash, got = map(bytes.fromhex, record[9:])
    vector_bytes = 32 * vlenb
    assert len(buf) == 1152 + vector_bytes and sp % 16 == 0 and ra and lo <= pc < hi
    assert struct.unpack_from("<iii", buf) == (10, 0, 0) and struct.unpack_from(
        "<i", buf, 16
    ) == (sender,)
    mc = 128 + 176
    assert struct.unpack_from("<Q", buf, mc) == (pc,)
    assert struct.unpack_from("<Q", buf, mc + 16) == (orig - 112,)
    h = mc + 776
    end = h + 56 + vector_bytes
    assert struct.unpack_from("<3I", buf, h - 4) == (0, 0x53465457, end - h)
    assert (
        struct.unpack_from("<Q", buf, h + 48) == (sp + h + 56,)
        and (sp + h + 56) % 16 == 0
    )
    assert buf[end : end + 8] == bytes(8)
    expected = owner_bytes(n // 2, vlenb, matrix_state=matrix_state)
    assert (
        got == expected
        and buf[h + 56 : end] == expected[304:]
        and buf[h + 8 : h + 48] == expected[8:48]
    )
    assert (
        buf[mc + 256 : mc + 512] == expected[48:304]
        and buf[mc + 512 : mc + 516] == expected[:4]
    )
    assert trash[304:] == b"\xff" * vector_bytes
    assert trash[48 + 17 * 8 : 48 + 18 * 8] == bytes(8)


def cell(
    row: dict[str, Any],
    entry: dict[str, Any],
    libraries: set[str],
    timebase: int = 10000000,
    vlenb: int = 32,
    *,
    matrix_state: bool = False,
) -> None:
    """Require a live mapping and exact PC, result, process and trace evidence.

    ``timebase`` is the rate of the guest's time CSR, 10 MHz on ``virt``.
    ``vlenb`` is the expected number of bytes in a vector register.
    """
    pid = row["pid"]
    assert row["status"] == row["signal"] == row["errno"] == row["timeout"] == 0
    assert (
        row["start"] <= row["release"] <= row["end"]
        and row["exe"] == entry["sha256"] == row["elf"]
    )
    maps = bytes.fromhex(row["maps"]).decode()
    assert {x[1] for x in row["libraries"]} == (
        libraries if row["cell"].endswith("-pie") else set()
    ), "mapped DSO"
    payload = bytes.fromhex(row["payload"])
    assert len(payload) == row["bytes"]
    lines = payload.decode().splitlines()
    pre, p, hwcap, control, site = lines[0].split()
    assert pre == "pre" and int(p) == pid
    (mapping,) = [
        line.split()
        for line in maps.splitlines()
        if " r-x" in line and line.endswith("/" + row["cell"])
    ]
    base = int(mapping[0].split("-")[0], 16)
    bias = base - int(mapping[2], 16) if row["cell"].endswith("-pie") else 0
    assert int(site) == entry["first"] + bias and base <= int(site) < int(
        mapping[0].split("-")[1], 16
    )
    first, *fields = lines[1].split()
    assert first == "first" and int(fields[-2]) == 0x00807557
    vl, observed_vlenb, second, sig, code, pc, addr = map(int, fields[:7])
    positive = row["stage"] not in ("off", "policy")
    assert bool(int(hwcap) & (1 << 21)) == positive
    ticks = row["ticks"]
    assert len(ticks) == 8 and ticks[0] > 0 and ticks[4] > ticks[0]
    if not positive:
        assert ticks[1:4] == ticks[5:] == [0, 0, 0]
        assert (vl, observed_vlenb, second, sig, code, pc, addr) == (
            0,
            0,
            0,
            4,
            1,
            int(site),
            int(site),
        )
        assert len(lines) == 2 and fields[-1] == "a5" * 1024
        if row["stage"] == "policy":
            assert int(control) & 3 == 1
        return
    assert int(control) & 3 == 2 and (vl, observed_vlenb, second, sig, code) == (
        vlenb // 2,
        vlenb,
        min(7, vlenb // 4),
        0,
        0,
    )
    assert fields[-1] == "00" * (32 * vlenb)
    assert ticks[4] < ticks[5] and all(a <= b for a, b in zip(ticks, ticks[1:])), (
        "first-use order"
    )
    assert row["release"] - row["start"] <= 180000 and row["end"] - row["release"] <= (
        180000 if row["stage"] == "active" else 25000
    )
    assert ticks[-1] - ticks[2] <= 25 * timebase, "first-use timeout"
    if row["stage"] in ("default", "inherit"):
        assert row["previous"] == (26 if row["stage"] == "inherit" else 2)
    else:
        assert not row["previous"]
    trace = bytes.fromhex(row["trace"]).decode()
    counts = re.search(r"entries-in-buffer/entries-written:\s*(\d+)/(\d+)", trace)
    assert counts and counts[1] == counts[2] and "LOST" not in trace, "trace loss"
    low, ns, high = row["mono"]
    assert ticks[0] < low <= high <= ticks[1] and ns > 0, "trace clock"

    # Convert ticks to nanoseconds. Ftrace prints microseconds.
    def within(match: re.Match[str], start: int, end: int) -> bool:
        value = int(match[1]) * 10**9 + int(match[2].ljust(9, "0"))
        return (
            ns + (start - high) * 10**9 // timebase - 1000
            <= value
            <= ns + (end - low) * 10**9 // timebase + 1000
        )

    timestamp = r"(\d+)\.(\d+):"
    hits = list(
        re.finditer(rf"-{pid}\s+.*?{timestamp}.*riscv_v_first_use_handler", trace)
    )
    assert len(hits) == 1 and within(hits[0], ticks[4], ticks[5]), "first use"
    if row["stage"] != "active":
        assert len(lines) == 2
        assert int(control) == (26 if row["stage"] == "inherit" else 2)
        return
    for idx, line in enumerate(lines[136:138]):
        op, store, raw, transformed, fault_addr, saved = line.split()
        assert (
            op == "fault"
            and int(store) == idx
            and int(saved) == entry["faults"][idx] + bias
        )
        assert int(raw) >> 63 == 1 and raw == transformed == fault_addr
    assert len(lines) == 142 and lines[-4:] == [
        "pipe 0 -1 74",
        "pipe 1 8 74",
        "shared locked fork private",
        "complete",
    ]
    owners: dict[int, str] = {}
    cursor = 0
    for i, line in enumerate(lines[2:130]):
        label, n, j, who, epoch, start, end, private, data = line.split()
        assert label == "owner" and int(n) == int(epoch) == i // 2 + 1
        owner = (i // 2 + i % 2) % 3
        assert int(j) == owner and int(private) == 0x1122334400000050 + owner
        assert owners.setdefault(owner, who) == who and int(start) < int(end)
        expected = bytearray(owner_bytes(owner, vlenb, matrix_state=matrix_state))
        for k in range(32):
            expected[48 + 8 * k + 3] |= int(n)
        expected[304:] = bytes((v + int(n)) & 255 for v in expected[304:])
        assert bytes.fromhex(data) == expected
        if not i % 2:
            current = who
            before, after = int(start), int(end)
        else:
            assert before < int(start) < after
            for pattern in (
                rf"-{current}\s+.*?{timestamp}.*riscv_timer_interrupt",
                rf"{timestamp}.*prev_pid={current} .*prev_state=R",
                rf"next_pid={who}\b",
                rf"{timestamp}.*next_pid={current}\b",
            ):
                match = next(
                    (
                        event
                        for event in re.finditer(pattern, trace[cursor:])
                        if not event.groups() or within(event, before, after)
                    ),
                    None,
                )
                assert match, f"handoff {n} {pattern}"
                cursor += match.end()
            assert not any(
                within(m, before, after)
                for m in re.finditer(
                    rf"-{current}\s+.*?{timestamp}.*(?:sys_enter:|syscall_enter:)",
                    trace,
                )
            ), f"owner syscall {n}"
    assert len(set(owners.values())) == 3
    for index, line in enumerate(lines[130:136]):
        assert line.startswith(f"signal {index} ")
        tokens = line.split()
        assert (int(tokens[6]), int(tokens[7])) == (
            entry["fp_wait"] + bias,
            entry["fp_end"] + bias,
        )
        assert any(
            int(lo, 16) <= int(tokens[4]) < int(hi, 16)
            for lo, hi in re.findall(
                r"(?m)^([a-f0-9]+)-([a-f0-9]+) r-x.*\[vdso\]$", maps
            )
        ), "trampoline"
        frame(tokens, vlenb, matrix_state=matrix_state)


def _is_int(value: Any) -> bool:
    """Accept plain integers only, rejecting booleans."""
    return type(value) is int


def expected_loader_diagnostic(cell: str, libc: str, soname: str = FIXTURE) -> str:
    """Return the C-locale primary loader message for a missing direct dependency."""
    if libc == "musl":
        return (
            f"Error loading shared library {soname}: "
            f"No such file or directory (needed by /{cell})"
        )
    if libc == "glibc":
        return (
            f"/{cell}: error while loading shared libraries: {soname}: "
            "cannot open shared object file: No such file or directory"
        )
    raise AssertionError(f"unsupported libc {libc!r}")


def _decode_loader_message(message: Any) -> str:
    """Decode bounded lowercase-or-uppercase hex loader stderr as UTF-8."""
    assert isinstance(message, str), "loader diagnostic encoding"
    try:
        raw = bytes.fromhex(message)
    except ValueError as exc:
        raise AssertionError("loader diagnostic hex") from exc
    assert raw.hex() == message.lower(), "loader diagnostic hex"
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AssertionError("loader diagnostic encoding") from exc


def _parse_proc_maps(maps: str) -> list[tuple[str, str]]:
    """Validate the map rows and return permissions and paths for file mappings."""
    entries: list[tuple[str, str]] = []
    for line in maps.splitlines():
        if not line:
            continue
        parts = line.split(None, 5)
        assert len(parts) >= 5, "malformed maps line"
        addresses, perms, offset, device, inode = parts[:5]
        span = re.fullmatch(r"([0-9a-f]+)-([0-9a-f]+)", addresses)
        assert span and int(span[1], 16) < int(span[2], 16), "malformed maps addresses"
        assert re.fullmatch(r"[r-][w-][x-][ps]", perms), "malformed maps permissions"
        assert re.fullmatch(r"[0-9a-f]+", offset), "malformed maps offset"
        assert re.fullmatch(r"[0-9a-f]+:[0-9a-f]+", device), "malformed maps device"
        assert re.fullmatch(r"[0-9]+", inode), "malformed maps inode"
        if len(parts) == 6 and parts[5].startswith("/"):
            entries.append((perms, parts[5]))
    return entries


def verify_loader_attempts(
    cell: str,
    libc: str,
    attempts: Any,
    *,
    soname: str = FIXTURE,
    fixture_symbols: tuple[str, ...] = FIXTURE_SYMBOLS,
    observations: Any = None,
    expected_root: str | None = None,
    expected_exes: dict[int, tuple[str, str]] | None = None,
    expected_libraries: set[str] | None = None,
    expected_root_files: dict[str, str] | None = None,
) -> None:
    """Discriminate missing-interpreter ENOENT from missing-DSO loader failure."""
    assert isinstance(attempts, list), "loader attempts"
    assert len(attempts) == len(EXPECTED_LOADER_SEQUENCE), "loader attempt count"
    for entry in attempts:
        assert isinstance(entry, (list, tuple)) and len(entry) == 7, "loader entry"
        assert _is_int(entry[0]), "loader attempt kind"
    assert [a[0] for a in attempts] == list(EXPECTED_LOADER_SEQUENCE), (
        "loader attempt order"
    )
    if observations is not None:
        assert isinstance(observations, list) and len(observations) == len(attempts), (
            "loader observations"
        )
    primary = expected_loader_diagnostic(cell, libc, soname)
    sym_alt = "|".join(re.escape(sym) for sym in fixture_symbols)
    secondary = (
        re.compile(
            rf"Error relocating /{re.escape(cell)}: (?:{sym_alt}): symbol not found"
        )
        if fixture_symbols
        else None
    )
    expected_lib_map = (
        {
            f"{expected_root}{rel}": sha
            for rel, sha in expected_root_files.items()
            if rel.startswith("/lib/")
        }
        if expected_root and expected_root_files is not None
        else None
    )
    for idx, (kind, pid, status, count, why, events, message) in enumerate(attempts):
        assert all(_is_int(v) for v in (pid, status, count, why, events)), (
            "loader attempt fields"
        )
        assert pid > 0, "loader pid"
        obs = observations[idx] if observations is not None else None
        if kind == 0:
            assert status == 0, f"working control status={status}"
            assert (count, why, events) == (0, 0, 1), "working control exec"
            assert _decode_loader_message(message) == "", "unexpected loader diagnostic"
            if observations is not None:
                assert isinstance(obs, dict) and set(obs) == {
                    "maps",
                    "libraries",
                    "exe",
                }, "working control observation"
                assert (
                    expected_root and expected_exes and expected_libraries is not None
                )
                bin_name, bin_sha = expected_exes[idx]
                assert obs["exe"] == bin_sha, "working control exe digest"
                maps = _decode_loader_message(obs["maps"])
                map_entries = _parse_proc_maps(maps)
                exec_paths = {path for perms, path in map_entries if "x" in perms}
                exe_path = f"{expected_root}/{bin_name}"
                assert exe_path in exec_paths, "working control executable map"
                exec_dso_paths = {
                    path for path in exec_paths if ".so" in PurePosixPath(path).name
                }
                libs = obs["libraries"]
                assert isinstance(libs, list), "working control libraries"
                if idx in (2, 5):
                    assert libs == [], "static twin mapped libraries"
                    assert not exec_dso_paths, "static twin executable DSO mapping"
                else:
                    reported_by_path: dict[str, str] = {}
                    for item in libs:
                        assert isinstance(item, (list, tuple)) and len(item) == 2, (
                            "working control library entry"
                        )
                        lib_path = _decode_loader_message(item[0])
                        lib_sha = item[1]
                        assert isinstance(lib_sha, str), (
                            "working control library digest"
                        )
                        assert lib_path.startswith(expected_root + "/"), (
                            "library resolved outside private root"
                        )
                        assert lib_path in exec_paths, (
                            "working control library not executable in maps"
                        )
                        if lib_path in reported_by_path:
                            assert reported_by_path[lib_path] == lib_sha, (
                                "working control library path-digest mismatch"
                            )
                        reported_by_path[lib_path] = lib_sha
                    assert set(reported_by_path) == exec_dso_paths, (
                        "working control executable DSO map inventory mismatch"
                    )
                    if expected_lib_map is not None:
                        assert reported_by_path == expected_lib_map, (
                            "working control library path-digest mismatch"
                        )
                    assert set(reported_by_path.values()) == expected_libraries, (
                        "working control library identity"
                    )
            continue
        if observations is not None:
            assert obs is None, "negative loader control reached main"
        if kind == 1:
            assert status == 127 << 8, f"missing interpreter status={status}"
            assert (count, why, events) == (4, errno.ENOENT, 0), (
                f"missing interpreter exec count={count} why={why} events={events}"
            )
            assert _decode_loader_message(message) == "", (
                "unexpected missing-interpreter loader diagnostic"
            )
            continue
        # Missing direct DT_NEEDED fixture DSO: execve succeeds (EOF + exec witness)
        # and the dynamic linker exits normally with 127 and C-locale ENOENT stderr.
        if count == 8:
            raise AssertionError(
                f"missing DSO received pre-exec error packet errno={why}"
            )
        if count == 4:
            raise AssertionError(
                f"missing DSO received execve error packet errno={why}"
            )
        assert count == 0 and why == 0, (
            f"missing DSO requires EOF on exec-error pipe (count={count} why={why})"
        )
        assert status == 127 << 8, (
            f"missing DSO requires normal exit 127 (status={status})"
        )
        assert events == 1, (
            f"missing DSO requires one same-PID exec witness (events={events})"
        )
        msg = _decode_loader_message(message)
        assert msg.endswith("\n"), "loader diagnostic truncated"
        lines = msg[:-1].split("\n")
        assert lines and lines[0] == primary, "loader diagnostic mismatch"
        if libc == "glibc":
            assert len(lines) == 1, "unexpected extra glibc loader diagnostic"
        else:
            for extra in lines[1:]:
                assert secondary is not None and secondary.fullmatch(extra), (
                    "unexpected secondary musl loader diagnostic"
                )


def verify_loader_record(
    record: dict[str, Any], data: dict[str, Any], audit: dict[str, Any]
) -> None:
    """Bind private-root staged files and working-control live maps to the bundle."""
    cell = record["cell"]
    libc = data["libc"]
    twin = cell.removesuffix("-pie") + "-static"
    root_path = _decode_loader_message(record["root"])
    assert re.fullmatch(r"/tmp/rva23-[0-9]+", root_path), "private root path"
    expected_root_files: dict[str, str] = {
        LOADERS[libc]: audit["libraries"][LOADERS[libc]],
        f"/lib/{FIXTURE}": data["fixture"],
    }
    if libc == "glibc":
        expected_root_files["/lib/libc.so.6"] = audit["libraries"]["libc.so.6"]
    expected_root_files[f"/{cell}"] = audit["artifacts"][cell]["sha256"]
    expected_root_files[f"/{twin}"] = audit["artifacts"][twin]["sha256"]
    root_files = record["root_files"]
    assert isinstance(root_files, list), "private root files"
    actual_root_files: dict[str, str] = {}
    for entry in root_files:
        assert isinstance(entry, (list, tuple)) and len(entry) == 2, "root file entry"
        rel_path = _decode_loader_message(entry[0])
        sha256 = entry[1]
        assert isinstance(sha256, str) and rel_path not in actual_root_files, (
            "duplicate private root file"
        )
        actual_root_files[rel_path] = sha256
    assert actual_root_files == expected_root_files, "private root file identity"
    checks = record["checks"]
    assert isinstance(checks, list) and len(checks) == len(EXPECTED_LOADER_SEQUENCE), (
        "loader checks"
    )
    attempts = []
    observations = []
    for item in checks:
        assert isinstance(item, dict) and set(item) == {
            "kind",
            "pid",
            "obs",
            "attempt",
        }, "loader check entry"
        attempt = item["attempt"]
        assert (
            isinstance(attempt, (list, tuple))
            and len(attempt) == 7
            and _is_int(item["kind"])
            and _is_int(item["pid"])
            and item["kind"] == attempt[0]
            and item["pid"] == attempt[1]
        ), "loader check identity"
        attempts.append(attempt)
        observations.append(item["obs"])
    pie_exe = (cell, audit["artifacts"][cell]["sha256"])
    twin_exe = (twin, audit["artifacts"][twin]["sha256"])
    expected_exes = {0: pie_exe, 2: twin_exe, 3: pie_exe, 5: twin_exe, 6: pie_exe}
    expected_libs = set(audit["libraries"].values()) | {data["fixture"]}
    verify_loader_attempts(
        cell,
        libc,
        attempts,
        observations=observations,
        expected_root=root_path,
        expected_exes=expected_exes,
        expected_libraries=expected_libs,
        expected_root_files=expected_root_files,
    )


def transcript(
    raw: bytes, manifest: Path, lock: dict[str, Any], *, matrix_state: bool = False
) -> None:
    """Require exactly one discovery, ordered matrix and terminal per boot.

    A ``deployed`` lock is one hardware boot with V enabled. Its V-off evidence
    is the per-process policy cell, so it has no ``disabled`` row and takes the
    timebase from its own discovery record.
    """
    data, audit = bundle(manifest)
    raw_lines = raw.splitlines()
    assert raw_lines, "no records"
    rows = [
        _loads_strict_json(s.decode("utf-8"), f"state[{n}]")
        for n, s in enumerate(raw_lines)
    ]
    assert all(isinstance(r, dict) for r in rows), "state record must be an object"
    for n, r in enumerate(rows):
        assert (r["seq"], r["manifest"], r["mode"], r["run"]) == (
            n,
            digest(manifest),
            lock["mode"],
            lock["run"],
        )
    assert (
        rows[0]["stage"] == "discovery"
        and rows[-1]["stage"] == "terminal"
        and not rows[-1]["failed"]
    )
    d = rows[0]["platform"]
    assert d["version"] == 2 and d["manifest"] == digest(manifest)
    deployed = lock["mode"] == "deployed"
    timebase = 10000000
    if deployed:
        timebase = int.from_bytes(bytes.fromhex(d["timebase"]), "big")
        assert len(bytes.fromhex(d["timebase"])) == 4 and 10**6 <= timebase <= 10**9, (
            "timebase"
        )
        assert all(r["stage"] != "disabled" for r in rows), "emulator-only row"
        assert d["hwcap"] & (1 << 21), "launcher HWCAP"
        assert (
            isinstance(d.get("root"), str)
            and re.fullmatch(r"(?:[0-9a-fA-F]{2})+", d["root"])
            and isinstance(d.get("firmware"), str)
            and re.fullmatch(r"(?:[0-9a-fA-F]{2})+", d["firmware"])
            and d["vector_control"] >= 0
        ), "provenance"
    else:
        assert bytes.fromhex(d["timebase"]) == timebase.to_bytes(4, "big")
    assert d["hart"] == 0 and d["online"] == 1 and d["launcher"] == data["launcher"]
    assert bytes.fromhex(d["kernel"]).decode() == kernel.KERNEL_RELEASE
    assert (
        d["all"]["pairs"] == d["pinned"]["pairs"]
        and d["pinned"]["bytes"] == d["mask_bytes"] > 0
    )
    assert d["all"]["bytes"] == 0 and all(
        d[k]["rc"] == d[k]["errno"] == 0 for k in ("all", "pinned")
    )
    pairs = d["all"]["pairs"]
    on = deployed or lock["mode"] == "qemu-on"
    assert (
        pairs[8] == [-1, 0]
        and pairs[0][1] & 1
        and pairs[1][1] & (1 << 49)
        and bool(pairs[1][1] & 4) == on
    )
    assert [p[0] for p in pairs[:2]] == [3, 4] and len(pairs) == 12
    assert all(
        p[0] in (-1, k)
        for k, p in zip((16, 6, 12, 15, 9, 10, -1, 0, 1, 2), pairs[2:], strict=True)
    )
    if on:
        assert bytes.fromhex(d["vector_policy"]).strip() == b"1"
    extensions = bytes.fromhex(d["extensions"]).decode().split("\0")
    assert ("v" in extensions) == on
    vlenb = 32
    if deployed:
        # The deployed trees list all minima through the hardware length.
        lengths = [
            int(ext[3:-1]) for ext in extensions if re.fullmatch(r"zvl[0-9]+b", ext)
        ]
        vlen = max(lengths, default=256)
        assert vlen in (128, 256, 512), f"state profile VLEN {vlen}"
        vlenb = vlen // 8
    assert {"CONFIG_RISCV_ISA_V=y", "CONFIG_RISCV_ISA_SUPM=y"} <= set(d["config"])
    if on:
        assert bytes.fromhex(d["tag_policy"]).strip() == b"0"
    if on and not deployed:
        denied = rows.pop(1)
        assert (
            denied["stage"],
            denied["rc"],
            denied["errno"],
            denied["mode_after"],
        ) == ("disabled", -1, 22, 0)
    loaders = rows[-5:-1]
    assert [(r["stage"], r["cell"]) for r in loaders] == [
        ("loader", name) for name in CELLS[1::2]
    ]
    for r in loaders:
        verify_loader_record(r, data, audit)
    rows = rows[:-5] + rows[-1:]
    stages = ["active", "policy", "fresh", "default", "inherit"] if on else ["off"]
    assert [(r["cell"], r["stage"]) for r in rows[1:-1]] == [
        (c, s) for c in CELLS for s in stages
    ]
    assert len({r["pid"] for r in rows[1:-1]}) == len(rows) - 2, "reused process"
    for r in rows[1:-1]:
        cell(
            r,
            audit["artifacts"][r["cell"]],
            set(audit["libraries"].values()) | {data["fixture"]},
            timebase,
            vlenb,
            matrix_state=matrix_state and vlenb in (16, 32),
        )


def verify_single_boot(
    manifest: Path,
    records: Path,
    nonce: str | None = None,
    *,
    matrix_state: bool = True,
) -> dict[str, Any]:
    """Check one hardware boot, whose V-off control is the per-process policy cell.

    ``nonce`` is the 32 hex digits of the bundle's ``pair`` file, which the
    launcher stamps into the run of every record.
    """
    raw = records.read_bytes()
    lines = raw.splitlines()
    assert lines, "no records"
    first = _loads_strict_json(lines[0].decode("utf-8"), f"{records}:1")
    assert isinstance(first, dict), "state discovery record must be an object"
    run = first["run"]
    assert re.fullmatch("[0-9a-f]{32}-deployed", run), "run"
    assert nonce is None or run == nonce + "-deployed", "nonce"
    transcript(raw, manifest, dict(mode="deployed", run=run), matrix_state=matrix_state)
    return dict(suite="rva23_u_state", run=run, records=len(lines))


def verify_pair(manifest: Path, records: Path) -> None:
    """Reopen the common artifacts and both legs before assigning credit."""
    work = records.parent.parent
    assert records in [work / leg / "run.jsonl" for leg in LIMITS]
    shared = None
    for leg, limit in LIMITS.items():
        out = work / leg
        lock = _load_strict_json(out / "inputs.json")
        receipt = _load_strict_json(out / "receipt.json")
        assert isinstance(lock, dict) and isinstance(receipt, dict), (
            "paired metadata must be objects"
        )
        assert (
            receipt["lock"] == digest(out / "inputs.json")
            and receipt["exit"] == 0
            and receipt["signal"] is None
            and not receipt["timeout"]
        )
        assert (
            receipt["argv"] == lock["argv"] == command(leg)
            and lock["cpu"] == sha(cpu(leg).encode())
            and lock["limit"] == limit
        )
        assert receipt["end"] >= receipt["start"] and lock["mode"] == "qemu-" + leg
        inputs = lock["inputs"]
        assert (
            re.fullmatch("sha256:[a-f0-9]{64}", inputs["image"])
            and "11.1.2" in inputs["version"]
        )
        assert inputs["release"] == kernel.KERNEL_RELEASE
        assert inputs["packages"] == {
            p.filename: p.sha256
            for p in (kernel.KERNEL_PACKAGE, kernel.KERNEL_BASE_PACKAGE)
        }
        bundle_data, _ = bundle(manifest)
        assert (
            inputs["cells"] == bundle_data["cells"]
            and inputs["libc"] == bundle_data["libc"]
        )
        assert digest(work / "fw_jump.bin") == digest(IMAGE / "fw_jump.bin")
        assert digest(work / "Image-debian") == digest(kernel.kernel_image())
        archive = (work / "initrd").read_bytes()
        root = Path(inputs["files"][1]["path"]).read_bytes()
        assert (
            archive.startswith(root) and sha(archive[len(root) :]) == inputs["overlay"]
        )
        entries = {
            key: body for key, _, body in kernel.cpio_members(archive[len(root) :])
        }
        assert (
            entries["rva23/pair"] == inputs["pair"].encode()
            and entries["rva23-init"] == INIT.encode()
        )
        for name in (
            "build.json",
            "audit.json",
            "frost_rva23_launch",
            "libstatefixture.so",
            *CELLS,
        ):
            assert sha(entries["rva23/" + name]) == digest(manifest.parent / name)
        assert inputs["cwd"] == str(work) and inputs["files"][0] == file_info(manifest)
        assert inputs["files"] == [file_info(Path(f["path"])) for f in inputs["files"]]
        assert (
            inputs["init"] == sha(INIT.encode())
            and inputs["pair"] + "-qemu-" + leg == lock["run"]
        )
        assert shared is None or shared == inputs
        shared = inputs
        assert receipt["logs"] == {
            k: digest(out / k) for k in ("console", "stderr", "run.jsonl")
        }
        raw = (out / "run.jsonl").read_bytes()
        assert raw == extract((out / "console").read_bytes())
        transcript(raw, manifest, lock)


def run_pair(manifest: Path, work: Path, root: Path, image: str) -> None:
    """Persist both native child outcomes before parsing either console."""
    assert re.fullmatch("sha256:[a-f0-9]{64}", image)
    work.mkdir(parents=True, exist_ok=True)
    assert not any(work.iterdir())
    inputs = stage(manifest, work, root, secrets.token_hex(16))
    inputs["image"] = image
    for leg, limit in LIMITS.items():
        out = work / leg
        out.mkdir()
        lock = dict(
            inputs=inputs,
            run=inputs["pair"] + "-qemu-" + leg,
            mode="qemu-" + leg,
            cpu=sha(cpu(leg).encode()),
            argv=command(leg),
            limit=limit,
        )
        (out / "inputs.json").write_bytes(canonical(lock))
        try:
            r = supervise(out, leg)
        except OSError as exc:
            r = dict(error=str(exc), exit=None, signal=None, timeout=False)
        r["lock"] = digest(out / "inputs.json")
        r["logs"] = {
            k: digest(out / k) for k in ("console", "stderr") if (out / k).exists()
        }
        (out / "receipt.json").write_bytes(canonical(r))
    for leg in LIMITS:
        out = work / leg
        receipt = out / "receipt.json"
        r = _load_strict_json(receipt)
        try:
            (out / "run.jsonl").write_bytes(extract((out / "console").read_bytes()))
            r["logs"]["run.jsonl"] = digest(out / "run.jsonl")
        except (
            AssertionError,
            ValueError,
            OSError,
            IndexError,
            EOFError,
            zlib.error,
        ) as exc:
            r["decode_error"] = str(exc)
        receipt.write_bytes(canonical(r))
    verify_pair(manifest, work / "on/run.jsonl")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("manifest", "out", "root"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--image", required=True)
    args = parser.parse_args()
    run_pair(
        args.manifest.resolve(), args.out.resolve(), args.root.resolve(), args.image
    )
