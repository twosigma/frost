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


"""Drive the passive AXI monitors directly, one simulator process per diagnostic.

Run in the frost image with python3 tests/axi_checker_negative.py. Add
--four-state with iverilog and vvp on PATH to exercise actual X values.
"""

import argparse
from pathlib import Path
import re
import subprocess
import tempfile
from typing import NamedTuple

RTL = Path(__file__).resolve().parents[1] / "hw" / "rtl" / "lib" / "axi"
Cycle = dict[str, int | str]


class Case(NamedTuple):
    """One signal trace and its expected first error, empty for legal traffic."""

    name: str
    error: str
    cycles: list[Cycle]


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
CASES = [
    Case("full_replace", "", [AW] * 4 + [WRITE] + [W] * 4 + [B] * 5),
    Case("C03_aw", "AW withdrawn", [dict(awvalid=1), {}]),
    Case("C04_w", "W withdrawn", [dict(wvalid=1), W | dict(wdata=1)]),
    Case("C05_b", "B withdrawn", [WRITE, dict(bvalid=1), B | dict(bresp=2)]),
    Case("C06_ar", "AR withdrawn", [dict(arvalid=1), AR | dict(araddr=8)]),
    Case("C07_r", "R withdrawn", [AR, R | dict(rready=0), R | dict(rdata=1)]),
    Case("C10_fixed", "illegal AW addr", [AW | dict(awlen=16)]),
    Case("C11_wrap_length", "illegal AR addr", [AR | dict(arburst=2, arlen=2)]),
    Case(
        "C12_wrap_align",
        "illegal AR addr",
        [AR | dict(arburst=2, araddr=1, arsize=1, arlen=1)],
    ),
    Case("C13_page", "illegal AW addr", [NARROW | dict(awaddr=4095)]),
    Case("C14_oldest", "WLAST 1", [NARROW, WRITE]),
    Case("C15_empty", "WLAST 0", [WRITE | dict(wlast=0)]),
    Case("U01_capacity", "more than 4 AWs await W", [AW] * 5),
    Case("U02_early_lead", "WLAST 1 on beat 0 of 2", [W, NARROW]),
    Case("U02_later", "WLAST 0 on beat 0 of 1", [W, AW, B, AW, W | dict(wlast=0)]),
    Case("U02_missing_lead", "WLAST 0", [FIRST, AW]),
    Case("U03_aw", "illegal AW addr", [dict(awvalid=1, awburst=3)]),
    Case("U03_ar", "illegal AR addr", [dict(arvalid=1, arsize=6)]),
    Case("U03_w", "WLAST 0", [AW, dict(wvalid=1)]),
    Case("U03_stalled_pair", "WLAST 0", [dict(awvalid=1, wvalid=1)]),
    Case("U05_aw", "reserved AWCACHE", [AW | dict(awcache=8)]),
    Case("U05_ar", "reserved ARCACHE", [AR | dict(arcache=4)]),
    Case("U06_first", "WSTRB", [NARROW, FIRST | dict(wstrb=4)]),
    Case("U06_second", "WSTRB", [NARROW, FIRST, W | dict(wstrb=256)]),
    Case("U06_lead", "WSTRB", [FIRST | dict(wstrb=1), NARROW]),
    Case("U06_fixed", "WSTRB", [NARROW | dict(awburst=0), FIRST, W | dict(wstrb=16)]),
    Case(
        "U06_wrap",
        "WSTRB",
        [
            AW | dict(awburst=2, awsize=3, awlen=3, awaddr=24),
            W | dict(wlast=0),
            FIRST | dict(wstrb=256),
        ],
    ),
    Case("U08_no_aw", "BVALID id", [W, dict(bvalid=1)]),
    Case("U08_no_w", "BVALID id", [AW, dict(bvalid=1, wvalid=1, wlast=1)]),
    Case("U08_same_edge", "BVALID id", [AW, W | B]),
    Case("U08_held_aw", "BVALID id", [W | dict(awvalid=1), AW | B]),
    Case("U09_prefix", "BVALID id", [WRITE, B | dict(bid=8)]),
    Case("U09_duplicate", "BVALID id", [WRITE, B, B]),
    Case("U10_same_edge", "RVALID id", [AR | R]),
    Case("U10_wrong_id", "RVALID id", [AR, dict(rvalid=1, rid=3)]),
    Case("U10_extra", "RVALID id", [AR, R, R]),
    Case("U11_early", "RLAST 1", [AR | dict(arlen=1), R | dict(rready=0, rresp=2)]),
    Case("U11_missing", "RLAST 0", [AR, R | dict(rlast=0, rresp=3)]),
    Case("U12_reused_rid", "RLAST 1", [AR | dict(arlen=2), AR, R]),
    Case("U16_b", "unexpected EXOKAY on B", [WRITE, B | dict(bresp=1)]),
    Case("U16_r", "unexpected EXOKAY on R", [AR, R | dict(rresp=1)]),
    Case("U16_unsupported", "unexpected EXOKAY on R", [EX, R | dict(rresp=1)]),
    Case(
        "U17_length", "illegal exclusive AR", [EX | dict(arlen=31, arsize=0, arburst=1)]
    ),
    Case("U17_power", "illegal exclusive AR", [EX | dict(arlen=2)]),
    Case("U17_bytes", "illegal exclusive AR", [EX | dict(arlen=7, arsize=5)]),
    Case("U17_align", "illegal exclusive AR", [EX | dict(arlen=3, araddr=8)]),
    Case("U18_order", "exclusive AW id", [EX, R | AW | dict(awlock=1, awsize=3)]),
    Case(
        "U18_attributes",
        "exclusive AW id",
        [EX, R, AW | dict(awlock=1, awsize=3, awprot=1)],
    ),
    Case("U18_id", "exclusive AW id", [EX, R, AW | dict(awlock=1, awid=1, awsize=3)]),
    Case("U19_reset", "VALID during reset", [dict(rst=1), dict(rst=1, arvalid=1)]),
    Case("U19_release", "VALID during reset", [dict(rst=1), AW]),
    Case("U19_old_r", "RVALID id", [AR, dict(rst=1), {}, R]),
    Case("U22_no_aw", "incomplete drain", [W]),
    Case("U22_no_w", "incomplete drain", [AW]),
    Case("U22_no_b", "incomplete drain", [WRITE]),
    Case("U22_short_r", "incomplete drain", [AR | dict(arlen=1), R | dict(rlast=0)]),
]
for ax in ("aw", "ar"):
    for attr in ("cache", "prot", "qos"):
        CASES.append(
            Case(
                f"U04_{ax}{attr}",
                f"{ax.upper()} withdrawn or changed",
                [{ax + "valid": 1}, {ax + "valid": 1, ax + "ready": 1, ax + attr: 1}],
            )
        )

