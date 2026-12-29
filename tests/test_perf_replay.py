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

"""End-to-end instruction replay and source-defined backend resource contracts."""

import dataclasses
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest


from test_instruction_trace import row, write_stream, stream_api
from test_perf_model import (
    model,
    PERF_MODELING,
    _write_trace,
    _baseline,
    _coremark_manifest,
)


def replay_fixture(path: Path) -> tuple[Any, dict[str, Any]]:
    """Build an architectural path with execute/PD redirects, loads and multiplies."""
    pcs = [0, 4, 64, 68, 128, 132, 136, 140]
    rows = [row(i, pc) for i, pc in enumerate(pcs)]
    for index, tier in ((1, "none"), (3, "pd_direction")):
        rows[index] = {
            **row(index, pcs[index], 0x00008463),
            "kind": "branch",
            "destination": None,
            "taken": True,
            "next_pc": pcs[index + 1],
            "prediction": {
                "f0_taken": False,
                "f0_target": 0,
                "pd_tier": tier,
                "pd_taken": tier != "none",
                "pd_target": pcs[index + 1],
                "execute_redirect": tier == "none",
            },
        }
    rows[4] = {
        **row(4, pcs[4], 0x0000B103),
        "kind": "load",
        "address": 4096,
        "memory_bytes": 8,
        "destination": 2,
    }
    rows[5] = {**row(5, pcs[5], 0x022101BB), "sources": [2], "destination": 3}
    rows[6] = {
        **row(6, pcs[6], 0x0030B023),
        "kind": "store",
        "sources": [1, 3],
        "destination": None,
        "address": 4104,
        "memory_bytes": 8,
    }
    write_stream(path, rows)
    stream = stream_api.read_stream(path)
    manifest = {
        "instruction_stream": {"sha256": stream.sha256, "instructions": len(rows)},
        "artifacts": stream.metadata["artifacts"],
        "git_commit": "a" * 40,
        "benchmark": "coremark",
        "memory_configuration": {"tier": "bram"},
        "run_number": 1,
        "timed_region": {"start_pc": "0x0", "stop_pc": "0x10"},
    }
    return stream, manifest


def test_instruction_stream_and_named_workload_end_to_end(tmp_path: Path) -> None:
    """Fetch callbacks, dependency wakeup and both redirects remain connected to retirement."""
    path = tmp_path / "instructions.jsonl"
    stream, manifest = replay_fixture(path)
    direct = model.run_instruction_stream(model.ModelConfig(), stream)
    named = model.run_workload(
        model.ModelConfig(),
        "coremark_bram",
        11,
        instruction_trace=path,
        manifest=manifest,
    )
    assert direct["cycles"] == named["cycles"]
    assert direct["retired"] == 8
    assert direct["frontend"]["stats"]["redirect_execute"] == 1
    assert direct["frontend"]["stats"]["redirect_pd"] == 1
    assert direct["pipeline"]["stats"]["branches_without_cdb"] == 2
    assert direct["pipeline"]["stats"]["multiplies_issued"] == 1
    assert direct["frontend"]["provider"]["line_requests"] == 3
    slow = model.run_instruction_stream(
        dataclasses.replace(
            model.ModelConfig(), soc=model.SocConfig(local_wide_fetch_cycles=20)
        ),
        stream,
    )
    assert slow["cycles"] > direct["cycles"]


