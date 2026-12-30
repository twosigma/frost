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


"""Drive the passive AXI monitors directly, one simulator process per trace."""

import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import NamedTuple

import pytest

RTL = Path(__file__).resolve().parents[1] / "hw" / "rtl" / "lib" / "axi"
Cycle = dict[str, int | str]


class Case(NamedTuple):
    """One signal trace and its expected first error, empty for legal traffic."""

    name: str
    error: str
    cycles: list[Cycle]
    warning: str = ""


# Unspecified inputs are zero on every edge. Each case starts with a
# sampled reset and quiet release. Check the named diagnostic, not just
# nonzero exit, so an unrelated assertion can never satisfy a case.
AW: Cycle = dict(awvalid=1, awready=1)
W: Cycle = dict(wvalid=1, wready=1, wlast=1)
AR: Cycle = dict(arvalid=1, arready=1)
B: Cycle = dict(bvalid=1, bready=1)
R: Cycle = dict(rvalid=1, rready=1, rlast=1)
WRITE = AW | W
NARROW = AW | dict(awburst=1, awsize=2, awaddr=3, awlen=1)
FIRST = W | dict(wstrb=8, wlast=0)
EX = AR | dict(arlock=1, arsize=3)
EX_AW = AW | dict(awlock=1, awsize=3)
EX_WRITE = EX_AW | W
UNPAIRED = "unpaired exclusive AW"
MISMATCH = "exclusive AW attributes differ from AR"
EARLY_AW = "before exclusive read completed"
CASES = [
    Case("pending_aw_full_turnover", "", [AW] * 4 + [WRITE] + [W] * 4 + [B] * 5),
    Case("stalled_aw_withdrawn", "AW withdrawn", [dict(awvalid=1), {}]),
    Case("stalled_wdata_changed", "W withdrawn", [dict(wvalid=1), W | dict(wdata=1)]),
    Case(
        "stalled_bresp_changed",
        "B withdrawn",
        [WRITE, dict(bvalid=1), B | dict(bresp=2)],
    ),
    Case(
        "stalled_araddr_changed", "AR withdrawn", [dict(arvalid=1), AR | dict(araddr=8)]
    ),
    Case(
        "stalled_rdata_changed",
        "R withdrawn",
        [AR, R | dict(rready=0), R | dict(rdata=1)],
    ),
    Case("fixed_burst_too_long", "illegal AW addr", [AW | dict(awlen=16)]),
    Case("invalid_wrap_length", "illegal AR addr", [AR | dict(arburst=2, arlen=2)]),
    Case(
        "unaligned_wrap",
        "illegal AR addr",
        [AR | dict(arburst=2, araddr=1, arsize=1, arlen=1)],
    ),
    Case("incr_crosses_4k", "illegal AW addr", [NARROW | dict(awaddr=4095)]),
    Case("wlast_ignores_oldest_aw", "WLAST 1", [NARROW, WRITE]),
    Case("missing_wlast_with_empty_strobes", "WLAST 0", [WRITE | dict(wlast=0)]),
    Case("pending_aw_limit_exceeded", "more than 4 AWs await W", [AW] * 5),
    Case("early_wlast_before_aw", "WLAST 1 on beat 0 of 2", [W, NARROW]),
    Case(
        "missing_wlast_on_later_burst",
        "WLAST 0 on beat 0 of 1",
        [W, AW, B, AW, W | dict(wlast=0)],
    ),
    Case("missing_wlast_before_aw", "WLAST 0", [FIRST, AW]),
    Case("stalled_aw_reserved_burst", "illegal AW addr", [dict(awvalid=1, awburst=3)]),
    Case("stalled_ar_oversize", "illegal AR addr", [dict(arvalid=1, arsize=6)]),
    Case("stalled_w_missing_last", "WLAST 0", [AW, dict(wvalid=1)]),
    Case("stalled_aw_and_w_missing_last", "WLAST 0", [dict(awvalid=1, wvalid=1)]),
    Case("reserved_awcache", "reserved AWCACHE", [AW | dict(awcache=8)]),
    Case("reserved_arcache", "reserved ARCACHE", [AR | dict(arcache=4)]),
    Case("wstrb_before_unaligned_start", "WSTRB", [NARROW, FIRST | dict(wstrb=4)]),
    Case("wstrb_beyond_second_beat", "WSTRB", [NARROW, FIRST, W | dict(wstrb=256)]),
    Case("wstrb_outside_lanes_before_aw", "WSTRB", [FIRST | dict(wstrb=1), NARROW]),
    Case(
        "wstrb_advances_on_fixed_burst",
        "WSTRB",
        [NARROW | dict(awburst=0), FIRST, W | dict(wstrb=16)],
    ),
    Case(
        "wstrb_outside_wrapped_beat",
        "WSTRB",
        [
            AW | dict(awburst=2, awsize=3, awlen=3, awaddr=24),
            W | dict(wlast=0),
            FIRST | dict(wstrb=256),
        ],
    ),
    Case("b_without_aw", "BVALID id", [W, dict(bvalid=1)]),
    Case(
        "b_before_final_w_transfer",
        "BVALID id",
        [AW, dict(bvalid=1, wvalid=1, wlast=1)],
    ),
    Case("b_on_final_w_edge", "BVALID id", [AW, W | B]),
    Case("b_on_stalled_aw_acceptance", "BVALID id", [W | dict(awvalid=1), AW | B]),
    Case("bid_wrong_prefix", "BVALID id", [WRITE, B | dict(bid=8)]),
    Case("duplicate_b", "BVALID id", [WRITE, B, B]),
    Case("r_on_ar_edge", "RVALID id", [AR | R]),
    Case("r_unknown_id", "RVALID id", [AR, dict(rvalid=1, rid=3)]),
    Case("extra_r_beat", "RVALID id", [AR, R, R]),
    Case(
        "early_rlast_on_stalled_error",
        "RLAST 1",
        [AR | dict(arlen=1), R | dict(rready=0, rresp=2)],
    ),
    Case("missing_rlast_on_decode_error", "RLAST 0", [AR, R | dict(rlast=0, rresp=3)]),
    Case("rlast_ignores_oldest_same_id", "RLAST 1", [AR | dict(arlen=2), AR, R]),
    Case(
        "exokay_on_normal_write", "unexpected EXOKAY on B", [WRITE, B | dict(bresp=1)]
    ),
    Case("exokay_on_normal_read", "unexpected EXOKAY on R", [AR, R | dict(rresp=1)]),
    Case(
        "exokay_on_unsupported_exclusive_read",
        "unexpected EXOKAY on R",
        [EX, R | dict(rresp=1)],
    ),
    Case(
        "exclusive_too_many_beats",
        "illegal exclusive AR",
        [EX | dict(arlen=31, arsize=0, arburst=1)],
    ),
    Case("exclusive_non_power_of_two", "illegal exclusive AR", [EX | dict(arlen=2)]),
    Case(
        "exclusive_over_128_bytes",
        "illegal exclusive AR",
        [EX | dict(arlen=7, arsize=5)],
    ),
    Case(
        "exclusive_misaligned_span",
        "illegal exclusive AR",
        [EX | dict(arlen=3, araddr=8)],
    ),
    Case("exclusive_write_on_final_read_edge", EARLY_AW, [EX, R | EX_AW]),
    Case(
        "exclusive_write_before_read_completes",
        EARLY_AW,
        [EX | dict(arlen=1), R | dict(rlast=0), EX_AW | dict(awlen=1, awready=0)],
    ),
    Case(
        "exclusive_write_during_stalled_rlast",
        EARLY_AW,
        [EX, R | dict(rready=0), R | dict(rready=0) | EX_AW],
    ),
    Case("lone_exclusive_write", "", [EX_AW, W, B], UNPAIRED),
    Case(
        "second_exclusive_write_after_pair",
        "",
        [EX, R, EX_AW, W, B, EX_AW, W, B],
        UNPAIRED,
    ),
    Case(
        "exclusive_write_after_read_slverr",
        "",
        [EX, R | dict(rresp=2), EX_AW, W, B],
        UNPAIRED,
    ),
    Case(
        "exclusive_write_different_protection",
        "",
        [EX, R, EX_AW | dict(awprot=1), W, B],
        MISMATCH,
    ),
    Case(
        "exclusive_write_different_id",
        "",
        [EX, R, EX_AW | dict(awid=1), W, B | dict(bid=1)],
        UNPAIRED,
    ),
    Case(
        "exclusive_write_with_unrelated_reads",
        "",
        [EX, R, AR, EX | dict(arid=1), EX_WRITE, B, R, R | dict(rid=1)],
    ),
    Case(
        "valid_during_reset",
        "VALID during reset",
        [dict(rst=1), dict(rst=1, arvalid=1)],
    ),
    Case("valid_on_reset_release", "VALID during reset", [dict(rst=1), AW]),
    Case("stale_r_after_reset", "RVALID id", [AR, dict(rst=1), {}, R]),
    Case("drain_missing_aw", "incomplete drain", [W]),
    Case("drain_missing_w", "incomplete drain", [AW]),
    Case("drain_missing_b", "incomplete drain", [WRITE]),
    Case(
        "drain_incomplete_read",
        "incomplete drain",
        [AR | dict(arlen=1), R | dict(rlast=0)],
    ),
]
for ax in ("aw", "ar"):
    for attr in ("cache", "prot", "qos"):
        CASES.append(
            Case(
                f"stalled_{ax}{attr}_changed",
                f"{ax.upper()} withdrawn or changed",
                [{ax + "valid": 1}, {ax + "valid": 1, ax + "ready": 1, ax + attr: 1}],
            )
        )

