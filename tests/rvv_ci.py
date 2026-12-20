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

"""Select, run and report the generated vector shards in CI."""

import argparse
import csv
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any, NamedTuple, TextIO


class ShardPlan(NamedTuple):
    """Shard count and hosted limits for one selection and vector length."""

    shards: int
    deadline_minutes: int
    job_minutes: int


SUITE = "tests/test_riscv_vector_tests.py"
ROOT = Path(__file__).resolve().parents[1]
NATIVE = ["--rtl", "--simulator", "native"]
SLICES = 20
CYCLE_PROFILE = Path("tests/fixtures/rvv_ci_profile.csv")
FORM_PROFILE = Path("tests/fixtures/rvv_ci_form_times.csv")
COMPLETE_PROFILE = Path("tests/fixtures/rvv_ci_complete_times.csv")
FORM_PLANS = {
    128: ShardPlan(4, 92, 145),
    256: ShardPlan(7, 92, 145),
    512: ShardPlan(13, 96, 149),
}
COMPLETE_PLANS = {
    128: ShardPlan(7, 297, 350),
    256: ShardPlan(11, 296, 349),
    512: ShardPlan(26, 304, 357),
}
PROGRAMS_PER_WIDTH = 3017
FORMS_PER_WIDTH = 665
EXTRA_FP_PER_WIDTH = 1146
CRYPTO_MNEMONICS = (
    "vaesem",
    "vghsh",
    "vgmul",
    "vsha2ms",
    "vsha2ch",
    "vsha2cl",
    "vclmul",
    "vror",
)
SLICE_SECONDS = 90 * 60
RESULT_FILES = {
    "results.jsonl",
    "selected.txt",
    "summary.md",
    "shard.log",
    "simulator.json",
}


