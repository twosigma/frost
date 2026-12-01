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

"""Analyze one-context FP traces against the frozen image disassembly.

Use analyze_vector_fp_overlap.py for the two-context executor. This historical
partition treats one instruction as the sole FP owner until global idle.
"""

import argparse
from collections import Counter, defaultdict, deque
import csv
import json
import re
from itertools import groupby
from pathlib import Path
from typing import Any

from vector_perf import BASELINE, ROOT, parse_output, read_baseline

# Internal operation value in the recorded revision of riscv_pkg::instr_op_e.
VARITH_F = 221
# Follow vec_fp_exec state_e when changing the executor state sequence.
FP_WAIT_RESULT = 11
FP_DRAIN = 16


def disassembly(path: Path) -> dict[int, dict[str, Any]]:
    """Map executable addresses to instruction words, mnemonics and functions."""
    instructions: dict[int, dict[str, Any]] = {}
    function = ""
    for line in path.read_text().splitlines():
        if m := re.match(r"^([0-9a-f]+) <([^>]+)>:", line):
            function = m[2]
        if m := re.match(
            r"^\s*([0-9a-f]+):\s+([0-9a-f]{4,8})\s+(\S+)(?:\s+(.*))?$", line
        ):
            instructions[int(m[1], 16)] = {
                "word": int(m[2], 16),
                "mnemonic": m[3],
                "operands": m[4] or "",
                "function": function,
            }
    assert instructions
    return instructions


def fpname(word: int, instructions: dict[int, dict[str, Any]]) -> str:
    """Resolve a recorded vector instruction word using the matching image."""
    byword = {i["word"]: i["mnemonic"] for i in instructions.values()}
    return byword.get(word, f"0x{word:08x}")