EXCLUSIVE = [
    Case(
        "younger_exclusive_replaces_pending_read",
        "",
        [
            EX,
            EX | dict(araddr=8),
            R | dict(rresp=1),
            R | dict(rresp=2),
            EX_WRITE,
            B,
        ],
        UNPAIRED,
    ),
    Case(
        "other_pending_reads_keep_exclusive_pair",
        "",
        [
            EX,
            AR | dict(araddr=8),
            EX | dict(arid=1, araddr=16),
            R | dict(rresp=1),
            EX_WRITE,
            B | dict(bresp=1),
            R,
            R | dict(rid=1),
        ],
    ),
    Case(
        "paired_exokay",
        "",
        [
            EX,
            R | dict(rresp=1),
            EX_WRITE | dict(awready=0),
            EX_AW,
            B | dict(bresp=1),
        ],
    ),
    Case(
        "write_exokay_after_read_okay",
        "unexpected EXOKAY on B",
        [EX, R, EX_WRITE, B | dict(bresp=1)],
    ),
    Case(
        "write_exokay_after_mismatched_read",
        "unexpected EXOKAY on B",
        [EX, R | dict(rresp=1), EX_WRITE | dict(awaddr=8), B | dict(bresp=1)],
        MISMATCH,
    ),
    Case(
        "mixed_read_okay_and_exokay",
        "mixed OKAY and EXOKAY",
        [EX | dict(arlen=1), R | dict(rlast=0, rresp=1), R],
    ),
]

