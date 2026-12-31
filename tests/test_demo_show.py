#!/usr/bin/env python3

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

"""Unit tests for the demo build, the ray tracer's references, and frost-show.

Feed host-rendered pixels through the UART receivers. Check the progressive
display and require a complete frame and final measurements for both programs,
including when no picture can be drawn.
"""

import base64
import binascii
import fcntl
import functools
import os
import pty
import re
import select
import shlex
import shutil
import struct
import subprocess
import tempfile
import termios
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ci_sim_reuse import Checkout
from raytrace_uart import RENDERS, check_frame
from test_coremark_sweep import invalid_native_reports
from test_coremark_sweep import report as coremark_report

REPO_ROOT = Path(__file__).resolve().parents[1]
RAYTRACE_DIR = REPO_ROOT / "sw" / "apps" / "raytrace"
SHOW_CPP = REPO_ROOT / "demo" / "frost_show.cpp"
DEMO_SCRIPT = REPO_ROOT / "demo" / "run_demo.sh"


def _filelist_inputs(filelist: Path, visited: set[Path]) -> Iterator[Path]:
    if filelist in visited:
        return
    visited.add(filelist)
    yield filelist

    def resolve(path: str) -> Path:
        expanded = path.replace("$(ROOT)", str(REPO_ROOT))
        return (REPO_ROOT / "hw/sim/native" / expanded).resolve()

    lines = filelist.read_text(encoding="utf-8").splitlines()
    tokens = iter(
        shlex.split("\n".join(line.partition("//")[0] for line in lines), comments=True)
    )
    for token in tokens:
        if token == "-f":
            yield from _filelist_inputs(resolve(next(tokens)), visited)
        elif token.startswith("+incdir+"):
            yield from map(resolve, token.split("+")[2:])
        else:
            yield resolve(token)


