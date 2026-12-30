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

"""Real compiler checks in scratch app trees; run through scripts/frost.py."""

import os
from pathlib import Path
import shutil
import struct
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
# Fast Python allows an unfetched checkout. The dependencies job fetches
# CoreMark-PRO and requires the profile-switch node to pass.
CMP_WORKLOAD = ROOT / "sw/apps/coremark_pro/coremark-pro/workloads/core/core.c"


def scratch_app(tmp_path: Path, app: str) -> Path:
    """Copy app inputs while sharing read-only dependency/source directories."""
    sw = tmp_path / "sw"
    (sw / "apps").mkdir(parents=True)
    for name in ("common", "lib", "FreeRTOS-Kernel"):
        (sw / name).symlink_to(ROOT / "sw" / name, target_is_directory=True)
    target = sw / "apps" / app
    target.mkdir()
    for source in (ROOT / "sw/apps" / app).iterdir():
        if source.name.startswith(("sw.", "sw64.", "sw_ddr.", "sw_imem_", ".frost-")):
            continue
        if source.name in {".git", "build", "__pycache__"} or source.suffix == ".o":
            continue
        if source.is_dir():
            (target / source.name).symlink_to(source, target_is_directory=True)
        elif source.is_file():
            shutil.copy2(source, target / source.name)
    return target


def build(app_dir: Path, *variables: str) -> subprocess.CompletedProcess[str]:
    """Build only the isolated output directory with the pinned RISC-V tools."""
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("FROST_")
    }
    env.pop("MEM_CONFIG", None)
    return subprocess.run(
        [
            "make",
            "--no-print-directory",
            "-s",
            "RISCV_PREFIX=riscv64-linux-",
            "FPGA_CPU_CLK_FREQ=161132812",
            "GENERATE_IMEM_INIT=0",
            *variables,
        ],
        cwd=app_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )


def section_names(path: Path) -> set[str]:
    """Read section names from a little-endian ELF64 without target execution."""
    elf = path.read_bytes()
    assert elf[:6] == b"\x7fELF\x02\x01"
    offset = struct.unpack_from("<Q", elf, 40)[0]
    size, count, names_index = struct.unpack_from("<HHH", elf, 58)
    names_offset, names_size = struct.unpack_from(
        "<QQ", elf, offset + names_index * size + 24
    )
    names = elf[names_offset : names_offset + names_size]
    return {
        names[struct.unpack_from("<I", elf, offset + index * size)[0] :]
        .split(b"\0", 1)[0]
        .decode()
        for index in range(count)
    }


def test_fefuzz_build_uses_the_requested_seed(tmp_path: Path) -> None:
    """A failed generation must fail the build even with a working ELF in place."""
    app_dir = scratch_app(tmp_path, "fefuzz")
    elf = app_dir / "sw.elf"
    header = app_dir / "fe_expect.h"
    first = build(app_dir, "sw.elf", "FE_SEED=1")
    assert first.returncode == 0, first.stdout + first.stderr
    assert "#define FE_SEED 1u" in header.read_text()
    first_image = elf.read_bytes()

    failed = build(app_dir, "sw.elf", "FE_SEED=4", "FE_TARGET=1")
    assert failed.returncode != 0
    assert "no program within budget" in failed.stderr

    second = build(app_dir, "sw.elf", "FE_SEED=4")
    assert second.returncode == 0, second.stdout + second.stderr
    assert "#define FE_SEED 4u" in header.read_text()
    assert elf.read_bytes() != first_image


@pytest.mark.parametrize("app", ["branch_pred_test", "coremark_pro"])
def test_custom_backends_rebuild_on_debug_profile_changes(
    tmp_path: Path, app: str
) -> None:
    """Switching to debug and back rebuilds the assembly and CoreMark-PRO objects."""
    if app == "coremark_pro" and not CMP_WORKLOAD.is_file():
        pytest.skip("CoreMark-PRO submodule is not checked out")
    app_dir = scratch_app(tmp_path, app)
    settings = ["MEM_CONFIG=bram"]
    if app == "coremark_pro":
        settings += [
            "WORKLOAD=core",
            "COREMARK_PRO_OFFICIAL=1",
            "COREMARK_PRO_RUN_ARGS=-v1",
        ]
    for debug in (0, 1, 0):
        result = build(
            app_dir, *settings, f"FROST_DEBUG={debug}", "FROST_DEBUG_FLAGS=-g0"
        )
        assert result.returncode == 0, result.stdout + result.stderr
        sections = section_names(app_dir / "sw.elf")
        assert ({".debug_info", ".debug_line"} <= sections) == bool(debug)
        stamp = (app_dir / ".frost-build-config.bin").read_text().split("|")
        assert f"FROST_DEBUG={debug}" in stamp
        assert "FPGA_CPU_CLK_FREQ=161132812" in stamp
        assert (app_dir / "sw_ddr.txt").read_bytes() == b""
        if app == "coremark_pro":
            for obj in (
                "mith_lib.o",
                "frost_mith_main.o",
                "al_frost.o",
                "frostlib_uart.o",
            ):
                assert (".debug_info" in section_names(app_dir / obj)) == bool(debug)


