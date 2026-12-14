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

"""Give the coherent bridge and ingress checkers deliberately bad bus traces."""

import importlib
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any

import pytest

VERIF = Path(__file__).resolve().parents[1] / "verif"
if str(VERIF) not in sys.path:
    sys.path.insert(0, str(VERIF))
scoreboard = importlib.import_module("cocotb_tests.axi.bridge_scoreboard")
home = importlib.import_module("cocotb_tests.axi.coherent_axi_home")


def _pins(**values: int) -> Any:
    return SimpleNamespace(
        **{name: SimpleNamespace(value=value) for name, value in values.items()}
    )


@pytest.mark.parametrize("channel", ["line", "D", "C"])
def test_stalled_offer(channel: str) -> None:
    """A missing VALID or changed last bit is a failure even on the ready edge."""
    bridge = scoreboard.BridgeScoreboard(_pins(), 32, (0, 4096), set(), 4)
    scoreboard.check_offer(bridge.held, channel, 1, 0, (0, 1))
    with pytest.raises(AssertionError, match="withdrawn"):
        scoreboard.check_offer(bridge.held, channel, 0, 0, (0, 1))
    with pytest.raises(AssertionError, match="changed"):
        scoreboard.check_offer(bridge.held, channel, 1, 1, (0, 0))
    assert bridge.busy()
    bridge._reset()
    assert not bridge.busy()


def test_early_b_with_ready_low() -> None:
    """Reject B both before WLAST and while a required segment is unanswered."""
    pins = _pins(
        o_axi_bvalid=1, i_axi_bready=0, o_axi_bid=0, o_axi_bresp=0, o_axi_rvalid=0
    )
    bridge = scoreboard.BridgeScoreboard(pins, 8, (0, 4096), set(), 4)
    burst = scoreboard._Burst(0, [0, 8], 3, 0, 0)
    for name in ("i_axi_arvalid", "i_axi_awvalid", "i_axi_wvalid"):
        setattr(pins, name, SimpleNamespace(value=0))
    bridge.aw.append(burst)
    bridge.b.append(burst)
    bridge.w.append((1, 1, 0))
    bridge._requests()
    with pytest.raises(AssertionError, match="before final W"):
        bridge._responses()
    bridge.w.append((0, 0, 1))
    bridge._requests()
    with pytest.raises(AssertionError, match="before 1 line replies"):
        bridge._responses()


def test_read_owner_lasts_through_segment() -> None:
    """The last R handshake still owns the ID, even after a line reply."""
    pins = _pins(
        o_line_req_valid=1,
        i_line_req_ready=1,
        o_line_req_write=0,
        o_line_req_addr=0,
        o_line_req_id=0,
        o_line_req_non_alloc=1,
        i_line_resp_valid=0,
        i_line_resp_id=4,
        i_line_resp_rdata=0,
        i_line_resp_error=0,
        i_axi_awvalid=0,
        i_axi_wvalid=0,
        i_axi_arvalid=0,
        o_axi_rvalid=0,
        o_axi_bvalid=0,
        o_axi_rid=1,
        o_axi_rlast=0,
        o_axi_rresp=0,
        o_axi_rdata=0,
        i_axi_rready=1,
    )
    bridge = scoreboard.BridgeScoreboard(pins, 8, (0, 4096), set(), 4)
    burst = scoreboard._Burst(1, [0, 8, 32], 3, 1, 0)
    bridge.r.append(burst)
    bridge.lines[False].extend(
        (
            scoreboard._Segment(burst, 0, range(2)),
            scoreboard._Segment(burst, 32, range(2, 3)),
        )
    )
    with pytest.raises(AssertionError, match="direction"):
        bridge.sample()
    pins.o_line_req_id.value = 4
    bridge.sample()
    pins.o_line_req_addr.value = 32
    with pytest.raises(AssertionError, match="reused"):
        bridge.sample()
    pins.i_line_resp_valid.value = 1
    pins.o_line_req_valid.value = 0
    bridge.sample()
    pins.i_line_resp_valid.value = 0
    pins.o_axi_rvalid.value = 1
    bridge.sample()
    pins.o_line_req_valid.value = 1
    with pytest.raises(AssertionError, match="reused"):
        bridge.sample()
    # The just-accepted last beat releases the ID for the following edge.
    assert not bridge.live and bridge.busy()


def _peer(write: bool) -> Any:
    peer = home.CoherentHome.__new__(home.CoherentHome)
    peer._dut = _pins(
        i_line_resp_valid=1,
        i_line_resp_id=1,
        i_line_resp_error=0,
        i_line_resp_rdata=0xBEEF,
    )
    req = home.HomeRequest(8 if write else 7, 0, 19, 0, 0, 0, 0, granted=10)
    peer.pending = {1: req}
    peer.outstanding = {1: 0}
    peer.accepted = {1: ()}
    peer.responded = set()
    peer.completions = 0
    peer.released = {}
    return peer


def test_read_deadline_and_data() -> None:
    """Reject G+1 and corrupted successful data, permit G+2 before U."""
    peer = _peer(False)
    peer.cycle = 11
    with pytest.raises(AssertionError, match="G\\+2"):
        peer._check_response()
    peer.cycle = 12
    with pytest.raises(AssertionError):
        peer._check_response()
    peer._dut.i_line_resp_rdata.value = 0
    peer._check_response()
    assert peer.responded == {1} and peer.outstanding


@pytest.mark.parametrize("write", [False, True])
def test_release_deadline(write: bool) -> None:
    """A missing U+1 pulse fails immediately, and write/error data is immaterial."""
    peer = _peer(write)
    peer.released = {1: 15}
    peer.cycle = 16
    peer._dut.i_line_resp_valid.value = 0
    with pytest.raises(AssertionError, match="missing"):
        peer._check_response()
    peer._dut.i_line_resp_valid.value = 1
    peer._dut.i_line_resp_error.value = peer.pending[1].error = int(not write)
    peer._check_response()
    assert not peer.outstanding
