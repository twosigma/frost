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

"""Exercise the CPU's AXI port using only its external handshakes."""

import os
from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.axi.axi_models import bus_rng
from config import RVY

# The capability tag clear of a reset epoch (cpu_axi_master TAG_CLEAR=1).
TAG_CLEAR = os.environ.get("FROST_AXI_MASTER_TAG_CLEAR") == "1"


ADDRESS_FIELDS = (
    "id",
    "addr",
    "len",
    "size",
    "burst",
    "lock",
    "cache",
    "prot",
    "qos",
    "region",
    "user",
)
CHANNEL_FIELDS = {
    "ar": ADDRESS_FIELDS,
    "aw": ADDRESS_FIELDS,
    "w": ("data", "strb", "last", "user"),
}


class Bench:
    """Clock explicitly so every observation names the accepting edge."""

    def __init__(self, dut: Any) -> None:
        """Initialize the interface and scoreboard."""
        self.dut = dut
        self.held: dict[str, tuple[int, ...]] = {}

        self.issue: dict[str, tuple[int, ...]] = {}
        self.live: set[int] = set()
        self.stale: set[int] = set()
        self.aw_ids: tuple[int, int] | None = None
        self.have_w = False
        # Key by the original request. Only a matched address handshake
        # supplies a bus ID for an ordinary response.
        self.eligible: dict[tuple[bool, int], int] = {}
        self.buffer: dict[bool, tuple[int, int, int]] = {}
        self.prefer_write = False
        self.selected: bool | None = None
        # The tag clear handshake: no request is taken until it completes,
        # except those that drain the old epoch.
        self.tags_cleared = not TAG_CLEAR
        self.tag_clear_req = False

    def _request(self) -> None:
        d = self.dut
        ident = int(d.i_req_id.value)
        assert ident not in self.live
        self.live.add(ident)
        write = bool(d.i_req_write.value)
        ch = "aw" if write else "ar"
        assert ch not in self.issue
        self.issue[ch] = (
            ident,
            int(d.i_req_addr.value),
            0,
            int(d.i_req_size.value),
            1,
            0,
            int(d.i_req_cache.value),
            int(d.i_req_prot.value),
            0,
            0,
            0,
        )
        if write:
            assert "w" not in self.issue and self.aw_ids is None and not self.have_w
            # RVY: WUSER carries the tags of a cache request's line.
            tags = int(d.i_req_wctag.value) if RVY and ident < 32 else 0
            self.issue["w"] = (
                int(d.i_req_wdata.value),
                int(d.i_req_wstrb.value),
                1,
                tags,
            )

    def _publish(self, result: dict[str, int]) -> None:
        # Alternate on consumption. A held winner keeps the port even if
        # the other direction arrives under backpressure.
        assert result["resp_valid"] == bool(self.buffer)
        if not self.buffer:
            assert not result["read_resp_valid"]
            return
        if self.selected is None:
            self.selected = (
                self.prefer_write if len(self.buffer) == 2 else next(iter(self.buffer))
            )
        write = self.selected
        ident, data, status = self.buffer[write]
        assert result["resp_write"] == write and result["read_resp_valid"] == (
            not write
        )
        assert (result["resp_id"], result["resp_status"]) == (ident, status)
        if not write:
            assert result["resp_rdata"] == data
            assert (
                result["read_resp_id"],
                result["read_resp_rdata"],
                result["read_resp_status"],
            ) == (ident, data, status)
        if int(self.dut.i_resp_ready.value):
            del self.buffer[write]
            self.live.remove(ident)
            self.prefer_write = not write
            self.selected = None

    def _responses(self, result: dict[str, int], inject_unowned_r: bool) -> None:
        d = self.dut
        cpu_reset = bool(d.i_rst.value)
        fabric_reset = bool(d.i_axi_rst.value)
        req_id = int(d.i_req_id.value)
        issue_channels = ("aw", "w") if int(d.i_req_write.value) else ("ar",)
        # Check readiness before this edge releases IDs or issue slots.
        # Live IDs include stale fabric transactions and buffered replies.
        expected_ready = (
            not (cpu_reset or fabric_reset)
            and req_id not in self.live
            and (not self.stale or bool(d.i_req_drain.value))
            and all(channel not in self.issue for channel in issue_channels)
            and (self.tags_cleared or bool(self.stale))
        )
        assert result["req_ready"] == expected_ready, (req_id, self.live, self.stale)
        if TAG_CLEAR:
            done = bool(d.i_tag_clear_done.value)
            if not (cpu_reset or fabric_reset):
                assert int(d.o_tag_clear_req.value) == self.tag_clear_req
            if cpu_reset or fabric_reset:
                self.tags_cleared = self.tag_clear_req = False
            elif not self.tags_cleared and not self.tag_clear_req:
                # Asked for only with nothing owed from before the reset,
                # and with the previous handshake's done low.
                self.tag_clear_req = not self.stale and not done
            elif not self.tags_cleared and done:
                self.tags_cleared, self.tag_clear_req = True, False
        if fabric_reset:
            # The response flops clear on this edge. Their old values can
            # predate this bench, including at randomized power-up.
            self.live.clear()
            self.stale.clear()
            self.issue.clear()
            self.aw_ids = None
            self.have_w = False
            self.eligible.clear()
            self.buffer.clear()
            self.selected = None
            self.prefer_write = False
            return
        # Check idle before retiring a visible response, even on CPU-only reset.
        assert result["idle"] == (not self.live)
        self._publish(result)
        if not cpu_reset:
            expected_capture = (
                int(d.i_axi_rvalid.value)
                and result["axi_rready"]
                and (False, int(d.i_axi_rid.value)) in self.eligible
                and int(d.i_axi_rid.value) not in self.stale
            )
            assert result["read_resp_capture"] == expected_capture
        if cpu_reset:
            for ident, _, _ in self.buffer.values():
                self.live.remove(ident)
            self.buffer.clear()
            self.stale = self.live.copy()
            self.selected = None
            self.prefer_write = False
        for ch, write in (("b", True), ("r", False)):
            if not int(getattr(d, f"i_axi_{ch}valid").value):
                continue
            ident = int(getattr(d, f"i_axi_{ch}id").value)
            key = (write, ident)
            if not write and inject_unowned_r:
                assert key not in self.eligible
                continue
            assert key in self.eligible, f"premature or unexpected {ch} ID {ident}"
            if result[f"axi_{ch}ready"]:
                del self.eligible[key]
                if ident in self.stale:
                    self.stale.remove(ident)
                    self.live.remove(ident)
                else:
                    assert write not in self.buffer
                    self.buffer[write] = (
                        ident,
                        0 if write else int(d.i_axi_rdata.value),
                        int(getattr(d, f"i_axi_{ch}resp").value),
                    )

    async def step(
        self, *, inject_unowned_r: bool = False, **inputs: int
    ) -> dict[str, int]:
        """Apply inputs, check VALID stability, and take one rising edge."""
        self.dut.i_clk.value = 0
        # An ID in a directed stimulus selects a client transaction. Drive
        # the ID recorded on the bus, including for split-channel writes.
        for ch, write in (("b", True), ("r", False)):
            key = f"axi_{ch}id"
            if (
                key in inputs
                and not inputs.get("axi_rst")
                and (write or not inject_unowned_r)
            ):
                inputs[key] = self.eligible[write, inputs[key]]
        for name, value in inputs.items():
            getattr(self.dut, "i_" + name).value = value
        await Timer(5, unit="ns")
        names = [
            "req_ready",
            "resp_valid",
            "resp_write",
            "resp_id",
            "resp_rdata",
            "resp_status",
            "read_resp_valid",
            "read_resp_id",
            "read_resp_rdata",
            "read_resp_status",
            "read_resp_capture",
            "idle",
            "axi_bready",
            "axi_rready",
        ]
        if RVY:
            names.append("resp_ctag")
        for channel, fields in CHANNEL_FIELDS.items():
            names += ["axi_" + channel + field for field in ("valid", *fields)]
        result = {name: int(getattr(self.dut, "o_" + name).value) for name in names}
        fabric_reset = int(self.dut.i_axi_rst.value)
        cpu_reset = int(self.dut.i_rst.value)
        self._responses(result, inject_unowned_r)
        for channel, fields in CHANNEL_FIELDS.items():
            valid = result["axi_" + channel + "valid"]
            payload = tuple(result["axi_" + channel + f] for f in fields)
            if not fabric_reset and channel in self.held:
                assert valid and payload == self.held[channel], channel
            self.held.pop(channel, None)
            assert valid == (channel in self.issue), (channel, self.issue)
            if not valid:
                continue
            expected = self.issue[channel]
            assert payload == expected, (channel, payload, expected)
            if not int(getattr(self.dut, f"i_axi_{channel}ready").value):
                self.held[channel] = payload
                continue
            del self.issue[channel]
            if channel == "ar":
                self.eligible[False, expected[0]] = payload[0]
            elif channel == "aw":
                self.aw_ids = expected[0], payload[0]
            else:
                self.have_w = True
        if self.aw_ids is not None and self.have_w:
            owner, bid = self.aw_ids
            self.eligible[True, owner] = bid
            self.aw_ids = None
            self.have_w = False
        if int(self.dut.i_req_valid.value) and result["req_ready"]:
            assert not cpu_reset and not fabric_reset
            self._request()
        payload = tuple(result["resp_" + n] for n in ("write", "id", "rdata", "status"))
        if not cpu_reset and not fabric_reset and "resp" in self.held:
            assert result["resp_valid"] and payload == self.held["resp"]
        if (
            result["resp_valid"]
            and not int(self.dut.i_resp_ready.value)
            and not cpu_reset
            and not fabric_reset
        ):
            self.held["resp"] = payload
        else:
            self.held.pop("resp", None)
        self.dut.i_clk.value = 1
        await Timer(5, unit="ns")
        return result

    async def reset(self) -> None:
        """Reset both sides of the connection for a new independent test."""
        await self.step(
            rst=1,
            axi_rst=1,
            req_valid=0,
            req_drain=0,
            req_write=0,
            req_addr=0,
            req_size=0,
            req_cache=0,
            req_prot=0,
            req_wdata=0,
            req_wstrb=0,
            req_id=0,
            resp_ready=1,
            axi_awready=0,
            axi_wready=0,
            axi_arready=0,
            axi_bvalid=0,
            axi_bid=0,
            axi_bresp=0,
            axi_buser=0,
            axi_rvalid=0,
            axi_rid=0,
            axi_rdata=0,
            axi_rresp=0,
            axi_rlast=1,
            axi_ruser=0,
            tag_clear_done=0,
        )
        await self.step()
        await self.step(rst=0, axi_rst=0)

    async def clear_tags(self) -> None:
        """Answer the tag clear of a new reset epoch, where the build has one."""
        if not TAG_CLEAR:
            return
        while not int(self.dut.o_tag_clear_req.value):
            await self.step()
        await self.step(tag_clear_done=1)
        await self.step()
        await self.step(tag_clear_done=0)

    async def request(
        self,
        ident: int,
        addr: int,
        size: int,
        *,
        write: bool = False,
        drain: bool = False,
        cache: int = 0,
        prot: int = 3,
        data: int = 0,
        strb: int = 0,
    ) -> None:
        """Check that the client keeps the request until the master accepts it."""
        for _ in range(80):
            s = await self.step(
                req_valid=1,
                req_drain=int(drain),
                req_id=ident,
                req_addr=addr,
                req_size=size,
                req_write=int(write),
                req_cache=cache,
                req_prot=prot,
                req_wdata=data,
                req_wstrb=strb,
            )
            if s["req_ready"]:
                self.dut.i_req_valid.value = 0
                return
        raise AssertionError("request did not become ready")

    async def read_response(self, ident: int, data: int, status: int = 0) -> None:
        """Present R until its handshake, independently of client READY."""
        for _ in range(80):
            s = await self.step(
                axi_rvalid=1, axi_rid=ident, axi_rdata=data, axi_rresp=status
            )
            if s["axi_rready"]:
                self.dut.i_axi_rvalid.value = 0
                return
        raise AssertionError("R did not become ready")

    async def write_response(self, ident: int, status: int = 0) -> None:
        """Present B until its handshake, independently of client READY."""
        for _ in range(80):
            s = await self.step(axi_bvalid=1, axi_bid=ident, axi_bresp=status)
            if s["axi_bready"]:
                self.dut.i_axi_bvalid.value = 0
                return
        raise AssertionError("B did not become ready")


