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

"""Adversarial checks on independent pin maps and path alternatives."""

from dataclasses import replace
from decimal import Decimal

import pytest

from fpga.ooc import population as pop


def references():
    """Construct synthetic positions with the full family multiplicities."""
    refs = []
    for family, count in enumerate(pop.COUNTS):
        for i in range(count):
            n = len(refs)
            start = f"src{family % 18}/C"
            end = f"block{family}/capture[{i}]/D"
            fields = (
                ".01",
                "1",
                "0",
                "0",
                "1",
                "1",
                "1",
                start,
                end,
                "sys",
                "sys",
                "sys",
            )
            refs.append(pop.Reference(family, n + 2, fields))
    return refs


def test_all_mutations():
    """Exercise line deletion, wraparound, wrong source and terminal for every row."""
    refs = references()
    actual = [r.fields for r in refs]
    assert pop.historical_controls(refs, actual) == (2400, 43, 1)
    for index in (0, 599):
        with pytest.raises(ValueError, match="FIELD"):
            pop.compare(
                refs, actual[:index] + [("0", *actual[index][1:])] + actual[index + 1 :]
            )
    assert [
        sum(1 for r in refs if r.family in pop.FAMILIES[h]) for h in range(1, 8)
    ] == [111, 363, 584, 600, 379, 71, 600]
    assert sum(pop.COUNTS[i] for i in pop.IF) == 180


def test_modeled_and_wide():
    """The short Normal ready pin earns destination credit only."""
    launch = pop.PREFIX + "cpu/hart/cpu_inst/if_stage_inst/span_btb_valid_q_reg/C"
    sink = pop.PREFIX + "cpu/hart/uncached_fetch/window_ready_q_reg/D"
    r = pop.Reference(15, 172, (*(["0"] * 7), launch, sink, "sys", "sys", "sys"))
    assert r.project(1) == ("outside_cut", "uncached_fetch/window_ready_q_reg/D")
    for h, prefix in ((3, "hart/"), (4, "cpu/hart/"), (7, "platform/cpu/hart/")):
        assert (
            r.project(h)[0] == prefix + "cpu_inst/if_stage_inst/span_btb_valid_q_reg/C"
        )
    for h in (2, 5, 6):
        with pytest.raises(ValueError):
            r.project(h)


def competing():
    """Create two distinct genuine alternatives to one destination."""
    paths = {}
    for source in ("A", "B"):
        for kind in ("max", "min"):
            key = source + "." + kind
            paths[key] = pop.Route(
                key,
                source + "/C",
                source + "/Q",
                ("mux/I" + str(int(source == "B")), "mux/O"),
                "state/D",
                "sys",
                "sys",
                "sys",
                kind,
                "rise-rise",
                "3.103" if kind == "max" else "0",
            )
    return paths


def test_competing_controls():
    """Keep the winner and both min checks in a setup-only cut trial."""
    paths = competing()
    honest = list(paths.values())
    assert not pop.violations(paths, honest)
    errors = pop.violations(paths, honest[1:], ["A.max"])
    assert errors == [
        "UNAPPROVED_SETUP_EXCEPTION A.max",
        "MISSING_RESTRICTED_MAX A.max",
    ]
    wrong = replace(paths["B.max"], key="A.max")
    assert pop.violations(paths, [wrong, *honest[1:]]) == [
        "WRONG_LAUNCH A.max A/C/A/Q B/C/B/Q"
    ]
    for via in (wrong.via, tuple(reversed(honest[0].via)), ()):
        assert pop.violations(paths, [replace(honest[0], via=via), *honest[1:]])[
            0
        ].startswith("WRONG_ORDERED_ARC A.max")
    assert not pop.violations(paths, honest)
    assert sum(pop.live_controls(paths).values()) == 20


def test_dead_continuation():
    """Retain fan-in, output, first load and another live branch."""
    source = "fresh[156]/Q"
    edges = [
        (source, "lut/I0"),
        ("lut/I0", "lut/O"),
        ("lut/O", "packet/D"),
        ("lut/O", "direction/D"),
    ]
    required = [(source, "lut/O", d) for d in ("direction/D", "packet/D")]
    pop.consumers(edges, required)
    for n in (2, 3):
        with pytest.raises(
            ValueError, match=r"DEAD_CONSUMER fresh\[156\]/Q lut/O direction/D"
        ):
            pop.consumers(edges[:n], required)
    pop.consumers(edges, required)


