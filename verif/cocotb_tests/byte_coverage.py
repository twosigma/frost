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

"""Mandatory byte and address cases shared by memory tests.

Each matrix runs with its existing suite. For example, select one with
./scripts/frost.py cocotb load_queue_sq_forward --testcase test_byte_load_lanes
or use --testcase 'test_byte_.*' to select all byte tests in a suite.

Suite                              Test
load_queue, load_queue_sq_forward  test_byte_load_lanes
store_wbuf                         test_byte_hot_drains
coherence_home                     test_byte_shared_generations
rva23_cached_memory                test_byte_reservation_reuse, test_byte_amo_relations
ma_engine                          test_byte_split_edges
l2tlb                              test_byte_translation_edges
ptw_walk_cache                     test_byte_pte_endpoints
coherence_read_stream              test_byte_stream_edges
axi_coherent_bridge                test_byte_page_tail, test_byte_reject_crossing

COCOTB_RANDOM_SEED (default 20261211 for these matrices) varies data, timing
and/or case order. Every run must still admit and check every scenario.
The forwarding target takes SQ data. The default load queue checks the
blocked path and subsequent memory read. The AXI tests also run through
coherent_axi_ingress and at the narrower bridge widths.
"""

import os
import random
from collections.abc import Iterable
from typing import Any


class Cases[Key]:
    """Require one admission and one successful check per distinct scenario."""

    def __init__(self, dut: Any, name: str, cases: Iterable[Key]) -> None:
        """Shuffle a fixed list without changing the uniform traffic generators."""
        self.seed = int(os.environ.get("COCOTB_RANDOM_SEED", "20261211"), 0)
        self.rng = random.Random(self.seed)
        self.order = list(cases)
        self.rng.shuffle(self.order)
        self.required = set(self.order)
        assert self.required and len(self.required) == len(self.order)
        self.accepted: set[Key] = set()
        self.checked: set[Key] = set()
        self.log = dut._log
        self.name = name
        self.log.info(
            "directed %s seed=%d required=%d", name, self.seed, len(self.order)
        )

    def accept(self, key: Key) -> None:
        """Record an observed acceptance, including requests later canceled."""
        assert key in self.required and key not in self.accepted, key
        self.accepted.add(key)

    def check(self, key: Key) -> None:
        """Credit a scenario only after checking all responses and side effects."""
        assert key in self.accepted and key not in self.checked, key
        self.checked.add(key)

    def finish(self, expected_count: int) -> None:
        """Check the intended cardinality independently of the enumerator."""
        self.log.info(
            "directed %s seed=%d accepted=%d checked=%d",
            self.name,
            self.seed,
            len(self.accepted),
            len(self.checked),
        )
        assert len(self.required) == expected_count, (
            self.name,
            len(self.required),
            expected_count,
        )
        assert self.checked == self.required, self.required - self.checked
