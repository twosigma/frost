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

"""Tests for scripts/frost.py, which runs workflows in the pinned Docker image."""

import json
import os
import stat
from collections.abc import Callable, Iterator, Sequence
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

import pytest

import scripts.frost as frost
from scripts.frost import (
    CommandOutcome,
    build_image_probe_command,
    build_docker_command,
    cache_diagnostics,
    default_cache_directory,
    dockerfile_version_pins,
    forwarded_environment_names,
    image_fingerprint_problems,
    image_runtime_problems,
    prepare_cache_directory,
    run_captured_command,
    run_doctor,
    run_fast_checks,
    scan_root_owned_paths,
    sha256_file,
    submodule_diagnostic,
    tool_version_problems,
    validate_image_reference,
    workflow_command,
)


def test_cocotb_workflow_always_cleans_before_running() -> None:
    """The cocotb shortcut runs ``make clean`` before the cocotb runner."""
    command = workflow_command("cocotb", ["hello_world", "--random-seed=7"])

    assert command[:4] == [
        "bash",
        "-c",
        'cd tests && make clean && exec ./test_run_cocotb.py "$@"',
        "frost-cocotb",
    ]
    assert command[4:] == ["hello_world", "--random-seed=7"]


@pytest.mark.parametrize("option", ("--list-tests", "--help", "-h"))
def test_cocotb_listing_and_help_leave_the_checkout_alone(
    option: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Standalone information requests need neither cleanup nor submodules."""
    monkeypatch.setattr(
        os, "environ", {"HOME": str(tmp_path), "FROST_SKIP_SUBMODULE_INIT": "0"}
    )
    commands: list[list[str]] = []

    def capture(command: Sequence[str]) -> int:
        commands.append(list(command))
        return 0

    monkeypatch.setattr(frost, "run_streaming_command", capture)

    assert frost.main(["cocotb", option]) == 0
    (command,) = commands
    assert command[-3:] == ["python3", "tests/test_run_cocotb.py", option]
    assert "FROST_SKIP_SUBMODULE_INIT=1" in command
    assert "FROST_SKIP_SUBMODULE_INIT" not in command


def test_native_workflow_builds_make_invocation() -> None:
    """The native shortcut maps app, memory tier, and thread count to Make."""
    assert workflow_command("native", ["hello_world"]) == [
        "make",
        "-C",
        "hw/sim/native",
        "run",
        "APP=hello_world",
        "MEM_CONFIG=bram",
        "THREADS=1",
    ]
    assert workflow_command(
        "native",
        ["coremark", "--mem-config", "ddr", "--threads", "4", "--max-cycles", "500000"],
    ) == [
        "make",
        "-C",
        "hw/sim/native",
        "run",
        "APP=coremark",
        "MEM_CONFIG=ddr",
        "THREADS=4",
        "MAX_CYCLES=500000",
    ]


@pytest.mark.parametrize(
    "bad_args",
    (
        [],
        ["../outside"],
        ["hello_world", "--mem-config", "sram"],
        ["hello_world", "--threads", "0"],
        ["hello_world", "--unknown"],
    ),
)
def test_native_workflow_rejects_invalid_arguments(bad_args: list[str]) -> None:
    """Invalid native workflow options fail before launching a container."""
    with pytest.raises(ValueError, match="invalid native workflow arguments"):
        workflow_command("native", bad_args)


def test_pytest_workflow_always_cleans_before_running() -> None:
    """The pytest shortcut must clean before entering the cocotb runner."""
    command = workflow_command("pytest", ["-m", "cocotb and cocotb_unit"])

    assert "make clean" in command[2]
    assert command[4:] == ["-m", "cocotb and cocotb_unit"]


def test_lint_defaults_to_every_tracked_file() -> None:
    """Lint should match the CI gate unless the caller supplies other args."""
    assert workflow_command("lint", []) == ["pre-commit", "run", "--all-files"]
    assert workflow_command("lint", ["ruff", "--all-files"]) == [
        "pre-commit",
        "run",
        "ruff",
        "--all-files",
    ]


def test_run_requires_a_command() -> None:
    """An empty arbitrary-command invocation should fail clearly."""
    with pytest.raises(ValueError, match="requires a command"):
        workflow_command("run", [])


@pytest.mark.parametrize("returncode", (1, 125))
def test_docker_launch_failure_points_to_doctor(
    returncode: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Docker launch errors leave a setup hint and preserve the exit status."""
    monkeypatch.setattr(
        frost.subprocess,
        "run",
        lambda _command, **_kwargs: SimpleNamespace(returncode=returncode),
    )

    assert frost.run_streaming_command(["docker", "run", "frost"]) == returncode
    assert ("./scripts/frost.py doctor" in capsys.readouterr().err) == (
        returncode == 125
    )


def test_environment_forwarding_is_scoped_and_deterministic() -> None:
    """Only allowlisted names are forwarded, sorted; PATH and AWS keys are not."""
    environment = {
        "FROST_COCOTB_MEM_CONFIG": "ddr",
        "COCOTB_RANDOM_SEED": "7",
        "DDR_MODEL_LATENCY": "80",
        "PYTEST_ADDOPTS": "-q",
        "WAVES": "1",
        "PATH": "/host/bin",
        "AWS_SECRET_ACCESS_KEY": "do-not-forward",
        "FROST_VERILATOR_ASSERT": "0",
        "FROST_RANDOM_START_VERILATOR_SEED": "17",
        "FROST_RANDOM_START_SEED": "",
        "FROST_RANDOM_START": "1",
    }

    assert forwarded_environment_names(environment) == [
        "COCOTB_RANDOM_SEED",
        "DDR_MODEL_LATENCY",
        "FROST_COCOTB_MEM_CONFIG",
        "FROST_RANDOM_START",
        "FROST_RANDOM_START_SEED",
        "FROST_RANDOM_START_VERILATOR_SEED",
        "FROST_VERILATOR_ASSERT",
        "PYTEST_ADDOPTS",
        "WAVES",
    ]


@pytest.mark.parametrize(
    ("value", "forwarded"),
    (
        ("", True),
        ("/workspace/downloads/rvy-llvm/install", True),
        ("/home/someone/rvy-llvm/install", False),
        ("/workspace-copy/rvy-llvm/install", False),
    ),
)
def test_a_host_rvy_compiler_path_is_not_forwarded(value: str, forwarded: bool) -> None:
    """The image has its own compiler, so a directory of the host stays behind."""
    names = forwarded_environment_names({"FROST_RVY_LLVM": value, "FROST_PURECAP": "1"})

    assert ("FROST_RVY_LLVM" in names) is forwarded
    assert "FROST_PURECAP" in names


@pytest.mark.parametrize(
    "simulation",
    (
        {},
        {"FROST_RVY": "0"},
        {"FROST_RVY": "1", "FROST_PURECAP": "0"},
        {"FROST_PURECAP": "1"},
        {"FROST_VERILATOR_EXTRA_ARGS": "-DFROST_RVY=1 -DFROST_RVY_HYBRID=1"},
    ),
)
def test_simulator_environment_is_scoped_to_the_shortcut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulation: dict[str, str]
) -> None:
    """Forward simulation settings by name and leave defaults to the runner."""
    native = {
        "ASSERTIONS": "0",
        "SAVABLE": "1",
        "PORTABLE": "1",
        "STATIC_RUNTIME": "1",
        "CXX_OPT_FAST": "-O2 -g",
        "CXX_OPT_SLOW": "-O1",
        "CXX_OPT_GLOBAL": "-O2",
        "NATIVE_LDFLAGS": "-L/example -lm",
        "VERILATOR_NUMA_STRATEGY": "default",
    }
    cocotb = {
        "OPT_FAST": "-O2 -g",
        "OPT_SLOW": "",
        "OPT_GLOBAL": "-O1",
        "VERILATOR_NUMA_STRATEGY": "default",
    }
    common = {
        **simulation,
        "FROST_RANDOM_START_SEED": "example",
        "FROST_REUSE_TOOLS_ID": "image-test",
        "FROST_YOSYS_GENERIC_TIMEOUT_SEC": "900",
    }
    monkeypatch.setattr(
        os,
        "environ",
        {
            **native,
            **cocotb,
            **common,
            "HOME": str(tmp_path),
            "OPT_OTHER": "ignored",
            "CXX_OPT_OTHER": "ignored",
            "VERILATOR_ROOT": "/host",
            "RUNTIME_DDR": "1",
            "SIM_TIMER_SPEEDUP": "3",
        },
    )
    commands: list[list[str]] = []

    def capture(command: Sequence[str]) -> int:
        commands.append(list(command))
        return 0

    monkeypatch.setattr(frost, "run_streaming_command", capture)
    for argv, settings in (
        (["native", "hello_world"], native),
        (["cocotb", "hello_world"], cocotb),
        (["pytest"], cocotb),
        (["formal"], {}),
        (["synthesis"], {}),
        (["run", "pytest", "tests/test_run_formal.py"], {}),
        (["lint"], {}),
        (["shell"], {}),
    ):
        assert frost.main(argv) == 0
        env = [value for flag, value in pairwise(commands.pop()) if flag == "--env"]
        assert env[2:] == sorted(common | settings), argv


