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

from dataclasses import replace
import errno
import hashlib
import importlib
import json
import os
import re
import shlex
from types import SimpleNamespace
from typing import Any
from pathlib import Path
import shutil

import pytest

from fpga import coremark_docs, coremark_results as cm
from sw.apps.coremark_report import CRCS
from fpga.coremark_console import (
    parse_bare_coremark_report,
    parse_linux_coremark_report,
)
from test_coremark_sweep import report

REPO_ROOT = Path(__file__).resolve().parents[1]
hw = importlib.import_module("fpga.hw_regression")
HZ = hw.board_clock_freq("vcu118", {})[0]
IMAGE_DIGEST = "a" * 64


def _posix(
    seed: str = "performance", iterations: int = 13200, ticks: int = 10000
) -> str:
    uart = report(seed, ticks=ticks, iterations=iterations)
    body = uart.split("\n", 1)[1].split("Total 64-bit ticks", 1)[0]
    seconds = ticks / 1000
    return body.replace(
        "Iterations :",
        f"Total time (secs): {seconds:.6f}\nIterations/Sec : {iterations / seconds:.6f}\nIterations :",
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
        re.sub(r"(?m)^\[0\]crclist[^\n]*\n", "", good),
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
    assert binary.compiler_target.startswith("riscv64")
    assert {"-DMULTITHREAD=1", "-DMEM_METHOD=MEM_STACK", "-I./coremark/posix"} <= set(
        shlex.split(binary.port_flags)
    )
    assert "-static" in binary.flags and "-mabi=lp64d" in binary.flags
    assert ("-fbranch-probabilities" in binary.flags) == (mode == "pgo")
    assert "-flto" not in binary.flags
    assert ("-mtune=generic-ooo" in binary.flags) == (not mode.startswith("o3"))
    assert ("-funroll-loops" in binary.flags) == (not mode.startswith("o3"))
    assert "-mcmodel=medany" in binary.flags
    assert ("-march=rv64imafdc_" in binary.flags) == (mode == "o3-rvc")
    if mode.startswith("o3"):
        assert binary.flags.split()[1:] == [
            "-mabi=lp64d",
            "-mcmodel=medany",
            "-static",
            "-O3",
            "-fstrict-aliasing",
        ]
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


def _flags(mode: str) -> str:
    rvc = "c" if mode == "o3-rvc" else ""
    tuning = (
        "-funroll-loops --param max-inline-insns-auto=200 -fira-algorithm=CB "
        "-fselective-scheduling -mtune=generic-ooo"
    )
    return (
        f"-march=rv64imafd{rvc}_zicsr_zbc_zbkc_zifencei "
        "-mabi=lp64d -mcmodel=medany -static -O3 "
        + {
            "pgo": f"{tuning} -fbranch-probabilities",
            "tuned": tuning,
            "o3": "-fno-strict-aliasing -fstrict-aliasing",
            "o3-rvc": "-fno-strict-aliasing -fstrict-aliasing",
        }[mode]
    )


def _bare_report(mode: str, seed: str, *, ticks: int = 2000000000) -> str:
    return report(seed, ticks=ticks, iterations=20000, clock_hz=HZ).replace(
        "-O3", _flags(mode)
    )


def _reference(board: str = "x3", *, linux_system: str = "debian") -> cm.Record:
    result = cm.Record(
        "d" * 40,
        board,
        board == "x3",
        HZ / 1e6,
        cm.ddr_clock_mhz(board),
        linux_system=linux_system,
    )
    for variant in cm.VARIANTS:
        place, mode = variant.split("-", 1)
        for seed in CRCS:
            if place == "linux":
                parsed = parse_linux_coremark_report(
                    _posix(seed, 20000).replace("-O3", _flags(mode)), seed
                )
                parsed = replace(
                    parsed, compiler=f"{parsed.compiler} (riscv64-linux-musl)"
                )
                images = {"elf": "e" * 64}
            else:
                parsed = parse_bare_coremark_report(_bare_report(mode, seed), seed)
                images = {"sw.txt": "b" * 64}
                if place != "bram":
                    images["sw_ddr.txt"] = "c" * 64
            result.add(variant, parsed, images, "-DMEM_METHOD=MEM_STACK")
    result.complete = True
    return result


@pytest.mark.parametrize("variant", cm.VARIANTS)
def test_individual_baselines(variant: str) -> None:
    """Drops in either data set fail, including BRAM at another clock."""
    baseline = _reference()
    current = replace(baseline, measurements=[])
    for sample in baseline.measurements:
        if sample.variant != variant:
            continue
        slower = replace(sample, coremark_per_mhz=sample.coremark_per_mhz * 0.98)
        # Only the selected variant and data set have a high enough floor
        # to catch this drop. A lookup in any other row would pass.
        isolated = replace(
            baseline,
            measurements=[
                m if m == sample else replace(m, coremark_per_mhz=0.01)
                for m in baseline.measurements
            ],
        )
        assert not current.compare(slower, isolated, 1)[0]
        assert current.compare(slower, baseline, 2)[0]
        assert not current.compare(replace(sample, final_crc="dddd"), baseline, 1)[0]
        for delta in (-1, 1):
            rounded = replace(current, cpu_mhz=(HZ + delta) / 1e6)
            assert not rounded.compare(slower, baseline, 1)[0]
        _, note = current.compare(
            replace(sample, compiler="other", sha256={"elf": "a" * 64}), baseline, 1
        )
        assert "program differs from the baseline" in note
        assert "compiler differs from the baseline" in note
        other_clock = replace(current, cpu_mhz=125.0)
        ok, note = other_clock.compare(slower, baseline, 1)
        assert ok == (not variant.startswith("bram-"))
        if ok:
            assert "no baseline" in note
        assert replace(current, board="vcu118").compare(slower, baseline, 1)[0]


def test_record_requires_valid_evidence(tmp_path: Path) -> None:
    """Reject duplicated data, score edits and inconsistent compiler settings."""
    full = _reference()
    path = full.write(tmp_path / "scores.json", success=True)
    assert cm.Record.read(path) == full
    for bad in (
        "duplicate",
        "clock",
        "score",
        "compiler",
        "mixed",
        "rvc",
        "crc",
        "final_crc",
        "duration",
        "flags",
        "aliasing",
        "tuning",
        "hash",
    ):
        data = json.loads(path.read_text())
        row = data["measurements"][0]
        if bad == "duplicate":
            data["measurements"][-1] = row
        elif bad == "clock":
            data["cpu_mhz"] *= 2
        elif bad == "score":
            row["coremark_per_mhz"] *= 1.2
        elif bad == "compiler":
            row["compiler"] = "other compiler"
        elif bad == "mixed":
            for item in data["measurements"]:
                if item["variant"].startswith("linux-"):
                    item["compiler"] = "GCC16.2.0 (riscv64-linux-musl)"
        elif bad == "rvc":
            for item in data["measurements"]:
                if item["variant"] == "linux-o3-rvc":
                    item["flags"] = _flags("o3")
        elif bad == "crc":
            row["crcs"][0] = "0000"
        elif bad == "final_crc":
            row["final_crc"] = "beef"
        elif bad == "duration":
            row["seconds"] = 9.9
        elif bad == "flags":
            row["flags"] = _flags("o3")
        elif bad == "aliasing":
            row["flags"] += " -fno-strict-aliasing"
        elif bad == "tuning":
            for sample in data["measurements"]:
                if sample["variant"] == "ddr-tuned":
                    sample["flags"] += " -fno-crossjumping"
        else:
            row["sha256"] = {}
        fake = tmp_path / "invalid.json"
        fake.write_text(json.dumps(data))
        with pytest.raises(ValueError):
            cm.Record.read(fake)
    for success in (False, True):
        run = _reference()
        if success:
            run.measurements.pop()
        partial = run.write(path, success=success)
        assert partial == tmp_path / "scores.partial.json"
        assert (
            (path.stat().st_mode & 0o777) == (partial.stat().st_mode & 0o777) == 0o644
        )
        assert cm.Record.read(path) == full
        with pytest.raises(ValueError):
            cm.Record.read(partial)


@pytest.fixture(autouse=True)
def _design_without_rvy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the tool for the design without RVY, whose rated clocks scores use."""
    monkeypatch.setattr(hw, "DEFAULT_RVY", False)
    hw._linux_console_scanner.reset()
    # main() exports these for the loader it runs; put them back afterwards.
    for name in ("FROST_LINUX_RVY_HYBRID", hw.CPU_CLK_ENV):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Feed the CLI checked build stamps, UART reports and Debian logins."""
    state = SimpleNamespace(
        events=[],
        bad="",
        path=tmp_path / "result.json",
        ticks_by_run={},
        wrong_program_at=None,
        same_checkout=False,
        baseline_record=None,
    )
    root = SimpleNamespace(dtb=None, export=tmp_path)
    state.now = 0.0
    monkeypatch.setattr(hw, "time", SimpleNamespace(monotonic=lambda: state.now))
    monkeypatch.setenv(hw.CPU_CLK_ENV, str(HZ))
    monkeypatch.setenv("ITERATIONS", "20000")
    monkeypatch.setattr(hw, "serial_holders", lambda *a: [])
    monkeypatch.setattr(
        hw.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout="f" * 40)
    )
    monkeypatch.setattr(
        hw, "configure_serial", lambda *a: os.open(os.devnull, os.O_RDWR)
    )
    monkeypatch.setattr(hw, "source_driver_version", lambda *a: "1.0")
    monkeypatch.setattr(hw, "linux_root_from_env", lambda: root)
    monkeypatch.setattr(hw, "build_linux_firmware", lambda _repo: None)
    monkeypatch.setattr(hw, "linux_root_preflight", lambda *a: [])
    monkeypatch.setattr(hw, "linux_loader_env", lambda *a: {})
    monkeypatch.setattr(hw, "resolve_cross_compile", lambda *a: "cross-")
    monkeypatch.setattr(hw, "resolve_isa_vlenb", lambda *a, **kw: 0)
    monkeypatch.setattr(
        hw, "linux_stage", lambda *a, **kw: SimpleNamespace(app="linux_boot")
    )
    app = tmp_path / "sw/apps/coremark"
    app.mkdir(parents=True)

    def result(name: str, ok: bool = True, note: str = "") -> dict[str, Any]:
        return dict(stage=name, status="PASS" if ok else "FAIL", elapsed=1.0, note=note)

    def loader(
        repo: Path,
        fd: int,
        board: str,
        stage: Any,
        timeout: float,
        extra: list[str],
        target: str,
        env: dict[str, str],
    ) -> dict[str, Any]:
        if stage.app == "linux_boot":
            state.events.append("boot")
            return result(stage.app, state.bad != "boot")
        if stage.app != "coremark":
            return result(stage.app)
        place = (
            "sv39"
            if env["COREMARK_SV39"] == "1"
            else "ddr"
            if "--ddr" in extra
            else "bram"
        )
        mode = (
            "o3"
            if env["COREMARK_PLAIN"] == "1"
            else "pgo"
            if env["COREMARK_PGO"] == "1"
            else "tuned"
        )
        seed = env["COREMARK_SEED_SET"]
        event = f"{place}-{mode}-{seed}"
        state.events.append(event)
        run_number = state.events.count(event)
        assert env["MEM_CONFIG"] == ("bram" if place == "bram" else "ddr")
        assert env["COREMARK_DDR_STACK"] == str(int(place != "bram"))
        assert ("--ddr" in extra) == (place != "bram")
        program = (
            b"wrong" if (event, run_number) == state.wrong_program_at else b"program"
        )
        (app / "sw.txt").write_bytes(program)
        (app / "sw_ddr.txt").write_bytes(b"ddr")
        link = "-T link.ld -lgcc"
        if place != "bram":
            link += " -Wl,--defsym=__frost_ddr_stack_bytes=0x100000"
        if place == "sv39" and state.bad != "stamp":
            link += " -Wl,--wrap=main"
        assert env["COREMARK_COMPRESSED"] == "0" and env["ITERATIONS"] == "20000"
        location = {"bram": "STACK", "ddr": "DDR (stack)", "sv39": "Sv39 DDR (stack)"}[
            place
        ]
        flags = shlex.join(
            [
                f'-DCOMPILER_FLAGS="{_flags(mode)}"',
                '-DCOMPILER_VERSION="GCC 15.3.0"',
                f"-DFPGA_CPU_CLK_FREQ={HZ}",
                "-DITERATIONS=20000",
                f"-D{seed.upper()}_RUN=1",
                "-DMEM_METHOD=MEM_STACK",
                f'-DMEM_LOCATION="{location}"',
                *(["-DCOREMARK_SV39"] if place == "sv39" else []),
            ]
        )
        (app / ".frost-build-config.bin").write_text(
            f"MEM_CONFIG={env['MEM_CONFIG']}|CFLAGS={flags}|LDFLAGS={link}"
        )
        if state.bad == "swap-" + place:
            location = "STACK" if place == "ddr" else "DDR (stack)"
        ticks = 2100000000 if event == state.bad else 2000000000
        if event in state.ticks_by_run:
            ticks = state.ticks_by_run[event][run_number - 1]
        uart = _bare_report(mode, seed, ticks=ticks).replace("STACK", location)
        return {
            **result(stage.app, *stage.judge(uart)),
            "coremark_seconds": 5.0 if state.bad == "clock" else 10.0,
        }

    def install(repo: Path, export: Path, cross: str, mode: str) -> Any:
        if state.bad == "build-" + mode:
            raise hw.LinuxEnvironmentError("cannot build")
        return hw.LinuxCoreMark(
            f"frost_coremark_{mode.replace('-', '_')}",
            "e" * 64,
            _flags(mode),
            "-DMEM_METHOD=MEM_STACK",
            "riscv64-linux-musl",
        )

    def console(fd: int, command: str) -> None:
        tag = re.findall(r"CM_[0-9a-f]+", command)[0]
        path = command.split("sha256sum ")[1].split()[0]
        mode = path.split("frost_coremark_")[1].replace("_", "-")
        seed = "performance" if " 0 0 0x66 " in command else "validation"
        assert (" 0x3415 0x3415 0x66 " in command) == (seed == "validation")
        assert command.count(path) == 2 and " 0x66 20000 7 1 2000" in command
        assert f"timeout -k 5 180 taskset -c 0 {path}" in command
        assert "start" in command
        if state.bad == "interrupt":
            raise KeyboardInterrupt
        event = f"linux-{mode}-{seed}"
        state.events.append(event)
        if state.bad == "timeout":
            raise TimeoutError("no console reply")
        digest = ("0" if state.bad == "hash-" + mode else "e") * 64
        ticks = state.ticks_by_run.get(event)
        milliseconds = ticks[state.events.count(event) - 1] if ticks else 10000
        body = _posix(seed, 20000, milliseconds).replace("-O3", _flags(mode))
        if state.bad == "mixed":
            body = body.replace("GCC 15.3.0", "GCC 16.2.0")
        if state.bad == "flags-" + mode:
            body = body.replace("-O3", "-Og")
        code = int(state.bad == "exit-" + mode)
        prefix = f"{command}\n{tag} begin\n{digest}  {path}\n{tag} start\n"
        output = f"{body}\n{tag} exit={code}\n"
        state.uart = iter(
            [
                prefix.replace("\n", "\r\n").encode(),
                output[:-3].replace("\n", "\r\n").encode(),
                output[-3:].encode(),
            ]
        )

    def read(fd: int, **_options: Any) -> bytes:
        data = next(state.uart)
        if b"Total ticks" in data:
            state.now += 5.0 if state.bad == "linux-clock" else 10.0
        return bytes(data)

    def ecc(*args: Any, **kwargs: Any) -> dict[str, Any]:
        state.events.append("ecc")
        return result("ddr_ecc", state.bad != "ecc")

    monkeypatch.setattr(hw, "run_debug_stage", lambda *a: result("debug_port"))
    monkeypatch.setattr(hw, "run_sweep_stage", lambda *a, **kw: result("coremark_pro"))
    monkeypatch.setattr(hw, "run_uart_stage", loader)
    monkeypatch.setattr(hw, "install_linux_coremark", install)
    monkeypatch.setattr(hw, "send_uart_probe", console)
    monkeypatch.setattr(hw, "read_available", read)
    monkeypatch.setattr(hw, "run_ecc_stage", ecc)

    def run(
        *args: str,
        board: str = "x3",
        default_path: bool = False,
        explicit_baseline: bool = True,
        image_digest: str | None = IMAGE_DIGEST,
    ) -> int:
        state.events.clear()
        ref = state.baseline_record or _reference(board)
        if state.same_checkout:
            ref.commit = "f" * 40
            bare = {"sw.txt": hashlib.sha256(b"program").hexdigest()}
            ddr = {**bare, "sw_ddr.txt": hashlib.sha256(b"ddr").hexdigest()}
            ref.measurements = [
                replace(m, sha256=bare if m.variant.startswith("bram-") else ddr)
                if m.ticks is not None
                else m
                for m in ref.measurements
            ]
        if state.bad == "round":
            ref.cpu_mhz -= 0.000001
            ref.measurements = [
                replace(m, seconds=m.ticks / (ref.cpu_mhz * 1e6))
                if m.ticks
                else replace(m, coremark_per_mhz=m.iterations / m.seconds / ref.cpu_mhz)
                for m in ref.measurements
            ]
        baseline = ref.write(
            tmp_path / ("baseline.json" if explicit_baseline else cm.BASELINE),
            success=True,
        )
        monkeypatch.setattr(
            hw.sys,
            "argv",
            [
                "runner",
                "--board",
                board,
                "--repo",
                str(tmp_path),
                *([] if default_path else ["--coremark-json", str(state.path)]),
                *(["--coremark-baseline", str(baseline)] if explicit_baseline else []),
                *(["--coremark-image-sha256", image_digest] if image_digest else []),
                *args,
            ],
        )
        return int(hw.main())

    state.run = run
    return state