def _makefile_inputs(
    directory: Path, goal: str, *assignments: str, exported_root: Path | None = None
) -> set[Path]:
    """Read Make's active inputs for a build without running its recipes."""
    env = {"PATH": os.environ.get("PATH", os.defpath)}
    if exported_root is not None:
        env["ROOT"] = str(exported_root)
    marker = "FROST_DEMO_MAKEFILES="
    # Keep MAKECMDGOALS as seen by include guards and select a probe recipe.
    query = (
        ".PHONY: frost-demo-makefiles\n"
        "frost-demo-makefiles:\n"
        f"\t@$(info {marker}$(MAKEFILE_LIST)) :\n"
    )
    command = [
        "make",
        "--no-print-directory",
        "-n",
        "-f",
        "Makefile",
        "--eval",
        query,
        f"MAKECMDGOALS={goal}",
        *assignments,
        "frost-demo-makefiles",
    ]
    result = subprocess.run(
        command,
        cwd=directory,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    invocation = f"{directory} {goal or 'default goal'} {' '.join(assignments)}"
    assert result.returncode == 0, f"{invocation}\n{result.stdout}\n{result.stderr}"
    lists = [
        line.removeprefix(marker).split()
        for line in result.stdout.splitlines()
        if line.startswith(marker)
    ]
    assert len(lists) == 1 and "Makefile" in lists[0], (invocation, result.stdout)
    return {(directory / path).resolve() for path in lists[0]}


def _demo_build_copies(dockerfile: Path) -> list[tuple[Path, Path]]:
    """Collect local COPY mappings before the demo's build commands."""
    copies: list[tuple[Path, Path]] = []
    for line in dockerfile.read_text(encoding="utf-8").splitlines():
        instruction, _, args = line.strip().partition(" ")
        if instruction == "RUN":
            break
        if instruction != "COPY":
            continue
        *sources, destination = shlex.split(args, comments=True)
        for pattern in sources:
            for source in REPO_ROOT.glob(pattern):
                target = Path("/src") / destination
                if source.is_file() and destination.endswith("/"):
                    target /= source.name
                copies.append((source, target))
    return copies


def test_demo_docker_stages_external_inputs(tmp_path: Path) -> None:
    """Check staging for the demo's filelist, Makefile and Python inputs."""
    dockerfile = REPO_ROOT / "demo/Dockerfile"
    copies = _demo_build_copies(dockerfile)
    rules = []
    dockerignore = dockerfile.with_suffix(".dockerignore")
    for line in dockerignore.read_text(encoding="utf-8").splitlines():
        rule = line.strip()
        if not rule or rule.startswith("#"):
            continue
        include = rule.startswith("!")
        pattern = rule.removeprefix("!").strip("/")
        matches = {REPO_ROOT} if pattern == "**" else set(REPO_ROOT.glob(pattern))
        rules.append((matches, include))

    checkout = Checkout(REPO_ROOT)
    modules = {
        REPO_ROOT / path
        for path in checkout.closure(["sw/apps/compile_app.py"], imports_only=True)
    }
    assert REPO_ROOT / "fpga/common/zvvm.py" in modules
    native = REPO_ROOT / "hw/sim/native"
    # rvy_options.mk runs this helper while Make reads the model options.
    includes = {REPO_ROOT / "tests/sim_rvy.py"}
    for threads in (1, 4, 8):
        includes |= _makefile_inputs(
            native,
            "build",
            f"THREADS={threads}",
            "ASSERTIONS=1",
            "SAVABLE=0",
            "PORTABLE=1",
            "STATIC_RUNTIME=1",
            f"SIM_BUILD={tmp_path / 'sim_build'}",
        )
    assert REPO_ROOT / "hw/sim/rvy_options.mk" in includes
    for app, tier, *options in (
        ("hello_world", "bram"),
        ("hello_world", "ddr"),
        ("coremark", "bram"),
        ("coremark", "ddr"),
        ("raytrace", "bram", "RAYTRACE_SIZE=full"),
        ("raytrace", "bram", "RAYTRACE_SIZE=small"),
    ):
        directory = REPO_ROOT / "sw/apps" / app
        # stage-app forwards ROOT and its Make assignments to compile_app.py.
        assignments = (f"APP={app}", f"MEM_CONFIG={tier}", *options)
        includes |= _makefile_inputs(native, "stage-app", *assignments)
        for goal in ("clean", ""):
            includes |= _makefile_inputs(
                directory, goal, *assignments, exported_root=REPO_ROOT
            )
    filelist_inputs = set(_filelist_inputs(REPO_ROOT / "hw/rtl/frost.f", set()))
    inputs = filelist_inputs | includes | modules
    for source in sorted(inputs):
        assert source.is_relative_to(REPO_ROOT), (
            f"Build input outside checkout: {source}"
        )
        relative = source.relative_to(REPO_ROOT)
        assert source.exists(), f"Missing build input {relative}"
        source_and_parents = {source, *source.parents}
        # Docker applies the last matching rule for the file or an ancestor.
        assert next(
            (
                include
                for matches, include in reversed(rules)
                if matches & source_and_parents
            ),
            True,
        ), f"{relative} is excluded by demo/Dockerfile.dockerignore"
        expected = Path("/src") / relative
        assert any(
            source.is_relative_to(copied)
            and target / source.relative_to(copied) == expected
            for copied, target in copies
        ), f"{relative} is not copied to {expected} by demo/Dockerfile"


def _compiler(names: tuple[str, ...]) -> str:
    for name in names:
        path = shutil.which(name)
        if path:
            return path
    pytest.skip(f"no host compiler among {names}")


def _references() -> list[tuple[int, int, int, int]]:
    text = (RAYTRACE_DIR / "raytrace.c").read_text(encoding="utf-8")
    entries = re.findall(r"\{(\d+), (\d+), (\d+), 0x([0-9a-f]{8})u\}", text)
    return [(int(w), int(h), int(s), int(c, 16)) for w, h, s, c in entries]


def test_raytrace_makefile_sizes_have_references() -> None:
    """Every size the Makefile offers has a reference CRC in raytrace.c."""
    makefile = (RAYTRACE_DIR / "Makefile").read_text(encoding="utf-8")
    sizes = {
        (int(w), int(h), int(s))
        for w, h, s in re.findall(
            r"-DRT_WIDTH=(\d+) -DRT_HEIGHT=(\d+) -DRT_SAMPLES=(\d+)", makefile
        )
    }
    assert len(sizes) == 2
    assert sizes == {(w, h, s) for w, h, s, _ in _references()}


@functools.cache
def _picture_lines(size: str) -> tuple[str, ...]:
    """Encode the host reference PPM using the guest's two passes."""
    width, height, crc = RENDERS[size]
    cc = _compiler(("cc", "gcc", "clang"))
    with tempfile.TemporaryDirectory() as tmp:
        binary = Path(tmp) / "host_reference"
        ppm = Path(tmp) / "frame.ppm"
        subprocess.run(
            [cc, "-O2", "-o", str(binary), str(RAYTRACE_DIR / "host_reference.c")],
            check=True,
        )
        out = subprocess.run(
            [str(binary), str(width), str(height), "1", str(ppm)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert out.strip().endswith(f"0x{crc:08x}"), out
        header = f"P6\n{width} {height}\n255\n".encode()
        rgb = ppm.read_bytes().removeprefix(header)
        assert len(rgb) == 3 * width * height

    lines = [f"FROST ray tracer {width}x{height}"]
    for kind, stride in (("C", 4), ("P", 1)):
        for y in range(0, height, stride):
            row = rgb[3 * width * y : 3 * width * (y + 1)]
            pixels = b"".join(row[i : i + 3] for i in range(0, len(row), 3 * stride))
            lines.append(f"{kind}{y:02d} {base64.b64encode(pixels).decode()}")
    lines.extend([f"Frame CRC-32 {crc:#010x} matches the reference.", "<<PASS>>"])
    return tuple(lines)


def test_raytrace_references_match_host_build() -> None:
    """The guest, rendered pixels and receiver must agree with both fixed answers."""
    assert set(_references()) == {(w, h, 1, crc) for w, h, crc in RENDERS.values()}
    for size in RENDERS:
        check_frame("\r\n".join(_picture_lines(size)).encode(), size)


def test_raytrace_uses_uart_checker() -> None:
    """The registered program must run the receiver on each simulator invocation."""
    from test_run_cocotb import TEST_REGISTRY

    assert TEST_REGISTRY["raytrace"].python_test_module == check_frame.__module__


@pytest.fixture(scope="module")
def frost_show(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Compile frost-show for the host."""
    cxx = _compiler(("c++", "g++", "clang++"))
    out = tmp_path_factory.mktemp("frost_show") / "frost-show"
    subprocess.run(
        [
            cxx,
            "-std=c++17",
            "-O1",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-o",
            str(out),
            str(SHOW_CPP),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return out


STUB_RUNNER = """#!/usr/bin/env bash
mem=""; stats=""; regions=""
while [ $# -gt 0 ]; do
    case "$1" in
        --mem-dir) mem="$2"; shift 2 ;;
        --stats) stats="$2"; shift 2 ;;
        --regions) regions="$2"; shift 2 ;;
        *) shift ;;
    esac
done
cat "$mem/uart.txt"
# Like frost-native: region counters only when asked for them with --regions.
if [ -n "$stats" ]; then
    if [ -n "$regions" ]; then cat "$mem/stats.txt" > "$stats"; else cat "$mem/stats_plain.txt" > "$stats"; fi
fi
exit "$(cat "$mem/exit_code")"
"""


def _stats_line(
    cycle: int, final: bool = False, region: tuple[int, ...] | None = None
) -> str:
    """Return one --stats line.

    region is (cycles, instructions, branches, mispredicts, reorder-buffer
    occupancy sum, retired0, retired1, retired2) of the counted region.
    """
    prefix = "rob_depth=32 "
    if region is not None:
        names = (
            "cycles instructions branches mispredicts rob_occupancy_sum "
            "retired0 retired1 retired2"
        ).split()
        prefix = (
            " ".join(f"region_{n}={v}" for n, v in zip(names, region, strict=True))
            + " rob_depth=32 "
        )
    return (
        prefix + f"cycle={cycle} instructions={cycle * 9 // 10} branches={cycle // 10} "
        f"mispredicts={cycle // 200} "
        f"rob_occupancy_sum={cycle * 20} retired0={cycle * 4 // 10} retired1={cycle * 3 // 10} "
        f"retired2={cycle * 3 // 10} uart_bytes=0"
        + (" final=1" if final else "")
        + "\n"
    )


COREMARK_OK = ("\n" + coremark_report(iterations=3, ticks=660000)).replace("\n", "\r\n")
COREMARK_ONE_ITERATION = ("\n" + coremark_report(ticks=213390)).replace("\n", "\r\n")


def _stage(
    root: Path,
    raytrace_ok: bool = True,
    full: bool = False,
    coremark: str = COREMARK_OK,
    coremark_exit: int = 0,
    cycles_region_mismatch: bool = False,
    regions_file: bool = True,
) -> tuple[Path, Path]:
    bin_dir = root / "bin"
    apps = root / "apps"
    bin_dir.mkdir(parents=True)
    runner = bin_dir / "frost-native-t4"
    runner.write_text(STUB_RUNNER, encoding="utf-8")
    runner.chmod(0o755)

    # The native stop marker normally ends the stream before its line ending.
    lines = list(_picture_lines("full" if full else "small"))
    if not raytrace_ok:
        lines[-2:] = [
            "Frame CRC-32 0x12345678 does not match the reference 0xfce9da14.",
            "<<FAIL>>",
        ]
    ticks = re.search(r"Total ticks\s*:\s*(\d+)", coremark)
    # Counted regions: the rendering (without start-up and sending) and CoreMark's
    # timed loop, whose cycles are the ticks the program reports.
    render_region = (300000, 240000, 20000, 400, 24 * 300000, 150000, 60000, 90000)
    timed_loop = int(ticks.group(1)) if ticks else 660000
    if cycles_region_mismatch:
        timed_loop += 7
    instructions = timed_loop * 91 // 100
    dual = timed_loop * 33 // 100
    coremark_region = (
        timed_loop,
        instructions,
        50000,
        1000,
        18 * timed_loop,
        timed_loop - instructions + dual,
        instructions - 2 * dual,
        dual,
    )
    for name, uart, code, cycles, region in (
        (
            "raytrace_bram" if full else "raytrace_small_bram",
            "\r\n".join(lines),
            0 if raytrace_ok else 1,
            400000,
            render_region,
        ),
        ("coremark_bram", coremark, coremark_exit, 770000, coremark_region),
    ):
        d = apps / name
        d.mkdir(parents=True)
        (d / "uart.txt").write_text(uart, encoding="utf-8")
        if regions_file:
            (d / "regions.txt").write_text(
                "start 0x4\nend 0x8\nrob_depth 32\n", encoding="utf-8"
            )
        (d / "stats_plain.txt").write_text(
            _stats_line(cycles // 2) + _stats_line(cycles, final=True), encoding="utf-8"
        )
        (d / "stats.txt").write_text(
            _stats_line(cycles // 2) + _stats_line(cycles, final=True, region=region),
            encoding="utf-8",
        )
        (d / "exit_code").write_text(f"{code}\n", encoding="utf-8")
    return bin_dir, apps


def _run_show(
    frost_show: Path, bin_dir: Path, apps: Path
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["NO_COLOR"] = "1"
    return subprocess.run(
        [
            str(frost_show),
            "--quick",
            "--threads",
            "4",
            "--bin-dir",
            str(bin_dir),
            "--apps-dir",
            str(apps),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _run_quick(
    frost_show: Path, bin_dir: Path, apps: Path, mode: str
) -> tuple[int, str]:
    """Run with plain output, a live canvas or no room for a picture."""
    if mode == "pipe":
        proc = _run_show(frost_show, bin_dir, apps)
        return proc.returncode, proc.stdout
    rc, data = _run_pty(
        _show_cmd(frost_show, bin_dir, apps, "--quick", "--truecolor"),
        _show_env(),
        cols=80 if mode == "canvas" else 24,
        rows=40,
    )
    return rc, _flat(data.decode())


def test_frost_show_presents_both_programs(frost_show: Path, tmp_path: Path) -> None:
    """Plain output: picture, CoreMark figures from the ticks, the table, no markers."""
    bin_dir, apps = _stage(tmp_path)
    proc = _run_show(frost_show, bin_dir, apps)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = proc.stdout
    assert "\x1b" not in out
    assert "Above: 24 x 12 pixels, 360,000 instructions (about 30,000 a row)" in out
    assert "in 400,000 clock cycles, checksum verified." in out
    assert "clock cycles, checksum verified." in out
    assert "3 iterations, every CRC correct (validated by CoreMark)" in out
    assert "660,000 clock cycles, 220,000 per iteration" in out
    # The table counts the regions, not the whole runs; the caption keeps the totals.
    assert re.search(r"Instructions\s+240,000\s+600,600", out)
    assert re.search(r"Clock cycles\s+300,000\s+660,000", out)
    assert re.search(r"Instructions per cycle\s+0\.80\s+0\.91", out)
    assert re.search(r"Cycles retiring 2 instructions\s+30%\s+33%", out)
    assert re.search(r"Average reorder-buffer entries \(of 32\)\s+24\.0\s+18\.0", out)
    assert re.search(r"Branches predicted correctly\s+98\.0%\s+98\.0%", out)
    flat = " ".join(out.split())
    assert "Counted while rendering and inside CoreMark's timed loop;" in flat
    assert "start-up and character output are left out" in flat
    assert "published CoreMark scores are in its README" in out
    assert "CoreMark/MHz" not in out
    assert "Both programs verified their own results." in out
    for marker in ("<<PASS>>", "Total ticks", "10000 Hz", "seedcrc"):
        assert marker not in out
    assert max(len(line) for line in out.splitlines()) <= 80
    # Each text row combines two final rows. The preview adds no plain text.
    picture = [
        line for line in out.splitlines() if re.fullmatch(r" +[ .,:;=+*%#@]{24}", line)
    ]
    assert len(picture) == 6


@pytest.mark.parametrize(
    "damage",
    (
        "no_header wrong_size other_render header_suffix second_header "
        "missing_preview bad_preview preview_pixel preview_only "
        "missing_row repeated_row duplicate_label wrong_order nondigit separator "
        "out_of_range short_row long_row invalid_base64 padding embedded_cr "
        "changed_pixel changed_pixel_and_crc wrong_crc missing_pass extra_row"
    ).split(),
)
@pytest.mark.parametrize("mode", ["pipe", "canvas", "too_narrow"])
def test_reject_damaged_picture(
    frost_show: Path, tmp_path: Path, damage: str, mode: str
) -> None:
    """Both receivers reject damaged bytes even when the process exits cleanly."""
    lines = list(_picture_lines("small"))
    first = next(i for i, line in enumerate(lines) if line.startswith("P00 "))
    row = first + 1  # No pixel of this row appeared in the preview.
    if damage == "no_header":
        del lines[0]
    elif damage == "wrong_size":
        lines[0] = "FROST ray tracer 76x44"
    elif damage == "other_render":
        lines = list(_picture_lines("full"))
    elif damage == "header_suffix":
        lines[0] += "?"
    elif damage == "second_header":
        lines.insert(1, lines[0])
    elif damage == "missing_preview":
        del lines[1]
    elif damage == "bad_preview":
        lines[1] = lines[1][:-1] + "!"
    elif damage == "preview_pixel":
        lines[1] = "C00 AAAA" + lines[1][8:]
    elif damage == "preview_only":
        del lines[first:-2]
    elif damage == "missing_row":
        del lines[row]
    elif damage == "repeated_row":
        lines.insert(row, lines[row])
    elif damage == "duplicate_label":
        lines[row] = "P00" + lines[row][3:]
    elif damage == "wrong_order":
        lines[row], lines[row + 1] = lines[row + 1], lines[row]
    elif damage == "nondigit":
        lines[first] = "Px0" + lines[first][3:]
    elif damage == "separator":
        lines[row] = "P01:" + lines[row][4:]
    elif damage == "out_of_range":
        lines.insert(row, "P12" + lines[row][3:])
    elif damage == "short_row":
        lines[row] = lines[row][:-1]
    elif damage == "long_row":
        lines[row] += "AAAA"
    elif damage == "invalid_base64":
        # 'A' encodes zero. Silently substituting zero would keep the same CRC.
        i = next(i for i in range(first, len(lines) - 2) if "A" in lines[i])
        lines[i] = lines[i].replace("A", "!", 1)
    elif damage == "padding":
        lines[row] = lines[row][:-1] + "="
    elif damage == "embedded_cr":
        lines[row] = lines[row][:7] + "\r" + lines[row][7:]
    elif damage in ("changed_pixel", "changed_pixel_and_crc"):
        lines[row] = "P01 AAAA" + lines[row][8:]
        if damage == "changed_pixel_and_crc":
            rgb = b"".join(base64.b64decode(line[4:]) for line in lines[first:-2])
            lines[-2] = (
                f"Frame CRC-32 {binascii.crc32(rgb):#010x} matches the reference."
            )
    elif damage == "wrong_crc":
        lines[-2] = lines[-2].replace("fce9da14", "12345678")
    elif damage == "missing_pass":
        lines.pop()
    elif damage == "extra_row":
        lines.append(lines[row])
    uart = "\r\n".join(lines).encode()
    with pytest.raises(ValueError):
        check_frame(uart, "small")

    bin_dir, apps = _stage(tmp_path)
    (apps / "raytrace_small_bram" / "uart.txt").write_bytes(uart)
    rc, out = _run_quick(frost_show, bin_dir, apps, mode)
    assert rc == 1, out
    assert "checksum verified" not in out
    assert "What the core did" not in out


@pytest.mark.parametrize("app", ["raytrace_small_bram", "coremark_bram"])
@pytest.mark.parametrize("mode", ["pipe", "too_narrow"])
@pytest.mark.parametrize(
    "damage",
    (
        "empty no_final zero_final duplicate_final truncated no_region missing_field "
        "empty_region no_cycles no_work no_retirement no_branches no_occupancy "
        "bad_number negative overflow duplicate_field"
    ).split(),
)
def test_require_final_region_activity(
    frost_show: Path, tmp_path: Path, app: str, mode: str, damage: str
) -> None:
    """A progress sample or an incomplete final measurement cannot fill the table."""
    bin_dir, apps = _stage(tmp_path)
    stats = apps / app / "stats.txt"
    final = stats.read_text().splitlines(keepends=True)[-1]
    progress = final.replace(" final=1", "")
    broken = {
        "no_final": progress,
        "zero_final": final.replace("final=1", "final=0"),
        "duplicate_final": final + final,
        "truncated": final.rstrip(),
        "no_region": final[final.index("rob_depth=") :],
        "missing_field": re.sub(r"region_retired2=\d+ ", "", final),
        "empty_region": re.sub(r"(region_\w+)=\d+", r"\1=0", final),
        "no_cycles": re.sub(r"region_cycles=\d+", "region_cycles=0", final),
        "no_work": re.sub(r"region_instructions=\d+", "region_instructions=0", final),
        "no_retirement": re.sub(r"(region_retired[12])=\d+", r"\1=0", final),
        "no_branches": re.sub(r"region_branches=\d+", "region_branches=0", final),
        "no_occupancy": re.sub(
            r"region_rob_occupancy_sum=\d+", "region_rob_occupancy_sum=0", final
        ),
        "bad_number": final.replace("region_cycles=", "region_cycles=1x"),
        "negative": final.replace("region_instructions=", "region_instructions=-"),
        "overflow": final.replace(
            "region_branches=", "region_branches=18446744073709551616"
        ),
        "duplicate_field": "region_cycles=0 " + final,
    }
    stats.write_text("" if damage == "empty" else progress + broken[damage])
    rc, out = _run_quick(frost_show, bin_dir, apps, mode)
    assert rc == 1, out
    assert "What the core did" not in out
    assert "Both programs verified" not in out
    if app == "coremark_bram":
        assert "checksum verified" in out
        assert "every CRC correct" not in out
    else:
        assert "checksum verified" not in out


@pytest.mark.parametrize("app", ["raytrace_small_bram", "coremark_bram"])
@pytest.mark.parametrize(
    "defect", ["no_pass", "no_final", "duplicate_final", "corrupt_final", "trap"]
)
def test_demo_rejects_incomplete_runs(
    frost_show: Path, tmp_path: Path, app: str, defect: str
) -> None:
    """A zero exit needs a final guest verdict and exactly one final sample."""
    bin_dir, apps = _stage(tmp_path)
    stats = apps / app / "stats.txt"
    if defect in ("no_pass", "trap"):
        uart = apps / app / "uart.txt"
        text = uart.read_bytes()
        uart.write_bytes(
            text.replace(b"<<PASS>>", b"")
            if defect == "no_pass"
            else b"<<TRAP>>\r\n" + text
        )
    elif defect == "no_final":
        stats.write_bytes(stats.read_bytes().replace(b"final=1", b"final=0"))
    elif defect == "corrupt_final":
        stats.write_bytes(stats.read_bytes().replace(b"final=1", b"final=1junk"))
    else:
        stats.write_bytes(stats.read_bytes() * 2)
    proc = _run_show(frost_show, bin_dir, apps)
    assert proc.returncode != 0
    assert "Both programs verified" not in proc.stdout


def test_coremark_column_cycles_are_the_reported_iteration_cycles(
    frost_show: Path, tmp_path: Path
) -> None:
    """The table's CoreMark cycles are the number the program itself reports."""
    bin_dir, apps = _stage(tmp_path, coremark=COREMARK_ONE_ITERATION)
    proc = _run_show(frost_show, bin_dir, apps)
    assert proc.returncode == 0, proc.stdout
    out = proc.stdout
    assert "213,390 clock cycles for this first iteration, from a cold start" in out
    assert re.search(r"Clock cycles\s+300,000\s+213,390\b", out)
    # A table that disagrees with the program's own count is a failed run.
    bin_dir, apps = _stage(
        tmp_path / "bad", coremark=COREMARK_ONE_ITERATION, cycles_region_mismatch=True
    )
    proc = _run_show(frost_show, bin_dir, apps)
    assert proc.returncode == 1
    assert "213,397" in proc.stdout and "213,390" in proc.stdout
    assert "every CRC correct" not in proc.stdout


def test_no_regions_file_means_no_table_rather_than_whole_run_counters(
    frost_show: Path, tmp_path: Path
) -> None:
    """A program staged without regions never gets whole-run counters under the caption."""
    bin_dir, apps = _stage(tmp_path, regions_file=False)
    proc = _run_show(frost_show, bin_dir, apps)
    assert proc.returncode == 1, proc.stdout
    flat = " ".join(proc.stdout.split())
    assert "did not report the cycles of its counted region" in flat
    assert "What the core did" not in proc.stdout


def test_presenter_asks_the_simulator_for_the_regions(
    frost_show: Path, tmp_path: Path
) -> None:
    """With a regions file present the presenter passes it, or the stub gives no counters."""
    bin_dir, apps = _stage(tmp_path)
    proc = _run_show(frost_show, bin_dir, apps)
    assert proc.returncode == 0, proc.stdout
    assert "What the core did" in proc.stdout


def test_frost_show_fails_with_one_sentence(frost_show: Path, tmp_path: Path) -> None:
    """A failed self-check ends the run with status 1 and one plain sentence."""
    bin_dir, apps = _stage(tmp_path, raytrace_ok=False)
    proc = _run_show(frost_show, bin_dir, apps)
    assert proc.returncode == 1
    last = proc.stdout.strip().splitlines()[-1]
    assert last == "The ray tracer's picture did not match its reference checksum."
    assert "CRC correct" not in proc.stdout


def test_run_demo_default_runs_frost_show(tmp_path: Path) -> None:
    """run_demo.sh starts frost-show by default and keeps --raw and --app unfiltered."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    show = bin_dir / "frost-show"
    show.write_text('#!/usr/bin/env bash\necho "show:$*"\n', encoding="utf-8")
    show.chmod(0o755)
    env = dict(os.environ)
    env["FROST_DEMO_ROOT"] = str(tmp_path)
    env.pop("FROST_THREADS", None)

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(DEMO_SCRIPT), *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    proc = run("--threads", "1", "--quick", "--color", "256")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith("show:")
    assert "--threads 1" in proc.stdout
    assert "--color 256" in proc.stdout
    assert proc.stdout.rstrip().endswith("--quick")
    assert f"--apps-dir {tmp_path}/apps" in proc.stdout

    proc = run("--full")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.rstrip().endswith("--full")
    assert run("--quick", "--full").returncode == 2
    assert run("--full", "--raw").returncode == 2
    assert run("--quick", "--app", "coremark").returncode == 2
    assert run("--mem-config", "ddr").returncode == 2
    assert run("--color", "sepia").returncode == 2
    for bad_threads in ("0", "00", "000", "1x", ""):
        assert run("--threads", bad_threads).returncode == 2
    for requested, selected in (
        ("08", "8"),
        ("6", "4"),
        ("9223372036854775808", "8"),
    ):
        proc = run("--threads", requested)
        assert proc.returncode == 0, proc.stderr
        assert proc.stderr == ""
        assert f"--threads {selected}" in proc.stdout
    # Without a request the CPU limit decides. A limit beyond the shell's
    # integers is ignored, so the eight processors reported here select four.
    nproc = tmp_path / "tools" / "nproc"
    nproc.parent.mkdir()
    nproc.write_text("#!/usr/bin/env bash\necho 8\n", encoding="utf-8")
    nproc.chmod(0o755)
    cpu_max = tmp_path / "cpu.max"
    env["PATH"] = f"{nproc.parent}{os.pathsep}{env['PATH']}"
    env["FROST_CGROUP_CPU_MAX"] = str(cpu_max)
    for limit, selected in (
        ("max 100000", "4"),
        ("200000 100000", "1"),
        ("9223372036854775808 100000", "4"),
        ("800000 18446744073709551616", "4"),
    ):
        cpu_max.write_text(f"{limit}\n", encoding="utf-8")
        proc = run()
        assert proc.returncode == 0, proc.stderr
        assert f"--threads {selected}" in proc.stdout
    for flag, mode in (("--truecolor", "truecolor"), ("--256", "256")):
        proc = run(flag)
        assert proc.returncode == 0, proc.stderr
        assert f"--color {mode}" in proc.stdout


def _run_pty(
    cmd: list[str],
    env: dict[str, str],
    cols: int,
    rows: int,
    timeout: float = 60.0,
    stdin_null: bool = False,
    termios_log: list[tuple[list[Any], list[Any]]] | None = None,
) -> tuple[int, bytes]:
    """Run a command with a pseudo-terminal of a given size as stdin and stdout.

    stdin_null gives the command /dev/null as stdin instead. termios_log receives the terminal's modes
    before and after the run.
    """
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    before = termios.tcgetattr(slave)
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL if stdin_null else slave,
        stdout=slave,
        stderr=slave,
        env=env,
        close_fds=True,
    )
    data = b""
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            if not select.select([master], [], [], 0.05)[0]:
                if proc.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            data += chunk
        proc.wait(timeout=max(1.0, deadline - time.monotonic()))
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if termios_log is not None:
            termios_log.append((before, termios.tcgetattr(slave)))
        os.close(slave)
        os.close(master)
    return proc.returncode, data


def _widest_row(data: bytes) -> int:
    r"""Return the highest column a terminal's cursor reaches replaying the output.

    Escape sequences move or style but do not print; \r and \n return to column 0.
    A result above the terminal's width means a line wrapped.
    """
    text = data.decode("utf-8", errors="replace")
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    text = re.sub(r"\x1bP.*?\x1b\\", "", text, flags=re.S)
    widest = col = 0
    for ch in text:
        if ch in "\r\n":
            col = 0
        elif ch >= " ":
            col += 1
            widest = max(widest, col)
    return widest


def _show_env(**extra: str | None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "COLORTERM")}
    env["TERM"] = "xterm-256color"
    for key, value in extra.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


def _show_cmd(frost_show: Path, bin_dir: Path, apps: Path, *flags: str) -> list[str]:
    return [
        str(frost_show),
        "--threads",
        "4",
        "--bin-dir",
        str(bin_dir),
        "--apps-dir",
        str(apps),
        *flags,
    ]


@pytest.mark.parametrize("cols", [80, 60, 45, 39])
def test_output_never_wraps_on_narrow_terminals(
    frost_show: Path, tmp_path: Path, cols: int
) -> None:
    """The picture is scaled down to fit and no line of output wraps."""
    bin_dir, apps = _stage(tmp_path, full=True)
    rc, data = _run_pty(
        _show_cmd(frost_show, bin_dir, apps, "--color", "256"),
        _show_env(),
        cols=cols,
        rows=50,
    )
    out = data.decode("utf-8", errors="replace")
    assert rc == 0, out
    assert "Both programs verified their own" in " ".join(out.split())
    assert _widest_row(data) <= cols, (cols, _widest_row(data))
    assert "▀" in out


def test_too_narrow_terminal_gets_one_sentence_not_a_picture(
    frost_show: Path, tmp_path: Path
) -> None:
    """Below the least width the picture can be drawn at, say so instead."""
    bin_dir, apps = _stage(tmp_path, full=True)
    rc, data = _run_pty(
        _show_cmd(frost_show, bin_dir, apps, "--color", "256"),
        _show_env(),
        cols=30,
        rows=50,
    )
    out = data.decode("utf-8", errors="replace")
    assert rc == 0, out
    assert "▀" not in out
    flat = " ".join(re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", out).split())
    assert "needs a terminal at least 39 columns wide" in flat
    assert _widest_row(data) <= 30


COREMARK_VARIANTS = {
    "exit_status": (COREMARK_OK, 1),
    "trailing_fail": (COREMARK_OK + "<<FAIL>>\r\n", 0),
    "trailing_data": (COREMARK_OK + "still running\r\n", 0),
    "partial_cr": (COREMARK_OK[:-1], 0),
    "doubled_cr": (COREMARK_OK[:-1] + "\r\n", 0),
    "duplicate": (COREMARK_OK + "<<PASS>>", 0),
    "substring": (COREMARK_OK.replace("<<PASS>>", "embedded<<PASS>>"), 0),
    "fail_marker": (COREMARK_OK.replace("<<PASS>>", "<<FAIL>>"), 0),
    "wrong_crc": (COREMARK_OK.replace("0x1fd7", "0x1fd8"), 0),
    "missing_crc": (COREMARK_OK.replace("[0]crcstate : 0x8e3a\r\n", ""), 0),
    "not_validated": (COREMARK_OK.replace("Correct operation validated.", "Done."), 0),
    "corrupt_validation_line": (
        COREMARK_OK.replace("reporting rules.", "reporting rulez."),
        0,
    ),
    "partial_ticks": (COREMARK_OK.replace("660000", "660000?"), 0),
    "error_text": (COREMARK_OK.replace("<<PASS>>", "ERROR! crclist\r\n<<PASS>>"), 0),
    **{name: (log, 0) for name, log in invalid_native_reports(COREMARK_OK).items()},
}


@pytest.mark.parametrize("variant", sorted(COREMARK_VARIANTS))
def test_coremark_success_needs_clean_exit_marker_and_crcs(
    frost_show: Path, tmp_path: Path, variant: str
) -> None:
    """Success requires a clean exit, matching startup banner, and terminal verdict."""
    text, code = COREMARK_VARIANTS[variant]
    bin_dir, apps = _stage(tmp_path, coremark=text, coremark_exit=code)
    proc = _run_show(frost_show, bin_dir, apps)
    assert proc.returncode == 1, proc.stdout
    assert "every CRC correct" not in proc.stdout
    assert "Both programs verified" not in proc.stdout
    last = proc.stdout.strip().splitlines()[-1]
    assert "CoreMark" in last and "failed" in last or "stopped" in last, last


@pytest.mark.parametrize(
    "case",
    [
        {"TERM": "unknown"},
        {"TERM": "dumb"},
        {"TERM": ""},
        {"TERM": None},
        {"TERM": "tty33"},
        {"NO_COLOR": "1"},
    ],
    ids=[
        "term_unknown",
        "term_dumb",
        "term_empty",
        "term_unset",
        "term_tty33",
        "no_color",
    ],
)
def test_line_only_and_no_color_terminals_get_no_escape_sequences(
    frost_show: Path, tmp_path: Path, case: dict[str, str | None]
) -> None:
    """No cursor movement, erase or color reaches a line-only terminal or NO_COLOR."""
    bin_dir, apps = _stage(tmp_path, full=True)
    rc, data = _run_pty(
        _show_cmd(frost_show, bin_dir, apps),
        _show_env(**case),
        cols=80,
        rows=50,
    )
    out = data.decode("utf-8", errors="replace")
    assert rc == 0, out
    assert "\x1b" not in out, repr(out[:300])
    assert "Both programs verified their own results." in out
    assert _widest_row(data) <= 80


def _color_run(
    frost_show: Path,
    tmp_path: Path,
    *flags: str,
    env: dict[str, str] | None = None,
    stdin_null: bool = False,
    termios_log: list[tuple[list[Any], list[Any]]] | None = None,
) -> tuple[int, str]:
    bin_dir, apps = _stage(tmp_path, full=True)
    rc, data = _run_pty(
        _show_cmd(frost_show, bin_dir, apps, *flags),
        env if env is not None else _show_env(),
        cols=80,
        rows=50,
        stdin_null=stdin_null,
        termios_log=termios_log,
    )
    out = data.decode("utf-8", errors="replace")
    assert rc == 0, out
    return rc, out


def test_color_comes_from_the_colorterm_variable(
    frost_show: Path, tmp_path: Path
) -> None:
    """COLORTERM=truecolor gives 24-bit color without asking the terminal."""
    _, out = _color_run(frost_show, tmp_path, env=_show_env(COLORTERM="truecolor"))
    assert "38;2;202;90;125m" in out
    assert "38;5;" not in out
    assert "\x1bP$q" not in out


def test_color_comes_from_a_direct_color_term(frost_show: Path, tmp_path: Path) -> None:
    """A TERM that names direct color gives 24-bit color."""
    _, out = _color_run(frost_show, tmp_path, env=_show_env(TERM="xterm-direct"))
    assert "38;2;202;90;125m" in out
    assert "\x1bP$q" not in out


def test_explicit_flags_beat_the_environment(frost_show: Path, tmp_path: Path) -> None:
    """--256 and --truecolor decide before COLORTERM and before any query."""
    _, out = _color_run(
        frost_show, tmp_path, "--256", env=_show_env(COLORTERM="truecolor")
    )
    assert "38;5;" in out and "38;2;" not in out
    _, out = _color_run(frost_show, tmp_path / "b", "--truecolor")
    assert "38;2;202;90;125m" in out and "\x1bP$q" not in out


def test_256_colors_are_the_nearest_palette_color(
    frost_show: Path, tmp_path: Path
) -> None:
    """A flat area is one palette color: no dither pattern."""
    _, out = _color_run(frost_show, tmp_path, "--256")
    # The first 4x4 preview block is a single color across both text rows.
    rows = re.findall(r"\x1b\[\d+A\x1b\[K(.*?)\r", out)
    assert rows[0] == rows[1]
    assert re.match(r" *\x1b\[38;5;(\d+)m\x1b\[48;5;\1m▀{4}", rows[0])
    # Each preview text row is redrawn once per final pixel row it contains.
    assert len(rows) == 22 + 44
    assert rows[0] != rows[22]


HINT = "256 colors here; for full color use -e COLORTERM=truecolor or --truecolor"


def _flat(out: str) -> str:
    return " ".join(re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", out).split())


def test_fallback_to_256_colors_says_so(frost_show: Path, tmp_path: Path) -> None:
    """The 256-color fallback on a terminal prints one line on how to get full color."""
    _, out = _color_run(frost_show, tmp_path)
    assert "38;5;" in out
    assert _flat(out).count(HINT) == 1
    # One physical line at 80 columns, never wrapped.
    assert any(
        HINT in re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", ln) for ln in out.split("\r\n")
    )


def test_no_fallback_line_otherwise(frost_show: Path, tmp_path: Path) -> None:
    """No such line in full color, when a mode is forced, in plain mode or in a pipe."""
    cases = [
        ("truecolor", ("--color", "auto"), _show_env(COLORTERM="truecolor")),
        ("forced", ("--256",), _show_env()),
        ("no_color", (), _show_env(NO_COLOR="1")),
        ("unknown", (), _show_env(TERM="unknown")),
    ]
    for name, flags, env in cases:
        _, out = _color_run(frost_show, tmp_path / name, *flags, env=env)
        assert HINT not in _flat(out), name
    bin_dir, apps = _stage(tmp_path / "pipe", full=True)
    proc = subprocess.run(
        _show_cmd(frost_show, bin_dir, apps),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=_show_env(),
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0 and HINT not in proc.stdout


@pytest.mark.parametrize(
    ("term", "controls"),
    [
        ("tty33", False),
        ("dumb", False),
        ("unknown", False),
        (None, False),
        ("vt52", False),
        ("xterm-256color", True),
        ("screen-256color", True),
        ("tmux-256color", True),
        ("linux", True),
        ("vt220", True),
        ("alacritty", True),
        ("xterm-kitty", True),
    ],
)
def test_cursor_controls_only_for_known_terminal_types(
    frost_show: Path, tmp_path: Path, term: str | None, controls: bool
) -> None:
    """Live redraw needs a terminal type known to support it; anything else gets lines."""
    _, out = _color_run(frost_show, tmp_path, "--256", env=_show_env(TERM=term))
    assert ("\x1b[?25l" in out) == controls
    assert ("\x1b[K" in out) == controls


@pytest.mark.parametrize("cols", [80, 60, 39, 30])
@pytest.mark.parametrize("quick", [False, True], ids=["full", "quick"])
@pytest.mark.parametrize(
    ("name", "flags", "env"),
    [
        ("truecolor", ("--truecolor",), {}),
        ("fallback256", (), {}),
        ("forced256", ("--256",), {}),
        ("plain", (), {"NO_COLOR": "1"}),
        ("tty33", (), {"TERM": "tty33"}),
    ],
)
def test_no_printed_line_is_wider_than_the_terminal(
    frost_show: Path,
    tmp_path: Path,
    cols: int,
    quick: bool,
    name: str,
    flags: tuple[str, ...],
    env: dict[str, str],
) -> None:
    """Every line the demo prints, in every mode, fits the terminal's width."""
    bin_dir, apps = _stage(tmp_path, full=not quick)
    rc, data = _run_pty(
        _show_cmd(frost_show, bin_dir, apps, *(("--quick",) if quick else ()), *flags),
        _show_env(**env),
        cols=cols,
        rows=60,
    )
    out = data.decode("utf-8", errors="replace")
    assert rc == 0, out
    assert _widest_row(data) <= cols - 1, (name, cols, _widest_row(data))


@pytest.mark.parametrize("cols", [80, 60, 39])
def test_failure_sentences_fit_the_terminal_too(
    frost_show: Path, tmp_path: Path, cols: int
) -> None:
    """The one sentence of a failed run wraps in the terminal's width as well."""
    bin_dir, apps = _stage(tmp_path, coremark_exit=1)
    rc, data = _run_pty(
        _show_cmd(frost_show, bin_dir, apps, "--quick", "--256"),
        _show_env(),
        cols=cols,
        rows=60,
    )
    assert rc == 1
    assert _widest_row(data) <= cols - 1


# Inputs (flags, environment) and the color mode they give, in the documented order:
# flags, NO_COLOR, COLORTERM, a TERM that names direct color, else 256 colors.
MODE_TABLE = [
    (("--truecolor",), {"COLORTERM": None}, "truecolor"),
    (("--256",), {"COLORTERM": "truecolor"}, "256"),
    (("--truecolor",), {"NO_COLOR": "1"}, "truecolor"),
    ((), {"NO_COLOR": "1", "COLORTERM": "truecolor"}, "plain"),
    ((), {"COLORTERM": "truecolor"}, "truecolor"),
    ((), {"COLORTERM": "24bit"}, "truecolor"),
    ((), {"COLORTERM": "yes"}, "256"),
    ((), {"TERM": "xterm-direct"}, "truecolor"),
    ((), {"TERM": "xterm-256color", "COLORTERM": "truecolor"}, "truecolor"),
    ((), {}, "256"),
    ((), {"TERM": "tty33", "COLORTERM": "truecolor"}, "plain"),
]


@pytest.mark.parametrize(("flags", "env", "mode"), MODE_TABLE)
def test_color_mode_selection_table(
    frost_show: Path,
    tmp_path: Path,
    flags: tuple[str, ...],
    env: dict[str, str | None],
    mode: str,
) -> None:
    """Each input combination gives its documented mode."""
    _, out = _color_run(frost_show, tmp_path, *flags, env=_show_env(**env))
    assert ("38;2;202;90;125m" in out) == (mode == "truecolor")
    assert ("38;5;" in out and "38;2;" not in out) == (mode == "256")
    assert ("\x1b" not in out) == (mode == "plain")
    assert (HINT in _flat(out)) == (mode == "256" and not flags)


def test_the_terminal_is_never_queried_or_reconfigured(
    frost_show: Path, tmp_path: Path
) -> None:
    """No request sequence is written in any mode, and the terminal modes are untouched."""
    cases = [(), ("--truecolor",), ("--256",)]
    envs = [{}, {"COLORTERM": "truecolor"}, {"NO_COLOR": "1"}, {"TERM": "tty33"}]
    for i, flags in enumerate(cases):
        for j, env in enumerate(envs):
            log: list[tuple[list[Any], list[Any]]] = []
            _, out = _color_run(
                frost_show,
                tmp_path / f"{i}{j}",
                *flags,
                env=_show_env(**env),
                termios_log=log,
            )
            # Device attributes (ESC [ c), device status (ESC [ n), DECRQSS (ESC P $ q),
            # and a 24-bit background set only to be queried are all absent.
            assert not re.search(r"\x1b\[[0-9;?]*[cn]", out), (flags, env)
            assert "\x1bP$q" not in out and "48;2;1;2;3" not in out, (flags, env)
            assert log[0][0] == log[0][1]


def _make_regions(monkeypatch: pytest.MonkeyPatch, tool_output: dict[str, str]) -> Any:
    """Load demo/make_regions.py with nm and objdump replaced by canned output."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "make_regions", REPO_ROOT / "demo" / "make_regions.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "run", lambda prefix, tool, *args: tool_output[tool])
    return module


def test_make_regions_bounds_coremark_and_the_ray_tracer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The region files name the instructions that bound the counted work."""
    pkg = tmp_path / "riscv_pkg.sv"
    pkg.write_text(
        "localparam int unsigned ReorderBufferDepth = 32;\n", encoding="utf-8"
    )
    objdump = (
        "0000000000005be4 <start_time>:\n"
        "    5bec:\t c00022f3          \trdcycle\tt0\n"
        "    5c7c:\t c00022f3          \trdcycle\tt0\n"
        "    5c84:\t 00008067          \tret\n"
        "\n"
        "0000000000005c88 <stop_time>:\n"
        "    5c88:\t c00027f3          \trdcycle\ta5\n"
        "    5c98:\t c0002373          \trdcycle\tt1\n"
    )
    nm = (
        "00000000000015c6 0000000000000002 T rt_mark_render_start\n"
        "00000000000015c8 0000000000000002 T rt_mark_render_end\n"
        "0000000000000c9c 0000000000000142 t uart_send.constprop.0\n"
        "0000000000000272 000000000000000c T uart_tx_ready\n"
        "0000000000000300 0000000000000010 T uart_sender_other\n"
    )
    module = _make_regions(monkeypatch, {"objdump": objdump, "nm": nm})
    monkeypatch.setattr("sys.argv", ["make_regions", "coremark", "x.elf", str(pkg)])
    assert module.main() == 0
    assert capsys.readouterr().out.split() == [
        "start",
        "0x5c7c",
        "end",
        "0x5c88",
        "rob_depth",
        "32",
    ]
    monkeypatch.setattr("sys.argv", ["make_regions", "raytrace", "x.elf", str(pkg)])
    assert module.main() == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        "start 0x15c6",
        "end 0x15c8",
        "skip 0xc9c 0xdde",
        "skip 0x272 0x27e",
        "rob_depth 32",
    ]


