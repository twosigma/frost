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

"""Tests for asic/orfs.py, which runs the OpenROAD flow in its pinned image."""

import contextlib
import json
import math
import os
import re
import select
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml  # type: ignore[import-untyped]

import asic.orfs as orfs

ASIC_DIRECTORY = orfs.REPOSITORY_ROOT / "asic"


def test_orfs_image_is_pinned_by_digest() -> None:
    """The flow runs one exact image, whatever the tag later points to."""
    assert re.fullmatch(r"openroad/orfs:[\w.-]+@sha256:[0-9a-f]{64}", orfs.ORFS_IMAGE)


def _check_pin_access_reuse(config: str) -> None:
    """Check literal Make settings before allowing saved pin access to be reused."""
    guarded = {
        "DETAILED_ROUTE_ARGS",
        "SKIP_INCREMENTAL_REPAIR",
        "SKIP_ANTENNA_REPAIR",
        "SKIP_ANTENNA_REPAIR_POST_DRT",
        "RECOVER_POWER",
    }
    settings: dict[str, str] = {}
    depth = 0
    definitions = 0
    for raw in re.sub(r"\\\r?\n", " ", config).splitlines():
        line = raw.partition("#")[0].strip()
        if re.match(r"^(ifeq|ifneq|ifdef|ifndef)\b", line):
            depth += 1
        if re.match(r"^(?:(?:export|override)\s+)*define\b", line):
            definitions += 1
        if guarded.intersection(re.findall(r"\b\w+\b", line)):
            assert not re.search(r"\boverride\b", line), (
                f"guarded setting in an override directive: {line}"
            )
            assert depth == 0, f"guarded setting in a conditional: {line}"
            assert definitions == 0 and not raw.startswith("\t"), (
                f"cannot evaluate guarded setting: {line}"
            )
            assignment = re.fullmatch(
                r"(?:export\s+)?(\w+)\s*(::=|:=|\?=|=)\s*([-\w. \t]*)", line
            )
            assert assignment and assignment[1] in guarded, (
                f"cannot evaluate guarded setting: {line}"
            )
            name, _, value = assignment.groups()
            assert name not in settings, f"duplicate assignment to {name}"
            settings[name] = value.strip()
        if re.match(r"^endif\b", line):
            depth -= 1
            assert depth >= 0, "unmatched endif"
        if re.match(r"^endef\b", line):
            definitions -= 1
            assert definitions >= 0, "unmatched endef"
    assert depth == 0, "unterminated conditional"
    assert definitions == 0, "unterminated define"
    if "-no_pin_access" not in settings.get("DETAILED_ROUTE_ARGS", "").split():
        return

    for setting in (
        "SKIP_INCREMENTAL_REPAIR",
        "SKIP_ANTENNA_REPAIR",
        "SKIP_ANTENNA_REPAIR_POST_DRT",
    ):
        assert settings.get(setting) == "1", (
            f"-no_pin_access requires {setting}=1 so repairs cannot invalidate "
            "the saved pin access"
        )
    assert settings.get("RECOVER_POWER", "0") == "0", (
        "-no_pin_access requires RECOVER_POWER=0 so power recovery cannot resize cells"
    )
    assert orfs.ORFS_IMAGE == (
        "openroad/orfs:26Q3-705-gecb3cfdeb"
        "@sha256:6da005d1c3447799f7401215174196c75ba9ec7e28417624d0c20225f85d594c"
    ), (
        "ORFS_IMAGE changed: recheck detail_route.tcl's default arguments and "
        "pin access assumptions before updating DETAILED_ROUTE_ARGS and this guard"
    )


def test_pin_access_reuse_requires_disabled_repairs_and_pinned_defaults() -> None:
    """Pin access is reusable only while cells and their placement stay unchanged."""
    _check_pin_access_reuse((ASIC_DIRECTORY / "config.mk").read_text())


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ("", None),
        ("export RECOVER_POWER := 20", "requires RECOVER_POWER=0"),
        ("SKIP_INCREMENTAL_REPAIR = 0", "requires SKIP_INCREMENTAL_REPAIR=1"),
        ("SKIP_ANTENNA_REPAIR = 1", "duplicate assignment"),
        ("DETAILED_ROUTE_ARGS += -no_pin_access", "cannot evaluate"),
        ("override RECOVER_POWER = 0", "override directive"),
        ("export override RECOVER_POWER = 0", "override directive"),
        ("ifdef OPTIONAL\nRECOVER_POWER = 0\nendif", "conditional"),
        ("ifdef RECOVER_POWER\nendif", "conditional"),
        ("RECOVER_POWER = $(POWER)", "cannot evaluate"),
        ("RECOVER_POWER != echo 0", "cannot evaluate"),
        ("route: RECOVER_POWER = 0", "cannot evaluate"),
        ("define RECOVER_POWER\n0\nendef", "cannot evaluate"),
        ("define OPTIONS\nRECOVER_POWER = 0\nendef", "cannot evaluate"),
        ("route:\n\tRECOVER_POWER = 0", "cannot evaluate"),
    ],
)
def test_pin_access_guard_checks_make_assignments(
    change: str, error: str | None
) -> None:
    """Assignment syntax cannot hide settings that invalidate saved pin access."""
    config = (
        "export DETAILED_ROUTE_ARGS := -verbose 1 \\\n  -no_pin_access # reuse\n"
        "SKIP_INCREMENTAL_REPAIR = 1\n"
        "export SKIP_ANTENNA_REPAIR ::= 1\n"
        "SKIP_ANTENNA_REPAIR_POST_DRT ?= 1\n"
    )
    if change == "SKIP_INCREMENTAL_REPAIR = 0":
        config = config.replace("SKIP_INCREMENTAL_REPAIR = 1", change)
    else:
        config += change
    if error is None:
        _check_pin_access_reuse(config)
    else:
        with pytest.raises(AssertionError, match=error):
            _check_pin_access_reuse(config)


def _asic_workflow() -> dict[object, object]:
    """Return .github/workflows/asic.yml as YAML reads it."""
    loaded = yaml.safe_load(
        (orfs.REPOSITORY_ROOT / ".github" / "workflows" / "asic.yml").read_text()
    )
    assert isinstance(loaded, dict)
    return loaded


def _asic_steps(job: str) -> dict[str, dict[str, object]]:
    """Return a job's steps by name, in order."""
    jobs = _asic_workflow()["jobs"]
    assert isinstance(jobs, dict)
    return {step["name"]: step for step in jobs[job]["steps"]}


def test_asic_workflow_triggers_and_concurrency() -> None:
    """Completed main CI runs, run-asic PRs, and manual runs; no run cancels main's."""
    workflow = _asic_workflow()
    # PyYAML reads the "on" key as True.
    assert workflow[True] == {
        "workflow_run": {
            "workflows": ["CI"],
            "types": ["completed"],
            "branches": ["main"],
        },
        "pull_request": {"branches": ["main"], "types": ["labeled"]},
        "workflow_dispatch": None,
    }
    assert workflow["concurrency"] == {
        "group": (
            "${{ github.workflow }}-${{ github.event.pull_request.number || "
            "github.ref }}${{ github.event.action == 'labeled' && "
            "github.event.label.name != 'run-asic' && '-label' || '' }}"
            "${{ github.event_name == 'workflow_run' && "
            "(github.event.workflow_run.conclusion == 'cancelled' || "
            "github.event.workflow_run.event == 'pull_request') && "
            "format('-skip-{0}', github.run_id) || '' }}"
        ),
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }
    assert workflow["permissions"] == {"contents": "read"}
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    gate_if = str(jobs["gate"]["if"])
    assert "github.event_name != 'workflow_run'" in gate_if
    assert "github.event.workflow_run.conclusion != 'cancelled'" in gate_if
    assert "github.event.workflow_run.event != 'pull_request'" in gate_if
    expected_ref = (
        "${{ github.event_name == 'workflow_run' && "
        "github.event.workflow_run.head_sha || '' }}"
    )
    for job_name in ("build-docker", "asic-flow-synth"):
        checkouts = [
            step
            for step in jobs[job_name]["steps"]
            if str(step.get("uses", "")).startswith("actions/checkout@")
        ]
        assert len(checkouts) == 1
        assert checkouts[0]["with"]["ref"] == expected_ref


@pytest.mark.parametrize(
    ("event", "added", "labeled", "runs"),
    [
        ("workflow_run", "", "false", "true"),
        ("workflow_dispatch", "", "false", "true"),
        ("pull_request", "run-asic", "true", "true"),
        ("pull_request", "documentation", "true", "false"),
        ("pull_request", "documentation", "false", "false"),
    ],
)
def test_asic_workflow_gate_runs_the_flow_for_the_run_asic_label(
    tmp_path: Path, event: str, added: str, labeled: str, runs: str
) -> None:
    """Another label starts only the gate, which skips the image and the flow."""
    gate = _asic_steps("gate")["Decide whether the flow runs"]
    output = tmp_path / "output"
    environment = {
        **os.environ,
        "EVENT": event,
        "ACTION": "labeled" if event == "pull_request" else "",
        "ADDED": added,
        "LABELED": labeled,
        "GITHUB_OUTPUT": str(output),
    }
    subprocess.run(["bash", "-e", "-c", str(gate["run"])], env=environment, check=True)
    assert output.read_text() == f"run={runs}\n"


# The longest that each setup step took in four earlier runs of the job, in
# seconds; each step's limit is at least three times that.
MEASURED_SETUP_SECONDS = {
    "Checkout repository": 5,
    "Free disk space": 165,
    "Download Docker image": 98,
    "Load Docker image": 49,
}


def test_asic_workflow_runs_one_flow_job_within_its_limits() -> None:
    """One flow job, with a limit for each step and the job's limit their sum."""
    jobs = _asic_workflow()["jobs"]
    assert isinstance(jobs, dict)
    assert set(jobs) == {"gate", "build-docker", "asic-flow-synth"}
    assert jobs["build-docker"]["needs"] == "gate"
    assert jobs["build-docker"]["if"] == "${{ needs.gate.outputs.run == 'true' }}"
    job = jobs["asic-flow-synth"]
    assert job["needs"] == "build-docker" and "if" not in job
    steps = _asic_steps("asic-flow-synth")
    assert list(steps) == [
        "Checkout repository",
        "Free disk space",
        "Enable swap",
        "Download Docker image",
        "Load Docker image",
        "Run synthesis and floorplanning",
        "Remove the flow's containers",
        "Show disk and memory use",
        "Publish the summary",
        "Upload logs and reports",
    ]
    run = steps["Run synthesis and floorplanning"]
    assert " ".join(str(run["run"]).replace("\\\n", " ").split()) == (
        "exec ./asic/orfs.py run --frost-image frost-dev:latest --target floorplan "
        "--memory-limit 75%"
    )
    # The longest recent passing run step took 200m25s, leaving 64m35s.
    limits: dict[str, int] = {}
    for name, step in steps.items():
        limit = step["timeout-minutes"]
        assert isinstance(limit, int), name
        limits[name] = limit
    assert limits.pop("Run synthesis and floorplanning") == 265
    assert limits["Enable swap"] == 5
    assert limits["Load Docker image"] == 15
    assert "if" not in steps["Enable swap"]
    assert steps["Enable swap"].get("continue-on-error", False) is False
    assert all(
        1 <= limit <= 10
        for name, limit in limits.items()
        if name != "Load Docker image"
    )
    for name, seconds in MEASURED_SETUP_SECONDS.items():
        assert limits[name] * 60 >= 3 * seconds, name
    # Four minutes for the runner's own setup and completion.
    assert job["timeout-minutes"] == 265 + sum(limits.values()) + 4
    for name in list(steps)[list(steps).index("Run synthesis and floorplanning") + 1 :]:
        assert steps[name]["if"] == "always()", name
    sweep = str(steps["Remove the flow's containers"]["run"])
    assert sweep.startswith("set -euo pipefail\n")
    assert f"--filter label={orfs.CONTAINER_LABEL})" in sweep
    upload = steps["Upload logs and reports"]["with"]
    assert isinstance(upload, dict) and upload["name"] == "asic-flow-results"


@pytest.mark.parametrize("failure", ["", "install", "dd", "mkswap", "swapon"])
def test_asic_workflow_provisions_swap_or_fails_before_the_flow(
    tmp_path: Path, failure: str
) -> None:
    """Allocate private swap before enabling it, and stop on any setup failure."""
    calls = tmp_path / "calls"
    sudo = tmp_path / "sudo"
    sudo.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "with open(os.environ['SWAP_CALLS'], 'a') as output:\n"
        "    output.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "sys.exit(1 if sys.argv[1] == os.environ['SWAP_FAILURE'] else 0)\n"
    )
    sudo.chmod(0o755)
    for name in ("swapon", "free", "df"):
        command = tmp_path / name
        command.write_text("#!/bin/sh\nexit 0\n")
        command.chmod(0o755)
    environment = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "SWAP_CALLS": str(calls),
        "SWAP_FAILURE": failure,
    }
    step = str(_asic_steps("asic-flow-synth")["Enable swap"]["run"])
    result = subprocess.run(["bash", "-e", "-c", step], env=environment, check=False)
    recorded = [json.loads(line) for line in calls.read_text().splitlines()]
    if failure:
        assert result.returncode != 0
        assert recorded[-1][0] == failure
        assert all(call[0] != "swapon" for call in recorded[:-1])
    else:
        assert result.returncode == 0
        swapfile = "/mnt/frost-asic.swap"
        assert recorded[0] == ["install", "-m", "600", "/dev/null", swapfile]
        allocation = recorded[1]
        assert allocation[0] == "dd"
        assert {"if=/dev/zero", f"of={swapfile}", "bs=1M", "count=8192"} <= set(
            allocation[1:]
        )
        assert recorded[2:] == [["mkswap", swapfile], ["swapon", swapfile]]


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_asic_workflow_run_step_passes_the_runners_signals_to_orfs(
    tmp_path: Path, number: int
) -> None:
    """The runner signals only the step's process, which exec makes orfs.py.

    The step runs as the runner runs it, with bash -e, and with a stand-in
    for asic/orfs.py that records the signal it receives.
    """
    timeout = 120
    received, pid_file = tmp_path / "received", tmp_path / "pid"
    driver = tmp_path / "asic" / "orfs.py"
    driver.parent.mkdir()
    driver.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, sys\n"
        "signals = {signal.SIGINT, signal.SIGTERM}\n"
        "signal.pthread_sigmask(signal.SIG_BLOCK, signals)\n"
        f"signal.alarm({2 * timeout})\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "print('ready', flush=True)\n"
        "number = signal.sigwait(signals)\n"
        f"open({str(received)!r}, 'w').write(f'{{number}} {{os.getpid()}}')\n"
        "sys.exit(128 + number)\n"
    )
    driver.chmod(0o755)
    step = tmp_path / "step.sh"
    step.write_text(
        str(_asic_steps("asic-flow-synth")["Run synthesis and floorplanning"]["run"])
    )
    process = subprocess.Popen(
        ["bash", "-e", str(step)], cwd=tmp_path, stdout=subprocess.PIPE, text=True
    )
    try:
        assert process.stdout is not None
        readable, _, _ = select.select([process.stdout], [], [], timeout)
        assert readable, "the ORFS stand-in did not report readiness"
        assert process.stdout.readline() == "ready\n"
        os.kill(process.pid, number)
        process.wait(timeout=timeout)
    finally:
        process.kill()
        process.wait()
        if pid_file.exists():
            driver_pid = int(pid_file.read_text())
            if driver_pid != process.pid:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(driver_pid, signal.SIGKILL)
    assert received.read_text() == f"{number} {process.pid}"
    assert process.returncode == 128 + number


def test_orfs_runs_as_host_user_with_checkout_mounted() -> None:
    """ORFS writes only into asic/build, as the invoking user."""
    command = orfs.orfs_command(["NUM_CORES=4", "finish"], uid=1234, gid=5678)

    assert command[:3] == ["docker", "run", "--rm"]
    assert command[3:5] == ["--label", f"org.frost.asic-flow={orfs.REPOSITORY_ROOT}"]
    assert command[5:7] == ["--init", "--oom-score-adj=1000"]
    assert ["--user", "1234:5678"] == command[7:9]
    assert ["--volume", f"{orfs.REPOSITORY_ROOT}:/workspace"] == command[11:13]
    assert ["--workdir", "/workspace/asic/build"] == command[13:15]
    assert command[15] == orfs.ORFS_IMAGE
    assert command[16:] == [
        "make",
        "--file=/OpenROAD-flow-scripts/flow/Makefile",
        "DESIGN_CONFIG=/workspace/asic/config.mk",
        "WORK_HOME=/workspace/asic/build",
        "NUM_CORES=4",
        "finish",
    ]
    assert not any(argument.startswith("--memory") for argument in command)


def test_memory_limit_keeps_the_container_in_its_ram_with_the_hosts_swap(
    tmp_path: Path,
) -> None:
    """The limit caps RAM and permits existing host swap; it creates no swap."""
    cidfile = tmp_path / "container"
    command = orfs.orfs_command(
        ["do-grt"],
        uid=1,
        gid=1,
        name="frost-asic-flow-1-feed",
        memory_limit=12 * orfs.GIB,
        cidfile=cidfile,
    )

    assert "--rm" not in command
    assert f"--cidfile={cidfile}" in command
    assert command[command.index("--name") + 1] == "frost-asic-flow-1-feed"
    assert "--oom-score-adj=1000" in command
    assert f"--memory={12 * orfs.GIB}" in command
    assert "--memory-swap=-1" in command
    assert command.index("--memory-swap=-1") < command.index(orfs.ORFS_IMAGE)