def result_manifest(output: Path, vlen: int, mode: str, part: str) -> dict:
    """Bind a successful shard's five files to its selection and runtime seed."""
    files = {}
    for name in sorted(RESULT_FILES):
        path = output / name
        if not path.is_file() or path.is_symlink() or not path.stat().st_size:
            raise ValueError(f"missing or empty result file: {path}")
        with path.open("rb") as stream:
            files[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    return {
        "vlen": vlen,
        "mode": mode,
        "part": part,
        "ddr_seed": os.environ.get("FROST_DDR_MODEL_SEED"),
        "files": files,
    }


def write_result_manifest(output: Path, vlen: int, mode: str, part: str) -> None:
    """Record the result digests before the separate packaging step."""
    manifest = result_manifest(output, vlen, mode, part)
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")


def verify_results(output: Path, vlen: int, mode: str, part: str) -> None:
    """Reject missing, changed, extra or misrouted evidence."""
    expected = result_manifest(output, vlen, mode, part)
    manifest = output / "manifest.json"
    if manifest.is_symlink() or json.loads(manifest.read_text()) != expected:
        raise ValueError(f"{output}: result manifest differs")
    if {path.name for path in output.iterdir()} != RESULT_FILES | {"manifest.json"}:
        raise ValueError(f"{output}: unexpected result files")


def package(
    output: Path, archive: Path, vlen: int, mode: str, part: str, outcome: str
) -> str:
    """Freeze the verified results or the available diagnostics of a failed run."""
    if outcome == "success":
        verify_results(output, vlen, mode, part)
    paths = sorted(path for path in output.rglob("*") if path.is_file())
    if not paths or any(path.is_symlink() for path in paths):
        raise ValueError(f"{output}: expected regular result files")
    with zipfile.ZipFile(archive, "x", zipfile.ZIP_DEFLATED) as bundle:
        for path in paths:
            bundle.write(path, path.relative_to(output))
    with archive.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def matrix(
    campaign: str,
    run_number: int,
    requested: str,
    slices_per_run: int = 1,
    *,
    crypto: bool = False,
) -> list[dict]:
    """Return one row per runner that will simulate programs."""
    if not 1 <= slices_per_run <= SLICES:
        raise ValueError(f"slices per run must be between 1 and {SLICES}")
    if requested:
        if campaign == "complete":
            raise ValueError("choose either a slice or the complete campaign")
        shard_options("slice", requested)
        parts = [requested]
    elif campaign == "complete" or slices_per_run == SLICES:
        mode, plans = (
            ("complete", COMPLETE_PLANS)
            if campaign == "complete"
            else ("forms", FORM_PLANS)
        )
        return [
            {
                "vlen": width,
                "mode": mode,
                "part": f"{k}/{plan.shards}",
                "step_minutes": plan.deadline_minutes + 3,
                "job_minutes": plan.job_minutes,
            }
            for width, plan in reversed(list(plans.items()))
            for k in range(1, plan.shards + 1)
        ]
    else:
        start = run_number * slices_per_run
        parts = [str((start + offset) % SLICES) for offset in range(slices_per_run)]
    rows = [
        {"vlen": width, "mode": "slice", "part": part}
        for width in reversed(list(COMPLETE_PLANS))
        for part in parts
    ]
    if crypto:
        rows.extend(
            {"vlen": width, "mode": "crypto", "part": "all"}
            for width in reversed(list(COMPLETE_PLANS))
        )
    return rows


def shard_options(mode: str, part: str, *, root: Path = Path(".")) -> list[str]:
    """Keep slice numbering stable and balance the full selections by profile."""
    if mode == "crypto":
        if part != "all":
            raise ValueError("the crypto selection runs as a single shard per width")
        return ["--one-per-form", "--pattern", rf"^({'|'.join(CRYPTO_MNEMONICS)})\.vv$"]
    if mode == "slice":
        if part not in {str(k) for k in range(SLICES)}:
            raise ValueError("slice must be an integer from 0 to 19")
        return ["--one-per-form", "--shard", f"{int(part) + 1}/{SLICES}"]
    if mode == "forms":
        return [
            "--one-per-form",
            "--shard-profile",
            str(root / FORM_PROFILE),
            "--shard",
            part,
        ]
    return ["--shard-profile", str(root / COMPLETE_PROFILE), "--shard", part]


def profile_names(profile: Path, vlen: int) -> set[str]:
    """Read the pinned identities independently of the submitted artifacts."""
    with (ROOT / profile).open() as stream:
        names = [
            row["name"] for row in csv.DictReader(stream) if int(row["vlen"]) == vlen
        ]
    if not names or len(set(names)) != len(names):
        raise ValueError(f"empty or duplicate inventory in {profile} for VLEN {vlen}")
    return set(names)


def check_crypto_bodies(stage2: Path, names: list[str], vlen: int) -> dict[str, int]:
    """Require unmasked, nonempty bodies followed by merged Spike checks."""
    forms = {f"{op}_vv" for op in CRYPTO_MNEMONICS}
    expected = {
        n for n in profile_names(FORM_PROFILE, vlen) if n.rsplit("-", 1)[0] in forms
    }
    if len(names) != len(forms) or set(names) != expected:
        raise ValueError(f"crypto selection differs from pinned forms at VLEN {vlen}")
    counts = {}
    for name in names:
        mnemonic = re.escape(name.rsplit("-", 1)[0].replace("_", "."))
        body = re.compile(
            rf"^li t0, [1-9]\d*\nvsetvli t1, t0, [^\n]+\n{mnemonic} [^\n]+$",
            re.M,
        )
        code = (stage2 / f"{name}.S").read_text().split("RVTEST_CODE_END", 1)[0]
        count = 0
        for case in code.split("# -------------- TEST BEGIN")[1:]:
            match = body.search(case)
            if (
                match
                and "v0.t" not in match[0]
                and re.search(
                    r"(?m)^[ \t]*TEST_CASE\(\d+, t0, 0x[0-9a-fA-F]+, ld t0,",
                    case[match.end() :],
                )
            ):
                count += 1
        if not count:
            raise ValueError(f"{name} has no checked nonzero-VL body")
        counts[name] = count
    return counts


def check_campaign(rows: list[dict], vlen: int) -> int:
    """Check a size-validated union against its profile and count additional FP splits."""
    from test_riscv_vector_tests import instruction_class

    full = profile_names(COMPLETE_PROFILE, vlen)
    push = profile_names(FORM_PROFILE, vlen)
    if (
        not push <= full
        or len(push) != FORMS_PER_WIDTH
        or len(full) != PROGRAMS_PER_WIDTH
    ):
        raise ValueError(f"invalid pinned selection for VLEN {vlen}")
    # The caller enforces the requested campaign's size before this comparison.
    complete = len(rows) == PROGRAMS_PER_WIDTH
    profile, expected, kind = (
        (COMPLETE_PROFILE, full, "complete")
        if complete
        else (FORM_PROFILE, push, "push")
    )
    observed = {row["name"] for row in rows}
    if observed != expected or len(rows) != len(expected):
        raise ValueError(f"results differ from pinned {kind} inventory for VLEN {vlen}")
    digest = hashlib.sha256((ROOT / profile).read_bytes()).hexdigest()
    if any(row["profile_sha256"] != digest for row in rows):
        raise ValueError(f"wrong {kind} profile for VLEN {vlen}")
    if not complete:
        return 0
    extra = sum(instruction_class(name) == "float" for name in observed - push)
    if extra != EXTRA_FP_PER_WIDTH:
        raise ValueError(
            f"expected {EXTRA_FP_PER_WIDTH} additional FP splits, got {extra}"
        )
    return extra


def reproduce(vlen: int, selection: list[str]) -> str:
    """Print a local command with the shard's memory settings."""
    command = [
        "./scripts/frost.py",
        "run",
        "python3",
        SUITE,
        *NATIVE,
        "--sim-threads",
        "4",
        "--vlen",
        str(vlen),
        *selection,
    ]
    seed = os.environ.get("FROST_DDR_MODEL_SEED")
    prefix = f"FROST_DDR_MODEL_SEED={shlex.quote(seed)} " if seed else ""
    return prefix + shlex.join(command)


def iter_rows(path: Path) -> Iterator[dict]:
    """Yield completed results up to the first unreadable record."""
    with path.open("rb") as stream:
        for number, line in enumerate(stream, 1):
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise ValueError(f"{path.name}:{number}: {exc}") from exc
            if not isinstance(row, dict) or not isinstance(row.get("name"), str):
                raise ValueError(f"{path.name}:{number}: result needs a program name")
            yield row


def read_rows(path: Path) -> list[dict]:
    """Require the entire shard results file to be readable."""
    return list(iter_rows(path))


def check_rows(
    names: list[str], rows: list[dict], vlen: int
) -> tuple[int, list[str], list[str]]:
    """Check the selection, observed runs and assertion-enabled passes."""
    expected = set(names)
    seen = set()
    passed = set()
    ran = 0
    errors = []
    for row in rows:
        name = row["name"]
        if name in seen:
            errors.append(f"Duplicate result for {name}")
            passed.discard(name)
            continue
        seen.add(name)
        cycles = row.get("cycles")
        wall = row.get("wall_seconds")
        image = row.get("image_sha256")
        executed = type(cycles) is int and cycles > 0
        ran += int(executed)
        if (
            row.get("vlen") == vlen
            and row.get("simulator") == "native"
            and row.get("verdict") == "PASS"
            and executed
            and isinstance(wall, (float, int))
            and not isinstance(wall, bool)
            and math.isfinite(wall)
            and wall > 0
            and row.get("assertions_armed") is True
            and isinstance(image, str)
            and re.fullmatch("[0-9a-f]{64}", image)
        ):
            passed.add(name)
    if not names:
        errors.append("Zero programs selected")
    if len(names) != len(expected):
        errors.append("Duplicate names in the selection")
    if not ran:
        errors.append("Zero programs ran with a recorded cycle count")
    if expected != seen:
        errors.append("Result names do not match the selection")
    return ran, sorted(expected - passed), errors


def run_until(command: list[str], deadline: float, transcript: TextIO) -> int:
    """Stop the suite and its active tools when the shard budget expires."""
    print(shlex.join(command), file=transcript, flush=True)
    with subprocess.Popen(
        command, start_new_session=True, stdout=transcript, stderr=subprocess.STDOUT
    ) as process:
        try:
            return process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            # Let a model build release its make process group first.
            process.send_signal(signal.SIGINT)
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=2)
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            raise