@cocotb.test()
async def sizes_attributes_addresses_and_byte_lanes(dut: Any) -> None:
    """Byte through line accesses retain their addresses, sizes, and attributes."""
    b = Bench(dut)
    await b.reset()
    for size in range(7):
        # Use the same ID for device and normal-memory transactions. Attributes
        # must come from the request, never from an ID partition.
        for cache in (0, 2, 15):
            offset = (64 - (1 << size)) & 63
            addr = 0x12_4000_0080 + offset
            strb = ((1 << (1 << size)) - 1) << offset
            data = int.from_bytes(bytes(range(64)), "little")
            await b.request(
                7, addr, size, write=True, cache=cache, data=data, strb=strb
            )
            for _ in range(3):
                s = await b.step()
                assert s["axi_awvalid"] and s["axi_wvalid"]
                assert (s["axi_awaddr"], s["axi_awsize"], s["axi_awcache"]) == (
                    addr,
                    size,
                    cache,
                )
                assert s["axi_wstrb"] == strb and s["axi_wdata"] == data
                assert s["axi_awlen"] == 0 and s["axi_awburst"] == 1
                assert s["axi_awprot"] == 3 and s["axi_wlast"] == 1
                assert s["axi_awlock"] == s["axi_awuser"] == s["axi_wuser"] == 0
            await b.step(axi_wready=1)
            s = await b.step(axi_wready=0, axi_awready=1)
            assert s["axi_awvalid"] and not s["axi_wvalid"]
            await b.step(axi_awready=0)
            await b.write_response(7)
            s = await b.step()
            assert s["resp_valid"] and s["resp_write"] and s["resp_id"] == 7
            await b.request(7, addr, size, cache=cache, prot=6)
            s = await b.step(axi_arready=1)
            assert s["axi_arvalid"] and s["axi_arid"] == 7 and s["axi_arburst"] == 1
            assert (s["axi_araddr"], s["axi_arsize"], s["axi_arcache"]) == (
                addr,
                size,
                cache,
            )
            assert s["axi_arprot"] == 6 and s["axi_arlen"] == 0
            assert s["axi_arlock"] == s["axi_aruser"] == 0
            await b.step(axi_arready=0)
            await b.read_response(7, data)
            s = await b.step()
            assert s["resp_valid"] and not s["resp_write"]
            assert s["resp_id"] == 7 and s["resp_rdata"] == data
    assert (await b.step())["idle"]


