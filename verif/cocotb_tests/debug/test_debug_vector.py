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

"""Check Debug Mode against the vector unit through cpu_top at VLEN 256.

The testbench plays the debug module: it holds haltreq until the hart parks in
the Debug ROM loop, runs program-buffer words with GO at the program buffer,
and resumes with GO at the DRET word. Instruction fetch and data come from the
AXI memory model of ``System``, so the ROM words, the program buffer and the
vector data are plain memory writes. Every case compares the retirement
stream, ``dpc`` and the architectural state with the program order, so a halt
that drops, repeats or reorders a vector effect fails whichever instruction it
lands on.
"""

import os
import struct
from collections.abc import Callable
from typing import Any

import cocotb
from cocotb_tests.integration.test_cpu_top import (
    System,
    _jal_x0,
    addi,
    csr,
    load,
    store,
)
from cocotb_tests.vector.test_vec_unit_offhead import (
    OV_CAP_MV,
    OV_CHK,
    OV_IDLE,
    OV_OUT,
    OV_RD0,
    OV_REDUCE,
    OV_ST1,
    OV_ST2,
    enc_vcpop_m,
    enc_vle32,
    enc_vmv_xs,
    enc_vse32,
)

MMIO = 0x40000000
DONE = MMIO + 8
DDR = 0x80000000
# riscv_pkg: DebugParkAddr, DebugProgbufAddr (eight words), DebugImpebreakAddr
# and DebugResumeAddr.
PARK, PROGBUF, IMPEBREAK, RESUME = 0x17C00, 0x17C14, 0x17C34, 0x17C38
EBREAK = 0x00100073
DRET = 0x7B200073
SPIN = _jal_x0(0)
FENCE = 0x0FF0000F
NOP = addi(0, 0, 0)

CSR_FFLAGS, CSR_FCSR = 0x001, 0x003
CSR_VSTART, CSR_VXSAT, CSR_VXRM, CSR_VCSR = 0x008, 0x009, 0x00A, 0x00F
CSR_MSTATUS = 0x300
CSR_DCSR, CSR_DPC, CSR_DDATA = 0x7B0, 0x7B1, 0x7B4
CSR_VL, CSR_VTYPE, CSR_VLENB = 0xC20, 0xC21, 0xC22

DCSR_STEP = 4
CAUSE_HALTREQ, CAUSE_STEP = 3, 4
VT_E32_M1, VT_E32_M8, VT_E64_M8 = 0x10, 0x13, 0x1B
OV_NAMES = {
    OV_CHK: "OV_CHK",
    OV_CAP_MV: "OV_CAP_MV",
    OV_RD0: "OV_RD0",
    OV_ST1: "OV_ST1",
    OV_ST2: "OV_ST2",
    OV_REDUCE: "OV_REDUCE",
    OV_OUT: "OV_OUT",
}


# ---------------------------------------------------------------------------
# Encoders
# ---------------------------------------------------------------------------


def lui(rd: int, imm20: int) -> int:
    """Encode LUI."""
    return ((imm20 & 0xFFFFF) << 12) | (rd << 7) | 0x37


def slli(rd: int, rs: int, shamt: int) -> int:
    """Encode SLLI."""
    return (shamt << 20) | (rs << 15) | (1 << 12) | (rd << 7) | 0x13


def srli(rd: int, rs: int, shamt: int) -> int:
    """Encode SRLI."""
    return (shamt << 20) | (rs << 15) | (5 << 12) | (rd << 7) | 0x13


def li(rd: int, value: int) -> list[int]:
    """Load a constant below 2**32, zero-extended."""
    upper = (value + 0x800) >> 12
    low = value - (upper << 12)
    words = [lui(rd, upper), addi(rd, rd, low)] if upper else [addi(rd, 0, low)]
    if value >= 1 << 31:
        words += [slli(rd, rd, 32), srli(rd, rd, 32)]
    return words


def csr_type(low: int) -> int:
    """Include the read-only Zvvm lambda field in legal vtype values."""
    if any(
        os.environ.get(f"FROST_VECTOR_ZVVM_{key}") == "1"
        for key in ("STATE", "TILE", "INT", "BF16")
    ):
        sew = (low >> 3) & 7
        return low | ((3 if sew == 0 else 2 if sew == 1 else 1) << 60)
    return low


def vsetvli(rd: int, rs1: int, vtype: int) -> int:
    """Encode VSETVLI with vtype immediate ``vtype``."""
    return (vtype << 20) | (rs1 << 15) | (7 << 12) | (rd << 7) | 0x57


def op_v(funct6: int, vs2: int, vs1: int, funct3: int, vd: int) -> int:
    """Encode an unmasked OP-V instruction."""
    return (
        (funct6 << 26)
        | (1 << 25)
        | (vs2 << 20)
        | (vs1 << 15)
        | (funct3 << 12)
        | (vd << 7)
        | 0x57
    )


def enc_vadd_vv(vd: int, vs2: int, vs1: int) -> int:
    """Encode VADD.VV."""
    return op_v(0x00, vs2, vs1, 0, vd)


def enc_vsadd_vv(vd: int, vs2: int, vs1: int) -> int:
    """Encode VSADD.VV."""
    return op_v(0x21, vs2, vs1, 0, vd)


def enc_vfdiv_vv(vd: int, vs2: int, vs1: int) -> int:
    """Encode VFDIV.VV."""
    return op_v(0x20, vs2, vs1, 1, vd)


def enc_vle64(vd: int, rs1: int) -> int:
    """Encode VLE64.V."""
    return (1 << 25) | (rs1 << 15) | (7 << 12) | (vd << 7) | 0x07


def enc_vse64(vs3: int, rs1: int) -> int:
    """Encode VSE64.V."""
    return (1 << 25) | (rs1 << 15) | (7 << 12) | (vs3 << 7) | 0x27


def enc_vlse32(vd: int, rs1: int, rs2: int) -> int:
    """Encode VLSE32.V vd, (rs1), rs2, an element-run strided load."""
    return (
        (2 << 26) | (1 << 25) | (rs2 << 20) | (rs1 << 15) | (6 << 12) | (vd << 7) | 0x07
    )


def cbo_flush(rs1: int) -> int:
    """Encode CBO.FLUSH."""
    return (2 << 20) | (rs1 << 15) | (2 << 12) | 0x0F


def csrr(rd: int, number: int) -> int:
    """Encode CSRRS rd, number, x0."""
    return csr(rd, 0, number, 2)