def test_a_workflow_reports_an_unforwarded_rvy_compiler_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A run says that it leaves the host's RVY compiler behind."""
    monkeypatch.setattr(
        os, "environ", {"HOME": str(tmp_path), "FROST_RVY_LLVM": "/home/x/rvy"}
    )
    commands: list[list[str]] = []

    def capture(command: Sequence[str]) -> int:
        commands.append(list(command))
        return 0

    monkeypatch.setattr(frost, "run_streaming_command", capture)

    assert frost.main(["run", "true"]) == 0
    assert "FROST_RVY_LLVM" not in commands.pop()
    assert "FROST_RVY_LLVM=/home/x/rvy is not forwarded" in capsys.readouterr().err


def test_cocotb_workflow_forwards_app_compiler_flags() -> None:
    """The app build sees host EXTRA_CFLAGS in the container."""
    workflow = workflow_command("cocotb", ["vec_device_shield_test_v256"])
    command = build_docker_command(
        workflow,
        repository_root=Path("/work/frost"),
        image="frost:test",
        uid=1234,
        gid=5678,
        environment={"EXTRA_CFLAGS": "-DVDS_LONG_DIVIDES=7"},
    )

    assert command[command.index("EXTRA_CFLAGS") - 1] == "--env"
    assert command[-len(workflow) :] == workflow


