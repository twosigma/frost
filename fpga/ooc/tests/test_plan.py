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

from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest

from fpga.ooc import manifest as mf
from fpga.ooc.variants import (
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
        (2, 213 + f.has_filter),
        (7, 303 + f.has_reset_hold + f.has_filter),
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


def test_projection(tmp_path):
    """Recompute every preflight scalar even after a stale file has been rehashed."""
    f, modules, _ = mf.check_lock(ROOT, mf.HERE / "interfaces.lock")
    c = Case(1, trap=True)
    plan = mf.stage(ROOT, tmp_path, c, f, modules)
    plan["images"] = []
    lock = mf.HERE / "interfaces.lock"
    (tmp_path / lock.name).write_bytes(lock.read_bytes())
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
            inputs=mf.hashes(ROOT, mf.NARROW),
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
    case["id"] = "h1-div1-" + mf.digest(mf.canonical(case))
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
        str(int(f.has_reset_hold)),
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
    ],
)
def test_focused_wiring_follows_sources(tmp_path, h, name, old, new):
    """A change to copied wiring stops the view until the template carries it."""
    f, modules, _ = mf.check_lock(ROOT, mf.HERE / "interfaces.lock")
    c = Case(h)
    text, _, _, defines, _ = mf.render(c, f, modules)
    view = mf.preprocess(text, defines)
    for source in (mf.HART, mf.CPU, mf.FROST):
        path = tmp_path / source
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text((ROOT / source).read_text())
    mf.glue(tmp_path, c, view)
    path = tmp_path / name
    body = path.read_text()
    assert old in body
    path.write_text(body.replace(old, new, 1))
    with pytest.raises(ValueError, match="differs from its source"):
        mf.glue(tmp_path, c, view)


def test_thread_projection(tmp_path):
    """A plan records its synthesis threads and the flow reads the same number."""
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
    for threads in (mf.BUILD["threads"], 8):
        build = {**mf.BUILD, "threads": threads}
        values = mf.projections({**case, "build": build}, "discover")["variant"]
        assert f"threads {threads}" in values
    for threads in (0, 9, "2", True, None):
        with pytest.raises(ValueError, match="case projection"):
            mf.projections(
                {**case, "build": {**mf.BUILD, "threads": threads}}, "discover"
            )
    with pytest.raises(ValueError, match="case projection"):
        mf.projections({**case, "build": {**mf.BUILD, "opt": "Default"}}, "discover")