UNKNOWN = [
    Case("four_state_unknown_unstrobed_wdata", "", [WRITE | dict(wdata="256'bx"), B]),
    Case(
        "four_state_unknown_strobed_wdata",
        "unknown WDATA",
        [WRITE | dict(wstrb=1, wdata="256'bx")],
    ),
    Case(
        "four_state_unknown_active_rdata",
        "unknown RDATA",
        [AR, R | dict(rdata="256'bx")],
    ),
    Case(
        "four_state_unknown_wlast",
        "unknown WSTRB or WLAST",
        [AW, W | dict(wlast="1'bx")],
    ),
    Case(
        "four_state_unknown_awcache",
        "unknown AW payload",
        [AW | dict(awcache="4'b0x00")],
    ),
    Case(
        "four_state_unknown_awready", "unknown VALID or READY", [dict(awready="1'bx")]
    ),
    Case(
        "four_state_unknown_bresp",
        "unknown B payload",
        [WRITE, B | dict(bresp="2'bx")],
    ),
    Case(
        "four_state_unknown_rlast",
        "unknown R control",
        [AR, R | dict(rlast="1'bx")],
    ),
]

# Prefixes i_ and o_ are omitted. Bridge drives are independent of the
# generic checker so even malformed bursts can exercise the error path.
ADDR = 0x80000000
BAW: Cycle = dict(axi_awvalid=1, axi_awaddr=ADDR, axi_awready=1)
BAR: Cycle = dict(axi_arvalid=1, axi_araddr=ADDR, axi_arready=1)
BW: Cycle = dict(axi_wvalid=1, axi_wready=1, axi_wstrb=1, axi_wdata=1)
BB: Cycle = dict(axi_bvalid=1, axi_bready=1)
BR: Cycle = dict(axi_rvalid=1, axi_rready=1, axi_rlast=1)
LINE: Cycle = dict(line_req_valid=1, line_req_ready=1, line_req_addr=ADDR)
STORE = LINE | dict(line_req_write=1, line_req_wstrb=1, line_req_wdata=1)
REPLY: Cycle = dict(line_resp_valid=1)
PAIRED = [BAW, BAW | BW, BW | dict(axi_wdata=2)]
GOOD = PAIRED + [
    STORE,
    REPLY,
    STORE | dict(line_req_wdata=2) | BB,
    REPLY,
    BB,
    BAR,
    LINE,
]
BRIDGE = [
    Case(
        "bridge_overlapping_write_readback",
        "",
        GOOD + [REPLY | dict(line_resp_rdata=2), BR | dict(axi_rdata=2)],
    ),
    Case(
        "bridge_b_out_of_order",
        "B order/status",
        [
            BAW,
            BAW | dict(axi_awaddr=0),
            BW | dict(axi_wstrb=0),
            BW | BB | dict(axi_bresp=3),
        ],
    ),
    Case(
        "bridge_r_out_of_order",
        "R order/status",
        [BAR, BAR | dict(axi_araddr=0), LINE, REPLY, BR | dict(axi_rresp=3)],
    ),
    Case("bridge_w_before_aw", "bridge took W before AW", [BW]),
    Case("bridge_unexpected_line_request", "unexpected line request", [LINE]),
    Case("bridge_unexpected_line_write", "unexpected line request", [STORE]),
    Case(
        "bridge_wrong_line_address",
        "line address",
        [BAR, LINE | dict(line_req_addr=ADDR + 32)],
    ),
    Case(
        "bridge_wrong_line_write_address",
        "line address",
        [BAW, BW, STORE | dict(line_req_addr=ADDR + 32)],
    ),
    Case(
        "bridge_wrong_line_strobe",
        "line strobe mismatch",
        [BAW, BW, STORE | dict(line_req_wstrb=3)],
    ),
    Case(
        "bridge_reversed_line_writes",
        "line write order/data",
        PAIRED + [STORE | dict(line_req_wdata=2)],
    ),
    Case("bridge_unmatched_line_reply", "unmatched line reply", [REPLY]),
    Case(
        "bridge_duplicate_line_tag",
        "unmatched line reply",
        [BAR, BAR, LINE, LINE, REPLY],
    ),
    Case("bridge_b_before_final_w", "B before completed write burst", [BAW, BB]),
    Case(
        "bridge_b_before_line_reply", "B before all line replies", [BAW, BW, STORE, BB]
    ),
    Case("bridge_r_before_line_reply", "R before matching line reply", [BAR, BR]),
    Case("bridge_withholds_b", "available B withheld", [BAW, BW, STORE, REPLY, {}]),
    Case("bridge_withholds_r", "available R withheld", [BAR, LINE, REPLY, {}]),
    Case(
        "bridge_stale_readback",
        "stale line read",
        GOOD + [REPLY | dict(line_resp_rdata=1)],
    ),
    Case(
        "bridge_missing_decode_error", "R order/status", [BAR | dict(axi_araddr=0), BR]
    ),
    Case(
        "bridge_nonzero_decode_error_data",
        "R data mismatch",
        [BAR | dict(axi_araddr=0), BR | dict(axi_rresp=3, axi_rdata=1)],
    ),
    Case(
        "bridge_missing_burst_error",
        "B order/status",
        [BAW | dict(axi_awburst=3), BW, BB],
    ),
    Case(
        "bridge_ignored_write_error",
        "B order/status",
        [BAW, BW, STORE, REPLY | dict(line_resp_error=1), BB],
    ),
    Case(
        "bridge_ignored_read_error",
        "R order/status",
        [BAR, LINE, REPLY | dict(line_resp_error=1), BR],
    ),
]