def summarize(
    rows: list[dict[str, int]], instructions: dict[int, dict[str, Any]], expected: int
) -> dict[str, Any]:
    """Partition one exact counter interval and correlate hardware handshakes."""
    assert not any(r.get("fp_context_valid_q", 0) == 3 for r in rows), (
        "overlapping instruction trace: use analyze_vector_fp_overlap.py"
    )
    reads = [
        r
        for r in rows
        if r["csr_i_csr_read_enable"] and r["csr_i_csr_address"] == 0xC00
    ]
    assert len(reads) == 2, ("cycle reads", len(reads))
    begin, end = [r["csr_o_csr_read_data_comb"] for r in reads]
    assert end - begin == expected, ("window mismatch", begin, end, expected)
    assert all(r["cycle"] == r["csr_o_csr_read_data_comb"] for r in reads)
    rows = [r for r in rows if begin <= r["cycle"] < end]
    assert len(rows) == expected and [r["cycle"] for r in rows] == list(
        range(begin, end)
    )
    buckets: Counter[str] = Counter()
    activity: Counter[str] = Counter()
    fpstates: Counter[str] = Counter()
    hmstates: Counter[str] = Counter()
    control: Counter[str] = Counter()
    control_functions: Counter[str] = Counter()
    retired: Counter[str] = Counter()
    head: Counter[str] = Counter()
    latencies: defaultdict[str, Counter[int]] = defaultdict(Counter)
    issue_blocks: Counter[str] = Counter()
    fp_events = []
    memory_events = []
    scalar_events = []
    scalar_active = None
    active: dict[str, Any] | None = None
    mem: dict[str, Any] | None = None
    outstanding = {}
    fmaq: deque[int] = deque()
    laneq: deque[tuple[int, int, int, int]] = deque()
    scalarq: deque[int] = deque()
    active_rw = active_wr = 0
    start_gaps: Counter[int] = Counter()
    prev_fp_start = None
    pending_wait: Counter[str] = Counter()
    vf_head_cycles: Counter[str] = Counter()
    for r in rows:
        t = r["cycle"]
        busy = not r["fp_o_idle"]
        memory = not r["vmu_o_idle"]
        f6 = r["fp_insn_q"] >> 26
        ordered = r["fp_reduce_op"] and f6 in (3, 0x33)
        fpstates[str(r["fp_state"])] += busy
        hmstates[str(r["hm_state_q"])] += 1
        item = instructions.get(r["rob_head_pc"], {})
        mnemonic = item.get("mnemonic", "unknown")
        word = item.get("word", 0)
        vf_head = (
            (word & 0x707F) == 0x5057
            and r["rob_head_valid"]
            and not r["rob_head_done_eff"]
        )
        if r["rob_head_valid"]:
            head[mnemonic] += 1
        if r["rob_o_commit_valid_raw"]:
            retired[mnemonic] += 1
        if r["rob_o_commit_2_valid_raw"]:
            retired[
                instructions.get(r["rob_head_next_pc"], {}).get("mnemonic", "unknown")
            ] += 1
        if scalar_active and scalar_active["op"] == VARITH_F:
            activity["scalar_operand_engine_busy"] += 1
        if r["se_i_start"]:
            assert scalar_active is None, ("overlapping scalar engine", t)
            scalar_active = {"start": t, "op": r["se_i_op"]}
        if r["se_o_done"] and scalar_active:
            scalar_active["end"] = t
            scalar_events.append(scalar_active)
            latencies["scalar_engine_" + str(scalar_active["op"])][
                t - scalar_active["start"]
            ] += 1
            scalar_active = None
        if r["sp_i_valid"]:
            scalarq.append(t)
        if r["sp_o_valid"]:
            assert scalarq
            latencies["scalar_fma_core"][t - scalarq.popleft()] += 1
        # o_idle rises after the preceding instruction's last state. A new pop
        # cannot happen until the auxiliary completion bookkeeping has cleared.
        if active and t > active["start"] and r["fp_o_idle"]:
            active["end"] = t
            active["duration"] = t - active["start"]
            fp_events.append(active)
            active = None
        if r["unit_pop_fp_exec"]:
            assert active is None, ("overlapping FP instructions", t)
            active = {
                "start": t,
                "insn": r["unit_e_insn"],
                "name": fpname(r["unit_e_insn"], instructions),
                "vl": r["unit_e_vl"],
                "vtype": r["unit_e_vtype"],
                "rw_mask": r["unit_e_rw_mask"],
                "wr_mask": r["unit_e_wr_mask"],
                "admission_wait": dict(pending_wait),
                "states": Counter(),
                "launches": [],
                "returns": [],
                "core_launches": [],
                "core_returns": [],
            }
            pending_wait.clear()
            active_rw = r["unit_e_rw_mask"]
            active_wr = r["unit_e_wr_mask"]
            if prev_fp_start is not None:
                start_gaps[t - prev_fp_start] += 1
            prev_fp_start = t
        if active:
            active["states"][str(r["fp_state"])] += 1
        if r["lane_fma_start"]:
            fmaq.append(t)
            if active:
                active["core_launches"].append(t)
        if r["lane_fma_v"]:
            assert r["lane_fma_v"].bit_count() == 1
            assert fmaq, ("unexpected fma return", t)
            latencies["vector_fma_core"][t - fmaq.popleft()] += 1
            if active:
                active["core_returns"].append(t)
        if r["lane_i_valid"]:
            laneq.append((t, r["fp_lane_kind_q"], r["fp_aw"], r["fp_dw"]))
        if r["lane_o_valid"]:
            assert laneq, ("unexpected lane return", t)
            launch, kind, aw, dw = laneq.popleft()
            latencies[f"vector_lane_{kind}_{aw}_{dw}"][t - launch] += 1
        if r["fp_lane_launch"] and active:
            active["launches"].append([t, r["fp_lane_launch"]])
        if r["fp_lane_returns"] and active:
            active["returns"].append([t, r["fp_lane_returns"]])
        if r["vmu_i_cmd_valid"] and r["vmu_o_idle"]:
            assert mem is None
            mem = {
                "start": t,
                "store": r["vmu_i_is_store"],
                "bytes": (r["vmu_i_last_elem"] - r["vmu_i_first_elem"] + 1)
                * (1 << r["vmu_i_eew_log2"]),
                "requests": [],
                "responses": [],
            }
        if r["vmu_o_lc_req_valid"] and r["vmu_i_lc_req_ready"]:
            key = r["vmu_o_lc_req_id"]
            assert key not in outstanding
            outstanding[key] = t
            assert mem
            mem["requests"].append(t)
        if r["vmu_i_lc_resp_valid"]:
            assert mem is not None
            key = r["vmu_i_lc_resp_id"]
            assert key in outstanding, ("unmatched memory response", t, key)
            latencies["lc_store" if mem["store"] else "lc_load"][
                t - outstanding.pop(key)
            ] += 1
            mem["responses"].append(t)
        if r["vmu_o_done"]:
            assert mem
            mem["end"] = t + 1
            mem["duration"] = t + 1 - mem["start"]
            memory_events.append(mem)
            mem = None
        if busy:
            activity["fp_busy"] += 1
        if memory:
            activity["vmu_busy"] += 1
        if busy and memory:
            activity["fp_vmu_overlap"] += 1
        if r["csr_i_instruction_retired_count"]:
            activity["retired_instructions"] += r["csr_i_instruction_retired_count"]
        activity["retired_branches"] += r["csr_i_branch_retired_count"]
        activity["mispredictions"] += r["csr_i_branch_mispredict_count"]
        if r["vmu_o_lc_req_valid"] and not r["vmu_i_lc_req_ready"]:
            activity["lc_request_backpressure"] += 1
        queued = (
            r["unit_count_q"] > 0 and r["unit_e_is_fp"] and not r["unit_pop_fp_exec"]
        )
        if queued:
            if busy:
                independent = not (
                    (r["unit_e_rw_mask"] & active_wr)
                    or (r["unit_e_wr_mask"] & active_rw)
                )
                cause = "fp_independent" if independent else "fp_dependent"
                issue_blocks[cause] += 1
                pending_wait[cause] += 1
            elif r["unit_vmu_busy_q"]:
                cause = "vmu_dependent" if r["unit_vmu_hazard"] else "vmu_independent"
                issue_blocks[cause] += 1
                pending_wait[cause] += 1
            else:
                issue_blocks["bookkeeping"] += 1
                pending_wait["bookkeeping"] += 1
        if r["unit_pop"] and not r["unit_pop_fp_exec"]:
            pending_wait.clear()
        # Partition occupancy; inclusive overlaps are retained above. The FP
        # tail is exposed only when the executor is waiting for arithmetic.
        if busy:
            if r["fp_state"] == FP_WAIT_RESULT or (
                r["fp_state"] == FP_DRAIN and r["fp_tag_count_q"]
            ):
                if ordered:
                    bucket = "ordered_wait"
                elif r["fp_reduce_op"]:
                    bucket = "unordered_wait"
                else:
                    bucket = "element_wait"
            else:
                bucket = "fp_setup_stream_write"
        elif memory:
            bucket = "store" if r["vmu_is_store_q"] else "load"
        elif r["hm_state_q"]:
            bucket = "memory_admission"
        elif r["int_state"]:
            bucket = "integer_vector"
        elif queued or r["unit_count_q"]:
            bucket = "vector_issue"
        elif vf_head:
            bucket = "scalar_operand_head"
        elif mnemonic.startswith("vset"):
            bucket = "configuration"
        else:
            bucket = "scalar_control"
        buckets[bucket] += 1
        if bucket == "scalar_control":
            control_functions[item.get("function", "unknown")] += 1
            if not r["rob_head_valid"]:
                category = "front_end_empty"
            elif item.get("function", "").startswith("measure"):
                category = "measurement_wrapper"
            elif mnemonic.startswith(("b", "j")) or mnemonic in ("ret", "call", "tail"):
                category = "loop_branch_call"
            elif mnemonic.startswith("csr") or mnemonic == "rdcycle":
                category = "csr"
            elif mnemonic.startswith("fence"):
                category = "fence"
            elif mnemonic in (
                "lb",
                "lh",
                "lw",
                "ld",
                "lbu",
                "lhu",
                "lwu",
                "sb",
                "sh",
                "sw",
                "sd",
                "flh",
                "flw",
                "fld",
                "fsh",
                "fsw",
                "fsd",
            ):
                category = "scalar_memory"
            elif mnemonic.startswith("v"):
                category = "vector_front_end"
            elif mnemonic.startswith("f"):
                category = "scalar_fp"
            else:
                category = "integer_loop_setup"
            control[category] += 1
        if vf_head:
            vf_head_cycles[bucket] += 1
    assert sum(buckets.values()) == expected
    assert not fmaq and not laneq and not scalarq and not outstanding
    assert active is None and mem is None and scalar_active is None
    return {
        "cycles": expected,
        "begin": begin,
        "end": end,
        "buckets": dict(buckets),
        "activity": dict(activity),
        "fp_states": dict(fpstates),
        "head_mmu_states": dict(hmstates),
        "retired": dict(retired),
        "head_cycles": dict(head),
        "control": dict(control),
        "control_functions": dict(control_functions),
        "latencies": {k: dict(v) for k, v in latencies.items()},
        "issue_blocks": dict(issue_blocks),
        "vf_head_cycles": dict(vf_head_cycles),
        "fp_start_gaps": dict(start_gaps),
        "fp_events": fp_events,
        "memory_events": memory_events,
        "scalar_events": scalar_events,
    }


