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

"""Exercise native handoff guards with external temporary fixtures."""

import subprocess
import sys

import pytest

from fpga.ooc import manifest as mf
from fpga.ooc import pair


@pytest.mark.parametrize("key", pair.EXITS)
def test_nonzero_exit(tmp_path, key):
    """Preserve the producer status even in the presence of a success marker."""
    out = tmp_path / "exits.json"
    status = dict.fromkeys(pair.EXITS, 0)
    out.write_bytes(mf.canonical(status))
    (tmp_path / "COMPLETE").touch()
    assert pair.check_exits(tmp_path, "verify") == status
    with pytest.raises(ValueError, match="stale"):
        pair.check_exits(tmp_path, "discover")
    out.write_bytes(mf.canonical(status | {key: 124}))
    with pytest.raises(ValueError, match=key):
        pair.check_exits(tmp_path, "verify")
    out.write_bytes(mf.canonical(status))
    assert pair.check_exits(tmp_path, "verify") == status


def test_json_and_paths(tmp_path):
    """Reject duplicate JSON fields, symlinks, absolute paths and escapes."""
    file = tmp_path / "input"
    file.write_text('{"key": 1, "key": 0}')
    with pytest.raises(ValueError, match="duplicate"):
        mf.read_json(file)
    (tmp_path / "alias").symlink_to(file)
    for name in ("alias", "../x", str(file), "a/../input", "./input"):
        with pytest.raises(ValueError):
            mf.local(tmp_path, name)


def test_memory_tokens(tmp_path):
    """Require exact 86-bit padding, row addresses and full tokens."""
    path = tmp_path / "word"
    path.write_text("@00000001\n" + "3" + "f" * 21)
    assert mf.memory(path, 86, 2) == {1: (1 << 86) - 1}
    for data in [
        "@2\n" + "0" * 22,
        "f" * 22,
        "x" * 22,
        "0" * 21,
        "0" * 22 + " @0 " + "0" * 22,
    ]:
        path.write_text(data)
        with pytest.raises(ValueError):
            mf.memory(path, 86, 2)


def test_program_word_alignment(tmp_path):
    """A final compressed instruction still needs a full word in the memory file."""
    image = tmp_path / "sw.mem"
    image.write_text("@0000033B\nBF7D\n")
    with pytest.raises(ValueError, match="width"):
        mf.memory(image, 32, 65536)
    image.write_text("@0000033B\n0000BF7D\n")
    assert mf.memory(image, 32, 65536) == {0x33B: 0xBF7D}


def test_images(tmp_path):
    """Check all 24 copies, the instruction bank layout and same-size substitutions."""
    root = mf.HERE.parents[1]
    source = tmp_path / "source"
    source.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    # Doubleword addresses are row indices in each instruction bank.
    # Include both sides of the high row bit and the data-only boundary.
    rows = {
        0: 0xABCDEF01_12345678,
        **{i + 1: (1 << (i + 32)) | (1 << (31 - i)) for i in range(32)},
        0x1FFF: 0x00000040_00000400,
        0x2000: 0x80000080_00008000,
        0x3FFF: 0xFFFFFFFF_55555555,
        0x4000: 0x76543210_FEDCBA98,
        0x7FFF: 0x01234567_89ABCDEF,
    }
    words = "".join(
        f"@{2 * i:08x}\n{value & 0xFFFFFFFF:08x} {value >> 32:08x}\n"
        for i, value in rows.items()
    )
    doubles = "".join(f"@{i:08x}\n{value:016x}\n" for i, value in rows.items())
    (source / "sw.mem").write_text(words)
    (source / "sw64.mem").write_text(doubles)
    cmd = [
        sys.executable,
        "-B",
        root / "sw/common/generate_imem_predecode_init.py",
        source / "sw.mem",
        "--image-words",
        "65536",
    ]
    for stem in mf.STEMS:
        for parity in ("even", "odd"):
            cmd.extend(
                [
                    f"--{parity}-{stem.replace('_', '-')}",
                    source / f"sw_imem_{parity}_{stem}.mem",
                ]
            )
    subprocess.run(cmd, check=True)
    width = 86 if mf.capabilities(root)[0].has_pairing else 80
    (out / "sw64.mem").write_text("@00000000\n0000000000000000\n")  # stale copy
    names = mf.images(root, source, out, width)
    expected = {p.name for p in source.iterdir()}
    assert len(names) == len(expected) == 24
    assert set(names) == {p.name for p in out.iterdir()} == expected
    for name in names:
        assert (out / name).read_bytes() == (source / name).read_bytes()

    # The receiver regenerates the files with the same tool as the sender.
    # Reassemble each word independently using the instruction port layout.
    hot_bits = (6, 7, 10, 15)
    cold_bits = [bit for bit in range(32) if bit not in hot_bits]
    positions = (*cold_bits, *hot_bits)
    for shift, bank in ((0, "even"), (32, "odd")):
        cold = (out / f"sw_imem_{bank}_cold.mem").read_text().split()
        hot = (out / f"sw_imem_{bank}_frontend_hot.mem").read_text().split()
        assert len(cold) == len(hot) == 16384
        for i, (c, h) in enumerate(zip(cold, hot, strict=True)):
            value = int(c, 16) | (int(h, 16) << 28)
            word = sum(((value >> j) & 1) << bit for j, bit in enumerate(positions))
            assert word == (rows.get(i, 0) >> shift) & 0xFFFFFFFF, (bank, i, c, h)

    side = source / "sw_imem_even_sideband.mem"
    text = side.read_text()
    side.write_text(text[:-2] + ("0" if text[-2] != "0" else "1") + "\n")
    with pytest.raises(ValueError, match="reconstruction"):
        mf.images(root, source, out, width)
    side.write_text(text)
    (source / "sw64.mem").write_text(
        doubles.replace("abcdef0112345678", "12345678abcdef01")
    )
    with pytest.raises(ValueError, match="byte order"):
        mf.images(root, source, out, width)


