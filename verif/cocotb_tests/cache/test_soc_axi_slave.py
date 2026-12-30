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

"""Check AXI decoder READY paths, channel ownership, narrow lanes and completion."""

import os
import random
from itertools import permutations
from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.axi.axi_models import check_ready_path

# The lane with capability tags (soc_axi_slave RVY=1).
TAGS = os.environ.get("FROST_AXI_SLAVE_TAGS") == "1"


class Bench:
    """Drive the public interfaces and track external transactions."""

    def __init__(self, dut: Any) -> None:
        """Initialize the interface and scoreboard."""
        self.dut = dut
        self.held: dict[str, tuple[int, ...]] = {}
        self.local_count = 0

    async def step(self, **inputs: int) -> dict[str, int]:
        """Advance one clock edge and sample the interface."""
        self.dut.i_clk.value = 0
        for name, value in inputs.items():
            getattr(self.dut, "i_" + name).value = value
        await Timer(5, unit="ns")
        groups = {
            "local_": (
                "valid",
                "write",
                "addr",
                "size",
                "prot",
                "wdata",
                "wstrb",
                "error",
                "user",
            ),
            "axi_r": ("valid", "id", "data", "resp", "last", "user"),
            "axi_b": ("valid", "id", "resp", "user"),
            "ddr_axi_ar": ("valid", "id", "addr", "len", "size", "burst"),
            "ddr_axi_aw": ("valid", "id", "addr", "len", "size", "burst"),
            "ddr_axi_w": ("valid", "data", "strb", "last"),
        }
        names = [
            "axi_awready",
            "axi_wready",
            "axi_arready",
            "local_resp_ready",
            "ddr_axi_rready",
            "ddr_axi_bready",
        ]
        names += [
            prefix + field for prefix, fields in groups.items() for field in fields
        ]
        names += ["local_wdata_hi", "local_wstrb_hi", "local_wtag", "ddr_axi_wuser"]
        s = {name: int(getattr(self.dut, "o_" + name).value) for name in names}
        # CPU and local offers sampled just before a synchronous reset edge
        # are discarded on that edge, even when the receiver is stalled.
        reset = int(self.dut.i_axi_rst.value)
        for prefix, fields in groups.items():
            payload = tuple(s[prefix + field] for field in fields[1:])
            # Read requests have no meaningful write payload.
            if prefix == "local_" and not s["local_write"]:
                payload = payload[:4] + payload[-2:]
            valid = s[prefix + "valid"]
            if prefix in self.held and not reset:
                assert valid and payload == self.held[prefix], prefix
            ready = int(getattr(self.dut, "i_" + prefix + "ready").value)
            if not reset and valid and not ready:
                self.held[prefix] = payload
            else:
                self.held.pop(prefix, None)
        if not reset:
            self.local_count += s["local_valid"] * int(self.dut.i_local_ready.value)
        self.dut.i_clk.value = 1
        await Timer(5, unit="ns")
        return s

    async def reset(self) -> None:
        """Reset the device and initialize its inputs."""
        for signal in self.dut:
            if signal._name.startswith("i_"):
                signal.value = 0
        await self.step(
            axi_rst=1, axi_wlast=1, ddr_axi_rlast=1, axi_awburst=1, axi_arburst=1
        )
        await self.step()
        await self.step(axi_rst=0)

    async def address(self, channel: str, ident: int, addr: int, size: int) -> None:
        """Check address."""
        for _ in range(40):
            s = await self.step(
                **{
                    f"axi_{channel}valid": 1,
                    f"axi_{channel}id": ident,
                    f"axi_{channel}addr": addr,
                    f"axi_{channel}size": size,
                    f"axi_{channel}prot": 3,
                }
            )
            if s[f"axi_{channel}ready"]:
                getattr(self.dut, f"i_axi_{channel}valid").value = 0
                return
        raise AssertionError("address was never accepted")


