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

"""Case membership, immutable staging, capability and external edit controls."""

import re
from dataclasses import asdict, replace
from functools import cache
from types import SimpleNamespace

import pytest

from fpga.ooc import manifest as mf
from fpga.ooc.variants import (
    OPTIONS,
    MATRIX_OPTIONS,
    Case,
    Features,
    comparisons,
    controls,
    focused,
    matrix,
)

ROOT = mf.HERE.parents[1]
EVERY = Features(**dict.fromkeys(asdict(Features()), True))


def test_matrix():
    """Keep the two 33-pair passes separate with the complete h7 cross product."""
    cases = list(matrix())
    assert len(set(cases)) == 66
    for div, part in ((2, cases[:33]), (1, cases[33:])):
        assert {c.div for c in part} == {div}
        assert [c.h for c in part[:8]] == [1, 2, 3, 4, 5, 6, 7, 7]
        assert len({(c.split, c.dual, c.por) for c in part if c.h == 7}) == 8
        assert len({(c.misses, c.beat) for c in part if c.h == 4}) == 10
        assert {c.ddr for c in part if c.strict} == {30, 31}
        assert {c.ddr for c in part if c.trap} == {30, 31}
    f = Features(**dict.fromkeys(asdict(Features()), True))
    variants = list(controls(Case(4), f))
    assert len(set(variants)) == 3 * 3 * 2 * 4 * 2 * 7
    for case in variants:
        defs, params = case.flags(f)
        assert params["N_PREFETCH"] == 3
        assert ("FROST_L1D_PROBE_FILTER=0" in defs) == (case.probe == 0)
        assert params.get("V_FILL") == case.fill
    assert {c.fill for c in variants} == {None, 0, 3, 6}


@pytest.mark.parametrize(
    "case",
    [
        Case(0),
        Case(1, div=0),
        Case(1, div=True),
        Case(7, dual=2),
        Case(2, por=True),
        Case(4, split=True),
        Case(6, trap=True),
        Case(4, strict=True),
        Case(1, keys=1),
        Case(1, keys=2),
        Case(3, fill=6, cross=0),
        Case(4, prefetch=6),
        Case(4, probe=0),
        Case(3, any_free=0),
        Case(6, overlap=0),
        Case(5, width=64),
        Case(4, misses=7),
        Case(2, beat=32),
        Case(1, pairing=0),
        Case(7, ddr=32),
    ],
)
def test_rejected(case):
    """Reject inactive, unsupported and incorrectly typed settings."""
    with pytest.raises(ValueError):
        case.flags(Features())


@pytest.mark.parametrize(
    "options,expected",
    [
        ({}, []),
        ({"rolling": 0}, ["FROST_VEC_FP_ROLLING=0"]),
        ({"rolling": 1}, ["FROST_VEC_FP_ROLLING=1"]),
        ({"dot_pair": 0}, ["FROST_DOT_FP_PAIR=0"]),
        ({"dot_pair": 1}, ["FROST_DOT_FP_PAIR=1"]),
        (
            {"bf16": 0},
            ["FROST_ZFBFMIN=0", "FROST_VECTOR_ZVFBFMIN=0", "FROST_VECTOR_ZVFBFWMA=0"],
        ),
        (
            {"bf16": 1},
            ["FROST_ZFBFMIN=0", "FROST_VECTOR_ZVFBFMIN=1", "FROST_VECTOR_ZVFBFWMA=0"],
        ),
        (
            {"rolling": 1, "bf16": 2, "bf16_rolling": 1},
            [
                "FROST_VEC_FP_ROLLING=1",
                "FROST_ZFBFMIN=1",
                "FROST_VECTOR_ZVFBFMIN=1",
                "FROST_VECTOR_ZVFBFWMA=1",
                "FROST_VECTOR_BF16_ROLLING=1",
            ],
        ),
    ],
)
def test_option_defines(options, expected):
    """A requested option adds its own macros and changes nothing else."""
    defines, params = Case(6).flags(EVERY)
    assert Case(6, **options).flags(EVERY) == (defines + expected, params)


def test_options_match_the_board_build():
    """The options use the board build's switches, and BF16 rows the RTL accepts."""
    from fpga.build.build_reports import FP_SWITCHES
    from fpga.common.bf16 import Profile

    macros = [
        macro for option in (OPTIONS | MATRIX_OPTIONS).values() for macro in option
    ]
    # These have no option here. Zvfh is on by default alongside the three BF16 ISA switches.
    other = [
        "FROST_VECTOR_DOT4",
        "FROST_VECTOR_ZVFH",
        "FROST_VEC_EARLY_LOAD",
        "FROST_VEC_STRIDE_SPAN",
        "FROST_VEC_FAST_TURN",
        "FROST_VEC_SUM_UNIT",
    ]
    assert sorted([*macros, *other]) == sorted(FP_SWITCHES)
    for level, rolling in ((0, None), (1, None), (1, 1), (2, 0), (2, 1)):
        defines, _ = Case(6, bf16=level, bf16_rolling=rolling).flags(EVERY)
        settings = dict(
            d.split("=") for d in defines if d.startswith("FROST_") and "=" in d
        )
        profile = Profile.from_env(settings, vector=True)
        assert profile.row == ("000", "010", "111")[level]
        assert profile.rolling == (level != 0 if rolling is None else bool(rolling))


@pytest.mark.parametrize("h", [h for h in range(1, 10) if h != 6])
@pytest.mark.parametrize("option", OPTIONS)
def test_options_belong_to_h6(h, option):
    """No other cut accepts an option, even with BF16 also requested."""
    for value in (0, 1):
        for extra in ({}, {"bf16": 1}):
            with pytest.raises(ValueError, match="unsupported"):
                Case(h, **{**extra, option: value}).flags(EVERY)


@pytest.mark.parametrize(
    "options,missing",
    [
        # The source does not read the macro.
        ({"rolling": 1}, "has_rolling"),
        ({"rolling": 0}, "has_rolling"),
        ({"dot_pair": 1}, "has_dot_pair"),
        ({"bf16": 1}, "has_bf16"),
        ({"bf16": 1, "bf16_rolling": 1}, "has_bf16"),
        # Unsupported execution widths.
        ({"rolling": 1, "width": 128}, None),
        ({"rolling": 0, "width": 128}, None),
        ({"dot_pair": 1, "width": 128}, None),
        ({"bf16": 1, "bf16_rolling": 1, "width": 128}, None),
        # BF16 rolling needs the conversions.
        ({"bf16_rolling": 0}, None),
        ({"bf16_rolling": 1}, None),
        ({"bf16": 0, "bf16_rolling": 1}, None),
        # Values and types.
        ({"rolling": 2}, None),
        ({"dot_pair": -1}, None),
        ({"bf16": 3}, None),
        ({"rolling": True}, None),
        ({"bf16": "1"}, None),
    ],
)
def test_options_rejected(options, missing):
    """Refuse an option that would be ignored, or that has no such value."""
    features = replace(EVERY, **{missing: False}) if missing else EVERY
    with pytest.raises(ValueError):
        Case(6, **options).flags(features)


def test_option_capabilities(monkeypatch):
    """A source supports an option only when it reads every one of its macros."""
    filelist = mf.filelist
    package = mf.NARROW[0]
    rolling = "`ifdef FROST_VEC_FP_ROLLING"
    pair = f"`ifdef FROST_DOT_FP_PAIR\n`endif\n{rolling}"

    def supported(path, old, new):
        def edited(root, h):
            sources, incdirs, files = filelist(root, h)
            assert files[path].count(old) == 1
            return sources, incdirs, files | {path: files[path].replace(old, new)}

        monkeypatch.setattr(mf, "filelist", edited)
        f = mf.capabilities(ROOT)[0]
        return f.has_rolling, f.has_dot_pair, f.has_bf16

    actual = supported(mf.VEC_PKG, rolling, rolling)
    assert actual[0] and actual[2]
    assert supported(mf.VEC_PKG, rolling, f"// {rolling}") == (False, *actual[1:])
    assert supported(mf.VEC_PKG, rolling, pair)[1]
    for macro in (*OPTIONS["bf16"], *OPTIONS["bf16_rolling"]):
        line = f"`ifdef {macro}"
        assert supported(package, line, f"{line}_X") == (*actual[:2], False)