def test_pair_deltas():
    """A reviewed source delta cannot silently change the rate or clocks."""
    base = dict(
        shape=dict(
            div=1,
            split=False,
            dual=False,
            por=False,
            width=256,
            beat=64,
            misses=8,
            trap=False,
            strict=False,
            ddr=30,
        ),
        top="h7_bus",
        plan=dict(elf="program", image_hashes={"sw.mem": "hash"}),
        effective=dict(sideband=80),
        build=mf.BUILD,
        harness="h",
        revision="a",
    )
    candidate = base | {"revision": "b"}
    pair.compared(base, candidate, ["/revision"])
    with pytest.raises(ValueError):
        pair.compared(base, candidate, [])
    for field, value in (("elf", "changed"), ("image_hashes", {"sw.mem": "different"})):
        with pytest.raises(ValueError, match="different"):
            pair.compared(
                base, candidate | dict(plan=base["plan"] | {field: value}), []
            )
    for axis, value in (("div", 2), ("split", True), ("dual", True)):
        with pytest.raises(ValueError):
            pair.compared(
                base,
                candidate | dict(shape=base["shape"] | {axis: value}),
                ["/revision", "/shape/" + axis],
            )


def test_calibration_gate(tmp_path):
    """Run both constrained signatures through a synthetic Tcl command adapter."""
    script = tmp_path / "fixture.tcl"
    script.write_text(
        f"source {{{mf.HERE}/calibration.tcl}}\n"
        + r"""
set has_keys 1
proc get_cells {args} {return src50}
proc get_clocks {args} {return clk}
proc get_property {field path} {return clk}
proc get_nets {args} {return page}
proc get_pins {args} {return [lindex $args end]}
proc get_timing_paths {args} {
    if {[llength [lsearch -all -exact $args -through]]!=4 ||
        "-no_report_unconstrained" ni $args || "-setup" ni $args} {error "bad query"}
    if {[string match "*uncached*" $args]} {return $::normal}
    return $::cached
}
proc report_timing {args} {return detail}
rename calibration_arm validate
proc calibration_arm {arm args} {lappend ::seen $arm}
set normal p
set cached p
set seen {}
historical_fetch
if {$seen ne "cached normal"} {error "arm omission"}
file delete SIGNATURE
foreach key {cached normal} {
    foreach n {{} {p p}} {
        set $key $n
        if {![catch historical_fetch err] || ![string match "missing or saturated*" $err]} {error $err}
        set $key p
    }
}
foreach arm {cached normal} end {{cached_fetch/slot_line_q_reg[0][0]/CE} uncached_fetch/window_ready_q_reg/D} {
    foreach v {0 -0.0 0.1 Inf NaN -1e9999 bad {}} {
        if {![catch {validate $arm {pc_q_reg[50]/C} $end clk clk 3.103 $v none} err] ||
          ![regexp {number|sign} $err]} {error "bad value $v $err"}
    }
    foreach bad {{pc_q_reg[5]/C} {ask_pa1_q[12]/Q}} {
        if {![catch {validate $arm $bad $end clk clk 3.103 -0.1 none} err] ||
            ![string match "wrong endpoints*" $err]} {error $err}
    }
}
"""
    )
    subprocess.run(["tclsh", script], cwd=tmp_path, check=True)