def test_calibration_cli_with_instruction_replay(tmp_path: Path) -> None:
    """The CI command succeeds, writes portable provenance, and rejects a swapped binary."""
    path = tmp_path / "instructions.jsonl"
    stream, manifest = replay_fixture(path)
    result = model.run_instruction_stream(model.ModelConfig(), stream)
    cycles, retired = result["cycles"], result["retired"]
    trace = tmp_path / "trace.jsonl"
    _write_trace(trace, cycles, retired, {"dispatch", "axi"})
    trace.write_text(trace.read_text().replace('"abc"', '"' + "a" * 40 + '"'))
    baseline_path = tmp_path / "baseline.json"
    _baseline(baseline_path, retired / cycles)
    baseline = json.loads(baseline_path.read_text())
    baseline["model_workload"] = "coremark_bram"
    baseline_path.write_text(json.dumps(baseline))
    manifest.update(_coremark_manifest(trace))
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    counters_path = tmp_path / "counters.json"
    counters_path.write_text(
        json.dumps(
            {
                "cycles": cycles,
                "retired_uops": retired,
                "dispatch_distribution": {
                    "total_dispatched_uops": cycles,
                    "cycles_1_uop": cycles,
                    "cycles_2_uops": 0,
                },
                "commit_distribution": {"cycles_1_uop": retired, "cycles_2_uops": 0},
                "axi_totals": {
                    "ar_requests": 1,
                    "aw_requests": 0,
                    "r_responses": 1,
                    "b_responses": 0,
                },
            }
        )
    )
    output = tmp_path / "record.json"
    command = [
        sys.executable,
        str(PERF_MODELING / "tools/run_calibration.py"),
        "--trace",
        str(trace),
        "--manifest",
        str(manifest_path),
        "--counters",
        str(counters_path),
        "--instructions",
        str(path),
        "--baseline",
        str(baseline_path),
        "--rtl-commit",
        "a" * 40,
        "--out",
        str(output),
    ]
    process = subprocess.run(command, capture_output=True, text=True, timeout=30)
    assert process.returncode == 0, process.stdout + process.stderr
    record = json.loads(output.read_text())
    assert record["check"]["passed"]
    assert record["check"]["model"]["retired_uops"] == retired
    assert str(tmp_path) not in output.read_text()
    good_uart = manifest["coremark_uart"]
    manifest["coremark_uart"] = good_uart.replace(
        "reporting rules.", "reporting rulez."
    )
    manifest_path.write_text(json.dumps(manifest))
    output.unlink()
    process = subprocess.run(command, capture_output=True, text=True, timeout=30)
    assert process.returncode == 1 and "CoreMark validation failed" in process.stderr
    assert not process.stdout and not output.exists()
    manifest["coremark_uart"] = good_uart
    manifest["artifacts"]["sw.bin_sha256"] = "d" * 64
    manifest_path.write_text(json.dumps(manifest))
    process = subprocess.run(command, capture_output=True, text=True, timeout=30)
    assert process.returncode != 0 and "binary" in process.stderr


def test_atomic_dispatch_and_registered_release() -> None:
    """A full station stalls both slots even when it issues on the same edge."""
    ops = [model.MicroOp(i, "alu", i * 4, execution_cycles=2) for i in range(4)]
    pipe = model.FrostPipeline(
        dataclasses.replace(model.ModelConfig(), int_rs_entries=2),
        ops,
        scalar_replay=True,
    )
    pipe.fetch_state[0] = "ready"
    pipe._dispatch()
    pipe.loop.cycle = 1
    pipe._snapshot_dispatch()
    pipe._issue()
    pipe._dispatch()
    assert pipe.next_dispatch == 2 and pipe.int_rs_in_use == 0
    assert pipe.stats["dispatch_stall_int_rs"] == 1
    pipe.loop.cycle = 2
    pipe._snapshot_dispatch()
    pipe._dispatch()
    assert pipe.next_dispatch == 4


@pytest.mark.parametrize("window,age", [(8, False), (16, False), (16, True), (0, True)])
def test_issue_uses_age_and_second_port_window(window: int, age: bool) -> None:
    """The index selector prefers low slots. Age scheduling needs a full window."""
    config = model.ModelConfig(int_rs_issue2_window=window, int_rs_age_branch_sched=age)
    config.validate()
    pipe = model.FrostPipeline(config, [], scalar_replay=True)
    older = model.RobEntry(model.MicroOp(0, "alu", 0), 0, rs_slot=15)
    younger = model.RobEntry(model.MicroOp(1, "alu", 4), 1, rs_slot=0)
    pipe.int_slots[15], pipe.int_slots[0] = older, younger
    pipe.int_rs_in_use = 2
    pipe._issue()
    assert pipe.alu_stage[0] is (older if age else younger)
    assert younger.issued and older.issued == (window != 8)
    assert pipe.int_rs_in_use == int(window == 8)
    pipe.loop.cycle += 1
    pipe._drain_cdb()
    pipe._issue()
    assert older.issued and younger.issued and pipe.int_rs_in_use == 0


