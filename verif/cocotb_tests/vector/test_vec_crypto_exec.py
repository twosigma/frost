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

"""Group transfers, register crossing, restart, masks and data-independent latency."""

import os
import random
from typing import Any
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer
from cocotb_tests.boundary import Bins
from .test_vec_engine import Model
from .test_vec_aes_group import model as aes
from .test_vec_sha2_group import model as sha, pack
from .test_vec_ghash_group import zvkg
from .test_vec_clmul_lane import clmul

SPECS: list[tuple[str, int, int | None, int, int]] = []
for name, sub in (("DM", 0), ("DF", 1), ("EM", 2), ("EF", 3)):
    for scalar in (False, True):
        SPECS.append((name, 0x29 if scalar else 0x28, sub, 2, 0x77))
SPECS.extend(
    (
        ("Z", 0x29, 7, 2, 0x77),
        ("KF1", 0x22, 31, 2, 0x77),
        ("KF2", 0x2A, 0, 2, 0x77),
        ("MS", 0x2D, None, 2, 0x77),
        ("CL", 0x2F, None, 2, 0x77),
        ("CH", 0x2E, None, 2, 0x77),
        ("GHSH", 0x2C, None, 2, 0x77),
        ("GMUL", 0x28, 17, 2, 0x77),
    )
)
for name, f6 in (("clmul", 12), ("clmulh", 13)):
    for f3 in (2, 6):
        SPECS.append((name, f6, None, f3, 0x57))


def execute(
    model: Model,
    name: str,
    sew: int,
    vl: int,
    start: int,
    vm: int,
    vd: int,
    vs2: int,
    vs1: int,
    scalar: int,
    f6: int,
    f3: int,
    sub: int,
) -> None:
    """Apply one instruction to a snapshot of the architectural registers."""
    old = Model(model.vlen)
    old.regs = model.regs.copy()
    carry = name.startswith("clmul")
    for i in range(start, vl, 1 if carry else 4):
        if carry:
            if not vm and not (old.regs[0] >> i & 1):
                continue
            value = clmul(
                old.elem(vs2, i, 64), scalar if f3 == 6 else old.elem(vs1, i, 64)
            )
            if name == "clmulh":
                value >>= 64
            model.set_elem(vd, i, 64, value & ((1 << 64) - 1))
            continue
        d = [old.elem(vd, i + k, sew) for k in range(4)]
        a = [old.elem(vs2, (0 if f6 == 0x29 else i) + k, sew) for k in range(4)]
        b = (
            [old.elem(vs1, i + k, sew) for k in range(4)]
            if name in ("MS", "CL", "CH", "GHSH")
            else [0] * 4
        )
        if name in ("MS", "CL", "CH"):
            value = pack(sha(name, sew, d, a, b), sew)
        elif name in ("GHSH", "GMUL"):
            value = zvkg(pack(d, 32), pack(a, 32), pack(b, 32), name == "GMUL")
        else:
            value = aes(name, sub & 15, pack(d, 32), pack(a, 32))
        for k in range(4):
            model.set_elem(vd, i + k, sew, value >> (k * sew) & ((1 << sew) - 1))