def test_standalone_assembly_ddr_loader_words_and_debug_entry(tmp_path: Path) -> None:
    """DDR output contains the actual linked image, separate from the ROM stub."""
    app_dir = scratch_app(tmp_path, "c_ext_test")
    result = build(app_dir, "MEM_CONFIG=ddr", "FROST_DEBUG=1")
    assert result.returncode == 0, result.stdout + result.stderr
    assert {".debug_info", ".debug_line"} <= section_names(app_dir / "sw.elf")
    elf = (app_dir / "sw.elf").read_bytes()
    assert struct.unpack_from("<Q", elf, 24)[0] == 0x80000000
    words = (app_dir / "sw_ddr.txt").read_text().splitlines()
    assert words and all(len(word) == 8 for word in words)
    decoded = b"".join(int(word, 16).to_bytes(4, "little") for word in words)
    assert decoded == (app_dir / "sw_ddr.bin").read_bytes()
    assert (app_dir / "sw.bin").stat().st_size == 12


def test_isa_debug_profile_keeps_s0_available(tmp_path: Path) -> None:
    """The real ISA test builds with DWARF despite its explicit s0 clobbers."""
    app_dir = scratch_app(tmp_path, "isa_test")
    result = build(app_dir, "MEM_CONFIG=bram", "FROST_DEBUG=1")
    assert result.returncode == 0, result.stdout + result.stderr
    assert {".debug_info", ".debug_line"} <= section_names(app_dir / "sw.elf")
    stamp = (app_dir / ".frost-build-config.bin").read_text()
    assert (
        "FROST_DEBUG_FLAGS=-Og -g3 -fno-unroll-loops -fno-unroll-all-loops -fomit-frame-pointer|"
        in stamp
    )


def test_ddr_smc_debug_reaches_buffer_from_low_bram(tmp_path: Path) -> None:
    """Debug can address DDR from small BRAM functions without changing release flags."""
    app_dir = scratch_app(tmp_path, "ddr_smc_test")
    for debug in (1, 0):
        result = build(app_dir, "MEM_CONFIG=bram", f"FROST_DEBUG={debug}")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (".debug_info" in section_names(app_dir / "sw.elf")) == bool(debug)
        stamp = (app_dir / ".frost-build-config.bin").read_text()
        assert ("APP_TUNE_FLAGS=-mcmodel=large|" in stamp) == bool(debug)
        assert (app_dir / "sw_ddr.txt").stat().st_size > 0


def functions_by_file(path: Path) -> dict[str, dict[str, str]]:
    """Map each source-file symbol of an ELF64 to its local functions' sections.

    Global functions are listed under the empty file name.
    """
    elf = path.read_bytes()
    assert elf[:6] == b"\x7fELF\x02\x01"
    offset = struct.unpack_from("<Q", elf, 40)[0]
    size, count, names_index = struct.unpack_from("<HHH", elf, 58)

    def header(index: int) -> tuple[int, int, int, int, int]:
        base = offset + index * size
        name, kind = struct.unpack_from("<II", elf, base)
        start, length = struct.unpack_from("<QQ", elf, base + 24)
        return name, kind, start, length, struct.unpack_from("<I", elf, base + 40)[0]

    def string(table: int, at: int) -> str:
        start = header(table)[2] + at
        return elf[start : elf.index(b"\0", start)].decode()

    sections = [string(names_index, header(index)[0]) for index in range(count)]
    symtab = next(index for index in range(count) if header(index)[1] == 2)
    _, _, start, length, strtab = header(symtab)
    functions: dict[str, dict[str, str]] = {"": {}}
    current = ""
    for base in range(start, start + length, 24):
        name, info, _, section = struct.unpack_from("<IBBH", elf, base)
        if info & 0xF == 4:  # STT_FILE
            current = string(strtab, name)
            functions.setdefault(current, {})
        elif info & 0xF == 2 and section < len(sections):  # STT_FUNC
            owner = current if info >> 4 == 0 else ""
            functions[owner][string(strtab, name)] = sections[section]
    return functions


@pytest.mark.parametrize("profile", ["OPT_LEVEL=-O2", "OPT_LEVEL=-Os", "FROST_DEBUG=1"])
def test_cache_report_code_stays_in_its_section(tmp_path: Path, profile: str) -> None:
    """Every function of tomasulo_profile_cache.c links into .cache_profile_text.

    At these levels GCC can emit out-of-line copies of the tomasulo_profile.h
    helpers the report calls; a copy in .text would shift the program image.
    """
    app_dir = scratch_app(tmp_path, "ddr_mlp_test")
    result = build(app_dir, "MEM_CONFIG=bram", profile)
    assert result.returncode == 0, result.stdout + result.stderr
    functions = functions_by_file(app_dir / "sw.elf")
    report = dict(functions["tomasulo_profile_cache.c"])
    report.update(
        (name, section)
        for name, section in functions[""].items()
        if name.startswith("tomasulo_profile_")
    )
    assert "tomasulo_profile_read_cache_pair" in report
    assert {
        name: section
        for name, section in report.items()
        if section != ".cache_profile_text"
    } == {}


