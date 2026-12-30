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
    # All workflow pytest_filter entries (test-formal and test-synthesis) are
    # accepted and match pytest's selection over excluded proofs.
    workflow_filters = [
        (shard["shard"], shard["pytest_filter"])
        for shard in ci["jobs"]["test-formal"]["strategy"]["matrix"]["include"]
    ] + [
        (f"test-synthesis:{row['shard']}", row["pytest_filter"])
        for row in ci["jobs"]["test-synthesis"]["strategy"]["matrix"]["include"]
    ]
    for label, expr in workflow_filters:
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
        assert ci_formal.ric3_not_run_for_expression(expr) == expected_matches, label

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
        json.dumps({"tasks": [{"nodeid": "example", "outcome": "passed"}]}),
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
    expected_note = ci_formal.format_ric3_not_run(tagctl_expected)
    assert expected_note in proc.stderr
    assert expected_note in step_sum.read_text(encoding="utf-8")

    # Missing filter (variable unset) lists every excluded proof on both paths.
    assert ci_formal.ric3_not_run_for_expression(None) == sorted(listed)
    all_note = ci_formal.format_ric3_not_run(sorted(listed))
    for flag in ([], ["-S"]):
        missing_cli = subprocess.run(
            ["python3", *flag, str(root / "tests/ci_formal.py"), "ric3-not-run"],
            text=True,
            capture_output=True,
            check=True,
        )
        assert missing_cli.stdout.strip() == all_note
    for check_queue in ("true", "false"):
        unset_env = {
            **os.environ,
            "CHECK_QUEUE": check_queue,
            "SHARD": "All",
            "GITHUB_OUTPUT": str(tmp_path / f"gh_output_unset_{check_queue}"),
            "GITHUB_STEP_SUMMARY": str(tmp_path / f"gh_summary_unset_{check_queue}"),
            "FROST_REUSE_REPORT": "ci-reuse-report.jsonl",
        }
        unset_env.pop("PYTEST_FILTER", None)
        unset_proc = subprocess.run(
            ["bash", "-ec", run_script],
            cwd=tmp_path,
            env=unset_env,
            text=True,
            capture_output=True,
            check=True,
        )
        assert all_note in unset_proc.stderr
        assert all_note in Path(unset_env["GITHUB_STEP_SUMMARY"]).read_text(
            encoding="utf-8"
        )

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

    # Every accepted sample means the same in pinned pytest (one direction).
    accepted_samples = [
        "tag_controller",
        "test_formal[RVY_SAIL_REF_]",
        "(rvy and hybrid)",
        "( rvy and hybrid )",
        "test_formal[rvy_sail_ref_]",
        "not tag_controller",
    ]
    for expr in accepted_samples:
        compiled = Expression.compile(expr)
        expected = [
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
        assert ci_formal.ric3_not_run_for_expression(expr) == expected, expr

    # Refused samples exit nonzero on both summary paths, with and without -S.
    (tmp_path / "formal-queue.json").write_text(
        json.dumps({"tasks": [{"nodeid": "example", "outcome": "passed"}]}),
        encoding="utf-8",
    )
    refused_samples = [
        "",
        " ",
        " tag_controller",
        "tag_controller ",
        "tag_controller  and hybrid",
        "tag_controller\thybrid",
        "tag_controller\nhybrid",
        "\ntag_controller",
        "\u017fail",
        "tag_controller|hybrid",
        "tag_controller&hybrid",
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
        "a:b",
        "a.b",
        "a-b",
        "parametrize",
        "not parametrize",
        "pytestmark",
        "formal",
        "tests",
        "test_formal",
    ]
    for expr in refused_samples:
        with pytest.raises(ValueError):
            ci_formal.ric3_not_run_for_expression(expr)
        for flag in ([], ["-S"]):
            bad_cli = subprocess.run(
                [
                    "python3",
                    *flag,
                    str(root / "tests/ci_formal.py"),
                    "ric3-not-run",
                    expr,
                ],
                text=True,
                capture_output=True,
            )
            assert bad_cli.returncode != 0, (expr, flag)
            assert "ci_formal:" in bad_cli.stderr, (expr, flag, bad_cli.stderr)
        for check_queue in ("true", "false"):
            bad_sum = subprocess.run(
                ["bash", "-ec", run_script],
                cwd=tmp_path,
                env={
                    **os.environ,
                    "CHECK_QUEUE": check_queue,
                    "SHARD": "RVY tag controller",
                    "PYTEST_FILTER": expr,
                    "GITHUB_OUTPUT": str(tmp_path / "gh_output_bad"),
                    "GITHUB_STEP_SUMMARY": str(tmp_path / "gh_summary_bad"),
                    "FROST_REUSE_REPORT": "ci-reuse-report.jsonl",
                },
                text=True,
                capture_output=True,
            )
            assert bad_sum.returncode != 0, (expr, check_queue)
            assert "ci_formal:" in bad_sum.stderr, (expr, check_queue, bad_sum.stderr)