def test_age_schedule_rejects_narrow_window() -> None:
    """reservation_station.sv rejects this combination at elaboration."""
    with pytest.raises(ValueError, match="full INT_RS window"):
        model.ModelConfig(
            int_rs_issue2_window=8, int_rs_age_branch_sched=True
        ).validate()


@pytest.mark.parametrize("enabled", [True, False])
def test_second_integer_port_bypass(enabled: bool) -> None:
    """A dependent second selection needs the port 1 bypass enable."""
    ops = [
        model.MicroOp(0, "alu", 0),
        model.MicroOp(1, "alu", 4),
        model.MicroOp(2, "alu", 8, depends_on=(0,)),
    ]
    pipe = model.FrostPipeline(
        model.ModelConfig(int_rs_b2b_port1=enabled), ops, scalar_replay=True
    )
    pipe.fetch_state[0] = "ready"
    pipe.next_dispatch = 1
    pipe._dispatch()
    pipe.alu_stage[0] = model.RobEntry(ops[0], 0)
    pipe.loop.cycle = 1
    pipe._drain_cdb()
    pipe._issue()
    assert pipe.entries[1].issued and pipe.entries[2].issued == enabled


@pytest.mark.parametrize("jalr", [False, True])
def test_only_ordinary_alu_writer_can_borrow_an_idle_adapter(jalr: bool) -> None:
    """A pending primary result blocks a JALR even when port 1 is idle."""
    pipe = model.FrostPipeline(model.ModelConfig(), [], scalar_replay=True)
    held = model.RobEntry(model.MicroOp(0, "alu", 0), 0)
    op = model.MicroOp(
        1, "branch" if jalr else "alu", 4, instruction=0x67 if jalr else 0x13
    )
    writer = model.RobEntry(op, 0)
    pipe.alu_pending[0].append(held)
    pipe.alu_stage[0] = writer
    pipe._drain_cdb()
    assert pipe.alu_ready[0] != jalr
    assert pipe._registered_cdb_count == (1 if jalr else 2)
    pipe.loop.cycle += 1
    pipe.loop.run_ready()
    assert held.done and writer.done != jalr
    assert (pipe.alu_stage[0] is writer) == jalr


@pytest.mark.parametrize("miss", [False, True])
@pytest.mark.parametrize("slot", [0, 1])
def test_two_wide_commit_qualifies_both_slots(miss: bool, slot: int) -> None:
    """Only correctly predicted branches may share a retirement edge."""
    pipe = model.FrostPipeline(model.ModelConfig(), [], scalar_replay=True)
    for i in range(2):
        op = model.MicroOp(
            i, "branch" if slot == i else "alu", 4 * i, mispredict=miss and i == slot
        )
        pipe.rob.append(model.RobEntry(op, 0, issued=True, done=True))
    pipe.checkpoints_in_use = 1
    pipe._retire()
    assert pipe.retired == (1 if miss else 2)


def test_conditional_branch_needs_no_cdb_and_jal_needs_no_station() -> None:
    """A conditional consumes no CDB grant. JAL completes at allocation."""
    ops = [
        model.MicroOp(0, "branch", 0, instruction=0x0000006F),
        model.MicroOp(1, "branch", 4, mispredict=True, instruction=0x00000063),
    ]
    pipe = model.FrostPipeline(model.ModelConfig(), ops, scalar_replay=True)
    pipe.fetch_state[0] = "ready"
    pipe._dispatch()
    assert pipe.entries[0].done and pipe.int_rs_in_use == 1
    pipe.loop.cycle = 1
    pipe._issue()
    pipe.loop.cycle = 2
    pipe._drain_cdb()
    assert pipe._registered_cdb_count == 0 and not pipe.entries[1].done
    pipe.loop.cycle = 3
    pipe.loop.run_ready()
    assert pipe.entries[1].done
    assert pipe.stats["branch_mispredicts"] == 1
    assert not pipe.completions
    assert pipe.backend_blocked_until == 5


