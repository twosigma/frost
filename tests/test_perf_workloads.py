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

"""DDR workload addresses, memory dependence, and experiment configuration."""

import json
from pathlib import Path
from typing import Any

import pytest

from test_perf_model import model


@pytest.mark.parametrize(
    "name,loads,stores",
    [
        ("ddr_mlp_independent", 16, 0),
        ("ddr_mlp_chase", 16, 0),
        ("ddr_mlp_store", 0, 16),
        ("ddr_bench_seq_read", 512, 0),
        ("ddr_bench_stride_read", 128, 0),
        ("ddr_bench_streams_read", 64, 0),
        ("ddr_bench_streams_aliased_read", 64, 0),
        ("ddr_bench_random_read", 16, 0),
        ("ddr_bench_record_read", 32, 0),
        ("ddr_bench_chase", 8, 0),
        ("ddr_bench_copy", 128, 128),
        ("ddr_bench_write", 0, 128),
    ],
)
def test_kernel_access_counts_and_completion(
    name: str, loads: int, stores: int
) -> None:
    """The scaled loops perform the C source's memory access counts."""
    builder = model.ProgramBuilder()
    ops = model.build_kernel(builder, name, 8, 16)
    assert sum(op.kind == "load" for op in ops) == loads
    assert sum(op.kind == "store" for op in ops) == stores
    assert all(0 <= dep < op.op_id for op in ops for dep in op.depends_on)
    result = model.run_memory_kernel(model.ModelConfig(), name, 8, 16)
    assert result["retired"] == len(ops)
    assert not result["pipeline"]["stats"].get("memory_faults", 0)


def memory_ancestors(ops: list[Any], op: Any) -> set[int]:
    """Find the memory producers on an operation's dependency paths."""
    pending = list(op.depends_on)
    visited: set[int] = set()
    while pending:
        dep = pending.pop()
        if dep not in visited:
            visited.add(dep)
            pending.extend(ops[dep].depends_on)
    return {index for index in visited if ops[index].kind in {"load", "store"}}


def test_chase_dependencies_and_independent_streams() -> None:
    """Each chase address depends on its predecessor; independent loads do not."""
    for name in (
        "ddr_mlp_chase",
        "ddr_bench_chase",
        "ddr_mlp_independent",
        "ddr_bench_random_read",
    ):
        ops = model.build_kernel(model.ProgramBuilder(), name, 8, 16)
        loads = [op for op in ops if op.kind == "load"]
        if name == "ddr_bench_chase":
            # Seed 0x13579bd and the first two address-pattern loads in ddr_bench.c.
            assert [op.data_address for op in loads[:3]] == [
                0x81EBCDE8,
                0x81DA2C38,
                0x81FA91C0,
            ]
        for previous, following in zip(loads, loads[1:]):
            ancestors = memory_ancestors(ops, following)
            if name.endswith("chase"):
                assert previous.op_id in ancestors
            else:
                assert not ancestors


def test_stream_aliases_and_record_sectors() -> None:
    """Check both stream spacings and every pair of words in the sampled records."""
    for name, base, stride in (
        ("ddr_bench_streams_read", 0x81000000, 32 * 1024),
        ("ddr_bench_streams_aliased_read", 0x82800000, 2 * 1024 * 1024),
    ):
        ops = model.build_kernel(model.ProgramBuilder(), name, 8)
        assert [op.data_address for op in ops if op.kind == "load"] == [
            base + stream * stride + offset
            for offset in range(0, 32 * 1024 >> 8, 8)
            for stream in range(4)
        ]

    # Low 16 bits of the first 16 xorshift32 steps in ddr_bench.c's
    # record_read, starting from 0x2468ace. Both loads use the same step.
    records = (
        0x4B61,
        0xF2EA,
        0xB79F,
        0xCFD8,
        0xF867,
        0x1340,
        0xB334,
        0x6C03,
        0x6F22,
        0x2AA1,
        0x523F,
        0xDF24,
        0x4CC7,
        0x50FC,
        0x8543,
        0x6362,
    )
    ops = model.build_kernel(model.ProgramBuilder(), "ddr_bench_record_read", 8)
    loads = [op for op in ops if op.kind == "load"]
    for index, lower, upper in zip(records, loads[::2], loads[1::2], strict=True):
        assert lower.data_address == 0x81800000 + index * 64
        assert upper.data_address == lower.data_address + 32
        assert lower.op_id not in memory_ancestors(ops, upper)


def test_interleaved_random_read_addresses() -> None:
    """Check both streams of random_read from ddr_bench.c at shift eight."""
    # Alternate the low 19 bits after advancing 0x1234567 and 0x89abcdef.
    words = (
        0x5A5A0,
        0x4E964,
        0x3AB44,
        0x38D1C,
        0x64A29,
        0x7DB30,
        0x3E9F4,
        0x3B628,
        0x72146,
        0x64FAF,
        0x34B51,
        0x50C9A,
        0x2F88D,
        0x719B9,
        0x2D36C,
        0x1C6E5,
    )
    ops = model.build_kernel(model.ProgramBuilder(), "ddr_bench_random_read", 8)
    assert [op.data_address for op in ops if op.kind == "load"] == [
        0x81400000 + word * 8 for word in words
    ]


