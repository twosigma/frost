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

"""Check the excluded rIC3 proof list, filter parser and workflow summary step."""

import json
from pathlib import Path

import pytest


def test_ric3_unavailable_tasks_are_excluded_and_pinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pin the 25 rIC3 tasks outside CI selection and keep skip checks strict."""
    import os
    import subprocess

    import ci_formal
    import ci_parallel
    import test_run_formal
    import yaml  # type: ignore[import-untyped]

    root = Path(__file__).resolve().parents[1]
    ric3_tasks = ci_formal.ric3_task_names(root)
    listed = ci_formal.RIC3_UNAVAILABLE_TASKS
    assert set(listed) == ric3_tasks
    assert len(listed) == 25, sorted(listed)
    assert sum(t.startswith("frost_tag_controller_open_") for t in listed) == 11
    assert sum(t.startswith("rvy_sail_ref_sail_") for t in listed) == 6
    assert sum(t.startswith("rvy_sail_ref_hybrid_") for t in listed) == 8
    assert all(
        reason == ci_formal.RIC3_UNAVAILABLE_REASON for reason in listed.values()
    )

    # None of the 25 may be selected in FORMAL_TARGETS (required CI); all stay
    # runnable explicitly via --target (all_formal_targets).
    ci_selected = {
        f"{t.name}_{task}" for t in test_run_formal.FORMAL_TARGETS for task in t.tasks
    }
    all_defined = {
        f"{t.name}_{task}"
        for t in test_run_formal.all_formal_targets()
        for task in t.tasks
    }
    assert ci_selected.isdisjoint(listed), sorted(ci_selected & set(listed))
    assert set(listed) <= all_defined, sorted(set(listed) - all_defined)

    # Shard expression reporting picks out each shard's not-run tasks.
    assert len(ci_formal.ric3_not_run_for_expression("tag_controller")) == 11
    assert len(ci_formal.ric3_not_run_for_expression("(rvy and hybrid)")) == 8

    # Formal skip checking stays strict: an un-reused rIC3 skip is rejected.
    reuse_report = tmp_path / "reuse.jsonl"
    reuse_report.write_text("", encoding="utf-8")
    monkeypatch.setenv("FROST_REUSE_REPORT", str(reuse_report))
    sample = "frost_tag_controller_open_tagctl_open_e2e_prove"
    node = f"tests/test_run_formal.py::TestFormalVerification::test_formal[{sample}]"
    with pytest.raises(ValueError, match="Unexpected formal skips"):
        ci_parallel.check_completions(
            "formal",
            [node],
            [{"nodeid": node, "outcome": "skipped"}],
            str(tmp_path / "memory.jsonl"),
        )

    # Workflow summary prints the not-run list to stderr and step summary on
    # both fresh runs (CHECK_QUEUE=true) and warm reuse hits (CHECK_QUEUE=false).
    from _pytest.mark.expression import Expression

    ci = yaml.safe_load((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    for shard in ci["jobs"]["test-formal"]["strategy"]["matrix"]["include"]:
        expr = shard["pytest_filter"]
        compiled = Expression.compile(expr)
        expected_matches = [
            name
            for name in sorted(listed)
            if compiled.evaluate(
                lambda word, /, **kw: (
                    not kw
                    and word.casefold()
                    in (
                        f"tests/test_run_formal.py::TestFormalVerification"
                        f"::test_formal[{name}]"
                    ).casefold()
                )
            )
        ]
        assert ci_formal.ric3_not_run_for_expression(expr) == expected_matches, shard[
            "shard"
        ]

    cli = subprocess.run(
        [
            "python3",
            "-S",
            str(root / "tests/ci_formal.py"),
            "ric3-not-run",
            "tag_controller",
        ],
        text=True,
        capture_output=True,
        check=True,
    )
    tagctl_expected = sorted(
        t for t in listed if t.startswith("frost_tag_controller_open_")
    )
    assert cli.stdout.strip() == ci_formal.format_ric3_not_run(tagctl_expected)

    summary_step = next(
        s for s in ci["jobs"]["test-formal"]["steps"] if s.get("id") == "proof-summary"
    )
    run_script = (
        summary_step["run"]
        .replace("tests/ci_reuse.py", str(root / "tests/ci_reuse.py"))
        .replace("tests/ci_formal.py", str(root / "tests/ci_formal.py"))
    )

    # Path 1: fresh queue run (CHECK_QUEUE=true).
    (tmp_path / "formal-queue.json").write_text(
        json.dumps(
            {
                "tasks": [{"nodeid": "example", "outcome": "passed"}],
                "ric3_not_run": [sample],
                "ric3_not_run_count": 1,
            }
        ),
        encoding="utf-8",
    )
    step_out = tmp_path / "gh_output"
    step_sum = tmp_path / "gh_summary"
    proc = subprocess.run(
        ["bash", "-ec", run_script],
        cwd=tmp_path,
        env={
            **os.environ,
            "CHECK_QUEUE": "true",
            "SHARD": "RVY tag controller",
            "PYTEST_FILTER": "tag_controller",
            "GITHUB_OUTPUT": str(step_out),
            "GITHUB_STEP_SUMMARY": str(step_sum),
            "FROST_REUSE_REPORT": "ci-reuse-report.jsonl",
        },
        text=True,
        capture_output=True,
        check=True,
    )
    expected_note = ci_formal.format_ric3_not_run([sample])
    assert expected_note in proc.stderr
    assert expected_note in step_sum.read_text(encoding="utf-8")

    # Path 2: warm reuse hit (CHECK_QUEUE=false, no formal-queue.json).
    (tmp_path / "formal-queue.json").unlink()
    warm_sum = tmp_path / "gh_summary_warm"
    warm_filter = (
        "((rvy and hybrid) or pointer_masking_hybrid) and not lq_l0_store_update"
    )
    warm_expected = sorted(t for t in listed if t.startswith("rvy_sail_ref_hybrid_"))
    warm_note = ci_formal.format_ric3_not_run(warm_expected)
    warm_proc = subprocess.run(
        ["bash", "-ec", run_script],
        cwd=tmp_path,
        env={
            **os.environ,
            "CHECK_QUEUE": "false",
            "SHARD": "RVY Zyhybrid",
            "PYTEST_FILTER": warm_filter,
            "GITHUB_OUTPUT": str(tmp_path / "gh_output_warm"),
            "GITHUB_STEP_SUMMARY": str(warm_sum),
            "FROST_REUSE_REPORT": "ci-reuse-report.jsonl",
        },
        text=True,
        capture_output=True,
        check=True,
    )
    assert warm_note in warm_proc.stderr
    assert warm_note in warm_sum.read_text(encoding="utf-8")

    # Warm reuse hit on an unaffected shard prints no Not run line.
    clean_sum = tmp_path / "gh_summary_clean"
    clean_proc = subprocess.run(
        ["bash", "-ec", run_script],
        cwd=tmp_path,
        env={
            **os.environ,
            "CHECK_QUEUE": "false",
            "SHARD": "Vector FP 512",
            "PYTEST_FILTER": "test_vec_fp_512",
            "GITHUB_OUTPUT": str(tmp_path / "gh_output_clean"),
            "GITHUB_STEP_SUMMARY": str(clean_sum),
            "FROST_REUSE_REPORT": "ci-reuse-report.jsonl",
        },
        text=True,
        capture_output=True,
        check=True,
    )
    assert "Not run (" not in clean_proc.stderr
    assert "Not run (" not in clean_sum.read_text(encoding="utf-8")

    # Malformed and unsupported expressions match pytest's verdict and fail closed.
    probe_exprs = [
        "",
        "   \t  ",
        "tag_controller\n",
        "tag_controller|hybrid",
        "tag_controller&hybrid",
        "tag_controller*",
        "tag_controller$1",
        "tag_controller;hybrid",
        "'tag_controller'",
        '"tag_controller"',
        "tag_controller and",
        "and tag_controller",
        "tag_controller or",
        "not",
        "(tag_controller",
        "tag_controller)",
        "()",
        "tag_controller hybrid",
        "a:b+c-d.e[f]\\g/h",
    ]
    for expr in probe_exprs:
        try:
            compiled = Expression.compile(expr)
        except SyntaxError:
            pytest_ok = False
            pytest_matches: list[str] | None = None
        else:
            pytest_ok = True
            pytest_matches = [
                name
                for name in sorted(listed)
                if compiled.evaluate(
                    lambda word, /, **kw: (
                        not kw
                        and word.casefold()
                        in (
                            f"tests/test_run_formal.py::TestFormalVerification"
                            f"::test_formal[{name}]"
                        ).casefold()
                    )
                )
            ]
        if pytest_ok:
            assert ci_formal.ric3_not_run_for_expression(expr) == pytest_matches, expr
        else:
            with pytest.raises(ValueError):
                ci_formal.ric3_not_run_for_expression(expr)
            bad_cli = subprocess.run(
                [
                    "python3",
                    "-S",
                    str(root / "tests/ci_formal.py"),
                    "ric3-not-run",
                    expr,
                ],
                text=True,
                capture_output=True,
            )
            assert bad_cli.returncode != 0, expr
            assert "ci_formal:" in bad_cli.stderr, (expr, bad_cli.stderr)
            bad_warm = subprocess.run(
                ["bash", "-ec", run_script],
                cwd=tmp_path,
                env={
                    **os.environ,
                    "CHECK_QUEUE": "false",
                    "SHARD": "RVY tag controller",
                    "PYTEST_FILTER": expr,
                    "GITHUB_OUTPUT": str(tmp_path / "gh_output_bad"),
                    "GITHUB_STEP_SUMMARY": str(tmp_path / "gh_summary_bad"),
                    "FROST_REUSE_REPORT": "ci-reuse-report.jsonl",
                },
                text=True,
                capture_output=True,
            )
            assert bad_warm.returncode != 0, expr
            assert "ci_formal:" in bad_warm.stderr, (expr, bad_warm.stderr)