EX_WRITE = WRITE | dict(awlock=1, awsize=3)
EXCLUSIVE = [
    Case(
        "paired_exokay",
        "",
        [
            EX,
            R | dict(rresp=1),
            EX_WRITE | dict(awready=0),
            AW | dict(awlock=1, awsize=3),
            B | dict(bresp=1),
        ],
    ),
    Case(
        "U16_unmonitored",
        "unexpected EXOKAY on B",
        [EX, R, EX_WRITE, B | dict(bresp=1)],
    ),
    Case(
        "U16_mixed",
        "mixed OKAY and EXOKAY",
        [EX | dict(arlen=1), R | dict(rlast=0, rresp=1), R],
    ),
]

UNKNOWN = [
    Case("unused_byte", "", [WRITE | dict(wdata="256'bx"), B]),
    Case("U24_active_w", "unknown WDATA", [WRITE | dict(wstrb=1, wdata="256'bx")]),
    Case("U24_active_r", "unknown RDATA", [AR, R | dict(rdata="256'bx")]),
    Case("U24_last", "unknown WSTRB or WLAST", [AW, W | dict(wlast="1'bx")]),
    Case("U24_cache", "unknown AW payload", [AW | dict(awcache="4'b0x00")]),
    Case("U24_ready", "unknown VALID or READY", [dict(awready="1'bx")]),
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
GOOD = PAIRED + [STORE, REPLY, STORE | dict(line_req_wdata=2), REPLY, BB, BB, BAR, LINE]
BRIDGE = [
    Case(
        "overlap_readback",
        "",
        GOOD + [REPLY | dict(line_resp_rdata=2), BR | dict(axi_rdata=2)],
    ),
    Case(
        "U12_b_order",
        "B order/status",
        [
            BAW,
            BAW | dict(axi_awaddr=0),
            BW | dict(axi_wstrb=0),
            BW,
            BB | dict(axi_bresp=3),
        ],
    ),
    Case(
        "U12_r_order",
        "R order/status",
        [BAR, BAR | dict(axi_araddr=0), LINE, REPLY, BR | dict(axi_rresp=3)],
    ),
    Case(
        "U13_reverse",
        "line write order/data",
        PAIRED + [STORE | dict(line_req_wdata=2)],
    ),
    Case("U14_early", "B before all line replies", [BAW, BW, STORE, BB]),
    Case("U14_stale", "stale line read", GOOD + [REPLY | dict(line_resp_rdata=1)]),
    Case("U15_decode", "R order/status", [BAR | dict(axi_araddr=0), BR]),
    Case(
        "U15_data",
        "R data mismatch",
        [BAR | dict(axi_araddr=0), BR | dict(axi_rresp=3, axi_rdata=1)],
    ),
    Case("U15_shape", "B order/status", [BAW | dict(axi_awburst=3), BW, BB]),
    Case(
        "U15_line",
        "B order/status",
        [BAW, BW, STORE, REPLY | dict(line_resp_error=1), BB],
    ),
    Case(
        "U15_read_line",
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
MUX = [
    Case(
        "owners",
        "",
        [
            PORT0,
            PORT1,
            dict(dn_wvalid=1, dn_wlast=1, dn_wready=1, dn_wdata=2),
            dict(dn_wvalid=1, dn_wdata=3),
        ],
    ),
    Case("U07_swap", "W source mismatch", [PORT0, PORT1 | dict(dn_wdata=3)]),
    Case(
        "U20_wait_ready",
        "available W withheld",
        [PORT0 | dict(dn_awready=0, dn_wvalid=0)],
    ),
    Case("U20_wait_ar", "available AR withheld", [dict(up_arvalid=1, up_arready=1)]),
    Case("U20_wait_b", "B withheld", [dict(dn_bvalid=1, dn_bready=1)]),
    Case("U20_wait_r", "R withheld", [dict(dn_rvalid=1, dn_rready=1)]),
]
START: Cycle = dict(start=1, write=1, len=1)
SOURCE = [
    Case(
        "single_write",
        "",
        [
            START,
            dict(awvalid=1, wvalid=1),
            AW | dict(wvalid=1, wready=1),
            dict(wvalid=1, wready=1),
        ],
    ),
    Case("single_read", "", [dict(start=1), AR, dict(rvalid=1, rready=1)]),
    Case("U20_wait_aw", "available address withheld", [START, dict(wvalid=1)]),
    Case(
        "U23_second_w",
        "available W withheld",
        [START, AW | dict(wvalid=1, wready=1), {}],
    ),
    Case("U23_block_r", "R blocked", [dict(start=1), AR, dict(rvalid=1)]),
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


def run(
    module: str, cases: list[Case], four_state: bool, *, exclusive: bool = False
) -> None:
    """Compile one observer and check each trace in an isolated simulation."""
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        source = (RTL / f"{module}.sv").read_text()
        if module == "axi_register_slice":
            # Deliberately introduce external combinational feedthrough in
            # the disposable source only. Exercise the real pin observer.
            original = "assign o_s_awready = aw_ready_q;"
            assert source.count(original) == 1
            source = source.replace(
                original, "assign o_s_awready = aw_ready_q && !i_s_awvalid;"
            )
        (directory / "dut.sv").write_text(source)
        (directory / "tb.sv").write_text(bench(module, source, cases, exclusive))
        if four_state:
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
        subprocess.run(
            [*build, "dut.sv", "tb.sv"], cwd=tmp, check=True, stdout=subprocess.DEVNULL
        )
        for number, case in enumerate(cases):
            result = subprocess.run(
                [
                    *command,
                    f"+case={number}",
                    "+axi_check_memory=1",
                    "+axi_check_drain=1",
                ],
                cwd=tmp,
                text=True,
                capture_output=True,
                timeout=10,
            )
            output = result.stdout + result.stderr
            messages = [
                line
                for line in output.splitlines()
                if "axi_checker " in line and "warning" not in line.lower()
            ]
            if case.error:
                assert messages and case.error in messages[0], (case.name, output)
                assert four_state or result.returncode != 0, case.name
            else:
                assert result.returncode == 0 and not messages, (case.name, output)
            print(
                f"PASS {case.name} {messages[0] if messages else 'legal control'}",
                flush=True,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--four-state", action="store_true")
    if parser.parse_args().four_state:
        run("axi_checker", UNKNOWN, True)
    else:
        run("axi_checker", CASES, False)
        run("axi_checker", EXCLUSIVE, False, exclusive=True)
        run("axi_mux_checker", MUX, False)
        run("axi_bridge_checker", BRIDGE, False)
        run("axi_source_checker", SOURCE, False)
        run(
            "axi_register_slice",
            [
                Case(
                    "U21_feedthrough",
                    "output differs from register",
                    [dict(s_awvalid=1)],
                )
            ],
            False,
        )