@pytest.mark.parametrize(
    "bad", ["-0.2ns", "", "nan", "-Inf", "1e400", "1e-330", " 1.0", "0x1"]
)
def test_bad_numbers(bad):
    """Only complete finite native numeric tokens are admissible."""
    with pytest.raises(ValueError):
        pop.number(bad)


def test_census_and_bins():
    """Reconcile copy, bank, pair and unrestricted rows at a shared capture."""
    data = []
    for kind in ("max", "min"):
        for scope, bank, v in (
            ("copy", "A", ".15"),
            ("copy", "B", ".2"),
            ("bank", "A", ".15"),
            ("bank", "B", ".2"),
            ("pair", "-", ".15"),
            ("global", "-", ".15"),
        ):
            data.append(
                (
                    scope,
                    bank,
                    "T",
                    "sys",
                    "sys",
                    "DUT",
                    "DUT",
                    "packet/CE",
                    "bit",
                    kind,
                    v,
                    ("A" if bank == "-" else bank) + "/C",
                )
            )
    whole, cross = pop.populations(data)
    assert whole["packet/CE", "max"] == Decimal(".15")
    assert set(cross) == {"A", "B"}
    for fault in (data[1:], data[:-1], data + [data[0]], data[:1] + data[2:]):
        with pytest.raises(ValueError):
            pop.populations(fault)
    bins = pop.bins({str(x): Decimal(x) for x in ("-.01", "0", ".15", ".4", ".7", "1")})
    assert [len(v) for v in bins.values()] == [1, 2, 3, 4, 5]


def test_corruption_at_fixed_count():
    """Distinct names matter for sparse, replicated and generated banks."""
    for good, bad in (
        ("pc[4]_rep", "pc[4]"),
        ("call_recovery", "return_recovery"),
        ("fresh[279]", "fresh[280]"),
        ("span.nop_rep", "slot2.nop"),
        ("pa1.live", "pa1.held"),
        ("PC50", "PC5"),
        ("ctl[85]", "btb[85]"),
        ("error.slot1.CE", "error.slot0.CE"),
        ("saved.ppn", "saved.valid"),
        ("dispatch.packet.CE", "dispatch.shadow.D"),
        ("mirror.12", "mirror.11"),
        ("station.3", "station.2"),
        ("ras.1", "ras.0"),
        ("pending.copy", "pending.main"),
        ("bypass.clear.7", "strobe.7"),
        ("cdb.63", "cdb.62"),
        ("gen_engine[6].service", "service"),
        ("selected/R", "selected/CE"),
        ("look", "lookup"),
        ("wait", "seen"),
        ("line.reset", "line.enable"),
        ("intData", "fpData"),
        ("last.56", "last.57"),
        ("R1.72", "FP.72"),
        ("p4.WE", "p4.selector"),
        ("seq.8", "seq.7"),
        ("skew.1", "skew.0"),
        ("early.core", "early.sys"),
        ("WEA.CLKARDCLK", "WEA.CLKBWRCLK"),
    ):
        with pytest.raises(ValueError, match="membership"):
            pop.exact([good, "other"], [bad, "other"], "membership")