def test_bram_provider_alias_crossing_and_port_contention() -> None:
    """Two window words, direct-map eviction and an occupied data port all matter."""
    config = dataclasses.replace(model.ModelConfig(), normal_fetch_lines=2)
    loop = model.EventLoop()
    soc = model.SocTopModel(config, loop)
    provider = model.BramFetchProvider(config, loop, soc)

    def fetch(pc: int) -> int:
        completed: list[int] = []
        start = loop.cycle
        provider.request(pc, completed.append)
        while not completed:
            loop.cycle += 1
            loop.run_ready()
        return completed[0] - start

    assert fetch(28) > 1  # two words on opposite sides of a 32-byte boundary
    assert provider.stats["line_requests"] == 2
    assert fetch(28) == 1
    assert fetch(64) > 1
    assert fetch(0) > 1  # same direct index as line 2
    assert provider.stats["line_requests"] == 4
    before = provider.stats["local_port_backpressure"]
    assert soc.submit_axi(
        model.AxiTransaction(
            address=4096,
            is_write=False,
            transaction_id=model.TransactionId("uncached", "fill", 0, 6),
            complete=lambda _ok: None,
            source="uncached",
            axi_id=32,
            bytes_size=8,
        )
    )
    fetch(96)
    assert provider.stats["local_port_backpressure"] > before


def test_metadata_stop_uses_pre_pop_window_count() -> None:
    """Draining metadata does not bypass the registered seven-window stop check."""
    from test_perf_frontend import front

    queue = front.ParcelQueue()
    for index in range(7):
        queue.push([front.Parcel(index, 0, index, True)])
    queue.parcels.popleft()
    queue.clock()
    assert queue.metadata_count == 6 and queue.stop
    queue.clock()
    assert not queue.stop


@pytest.mark.parametrize("occupied", [0, 1, 2])
@pytest.mark.parametrize(
    "instruction,kind",
    [
        (0x00108093, "alu"),
        (0x0000B103, "load"),
        (0x021080BB, "alu"),
    ],
)
def test_load_wakeup_uses_station_specific_paths(
    instruction: int, kind: str, occupied: int
) -> None:
    """With both registered lanes occupied only MEM's third early token can issue."""
    pipe = model.FrostPipeline(model.ModelConfig(), [], scalar_replay=True)
    load = model.RobEntry(model.MicroOp(0, "load", 0, 4096), 0)
    consumer = model.RobEntry(
        model.MicroOp(1, kind, 4, depends_on=(0,), instruction=instruction), 0
    )
    pipe._registered_cdb_count = occupied
    pipe.completions.append(load)
    pipe._drain_cdb()
    assert pipe._deps_ready(consumer) == (kind == "load" or occupied < 2)
    pipe.loop.cycle = 1
    pipe.loop.run_ready()
    assert load.done and pipe._deps_ready(consumer)


@pytest.mark.parametrize("port", [0, 1])
def test_alu_forwarding_lasts_only_while_staged(port: int) -> None:
    """Both stage-2 ALUs wake INT, MUL and MEM even when MUL and MEM win the CDB."""
    pipe = model.FrostPipeline(model.ModelConfig(), [], scalar_replay=True)
    producer = model.RobEntry(model.MicroOp(0, "alu", 0), 0)
    pipe.alu_stage[port] = producer
    consumers = [
        model.RobEntry(model.MicroOp(1, kind, 4, depends_on=(0,), instruction=insn), 0)
        for kind, insn in (("alu", 0x13), ("alu", 0x02000033), ("load", 3))
    ]
    pipe.completions.extend(
        [
            model.RobEntry(model.MicroOp(2, "load", 8), 0),
            model.RobEntry(model.MicroOp(3, "alu", 12, instruction=0x02000033), 0),
        ]
    )
    pipe._drain_cdb()
    assert pipe.alu_pending[port][0] is producer
    assert all(pipe._deps_ready(c) for c in consumers)
    pipe.loop.cycle += 1
    pipe.loop.run_ready()
    pipe._drain_cdb()
    assert not any(pipe._deps_ready(c) for c in consumers)
    pipe.loop.cycle += 1
    pipe.loop.run_ready()
    assert producer.done and all(pipe._deps_ready(c) for c in consumers)