@pytest.mark.parametrize("mem_config", ["bram", "ddr"])
def test_sysreset_image_clears_the_retained_marker(
    tmp_path: Path, mem_config: str
) -> None:
    """Each load overwrites every possible old phase without crt0 clearing it."""
    app = scratch_app(tmp_path, "sysreset_test")
    result = build(app, f"MEM_CONFIG={mem_config}")
    assert result.returncode == 0, result.stdout + result.stderr
    address = 0x30000
    # The dense image is what the JTAG loader writes starting at BRAM zero.
    words = (app / "sw.txt").read_text().splitlines()
    assert int(words[address // 4], 16) == 0
    # The simulator reads the sparse dword image. Require an explicit write,
    # rather than a missing row that only happens to start at zero.
    rows: dict[int, int] = {}
    row = 0
    for token in (app / "sw64.mem").read_text().split():
        if token.startswith("@"):
            row = int(token[1:], 16)
        else:
            rows[row] = int(token, 16)
            row += 1
    assert address // 8 in rows
    assert rows[address // 8] & 0xFFFFFFFF == 0


@pytest.mark.parametrize(
    "workload,official,settings,memory",
    [
        ("cjpeg-rose7-preset", 1, (), "ddr"),
        ("cjpeg-rose7-preset", 1, ("MEM_CONFIG=ddr",), "ddr"),
        ("cjpeg-rose7-preset", 0, (), "bram"),
        ("cjpeg-rose7-preset", 0, ("MEM_CONFIG=ddr",), "ddr"),
        ("core", 1, (), "bram"),
    ],
)
def test_coremark_pro_selects_linker_for_memory(
    tmp_path: Path, workload: str, official: int, settings: tuple[str, ...], memory: str
) -> None:
    """The Makefile selects an image layout without requiring upstream sources."""
    app = scratch_app(tmp_path, "coremark_pro")
    result = build(
        app,
        ".frost-build-config.bin",
        f"WORKLOAD={workload}",
        f"COREMARK_PRO_OFFICIAL={official}",
        *settings,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    stamp = (app / ".frost-build-config.bin").read_text().split("|")
    linker = "link_ddr.ld" if memory == "ddr" else "link.ld"
    assert f"MEM_CONFIG={memory}" in stamp
    assert f"LINKER_SCRIPT=../../common/{linker}" in stamp


def test_official_cjpeg_rejects_bram_before_compiling(tmp_path: Path) -> None:
    """An unsupported layout fails before Make looks for benchmark sources."""
    app = scratch_app(tmp_path, "coremark_pro")
    result = build(
        app,
        "--dry-run",
        "WORKLOAD=cjpeg-rose7-preset",
        "COREMARK_PRO_OFFICIAL=1",
        "MEM_CONFIG=bram",
        "CMP_DIR=missing",
    )
    assert result.returncode == 2
    assert not result.stdout
    assert "Official cjpeg requires DDR (MEM_CONFIG=ddr)." in result.stderr


def test_submission_build_uses_the_upstream_inputs(tmp_path: Path) -> None:
    """The submission mode needs upstream's default inputs and its MITH entry."""
    if not CMP_WORKLOAD.is_file():
        pytest.skip("CoreMark-PRO submodule is not checked out")
    app_dir = scratch_app(tmp_path, "coremark_pro")

    def plan(workload: str, *variables: str) -> subprocess.CompletedProcess[str]:
        settings = ["COREMARK_PRO_SUBMISSION=1", f"WORKLOAD={workload}", *variables]
        return subprocess.run(
            ["make", "-nB", "-C", str(app_dir), *settings, "sw.elf"],
            capture_output=True,
            text=True,
        )

    full = ("COREMARK_PRO_OFFICIAL=1", "MEM_CONFIG=ddr")
    for refused in (full[:1], full[1:], (*full, "COREMARK_PRO_CACHE_COUNTERS=1")):
        assert "Submission requires" in plan("core", *refused).stderr
    core = plan("core", *full).stdout
    assert "-DUSE_CRC_TABLE=1" in core and "mith_main_real" not in core
    assert "goose_bmp.c" in plan("cjpeg-rose7-preset", *full).stdout
    tables = plan("radix2-big-64k", *full).stdout
    for name in ("2K", "4K", "32K", "data3_big", "data4_mid", "data5_small"):
        assert f"fft_radix2/ref/{name}.c" in tables