def test_ray_tracer_keeps_its_markers_as_real_functions() -> None:
    """The marker calls and uart_send stay out of line so their addresses exist."""
    text = (RAYTRACE_DIR / "raytrace.c").read_text(encoding="utf-8")
    for name in ("rt_mark_render_start", "rt_mark_render_end"):
        assert f"__attribute__((noinline)) void {name}(void)" in text
        assert f"{name}();" in text
    assert "__attribute__((noinline)) static void uart_send" in text


CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"

_CI_RAW_OUTPUT = (
    "Frost: Hello, world!\nseedcrc          : 0xe9f5\n[0]crclist       : 0xe714\n"
    "[0]crcmatrix     : 0x1fd7\n[0]crcstate      : 0x8e3a\n[0]crcfinal      : 0xe714\n"
    "Correct operation validated.\n<<PASS>>\nRTL assertions   : enabled after reset\n"
    "Demonstration finished: hello_world and CoreMark completed on the FROST RTL.\n"
)
_CI_SINGLE_OUTPUT = (
    "Simulator threads: 1\nFrost: Hello, world!\nto stop marker + 10,000 drain\n"
    "RTL assertions   : enabled after reset\n"
)


def _ci_demo_step_script() -> str:
    """Return the shell text of the quick-demonstration step of test-demo-image."""
    import yaml  # type: ignore[import-untyped]

    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    for step in workflow["jobs"]["test-demo-image"]["steps"]:
        if step.get("name", "").startswith("Run the quick demonstration"):
            return str(step["run"])
    raise AssertionError("quick demonstration step not found")