def main() -> None:
    """Validate all FP windows and emit their counts and instruction events."""
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("trace", "disassembly", "uart", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--vlen", type=int, required=True, choices=(128, 256, 512))
    args = parser.parse_args()
    uart = args.uart.read_text()
    parse_output(uart, args.vlen, read_baseline((ROOT / BASELINE).read_text()))
    counts: dict[int, dict[str, Any]] = {
        int(m[5]): {"name": m[1], "scalar": int(m[3]), "vector": int(m[4])}
        for m in re.finditer(
            r"PAIR (\w+) vlen=(\d+) scalar=(\d+) vector=(\d+) ratio=[\d.]+ id=(\d+)",
            uart,
        )
    }
    assert len(counts) == 53, ("pair count", len(counts))
    insns = disassembly(args.disassembly)
    results: dict[str, dict[str, Any]] = {}
    with args.trace.open() as f:
        for marker, group in groupby(csv.DictReader(f), key=lambda r: int(r["marker"])):
            rows = [{k: int(v) for k, v in r.items()} for r in group]
            pair = counts[marker // 2]
            side = "vector" if marker % 2 else "scalar"
            print(args.vlen, pair["name"], side, flush=True)
            assert side not in results.get(pair["name"], {})
            results.setdefault(pair["name"], {})[side] = summarize(
                rows, insns, pair[side]
            )
    expected_names = {
        p["name"]
        for p in counts.values()
        if any(f in p["name"] for f in ("f16", "f32", "f64"))
        or p["name"].startswith(("memcpy_m1_word", "memcpy_m8_word"))
    }
    assert set(results) == expected_names, (
        "profile coverage",
        expected_names - set(results),
        set(results) - expected_names,
    )
    assert all(set(p) == {"scalar", "vector"} for p in results.values())
    args.output.write_text(
        json.dumps({"vlen": args.vlen, "pairs": results}, indent=2) + "\n"
    )


if __name__ == "__main__":
    main()
