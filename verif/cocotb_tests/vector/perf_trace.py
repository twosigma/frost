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

"""Capture vector service and memory handshakes in benchmark sscratch windows."""

import csv
import os
from pathlib import Path
from typing import Any

from cocotb.triggers import RisingEdge, ReadOnly


async def capture(dut: Any, clock: Any, path: str) -> None:
    """Write one bounded row per active cycle; bind only named signals."""
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    csr = cpu.csr_file_inst
    unit = cpu.gen_vector_unit.u_vec_unit
    engine = unit.u_engine
    hm = unit.u_head_mmu
    vmu = unit.u_vmu
    integer = engine.u_int_exec
    fp = engine.u_fp_exec
    crypto = engine.u_crypto_exec
    rob = cpu.u_tomasulo.u_rob
    lq = cpu.u_tomasulo.u_lq
    sq = cpu.u_tomasulo.u_sq
    signals = {
        "head_pc": rob.head_pc,
        "head_tag": rob.head_idx,
        "commit": rob.o_commit_valid_raw,
        "retire0": cpu.dbg_rob_commit_reg_valid,
        "retire0_pc": cpu.dbg_rob_commit_reg_pc,
        "retire1": cpu.dbg_rob_commit_2_reg_valid,
        "retire1_pc": cpu.dbg_rob_commit_2_reg_pc,
        "hm_state": hm.state_q,
        "hm_insn": hm.insn_q,
        "head_mem": hm.i_head_is_vmem,
        "head_safe": hm.i_head_safe,
        "backend_idle": hm.i_vec_idle,
        "sq_empty": hm.i_sq_committed_empty,
        "csr_pending": hm.i_csr_wb_pending,
        "walk_req": hm.o_walk_req_valid,
        "walk_ready": hm.i_walk_req_ready,
        "walk_resp": hm.i_walk_resp_valid,
        "eng_insn": engine.i_insn,
        "eng_issue": unit.pop,
        "eng_idle": engine.o_idle,
        "vl": engine.i_vl,
        "viq_count": unit.count_q,
        "vmu_hazard": unit.vmu_hazard,
        "int_state": integer.state,
        "int_insn": integer.insn_q,
        "fp_state": fp.state,
        "fp_insn": fp.insn_q,
        "crypto_state": crypto.state,
        "crypto_insn": crypto.insn_q,
        "crypto_sew": crypto.sew_q,
        "crypto_word": crypto.word_q,
        "vmu_state": vmu.issue_state_q,
        "vmu_cmd": vmu.i_cmd_valid,
        "vmu_done": vmu.o_done,
        "vmu_store": vmu.i_is_store,
        "vmu_idle": vmu.o_idle,
        "lc_req": vmu.o_lc_req_valid,
        "lc_ready": vmu.i_lc_req_ready,
        "lc_write": vmu.o_lc_req_write,
        "lc_id": vmu.o_lc_req_id,
        "lc_addr": vmu.o_lc_req_addr,
        "lc_resp": vmu.i_lc_resp_valid,
        "lc_resp_id": vmu.i_lc_resp_id,
        "lq_req": lq.o_mem_addr_valid,
        "lq_empty": lq.o_empty,
        "sq_req": sq.o_mem_write_en,
    }
    markers = {
        int(value, 0)
        for value in os.environ.get("FROST_VEC_PERF_TRACE_MARKERS", "").split(",")
        if value.strip()
    }
    with Path(path).open("w", buffering=65536) as output:
        writer = csv.writer(output)
        writer.writerow(["cycle", "marker", *signals])
        samples = 0
        while True:
            await RisingEdge(clock)
            await ReadOnly()
            marker = int(csr.sscratch.value)
            if not marker or (markers and marker not in markers):
                continue
            samples += 1
            assert samples < 2_000_000, (
                "vector trace exceeded its bounded sample budget"
            )
            writer.writerow(
                [
                    int(csr.cycle_counter.value),
                    marker,
                    *(int(signal.value) for signal in signals.values()),
                ]
            )
            if samples % 4096 == 0:
                output.flush()
