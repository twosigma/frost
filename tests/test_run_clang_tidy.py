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

"""Unit tests for the clang-tidy pre-commit wrapper."""

import importlib.util
import shlex
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "run-clang-tidy.py"
REPO_ROOT = SCRIPT_PATH.parent.parent


def _load_wrapper() -> ModuleType:
    """Load the hyphenated wrapper filename as a Python module."""
    spec = importlib.util.spec_from_file_location("frost_run_clang_tidy", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load {SCRIPT_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wrapper = _load_wrapper()


@pytest.mark.parametrize(
    "app",
    ("pa_width", "pa_vm_fetch", "pa_dma", "pa_nic_mmio", "pa_nic_packet"),
)
def test_pa_app_tidy_capacity_defaults_and_overrides(
    app: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PA program builds expose one capacity define to both CI lint and tests."""
    source = (
        f"sw/apps/{app}_test/{'pa_width_test.c' if app == 'pa_width' else 'main.c'}"
    )
    monkeypatch.delenv("EXTRA_CFLAGS", raising=False)
    monkeypatch.delenv("FROST_DDR_CAPACITY_LOG2_BYTES", raising=False)
    flags, _ = wrapper.extract_flags_for_file(source, REPO_ROOT, "", "")
    assert flags.count("-DFROST_DDR_CAPACITY_LOG2_BYTES=30") == 1

    monkeypatch.setenv("EXTRA_CFLAGS", "-DFROST_DDR_CAPACITY_LOG2_BYTES=37")
    flags, _ = wrapper.extract_flags_for_file(source, REPO_ROOT, "", "")
    assert flags.count("-DFROST_DDR_CAPACITY_LOG2_BYTES=37") == 1
    assert "-DFROST_DDR_CAPACITY_LOG2_BYTES=30" not in flags


@pytest.mark.parametrize("app", ("dma_torture", "hello_world", "coremark"))
def test_board_capacity_reaches_application_cflags(
    app: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Board capacity survives an application's own EXTRA_CFLAGS assignment."""
    monkeypatch.setenv("FROST_DDR_CAPACITY_LOG2_BYTES", "30")
    monkeypatch.delenv("EXTRA_CFLAGS", raising=False)
    source = f"sw/apps/{app}/main.c"
    flags, _ = wrapper.extract_flags_for_file(source, REPO_ROOT, "", "")
    assert flags.count("-DFROST_DDR_CAPACITY_LOG2_BYTES=30") == 1


def test_board_capacity_rejects_conflicting_cflags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A software override cannot disable the board's DDR boundary check."""
    monkeypatch.setenv("FROST_DDR_CAPACITY_LOG2_BYTES", "30")
    monkeypatch.setenv("EXTRA_CFLAGS", "-DFROST_DDR_CAPACITY_LOG2_BYTES=36")
    with pytest.raises(RuntimeError, match="conflicts"):
        wrapper.extract_flags_for_file("sw/apps/dma_torture/main.c", REPO_ROOT, "", "")


@pytest.mark.parametrize("capacity", (2 << 20, 4 << 20))
def test_l2_capacity_reaches_probe_geometry(
    capacity: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compile the actual probe layout at both board capacities within 64 MiB."""
    monkeypatch.setenv("FROST_L2_CACHE_BYTES", str(capacity))
    monkeypatch.delenv("EXTRA_CFLAGS", raising=False)
    flags, _ = wrapper.extract_flags_for_file(
        "sw/apps/lq_stale_slot_probe/main.c", REPO_ROOT, "", ""
    )
    capacity_flags = [
        flag
        for flag in shlex.split(flags)
        if flag.startswith("-DFROST_L2_CACHE_BYTES=")
    ]
    assert capacity_flags == [f"-DFROST_L2_CACHE_BYTES={capacity}u"]
    source = f"""
#include "sw/apps/lq_stale_slot_probe/main.c"
_Static_assert(L2_ALIAS == {capacity}ul, "probe must use the selected capacity");
_Static_assert(L2_ALIAS_PASSES * (2ul << 20) / L2_WAY_BYTES >= 7,
               "alias passes must evict all original tree-PLRU lines");
_Static_assert(POOL_BASE + STALE_ITERS * 4096ul + L2_ALIAS_PASSES * L2_ALIAS <= MARK_BASE,
               "pool aliases must not overlap markers");
_Static_assert(MARK_BASE + L2_ALIAS_PASSES * L2_ALIAS + STALE_ITERS * 64ul <= OUT_BASE,
               "marker aliases must not overlap results");
_Static_assert(OUT_BASE + STALE_ITERS * 128ul <= 0x84000000ul,
               "results must fit in the DDR simulation model");
"""
    result = subprocess.run(
        [
            "riscv64-linux-gcc",
            "-fsyntax-only",
            "-x",
            "c",
            f"-I{REPO_ROOT}",
            f"-I{REPO_ROOT / 'sw/lib/include'}",
            *capacity_flags,
            "-",
        ],
        input=source,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _write_common_mk(root_dir: Path) -> None:
    """Write a minimal common.mk with the assignment forms used by FROST."""
    common_dir = root_dir / "sw" / "common"
    common_dir.mkdir(parents=True)
    (common_dir / "common.mk").write_text(
        """\
MABI ?= lp64d
OPT_LEVEL ?= -O3
RISCV_FLAGS = -march=rv64imafdc -mabi=$(MABI) $(OPT_LEVEL)
FPGA_CPU_CLK_FREQ ?= 300000000
CFLAGS = $(RISCV_FLAGS) -I. $(addprefix -I,$(INCLUDE_DIR)) -DFPGA_CPU_CLK_FREQ=$(FPGA_CPU_CLK_FREQ)
"""
    )


def test_extract_flags_uses_make_expansion(tmp_path: Path) -> None:
    """Resolve conditional assignments and nested Make variables."""
    _write_common_mk(tmp_path)

    flags, clock = wrapper.extract_flags_from_common_mk(tmp_path)

    assert flags == "-march=rv64imafdc -mabi=lp64d -O3"
    assert clock == "300000000"


def test_extract_flags_honors_environment_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preserve Make's environment override behavior for question assignments."""
    _write_common_mk(tmp_path)
    monkeypatch.setenv("MABI", "lp64f")
    monkeypatch.setenv("FPGA_CPU_CLK_FREQ", "125000000")

    flags, clock = wrapper.extract_flags_from_common_mk(tmp_path)

    assert "-mabi=lp64f" in flags
    assert clock == "125000000"


def test_extract_flags_reports_make_errors(tmp_path: Path) -> None:
    """Surface Make evaluation failures instead of returning invalid flags."""
    common_dir = tmp_path / "sw" / "common"
    common_dir.mkdir(parents=True)
    (common_dir / "common.mk").write_text("$(error broken configuration)\n")

    with pytest.raises(RuntimeError, match="broken configuration"):
        wrapper.extract_flags_from_common_mk(tmp_path)


def test_extract_flags_for_file_uses_app_makefile(tmp_path: Path) -> None:
    """Use app ABI and include overrides, resolving paths from the app directory."""
    _write_common_mk(tmp_path)
    app_dir = tmp_path / "sw" / "apps" / "demo"
    app_dir.mkdir(parents=True)
    (app_dir / "Makefile").write_text(
        """\
MABI := lp64f
INCLUDE_DIR := include
include ../../common/common.mk
"""
    )
    default_flags, default_clock = wrapper.extract_flags_from_common_mk(tmp_path)

    flags, clock = wrapper.extract_flags_for_file(
        "sw/apps/demo/main.c",
        tmp_path,
        default_flags,
        default_clock,
    )

    assert "-mabi=lp64f" in flags
    assert f"-I{app_dir}" in flags
    assert f"-I{app_dir / 'include'}" in flags
    assert clock == "300000000"


def test_fefuzz_tidy_from_a_clean_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Lint the selected seed without creating generated files in the app."""
    app = Path("sw/apps/fefuzz")
    dest = tmp_path / app
    dest.mkdir(parents=True)
    (tmp_path / ".clang-tidy").symlink_to(REPO_ROOT / ".clang-tidy")
    for name in ("common", "lib"):
        (tmp_path / "sw" / name).symlink_to(REPO_ROOT / "sw" / name)
    for name in ("Makefile", "fe_gen.py", "main.c"):
        (dest / name).write_bytes((REPO_ROOT / app / name).read_bytes())
    source = dest / "main.c"
    with source.open("a") as out:
        out.write('\n_Static_assert(FE_SEED == 4, "wrong fuzzer seed");\n')
    monkeypatch.setenv("FE_SEED", "4")
    monkeypatch.delenv("FE_TARGET", raising=False)
    monkeypatch.setattr(wrapper, "get_root_dir", lambda: tmp_path)
    monkeypatch.setattr(wrapper.sys, "argv", [str(SCRIPT_PATH), str(source)])

    assert wrapper.main() == 0
    assert not (dest / "fe_expect.h").exists()
    assert not (dest / "fe_gen.S").exists()

    monkeypatch.setenv("FE_TARGET", "1")
    assert wrapper.main() == 1
    assert "no program within budget" in capsys.readouterr().err


def test_extract_flags_for_shared_code_uses_the_building_app(tmp_path: Path) -> None:
    """Shared vector-test code has no Makefile; it takes vec_smoke's flags."""
    _write_common_mk(tmp_path)
    app_dir = tmp_path / "sw" / "apps" / "vec_smoke"
    app_dir.mkdir(parents=True)
    (app_dir / "Makefile").write_text(
        """\
MABI := lp64f
INCLUDE_DIR := ../vec_common
include ../../common/common.mk
"""
    )
    (tmp_path / "sw" / "apps" / "vec_common").mkdir()
    default_flags, default_clock = wrapper.extract_flags_from_common_mk(tmp_path)

    flags, _ = wrapper.extract_flags_for_file(
        "sw/apps/vec_common/vec_test.h", tmp_path, default_flags, default_clock
    )

    assert "-mabi=lp64f" in flags
    assert f"-I{tmp_path / 'sw' / 'apps' / 'vec_common'}" in flags


def test_run_clang_tidy_builds_resolved_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pass resolved ABI, clock, and application include flags to clang-tidy."""
    commands: list[list[str]] = []

    def fake_run(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        """Record a successful clang-tidy invocation."""
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(wrapper.subprocess, "run", fake_run)

    passed = wrapper.run_clang_tidy(
        "sw/apps/demo/main.c",
        Path("/repo"),
        "-march=rv64imafdc -mabi=lp64d -O3 -I/repo/sw/lib/include",
        "300000000",
    )

    assert passed
    assert commands == [
        [
            "clang-tidy",
            "--quiet",
            "--warnings-as-errors=clang-diagnostic-*",
            "sw/apps/demo/main.c",
            "--",
            "--target=riscv64-unknown-linux-musl",
            "-DFPGA_CPU_CLK_FREQ=300000000",
            "-march=rv64imafdc",
            "-mabi=lp64d",
            "-O3",
            "-I/repo/sw/lib/include",
        ]
    ]


def test_run_clang_tidy_prints_and_returns_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Expose clang-tidy diagnostics and report a failed file."""

    def fake_run(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        """Return representative diagnostics from a failed invocation."""
        return subprocess.CompletedProcess(
            command,
            7,
            "warning: suspicious code\n",
            "error: invalid source\n",
        )

    monkeypatch.setattr(wrapper.subprocess, "run", fake_run)

    passed = wrapper.run_clang_tidy("sw/lib/src/string.c", Path("/repo"), "", "1")

    assert not passed
    captured = capsys.readouterr()
    assert "clang-tidy failed for sw/lib/src/string.c (exit 7)" in captured.err
    assert "warning: suspicious code" in captured.err
    assert "error: invalid source" in captured.err


def test_run_clang_tidy_summarizes_non_blocking_findings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Report a file's advisory finding count without printing the findings or failing."""

    def fake_run(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        """Return a successful run containing two advisory diagnostics."""
        return subprocess.CompletedProcess(
            command,
            0,
            "demo.c:2:3: warning: first [readability-demo]\n"
            "demo.c:4:5: warning: second [bugprone-demo]\n"
            "2 warnings generated.\n",
            "",
        )

    monkeypatch.delenv("FROST_CLANG_TIDY_SHOW_ADVISORIES", raising=False)
    monkeypatch.setattr(wrapper.subprocess, "run", fake_run)

    assert wrapper.run_clang_tidy("demo.c", Path("/repo"), "", "1")
    captured = capsys.readouterr()
    assert "demo.c has 2 non-blocking finding(s)" in captured.err
    assert "first [readability-demo]" not in captured.err


def test_main_checks_every_file_and_propagates_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Return nonzero after any file fails without hiding later diagnostics."""
    checked_files: list[str] = []

    def fake_extract_flags(_: Path) -> tuple[str, str]:
        """Return a valid evaluated configuration."""
        return "-mabi=lp64d", "300000000"

    def fake_extract_file_flags(
        _file_path: str,
        _root_dir: Path,
        default_flags: str,
        default_clock: str,
    ) -> tuple[str, str]:
        """Return the default configuration for every synthetic file."""
        return default_flags, default_clock

    def fake_run_clang_tidy(
        file_path: str,
        _root_dir: Path,
        _riscv_flags: str,
        _fpga_clk_freq: str,
    ) -> bool:
        """Fail the first file and pass the second."""
        checked_files.append(file_path)
        return file_path.endswith("second.c")

    monkeypatch.setattr(wrapper, "extract_flags_from_common_mk", fake_extract_flags)
    monkeypatch.setattr(wrapper, "extract_flags_for_file", fake_extract_file_flags)
    monkeypatch.setattr(wrapper, "get_riscv_sysroot", lambda _root_dir: "/sysroot")
    monkeypatch.setattr(wrapper, "run_clang_tidy", fake_run_clang_tidy)
    monkeypatch.setattr(wrapper.sys, "argv", [str(SCRIPT_PATH), "first.c", "second.c"])

    assert wrapper.main() == 1
    assert checked_files == ["first.c", "second.c"]