def test_docker_command_runs_as_host_user_and_mounts_checkout() -> None:
    """Runs use the host UID/GID and local image, and mount the cache and checkout."""
    command = build_docker_command(
        ["python3", "tests/test_run_formal.py", "--list-targets"],
        repository_root=Path("/work/frost"),
        image="frost:test",
        uid=1234,
        gid=5678,
        environment={"FROST_FORMAL_JOBS": "2", "PATH": "/bin"},
        cache_directory=Path("/tmp/frost-cache"),
    )

    assert command[:5] == ["docker", "run", "--rm", "--init", "--pull=never"]
    assert ["--user", "1234:5678"] == command[5:7]
    assert "HOME=/tmp/frost-home-1234" in command
    assert "npm_config_cache=/tmp/frost-home-1234/.cache/npm" in command
    assert ["--env", "FROST_FORMAL_JOBS"] == command[11:13]
    assert [
        "--volume",
        "/tmp/frost-cache:/tmp/frost-home-1234/.cache",
    ] == command[13:15]
    assert ["--volume", "/work/frost:/workspace"] == command[15:17]
    assert command[-4:] == [
        "frost:test",
        "python3",
        "tests/test_run_formal.py",
        "--list-targets",
    ]


@pytest.mark.parametrize(
    "image", ("", "-frost", "frost latest", "frost\nlatest", "x;echo${IFS}oops")
)
def test_image_reference_rejects_option_like_or_ambiguous_values(image: str) -> None:
    """An image name must not inject Docker options or split arguments."""
    with pytest.raises(ValueError, match="invalid Docker image reference"):
        validate_image_reference(image)

    validate_image_reference("registry.example/frost:dev")


def test_image_probe_is_networkless_read_only_and_checkout_free() -> None:
    """Doctor must inspect an image without exposing or changing the checkout."""
    command = build_image_probe_command("frost:test", uid=1234, gid=5678)

    assert command[:4] == ["docker", "run", "--rm", "--pull=never"]
    assert command[command.index("--network") : command.index("--network") + 2] == [
        "--network",
        "none",
    ]
    assert "--read-only" in command
    assert ["--cpus", "1"] == command[
        command.index("--cpus") : command.index("--cpus") + 2
    ]
    assert ["--memory", "512m"] == command[
        command.index("--memory") : command.index("--memory") + 2
    ]
    assert ["--cap-drop", "ALL"] == command[
        command.index("--cap-drop") : command.index("--cap-drop") + 2
    ]
    assert ["--security-opt", "no-new-privileges"] == command[
        command.index("--security-opt") : command.index("--security-opt") + 2
    ]
    assert "--volume" not in command
    assert not any("/workspace" in argument for argument in command)
    assert command[-3:-1] == ["frost:test", "-c"]