@cocotb.test()
@cocotb.parametrize(
    (("source", "ready"), (("awvalid", "wready"), ("araddr", "arready")))
)
async def decoder_ready_isolation(dut: Any, source: str, ready: str) -> None:
    """Probe CPU READY paths with empty address slots."""
    await Bench(dut).reset()
    if source == "awvalid":
        dut.i_local_ready.value = 1
        dut.i_axi_awaddr.value = 0x40000000
        dut.i_axi_awsize.value = 3
        dut.i_axi_wvalid.value = 1
        value = 1
    else:
        # DDR is stalled. Keep ARVALID low so a line-sized access is never
        # issued to local memory while isolating the address input.
        dut.i_axi_arsize.value = 6
        dut.i_axi_araddr.value = 0x1000
        value = 0x80001000
    await check_ready_path(
        getattr(dut, f"i_axi_{source}"), value, getattr(dut, f"o_axi_{ready}")
    )


@cocotb.test()
async def reset_cancels_buffered_ddr_requests(dut: Any) -> None:
    """Drop all five DDR handshake outputs before the first reset edge."""
    b = Bench(dut)
    await b.reset()
    s = await b.step(
        axi_awvalid=1,
        axi_awaddr=0x80001000,
        axi_awsize=6,
        axi_wvalid=1,
        axi_wdata=0xAB,
        axi_wstrb=1,
        axi_arvalid=1,
        axi_araddr=0x80002000,
        axi_arsize=6,
        axi_rready=1,
        axi_bready=1,
    )
    assert s["axi_awready"] and s["axi_wready"] and s["axi_arready"]
    # Remove the original offers. The decoder now holds all three requests.
    s = await b.step(axi_awvalid=0, axi_wvalid=0, axi_arvalid=0)
    outputs = ("awvalid", "wvalid", "arvalid", "rready", "bready")
    for name in outputs:
        assert s["ddr_axi_" + name], name
    # Bench.step samples before raising the clock. The DDR receiver could already
    # accept a stale request on this edge, while the decoder clears its flops.
    s = await b.step(axi_rst=1, ddr_axi_awready=1, ddr_axi_wready=1, ddr_axi_arready=1)
    for name in outputs:
        assert not s["ddr_axi_" + name], name
    for _ in range(2):
        s = await b.step(axi_rst=0)
        assert not (s["ddr_axi_awvalid"] or s["ddr_axi_wvalid"] or s["ddr_axi_arvalid"])


@cocotb.test()
async def narrow_lanes_complete_once_on_response(dut: Any) -> None:
    """Check narrow lanes complete once on response."""
    b = Bench(dut)
    await b.reset()
    data = int.from_bytes(bytes(range(64)), "little")
    for size in range(4):
        addr = 0x40000000 + 64 - (1 << size)
        strb = ((1 << (1 << size)) - 1) << (addr & 63)
        await b.step(axi_awuser=size & 1)
        await b.address("aw", 32, addr, size)
        await b.step(axi_awuser=1 - (size & 1))
        s = await b.step(axi_wvalid=1, axi_wdata=data, axi_wstrb=strb)
        assert s["axi_wready"] and s["local_valid"]
        # The decoder now owns the beat, including its original byte lanes.
        await b.step(axi_wvalid=0, axi_wdata=0, axi_wstrb=0)
        for _ in range(5):
            s = await b.step()
            assert s["local_valid"] and not s["axi_bvalid"]
            assert (s["local_addr"], s["local_size"], s["local_prot"]) == (
                addr,
                size,
                3,
            )
            assert s["local_user"] == (size & 1)
            assert s["local_wdata"] == data >> 448
            assert s["local_wstrb"] == strb >> 56
        s = await b.step(local_ready=1)
        assert s["local_valid"] and not s["axi_wready"]
        await b.step(local_ready=0)
        for _ in range(7):
            assert not (await b.step())["axi_bvalid"]
        s = await b.step(local_resp_valid=1, local_resp_status=2)
        assert s["local_resp_ready"]
        for _ in range(4):
            s = await b.step(local_resp_valid=0)
            assert s["axi_bvalid"] and s["axi_bid"] == 32 and s["axi_bresp"] == 2
        await b.step(axi_bready=1)
        await b.step(axi_bready=0)
        await b.address("ar", 35, addr, size)
        await b.step(local_ready=1)
        await b.step(
            local_ready=0,
            local_resp_valid=1,
            local_resp_rdata=0xDEADBEEF,
            local_resp_status=3,
        )
        for _ in range(4):
            s = await b.step(local_resp_valid=0)
            assert s["axi_rvalid"] and s["axi_rid"] == 35 and s["axi_rresp"] == 3
            assert s["axi_rdata"] == 0xDEADBEEF << 448
        await b.step(axi_rready=1)
        await b.step(axi_rready=0)
    assert b.local_count == 8


