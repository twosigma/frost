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

"""Trace AXI errors through cpu_top to the trap handler, retirement or fatal stop."""

from typing import Any

import cocotb

from cocotb_tests.integration.test_coherent_cpu_faults import literal
from cocotb_tests.integration.test_cpu_top import (
    System,
    addi,
    csr,
    load,
    store,
    trap_program,
)
from testrig.atomics import lr, sc

NORMAL = 0x30000
DDR = 0x80000000
MMIO = 0x40000000
DONE = MMIO + 8
MCAUSE, MEPC, MTVAL = MMIO + 0x10, MMIO + 0x18, MMIO + 0x20
SLVERR = 2


# Only the observed defect is expected. Setup failures, missing responses,
# timeouts and any other mismatch must still fail the regression.
class RejectedScDataError(AssertionError):
    """The store-fault handler read the rejected bytes from L0."""


class VectorStopError(AssertionError):
    """The memory unit stopped the hart with the vector load still at the head."""


async def normal_sc(dut: Any, width: int, reject: bool) -> None:
    """Read back the same dword on success or at entry to the store-fault handler."""
    s = System(dut)
    old = 0x1122334400000055
    new = 0x99
    s.memory.update(enumerate(old.to_bytes(8, "little"), NORMAL))
    if reject:
        s.error_writes.add(NORMAL)
    body = [0x00030237, addi(6, 0, new)]  # lui x4, 0x30
    if width == 4:
        body.append(load(12, 4, 0, 3))  # Prime the dword before LR.W.
    body.append(lr(5, 4, width).word)
    probe = (load(12, 4, 0, 3), store(12, 1, 0x28, 3), store(5, 1, 0x30, 3))
    pc = trap_program(
        s,
        body + [sc(11, 6, 4, width).word, store(11, 1, 0x38, 3), *probe],
        trap_prefix=probe,
    ) + 4 * len(body)

    await s.reset()
    cpu = dut.hart.cpu_inst
    lq = cpu.u_tomasulo.u_lq
    hits: list[tuple[int, int]] = []
    traps: list[int] = []
    replies: list[tuple[int, int]] = []

    def observe() -> None:
        if s.b and s.b[3] == NORMAL and int(dut.o_axi_bready.value):
            replies.append((s.cycle, s.b[2]))
        if int(cpu.trap_taken.value):
            traps.append(s.cycle)
        # Ignore any speculative LD from the fall-through path.
        if traps and int(lq.o_l0_hit.value) and int(lq.sq_check_addr_q.value) == NORMAL:
            hits.append((s.cycle, int(lq.cache_lookup_data.value)))

    s.before_edge = observe
    await s.until_write(MTVAL if reject else DONE, timeout=2000)
    values = {addr: data for _, addr, data in s.effects}
    backing = int.from_bytes(bytes(s.memory[NORMAL + i] for i in range(8)), "little")
    observed = values[MMIO + 0x28]
    reads = [t for t, op, a, *_ in s.transactions if op == "read" and a == NORMAL]
    dut._log.info(
        f"SC.{'D' if width == 8 else 'W'} pc={pc:#x} addr={NORMAL:#x} "
        f"AR={reads} B={replies} trap={traps} handler L0={hits} "
        f"RAM={backing:#x} LD={observed:#x}"
    )
    assert [resp for _, resp in replies] == [SLVERR if reject else 0]
    assert [v for _, addr, v in s.effects if addr == NORMAL] == [new]
    mask = (1 << (width * 8)) - 1
    assert values[MMIO + 0x30] == old & mask  # LR
    updated = (old & ~mask) | new
    if reject:
        dut._log.info(
            f"mcause={values[MCAUSE]} mepc={values[MEPC]:#x} mtval={values[MTVAL]:#x}"
        )
        assert len(traps) == 1 and replies[0][0] < traps[0]
        assert DONE not in values and MMIO + 0x38 not in values
        assert (values[MCAUSE], values[MEPC], values[MTVAL]) == (7, pc, NORMAL)
        assert backing == old
        if observed == updated:
            assert reads and reads[-1] < replies[0][0]
            assert hits and hits[-1][1] == observed
            raise RejectedScDataError(
                f"handler LD read {observed:#x}, RAM holds {backing:#x}"
            )
    else:
        assert not traps and values[MMIO + 0x38] == 0
        assert backing == updated
    assert observed == backing


@cocotb.test()
@cocotb.parametrize(width=[8, 4])
async def accepted_normal_sc_updates_memory(dut: Any, width: int) -> None:
    """Check the bytes changed by SC in RAM and a subsequent LD."""
    await normal_sc(dut, width, False)


@cocotb.test(expect_error=RejectedScDataError)
@cocotb.parametrize(width=[8, 4])
async def rejected_normal_sc_visible_in_handler_ld(dut: Any, width: int) -> None:
    """Check that the handler reads the pre-SC dword after SLVERR."""
    await normal_sc(dut, width, True)