def save_failure(work: Path, output: Path, name: str, row: dict) -> str:
    """Keep the native output or build diagnostic and describe it in the summary."""
    if Path(name).name != name or name in {".", ".."}:
        return "Invalid program name."
    source = work / "images" / name / "native.log"
    log = Path("failures") / f"{name}.log"
    message = row.get("message")
    if not isinstance(message, str):
        message = ""
    reason = message.removesuffix(f" ({source})")
    if source.is_file() or message:
        (output / log).parent.mkdir(exist_ok=True)
        if source.is_file():
            shutil.copyfile(source, output / log)
        else:
            (output / log).write_text(message + "\n")
        if message:
            row["message"] = f"{reason} ({log})"
        detail = reason.splitlines()[0] if reason else "No verified pass"
        return f"{detail}. See `{log}` in the shard artifact."
    return "No verified pass." if row else "No result recorded."


def rotation_source_weights(vlen: int) -> dict[str, int]:
    """Read the pinned source weights for the one-per-form rotation."""
    with (ROOT / CYCLE_PROFILE).open() as stream:
        weights = {
            row["name"]: int(row["source_weight"])
            for row in csv.DictReader(stream)
            if int(row["vlen"]) == vlen and row["form_weight"]
        }
    if len(weights) != FORMS_PER_WIDTH:
        raise ValueError(f"Incomplete rotation inventory at VLEN {vlen}")
    return weights