def test_substitutions():
    """Only a single named instance may acquire the buried override."""
    for name, case, old, instance, new in (
        (
            "if_stage.sv",
            Case(3, keys=1),
            ".PA_COPY_HOLD(1'b1)",
            "u_immu",
            ".FETCH_PAGE_KEYS(1)",
        ),
        (
            "vec_unit.sv",
            Case(4, any_free=0),
            ".PREDECODED_MASK(1'b1)",
            "u_vmu",
            ".ANY_FREE(0)",
        ),
        (
            "coherent_hart_cache.sv",
            Case(4, overlap=0),
            ".SIM_FAST_MAINT(SIM_FAST_MAINT)",
            "l1d",
            ".WRITE_OVERLAP(0)",
        ),
    ):
        body = f"{old}\n  ) {instance} ("
        changed = case.edit(name, body)
        assert new in changed
        for bad in ("", body + body, changed, body.replace(instance, "other")):
            with pytest.raises(ValueError):
                case.edit(name, bad)
    assert "1'b0" in Case(1, pairing=0).edit(
        "riscv_pkg.sv", "localparam bit PairBranchFallthrough = 1'b1;"
    )


def test_filelist_and_lock(tmp_path):
    """Compare the full ordered lists and retain the live header dependencies."""
    f, _, records = mf.check_lock(ROOT, mf.HERE / "interfaces.lock")
    for h, count in (
        (1, 5),
        (2, 222 + f.has_filter + 6 * f.has_rvy),
        (7, 313 + f.has_reset_hold + f.has_filter + 7 * f.has_rvy),
    ):
        src, inc, files = mf.filelist(ROOT, h)
        assert len(src) == len(set(src)) == count
        if h == 1:
            assert src == mf.NARROW and not inc
        else:
            assert inc == ["hw/rtl/lib/cache"]
            assert "hw/rtl/lib/cache/coherence_types.svh" in files
    assert len(records) > 104
    lock = tmp_path / "interfaces.lock"
    lock.write_text(
        (mf.HERE / "interfaces.lock").read_text().replace(records["immu"][1], "0" * 64)
    )
    with pytest.raises(ValueError, match="review interface immu"):
        mf.check_lock(ROOT, lock)
    path = tmp_path / "hw/rtl/frost.f"
    path.parent.mkdir(parents=True)
    path.write_text("-f frost.f\n")
    with pytest.raises(ValueError, match="recursive"):
        mf.filelist(tmp_path, 7)
    path.write_text("$(ROOT)/hw/rtl/../../secret.sv\n")
    with pytest.raises(ValueError):
        mf.filelist(tmp_path, 7)


def staged_case(out, c):
    """Stage a view and return the case record a default plan writes for it."""
    f, modules, _ = mf.check_lock(ROOT, mf.HERE / "interfaces.lock")
    plan = mf.stage(ROOT, out, c, f, modules)
    plan["images"] = []
    lock = mf.HERE / "interfaces.lock"
    (out / lock.name).write_bytes(lock.read_bytes())
    case = dict(
        format=2,
        top=c.top,
        shape=asdict(c),
        capabilities=asdict(f),
        plan=plan,
        receiver=dict(
            revision="a" * 40,
            tree="b" * 40,
            parents=[],
            inputs=mf.hashes(ROOT, mf.filelist(ROOT, c.h)[0]),
        ),
        role="trial",
        comparison="fixture",
        side="candidate",
        harness="a" * 64,
        lock=mf.digest(lock.read_bytes()),
        build=mf.BUILD,
        effective=c.effective(f),
        period=mf.PERIOD[c.div],
    )
    case["id"] = f"h{c.h}-div{c.div}-" + mf.digest(mf.canonical(case))
    return case


def test_projection(tmp_path):
    """Recompute every preflight scalar even after a stale file has been rehashed."""
    c = Case(1, trap=True)
    case = staged_case(tmp_path, c)
    plan = case["plan"]
    approval = mf.freeze(tmp_path, case, "discover")
    assert mf.inventory(tmp_path, approval)[0] == case
    assert (tmp_path / "settings").read_text().splitlines() == [
        "2",
        "1",
        c.top,
        "0",
        "0",
        "0",
        "1",
        str(int(case["capabilities"]["has_reset_hold"])),
    ]
    for name in (
        "settings",
        "action",
        "variant",
        "sources",
        "defines",
        "ports",
        "generics",
        "rtl/h1_fetch.sv",
    ):
        path = tmp_path / name
        original = path.read_bytes()
        path.write_bytes(original + b"\n")
        with pytest.raises(ValueError, match="changed input"):
            mf.inventory(tmp_path, approval)
        path.write_bytes(original)
    bad = {
        **case,
        "plan": {
            **plan,
            "defines": [*plan["defines"], "FROST_DDR_CAPACITY_LOG2_BYTES=31"],
        },
    }
    with pytest.raises(ValueError, match="flags"):
        mf.projections(bad, "discover")
    for axis in ("dual", "div"):
        partial = asdict(c)
        del partial[axis]
        with pytest.raises(ValueError, match="missing fields"):
            mf.projections({**case, "shape": partial}, "discover")
    with pytest.raises(FileExistsError):
        mf.fresh(tmp_path, ROOT)
    with pytest.raises(ValueError):
        mf.fresh(ROOT / "generated", ROOT)


def test_capability_and_rate_identity():
    """Keep default, implicit, absent and non-consuming cases distinct."""
    f = Features(has_pairing=True, has_filter=True, has_reset_hold=True)
    for state in (0, 1):
        c = Case(1, pairing=state)
        assert "OOC_R2" in c.flags(f)[0]
        assert c.effective(f)["pairing"] == "na"
    c = Case(7)
    assert c.effective(f)["reset_hold"] == 0
    assert replace(c, split=True).effective(f)["reset_hold"] == 1
    assert c.effective(Features())["probe"] == "absent"
    assert (
        c.effective(f)["probe"] == 2 and replace(c, probe=0).effective(f)["probe"] == 0
    )
    assert c.frequency == 322265625 and replace(c, div=2).frequency == 322265625 // 2


@pytest.mark.parametrize("depth", [8, 16])
def test_return_stack_depth(depth):
    """Stack depth changes the h8 packed totals and no other view or port count."""
    package = (ROOT / mf.NARROW[0]).read_text()
    text, count = re.subn(r"\bRasDepth = \d+;", f"RasDepth = {depth};", package)
    assert count == 1 and mf.return_stack_depth(text) == depth
    other = text.replace(f"RasDepth = {depth};", "RasDepth = 32;")
    for bad in ("", text + text, other):
        with pytest.raises(ValueError, match="return stack depth"):
            mf.return_stack_depth(bad)
    # A comment that names the other depth declares nothing.
    for comment in ("// RasDepth = 16;\n", "/* RasDepth = 16; */\n"):
        assert mf.return_stack_depth(comment + text) == depth
        with pytest.raises(ValueError, match="return stack depth"):
            mf.return_stack_depth(comment)
    # The fetch view's totals at each depth.
    assert mf.expected_counts(Case(8), Features()) == (67, 35, 1966, 1629)
    assert mf.expected_counts(Case(8), Features(has_deep_ras=True)) == (
        67,
        35,
        1968,
        1633,
    )
    # The pointer and the count each gain a bit in every packet.
    extra = depth // 16
    for h in range(1, 10):
        shallow = mf.expected_counts(Case(h), Features())
        counts = mf.expected_counts(Case(h), Features(has_deep_ras=depth == 16))
        inputs, outputs = (2 * extra, 4 * extra) if h == 8 else (0, 0)
        assert counts == (*shallow[:2], shallow[2] + inputs, shallow[3] + outputs)