# Accept two two-beat writes with distinct patterns and the same local ID.
PORT0: Cycle = dict(
    up_awvalid=3,
    up_awready=3,
    up_awlen=0x101,
    up_wvalid=3,
    up_wready=3,
    up_wdata=(3 << 256) | 1,
    dn_awvalid=1,
    dn_awready=1,
    dn_awlen=1,
    dn_wvalid=1,
    dn_wready=1,
    dn_wdata=1,
)
PORT1: Cycle = dict(
    up_wvalid=1,
    up_wready=1,
    up_wdata=2,
    up_wlast=1,
    dn_awvalid=1,
    dn_awready=1,
    dn_awid=16,
    dn_awlen=1,
    dn_wvalid=1,
    dn_wlast=1,
    dn_wdata=2,
)
UP_AW: Cycle = dict(up_awvalid=1, up_awready=1)
UP_W: Cycle = dict(up_wvalid=1, up_wready=1)
DN_B: Cycle = dict(dn_bvalid=1, dn_bready=1)
DN_R: Cycle = dict(dn_rvalid=1, dn_rready=1)
MUX = [
    Case(
        "mux_correct_w_owners",
        "",
        [
            PORT0,
            PORT1,
            dict(dn_wvalid=1, dn_wlast=1, dn_wready=1, dn_wdata=2),
            dict(dn_wvalid=1, dn_wdata=3),
        ],
    ),
    Case("mux_aw_skid_overwritten", "AW skid overwritten", [UP_AW, UP_AW]),
    Case("mux_w_skid_overwritten", "W skid overwritten", [UP_W, UP_W]),
    Case("mux_withholds_aw", "available AW withheld", [UP_AW | UP_W]),
    Case("mux_aw_withdrawn", "available AW withheld", [UP_AW | dict(dn_awvalid=1), {}]),
    Case("mux_aw_without_source", "AW source mismatch", [dict(dn_awvalid=1)]),
    Case(
        "mux_aw_length_changed",
        "AW source mismatch",
        [UP_AW | dict(up_awlen=1, dn_awvalid=1)],
    ),
    Case("mux_w_without_reservation", "W without a reservation", [dict(dn_wvalid=1)]),
    Case("mux_wrong_w_owner", "W source mismatch", [PORT0, PORT1 | dict(dn_wdata=3)]),
    Case(
        "mux_w_waits_for_awready",
        "available W withheld",
        [PORT0 | dict(dn_awready=0, dn_wvalid=0)],
    ),
    Case(
        "mux_withholds_ar", "available AR withheld", [dict(up_arvalid=1, up_arready=1)]
    ),
    Case("mux_unexpected_b", "unexpected B", [dict(up_bvalid=1)]),
    Case("mux_unexpected_b_port1", "unexpected B", [dict(up_bvalid=2)]),
    Case("mux_unexpected_r", "unexpected R", [dict(up_rvalid=1)]),
    Case("mux_unexpected_r_port1", "unexpected R", [dict(up_rvalid=2)]),
    Case("mux_withholds_b", "B withheld", [DN_B]),
    Case("mux_withholds_r", "R withheld", [DN_R]),
    Case(
        "mux_b_payload_changed",
        "B withheld or misrouted, port 0",
        [DN_B | dict(dn_bresp=2, up_bvalid=1)],
    ),
    Case(
        "mux_r_payload_changed",
        "R withheld or misrouted, port 0",
        [DN_R | dict(dn_rdata=1, up_rvalid=1)],
    ),
    Case(
        "mux_b_to_wrong_port",
        "B withheld or misrouted, port 0",
        [DN_B | dict(up_bvalid=2)],
    ),
    Case(
        "mux_r_to_wrong_port",
        "R withheld or misrouted, port 0",
        [DN_R | dict(up_rvalid=2)],
    ),
    # Port 0 receives its response, but VALID must stay low on port 1.
    Case(
        "mux_b_to_both_ports",
        "B withheld or misrouted, port 0",
        [DN_B | dict(up_bvalid=3)],
    ),
    Case(
        "mux_r_to_both_ports",
        "R withheld or misrouted, port 0",
        [DN_R | dict(up_rvalid=3)],
    ),
]
START: Cycle = dict(start=1, write=1, len=1)
SOURCE = [
    Case(
        "dma_single_write",
        "",
        [
            START,
            dict(awvalid=1, wvalid=1),
            AW | dict(wvalid=1, wready=1),
            dict(wvalid=1, wready=1),
        ],
    ),
    Case("dma_single_read", "", [dict(start=1), AR, dict(rvalid=1, rready=1)]),
    Case("dma_withholds_aw", "available address withheld", [START, dict(wvalid=1)]),
    Case("dma_withholds_ar", "available address withheld", [dict(start=1), {}]),
    Case(
        "dma_withholds_second_w",
        "available W withheld",
        [START, AW | dict(wvalid=1, wready=1), {}],
    ),
    Case("dma_blocks_returned_r", "R blocked", [dict(start=1), AR, dict(rvalid=1)]),
]