@cocotb.test()
async def errors_out_of_order_and_response_backpressure(dut: Any) -> None:
    """RRESP/BRESP and IDs survive arbitrary completion order and a blocked CPU."""
    b = Bench(dut)
    await b.reset()
    await b.step(axi_arready=1, axi_awready=1, axi_wready=1, resp_ready=0)
    for ident in range(12):
        await b.request(
            ident,
            0x8000_0000 + 64 * ident,
            6,
            write=bool(ident & 1),
            cache=15,
            strb=(1 << 64) - 1,
        )
    await b.step()
    order = list(range(12))
    bus_rng(82).shuffle(order)
    for ident in order:
        status = (0, 2, 3)[ident % 3]
        if ident & 1:
            await b.write_response(ident, status)
        else:
            await b.read_response(ident, 0xA000 + ident, status)
        for _ in range(4):
            s = await b.step(req_id=ident, req_valid=1)
            assert not s["req_ready"], (
                "ID reused before the client consumed its response"
            )
            assert (
                s["resp_valid"] and s["resp_id"] == ident and s["resp_status"] == status
            )
        s = await b.step(req_valid=0, resp_ready=1)
        assert s["resp_write"] == (ident & 1)
        if not (ident & 1):
            assert s["resp_rdata"] == 0xA000 + ident
        await b.step(resp_ready=0)
    assert (await b.step())["idle"]