def test_timed_out_probe_container_is_force_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe that times out has its container force-removed."""
    commands: list[list[str]] = []

    def fake_run(command: Sequence[str], **_kwargs: object) -> SimpleNamespace:
        commands.append(list(command))
        if list(command[:2]) == ["docker", "run"]:
            raise frost.subprocess.TimeoutExpired(command, 30)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(frost.subprocess, "run", fake_run)

    outcome = run_captured_command(
        ["docker", "run", "--name", "frost-doctor-test", "image"]
    )

    assert outcome.returncode == 124
    assert commands[-1] == ["docker", "rm", "--force", "frost-doctor-test"]


def test_image_helpers_validate_fingerprints_versions_and_runtime(
    tmp_path: Path,
) -> None:
    """The image inventory is checked against the checkout and Dockerfile pins."""
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        "\n".join(
            (
                "ARG VERILATOR_VERSION=5.054",
                "ARG YOSYS_VERSION=0.69",
                "ARG SBY_VERSION=0.69",
                "ARG Z3_VERSION=5.1.0",
                "ARG BOOLECTOR_VERSION=3.2.4",
                "ARG LLVM_VERSION=23.1.1",
                "ARG RVY_LLVM_VERSION=0fe2e9c432335ff4f98ce92d5e92cc083d1becd0",
                "ARG PYTHON_VERSION=3.14.7",
                "ARG GCC_VERSION=16.2.0",
                "ARG CMAKE_VERSION=4.4.3",
                "ARG MESON_VERSION=1.12.0",
                "ARG NINJA_VERSION=1.13.2",
                "ARG QEMU_VERSION=11.1.1",
                "ARG NODE_VERSION=26.9.0",
                "ARG NPM_VERSION=12.0.2",
                "ARG PIP_VERSION=26.2.1",
                "ARG SETUPTOOLS_VERSION=84.0.0",
                "ARG WHEEL_VERSION=0.48.0",
                "ARG OPENOCD_VERSION=0.12.0",
                "ARG VERIBLE_VERSION=0.0-4294-gc1d8f5e8",
                "ARG COCOTB_VERSION=2.1.0",
                "ARG PYTEST_VERSION=9.1.1",
                "ARG PYTEST_COV_VERSION=7.1.0",
                "ARG PRE_COMMIT_VERSION=4.6.2",
                "ARG CLICK_VERSION=8.5.0",
                "ARG BOOTLIN_RISCV64_MUSL_VERSION=2026.08-1",
            )
        )
        + "\n"
    )
    sail_input = tmp_path / "scripts" / "prepare_sail.py"
    sail_input.parent.mkdir()
    sail_input.write_text("# Sail build input\n")
    entrypoint = tmp_path / "docker_entrypoint.py"
    entrypoint.write_text("#!/usr/bin/env python3\n")
    pins = dockerfile_version_pins(dockerfile)
    tools = {
        tool: {"version": pins[argument]}
        for tool, argument in frost.TOOL_VERSION_ARGUMENTS.items()
    }
    probe: dict[str, object] = {
        "architecture": "x86_64",
        "python": "3.14.7",
        "entrypoint_mode": 0o755,
        "fingerprints": {
            "Dockerfile": sha256_file(dockerfile),
            "docker_entrypoint.py": sha256_file(entrypoint),
            "scripts/prepare_sail.py": sha256_file(sail_input),
        },
        "tools": tools,
    }

    assert image_fingerprint_problems(tmp_path, probe) == []
    assert tool_version_problems(probe, pins) == []
    assert image_runtime_problems(probe) == []
    # The RVY compiler is pinned by commit, which its version line names.
    commit = pins["RVY_LLVM_VERSION"]
    tools["rvy_clang"] = {
        "version": f"clang version 20.0.0git (https://example.com/llvm.git {commit})"
    }
    assert tool_version_problems(probe, pins) == []
    tools["rvy_clang"] = {"error": "FROST_RVY_LLVM is not set"}
    assert tool_version_problems(probe, pins) == [
        "rvy_clang is unavailable (FROST_RVY_LLVM is not set)"
    ]
    tools["rvy_clang"] = {"version": commit}
    tools["ninja"] = {"version": "1.13.2.git.kitware.jobserver-pipe-1"}
    assert tool_version_problems(probe, pins) == []
    tools["ninja"] = {"version": "1.13.20.git.kitware.jobserver-pipe-1"}
    assert tool_version_problems(probe, pins) == ["ninja expected 1.13.2, got 1.13.20"]
    tools["ninja"] = {"version": pins["NINJA_VERSION"]}

    probe["fingerprints"] = {"Dockerfile": "stale"}
    assert image_fingerprint_problems(tmp_path, probe) == [
        "embedded Dockerfile differs from the checkout",
        "image does not embed docker_entrypoint.py",
        "image does not embed scripts/prepare_sail.py",
    ]
    tools["yosys"] = {"version": "Yosys 0.64"}
    assert tool_version_problems(probe, pins) == ["yosys expected 0.69, got Yosys 0.64"]
    tools["yosys"] = {"version": "Yosys 0.690"}
    tools["pytest"] = {"version": "9.1.10"}
    assert tool_version_problems(probe, pins) == [
        "yosys expected 0.69, got Yosys 0.690",
        "pytest expected 9.1.1, got 9.1.10",
    ]
    probe.update(architecture="aarch64", python="3.11.9", entrypoint_mode=0o700)
    assert len(image_runtime_problems(probe)) == 3


@pytest.mark.parametrize(
    ("prefix", "status", "details"),
    (
        (
            "-",
            "FAIL",
            ("uninitialized: deps/example", "git submodule update --init --recursive"),
        ),
        ("+", "WARN", ("different commit",)),
        ("U", "FAIL", ("conflicted: deps/example", "Resolve the submodule conflicts")),
    ),
)
def test_submodule_diagnostic_distinguishes_missing_and_drifted_checkouts(
    tmp_path: Path, prefix: str, status: str, details: tuple[str, ...]
) -> None:
    """Uninitialized or conflicted submodules fail, and drift warns."""
    (tmp_path / ".gitmodules").write_text('[submodule "dependency"]\n')
    commands: list[list[str]] = []

    def runner(command: Sequence[str]) -> CommandOutcome:
        commands.append(list(command))
        return CommandOutcome(0, f"{prefix}0123456 deps/example\n")

    diagnostic = submodule_diagnostic(tmp_path, runner)

    assert diagnostic.status == status
    for detail in details:
        assert detail in diagnostic.detail
    assert commands == [
        ["git", "-C", str(tmp_path), "submodule", "status", "--recursive"]
    ]


def test_root_ownership_scan_prunes_git_and_hardware(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The ownership walk must never descend into Git metadata or ``hw``."""
    for excluded in (tmp_path / ".git", tmp_path / "hw"):
        excluded.mkdir()
        (excluded / "never-inspect").write_text("ignored")
    (tmp_path / "ordinary").mkdir()

    def guarded_lstat(path: Path) -> object:
        if (tmp_path / "hw") == path or (tmp_path / "hw") in path.parents:
            pytest.fail("ownership scan inspected hw/")
        if (tmp_path / ".git") == path or (tmp_path / ".git") in path.parents:
            pytest.fail("ownership scan inspected .git/")
        return SimpleNamespace(st_uid=1234)

    monkeypatch.setattr(Path, "lstat", guarded_lstat)

    scan = scan_root_owned_paths(tmp_path, uid=1234)

    assert scan.count == 0
    assert scan.errors == ()