@pytest.mark.parametrize(
    "lanes,load,early",
    [(0, False, True), (1, False, True), (2, False, False), (0, True, False)],
)
def test_product_wakes_only_int_with_idle_lane(
    lanes: int, load: bool, early: bool
) -> None:
    """A staged load owns the early lane even if a multiply has higher grant priority."""
    pipe = model.FrostPipeline(model.ModelConfig(), [], scalar_replay=True)
    pipe._registered_cdb_count = lanes
    if load:
        pipe.completions.append(model.RobEntry(model.MicroOp(1, "load", 4), 0))
    product = model.RobEntry(model.MicroOp(0, "alu", 0, instruction=0x02000033), 0)
    pipe.completions.append(product)
    pipe._drain_cdb()
    for kind, insn in (("alu", 0x13), ("alu", 0x02000033), ("load", 3)):
        entry = model.RobEntry(
            model.MicroOp(2, kind, 8, depends_on=(0,), instruction=insn), 0
        )
        assert pipe._deps_ready(entry) == (early and insn == 0x13)
    pipe.loop.cycle += 1
    pipe.loop.run_ready()
    assert product.done


@pytest.mark.parametrize(
    "move,load,steer",
    [
        (0x00008113, 0x00013183, True),  # ADDI x2,x1,0 / LD x3,0(x2)
        (0x00100133, 0x00013183, True),  # ADD x2,x0,x1
        (0x00010113, 0x00013183, True),  # ADDI x2,x2,0 uses copy_ld_go
        (0x00200133, 0x00013183, False),  # ADD x2,x0,x2 keeps the RAW
        (0x00108113, 0x00013183, False),  # nonzero immediate
        (0x00008113, 0x00012183, False),  # LW
        (0x00008113, 0x00013003, False),  # LD x0
    ],
)
def test_move_and_load_dispatch(move: int, load: int, steer: bool) -> None:
    """Only a qualified same-bundle LD can read the move's original base."""
    ops = [
        model.MicroOp(0, "alu", 0, instruction=move),
        model.MicroOp(1, "load", 4, depends_on=(0,), instruction=load),
    ]
    for width in (1, 2):
        pipe = model.FrostPipeline(
            model.ModelConfig(dispatch_width=width), ops, scalar_replay=True
        )
        pipe.fetch_state[0] = "ready"
        pipe._dispatch()
        if width == 1:
            pipe.loop.cycle += 1
            pipe._dispatch()
        assert pipe.entries[1].op.depends_on == (() if steer and width == 2 else (0,))
        assert ops[1].depends_on == (0,)


def test_partial_flush_releases_surviving_stage_two() -> None:
    """Only the redirect edge holds stage 2. Both edges block new work."""
    op = model.MicroOp(0, "alu", 0)
    pipe = model.FrostPipeline(model.ModelConfig(), [op], scalar_replay=True)
    pipe.fetch_state[0] = "ready"
    pipe.alu_stage[1] = model.RobEntry(model.MicroOp(1, "alu", 4), 0)
    pipe.loop.cycle = 10
    pipe._recover_branch(model.RobEntry(model.MicroOp(2, "branch", 8), 0))
    for cycle in (10, 11):
        pipe.loop.cycle = cycle
        pipe._drain_cdb()
        pipe._issue()
        pipe._dispatch()
        assert (pipe.alu_stage[1] is None) == (cycle == 11)
        assert (1 in pipe._alu_wakeups) == (cycle == 11)
        assert pipe.next_dispatch == 0
    assert pipe.stats["issue_recovery_stall"] == 2
    pipe.loop.cycle = 12
    pipe.loop.run_ready()
    pipe._dispatch()
    assert 1 in pipe.completed_ids and pipe.next_dispatch == 1


def test_mem_rs_reuses_low_slot_before_older_ready_entry() -> None:
    """Registered room excludes this edge's release from allocation."""
    ops = [
        model.MicroOp(0, "load", 0, 0),
        model.MicroOp(1, "store", 4, 8, depends_on=(99,)),
        model.MicroOp(2, "store", 8, 16),
    ]
    pipe = model.FrostPipeline(model.ModelConfig(), ops, scalar_replay=True)
    pipe.fetch_state[0] = "ready"
    pipe._dispatch()
    pipe.loop.cycle = 1
    pipe._snapshot_dispatch()
    pipe._issue()
    assert pipe.dispatch_free_slots["mem_rs"][0] == 2
    pipe.loop.cycle = 2
    pipe._snapshot_dispatch()
    pipe._dispatch()
    assert [pipe.entries[i].rs_slot for i in (1, 2)] == [1, 0]
    pipe.loop.cycle = 3
    pipe.completed_ids.add(99)
    pipe._issue()
    assert pipe.entries[2].rs_issued and not pipe.entries[1].rs_issued