@cocotb.test()
async def blocked_response_does_not_switch_channels(dut: Any) -> None:
    """Check that a later B cannot replace a stalled R, or a later R a stalled B."""
    for first_write in (False, True):
        b = Bench(dut)
        await b.reset()
        await b.step(axi_arready=1, axi_awready=1, axi_wready=1, resp_ready=0)
        await b.request(1, 0x1000, 3)
        await b.request(2, 0x1008, 3, write=True, strb=0xFF00)
        await b.step()
        if first_write:
            await b.write_response(2, 3)
        else:
            await b.read_response(1, 0x1234, 2)
        await b.step()
        if first_write:
            await b.read_response(1, 0x1234, 2)
        else:
            await b.write_response(2, 3)
        for _ in range(5):
            s = await b.step()
            assert s["resp_id"] == (2 if first_write else 1)
        first = await b.step(resp_ready=1)
        second = await b.step()
        assert {first["resp_id"], second["resp_id"]} == {1, 2}
        assert first["resp_valid"] and second["resp_valid"]
        assert (await b.step())["idle"]


@cocotb.test()
async def cpu_reset_preserves_beats_and_drains_old_epoch(dut: Any) -> None:
    """Check that a reset between AW and W does not withdraw the remaining write beat."""
    b = Bench(dut)
    await b.reset()
    await b.request(4, 0x4000_0004, 2, write=True, data=0x55 << 32, strb=0xF0)
    await b.step(axi_awready=1)
    await b.step(axi_awready=0, rst=1)
    for _ in range(3):
        s = await b.step()
        assert s["axi_wvalid"] and not s["axi_awvalid"]
        assert not s["req_ready"] and not s["resp_valid"]
    await b.step(rst=0, req_id=4, req_valid=1)
    await b.step(axi_wready=1)
    for _ in range(4):
        assert not (await b.step())["req_ready"]
    await b.write_response(4, 2)
    s = await b.step(req_valid=0)
    assert not s["resp_valid"], "pre-reset completion reached the restarted CPU"
    assert s["req_ready"] and s["idle"]


