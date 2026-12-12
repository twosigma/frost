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

"""Exercise the common-clock alias loop at the cluster's hart ports."""

from collections import deque
from typing import Any

import cocotb

from cocotb_tests.cache.test_frost_cluster_memory import ClusterMemoryBench

ALIAS = 0xC0000020
SECTOR = 0x80000020
LINE = 0x80000000
FETCH = {34: 0x1000, 35: 0x1020}
LIMIT = 4096
MIN_STABLE = 256


class AliasFetchNoProgress(Exception):  # noqa: N818
    """The second BRAM fetch holds AR while the active alias needs a fill."""

    def __init__(self, cycles: int) -> None:
        """Report consecutive cycles with all four requests held."""
        super().__init__(
            f"{cycles} stable cycles: local=32 slot=34 AR=35 fill={LINE:#x} DDR idle"
        )


def fill_blocked(fabric: Any) -> bool:
    """Check that the fabric is holding the alias line read behind the master."""
    return (
        bool(fabric.pending_q.value)
        and not int(fabric.queued_write.value)
        and int(fabric.queued_id.value) < 32
        and int(fabric.queued_addr.value) == LINE
        and not int(fabric.master_ready.value)
    )


class AliasBench(ClusterMemoryBench):
    """Model soc_axi_slave's active local operation and one waiting AR."""

    def __init__(self, dut: Any) -> None:
        """Keep the local path separate from the always-ready DDR path."""
        super().__init__(dut)
        self.local: deque[int] = deque()
        self.accepted: list[int] = []
        self.expected = {
            32: self.expected_sector(SECTOR) & ((1 << 64) - 1),
            34: int.from_bytes(bytes(range(32)), "little"),
            35: int.from_bytes(bytes(range(32, 64)), "little"),
        }

    def queue_read(self, arid: int, araddr: int) -> None:
        """Send fills straight to DDR and serialize local reads through R."""
        self.dut._log.info("C%d AR id=%d addr=%#x", self.cycle, arid, araddr)
        if arid < 32:
            assert araddr == LINE and self.get("o_axi_arsize") == 6
            super().queue_read(arid, araddr)
            return
        assert araddr == (ALIAS if arid == 32 else FETCH[arid])
        assert self.get("o_axi_arsize") == (3 if arid == 32 else 5)
        assert arid not in self.accepted and len(self.local) < 2
        self.accepted.append(arid)
        self.local.append(arid)

    async def local_tick(self) -> None:
        """Present a reply only when the head operation has completed."""
        if self.local and not any(rid >= 32 for _, rid, _ in self._r_queue):
            rid = self.local[0]
            if rid != 32:
                data = self.expected[rid] << (8 * (FETCH[rid] % self.line))
                self._r_queue.append((self.cycle + 1, rid, data))
            elif self.dma_responses:
                dma_id, sector, error = self.dma_responses.popleft()
                assert (
                    dma_id == 8 and not error and sector == self.expected_sector(SECTOR)
                )
                self._r_queue.append(
                    (self.cycle + 1, rid, (sector & ((1 << 64) - 1)) << 256)
                )
        assert self.get("o_axi_rready")
        await self.tick()
        if self.get("i_axi_rvalid") and self.get("i_axi_rid") >= 32:
            assert self.local.popleft() == self.get("i_axi_rid")

    async def run(self, fetches: int, warm: bool = False) -> None:
        """Demand the upper sector, then occupy one or both fetch slots."""
        await self.reset()
        if warm:
            assert await self.dma_read(SECTOR) == self.expected_sector(SECTOR)
            await self.wait_fills_idle()
            assert [addr for _, addr in self.axi_reads] == [LINE]
            self.axi_reads.clear()
        await self.set(
            i_data_req_valid=1,
            i_data_req_addr=ALIAS,
            i_data_req_size=3,
            i_data_req_cache=0,
            i_data_req_prot=3,
            i_coherent_req_addr=SECTOR,
            i_coherent_req_id=8,
            i_coherent_req_non_alloc=1,
        )
        fabric = self.dut.memory_fabric
        target = [32, *list(FETCH)[:fetches]]
        replies: list[int] = []
        sent = 0
        dma_taken = overlap = False
        blocked = quiet = 0
        for _ in range(LIMIT):
            # soc_axi_slave.ar_ddr_ok lets DDR fills bypass a full local slot.
            ddr = self.get("o_axi_arid") < 32
            await self.set(
                i_axi_arready=int(ddr or len(self.local) < 2),
                i_fetch_req_valid=int(bool(self.accepted) and sent < fetches),
                i_fetch_req_id=sent & 1,
                i_fetch_req_addr=FETCH[34 + (sent & 1)],
                # Loop the alias back once the fetches enter the fabric.
                i_coherent_req_valid=int(sent == fetches and not dma_taken),
            )
            if self.get("i_fetch_req_valid") and self.get("o_fetch_req_ready"):
                sent += 1
            if self.get("i_coherent_req_valid") and self.get("o_coherent_req_ready"):
                dma_taken = True
                self.dut._log.info("C%d ingress read %#x", self.cycle, SECTOR)
            if self.get("o_data_resp_valid"):
                assert self.get("o_data_resp_ok")
                data = self.get("o_data_resp_data") >> 256 & ((1 << 64) - 1)
                assert data == self.expected[32]
                self.dut._log.info("C%d alias reply %#x", self.cycle, data)
                replies.append(32)
            if self.get("o_fetch_resp_valid"):
                rid = 34 + self.get("o_fetch_resp_id")
                assert not self.get("o_fetch_resp_error")
                assert self.get("o_fetch_resp_data") == self.expected[rid]
                self.dut._log.info("C%d fetch reply id=%d", self.cycle, rid)
                replies.append(rid)
            assert replies == target[: len(replies)]
            assert not self.axi_writes
            held = (
                list(self.local) == [32, 34]
                and self.get("o_axi_arvalid")
                and not self.get("i_axi_arready")
                and self.get("o_axi_arid") == 35
                and self.get("o_axi_araddr") == FETCH[35]
            )
            if held and not overlap:
                self.dut._log.info("C%d local=32 slot=34 AR=35 stalled", self.cycle)
                overlap = True
            stuck = (
                held
                and dma_taken
                and not self._r_queue
                and not self.dma_responses
                and fill_blocked(fabric)
            )
            blocked = blocked + 1 if stuck else 0
            if blocked == 1:
                self.dut._log.info(
                    "C%d queued fill %#x, master_ready=0", self.cycle, LINE
                )
            quiet = quiet + 1 if replies == target and self.get("o_axi_idle") else 0
            if quiet == 16:
                assert dma_taken and (fetches == 1 or overlap)
                assert (
                    self.accepted == target
                    and not self.local
                    and not self.dma_responses
                )
                assert [addr for _, addr in self.axi_reads if addr == LINE] == (
                    [] if warm else [LINE]
                )
                self.dut._log.info("C%d replies=%s warm=%s", self.cycle, replies, warm)
                return
            data_taken = self.get("i_data_req_valid") and self.get("o_data_req_ready")
            await self.local_tick()
            if data_taken:
                await self.set(i_data_req_valid=0)
        # Only the sustained, fully observed wait can be an expected error.
        assert blocked >= MIN_STABLE, (
            f"Timed out with replies={replies}, blocked={blocked}"
        )
        assert sent == 2 and not warm and not replies and self.accepted == [32, 34]
        assert all(addr != LINE for _, addr in self.axi_reads)
        raise AliasFetchNoProgress(blocked)


@cocotb.test()
async def cold_alias_one_fetch(dut: Any) -> None:
    """Check that the DDR fill bypasses the occupied local slot."""
    await AliasBench(dut).run(1)


@cocotb.test()
async def warm_alias_two_fetches(dut: Any) -> None:
    """Check that a resident sector releases the slot without a DDR read."""
    await AliasBench(dut).run(2, warm=True)


@cocotb.test(expect_error=AliasFetchNoProgress)
async def clusterfab_alias_two_fetch_progress(dut: Any) -> None:
    """Reproduce a second fetch holding AR ahead of the alias fill."""
    await AliasBench(dut).run(2)
