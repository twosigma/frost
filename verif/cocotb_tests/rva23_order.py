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

"""Reconcile raw boundaries, dual retirements and saved user trap frames."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import random
import shutil
import subprocess
import struct
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, NamedTuple

from .rva23_common import ALIAS, POISON, Image, Layout, Monitor, parse

IRQ = (1 << 63) + 5
MASK = (1 << 64) - 1


def digest(data: bytes) -> str:
    """Bind exact file or projection bytes."""
    return hashlib.sha256(data).hexdigest()


IMAGES = ("sw.mem", "sw64.mem", "sw_ddr.mem")


def app_inputs(folder: Path) -> set[Path]:
    """Exclude common.mk's tier-specific sw.S disassembly from shared inputs."""
    return {
        p
        for p in folder.iterdir()
        if p.name != "sw.S"
        and (p.name == "Makefile" or p.suffix in (".S", ".inc", ".c", ".h", ".ld"))
    }


def provenance(suite: Any) -> dict[str, Any]:
    """Bind the checker, linked app inputs, toolchain and exact selection."""
    from importlib.metadata import version
    from .rva23_plan import selection

    name = getattr(suite, "APP", suite.__name__.split(".")[-1])
    root = Path(__file__).resolve().parents[2]
    apps_dir = root / "sw" / "apps"
    common = apps_dir / "rva23_u_exec"
    app = apps_dir / name
    files = {
        root / "verif/ddr_timing.py",
        root / "tests/rva23_reference.py",
        root / "tests/test_run_cocotb.py",
        root / "verif/targets/rva23_non_h_tests.json",
        root / "sw/common/common.mk",
        root / "sw/common/link.ld",
        root / "sw/common/link_ddr.ld",
    }
    for folder in {app, common, apps_dir / "rva23_u_state"}:
        files.update(app_inputs(folder))
    files.update(
        Path(__file__).with_name(n + ".py")
        for n in (
            suite.__name__.split(".")[-1],
            "rva23_common",
            "rva23_order",
            "rva23_plan",
            "test_real_program",
        )
    )
    gcc = os.environ.get("RISCV_PREFIX", "riscv64-linux-") + "gcc"
    tools = {}
    for tool in (gcc, "verilator", "spike"):
        path = shutil.which(tool)
        assert path, tool
        tools[tool] = [path, digest(Path(path).read_bytes())]
    for tool in (gcc, "verilator"):
        tools[tool].append(
            subprocess.check_output(
                [tool, "--version"], text=True, stdin=subprocess.DEVNULL, timeout=15
            )
        )
    assert (
        "Verilator 5.054" in tools["verilator"][-1] and version("cocotb") == "2.1.0"
    ), "pinned tools"
    return dict(
        inputs={
            str(p.relative_to(root)): digest(p.read_bytes()) for p in sorted(files)
        },
        selection=digest(json.dumps(selection(name), sort_keys=True).encode()),
        tools=tools,
        cocotb=version("cocotb"),
        excluded={
            f"{t.case}/{t.phase}": suite.EXCLUSIONS[t.case]
            for t in suite.LAYOUT
            if f"{t.case}/{t.phase}" not in suite.EXPECTED
        },
    )


def validate_environment(env: dict[str, str]) -> None:
    """Replay the effective runtime profile, including independent channel seeds."""
    from ddr_timing import Profile
    from .rva23_common import check_profile

    check_profile(env["FROST_VERILATOR_EXTRA_ARGS"].split())
    profile = Profile.resolve(env, "frost")
    equal("DDR profile", env["FROST_DDR_PROFILE"], profile.metadata())
    equal("DDR arguments", env["FROST_DDR_PROFILE_ARGS"], profile.plusargs())
    equal(
        "DDR timing",
        env["FROST_DDR_TIMING_ARGS"].split(),
        [f"-G{k}={v}" for k, v in profile.timing.items()],
    )
    if seed := env.get("FROST_RANDOM_START_SEED", "").strip():
        equal(
            "reset seed",
            env["FROST_RANDOM_START_VERILATOR_SEED"],
            str(random.Random(seed).randint(1, 2**31 - 1)),
        )


