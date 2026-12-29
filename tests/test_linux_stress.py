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

"""Run the packaged stress programs in one-hart QEMU guests.

After building frost_rv64_defconfig in linux/build-mmu, run in the image
with `pytest -s tests/test_linux_stress.py`. Only a private copy of the
initramfs gets the test init. Missing images, perf events, V or tracefs on
a positive target must fail the test.
"""

import hashlib
import re
import shlex
import subprocess
from pathlib import Path

import pytest

from linux import debian_kernel

pytestmark = pytest.mark.slow
BUILD = Path(__file__).resolve().parents[1] / "linux/build-mmu"
IMAGES = BUILD / "images"
PROGRAMS = BUILD / "target/usr/bin"

# FIFO scheduling keeps other runnable tasks out of the short rdtime window.
# The enable and disable calls still include additional kernel work.
BOOT = "chrt -f 10 /usr/bin/frost_stress --boot"
EXEC = "/usr/bin/frost_stress --counters"
# The fixed workload uses a 32-bit linear congruential generator.
ITERATIONS = 200_000


def _checksum(seed: int, iterations: int) -> str:
    for _ in range(iterations):
        seed = (1664525 * seed + 1013904223) & 0xFFFFFFFF
    return f"{seed:08x}"


def _observer(work: Path, binary: Path | None = None) -> int:
    """Locate both loops in the actual stripped ELF and build a host observer."""
    target = PROGRAMS / "frost_stress" if binary is None else binary
    listing = subprocess.check_output(
        ["riscv64-linux-objdump", "-d", target], text=True, timeout=30
    )
    asm = {
        int(pc, 16): (word, " ".join(op.split()))
        for pc, word, op in re.findall(
            r"^ +([0-9a-f]+):\s+([0-9a-f]{8})\s+(.+)", listing, re.M
        )
    }
    sites = []

    def probe(pc: int, action: str) -> None:
        sites.append(f"{{0x{pc & 4095:x}, 0x{asm[pc][0]}, {action}}},")

    status_sites: list[tuple[int, str]] = []
    for pc, (_, op) in asm.items():
        if op.endswith("<ioctl@plt>"):
            probe(pc, "CALL")
            probe(pc + 4, "RESULT")
        if op.endswith("<execvp@plt>"):
            probe(pc, "EXEC")
        status_match = re.fullmatch(r"andi zero,([a-z0-9]+),127", op)
        if status_match:
            status_sites.append((pc, status_match.group(1)))

    assert len(status_sites) == 1, (
        f"expected 1 counter status site, found {status_sites}"
    )
    status_pc, status_reg = status_sites[0]
    probe(status_pc, "STATUS")

    # Fail explicitly on a folded loop or a changed code shape. Validate the
    # registers that carry the two checksums before sampling them.
    multiplies = [pc for pc, (_, op) in asm.items() if op == "mulw a5,a5,a2"]
    assert len(multiplies) == 2, "expected distinct child and parent LCG loops"
    child, parent = multiplies
    for pc in multiplies:
        probe(pc, "MULTIPLY")
    assert asm[child + 4][1] == "addw a5,a3,a5"
    assert asm[child + 8][1].startswith("sw a5,")
    assert asm[child + 12][1].startswith(f"bnez a4,{child - 8:x} ")
    probe(child + 16, "CHILD")
    start = max(
        pc for pc, (_, op) in asm.items() if pc < parent and op.startswith("rdtime ")
    )
    end = min(
        pc for pc, (_, op) in asm.items() if pc > parent and op.startswith("rdtime ")
    )
    assert asm[parent + 4][1] == "addiw a4,a4,-1"
    assert asm[parent + 8][1] == "addw a5,a3,a5"
    assert asm[parent + 12][1].startswith(f"bnez a4,{parent:x} ")
    assert asm[end - 4][1].startswith("sw a5,")
    probe(start, "START")
    probe(end, "FINISH")
    for lo, hi in ((child - 8, child + 16), (start, end + 4)):
        for pc in range(lo, hi, 4):
            print(f"{pc:x} {asm[pc][1]}")

    template = Path(__file__).with_name("fixtures") / "linux_counter.c.in"
    source = (
        template.read_text()
        .replace("@SITES@", "\n    ".join(sites))
        .replace("@STATUS_REG@", status_reg)
    )
    flags = subprocess.check_output(
        ["pkg-config", "--cflags", "--libs", "glib-2.0"], text=True, timeout=30
    )
    cc = "cc -O2 -Wall -Werror -shared -fPIC -o observe.so -x c -".split()
    subprocess.run(
        [*cc, *shlex.split(flags)],
        cwd=work,
        input=source,
        text=True,
        check=True,
        timeout=30,
    )
    # First rdtime through the store, counting the four-word loop once.
    return (end - start) // 4 + (ITERATIONS - 1) * 4


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _boot(
    work: Path, commands: list[str], *, vlen: int = 0, unavailable: bool = False
) -> tuple[str, str]:
    """Boot the pinned pair and return the console and independent host trace."""
    kernel = IMAGES / "Image-debian"
    firmware = IMAGES / "fw_jump.bin"
    rootfs = IMAGES / "rootfs-frost.cpio"
    assert _digest(kernel) == _digest(debian_kernel.kernel_image())
    for path in (kernel, firmware, rootfs):
        print(path.name, _digest(path))
    init = """#!/bin/sh
export PATH=/bin:/sbin:/usr/bin:/usr/sbin
mount -t devtmpfs devtmpfs /dev
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t tracefs tracefs /sys/kernel/tracing
mkdir -p /dev/shm
uname -r
sha256sum /usr/bin/frost_stress /usr/bin/frost_isa_probe
run() {
    "$@"
    echo "exit=$? $*"
}
"""
    init += "".join(f"run {cmd}\n" for cmd in commands) + "poweroff -f\n"
    archive = debian_kernel.cpio_entry("stress-init", 0o100755, init.encode())
    archive += debian_kernel.cpio_entry(debian_kernel.CPIO_TRAILER, 0)
    (work / "initrd").write_bytes(rootfs.read_bytes() + archive)
    cpu = (
        "rv64,sv57=off,sv48=off,zicbom=false,zicboz=true,cboz_blocksize=64,"
        "ssnpm=true,h=false,sscofpmf=true,smcntrpmf=false,pmu-mask=0x7f8,"
    )
    cpu += f"v=true,vlen={vlen},elen=64" if vlen else "v=false"
    qemu = "qemu-system-riscv64 -m 256M -smp 1 -nographic -nic none -seed 1".split()
    qemu += [
        "-cpu",
        cpu,
        "-bios",
        str(firmware),
        "-rtc",
        "base=2026-01-01T00:00:00,clock=vm",
    ]
    if not vlen:
        subprocess.run(
            [*qemu, "-M", "virt,dumpdtb=virt.dtb"], cwd=work, check=True, timeout=10
        )
        qemu += ["-dtb", "virt.dtb"]
        if unavailable:
            patch = "fdtput -r virt.dtb /pmu"
        else:
            # Match FROST's counter placement while keeping QEMU's event encodings.
            patch = (
                "fdtput -t x virt.dtb /pmu riscv,event-to-mhpmcounters 1 1 200 2 2 400"
            )
            qemu += ["-plugin", "./observe.so"]
        subprocess.run(patch.split(), cwd=work, check=True)
    qemu += "-M virt -icount shift=0,align=off,sleep=off -initrd initrd".split()
    qemu += [
        "-kernel",
        str(kernel),
        "-append",
        "earlycon console=ttyS0 rdinit=/stress-init ipv6.disable=1",
    ]
    print(shlex.join(qemu))
    boot = subprocess.run(
        qemu,
        cwd=work,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=90,
    )
    log = boot.stdout
    print(log, boot.stderr, f"QEMU exit={boot.returncode}", sep="\n")
    boot.check_returncode()
    lines = log.splitlines()
    assert debian_kernel.KERNEL_RELEASE in lines
    if not vlen:
        assert "riscv-pmu-sbi: SBI PMU extension is available" in log
    for name in ("frost_stress", "frost_isa_probe"):
        assert f"{_digest(PROGRAMS / name)}  /usr/bin/{name}" in lines
    assert [line for line in lines if line.startswith("exit=")] == [
        f"exit={int(unavailable and cmd == EXEC)} {cmd}" for cmd in commands
    ]
    assert "reboot: Power down" in log
    return log, boot.stderr