class CachedAccess(System):
    """Correlate 64-byte AXI fills and the hart's independently tagged 32-byte sectors."""

    def __init__(self, dut: Any, bad_lines: tuple[int, ...]) -> None:
        """Start with cold caches and select which line fills fail."""
        super().__init__(dut)
        self.error_reads.update(bad_lines)
        self.allow_fatal = bool(bad_lines)
        self.fatal: int | None = None
        self.fatal_cycle: int | None = None
        self.retired: list[int] = []
        self.fills: dict[int, int] = {}  # line address -> AXI R handshake cycle
        self.writes: list[tuple[int, int, int]] = []  # cycle, tag, address
        self.responses: list[tuple[int, int, int]] = []  # cycle, tag, error

    async def run(
        self, *pcs: int, delay_fill: tuple[int, int] | None = None
    ) -> dict[int, int]:
        """Run to the fall-through marker, the end of the handler or a sticky stop."""
        await self.reset()
        d = self.dut
        h = d.hart
        cpu = h.cpu_inst
        pending: dict[int, int] = {}
        traps: list[int] = []

        def observe() -> None:
            valid = int(d.o_debug_commit_valid.value)
            if valid & 1 and (pc := int(d.o_debug_commit_pc.value)) in pcs:
                self.retired.append(pc)
            if valid & 2 and (pc := int(d.o_debug_commit_2_pc.value)) in pcs:
                self.retired.append(pc)
            # A scalar misaligned assist retires on ma_done with its saved PC.
            if int(cpu.ma_done.value) and (pc := int(cpu.ma_fault_pc_q.value)) in pcs:
                self.retired.append(pc)
                d._log.info("%d misaligned access retired at %#x", self.cycle, pc)
            if int(cpu.trap_taken.value) and not int(cpu.trap_no_csr.value):
                traps.append(self.cycle)
            if int(h.line_req_valid.value) and int(h.line_req_ready.value):
                tag, addr = int(h.line_req_id.value), int(h.line_req_addr.value)
                if int(h.line_req_write.value):
                    self.writes.append((self.cycle, tag, addr))
                d._log.info("%d sector id=%d addr=%#x", self.cycle, tag, addr)
            if int(h.line_resp_valid.value):
                tag, err = int(h.line_resp_id.value), int(h.line_resp_error.value)
                self.responses.append((self.cycle, tag, err))
                d._log.info("%d sector response id=%d error=%d", self.cycle, tag, err)
            if int(d.o_axi_arvalid.value) and int(d.i_axi_arready.value):
                addr = int(d.o_axi_araddr.value)
                if addr >= DDR:
                    assert int(d.o_axi_arsize.value) == 6
                    pending[int(d.o_axi_arid.value)] = addr
            if self.r and int(d.o_axi_rready.value) and self.r[1] in pending:
                _, ident, _, status = self.r
                addr = pending.pop(ident)
                assert addr not in self.fills
                assert status == (SLVERR if addr in self.error_reads else 0)
                self.fills[addr] = self.cycle
                d._log.info(
                    "%d AXI R id=%d line=%#x resp=%d", self.cycle, ident, addr, status
                )

        self.before_edge = observe
        for _ in range(2000):
            await self.step()
            if delay_fill is not None and self.reads:
                due, ident, data, status = self.reads[-1]
                line, cycles = delay_fill
                if pending.get(ident) == line:
                    self.reads[-1] = (due + cycles, ident, data, status)
                    delay_fill = None
            if int(d.o_fatal_error.value):
                self.fatal = int(d.o_fatal_addr.value)
                self.fatal_cycle = self.cycle
                d._log.info("%d fatal=%#x", self.cycle, self.fatal)
                for _ in range(50):
                    await self.step()
                    assert int(d.o_fatal_error.value)
                    assert int(d.o_fatal_addr.value) == self.fatal
                    assert not int(d.o_debug_commit_valid.value)
                assert not self.effects and not traps
                break
            if self.effects and self.effects[-1][1] in (DONE, MTVAL):
                break
        else:
            raise AssertionError(
                f"No outcome at {pcs[-1]:#x}, last transfers {self.transactions[-6:]}"
            )

        assert self.error_reads <= self.fills.keys()
        values = {a: data for _, a, data in self.effects}
        report = {hex(a): hex(data) for a, data in values.items()}
        d._log.info(f"pc={pcs[-1]:#x} commit={self.retired} trap={traps} MMIO={report}")
        return values


SEGMENT_FF = 0x23026407  # vlseg2e32ff.v v8, (x4)
UNIT_FF = 0x03026407  # vle32ff.v v8, (x4)
INDEXED = 0x06A26407  # vluxei32.v v8, (x4), v10