def test_local_index_folds_exactly_three_tag_bits() -> None:
    """XOR each of the low three tag bits with a nonzero dword index."""
    config = model.ModelConfig(l0_cache_depth=512)
    pipe = model.FrostPipeline(config, [], scalar_replay=True)
    expected = [5, 4, 7, 6, 1, 0, 3, 2]
    assert [pipe._l0_index(tag * 512 + 5) for tag in range(16)] == expected * 2


def test_local_write_turnover_and_deferred_update() -> None:
    """A two-cycle BRAM port leaves ID 32 busy through the reply path."""
    config = model.ModelConfig(
        l0_cache_depth=512, soc=model.SocConfig(local_turnaround_cycles=1)
    )
    pipe = model.FrostPipeline(config, [], scalar_replay=True)
    for i in range(3):
        store = model.RobEntry(model.MicroOp(i, "store", 4 * i, 4096 + 8 * i), 0)
        pipe.sq_entries[i] = store
        pipe.committed_stores.append(store)
    pipe.sq_in_use = 3
    launches = []
    for cycle in range(11):
        pipe.loop.cycle = cycle
        pipe.loop.run_ready()
        before = len(pipe.committed_stores)
        pipe._drain_stores()
        if len(pipe.committed_stores) != before:
            launches.append(cycle)
        if cycle == 0:
            assert not pipe.l0_cache
        if cycle == 1:
            assert pipe.l0_cache == {1: 512}  # Low tag bits XOR into the index.
        if cycle == 3:
            assert pipe.sq_in_use == 3
            assert not pipe.soc._local_busy
        if cycle == 4:
            assert pipe.sq_in_use == 2
    assert launches == [0, 5, 10]


def test_l0_miss_counts_an_accepted_load_once() -> None:
    """A busy local port stalls a miss without adding to the miss count."""
    pipe = model.FrostPipeline(model.ModelConfig(), [], scalar_replay=True)
    load = model.RobEntry(model.MicroOp(0, "load", 0, 0), 0)
    pipe.local_data_busy = True
    assert not pipe._launch_load(load)
    assert pipe.stats["l0_misses"] == 0
    assert pipe.stats["load_local_backpressure"] == 1

    pipe.local_data_busy = False
    assert pipe._launch_load(load)
    assert pipe.stats["l0_misses"] == 1
    assert pipe.stats["local_loads"] == 1


@pytest.mark.parametrize(
    "stores,extra",
    [
        ([], 0),
        ([0x80], 0),  # Only [6:3] matches.
        ([0x40], 0),  # Only {8:7,5:4} matches.
        ([0x80, 0x40], 1),  # Different stores cover the two groups.
        ([0x200], 1),  # Same key, different beat.
        ([0], 1),  # True overlap forwards.
    ],
)
def test_draining_stores_and_registered_sq_probe(stores: list[int], extra: int) -> None:
    """Check selection to staged result, including a false positive."""
    pipe = model.FrostPipeline(model.ModelConfig(), [], scalar_replay=True)
    for i, address in enumerate(stores):
        pipe.sq_entries[i] = model.RobEntry(
            model.MicroOp(i, "store", 0, address),
            0,
            address_known=True,
            done=True,
            retired=True,
        )
    load = model.RobEntry(model.MicroOp(3, "load", 4, 0), 1, rs_slot=0)
    pipe.mem_slots[0] = load
    pipe.mem_rs_in_use = pipe.lq_in_use = 1
    pipe.rob.append(load)
    pipe.l0_cache[0] = 0
    for cycle in range(3 + extra + 1):
        pipe.loop.cycle = cycle
        pipe.loop.run_ready()
        pipe._issue()
        assert bool(pipe.completions) == (cycle == 3 + extra)
    assert pipe.stats["sq_probes"] == extra
    assert pipe.stats["sq_forwards"] == int(stores == [0])