@cocotb.test()
async def stalled_local_write_cannot_be_replaced_by_later_read(dut: Any) -> None:
    """Check stalled local write cannot be replaced by later read."""
    b = Bench(dut)
    await b.reset()
    await b.address("aw", 32, 0x40000000, 2)
    s = await b.step(axi_wvalid=1, axi_wstrb=15, axi_wdata=0x1234)
    assert s["axi_wready"]
    await b.step(axi_wvalid=0, axi_wdata=0)
    await b.address("ar", 34, 0x1000, 3)
    for _ in range(5):
        s = await b.step()
        assert s["local_valid"] and s["local_write"] and s["local_addr"] == 0x40000000
    await b.step(local_ready=1)
    await b.step(axi_wvalid=0, local_ready=0, local_resp_valid=1)
    s = await b.step(local_resp_valid=0, local_ready=1)
    assert s["local_valid"] and not s["local_write"] and s["local_addr"] == 0x1000
    assert b.local_count == 2


@cocotb.test()
async def reordered_home_replies(dut: Any) -> None:
    """Return all eight fill IDs and four victim IDs out of order at the DDR pins."""
    b = Bench(dut)
    await b.reset()
    await b.step(ddr_axi_arready=1, ddr_axi_awready=1, ddr_axi_wready=1)
    for rid in range(8):
        s = await b.step(
            axi_arvalid=1, axi_arid=rid, axi_araddr=0x80000000 + 64 * rid, axi_arsize=6
        )
        assert s["axi_arready"] and s["ddr_axi_arvalid"]
        assert s["ddr_axi_arid"] == rid and s["ddr_axi_araddr"] == 64 * rid
    await b.step(axi_arvalid=0)
    for wid in range(16, 20):
        await b.address("aw", wid, 0x80000000 + 64 * wid, 6)
        s = await b.step(axi_wvalid=1, axi_wdata=wid, axi_wstrb=(1 << 64) - 1)
        assert s["ddr_axi_awvalid"] and s["ddr_axi_awid"] == wid
        assert s["ddr_axi_awaddr"] == 64 * wid
        assert s["axi_wready"] and s["ddr_axi_wvalid"] and s["ddr_axi_wdata"] == wid
        await b.step(axi_wvalid=0)

    # Each stalled B overlaps two R transfers. The second read of the pair
    # transfers alongside B, including independent error responses.
    for index, rid in enumerate((7, 1, 5, 3, 6, 0, 4, 2)):
        wid = (19, 16, 18, 17)[index // 2]
        data = (rid + 1) << 480
        rresp, bresp = (2 if rid == 5 else 0), (3 if wid == 19 else 0)
        s = await b.step(
            ddr_axi_rvalid=1,
            ddr_axi_rid=rid,
            ddr_axi_rdata=data,
            ddr_axi_rresp=rresp,
            ddr_axi_bvalid=1,
            ddr_axi_bid=wid,
            ddr_axi_bresp=bresp,
            axi_rready=1,
            axi_bready=index % 2,
        )
        assert s["ddr_axi_rready"] and s["axi_rvalid"] and s["axi_rlast"]
        assert (
            s["axi_rid"] == rid and s["axi_rdata"] == data and s["axi_rresp"] == rresp
        )
        assert s["ddr_axi_bready"] == index % 2 and s["axi_bvalid"]
        assert s["axi_bid"] == wid and s["axi_bresp"] == bresp
    s = await b.step(ddr_axi_rvalid=0, ddr_axi_bvalid=0)
    assert not s["axi_rvalid"] and not s["axi_bvalid"] and not b.held


@cocotb.test()
async def ddr_channels_and_response_mux_hold_ownership(dut: Any) -> None:
    """Check ddr channels and response mux hold ownership."""
    b = Bench(dut)
    await b.reset()
    await b.address("aw", 17, 0x80001000, 6)
    s = await b.step(
        axi_wvalid=1, axi_wdata=0x123456, axi_wstrb=(1 << 64) - 1, ddr_axi_wready=1
    )
    assert s["ddr_axi_wvalid"] and s["axi_wready"]
    for _ in range(5):
        s = await b.step(axi_wvalid=0, ddr_axi_wready=0)
        assert s["ddr_axi_awvalid"] and not s["ddr_axi_wvalid"]
        assert s["ddr_axi_awaddr"] == 0x1000 and s["ddr_axi_awid"] == 17
    await b.step(ddr_axi_awready=1)
    await b.step(ddr_axi_awready=0, ddr_axi_arready=1)
    await b.address("ar", 21, 0x80002000, 6)
    # A DDR R is already stalled when a local R becomes available.
    await b.step(
        ddr_axi_rvalid=1, ddr_axi_rid=21, ddr_axi_rdata=0x5678, ddr_axi_rresp=2
    )
    await b.address("ar", 34, 0x1000, 3)
    await b.step(local_ready=1)
    await b.step(local_ready=0, local_resp_valid=1, local_resp_rdata=0xCAFE)
    for _ in range(5):
        s = await b.step(local_resp_valid=0)
        assert s["axi_rid"] == 21 and s["axi_rdata"] == 0x5678 and s["axi_rresp"] == 2
    await b.step(axi_rready=1)
    s = await b.step(ddr_axi_rvalid=0)
    assert s["axi_rvalid"] and s["axi_rid"] == 34 and s["axi_rdata"] == 0xCAFE
    await b.step(axi_rready=0, ddr_axi_bvalid=1, ddr_axi_bid=17, ddr_axi_bresp=3)
    await b.address("aw", 32, 0x40000000, 0)
    await b.step(axi_wvalid=1, axi_wstrb=1, local_ready=1)
    await b.step(axi_wvalid=0, local_ready=0, local_resp_valid=1, local_resp_status=2)
    for _ in range(5):
        s = await b.step(local_resp_valid=0)
        assert s["axi_bid"] == 17 and s["axi_bresp"] == 3
    await b.step(axi_bready=1)
    s = await b.step(ddr_axi_bvalid=0)
    assert s["axi_bvalid"] and s["axi_bid"] == 32 and s["axi_bresp"] == 2


@cocotb.test()
async def fill_bypasses_two_waiting_local_reads(dut: Any) -> None:
    """Hold all local replies until DDR returns, in every AR order."""
    reads = {
        32: (0xC0000020, 3, 3),
        34: (0x1000, 5, 7),
        35: (0x1020, 5, 7),
        7: (0x80000000, 6, 3),
    }
    for order in permutations(reads):
        b = Bench(dut)
        await b.reset()
        local = [rid for rid in order if rid != 7]
        for rid in order:
            addr, size, prot = reads[rid]
            s = await b.step(
                local_ready=1,
                ddr_axi_arready=1,
                axi_arvalid=1,
                axi_arid=rid,
                axi_araddr=addr,
                axi_arsize=size,
                axi_arprot=prot,
            )
            assert s["axi_arready"], order
            assert s["ddr_axi_arvalid"] == (rid == 7)
            if rid == 7:
                assert s["ddr_axi_arid"] == rid and s["ddr_axi_araddr"] == 0
            assert s["local_valid"] == (rid == local[0])
            if s["local_valid"]:
                assert s["local_addr"] == addr and not s["local_error"]
        s = await b.step(
            axi_arvalid=0,
            axi_rready=1,
            ddr_axi_rvalid=1,
            ddr_axi_rid=7,
            ddr_axi_rdata=99,
        )
        assert s["ddr_axi_rready"] and s["axi_rvalid"]
        assert s["axi_rid"] == 7 and s["axi_rdata"] == 99
        for rid in local:
            addr, size, prot = reads[rid]
            if rid != local[0]:
                s = await b.step(local_resp_valid=0)
                assert (
                    s["local_valid"] and not s["local_write"] and not s["local_error"]
                )
                assert (s["local_addr"], s["local_size"], s["local_prot"]) == (
                    addr,
                    size,
                    prot,
                )
            s = await b.step(ddr_axi_rvalid=0, local_resp_valid=1, local_resp_rdata=rid)
            assert s["local_resp_ready"] and s["axi_rvalid"]
            assert s["axi_rid"] == rid and s["axi_rdata"] == rid << (8 * (addr % 64))
        assert b.local_count == 3


@cocotb.test()
async def same_id_reads_stay_ordered_through_stalls_and_reset(dut: Any) -> None:
    """Stall the head, fill the tail and hold R before allowing the next read."""
    b = Bench(dut)
    await b.reset()
    for addr in (0x1000, 0x1008):
        await b.address("ar", 32, addr, 3)
    s = await b.step(local_ready=1)
    # The input buffer is empty even when the two local slots are full.
    assert s["axi_arready"] and s["local_addr"] == 0x1000
    s = await b.step(local_resp_valid=1, local_resp_rdata=1)
    assert s["local_resp_ready"]
    for ready in (0, 0, 1):
        s = await b.step(local_resp_valid=0, axi_rready=ready)
        assert not s["local_valid"]
        assert s["axi_rvalid"] and s["axi_rid"] == 32 and s["axi_rdata"] == 1
    # Replace the single remaining head on the edge that launches it.
    s = await b.step(axi_arvalid=1, axi_araddr=0x1010)
    assert s["axi_arready"] and s["local_valid"] and s["local_addr"] == 0x1008
    s = await b.step(axi_arvalid=0, local_resp_valid=1, local_resp_rdata=2)
    assert s["axi_rvalid"] and s["axi_rid"] == 32 and s["axi_rdata"] == 2 << 64
    s = await b.step(
        local_resp_valid=0, local_ready=0, axi_arvalid=1, axi_araddr=0x1018
    )
    assert s["axi_arready"] and s["local_valid"] and s["local_addr"] == 0x1010
    # Fill the input buffer too. A further read must wait.
    s = await b.step(axi_araddr=0x1020)
    assert s["axi_arready"] and s["local_addr"] == 0x1010
    s = await b.step(axi_arvalid=0)
    assert not s["axi_arready"] and s["local_addr"] == 0x1010
    await b.step(axi_rst=1)
    s = await b.step(axi_rst=0, local_ready=1)
    assert not s["axi_arready"] and not s["local_valid"] and not s["axi_rvalid"]
    s = await b.step()
    assert s["axi_arready"] and not s["local_valid"] and not s["axi_rvalid"]


@cocotb.test()
async def unsupported_ddr_id_is_rejected_without_alias(dut: Any) -> None:
    """Check unsupported ddr id is rejected without alias."""
    b = Bench(dut)
    await b.reset()
    await b.address("ar", 35, 0x80001000, 6)
    s = await b.step(local_ready=1, ddr_axi_arready=1)
    assert not s["ddr_axi_arvalid"] and s["local_error"]
    await b.step(local_ready=0, local_resp_valid=1, local_resp_status=3)
    s = await b.step(local_resp_valid=0, axi_rready=1)
    assert s["axi_rvalid"] and s["axi_rid"] == 35 and s["axi_rresp"] == 3


@cocotb.test()
async def concurrent_local_channels_keep_every_request_and_response(dut: Any) -> None:
    """Mix independent address/data arrivals, response errors, and backpressure."""
    rng = random.Random(0xA41B84)
    b = Bench(dut)
    await b.reset()
    count = 32
    reads = []
    writes = []
    for index in range(count):
        size = 5 if index % 5 == 0 else index % 4
        offset = 32 if size == 5 else ((7 - index % 8) * 8)
        address = 0x1000 + 64 * index + offset
        data = rng.getrandbits(256 if size == 5 else 64)
        reads.append((address, size, data, (0, 2, 3)[index % 3]))
        size = index % 4
        address = 0x5000 + 64 * index + (64 - (1 << size))
        data = 0x90ABCDEF12345678 ^ index
        strobes = ((1 << (1 << size)) - 1) << (address & 63)
        writes.append((address, size, data, strobes, (3, 0, 2)[index % 3]))
    read_index = {row[0]: index for index, row in enumerate(reads)}
    write_index = {row[0]: index for index, row in enumerate(writes)}
    aw = ar = w = completed_r = completed_b = 0
    aw_active = ar_active = w_active = False
    pending: tuple[int, int, int] | None = None
    seen = set()
    for cycle in range(5000):
        aw_active = aw < count and (aw_active or rng.random() < 0.7)
        ar_active = ar < count and (ar_active or rng.random() < 0.7)
        w_active = w < count and (w_active or rng.random() < 0.7)
        rready, bready, local_ready = (int(rng.random() < 0.6) for _ in range(3))
        response = pending is not None and pending[0] <= cycle
        drive = dict(
            axi_awvalid=int(aw_active),
            axi_arvalid=int(ar_active),
            axi_wvalid=int(w_active),
            axi_rready=rready,
            axi_bready=bready,
            local_ready=local_ready,
            local_resp_valid=int(response),
            local_resp_rdata=pending[1] if pending is not None else 0,
            local_resp_status=pending[2] if pending is not None else 0,
        )
        if aw_active:
            drive.update(
                axi_awid=32 + aw % 4,
                axi_awaddr=writes[aw][0],
                axi_awsize=writes[aw][1],
                axi_awprot=3,
            )
        if ar_active:
            drive.update(
                axi_arid=40 + ar % 4,
                axi_araddr=reads[ar][0],
                axi_arsize=reads[ar][1],
                axi_arprot=7 if reads[ar][1] == 5 else 3,
            )
        if w_active:
            data = sum(writes[w][2] << (64 * lane) for lane in range(8))
            drive.update(axi_wdata=data, axi_wstrb=writes[w][3])
        sample = await b.step(**drive)
        if aw_active and sample["axi_awready"]:
            aw += 1
            aw_active = False
        if ar_active and sample["axi_arready"]:
            ar += 1
            ar_active = False
        if w_active and sample["axi_wready"]:
            w += 1
            w_active = False
        if response and sample["local_resp_ready"]:
            pending = None
        if sample["local_valid"] and local_ready:
            key = (sample["local_write"], sample["local_addr"])
            assert key not in seen
            seen.add(key)
            assert not sample["local_error"]
            assert pending is None
            if sample["local_write"]:
                row = writes[write_index[sample["local_addr"]]]
                address, size, data, strobes, status = row
                assert sample["local_wdata"] == data
                assert sample["local_wstrb"] == strobes >> (address & 56)
                assert sample["local_size"] == size
                pending = (cycle + rng.randrange(1, 9), 0, status)
            else:
                address, size, data, status = reads[read_index[sample["local_addr"]]]
                assert sample["local_size"] == size
                pending = (cycle + rng.randrange(1, 9), data, status)
        if sample["axi_rvalid"] and rready:
            address, _, data, status = reads[completed_r]
            assert sample["axi_rid"] == 40 + completed_r % 4
            assert sample["axi_rdata"] == data << ((address & 56) * 8)
            assert sample["axi_rresp"] == status and sample["axi_rlast"]
            completed_r += 1
        if sample["axi_bvalid"] and bready:
            assert sample["axi_bid"] == 32 + completed_b % 4
            assert sample["axi_bresp"] == writes[completed_b][4]
            completed_b += 1
        if completed_r == completed_b == count:
            break
    assert aw == ar == w == completed_r == completed_b == count
    assert b.local_count == 2 * count


@cocotb.test()
async def data_first_and_stalled_ddr_read(dut: Any) -> None:
    """Capture W before AW and keep the DDR AR stable across a local write."""
    b = Bench(dut)
    await b.reset()
    s = await b.step(
        axi_arvalid=1,
        axi_araddr=0x80001000,
        axi_arid=15,
        axi_arsize=6,
        axi_wvalid=1,
        axi_wdata=0x1234 << 64,
        axi_wstrb=3 << 8,
    )
    assert s["axi_arready"] and s["ddr_axi_arvalid"]
    assert s["axi_wready"] and not s["local_valid"]
    s = await b.step(
        axi_arvalid=0,
        axi_araddr=0,
        axi_arid=0,
        axi_arsize=0,
        axi_wvalid=0,
        axi_wdata=0,
        axi_wstrb=0,
        local_ready=1,
        axi_awvalid=1,
        axi_awaddr=0x1008,
        axi_awsize=1,
        axi_awuser=1,
    )
    assert not s["axi_arready"] and not s["axi_wready"]
    assert s["axi_awready"] and s["local_valid"] and s["local_write"]
    assert s["local_wdata"] == 0x1234 and s["local_wstrb"] == 3 and s["local_user"]
    s = await b.step(axi_awvalid=0, local_resp_valid=1, axi_bready=1, ddr_axi_arready=1)
    assert s["axi_bvalid"] and s["ddr_axi_arvalid"]
    assert s["ddr_axi_araddr"] == 0x1000 and s["ddr_axi_arid"] == 15
    for n in range(8):
        s = await b.step(
            local_resp_valid=0,
            axi_arvalid=1,
            axi_arid=n,
            axi_arsize=6,
            axi_araddr=0x80002000 + 64 * n,
        )
        assert s["axi_arready"] and s["ddr_axi_arvalid"]
        assert s["ddr_axi_arid"] == n and s["ddr_axi_araddr"] == 0x2000 + 64 * n
    assert b.local_count == 1


@cocotb.test()
async def next_w_during_stalled_ddr_aw(dut: Any) -> None:
    """Hold the second W until the first write's late DDR AW transfers."""
    b = Bench(dut)
    await b.reset()
    s = await b.step(
        axi_awvalid=1,
        axi_awaddr=0x80001000,
        axi_awsize=6,
        axi_awid=7,
        axi_wvalid=1,
        axi_wdata=0xAA,
        axi_wstrb=1,
    )
    assert s["axi_awready"] and s["axi_wready"]
    s = await b.step(
        axi_awvalid=0,
        axi_wdata=0xBB,
        ddr_axi_wready=1,
    )
    assert s["ddr_axi_awvalid"] and s["ddr_axi_wvalid"]
    assert s["ddr_axi_wdata"] == 0xAA and not s["axi_wready"]
    s = await b.step()
    assert s["axi_wready"] and not s["ddr_axi_wvalid"]
    s = await b.step(axi_wvalid=0, axi_wdata=0, ddr_axi_awready=1)
    assert s["ddr_axi_awvalid"] and not s["ddr_axi_wvalid"]
    s = await b.step(
        axi_awvalid=1,
        axi_awaddr=0x1000,
        axi_awsize=0,
        axi_awid=33,
        local_ready=1,
    )
    assert s["axi_awready"] and s["local_valid"] and s["local_write"]
    assert s["local_wdata"] == 0xBB and s["local_wstrb"] == 1
    assert not s["local_error"] and not s["ddr_axi_wvalid"]
    s = await b.step(axi_awvalid=0, local_resp_valid=1, axi_bready=1)
    assert s["axi_bvalid"] and s["axi_bid"] == 33 and b.local_count == 1


def _check_tagged(dut: Any) -> None:
    """Check that the build has the capability window and tagged DDR lines."""
    assert int(dut.RVY.value) == 1 and int(dut.LOCAL_CAP_BYTES.value) != 0


_BEAT = int.from_bytes(bytes(range(64)), "little")
_NEXT_BEAT = _BEAT ^ ((1 << 512) - 1)


@cocotb.test(skip=not TAGS)
@cocotb.parametrize(granule=range(4), tag=[0, 1])
async def held_capability_write_keeps_its_beat(
    dut: Any, granule: int, tag: int
) -> None:
    """Hold a capability write's W beat while the raw W channel offers another.

    The write's two dwords, all sixteen strobes and its tag are the held
    beat's. The next beat, a byte write with the opposite tag, follows it.
    """
    _check_tagged(dut)
    b = Bench(dut)
    await b.reset()
    address = 0x1000 + 16 * granule
    users = tag << granule
    # W comes first and waits in the skid for its address.
    s = await b.step(
        axi_wvalid=1,
        axi_wdata=_BEAT,
        axi_wstrb=0xFFFF << (16 * granule),
        axi_wuser=users,
    )
    assert s["axi_wready"] and not s["local_valid"]
    s = await b.step(
        axi_wdata=_NEXT_BEAT,
        axi_wstrb=1 << (16 * granule),
        axi_wuser=users ^ 15,
        axi_awvalid=1,
        axi_awid=32,
        axi_awaddr=address,
        axi_awsize=4,
    )
    assert s["axi_awready"]
    for ready in (0, 0, 1):
        s = await b.step(axi_awvalid=0, local_ready=ready)
        assert not s["axi_wready"]
        assert s["local_valid"] and s["local_write"] and not s["local_error"]
        assert (s["local_addr"], s["local_size"]) == (address, 4)
        held = _BEAT >> (128 * granule) & ((1 << 128) - 1)
        assert s["local_wdata_hi"] << 64 | s["local_wdata"] == held
        assert s["local_wstrb_hi"] << 8 | s["local_wstrb"] == 0xFFFF
        assert s["local_wtag"] == tag
    # The next beat enters the skid and goes with its own address.
    await b.step(local_ready=0, local_resp_valid=1, axi_bready=1)
    await b.step(local_resp_valid=0, axi_wvalid=0, axi_wdata=0, axi_wstrb=0)
    s = await b.step(axi_awvalid=1, axi_awsize=0, axi_wuser=0, local_ready=1)
    assert s["local_valid"] and s["local_write"] and not s["local_error"]
    assert s["local_wdata"] == _NEXT_BEAT >> (128 * granule) & ((1 << 64) - 1)
    assert (s["local_wstrb"], s["local_wstrb_hi"]) == (1, 0)
    assert b.local_count == 2


@cocotb.test(skip=not TAGS)
async def held_ddr_line_keeps_its_tags(dut: Any) -> None:
    """Hold a DDR line's W beat while the raw W channel offers the next line."""
    _check_tagged(dut)
    b = Bench(dut)
    await b.reset()
    full = (1 << 64) - 1
    for tags in range(16):
        s = await b.step(
            axi_awvalid=1,
            axi_awid=7,
            axi_awaddr=0x80001000,
            axi_awsize=6,
            axi_wvalid=1,
            axi_wdata=_BEAT,
            axi_wstrb=full,
            axi_wuser=tags,
            ddr_axi_awready=0,
            ddr_axi_wready=0,
        )
        assert s["axi_awready"] and s["axi_wready"]
        for ready in (0, 0, 1):
            s = await b.step(
                axi_awvalid=0,
                axi_wdata=_NEXT_BEAT,
                axi_wuser=tags ^ 15,
                ddr_axi_wready=ready,
            )
            assert s["ddr_axi_wvalid"] and not s["axi_wready"]
            assert s["ddr_axi_wdata"] == _BEAT and s["ddr_axi_wuser"] == tags
        # The next line is taken now, and its tags go with its own address.
        s = await b.step(ddr_axi_awready=1, ddr_axi_wready=0)
        assert s["axi_wready"] and s["ddr_axi_awvalid"] and not s["ddr_axi_wvalid"]
        await b.step(
            axi_awvalid=1, axi_wvalid=0, axi_wdata=0, axi_wuser=0, ddr_axi_awready=0
        )
        s = await b.step(axi_awvalid=0, ddr_axi_awready=1, ddr_axi_wready=1)
        assert s["ddr_axi_wvalid"] and s["ddr_axi_wdata"] == _NEXT_BEAT
        assert s["ddr_axi_wuser"] == tags ^ 15