def _run_ci_demo_step(work: Path, quick_output: str) -> tuple[int, list[str]]:
    """Run the step's own shell text with a docker that prints canned output."""
    work.mkdir(parents=True)
    fake = work / "bin"
    fake.mkdir()
    docker = fake / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n"
        'echo "$*" >> "$FAKE_DOCKER_LOG"\n'
        'case "$*" in\n'
        '  *--quick*) cat "$FAKE_DIR/quick.txt" ;;\n'
        '  *--raw*) cat "$FAKE_DIR/raw.txt" ;;\n'
        '  *"--app hello_world"*) cat "$FAKE_DIR/single.txt" ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    (work / "quick.txt").write_text(quick_output, encoding="utf-8")
    (work / "raw.txt").write_text(_CI_RAW_OUTPUT, encoding="utf-8")
    (work / "single.txt").write_text(_CI_SINGLE_OUTPUT, encoding="utf-8")
    script = work / "step.sh"
    script.write_text(
        _ci_demo_step_script().replace("/tmp/", f"{work}/"), encoding="utf-8"
    )
    env = dict(os.environ)
    env["PATH"] = f"{fake}:{env['PATH']}"
    env["FAKE_DIR"] = str(work)
    env["FAKE_DOCKER_LOG"] = str(work / "docker.log")
    # GitHub runs a step's text with `bash -e`.
    proc = subprocess.run(
        ["bash", "-e", str(script)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    log = work / "docker.log"
    return proc.returncode, log.read_text(
        encoding="utf-8"
    ).splitlines() if log.exists() else []


def _stock_quick_output(frost_show: Path, tmp_path: Path) -> str:
    bin_dir, apps = _stage(tmp_path / "stage", coremark=COREMARK_ONE_ITERATION)
    proc = _run_show(frost_show, bin_dir, apps)
    assert proc.returncode == 0, proc.stdout
    return proc.stdout


def test_ci_demo_step_passes_the_stock_quick_output(
    frost_show: Path, tmp_path: Path
) -> None:
    """The step's own shell text accepts the presenter's real output and runs all three."""
    quick = _stock_quick_output(frost_show, tmp_path)
    rc, calls = _run_ci_demo_step(tmp_path / "ok", quick)
    assert rc == 0
    assert len(calls) == 3


@pytest.mark.parametrize(
    "case", ["no_iteration_line", "count_changed", "no_loop_row", "no_label", "empty"]
)
def test_ci_demo_step_stops_on_every_bad_quick_output(
    frost_show: Path, tmp_path: Path, case: str
) -> None:
    """Each broken output ends the step at once, before the later containers run."""
    quick = _stock_quick_output(frost_show, tmp_path)
    lines = quick.splitlines(keepends=True)
    if case == "no_iteration_line":
        quick = "".join(
            ln for ln in lines if "clock cycles for this first iteration" not in ln
        )
    elif case == "count_changed":
        quick = "".join(
            ln.replace("213,390", "213,391") if "for this first iteration" in ln else ln
            for ln in lines
        )
    elif case == "no_loop_row":
        quick = "".join(
            ln for ln in lines if not ln.lstrip().startswith("Clock cycles")
        )
    elif case == "no_label":
        quick = quick.replace("Counted while rendering", "Counted")
    else:
        quick = ""
    rc, calls = _run_ci_demo_step(tmp_path / case, quick)
    assert rc != 0, case
    assert len(calls) == 1, calls


def test_ci_demo_step_has_no_swallowing_shell_patterns() -> None:
    """No `&&` or `||` list and no bare negation in the step: each check is an if."""
    import re as regex

    body = [
        ln.strip()
        for ln in _ci_demo_step_script().splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    for line in body:
        assert not regex.search(r"(&&|\|\|)", line), line
        assert not line.startswith("!"), line
    assert body[0] == "set -euo pipefail"