def rotation_names(vlen: int, part: str) -> list[str]:
    """Compute the requested slice independently of the generated Makefrag."""
    from test_riscv_vector_tests import select_shard

    return select_shard(rotation_source_weights(vlen), int(part) + 1, SLICES)


def run_shard(
    vlen: int, mode: str, part: str, output: Path, prebuilt: Path | None
) -> int:
    """Run one shard and leave its command and per-program evidence."""
    from test_riscv_vector_tests import parse_makefrag

    selection = shard_options(mode, part)
    seconds = SLICE_SECONDS
    if mode not in ("slice", "crypto"):
        plan = (FORM_PLANS if mode == "forms" else COMPLETE_PLANS)[vlen]
        if part not in {f"{k}/{plan.shards}" for k in range(1, plan.shards + 1)}:
            raise ValueError(f"invalid {mode} shard for VLEN {vlen}: {part}")
        seconds = plan.deadline_minutes * 60

    output.mkdir(parents=True, exist_ok=True)
    results = output / "results.jsonl"
    manifest = output / "simulator.json"
    selected = output / "selected.txt"
    for old in (
        results,
        manifest,
        selected,
        output / "manifest.json",
        *(output / "failures").glob("*.log"),
    ):
        old.unlink(missing_ok=True)
    if (output / "failures").is_dir():
        (output / "failures").rmdir()
    summary = output / "summary.md"
    summary.write_text(
        f"### Generated vectors at VLEN {vlen}, {mode} {part}\n\n"
        f"```sh\n{reproduce(vlen, selection)}\n```\n"
    )
    deadline = time.monotonic() + seconds
    with (
        tempfile.TemporaryDirectory(prefix="rvv-ci-") as tmp,
        summary.open("a") as log,
        (output / "shard.log").open("w") as transcript,
    ):
        work = Path(tmp)
        executable = prebuilt or work / "model/frost-native"
        command = [
            sys.executable,
            "-u",
            str(ROOT / SUITE),
            *NATIVE,
            "--vlen",
            str(vlen),
            "--workdir",
            str(work),
        ]
        try:
            if prebuilt is None:
                build = [*command, "--sim-threads", "4", "--build-sim", str(executable)]
                if run_until(build, deadline, transcript):
                    print(
                        "\nSimulator build failed. Zero programs ran. See `shard.log`.",
                        file=log,
                    )
                    return 1
            shutil.copyfile(f"{executable}.json", manifest)
            status = run_until(
                [
                    *command,
                    "--prebuilt-sim",
                    str(executable),
                    *shard_options(mode, part, root=ROOT),
                    "--results-jsonl",
                    str(results),
                ],
                deadline,
                transcript,
            )
        except subprocess.TimeoutExpired:
            print(
                f"\nShard exceeded its {seconds:g}-second deadline. See `shard.log`.",
                file=log,
            )
            status = 1
        except OSError as exc:
            print(f"\nCould not run the suite: {exc}", file=log)
            return 1
        makefrag = work / "Makefrag"
        if not makefrag.exists():
            print(
                "\nThe suite stopped before recording its selection. See `shard.log`.",
                file=log,
            )
            return 1
        names = parse_makefrag(makefrag.read_text())
        selected.write_text("".join(f"{name}\n" for name in names))
        rows: list[dict] = []
        read_error = ""
        try:
            rows.extend(iter_rows(results))
        except (OSError, ValueError) as exc:
            read_error = f"Could not read the results: {exc}"
        ran, failed, errors = check_rows(names, rows, vlen)
        if mode == "slice" and sorted(names) != rotation_names(vlen, part):
            errors.append(f"Executed selection differs from rotation slice {part}")
        if read_error:
            errors.append(read_error)
        expected = PROGRAMS_PER_WIDTH if mode == "complete" else FORMS_PER_WIDTH
        if mode == "crypto":
            expected = len(CRYPTO_MNEMONICS)
            try:
                counts = check_crypto_bodies(work / "stage2", names, vlen)
                print(f"\nChecked nonzero-VL bodies: {counts}", file=log)
            except (OSError, ValueError) as exc:
                errors.append(str(exc))
        try:
            count = json.loads((work / "selection.json").read_text())["selection_count"]
            if type(count) is not int or count != expected:
                errors.append(
                    f"Expected {expected} programs before sharding, found {count}"
                )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            errors.append(f"Could not read the selection count: {exc}")
        print(
            f"\n{len(names)} selected, {ran} ran, {len(failed)} failed or unverified.",
            file=log,
        )
        for error in errors:
            print(f"\n{error}.", file=log)
        by_name = {row["name"]: row for row in rows}
        for name in failed:
            detail = save_failure(work, output, name, by_name.get(name, {}))
            print(f"\n`{name}` at VLEN {vlen}: {detail}\n", file=log)
            print(f"```sh\n{reproduce(vlen, ['--test', name])}\n```", file=log)
        if failed and rows and not read_error:
            temp = results.with_suffix(".tmp")
            temp.write_text("".join(json.dumps(row) + "\n" for row in rows))
            temp.replace(results)
        if status or errors or failed:
            return 1
        # The suite checked the native executable against its settings and
        # sources. Require the same manifest and binary in the saved evidence.
        with executable.open("rb") as binary:
            digest = hashlib.file_digest(binary, "sha256").hexdigest()
        saved = json.loads(manifest.read_text())
        if (
            manifest.read_bytes() != Path(f"{executable}.json").read_bytes()
            or not isinstance(saved, dict)
            or saved.get("sha256") != digest
        ):
            raise ValueError("simulator manifest or executable digest differs")
        return 0