@pytest.mark.parametrize(
    ("text", "depth"),
    [
        ("localparam int unsigned/**/RasDepth = 8;", 8),
        ('localparam string NAME = "//"; localparam RasDepth = 16;', 16),
        ('localparam string NAME = "/*"; localparam RasDepth = 16; // */', 16),
        ('localparam string NAME = "RasDepth = 8;"; localparam RasDepth = 16;', 16),
        ("localparam RasDepth = 1/**/6;", None),
        ('localparam string NAME = "RasDepth = 16;";', None),
    ],
)
def test_return_stack_depth_reads_sv_tokens(text, depth):
    """Recognize declarations with comments or strings next to the real tokens."""
    if depth is None:
        with pytest.raises(ValueError, match="return stack depth"):
            mf.return_stack_depth(text)
    else:
        assert mf.return_stack_depth(text) == depth


def test_fetch_view_address_widths():
    """Both indirect targets keep their Sv39 width across the two maps."""
    features = Features(has_deep_ras=True, has_ddr31_alias=True)
    assert mf.expected_counts(Case(8, ddr=30), features) == (67, 35, 1968, 1633)
    assert mf.expected_counts(Case(8, ddr=31), features) == (67, 35, 1968, 1639)
    legacy = replace(features, has_ddr31_alias=False)
    assert mf.expected_counts(Case(8, ddr=31), legacy) == (67, 35, 1968, 1633)


def test_archived_driver_rejects_unknown_bytes(tmp_path):
    """Never patch an unverified external driver."""
    driver = tmp_path / "driver"
    driver.write_text("close_project\n")
    with pytest.raises(ValueError, match="archived driver"):
        mf.calibration(SimpleNamespace(driver=driver, wrapper=driver), ROOT)


def test_full_comparisons():
    """Keep the port, its recovery, the original pricing parent and no-pair controls separate."""
    from fpga.ooc import pair
    from fpga.ooc.variants import comparisons

    rows = [r for c in matrix() for r in comparisons(c)]
    for i, row in enumerate(rows):
        row["id"] = str(i)
    required = pair.schedule(rows, True)
    assert len(required) == len(rows)
    c = Case(4)
    for mode in (0, 1, 2, None):
        label = "default" if mode is None else str(mode)
        for pairing in (0, 1):
            trial = replace(c, pairing=pairing, probe=mode)
            assert required[f"pair{pairing}-recovery-{label}", trial, trial] == (
                "port",
                "recovered",
            )
            assert required[
                f"pair{pairing}-cost-{label}", replace(trial, probe=None), trial
            ] == ("branch", "recovered")
            assert required[
                f"pair{pairing}-port-{label}", replace(trial, probe=None), trial
            ] == ("branch", "port")
        assert required[f"plain-cost-{label}", c, replace(c, probe=mode)] == (
            "translation",
            "plain-recovered",
        )
    with pytest.raises(ValueError, match="missing integration"):
        pair.schedule(rows[:-1], True)
    with pytest.raises(ValueError, match="duplicate"):
        pair.schedule([*rows, rows[-1]], True)
    with pytest.raises(ValueError, match="rate order"):
        pair.schedule(rows[::-1], True)


def test_focused_views():
    """Keep the two focused cuts outside the paired matrix and its comparisons."""
    cases = focused()
    assert [(c.h, c.div) for c in cases] == [(8, 2), (9, 2), (8, 1), (9, 1)]
    assert not set(cases) & set(matrix())
    for case in cases:
        case.validate(EVERY)
        assert not list(comparisons(case))
    fetch, cache = set(controls(Case(8), EVERY)), set(controls(Case(9), EVERY))
    assert {c.keys for c in fetch} == {None, 1, 2}
    assert {c.pairing for c in fetch} == {0, 1}
    assert {(c.probe, c.overlap) for c in fetch} == {(None, None)}
    assert {(c.keys, c.pairing) for c in cache} == {(None, None)}
    assert {c.probe for c in cache} == {None, 0, 1, 2}
    assert {c.overlap for c in cache} == {None, 0}
    assert "OOC_SERIAL_WRITE" in Case(9, overlap=0).flags(EVERY)[0]
    assert "OOC_SERIAL_WRITE" not in Case(9).flags(EVERY)[0]
    assert Case(8).flags(EVERY)[1] == Case(9).flags(EVERY)[1] == {}


@pytest.mark.parametrize(
    "case",
    [
        Case(8, width=128),
        Case(9, width=512),
        Case(8, trap=True),
        Case(9, strict=True),
        Case(9, split=True),
        Case(9, keys=1),
        Case(9, pairing=0),
        Case(8, probe=0),
        Case(8, overlap=0),
        Case(8, any_free=0),
        Case(9, any_free=0),
        Case(8, fill=6, cross=0),
        Case(9, misses=4),
        Case(10),
    ],
)
def test_focused_rejected(case):
    """A setting without a consumer in a focused cut fails, even on a full source."""
    with pytest.raises(ValueError):
        case.flags(EVERY)


@pytest.mark.parametrize("h", [8, 9])
def test_focused_stage(tmp_path, h):
    """Stage each focused view with its shell, sources and checks against the lock."""
    f, modules, _ = mf.check_lock(ROOT, mf.HERE / "interfaces.lock")
    c = Case(h)
    plan = mf.stage(ROOT, tmp_path, c, f, modules)
    assert plan["sources"][-1] == f"rtl/{c.top}.sv"
    assert plan["counts"] == list(mf.expected_counts(c, f))
    assert plan["edits"] == {}
    checks = mf.owner_checks(c, f, plan)
    assert ("coherence_l1d" in checks) == (h == 9)
    assert ("fetch_provider" in checks) == (h == 8)
    if h == 9:
        # The router's ready alone drives the L1D's response handshake.
        wrapper = (tmp_path / plan["sources"][-1]).read_text()
        view = mf.bare(mf.preprocess(wrapper, plan["defines"]))
        router = mf.connections(view, "data_mem_request_router_inst")
        ready = mf.connections(view, "l1d")["port", "i_read_ready"]
        assert ready == router["port", "o_cached_read_ready"]
        assert not [port for port in plan["ports"] if "fast_read" in port]
        pbmt = int(f.has_uncached_pbmt)
        keys = int(f.has_reply_keys)
        assert plan["counts"] == [
            n + pbmt for n in (65, 66 + keys, 1071, 4574 + 264 * keys)
        ]


@pytest.mark.parametrize("case", [Case(4, any_free=0), Case(7, any_free=1)])
def test_any_free_stage(tmp_path, case):
    """Stage an ANY_FREE view from the repository's sources.

    The override attaches to the last parameter of the memory unit's
    instance, so a parameter added after it would stop the variant.
    """
    f, modules, _ = mf.check_lock(ROOT, mf.HERE / "interfaces.lock")
    plan = mf.stage(ROOT, tmp_path, case, f, modules)
    (unit,) = plan["edits"]
    assert unit.endswith("/vec_unit.sv")
    assert f".ANY_FREE({case.any_free})" in (tmp_path / unit).read_text()