def check_boot(image: Image, app: str, tier: str) -> None:
    """Bind actual simulator inputs to the selected linked U code."""
    assert image.path.parent.name == app
    if "trial_begin" in image.pc:
        for label in ("trial_begin", "trial_end", "evidence"):
            assert image.instruction(label) == 0x05A54293, label
    for name in IMAGES:
        assert Path(name).resolve(strict=True) == image.path.with_name(name), name
    check_text(image, tier)


def check_text(image: Image, tier: str) -> None:
    """Read user bytes from the tier-specific memory image beside the ELF."""
    start, end = image.pc["u_begin"], image.pc["u_end"]
    base = 0x80000000 if tier == "ddr" else 0
    assert base <= start < end <= base + 0x1000000
    words = {}
    offset = base
    for field in (
        image.path.with_name("sw_ddr.mem" if base else "sw.mem").read_text().split()
    ):
        if field.startswith("@"):
            offset = base + 4 * int(field[1:], 16)
        else:
            if start <= offset < end:
                assert offset not in words
                words[offset] = int(field, 16).to_bytes(4, "little")
            offset += 4
    assert b"".join(words[i] for i in range(start, end, 4)) == image.read(
        start, end - start
    ), "stale U code"


def sites(image: Image, words: dict[str, int]) -> None:
    """Check each original instruction at the linked leaf, including its length."""
    for label, word in words.items():
        pc = image.pc[label]
        assert image.pc["u_begin"] <= pc < image.pc["u_end"] and not pc & 1
        assert image.instruction(label) == word, (
            f"{label} {image.instruction(label):#x} != {word:#x}"
        )


def pack(*words: int) -> bytes:
    """Serialize little-endian XLEN values."""
    return struct.pack(f"<{len(words)}Q", *words)


def equal(key: str, actual: Any, expected: Any) -> None:
    """Locate the first differing scalar, lane, byte or tuple."""
    if actual == expected:
        return
    if isinstance(actual, (tuple, bytes, list)) and isinstance(
        expected, (tuple, bytes, list)
    ):
        for i, (a, b) in enumerate(zip(actual, expected)):
            if a != b:
                raise AssertionError(f"{key} [{i}] expected {b!r} got {a!r}")
    raise AssertionError(f"{key} expected {expected!r} got {actual!r}")


class Slot(NamedTuple):
    """One ordered commit port, with invalid and non-writing slots distinguished."""

    valid: int
    pc: int
    dest: int
    rf: int
    reg: int
    value: int


@dataclass(frozen=True, slots=True)
class Event:
    """A retirement or raw take. A raw take follows both ports of its cycle."""

    cycle: int
    time: int
    slot: int
    pc: int
    value: int | None
    cause: int | None = None