@cocotb.test()
async def drain_cannot_reuse_a_stale_id(dut: Any) -> None:
    """Only marked requests on free IDs can run during a CPU reset drain."""
    b = Bench(dut)
    await b.reset()
    await b.request(5, 0x80000000, 6)
    await b.step(axi_arready=1)
    await b.step(rst=1)
    assert not (await b.step(rst=0, req_id=6))["req_ready"]
    assert not (await b.step(req_drain=1, req_id=5, axi_arready=0))["req_ready"]
    await b.request(6, 0x80000040, 6, drain=True)

    # Hold a second marked read on a free ID until the pending AR clears.
    assert b.stale == {5} and 7 not in b.live
    s = await b.step(req_valid=1, req_drain=1, req_id=7, req_addr=0x80000080)
    assert s["axi_arvalid"] and s["axi_arid"] == 6
    assert not s["req_ready"]
    assert not (await b.step(axi_arready=1))["req_ready"]
    assert (await b.step())["req_ready"]
    s = await b.step(req_valid=0, req_id=6)
    assert s["axi_arvalid"] and s["axi_arid"] == 7

    assert not (await b.step())["req_ready"]
    await b.read_response(6, 0xCAFE)
    s = await b.step()
    assert s["resp_valid"] and s["resp_id"] == 6 and s["resp_rdata"] == 0xCAFE
    assert not s["idle"] and not s["req_ready"]
    await b.read_response(7, 0xFACE)
    s = await b.step()
    assert s["resp_valid"] and s["resp_id"] == 7 and s["resp_rdata"] == 0xFACE
    assert not (await b.step(req_drain=0, req_id=5))["req_ready"]
    await b.read_response(5, 0xBAD)
    s = await b.step()
    assert s["idle"] and s["req_ready"] and not s["resp_valid"]


@cocotb.test()
async def marked_drain_writes_wait_for_aw_and_w(dut: Any) -> None:
    """Check each write issue slot and retire marked writes during reset drain."""
    for aw_first in (False, True):
        b = Bench(dut)
        await b.reset()
        await b.request(5, 0x80000000, 6)
        await b.step(axi_arready=1)
        await b.step(rst=1)
        await b.step(rst=0)
        await b.request(6, 0x1000, 3, write=True, drain=True, data=0x1234, strb=0xFF)

        # Either outstanding channel alone must block a marked write on ID 7.
        assert b.stale == {5} and 7 not in b.live
        s = await b.step(
            req_valid=1,
            req_drain=1,
            req_id=7,
            req_addr=0x2000,
            req_wdata=0x5678,
            axi_awready=int(aw_first),
            axi_wready=int(not aw_first),
        )
        assert not s["req_ready"] and s["axi_awvalid"] and s["axi_wvalid"]
        s = await b.step()
        assert (s["axi_awvalid"], s["axi_wvalid"]) == (not aw_first, aw_first)
        assert not s["req_ready"]
        assert not (await b.step(axi_awready=1, axi_wready=1))["req_ready"]
        assert (await b.step())["req_ready"]
        s = await b.step(req_valid=0)
        assert s["axi_awvalid"] and s["axi_awid"] == 7 and s["axi_wvalid"]

        # Each B releases its ID on CPU retirement while the stale R is pending.
        for ident, status in ((6, 2), (7, 0)):
            await b.write_response(ident, status)
            s = await b.step(req_id=ident)
            assert s["resp_valid"] and s["resp_write"]
            assert (s["resp_id"], s["resp_status"]) == (ident, status)
            assert not s["req_ready"] and not s["idle"]
            s = await b.step()
            assert s["req_ready"] and not s["idle"] and not s["resp_valid"]

        assert not (await b.step(req_drain=0))["req_ready"]
        await b.read_response(5, 0xBAD)
        s = await b.step()
        assert s["idle"] and s["req_ready"] and not s["resp_valid"]