async def vector_load(dut: Any, op: int, offset: int, bad_line: int | None) -> None:
    """Load two elements with a cold line boundary at or within element one."""
    s = CachedAccess(dut, () if bad_line is None else (bad_line,))
    base = DDR + offset
    s.memory[base] = 0x55
    s.memory[base + (8 if op == SEGMENT_FF else 4)] = 0x77
    body = literal(4, base) + [
        addi(5, 0, 0x600),
        csr(0, 5, 0x300, 2),  # Set mstatus.VS
        0xC1017057,  # vsetivli zero, 2, e32, m1, tu, mu
    ]
    if op == INDEXED:
        body += [0x5208A557, 0x96A13557]  # vid.v v10 then vsll.vi v10, v10, 2
    report = [
        csr(5, 0, 0xC20, 2),  # Read vl before extracting both e32 results.
        0xC180F057,  # vsetivli zero, 1, e64, m1, tu, mu
        0x42802357,  # vmv.x.s x6, v8
        store(5, 1, 0x28, 3),
        store(6, 1, 0x30, 3),
    ]
    pc = trap_program(
        s,
        body + [op] + report,
        trap_prefix=(csr(5, 0, 0x008, 2), store(5, 1, 0x38, 3)),  # vstart
    ) + 4 * len(body)
    dut._log.info("load=%#x base=%#x", op, base)
    values = await s.run(pc)
    assert set(s.fills) == ({DDR} if bad_line == DDR else {DDR, DDR + 64})
    if s.fatal is not None:
        cpu = dut.hart.cpu_inst
        assert int(cpu.vec_vmu_fatal.value) and not s.retired
        assert int(cpu.head_valid.value) and int(cpu.rob_trap_pc.value) == pc
        assert s.fatal == (DDR + 32 if bad_line == DDR else DDR + 64)
        _, tag, error = s.responses[-1]
        assert tag >= 2 and error == 1 and not s.writes
        raise VectorStopError(f"fatal {s.fatal:#x} with load {pc:#x} still at the head")
    if bad_line == DDR or (bad_line is not None and op == INDEXED):
        assert not s.retired and DONE not in values
        assert values[MCAUSE] == 5 and values[MEPC] == pc
        assert values[MTVAL] == (base if bad_line == DDR else bad_line)
        assert values[MMIO + 0x38] == int(bad_line != DDR)
    else:
        assert len(s.retired) == 1 and DONE in values
        assert values[MMIO + 0x28] == (2 if bad_line is None else 1)
        assert values[MMIO + 0x30] & 0xFFFFFFFF == 0x55
        if bad_line is None:
            assert values[MMIO + 0x30] >> 32 == 0x77


@cocotb.test()
async def cached_vector_loads_retire_on_okay(dut: Any) -> None:
    """Check VL and both elements on the same four paths without errors."""
    for op, offset in ((SEGMENT_FF, 56), (INDEXED, 60), (UNIT_FF, 60), (UNIT_FF, 59)):
        await vector_load(dut, op, offset, None)


@cocotb.test()
async def checked_ff_access_fault_and_trim(dut: Any) -> None:
    """Check an aligned FF load traps on element zero and trims on element one."""
    for addr in (DDR, DDR + 64):
        await vector_load(dut, UNIT_FF, 60, addr)


@cocotb.test(expect_error=VectorStopError)
async def segment_ff_stops_before_vl_trim(dut: Any) -> None:
    """Expect the load to retire with VL one after the second line fails."""
    await vector_load(dut, SEGMENT_FF, 56, DDR + 64)


@cocotb.test(expect_error=VectorStopError)
async def segment_ff_stops_before_element_zero_trap(dut: Any) -> None:
    """Expect a load access fault with vstart zero on the first line."""
    await vector_load(dut, SEGMENT_FF, 56, DDR)


@cocotb.test(expect_error=VectorStopError)
async def indexed_load_stops_before_element_one_trap(dut: Any) -> None:
    """Expect a load access fault with vstart one at the second index."""
    await vector_load(dut, INDEXED, 60, DDR + 64)


@cocotb.test(expect_error=VectorStopError)
async def unaligned_ff_stops_before_vl_trim(dut: Any) -> None:
    """Expect VL one when the second element straddles the bad line."""
    await vector_load(dut, UNIT_FF, 59, DDR + 64)