@dataclass
class Trial:
    """All evidence between matching committed begin and end tokens."""

    row: Layout
    data: bytes
    events: list[Event]
    pc: dict[str, int]
    soc: list[Any]

    @property
    def key(self) -> str:
        """Return the diagnostic prefix."""
        return f"{self.row.case}/{self.row.phase}"

    @property
    def words(self) -> tuple[int, ...]:
        """Decode the fixed-size payload."""
        return struct.unpack(f"<{len(self.data) // 8}Q", self.data)

    @property
    def traps(self) -> list[Event]:
        """Keep assists and architectural entries separately and in order."""
        return [e for e in self.events if e.cause is not None]

    def addr(self, label: str | int) -> int:
        """Resolve U, privileged, and dynamically published addresses."""
        if isinstance(label, int):
            return label
        if label.startswith("S:"):
            return self.pc[label[2:]]
        pc = self.pc[label]
        return pc + (ALIAS if self.pc["u_begin"] <= pc < self.pc["u_end"] else 0)

    def values(self, label: str | int) -> list[int | None]:
        """Return actual writebacks at a specific site."""
        pc = self.addr(label)
        return [e.value for e in self.events if e.cause is None and e.pc == pc]

    def chain(self, *labels: str | int) -> None:
        """Require the exact ordered subsequence, including multiplicity."""
        pcs = [self.addr(label) for label in labels]
        actual = [e.pc for e in self.events if e.cause is None and e.pc in pcs]
        equal(self.key + " order", actual, pcs)

    def ledger(
        self,
        path: Sequence[tuple[int, str | int, int | None]],
        primary: int = 0,
        supervisor: bool = False,
        m_first: bool = False,
    ) -> None:
        """Use None tval only for a redirect without an architectural entry."""
        w = self.words
        path = [*path, (9, "return_m", 0)]
        traps = self.traps
        equal(
            self.key + " raw",
            [(e.cause, e.pc) for e in traps],
            [(cause, self.addr(label)) for cause, label, _ in path],
        )
        assert len(path) <= (18 if self.key == "302/5" else 5), self.key + " limit"
        frames = []
        for i, ((cause, label, tval), raw) in enumerate(zip(path, traps, strict=True)):
            after = (
                traps[i + 1].cycle if i + 1 < len(traps) else self.events[-1].cycle + 1
            )
            vectors = [
                e.pc
                for e in self.events
                if e.cause is None
                and raw.cycle < e.cycle <= after
                and e.pc in (self.pc["s_vector"], self.pc["m_vector"])
            ]
            machine = cause == 9 or (m_first and i == 0)
            equal(
                self.key + " vector",
                vectors,
                []
                if tval is None
                else [self.pc["m_vector" if machine else "s_vector"]],
            )
            if tval is None:
                continue
            if not cause >> 63:
                assert not any(
                    e.cause is None and e.pc == raw.pc and e.cycle == raw.cycle
                    for e in self.events
                ), self.key + " denied retirement"
            frames.append((cause, self.addr(label), tval))
        for at, frame in ((0, frames[primary]), (10, frames[-2]), (14, frames[-1])):
            equal(self.key + " frame", w[at : at + 3], frame)
        assert (w[17] & 0x1800) == 0x800 and bool(w[13] & 256) == supervisor, (
            self.key + " origin"
        )
        assert w[3] & 0x1800 == 0 if m_first else bool(w[3] & 256) == supervisor, (
            self.key + " privilege"
        )
        valid = bool(w[3] & 0x6000) + 2 * bool(w[3] & 0x600)
        equal(self.key + " count", w[18:20], (len(frames) - 1, valid))
        if not valid & 1:
            equal(self.key + " FS", w[4], POISON)
        if valid & 2:
            equal(self.key + " vlenb", w[9], 32)
        else:
            equal(self.key + " VS", w[5:10], (POISON,) * 5)
        for cause, label, tval in path:
            if (
                tval is not None
                and not cause >> 63
                and cause not in (8, 9)
                and self.key not in ("300/8", "302/0", "302/1")
                and self.key.split("/")[0] not in ("501", "520", "521")
            ):
                assert not self.values(label), self.key + " denied retirement"

    def observed(self) -> list[int]:
        """Invert labeled scalar consumers, never the debug CSR placeholder."""
        return [int(x) ^ 90 for x in self.values("evidence") if x is not None]


def reject(suite: Any, trial: Trial, broken: Trial, category: str = "") -> None:
    """Require the intended row to fail first."""
    try:
        suite.check(broken)
    except AssertionError as error:
        assert str(error).startswith(trial.key + " " + category), str(error)
        return
    raise AssertionError(trial.key + " accepted corruption " + category)


def flip(t: Trial, offset: int, mask: int = 1) -> Trial:
    """Mutate a private copy of a live payload."""
    b = bytearray(t.data)
    b[offset] ^= mask
    return replace(t, data=bytes(b))