def test_root_ownership_scan_reports_traversal_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An unreadable subtree must not be silently reported as ownership-clean."""

    def failed_walk(
        _root: Path, *, onerror: Callable[[OSError], None], **_kwargs: object
    ) -> Iterator[tuple[str, list[str], list[str]]]:
        onerror(PermissionError(13, "permission denied", str(tmp_path / "blocked")))
        return iter(())

    monkeypatch.setattr(frost.os, "walk", failed_walk)

    scan = scan_root_owned_paths(tmp_path, uid=1234)

    assert scan.count == 0
    assert "permission denied" in scan.errors[0]


def test_missing_and_private_cache_diagnostics_do_not_mutate(tmp_path: Path) -> None:
    """Doctor reports cache state but neither creates nor repairs it."""
    cache = tmp_path / "cache"

    missing = cache_diagnostics(cache, os.getuid())
    assert missing[0].status == "PASS"
    assert not cache.exists()

    cache.mkdir(mode=0o700)
    private = cache_diagnostics(cache, os.getuid())
    assert private[0].status == "PASS"
    assert stat.S_IMODE(cache.stat().st_mode) == 0o700


def test_missing_cache_fails_when_parent_is_not_writable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Doctor must catch a cache root that workflows cannot populate."""
    monkeypatch.setattr(frost.os, "access", lambda _path, _mode: False)

    diagnostic = cache_diagnostics(tmp_path / "missing" / "cache", os.getuid())[0]

    assert diagnostic.status == "FAIL"
    assert "not a writable directory" in diagnostic.detail