@pytest.fixture
def named_roots(
    rig: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """Give the runner two named roots with distinguishable loader settings."""
    roots = {}
    for system in ("ubuntu", "debian"):
        nfsroot = f"192.0.2.1:/fixture/{system}"
        monkeypatch.setenv(f"FROST_LINUX_{system.upper()}_NFSROOT", nfsroot)
        roots[system] = hw.LinuxRoot(
            nfsroot,
            "192.0.2.1",
            tmp_path,
            "192.0.2.2:::::eth0:off",
            "eth0",
            tmp_path / "Image",
            tmp_path / "initrd",
            system=system,
            release=hw.UBUNTU_RELEASE if system == "ubuntu" else hw.KERNEL_RELEASE,
            net10g_version="1.8",
            memerr_version="1.7",
        )
    monkeypatch.setattr(hw, "linux_root_from_env", lambda *, system: roots[system])
    monkeypatch.setattr(hw, "linux_loader_env", lambda root: {"SYSTEM": root.system})
    return roots


@pytest.mark.parametrize("board", ["x3", "vcu118"])
@pytest.mark.parametrize("explicit_baseline", [False, True], ids=["json", "baseline"])
def test_record_repeats_the_whole_table_in_order(
    rig: SimpleNamespace,
    tmp_path: Path,
    board: str,
    explicit_baseline: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Either explicit option runs three full rounds with the same program loads."""
    assert (
        rig.run(
            default_path=explicit_baseline,
            explicit_baseline=explicit_baseline,
            board=board,
        )
        == 0
    )
    events = [f"{v}-{s}" for v in cm.VARIANTS for s in CRCS]
    assert rig.events == (events[:18] + ["boot"] + events[18:]) * 3 + ["ecc"]
    path = (
        tmp_path / cm.BASELINE.with_name(f"coremark-results-{board}.json")
        if explicit_baseline
        else rig.path
    )
    result = cm.Record.read(path)
    assert result.board == board and len(result.measurements) == 26
    assert result.repetitions is not None
    assert list(result.repetitions) == list(cm.VARIANTS)
    assert result.image_sha256 == IMAGE_DIGEST
    for variant, repeats in result.repetitions.items():
        assert len(repeats.runs) == 3
        for number, pair in enumerate(repeats.runs, 1):
            assert set(pair) == set(CRCS)
            for m in pair.values():
                assert m.round == number and m.image_sha256 == IMAGE_DIGEST
                assert m.sha256
                assert m.ticks == (
                    10_000 if variant.startswith("linux-") else 2_000_000_000
                )
    assert result.commit == "f" * 40
    output = capsys.readouterr().out
    assert "RESULT " + board + " linux_boot-round-3: PASS" in output
    assert f"CoreMark checkout is at FROST revision {result.commit}." in output
    assert f"The measured reference uses {_reference(board).commit}." in output
    assert result.table() in output
    assert result.table(summary=True) in output
    assert "riscv64-linux-musl" in result.measurements[-1].compiler
    assert "tolerance 0.5%" in output and "tolerance 1%" in output


@pytest.mark.parametrize("ubuntu_status", ["PASS", "FAIL", "TIMEOUT", "ENV_FAIL"])
def test_named_linux_records_and_boot_order(
    rig: SimpleNamespace,
    named_roots: dict[str, Any],
    ubuntu_status: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Each Linux boot owns its variants and leaves separate evidence."""
    if ubuntu_status == "ENV_FAIL":
        named_roots["ubuntu"] = replace(named_roots["ubuntu"], dtb=tmp_path / "missing")
    calls = []
    original = hw.run_uart_stage

    def load(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if args[3].app != "linux_boot":
            return original(*args, **kwargs)
        system = args[7]["SYSTEM"]
        calls.append((system, args[4]))
        status = ubuntu_status if system == "ubuntu" else "PASS"
        note = "kernel panic" if status == "FAIL" else ""
        return dict(stage="linux_boot", status=status, elapsed=1.0, note=note)

    monkeypatch.setattr(hw, "run_uart_stage", load)
    both_passed = ubuntu_status == "PASS"
    args = () if both_passed else ("--coremark-variant", "linux-o3")
    assert rig.run(*args, default_path=True, explicit_baseline=False) == int(
        not both_passed
    )
    timed_boots = list(hw.LINUX_NAMED_TIMEOUTS.items())
    assert calls == (timed_boots[1:] if ubuntu_status == "ENV_FAIL" else timed_boots)
    output = capsys.readouterr().out
    assert output.index(f"linux_boot-ubuntu: {ubuntu_status}") < output.index(
        "linux_boot-debian: PASS"
    )
    previous_bare = None
    for system in ("ubuntu", "debian"):
        path = tmp_path / cm.BASELINE.with_name(f"coremark-results-x3-{system}.json")
        if both_passed:
            record = cm.Record.read(path)
            assert record.linux_system == system and len(record.measurements) == 26
            assert record.repetitions is None
            assert {row.system for row in record.measurements} == {None, system}
            bare = [row for row in record.measurements if row.system is None]
            if previous_bare is not None:
                assert bare == previous_bare
            previous_bare = bare
        else:
            data = json.loads(path.with_suffix(".partial.json").read_text())
            assert data["linux_system"] == system and data["complete"] is False
            assert len(data["measurements"]) == (2 if system == "debian" else 0)


@pytest.mark.parametrize("system", ["ubuntu", "debian"])
def test_full_record_defaults_to_the_reference_system(
    rig: SimpleNamespace,
    named_roots: dict[str, Any],
    system: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Select the reference system for all three rounds when both are present."""
    rig.baseline_record = _reference(linux_system=system)
    assert rig.run("coremark") == 0
    assert rig.events.count("boot") == 3
    assert cm.Record.read(rig.path).linux_system == system
    output = capsys.readouterr().out
    other = "ubuntu" if system == "debian" else "debian"
    assert f"FROST_LINUX_SYSTEM {system}" in output
    assert f"FROST_LINUX_SYSTEM {other}" not in output


def test_named_record_keeps_the_middle_pair_and_same_system_floor(
    rig: SimpleNamespace,
    named_roots: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Bootstrap Ubuntu, then use Ubuntu's own retained runs as its reference."""
    performance = "linux-pgo-performance"
    validation = "linux-pgo-validation"
    rig.ticks_by_run[performance] = (10040, 10080, 10225)
    rig.ticks_by_run[validation] = (10120, 10130, 10125)
    select = ("--linux-system", "ubuntu", "coremark")
    assert rig.run(*select, explicit_baseline=False) == 0
    assert rig.events.count("boot") == 3
    assert "no baseline for Ubuntu Linux" in capsys.readouterr().out
    saved = rig.path.read_bytes()
    reference = cm.Record.read(rig.path)
    assert reference.linux_system == "ubuntu"
    assert reference.repetitions is not None and reference.image_sha256 == IMAGE_DIGEST
    rows = [row for row in reference.measurements if row.variant == "linux-pgo"]
    assert [(row.system, row.round, row.ticks) for row in rows] == [
        ("ubuntu", 2, 10080),
        ("ubuntu", 2, 10130),
    ]
    docs = coremark_docs.documents(reference, REPO_ROOT)
    assert "| Ubuntu Linux |" in docs[REPO_ROOT / "README.md"]
    assert "| Ubuntu Linux |" in docs[REPO_ROOT / cm.BASELINE.with_name("README.md")]
    rig.baseline_record = reference
    rig.ticks_by_run[performance] = (10080, 10230, 10245)
    assert rig.run(*select) == 1
    output = capsys.readouterr().out
    assert (
        "performance regression" in output and "slowest kept baseline round 3" in output
    )
    assert rig.path.read_bytes() == saved
    assert rig.run("--score-tolerance", "5", *select) == 0
    assert "tolerance 5%" in capsys.readouterr().out

    # A different system in a retained round invalidates the entire record.
    data = json.loads(rig.path.read_text())
    data["repetitions"]["linux-pgo"]["runs"][0]["performance"]["linux_system"] = (
        "debian"
    )
    rig.path.write_text(json.dumps(data))
    with pytest.raises(
        ValueError, match="Linux system differs from the CoreMark record"
    ):
        cm.Record.read(rig.path)


def test_explicit_reference_rejects_a_different_linux_system(
    rig: SimpleNamespace,
    named_roots: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Reject an explicitly mismatched reference before any guest loads."""
    with pytest.raises(SystemExit) as exit_info:
        rig.run("--linux-system", "ubuntu", "coremark")
    assert exit_info.value.code == 2 and not rig.events
    assert "CoreMark baseline names a different Linux system" in capsys.readouterr().err


@pytest.mark.parametrize("board", ["x3", "vcu118"])
def test_default_full_regression_takes_one_pair_per_variant(
    rig: SimpleNamespace,
    board: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An ordinary full regression keeps 26 sections, order and score floors."""
    assert rig.run(board=board, default_path=True, explicit_baseline=False) == 0
    events = [f"{v}-{s}" for v in cm.VARIANTS for s in CRCS]
    assert rig.events == events[:18] + ["boot"] + events[18:] + ["ecc"]
    result = cm.Record.read(
        tmp_path / cm.BASELINE.with_name(f"coremark-results-{board}.json")
    )
    assert len(result.measurements) == 26 and result.repetitions is None
    assert result.image_sha256 is None
    output = capsys.readouterr().out
    assert "tolerance 0.5%" in output and "tolerance 1%" in output


@pytest.mark.parametrize(
    ("ticks", "wrong_run", "failure"),
    [
        pytest.param(
            (2_010_500_000, 2_001_000_000, 2_006_000_000), None, "", id="outlier"
        ),
        pytest.param(
            (2_002_000_000, 2_012_000_000, 2_011_000_000),
            None,
            "performance regression",
            id="loss",
        ),
        pytest.param(
            (2_000_000_000,) * 3,
            1,
            "program or iterations differ from the repeat baseline",
            id="wrong-baseline-program",
        ),
        pytest.param(
            (2_000_000_000,) * 3,
            3,
            "program or iterations changed between runs",
            id="program-changed",
        ),
    ],
)
def test_record_repeats_gate_the_median_and_program(
    rig: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    ticks: tuple[int, ...],
    wrong_run: int | None,
    failure: str,
) -> None:
    """Use the middle score and require a consistent executable."""
    event = "bram-pgo-performance"
    rig.same_checkout = True
    validation = (2_004_000_000, 2_006_000_000, 2_002_000_000)
    rig.ticks_by_run = {event: ticks, "bram-pgo-validation": validation}
    rig.wrong_program_at = (event, wrong_run)
    previous = _reference()
    previous.write(rig.path, success=True)
    assert rig.run("coremark") == int(bool(failure))
    output = capsys.readouterr().out
    if failure:
        assert failure in output
        assert cm.Record.read(rig.path) == previous
        partial = json.loads(rig.path.with_suffix(".partial.json").read_text())
        assert partial["complete"] is False
    else:
        current = cm.Record.read(rig.path)
        assert current.measurements[0].ticks == ticks[2]
        assert current.measurements[1].ticks == validation[2]
        assert "CoreMark bram-pgo median performance is round 3/3" in output
        data = json.loads(rig.path.read_text())
        evidence = data["repetitions"]["bram-pgo"]
        assert [r["performance"]["ticks"] for r in evidence["runs"]] == list(ticks)
        assert [r["validation"]["ticks"] for r in evidence["runs"]] == list(validation)
        assert evidence["spread_pct"] == pytest.approx(
            {
                "performance": 100 * (max(ticks) - min(ticks)) / max(ticks),
                "validation": 100
                * (max(validation) - min(validation))
                / max(validation),
            }
        )
        data["measurements"][1] = evidence["runs"][0]["validation"]
        rig.path.write_text(json.dumps(data))
        with pytest.raises(ValueError, match="record disagrees with the selected run"):
            cm.Record.read(rig.path)
    assert rig.events.count(event) == (1 if wrong_run == 1 else 3)


@pytest.mark.parametrize(
    ("new_ticks", "fails"),
    [
        ((2_003_000_000, 2_015_000_000, 2_016_000_000), False),
        ((2_009_000_000, 2_017_000_000, 2_018_000_000), True),
    ],
    ids=["two-speeds", "loss-below-slowest"],
)
def test_record_compares_median_to_slowest_kept_run(
    rig: SimpleNamespace,
    new_ticks: tuple[int, ...],
    fails: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The slowest retained score sets the floor when it is already lower."""
    event = "bram-pgo-performance"
    rig.ticks_by_run[event] = (2_000_000_000, 2_002_000_000, 2_016_000_000)
    assert rig.run("coremark") == 0
    rig.baseline_record = cm.Record.read(rig.path)
    original = rig.path.read_bytes()
    capsys.readouterr()
    rig.ticks_by_run[event] = new_ticks
    assert rig.run("coremark") == int(fails)
    summary = capsys.readouterr().out.split("SUMMARY")[1]
    assert "selected round 2" in summary
    assert "slowest kept baseline round 3" in summary and "tolerance 0.5%" in summary
    if fails:
        assert "coremark-bram-pgo-round-3" in summary and "regression:" in summary
        assert all(f"round {number}=" in summary for number in range(1, 4))
        assert "floor " in summary
        assert rig.path.read_bytes() == original
    else:
        result = cm.Record.read(rig.path)
        assert result.measurements[0].ticks == new_ticks[1]
        assert result.measurements[1].round == result.measurements[0].round == 2


@pytest.mark.parametrize("kept", [False, True], ids=["singleton", "retained"])
def test_record_honors_score_tolerance(
    rig: SimpleNamespace, kept: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    """An explicit allowance reaches the record comparison in either format."""
    if kept:
        assert rig.run("coremark") == 0
        rig.baseline_record = cm.Record.read(rig.path)
        capsys.readouterr()
    rig.ticks_by_run["bram-pgo-performance"] = (2_040_000_000,) * 3
    assert rig.run("coremark") == 1
    capsys.readouterr()
    assert rig.run("--score-tolerance", "5", "coremark") == 0
    summary = capsys.readouterr().out.split("SUMMARY")[1]
    source = "published baseline round 2" if kept else "single-run baseline"
    assert source in summary and "tolerance 5%" in summary


def test_record_uses_each_datasets_own_slowest_round(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    """The validation floor can come from a different reference round."""
    performance = "bram-pgo-performance"
    validation = "bram-pgo-validation"
    rig.ticks_by_run[performance] = (2_002_000_000, 2_000_000_000, 2_016_000_000)
    rig.ticks_by_run[validation] = (2_000_000_000, 2_016_000_000, 2_002_000_000)
    assert rig.run("coremark") == 0
    rig.baseline_record = cm.Record.read(rig.path)
    capsys.readouterr()
    rig.ticks_by_run[performance] = (2_007_000_000, 2_005_000_000, 2_009_000_000)
    rig.ticks_by_run[validation] = (2_014_000_000, 2_006_000_000, 2_011_000_000)
    assert rig.run("coremark") == 0
    summary = capsys.readouterr().out.split("SUMMARY")[1]
    row = next(line for line in summary.splitlines() if "bram-pgo-round-3" in line)
    performance_note, validation_note = row.split("; ")
    assert "slowest kept baseline round 3" in performance_note
    assert "slowest kept baseline round 2" in validation_note


@pytest.mark.parametrize(
    ("bare_band", "linux_band"),
    [((-20, 0), (-55, 5)), ((-35, 5), (-45, 35)), ((-50, 55), (-60, 30))],
    ids=["narrow", "split", "wide"],
)
def test_unchanged_confirmation_with_noise(
    rig: SimpleNamespace,
    bare_band: tuple[int, int],
    linux_band: tuple[int, int],
) -> None:
    """Exercise all rows with synthetic offsets spanning the rounded noise bands."""
    cases = [
        (
            [(v, d) for v in cm.VARIANTS if not v.startswith("linux-") for d in CRCS],
            2_040_000_000,
            bare_band,
        ),
        (
            [(v, d) for v in cm.VARIANTS if v.startswith("linux-") for d in CRCS],
            10_200,
            linux_band,
        ),
    ]
    for rows, ticks, _ in cases:
        for variant, dataset in rows:
            rig.ticks_by_run[f"{variant}-{dataset}"] = tuple(
                ticks * 10_000 // (10_000 + delta) for delta in (5, 0, -5)
            )
    assert rig.run("--score-tolerance", "5", "coremark") == 0
    baseline = cm.Record.read(rig.path)
    rig.baseline_record = baseline
    for rows, ticks, (low, high) in cases:
        for index, (variant, dataset) in enumerate(rows):
            shift = low + (high - low) * index // (len(rows) - 1)
            rig.ticks_by_run[f"{variant}-{dataset}"] = tuple(
                ticks * 10_000 // (10_000 + shift + delta) for delta in (-5, 0, 5)
            )
    assert rig.run("coremark") == 0
    observations = baseline.repetitions
    assert observations is not None
    assert any(
        row.coremark_per_mhz
        < min(
            sample[row.dataset].coremark_per_mhz
            for sample in observations[row.variant].runs
        )
        for row in cm.Record.read(rig.path).measurements
    )


def test_score_loss_reports_both_tick_counts_at_display_precision() -> None:
    """Explain a real loss even when the displayed score matches the floor."""
    baseline = _reference()
    sample = baseline.measurements[0]
    assert sample.ticks is not None
    ticks = sample.ticks + 1
    seconds = ticks / (baseline.cpu_mhz * 1e6)
    measured = replace(
        sample,
        ticks=ticks,
        seconds=seconds,
        coremark_per_mhz=sample.iterations / seconds / baseline.cpu_mhz,
    )
    passed, note = baseline.compare(measured, baseline, 0)
    assert not passed
    assert f"measured {ticks} ticks, reference {sample.ticks} ticks" in note


@pytest.mark.parametrize("legacy_repeats", [False, True])
def test_ordinary_uses_the_slowest_kept_run_with_tolerance(
    rig: SimpleNamespace,
    legacy_repeats: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A single run allows the usual margin below either form of kept evidence."""
    event = "bram-pgo-performance"
    rig.ticks_by_run[event] = (2_000_000_000, 2_002_000_000, 2_016_000_000)
    assert rig.run("coremark") == 0
    if legacy_repeats:
        data = json.loads(rig.path.read_text())
        del data["image_sha256"]
        rows = [
            m
            for rep in data["repetitions"].values()
            for run in rep["runs"]
            for m in run.values()
        ]
        for row in [*data["measurements"], *rows]:
            del row["round"]
            del row["image_sha256"]
            if row["variant"].startswith("linux-"):
                row["ticks"] = None
        rig.path.write_text(json.dumps(data))
    rig.baseline_record = cm.Record.read(rig.path)
    capsys.readouterr()
    kind = "run" if legacy_repeats else "round"
    for ticks, expected in ((2_023_000_000, 0), (2_028_000_000, 1)):
        rig.ticks_by_run[event] = (ticks,)
        assert rig.run("--coremark-variant", "bram-pgo") == expected
        assert rig.events == [event] + ([] if expected else ["bram-pgo-validation"])
        summary = capsys.readouterr().out.split("SUMMARY")[1]
        assert (
            f"slowest kept baseline {kind} 3" in summary and "tolerance 0.5%" in summary
        )


def test_singleton_record_round_trip_keeps_only_the_existing_evidence(
    tmp_path: Path,
) -> None:
    """A singleton record remains readable without manufacturing runs."""
    path = _reference().write(tmp_path / "singleton.json", success=True)
    record = cm.Record.read(path)
    assert record.repetitions is None and record.image_sha256 is None
    output = record.write(tmp_path / "scores.json", success=True)
    assert json.loads(output.read_text()) == json.loads(path.read_text())


@pytest.mark.parametrize("digest", [None, "unverified"])
def test_record_requires_programmed_image_digest(
    rig: SimpleNamespace, digest: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    """Require usable identity evidence before loading any benchmark."""
    with pytest.raises(SystemExit):
        rig.run("coremark", image_digest=digest)
    assert "--coremark-image-sha256" in capsys.readouterr().err
    assert not rig.events


@pytest.mark.parametrize(
    ("variant", "dataset", "fast", "slow", "limit", "fail"),
    [
        ("bram-pgo", "performance", 2_007_720_000, 2_028_000_000, 1, False),
        ("bram-pgo", "performance", 2_007_720_000, 2_035_000_000, 1, True),
        ("linux-pgo", "validation", 10045, 10250, 2, False),
        ("linux-pgo", "validation", 10045, 10300, 2, True),
    ],
)
def test_record_flags_spread_even_if_selected_pair_passes(
    rig: SimpleNamespace,
    variant: str,
    dataset: str,
    fast: int,
    slow: int,
    limit: int,
    fail: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A single slow run fails only above the tier's limit and remains in the file."""
    rig.ticks_by_run = {f"{variant}-{dataset}": (slow, fast, fast)}
    assert rig.run("coremark") == int(fail)
    summary = capsys.readouterr().out.split("SUMMARY")[1]
    path = rig.path
    if fail:
        assert f"{dataset} unstable:" in summary and f"(limit {limit}%)" in summary
        assert "compared with fastest round" in summary and "round 3=" in summary
        assert "regression:" not in summary
        assert not path.exists()
        path = path.with_suffix(".partial.json")
    else:
        assert "unstable:" not in summary
    data = json.loads(path.read_text())
    assert data["complete"] is not fail
    evidence = data["repetitions"][variant]
    assert len(evidence["runs"]) == 3
    assert evidence["spread_pct"][dataset] == pytest.approx(100 * (slow - fast) / slow)


@pytest.mark.parametrize(
    "fault", ["missing", "repeated", "missing-final", "missing-validation"]
)
def test_record_rejects_incomplete_or_repeated_rounds(
    rig: SimpleNamespace,
    fault: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Do not select and publish evidence from a malformed schedule."""
    normal_schedule = hw._coremark_schedule
    normal_variant = hw.run_coremark_variant

    def broken_schedule(
        stages: list[str], *, record: bool
    ) -> list[tuple[str, int | None]]:
        schedule = normal_schedule(stages, record=record)
        index = schedule.index(("coremark-bram-pgo", 2))
        if fault == "missing":
            schedule.pop(index)
        if fault == "repeated":
            schedule.insert(index, schedule[index])
        if fault == "missing-final":
            schedule.remove(("coremark-bram-pgo", 3))
        return schedule

    def missing_report(
        repo: Path, fd: int, variant: str, *args: Any, **kwargs: Any
    ) -> Any:
        with monkeypatch.context() as patch:
            if (
                fault == "missing-validation"
                and variant == "bram-pgo"
                and kwargs["round_number"] == 1
            ):
                patch.setattr(hw, "CRCS", {"performance": CRCS["performance"]})
            return normal_variant(repo, fd, variant, *args, **kwargs)

    monkeypatch.setattr(hw, "_coremark_schedule", broken_schedule)
    monkeypatch.setattr(hw, "run_coremark_variant", missing_report)
    assert rig.run("coremark") == 1
    captured = capsys.readouterr()
    assert "CoreMark bram-pgo median performance" not in captured.out
    expected = {
        "missing": "expected CoreMark round 2 of 3, got 3",
        "repeated": "expected CoreMark round 3 of 3, got 2",
        "missing-final": "bram-pgo: expected 3 rounds, found 2",
        "missing-validation": "bram-pgo round 1: expected performance and validation",
    }
    assert expected[fault] in captured.out + captured.err
    assert not rig.path.exists()
    partial = json.loads(rig.path.with_suffix(".partial.json").read_text())
    runs = partial["repetitions"]["bram-pgo"]["runs"]
    assert (
        len(runs)
        == {"missing": 1, "repeated": 2, "missing-final": 2, "missing-validation": 3}[
            fault
        ]
    )
    assert ("validation" in runs[0]) == (fault != "missing-validation")


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        (
            "round",
            None,
            "linux-pgo performance round 1: round number or image digest differs",
        ),
        (
            "round",
            2,
            "linux-pgo performance round 1: round number or image digest differs",
        ),
        (
            "image_sha256",
            "c" * 64,
            "linux-pgo performance round 1: round number or image digest differs",
        ),
        ("ticks", 10_001, "POSIX ticks disagree"),
    ],
)
def test_record_reader_checks_provenance_of_each_round(
    rig: SimpleNamespace, field: str, value: Any, error: str
) -> None:
    """A non-published run must still carry valid timer and identity evidence."""
    assert rig.run("coremark") == 0
    data = json.loads(rig.path.read_text())
    data["repetitions"]["linux-pgo"]["runs"][0]["performance"][field] = value
    rig.path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match=error):
        cm.Record.read(rig.path)


@pytest.mark.parametrize(
    "bad",
    [
        "ddr-pgo-validation",
        "stamp",
        "hash-pgo",
        "flags-pgo",
        "exit-pgo",
        "build-pgo",
        "timeout",
        "mixed",
        "boot",
        "ecc",
    ],
)
def test_keep_going_protects_complete_results(
    rig: SimpleNamespace, bad: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """An individual drop, wrong ELF or later failure cannot replace a good file."""
    prior = _reference()
    prior.write(rig.path, success=True)
    rig.bad = bad
    assert rig.run("--keep-going", "coremark", "ddr_ecc") == 1
    assert cm.Record.read(rig.path) == prior
    assert rig.events[-1] == "ecc"
    assert ("linux-o3-validation" in rig.events) == (bad not in ("boot", "timeout"))
    output = capsys.readouterr().out
    if bad == "ddr-pgo-validation":
        assert (
            "coremark-ddr-pgo-round-3: FAIL" in output
            and "validation regression" in output
        )
    elif bad == "stamp":
        assert "coremark-sv39-pgo-round-1: FAIL" in output and "build stamp" in output
    elif bad == "timeout":
        assert rig.events[-3:] == ["boot", "linux-pgo-performance", "ecc"]
        assert (
            "coremark-linux-pgo-round-1: TIMEOUT" in output
            and "console timed out" in output
        )
        assert rig.events.count("boot") == 3
    elif bad == "mixed":
        assert "invalid CoreMark record" in output.splitlines()[-1]
    elif bad not in ("boot", "ecc"):
        assert "coremark-linux-pgo-round-1:" in output and "FAIL" in output
    assert len(list(rig.path.parent.glob("result.partial.json"))) == 1


def test_one_variant_and_fail_fast(rig: SimpleNamespace) -> None:
    """Bare selection avoids Debian, Linux selection boots once, failure stops."""
    assert rig.run("--coremark-variant", "sv39-tuned") == 0
    assert rig.events == ["sv39-tuned-performance", "sv39-tuned-validation"]
    assert rig.run("--coremark-variant", "linux-o3") == 0
    assert rig.events == ["boot", "linux-o3-performance", "linux-o3-validation"]
    rig.bad = "bram-o3-performance"
    assert rig.run("coremark", default_path=True, explicit_baseline=False) == 1
    assert rig.events[-1] == "bram-o3-performance"


def test_subset_retains_advisory_same_revision_program_check(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    """Same-revision explicit baselines keep the subset's usual acceptance."""
    rig.same_checkout = True
    rig.wrong_program_at = ("bram-pgo-performance", 1)
    assert rig.run("--coremark-variant", "bram-pgo") == 0
    assert rig.events == ["bram-pgo-performance", "bram-pgo-validation"]
    assert "program differs from the baseline" in capsys.readouterr().out
    partial = json.loads(rig.path.with_suffix(".partial.json").read_text())
    assert len(partial["measurements"]) == 2 and "repetitions" not in partial


def _reporting_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("CoreMark/MHz 1.0")]


def _overview_grid(root: str) -> dict[tuple[str, str], str]:
    """Read the front page's scores by place and flags without using the renderer."""
    assert root.count("## CoreMark®\n") == 1
    section = root.split("## CoreMark®\n")[1].split("\n## ", 1)[0]
    lines = section[section.index("| ") :].split("\n\n", 1)[0].splitlines()
    head, rule, *rows = (line.strip("| ").split(" | ") for line in lines)
    assert rule == ["---", *("---:" for _ in head[1:])]
    grid = {
        (where, how): score
        for where, *scores in rows
        for how, score in zip(head[1:], scores, strict=True)
    }
    assert len(grid) == 16 and list(grid.values()).count("-") == 3
    # The best score comes first in each direction.
    for axis in (0, 1):
        best = [
            max(float(s) for key, s in grid.items() if key[axis] == name and s != "-")
            for name in dict.fromkeys(key[axis] for key in grid)
        ]
        assert best == sorted(best, reverse=True)
    return grid


def _check_overview(root: str, guide: str) -> None:
    """Match the front page's grid to the guide, which holds the reporting lines."""
    for (where, how), score in _overview_grid(root).items():
        label = f"| {where} | {how} | "
        rows = [line for line in guide.splitlines() if line.startswith(label)]
        assert len(rows) == (0 if score == "-" else 1)
        assert all(row.startswith(f"{label}{score} | ") for row in rows)
    section = root.split("## CoreMark®\n")[1].split("\n## ", 1)[0]
    assert "](sw/apps/coremark/README.md#benchmark-results)" in section
    assert not _reporting_lines(root)
    start = "<!-- coremark-reports -->\n\n"
    end = "\n\n</details>\n\nCoreMark is a registered trademark"
    assert guide.count(start) == 1
    block, stop, _ = guide.split(start)[1].partition(end)
    assert stop
    reports = _reporting_lines(guide)
    assert len(reports) == 13
    assert sum(", MMU off," in line for line in reports) == 3
    assert sum(", MMU on," in line for line in reports) == 3
    assert block.endswith("\n\n```text\n" + "\n".join(reports) + "\n```")


def test_published_coremark_measurements() -> None:
    """Require identical scores, reporting lines, details and sorted tables."""
    record = cm.Record.read(REPO_ROOT / cm.BASELINE)
    assert (record.board, record.vector) == ("x3", True)
    scores = {(m.variant, m.dataset): m.coremark_per_mhz for m in record.measurements}
    assert len(scores) == 26
    for path, expected in coremark_docs.documents(record, REPO_ROOT).items():
        assert path.read_text() == expected
    leader = min(cm.VARIANTS, key=lambda v: (-scores[v, "performance"], v))
    headline = [scores[leader, "performance"]]
    if not leader.startswith("linux-"):
        headline.append(
            max(scores[v, "performance"] for v in cm.VARIANTS if v.startswith("linux-"))
        )
    root = (REPO_ROOT / "README.md").read_text()
    intro = root.split("\n## ", 1)[0]
    assert re.findall(r"\b[0-9]+\.[0-9]{2}\b", intro) == [
        f"{score:.2f}" for score in headline
    ]
    guide = (REPO_ROOT / cm.BASELINE.with_name("README.md")).read_text()
    _check_overview(root, guide)
    grid = _overview_grid(root)
    labels = {
        place: environment.table for place, environment in cm.ENVIRONMENTS.items()
    }
    labels["linux"] = cm.LINUX_LABELS[record.linux_system]
    for place, name in labels.items():
        for mode, how in cm.MODES.items():
            perf = scores.get((f"{place}-{mode}", "performance"))
            assert grid[name, how.table] == ("-" if perf is None else f"{perf:.2f}")
    assert f"The best of the 13 scores is {headline[0]:.2f} CoreMark/MHz." in root
    assert f"`{record.commit[:12]}`" in guide
    assert guide.count("<!-- /coremark-details -->") == 1
    assert guide.count("## Benchmark results\n") == 1
    section = guide.split("## Benchmark results\n")[1].split("\n## ", 1)[0]
    # The guide can include a separate breakdown of CPU ticks.
    lines = section[section.index("| ") :].split("\n\n", 1)[0].splitlines()
    assert len(lines) == len(cm.VARIANTS) + 2
    assert "\n".join(lines) == record.table()
    rows = [line.strip("|").split(" | ") for line in lines[2:]]
    values = [float(row[2]) for row in rows]
    assert values == sorted(values, reverse=True)
    reports = _reporting_lines(section)
    assert len(reports) == len(cm.VARIANTS)
    for row, line, score in zip(rows, reports, values, strict=True):
        assert line.startswith(f"CoreMark/MHz 1.0 : {score:.2f} / GCC ")
        for state in ("off", "on"):
            assert (f"MMU {state}" in row[0]) == (f", MMU {state}," in line)
    for variant in cm.VARIANTS:
        place, mode = variant.split("-", 1)
        label = f"{labels[place]} | {cm.MODES[mode].table}"
        perf = scores[variant, "performance"]
        valid = scores[variant, "validation"]
        assert f"| {label} | {perf:.2f} | {valid:.2f} |" in lines


def test_explicit_tolerance_and_selection(rig: SimpleNamespace) -> None:
    """Select two pairs, allow an explicit drop and run only the requested work."""
    rig.bad = "ddr-tuned-validation"
    assert (
        rig.run(
            "--coremark-variant",
            "linux-pgo",
            "--coremark-variant",
            "ddr-tuned",
            "--score-tolerance",
            "5",
        )
        == 0
    )
    assert rig.events == [
        "ddr-tuned-performance",
        "ddr-tuned-validation",
        "boot",
        "linux-pgo-performance",
        "linux-pgo-validation",
    ]
    assert not rig.path.exists()
    for args in (
        ("coremark", "--skip-coremark"),
        ("--coremark-variant", "bram-o3", "--skip-coremark"),
        ("--coremark-variant", "ddr-tuned", "--loader-extra=--ddr"),
    ):
        with pytest.raises(SystemExit):
            rig.run(*args)
        assert rig.events == []


def test_optional_compiler_support(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An older Linux toolchain can still run the standard checks."""
    rig.bad = "build-pgo"
    monkeypatch.setattr(
        hw.subprocess,
        "run",
        lambda command, **kw: SimpleNamespace(
            stdout="14.3.0\n" if "-dumpfullversion" in command else "f" * 40
        ),
    )
    assert rig.run(default_path=True, explicit_baseline=False) == 0
    assert "linux-pgo-performance" not in rig.events
    assert rig.events[-2:] == ["linux-o3-rvc-validation", "ecc"]
    assert not rig.path.exists()
    text = capsys.readouterr().out
    assert "coremark-linux-pgo: SKIPPED" in text
    assert "--skip-coremark" in text and "GCC 16.2" in text
    for args in ((), ("coremark",), ("--coremark-variant", "linux-pgo")):
        assert rig.run(*args) == 1
        assert not rig.events
        assert "coremark-linux-pgo" in capsys.readouterr().err

    monkeypatch.setattr(
        hw.subprocess,
        "run",
        lambda command, **kw: SimpleNamespace(
            stdout="15.3.0\n" if "-dumpfullversion" in command else "f" * 40
        ),
    )
    assert rig.run() == 1
    assert not rig.events
    assert "coremark-linux-pgo" in capsys.readouterr().err
    assert rig.run("--keep-going", default_path=True, explicit_baseline=False) == 1
    assert "coremark-linux-pgo: ENV_FAIL" in capsys.readouterr().out
    assert rig.events[-2:] == ["linux-o3-rvc-validation", "ecc"]


def test_debian_prerequisite(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Keep the original on-chip check discoverable without a Debian export."""

    def missing() -> None:
        raise hw.LinuxEnvironmentError("missing export.")

    monkeypatch.setattr(hw, "linux_root_from_env", missing)
    assert rig.run("coremark") == 1
    error = capsys.readouterr().err
    assert "--coremark-variant bram-pgo" in error and "missing export.." not in error
    assert rig.run("--coremark-variant", "bram-pgo") == 0
    assert "boot" not in rig.events


@pytest.mark.parametrize(
    "option",
    [
        "COREMARK_PGO",
        "COREMARK_PLAIN",
        "COREMARK_SEED_SET",
        "COREMARK_COMPRESSED",
        "COREMARK_DDR_STACK",
        "COREMARK_SV39",
        "MEM_CONFIG",
        "OPT_LEVEL",
        "--loader-extra=--debug",
        "git",
    ],
)
def test_incompatible_setup_has_an_opt_out(
    option: str,
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Never silently replace settings supplied by the caller."""
    args = []
    if option.startswith("--"):
        args.append(option)
    elif option == "git":

        def unavailable(*args: Any, **kwargs: Any) -> None:
            raise hw.subprocess.CalledProcessError(128, "git")

        monkeypatch.setattr(hw.subprocess, "run", unavailable)
    else:
        monkeypatch.setenv(option, "0")
    with pytest.raises(SystemExit):
        rig.run(*args)
    assert not rig.events
    error = capsys.readouterr().err
    assert "or pass --skip-coremark" in error and "128.." not in error
    assert rig.run(*args, "--skip-coremark") == 0


@pytest.mark.parametrize(
    "variant, fault, message",
    [
        ("ddr-o3", "swap-ddr", "wrong memory location"),
        ("sv39-pgo", "swap-sv39", "wrong memory location"),
        ("bram-pgo", "clock", "host measured"),
        ("linux-o3-rvc", "linux-clock", "host measured"),
    ],
)
def test_rejects_other_image_and_clock(
    rig: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    variant: str,
    fault: str,
    message: str,
) -> None:
    """Even a faster valid run is wrong on a different image or clock."""
    rig.bad = fault
    assert rig.run("--coremark-variant", variant) == 1
    output = capsys.readouterr().out
    assert f"coremark-{variant}: FAIL" in output and message in output


def test_missing_or_inaccurate_host_times() -> None:
    """Identify missing markers and distinguish a clock error from a host stall."""
    report = parse_linux_coremark_report(_posix(), "performance")
    with pytest.raises(
        ValueError, match="no CoreMark start or end seen, host time unknown"
    ):
        hw._check_host_time(report, None)
    with pytest.raises(ValueError, match="10.0 s, the host measured 13.2 s") as exc:
        hw._check_host_time(report, 13.2210581)
    assert "FROST_CPU_CLK_HZ" in str(exc.value) and "host stalled" in str(exc.value)


def test_uart_times_the_benchmark(monkeypatch: pytest.MonkeyPatch) -> None:
    """A delayed loader exit and a split startup banner leave the timer intact."""
    now = 0.0
    body = _bare_report("pgo", "performance").encode()
    frames = [
        (1.0, b"previous image\n"),
        (30.0, b"FROST_LOAD_COMPLETE\n"),
        (31.0, body[:5]),
        (31.1, body[5 : body.index(b"2K ")]),
        (41.1, body[body.index(b"2K ") :]),
    ]

    def select(
        readable: list[int], *args: Any
    ) -> tuple[list[int], list[int], list[int]]:
        nonlocal now
        now = frames[0][0]
        return [readable[-1] if now == 30 else readable[0]], [], []

    def poll() -> int | None:
        nonlocal now
        if frames:
            return None
        now = 70.0
        return 0

    monkeypatch.setenv(hw.CPU_CLK_ENV, str(HZ))
    monkeypatch.setattr(hw, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(hw, "select", SimpleNamespace(select=select))
    monkeypatch.setattr(hw, "drain", lambda *_: None)
    monkeypatch.setattr(
        hw, "read_available", lambda _: frames.pop(0)[1] if frames else b""
    )
    with open(os.devnull) as stream:
        proc = SimpleNamespace(stdout=stream, poll=poll, returncode=0)
        monkeypatch.setattr(hw.subprocess, "Popen", lambda *a, **kw: proc)
        result = hw.run_uart_stage(
            REPO_ROOT, -1, "x3", hw.build_stage("coremark", "x3"), 120, [], ""
        )
    assert result["status"] == "PASS" and result["elapsed"] == 70
    assert result["coremark_seconds"] == pytest.approx(10)


@pytest.mark.parametrize("timeout,expected", [(6.0, 6.0), (4200.0, 240.0)])
def test_dead_console_deadline(
    monkeypatch: pytest.MonkeyPatch, timeout: float, expected: float
) -> None:
    """Bound dead-console waits even when Debian has a long boot budget."""
    now = 0.0

    def silent(*args: Any) -> tuple[list[int], list[int], list[int]]:
        nonlocal now
        now += 1
        return [], [], []

    monkeypatch.setattr(hw, "select", SimpleNamespace(select=silent))
    monkeypatch.setattr(hw, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(hw, "send_uart_probe", lambda *a: None)
    with pytest.raises(TimeoutError):
        hw._linux_coremark_report(
            -1,
            hw.LinuxCoreMark("test", "a" * 64, "", "", ""),
            "validation",
            timeout,
            20000,
        )
    # The last read of the console waits for one more quiet gap.
    assert now == expected + 1


@pytest.mark.parametrize(
    "unread,error,message",
    [
        pytest.param(
            b"Kernel panic - not syncing\r\n", ValueError, "Linux failure", id="panic"
        ),
        pytest.param(
            b"random: crng init done\r\n", TimeoutError, "no exit status", id="noise"
        ),
    ],
)
def test_a_guest_time_limit_searches_the_unread_console(
    monkeypatch: pytest.MonkeyPatch,
    unread: bytes,
    error: type[Exception],
    message: str,
) -> None:
    """A kernel failure unread when the guest wait ends is not a time-out."""
    now = 0.0
    pending = [unread]

    def select(
        readers: list[int], _write: list[int], _error: list[int], timeout: float
    ) -> tuple[list[int], list[int], list[int]]:
        nonlocal now
        # The bytes become readable only once the limit has passed.
        if now >= 6.0 and pending:
            return readers, [], []
        now += timeout
        return [], [], []

    monkeypatch.setattr(hw, "select", SimpleNamespace(select=select))
    monkeypatch.setattr(hw, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(hw, "send_uart_probe", lambda *a: None)
    monkeypatch.setattr(hw, "os", SimpleNamespace(read=lambda *a: pending.pop(0)))
    binary = hw.LinuxCoreMark("test", "a" * 64, "", "", "")
    with pytest.raises(error, match=message):
        hw._linux_coremark_report(-1, binary, "validation", 6.0, 20000)
    assert not pending


@pytest.mark.parametrize(
    "message,panic",
    [(b"Kernel panic - not syncing", True), (b"random: crng init done", False)],
    ids=["panic", "noise"],
)
@pytest.mark.parametrize(
    "read_error",
    [
        pytest.param(
            TimeoutError(errno.ETIMEDOUT, "console read timed out"), id="timeout"
        ),
        pytest.param(OSError(errno.EIO, "console I/O error"), id="eio"),
    ],
)
def test_active_coremark_console_keeps_bytes_before_read_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    message: bytes,
    panic: bool,
    read_error: OSError,
) -> None:
    """Judge and print a consumed full buffer even if the next read fails."""
    pending = [message.ljust(4095) + b"\n"]

    def read(fd: int, size: int) -> bytes:
        assert fd == 5 and size == 4096
        if pending:
            return pending.pop()
        raise read_error

    uart = importlib.import_module(hw.read_available.__module__)
    monkeypatch.setattr(uart, "os", SimpleNamespace(read=read))
    monkeypatch.setattr(hw, "select", SimpleNamespace(select=lambda *_: ([5], [], [])))
    monkeypatch.setattr(hw, "send_uart_probe", lambda *_: None)
    result = hw.run_coremark_variant(
        REPO_ROOT,
        5,
        "linux-o3",
        60.0,
        "",
        [],
        None,
        hw.LinuxCoreMark("test", "a" * 64, "", "", ""),
        _reference(),
        _reference(),
        None,
        False,
    )

    timed_out = isinstance(read_error, TimeoutError) and not panic
    assert result["status"] == ("TIMEOUT" if timed_out else "FAIL")
    assert result.get("timed_out", False) == timed_out
    assert message.decode() in capsys.readouterr().out
    if panic:
        assert result["note"] == f"performance {hw.LINUX_FAILURE_NOTE}"
    else:
        assert str(read_error) in result["note"]


@pytest.mark.parametrize(
    "tail",
    [
        pytest.param([b"DEBUG: shell is idle\r\n"], id="debug"),
        pytest.param([b"\x1b]0;root@DEBUG: ~\x07"], id="title"),
        pytest.param([b"Oo", b"ps: illegal instruction"], id="split-oops"),
        pytest.param([OSError(errno.EIO, "I/O error")], id="eio"),
        pytest.param([TimeoutError(errno.ETIMEDOUT, "timed out")], id="etimedout"),
    ],
)
def test_output_behind_the_last_guest_reply_leaves_a_pass(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tail: list[bytes | OSError],
) -> None:
    """A passing run reads nothing after its last reply."""
    queued = list(tail)
    reply = hw.read_available

    def read(fd: int, **options: Any) -> bytes:
        try:
            return reply(fd, **options)
        except StopIteration:  # the reply is used up: this is what follows it
            item = queued.pop(0) if queued else b""
            if isinstance(item, OSError):
                raise item from None
            return item

    monkeypatch.setattr(hw, "read_available", read)
    monkeypatch.setattr(
        hw,
        "scan_unread_console",
        lambda _fd: pytest.fail("read after a pass"),
        raising=False,
    )
    assert rig.run("coremark") == 0
    assert "coremark-linux-o3-rvc-round-3: PASS" in capsys.readouterr().out
    assert queued == tail


def test_interrupt_preserves_finished_data(rig: SimpleNamespace) -> None:
    """An interrupted Debian command leaves all earlier pairs on disk."""
    assert rig.run("coremark") == 0
    prior = rig.path.read_bytes()
    rig.bad = "interrupt"
    with pytest.raises(KeyboardInterrupt):
        rig.run("coremark")
    assert rig.path.read_bytes() == prior
    partial = json.loads(rig.path.with_name("result.partial.json").read_text())
    assert not partial["complete"]
    assert partial["measurements"] == []
    pair = partial["repetitions"]["bram-pgo"]["runs"][0]
    assert set(pair) == set(CRCS) and pair["performance"]["round"] == 1


def test_default_destinations_and_rounded_clock(
    rig: SimpleNamespace, tmp_path: Path
) -> None:
    """Two boards can publish side by side with clocks rounded to whole hertz."""
    rig.bad = "round"
    for board in ("x3", "vcu118"):
        assert rig.run(board=board, default_path=True) == 0
    for board in ("x3", "vcu118"):
        path = tmp_path / cm.BASELINE.with_name(f"coremark-results-{board}.json")
        assert cm.Record.read(path).board == board


def test_record_uses_loader_boards(monkeypatch: pytest.MonkeyPatch) -> None:
    """A new loader target does not need a second board list."""
    record = replace(_reference(), board="new")
    with pytest.raises(ValueError):
        record.check_complete()
    monkeypatch.setitem(hw.BOARD_CONFIG, "new", hw.BOARD_CONFIG["x3"])
    record.check_complete()


def test_iteration_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """At the fastest expected rate all standard targets still run for ten seconds."""
    monkeypatch.delenv("ITERATIONS", raising=False)
    for board, vector in (("x3", True), ("vcu118", True), ("vcu118", False)):
        hz, _ = hw.board_clock_freq(board, {}, vector=vector)
        assert hw.coremark_iterations(board, hz) * 1_000_000 >= 10 * 8 * hz


@pytest.mark.parametrize("fault", ["code model", "C library"])
def test_record_matches_guide_description(fault: str) -> None:
    """Reject two valid measurements that contradict the guide."""
    run = _reference()
    for i, row in enumerate(run.measurements):
        if row.variant != "linux-o3-rvc":
            continue
        if fault == "code model":
            row = replace(row, flags=row.flags.replace(" -mcmodel=medany", ""))
        else:
            row = replace(row, compiler=row.compiler.replace("musl", "gnu"))
        run.measurements[i] = row
    with pytest.raises(ValueError, match="linux-o3-rvc differs from the guide"):
        coremark_docs.documents(run, REPO_ROOT)


@pytest.mark.parametrize(
    ("leader", "rival", "rival_iterations"),
    [
        *((v, None, 0) for v in cm.VARIANTS),
        pytest.param("bram-tuned", "linux-pgo", 24008, id="exact-tie"),
        pytest.param("linux-pgo", "bram-tuned", 24002, id="rounded-tie"),
    ],
)
def test_publish_overview_leader(
    leader: str, rival: str | None, rival_iterations: int
) -> None:
    """Check the first score and its labels even when two scores print alike."""
    run = _reference()
    counts = {leader: 24008, rival: rival_iterations}
    # Reverse input order so an exact tie needs the variant name to break it.
    run.measurements = [
        replace(
            row,
            iterations=counts[row.variant],
            coremark_per_mhz=counts[row.variant] / row.seconds / run.cpu_mhz,
        )
        if row.dataset == "performance" and row.variant in counts
        else row
        for row in reversed(run.measurements)
    ]
    docs = coremark_docs.documents(run, REPO_ROOT)
    root = docs[REPO_ROOT / "README.md"]
    guide = docs[REPO_ROOT / cm.BASELINE.with_name("README.md")]
    intro = " ".join(root.split("\n## ", 1)[0].split())
    place, mode = leader.split("-", 1)
    where = {
        "bram": "on bare metal from on-chip memory",
        "ddr": "on bare metal from DDR with the MMU off",
        "sv39": "on bare metal from DDR with the MMU on",
        "linux": "on Debian Linux",
    }[place]
    how = {
        "pgo": "tuned flags and a CoreMark branch profile",
        "tuned": "tuned flags and no profile",
        "o3": "plain `-O3` with the C extension disabled for CoreMark",
        "o3-rvc": "plain `-O3` with the C extension enabled for CoreMark",
    }[mode]
    linux = max(
        row.coremark_per_mhz
        for row in run.measurements
        if row.variant.startswith("linux-") and row.dataset == "performance"
    )
    rest = "." if place == "linux" else f", and **{linux:.2f}** on Debian Linux."
    assert (
        f"It reaches **12.00 [CoreMark®/MHz](#coremark)** {where} ({how}){rest} "
        in f"{intro} "
    )
    assert max(map(len, root.split("\n\n[![FROST", 1)[0].splitlines())) < 80
    labels = (cm.ENVIRONMENTS[place].table, cm.MODES[mode].table)
    assert next(iter(_overview_grid(root).items())) == (labels, "12.00")
    assert "The best of the 13 scores is 12.00 CoreMark/MHz." in root
    assert (
        guide.split("| --- | --- | ---: | ---: |\n")[1].splitlines()[0]
        == f"| {' | '.join(labels)} | 12.00 | 10.00 |"
    )
    _check_overview(root, guide)


def _copy_guides(tmp_path: Path) -> list[Path]:
    paths = [Path("README.md"), cm.BASELINE.with_name("README.md")]
    for path in paths:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / path, tmp_path / path)
    return paths


def test_publish_ubuntu_requires_a_full_record(tmp_path: Path) -> None:
    """A single Ubuntu pass cannot replace the published measurements."""
    paths = _copy_guides(tmp_path)
    before = [(tmp_path / path).read_bytes() for path in paths]
    source = _reference(linux_system="ubuntu").write(
        tmp_path / "singleton.json", success=True
    )
    with pytest.raises(ValueError, match="full three-round record"):
        coremark_docs.publish(source, tmp_path)
    assert [(tmp_path / path).read_bytes() for path in paths] == before
    assert not (tmp_path / cm.BASELINE).exists()


@pytest.mark.parametrize(
    ("field", "old", "new"),
    [
        ("variant", "linux-o3", "linux-unknown"),
        ("extra_flags", "MEM_STACK", "MEM_STACK -I"),
        ("extra_flags", "MEM_STACK", "MEM_STACK -T"),
        ("extra_flags", "MEM_STACK", "MEM_STACK\n-DOTHER"),
        ("extra_flags", "MEM_STACK", "MEM_STACK\r"),
        ("flags", "-march=rv64imafd_zicsr_zbc_zbkc_zifencei", ""),
        ("flags", "-O3", "-O3 -march=rv64imafdc_zicsr"),
        ("flags", "_zicsr", "_zicsr_v"),
        ("flags", "_zicsr", "_v1p0_zicsr"),
        ("flags", "_zicsr", "_bv_zicsr"),
        ("flags", "_zicsr", "_zve64d"),
        ("flags", "_zicsr", "_zicsr_zvl128b"),
        ("flags", "-O3", ""),
        ("flags", "-O3", "-O3 -O2"),
        ("flags", "-O3", "-O3 -Os"),
        ("flags", "-static", ""),
        ("extra_flags", "MEM_STACK", "MEM_STACK -march=rv64imafd_zicsr"),
        ("extra_flags", "MEM_STACK", "MEM_STACK -O0"),
        ("compiler", "(riscv64-linux-musl)", "(riscv64-linux-musl)\nbad"),
        ("flags", "-O3", "-O3\n-Wall"),
        ("extra_flags", "MEM_STACK", "MEM_STACK -DITERATIONS=1"),
        ("extra_flags", "MEM_STACK", "MEM_MALLOC"),
        ("extra_flags", "MEM_STACK", "MEM_STACK -DVALIDATION_RUN=1"),
        ("extra_flags", "MEM_STACK", "MEM_STACK -DPERFORMANCE_RUN=1"),
        ("extra_flags", "MEM_STACK", "MEM_STACK -DCOREMARK_SV39"),
        ("extra_flags", "MEM_STACK", "MEM_STACK -DMULTITHREAD=2"),
        ("extra_flags", "MEM_STACK", "MEM_STACK -D MULTITHREAD=2"),
        ("extra_flags", "MEM_STACK", "MEM_STACK -D"),
        ("extra_flags", "MEM_STACK", "MEM_STACK -flto"),
        ("extra_flags", "MEM_STACK", "MEM_STACK -flto=auto"),
        ("extra_flags", "MEM_STACK", "MEM_STACK -funroll-loops"),
        ("flags", "-O3", "-O3 -DMULTITHREAD=2"),
        ("flags", "-O3", "-O3 -D MULTITHREAD=2"),
        ("flags", "-O3", "-O3 -DITERATIONS=1"),
    ],
)
def test_publish_rejects_bad_record(
    tmp_path: Path, field: str, old: str, new: str
) -> None:
    """Corrupt both data sets alike so the pair check cannot mask the defect."""
    paths = _copy_guides(tmp_path)
    source = _reference().write(tmp_path / "bad.json", success=True)
    data = json.loads(source.read_text())
    for row in data["measurements"]:
        if row["variant"] == "linux-o3":
            assert old in row[field]
            row[field] = row[field].replace(old, new)
    source.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        coremark_docs.publish(source, tmp_path)
    assert not (tmp_path / cm.BASELINE).exists()
    for path in paths:
        assert (tmp_path / path).read_bytes() == (REPO_ROOT / path).read_bytes()


@pytest.mark.parametrize(
    ("variant", "field", "options"),
    [
        ("bram-pgo", "extra_flags", "-fno-branch-probabilities"),
        ("bram-tuned", "flags", "-fprofile-use"),
        ("ddr-tuned", "extra_flags", "-fprofile-use=profile"),
        ("linux-tuned", "extra_flags", "-fauto-profile=profile.afdo"),
        ("linux-o3", "flags", "-O0 -I -O3"),
        ("linux-o3-rvc", "flags", "-O0 -T -O3"),
        ("linux-o3", "flags", "'-D MULTITHREAD=2'"),
        ("linux-o3", "extra_flags", "'-D MULTITHREAD=2'"),
        ("bram-pgo", "extra_flags", "'-D PERFORMANCE_RUN=0'"),
    ],
)
def test_publish_rejects_effective_compiler_overrides(
    tmp_path: Path, variant: str, field: str, options: str
) -> None:
    """Evidence for both data sets can agree and still describe the wrong build."""
    paths = _copy_guides(tmp_path)
    source = _reference().write(tmp_path / "bad.json", success=True)
    data = json.loads(source.read_text())
    variants = {variant}
    if field == "flags" and variant.endswith("-tuned"):
        # Keep the profiled and tuned rows comparable apart from the profile.
        variants.add(variant.removesuffix("-tuned") + "-pgo")
    for row in data["measurements"]:
        if row["variant"] in variants:
            row[field] += f" {options}"
    source.write_text(json.dumps(data))

    with pytest.raises(ValueError, match=variant):
        coremark_docs.publish(source, tmp_path)

    assert not (tmp_path / cm.BASELINE).exists()
    for path in paths:
        assert (tmp_path / path).read_bytes() == (REPO_ROOT / path).read_bytes()


@pytest.mark.parametrize(
    ("variant", "dataset", "extra", "accepted"),
    [
        ("bram-o3", "performance", "-DMEM_METHOD=MEM_STACK -DITERATIONS=0", True),
        ("linux-o3", "performance", "-DMEM_METHOD=MEM_STACK -DITERATIONS=0", False),
        ("linux-o3", "performance", "-DMEM_METHOD=MEM_STACK '-D MULTITHREAD=1'", True),
        ("bram-o3", "performance", "-DMEM_METHOD=MEM_STACK -DITERATIONS=1", False),
        (
            "bram-o3",
            "performance",
            "-DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -DVALIDATION_RUN=0",
            True,
        ),
        (
            "bram-o3",
            "validation",
            "-DMEM_METHOD=MEM_STACK -DVALIDATION_RUN=1 -DPERFORMANCE_RUN=0",
            True,
        ),
        (
            "bram-o3",
            "performance",
            "-DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=1 -DVALIDATION_RUN=1",
            False,
        ),
        (
            "bram-o3",
            "validation",
            "-DMEM_METHOD=MEM_STACK -DVALIDATION_RUN=1 -DPERFORMANCE_RUN=1",
            False,
        ),
        ("bram-o3", "performance", "-DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=0", False),
        ("bram-o3", "validation", "-DMEM_METHOD=MEM_STACK -DPERFORMANCE_RUN=0", False),
    ],
)
def test_accepts_auto_iterations_and_inactive_seed_selectors(
    variant: str, dataset: str, extra: str, accepted: bool
) -> None:
    """Allow bare-metal auto-calibration and zeroed opposite seed selectors."""
    run = _reference()
    run.measurements = [
        replace(m, extra_flags=extra)
        if m.variant == variant and m.dataset == dataset
        else m
        for m in run.measurements
    ]
    if accepted:
        run.check_complete()
    else:
        with pytest.raises(ValueError):
            run.check_complete()


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (" --param max-inline-insns-auto=200", ""),
        (" -fira-algorithm=CB", ""),
        (" -fselective-scheduling", ""),
        ("_zbc_", "_"),
        ("_zbkc_", "_"),
    ],
)
def test_publish_requires_guide_tuning(tmp_path: Path, before: str, after: str) -> None:
    """The two rows can agree with each other and contradict the guide."""
    paths = _copy_guides(tmp_path)
    record = _reference()
    record.measurements = [
        replace(row, flags=row.flags.replace(before, after))
        if row.variant in ("bram-tuned", "bram-pgo")
        else row
        for row in record.measurements
    ]
    source = record.write(tmp_path / "custom.json", success=True)
    with pytest.raises(ValueError, match=r"bram-.*guide"):
        coremark_docs.publish(source, tmp_path)
    assert not (tmp_path / cm.BASELINE).exists()
    for path in paths:
        assert (tmp_path / path).read_bytes() == (REPO_ROOT / path).read_bytes()


@pytest.mark.parametrize(
    "override",
    [
        "-mcmodel=medlow",
        "-mabi=lp64f",
        "-mtune=generic",
        "-fira-algorithm=priority",
        "-fno-selective-scheduling",
        "-fno-unroll-loops",
        "--param=max-inline-insns-auto=150",
        "--param max-inline-insns-auto=150",
    ],
)
def test_publish_requires_effective_guide_options(override: str) -> None:
    """Extra flags can cancel the common options that supplied a stock label."""
    record = _reference()
    record.measurements = [
        replace(row, extra_flags=f"{row.extra_flags} {override}")
        if row.variant == "linux-tuned"
        else row
        for row in record.measurements
    ]
    with pytest.raises(ValueError, match=r"linux-tuned.*guide"):
        coremark_docs.documents(record, REPO_ROOT)


def test_publish_updates_all_views(tmp_path: Path) -> None:
    """Exercise the publication command with a different clock, flags and ordering."""
    paths = _copy_guides(tmp_path)
    run = _reference()
    run.ddr_mhz = 1000.0
    run.measurements = [
        replace(
            m,
            flags=m.flags.replace("-O3", "-O2 -O3"),
            extra_flags=m.extra_flags
            + " -DCOREMARK_SV39 -I. -I include -T link.ld -DUART_PRINTF_ENABLE_FLOAT=1",
        )
        if m.variant.startswith("sv39-")
        else replace(m, seconds=20, coremark_per_mhz=5)
        if m.variant == "linux-o3-rvc"
        else replace(m, iterations=m.iterations * 6 // 5, coremark_per_mhz=12)
        if m.variant == "ddr-pgo"
        else m
        for m in run.measurements
    ]
    source = run.write(tmp_path / "new.json", success=True)
    coremark_docs.publish(source, tmp_path)
    assert cm.Record.read(tmp_path / cm.BASELINE) == run
    root, guide = ((tmp_path / path).read_text() for path in paths)
    assert "reaches **12.00 [CoreMark®/MHz]" in root
    grid = _overview_grid(root)
    where, how = (
        "Bare metal, DDR with the MMU off",
        "Tuned flags and a CoreMark profile",
    )
    assert grid[where, how] == "12.00" and f"| {where} | {how} | 12.00 |" in guide
    assert grid["Debian Linux", "Plain `-O3`, compressed instructions"] == "5.00"
    assert grid["Debian Linux", "Plain `-O3`"] == "10.00"
    assert "Bare-metal DDR and Linux\nscores depend on that ratio." in guide
    assert "The X3 iteration counts vary." in guide
    assert "Check the count for each data set in the record." in guide
    assert "CPU clock divider" not in guide
    assert "Export `FROST_CPU_CLK_HZ` with that CPU clock in Hz." in " ".join(
        guide.split()
    )
    _check_overview(root, guide)
    assert run.table(summary=True) in root and run.table() in guide
    assert "5.0 times the core clock" in guide
    reports = _reporting_lines(guide)
    assert len(reports) == 13 and sum("-DCOREMARK_SV39" in s for s in reports) == 3
    assert all(
        "-I" not in s
        and "include" not in s
        and "link.ld" not in s
        and "-DUART_" not in s
        for s in reports
    )
    assert reports[-1].endswith("5.0:1 memory, 1:1 cache")
    assert guide.count("100,000.00 | 2,000,000,000 | 10.000 |") == 2
    assert coremark_docs.documents(run, tmp_path) == {
        tmp_path / paths[0]: root,
        tmp_path / paths[1]: guide,
    }
    partial = _reference().write(source, success=False)
    with pytest.raises(ValueError):
        coremark_docs.publish(partial, tmp_path)
    assert cm.Record.read(tmp_path / cm.BASELINE) == run
    assert [root, guide] == [(tmp_path / path).read_text() for path in paths]


@pytest.mark.parametrize("divider", [1, 2, 3])
def test_publish_reference_settings(divider: int) -> None:
    """Follow the CPU divider and an explicit iteration count in a replacement record."""
    run = _reference()
    target = hw.board_clock_freq("x3", {})[0]
    hz = target // divider
    run.cpu_mhz = hz / 1e6
    run.measurements = [
        replace(
            row,
            iterations=31000,
            ticks=20 * hz if row.ticks is not None else None,
            seconds=20,
            coremark_per_mhz=31000 / 20 / run.cpu_mhz,
        )
        for row in run.measurements
    ]
    docs = coremark_docs.documents(run, REPO_ROOT)
    guide = docs[REPO_ROOT / cm.BASELINE.with_name("README.md")]
    assert "The X3 record uses 31,000." in guide
    assert "Use 31,000 iterations per data set." in guide
    front = " ".join(docs[REPO_ROOT / "README.md"].split())
    clocks = {
        1: "",
        2: f" The CPU ran at half of its {target / 1e6:.0f} MHz target clock, where "
        "DDR is faster relative to the core.",
        3: f" The CPU clock was {hz / 1e6:.2f} MHz and the DDR4 clock "
        f"{run.ddr_mhz:.2f} MHz.",
    }[divider]
    assert f"the programs use integer pointers.{clocks} | CoreMark/MHz |" in front
    if divider == 1:
        assert "Leave `FROST_CPU_CLK_HZ` unset." in guide
        assert "only the on-chip" not in guide
    else:
        assert f"#divided-clock-builds) to {divider}\n" in guide
        assert "Export `FROST_CPU_CLK_HZ`" in guide
        assert "only the on-chip" in guide


@pytest.mark.parametrize(
    ("path", "marker"),
    [
        (Path("README.md"), "CoreMark is a registered trademark"),
        (cm.BASELINE.with_name("README.md"), "<!-- /coremark-details -->"),
    ],
)
def test_publish_requires_end_marker(tmp_path: Path, path: Path, marker: str) -> None:
    """A lost delimiter must stop publication before either guide or record changes."""
    files = {}
    for rel in (Path("README.md"), cm.BASELINE.with_name("README.md")):
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        text = (REPO_ROOT / rel).read_text()
        files[dest] = text.replace(marker, "") if rel == path else text
        dest.write_text(files[dest])
    source = _reference().write(tmp_path / "new.json", success=True)
    with pytest.raises(ValueError, match="missing end of CoreMark section"):
        coremark_docs.publish(source, tmp_path)
    assert not (tmp_path / cm.BASELINE).exists()
    assert all(dest.read_text() == text for dest, text in files.items())


@pytest.mark.parametrize("variant", ["bram-pgo", "linux-pgo"])
@pytest.mark.parametrize("first", ["miss", "pass"])
@pytest.mark.parametrize("second", ["timeout", "env-error"])
@pytest.mark.parametrize("keep_going", [False, True])
def test_coremark_keeps_first_failure_on_later_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
    first: str,
    second: str,
    keep_going: bool,
) -> None:
    """A measured FAIL survives a later timeout or environment error."""
    if variant == "bram-pgo" and second == "env-error":
        return
    baseline = _reference()
    record = cm.Record(
        "f" * 40, baseline.board, baseline.vector, baseline.cpu_mhz, baseline.ddr_mhz
    )
    calls: list[str] = []
    linux = (
        hw.LinuxCoreMark(
            "frost_coremark_pgo",
            "e" * 64,
            _flags("pgo"),
            "-DMEM_METHOD=MEM_STACK",
            "musl",
        )
        if variant == "linux-pgo"
        else None
    )

    def report_fn(*args: Any) -> Any:
        dataset = args[2] if variant == "linux-pgo" else args[4]
        calls.append(dataset)
        if dataset == "validation":
            if second == "timeout":
                raise TimeoutError("console timed out")
            raise hw.LinuxEnvironmentError("guest unavailable")
        ticks = 2100000000 if first == "miss" else 2000000000
        return (
            _bare_parse(variant, dataset, ticks)
            if variant == "bram-pgo"
            else _linux_parse(dataset, ticks)
        )

    def _bare_parse(_v: str, dataset: str, ticks: int) -> Any:
        return parse_bare_coremark_report(
            _bare_report("pgo", dataset, ticks=ticks), dataset
        )

    def _linux_parse(dataset: str, ticks: int) -> Any:
        parsed = parse_linux_coremark_report(
            _posix(dataset, 20000).replace("-O3", _flags("pgo")), dataset
        )
        return replace(
            parsed,
            compiler=f"{parsed.compiler} (riscv64-linux-musl)",
            ticks=10500 if ticks > 2000000000 else 10000,
        )

    monkeypatch.setattr(hw, "_bare_coremark_report", report_fn)
    monkeypatch.setattr(hw, "_linux_coremark_report", report_fn)
    monkeypatch.setattr(
        cm, "bare_build", lambda *a: ({"sw.txt": "b" * 64}, "-DMEM_METHOD=MEM_STACK")
    )
    res = hw.run_coremark_variant(
        tmp_path,
        -1,
        variant,
        10.0,
        "hw",
        [],
        True,
        linux,
        record,
        baseline,
        1.0,
        keep_going,
    )
    if not keep_going and first == "miss":
        assert calls == ["performance"]
        assert res["status"] == "FAIL"
        assert "timed_out" not in res and "env_error" not in res
        return
    assert calls == ["performance", "validation"]
    if first == "miss":
        assert res["status"] == "FAIL"
        marker = (
            "validation TIMEOUT:" if second == "timeout" else "validation ENV_FAIL:"
        )
        assert res["note"].index("performance regression:") < res["note"].index(marker)
    else:
        assert res["status"] == (
            "TIMEOUT" if second == "timeout" else hw.ENV_FAIL_STATUS
        )
    assert res.get("timed_out", False) == (second == "timeout")
    assert ("env_error" in res) == (second == "env-error")

    if variant == "linux-pgo" and first == "pass" and second == "env-error":
        missing = hw.run_coremark_variant(
            tmp_path,
            -1,
            variant,
            10.0,
            "hw",
            [],
            True,
            "no build",
            record,
            baseline,
            1.0,
            True,
        )
        assert missing["status"] == hw.ENV_FAIL_STATUS
        assert "env_error" not in missing


@pytest.mark.parametrize("second", ["timeout", "env-error"])
def test_main_retires_linux_console_after_fail_then_timeout(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    second: str,
) -> None:
    """Later Linux variants skip a lost console even when the first row stays FAIL."""
    real_linux = hw._linux_coremark_report

    def linux_miss_then_err(
        fd: int, binary: Any, dataset: str, timeout: float, iterations: int
    ) -> Any:
        if binary.name == "frost_coremark_pgo" and dataset == "validation":
            if second == "timeout":
                raise TimeoutError("lost reply")
            raise hw.LinuxEnvironmentError("console lost")
        report = real_linux(fd, binary, dataset, timeout, iterations)
        if binary.name == "frost_coremark_pgo" and dataset == "performance":
            return replace(report, ticks=int(report.ticks * 1.1))
        return report

    monkeypatch.setattr(hw, "_linux_coremark_report", linux_miss_then_err)
    assert (
        rig.run(
            "--keep-going",
            "coremark",
            "ddr_ecc",
            default_path=True,
            explicit_baseline=False,
        )
        == 1
    )
    out = capsys.readouterr().out
    assert "coremark-linux-pgo: FAIL" in out
    for variant in ("linux-tuned", "linux-o3", "linux-o3-rvc"):
        assert f"coremark-{variant}: ENV_FAIL" in out
    assert not any(ev.startswith("linux-tuned") for ev in rig.events)
    assert rig.events[-1] == "ecc"


def test_bare_fail_then_timeout_does_not_retire_linux(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A bare CoreMark miss followed by timeout leaves the Linux stage eligible."""
    real_bare = hw._bare_coremark_report

    def bare_miss_then_timeout(
        repo: Path,
        fd: int,
        board: str,
        variant: str,
        dataset: str,
        timeout: float,
        target: str,
        extra: list[str],
        vector: bool | None,
    ) -> Any:
        if variant == "bram-pgo" and dataset == "validation":
            raise TimeoutError("bare lost")
        report = real_bare(
            repo, fd, board, variant, dataset, timeout, target, extra, vector
        )
        if variant == "bram-pgo" and dataset == "performance":
            return replace(report, ticks=int(report.ticks * 1.1))
        return report

    monkeypatch.setattr(hw, "_bare_coremark_report", bare_miss_then_timeout)
    assert (
        rig.run(
            "--keep-going",
            "coremark",
            "ddr_ecc",
            default_path=True,
            explicit_baseline=False,
        )
        == 1
    )
    out = capsys.readouterr().out
    assert "coremark-bram-pgo: FAIL" in out
    assert "coremark-linux-pgo: PASS" in out


def test_linux_failure_scanner_escapes_and_splits() -> None:
    """Strip split terminal titles/colors before matching and clear on reset."""
    title = "\x1b]0;root@DEBUG: ~\x07"
    scanner = hw.LinuxFailureScanner()
    assert scanner.feed(title) is False
    for split in range(1, len(title)):
        scanner.reset()
        assert scanner.feed(title[:split]) is False
        assert scanner.feed(title[split:]) is False
        assert scanner.feed("\n") is False
    # An unterminated OSC title suppresses its own line only; a newline ends it.
    scanner.reset()
    assert scanner.feed("\x1b]0;root@DEBUG: ~") is False
    assert scanner.feed(" still title") is False
    assert scanner.feed("\nOops\n") is True
    # Color code split inside a failure marker still matches after cleaning.
    colored = "Oo\x1b[31mps"
    for split in range(1, len(colored)):
        scanner.reset()
        assert scanner.feed(colored[:split]) is False
        assert scanner.feed(colored[split:]) is True
    # Reset clears both pending text and prior match state.
    scanner.reset()
    assert scanner.feed("Oo") is False
    scanner.reset()
    assert scanner.feed("ps") is False
    assert scanner.matched is False


@pytest.mark.parametrize(
    "case",
    [
        "boot-osc-whole",
        "boot-osc-split",
        "boot-loop-timeout",
        "boot-to-finish-line",
        "finish-line-to-post-wait",
        "boot-to-coremark",
        "coremark-perf-to-validation",
        "healthy",
    ],
)
def test_linux_failure_scanner_splits_across_all_borders_and_timeouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Catch split Oo+ps across every Linux console reader border and timeout."""
    scanner = hw.LinuxFailureScanner()
    assert scanner.feed("Oo") is False
    assert scanner.feed("ps") is True
    scanner.reset()
    assert scanner.feed("Oo") is False and scanner.feed("k\n") is False
    hw._linux_console_scanner.reset()

    if case in (
        "boot-osc-whole",
        "boot-osc-split",
        "boot-loop-timeout",
        "boot-to-finish-line",
        "finish-line-to-post-wait",
    ):
        now = 0.0
        uart_chunks = (
            [b"\x1b]0;root@DEBUG: ~\x07\nREADY\n"]
            if case == "boot-osc-whole"
            else [b"\x1b]0;root@DE", b"BUG: ~\x07\nREADY\n"]
            if case == "boot-osc-split"
            else [b"Oo", b"ps"]
            if case == "boot-loop-timeout"
            else [b"FAIL_NOW Oo"]
            if case == "boot-to-finish-line"
            else [b"FAIL_NOW "]
        )
        grace_chunks = (
            [b"ps"]
            if case == "boot-to-finish-line"
            else [b"Oo"]
            if case == "finish-line-to-post-wait"
            else []
        )
        post_chunks = [b"ps\n"] if case == "finish-line-to-post-wait" else []

        def fake_popen(*_a: Any, **_kw: Any) -> Any:
            return SimpleNamespace(
                stdout=SimpleNamespace(fileno=lambda: 10),
                poll=lambda: 0,
                returncode=0,
                wait=lambda timeout=None: 0,
            )

        loader_sent = False
        in_grace = False
        in_post = False

        def fake_select(
            rlist: list[Any], *_a: Any
        ) -> tuple[list[int], list[int], list[int]]:
            nonlocal now
            if 10 in rlist and not loader_sent:
                return [10], [], []
            if uart_chunks or (in_grace and grace_chunks) or (in_post and post_chunks):
                return [5], [], []
            now += 1.0
            return [], [], []

        def fake_read(fd: int) -> bytes:
            nonlocal loader_sent, now
            if fd == 10:
                if loader_sent:
                    return b""
                loader_sent = True
                return f"{hw.LOAD_COMPLETE_SENTINEL}\n".encode()
            if in_post and post_chunks:
                return post_chunks.pop(0)
            if in_grace and grace_chunks:
                return grace_chunks.pop(0)
            if uart_chunks:
                return uart_chunks.pop(0)
            now += 1.0
            return b""

        real_finish = hw.finish_line
        real_read_for = hw.read_for_duration

        def wrap_finish(*a: Any, **kw: Any) -> str:
            nonlocal in_grace
            in_grace = True
            try:
                return real_finish(*a, **kw)
            finally:
                in_grace = False

        def wrap_post(*a: Any, **kw: Any) -> str:
            nonlocal in_post
            in_post = True
            try:
                return real_read_for(*a, **kw)
            finally:
                in_post = False

        monkeypatch.setattr(hw.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(hw.os, "set_blocking", lambda *_a: None)
        monkeypatch.setattr(hw, "drain", lambda *_a: None)
        monkeypatch.setattr(hw, "finish_loader", lambda *_a: None)
        monkeypatch.setattr(hw, "select", SimpleNamespace(select=fake_select))
        monkeypatch.setattr(hw, "read_available", fake_read)
        monkeypatch.setattr(hw, "finish_line", wrap_finish)
        monkeypatch.setattr(hw, "read_for_duration", wrap_post)
        monkeypatch.setattr(
            hw, "time", SimpleNamespace(monotonic=lambda: now, sleep=lambda _d: None)
        )
        stage = hw.UartStage(
            hw.LINUX_STAGE,
            success_done=lambda b: "READY" in b,
            failure_done=lambda b: "FAIL_NOW" in b,
            judge=(
                (lambda _b: (True, "ok"))
                if case in ("boot-osc-whole", "boot-osc-split")
                else (lambda b: (False, "oops" if "Oops" in b else "other"))
            ),
            failure_line_grace_s=1.0
            if case not in ("boot-loop-timeout", "boot-osc-whole", "boot-osc-split")
            else 0.0,
            failure_post_wait_s=(
                (lambda _b: 1.0) if case == "finish-line-to-post-wait" else None
            ),
        )
        res = hw.run_uart_stage(tmp_path, 5, "x3", stage, 5.0, [], "hw")
        if case in ("boot-osc-whole", "boot-osc-split"):
            assert res["status"] == "PASS"
            assert hw._linux_console_scanner.matched is False
        else:
            assert res["status"] == "FAIL"
            assert hw._linux_console_scanner.matched is True
        return

    binary = hw.LinuxCoreMark(
        "frost_coremark_o3", "e" * 64, _flags("o3"), "-DMEM_METHOD=MEM_STACK", "musl"
    )
    perf_body = "\n".join(
        [
            "2K performance run parameters for coremark.",
            "CoreMark Size    : 666",
            "Total ticks : 10000",
            "Total time (secs): 10.000000",
            "Iterations/Sec : 2000.000000",
            "Iterations : 20000",
            "Compiler version : GCC 15.3.0",
            f"Compiler flags : {_flags('o3')}",
            "Memory location : DDR (stack)",
            "seedcrc : 0xe9f5",
            "[0]crclist : 0xe714",
            "[0]crcmatrix : 0x1fd7",
            "[0]crcstate : 0x8e3a",
            "[0]crcfinal : 0xe714",
            "Correct operation validated. See README.md for run and reporting rules.",
        ]
    )
    pending: list[bytes] = []
    now = 0.0

    def send(_fd: int, command: str) -> None:
        tag = re.findall(r"CM_[0-9a-f]+", command)[0]
        path = command.split("sha256sum ")[1].split()[0]
        if case == "boot-to-coremark":
            pending.append(b"ps")
        elif case == "healthy":
            pending.extend(
                [
                    f"k\n{tag} begin\n{'e' * 64}  {path}\n{tag} start\n".encode(),
                    f"{perf_body}\n{tag} exit=0\n".encode(),
                ]
            )
        elif " 0 0 0x66 " in command:
            pending.extend(
                [
                    f"\n{tag} begin\n{'e' * 64}  {path}\n{tag} start\n".encode(),
                    f"{perf_body}\n{tag} exit=0\nOo".encode(),
                ]
            )
        else:
            pending.append(b"ps")

    def read(_fd: int, **_options: Any) -> bytes:
        nonlocal now
        data = pending.pop(0)
        if b"Total ticks" in data:
            now = 10.0
        elif (
            case in ("boot-to-coremark", "coremark-perf-to-validation")
            and data == b"ps"
        ):
            now = 60.0
        return data

    monkeypatch.setattr(hw, "send_uart_probe", send)
    monkeypatch.setattr(
        hw,
        "select",
        SimpleNamespace(select=lambda *_a: ([0], [], []) if pending else ([], [], [])),
    )
    monkeypatch.setattr(hw, "read_available", read)
    monkeypatch.setattr(hw, "time", SimpleNamespace(monotonic=lambda: now))
    if case in ("boot-to-coremark", "healthy"):
        hw._linux_console_scanner.feed("Oo")
    if case == "healthy":
        assert (
            hw._linux_coremark_report(-1, binary, "performance", 60.0, 20000).iterations
            == 20000
        )
        assert hw._linux_console_scanner.matched is False
        return
    if case == "coremark-perf-to-validation":
        assert (
            hw._linux_coremark_report(-1, binary, "performance", 60.0, 20000).iterations
            == 20000
        )
    with pytest.raises(ValueError, match=hw.LINUX_FAILURE_NOTE):
        hw._linux_coremark_report(-1, binary, "validation", 60.0, 20000)


def test_linux_coremark_cli_split_oops_fails_regression(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Split Oops across performance reply and validation read fails, never passes."""
    real_read = hw.read_available

    def read_with_split(fd: int, **options: Any) -> bytes:
        data = real_read(fd, **options)
        if data.endswith(b"=0\n") and rig.events[-1] == "linux-pgo-performance":
            return data + b"Oo"
        if rig.events[-1] == "linux-pgo-validation":
            return b"ps" + data
        return data

    monkeypatch.setattr(hw, "read_available", read_with_split)
    assert rig.run("--keep-going", "coremark", "ddr_ecc") == 1
    out = capsys.readouterr().out
    assert "REGRESSION FAIL" in out
    assert "coremark-linux-pgo-round-1: FAIL" in out
    assert hw.LINUX_FAILURE_NOTE in out
    for variant in ("linux-tuned", "linux-o3", "linux-o3-rvc"):
        assert f"coremark-{variant}-round-1: ENV_FAIL" in out
    assert rig.events[-1] == "ecc"
