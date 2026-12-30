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

"""Check coherent atomic faults, exactly-once IO reads, parked service and reset."""

from collections.abc import Callable
from typing import Any

import cocotb

from cocotb_tests.integration.test_cpu_top import (
    System as MemorySystem,
    addi,
    csr,
    load,
    pointers,
    store,
    trap_program,
)
from cocotb_tests.cache.l2_index import l2_alias, l2_set
from cocotb_tests.cache.test_coherence_home import CTAG_BITS, unpack
from config import RVY, RVY_HYBRID

# PBMTE. In the hybrid RVY build menvcfg.Y (bit 9) also has to be set for the
# instructions of ``pointers`` to be legal in S mode.
MENVCFG = 1 << 62 | (1 << 9 if RVY_HYBRID else 0)


class System(MemorySystem):
    """Enable DMA ingress while the CPU uses the shared home."""

    def __init__(self, dut: Any) -> None:
        """Keep the ordinary AXI memory and enable coherent observations."""
        super().__init__(dut, coherence=True)

    def watch_atomic(self, pc: int, *, fault: bool = False) -> None:
        """Check the integrated guard for a single straight-line cached atomic.

        These programs start at reset, issue 32-bit instructions without
        redirects up to pc, then either take the owner's fault or retire it.
        """
        hart = self.dut.hart
        cpu = hart.cpu_inst
        tag = ((pc - self.boot) // 4) % 32
        active = retired = False
        selected = launched = installed = released = False

        def observe() -> None:
            nonlocal active, retired, selected, launched, installed, released
            # The debug program evicts the reserved line, forcing the SC
            # through the home. Its U is distinct from the local write ack.
            home_live = selected and not released
            if not fault:
                assert bool(cpu.i_coherent_atomic_live.value) == home_live
            assert bool(cpu.o_coherent_atomic_protected.value) == active
            if active:
                assert int(cpu.coherent_atomic_tag.value) == tag
                assert not (cpu.i_coh_admit_valid.value and cpu.o_coh_admit_ready.value)
            if cpu.coherent_arm_valid.value or (active and not retired):
                assert cpu.head_valid.value and int(cpu.head_tag.value) == tag
                assert int(cpu.rob_trap_pc.value) == pc
            if cpu.o_coherent_sc_valid.value:
                assert active and not fault
                assert (
                    int(cpu.o_coherent_sc_tag.value),
                    int(cpu.o_coherent_sc_addr.value),
                    int(cpu.o_coherent_sc_size.value),
                ) == (tag, 0x80000000, 3)
                if cpu.i_coherent_sc_ready.value:
                    assert not selected
                    selected = True
            if hart.data_memory_cached_byte_write_enable.value:
                assert home_live and retired and not launched
                assert hart.coherent_write_sc.value and hart.coherent_write_atomic.value
                assert (
                    int(hart.coherent_write_tag.value),
                    int(hart.data_memory_address.value),
                    int(hart.data_memory_cached_byte_write_enable.value),
                    int(hart.data_memory_cached_write_data.value),
                ) == (tag, 0x80000000, 0xFF, 99)
                launched = True
            if cpu.i_coherent_sc_write_done.value:
                assert active and retired and not fault
                assert launched and not installed and home_live
                assert int(cpu.i_coherent_sc_write_tag.value) == tag
                installed = True
            if (
                home_live
                and hart.i_coherent_u_valid.value
                and hart.o_coherent_u_ready.value
            ):
                if int(hart.i_coherent_u.value) & 0xFFFFFFFF == 0x80000000:
                    assert installed
                    released = True
            if not active:
                if cpu.coherent_arm_valid.value:
                    assert int(cpu.coherent_arm_tag.value) == tag
                    active = not any(
                        int(pin.value)
                        for pin in (
                            cpu.flush_all,
                            cpu.lq_router_flush_all,
                            cpu.trap_taken,
                            cpu.xret_taken,
                            cpu.i_fatal_stop,
                            cpu.step_done_set,
                            cpu.step_done_q,
                        )
                    )
                return
            if cpu.trap_taken.value:
                assert fault and not retired and not cpu.i_coherent_atomic_live.value
                active = False
            elif retired:
                active = home_live
            elif cpu.rob_commit_valid_raw.value:
                assert not fault and home_live and cpu.o_coherent_sc_commit.value
                retired = True

        self.before_edge = observe

    async def dma(
        self,
        address: int,
        data: int | None = None,
        check: Callable[[], None] | None = None,
        *,
        strobe: int = 1,
    ) -> int:
        """Hold a sector request until accepted. Writes default to byte zero."""
        d = self.dut
        accepted = len(self.coherent_requests)
        returned = len(self.coherent_responses)
        d.i_coherent_req_addr.value = address
        d.i_coherent_req_id.value = 3
        d.i_coherent_req_write.value = int(data is not None)
        d.i_coherent_req_wdata.value = data or 0
        d.i_coherent_req_wstrb.value = strobe if data is not None else 0
        d.i_coherent_req_valid.value = 1
        for _ in range(20000):
            await self.step()
            if check:
                check()
            if len(self.coherent_requests) != accepted:
                break
        else:
            raise AssertionError("DMA request did not enter the home")
        d.i_coherent_req_valid.value = 0
        for _ in range(20000):
            if len(self.coherent_responses) != returned:
                ident, result, error = self.coherent_responses[returned]
                assert ident == 3 and not error
                return result
            await self.step()
            if check:
                check()
        raise AssertionError("DMA response did not complete")


def literal(register: int, value: int) -> list[int]:
    """Encode an unsigned constant with eleven-bit immediate chunks."""
    chunks = []
    while value:
        chunks.append(value & 2047)
        value >>= 11
    result = [addi(register, 0, chunks.pop() if chunks else 0)]
    for chunk in reversed(chunks):
        result.append(
            (11 << 20) | (register << 15) | (1 << 12) | (register << 7) | 0x13
        )
        if chunk:
            result.append(
                (chunk << 20) | (register << 15) | (6 << 12) | (register << 7) | 0x13
            )
    return result


def l2_conflict_offset(dut: Any, address: int) -> int:
    """Return a positive 12-bit offset whose address shares the hashed L2 set."""
    cache_bytes = int(dut.L2_CACHE_BYTES.value)
    ways = int(dut.L2_WAYS.value)
    line_bytes = int(dut.L2_LINE_BYTES.value)
    stride = cache_bytes // ways
    candidate = l2_alias(address, address + stride, cache_bytes, ways, line_bytes)
    assert candidate != address
    assert l2_set(candidate, cache_bytes, ways, line_bytes) == l2_set(
        address, cache_bytes, ways, line_bytes
    )
    offset = candidate - address
    assert 0 < offset < 2048
    return offset


@cocotb.test()
async def misaligned_amo_does_not_arm(dut: Any) -> None:
    """Check an address fault precedes atomic ownership and memory effects."""
    for size, offset in ((2, 2), (3, 2), (3, 4)):
        system = System(dut)
        address = 0x80000000 + offset
        body = literal(4, address) + pointers(4) + [addi(7, 0, 99)]
        fault_index = len(body)
        body += [(7 << 20) | (4 << 15) | (size << 12) | (6 << 7) | 0x2F]
        fault_pc = trap_program(system, body) + 4 * fault_index
        await system.reset()
        for _ in range(20000):
            await system.step()
            assert not int(dut.hart.cpu_inst.o_coherent_atomic_protected.value)
            effects = {addr: value for _, addr, value in system.effects}
            if 0x40000020 in effects:
                break
        else:
            raise AssertionError("Misaligned AMO did not report its exception")
        assert effects[0x40000010] == 6
        assert effects[0x40000018] == fault_pc
        assert effects[0x40000020] == address
        assert 0x40000008 not in effects
        assert not any(
            0x80000000 <= addr < 0x80000020 for _, _, addr, *_ in system.transactions
        )


@cocotb.test()
async def amo_refill_fault_releases_selected_owner(dut: Any) -> None:
    """Check a selected AMO reports its own clean fault without a write."""
    for size in (2, 3):
        system = System(dut)
        address = 0x80000000
        body = literal(4, address) + pointers(4) + [addi(7, 0, 99)]
        fault_index = len(body)
        body += [(7 << 20) | (4 << 15) | (size << 12) | (6 << 7) | 0x2F]
        fault_pc = trap_program(system, body) + 4 * fault_index
        system.memory[address] = 123
        system.error_reads.add(address)
        await system.reset()
        system.watch_atomic(fault_pc, fault=True)
        protected = False
        for _ in range(20000):
            await system.step()
            protected |= bool(dut.hart.cpu_inst.o_coherent_atomic_protected.value)
            effects = {addr: value for _, addr, value in system.effects}
            if 0x40000020 in effects:
                break
        else:
            raise AssertionError("AMO refill fault did not report its exception")
        assert protected
        assert effects[0x40000010] == 7
        assert effects[0x40000018] == fault_pc
        assert effects[0x40000020] == address
        assert 0x40000008 not in effects
        assert system.memory[address] == 123
        assert not int(dut.hart.coherent_atomic_live.value)
        assert not int(dut.hart.cpu_inst.o_coherent_atomic_protected.value)
        assert not any(
            kind == "write" and 0x80000000 <= addr < 0x80000020
            for _, kind, addr, *_ in system.transactions
        )


@cocotb.test()
async def sc_matches_cached_address_and_size(dut: Any) -> None:
    """Check exact LR/SC address and size matching in both tiers."""
    initial = 0x1122334455667788
    for cached in (False, True):
        for lr_size, sc_size, offset in (
            (2, 2, 4),
            (2, 3, 0),
            (3, 2, 0),
            (2, 2, 0),
            (3, 3, 0),
            (2, 2, 8),
            (3, 3, 8),
        ):
            system = System(dut)
            address = 0x80000000 if cached else 0x3000
            body = literal(4, address) + [addi(7, 0, 0x99), addi(9, 4, offset)]
            body += pointers(4, 9)
            body += [(2 << 27) | (4 << 15) | (lr_size << 12) | (5 << 7) | 0x2F]
            body += [
                (3 << 27) | (7 << 20) | (9 << 15) | (sc_size << 12) | (6 << 7) | 0x2F
            ]
            body += [load(8, 4, 0, 3), load(12, 4, 8, 3), 0x400005B7] + pointers(11)
            body += [
                store(6, 11, 0x10, 3),
                store(8, 11, 0x18, 3),
                store(12, 11, 0x20, 3),
                0x0000006F,
            ]
            system.program(body)
            for byte in range(8):
                system.memory[address + byte] = (initial >> (8 * byte)) & 255
                system.memory[address + 8 + byte] = ((~initial) >> (8 * byte)) & 255
            await system.reset()
            neighbor = await system.until_write(0x40000020)
            assert neighbor == (initial ^ 0xFFFFFFFFFFFFFFFF)
            success = lr_size == sc_size and offset == 0
            mask = ((1 << (8 * (1 << sc_size))) - 1) << (8 * offset)
            expected = (
                (initial & ~mask) | (0x99 << (8 * offset)) if success else initial
            )
            context = (cached, lr_size, sc_size, offset)
            reports = [
                (addr, value)
                for _, addr, value in system.effects
                if 0x40000010 <= addr <= 0x40000020
            ]
            assert reports == [
                (0x40000010, int(not success)),
                (0x40000018, expected),
                (0x40000020, initial ^ 0xFFFFFFFFFFFFFFFF),
            ], context


@cocotb.test()
async def sc_neighbor_word_by_region(dut: Any) -> None:
    """Compare LR.W on the high word followed by SC.W on the low word."""
    for address in (0x3000, 0x8000_0000):
        system = System(dut)
        system.program(
            literal(4, address)
            + [addi(9, 4, 4)]
            + pointers(4, 9)
            + [
                addi(7, 0, 0x99),
                0x1004A2AF,  # lr.w x5, (x9)
                0x1872232F,  # sc.w x6, x7, (x4)
                load(8, 4, 0, 3),
                0x400005B7,
            ]
            + pointers(11)
            + [
                store(6, 11, 0x10, 3),
                store(8, 11, 0x18, 3),
                0x0000006F,
            ]
        )
        await system.reset()
        value = await system.until_write(0x40000018)
        status = {addr: data for _, addr, data in system.effects}[0x40000010]
        dut._log.info("base=%#x SC.W=%d readback=%#x", address, status, value)
        assert (status, value) == (1, 0), hex(address)


@cocotb.test()
async def sc_refill_fault_preserves_virtual_address(dut: Any) -> None:
    """Check SC cause, EPC, virtual fault address and completion disposal."""
    for translated in (False, True):
        s = System(dut)
        physical = 0x80000000
        conflict = l2_conflict_offset(dut, physical)
        virtual = 0x200000 if translated else physical
        body = []
        if translated:
            for address, pte in (
                (0x80002000, (0x80003 << 10) | 1),
                (0x80003008, (0x80000 << 10) | 0xC7),
            ):
                for byte in range(8):
                    s.memory[address + byte] = (pte >> (8 * byte)) & 255
            body += literal(11, (8 << 60) | 0x80002) + [csr(0, 11, 0x180), 0x12000073]
            body += literal(11, 0x20800) + [csr(0, 11, 0x300)]
        body += literal(4, virtual) + pointers(4) + [addi(7, 0, 99)]
        body += [(2 << 27) | (4 << 15) | (3 << 12) | (5 << 7) | 0x2F]
        # The evicting load depends on the LR's result, so its L2 refill
        # follows the LR's even when the L1D has several misses in flight.
        # With RVY the YADDRW that makes x10 a pointer reads x10, keeping it.
        body += [(5 << 20) | (5 << 15) | (4 << 12) | (10 << 7) | 0x33]
        body += [(4 << 20) | (10 << 15) | (10 << 7) | 0x33] + pointers(10)
        body += [load(8, 10, conflict, 3)]
        fault_index = len(body)
        body += [(3 << 27) | (7 << 20) | (4 << 15) | (3 << 12) | (6 << 7) | 0x2F]
        fault_pc = trap_program(s, body) + 4 * fault_index
        s.memory[physical] = 123
        await s.reset()
        for _ in range(20000):
            await s.step()
            if any(
                kind == "read" and addr == physical
                for _, kind, addr, *_ in s.transactions
            ):
                s.error_reads.add(physical)
                break
        else:
            raise AssertionError(
                f"LR did not reach memory: translated={translated}, effects={s.effects}, transactions={s.transactions[-25:]}"
            )
        assert await s.until_write(0x40000020) == virtual
        effects = {address: value for _, address, value in s.effects}
        assert effects[0x40000010] == 7
        assert effects[0x40000018] == fault_pc
        assert 0x40000008 not in effects
        assert physical not in effects
        assert (
            sum(
                kind == "read" and addr == physical
                for _, kind, addr, *_ in s.transactions
            )
            == 2
        )
        assert s.memory[physical] == 123


@cocotb.test()
async def debug_halt_waits_for_selected_sc(dut: Any) -> None:
    """Check delayed SC ownership and exact write completion before debug entry."""
    s = System(dut)
    address = 0x80000000
    conflict = l2_conflict_offset(dut, address)
    body = literal(4, address) + pointers(4) + [addi(7, 0, 99)]
    body += [(2 << 27) | (4 << 15) | (3 << 12) | (5 << 7) | 0x2F]
    body += [load(8, 4, conflict, 3)]
    body += [(3 << 27) | (7 << 20) | (4 << 15) | (3 << 12) | (6 << 7) | 0x2F]
    s.program(body + [0x0000006F])
    s.memory[address] = 123
    await s.reset()
    s.watch_atomic(s.boot + 4 * (len(body) - 1))
    for _ in range(20000):
        await s.step()
        if (
            sum(
                kind == "read" and addr == address
                for _, kind, addr, *_ in s.transactions
            )
            == 2
        ):
            assert int(dut.hart.coherent_atomic_live.value)
            s.reads = [
                (due + 100, ident, value, status)
                for due, ident, value, status in s.reads
            ]
            break
    else:
        raise AssertionError("The selected SC did not reach its refill")
    dut.i_dbg_haltreq.value = 1
    for _ in range(40):
        await s.step()
        assert not int(dut.o_dbg_parked.value)
        assert int(dut.hart.coherent_atomic_live.value)
    writes = 0
    for _ in range(20000):
        writes += int(dut.hart.coherent_sc_write_done.value)
        await s.step()
        if int(dut.o_dbg_parked.value):
            break
    else:
        raise AssertionError("Debug entry did not follow SC completion")
    assert writes == 1
    assert not int(dut.hart.coherent_atomic_live.value)
    assert not int(dut.hart.coherent_sc_pending.value)


async def debug_go(system: System, address: int) -> None:
    """Redirect a parked CPU and hold GO through its acceptance edge."""
    dut = system.dut
    dut.i_dbg_go_addr.value = address
    dut.i_dbg_go.value = 1
    for _ in range(2000):
        await system.step()
        if int(dut.o_dbg_go_taken.value):
            break
    else:
        raise AssertionError("Debug command did not start")
    await system.step()
    dut.i_dbg_go.value = 0


@cocotb.test()
async def completed_step_precedes_following_atomic(dut: Any) -> None:
    """Check one stepped LR stops before a following SC or AMO can acquire."""
    for address, operation in (
        (0x80000000, 3),
        (0x80000000, 0),
        (0x3000, 3),
        (0x3000, 0),
    ):
        s = System(dut)
        stepped_pc = 0x2000
        s.program([0x0000006F])
        s.program([0x0000006F], 0x17C00)
        setup = literal(4, address) + pointers(4) + [addi(7, 0, 99)]
        setup += literal(11, stepped_pc) + pointers(11) + [csr(0, 11, 0x7B1)]
        setup += [addi(11, 0, 7), csr(0, 11, 0x7B0), 0x7B200073]
        s.program(setup, 0x1200)
        s.program(
            [csr(10, 0, 0x7B1, 2), 0x400005B7]
            + pointers(11)
            + [store(10, 11, 0x30, 3), 0x00100073],
            0x1300,
        )
        s.program(
            [
                (2 << 27) | (4 << 15) | (3 << 12) | (5 << 7) | 0x2F,
                (operation << 27) | (7 << 20) | (4 << 15) | (3 << 12) | (6 << 7) | 0x2F,
                0x0000006F,
            ],
            stepped_pc,
        )
        s.memory[address] = 123
        await s.reset()
        dut.i_dbg_haltreq.value = 1
        for _ in range(2000):
            await s.step()
            if int(dut.o_dbg_parked.value):
                break
        else:
            raise AssertionError("Initial debug entry did not complete")
        dut.i_dbg_haltreq.value = 0
        await debug_go(s, 0x1200)
        for _ in range(2000):
            await s.step()
            if not int(dut.o_debug_mode.value):
                break
        else:
            raise AssertionError("Debug setup did not resume the stepped LR")

        def entry_wins() -> None:
            # Debug entry after the stepped LR must veto every attempt to
            # select the next atomic, even if no home transaction follows.
            cpu = dut.hart.cpu_inst
            assert not cpu.o_coherent_atomic_protected.value
            assert not cpu.o_coherent_sc_valid.value
            assert not (
                cpu.u_tomasulo.o_lq_mem_read_en.value
                and int(cpu.u_tomasulo.o_coherent_read_kind.value) == 2
            )

        s.before_edge = entry_wins
        retired = []
        for _ in range(2000):
            await s.step()
            valid = int(dut.o_debug_commit_valid.value)
            if valid & 1:
                retired.append(int(dut.o_debug_commit_pc.value))
            if valid & 2:
                retired.append(int(dut.o_debug_commit_2_pc.value))
            assert not int(dut.hart.coherent_atomic_live.value)
            if int(dut.o_dbg_parked.value):
                break
        else:
            raise AssertionError(
                f"Completed step did not enter debug: address={address:#x}, operation={operation}, retired={retired}"
            )
        assert s.memory[address] == 123
        s.before_edge = None
        assert retired == [stepped_pc], retired
        assert int(dut.hart.cpu_inst.csr_dpc.value) == stepped_pc + 4
        assert not int(dut.hart.cpu_inst.coherent_atomic_active.value)
        await debug_go(s, 0x1300)
        assert await s.until_write(0x40000030) == stepped_pc + 4
        for _ in range(2000):
            await s.step()
            if int(dut.o_dbg_parked.value):
                break
        else:
            raise AssertionError("Debug command did not finish after single-step entry")
        assert not int(dut.o_dbg_cmd_err.value)


@cocotb.test()
async def parked_hart_serves_dirty_dma(dut: Any) -> None:
    """Service dirty DMA reads and byte writes during debug halt and WFI."""
    for debug in (True, False):
        s = System(dut)
        address = 0x80000000
        body = literal(4, address) + pointers(4)
        body += [addi(7, 0, 0x155), addi(8, 0, 0x166)]
        body += [store(7, 4, 0, 3), store(8, 4, 32, 3), 0x400005B7] + pointers(11)
        body += [store(7, 11, 0x10, 3)]
        body += [0x0000006F] if debug else [0x10500073, 0x0000006F]
        s.program(body)
        s.program([0x0000006F], 0x17C00)
        await s.reset()
        assert await s.until_write(0x40000010) == 0x155
        if debug:
            dut.i_dbg_haltreq.value = 1
        for _ in range(2000):
            await s.step()
            parked = (
                bool(dut.o_dbg_parked.value)
                if debug
                else bool(dut.hart.cpu_inst.wfi_waiting_q.value)
            )
            if parked:
                break
        else:
            raise AssertionError(f"Hart did not park: debug={debug}")

        def check_parked() -> None:
            """Keep the selected park condition throughout coherence service."""
            if debug:
                assert int(dut.o_dbg_parked.value)
            else:
                # The WFI holds the ROB head and does not retire. wfi_waiting_q
                # drops for a cycle after a younger partial flush, such as the
                # early recovery of the JAL behind the WFI (EarlyJalRecovery).
                cpu = dut.hart.cpu_inst
                assert int(cpu.rob_head_is_wfi.value) and int(cpu.head_valid.value)
                assert not int(cpu.rob_commit_valid_raw.value)
                assert not int(dut.o_debug_mode.value)

        l1d = dut.hart.gen_coherent_tier.hart_cache.l1d
        wrapper = dut.hart.cpu_inst.u_tomasulo
        cut_phases: set[int] = set()
        cut_captured = False
        cut_clean: bool | None = None
        cuts_completed = 0

        def check_cut_edges() -> None:
            """Follow the actual probe through capture, invalidation and reply."""
            nonlocal cut_captured, cut_clean, cuts_completed
            probe = unpack(
                int(l1d.i_p.value), (2, 6, 1, len(l1d.i_address), 2, 2, 9, 5, 3)
            )
            if int(l1d.i_p_valid.value) and int(l1d.o_p_ready.value) and probe[0] == 1:
                assert not cut_captured
                assert int(dut.hart.coherent_cut_hold.value)
                assert int(dut.hart.cut_addr.value) == probe[3]
                assert int(wrapper.u_lq.i_coherent_cut_addr.value) == probe[3]
                cut_captured = True
                cut_clean = None
                cut_phases.clear()
            if cut_captured:
                port = wrapper.u_coherence_port
                if int(port.o_admit_ready.value):
                    cut_clean = bool(int(port.o_admit_clean.value))
                phase = int(port.inval_phase_q.value)
                if phase:
                    cut_phases.add(phase)
                if int(l1d.o_r_valid.value) and int(l1d.i_r_ready.value):
                    # A clean admission skips the CPU invalidation phases.
                    assert cut_clean is not None
                    assert cut_phases == (set() if cut_clean else {1, 2, 3})
                    assert not int(dut.hart.coherent_cut_hold.value)
                    cut_captured = False
                    cuts_completed += 1

        s.before_edge = check_cut_edges
        assert all(s.memory.get(address + offset, 0) == 0 for offset in range(64))
        assert await s.dma(address, check=check_parked) & ((1 << 64) - 1) == 0x155
        await s.dma(address + 32, 0x99, check=check_parked)
        assert await s.dma(address + 32, check=check_parked) & ((1 << 64) - 1) == 0x199
        assert await s.dma(address, check=check_parked) & ((1 << 64) - 1) == 0x155
        assert cuts_completed == 1 and not cut_captured
        s.before_edge = None


@cocotb.test()
async def reset_drains_victim_before_id_reuse(dut: Any) -> None:
    """Drain an outstanding victim response across reset before its ID is reused."""
    s = System(dut)
    address = 0x80000000
    conflict = l2_conflict_offset(dut, address)

    def program(first: int, second: int, marker: int = 0x28) -> None:
        """Dirty two lines that conflict in the shared array."""
        body = literal(4, address) + pointers(4)
        body += [addi(7, 0, first), addi(8, 0, second)]
        body += [store(7, 4, 0, 3), store(8, 4, conflict, 3), 0x400005B7] + pointers(11)
        body += [store(8, 11, marker, 3), 0x0000006F]
        s.program(body)

    program(0x55, 0x66, 0x20)
    await s.reset()
    for _ in range(20000):
        await s.step()
        victims = [r for r in s.replies if r[3] == address]
        if victims:
            break
    else:
        raise AssertionError("No dirty victim write reached memory")
    old = victims[0]
    assert not any(addr == address for _, addr in s.completed_writes)
    home = dut.cluster_memory.gen_coherent_tier.home
    assert int(home.wb_valid_q.value)
    s.replies = [
        (due + 2000, ident, status, addr) for due, ident, status, addr in s.replies
    ]
    request_cycles: list[int] = []
    aw_cycles: list[int] = []
    response_cycles: list[int] = []

    def observe_ownership() -> None:
        """Check request, AW and home response ownership before each clock edge."""
        if int(dut.i_rst.value):
            return
        completed = [cycle for cycle, addr in s.completed_writes if addr == address]
        if (
            int(home.o_mem_req_valid.value)
            and int(home.i_mem_req_ready.value)
            and int(home.o_mem_req_write.value)
        ):
            assert int(home.o_mem_req_addr.value) == address
            assert int(home.o_mem_req_id.value) == 16
            assert completed and completed[0] < s.cycle, "Home reused an undrained ID"
            request_cycles.append(s.cycle)
        if (
            int(dut.o_axi_awvalid.value)
            and int(dut.i_axi_awready.value)
            and (
                int(dut.o_axi_awaddr.value) == address
                or int(dut.o_axi_awid.value) == old[1]
            )
        ):
            assert int(dut.o_axi_awaddr.value) == address
            assert int(dut.o_axi_awid.value) == old[1]
            assert completed and completed[0] < s.cycle, "AW reused an undrained ID"
            aw_cycles.append(s.cycle)
        if int(home.i_mem_resp_valid.value) and int(home.i_mem_resp_id.value) & 16:
            assert len(completed) == 2, "Stale B completed the post-reset victim"
            assert request_cycles and aw_cycles
            assert not int(home.i_mem_resp_error.value)
            response_cycles.append(s.cycle)

    s.before_edge = observe_ownership
    dut.i_rst.value = 1
    program(0x77, 0x88)
    for _ in range(5):
        await s.step(reset=True)
    dut.i_rst.value = 0
    for _ in range(20000):
        await s.step()
        if response_cycles and not int(home.wb_valid_q.value):
            break
    else:
        raise AssertionError("Victim ID did not complete both ownership intervals")
    assert len(request_cycles) == len(aw_cycles) == len(response_cycles) == 1
    s.before_edge = None
    assert await s.until_write(0x40000028) == 0x88
    assert await s.dma(address) & ((1 << 64) - 1) == 0x77
    assert await s.dma(address + conflict) & ((1 << 64) - 1) == 0x88


@cocotb.test()
async def local_atomic_defers_control_entry_at_each_phase(dut: Any) -> None:
    """IRQ, debug and a younger exception preserve the local write exactly once."""
    address = 0x80000000
    cache = dut.hart.gen_coherent_tier.hart_cache.l1d
    cpu = dut.hart.cpu_inst
    for sc in (False, True):
        for entry in ("irq", "debug", "exception"):
            stages: tuple[int, ...] = (
                (1, 2, 9, 11, 12, 5, 6, 13) if sc else (1, 2, 9, 10, 11, 12, 5, 6, 13)
            )
            if entry == "exception":
                stages = (11,)
            for stage in stages:
                s = System(dut)
                body = literal(4, address) + pointers(4)
                body += [addi(7, 0, 11), store(7, 4, 0, 3)]
                body += [addi(2, 0, 8), csr(0, 2, 0x304), csr(0, 2, 0x300)]
                body += [addi(7, 0, 99)]
                if sc:
                    body += [(2 << 27) | (4 << 15) | (3 << 12) | (5 << 7) | 0x2F]
                atomic_offset = len(body) * 4
                body += [
                    ((3 << 27) if sc else 0)
                    | (7 << 20)
                    | (4 << 15)
                    | (3 << 12)
                    | (6 << 7)
                    | 0x2F
                ]
                body += [0 if entry == "exception" else 0x0000006F]
                atomic_pc = trap_program(s, body) + atomic_offset
                await s.reset()
                writes = 0
                triggered = False
                for _ in range(20000):
                    protected = int(cpu.coherent_atomic_active.value)
                    if protected and int(cache.phase_q.value) == stage:
                        # Only the atomic's lookup and write phases qualify.
                        op = int(cache.operation_q.value)
                        if int(cache.atomic_local_q.value) or op in (0, 6):
                            if entry == "irq":
                                dut.i_interrupts.value = 1
                            elif entry == "debug":
                                dut.i_dbg_haltreq.value = 1
                            triggered = True
                            break
                    await s.step()
                assert triggered, (sc, entry, stage)
                local_seen = bool(int(cache.atomic_local_q.value))
                for _ in range(20000):
                    writes += int(cache.atomic_done_q.value)
                    local_seen |= bool(int(cache.atomic_local_q.value))
                    if int(cpu.coherent_atomic_active.value):
                        assert not int(cpu.trap_taken.value)
                        assert not int(dut.o_dbg_parked.value)
                    if entry == "debug" and int(dut.o_dbg_parked.value):
                        break
                    if entry != "debug" and any(
                        addr == 0x40000020 for _, addr, _ in s.effects
                    ):
                        break
                    await s.step()
                else:
                    raise AssertionError(
                        f"control entry stalled: {sc=} {entry=} {stage=}"
                    )
                assert local_seen and writes == 1, (sc, entry, stage, writes)
                assert not int(cache.o_atomic_live.value)
                if entry != "debug":
                    effects = {addr: value for _, addr, value in s.effects}
                    assert effects[0x40000010] == (
                        (1 << 63) | 3 if entry == "irq" else 2
                    )
                    assert effects[0x40000018] == atomic_pc + 4
                    assert sum(addr == 0x40000010 for _, addr, _ in s.effects) == 1
                result = await s.dma(address)
                assert result & ((1 << 64) - 1) == (99 if sc else 110)


@cocotb.test()
async def atomic_latency_controls(dut: Any) -> None:
    """Measure warm Modified AMOs and SC on fresh Shared sectors."""
    cache = dut.hart.gen_coherent_tier.hart_cache.l1d
    cpu = dut.hart.cpu_inst
    for scenario in ("warm_amo", "warm_sc", "fresh_sc"):
        s = System(dut)
        address = 0x80000000
        body = literal(4, address) + pointers(4) + [addi(7, 0, 1)]
        if scenario != "fresh_sc":
            body += [store(7, 4, 0, 3)]
        pcs = set()
        for index in range(8):
            if scenario != "warm_amo":
                body += [(2 << 27) | (4 << 15) | (3 << 12) | (5 << 7) | 0x2F]
            pcs.add(s.boot + 4 * len(body))
            body += [
                ((3 << 27) if scenario != "warm_amo" else 0)
                | (7 << 20)
                | (4 << 15)
                | (3 << 12)
                | (6 << 7)
                | 0x2F
            ]
            if scenario == "fresh_sc" and index != 7:
                body += [addi(4, 4, 32)] + pointers(4)
        body += [0x400000B7] + pointers(1) + [store(7, 1, 0x28, 3), 0x0000006F]
        s.program(body)
        await s.reset()
        reads = []
        retirements = []
        starts = []
        ends = []
        was_protected = False

        def observe() -> None:
            nonlocal was_protected
            protected = bool(int(cpu.coherent_atomic_active.value))
            if protected and not was_protected:
                starts.append(s.cycle)
            if was_protected and not protected:
                ends.append(s.cycle)
            was_protected = protected
            if (
                int(cache.i_read_valid.value) and int(cache.i_read_kind.value) == 2
            ) or (int(cache.i_sc_valid.value) and int(cache.o_sc_ready.value)):
                reads.append(s.cycle)
            valid = int(dut.o_debug_commit_valid.value)
            if valid & 1 and int(dut.o_debug_commit_pc.value) in pcs:
                retirements.append(s.cycle)
            if valid & 2 and int(dut.o_debug_commit_2_pc.value) in pcs:
                retirements.append(s.cycle)

        s.before_edge = observe
        assert await s.until_write(0x40000028) == 1
        assert len(reads) == len(retirements) == len(starts) == len(ends) == 8
        d_read = [b - a for a, b in zip(reads, retirements, strict=True)]
        d_guard = [b - a for a, b in zip(starts, ends, strict=True)]
        dut._log.info(
            "ATOMIC_TIMING %s request_to_retirement=%s protection=%s total=%d",
            scenario,
            d_read,
            d_guard,
            s.cycle,
        )


@cocotb.test(skip=not RVY)
async def tagged_store_reuses_way(dut: Any) -> None:
    """Check the old and pending tags on reuse and the tag read after each burst."""
    cache = dut.hart.gen_coherent_tier.hart_cache.l1d
    address = 0x8001_0000
    fence = 0x0330000F  # fence rw, rw
    sd_a = store(0, 4, 0, 3)  # sd x0, 0(x4)
    sd_b = store(0, 4, 32, 3)  # sd x0, 32(x4)
    sy_a = (store(8, 4, 0, 2) & ~0x7F) | 0x7B  # sy x8, 0(x4)
    sy_b = (store(8, 4, 32, 2) & ~0x7F) | 0x7B  # sy x8, 32(x4)
    ly_a = (load(5, 4, 0, 1) & ~0x7F) | 0x7B  # ly x5, 0(x4)
    ytagr_7 = (0x7A << 25) | (4 << 20) | (5 << 15) | (7 << 7) | 0x7B  # ytagr x7, x5
    # Dependent DIVU chain holds the ROB head without touching L1D/L2 so all
    # three burst stores settle in the SQ and drain back-to-back into L1D.
    divu_4 = (1 << 25) | (10 << 20) | (4 << 15) | (5 << 12) | (6 << 7) | 0x33
    divu_6 = (1 << 25) | (10 << 20) | (6 << 15) | (5 << 12) | (6 << 7) | 0x33
    hold = [divu_4, divu_6, divu_6]
    # Put a tagged capability in x8: hybrid resets in integer pointer mode
    # where AUIPC is untagged, so read ddc; purecap copies x4 via YMV.
    load_cap = (
        [csr(8, 0, 0x03F, 2)]
        if RVY_HYBRID
        else [(0b0000011 << 25) | (4 << 15) | (8 << 7) | 0x7B]
    )
    prefix = literal(4, address) + [0x400000B7] + pointers(1, 4) + load_cap
    prefix += [addi(10, 0, 3)]
    # Place each warmup+burst block inside L2 set 1 (0x40..0x7F mod 128) and
    # spin there so speculative fetch never touches L2 set 0 (0x00..0x3F).
    while (len(prefix) * 4) % 128 != 64:
        prefix.append(addi(0, 0, 0))

    async def run_burst(
        warmup: list[int],
        burst: list[int],
        expected_reuse: tuple[int, int, int, int, int],
        expected_tag: int,
    ) -> tuple[int, list[tuple[int, int, int, int, int]]]:
        s = MemorySystem(dut, boot=0x8000_0000, coherence=True)
        body = (
            prefix
            + warmup
            + [fence]
            + hold
            + burst
            + [fence, ly_a, ytagr_7, store(7, 1, 0x28, 3), 0x0000006F]
        )
        assert (len(body) - len(prefix)) * 4 <= 64
        s.program(body)
        await s.reset()
        await s.start_with_memory()
        reused: list[tuple[int, int, int, int, int]] = []
        pending_reuse: tuple[int, int, int, int] | None = None

        def observe() -> None:
            nonlocal pending_reuse
            if pending_reuse is not None:
                reused.append((*pending_reuse, int(cache.image_ctag_q.value)))
                pending_reuse = None
            if cache.store_reuse_q.value:
                pending_reuse = (
                    int(cache.pending_addr_q.value),
                    int(cache.pending_mask_q.value),
                    int(cache.image_ctag_q.value),
                    int(cache.pending_ctag_q.value),
                )

        s.before_edge = observe
        tag_read = await s.until_write(s.device_base + 0x28)
        await s.step()
        assert pending_reuse is None
        for addr, mask, old_tag, pending_tag, next_tag in reused:
            assert next_tag == pending_tag, (
                f"way reuse at {addr:#x} mask={mask:#x} kept registered tag "
                f"{next_tag} (old={old_tag}, expected pending={pending_tag})"
            )
        assert expected_reuse in reused, reused
        assert tag_read == expected_tag, (
            f"expected LY/YTAGR tag {expected_tag}, got {tag_read:#x}"
        )
        return tag_read, reused

    # Burst 1 (0 -> 1): B writes tag 0, then tagged SY to A reuses A's way.
    tag_after_sy, reused_sy = await run_burst(
        [sd_a, sd_b], [sd_a, sd_b, sy_a], (address, 0xFFFF, 0, 1, 1), 1
    )
    # Burst 2 (1 -> 0): B writes tag 1, then scalar SD to A reuses A's way.
    tag_after_sd, reused_sd = await run_burst(
        [sy_a, sy_b], [sy_a, sy_b, sd_a], (address, 0xFF, 1, 0, 0), 0
    )
    dut._log.info(
        "TAGGED_REUSE tag_after_sy=%d reused_sy=%s tag_after_sd=%d reused_sd=%s",
        tag_after_sy,
        reused_sy,
        tag_after_sd,
        reused_sd,
    )


@cocotb.test()
async def snapshot_sc_latency(dut: Any) -> None:
    """Check that a DMA snapshot preserves LR and the sector's write permission."""
    s = System(dut)
    address = 0x80000000
    cache = dut.hart.gen_coherent_tier.hart_cache.l1d
    cpu = dut.hart.cpu_inst
    body = literal(4, address) + pointers(4) + [addi(7, 0, 11), store(7, 4, 0, 3)]
    body += [0x400000B7] + pointers(1)
    body += literal(9, 0x123456789ABCDEF) + [addi(10, 0, 3)]
    body += [(2 << 27) | (4 << 15) | (3 << 12) | (5 << 7) | 0x2F]
    body += [(1 << 25) | (10 << 20) | (9 << 15) | (5 << 12) | (9 << 7) | 0x33] * 3
    body += [addi(7, 0, 99)]
    # A device byte read the bench answers only after the DMA read below has
    # returned. The SC arms only at the head of the ROB, so it cannot reach
    # the L1D before the reader has downgraded the line, however far the CPU
    # ran ahead while the LR's line was filled.
    gate = s.device_base + 4
    body += [load(12, 1, 4, 4)]
    sc_pc = s.boot + 4 * len(body)
    body += [(3 << 27) | (7 << 20) | (4 << 15) | (3 << 12) | (6 << 7) | 0x2F]
    body += [store(6, 1, 0x28, 3), 0x0000006F]
    s.program(body)
    await s.reset()
    events: dict[str, int] = {}
    acquisitions = 0
    held = 1 << 62

    def hold_gate() -> None:
        """Defer the answer to the gating read once the CPU has issued it."""
        # At most one read is accepted per cycle, and it is the newest read;
        # a write accepted in the same cycle is recorded after it.
        if any(item[:3] == (s.cycle, "read", gate) for item in s.transactions[-2:]):
            _, ident, value, status = s.reads[-1]
            s.reads[-1] = (held, ident, value, status)
            events["gate_read"] = s.cycle

    def observe() -> None:
        nonlocal acquisitions
        protected = bool(int(cpu.coherent_atomic_active.value))
        if protected:
            events.setdefault("guard_start", s.cycle)
        elif "guard_start" in events:
            events.setdefault("guard_end", s.cycle)
        if int(cache.i_sc_valid.value) and int(cache.o_sc_ready.value):
            assert "request" not in events
            events["request"] = s.cycle
        if "request" in events:
            acquisitions += bool(
                int(cache.o_d_valid.value) & int(cache.i_d_ready.value) & 1
            )
        valid = int(dut.o_debug_commit_valid.value)
        if (valid & 1 and int(dut.o_debug_commit_pc.value) == sc_pc) or (
            valid & 2 and int(dut.o_debug_commit_2_pc.value) == sc_pc
        ):
            assert "retire" not in events
            events["retire"] = s.cycle

    s.before_edge = observe
    for _ in range(20000):
        if int(cache.i_reservation_valid.value):
            break
        await s.step()
        hold_gate()
    else:
        raise AssertionError("LR did not establish a reservation")
    assert await s.dma(address, check=hold_gate) & ((1 << 64) - 1) == 11
    assert "request" not in events
    s.reads = [(s.cycle if r[0] == held else r[0], *r[1:]) for r in s.reads]
    assert await s.until_write(0x40000028) == 0
    assert acquisitions == 0
    dut._log.info(
        "ATOMIC_TIMING snapshot_sc request_to_retirement=%d protection=%d total=%d",
        events["retire"] - events["request"],
        events["guard_end"] - events["guard_start"],
        s.cycle,
    )
    assert await s.dma(address) & ((1 << 64) - 1) == 99


@cocotb.test()
async def local_amo_operators_widths_and_order_bits(dut: Any) -> None:
    """Every AMO W/D operator preserves neighbors for all aq/rl encodings."""
    initial = 0xF123456789ABCDEF
    operand = 0x812345670FEDCBA9
    address = 0x80000000
    for size, offset in ((2, 0), (2, 4), (3, 0)):
        bits = 8 * (1 << size)
        mask = (1 << bits) - 1
        old = (initial >> (offset * 8)) & mask
        rhs = operand & mask
        signed_old = old - (1 << bits) if old >> (bits - 1) else old
        signed_rhs = rhs - (1 << bits) if rhs >> (bits - 1) else rhs
        answers = {
            0: old + rhs,
            1: rhs,
            4: old ^ rhs,
            8: old | rhs,
            12: old & rhs,
            16: min(signed_old, signed_rhs),
            20: max(signed_old, signed_rhs),
            24: min(old, rhs),
            28: max(old, rhs),
        }
        for opcode, updated in answers.items():
            for order in range(4):
                s = System(dut)
                body = literal(4, address) + pointers(4) + literal(7, initial)
                body += [store(7, 4, 0, 3), addi(9, 4, offset)] + pointers(9)
                body += literal(7, operand)
                body += [
                    (opcode << 27)
                    | (order << 25)
                    | (7 << 20)
                    | (9 << 15)
                    | (size << 12)
                    | (6 << 7)
                    | 0x2F
                ]
                body += [load(8, 4, 0, 3), 0x400000B7] + pointers(1)
                body += [store(6, 1, 0x10, 3), store(8, 1, 0x18, 3), 0x0000006F]
                s.program(body)
                await s.reset()
                result = await s.until_write(0x40000018)
                effects = {addr: value for _, addr, value in s.effects}
                expected = (initial & ~(mask << (offset * 8))) | (
                    (updated & mask) << (offset * 8)
                )
                assert result == expected, (size, offset, opcode, order)
                assert effects[0x40000010] == signed_old & ((1 << 64) - 1)


def _pbmt_load_program(s: System, pbmt: int, frame: int, *, sweep: bool) -> int:
    """Enter S mode with an Sv39 mapping for one load, returning its PC."""
    root, level1 = 0x80002000, 0x80003000

    def word(address: int, value: int) -> None:
        for offset, byte in enumerate(value.to_bytes(8, "little")):
            s.memory[address + offset] = byte

    word(root, ((level1 >> 12) << 10) | 1)
    word(root + 8, ((0x40000000 >> 12) << 10) | 0xC7)
    word(level1, 0xCF)  # Ordinary executable low memory for S-mode code.
    word(level1 + 8, ((frame >> 12) << 10) | 0xC7 | (pbmt << 61))
    boot = literal(2, 0x1400) + pointers(2) + [csr(0, 2, 0x305)]
    boot += literal(2, MENVCFG) + [csr(0, 2, 0x30A)]
    boot += literal(2, (8 << 60) | (root >> 12))
    boot += [csr(0, 2, 0x180), 0x12000073]
    boot += [addi(2, 0, 8), csr(0, 2, 0x304)]  # mie.MSIE
    boot += literal(2, (1 << 11) | (1 << 7)) + [csr(0, 2, 0x300)]
    boot += literal(2, 0x1200) + pointers(2) + [csr(0, 2, 0x341), 0x30200073]
    s.program(boot)
    body = literal(1, 0x40000000) + literal(4, 0x200000) + pointers(1, 4)
    body += [addi(7, 0, 0)]
    if not sweep:
        # Warm the DTLB with a different register before the delayed LD.
        body += [load(6, 4, 0x10, 3), 0x0FF0000F]  # fence iorw, iorw
    load_pc = 0x1200 + 4 * len(body)
    if sweep:
        # LBU from the pop register. Wait for the handler's mcause in x7
        # even if the interrupt arrives several cycles after retirement.
        body += [load(3, 4, 4, 4), 0x00038063]  # beq x7, x0, .
    else:
        body += [load(3, 4, 0x18, 3)]
    body += [store(3, 1, 0x28, 3), 0x0000006F]
    s.program(body, 0x1200)
    s.program(
        [
            csr(7, 0, 0x342, 2),
            store(7, 1, 0x10, 3),
            csr(8, 0, 0x341, 2),
            store(8, 1, 0x18, 3),
            0x30200073,
        ],
        0x1400,
    )
    s.program([0x0000006F], 0x17C00)
    s.program([csr(8, 0, 0x7B1, 2), store(8, 1, 0x30, 3), 0x7B200073], 0x1600)
    return load_pc


async def _pbmt_interrupt_trial(
    dut: Any, pbmt: int, frame: int, register: int, fire: int | None
) -> tuple[int, list[int], int, int, int]:
    """Return first router acceptance, AR cycles, retirement, resume offset and byte."""
    s = System(dut)
    load_pc = _pbmt_load_program(s, pbmt, frame, sweep=True)
    s.memory[register] = 0xA5
    await s.reset()
    cpu = dut.hart.cpu_inst
    commits: list[int] = []
    launches: list[int] = []
    reads: list[int] = []

    def observe() -> None:
        if (
            int(cpu.o_uncached_read_enable.value)
            and int(cpu.o_uncached_addr.value) == register
        ):
            launches.append(s.cycle)
        valid = int(dut.o_debug_commit_valid.value)
        if valid & 1 and int(dut.o_debug_commit_pc.value) == load_pc:
            commits.append(s.cycle)
        if valid & 2 and int(dut.o_debug_commit_2_pc.value) == load_pc:
            commits.append(s.cycle)

    s.before_edge = observe
    for _ in range(5000):
        if s.cycle + 1 == fire:
            dut.i_interrupts.value = 1
        start = len(s.transactions)
        await s.step()
        # System records handshakes on AR, including requests whose R beat
        # the CPU might discard. A stalled ARVALID counts only once.
        for cycle, kind, addr, size, _, _ in s.transactions[start:]:
            if kind == "read" and addr <= register < addr + (1 << size):
                assert addr == register and size == 0
                reads.append(cycle)
                # Model a consumed byte at the memory-backed register.
                # The AXI model has already sampled the first value.
                s.memory[register] = 0x5A
        if fire is None and commits:
            assert len(launches) == len(reads) == 1
            assert launches[0] < reads[0] < commits[0]
            return launches[0], reads, commits[0], 0, 0
        if s.effects:
            dut.i_interrupts.value = 0
            if s.effects[-1][1] == 0x40000028:
                break
    else:
        raise AssertionError((hex(register), fire, reads, s.effects[-5:]))
    assert len(commits) == 1, commits
    assert len(launches) == len(reads) and launches, (fire, launches, reads)
    assert [a for _, a, _ in s.effects] == [0x40000010, 0x40000018, 0x40000028]
    assert s.effects[0][2] == (1 << 63) | 3
    resume = s.effects[1][2] - load_pc
    assert resume in (0, 4), (fire, resume)
    return launches[0], reads, commits[0], resume, s.effects[2][2]


async def _pbmt_interrupt_sweep(dut: Any, pbmt: int) -> None:
    name = "IO" if pbmt == 2 else "NC"
    failures = []
    for frame, register in (
        (0x40000000, 0x40000004),  # Physical device control
        (0x80000000, 0xC0000004),  # DDR uncached alias at the CPU boundary
        (0, 4),  # Low BRAM has no alias bit
    ):
        # Calibrate against the actual load, including the walk and AXI stalls.
        # Start early enough to interrupt before the router can accept it.
        launch, accepts, retire, _, _ = await _pbmt_interrupt_trial(
            dut, pbmt, frame, register, None
        )
        dut._log.info(
            "PBMT_%s reg=%#x baseline router=%d AR=%d commit=%d",
            name,
            register,
            launch,
            accepts[0],
            retire,
        )
        # PMA devices are protected even with PBMT=NC. For NC memory MSIP
        # reaches trap entry two cycles later. Entry on the router acceptance
        # edge cancels the read. Later entry through the commit indication
        # requires replay. AXI backpressure changes the gap from launch to AR.
        replayable = pbmt == 1 and frame != 0x40000000
        seen_before = seen_after = False
        for fire in range(accepts[0] - 20, retire + 5):
            first, reads, commit, resume, result = await _pbmt_interrupt_trial(
                dut, pbmt, frame, register, fire
            )
            seen_before |= resume == 0
            seen_after |= resume == 4
            dut._log.info(
                "PBMT_%s reg=%#x irq=%d reads=%s commit=%d mepc-load=%d result=%#x",
                name,
                register,
                fire,
                reads,
                commit,
                resume,
                result,
            )
            replay = replayable and launch < fire + 2 <= retire
            if (
                len(reads) != (2 if replay else 1)
                or result != (0x5A if replay else 0xA5)
                or (
                    replay
                    and (resume != 0 or first != launch or reads[0] != accepts[0])
                )
                or (not replay and fire >= accepts[0] and resume == 0)
            ):
                failures.append((hex(register), fire, reads, resume, result))
        assert seen_before and seen_after
    assert not failures, failures


@cocotb.test()
async def pbmt_io_interrupt_sweep(dut: Any) -> None:
    """Every PBMT=IO load reads exactly once across the MSIP window."""
    await _pbmt_interrupt_sweep(dut, 2)


@cocotb.test()
async def pbmt_nc_interrupt_sweep(dut: Any) -> None:
    """Only NC memory replays after MSIP, even when mapped to the same PA as IO."""
    await _pbmt_interrupt_sweep(dut, 1)


@cocotb.test()
async def pbmt_alias_control_entry(dut: Any) -> None:
    """Delay R by 500 cycles. IRQ/debug must replay NC and wait for IO retirement."""
    cpu = dut.hart.cpu_inst
    alias = 0xC0000018
    for pbmt in (1, 2):
        for entry in ("irq", "debug"):
            s = System(dut)
            load_pc = _pbmt_load_program(s, pbmt, 0x80000000, sweep=False)
            s.memory[alias] = 0x11
            await s.reset()
            for _ in range(20000):
                await s.step()
                if any(
                    kind == "read" and address == alias
                    for _, kind, address, *_ in s.transactions
                ):
                    break
            else:
                raise AssertionError(
                    f"Alias read did not reach AXI: {pbmt=} {entry=} "
                    f"transactions={s.transactions[-12:]} effects={s.effects[-6:]}"
                )
            assert s.reads
            first_accept = s.cycle
            # Change the register after AR. Only a duplicate request could
            # read 0x22. Hold the original R beat with IRQ or halt pending.
            due, ident, value, status = s.reads[-1]
            first_reply = due + 500
            s.reads[-1] = (first_reply, ident, value, status)
            s.memory[alias] = 0x22
            control_cycles: list[int] = []
            retirements: list[int] = []

            def observe_entry() -> None:
                if not control_cycles and not retirements:
                    assert int(cpu.device_read_shield_q.value) == (pbmt == 2)
                if (
                    int(dut.o_debug_commit_valid.value) & 1
                    and int(dut.o_debug_commit_pc.value) == load_pc
                ):
                    retirements.append(s.cycle)
                if (
                    int(dut.o_debug_commit_valid.value) & 2
                    and int(dut.o_debug_commit_2_pc.value) == load_pc
                ):
                    retirements.append(s.cycle)
                if int(cpu.trap_taken.value):
                    control_cycles.append(s.cycle)

            s.before_edge = observe_entry
            if entry == "irq":
                dut.i_interrupts.value = 1
            else:
                dut.i_dbg_haltreq.value = 1
            for _ in range(2000):
                await s.step()
                if control_cycles:
                    break
            else:
                raise AssertionError(f"Missing control entry: {pbmt=} {entry=}")
            if pbmt == 2:
                assert len(retirements) == 1, retirements
                assert first_accept < first_reply <= retirements[0] < control_cycles[0]
            else:
                assert not retirements
                assert first_accept < control_cycles[0] < first_reply
            dut.i_interrupts.value = 0
            if entry == "debug":
                for _ in range(2000):
                    if int(dut.o_dbg_parked.value):
                        break
                    await s.step()
                else:
                    raise AssertionError("Debug entry did not park the CPU")
                dut.i_dbg_haltreq.value = 0
                await debug_go(s, 0x1600)
            assert await s.until_write(0x40000028) == (0x11 if pbmt == 2 else 0x22)
            assert len(retirements) == 1, retirements
            reads = [item for item in s.transactions if item[1:3] == ("read", alias)]
            assert len(reads) == (1 if pbmt == 2 else 2), (pbmt, entry, reads)
            assert all(size == 3 and cache == 0 for _, _, _, size, cache, _ in reads)
            effects = {address: value for _, address, value in s.effects}
            if entry == "irq":
                assert effects[0x40000010] == (1 << 63) | 3
                assert effects[0x40000018] == (load_pc + 4 if pbmt == 2 else load_pc)
            else:
                assert effects[0x40000030] == (load_pc + 4 if pbmt == 2 else load_pc)
            dut._log.info(
                "PBMT load pbmt=%d entry=%s reads=%d result=%#x commit=%d trap=%d",
                pbmt,
                entry,
                len(reads),
                effects[0x40000028],
                retirements[0],
                control_cycles[0],
            )


@cocotb.test()
async def pbmt_alias_window_leaf_store_faults(dut: Any) -> None:
    """Fault a store through an NC leaf that names the DDR alias window itself.

    PPN 0xC0000 is in the window, not in the physical map, so an S-mode store
    through {NC, RW, PPN 0xC0000} must take a store access fault (cause 7, mtval
    the VA) and send nothing to the window. cpu_top has no alias decode: the SoC
    sends a transfer in the window to DDR with bit 30 cleared, so the write list
    has to show that none was made. The trap reports are the only writes.
    """
    root, level1 = 0x80002000, 0x80003000
    ddr, alias, va = 0x80000000, 0xC0000000, 0x200000
    old, new = 0x1122334455667788, 0x0123456789ABCDEF
    s = System(dut)

    def word(address: int, value: int) -> None:
        s.memory.update(enumerate(value.to_bytes(8, "little"), address))

    word(root, ((level1 >> 12) << 10) | 1)
    word(root + 8, ((0x40000000 >> 12) << 10) | 0xC7)
    word(level1, 0xCF)  # Ordinary executable low memory for S-mode code.
    word(level1 + 8, ((alias >> 12) << 10) | 0xC7 | (1 << 61))  # NC, RW
    word(ddr, old)
    boot = literal(2, MENVCFG) + [csr(0, 2, 0x30A)]
    boot += literal(2, (8 << 60) | (root >> 12))
    boot += [csr(0, 2, 0x180), 0x12000073]  # satp, sfence.vma
    boot += literal(2, 1 << 11) + [csr(0, 2, 0x300)]  # mstatus.MPP = S
    boot += literal(2, 0x1200) + pointers(2)
    boot += [csr(0, 2, 0x341), 0x30200073]  # mepc, mret
    trap_program(s, boot)
    body = literal(4, va) + pointers(4) + literal(3, new)
    store_pc = 0x1200 + 4 * len(body)
    # sd, fence iorw,iorw, then report that the store retired.
    body += [store(3, 4, 0, 3), 0x0FF0000F, store(3, 1, 0x28, 3), 0x0000006F]
    s.program(body, 0x1200)
    await s.reset()
    for _ in range(20000):
        await s.step()
        if any(a in (0x40000020, 0x40000028) for _, a, _ in s.effects):
            break
    else:
        raise AssertionError(f"No store result: {s.transactions[-12:]} {s.effects}")
    for _ in range(500):  # Give any further write time to appear.
        await s.step()

    # Every write of the run at any address, in order and with repeats.
    writes = [
        (address, size, cache)
        for _, kind, address, size, cache, _ in s.transactions
        if kind == "write"
    ]
    stored = [(address, value) for _, address, value in s.effects]
    window_reads = [
        address
        for _, kind, address, *_ in s.transactions
        if kind == "read" and alias <= address < alias + (1 << 30)
    ]

    def ddr_word() -> int:
        return int.from_bytes(bytes(s.memory[ddr + i] for i in range(8)), "little")

    dut._log.info(
        "alias-window store: writes=%s data=%s window reads=%s DDR[%#x]=%#x",
        [(hex(a), size, cache) for a, size, cache in writes],
        [(hex(a), hex(v)) for a, v in stored],
        window_reads,
        ddr,
        ddr_word(),
    )
    assert ddr_word() == old, hex(ddr_word())
    assert not window_reads, window_reads
    # The trap handler reports cause, PC and VA, and nothing else is written.
    reports = [0x40000010, 0x40000018, 0x40000020]
    assert stored == list(zip(reports, (7, store_pc, va))), stored
    assert writes == [(address, 3, 0) for address in reports], writes


async def _amo_mp_dma(
    dut: Any,
    size: int,
    lane: int,
    resident: bool,
    delay: int,
    release: bool,
    ordered: bool,
    skew: int | str,
) -> tuple[int, int]:
    """Run one message exchange. Skew is DMA start minus hart start in clocks."""
    from collections import deque

    from cocotb_tests.integration.memory_order import (
        SPIN,
        CoherentTrace,
        FetchGate,
        atomic,
        signals,
    )
    from cocotb_tests.integration.test_cpu_top import _jal_x0

    s = System(dut)
    data, flag, entry = 0x81000000, 0x81000040, 0x1100
    geometry = signals(dut, "L2_CACHE_BYTES L2_WAYS L2_LINE_BYTES")
    assert l2_set(data, *geometry) != l2_set(flag, *geometry)
    mask = ((1 << (1 << size)) - 1) << lane
    one = 1 << (8 * lane)
    body = literal(10, data + lane) + literal(11, flag + lane) + pointers(10, 11)
    body += [addi(12, 0, 1)]
    if resident:
        body += [load(16, 11, 0, size)]
    if resident or not release:
        body += [load(14, 10, 0, size)]
    if release:
        pair = [store(12, 10, 0, size), atomic(1, 0, 11, 12, size, int(ordered))]
    else:
        # A dependent second setup load verifies a real L0 hit on zero.
        # With RVY the YADDRW that makes x13 a pointer reads x13, keeping it.
        body += [(14 << 20) | (10 << 15) | (13 << 7) | 0x33] + pointers(13)
        body += [load(15, 13, 0, size)]
        pair = [atomic(0, 5, 11, 0, size, 2 * int(ordered)), load(6, 10, 0, size)]
    jump = s.boot + 4 * len(body)
    s.program(body + [_jal_x0(entry - jump)])
    s.program(pair + [SPIN], entry)
    await s.reset()
    t = CoherentTrace(s, delay)
    t.events = deque(maxlen=256)
    gate = FetchGate(t, entry, delay)
    c, h = t.cache, t.home
    params = f"{release=} {ordered=} {size=} {lane=} {resident=} {delay=} {skew=}"
    t.log(f"{params} pre-edge {data:x}=0 {flag:x}=0 entry={entry:x}")
    data_ar: list[tuple[int, int]] = []
    data_r: list[int] = []
    store_cycles: list[int] = []
    store_hits: list[int] = []
    flag_hits: list[int] = []
    l0_hits: list[int] = []
    primed: set[int] = set()

    def latency(addr: int) -> int:
        if release and addr == data and gate.release_cycle is not None:
            data_ar.append((s.cycle, int(dut.o_axi_arid.value)))
            return 1 + delay + 64
        return gate.latency(addr)

    def observe() -> None:
        n = s.cycle
        if int(h.o_accepted.value):
            # The home registers the identity of the preceding acceptance.
            op, ident, addr = signals(
                h, "o_accepted_opcode o_accepted_q o_accepted_addr"
            )
            if op == 0:  # GetS
                primed.add(addr)
            t.log(f"home@{n - 1} op={op} q={ident:x} {addr:x}")
        if int(h.work_valid.value) and int(h.run.value):
            # Preserve dispatch order too, including any retries.
            op, ident, addr, _ = unpack(
                int(h.work.value), (4, 9, len(h.work_addr_out), 299 + CTAG_BITS)
            )
            t.log(f"dispatch op={op} q={ident:x} {addr:x}")
        if (
            int(t.lq.cache_hit_fast_path.value)
            and int(t.lq.sq_check_addr_q.value) == data + lane
        ):
            l0_hits.append(n)
            t.log("L0 data hit")
        if (
            data_ar
            and not data_r
            and s.r
            and s.r[1] == data_ar[0][1]
            and int(dut.o_axi_rready.value)
        ):
            data_r.append(n)
        if int(c.array_valid.value) and int(c.phase_q.value) == 2:
            op, addr, hit, state = signals(
                c, "operation_q lookup_addr_q array_hit array_state"
            )
            t.log(f"L1D op={op} {addr:x} hit={hit} state={state}")
            if op == 1:  # StoreOp
                store_hits.append(hit)
            if op in (0, 3) and addr // 32 == flag // 32:  # ReadOp or ProbeOp
                flag_hits.append(hit)
        if int(c.array.update_fire.value) and (
            int(c.operation_q.value) == 1
            or (int(c.operation_q.value) == 2 and int(c.selected_grant_store.value))
        ):
            addr, image = signals(c.array, "i_update_addr i_update_data")
            enabled = int(c.pending_mask_q.value)
            t.log(f"store {addr:x}/{enabled:x}={image:x}")
            assert addr // 32 == data // 32 and enabled == mask and image == one, (
                t.dump(params)
            )
            store_cycles.append(n)
        t.history.append(
            f"{n} phase/op/store/atomic/cut={signals(c, 'phase_q operation_q o_pending_store o_atomic_live o_cut_hold')}"
        )

    t.monitor = observe
    s.read_delay = latency
    await gate.ready()
    while not s.memory_served():
        await t.tick(t.start + 65536, "capability tag clear")
    while not any(ret.pc == jump for ret in t.commits):
        await t.tick(t.start + 4096, "setup retirement")
    assert all(ret.value == 0 for ret in t.commits if ret.rd in (14, 15, 16))
    assert (flag in primed) == resident, t.dump(params)
    assert (data in primed) == (resident or not release), t.dump(params)
    if release and resident:
        # Clean Shared copies survive L2 replacement. Displace only the home
        # data line so the store upgrade needs a timed DDR refill even on a hit.
        assert await t.dma(data + l2_conflict_offset(dut, data)) == 0
    if not release:
        assert l0_hits and any(ret.rd == 15 for ret in t.commits), t.dump(
            "L0 not primed"
        )

    flag_hits.clear()
    start = s.cycle
    assert start <= t.start + 65536
    deadline = start + 16384
    t.log(f"start {params}")

    async def tick() -> None:
        if isinstance(skew, int) and s.cycle == start + max(0, -skew):
            gate.release()
        await t.tick(deadline, params)

    async def dma(addr: int, write: bool = False) -> int:
        t.offer(addr, one if write else 0, mask if write else 0)
        while t.offered or t.inflight:
            await tick()
        image = t.responses[-1][2]
        if not write:
            assert image in (0, one), t.dump(params)
        return int(image == one)

    while isinstance(skew, int) and s.cycle < start + skew:
        await tick()
    t.log("DMA start")
    if release:
        while not await dma(flag):
            pass
        result = (1, await dma(data))
        assert not ordered or result == (1, 1), t.dump("release " + params)
    else:
        await dma(data, True)
        if skew == "flag":
            gate.release()
        await dma(flag, True)
        if skew == "done":
            gate.release()

    while not any(ret.pc == entry + 4 for ret in t.commits) or not t.installs:
        await tick()
    first, second = [ret for ret in t.commits if ret.pc in (entry, entry + 4)]
    if release:
        assert len(data_ar) == len(data_r) == len(store_cycles) == 1, t.dump(params)
        assert data_ar[0][0] + 65 + delay <= data_r[0] < store_cycles[0], t.dump(params)
        assert store_hits and store_hits[0] == resident, t.dump(params)
    else:
        assert (first.rd, second.rd) == (5, 6)
        result = (first.value, second.value)
        assert all(v in (0, 1) for v in result)
        assert not ordered or result != (1, 0), t.dump("acquire " + params)
        if skew == "done":
            assert first.value == 1, t.dump("missing flag after both responses")
    assert flag_hits and flag_hits[0] == resident, t.dump(params)
    (install,) = t.installs
    assert install.tag == (second if release else first).tag
    assert install.addr // 32 == flag // 32 and install.mask == mask, t.dump(params)
    assert install.image == (one if release else one * first.value), t.dump(params)
    dut._log.info(
        "AMO_MP %s result=%s elapsed=%d AR=%s R=%s store=%s AMO=%d events=%s",
        params,
        result,
        s.cycle - start,
        data_ar,
        data_r,
        store_cycles,
        install.cycle,
        list(t.events),
    )
    return result


@cocotb.test()
async def amo_mp_dma_wd(dut: Any) -> None:
    """Check AMOSWAP release and AMOADD acquire against a coherent DMA peer."""
    from itertools import product

    from cocotb_tests.integration.memory_order import DELAYS

    widths = ((2, 0), (2, 4), (3, 0))
    for (size, lane), delay in product(widths, DELAYS):
        for ordered, resident, release in product((True, False), repeat=3):
            skews: list[int | str] = [-16, -4, -1, 0, 1, 4, 16]
            if not release:
                # Also start the hart after each DMA write response.
                skews.extend(("flag", "done"))
            observed = set()
            for skew in skews:
                pair = await _amo_mp_dma(
                    dut, size, lane, resident, delay, release, ordered, skew
                )
                observed.add(pair)
            assert any(flag == 1 for flag, _ in observed)