@cocotb.test()
async def reset_discards_buffered_response_without_waiting_twice(dut: Any) -> None:
    """Drop buffered replies on CPU reset and when a new bench resets the fabric."""
    b = Bench(dut)
    await b.reset()
    await b.step(axi_arready=1, resp_ready=0)
    await b.request(3, 0x1000, 3)
    await b.step()
    await b.read_response(3, 0x99)
    assert (await b.step())["resp_valid"]
    await b.step(rst=1)
    await b.step(rst=0)
    s = await b.step()
    assert s["idle"] and s["req_ready"] and not s["resp_valid"]

    # Leave another reply stalled, as an interrupted test might.
    await b.request(3, 0x1008, 3)
    await b.step()
    await b.read_response(3, 0xAB)
    assert (await b.step())["resp_valid"]
    await Bench(dut).reset()


@cocotb.test()
async def fabric_reset_withdraws_pending_channels(dut: Any) -> None:
    """Check that a fabric reset cancels both pending channels and ID ownership."""
    b = Bench(dut)
    await b.reset()
    await b.request(8, 0x8000_0040, 6, write=True, cache=15, strb=(1 << 64) - 1)
    await b.request(9, 0x8000_0080, 6, cache=15)
    s = await b.step()
    assert s["axi_arvalid"] and s["axi_awvalid"] and s["axi_wvalid"]
    await b.step(rst=1, axi_rst=1)
    await b.step(rst=0, axi_rst=0)
    s = await b.step()
    assert s["idle"] and s["req_ready"]


@cocotb.test()
async def read_capture_tracks_owned_buffer_updates(dut: Any) -> None:
    """Capture metadata only when an owned R replaces the response buffer."""
    b = Bench(dut)
    await b.reset()
    await b.step(axi_arready=1, resp_ready=0)
    await b.request(34, 0x1000, 3)
    await b.request(35, 0x2000, 3)
    await b.step()
    s = await b.step(axi_rvalid=1, axi_rid=34, axi_rdata=0x1234)
    assert s["axi_rready"] and s["read_resp_capture"]
    s = await b.step(axi_rvalid=0)
    assert s["resp_valid"] and not s["read_resp_capture"]
    for _ in range(3):
        s = await b.step(axi_rvalid=1, axi_rid=35, axi_rdata=0xBAD)
        assert not s["axi_rready"] and not s["read_resp_capture"]
        assert s["read_resp_id"] == 34 and s["read_resp_rdata"] == 0x1234
    s = await b.step(resp_ready=1)
    assert s["axi_rready"] and s["read_resp_capture"]
    s = await b.step(axi_rvalid=0)
    assert s["resp_valid"] and s["read_resp_id"] == 35
    assert s["read_resp_rdata"] == 0xBAD and not s["read_resp_capture"]
    s = await b.step(axi_rvalid=1, axi_rid=36, inject_unowned_r=True)
    assert not s["read_resp_capture"]
    assert (await b.step(axi_rvalid=0))["idle"]
    await b.request(35, 0x2000, 3)
    await b.step()
    # The capture can stay live until the reset edge, which drops the read.
    s = await b.step(rst=1, axi_rvalid=1, axi_rid=35)
    assert s["axi_rready"]
    s = await b.step(rst=0, axi_rvalid=0)
    assert not s["resp_valid"] and not s["read_resp_capture"]