def test_cache_path_defaults_and_preparation_are_secure(tmp_path: Path) -> None:
    """The cache honors XDG and is created with private permissions."""
    assert default_cache_directory({"XDG_CACHE_HOME": str(tmp_path / "xdg")}) == (
        tmp_path / "xdg" / "frost" / "container"
    )
    assert default_cache_directory({"HOME": str(tmp_path / "home")}) == (
        tmp_path / "home" / ".cache" / "frost" / "container"
    )

    cache = tmp_path / "created" / "container"
    prepare_cache_directory(cache, os.getuid())
    assert stat.S_IMODE(cache.stat().st_mode) == 0o700


def test_cache_symlinks_are_rejected(tmp_path: Path) -> None:
    """A cache mount may not redirect Docker writes through a symlink."""
    target = tmp_path / "target"
    target.mkdir()
    cache = tmp_path / "cache"
    cache.symlink_to(target, target_is_directory=True)

    assert cache_diagnostics(cache, os.getuid())[0].status == "FAIL"
    with pytest.raises(OSError, match="symbolic link"):
        prepare_cache_directory(cache, os.getuid())


def test_cache_entry_inspection_errors_are_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Doctor fails a cache that has an entry it cannot inspect."""
    cache = tmp_path / "cache"
    cache.mkdir(mode=0o700)
    blocked = cache / "blocked"
    blocked.write_text("data")
    original_lstat = Path.lstat

    def selective_lstat(path: Path) -> os.stat_result:
        if path == blocked:
            raise PermissionError("blocked for test")
        return original_lstat(path)

    monkeypatch.setattr(Path, "lstat", selective_lstat)

    diagnostic = cache_diagnostics(cache, os.getuid())[0]

    assert diagnostic.status == "FAIL"
    assert "blocked for test" in diagnostic.detail


def test_doctor_gates_docker_checks_and_remains_read_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A missing Docker CLI skips the Docker checks; local checks still run."""
    home = tmp_path / "home"
    cache = home / ".cache" / "frost" / "container"

    def unexpected_runner(command: Sequence[str]) -> CommandOutcome:
        pytest.fail(f"unexpected command: {command}")

    status = run_doctor(
        repository_root=tmp_path,
        image="frost",
        uid=0,
        gid=0,
        environment={"HOME": str(home)},
        command_runner=unexpected_runner,
        docker_finder=lambda _name: None,
    )

    output = capsys.readouterr().out
    assert status == 1
    assert "[FAIL] Docker CLI" in output
    assert "[SKIP] Docker daemon" in output
    assert "[SKIP] Docker image" in output
    assert "[SKIP] Image probe" in output
    assert "[PASS] Submodules" in output
    assert not cache.exists()