@pytest.mark.parametrize(
    "h,name,old,new",
    [
        (8, mf.HART, "provider_sel[0] = fetch_pa0_is_cached;", "provider_sel[0] = '0;"),
        (8, mf.HART, ".i_xret_retarget(1'b0)", ".i_xret_retarget(1'b1)"),
        (8, mf.HART, "|| debug_fetch_invalidate;", "|| debug_go;"),
        (8, mf.CPU, "o_pipeline_stall = 1'b0;", "o_pipeline_stall = stall_q;"),
        (9, mf.CPU, "lq_router_flush_all || i_fatal_stop", "lq_router_flush_all"),
        (9, mf.HART, "data_memory_address = cpu_", "data_memory_address = vec_"),
        (9, mf.FROST, "L1D_NUM_MSHR = 8,", "L1D_NUM_MSHR = 4,"),
        (8, mf.FROST, "NORMAL_FETCH_LINES = 256,", "NORMAL_FETCH_LINES = 128,"),
        (
            8,
            mf.PLATFORM,
            ".NORMAL_FETCH_LINES(NORMAL_FETCH_LINES),",
            ".NORMAL_FETCH_LINES(64),",
        ),
        (8, mf.HART, ".F1_OWNER_BYPASS(1'b1)", ".F1_OWNER_BYPASS(1'b0)"),
        # A string that quotes the statement does not stand in for it.
        (
            8,
            mf.CPU,
            "assign o_pipeline_stall = 1'b0;",
            "assign o_pipeline_stall = stall_q;\n"
            '  localparam string Hint = "assign o_pipeline_stall = 1\'b0;";',
        ),
        (8, mf.CPU, ".F1_OWNER_BYPASS(F1_OWNER_BYPASS)", ".F1_OWNER_BYPASS(1'b0)"),
        (
            8,
            mf.CPU,
            ".FAST_BTB_INDEX_BITS(FAST_BTB_INDEX_BITS),",
            ".FAST_BTB_INDEX_BITS(9),",
        ),
        (8, mf.CPU, ".i_instr_valid,", ".i_instr_valid(instr_valid_q),"),
        (9, mf.FROST, ".L2_WAYS(L2_WAYS),", ".L2_WAYS(8),"),
        (9, mf.PLATFORM, ".L1D_NUM_MSHR(L1D_NUM_MSHR),", ".L1D_NUM_MSHR(4),"),
        (9, mf.CPU_TOP, ".L1D_WAYS(L1D_WAYS),", ".L1D_WAYS(2),"),
        (
            9,
            mf.HART,
            ".CACHE_BYTES(L1_CACHE_BYTES),",
            ".CACHE_BYTES(L1_CACHE_BYTES / 2),",
        ),
        (9, mf.HART_CACHE, ".MISSES(L1D_MISSES),", ".MISSES(1),"),
        (
            9,
            mf.HART_CACHE,
            ".SIM_FAST_MAINT(SIM_FAST_MAINT)\n  ) l1d (",
            ".SIM_FAST_MAINT(SIM_FAST_MAINT), .WRITE_OVERLAP(1'b0)\n  ) l1d (",
        ),
        (9, mf.HART, ".VARIABLE_UNCACHED(1'b1),", ".VARIABLE_UNCACHED(1'b0),"),
        (9, mf.CPU, "!VARIABLE_UNCACHED && vec_unc_read_launch;", "vec_launch_q;"),
    ],
)
def test_focused_wiring_follows_sources(tmp_path, h, name, old, new):
    """A change to copied wiring stops the view until the template carries it."""
    c, view, defines = copy_guarded_sources(tmp_path, h)
    path = tmp_path / name
    body = path.read_text()
    assert old in body
    path.write_text(body.replace(old, new, 1))
    with pytest.raises(ValueError, match="differs from its source"):
        mf.glue(tmp_path, c, view, defines)


GUARDED_HEADER = "hw/rtl/lib/cache/coherence_types.svh"


@cache
def focused_view(h):
    """Render a focused view once for all the tests that check it for drift."""
    f, modules, _ = mf.check_lock(ROOT, mf.HERE / "interfaces.lock")
    c = Case(h)
    text, _, _, defines, _ = mf.render(c, f, modules)
    return c, mf.preprocess(text, defines), defines


def copy_guarded_sources(root, h):
    """Copy the sources and header that the drift check reads, and pass it once."""
    c, view, defines = focused_view(h)
    sources = (mf.HART, mf.CPU, mf.FROST, mf.PLATFORM, mf.CPU_TOP, mf.HART_CACHE)
    for source in (*sources, GUARDED_HEADER):
        path = root / source
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text((ROOT / source).read_text())
    mf.glue(root, c, view, defines)
    return c, view, defines


OVERRIDE = ".MISSES(L1D_MISSES),"


@pytest.mark.parametrize(
    "replacement,refusal",
    [
        # Synthesis drops the override.
        (f"`ifndef SYNTHESIS\n{OVERRIDE}\n`endif", "differs"),
        (f"`ifdef FORMAL\n{OVERRIDE}\n`endif", "differs"),
        (f"`ifdef SYNTHESIS\n.MISSES(1),\n`else\n{OVERRIDE}\n`endif", "differs"),
        (
            f"`ifdef FROST_VIVADO_SYNTH\n`ifndef SYNTHESIS\n{OVERRIDE}\n`endif\n`endif",
            "differs",
        ),
        # Synthesis reads the override.
        (f"`ifdef SYNTHESIS\n{OVERRIDE}\n`endif", None),
        (f"`ifdef FROST_VIVADO_SYNTH\n{OVERRIDE}\n`endif", None),
        (f"`ifndef SYNTHESIS\n.MISSES(1),\n`else\n{OVERRIDE}\n`endif", None),
        (
            "`ifdef FORMAL\n.MISSES(1),\n"
            f"`elsif SYNTHESIS\n{OVERRIDE}\n"
            "`elsif FROST_XILINX_PRIMS\n.MISSES(2),\n"
            "`else\n.MISSES(3),\n`endif",
            None,
        ),
        (
            f"`define LOCAL_SWITCH\n`ifdef LOCAL_SWITCH\n{OVERRIDE}\n`endif\n"
            "`undef LOCAL_SWITCH\n`ifdef LOCAL_SWITCH\n.MISSES(1),\n`endif",
            None,
        ),
        # A continued line belongs to the macro, not to the list.
        (f"`define SPARE \\\n.MISSES(1),\n{OVERRIDE}", None),
        (f"`define SPARE \\\n{OVERRIDE}", "differs"),
        # A header defines this name, or the conditional cannot be read.
        (f"`ifndef FROST_COHERENCE_TYPES_SVH\n{OVERRIDE}\n`endif", "unsupported"),
        (f"`ifdef (SYNTHESIS)\n{OVERRIDE}\n`endif", "unsupported"),
        (f"`ifdef SYNTHESIS\n{OVERRIDE}", "unterminated"),
        # A macro's name is its whole identifier.
        (f"`ifndef SYNTHESIS$OTHER\n.MISSES(1),\n`else\n{OVERRIDE}\n`endif", "differs"),
        (f"`ifdef SYNTHESIS$OTHER\n.MISSES(1),\n`else\n{OVERRIDE}\n`endif", None),
        (
            "`ifdef FORMAL\n.MISSES(1),\n"
            f"`elsif SYNTHESIS$OTHER\n{OVERRIDE}\n`else\n.MISSES(2),\n`endif",
            "differs",
        ),
        (f"`define SYNTHESIS$OTHER\n`ifdef SYNTHESIS$OTHER\n{OVERRIDE}\n`endif", None),
        (f"`define LOCAL$SWITCH\n`ifdef LOCAL\n{OVERRIDE}\n`endif", "differs"),
        (
            "`undef SYNTHESIS$OTHER\n"
            f"`ifndef SYNTHESIS\n.MISSES(1),\n`else\n{OVERRIDE}\n`endif",
            None,
        ),
        # A name that is not a simple identifier, or more on the line.
        (f"`ifdef SYNTHESIS;\n{OVERRIDE}\n`endif", "unsupported"),
        (f"`ifdef SYNTHESIS OTHER\n{OVERRIDE}\n`endif", "unsupported"),
        (
            f"`ifndef SYNTHESIS/**/OTHER\n{OVERRIDE}\n`else\n.MISSES(1),\n`endif",
            "unsupported",
        ),
        (f"`ifndef \\SYNTHESIS\n.MISSES(1),\n`else\n{OVERRIDE}\n`endif", "unsupported"),
        (f"`undef \\SYNTHESIS\n{OVERRIDE}", "unsupported"),
        (f"`define \\SYNTHESIS\n{OVERRIDE}", "unsupported"),
        (f"`define SPARE.x\n{OVERRIDE}", "unsupported"),
        (f"`ifdef SYNTHESIS\n{OVERRIDE}\n`else.x\n`endif", "unsupported"),
        (f"`ifdef SYNTHESIS\n{OVERRIDE}\n`endif SYNTHESIS", "unsupported"),
        (f"`ifdef SYNTHESIS\n{OVERRIDE}\n`endif$x", "unterminated"),
        # A conditional has one else, with no elsif after it, read or not.
        (
            f"`ifdef SYNTHESIS\n{OVERRIDE}\n"
            "`else\n.MISSES(1),\n`else\n.MISSES(2),\n`endif",
            "else after else",
        ),
        (
            f"`ifdef SYNTHESIS\n{OVERRIDE}\n"
            "`else\n.MISSES(1),\n`elsif FORMAL\n.MISSES(2),\n`endif",
            "elsif after else",
        ),
        (
            f"{OVERRIDE}\n"
            "`ifdef FORMAL\n`ifdef SYNTHESIS\n`else\n`else\n`endif\n`endif",
            "else after else",
        ),
        (
            f"{OVERRIDE}\n"
            "`ifdef FORMAL\n`ifdef SYNTHESIS\n`else\n`elsif FORMAL\n`endif\n`endif",
            "elsif after else",
        ),
        # Each nesting level has its own else.
        (
            "`ifdef FORMAL\n`else\n"
            f"`ifdef SYNTHESIS\n{OVERRIDE}\n`else\n.MISSES(1),\n`endif\n`endif",
            None,
        ),
        # A definition runs past a comment that spans lines, a // comment that
        # ends in a backslash and formal arguments split over lines.
        (f"`define SPARE /* one\ntwo */ {OVERRIDE}", "differs"),
        (f"`define SPARE // one \\\n{OVERRIDE}", "differs"),
        (f"`define SPARE(a,\n b) {OVERRIDE}", "differs"),
        (f"`define SPARE /* one\ntwo */\n{OVERRIDE}", None),
        (f'`define SPARE "// /*"\n{OVERRIDE}', None),
        # Tools differ on a directive in a definition that they skip.
        (f"`ifdef FORMAL\n`define SPARE `endif\n`endif\n{OVERRIDE}", "unsupported"),
        # Synthesis skips the code between these comments.
        (
            f"// synthesis translate_off\n{OVERRIDE}\n// synthesis translate_on",
            "unsupported",
        ),
        (f"/* pragma translate_off */\n{OVERRIDE}", "unsupported"),
        (f"// synthesis off\n{OVERRIDE}\n// synthesis on", "unsupported"),
        (f"// off\n{OVERRIDE}\n// on", "unsupported"),
        (f"// off the read path\n{OVERRIDE}", None),
        # Text that tools read differently or reject.
        (f"`ifdef /* one\ntwo */ SYNTHESIS\n{OVERRIDE}\n`endif", "unsupported"),
        (f"`define SPARE(a = (1),\n b) {OVERRIDE}", "unsupported"),
        (f"`define SPARE a \\\\\n{OVERRIDE}", "unsupported"),
        (f"`define SPARE a \\ \n{OVERRIDE}", "unsupported"),
        (f'`define SPARE `"a`"\n{OVERRIDE}', "unsupported"),
        (f"{OVERRIDE}\n/* open", "unsupported"),
        # A directive that is not evaluated.
        (f"`undefineall\n{OVERRIDE}", "unsupported"),
    ],
)
def test_focused_drift_reads_synthesis_view(tmp_path, replacement, refusal):
    """An override is compared as synthesis reads it, not from every branch."""
    c, view, defines = copy_guarded_sources(tmp_path, 9)
    path = tmp_path / mf.HART_CACHE
    body = path.read_text()
    assert body.count(OVERRIDE) == 1
    path.write_text(body.replace(OVERRIDE, replacement))
    if refusal is None:
        mf.glue(tmp_path, c, view, defines)
        return
    with pytest.raises(ValueError, match=refusal):
        mf.glue(tmp_path, c, view, defines)