def test_store_base_is_a_separate_dependency(tmp_path: Path) -> None:
    """Sorted producer IDs cannot identify which operand is the address."""
    rows = [row(0, 0, 0x00100113), row(1, 4, 0x00100093), row(2, 8, 0x0020B023)]
    rows[0].update(sources=[0], destination=2)
    rows[1].update(sources=[0])
    rows[2].update(
        kind="store", sources=[1, 2], destination=None, address=8, memory_bytes=8
    )
    path = tmp_path / "store.jsonl"
    write_stream(path, rows)
    store = stream_api.read_stream(path).instructions[2]
    assert store.depends_on == (0, 1)
    assert store.store_base == 1


@pytest.mark.parametrize("base,ready_cycle", [("ready", 2), ("done", 3), ("live", 5)])
def test_early_address_releases_only_disjoint_loads(
    base: str, ready_cycle: int
) -> None:
    """A missing data operand cannot block a different byte range."""
    tag = None if base == "ready" else 0
    op = model.MicroOp(1, "store", 0, 0, (99,), memory_bytes=4, store_base=tag)
    pipe = model.FrostPipeline(model.ModelConfig(), [op], scalar_replay=True)
    pipe.entries[0] = model.RobEntry(model.MicroOp(0, "alu", 0), 0, done=base == "done")
    pipe.fetch_state[0] = "ready"
    pipe._dispatch()
    disjoint = model.RobEntry(model.MicroOp(2, "load", 4, 4, memory_bytes=4), 1)
    same = model.RobEntry(model.MicroOp(3, "load", 8, 0, memory_bytes=4), 1)
    for cycle in range(1, ready_cycle + 1):
        pipe.loop.cycle = cycle
        if base == "live" and cycle == 3:
            pipe._mark_done(pipe.entries[0])
        pipe.loop.run_ready()
        pipe._issue()
        assert not pipe.entries[1].rs_issued
        assert pipe._check_stores(disjoint) == (cycle == ready_cycle)
        assert not pipe._check_stores(same)
    pipe._store_ready(pipe.entries[1])
    assert pipe._check_stores(same) and same.forwarded


def test_store_probe_needs_known_addresses_and_complete_coverage() -> None:
    """A ready unissued store and a partial younger match both veto forwarding."""
    pipe = model.FrostPipeline(model.ModelConfig(), [], scalar_replay=True)
    older = model.RobEntry(
        model.MicroOp(0, "store", 0, 0), 0, done=True, address_known=True
    )
    younger = model.RobEntry(model.MicroOp(1, "store", 4, 4, memory_bytes=4), 1)
    pipe.sq_entries = {0: older, 1: younger}
    load = model.RobEntry(model.MicroOp(2, "load", 8, 0), 2)
    assert pipe._deps_ready(younger) and not younger.rs_issued
    assert not pipe._check_stores(load)
    pipe._store_ready(younger)
    assert not pipe._check_stores(load)
    narrow = model.RobEntry(model.MicroOp(3, "load", 12, 0, memory_bytes=4), 2)
    assert pipe._check_stores(narrow) and narrow.forwarded


def test_paired_younger_store_can_require_a_probe_but_cannot_forward() -> None:
    """The exclusion row sees both slots. The exact scan only sees older stores."""
    pipe = model.FrostPipeline(model.ModelConfig(), [], scalar_replay=True)
    load = model.RobEntry(model.MicroOp(0, "load", 0, 8), 3)
    store = model.RobEntry(model.MicroOp(1, "store", 4, 8), 3)
    pipe.sq_entries[1] = store
    assert pipe._needs_sq_probe(load)
    assert pipe._check_stores(load) and not load.forwarded
    pipe._store_ready(store)
    assert pipe._needs_sq_probe(load)
    assert pipe._check_stores(load) and not load.forwarded
    store.dispatched_cycle += 1
    assert not pipe._needs_sq_probe(load)