def decode(
    rows: list[Any],
    pc: dict[str, int],
    layout: list[Layout],
    payloads: list[bytes],
    soc: list[Any],
) -> list[Trial]:
    """Split on explicit token pairs. Keep the M work following cause nine."""
    trials: list[Trial] = []
    current: list[Event] = []
    paired = flushed = False
    last = 0
    for cycle, time, flush, left, right, taken, address, cause in rows:
        assert cycle > last, "cycle order"
        last = cycle
        flushed |= bool(flush)
        for port, slot in enumerate((Slot(*left), Slot(*right))):
            if not slot.valid:
                continue
            e = Event(cycle, time, port, slot.pc, slot.value if slot.dest else None)
            if slot.pc == pc["trial_begin"]:
                assert not current and len(trials) < len(layout), "trial begin"
                row = layout[len(trials)]
                token = (row.case << 32) | (row.phase << 16) | len(trials)
            if current or slot.pc == pc["trial_begin"]:
                current.append(e)
            else:
                assert (
                    slot.pc not in (pc["trial_end"], pc["m_vector"], pc["s_vector"])
                    and not ALIAS + pc["u_begin"] <= slot.pc < ALIAS + pc["u_end"]
                ), "unowned site"
                continue
            if slot.pc in (pc["trial_begin"], pc["trial_end"]):
                assert (
                    slot.dest
                    and not slot.rf
                    and slot.reg == 5
                    and e.value == token ^ 90
                ), "trial identity"
            delta = slot.pc - pc["trial_begin"]
            if 4 <= delta <= 56:
                expected = (6, 27) if delta % 8 else (7, 73)
                equal(f"{row.case}/{row.phase} slot", (slot.reg, e.value), expected)
                if port == 1 and left[0] and 4 <= left[1] - pc["trial_begin"] <= 56:
                    equal(f"{row.case}/{row.phase} slot", slot.pc, left[1] + 4)
                    paired = True
            if slot.pc == pc["trial_end"]:
                trials.append(
                    Trial(
                        row,
                        payloads[len(trials)],
                        current,
                        pc,
                        [x for x in soc if current[0].time <= x[1] <= time],
                    )
                )
                current = []
        if taken and cause != 24:
            assert current, f"unowned take {address:#x}/{cause:#x}"
            current.append(Event(cycle, time, 2, address, None, cause))
    assert paired and flushed and not current and len(trials) == len(layout), (
        "pair, flush or incomplete trial"
    )
    assert sum(len(t.soc) for t in trials) == len(soc), "unowned DMA"
    return trials


def verify(
    suite: Any,
    raw: bytes,
    rows: list[Any],
    pc: dict[str, int],
    soc: list[Any],
    challenge: bool = True,
) -> dict[str, bytes]:
    """Cross-check a boot, challenge raw ordering and revalidate untouched records."""
    payloads = parse(raw, suite.NUMBER, getattr(suite, "SLICE", 0), suite.LAYOUT)
    trials = decode(rows, pc, suite.LAYOUT, payloads, soc)
    for t in trials:
        try:
            low, high = (
                suite.take_range(t)
                if hasattr(suite, "take_range")
                else (1, 18 if t.key == "302/5" else 5)
            )
            assert low <= len(t.traps) <= high, t.key + " take budget"
            suite.check(t)
        except AssertionError as error:
            raw_path = [(e.slot, hex(e.pc), hex(e.cause or 0)) for e in t.traps]
            raise AssertionError(
                f"{error} raw={raw_path} status={t.words[3]:#x} tval={t.words[2]:#x}"
            ) from error
        if challenge:
            i = t.events.index(t.traps[0])
            for n in (0, 2):
                reject(
                    suite,
                    t,
                    replace(
                        t, events=t.events[:i] + [t.events[i]] * n + t.events[i + 1 :]
                    ),
                )
            suite.challenge(t)
            suite.check(t)
    if challenge:
        swapped = rows.copy()
        for i, (cycle, time, flush, a, b, *raw_trap) in enumerate(rows):
            if (
                a[0]
                and b[0]
                and all(4 <= x[1] - pc["trial_begin"] <= 56 for x in (a, b))
            ):
                swapped[i] = (cycle, time, flush, b, a, *raw_trap)
                break
        try:
            decode(swapped, pc, suite.LAYOUT, payloads, soc)
        except AssertionError as error:
            assert "slot" in str(error)
        else:
            raise AssertionError("swapped slots")
    assert sum(len(t.traps) for t in trials) == suite.takes(trials), "boot raw count"
    projected = {t.key: suite.project(t) for t in trials if t.key in suite.EXPECTED}
    equal("projection", projected, suite.EXPECTED)
    return projected