@pytest.mark.parametrize(
    ("docker_error", "action"),
    (
        ("daemon unavailable", "Start Docker or check the selected Docker context"),
        (
            "dial unix /var/run/docker.sock: connect: permission denied\n"
            "errors pretty printing info",
            "Select a Docker context your account can use",
        ),
    ),
)
def test_doctor_does_not_inspect_an_image_when_daemon_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], docker_error: str, action: str
) -> None:
    """Image commands are gated on a healthy Docker daemon."""
    commands: list[list[str]] = []
    outcomes = iter(
        (
            CommandOutcome(0, "Docker version 28"),
            CommandOutcome(1, stderr=docker_error),
        )
    )

    def runner(command: Sequence[str]) -> CommandOutcome:
        commands.append(list(command))
        return next(outcomes)

    assert (
        run_doctor(
            repository_root=tmp_path,
            image="frost",
            uid=0,
            gid=0,
            environment={"HOME": str(tmp_path)},
            command_runner=runner,
            docker_finder=lambda _name: "/usr/bin/docker",
        )
        == 1
    )
    assert commands == [
        ["docker", "--version"],
        ["docker", "info", "--format", "{{.ServerVersion}}"],
    ]
    output = capsys.readouterr().out
    assert docker_error.splitlines()[0] in output
    assert action in output


def test_doctor_marks_probe_dependents_skipped_for_invalid_inventory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A malformed image inventory fails the probe and marks dependents SKIP."""
    outcomes = iter(
        (
            CommandOutcome(0, "Docker version 28"),
            CommandOutcome(0, "28.3.3"),
            CommandOutcome(0, "sha256:1234"),
            CommandOutcome(0, "not-json"),
        )
    )

    status = run_doctor(
        repository_root=tmp_path,
        image="frost",
        uid=0,
        gid=0,
        environment={"HOME": str(tmp_path)},
        command_runner=lambda _command: next(outcomes),
        docker_finder=lambda _name: "/usr/bin/docker",
    )

    output = capsys.readouterr().out
    assert status == 1
    assert "[FAIL] Image probe" in output
    assert "[SKIP] Image runtime" in output
    assert "[SKIP] Image freshness" in output
    assert "[SKIP] Pinned tools" in output


def test_doctor_successfully_aggregates_a_valid_image_inventory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A fully compatible image and healthy checkout produce a zero status."""
    versions = {
        "VERILATOR_VERSION": "5.054",
        "YOSYS_VERSION": "0.69",
        "SBY_VERSION": "0.69",
        "Z3_VERSION": "5.1.0",
        "BOOLECTOR_VERSION": "3.2.4",
        "LLVM_VERSION": "23.1.1",
        "RVY_LLVM_VERSION": "0fe2e9c432335ff4f98ce92d5e92cc083d1becd0",
        "PYTHON_VERSION": "3.14.7",
        "GCC_VERSION": "16.2.0",
        "CMAKE_VERSION": "4.4.3",
        "MESON_VERSION": "1.12.0",
        "NINJA_VERSION": "1.13.2",
        "QEMU_VERSION": "11.1.1",
        "NODE_VERSION": "26.9.0",
        "NPM_VERSION": "12.0.2",
        "PIP_VERSION": "26.2.1",
        "SETUPTOOLS_VERSION": "84.0.0",
        "WHEEL_VERSION": "0.48.0",
        "OPENOCD_VERSION": "0.12.0",
        "VERIBLE_VERSION": "0.0-4294-gc1d8f5e8",
        "COCOTB_VERSION": "2.1.0",
        "PYTEST_VERSION": "9.1.1",
        "PYTEST_COV_VERSION": "7.1.0",
        "PRE_COMMIT_VERSION": "4.6.2",
        "CLICK_VERSION": "8.5.0",
        "BOOTLIN_RISCV64_MUSL_VERSION": "2026.08-1",
    }
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        "".join(f"ARG {name}={version}\n" for name, version in versions.items())
    )
    sail_input = tmp_path / "scripts" / "prepare_sail.py"
    sail_input.parent.mkdir()
    sail_input.write_text("# Sail build input\n")
    entrypoint = tmp_path / "docker_entrypoint.py"
    entrypoint.write_text("#!/usr/bin/env python3\n")
    tools = {
        tool: {"version": versions[argument]}
        for tool, argument in frost.TOOL_VERSION_ARGUMENTS.items()
    }
    probe = json.dumps(
        {
            "architecture": "x86_64",
            "python": "3.14.7",
            "entrypoint_mode": 0o755,
            "fingerprints": {
                "Dockerfile": sha256_file(dockerfile),
                "docker_entrypoint.py": sha256_file(entrypoint),
                "scripts/prepare_sail.py": sha256_file(sail_input),
            },
            "tools": tools,
        }
    )
    outcomes = iter(
        (
            CommandOutcome(0, "Docker version 28"),
            CommandOutcome(0, "28.3.3"),
            CommandOutcome(0, "sha256:1234"),
            CommandOutcome(0, probe),
        )
    )

    status = run_doctor(
        repository_root=tmp_path,
        image="frost",
        uid=os.getuid(),
        gid=os.getgid(),
        environment={"HOME": str(tmp_path)},
        command_runner=lambda _command: next(outcomes),
        docker_finder=lambda _name: "/usr/bin/docker",
    )

    output = capsys.readouterr().out
    assert status == 0
    assert "[PASS] Image probe" in output
    assert "[PASS] Image runtime" in output
    assert "[PASS] Image freshness" in output
    assert "[PASS] Pinned tools" in output
    assert "0 failed" in output