def csrw(number: int, rs: int) -> int:
    """Encode CSRRW x0, number, rs."""
    return csr(0, rs, number, 1)


def csrwi(number: int, imm: int) -> int:
    """Encode CSRRWI x0, number, imm."""
    return csr(0, imm, number, 5)


def sext32(value: int) -> int:
    """Sign-extend a 32-bit value to 64 bits."""
    value &= 0xFFFFFFFF
    return value | (0xFFFFFFFF00000000 if value >> 31 else 0)


class Code:
    """Straight-line program that records the PC of each named step."""

    def __init__(self, base: int) -> None:
        """Start an empty program at ``base``."""
        self.base = base
        self.words: list[int] = []
        self.pc: dict[str, int] = {}

    def put(self, name: str, *words: int) -> None:
        """Append words under ``name``."""
        self.pc[name] = self.base + 4 * len(self.words)
        self.words.extend(words)

    def stream(self, upto: str) -> list[int]:
        """Return every PC before ``upto``, in program order."""
        return [self.base + 4 * i for i in range((self.pc[upto] - self.base) // 4)]


def pattern(seed: int, size: int) -> bytes:
    """Return deterministic, position-dependent data."""
    return bytes((seed + i * 37 + (i >> 3) * 11) & 0xFF for i in range(size))


def words32(data: bytes) -> list[int]:
    """Split little-endian data into 32-bit words."""
    return [int.from_bytes(data[i : i + 4], "little") for i in range(0, len(data), 4)]


# ---------------------------------------------------------------------------
# Debug requester and recorder
# ---------------------------------------------------------------------------


class Bench:
    """One System with a debug requester, a retirement recorder and probes."""

    def __init__(self, dut: Any, boot: int = 0x1000) -> None:
        """Place the Debug ROM words and attach the per-cycle recorder."""
        self.dut = dut
        self.s = System(dut, boot=boot, coherence=True)
        self.cpu = dut.hart.cpu_inst
        self.unit = self.cpu.gen_vector_unit.u_vec_unit
        self.retired: list[int] = []
        self.ddata: list[int] = []
        self.entries: list[dict[str, int]] = []
        self.shield_runs: list[int] = []
        self.shield_now = 0
        self.pulses = {"fp": 0, "vxsat": 0}
        self.fp_flags_seen = 0
        self.s.program([SPIN], PARK)
        self.s.program([EBREAK], IMPEBREAK)
        self.s.program([DRET], RESUME)
        self.s.before_edge = self._observe

    def _observe(self) -> None:
        """Record retirement, ddata writes and Debug Mode entries before each edge."""
        d = self.dut
        if int(d.i_rst.value):
            return  # The previous run may still retire through reset cycles.
        assert not int(d.o_dbg_cmd_err.value), "debug command raised an exception"
        if int(d.o_dbg_data_we.value):
            self.ddata.append(int(d.o_dbg_data_wdata.value))
        in_debug = int(d.o_debug_mode.value)
        if not in_debug:
            self.retired.extend(self.s.committed_pcs())
        if int(self.unit.o_fp_flags_valid.value):
            self.pulses["fp"] += 1
            self.fp_flags_seen |= int(self.unit.o_fp_flags.value)
        if int(self.unit.o_vxsat_set.value):
            self.pulses["vxsat"] += 1
        shield = int(self.unit.o_vmem_head_shield.value)
        if shield:
            self.shield_now += 1
        elif self.shield_now:
            self.shield_runs.append(self.shield_now)
            self.shield_now = 0
        if not in_debug and int(self.cpu.trap_taken.value):
            if int(self.cpu.trap_to_d.value):
                self.entries.append(
                    {
                        "cycle": self.s.cycle,
                        "shield": shield,
                        "vstart": int(self.cpu.csr_vec_vstart.value),
                    }
                )
                assert not shield, "Debug Mode entered with the vector head shield up"

    async def start(self, *, haltreq: bool = False) -> None:
        """Reset the hart, optionally holding haltreq through reset release."""
        await self.s.reset(haltreq=haltreq)

    async def step(self, cycles: int = 1) -> None:
        """Advance ``cycles`` clock cycles."""
        for _ in range(cycles):
            await self.s.step()

    async def until(self, cond: Callable[[], Any], limit: int, what: str) -> int:
        """Step until ``cond`` holds, returning the cycles taken."""
        for taken in range(limit + 1):
            if cond():
                return taken
            await self.s.step()
        raise AssertionError(f"{what} not seen within {limit} cycles")

    def parked(self) -> bool:
        """Return whether the hart sits in the Debug ROM loop."""
        return bool(int(self.dut.o_dbg_parked.value))

    async def halt(self, limit: int = 4000) -> None:
        """Hold haltreq until the hart parks, then release it."""
        self.dut.i_dbg_haltreq.value = 1
        await self.until(self.parked, limit, "park after haltreq")
        self.dut.i_dbg_haltreq.value = 0

    def state(self) -> dict[str, int]:
        """Sample the architectural debug state of the parked hart."""
        return {
            "dpc": int(self.cpu.csr_dpc.value),
            "vstart": int(self.cpu.csr_vec_vstart.value),
            "vl": int(self.cpu.csr_vec_vl.value),
            "shield": int(self.unit.o_vmem_head_shield.value),
            "idle": int(self.unit.o_idle.value),
        }

    async def go(self, addr: int, limit: int = 2000) -> None:
        """Present GO at ``addr`` and hold it through the acceptance edge."""
        d = self.dut
        d.i_dbg_go_addr.value = addr
        d.i_dbg_go.value = 1
        for _ in range(limit):
            taken = int(d.o_dbg_go_taken.value)
            await self.s.step()
            if taken:
                d.i_dbg_go.value = 0
                return
        raise AssertionError(f"GO at {addr:#x} was not taken")

    async def progbuf(
        self, insns: list[int], data: int = 0, limit: int = 4000
    ) -> list[int]:
        """Run program-buffer words and return the values they wrote to ddata."""
        assert 0 < len(insns) <= 8
        self.s.program(insns + ([EBREAK] if len(insns) < 8 else []), PROGBUF)
        self.dut.i_dbg_data.value = data
        mark = len(self.ddata)
        await self.go(PROGBUF)
        await self.until(self.parked, limit, "program buffer to re-park")
        assert not int(self.dut.o_dbg_cmd_err.value)
        return self.ddata[mark:]

    async def read_csrs(self, *numbers: int) -> list[int]:
        """Read CSRs from Debug Mode, four per program-buffer run."""
        values: list[int] = []
        for first in range(0, len(numbers), 4):
            insns: list[int] = []
            for reg, number in zip((28, 29, 30, 31), numbers[first : first + 4]):
                insns += [csrr(reg, number), csrw(CSR_DDATA, reg)]
            got = await self.progbuf(insns)
            assert len(got) == len(insns) // 2, got
            values += got
        return values

    async def resume(self, limit: int = 2000) -> None:
        """Leave Debug Mode through the DRET word."""
        await self.go(RESUME)
        await self.until(
            lambda: not int(self.dut.o_debug_mode.value), limit, "DRET to leave Debug"
        )

    async def single_step(self) -> dict[str, int]:
        """Resume with dcsr.step set and return the state at the next halt."""
        before = len(self.retired)
        await self.resume()
        await self.until(self.parked, 20000, "single-step halt")
        state = self.state()
        state["retired"] = len(self.retired) - before
        return state

    async def drain(self, limit: int = 400) -> None:
        """Wait for the vector unit to report idle while parked."""
        await self.until(lambda: int(self.unit.o_idle.value), limit, "vector idle")

    def check_stream(self, code: Code, upto: str) -> None:
        """Require the retirement stream to match the program before ``upto``."""
        want = code.stream(upto)
        got = self.retired[: len(want)]
        assert got == want[: len(got)], (
            [hex(x) for x in got],
            [hex(x) for x in want[: len(got)]],
        )


def check_precise(bench: Bench, code: Code) -> dict[str, int]:
    """Check dpc against the retirement stream for a straight-line program."""
    state = bench.state()
    count = len(bench.retired)
    want = [code.base + 4 * i for i in range(count)]
    assert bench.retired == want, [hex(x) for x in bench.retired]
    assert state["dpc"] == code.base + 4 * count, (hex(state["dpc"]), count)
    return state


# ---------------------------------------------------------------------------
# Case 1: halt and single step across the vector memory head shield
# ---------------------------------------------------------------------------

SRC = DDR + 0x10F80  # 256 bytes straddling a 4 KiB page boundary
DST_A = DDR + 0x20F80
DST_B = DDR + 0x30F80
SRC_DATA = pattern(0x31, 256)


def shield_code(boot: int, strided: bool) -> Code:
    """Load v8..v15 across two pages, double them, store both groups, flush.

    ``strided`` replaces vle32.v by the equivalent four-byte-stride vlse32.v,
    which the head unit executes as an element run that keeps the shield up
    for as long as the DDR reads take.
    """
    c = Code(boot)
    c.put("mmio", lui(1, MMIO >> 12))
    c.put("vs", addi(2, 0, 0x600), csrw(CSR_MSTATUS, 2))
    c.put("ptrs", *li(10, SRC), *li(11, DST_A), *li(12, DST_B), addi(14, 0, 4))
    c.put("vset", addi(5, 0, 64), vsetvli(0, 5, VT_E32_M8))
    c.put("vle", enc_vlse32(8, 10, 14) if strided else enc_vle32(8, 10))
    c.put("vadd", enc_vadd_vv(16, 8, 8))
    c.put("vse_a", enc_vse32(16, 11))
    c.put("vse_b", enc_vse32(8, 12))
    c.put("fence", FENCE)
    for name, base in (("flush_a", 11), ("flush_b", 12)):
        for k in range(4):
            c.put(f"{name}{k}", addi(13, base, 64 * k), cbo_flush(13))
    c.put("fence2", FENCE)
    c.put("vstart", csrr(6, CSR_VSTART), store(6, 1, 0x20, 3))
    c.put("done", addi(7, 0, 1), store(7, 1, 8, 3))
    c.put("spin", SPIN)
    return c


def shield_bench(dut: Any, strided: bool = False) -> tuple[Bench, Code]:
    """Build the case 1 program with slow DDR reads so the shield stays up."""
    bench = Bench(dut)
    code = shield_code(bench.s.boot, strided)
    bench.s.program(code.words, code.base)
    bench.s.memory.update(enumerate(SRC_DATA, SRC))
    bench.s.read_delay = lambda addr: 40 if addr >= DDR else 9
    return bench, code


async def finish_shield(bench: Bench, code: Code) -> None:
    """Run to the completion marker and check v8..v15 and the doubled group."""
    s = bench.s
    await s.until_write(DONE)
    await bench.step(600)
    values = {addr: value for _, addr, value in s.effects}
    assert values[MMIO + 0x20] == 0, "vstart left nonzero"
    mem = [s.memory.get(DST_B + i, 0) for i in range(256)]
    assert bytes(mem) == SRC_DATA, "v8..v15 differ from the DDR source"
    doubled = [(2 * w) & 0xFFFFFFFF for w in words32(SRC_DATA)]
    got = words32(bytes(s.memory.get(DST_A + i, 0) for i in range(256)))
    assert got == doubled, "vadd.vv result differs"
    assert bench.retired[: len(code.stream("spin"))] == code.stream("spin")


async def halt_in_shield(dut: Any, age: int, strided: bool) -> dict[str, int]:
    """Assert haltreq ``age`` cycles into the head shield of the v8 load."""
    bench, code = shield_bench(dut, strided)
    await bench.start()
    await bench.until(
        lambda: int(bench.unit.o_vmem_head_shield.value), 4000, "head shield"
    )
    assert code.pc["vle"] not in bench.retired
    await bench.step(age)
    assert int(bench.unit.o_vmem_head_shield.value), "shield dropped before haltreq"
    assert bench.shield_now >= age
    dut.i_dbg_haltreq.value = 1
    await bench.until(bench.parked, 4000, "park")
    dut.i_dbg_haltreq.value = 0
    state = check_precise(bench, code)
    assert bench.shield_runs and bench.shield_runs[0] >= (20 if strided else 4)
    # The halt may not land inside the shield: it takes at the load itself
    # with the elements already written reported in vstart, or after the load
    # retired with vstart zero.
    assert code.pc["vle"] <= state["dpc"] <= code.pc["vse_a"], hex(state["dpc"])
    mid_load = state["dpc"] == code.pc["vle"]
    if not mid_load:
        assert code.pc["vle"] in bench.retired
    assert state["shield"] == 0
    await bench.drain()
    dcsr, vstart, vl, vtype = await bench.read_csrs(
        CSR_DCSR, CSR_VSTART, CSR_VL, CSR_VTYPE
    )
    (mstatus,) = await bench.read_csrs(CSR_MSTATUS)
    assert (dcsr >> 6) & 7 == CAUSE_HALTREQ, hex(dcsr)
    assert (vl, vtype) == (64, csr_type(VT_E32_M8))
    # csr_file writes the interrupted element index two cycles after the
    # entry, so vstart is only compared once the program buffer has run.
    settled = bench.state()
    assert vstart == settled["vstart"], (vstart, settled)
    assert settled["dpc"] == state["dpc"] and settled["shield"] == 0
    assert 0 <= vstart < (64 if mid_load else 1), vstart
    dut._log.info(
        "haltreq at shield age %d (strided=%s): runs=%s dpc=%#x vstart=%d",
        age,
        strided,
        bench.shield_runs,
        state["dpc"],
        vstart,
    )
    assert (mstatus >> 9) & 3 == 3, "mstatus.VS not Dirty"
    assert len(bench.entries) == 1 and bench.entries[0]["shield"] == 0
    if mid_load and vstart:
        # An interrupted load reports the elements it finished: element 0 is
        # in v8. Read it with vstart cleared, then put vstart back.
        (elem0,) = await bench.progbuf(
            [
                csrwi(CSR_VSTART, 0),
                enc_vmv_xs(8, 28),
                csrw(CSR_DDATA, 28),
                addi(29, 0, vstart),
                csrw(CSR_VSTART, 29),
            ]
        )
        assert elem0 == sext32(words32(SRC_DATA)[0]), hex(elem0)
        assert (await bench.read_csrs(CSR_VSTART)) == [vstart]
    await bench.resume()
    await finish_shield(bench, code)
    return {
        "age": age,
        "strided": int(strided),
        "run": bench.shield_runs[0],
        "vstart": settled["vstart"],
        "dpc_next": int(state["dpc"] > code.pc["vle"]),
    }


async def step_through_shield(dut: Any, strided: bool) -> dict[str, int]:
    """Single-step from reset across the v8 load, vadd.vv and vse32.v."""
    bench, code = shield_bench(dut, strided)
    await bench.start(haltreq=True)
    await bench.until(bench.parked, 4000, "park at reset")
    dut.i_dbg_haltreq.value = 0
    assert bench.state()["dpc"] == code.base and not bench.retired
    await bench.progbuf([csr(0, DCSR_STEP, CSR_DCSR, 6)])  # csrrsi x0, dcsr, 4
    last = (code.pc["vse_a"] - code.base) // 4
    shields: dict[str, int] = {}
    names = {code.pc[k]: k for k in ("vle", "vadd", "vse_a")}
    for index in range(last + 1):
        pc = code.base + 4 * index
        runs = len(bench.shield_runs)
        state = await bench.single_step()
        assert state["retired"] == 1, (hex(pc), state)
        assert state["dpc"] == pc + 4, (hex(pc), hex(state["dpc"]))
        assert state["vstart"] == 0 and state["shield"] == 0, (hex(pc), state)
        assert bench.retired[-1] == pc
        if pc in names:
            dcsr = (await bench.read_csrs(CSR_DCSR))[0]
            assert (dcsr >> 6) & 7 == CAUSE_STEP and dcsr & DCSR_STEP, hex(dcsr)
            await bench.drain()
            if names[pc] != "vadd":
                # Single-step arms the take, so an element run drops the shield
                # between elements: count the shielded cycles of the step.
                new = bench.shield_runs[runs:]
                assert new, (names[pc], bench.shield_runs)
                shields[names[pc]] = sum(new)
                floor = 20 if strided and names[pc] == "vle" else 3
                assert sum(new) >= floor, (names[pc], new)
                assert strided or len(new) == 1, new
            else:
                assert len(bench.shield_runs) == runs
    dut._log.info("single-step shield runs: %s", shields)
    await bench.progbuf([csr(0, DCSR_STEP, CSR_DCSR, 7)])  # csrrci x0, dcsr, 4
    await bench.resume()
    await finish_shield(bench, code)
    return shields


@cocotb.test()
async def halt_and_step_during_vmem_head_shield(dut: Any) -> None:
    """Park and step around a slow two-page vle32.v and keep v8..v15 exact."""
    results = [
        await halt_in_shield(dut, age, strided)
        for strided, age in ((False, 1), (False, 3), (True, 1), (True, 12))
    ]
    shields = [await step_through_shield(dut, strided) for strided in (False, True)]
    dut._log.info("halt trials %s, step shields %s", results, shields)
    assert all(set(per_step) == {"vle", "vse_a"} for per_step in shields)
    assert shields[1]["vle"] >= 20


# ---------------------------------------------------------------------------
# Case 2: halt while retired vector flags are still draining
# ---------------------------------------------------------------------------

FA, FB, SA, SB = DDR + 0x1000, DDR + 0x1040, DDR + 0x1080, DDR + 0x10C0
RES_F, RES_S = DDR + 0x2000, DDR + 0x2040
F_NUM = [1.0, 2.0, 1.0, 5.0, 4.0, 9.0, 7.0, 6.0]
F_DEN = [3.0, 1.0, 0.0, 1.0, 2.0, 3.0, 7.0, 2.0]
S_A = [0x7FFFFFFF, 1, 2, 3, 0x80000000, 0xFFFFFFFF, 5, 6]
S_B = [1, 1, 1, 1, 0xFFFFFFFF, 1, 5, 6]
FFLAGS_NX, FFLAGS_DZ = 0x01, 0x08


def f32(value: float) -> int:
    """Return the IEEE single bit pattern of ``value``."""
    return int.from_bytes(struct.pack("<f", value), "little")


def fdiv_words() -> list[int]:
    """Return the expected vfdiv.vv result words (division by zero gives +inf)."""
    return [
        0x7F800000 if den == 0.0 else f32(num / den)
        for num, den in zip(F_NUM, F_DEN, strict=True)
    ]


def sadd_words() -> list[int]:
    """Return the expected signed saturating sums."""
    out = []
    for a, b in zip(S_A, S_B, strict=True):
        total = (a - (a >> 31 << 32)) + (b - (b >> 31 << 32))
        out.append(max(-(1 << 31), min((1 << 31) - 1, total)) & 0xFFFFFFFF)
    return out


def flag_code(boot: int) -> Code:
    """Divide with inexact and divide-by-zero lanes, then add with saturation."""
    c = Code(boot)
    c.put("mmio", lui(1, MMIO >> 12))
    c.put("fsvs", *li(2, 0x6600), csrw(CSR_MSTATUS, 2))
    c.put(
        "ptrs",
        *li(10, FA),
        *li(11, FB),
        *li(12, SA),
        *li(13, SB),
        *li(14, RES_F),
        *li(15, RES_S),
    )
    c.put("vset", addi(5, 0, 8), vsetvli(0, 5, VT_E32_M1))
    c.put(
        "loads",
        enc_vle32(8, 10),
        enc_vle32(9, 11),
        enc_vle32(13, 12),
        enc_vle32(14, 13),
    )
    c.put("div", enc_vfdiv_vv(10, 8, 9))
    c.put("sat", enc_vsadd_vv(12, 13, 14))
    c.put("rdf", csrr(6, CSR_FFLAGS), store(6, 1, 0x28, 3))
    c.put("rdx", csrr(7, CSR_VXSAT), store(7, 1, 0x30, 3))
    c.put("vst", enc_vse32(10, 14), enc_vse32(12, 15))
    c.put("fence", FENCE, cbo_flush(14), cbo_flush(15), FENCE)
    c.put("done", addi(8, 0, 1), store(8, 1, 8, 3))
    c.put("spin", SPIN)
    return c


def flag_bench(dut: Any) -> tuple[Bench, Code]:
    """Build the case 2 program and its operands."""
    bench = Bench(dut)
    code = flag_code(bench.s.boot)
    bench.s.program(code.words, code.base)
    for base, words in (
        (FA, [f32(x) for x in F_NUM]),
        (FB, [f32(x) for x in F_DEN]),
        (SA, S_A),
        (SB, S_B),
    ):
        bench.s.memory.update(
            enumerate(b"".join(w.to_bytes(4, "little") for w in words), base)
        )
    return bench, code


async def flag_trial(dut: Any, kind: str, mode: str, delay: int) -> str:
    """Assert haltreq ``delay`` cycles after the retirement or flag pulse of one op."""
    bench, code = flag_bench(dut)
    await bench.start()
    op = code.pc["div" if kind == "fp" else "sat"]
    pulse = bench.unit.o_fp_flags_valid if kind == "fp" else bench.unit.o_vxsat_set
    if mode == "retire":
        await bench.until(lambda: op in bench.retired, 6000, "op retirement")
    else:
        await bench.until(lambda: int(pulse.value), 6000, "flag pulse")
    await bench.step(delay)
    if int(pulse.value):
        phase = "pulse"
    elif bench.pulses[kind] == 0:
        phase = "pending"
    else:
        phase = "after"
    pending_bit = (
        int(bench.unit.o_csr_pending.value) >> (1 if kind == "fp" else 0)
    ) & 1
    dut.i_dbg_haltreq.value = 1
    await bench.until(bench.parked, 4000, "park")
    dut.i_dbg_haltreq.value = 0
    check_precise(bench, code)
    fcsr, fflags, vxsat = await bench.read_csrs(CSR_FCSR, CSR_FFLAGS, CSR_VXSAT)
    want_f = (FFLAGS_NX | FFLAGS_DZ) if code.pc["div"] in bench.retired else 0
    want_x = 1 if code.pc["sat"] in bench.retired else 0
    tag = f"{kind}/{mode}+{delay}/{phase}"
    assert (fcsr, fflags, vxsat) == (want_f, want_f, want_x), (
        tag,
        (fcsr, fflags, vxsat),
        (want_f, want_f, want_x),
    )
    await bench.resume()
    await bench.s.until_write(DONE)
    await bench.step(400)
    values = {addr: value for _, addr, value in bench.s.effects}
    assert values[MMIO + 0x28] == FFLAGS_NX | FFLAGS_DZ, (tag, values)
    assert values[MMIO + 0x30] == 1, (tag, values)
    assert bench.fp_flags_seen == FFLAGS_NX | FFLAGS_DZ, (tag, bench.fp_flags_seen)
    assert bench.pulses["fp"] >= 1 and bench.pulses["vxsat"] >= 1, bench.pulses
    got_f = words32(bytes(bench.s.memory.get(RES_F + i, 0) for i in range(32)))
    got_s = words32(bytes(bench.s.memory.get(RES_S + i, 0) for i in range(32)))
    assert got_f == fdiv_words(), (tag, [hex(x) for x in got_f])
    assert got_s == sadd_words(), (tag, [hex(x) for x in got_s])
    assert bench.retired[: len(code.stream("spin"))] == code.stream("spin"), tag
    dut._log.info(
        "%s pending_bit=%d park dpc=%#x flags=%s",
        tag,
        pending_bit,
        bench.state()["dpc"],
        (fcsr, vxsat),
    )
    return f"{kind}:{phase}:{pending_bit}"


@cocotb.test()
async def halt_during_fp_and_vxsat_drain(dut: Any) -> None:
    """Park around vfdiv.vv and vsadd.vv flag pulses and keep every flag."""
    plan = [
        ("fp", "retire", 0),
        ("fp", "retire", 3),
        ("fp", "retire", 8),
        ("fp", "retire", 16),
        ("fp", "pulse", 0),
        ("fp", "pulse", 1),
        ("fp", "pulse", 5),
        ("vxsat", "retire", 0),
        ("vxsat", "retire", 2),
        ("vxsat", "pulse", 0),
        ("vxsat", "pulse", 1),
        ("vxsat", "pulse", 4),
    ]
    seen = [await flag_trial(dut, kind, mode, delay) for kind, mode, delay in plan]
    dut._log.info("flag trial phases: %s", seen)
    for kind in ("fp", "vxsat"):
        phases = {x.split(":")[1] for x in seen if x.startswith(kind + ":")}
        assert phases >= {"pending", "pulse"}, (kind, phases)


# ---------------------------------------------------------------------------
# Case 3: halt while the off-head unit executes vmv.x.s and vcpop.m
# ---------------------------------------------------------------------------

OV_A, OV_B, OV_M = DDR + 0x3000, DDR + 0x3040, DDR + 0x3080
OV_A_WORDS = [0x92345678, 1, 2, 3, 4, 5, 6, 7]
OV_B_WORDS = [0x00000F55, 10, 20, 30, 40, 50, 60, 70]
OV_M_WORDS = [0x000000AB, 0xFFFFFFFF, 0, 1, 2, 3, 4, 5]
OV_SENTINEL5, OV_SENTINEL6 = 8, 0x555
OV_SUM0 = (OV_A_WORDS[0] + OV_B_WORDS[0]) & 0xFFFFFFFF
OV_X5 = sext32(OV_SUM0)
OV_X6 = bin((OV_SUM0 & 0xFF) & (OV_M_WORDS[0] & 0xFF)).count("1")


def ov_code(boot: int) -> Code:
    """Add two groups, then read element 0 and a masked population count."""
    c = Code(boot)
    c.put("mmio", lui(1, MMIO >> 12))
    c.put("vs", addi(2, 0, 0x600), csrw(CSR_MSTATUS, 2))
    c.put("ptrs", *li(10, OV_A), *li(11, OV_B), *li(12, OV_M))
    c.put("vset", addi(5, 0, OV_SENTINEL5), vsetvli(0, 5, VT_E32_M1))
    c.put("sent", addi(6, 0, OV_SENTINEL6))
    c.put("loads", enc_vle32(16, 10), enc_vle32(24, 11), enc_vle32(0, 12))
    c.put("vadd", enc_vadd_vv(8, 16, 24))
    c.put("vmv", enc_vmv_xs(8, 5))
    c.put("vcpop", enc_vcpop_m(8, vm=0, rd=6))
    c.put("out", store(5, 1, 0x10, 3), store(6, 1, 0x18, 3))
    c.put("done", addi(7, 0, 1), store(7, 1, 8, 3))
    c.put("spin", SPIN)
    return c


def ov_bench(dut: Any) -> tuple[Bench, Code]:
    """Build the case 3 program and operands."""
    bench = Bench(dut)
    code = ov_code(bench.s.boot)
    bench.s.program(code.words, code.base)
    for base, words in ((OV_A, OV_A_WORDS), (OV_B, OV_B_WORDS), (OV_M, OV_M_WORDS)):
        bench.s.memory.update(
            enumerate(b"".join(w.to_bytes(4, "little") for w in words), base)
        )
    return bench, code


async def ov_trial(dut: Any, op: str, ov_state: int, delay: int) -> str:
    """Assert haltreq ``delay`` cycles after the unit enters ``ov_state`` for ``op``."""
    bench, code = ov_bench(dut)
    unit = bench.unit
    await bench.start()
    # The off-head unit takes vmv.x.s and then vcpop.m back to back, so the
    # instruction is told apart by counting entries into OV_CHK.
    entries, prev = 0, OV_IDLE
    for _ in range(6000):
        now = int(unit.ov_state_q.value)
        entries += int(now == OV_CHK and prev != OV_CHK)
        prev = now
        if entries == (1 if op == "vmv" else 2) and now == ov_state:
            break
        assert entries <= (1 if op == "vmv" else 2), "state passed before the halt"
        await bench.step()
    else:
        raise AssertionError(f"{OV_NAMES[ov_state]} of {op} not seen")
    await bench.step(delay)
    at_halt = int(unit.ov_state_q.value)
    dut.i_dbg_haltreq.value = 1
    await bench.until(bench.parked, 4000, "park")
    dut.i_dbg_haltreq.value = 0
    check_precise(bench, code)
    tag = f"{op}/{OV_NAMES[ov_state]}+{delay}"
    # The off-head unit must drain with no completion left to write back.
    await bench.step(3)
    for _ in range(40):
        assert int(unit.ov_state_q.value) == OV_IDLE, tag
        assert not (int(unit.ov_complete.value) >> 80) & 1, f"{tag}: late completion"
        await bench.step()
    x5, x6 = await bench.progbuf([csrw(CSR_DDATA, 5), csrw(CSR_DDATA, 6)])
    want5 = OV_X5 if code.pc["vmv"] in bench.retired else OV_SENTINEL5
    want6 = OV_X6 if code.pc["vcpop"] in bench.retired else OV_SENTINEL6
    assert (x5, x6) == (want5, want6), (tag, hex(x5), hex(x6), hex(want5), hex(want6))
    mid_flight = int(code.pc["vmv" if op == "vmv" else "vcpop"] not in bench.retired)
    await bench.resume()
    await bench.s.until_write(DONE)
    await bench.step(100)
    writes = [(addr, value) for _, addr, value in bench.s.effects]
    assert writes.count((MMIO + 0x10, OV_X5)) == 1, (tag, writes)
    assert writes.count((MMIO + 0x18, OV_X6)) == 1, (tag, writes)
    assert [a for a, _ in writes if a in (MMIO + 0x10, MMIO + 0x18)] == [
        MMIO + 0x10,
        MMIO + 0x18,
    ], (tag, writes)
    assert bench.retired[: len(code.stream("spin"))] == code.stream("spin"), tag
    dut._log.info(
        "%s at_halt=%s entry_cycle=%d x5=%#x x6=%d mid_flight=%d",
        tag,
        OV_NAMES.get(at_halt, at_halt),
        bench.entries[0]["cycle"],
        x5,
        x6,
        mid_flight,
    )
    return f"{op}:{OV_NAMES[ov_state]}:{mid_flight}"


@cocotb.test()
async def halt_during_active_ov_state_q(dut: Any) -> None:
    """Park in every off-head unit state and resume with exact x5 and x6."""
    plan = [
        ("vmv", OV_CHK, 0),
        ("vmv", OV_CAP_MV, 0),
        ("vmv", OV_CAP_MV, 1),
        ("vmv", OV_OUT, 0),
        ("vcpop", OV_CHK, 0),
        ("vcpop", OV_RD0, 0),
        ("vcpop", OV_RD0, 1),
        ("vcpop", OV_ST1, 0),
        ("vcpop", OV_ST2, 0),
        ("vcpop", OV_REDUCE, 0),
        ("vcpop", OV_OUT, 0),
    ]
    seen = [await ov_trial(dut, op, st, delay) for op, st, delay in plan]
    dut._log.info("off-head trial results: %s", seen)
    assert sum(int(x.endswith(":1")) for x in seen) >= 6, seen


# ---------------------------------------------------------------------------
# Case 4: program-buffer vector CSR access and vector execution
# ---------------------------------------------------------------------------

PA, PB, PR = DDR + 0x4000, DDR + 0x4040, DDR + 0x4080
PA_WORDS = [0x123456F0, 0x01010101, 0xFFFFFFFF, 7, 8, 9, 10, 0x80000000]
PB_WORDS = [0x0000000A, 0x02020202, 1, 70, 80, 90, 100, 0x80000000]
X5_SENTINEL = 0x5A5A5A5A
VS_SHIFT = 9


def progbuf_code(boot: int) -> Code:
    """Load v20 and v21, idle through a nop sled, then use them and report state."""
    c = Code(boot)
    c.put("mmio", lui(1, MMIO >> 12))
    c.put("vs", *li(2, 0x200), csrw(CSR_MSTATUS, 2))
    c.put("ptrs", *li(10, PA), *li(11, PB), *li(14, PR))
    c.put("vset", addi(5, 0, 8), vsetvli(0, 5, VT_E32_M1))
    c.put("loads", enc_vle32(20, 10), enc_vle32(21, 11))
    c.put("sent", *li(5, X5_SENTINEL))
    c.put("sled", *[NOP] * 48)
    c.put("final", enc_vadd_vv(22, 20, 21), enc_vse32(22, 14))
    for index, number in enumerate(
        (CSR_VL, CSR_VTYPE, CSR_VSTART, CSR_VXSAT, CSR_VXRM)
    ):
        c.put(f"rd{index}", csrr(15, number), store(15, 1, 0x50 + 8 * index, 3))
    c.put("x5", store(5, 1, 0x78, 3))
    c.put("fence", FENCE, cbo_flush(14), FENCE)
    c.put("done", addi(7, 0, 1), store(7, 1, 8, 3))
    c.put("spin", SPIN)
    return c


@cocotb.test()
async def progbuf_vector_exec_and_csr_rw(dut: Any) -> None:
    """Use vector CSRs and instructions from the program buffer, then resume."""
    bench = Bench(dut)
    code = progbuf_code(bench.s.boot)
    bench.s.program(code.words, code.base)
    for base, words in ((PA, PA_WORDS), (PB, PB_WORDS)):
        bench.s.memory.update(
            enumerate(b"".join(w.to_bytes(4, "little") for w in words), base)
        )
    await bench.start()
    await bench.until(
        lambda: code.pc["sled"] + 40 in bench.retired, 6000, "sled to fill the pipe"
    )
    await bench.halt()
    check_precise(bench, code)
    await bench.drain()
    # 1. Baseline reads: vl, vtype, vlenb and vstart do not dirty the state.
    await bench.progbuf(  # mstatus.VS = Initial: clear both bits, set bit 9
        [
            addi(28, 0, 3 << VS_SHIFT),
            csr(0, 28, CSR_MSTATUS, 3),
            addi(28, 0, 1 << VS_SHIFT),
            csr(0, 28, CSR_MSTATUS, 2),
        ]
    )
    (mstatus,) = await bench.read_csrs(CSR_MSTATUS)
    assert (mstatus >> VS_SHIFT) & 3 == 1, hex(mstatus)
    vl, vtype, vlenb, vstart = await bench.read_csrs(
        CSR_VL, CSR_VTYPE, CSR_VLENB, CSR_VSTART
    )
    assert (vl, vtype, vlenb, vstart) == (8, csr_type(VT_E32_M1), 32, 0)
    vxsat, vxrm, vcsr = await bench.read_csrs(CSR_VXSAT, CSR_VXRM, CSR_VCSR)
    (mstatus,) = await bench.read_csrs(CSR_MSTATUS)
    assert (mstatus >> VS_SHIFT) & 3 == 1, "CSR reads dirtied mstatus.VS"
    saved = (vl, vtype, vstart, vxsat, vxrm, vcsr)
    # 2. Writes: each vector CSR round-trips and the first write dirties VS.
    await bench.progbuf([csrwi(CSR_VSTART, 3), csrwi(CSR_VXSAT, 1), csrwi(CSR_VXRM, 2)])
    vstart, vxsat, vxrm, vcsr = await bench.read_csrs(
        CSR_VSTART, CSR_VXSAT, CSR_VXRM, CSR_VCSR
    )
    assert (vstart, vxsat, vxrm, vcsr) == (3, 1, 2, 5)
    (mstatus,) = await bench.read_csrs(CSR_MSTATUS)
    assert (mstatus >> VS_SHIFT) & 3 == 3, "vector CSR writes left mstatus.VS clean"
    await bench.progbuf([csrwi(CSR_VCSR, 6)])  # vxrm 3, vxsat 0 through vcsr
    vxsat, vxrm, vcsr = await bench.read_csrs(CSR_VXSAT, CSR_VXRM, CSR_VCSR)
    assert (vxsat, vxrm, vcsr) == (0, 3, 6)
    await bench.progbuf([csrwi(CSR_VCSR, 5)])  # leave vxrm 2, vxsat 1 for the program
    # 3. Execute vector instructions: vsetvli, vadd.vv and vmv.x.s.
    (x5,) = await bench.progbuf([csrw(CSR_DDATA, 5)])
    assert x5 == X5_SENTINEL, hex(x5)
    sig = await bench.progbuf(
        [
            addi(28, 0, 32),
            vsetvli(29, 28, 0x00),  # e8, m1, vl = 32
            csrw(CSR_DDATA, 29),
            enc_vadd_vv(22, 20, 21),
            enc_vmv_xs(22, 5),
            csrw(CSR_DDATA, 5),
            csrr(31, CSR_VTYPE),
            csrw(CSR_DDATA, 31),
        ]
    )
    want_byte = ((PA_WORDS[0] & 0xFF) + (PB_WORDS[0] & 0xFF)) & 0xFF
    want_sig = want_byte | (0xFFFFFFFFFFFFFF00 if want_byte >> 7 else 0)
    assert sig == [32, want_sig, csr_type(0x00)], [hex(x) for x in sig]
    # 4. Restore x5, vtype, vl and vstart, then check every vector CSR.
    await bench.progbuf(li(5, X5_SENTINEL))
    await bench.progbuf(
        [addi(28, 0, saved[0]), vsetvli(0, 28, VT_E32_M1), csrwi(CSR_VSTART, saved[2])]
    )
    vl, vtype, vstart, vxsat, vxrm = await bench.read_csrs(
        CSR_VL, CSR_VTYPE, CSR_VSTART, CSR_VXSAT, CSR_VXRM
    )
    assert (vl, vtype, vstart) == saved[:3], (vl, vtype, vstart)
    assert (vxsat, vxrm) == (1, 2)
    assert len(bench.entries) == 1
    await bench.resume()
    await bench.s.until_write(DONE)
    await bench.step(400)
    values = {addr: value for _, addr, value in bench.s.effects}
    for index, want in enumerate((8, csr_type(VT_E32_M1), 0, 1, 2)):
        assert values[MMIO + 0x50 + 8 * index] == want, (index, values)
    assert values[MMIO + 0x78] == X5_SENTINEL, hex(values[MMIO + 0x78])
    got = words32(bytes(bench.s.memory.get(PR + i, 0) for i in range(32)))
    assert got == [
        (a + b) & 0xFFFFFFFF for a, b in zip(PA_WORDS, PB_WORDS, strict=True)
    ]
    assert bench.retired[: len(code.stream("spin"))] == code.stream("spin")
    dut._log.info(
        "program buffer signature %s, saved CSRs %s", [hex(x) for x in sig], saved
    )


# ---------------------------------------------------------------------------
# Case 5: CPU reset with outstanding vector line-client misses
# ---------------------------------------------------------------------------

SRC0, NEW0, DST1 = DDR + 0x50000, DDR + 0x70000, DDR + 0x60000
OLD_PAT = pattern(0x11, 256)
NEW_PAT = pattern(0xA7, 256)
NEW2_PAT = pattern(0x5C, 256)
POST_BOOT = 0x1800
RESET_CYCLES = 8


def pre_reset_code(boot: int) -> Code:
    """Issue one 256-byte vle64.v whose DDR sectors all miss, then spin."""
    c = Code(boot)
    c.put("mmio", lui(1, MMIO >> 12))
    c.put("vs", addi(2, 0, 0x600), csrw(CSR_MSTATUS, 2))
    c.put("ptrs", *li(10, SRC0))
    c.put("vset", addi(5, 0, 32), vsetvli(0, 5, VT_E64_M8))
    c.put("vle", enc_vle64(8, 10))
    c.put("spin", SPIN)
    return c


def post_reset_code(boot: int) -> Code:
    """Reload the same DDR source, load a new one, store both, flush, and report."""
    c = Code(boot)
    c.put("mmio", lui(1, MMIO >> 12))
    c.put("vs", addi(2, 0, 0x600), csrw(CSR_MSTATUS, 2))
    c.put("ptrs", *li(10, SRC0), *li(11, DST1), *li(12, NEW0))
    c.put(
        "scalar",
        load(20, 10, 0, 3),
        store(20, 1, 0x10, 3),
        load(21, 10, 0xF8, 3),
        store(21, 1, 0x18, 3),
    )
    c.put("vset", addi(5, 0, 32), vsetvli(0, 5, VT_E64_M8))
    c.put(
        "vec", enc_vle64(8, 10), enc_vse64(8, 11), enc_vle64(16, 12), enc_vse64(16, 10)
    )
    c.put("fence", FENCE)
    for name, base in (("flush_dst", 11), ("flush_src", 10)):
        for k in range(4):
            c.put(f"{name}{k}", addi(13, base, 64 * k), cbo_flush(13))
    c.put("fence2", FENCE)
    c.put("done", addi(7, 0, 1), store(7, 1, 8, 3))
    c.put("spin", SPIN)
    return c


async def reset_trial(dut: Any, early_replies: int) -> dict[str, int]:
    """Reset with six vector line misses outstanding; replies land late."""
    bench = Bench(dut)
    s = bench.s
    pre = pre_reset_code(s.boot)
    post = post_reset_code(POST_BOOT)
    s.program(pre.words, pre.base)
    s.program(post.words, post.base)
    s.memory.update(enumerate(OLD_PAT, SRC0))
    s.read_delay = lambda addr: 4000 if addr >= DDR else 9
    vmu = bench.unit.u_vmu
    await bench.start()
    await s.start_with_memory()  # the misses must reach the bus
    peak = 0
    for _ in range(3000):
        outstanding = bin(int(vmu.buf_valid_q.value)).count("1")
        peak = max(peak, outstanding)
        if outstanding >= 6:
            break
        await bench.step()
    else:
        raise AssertionError(f"only {peak} sectors outstanding")
    await bench.step(60)  # let every line request reach the AXI model
    assert bin(int(vmu.buf_valid_q.value)).count("1") == 6, "a sector completed early"
    assert not int(dut.o_axi_arvalid.value), "an address request is still pending"
    old_replies = sorted(s.reads)
    assert len(old_replies) >= 2, old_replies
    old_lines = {OLD_PAT[i : i + 64] for i in range(0, 256, 64)}
    assert {value.to_bytes(64, "little") for _, _, value, _ in old_replies} <= old_lines
    # The old replies carry OLD_PAT; the new generation must never see it.
    s.memory.update(enumerate(NEW_PAT, SRC0))
    s.memory.update(enumerate(NEW2_PAT, NEW0))
    s.read_delay = lambda addr: 12
    now = s.cycle
    dut.i_boot_addr.value = POST_BOOT
    dut.i_rst.value = 1
    during = [now + 2, now + 5][:early_replies]
    after = [
        now + RESET_CYCLES + 2 + 7 * i for i in range(len(old_replies) - len(during))
    ]
    s.reads = [
        (due, ident, value, status)
        for due, (_, ident, value, status) in zip(
            during + after, old_replies, strict=True
        )
    ]
    for _ in range(RESET_CYCLES):
        await s.step()
    dut.i_rst.value = 0
    bench.retired.clear()
    bench.ddata.clear()
    await s.until_write(DONE, 8000)
    await bench.step(600)
    values = {addr: value for _, addr, value in s.effects if addr >= MMIO}
    new_first = int.from_bytes(NEW_PAT[0:8], "little")
    new_last = int.from_bytes(NEW_PAT[0xF8:0x100], "little")
    assert values[MMIO + 0x10] == new_first, "scalar load saw stale or wrong data"
    assert values[MMIO + 0x18] == new_last, "scalar load saw stale or wrong data"
    dst1 = bytes(s.memory.get(DST1 + i, 0) for i in range(256))
    src = bytes(s.memory.get(SRC0 + i, 0) for i in range(256))
    assert dst1 == NEW_PAT, "vector load of the reused address returned stale data"
    assert src == NEW2_PAT, "vector store to the reused address was lost"
    assert not s.reads and s.r is None, "an AXI reply was never consumed"
    assert bin(int(vmu.buf_valid_q.value)).count("1") == 0, "VMU slot left busy"
    assert int(bench.unit.o_idle.value), "vector unit not idle"
    assert bench.retired[: len(post.stream("spin"))] == post.stream("spin")
    return {
        "peak": peak,
        "old_replies": len(old_replies),
        "during_reset": len(during),
        "after_release": len(after),
    }


@cocotb.test()
async def ndmreset_with_live_vmu_line_client_misses(dut: Any) -> None:
    """Reset the hart with six vector misses outstanding and rerun on the same DDR."""
    results = [await reset_trial(dut, early) for early in (2, 0)]
    dut._log.info("reset trials: %s", results)
    assert all(r["peak"] >= 6 for r in results)