class OrderedMonitor(Monitor):
    """Keep both port positions at a single post-edge sample per CPU cycle."""

    def __init__(
        self,
        dut: Any,
        clk: Any,
        image: Image,
        size: int,
        read: Any,
        suite: Any,
        tier: str,
    ) -> None:
        """Resolve the fixed suite before constructing either observer."""
        self.suite, self.tier = suite, tier
        self.epochs: set[int] = set()
        super().__init__(dut, clk, image, size, read)

    def clear(self) -> None:
        """Discard CPU evidence on each reset."""
        super().clear()
        self.rows: list[Any] = []

    def start(self, boot: int) -> None:
        """Start optional SoC-edge sampling before reset release."""
        import cocotb

        self.boot = boot
        self.soc: list[Any] = []
        self.aux = (
            cocotb.start_soon(self.suite.watch(self))
            if hasattr(self.suite, "watch")
            else None
        )

    async def join(self) -> None:
        """Propagate errors from every watcher."""
        if self.aux is not None:
            await self.aux

    async def run(self) -> None:
        """Preserve absolute times and raw boundaries even on a dual commit."""
        from cocotb.triggers import ReadOnly, RisingEdge
        from cocotb.utils import get_sim_time

        cpu = self.dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
        ports = [
            [
                getattr(cpu, p + s)
                for s in ("valid", "pc", "dest_valid", "dest_rf", "dest_reg", "value")
            ]
            for p in ("dbg_commit_", "dbg_commit_2_")
        ]
        while not self.stop:
            await RisingEdge(self.clk)
            await ReadOnly()
            time = int(get_sim_time("ps"))
            if not int(self.dut.i_rst_n.value):
                self.clear()
                self.epoch = time
                continue
            self.cycles += 1
            assert self.cycles <= self.suite.WATCHDOG, "unbounded CPU log"
            taken = int(cpu.dbg_trap_taken_raw.value)
            flush = int(cpu.flush_pipeline.value)
            if not (taken or flush or ports[0][0].value or ports[1][0].value):
                continue
            a, b = (Slot(*(int(signal.value) for signal in port)) for port in ports)
            # The first probe retired in either alias: a program with no user-mode probe, such as a
            # supervisor-only slice, still gets its poison check before its first probe runs.
            low, high = self.image.pc["u_begin"], self.image.pc["u_end"]
            if not self.fresh and any(
                x.valid and (low <= x.pc < high or low + ALIAS <= x.pc < high + ALIAS)
                for x in (a, b)
            ):
                self.check_fresh()
            self.rows.append(
                (
                    self.cycles,
                    time,
                    flush,
                    a,
                    b,
                    taken,
                    int(cpu.dbg_trap_pc_internal.value),
                    int(cpu.dbg_trap_cause_internal.value),
                )
            )

    def verify(self) -> str:
        """Issue one receipt per distinct reset epoch after all checks succeed."""
        assert self.epoch not in self.epochs and self.boot == len(self.epochs) + 1, (
            "duplicate boot"
        )
        raw = self.snapshot()
        projected = verify(self.suite, raw, self.rows, self.image.pc, self.soc)
        if directory := os.getenv("FROST_RVA23_EVIDENCE_DIR"):
            run = os.environ["FROST_RVA23_RUN_ID"]
            out = Path(directory) / f"{self.tier}-{self.boot}"
            out.mkdir(parents=True)
            files = {
                **{name: Path(name).read_bytes() for name in IMAGES},
                "signature": raw,
                "sw.elf": self.image.path.read_bytes(),
                "log.gz": gzip.compress(
                    json.dumps([self.rows, self.soc], separators=(",", ":")).encode(),
                    compresslevel=1,
                ),
                "projection": b"".join(projected.values()),
            }
            for name, data in files.items():
                (out / name).write_bytes(data)
            env = {
                k: v
                for k, v in os.environ.items()
                if k.startswith(("FROST_DDR_", "FROST_RANDOM_START"))
                or k in ("FROST_VERILATOR_EXTRA_ARGS", "DDR_MODEL_LATENCY")
            }
            validate_environment(env)
            receipt = dict(
                provenance=provenance(self.suite),
                argv=[
                    s.decode()
                    for s in Path("/proc/self/cmdline")
                    .read_bytes()
                    .rstrip(b"\0")
                    .split(b"\0")
                ],
                suite=self.suite.NUMBER,
                slice=getattr(self.suite, "SLICE", 0),
                run=run,
                tier=self.tier,
                boot=self.boot,
                epoch=self.epoch,
                cycles=self.cycles,
                env=env,
                selection=list(projected),
                files={k: [len(v), digest(v)] for k, v in files.items()},
            )
            (out / "receipt.json").write_text(json.dumps(receipt, indent=2))
        self.epochs.add(self.epoch)
        return f"{self.tier} {self.cycles} cycles, {len(raw)} bytes, {len(projected)} portable rows"
