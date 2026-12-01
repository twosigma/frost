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
No hierarchy traversal, operand data, waveform dumping or test stimulus is added.
"""

import csv
from pathlib import Path
from typing import Any

from cocotb.triggers import ReadOnly, RisingEdge

# The frozen benchmark assigns consecutive IDs to its scalar/vector pairs.
PAIR_IDS = frozenset((11, 12, 13, 14, 32, 33, 34, 35, 36, 37, 41, 42, 43, 44, 45))
SIGNALS = (
    (
        "csr",
        "csr_file_inst",
        [
            "i_csr_read_enable",
            "i_csr_address",
            "o_csr_read_data_comb",
            "i_instruction_retired_count",
            "i_branch_retired_count",
            "i_branch_mispredict_count",
        ],
    ),
    ("cpu", "", ["csr_start", "csr_vec_wait_q", "vec_csr_quiet"]),
    (
        "rob",
        "u_tomasulo.u_rob",
        [
            "head_pc",
            "head_next_pc",
            "head_idx",
            "head_valid",
            "head_done_eff",
            "head_ready",
            "o_commit_valid_raw",
            "o_commit_2_valid_raw",
            "serial_state",
            "i_commit_hold",
        ],
    ),
    (
        "unit",
        "gen_vector_unit.u_vec_unit",
        [
            "count_q",
            "push",
            "pop",
            "e_insn",
            "e_vl",
            "e_vtype",
            "e_vstart",
            "e_is_fp",
            "e_rw_mask",
            "e_wr_mask",
            "issued_non_grp_q",
            "non_grp_busy_q",
            "non_grp_wr_mask_q",
            "vmu_busy_q",
            "vmu_is_store_q",
            "vmu_mask_q",
            "vmu_wr_mask_q",
            "vmu_hazard",
            "vmem_desc_valid_q",
            "pop_fp_exec",
            "eng_idle",
            "cpush_valid_q",
            "varith_commit_only",
            "o_commit_hold",
            "i_alloc",
            "i_alloc_tag",
            "i_alloc_insn",
            "i_alloc_is_varith",
            "i_commit_valid",
            "i_commit_tag",
            "i_head_tag",
        ],
    ),
    (
        "hm",
        "gen_vector_unit.u_vec_unit.u_head_mmu",
        [
            "state_q",
            "insn_q",
            "i_head_is_vmem",
            "i_head_safe",
            "i_vec_idle",
            "i_sq_committed_empty",
            "i_csr_wb_pending",
            "o_walk_req_valid",
            "i_walk_req_ready",
            "i_walk_resp_valid",
        ],
    ),
    (
        "vmu",
        "gen_vector_unit.u_vec_unit.u_vmu",
        [
            "issue_state_q",
            "wb_state_q",
            "i_cmd_valid",
            "o_done",
            "o_idle",
            "is_store_q",
            "i_is_store",
            "i_first_elem",
            "i_last_elem",
            "i_eew_log2",
            "o_lc_req_valid",
            "i_lc_req_ready",
            "o_lc_req_write",
            "o_lc_req_id",
            "o_lc_req_addr",
            "o_lc_req_mask",
            "i_lc_resp_valid",
            "i_lc_resp_id",
            "o_xw_en",
            "buf_valid_q",
            "buf_ready_q",
        ],
    ),
    (
        "fp",
        "gen_vector_unit.u_vec_unit.u_engine.u_fp_exec",
        [
            "state",
            "insn_q",
            "idx_q",
            "limit_q",
            "aw",
            "bw",
            "dw",
            "reduce_op",
            "stream_q",
            "broadcast_q",
            "scalar_form",
            "lane_launch",
            "lane_returns",
            "lane_readies",
            "stream_launch",
            "stream_step",
            "tag_count_q",
            "return_valid_q",
            "stream_we_q",
            "o_we",
            "o_idle",
            "o_flags_valid",
            "lane_kind_q",
            "lane_op_q",
        ],
    ),
    (
        "lane",
        "gen_vector_unit.u_vec_unit.u_engine.u_fp_exec.u_lane",
        [
            "fma_start",
            "fma_dw",
            "fma_v",
            "i_valid",
            "o_valid",
            "entry_valid_q",
            "wide_valid_q",
            "kind_q",
        ],
    ),
    ("int", "gen_vector_unit.u_vec_unit.u_engine.u_int_exec", ["state", "insn_q"]),
    ("shim", "u_tomasulo.u_fp_shim", ["start", "eng_idle", "eng_done", "tag_q"]),
    (
        "se",
        "u_tomasulo.u_fp_shim.u_engine",
        ["i_start", "i_op", "o_idle", "o_done", "state_q"],
    ),
    ("sp", "u_tomasulo.u_fp_shim.g_pipe.u_pipe", ["i_valid", "o_valid", "i_op"]),
    ("lq", "u_tomasulo.u_lq", ["o_mem_addr_valid", "o_empty"]),
    ("sq", "u_tomasulo.u_sq", ["o_mem_write_en", "o_committed_empty"]),
)


async def capture(dut: Any, clock: Any, path: str) -> None:
    """Record FP pairs and both memory references; fail on a missing signal."""
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    csr = cpu.csr_file_inst
    signals = {}
    for prefix, hierarchy, names in SIGNALS:
        scope = cpu
        for part in hierarchy.split(".") if hierarchy else ():
            scope = getattr(scope, part)
        for name in names:
            signals[f"{prefix}_{name}"] = getattr(scope, name)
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