def collect(
    artifacts: Path, output: Path, shard_status: str = "success", *, forms: bool = False
) -> int:
    """Verify each width's full union and keep the merged evidence."""
    from rvv_simulator import VectorSimulator, file_sha256, native_source_identity
    from test_riscv_vector_tests import DEFAULT_DDR_BYTES, SUITE_DIR, merge_results

    output.mkdir(parents=True, exist_ok=True)
    for name in ("evidence.json", "summary.md"):
        (output / name).unlink(missing_ok=True)
    widths: list[dict[str, Any]] = []
    title = "One program per form" if forms else "Complete generated vector campaign"
    lines = [f"### {title}", ""]
    sources = native_source_identity(os.environ.copy())
    plans = FORM_PLANS if forms else COMPLETE_PLANS
    expected = FORMS_PER_WIDTH if forms else PROGRAMS_PER_WIDTH
    for vlen, plan in plans.items():
        merged = output / f"v{vlen}.jsonl"
        merged.unlink(missing_ok=True)
        item: dict[str, Any] = {"vlen": vlen, "passed": False}
        widths.append(item)
        try:
            shards = sorted(artifacts.glob(f"rvv-v{vlen}-*"))
            if len(shards) != plan.shards:
                raise ValueError(f"expected {plan.shards} shards, found {len(shards)}")
            settings = VectorSimulator(
                "native", vlen, DEFAULT_DDR_BYTES, 1
            ).model_settings
            binaries = {}
            selected_count = 0
            ran = 0
            failed = []
            errors: list[str] = []
            remaining = {f"{i}/{plan.shards}" for i in range(1, plan.shards + 1)}
            for shard in shards:
                manifest = json.loads((shard / "simulator.json").read_text())
                if (
                    not isinstance(manifest, dict)
                    or manifest.get("sources") != sources
                    or manifest.get("settings") != settings
                    or not isinstance(manifest.get("sha256"), str)
                    or not re.fullmatch("[0-9a-f]{64}", manifest["sha256"])
                ):
                    raise ValueError(f"{shard.name}: native simulator identity differs")
                binaries[shard.name] = manifest["sha256"]
                evidence = json.loads((shard / "manifest.json").read_text())
                part = evidence.get("part") if isinstance(evidence, dict) else None
                if not isinstance(part, str) or part not in remaining:
                    raise ValueError(f"{shard.name}: duplicate or unexpected shard")
                remaining.remove(part)
                verify_results(shard, vlen, "forms" if forms else "complete", part)
                names = (shard / "selected.txt").read_text().splitlines()
                runs, failures, issues = check_rows(
                    names, read_rows(shard / "results.jsonl"), vlen
                )
                selected_count += len(names)
                ran += runs
                failed.extend(failures)
                errors.extend(f"{shard.name}: {issue}" for issue in issues)
            item.update(settings=settings, executables=binaries)
            paths = [shard / "results.jsonl" for shard in shards]
            status = merge_results(paths, merged)
            rows = read_rows(merged)
            item.update(
                selected=selected_count,
                ran=ran,
                failures=sorted(failed),
                errors=errors,
                results_sha256=hashlib.sha256(merged.read_bytes()).hexdigest(),
            )
            if status or failed or errors or len(rows) != expected:
                raise ValueError(
                    f"{len(rows)} results, {ran} ran, {len(failed)} failed"
                )
            extra = check_campaign(rows, vlen)
            item["additional_fp"] = extra
            item["passed"] = True
            detail = (
                f" including {extra:,} FP splits outside the push selection"
                if extra
                else ""
            )
            lines.append(f"- VLEN {vlen} passed all {ran} programs{detail}.")
        except (OSError, KeyError, ValueError) as exc:
            item["error"] = str(exc)
            lines.append(f"- VLEN {vlen} failed verification: {exc}")
    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], text=True, cwd=ROOT
    ).strip()
    if shard_status != "success":
        lines.append(f"\nThe shard jobs ended with status `{shard_status}`.")
    passed = shard_status == "success" and all(item["passed"] for item in widths)
    if passed:
        total = sum(item["ran"] for item in widths)
        lines.append(f"\nAll {total:,} programs passed with assertions armed.")
    evidence = {
        "commit": commit,
        "run_url": os.environ.get("FROST_RVV_RUN_URL"),
        "image_id": os.environ.get("FROST_RVV_IMAGE_ID"),
        "ddr_seed": os.environ.get("FROST_DDR_MODEL_SEED"),
        "shard_status": shard_status,
        "passed": passed,
        "sources": sources,
        "widths": widths,
        "tools": {
            name: file_sha256(SUITE_DIR / "build" / name)
            for name in ("generator", "merger", "pspike")
        },
    }
    (output / "evidence.json").write_text(json.dumps(evidence, indent=2) + "\n")
    (output / "summary.md").write_text("\n".join(lines) + "\n")
    return int(not evidence["passed"])