def bench(module: str, source: str, cases: list[Case], exclusive: bool) -> str:
    """Use each input's declared width. No test can drive the monitored RTL."""
    header = source.split(f"module {module} ", 1)[1].split(");", 1)[0]
    ports = dict(
        (name[2:], (name, width))
        for width, name in re.findall(
            r"input\s+logic\s+([ \[\]\w*/+:\-]*?)([io]_\w+)\s*[,\n]", header + "\n"
        )
    )
    assert len(ports) == header.count("input "), module
    params = re.findall(
        r"(?:localparam|parameter) (.*?)(?:,|\n)", source.split(") (", 1)[0]
    )
    declarations = "".join(f"localparam {line};\n" for line in params)
    declarations += "".join(
        f"logic {width} {name};\n" for name, width in ports.values()
    )
    for width, name in re.findall(
        r"output\s+logic\s+([ \[\]\w*/+:\-]*?)(o_\w+)\s*[,\n]", header + "\n"
    ):
        declarations += f"wire {width} {name};\n"
    override = ""
    if module == "axi_checker":
        override = (
            f"#(.MAX_PENDING_AW(4), .PORT(7), .SUPPORT_EXCLUSIVE({int(exclusive)}))"
        )
    body = [
        f"module tb;\n{declarations}",
        f"{module} {override} dut (.*);",
        "int testname; initial begin",
        'if (!$value$plusargs("case=%d",testname)) $fatal;',
        "i_clk = 0;",
        "case (testname)",
    ]
    for number, case in enumerate(cases):
        body.append(f"{number}: begin")
        old: Cycle = dict.fromkeys(ports, 0)
        del old["clk"]
        trace: list[Cycle] = [{"rst": 1}, {}, *case.cycles]
        for step in trace:
            for key in sorted(set(old) | set(step)):
                name = ports[key][0]
                value = step.get(key, 0)
                literal = (
                    f"{value.bit_length() or 1}'h{value:x}"
                    if isinstance(value, int)
                    else value
                )
                body.append(f"{name} = $bits({name})'({literal});")
            body.append("#1 i_clk = 1; #1 i_clk = 0;")
            old = step
        body.append("end")
    body.extend(["default: $fatal;", "endcase", "#1 $finish; end", "endmodule"])
    return "\n".join(body)