@pytest.fixture(scope="module")
def measured(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, str, int]:
    """Run both measurements in order with a working SBI PMU."""
    work = tmp_path_factory.mktemp("counters")
    user = _observer(work)
    log, trace = _boot(work, [BOOT, EXEC])
    assert "counters=unavailable" not in log
    # QEMU uses SBI event numbers 1 and 2. OpenSBI sets MINH to exclude M-mode.
    assert [line for line in trace.splitlines() if line.startswith("pmu ")] == [
        f"pmu {when} inhibited=0 event9=0x4000000000000001 event10=0x4000000000000002"
        for when in ("begin", "end", "child")
    ]
    return log, trace, user


def _perf(log: str, prefix: str) -> tuple[int, int]:
    result = re.findall(
        prefix + r"cycles=(\d+) instret=(\d+) time=(\d+) ipc_x1000=(\d+) verdict=PASS$",
        log,
        re.M,
    )
    assert len(result) == 1
    dc, di, dt, ipc = map(int, result[0])
    assert min(dc, di, dt) > 0 and ipc == di * 1000 // dc
    return dc, di


def _ioctls(trace: str, *requests: int) -> None:
    calls = re.findall(r"^ioctl fd=(\d+) cmd=(\w+) rc=(-?\d+)$", trace, re.M)
    assert len(calls) == 2 * len(requests)
    pair = (calls[0][0], calls[1][0])
    assert pair[0] != pair[1]
    assert calls == [(fd, hex(cmd), "0") for cmd in requests for fd in pair]


