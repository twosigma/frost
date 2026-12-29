# Copyright (c) 2026 John Goodacre.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""FROST architectural performance model (aligned to FROST platform_top = cpu_top + soc_top).

This is a deterministic, event-driven *architectural performance model*, not an
RTL simulator.  It models the FROST platform composition (``platform_top.sv``):
  - ``FrostPipeline`` models two-wide out-of-order execution and uses
    ``CpuTopMemoryHierarchy`` for L1I, L1D, the 32B-to-64B L2 sector adapter,
    L2 with stream prefetcher, and the default 6-bit-ID, 512-bit (64B) AXI4
    master fabric (``cpu_memory_fabric.sv``).
  - ``SocTopModel`` (``soc_top.sv``): replaceable SoC interconnect and memory
    subsystem consisting of ``soc_axi_slave.sv`` (physical address decode to
    local BRAM/MMIO vs. the default 5-bit-ID whole-line DDR port) and a default single-channel
    512-bit AXI4 DDR endpoint modelled after ``axi_behavioral_memory.sv``.
    ``InterleavedDdrController`` supplies configurable physical channels.

``SocTopPort`` lets callers supply their own SoC model. ``SocTopModel`` also
accepts a replaceable ``DdrController``. Non-RTL-calibrated latencies are
explicit in ``ModelConfig`` / ``SocConfig`` / ``DdrConfig``.

Grounding snapshot: twosigma/frost main @ 410aa8f3e866fffb078fc8f7fd3672866d83d131
(2026-10-22); the coherent L1D, the store drain, the home's prefetch agent,
and MEM_RS and LQ release follow ade0de67. The independent L1D hit path
follows 4d2a20a3 (2026-11-10).  See ``rtl_audit`` for exact
source locations and the boundary between source-proven configuration and
modelling assumptions.

Examples:
  python frost_perf_model.py selftest --out results/frost_perf_selftest.json
  python frost_perf_model.py sweep --out results/frost_perf_sweep.json
  python frost_perf_model.py audit --out results/frost_perf_rtl_alignment.json
  python frost_perf_model.py report --sweep results/frost_perf_sweep.json \
      --out results/FROST_perf_model_report.md
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import heapq
import importlib.util
import json
import math
import random
import statistics
import sys
import time
import zlib
from collections import Counter, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from collections.abc import Callable, Iterable

from memory_workloads import KERNELS, build_kernel
from fetch_frontend import FetchFrontend
from instruction_stream import InstructionStream, read_stream


RTL_COMMIT = "410aa8f3e866fffb078fc8f7fd3672866d83d131"
MODEL_VERSION = "1.0"


def configuration_record(
    value: Any,
    *,
    include_null_write_latency: bool = False,
    include_defaults: bool = False,
) -> dict[str, Any]:
    """Keep default result records stable when optional extensions are absent.

    Suppress newly added disabled opt-in fields. By default also omit a null
    ``write_latency_cycles`` to match core pipeline/controller summaries; pass
    ``include_null_write_latency=True`` from tools whose existing schema
    retains ``"write_latency_cycles": null``. The look-ahead comparison uses
    ``include_defaults`` for its full configuration record.
    """
    record = dataclasses.asdict(value)
    ddr = record.get("ddr", record)
    for option in ("read_credits", "row_hit_rate", "row_miss_cycles"):
        if ddr.get(option) is None:
            ddr.pop(option, None)
    if include_defaults:
        return record
    if not include_null_write_latency and ddr.get("write_latency_cycles") is None:
        ddr.pop("write_latency_cycles", None)
    if ddr.get("service") is None:
        ddr.pop("service", None)
    if record.get("l1d_full_line_stores") is False:
        record.pop("l1d_full_line_stores")
    if record.get("l1d_recall_controller") is False:
        record.pop("l1d_recall_controller")
    if record.get("l2_coherent_home") is False:
        record.pop("l2_coherent_home")
    for option in ("int_rs_age_branch_sched", "int_rs_b2b_port1"):
        if record.get(option) is False:
            record.pop(option)
    return record


def _load_ddr4_service() -> type[Any]:
    """Load Ddr4Service from sibling memory_service.py regardless of sys.path."""
    existing = sys.modules.get("memory_service")
    if existing is not None and hasattr(existing, "Ddr4Service"):
        return existing.Ddr4Service
    module_path = Path(__file__).resolve().parent / "memory_service.py"
    spec = importlib.util.spec_from_file_location(
        "frost_memory_service_local", module_path
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"could not load {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    had_model = "frost_perf_model" in sys.modules
    if not had_model:
        sys.modules["frost_perf_model"] = sys.modules[__name__]
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    finally:
        if not had_model:
            sys.modules.pop("frost_perf_model", None)
    sys.modules["memory_service"] = module
    return module.Ddr4Service


def json_default(value: Any) -> Any:
    """Return a JSON-serializable form of a dataclass, Counter, or Path."""
    if dataclasses.is_dataclass(value):
        return configuration_record(value)
    if isinstance(value, Counter):
        return dict(value)
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"cannot serialize {type(value)!r}")


def dump_json(path: Path, value: Any) -> None:
    """Write value to path as indented JSON with sorted keys, creating its directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, indent=2, sort_keys=True, default=json_default) + "\n",
        encoding="utf-8",
    )


@dataclass(frozen=True)
class DdrConfig:
    """FROST DDR endpoint configuration in *core-clock* cycles.

    Defaults match the single 512-bit (64-byte) AXI4 DDR port on ``soc_top.sv`` and its
    simulation-default ``axi_behavioral_memory.sv`` endpoint (5-bit AXI IDs,
    independent read/write slot pools of ``NUM_SLOTS = max(L2MaxSlots, 8)``,
    configurable fixed latency, optional LFSR latency jitter, and optional
    cross-ID out-of-order completion).
    """

    line_bytes: int = 64
    id_bits: int = 5  # SoC DDR AXI ID width (o_ddr_axi_arid / o_ddr_axi_awid)
    num_slots: int = 8  # queue slots per direction; behavioral DDR applies a floor
    latency_cycles: int = 80  # DDR_MODEL_LATENCY default in soc_top.sv / frost.sv
    write_latency_cycles: int | None = None
    service: dict[str, float] | None = None
    latency_jitter: int = 0  # DDR_MODEL_LATENCY_JITTER default in soc_top.sv
    reorder: bool = False  # DDR_MODEL_REORDER default in soc_top.sv
    jitter_seed: int = 0xACE1  # JITTER_SEED default in axi_behavioral_memory.sv
    controller: str = "behavioral"
    channels: int = 1
    interleave_bytes: int = 64
    cycles_per_line: int = 1
    # Interleaved endpoint hypotheses. The read window spans all channels.
    read_credits: int | None = None
    row_hit_rate: float | None = None
    row_miss_cycles: int | None = None

    def validate(self) -> None:
        """Check the endpoint geometry, service rate, and queue limits."""
        if self.controller not in {"behavioral", "interleaved", "ddr4"}:
            raise ValueError("unknown DDR controller")
        if (self.controller == "ddr4") != (self.service is not None):
            raise ValueError("DDR4 service requires explicit capture parameters")
        if self.channels < 1 or self.num_slots < 1 or self.cycles_per_line < 1:
            raise ValueError(
                "DDR channels, slots, and cycles per line must be positive"
            )
        if self.latency_cycles < 0 or self.latency_jitter < 0 or self.id_bits < 1:
            raise ValueError("invalid DDR latency or ID width")
        if self.write_latency_cycles is not None and self.write_latency_cycles < 0:
            raise ValueError("write latency must be nonnegative")
        if self.line_bytes < 1 or self.interleave_bytes % self.line_bytes:
            raise ValueError("DDR interleave must contain whole lines")
        if self.interleave_bytes < self.line_bytes:
            raise ValueError("DDR interleave must contain at least one line")
        if self.controller in {"behavioral", "ddr4"} and (
            self.channels != 1 or self.cycles_per_line != 1
        ):
            raise ValueError(
                "channel and bandwidth sweeps require the interleaved controller"
            )
        if self.read_credits is not None and (
            type(self.read_credits) is not int
            or not 1 <= self.read_credits <= 1 << self.id_bits
        ):
            raise ValueError("read credits must be an integer fitting the DDR ID width")
        if (self.row_hit_rate is None) != (self.row_miss_cycles is None):
            raise ValueError("row sensitivity requires a hit rate and a miss penalty")
        if self.row_hit_rate is not None and (
            not math.isfinite(self.row_hit_rate) or not 0 <= self.row_hit_rate <= 1
        ):
            raise ValueError("row hit rate must be in [0, 1]")
        if self.row_miss_cycles is not None and (
            type(self.row_miss_cycles) is not int or self.row_miss_cycles <= 0
        ):
            raise ValueError("row miss penalty must be a positive integer")
        if self.controller != "interleaved" and (
            self.read_credits is not None or self.row_hit_rate is not None
        ):
            raise ValueError("read credits and row sensitivity require interleaving")


@dataclass(frozen=True)
class SocConfig:
    """FROST ``soc_top.sv`` + ``soc_axi_slave.sv`` configuration.

    ``soc_axi_slave`` decodes the CPU's physical-address AXI4 master
    with the ID widths in ``ModelConfig``:
      - Cached DDR aperture ``[ddr_base, ddr_base + ddr_bytes)`` forwards whole
        64-byte lines with IDs in ``axi_id_bits`` to the single DDR AXI port
        after subtracting ``ddr_base``.  ``AR`` passes combinationally when
        ``ar_ddr_ok``; ``AW`` captures in ``aw_valid_q`` before presenting to DDR.
      - Local aperture (on-chip BRAM and MMIO devices) serializes through a
        single local request/response port with independent response buffering.
    """

    ddr_base: int = 0x8000_0000  # riscv_pkg::DdrBase
    ddr_bytes: int = 1 << 30  # riscv_pkg::DdrCapacityBytes (1 GiB default)
    bram_base: int = 0x0000_0000
    bram_bytes: int = 256 * 1024  # MEM_SIZE_BYTES (256 KiB on-chip BRAM)
    mmio_base: int = 0x4000_0000  # riscv_pkg::MmioWindowAddr
    mmio_bytes: int = 0x1000_0000
    ddr_aw_register_cycles: int = 1  # aw_valid_q stage in soc_axi_slave.sv
    local_bram_read_cycles: int = 2
    local_bram_write_cycles: int = 2  # soc_top fast_bram: 0 -> 1 -> response
    local_wide_fetch_cycles: int = (
        7  # soc_top: 0 -> 4 -> 1 (four dwords) -> 2 -> response
    )
    local_mmio_cycles: int = 2
    local_turnaround_cycles: int = 0  # optional state-3 response -> state-0 acceptance

    @property
    def phys_addr_bits(self) -> int:
        """Return the width of the modeled direct PMA windows.

        Use ``phys_addr_contract.py`` for the RTL width including DDR aliases.
        """
        limit = max(
            self.ddr_base + self.ddr_bytes,
            self.bram_base + self.bram_bytes,
            self.mmio_base + self.mmio_bytes,
        )
        width = (limit - 1).bit_length() if limit > 1 else 1
        return max(32, width)


@dataclass(frozen=True)
class ModelConfig:
    """FROST ``platform_top.sv`` (``cpu_top`` + ``soc_top``) configuration.

    The modeled baseline uses eight L2 fill slots and an 80-cycle behavioral
    DDR delay. ``RTL_COMMIT`` identifies the historical platform reference.
    """

    name: str = "rtl_baseline"
    # CPU core resource ownership (riscv_pkg.sv / cpu_ooo.sv / tomasulo).
    dispatch_width: int = 2
    retire_width: int = 2
    cdb_width: int = 2
    rob_entries: int = 32
    int_rs_entries: int = 16
    int_rs_issue2_window: int = 8  # CI overrides this with u_int_rs.ISSUE2_WINDOW
    int_rs_age_branch_sched: bool = False  # AGE_BRANCH_SCHED requires a full window
    int_rs_b2b_port1: bool = False  # B2B_PORT1 admits an ALU bypass on port 1
    mul_rs_entries: int = 4  # riscv_pkg::MulRsDepth; one issue port
    checkpoints: int = 12  # riscv_pkg::NumCheckpoints, freed at retirement
    mem_rs_entries: int = 8
    load_queue_entries: int = 8
    store_queue_entries: int = 8
    load_issue_width: int = 1
    alu_issue_width: int = 2
    branch_recovery_cycles: int = 2
    decoded_queue_bundles: int = 4
    cache_normal_memory: bool = True
    l0_cache_depth: int = 256
    normal_fetch_lines: int = 256
    early_load_wakeup: bool = True
    # Cache hierarchy shape (cpu_top.sv / frost_cache_hierarchy.sv).
    l1i_bytes: int = 16 * 1024
    l1d_bytes: int = 128 * 1024
    l2_bytes: int = 2 * 1024 * 1024
    l1i_ways: int = 4
    l1d_ways: int = 4
    l2_ways: int = 4
    l1d_bimodal_insert: bool = True
    l2_bimodal_insert: bool = False
    l1_line_bytes: int = 32
    l2_line_bytes: int = 64
    l1i_mshrs: int = 2
    l1d_mshrs: int = 8
    l1d_id_bits: int = 4
    l1d_wb_slots: int = 2
    l2_mshrs: int = 8
    l2_id_bits: int = 5
    l2_wb_slots: int = 2
    l2_waiters: int = 2
    l2_prefetch: bool = True
    l2_prefetch_distance: int = 8  # L2_PREFETCH_DISTANCE, in 64-byte lines
    l2_prefetch_inflight: int = 3  # L2_PREFETCH_INFLIGHT data identities
    l2_prefetch_streams: int = 4  # coherence_prefetch_agent STREAMS
    prefetch_page_bytes: int = 4096  # look-ahead and prefetch stay in one page
    # Coherent L1D (coherence_l1d.sv): l1d_mshrs is its request-endpoint
    # count. Endpoint 0 serves stores; the others serve load misses, and the
    # highest l1d_lookahead_slots of them may carry stream look-ahead GetS.
    l1d_lookahead_slots: int = (
        2  # model default (RTL PrefetchCount is 4 for eight endpoints)
    )
    # Issue stream hints. The RTL ranks a hint below every read, and a read is
    # ready on nearly every cycle of a sector-adjacent stream, so the board
    # issues few hints (133 for 8192 sequential sectors in simulation); serial
    # lookups, not missing look-ahead, bound the stream, and raising the hint's
    # priority adds 0.3% to sequential reads and costs 14% to 22% at 16- and
    # 32-byte strides in full-SoC simulation. The model's idle controller cycles
    # would credit every sector with a hint, so hints are off unless a study
    # asks for them.
    l1d_lookahead_hints: bool = False
    l1d_lookahead_sectors: int = 8  # look-ahead window past the demand frontier
    l1d_store_records: int = (
        4  # model default (RTL coherence_l1d uses 8 ordered 32-byte records)
    )
    l1d_full_line_stores: bool = (
        False  # opt-in main GetMZero protocol; origin/main default retained
    )
    l1d_recall_controller: bool = (
        False  # opt-in R1/R2 L1D circular slots, buffered hints and ProbeRead
    )
    l2_coherent_home: bool = (
        False  # opt-in R2 CoherentHome recalls, parked requests and 2-reg prefetcher
    )
    l1d_store_lookahead: bool = (
        True  # model lends one load endpoint (RTL lends up to 3 with >=5)
    )
    l1d_read_slots: int = 8  # CPU read slots, including reads waiting on a fill
    l1d_hit_path: bool = True  # coherence_array HIT_PORT beside the controller
    store_drain_cycles: int = 3  # SQ launch interval for cached stores
    coherence_release_cycles: int = 4  # installation or GrantAck to U
    # Pipeline / cache timing abstraction.
    l1_tag_cycles: int = 1  # coherence_array TAG_READ_LATENCY
    l1_data_cycles: int = 2  # coherence_array DATA_READ_LATENCY
    l1_write_cycles: int = 1  # coherence_array DATA_WRITE_LATENCY
    # RTL load microkernels at 4d2a20a3: MEM_RS launch to L1D arrival,
    # ready slot to read response, and read response to registered CDB.
    l1d_request_cycles: int = 1
    l1d_response_cycles: int = 2
    l1d_return_cycles: int = 2
    l2_tag_cycles: int = 3
    l2_data_cycles: int = 6
    # Shared tag-port occupancy, independent of the request's response latency.
    # The historical home array has Tags, Select and Reply phases; studies
    # supply their interval in CPU cycles (or None for 5*clock / 1*clock)
    # without changing a fitted latency.
    l2_lookup_interval_cycles: int | None = 1
    l2_prefetch_room_delay_cycles: int | None = 0
    l2_clock_cycles: int = 1  # prefetch training, issue and room sampling cadence
    cache_fill_cycles: int = 1
    cache_response_cycles: int = 1
    alu_cycles: int = 1
    local_load_pipeline_cycles: int = 0  # measured chase minus SoC port service
    # cpu_top <-> soc_top AXI4 boundary geometry (cpu_memory_fabric.sv / soc_axi_slave.sv).
    axi_data_bytes: int = 64
    cpu_axi_id_bits: int = (
        6  # 6-bit AXI ID at cpu_top master boundary (0..31 cache, 32 data, 34/35 fetch)
    )
    axi_id_bits: int = 5  # 5-bit L2 downstream / board DDR AXI ID width (DdrAxiIdBits)
    axi_id_pool_size: int = 32
    soc: SocConfig = field(default_factory=SocConfig)
    ddr: DdrConfig = field(default_factory=DdrConfig)

    @property
    def l0_hash_lsb(self) -> int:
        """Return the byte-address bit above the L0 doubleword index."""
        return 3 + (self.l0_cache_depth - 1).bit_length()

    def validate(self) -> None:
        """Check the configuration against the RTL's structural limits.

        Raise ValueError for an invalid cache geometry, ID width, line size, or
        DDR setting.
        """
        self.ddr.validate()
        if self.int_rs_age_branch_sched and (
            self.alu_issue_width != 2
            or 0 < self.int_rs_issue2_window < self.int_rs_entries
        ):
            raise ValueError(
                "age scheduling requires two ports and a full INT_RS window"
            )
        for label, size, line, ways in (
            ("L1I", self.l1i_bytes, self.l1_line_bytes, self.l1i_ways),
            ("L1D", self.l1d_bytes, self.l1_line_bytes, self.l1d_ways),
            ("L2", self.l2_bytes, self.l2_line_bytes, self.l2_ways),
        ):
            if (
                size <= 0
                or line <= 0
                or ways <= 0
                or ways & (ways - 1)
                or size % (line * ways)
            ):
                raise ValueError(f"invalid {label} geometry")
            sets_count = size // (line * ways)
            if label == "L2" and (line & (line - 1) or sets_count & (sets_count - 1)):
                raise ValueError("invalid L2 geometry")
        if self.l2_line_bytes % self.l1_line_bytes:
            raise ValueError("L2 line must contain an integral number of L1 lines")
        if self.l1d_full_line_stores and (
            self.l1_line_bytes != 32 or self.l2_line_bytes not in (32, 64)
        ):
            raise ValueError(
                "full-line stores require 32-byte sectors and 32/64-byte home lines"
            )
        if self.l2_coherent_home and not self.l1d_recall_controller:
            raise ValueError(
                "l2_coherent_home requires l1d_recall_controller to service replacement recalls"
            )
        for label, misses, writes, bits in (
            ("L1D", self.l1d_mshrs, self.l1d_wb_slots, self.l1d_id_bits),
            ("L2", self.l2_mshrs, self.l2_wb_slots, self.l2_id_bits),
        ):
            if (
                bits < 2
                or min(misses, writes) < 1
                or max(misses, writes) > 1 << (bits - 1)
            ):
                raise ValueError(f"{label} slots must fit its {{type,slot}} ID width")
        if self.axi_data_bytes != self.l2_line_bytes:
            raise ValueError("the modeled AXI beat is exactly one L2 line")
        if self.cpu_axi_id_bits < max(6, self.axi_id_bits + 1):
            raise ValueError(
                "cpu_memory_fabric requires at least 6 AXI ID bits at the cpu_top boundary"
            )
        if self.axi_id_bits < self.l2_id_bits or self.ddr.id_bits != self.axi_id_bits:
            raise ValueError("DDR AXI IDs must carry each L2 ID without truncation")
        if not 1 <= self.axi_id_pool_size <= 1 << self.axi_id_bits:
            raise ValueError("AXI ID pool must fit the AXI width")
        if self.ddr.line_bytes != self.axi_data_bytes:
            raise ValueError("DDR line_bytes must match the L2/AXI beat width")
        if (
            self.ddr.num_slots <= 0
            or self.ddr.latency_cycles < 0
            or self.ddr.latency_jitter < 0
        ):
            raise ValueError("invalid DDR slot or latency configuration")
        if (
            self.l1d_lookahead_slots < 0
            or self.l1d_lookahead_sectors < 1
            or self.l1d_store_records < 1
            or self.l1d_read_slots < 1
            or self.store_drain_cycles < 1
            or self.l1_write_cycles < 1
            or self.coherence_release_cycles < 0
            or (
                self.l2_lookup_interval_cycles is not None
                and self.l2_lookup_interval_cycles < 1
            )
            or (
                self.l2_prefetch_room_delay_cycles is not None
                and self.l2_prefetch_room_delay_cycles < 0
            )
            or self.l2_clock_cycles < 1
            or min(
                self.l1d_request_cycles,
                self.l1d_response_cycles,
                self.l1d_return_cycles,
            )
            < 0
            or self.l2_prefetch_streams < 1
            or self.l2_prefetch_inflight < 1
            or self.l2_prefetch_distance < 1
        ):
            raise ValueError("invalid look-ahead, store record, or prefetch setting")
        page_sectors = self.prefetch_page_bytes // self.l1_line_bytes
        if (
            self.prefetch_page_bytes % self.l2_line_bytes
            or self.l1d_lookahead_sectors >= page_sectors
            or self.l2_prefetch_distance
            >= self.prefetch_page_bytes // self.l2_line_bytes
        ):
            raise ValueError("look-ahead and prefetch distances must fit in a page")

    @property
    def l1d_lookahead_endpoints(self) -> int:
        """Return the endpoints that may carry stream look-ahead.

        coherence_l1d.sv keeps at least one load endpoint demand-only, so
        three endpoints allow one and fewer allow none.
        """
        return min(self.l1d_lookahead_slots, max(0, self.l1d_mshrs - 2))


def with_config(base: ModelConfig, name: str, **changes: Any) -> ModelConfig:
    """Return a validated copy of base named name, with the given fields changed."""
    data = dataclasses.asdict(base)
    data.update(changes)
    if isinstance(data.get("soc"), dict):
        data["soc"] = SocConfig(**data["soc"])
    if isinstance(data.get("ddr"), dict):
        data["ddr"] = DdrConfig(**data["ddr"])
    value = ModelConfig(**data)
    value = dataclasses.replace(value, name=name)
    value.validate()
    return value


class EventLoop:
    """Small deterministic event loop shared by cpu_top and soc_top."""

    def __init__(self) -> None:
        """Start at cycle 0 with no pending events."""
        self.cycle = 0
        self._sequence = 0
        self._events: list[tuple[int, int, Callable[[], None]]] = []

    def after(self, cycles: int, callback: Callable[[], None]) -> None:
        """Schedule callback the given number of cycles from now."""
        if cycles < 0:
            raise ValueError("cannot schedule an event in the past")
        self._sequence += 1
        heapq.heappush(self._events, (self.cycle + cycles, self._sequence, callback))

    def at(self, cycle: int, callback: Callable[[], None]) -> None:
        """Schedule callback at an absolute cycle, not in the past."""
        if cycle < self.cycle:
            raise ValueError("cannot schedule an event in the past")
        self._sequence += 1
        heapq.heappush(self._events, (cycle, self._sequence, callback))

    def run_ready(self) -> None:
        """Run the events due by the current cycle, earliest first.

        Events that they schedule for the current cycle run too.
        """
        while self._events and self._events[0][0] <= self.cycle:
            _, _, callback = heapq.heappop(self._events)
            callback()

    @property
    def empty(self) -> bool:
        """Return True when no event is pending."""
        return not self._events


@dataclass(frozen=True)
class TransactionId:
    """Model cache/AXI transaction identity encoded as {type, slot}."""

    owner: str
    kind: str  # "fill" maps to type 0; "writeback" maps to type 1.
    slot: int
    bits: int

    def encode(self) -> int:
        """Return the {type, slot} encoding of the ID.

        Raise ValueError for an unknown kind or a slot that does not fit.
        """
        if self.kind not in {"fill", "writeback"}:
            raise ValueError(f"unsupported transaction class {self.kind}")
        type_bit = 0 if self.kind == "fill" else 1
        slot_bits = self.bits - 1
        if self.slot < 0 or self.slot >= (1 << slot_bits):
            raise ValueError(
                f"slot {self.slot} does not fit in {self.bits}-bit {{type,slot}} id"
            )
        return (type_bit << slot_bits) | self.slot

    @classmethod
    def decode(cls, value: int, bits: int, owner: str) -> TransactionId:
        """Return the ID that a {type, slot} value of the given width encodes."""
        slot_bits = bits - 1
        return cls(
            owner,
            "writeback" if value & (1 << slot_bits) else "fill",
            value & ((1 << slot_bits) - 1),
            bits,
        )


Completion = Callable[[bool], None]


@dataclass
class Request:
    """One cache request and the callback that completes it."""

    address: int
    is_write: bool
    source: str
    request_id: Any
    complete: Completion
    maintenance: bool = False
    sector: int = 0
    bytes_size: int = 64
    no_read: bool = False  # GetMZero: ownership of a fully overwritten home line


@dataclass
class CacheLine:
    """The state of one cache way."""

    tag: int | None = None
    valid: bool = False
    dirty: bool = False
    reserved_by: int | None = None
    prefetched: bool = False


@dataclass
class MissStatus:
    """One MSHR: the missing line, the way it reserves, and its requests.

    Generic caches write a dirty victim before or beside the fill.
    CoherentL1d freezes it during grant installation; waiting_for_wb
    tracks that obligation separately from ownership of a writeback slot.
    """

    slot: int
    line_address: int
    set_index: int
    way_index: int
    primary: Request
    waiters: list[Request] = field(default_factory=list)
    write_intent: bool = False
    fill_started: bool = False
    waiting_for_wb: bool = False
    wb_slot: int | None = None
    evicted_line_address: int | None = None
    wb_sent: bool = False
    granted: bool = False
    fill_ok: bool = True
    replacement_touched: bool = False
    recall_pending: bool = False
    recall_started: bool = False
    recall_sector: int = 0
    recall_data_ready: bool = False
    recalled: bool = False
    deferred_fill: bool | None = None
    home_ready: bool = False


class SubmissionPort(Protocol):
    """A lower level that returns False from submit to apply backpressure."""

    def submit(self, request: Request) -> bool:
        """Offer a request; return True if the level accepts it."""
        ...


def l2_set_index(
    address: int,
    line_bytes: int,
    sets_count: int,
    ways: int,
    addr_width: int = 32,
) -> int:
    """Compute the RTL's reversible tag-folded L2 set index (``coherence_l2_index.svh``)."""
    if (
        line_bytes < 1
        or line_bytes & (line_bytes - 1)
        or sets_count < 1
        or sets_count & (sets_count - 1)
        or ways < 1
        or ways & (ways - 1)
    ):
        raise ValueError("hashed L2 indexing requires power-of-two geometry")
    offset_bits = line_bytes.bit_length() - 1
    set_bits = sets_count.bit_length() - 1
    if set_bits == 0:
        return 0
    way_bits = ways.bit_length() - 1
    masked = address & ((1 << addr_width) - 1)
    set_index = (masked >> offset_bits) & ((1 << set_bits) - 1)
    for bit_index in range(set_bits):
        high_bit = offset_bits + set_bits + way_bits + bit_index
        if high_bit >= addr_width:
            break
        set_index ^= ((masked >> high_bit) & 1) << (set_bits - 1 - bit_index)
    return set_index


