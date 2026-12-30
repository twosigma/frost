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

"""Dry runs of X3 ECC helpers and the full capture-order script."""

from pathlib import Path
import subprocess

import pytest


def run_tcl_file(script: Path) -> str:
    """Run a Tcl script from the ECC directory and return its transcript."""
    result = subprocess.run(
        ["tclsh", str(script)],
        cwd=Path(__file__).resolve().parents[1] / "fpga/ddr_ecc",
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def run_tcl(tmp_path: Path, body: str) -> str:
    """Exercise the helpers without a hardware session."""
    script = tmp_path / "check.tcl"
    script.write_text("source x3_ecc_checks.tcl\nsource x3_ecc_inject.tcl\n" + body)
    return run_tcl_file(script)


def test_capture_order_over_mocked_uart_and_axi() -> None:
    """Run the entry point with the decoder, UART framing and AXI checks together."""
    harness = Path(__file__).resolve().with_name("fixtures") / "x3_ecc_capture_mock.tcl"
    lines = run_tcl_file(harness).splitlines()

    assert lines[0] == "X3ECC Q 0 0 0 0 0 0 0 0 0 0 0 0 7cf 0"
    addresses = (
        "0x80000040",
        "0x80000000",
        "0x80000080",
        "0x80000100",
        "0x800001c0",
        "0x80000200",
        "0x8000ffc0",
        "0x80010000",
        "0x81000000",
        "0xbfffffc0",
    )
    checks = [line for line in lines if line.startswith(("CHECKED ", "SWEEP "))]
    assert checks == [
        "CHECKED clean 0x80000040",
        *(f"CHECKED {kind} {pa}" for pa in addresses for kind in ("ce", "ue")),
        "CHECKED CE_CNT 0 -> 127 -> 1 -> 2, CE_COUNT +129",
        "CHECKED split reads, JTAG placement inside reader quartet unconfirmed",
        "SWEEP ce_ce before 49 after 98",
        "CHECKED ue 0x80000040",
        "SWEEP ce_ue normal 147",
    ]
    live_samples = [line for line in lines if line.startswith("LIVE ECC_STATUS=2 ")]
    assert len(live_samples) == len(addresses)
    split_samples = [line for line in lines if line.startswith("SPLIT ")]
    split_pair = [
        "SPLIT high=01000000 W1C low=00000000",
        "SPLIT high=0100003f W1C low=00000000",
    ]
    assert split_samples == split_pair * 16
    assert lines[-3].startswith("X3ECC Q 0 0 0 0 0 ")
    assert lines[-2:] == [
        "CTRL status=0 count=1 CE_FFA=0000000000000000 UE_FFA=0000000000000000",
        "X3ECC CHECKS PASS (cycle placement unconfirmed)",
    ]


def test_inject_next_full_write(tmp_path: Path) -> None:
    """Check the mask, next write, burst length and address before reading back."""
    output = run_tcl(
        tmp_path,
        """
proc get_hw_axis {name} {return $name}
proc get_hw_axi_txns {name} {return $name}
proc create_hw_axi_txn {name axi args} {puts "$axi $args"}
proc run_hw_axi {name} {}
proc refresh_hw_axi {axi} {set ::refreshed($axi) 1}
proc delete_hw_axi_txn {name} {}
proc get_property {prop object} {
    if {[string match STATUS.* $prop]} {
        # A property of the master, as of its last refresh_hw_axi.
        if {![info exists ::refreshed($object)]} {error "no $prop on $object"}
        return OKAY
    }
    return $::value
}
set value 00000001
foreach kind {ce ue clean} {x3_inject ddr 0xbfffffc0 $kind a55aa55a}
foreach pa {0x80000008 0x7fffffc0 0xc0000000} {
    if {![catch {x3_inject ddr $pa ue a55aa55a}]} {error "invalid line accepted"}
}
set value 00000000
if {![catch {x3_inject ddr 0x80000000 ce a55aa55a}]} {error "disabled ECC"}
set value 0100003f_ff03f807
x3::expect raw [x3_read ddr 0x400002c0 2] 0x0100003fff03f807
""",
    )
    check = "ddr -type read -address 0x40000008 -len 1"
    expected = []
    for mask in (1, 3, 0):
        expected.extend(
            [
                check,
                f"ddr -type write -address 0x40000300 -len 1 -data {mask:08x}",
                "ddr -type write -address 0x3fffffc0 -len 16 -data " + "a55aa55a" * 16,
            ]
        )
    assert output.splitlines() == [
        *expected,
        check,
        "ddr -type read -address 0x400002c0 -len 2",
    ]


@pytest.mark.parametrize("raises", [False, True])
@pytest.mark.parametrize("response", ["DECERR", "SLVERR"])
def test_inject_stops_at_a_refused_write(
    tmp_path: Path, response: str, raises: bool
) -> None:
    """A refused injection write ends the injection before DDR is written."""
    # Vivado keeps a response on the master, not on the transaction, and
    # get_property shows what refresh_hw_axi last read.
    output = run_tcl(
        tmp_path,
        """
proc get_hw_axis {name} {return $name}
proc get_hw_axi_txns {name} {return $name}
proc create_hw_axi_txn {name axi args} {
    puts "$axi $args"
    set ::type($name) [dict get $args -type]
}
proc run_hw_axi {name} {
    if {$::type($name) eq "read"} {
        set ::core(STATUS.RRESP) OKAY
        return
    }
    set ::core(STATUS.BRESP) RESPONSE
    if {RAISES} {error "AXI transaction write error condition"}
}
proc refresh_hw_axi {axi} {array set ::shown [array get ::core]}
proc delete_hw_axi_txn {name} {}
proc get_property {prop object} {
    if {![string match STATUS.* $prop]} {return 00000001}
    if {$object ne "ddr"} {error "no $prop on $object"}
    return $::shown($prop)
}
if {![catch {x3_inject ddr 0xbfffffc0 ce a55aa55a} message]} {error "not refused"}
puts $message
""".replace("RESPONSE", response).replace("RAISES", str(int(raises))),
    )
    lines = output.splitlines()
    assert lines[:2] == [
        "ddr -type read -address 0x40000008 -len 1",
        "ddr -type write -address 0x40000300 -len 1 -data 00000001",
    ]
    assert lines[2].startswith(
        f"Refused write of 0x40000300: response '{response}' from ddr"
    )
    assert ("--no-rvy" in lines[2]) == (response == "DECERR")
    assert not any("-len 16" in line for line in lines)


def test_ffa_reference_lines(tmp_path: Path) -> None:
    """Derive each raw reference from the component geometry."""
    output = run_tcl(tmp_path, 'dict for {pa raw} $x3::lines {puts "$pa $raw"}')
    lines = {
        int(pa, 16): int(raw, 16) for pa, raw in map(str.split, output.splitlines())
    }
    assert {
        0x80000000,
        0x80000040,
        0x80000080,
        0x80000200,
        0x80010000,
        0xBFFFFFC0,
    } <= lines.keys()
    for pa, raw in lines.items():
        row, col_bank = divmod((pa - 0x80000000) // 64, 1024)
        column, bank = divmod(col_bank, 8)
        assert (
            raw
            == (1 << 56) + (row << 24) + (column << 11) + ((bank % 2) << 2) + bank // 2
        )


def test_capture_records_and_lost_events(tmp_path: Path) -> None:
    """Reject torn addresses and allow each loss only in its own timing sweep."""
    run_tcl(
        tmp_path,
        """
proc reject {body} {
    if {![catch {uplevel 1 $body}]} {error "false pass: $body"}
}
set a 0x80000040
set b 0xbfffffc0
set start [x3::decode {X3ECC Q 0 0 0 0 0 10 20 30 0 0 0 81000000 1 0} Q 0]
set ce [x3::decode {X3ECC R 80000040 1 0 0 11 11 20 30 0 0 80000040 81000000 9 0} R $a]
set one [dict create status 0 cfa 0 ufa 0 count 1]
x3::verify ce $a $start $ce $one 0
reject {x3::verify ce $a $start [dict replace $ce ca 0x80000000] $one 0}
reject {x3::verify ce $a $start $ce [dict replace $one count 0] 0}
set ue [x3::decode {X3ECC R bfffffc0 1 1 bfffffc0 26 10 21 31 0 704 0 bfffffc0 9 0} R $b]
set raw [dict replace $one status 1 ufa 0x0100003fff03f807]
x3::verify ue $b $start $ue $raw 1
foreach {field wrong} {ua 0xbf000040 ua 0x80000000 ua 0 tval 0 traps 0 axi 0x706 axi 0x2004 rd 0x30 status 6} {
    reject {x3::verify ue $b $start [dict replace $ue $field $wrong] $raw 1}
}
x3::check_split 0x01000000 0xff03f807
x3::check_split 0x0100003f 4
reject {x3::check_split 0x0100003f 0x0003f807}
foreach mixed {0x01000000ff03f807 0x0100003f00000004 0 0x3fff03f807} {
    reject {x3::verify ue $b $start $ue [dict replace $raw ufa $mixed] 1}
}
set pair [dict replace $ue status 0x37 reads 2 ce 17 ca $a]
x3::verify ce_ue $b $start $pair $raw 0
set same [dict replace $pair status 0x15 ua 0x81000000 ue 32]
set next [dict replace $pair status 0x17 ua 0x81000000]
set empty [dict replace $one status 1]
foreach sample [list $same $next] ctrl [list $one $empty] result {same_candidate next_candidate} {
    if {[x3::verify ce_ue $b $start $sample $ctrl 0 1] ne $result} {error $result}
    reject {x3::verify ce_ue $b $start $sample $ctrl 0}
    reject {x3::verify ce_ue $b $start [dict replace $sample ua 0x80000000] $ctrl 0 1}
    reject {x3::verify ce_ue $b $start [dict replace $sample status 0x37] $ctrl 0 1}
    reject {x3::verify ce_ue $b $start [dict replace $sample axi 0] $ctrl 0 1}
}
set lost [dict replace $ce reads 2]
set both [dict replace $lost ce 18]
set two [dict replace $one count 2]
foreach sample [list $both [dict replace $both ca $b] $lost] \
        ctrl [list $one $two $one] result {before after rewrite_candidate} {
    if {[x3::verify ce_ce $b $start $sample $ctrl 127 1] ne $result} {error $result}
}
reject {x3::verify ce_ce $b $start $lost $one 127}
reject {x3::verify ce_ce $b $start $lost $two 127 1}
x3::verify ce_ce $b $start [dict replace $lost ca $b] $one 127 1
reject {x3::verify ce_ce $b $start [dict replace $lost ca 0x80ffffc0] $one 127 1}
reject {x3::verify split $a $start [dict replace $both ca 0x80ffffc0] $two 0}
reject {x3::decode {X3ECC R bad reply} R 0}
""",
    )


def test_capture_threshold_and_stable_stream(tmp_path: Path) -> None:
    """Cross the 128 threshold and check repeated count rewrites."""
    run_tcl(
        tmp_path,
        """
set a 0x80000040
set current [dict create status 0 ce 0 ue 0 polls 1 ca 0 ua 0 rd 0 wr 0 axi 0 traps 0 tval 0]
set ctrl [dict create count 0 status 0 cfa 0 ufa 0]
foreach kind {clean train ce ce stream} reads {1 127 1 1 255} prior {0 0 127 1 2} \
        residual {0 127 1 2 3} total {0 127 128 129 384} {
    set previous $current
    dict incr current polls
    if {$kind ne "clean"} {dict set current ca $a; dict set current status 17}
    dict set current reads $reads
    dict set current ce $total
    dict set ctrl count $residual
    x3::verify $kind $a $previous $current $ctrl $prior
    if {![catch {x3::verify $kind $a $previous $current [dict replace $ctrl count 255] $prior}]} {
        error "missed stuck count"
    }
}
""",
    )