@pytest.mark.parametrize(
    "definition,condition,refusal",
    [
        ("`define SYNTHESIS$OTHER", "`ifdef SYNTHESIS$OTHER", "unsupported"),
        ("`define SYNTHESIS$OTHER", "`ifdef SYNTHESIS", None),
        # The comment parts the directive from the name.
        ("`define/**/OTHER", "`ifndef OTHER", "unsupported"),
        # A header whose definition cannot be read stops the view.
        ("`define \\OTHER", "`ifndef OTHER", "unsupported"),
        ("`define OTHER.x", "`ifndef OTHER", "unsupported"),
        ('localparam string Hint = "abc;', "`ifndef OTHER", "unsupported"),
        ("`define OTHER(a", "`ifndef OTHER", "unsupported"),
        # A header may also take a definition away, or make one through a macro.
        ("`undef OTHER", "`ifndef OTHER", "unsupported"),
        ("`undefineall", "`ifndef OTHER", "unsupported"),
        ("`define SPARE `define OTHER", "`ifndef OTHER", "unsupported"),
        # A definition in a string is none; a quote in a comment hides none.
        ('localparam string Hint = "`define OTHER 1";', "`ifndef OTHER", None),
        ('localparam string Hint = "`define \\\\OTHER";', "`ifndef OTHER", None),
        ('// "\n`define OTHER', "`ifndef OTHER", "unsupported"),
        ('/* " */ `define OTHER', "`ifndef OTHER", "unsupported"),
    ],
)
def test_focused_drift_reads_header_names(tmp_path, definition, condition, refusal):
    """A header's macro names are read whole, or the view is refused."""
    c, view, defines = copy_guarded_sources(tmp_path, 9)
    header = tmp_path / GUARDED_HEADER
    header.write_text(header.read_text() + definition + "\n")
    path = tmp_path / mf.HART_CACHE
    body = path.read_text()
    assert body.count(OVERRIDE) == 1
    path.write_text(body.replace(OVERRIDE, f"{condition}\n{OVERRIDE}\n`endif"))
    if refusal is None:
        mf.glue(tmp_path, c, view, defines)
        return
    with pytest.raises(ValueError, match=refusal):
        mf.glue(tmp_path, c, view, defines)


@pytest.mark.parametrize(
    "declaration,name,refusal",
    [
        # A string defines nothing, whatever it holds.
        ('localparam string Hint = "`define/**/LOCAL 1";', "LOCAL", "differs"),
        (
            'localparam string Hint = "`define LOCAL$SWITCH 1";',
            "LOCAL$SWITCH",
            "differs",
        ),
        (r'localparam string Hint = "a \" `define LOCAL 1\"";', "LOCAL", "differs"),
        ('localparam string Hint = "/* `define LOCAL 1 */";', "LOCAL", "differs"),
        ('localparam string Hint = "a \\\n`define LOCAL 1";', "LOCAL", "differs"),
        # What follows a string is read. A backtick does not extend one.
        (r'localparam string Hint = "a\\"; `define LOCAL 1', "LOCAL", None),
        ('localparam string Hint = "//"; `define LOCAL 1', "LOCAL", None),
        ('localparam string Hint = "/*";\n`define LOCAL 1\n// */', "LOCAL", None),
        ('localparam string Hint = "a `"; `define LOCAL 1\n// "', "LOCAL", None),
        # A quote in a comment opens no string.
        ('// "\n`define LOCAL 1', "LOCAL", None),
        ('/* " */\n`define LOCAL 1', "LOCAL", None),
        ("// `define LOCAL 1", "LOCAL", "differs"),
        ("/*\n`define LOCAL 1\n*/", "LOCAL", "differs"),
        # A directive in a definition takes effect where the macro is used.
        ("`define SPARE `undef SYNTHESIS\n`SPARE", "SYNTHESIS", "unsupported"),
        ("`define SPARE `define LOCAL 1\n`SPARE", "LOCAL", "unsupported"),
        # Text that cannot be read, or that tools read differently.
        ('localparam string Hint = "abc;', "LOCAL", "unsupported"),
        ('localparam string Hint = """a""";', "LOCAL", "unsupported"),
        ("wire \\a`endif ;", "LOCAL", "unsupported"),
    ],
)
def test_focused_drift_reads_strings_and_comments(tmp_path, declaration, name, refusal):
    """A directive counts only where synthesis reads one."""
    c, view, defines = copy_guarded_sources(tmp_path, 9)
    path = tmp_path / mf.HART_CACHE
    body = path.read_text()
    instance = "coherence_l1d #("
    assert body.count(instance) == body.count(OVERRIDE) == 1
    body = body.replace(instance, f"{declaration}\n  {instance}")
    switched = f"`ifdef {name}\n{OVERRIDE}\n`else\n.MISSES(1),\n`endif"
    path.write_text(body.replace(OVERRIDE, switched))
    if refusal is None:
        mf.glue(tmp_path, c, view, defines)
        return
    with pytest.raises(ValueError, match=refusal):
        mf.glue(tmp_path, c, view, defines)