def test_instrument_receipts():
    """Only the intended failures with intact competitors earn control credit."""
    baseline = dict(
        digest="a" * 64, exit=0, diagnostics=[], preserved=["winner", "min"]
    )
    records = {}
    for name, codes in (
        ("dead_branch", ["DEAD_CONSUMER"]),
        ("lost_load", ["DEAD_CONSUMER"]),
        ("setup_cut", ["UNAPPROVED_SETUP_EXCEPTION", "MISSING_RESTRICTED_MAX"]),
        ("other_launch", ["WRONG_LAUNCH"]),
        ("removed_launch", ["WRONG_LAUNCH"]),
        ("other_arc", ["WRONG_ORDERED_ARC"]),
        ("ignored_option", ["EFFECTIVE_OWNER_MISMATCH"]),
    ):
        mutant = baseline | dict(exit=1, digest="b" * 64, diagnostics=codes)
        records[name] = dict(
            key="stage-bit",
            changes=[name],
            baseline=baseline,
            restored=baseline,
            mutant=mutant,
        )
    pair.check_controls(records)
    cut = records["setup_cut"]
    for mutation in (
        dict(exit=124),
        dict(preserved=["winner"]),
        dict(diagnostics=["UNAPPROVED_SETUP_EXCEPTION"]),
        dict(diagnostics=["bad hash"]),
        dict(digest=baseline["digest"]),
    ):
        with pytest.raises(ValueError):
            pair.check_controls(
                records | {"setup_cut": cut | {"mutant": cut["mutant"] | mutation}}
            )
    for change in (
        dict(changes=[]),
        dict(changes=["one", "two"]),
        dict(restored=baseline | dict(exit=1)),
    ):
        with pytest.raises(ValueError):
            pair.check_controls(records | {"setup_cut": cut | change})
    pair.check_controls(records)


def test_watch_reports(tmp_path):
    """A count-preserving swap cannot hide behind an intact native summary."""
    (tmp_path / "probes").mkdir()
    report = tmp_path / "probes/000000001.rpt"
    report.write_text("Source: live/C\ncapture/D\n")
    (tmp_path / "watches.tsv").write_text(
        "\t".join(["header"] * 10)
        + "\nfetch.max\tlive/C\tcapture/D\t.5\tsys\tsys\t2\t1\t2\t3\n"
    )
    inventory = tmp_path / "inventory.tsv"
    inventory.write_text("group\tmin\tmatched\ttimed\tsync\nfetch.max\t1\t1\t1\t1\n")
    assert len(pair.watch_values(tmp_path)) == 1
    report.write_text("Source: held/C\ncapture/D\n")
    with pytest.raises(ValueError, match="unbound watch"):
        pair.watch_values(tmp_path)
    report.write_text("Source: live/C\ncapture/D\n")
    inventory.write_text("group\tmin\tmatched\ttimed\tsync\nfetch.max\t2\t2\t2\t2\n")
    with pytest.raises(ValueError, match="watch populations"):
        pair.watch_values(tmp_path)


def test_comparison_successors():
    """Accept reviewed splits or mergers while rejecting vanished alternatives."""
    a = ("fetch.max", "sys", "sys", "original/D")
    b = (*a[:3], "replica/D")
    c = (*a[:3], "merged/D")
    d = (*a[:3], "fresh/D")
    old = {a: 1, b: 2}
    new = {c: 3, d: 4}
    relation = dict(candidate=c, predecessors=[a, b], proof="e" * 64)
    extra = dict(candidate=d, predecessors=[], proof="f" * 64)
    assert pair.align_watches(old, new, [relation, extra]) == {c: 2, d: 0}
    for records in (
        [],
        [relation],
        [relation, extra, extra],
        [relation | dict(predecessors=[a]), extra],
        [relation | dict(proof="-"), extra],
    ):
        with pytest.raises(ValueError):
            pair.align_watches(old, new, records)
    for bad in (
        ("fetch.min", "sys", "sys", "original/D"),
        ("fetch.max", "core", "sys", "original/D"),
    ):
        with pytest.raises(ValueError, match="incompatible"):
            pair.align_watches(
                {bad: 1, b: 2}, new, [relation | dict(predecessors=[bad, b]), extra]
            )