def test_memory_limit_option_takes_gib_or_a_share_of_ram(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A share of RAM follows the host; a size in GiB does not."""
    share = orfs._memory_limit("75%")
    assert share.size(lambda: 16 * orfs.GIB) == 12 * orfs.GIB
    assert share.size(lambda: 64 * orfs.GIB) == 48 * orfs.GIB

    # A size needs no RAM figure from the host.
    def unreported() -> int:
        raise RuntimeError("no MemTotal")

    assert orfs._memory_limit("11.5").size(unreported) == int(11.5 * orfs.GIB)
    assert orfs._memory_limit("100%").size(lambda: 8 * orfs.GIB) == 8 * orfs.GIB
    for limit in ("0", "0%", "101%", "-4", "12G", "75 %", "%", ""):
        with pytest.raises(SystemExit):
            orfs.main(["run", "--memory-limit", limit])
        assert "expected a size in GiB or a percentage" in capsys.readouterr().err
    # A size that rounds to no bytes would be no limit at all.
    with pytest.raises(SystemExit):
        orfs.main(["run", "--memory-limit", "0.0000000001"])
    assert "at least 6 MiB" in capsys.readouterr().err
    assert orfs._memory_limit("0.006").size(unreported) == int(0.006 * orfs.GIB)
    with pytest.raises(ValueError, match="below Docker's smallest"):
        orfs._memory_limit("0.0000001%").size(lambda: 16 * orfs.GIB)


def test_run_refuses_a_share_of_ram_below_dockers_smallest_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A share of a host's RAM that comes to under 6 MiB stops run before Docker."""
    _write_synthesized_build(tmp_path, "3.1030")
    monkeypatch.setattr(orfs, "BUILD_DIRECTORY", tmp_path)
    monkeypatch.setattr(orfs, "host_ram", lambda: 16 * orfs.GIB)
    monkeypatch.setattr(orfs, "run_logged", pytest.fail)
    assert orfs.main(["run", "--from", "grt", "--memory-limit", "0.0000001%"]) == 2
    assert "below Docker's smallest, 6 MiB" in capsys.readouterr().err


def _write_memory_files(proc: Path, cgroups: Path | None, container: str) -> None:
    """Leave the kernel's memory files of a host running a container."""
    (proc / "pressure").mkdir(parents=True)
    (proc / "meminfo").write_text(
        "MemTotal:       16384000 kB\n"
        "MemFree:          204800 kB\n"
        "MemAvailable:    4096000 kB\n"
        "SwapTotal:      28311552 kB\n"
        "SwapFree:       18874368 kB\n"
        "HugePages_Total:       0\n"
    )
    (proc / "pressure" / "memory").write_text(
        "some avg10=31.50 avg60=24.75 avg300=10.00 total=123456\n"
        "full avg10=12.00 avg60=9.40 avg300=3.00 total=65432\n"
    )
    if cgroups is not None:
        directory = cgroups / "system.slice" / f"docker-{container}.scope"
        directory.mkdir(parents=True)
        (directory / "memory.current").write_text(f"{int(11.5 * orfs.GIB)}\n")
        (directory / "memory.max").write_text(f"{12 * orfs.GIB}\n")
        (directory / "memory.swap.current").write_text(f"{9 * orfs.GIB}\n")
        (directory / "memory.stat").write_text(
            f"anon {int(10.5 * orfs.GIB)}\nfile {orfs.GIB}\nkernel 0\n"
        )
        (directory / "memory.pressure").write_text(
            "some avg10=70.00 avg60=61.20 avg300=20.00 total=99\n"
            "full avg10=60.00 avg60=55.00 avg300=18.00 total=77\n"
        )


def test_memory_report_describes_the_host_and_the_flow_container(
    tmp_path: Path,
) -> None:
    """One line gives RAM, swap, the container against its limit, and stalls."""
    container = "c0ffee" * 10
    proc, cgroups = tmp_path / "proc", tmp_path / "cgroup"
    _write_memory_files(proc, cgroups, container)
    cidfile = tmp_path / "container"
    cidfile.write_text(container)

    line = orfs.MemoryReport(cidfile, proc, cgroups)()

    assert line is not None
    assert line.startswith("Memory after 0:00:00: ")
    assert line.endswith(
        "host RAM 11.7 of 15.6 GiB in use, swap 9.0 of 27.0 GiB, waiting for "
        "memory 25% of the last minute, every task 9%; flow container 11.5 of "
        "12.0 GiB (10.5 GiB anonymous), swap 9.0 GiB, waiting for memory 61% "
        "of the last minute, every task 55%"
    )

    # Before Docker names the container, and on a host without its group,
    # the line describes the host alone.
    assert "flow container" not in (orfs.MemoryReport(tmp_path / "none", proc)() or "")
    other = tmp_path / "other"
    _write_memory_files(other, None, container)
    assert orfs.MemoryReport(cidfile, other, other / "cgroup")() == (
        "Memory after 0:00:00: host RAM 11.7 of 15.6 GiB in use, "
        "swap 9.0 of 27.0 GiB, waiting for memory 25% of the last minute, "
        "every task 9%"
    )
    # A kernel without memory stall reports leaves them out.
    (other / "pressure" / "memory").unlink()
    assert orfs.MemoryReport(None, other)() == (
        "Memory after 0:00:00: host RAM 11.7 of 15.6 GiB in use, swap 9.0 of 27.0 GiB"
    )
    assert orfs.MemoryReport(None, tmp_path / "missing")() is None


def test_memory_report_keeps_the_peak_and_kill_count_between_samples(
    tmp_path: Path,
) -> None:
    """Low current usage can follow a short peak or the death of a worker."""
    proc, cgroups = tmp_path / "proc", tmp_path / "cgroup"
    _write_memory_files(proc, None, "unused")
    cidfile = tmp_path / "container"
    cidfile.write_text("c0ffee")
    group = cgroups / "docker" / "c0ffee"
    group.mkdir(parents=True)
    (group / "memory.current").write_text(f"{2 * orfs.GIB}\n")
    (group / "memory.max").write_text(f"{12 * orfs.GIB}\n")
    peak = group / "memory.peak"
    peak.write_text(f"{int(11.5 * orfs.GIB)}\n")
    events = group / "memory.events"
    events.write_text("low 0\nhigh 0\nmax 7\noom 0\noom_kill 1\noom_group_kill 0\n")
    report = orfs.MemoryReport(cidfile, proc, cgroups)
    line = report()
    assert line is not None
    assert line.endswith(
        "flow container 2.0 of 12.0 GiB, peak 11.5 GiB, "
        "memory.events max=7 oom=0 oom_kill=1"
    )

    peak.write_text("unavailable\n")
    events.write_text("max invalid\noom_kill 2\n")
    assert (report() or "").endswith("2.0 of 12.0 GiB, memory.events oom_kill=2")
    events.unlink()
    assert (report() or "").endswith("flow container 2.0 of 12.0 GiB")


def test_run_logged_kills_a_command_that_ignores_the_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command that ignores the watchdog's SIGTERM is killed after a while."""
    monkeypatch.setattr(orfs, "STOP_SECONDS", 0.5)
    child = (
        "import signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "print('        0 |   0.9993 |  3.078199e+07 |   +0.00% |  1.95e-17 |', flush=True)\n"
        "print('      550 |   0.2604 |  1.177593e+09 |  +29.49% |  3.61e-07 |', flush=True)\n"
        "time.sleep(600)\n"
    )
    start = time.monotonic()
    status = orfs.run_logged(
        [sys.executable, "-c", child],
        tmp_path / "orfs.log",
        watchdog=orfs.PlacementWatchdog(),
    )
    assert status == 1
    assert time.monotonic() - start < 30


def test_run_logged_leaves_no_command_behind_when_interrupted(tmp_path: Path) -> None:
    """An exception in run_logged, as a signal raises, stops the command's group.

    The command ignores SIGINT and has started a process of its own, as
    frost.py starts a docker client; both are gone within the bounded waits.
    """
    pid_file = tmp_path / "pids"
    child = (
        "import os, signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])\n"
        f"open({str(pid_file)!r}, 'w').write(f'{{os.getpid()}} {{grandchild.pid}}')\n"
        "print('started', flush=True)\n"
        "time.sleep(600)\n"
    )

    class Interrupt:
        def check(self, line: str) -> str | None:
            raise KeyboardInterrupt

    start = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        orfs.run_logged(
            [sys.executable, "-c", child],
            tmp_path / "orfs.log",
            watchdog=Interrupt(),  # type: ignore[arg-type]
        )
    assert time.monotonic() - start < orfs.INTERRUPT_SECONDS + 10
    command, grandchild = (int(pid) for pid in pid_file.read_text().split())
    with pytest.raises(ProcessLookupError):
        os.kill(command, 0)
    # The grandchild, killed with its group, waits for init to reap it.
    for _ in range(100):
        state = Path(f"/proc/{grandchild}/stat")
        try:
            process_state = state.read_text()
        except (FileNotFoundError, ProcessLookupError):
            break  # Reaping can remove the record before or after it is opened.
        if process_state.split(") ")[1].startswith("Z"):
            break
        time.sleep(0.05)
    else:
        pytest.fail(f"process {grandchild} outlived its group")


def test_signals_raise_outside_a_cleanup_and_wait_until_after_one() -> None:
    """SIGINT and SIGTERM unwind run; during a cleanup they wait for its end."""
    signals = orfs._Signals()
    with pytest.raises(KeyboardInterrupt):
        signals(signal.SIGINT, None)
    with pytest.raises(SystemExit) as stop:
        signals(signal.SIGTERM, None)
    assert stop.value.code == 143
    signals.deferring = True
    signals(signal.SIGTERM, None)
    signals(signal.SIGINT, None)
    signals.deferring = False
    with pytest.raises(SystemExit) as stop:
        signals.honor()
    assert stop.value.code == 143
    # Without a signal during the cleanup, nothing happens after it.
    orfs._Signals().honor()


def test_docker_calls_that_hang_are_abandoned(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Inspection and removal give up after STOP_SECONDS instead of hanging."""
    timeouts: list[object] = []

    def hang(command: list[str], *, timeout: float, **kwargs: object) -> object:
        timeouts.append(timeout)
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(orfs.subprocess, "run", hang)
    assert orfs.stopped_for_memory("feed") is None
    assert orfs.remove_container("feed") == (
        f"Docker did not remove container feed: it did not finish within "
        f"{orfs.STOP_SECONDS} seconds"
    )
    assert timeouts == [orfs.STOP_SECONDS, orfs.STOP_SECONDS]

    # Nor does a Docker client that cannot start raise.
    def missing(command: list[str], **kwargs: object) -> object:
        raise FileNotFoundError(2, "No such file or directory", "docker")

    monkeypatch.setattr(orfs.subprocess, "run", missing)
    assert orfs.stopped_for_memory("feed") is None
    reason = orfs.remove_container("feed")
    assert reason is not None and "could not start" in reason


def test_run_removes_the_container_when_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A signal during the flow still removes its container, without asking why."""
    _write_synthesized_build(tmp_path, "3.1030")
    monkeypatch.setattr(orfs, "BUILD_DIRECTORY", tmp_path)
    names: list[str] = []
    removed: list[str] = []
    inspected: list[str] = []

    def interrupted(command: list[str], *args: object, **kwargs: object) -> int:
        names.append(command[command.index("--name") + 1])
        raise SystemExit(143)

    monkeypatch.setattr(orfs, "run_logged", interrupted)
    monkeypatch.setattr(orfs, "stopped_for_memory", inspected.append)
    monkeypatch.setattr(orfs, "remove_container", removed.append)
    with pytest.raises(SystemExit):
        orfs.main(["run", "--from", "grt"])
    assert names[0].startswith(f"frost-asic-flow-{os.getpid()}-")
    assert removed == names
    assert inspected == []


def test_run_logged_reports_while_the_command_is_silent(tmp_path: Path) -> None:
    """Report lines reach the log during silence (emission, not exact cadence)."""
    release = tmp_path / "release"
    child = (
        "from pathlib import Path\n"
        "import signal, time\n"
        "signal.alarm(60)\n"
        "print('first', flush=True)\n"
        f"while not Path({str(release)!r}).exists():\n"
        "    time.sleep(0.01)\n"
        "print('last', flush=True)\n"
    )
    log = tmp_path / "orfs.log"
    reports = 0

    def report() -> str:
        nonlocal reports
        lines = log.read_text().splitlines()
        if "first" in lines and len(lines[lines.index("first") + 1 :]) >= 3:
            release.touch()
        reports += 1
        return f"Memory report {reports}"

    status = orfs.run_logged(
        [sys.executable, "-c", child], log, report=report, report_seconds=0.1
    )

    assert status == 0
    lines = log.read_text().splitlines()
    # A last report can follow the command's last line.
    between = lines[lines.index("first") + 1 : lines.index("last")]
    assert len(between) >= 3
    assert all(line.startswith("Memory report ") for line in between)
    assert all(
        line.startswith("Memory report ") for line in lines[lines.index("last") + 1 :]
    )


def test_run_logged_waits_one_interval_before_each_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reports are ``report_seconds`` apart on a simulated clock."""
    now = 0.0
    reported: list[float] = []

    class Done(threading.Event):
        """The reporter's event: a wait moves the clock, the fourth one ends."""

        waits = 0

        def wait(self, timeout: float | None = None) -> bool:
            nonlocal now
            assert timeout is not None
            now += timeout
            self.waits += 1
            return self.waits >= 4

    def report() -> None:
        reported.append(now)

    simulated = SimpleNamespace(
        Event=Done, Lock=threading.Lock, Thread=threading.Thread, Timer=threading.Timer
    )
    monkeypatch.setattr(orfs, "threading", simulated)
    command = [sys.executable, "-c", ""]
    log = tmp_path / "orfs.log"
    assert orfs.run_logged(command, log, report=report, report_seconds=90.0) == 0
    assert reported == [90.0, 180.0, 270.0]


def test_run_names_a_container_stopped_for_memory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A flow that the kernel stopped for memory says so, with its limit."""
    _write_synthesized_build(tmp_path, "3.1030")
    monkeypatch.setattr(orfs, "BUILD_DIRECTORY", tmp_path)
    monkeypatch.setattr(orfs, "host_ram", lambda: 16 * orfs.GIB)
    commands: list[list[str]] = []
    removed: list[str] = []

    def stopped(command: list[str], *args: object, **kwargs: object) -> int:
        commands.append(command)
        return 2

    monkeypatch.setattr(orfs, "run_logged", stopped)
    monkeypatch.setattr(orfs, "stopped_for_memory", lambda container: True)
    monkeypatch.setattr(orfs, "remove_container", removed.append)
    monkeypatch.setattr(orfs, "summarize", lambda **kwargs: 0)

    assert orfs.main(["run", "--from", "grt", "--memory-limit", "75%"]) == 2
    assert f"--memory={12 * orfs.GIB}" in commands[0]
    assert removed == [commands[0][commands[0].index("--name") + 1]]
    message = (
        "Error: the kernel stopped the flow for lack of memory; its container "
        "may use 12.0 GiB of RAM and the host's swap space"
    )
    assert message in capsys.readouterr().err
    assert message in (tmp_path / "orfs.log").read_text()

    monkeypatch.setattr(orfs, "stopped_for_memory", lambda container: False)
    assert orfs.main(["run", "--from", "grt"]) == 2
    assert "lack of memory" not in capsys.readouterr().err
    assert not any(argument.startswith("--memory=") for argument in commands[1])


# A stand-in docker client. Each container is a file in FAKE_DOCKER_STATE,
# and environment variables set what each command does. FAKE_DOCKER_FLOW and
# FAKE_DOCKER_SUMMARY hold words: "exit <status>" last; "sleep"; "no-id",
# which leaves the --cidfile unwritten; "keep", which leaves the container
# as a client that fails after Docker made it does; and "signal", which
# sends SIGTERM to the caller. FAKE_DOCKER_RM is "ok", "fail", "hang", or
# "signal"; FAKE_DOCKER_OOM is what inspect reports, or "garbled" for bytes
# that are not UTF-8; FAKE_DOCKER_PS "fail" fails the listing; and
# FAKE_DOCKER_BREAK_LOG names a file that the flow turns into a directory,
# as a full disk refuses writes.
FAKE_DOCKER = r"""
import json, os, pathlib, signal, sys, time
state = pathlib.Path(os.environ["FAKE_DOCKER_STATE"])
args = sys.argv[1:]
with (state / "calls").open("a") as calls:
    calls.write(json.dumps(args) + "\n")


def option(flag):
    for index, argument in enumerate(args):
        if argument == flag:
            return args[index + 1]
        if argument.startswith(flag + "="):
            return argument.partition("=")[2]
    return None


if args[0] == "run":
    name = option("--name")
    role = "SUMMARY" if "elapsed" in args else "FLOW"
    behavior = os.environ.get(f"FAKE_DOCKER_{role}", "exit 0").split()
    if name:
        (state / f"container-{name}").write_text("")
    cidfile = option("--cidfile")
    if cidfile and "no-id" not in behavior:
        pathlib.Path(cidfile).write_text(f"id-{name}\n")
    if role == "FLOW" and behavior[-1] == "0" and "missing" not in behavior:
        build = state.parent / "build"
        results = build / "results/nangate45/frost/base"
        for stage, stem in [("grt", "5_1_grt"), ("route", "5_route"), ("finish", "6_final")]:
            if f"frost-complete-{stage}" in args:
                (build / f".frost-complete-{stage}").touch()
                (results / f"{stem}.odb").write_text("db")
                (results / f"{stem}.sdc").write_bytes((results / "1_synth.sdc").read_bytes())
        if "frost-complete-finish" in args:
            for ext in ("def", "v", "gds", "spef"):
                (results / f"6_final.{ext}").write_text("result")
            reports = build / "reports/nangate45/frost/base"
            reports.mkdir(parents=True, exist_ok=True)
            (reports / "6_clock_slack.rpt").write_text("Clock Period/ns Setup/ns Hold/ns\ncore_clk 3.103 -1 -2\n")
    print("created", flush=True)
    if "sleep" in behavior:
        time.sleep(600)
    if "signal" in behavior:
        os.kill(os.getppid(), signal.SIGTERM)
        time.sleep(5)
    broken = os.environ.get("FAKE_DOCKER_BREAK_LOG")
    if broken and role == "FLOW":
        pathlib.Path(broken).unlink()
        pathlib.Path(broken).mkdir()
    if "--rm" in args and name and "keep" not in behavior:
        (state / f"container-{name}").unlink()
    sys.exit(int(behavior[-1]))
if args[0] == "rm":
    mode = os.environ.get("FAKE_DOCKER_RM", "ok")
    if mode == "signal":
        os.kill(os.getppid(), signal.SIGTERM)
        time.sleep(0.5)
    if mode == "hang":
        time.sleep(600)
    if mode == "fail":
        print("Error response from daemon: removal failed", file=sys.stderr)
        sys.exit(1)
    for name in args[2:]:
        container = state / f"container-{name}"
        if container.exists():
            container.unlink()
            print(name)
        else:
            print(f"Error response from daemon: No such container: {name}", file=sys.stderr)
    sys.exit(0)
if args[0] == "inspect":
    answer = os.environ.get("FAKE_DOCKER_OOM", "false")
    if answer == "garbled":
        sys.stdout.buffer.write(b"\xff\xfe\xfa\n")
    else:
        print(answer)
    sys.exit(0)
if args[0] == "ps":
    if os.environ.get("FAKE_DOCKER_PS") == "fail":
        print("Cannot connect to the Docker daemon", file=sys.stderr)
        sys.exit(42)
    for container in sorted(state.glob("container-*")):
        print(container.name.removeprefix("container-"))
    sys.exit(0)
sys.exit(f"fake docker: unexpected {args}")
"""


@pytest.fixture
def fake_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put the stand-in docker client first on PATH; return its state directory.

    The build directory holds a synthesized build, so that run --from grt
    goes straight to the flow.
    """
    state = tmp_path / "docker"
    state.mkdir()
    client = tmp_path / "bin" / "docker"
    client.parent.mkdir()
    client.write_text(f"#!{sys.executable}\n{FAKE_DOCKER}")
    client.chmod(0o755)
    monkeypatch.setenv("PATH", f"{client.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DOCKER_STATE", str(state))
    build = tmp_path / "build"
    _write_synthesized_build(build, "3.1030")
    monkeypatch.setattr(orfs, "BUILD_DIRECTORY", build)
    return state


def _containers(state: Path) -> list[str]:
    """Return the names of the stand-in Docker's containers."""
    return sorted(
        path.name.removeprefix("container-") for path in state.glob("container-*")
    )


def _docker_calls(state: Path) -> list[list[str]]:
    """Return the arguments of each call to the stand-in Docker client."""
    return [json.loads(line) for line in (state / "calls").read_text().splitlines()]


@pytest.mark.parametrize(
    ("flow", "oom", "status"),
    [("exit 0", "false", 0), ("exit 2", "false", 2), ("exit 2", "true", 2)],
)
def test_run_removes_its_container_and_keeps_the_flows_status(
    fake_docker: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flow: str,
    oom: str,
    status: int,
) -> None:
    """Success, a failed make, and a stop for memory each remove the container."""
    monkeypatch.setenv("FAKE_DOCKER_FLOW", flow)
    monkeypatch.setenv("FAKE_DOCKER_OOM", oom)
    assert orfs.main(["run", "--from", "grt"]) == status
    assert _containers(fake_docker) == []
    assert ("for lack of memory" in capsys.readouterr().err) == (oom == "true")


@pytest.mark.parametrize("removal", ["fail", "hang"])
@pytest.mark.parametrize(("flow", "status"), [("exit 0", 1), ("exit 2", 2)])
def test_run_fails_when_docker_does_not_remove_its_container(
    fake_docker: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    removal: str,
    flow: str,
    status: int,
) -> None:
    """A container left behind fails a run that passed and is named in the log.

    A run that failed keeps the flow's status.
    """
    monkeypatch.setattr(orfs, "STOP_SECONDS", 1)
    monkeypatch.setenv("FAKE_DOCKER_FLOW", flow)
    monkeypatch.setenv("FAKE_DOCKER_RM", removal)
    assert orfs.main(["run", "--from", "grt"]) == status
    [name] = _containers(fake_docker)
    error = capsys.readouterr().err
    log = (orfs.BUILD_DIRECTORY / "orfs.log").read_text()
    for text in (error, log):
        assert f"Error: Docker did not remove container {name}: " in text
        assert f"remove it with: docker rm --force {name}" in text


def test_run_removes_a_container_whose_id_docker_has_not_written(
    fake_docker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Interrupted after Docker made the container, run removes it by name."""
    monkeypatch.setenv("FAKE_DOCKER_FLOW", "no-id sleep")

    class Interrupt(orfs.PlacementWatchdog):
        def check(self, line: str) -> str | None:
            if line == "created\n":
                raise KeyboardInterrupt
            return None

    monkeypatch.setattr(orfs, "PlacementWatchdog", Interrupt)
    assert orfs.main(["run", "--from", "grt"]) == 130
    assert _containers(fake_docker) == []
    run, *rest = _docker_calls(fake_docker)
    assert rest == [["rm", "--force", run[run.index("--name") + 1]]]
    summary = (orfs.BUILD_DIRECTORY / "summary.md").read_text()
    assert "--from grt --target finish" in summary


def test_run_keeps_makes_status_when_the_memory_question_fails(
    fake_docker: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failed question about memory leaves it unknown and the removal done."""
    monkeypatch.setenv("FAKE_DOCKER_FLOW", "exit 2")

    def broken(container: str) -> bool:
        raise RuntimeError("inspection failed")

    monkeypatch.setattr(orfs, "stopped_for_memory", broken)
    assert orfs.main(["run", "--from", "grt"]) == 2
    error = capsys.readouterr().err
    assert "Warning: could not ask Docker about memory: inspection failed" in error
    assert "Traceback" not in error
    assert _containers(fake_docker) == []


def test_run_keeps_makes_status_when_docker_answers_garbage(
    fake_docker: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An answer that is neither true nor false, nor UTF-8, means unknown."""
    monkeypatch.setenv("FAKE_DOCKER_FLOW", "exit 2")
    monkeypatch.setenv("FAKE_DOCKER_OOM", "garbled")
    assert orfs.main(["run", "--from", "grt"]) == 2
    error = capsys.readouterr().err
    assert "Docker could not say whether the kernel stopped the flow" in error
    assert "Traceback" not in error
    assert _containers(fake_docker) == []


def test_run_keeps_makes_status_when_the_summary_cannot_start(
    fake_docker: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A Docker client missing when the summary starts does not hide make's 2."""
    monkeypatch.setenv("FAKE_DOCKER_FLOW", "exit 2")
    real_run = subprocess.run

    def missing_for_the_summary(
        command: list[str], *args: object, **kwargs: object
    ) -> object:
        if "elapsed" in command:
            raise FileNotFoundError(2, "No such file or directory", "docker")
        return real_run(command, *args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(orfs.subprocess, "run", missing_for_the_summary)
    assert orfs.main(["run", "--from", "grt"]) == 2
    error = capsys.readouterr().err
    assert "Error: make elapsed could not start" in error
    assert "Traceback" not in error
    assert _containers(fake_docker) == []


def test_summary_removes_the_container_that_its_failed_client_left(
    fake_docker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A docker client that fails after Docker made the container (125)."""
    monkeypatch.setenv("FAKE_DOCKER_SUMMARY", "keep exit 125")
    assert orfs.main(["summary"]) == 125
    assert _containers(fake_docker) == []
    calls = _docker_calls(fake_docker)
    summary = next(call for call in calls if "elapsed" in call)
    assert ["rm", "--force", summary[summary.index("--name") + 1]] in calls


def test_run_removes_its_container_when_sigterm_comes_as_the_flow_ends(
    fake_docker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A signal at the end of the flow unwinds run through the removal."""
    monkeypatch.setenv("FAKE_DOCKER_FLOW", "signal exit 0")
    with pytest.raises(SystemExit) as stop:
        orfs.main(["run", "--from", "grt"])
    assert stop.value.code == 143
    assert _containers(fake_docker) == []


def test_run_honors_a_sigterm_during_the_removal_once_it_is_done(
    fake_docker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A signal while Docker removes the container stops run after the removal."""
    monkeypatch.setenv("FAKE_DOCKER_RM", "signal")
    with pytest.raises(SystemExit) as stop:
        orfs.main(["run", "--from", "grt"])
    assert stop.value.code == 143
    assert _containers(fake_docker) == []
    assert not any("elapsed" in call for call in _docker_calls(fake_docker))


@pytest.mark.parametrize(
    ("first", "interrupted", "saved"),
    [("route", "5_route", "5_1_grt"), ("finish", "6_final", "5_route")],
)
def test_resume_discards_only_the_constraints_it_will_replace(
    fake_docker: Path,
    capsys: pytest.CaptureFixture[str],
    first: str,
    interrupted: str,
    saved: str,
) -> None:
    """A partially written SDC beyond the checkpoint must not block a retry."""
    build = orfs.BUILD_DIRECTORY
    _write_synthesized_build(build, "3.103", target="finish")
    record = orfs.Build.read(build)
    assert record
    record.status = None
    record.save(build)
    (build / f".frost-complete-{first}").unlink()
    results = build / orfs.FLOW_SUBDIRECTORY.format(kind="results")
    resume = ["run", "--from", first]

    previous = results / f"{saved}.sdc"
    original = previous.read_text()
    previous.write_text(original.replace("3.103", "9.0"))
    assert orfs.main(resume) == 2
    assert str(previous) in capsys.readouterr().err
    assert not (fake_docker / "calls").exists()
    previous.write_text(original)

    (results / f"{interrupted}.sdc").write_text("create_clock -name core_clk")
    assert orfs.main(resume) == 0
    assert previous.read_text() == original
    assert (results / f"{interrupted}.sdc").read_text() == original
    assert "Verified through **finish**" in (build / "summary.md").read_text()


def test_interrupted_route_reports_the_saved_global_route(
    fake_docker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A time limit leaves a useful summary without starting another container."""
    build = orfs.BUILD_DIRECTORY
    _write_synthesized_build(build, "3.1030", target="grt")
    logs = build / orfs.FLOW_SUBDIRECTORY.format(kind="logs")
    logs.mkdir(parents=True)
    (logs / "5_1_grt.log").write_text(
        "Took 100 seconds: pin_access\n"
        "Took 90 seconds: global_route -congestion_iterations 30\n"
        "Took 400 seconds: repair_design -verbose\n"
        "Took 2 seconds: global_route -start_incremental\n"
        "Took 12 seconds: global_route -end_incremental -verbose\n"
        "Took 300 seconds: repair_timing -verbose\n"
        "Took 3 seconds: global_route -end_incremental\n"
        "Took 50 seconds: repair_timing_extra\n"
        "Took invalid seconds: repair_design\n"
    )
    (build / "orfs.log").write_text("Took 999 seconds: repair_design\n")
    monkeypatch.setenv("FAKE_DOCKER_FLOW", "signal exit 2")
    with pytest.raises(SystemExit) as stop:
        orfs.main(["run", "--from", "route"])
    assert stop.value.code == 143
    assert _containers(fake_docker) == []
    assert not any("elapsed" in call for call in _docker_calls(fake_docker))
    summary = (build / "summary.md").read_text()
    assert "incomplete. Verified through **grt**" in summary
    assert "--from route --target finish" in summary
    assert "## Elapsed time" not in summary
    assert "| pin_access | 100 |" in summary
    assert "| global_route | 90 |" in summary
    assert "| global_route -start_incremental | 2 |" in summary
    assert "| global_route -end_incremental | 15 |" in summary
    assert "| repair_design | 400 |" in summary
    assert "| repair_timing | 300 |" in summary

    monkeypatch.delenv("FAKE_DOCKER_FLOW")
    assert orfs.main(["run", "--from", "route", "--target", "finish"]) == 0
    runs = [call for call in _docker_calls(fake_docker) if "do-5_2_route" in call]
    assert len(runs) == 2
    assert all("do-grt" not in call for call in runs)
    assert "Verified through **finish**" in (build / "summary.md").read_text()


def test_summary_distinguishes_routing_without_recorded_repairs(tmp_path: Path) -> None:
    """A successful route can have no repair times, even with an incremental pass."""
    _write_synthesized_build(tmp_path, "3.103", target="finish")
    logs = tmp_path / orfs.FLOW_SUBDIRECTORY.format(kind="logs")
    logs.mkdir(parents=True)
    log = logs / "5_1_grt.log"
    times = (
        "Took 582 seconds: global_route -verbose\n"
        "Took 5 seconds: global_route -end_incremental -congestion_report_file "
        "congestion_post_recover_power.rpt\n"
    )
    log.write_text(times)
    summary = orfs.summary_markdown(tmp_path, "")
    assert "Verified through **finish**" in summary
    assert "No time recorded for electrical or timing repair" in summary
    assert "| global_route -end_incremental | 5 |" in summary

    times += "Took 0 seconds: repair_design -verbose\n"
    log.write_text(times)
    assert "No time recorded for timing repair" in orfs.summary_markdown(tmp_path, "")
    log.write_text(times + "Took 3 seconds: repair_timing -verbose\n")
    assert "No time recorded" not in orfs.summary_markdown(tmp_path, "")

    log.write_text(times)
    (tmp_path / ".frost-complete-grt").unlink()
    assert "No time recorded" not in orfs.summary_markdown(tmp_path, "")


def test_repair_diagnostic_keeps_its_own_checkpoints(tmp_path: Path) -> None:
    """Use the pinned Makefile's settings order and keep the two runs separate."""
    settings = tmp_path / "settings.mk"
    settings.write_text("override export SKIP_INCREMENTAL_REPAIR := 1\n")
    _write_synthesized_build(tmp_path, "3.103", target="finish")
    config = ASIC_DIRECTORY / "config.mk"
    skip = subprocess.check_output(
        [
            "make",
            "--no-print-directory",
            "-f",
            "-",
            f"DESIGN_CONFIG={config}",
            f"WORK_HOME={tmp_path}",
            "show",
        ],
        input=(
            "-include settings.mk\n"
            "include $(DESIGN_CONFIG)\n"
            'show:\n\t@echo "$$SKIP_INCREMENTAL_REPAIR"\n'
        ),
        cwd=tmp_path,
        text=True,
        timeout=30,
    )
    assert skip.strip() == "1"
    record = orfs.Build.read(tmp_path)
    assert record is not None
    saved = orfs.input_fingerprints(tmp_path)
    assert record.completed(tmp_path, saved) == len(orfs.STAGES)
    settings.unlink()
    assert record.completed(tmp_path, orfs.input_fingerprints(tmp_path)) == 0


def test_summary_limits_route_times_and_resume_to_verified_stages(
    tmp_path: Path,
) -> None:
    """A failed target may have written a complete-looking log and database."""
    _write_synthesized_build(tmp_path, "3.1030", target="grt")
    logs = tmp_path / orfs.FLOW_SUBDIRECTORY.format(kind="logs")
    logs.mkdir(parents=True)
    log = logs / "5_1_grt.log"
    assert "## Global routing and repairs" not in orfs.summary_markdown(tmp_path, "")
    log.write_text("Took 42 seconds: global_route\n")
    summary = orfs.summary_markdown(tmp_path, "")
    assert "| global_route | 42 |" in summary
    assert "repair_design" not in summary
    assert "--from" not in summary

    record = orfs.Build.read(tmp_path)
    assert record is not None
    record.status = 2
    record.save(tmp_path)
    summary = orfs.summary_markdown(tmp_path, "")
    assert "global_route" not in summary
    assert "--from grt --target grt" in summary
    (tmp_path / ".frost-complete-synth").unlink()
    assert "--from" not in orfs.summary_markdown(tmp_path, "")


def test_interrupted_flow_keeps_signal_if_summary_fails(
    fake_docker: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A diagnostic failure cannot change the signal's exit code."""

    def broken(directory: Path, elapsed: str) -> str:
        raise OSError("summary unavailable")

    monkeypatch.setattr(orfs, "summary_markdown", broken)
    monkeypatch.setenv("FAKE_DOCKER_RM", "signal")
    with pytest.raises(SystemExit) as stop:
        orfs.main(["run", "--from", "grt"])
    assert stop.value.code == 143
    assert _containers(fake_docker) == []
    assert "summary unavailable" in capsys.readouterr().err


def test_interrupted_flow_never_publishes_a_torn_summary(
    fake_docker: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A short write during shutdown must not publish a truncated summary."""
    write = Path.write_text

    def short_write(path: Path, data: str) -> int:
        if path.parent == orfs.BUILD_DIRECTORY and path.name.startswith("summary.md"):
            write(path, data[:20])
            raise OSError("short write")
        return write(path, data)

    monkeypatch.setattr(Path, "write_text", short_write)
    monkeypatch.setenv("FAKE_DOCKER_RM", "signal")
    with pytest.raises(SystemExit) as stop:
        orfs.main(["run", "--from", "grt"])
    assert stop.value.code == 143
    assert _containers(fake_docker) == []
    assert "short write" in capsys.readouterr().err
    assert not (orfs.BUILD_DIRECTORY / "summary.md").exists()
    assert not (orfs.BUILD_DIRECTORY / "summary.md.tmp").exists()


def _sweep_step(state: Path) -> Path:
    """Write the workflow's step that removes the flow's containers to a file."""
    step = state.parent / "sweep.sh"
    step.write_text(
        str(_asic_steps("asic-flow-synth")["Remove the flow's containers"]["run"])
    )
    return step


def test_asic_workflow_sweep_removes_every_container_with_the_label(
    fake_docker: Path,
) -> None:
    """The step after the run removes what a killed orfs.py left, or nothing."""
    for name in ("frost-asic-flow-1-aa", "frost-asic-summary-1-bb"):
        (fake_docker / f"container-{name}").write_text("")
    step = _sweep_step(fake_docker)
    subprocess.run(["bash", "-e", str(step)], check=True)
    assert _containers(fake_docker) == []
    subprocess.run(["bash", "-e", str(step)], check=True)


@pytest.mark.parametrize("failure", ["FAKE_DOCKER_PS", "FAKE_DOCKER_RM"])
def test_asic_workflow_sweep_fails_when_docker_fails(
    fake_docker: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """A listing or a removal that fails fails the step."""
    (fake_docker / "container-frost-asic-flow-1-aa").write_text("")
    monkeypatch.setenv(failure, "fail")
    step = _sweep_step(fake_docker)
    assert subprocess.run(["bash", "-e", str(step)], check=False).returncode != 0


def test_run_keeps_the_flows_status_when_the_log_takes_no_more(
    fake_docker: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A log that refuses writes loses the out-of-memory line, not make's status."""
    monkeypatch.setenv("FAKE_DOCKER_FLOW", "exit 2")
    monkeypatch.setenv("FAKE_DOCKER_OOM", "true")
    monkeypatch.setenv("FAKE_DOCKER_BREAK_LOG", str(orfs.BUILD_DIRECTORY / "orfs.log"))
    assert orfs.main(["run", "--from", "grt"]) == 2
    error = capsys.readouterr().err
    assert "for lack of memory" in error
    assert "could not add that line" in error
    assert _containers(fake_docker) == []


def test_summary_gives_up_on_a_docker_call_that_hangs(
    fake_docker: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Make elapsed has a deadline, after which its container is removed."""
    monkeypatch.setattr(orfs, "SUMMARY_SECONDS", 1)
    monkeypatch.setenv("FAKE_DOCKER_SUMMARY", "sleep")
    start = time.monotonic()
    assert orfs.main(["summary"]) == 1
    assert time.monotonic() - start < 30
    assert "make elapsed did not finish within 1 seconds" in capsys.readouterr().err
    assert _containers(fake_docker) == []


def test_run_turns_sigterm_into_an_exception_before_preparing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preparation runs with the handler that unwinds run, which run restores."""
    monkeypatch.setattr(orfs, "BUILD_DIRECTORY", tmp_path / "build")
    handlers: list[tuple[object, object]] = []

    def prepare(frost_image: str, log_path: Path) -> int:
        handlers.append(
            (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
        )
        return 3

    monkeypatch.setattr(orfs, "prepare_in_frost_image", prepare)
    before = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
    assert orfs.main(["run"]) == 3
    [(on_interrupt, on_termination)] = handlers
    assert isinstance(on_termination, orfs._Signals) and on_interrupt is on_termination
    assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == before


def test_make_goals_resume_with_unconditional_stage_targets() -> None:
    """A resumed run reruns each stage from --from through --target."""
    assert orfs.make_goals(None, "grt") == [
        goal for stage in orfs.STAGES[:5] for goal in (stage, f"frost-complete-{stage}")
    ]
    assert orfs.make_goals("place", "grt") == [
        "do-place",
        "frost-complete-place",
        "do-cts",
        "frost-complete-cts",
        "do-grt",
        "frost-complete-grt",
    ]
    # Detailed routing resumes from the global routing database.
    assert orfs.make_goals("route", "finish") == [
        "do-5_2_route",
        "do-5_3_fillcell",
        "do-5_route",
        "do-5_route.sdc",
        "frost-complete-route",
        "do-finish",
        "do-gds",
        "frost-complete-finish",
    ]
    with pytest.raises(ValueError, match="comes after"):
        orfs.make_goals("route", "cts")


def test_clock_period_reaches_make_only_when_given() -> None:
    """The flow's make sees FROST_CORE_CLOCK_PERIOD only for --clock-period."""
    assert orfs.make_variables(4, None) == ["NUM_CORES=4"]
    assert orfs.make_variables(16, 1.6) == [
        "NUM_CORES=16",
        "FROST_CORE_CLOCK_PERIOD=1.6",
    ]
    # Every digit the SDC files keep reaches the flow.
    assert orfs.make_variables(1, 100.0001)[1] == "FROST_CORE_CLOCK_PERIOD=100.0001"
    assert orfs.format_period(3.0) == "3"


def _write_synthesized_build(
    build: Path, core_period: str, *, cpu: float | None = None, target: str = "cts"
) -> None:
    """Leave a successful build through target, ready for a checked resume."""
    results = build / orfs.FLOW_SUBDIRECTORY.format(kind="results")
    results.mkdir(parents=True, exist_ok=True)
    (results / orfs.SRAM_INVENTORY).write_text("macro top.u_macro sram_test\n")
    constraints = (
        "current_design platform_top\n"
        f"create_clock -name core_clk -period {core_period} [get_ports {{i_clk}}]\n"
    )
    if cpu is not None:
        constraints += (
            f"create_clock -name cpu_clk -period {cpu} [get_ports {{i_cpu_clk}}]\n"
        )
    for stage in orfs.STAGES[: orfs.STAGES.index(target) + 1]:
        base = results / orfs.STAGE_DATABASES[stage]
        base.with_suffix(".odb").write_text("database")
        base.with_suffix(".sdc").write_text(constraints)
        (build / f".frost-complete-{stage}").touch()
    if target == "finish":
        reports = build / orfs.FLOW_SUBDIRECTORY.format(kind="reports")
        reports.mkdir(parents=True, exist_ok=True)
        (reports / orfs.CLOCK_REPORT).write_text(
            "Clock Period/ns Setup/ns Hold/ns\ncore_clk 3.103 -1 -2\n"
        )
        for extension in ("def", "v", "gds", "spef"):
            (results / f"6_final.{extension}").write_text("result")
    (build / "sources.mk").write_text("export VERILOG_FILES =\n")
    (build / "src").mkdir(exist_ok=True)
    (build / "src/nic.v").write_text("nic")
    orfs.Build(
        float(core_period), cpu, orfs.input_fingerprints(build), target, 0, {}
    ).save(build)


def test_run_refuses_a_build_with_another_clock_period(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Make does not track the period, so a changed period needs a new build.

    Resuming takes the period from the build, so --from rejects the option.
    """
    _write_synthesized_build(tmp_path, "3.1030")
    monkeypatch.setattr(orfs, "BUILD_DIRECTORY", tmp_path)

    assert orfs.built_clock_period(tmp_path) == pytest.approx(3.103)
    assert orfs.main(["run", "--clock-period", "1.6"]) == 2
    assert "with a 3.103 ns core clock" in capsys.readouterr().err
    assert orfs.main(["run", "--from", "cts", "--clock-period", "1.6"]) == 2
    assert "cannot be combined with --from" in capsys.readouterr().err

    monkeypatch.setattr(orfs, "BUILD_DIRECTORY", tmp_path / "other")
    _write_synthesized_build(tmp_path / "other", "1.6000")
    assert orfs.main(["run"]) == 2
    assert "delete it to run the flow at 3.103 ns" in capsys.readouterr().err


def test_cpu_clock_build_configuration_and_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CPU clock configuration changes require a fresh build; resumes use its clock."""
    _write_synthesized_build(tmp_path, "3.1030")
    monkeypatch.setattr(orfs, "BUILD_DIRECTORY", tmp_path)
    assert orfs.main(["run", "--cpu-clock-period", "1.3"]) == 2
    assert "CPU clock configuration differs" in capsys.readouterr().err
    constraints = (
        tmp_path / orfs.FLOW_SUBDIRECTORY.format(kind="results") / "1_synth.sdc"
    )
    constraints.write_text(
        constraints.read_text()
        + "create_clock -name cpu_clk -period 1.3000 [get_ports {i_cpu_clk}]\n"
    )
    assert orfs.main(["run"]) == 2
    assert "CPU clock configuration differs" in capsys.readouterr().err
    # A mismatch between the saved request and generated SDC also stops a resume.
    assert orfs.main(["run", "--from", "cts"]) == 2
    assert "CPU clock configuration differs" in capsys.readouterr().err
    constraints.write_text(constraints.read_text().replace("{i_cpu_clk}", "i_cpu_clk"))
    assert orfs.main(["run", "--from", "cts"]) == 2
    assert "CPU clock configuration differs" in capsys.readouterr().err
    _write_synthesized_build(tmp_path, "3.1030", cpu=1.3)
    assert orfs.main(["run"]) == 2
    assert "CPU clock configuration differs" in capsys.readouterr().err
    assert orfs.main(["run", "--cpu-clock-period", "7"]) == 2
    assert "CPU clock configuration differs" in capsys.readouterr().err
    commands: list[list[str]] = []

    def capture(command: list[str], *args: object, **kwargs: object) -> int:
        commands.append(command)
        return 1

    monkeypatch.setattr(orfs, "run_logged", capture)
    monkeypatch.setattr(orfs, "summarize", lambda **kwargs: 0)
    assert orfs.main(["run", "--from", "cts"]) == 1
    assert len(commands) == 1
    assert "FROST_CPU_CLOCK_PERIOD=1.3" in commands[0]


def _nesterov_row(iteration: int, hpwl: float) -> str:
    return f"{iteration:9d} |   0.9000 | {hpwl:.6e} |   +0.00% |  1.95e-17 |      \n"


def test_placement_watchdog_accepts_a_converging_placement() -> None:
    """A wirelength that settles near three times its start never stops the flow."""
    watchdog = orfs.PlacementWatchdog()
    assert (
        watchdog.check("[INFO GPL-0084] ---- Execute Nesterov Global Placement.\n")
        is None
    )
    for iteration in range(0, 2000, 10):
        assert (
            watchdog.check(_nesterov_row(iteration, 3.0e7 + 1.0e4 * iteration)) is None
        )


def test_placement_watchdog_stops_a_diverging_placement() -> None:
    """A hundredfold wirelength stops the flow at once, not at the iteration cap."""
    watchdog = orfs.PlacementWatchdog()
    assert watchdog.check(_nesterov_row(0, 3.078199e7)) is None
    reason = watchdog.check(_nesterov_row(550, 1.178e9))
    assert reason is not None and "diverged" in reason


def test_placement_watchdog_restarts_with_each_placement() -> None:
    """Each placement's first row is its own baseline."""
    watchdog = orfs.PlacementWatchdog()
    assert watchdog.check(_nesterov_row(0, 3.0e7)) is None
    watchdog.check("[INFO GPL-0084] ---- Execute Nesterov Global Placement.\n")
    assert watchdog.check(_nesterov_row(0, 5.0e8)) is None
    assert watchdog.check(_nesterov_row(900, 6.0e8)) is None


def test_placement_watchdog_stops_at_openroads_iteration_limit() -> None:
    """OpenROAD's warning that it hit the iteration limit stops the flow."""
    watchdog = orfs.PlacementWatchdog()
    line = "[WARNING GPL-1010] GPL reached the maximum number of iterations for nesterov 5000.\n"
    assert watchdog.check(line) is not None


def test_run_logged_stops_a_command_the_watchdog_rejects(tmp_path: Path) -> None:
    """The command is terminated, and its output up to the end is still logged."""
    # SIGTERM is blocked until the child waits for it: a handler that ran
    # inside print()'s own flush would find stdout busy and fail to write.
    child = (
        "import signal, sys\n"
        "signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})\n"
        "print('        0 |   0.9993 |  3.078199e+07 |   +0.00% |  1.95e-17 |', flush=True)\n"
        "print('      550 |   0.2604 |  1.177593e+09 |  +29.49% |  3.61e-07 |', flush=True)\n"
        "signal.sigwait({signal.SIGTERM})\n"
        "sys.stdout.write('child shutdown line\\n' * 20000)\n"
        "sys.stdout.flush()\n"
    )
    log = tmp_path / "orfs.log"
    status = orfs.run_logged(
        [sys.executable, "-c", child], log, watchdog=orfs.PlacementWatchdog()
    )
    assert status == 1
    text = log.read_text()
    assert "diverged" in text
    assert text.splitlines().count("child shutdown line") == 20000


def test_clock_period_option_rejects_periods_the_sdc_refuses(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The option rejects what the SDC would: four decimals keep div4 exact."""
    for period in (
        "0",
        "0.0",
        "-2",
        "nan",
        "inf",
        "fast",
        "1e-3",
        "08",
        "1.60004",
        "100",
        "1" * 400,
    ):
        with pytest.raises(SystemExit):
            orfs.main(["run", "--clock-period", period])
        assert "expected a positive period in ns" in capsys.readouterr().err


def test_sources_makefile_is_independent_of_the_mount_point(tmp_path: Path) -> None:
    """Sources are checkout-relative and the build holds the sv2v output."""
    rtl = orfs.REPOSITORY_ROOT / "hw" / "rtl"
    converted = str(tmp_path / "nic.v")
    makefile = orfs.sources_makefile(
        [converted, str(rtl / "frost.sv"), str(rtl / "lib" / "cdc" / "cdc_sync.sv")],
        converted,
        [str(rtl / "lib/cache")],
    )

    assert makefile.splitlines()[1:] == [
        "export VERILOG_FILES = \\",
        "  $(WORK_HOME)/src/nic.v \\",
        "  $(FROST_ROOT)/hw/rtl/frost.sv \\",
        "  $(FROST_ROOT)/hw/rtl/lib/cdc/cdc_sync.sv",
        "export VERILOG_INCLUDE_DIRS = $(FROST_ROOT)/hw/rtl/lib/cache",
    ]
    with pytest.raises(ValueError, match="outside the repository"):
        orfs.sources_makefile([converted, "/elsewhere/top.sv"], converted)
    with pytest.raises(ValueError, match="include directory outside"):
        orfs.sources_makefile([converted], converted, ["/elsewhere/headers"])


# Stand-ins for the OpenSTA commands that asic/constraint.sdc calls. The
# constraint commands print "clock <name> <period>", "generated
# <name> <master> <divisor> <pin>", "<input|output> <port> <clock> <delay>",
# "false_path <hold|all> <ports>", or "false_path_to <pins>". The small netlist
# has arbitrary cell and library pin names, a dual-clock memory, and a port
# reaching multiple domains. Cone queries enforce port direction; quiet port
# queries resolve exact names (including bus bits) before wildcard patterns.
# With FROST_HARNESS_NO_PINS set, get_pins finds nothing.
SDC_HARNESS = r"""
set clocks [dict create]
set clock_ports [dict create]
set reference_cells {
    request_ff {C core_clk}
    memory {clk_a core_clk_div4 clk_b core_clk}
    tx_ff {CLK nic_tx_clk}
    rx_z {CLK nic_rx_clk}
    rx_a {CLK nic_rx_clk}
    other_domain {CLK core_clk}
    merged_idcode {C jtag_tck}
    shift_ir {C jtag_tck}
    uart_ff {C core_clk}
    combinational {}
}
set reference_ports {
    o_ddr_axi_arvalid {output {request_ff/Q combinational/Y}}
    i_instr_mem_wrdata[0] {input {memory/data_a}}
    o_nic_tx_raw_data[0] {output {tx_ff/Q}}
    i_nic_rx_raw_data[0] {input {rx_z/D other_domain/D rx_a/D}}
    i_jtag_tdi {input {shift_ir/D merged_idcode/D}}
    o_uart_rx_ready {output {uart_ff/Q}}
}
set async_pins {
    soc.gen_clock_resets_other.ff/RN
    cpu.hart.g_rst_leaves.rst_leaf_q/SET
    soc.unrelated_ff/RN
    soc.gen_jtag_tap.u_jtag_tap.state/RN
}
foreach reset {u_tx_reset u_rx_reset} {
    foreach chain {sync_core sync_req} {
        set path soc.gen_cached_tier.gen_nic_mac_10g.nic_mac.u_cdc.$reset.$chain
        lappend async_pins $path.first/SET $path.last/SET
    }
}
lappend async_pins soc.gen_soc_power_on.preset.first/SET soc.gen_soc_power_on.preset.last/SET
lappend async_pins soc.gen_cpu_power_on.preset.first/SET soc.gen_cpu_power_on.preset.last/SET
foreach pair {fabric_reset debug_reset sysreset_reset ndmreset_reset} {
    foreach chain {reset_a reset_b peer_a peer_b} {
        set path soc.gen_clock_resets.$pair.$chain
        lappend async_pins $path.renamed_ff/SET $path.another_ff/CLEAR $path.mid_a_ff/SET $path.mid_b_ff/CLEAR $path.last/SET
    }
}
proc option {arguments name} {
    return [lindex $arguments [expr {[lsearch -exact $arguments $name] + 1}]]
}
proc create_clock {args} {
    dict set ::clocks [option $args -name] [option $args -period]
    dict set ::clock_ports [lindex $args end] [option $args -name]
    puts "clock [option $args -name] [option $args -period] [lindex $args end]"
}
proc create_generated_clock {args} {
    set master [dict get $::clock_ports [option $args -source]]
    dict set ::clocks [option $args -name] [dict get $::clocks $master]
    puts "generated [option $args -name] $master [option $args -divide_by]\
        [join [lindex $args end] { }]"
}
proc get_pins {args} {
    if {[info exists ::env(FROST_HARNESS_NO_PINS)]} {return {}}
    if {[option $args -filter] ne "is_register_clock == true"} {
        error "get_pins must select register clock pins"
    }
    set pins {}
    foreach cell [option $args -of_objects] {
        foreach {pin clock} [dict get $::reference_cells $cell] {
            lappend pins $cell/$pin
        }
    }
    return $pins
}
proc get_ports {args} {
    set patterns [lindex $args end]
    if {"-quiet" ni $args} {return $patterns}
    set ports {}
    foreach pattern $patterns {
        if {[dict exists $::reference_ports $pattern]} {
            lappend ports $pattern
        } else {
            foreach port [dict keys $::reference_ports] {
                if {[string match $pattern $port]} {lappend ports $port}
            }
        }
    }
    return [lsort -unique $ports]
}
proc get_fanout {args} {
    if {"-flat" ni $args || "-endpoints_only" ni $args} {error "unbounded fanout"}
    set port [lindex [option $args -from] 0]
    if {[get_property $port direction] ne "input"} {error "fanout requires an input port"}
    puts "fanout $port"
    return [lindex [dict get $::reference_ports $port] 1]
}
proc get_fanin {args} {
    if {"-flat" ni $args || "-startpoints_only" ni $args} {error "unbounded fanin"}
    set port [lindex [option $args -to] 0]
    if {[get_property $port direction] ne "output"} {error "fanin requires an output port"}
    puts "fanin $port"
    return [lindex [dict get $::reference_ports $port] 1]
}
proc get_cells {args} {
    return [lsort -unique [lmap pin [option $args -of_objects] {file dirname $pin}]]
}
proc all_registers {args} {
    if {$args ne "-async_pins"} {error "expected asynchronous control pins"}
    return $::async_pins
}
proc get_clocks {names} {
    foreach name $names {
        if {![dict exists $::clocks $name]} {error "unknown clock $name"}
    }
    return $names
}
proc set_clock_groups {args} {
    foreach {flag members} [lrange $args 1 end] {
        if {$flag eq "-group"} {puts "group [join $members { }]"}
    }
}
proc set_max_delay {delay args} {puts "max_delay $delay [join $args { }]"}
proc set_min_delay {delay args} {puts "min_delay $delay [join $args { }]"}
proc all_inputs {args} {return $::inputs}
proc all_outputs {} {return $::outputs}
proc get_full_name {object} {return $object}
proc get_property {object property} {
    switch $property {
        period {return [dict get $::clocks $object]}
        direction {
            if {[llength $object] != 1} {error "direction requires exactly one port"}
            return [lindex [dict get $::reference_ports [lindex $object 0]] 0]
        }
        clocks {
            return [dict get $::reference_cells [file dirname $object] [file tail $object]]
        }
        default {error "unexpected property $property"}
    }
}
proc set_input_delay {delay args} {
    puts "input [lindex $args end] [option $args -clock] $delay"
    if {"-clock_fall" in $args} {
        puts "falling_input $delay [join $args { }]"
    }
}
proc set_output_delay {delay args} {
    puts "output [lindex $args end] [option $args -clock] $delay"
}
proc set_false_path {args} {
    if {"-to" in $args} {
        puts "false_path_to [join [option $args -to] { }]"
        return
    }
    set checks [expr {"-hold" in $args ? "hold" : "all"}]
    puts "false_path $checks [join [option $args -from] { }]"
}
set inputs {
    i_rst i_instr_mem_en i_instr_mem_wrdata[3] i_ddr_axi_rdata[7]
    i_power_on_rst i_nic_rx_raw_data[5] i_nic_rx_signal_ok i_jtag_tms i_jtag_tdi i_jtag_trst_n
    i_nic_tx_clk_ok i_nic_rx_clk_ok i_nic_phy_status[2]
}
set outputs {o_uart_wr_en o_ddr_axi_araddr[4] o_nic_tx_raw_data[9] o_jtag_tdo}
source [lindex $argv 0]
"""
# The clock that times each of the harness's ports.
PORT_CLOCKS = {
    "i_rst": "core_clk",
    "i_instr_mem_en": "core_clk_div4",
    "i_instr_mem_wrdata[3]": "core_clk_div4",
    "i_ddr_axi_rdata[7]": "core_clk",
    "i_nic_rx_raw_data[5]": "nic_rx_clk",
    "i_nic_rx_signal_ok": "nic_rx_clk",
    "i_jtag_tms": "jtag_tck",
    "i_jtag_tdi": "jtag_tck",
    "i_jtag_trst_n": "jtag_tck",
    "i_power_on_rst": "core_clk",
    "i_nic_tx_clk_ok": "core_clk",
    "i_nic_rx_clk_ok": "core_clk",
    "i_nic_phy_status[2]": "core_clk",
    "o_uart_wr_en": "core_clk",
    "o_ddr_axi_araddr[4]": "core_clk",
    "o_nic_tx_raw_data[9]": "nic_tx_clk",
    "o_jtag_tdo": "jtag_tck",
}


def _evaluate_sdc(
    tmp_path: Path,
    core_period: str | None = None,
    *,
    find_pins: bool = True,
    cpu_period: str | None = None,
    netlist_changes: str = "",
    sdc_commands: str = "",
) -> subprocess.CompletedProcess[str]:
    """Run the SDC against the harness's netlist and requested clock settings."""
    harness = tmp_path / "harness.tcl"
    harness.write_text(
        SDC_HARNESS.replace(
            "source [lindex $argv 0]", netlist_changes + "\nsource [lindex $argv 0]"
        )
        + "\n"
        + sdc_commands
    )
    environment = {
        name: value
        for name, value in os.environ.items()
        if name
        not in (
            orfs.CLOCK_PERIOD_VARIABLE,
            "FROST_HARNESS_NO_PINS",
            "FROST_CPU_CLOCK_PERIOD",
        )
    }
    if core_period is not None:
        environment[orfs.CLOCK_PERIOD_VARIABLE] = core_period
    if cpu_period is not None:
        environment["FROST_CPU_CLOCK_PERIOD"] = cpu_period
    if not find_pins:
        environment["FROST_HARNESS_NO_PINS"] = "1"
    return subprocess.run(
        ["tclsh", str(harness), str(ASIC_DIRECTORY / "constraint.sdc")],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=environment,
    )


def _sdc_constraints(
    tmp_path: Path, core_period: str | None = None
) -> tuple[dict[str, float], dict[str, tuple[str, float]]]:
    """Return the clock periods and the ports' (clock, delay) that the SDC sets."""
    result = _evaluate_sdc(tmp_path, core_period)
    assert result.returncode == 0, result.stderr
    periods: dict[str, float] = {}
    delays: dict[str, tuple[str, float]] = {}
    for line in result.stdout.splitlines():
        kind, *fields = line.split()
        if kind == "clock":
            periods[fields[0]] = float(fields[1])
        elif kind == "generated":
            periods[fields[0]] = periods[fields[1]] * int(fields[2])
        elif kind in ("input", "output"):
            delays[fields[0]] = (fields[1], float(fields[2]))
    return periods, delays


def test_clock_periods_match_the_rtl_and_board(tmp_path: Path) -> None:
    """The core clock is CLK_FREQ_HZ; the NIC clocks are the Ethernet reference."""
    rtl = (orfs.REPOSITORY_ROOT / "hw/rtl/platform_top.sv").read_text()
    match = re.search(r"parameter int unsigned CLK_FREQ_HZ = (\d+)", rtl)
    assert match is not None
    core_ns = 1e9 / int(match[1])
    periods, _ = _sdc_constraints(tmp_path)

    assert periods["core_clk"] == pytest.approx(core_ns, abs=5e-4)
    assert periods["core_clk"] == orfs.default_clock_period()
    assert periods["core_clk_div4"] == pytest.approx(4 * periods["core_clk"])
    for nic_clock in ("nic_tx_clk", "nic_rx_clk"):
        assert periods[nic_clock] == pytest.approx(1e3 / 161.1328125, abs=5e-4)


@pytest.mark.parametrize("core_period", [None, "1.6", "2.25", "1.6001"])
def test_core_clock_period_sets_the_core_clocks_and_their_ports(
    tmp_path: Path, core_period: str | None
) -> None:
    """The quarter-rate clock and every port's delay follow the core period.

    Ports take a fifth of their clock's period, counted from the clock's I/O
    copy; the NIC and JTAG clocks stay.
    """
    periods, delays = _sdc_constraints(tmp_path, core_period)
    core = orfs.default_clock_period() if core_period is None else float(core_period)

    assert periods["core_clk"] == pytest.approx(core)
    assert periods["core_clk_div4"] == pytest.approx(4 * core)
    assert periods["nic_tx_clk"] == periods["nic_rx_clk"] == pytest.approx(6.206)
    assert periods["jtag_tck"] == pytest.approx(100.0)
    assert {port: clock for port, (clock, _) in delays.items()} == {
        port: f"{clock}_io" for port, clock in PORT_CLOCKS.items()
    }
    for port, (clock, delay) in delays.items():
        assert delay == pytest.approx(periods[clock] / 5), port


def test_each_clock_has_an_io_copy_at_one_pin(tmp_path: Path) -> None:
    """Every clock's ports count from a copy generated inside the chip.

    The copy divides by one, so it keeps its master's period. Connectivity
    and clock membership select a pin even after registers merge or change
    names, and a missing reference stops the constraints.
    """
    result = _evaluate_sdc(tmp_path)
    assert result.returncode == 0, result.stderr
    generated = {
        fields[0]: (fields[1], fields[2], fields[3:])
        for kind, *fields in (line.split() for line in result.stdout.splitlines())
        if kind == "generated"
    }
    masters = ("core_clk", "core_clk_div4", "nic_tx_clk", "nic_rx_clk", "jtag_tck")
    assert {name: master for name, (master, _, _) in generated.items()} == {
        f"{master}_io": master for master in masters
    }
    for name, (_, divisor, pins) in generated.items():
        assert divisor == "1", name
        assert len(pins) == 1, name
    assert {name: pins for name, (_, _, pins) in generated.items()} == {
        "core_clk_io": ["request_ff/C"],
        "core_clk_div4_io": ["memory/clk_a"],
        "nic_tx_clk_io": ["tx_ff/CLK"],
        "nic_rx_clk_io": ["rx_a/CLK"],
        "jtag_tck_io": ["merged_idcode/C"],
    }

    missing = _evaluate_sdc(tmp_path, find_pins=False)
    assert missing.returncode != 0
    assert "no core_clk register clock pin" in missing.stderr


def test_io_references_survive_cell_and_library_pin_renaming(tmp_path: Path) -> None:
    """Neither the former bypass flop nor any generated cell name is required."""
    result = _evaluate_sdc(
        tmp_path,
        netlist_changes=r"""
        set rename {merged_idcode arbitrary_42 shift_ir arbitrary_43 request_ff arbitrary_9
                    memory arbitrary_8 tx_ff arbitrary_7 rx_a arbitrary_6 rx_z arbitrary_5}
        set reference_cells [string map $rename $reference_cells]
        set reference_ports [string map $rename $reference_ports]
        dict set reference_cells arbitrary_42 {CLOCK_INPUT jtag_tck}
        """,
    )
    assert result.returncode == 0, result.stderr
    assert "generated jtag_tck_io jtag_tck 1 arbitrary_42/CLOCK_INPUT" in result.stdout
    assert "generated core_clk_io core_clk 1 arbitrary_9/C" in result.stdout
    assert "generated nic_rx_clk_io nic_rx_clk 1 arbitrary_5/CLK" in result.stdout


@pytest.mark.parametrize("cpu_period", [None, "3.103"], ids=["common", "separate"])
def test_io_reference_cones_follow_port_direction(
    tmp_path: Path, cpu_period: str | None
) -> None:
    """Inputs use bounded fanout; outputs use bounded fanin, in both CPU modes."""
    result = _evaluate_sdc(tmp_path, cpu_period=cpu_period)
    assert result.returncode == 0, result.stderr
    assert {
        line
        for line in result.stdout.splitlines()
        if line.startswith(("fanin ", "fanout "))
    } == {
        f"fanin {'o_uart_rx_ready' if cpu_period else 'o_ddr_axi_arvalid'}",
        "fanout i_instr_mem_wrdata[0]",
        "fanin o_nic_tx_raw_data[0]",
        "fanout i_nic_rx_raw_data[0]",
        "fanout i_jtag_tdi",
    }


def test_io_reference_rejects_multi_port_wildcard(tmp_path: Path) -> None:
    """An ambiguous port query must stop before choosing a cone."""
    result = _evaluate_sdc(
        tmp_path,
        netlist_changes="dict set reference_ports o_nic_tx_raw_valid {output {tx_ff/Q}}",
        sdc_commands="io_reference_pin nic_tx_clk o_nic_tx_raw_*",
    )
    assert result.returncode != 0
    assert (
        "the I/O reference port for nic_tx_clk, o_nic_tx_raw_*, must exist exactly once"
        in result.stderr
    )


def test_io_reference_memory_checks_domain_before_sorting(tmp_path: Path) -> None:
    """A macro's earlier wrong-domain clock must not displace the right clock."""
    result = _evaluate_sdc(
        tmp_path,
        netlist_changes="dict set reference_cells memory {clk_a core_clk clk_z core_clk_div4}",
    )
    assert result.returncode == 0, result.stderr
    assert "generated core_clk_div4_io core_clk_div4 1 memory/clk_z" in result.stdout


def _rtl_without_comments(relative: str) -> str:
    """Read declarations and scopes without accepting stale commented-out RTL."""
    rtl = (orfs.REPOSITORY_ROOT / relative).read_text()
    return re.sub(r"/\*.*?\*/|//[^\n]*", "", rtl, flags=re.DOTALL)


@pytest.mark.parametrize(
    ("port", "direction"),
    [
        ("o_ddr_axi_arvalid", "output"),
        ("i_instr_mem_wrdata[0]", "input"),
        ("o_nic_tx_raw_data[0]", "output"),
        ("i_nic_rx_raw_data[0]", "input"),
        ("i_jtag_tdi", "input"),
        ("o_uart_rx_ready", "output"),
    ],
    ids=["ddr", "program", "tx", "rx", "jtag", "uart"],
)
def test_io_reference_ports_match_rtl(port: str, direction: str) -> None:
    """All six SDC references, including the separate-CPU UART, are real ports."""
    sdc = "\n".join(
        line.partition("#")[0]
        for line in (ASIC_DIRECTORY / "constraint.sdc").read_text().splitlines()
    )
    table = re.search(r"^set io_references \{\n(.*?)^\}", sdc, re.MULTILINE | re.DOTALL)
    assert table is not None
    references = {
        line.split()[2].strip("{}") for line in table[1].splitlines() if line.strip()
    }
    references.update(re.findall(r"^\s*lset io_references 2 (\w+)", sdc, re.MULTILINE))
    assert port in references
    name = port.partition("[")[0]
    for relative in ("hw/rtl/platform_top.sv", "hw/rtl/soc_top/soc_top.sv"):
        rtl = _rtl_without_comments(relative)
        declaration = re.search(
            rf"\b(input|output)\s+logic\s*(\[[^\]]+\])?\s*{name}\s*[,=]", rtl
        )
        assert declaration is not None, (relative, port)
        assert declaration[1] == direction, (relative, port)
        if "[" in port:
            bounds = re.fullmatch(r"\[\s*(\d+)\s*:\s*(\d+)\s*\]", declaration[2])
            assert bounds is not None, (relative, port)
            bit = int(port.partition("[")[2].removesuffix("]"))
            assert (
                min(map(int, bounds.groups())) <= bit <= max(map(int, bounds.groups()))
            )
        else:
            assert declaration[2] is None, (relative, port)
    platform = _rtl_without_comments("hw/rtl/platform_top.sv")
    assert re.search(rf"\.{name}\(\s*{name}\s*\)", platform), port


def test_cpu_boundary_reset_scope_matches_rtl() -> None:
    """The flattened SDC scope names the SoC's conditional reset-pair block."""
    sdc = (ASIC_DIRECTORY / "constraint.sdc").read_text()
    scope = re.search(r"lappend reset_chains (\w+)\.(\w+)\.\$pair\.\$chain", sdc)
    assert scope is not None
    platform = _rtl_without_comments("hw/rtl/platform_top.sv")
    assert re.search(rf"\bsoc_top\s*#\(.*?\)\s*{scope[1]}\s*\(", platform, re.DOTALL)
    soc = _rtl_without_comments("hw/rtl/soc_top/soc_top.sv")
    block = re.search(
        rf"\bif\s*\(ASYNC_CPU_CLOCK\)\s*begin\s*:\s*{scope[2]}\b(.*?)end else begin",
        soc,
        re.DOTALL,
    )
    assert block is not None
    assert set(
        re.findall(
            r"\bcdc_reset_pair\s*(?:#\s*\([^;]*?\)\s*)?(\w+)\s*\(",
            block[1],
            re.DOTALL,
        )
    ) == {
        "fabric_reset",
        "debug_reset",
        "sysreset_reset",
        "ndmreset_reset",
    }
    for inst_match in re.finditer(
        r"\bcdc_reset_pair\s*(?:#\s*\([^;]*?\)\s*)?(\w+)\s*\((.*?)\);",
        block[1],
        re.DOTALL,
    ):
        arst = re.search(r"\.i_arst\s*\(([^()]+)\)", inst_match[2])
        assert arst is not None, inst_match[1]
        assert re.fullmatch(r"\w+", arst[1].strip()), (inst_match[1], arst[1])


@pytest.mark.parametrize(
    ("clock", "port", "cells", "cpu_period"),
    [
        ("core_clk", "o_ddr_axi_arvalid", ["request_ff"], None),
        ("core_clk_div4", "i_instr_mem_wrdata[0]", ["memory"], None),
        ("nic_tx_clk", "o_nic_tx_raw_data[0]", ["tx_ff"], None),
        ("nic_rx_clk", "i_nic_rx_raw_data[0]", ["rx_a", "rx_z"], None),
        ("jtag_tck", "i_jtag_tdi", ["merged_idcode", "shift_ir"], None),
        ("core_clk", "o_uart_rx_ready", ["uart_ff"], "3.103"),
    ],
    ids=["ddr", "program", "tx", "rx", "jtag", "uart"],
)
@pytest.mark.parametrize("failure", ["port", "empty_cone", "wrong_domain"])
def test_io_references_reject_missing_or_wrong_domain_registers(
    tmp_path: Path,
    clock: str,
    port: str,
    cells: list[str],
    cpu_period: str | None,
    failure: str,
) -> None:
    """A missing reference must fail rather than leave its ports unconstrained."""
    if failure == "port":
        changes = f"dict unset reference_ports {{{port}}}"
    elif failure == "empty_cone":
        changes = (
            f"dict set reference_ports {{{port}}} "
            f"[lreplace [dict get $reference_ports {{{port}}}] 1 1 {{}}]"
        )
    else:
        changes = "\n".join(
            f"dict set reference_cells {cell} {{CLK unrelated_clock}}" for cell in cells
        )
    result = _evaluate_sdc(tmp_path, cpu_period=cpu_period, netlist_changes=changes)
    assert result.returncode != 0
    assert "constraint.sdc:" in result.stderr
    assert clock in result.stderr and port in result.stderr


def test_clock_tree_synthesis_takes_each_clock_port_as_a_root(tmp_path: Path) -> None:
    """CTS_ARGS in config.mk lists the net of every clock's port.

    From the SDC's clocks, clock tree synthesis would take each I/O copy for a
    second clock on its master's net and stop, so it takes its roots from the
    list, with ORFS's other default arguments.
    """
    result = _evaluate_sdc(tmp_path)
    assert result.returncode == 0, result.stderr
    ports = {
        fields[2]
        for kind, *fields in (line.split() for line in result.stdout.splitlines())
        if kind == "clock"
    }
    config = (ASIC_DIRECTORY / "config.mk").read_text().replace("\\\n", " ")
    match = re.search(r"^export CTS_ARGS = (.*)$", config, re.MULTILINE)
    assert match is not None
    arguments = match[1].split(maxsplit=3)
    assert arguments[:3] == [
        "-sink_clustering_enable",
        "-repair_clock_nets",
        "-clk_nets",
    ]
    assert arguments[3].startswith("{") and arguments[3].endswith("}")
    assert sorted(arguments[3][1:-1].split()) == sorted(ports)


def test_only_the_asynchronous_levels_are_false_paths(tmp_path: Path) -> None:
    """Every other input keeps its setup and hold checks."""
    result = _evaluate_sdc(tmp_path)
    assert result.returncode == 0, result.stderr
    false_paths: dict[str, set[str]] = {"hold": set(), "all": set()}
    for line in result.stdout.splitlines():
        kind, *fields = line.split()
        if kind == "false_path":
            false_paths[fields[0]].update(fields[1:])

    assert false_paths == {
        "hold": set(),
        "all": {
            "i_power_on_rst",
            "i_nic_tx_clk_ok",
            "i_nic_rx_clk_ok",
            "i_nic_phy_status*",
        },
    }


def test_core_clock_period_must_be_a_positive_number(tmp_path: Path) -> None:
    """A malformed period stops the flow instead of creating a broken clock."""
    for period in ("fast", "0", "0.0000", "-1.6", "1e-3", "08", "1.60004", "100"):
        result = _evaluate_sdc(tmp_path, period)
        assert result.returncode != 0
        assert "FROST_CORE_CLOCK_PERIOD must be a positive number" in result.stderr
    # An empty variable means the default.
    assert _sdc_constraints(tmp_path, "")[0]["core_clk"] == orfs.default_clock_period()


def test_abc_reads_the_default_core_period() -> None:
    """The upstream ORFS extractor and FROST must agree on the default in ns.

    ORFS's sed takes the first line that starts with "set clk_period" or holds
    "-period" and a word. FROST's Make configuration converts the default to ps.
    """
    for line in (ASIC_DIRECTORY / "constraint.sdc").read_text().splitlines():
        match = re.match(r"set\s+clk_period\s+(\S+)", line) or re.search(
            r"-period\s+(\S+)", line
        )
        if match:
            assert float(match[1]) == orfs.default_clock_period()
            break
    else:
        pytest.fail("ORFS finds no clock period in asic/constraint.sdc")


@pytest.mark.parametrize("cpu_period", [None, "2.5"])
def test_trst_release_is_timed_while_tck_is_low(
    tmp_path: Path, cpu_period: str | None
) -> None:
    """The TAP needs recovery and removal at both edges after external release."""
    result = _evaluate_sdc(tmp_path, cpu_period=cpu_period)
    assert result.returncode == 0, result.stderr
    assert [s for s in result.stdout.splitlines() if s.startswith("falling_input")] == [
        "falling_input 10 -clock jtag_tck_io -clock_fall -min i_jtag_trst_n",
        "falling_input 20 -clock jtag_tck_io -clock_fall -max -add_delay i_jtag_trst_n",
    ]


@pytest.mark.parametrize(
    "period,unsafe",
    [
        ("1.2412", True),
        ("1.2413", False),
        ("31.0299", False),
        ("31.03", True),
        ("40", True),
    ],
)
def test_fifo_period_limits(tmp_path: Path, period: str, unsafe: bool) -> None:
    """Both SRAM FIFOs depend on the SoC clock, independently of CPU period."""
    result = _evaluate_sdc(tmp_path, period, cpu_period="1.2")
    assert result.returncode == 0, result.stderr
    assert ("timing experiment only" in result.stdout) == unsafe
    _write_synthesized_build(tmp_path, period, cpu=1.2)
    record = orfs.Build.read(tmp_path)
    assert record is not None
    record.warnings = orfs.clock_warnings(record.core, record.cpu)
    record.save(tmp_path)
    summary = orfs.summary_markdown(tmp_path, "")
    # Liberty can independently flag a fast CPU. Isolate the FIFO warning.
    assert ("FIFO" in summary) == unsafe


@pytest.mark.parametrize("core_period", ["1.6", "3.103", "8"])
@pytest.mark.parametrize("cpu_period", [None, "1.3", "3.103", "7"])
def test_crossing_limits(
    tmp_path: Path, core_period: str, cpu_period: str | None
) -> None:
    """Bound asynchronous pairs only, leaving the related loader fully timed."""
    result = _evaluate_sdc(
        tmp_path,
        core_period,
        cpu_period=cpu_period,
        netlist_changes="dict set reference_cells request_ff {C cpu_clk}"
        if cpu_period
        else "",
    )
    assert result.returncode == 0, result.stderr
    if cpu_period:
        assert "generated core_clk_io core_clk 1 uart_ff/C" in result.stdout
    assert not any(line.startswith("group ") for line in result.stdout.splitlines())

    soc = "core_clk core_clk_io"
    cpu = "cpu_clk" if cpu_period else soc
    tx = "nic_tx_clk nic_tx_clk_io"
    rx = "nic_rx_clk nic_rx_clk_io"
    tck = "jtag_tck jtag_tck_io"
    periods = {soc: float(core_period), tx: 6.206, rx: 6.206, tck: 100.0}
    pairs = [(soc, tx), (soc, rx), (tx, rx), (tck, cpu)]
    if cpu_period:
        periods[cpu] = float(cpu_period)
        pairs.append((cpu, soc))

    expected = {
        f"-ignore_clock_latency -from {src} -to {dst}": 0.8
        * min(periods[src], periods[dst])
        for a, b in pairs
        for src, dst in ((a, b), (b, a))
    }
    for kind in ("min_delay", "max_delay"):
        rows = [
            line.split(maxsplit=2)
            for line in result.stdout.splitlines()
            if line.startswith(kind)
        ]
        assert len(rows) == len(expected)
        actual = {opts: float(delay) for _, delay, opts in rows}
        assert actual == pytest.approx(
            expected if kind == "max_delay" else dict.fromkeys(expected, 0.0)
        )


@pytest.mark.parametrize("cpu_period", [None, "2.5"])
def test_only_release_chains_have_reset_exceptions(
    tmp_path: Path, cpu_period: str | None
) -> None:
    """Cut only the release chains, excluding CPU leaves, the TAP and siblings."""
    result = _evaluate_sdc(tmp_path, cpu_period=cpu_period)
    assert result.returncode == 0, result.stderr
    paths = [
        pin
        for line in result.stdout.splitlines()
        if line.startswith("false_path_to ")
        for pin in line.split()[1:]
    ]
    assert len(set(paths)) == len(paths) == (92 if cpu_period else 10)
    assert sum(pin.startswith("soc.gen_clock_resets.") for pin in paths) == (
        80 if cpu_period else 0
    )
    assert sum(pin.startswith("soc.gen_soc_power_on.preset.") for pin in paths) == 2
    assert sum(pin.startswith("soc.gen_cpu_power_on.preset.") for pin in paths) == (
        2 if cpu_period else 0
    )
    assert sum(".nic_mac.u_cdc.u_" in pin for pin in paths) == 8


@pytest.mark.parametrize(
    ("scope", "stages"),
    [
        ("soc.gen_soc_power_on.preset", 2),
        ("soc.gen_cpu_power_on.preset", 2),
        ("soc.gen_clock_resets.fabric_reset.reset_a", 5),
        ("soc.gen_clock_resets.debug_reset.peer_b", 5),
        ("soc.gen_cached_tier.gen_nic_mac_10g.nic_mac.u_cdc.u_tx_reset.sync_req", 2),
        ("soc.gen_cached_tier.gen_nic_mac_10g.nic_mac.u_cdc.u_rx_reset.sync_core", 2),
    ],
)
def test_incomplete_reset_match_fails(tmp_path: Path, scope: str, stages: int) -> None:
    """Other complete chains and similarly named siblings cannot mask a lost pin."""
    result = _evaluate_sdc(
        tmp_path,
        cpu_period="3.103",
        netlist_changes=f"""
            set index [lsearch -glob $async_pins {scope}.*]
            lset async_pins $index {scope}_other.ff/RN
        """,
    )
    assert result.returncode != 0
    assert (
        f"expected {stages} asynchronous reset pins in {scope}, found {stages - 1}"
        in result.stderr
    )


def test_mocked_memories_come_from_the_synthesis_log(tmp_path: Path) -> None:
    """The summary lists shrunk memories, largest first, with their dimensions."""
    log = tmp_path / "1_2_yosys.log"
    log.write_text(
        "Memory top/small has dimensions 32 x 64 = 2048\n"
        "Memory top/tags has dimensions 4096 x 17 = 69632\n"
        "Shrunk memory top/tags from 4096 rows to 1\n"
        "Memory top/data has dimensions 65536 x 256 = 16777216\n"
        "Shrunk memory top/data from 65536 rows to 1\n"
    )

    assert orfs.mocked_memories(log) == [
        ("top/data", 65536, 256),
        ("top/tags", 4096, 17),
    ]
    assert orfs.mocked_memories(tmp_path / "missing.log") == []


def test_sram_macros_come_from_the_synthesis_statistics(tmp_path: Path) -> None:
    """The summary counts each macro over the whole design."""
    statistics = tmp_path / "synth_stat.txt"
    statistics.write_text(
        "=== platform_top ===\n"
        "        2   1.27E+06        2   1.27E+06   sram_1w1r_4096x64_m8\n"
        "=== design hierarchy ===\n"
        "       10   6.35E+06        8   5.08E+06   sram_1w1r_4096x64_m8\n"
        "        4 2.64E+05        4 2.64E+05   sram_1w1r_1024x18\n"
        "   271588 5.06E+05   187232 3.49E+05   MUX2_X1\n"
    )

    assert orfs.sram_macros(statistics) == [
        ("sram_1w1r_4096x64_m8", 10),
        ("sram_1w1r_1024x18", 4),
    ]
    assert orfs.sram_macros(tmp_path / "missing.txt") == []


def test_macro_size_reads_the_lef() -> None:
    """A run takes each macro's size from its committed LEF."""
    assert orfs.macro_size("sram_1w1r_4096x64_m8") == (751.9, 845.13)
    assert orfs.macro_size("sram_missing") is None


@pytest.mark.synthesis
def test_mac_buffers_map_to_sram_and_only_descriptors_exceed_threshold(
    tmp_path: Path,
) -> None:
    """Before the ASIC Tcl maps RX lengths, check the MAC's nine SRAMs and queue."""
    root = orfs.REPOSITORY_ROOT
    net10g = root / "hw/rtl/net10g"
    sources = sorted(net10g.glob("*_pkg.sv")) + sorted(
        path for path in net10g.glob("*.sv") if not path.name.endswith("_pkg.sv")
    )
    converted = tmp_path / "net10g.v"
    subprocess.run(
        [
            "sv2v",
            "-DSYNTHESIS",
            "--exclude=Always",
            f"--write={converted}",
            *map(str, sources),
            "+RTS",
            "-N2",
            "-M2G",
            "-RTS",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=300,
    )
    converted.write_text(re.sub(r"\balways_comb\b", "always @*", converted.read_text()))
    commands = [
        f"read_liberty -lib {path}"
        for path in sorted((ASIC_DIRECTORY / "sram/macros").glob("*/*.lib"))
    ]
    for source in (
        converted,
        root / "hw/rtl/lib/cdc/cdc_sync.sv",
        root / "hw/rtl/lib/ram/sdp_block_ram_dc_init.sv",
        ASIC_DIRECTORY / "sram/frost_sram_1w1r.sv",
    ):
        commands.append(f"read_verilog -sv -DSYNTHESIS -DFROST_SRAM_MACROS {source}")
    netlist = tmp_path / "net10g.json"
    commands += [
        "hierarchy -check -top eth10g_mac_pcs",
        "synth -top eth10g_mac_pcs -flatten -nofsm -run coarse",
        "check -assert",
        f"write_json {netlist}",
    ]
    subprocess.run(
        ["yosys", "-Q", "-T", "-p", "; ".join(commands)],
        check=True,
        capture_output=True,
        text=True,
        timeout=300,
    )
    cells = json.loads(netlist.read_text())["modules"]["eth10g_mac_pcs"]["cells"]
    macros = Counter(
        cell["type"] for cell in cells.values() if cell["type"].startswith("sram_")
    )
    assert macros == {"sram_1w1r_4096x64_m8": 1, "sram_1w1r_4096x8": 8}
    large_arrays = []
    for name, cell in cells.items():
        if cell["type"] not in ("$mem", "$mem_v2"):
            continue
        rows = int(cell["parameters"]["SIZE"], 2)
        width = int(cell["parameters"]["WIDTH"], 2)
        if rows * width > 4096:
            large_arrays.append((name, rows, width))
    assert large_arrays == [("mac_rx.packet_length", 512, 14)]


def test_summary_reports_a_partial_build(tmp_path: Path) -> None:
    """A run that stopped after synthesis still summarizes what it has."""
    logs = tmp_path / orfs.FLOW_SUBDIRECTORY.format(kind="logs")
    logs.mkdir(parents=True)
    (logs / "1_synth.json").write_text(
        json.dumps(
            {
                "synth__design__instance__count__stdcell": 1234567,
                "synth__design__instance__area__stdcell": 2345678.9,
            }
        )
    )

    _write_synthesized_build(tmp_path, "1.6000", target="synth")
    summary = orfs.summary_markdown(tmp_path, "Total 42 1024")

    assert "| Standard cells | 1,234,567 | - |" in summary
    assert "| Standard-cell area (um^2) | 2,345,679 | - |" in summary
    assert "The final report has not run." in summary
    assert "Total 42 1024" in summary
    assert "Verified through **synth**" in summary
    assert "Core clock period: 1.6 ns." in orfs.summary_markdown(tmp_path, "")

    # A resumed build has only the stage databases it was given.
    results = tmp_path / orfs.FLOW_SUBDIRECTORY.format(kind="results")
    (results / "1_synth.sdc").rename(results / "5_1_grt.sdc")
    (results / "1_2_yosys.sdc").write_text(
        "create_clock -name core_clk -period $clk_period [get_ports i_clk]\n"
    )
    assert orfs.built_clock_period(tmp_path) == pytest.approx(1.6)


def test_blocks_follow_both_hierarchy_separators() -> None:
    """Blocks are the first four scopes, whether Yosys or OpenROAD named them."""
    assert (
        orfs.block(
            "cpu.hart.cpu_inst.u_tomasulo.u_rob/u_bank.g_banks[0].ram[0][7]$_DFFE_PP_"
        )
        == "cpu.hart.cpu_inst.u_tomasulo"
    )
    assert orfs.block("cpu.hart.cpu_inst.if_stage_inst.ras_q[63]$_DFF_P_") == (
        "cpu.hart.cpu_inst.if_stage_inst"
    )
    assert orfs.block("data_memory.memory[0][23]$_DFFE_PP_") == "data_memory"
    assert orfs.block("data_memory_address_registered[25]$_DFF_P_") == "top"
    assert orfs.block("o_nic_tx_raw_data[42]", {"o_nic_tx_raw_data[42]"}) == "ports"
    assert orfs.port_names(
        "set_input_delay 0.32 -clock [get_clocks {core_clk}] -add_delay "
        "[get_ports {i_ddr_axi_bid[0]}]\nset_false_path -from [list "
        "[get_ports {i_jtag_trst_n}]]\n"
    ) == {"i_ddr_axi_bid[0]", "i_jtag_trst_n"}


def test_mocked_rows_are_single_row_memories_from_the_log() -> None:
    """Row 0 of a mocked memory counts; a same-named array with more rows does not."""
    points = {
        "data_memory.memory[0][23]$_DFFE_PP_",
        "cpu_inst.u_rob/u_alloc.g_banks[1].u_bank.ram[0][5]$_DFFE_PP_",
        "cpu_inst.u_fetch.u_side.u_ram.ram[0]$_DFFE_PP_",
        "cpu_inst.u_fifo.memory[0][3]$_DFFE_PP_",
        "cpu_inst.u_fifo.memory[1][3]$_DFFE_PP_",
        "cpu_inst.u_rob/u_alloc.g_banks[1].u_bank.ram_q[2]$_DFF_P_",
        "i_rst",
    }
    memories = [
        "cpu_and_mem/data_memory.memory",
        "$paramod\\reorder_buffer/u_alloc.g_banks[1].u_bank.ram",
        "$paramod$0123\\imem_sideband_scalar_bank/u_ram.ram",
    ]

    assert orfs.mocked_rows(points, memories) == {
        "data_memory.memory[0][23]$_DFFE_PP_",
        "cpu_inst.u_rob/u_alloc.g_banks[1].u_bank.ram[0][5]$_DFFE_PP_",
        "cpu_inst.u_fetch.u_side.u_ram.ram[0]$_DFFE_PP_",
    }


def _path(slack: float, start: str, end: str, **fields: object) -> orfs.TimingPath:
    """Return a core clock path with the given slack and points."""
    values: dict[str, object] = {
        "capture": "core_clk",
        "launch": "core_clk",
        "slack": slack,
        "launched": 0.4,
        "arrival": 2.0,
        "required": 2.0 + slack,
        "skew": 0.0,
        "cells": 20,
        "buffers": 4,
        "startpoint": start,
        "endpoint": end,
        "endpoint_pin": f"{end}/D",
        "launch_edge": 0.0,
        "capture_edge": 1.6,
    }
    values.update(fields)
    return orfs.TimingPath(**values)  # type: ignore[arg-type]


def test_path_report_ranks_blocks_and_families(tmp_path: Path) -> None:
    """The report gives each clock's slack, the core fmax, and the worst families."""
    table = tmp_path / "5_1_grt_paths.tsv"
    table.write_text(
        "capture\tlaunch\tslack\tlaunched\tarrival\trequired\tskew\tcells\t"
        "buffers\tstartpoint\tendpoint\tlaunch_edge\tcapture_edge\tendpoint_pin\n"
        "core_clk\tcore_clk\t-0.8\t0.5\t2.9\t2.1\t0.01\t31\t9\t"
        "cpu_inst.u_rob.head_q$_DFF_P_\tcpu_inst.u_int_rs.src_q[3]$_DFF_P_\t0\t1.6\t"
        "cpu_inst.u_int_rs.src_q[3]$_DFF_P_/D\n"
        "core_clk\tcore_clk\t-3.2e-05\t0.5\t2.1\t2.1\t0.01\t12\t2\t"
        "cpu_inst.u_lq.c_q$_DFF_P_\tcpu_inst.u_lq.d_q$_DFF_P_\t0\t1.6\t"
        "cpu_inst.u_lq.d_q$_DFF_P_/D\n"
    )
    paths = orfs.read_paths(table) + [
        _path(
            -0.75, "cpu_inst.u_rob.tail_q$_DFF_P_", "cpu_inst.u_int_rs.src_q[4]$_DFF_P_"
        ),
        # An input with its I/O delay is worse than any register path.
        _path(
            -1.2,
            "i_instr_mem_en",
            "data_memory.memory[0][1]$_DFFE_PP_",
            launch="core_clk_div4",
        ),
        _path(0.2, "cpu_inst.u_lq.a_q$_DFF_P_", "cpu_inst.u_lq.b_q$_DFF_P_"),
        _path(
            -0.9,
            "gen.l2.q$_DFF_P_",
            "gen.l1.q$_DFF_P_",
            capture="core_clk_div4",
            launch="core_clk_div4",
            capture_edge=6.4,
        ),
        _path(
            1.0,
            "u_dtm.a$_DFF_P_",
            "u_dtm.b$_DFF_P_",
            capture="jtag_tck",
            launch="jtag_tck",
        ),
    ]
    register_paths = [
        paths[0],
        _path(
            -0.4,
            "imem.row[0][3]$_DFFE_PP_",
            "imem.side_q[3]$_DFF_P_",
            launch="core_clk_div4",
        ),
        paths[5],
    ]
    periods = {"core_clk": 1.6, "core_clk_div4": 6.4, "jtag_tck": 100.0}

    report = orfs.paths_markdown(
        "grt",
        paths,
        register_paths,
        periods,
        {"data_memory.memory[0][1]$_DFFE_PP_", "imem.row[0][3]$_DFFE_PP_"},
        {"i_instr_mem_en"},
    )

    # The worst register path needs 1.6 + 0.8 ns. The -0.9 ns path between
    # quarter-rate registers has four core periods, 6.4 + 0.9 ns.
    assert orfs.path_fmax(register_paths[0], 1.6) == pytest.approx(1e3 / 2.4)
    assert orfs.path_fmax(register_paths[2], 1.6) == pytest.approx(4e3 / 7.3)
    # Skew can leave a path no delay to fit, and so no limit.
    assert orfs.path_fmax(_path(1.7, "a$_DFF_P_", "b$_DFF_P_"), 1.6) == math.inf
    assert "Core clock fmax estimate: 416.7 MHz, from the paths between" in report
    assert "| core_clk | 1.6 | 5 | 4 | -1.200 | -2.8 |" in report
    assert "| core_clk_div4 | 6.4 | 1 | 1 | -0.900 | -0.9 |" in report
    assert (
        "| core_clk_div4 | core_clk | 1 | -0.400 | 500.0 | `imem.row[0][3]$_DFFE_PP_` "
        "| `imem.side_q[3]$_DFF_P_` | reads a mocked memory |" in report
    )
    assert "| `cpu_inst.u_int_rs` | 2 | 2 | 0 | -0.800 |" in report
    assert (
        "| `cpu_inst.u_rob` | `cpu_inst.u_int_rs` | 2 | -0.800 | 31 (9) |  |" in report
    )
    assert (
        "| `ports` | `data_memory` | 1 | -1.200 | 20 (4) | from core_clk_div4; "
        "writes a mocked memory; from an input |" in report
    )
    # Blocks and families come worst first.
    assert report.index("| `data_memory` | 1 |") < report.index(
        "`cpu_inst.u_int_rs` | 2"
    )


def test_path_report_accounts_for_half_cycle_sram_reads(tmp_path: Path) -> None:
    """Falling-edge SRAM reads can limit fmax despite a full-cycle path's worse slack."""
    table = tmp_path / "6_final_register_paths.tsv"
    table.write_text(
        "capture\tlaunch\tslack\tlaunched\tarrival\trequired\tskew\tcells\t"
        "buffers\tstartpoint\tendpoint\tlaunch_edge\tcapture_edge\tendpoint_pin\n"
        "core_clk\tcore_clk\t-0.4111648799\t4.222745709\t5.428816952\t"
        "5.017652072\t0.1988385012\t19\t7\tdata_memory.u_macro\t"
        "cpu_inst.u_lq.data$_DFF_P_\t1.5515\t3.103\tcpu_inst.u_lq.data$_DFF_P_/D\n"
    )
    macro = orfs.read_paths(table)[0]
    assert macro.endpoint_pin == "cpu_inst.u_lq.data$_DFF_P_/D"
    register = _path(-0.6, "a$_DFF_P_", "b$_DFF_P_", capture_edge=3.103)
    assert orfs.core_cycles(macro, 3.103) == pytest.approx(0.5)
    assert orfs.path_fmax(macro, 3.103) == pytest.approx(
        1e3 / (3.103 + 2 * 0.4111648799)
    )
    report = orfs.paths_markdown(
        "final", [macro, register], [register, macro], {"core_clk": 3.103}, set(), set()
    )
    assert "Core clock fmax estimate: 254.8 MHz" in report
    assert "| core_clk | core_clk | 0.5 | -0.411 | 254.8 |" in report


@pytest.mark.parametrize(
    ("report", "edges"),
    [
        (
            "  1.5515000000  1.5515000000  clock core_clk (fall edge)\n"
            "  2.0000000000  3.5515000000  clock network delay (propagated)\n"
            "  3.1030000000  3.1030000000  clock core_clk (rise edge)\n",
            (1.5515, 3.103),
        ),
        (
            "  0.0000000000  0.0000000000  0.0000000000  clock core_clk (rise edge)\n"
            "  0.0000000000  1.6000000000  1.6000000000  clock core_clk (rise edge)\n",
            (0.0, 1.6),
        ),
        (
            "  9.3090000000  9.3090000000  clock core_clk (rise edge)\n"
            "  12.4120000000  12.4120000000  clock core_clk_div4 (rise edge)\n",
            (9.309, 12.412),
        ),
    ],
)
def test_clock_edge_export_reads_times_without_clock_latency(
    tmp_path: Path, report: str, edges: tuple[float, float]
) -> None:
    """The Tcl export reads edge times from ideal and propagated clock reports."""
    source = (ASIC_DIRECTORY / "critical_paths.tcl").read_text()
    procedure = source[
        source.index("proc frost_clock_edges") : source.index("proc frost_row")
    ]
    script = tmp_path / "edges.tcl"
    script.write_text(
        "namespace eval sta {\n"
        "  proc parse_report_path_options {cmd options format strict} {}\n"
        "  proc report_path_end {path_end} { return $path_end }\n"
        "}\n"
        "proc tee {quiet option name body} {\n"
        "  upvar 1 $name output\n"
        "  set output [uplevel 1 $body]\n"
        "}\n"
        + procedure
        + f"set report {{{report}}}\nputs [frost_clock_edges $report]\n"
    )
    result = subprocess.run(
        ["tclsh", str(script)], capture_output=True, text=True, check=True
    )
    assert tuple(map(float, result.stdout.split())) == pytest.approx(edges)


def test_register_search_filters_before_ranking(tmp_path: Path) -> None:
    """Keep input ports and the other SRAM clock out of each bounded search."""
    source = (ASIC_DIRECTORY / "critical_paths.tcl").read_text()
    start = source.index("proc frost_master_clock")
    procedure = source[start : source.index("set frost_out", start)]
    script = tmp_path / "search.tcl"
    script.write_text(
        procedure
        + r"""
proc get_clocks {names} {return $names}
proc get_name {name} {return $name}
proc all_registers {args} {
    if {$args eq "-clock_pins"} {return {core_clk/CK core_clk_div4/CK ram/clk0 ram/clk1}}
    set clock [lindex $args 1 0]
    return [list $clock/D ram/din0 ram/din1]
}
proc get_property {pin property} {
    switch $pin {
        ram/clk0 {return core_clk_div4_io}
        ram/clk1 {return core_clk}
        default {return [file dirname $pin]}
    }
}
proc find_timing_paths {args} {
    if {"-sort_by_slack" ni $args} {error "groups need a common ranking"}
    set edge [lindex $args [lsearch -glob $args -*_from]]
    foreach key [list $edge -to -path_group] {
        set index [lsearch -exact $args $key]
        if {$index < 0} {error "missing $key"}
        lappend query [join [lindex $args [expr {$index + 1}]] ,]
    }
    set ::row "$edge [join $query]"
    set ::launch [file dirname [lindex [split [lindex $query 0] ,] 0]]
    set ::capture [lindex [split [lindex $query 2] ,] 0]
    return {first_group second_group}
}
proc first_group {method} {
    switch $method {
        target_clk {return $::capture}
        path - start_path {return first_group}
        pin {return launch_pin}
    }
}
proc launch_pin {arg} {return 0}
proc frost_launch_clock {path} {return $::launch}
proc frost_clock_edges {path} {return {}}
proc frost_row {path edges} {return $::row}
frost_register_paths stdout
"""
    )
    rows = subprocess.check_output(["tclsh", str(script)], text=True).splitlines()
    assert rows == [
        f"-{edge}_from {launch}/CK,ram/clk{pin} "
        f"{capture}/D,ram/din0,ram/din1 {capture},{capture}_io"
        for capture in ("core_clk", "core_clk_div4")
        for launch, pin in (("core_clk", 1), ("core_clk_div4", 0))
        for edge in ("rise", "fall")
    ]


@pytest.mark.parametrize(
    ("launch_edge", "capture_edge", "cycles"),
    [(0.0, 12.412, 4), (6.206, 12.412, 2), (9.309, 12.412, 1)],
)
def test_path_fmax_accounts_for_quarter_rate_clock_edges(
    launch_edge: float, capture_edge: float, cycles: float
) -> None:
    """Clock edges retain the quarter-rate budget and the offset between clocks."""
    path = _path(
        -0.8,
        "a$_DFF_P_",
        "b$_DFF_P_",
        launch_edge=launch_edge,
        capture_edge=capture_edge,
    )
    assert orfs.core_cycles(path, 3.103) == pytest.approx(cycles)
    assert orfs.path_fmax(path, 3.103) == pytest.approx(1e3 / (3.103 + 0.8 / cycles))


def test_path_fmax_requires_clock_edges() -> None:
    """A missing or invalid edge span must not silently assume a full cycle."""
    with pytest.raises(ValueError, match="no clock edges"):
        orfs.path_fmax(_path(-0.4, "a", "b", launch_edge=None), 1.6)
    with pytest.raises(ValueError, match="positive clock edge span"):
        orfs.path_fmax(_path(-0.4, "a", "b", capture_edge=0.0), 1.6)


def test_io_clock_copies_count_as_their_masters() -> None:
    """Paths on a clock's I/O copy (asic/constraint.sdc) count as on the clock."""
    sdc = (
        "create_clock -name core_clk -period 3.1030 [get_ports {i_clk}]\n"
        "create_clock -name core_clk_div4 -period 12.4120 [get_ports {i_clk_div4}]\n"
        "create_generated_clock -name core_clk_io -source [get_ports {i_clk}] "
        "-divide_by 1 [get_pins {ddr.ar_valid_q$_DFF_P_/CK}]\n"
        "create_generated_clock -name core_clk_div4_io -source "
        "[get_ports {i_clk_div4}] -divide_by 1 "
        "[get_pins {data_memory.u_sram.gen_row[0].u_macro/clk0}]\n"
    )
    assert orfs.clock_periods(sdc) == pytest.approx(
        {
            "core_clk": 3.103,
            "core_clk_div4": 12.412,
            "core_clk_io": 3.103,
            "core_clk_div4_io": 12.412,
        }
    )
    # An input on the core clock's copy needs no note about its clock.
    path = _path(0.3, "i_ddr_axi_rvalid", "ddr.r_q$_DFF_P_", launch="core_clk_io")
    assert orfs._path_note(path, set(), {"i_ddr_axi_rvalid"}) == "from an input"
    # A path to the macro on the quarter-rate copy has four core periods.
    macro = "data_memory.u_sram.gen_row[0].u_macro"
    into_macro = _path(
        1.0,
        "imem.q$_DFF_P_",
        macro,
        launch="core_clk_div4",
        capture="core_clk_div4_io",
        capture_edge=12.412,
    )
    assert orfs.core_cycles(into_macro, 3.103) == pytest.approx(4)
    # Outputs on the copy join the core clock's endpoint tables.
    output = _path(-0.2, "ddr.w_q$_DFF_P_", "o_ddr_axi_wvalid", capture="core_clk_io")
    register = _path(0.1, "a$_DFF_P_", "b$_DFF_P_", capture_edge=3.103)
    report = orfs.paths_markdown(
        "grt",
        [output, register],
        [register],
        {"core_clk": 3.103, "core_clk_io": 3.103},
        set(),
        {"o_ddr_axi_wvalid"},
    )
    assert "| core_clk_io | 3.103 | 1 | 1 | -0.200 | -0.2 |" in report
    assert "| `ports` | 1 | 1 | 1 | -0.200 |" in report


def test_path_notes_name_the_sram_macros() -> None:
    """A path from or to an SRAM macro (asic/sram's u_macro) says so."""
    macro = "l2.data_array.u_sram.gen_macros.gen_row[3].gen_column[5].gen_macro.u_macro"
    note = orfs._path_note(_path(0.1, macro, "l2.rd_pipe[0][7]$_DFF_P_"), set(), set())
    assert note == "from an SRAM macro"
    note = orfs._path_note(
        _path(0.1, "l2.raddr$_DFF_P_", macro.replace(".", "/")), set(), set()
    )
    assert note == "to an SRAM macro"
    assert (
        orfs._path_note(_path(0.1, "u_macro_q$_DFF_P_", "a$_DFF_P_"), set(), set())
        == ""
    )


@pytest.mark.parametrize("failed_step", ["report", "merge"])
def test_failed_finish_never_supplies_a_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_step: str
) -> None:
    """Run real Make with late failures, then retry without --from."""
    _write_synthesized_build(tmp_path, "3.103", target="route")
    logs = tmp_path / orfs.FLOW_SUBDIRECTORY.format(kind="logs")
    results = tmp_path / orfs.FLOW_SUBDIRECTORY.format(kind="results")
    reports = tmp_path / orfs.FLOW_SUBDIRECTORY.format(kind="reports")
    logs.mkdir(parents=True)
    reports.mkdir(parents=True)
    # Mimic flow.sh's exit trap and def2stream writing before returning
    # errors. The second invocation must have removed both failed targets.
    makefile = tmp_path / "Makefile"
    makefile.write_text(
        f"DESIGN_CONFIG = {ASIC_DIRECTORY}/config.mk\n"
        f"WORK_HOME = {tmp_path}\n"
        "include $(DESIGN_CONFIG)\n"
        "do-finish:\n"
        f"\ttest ! -e {logs}/6_report.log && test ! -e {results}/6_1_merged.gds\n"
        f"\techo report >> {logs}/6_report.log\n"
        f"\tcp {results}/5_route.sdc {results}/6_final.sdc\n"
        f"\tcd {results} && for ext in odb def v spef; do echo data > 6_final.$$ext; done\n"
        "\ttest '$(FAIL)' != report\n"
        f"\techo 'Clock Period/ns Setup/ns Hold/ns' > {reports}/{orfs.CLOCK_REPORT}\n"
        f"\techo 'core_clk 3.103 -1 -2' >> {reports}/{orfs.CLOCK_REPORT}\n"
        "do-gds:\n"
        f"\techo merge > {results}/6_1_merged.gds\n"
        "\ttest '$(FAIL)' != merge\n"
        f"\tcp {results}/6_1_merged.gds {results}/6_final.gds\n"
    )
    failures = iter([failed_step, "none"])

    def make(command: list[str], *args: object, **kwargs: object) -> int:
        goals = command[command.index("do-finish") :]
        return subprocess.run(
            ["make", "-f", str(makefile), f"FAIL={next(failures)}", *goals], check=False
        ).returncode

    monkeypatch.setattr(orfs, "BUILD_DIRECTORY", tmp_path)
    monkeypatch.setattr(orfs, "prepare_in_frost_image", lambda *args: 0)
    monkeypatch.setattr(orfs, "run_logged", make)
    monkeypatch.setattr(orfs, "remove_container", lambda name: None)
    monkeypatch.setattr(orfs, "stopped_for_memory", lambda name: False)
    monkeypatch.setattr(orfs, "summarize", lambda **kwargs: 0)
    assert orfs.main(["run"]) != 0
    assert (logs / "6_report.log").exists()
    assert (results / "6_1_merged.gds").exists() == (failed_step == "merge")
    assert not (tmp_path / ".frost-complete-finish").exists()
    assert orfs.main(["run"]) == 0
    assert orfs.missing_output(tmp_path, "finish") is None
    clock_report = reports / orfs.CLOCK_REPORT
    for row in ("", "core_clk 3.103 -1 -", "core_clk 1.6 -1 -2"):
        clock_report.write_text(f"Clock Period/ns Setup/ns Hold/ns\n{row}\n")
        assert orfs.missing_output(tmp_path, "finish") == clock_report


def test_preparation_failure_does_not_resurrect_old_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure before Make replaces the old outcome, including on reread."""
    _write_synthesized_build(tmp_path, "3.103", target="finish")
    monkeypatch.setattr(orfs, "BUILD_DIRECTORY", tmp_path)
    monkeypatch.setattr(orfs, "prepare_in_frost_image", lambda *args: 8)
    assert orfs.main(["run", "--target", "place"]) == 8
    text = orfs.summary_markdown(tmp_path, "old elapsed")
    assert "Flow to **place** failed (status 8)" in text
    assert "Verified through **none**" in text and "old elapsed" not in text
    assert orfs.main(["paths", "--stage", "final"]) != 0
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess([], 0, "old elapsed", ""),
    )
    assert orfs.main(["summary"]) == 0
    assert not (tmp_path / "elapsed.txt").exists()


def test_saved_summary_uses_build_time_lefs(tmp_path: Path) -> None:
    """A macro removed from the checkout still has its original footprint."""
    _write_synthesized_build(tmp_path, "3.103", target="synth")
    record = orfs.Build.read(tmp_path)
    assert record
    record.sizes["sram_old"] = (12.5, 10.0)
    record.save(tmp_path)
    reports = tmp_path / orfs.FLOW_SUBDIRECTORY.format(kind="reports")
    reports.mkdir(parents=True)
    (reports / "synth_stat.txt").write_text(
        "=== design hierarchy ===\n  4 500 4 500 sram_old\n"
    )
    assert "| `sram_old` | 4 | 12.5 x 10 | 500 |" in orfs.summary_markdown(tmp_path, "")


def test_zero_exit_still_requires_completed_outputs(
    fake_docker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exit status alone cannot certify a truncated flow."""
    monkeypatch.setenv("FAKE_DOCKER_FLOW", "missing exit 0")
    assert orfs.main(["run", "--from", "grt"]) == 1
    assert "failed (status 1)" in (orfs.BUILD_DIRECTORY / "summary.md").read_text()


def test_floorplan_resume_requires_synthesis_inventory(tmp_path: Path) -> None:
    """The expected SRAMs survive floorplan retries but must exist to resume."""
    _write_synthesized_build(tmp_path, "3.103", target="floorplan")
    results = tmp_path / orfs.FLOW_SUBDIRECTORY.format(kind="results")
    inventory = results / orfs.SRAM_INVENTORY
    orfs.invalidate_from(tmp_path, orfs.STAGES.index("floorplan"))
    assert orfs.missing_output(tmp_path, "synth") is None
    inventory.write_text("")
    assert orfs.missing_output(tmp_path, "synth") == inventory
    inventory.unlink()
    assert orfs.missing_output(tmp_path, "synth") == inventory


def test_invalidation_removes_images_and_guide_at_their_own_stages(
    tmp_path: Path,
) -> None:
    """Clock tree images come from finish and the route guide from global routing."""
    _write_synthesized_build(tmp_path, "3.103", target="finish")
    reports = tmp_path / orfs.FLOW_SUBDIRECTORY.format(kind="reports")
    results = tmp_path / orfs.FLOW_SUBDIRECTORY.format(kind="results")
    images = [reports / f"cts_default_core_clk{part}.webp" for part in ("", "_layout")]
    cts = reports / "cts_metrics.rpt"
    guide = results / "route.guide"
    for path in [cts, guide, *images]:
        path.touch()
    orfs.invalidate_from(tmp_path, orfs.STAGES.index("finish"))
    assert not any(image.exists() for image in images)
    assert cts.exists() and guide.exists()
    orfs.invalidate_from(tmp_path, orfs.STAGES.index("grt"))
    assert cts.exists() and not guide.exists()


def test_summary_removes_elapsed_if_target_is_now_incomplete(fake_docker: Path) -> None:
    """Deleting a required output invalidates both copies of the elapsed times."""
    build = orfs.BUILD_DIRECTORY
    elapsed = build / "elapsed.txt"
    summary = build / "summary.md"
    assert orfs.main(["summary"]) == 0
    assert elapsed.exists() and "## Elapsed time" in summary.read_text()
    results = build / orfs.FLOW_SUBDIRECTORY.format(kind="results")
    (results / "4_cts.odb").unlink()
    assert orfs.main(["summary"]) == 0
    assert not elapsed.exists()
    text = summary.read_text()
    assert "incomplete" in text and "## Elapsed time" not in text


@pytest.mark.parametrize(
    ("relative", "completed"),
    [
        ("hw/rtl/lib/cache/coherence_l2_index.svh", 0),
        ("asic/canonicalize.tcl", 0),
        ("asic/array_exceptions.txt", 0),
        ("asic/config.mk", 0),
        ("asic/sram_power.tcl", 1),
        ("asic/check_power_grid.tcl", 1),
        ("asic/place_synchronizers.tcl", 2),
        ("asic/clock_slack.tcl", 6),
    ],
)
def test_resume_detects_input_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: str, completed: int
) -> None:
    """A content-only edit invalidates that stage and every one after it."""
    root = tmp_path / "repo"
    build = tmp_path / "build"
    for filename in (
        relative,
        "asic/canonicalize.tcl",
        "asic/array_exceptions.txt",
        "asic/config.mk",
        "asic/constraint.sdc",
        "asic/macro_placement.tcl",
        "asic/sram_power.tcl",
        "asic/check_power_grid.tcl",
        "asic/place_synchronizers.tcl",
        "asic/clock_slack.tcl",
        "tests/test_run_yosys.py",
    ):
        path = root / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("original")
    monkeypatch.setattr(orfs, "REPOSITORY_ROOT", root)
    monkeypatch.setattr(orfs, "BUILD_DIRECTORY", build)
    _write_synthesized_build(build, "3.103", target="finish")
    record = orfs.Build.read(build)
    (root / "hw/rtl/archive.svh").mkdir(parents=True)
    (root / "asic/sram/archive.sv").mkdir(parents=True)
    assert record and record.completed(build, orfs.input_fingerprints(build)) == 7
    (root / relative).write_text("edited")
    os.utime(root / relative, (1, 1))
    assert record.completed(build, orfs.input_fingerprints(build)) == completed
    if completed < 6:
        summary = build / "summary.md"
        summary.write_text("previous run")
        assert orfs.main(["run", "--from", "finish"]) == 2
        assert summary.read_text() == "previous run"
        assert orfs.main(["paths", "--stage", "final"]) != 0


@pytest.mark.parametrize("cpu", [None, 2.5])
def test_partial_synthesis_retains_clock_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cpu: float | None
) -> None:
    """Cancel after canonicalization, before the first numeric SDC exists."""
    monkeypatch.setattr(orfs, "BUILD_DIRECTORY", tmp_path)

    def prepare(image: str, log: Path) -> int:
        (tmp_path / "sources.mk").touch()
        (tmp_path / "src").mkdir()
        (tmp_path / "src/nic.v").touch()
        return 0

    def interrupt(*args: object, **kwargs: object) -> int:
        results = tmp_path / orfs.FLOW_SUBDIRECTORY.format(kind="results")
        results.mkdir(parents=True)
        (results / "1_1_yosys_canonicalize.rtlil").write_text("checkpoint")
        (results / "1_2_yosys.sdc").write_text(orfs.SDC_PATH.read_text())
        raise KeyboardInterrupt

    monkeypatch.setattr(orfs, "prepare_in_frost_image", prepare)
    monkeypatch.setattr(orfs, "run_logged", interrupt)
    monkeypatch.setattr(orfs, "remove_container", lambda name: None)
    split = ["--cpu-clock-period", "2.5"]
    assert orfs.main(["run", *(split if cpu else [])]) == 130
    monkeypatch.setattr(orfs, "prepare_in_frost_image", pytest.fail)
    assert orfs.main(["run", *([] if cpu else split)]) == 2
    assert orfs.main(["run", "--clock-period", "1.6"]) == 2
    (tmp_path / "build.json").unlink()
    assert orfs.main(["run"]) == 2


@pytest.mark.parametrize("failure", [False, True])
def test_truncated_rerun_invalidates_downstream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: bool
) -> None:
    """An old final database, routing metrics and elapsed logs cannot survive."""
    _write_synthesized_build(tmp_path, "3.103", target="finish")
    logs = tmp_path / orfs.FLOW_SUBDIRECTORY.format(kind="logs")
    logs.mkdir(parents=True)
    (logs / "5_2_route.json").write_text('{"detailedroute__route__drc_errors": 789}')
    (logs / "6_report.log").write_text("old")
    (tmp_path / "paths_final.md").touch()
    monkeypatch.setattr(orfs, "BUILD_DIRECTORY", tmp_path)

    def rerun(*args: object, **kwargs: object) -> int:
        _write_synthesized_build(
            tmp_path, "3.103", target="floorplan" if failure else "place"
        )
        (logs / "3_5_place_dp.json").write_text(
            '{"detailedplace__timing__setup__ws": 456}'
        )
        return 4 if failure else 0

    monkeypatch.setattr(orfs, "run_logged", rerun)
    monkeypatch.setattr(orfs, "remove_container", lambda name: None)
    monkeypatch.setattr(orfs, "stopped_for_memory", lambda name: False)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess([], 0, "time", ""),
    )
    assert orfs.main(["run", "--from", "place", "--target", "place"]) == (
        4 if failure else 0
    )
    assert orfs.main(["summary"]) == 0
    text = (tmp_path / "summary.md").read_text()
    assert ("failed (status 4)" in text) == failure
    assert "789" not in text and ("456" in text) != failure
    assert "The final report has not run." in text
    assert not (logs / "6_report.log").exists()
    assert not (tmp_path / "paths_final.md").exists()
    assert orfs.main(["paths", "--stage", "final"]) != 0


@pytest.mark.parametrize(
    ("period", "fifo", "limit"),
    [
        ("1", "RX", "1.2412"),
        ("1.2412", "RX", "1.2412"),
        ("31.03", "TX", "31.03"),
        ("40", "TX", "31.03"),
    ],
)
def test_fifo_clock_limits_are_strict(
    period: str, fifo: str, limit: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reject equality and the stale-word case before launching any container."""
    with pytest.raises(SystemExit) as error:
        orfs.main(["run", "--clock-period", period])
    assert error.value.code == 2
    message = capsys.readouterr().err
    assert f"{fifo} FIFO" in message and f"{limit} ns" in message


@pytest.mark.parametrize("period", ["1.2413", "31.0299"])
def test_fifo_clock_limits_apply_only_to_soc(period: str) -> None:
    """One SDC tick inside either limit is legal even with a slow separate CPU."""
    args = orfs._argument_parser().parse_args(
        ["run", "--clock-period", period, "--cpu-clock-period", "40"]
    )
    assert args.clock_period == float(period)
    assert args.cpu_clock_period == 40


def test_fifo_clock_limits_follow_the_mac_period(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner and SDC must use the same MAC clock for both FIFO directions."""
    sdc = tmp_path / "constraint.sdc"
    sdc.write_text("set mac_period 8.0\n")
    monkeypatch.setattr(orfs, "SDC_PATH", sdc)
    assert "RX FIFO" in (orfs.fifo_clock_error(1.6) or "")
    assert orfs.fifo_clock_error(32) is None
    assert "TX FIFO" in (orfs.fifo_clock_error(40) or "")


def test_resume_checks_saved_fifo_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An older unsafe characterization point cannot bypass the check via --from."""
    monkeypatch.setattr(orfs, "BUILD_DIRECTORY", tmp_path)
    _write_synthesized_build(tmp_path, "40")
    assert orfs.main(["run", "--from", "floorplan", "--target", "floorplan"]) == 2
    assert "TX FIFO" in capsys.readouterr().err


def test_liberty_limits_follow_split_clocks() -> None:
    """The SoC data RAM and CPU cache carry distinct minimum periods."""
    assert not orfs.clock_warnings(3.103, None)
    assert not orfs.clock_warnings(2.15, 2.149)
    assert "cpu_clk" in orfs.clock_warnings(3.103, 1.6)[0]
    assert "core_clk" in orfs.clock_warnings(2.149, 3.103)[0]
    path = _path(1, "a", "b", capture_edge=40)
    report = orfs.paths_markdown("cts", [path], [path], {"core_clk": 40}, set(), set())
    assert "Characterization only" in report and "TX FIFO" in report


def test_short_sweep_is_flagged_in_the_log_and_saved_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even a sweep that stops during preparation retains the SRAM warning."""
    monkeypatch.setattr(orfs, "BUILD_DIRECTORY", tmp_path)
    monkeypatch.setattr(orfs, "prepare_in_frost_image", lambda *args: 8)
    assert orfs.main(["run", "--clock-period", "1.6"]) == 8
    for text in (
        (tmp_path / "orfs.log").read_text(),
        (tmp_path / "summary.md").read_text(),
        orfs.summary_markdown(tmp_path, ""),
    ):
        assert "characterization only" in text.lower()
        assert "sram_2rw_4096x64_m8" in text and "2.15 ns" in text


def test_register_search_ranks_only_matching_clock_pins(tmp_path: Path) -> None:
    """Worse port launches cannot hide a register on the same endpoint."""
    source = (ASIC_DIRECTORY / "critical_paths.tcl").read_text()
    procedures = source[
        source.index("proc frost_master_clock") : source.index(
            "set frost_out", source.index("proc frost_register_paths")
        )
    ]
    script = tmp_path / "registers.tcl"
    script.write_text(
        procedures
        + r"""
proc all_registers {args} {
  if {$args eq "-clock_pins"} {return {copy/CK ram/clk0 ram/clk1}}
  return {shared/D}
}
proc get_property {pin property} {
  return [dict get {copy/CK core_clk_io ram/clk0 core_clk_div4_io ram/clk1 core_clk} $pin]
}
proc get_name {name} { return $name }
proc get_clocks {names} { return $names }
proc find_timing_paths {args} {
  set opt [dict create {*}$args true]
  set groups [dict get $opt -path_group]
  if {$groups ne {core_clk core_clk_io}} {return {}}
  set candidates {}
  set edge [expr {[dict exists $opt -rise_from] ? "rise" : "fall"}]
  set from [dict get $opt -${edge}_from]
  if {"core_clk_io" in $from} {
    # Ports have worse setup results, one at shared/D and 110 elsewhere.
    set candidates [lrepeat 111 port]
  }
  if {$from eq {copy/CK ram/clk1} && $edge eq "rise"} {lappend candidates copy}
  if {$from eq "ram/clk0" && $edge eq "fall"} {lappend candidates ram}
  return [lrange $candidates 0 [expr {[dict get $opt -group_path_count] - 1}]]
}
proc path_object {name arg} {
  switch $arg {
    target_clk {return core_clk}
    start_path {return start}
    path {return $name}
    default {error "unexpected method $arg"}
  }
}
interp alias {} copy {} path_object copy
interp alias {} ram {} path_object ram
proc frost_launch_clock {path} {return [get_property [expr {$path eq "copy" ? "copy/CK" : "ram/clk0"}] clocks]}
proc frost_clock_edges {path} {return {}}
proc frost_row {path edges} {return $path}
proc start {arg} {return pin}
proc pin {arg} {return 0}
frost_register_paths stdout
"""
    )
    result = subprocess.run(
        ["tclsh", str(script)], capture_output=True, text=True, check=True
    )
    assert result.stdout.splitlines() == ["copy", "ram"]
    assert result.stderr.count("No register path from") == 6


def test_path_groups_count_each_capture_pin_once() -> None:
    """A local and a bounded crossing share one pin, another pin stays distinct."""
    local = _path(-0.2, "local.q", "ram.u_macro", endpoint_pin="ram.u_macro/D0")
    crossing = _path(
        -0.8, "cpu.q", "ram.u_macro", endpoint_pin="ram.u_macro/D0", launch="cpu_clk"
    )
    other = _path(0.5, "other.q", "ram.u_macro", endpoint_pin="ram.u_macro/D1")
    report = orfs.paths_markdown(
        "cts", [local, crossing, other], [local], {"core_clk": 1.6}, set(), set()
    )
    assert "| core_clk | 1.6 | 2 | 1 | -0.800 | -0.8 |" in report
    assert "| `ram` | 2 | 1 | 1 | -0.800 |" in report
    assert "| `cpu` | `ram` | 1 | -0.800 |" in report
    assert "| `local` |" not in report


@pytest.mark.parametrize(
    ("operation", "expected"), [("divide_by", 12.412), ("multiply_by", 0.77575)]
)
def test_generated_clock_period_in_capture_table(
    operation: str, expected: float
) -> None:
    """The generated clock scales frequency and has its own period in the report."""
    constraints = (
        "create_clock -name core_clk -period 3.1030 [get_ports {i_clk}]\n"
        "create_generated_clock -name derived -source [get_ports {i_clk}] "
        f"-{operation} 4 [get_pins {{reg/CK}}]\n"
    )
    periods = orfs.clock_periods(constraints)
    assert periods["derived"] == pytest.approx(expected)
    path = _path(0.1, "a", "b", capture="derived")
    register = _path(0.2, "c", "d")
    report = orfs.paths_markdown(
        "cts", [path, register], [register], periods, set(), set()
    )
    assert f"| derived | {orfs.format_period(expected)} | 1 |" in report
    with pytest.raises(ValueError, match=operation):
        orfs.clock_periods(constraints.replace(f"-{operation} 4", f"-{operation} 0"))


@pytest.mark.parametrize("period", [None, 1.6, 3.1034, 99.9999])
def test_abc_delay_target_is_in_picoseconds(
    tmp_path: Path, period: float | None
) -> None:
    """Check the actual Make expansion that feeds ORFS's clock_period.txt."""
    (tmp_path / "sources.mk").touch()
    config = ASIC_DIRECTORY / "config.mk"
    result = subprocess.run(
        [
            "make",
            "-s",
            "-f",
            "-",
            f"WORK_HOME={tmp_path}",
            f"DESIGN_CONFIG={config}",
            *orfs.make_variables(1, period),
            "abc-target",
        ],
        input="include $(DESIGN_CONFIG)\nabc-target:\n\t@echo -D $(ABC_CLOCK_PERIOD_IN_PS)\n",
        text=True,
        capture_output=True,
        check=True,
    )
    flag, value = result.stdout.split()
    assert flag == "-D"
    assert float(value) == pytest.approx(1000 * (period or orfs.default_clock_period()))


_PDN_VIA_WARNING = (
    "[WARNING PDN-0195] Removing 5 via(s) between metal4 and metal7 at"
    " (3713.0100 um, 8268.0600 um) for VSS"
)


@pytest.mark.parametrize(
    ("log", "status", "error"),
    [
        ("[INFO PDN-0001] Inserting grid: grid\n", 0, ""),
        (f"[INFO PDN-0001] grid\n{_PDN_VIA_WARNING}\n", 1, "removed vias"),
        ("[WARNING PDN-0110] Removing 2 vias due to overlaps.\n", 1, "removed vias"),
        ("", 1, "is empty"),
        (None, 1, "No such file"),
    ],
    ids=["clean", "removed", "removed-plural", "empty", "missing"],
)
def test_check_pdn_fails_on_any_removed_via(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    log: str | None,
    status: int,
    error: str,
) -> None:
    """PDN generation carries on after dropping a via; check-pdn does not."""
    path = tmp_path / "2_4_floorplan_pdn.log"
    if log is not None:
        path.write_text(log)
    assert orfs.main(["check-pdn", str(path)]) == status
    assert error in capsys.readouterr().err


@pytest.mark.parametrize("warning", ["", _PDN_VIA_WARNING], ids=["clean", "removed"])
def test_floorplan_stage_completes_only_without_removed_vias(
    tmp_path: Path, warning: str
) -> None:
    """config.mk runs check-pdn before it records the floorplan stage."""
    (tmp_path / "sources.mk").touch()
    (tmp_path / "2_4_floorplan_pdn.log").write_text(f"[INFO PDN-0001]\n{warning}\n")
    makefile = tmp_path / "Makefile"
    makefile.write_text(
        f"DESIGN_CONFIG = {ASIC_DIRECTORY}/config.mk\n"
        f"WORK_HOME = {tmp_path}\n"
        f"LOG_DIR = {tmp_path}\n"
        f"PYTHON_EXE = {sys.executable}\n"
        "include $(DESIGN_CONFIG)\n"
        "floorplan:\n\t@true\n"
    )
    result = subprocess.run(
        ["make", "-f", str(makefile), "floorplan", "frost-complete-floorplan"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == (not warning), result.stderr
    assert (tmp_path / ".frost-complete-floorplan").exists() == (not warning)


def test_config_repairs_and_places_synchronizers(tmp_path: Path) -> None:
    """The flow repairs after global routing and runs the placement step."""
    (tmp_path / "sources.mk").touch()
    config = ASIC_DIRECTORY / "config.mk"
    values = subprocess.check_output(
        [
            "make",
            "--no-print-directory",
            "-f",
            str(config),
            "-f",
            "-",
            f"DESIGN_CONFIG={config}",
            f"DESIGN_DIR={ASIC_DIRECTORY}",
            f"WORK_HOME={tmp_path}",
            "show",
        ],
        input=(
            "show:\n\t@echo '$(POST_GLOBAL_PLACE_TCL)|$(SKIP_INCREMENTAL_REPAIR)"
            "|$(HOLD_SLACK_MARGIN)'\n"
        ),
        text=True,
        timeout=30,
    )
    hook, skip_repair, hold_margin = values.strip().split("|")
    assert Path(hook) == ASIC_DIRECTORY / "place_synchronizers.tcl"
    assert Path(hook).is_file()
    assert skip_repair == "0"
    assert float(hold_margin) > 0


def test_summary_reports_final_electrical_checks_and_ir_drop(tmp_path: Path) -> None:
    """The final slew and capacitance counts and worst IR drop are listed."""
    _write_synthesized_build(tmp_path, "3.103", target="finish")
    logs = tmp_path / orfs.FLOW_SUBDIRECTORY.format(kind="logs")
    logs.mkdir(parents=True, exist_ok=True)
    drop = "finish__design_powergrid__drop__worst__net:{}__corner:{}"
    (logs / "6_report.json").write_text(
        json.dumps(
            {
                "finish__timing__drv__max_slew": 339,
                "finish__timing__drv__max_cap": 4350,
                drop.format("VDD", "default"): 0.0876779,
                drop.format("VSS", "fast"): 0.05,
                drop.format("VSS", "default"): 0.110918,
            }
        )
    )
    summary = orfs.summary_markdown(tmp_path, "")
    assert "## Final electrical checks and IR drop" in summary
    assert "| Maximum-slew violations | 339 |" in summary
    assert "| Maximum-capacitance violations | 4,350 |" in summary
    assert "| Worst IR drop on VDD (mV) | 87.7 |" in summary
    assert "| Worst IR drop on VSS (mV) | 110.9 |" in summary

    (logs / "6_report.json").unlink()
    summary = orfs.summary_markdown(tmp_path, "")
    section = summary.split("## Final electrical checks and IR drop")[1]
    assert section.split("##")[0].strip() == "The final report has not run."


_L1D = "cpu.hart.gen_coherent_tier.hart_cache.l1d.array"
_L1I = "cpu.hart.gen_coherent_tier.hart_cache.l1i"
_HOME = "cpu.cluster_memory.gen_coherent_tier.home.array"
_NIC = "soc.gen_cached_tier.gen_nic_mac_10g.nic_mac"
_IMEM = "soc.instruction_memory"
# The SRAM macros that macro_placement.tcl expects, as (the part of the name
# that it selects them by, how many, the macro).
_SRAM_GROUPS = (
    (f"{_HOME}.gen_single.data_array", 8, "sram_1w1r_4096x64_m8"),
    (f"{_HOME}.gen_tag_ultra.tags", 4, "sram_1w1r_1024x18"),
    ("soc.data_memory", 8, "sram_2rw_4096x64_m8"),
    (f"{_L1D}.gen_data_bank[0].data_array", 16, "sram_1w1r_1024x64_m8"),
    (f"{_L1D}.gen_tag_block.gen_way[0].tags", 4, "sram_1w1r_1024x20"),
    (f"{_L1D}.gen_hit_port.gen_copy[0].tags", 4, "sram_1w1r_1024x20"),
    (f"{_L1I}.gen_data_banks.gen_bank[0].data_bank", 16, "sram_1w1r_128x64_m8"),
    (f"{_NIC}.u_cdc.u_rx_fifo.storage", 16, "sram_1w1r_512x68"),
    (f"{_NIC}.u_mac.mac_rx.g_memory_lane[0].u_packet_memory", 8, "sram_1w1r_4096x8"),
    (f"{_NIC}.u_mac.mac_tx.u_frame_memory", 1, "sram_1w1r_4096x64_m8"),
    (f"{_NIC}.u_cdc.u_tx_fifo.storage", 1, "sram_1w1r_512x68"),
    *(
        (f"{_IMEM}.u_{parity}_{bank}", 2, macro)
        for parity in ("even", "odd")
        for bank, macro in (
            ("cold", "sram_1w1r_8192x28"),
            ("frontend_hot", "sram_1w1r_8192x4"),
            ("compressed", "sram_1w1r_8192x4"),
        )
    ),
)


def _short_strap_overlaps(
    script_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[str, float, float]]:
    """Return (edge, its height in um, overlap in um) where vias would be short.

    Run script_root's asic/macro_placement.tcl on the core that OpenROAD builds
    from CORE_AREA, which is made of whole sites and rows. The pinned
    platform's grid (grid_strategy-M1-M4-M7.tcl) runs 1.4 um metal7 straps of
    alternating supplies every 15 um, the first 2 um above the core's lower
    edge. A macro grid's 2 um halo stops the metal4 straps under them about
    2.1 um from the macro, so a strap across that line meets them over only
    part of its width. By this measure the edge that lost its vias in a build
    overlapped 0.11 um, and edges that kept them 0.71 um or more.
    """
    import test_asic_macro_placement as placement

    config = (ASIC_DIRECTORY / "config.mk").read_text()
    match = re.search(r"export CORE_AREA = ([0-9. ]+)", config)
    assert match
    x0, y0, x1, y1 = (float(value) for value in match[1].split())
    x0, y0 = math.ceil(x0 / 0.19) * 0.19, math.ceil(y0 / 1.4) * 1.4
    x1 = x0 + math.floor((x1 - x0) / 0.19) * 0.19
    y1 = y0 + math.floor((y1 - y0) / 1.4) * 1.4
    root = tmp_path / "root"
    (root / "asic").mkdir(parents=True)
    (root / "asic/config.mk").write_text(
        f"export CORE_AREA = {x0:.3f} {y0:.3f} {x1:.3f} {y1:.3f}\n"
    )
    (root / "asic/sram").symlink_to(ASIC_DIRECTORY / "sram")
    (root / "asic/macro_placement.tcl").symlink_to(
        script_root / "asic/macro_placement.tcl"
    )
    monkeypatch.setattr(placement, "ROOT", root)
    inventory = [
        (f"{name}.u_sram.gen_macros.gen_row[0].gen_column[{index}].u_macro", macro)
        for name, count, macro in _SRAM_GROUPS
        for index in range(count)
    ]
    result, sizes = placement._run_placement(inventory, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    boxes = placement._placed_boxes(result, sizes)
    assert len(boxes) == len(inventory)

    first, pitch, half = round(y0 * 1000) + 2000, 15000, 700
    short = set()
    for _, bottom, _, top in boxes:
        for edge, height, cut in (
            ("top", top, top + 2100),
            ("bottom", bottom, bottom - 2100),
        ):
            below = first + (cut - first) // pitch * pitch
            for centre in (below, below + pitch):
                low, high = centre - half, centre + half
                if low < cut < high:
                    overlap = high - cut if edge == "top" else cut - low
                    if overlap < 500:
                        short.add((edge, height / 1000, overlap / 1000))
    return sorted(short)


def test_macro_edges_leave_no_short_power_strap_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A macro edge near a metal7 strap leaves room for the strap's vias."""
    assert orfs.ORFS_IMAGE.endswith(
        "@sha256:6da005d1c3447799f7401215174196c75ba9ec7e28417624d0c20225f85d594c"
    ), "ORFS_IMAGE changed: recheck the platform's metal7 straps and macro halo"
    overlaps = _short_strap_overlaps(orfs.REPOSITORY_ROOT, tmp_path, monkeypatch)
    assert overlaps == []


# Stand-ins for place_synchronizers.tcl's netlist access.
_SYNC_NETLIST_PROCS = """
proc frost_sync_candidates {} {
    set candidates {}
    foreach id [lsort -integer [array names ::name]] {
        if { [frost_sync_candidate $::name($id)] } { lappend candidates $id }
    }
    return $candidates
}
proc frost_sync_name { id } { return $::name($id) }
proc frost_sync_is_register { id } { return $::register($id) }
proc frost_sync_is_gate { id } { return [expr { !$::register($id) }] }
proc frost_sync_drivers { id } {
    set drivers {}
    foreach other [lsort -integer [array names ::sinks]] {
        if { $id in $::sinks($other) } { lappend drivers $other }
    }
    return $drivers
}
proc frost_sync_sinks { id } { return $::sinks($id) }
proc frost_sync_location { id } { return $::location($id) }
proc frost_sync_move { id location } { set ::location($id) $location }
proc frost_sync_microns { distance } { return $distance }
"""


def _run_place_synchronizers(
    netlist: list[tuple[str, bool, int, list[str]]], tmp_path: Path
) -> tuple[subprocess.CompletedProcess[str], dict[str, int]]:
    """Run frost_place_synchronizers on (name, is a register, x, sinks) rows.

    A sink is another row's name or "port". Return Tcl's result and each
    instance's final x.
    """
    ids = {name: index for index, (name, *_) in enumerate(netlist)}
    script = f"source {{{ASIC_DIRECTORY / 'place_synchronizers.tcl'}}}\n"
    script += _SYNC_NETLIST_PROCS
    for name, register, x, sinks in netlist:
        index = ids[name]
        targets = " ".join(str(ids.get(sink, sink)) for sink in sinks)
        script += (
            f"set name({index}) {{{name}}}\n"
            f"set register({index}) {int(register)}\n"
            f"set location({index}) {{{x} 0}}\n"
            f"set sinks({index}) {{{targets}}}\n"
        )
    script += "frost_place_synchronizers\n"
    script += 'foreach id [array names location] {puts "AT $id $location($id)"}\n'
    harness = tmp_path / "synchronizers.tcl"
    harness.write_text(script)
    result = subprocess.run(
        ["tclsh", str(harness)], capture_output=True, text=True, check=False
    )
    at = {
        netlist[int(ident)][0]: int(x)
        for line in result.stdout.splitlines()
        if line.startswith("AT ")
        for _, ident, x, _ in [line.split()]
    }
    return result, at


def test_place_synchronizers_moves_each_chain_to_its_last_stage(
    tmp_path: Path,
) -> None:
    """Chains move with their private gates; look-alikes and shared gates stay."""
    # Names as OpenDB spells them, with the brackets escaped.
    gray0 = r"cdc.sync.stage_q\[0\]\[0\]$_SDFF_PP0_"
    gray1 = r"cdc.sync.stage_q\[1\]\[0\]$_SDFF_PP0_"
    chain0 = r"rst.chain_q\[0\]$_DFF_PP1_"
    chain1 = r"rst.chain_q\[1\]$_DFF_PP1_"
    tie = r"rst.chain_q\[0\]$_DFF_PP1__921"
    pair1 = r"dtm.req_sync1$_SDFF_PP0_"
    pair2 = r"dtm.req_sync2$_SDFF_PP0_"
    lane1 = r"bus.ack_sync1\[3\]$_DFF_P_"
    lane2 = r"bus.ack_sync2\[3\]$_DFF_P_"
    vector0 = r"x.data_sync_q\[0\]$_DFF_P_"
    vector1 = r"x.data_sync_q\[1\]$_DFF_P_"
    data0 = r"writer.stage_q\[0\]$_DFF_P_"
    data1 = r"writer.stage_q\[1\]$_DFF_P_"
    netlist: list[tuple[str, bool, int, list[str]]] = [
        ("source", True, 1, ["encode"]),
        ("encode", False, 2, [gray0]),
        (gray0, True, 10, ["gate"]),
        ("gate", False, 20, [gray1]),
        (gray1, True, 30, ["load"]),
        ("load", False, 40, ["port"]),
        (tie, False, 50, [chain0]),
        (chain0, True, 60, [chain1]),
        ("shared", False, 70, [chain1, "load"]),
        (chain1, True, 80, ["port"]),
        (pair1, True, 90, [pair2]),
        (pair2, True, 100, ["port"]),
        (lane1, True, 110, [lane2]),
        (lane2, True, 120, ["port"]),
        (vector0, True, 130, [vector1]),
        (vector1, True, 140, ["port"]),
        (data0, True, 150, ["port"]),
        (data1, True, 160, ["port"]),
    ]
    result, at = _run_place_synchronizers(netlist, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    moved = {
        30: ["encode", gray0, "gate", gray1],
        80: [tie, chain0, chain1],
        100: [pair1, pair2],
        120: [lane1, lane2],
        140: [vector0, vector1],
    }
    expected = {name: x for name, _, x, _ in netlist}
    expected.update({name: x for x, names in moved.items() for name in names})
    assert at == expected
    assert "left writer.stage_q alone" in result.stdout
    assert (
        "moved 5 chains (10 flip-flops, 3 gates) to their last stages,"
        " from up to 20.0 um away"
    ) in result.stdout


def test_place_synchronizers_fails_without_a_chain(tmp_path: Path) -> None:
    """A netlist whose names no longer match must not pass silently."""
    netlist: list[tuple[str, bool, int, list[str]]] = [
        (r"writer.stage_q\[0\]$_DFF_P_", True, 1, ["port"]),
        (r"writer.stage_q\[1\]$_DFF_P_", True, 2, ["port"]),
    ]
    result, _ = _run_place_synchronizers(netlist, tmp_path)
    assert result.returncode != 0
    assert "found no synchroniser chain" in result.stderr


def test_debug_writer_restart_chain_is_placed(tmp_path: Path) -> None:
    """The placement hook recognizes both stages under the writer's RTL name."""
    writer = (
        orfs.REPOSITORY_ROOT / "hw/rtl/cpu_and_mem/debug/debug_slice_writer.sv"
    ).read_text(encoding="utf-8")
    (name,) = re.findall(r'\(\* ASYNC_REG = "TRUE" \*\) logic \[1:0\] (\w+);', writer)
    first = rf"writer.{name}\[0\]$_SDFF_PP1_"
    second = rf"writer.{name}\[1\]$_SDFF_PP1_"
    result, locations = _run_place_synchronizers(
        [(first, True, 10, [second]), (second, True, 30, ["port"])], tmp_path
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert locations == {first: 30, second: 30}