def test_thread_projection(tmp_path):
    """A plan's scalars carry its synthesis threads when they are not the default."""
    f, modules, _ = mf.check_lock(ROOT, mf.HERE / "interfaces.lock")
    c = Case(9)
    plan = mf.stage(ROOT, tmp_path, c, f, modules)
    plan["images"] = []
    case = dict(
        format=2,
        top=c.top,
        shape=asdict(c),
        capabilities=asdict(f),
        plan=plan,
        effective=c.effective(f),
        period=mf.PERIOD[c.div],
        build=mf.BUILD,
    )
    default = mf.projections(case, "discover")["variant"]
    assert default[-1] == f"period {mf.PERIOD[c.div]}"
    build = {**mf.BUILD, "threads": 8}
    values = mf.projections({**case, "build": build}, "discover")["variant"]
    assert values == [*default, "threads 8"]
    for threads in (0, 9, "2", True, None):
        with pytest.raises(ValueError, match="case projection"):
            mf.projections(
                {**case, "build": {**mf.BUILD, "threads": threads}}, "discover"
            )
    with pytest.raises(ValueError, match="case projection"):
        mf.projections({**case, "build": {**mf.BUILD, "opt": "Default"}}, "discover")


# The scalars of the default h1 plan at divisor 1, byte for byte as format-2
# stages sealed them before a plan could choose its thread count.
SEALED_H1_VARIANT = """\
h 1
div 1
split 0
dual 0
por 0
ddr 30
trap 0
strict 0
misses 8
beat 64
width 256
cached_tier 1
prefetch 3
keys default
fill default
cross default
any_free default
pairing default
probe default
overlap default
has_keys 1
has_vector 1
has_pairing 0
has_filter 0
has_overlap 1
has_reset_hold 1
has_exclusion 1
effective_keys 2
effective_fill na
effective_cross na
effective_any_free na
effective_sideband 80
effective_pairing na
effective_probe na
effective_overlap na
effective_reset_hold na
effective_exclusion na
effective_frequency na
period 3.103030303
"""
# The same for h6, before it had floating-point options.
SEALED_H6_VARIANT = """\
h 6
div 1
split 0
dual 0
por 0
ddr 30
trap 0
strict 0
misses 8
beat 64
width 256
cached_tier 1
prefetch 3
keys default
fill default
cross default
any_free default
pairing default
probe default
overlap default
has_keys 1
has_vector 1
has_pairing 0
has_filter 0
has_overlap 1
has_reset_hold 1
has_exclusion 1
has_vector_events 1
has_uncached_pbmt 1
effective_keys na
effective_fill na
effective_cross na
effective_any_free 1
effective_sideband 80
effective_pairing na
effective_probe na
effective_overlap na
effective_reset_hold na
effective_exclusion na
effective_frequency na
period 3.103030303
"""


@pytest.mark.parametrize(
    "c,later,sealed",
    [
        (Case(1), (), SEALED_H1_VARIANT),
        (
            Case(6),
            ("has_vector_events", "has_uncached_pbmt", "has_rolling", "has_bf16"),
            SEALED_H6_VARIANT,
        ),
    ],
)
def test_default_scalars_are_unchanged(c, later, sealed):
    """A default plan writes the same scalar bytes as earlier format-2 stages."""
    f = Features(
        has_keys=True,
        has_vector=True,
        has_overlap=True,
        has_reset_hold=True,
        has_exclusion=True,
        has_ddr31_alias=True,
        **dict.fromkeys(later, True),
    )
    defines, params = c.flags(f)
    plan = dict(
        defines=defines,
        generics=[f"{k}={v}" for k, v in params.items()],
        counts=list(mf.expected_counts(c, f)),
        sources=[f"rtl/{c.top}.sv"],
        ports=[],
        incdirs=[],
        images=[],
    )
    case = dict(
        format=2,
        top=c.top,
        shape=asdict(c),
        capabilities=asdict(f),
        effective=c.effective(f),
        period=mf.PERIOD[c.div],
        build=mf.BUILD,
        plan=plan,
    )
    scalars = mf.projections(case, "discover")["variant"]
    assert mf.lines(scalars) == sealed.encode()


def test_ddr31_alias_projection_uses_the_staged_package(tmp_path):
    """Rebuild a missing capability and reject one that disagrees with RTL."""
    case = staged_case(tmp_path, Case(1, ddr=31))
    scalars = mf.projections(case, "discover")["variant"]
    assert case["capabilities"].pop("has_ddr31_alias")
    current = mf.normalized_case(case, tmp_path)
    assert current["capabilities"]["has_ddr31_alias"]
    assert mf.projections(current, "discover")["variant"] == scalars
    case["capabilities"]["has_ddr31_alias"] = False
    with pytest.raises(ValueError, match="DDR 31 alias capability"):
        mf.normalized_case(case, tmp_path)


@pytest.mark.parametrize(
    ("enable_expression", "enabled"),
    [
        ("1'b0", False),
        ("1'b1", True),
        ("PmaUsesFrostMap && DdrCapacityLog2Bytes >= 32", False),
    ],
)
def test_ddr31_alias_checks_the_enable_expression(enable_expression, enabled):
    """Detect the alias only when the receiver enables it at DDR 31."""
    package = (ROOT / mf.NARROW[0]).read_text()
    package, replaced = re.subn(
        r"\bPbmtAliasEnabled\s*=[^;]*;",
        f"PbmtAliasEnabled = {enable_expression};",
        package,
    )
    assert replaced == 1
    assert mf.has_ddr31_alias(package) is enabled


@pytest.mark.parametrize(
    ("pattern", "replacement", "enabled"),
    [
        (r"PmaUsesFrostMap\s*=[^;]+;", "PmaUsesFrostMap = 1'b0;", False),
        (r"PmaUsesFrostMap\s*=[^;]+;", "PmaUsesFrostMap = 1'b1;", True),
        (
            r"FROST_PMA_LEGACY_DEVICE_STORES 1",
            "FROST_PMA_LEGACY_DEVICE_STORES 0",
            False,
        ),
        (r"PmaDevice0Bytes == 64'h31000", "PmaDevice0Bytes == 64'h21000", False),
        (
            r"PbmtAliasBit = \(DdrCapacityLog2Bytes <= 30\) \? 30",
            "PbmtAliasBit = (DdrCapacityLog2Bytes <= 31) ? 31",
            False,
        ),
    ],
)
def test_ddr31_alias_requires_reachable_bit(pattern, replacement, enabled):
    """A disabled address map or an earlier matching arm can hide the alias."""
    package = (ROOT / mf.NARROW[0]).read_text()
    package, count = re.subn(pattern, replacement, package)
    assert count == 1
    assert mf.has_ddr31_alias(package) is enabled


def test_option_projection(tmp_path):
    """A requested option reaches the files that the native flow reads."""
    options = {"rolling": 1, "bf16": 2, "bf16_rolling": 0}
    case = staged_case(tmp_path, Case(6, **options))
    approval = mf.freeze(tmp_path, case, "discover")
    assert mf.inventory(tmp_path, approval)[0] == case
    scalars = dict(line.split() for line in (tmp_path / "variant").open())
    assert {k: int(v) for k, v in scalars.items() if k in OPTIONS} == options
    assert not scalars.keys() & {"has_rolling", "has_dot_pair", "has_bf16"}
    defines = (tmp_path / "defines").read_text().splitlines()
    assert defines == Case(6, **options).flags(EVERY)[0]

    def without(part, name):
        return {part: {k: v for k, v in case[part].items() if k != name}}

    plan = case["plan"]
    fewer = [d for d in plan["defines"] if d != "FROST_VEC_FP_ROLLING=1"]
    for change, reason in (
        ({"shape": {**case["shape"], "rolling": 0}}, "flags"),
        (without("shape", "rolling"), "flags"),
        ({"plan": {**plan, "defines": fewer}}, "flags"),
        (without("capabilities", "has_rolling"), "unsupported rolling=1"),
    ):
        with pytest.raises(ValueError, match=reason):
            mf.projections({**case, **change}, "discover")