@cocotb.test()
async def read_capture_waits_while_b_publication_blocks_r(dut: Any) -> None:
    """Keep an owned incoming R behind the buffered R during B publication."""
    b = Bench(dut)
    await b.reset()
    await b.step(axi_arready=1, axi_awready=1, axi_wready=1, resp_ready=1)
    for ident in (34, 35, 36):
        await b.request(ident, 0x1000 + ident * 8, 3)
    await b.request(4, 0x2000, 3, write=True)
    await b.step()
    await b.step(axi_rvalid=1, axi_rid=34, axi_rdata=0x1234, axi_bvalid=1, axi_bid=4)
    s = await b.step(axi_rid=35, axi_rdata=0x2345, axi_bvalid=0)
    assert s["resp_valid"] and not s["resp_write"] and s["resp_id"] == 34
    assert s["read_resp_capture"]
    s = await b.step(axi_rid=36, axi_rdata=0x3456)
    assert s["resp_valid"] and s["resp_write"] and s["resp_id"] == 4
    assert not s["axi_rready"] and not s["read_resp_capture"]
    assert s["read_resp_id"] == 35 and s["read_resp_rdata"] == 0x2345
    s = await b.step()
    assert s["resp_valid"] and s["resp_id"] == 35
    assert s["axi_rready"] and s["read_resp_capture"]
    s = await b.step(axi_rvalid=0)
    assert s["resp_valid"] and s["resp_id"] == 36
    assert s["read_resp_rdata"] == 0x3456
    assert (await b.step())["idle"]


if RVY:

    @cocotb.test()
    async def tags_ride_wuser_and_reach_only_an_okay_cache_read(dut: Any) -> None:
        """Carry line tags out on WUSER and back from RUSER, gated by owner and status.

        IDs below 32 are the cache's and carry tags. A write of another ID
        drives WUSER zero whatever its tag input holds. RUSER reaches the
        response only with an OKAY read of a cache ID: an error read, a read
        of another ID and every write response show zero tags.
        """
        b = Bench(dut)
        await b.reset()
        await b.clear_tags()
        full = (1 << 64) - 1
        rng = bus_rng(0x7A65)
        for turn in range(24):
            ident = rng.choice((0, 5, 17, 31, 32, 34, 47, 63))
            tags = rng.randrange(1, 16)
            dut.i_req_wctag.value = tags
            await b.request(
                ident, 0x8000_0000 + 64 * turn, 6, write=True, cache=15, strb=full
            )
            # The tag input changes once the request is taken; WUSER holds.
            dut.i_req_wctag.value = tags ^ 15
            for _ in range(2):
                s = await b.step()
                assert s["axi_wvalid"] and s["axi_awuser"] == 0
                assert s["axi_wuser"] == (tags if ident < 32 else 0), (ident, tags)
            await b.step(axi_awready=1, axi_wready=1)
            await b.step(axi_awready=0, axi_wready=0)
            await b.write_response(ident, rng.choice((0, 0, 2)))
            s = await b.step()
            assert s["resp_valid"] and s["resp_write"] and s["resp_id"] == ident
            assert s["resp_ctag"] == 0
            status = rng.choice((0, 0, 2, 3))
            await b.request(ident, 0x8000_0000 + 64 * turn, 6, cache=15)
            await b.step(axi_arready=1)
            await b.step(axi_arready=0)
            dut.i_axi_ruser.value = tags
            await b.read_response(ident, rng.getrandbits(512), status)
            dut.i_axi_ruser.value = tags ^ 15
            s = await b.step()
            assert s["resp_valid"] and not s["resp_write"] and s["resp_id"] == ident
            assert s["resp_status"] == status
            expected = tags if ident < 32 and status == 0 else 0
            assert s["resp_ctag"] == expected, (ident, status, tags)
        dut.i_axi_ruser.value = 0
        assert (await b.step())["idle"]

    @cocotb.test()
    async def a_stalled_tagged_read_keeps_its_tags(dut: Any) -> None:
        """Hold a tagged read response against backpressure and a later R beat."""
        b = Bench(dut)
        await b.reset()
        await b.clear_tags()
        await b.step(axi_arready=1, resp_ready=0)
        for ident in (3, 4):
            await b.request(ident, 0x8000_0000 + 64 * ident, 6, cache=15)
        await b.step()
        dut.i_axi_ruser.value = 0b1001
        await b.read_response(3, 0x1111)
        dut.i_axi_ruser.value = 0b0110
        for _ in range(4):
            s = await b.step(axi_rvalid=1, axi_rid=4, axi_rdata=0x2222, axi_rresp=0)
            assert s["resp_valid"] and s["resp_id"] == 3
            assert s["resp_ctag"] == 0b1001
            assert not s["axi_rready"]
        s = await b.step(resp_ready=1)
        assert s["resp_id"] == 3 and s["resp_ctag"] == 0b1001
        # The second R beat replaced the first in the buffer on that edge.
        assert s["axi_rready"]
        dut.i_axi_rvalid.value = 0
        s = await b.step()
        assert s["resp_valid"] and s["resp_id"] == 4 and s["resp_rdata"] == 0x2222
        assert s["resp_ctag"] == 0b0110
        await b.step(axi_rvalid=0, axi_ruser=0)
        assert (await b.step())["idle"]