class Suite(NamedTuple):
    """Traces that share a compiled testbench."""

    module: str
    cases: list[Case]
    exclusive: bool = False
    four_state: bool = False


SUITES = [
    Suite("axi_checker", CASES),
    Suite("axi_checker", EXCLUSIVE, exclusive=True),
    Suite("axi_mux_checker", MUX),
    Suite("axi_bridge_checker", BRIDGE),
    Suite("axi_source_checker", SOURCE),
    Suite(
        "axi_register_slice",
        [
            Case(
                "slice_awvalid_to_awready_feedthrough",
                "output differs from register",
                [dict(s_awvalid=1)],
            )
        ],
    ),
    Suite("axi_checker", UNKNOWN, four_state=True),
]


class Simulator(NamedTuple):
    """An isolated build and the command to run one of its traces."""

    suite: Suite
    directory: Path
    command: list[str]


@pytest.fixture(scope="module")
def monitor_cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Keep compiler objects private to this run of the monitor tests."""
    return tmp_path_factory.mktemp("monitor_cache")


@pytest.fixture(scope="module")
def simulator(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    monitor_cache: Path,
) -> Simulator:
    """Compile each monitor configuration once for all its traces."""
    suite: Suite = request.param
    if suite.four_state and not (shutil.which("iverilog") and shutil.which("vvp")):
        pytest.skip("Four-state checks require Icarus Verilog (iverilog and vvp)")
    module = suite.module
    directory = tmp_path_factory.mktemp(module)
    source = (RTL / f"{module}.sv").read_text()
    support_sources = []
    if module == "axi_register_slice":
        support_sources.append(str(RTL / "axi_channel_register.sv"))
        # Deliberately introduce external combinational feedthrough in
        # the disposable source only. Exercise the real pin observer.
        original = "assign o_s_awready = aw_ready_q;"
        assert source.count(original) == 1
        source = source.replace(
            original, "assign o_s_awready = aw_ready_q && !i_s_awvalid;"
        )
    (directory / "dut.sv").write_text(source)
    (directory / "tb.sv").write_text(
        bench(module, source, suite.cases, suite.exclusive)
    )
    env = None
    if suite.four_state:
        build = ["iverilog", "-g2012", "-s", "tb", "-o", "sim"]
        command = ["vvp", "sim"]
    else:
        build = [
            "verilator",
            "--binary",
            "--timing",
            "--assert",
            "-j",
            "8",
            "-DFROST_SIM_ASSERTIONS",
            "--top-module",
            "tb",
        ]
        command = ["obj_dir/Vtb"]
        if "OBJCACHE" not in os.environ and shutil.which("ccache"):
            # The generated monitors differ but use the same Verilator runtime.
            # Preprocess each translation unit so local headers count on every build.
            build.extend(["-MAKEFLAGS", "OBJCACHE=ccache"])
            env = {
                **os.environ,
                "CCACHE_DIR": str(monitor_cache),
                "CCACHE_NODIRECT": "1",
            }
    subprocess.run(
        [*build, *support_sources, "dut.sv", "tb.sv"],
        cwd=directory,
        env=env,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    return Simulator(suite, directory, command)


@pytest.mark.parametrize(
    ("simulator", "number"),
    [
        pytest.param(suite, number, id=case.name)
        for suite in SUITES
        for number, case in enumerate(suite.cases)
    ],
    indirect=["simulator"],
    scope="module",
)
def test_axi_monitor(simulator: Simulator, number: int) -> None:
    """Require the intended first error and any exclusive-access recommendation."""
    case = simulator.suite.cases[number]
    result = subprocess.run(
        [
            *simulator.command,
            f"+case={number}",
            "+axi_check_memory=1",
            "+axi_check_drain=1",
        ],
        cwd=simulator.directory,
        text=True,
        capture_output=True,
        timeout=10,
    )
    output = result.stdout + result.stderr
    messages = [line for line in output.splitlines() if "axi_checker " in line]
    errors = [line for line in messages if "warning" not in line.lower()]
    if case.error:
        assert errors and case.error in errors[0], output
        if simulator.suite.four_state:
            # Icarus can continue after $error and exit successfully. A partial
            # trace can fail the final drain check, but no other check should fire.
            assert all("incomplete drain" in line for line in errors[1:]), output
        else:
            assert result.returncode != 0, output
    else:
        assert result.returncode == 0 and not errors, output

    # FROST also warns on every accepted exclusive. Those warnings alone
    # cannot satisfy a pairing or attribute recommendation.
    recommendations = [
        message
        for line in messages
        if "warning" in line.lower()
        for message in (UNPAIRED, MISMATCH)
        if message in line
    ]
    assert recommendations == ([case.warning] if case.warning else []), output