def test_option_owner_checks():
    """The lint stage compares each requested option with the executor's constants."""
    plan = dict(counts=[0] * 4, ports=[])
    assert "vec_fp_exec" not in mf.owner_checks(Case(6), EVERY, plan)
    c = Case(6, rolling=1, dot_pair=0, bf16=1, bf16_rolling=1)
    assert mf.owner_checks(c, EVERY, plan)["vec_fp_exec"] == {
        "Rolling": 1,
        "Pair": 0,
        "Bf16Rolling": 1,
        "riscv_pkg::Bf16ConfigValid": 1,
        "riscv_pkg::VectorZvfbfmin": 1,
        "riscv_pkg::Bf16Mac": 0,
    }


def test_stage_before_options_revalidates(tmp_path):
    """A stage sealed before the h6 options existed still passes inventory."""
    case = staged_case(tmp_path, Case(6))
    later = {*OPTIONS, "has_rolling", "has_dot_pair", "has_bf16"}
    del case["id"]
    for part in ("shape", "capabilities"):
        case[part] = {k: v for k, v in case[part].items() if k not in later}
    case["id"] = "h6-div1-" + mf.digest(mf.canonical(case))
    approval = mf.freeze(tmp_path, case, "discover")
    assert mf.inventory(tmp_path, approval)[0] == case
    # Every earlier field is still required, and no other field is accepted.
    for part, name in (("shape", "overlap"), ("capabilities", "has_overlap")):
        partial = {k: v for k, v in case[part].items() if k != name}
        with pytest.raises(ValueError, match="missing fields"):
            mf.projections({**case, part: partial}, "discover")
        for changed in (partial, {**case[part], "other": None}):
            with pytest.raises(ValueError, match=part):
                mf.validate_schema("case", {**case, part: changed})


def test_earlier_default_stage_revalidates(tmp_path):
    """A stage written without a threads line passes inventory and its receipt."""
    from fpga.ooc import pair

    case = staged_case(tmp_path, Case(1))
    mf.freeze(tmp_path, case, "discover")
    # Write the scalars and their manifest entry as the earlier tool did.
    scalars = mf.projections(case, "discover")["variant"]
    earlier = mf.lines(v for v in scalars if not v.startswith("threads "))
    (tmp_path / "variant").write_bytes(earlier)
    manifest = mf.read_json(tmp_path / "manifest.json")
    manifest["files"]["variant"] = mf.digest(earlier)
    (tmp_path / "manifest.json").write_bytes(mf.canonical(manifest))
    approval = mf.digest(mf.canonical(manifest))
    assert mf.inventory(tmp_path, approval)[0] == case

    exits = dict.fromkeys(pair.EXITS, 0)
    (tmp_path / "exits.json").write_bytes(mf.canonical(exits))
    (tmp_path / "DISCOVERED").touch()
    stage = dict(clean=True, stable={"net": "0"}, summary={"cells": "0"})
    receipt = dict(
        format=2,
        action="discover",
        case=case["id"],
        approval=approval,
        map_id=None,
        exits=exits,
        stages=dict.fromkeys(pair.STAGES, stage),
        outputs=mf.hashes(tmp_path, ["DISCOVERED", "exits.json", "manifest.json"]),
    )
    (tmp_path / "receipts.json").write_bytes(mf.canonical(receipt))
    sha = mf.digest(mf.canonical(receipt))
    assert pair.sealed(tmp_path, sha, "discover") == (case, manifest, receipt)


# A plan made before has_deep_ras records these capabilities and, for h1 and h8,
# these scalar bytes. Its tree has an eight-entry return stack.
CAPABILITIES_BEFORE_DEPTH = dict(
    has_keys=True,
    has_vector=True,
    has_pairing=True,
    has_filter=True,
    has_overlap=True,
    has_reset_hold=True,
    has_exclusion=True,
    has_vector_events=True,
    has_uncached_pbmt=True,
)

H1_VARIANT_BEFORE_DEPTH = """\
h 1
div 1
split 0
dual 0
por 0
ddr 30
trap 0
strict 0
misses 8
beat 64
width 256
cached_tier 1
prefetch 3
keys default
fill default
cross default
any_free default
pairing default
probe default
overlap default
has_keys 1
has_vector 1
has_pairing 1
has_filter 1
has_overlap 1
has_reset_hold 1
has_exclusion 1
has_vector_events 1
has_uncached_pbmt 1
effective_keys 2
effective_fill na
effective_cross na
effective_any_free na
effective_sideband 86
effective_pairing na
effective_probe na
effective_overlap na
effective_reset_hold na
effective_exclusion na
effective_frequency na
period 3.103030303
"""

VARIANT_BEFORE_DEPTH = {
    1: H1_VARIANT_BEFORE_DEPTH,
    8: H1_VARIANT_BEFORE_DEPTH.replace("h 1\n", "h 8\n").replace(
        "effective_pairing na\n", "effective_pairing 1\n"
    ),
}


def stage_before_depth(out, h, depth=8):
    """Stage a view and build the case that scripts without has_deep_ras wrote."""
    _, modules, _ = mf.check_lock(ROOT, mf.HERE / "interfaces.lock")
    c = Case(h)
    f = Features(**CAPABILITIES_BEFORE_DEPTH)
    plan = mf.stage(ROOT, out, c, f, modules)
    plan["images"] = []
    package = out / mf.NARROW[0]
    text, count = re.subn(
        r"\bRasDepth = \d+;", f"RasDepth = {depth};", package.read_text()
    )
    assert count == 1
    package.write_text(text)
    scalars = {
        name: plan[name]
        for name in ("ports", "defines", "generics", "incdirs", "sources", "images")
    }
    scalars["action"] = ["discover"]
    scalars["settings"] = [
        2,
        c.h,
        c.top,
        c.split,
        c.dual,
        c.por,
        c.div,
        f.has_reset_hold,
    ]
    for name, values in scalars.items():
        (out / name).write_bytes(mf.lines(values))
    (out / "variant").write_text(VARIANT_BEFORE_DEPTH[h])
    lock = mf.HERE / "interfaces.lock"
    (out / lock.name).write_bytes(lock.read_bytes())
    return dict(
        format=2,
        top=c.top,
        shape={k: v for k, v in asdict(c).items() if k not in OPTIONS},
        capabilities=dict(CAPABILITIES_BEFORE_DEPTH),
        plan=plan,
        receiver=dict(
            revision="a" * 40,
            tree="b" * 40,
            parents=[],
            inputs=mf.hashes(out, plan["sources"][:-1]),
        ),
        role="trial",
        comparison="fixture",
        side="candidate",
        harness="a" * 64,
        lock=mf.digest(lock.read_bytes()),
        build=mf.BUILD,
        effective=c.effective(f),
        period=mf.PERIOD[c.div],
    )


def approve(out, case):
    """Record a case and pin the staged files, as freeze() does."""
    content = {k: v for k, v in case.items() if k != "id"}
    case["id"] = f"h{case['shape']['h']}-div{case['shape']['div']}-" + mf.digest(
        mf.canonical(content)
    )
    (out / "variant.json").write_bytes(mf.canonical(case))
    names = [str(p.relative_to(out)) for p in out.rglob("*") if p.is_file()]
    manifest = dict(
        format=2,
        action="discover",
        case=mf.digest(mf.canonical(case)),
        files=mf.hashes(out, [name for name in names if name != "manifest.json"]),
        discovery=None,
        map_id=None,
    )
    (out / "manifest.json").write_bytes(mf.canonical(manifest))
    return manifest, mf.digest(mf.canonical(manifest))


def seal_discovery(out, case, approval, extra=()):
    """Add exit records and a discovery receipt, returning its digest and record."""
    from fpga.ooc import pair

    exits = dict.fromkeys(pair.EXITS, 0)
    (out / "exits.json").write_bytes(mf.canonical(exits))
    (out / "DISCOVERED").touch()
    stage = dict(clean=True, stable={"net": "0"}, summary={"cells": "0"})
    receipt = dict(
        format=2,
        action="discover",
        case=case["id"],
        approval=approval,
        map_id=None,
        exits=exits,
        stages=dict.fromkeys(pair.STAGES, stage),
        outputs=mf.hashes(out, ["DISCOVERED", "exits.json", "manifest.json", *extra]),
    )
    (out / "receipts.json").write_bytes(mf.canonical(receipt))
    return mf.digest(mf.canonical(receipt)), receipt


