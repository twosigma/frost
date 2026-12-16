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


"""Check that the head store enters the home past readers of younger stores."""

from typing import Any

import cocotb

from cocotb_tests.cache.test_coherence_cluster_fill_cycle import FillCycle
from cocotb_tests.cache.test_coherence_cluster_stress import BASE

# The three younger stores' sectors, and seven DMA readers of them. Each
# reader is ordered behind its younger store, which waits for the head store.
YOUNGERS = (BASE + 64, BASE + 128, BASE + 192)
READERS = tuple(zip(YOUNGERS * 3, range(8, 15)))


@cocotb.test()
async def head_store_enters_past_dependent_readers(dut: Any) -> None:
    """Admit the head store while readers ordered behind borrowed stores wait."""
    b = FillCycle(dut)
    await b.reset()
    # The head shares the resident store's home set (a 2 KiB home), so it
    # waits for endpoint 0 instead of borrowing a free endpoint.
    resident, head = BASE + 256, BASE + 768

    b.hold_release = True
    await b.store(resident, 0x11)
    await b.wait_for(lambda: not b.get("o_pending_store"), "resident store install")
    assert b.get("o_live_stores") == 1

    # Endpoint 0 stays held on resident's release while the three younger
    # stores take borrowed endpoints and home completions.
    b.hold_reads = True
    await b.store(head, 0x22)
    await b.step(20)
    for idx, sector in enumerate(YOUNGERS):
        await b.store(sector, 0x33 + 0x11 * idx)
    await b.wait_for(
        lambda: all(sector in b.read_addresses for sector in YOUNGERS),
        "three younger stores' memory reads",
    )
    assert head not in b.read_addresses

    # The readers compete for the home's remaining demand completions while
    # endpoint 0 is held, and keep competing when it is released.
    for sector, agent_id in READERS:
        b.read(sector, agent_id=agent_id)
    await b.step(100)
    b.hold_release = False
    b.hold_reads = False
    await b.wait_for(lambda: head in b.read_addresses, "head store's memory read")
    waiting = sum(req.phase == 0 for req in b.dmas.values())
    dut._log.info("cycle %d: head store admitted, %d readers waiting", b.cycle, waiting)
    assert waiting, "no reader was waiting when the head store entered the home"

    await b.wait_for(lambda: not b.get("o_pending_store"), "all stores drained")
    await b.wait_for(lambda: not b.dmas, "all DMA reads complete")
    assert b.installed == b.acks == b.pushed == 5
    dut._log.info("cycle %d: stores and readers drained", b.cycle)