def test_fast_checks_run_exact_lanes_keep_going_and_report_first_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Run both lanes in order, time each, and return the first failure status."""
    commands: list[list[str]] = []
    statuses = iter((3, 4))
    clock = iter((10.0, 11.25, 20.0, 22.5))

    def runner(command: Sequence[str]) -> int:
        commands.append(list(command))
        return next(statuses)

    status = run_fast_checks(
        repository_root=tmp_path,
        image="frost",
        uid=1234,
        gid=5678,
        environment={
            "PYTEST_ADDOPTS": "-q",
            "FROST_SKIP_SUBMODULE_INIT": "0",
            "ASSERTIONS": "0",
            "OPT_FAST": "-O1",
        },
        cache_directory=tmp_path / "cache",
        fail_fast=False,
        command_runner=runner,
        clock=lambda: next(clock),
    )

    assert status == 3
    assert len(commands) == 2
    assert [command[command.index("frost") + 1 :] for command in commands] == [
        ["pre-commit", "run", "--all-files"],
        [
            "pytest",
            "tests",
            "fpga/ooc/tests",
            "-m",
            "not cocotb and not synthesis and not formal and not slow",
            "-v",
        ],
    ]
    for command in commands:
        assert "PYTEST_ADDOPTS" not in command
        assert "ASSERTIONS" not in command
        assert "OPT_FAST" not in command
        assert "FROST_SKIP_SUBMODULE_INIT=1" in command
        assert "FROST_SKIP_SUBMODULE_INIT" not in command
    output = capsys.readouterr().out
    assert "1.25s" in output
    assert "2.50s" in output
    assert output.index("Lint") < output.index("Fast Python Tests")


def test_fast_checks_fail_fast_skips_the_second_lane(tmp_path: Path) -> None:
    """Fail-fast mode stops after the first ordinary failure."""
    commands: list[list[str]] = []

    def runner(command: Sequence[str]) -> int:
        commands.append(list(command))
        return 7

    times = iter((1.0, 1.5))
    status = run_fast_checks(
        repository_root=tmp_path,
        image="frost",
        uid=1234,
        gid=5678,
        environment={},
        cache_directory=tmp_path / "cache",
        fail_fast=True,
        command_runner=runner,
        clock=lambda: next(times),
    )

    assert status == 7
    assert len(commands) == 1


def test_fast_checks_return_success_when_both_lanes_pass(tmp_path: Path) -> None:
    """The aggregate command succeeds only after both fast lanes pass."""
    commands: list[list[str]] = []

    def runner(command: Sequence[str]) -> int:
        commands.append(list(command))
        return 0

    times = iter((1.0, 1.1, 2.0, 2.2))
    status = run_fast_checks(
        repository_root=tmp_path,
        image="frost",
        uid=1234,
        gid=5678,
        environment={},
        cache_directory=tmp_path / "cache",
        fail_fast=False,
        command_runner=runner,
        clock=lambda: next(times),
    )

    assert status == 0
    assert len(commands) == 2


def test_fast_checks_stop_after_docker_infrastructure_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A Docker launch failure (status 125) stops the run even without fail-fast."""
    commands: list[list[str]] = []

    def runner(command: Sequence[str]) -> int:
        commands.append(list(command))
        return 125

    times = iter((1.0, 1.5))
    status = run_fast_checks(
        repository_root=tmp_path,
        image="frost",
        uid=1234,
        gid=5678,
        environment={},
        cache_directory=tmp_path / "cache",
        fail_fast=False,
        command_runner=runner,
        clock=lambda: next(times),
    )

    assert status == 125
    assert len(commands) == 1
    assert "SKIP" in capsys.readouterr().out