def test_copy_data_dependencies_and_store_addresses() -> None:
    """Copy stores depend on their source load, and the MLP store uses word one."""
    ops = model.build_kernel(model.ProgramBuilder(), "ddr_bench_copy", 8)
    loads = [op for op in ops if op.kind == "load"]
    stores = [op for op in ops if op.kind == "store"]
    offsets = range(0, 256 * 1024 >> 8, 8)
    for offset, load, store in zip(offsets, loads, stores, strict=True):
        assert load.data_address == 0x82000000 + offset
        assert store.data_address == 0x82000000 + 576 * 1024 + offset
        assert load.op_id in memory_ancestors(ops, store)
    ops = model.build_kernel(model.ProgramBuilder(), "ddr_mlp_store", mlp_lines=16)
    assert [op.data_address for op in ops if op.kind == "store"] == [
        0x80600004 + 32 * i for i in range(16)
    ]


def test_configuration_file_sets_nested_controller_fields(tmp_path: Path) -> None:
    """JSON configuration selects channel timing without replacing cache defaults."""
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "axi_id_pool_size": 2,
                "ddr": {
                    "controller": "interleaved",
                    "channels": 2,
                    "cycles_per_line": 4,
                },
            }
        )
    )
    config = model.load_config(path)
    assert config.l1d_mshrs == 8
    assert config.axi_id_pool_size == 2
    assert config.ddr.channels == 2 and config.ddr.latency_cycles == 80
    path.write_text(json.dumps({"ddr": {"channels": 0}}))
    with pytest.raises(ValueError):
        model.load_config(path)


def test_repeated_passes_reuse_data_cache() -> None:
    """A second sequential pass retires its work without another cold fill set."""
    first = model.run_memory_kernel(model.ModelConfig(), "ddr_bench_seq_read", 8)
    twice = model.run_memory_kernel(
        model.ModelConfig(), "ddr_bench_seq_read", 8, passes=2
    )
    assert twice["retired"] == 2 * first["retired"]
    assert twice["cycles"] < 2 * first["cycles"]
    assert (
        twice["memory"]["l1d"]["stats"]["misses"]
        == first["memory"]["l1d"]["stats"]["misses"]
    )


def test_instruction_replay_preserves_zero_addresses_and_dependencies(
    tmp_path: Path,
) -> None:
    """Instruction records preserve real addresses and the supplied dependency graph."""
    path = tmp_path / "instructions.jsonl"
    rows = [
        {"op_id": 0, "kind": "load", "pc": "0x0", "data_address": 0},
        {
            "op_id": 1,
            "kind": "load",
            "pc": "0x4",
            "data_address": "0x80001000",
            "depends_on": [0],
        },
        {
            "op_id": 2,
            "kind": "branch",
            "fetch_address": 8,
            "depends_on": [1],
            "mispredict": True,
        },
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows))
    ops = model.load_trace_ops(path)
    assert ops[0].fetch_address == ops[0].data_address == 0
    assert ops[1].data_address == 0x80001000 and ops[1].depends_on == (0,)
    assert ops[2].kind == "branch" and ops[2].mispredict
    assert len(model.load_trace_ops(path, max_ops=2)) == 2


@pytest.mark.parametrize(
    "record",
    [
        {"event": "dispatch", "uops": 2},
        {"event": "axi_request", "address": 0},
        {"kind": "load", "pc": 0},
        {"kind": "alu", "pc": 0, "depends_on": [0]},
        {"kind": "alu", "pc": 0, "depends_on": [-1]},
        {"kind": "alu", "pc": 0, "op_id": 2},
        {"kind": "divide", "pc": 0},
        {"kind": "branch", "pc": 0, "mispredict": "false"},
    ],
)
def test_replay_rejects_incomplete_or_invented_instructions(
    tmp_path: Path, record: dict[str, Any]
) -> None:
    """Ambiguous records fail instead of fabricating program behavior."""
    path = tmp_path / "invalid.jsonl"
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError):
        model.load_trace_ops(path)


def test_csv_instruction_dependencies(tmp_path: Path) -> None:
    """CSV dependencies refer to earlier instructions and preserve address zero."""
    path = tmp_path / "instructions.csv"
    path.write_text(
        "pc,kind,data_address,depends_on,mispredict\n0,load,0,,false\n4,store,0x80000000,0,false\n"
    )
    ops = model.load_trace_ops(path)
    assert ops[0].data_address == 0
    assert ops[1].kind == "store" and ops[1].depends_on == (0,)


@pytest.mark.parametrize("field", ["op_id", "pc", "data_address", "depends_on"])
@pytest.mark.parametrize("value", [0.5, -0.5, 0.0, True, False])
def test_replay_rejects_noninteger_numeric_fields(
    tmp_path: Path, field: str, value: Any
) -> None:
    """Numeric fields cannot silently change an address or dependency through coercion."""
    path = tmp_path / "invalid.jsonl"
    record = {"op_id": 0, "kind": "load", "pc": 0, "data_address": 0}
    if field == "depends_on":
        following = dict(record, op_id=1, depends_on=[value])
        rows = [record, following]
    else:
        rows = [dict(record, **{field: value})]
    path.write_text("\n".join(json.dumps(row) for row in rows))
    with pytest.raises(ValueError, match="must be integers"):
        model.load_trace_ops(path)