def test_reviewed_successors(tmp_path):
    """Bind the full population before measuring a single winning path."""
    case = {
        "shape": {"h": 4, "misses": 8, "strict": False, "cached_tier": 1},
        "id": "trial",
    }
    refs = references()
    history = []
    roles = []
    reviews = []
    uses = []
    pins = set()
    objects = set()
    for r in refs:
        start, end = r.project(4)
        launch = start[:-1] + "Q"
        out = end[:-1] + "Q"
        branch, load = f"lookup{r.line}/O", f"next{r.line}/D"
        pins.update(
            [
                ("source", "S", "sys", "P", start, start),
                ("target", "D", "sys", "P", end, end),
                ("next", "D", "sys", "P", load, load),
            ]
        )
        for name in (start, launch, end, out, branch, load):
            objects.add((name, "P", name))
        proof = f"proof-{r.line}"
        uses.append((end, out, branch, load))
        history.append(
            (*r.key, "same", f"{r.line}.max", proof, "trigger", "trial", "synth")
        )
        for kind in ("max", "min"):
            key = f"{r.line}.{kind}"
            roles.append(
                (
                    key,
                    start,
                    launch,
                    "-",
                    end,
                    "sys",
                    "sys",
                    "sys",
                    kind,
                    "rise-rise",
                    3 if kind == "max" else 0,
                )
            )
            reviews.append(
                (
                    "trial",
                    "synth",
                    key,
                    end,
                    "capture",
                    "request",
                    proof,
                    "trigger",
                    "accepted",
                )
            )

    def save(name, items):
        (tmp_path / (name + ".tsv")).write_text(
            "".join("\t".join(map(str, row)) + "\n" for row in items)
        )

    def check():
        return pop.review_map(tmp_path, refs, case, "synth")

    for name, items in (
        ("history", history),
        ("roles", roles),
        ("review", reviews),
        ("uses", uses),
        ("pins", pins),
        ("objects", objects),
    ):
        save(name, items)
    assert len(check()) == 1200
    for table, original, mutant, reason in (
        ("uses", uses, uses[:-1], "DEAD_CONSUMER"),
        ("history", history, history[:-1] + [history[0]], "HISTORY"),
        (
            "history",
            history,
            [(*history[0][:5], history[1][5], *history[0][6:]), *history[1:]],
            "unreviewed history",
        ),
        (
            "roles",
            roles,
            [(*roles[0][:5], "free", *roles[0][6:]), *roles[1:]],
            "DOMAIN",
        ),
        ("review", reviews, [("stale", *reviews[0][1:]), *reviews[1:]], "review"),
        (
            "objects",
            objects,
            [row for row in objects if row[0] != roles[0][2]],
            "RESOLVER",
        ),
    ):
        save(table, mutant)
        with pytest.raises(ValueError, match=reason):
            check()
        save(table, original)
    save("roles", roles[:-1])
    save("review", reviews[:-1])
    with pytest.raises(ValueError, match="missing companion"):
        check()
    save("roles", roles)
    save("review", reviews)
    assert len(check()) == 1200


def test_losing_copy_in_same_bank(tmp_path):
    """Dropping a nonwinning launch under an unchanged bank minimum must fail."""
    paths = competing()
    (tmp_path / "blocks.tsv").write_text("from\tDUT\nto\tDUT\n")
    (tmp_path / "pins.tsv").write_text(
        "from\tS\tsys\tP\tA/C\tA\nfrom\tS\tsys\tP\tB/C\tB\nto\tD\tsys\tP\tstate/D\tstate\n"
    )
    rows = []
    report = ["\t".join(["header"] * 10)]
    for path in paths.values():
        v = ".25" if path.source == "A/C" else ".5"
        rows.append(
            (
                "copy",
                "from",
                "to",
                "sys",
                "sys",
                "DUT",
                "DUT",
                "state/D",
                "state",
                path.analysis,
                v,
                path.source,
            )
        )
        report.append(
            "\t".join(
                (
                    "from." + path.analysis,
                    path.source,
                    path.sink,
                    v,
                    "sys",
                    "sys",
                    "2",
                    "1",
                    "1",
                    "4",
                )
            )
        )
    (tmp_path / "by_source.tsv").write_text("\n".join(report) + "\n")
    pop.connected(tmp_path, rows, paths)
    with pytest.raises(ValueError, match="connected copies"):
        pop.connected(tmp_path, rows[:-1], paths)
    with pytest.raises(ValueError, match="copy owner"):
        pop.connected(tmp_path, [("copy", "to", *rows[0][2:]), *rows[1:]], paths)
    for kind in ("max", "min"):
        for scope in ("bank", "pair", "global"):
            rows.append(
                (
                    scope,
                    "from" if scope == "bank" else "-",
                    "to",
                    "sys",
                    "sys",
                    "DUT",
                    "DUT",
                    "state/D",
                    "state",
                    kind,
                    ".25",
                    "A/C",
                )
            )
    pop.populations(rows)
    for winner in (4, 5, 6):
        fault = list(rows)
        fault[winner] = (*rows[winner][:-1], "B/C")
        with pytest.raises(ValueError, match="WRONG_LAUNCH"):
            pop.populations(fault)
    pop.connected(tmp_path, rows, paths)
