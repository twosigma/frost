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


"""Check the CoreMark build options and branch profiles."""

import os
from pathlib import Path
import shlex
import shutil
import subprocess

import pytest


APP = Path(__file__).resolve().parents[1] / "sw/apps/coremark"


def _make_environment() -> dict[str, str]:
    """Use the test's Make assignments and keep the image's compiler PATH."""
    overrides = {
        "APP_TUNE_FLAGS",
        "FROST_DDR_STACK_BYTES",
        "FROST_PURECAP",
        "GNUMAKEFLAGS",
        "ITERATIONS",
        "MAKEFILES",
        "MAKEFLAGS",
        "MAKEOVERRIDES",
        "MEM_CONFIG",
        "MFLAGS",
        "OPT_LEVEL",
        "UNROLL_LOOPS",
    }
    return {
        key: value
        for key, value in os.environ.items()
        if key not in overrides and not key.startswith("COREMARK_")
    }


def _options(*variables: str) -> list[str]:
    result = subprocess.run(
        ["make", "-s", "-f", "Makefile", "-f", "-", *variables, "show-options"],
        input=(
            "show-options:\n\t@echo $(LDFLAGS) $(APP_TUNE_FLAGS) "
            "$(filter -DHAS_C99=%,$(EXTRA_CFLAGS)) '$(COREMARK_MEM_LOCATION)'\n"
        ),
        cwd=APP,
        env=_make_environment(),
        check=True,
        text=True,
        capture_output=True,
        timeout=10,
    )
    return shlex.split(result.stdout)


def test_compiler_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only profile options distinguish the two tuned builds."""
    monkeypatch.setenv("COREMARK_PLAIN", "1")
    monkeypatch.setenv("COREMARK_PGO", "0")
    monkeypatch.setenv("MAKEFLAGS", "-- COREMARK_COMPRESSED=2")
    default = _options()
    assert {"-funroll-loops", "-fbranch-probabilities", "-mtune=generic-ooo"} <= set(
        default
    )
    tuned = _options("COREMARK_PGO=0")
    profiles = {
        "-fbranch-probabilities",
        "-fprofile-correction",
        "-Wno-missing-profile",
    }
    assert profiles <= set(default)
    assert tuned == [flag for flag in default if flag not in profiles]
    plain = _options("COREMARK_PLAIN=1")
    assert (
        plain.index("-O3")
        < plain.index("-fno-strict-aliasing")
        < plain.index("-fstrict-aliasing")
    )
    assert not any(
        flag.startswith(("-funroll", "-mtune", "-fbranch", "-flto", "--param"))
        for flag in plain
    )
    for options in (tuned, plain):
        assert options[:3] == default[:3]


@pytest.mark.parametrize("plain", ["0", "1"])
def test_capability_port(plain: str) -> None:
    """Check both freestanding command lines without invoking the compiler."""
    options = _options(
        "FROST_PURECAP=1", "FROST_RVY_LLVM=/unused", f"COREMARK_PLAIN={plain}"
    )
    assert {"-mabi=l64pc128d", "-DHAS_C99=0", "-Wl,--wrap=core_list_init"} <= set(
        options
    )
    assert "-lgcc" not in options
    assert not any(
        flag.startswith(("-mtune", "-fbranch", "--param", "-fira", "-fselective"))
        for flag in options
    )
    integer = _options(f"COREMARK_PLAIN={plain}")
    assert "-DHAS_C99=0" not in integer
    assert "-Wl,--wrap=core_list_init" not in integer


def test_stack_placement(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only an explicit request moves the scalar stack to DDR."""
    monkeypatch.setenv("MEM_CONFIG", "ddr")
    monkeypatch.setenv("COREMARK_DDR_STACK", "1")
    stack = "-Wl,--defsym=__frost_ddr_stack_bytes=0x100000"
    assert stack not in _options()
    assert stack not in _options("MEM_CONFIG=ddr")
    assert stack in _options("MEM_CONFIG=ddr", "COREMARK_DDR_STACK=1")
    assert _options()[-1] == "STACK"
    assert _options("MEM_CONFIG=ddr", "COREMARK_DDR_STACK=1")[-1] == "DDR (stack)"
    translated = _options("MEM_CONFIG=ddr", "COREMARK_SV39=1")
    assert translated[-1] == "Sv39 DDR (stack)"
    assert stack in translated
    assert "-Wl,--wrap=main" in translated


@pytest.mark.parametrize(
    ("variables", "diagnostic"),
    [
        (
            ("FROST_PURECAP=1", "COREMARK_PGO=1"),
            "The GCC profile requires the integer compiler",
        ),
        (("COREMARK_PLAIN=2",), "COREMARK_PLAIN must be 0 or 1"),
        (
            ("COREMARK_PLAIN=1", "COREMARK_PGO=1"),
            "COREMARK_PLAIN=1 requires COREMARK_PGO=0",
        ),
        (("COREMARK_DDR_STACK=1",), "COREMARK_DDR_STACK=1 requires MEM_CONFIG=ddr"),
        (("COREMARK_SV39=1",), "COREMARK_DDR_STACK=1 requires MEM_CONFIG=ddr"),
        (
            ("MEM_CONFIG=ddr", "COREMARK_SV39=1", "COREMARK_DDR_STACK=0"),
            "COREMARK_SV39=1 requires the DDR stack",
        ),
    ],
)
def test_bad_options(variables: tuple[str, ...], diagnostic: str) -> None:
    """Reject incompatible layouts and compiler settings."""
    with pytest.raises(subprocess.CalledProcessError) as failure:
        _options(*variables)
    assert diagnostic in failure.value.stderr


@pytest.mark.skipif(
    not (APP / "coremark/core_main.c").is_file(), reason="needs CoreMark sources"
)
def test_release_sources() -> None:
    """Check the upstream manifest and every source it lists."""
    result = subprocess.run(
        ["make", "-s", "COREMARK_PGO=0", "check-sources"],
        cwd=APP,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(
    not (APP / "coremark/core_main.c").is_file(), reason="needs CoreMark sources"
)
@pytest.mark.parametrize("target", ["sw.elf", "linux"])
def test_refused_profile(tmp_path: Path, target: str) -> None:
    """GCC warns but returns success for a mismatched gcda version."""
    app = tmp_path / "sw/apps/coremark"
    for src in (APP, APP.parents[1] / "common", APP.parents[1] / "lib"):
        shutil.copytree(
            src,
            tmp_path / src.relative_to(APP.parents[2]),
            ignore=shutil.ignore_patterns(
                ".git", "*.elf", ".frost-*", "build", "sw.txt", "sw_ddr.*"
            ),
        )
    with (app / "sw.elf-core_state.gcda").open("r+b") as profile:
        profile.seek(4)
        profile.write(b"BAD!")
    result = subprocess.run(
        ["make", "-s", target],
        cwd=app,
        env=_make_environment(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode != 0
    assert "core_state.gcda" in result.stderr and "version" in result.stderr
    assert "CoreMark profile rejected" in result.stderr
    assert not (app / "sw.elf").exists()
    assert not (app / "coremark-linux.elf").exists()
