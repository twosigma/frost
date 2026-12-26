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


"""CoreMark build, report and regression checks without a serial device."""

import hashlib
import importlib
from pathlib import Path
import shutil

import pytest

from fpga.coremark_console import parse_linux_coremark_report
from test_coremark_sweep import report

REPO_ROOT = Path(__file__).resolve().parents[1]
hw = importlib.import_module("fpga.hw_regression")


def _posix(seed: str = "performance") -> str:
    uart = report(seed, ticks=10000, iterations=13200)
    body = uart.split("\n", 1)[1].split("Total 64-bit ticks", 1)[0]
    return body.replace(
        "Iterations :",
        "Total time (secs): 10.000000\nIterations/Sec : 1320.000000\nIterations :",
    ).replace("STACK", "DDR (stack)")


@pytest.mark.parametrize("seed", ["performance", "validation"])
def test_linux_uses_milliseconds_and_checks_the_full_report(seed: str) -> None:
    """Reject mismatched seeds, bogus scores and short or corrupt measurements."""
    good = _posix(seed)
    measurement = parse_linux_coremark_report(good, seed)
    assert measurement.ticks == 10000 and measurement.clock_hz == 1000
    assert measurement.iterations == 13200
    for bad in (
        _posix("performance" if seed == "validation" else "validation"),
        good.replace("10000", "9999"),
        good.replace("1320.000000", "1350.000000"),
        good.replace("10.000000", "11.000000"),
        good.replace("0x" + measurement.crcs[2], "0xdead"),
        good.replace("Correct operation validated.", ""),
        good + "ERROR!\n",
        good + good,
    ):
        with pytest.raises(ValueError):
            parse_linux_coremark_report(bad, seed)


@pytest.mark.parametrize("mode", ["pgo", "tuned", "o3", "o3-rvc"])
def test_static_linux_install(tmp_path: Path, mode: str) -> None:
    """Check a real cross build and the copy in a temporary Debian root."""
    if not (REPO_ROOT / "sw/apps/coremark/coremark/core_main.c").is_file():
        pytest.skip("CoreMark submodule is not checked out")
    if not shutil.which("riscv64-linux-gcc"):
        pytest.skip("needs the pinned cross compiler")
    target = tmp_path / "usr/local/bin"
    target.mkdir(parents=True)
    binary = hw.install_linux_coremark(REPO_ROOT, tmp_path, "riscv64-linux-", mode)
    installed = target / binary.name
    assert installed.stat().st_mode & 0o111
    assert binary.sha256 == hashlib.sha256(installed.read_bytes()).hexdigest()
    assert binary.flags.encode() in installed.read_bytes()
    assert "-static" in binary.flags and "-mabi=lp64d" in binary.flags
    assert ("-fbranch-probabilities" in binary.flags) == (mode == "pgo")
    assert ("-flto" in binary.flags) == (mode == "tuned")
    assert ("-funroll-loops" in binary.flags) == (not mode.startswith("o3"))
    assert "-mcmodel=medany" in binary.flags
    assert ("-march=rv64imafdc_" in binary.flags) == (mode == "o3-rvc")
    if mode.startswith("o3"):
        expected = hw.coremark_build_options("o3")
        expected["COREMARK_COMPRESSED"] = "1" if mode == "o3-rvc" else "0"
        assert hw.coremark_build_options(mode) == expected


def test_bad_linux_elf_does_not_replace_installed_program(
    tmp_path: Path,
) -> None:
    """Reject a vector library in CoreMark before replacing the working copy."""
    target = tmp_path / "usr/local/bin"
    target.mkdir(parents=True)
    program = target / "frost_coremark_pgo"
    program.write_bytes(b"working")
    built = tmp_path / program.name
    built.write_bytes(b"wrong library")
    readelf = tmp_path / "bad-readelf"
    readelf.write_text("#!/bin/sh\necho 'Tag_RISCV_arch: \"rv64i2p1_v1p0\"'\n")
    readelf.chmod(0o755)
    with pytest.raises(hw.LinuxEnvironmentError, match="Tag_RISCV_arch"):
        hw._install_root_binary(str(tmp_path / "bad-"), built, target)
    assert program.read_bytes() == b"working"