def test_stress_counter_window(measured: tuple[str, str, int]) -> None:
    """Compare the emitted loop and supervisor work with raw HPM9/10 and perf."""
    log, trace, user = measured
    assert "FROST_USERSPACE_STRESS_PASS" in log
    _ioctls(
        trace.split("exec-child")[0], 0x2403, 0x2400, 0x2401
    )  # reset, enable, disable
    match = re.search(
        r"parent iterations=(\d+) checksum=(\w+) S=(\d+) HPM9=(\d+) HPM10=(\d+)", trace
    )
    assert match
    count, checksum, supervisor, cycles, instret = match.groups()
    assert int(count) == ITERATIONS
    assert checksum == _checksum(0x1234567, ITERATIONS)
    # With icount shift=0 QEMU advances one cycle per retired instruction.
    assert int(cycles) == int(instret) == user + int(supervisor)
    print(f"parent U={user} S={supervisor}")
    dc, di = _perf(log, r"^FROST_USERSPACE_STRESS: forks=2 pages=256 .*")
    assert di >= ITERATIONS and di >= int(instret) and dc >= int(cycles)


def test_stress_counters_exec(measured: tuple[str, str, int]) -> None:
    """Check the exec child's work and exit code as well as the parent's counts."""
    log, trace, _ = measured
    _perf(log, "^FROST_COUNTERS: scope=exec-child ")
    assert f"exec-child iterations=5000 checksum={_checksum(7, 5000)}" in trace
    assert re.findall(r"^wait status=(\w+)$", trace, re.M) == ["0x700"]  # --child 7
    _ioctls(trace.split("exec-child")[1], 0x2401)  # enable_on_exec, explicit disable


def test_unavailable_counters(tmp_path: Path) -> None:
    """Removing PMU event mappings must fail strict mode while boot passes."""
    log, _ = _boot(
        tmp_path,
        [
            BOOT,
            EXEC,
            "frost_isa_probe discover --expect absent",
            "frost_isa_probe illegal",
        ],
        unavailable=True,
    )
    assert "counters=unavailable verdict=PASS" in log
    assert "FROST_USERSPACE_STRESS_PASS" in log
    assert "FROST_COUNTERS: scope=exec-child counters=unavailable verdict=FAIL" in log
    assert "case=discover verdict=PASS mode=absent" in log
    assert "case=illegal verdict=PASS sigill=1 pc_match=1 scalar_pre=1" in log


@pytest.mark.parametrize("vlen", [128, 256, 512])
def test_stress_vector_first_use_restore(tmp_path: Path, vlen: int) -> None:
    """Require fresh zero bytes and exact CSR and register restoration on hart 0."""
    vb = vlen // 8
    # discover's smoke child loads and verifies two nonzero patterns across
    # v0..v31 before it exits. A new exec takes the first-use trap. Two rounds
    # exercise both vstart values, including rearming after a destructive dump.
    commands = [
        f"frost_isa_probe {case} --vlenb {vb}"
        for case in (
            "discover --expect present",
            "first-use --mode present",
            "switch --mode present --cpu 0 --rounds 2",
            "signal --mode present --rounds 2 --stack both",
        )
    ]
    log, _ = _boot(tmp_path, commands, vlen=vlen)
    assert f"case=discover verdict=PASS mode=present vlenb={vb} smoke=1" in log
    assert (
        "case=first-use verdict=PASS traps_before=0 traps_phase1=1 traps_phase2=1 missed=0 init_zero=1"
        in log
    )
    assert "case=switch verdict=PASS rounds_a=2 rounds_b=2 cpu=0" in log
    assert "case=signal verdict=PASS normal_rounds=2 alt_rounds=2 clobbers=4" in log
