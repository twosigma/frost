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

"""Exercise CPU SC completion while the cache defers competing home work."""

from typing import Any

import cocotb

from cocotb_tests.cache.test_coherence_home import unpack
from cocotb_tests.integration.test_coherent_cpu_faults import System, literal
from cocotb_tests.integration.test_cpu_top import addi, csr, load, store, trap_program


def local_sc_sequence() -> list[int]:
    """Issue LR.D and SC.D at x4 with dependent divides in between."""
    lr_d = (2 << 27) | (4 << 15) | (3 << 12) | (6 << 7) | 0x2F
    divu = (1 << 25) | (10 << 20) | (9 << 15) | (5 << 12) | (9 << 7) | 0x33
    sc_d = (3 << 27) | (7 << 20) | (4 << 15) | (3 << 12) | (6 << 7) | 0x2F
    return (
        literal(9, 0x123456789ABCDEF)
        + [addi(10, 0, 3), lr_d]
        + [divu] * 3
        + [addi(7, 0, 99), sc_d]
    )


@cocotb.test()
async def sc_retires_with_held_probe_grant_and_control_entry(dut: Any) -> None:
    """Complete a protected SC beside a younger same-set fill and DMA probe."""
    for debug in (False, True):
        s = System(dut)
        address = 0x80000000
        other = address + 256
        cache = dut.hart.gen_coherent_tier.hart_cache.l1d
        cpu = dut.hart.cpu_inst
        body = literal(4, address) + literal(5, other)
        body += [addi(7, 0, 11), store(7, 4, 0, 3)]
        body += [addi(2, 0, 8), csr(0, 2, 0x304), csr(0, 2, 0x300)]
        body += local_sc_sequence()
        body += [load(8, 5, 0, 3), 0x0000006F]
        trap_program(s, body)
        await s.reset()
        other_ids: set[int] = set()
        held_reads: list[tuple[int, int, int, int]] = []
        arm_cycle: int | None = None
        dma_offered = False
        control_offered = False
        overlap = False
        local_seen = False
        writes = 0
        release_memory = False
        overlap_phases: set[int] = set()

        def observe() -> None:
            nonlocal overlap, local_seen, writes
            if int(dut.o_axi_arvalid.value) and int(dut.i_axi_arready.value):
                if int(dut.o_axi_araddr.value) == other:
                    other_ids.add(int(dut.o_axi_arid.value))
            local = bool(int(cache.atomic_local_q.value))
            local_seen |= local
            if local and int(cache.i_p_valid.value) and int(cache.grant_valid.value):
                assert not int(cache.o_p_ready.value)
                assert not int(cache.o_cut_hold.value)
                assert not int(cache.grant_ready.value)
                overlap = True
                overlap_phases.add(int(cache.phase_q.value))
            writes += int(cache.atomic_done_q.value)
            if int(cpu.coherent_atomic_active.value):
                assert not int(cpu.trap_taken.value) and not int(dut.o_dbg_parked.value)

        s.before_edge = observe
        for _ in range(20000):
            if arm_cycle is None and int(cpu.coherent_arm_valid.value):
                arm_cycle = s.cycle
            # Complete the younger fill just after the SC arms. Its forwarded
            # grant then reaches the cache beside the SC's local ownership.
            if arm_cycle is not None and s.cycle >= arm_cycle + 8:
                release_memory = True
            if not release_memory:
                held_reads.extend(r for r in s.reads if r[1] in other_ids)
                s.reads = [r for r in s.reads if r[1] not in other_ids]
            elif held_reads:
                s.reads.extend(
                    (s.cycle, ident, value, status)
                    for _, ident, value, status in held_reads
                )
                held_reads.clear()
            if arm_cycle is not None and s.cycle >= arm_cycle and not dma_offered:
                dut.i_coherent_req_addr.value = address
                dut.i_coherent_req_id.value = 3
                dut.i_coherent_req_write.value = 0
                dut.i_coherent_req_valid.value = 1
                dma_offered = True
            if s.coherent_requests:
                dut.i_coherent_req_valid.value = 0
            if int(cache.atomic_local_q.value) and not control_offered:
                if debug:
                    dut.i_dbg_haltreq.value = 1
                else:
                    dut.i_interrupts.value = 1
                control_offered = True
            entered = (
                int(dut.o_dbg_parked.value)
                if debug
                else any(addr == 0x40000020 for _, addr, _ in s.effects)
            )
            if entered and s.coherent_responses:
                break
            await s.step()
        else:
            raise AssertionError(
                f"SC contention did not finish: {arm_cycle=} {other_ids=} {local_seen=} "
                f"{overlap=} {writes=} requests={s.coherent_requests} responses={s.coherent_responses}"
            )
        dut._log.info(
            "SC contention debug=%s overlap_phases=%s", debug, sorted(overlap_phases)
        )
        assert (
            other_ids and local_seen and overlap and control_offered and writes == 1
        ), overlap_phases
        assert {5, 6, 13} <= overlap_phases, overlap_phases
        assert s.coherent_responses == [(3, 99, 0)]
        assert not int(cache.o_atomic_live.value)


