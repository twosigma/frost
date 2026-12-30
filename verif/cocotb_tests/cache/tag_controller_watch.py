#    Copyright (c) 2026 John Goodacre.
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

"""Count what main memory's capability tags do on their way to DDR and back.

FROST_TAG_CONTROLLER_WATCH=1 starts this watch in the real-program bench. It
logs one line per program run and fails a run whose counts fall short of the
minima the lane names.

Internal tag setup (an RVY build without FROST_RVY_EXTERNAL_TAGS=1): the
tag controller frost_tag_controller, instance
cpu_and_memory_subsystem.cpu.cluster_memory.gen_tag_controller.tag_controller,
must be in the build. The watch counts the pulses of its o_perf_events:

    root_clear  a tag operation resolved by a clear root bit
    cache_hit   resolved by the tag-line cache
    fetched     a tag line read from memory
    new_clear   a new tag line started all clear
    written     a tag line written to memory
    folded      an all-clear tag line folded into its root bit

and, from the home above the controller, the write-backs that alone held back a
request for their own line while memory had not answered them, for each of its
two write-back slots. (The fill that evicted the line holds such a request too,
until it has installed; those do not count.)

    held_wb             write-backs with at least one such request
    held_wb0, held_wb1  the same by slot (the home takes the lowest free one)

It fails on the controller's o_fatal. FROST_TAG_CONTROLLER_MIN gives minima as
"name=count,..." (for example "fetched=1,written=1,folded=1").

External tag setup (FROST_RVY_EXTERNAL_TAGS=1 in FROST_VERILATOR_EXTRA_ARGS):
there is no controller and the tags travel to the behavioral DDR model as
AXI user bits. The watch counts the model's accepted W beats and R beats
whose user bits are not all zero (tagged_writes, tagged_reads), with minima
from FROST_TAG_EXTERNAL_MIN.
"""

import os
from collections import Counter
from typing import Any

from cocotb.triggers import FallingEdge

CONTROLLER = (
    "cpu_and_memory_subsystem.cpu.cluster_memory.gen_tag_controller.tag_controller"
)
DDR_MODEL = "cpu_and_memory_subsystem.soc.gen_behavioral_ddr.ddr_model"
EVENTS = ("root_clear", "cache_hit", "fetched", "new_clear", "written", "folded")
HELD = ("held_wb0", "held_wb1")
HELD_ANY = "held_wb"


def _handle(dut: Any, path: str) -> Any:
    handle = dut
    for part in path.split("."):
        handle = getattr(handle, part)
    return handle


def _minima(text: str) -> dict[str, int]:
    minima: dict[str, int] = {}
    for item in filter(None, (field.strip() for field in text.split(","))):
        name, _, count = item.partition("=")
        minima[name.strip()] = int(count)
    return minima


def external_tags_build() -> bool:
    """Return whether the build is the external tag setup."""
    return "FROST_RVY_EXTERNAL_TAGS=1" in os.environ.get(
        "FROST_VERILATOR_EXTRA_ARGS", ""
    )


class TagControllerWatch:
    """Count tag-controller events (internal setup) or tagged DDR beats."""

    def __init__(self, dut: Any) -> None:
        """Resolve the controller, or the DDR model in the external setup."""
        self.external = external_tags_build()
        if self.external:
            # Written out (not through _handle) so that the signal-visibility
            # check can resolve each path to its rule.
            model = dut.cpu_and_memory_subsystem.soc.gen_behavioral_ddr.ddr_model
            self.clk = model.i_clk
            self.rst = model.i_rst
            self.signals = (
                model.i_axi_wvalid,
                model.o_axi_wready,
                model.i_axi_wuser,
                model.o_axi_rvalid,
                model.i_axi_rready,
                model.o_axi_ruser,
            )
            self.minima = _minima(os.environ.get("FROST_TAG_EXTERNAL_MIN", ""))
            self.path = DDR_MODEL
        else:
            # An RVY build with the internal setup must have the controller.
            controller = dut.cpu_and_memory_subsystem.cpu.cluster_memory.gen_tag_controller.tag_controller
            self.clk = controller.i_clk
            self.rst = controller.i_rst
            self.events = controller.o_perf_events
            self.fatal = controller.o_fatal
            self.fatal_addr = controller.o_fatal_addr
            home = (
                dut.cpu_and_memory_subsystem.cpu.cluster_memory.gen_coherent_tier.home
            )
            self.response = home.array_response
            self.from_engine = home.decision_engine
            self.slot_match = home.wb_block_q
            self.fill_blocks = home.fill_blocks
            self.slot_sent = home.wb_sent_q
            self.minima = _minima(os.environ.get("FROST_TAG_CONTROLLER_MIN", ""))
            self.path = CONTROLLER
        self.counts: Counter[str] = Counter()
        self.fatal_seen: int | None = None
        # Write-back slots whose present write has already been counted.
        self.held = 0

    def clear(self) -> None:
        """Start the counts of a new run."""
        self.counts.clear()
        self.fatal_seen = None
        self.held = 0

    async def run(self) -> None:
        """Sample every cycle of the controller's (or the model's) clock."""
        while True:
            await FallingEdge(self.clk)
            if int(self.rst.value):
                continue
            if self.external:
                wv, wr, wu, rv, rr, ru = (int(s.value) for s in self.signals)
                if wv and wr and wu:
                    self.counts["tagged_writes"] += 1
                if rv and rr and ru:
                    self.counts["tagged_reads"] += 1
                continue
            events = int(self.events.value)
            if events:
                for bit, name in enumerate(EVENTS):
                    if events >> bit & 1:
                        self.counts[name] += 1
            sent = int(self.slot_sent.value)
            self.held &= sent
            if sent & ~self.held and int(self.response.value):
                # The address comparison itself, not the home's use of it.
                match = sent & ~self.held & int(self.slot_match.value)
                if (
                    match
                    and int(self.from_engine.value)
                    and not int(self.fill_blocks.value)
                ):
                    self.held |= match
                    for slot, name in enumerate(HELD):
                        self.counts[name] += match >> slot & 1
                        self.counts[HELD_ANY] += match >> slot & 1
            if self.fatal_seen is None and int(self.fatal.value):
                self.fatal_seen = int(self.fatal_addr.value)

    def verify(self, log: Any, run_number: int) -> None:
        """Log this run's counts and check them against the minima."""
        names = (
            ("tagged_writes", "tagged_reads")
            if self.external
            else (*EVENTS, HELD_ANY, *HELD)
        )
        setup = "external" if self.external else "internal"
        summary = " ".join(f"{name}={self.counts[name]}" for name in names)
        log.info(
            f"TAG_CONTROLLER_WATCH run {run_number} {setup} {self.path}: {summary}"
        )
        assert self.fatal_seen is None, (
            f"tag controller fatal at address {self.fatal_seen:#x}"
        )
        short = {
            name: (self.counts[name], least)
            for name, least in self.minima.items()
            if self.counts[name] < least
        }
        assert not short, f"tag events below their minima (count, minimum): {short}"