async def start_ports(dut: Any) -> tuple[list[int], list[tuple[int, int]]]:
    """Reset and attach a register file with the configured read latency."""
    vlen = len(dut.o_wdata)
    reg_data = int(dut.VRF_REG_DATA.value) == 1
    memory = [0] * 32
    writes: list[tuple[int, int]] = []

    async def memory_port() -> None:
        stage1 = 0
        while True:
            await FallingEdge(dut.i_clk)
            addresses = int(dut.o_raddr.value)
            reads = sum(
                memory[(addresses >> (5 * k)) & 31] << (vlen * k) for k in range(4)
            )
            we = int(dut.o_we.value)
            addr = int(dut.o_waddr.value)
            data = int(dut.o_wdata.value)
            enable = int(dut.o_wbe.value)
            await RisingEdge(dut.i_clk)
            await Timer(1, unit="ns")
            if we:
                writes.append((addr, enable))
                for byte in range(vlen // 8):
                    if enable >> byte & 1:
                        mask = 255 << (8 * byte)
                        memory[addr] = (memory[addr] & ~mask) | (data & mask)
            if reg_data:
                dut.i_rdata.value = stage1
                stage1 = reads
            else:
                dut.i_rdata.value = reads

    Clock(dut.i_clk, 10, unit="ns").start()
    dut.i_rst.value = 1
    dut.i_valid.value = 0
    dut.i_insn.value = 0
    dut.i_sew.value = 1
    dut.i_vl.value = 0
    dut.i_vstart.value = 0
    dut.i_scalar.value = 0
    dut.i_rdata.value = 0
    cocotb.start_soon(memory_port())
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    return memory, writes


@cocotb.test()
async def crypto_families(dut: Any) -> None:
    """Every group form at supported widths and group capacities."""
    vlen = len(dut.o_wdata)
    reg_data = int(dut.VRF_REG_DATA.value) == 1
    model = Model(vlen)
    memory, writes = await start_ports(dut)
    rng = random.Random(4119 + vlen)
    count = 0
    combined = set()
    identities = set()
    single_sha = set()
    for name, f6, sub, f3, opcode in SPECS:
        widths = (
            (64,)
            if name.startswith("clmul")
            else (32, 64)
            if name in ("MS", "CL", "CH")
            else (32,)
        )
        for sew in widths:
            for lm in (0.125, 0.25, 0.5, 1, 2, 4, 8):
                vlmax = int(vlen // sew * lm)
                carry = name.startswith("clmul")
                if vlmax < (1 if carry else 4) or lm < sew / 64:
                    continue
                boundaries = [] if carry else list(range(0, vlmax + 1, 4))
                unit = 1 if carry else 4
                directed = [
                    case
                    for boundary in boundaries
                    for case in ((vlmax, boundary), (boundary, 0))
                ]
                # Both prestart and tail bytes surround an active body. Sweep
                # every interior group boundary, including carry-less elements.
                directed += [
                    (start + unit, start) for start in range(unit, vlmax - unit, unit)
                ]
                first_key = 4 + len(directed)
                if lm == 1 and name in ("KF1", "KF2"):
                    directed += [(4, 0)] * 32
                paired: dict[tuple[int, int], int] = {}
                for trial in range(4 + len(directed)):
                    vl = rng.choice(
                        (
                            0,
                            vlmax,
                            (rng.randrange(vlmax + 1) // (1 if carry else 4))
                            * (1 if carry else 4),
                        )
                    )
                    start = (
                        rng.choice((0, 1 if carry else 4, vl, vl + (1 if carry else 4)))
                        if trial == 0
                        else 0
                    )
                    if trial >= 4:
                        vl, start = directed[trial - 4]
                    if 0 < start < vl < vlmax:
                        combined.add((name, sew, f3))
                    vm = rng.randrange(2) if carry else 1
                    vd, vs2, vs1 = 16, 8, 24
                    if f6 == 0x29:
                        vs2 = 7
                    if (
                        name not in ("MS", "CL", "CH")
                        and f6 != 0x29
                        and (trial == 2 or (trial >= 4 and trial % 3 == 1))
                    ):
                        vd = vs2
                    if name == "GHSH" and trial >= 4:
                        vd = (vs2, vs1, vd)[trial % 3]
                    if name in ("MS", "CL", "CH") and trial >= 4 and trial % 3 == 0:
                        vs1 = vs2
                    identity = name in ("GHSH", "GMUL") and trial == 4
                    if identity:
                        # Keep Y, H and X distinct: aliasing Y with X would
                        # reduce GHSH to zero before the multiplication.
                        vd, vs2, vs1 = 16, 8, 24
                        assert start == 0 and vl == vlmax
                    key_case = trial >= first_key
                    immediate = trial - first_key if key_case else sub
                    if key_case:
                        vd, vs2 = 16, 8
                    cycles = []
                    for sample in range(2):
                        # Matched inputs for all 32 encodings, two distinct keys.
                        data_rng = random.Random(900 + sample) if key_case else rng
                        scalar = data_rng.getrandbits(64)
                        for r in range(32):
                            memory[r] = model.regs[r] = data_rng.getrandbits(vlen)
                        if identity:
                            # In the architectural byte order, 0x80 is the
                            # multiplicative identity; also check zero.
                            key = sum(0x80 << (128 * k) for k in range(vlen // 128))
                            for r in range(vs2, vs2 + max(1, int(lm))):
                                memory[r] = model.regs[r] = key if sample else 0
                            for element in range(0, vl, 4):
                                y = pack(
                                    [model.elem(vd, element + k, 32) for k in range(4)],
                                    32,
                                )
                                x = pack(
                                    [
                                        model.elem(vs1, element + k, 32)
                                        for k in range(4)
                                    ],
                                    32,
                                )
                                assert y != 0 and (name == "GMUL" or y != x)
                        if carry and not vm:
                            memory[0] = model.regs[0] = (
                                ((1 << vlen) - 1) if sample else 0
                            )
                        expected_writes = []
                        dual_op = not carry and sew == 32 and vlen >= 256
                        if carry:
                            if start < vl:
                                step_el = 4 if vlen >= 256 else 2
                                for beat_base in range(
                                    start & ~(step_el - 1), vl, step_el
                                ):
                                    be = 0
                                    for lane_k in range(step_el):
                                        el = beat_base + lane_k
                                        act_k = (
                                            el >= start
                                            and el < vl
                                            and (vm or bool(memory[0] >> el & 1))
                                        )
                                        if act_k:
                                            be |= 0xFF << (8 * lane_k)
                                    if not be:
                                        continue
                                    byte = beat_base * 8
                                    expected_writes.append(
                                        (
                                            vd + byte // (vlen // 8),
                                            be << (byte % (vlen // 8)),
                                        )
                                    )
                        elif dual_op:
                            if start < vl:
                                for pair_base in range(start & ~7, vl, 8):
                                    act0 = pair_base >= start
                                    act1 = (pair_base + 4) < vl
                                    if not (act0 or act1):
                                        continue
                                    byte = pair_base * 4
                                    be = (
                                        (0xFFFF if act0 else 0)
                                        | (0xFFFF0000 if act1 else 0)
                                    ) << (byte % (vlen // 8))
                                    expected_writes.append(
                                        (vd + byte // (vlen // 8), be)
                                    )
                        else:
                            beat_elements = min(4, vlen // sew)
                            for element in range(start, vl, beat_elements):
                                byte = element * sew // 8
                                expected_writes.append(
                                    (
                                        vd + byte // (vlen // 8),
                                        ((1 << (beat_elements * sew // 8)) - 1)
                                        << (byte % (vlen // 8)),
                                    )
                                )
                        writes.clear()
                        execute(
                            model,
                            name,
                            sew,
                            vl,
                            start,
                            vm,
                            vd,
                            vs2,
                            vs1,
                            scalar,
                            f6,
                            f3,
                            immediate or 0,
                        )
                        if identity:
                            for element in range(0, vl, 4):
                                for k in range(4):
                                    byte = (element + k) * 4
                                    shift = 8 * (byte % (vlen // 8))
                                    y = (
                                        memory[vd + byte // (vlen // 8)] >> shift
                                        & 0xFFFFFFFF
                                    )
                                    x = (
                                        memory[vs1 + byte // (vlen // 8)] >> shift
                                        & 0xFFFFFFFF
                                    )
                                    want = (
                                        (y if name == "GMUL" else y ^ x)
                                        if sample
                                        else 0
                                    )
                                    assert model.elem(vd, element + k, 32) == want
                            identities.add((name, sample))
                        if (
                            os.environ.get("FROST_VECTOR_NEGATIVE_CONTROL") == "1"
                            and count == 0
                        ):
                            model.regs[vd] ^= 1
                        field = vs1 if immediate is None else immediate
                        dut.i_insn.value = (
                            f6 << 26
                            | vm << 25
                            | vs2 << 20
                            | field << 15
                            | f3 << 12
                            | vd << 7
                            | opcode
                        )
                        dut.i_sew.value = sew.bit_length() - 4
                        dut.i_vl.value = vl
                        dut.i_vstart.value = start
                        dut.i_scalar.value = scalar
                        dut.i_valid.value = 1
                        await FallingEdge(dut.i_clk)
                        dut.i_valid.value = 0
                        for step in range(100000):
                            if int(dut.o_idle.value):
                                break
                            if f6 == 0x29:
                                # One broadcast read, also on a nonzero restart.
                                key_addr = int(dut.o_raddr.value) & 31
                                assert key_addr == (vs2 if step == 0 else 0)
                            await FallingEdge(dut.i_clk)
                        else:
                            raise AssertionError("timeout")
                        cycles.append(step)
                        context = f"{name} sew={sew} lm={lm} vl={vl} start={start} vm={vm} field={field} sample={sample}"
                        if carry:
                            cl_step = 4 if vlen >= 256 else 2
                            groups = (
                                ((vl - 1) // cl_step) - (start // cl_step) + 1
                                if start < vl
                                else 0
                            )
                        elif dual_op:
                            groups = (
                                ((vl - 1) // 8) - (start // 8) + 1 if start < vl else 0
                            )
                        else:
                            groups = max(0, vl - start) // unit
                        split = not carry and sew == 64 and vlen == 128
                        expected_cycles = 0
                        if groups:
                            # A split transfer needs two reads and two writes,
                            # with one intervening cycle in each direction.
                            extra = 4 * groups if split else groups - 1
                            expected_cycles = 8 + reg_data + extra
                        assert step == expected_cycles, (
                            f"{context}: {step} cycles != {expected_cycles}"
                        )
                        if name in ("MS", "CL", "CH") and vl == 4 and start == 0:
                            single_sha.add((name, sew))
                        if key_case:
                            if field < 16:
                                paired[field, sample] = memory[vd]
                            else:
                                assert memory[vd] == paired[field - 16, sample], context
                        assert writes == expected_writes, (
                            f"{context}: writes {writes} != {expected_writes}"
                        )
                        for r in range(32):
                            assert memory[r] == model.regs[r], (
                                f"{context}: v{r} {memory[r]:#x} != {model.regs[r]:#x}"
                            )
                        count += 1
                    if (
                        os.environ.get("FROST_VECTOR_LATENCY_NEGATIVE") == "1"
                        and count == 2
                    ):
                        cycles[1] += 1
                    assert cycles[0] == cycles[1], (
                        f"{name}: data-dependent latency {cycles}"
                    )
    assert identities == {
        (name, sample) for name in ("GHSH", "GMUL") for sample in (0, 1)
    }
    assert single_sha == {
        (name, sew) for name in ("MS", "CL", "CH") for sew in (32, 64)
    }
    for name, f3 in (
        ("MS", 2),
        ("CL", 2),
        ("CH", 2),
        ("clmul", 2),
        ("clmul", 6),
        ("clmulh", 2),
        ("clmulh", 6),
    ):
        assert (name, 64, f3) in combined, (name, f3, combined)
    # Reset at each cycle of a single group, then execute a fresh group. A
    # write already offered at the reset edge may complete; none may appear
    # afterward, and the next instruction must reread its operands.
    reset_cases = 0
    for name, f6 in (("MS", 0x2D), ("CH", 0x2E), ("CL", 0x2F)):
        for delay in range(8 + reg_data):
            memory[:] = [rng.getrandbits(vlen) for _ in range(32)]
            dut.i_insn.value = (
                f6 << 26 | 1 << 25 | 8 << 20 | 24 << 15 | 2 << 12 | 16 << 7 | 0x77
            )
            dut.i_sew.value = 2
            dut.i_vl.value = 4
            dut.i_vstart.value = 0
            dut.i_valid.value = 1
            await FallingEdge(dut.i_clk)
            dut.i_valid.value = 0
            for _ in range(delay):
                await FallingEdge(dut.i_clk)
            dut.i_rst.value = 1
            await FallingEdge(dut.i_clk)
            dut.i_rst.value = 0
            snapshot = memory.copy()
            writes.clear()
            for _ in range(8):
                await FallingEdge(dut.i_clk)
                assert int(dut.o_idle.value) and not int(dut.o_we.value)
                assert memory == snapshot and not writes
            model.regs = memory.copy()
            execute(model, name, 32, 4, 0, 1, 16, 8, 24, 0, f6, 2, 0)
            dut.i_valid.value = 1
            await FallingEdge(dut.i_clk)
            dut.i_valid.value = 0
            for step in range(20):
                if int(dut.o_idle.value):
                    break
                await FallingEdge(dut.i_clk)
            assert step == 8 + reg_data
            assert writes == [(16, 0xFFFF)]
            assert memory == model.regs, (name, delay)
            reset_cases += 1
    dut._log.info("%d single SHA-256 reset and reuse cases matched", reset_cases)
    dut._log.info(
        "%d crypto instruction/width/group/restart cases matched; combined boundaries %s; field identities %s",
        count,
        sorted(combined),
        sorted(identities),
    )


def group_inputs(name: str, sew: int) -> dict[str, tuple[int, int, int]]:
    """Return packed (old destination, vs2, vs1) patterns in element order."""
    single = name.startswith("clmul")
    bits = sew if single else 4 * sew
    full = (1 << bits) - 1
    lane = (1 << sew) - 1
    repeated = full // lane * (lane // 5)
    x = int.from_bytes(bytes(range(1, bits // 8 + 1)), "little")
    inputs = {
        "zero": (0, 0, 0),
        "ones": (full, full, full),
        "repeat": (repeated, full ^ repeated, repeated),
        "equal": (x, x, x),
        "inverse": (x, full ^ x, x if single else full ^ x),
        "opposite": (x, -x & full, x if single else -x & full),
    }
    # The first SHA sum is MAX + 1, with the other terms zero.
    if name == "MS":
        inputs["carry"] = (lane, 1 << sew, 0)
    elif name in ("CL", "CH"):
        inputs["carry"] = (lane, 0, 1 << (2 * sew if name == "CH" else 0))
    for bit in range(bits):
        one = 1 << bit
        other = 1 << (bits - 1 - bit)
        inputs[f"walk{bit}"] = (one, other, 0 if name == "GHSH" else one)
        if single and bit:
            # Product degree 64 immediately above the degree-63 diagonal.
            inputs[f"high{bit}"] = (0, one, other << 1)
    return inputs


@cocotb.test()
async def group_boundaries(dut: Any) -> None:
    """Check structured groups and both halves of each monomial product."""
    vlen = len(dut.o_wdata)
    model = Model(vlen)
    memory, writes = await start_ports(dut)
    cases = {}
    for spec in SPECS:
        name = spec[0]
        widths = (
            (64,)
            if name.startswith("clmul")
            else ((32, 64) if name in ("MS", "CL", "CH") else (32,))
        )
        for sew in widths:
            for pattern, operands in group_inputs(name, sew).items():
                cases[spec, sew, pattern] = operands
    bins = Bins("group", cases.keys())
    order = list(cases)
    bins.rng.shuffle(order)
    for key in order:
        (name, f6, sub, f3, opcode), sew, pattern = key
        vl = 1 if name.startswith("clmul") else 4
        vd, vs2, vs1 = 16, 8, 24
        d, a, b = cases[key]
        if pattern == "equal":
            if name in ("MS", "CL", "CH"):
                vs1 = vs2
            elif f6 != 0x29:
                vd = vs2
        model.regs = [bins.rng.getrandbits(vlen) for _ in range(32)]
        for reg, packed in ((vd, d), (vs2, a), (vs1, b)):
            for i in range(vl):
                model.set_elem(reg, i, sew, packed >> (sew * i) & ((1 << sew) - 1))
        memory[:] = model.regs
        writes.clear()
        execute(model, name, sew, vl, 0, 1, vd, vs2, vs1, b, f6, f3, sub or 0)
        if name.startswith("clmul") and pattern.startswith(("walk", "high")):
            degree = 63 if pattern.startswith("walk") else 64
            expected = (1 << degree) >> (64 if name == "clmulh" else 0)
            assert model.elem(vd, 0, sew) == expected & ((1 << sew) - 1)
        field = vs1 if sub is None else sub
        dut.i_insn.value = (
            f6 << 26 | 1 << 25 | vs2 << 20 | field << 15 | f3 << 12 | vd << 7 | opcode
        )
        dut.i_sew.value = sew.bit_length() - 4
        dut.i_vl.value = vl
        dut.i_vstart.value = 0
        dut.i_scalar.value = b if f3 == 6 else bins.rng.getrandbits(64)
        assert dut.o_idle.value
        dut.i_valid.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0
        assert not dut.o_idle.value, key
        bins.accept(key)
        for cycle in range(20):
            if dut.o_idle.value:
                break
            if f6 == 0x29:
                assert int(dut.o_raddr.value) & 31 == (vs2 if cycle == 0 else 0)
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError(key)
        assert cycle == 8 + int(dut.VRF_REG_DATA.value) + 4 * (vl * sew > vlen), key
        assert writes == [
            (vd + i // vlen, (1 << (min(vlen, vl * sew) // 8)) - 1)
            for i in range(0, vl * sew, vlen)
        ], (key, writes)
        assert (
            memory[:vd] == model.regs[:vd] and memory[vd + 1 :] == model.regs[vd + 1 :]
        ), key
        bins.check(key, memory[vd], model.regs[vd])
    bins.report()


@cocotb.test()
async def stream_bypass_hazards(dut: Any) -> None:
    """Verify streaming bypass across e32, wide SHA-512, carry, 3-op WAW+RAW, and VRF_REG_DATA=0."""
    vlen = len(dut.o_wdata)
    reg_data = int(dut.VRF_REG_DATA.value) == 1
    model = Model(vlen)
    memory, writes = await start_ports(dut)
    rng = random.Random(9137 + vlen + int(reg_data))

    def encode_op(
        name: str,
        vd: int,
        vs2: int,
        vs1: int = 0,
        vm: int = 1,
        f3: int | None = None,
        sub: int | None = None,
    ) -> tuple[int, int, int, int, str]:
        spec_map = {
            "DM": (0x28, 0, 2, 0x77),
            "DF": (0x28, 1, 2, 0x77),
            "EM": (0x28, 2, 2, 0x77),
            "EF": (0x28, 3, 2, 0x77),
            "EM_VS": (0x29, 2, 2, 0x77),
            "EF_VS": (0x29, 3, 2, 0x77),
            "Z_VS": (0x29, 7, 2, 0x77),
            "KF1": (0x22, 1, 2, 0x77),
            "KF2": (0x2A, 2, 2, 0x77),
            "GHSH": (0x2C, None, 2, 0x77),
            "GMUL": (0x28, 17, 2, 0x77),
            "MS": (0x2D, None, 2, 0x77),
            "CL": (0x2F, None, 2, 0x77),
            "CH": (0x2E, None, 2, 0x77),
            "clmul": (12, None, 2, 0x57),
            "clmulh": (13, None, 2, 0x57),
        }
        model_name = name.removesuffix("_VS")
        f6, def_sub, def_f3, opcode = spec_map[name]
        used_f3 = def_f3 if f3 is None else f3
        used_sub = def_sub if sub is None else sub
        field = vs1 if used_sub is None else used_sub
        insn = (
            f6 << 26
            | vm << 25
            | vs2 << 20
            | field << 15
            | used_f3 << 12
            | vd << 7
            | opcode
        )
        return insn, f6, used_f3, used_sub or 0, model_name

    async def run_sequence(
        ops: list[
            tuple[int, str, int, int, int, int, int, int, int, int | None, int | None]
        ],
        *,
        expect_byp_pattern: tuple[int, int] | None = None,
        expect_byp_hi_pattern: tuple[int, int] | None = None,
    ) -> bool:
        """Issue (delay, name, sew, vl, start, vm, vd, vs2, vs1, f3, sub) and check VRF."""
        for r in range(32):
            memory[r] = model.regs[r] = rng.getrandbits(vlen)
        writes.clear()
        saw_pattern = False
        cycle = 0
        next_issue = 0
        issue_times: list[int] = []
        t = 0
        for idx, (delay, *_) in enumerate(ops):
            t = 0 if idx == 0 else t + delay
            issue_times.append(t)
        scalars = [rng.getrandbits(64) for _ in ops]
        for idx, (_, name, sew, vl, start, vm, vd, vs2, vs1, f3, sub) in enumerate(ops):
            _, f6, used_f3, used_sub, model_name = encode_op(
                name, vd, vs2, vs1, vm, f3, sub
            )
            execute(
                model,
                model_name,
                sew,
                vl,
                start,
                vm,
                vd,
                vs2,
                vs1,
                scalars[idx],
                f6,
                used_f3,
                used_sub,
            )
        for _ in range(400):
            if next_issue < len(ops) and cycle == issue_times[next_issue]:
                _, name, sew, vl, start, vm, vd, vs2, vs1, f3, sub = ops[next_issue]
                insn, _, _, _, _ = encode_op(name, vd, vs2, vs1, vm, f3, sub)
                assert int(dut.o_idle.value) or int(dut.o_stream_ready.value), (
                    f"op {next_issue} ({name}) not accepted at cycle {cycle}"
                )
                dut.i_insn.value = insn
                dut.i_sew.value = sew.bit_length() - 4
                dut.i_vl.value = vl
                dut.i_vstart.value = start
                dut.i_scalar.value = scalars[next_issue]
                dut.i_valid.value = 1
                next_issue += 1
            else:
                dut.i_valid.value = 0
            await FallingEdge(dut.i_clk)
            if expect_byp_pattern is not None and int(dut.launch.value):
                port, pat = expect_byp_pattern
                byp = (int(dut.bypass_q[1].value) >> (5 * port)) & 31
                if byp == pat:
                    if expect_byp_hi_pattern is None:
                        saw_pattern = True
                    else:
                        hi_port, hi_pat = expect_byp_hi_pattern
                        byp_hi = (int(dut.bypass_hi_q[1].value) >> (5 * hi_port)) & 31
                        if byp_hi == hi_pat:
                            saw_pattern = True
            cycle += 1
            if next_issue == len(ops) and int(dut.o_idle.value):
                break
        else:
            raise AssertionError("sequence timeout")
        dut.i_valid.value = 0
        for r in range(32):
            assert memory[r] == model.regs[r], (
                f"v{r} mismatch: got {memory[r]:#x}, want {model.regs[r]:#x}"
            )
        return saw_pattern

    if not reg_data:
        # VRF_REG_DATA=0 never asserts o_stream_ready and drains in 7 cycles after last read.
        for name, sew, vl in (("EM", 32, 4), ("MS", 64, 4), ("clmul", 64, 2)):
            for r in range(32):
                memory[r] = model.regs[r] = rng.getrandbits(vlen)
            insn, f6, used_f3, used_sub, model_name = encode_op(name, 16, 8, 24)
            scalar = rng.getrandbits(64)
            execute(
                model,
                model_name,
                sew,
                vl,
                0,
                1,
                16,
                8,
                24,
                scalar,
                f6,
                used_f3,
                used_sub,
            )
            dut.i_insn.value = insn
            dut.i_sew.value = sew.bit_length() - 4
            dut.i_vl.value = vl
            dut.i_vstart.value = 0
            dut.i_scalar.value = scalar
            dut.i_valid.value = 1
            await FallingEdge(dut.i_clk)
            dut.i_valid.value = 0
            for step in range(40):
                assert int(dut.o_stream_ready.value) == 0, (name, step)
                if int(dut.o_idle.value):
                    break
                await FallingEdge(dut.i_clk)
            else:
                raise AssertionError(f"VRF_REG_DATA=0 timeout on {name}")
            groups = (
                (vl + (3 if vlen >= 256 else 1)) // (4 if vlen >= 256 else 2)
                if name == "clmul"
                else (vl + 7) // 8
                if (name != "MS" and vlen >= 256)
                else vl // 4
            )
            split = name == "MS" and vlen == 128
            expected = 8 + (4 * groups if split else groups - 1)
            assert step == expected, (name, step, expected)
            assert memory == model.regs, name
        return

    # 1. e32 back-to-back streaming across S=4..9 on all 3 ports, incl. multi-beat lanes.
    e32_vl = 8 if vlen >= 256 else 4
    for sep in (4, 5, 6, 7, 8, 9):
        for p2_name, p2_vd, p2_vs2, p2_vs1 in (
            ("GHSH", 20, 16, 16),  # ports 0 and 1 (vs2, vs1)
            ("GHSH", 16, 8, 24),  # port 2 (vd)
        ):
            await run_sequence(
                [
                    (0, "GHSH", 32, e32_vl, 0, 1, 16, 8, 24, None, None),
                    (sep, p2_name, 32, e32_vl, 0, 1, p2_vd, p2_vs2, p2_vs1, None, None),
                ]
            )
        # 256b dual GHASH -> 256b AES/SHA-256: S>=4 at all VLENs!
        for p2_name, p2_vd, p2_vs2, p2_vs1 in (
            ("EM", 16, 8, 0),  # AES port 2 (vd)
            ("EM", 20, 16, 0),  # AES port 0 (vs2)
            ("CL", 0, 16, 24),  # SHA-256 port 0
            ("CH", 0, 8, 16),  # SHA-256 port 1
            ("MS", 0, 16, 16),  # SHA-256 ports 0 and 1
        ):
            await run_sequence(
                [
                    (0, "GHSH", 32, e32_vl, 0, 1, 16, 8, 24, None, None),
                    (
                        sep,
                        p2_name,
                        32,
                        e32_vl,
                        0,
                        1,
                        p2_vd,
                        p2_vs2,
                        p2_vs1,
                        None,
                        None,
                    ),
                ]
            )

    # 1b. AES early bypass across S=2..5 on vd/vs2/vs1,
    # including 256b dual AES->AES (.vv, .vs on vd, vaeskf1, vaeskf2) and AES->GHASH/SHA-256.
    for sep in (2, 3, 4, 5):
        for p1_name in ("EM", "EF", "DM", "DF", "KF1", "KF2", "EM_VS", "Z_VS"):
            for p2_name, p2_vd, p2_vs2, p2_vs1 in (
                ("EM", 16, 8, 0),  # port 2 (vd)
                ("EM", 20, 16, 0),  # port 0 (vs2)
                ("EM_VS", 16, 8, 0),  # broadcast vs2=8 (disjoint), RAW on vd=16
                ("KF1", 20, 16, 0),  # vaeskf1 reading vs2=16
                ("KF2", 16, 16, 0),  # vaeskf2 reading both vd and vs2
                ("GHSH", 20, 16, 16),  # AES -> GHASH on vs2 and vs1
                ("CL", 0, 16, 24),  # AES -> SHA-256 on vs2 (full 256b at S=2)
            ):
                await run_sequence(
                    [
                        (0, p1_name, 32, e32_vl, 0, 1, 16, 8, 24, None, None),
                        (
                            sep,
                            p2_name,
                            32,
                            e32_vl,
                            0,
                            1,
                            p2_vd,
                            p2_vs2,
                            p2_vs1,
                            None,
                            None,
                        ),
                    ]
                )

    # Repeated RAWs exercise the youngest tap alongside live older writes.
    for op in ("EM", "EF", "DM", "DF", "Z_VS", "KF1", "KF2"):
        for seed in (0, 1):
            await run_sequence(
                [
                    (
                        0 if j == 0 else 2,
                        op,
                        32,
                        e32_vl,
                        0,
                        1,
                        16 + (j & 1) if op == "KF2" else 16,
                        17 - (j & 1) if op == "KF2" else 16 if op == "KF1" else 8,
                        0,
                        None,
                        (j + seed + 1) if op.startswith("KF") else None,
                    )
                    for j in range(6)
                ]
            )

    # 1c. Dual-128b AES & SHA-256 chains (vl=4/8/12/16, vstart=4) and cross-op
    # 256b AES <-> 256b SHA-256 / 128b GHASH half-forwarding.
    dual_vls = (4, 8, 12, 16) if vlen >= 256 else (4, 8)
    for sha_vl in dual_vls:
        min_s = max(4, (sha_vl + 7) // 8 if vlen >= 256 else sha_vl // 4)
        for sep in range(min_s, min_s + 6):
            for sha_op in ("MS", "CL", "CH"):
                await run_sequence(
                    [
                        (0, sha_op, 32, sha_vl, 0, 1, 16, 8, 24, None, None),
                        (sep, sha_op, 32, sha_vl, 0, 1, 0, 16, 16, None, None),
                    ]
                )
    # Consecutive round pairs alternate the two SHA state registers.
    # On the third launch, vs2 needs age four and vd needs age eight.
    for sew in (32, 64) if vlen >= 256 else (32,):
        vl = vlen // sew
        saw_sha = await run_sequence(
            [
                (0, "CL", sew, vl, 0, 1, 16, 8, 24, None, None),
                (4, "CH", sew, vl, 0, 1, 8, 16, 24, None, None),
                (4, "CL", sew, vl, 0, 1, 16, 8, 28, None, None),
            ],
            expect_byp_pattern=(2, 0b00001),
            expect_byp_hi_pattern=(0, 0b10000) if vlen >= 256 else None,
        )
        assert saw_sha, "missing round-state bypass on CL, CH, CL"
    for aes_vl in dual_vls:
        min_s = max(2, (aes_vl + 7) // 8 if vlen >= 256 else aes_vl // 4)
        for sep in range(min_s, max(min_s, 4) + 5):
            for aes_op in ("EM", "EF", "DM", "DF", "EM_VS", "Z_VS", "KF1", "KF2"):
                p2_vd, p2_vs2 = (20, 16) if aes_op == "KF1" else (16, 8)
                await run_sequence(
                    [
                        (0, aes_op, 32, aes_vl, 0, 1, 16, 8, 24, None, None),
                        (sep, aes_op, 32, aes_vl, 0, 1, p2_vd, p2_vs2, 24, None, None),
                    ]
                )
    if vlen >= 256:
        # Directed odd-vstart / odd-vl checks on dual-128b SHA-256, AES, and GHASH/GMUL (incl. Beat 1).
        for dual_op_name in (
            "MS",
            "CL",
            "CH",
            "EM",
            "EF",
            "DM",
            "EM_VS",
            "Z_VS",
            "KF1",
            "KF2",
            "GHSH",
            "GMUL",
        ):
            for start_v, vl_v in ((4, 8), (4, 12), (4, 16), (8, 12), (12, 16)):
                await run_sequence(
                    [(0, dual_op_name, 32, vl_v, start_v, 1, 16, 8, 24, None, None)]
                )
        # Dual-128b GHASH/GMUL chains across vl=4,8,12,16 and S=4..8.
        for gh_vl in (4, 8, 12, 16):
            min_s = max(4, (gh_vl + 7) // 8)
            for sep in range(min_s, min_s + 5):
                for gh_op in ("GHSH", "GMUL"):
                    await run_sequence(
                        [
                            (0, gh_op, 32, gh_vl, 0, 1, 16, 8, 24, None, None),
                            (sep, gh_op, 32, gh_vl, 0, 1, 20, 16, 16, None, None),
                        ]
                    )
        # Cross-op 256b SHA-256 -> 256b AES / 256b GHASH at S=4..9 for vl=4,8,12,16.
        for xvl in (4, 8, 12, 16):
            for sep in range(4, 10):
                for p2_name, p2_vd, p2_vs2, p2_vs1 in (
                    ("EM", 20, 16, 0),
                    ("EM", 16, 8, 0),
                    ("GHSH", 20, 16, 16),
                    ("GMUL", 20, 16, 0),
                ):
                    await run_sequence(
                        [
                            (0, "CL", 32, xvl, 0, 1, 16, 8, 24, None, None),
                            (
                                sep,
                                p2_name,
                                32,
                                xvl,
                                0,
                                1,
                                p2_vd,
                                p2_vs2,
                                p2_vs1,
                                None,
                                None,
                            ),
                        ]
                    )
        # Cross-op 256b AES -> 256b SHA-256 / 256b GHASH at S=2..8 for vl=4,8,12,16.
        for xvl in (4, 8, 12, 16):
            for sep in range(2, 9):
                for p2_name, p2_vd, p2_vs2, p2_vs1 in (
                    ("CL", 0, 16, 24),
                    ("CH", 0, 8, 16),
                    ("GHSH", 20, 16, 16),
                    ("GMUL", 20, 16, 0),
                ):
                    await run_sequence(
                        [
                            (0, "EM", 32, xvl, 0, 1, 16, 8, 24, None, None),
                            (
                                sep,
                                p2_name,
                                32,
                                xvl,
                                0,
                                1,
                                p2_vd,
                                p2_vs2,
                                p2_vs1,
                                None,
                                None,
                            ),
                        ]
                    )
        # Cross-op 256b GHASH/GMUL -> 256b AES/SHA-256/KF1 at S=4..9 for equal
        # and mixed vl pairs (4,8), (8,4), (12,16), covering both 512b slices.
        for p1_name in ("GHSH", "GMUL"):
            for vl1, vl2 in ((4, 4), (8, 8), (4, 8), (8, 4), (12, 16), (16, 16)):
                for sep in (4, 5, 6, 7, 8, 9):
                    for p2_name, p2_vd, p2_vs2, p2_vs1, p2_sub in (
                        ("EM", 20, 16, 0, None),
                        ("EM", 16, 8, 0, None),
                        ("EM_VS", 16, 8, 0, None),
                        ("KF1", 20, 16, 0, 1),
                        ("CL", 0, 16, 24, None),
                        ("CH", 0, 24, 16, None),
                        ("MS", 0, 16, 16, None),
                    ):
                        await run_sequence(
                            [
                                (0, p1_name, 32, vl1, 0, 1, 16, 8, 24, None, None),
                                (
                                    sep,
                                    p2_name,
                                    32,
                                    vl2,
                                    0,
                                    1,
                                    p2_vd,
                                    p2_vs2,
                                    p2_vs1,
                                    None,
                                    p2_sub,
                                ),
                            ]
                        )
        # 3-op cross-op split-half forwarding:
        # P1={vsha2cl, vaesem, vghsh, vgmul}(vl=8) -> P2=vaeskf1(vl=4, WAW lo half only) ->
        # P3={vsha2cl, vaesem, vghsh}(vl=8) at D=[0,2,4] and D=[0,2,6].
        for p1_name in ("CL", "EM", "GHSH", "GMUL"):
            for p3_name, p3_vd, p3_vs2, p3_vs1 in (
                ("CL", 0, 16, 24),
                ("EM", 20, 16, 0),
                ("GHSH", 20, 24, 16),
            ):
                await run_sequence(
                    [
                        (0, p1_name, 32, 8, 0, 1, 16, 8, 24, None, None),
                        (2, "KF1", 32, 4, 0, 1, 16, 12, 0, None, 1),
                        (2, p3_name, 32, 8, 0, 1, p3_vd, p3_vs2, p3_vs1, None, None),
                    ]
                )
                want_lo = (0, 0b10100) if p3_name in ("EM", "CL") else None
                want_hi = (0, 0b00100) if p3_name in ("EM", "CL") else None
                saw = await run_sequence(
                    [
                        (0, p1_name, 32, 8, 0, 1, 16, 8, 24, None, None),
                        (2, "KF1", 32, 4, 0, 1, 16, 12, 0, None, 1),
                        (4, p3_name, 32, 8, 0, 1, p3_vd, p3_vs2, p3_vs1, None, None),
                    ],
                    expect_byp_pattern=want_lo,
                    expect_byp_hi_pattern=want_hi,
                )
                if want_lo is not None:
                    assert saw, (p1_name, p3_name)
        # 3-op 256b GHASH -> 256b vaeskf1(vl=4, lo only) -> 256b AES/SHA(vl=8) at S=7 from GHASH (D=[0,2,7]).
        for p3_name, p3_vd, p3_vs2, p3_vs1 in (("EM", 20, 16, 0), ("CL", 0, 16, 24)):
            await run_sequence(
                [
                    (0, "GHSH", 32, 8, 0, 1, 16, 8, 24, None, None),
                    (2, "KF1", 32, 4, 0, 1, 16, 12, 0, None, 1),
                    (5, p3_name, 32, 8, 0, 1, p3_vd, p3_vs2, p3_vs1, None, None),
                ]
            )
        # 3-op older overlapping write across VLEN=512 both 256b slices (vl=16 -> vl=4 -> vl=16).
        for p3_name, p3_vd, p3_vs2, p3_vs1 in (("EM", 20, 16, 0), ("CL", 0, 16, 24)):
            await run_sequence(
                [
                    (0, "GHSH", 32, 16, 0, 1, 16, 8, 24, None, None),
                    (2, "KF1", 32, 4, 0, 1, 16, 12, 0, None, 1),
                    (4, p3_name, 32, 16, 0, 1, p3_vd, p3_vs2, p3_vs1, None, None),
                ]
            )

    # 2. Wide SHA-512: S=4..9 bypass at VLEN>=256 (incl. VLEN=512 lane 4);
    # split_group streaming & bypass at VLEN=128 (S=4 independent, S=8..11 dependent).
    if vlen >= 256:
        sha_vl = 8 if vlen == 512 else 4
        for sep in range(4, 10):
            for sha_op in ("MS", "CL", "CH"):
                await run_sequence(
                    [
                        (0, sha_op, 64, sha_vl, 0, 1, 16, 8, 24, None, None),
                        (sep, sha_op, 64, sha_vl, 0, 1, 0, 16, 16, None, None),
                    ]
                )
    else:
        # Confirm o_stream_ready during DRAIN requires incoming split==1.
        for r in range(32):
            memory[r] = model.regs[r] = rng.getrandbits(vlen)
        insn, f6, used_f3, used_sub, model_name = encode_op("MS", 16, 8, 24)
        execute(model, model_name, 64, 4, 0, 1, 16, 8, 24, 0, f6, used_f3, used_sub)
        dut.i_insn.value = insn
        dut.i_sew.value = 3
        dut.i_vl.value = 4
        dut.i_vstart.value = 0
        dut.i_valid.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0
        saw_split_ready = False
        for step in range(30):
            if step == 4:
                # In DRAIN with i_sew=3 (split==1), o_stream_ready must assert.
                assert int(dut.o_stream_ready.value) == 1, (
                    "split SHA-512 DRAIN must stream"
                )
                saw_split_ready = True
                # Switching incoming i_sew to 2 (non-split) must suppress o_stream_ready.
                dut.i_sew.value = 2
                await Timer(1, unit="ns")
                assert int(dut.o_stream_ready.value) == 0, (
                    "non-split must not stream into split DRAIN"
                )
                dut.i_sew.value = 3
            if int(dut.o_idle.value):
                break
            await FallingEdge(dut.i_clk)
        assert saw_split_ready and memory == model.regs
        # Independent back-to-back split SHA-512 during DRAIN (S=4 for vl=4, S=8 for vl=8).
        for sha_vl, sep in ((4, 4), (8, 8)):
            await run_sequence(
                [
                    (0, "CL", 64, sha_vl, 0, 1, 16, 8, 24, None, None),
                    (sep, "CH", 64, sha_vl, 0, 1, 0, 8, 24, None, None),
                ]
            )
        # Dependent split SHA-512 across S=8,9,10,11 (vl=4 and vl=8) on vd, vs2, vs1.
        for sha_vl in (4, 8):
            for sep in (8, 9, 10, 11):
                for sha_op in ("MS", "CL", "CH"):
                    # RAW on vs2 and vs1 (disjoint vd=0)
                    await run_sequence(
                        [
                            (0, sha_op, 64, sha_vl, 0, 1, 16, 8, 24, None, None),
                            (sep, sha_op, 64, sha_vl, 0, 1, 0, 16, 16, None, None),
                        ]
                    )
                    # RAW on vd (in-place vsha2cl -> vsha2ch)
                    await run_sequence(
                        [
                            (0, "CL", 64, sha_vl, 0, 1, 16, 8, 24, None, None),
                            (sep, "CH", 64, sha_vl, 0, 1, 16, 8, 24, None, None),
                        ]
                    )

    # 3. Carry-less multiply: S=4..9 on p0/p1, vx scalar ignores raddr[1] match,
    # odd vl / odd vstart / masked half-lane / aliasing / LMUL=1..8 back-to-back.
    for sep in (4, 5, 6, 7, 8, 9):
        for cl_name in ("clmul", "clmulh"):
            for cl_vl in (1, 2, 3, min(4, vlen // 64)):
                await run_sequence(
                    [
                        (0, cl_name, 64, cl_vl, 0, 1, 16, 8, 24, 2, None),
                        (sep, cl_name, 64, cl_vl, 0, 1, 20, 16, 16, 2, None),
                    ]
                )
            # Odd-vl producer (vl=1) followed by vl=2 consumer: lane 0 bypassed, lane 1 from VRF.
            await run_sequence(
                [
                    (0, cl_name, 64, 1, 0, 1, 16, 8, 24, 2, None),
                    (sep, cl_name, 64, 2, 0, 1, 20, 16, 24, 2, None),
                ]
            )
            # vclmul.vx with rs1 field == 16 (matching producer vd): scalar must win over byp_data[1].
            await run_sequence(
                [
                    (0, cl_name, 64, 3, 0, 1, 16, 8, 24, 2, None),
                    (sep, cl_name, 64, 3, 0, 1, 20, 16, 16, 6, None),
                ]
            )
    # Multi-LMUL (m1, m2, m4, m8) back-to-back streaming, odd vstart/vl, aliasing, and 4-lane bounds.
    elems_per_reg = vlen // 64
    cl_step = 4 if vlen >= 256 else 2
    for lm in (1, 2, 4, 8):
        vlmax = lm * elems_per_reg
        for cl_name, f3 in (("clmul", 2), ("clmul", 6), ("clmulh", 2), ("clmulh", 6)):
            # Streaming full-LMUL pair at S=max(4, ceil(vl/cl_step)) and odd-vl pair.
            for cl_vl in (
                vlmax,
                max(1, vlmax - 1),
                max(1, vlmax - 2),
                max(1, vlmax - 3),
            ):
                sep = max(4, (cl_vl + cl_step - 1) // cl_step)
                vd2 = 0 if lm == 8 else 24
                await run_sequence(
                    [
                        (0, cl_name, 64, cl_vl, 0, 1, 16, 8, 0, f3, None),
                        (sep, cl_name, 64, cl_vl, 0, 1, vd2, 16, 16, f3, None),
                    ]
                )
            # Standalone odd-vstart (0..7) / odd-vl / vd==vs2 / vd==vs1 cases.
            for start_v in range(min(8, vlmax)):
                for vl_v in (
                    start_v + 1,
                    min(vlmax, start_v + 2),
                    min(vlmax, start_v + 3),
                    min(vlmax, start_v + 5),
                    vlmax,
                ):
                    if start_v < vl_v:
                        await run_sequence(
                            [(0, cl_name, 64, vl_v, start_v, 1, 8, 8, 16, f3, None)]
                        )
                        if f3 == 2:
                            await run_sequence(
                                [
                                    (
                                        0,
                                        cl_name,
                                        64,
                                        vl_v,
                                        start_v,
                                        1,
                                        16,
                                        8,
                                        16,
                                        f3,
                                        None,
                                    )
                                ]
                            )
    # Half-lane masked carry (even-only 0x55..., odd-only 0xAA..., all-zero 0x0) + bypass check.
    even_mask = sum(1 << i for i in range(0, vlen // 8, 2))
    odd_mask = sum(1 << i for i in range(1, vlen // 8, 2))
    for mask_val in (0, even_mask, odd_mask, (1 << (vlen // 8)) - 1):
        for sep in (6, 7, 8):
            for r in range(32):
                memory[r] = model.regs[r] = (
                    mask_val if r == 0 else rng.getrandbits(vlen)
                )
            ops_masked = [
                (0, "clmul", 64, min(4, elems_per_reg), 0, 0, 16, 8, 24, 2, None),
                (sep, "clmulh", 64, min(4, elems_per_reg), 0, 1, 20, 16, 24, 2, None),
            ]
            for _, name, sew, vl, start, vm, vd, vs2, vs1, f3, sub in ops_masked:
                _, f6, used_f3, used_sub, model_name = encode_op(
                    name, vd, vs2, vs1, vm, f3, sub
                )
                execute(
                    model,
                    model_name,
                    sew,
                    vl,
                    start,
                    vm,
                    vd,
                    vs2,
                    vs1,
                    0,
                    f6,
                    used_f3,
                    used_sub,
                )
            issue_at = {0: 0, sep: 1}
            for cyc in range(60):
                if cyc in issue_at:
                    _, name, sew, vl, start, vm, vd, vs2, vs1, f3, sub = ops_masked[
                        issue_at[cyc]
                    ]
                    insn, _, _, _, _ = encode_op(name, vd, vs2, vs1, vm, f3, sub)
                    dut.i_insn.value = insn
                    dut.i_sew.value = 3
                    dut.i_vl.value = vl
                    dut.i_vstart.value = 0
                    dut.i_scalar.value = 0
                    dut.i_valid.value = 1
                else:
                    dut.i_valid.value = 0
                await FallingEdge(dut.i_clk)
                if cyc > sep and int(dut.o_idle.value):
                    break
            assert memory == model.regs, (
                f"masked carry corrupted bypass at mask={mask_val:#x} sep={sep}"
            )

    # 4. 3-op WAW-then-RAW youngest-wins priority & 3-op S=4 AES/GHASH/CLMUL chains.
    # P1(vl=2) -> P2(vl=1) -> P3(vl=2) at [0,2,6] exercises intra-pair split S=4 bypass:
    # lane 0 takes P2 (5'b10100), lane 1 takes P1 (bypass_hi == 5'b00100).
    saw_cl_10100 = await run_sequence(
        [
            (0, "clmul", 64, 2, 0, 1, 24, 8, 16, 2, None),
            (2, "clmul", 64, 1, 0, 1, 24, 10, 12, 2, None),
            (4, "clmul", 64, 2, 0, 1, 28, 24, 16, 2, None),
        ],
        expect_byp_pattern=(0, 0b10100),
    )
    assert saw_cl_10100, "expected 5'b10100 multi-hit bypass on 3-op vclmul WAW+RAW"
    if elems_per_reg >= 4:
        # 4-lane partial-vl WAW+RAW: P1(vl=4) -> P2(vl=1/2/3) -> P3(vl=4) across all 4 lanes.
        for mid_vl in (1, 2, 3):
            await run_sequence(
                [
                    (0, "clmul", 64, 4, 0, 1, 24, 8, 16, 2, None),
                    (2, "clmulh", 64, mid_vl, 0, 1, 24, 10, 12, 2, None),
                    (4, "clmul", 64, 4, 0, 1, 28, 24, 16, 2, None),
                ],
                expect_byp_pattern=(0, 0b10100),
            )

    saw_gh_10100 = await run_sequence(
        [
            (0, "GHSH", 32, 4, 0, 1, 24, 8, 16, None, None),
            (2, "KF1", 32, 4, 0, 1, 24, 12, 0, None, 1),
            (4, "GHSH", 32, 4, 0, 1, 24, 16, 20, None, None),
        ],
        expect_byp_pattern=(2, 0b10100),
    )
    assert saw_gh_10100, (
        "expected 5'b10100 multi-hit bypass on 3-op vghsh -> vaeskf1 -> vghsh at [0,2,6]"
    )

    saw_aes_10100 = await run_sequence(
        [
            (0, "EM", 32, 4, 0, 1, 24, 8, 0, None, None),
            (2, "KF1", 32, 4, 0, 1, 24, 12, 0, None, 1),
            (4, "EM", 32, 4, 0, 1, 24, 16, 0, None, None),
        ],
        expect_byp_pattern=(2, 0b10100),
    )
    assert saw_aes_10100, (
        "expected 5'b10100 multi-hit bypass on 3-op vaesem -> vaeskf1 -> vaesem at [0,2,6]"
    )

    saw_aes_10001 = await run_sequence(
        [
            (0, "EM", 32, 4, 0, 1, 24, 8, 0, None, None),
            (4, "EM", 32, 4, 0, 1, 24, 12, 0, None, None),
            (4, "EM", 32, 4, 0, 1, 24, 16, 0, None, None),
        ],
        expect_byp_pattern=(2, 0b10001),
    )
    assert saw_aes_10001, (
        "expected 5'b10001 multi-hit bypass on 3-op S=4 AES chain at [0,4,8]"
    )

    # 5. Empty body (vl=0 / vstart>=vl) and nonzero vstart fallback.
    await run_sequence(
        [
            (0, "clmul", 64, 0, 0, 1, 16, 8, 24, 2, None),
            (1, "clmul", 64, 2, 2, 1, 16, 8, 24, 2, None),
            (1, "clmul", 64, 2, 1, 1, 16, 8, 24, 2, None),
        ]
    )
    dut._log.info(
        "stream_bypass_hazards passed (VLEN=%d, VRF_REG_DATA=%d)", vlen, int(reg_data)
    )


@cocotb.test()
async def reset_group_writes(dut: Any) -> None:
    """Interrupt an eight-register operation and immediately reuse its destination."""
    vlen = len(dut.o_wdata)
    latency = 8 + int(dut.VRF_REG_DATA.value)
    memory, writes = await start_ports(dut)
    model = Model(vlen)
    rng = random.Random(0xACED + vlen)
    checked = 0

    async def issue(
        f6: int, field: int, sew: int, start: int, vl: int, vm: int
    ) -> None:
        opcode = 0x57 if f6 == 13 else 0x77
        dut.i_insn.value = (
            f6 << 26 | vm << 25 | 8 << 20 | field << 15 | 2 << 12 | 16 << 7 | opcode
        )
        dut.i_sew.value = sew.bit_length() - 4
        dut.i_vstart.value = start
        dut.i_vl.value = vl
        assert dut.o_idle.value and not dut.o_we.value
        dut.i_valid.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0
        assert not dut.o_idle.value

    for name, f6, field, sew in (
        ("MS", 0x2D, 24, 64),
        ("GHSH", 0x2C, 24, 32),
        ("EM", 0x29, 2, 32),
        ("clmulh", 13, 24, 64),
    ):
        # Leave a group at each end undisturbed. A split SHA-512 group
        # starts two clocks later and writes alternate clocks at VLEN 128.
        split = name == "MS" and vlen == 128
        vm = int(name != "clmulh")
        start = 4 if vm else 1
        vl = 8 * vlen // sew - start
        per = min(256, vlen) // sew
        size = sew // 8
        initial = [rng.getrandbits(vlen) for _ in range(32)]
        initial[0] = ((1 << vlen) - 1) // 3
        model.regs = initial.copy()
        execute(model, name, sew, vl, start, vm, 16, 8, 24, 0, f6, 2, field)
        # Predict the visible prefix at each possible reset edge, including
        # any write already offered on that edge.
        schedule = {}
        for beat, base in enumerate(range(start - start % per, vl, per)):
            enables = sum(
                ((1 << size) - 1) << (i * size % (vlen // 8))
                for i in range(max(base, start), min(base + per, vl))
                if vm or (initial[0] >> i) & 1
            )
            cycle = latency + (2 + 2 * beat if split else beat)
            if enables:
                schedule[cycle] = (16 + base * sew // vlen, enables)

        prefix = initial.copy()
        expected = []
        for edge in range(1, cycle + 1):
            memory[:] = initial
            writes.clear()
            await issue(f6, field, sew, start, vl, vm)
            for _ in range(edge - 1):
                await FallingEdge(dut.i_clk)
            dut.i_rst.value = 1
            await FallingEdge(dut.i_clk)
            dut.i_rst.value = 0
            if edge in schedule:
                reg, enables = schedule[edge]
                expected.append((reg, enables))
                mask = sum(255 << (8 * j) for j in range(vlen // 8) if enables >> j & 1)
                prefix[reg] = (prefix[reg] & ~mask) | (model.regs[reg] & mask)
            assert writes == expected and memory == prefix, (
                name,
                edge,
                writes,
                expected,
            )

            # A new key and the partially written destination must be read
            # from the register file on the very first request after reset.
            fresh = Model(vlen)
            fresh.regs = prefix.copy()
            memory[8] = fresh.regs[8] = rng.getrandbits(vlen)
            execute(fresh, "EF", 32, 8, 0, 1, 16, 8, 3, 0, 0x29, 2, 3)
            writes.clear()
            await issue(0x29, 3, 32, 0, 8, 1)
            for tick in range(latency + int(vlen == 128)):
                assert not dut.o_idle.value, (name, edge)
                assert bool(dut.o_we.value) == (tick >= latency - 1), (name, edge, tick)
                await FallingEdge(dut.i_clk)
            assert dut.o_idle.value and not dut.o_we.value
            assert writes == (
                [(16, 0xFFFF), (17, 0xFFFF)] if vlen == 128 else [(16, 0xFFFF_FFFF)]
            )
            assert memory == fresh.regs, (name, edge)
            checked += 1
        assert prefix == model.regs
    dut._log.info("%d group reset edges and immediate reissues checked", checked)