@cocotb.test()
async def local_sc_slot_contention_completes_invalidating_probe(dut: Any) -> None:
    """Complete an invalidating probe held behind a local SC losing MEM slots."""
    max_probe_to_capture_cycles = 64
    max_capture_to_reply_cycles = 32
    max_probe_to_reply_cycles = 96
    max_probe_to_dma_cycles = 128
    msip_cause = (1 << 63) | 3

    for mode in ("load_completion", "store_fault"):
        for drain in (False, True):
            s = System(dut)
            address = 0x80000000
            gate_addr = 0x5000
            l1d = dut.hart.gen_coherent_tier.hart_cache.l1d
            cpu = dut.hart.cpu_inst
            wrapper = dut.hart.cpu_inst.u_tomasulo
            addr_bits = len(l1d.i_address)
            expected_cause = (
                msip_cause if drain else (4 if mode == "load_completion" else 6)
            )

            lr_d = (2 << 27) | (4 << 15) | (3 << 12) | (6 << 7) | 0x2F
            divu = (1 << 25) | (10 << 20) | (9 << 15) | (5 << 12) | (9 << 7) | 0x33
            sc_d = (3 << 27) | (7 << 20) | (4 << 15) | (3 << 12) | (6 << 7) | 0x2F
            add_x12 = (0 << 25) | (11 << 20) | (5 << 15) | (0 << 12) | (12 << 7) | 0x33

            body = literal(4, address) + literal(5, gate_addr)
            body += [addi(7, 0, 11), store(7, 4, 0, 3)]
            if drain:
                body += [addi(2, 0, 8), csr(0, 2, 0x304), csr(0, 2, 0x300)]
            body += [addi(9, 0, -1), addi(10, 0, 3), lr_d] + [divu] * 16
            marker_offset = len(body)
            body += [addi(19, 0, 1)] * 2
            body += [addi(7, 0, 99), sc_d]
            body += [load(11, 5, 0, 3), add_x12]
            if mode == "load_completion":
                body += [load(13 + idx, 12, 1, 3) for idx in range(6)]
            else:
                body += [store(7, 12, 1, 3) for _ in range(7)]

            entry_pc = trap_program(s, body)
            marker_pc = entry_pc + 4 * marker_offset
            await s.reset()

            gate_ids: set[int] = set()
            held_reads: list[tuple[int, int, int, int]] = []
            release_gate = False
            gate_held_at_release: bool | None = None
            arm_cycle: int | None = None
            dma_offered = False
            control_offered = False
            local_seen = False
            writes = 0
            result_offered_cycle: int | None = None
            slot_denied_cycles: list[tuple[int, str]] = []
            slot_accepted_cycle: int | None = None
            sc_committed_cycle: int | None = None
            sc_write_done_cycle: int | None = None
            probe_offered_cycle: int | None = None
            probe_held_behind_local = False
            probe_overlap_denial_cycles: list[int] = []
            probe_denial_drain_overlap_cycles: list[int] = []
            sc_commit_drain_overlap = False
            probe_captured_cycle: int | None = None
            reply_cycle: int | None = None
            reply_opcode: int | None = None
            dma_response_cycle: int | None = None
            trace: list[str] = []

            def observe() -> None:
                nonlocal release_gate, gate_held_at_release, arm_cycle, local_seen
                nonlocal writes, result_offered_cycle, slot_accepted_cycle
                nonlocal sc_committed_cycle, sc_write_done_cycle
                nonlocal probe_offered_cycle, probe_held_behind_local
                nonlocal sc_commit_drain_overlap
                nonlocal probe_captured_cycle, reply_cycle, reply_opcode
                nonlocal dma_response_cycle

                if int(dut.o_axi_arvalid.value) and int(dut.i_axi_arready.value):
                    if int(dut.o_axi_araddr.value) == gate_addr:
                        gate_ids.add(int(dut.o_axi_arid.value))

                commit_v = int(dut.o_debug_commit_valid.value)
                if (
                    (commit_v & 1) and int(dut.o_debug_commit_pc.value) == marker_pc
                ) or (
                    (commit_v & 2) and int(dut.o_debug_commit_2_pc.value) == marker_pc
                ):
                    release_gate = True
                    if gate_held_at_release is None:
                        gate_held_at_release = bool(held_reads)

                if arm_cycle is None and int(cpu.coherent_arm_valid.value):
                    arm_cycle = s.cycle

                local = bool(int(l1d.atomic_local_q.value))
                local_seen |= local
                phase = int(l1d.phase_q.value)
                sc_res_valid = bool(int(l1d.o_sc_result_valid.value))
                sc_res_ready = bool(int(l1d.i_sc_result_ready.value))
                lq_valid = bool(int(wrapper.u_lq.cdb_stage_valid.value))
                st_fault_valid = bool(int(wrapper.mem_source_valid.value) & 1)
                slot_ready = bool(int(wrapper.sc_pending_unit_inst.sc_slot_ready.value))

                expected_denial = False
                if sc_res_valid:
                    if result_offered_cycle is None:
                        result_offered_cycle = s.cycle
                        assert phase == 11, (mode, drain, phase)
                        assert bool(int(l1d.o_sc_success.value)), (mode, drain)
                    if not sc_res_ready:
                        assert not slot_ready
                        if mode == "load_completion" and lq_valid:
                            assert bool(int(wrapper.lq_result_accepted.value))
                            slot_denied_cycles.append((s.cycle, "load_completion"))
                            expected_denial = True
                        elif mode == "store_fault" and st_fault_valid:
                            slot_denied_cycles.append((s.cycle, "store_fault"))
                            expected_denial = True
                        else:
                            slot_denied_cycles.append(
                                (
                                    s.cycle,
                                    f"other:lq={int(lq_valid)}:sf={int(st_fault_valid)}",
                                )
                            )
                    elif slot_accepted_cycle is None:
                        slot_accepted_cycle = s.cycle

                drain_wait = bool(int(cpu.trap_drain_wait.value))
                head_protected = bool(int(cpu.coherent_head_protected.value))
                if int(cpu.o_coherent_sc_commit.value) and sc_committed_cycle is None:
                    sc_committed_cycle = s.cycle
                    sc_commit_drain_overlap = drain_wait and head_protected
                if int(l1d.o_sc_write_done.value) and sc_write_done_cycle is None:
                    sc_write_done_cycle = s.cycle
                writes += int(l1d.atomic_done_q.value)

                probe = unpack(int(l1d.i_p.value), (2, 6, 1, addr_bits, 2, 2, 9, 5, 3))
                is_inval_probe = (
                    bool(int(l1d.i_p_valid.value))
                    and probe[0] == 1
                    and probe[3] == address
                )
                if is_inval_probe:
                    if probe_offered_cycle is None:
                        probe_offered_cycle = s.cycle
                    if (
                        local
                        and not int(l1d.o_p_ready.value)
                        and not int(l1d.probe_valid_q.value)
                    ):
                        probe_held_behind_local = True
                        if phase == 11 and expected_denial:
                            probe_overlap_denial_cycles.append(s.cycle)
                            if drain_wait and head_protected:
                                probe_denial_drain_overlap_cycles.append(s.cycle)
                    if int(l1d.o_p_ready.value) and probe_captured_cycle is None:
                        assert not local
                        assert sc_write_done_cycle is not None
                        probe_captured_cycle = s.cycle

                if int(l1d.o_r_valid.value) and int(l1d.i_r_ready.value):
                    reply = unpack(
                        int(l1d.o_r.value),
                        (2, 6, 1, 1, addr_bits, 2, 1, 1, 256, 1, 1, 1, 1, 1),
                    )
                    if (
                        reply[4] == address
                        and probe_captured_cycle is not None
                        and reply_cycle is None
                    ):
                        reply_cycle = s.cycle
                        reply_opcode = reply[0]

                if int(dut.o_coherent_resp_valid.value) and dma_response_cycle is None:
                    dma_response_cycle = s.cycle

                if release_gate and len(trace) < 60:
                    trace.append(
                        f"c={s.cycle} ph={phase} loc={int(local)} "
                        f"sc_v={int(sc_res_valid)} sc_r={int(sc_res_ready)} "
                        f"lq_v={int(lq_valid)} sf_v={int(st_fault_valid)} "
                        f"dw={int(drain_wait)} hp={int(head_protected)} "
                        f"sc_cmt={int(cpu.o_coherent_sc_commit.value)} "
                        f"sc_wd={int(l1d.o_sc_write_done.value)} "
                        f"p_v={int(is_inval_probe)} p_r={int(l1d.o_p_ready.value)} "
                        f"pv_q={int(l1d.probe_valid_q.value)} "
                        f"r_v={int(l1d.o_r_valid.value)} r_r={int(l1d.i_r_ready.value)}"
                    )

                if int(cpu.coherent_atomic_active.value):
                    assert not int(cpu.trap_taken.value) and not int(
                        dut.o_dbg_parked.value
                    )

            s.before_edge = observe
            for _ in range(20000):
                if not release_gate:
                    held_reads.extend(r for r in s.reads if r[1] in gate_ids)
                    s.reads = [r for r in s.reads if r[1] not in gate_ids]
                elif held_reads:
                    s.reads.extend(
                        (s.cycle, ident, value, status)
                        for _, ident, value, status in held_reads
                    )
                    held_reads.clear()

                if arm_cycle is not None and not dma_offered:
                    dut.i_coherent_req_addr.value = address
                    dut.i_coherent_req_id.value = 3
                    dut.i_coherent_req_write.value = 1
                    dut.i_coherent_req_wdata.value = 0xA500
                    dut.i_coherent_req_wstrb.value = 0x2
                    dut.i_coherent_req_valid.value = 1
                    dma_offered = True
                if s.coherent_requests:
                    dut.i_coherent_req_valid.value = 0

                if drain and slot_denied_cycles and not control_offered:
                    # Assert the low MSIP bit of interrupt_t (machine software interrupt).
                    dut.i_interrupts.value = 1
                    control_offered = True

                if (
                    probe_offered_cycle is not None
                    and dma_response_cycle is None
                    and s.cycle - probe_offered_cycle > max_probe_to_dma_cycles
                ):
                    dut._log.error(
                        "Invalidating probe bound exceeded %s drain=%s:\n%s",
                        mode,
                        drain,
                        "\n".join(trace),
                    )
                    raise AssertionError(
                        f"Invalidating probe bound exceeded for {mode=} {drain=}: "
                        f"{probe_offered_cycle=} {probe_captured_cycle=} "
                        f"{reply_cycle=} {result_offered_cycle=} {slot_denied_cycles=} "
                        f"{slot_accepted_cycle=} {sc_committed_cycle=} {sc_write_done_cycle=}"
                    )

                mcauses = [value for _, addr, value in s.effects if addr == 0x40000010]
                handler_done = any(addr == 0x40000020 for _, addr, _ in s.effects)
                if handler_done and mcauses and mcauses != [expected_cause]:
                    dut._log.error(
                        "SC slot contention unexpected trap cause %s drain=%s "
                        "expected=0x%x got=%s:\n%s",
                        mode,
                        drain,
                        expected_cause,
                        [hex(c) for c in mcauses],
                        "\n".join(trace),
                    )
                    raise AssertionError(
                        f"Unexpected trap cause for {mode=} {drain=}: "
                        f"expected {hex(expected_cause)}, got {[hex(c) for c in mcauses]}"
                    )
                entered = handler_done and mcauses == [expected_cause]
                if (
                    entered
                    and s.coherent_responses
                    and reply_cycle is not None
                    and not int(l1d.o_atomic_live.value)
                ):
                    break
                await s.step()
            else:
                dut._log.error(
                    "SC slot contention did not finish %s drain=%s:\n%s",
                    mode,
                    drain,
                    "\n".join(trace),
                )
                raise AssertionError(
                    f"SC slot contention did not finish for {mode=} {drain=}: "
                    f"{arm_cycle=} {gate_ids=} {release_gate=} "
                    f"{gate_held_at_release=} {local_seen=} {writes=} "
                    f"{result_offered_cycle=} {slot_denied_cycles=} "
                    f"{probe_offered_cycle=} {probe_captured_cycle=} {reply_cycle=} "
                    f"requests={s.coherent_requests} responses={s.coherent_responses}"
                )

            dut.i_interrupts.value = 0
            s.before_edge = None

            if not (
                slot_denied_cycles
                and result_offered_cycle is not None
                and slot_denied_cycles[0] == (result_offered_cycle, mode)
            ):
                dut._log.error(
                    "SC slot contention alignment miss %s drain=%s gate_held=%s:\n%s",
                    mode,
                    drain,
                    gate_held_at_release,
                    "\n".join(trace),
                )
            assert gate_ids, (mode, drain)
            assert gate_held_at_release, (mode, drain, gate_ids)
            assert local_seen and writes == 1, (mode, drain, writes)
            assert result_offered_cycle is not None, (mode, drain)
            assert slot_denied_cycles and slot_denied_cycles[0] == (
                result_offered_cycle,
                mode,
            ), (mode, drain, result_offered_cycle, slot_denied_cycles)
            assert (
                slot_accepted_cycle is not None
                and slot_accepted_cycle > result_offered_cycle
            )
            assert (
                sc_committed_cycle is not None
                and sc_committed_cycle > slot_accepted_cycle
            )
            assert (
                sc_write_done_cycle is not None
                and sc_write_done_cycle > sc_committed_cycle
            )
            assert (
                probe_offered_cycle is not None
                and probe_offered_cycle < sc_write_done_cycle
            )
            assert probe_held_behind_local, (
                mode,
                drain,
                probe_offered_cycle,
                sc_write_done_cycle,
            )
            assert probe_overlap_denial_cycles, (
                mode,
                drain,
                probe_offered_cycle,
                slot_denied_cycles,
                slot_accepted_cycle,
            )
            assert (
                probe_offered_cycle
                <= probe_overlap_denial_cycles[0]
                < slot_accepted_cycle
            ), (
                mode,
                drain,
                probe_offered_cycle,
                probe_overlap_denial_cycles,
                slot_accepted_cycle,
            )
            mcauses = [value for _, addr, value in s.effects if addr == 0x40000010]
            assert mcauses == [expected_cause], (
                mode,
                drain,
                [hex(c) for c in mcauses],
            )
            if drain:
                assert probe_denial_drain_overlap_cycles, (
                    mode,
                    drain,
                    probe_overlap_denial_cycles,
                    slot_denied_cycles,
                )
                assert sc_commit_drain_overlap, (
                    mode,
                    drain,
                    sc_committed_cycle,
                )
            assert (
                probe_captured_cycle is not None
                and probe_captured_cycle > sc_write_done_cycle
            )
            assert reply_cycle is not None and reply_opcode == 1
            assert dma_response_cycle is not None
            assert (
                probe_captured_cycle - probe_offered_cycle
            ) <= max_probe_to_capture_cycles
            assert (reply_cycle - probe_captured_cycle) <= max_capture_to_reply_cycles
            assert (reply_cycle - probe_offered_cycle) <= max_probe_to_reply_cycles
            assert (dma_response_cycle - probe_offered_cycle) <= max_probe_to_dma_cycles
            assert s.coherent_responses == [(3, 0, 0)]
            assert not int(l1d.o_atomic_live.value)
            dut._log.info(
                "SC slot contention invalidating probe %s drain=%s denied=%d "
                "ovl=%s drain_ovl=%s arm=%d res=%d acc=%d cmt=%d wd=%d "
                "p_off=%d p_cap=%d r=%d dma=%d",
                mode,
                drain,
                len(slot_denied_cycles),
                probe_overlap_denial_cycles,
                probe_denial_drain_overlap_cycles,
                arm_cycle,
                result_offered_cycle,
                slot_accepted_cycle,
                sc_committed_cycle,
                sc_write_done_cycle,
                probe_offered_cycle,
                probe_captured_cycle,
                reply_cycle,
                dma_response_cycle,
            )
            assert (await s.dma(address) & ((1 << 64) - 1)) == 0xA563