class CacheLevel:
    """One non-blocking write-back FROST cache (``frost_cache.sv``).

    Preserves static RTL properties: MSHR ownership of a victim way while a fill
    is pending, coalesced same-line reads with bounded waiter seats, separate
    writeback slots, and lower IDs encoded as ``{type, slot}``.
    """

    def __init__(
        self,
        name: str,
        loop: EventLoop,
        lower: SubmissionPort,
        size_bytes: int,
        line_bytes: int,
        ways: int,
        mshr_count: int,
        wb_slots: int,
        waiter_count: int,
        tag_cycles: int,
        data_cycles: int,
        fill_cycles: int,
        response_cycles: int,
        id_bits: int,
        bimodal_insert: bool = False,
        request_observer: Callable[[int], None] | None = None,
        buffered_writeback: bool = False,
        lookup_interval_cycles: int = 1,
        prefetch_room_delay_cycles: int = 0,
        clock_cycles: int = 1,
        hashed_set_index: bool = False,
        addr_width: int = 32,
    ) -> None:
        """Create an empty cache with the given geometry, miss resources, and latencies.

        id_bits is the width of the {type, slot} IDs of its requests to the
        lower level. request_observer, when given, receives the line address
        of each accepted request from the L1D, hit or miss, as the home's
        prefetch agent sees hart GetS and GetM. With buffered_writeback, a
        dirty victim's writeback goes out beside the fill and holds its
        writeback slot until acknowledged, as the home's detached victims
        do; otherwise the fill waits for the writeback. CoherentL1d instead
        starts its acquisition first and freezes the victim during installation.

        lookup_interval_cycles limits shared demand, writeback and prefetch
        lookups without changing their response latency. A nonzero
        prefetch_room_delay_cycles samples fill occupancy at clock_cycles
        boundaries for admission;
        allocation still checks the current free count. These options leave
        same-set claim hazards, engine scheduling and transport queues abstract.
        """
        self.name = name
        if ways < 1 or ways & (ways - 1):
            raise ValueError("cache ways must be a power of two")
        self.loop = loop
        self.lower = lower
        self.size_bytes = size_bytes
        self.line_bytes = line_bytes
        self.ways = ways
        self.sets_count = size_bytes // (line_bytes * ways)
        if hashed_set_index and (
            line_bytes < 1
            or line_bytes & (line_bytes - 1)
            or self.sets_count < 1
            or self.sets_count & (self.sets_count - 1)
        ):
            raise ValueError("hashed set indexing requires power-of-two lines and sets")
        self.hashed_set_index = hashed_set_index
        self.addr_width = addr_width
        self.mshr_count = mshr_count
        self.wb_slots = wb_slots
        self.waiter_count = waiter_count
        self.tag_cycles = tag_cycles
        self.data_cycles = data_cycles
        self.fill_cycles = fill_cycles
        self.response_cycles = response_cycles
        self.id_bits = id_bits
        self.bimodal_insert = bimodal_insert
        self.request_observer = request_observer
        self.buffered_writeback = buffered_writeback
        self.lookup_interval_cycles = lookup_interval_cycles
        self.prefetch_room_delay_cycles = prefetch_room_delay_cycles
        self.clock_cycles = clock_cycles
        self._room_reset_cycle = loop.cycle
        self._prefetch_occupancy: deque[tuple[int, int]] = deque([(loop.cycle, 0)])
        self.sets: dict[int, list[CacheLine]] = {}
        self.mshrs: dict[int, MissStatus] = {}
        self._used_mshr_slots: set[int] = set()
        self._used_wb_slots: set[int] = set()
        self._wb_lines: dict[int, int] = {}  # writeback slot -> line in flight
        self._last_accept_cycle = -lookup_interval_cycles
        self._last_response_cycle = -1
        self.plru: dict[int, int] = {}
        self._insert_lfsr = 0xACE1
        self._insert_cycle = 0
        self.stats: Counter = Counter()

    def _set_and_tag(self, address: int) -> tuple[int, int, int]:
        line = address // self.line_bytes
        set_index = (
            l2_set_index(
                address,
                self.line_bytes,
                self.sets_count,
                self.ways,
                self.addr_width,
            )
            if self.hashed_set_index
            else line % self.sets_count
        )
        return line, set_index, line // self.sets_count

    def _line_address(self, tag: int, set_index: int) -> int:
        encoded = tag * self.sets_count + set_index
        if not self.hashed_set_index:
            return encoded
        _, physical_set, _ = self._set_and_tag(encoded * self.line_bytes)
        return tag * self.sets_count + physical_set

    def _ways(self, set_index: int) -> list[CacheLine]:
        if set_index not in self.sets:
            self.sets[set_index] = [CacheLine() for _ in range(self.ways)]
        return self.sets[set_index]

    def _find(self, set_index: int, tag: int) -> int | None:
        for idx, line in enumerate(self._ways(set_index)):
            if line.valid and line.tag == tag and line.reserved_by is None:
                return idx
        return None

    def _allocate_slot(self, used: set[int], total: int) -> int | None:
        for slot in range(total):
            if slot not in used:
                used.add(slot)
                return slot
        return None

    def _victim(self, set_index: int) -> int | None:
        lines = self._ways(set_index)
        for index, line in enumerate(lines):
            if not line.valid and line.reserved_by is None:
                return index
        available = {
            index for index, line in enumerate(lines) if line.reserved_by is None
        }
        if not available:
            return None
        state = self.plru.get(set_index, 0)
        node, low, half = 1, 0, self.ways // 2
        while half:
            left = any(low <= way < low + half for way in available)
            right = any(low + half <= way < low + 2 * half for way in available)
            go_right = ((state >> (node - 1)) & 1) if left and right else int(right)
            node = 2 * node + go_right
            low += half * go_right
            half //= 2
        return node - self.ways

    def _touch(self, set_index: int, way: int, allocation: bool = False) -> None:
        if allocation and self.bimodal_insert:
            while self._insert_cycle < self.loop.cycle:
                feedback = (
                    (self._insert_lfsr >> 15)
                    ^ (self._insert_lfsr >> 13)
                    ^ (self._insert_lfsr >> 12)
                    ^ (self._insert_lfsr >> 10)
                ) & 1
                self._insert_lfsr = ((self._insert_lfsr << 1) & 0xFFFF) | feedback
                self._insert_cycle += 1
            if self._insert_lfsr & 31:
                self.stats["bimodal_untouched_allocations"] += 1
                return
        state = self.plru.get(set_index, 0)
        node = way + self.ways
        while node > 1:
            bit = node // 2 - 1
            state = (state & ~(1 << bit)) | (int(node % 2 == 0) << bit)
            node //= 2
        self.plru[set_index] = state
        if allocation:
            self.stats["mru_allocations"] += 1

    def submit(self, request: Request) -> bool:
        """Accept a lookup only when the shared tag port is available."""
        accepted = self._submit(request)
        if (
            accepted
            and self.request_observer is not None
            and request.source == "l1d"
            and not request.no_read
        ):
            self.request_observer(request.address // self.line_bytes)
        return accepted

    def _submit(self, request: Request) -> bool:
        if self.loop.cycle < self._last_accept_cycle + self.lookup_interval_cycles:
            self.stats["input_backpressure"] += 1
            return False
        line_address, set_index, tag = self._set_and_tag(request.address)
        hit_way = self._find(set_index, tag)
        if hit_way is not None:
            self._last_accept_cycle = self.loop.cycle
            line = self._ways(set_index)[hit_way]
            self._touch(set_index, hit_way)
            if request.is_write or request.no_read:
                line.dirty = True
            elif line.prefetched:
                self.stats["useful_prefetches"] += 1
            line.prefetched = False
            self.stats["hits"] += 1
            self.loop.after(
                self.tag_cycles + self.data_cycles, lambda: self._respond(request)
            )
            return True

        active = self.mshrs.get(line_address)
        if active is not None:
            if request.is_write and not active.waiters:
                active.write_intent = True
                active.waiters.append(request)
            elif len(active.waiters) < self.waiter_count:
                active.waiters.append(request)
            else:
                self.stats["waiter_backpressure"] += 1
                return False
            self._last_accept_cycle = self.loop.cycle
            self.stats["mshr_merges"] += 1
            return True

        if len(self.mshrs) >= self.mshr_count:
            self.stats["mshr_backpressure"] += 1
            return False
        victim_way = self._victim(set_index)
        if victim_way is None:
            self.stats["reserved_way_backpressure"] += 1
            return False
        slot = next(s for s in range(self.mshr_count) if s not in self._used_mshr_slots)
        return (
            self._allocate_miss(request, line_address, set_index, victim_way, slot)
            is not None
        )

    def _allocate_miss(
        self,
        request: Request,
        line_address: int,
        set_index: int,
        victim_way: int,
        slot: int,
    ) -> MissStatus | None:
        """Reserve victim_way and miss slot for line_address and start the miss.

        Return None, with nothing reserved, when acquisition requires a
        writeback slot and none is free.
        """
        victim = self._ways(set_index)[victim_way]
        needs_wb = victim.valid and victim.dirty
        evicted_line_address = (
            self._line_address(victim.tag, set_index)
            if victim.valid and victim.tag is not None
            else None
        )
        wb_slot: int | None = None
        if self._reserve_writeback_on_miss(slot, needs_wb):
            wb_slot = self._allocate_slot(self._used_wb_slots, self.wb_slots)
            if wb_slot is None:
                self.stats["writeback_backpressure"] += 1
                return None
        self._used_mshr_slots.add(slot)
        self._last_accept_cycle = self.loop.cycle
        victim.reserved_by = slot
        victim.valid = False
        status = MissStatus(
            slot=slot,
            line_address=line_address,
            set_index=set_index,
            way_index=victim_way,
            primary=request,
            write_intent=request.is_write or request.no_read,
            waiting_for_wb=needs_wb,
            wb_slot=wb_slot,
            evicted_line_address=evicted_line_address,
        )
        self.mshrs[line_address] = status
        self._sample_prefetch_room(len(self.mshrs))
        touches = self.stats["mru_allocations"]
        self._touch(set_index, victim_way, allocation=True)
        status.replacement_touched = self.stats["mru_allocations"] != touches
        self.stats["misses"] += 1
        if needs_wb:
            self.stats["dirty_evictions"] += 1
        self.loop.after(self.tag_cycles, lambda status=status: self._begin_miss(status))
        return status

    def _reserve_writeback_on_miss(self, slot: int, dirty: bool) -> bool:
        """Require a victim buffer before a generic cache launches a dirty miss."""
        return dirty

    def prefetch_lookup(self, line_address: int, reserve: int) -> bool:
        """Serve one Prefetch request at the home (``coherence_home.sv``).

        The request takes the lookup port; return False when the port is
        busy this cycle. A resident line keeps its data and updates
        replacement state as any hit does. An absent line starts a fill
        only while more than reserve miss slots are free, two ways of its
        set are available and, for a valid victim, every writeback slot is
        free. Otherwise, or when a fill of the line is in flight, the
        prefetch completes having done nothing; it never waits or retries.
        """
        if self.loop.cycle < self._last_accept_cycle + self.lookup_interval_cycles:
            self.stats["prefetch_port_backpressure"] += 1
            return False
        self._last_accept_cycle = self.loop.cycle
        _, set_index, tag = self._set_and_tag(line_address * self.line_bytes)
        hit_way = self._find(set_index, tag)
        if hit_way is not None:
            self._touch(set_index, hit_way)
            self.stats["prefetch_resident"] += 1
            return True
        if line_address in self.mshrs:
            self.stats["prefetch_in_flight"] += 1
            return True
        lines = self._ways(set_index)
        available = sum(line.reserved_by is None for line in lines)
        victim_way = self._victim(set_index)
        free_wb = (
            self._free_wb_sample()
            if isinstance(self, CoherentHome)
            else self.wb_slots - len(self._used_wb_slots)
        )
        if (
            self.mshr_count - len(self.mshrs) <= reserve
            or available < 2
            or victim_way is None
            or (lines[victim_way].valid and free_wb < min(2, self.wb_slots))
        ):
            self.stats["prefetch_declined"] += 1
            return True
        request = Request(
            address=line_address * self.line_bytes,
            is_write=False,
            source="prefetch",
            request_id=("prefetch", line_address),
            complete=lambda _ok: None,
            bytes_size=self.line_bytes,
        )
        slot = next(s for s in range(self.mshr_count) if s not in self._used_mshr_slots)
        if self._allocate_miss(request, line_address, set_index, victim_way, slot):
            self.stats["prefetch_fills"] += 1
        return True

    def _begin_miss(self, status: MissStatus) -> None:
        if self.mshrs.get(status.line_address) is not status:
            return
        if status.waiting_for_wb and not status.wb_sent:
            if not self._send_writeback(status):
                self.loop.after(1, lambda status=status: self._begin_miss(status))
                return
            if not self.buffered_writeback:
                return
        self._send_fill(status)

    def _send_writeback(self, status: MissStatus) -> bool:
        """Offer the frozen victim, retaining its slot until acknowledgement."""
        assert status.wb_slot is not None
        wb_id = TransactionId(self.name, "writeback", status.wb_slot, self.id_bits)
        evicted_line_address = self._evicted_line_address(status)
        wb = Request(
            address=evicted_line_address * self.line_bytes,
            is_write=True,
            source=f"{self.name}_writeback",
            request_id=wb_id,
            complete=lambda _ok, status=status: self._writeback_done(status),
            bytes_size=self.line_bytes,
        )
        if not self.lower.submit(wb):
            self.stats["downstream_backpressure"] += 1
            return False
        status.wb_sent = True
        self._wb_lines[status.wb_slot] = evicted_line_address
        return True

    def _send_fill(self, status: MissStatus) -> None:
        """Offer the acquisition independently of a victim's transport state."""
        if status.fill_started:
            return
        if self.name == "l2" and status.primary.no_read:
            status.fill_started = True
            self.stats["zero_fills"] += 1
            self.loop.after(self.clock_cycles, lambda: self._fill_done(status, True))
            return
        fill_id = TransactionId(self.name, "fill", status.slot, self.id_bits)
        request = Request(
            address=status.line_address * self.line_bytes,
            is_write=False,
            source=self.name,
            request_id=fill_id,
            complete=lambda ok, status=status: self._fill_done(status, ok),
            bytes_size=self.line_bytes,
            no_read=status.primary.no_read,
        )
        if not self.lower.submit(request):
            self.stats["downstream_backpressure"] += 1
            self.loop.after(1, lambda status=status: self._begin_miss(status))
            return
        status.fill_started = True
        self.stats["fills_issued"] += 1

    def _evicted_line_address(self, status: MissStatus) -> int:
        assert status.evicted_line_address is not None
        return status.evicted_line_address

    def _writeback_done(self, status: MissStatus) -> None:
        if (
            not self.buffered_writeback
            and self.mshrs.get(status.line_address) is not status
        ):
            return
        status.waiting_for_wb = False
        assert status.wb_slot is not None
        self._used_wb_slots.remove(status.wb_slot)
        self._wb_lines.pop(status.wb_slot, None)
        self.stats["writebacks_completed"] += 1
        if not self.buffered_writeback:
            self._begin_miss(status)

    def _fill_done(self, status: MissStatus, ok: bool) -> None:
        if self.mshrs.get(status.line_address) is not status:
            return
        self.loop.after(
            self.fill_cycles,
            lambda status=status, ok=ok: self._install_and_respond(status, ok),
        )

    def _install_and_respond(self, status: MissStatus, ok: bool) -> None:
        if self.mshrs.get(status.line_address) is not status:
            return
        _, _, tag = self._set_and_tag(status.line_address * self.line_bytes)
        line = self._ways(status.set_index)[status.way_index]
        line.tag = tag
        line.valid = ok
        line.dirty = status.write_intent
        line.reserved_by = None
        line.prefetched = status.primary.source == "prefetch"
        responses = [status.primary] + status.waiters
        del self.mshrs[status.line_address]
        self._used_mshr_slots.remove(status.slot)
        self._sample_prefetch_room(len(self.mshrs))
        for response in responses:
            self._respond(response, ok)

    def _sample_prefetch_room(self, occupied: int) -> None:
        """Retain occupancy history until its next home-clock observation."""
        if self.prefetch_room_delay_cycles:
            if self._prefetch_occupancy[-1][0] == self.loop.cycle:
                self._prefetch_occupancy[-1] = (self.loop.cycle, occupied)
            else:
                self._prefetch_occupancy.append((self.loop.cycle, occupied))
            self._room_sample()

    def _room_sample(self) -> int:
        sample = self.loop.cycle - self.prefetch_room_delay_cycles
        sample -= sample % self.clock_cycles
        # Keep the last value at or before the sampled edge, plus newer
        # changes. A dip wholly between home edges is never observed.
        while (
            len(self._prefetch_occupancy) > 1
            and self._prefetch_occupancy[1][0] <= sample
        ):
            self._prefetch_occupancy.popleft()
        return sample

    def prefetch_room(self, reserve: int) -> bool:
        """Return the sampled room indication used by prefetch admission."""
        occupied = len(self.mshrs)
        if self.prefetch_room_delay_cycles:
            if self._room_sample() < self._room_reset_cycle:
                return False
            occupied = self._prefetch_occupancy[0][1]
        return self.mshr_count - occupied > reserve

    def _respond(self, request: Request, ok: bool = True) -> None:
        response_cycle = max(
            self.loop.cycle + self.response_cycles, self._last_response_cycle + 1
        )
        self._last_response_cycle = response_cycle
        self.loop.at(response_cycle, lambda: request.complete(ok))

    def occupancy(self) -> dict[str, int]:
        """Return the numbers of busy MSHRs and writeback slots."""
        return {"mshrs": len(self.mshrs), "writeback_slots": len(self._used_wb_slots)}


class CoherentHome(CacheLevel):
    """Home admission, parked requests and two-sector replacement recalls.

    D acceptance trains the stream before tag service. A valid victim owns
    a writeback slot through Recall and Detach even when clean. Memory reads
    overlap recalls; dirty victims drain only after both replies and the row
    read have completed. No elapsed-time estimate releases a clean slot.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Keep request acceptance separate from the shared lookup port."""
        super().__init__(*args, **kwargs)
        # D capture, predecessor register, work selection, engine Lookup,
        # tag selection, three tag-read stages and Select/Reply. The prefetch
        # partition adds its registered work selector. Existing hit latency
        # includes this path; split it without changing its calibrated total.
        hit_cycles = self.tag_cycles + self.data_cycles
        self.request_cycles = 9 * self.clock_cycles
        self.prefetch_request_cycles = 10 * self.clock_cycles
        self.data_cycles = max(0, hit_cycles - self.request_cycles)
        self.tag_cycles = 0
        self.l1d: CoherentL1d | None = None
        self.lookups: deque[tuple[Request, int | None, Completion | None]] = deque()
        self._home_scheduled = False
        self._accepted_edge = -2 * self.clock_cycles
        self._engine_count = 0
        self._home_live: dict[Any, Request] = {}
        self._prefetch_nofill: dict[int, tuple[int, bool]] = {}
        self._prefetch_dispatched: set[int] = set()
        self._wb_history: deque[tuple[int, int]] = deque([(self.loop.cycle, 0)])
        self._dma_service: dict[Any, dict[str, Any]] = {}

    def _edge(self, cycle: int) -> int:
        return (
            (cycle + self.clock_cycles - 1) // self.clock_cycles
        ) * self.clock_cycles

    def submit(self, request: Request) -> bool:
        """Accept a D into a result engine, independent of fill/writeback room."""
        if (
            self._engine_count >= 8
            or self.loop.cycle < self._accepted_edge + 2 * self.clock_cycles
        ):
            self.stats["input_backpressure"] += 1
            return False
        self._accepted_edge = self._edge(self.loop.cycle)
        self._engine_count += 1
        if not request.is_write or request.source == "dma":
            self._home_live[request.request_id] = request
            line = request.address // self.line_bytes
            for key, (predicted, nofill) in list(self._prefetch_nofill.items()):
                if predicted == line and key not in self._prefetch_dispatched:
                    self._prefetch_nofill[key] = (predicted, True)
        if (
            self.request_observer is not None
            and request.source == "l1d"
            and not request.no_read
        ):
            self.request_observer(request.address // self.line_bytes)
        self.loop.at(
            self._accepted_edge + self.request_cycles,
            lambda: self._enqueue(request, None, None),
        )
        return True

    def accept_prefetch(self, line: int, reserve: int, complete: Completion) -> bool:
        """Take a prefetch D and return its GrantAck after its single decision."""
        if (
            self._engine_count >= 8
            or self.loop.cycle < self._accepted_edge + 2 * self.clock_cycles
        ):
            return False
        self._accepted_edge = self._edge(self.loop.cycle)
        self._engine_count += 1
        request = Request(
            line * self.line_bytes,
            False,
            "prefetch",
            ("prefetch", line),
            lambda _ok: None,
            bytes_size=self.line_bytes,
        )
        self._prefetch_nofill[id(request)] = (
            line,
            any(
                live.address // self.line_bytes == line
                for live in self._home_live.values()
            ),
        )
        self.loop.at(
            self._accepted_edge + self.prefetch_request_cycles,
            lambda: self._enqueue(request, reserve, complete),
        )
        return True

    def _enqueue(
        self, request: Request, reserve: int | None, complete: Completion | None
    ) -> None:
        if reserve is not None:
            self._prefetch_dispatched.add(id(request))
        self.lookups.append((request, reserve, complete))
        self._schedule_home()

    def _schedule_home(self) -> None:
        if not self._home_scheduled:
            self._home_scheduled = True
            self.loop.at(
                max(
                    self._edge(self.loop.cycle),
                    self._last_accept_cycle + self.lookup_interval_cycles,
                ),
                self._lookup,
            )

    def _lookup(self) -> None:
        self._home_scheduled = False
        if not self.lookups:
            return
        request, reserve, complete = self.lookups.popleft()
        if reserve is None:
            pinned = any(
                state["line"] == request.address // self.line_bytes
                and identity != request.request_id
                for identity, state in self._dma_service.items()
            )
            if pinned or request.address // self.line_bytes in self._wb_lines.values():
                accepted = False
                self.stats["victim_owner_retries"] += 1
            else:
                accepted = super()._submit(request)
        else:
            _, nofill = self._prefetch_nofill.pop(id(request))
            self._prefetch_dispatched.remove(id(request))
            if nofill:
                self.stats["prefetch_nofill"] += 1
            accepted = self.prefetch_lookup(
                request.address // self.line_bytes,
                self.mshr_count if nofill else reserve,
            )
        # An unsuccessful demand retries through the shared array. A prefetch
        # always completes at this decision, including blocked and declined lines.
        self._last_accept_cycle = self.loop.cycle
        if accepted:
            self._engine_count -= 1
            status = self.mshrs.get(request.address // self.line_bytes)
            if request.source == "dma" and (status is None or status.home_ready):
                self._start_dma_service(request)
            if status is not None and status.home_ready and request in status.waiters:
                status.waiters.remove(request)
                if not status.waiters:
                    self.loop.after(self.clock_cycles, lambda: self._free_fill(status))
            if complete is not None:
                complete(True)
        else:
            self.lookups.append((request, reserve, complete))
            self.stats["lookup_retries"] += 1
        if self.lookups:
            self._schedule_home()

    def release_request(self, identity: Any) -> None:
        """Release the admitted demand's ownership when its endpoint takes U."""
        self._home_live.pop(identity, None)
        state = self._dma_service.pop(identity, None)
        if state is not None:
            self._ways(state["set"])[state["way"]].reserved_by = None

    def _start_dma_service(self, request: Request) -> None:
        """Probe every DMA sector, including absent L1 copies, and retain its pin."""
        if request.request_id in self._dma_service:
            return
        assert self.l1d is not None
        address, index, tag = self._set_and_tag(request.address)
        way = self._find(index, tag)
        assert way is not None
        sector, l1_index, l1_tag = self.l1d._set_and_tag(request.address)
        if (
            any(line.valid and line.tag == l1_tag for line in self.l1d._ways(l1_index))
            or self.l1d._record_holds(sector)
            or self.l1d._wb_holds(sector)
            or sector in self.l1d._endpoint_lines.values()
        ):
            raise NotImplementedError("DMA replay requires disjoint L1D buffers")
        state = dict(
            line=address,
            set=index,
            way=way,
            data=False,
            probe=False,
            finishing=False,
            ok=True,
        )
        self._dma_service[request.request_id] = state
        # The engine pins a resident image through C/U. A fill's image is
        # already installed before its parked DMA request starts this service.
        self._ways(index)[way].reserved_by = -1

        def replied(dirty: bool) -> None:
            assert not dirty  # disjoint-buffer contract checked above
            state["probe"] = True
            self._finish_dma_service(request)

        self.stats["dma_probes"] += 1
        # Resident decision to accepted P: two home edges in the probe.
        # With an absent sector Snapshot and Invalidate both return a clean
        # tag reply; the latter's clean admission cut finishes before it.
        self.loop.after(
            2 * self.clock_cycles,
            lambda: self.l1d.offer_probe(request.address, replied),
        )

    def _finish_dma_service(self, request: Request) -> None:
        state = self._dma_service[request.request_id]
        if not state["data"] or not state["probe"] or state["finishing"]:
            return
        state["finishing"] = True
        # Read R-to-G is two edges. A write also traverses update selection,
        # array update and result selection: R/W/I/G spans 2 + 3 + 2 edges.
        stages = 7 if request.is_write else 2
        self.loop.after(
            stages * self.clock_cycles,
            lambda: super(CoherentHome, self)._respond(request, state["ok"]),
        )

    def _respond(self, request: Request, ok: bool = True) -> None:
        if request.source == "dma":
            self._start_dma_service(request)
            state = self._dma_service[request.request_id]
            state["data"], state["ok"] = True, ok
            self._finish_dma_service(request)
            return
        super()._respond(request, ok)
        if request.source != "l1d":
            self.loop.after(
                self.response_cycles + self.clock_cycles,
                lambda: self.release_request(request.request_id),
            )

    def _sample_wb(self) -> None:
        state = (self.loop.cycle + self.clock_cycles, len(self._used_wb_slots))
        if self._wb_history[-1][0] == state[0]:
            self._wb_history[-1] = state
        else:
            self._wb_history.append(state)

    def _free_wb_sample(self) -> int:
        edge = self._edge(self.loop.cycle) - self.clock_cycles
        while len(self._wb_history) > 1 and self._wb_history[1][0] <= edge:
            self._wb_history.popleft()
        return self.wb_slots - self._wb_history[0][1]

    def _allocate_miss(
        self,
        request: Request,
        line_address: int,
        set_index: int,
        victim_way: int,
        slot: int,
    ) -> MissStatus | None:
        victim = self._ways(set_index)[victim_way]
        valid = victim.valid
        clean_slot = None
        if valid and not victim.dirty:
            clean_slot = self._allocate_slot(self._used_wb_slots, self.wb_slots)
            if clean_slot is None:
                self.stats["writeback_backpressure"] += 1
                return None
        status = super()._allocate_miss(
            request, line_address, set_index, victim_way, slot
        )
        if status is None:
            if clean_slot is not None:
                self._used_wb_slots.remove(clean_slot)
            return None
        if valid:
            status.recall_pending = True
            if clean_slot is not None:
                status.wb_slot = clean_slot
                self.stats["clean_recall_allocations"] += 1
            assert status.wb_slot is not None
            self._wb_lines[status.wb_slot] = self._evicted_line_address(status)
            self._sample_wb()
        return status

    def _begin_miss(self, status: MissStatus) -> None:
        if self.mshrs.get(status.line_address) is not status:
            return
        self._send_fill(status)
        if status.recall_pending:
            if not status.recall_started:
                status.recall_started = True
                # FillRecall offers row read and P concurrently. Each arbiter
                # registers its selection before the consumer takes it.
                self.loop.at(
                    self._edge(self.loop.cycle) + 2 * self.clock_cycles,
                    lambda: self._offer_recall(status),
                )
                self.loop.at(
                    self._edge(self.loop.cycle) + 9 * self.clock_cycles,
                    lambda: self._recall_row(status),
                )
        elif status.waiting_for_wb and not status.wb_sent:
            if not self._send_writeback(status):
                self.loop.after(self.clock_cycles, lambda: self._begin_miss(status))

    def _send_fill(self, status: MissStatus) -> None:
        """GetMZero starts with its image complete; victim recalls still run."""
        if not status.primary.no_read:
            super()._send_fill(status)
        elif not status.fill_started:
            status.fill_started = True
            self.stats["zero_fills"] += 1
            # fill_zero_alloc sets done; zero_clear clears the image next edge.
            self.loop.after(self.clock_cycles, lambda: self._fill_done(status, True))

    def _offer_recall(self, status: MissStatus) -> None:
        assert self.l1d is not None and status.evicted_line_address is not None
        self.stats["recall_probes"] += 1
        address = (
            status.evicted_line_address * self.line_bytes + 32 * status.recall_sector
        )
        self.l1d.offer_probe(address, lambda dirty: self._recall_reply(status, dirty))

    def _recall_row(self, status: MissStatus) -> None:
        status.recall_data_ready = True
        self._recall_done(status)

    def _recall_reply(self, status: MissStatus, dirty: bool) -> None:
        status.waiting_for_wb |= dirty
        # R is sampled by the home; RecallDone is a distinct registered phase.
        self.loop.at(
            self._edge(self.loop.cycle) + self.clock_cycles,
            lambda: self._recall_done(status, reply=True),
        )

    def _recall_done(self, status: MissStatus, reply: bool = False) -> None:
        if reply:
            status.recall_sector += 1
            if status.recall_sector < self.line_bytes // 32:
                self.loop.after(
                    2 * self.clock_cycles, lambda: self._offer_recall(status)
                )
                return
        if status.recall_sector == self.line_bytes // 32 and status.recall_data_ready:
            status.recall_sector += 1
            self.loop.after(self.clock_cycles, lambda: self._detach(status))

    def _detach(self, status: MissStatus) -> None:
        """Freeze a dirty victim or free a clean slot at FillDetach."""
        assert status.wb_slot is not None
        status.recall_pending = False
        status.recalled = True
        self.stats["recall_detaches"] += 1
        if not status.waiting_for_wb:
            self._used_wb_slots.remove(status.wb_slot)
            self._wb_lines.pop(status.wb_slot)
            status.wb_slot = None
            self._sample_wb()
        self._begin_miss(status)
        # Invalidate, update-arbiter selection and tag update precede FillMemory.
        self.loop.after(6 * self.clock_cycles, lambda: self._recall_memory(status))

    def _recall_memory(self, status: MissStatus) -> None:
        status.recalled = False
        if status.deferred_fill is not None:
            super()._fill_done(status, status.deferred_fill)
            status.deferred_fill = None

    def _fill_done(self, status: MissStatus, ok: bool) -> None:
        if status.recall_pending or status.recalled:
            status.deferred_fill = ok
        else:
            super()._fill_done(status, ok)

    def _install_and_respond(self, status: MissStatus, ok: bool) -> None:
        """Forward the primary; wake parked readers for a new tag/data service."""
        if self.mshrs.get(status.line_address) is not status:
            return
        line = self._ways(status.set_index)[status.way_index]
        line.tag = status.line_address // self.sets_count
        line.valid, line.dirty, line.reserved_by = ok, status.write_intent, None
        line.prefetched = status.primary.source == "prefetch"
        status.home_ready = True
        if status.primary.source != "prefetch":
            self._respond(status.primary, ok)
        if not ok:
            for request in status.waiters:
                self._respond(request, False)
            status.waiters.clear()
        if not status.waiters:
            self.loop.after(self.clock_cycles, lambda: self._free_fill(status))
        else:
            for request in status.waiters:
                self._engine_count += 1
                self.loop.after(
                    self.clock_cycles,
                    lambda request=request: self._enqueue(request, None, None),
                )
            self.stats["parked_relookups"] += len(status.waiters)

    def _free_fill(self, status: MissStatus) -> None:
        if self.mshrs.get(status.line_address) is status:
            del self.mshrs[status.line_address]
            self._used_mshr_slots.remove(status.slot)
            self._sample_prefetch_room(len(self.mshrs))

    def _writeback_done(self, status: MissStatus) -> None:
        super()._writeback_done(status)
        self._sample_wb()


class LineSizeAdapter:
    """Models the 32-byte L1 to 64-byte L2 sector adapter in ``frost_cache_hierarchy.sv``."""

    def __init__(
        self, lower: SubmissionPort, up_line_bytes: int, down_line_bytes: int
    ) -> None:
        """Forward requests for up_line_bytes lines as down_line_bytes lines."""
        self.lower = lower
        self.up_line_bytes = up_line_bytes
        self.down_line_bytes = down_line_bytes
        self.stats: Counter = Counter()

    def submit(self, request: Request) -> bool:
        """Forward a request as a request for its whole lower line.

        Return the lower level's answer, and count the sector it selects.
        """
        self.stats["requests"] += 1
        sector = (request.address % self.down_line_bytes) // self.up_line_bytes
        forwarded = dataclasses.replace(
            request, sector=sector, bytes_size=self.down_line_bytes
        )
        accepted = self.lower.submit(forwarded)
        if accepted:
            self.stats[f"sector_{sector}"] += 1
        else:
            self.stats["backpressure"] += 1
        return accepted


@dataclass
class AxiTransaction:
    """Single-beat AXI4 transaction crossing ``cpu_top`` -> ``soc_top`` or ``soc_top`` -> DDR."""

    address: int
    is_write: bool
    transaction_id: TransactionId
    complete: Completion
    source: str
    axi_id: int = -1
    bytes_size: int = 64

    def __post_init__(self) -> None:
        """Take the AXI ID from the transaction ID when none is given."""
        if self.axi_id == -1:
            self.axi_id = self.transaction_id.encode()


class DdrController(Protocol):
    """Protocol for the single-port DDR endpoint behind ``soc_top``."""

    def submit(self, transaction: AxiTransaction) -> bool:
        """Offer a transaction; return True if the controller accepts it."""
        ...

    def summary(self) -> dict[str, Any]:
        """Return the controller's configuration and statistics."""
        ...


class SocTopPort(Protocol):
    """Protocol for ``soc_top`` attached to ``cpu_top``'s AXI4 master interface."""

    def submit_axi(self, transaction: AxiTransaction) -> bool:
        """Offer a transaction from cpu_top; return True if soc_top accepts it."""
        ...

    def summary(self) -> dict[str, Any]:
        """Return soc_top's configuration and statistics."""
        ...


class SingleChannelDdrController:
    """FROST single-channel 512-bit AXI4 DDR model (``axi_behavioral_memory.sv``).

    Models the single board/simulation DDR AXI4 slave in ``soc_top.sv``:
      - One 512-bit (64-byte) AXI4 port with 5-bit AXI IDs (``0..31``).
      - Independent read and write pending-transaction slot pools of size
        ``effective_slots = max(config.num_slots, l2_mshrs, l2_wb_slots)``
        (matching ``DdrModelSlots`` in ``soc_top.sv``).
      - Free-running 16-bit LFSR (``x^16 + x^14 + x^13 + x^11 + 1``, seeded with
        ``JITTER_SEED``) for deterministic latency jitter and optional cross-ID
        reordering.
      - With ``reorder=False`` (default), each channel (read and write) completes
        strictly in issue order once the oldest pending transaction's countdown
        reaches zero.  With ``reorder=True``, the oldest transaction whose
        countdown has elapsed completes first.
    """

    def __init__(
        self,
        loop: EventLoop,
        config: DdrConfig,
        l2_mshrs: int = 4,
        l2_wb_slots: int = 2,
    ) -> None:
        """Create an idle controller.

        Each channel's slot pool covers the configured slots, the L2's miss
        and writeback slots, and at least eight.
        """
        self.loop = loop
        self.config = config
        l2_max_slots = max(l2_mshrs, l2_wb_slots)
        self.effective_slots = max(config.num_slots, l2_max_slots, 8)
        self._rd_queue: deque[tuple[int, int, AxiTransaction]] = deque()
        self._wr_queue: deque[tuple[int, int, AxiTransaction]] = deque()
        self._inflight_rd_ids: set[int] = set()
        self._inflight_wr_ids: set[int] = set()
        self._rd_seq = 0
        self._wr_seq = 0
        self._lfsr = (config.jitter_seed & 0xFFFF) or 0xACE1
        self._lfsr_cycle = 0
        self._pump_cycle: int | None = None
        self.stats: Counter = Counter()

    def _advance_lfsr_to(self, target_cycle: int) -> None:
        while self._lfsr_cycle < target_cycle:
            feedback = (
                ((self._lfsr >> 15) & 1)
                ^ ((self._lfsr >> 13) & 1)
                ^ ((self._lfsr >> 12) & 1)
                ^ ((self._lfsr >> 10) & 1)
            )
            self._lfsr = ((self._lfsr << 1) & 0xFFFF) | feedback
            self._lfsr_cycle += 1

    def _sample_latency(self, is_write: bool = False) -> int:
        self._advance_lfsr_to(self.loop.cycle)
        jitter = (
            (self._lfsr % (self.config.latency_jitter + 1))
            if self.config.latency_jitter > 0
            else 0
        )
        reorder_spread = ((self._lfsr >> 13) & 0x7) if self.config.reorder else 0
        latency = self.config.latency_cycles
        if is_write and self.config.write_latency_cycles is not None:
            latency = self.config.write_latency_cycles
        return max(1, latency + jitter + reorder_spread)

    def submit(self, transaction: AxiTransaction) -> bool:
        """Queue a transaction to complete after a sampled latency.

        Return False when its channel's slots are full or its ID is already
        in flight. Raise ValueError for a transfer that is not one line or
        an ID wider than the DDR port's.
        """
        if transaction.bytes_size != self.config.line_bytes:
            raise ValueError(
                f"DDR port requires {self.config.line_bytes}-byte single-beat line transactions"
            )
        if transaction.axi_id < 0 or transaction.axi_id >= (1 << self.config.id_bits):
            raise ValueError(
                f"AXI ID {transaction.axi_id} exceeds {self.config.id_bits}-bit DDR AXI ID width"
            )

        if transaction.is_write:
            if len(self._wr_queue) >= self.effective_slots:
                self.stats["queue_backpressure"] += 1
                self.stats["write_slot_backpressure"] += 1
                return False
            if transaction.axi_id in self._inflight_wr_ids:
                self.stats["duplicate_id_backpressure"] += 1
                return False
            ready_cycle = self.loop.cycle + (
                self._sample_latency()
                if self.config.write_latency_cycles is None
                else self._sample_latency(is_write=True)
            )
            self._wr_seq += 1
            self._wr_queue.append((ready_cycle, self._wr_seq, transaction))
            self._inflight_wr_ids.add(transaction.axi_id)
            self.stats["accepted"] += 1
            self.stats["writes"] += 1
        else:
            if len(self._rd_queue) >= self.effective_slots:
                self.stats["queue_backpressure"] += 1
                self.stats["read_slot_backpressure"] += 1
                return False
            if transaction.axi_id in self._inflight_rd_ids:
                self.stats["duplicate_id_backpressure"] += 1
                return False
            ready_cycle = self.loop.cycle + self._sample_latency()
            self._rd_seq += 1
            self._rd_queue.append((ready_cycle, self._rd_seq, transaction))
            self._inflight_rd_ids.add(transaction.axi_id)
            self.stats["accepted"] += 1
            self.stats["reads"] += 1

        self._schedule_pump()
        return True

    def _next_ready_cycle(self) -> int | None:
        candidates: list[int] = []
        if self._rd_queue:
            if self.config.reorder:
                candidates.append(min(item[0] for item in self._rd_queue))
            else:
                candidates.append(self._rd_queue[0][0])
        if self._wr_queue:
            if self.config.reorder:
                candidates.append(min(item[0] for item in self._wr_queue))
            else:
                candidates.append(self._wr_queue[0][0])
        return min(candidates) if candidates else None

    def _schedule_pump(self) -> None:
        next_cycle = self._next_ready_cycle()
        if next_cycle is None:
            return
        target = max(self.loop.cycle + 1, next_cycle)
        if self._pump_cycle is not None and self._pump_cycle <= target:
            return
        self._pump_cycle = target

        def pump_if_current() -> None:
            if self._pump_cycle == target:
                self._pump()

        self.loop.at(target, pump_if_current)

    def _pop_ready(
        self, queue: deque[tuple[int, int, AxiTransaction]]
    ) -> AxiTransaction | None:
        if not queue:
            return None
        if not self.config.reorder:
            ready_cycle, _, tx = queue[0]
            if ready_cycle <= self.loop.cycle:
                queue.popleft()
                return tx
            return None
        for idx, (ready_cycle, _seq, tx) in enumerate(queue):
            if ready_cycle <= self.loop.cycle:
                del queue[idx]
                return tx
        return None

    def _pump(self) -> None:
        self._pump_cycle = None
        rd_tx = self._pop_ready(self._rd_queue)
        if rd_tx is not None:
            self._inflight_rd_ids.discard(rd_tx.axi_id)
            self.stats["completed"] += 1
            self.stats["read_completed"] += 1
            rd_tx.complete(True)

        wr_tx = self._pop_ready(self._wr_queue)
        if wr_tx is not None:
            self._inflight_wr_ids.discard(wr_tx.axi_id)
            self.stats["completed"] += 1
            self.stats["write_completed"] += 1
            wr_tx.complete(True)

        if self._rd_queue or self._wr_queue:
            self._schedule_pump()

    def summary(self) -> dict[str, Any]:
        """Return the configuration, slot count, statistics, and queued transactions."""
        return {
            "kind": "frost_single_channel_axi_ddr",
            "configuration": configuration_record(self.config),
            "effective_slots": self.effective_slots,
            "stats": dict(self.stats),
            "inflight_reads": len(self._rd_queue),
            "inflight_writes": len(self._wr_queue),
        }


class InterleavedDdrController:
    """Address-interleaved memory with bounded queues and a shared AXI port.

    Each physical channel has separate read and write queues of num_slots
    entries. Reads and writes share its data bandwidth. One line completes
    every cycles_per_line cycles after its latency has elapsed. The AXI
    return port carries at most one read response and one write response
    per cycle across all channels.

    An optional read window counts accepted reads until their response. The
    row sensitivity input classifies each read by its address and adds a
    penalty on a miss. It estimates latency sensitivity without bank state.
    """

    def __init__(self, loop: EventLoop, config: DdrConfig) -> None:
        """Create empty channel queues and deterministic latency sampling."""
        config.validate()
        self.loop = loop
        self.config = config
        self.queues: list[list[tuple[int, int, AxiTransaction]]] = [
            [] for _ in range(2 * config.channels)
        ]
        self.next_service = [0] * config.channels
        self.inflight: set[tuple[bool, int]] = set()
        self.sequence = 0
        self.scheduled = False
        self.stats: Counter = Counter()
        self.channel_stats = [Counter() for _ in range(config.channels)]
        self._latency = SingleChannelDdrController(loop, config)
        self._accounted_cycle = loop.cycle

    def _account(self) -> None:
        self.stats["inflight_cycles"] += (
            self.loop.cycle - self._accounted_cycle
        ) * len(self.inflight)
        self._accounted_cycle = self.loop.cycle

    def _ready_cycle(self, transaction: AxiTransaction) -> int:
        latency = (
            self._latency._sample_latency(is_write=True)
            if transaction.is_write and self.config.write_latency_cycles is not None
            else self._latency._sample_latency()
        )
        hit_rate = self.config.row_hit_rate
        if hit_rate is not None and not transaction.is_write:
            line = transaction.address // self.config.line_bytes
            sample = zlib.crc32(line.to_bytes(8, "little")) / (1 << 32)
            if sample < hit_rate:
                self.stats["assumed_row_hits"] += 1
            else:
                self.stats["assumed_row_misses"] += 1
                assert self.config.row_miss_cycles is not None
                latency += self.config.row_miss_cycles
        return self.loop.cycle + latency

    def submit(self, transaction: AxiTransaction) -> bool:
        """Accept a line when its channel has a free slot and its ID is idle."""
        if transaction.bytes_size != self.config.line_bytes:
            raise ValueError("DDR transactions must transfer one line")
        if not 0 <= transaction.axi_id < 1 << self.config.id_bits:
            raise ValueError("DDR transaction ID exceeds the port width")
        channel = (
            transaction.address // self.config.interleave_bytes
        ) % self.config.channels
        queue = self.queues[2 * channel + int(transaction.is_write)]
        key = (transaction.is_write, transaction.axi_id)
        if key in self.inflight:
            self.stats["duplicate_id_backpressure"] += 1
            return False
        if len(queue) >= self.config.num_slots:
            self.stats["queue_backpressure"] += 1
            self.channel_stats[channel]["queue_backpressure"] += 1
            return False
        credits = self.config.read_credits
        if credits is not None and not transaction.is_write:
            pending_reads = sum(len(read_queue) for read_queue in self.queues[::2])
            if pending_reads >= credits:
                self.stats["read_credit_backpressure"] += 1
                return False
            self.stats["max_pending_reads"] = max(
                self.stats["max_pending_reads"], pending_reads + 1
            )
        self._account()
        self.sequence += 1
        queue.append((self._ready_cycle(transaction), self.sequence, transaction))
        self.inflight.add(key)
        self.stats["accepted"] += 1
        self.stats["writes" if transaction.is_write else "reads"] += 1
        self.stats["max_inflight"] = max(self.stats["max_inflight"], len(self.inflight))
        self.channel_stats[channel]["accepted"] += 1
        self._schedule()
        return True

    def _schedule(self) -> None:
        if self.inflight and not self.scheduled:
            self.scheduled = True
            self.loop.after(1, self._pump)

    def _pump(self) -> None:
        self.scheduled = False
        self._account()
        candidates = []
        for channel in range(self.config.channels):
            if self.loop.cycle < self.next_service[channel]:
                continue
            for direction in range(2):
                queue = self.queues[2 * channel + direction]
                for index, (ready, sequence, transaction) in enumerate(queue):
                    if ready <= self.loop.cycle:
                        candidates.append(
                            (sequence, channel, direction, index, transaction)
                        )
                        break
                    if not self.config.reorder:
                        break
        used_channels: set[int] = set()
        used_directions: set[int] = set()
        for _, channel, direction, index, transaction in sorted(candidates):
            if channel in used_channels or direction in used_directions:
                continue
            used_channels.add(channel)
            used_directions.add(direction)
            del self.queues[2 * channel + direction][index]
            self.inflight.remove((transaction.is_write, transaction.axi_id))
            self.next_service[channel] = self.loop.cycle + self.config.cycles_per_line
            self.stats["completed"] += 1
            self.stats[
                "write_completed" if transaction.is_write else "read_completed"
            ] += 1
            self.channel_stats[channel]["completed"] += 1
            transaction.complete(True)
        self._schedule()

    def summary(self) -> dict[str, Any]:
        """Return queue occupancy, service counts, and endpoint configuration."""
        self._account()
        return {
            "kind": "interleaved_axi_ddr",
            "configuration": configuration_record(self.config),
            "effective_slots": self.config.num_slots,
            "stats": dict(self.stats),
            "channels": [dict(stats) for stats in self.channel_stats],
            "pending_reads": sum(len(q) for q in self.queues[::2]),
            "pending_writes": sum(len(q) for q in self.queues[1::2]),
        }


class SocTopModel:
    """FROST ``soc_top.sv`` + ``soc_axi_slave.sv`` model.

    Receives AXI4 transactions from ``CpuTopMemoryHierarchy`` via ``SocTopPort``
    and routes them by physical address:
      - Cached DDR aperture ``[ddr_base, ddr_base + ddr_bytes)``: validates the
        configured DDR ID width and 64-byte line size, subtracts
        ``ddr_base``, models ``soc_axi_slave``'s write-address register stage
        (``aw_valid_q``) and combinational read pass-through, and submits to the
        selected ``DdrController``.
      - Local aperture (BRAM ``[bram_base, bram_base + bram_bytes)`` and MMIO
        ``[mmio_base, mmio_base + mmio_bytes)``): services through the single
        serialized local port.
    """

    def __init__(
        self,
        config: ModelConfig,
        loop: EventLoop,
        controller: DdrController | None = None,
    ) -> None:
        """Model soc_top in front of a DDR controller.

        Without an explicit controller, ddr.controller selects the behavioral,
        interleaved, or explicitly configured experimental ddr4 endpoint.
        """
        self.config = config
        self.soc_config = config.soc
        self.loop = loop
        if controller is None and config.ddr.controller == "ddr4":
            controller = _load_ddr4_service()(loop, config.ddr)
        self.ddr: DdrController = controller or (
            InterleavedDdrController(loop, config.ddr)
            if config.ddr.controller == "interleaved"
            else SingleChannelDdrController(
                loop,
                config.ddr,
                l2_mshrs=config.l2_mshrs,
                l2_wb_slots=config.l2_wb_slots,
            )
        )
        self._aw_slot_busy = False
        self._local_busy = False
        self.stats: Counter = Counter()

    def _is_ddr_address(self, address: int) -> bool:
        return (
            self.soc_config.ddr_base
            <= address
            < (self.soc_config.ddr_base + self.soc_config.ddr_bytes)
        )

    def _is_bram_address(self, address: int) -> bool:
        return (
            self.soc_config.bram_base
            <= address
            < (self.soc_config.bram_base + self.soc_config.bram_bytes)
        )

    def _is_mmio_address(self, address: int) -> bool:
        return (
            self.soc_config.mmio_base
            <= address
            < (self.soc_config.mmio_base + self.soc_config.mmio_bytes)
        )

    def submit_axi(self, transaction: AxiTransaction) -> bool:
        """Route a transaction by address; return False on backpressure.

        A DDR transaction with an ID outside the configured width or a
        transfer size other than one line completes with an error. An
        address outside DDR, BRAM, and MMIO completes with a decode error.
        """
        addr = transaction.address
        if self._is_ddr_address(addr):
            if (
                not 0 <= transaction.axi_id < 1 << self.config.axi_id_bits
                or transaction.bytes_size != self.config.axi_data_bytes
            ):
                self.stats["ddr_protocol_reject"] += 1
                self.loop.after(1, lambda: transaction.complete(False))
                return True
            ddr_offset = addr - self.soc_config.ddr_base
            ddr_tx = dataclasses.replace(
                transaction,
                address=ddr_offset,
                axi_id=transaction.axi_id,
            )
            if transaction.is_write and self.soc_config.ddr_aw_register_cycles > 0:
                if self._aw_slot_busy:
                    self.stats["soc_aw_slot_backpressure"] += 1
                    return False
                self._aw_slot_busy = True
                self.stats["ddr_writes_forwarded"] += 1
                self.loop.after(
                    self.soc_config.ddr_aw_register_cycles,
                    lambda ddr_tx=ddr_tx: self._forward_registered_ddr_write(ddr_tx),
                )
                return True
            accepted = self.ddr.submit(ddr_tx)
            if accepted:
                self.stats[
                    "ddr_writes_forwarded"
                    if transaction.is_write
                    else "ddr_reads_forwarded"
                ] += 1
            else:
                self.stats["ddr_backpressure"] += 1
            return accepted

        # Local BRAM / MMIO path through soc_axi_slave's single local port.
        if self._local_busy:
            self.stats["local_port_backpressure"] += 1
            return False
        self._local_busy = True
        if self._is_bram_address(addr):
            if transaction.is_write:
                latency = self.soc_config.local_bram_write_cycles
                self.stats["local_bram_writes"] += 1
            elif transaction.bytes_size == 32:
                latency = self.soc_config.local_wide_fetch_cycles
                self.stats["local_bram_wide_fetches"] += 1
            else:
                latency = self.soc_config.local_bram_read_cycles
                self.stats["local_bram_reads"] += 1
            ok = True
        elif self._is_mmio_address(addr):
            latency = self.soc_config.local_mmio_cycles
            self.stats["local_mmio_accesses"] += 1
            ok = True
        else:
            latency = 1
            self.stats["local_decode_errors"] += 1
            ok = False

        def finish_local(status_ok: bool = ok) -> None:
            if self.soc_config.local_turnaround_cycles:
                self.loop.after(
                    self.soc_config.local_turnaround_cycles, self._release_local
                )
            else:
                self._local_busy = False
            transaction.complete(status_ok)

        self.loop.after(latency, finish_local)
        return True

    def _release_local(self) -> None:
        self._local_busy = False

    def _forward_registered_ddr_write(self, ddr_tx: AxiTransaction) -> None:
        if self.ddr.submit(ddr_tx):
            self._aw_slot_busy = False
        else:
            self.stats["ddr_backpressure"] += 1
            self.loop.after(
                1, lambda ddr_tx=ddr_tx: self._forward_registered_ddr_write(ddr_tx)
            )

    def summary(self) -> dict[str, Any]:
        """Return the configuration, statistics, and DDR controller summary."""
        return {
            "kind": "frost_soc_top",
            "configuration": dataclasses.asdict(self.soc_config),
            "stats": dict(self.stats),
            "ddr": self.ddr.summary(),
        }


class BramFetchProvider:
    """fetch_provider DIRECT_LOOKUP with local-port line fills.

    frost_hart.sv sets 256 direct lines of 32 bytes. Both words of an
    eight-byte window must be resident, including a line-crossing window.
    Line returns survive redirects; only the frontend's epoch cancels
    publication. The two parity slots use uncached AXI IDs 34 and 35.
    """

    def __init__(self, config: ModelConfig, loop: EventLoop, soc: SocTopPort) -> None:
        """Start with a cold direct cache and two empty parity slots."""
        self.config, self.loop, self.soc = config, loop, soc
        self.tags: dict[int, int] = {}
        self.pending: dict[int, list[Callable[[], None]]] = {}
        self.slots: set[int] = set()
        self.stats: Counter[str] = Counter()

    def request(self, pc: int, returned: Callable[[int], None]) -> None:
        """Start the registered lookup; missing lines share the data port."""
        line_bytes = self.config.l1_line_bytes
        lines = sorted({(pc & ~3) // line_bytes, ((pc & ~3) + 4) // line_bytes})
        remaining = set(lines)

        def ready(line: int) -> None:
            remaining.remove(line)
            if not remaining:
                returned(self.loop.cycle)

        for line in lines:
            if self.tags.get(line % self.config.normal_fetch_lines) == line:
                self.stats["hits"] += 1
                self.loop.after(1, lambda line=line: ready(line))
            elif line in self.pending:
                self.pending[line].append(lambda line=line: ready(line))
                self.stats["merged_misses"] += 1
            else:
                self.stats["misses"] += 1
                self.pending[line] = [lambda line=line: ready(line)]
                # Registered miss selection precedes the AXI request.
                self.loop.after(1, lambda line=line: self._fill(line))

    def _fill(self, line: int) -> None:
        parity = line & 1
        if parity in self.slots:
            self.loop.after(1, lambda: self._fill(line))
            return

        def returned(ok: bool) -> None:
            if not ok:
                raise ValueError("BRAM instruction fill failed")
            self.slots.remove(parity)
            self.tags[line % self.config.normal_fetch_lines] = line
            # fetch_provider registers line data before window publication.
            callbacks = self.pending.pop(line)
            self.loop.after(1, lambda: [callback() for callback in callbacks])

        request = AxiTransaction(
            address=line * self.config.l1_line_bytes,
            is_write=False,
            transaction_id=TransactionId("fetch", "fill", parity, 6),
            complete=returned,
            source="fetch",
            axi_id=34 + parity,
            bytes_size=self.config.l1_line_bytes,
        )
        if self.soc.submit_axi(request):
            self.slots.add(parity)
            self.stats["line_requests"] += 1
        else:
            self.stats["local_port_backpressure"] += 1
            self.loop.after(1, lambda: self._fill(line))


class AxiBridge:
    """``cpu_top`` 512-bit AXI4 master boundary (``line_port_axi_bridge.sv`` + ``cpu_memory_fabric.sv``)."""

    def __init__(
        self,
        loop: EventLoop,
        soc: SocTopPort,
        axi_data_bytes: int,
        axi_id_bits: int,
        id_pool_size: int | None = None,
    ) -> None:
        """Send line requests to soc, accepting one read and one write per cycle."""
        self.loop = loop
        self.soc = soc
        self.axi_data_bytes = axi_data_bytes
        self.axi_id_bits = axi_id_bits
        self.id_pool_size = (1 << axi_id_bits) if id_pool_size is None else id_pool_size
        if not 1 <= self.id_pool_size <= 1 << axi_id_bits:
            raise ValueError("AXI ID pool must fit the AXI width")
        self.inflight: dict[int, TransactionId] = {}
        self._accounted_cycle = loop.cycle
        self._read_accept_cycle = -1
        self._write_accept_cycle = -1
        self.stats: Counter = Counter()

    def _account(self) -> None:
        self.stats["inflight_cycles"] += (
            self.loop.cycle - self._accounted_cycle
        ) * len(self.inflight)
        self._accounted_cycle = self.loop.cycle

    def _complete(self, axi_id: int, request: Request, ok: bool) -> None:
        if self.inflight.get(axi_id) != request.request_id:
            raise RuntimeError("AXI response has no matching owner")
        self._account()
        del self.inflight[axi_id]
        self.stats["responses"] += 1
        request.complete(ok)

    def submit(self, request: Request) -> bool:
        """Send a line request to soc_top as an AXI transaction.

        Return False on backpressure. Raise TypeError or ValueError for a
        request without a {type, slot} ID, a misaligned address, or an ID
        wider than the AXI port's.
        """
        if not isinstance(request.request_id, TransactionId):
            raise TypeError(
                "AXI-facing cache request must own an explicit {type,slot} ID"
            )
        if request.address % self.axi_data_bytes:
            raise ValueError(
                "AXI bridge receives only L2-line-aligned 64-byte transfers"
            )
        if request.request_id.bits > self.axi_id_bits:
            raise ValueError("cache ID does not fit the DDR AXI ID width")
        if request.is_write:
            if self._write_accept_cycle == self.loop.cycle:
                self.stats["write_channel_backpressure"] += 1
                return False
        else:
            if self._read_accept_cycle == self.loop.cycle:
                self.stats["read_channel_backpressure"] += 1
                return False

        axi_id = request.request_id.encode()
        if axi_id in self.inflight:
            self.stats["duplicate_id_backpressure"] += 1
            return False
        if len(self.inflight) >= self.id_pool_size:
            self.stats["id_pool_backpressure"] += 1
            return False
        self._account()
        self.inflight[axi_id] = request.request_id
        accepted = self.soc.submit_axi(
            AxiTransaction(
                address=request.address,
                is_write=request.is_write,
                transaction_id=request.request_id,
                complete=lambda ok: self._complete(axi_id, request, ok),
                source=request.source,
                axi_id=axi_id,
                bytes_size=self.axi_data_bytes,
            )
        )
        if accepted:
            self.stats["max_inflight"] = max(
                self.stats["max_inflight"], len(self.inflight)
            )
            if request.is_write:
                self._write_accept_cycle = self.loop.cycle
                self.stats["write_beats"] += 1
            else:
                self._read_accept_cycle = self.loop.cycle
                self.stats["read_beats"] += 1
        else:
            del self.inflight[axi_id]
            self.stats["controller_backpressure"] += 1
        return accepted


@dataclass
class PrefetchStream:
    """One entry of ``l2_stream_prefetcher.sv``'s stream table."""

    line: int
    confirmed: bool = False
    ahead: int = 0


class StreamPrefetcher:
    """The home's data prefetcher (``coherence_prefetch_agent.sv``).

    The ``l2_stream_prefetcher.sv`` table holds l2_prefetch_streams entries,
    each the last training line of a stream and how many lines after it
    have been requested. Training comes from every accepted hart GetS and
    GetM at the home, L2 hits included. A line after an entry's confirms and
    advances it; an entry's own line leaves it unchanged; any other line
    replaces an entry in rotation. The lowest confirmed entry with fewer than
    l2_prefetch_distance lines requested requests the next line, never past
    its page. A request loads only while more than l2_mshrs // 4 home fills
    are free (PREFETCH_RESERVE) and one of l2_prefetch_inflight identities
    is free. A line that a live identity already holds is dropped.
    Training, pumping and identity release occur on l2_clock_cycles boundaries
    in CPU units. Room is sampled on those same home boundaries, so intermediate
    CPU-cycle occupancy changes do not create additional admission opportunities.

    On the default ``CacheLevel`` home, training lands one home edge after
    acceptance and prefetch identities release directly after lookup through
    the single registered ``pending`` slot. When opting into ``CoherentHome``
    (``l2_coherent_home=True``), training passes through the acceptance and
    observation registers on a shared home edge and each Prefetch identity
    returns through its result, G, Done, C and U stages while any fill
    continues without it.
    """

    def __init__(self, loop: EventLoop, l2: CacheLevel, config: ModelConfig) -> None:
        """Prefetch into l2 with the configuration's table, distance and identities."""
        self.loop = loop
        self.l2 = l2
        self.config = config
        self.reserve = config.l2_mshrs // 4
        self.page_lines = config.prefetch_page_bytes // config.l2_line_bytes
        self.streams: list[PrefetchStream | None] = [None] * config.l2_prefetch_streams
        self.victim = 0
        self.live: dict[int, int] = {}  # identity -> line
        self.pending: tuple[int, int] | None = None  # registered (identity, line)
        self.observations: deque[tuple[int, int]] = deque()
        self.offers: deque[tuple[int, int, int]] = deque()
        self.coherent_home = isinstance(l2, CoherentHome)
        self._scheduled = False
        self.clock_cycles = config.l2_clock_cycles
        self._last_training_cycle = -self.clock_cycles
        self.dma_pause: Callable[[], bool] = lambda: False
        self.stats: Counter = Counter()

    def _edge(self, cycle: int) -> int:
        """Round an event up to the next home edge, including an exact edge."""
        return (
            (cycle + self.clock_cycles - 1) // self.clock_cycles
        ) * self.clock_cycles

    def observe(self, line: int) -> None:
        """Clock the home acceptance and table observation registers, once per edge."""
        if self.config.l2_prefetch:
            if not self.coherent_home:
                cycle = max(
                    self._edge(self.loop.cycle) + self.clock_cycles,
                    self._last_training_cycle + self.clock_cycles,
                )
                self._last_training_cycle = cycle
                self.loop.at(cycle, lambda line=line: self._train(line))
                return
            cycle = max(
                self._edge(self.loop.cycle) + 2 * self.clock_cycles,
                self._last_training_cycle + self.clock_cycles,
            )
            self._last_training_cycle = cycle
            self.observations.append((cycle, line))
            self._schedule()

    def _train(self, line: int) -> None:
        """Train immediately on CacheLevel, or queue for CoherentHome's shared edge."""
        if not self.coherent_home:
            self.stats["observations"] += 1
            for entry in self.streams:
                if entry is not None and line == entry.line + 1:
                    entry.line, entry.confirmed = line, True
                    entry.ahead = max(0, entry.ahead - 1)
                    self._schedule()
                    return
            if any(entry is not None and entry.line == line for entry in self.streams):
                return
            self.streams[self.victim] = PrefetchStream(line)
            self.victim = (self.victim + 1) % len(self.streams)
            self.stats["streams_allocated"] += 1
            return
        self.observations.append((self._edge(self.loop.cycle + 1), line))
        self._schedule()

    def _schedule(self) -> None:
        if not self._scheduled:
            self._scheduled = True
            self.loop.at(self._edge(self.loop.cycle + 1), self._pump)

    def _candidate(self) -> PrefetchStream | None:
        for entry in self.streams:
            if (
                entry is not None
                and entry.confirmed
                and entry.ahead < self.config.l2_prefetch_distance
                and entry.line % self.page_lines + entry.ahead + 1 < self.page_lines
            ):
                return entry
        return None

    def _pump(self) -> None:
        self._scheduled = False
        if not self.coherent_home:
            if self.pending is None:
                entry = self._candidate()
                free = [
                    ident
                    for ident in range(self.config.l2_prefetch_inflight)
                    if ident not in self.live
                ]
                room = self.l2.prefetch_room(self.reserve)
                if entry is not None and free and room and not self.dma_pause():
                    line = entry.line + entry.ahead + 1
                    entry.ahead += 1
                    if line in self.live.values():
                        self.stats["dropped_live"] += 1
                    else:
                        self.live[free[0]] = line
                        self.pending = (free[0], line)
                elif entry is not None:
                    self.stats[
                        "dma_pause_stall"
                        if self.dma_pause()
                        else "identity_stall"
                        if room
                        else "room_stall"
                    ] += 1
            if self.pending is not None:
                ident, line = self.pending
                if self.l2.prefetch_lookup(line, self.reserve):
                    self.pending = None
                    self.stats["issued"] += 1
                    self.loop.at(
                        self._edge(
                            self.loop.cycle
                            + self.l2.tag_cycles
                            + self.config.coherence_release_cycles
                        ),
                        lambda ident=ident: self._release(ident),
                    )
            if self.pending is not None or self._candidate() is not None:
                self._schedule()
            return
        # Compute load and observation from the same old register values.
        # In particular, simultaneous advance/load leaves ahead unchanged;
        # loading from the already advanced entry would request another line.
        entry = self._candidate()
        observed = None
        if self.observations and self.observations[0][0] <= self.loop.cycle:
            _, observed = self.observations.popleft()
            self.stats["observations"] += 1
        advanced = {
            id(item)
            for item in self.streams
            if item is not None and observed == item.line + 1
        }
        allocate = (
            observed is not None
            and not advanced
            and not any(
                item is not None and observed == item.line for item in self.streams
            )
        )
        free = [
            ident
            for ident in range(self.config.l2_prefetch_inflight)
            if ident not in self.live
        ]
        room = self.l2.prefetch_room(self.reserve)
        loaded = (
            entry is not None
            and bool(free)
            and room
            and not self.dma_pause()
            and not (allocate and entry is self.streams[self.victim])
        )
        if loaded:
            assert entry is not None
            line = entry.line + entry.ahead + 1
            if line in self.live.values():
                self.stats["dropped_live"] += 1
            else:
                self.live[free[0]] = line
                # Request, endpoint SendD, agent and shared D selections.
                self.offers.append(
                    (self.loop.cycle + 4 * self.clock_cycles, free[0], line)
                )
        elif entry is not None:
            self.stats[
                "dma_pause_stall"
                if self.dma_pause()
                else "identity_stall"
                if room
                else "room_stall"
            ] += 1
        for item in self.streams:
            if item is None:
                continue
            is_load = loaded and item is entry
            if id(item) in advanced:
                assert observed is not None
                item.line, item.confirmed = observed, True
                if not is_load:
                    item.ahead = max(0, item.ahead - 1)
            elif is_load:
                item.ahead += 1
        if allocate:
            assert observed is not None
            self.streams[self.victim] = PrefetchStream(observed)
            self.victim = (self.victim + 1) % len(self.streams)
            self.stats["streams_allocated"] += 1
        if self.offers and self.offers[0][0] <= self.loop.cycle:
            _, ident, line = self.offers[0]

            def decided(_ok: bool, ident: int = ident) -> None:
                # The observed result/G/Done/C/U minimum is ten home edges.
                # A resident Prefetch traverses the engine's Service edge too.
                _, set_index, tag = self.l2._set_and_tag(line * self.l2.line_bytes)
                resident = self.l2._find(set_index, tag) is not None
                stages = 10 + int(resident)
                self.loop.at(
                    self._edge(self.loop.cycle + stages * self.clock_cycles),
                    lambda: self._release(ident),
                )

            accepted = (
                self.l2.accept_prefetch(line, self.reserve, decided)
                if isinstance(self.l2, CoherentHome)
                else self.l2.prefetch_lookup(line, self.reserve)
            )
            if accepted:
                self.offers.popleft()
                self.stats["issued"] += 1
                if not isinstance(self.l2, CoherentHome):
                    self.loop.after(self.l2.tag_cycles, lambda: decided(True))
        if self.observations or self.offers or self._candidate() is not None:
            self._schedule()

    def _release(self, ident: int) -> None:
        del self.live[ident]
        self.stats["completed"] += 1
        self._schedule()


class ReadStream:
    """``coherence_read_stream.sv``: one ascending stream of 32-byte sectors.

    Three adjacent demand misses confirm the stream. Before confirmation an
    adjacent miss advances the seed and an adjacent hit leaves it
    unchanged; a confirmed stream advances on demand hits and misses of the
    next sector; a nonadjacent miss replaces it. The cursor stays within
    distance sectors of the demand frontier and within its page.
    """

    def __init__(self, distance: int, page_bytes: int, sector_bytes: int) -> None:
        """Start unseeded with the given window, page and sector sizes."""
        self.distance = distance
        self.page_bytes = page_bytes
        self.sector_bytes = sector_bytes
        self.page_sectors = page_bytes // sector_bytes
        self.seeded = self.pair_seen = self.confirmed = False
        self.page = self.frontier = self.cursor = 0

    def demand(self, address: int, miss: bool) -> bool:
        """Note a demand's first lookup; return True when it replaces the stream."""
        page = address // self.page_bytes
        sector = address % self.page_bytes // self.sector_bytes
        same = self.seeded and page == self.page and sector == self.frontier
        adjacent = self.seeded and page == self.page and sector == self.frontier + 1
        if miss and not same and not adjacent:
            self.seeded, self.pair_seen, self.confirmed = True, False, False
            self.page, self.frontier, self.cursor = page, sector, sector + 1
            return True
        if adjacent and (self.confirmed or miss):
            if not self.confirmed or self.cursor <= sector:
                self.cursor = sector + 1
            self.confirmed = self.confirmed or self.pair_seen
            self.pair_seen = True
            self.frontier = sector
        return False

    def in_window(self, address: int) -> bool:
        """Return True while address lies ahead of the frontier in the window."""
        sector = address % self.page_bytes // self.sector_bytes
        return (
            self.confirmed
            and address // self.page_bytes == self.page
            and self.frontier < sector <= self.frontier + self.distance
        )

    def consume(self) -> int | None:
        """Return the cursor's sector address and advance it, if it is valid."""
        address = self.page * self.page_bytes + self.cursor * self.sector_bytes
        if self.cursor >= self.page_sectors or not self.in_window(address):
            return None
        self.cursor += 1
        return address


@dataclass
class StoreRecord:
    """One of the coherent L1D's ordered 32-byte store records."""

    line_address: int
    contributors: int = 1
    sealed: bool = False
    status: MissStatus | None = None  # its GetM, once acquired
    checked: bool = False  # a look-ahead lookup found it Modified
    writing: bool = False  # a head hit is updating the array
    pending_miss: bool = False  # a head lookup waits for writeback credit
    mask: int = 0
    twin: bool = False


@dataclass
class L1dRead:
    """A CPU read slot and its optional single offer to the L1D's hit port."""

    request: Request
    arrival: int
    slot: int = 0
    path_taken: bool = False
    path_hit: bool = False


class CoherentL1d(CacheLevel):
    """The coherent L1D (``coherence_l1d.sv``) behind the load and store queues.

    One controller serves one operation at a time, in its Idle priority:
    a grant's installation, the head store, store look-ahead, a load, and
    stream look-ahead last (with ``l1d_recall_controller=True``, offered
    replacement probes take highest priority subject to local-service
    credits, and a credited read turn precedes further grants or stores).
    Each operation holds the controller for its phases (Idle, Lookup, the
    array's tag and data reads, then Acquire, or Update and its array write).
    The optional hit path reads a tag copy and all ways' data independently,
    completing a hit's slot four cycles after arrival. A controller selection
    while that path holds the read costs a tags-only shadow lookup; only a
    miss on both paths acquires an endpoint. A refused offer, or a read
    released by a fill, uses the controller's
    l1_tag_cycles + l1_data_cycles + 3 cycle hit path.

    On the default path (``l1d_recall_controller=False``), pending reads use
    FIFO selection and ``l1d_hit_path=False`` rejects new reads while the
    controller is busy. Opting into ``l1d_recall_controller=True`` retains
    independent read slots with circular selection even when
    ``l1d_hit_path=False``, services ``ProbeRead`` recalls with local-service
    credits, keeps reserved victims probe-visible until grant installation,
    and buffers stream-hint conflict checks when ``l1d_lookahead_hints=True``.

    l1d_mshrs request endpoints carry acquisitions. Endpoint 0 carries the
    head store's GetM; endpoints 1 and up carry load misses, the lowest free
    one for each demand. Stream look-ahead GetS uses the highest
    l1d_lookahead_endpoints of them, and one may be lent to a younger
    store's GetM. A demand grant answers its load before installation;
    loads that attached to an endpoint look up again after it installs.
    Each endpoint stays live through U, coherence_release_cycles after
    installation. Committed stores enter l1d_store_records ordered sector
    records; only the youngest unsealed record combines, and every record
    installs at the head. A dirty victim freezes during grant installation;
    its writeback follows the answered GetS/GetM and drains independently.
    A head miss without writeback credit pays for one lookup, then yields
    the controller until credit returns, allowing younger stores to acquire.
    """

    def __init__(
        self, loop: EventLoop, lower: SubmissionPort, config: ModelConfig
    ) -> None:
        """Create the L1D from the configuration's geometry and endpoint settings."""
        super().__init__(
            "l1d",
            loop,
            lower,
            config.l1d_bytes,
            config.l1_line_bytes,
            config.l1d_ways,
            config.l1d_mshrs,
            config.l1d_wb_slots,
            config.l1d_read_slots,
            config.l1_tag_cycles,
            config.l1_data_cycles,
            config.cache_fill_cycles,
            config.l1d_response_cycles,
            config.l1d_id_bits,
            bimodal_insert=config.l1d_bimodal_insert,
            buffered_writeback=True,
        )
        self.release_cycles = config.coherence_release_cycles
        self.hit_path = config.l1d_hit_path
        self.read_slots = config.l1d_read_slots
        self.reads: dict[Any, L1dRead] = {}
        self.pending_reads: deque[L1dRead] = deque()
        self._read_cursor = 0
        self._last_read_arrival = -1
        self._read_released: dict[int, int] = {}
        self._array_claim_cycle = -1
        self._array_plru_cycles: set[int] = set()
        self._array_update: tuple[int, int, int] | None = None
        self._hit_reports: deque[int] = deque()
        self._new_hit_report: int | None = None
        self._demand_report_cycle = -1
        # Controller occupancy: Idle, Lookup, the array's tag read, and the
        # reply cycle; a hit adds the data read, an acquisition its Acquire
        # cycle, and an update its Update, array write and UpdateWait.
        self.lookup_cycles = config.l1_tag_cycles + 3
        self.update_cycles = self.lookup_cycles + config.l1_write_cycles + 2
        endpoints = range(config.l1d_mshrs)
        self.load_endpoints = list(endpoints[1:] if config.l1d_mshrs > 1 else endpoints)
        self.lookahead_hints = config.l1d_lookahead_hints
        self.lookahead_endpoints = list(
            endpoints[config.l1d_mshrs - config.l1d_lookahead_endpoints :]
            if config.l1d_lookahead_endpoints
            else []
        )
        self.store_lookahead = config.l1d_store_lookahead and config.l1d_mshrs >= 3
        self.record_limit = config.l1d_store_records
        self.full_line_stores = config.l1d_full_line_stores
        self.recall_controller = config.l1d_recall_controller
        self.home_bytes = config.l2_bytes
        self.home_ways = config.l2_ways
        self.home_line_bytes = config.l2_line_bytes
        self.home_sets = config.l2_bytes // config.l2_ways // config.l2_line_bytes
        self.addr_width = config.soc.phys_addr_bits
        self._last_store_cycle = -16
        self._write_more = False
        self._twin_parent: MissStatus | None = None
        self._store_endpoints: set[int] = set()
        self.records: deque[StoreRecord] = deque()
        self.stream = ReadStream(
            config.l1d_lookahead_sectors,
            config.prefetch_page_bytes,
            config.l1_line_bytes,
        )
        self.hint: int | None = None
        self._hint_loaded = -1
        self._hint_checked = False
        self._hint_checked_cycle = -1
        self._hint_eligible = False
        self._hint_lookup: int | None = None
        self._lookup_conflict_q = False
        self._hint_busy_until = 0
        self._endpoint_lines: dict[int, int] = {}
        self.probes: deque[tuple[int, Completion]] = deque()
        self._probe_active = False
        self._probe_local_turn = False
        self._read_probe_count = 0
        self.borrowed: int | None = None  # the endpoint lent to a younger store
        self.busy_until = 0
        self.grants: list[MissStatus] = []
        self.replays: deque[Request] = deque()
        self.read_turn = False  # store work yields to a waiting read
        self._grant_read_turn = False
        self._grant_read_hold = False
        self._grant_retry = False
        self._looked_up: set[Any] = set()
        self._waiting_for_endpoint: set[Any] = set()

    # Controller and ownership.
    def _idle(self) -> bool:
        return self.loop.cycle >= self.busy_until

    def _occupy(
        self,
        cycles: int,
        shadow: bool = False,
        write_set: int | None = None,
        touch: bool = False,
        insert_touch: bool = False,
    ) -> None:
        self.busy_until = self.loop.cycle + cycles
        self._last_accept_cycle = self.loop.cycle
        self.stats["controller_busy_cycles"] += cycles
        # coherence_array: a normal lookup claims the data-bank read address
        # in Tags. A shadow reads tags only. A same-set update also refuses
        # the hit port, keeping its tag and data snapshot on one edge.
        if not shadow:
            self._array_claim_cycle = self.loop.cycle + self.lookup_cycles - 2
        self._array_plru_cycles = {
            cycle for cycle in self._array_plru_cycles if cycle >= self.loop.cycle
        }
        if touch:
            self._array_plru_cycles.add(self.loop.cycle + self.lookup_cycles - 1)
        if write_set is not None:
            update_cycle = self.busy_until - self.update_cycles + self.lookup_cycles
            self._array_update = (
                update_cycle,
                update_cycle + 1,
                write_set,
            )
            if insert_touch:
                self._array_plru_cycles.add(update_cycle)

    def _free(self, candidates: Iterable[int]) -> list[int]:
        return [ep for ep in candidates if ep not in self._used_mshr_slots]

    def _record_holds(self, line_address: int) -> bool:
        return any(record.line_address == line_address for record in self.records)

    def _wb_holds(self, line_address: int) -> bool:
        return line_address in self._wb_lines.values()

    def _path_blocked(self, line_address: int) -> bool:
        # The RTL's hit-port holder comparisons use address[5+:18].
        sector = line_address & ((1 << 18) - 1)
        holders = [record.line_address for record in self.records]
        holders.extend(self._wb_lines.values())
        return any(holder & ((1 << 18) - 1) == sector for holder in holders)

    def _touch_controller(self, set_index: int, way: int) -> None:
        if self.hit_path:
            self.loop.after(self.lookup_cycles - 1, lambda: self._touch(set_index, way))
        else:
            self._touch(set_index, way)

    def offer_probe(self, address: int, complete: Completion) -> None:
        """Hold a replacement ProbeRead offer until the controller accepts it."""
        self.probes.append((address, complete))

    def _probe_blocks(self) -> bool:
        return self._probe_active or (bool(self.probes) and not self._probe_local_turn)

    def _read_candidate(self) -> bool:
        return any(
            read.arrival < self.loop.cycle and self._eligible(read.request)
            for read in self.pending_reads
        ) or any(self._eligible(request) for request in self.replays)

    def _start_probe(self) -> None:
        address, complete = self.probes.popleft()
        self._probe_active = True
        self.stats["recall_probes"] += 1
        _, set_index, tag = self._set_and_tag(address)
        way = next(
            (
                i
                for i, line in enumerate(self._ways(set_index))
                if line.valid and line.tag == tag
            ),
            None,
        )
        dirty = way is not None and self._ways(set_index)[way].dirty
        # Probe launch drives the array on the capture edge, skipping Lookup.
        # Clean/missing ProbeRead needs tags only. Modified adds data and Update.
        cycles = self.lookup_cycles - 1 + (self.data_cycles + 1 if dirty else 0)
        self._occupy(cycles)

        def reply() -> None:
            if dirty:
                assert way is not None
                self._ways(set_index)[way].dirty = False
                for status in self.mshrs.values():
                    if status.evicted_line_address == address // self.line_bytes:
                        status.waiting_for_wb = False
            candidate = self._read_candidate()
            local_turn = (
                self._grant_available()
                or self._store_ready()
                or self._store_lookahead_ready()
                or (candidate and self._read_probe_count == 3)
            )
            self._read_probe_count = (
                min(3, self._read_probe_count + 1) if candidate else 0
            )
            complete(dirty)

            # Probe ownership lasts through the R handshake, including an Idle
            # controller with a reply pending. Local selection starts next edge.
            def release() -> None:
                self._probe_active = False
                self._probe_local_turn = local_turn

            self.loop.after(1, release)

        self.loop.after(cycles, reply)

    def _store_ready(self) -> bool:
        if (
            not self.records
            or self.records[0].status is not None
            or self.records[0].writing
        ):
            return False
        head = self.records[0]
        if head.twin or self._gather_hold(0):
            return False
        return not (self.read_turn and self._read_candidate()) and (
            head.line_address not in self.mshrs
            and 0 not in self._used_mshr_slots
            and (not head.pending_miss or len(self._used_wb_slots) < self.wb_slots)
        )

    def _store_lookahead_ready(self) -> bool:
        return bool(
            self.store_lookahead
            and self.borrowed is None
            and self._free(self.load_endpoints)
            and not (self.read_turn and self._read_candidate())
            and (
                bool(self._store_candidates())
                if self.full_line_stores
                else any(
                    record.status is None
                    and not record.checked
                    and record.line_address not in self.mshrs
                    and not self._wb_holds(record.line_address)
                    for record in list(self.records)[1:]
                )
            )
        )

    def step(self) -> None:
        """Start a grant's installation or a store operation, ahead of loads.

        A grant or store yields one turn to a waiting load after each store
        operation and after a demand installation with attached loads.
        """
        if not self.recall_controller:
            if not self._idle() or self.read_turn:
                return
            if self._twin_parent is not None:
                self._start_twin()
                return
            if not self._start_grant():
                self._start_store()
            return
        if not self._read_candidate():
            self._read_probe_count = 0
        if not self._idle() or self._probe_active:
            return
        self._grant_retry = False
        if self.probes and not self._probe_local_turn:
            self._start_probe()
            return
        if self._twin_parent is not None:
            self._start_twin()
            return
        self._grant_read_hold = (
            self._grant_read_turn
            and self._grant_available()
            and not any(g.slot == 0 for g in self.grants)
            and not self._probe_local_turn
        )
        if self._grant_read_hold:
            self._grant_read_turn = False
            self._grant_retry = self._read_candidate()
            return
        if self._start_grant():
            return
        if self.read_turn and self._read_candidate():
            return
        if not self._start_store():
            self._start_store_lookahead()

    def step_after_loads(self) -> None:
        """Use an idle controller after this cycle's loads: deferred work, then hints."""
        self._train_path_hits()
        if not self.recall_controller:
            if not self._idle():
                return
            self.read_turn = False
            if self._twin_parent is not None:
                self._start_twin()
                return
            if (
                self._start_grant()
                or self._start_store()
                or self._start_store_lookahead()
            ):
                return
            self._start_hint()
            return
        self._advance_hint()
        if not self._idle() or self._probe_blocks():
            self._probe_local_turn = False
            return
        self._probe_local_turn = False
        if self._grant_read_hold:
            self._grant_read_hold = False
            return
        self.read_turn = False
        if self._twin_parent is not None:
            self._start_twin()
            return
        if self._start_grant() or self._start_store() or self._start_store_lookahead():
            return
        self._start_hint()

    def submit(self, request: Request) -> bool:
        """Capture a read slot, or use the legacy controller-only path when opt-in is off."""
        if request.is_write:
            raise ValueError("stores enter the coherent L1D through push_store")
        if not self.recall_controller:
            if self.hit_path:
                if (
                    len(self.reads) >= self.read_slots
                    or self._last_read_arrival == self.loop.cycle
                ):
                    self.stats["input_backpressure"] += 1
                    return False
                self._last_read_arrival = self.loop.cycle
                complete = request.complete

                def finish_legacy(ok: bool) -> None:
                    del self.reads[request.request_id]
                    complete(ok)

                captured = dataclasses.replace(request, complete=finish_legacy)
                read = L1dRead(captured, self.loop.cycle)
                self.reads[request.request_id] = read
                self.pending_reads.append(read)
                self.loop.after(1, lambda: self._offer_path(read))
                return True
            if not self._idle():
                self.stats["input_backpressure"] += 1
                return False
            if not self._eligible(request):
                return False
            first = request.request_id not in self._looked_up
            self._looked_up.add(request.request_id)
            return self._read(request, first)
        used_slots = {read.slot for read in self.reads.values()}
        self._read_released = {
            slot: cycle
            for slot, cycle in self._read_released.items()
            if cycle == self.loop.cycle
        }
        used_slots.update(self._read_released)
        if (
            len(used_slots) >= self.read_slots
            or self._last_read_arrival == self.loop.cycle
        ):
            self.stats["input_backpressure"] += 1
            return False
        self._last_read_arrival = self.loop.cycle
        complete = request.complete

        def finish(ok: bool) -> None:
            released = self.reads.pop(request.request_id)
            # The CPU allocates from the old valid vector. A responding slot
            # becomes available on the following edge, not on this launch.
            self._read_released[released.slot] = self.loop.cycle
            complete(ok)

        captured = dataclasses.replace(request, complete=finish)
        slot = next(slot for slot in range(self.read_slots) if slot not in used_slots)
        read = L1dRead(captured, self.loop.cycle, slot)
        self.reads[request.request_id] = read
        self.pending_reads.append(read)
        if self.hit_path:
            self.loop.after(1, lambda: self._offer_path(read))
        return True

    def service_replays(self) -> None:
        """Select a pending or released read in FIFO or circular slot order."""
        if not self.recall_controller:
            if not self._idle():
                return
            if self.replays:
                request = self.replays[0]
                if self._eligible(request):
                    self.replays.popleft()
                    if not self._read(request, False):
                        self.replays.appendleft(request)
            if not self._idle():
                return
            for read in list(self.pending_reads):
                request = read.request
                age = self.loop.cycle - read.arrival
                if age < 1 or not self._eligible(request):
                    continue
                if read.path_hit:
                    if age >= 4:
                        continue
                    self._occupy(self.lookup_cycles, shadow=True)
                    self.stats["shadow_lookups"] += 1
                    self.stats["shadow_skips"] += 1
                    self.pending_reads.remove(read)
                    self.read_turn = False
                    return
                shadow = read.path_taken and age == 1
                first = request.request_id not in self._looked_up
                self._looked_up.add(request.request_id)
                if self._read(request, first, shadow=shadow):
                    self.pending_reads.remove(read)
                return
            return
        if not self._idle() or self._probe_blocks():
            return
        replay_ids = {request.request_id for request in self.replays}
        pending_ids = {read.request.request_id for read in self.pending_reads}
        candidates = sorted(
            self.reads.values(),
            key=lambda read: (read.slot - self._read_cursor) % self.read_slots,
        )
        for read in candidates:
            request = read.request
            age = self.loop.cycle - read.arrival
            if (
                request.request_id not in replay_ids | pending_ids
                or age < 1
                or not self._eligible(request)
            ):
                continue
            # Stage 4 is excluded from selection. A stage-3 hit can still
            # be selected; its first Lookup cycle in stage 4 is a shadow.
            if read.path_hit:
                if age >= 4:
                    continue
                self._read_cursor = (read.slot + 1) % self.read_slots
                self._occupy(self.lookup_cycles, shadow=True)
                self.stats["shadow_lookups"] += 1
                self.stats["shadow_skips"] += 1
                self.pending_reads.remove(read)
                self.read_turn = False
                return
            shadow = read.path_taken and age == 1
            first = (
                request.request_id not in replay_ids
                and request.request_id not in self._looked_up
            )
            self._read_probe_count = 0
            self._looked_up.add(request.request_id)
            if not self._grant_read_hold:
                self._read_cursor = (read.slot + 1) % self.read_slots
            if self._read(request, first, shadow=shadow):
                if read in self.pending_reads:
                    self.pending_reads.remove(read)
                if request in self.replays:
                    self.replays.remove(request)
            return

    def _offer_path(self, read: L1dRead) -> None:
        """Sample tags and all data ways on the stage-1 acceptance edge."""
        request = read.request
        line_address, set_index, tag = self._set_and_tag(request.address)
        self.stats["hit_path_offers"] += 1
        update = self._array_update
        if (
            self._probe_active
            or self._path_blocked(line_address)
            or self.loop.cycle == self._array_claim_cycle
            or (
                update is not None
                and update[0] <= self.loop.cycle < update[1]
                and update[2] == set_index
            )
        ):
            self.stats["hit_path_refused"] += 1
            return
        read.path_taken = True
        self.stats["hit_path_takes"] += 1
        # The tag copy sees an installed line at the update edge, even
        # while its way remains reserved until the controller finishes.
        hit_way = next(
            (
                way
                for way, line in enumerate(self._ways(set_index))
                if line.valid and line.tag == tag
            ),
            None,
        )
        if hit_way is None:
            return
        read.path_hit = True
        # Preserve the stage-1 image even if the controller replaces it
        # before the answer. The stream report is from stage 3.
        self.loop.after(2, lambda: self._path_hit(read, set_index, hit_way))
        self.loop.after(3, lambda: self._answer_path(read))

    def _path_hit(self, read: L1dRead, set_index: int, way: int) -> None:
        if self.loop.cycle in self._array_plru_cycles:
            self.stats["hit_path_touch_drops"] += 1
        else:
            self._touch(set_index, way)
        line = self._ways(set_index)[way]
        if line.prefetched:
            self.stats["useful_lookaheads"] += 1
        line.prefetched = False
        self._new_hit_report = read.request.address // self.line_bytes

    def _answer_path(self, read: L1dRead) -> None:
        if read in self.pending_reads:
            self.pending_reads.remove(read)
        self.stats["hits"] += 1
        self.stats["hit_path_hits"] += 1
        self._respond(read.request)

    def _train_path_hits(self) -> None:
        # Two entries on coherence_read_stream's second input. Controller
        # reports win, duplicate tail sectors collapse, and overflow drops
        # a hit rather than delaying a load's answer.
        sector = self._new_hit_report
        duplicate = bool(self._hit_reports) and self._hit_reports[-1] == sector
        if self._hit_reports and self._demand_report_cycle != self.loop.cycle:
            address = self._hit_reports.popleft() * self.line_bytes
            self.stream.demand(address, False)
            self.stats["hit_path_stream_reports"] += 1
        self._new_hit_report = None
        if sector is None or not self.lookahead_endpoints or duplicate:
            return
        if len(self._hit_reports) == 2:
            self.stats["hit_path_stream_drops"] += 1
        else:
            self._hit_reports.append(sector)

    def _report_demand(self, address: int, miss: bool) -> None:
        self._demand_report_cycle = self.loop.cycle
        if self.stream.demand(address, miss):
            self.hint = None

    def _eligible(self, request: Request) -> bool:
        line_address = request.address // self.line_bytes
        if self._record_holds(line_address) or self._wb_holds(line_address):
            # A read of a buffered store's or a frozen victim's sector waits.
            self.stats["store_record_wait"] += 1
            return False
        # A miss that found no endpoint waits for one before it looks again.
        return request.request_id not in self._waiting_for_endpoint or bool(
            self._free(self.load_endpoints)
        )

    def _read(self, request: Request, first: bool, shadow: bool = False) -> bool:
        line_address, set_index, tag = self._set_and_tag(request.address)
        hit_way = self._find(set_index, tag)
        if shadow:
            self.stats["shadow_lookups"] += 1
        if first and not (shadow and hit_way is not None):
            if self.recall_controller or self.hit_path:
                self.loop.after(
                    self.lookup_cycles
                    + (self.data_cycles if hit_way is not None else 0)
                    - 1,
                    lambda: self._report_demand(request.address, hit_way is None),
                )
            else:
                self._report_demand(request.address, hit_way is None)
        self.read_turn = False
        self._grant_read_turn = False
        if hit_way is not None:
            if shadow:
                # A fill can make only the shadow's tags hit. It has no
                # data; leave the read pending for a normal lookup later.
                self._occupy(self.lookup_cycles, shadow=True)
                self.stats["shadow_skips"] += 1
                self._looked_up.discard(request.request_id)
                return False
            self._occupy(self.lookup_cycles + self.data_cycles, touch=True)
            line = self._ways(set_index)[hit_way]
            self._touch_controller(set_index, hit_way)
            if line.prefetched:
                self.stats["useful_lookaheads"] += 1
            line.prefetched = False
            self.stats["hits"] += 1
            self.loop.after(
                self.lookup_cycles + self.data_cycles, lambda: self._respond(request)
            )
            return self._accepted(request)
        active = self.mshrs.get(line_address)
        if active is not None:
            self._occupy(self.lookup_cycles, shadow=shadow)
            active.waiters.append(request)
            self.stats["mshr_merges"] += 1
            if active.primary.source == "l1d_lookahead":
                self.stats["lookahead_attached"] += 1
            return self._accepted(request)
        if self.recall_controller and self._grant_retry and self._grant_available():
            self._occupy(self.lookup_cycles, shadow=shadow)
            self.stats["grant_retry_misses"] += 1
            return False
        free = self._free(self.load_endpoints)
        victim_way = self._victim(set_index)
        if not free or victim_way is None:
            # The miss's lookup finds no endpoint; it retries when one frees.
            self._occupy(self.lookup_cycles, shadow=shadow)
            self._waiting_for_endpoint.add(request.request_id)
            self.stats["mshr_backpressure"] += 1
            return False
        status = self._allocate_miss(
            request, line_address, set_index, victim_way, free[0]
        )
        if status is None:
            self._occupy(self.lookup_cycles, shadow=shadow)
            self._waiting_for_endpoint.add(request.request_id)
            return False
        self._occupy(self.lookup_cycles + 1, shadow=shadow)
        return self._accepted(request)

    def _accepted(self, request: Request) -> bool:
        self._looked_up.discard(request.request_id)
        self._waiting_for_endpoint.discard(request.request_id)
        return True

    # Grants.
    def _allocate_miss(
        self,
        request: Request,
        line_address: int,
        set_index: int,
        victim_way: int,
        slot: int,
    ) -> MissStatus | None:
        if not self.recall_controller:
            return super()._allocate_miss(
                request, line_address, set_index, victim_way, slot
            )
        # Acquisition reserves a way but the old image remains probe-visible
        # until GrantOp freezes/replaces it. A recall can downgrade that image.
        victim = self._ways(set_index)[victim_way]
        valid = victim.valid
        status = super()._allocate_miss(
            request, line_address, set_index, victim_way, slot
        )
        if status is not None:
            victim.valid = valid
        return status

    def _reserve_writeback_on_miss(self, slot: int, dirty: bool) -> bool:
        """Only endpoint zero reserves credit at Acquire, even for a clean way."""
        return slot == 0

    def _begin_miss(self, status: MissStatus) -> None:
        """Send GetS/GetM before the victim is frozen by GrantOp installation."""
        if self.mshrs.get(status.line_address) is status:
            self._endpoint_lines[status.slot] = status.line_address
            if self.full_line_stores and status.primary.source in {
                "store",
                "store_lookahead",
            }:
                self._store_endpoints.add(status.slot)
            self._send_fill(status)

    def _freeze_writeback(self, status: MissStatus) -> None:
        """Protect the victim address even while the PutM channel refuses it."""
        assert status.wb_slot is not None
        self._wb_lines[status.wb_slot] = self._evicted_line_address(status)
        self._drain_writeback(status)

    def _drain_writeback(self, status: MissStatus) -> None:
        """Retry a frozen PutM independently of the completed acquisition."""
        if not status.wb_sent and not self._send_writeback(status):
            self.loop.after(1, lambda: self._drain_writeback(status))

    def _fill_done(self, status: MissStatus, ok: bool) -> None:
        if self.mshrs.get(status.line_address) is not status:
            return
        status.granted = True
        status.fill_ok = ok
        if status.primary.source == "store_lookahead" and (
            not self.records or self.records[0].status is not status
        ):
            # A younger store's grant waits in its endpoint until the head.
            return
        self.grants.append(status)

    def _eligible_grants(self) -> list[MissStatus]:
        free_wb = len(self._used_wb_slots) < self.wb_slots
        if not self.recall_controller:
            return [status for status in self.grants if status.slot == 0 or free_wb]
        read_waiting = self.read_turn and self._read_candidate()
        return [
            status
            for status in self.grants
            if (status.slot == 0 or free_wb)
            and not (
                read_waiting and status.primary.source in {"store", "store_lookahead"}
            )
        ]

    def _grant_available(self) -> bool:
        # grant_select qualifies nonzero offers with writeback credit.
        return bool(self._eligible_grants())

    def _start_grant(self) -> bool:
        if not self.grants:
            return False
        # i_other_credit(wb_free) gates every nonzero grant before its
        # victim lookup. Endpoint zero already owns its acquisition credit.
        eligible = self._eligible_grants()
        if not eligible:
            if not self.recall_controller:
                self.stats["grant_writeback_backpressure"] += 1
                return False
            no_credit = len(self._used_wb_slots) >= self.wb_slots and not any(
                status.slot == 0 for status in self.grants
            )
            self.stats[
                "grant_writeback_backpressure" if no_credit else "grant_store_turn_wait"
            ] += 1
            return False
        # Endpoint 0's grant goes first, then the lowest-numbered load grant.
        status = min(eligible, key=lambda item: item.slot)
        self.grants.remove(status)
        self._grant_read_turn = False
        if self.recall_controller and status.primary.source == "l1d":
            self.read_turn = False
        victim_dirty = status.waiting_for_wb
        if status.slot != 0 and victim_dirty:
            status.wb_slot = self._allocate_slot(self._used_wb_slots, self.wb_slots)
            assert status.wb_slot is not None
        cycles = self.update_cycles + (self.data_cycles + 1 if victim_dirty else 0)
        grant_line = self._ways(status.set_index)[status.way_index]
        grant_hit = (
            grant_line.valid
            and grant_line.tag == status.line_address // self.sets_count
            if self.recall_controller
            else grant_line.valid
        )
        self._occupy(
            cycles,
            write_set=status.set_index,
            touch=grant_hit,
            insert_touch=(
                status.replacement_touched
                or status.primary.source == "l1d"
                or bool(status.waiters)
            ),
        )
        if victim_dirty:
            # Lookup and the victim data read precede Freeze; the put
            # endpoint may offer W while Update installs the new image.
            self.loop.after(
                self.lookup_cycles + self.data_cycles + 1,
                lambda: self._freeze_writeback(status),
            )
        if self.hit_path:
            if grant_hit:
                self._touch_controller(status.set_index, status.way_index)
            self.loop.after(
                cycles - self.update_cycles + self.lookup_cycles,
                lambda: self._publish_grant(status),
            )
        if status.primary.source == "l1d":
            # The demand grant answers its load in its Lookup cycle.
            self.loop.after(
                2,
                lambda request=status.primary, ok=status.fill_ok: self._respond(
                    request, ok
                ),
            )
        self.loop.after(cycles - 1, lambda: self._install(status))
        self.stats["installations"] += 1
        return True

    def _install(self, status: MissStatus) -> None:
        if self.mshrs.get(status.line_address) is not status:
            return
        if not self.hit_path:
            self._publish_grant(status)
        line = self._ways(status.set_index)[status.way_index]
        line.reserved_by = None
        del self.mshrs[status.line_address]
        pair = status.primary.no_read and self.home_line_bytes == 64
        if status.slot == 0 and not status.waiting_for_wb and not pair:
            # Release unused credit, or credit whose PutM was acknowledged
            # before UpdateWait. A live PutM keeps ownership until its ack.
            assert status.wb_slot is not None
            self._used_wb_slots.remove(status.wb_slot)
            status.wb_slot = None
        if pair:
            self._twin_parent = status
        else:
            self.loop.after(
                self.release_cycles,
                lambda slot=status.slot, source=status.primary.source: self._release(
                    slot, source
                ),
            )
        if status.primary.source in {"store", "store_lookahead"}:
            if self.recall_controller:
                self.read_turn = True
            self._pop_store()
        if not status.fill_ok:
            for request in status.waiters:
                self._respond(request, False)
        elif status.waiters:
            # Attached loads look up again; one takes a turn before more grants.
            self.replays.extend(status.waiters)
            if self.recall_controller:
                self._grant_read_turn = status.primary.source == "l1d"
            else:
                self.read_turn = True

    def _writeback_done(self, status: MissStatus) -> None:
        """End the frozen victim's lifetime without releasing zero's grant credit."""
        status.waiting_for_wb = False
        assert status.wb_slot is not None
        self._wb_lines.pop(status.wb_slot, None)
        if status.slot != 0 or (
            self.mshrs.get(status.line_address) is not status
            and self._twin_parent is not status
        ):
            self._used_wb_slots.remove(status.wb_slot)
        self.stats["writebacks_completed"] += 1

    def _publish_grant(self, status: MissStatus) -> None:
        """Write the tag/data image before ending the controller's update wait."""
        _, _, tag = self._set_and_tag(status.line_address * self.line_bytes)
        line = self._ways(status.set_index)[status.way_index]
        line.tag = tag
        line.valid = status.fill_ok
        line.dirty = status.write_intent
        line.prefetched = status.primary.source == "l1d_lookahead"

    def _release(self, slot: int, source: str) -> None:
        """End an endpoint's acquisition at U."""
        self._used_mshr_slots.remove(slot)
        self._endpoint_lines.pop(slot, None)
        self._store_endpoints.discard(slot)
        if isinstance(self.lower, LineSizeAdapter) and isinstance(
            self.lower.lower, CoherentHome
        ):
            self.lower.lower.release_request(
                TransactionId(self.name, "fill", slot, self.id_bits)
            )
        if source == "store_lookahead":
            self.borrowed = None

    # Stream look-ahead.
    def _hint_conflict(self, address: int) -> bool:
        line_address = address // self.line_bytes
        return (
            line_address in self.mshrs
            or line_address in self._endpoint_lines.values()
            or self._record_holds(line_address)
            or self._wb_holds(line_address)
            or any(
                probe_address // self.line_bytes == line_address
                for probe_address, _ in self.probes
            )
        )

    def _advance_hint(self) -> None:
        """Clock the cursor and conflict register independently of Idle selection."""
        if self._hint_lookup is not None:
            self._lookup_conflict_q = self._hint_conflict(self._hint_lookup)
        if not self.lookahead_hints or not self.lookahead_endpoints:
            return
        if self.hint is None:
            self.hint = self.stream.consume()
            self._hint_loaded = self.loop.cycle
            self._hint_checked = False
            return
        if self.hint == self._hint_lookup or not self.stream.in_window(self.hint):
            self.hint = None
        elif self._hint_checked and not self._hint_eligible:
            self.stats["lookahead_conflicts"] += 1
            self.hint = None
        elif not self._hint_checked and self.loop.cycle >= self._hint_busy_until:
            self._hint_checked = True
            self._hint_checked_cycle = self.loop.cycle
            self._hint_eligible = not self._hint_conflict(self.hint)

    def _start_hint(self) -> None:
        if not self.recall_controller:
            if not self.lookahead_hints or not self.lookahead_endpoints:
                return
            if self.hint is None:
                self.hint = self.stream.consume()
            if self.hint is None:
                return
            if not self.stream.in_window(self.hint):
                self.hint = None
                return
            line_address, set_index, tag = self._set_and_tag(self.hint)
            if (
                line_address in self.mshrs
                or self._record_holds(line_address)
                or self._wb_holds(line_address)
            ):
                self.stats["lookahead_conflicts"] += 1
                self.hint = None
                return
            free = self._free(self.lookahead_endpoints)
            if not free:
                return
            self.hint = None
            if self._find(set_index, tag) is not None:
                # A resident hint needs no acquisition and keeps the line's age.
                self._occupy(self.lookup_cycles)
                self.stats["lookahead_resident"] += 1
                return
            victim_way = self._victim(set_index)
            if victim_way is None:
                return
            request = Request(
                address=line_address * self.line_bytes,
                is_write=False,
                source="l1d_lookahead",
                request_id=("lookahead", line_address),
                complete=lambda _ok: None,
                bytes_size=self.line_bytes,
            )
            if self._allocate_miss(
                request, line_address, set_index, victim_way, free[-1]
            ):
                self._occupy(self.lookup_cycles + 1)
                self.stats["lookahead_issued"] += 1
            return
        if (
            self.hint is None
            or not self._hint_checked
            or not self._hint_eligible
            or self.loop.cycle < self._hint_loaded + 2
            or self.loop.cycle <= self._hint_checked_cycle
        ):
            return
        if not self.stream.in_window(self.hint):
            return
        if not self._free(self.lookahead_endpoints):
            return
        address = self.hint
        self._hint_lookup = address
        self._lookup_conflict_q = self._hint_conflict(address)
        # PrefetchOp sets neither of the array's early-reply flags at the
        # historical revision, so even a resident hint reads the data bank.
        cycles = self.lookup_cycles + self.data_cycles
        self._occupy(cycles)
        self._hint_busy_until = self.busy_until
        self.stats["lookahead_lookups"] += 1
        self.loop.after(cycles - 1, lambda: self._hint_decision(address))

    def _hint_decision(self, address: int) -> None:
        """Recheck ownership and the window at LookupWait before acquiring GetS."""
        _line_address, set_index, tag = self._set_and_tag(address)
        if (
            self.probes
            or not self.stream.in_window(address)
            or self._lookup_conflict_q
            or (self._grant_retry and self._grant_available())
        ):
            self._hint_lookup = None
            self.stats["lookahead_cancelled"] += 1
            return
        if self._find(set_index, tag) is not None:
            # A resident hint needs no acquisition and keeps the line's age.
            self._hint_lookup = None
            self.stats["lookahead_resident"] += 1
            return
        free = self._free(self.lookahead_endpoints)
        if not free:
            self._hint_lookup = None
            return
        self.busy_until += 1
        self._hint_busy_until = self.busy_until
        self.stats["controller_busy_cycles"] += 1
        self.loop.after(1, lambda: self._acquire_hint(address, free[-1]))

    def _acquire_hint(self, address: int, endpoint: int) -> None:
        """Cancel on new ownership at Acquire before allocating the endpoint."""
        self._hint_lookup = None
        if (
            self.probes
            or not self.stream.in_window(address)
            or self._lookup_conflict_q
            or (self._grant_retry and self._grant_available())
        ):
            self.stats["lookahead_cancelled"] += 1
            return
        line_address, set_index, _tag = self._set_and_tag(address)
        if endpoint in self._used_mshr_slots:
            return
        victim_way = self._victim(set_index)
        if victim_way is None:
            return
        request = Request(
            address=line_address * self.line_bytes,
            is_write=False,
            source="l1d_lookahead",
            request_id=("lookahead", line_address),
            complete=lambda _ok: None,
            bytes_size=self.line_bytes,
        )
        if self._allocate_miss(request, line_address, set_index, victim_way, endpoint):
            self.stats["lookahead_issued"] += 1

    # Store records.
    def store_ready(self, address: int | None = None) -> bool:
        """Return True when a record is free for the next committed store.

        Main's registered SQ next-same claim also permits combining at four
        records. The historical path requires a free record for every write.
        """
        return len(self.records) < self.record_limit or (
            self.full_line_stores
            and address is not None
            and bool(self.records)
            and not self.records[-1].sealed
            and self.records[-1].line_address == address // self.line_bytes
        )

    def push_store(
        self, address: int, bytes_size: int = 8, write_more: bool = False
    ) -> None:
        """Buffer a committed store, combining it with the youngest unsealed record."""
        line_address = address // self.line_bytes
        if self.full_line_stores and (
            bytes_size <= 0 or address % self.line_bytes + bytes_size > self.line_bytes
        ):
            raise ValueError("store must fit one L1 sector")
        mask = ((1 << bytes_size) - 1) << (address % self.line_bytes)
        self._last_store_cycle = self.loop.cycle
        self._write_more = write_more
        youngest = self.records[-1] if self.records else None
        if (
            youngest is not None
            and not youngest.sealed
            and youngest.line_address == line_address
        ):
            youngest.contributors += 1
            youngest.mask |= mask
            # A record seals at 32 contributors (coherence_store_buffer.sv).
            youngest.sealed = youngest.contributors >= 32
            self.stats["stores_combined"] += 1
            return
        if len(self.records) >= self.record_limit:
            raise RuntimeError("store record pushed without credit")
        self.records.append(StoreRecord(line_address, mask=mask))
        self.stats["store_records"] += 1

    def _full_record(self, record: StoreRecord) -> bool:
        return record.mask == (1 << self.line_bytes) - 1

    def _gather_hold(self, age: int) -> bool:
        """Apply the RTL's youngest-record gather and lower/upper pair windows."""
        if not self.full_line_stores or age >= len(self.records):
            return False
        record = self.records[age]
        gap = self.loop.cycle - self._last_store_cycle
        grow = (
            not record.sealed
            and not record.twin
            and not (
                self._full_record(record)
                and (self.home_line_bytes == 32 or record.line_address & 1)
            )
        )
        if age == len(self.records) - 1 and self._write_more and gap < 3 and grow:
            return True
        if age == len(self.records) - 2 and gap < 12 and self.home_line_bytes == 64:
            upper = self.records[age + 1]
            return (
                not record.line_address & 1
                and self._full_record(record)
                and upper.line_address == record.line_address + 1
                and not self._full_record(upper)
                and not upper.sealed
            )
        return False

    def _pair_partner(self, record: StoreRecord) -> StoreRecord | None:
        if not self.full_line_stores or self.home_line_bytes != 64 or record.twin:
            return None
        records = list(self.records)
        age = records.index(record)
        if (
            record.line_address & 1
            or age + 1 == len(records)
            or not self._full_record(record)
        ):
            return None
        upper = records[age + 1]
        sibling = record.line_address + 1
        if (
            upper.line_address != sibling
            or not self._full_record(upper)
            or upper.status is not None
            or upper.twin
            or sibling in self._endpoint_lines.values()
            or self._wb_holds(sibling)
            or any(older.line_address == sibling for older in records[:age])
        ):
            return None
        return upper

    def _start_store(self) -> bool:
        if not self.records or self.records[0].writing:
            return False
        head = self.records[0]
        if head.twin or self._gather_hold(0):
            return False
        if head.status is not None:
            if head.status.granted and head.status not in self.grants:
                # A lent endpoint's grant installs once its record is the head.
                self.grants.append(head.status)
                return self._start_grant()
            return False
        line_address, set_index, tag = self._set_and_tag(
            head.line_address * self.line_bytes
        )
        if line_address in self.mshrs or 0 in self._used_mshr_slots:
            return False
        if head.pending_miss and len(self._used_wb_slots) >= self.wb_slots:
            return False
        head.sealed = True
        self.read_turn = True
        hit_way = self._find(set_index, tag)
        if hit_way is not None and self._ways(set_index)[hit_way].dirty:
            self._occupy(self.update_cycles, write_set=set_index, touch=True)
            self._touch_controller(set_index, hit_way)
            head.writing = True
            self.stats["store_hits"] += 1
            self.loop.after(self.update_cycles - 1, self._pop_store)
            return True
        self._acquire_store(head, 0, "store")
        return True

    def _home_set_index(self, row: int) -> int:
        return l2_set_index(
            row * self.home_line_bytes,
            self.home_line_bytes,
            self.home_sets,
            self.home_ways,
            self.addr_width,
        )

    def _store_candidates(self) -> list[StoreRecord]:
        """Apply record and ownership exclusions to speculative store lookups."""
        records = list(self.records)
        candidates = []
        for age, record in enumerate(records):
            if age == 0 or record.status is not None or record.checked:
                continue
            if self.full_line_stores:
                if record.twin or self._gather_hold(age):
                    continue
                previous = records[age - 1]
                if (
                    record.line_address & 1
                    and previous.line_address == record.line_address - 1
                    and self._full_record(previous)
                    and previous.status is None
                ):
                    continue
                row = record.line_address * self.line_bytes // self.home_line_bytes
                older_rows = [
                    r.line_address * self.line_bytes // self.home_line_bytes
                    for r in records[:age]
                ]
                owner_rows = [
                    line * self.line_bytes // self.home_line_bytes
                    for endpoint, line in self._endpoint_lines.items()
                    if endpoint in self._store_endpoints
                ]
                if record.line_address in self._endpoint_lines.values():
                    continue
                row_set = self._home_set_index(row)
                if any(
                    other != row and self._home_set_index(other) == row_set
                    for other in older_rows + owner_rows
                ):
                    continue
            if any(
                other.line_address == record.line_address for other in records[:age]
            ):
                continue
            if record.line_address in self.mshrs or self._wb_holds(record.line_address):
                continue
            candidates.append(record)
        return candidates

    def _start_store_lookahead(self) -> bool:
        if (
            not self.store_lookahead
            or len(self.records) < 2
            or self.borrowed is not None
        ):
            return False
        free = self._free(self.load_endpoints)
        if not free:
            return False
        head_row = self.records[0].line_address * self.line_bytes // 64
        candidates = self._store_candidates()
        if not candidates:
            return False
        # Look-ahead prefers another home row over the head's sibling sector.
        other_row = [
            record
            for record in candidates
            if record.line_address * self.line_bytes // 64 != head_row
        ]
        record = (other_row or candidates)[0]
        line_address, set_index, tag = self._set_and_tag(
            record.line_address * self.line_bytes
        )
        self.read_turn = True
        hit_way = self._find(set_index, tag)
        if hit_way is not None and self._ways(set_index)[hit_way].dirty:
            self._occupy(self.lookup_cycles, touch=True)
            if self.hit_path:
                self._touch_controller(set_index, hit_way)
            record.checked = True
            return True
        self._acquire_store(record, free[0], "store_lookahead")
        return True

    def _acquire_store(
        self, record: StoreRecord, endpoint: int, source: str, selected: bool = False
    ) -> None:
        if self.full_line_stores and not selected:
            # LookupWait samples the masks and sibling ownership. A youngest
            # look-ahead record can still combine writes during its lookup.
            self._occupy(self.lookup_cycles + 1)
            self.loop.after(
                self.lookup_cycles - 1,
                lambda: self._acquire_store(record, endpoint, source, True),
            )
            return
        line_address, set_index, tag = self._set_and_tag(
            record.line_address * self.line_bytes
        )
        partner = self._pair_partner(record)
        no_read = partner is not None or (
            self.full_line_stores
            and self.home_line_bytes == 32
            and self._full_record(record)
        )
        request = Request(
            address=line_address * self.line_bytes,
            is_write=True,
            source=source,
            request_id=(source, line_address),
            complete=lambda _ok: None,
            bytes_size=self.line_bytes,
            no_read=no_read,
        )
        hit_way = self._find(set_index, tag)
        if hit_way is not None:
            # A Shared copy needs permission; it stays in its way.
            wb_slot = None
            if endpoint == 0:
                wb_slot = self._allocate_slot(self._used_wb_slots, self.wb_slots)
                if wb_slot is None:
                    self.stats["writeback_backpressure"] += 1
                    record.pending_miss = True
                    self._occupy(self.lookup_cycles, touch=True)
                    return
            if self.hit_path:
                self._touch_controller(set_index, hit_way)
            line = self._ways(set_index)[hit_way]
            line.reserved_by = endpoint
            self._used_mshr_slots.add(endpoint)
            status = MissStatus(
                slot=endpoint,
                line_address=line_address,
                set_index=set_index,
                way_index=hit_way,
                primary=request,
                write_intent=True,
                wb_slot=wb_slot,
            )
            self.mshrs[line_address] = status
            self.stats["store_upgrades"] += 1
            self.loop.after(
                self.tag_cycles, lambda status=status: self._begin_miss(status)
            )
        else:
            victim_way = self._victim(set_index)
            if victim_way is None:
                self._occupy(self.lookup_cycles + 1)
                return
            allocated = self._allocate_miss(
                request, line_address, set_index, victim_way, endpoint
            )
            if allocated is None:
                record.pending_miss = True
                self._occupy(self.lookup_cycles)
                return
            status = allocated
        if not self.full_line_stores:
            self._occupy(self.lookup_cycles + 1, touch=hit_way is not None)
        record.status = status
        if partner is not None:
            partner.sealed = True
            partner.twin = True
        if no_read:
            self.stats["getm_zero"] += 1
        if source == "store":
            self.stats["store_acquisitions"] += 1
        else:
            self.borrowed = endpoint
            self.stats["store_lookaheads"] += 1

    def _pop_store(self) -> None:
        self.records.popleft()
        self.stats["store_records_installed"] += 1

    def _start_twin(self) -> bool:
        """Install the upper record before completing the pair's one endpoint."""
        parent = self._twin_parent
        if parent is None or not self.records or self.records[0].writing:
            return False
        record = self.records[0]
        assert record.twin and record.line_address == parent.line_address + 1
        own_credit = (
            parent.wb_slot if parent.slot == 0 and not parent.waiting_for_wb else None
        )
        free = [
            s
            for s in range(self.wb_slots)
            if s not in self._used_wb_slots or s == own_credit
        ]
        if not free or self._wb_holds(record.line_address):
            return False
        line_address, index, tag = self._set_and_tag(
            record.line_address * self.line_bytes
        )
        way = self._find(index, tag)
        if way is None:
            way = self._victim(index)
        if way is None:
            return False
        line = self._ways(index)[way]
        hit = line.valid and line.tag == tag
        dirty = line.valid and line.dirty and not hit
        cycles = self.update_cycles + (self.data_cycles + 1 if dirty else 0)
        line.reserved_by = parent.slot
        record.writing = True
        if dirty:
            wb = free[0]
            self._used_wb_slots.add(wb)
            if wb == own_credit:
                parent.wb_slot = None
            victim = MissStatus(
                slot=parent.slot,
                line_address=line_address,
                set_index=index,
                way_index=way,
                primary=parent.primary,
                waiting_for_wb=True,
                wb_slot=wb,
                evicted_line_address=line.tag * self.sets_count + index,
            )
            self.loop.after(
                self.lookup_cycles + self.data_cycles + 1,
                lambda: self._freeze_writeback(victim),
            )
            self.stats["dirty_evictions"] += 1
        self._occupy(cycles, write_set=index, touch=hit, insert_touch=not hit)

        def installed() -> None:
            line.tag, line.valid, line.dirty, line.reserved_by = (
                tag,
                parent.fill_ok,
                True,
                None,
            )
            self._touch(index, way, allocation=not hit)
            self._pop_store()
            self._twin_parent = None
            if (
                parent.slot == 0
                and parent.wb_slot is not None
                and not parent.waiting_for_wb
            ):
                self._used_wb_slots.remove(parent.wb_slot)
                parent.wb_slot = None
            self.loop.after(
                self.release_cycles,
                lambda: self._release(parent.slot, parent.primary.source),
            )
            self.read_turn = True

        self.loop.after(cycles - 1, installed)
        self.stats["twin_installations"] += 1
        return True

    def occupancy(self) -> dict[str, int]:
        """Return the live endpoints, writeback slots, and store records."""
        return {
            "mshrs": len(self._used_mshr_slots),
            "writeback_slots": len(self._used_wb_slots),
            "store_records": len(self.records),
        }


class CpuTopMemoryHierarchy:
    """``cpu_top.sv`` cache hierarchy and AXI4 master connected to ``SocTopPort``.

    ``MemoryHierarchy`` is preserved as an alias for backwards compatibility.
    """

    def __init__(
        self,
        config: ModelConfig,
        loop: EventLoop,
        controller: DdrController | None = None,
        soc: SocTopPort | None = None,
        *,
        coherent_home_type: type[CoherentHome] = CoherentHome,
    ) -> None:
        """Build the L1I, coherent L1D, sector adapter, prefetcher, L2, and AXI bridge.

        The bridge leads to soc, or to a SocTopModel built from the
        configuration.
        """
        config.validate()
        self.config = config
        self.loop = loop
        self.soc: SocTopPort = soc or SocTopModel(config, loop, controller=controller)
        self.controller: DdrController = (
            self.soc.ddr
            if isinstance(self.soc, SocTopModel)
            else (controller or SingleChannelDdrController(loop, config.ddr))
        )
        self.axi = AxiBridge(
            loop,
            self.soc,
            config.axi_data_bytes,
            config.axi_id_bits,
            config.axi_id_pool_size,
        )
        l2_cls = coherent_home_type if config.l2_coherent_home else CacheLevel
        self.l2 = l2_cls(
            "l2",
            loop,
            self.axi,
            config.l2_bytes,
            config.l2_line_bytes,
            config.l2_ways,
            config.l2_mshrs,
            config.l2_wb_slots,
            config.l2_waiters,
            config.l2_tag_cycles,
            config.l2_data_cycles,
            config.cache_fill_cycles,
            config.cache_response_cycles,
            config.l2_id_bits,
            bimodal_insert=config.l2_bimodal_insert,
            buffered_writeback=True,
            lookup_interval_cycles=(
                5 * config.l2_clock_cycles
                if config.l2_lookup_interval_cycles is None
                else config.l2_lookup_interval_cycles
            ),
            prefetch_room_delay_cycles=(
                config.l2_clock_cycles
                if config.l2_prefetch_room_delay_cycles is None
                else config.l2_prefetch_room_delay_cycles
            ),
            clock_cycles=config.l2_clock_cycles,
            hashed_set_index=True,
            addr_width=config.soc.phys_addr_bits,
        )
        self.adapter = LineSizeAdapter(
            self.l2, config.l1_line_bytes, config.l2_line_bytes
        )
        self.prefetcher = StreamPrefetcher(loop, self.l2, config)
        self.l2.request_observer = self.prefetcher.observe
        self.l1d = CoherentL1d(loop, self.adapter, config)
        if isinstance(self.l2, CoherentHome):
            self.l2.l1d = self.l1d
        self.l1i = CacheLevel(
            "l1i",
            loop,
            self.adapter,
            config.l1i_bytes,
            config.l1_line_bytes,
            config.l1i_ways,
            config.l1i_mshrs,
            2,
            1,
            config.l1_tag_cycles,
            config.l1_data_cycles,
            config.cache_fill_cycles,
            config.cache_response_cycles,
            3,
        )

    def summary(self) -> dict[str, Any]:
        """Return the levels' statistics and occupancy and the SoC and DDR summaries."""
        self.axi._account()
        return {
            "l1i": {"stats": dict(self.l1i.stats), "occupancy": self.l1i.occupancy()},
            "l1d": {"stats": dict(self.l1d.stats), "occupancy": self.l1d.occupancy()},
            "l2": {"stats": dict(self.l2.stats), "occupancy": self.l2.occupancy()},
            "line_size_adapter": dict(self.adapter.stats),
            "prefetcher": dict(self.prefetcher.stats),
            "axi": dict(self.axi.stats),
            "soc": self.soc.summary(),
            "ddr": self.controller.summary(),
        }


MemoryHierarchy = CpuTopMemoryHierarchy


# Scalar replay counts from RS selection. The next edge launches stage 2,
# then the product pipeline (int_muldiv_shim) feeds the registered CDB.
SELECT_TO_LAUNCH = 1
CDB_REGISTER = 1
ALU2_DEPTH = 2
MUL_DEPTH = 4
MULH_DEPTH = 6
MULW_DEPTH = 1
CLMUL_DEPTH = 1
L0_HIT_CYCLES = 3  # Resident dependent chase, including the early load token.
LOCAL_LOOKUP_CYCLES = 2  # MEM_RS selection to AGU to the SQ/L0 stage.
EXECUTE_REDIRECT_CYCLES = 2
RECOVERY_BLOCK_CYCLES = 2
# From an AXI B/R handshake to the next request on data ID 32:
# registered reply, fabric pending register, AXI address register.
LOCAL_DATA_TURNOVER = 3
LOCAL_WRITE_DONE = 2  # Master reply register then adapter o_write_done.


@dataclass(frozen=True)
class MicroOp:
    """One micro-op of a workload.

    It names its kind, fetch and data addresses, the micro-ops it depends
    on, and whether it is a mispredicted branch.
    """

    op_id: int
    kind: str  # alu, branch, load, store
    fetch_address: int
    data_address: int | None = None
    depends_on: tuple[int, ...] = ()
    mispredict: bool = False
    execution_cycles: int | None = None
    memory_bytes: int = 8
    instruction: int = 0  # expanded encoding when replaying a captured stream
    store_base: int | None = None  # Producer ID of the address operand.


@dataclass
class RobEntry:
    """The ROB state of a dispatched micro-op."""

    op: MicroOp
    dispatched_cycle: int
    issued: bool = False
    done: bool = False
    rs_issued: bool = False  # left MEM_RS for the LQ or SQ
    address_known: bool = False
    load_ready_cycle: int = 0
    needs_probe: bool = False
    forwarded: bool = False
    fault: bool = False
    retired: bool = False
    operands_ready_cycle: int = 0
    retired_cycle: int = -1
    rs_slot: int = -1


@dataclass
class StoreAddressPort:
    """One dispatch slot's sq_early_addr_pipeline, for untranslated stores."""

    fresh: RobEntry | None = None
    candidate: RobEntry | None = None
    hold: RobEntry | None = None
    repair: RobEntry | None = None
    answer: RobEntry | None = None

    def advance(self, completed: set[int]) -> RobEntry | None:
        """Send fresh, held or repaired addresses, in SQ port priority order."""
        update = self.fresh or self.hold or self.answer
        if self.fresh is None:
            self.hold = None
        self.fresh = None
        if self.answer is not update and self.hold is None:
            self.hold = self.answer
        self.answer, self.repair = self.repair, None
        # Each slot watches one unready base on both registered CDB lanes.
        # A replacement or a full hold leaves MEM_RS as the fallback.
        store = self.candidate
        if store is not None and (store.rs_issued or store.op.store_base in completed):
            self.candidate = None
            if not store.rs_issued and self.hold is None:
                self.hold = store
        return update


def _steer_load_base(move: MicroOp, load: MicroOp) -> bool:
    """cpu_ooo.copy_ld_go and MOV_LOAD_STEER read the move's source for LD."""
    a, b = move.instruction, load.instruction
    rd = (a >> 7) & 31
    if b & 0x707F != 0x3003 or (b >> 7) & 31 == 0:  # LD to a nonzero register
        return False
    if a & 0xFFF0707F == 0x13:  # ADDI rd,rs,0
        source = (a >> 15) & 31
    elif a & 0xFE0FF07F == 0x33:  # ADD rd,x0,rs
        source = (a >> 20) & 31
        if source == rd:
            return False
    else:
        return False
    return rd != 0 and source != 0 and rd == (b >> 15) & 31


class FrostPipeline:
    """``platform_top.sv`` composition joining ``cpu_top`` (pipeline + caches + AXI master) and ``soc_top``.

    Another project can pass a custom ``soc: SocTopPort`` (or ``controller: DdrController``)
    to evaluate an alternative SoC interconnect or memory controller against the
    same ``cpu_top`` model.
    """

    def __init__(
        self,
        config: ModelConfig,
        program: list[MicroOp],
        controller: DdrController | None = None,
        soc: SocTopPort | None = None,
        frontend: FetchFrontend | None = None,
        l0_hit_cycles: int | None = None,
        scalar_replay: bool = False,
    ) -> None:
        """Set up the pipeline, caches, and SoC to run program."""
        self.config = config
        self.program = program
        self.frontend = frontend
        self.l0_hit_cycles = (
            l0_hit_cycles
            if l0_hit_cycles is not None
            else (L0_HIT_CYCLES if scalar_replay else 1)
        )
        self.scalar_replay = scalar_replay
        self.loop = EventLoop()
        self.soc: SocTopPort = soc or SocTopModel(
            config, self.loop, controller=controller
        )
        self.memory = CpuTopMemoryHierarchy(
            config, self.loop, controller=controller, soc=self.soc
        )
        self.rob: deque[RobEntry] = deque()
        self.entries: dict[int, RobEntry] = {}
        self.completed_ids: set[int] = set()
        self._load_ready_cycles: dict[int, int] = {}
        self._early_ready_ids: set[int] = set()
        self._early_mem_ready_ids: set[int] = set()
        self.alu_stage: list[RobEntry | None] = [None, None]
        self.alu_pending: list[deque[RobEntry]] = [deque(), deque()]
        self.alu_ready = (True, True)
        self._alu_wakeups: set[int] = set()
        self._early_product: int | None = None
        self._load_was_staged = False
        self._registered_cdb_count = 0
        self.l0_cache: dict[int, int] = {}
        self.l0_store_dword: int | None = None
        self.l0_store_cycle = -2
        self.fetch_state: dict[int, str] = {}
        self.next_dispatch = 0
        self.retired = 0
        self.int_rs_in_use = 0
        self.mul_rs_in_use = 0
        self.checkpoints_in_use = 0
        self.int_slots: list[RobEntry | None] = [None] * config.int_rs_entries
        self.mul_slots: list[RobEntry | None] = [None] * config.mul_rs_entries
        self.mem_slots: list[RobEntry | None] = [None] * config.mem_rs_entries
        self.dispatch_occupancy: dict[str, int] | None = None
        self.dispatch_free_slots: dict[str, list[int]] = {}
        self.mul_results: set[int] = set()
        self.backend_blocked_until = 0
        self.recovery_hold_until = 0
        self.mem_rs_in_use = 0
        self.lq_in_use = 0
        self.sq_in_use = 0
        self.sq_entries: dict[int, RobEntry] = {}
        self.address_ports = [StoreAddressPort() for _ in range(config.dispatch_width)]
        self.committed_stores: deque[RobEntry] = deque()
        self.local_data_busy = False
        self.next_store_launch = 0
        self.completions: list[RobEntry] = []
        self.frontend_blocked_until = 0
        self.stats: Counter = Counter()
        self.max_occupancy: Counter = Counter()

    def _fetch_line(self, address: int) -> int:
        return address // self.config.l1_line_bytes

    def _issue_fetches(self) -> None:
        limit = min(
            len(self.program),
            self.next_dispatch
            + self.config.decoded_queue_bundles * self.config.dispatch_width,
        )
        for index in range(self.next_dispatch, limit):
            line = self._fetch_line(self.program[index].fetch_address)
            if line in self.fetch_state:
                continue
            request = Request(
                address=line * self.config.l1_line_bytes,
                is_write=False,
                source="fetch",
                request_id=("ifetch", line),
                complete=lambda ok, line=line: self._fetch_done(line, ok),
                bytes_size=self.config.l1_line_bytes,
            )
            if not self.memory.l1i.submit(request):
                self.stats["l1i_request_backpressure"] += 1
                break
            self.fetch_state[line] = "pending"
            self.stats["fetch_requests"] += 1

    def _fetch_done(self, line: int, ok: bool) -> None:
        self.fetch_state[line] = "ready" if ok else "error"

    def _station(self, op: MicroOp) -> str:
        if op.kind in {"load", "store"}:
            return "mem_rs"
        if self.scalar_replay:
            if op.instruction & 127 == 0x6F:
                return "none"
            if (
                instruction_execution_cycles(op.instruction)
                > SELECT_TO_LAUNCH + CDB_REGISTER
            ):
                return "mul_rs"
        return "int_rs"

    def _snapshot_dispatch(self) -> None:
        """Snapshot registered full/full_for_2 before this cycle's releases.

        dispatch.sv admits the entire bundle; reservation_station.sv chooses
        the lowest slot from the old valid vector, before issue clears it.
        """
        self.dispatch_occupancy = {
            "rob": len(self.rob),
            "int_rs": self.int_rs_in_use,
            "mul_rs": self.mul_rs_in_use,
            "mem_rs": self.mem_rs_in_use,
            "lq": self.lq_in_use,
            "sq": self.sq_in_use,
            "checkpoint": self.checkpoints_in_use,
        }
        self.dispatch_free_slots = {
            name: [i for i, entry in enumerate(slots) if entry is None]
            for name, slots in (
                ("int_rs", self.int_slots),
                ("mul_rs", self.mul_slots),
                ("mem_rs", self.mem_slots),
            )
        }

    def _bundle_stall(self, ops: list[MicroOp]) -> str | None:
        if self.dispatch_occupancy is None:
            self._snapshot_dispatch()
        assert self.dispatch_occupancy is not None
        demand: Counter[str] = Counter(rob=len(ops))
        for op in ops:
            demand[self._station(op)] += 1
            if op.kind in {"load", "store", "branch"}:
                demand[
                    {"load": "lq", "store": "sq", "branch": "checkpoint"}[op.kind]
                ] += 1
        capacity = {
            "rob": self.config.rob_entries,
            "int_rs": self.config.int_rs_entries,
            "mul_rs": self.config.mul_rs_entries,
            "mem_rs": self.config.mem_rs_entries,
            "lq": self.config.load_queue_entries,
            "sq": self.config.store_queue_entries,
            "checkpoint": self.config.checkpoints,
        }
        return next(
            (
                name
                for name, limit in capacity.items()
                if self.dispatch_occupancy[name] + demand[name] > limit
            ),
            None,
        )

    def _can_dispatch(self, op: MicroOp) -> str | None:
        if len(self.rob) >= self.config.rob_entries:
            return "rob"
        if (
            op.kind in {"alu", "branch"}
            and self.int_rs_in_use >= self.config.int_rs_entries
        ):
            return "int_rs"
        if (
            op.kind in {"load", "store"}
            and self.mem_rs_in_use >= self.config.mem_rs_entries
        ):
            return "mem_rs"
        if op.kind == "load" and self.lq_in_use >= self.config.load_queue_entries:
            return "lq"
        if op.kind == "store" and self.sq_in_use >= self.config.store_queue_entries:
            return "sq"
        return None

    def _dispatch(self) -> None:
        if self.loop.cycle < self.frontend_blocked_until:
            self.stats["frontend_recovery_stall"] += 1
            return
        if self.scalar_replay and self.loop.cycle < self.backend_blocked_until:
            self.stats["dispatch_stall_recovery"] += 1
            return
        dispatched = 0
        available = self.config.dispatch_width
        if self.frontend is not None:
            if not self.frontend.decoded:
                self.stats["frontend_fetch_stall"] += 1
                return
            bundle = self.frontend.decoded[0]
            if bundle[0].index != self.next_dispatch:
                raise AssertionError(
                    "frontend and backend instruction cursors diverged"
                )
            available = min(available, len(bundle))
        if self.scalar_replay:
            reason = self._bundle_stall(
                self.program[self.next_dispatch : self.next_dispatch + available]
            )
            if reason:
                self.stats[f"dispatch_stall_{reason}"] += 1
                return
        while dispatched < available and self.next_dispatch < len(self.program):
            op = self.program[self.next_dispatch]
            if (
                self.frontend is None
                and self.fetch_state.get(self._fetch_line(op.fetch_address)) != "ready"
            ):
                self.stats["frontend_fetch_stall"] += 1
                break
            reason = None if self.scalar_replay else self._can_dispatch(op)
            if reason:
                self.stats[f"dispatch_stall_{reason}"] += 1
                break
            if self.scalar_replay and dispatched == 1 and op.kind == "load":
                move = self.program[self.next_dispatch - 1]
                if _steer_load_base(move, op):
                    op = dataclasses.replace(op, depends_on=move.depends_on)
                    self.stats["move_ld_steered"] += 1
            entry = RobEntry(op=op, dispatched_cycle=self.loop.cycle)
            if self.scalar_replay and any(
                dep in self.entries
                and self.entries[dep].done
                and (
                    not self.entries[dep].retired
                    or self.entries[dep].retired_cycle == self.loop.cycle
                )
                for dep in op.depends_on
            ):
                # A live RAT rename is unready even when its ROB producer is
                # done. Dispatch registers the tag, then indexed repair writes
                # the resident operand one edge later. Production INT/MUL/MEM
                # disable ISSUE_REPAIR_BYPASS, as does a deferred CDB match on
                # the dispatch edge (reservation_station.sv).
                entry.operands_ready_cycle = self.loop.cycle + 2
                self.stats["dispatch_done_repairs"] += 1
            self.rob.append(entry)
            self.entries[op.op_id] = entry
            station = self._station(op)
            if self.scalar_replay and op.kind == "branch":
                self.checkpoints_in_use += 1
            if station == "none":
                # JAL's ROB link value is ready at allocation; no station/CDB.
                entry.issued = True
                self._mark_done(entry)
                if op.mispredict:
                    self.loop.after(
                        EXECUTE_REDIRECT_CYCLES,
                        lambda entry=entry: self._recover_branch(entry),
                    )
            elif station in {"int_rs", "mul_rs"}:
                if self.scalar_replay:
                    slots = self.int_slots if station == "int_rs" else self.mul_slots
                    entry.rs_slot = self.dispatch_free_slots[station].pop(0)
                    slots[entry.rs_slot] = entry
                if station == "int_rs":
                    self.int_rs_in_use += 1
                else:
                    self.mul_rs_in_use += 1
            else:
                if self.scalar_replay:
                    entry.rs_slot = self.dispatch_free_slots[station].pop(0)
                    self.mem_slots[entry.rs_slot] = entry
                self.mem_rs_in_use += 1
                if op.kind == "load":
                    self.lq_in_use += 1
                else:
                    self.sq_in_use += 1
                    if self.scalar_replay:
                        self.sq_entries[op.op_id] = entry
                        self._dispatch_store(entry, dispatched)
            self.next_dispatch += 1
            dispatched += 1
            self.stats["dispatched"] += 1
        if self.frontend is not None and dispatched:
            self.frontend.consume(dispatched)
        self.dispatch_occupancy = None

    def _dispatch_store(self, entry: RobEntry, slot: int) -> None:
        """Register a ready base for the next SQ edge or request repair."""
        port = self.address_ports[slot]
        tag = entry.op.store_base
        base = self.entries.get(tag) if tag is not None else None
        if tag is None or (
            base is not None and base.retired and base.retired_cycle < self.loop.cycle
        ):
            port.fresh = entry
        elif base is not None and base.done:
            # The slot's own indexed done answer takes an extra edge.
            port.candidate = None
            port.repair = entry
        else:
            port.candidate = entry

    def _deps_ready(self, entry: RobEntry) -> bool:
        if self.loop.cycle < entry.operands_ready_cycle:
            return False
        for dep in entry.op.depends_on:
            if self.scalar_replay:
                if dep in self.completed_ids or dep in self._alu_wakeups:
                    continue
                station = self._station(entry.op)
                if station == "int_rs" and dep == self._early_product:
                    continue
                if station == "mem_rs" and dep in self._early_mem_ready_ids:
                    continue
                if dep not in self._early_ready_ids:
                    return False
            elif dep not in self._early_ready_ids and (
                dep not in self.completed_ids
                or (
                    entry.op.kind in {"load", "store"}
                    and self._load_ready_cycles.get(dep, 0) > self.loop.cycle
                )
            ):
                return False
        return True

    def _complete_later(self, entry: RobEntry, delay: int) -> None:
        self.loop.after(delay, lambda entry=entry: self.completions.append(entry))

    def _mark_done(self, entry: RobEntry) -> None:
        entry.done = True
        self.completed_ids.add(entry.op.op_id)
        self.stats["completed"] += 1

    def _recover_branch(self, entry: RobEntry) -> None:
        """RS select -> stage 2 -> early_mispredict_active (two edges).

        early_misprediction_recovery.sv registers early_launch, then the
        backend partial flush; both phases block dispatch/issue. Recovery
        runs independently of CDB arbitration, including for JALR.
        """
        if self.frontend is not None:
            self.frontend.request_redirect("execute", entry.op.op_id + 1)
        else:
            self.frontend_blocked_until = self.loop.cycle + RECOVERY_BLOCK_CYCLES
        self.backend_blocked_until = self.loop.cycle + RECOVERY_BLOCK_CYCLES
        # backend_recovery_hold_q covers early_mispredict_active only.
        # Older stage-2 packets can drain during the partial flush.
        self.recovery_hold_until = self.loop.cycle + 1
        self.stats["branch_mispredicts"] += 1

    def _issue_scalar(self) -> None:
        """Use the configured INT_RS selector and a separate MUL_RS issue port."""
        ready = [
            entry
            for entry in self.int_slots
            if entry is not None and self._deps_ready(entry)
        ]
        # With AGE_BRANCH_SCHED off, both ports scan in slot order.
        if self.config.int_rs_age_branch_sched:
            ready.sort(key=lambda e: (e.op.kind != "branch", e.op.op_id))
        primary = ready[0] if ready else None
        window = self.config.int_rs_issue2_window or self.config.int_rs_entries
        secondary = next(
            (
                e
                for e in ready[1:]
                if e.op.kind != "branch"
                and e.rs_slot < window
                and (
                    self.config.int_rs_b2b_port1
                    or self._alu_wakeups.isdisjoint(e.op.depends_on)
                )
            ),
            None,
        )
        for port, entry in enumerate((primary, secondary)):
            if entry is None or port >= self.config.alu_issue_width:
                continue
            if not self.alu_ready[port]:
                self.stats["alu_adapter_stall"] += 1
                continue
            self.alu_stage[port] = entry
            entry.issued = True
            self.int_slots[entry.rs_slot] = None
            self.int_rs_in_use -= 1
            self.stats[f"int_port_{port}_issued"] += 1

        mul = next(
            (
                entry
                for entry in self.mul_slots
                if entry is not None and self._deps_ready(entry)
            ),
            None,
        )
        if mul is not None:
            cycles = mul.op.execution_cycles or instruction_execution_cycles(
                mul.op.instruction
            )
            result_cycle = self.loop.cycle + cycles - CDB_REGISTER
            # Direct products have priority and bypass the output FIFO.
            # Only an earlier reservation of the same result cycle blocks.
            if result_cycle in self.mul_results:
                self.stats["mul_collision_stall"] += 1
                return
            mul.issued = True
            self.mul_slots[mul.rs_slot] = None
            self.mul_rs_in_use -= 1
            self.mul_results.add(result_cycle)
            self.loop.after(
                result_cycle - self.loop.cycle,
                lambda: self.mul_results.remove(result_cycle),
            )
            self._complete_later(mul, cycles - CDB_REGISTER)
            self.stats["multiplies_issued"] += 1

    def _needs_sq_probe(self, load: RobEntry) -> bool:
        """lq_sq_exclusion: either group missing proves the beat disjoint."""
        address = load.op.data_address or 0
        hit_a = hit_b = False
        for store in self.sq_entries.values():
            if store.dispatched_cycle > load.dispatched_cycle:
                break
            if not store.address_known:
                return True
            diff = (store.op.data_address or 0) ^ address
            # Different stores can match [6:3] and {8:7,5:4}.
            hit_a |= (diff & 0x078) == 0
            hit_b |= (diff & 0x1B0) == 0
            if hit_a and hit_b:
                return True
        return False

    def _check_stores(self, load: RobEntry) -> bool:
        """Check all older addresses and the youngest overlapping store's bytes."""
        load.forwarded = False
        start = load.op.data_address or 0
        end = start + load.op.memory_bytes
        winner = None
        for store in self.sq_entries.values():
            if store.op.op_id > load.op.op_id:
                break
            if not store.address_known:
                return False
            address = store.op.data_address or 0
            if address < end and address + store.op.memory_bytes > start:
                winner = store
        if winner is None:
            return True
        address = winner.op.data_address or 0
        load.forwarded = (
            winner.done and address <= start and end <= address + winner.op.memory_bytes
        )
        return load.forwarded

    def _issue_scalar_memory(self) -> None:
        """Move one ready memory operation to its queue, then service the LQ."""
        # u_mem_rs.ONEHOT_INDEX_ISSUE picks the lowest ready slot.
        for entry in self.mem_slots:
            if entry is None or not self._deps_ready(entry):
                continue
            entry.rs_issued = True
            self.mem_slots[entry.rs_slot] = None
            self.mem_rs_in_use -= 1
            if entry.op.kind == "store":
                entry.issued = True
                self.loop.after(1, lambda store=entry: self._store_ready(store))
            elif self._is_local_bram(entry.op.data_address or 0):
                # MEM_RS selection at T prepares exclusions for address
                # delivery at T+1. The captured request checks L0 at T+2.
                entry.load_ready_cycle = self.loop.cycle + LOCAL_LOOKUP_CYCLES
                entry.needs_probe = self._needs_sq_probe(entry)
            break

        for entry in self.rob:
            if entry.op.kind != "load" or entry.issued or not entry.rs_issued:
                continue
            if self.loop.cycle < entry.load_ready_cycle:
                continue
            local = self._is_local_bram(entry.op.data_address or 0)
            if entry.needs_probe:
                # The single SQ stage can take a replacement on a verdict,
                # but a possible overlap first needs the registered CAM scan.
                self.stats["sq_probes"] += 1
                entry.needs_probe = not self._check_stores(entry)
                if entry.needs_probe:
                    self.stats["load_store_disambiguation_stall"] += 1
                return
            if not local and not self._check_stores(entry):
                self.stats["load_store_disambiguation_stall"] += 1
                continue
            if self._launch_load(
                entry, staged_cycles=LOCAL_LOOKUP_CYCLES if local else 0
            ):
                return

    def _issue(self) -> None:
        if self.scalar_replay:
            self._advance_store_addresses()
            if self.loop.cycle < self.backend_blocked_until:
                self.stats["issue_recovery_stall"] += 1
                return
            self._issue_scalar()
            self._issue_scalar_memory()
            return
        alu_issued = 0
        mem_issued = 0
        mem_rs_issued = 0

        # Synthetic operations have no separate address operand. Keep their
        # conservative unresolved-store barrier.
        first_unresolved_store_id = None
        for r in self.rob:
            if r.op.kind == "store" and not self._deps_ready(r):
                first_unresolved_store_id = r.op.op_id
                break

        for entry in list(self.rob):
            if entry.issued or entry.done:
                continue
            op = entry.op
            if op.kind in {"load", "store"} and not entry.rs_issued:
                # MEM_RS issues one operation per cycle and frees its entry
                # at issue (reservation_station.sv); the LQ or SQ holds it on.
                if mem_rs_issued or not self._deps_ready(entry):
                    continue
                entry.rs_issued = True
                mem_rs_issued += 1
                self.mem_rs_in_use -= 1
                if op.kind == "store":
                    # An ordinary store marks its ROB entry done directly.
                    entry.issued = True
                    self.loop.after(1, lambda entry=entry: self._store_ready(entry))
                    continue
            elif not self._deps_ready(entry):
                continue
            if op.kind in {"alu", "branch"}:
                if alu_issued >= self.config.alu_issue_width:
                    continue
                entry.issued = True
                alu_issued += 1
                self._complete_later(
                    entry, op.execution_cycles or self.config.alu_cycles
                )
            elif op.kind == "load":
                if mem_issued >= self.config.load_issue_width:
                    continue
                if (
                    first_unresolved_store_id is not None
                    and first_unresolved_store_id < op.op_id
                ):
                    self.stats["load_store_disambiguation_stall"] += 1
                    continue

                if self._launch_load(entry):
                    mem_issued += 1

    def _l0_index(self, dword: int) -> int:
        depth = self.config.l0_cache_depth
        if not depth:
            return -1
        # lq_l0_cache folds the low three tag bits into the dword index.
        if (
            self.scalar_replay
            and self._is_local_bram(dword << 3)
            and depth >= 8
            and depth % 8 == 0
        ):
            if depth & (depth - 1):
                # Synthetic configurations can use a non-power-of-two depth.
                tag, index = divmod(dword, depth)
            else:
                tag = (dword << 3) >> self.config.l0_hash_lsb
                index = dword & (depth - 1)
            return index ^ (tag & 7)
        return dword % depth

    def _launch_load(self, entry: RobEntry, staged_cycles: int = 0) -> bool:
        """Serve an eligible load, excluding stages already spent in the LQ."""
        op = entry.op
        addr = op.data_address or 0
        dword = addr >> 3
        l0_idx = self._l0_index(dword)
        suppressed = (
            self.l0_store_dword == dword and self.loop.cycle <= self.l0_store_cycle + 1
        )

        if entry.forwarded or (
            self.config.l0_cache_depth > 0
            and not suppressed
            and self.l0_cache.get(l0_idx) == dword
        ):
            self.stats["sq_forwards" if entry.forwarded else "l0_hits"] += 1
            entry.issued = True
            self.stats["loads_issued"] += 1
            self.loop.after(
                max(1, self.l0_hit_cycles - staged_cycles),
                lambda: self._load_result(entry),
            )
            return True

        def on_load_complete(
            ok: bool,
            entry: RobEntry = entry,
            dword: int = dword,
            l0_idx: int = l0_idx,
        ) -> None:
            if ok:
                if (
                    self.config.l0_cache_depth > 0
                    and self.loop.cycle != self.l0_store_cycle + 1
                ):
                    self.l0_cache[l0_idx] = dword
                    self.stats["l0_fills"] += 1
            else:
                entry.fault = True
                self.stats["memory_faults"] += 1
            self._load_result(entry)

        if self._is_local_bram(addr):
            # Low BRAM is outside the cached tier: the load takes the
            # SoC's local port and never reaches the L1D.
            local_read = AxiTransaction(
                address=addr,
                is_write=False,
                transaction_id=TransactionId("uncached", "fill", 0, 6),
                complete=lambda ok, done=on_load_complete: self.loop.after(
                    max(0, self.config.local_load_pipeline_cycles - staged_cycles),
                    lambda: done(ok),
                ),
                source="uncached",
                axi_id=32,
                bytes_size=op.memory_bytes,
            )
            if not self._submit_local_data(local_read):
                self.stats["load_local_backpressure"] += 1
                return False
            entry.issued = True
            self.stats["l0_misses"] += 1
            self.stats["loads_issued"] += 1
            self.stats["local_loads"] += 1
            return True

        request = Request(
            address=addr,
            is_write=False,
            source="l1d",
            request_id=op.op_id,
            complete=lambda ok, done=on_load_complete: self.loop.after(
                self.config.l1d_return_cycles, lambda: done(ok)
            ),
            bytes_size=op.memory_bytes,
        )
        if self.config.l1d_request_cycles:
            self.loop.after(
                self.config.l1d_request_cycles,
                lambda request=request: self._submit_cached_load(request),
            )
        elif self.memory.l1d.submit(request):
            self.stats["l0_misses"] += 1
        else:
            self.stats["load_cache_backpressure"] += 1
            return False
        entry.issued = True
        self.stats["loads_issued"] += 1
        return True

    def _submit_cached_load(self, request: Request) -> None:
        """Send a launched load after its LQ/router stage, retrying on no credit."""
        if self.memory.l1d.submit(request):
            self.stats["l0_misses"] += 1
        else:
            self.stats["load_cache_backpressure"] += 1
            self.loop.after(1, lambda: self._submit_cached_load(request))

    def _load_result(self, entry: RobEntry) -> None:
        """Free a load's LQ entry as its result enters the CDB stage.

        load_queue.sv frees the entry when cdb_stage captures the result,
        before the broadcast and long before retirement.
        """
        self.lq_in_use -= 1
        self.completions.append(entry)

    def _advance_integer_ports(self) -> None:
        """Move stage 2 to the two ALU adapters using their registered occupancy."""
        first, second = self.alu_stage
        held, held2 = self.alu_pending
        second_full = len(held2) == ALU2_DEPTH
        jalr = first is not None and first.op.instruction & 127 == 0x67
        # tomasulo_wrapper.alu_result_via_alu2: port 0 may borrow space in the
        # second adapter when port 1 has no packet. JALR cannot spill.
        spill = bool(held) and not second_full and second is None and not jalr
        # Stage admission is independent of the next packet's needs. An
        # empty port can refill under pressure. A resident branch without
        # a link does not need a result slot.
        no_result = first is not None and first.op.kind == "branch" and not jalr
        self.alu_ready = (
            first is None or not held or no_result or spill,
            second is None or not second_full,
        )
        self._alu_wakeups.clear()
        if self.loop.cycle < self.recovery_hold_until:
            return
        for port, entry in enumerate(self.alu_stage):
            if entry is None:
                continue
            conditional = entry.op.kind == "branch" and not jalr
            if not conditional:
                # rs_b2b_wakeup is combinational, even on a held stage.
                # A consumer that loses issue must check again next cycle.
                self._alu_wakeups.add(entry.op.op_id)
            if not self.alu_ready[port]:
                continue
            self.alu_stage[port] = None
            if entry.op.mispredict:
                self.loop.after(
                    EXECUTE_REDIRECT_CYCLES - SELECT_TO_LAUNCH,
                    lambda entry=entry: self._recover_branch(entry),
                )
            if conditional:
                self.loop.after(1, lambda entry=entry: self._mark_done(entry))
                self.stats["branches_without_cdb"] += 1
            else:
                self.alu_pending[1 if spill else port].append(entry)

    def _scalar_cdb(self) -> None:
        """Grant MUL, MEM, ALU, ALU2 in order. Broadcast on the next edge."""
        self._advance_integer_ports()
        self._early_product = None
        self._early_ready_ids.clear()
        self._early_mem_ready_ids.clear()
        # The LQ presents one staged load. Buffered BRAM store acknowledgements
        # are not precise uncached completions and do not take its lane.
        load = next((e for e in self.completions if e.op.kind == "load"), None)
        product = next((e for e in self.completions if e.op.kind == "alu"), None)
        early_lane = self._registered_cdb_count < self.config.cdb_width
        granted = 0
        for entry in (product, load):
            if entry is None or granted == self.config.cdb_width:
                continue
            self.completions.remove(entry)
            granted += 1
            self.loop.after(CDB_REGISTER, lambda entry=entry: self._mark_done(entry))
            if not self.config.early_load_wakeup or entry.fault:
                continue
            tag = entry.op.op_id
            if entry is load:
                # MEM_RS also has a dedicated third pre-issue token. INT_RS
                # and MUL_RS need an idle registered lane for the load.
                self._early_mem_ready_ids.add(tag)
                if early_lane:
                    self._early_ready_ids.add(tag)
                    self.stats["early_load_tokens"] += 1
            elif early_lane and load is None and not self._load_was_staged:
                # int_cl_tag_prepared_q needs no load held or taken last cycle.
                self._early_product = tag
                self.stats["early_product_tokens"] += 1
        self._load_was_staged = load is not None
        for pending in self.alu_pending:
            if not pending:
                continue
            if granted == self.config.cdb_width:
                self.stats["cdb_contention"] += 1
                continue
            entry = pending.popleft()
            granted += 1
            self.loop.after(CDB_REGISTER, lambda entry=entry: self._mark_done(entry))
        self._registered_cdb_count = granted

    def _drain_cdb(self) -> None:
        if self.scalar_replay:
            self._scalar_cdb()
            return
        early_lane_available = self._registered_cdb_count < self.config.cdb_width
        self._registered_cdb_count = 0
        self._early_ready_ids.clear()
        if not self.completions:
            return
        self.completions.sort(
            key=lambda e: (0 if e.op.kind == "load" else 1, e.op.op_id)
        )
        admitted = self.completions[: self.config.cdb_width]
        self._registered_cdb_count = len(admitted)
        self.completions = self.completions[self.config.cdb_width :]
        if self.completions:
            self.stats["cdb_contention"] += len(self.completions)
        for entry in admitted:
            entry.done = True
            self.completed_ids.add(entry.op.op_id)
            if entry.op.kind == "load":
                self._load_ready_cycles[entry.op.op_id] = self.loop.cycle + 1
                if (
                    self.config.early_load_wakeup
                    and early_lane_available
                    and not entry.fault
                ):
                    self._early_ready_ids.add(entry.op.op_id)
                    early_lane_available = False
                    self.stats["early_load_tokens"] += 1
            if entry.op.kind in {"alu", "branch"}:
                self.int_rs_in_use -= 1
                if entry.op.kind == "branch" and entry.op.mispredict:
                    if self.frontend is not None:
                        self.loop.after(
                            self.config.branch_recovery_cycles,
                            lambda target=entry.op.op_id + 1: (
                                self.frontend.request_redirect("execute", target)
                            ),
                        )
                    else:
                        self.frontend_blocked_until = max(
                            self.frontend_blocked_until,
                            self.loop.cycle + self.config.branch_recovery_cycles,
                        )
                    self.stats["branch_mispredicts"] += 1
            self.stats["completed"] += 1

    def _advance_store_addresses(self) -> None:
        # Partial flush clears pending repairs. Surviving stores always
        # supply the address again when their MEM_RS packet launches.
        if self.loop.cycle == self.backend_blocked_until - 1:
            self.address_ports = [StoreAddressPort() for _ in self.address_ports]
            return
        for port in self.address_ports:
            update = port.advance(self.completed_ids)
            if update is not None and not update.rs_issued:
                self.loop.after(1, lambda store=update: self._store_address(store))

    def _store_address(self, entry: RobEntry) -> None:
        entry.address_known = True

    def _store_ready(self, entry: RobEntry) -> None:
        """Record an issued store's address and data in its SQ entry."""
        entry.address_known = True
        self._mark_done(entry)

    def _drain_stores(self) -> None:
        """Launch the oldest committed store to local BRAM or the L1D.

        Model L1D acknowledgement one cycle after capture. Local writes
        remain in the SQ until the uncached adapter signals completion.
        """
        if not self.committed_stores or self.loop.cycle < self.next_store_launch:
            return
        address = self.committed_stores[0].op.data_address or 0
        if self._is_local_bram(address):
            self._drain_local_store(address)
            return
        l1d = self.memory.l1d
        if not l1d.store_ready(address):
            self.stats["store_drain_backpressure"] += 1
            return
        store = self.committed_stores.popleft()
        write_more = any(
            not self._is_local_bram(entry.op.data_address or 0)
            for entry in self.committed_stores
        )
        l1d.push_store(address, store.op.memory_bytes, write_more=write_more)
        self.next_store_launch = self.loop.cycle + self.config.store_drain_cycles
        self.loop.after(1, lambda: self._store_acknowledged(store))
        self.stats["stores_drained"] += 1
        if self.config.l0_cache_depth > 0:
            dword = address >> 3
            l0_idx = dword % self.config.l0_cache_depth
            if self.l0_cache.get(l0_idx) == dword:
                self.stats["l0_store_updates"] += 1

    def _is_local_bram(self, address: int) -> bool:
        """Return whether address lies in the low-BRAM aperture."""
        soc = self.config.soc
        return soc.bram_base <= address < soc.bram_base + soc.bram_bytes

    def _submit_local_data(self, request: AxiTransaction) -> bool:
        """Serialize scalar data on ID 32 independently of fetch IDs 34/35."""
        if not self.scalar_replay:
            return self.soc.submit_axi(request)
        if self.local_data_busy:
            return False

        def release() -> None:
            self.local_data_busy = False

        def response(ok: bool) -> None:
            # cpu_uncached_adapter can turn over on the registered reply.
            # cpu_memory_fabric and cpu_axi_master then stage the next AW/AR.
            self.loop.after(LOCAL_DATA_TURNOVER, release)
            if request.is_write:
                self.loop.after(LOCAL_WRITE_DONE, lambda: request.complete(ok))
            else:
                # The measured load pipeline already includes the reply path.
                request.complete(ok)

        if not self.soc.submit_axi(dataclasses.replace(request, complete=response)):
            return False
        self.local_data_busy = True
        return True

    def _drain_local_store(self, address: int) -> None:
        """Write the oldest committed store to low BRAM through the local port.

        The adapter's write-done pulse frees the SQ entry. A resident L0
        dword takes the store's value.
        """
        store = self.committed_stores[0]
        write = AxiTransaction(
            address=address,
            is_write=True,
            transaction_id=TransactionId("uncached", "writeback", 0, 6),
            complete=lambda _ok: self._store_acknowledged(store),
            source="uncached",
            axi_id=32,
            bytes_size=store.op.memory_bytes,
        )
        if not self._submit_local_data(write):
            self.stats["store_drain_backpressure"] += 1
            return
        self.committed_stores.popleft()
        self.stats["stores_drained"] += 1
        self.stats["local_stores"] += 1
        if self.config.l0_cache_depth > 0:
            dword = address >> 3
            index = self._l0_index(dword)
            hit = self.l0_cache.get(index) == dword
            if self.scalar_replay:
                # STORE_DEFER suppresses the launching dword and the pending
                # update. A full strobe can allocate even on a tag miss.
                full = store.op.memory_bytes == 8 and address % 8 == 0
                if hit or full:
                    self.l0_store_dword = dword
                    self.l0_store_cycle = self.loop.cycle

                    def update() -> None:
                        self.l0_cache[index] = dword
                        self.stats["l0_store_allocations"] += int(full)
                        self.stats["l0_store_updates"] += 1

                    self.loop.after(1, update)
            elif hit:
                self.stats["l0_store_updates"] += 1

    def _store_acknowledged(self, store: RobEntry) -> None:
        self.sq_in_use -= 1
        if self.scalar_replay:
            del self.sq_entries[store.op.op_id]

    def _retire(self) -> None:
        retired = 0
        while retired < self.config.retire_width and self.rob:
            entry = self.rob[0]
            if not entry.done:
                self.stats["retire_head_not_ready"] += 1
                break
            # reorder_buffer.entry_next_ok_2wide excludes recovering branches
            # from slot 2. Serial instructions and unresolved misses retire alone.
            solo = self.scalar_replay and (
                entry.op.mispredict or entry.op.instruction & 127 in {0x0F, 0x73}
            )
            if retired and solo:
                break
            self.rob.popleft()
            entry.retired = True
            entry.retired_cycle = self.loop.cycle
            if self.scalar_replay and entry.op.kind == "branch":
                self.checkpoints_in_use -= 1
            self.retired += 1
            retired += 1
            self.stats["retired"] += 1
            if entry.op.kind == "store":
                # A committed store keeps its SQ entry until it drains.
                self.committed_stores.append(entry)
            if solo:
                break
        if self.scalar_replay:
            self.stats[f"commit_{retired}"] += 1

    def _record_occupancy(self) -> None:
        if self.scalar_replay:
            self.max_occupancy["mul_rs"] = max(
                self.max_occupancy["mul_rs"], self.mul_rs_in_use
            )
        n_rob = len(self.rob)
        if n_rob > self.max_occupancy["rob"]:
            self.max_occupancy["rob"] = n_rob
        if self.int_rs_in_use > self.max_occupancy["int_rs"]:
            self.max_occupancy["int_rs"] = self.int_rs_in_use
        if self.mem_rs_in_use > self.max_occupancy["mem_rs"]:
            self.max_occupancy["mem_rs"] = self.mem_rs_in_use
        if self.lq_in_use > self.max_occupancy["lq"]:
            self.max_occupancy["lq"] = self.lq_in_use
        if self.sq_in_use > self.max_occupancy["sq"]:
            self.max_occupancy["sq"] = self.sq_in_use
        if self.sq_in_use >= self.config.store_queue_entries:
            self.stats["sq_full_cycles"] += 1
        records = len(self.memory.l1d.records)
        if records > self.max_occupancy["store_records"]:
            self.max_occupancy["store_records"] = records

    def run(self, max_cycles: int = 2_000_000) -> dict[str, Any]:
        """Run until every micro-op retires; return cycles, IPC, and statistics.

        Raise RuntimeError after max_cycles cycles.
        """
        start_time = time.perf_counter()
        while self.retired < len(self.program):
            if self.loop.cycle >= max_cycles:
                raise RuntimeError(f"model timed out after {max_cycles} cycles")
            if self.scalar_replay:
                self._snapshot_dispatch()
            self.loop.run_ready()
            self._drain_cdb()
            self._retire()
            self._drain_stores()
            # The L1D controller honors grant/store priority and FIFO reads by
            # default; with l1d_recall_controller=True it also services recalls,
            # credited read turns, circular read selection, and buffered hints.
            self.memory.l1d.step()
            self.memory.l1d.service_replays()
            self._issue()
            self.memory.l1d.step_after_loads()
            if self.frontend is not None:
                self.frontend.step(self.loop.cycle)
            before_dispatch = self.next_dispatch
            self._dispatch()
            if self.scalar_replay:
                self.stats[f"dispatch_{self.next_dispatch - before_dispatch}"] += 1
                self.stats["rob_occupancy_sum"] += len(self.rob)
            if self.frontend is None:
                self._issue_fetches()
            self._record_occupancy()
            self.loop.cycle += 1
        elapsed_s = time.perf_counter() - start_time
        mem_summary = self.memory.summary()
        result = {
            "model_version": MODEL_VERSION,
            "configuration": configuration_record(self.config),
            "cycles": self.loop.cycle,
            "retired": self.retired,
            "ipc": self.retired / max(1, self.loop.cycle),
            "wall_time_seconds": round(elapsed_s, 6),
            "simulated_cycles_per_second": int(self.loop.cycle / max(1e-9, elapsed_s)),
            "micro_ops_per_second": int(self.retired / max(1e-9, elapsed_s)),
            "pipeline": {
                "stats": dict(self.stats),
                "max_occupancy": dict(self.max_occupancy),
            },
            "cpu_top": {
                "pipeline": {
                    "stats": dict(self.stats),
                    "max_occupancy": dict(self.max_occupancy),
                },
                "l1i": mem_summary["l1i"],
                "l1d": mem_summary["l1d"],
                "l2": mem_summary["l2"],
                "line_size_adapter": mem_summary["line_size_adapter"],
                "prefetcher": mem_summary["prefetcher"],
                "axi_master": mem_summary["axi"],
            },
            "soc_top": mem_summary["soc"],
            "memory": mem_summary,
        }
        if self.frontend is not None:
            result["frontend"] = self.frontend.summary()
        return result


class ProgramBuilder:
    """Build a list of micro-ops with sequential IDs."""

    def __init__(self) -> None:
        """Start with no micro-ops."""
        self.ops: list[MicroOp] = []

    def emit(
        self,
        kind: str,
        fetch_address: int,
        data_address: int | None = None,
        depends_on: Iterable[int] = (),
        mispredict: bool = False,
    ) -> int:
        """Append a micro-op and return its ID."""
        op_id = len(self.ops)
        self.ops.append(
            MicroOp(
                op_id, kind, fetch_address, data_address, tuple(depends_on), mispredict
            )
        )
        return op_id


def workload_redis_kv(seed: int, requests: int = 96) -> list[MicroOp]:
    """Return a key-value mix: four dependent lookups per request.

    Most keys come from a hot set; some requests store, and some
    branches mispredict.
    """
    rng = random.Random(seed)
    b = ProgramBuilder()
    code_base, data_base = 0x8000_0000, 0x8400_0000
    hot_keys = 12 * 1024  # 384 KiB of cache lines, intentionally L1D-relevant.
    all_keys = 320 * 1024  # 10 MiB working set, exceeds L2.
    for request in range(requests):
        pc = code_base + ((request * 196) % (12 * 1024))
        last = b.emit("alu", pc)
        for lookup in range(4):
            key = (
                rng.randrange(hot_keys)
                if rng.random() < 0.80
                else rng.randrange(all_keys)
            )
            load = b.emit("load", pc + 4 + lookup * 4, data_base + key * 32, (last,))
            last = b.emit("alu", pc + 28 + lookup * 4, depends_on=(load,))
        if request % 5 == 0:
            b.emit("store", pc + 52, data_base + rng.randrange(hot_keys) * 32, (last,))
        b.emit("branch", pc + 60, depends_on=(last,), mispredict=(request % 17 == 0))
    return b.ops


def workload_http_api(seed: int, requests: int = 96) -> list[MicroOp]:
    """Return a request-handling mix.

    Each request makes six dependent field loads, two branches, and a store.
    """
    rng = random.Random(seed)
    b = ProgramBuilder()
    code_base, data_base = 0x8100_0000, 0x8600_0000
    for request in range(requests):
        pc = code_base + ((request * 224) % (24 * 1024))
        last = b.emit("alu", pc)
        for field_idx in range(6):
            line = (request * 7 + field_idx * 151 + rng.randrange(0, 32)) % (256 * 1024)
            load = b.emit(
                "load", pc + 4 + field_idx * 4, data_base + line * 32, (last,)
            )
            last = b.emit("alu", pc + 44 + field_idx * 4, depends_on=(load,))
            if field_idx in {1, 4}:
                last = b.emit(
                    "branch",
                    pc + 80 + field_idx * 4,
                    depends_on=(last,),
                    mispredict=((request + field_idx) % 29 == 0),
                )
        b.emit(
            "store", pc + 96, data_base + ((request * 13) % (64 * 1024)) * 32, (last,)
        )
    return b.ops


def workload_faas_cold(seed: int, invocations: int = 40) -> list[MicroOp]:
    """Return a cold-start mix: each invocation runs from its own code and heap."""
    rng = random.Random(seed)
    b = ProgramBuilder()
    for invocation in range(invocations):
        # Unique 32 KiB code image per function within the 1 GiB DDR aperture.
        code_base = 0x9000_0000 + invocation * 0x8000
        heap_base = 0xA000_0000 + invocation * 0x20000
        last = b.emit("alu", code_base)
        for step in range(24):
            pc = code_base + step * 64
            load = b.emit(
                "load",
                pc + 4,
                heap_base + ((step * 97 + rng.randrange(64)) % 4096) * 32,
                (last,),
            )
            last = b.emit("alu", pc + 16, depends_on=(load,))
            if step % 6 == 5:
                b.emit("store", pc + 24, heap_base + ((step * 13) % 4096) * 32, (last,))
            if step % 8 == 7:
                last = b.emit(
                    "branch", pc + 36, depends_on=(last,), mispredict=(step == 15)
                )
    return b.ops


def workload_linux_service(seed: int, requests: int = 80) -> list[MicroOp]:
    """Return a service mix.

    Each request makes eight dependent loads from user and kernel data, then a
    store and a branch.
    """
    rng = random.Random(seed)
    b = ProgramBuilder()
    code_base, user_base, kernel_base = 0x8200_0000, 0x8800_0000, 0x8C00_0000
    for request in range(requests):
        pc = code_base + ((request * 176) % (32 * 1024))
        last = b.emit("alu", pc)
        for access in range(8):
            base = kernel_base if access in {2, 3, 6} else user_base
            line = (request * 31 + access * 733 + rng.randrange(128)) % (192 * 1024)
            load = b.emit("load", pc + 4 + access * 4, base + line * 32, (last,))
            last = b.emit("alu", pc + 52 + access * 4, depends_on=(load,))
        b.emit(
            "store", pc + 96, user_base + ((request * 19) % (96 * 1024)) * 32, (last,)
        )
        b.emit("branch", pc + 108, depends_on=(last,), mispredict=(request % 23 == 0))
    return b.ops


def workload_memory_stress(seed: int, operations: int = 960) -> list[MicroOp]:
    """Return independent loads over 40 MiB; every seventh feeds a store."""
    rng = random.Random(seed)
    b = ProgramBuilder()
    # Keep code and data inside FROST's default 1 GiB cached DDR aperture [0x8000_0000, 0xC000_0000).
    code_base, data_base = 0x8300_0000, 0x9400_0000
    for index in range(operations):
        pc = code_base + ((index * 4) % 4096)
        line = ((index * 129) + rng.randrange(0, 64)) % (640 * 1024)
        load = b.emit("load", pc, data_base + line * 64)
        if index % 7 == 0:
            b.emit(
                "store", pc + 4, data_base + ((line + 3) % (640 * 1024)) * 64, (load,)
            )
    return b.ops


def workload_coremark(seed: int, operations: int = 3600) -> list[MicroOp]:
    """Model CoreMark kernel micro-ops: list traversal, matrix ops, state machine & CRC.

    Its data starts cold in DDR. L0 misses use the coherent L1D's hit path
    or controller, and the length sets how far the cold start
    weighs against the loops' steady state. The CI check compares the BRAM
    tier's ``coremark_bram`` instead.
    """
    return _coremark_ops(operations, 0x8000_0000, 0x1_0000)


def workload_coremark_bram(seed: int) -> list[MicroOp]:
    """Require the compiled program's instruction stream for BRAM calibration."""
    raise ValueError(
        "coremark_bram requires --instruction-trace from the same RTL capture"
    )


def _coremark_ops(operations: int, region: int, stride: int) -> list[MicroOp]:
    """Return the CoreMark micro-ops with its arrays stride bytes apart in region."""
    b = ProgramBuilder()
    code_base = region + 0x2000
    data_base = region + stride
    matrix_base = region + 2 * stride
    list_base = region + 3 * stride
    crc_table_base = region + 4 * stride

    # 1. Linked list traversal (pointer chasing + data extraction)
    last_ptr = b.emit("alu", code_base)
    for node in range(16):
        pc = code_base + (node * 16) % 512
        load_ptr = b.emit("load", pc, list_base + ((node * 64) % 2048), (last_ptr,))
        load_val = b.emit(
            "load", pc + 4, list_base + ((node * 64 + 32) % 2048), (load_ptr,)
        )
        cmp_alu = b.emit("alu", pc + 8, depends_on=(load_val,))
        b.emit("branch", pc + 12, depends_on=(cmp_alu,), mispredict=(node % 64 == 63))
        last_ptr = load_ptr

    # 2. Matrix, State Machine, CRC interleaved loops (matching GCC 15.3.0 PGO code)
    acc0 = b.emit("alu", code_base + 0x600)
    acc1 = b.emit("alu", code_base + 0x604)
    state = b.emit("alu", code_base + 0x608)
    crc = b.emit("alu", code_base + 0x60C)

    for i in range(operations - 16):
        pc = code_base + 0x1000 + ((i * 12) % 1024)
        phase = i % 4
        if phase == 0:
            m0 = b.emit("load", pc, matrix_base + ((i * 16) % 2048))
            acc0 = b.emit("alu", pc + 4, depends_on=(m0, acc0))
            if i % 12 == 0:
                b.emit("store", pc + 8, matrix_base + (((i + 1) * 16) % 2048), (acc0,))
        elif phase == 1:
            m1 = b.emit("load", pc, matrix_base + 1024 + ((i * 16) % 2048))
            acc1 = b.emit("alu", pc + 4, depends_on=(m1, acc1))
        elif phase == 2:
            ch = b.emit("load", pc, data_base + ((i * 8) % 1024))
            state = b.emit("alu", pc + 4, depends_on=(ch, state))
            # Branch mispredict rate matches measured RTL rate (< 0.2%)
            b.emit("branch", pc + 8, depends_on=(state,), mispredict=(i % 550 == 0))
        else:
            table_idx = b.emit("alu", pc, depends_on=(crc,))
            crc_val = b.emit(
                "load",
                pc + 4,
                crc_table_base + ((i * 4) % 1024),
                depends_on=(table_idx,),
            )
            crc = b.emit("alu", pc + 8, depends_on=(crc_val, crc))

    return b.ops


WORKLOADS: dict[str, Callable[[int], list[MicroOp]]] = {
    "redis_kv": workload_redis_kv,
    "http_api": workload_http_api,
    "faas_cold": workload_faas_cold,
    "linux_service": workload_linux_service,
    "memory_stress": workload_memory_stress,
    "coremark": workload_coremark,
}

# Workloads outside the synthetic sweeps: the CI check requires an instruction stream.
REPLAY_WORKLOADS: dict[str, Callable[[int], list[MicroOp]]] = {
    "coremark_bram": workload_coremark_bram,
}


def _named_workloads() -> dict[str, Callable[[int], list[MicroOp]]]:
    """Return the synthetic sweep workloads and the instruction-replay entry."""
    return {**WORKLOADS, **REPLAY_WORKLOADS}


def run_workload(
    config: ModelConfig,
    workload_name: str,
    seed: int,
    instruction_trace: Path | None = None,
    manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run a named workload on config and return the result.

    The result also names the workload, its seed, and its micro-op count.
    Synthetic CoreMark starts with every fetch line ready. CoreMark BRAM
    requires the binary-bound instruction stream and uses decoupled fetch.
    """
    if workload_name == "coremark_bram" and instruction_trace is not None:
        stream = read_stream(instruction_trace, manifest)
        if (
            stream.metadata["benchmark"] != "coremark"
            or stream.metadata["memory_tier"] != "bram"
        ):
            raise ValueError("coremark_bram needs a BRAM CoreMark instruction stream")
        result = run_instruction_stream(config, stream)
        result.update(
            workload=workload_name, seed=seed, micro_ops=len(stream.instructions)
        )
        return result
    if workload_name not in _named_workloads():
        raise KeyError(workload_name)
    program = _named_workloads()[workload_name](seed)
    pipeline = FrostPipeline(config, program)
    if workload_name.startswith("coremark"):
        for op in program:
            line = pipeline._fetch_line(op.fetch_address)
            pipeline.fetch_state[line] = "ready"
    result = pipeline.run()
    result["workload"] = workload_name
    result["seed"] = seed
    result["micro_ops"] = len(program)
    return result


def run_instruction_stream(
    config: ModelConfig, stream: InstructionStream
) -> dict[str, Any]:
    """Replay dependencies and addresses through the production fetch structure."""
    if stream.metadata["memory_tier"] != "bram":
        raise ValueError(
            "instruction replay currently implements the BRAM fetch provider"
        )
    program = [
        MicroOp(
            insn.index,
            insn.kind,
            insn.pc,
            insn.address,
            insn.depends_on,
            bool(insn.prediction and insn.prediction.execute_redirect),
            execution_cycles=instruction_execution_cycles(insn.instruction),
            memory_bytes=insn.memory_bytes or 8,
            instruction=insn.instruction,
            store_base=insn.store_base,
        )
        for insn in stream.instructions
    ]
    frontend = FetchFrontend(stream.instructions, config.decoded_queue_bundles)
    # The architectural stream exposes real load-use chains. The L0 array
    # itself is combinational; MEM_RS/LQ and registered result/wakeup are not.
    # The measured resident dependent chase takes three cycles per load.
    pipeline = FrostPipeline(
        config,
        program,
        frontend=frontend,
        l0_hit_cycles=L0_HIT_CYCLES,
        scalar_replay=True,
    )
    provider = BramFetchProvider(config, pipeline.loop, pipeline.soc)
    frontend.provider_request = provider.request
    result = pipeline.run()
    result["frontend"]["provider"] = dict(provider.stats)
    result["replay_execution"] = {
        "l0_dependent_load_cycles": pipeline.l0_hit_cycles,
        "integer_select_to_wakeup_cycles": instruction_execution_cycles(0x13),
        "integer_bypass_cycles": SELECT_TO_LAUNCH,
        "done_operand_dispatch_to_select_cycles": 2,
        "branch_issue_ports": 1,
        "multiply_select_to_wakeup_cycles": instruction_execution_cycles(0x02000033),
        "high_multiply_select_to_wakeup_cycles": instruction_execution_cycles(
            0x02001033
        ),
        "word_multiply_select_to_wakeup_cycles": instruction_execution_cycles(
            0x0200003B
        ),
        "carryless_multiply_select_to_wakeup_cycles": instruction_execution_cycles(
            0x0A001033
        ),
        "alu2_depth": ALU2_DEPTH,
        "direct_multiply": True,
        "instruction_provider_hit_cycles": 1,
        "instruction_provider_lines": config.normal_fetch_lines,
        "instruction_provider_line_bytes": config.l1_line_bytes,
        "instruction_provider_port_service_cycles": config.soc.local_wide_fetch_cycles,
        "execute_select_to_redirect_cycles": EXECUTE_REDIRECT_CYCLES,
        "execute_recovery_block_cycles": RECOVERY_BLOCK_CYCLES,
        "execute_stage_hold_cycles": 1,
        "local_data_response_to_request_cycles": LOCAL_DATA_TURNOVER,
        "local_write_response_to_done_cycles": LOCAL_WRITE_DONE,
        "local_select_to_lookup_cycles": LOCAL_LOOKUP_CYCLES,
        "local_sq_probe_cycles": 1,
        "local_store_defer_cycles": 1,
        "mem_rs_selection": "lowest ready index",
        "int_rs_issue2_window": config.int_rs_issue2_window,
        "int_rs_age_branch_sched": config.int_rs_age_branch_sched,
        "int_rs_b2b_port1": config.int_rs_b2b_port1,
        "mul_rs_entries": config.mul_rs_entries,
        "checkpoint_entries": config.checkpoints,
        "dispatch": "atomic bundle using registered resource availability",
        "sources": {
            "execution": "tomasulo_wrapper.sv cdb_bus_q; int_muldiv_shim.sv MulPipeDepth/LowMulDepth/WordMulDepth/ClMulDepth and DIRECT_MUL",
            "wakeup": "tomasulo_wrapper.sv B2B_WAKEUP, mem_rs_pre_issue_raw_valid, u_mul_wakeup_merge, int_cl_injected and alu_result_via_alu2",
            "stations": "tomasulo_wrapper.sv u_int_rs ISSUE2_WINDOW/AGE_BRANCH_SCHED/B2B_PORT1; riscv_pkg.sv MulRsDepth/NumCheckpoints/SqDepth",
            "dispatch": "if_stage.sv prepare_delivery, pd_stage.sv pd_slot2_nop, cpu_ooo.sv copy_ld_go and MOV_LOAD_STEER, dispatch.sv slot2_can_fire and full_for_2",
            "commit": "reorder_buffer.sv EnableWidenCommit, entry_ok_2wide and entry_next_ok_2wide",
            "branches": "int_alu_shim.sv i_issue_writes_cdb_hint; dispatch.sv RS_NONE; early_misprediction_recovery.sv early_launch/early_mispredict_active/early_backend_recovery_pending",
            "fetch": "frost_hart.sv uncached_fetch; fetch_provider.sv DIRECT_LOOKUP, LINE_BYTES, miss slots and registered window",
            "local_service": "soc_top.sv fast_bram_request and local_state_q 0/4/1/2/3; soc_axi_slave.sv local_resp_fire",
            "local_data": "cpu_uncached_adapter.sv response_turnover and o_write_done, cpu_memory_fabric.sv pending_q, cpu_axi_master.sv b_valid_q and aw_valid_q",
            "stores": "sq_early_addr_pipeline.sv ready base, done repair and CDB hold, store_queue.sv drain_remove_valid",
            "loads": "load_queue.sv sq_capture_clear and sq_check_phase2, lq_sq_exclusion, sq_forwarding_unit.sv, lq_l0_cache.sv STORE_DEFER, tomasulo_wrapper.sv EARLY_LOAD_WAKEUP and u_mem_rs ONEHOT_INDEX_ISSUE, dependent chase in calibration/ci_baseline.json",
        },
        "wrong_path_execution": "omitted; useful fetch waits for recovery",
    }
    result["replay_sources"] = {
        name: hashlib.sha256((Path(__file__).parent / name).read_bytes()).hexdigest()
        for name in (
            "frost_perf_model.py",
            "fetch_frontend.py",
            "instruction_stream.py",
        )
    }
    result["instruction_stream"] = {
        "sha256": stream.sha256,
        **stream.metadata,
        "instructions": len(program),
    }
    return result


def instruction_execution_cycles(instruction: int) -> int:
    """Cycles from selection to registered broadcast without contention.

    Resident consumers can wake earlier than this on the stage-2 ALU,
    granted multiply or staged load paths in tomasulo_wrapper.sv.
    """
    depth = 0
    opcode, funct7, funct3 = (
        instruction & 127,
        instruction >> 25,
        (instruction >> 12) & 7,
    )
    if opcode in {0x33, 0x3B} and funct7 == 1:
        if funct3 >= 4:
            raise ValueError(
                "instruction replay needs operand-dependent division service"
            )
        depth = MULW_DEPTH if opcode == 0x3B else MULH_DEPTH if funct3 else MUL_DEPTH
    elif opcode == 0x33 and funct7 == 5 and funct3 in {1, 2, 3}:
        depth = CLMUL_DEPTH
    return SELECT_TO_LAUNCH + depth + CDB_REGISTER


def run_memory_kernel(
    config: ModelConfig,
    kernel: str,
    scale_shift: int = 4,
    mlp_lines: int = 512,
    passes: int = 1,
) -> dict[str, Any]:
    """Run a DDR loop body with cold data, warm fetches, and explicit dependencies.

    Repeated passes share cache contents. The MLP bodies assume their ring
    is prepared and evicted. DDR bench reads use the prepared address pattern.
    Setup, eviction, profiling, UART, and data verification are outside the
    modeled region.
    """
    if passes < 1:
        raise ValueError("passes must be positive")
    builder = ProgramBuilder()
    for _ in range(passes):
        build_kernel(builder, kernel, scale_shift, mlp_lines)
    pipeline = FrostPipeline(config, builder.ops)
    for op in builder.ops:
        pipeline.fetch_state[pipeline._fetch_line(op.fetch_address)] = "ready"
    result = pipeline.run(max_cycles=20_000_000)
    result["workload"] = kernel
    result["workload_parameters"] = {
        "scale_shift": scale_shift,
        "mlp_lines": mlp_lines,
        "passes": passes,
        "initial_data_cache": "cold",
        "instruction_fetch": "warm",
        "backing_data": (
            "prepared_ring"
            if kernel.startswith("ddr_mlp_")
            else "zero"
            if kernel == "ddr_bench_write"
            else "address_pattern"
        ),
    }
    result["micro_ops"] = len(builder.ops)
    return result


def load_config(path: Path | None) -> ModelConfig:
    """Read model settings from a JSON object, with defaults for omitted fields."""
    if path is None:
        return ModelConfig()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("configuration must be a JSON object")
    name = data.pop("name", "experiment")
    return with_config(ModelConfig(), name, **data)


def score_result(result: dict[str, Any]) -> dict[str, int]:
    """Return the cycles and the backpressure and stall counts of a result."""
    memory = result["memory"]
    stalls = result["pipeline"]["stats"]
    return {
        "cycles": int(result["cycles"]),
        "l1d_mshr_backpressure": int(
            memory["l1d"]["stats"].get("mshr_backpressure", 0)
        ),
        "l2_mshr_backpressure": int(memory["l2"]["stats"].get("mshr_backpressure", 0)),
        "axi_controller_backpressure": int(
            memory["axi"].get("controller_backpressure", 0)
        ),
        "retire_head_not_ready": int(stalls.get("retire_head_not_ready", 0)),
    }


def sweep_configurations(seed: int = 11) -> dict[str, Any]:
    """Run every workload on the baseline and five L2 variants.

    Return each run and each configuration's mean cycles, mean IPC, MSHR
    backpressure, and geometric-mean cycle ratio to the baseline.
    """
    baseline = ModelConfig()
    candidates = [
        baseline,
        with_config(baseline, "l2_mshr_8", l2_mshrs=8),
        with_config(baseline, "l2_mshr_8_wb_4", l2_mshrs=8, l2_wb_slots=4),
        with_config(baseline, "l2_mshr_8_prefetch_off", l2_mshrs=8, l2_prefetch=False),
        with_config(baseline, "l2_mshr_12", l2_mshrs=12),
        with_config(baseline, "l2_mshr_12_wb_4", l2_mshrs=12, l2_wb_slots=4),
    ]
    runs: list[dict[str, Any]] = []
    for config in candidates:
        for offset, workload in enumerate(WORKLOADS):
            result = run_workload(config, workload, seed + offset)
            runs.append(
                {
                    "config": config.name,
                    "workload": workload,
                    "result": result,
                    "score": score_result(result),
                }
            )
    aggregate: dict[str, dict[str, Any]] = {}
    for config in candidates:
        subset = [item for item in runs if item["config"] == config.name]
        aggregate[config.name] = {
            "mean_cycles": statistics.mean(item["score"]["cycles"] for item in subset),
            "geomean_cycle_ratio_to_baseline": 1.0,
            "mean_ipc": statistics.mean(item["result"]["ipc"] for item in subset),
            "total_l2_mshr_backpressure": sum(
                item["score"]["l2_mshr_backpressure"] for item in subset
            ),
            "total_l1d_mshr_backpressure": sum(
                item["score"]["l1d_mshr_backpressure"] for item in subset
            ),
        }
    base_by_workload = {
        item["workload"]: item["score"]["cycles"]
        for item in runs
        if item["config"] == baseline.name
    }
    for config in candidates:
        ratios = [
            item["score"]["cycles"] / base_by_workload[item["workload"]]
            for item in runs
            if item["config"] == config.name
        ]
        aggregate[config.name]["geomean_cycle_ratio_to_baseline"] = (
            statistics.geometric_mean(ratios)
        )
    return {
        "model_version": MODEL_VERSION,
        "rtl_commit": RTL_COMMIT,
        "purpose": "comparative architectural sensitivity on FROST cpu_top + soc_top; not silicon cycle calibration",
        "runs": runs,
        "aggregate": aggregate,
    }


def load_trace_ops(path: Path, max_ops: int | None = None) -> list[MicroOp]:
    """Read instruction records with addresses and backward dependencies.

    JSONL records contain kind, fetch_address or pc, data_address, and
    depends_on. Optional op_id values must be consecutive from zero.
    CSV and TSV columns are pc, kind, data_address, depends_on, mispredict;
    semicolons separate dependency IDs. Calibration events are rejected
    because they do not describe an architectural instruction stream.
    """
    if max_ops is not None and max_ops < 1:
        raise ValueError("max_ops must be positive")
    ops: list[MicroOp] = []
    text = path.read_text(encoding="utf-8")
    is_jsonl = path.suffix.lower() == ".jsonl" or text.lstrip().startswith("{")

    def integer(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise ValueError("instruction IDs and addresses must be integers")
        return int(value, 0) if isinstance(value, str) else value

    for line_number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        if is_jsonl:
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError(f"line {line_number}: expected an instruction object")
            if "event" in record:
                raise ValueError(
                    "calibration events cannot be replayed as instructions; "
                    "supply instruction addresses and dependencies"
                )
            op_id = len(ops)
            if integer(record.get("op_id", op_id)) != op_id:
                raise ValueError("instruction IDs must be consecutive from zero")
            kind = str(record["kind"]).lower()
            pc = record.get("fetch_address", record.get("pc"))
            if pc is None:
                raise ValueError("instruction record has no fetch address")
            data = record.get("data_address", record.get("addr"))
            dependencies = record.get("depends_on", [])
            if not isinstance(dependencies, list):
                raise ValueError("depends_on must be an array of instruction IDs")
            deps = tuple(integer(dep) for dep in dependencies)
            mispredict = record.get("mispredict", False)
            if not isinstance(mispredict, bool):
                raise ValueError("mispredict must be a boolean")
        else:
            if line.startswith("#"):
                continue
            parts = [part.strip() for part in line.replace("\t", ",").split(",")]
            if parts[0].lower() == "pc":
                continue
            if len(parts) < 2:
                raise ValueError(f"line {line_number}: expected pc and kind")
            op_id = len(ops)
            pc, kind = parts[0], parts[1].lower()
            data = (
                parts[2]
                if len(parts) > 2 and parts[2] not in {"", "null", "None"}
                else None
            )
            deps = (
                tuple(integer(dep) for dep in parts[3].split(";"))
                if len(parts) > 3 and parts[3] not in {"", "()"}
                else ()
            )
            if len(parts) > 4 and parts[4].lower() not in {
                "0",
                "1",
                "false",
                "true",
                "",
            }:
                raise ValueError("mispredict must be 0, 1, false, or true")
            mispredict = len(parts) > 4 and parts[4].lower() in {"1", "true"}
        if kind not in {"alu", "branch", "load", "store"}:
            raise ValueError(f"unsupported instruction kind: {kind}")
        if any(dep < 0 or dep >= op_id for dep in deps):
            raise ValueError("dependencies must name earlier instructions")
        if kind in {"load", "store"} and data is None:
            raise ValueError("memory instructions require data_address")
        fetch_address = integer(pc)
        data_address = None if data is None else integer(data)
        if fetch_address < 0 or (data_address is not None and data_address < 0):
            raise ValueError("instruction addresses must be nonnegative")
        ops.append(MicroOp(op_id, kind, fetch_address, data_address, deps, mispredict))
        if max_ops is not None and len(ops) >= max_ops:
            break
    if not ops:
        raise ValueError(f"No executable micro-ops found in trace: {path}")
    return ops


def get_design_variants(baseline: ModelConfig | None = None) -> dict[str, ModelConfig]:
    """Suite of candidate microarchitectural and memory variants for FROST optimization studies."""
    base = baseline or ModelConfig()
    return {
        "baseline": base,
        # Core Pipeline & Queue Resizing
        "l0_fastpath_off": with_config(base, "l0_fastpath_off", l0_cache_depth=0),
        "early_wakeup_off": with_config(
            base, "early_wakeup_off", early_load_wakeup=False
        ),
        "core_rob_48": with_config(base, "core_rob_48", rob_entries=48),
        "core_rob_64": with_config(base, "core_rob_64", rob_entries=64),
        "core_mem_rs_12": with_config(base, "core_mem_rs_12", mem_rs_entries=12),
        "core_mem_rs_16": with_config(base, "core_mem_rs_16", mem_rs_entries=16),
        "core_int_rs_24": with_config(base, "core_int_rs_24", int_rs_entries=24),
        "core_int_rs_32": with_config(base, "core_int_rs_32", int_rs_entries=32),
        "core_lq_sq_12": with_config(
            base, "core_lq_sq_12", load_queue_entries=12, store_queue_entries=12
        ),
        "core_expanded_window": with_config(
            base,
            "core_expanded_window",
            rob_entries=48,
            int_rs_entries=24,
            mem_rs_entries=12,
            load_queue_entries=12,
            store_queue_entries=12,
        ),
        # L2 Cache & Miss Handling
        "l2_mshr_8": with_config(base, "l2_mshr_8", l2_mshrs=8),
        "l2_mshr_8_wb_4": with_config(
            base, "l2_mshr_8_wb_4", l2_mshrs=8, l2_wb_slots=4
        ),
        "l2_mshr_12_wb_4": with_config(
            base, "l2_mshr_12_wb_4", l2_mshrs=12, l2_wb_slots=4
        ),
        "l2_waiters_4": with_config(base, "l2_waiters_4", l2_waiters=4),
        "l2_prefetch_dist_12": with_config(
            base, "l2_prefetch_dist_12", l2_prefetch_distance=12
        ),
        "l2_prefetch_inflight_8": with_config(
            base, "l2_prefetch_inflight_8", l2_prefetch_inflight=8
        ),
        "l2_prefetch_aggressive": with_config(
            base,
            "l2_prefetch_aggressive",
            l2_prefetch_distance=12,
            l2_prefetch_inflight=8,
            l2_waiters=4,
        ),
        "l2_prefetch_off": with_config(base, "l2_prefetch_off", l2_prefetch=False),
        # Balanced Optimization Package
        "frost_balanced_v2": with_config(
            base,
            "frost_balanced_v2",
            rob_entries=48,
            mem_rs_entries=12,
            int_rs_entries=24,
            load_queue_entries=12,
            store_queue_entries=12,
            l2_mshrs=8,
            l2_wb_slots=4,
            l2_waiters=4,
            l2_prefetch_distance=12,
        ),
        # DDR Memory Latency Sensitivity
        "ddr_fast_20cyc": with_config(
            base, "ddr_fast_20cyc", ddr=dataclasses.replace(base.ddr, latency_cycles=20)
        ),
        "ddr_slow_45cyc": with_config(
            base, "ddr_slow_45cyc", ddr=dataclasses.replace(base.ddr, latency_cycles=45)
        ),
    }


def explore_design_variants(
    workload_or_trace: str | Path,
    seed: int = 11,
    variant_names: list[str] | None = None,
) -> dict[str, Any]:
    """Run baseline and candidate design variants against a workload or replayed trace.

    Quantifies modeled cycle savings, stall reduction, and resource bottlenecks.
    The JSON field ``speedup_pct`` stores cycles saved as a percentage of the
    modeled baseline cycle count.
    """
    p = Path(str(workload_or_trace))
    if p.exists() or "/" in str(workload_or_trace):
        trace_path = p
        program = load_trace_ops(trace_path)
        workload_name = f"trace:{trace_path.name}"
    else:
        workload_name = str(workload_or_trace)
        if workload_name not in _named_workloads():
            raise KeyError(
                f"Unknown workload: {workload_name}. Available: {sorted(_named_workloads())}"
            )
        program = _named_workloads()[workload_name](seed)

    all_variants = get_design_variants()
    selected_names = variant_names or list(all_variants.keys())

    def _run_candidate(cfg: ModelConfig) -> dict[str, Any]:
        pipe = FrostPipeline(cfg, program)
        if "coremark" in workload_name:
            for op in program:
                line = pipe._fetch_line(op.fetch_address)
                pipe.fetch_state[line] = "ready"
        return pipe.run()

    baseline_config = all_variants["baseline"]
    base_res = _run_candidate(baseline_config)
    base_cycles = int(base_res["cycles"])
    base_ipc = float(base_res["ipc"])
    base_stalls = base_res["pipeline"]["stats"]

    variant_runs: list[dict[str, Any]] = []
    for vname in selected_names:
        cfg = all_variants[vname]
        res = _run_candidate(cfg)
        v_cycles = int(res["cycles"])
        v_ipc = float(res["ipc"])
        cycles_saved_pct = ((base_cycles - v_cycles) / max(1, base_cycles)) * 100.0
        v_stalls = res["pipeline"]["stats"]
        variant_runs.append(
            {
                "name": vname,
                "cycles": v_cycles,
                "cycle_delta": v_cycles - base_cycles,
                "speedup_pct": round(cycles_saved_pct, 2),
                "ipc": round(v_ipc, 4),
                "ipc_delta": round(v_ipc - base_ipc, 4),
                "stalls": {
                    "dispatch_stall_rob": v_stalls.get("dispatch_stall_rob", 0),
                    "dispatch_stall_mem_rs": v_stalls.get("dispatch_stall_mem_rs", 0),
                    "dispatch_stall_int_rs": v_stalls.get("dispatch_stall_int_rs", 0),
                    "retire_head_not_ready": v_stalls.get("retire_head_not_ready", 0),
                },
                "l2_mshr_backpressure": int(
                    res["memory"]["l2"]["stats"].get("mshr_backpressure", 0)
                ),
            }
        )

    ranked = sorted(variant_runs, key=lambda x: x["speedup_pct"], reverse=True)

    bottlenecks = []
    if base_stalls.get("dispatch_stall_mem_rs", 0) > 20:
        bottlenecks.append(
            {
                "resource": "mem_rs",
                "impact_stalls": base_stalls["dispatch_stall_mem_rs"],
                "description": "Memory Reservation Station (8 entries) limits concurrency under memory dependencies.",
                "remedy": "Compare the eight-entry model limit with 12 or 16 entries.",
            }
        )
    if base_stalls.get("dispatch_stall_rob", 0) > 20:
        bottlenecks.append(
            {
                "resource": "rob",
                "impact_stalls": base_stalls["dispatch_stall_rob"],
                "description": "The 32-entry modeled ROB reaches its dispatch occupancy limit.",
                "remedy": (
                    "Use the occupancy sweep to guide RTL experiments. `reorder_buffer.sv` "
                    "takes indices from the low pointer bits and detects full when the indices "
                    "match and the wrap bits differ. A non-power-of-two RTL ROB with 48 entries "
                    "needs depth-specific wrap and full detection."
                ),
            }
        )
    if base_res["memory"]["l2"]["stats"].get("mshr_backpressure", 0) > 10:
        bottlenecks.append(
            {
                "resource": "l2_mshr",
                "impact_stalls": base_res["memory"]["l2"]["stats"]["mshr_backpressure"],
                "description": "The eight-fill modeled L2 limit causes backpressure during concurrent misses.",
                "remedy": "Compare eight and twelve L2 fill slots at the same writeback capacity to isolate fill pressure.",
            }
        )

    recommendations = []
    for r in ranked:
        if r["speedup_pct"] > 0.5 and r["name"] != "baseline":
            recommendations.append(
                {
                    "variant": r["name"],
                    "speedup_pct": r["speedup_pct"],
                    "cycles_saved": base_cycles - r["cycles"],
                }
            )

    return {
        "workload": workload_name,
        "micro_ops": len(program),
        "baseline": {
            "cycles": base_cycles,
            "ipc": round(base_ipc, 4),
            "stalls": base_stalls,
        },
        "ranked_variants": ranked,
        "bottlenecks": bottlenecks,
        "recommendations": recommendations,
    }


def generate_optimization_report(exploration: dict[str, Any]) -> str:
    """Render a Markdown report of modeled sensitivities and bottlenecks."""
    workload = exploration["workload"]
    uops = exploration["micro_ops"]
    base = exploration["baseline"]
    ranked = exploration["ranked_variants"]
    bottlenecks = exploration["bottlenecks"]
    recs = exploration["recommendations"]

    lines = [
        "# FROST Architectural Sensitivity Report",
        "",
        f"The model ran `{workload}` ({uops} micro-ops) with a baseline of {base['cycles']} cycles "
        f"at {base['ipc']} IPC. It uses the `platform_top.sv` architecture with `cpu_top` and `soc_top` "
        "connected by a single 512-bit AXI interface. Built-in workloads use synthetic micro-ops.",
        "",
        "## Design variants",
        "",
        "**Modeled cycles saved (%)** is `100 × (baseline cycles − variant cycles) / baseline cycles`.",
        "The `ddr_*` variants vary the assumed behavioral DDR delay. The `core_rob_*` variants "
        "change only the model's ROB occupancy limit. Use RTL measurements to check whether the modeled savings carry over.",
        "",
        "| Variant | Cycles | Delta | Modeled cycles saved (%) | IPC | ROB Stalls | Mem RS Stalls | L2 MSHR Backpressure |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]

    for v in ranked:
        st = v["stalls"]
        lines.append(
            f"| `{v['name']}` | {v['cycles']} | {v['cycle_delta']:+d} | **{v['speedup_pct']:+.2f}%** | "
            f"{v['ipc']:.4f} | {st['dispatch_stall_rob']} | {st['dispatch_stall_mem_rs']} | {v['l2_mshr_backpressure']} |"
        )

    lines.extend(["", "## Modeled bottlenecks"])
    if not bottlenecks:
        lines.extend(["", "No modeled resource crossed the bottleneck thresholds."])
    for b in bottlenecks:
        lines.extend(
            [
                "",
                f"### `{b['resource']}` ({b['impact_stalls']} modeled events)",
                "",
                f"{b['description']} {b['remedy']}",
            ]
        )

    lines.extend(["", "## Largest modeled cycle savings", ""])
    if recs:
        for i, r in enumerate(recs[:5], start=1):
            lines.append(
                f"{i}. `{r['variant']}` saved **{r['speedup_pct']:.2f}%** ({r['cycles_saved']} modeled cycles)."
            )
    else:
        lines.append("No variant crossed the threshold of 0.5% modeled cycles saved.")

    lines.append("")
    return "\n".join(lines)


def rtl_audit() -> dict[str, Any]:
    """Return the model's source-backed RTL facts, its features, and its assumptions."""
    return {
        "model_version": MODEL_VERSION,
        "rtl_commit": RTL_COMMIT,
        "source_proven_facts": [
            {
                "fact": "Platform composition splits cpu_top and soc_top across a single 6-bit-ID, 512-bit (64B) AXI4 master/slave boundary.",
                "source": "hw/rtl/platform_top.sv:18-21, 430-469; hw/rtl/cpu_top/cpu_memory_fabric.sv:20-26; hw/rtl/soc_top/soc_axi_slave.sv:22-29",
            },
            {
                "fact": "Two-wide dispatch and commit, 32-entry ROB, 8-entry load queue, 16-entry store queue, 16 INT RS entries, 8 MEM RS entries, and a 4-bundle decoded queue.",
                "source": "hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv:2801-2831; hw/rtl/cpu_and_mem/cpu/tomasulo/README.md",
            },
            {
                "fact": "At 410aa8f3e, cpu_top defaulted to four L2 fill slots and soc_top defaulted to 30 cycles of behavioral DDR latency.",
                "source": "hw/rtl/cpu_top/cpu_top.sv:39; hw/rtl/soc_top/soc_top.sv:35 (410aa8f3e)",
            },
            {
                "fact": "Current cpu_top defaults are L1I 16 KiB, L1D 128 KiB, L2 2 MiB, four ways, eight L1D request endpoints, eight L2 fill slots, four L2 writeback slots and two L2 waiters. L2 prefetch is enabled with distance eight and three in flight.",
                "source": "hw/rtl/cpu_top/cpu_top.sv:47-60",
            },
            {
                "fact": "L1 lines are 32 bytes and L2 lines are 64 bytes. The DDR-facing AXI port transfers one L2 line in a single beat.",
                "source": "hw/rtl/cpu_top/cpu_top.sv:60; hw/rtl/soc_top/soc_top.sv:622-625; hw/rtl/soc_top/soc_axi_slave.sv:189-198",
            },
            {
                "fact": "Coherent L1D request identities encode source, port class, slot and epoch separately. Class 0 allows slots 0 through 7. Slot 0 serves the head store and atomics. The coherent L2's five-bit DDR IDs encode fill versus writeback in the high bit and the slot in the low bits.",
                "source": "hw/rtl/lib/cache/coherence_request_endpoint.sv:88-101, 234-238; hw/rtl/lib/cache/coherence_l1d.sv:20-24, 1822-1827; hw/rtl/lib/cache/coherence_home.sv:3241-3250",
            },
            {
                "fact": "A line-size adapter maps 32-byte L1 sectors into 64-byte L2 lines; L2 supports bounded MSHR waiters and stream prefetching.",
                "source": "hw/rtl/lib/cache/README.md; hw/rtl/lib/cache/frost_cache_hierarchy.sv:845-927",
            },
            {
                "fact": "The coherent L2 hashes its set index with coherence_l2_index.svh (XORing physical address bits above cache capacity in reverse order into the upper set bits, keeping the full physical tag above O+S, and recovering victim addresses by reapplying the hash to {tag, hashed_set}); L1I and L1D arrays keep direct indexing while L1D store-ordering checks compare hashed L2 sets.",
                "source": "hw/rtl/lib/cache/coherence_l2_index.svh:20-34; hw/rtl/lib/cache/coherence_home_array.sv:131-138; hw/rtl/lib/cache/coherence_l1d.sv:272, 2480-2572; hw/rtl/lib/cache/README.md:897-910",
            },
            {
                "fact": "soc_axi_slave routes physical DDR addresses [0x8000_0000, +DdrCapacityBytes) to a single 5-bit-ID, 512-bit DDR AXI port and routes low BRAM/MMIO to a single local port. Current soc_top defaults to 80 cycles for axi_behavioral_memory, with NUM_SLOTS=max(L2MaxSlots, 8) and optional latency jitter and reordering.",
                "source": "hw/rtl/soc_top/soc_axi_slave.sv:187-225, 265-273; hw/rtl/soc_top/soc_top.sv:32-39, 622-625, 3401-3414",
            },
            {
                "fact": "The direct-mapped L0 array has a combinational lookup and NormalLqL0Depth=512 dword entries. The registered RS/LQ/result path gives a measured three-cycle resident dependent load; early wakeup can use an idle registered CDB lane.",
                "source": "hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/lq_l0_cache.sv:18-47; hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:1926-1928; hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv:43, 2806-2817",
            },
            {
                "fact": "MEM_RS frees an entry when it issues, and the LQ frees an entry when cdb_stage captures its result; an ordinary store marks its ROB entry done at issue, commits, and keeps its SQ entry until the L1D acknowledges its launch.",
                "source": "hw/rtl/cpu_and_mem/cpu/tomasulo/reservation_station/reservation_station.sv:2830-2833, 2882-2902; hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/load_queue.sv:3218-3221; hw/rtl/cpu_and_mem/cpu/tomasulo/README.md:21-27; hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/README.md:77-117 (ade0de67)",
            },
            {
                "fact": "Cached stores launch from the SQ one at a time: a launch waits for the previous write's done and the L1D's record credit, and the L1D acknowledges a captured store on the next cycle.",
                "source": "hw/rtl/cpu_and_mem/cpu/tomasulo/store_queue/store_queue.sv:913-924, 964-976; hw/rtl/lib/cache/coherence_store_buffer.sv:59-75 (ade0de67)",
            },
            {
                "fact": "The coherent L1D buffers committed stores in eight ordered 32-byte records; only the youngest unsealed record combines, a record seals at 32 contributors or when the head is selected, and every record installs at the head. Endpoint 0 serves the head. Stores can borrow one load endpoint with three endpoints, two with four, or three with five or more. A head store can borrow while endpoint 0 awaits release when at least four endpoints are present.",
                "source": "hw/rtl/lib/cache/coherence_store_buffer.sv; hw/rtl/lib/cache/coherence_l1d.sv; hw/rtl/lib/cache/README.md",
            },
            {
                "fact": "One L1D controller serves one operation at a time in Idle priority order (probe, grant, SC, atomic write, head store, lookahead store, read, maintenance, stream hint). A lookup passes Idle, Lookup, the array's tag read (1 cycle) and its reply; a hit adds the 2-cycle data read, an acquisition its Acquire cycle, and an installation or store update its Update, 1-cycle array write and UpdateWait.",
                "source": "hw/rtl/lib/cache/coherence_l1d.sv:2143-2518; hw/rtl/lib/cache/coherence_array.sv:26-28, 186-194, 378-431 (ade0de67)",
            },
            {
                "fact": "The L1D offers a new load to a tag-copy/all-way-data hit port in the following cycle and completes a hit slot four cycles after arrival. The controller keeps misses and stores; a selected read held by the hit path gets a tags-only shadow with no replacement touch or duplicate answer. The hit port refuses data-bank claims, same-set writes, probe service and blocked sectors. Hit reports train the stream detector through two entries, yielding to controller reports and dropping overflow.",
                "source": "hw/rtl/lib/cache/coherence_l1d.sv:1990-2097; hw/rtl/lib/cache/coherence_array.sv:296-361; hw/rtl/lib/cache/README.md:511-525 (4d2a20a3)",
            },
            {
                "fact": "Load misses take the lowest free load endpoint; a miss on a sector that a live endpoint holds attaches and looks up again after the installation; a demand grant answers its load in its Lookup cycle; each endpoint stays live through U.",
                "source": "hw/rtl/lib/cache/coherence_l1d.sv:1218-1231, 1297-1315, 2233-2238, 2339-2351; hw/rtl/lib/cache/README.md:316, 350-355, 369-372 (ade0de67)",
            },
            {
                "fact": "Stream look-ahead: tracks up to four ascending streams; three adjacent demand sector misses on one confirm it; each cursor stays within eight sectors past its frontier and within a 4 KiB page; hints, off by default in the model because the RTL issues few, use the highest PrefetchCount load endpoints (4 with six or more endpoints, 2 with four or five, 1 with three), demand may use every load endpoint, and a hint is the controller's lowest-priority selection.",
                "source": "hw/rtl/lib/cache/coherence_read_stream.sv; hw/rtl/lib/cache/coherence_l1d.sv",
            },
            {
                "fact": "The home's prefetch agent trains a four-stream table on accepted hart GetS and GetM, L2 hits included; it confirms on two consecutive lines, requests up to eight lines ahead within the page, loads a request only while more than FILLS/4 fills are free, holds each of three identities from D through U, and the home fills only with two available ways and, for a valid victim, two free writeback slots.",
                "source": "hw/rtl/lib/cache/coherence_prefetch_agent.sv:1-36, 80-115; hw/rtl/lib/cache/l2_stream_prefetcher.sv:17-41, 186-249; hw/rtl/lib/cache/coherence_home.sv:28-32, 785-802, 949-958 (ade0de67)",
            },
        ],
        "implemented_features": [
            "Binary-bound BRAM CoreMark instruction replay with architectural dependencies, resolved addresses, recorded prediction tiers, decoupled F0/F1 fetch, parcel/metadata capacity, bypass/alignment, PD/ID and decoded queues, and redirect/refill service. Synthetic workloads retain their separate idealized feed.",
            "Binary replay reserves integer issue port 0 for branches and delays consumers of completed live ROB producers through registered allocation-indexed operand repair, including dispatch-cycle CDB delivery; resident CDB matches bypass and retired producers read the architectural register file (reservation_station/README.md; tomasulo_wrapper.sv).",
            "FrostPipeline uses CpuTopMemoryHierarchy, which connects through SocTopPort across the 6-bit-ID, 512-bit AXI4 boundary. SocTopModel implements that port by default and accepts an independent DdrController.",
            "Two-wide dispatch/retire, bounded ROB/RS/LQ/SQ with MEM_RS release at issue and LQ release at the result, out-of-order load/ALU completion, two-lane CDB contention, and committed stores draining from the SQ into the L1D's store records.",
            "Configurable direct-mapped L0 with fills from memory responses: synthetic defaults use 256 dword entries and one-cycle dependent hits; BRAM calibration uses 512 entries and measured three-cycle dependent hits.",
            "Coherent L1D model with an independent four-cycle hit path, tags-only controller shadows, two-entry hit stream training, request endpoints held through U, attached loads that look up again after installation, stream look-ahead on the highest endpoints, four modeled ordered store records with one lent endpoint (RTL uses eight records and up to three lent endpoints), and victim writebacks frozen during grant installation after the acquisition response, with acquisition credit reserved only for endpoint zero and nonzero grants gated on a free writeback slot.",
            "Separate L1I and L1D caches; 32-byte to 64-byte sector adapter; L2 with reversible tag-folded set-index hashing, L1D store-ordering L2-set checks, and the home's stream prefetch agent; fill ownership; coalescing; writeback slots; write intent; cache-line dirty state.",
            "Local four-bit L1D {type, slot} ID checks, modeled five-bit L2 transaction IDs, 64-byte single-beat DDR transfers, soc_axi_slave physical address decode, and a single-channel 512-bit AXI DDR model matching axi_behavioral_memory.sv.",
            "Deterministic workload generators, sweep driver, self-tests, and machine-readable bottleneck counters.",
        ],
        "assumptions_not_claimed_as_rtl_calibration": [
            "Cache stage timing, insertion-LFSR phase, and pipeline stage latencies are abstractions that require cycle-by-cycle calibration.",
            "The L1D controller's priority omits probes, atomics, maintenance and the credited read turn's exact edges; victim ways are reserved and invalidated at acquisition before Freeze records their addresses, so intervening victim accesses can miss instead of hitting the still-valid RTL victim; the SQ launch interval and C-to-U interval (coherence_release_cycles) are abstractions. Optional L2 lookup occupancy and room sampled on the prefetch agent's home clock constrain admission; home engine scheduling, same-set claim hazards, transport queues, the instruction prefetch table and DMA pause remain outside the model.",
            "The ModelConfig sweep baseline uses eight L2 fill slots and an 80-cycle behavioral DDR delay. The default endpoint uses NUM_SLOTS=max(L2MaxSlots, 8). DDR4 refresh and bank/row timing require hardware or VIP trace calibration.",
            "Sweep micro-ops are representative pressure patterns, not captured Redis, HTTP, Linux or FaaS execution traces. BRAM CoreMark uses a captured instruction stream but omits wrong-path execution/cache pollution and starts the timed window with empty pipeline/data caches.",
            "The model does not execute the RISC-V ISA, model Sv39 page walks/DMA coherence traffic as workload events, or prove functional RTL equivalence.",
            "The candidate sweep may rank sensitivities, but synthesis/Fmax/area and RTL waveform comparison are required before an RTL change is accepted.",
        ],
    }


def selftest() -> dict[str, Any]:
    """Run the model's self-checks and return each result and whether all passed."""
    checks: list[dict[str, Any]] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        checks.append({"name": name, "passed": bool(condition), "detail": detail})

    # ID shape is a direct static protocol invariant.
    for bits, slot in ((4, 7), (5, 15)):
        for kind in ("fill", "writeback"):
            original = TransactionId("test", kind, slot, bits)
            decoded = TransactionId.decode(original.encode(), bits, "test")
            check(
                f"id_roundtrip_{bits}_{kind}",
                decoded.kind == kind and decoded.slot == slot,
            )
    try:
        TransactionId("test", "fill", 8, 4).encode()
        check("id_overflow_rejected", False, "overflow did not fail")
    except ValueError:
        check("id_overflow_rejected", True)

    # Directly demonstrate one reserved way cannot become a victim of a second
    # miss in a one-way cache while the first fill is outstanding.
    loop = EventLoop()

    class BlockingLower:
        def submit(self, _request: Request) -> bool:
            return True

    cache = CacheLevel("test", loop, BlockingLower(), 64, 32, 1, 1, 1, 1, 1, 1, 1, 1, 2)
    completed: list[bool] = []
    first = cache.submit(Request(0, False, "test", 0, completed.append))
    loop.cycle += 1
    second = cache.submit(Request(32, False, "test", 1, completed.append))
    check(
        "mshr_owns_victim_way",
        first and not second and cache.stats["mshr_backpressure"] == 1,
    )

    # Dirty eviction preserves the evicted line address until its writeback
    # acknowledgement; this guards against a common ownership-model shortcut.
    class LoopbackLower:
        def __init__(self, event_loop: EventLoop) -> None:
            self.event_loop = event_loop
            self.seen: list[Request] = []

        def submit(self, request: Request) -> bool:
            self.seen.append(request)
            self.event_loop.after(1, lambda request=request: request.complete(True))
            return True

    dirty_loop = EventLoop()
    dirty_lower = LoopbackLower(dirty_loop)
    dirty_cache = CacheLevel(
        "dirty", dirty_loop, dirty_lower, 64, 32, 1, 1, 1, 1, 1, 1, 1, 1, 2
    )
    dirty_cache.submit(Request(0, True, "test", 0, lambda _ok: None))
    for _ in range(6):
        dirty_loop.run_ready()
        dirty_loop.cycle += 1
    dirty_cache.submit(
        Request(64, False, "test", 1, lambda _ok: None)
    )  # same direct-mapped set as line 0
    for _ in range(6):
        dirty_loop.run_ready()
        dirty_loop.cycle += 1
    check(
        "dirty_victim_writeback_address",
        any(request.is_write and request.address == 0 for request in dirty_lower.seen),
    )

    # Check single-channel DDR slot sizing and soc_axi_slave address decode.
    ddr_loop = EventLoop()
    ddr = SingleChannelDdrController(
        ddr_loop, DdrConfig(latency_cycles=30, num_slots=8), l2_mshrs=12, l2_wb_slots=2
    )
    check("single_channel_ddr_slot_scaling", ddr.effective_slots == 12)

    soc_loop = EventLoop()
    soc = SocTopModel(ModelConfig(ddr=DdrConfig(latency_cycles=30)), soc_loop)
    ddr_done: list[tuple[int, bool]] = []
    local_done: list[tuple[int, bool]] = []
    tx_ddr = AxiTransaction(
        address=0x8000_0040,
        is_write=False,
        transaction_id=TransactionId("l2", "fill", 1, 5),
        complete=lambda ok: ddr_done.append((soc_loop.cycle, ok)),
        source="l2",
    )
    tx_bram = AxiTransaction(
        address=0x0000_1000,
        is_write=False,
        transaction_id=TransactionId("uncached", "fill", 0, 6),
        complete=lambda ok: local_done.append((soc_loop.cycle, ok)),
        source="uncached",
        axi_id=32,
        bytes_size=8,
    )
    check(
        "soc_accepts_ddr_and_local", soc.submit_axi(tx_ddr) and soc.submit_axi(tx_bram)
    )
    for _ in range(40):
        soc_loop.run_ready()
        soc_loop.cycle += 1
    check(
        "soc_axi_slave_routes_ddr_and_local",
        len(ddr_done) == 1
        and ddr_done[0] == (30, True)
        and len(local_done) == 1
        and local_done[0] == (2, True)
        and soc.stats["ddr_reads_forwarded"] == 1
        and soc.stats["local_bram_reads"] == 1,
    )

    # Verify that the pipeline can use another SocTopPort implementation.
    class CustomSocStub:
        def __init__(self, event_loop: EventLoop) -> None:
            self.event_loop = event_loop
            self.requests = 0

        def submit_axi(self, transaction: AxiTransaction) -> bool:
            self.requests += 1
            self.event_loop.after(5, lambda: transaction.complete(True))
            return True

        def summary(self) -> dict[str, Any]:
            return {"kind": "custom_soc_stub", "requests": self.requests}

    # Coalescing and full-pipeline functional completion.
    config = ModelConfig()
    simple = ProgramBuilder()
    load0 = simple.emit("load", 0x8000_0000, 0x8400_0000)
    simple.emit("load", 0x8000_0004, 0x8400_0008)
    simple.emit("store", 0x8000_0008, 0x8400_0000, (load0,))
    result = FrostPipeline(config, simple.ops).run()
    check("pipeline_retires_all_ops", result["retired"] == 3 and result["cycles"] > 0)
    check(
        "same_line_miss_coalesces",
        result["memory"]["l1d"]["stats"].get("mshr_merges", 0) >= 1,
    )

    custom_pipeline = FrostPipeline(config, simple.ops)
    custom_soc = CustomSocStub(custom_pipeline.loop)
    custom_pipeline.soc = custom_soc
    custom_pipeline.memory.soc = custom_soc
    custom_pipeline.memory.axi.soc = custom_soc
    custom_result = custom_pipeline.run()
    check(
        "replaceable_soc_top_boundary",
        custom_result["retired"] == 3
        and custom_soc.requests >= 2
        and custom_result["cycles"] < result["cycles"],
    )

    # Determinism matters for sweeps and regression comparisons.
    a = run_workload(config, "memory_stress", 77)
    b = run_workload(config, "memory_stress", 77)
    check(
        "deterministic_workload",
        a["cycles"] == b["cycles"]
        and a["memory"]["ddr"]["stats"] == b["memory"]["ddr"]["stats"],
    )
    return {
        "model_version": MODEL_VERSION,
        "rtl_commit": RTL_COMMIT,
        "passed": all(c["passed"] for c in checks),
        "checks": checks,
    }


def report_markdown(sweep: dict[str, Any]) -> str:
    """Render a sweep as the configuration study report."""
    aggregate = sweep["aggregate"]
    ranked = sorted(
        aggregate.items(),
        key=lambda item: (
            item[1]["geomean_cycle_ratio_to_baseline"],
            item[0] != "rtl_baseline",
            item[0],
        ),
    )
    recommended, rec = ranked[0]
    baseline = aggregate["rtl_baseline"]
    rows = [
        "| Candidate | Geomean cycles / baseline | Mean cycles | Mean IPC | L2-MSHR backpressure |",
        "|---|---:|---:|---:|---:|",
    ]
    for name, values in ranked:
        rows.append(
            f"| {name} | {values['geomean_cycle_ratio_to_baseline']:.3f} | {values['mean_cycles']:.1f} | "
            f"{values['mean_ipc']:.3f} | {values['total_l2_mshr_backpressure']} |"
        )
    workload_rows = [
        "| Workload | Baseline cycles | Recommended cycles | Delta |",
        "|---|---:|---:|---:|",
    ]
    base_runs = {
        item["workload"]: item
        for item in sweep["runs"]
        if item["config"] == "rtl_baseline"
    }
    rec_runs = {
        item["workload"]: item
        for item in sweep["runs"]
        if item["config"] == recommended
    }
    first_workload = next(iter(WORKLOADS))
    base_config = base_runs[first_workload]["result"]["configuration"]
    rec_config = rec_runs[first_workload]["result"]["configuration"]
    for workload in WORKLOADS:
        base_cycles = base_runs[workload]["score"]["cycles"]
        rec_cycles = rec_runs[workload]["score"]["cycles"]
        workload_rows.append(
            f"| {workload} | {base_cycles} | {rec_cycles} | {(rec_cycles / base_cycles - 1) * 100:+.1f}% |"
        )
    return f"""# FROST Performance Model — Configuration Study (aligned to FROST cpu_top + soc_top)

## Decision

**{recommended}** has the lowest modeled geomean cycle ratio (**{rec["geomean_cycle_ratio_to_baseline"]:.3f}**) relative to `rtl_baseline`. It uses **{rec_config["l2_mshrs"]} L2 fill slots**.

## RTL reference and model baseline

- `platform_top.sv` joins `cpu_top.sv` and `soc_top.sv` across a 6-bit-ID, 512-bit AXI4 boundary. L1 uses 32-byte lines and L2 uses 64-byte lines.
- At `{RTL_COMMIT}` (22 October 2026), `cpu_top.sv` defaulted to four L2 fill slots and `soc_top.sv` set behavioral DDR latency to 30 cycles.
- Current `cpu_top.sv` uses a two-wide core, a 32-entry ROB, an eight-entry LQ and a 16-entry SQ. Its four-way caches default to 16 KiB L1I, 128 KiB L1D and 2 MiB L2. It defaults to eight L1D request endpoints, eight L2 fill slots and four L2 writeback slots, with L2 prefetch enabled.
- `soc_axi_slave.sv` routes cached DDR addresses to a single 5-bit-ID, 512-bit DDR AXI port and low BRAM/MMIO addresses to a local port. `soc_top.sv` defaults to 80 cycles of behavioral DDR latency and `NUM_SLOTS=max(L2MaxSlots, 8)`.
- The sweep's `rtl_baseline` uses **{base_config["l2_mshrs"]} L2 fill slots** and **{base_config["ddr"]["latency_cycles"]} cycles** of behavioral DDR latency as recorded in its `ModelConfig`.

## Sweep result

{chr(10).join(rows)}

{chr(10).join(workload_rows)}

The baseline has {baseline["total_l2_mshr_backpressure"]} modeled L2-MSHR backpressure events across the workload set. The sweep holds L1D capacity fixed at {base_config["l1d_mshrs"]} request endpoints.

In RTL, `coherence_request_endpoint.sv` encodes source, port class, slot and epoch as separate fields. Class-0 L1D uses slots 0–7, with slot 0 serving the head store and atomics. The model's local four-bit `{{type, slot}}` abstraction checks a capacity of eight slots per type.

## Follow-up experiments

1. **Use the current eight-fill RTL default as the reference for L2 capacity experiments.** The five-bit DDR-facing `{{type, slot}}` ID can encode up to 16 slots of each type. Check response and waiter ordering and synthesis resource use.
2. **Start with two L2 writeback slots.** Both pairs of two- and four-writeback candidates produced the same cycle counts in this workload mix. Use a dirty-eviction trace to test writeback capacity.
3. **Calibrate prefetch behavior with traces.** Compare useful-prefetch rate, L2 waiter pressure, and AXI/DDR queue occupancy.

## What the executable model contains

- `FrostPipeline` models the pipeline and uses `CpuTopMemoryHierarchy` for the caches and AXI master. The hierarchy connects through `SocTopPort`, which `SocTopModel` implements by default.
- Resource-bounded pipeline, ROB/RS/LQ/SQ ownership, CDB pressure, non-speculative stores and branch-recovery penalty.
- Independent L1I/L1D, L2 sector adaptation, MSHR victim reservation/coalescing, writeback slots, transaction-ID checks and valid/ready-style backpressure.
- `soc_axi_slave` physical address decode (DDR vs. local BRAM/MMIO) and a swappable single-channel 512-bit AXI DDR controller (`SingleChannelDdrController`) aligned with `axi_behavioral_memory.sv`.
- Deterministic Redis-like key-value, HTTP/API, FaaS cold-start, Linux-service and memory-stress generators, plus self-tests and a repeatable sweep.

## Calibration and interpretation limits

The cache stage latencies, insertion-LFSR phase, workload instruction mixes, and branch rates are explicit modelling assumptions. Treat sweep results as comparative sensitivity directions until calibrated against Verilator RTL traces.
"""


def parse_args() -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("selftest", "sweep", "audit"):
        item = sub.add_parser(command)
        item.add_argument("--out", type=Path, required=True)
    report = sub.add_parser("report")
    report.add_argument("--sweep", type=Path, required=True)
    report.add_argument("--out", type=Path, required=True)
    run = sub.add_parser("run")
    run.add_argument("--workload", choices=sorted(_named_workloads()), required=True)
    run.add_argument("--seed", type=int, default=11)
    run.add_argument("--out", type=Path, required=True)
    run.add_argument("--config-file", type=Path)
    run.add_argument("--instruction-trace", type=Path)
    memory_run = sub.add_parser("memory-run", help="Run a DDR benchmark loop body")
    memory_run.add_argument("--kernel", choices=KERNELS, required=True)
    memory_run.add_argument("--scale-shift", type=int, default=4)
    memory_run.add_argument("--mlp-lines", type=int, default=512)
    memory_run.add_argument("--passes", type=int, default=1)
    memory_run.add_argument("--config-file", type=Path)
    memory_run.add_argument("--out", type=Path, required=True)
    replay = sub.add_parser(
        "replay", help="Replay an external trace through the FROST architectural model"
    )
    replay.add_argument(
        "--trace",
        type=Path,
        required=True,
        help="Path to trace file (.jsonl, .csv, etc.)",
    )
    replay.add_argument(
        "--config",
        default="baseline",
        choices=sorted(get_design_variants()),
        help="Design variant configuration to use (default: baseline)",
    )
    replay.add_argument("--out", type=Path, help="Optional output JSON path")
    explore = sub.add_parser(
        "explore",
        help="Compare design variants and report modeled sensitivities for FROST",
    )
    explore.add_argument(
        "--workload",
        choices=sorted(_named_workloads()),
        help="Built-in workload to evaluate",
    )
    explore.add_argument(
        "--trace", type=Path, help="Execution trace file to replay across variants"
    )
    explore.add_argument("--seed", type=int, default=11)
    explore.add_argument(
        "--out", type=Path, help="Path to save exploration JSON results"
    )
    explore.add_argument(
        "--report", type=Path, help="Path to save the Markdown sensitivity report"
    )
    return parser.parse_args()


def main() -> int:
    """Run the selected command; return 1 if the self-test fails, else 0."""
    args = parse_args()
    if args.command == "selftest":
        result = selftest()
        dump_json(args.out, result)
        return 0 if result["passed"] else 1
    if args.command == "audit":
        dump_json(args.out, rtl_audit())
        return 0
    if args.command == "sweep":
        dump_json(args.out, sweep_configurations())
        return 0
    if args.command == "run":
        dump_json(
            args.out,
            run_workload(
                load_config(args.config_file),
                args.workload,
                args.seed,
                instruction_trace=args.instruction_trace,
            ),
        )
        return 0
    if args.command == "memory-run":
        dump_json(
            args.out,
            run_memory_kernel(
                load_config(args.config_file),
                args.kernel,
                args.scale_shift,
                args.mlp_lines,
                args.passes,
            ),
        )
        return 0
    if args.command == "report":
        sweep = json.loads(args.sweep.read_text(encoding="utf-8"))
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(report_markdown(sweep), encoding="utf-8")
        return 0
    if args.command == "replay":
        variants = get_design_variants()
        config = variants[args.config]
        ops = load_trace_ops(args.trace)
        pipeline = FrostPipeline(config, ops)
        for op in ops:
            line = pipeline._fetch_line(op.fetch_address)
            pipeline.fetch_state[line] = "ready"
        result = pipeline.run()
        result["trace"] = str(args.trace)
        result["config"] = config.name
        result["micro_ops"] = len(ops)
        if args.out:
            dump_json(args.out, result)
        else:
            print(json.dumps(result, indent=2))
        return 0
    if args.command == "explore":
        target = args.trace or args.workload
        if not target:
            raise ValueError(
                "Either --workload or --trace must be provided for explore"
            )
        exploration = explore_design_variants(target, seed=args.seed)
        if args.out:
            dump_json(args.out, exploration)
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(
                generate_optimization_report(exploration), encoding="utf-8"
            )
        if not args.out and not args.report:
            print(generate_optimization_report(exploration))
        return 0
    raise AssertionError(args.command)


if __name__ == "__main__":
    raise SystemExit(main())