async def split_store(
    dut: Any,
    failed_ids: tuple[int, ...],
    *,
    translated: bool = False,
    delay: tuple[int, int] | None = None,
    back_to_back: bool = False,
) -> CachedAccess:
    """Split SD across cold lines and check the failed sectors in response order."""
    addr = 0x200FFC if translated else DDR + 60
    sectors = (DDR + 0xFE0, DDR + 0x5000) if translated else (DDR + 32, DDR + 64)
    lines = tuple(a & ~63 for a in sectors)
    s = CachedAccess(dut, tuple(lines[rid] for rid in failed_ids))
    data = 0x1122334455667788
    body = literal(4, addr) + literal(6, data)
    if translated:
        # Sv39 with MPRV=S. Map the two data pages apart and leave MMIO at its PA.
        for address, pte in (
            (DDR + 0x2000, (0x80003 << 10) | 1),
            (DDR + 0x2008, (0x40000 << 10) | 0xC7),
            (DDR + 0x3008, (0x80004 << 10) | 1),
            (DDR + 0x4000, (0x80000 << 10) | 0xC7),
            (DDR + 0x4008, (0x80005 << 10) | 0xC7),
        ):
            s.memory.update(enumerate(pte.to_bytes(8, "little"), address))
        body += literal(11, (8 << 60) | 0x80002) + [csr(0, 11, 0x180), 0x12000073]
        body += literal(11, 0x20800) + [csr(0, 11, 0x300)]
    stores = [sectors]
    if back_to_back:
        # Use different physical sectors and reuse IDs 0 and 1 on the next SD.
        prior_addr = 0x20003C if translated else DDR + 0x103C
        prior_base = DDR if translated else DDR + 0x1000
        body += literal(5, prior_addr) + [store(6, 5, 0, 3)]
        stores.insert(0, (prior_base + 32, prior_base + 64))
    pc = trap_program(
        s, body + [store(6, 4, 0, 3), load(7, 4, 0, 3), store(7, 1, 0x28, 3)]
    ) + 4 * len(body)
    pcs = (pc - 4, pc) if back_to_back else (pc,)
    delay_fill = (lines[delay[0]], delay[1]) if delay is not None else None
    values = await s.run(*pcs, delay_fill=delay_fill)
    assert [(tag, addr) for _, tag, addr in s.writes] == [
        (tag, addr) for pair in stores for tag, addr in enumerate(pair)
    ]
    for i, pair in enumerate(stores):
        # Both writes must have been accepted before either fill returns.
        assert s.writes[2 * i + 1][0] < min(s.fills[a & ~63] for a in pair)
    if back_to_back:
        assert sorted(response[1:] for response in s.responses[:2]) == [(0, 0), (1, 0)]
        assert s.responses[1][0] < s.writes[2][0]
    assert tuple(s.retired) == (pcs[:-1] if failed_ids else pcs)
    if failed_ids:
        assert tuple(tag for _, tag, err in s.responses if err) == failed_ids
        expected_fatal = sectors[failed_ids[0]]
        assert s.fatal == expected_fatal, f"expected fatal address {expected_fatal:#x}"
    else:
        assert s.fatal is None and values[MMIO + 0x28] == data
    return s


@cocotb.test()
@cocotb.parametrize(translated=[False, True])
async def split_store_succeeds_on_okay(dut: Any, translated: bool) -> None:
    """Reload the stored dword across the sector boundary."""
    await split_store(dut, (), translated=translated)


@cocotb.test()
@cocotb.parametrize(translated=[False, True], lower_first=[False, True])
async def upper_store_error_names_upper_sector(
    dut: Any, translated: bool, lower_first: bool
) -> None:
    """Name the upper physical sector even after the lower write succeeds."""
    s = await split_store(
        dut, (1,), translated=translated, delay=(1, 80) if lower_first else None
    )
    if lower_first:
        assert [response[1:] for response in s.responses] == [(0, 0), (1, 1)]
    else:
        assert s.responses[0][1:] == (1, 1)


@cocotb.test()
@cocotb.parametrize(upper_first=[False, True], translated=[False, True])
async def lower_store_error_names_lower_sector(
    dut: Any, upper_first: bool, translated: bool
) -> None:
    """Expect the lower write sector on a lower line failure in either order."""
    s = await split_store(
        dut, (0,), translated=translated, delay=(0, 80) if upper_first else None
    )
    if upper_first:
        assert [response[1:] for response in s.responses] == [(1, 0), (0, 1)]
    else:
        assert s.responses[0][1:] == (0, 1)


@cocotb.test()
@cocotb.parametrize(first_id=[0, 1])
async def both_store_errors_preserve_first_sector(dut: Any, first_id: int) -> None:
    """Deliver both write errors and hold the address after the second arrives."""
    s = await split_store(
        dut, (first_id, 1 - first_id), delay=(0, 12) if first_id else None
    )
    assert len(s.responses) == 2
    assert s.fatal_cycle is not None
    assert s.responses[0][0] < s.fatal_cycle < s.responses[1][0]


@cocotb.test()
@cocotb.parametrize(failed_id=[0, 1])
async def back_to_back_split_store_error_names_current_sector(
    dut: Any, failed_id: int
) -> None:
    """Retire one split SD before the next faults on its own translated sector."""
    await split_store(dut, (failed_id,), translated=True, back_to_back=True)