def main() -> int:
    """Select the workflow matrix or run its checks."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("matrix")
    plan.add_argument(
        "--campaign", choices=("rotation", "complete"), default="rotation"
    )
    plan.add_argument("--run-number", type=int, required=True)
    plan.add_argument("--slices-per-run", type=int, default=1)
    plan.add_argument("--slice", default="")
    plan.add_argument(
        "--crypto", action="store_true", help="add the fixed PR crypto cases"
    )
    shard_modes = ("slice", "crypto", "forms", "complete")
    run = commands.add_parser("run")
    run.add_argument("vlen", type=int, choices=COMPLETE_PLANS)
    run.add_argument("mode", choices=shard_modes)
    run.add_argument("part")
    run.add_argument("--output", type=Path, default=Path("rvv-results"))
    run.add_argument("--prebuilt-sim", type=Path)
    manifest = commands.add_parser("manifest")
    pack = commands.add_parser("package")
    for command in (manifest, pack):
        command.add_argument("vlen", type=int, choices=COMPLETE_PLANS)
        command.add_argument("mode", choices=(*shard_modes, "corners"))
        command.add_argument("part")
    pack.add_argument("outcome", choices=("success", "failure", "skipped", "cancelled"))
    pack.add_argument("archive", type=Path)
    merge = commands.add_parser("collect")
    merge.add_argument("artifacts", type=Path)
    merge.add_argument("output", type=Path)
    merge.add_argument("--shard-status", default="success")
    merge.add_argument("--forms", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "matrix":
            rows = matrix(
                args.campaign,
                args.run_number,
                args.slice,
                args.slices_per_run,
                crypto=args.crypto,
            )
            print(json.dumps({"include": rows}, separators=(",", ":")))
            return 0
        if args.command == "collect":
            return collect(
                args.artifacts, args.output, args.shard_status, forms=args.forms
            )
        if args.command == "manifest":
            write_result_manifest(Path("rvv-results"), args.vlen, args.mode, args.part)
            return 0
        if args.command == "package":
            print(
                package(
                    Path("rvv-results"),
                    args.archive,
                    args.vlen,
                    args.mode,
                    args.part,
                    args.outcome,
                )
            )
            return 0
        status = run_shard(
            args.vlen, args.mode, args.part, args.output, args.prebuilt_sim
        )
        if status == 0:
            write_result_manifest(args.output, args.vlen, args.mode, args.part)
        return status
    except ValueError as exc:
        parser.exit(2, f"error: {exc}\n")


if __name__ == "__main__":
    sys.exit(main())
