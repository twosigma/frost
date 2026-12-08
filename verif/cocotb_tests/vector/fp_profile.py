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

"""Capture bounded FP benchmark windows, including the actual cycle reads.

Only scalar counters, tags, instruction words and handshake signals are read.
No automatic hierarchy discovery, operand data, waveform dumping or test stimulus
is added.
"""

import csv
from pathlib import Path
from typing import Any

from cocotb.triggers import ReadOnly, RisingEdge

# The frozen benchmark assigns consecutive IDs to its scalar/vector pairs.
PAIR_IDS = frozenset((11, 12, 13, 14, 32, 33, 34, 35, 36, 37, 41, 42, 43, 44, 45))


async def capture(dut: Any, clock: Any, path: str) -> None:
    """Record FP pairs and both memory references; fail on a missing signal."""
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    csr = cpu.csr_file_inst
    rob = cpu.u_tomasulo.u_rob
    unit = cpu.gen_vector_unit.u_vec_unit
    hm = cpu.gen_vector_unit.u_vec_unit.u_head_mmu
    vmu = cpu.gen_vector_unit.u_vec_unit.u_vmu
    fp = cpu.gen_vector_unit.u_vec_unit.u_engine.u_fp_exec
    contexts = cpu.gen_vector_unit.u_vec_unit.u_engine.u_fp_exec.u_contexts
    lane = cpu.gen_vector_unit.u_vec_unit.u_engine.u_fp_exec.u_lane
    integer = cpu.gen_vector_unit.u_vec_unit.u_engine.u_int_exec
    shim = cpu.u_tomasulo.u_fp_shim
    se = cpu.u_tomasulo.u_fp_shim.u_engine
    sp = cpu.u_tomasulo.u_fp_shim.g_pipe.u_pipe
    lq = cpu.u_tomasulo.u_lq
    sq = cpu.u_tomasulo.u_sq
    signals = {
        "csr_i_csr_read_enable": csr.i_csr_read_enable,
        "csr_i_csr_address": csr.i_csr_address,
        "csr_o_csr_read_data_comb": csr.o_csr_read_data_comb,
        "csr_i_instruction_retired_count": csr.i_instruction_retired_count,
        "csr_i_branch_retired_count": csr.i_branch_retired_count,
        "csr_i_branch_mispredict_count": csr.i_branch_mispredict_count,
        "cpu_csr_start": cpu.csr_start,
        "cpu_csr_vec_wait_q": cpu.csr_vec_wait_q,
        "cpu_vec_csr_quiet": cpu.vec_csr_quiet,
        "rob_head_pc": rob.head_pc,
        "rob_head_next_pc": rob.head_next_pc,
        "rob_head_idx": rob.head_idx,
        "rob_head_valid": rob.head_valid,
        "rob_head_done_eff": rob.head_done_eff,
        "rob_head_ready": rob.head_ready,
        "rob_o_commit_valid_raw": rob.o_commit_valid_raw,
        "rob_o_commit_2_valid_raw": rob.o_commit_2_valid_raw,
        "rob_serial_state": rob.serial_state,
        "rob_i_commit_hold": rob.i_commit_hold,
        "unit_count_q": unit.count_q,
        "unit_push": unit.push,
        "unit_pop": unit.pop,
        "unit_e_insn": unit.e_insn,
        "unit_e_vl": unit.e_vl,
        "unit_e_vtype": unit.e_vtype,
        "unit_e_vstart": unit.e_vstart,
        "unit_e_is_fp": unit.e_is_fp,
        "unit_e_rw_mask": unit.e_rw_mask,
        "unit_e_wr_mask": unit.e_wr_mask,
        "unit_issued_non_grp_q": unit.issued_non_grp_q,
        "unit_non_grp_busy_q": unit.non_grp_busy_q,
        "unit_non_grp_wr_mask_q": unit.non_grp_wr_mask_q,
        "unit_vmu_busy_q": unit.vmu_busy_q,
        "unit_vmu_load_mask": unit.vmu_load_mask,
        "unit_vmu_store_mask": unit.vmu_store_mask,
        "unit_vmu_hazard": unit.vmu_hazard,
        "unit_vmu_hazard_q": unit.vmu_hazard_q,
        "unit_vmem_desc_valid_q": unit.vmem_desc_valid_q,
        "unit_pop_fp_exec": unit.pop_fp_exec,
        "unit_eng_idle": unit.eng_idle,
        "unit_cpush_valid_q": unit.cpush_valid_q,
        "unit_varith_commit_only": unit.varith_commit_only,
        "unit_o_commit_hold": unit.o_commit_hold,
        "unit_i_alloc": unit.i_alloc,
        "unit_i_alloc_tag": unit.i_alloc_tag,
        "unit_i_alloc_insn": unit.i_alloc_insn,
        "unit_i_alloc_is_varith": unit.i_alloc_is_varith,
        "unit_i_commit_valid": unit.i_commit_valid,
        "unit_i_commit_tag": unit.i_commit_tag,
        "unit_i_head_tag": unit.i_head_tag,
        "hm_state_q": hm.state_q,
        "hm_insn_q": hm.insn_q,
        "hm_i_head_is_vmem": hm.i_head_is_vmem,
        "hm_i_head_safe": hm.i_head_safe,
        "hm_i_vec_idle": hm.i_vec_idle,
        "hm_i_sq_committed_empty": hm.i_sq_committed_empty,
        "hm_i_csr_wb_pending": hm.i_csr_wb_pending,
        "hm_o_walk_req_valid": hm.o_walk_req_valid,
        "hm_i_walk_req_ready": hm.i_walk_req_ready,
        "hm_i_walk_resp_valid": hm.i_walk_resp_valid,
        "vmu_issue_state_q": vmu.issue_state_q,
        "vmu_wb_state_q": vmu.wb_state_q,
        "vmu_i_cmd_valid": vmu.i_cmd_valid,
        "vmu_o_done": vmu.o_done,
        "vmu_o_idle": vmu.o_idle,
        "vmu_is_store_q": vmu.is_store_q,
        "vmu_i_is_store": vmu.i_is_store,
        "vmu_i_first_elem": vmu.i_first_elem,
        "vmu_i_last_elem": vmu.i_last_elem,
        "vmu_i_eew_log2": vmu.i_eew_log2,
        "vmu_o_lc_req_valid": vmu.o_lc_req_valid,
        "vmu_i_lc_req_ready": vmu.i_lc_req_ready,
        "vmu_o_lc_req_write": vmu.o_lc_req_write,
        "vmu_o_lc_req_id": vmu.o_lc_req_id,
        "vmu_o_lc_req_addr": vmu.o_lc_req_addr,
        "vmu_o_lc_req_mask": vmu.o_lc_req_mask,
        "vmu_i_lc_resp_valid": vmu.i_lc_resp_valid,
        "vmu_i_lc_resp_id": vmu.i_lc_resp_id,
        "vmu_o_xw_en": vmu.o_xw_en,
        "vmu_buf_valid_q": vmu.buf_valid_q,
        "vmu_buf_ready_q": vmu.buf_ready_q,
        "fp_context_valid_q": contexts.valid_q,
        "fp_context_finished_q": contexts.finished_q,
        "fp_context_retiring": contexts.retiring,
        "fp_context_head": contexts.head_q,
        "fp_forward_mask": fp.forward_mask,
        "fp_forward_sources_q": fp.forward_sources_q,
        "fp_allocate_id": contexts.o_allocate_id,
        "fp_context_done": fp.context_done,
        "fp_context_done_id": fp.context_done_id,
        "fp_context_q": fp.context_q,
        "fp_o_ready": fp.o_ready,
        "fp_broadcast_pending_q": fp.broadcast_pending_q,
        "fp_o_flags": fp.o_flags,
        "fp_state": fp.state,
        "fp_insn_q": fp.insn_q,
        "fp_idx_q": fp.idx_q,
        "fp_limit_q": fp.limit_q,
        "fp_aw": fp.aw,
        "fp_bw": fp.bw,
        "fp_dw": fp.dw,
        "fp_reduce_op": fp.reduce_op,
        "fp_stream_q": fp.stream_q,
        "fp_broadcast_q": fp.broadcast_q,
        "fp_scalar_form": fp.scalar_form,
        "fp_lane_launch": fp.lane_launch,
        "fp_lane_returns": fp.lane_returns,
        "fp_lane_readies": fp.lane_readies,
        "fp_stream_launch": fp.stream_launch,
        "fp_stream_step": fp.stream_step,
        "fp_operands_ready": fp.operands_ready,
        "fp_tag_count_q": fp.tag_count_q,
        "fp_return_valid_q": fp.return_valid_q,
        "fp_stream_we_q": fp.stream_we_q,
        "fp_o_we": fp.o_we,
        "fp_o_idle": fp.o_idle,
        "fp_o_flags_valid": fp.o_flags_valid,
        "fp_lane_kind_q": fp.lane_kind_q,
        "fp_lane_op_q": fp.lane_op_q,
        "lane_fma_start": lane.fma_start,
        "lane_fma_dw": lane.fma_dw,
        "lane_fma_v": lane.fma_v,
        "lane_i_valid": lane.i_valid,
        "lane_o_valid": lane.o_valid,
        "lane_entry_valid_q": lane.entry_valid_q,
        "lane_wide_valid_q": lane.wide_valid_q,
        "lane_kind_q": lane.kind_q,
        "int_state": integer.state,
        "int_insn_q": integer.insn_q,
        "shim_start": shim.start,
        "shim_eng_idle": shim.eng_idle,
        "shim_eng_done": shim.eng_done,
        "shim_tag_q": shim.tag_q,
        "se_i_start": se.i_start,
        "se_i_op": se.i_op,
        "se_o_idle": se.o_idle,
        "se_o_done": se.o_done,
        "se_state_q": se.state_q,
        "sp_i_valid": sp.i_valid,
        "sp_o_valid": sp.o_valid,
        "sp_i_op": sp.i_op,
        "lq_o_mem_addr_valid": lq.o_mem_addr_valid,
        "lq_o_empty": lq.o_empty,
        "sq_o_mem_write_en": sq.o_mem_write_en,
        "sq_o_committed_empty": sq.o_committed_empty,
    }
    with Path(path).open("w", buffering=65536) as output:
        writer = csv.writer(output)
        writer.writerow(["cycle", "marker", *signals])
        samples = 0
        previous_marker = 0
        while True:
            await RisingEdge(clock)
            await ReadOnly()
            marker = int(csr.sscratch.value)
            if marker != previous_marker:
                output.flush()
                previous_marker = marker
            if marker // 2 not in PAIR_IDS:
                continue
            samples += 1
            assert samples < 500_000, "FP trace exceeded its sample budget"
            writer.writerow(
                [
                    int(csr.cycle_counter.value),
                    marker,
                    *(int(signal.value) for signal in signals.values()),
                ]
            )
            if samples % 4096 == 0:
                output.flush()