def test_store_address_port_priority_and_replacement() -> None:
    """Keep a blocked repair ahead of the CDB candidate on the same port."""
    pipe = model.FrostPipeline(model.ModelConfig(), [], scalar_replay=True)
    repaired, fresh, waiting, newer = [
        model.RobEntry(model.MicroOp(i, "store", 4 * i, 8 * i, store_base=tag), i)
        for i, tag in enumerate((0, None, 1, 2), start=3)
    ]
    port = pipe.address_ports[0]
    port.answer = repaired
    port.fresh = fresh
    port.candidate = waiting
    assert port.advance({1}) is fresh
    assert port.advance({1}) is repaired
    assert port.advance({1}) is None
    pipe._dispatch_store(waiting, 0)
    pipe._dispatch_store(newer, 0)
    assert port.advance({1}) is None
    assert port.advance({1, 2}) is None
    assert port.advance({1, 2}) is newer
    assert not waiting.address_known
    pipe._store_ready(waiting)
    assert waiting.address_known


def test_stages_refill_behind_held_results() -> None:
    """Full adapters stop staged writers but allow an empty stage or a branch."""
    pipe = model.FrostPipeline(model.ModelConfig(), [], scalar_replay=True)
    held = model.RobEntry(model.MicroOp(0, "alu", 0), 0)
    other = model.RobEntry(model.MicroOp(1, "alu", 4), 0)
    back = model.RobEntry(model.MicroOp(4, "alu", 16), 0)
    pipe.alu_pending[0].append(held)
    pipe.alu_pending[1].extend([other, back])
    pipe._advance_integer_ports()
    assert pipe.alu_ready == (True, True)
    branch = model.RobEntry(model.MicroOp(2, "branch", 8, instruction=0x63), 0)
    writer = model.RobEntry(model.MicroOp(3, "alu", 12), 0)
    pipe.alu_stage = [branch, writer]
    pipe._advance_integer_ports()
    assert pipe.alu_ready == (True, False)
    assert pipe.alu_stage == [None, writer]
    assert list(pipe.alu_pending[0]) == [held]
    assert list(pipe.alu_pending[1]) == [other, back]
    pipe.loop.cycle += 1
    pipe.loop.run_ready()
    assert branch.done and not writer.done


@pytest.mark.parametrize("spill", [False, True])
def test_second_adapter_grants_the_oldest_result_first(spill: bool) -> None:
    """A simultaneous push and pop grants the held result once."""
    pipe = model.FrostPipeline(model.ModelConfig(), [], scalar_replay=True)
    first, front, new = [
        model.RobEntry(model.MicroOp(i, "alu", i * 4), 0) for i in range(3)
    ]
    pipe.alu_pending[0].append(first)
    pipe.alu_pending[1].append(front)
    pipe.alu_stage[0 if spill else 1] = new
    pipe._drain_cdb()
    assert list(pipe.alu_pending[1]) == [new]
    pipe.loop.cycle += 1
    pipe.loop.run_ready()
    assert first.done and front.done and not new.done
    pipe._drain_cdb()
    pipe.loop.cycle += 1
    pipe.loop.run_ready()
    assert new.done and not any(pipe.alu_pending)


@pytest.mark.parametrize("collision", [False, True])
def test_direct_multiply_reserves_a_result_cycle(collision: bool) -> None:
    """Four live products leave room for another with a distinct due cycle."""
    pipe = model.FrostPipeline(model.ModelConfig(), [], scalar_replay=True)
    op = model.MicroOp(0, "alu", 0, instruction=0x0200003B)
    entry = model.RobEntry(op, 0, rs_slot=0)
    pipe.mul_slots[0] = entry
    pipe.mul_rs_in_use = 1
    due = model.instruction_execution_cycles(op.instruction) - model.CDB_REGISTER
    pipe.mul_results.update({4, 5, 6, due if collision else 1})
    pipe._issue()
    assert entry.issued != collision
    assert len(pipe.mul_results) == (4 if collision else 5)


def test_direct_multiply_accepts_five_consecutive_high_products() -> None:
    """Each high product has a distinct future completion, even after four starts."""
    pipe = model.FrostPipeline(model.ModelConfig(), [], scalar_replay=True)
    for cycle in range(5):
        pipe.loop.cycle = cycle
        pipe.loop.run_ready()
        op = model.MicroOp(cycle, "alu", cycle * 4, instruction=0x02001033)
        entry = model.RobEntry(op, 0, rs_slot=0)
        pipe.mul_slots[0] = entry
        pipe.mul_rs_in_use = 1
        pipe._issue()
        assert entry.issued
    assert pipe.mul_results == set(range(7, 12))