@pytest.mark.parametrize("options", [False, True])
@pytest.mark.parametrize("h", [1, 8])
def test_stage_before_depth_revalidates(tmp_path, monkeypatch, h, options):
    """A plan without has_deep_ras passes the inventory command and its receipt.

    The scripts that wrote it can have had the h6 options or not.
    """
    from fpga.ooc import pair, views

    case = stage_before_depth(tmp_path, h)
    if options:
        case["shape"].update(dict.fromkeys(OPTIONS))
        case["capabilities"].update(has_rolling=True, has_dot_pair=True, has_bf16=True)
    manifest, approval = approve(tmp_path, case)
    record = (tmp_path / "variant.json").read_bytes()
    command = ["views.py", "inventory", "--out", str(tmp_path), "--approved", approval]
    monkeypatch.setattr("sys.argv", command)
    views.main()
    sha, receipt = seal_discovery(tmp_path, case, approval)
    assert pair.sealed(tmp_path, sha, "discover") == (case, manifest, receipt)
    assert "has_deep_ras" not in case["capabilities"]
    assert (tmp_path / "variant.json").read_bytes() == record


@pytest.mark.parametrize("h", [1, 8])
def test_stage_before_depth_needs_eight_entries(tmp_path, h):
    """A case without has_deep_ras cannot describe a 16-entry return stack."""
    case = stage_before_depth(tmp_path, h, depth=16)
    _, approval = approve(tmp_path, case)
    with pytest.raises(ValueError, match="lacks has_deep_ras"):
        mf.inventory(tmp_path, approval)


def test_stage_checks_explicit_return_stack_depth(tmp_path):
    """An approved manifest also needs the depth declared by its package."""
    case = stage_before_depth(tmp_path, 8, depth=16)
    case["capabilities"]["has_deep_ras"] = False
    _, approval = approve(tmp_path, case)
    with pytest.raises(ValueError, match="return stack depth capability"):
        mf.inventory(tmp_path, approval)


def test_stage_before_depth_rejects_other_gaps(tmp_path):
    """Require the recorded capabilities and bit totals for an older case."""
    case = stage_before_depth(tmp_path, 8)
    older = case["capabilities"]
    for name in older:
        for record in (older, {**older, "has_deep_ras": False}):
            case["capabilities"] = {k: v for k, v in record.items() if k != name}
            _, approval = approve(tmp_path, case)
            with pytest.raises(ValueError, match="case.capabilities"):
                mf.inventory(tmp_path, approval)
    case["capabilities"] = older
    # The fetch view's totals at 16 entries do not fit an eight-entry tree.
    case["plan"]["counts"] = [63, 34, 1956, 1617]
    _, approval = approve(tmp_path, case)
    with pytest.raises(ValueError, match="shell projection"):
        mf.inventory(tmp_path, approval)


def test_bind_stage_before_depth(tmp_path, monkeypatch, capsys):
    """A sealed discovery without has_deep_ras binds, and verification reads it."""
    from fpga.ooc import pair
    from fpga.ooc import population as pop

    source = tmp_path / "discovery"
    source.mkdir()
    case = stage_before_depth(source, 1)
    _, approval = approve(source, case)
    checkpoints = [stage + ".dcp" for stage in pair.STAGES]
    for name in checkpoints:
        (source / name).write_bytes(b"checkpoint")
    sha, _ = seal_discovery(source, case, approval, checkpoints)
    maps = tmp_path / "maps"
    for stage in pair.STAGES:
        (maps / stage).mkdir(parents=True)
        for name in pair.MAPS:
            (maps / stage / f"{name}.tsv").write_text(name)
    # The historical dictionaries and the map review are outside this test.
    for name in ("oracle", "export", "compare", "review_map"):
        monkeypatch.setattr(pop, name, lambda *args: None)
    out = tmp_path / "verify-h1-div1"
    args = SimpleNamespace(
        discovery=source,
        approved=sha,
        out=out,
        map=maps,
        dictionary=tmp_path,
        archive=tmp_path,
    )
    pair.bind(args, ROOT)
    bound = capsys.readouterr().out.split()[-1]
    assert mf.inventory(out, bound)[0] == case
    for name in ("variant.json", "variant"):
        assert (out / name).read_bytes() == (source / name).read_bytes()


@pytest.mark.parametrize("h", range(2, 8))
@pytest.mark.parametrize("width", [128, 256, 512])
def test_matrix_projection(h, width):
    """The cuts check actual consumers and keep omitted options implicit."""
    plan = {"counts": [0] * 4, "ports": []}
    c = Case(h, width=width)
    assert {k: c.effective(EVERY)[k] for k in MATRIX_OPTIONS} == dict.fromkeys(
        MATRIX_OPTIONS, 1
    )
    assert not any("ZVVM" in flag for flag in c.flags(EVERY)[0])
    checks = mf.owner_checks(c, EVERY, plan)
    assert checks["vec_head_mmu"] == {"ZvvmEnabled[0]": 1}
    assert checks["vec_engine"]["ZvvmEnabled"] == 7
    assert ("csr_file" in checks) == (h != 6)
    zero = Case(h, width=width, **dict.fromkeys(MATRIX_OPTIONS, 0))
    assert zero.effective(EVERY)["zvvm_state"] == 0
    assert mf.owner_checks(zero, EVERY, plan)["vec_unit"]["ZvvmEnabled"] == 0
    for key in MATRIX_OPTIONS:
        options = {**dict.fromkeys(MATRIX_OPTIONS, 0), key: 1}
        single = Case(h, width=width, **options)
        assert single.effective(EVERY)["zvvm_state"] == 1
        assert all(
            f"{next(iter(macros))}={options[k]}" in single.flags(EVERY)[0]
            for k, macros in MATRIX_OPTIONS.items()
        )


@pytest.mark.parametrize("h", [1, 8, 9])
def test_nonvector_cut_rejects_matrix_option(h):
    """Reject matrix settings on cuts without vector state."""
    with pytest.raises(ValueError, match="zvvm_tile"):
        Case(h, zvvm_tile=1).flags(EVERY)


@pytest.mark.parametrize("rvy", [0, 2])
def test_rvy_option_defines_and_projections(tmp_path, rvy):
    """RVY modes pass explicit defines and keep default scalar bytes unchanged."""
    for h in (1, 2, 4, 5, 6, 7, 8, 9):
        c = Case(h, rvy=rvy)
        defs, _ = c.flags(EVERY)
        assert ("FROST_RVY=1" in defs) == (rvy == 2)
        assert ("FROST_RVY_HYBRID=1" in defs) == (rvy == 2)
        assert ("OOC_RVY" in defs) == (rvy == 2 and h in (1, 2, 4, 5, 7, 8, 9))
        assert ("OOC_RVY_HYBRID" in defs) == (rvy == 2 and h in (6, 8))
        assert not any(d == "FROST_RVY=0" or d == "FROST_RVY_HYBRID=0" for d in defs)
    for name, port in (
        ("h1_fetch.sv.in", "o_pa0_cached"),
        ("h8_fetch_pc.sv.in", "o_fetch_pa0_cached"),
    ):
        text = (ROOT / "fpga/ooc/templates" / name).read_text()
        assert (
            "`ifndef OOC_RVY\n"
            "  assign fetch_pa0_is_cached = "
            "riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(fetch_pa0));\n"
            "`endif" in text
        )
        assert f"`ifdef OOC_RVY\n      .{port}(fetch_pa0_is_cached),\n`endif" in text
    with pytest.raises(ValueError, match="unsupported rvy=2"):
        Case(2, rvy=2).flags(replace(EVERY, has_rvy=True, has_rvy_hybrid=False))
    with pytest.raises(ValueError, match="unsupported rvy=1"):
        Case(2, rvy=1).flags(EVERY)
    with pytest.raises(ValueError, match="unsupported rvy=3"):
        Case(2, rvy=3).flags(EVERY)
    case = staged_case(tmp_path, Case(2, rvy=rvy))
    approval = mf.freeze(tmp_path, case, "discover")
    assert mf.inventory(tmp_path, approval)[0] == case
    scalars = dict(line.split() for line in (tmp_path / "variant").open())
    assert int(scalars["rvy"]) == rvy
    assert not scalars.keys() & {"has_rvy", "has_rvy_hybrid"}