@cocotb.test(skip=not TAG_CLEAR)
async def tag_clear_orders_the_reset_epochs(dut: Any) -> None:
    """After a reset: drain, then the clear request, then the first request."""
    b = Bench(dut)
    await b.reset()

    async def clear(busy: int = 6) -> None:
        """Let the memory side take `busy` cycles, answer, and follow the request down."""
        dut.i_req_write.value = 0
        for _ in range(busy):
            s = await b.step(req_valid=1, req_id=1, req_addr=0x100, req_size=3)
            assert int(dut.o_tag_clear_req.value) and not s["req_ready"]
            assert not s["axi_arvalid"] and not s["axi_awvalid"]
        await b.step(tag_clear_done=1)
        s = await b.step()
        assert not int(dut.o_tag_clear_req.value) and s["req_ready"]
        # That step accepted the waiting read: the first request of the new
        # epoch, which now runs to completion.
        await b.step(tag_clear_done=0, req_valid=0)
        s = await b.step(axi_arready=1)
        assert s["axi_arvalid"] and s["axi_araddr"] == 0x100
        await b.step(axi_arready=0)
        await b.read_response(1, 0x77)
        await b.step()

    # Nothing is owed after the first reset: the request rises at once, and
    # nothing leaves the port until done.
    await clear()

    # A write whose address was taken and whose data and response were not,
    # at a reset: the clear is not asked for until its response has returned.
    await b.request(4, 0x2010, 4, write=True, data=0x55, strb=0xFFFF)
    await b.step(axi_awready=1)
    await b.step(axi_awready=0, rst=1)
    await b.step(rst=0)
    for _ in range(5):
        s = await b.step(req_valid=1, req_id=1, req_addr=0x100, req_size=3)
        assert s["axi_wvalid"] and not int(dut.o_tag_clear_req.value)
        assert not s["req_ready"]
    await b.step(axi_wready=1)
    for _ in range(3):
        s = await b.step(axi_wready=0)
        assert not int(dut.o_tag_clear_req.value) and not s["req_ready"]
    await b.write_response(4)
    await b.step()
    await clear()

    # A read owed from before the reset whose answer waits for a line of the
    # home (an uncached alias of main memory). The home's request is marked as
    # a drain and must run before the clear, which waits for the old read.
    await b.request(32, 0x4000, 3)
    await b.step(axi_arready=1)
    await b.step(axi_arready=0, rst=1)
    await b.step(rst=0)
    for _ in range(3):
        s = await b.step(req_valid=1, req_id=34, req_addr=0x0, req_size=3)
        assert not s["req_ready"] and not int(dut.o_tag_clear_req.value)
    await b.request(6, 0x80000040, 6, drain=True)
    await b.step(req_valid=0, req_drain=0, axi_arready=1)
    await b.step(axi_arready=0)
    await b.read_response(6, 0x1234)
    s = await b.step()
    assert not int(dut.o_tag_clear_req.value)
    await b.read_response(32, 0x55)
    await b.step()
    await clear()

    # A done still high from the handshake before (a short reset): the new
    # request waits for it to fall, so the old answer cannot serve it.
    await b.step(rst=1, tag_clear_done=1)
    await b.step(rst=0)
    for _ in range(4):
        s = await b.step(req_valid=1, req_id=1, req_addr=0x100, req_size=3)
        assert not int(dut.o_tag_clear_req.value) and not s["req_ready"]
    await b.step(tag_clear_done=0)
    await b.step()
    await clear(busy=3)
