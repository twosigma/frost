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

"""Tests for the FPGA programmer, loader, and ECC scripts, with Vivado mocked."""

import argparse
from collections.abc import Iterator
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import struct
import sys
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
TARGET = "localhost:3219/xilinx_tcf/Xilinx/cable-1"


def load_module(name: str, relative_path: str) -> Any:
    """Load scripts without leaving their standalone import paths installed."""
    spec = importlib.util.spec_from_file_location(name, ROOT / relative_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    original = sys.path.copy()
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = original
    return module


target = load_module("managed_hw_target", "fpga/common/hw_target.py")
loader = load_module("managed_loader", "fpga/load_software/load_software.py")
programmer = load_module(
    "managed_programmer", "fpga/program_bitstream/program_bitstream.py"
)
ecc = load_module("managed_ddr_ecc", "fpga/ddr_ecc/ddr_ecc_status.py")


@pytest.fixture(autouse=True)
def _design_without_rvy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the tools for the design without RVY where a test names no design.

    test_loader_defaults_to_the_default_design restores the default and checks it.
    """
    monkeypatch.setattr(loader, "DEFAULT_RVY", False)


@pytest.mark.parametrize("url", ["localhost:3121", "127.0.0.1:3219", "[::1]:3219"])
def test_explicit_server_endpoint(url: str) -> None:
    """Explicit endpoints retain the caller's chosen host and port."""
    assert target.hardware_server_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "",
        "localhost",
        "localhost:0",
        "localhost:65536",
        "localhost:3121 -foo",
        "tcp://localhost:3121",
    ],
)
def test_bad_server_endpoint(url: str) -> None:
    """Malformed endpoints must not fall back to an implicit local daemon."""
    with pytest.raises(argparse.ArgumentTypeError):
        target.hardware_server_url(url)


def test_exact_and_noninteractive_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exact selection ignores near matches, and non-interactive calls never prompt."""
    monkeypatch.setattr(
        target, "get_available_targets", lambda *a, **k: [TARGET, TARGET + "-other"]
    )
    monkeypatch.setattr(
        target, "prompt_target_selection", lambda *a: pytest.fail("must not prompt")
    )
    assert (
        target.select_target(
            "vivado", board="x3", target_exact=TARGET, non_interactive=True
        )
        == TARGET
    )
    for options in ({"target_exact": "cable-1"}, {"target_pattern": "cable"}, {}):
        with pytest.raises(SystemExit):
            target.select_target("vivado", board="x3", non_interactive=True, **options)


def test_discovery_propagates_failed_vivado(monkeypatch: pytest.MonkeyPatch) -> None:
    """Partial target output from a failed subprocess is not success."""

    def failed(command: list[str], **kwargs: Any) -> Any:
        assert command[-3:] == ["-tclargs", "", "127.0.0.1:3219"]
        assert kwargs["check"] is True and kwargs["timeout"] == 120
        raise subprocess.CalledProcessError(7, command, output="TARGET:misleading")

    monkeypatch.setattr(target.subprocess, "run", failed)
    with pytest.raises(subprocess.CalledProcessError):
        target.get_available_targets("vivado", hw_server_url="127.0.0.1:3219")


def test_missing_bitstream_fails_before_discovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A bad selected file must not touch the cable."""
    monkeypatch.setattr(
        sys,
        "argv",
        ["program_bitstream.py", "x3", "--bitstream", str(tmp_path / "missing.bit")],
    )
    monkeypatch.setattr(
        programmer, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )
    with pytest.raises(SystemExit):
        programmer.main()


@pytest.mark.parametrize(
    "completion, error",
    [
        ("absent", None),
        ("valid", None),
        ("stale", "SHA-256"),
        ("wrong_board", "expected board x3"),
        ("wrong_part", "wrong FPGA part"),
        ("wrong_name", "SHA-256"),
        ("[]", "JSON object"),
        ("null", "JSON object"),
        ("{", "invalid completion record"),
    ],
)
def test_program_passes_selected_file_and_endpoint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    completion: str,
    error: str | None,
) -> None:
    """Programming preserves exact selection and paths containing spaces."""
    image = tmp_path / "selected image.bit"
    image.write_bytes(b"selected image")
    if completion != "absent":
        record = {
            "board": "vcu118" if completion == "wrong_board" else "x3",
            "part": "xcvu9p" if completion == "wrong_part" else "xcu26_ux35",
            "other.bit"
            if completion == "wrong_name"
            else image.name: programmer.file_sha256(image),
        }
        raw = completion if completion in ("[]", "null", "{") else json.dumps(record)
        image.with_suffix(".complete.json").write_text(raw)
        if completion == "stale":
            image.write_bytes(b"truncated")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "program_bitstream.py",
            "x3",
            "--bitstream",
            str(image),
            "--target-exact",
            TARGET,
            "--hw-server-url",
            "127.0.0.1:3219",
            "--non-interactive",
        ],
    )
    selected: list[dict[str, Any]] = []
    commands: list[list[str]] = []

    def select(*args: Any, **kwargs: Any) -> str:
        selected.append(kwargs)
        return TARGET

    monkeypatch.setattr(programmer, "select_target", select)
    monkeypatch.setattr(
        programmer.subprocess, "run", lambda command, **kwargs: commands.append(command)
    )
    if error:
        with pytest.raises(SystemExit) as rejected:
            programmer.main()
        assert rejected.value.code == 2
        assert error in capsys.readouterr().err
        assert not selected and not commands
        return
    programmer.main()
    assert selected[0]["target_exact"] == TARGET
    assert selected[0]["non_interactive"] is True
    assert commands[0][-4:] == [TARGET, "", str(image), "127.0.0.1:3219"]


def test_loader_build_only_never_discovers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--debug --build-only emits a debug-build record without cable access."""
    monkeypatch.setattr(
        sys,
        "argv",
        ["load_software.py", "x3", "hello_world", "--debug", "--build-only"],
    )
    monkeypatch.setattr(
        loader, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )
    calls: list[dict[str, Any]] = []

    def compile_app(*args: Any, **kwargs: Any) -> bool:
        calls.append(kwargs)
        return True

    monkeypatch.setattr(loader, "compile_app_for_board", compile_app)
    descriptor = {"app": "hello_world", "startStrategy": "main"}
    monkeypatch.setattr(loader, "validate_prebuilt_app", lambda *a, **k: descriptor)
    loader.main()
    assert calls == [
        {"mem_config": None, "debug": True, "ddr_bytes": 1 << 30, "board": "x3"}
    ]
    records = [
        line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("FROST_DEBUG_BUILD=")
    ]
    assert len(records) == 1
    assert json.loads(records[0].split("=", 1)[1]) == descriptor


def test_loader_passes_board_capacity_to_dma_torture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """DMA aperture checks compile with the DDR range of the selected board."""
    compile_app_for_board = loader.compile_app_for_board
    monkeypatch.setattr(
        sys, "argv", ["load_software.py", "x3", "dma_torture", "--build-only"]
    )
    monkeypatch.setattr(loader, "validate_prebuilt_app", lambda *a, **k: None)
    monkeypatch.setattr(
        loader, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )
    builds: list[dict[str, Any]] = []

    def compile_app(*args: Any, **kwargs: Any) -> bool:
        builds.append(kwargs)
        return True

    monkeypatch.setattr(loader, "compile_app_for_board", compile_app)
    loader.main()
    assert builds[0]["ddr_bytes"] == 1 << 30
    environments: list[dict[str, str]] = []

    def run(command: list[str], **kwargs: Any) -> Any:
        environments.append(kwargs["env"])
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.delenv("FROST_DDR_CAPACITY_LOG2_BYTES", raising=False)
    monkeypatch.setenv("EXTRA_CFLAGS", "-DDMA_TORTURE_QUICK=1")
    monkeypatch.setattr(loader.subprocess, "run", run)
    (tmp_path / "sw.mem").write_text("")
    (tmp_path / "sw.txt").write_text("")
    assert compile_app_for_board("dma_torture", tmp_path, 1, 1, **builds[0])
    assert len(environments) == 2
    for env in environments:
        assert env["FROST_DDR_CAPACITY_LOG2_BYTES"] == "30"
        assert env["EXTRA_CFLAGS"] == "-DDMA_TORTURE_QUICK=1"

    monkeypatch.setenv("FROST_DDR_CAPACITY_LOG2_BYTES", "36")
    assert not compile_app_for_board("dma_torture", tmp_path, 1, 1, **builds[0])
    assert len(environments) == 2


@pytest.mark.parametrize("board,capacity", (("x3", 2 << 20), ("vcu118", 4 << 20)))
@pytest.mark.parametrize("override", (None, "8388608"))
def test_loader_builds_with_board_l2_capacity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    board: str,
    capacity: int,
    override: str | None,
) -> None:
    """Eviction programs follow the selected board or an explicit custom cache."""
    monkeypatch.delenv("FROST_L2_CACHE_BYTES", raising=False)
    if override is not None:
        monkeypatch.setenv("FROST_L2_CACHE_BYTES", override)
    environments = []

    def run(command: list[str], **kwargs: Any) -> Any:
        environments.append(kwargs["env"])
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(loader.subprocess, "run", run)
    for name in ("sw.mem", "sw.txt"):
        (tmp_path / name).write_text("")
    assert loader.compile_app_for_board(
        "lq_stale_slot_probe", tmp_path, 1, 1, board=board
    )
    assert len(environments) == 2
    assert all(
        env["FROST_L2_CACHE_BYTES"] == (override or str(capacity))
        for env in environments
    )


@pytest.mark.parametrize("board,capacity", (("x3", 64 << 10), ("vcu118", 32 << 10)))
@pytest.mark.parametrize("override", (None, "16384"))
def test_loader_builds_with_board_l1i_capacity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    board: str,
    capacity: int,
    override: str | None,
) -> None:
    """L1I geometry programs follow the selected board or an explicit override."""
    monkeypatch.delenv("L1I_TEST_BYTES", raising=False)
    if override is not None:
        monkeypatch.setenv("L1I_TEST_BYTES", override)
    environments = []

    def run(command: list[str], **kwargs: Any) -> Any:
        environments.append(kwargs["env"])
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(loader.subprocess, "run", run)
    for name in ("sw.mem", "sw.txt"):
        (tmp_path / name).write_text("")
    assert loader.compile_app_for_board("l1i_set_test", tmp_path, 1, 1, board=board)
    assert len(environments) == 2
    assert all(
        env["L1I_TEST_BYTES"] == (override or str(capacity)) for env in environments
    )


def test_skip_build_loads_without_make(monkeypatch: pytest.MonkeyPatch) -> None:
    """Load the already selected files without replacing the debugger's ELF."""
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "load_software.py",
            "x3",
            "debug_target",
            "--debug",
            "--ddr",
            "--skip-build",
            "--hw-server-url",
            "127.0.0.1:3219",
            "--target-exact",
            TARGET,
            "--non-interactive",
        ],
    )
    monkeypatch.setattr(
        loader, "compile_app_for_board", lambda *a, **k: pytest.fail("must not rebuild")
    )
    monkeypatch.setattr(loader, "validate_prebuilt_app", lambda *a, **k: None)
    monkeypatch.setattr(loader, "select_target", lambda *a, **k: TARGET)
    commands: list[list[str]] = []
    monkeypatch.setattr(loader, "run_vivado", lambda command: commands.append(command))
    loader.main()
    (command,) = commands
    assert command[command.index("-tclargs") + 1 :] == [
        str(ROOT),
        "debug_target",
        TARGET,
        "",
        "1",
        "127.0.0.1:3219",
        "x3",
        "0",
    ]


@pytest.mark.parametrize(
    "board,iterations,expected",
    [("x3", None, 20000), ("vcu118", None, 14000), ("x3", 0, 0), ("x3", 12345, 12345)],
)
def test_coremark_loader_honors_iterations(
    monkeypatch: pytest.MonkeyPatch, board: str, iterations: int | None, expected: int
) -> None:
    """Use the board default or the override for the build and image check."""
    monkeypatch.setattr(
        sys, "argv", ["load_software.py", board, "coremark", "--build-only"]
    )
    if iterations is None:
        monkeypatch.delenv("ITERATIONS", raising=False)
    else:
        monkeypatch.setenv("ITERATIONS", str(iterations))
    monkeypatch.setenv("COREMARK_SEED_SET", "performance")

    def compile_app(
        app: str, path: Path, clock: int, count: int, *args: Any, **kw: Any
    ) -> bool:
        assert app == "coremark"
        assert count == expected
        return True

    def validate(*args: Any, coremark_iterations: int, **kw: Any) -> None:
        assert coremark_iterations == expected

    monkeypatch.setattr(loader, "compile_app_for_board", compile_app)
    monkeypatch.setattr(loader, "validate_prebuilt_app", validate)
    loader.main()


def test_prebuilt_coremark_requires_selected_seeds_and_iterations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prevent a performance image from being reused for the validation run."""
    app_dir = tmp_path / "coremark"
    write_prebuilt(
        app_dir,
        minimal_debug_elf(),
        FPGA_CPU_CLK_FREQ="322265625",
        CFLAGS="-O3 '-DITERATIONS=12345' -DPERFORMANCE_RUN=1",
    )
    monkeypatch.setenv("COREMARK_SEED_SET", "performance")
    args = (app_dir, 322265625, "bram", True)
    loader.validate_prebuilt_app(*args, app_name="coremark", coremark_iterations=12345)
    with pytest.raises(ValueError, match="iterations differ"):
        loader.validate_prebuilt_app(
            *args, app_name="coremark", coremark_iterations=20000
        )
    monkeypatch.setenv("COREMARK_SEED_SET", "validation")
    with pytest.raises(ValueError, match="seed set differs"):
        loader.validate_prebuilt_app(
            *args, app_name="coremark", coremark_iterations=12345
        )


def test_skip_build_bad_artifacts_fail_before_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stale build settings reject the load before cable discovery."""
    monkeypatch.setattr(
        sys, "argv", ["load_software.py", "x3", "hello_world", "--skip-build"]
    )
    monkeypatch.setattr(
        loader, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )

    def invalid(*args: Any, **kwargs: Any) -> None:
        raise ValueError("wrong CPU clock")

    monkeypatch.setattr(loader, "validate_prebuilt_app", invalid)
    with pytest.raises(SystemExit):
        loader.main()


def test_clean_failure_does_not_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Do not load old outputs after a failed cleanup."""
    calls = []

    def failed(command: list[str], **kwargs: Any) -> Any:
        calls.append(command)
        assert kwargs["check"] is True
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(loader.subprocess, "run", failed)
    assert not loader.compile_app_for_board("hello_world", tmp_path, 161132812, 1)
    assert calls == [["make", "clean"]]


@pytest.mark.parametrize(
    "mode,app",
    [
        ("bram", "hello_world"),
        ("ddr", "debug_target"),
        ("bram", "uart_echo"),
        ("bram", "tick_torture"),
    ],
)
def test_debug_profile_emits_dwarf_and_validates_settings(
    tmp_path: Path, mode: str, app: str
) -> None:
    """Keep DWARF despite -O3 -g0 tuning flags.

    Reject mismatched build settings and corrupt images before loading.
    """
    sw = tmp_path / "sw"
    (sw / "apps").mkdir(parents=True)
    (sw / "common").symlink_to(ROOT / "sw/common", target_is_directory=True)
    (sw / "lib").symlink_to(ROOT / "sw/lib", target_is_directory=True)
    app_dir = sw / "apps" / app
    app_dir.mkdir()
    for source in (ROOT / "sw/apps" / app).iterdir():
        if (
            source.name == "Makefile"
            or source.suffix in {".c", ".h"}
            or source.name == "target.S"
        ):
            shutil.copy2(source, app_dir / source.name)
    env = os.environ.copy()
    env.pop("MEM_CONFIG", None)
    env.pop("FROST_DEBUG", None)
    result = subprocess.run(
        [
            "make",
            "-s",
            "GENERATE_IMEM_INIT=0",
            "FROST_DEBUG=1",
            f"MEM_CONFIG={mode}",
            "FPGA_CPU_CLK_FREQ=161132812",
            "EXTRA_CFLAGS=-O3 -g0 -funroll-loops -fomit-frame-pointer",
            "APP_TUNE_FLAGS=-O3 -g0 -funroll-loops -fomit-frame-pointer",
        ],
        cwd=app_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    descriptor = loader.validate_prebuilt_app(app_dir, 161132812, mode, True)
    effective_memory = "ddr" if app in loader.FORCED_DDR_APPS else mode
    assert descriptor["effectiveMemory"] == effective_memory
    assert descriptor["startStrategy"] == (
        "main" if effective_memory == "bram" else "attach"
    )
    assert descriptor["appDirectory"] == str(app_dir.resolve())
    mismatches = [
        (322265625, mode, True),
        (161132812, mode, False),
    ]
    if app not in loader.FORCED_DDR_APPS:
        mismatches.append((161132812, "ddr" if mode == "bram" else "bram", True))
    for clock, memory, debug in mismatches:
        with pytest.raises(ValueError):
            loader.validate_prebuilt_app(app_dir, clock, memory, debug)
    (app_dir / "sw.txt").write_text("nothex!!\n")
    with pytest.raises(ValueError, match="invalid 32-bit"):
        loader.validate_prebuilt_app(app_dir, 161132812, mode, True)


def minimal_debug_elf(
    *,
    main: bool = True,
    writable_ddr: bool = False,
    entry: int = 0,
    ddr_address: int = 0x80000000,
    heap_end: int | None = None,
) -> bytes:
    """Build a minimal RISC-V ELF for the start-strategy and malformed-ELF tests."""
    definitions = [
        ("", 0, 0, 0, b"", 0, 0),
        (".text", 1, 6, 0, b"\x13\0\0\0", 0, 0),
        (".debug_info", 1, 0, 0, b"x", 0, 0),
        (".debug_line", 1, 0, 0, b"x", 0, 0),
        (".strtab", 3, 0, 0, b"\0main\0_heap_end\0", 0, 0),
        (
            ".symtab",
            2,
            0,
            0,
            bytes(24)
            + struct.pack("<IBBHQQ", 1, 0x12, 0, int(main), 0, 4)
            # An absolute symbol, as the linker scripts define it.
            + (
                b""
                if heap_end is None
                else struct.pack("<IBBHQQ", 6, 0x10, 0, 0xFFF1, heap_end, 0)
            ),
            4,
            24,
        ),
    ]
    if writable_ddr:
        definitions.append((".ddr_data", 1, 3, ddr_address, b"data", 0, 0))
    names = b"\0"
    for definition in definitions[1:]:
        names += definition[0].encode() + b"\0"
    names += b".shstrtab\0"
    names_index = len(definitions)
    definitions.append((".shstrtab", 3, 0, 0, names, 0, 0))
    result = bytearray(64)
    headers = []
    for name, kind, flags, address, data, link, entry_size in definitions:
        offset = len(result)
        result.extend(data)
        headers.append(
            struct.pack(
                "<IIQQQQIIQQ",
                names.index(name.encode() + b"\0"),
                kind,
                flags,
                address,
                offset,
                len(data),
                link,
                0,
                1,
                entry_size,
            )
        )
    section_offset = len(result)
    for header in headers:
        result.extend(header)
    result[:16] = b"\x7fELF\x02\x01\x01" + bytes(9)
    struct.pack_into(
        "<HHIQQQIHHHHHH",
        result,
        16,
        2,
        243,
        1,
        entry,
        0,
        section_offset,
        0,
        64,
        0,
        0,
        64,
        len(headers),
        names_index,
    )
    return bytes(result)


def write_prebuilt(directory: Path, elf: bytes, **fields: str) -> None:
    """Write fixture images and a build-config stamp as make does, without compiling."""
    directory.mkdir(parents=True)
    (directory / "sw.elf").write_bytes(elf)
    (directory / "sw.txt").write_text("00000013\n")
    (directory / "sw_ddr.txt").write_text("00000000\n")
    config = {
        "MEM_CONFIG": "bram",
        "FROST_DEBUG": "1",
        "FPGA_CPU_CLK_FREQ": "161132812",
        **fields,
    }
    (directory / ".frost-build-config.bin").write_text(
        "|".join(f"{key}={value}" for key, value in config.items()) + "\n"
    )


@pytest.mark.parametrize(
    "main,writable_ddr,entry,strategy",
    [
        (True, False, 0, "main"),
        (False, False, 0, "reset"),
        (True, True, 0, "attach"),
        (True, False, 0x80000000, "attach"),
    ],
)
def test_elf_determines_safe_startup(
    tmp_path: Path, main: bool, writable_ddr: bool, entry: int, strategy: str
) -> None:
    """Restart only with entry 0 and no initialized writable DDR data.

    Restarting at main or reset does not reload DDR. Other ELFs must attach,
    regardless of the BRAM setting.
    """
    directory = tmp_path / "hello_world"
    write_prebuilt(
        directory, minimal_debug_elf(main=main, writable_ddr=writable_ddr, entry=entry)
    )
    descriptor = loader.validate_prebuilt_app(directory, 161132812, "bram", True)
    assert descriptor["startStrategy"] == strategy
    assert descriptor["elf"] == str(directory / "sw.elf")
    assert len(descriptor["buildConfigSha256"]) == 64


@pytest.mark.parametrize(
    "corruption",
    ["header", "sections", "section_payload", "names", "symbol_link", "empty_dwarf"],
)
def test_invalid_elf_tables_fail_closed(corruption: str) -> None:
    """Truncated or out-of-range ELF tables, or empty DWARF, raise ValueError."""
    elf = bytearray(minimal_debug_elf())
    section_offset = struct.unpack_from("<Q", elf, 40)[0]
    if corruption == "header":
        elf = elf[:63]
    elif corruption == "sections":
        struct.pack_into("<Q", elf, 40, len(elf) - 1)
    elif corruption == "section_payload":
        struct.pack_into("<Q", elf, section_offset + 64 + 32, len(elf) + 1)
    elif corruption == "names":
        struct.pack_into("<I", elf, section_offset + 64, 0xFFFFFFFF)
    elif corruption == "symbol_link":
        struct.pack_into("<I", elf, section_offset + 5 * 64 + 40, 99)
    elif corruption == "empty_dwarf":
        struct.pack_into("<Q", elf, section_offset + 2 * 64 + 32, 0)
    with pytest.raises(ValueError):
        loader.inspect_debug_elf(bytes(elf), True)


def test_coremark_pro_prebuilt_binds_alias_mode_and_diagnostics(tmp_path: Path) -> None:
    """A CoreMark-PRO build loads only for its workload, mode, and diagnostic flags.

    Every workload builds into the same directory with the same file names.
    """
    directory = tmp_path / "coremark_pro"
    selected = loader.coremark_pro_make_vars(
        "coremark_pro_core", hardware=True, hardware_mode="validation", board="x3"
    )
    flags = {
        key: "0"
        for key in [
            "COREMARK_PRO_TRACE",
            "COREMARK_PRO_CACHE_COUNTERS",
            "FROST_MALLOC_DISABLE_FREE",
            "FROST_MALLOC_GUARD_FREE",
            "FROST_MALLOC_EVICT_FREE",
            "FROST_MEMORY_FENCE_WRITES",
        ]
    }
    write_prebuilt(directory, minimal_debug_elf(), **selected, **flags)
    descriptor = loader.validate_prebuilt_app(
        directory,
        161132812,
        "bram",
        True,
        app_name="coremark_pro_core",
        make_vars=selected,
    )
    assert descriptor["app"] == "coremark_pro_core"
    for app, mode, diagnostic in [
        ("coremark_pro_sha", "validation", False),
        ("coremark_pro_core", "performance", False),
        ("coremark_pro_core", "validation", True),
    ]:
        changed = loader.coremark_pro_make_vars(
            app, hardware=True, hardware_mode=mode, board="x3"
        )
        if diagnostic:
            changed["FROST_MALLOC_DISABLE_FREE"] = "1"
        with pytest.raises(ValueError, match="workload options differ"):
            loader.validate_prebuilt_app(
                directory, 161132812, "bram", True, app_name=app, make_vars=changed
            )


@pytest.mark.parametrize("matching", [False, True])
def test_config_hash_binds_build_before_cable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, matching: bool
) -> None:
    """The config hash must match, in either letter case, before the cable is used."""
    directory = tmp_path / "sw/apps/hello_world"
    write_prebuilt(
        directory, minimal_debug_elf(), CFLAGS="-DFROST_DDR_CAPACITY_LOG2_BYTES=30"
    )
    descriptor = loader.validate_prebuilt_app(
        directory, 161_132_812, "bram", True, ddr_bytes=1 << 30
    )
    monkeypatch.setattr(loader, "board_ddr_bytes", lambda board: 1 << 30)
    monkeypatch.setattr(loader, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("FROST_CPU_CLK_HZ", "161132812")
    monkeypatch.delenv("MEM_CONFIG", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "load_software.py",
            "x3",
            "hello_world",
            "--debug",
            "--skip-build",
            "--expected-build-config-sha256",
            descriptor["buildConfigSha256"].upper() if matching else "0" * 64,
        ],
    )
    monkeypatch.setattr(
        loader, "compile_app_for_board", lambda *a, **k: pytest.fail("must not rebuild")
    )
    calls: list[list[str]] = []
    monkeypatch.setattr(loader, "run_vivado", lambda command: calls.append(command))
    monkeypatch.setattr(
        loader,
        "select_target",
        lambda *a, **k: TARGET if matching else pytest.fail("cable touched"),
    )
    if matching:
        loader.main()
        assert len(calls) == 1
    else:
        with pytest.raises(SystemExit):
            loader.main()
        assert not calls


@pytest.mark.parametrize(
    "extra",
    [
        ["--expected-build-config-sha256", "0" * 64],
        ["--skip-build", "--expected-build-config-sha256", "invalid"],
    ],
)
def test_config_hash_options_validate_before_build(
    monkeypatch: pytest.MonkeyPatch, extra: list[str]
) -> None:
    """A malformed hash or use outside skip-build never starts a build."""
    monkeypatch.setattr(sys, "argv", ["load_software.py", "x3", "uart_echo", *extra])
    monkeypatch.setattr(
        loader, "compile_app_for_board", lambda *a, **k: pytest.fail("build ran")
    )
    monkeypatch.setattr(
        loader, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )
    with pytest.raises(SystemExit):
        loader.main()


@pytest.mark.parametrize("app", ["linux_boot", "opensbi_smoke"])
def test_composite_debug_rejected_before_build(
    monkeypatch: pytest.MonkeyPatch, app: str
) -> None:
    """--debug with a composite image fails before preflight or build."""
    monkeypatch.setattr(
        sys, "argv", ["load_software.py", "x3", app, "--debug", "--build-only"]
    )
    monkeypatch.setattr(
        loader, "_linux_boot_preflight", lambda: pytest.fail("preflight ran")
    )
    monkeypatch.setattr(
        loader, "compile_app_for_board", lambda *a, **k: pytest.fail("build ran")
    )
    monkeypatch.setattr(
        loader, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )
    with pytest.raises(SystemExit):
        loader.main()


def test_normal_coremark_pro_load_preserves_inherited_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preserve inherited diagnostics on ordinary loads; prebuilt checks do not run."""
    monkeypatch.setenv("FROST_MALLOC_DISABLE_FREE", "1")
    monkeypatch.setattr(
        sys, "argv", ["load_software.py", "x3", "coremark_pro_core", "-v1"]
    )
    builds = []

    def compile_app(*args: Any, **kwargs: Any) -> bool:
        assert os.environ["FROST_MALLOC_DISABLE_FREE"] == "1"
        builds.append((args, kwargs))
        return True

    monkeypatch.setattr(loader, "compile_app_for_board", compile_app)
    monkeypatch.setattr(
        loader,
        "validate_prebuilt_app",
        lambda *a, **k: pytest.fail("prebuilt validation ran for an ordinary load"),
    )
    monkeypatch.setattr(loader, "select_target", lambda *a, **k: TARGET)
    loads = []
    monkeypatch.setattr(loader, "run_vivado", lambda command: loads.append(command))
    loader.main()
    assert len(builds) == 1 and len(loads) == 1
    assert builds[0][0][0] == "coremark_pro_core"
    assert builds[0][1]["debug"] is False


HARDWARE_PART_CASES = [
    ("x3", "xcu26_ux35", None),
    ("vcu118", "xcvu9p", None),
    ("vcu118", "xcvu9p-flga2104-2L-e", None),
    ("x3", "xcvu9p", "xcu26_ux35"),
    ("vcu118", "xcu26_ux35", "xcvu9p*"),
    ("x3", "xcux35", "xcu26_ux35"),
    ("vcu118", "xcux35", "xcvu9p*"),
]


@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.parametrize("board,part,mismatch", HARDWARE_PART_CASES)
def test_tcl_program_connection_cleanup(
    tmp_path: Path, failure: bool, board: str, part: str, mismatch: str | None
) -> None:
    """The programmer checks the device and disconnects, pass or fail.

    Stub Vivado commands stand in for the hardware manager.
    """
    bitstream = tmp_path / "selected.bit"
    bitstream.write_bytes(b"test")
    harness = tmp_path / "mock.tcl"
    harness.write_text("""
set actual_script [lindex $argv 0]
set argv [lrange $argv 1 end]
set argc [llength $argv]
proc open_hw_manager {} {puts OPEN_MANAGER}
proc connect_hw_server {args} {puts "CONNECT:$args"}
proc get_hw_targets {} {return {localhost:3219/xilinx_tcf/Xilinx/cable-1}}
proc current_hw_target {target} {puts "TARGET:$target"}
proc open_hw_target {} {puts OPEN_TARGET}
proc get_hw_devices {} {return device0}
proc get_property {key object} {
    if {$key ne "PART"} {error "Unexpected property $key"}
    return $::env(TEST_PART)
}
proc set_property {key value device} {puts "PROPERTY:$key:$value:$device"}
proc program_hw_devices {device} {
    puts PROGRAM
    if {$::env(TEST_PROGRAM_FAIL)} {error "injected programming failure"}
}
proc close_hw_target {} {puts CLOSE_TARGET}
proc disconnect_hw_server {} {puts DISCONNECT_SERVER}
proc close_hw_manager {} {puts CLOSE_MANAGER}
source $actual_script
""")
    env = os.environ.copy()
    env["TEST_PROGRAM_FAIL"] = str(int(failure))
    env["TEST_PART"] = part
    result = subprocess.run(
        [
            "tclsh",
            str(harness),
            str(ROOT / "fpga/program_bitstream/program_bitstream.tcl"),
            str(ROOT),
            board,
            TARGET,
            "",
            str(bitstream),
            "127.0.0.1:3219",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )
    failed = failure or mismatch is not None
    assert result.returncode == int(failed), result.stderr
    if mismatch is not None:
        assert "PROGRAM\n" not in result.stdout
        assert "PROPERTY:PROGRAM.FILE" not in result.stdout
        assert (
            f"Expected FPGA part {mismatch} for {board}, found {part}" in result.stderr
        )
    else:
        assert "PROGRAM\n" in result.stdout
    assert "CONNECT:-url 127.0.0.1:3219" in result.stdout
    assert result.stdout.endswith("CLOSE_TARGET\nDISCONNECT_SERVER\nCLOSE_MANAGER\n")
    assert ("FROST_PROGRAM_COMPLETE" in result.stdout) is not failed


@pytest.mark.parametrize("failure", [False, True])
def test_tcl_fetch_ila_capture_cleanup(tmp_path: Path, failure: bool) -> None:
    """capture_fetch_ila.tcl writes the CSV and closes its session, pass or fail.

    Stub Vivado commands stand in for the hardware manager and the ILA. Only
    commands Vivado has are stubbed, so a call to any other one fails.
    """
    csv = tmp_path / "fetch_ila.csv"
    harness = tmp_path / "mock-ila.tcl"
    harness.write_text("""
set actual_script [lindex $argv 0]
set argv [lrange $argv 1 end]
set argc [llength $argv]
proc open_hw_manager {} {puts OPEN_MANAGER}
proc connect_hw_server {args} {puts "CONNECT:$args"}
proc get_hw_targets {} {return {localhost:3219/xilinx_tcf/Xilinx/cable-1}}
proc current_hw_target {target} {puts "TARGET:$target"}
proc open_hw_target {} {puts OPEN_TARGET}
proc get_hw_devices {} {return device0}
proc current_hw_device {args} {return device0}
proc set_property {args} {}
proc refresh_hw_device {args} {}
proc get_hw_ilas {args} {return ila0}
proc get_hw_probes {args} {
    if {[lsearch -exact $args -filter] >= 0} {return probe0}
    return {probe0 probe1}
}
proc get_property {key object} {return $object}
proc report_property {args} {return "STATUS idle"}
proc run_hw_ila {ila} {puts "ARM:$ila"}
proc wait_on_hw_ila {args} {}
proc upload_hw_ila_data {ila} {
    if {$::env(TEST_UPLOAD_FAIL)} {error "injected upload failure"}
    return data0
}
proc write_hw_ila_data {args} {
    set fd [open [lindex $args end-1] w]
    puts $fd sample
    close $fd
}
proc close_hw_target {} {puts CLOSE_TARGET}
proc disconnect_hw_server {} {puts DISCONNECT_SERVER}
proc close_hw_manager {} {puts CLOSE_MANAGER}
source $actual_script
""")
    env = os.environ.copy()
    env["TEST_UPLOAD_FAIL"] = str(int(failure))
    result = subprocess.run(
        [
            "tclsh",
            str(harness),
            str(ROOT / "fpga/debug/capture_fetch_ila.tcl"),
            TARGET,
            str(tmp_path / "x3_frost.ltx"),
            str(csv),
            "*fault",
            "*pc*",
            "eq16'hX5E4",
            "3072",
            "1",
            "192.0.2.7",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )
    assert result.returncode == int(failure), result.stderr
    assert "CONNECT:-url 192.0.2.7:3121" in result.stdout
    assert "ARM:ila0" in result.stdout
    assert result.stdout.endswith("CLOSE_TARGET\nDISCONNECT_SERVER\nCLOSE_MANAGER\n")
    assert csv.exists() is not failure
    assert ("injected upload failure" in result.stderr) is failure


@pytest.mark.parametrize("app", [*loader.VALID_APPS, "unregistered_app"])
def test_tcl_loader_app_preflight_never_opens_manager(tmp_path: Path, app: str) -> None:
    """Validate apps before opening the hardware manager.

    Listed apps fail on their missing BRAM image; unlisted apps fail on name.
    """
    harness = tmp_path / "mock.tcl"
    harness.write_text("""
set actual_script [lindex $argv 0]
set argv [lrange $argv 1 end]
set argc [llength $argv]
proc open_hw_manager {} {puts SHOULD_NOT_OPEN}
source $actual_script
""")
    result = subprocess.run(
        [
            "tclsh",
            str(harness),
            str(ROOT / "fpga/load_software/load_software.tcl"),
            str(tmp_path),
            app,
            TARGET,
            "",
            "1",
            "127.0.0.1:3219",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1
    if app in loader.VALID_APPS:
        assert "BRAM image" in result.stderr, result.stdout + result.stderr
        assert "Invalid software app" not in result.stdout
    else:
        assert f"Invalid software app '{app}'" in result.stdout
    assert "SHOULD_NOT_OPEN" not in result.stdout


# The properties of the two JTAG-to-AXI masters of a DDR-enabled build: an
# AXI4-Lite BRAM loader and a full-AXI4 DDR loader. A master has a cell name
# only when a probes file is loaded.
BRAM_MASTER = {"CELL_NAME": "jtag_to_axi_bridge", "PROTOCOL": "AXI4_Lite"}
DDR_MASTER = {"CELL_NAME": "ddr_subsys/jtag_axi_ddr", "PROTOCOL": "AXI4_Full"}


def _tcl_dict(mapping: dict[str, str]) -> str:
    return " ".join(f"{key} {{{value}}}" for key, value in mapping.items())


def _run_tcl_loader(
    tmp_path: Path,
    *,
    board: str | None = "x3",
    part: str = "xcu26_ux35",
    app: str = "debug_target",
    bram_image: str = "00000013\n",
    ddr_image: str = "00000013\n",
    fail_at: int | None = None,
    hooks: dict[str, str] | None = None,
    masters: dict[str, dict[str, str]] | None = None,
    tag_table: str | None = None,
    responses: dict[str, str] | None = None,
    run_raises: bool = False,
    run_error: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the loader with a simulated device and trace its completed AXI writes.

    Write number ``fail_at``, counting from zero, fails without reaching the bus.
    ``masters`` maps each JTAG-to-AXI master, in enumeration order, to the
    properties it reports. ``tag_table`` is the loader's 8th argument; only with
    it "0" or "1" may the loader read, to probe for a capability tag table.
    ``responses`` gives the AXI response of the transaction named by a key, as
    a capability design reports refusals; the others are OKAY. As in Vivado, a
    response is a property of the master, not of the transaction, and shows what
    refresh_hw_axi last read. ``run_raises`` makes run_hw_axi itself fail on a
    response other than OKAY.
    """
    if masters is None:
        masters = {"bram": BRAM_MASTER, "ddr": DDR_MASTER}
    app_dir = tmp_path / "sw/apps" / app
    app_dir.mkdir(parents=True)
    (app_dir / "sw.txt").write_text(bram_image)
    (app_dir / "sw_ddr.txt").write_text(ddr_image)
    harness = tmp_path / "mock-load.tcl"
    harness.write_text("""
set actual_script [lindex $argv 0]
set argv [lrange $argv 1 end]
set argc [llength $argv]
proc open_hw_manager {} {puts OPEN_MANAGER}
proc connect_hw_server {args} {puts "CONNECT:$args"}
proc get_hw_targets {} {return {localhost:3219/xilinx_tcf/Xilinx/cable-1}}
proc current_hw_target {target} {puts "TARGET:$target"}
proc open_hw_target {} {puts OPEN_TARGET}
proc get_hw_devices {} {return device0}
proc current_hw_device {device} {}
proc refresh_hw_device {device} {puts "REFRESH:$device"}
proc reset_hw_axi {axis} {
    puts RESET
    foreach m $axis {
        dict set ::core_status $m {STATUS.RRESP OKAY STATUS.BRESP OKAY}
    }
}
proc set_property {key value object} {puts "PROPERTY:$key:$value:$object"}
proc get_hw_axis {args} {
    puts "AXIS:$args"
    if {[llength $args] == 0 || [lindex $args 0] eq "-of_objects"} {
        return [dict keys $::env(TEST_AXI_MASTERS)]
    }
    return [lindex $args 0]
}
proc get_property {key object} {
    if {$key eq "PART"} {
        puts "PART:$object"
        return $::env(TEST_PART)
    }
    if {$key eq "NAME"} {return $object}
    if {[string match STATUS.* $key]} {
        return [dict get $::shown_status $object $key]
    }
    # Reading a property that an object does not have is an error.
    return [dict get $::env(TEST_AXI_MASTERS) $object $key]
}
proc create_hw_axi_txn {name axi args} {
    if {[info exists ::transactions($name)]} {error "transaction $name exists"}
    set ::master($name) $axi
    if {[dict get $args -type] eq "read" && $::env(TEST_PROBE) ne ""} {
        set ::transactions($name) "read:$axi:[dict get $args -address]:[dict get $args -len]"
        return
    }
    if {[dict get $args -type] ne "write"} {error "unexpected read $name"}
    set data [dict get $args -data]
    set beats [dict get $args -len]
    if {[string length $data] != 8 * $beats} {
        error "burst length mismatch on $name: len=$beats data_chars=[string length $data]"
    }
    set ::transactions($name) "$axi:[dict get $args -address]:$data"
}
proc get_hw_axi_txns {pattern} {
    return [lsort -dictionary [array names ::transactions $pattern]]
}
proc delete_hw_axi_txn {names} {
    foreach name $names {unset ::transactions($name)}
}
set completed_writes 0
set core_status {}
set shown_status {}
proc run_hw_axi {names} {
    foreach name $names {
        set read [string match "read:*" $::transactions($name)]
        if {!$read && $::completed_writes == $::env(TEST_FAIL_AT)} {
            error "injected transfer failure"
        }
        if {$read} {
            puts "READ:$name:$::transactions($name)"
        } else {
            incr ::completed_writes
            puts "WRITE:$name:$::transactions($name)"
        }
        # The core keeps the response of its last read and of its last write.
        set response OKAY
        if {[dict exists $::env(TEST_RESPONSES) $name]} {
            set response [dict get $::env(TEST_RESPONSES) $name]
        }
        if {$response eq "MISSING"} {
            # A core whose properties have other names.
            dict set ::core_status $::master($name) {STATUS.OTHER unknown}
            if {$read && $::env(TEST_RUN_ERROR) ne ""} {
                error $::env(TEST_RUN_ERROR)
            }
            continue
        }
        set property [expr {$read ? "STATUS.RRESP" : "STATUS.BRESP"}]
        dict set ::core_status $::master($name) $property $response
        if {$read && $::env(TEST_RUN_ERROR) ne ""} {
            error $::env(TEST_RUN_ERROR)
        }
        if {$response ne "OKAY" && $::env(TEST_RUN_RAISES) eq "1"} {
            error "AXI transaction error condition"
        }
    }
}
proc list_property {object} {
    if {![dict exists $::shown_status $object]} {return {}}
    return [dict keys [dict get $::shown_status $object]]
}
proc refresh_hw_axi {axi} {
    if {[dict exists $::core_status $axi]} {
        dict set ::shown_status $axi [dict get $::core_status $axi]
    }
}
proc after {milliseconds} {puts "PAUSE:$milliseconds"}
proc close_hw_target {} {puts CLOSE_TARGET}
proc disconnect_hw_server {} {puts DISCONNECT_SERVER}
proc close_hw_manager {} {puts CLOSE_MANAGER}
source $actual_script
""")
    env = os.environ.copy()
    env["TEST_FAIL_AT"] = str(-1 if fail_at is None else fail_at)
    env["TEST_PART"] = part
    env["TEST_PROBE"] = "1" if tag_table in ("0", "1") else ""
    # Unless told otherwise, the design fits the image: one with a tag table
    # refuses the probe.
    fitting = {"tagprobe": "DECERR"} if tag_table == "1" else {}
    env["TEST_RESPONSES"] = _tcl_dict({**fitting, **(responses or {})})
    env["TEST_RUN_RAISES"] = str(int(run_raises))
    env["TEST_RUN_ERROR"] = run_error or ""
    env["TEST_AXI_MASTERS"] = _tcl_dict(
        {name: _tcl_dict(properties) for name, properties in masters.items()}
    )
    env.pop("FROST_ILA_ARM_HOOK", None)
    env.pop("FROST_ILA_COLLECT_HOOK", None)
    env.update(hooks or {})
    return subprocess.run(
        [
            "tclsh",
            str(harness),
            str(ROOT / "fpga/load_software/load_software.tcl"),
            str(tmp_path),
            app,
            TARGET,
            "",
            "1",
            "127.0.0.1:3219",
            *([board] if board is not None else []),
            *([tag_table] if tag_table is not None else []),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )


@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.parametrize("ddr_words", [0, 1, 2])
def test_tcl_loader_transfer_and_cleanup(
    tmp_path: Path, failure: bool, ddr_words: int
) -> None:
    """The loader transfers both images and disconnects on success or failure."""
    result = _run_tcl_loader(
        tmp_path, fail_at=0 if failure else None, ddr_image="00000013\n" * ddr_words
    )
    assert result.returncode == int(failure), result.stderr
    assert "CONNECT:-url 127.0.0.1:3219" in result.stdout
    assert result.stdout.endswith("CLOSE_TARGET\nDISCONNECT_SERVER\nCLOSE_MANAGER\n")
    assert ("FROST_LOAD_COMPLETE" in result.stdout) is not failure
    if not failure:
        assert ("words into DDR" in result.stdout) == bool(ddr_words)
        if ddr_words:
            assert f"Loaded {ddr_words} DDR words" in result.stdout


@pytest.mark.parametrize("board,part,mismatch", HARDWARE_PART_CASES)
def test_tcl_loader_checks_part_before_device_access(
    tmp_path: Path, board: str, part: str, mismatch: str | None
) -> None:
    """Check the opened device before refresh, reset, probes or writes."""
    result = _run_tcl_loader(tmp_path, board=board, part=part)
    assert result.returncode == int(mismatch is not None), result.stderr
    assert "OPEN_TARGET\nPART:device0\n" in result.stdout
    assert result.stdout.endswith("CLOSE_TARGET\nDISCONNECT_SERVER\nCLOSE_MANAGER\n")
    if mismatch is not None:
        assert (
            f"Expected FPGA part {mismatch} for {board}, found {part}" in result.stderr
        )
        for event in ("REFRESH:", "AXIS:", "RESET", "WRITE:", "FROST_LOAD_COMPLETE"):
            assert event not in result.stdout
    else:
        assert (
            "PART:device0\nREFRESH:device0\nAXIS:-of_objects device0" in result.stdout
        )
        assert "FROST_LOAD_COMPLETE" in result.stdout


def test_tcl_loader_six_argument_call(tmp_path: Path) -> None:
    """Direct callers without a board keep their server argument and transfer."""
    result = _run_tcl_loader(tmp_path, board=None)
    assert result.returncode == 0, result.stderr
    assert "CONNECT:-url 127.0.0.1:3219" in result.stdout
    assert "PART:" not in result.stdout
    assert "FROST_LOAD_COMPLETE" in result.stdout


@pytest.mark.parametrize("board", ["", "unknown"])
def test_tcl_loader_invalid_board(tmp_path: Path, board: str) -> None:
    """Reject an invalid explicit board before discovery."""
    result = _run_tcl_loader(tmp_path, board=board)
    assert result.returncode == 1
    assert "Invalid board" in result.stderr
    assert "OPEN_MANAGER" not in result.stdout


# The low BRAM fills the lower half of the loader's window. The window's last
# word takes the load commands.
BRAM_WORDS = 1 << 16
WINDOW_WORDS = 2 * BRAM_WORDS
COMMAND_WORD = WINDOW_WORDS - 1
HOLD_COMMAND = 0x484F4C44
RELEASE_KEY = 0x444F4E45
PARKED_WORD = 0x0000006F  # jal x0, 0
RELEASE_TIMER_MS = 1666  # Legacy release timer used by the replay
# The images of the program that is running when a load starts.
OLD_BRAM = {n: 0x3000_0013 + n for n in range(4)}
OLD_DDR = {n: 0x4000_0013 + n for n in range(4)}


def _running(
    held: bool,
    bram: dict[int, int],
    ddr: dict[int, int],
    bram_image: dict[int, int],
    ddr_image: dict[int, int],
) -> str:
    """Name what the CPU runs: held, parked, old, new or partial."""
    if held:
        return "held"
    if bram[0] == PARKED_WORD:
        return "parked"
    if bram.items() >= OLD_BRAM.items() and ddr.items() >= OLD_DDR.items():
        return "old"
    if bram.items() >= bram_image.items() and ddr.items() >= ddr_image.items():
        return "new"
    return "partial"


def _completed_writes(output: str) -> list[tuple[str, int, list[int]]]:
    """Return each write that reached the bus as (master, word address, words)."""
    writes = []
    for line in output.splitlines():
        if line.startswith("WRITE:"):
            _, _, axi, address, data = line.split(":")
            # The rightmost word of a burst goes to the lowest address.
            words = [int(data[end - 8 : end], 16) for end in range(len(data), 0, -8)]
            assert int(address, 16) % 4 == 0
            writes.append((axi, int(address, 16) // 4, words))
    return writes


def _replay(
    output: str, window_words: int
) -> Iterator[tuple[bool, dict[int, int], dict[int, int]]]:
    """Yield the CPU hold, the low BRAM and the DDR after each write and pause.

    The CPU starts out running OLD_BRAM and OLD_DDR. An FPGA image with the
    512 KiB window holds the CPU until the release key. One with a 256 KiB
    window drops the command address's top bit, and a timer releases the CPU
    RELEASE_TIMER_MS after the last write.
    """
    held = False
    bram = dict(OLD_BRAM)
    ddr = dict(OLD_DDR)
    for line in output.splitlines():
        if line.startswith("PAUSE:"):
            expired = int(line.removeprefix("PAUSE:")) >= RELEASE_TIMER_MS
            held = held and not (expired and window_words == BRAM_WORDS)
            yield held, bram, ddr
        if not line.startswith("WRITE:"):
            continue
        [(axi, address, words)] = _completed_writes(line)
        if axi == "ddr":
            assert held, "DDR changed under a running program"
            ddr.update(enumerate(words, address))
        else:
            [word] = words
            held = held or address == COMMAND_WORD
            assert held, "BRAM changed under a running program"
            if address % window_words < BRAM_WORDS:
                bram[address % window_words] = word
            released = (address, word) == (COMMAND_WORD, RELEASE_KEY)
            held = window_words == BRAM_WORDS or not released
        yield held, bram, ddr


@pytest.mark.parametrize(
    "window_words", [WINDOW_WORDS, BRAM_WORDS], ids=["command", "timer"]
)
@pytest.mark.parametrize(
    ("app", "bram_words", "ddr_words"),
    [
        ("hello_world", 1, 0),
        ("hello_world", 200, 0),
        ("ddr_test", 130, 2),
        # More than one DDR batch of 128 bursts and one BRAM batch of 64 words.
        ("linux_boot", 66, 40_000),
    ],
)
def test_tcl_loader_never_exposes_a_partial_image(
    tmp_path: Path, app: str, bram_words: int, ddr_words: int, window_words: int
) -> None:
    """A load never runs a partial image, and the loader's pause starts nothing.

    With the release command the CPU stays held until the last write, and then
    runs the whole new image. An FPGA image with only the timer releases it
    during the pause, onto the parked word, so the release key does not restart
    a program that is already running. The new first word appears only over a
    complete image, so a release at any later point runs a whole program.
    """
    bram_image = {n: 0x1000_0013 + n for n in range(bram_words)}
    ddr_image = {n: 0x2000_0013 + n for n in range(ddr_words)}
    result = _run_tcl_loader(
        tmp_path,
        app=app,
        bram_image="".join(f"{word:08x}\n" for word in bram_image.values()),
        ddr_image="".join(f"{word:08x}\n" for word in ddr_image.values()),
    )
    assert result.returncode == 0, result.stderr
    assert f"Loaded {bram_words - 1} of {bram_words} BRAM words" in result.stdout

    writes = _completed_writes(result.stdout)
    hold = ("bram", COMMAND_WORD, [HOLD_COMMAND])
    assert writes[:2] == [hold, ("bram", 0, [PARKED_WORD])]
    assert writes[-3:] == [
        hold,
        ("bram", 0, [bram_image[0]]),
        ("bram", COMMAND_WORD, [RELEASE_KEY]),
    ]
    body = [write for write in writes[2:-3] if write[0] == "bram"]
    assert [address for _, address, _ in body] == list(range(1, bram_words))

    states = []
    for held, bram, ddr in _replay(result.stdout, window_words):
        states.append(_running(held, bram, ddr, bram_image, ddr_image))
        if bram[0] == bram_image[0]:
            assert bram.items() >= bram_image.items()
            assert ddr.items() >= ddr_image.items()
    # The pause is a step too, and is followed by the hold, the first word and
    # the key.
    before_pause = len(writes) - 3
    assert states == (
        ["held"] * len(writes) + ["new"]
        if window_words == WINDOW_WORDS
        else ["held"] * before_pause + ["parked"] + ["held"] * 3
    )


@pytest.mark.parametrize(
    "window_words", [WINDOW_WORDS, BRAM_WORDS], ids=["command", "timer"]
)
def test_tcl_loader_stall_past_the_timer(tmp_path: Path, window_words: int) -> None:
    """What the CPU runs if the host stalls for longer than the release timer.

    The release command holds the CPU through a stall anywhere. An FPGA image
    with only the timer restarts the outgoing program when the stall falls
    between the hold command and the parked word. It starts the new program,
    which the release key then resets once, when the stall falls between the
    first word and the key. After every other step, the loader's pause included,
    the CPU runs only the parked word.
    """
    bram_image = {n: 0x1000_0013 + n for n in range(3)}
    ddr_image = {n: 0x2000_0013 + n for n in range(2)}
    result = _run_tcl_loader(
        tmp_path,
        bram_image="".join(f"{word:08x}\n" for word in bram_image.values()),
        ddr_image="".join(f"{word:08x}\n" for word in ddr_image.values()),
    )
    assert result.returncode == 0, result.stderr

    # A stall changes no memory, and only the timer ends a hold during one. The
    # steps are the hold, the park, the DDR burst, two BRAM words, the pause,
    # the hold, the first word and the key.
    stalled = [
        _running(
            held and window_words == WINDOW_WORDS, bram, ddr, bram_image, ddr_image
        )
        for held, bram, ddr in _replay(result.stdout, window_words)
    ]
    assert stalled == (
        ["held"] * 8 + ["new"]
        if window_words == WINDOW_WORDS
        else ["old"] + ["parked"] * 6 + ["new"] * 2
    )


@pytest.mark.parametrize(
    "board, part, offset",
    (
        ("x3", "xcu26_ux35", "0x3f800000"),
        ("vcu118", "xcvu9p-flga2104-2L-e", "0x7f000000"),
    ),
)
@pytest.mark.parametrize("run_raises", [False, True])
@pytest.mark.parametrize("response", ["OKAY", "DECERR"])
@pytest.mark.parametrize("tag_table", ["0", "1"])
def test_tcl_loader_probes_for_a_tag_table(
    tmp_path: Path,
    board: str,
    part: str,
    offset: str,
    tag_table: str,
    response: str,
    run_raises: bool,
) -> None:
    """An image is refused on a design whose tag table it was not built for."""
    result = _run_tcl_loader(
        tmp_path,
        board=board,
        part=part,
        tag_table=tag_table,
        responses={"tagprobe": response},
        run_raises=run_raises,
    )
    assert f"READ:tagprobe:read:ddr:{offset}:1" in result.stdout
    writes = _completed_writes(result.stdout)
    # Only a design with a tag table refuses the read.
    if (response == "DECERR") != (tag_table == "1"):
        assert result.returncode == 1
        has = "has a" if tag_table == "0" else "has no"
        assert f"The programmed design {has} capability tag table" in result.stderr
        assert not writes
    else:
        assert result.returncode == 0, result.stderr
        assert "WARNING:" not in result.stdout
        assert writes[-1] == ("bram", COMMAND_WORD, [RELEASE_KEY])


@pytest.mark.parametrize("run_raises", [False, True])
def test_tcl_loader_goes_on_after_another_probe_failure(
    tmp_path: Path, run_raises: bool
) -> None:
    """Only a design with a tag table answers DECERR: another error warns."""
    result = _run_tcl_loader(
        tmp_path,
        tag_table="0",
        responses={"tagprobe": "SLVERR"},
        run_raises=run_raises,
    )
    assert result.returncode == 0, result.stderr
    assert (
        "WARNING: could not read DDR offset 0x3f800000: response 'SLVERR' from ddr"
        in result.stdout
    )
    assert _completed_writes(result.stdout)[-1] == ("bram", COMMAND_WORD, [RELEASE_KEY])


@pytest.mark.parametrize("run_raises", [False, True])
@pytest.mark.parametrize("response", ["OKAY", "DECERR", "SLVERR"])
def test_tcl_capability_loads_check_every_ddr_write(
    tmp_path: Path, response: str, run_raises: bool
) -> None:
    """A refused DDR write stops the load before the CPU is released."""
    result = _run_tcl_loader(
        tmp_path,
        ddr_image="00000013\n" * 3,
        tag_table="1",
        responses={"ddrwr0": response},
        run_raises=run_raises,
    )
    assert result.stdout.count("READ:") == 1  # the probe
    released = ("bram", COMMAND_WORD, [RELEASE_KEY])
    if response == "OKAY":
        assert result.returncode == 0, result.stderr
        assert _completed_writes(result.stdout)[-1] == released
    else:
        assert result.returncode == 1
        assert f"DDR write refused: response '{response}'" in result.stderr
        assert "(transfer ddrwr0). STATUS: " in result.stderr
        assert released not in _completed_writes(result.stdout)


@pytest.mark.parametrize(
    "name, response, said",
    (
        ("tagprobe", "MISSING", "no STATUS.RRESP on ddr. STATUS: STATUS.OTHER=unknown"),
        ("tagprobe", "SLVERR", "'SLVERR' from ddr. STATUS: STATUS.RRESP=SLVERR"),
        ("ddrwr0", "MISSING", "no STATUS.BRESP on ddr (transfer ddrwr0). STATUS:"),
    ),
    ids=["probe-missing", "probe-error", "write-missing"],
)
def test_tcl_capability_loads_stop_without_an_answer(
    tmp_path: Path, name: str, response: str, said: str
) -> None:
    """A capability load it cannot check stops and names the STATUS properties."""
    result = _run_tcl_loader(
        tmp_path,
        ddr_image="00000013\n" * 3,
        tag_table="1",
        responses={name: response},
    )
    assert result.returncode == 1
    assert said in result.stderr
    released = ("bram", COMMAND_WORD, [RELEASE_KEY])
    assert released not in _completed_writes(result.stdout)


def test_tcl_capability_load_stops_without_ddr_master(tmp_path: Path) -> None:
    """A capability image must stop before holding the CPU when no DDR master exists."""
    result = _run_tcl_loader(
        tmp_path / "cap",
        ddr_image="",
        masters={"bram": BRAM_MASTER},
        tag_table="1",
    )
    assert result.returncode == 1
    assert "DDR master missing" in result.stderr
    assert not _completed_writes(result.stdout)

    # A design recorded without capabilities still loads BRAM-only without probing.
    plain = _run_tcl_loader(
        tmp_path / "plain",
        ddr_image="",
        masters={"bram": BRAM_MASTER},
        tag_table="",
    )
    assert plain.returncode == 0, plain.stderr
    assert "READ:" not in plain.stdout
    assert _completed_writes(plain.stdout)[-1] == ("bram", COMMAND_WORD, [RELEASE_KEY])


@pytest.mark.parametrize("tag_table", ["1", "0"])
@pytest.mark.parametrize("response", ["MISSING", "SLVERR", "OKAY"])
def test_tcl_probe_ignores_decerr_in_run_error_message(
    tmp_path: Path, tag_table: str, response: str
) -> None:
    """A failed read mentioning DECERR in its error text must not pass as DECERR."""
    result = _run_tcl_loader(
        tmp_path,
        ddr_image="",
        tag_table=tag_table,
        responses={"tagprobe": response},
        run_error="transport failure after prior DECERR",
    )
    if tag_table == "1":
        assert result.returncode == 1
        assert "Cannot check the programmed design:" in result.stderr
        assert "STATUS:" in result.stderr
        assert not _completed_writes(result.stdout)
    else:
        assert result.returncode == 0, result.stderr
        assert "WARNING: could not read DDR offset 0x3f800000:" in result.stdout
        assert "has a capability tag table" not in result.stderr


@pytest.mark.parametrize(
    ("response", "tag_table", "expect_ok", "fragment"),
    [
        ("  decerr \t", "1", True, ""),
        ("  decerr \t", "0", False, "has a capability tag table"),
        (" okay ", "0", True, ""),
        (" okay ", "1", False, "has no capability tag table"),
        ("0b00", "0", True, ""),
        ("0b00", "1", False, "has no capability tag table"),
        ("NOT_DECERR", "1", False, "STATUS.RRESP=NOT_DECERR"),
        ("3", "1", False, "STATUS.RRESP=3"),
        ("0b11", "1", False, "STATUS.RRESP=0b11"),
    ],
)
def test_tcl_probe_matches_exact_refreshed_status_only(
    tmp_path: Path, response: str, tag_table: str, expect_ok: bool, fragment: str
) -> None:
    """Compare the trimmed refreshed STATUS.RRESP exactly (ignoring case and blanks)."""
    result = _run_tcl_loader(
        tmp_path,
        ddr_image="",
        tag_table=tag_table,
        responses={"tagprobe": response},
    )
    assert (result.returncode == 0) is expect_ok, result.stderr
    if fragment:
        assert fragment in result.stderr
        assert not _completed_writes(result.stdout)


def test_tcl_probe_requires_refresh_success(tmp_path: Path) -> None:
    """A failed refresh_hw_axi must not pass a capability probe."""
    hook = tmp_path / "fail_refresh.tcl"
    hook.write_text(
        "dict set ::shown_status ddr STATUS.RRESP DECERR\n"
        'proc refresh_hw_axi {axi} {error "refresh failed: DECERR"}\n'
    )
    result = _run_tcl_loader(
        tmp_path,
        ddr_image="",
        tag_table="1",
        hooks={"FROST_ILA_ARM_HOOK": str(hook)},
    )
    assert result.returncode == 1
    assert "Cannot check the programmed design: could not refresh ddr" in result.stderr
    assert "STATUS:" in result.stderr
    assert not _completed_writes(result.stdout)


@pytest.mark.parametrize("tag_table", ["1", "0"])
@pytest.mark.parametrize("prior", ["DECERR", "SLVERR", "MISSING"])
def test_tcl_probe_rejects_retained_decerr_after_aborted_read(
    tmp_path: Path, tag_table: str, prior: str
) -> None:
    """An aborted read that leaves prior DECERR must be classified as unknown."""
    hook = tmp_path / "abort_read.tcl"
    if prior == "MISSING":
        init = "dict set ::core_status ddr {STATUS.OTHER unknown}\n"
        after = "dict set ::core_status ddr STATUS.RRESP DECERR\n"
    else:
        init = (
            f"dict set ::core_status ddr {{STATUS.RRESP {prior} STATUS.BRESP OKAY}}\n"
        )
        after = (
            ""
            if prior == "DECERR"
            else "dict set ::core_status ddr STATUS.RRESP DECERR\n"
        )
    hook.write_text(
        init
        + "rename run_hw_axi orig_run_hw_axi\n"
        + "proc run_hw_axi {names} {\n"
        + '    if {$names eq "tagprobe"} {\n'
        + f"        {after}"
        + '        error "read aborted before AXI response"\n'
        + "    }\n"
        + "    orig_run_hw_axi $names\n"
        + "}\n"
    )
    result = _run_tcl_loader(
        tmp_path,
        ddr_image="",
        tag_table=tag_table,
        hooks={"FROST_ILA_ARM_HOOK": str(hook)},
    )
    if tag_table == "1":
        assert result.returncode == 1
        assert "Cannot check the programmed design:" in result.stderr
        assert "was not preceded by OKAY" in result.stderr
        assert "STATUS:" in result.stderr
        assert not _completed_writes(result.stdout)
    else:
        assert result.returncode == 0, result.stderr
        assert "WARNING: could not read DDR offset 0x3f800000:" in result.stdout
        assert "has a capability tag table" not in result.stderr


@pytest.mark.parametrize("tag_table", ["1", "0"])
def test_tcl_probe_accepts_completed_refusal_that_raises(
    tmp_path: Path, tag_table: str
) -> None:
    """A read that transitions OKAY -> DECERR and raises counts as DECERR."""
    result = _run_tcl_loader(
        tmp_path,
        ddr_image="",
        tag_table=tag_table,
        responses={"tagprobe": "DECERR"},
        run_raises=True,
    )
    if tag_table == "1":
        assert result.returncode == 0, result.stderr
        assert _completed_writes(result.stdout)[-1] == (
            "bram",
            COMMAND_WORD,
            [RELEASE_KEY],
        )
    else:
        assert result.returncode == 1
        assert "The programmed design has a capability tag table" in result.stderr
        assert not _completed_writes(result.stdout)


@pytest.mark.parametrize(
    "hook, error",
    (
        # The image reaches the table, here moved down to eight bytes.
        ("proc frost_ddr_data_bytes {bytes} {return 8}", "reaches the capability"),
        # A hold that never happened.
        ("proc hold_image_load {axi} {}", "only after hold_image_load"),
    ),
    ids=["limit", "hold"],
)
def test_tcl_capability_loads_stay_held_and_below_the_table(
    tmp_path: Path, hook: str, error: str
) -> None:
    """A capability image ends below the table and is written only while held."""
    script = tmp_path / "hook.tcl"
    script.write_text(hook + "\n")
    result = _run_tcl_loader(
        tmp_path,
        ddr_image="00000013\n" * 3,
        tag_table="1",
        hooks={"FROST_ILA_ARM_HOOK": str(script)},
    )
    assert result.returncode == 1
    assert error in result.stderr
    assert not [w for w in _completed_writes(result.stdout) if w[0] == "ddr"]


@pytest.mark.parametrize("tag_table", [True, False], ids=["capability", "without-rvy"])
def test_loader_gives_the_tcl_script_the_design(
    monkeypatch: pytest.MonkeyPatch, tag_table: bool
) -> None:
    """The Tcl loader bounds capability loads and probes for the others."""
    monkeypatch.setattr(loader, "DEFAULT_RVY", tag_table)
    monkeypatch.setattr(sys, "argv", ["load", "x3", "hello_world", "--skip-build"])
    monkeypatch.delenv("FROST_LINUX_RVY_HYBRID", raising=False)
    validated: list[bool] = []

    def validate(*_args: Any, **kwargs: Any) -> None:
        validated.append(kwargs.get("tag_table", False))

    monkeypatch.setattr(loader, "validate_prebuilt_app", validate)
    monkeypatch.setattr(loader, "_read_build_config", lambda _dir: {})
    monkeypatch.setattr(loader, "image_design_error", lambda *a, **k: None)
    monkeypatch.setattr(loader, "select_target", lambda *a, **k: TARGET)
    commands: list[list[str]] = []
    monkeypatch.setattr(loader, "run_vivado", lambda command: commands.append(command))
    loader.main()
    assert validated == [tag_table]
    assert commands[0][-2:] == ["x3", "1" if tag_table else "0"]


def test_loader_asks_no_probe_of_a_recorded_plain_design(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A design recorded without capabilities loads a plain image unprobed."""
    record = {
        "vector": False,
        "vlen": 0,
        "cpu_clock_hz": int(loader.BOARD_CONFIG["vcu118"]["clock_freq"]),
        "rvy": False,
        "rvy_hybrid": False,
    }
    monkeypatch.setattr(loader, "DEFAULT_RVY", False)
    for name in ("FROST_CPU_CLK_HZ", "FROST_LINUX_RVY_HYBRID", "FROST_PURECAP"):
        monkeypatch.delenv(name, raising=False)
    argv = ["load", "vcu118", "hello_world", "--skip-build"]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(
        loader, "Vcu118Target", lambda *a, **k: SimpleNamespace(read=lambda: record)
    )
    monkeypatch.setattr(loader, "validate_prebuilt_app", lambda *a, **k: {})
    monkeypatch.setattr(loader, "_read_build_config", lambda _dir: {})
    monkeypatch.setattr(loader, "image_design_error", lambda *a, **k: None)
    monkeypatch.setattr(loader, "select_target", lambda *a, **k: TARGET)
    commands: list[list[str]] = []
    monkeypatch.setattr(loader, "run_vivado", lambda command: commands.append(command))
    loader.main()
    assert commands[-1][-2:] == ["vcu118", ""]


@pytest.mark.parametrize("fail_at", range(8))
def test_tcl_loader_failure_never_releases_the_cpu(
    tmp_path: Path, fail_at: int
) -> None:
    """Whichever write fails, the loader stops there and sends no release."""
    bram_image, ddr_image = "00000013\n" * 3, "00000013\n" * 2
    passing = _run_tcl_loader(
        tmp_path / "pass", bram_image=bram_image, ddr_image=ddr_image
    )
    writes = _completed_writes(passing.stdout)
    # Hold, park, one DDR burst, two BRAM words, hold, first BRAM word, release.
    assert len(writes) == 8

    result = _run_tcl_loader(
        tmp_path / "fail", bram_image=bram_image, ddr_image=ddr_image, fail_at=fail_at
    )
    assert result.returncode == 1
    assert "injected transfer failure" in result.stderr
    assert _completed_writes(result.stdout) == writes[:fail_at]
    assert all(held for held, _, _ in _replay(result.stdout, WINDOW_WORDS))
    # The last three writes follow the sentinel. The loader's exit code reports
    # their failure.
    assert ("FROST_LOAD_COMPLETE" in result.stdout) is (fail_at >= 5)
    assert result.stdout.endswith("CLOSE_TARGET\nDISCONNECT_SERVER\nCLOSE_MANAGER\n")


def test_tcl_loader_releases_between_sentinel_and_capture(tmp_path: Path) -> None:
    """The host gets the sentinel and time to listen before the CPU runs.

    The arm hook runs before the first write. The collect hook runs after the
    release, because the running program causes the trigger.
    """
    hooks = {}
    for event in ("arm", "collect"):
        hook = tmp_path / f"{event}.tcl"
        hook.write_text(f"puts EVENT:{event}\n")
        hooks[f"FROST_ILA_{event.upper()}_HOOK"] = str(hook)
    result = _run_tcl_loader(
        tmp_path, bram_image="\n \t00ABcdef \r\n\n 00000013\n", hooks=hooks
    )
    assert result.returncode == 0, result.stderr
    events = [
        line
        for line in result.stdout.splitlines()
        if line.startswith(("EVENT:", "WRITE:", "PAUSE:", "FROST_LOAD_COMPLETE"))
    ]
    assert events == [
        "EVENT:arm",
        "WRITE:loadhold:bram:0x0007fffc:484F4C44",
        "WRITE:loadpark:bram:0x00000000:0000006F",
        "WRITE:ddrwr0:ddr:0x00000000:00000013",
        "WRITE:bramwr0:bram:0x00000004:00000013",
        "FROST_LOAD_COMPLETE",
        "PAUSE:2000",
        "WRITE:loadhold:bram:0x0007fffc:484F4C44",
        "WRITE:loadfirst:bram:0x00000000:00ABcdef",
        "WRITE:loaddone:bram:0x0007fffc:444F4E45",
        "EVENT:collect",
    ]


@pytest.mark.parametrize("words", [BRAM_WORDS, BRAM_WORDS + 1])
def test_tcl_loader_checks_bram_image_size(tmp_path: Path, words: int) -> None:
    """A full BRAM reaches the first write. One more word never opens the target."""
    result = _run_tcl_loader(tmp_path, bram_image="00000013\n" * words, fail_at=0)
    oversized = words > BRAM_WORDS
    assert result.returncode == 1
    assert ("65537 words, but the low BRAM holds 65536" in result.stderr) is oversized
    assert ("OPEN_MANAGER" in result.stdout) is not oversized
    assert ("injected transfer failure" in result.stderr) is not oversized


@pytest.mark.parametrize("ddr_words", [0, 1])
def test_tcl_loader_rejects_blank_bram_image(tmp_path: Path, ddr_words: int) -> None:
    """A whitespace-only BRAM file must fail before any hardware access."""
    result = _run_tcl_loader(
        tmp_path, bram_image="\n \t\r\n ", ddr_image="00000013\n" * ddr_words
    )
    assert result.returncode == 1
    assert "BRAM image contains no data words" in result.stderr
    assert "OPEN_MANAGER" not in result.stdout
    assert "FROST_LOAD_COMPLETE" not in result.stdout


@pytest.mark.parametrize(
    ("total_words", "blank_lines", "blank_pos"),
    [
        (1, 0, 0),
        (1, 255, 0),
        (1, 256, 0),
        (257, 256, 256),
        (1301, 1, 0),
        (1301, 900, 0),
        (33_000, 512, 32_768),
    ],
)
def test_tcl_loader_writes_all_ddr_words_around_blank_lines(
    tmp_path: Path, total_words: int, blank_lines: int, blank_pos: int
) -> None:
    """Skip blank DDR lines without losing words or misaligning default bursts."""
    bram_words = [0x0010_0093, 0x01F0_9093, 0x0000_A103, 0x0000_006F]
    expected_ddr = {
        idx: (0x1234_5678 if total_words == 1 else 0x2000_0000 + idx)
        for idx in range(total_words)
    }
    ddr_word_lines = [f"{expected_ddr[idx]:08x}" for idx in range(total_words)]
    ddr_lines = (
        ddr_word_lines[:blank_pos] + [""] * blank_lines + ddr_word_lines[blank_pos:]
    )
    result = _run_tcl_loader(
        tmp_path,
        board=None,
        app="ddr_test",
        bram_image="".join(f"{word:08x}\n" for word in bram_words),
        ddr_image="\n".join(ddr_lines) + "\n",
    )
    assert result.returncode == 0, result.stderr
    assert f"Loaded {total_words} DDR words" in result.stdout

    writes = _completed_writes(result.stdout)
    ddr_bursts = [(addr, words) for axi, addr, words in writes if axi == "ddr"]
    written_ddr: dict[int, int] = {}
    for index, (word_addr, words) in enumerate(ddr_bursts):
        assert 1 <= len(words) <= 256
        if index + 1 < len(ddr_bursts):
            assert len(words) == 256
        start_byte = 4 * word_addr
        end_byte = start_byte + 4 * len(words) - 1
        assert start_byte // 4096 == end_byte // 4096, (
            f"DDR burst at 0x{start_byte:08x} ({len(words)} words) crosses 4 KiB"
        )
        for offset, word in enumerate(words):
            written_ddr[word_addr + offset] = word

    assert written_ddr == expected_ddr
    assert writes[-3:] == [
        ("bram", COMMAND_WORD, [HOLD_COMMAND]),
        ("bram", 0, [bram_words[0]]),
        ("bram", COMMAND_WORD, [RELEASE_KEY]),
    ]


@pytest.mark.parametrize(("limit", "count"), [(3, 1025), (255, 2051), (257, 257)])
def test_tcl_ddr_burst_limits(tmp_path: Path, limit: int, count: int) -> None:
    """Exercise the file2ddr length argument through the loader's AXI recorder."""
    hook = tmp_path / "burst.tcl"
    hook.write_text(
        "rename file2ddr load_ddr\n"
        f"proc file2ddr {{file axi}} {{load_ddr $file $axi {limit}}}\n"
    )
    image = [0x8000_0000 + index for index in range(count)]
    result = _run_tcl_loader(
        tmp_path,
        ddr_image="".join(f"{word:08X}\n" for word in image),
        hooks={"FROST_ILA_ARM_HOOK": str(hook)},
    )
    assert result.returncode == 0, result.stderr
    writes = _completed_writes(result.stdout)
    received: list[int] = []
    for axi, address, words in writes:
        if axi == "ddr":
            assert address == len(received)
            assert 1 <= len(words) <= min(limit, 256)
            assert address // 1024 == (address + len(words) - 1) // 1024
            received.extend(words)
    assert received == image
    assert writes[-1] == ("bram", COMMAND_WORD, [RELEASE_KEY])


@pytest.mark.parametrize(
    ("board", "part"), [("x3", "xcu26_ux35"), ("vcu118", "xcvu9p-flga2104-2L-e")]
)
@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize("extra", [0, 1])
def test_tcl_ddr_window(
    tmp_path: Path, board: str, part: str, explicit: bool, extra: int
) -> None:
    """Probe both sides of each JTAG memory limit without a multi-GiB file."""
    design = ecc.ECC_WINDOW_DESIGNS[board]
    ranges = ecc.JTAG_ASSIGNMENT.findall(design.read_text().replace("\\\n", " "))
    [(base, size)] = [
        (int(addr, 16), int(span, 16))
        for addr, span, name in ranges
        if name == ecc.DATA_SEGMENT
    ]
    assert base == 0 and size == ecc.ecc_window_base(board)
    count = size // 4 + extra
    hook = tmp_path / "count.tcl"
    hook.write_text(f"proc count_ddr_words {{filename}} {{return {count}}}\n")
    result = _run_tcl_loader(
        tmp_path,
        board=board if explicit else None,
        part=part,
        hooks={"FROST_ILA_ARM_HOOK": str(hook)},
    )
    assert result.returncode == 1
    writes = _completed_writes(result.stdout)
    assert writes[:2] == [
        ("bram", COMMAND_WORD, [HOLD_COMMAND]),
        ("bram", 0, [PARKED_WORD]),
    ]
    if extra:
        assert "DDR image exceeds" in result.stderr
        assert len(writes) == 2
    else:
        # The preflight accepts an exact fit. Only one word is actually
        # present, so the loader's independent second count prevents release.
        assert "DDR image word count mismatch" in result.stderr
        assert writes[2:] == [("ddr", 0, [0x13])]
    assert "FROST_LOAD_COMPLETE" not in result.stdout


def test_tcl_rejects_growth_before_writing_extra_words(tmp_path: Path) -> None:
    """The second pass cannot write past the checked length."""
    hook = tmp_path / "count.tcl"
    hook.write_text("proc count_ddr_words {filename} {return 256}\n")
    result = _run_tcl_loader(
        tmp_path,
        ddr_image="00000013\n" * 257,
        hooks={"FROST_ILA_ARM_HOOK": str(hook)},
    )
    assert result.returncode == 1
    assert "DDR image word count mismatch" in result.stderr
    assert "FROST_LOAD_COMPLETE" not in result.stdout
    for axi, addr, words in _completed_writes(result.stdout):
        if axi == "ddr":
            assert addr + len(words) <= 256


def test_tcl_loader_handles_trailing_whitespace_and_checks_ddr_count(
    tmp_path: Path,
) -> None:
    """Whitespace-only and trailing blanks load cleanly; a word-count mismatch aborts."""
    ddr_lines = [
        " \t ",
        "  deadbeef  ",
        "",
        "   \t",
        "cafe0001",
        *([""] * 300),
        " \t ",
    ]
    good = _run_tcl_loader(
        tmp_path / "good",
        app="ddr_test",
        ddr_image="\n".join(ddr_lines) + "\n",
    )
    assert good.returncode == 0, good.stderr
    ddr_writes = [
        (addr, words)
        for axi, addr, words in _completed_writes(good.stdout)
        if axi == "ddr"
    ]
    assert ddr_writes == [(0, [0xDEADBEEF, 0xCAFE0001])]

    mismatch_hook = tmp_path / "mismatch.tcl"
    mismatch_hook.write_text("proc count_ddr_words {filename} { return 3 }\n")
    bad = _run_tcl_loader(
        tmp_path / "bad",
        app="ddr_test",
        ddr_image="\n".join(ddr_lines) + "\n",
        hooks={"FROST_ILA_ARM_HOOK": str(mismatch_hook)},
    )
    assert bad.returncode == 1
    assert "DDR image word count mismatch: wrote 2 of 3 words" in bad.stderr
    assert "FROST_LOAD_COMPLETE" not in bad.stdout
    assert all(
        (axi, addr, words) != ("bram", COMMAND_WORD, [RELEASE_KEY])
        for axi, addr, words in _completed_writes(bad.stdout)
    )
    assert bad.stdout.endswith("CLOSE_TARGET\nDISCONNECT_SERVER\nCLOSE_MANAGER\n")


@pytest.mark.parametrize("target_file", ["bram", "ddr"])
@pytest.mark.parametrize(
    "bad_word",
    ["1234", "0123456789abcdef", "fade", "@address", "12345678\x00"],
)
def test_tcl_loader_rejects_malformed_image_words(
    tmp_path: Path, target_file: str, bad_word: str
) -> None:
    """Reject any nonblank BRAM or DDR line that is not eight hex digits before release."""
    valid_bram = "00100093\n0000006f\n"
    valid_ddr = "12345678\n"
    malformed = f"00000013\n\n{bad_word}\n87654321\n"
    result = _run_tcl_loader(
        tmp_path,
        board=None,
        app="ddr_test",
        bram_image=malformed if target_file == "bram" else valid_bram,
        ddr_image=malformed if target_file == "ddr" else valid_ddr,
    )
    assert result.returncode == 1
    expected_name = "sw.txt" if target_file == "bram" else "sw_ddr.txt"
    assert f"{expected_name}:3:" in result.stderr
    assert "Invalid 32-bit hex word" in result.stderr
    assert "FROST_LOAD_COMPLETE" not in result.stdout
    writes = _completed_writes(result.stdout)
    assert all(
        (axi, addr, words) != ("bram", COMMAND_WORD, [RELEASE_KEY])
        for axi, addr, words in writes
    )
    if target_file == "bram":
        assert writes == []
    else:
        assert all(axi != "ddr" for axi, _, _ in writes)
        assert result.stdout.endswith(
            "CLOSE_TARGET\nDISCONNECT_SERVER\nCLOSE_MANAGER\n"
        )


@pytest.mark.parametrize("name", ["ddr_walk", "x3_ecc_capture_order"])
@pytest.mark.parametrize(
    ("protocol", "ddr_image", "error"),
    [
        ("AXI4", "", ""),
        ("", "", "without writing DDR"),
        ("AXI4", "00000013\n", "Expected a BRAM-only image"),
    ],
)
def test_bram_diagnostic_loader_never_probes_ddr(
    tmp_path: Path, protocol: str, ddr_image: str, error: str, name: str
) -> None:
    """Detect the full master without writing DDR, including image validation."""
    app = tmp_path / "sw/apps" / name
    app.mkdir(parents=True)
    (app / "sw.txt").write_text("00000013\n")
    (app / "sw_ddr.txt").write_text(ddr_image)
    harness = tmp_path / "walk.tcl"
    harness.write_text("""
set script [lindex $argv 0]
set argv [list [lindex $argv 1] [lindex $argv 2] cable "" 1]
set argc [llength $argv]
proc open_hw_manager {} {}
proc connect_hw_server {} {}
proc get_hw_targets {} {return cable}
proc current_hw_target {target} {}
proc open_hw_target {} {}
proc get_hw_devices {} {return device0}
proc refresh_hw_device {device} {}
proc reset_hw_axi {axi} {}
proc get_hw_axis {args} {
    if {[llength $args] == 1} {return [lindex $args 0]}
    return {ddr bram}
}
proc get_property {key object} {
    if {$key eq "CELL_NAME"} {return ""}
    if {$key eq "PROTOCOL"} {
        if {$object eq "bram"} {return AXI4LITE}
        return $::env(TEST_PROTOCOL)
    }
    return $object
}
proc create_hw_axi_txn {name axi args} {puts "TXN $name $axi"}
proc get_hw_axi_txns {args} {return [lindex $args end]}
proc delete_hw_axi_txn {args} {}
proc run_hw_axi {args} {}
proc after {milliseconds} {}
proc close_hw_target {} {}
proc disconnect_hw_server {} {}
proc close_hw_manager {} {}
source $script
""")
    result = subprocess.run(
        [
            "tclsh",
            str(harness),
            str(ROOT / "fpga/load_software/load_software.tcl"),
            str(tmp_path),
            name,
        ],
        env={**os.environ, "TEST_PROTOCOL": protocol},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == int(bool(error)), result.stderr
    assert [line for line in result.stdout.splitlines() if line.startswith("TXN ")] == (
        []
        if error
        else [
            f"TXN {name} bram"
            for name in ("loadhold", "loadpark", "loadhold", "loadfirst", "loaddone")
        ]
    )
    if error:
        assert error in result.stderr


@pytest.mark.parametrize(
    ("board", "app", "options", "error"),
    [
        ("x3", "ddr_walk", ["--ddr"], "ddr_walk must run from BRAM"),
        (
            "vcu118",
            "irq_take_hold_test",
            ["--ddr"],
            "irq_take_hold_test requires BRAM execution",
        ),
        (
            "x3",
            "x3_ecc_capture_order",
            ["--ddr"],
            "x3_ecc_capture_order must run from BRAM",
        ),
        (
            "vcu118",
            "x3_ecc_capture_order",
            [],
            "x3_ecc_capture_order is not supported on vcu118",
        ),
    ],
)
def test_bram_diagnostic_rejects_invalid_target(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    board: str,
    app: str,
    options: list[str],
    error: str,
) -> None:
    """Check memory placement and board support before setup touches hardware."""
    monkeypatch.setattr(sys, "argv", ["load_software.py", board, app, *options])
    monkeypatch.setattr(
        loader, "compile_app_for_board", lambda *a, **kw: pytest.fail("app build")
    )
    monkeypatch.setattr(loader, "select_target", lambda *a, **kw: pytest.fail("JTAG"))
    with pytest.raises(SystemExit) as rejected:
        loader.main()
    assert rejected.value.code == 2
    assert error in capsys.readouterr().err
    assert app in loader.valid_apps_for_board("x3")


# --- DDR4 ECC state ----------------------------------------------------------
#
# The hardware regression consumes these ECC offsets and verdict() results.


@pytest.fixture
def ecc_tcl_harness(tmp_path: Path) -> Path:
    """Run the production Tcl with mock device and transaction commands."""
    harness = tmp_path / "mock-ecc.tcl"
    harness.write_text("""
set actual_script [lindex $argv 0]
set argv [lrange $argv 1 end]
set argc [llength $argv]
set txn_count 0
proc open_hw_manager {} {puts OPEN_MANAGER}
proc connect_hw_server {args} {puts "CONNECT:$args"}
proc get_hw_targets {} {return [list [lindex $::argv 0]]}
proc current_hw_target {target} {}
proc open_hw_target {} {}
proc get_hw_devices {} {return device0}
proc refresh_hw_device {args} {}
proc get_hw_axis {args} {
    if {[llength $args]} {return [lindex $args 0]}
    return {bram ddr}
}
proc get_property {key object} {
    switch -- $key {
        PART {return $::env(TEST_ECC_PART)}
        CELL_NAME {return [dict get {bram jtag_to_axi_bridge ddr ddr_subsys/jtag_axi_ddr} $object]}
        NAME {return $object}
        DATA {
            if {$object eq "walkrd"} {return [dict get $::env(TEST_WALK_DATA) $::address]}
            if {[info exists ::env(TEST_ECC_WRONG_WINDOW)]} {
                switch -- $::address {
                    0x80000000 {return 00000003}
                    0x8000000c {return 00000009}
                }
            }
            return [format %08x [expr {($::address & 0x7fff) == 8}]]
        }
        default {error "unexpected property $key"}
    }
}
proc create_hw_axi_txn {name axi args} {
    incr ::txn_count
    set ::address [dict get $args -address]
    puts "TXN $axi $args"
}
proc get_hw_axi_txns {name} {return $name}
proc delete_hw_axi_txn {args} {}
proc run_hw_axi {args} {
    if {[info exists ::env(TEST_ECC_FAIL_TXN)] && $::txn_count == $::env(TEST_ECC_FAIL_TXN)} {
        error "injected ECC transaction failure"
    }
}
proc close_hw_target {} {}
proc disconnect_hw_server {} {}
proc close_hw_manager {} {}
source $actual_script
""")
    return harness


def run_ecc_with_tcl_harness(
    monkeypatch: pytest.MonkeyPatch, harness: Path
) -> list[subprocess.CompletedProcess[str]]:
    """Replace Vivado's process with tclsh while keeping the emitted argv."""
    run = subprocess.run
    results: list[subprocess.CompletedProcess[str]] = []

    def run_tcl(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        script = command[command.index("-source") + 1]
        args = command[command.index("-tclargs") + 1 :]
        result = run(["tclsh", str(harness), script, *args], timeout=10, **kwargs)
        results.append(result)
        return result

    monkeypatch.setattr(ecc.subprocess, "run", run_tcl)
    return results


@pytest.mark.parametrize(
    "board,base,part",
    [
        ("x3", 0x40000000, "xcu26_ux35"),
        ("vcu118", 0x80000000, "xcvu9p"),
        ("vcu118", 0x80000000, "xcvu9p-flga2104-2L-e"),
    ],
)
@pytest.mark.parametrize("clear", [False, True])
def test_ecc_cli_uses_board_window_for_jtag_transactions(
    ecc_tcl_harness: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    board: str,
    base: int,
    part: str,
    clear: bool,
) -> None:
    """Run the Python and Tcl helpers with a model of the DDR JTAG master."""
    board_args = [board] if board != "x3" or clear else []
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ddr_ecc_status.py",
            *board_args,
            "--json",
            "--hw-server-url",
            "127.0.0.1:3219",
            *(["--clear"] if clear else []),
        ],
    )
    monkeypatch.setenv("TEST_ECC_PART", part)
    monkeypatch.setattr(ecc, "select_target", lambda *a, **kw: TARGET)
    results = run_ecc_with_tcl_harness(monkeypatch, ecc_tcl_harness)
    assert ecc.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["master"] == "ddr" and report["clean"]
    assert report["registers"]["ECC_ON_OFF"] == 1
    assert report["after_clear"] == (report["registers"] if clear else {})
    assert len(results) == 1
    assert "CONNECT:-url 127.0.0.1:3219" in results[0].stdout
    transactions = [
        line for line in results[0].stdout.splitlines() if line.startswith("TXN ")
    ]

    reads = [
        f"TXN ddr -type read -address {base + offset:#010x} -len 1"
        for _, offset in ecc.ECC_REGISTERS
    ]
    writes = [
        f"TXN ddr -type write -address {base + 0x00C:#010x} -len 1 -data 00000000",
        f"TXN ddr -type write -address {base:#010x} -len 1 -data 00000003",
    ]
    assert transactions == (reads + writes + reads if clear else reads)


@pytest.mark.parametrize(
    "board,vendor,part,expected",
    [
        ("x3", "Xilinx", "xcvu9p", "xcu26_ux35"),
        ("x3", "Xilinx", "xcvu9p-flga2104-2L-e", "xcu26_ux35"),
        ("vcu118", "Digilent", "xcu26_ux35", "xcvu9p*"),
        ("x3", "Xilinx", "xcux35", "xcu26_ux35"),
    ],
)
@pytest.mark.parametrize("clear", [False, True])
def test_ecc_checks_actual_fpga_part_before_transactions(
    ecc_tcl_harness: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    board: str,
    vendor: str,
    part: str,
    expected: str,
    clear: bool,
) -> None:
    """Cable discovery can succeed while the attached FPGA is wrong."""
    cable = f"localhost:3121/xilinx_tcf/{vendor}/888"
    monkeypatch.setitem(
        ecc.select_target.__globals__, "get_available_targets", lambda *a, **kw: [cable]
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["ddr_ecc_status.py", board, "--target", cable, "--non-interactive"]
        + (["--clear"] if clear else []),
    )
    monkeypatch.setenv("TEST_ECC_PART", part)
    monkeypatch.setenv("TEST_ECC_WRONG_WINDOW", "1")
    results = run_ecc_with_tcl_harness(monkeypatch, ecc_tcl_harness)
    assert ecc.main() == 1
    capture = capsys.readouterr()
    assert f"Expected FPGA part {expected} for {board}, found {part}" in capture.err
    assert "Clean:" not in capture.out
    assert "TXN " not in results[0].stdout


@pytest.mark.parametrize(
    "board,base,reason",
    [
        ("vcu118", "0x80000001", "must align to a 32-bit word"),
        ("vcu118", "0xfffffff0", "exceeds the 32-bit JTAG address space"),
        ("vcu118", "nothex", "32-bit hexadecimal ECC window base is required"),
        ("vcu118", "0x40000000", "ECC window for vcu118 is 0x80000000"),
        ("x3", "0x80000000", "ECC window for x3 is 0x40000000"),
    ],
)
def test_ecc_tcl_rejects_invalid_base_before_opening_manager(
    ecc_tcl_harness: Path, board: str, base: str, reason: str
) -> None:
    """Direct Tcl calls validate the supplied address against the board design."""
    result = subprocess.run(
        ["tclsh", str(ecc_tcl_harness), str(ecc.TCL_SCRIPT), TARGET, "1", base, board],
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 1
    assert reason in result.stderr
    assert "OPEN_MANAGER" not in result.stdout
    assert "TXN " not in result.stdout


def test_ecc_tcl_starts_host_python_without_vivado_environment(
    ecc_tcl_harness: Path, tmp_path: Path
) -> None:
    """Remove Vivado's Python settings from the child process only."""
    python_env = {
        "PYTHONHOME": str(tmp_path / "fake_vivado_python_3_13_0"),
        "PYTHONPATH": str(tmp_path / "vivado modules"),
        "PYTHON": str(tmp_path / "vivado python"),
    }
    child_env = tmp_path / "child-env"
    host_python = tmp_path / "host python"
    host_python.write_text(r"""#!/bin/sh
printf '%s\n' "${PYTHONHOME-unset}" "${PYTHONPATH-unset}" "${PYTHON-unset}" \
    > "$TEST_ECC_CHILD_ENV"
exec "$TEST_ECC_HOST_PYTHON" "$@"
""")
    host_python.chmod(0o755)
    with ecc_tcl_harness.open("a") as harness:
        harness.write("""
foreach name {PYTHONHOME PYTHONPATH PYTHON} {
    puts "PARENT_ENV $name=$::env($name)"
}
""")
    result = subprocess.run(
        [
            "tclsh",
            str(ecc_tcl_harness),
            str(ecc.TCL_SCRIPT),
            TARGET,
            "0",
            "0x40000000",
            "x3",
            "",
            "",
            str(host_python),
        ],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            **python_env,
            "TEST_ECC_CHILD_ENV": str(child_env),
            "TEST_ECC_HOST_PYTHON": sys.executable,
            "TEST_ECC_PART": "xcu26_ux35",
        },
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert child_env.read_text().splitlines() == ["unset"] * len(python_env)
    output = result.stdout.splitlines()
    assert "FROST_ECC_DONE" in output
    for name, value in python_env.items():
        assert f"PARENT_ENV {name}={value}" in output


@pytest.mark.parametrize("txn", [11, 12, 13])
def test_ecc_clear_reports_tool_failure_at_each_phase(
    ecc_tcl_harness: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    txn: int,
) -> None:
    """A failure during either clear write or the after sample fails the CLI."""
    monkeypatch.setenv("TEST_ECC_PART", "xcvu9p")
    monkeypatch.setenv("TEST_ECC_FAIL_TXN", str(txn))
    monkeypatch.setattr(sys, "argv", ["ddr_ecc_status.py", "vcu118", "--clear"])
    monkeypatch.setattr(ecc, "select_target", lambda *a, **kw: TARGET)
    results = run_ecc_with_tcl_harness(monkeypatch, ecc_tcl_harness)
    assert ecc.main() == 1
    capture = capsys.readouterr()
    assert "injected ECC transaction failure" in capture.err
    assert "Clean:" not in capture.out
    assert results[0].stdout.count("TXN ") == txn


def test_ecc_window_follows_jtag_assignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The JTAG C0_REG offset comes from the selected design recipe."""
    x3 = ecc.ECC_WINDOW_DESIGNS["x3"].read_text()
    design = tmp_path / "x3_ddr_bd.tcl"
    # Leave the first 1 GiB DDR segment and the ECC_AXI C0_REG segment in place.
    design.write_text(
        x3.replace("0x40000000 -range 0x00008000", "0x60000000 -range 0x00008000", 1)
    )
    monkeypatch.setitem(ecc.ECC_WINDOW_DESIGNS, "x3", design)
    assert ecc.ecc_window_base("x3") == 0x60000000


@pytest.mark.parametrize("count", [0, 2])
def test_ecc_cli_rejects_missing_or_ambiguous_window_before_discovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    count: int,
) -> None:
    """Only one JTAG assignment can authorize an ECC address."""
    design = tmp_path / "vcu118_ddr_bd.tcl"
    design.write_text(ecc.ECC_WINDOW_DESIGNS["vcu118"].read_text() * count)
    monkeypatch.setitem(ecc.ECC_WINDOW_DESIGNS, "vcu118", design)
    monkeypatch.setattr(sys, "argv", ["ddr_ecc_status.py", "vcu118"])
    monkeypatch.setattr(
        ecc, "select_target", lambda *a, **kw: pytest.fail("JTAG discovery")
    )
    assert ecc.main() == 1
    assert f"expected one C0_REG assignment for jtag_axi_ddr/Data, found {count}" in (
        capsys.readouterr().err
    )


@pytest.mark.parametrize(
    "assignment,reason",
    [
        ("0x00000000 -range 0x00008000", "overlaps the DDR data window"),
        ("0x80000001 -range 0x00008000", "must cover aligned 32-bit registers"),
        ("0x80000000 -range 0x000002c4", "must cover aligned 32-bit registers"),
        ("0xfffffff0 -range 0x00008000", "exceeds the 32-bit JTAG address space"),
    ],
)
def test_ecc_cli_rejects_invalid_design_windows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    assignment: str,
    reason: str,
) -> None:
    """Invalid JTAG control windows fail before target discovery."""
    design = tmp_path / "vcu118_ddr_bd.tcl"
    original = ecc.ECC_WINDOW_DESIGNS["vcu118"].read_text()
    design.write_text(original.replace("0x80000000 -range 0x00008000", assignment))
    monkeypatch.setitem(ecc.ECC_WINDOW_DESIGNS, "vcu118", design)
    monkeypatch.setattr(sys, "argv", ["ddr_ecc_status.py", "vcu118"])
    monkeypatch.setattr(
        ecc, "select_target", lambda *a, **kw: pytest.fail("JTAG discovery")
    )
    assert ecc.main() == 1
    assert reason in capsys.readouterr().err


@pytest.mark.parametrize(
    "board,part,offsets",
    [
        ("x3", "xcu26_ux35", (0, 0x1FFFFFC0, 0x20000000, 0x3FFFFFC0)),
        ("vcu118", "xcvu9p", (0, 0x3FFFFFC0, 0x40000000, 0x7FFFFFC0)),
    ],
)
def test_walk_jtag_readback(
    ecc_tcl_harness: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    board: str,
    part: str,
    offsets: tuple[int, ...],
) -> None:
    """Read all four complete lines before status. Reject alias and lane errors."""
    monkeypatch.setattr(sys, "argv", ["ddr_ecc_status.py", board, "--check-walk"])
    monkeypatch.setenv("TEST_ECC_PART", part)
    monkeypatch.setattr(ecc, "select_target", lambda *a, **kw: TARGET)
    results = run_ecc_with_tcl_harness(monkeypatch, ecc_tcl_harness)
    lines = [
        bytes((base ^ lane) for lane in reversed(range(64))).hex()
        for base in (0xA5, 0xE5, 0x25, 0x65)
    ]
    for fault in ("none", "alias", "wrong_byte", "short"):
        data = lines.copy()
        if fault == "alias":
            data[2] = data[0]
        if fault == "wrong_byte":
            data[-1] = "00" + data[-1][2:]
        if fault == "short":
            data[1] = data[1][8:]
        monkeypatch.setenv(
            "TEST_WALK_DATA",
            " ".join(
                f"{addr:#010x} {value}"
                for addr, value in zip(offsets, data, strict=True)
            ),
        )
        assert ecc.main() == int(fault != "none")
        captured = capsys.readouterr()
        if fault == "none":
            assert "all 256 bytes match" in captured.out
        else:
            assert "DDR walk" in captured.err
        txns = [
            line for line in results[-1].stdout.splitlines() if line.startswith("TXN ")
        ]
        assert txns[:4] == [
            f"TXN ddr -type read -address {a:#010x} -len 16" for a in offsets
        ]
        assert txns[4] == f"TXN ddr -type read -address {offsets[-1] + 64:#010x} -len 1"


def test_ecc_register_offsets_match_the_controller() -> None:
    """ECC_REGISTERS has the controller's offsets and every register verdict() reads."""
    offsets = dict(ecc.ECC_REGISTERS)
    assert offsets["ECC_STATUS"] == 0x000
    assert offsets["ECC_EN_IRQ"] == 0x004
    assert offsets["ECC_ON_OFF"] == 0x008
    assert offsets["CE_CNT"] == 0x00C
    assert offsets["CE_FFA_31_00"] == 0x1C0
    assert offsets["UE_FFA_31_00"] == 0x2C0
    for name in ecc.VERDICT_REGISTERS:
        assert name in offsets
    assert len(offsets) == len(ecc.ECC_REGISTERS)


def test_ecc_parse_splits_before_and_after_clearing() -> None:
    """The transcript carries the master, the read values, and the cleared ones."""
    base = 0x40000000
    before, after, master = ecc.parse_report(
        "FROST_ECC_MASTER hw_axi_1\n"
        + ecc_sample(base, ECC_STATUS="00000003", CE_CNT="000000ff")
        + "FROST_ECC_CLEARED\n"
        + ecc_sample(base, marker="FROST_ECC_AFTER")
        + "FROST_ECC_DONE\n",
        base,
        clear=True,
    )
    assert master == "hw_axi_1"
    assert before == {**after, "ECC_STATUS": 0x3, "CE_CNT": 0xFF}
    assert after == {name: int(name == "ECC_ON_OFF") for name, _ in ecc.ECC_REGISTERS}


def ecc_sample(base: int, marker: str = "FROST_ECC", **values: str) -> str:
    """Build a complete addressed transcript with optional word overrides."""
    lines = []
    for name, offset in ecc.ECC_REGISTERS:
        data = values.get(name, "00000001" if name == "ECC_ON_OFF" else "00000000")
        lines.append(f"{marker} {name}@{base + offset:#010x}={data}\n")
    return "".join(lines)


@pytest.mark.parametrize(
    "values,exit_code,reason",
    [
        ({"ECC_STATUS": "0", "ECC_ON_OFF": "1", "CE_CNT": "0"}, 1, "malformed"),
        (
            {"ECC_STATUS": "0000", "ECC_ON_OFF": "0001", "CE_CNT": "0000"},
            1,
            "malformed",
        ),
        ({"ECC_ON_OFF": "100000001"}, 1, "100000001"),
        ({"ECC_STATUS": ""}, 1, "ECC_STATUS"),
        ({"ECC_STATUS": "ZZZZZZZZ"}, 1, "ZZZZZZZZ"),
        ({"CE_FFA_31_00": ""}, 1, "CE_FFA_31_00"),
        ({"CE_FFA_31_00": "NOT_HEX!"}, 1, "NOT_HEX!"),
        ({"ECC_ON_OFF": "deadbee1"}, 1, "ECC_ON_OFF has nonzero reserved bits"),
        ({"ECC_STATUS": "deadbee0"}, 1, "ECC_STATUS has nonzero reserved bits"),
        ({"ECC_ON_OFF": "00000000"}, 2, "ECC checking is disabled"),
        ({"CE_CNT": "00000001"}, 2, "CE_CNT is 1"),
        ({"ECC_STATUS": "00000002", "CE_CNT": "00000007"}, 2, "CE_CNT is 7"),
        ({"ECC_STATUS": "00000001"}, 2, "an uncorrectable error is latched"),
    ],
    ids=[
        "short_hex_1digit",
        "short_hex_4digit",
        "oversized_hex_9digit",
        "empty_verdict_value",
        "malformed_verdict_value",
        "empty_capture_value",
        "malformed_capture_value",
        "garbage_upper_bits_on_off",
        "garbage_upper_bits_status",
        "checking_disabled",
        "ce_cnt_only",
        "ce_cnt_and_status",
        "ue_status_bit",
    ],
)
def test_ecc_cli_rejects_bad_words_and_reports_dirty_samples(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    values: dict[str, str],
    exit_code: int,
    reason: str,
) -> None:
    """Reject malformed data and report valid samples with a recorded error."""
    output = "FROST_ECC_MASTER ddr\n" + ecc_sample(0x80000000, **values)
    mock_ecc_reply(monkeypatch, output + "FROST_ECC_DONE\n")
    assert ecc.main() == exit_code
    capture = capsys.readouterr()
    assert reason in (capture.err if exit_code == 1 else capture.out)
    assert "Clean:" not in capture.out


def mock_ecc_reply(
    monkeypatch: pytest.MonkeyPatch, output: str, *, clear: bool = False
) -> None:
    """Return a complete or partial transcript from a successful vendor process."""
    monkeypatch.setattr(
        sys,
        "argv",
        ["ddr_ecc_status.py", "vcu118"] + (["--clear"] if clear else []),
    )
    monkeypatch.setattr(ecc, "select_target", lambda *a, **kw: TARGET)
    monkeypatch.setattr(
        ecc.subprocess,
        "run",
        lambda command, **kw: subprocess.CompletedProcess(command, 0, output, ""),
    )


@pytest.mark.parametrize(
    "output,reason",
    [
        ("", "missing final FROST_ECC_DONE"),
        ("FROST_ECC_DONE\n", "missing FROST_ECC_MASTER"),
    ],
    ids=["empty_output", "only_done"],
)
def test_ecc_cli_requires_registers_even_when_the_tool_exits_successfully(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    output: str,
    reason: str,
) -> None:
    """A zero exit or a standalone completion marker alone cannot pass."""
    mock_ecc_reply(monkeypatch, output)
    assert ecc.main() == 1
    assert reason in capsys.readouterr().err


@pytest.mark.parametrize(
    "previous,replacement,reason",
    [
        (
            "FROST_ECC_DONE\n",
            "WARNING: FROST_ECC_DONE was never reached\n",
            "missing final",
        ),
        (
            "ECC_STATUS@0x80000000=00000000\n",
            "ECC_STATUS@0x80000000=00000001\nFROST_ECC ECC_STATUS@0x80000000=00000000\n",
            "duplicate ECC_STATUS",
        ),
        (
            "@0x80000008=",
            "@0x40000008=",
            "reported address 0x40000008, expected 0x80000008",
        ),
        (
            "FROST_ECC CE_CNT@0x8000000c=00000000\n",
            "",
            "missing FROST_ECC register replies: CE_CNT",
        ),
        (
            "FROST_ECC CE_FFA_31_00@0x800001c0=00000000\n",
            "",
            "missing FROST_ECC register replies: CE_FFA_31_00",
        ),
    ],
)
def test_ecc_cli_rejects_incomplete_or_misdirected_transcript(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    previous: str,
    replacement: str,
    reason: str,
) -> None:
    """A transcript needs a completion line and one observation per address."""
    output = "FROST_ECC_MASTER ddr\n" + ecc_sample(0x80000000) + "FROST_ECC_DONE\n"
    assert previous in output
    mock_ecc_reply(monkeypatch, output.replace(previous, replacement, 1))
    assert ecc.main() == 1
    capture = capsys.readouterr()
    assert reason in capture.err
    assert "Clean:" not in capture.out


@pytest.mark.parametrize("marker", ["", "FROST_ECC_CLEARED\n"])
def test_ecc_clear_requires_confirmation_and_all_after_reads(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], marker: str
) -> None:
    """A clean first sample cannot stand in for a completed clear."""
    output = "FROST_ECC_MASTER ddr\n" + ecc_sample(0x80000000)
    mock_ecc_reply(monkeypatch, output + marker + "FROST_ECC_DONE\n", clear=True)
    assert ecc.main() == 1
    capture = capsys.readouterr()
    reason = "missing FROST_ECC_AFTER" if marker else "expected one FROST_ECC_CLEARED"
    assert reason in capture.err
    assert "Clean:" not in capture.out


def test_ecc_clear_keeps_the_original_dirty_verdict(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A completed clear reports the original error and the second sample."""
    base = 0x80000000
    output = (
        "FROST_ECC_MASTER ddr\n"
        + ecc_sample(base, CE_CNT="00000001")
        + "FROST_ECC_CLEARED\n"
        + ecc_sample(base, marker="FROST_ECC_AFTER")
        + "FROST_ECC_DONE\n"
    )
    mock_ecc_reply(monkeypatch, output, clear=True)
    assert ecc.main() == 2
    report = capsys.readouterr().out
    assert "After clearing:" in report
    assert "Not clean: CE_CNT is 1" in report


def test_ecc_verdict_named_every_way_the_board_can_be_dirty() -> None:
    """Clean needs checking on and both registers zero; each fault is named."""
    assert ecc.verdict({"ECC_STATUS": 0, "CE_CNT": 0, "ECC_ON_OFF": 1}) == (True, [])

    # ECC errors from reading uninitialized DDR.
    clean, problems = ecc.verdict({"ECC_STATUS": 0x3, "CE_CNT": 0xFF, "ECC_ON_OFF": 1})
    assert not clean
    assert any("saturated" in p for p in problems)

    # The status bits are the controller's order: bit 0 uncorrectable, bit 1
    # correctable. Tested one at a time, so swapping them cannot pass.
    clean, problems = ecc.verdict(
        {"ECC_STATUS": ecc.ECC_STATUS_UE, "CE_CNT": 0, "ECC_ON_OFF": 1}
    )
    assert not clean and problems == ["an uncorrectable error is latched in ECC_STATUS"]
    clean, problems = ecc.verdict(
        {"ECC_STATUS": ecc.ECC_STATUS_CE, "CE_CNT": 0, "ECC_ON_OFF": 1}
    )
    assert not clean and problems == ["a correctable error is latched in ECC_STATUS"]
    assert (ecc.ECC_STATUS_UE, ecc.ECC_STATUS_CE) == (0x1, 0x2)

    # A counter below saturation is reported exactly, not as "at least".
    clean, problems = ecc.verdict({"ECC_STATUS": 0, "CE_CNT": 3, "ECC_ON_OFF": 1})
    assert not clean and problems == ["CE_CNT is 3"]

    # Zeros with checking disabled are the absence of a measurement, not a
    # clean one: the controller captures nothing while ECC_ON_OFF is clear.
    clean, problems = ecc.verdict({"ECC_STATUS": 0, "CE_CNT": 0, "ECC_ON_OFF": 0})
    assert not clean and problems == [
        "ECC checking is disabled, so the counters mean nothing"
    ]

    # A register the controller did not return is not a clean report.
    clean, problems = ecc.verdict({"ECC_STATUS": 0, "ECC_ON_OFF": 1})
    assert not clean and problems == ["CE_CNT was not read"]


@pytest.mark.parametrize(
    "board,capacity,clock", [("x3", 1 << 30, 322265625), ("vcu118", 1 << 31, 200000000)]
)
def test_board_loader_configuration(board: str, capacity: int, clock: int) -> None:
    """Loader clocks and DDR capacity agree with the selected hardware target."""
    assert loader.board_ddr_bytes(board) == capacity
    assert loader.board_clock_freq(board, {}) == (
        clock,
        False,
    )
    if board == "vcu118":
        with pytest.raises(ValueError, match="fixed CPU clock"):
            loader.board_clock_freq(board, {"FROST_CPU_CLK_HZ": "250000000"})


@pytest.mark.parametrize("app", ["memerr_readback", "x3_ue_each_ddr_read"])
def test_loader_refuses_apps_requiring_x3_memory_features(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], app: str
) -> None:
    """Reject incompatible applications before building or selecting a target."""
    monkeypatch.setattr(sys, "argv", ["load_software.py", "vcu118", app])
    monkeypatch.setattr(
        loader, "compile_app_for_board", lambda *a, **kw: pytest.fail("app build")
    )
    monkeypatch.setattr(
        loader, "select_target", lambda *a, **kw: pytest.fail("JTAG discovery")
    )
    with pytest.raises(SystemExit) as rejected:
        loader.main()
    assert rejected.value.code == 2
    assert f"{app} is not supported on vcu118" in capsys.readouterr().err
    assert app in loader.valid_apps_for_board("x3")


@pytest.mark.parametrize("interface_one", [False, True])
def test_vcu118_serial_prefers_console_interface(
    monkeypatch: pytest.MonkeyPatch, interface_one: bool
) -> None:
    """Console discovery prefers the FPGA's CP2105 interface and leaves X3 alone."""
    defaults = load_module("managed_defaults", "fpga/common/hw_defaults.py")
    console = "/dev/serial/by-id/usb-Silicon_Labs_CP2105-console-if01-port0"
    system = "/dev/serial/by-id/usb-Silicon_Labs_CP2105-system-if00-port0"
    monkeypatch.setattr(
        defaults.glob,
        "glob",
        lambda pattern: (
            ([console] if interface_one else []) if "if01" in pattern else [system]
        ),
    )
    assert defaults.DEFAULT_SERIALS["vcu118"] == (console if interface_one else system)
    assert defaults.DEFAULT_SERIALS["x3"] == "/dev/ttyUSB3"
    monkeypatch.setattr(defaults.glob, "glob", lambda pattern: [])
    assert defaults.DEFAULT_SERIALS["vcu118"] == "/dev/ttyUSB0"


@pytest.mark.parametrize("board", ("x3", "vcu118"))
@pytest.mark.parametrize("mode", ("-v0", "-v1"))
@pytest.mark.parametrize("app", loader.COREMARK_PRO_APP_NAMES)
def test_coremark_pro_modes_build_for_each_board(
    monkeypatch: pytest.MonkeyPatch, board: str, mode: str, app: str
) -> None:
    """Every registered workload reaches compilation with explicit mode settings."""
    monkeypatch.delenv("FROST_CPU_CLK_HZ", raising=False)
    monkeypatch.delenv("MEM_CONFIG", raising=False)
    monkeypatch.setattr(
        sys, "argv", ["load_software.py", board, app, mode, "--build-only"]
    )
    builds = []

    def compile_app(*args: Any, **kwargs: Any) -> bool:
        builds.append((args, kwargs))
        return True

    monkeypatch.setattr(loader, "compile_app_for_board", compile_app)
    monkeypatch.setattr(loader, "validate_prebuilt_app", lambda *a, **k: None)
    monkeypatch.setattr(
        loader, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )
    loader.main()
    assert len(builds) == 1
    arguments, options = builds[0]
    make_vars = arguments[4]
    assert make_vars["COREMARK_PRO_OFFICIAL"] == "1"
    if mode == "-v1":
        assert make_vars["COREMARK_PRO_RUN_ARGS"] == "-v1"
    else:
        run_args = make_vars["COREMARK_PRO_RUN_ARGS"].split()
        assert run_args[0] == "-v0" and int(run_args[1][2:]) > 0
        if board == "vcu118":
            reference = loader.coremark_pro_make_vars(app, hardware=True, board="x3")
            reference_args = reference["COREMARK_PRO_RUN_ARGS"].split()
            assert int(run_args[1][2:]) == 2 * int(reference_args[1][2:])
    assert options["ddr_bytes"] == (1 << 30 if board == "x3" else 1 << 31)
    assert options["mem_config"] == ("ddr" if app == "coremark_pro_cjpeg" else None)


@pytest.mark.parametrize(
    "memory,extra",
    [(None, []), ("ddr", []), ("bram", ["--ddr"])],
)
def test_coremark_pro_cjpeg_skip_build_expects_ddr(
    monkeypatch: pytest.MonkeyPatch, memory: str | None, extra: list[str]
) -> None:
    """The loader checks a prebuilt cjpeg image against the DDR configuration."""
    if memory is None:
        monkeypatch.delenv("MEM_CONFIG", raising=False)
    else:
        monkeypatch.setenv("MEM_CONFIG", memory)
    monkeypatch.setattr(
        sys,
        "argv",
        ["load_software.py", "x3", "coremark_pro_cjpeg", "-v1", "--skip-build", *extra],
    )
    monkeypatch.setattr(
        loader, "compile_app_for_board", lambda *a, **k: pytest.fail("must not rebuild")
    )
    validated: list[str] = []
    monkeypatch.setattr(
        loader, "validate_prebuilt_app", lambda *a, **k: validated.append(a[2])
    )
    monkeypatch.setattr(loader, "select_target", lambda *a, **k: TARGET)
    monkeypatch.setattr(loader, "run_vivado", lambda command: None)
    loader.main()
    assert validated == ["ddr"]


@pytest.mark.parametrize("has_ddr", [True, False])
@pytest.mark.parametrize("extra", [[], ["--skip-build"]], ids=["build", "prebuilt"])
def test_coremark_pro_cjpeg_rejects_bram_before_build_or_target(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    has_ddr: bool,
    extra: list[str],
) -> None:
    """Reject unavailable DDR before opening or building the cjpeg image."""
    monkeypatch.setattr(
        sys, "argv", ["load_software.py", "x3", "coremark_pro_cjpeg", "-v1", *extra]
    )
    monkeypatch.setitem(loader.BOARD_CONFIG["x3"], "has_ddr", has_ddr)
    if has_ddr:
        monkeypatch.setenv("MEM_CONFIG", "bram")
        error = "Official cjpeg requires DDR (MEM_CONFIG=ddr)."
    else:
        monkeypatch.delenv("MEM_CONFIG", raising=False)
        error = (
            "'coremark_pro_cjpeg' uses the DDR-backed cached region, which "
            "board 'x3' does not provide"
        )
    monkeypatch.setattr(
        loader, "compile_app_for_board", lambda *a, **k: pytest.fail("build ran")
    )
    monkeypatch.setattr(
        loader, "validate_prebuilt_app", lambda *a, **k: pytest.fail("validation ran")
    )
    monkeypatch.setattr(
        loader, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )
    with pytest.raises(SystemExit) as rejected:
        loader.main()
    assert rejected.value.code == 2
    diagnostic = capsys.readouterr().err.splitlines()[-1]
    assert diagnostic.startswith(f"load_software.py: error: {error}")


def test_coremark_pro_submission_sample_reaches_the_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The submission option selects the MITH entry and explicit run arguments."""
    command = ["load_software.py", "x3", "coremark_pro_sha", "-v0", "--build-only"]
    sample = ["--ddr", "--coremark-pro-submission-iters"]
    builds: list[Any] = []

    def compile_app(*args: Any, **_kwargs: Any) -> bool:
        builds.append(args)
        return True

    monkeypatch.setattr(loader, "compile_app_for_board", compile_app)
    monkeypatch.setattr(loader, "validate_prebuilt_app", lambda *a, **k: None)
    monkeypatch.setattr(sys, "argv", [*command, *sample, "5"])
    loader.main()
    assert builds[0][4]["COREMARK_PRO_SUBMISSION"] == "1"
    assert builds[0][4]["COREMARK_PRO_RUN_ARGS"] == "-c1 -w1 -v0 -i5"
    for refused in ([sample[1], "5"], [*sample, "0"], [*sample, "5", "--debug"]):
        monkeypatch.setattr(sys, "argv", [*command, *refused])
        with pytest.raises(SystemExit) as rejected:
            loader.main()
        assert rejected.value.code == 2
    assert len(builds) == 1


@pytest.mark.parametrize("capacity", (1 << 30, 1 << 31))
@pytest.mark.parametrize(
    "value",
    (
        None,
        "0x20000000",
        "0x40000000",
        "2147483648",
        "0",
        "-1",
        "garbage",
        "",
        "1",
        "0x100000000",
    ),
)
@pytest.mark.parametrize("source", ("environment", "make"))
def test_linux_memory_override_stays_within_board(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capacity: int,
    value: str | None,
    source: str,
) -> None:
    """Invalid memory nodes fail before make; supported smaller allocations survive."""
    monkeypatch.delenv("FROST_DDR_CAPACITY_LOG2_BYTES", raising=False)
    monkeypatch.delenv("FROST_LINUX_MEM_SIZE", raising=False)
    make_vars = {}
    if value is not None:
        if source == "environment":
            monkeypatch.setenv("FROST_LINUX_MEM_SIZE", value)
        else:
            make_vars["FROST_LINUX_MEM_SIZE"] = value
    commands = []

    def run(command: list[str], **kwargs: Any) -> Any:
        commands.append((command, kwargs["env"]))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(loader.subprocess, "run", run)
    for name in ("sw.mem", "sw.txt"):
        (tmp_path / name).write_text("00000013\n")
    accepted = loader.compile_app_for_board(
        "linux_boot", tmp_path, 1, 1, make_vars, ddr_bytes=capacity
    )
    valid = value in (None, "0x20000000", "0x40000000") or (
        value == "2147483648" and capacity == 1 << 31
    )
    assert accepted is valid
    if valid:
        assert len(commands) == 2
        expected = capacity if value is None else int(value, 0)
        assert all(int(env["FROST_LINUX_MEM_SIZE"]) == expected for _, env in commands)
        assert all(
            int(env["FROST_DDR_CAPACITY_LOG2_BYTES"]) == capacity.bit_length() - 1
            for _, env in commands
        )
    else:
        assert commands == []


@pytest.mark.parametrize(
    "reported",
    [
        {"bram": BRAM_MASTER, "ddr": DDR_MASTER},
        # No probes file: the protocol alone settles it.
        {
            "bram": {"PROTOCOL": "AXI4_Lite"},
            "ddr": {"PROTOCOL": "AXI4_Full"},
        },
        {
            "bram": {"CELL_NAME": "", "PROTOCOL": "AXI4LITE"},
            "ddr": {"PROTOCOL": "AXI4"},
        },
        {
            "bram": {"CELL_NAME": "jtag_to_axi_bridge"},
            "ddr": {"CELL_NAME": "ddr_subsys/jtag_axi_ddr"},
        },
    ],
    ids=["both", "protocol", "other-spellings", "cell-name"],
)
@pytest.mark.parametrize("order", [("bram", "ddr"), ("ddr", "bram")], ids="-".join)
def test_tcl_loader_identifies_masters_without_writing(
    tmp_path: Path, order: tuple[str, str], reported: dict[str, dict[str, str]]
) -> None:
    """Either property settles which master is which, before any transfer.

    The first transaction of the whole load is the hold command to the BRAM
    loader, in either enumeration order.
    """
    # An unrelated build's probes must not replace the programmed image's metadata.
    probes = tmp_path / "fpga/build/vcu118/work/vcu118_frost.ltx"
    probes.parent.mkdir(parents=True)
    probes.write_text("stale probes")
    name = {role: f"hw_axi_{number}" for number, role in enumerate(order, 1)}
    result = _run_tcl_loader(
        tmp_path,
        masters={name[role]: reported[role] for role in order},
        bram_image="00000013\n" * 2,
        ddr_image="00000013\n",
    )
    assert result.returncode == 0, result.stderr
    assert "PROPERTY:PROBES.FILE:" not in result.stdout
    assert f"BRAM loader = {name['bram']}, DDR loader = {name['ddr']}" in result.stdout
    assert _completed_writes(result.stdout) == [
        (name["bram"], COMMAND_WORD, [HOLD_COMMAND]),
        (name["bram"], 0, [PARKED_WORD]),
        (name["ddr"], 0, [0x13]),
        (name["bram"], 1, [0x13]),
        (name["bram"], COMMAND_WORD, [HOLD_COMMAND]),
        (name["bram"], 0, [0x13]),
        (name["bram"], COMMAND_WORD, [RELEASE_KEY]),
    ]


def test_tcl_loader_needs_no_ddr_master_without_a_ddr_image(tmp_path: Path) -> None:
    """A BRAM-only program loads through a BRAM loader that is alone."""
    result = _run_tcl_loader(tmp_path, masters={"hw_axi_1": BRAM_MASTER}, ddr_image="")
    assert result.returncode == 0, result.stderr
    assert "BRAM loader = hw_axi_1\n" in result.stdout
    assert {axi for axi, _, _ in _completed_writes(result.stdout)} == {"hw_axi_1"}


@pytest.mark.parametrize(
    ("masters", "ddr_image", "error"),
    [
        ([{}, {}], "00000013\n", "BRAM-loader JTAG-AXI master is missing"),
        ([BRAM_MASTER, BRAM_MASTER], "", "Ambiguous JTAG-AXI masters"),
        ([DDR_MASTER, DDR_MASTER], "", "BRAM-loader JTAG-AXI master is missing"),
        ([BRAM_MASTER, DDR_MASTER, DDR_MASTER], "", "Ambiguous JTAG-AXI masters"),
        ([BRAM_MASTER, BRAM_MASTER, DDR_MASTER], "", "Ambiguous JTAG-AXI masters"),
        ([], "", "BRAM-loader JTAG-AXI master is missing"),
        ([DDR_MASTER], "00000013\n", "BRAM-loader JTAG-AXI master is missing"),
        ([{}], "", "BRAM-loader JTAG-AXI master is missing"),
        ([BRAM_MASTER], "00000013\n", "DDR-loader JTAG-AXI master is missing"),
        ([BRAM_MASTER, {}], "00000013\n", "DDR-loader JTAG-AXI master is missing"),
    ],
    ids=[
        "no-properties",
        "two-bram",
        "two-ddr",
        "bram-two-ddr",
        "two-bram-ddr",
        "no-masters",
        "ddr-alone",
        "unknown-alone",
        "bram-alone-ddr-image",
        "bram-unknown-ddr-image",
    ],
)
def test_tcl_loader_stops_before_writing_on_unclear_masters(
    tmp_path: Path,
    masters: list[dict[str, str]],
    ddr_image: str,
    error: str,
) -> None:
    """Ambiguous or missing masters end the load before any transaction."""
    result = _run_tcl_loader(
        tmp_path,
        masters={f"hw_axi_{number}": each for number, each in enumerate(masters, 1)},
        ddr_image=ddr_image,
    )
    assert result.returncode == 1
    assert error in result.stderr
    assert "WRITE:" not in result.stdout
    assert "FROST_LOAD_COMPLETE" not in result.stdout
    assert result.stdout.endswith("CLOSE_TARGET\nDISCONNECT_SERVER\nCLOSE_MANAGER\n")


@pytest.mark.parametrize("board,vendor", (("x3", "Xilinx"), ("vcu118", "Digilent")))
def test_board_target_vendor_selection(
    monkeypatch: pytest.MonkeyPatch, board: str, vendor: str
) -> None:
    """Board selection isolates cables by vendor before choosing a target."""
    cables = [
        f"localhost:3121/xilinx_tcf/{name}/cable" for name in ("Xilinx", "Digilent")
    ]
    monkeypatch.setattr(target, "get_available_targets", lambda *a, **k: cables)
    selected = target.select_target("vivado", board=board, non_interactive=True)
    assert selected == f"localhost:3121/xilinx_tcf/{vendor}/cable"


def test_coremark_pro_missing_budget_is_an_argument_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Incomplete board registration fails before compilation or hardware access."""
    monkeypatch.delenv("FROST_CPU_CLK_HZ", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        ["load_software.py", "vcu118", "coremark_pro_core", "-v0", "--build-only"],
    )

    def missing(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("missing iteration budget")

    monkeypatch.setattr(loader, "coremark_pro_make_vars", missing)
    monkeypatch.setattr(
        loader, "compile_app_for_board", lambda *a, **k: pytest.fail("make ran")
    )
    with pytest.raises(SystemExit) as stopped:
        loader.main()
    assert stopped.value.code == 2
    assert "missing iteration budget" in capsys.readouterr().err


@pytest.mark.parametrize("board,floor", (("x3", 600.0), ("vcu118", 1200.0)))
@pytest.mark.parametrize("requested", (300.0, 1800.0))
def test_coremark_pro_zip_timeout_preserves_board_and_caller_budgets(
    board: str, floor: float, requested: float
) -> None:
    """ZIP's setup budget raises short timeouts without lowering explicit ones."""
    registry = sys.modules[loader.coremark_pro_make_vars.__module__]
    assert registry.coremark_pro_hardware_timeout(
        "coremark_pro_zip", board, requested
    ) == max(floor, requested)


@pytest.mark.parametrize(
    "board,app,options",
    [
        ("x3", "bootrom", []),
        ("vcu118", "bootrom", ["--ddr"]),
        ("x3", "fsbl", []),
        ("vcu118", "fsbl", []),
        ("x3", "x3_ue_each_ddr_read", ["--ddr"]),
    ],
)
def test_loader_rejects_invalid_execution_mode(
    monkeypatch: pytest.MonkeyPatch, board: str, app: str, options: list[str]
) -> None:
    """Check execution-region constraints before building or selecting hardware."""
    monkeypatch.setattr(sys, "argv", ["load_software.py", board, app, *options])
    monkeypatch.setattr(
        loader, "select_target", lambda *a, **kw: pytest.fail("cable touched")
    )
    monkeypatch.setattr(
        loader, "compile_app_for_board", lambda *a, **kw: pytest.fail("build started")
    )
    with pytest.raises(SystemExit) as error:
        loader.main()
    assert error.value.code == 2


@pytest.mark.parametrize("board", ["x3", "vcu118"])
def test_loader_lists_targets_without_an_application(
    monkeypatch: pytest.MonkeyPatch, board: str
) -> None:
    """Board application filtering permits target discovery without an app."""
    monkeypatch.setattr(sys, "argv", ["loader", board, "--list-targets"])
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        loader, "select_target", lambda *args, **kwargs: calls.append(kwargs)
    )
    monkeypatch.setattr(
        loader, "compile_app_for_board", lambda *a, **kw: pytest.fail("build started")
    )
    loader.main()
    assert len(calls) == 1
    assert calls[0]["list_only"] is True
    assert calls[0]["board"] == board


# --- Vector width and advertisement settings ---------------------------------


def _write_vector_board_repo(
    root: Path,
    *,
    x3_vlen: int = 256,
    x3_advertise: bool = True,
    vcu118_vector: bool = False,
    vcu118_vlen: int = 256,
    vcu118_advertise: bool = False,
    vcu118_via_param: bool = False,
) -> None:
    """Create a minimal board RTL and DDR layout under ``root``."""
    (root / "boards/x3").mkdir(parents=True, exist_ok=True)
    (root / "boards/vcu118").mkdir(parents=True, exist_ok=True)
    (root / "fpga/build").mkdir(parents=True, exist_ok=True)
    for board in ("x3", "vcu118"):
        target_bd = root / f"fpga/build/{board}_ddr_bd.tcl"
        if not target_bd.exists():
            target_bd.symlink_to(ROOT / f"fpga/build/{board}_ddr_bd.tcl")
    (root / "boards/xilinx_frost_subsystem.sv").write_text(
        "module xilinx_frost_subsystem #(\n"
        "    parameter bit VECTOR = 1'b0,\n"
        "    parameter int unsigned VLEN = 256,\n"
        "    parameter bit VECTOR_ADVERTISE = 1'b0\n"
        ") ();\n"
        "endmodule\n",
        encoding="utf-8",
    )
    x3_adv_line = (
        f"      .VECTOR_ADVERTISE(1'b{int(x3_advertise)}),\n" if x3_advertise else ""
    )
    (root / "boards/x3/x3_frost.sv").write_text(
        "module x3_frost #(\n"
        "    parameter int unsigned PERF_COUNTERS = 0\n"
        ") ();\n"
        "  xilinx_frost_subsystem #(\n"
        "      .VECTOR(1'b1),\n"
        f"      .VLEN({x3_vlen}),\n"
        f"{x3_adv_line}"
        "      .RAW_LOOPBACK(0)\n"
        "  ) subsystem ();\n"
        "endmodule\n",
        encoding="utf-8",
    )
    if vcu118_vector:
        header_params = (
            f"    parameter bit VECTOR = 1'b1,\n"
            f"    parameter int unsigned VLEN = {vcu118_vlen},\n"
            f"    parameter bit VECTOR_ADVERTISE = 1'b{int(vcu118_advertise)}\n"
            if vcu118_via_param
            else "    parameter bit MISALIGNED_HW = 1'b1\n"
        )
        vec_bind = "VECTOR" if vcu118_via_param else "1'b1"
        vlen_bind = "VLEN" if vcu118_via_param else str(vcu118_vlen)
        adv_bind = (
            "VECTOR_ADVERTISE" if vcu118_via_param else f"1'b{int(vcu118_advertise)}"
        )
        vcu_overrides = (
            f"      .VECTOR            ({vec_bind}),\n"
            f"      .VLEN              ({vlen_bind}),\n"
            f"      .VECTOR_ADVERTISE  ({adv_bind}),\n"
        )
    else:
        header_params = "    parameter bit MISALIGNED_HW = 1'b1\n"
        vcu_overrides = "      // .VECTOR(1'b1), .VECTOR_ADVERTISE(1'b1),\n"
    (root / "boards/vcu118/vcu118_frost.sv").write_text(
        "module vcu118_frost #(\n"
        f"{header_params}"
        ") ();\n"
        "  xilinx_frost_subsystem #(\n"
        "      .MISALIGNED_HW     (MISALIGNED_HW && (1 != 0)),\n"
        f"{vcu_overrides}"
        "      .RAW_LOOPBACK      (0)\n"
        "  ) u_frost_subsystem ();\n"
        "endmodule\n",
        encoding="utf-8",
    )


def _scratch_vector_repo(
    tmp_path: Path,
    app: str,
    *,
    x3_vlen: int = 256,
    x3_advertise: bool = True,
    vcu118_vector: bool = False,
    vcu118_vlen: int = 256,
    vcu118_advertise: bool = False,
) -> Path:
    """Create a self-contained scratch repository for compiling a vector app."""
    _write_vector_board_repo(
        tmp_path,
        x3_vlen=x3_vlen,
        x3_advertise=x3_advertise,
        vcu118_vector=vcu118_vector,
        vcu118_vlen=vcu118_vlen,
        vcu118_advertise=vcu118_advertise,
    )
    sw = tmp_path / "sw"
    (sw / "apps").mkdir(parents=True, exist_ok=True)
    for shared in ("common", "lib"):
        link = sw / shared
        if not link.exists():
            link.symlink_to(ROOT / "sw" / shared, target_is_directory=True)
    vec_common = sw / "apps" / "vec_common"
    if not vec_common.exists():
        vec_common.symlink_to(ROOT / "sw/apps/vec_common", target_is_directory=True)
    app_dir = sw / "apps" / app
    if not app_dir.exists():
        app_dir.mkdir()
        for source in (ROOT / "sw/apps" / app).iterdir():
            if source.name == "Makefile" or source.suffix in {".c", ".h", ".S"}:
                if source.name != "sw.S":
                    shutil.copy2(source, app_dir / source.name)
    return app_dir


def test_vec_vlen_apps_match_registered_sources() -> None:
    """VEC_VLEN_APPS matches every registered app whose C sources read VEC_VLEN."""
    discovered = set()
    for app in loader.VALID_APPS:
        source_dir = ROOT / "sw/apps" / loader.app_build_directory_name(app)
        if not source_dir.is_dir():
            continue
        for path in source_dir.iterdir():
            if path.suffix in {".c", ".h"} and "VEC_VLEN" in path.read_text(
                encoding="utf-8", errors="replace"
            ):
                discovered.add(app)
                break
    assert discovered == set(loader.VEC_VLEN_APPS)
    assert "vec_state_test" in loader.valid_apps_for_board("x3")
    assert "vec_state_test" in loader.valid_apps_for_board("vcu118")
    assert "vec_state_test" in loader.DEBUG_APPS


def test_packed_kernel_bench_needs_vector_and_ddr() -> None:
    """vec_dot4_q4_bench loads only where a vector unit and DDR are present.

    The loader supplies VEC_VLEN to assemble the kernels for VLEN 256 or 512.
    The Tcl preflight test covers its entry in load_software.tcl.
    """
    app = "vec_dot4_q4_bench"
    assert app in loader.VECTOR_UNIT_APPS
    assert app in loader.valid_apps_for_board("x3")
    assert app in loader.valid_apps_for_board("vcu118", vector=True)
    assert app not in loader.valid_apps_for_board("vcu118")
    assert app in loader.DDR_APPS
    assert app in loader.VEC_VLEN_APPS


def test_bf16_program_loads_on_x3_only() -> None:
    """The Python loader selects vec_bf16_test only for X3.

    The firmware handles VLEN 256 and 512 but the loader supports X3 only.
    It runs from BRAM and takes no VEC_VLEN. The BF16 switches
    it checks come from EXTRA_CFLAGS, so the loader adds none. The Tcl preflight
    test covers its entry in load_software.tcl.
    """
    app = "vec_bf16_test"
    assert app in loader.VECTOR_UNIT_APPS
    assert app in loader.X3_ONLY_VECTOR_APPS
    assert loader.BOARD_SPECIFIC_APPS[app] == frozenset({"x3"})
    assert app in loader.valid_apps_for_board("x3")
    assert app not in loader.valid_apps_for_board("vcu118", vector=True)
    assert app not in loader.valid_apps_for_board("vcu118")
    assert app not in loader.DDR_APPS
    assert app not in loader.VEC_VLEN_APPS


@pytest.mark.parametrize(
    "argv,reason",
    [
        (["vcu118", "vec_bf16_test"], "vec_bf16_test is not supported on vcu118"),
        (
            ["vcu118", "vec_bf16_test", "--vector"],
            "vec_bf16_test is not supported on vcu118",
        ),
        (
            ["vcu118", "vec_bf16_test", "--vector", "--vlen", "128"],
            "vec_bf16_test is not supported on vcu118",
        ),
        (
            ["vcu118", "vec_bf16_test", "--vector", "--vlen", "256"],
            "vec_bf16_test is not supported on vcu118",
        ),
        (
            ["vcu118", "vec_bf16_test", "--vector", "--vlen", "512"],
            "vec_bf16_test is not supported on vcu118",
        ),
        (
            ["vcu118", "vec_arith_test", "--no-vector"],
            "vec_arith_test is not supported on vcu118"
            " (pass --vector for a VCU118 vector build)",
        ),
    ],
)
def test_loader_rejects_x3_only_vector_program_on_vcu118(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    reason: str,
) -> None:
    """No VCU118 width takes vec_bf16_test, and --vector is not suggested for it."""
    monkeypatch.setattr(sys, "argv", ["load_software.py", *argv])
    monkeypatch.setattr(
        loader, "compile_app_for_board", lambda *a, **k: pytest.fail("build ran")
    )
    monkeypatch.setattr(
        loader, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )
    with pytest.raises(SystemExit) as stopped:
        loader.main()
    assert stopped.value.code == 2
    assert capsys.readouterr().err.rstrip().endswith(reason)


def test_loader_builds_bf16_program_for_x3(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """X3 builds vec_bf16_test without any vector setting of the loader's own."""
    _write_vector_board_repo(tmp_path, x3_vlen=256, x3_advertise=True)
    (tmp_path / "sw/apps/vec_bf16_test").mkdir(parents=True)
    monkeypatch.setattr(loader, "PROJECT_ROOT", tmp_path)
    monkeypatch.delenv("FROST_CPU_CLK_HZ", raising=False)
    monkeypatch.delenv("EXTRA_CFLAGS", raising=False)
    monkeypatch.setattr(
        sys, "argv", ["load_software.py", "x3", "vec_bf16_test", "--build-only"]
    )
    builds: list[tuple[str, dict[str, str] | None]] = []

    def compile_app(*args: Any, **kwargs: Any) -> bool:
        builds.append((args[0], args[4]))
        return True

    monkeypatch.setattr(loader, "compile_app_for_board", compile_app)
    monkeypatch.setattr(loader, "validate_prebuilt_app", lambda *a, **k: {})
    monkeypatch.setattr(
        loader, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )
    loader.main()
    assert [app for app, _ in builds] == ["vec_bf16_test"]
    assert (builds[0][1] or {})["EXTRA_CFLAGS"].split() == [
        f"-DFROST_VECTOR_ZVVM_{key}=1" for key in ("STATE", "TILE", "INT", "BF16")
    ]


def test_board_vector_config_reads_rtl_defaults_and_variants(tmp_path: Path) -> None:
    """board_vector_config tracks X3 widths, VCU118 variants, and rejects invalid RTL."""
    # Live repository checks: X3 has a 256-bit vector unit; VCU118 matches its RTL.
    live_x3_vlen, live_x3_adv = loader.board_vector_config("x3")
    assert live_x3_vlen == 256
    assert live_x3_adv is True
    live_vcu_vlen, live_vcu_adv = loader.board_vector_config("vcu118")
    assert live_vcu_vlen in loader.SUPPORTED_VEC_STATE_VLENS
    if live_vcu_vlen == 0:
        assert live_vcu_adv is False

    # X3 at 128, 256, 512 advertised and 256 unadvertised; VCU118 scalar (comments ignored).
    for width, advertise in ((128, True), (256, True), (512, True), (256, False)):
        repo = tmp_path / f"x3_{width}_{int(advertise)}"
        _write_vector_board_repo(repo, x3_vlen=width, x3_advertise=advertise)
        assert loader.board_vector_config("x3", project_root=repo) == (width, advertise)
        assert loader.board_vector_config("vcu118", project_root=repo) == (0, False)

    # A top that binds its own parameters, one of them defaulting to another.
    for vector, expected in ((1, (128, True)), (0, (0, False))):
        repo = tmp_path / f"x3_params_{vector}"
        _write_vector_board_repo(repo)
        (repo / "boards/x3/x3_frost.sv").write_text(
            "module x3_frost #(\n"
            f"    parameter bit VECTOR = 1'b{vector},\n"
            "    parameter int unsigned VLEN = 128,\n"
            "    parameter bit VECTOR_ADVERTISE = VECTOR\n"
            ") ();\n"
            "  xilinx_frost_subsystem #(\n"
            "      .VECTOR(VECTOR),\n"
            "      .VLEN(VLEN),\n"
            "      .VECTOR_ADVERTISE(VECTOR_ADVERTISE)\n"
            "  ) subsystem ();\n"
            "endmodule\n",
            encoding="utf-8",
        )
        assert loader.board_vector_config("x3", project_root=repo) == expected

    # VCU118 with Verible-aligned parameter references and direct literals.
    for via_param, advertise in ((True, False), (True, True), (False, True)):
        repo = tmp_path / f"vcu_{int(via_param)}_{int(advertise)}"
        _write_vector_board_repo(
            repo,
            vcu118_vector=True,
            vcu118_vlen=256,
            vcu118_advertise=advertise,
            vcu118_via_param=via_param,
        )
        assert loader.board_vector_config("vcu118", project_root=repo) == (
            256,
            advertise,
        )

    # Invalid RTL configurations fail closed.
    bad_adv = tmp_path / "bad_adv"
    _write_vector_board_repo(bad_adv)
    (bad_adv / "boards/vcu118/vcu118_frost.sv").write_text(
        "module vcu118_frost ();\n"
        "  xilinx_frost_subsystem #(.VECTOR(1'b0), .VECTOR_ADVERTISE(1'b1)) u ();\n"
        "endmodule\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="VECTOR_ADVERTISE=1 requires VECTOR=1"):
        loader.board_vector_config("vcu118", project_root=bad_adv)

    bad_vlen = tmp_path / "bad_vlen"
    _write_vector_board_repo(bad_vlen, x3_vlen=64)
    with pytest.raises(ValueError, match="VLEN must be one of"):
        loader.board_vector_config("x3", project_root=bad_vlen)


def test_board_vector_config_respects_explicit_sv_width(tmp_path: Path) -> None:
    """Accept a representable VLEN and reject values that need more bits."""
    _write_vector_board_repo(tmp_path)
    top = tmp_path / "boards/x3/x3_frost.sv"
    original = top.read_text(encoding="utf-8")
    assert ".VLEN(256)" in original
    top.write_text(original.replace(".VLEN(256)", ".VLEN(9'd256)"), encoding="utf-8")
    assert loader.board_vector_config("x3", project_root=tmp_path) == (256, True)
    for literal in ("4'd256", "8'h100", "0'd256"):
        top.write_text(
            original.replace(".VLEN(256)", f".VLEN({literal})"), encoding="utf-8"
        )
        with pytest.raises(ValueError, match="cannot parse VLEN parameter expression"):
            loader.board_vector_config("x3", project_root=tmp_path)


@pytest.mark.parametrize(("binding", "expected"), (("VLEN", 256), ("alt$VLEN", 128)))
def test_board_vector_config_keeps_complete_parameter_names(
    tmp_path: Path, binding: str, expected: int
) -> None:
    """The suffix of a parameter containing a dollar sign is a different name."""
    _write_vector_board_repo(tmp_path)
    top = tmp_path / "boards/x3/x3_frost.sv"
    top.write_text(
        "module x3_frost #(parameter int VLEN = 256, parameter int alt$VLEN = 128) ();\n"
        f"  xilinx_frost_subsystem #(.VECTOR(1), .VLEN({binding})) subsystem ();\n"
        "endmodule\n",
        encoding="utf-8",
    )
    assert loader.board_vector_config("x3", project_root=tmp_path)[0] == expected


MATRIX_DEFAULT_FLAGS = (
    " -DFROST_VECTOR_ZVVM_STATE=1 -DFROST_VECTOR_ZVVM_TILE=1"
    " -DFROST_VECTOR_ZVVM_INT=1 -DFROST_VECTOR_ZVVM_BF16=1"
)


@pytest.mark.parametrize(
    "board,app,argv_extra,expected_cflags",
    [
        ("x3", "vec_state_test", [], "-DVEC_VLEN=256 -DVEC_ADVERTISE=1"),
        (
            "x3",
            "vec_state_test",
            ["--vlen", "128"],
            "-DVEC_VLEN=128 -DVEC_ADVERTISE=1",
        ),
        (
            "x3",
            "vec_state_test",
            ["--vlen", "512"],
            "-DVEC_VLEN=512 -DVEC_ADVERTISE=1",
        ),
        (
            "x3",
            "vec_state_test",
            ["--vlen", "256", "--no-vec-advertise"],
            "-DVEC_VLEN=256 -DVEC_ADVERTISE=0",
        ),
        (
            "x3",
            "vec_state_test",
            ["--vlen", "0"],
            "-DVEC_VLEN=0 -DVEC_ADVERTISE=0",
        ),
        ("vcu118", "vec_state_test", [], "-DVEC_VLEN=0 -DVEC_ADVERTISE=0"),
        (
            "vcu118",
            "vec_state_test",
            ["--vlen", "0"],
            "-DVEC_VLEN=0 -DVEC_ADVERTISE=0",
        ),
        (
            "vcu118",
            "vec_state_test",
            ["--vlen", "256"],
            "-DVEC_VLEN=256 -DVEC_ADVERTISE=0",
        ),
        (
            "vcu118",
            "vec_state_test",
            ["--vlen", "256", "--vec-advertise"],
            "-DVEC_VLEN=256 -DVEC_ADVERTISE=1",
        ),
        ("x3", "vec_arith_test", ["--vlen", "128"], "-DVEC_VLEN=128"),
        ("x3", "vec_vsetvl_test", ["--vlen", "512"], "-DVEC_VLEN=512"),
        ("x3", "vec_index_test", ["--vlen", "128"], "-DVEC_VLEN=128"),
        ("x3", "vec_stride_test", ["--vlen", "512"], "-DVEC_VLEN=512"),
        ("x3", "vec_mem_reserved_forms_test", [], "-DVEC_VLEN=256"),
        ("x3", "vec_fp_test", [], "-DVEC_VLEN=256"),
        ("x3", "vec_fp_test", ["--vlen", "128"], "-DVEC_VLEN=128"),
        ("x3", "vec_ff_test", ["--vlen", "512"], "-DVEC_VLEN=512"),
        ("x3", "vec_integer_test", ["--vlen", "512"], "-DVEC_VLEN=512"),
        ("x3", "vec_crypto_exec_test", ["--vlen", "128"], "-DVEC_VLEN=128"),
        ("x3", "vec_source_eew_test", ["--vlen", "512"], "-DVEC_VLEN=512"),
        ("x3", "vec_vsetvl_test", ["--vlen", "128"], "-DVEC_VLEN=128"),
        ("x3", "vec_vstart_reload_test", ["--vlen", "128"], "-DVEC_VLEN=128"),
        ("x3", "vec_vtype_handoff_test", ["--vlen", "512"], "-DVEC_VLEN=512"),
    ],
)
def test_loader_vector_options_build_expected_make_vars(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    board: str,
    app: str,
    argv_extra: list[str],
    expected_cflags: str,
) -> None:
    """Loader CLI computes per-program vector make_vars from RTL defaults and overrides."""
    _write_vector_board_repo(tmp_path, x3_vlen=256, x3_advertise=True)
    (tmp_path / "sw/apps" / app).mkdir(parents=True)
    monkeypatch.setattr(loader, "PROJECT_ROOT", tmp_path)
    monkeypatch.delenv("FROST_CPU_CLK_HZ", raising=False)
    monkeypatch.delenv("EXTRA_CFLAGS", raising=False)
    monkeypatch.setattr(
        sys, "argv", ["load_software.py", board, app, *argv_extra, "--build-only"]
    )
    builds: list[dict[str, str]] = []

    def compile_app(*args: Any, **kwargs: Any) -> bool:
        builds.append(args[4])
        return True

    monkeypatch.setattr(loader, "compile_app_for_board", compile_app)
    monkeypatch.setattr(loader, "validate_prebuilt_app", lambda *a, **k: {})
    monkeypatch.setattr(
        loader, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )
    loader.main()
    if (
        app
        in {
            "vec_mem_reserved_forms_test",
            "vec_vsetvl_test",
            "vec_state_test",
            "vec_vstart_reload_test",
            "vec_vtype_handoff_test",
        }
        and "-DVEC_VLEN=0" not in expected_cflags
    ):
        expected_cflags += MATRIX_DEFAULT_FLAGS
    assert builds == [{"EXTRA_CFLAGS": expected_cflags}]


@pytest.mark.parametrize(
    "argv,env_cflags,reason",
    [
        (
            ["x3", "vec_state_test", "--vlen", "0", "--vec-advertise"],
            None,
            "--vec-advertise requires a nonzero --vlen",
        ),
        (
            ["vcu118", "vec_state_test", "--no-vector", "--vec-advertise"],
            None,
            "--vec-advertise requires a nonzero --vlen",
        ),
        (
            ["x3", "vec_fp_test", "--vlen", "0"],
            None,
            "requires a nonzero --vlen",
        ),
        (
            ["x3", "vec_fp_test", "--vec-advertise"],
            None,
            "only valid for vec_state_test",
        ),
        (
            ["x3", "vec_fp_test", "--no-vec-advertise"],
            None,
            "only valid for vec_state_test",
        ),
        (
            ["x3", "hello_world", "--vlen", "256"],
            None,
            "only valid for vector-width applications",
        ),
        (
            ["x3", "vec_mem_test", "--vlen", "128"],
            None,
            "only valid for vector-width applications",
        ),
        (
            ["x3", "vec_bf16_test", "--vlen", "512"],
            None,
            "only valid for vector-width applications",
        ),
        (
            ["x3", "hello_world", "--no-vec-advertise"],
            None,
            "only valid for vec_state_test",
        ),
        (
            ["x3", "vec_state_test", "--vlen", "64"],
            None,
            "invalid choice:",
        ),
        (
            ["x3", "--list-targets", "--vlen", "256"],
            None,
            "cannot be combined",
        ),
        (
            ["x3", "--list-targets", "--vec-advertise"],
            None,
            "cannot be combined",
        ),
        (
            ["x3", "vec_state_test"],
            "-DVEC_VLEN=128",
            "conflicts with selected VEC_VLEN=256",
        ),
        (
            ["x3", "vec_state_test"],
            "-D VEC_VLEN=128",
            "conflicts with selected VEC_VLEN=256",
        ),
        (
            ["x3", "vec_state_test"],
            "-DVEC_VLEN",
            "must assign an integer value to VEC_VLEN",
        ),
        (
            ["x3", "vec_state_test"],
            "-UVEC_VLEN",
            "cannot undefine VEC_VLEN",
        ),
        (
            ["x3", "vec_state_test"],
            "-DVEC_ADVERTISE=0",
            "conflicts with selected VEC_ADVERTISE=1",
        ),
        (
            ["x3", "vec_state_test"],
            "-UVEC_ADVERTISE",
            "cannot undefine VEC_ADVERTISE",
        ),
    ],
)
def test_loader_rejects_invalid_vector_options_before_build(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    argv: list[str],
    env_cflags: str | None,
    reason: str,
) -> None:
    """Bad vector options or conflicting EXTRA_CFLAGS fail before build or cable."""
    _write_vector_board_repo(tmp_path, x3_vlen=256, x3_advertise=True)
    monkeypatch.setattr(loader, "PROJECT_ROOT", tmp_path)
    monkeypatch.delenv("EXTRA_CFLAGS", raising=False)
    if env_cflags is not None:
        monkeypatch.setenv("EXTRA_CFLAGS", env_cflags)
    monkeypatch.setattr(sys, "argv", ["load_software.py", *argv])
    monkeypatch.setattr(
        loader, "compile_app_for_board", lambda *a, **k: pytest.fail("build ran")
    )
    monkeypatch.setattr(
        loader, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )
    with pytest.raises(SystemExit) as stopped:
        loader.main()
    assert stopped.value.code == 2
    assert reason in capsys.readouterr().err


def test_loader_preserves_unrelated_extra_cflags_with_vector_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Non-conflicting inherited EXTRA_CFLAGS survive alongside VEC_VLEN."""
    _write_vector_board_repo(tmp_path, x3_vlen=256, x3_advertise=True)
    make_vars = loader.vector_app_make_vars(
        "vec_state_test",
        "x3",
        vlen=128,
        environment={"EXTRA_CFLAGS": "-DMY_FLAG=1 -DVEC_VLEN=128"},
        project_root=tmp_path,
    )
    assert make_vars == {
        "EXTRA_CFLAGS": "-DMY_FLAG=1 -DVEC_VLEN=128 -DVEC_ADVERTISE=1"
        + MATRIX_DEFAULT_FLAGS
    }


def test_vec_state_test_vlen_and_advertise_reach_program_and_build_identity(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Compiled vec_state_test receives VEC_VLEN and keeps distinct build identities.

    Builds the real vec_state_test through load_software.main() --build-only at
    scalar (0) and VLEN 128, 256, and 512, plus advertised vs unadvertised, and
    also builds a preprocessor probe sharing vec_state_test's Makefile so both
    VEC_VLEN and VEC_ADVERTISE are verified directly inside the linked ELF.
    Fails if VEC_VLEN or VEC_ADVERTISE fails to reach the C compiler.
    """
    app_dir = _scratch_vector_repo(
        tmp_path, "vec_state_test", x3_vlen=256, x3_advertise=True
    )
    monkeypatch.setattr(loader, "PROJECT_ROOT", tmp_path)
    monkeypatch.delenv("FROST_CPU_CLK_HZ", raising=False)
    monkeypatch.delenv("EXTRA_CFLAGS", raising=False)
    monkeypatch.delenv("MEM_CONFIG", raising=False)
    monkeypatch.delenv("FROST_DEBUG", raising=False)
    monkeypatch.setattr(
        loader, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )

    configs: list[tuple[str, list[str], int, int]] = [
        ("vcu118", [], 0, 0),
        ("x3", ["--vlen", "0"], 0, 0),
        ("x3", ["--vlen", "128"], 128, 1),
        ("x3", [], 256, 1),
        ("x3", ["--vlen", "512"], 512, 1),
        ("x3", ["--vlen", "256", "--no-vec-advertise"], 256, 0),
        ("vcu118", ["--vlen", "256", "--vec-advertise"], 256, 1),
    ]
    config_hashes: dict[tuple[str, int, int], str] = {}
    x3_elfs_by_vlen: dict[int, bytes] = {}
    last_cfg: tuple[str, list[str], str] | None = None

    for board, extra, want_vlen, want_adv in configs:
        monkeypatch.setattr(
            sys,
            "argv",
            ["load_software.py", board, "vec_state_test", *extra, "--build-only"],
        )
        loader.main()
        out = capsys.readouterr().out
        assert "FROST_BUILD_COMPLETE" in out
        sha_lines = [
            line.split("=", 1)[1]
            for line in out.splitlines()
            if line.startswith("FROST_BUILD_CONFIG_SHA256=")
        ]
        assert len(sha_lines) == 1
        sha = sha_lines[0]
        assert len(sha) == 64

        stamp = (app_dir / ".frost-build-config.bin").read_text(encoding="utf-8")
        assert f"-DVEC_VLEN={want_vlen}" in stamp
        assert f"-DVEC_ADVERTISE={want_adv}" in stamp

        elf = (app_dir / "sw.elf").read_bytes()
        # Prove VEC_VLEN reached the real C preprocessor: scalar vs vector branch.
        if want_vlen == 0:
            assert b"VS reads zero\0" in elf
            assert b"VS resets Off\0" not in elf
            assert b"vstart keeps log2(VLEN) bits\0" not in elf
            assert b"buffer in low BRAM\0" not in elf
        else:
            assert b"VS reads zero\0" not in elf
            assert b"VS resets Off\0" in elf
            assert b"vstart keeps log2(VLEN) bits\0" in elf
            assert b"buffer in low BRAM\0" in elf

        key = (board, want_vlen, want_adv)
        assert sha not in config_hashes.values(), f"duplicate build identity for {key}"
        config_hashes[key] = sha
        if board == "x3" and (want_vlen == 0 or want_adv == 1):
            x3_elfs_by_vlen[want_vlen] = elf
        last_cfg = (board, extra, sha)

    # Every VLEN (0, 128, 256, 512) must produce a distinct compiled program image.
    assert set(x3_elfs_by_vlen) == {0, 128, 256, 512}
    assert len(set(x3_elfs_by_vlen.values())) == 4

    # --skip-build accepts the matching configuration and rejects every mismatch.
    assert last_cfg is not None
    last_board, last_extra, last_sha = last_cfg
    called_vivado: list[list[str]] = []
    with monkeypatch.context() as skip_patch:
        skip_patch.setattr(loader, "select_target", lambda *a, **k: TARGET)
        skip_patch.setattr(loader, "run_vivado", lambda cmd: called_vivado.append(cmd))
        skip_patch.setattr(
            sys,
            "argv",
            [
                "load_software.py",
                last_board,
                "vec_state_test",
                *last_extra,
                "--skip-build",
                "--expected-build-config-sha256",
                last_sha,
            ],
        )
        loader.main()
    assert len(called_vivado) == 1

    monkeypatch.setattr(
        loader, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )
    for bad_argv in (
        ["vcu118", "vec_state_test", "--skip-build"],
        [
            "vcu118",
            "vec_state_test",
            "--vlen",
            "128",
            "--vec-advertise",
            "--skip-build",
        ],
        [
            "vcu118",
            "vec_state_test",
            "--vlen",
            "256",
            "--no-vec-advertise",
            "--skip-build",
        ],
        ["x3", "vec_state_test", "--vlen", "256", "--vec-advertise", "--skip-build"],
    ):
        # The exact name lets the loader validate against the device record
        # before touching the cable.
        monkeypatch.setattr(
            sys, "argv", ["load_software.py", *bad_argv, "--target-exact", TARGET]
        )
        with pytest.raises(SystemExit) as rejected:
            loader.main()
        assert rejected.value.code == 2

    # Verify that compiling vec_state_test directly without EXTRA_CFLAGS falls
    # back to scalar VEC_VLEN=0, proving the loader's flags are load-bearing.
    direct = subprocess.run(
        ["make", "-s", "clean"],
        cwd=app_dir,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert direct.returncode == 0
    direct_build = subprocess.run(
        ["make", "-s", "FPGA_CPU_CLK_FREQ=322265625"],
        cwd=app_dir,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert direct_build.returncode == 0, direct_build.stdout + direct_build.stderr
    fallback_elf = (app_dir / "sw.elf").read_bytes()
    assert b"VS reads zero\0" in fallback_elf
    assert b"VS resets Off\0" not in fallback_elf

    # Direct preprocessor probe using vec_state_test's Makefile: fail if either
    # exact VEC_VLEN value or VEC_ADVERTISE value does not reach the compiled ELF.
    (app_dir / "main.c").write_text(
        '#include "uart.h"\n'
        "#define STR_(x) #x\n"
        "#define STR(x) STR_(x)\n"
        "int main(void) {\n"
        '    uart_puts("PROBE:VLEN=" STR(VEC_VLEN) ":ADV=" STR(VEC_ADVERTISE));\n'
        "    return 0;\n"
        "}\n",
        encoding="utf-8",
    )
    for board, extra, want_vlen, want_adv in (
        ("vcu118", [], 0, 0),
        ("x3", ["--vlen", "128"], 128, 1),
        ("x3", [], 256, 1),
        ("x3", ["--vlen", "512"], 512, 1),
        ("x3", ["--vlen", "256", "--no-vec-advertise"], 256, 0),
    ):
        monkeypatch.setattr(
            sys,
            "argv",
            ["load_software.py", board, "vec_state_test", *extra, "--build-only"],
        )
        loader.main()
        capsys.readouterr()
        elf = (app_dir / "sw.elf").read_bytes()
        marker = f"PROBE:VLEN={want_vlen}:ADV={want_adv}\0".encode()
        assert marker in elf, f"{marker!r} missing from compiled ELF"


def test_vector_width_app_rebuilds_distinct_elf_per_vlen(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Non-state VEC_VLEN apps (e.g. vec_vtype_handoff_test) honor --vlen."""
    app_dir = _scratch_vector_repo(
        tmp_path, "vec_vtype_handoff_test", x3_vlen=256, x3_advertise=True
    )
    monkeypatch.setattr(loader, "PROJECT_ROOT", tmp_path)
    monkeypatch.delenv("FROST_CPU_CLK_HZ", raising=False)
    monkeypatch.delenv("EXTRA_CFLAGS", raising=False)
    monkeypatch.setattr(
        loader, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )
    elfs: dict[int, bytes] = {}
    hashes: dict[int, str] = {}
    for width in (128, 256, 512):
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "load_software.py",
                "x3",
                "vec_vtype_handoff_test",
                "--vlen",
                str(width),
                "--build-only",
            ],
        )
        loader.main()
        out = capsys.readouterr().out
        sha = next(
            line.split("=", 1)[1]
            for line in out.splitlines()
            if line.startswith("FROST_BUILD_CONFIG_SHA256=")
        )
        elfs[width] = (app_dir / "sw.elf").read_bytes()
        hashes[width] = sha
    assert len(set(elfs.values())) == 3
    assert len(set(hashes.values())) == 3
    # Last build was 512; --skip-build at 128 must fail before cable discovery.
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "load_software.py",
            "x3",
            "vec_vtype_handoff_test",
            "--vlen",
            "128",
            "--skip-build",
        ],
    )
    with pytest.raises(SystemExit) as rejected:
        loader.main()
    assert rejected.value.code == 2


def test_validate_prebuilt_vector_contract_rejects_bad_configs(tmp_path: Path) -> None:
    """Direct prebuilt validation fails closed on missing or conflicting vector flags."""
    directory = tmp_path / "vec_state_test"
    write_prebuilt(
        directory,
        minimal_debug_elf(),
        FPGA_CPU_CLK_FREQ="322265625",
        CFLAGS="-O3 -DVEC_VLEN=256 -DVEC_ADVERTISE=1",
    )
    ok = loader.validate_prebuilt_app(
        directory,
        322265625,
        "bram",
        True,
        app_name="vec_state_test",
        make_vars={"EXTRA_CFLAGS": "-DVEC_VLEN=256 -DVEC_ADVERTISE=1"},
    )
    assert ok["app"] == "vec_state_test"

    for bad_vars, pattern in (
        (None, "requires the selected vector settings"),
        ({}, "requires the selected vector settings"),
        ({"EXTRA_CFLAGS": "-DVEC_VLEN=256"}, "missing required vector macro"),
        (
            {"EXTRA_CFLAGS": "-DVEC_VLEN=64 -DVEC_ADVERTISE=1"},
            "unsupported VEC_VLEN=64",
        ),
        (
            {"EXTRA_CFLAGS": "-DVEC_VLEN=0 -DVEC_ADVERTISE=1"},
            "cannot set VEC_ADVERTISE=1 with VEC_VLEN=0",
        ),
        (
            {"EXTRA_CFLAGS": "-DVEC_VLEN=128 -DVEC_ADVERTISE=1"},
            "prebuilt vector length or advertisement differs",
        ),
        (
            {"EXTRA_CFLAGS": "-DVEC_VLEN=256 -DVEC_ADVERTISE=0"},
            "prebuilt vector length or advertisement differs",
        ),
    ):
        with pytest.raises(ValueError, match=pattern):
            loader.validate_prebuilt_app(
                directory,
                322265625,
                "bram",
                True,
                app_name="vec_state_test",
                make_vars=bad_vars,
            )

    # A prebuilt stamp lacking explicit VEC_VLEN/VEC_ADVERTISE or containing a
    # conflicting definition is rejected even for scalar VEC_VLEN=0.
    for bad_cflags in (
        "-O3",
        "-O3 -DVEC_VLEN=0",
        "-O3 -DVEC_VLEN=256 -UVEC_VLEN -DVEC_ADVERTISE=1",
        "-O3 -DVEC_VLEN=128 -DVEC_VLEN=256 -DVEC_ADVERTISE=1",
    ):
        (directory / ".frost-build-config.bin").write_text(
            f"MEM_CONFIG=bram|FROST_DEBUG=1|FPGA_CPU_CLK_FREQ=322265625|CFLAGS={bad_cflags}\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError):
            loader.validate_prebuilt_app(
                directory,
                322265625,
                "bram",
                True,
                app_name="vec_state_test",
                make_vars={"EXTRA_CFLAGS": "-DVEC_VLEN=0 -DVEC_ADVERTISE=0"},
            )


def test_vcu118_vector_loader_options_and_clocks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Opt-in VCU118 --vector selects 100 MHz, VLEN 256, misa.V, vector apps, and V DTB."""
    # Default VCU118 remains scalar at 200 MHz with no vector-unit apps.
    assert loader.board_clock_freq("vcu118", {}) == (200_000_000, False)
    assert loader.board_vector_config("vcu118") == (0, False)
    assert not (set(loader.valid_apps_for_board("vcu118")) & loader.VECTOR_UNIT_APPS)

    # Opt-in VCU118 vector selects 100 MHz, VLEN 256, advertised V, and vector apps.
    assert loader.board_clock_freq("vcu118", {}, vector=True) == (100_000_000, False)
    assert loader.board_clock_freq(
        "vcu118", {"FROST_CPU_CLK_HZ": "100000000"}, vector=True
    ) == (100_000_000, True)
    with pytest.raises(ValueError, match="fixed CPU clock"):
        loader.board_clock_freq("vcu118", {"FROST_CPU_CLK_HZ": "125000000"})
    assert loader.board_vector_config("vcu118", vector=True) == (256, True)
    vector_apps = set(loader.valid_apps_for_board("vcu118", vector=True))
    assert loader.VECTOR_UNIT_APPS - loader.X3_ONLY_VECTOR_APPS <= vector_apps
    assert not (vector_apps & loader.X3_ONLY_VECTOR_APPS)
    with pytest.raises(ValueError, match="fixed CPU clock"):
        loader.board_clock_freq(
            "vcu118", {"FROST_CPU_CLK_HZ": "200000000"}, vector=True
        )
    with pytest.raises(ValueError, match="fixed CPU clock"):
        loader.board_clock_freq(
            "vcu118", {"FROST_CPU_CLK_HZ": "125000000"}, vector=False
        )

    # CLI builds vector apps and vec_state_test at 100 MHz with VLEN=256, VEC_ADVERTISE=1.
    monkeypatch.delenv("FROST_CPU_CLK_HZ", raising=False)
    monkeypatch.delenv("EXTRA_CFLAGS", raising=False)
    monkeypatch.setattr(loader, "validate_prebuilt_app", lambda *a, **k: {})
    monkeypatch.setattr(
        loader, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )
    monkeypatch.setattr(loader, "_linux_boot_preflight", lambda: None)

    for argv, expected_clock, expected_cflags, expected_vector in (
        (["vcu118", "hello_world", "--vector", "--build-only"], 100_000_000, {}, True),
        (
            ["vcu118", "vec_arith_test", "--vector", "--build-only"],
            100_000_000,
            {"EXTRA_CFLAGS": "-DVEC_VLEN=256"},
            True,
        ),
        (
            ["vcu118", "vec_state_test", "--vector", "--build-only"],
            100_000_000,
            {"EXTRA_CFLAGS": "-DVEC_VLEN=256 -DVEC_ADVERTISE=1" + MATRIX_DEFAULT_FLAGS},
            True,
        ),
        (
            ["vcu118", "vec_fp_test", "--vector", "--build-only"],
            100_000_000,
            {"EXTRA_CFLAGS": "-DVEC_VLEN=256"},
            True,
        ),
        (["vcu118", "linux_boot", "--vector", "--build-only"], 100_000_000, {}, True),
        (["vcu118", "linux_boot", "--build-only"], 200_000_000, {}, False),
    ):
        seen: list[tuple[int, dict[str, str], bool]] = []

        def capture_compile(*args: Any, **kwargs: Any) -> bool:
            seen.append((args[2], args[4], bool(kwargs.get("vector", False))))
            return True

        with monkeypatch.context() as mp:
            mp.setattr(loader, "compile_app_for_board", capture_compile)
            mp.setattr(sys, "argv", ["load_software.py", *argv])
            loader.main()
        assert seen == [(expected_clock, expected_cflags, expected_vector)]

    # compile_app_for_board exports FROST_LINUX_VECTOR=1 for vcu118 vector and 0 for scalar.
    for vector_flag, expected_env in ((False, "0"), (True, "1")):
        captured_envs: list[dict[str, str]] = []

        def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            captured_envs.append(dict(kwargs["env"]))
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(loader.subprocess, "run", fake_run)
        monkeypatch.setattr(Path, "exists", lambda _self: True)
        monkeypatch.setenv("FROST_LINUX_VECTOR", "1" if not vector_flag else "0")
        assert loader.compile_app_for_board(
            "linux_boot",
            ROOT / "sw/apps/linux_boot",
            100_000_000 if vector_flag else 200_000_000,
            10800,
            ddr_bytes=1 << 31,
            board="vcu118",
            vector=vector_flag,
        )
        assert captured_envs[-1]["FROST_LINUX_BOARD"] == "vcu118"
        assert captured_envs[-1]["FROST_LINUX_VECTOR"] == expected_env
        assert captured_envs[-1]["FPGA_CPU_CLK_FREQ"] == str(
            100_000_000 if vector_flag else 200_000_000
        )

    # A --vlen vector build exports FROST_LINUX_VLEN; scalar builds and the default clear it.
    for vector_flag, vlen, expected_vlen_env in (
        (True, 128, "128"),
        (True, None, None),
        (False, 128, None),
    ):
        captured_envs = []
        monkeypatch.setenv("FROST_LINUX_VLEN", "512")
        assert loader.compile_app_for_board(
            "linux_boot",
            ROOT / "sw/apps/linux_boot",
            100_000_000 if vector_flag else 200_000_000,
            10800,
            ddr_bytes=1 << 31,
            board="vcu118",
            vector=vector_flag,
            vlen=vlen,
        )
        assert captured_envs[-1].get("FROST_LINUX_VLEN") == expected_vlen_env
    monkeypatch.delenv("FROST_LINUX_VLEN", raising=False)

    # The CLI passes linux_boot's --vlen through only on a vcu118 vector build.
    seen_vlen: list[int | None] = []

    def capture_vlen(*args: Any, **kwargs: Any) -> bool:
        seen_vlen.append(kwargs.get("vlen"))
        return True

    with monkeypatch.context() as mp:
        mp.setattr(loader, "compile_app_for_board", capture_vlen)
        for argv, expected in (
            (
                ["vcu118", "linux_boot", "--vector", "--vlen", "128", "--build-only"],
                128,
            ),
            (["vcu118", "linux_boot", "--vector", "--build-only"], None),
        ):
            mp.setattr(sys, "argv", ["load_software.py", *argv])
            loader.main()
            assert seen_vlen[-1] == expected

    # Error paths: x3 --no-vector, scalar vcu118 + vector app, --list-targets --vector.
    for bad_argv, expected_err in (
        (
            ["x3", "hello_world", "--no-vector"],
            "--no-vector is only supported for vcu118",
        ),
        (
            ["vcu118", "vec_arith_test", "--no-vector"],
            "vec_arith_test is not supported on vcu118",
        ),
        (["vcu118", "--list-targets", "--vector"], "cannot be combined"),
        (
            ["vcu118", "linux_boot", "--vlen", "128", "--build-only"],
            "--vlen with linux_boot needs a vcu118 --vector build",
        ),
        (
            ["vcu118", "linux_boot", "--vector", "--vlen", "0", "--build-only"],
            "--vlen with linux_boot must be one of 128, 256, 512",
        ),
    ):
        monkeypatch.setattr(sys, "argv", ["load_software.py", *bad_argv])
        with pytest.raises(SystemExit) as stopped:
            loader.main()
        assert stopped.value.code == 2
        assert expected_err in capsys.readouterr().err


def _minimal_isa_dtb(tmp_path: Path, name: str, *, vector: bool, vlen: int) -> Path:
    """Compile or build a minimal FDT advertising the given vector ISA state."""
    packer_mod = load_module(
        "frost_boot_image_managed_test",
        "linux/buildroot-external/board/frost/frost_boot_image.py",
    )
    dts = packer_mod.gen_dts(
        clk_hz=100_000_000 if vector else 200_000_000,
        initrd_range=None,
        bootargs="",
        model="frost",
        board="vcu118",
        vector=vector,
        vlen=vlen if vector else 256,
    )
    out = tmp_path / name
    out.mkdir(parents=True, exist_ok=True)
    packer_mod.compile_dtb(dts, out, "dtc")
    return out / "frost.dtb"


@pytest.fixture
def vcu118_project(tmp_path: Path) -> Path:
    """Provide the VCU118 loader with the production vector and DDR defaults."""
    fake_root = tmp_path / "repo"
    (fake_root / "fpga/build/vcu118/work").mkdir(parents=True)
    (fake_root / "sw/apps/linux_boot").mkdir(parents=True)
    (fake_root / "sw/apps/opensbi_smoke").mkdir(parents=True)
    (fake_root / "sw/apps/vec_fp_test").mkdir(parents=True)
    (fake_root / "boards/vcu118").mkdir(parents=True)
    (fake_root / "boards/vcu118/vcu118_frost.sv").write_text(
        (ROOT / "boards/vcu118/vcu118_frost.sv").read_text(), encoding="utf-8"
    )
    (fake_root / "boards/xilinx_frost_subsystem.sv").write_text(
        (ROOT / "boards/xilinx_frost_subsystem.sv").read_text(), encoding="utf-8"
    )
    (fake_root / "fpga/build/vcu118_ddr_bd.tcl").symlink_to(
        ROOT / "fpga/build/vcu118_ddr_bd.tcl"
    )
    return fake_root


def _write_vcu118_image(
    work: Path, width: int, clock: int | None = None, *, hybrid: bool = False
) -> Path:
    """Publish an image and the same metadata the build generates."""
    vcu118_meta = load_module("vcu118_metadata_test", "fpga/common/vcu118_metadata.py")
    work.mkdir(parents=True, exist_ok=True)
    image = work / "vcu118_frost.bit"
    image.write_bytes(f"image-{width}".encode())
    vcu118_meta.write_vcu118_bitstream_metadata(
        image,
        vector=bool(width),
        vlen=width,
        cpu_clock_hz=clock
        or (loader.VCU118_VECTOR_CLOCK_FREQ if width else loader.VCU118_CLK_HZ),
        rvy=hybrid,
        rvy_hybrid=hybrid,
    )
    return image


@pytest.mark.parametrize(
    "width,clock",
    [(256, 162_500_000), (256, 125_000_000), (256, 100_000_000), (0, 100_000_000)],
)
def test_vcu118_software_takes_the_recorded_clock(
    vcu118_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    width: int,
    clock: int,
) -> None:
    """The image's clock is used without FROST_CPU_CLK_HZ, and no other is accepted."""
    # Only an RVY vector build has a faster clock than the 100 MHz one.
    _write_vcu118_image(
        vcu118_project / "fpga/build/vcu118/work",
        width,
        clock,
        hybrid=bool(width) and clock > loader.VCU118_VECTOR_CLOCK_FREQ,
    )
    (vcu118_project / "sw/apps/hello_world").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(loader, "PROJECT_ROOT", vcu118_project)
    monkeypatch.delenv("EXTRA_CFLAGS", raising=False)
    # Unset, the loader takes the design from the record.
    monkeypatch.delenv("FROST_LINUX_RVY_HYBRID", raising=False)
    monkeypatch.setattr(loader, "validate_prebuilt_app", lambda *a, **k: {})
    clocks: list[int] = []

    def compile_app(_app: str, _dir: Path, clock_freq: int, *_: Any, **__: Any) -> bool:
        clocks.append(clock_freq)
        return True

    monkeypatch.setattr(loader, "compile_app_for_board", compile_app)
    options = ["--vector"] if width else []
    argv = ["load", "vcu118", "hello_world", *options, "--build-only"]
    monkeypatch.setattr(sys, "argv", argv)
    for value in (None, str(clock)):
        if value is None:
            monkeypatch.delenv("FROST_CPU_CLK_HZ", raising=False)
        else:
            monkeypatch.setenv("FROST_CPU_CLK_HZ", value)
        loader.main()
    assert clocks == [clock, clock]
    capsys.readouterr()
    other = 150_000_000 if width else 200_000_000
    monkeypatch.setenv("FROST_CPU_CLK_HZ", str(other))
    with pytest.raises(SystemExit) as rejected:
        loader.main()
    assert rejected.value.code == 2
    assert f"recorded bitstream's CPU clock of {clock} Hz" in capsys.readouterr().err
    assert clocks == [clock, clock]


@pytest.mark.parametrize(
    "option, hybrid, clock",
    (("--no-rvy", False, 100_000_000), ("--no-vector", True, 200_000_000)),
)
def test_vcu118_scalar_build_reads_the_boards_record_first(
    vcu118_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    option: str,
    hybrid: bool,
    clock: int,
) -> None:
    """A scalar program for a connected board takes the recorded design's clock."""
    image = _write_vcu118_image(
        vcu118_project / "fpga/build/vcu118/work", 0, clock, hybrid=hybrid
    )
    vcu118_meta = load_module("vcu118_metadata_test", "fpga/common/vcu118_metadata.py")
    device = loader.Vcu118Target(vcu118_project, TARGET)
    device.record(image, vcu118_meta.read_bitstream_sidecar(image))
    (vcu118_project / "sw/apps/hello_world").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(loader, "PROJECT_ROOT", vcu118_project)
    monkeypatch.setattr(loader, "validate_prebuilt_app", lambda *a, **k: {})
    monkeypatch.setattr(loader, "select_target", lambda *a, **k: TARGET)
    for name in ("EXTRA_CFLAGS", "FROST_CPU_CLK_HZ", "FROST_LINUX_RVY_HYBRID"):
        monkeypatch.delenv(name, raising=False)
    clocks: list[int] = []

    class CompileReachedError(Exception):
        pass

    def compile_app(_app: str, _dir: Path, clock_freq: int, *_: Any, **__: Any) -> bool:
        clocks.append(clock_freq)
        raise CompileReachedError

    monkeypatch.setattr(loader, "compile_app_for_board", compile_app)
    monkeypatch.setattr(sys, "argv", ["load", "vcu118", "hello_world", option])
    with pytest.raises(CompileReachedError):
        loader.main()
    assert clocks == [clock]


def test_vcu118_vector_record_without_rvy_takes_one_clock(tmp_path: Path) -> None:
    """Only an RVY vector build records a faster clock than the non-RVY one."""
    with pytest.raises(ValueError, match="invalid cpu_clock_hz"):
        _write_vcu118_image(tmp_path, 256, 125_000_000)
    _write_vcu118_image(tmp_path, 256, 125_000_000, hybrid=True)


@pytest.mark.parametrize("app", ("hello_world", "linux_boot"))
@pytest.mark.parametrize("option", (None, "--rvy", "--no-rvy"))
@pytest.mark.parametrize("hybrid", (False, True))
def test_vcu118_software_takes_the_recorded_rvy_design(
    vcu118_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    app: str,
    option: str | None,
    hybrid: bool,
) -> None:
    """Programs are built for the image's RVY design, and no other is accepted."""
    work = vcu118_project / "fpga/build/vcu118/work"
    clock = 125_000_000 if hybrid else loader.VCU118_VECTOR_CLOCK_FREQ
    _write_vcu118_image(work, 256, clock, hybrid=hybrid)
    (vcu118_project / "sw/apps/hello_world").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(loader, "PROJECT_ROOT", vcu118_project)
    monkeypatch.setattr(loader, "validate_prebuilt_app", lambda *a, **k: {})
    monkeypatch.setattr(loader, "_linux_boot_preflight", lambda: None)
    for name in ("EXTRA_CFLAGS", "FROST_CPU_CLK_HZ", "FROST_LINUX_RVY_HYBRID"):
        monkeypatch.delenv(name, raising=False)
    builds: list[bool] = []

    def compile_app(*_: Any, **build: Any) -> bool:
        builds.append(build.get("rvy_hybrid", False))
        return True

    monkeypatch.setattr(loader, "compile_app_for_board", compile_app)
    options = ["--vector", "--build-only", *([option] if option else [])]
    monkeypatch.setattr(sys, "argv", ["load", "vcu118", app, *options])
    if option is None or (option == "--rvy") is hybrid:
        loader.main()
        assert builds == [hybrid]
        return
    with pytest.raises(SystemExit) as rejected:
        loader.main()
    assert rejected.value.code == 2
    expected = "is an RVY hybrid build" if hybrid else "is not an RVY hybrid build"
    assert expected in capsys.readouterr().err
    assert not builds


@pytest.mark.parametrize(
    "board, options, hybrid, vector, clock",
    (
        ("vcu118", [], True, True, 125_000_000),
        ("vcu118", ["--no-vector"], True, False, 100_000_000),
        ("vcu118", ["--no-rvy"], False, False, 200_000_000),
        ("vcu118", ["--no-rvy", "--vector"], False, True, 100_000_000),
        ("x3", [], True, False, 322_265_625),
        ("x3", ["--no-rvy"], False, False, 322_265_625),
    ),
)
def test_loader_defaults_to_the_default_design(
    monkeypatch: pytest.MonkeyPatch,
    board: str,
    options: list[str],
    hybrid: bool,
    vector: bool,
    clock: int,
) -> None:
    """Without metadata the loader expects the image build.py builds by default."""
    default = sys.modules["vcu118_metadata"].DEFAULT_RVY
    monkeypatch.setattr(loader, "DEFAULT_RVY", default)
    monkeypatch.setattr(loader, "read_vcu118_bitstream_metadata", lambda _root: None)
    monkeypatch.setattr(loader, "validate_prebuilt_app", lambda *a, **k: {})
    for name in ("FROST_CPU_CLK_HZ", "FROST_LINUX_RVY_HYBRID"):
        monkeypatch.delenv(name, raising=False)
    builds: list[tuple[int, bool, bool]] = []

    def compile_app(_app: str, _dir: Path, hz: int, *_: Any, **build: Any) -> bool:
        builds.append((hz, build.get("rvy_hybrid", False), build.get("vector", False)))
        return True

    monkeypatch.setattr(loader, "compile_app_for_board", compile_app)
    argv = ["load", board, "hello_world", "--build-only", *options]
    monkeypatch.setattr(sys, "argv", argv)
    loader.main()
    assert builds == [(clock, hybrid, vector)]


@pytest.mark.parametrize("rvy", [True, False])
def test_x3_loader_keeps_the_same_clock_with_and_without_rvy(rvy: bool) -> None:
    """The X3 rated clock is the same with and without RVY."""
    expected = int(loader.BOARD_CONFIG["x3"]["clock_freq"])
    assert loader.board_clock_freq("x3", {}, rvy=rvy, rvy_hybrid=rvy) == (
        expected,
        False,
    )


def test_hybrid_design_refuses_the_whole_ddr_walk(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """These diagnostics reach the capability tag table, where accesses fault."""
    monkeypatch.delenv("FROST_LINUX_RVY_HYBRID", raising=False)
    for name in ("ddr_walk", "x3_ecc_capture_order"):
        argv = ["load", "x3", name, "--build-only", "--rvy"]
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as rejected:
            loader.main()
        assert rejected.value.code == 2
        assert f"{name} covers all of DDR" in capsys.readouterr().err


@pytest.mark.parametrize("board, capacity", (("vcu118", 1 << 31), ("x3", 1 << 30)))
def test_hybrid_programs_end_below_the_tag_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, board: str, capacity: int
) -> None:
    """A hybrid build gives Linux and the programs the DDR below the tag table."""
    for name in ("FROST_DDR_CAPACITY_LOG2_BYTES", "FROST_LINUX_MEM_SIZE"):
        monkeypatch.delenv(name, raising=False)
    environments = []

    def run(command: list[str], **kwargs: Any) -> Any:
        environments.append(kwargs["env"])
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(loader.subprocess, "run", run)
    for name in ("sw.mem", "sw.txt"):
        (tmp_path / name).write_text("00000013\n")
    options = {"ddr_bytes": capacity, "board": board, "rvy_hybrid": True}
    assert loader.compile_app_for_board("linux_boot", tmp_path, 1, 1, **options)
    limit = capacity - capacity // 128
    for environment in environments:
        assert environment["FROST_LINUX_RVY_HYBRID"] == "1"
        assert int(environment["FROST_LINUX_MEM_SIZE"]) == limit
        design = ("FROST_RVY", "FROST_RVY_HYBRID", "FROST_PURECAP")
        assert [environment[name] for name in design] == ["1", "1", "0"]
    # The whole of DDR would include the tag table.
    environments.clear()
    monkeypatch.setenv("FROST_LINUX_MEM_SIZE", str(capacity))
    assert not loader.compile_app_for_board("linux_boot", tmp_path, 1, 1, **options)
    assert not environments


# The record build.py writes for a --no-rvy VCU118 image.
PURECAP_ONLY_RECORD = {
    "vector": True,
    "vlen": 256,
    "cpu_clock_hz": 125_000_000,
    "rvy": True,
    "rvy_hybrid": False,
}


@pytest.mark.parametrize("purecap", ["0", "1"])
def test_recorded_capability_only_image_is_refused(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], purecap: str
) -> None:
    """Neither program ABI restores support for an unpaired image."""
    monkeypatch.setattr(
        loader, "read_vcu118_bitstream_metadata", lambda _root: PURECAP_ONLY_RECORD
    )
    monkeypatch.setenv("FROST_PURECAP", purecap)
    monkeypatch.setattr(
        loader, "compile_app_for_board", lambda *a, **k: pytest.fail("compiled")
    )
    monkeypatch.setattr(sys, "argv", ["load", "vcu118", "hello_world", "--build-only"])
    with pytest.raises(SystemExit):
        loader.main()
    assert "rvy and rvy_hybrid must match" in capsys.readouterr().err


INTEGER_STAMP = {"CFLAGS": "-O3", "LINKER_SCRIPT": "../../common/link.ld"}
HYBRID_STAMP = {**INTEGER_STAMP, "CFLAGS": "-O3 -DFROST_RVY_DESIGN=1"}
PURECAP_STAMP = {"CFLAGS": "-O3", "LINKER_SCRIPT": "../../common/link_purecap.ld"}
HYBRID_START_STAMP = {**PURECAP_STAMP, "CFLAGS": "-DFROST_PURECAP_HYBRID"}
ASSEMBLY_STAMP = {"ASM_FLAGS": "", "LINKER_SCRIPT": "../../common/link.ld"}


@pytest.mark.parametrize(
    "stamp, rvy_hybrid, refused",
    (
        (INTEGER_STAMP, False, None),
        (INTEGER_STAMP, True, "not built for an RVY design"),
        (HYBRID_STAMP, True, None),
        (HYBRID_STAMP, False, "not built for a design without RVY"),
        (ASSEMBLY_STAMP, True, None),
        (ASSEMBLY_STAMP, False, None),
        (PURECAP_STAMP, False, "requires RVY and hybrid startup"),
        (PURECAP_STAMP, True, "requires RVY and hybrid startup"),
        (HYBRID_START_STAMP, True, None),
        (HYBRID_START_STAMP, False, "requires RVY and hybrid startup"),
    ),
)
def test_image_design_must_match(
    tmp_path: Path,
    stamp: dict[str, str],
    rvy_hybrid: bool,
    refused: str | None,
) -> None:
    """A build stamp tells which designs run its image."""
    error = loader.image_design_error(tmp_path, stamp, rvy_hybrid=rvy_hybrid)
    if refused is None:
        assert error is None
    else:
        assert error is not None and refused in error


@pytest.mark.parametrize("change", ["replace", "remove"])
def test_vcu118_checks_published_profile_before_discovery(
    vcu118_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: str,
) -> None:
    """The completion record binds the published width to the selected image."""
    image = _write_vcu118_image(vcu118_project / "fpga/build/vcu118/work", 128)
    sidecar = image.with_suffix(".bit.json")
    record = {
        "board": "vcu118",
        image.name: programmer.file_sha256(image),
        sidecar.name: programmer.file_sha256(sidecar),
    }
    image.with_suffix(".complete.json").write_text(json.dumps(record))
    if change == "replace":
        sidecar.write_text(json.dumps(json.loads(sidecar.read_text()) | {"vlen": 512}))
    else:
        sidecar.unlink()
    script = vcu118_project / "fpga/program/main.py"
    monkeypatch.setattr(programmer, "__file__", str(script))
    monkeypatch.setattr(
        programmer, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )
    monkeypatch.setattr(sys, "argv", ["program", "vcu118"])
    with pytest.raises(SystemExit):
        programmer.main()
    assert f"SHA-256 mismatch for {sidecar.name}" in capsys.readouterr().err


def test_vcu118_target_image_round_trip(
    vcu118_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A selected cable and server identify one programmed vector profile."""
    root = vcu118_project
    work = root / "fpga/build/vcu118/work"
    monkeypatch.setattr(programmer, "__file__", str(root / "fpga/program/main.py"))
    monkeypatch.setattr(loader, "PROJECT_ROOT", root)
    monkeypatch.setattr(loader, "_linux_boot_preflight", lambda: None)
    monkeypatch.setattr(loader, "validate_prebuilt_app", lambda *a, **k: {})
    for name in (
        "FROST_CPU_CLK_HZ",
        "FROST_LINUX_VLEN",
        "FROST_LINUX_DTB",
        "FROST_LINUX_PREBUILT",
        "EXTRA_CFLAGS",
    ):
        monkeypatch.delenv(name, raising=False)
    cable = "localhost:3121/xilinx_tcf/Digilent/cable"
    other = cable + "-other"
    endpoints = {
        (cable, "one:3121"): 128,
        (other, "one:3121"): 512,
        (cable, "two:3121"): 256,
    }
    discovered: list[tuple[str, str | None]] = []

    def discover(
        vivado: str, remote: str, *, hw_server_url: str | None = None
    ) -> list[str]:
        discovered.append((remote, hw_server_url))
        return [TARGET, cable, other]

    monkeypatch.setitem(
        loader.select_target.__globals__, "get_available_targets", discover
    )
    commands: list[list[str]] = []

    def run(command: list[str], *, check: bool) -> None:
        assert check
        commands.append(command[command.index("-tclargs") + 1 :])

    monkeypatch.setattr(programmer.subprocess, "run", run)
    monkeypatch.setattr(loader, "run_vivado", lambda command: run(command, check=True))
    for (name, server), width in endpoints.items():
        image = _write_vcu118_image(work, width)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "program",
                "vcu118",
                "--target-exact",
                name,
                "--hw-server-url",
                server,
            ],
        )
        programmer.main()
        assert commands[-1] == [str(root), "vcu118", name, "", str(image), server]

    builds: list[tuple[str, int | None]] = []

    def compile_app(*args: Any, **kwargs: Any) -> bool:
        builds.append((args[4].get("EXTRA_CFLAGS", ""), kwargs.get("vlen")))
        return True

    monkeypatch.setattr(loader, "compile_app_for_board", compile_app)
    for (name, server), width in endpoints.items():
        index = "0" if name == cable else "1"
        remote = server.split(":")[0]
        before = len(discovered)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "load",
                "vcu118",
                "vec_fp_test",
                remote,
                "--vector",
                "--target",
                index,
            ],
        )
        loader.main()
        assert discovered[before:] == [(remote, None)]
        assert builds[-1] == (f"-DVEC_VLEN={width}", None)
        assert commands[-1] == [
            str(root),
            "vec_fp_test",
            name,
            remote,
            "1",
            "",
            "vcu118",
            "",
        ]

    args = ["--vector", "--target-exact", other, "--hw-server-url", "one:3121"]
    for app in ("linux_boot", "opensbi_smoke"):
        monkeypatch.setattr(sys, "argv", ["load", "vcu118", app, *args])
        loader.main()
        assert builds[-1] == ("", 512)
        assert commands[-1] == [
            str(root),
            app,
            other,
            "",
            "1",
            "one:3121",
            "vcu118",
            "",
        ]
    before = len(discovered)
    monkeypatch.setattr(
        sys, "argv", ["load", "vcu118", "vec_fp_test", *args, "--build-only"]
    )
    loader.main()
    assert len(discovered) == before
    assert builds[-1] == ("-DVEC_VLEN=512", None)

    built, loaded = len(builds), len(commands)
    for app in ("linux_boot", "vec_fp_test"):
        monkeypatch.setattr(
            sys, "argv", ["load", "vcu118", app, *args, "--vlen", "128"]
        )
        with pytest.raises(SystemExit) as rejected:
            loader.main()
        assert rejected.value.code == 2
        assert "VLEN 512" in capsys.readouterr().err
    assert len(builds) == built and len(commands) == loaded

    # An unannotated image must clear only the selected device's profile.
    image.with_suffix(".bit.json").unlink()
    monkeypatch.setattr(
        sys, "argv", ["program", "vcu118", "one", "--target-exact", cable]
    )
    programmer.main()
    for name, width in ((cable, 256), (other, 512)):
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "load",
                "vcu118",
                "vec_fp_test",
                "one",
                "--vector",
                "--target-exact",
                name,
            ],
        )
        loader.main()
        assert builds[-1] == (f"-DVEC_VLEN={width}", None)


@pytest.mark.parametrize(
    "fault, diagnostic",
    [
        ("[1]", "JSON object"),
        ("{", "invalid VCU118 target record"),
        ("hw_target", "target or server mismatch"),
        ("hw_server_url", "target or server mismatch"),
        ("profile", "JSON object"),
        ("part", "wrong FPGA part"),
        ("cpu_clock_hz", "invalid cpu_clock_hz"),
        ("vlen", "vector metadata must have vlen"),
    ],
)
def test_vcu118_rejects_malformed_or_misplaced_target_records(
    vcu118_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fault: str,
    diagnostic: str,
) -> None:
    """A bad target record cannot silently select a different width."""
    root = vcu118_project
    image = _write_vcu118_image(root / "fpga/build/vcu118/work", 128)
    profile = programmer.read_image_sidecar(image.with_suffix(".bit.json"))
    device = loader.Vcu118Target(root, "cable", remote_host="host")
    device.record(image, profile)
    record = json.loads(device.path.read_text())
    if fault in ("[1]", "{"):
        device.path.write_text(fault)
    else:
        if fault in ("hw_target", "hw_server_url"):
            record[fault] = "other"
        elif fault == "profile":
            record[fault] = []
        else:
            record["profile"][fault] = "xcu26_ux35" if fault == "part" else 0
        device.path.write_text(json.dumps(record))
    monkeypatch.setattr(loader, "PROJECT_ROOT", root)
    monkeypatch.setattr(loader, "select_target", lambda *a, **kw: "cable")
    monkeypatch.setattr(
        loader, "compile_app_for_board", lambda *a, **kw: pytest.fail("compiled")
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "load",
            "vcu118",
            "vec_fp_test",
            "--vector",
            "--hw-server-url",
            "host:3121",
        ],
    )
    with pytest.raises(SystemExit) as stopped:
        loader.main()
    assert stopped.value.code == 2
    assert diagnostic in capsys.readouterr().err


def test_vcu118_target_state_isolation(
    vcu118_project: Path,
) -> None:
    """Check isolation, null profiles and replacement during programming."""
    root = vcu118_project
    image = _write_vcu118_image(root / "fpga/build/vcu118/work", 512)
    profile = programmer.read_image_sidecar(image.with_suffix(".bit.json"))
    device = loader.Vcu118Target(root, "Cable/A")
    assert device.read() is None
    device.record(image, profile)
    assert device.read() == profile
    assert (
        loader.Vcu118Target(root, "Cable/A", hw_server_url="localhost:3121").read()
        == profile
    )
    assert loader.Vcu118Target(root, "cable/A").read() is None
    assert (
        loader.Vcu118Target(root, "Cable/A", hw_server_url="localhost:3122").read()
        is None
    )
    device.record(image, None)
    assert device.read() is None
    device.record(image, profile)
    image.write_bytes(b"replaced")
    with pytest.raises(ValueError, match="SHA-256"):
        device.record(image, profile)
    assert device.read() is None


@pytest.mark.parametrize(
    "width,options,reason",
    [
        (128, ["--no-vector"], "pass --vector"),
        (0, ["--vector"], "is scalar"),
        (0, ["--vlen", "128"], "requires --vlen 0"),
    ],
)
def test_vcu118_target_requires_matching_vector_mode(
    vcu118_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    width: int,
    options: list[str],
    reason: str,
) -> None:
    """Check scalar and vector selections before building or loading."""
    root = vcu118_project
    (root / "sw/apps/vec_state_test").mkdir()
    image = _write_vcu118_image(root / "fpga/build/vcu118/work", width)
    device = loader.Vcu118Target(root, "selected")
    device.record(image, programmer.read_image_sidecar(image.with_suffix(".bit.json")))
    monkeypatch.setattr(loader, "PROJECT_ROOT", root)
    monkeypatch.setattr(loader, "select_target", lambda *a, **kw: "selected")
    monkeypatch.setattr(
        loader, "compile_app_for_board", lambda *a, **kw: pytest.fail("compiled")
    )
    monkeypatch.setattr(sys, "argv", ["load", "vcu118", "vec_state_test", *options])
    with pytest.raises(SystemExit) as stopped:
        loader.main()
    assert stopped.value.code == 2
    assert reason in capsys.readouterr().err


def test_vcu118_offline_image_and_dtb_verification(
    tmp_path: Path,
    vcu118_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Loader and programmer enforce recorded VCU118 VLEN across Linux, apps, custom DTBs, and prebuilt images."""
    vcu118_meta = load_module("vcu118_metadata_test", "fpga/common/vcu118_metadata.py")
    fake_root = vcu118_project
    ext_bit = _write_vcu118_image(tmp_path / "ext_build/work", 128)
    monkeypatch.setattr(programmer, "select_target", lambda *a, **k: TARGET)
    with monkeypatch.context() as mp:
        mp.setattr(programmer.subprocess, "run", lambda *a, **k: None)
        vcu118_meta.record_programmed_vcu118_bitstream(fake_root, ext_bit)
    recorded = vcu118_meta.read_vcu118_bitstream_metadata(fake_root)
    assert (
        recorded is not None and recorded["vlen"] == 128 and recorded["vector"] is True
    )

    # Finding 1 regression: running a later --stop-after synth at VLEN 512 must NOT wipe
    # programmed_bitstream.json or vcu118_frost.bit.json, and must never infer VLEN 512.
    work_bit = fake_root / "fpga/build/vcu118/work/vcu118_frost.bit"
    work_bit.write_bytes(b"vcu118-local-v128")
    vcu118_meta.write_vcu118_bitstream_metadata(
        work_bit, vector=True, vlen=128, cpu_clock_hz=100_000_000
    )
    vcu118_meta.write_vcu118_netlist_config(
        fake_root / "fpga/build/vcu118/work",
        vector=True,
        vlen=512,
        cpu_clock_hz=100_000_000,
        misaligned_hw=True,
    )
    work_sidecar = vcu118_meta.read_bitstream_sidecar(work_bit)
    assert work_sidecar is not None and work_sidecar["vlen"] == 128
    recorded_after_synth = vcu118_meta.read_vcu118_bitstream_metadata(fake_root)
    assert recorded_after_synth is not None and recorded_after_synth["vlen"] == 128

    # An un-annotated .bit next to VLEN-512 netlist config must NOT be relabeled as 512,
    # and programming it must clear any stale VLEN inference from work_dir/vcu118_frost.bit.
    unannotated_bit = fake_root / "fpga/build/vcu118/work/legacy_no_sidecar.bit"
    unannotated_bit.write_bytes(b"legacy-unannotated")
    assert vcu118_meta.read_bitstream_sidecar(unannotated_bit) is None
    vcu118_meta.record_programmed_vcu118_bitstream(fake_root, unannotated_bit)
    assert vcu118_meta.read_vcu118_bitstream_metadata(fake_root) is None

    # Removing programmed_bitstream.json leaves netlist-only dirs returning None (never 512),
    # while restoring VLEN-128 ext_bit restores the active board record.
    (
        fake_root
        / "fpga/build/vcu118/work"
        / vcu118_meta.VCU118_PROGRAMMED_METADATA_NAME
    ).unlink()
    work_bit.unlink()
    (fake_root / "fpga/build/vcu118/work/vcu118_frost.bit.json").unlink()
    assert vcu118_meta.read_vcu118_bitstream_metadata(fake_root) is None
    vcu118_meta.record_programmed_vcu118_bitstream(fake_root, ext_bit)

    # Corrupted SHA-256 sidecar is rejected by program_bitstream.py before cable access.
    ext_bit.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="SHA-256"):
        vcu118_meta.read_bitstream_sidecar(ext_bit)
    with monkeypatch.context() as mp:
        mp.setattr(
            programmer, "select_target", lambda *a, **k: pytest.fail("cable touched")
        )
        mp.setattr(
            sys,
            "argv",
            ["program_bitstream.py", "vcu118", "--bitstream", str(ext_bit)],
        )
        with pytest.raises(SystemExit) as stopped:
            programmer.main()
        assert stopped.value.code == 2
        assert "SHA-256" in capsys.readouterr().err

    monkeypatch.setattr(loader, "PROJECT_ROOT", fake_root)
    monkeypatch.setattr(loader, "_linux_boot_preflight", lambda: None)
    monkeypatch.setattr(loader, "validate_prebuilt_app", lambda *a, **k: {})
    monkeypatch.setattr(
        loader, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )
    monkeypatch.delenv("FROST_LINUX_DTB", raising=False)
    monkeypatch.delenv("FROST_LINUX_VLEN", raising=False)
    monkeypatch.delenv("FROST_LINUX_PREBUILT", raising=False)

    # Firmware builds inherit the VLEN recorded for the target.
    firmware_settings: list[tuple[str, str | None, str | None]] = []

    def capture_make(
        command: list[str], *, cwd: Path, env: dict[str, str], **_: Any
    ) -> subprocess.CompletedProcess[str]:
        if command != ["make", "clean"]:
            firmware_settings.append(
                (cwd.name, env.get("FROST_LINUX_VECTOR"), env.get("FROST_LINUX_VLEN"))
            )
        return subprocess.CompletedProcess(command, 0)

    with monkeypatch.context() as mp:
        mp.setattr(loader.subprocess, "run", capture_make)
        for app in ("linux_boot", "opensbi_smoke"):
            app_dir = fake_root / "sw/apps" / app
            (app_dir / "sw.mem").touch()
            (app_dir / "sw.txt").touch()
            mp.setattr(
                sys,
                "argv",
                ["load_software.py", "vcu118", app, "--build-only"],
            )
            loader.main()
    assert firmware_settings == [
        ("linux_boot", "1", "128"),
        ("opensbi_smoke", "1", "128"),
    ]

    # 2. vec_fp_test --vector without --vlen also inherits VEC_VLEN=128.
    seen_app_cflags: list[str] = []

    def capture_app(*args: Any, **kwargs: Any) -> bool:
        seen_app_cflags.append((args[4] or {}).get("EXTRA_CFLAGS", ""))
        return True

    with monkeypatch.context() as mp:
        mp.setattr(loader, "compile_app_for_board", capture_app)
        mp.setattr(
            sys,
            "argv",
            ["load_software.py", "vcu118", "vec_fp_test", "--vector", "--build-only"],
        )
        loader.main()
    assert seen_app_cflags == ["-DVEC_VLEN=128"]

    # Finding 2 regression: ordinary (non-VEC_VLEN_APPS) apps work with --vector
    # on a recorded VLEN-128 build instead of inheriting meta_vlen and failing.
    (fake_root / "sw/apps/hello_world").mkdir(parents=True)
    hello_calls: list[dict[str, str] | None] = []

    def capture_hello(*args: Any, **kwargs: Any) -> bool:
        hello_calls.append(args[4])
        return True

    with monkeypatch.context() as mp:
        mp.setattr(loader, "compile_app_for_board", capture_hello)
        mp.setattr(
            sys,
            "argv",
            ["load_software.py", "vcu118", "hello_world", "--vector", "--build-only"],
        )
        loader.main()
    assert hello_calls == [{}]

    # Explicit --vlen on an ordinary app is still rejected.
    with monkeypatch.context() as mp:
        mp.setattr(
            sys,
            "argv",
            [
                "load_software.py",
                "vcu118",
                "hello_world",
                "--vector",
                "--vlen",
                "128",
                "--build-only",
            ],
        )
        with pytest.raises(SystemExit) as stopped:
            loader.main()
        assert stopped.value.code == 2
        assert (
            "--vlen is only valid for vector-width applications"
            in capsys.readouterr().err
        )

    # 3. Refusal paths: mismatched --vlen, explicit --no-vector,
    # mismatched FROST_LINUX_VLEN, mismatched FROST_LINUX_DTB, and mismatched prebuilt sw_ddr.mem.
    dtb_128 = _minimal_isa_dtb(tmp_path, "dtb128", vector=True, vlen=128)
    dtb_256 = _minimal_isa_dtb(tmp_path, "dtb256", vector=True, vlen=256)
    dtb_scalar = _minimal_isa_dtb(tmp_path, "dtbsc", vector=False, vlen=256)

    for argv, env_vars, expected_err in (
        (
            ["vcu118", "linux_boot", "--vector", "--vlen", "256", "--build-only"],
            {},
            "does not match recorded VCU118 bitstream VLEN 128",
        ),
        (
            ["vcu118", "vec_fp_test", "--vector", "--vlen", "256", "--build-only"],
            {},
            "does not match recorded VCU118 bitstream VLEN 128",
        ),
        (
            ["vcu118", "linux_boot", "--no-vector", "--build-only"],
            {},
            "pass --vector instead of --no-vector",
        ),
        (
            ["vcu118", "linux_boot", "--vector", "--build-only"],
            {"FROST_LINUX_VLEN": "256"},
            "FROST_LINUX_VLEN=256 does not match selected VLEN 128",
        ),
        (
            ["vcu118", "linux_boot", "--vector", "--build-only"],
            {"FROST_LINUX_DTB": str(dtb_256)},
            "advertises VLEN 256, expected VLEN 128",
        ),
        (
            ["vcu118", "linux_boot", "--vector", "--build-only"],
            {"FROST_LINUX_DTB": str(dtb_scalar)},
            "requires 'v'",
        ),
    ):
        with monkeypatch.context() as mp:
            for k, v in env_vars.items():
                mp.setenv(k, v)
            mp.setattr(sys, "argv", ["load_software.py", *argv])
            with pytest.raises(SystemExit) as stopped:
                loader.main()
            assert stopped.value.code == 2
            assert expected_err in capsys.readouterr().err

    # Finding 5 regression: end-to-end unmocked Linux packaging with FROST_LINUX_DTB
    # on a recorded VLEN-128 build (real makeclean/make -> frost_boot_image.py).
    linux_make_dir = fake_root / "sw/apps/linux_boot"
    (linux_make_dir / "Makefile").symlink_to(ROOT / "sw/apps/linux_boot/Makefile")
    (fake_root / "sw/common").mkdir(parents=True)
    (fake_root / "sw/common/make_dword_mem.py").symlink_to(
        ROOT / "sw/common/make_dword_mem.py"
    )
    (fake_root / "linux").mkdir(parents=True)
    (fake_root / "linux/buildroot-external").symlink_to(
        ROOT / "linux/buildroot-external"
    )
    (fake_root / "linux/build-mmu/images").mkdir(parents=True)
    (fake_root / "linux/build-mmu/images/rootfs.cpio").write_bytes(b"cpio")
    (fake_root / "linux/build-mmu/images/fw_jump.bin").write_bytes(bytes(range(64)) * 4)
    (fake_root / "linux/opensbi_build.py").write_text(
        "import argparse, pathlib\n"
        "p = argparse.ArgumentParser(); p.add_argument('--out', required=True)\n"
        "a, _ = p.parse_known_args()\n"
        "d = pathlib.Path(a.out) / 'platform/generic/firmware'; d.mkdir(parents=True, exist_ok=True)\n"
        "(d / 'fw_jump.bin').write_bytes(bytes(range(64)) * 4)\n"
        "(d / 'fw_jump.elf').write_bytes(b'ELF')\n",
        encoding="utf-8",
    )
    fake_kernel = tmp_path / "Image"
    fake_kernel.write_bytes(b"LINUX" + bytes(4096))
    (fake_root / "linux/debian_kernel.py").write_text(
        f"import sys\nprint({str(fake_kernel)!r})\n", encoding="utf-8"
    )

    packer_mod = load_module(
        "frost_boot_image_prebuilt_test",
        "linux/buildroot-external/board/frost/frost_boot_image.py",
    )
    nfs_custom_dir = tmp_path / "custom_nfs_128_build"
    nfs_custom_dir.mkdir()
    nfs_custom_128 = tmp_path / "custom_nfs_v128.dtb"
    nfs_custom_128.write_bytes(
        packer_mod.compile_dtb(
            packer_mod.gen_dts(
                clk_hz=100_000_000,
                initrd_range=None,
                bootargs=packer_mod.nfsroot_bootargs("192.0.2.1:/export"),
                model="test-custom-v128",
                board="vcu118",
                vector=True,
                vlen=128,
            ),
            nfs_custom_dir,
            "dtc",
        )
    )
    with monkeypatch.context() as mp:
        mp.setenv("FROST_LINUX_DTB", str(nfs_custom_128))
        mp.setenv("FROST_LINUX_KERNEL", str(fake_kernel))
        mp.setenv("FROST_LINUX_NFSROOT", "192.0.2.1:/export")
        mp.setattr(
            sys,
            "argv",
            ["load_software.py", "vcu118", "linux_boot", "--vector", "--build-only"],
        )
        loader.main()
    vcu118_meta.verify_dtb_vector_config(
        packer_mod.read_prebuilt_dtb(linux_make_dir / "sw_ddr.txt", 2 << 30),
        expected_vector=True,
        expected_vlen=128,
        source="real packaged sw_ddr.txt",
    )
    vcu118_meta.verify_dtb_vector_config(
        packer_mod.read_prebuilt_dtb(linux_make_dir / "sw_ddr.mem", 2 << 30),
        expected_vector=True,
        expected_vlen=128,
        source="real packaged sw_ddr.mem",
    )

    # Finding 3 regression: prebuilt sw_ddr.txt (what load_software.tcl actually loads)
    # is validated directly, so a VLEN-128 sw_ddr.mem beside a stale VLEN-256 sw_ddr.txt
    # must be refused.
    prebuilt_dir = fake_root / "sw/apps/linux_boot"
    layout = packer_mod.plan_layout(0x1000)
    shim = packer_mod.build_shim(
        prebuilt_dir, layout, "riscv64-linux-", "rv64i_zicsr", "lp64"
    )
    packer_mod.write_images(
        prebuilt_dir,
        layout,
        shim,
        b"\x00" * 64,
        b"\x00" * 64,
        dtb_256.read_bytes(),
        None,
    )
    saved_txt_256 = (prebuilt_dir / "sw_ddr.txt").read_bytes()
    packer_mod.write_images(
        prebuilt_dir,
        layout,
        shim,
        b"\x00" * 64,
        b"\x00" * 64,
        dtb_128.read_bytes(),
        None,
    )
    (prebuilt_dir / "sw_ddr.txt").write_bytes(saved_txt_256)
    with monkeypatch.context() as mp:
        mp.setenv("FROST_LINUX_PREBUILT", "1")
        mp.setattr(
            sys,
            "argv",
            ["load_software.py", "vcu118", "linux_boot", "--vector", "--build-only"],
        )
        with pytest.raises(SystemExit) as stopped:
            loader.main()
        assert stopped.value.code == 2
        assert "advertises VLEN 256, expected VLEN 128" in capsys.readouterr().err

    # Prebuilt sw_ddr.mem without sw_ddr.txt must also be refused because Tcl loads sw_ddr.txt.
    (prebuilt_dir / "sw_ddr.txt").unlink()
    with monkeypatch.context() as mp:
        mp.setenv("FROST_LINUX_PREBUILT", "1")
        mp.setattr(
            sys,
            "argv",
            ["load_software.py", "vcu118", "linux_boot", "--vector", "--build-only"],
        )
        with pytest.raises(SystemExit) as stopped:
            loader.main()
        assert stopped.value.code == 2
        assert "Prebuilt Linux boot requires" in capsys.readouterr().err

    packer_mod.write_images(
        prebuilt_dir,
        layout,
        shim,
        b"\x00" * 64,
        b"\x00" * 64,
        dtb_128.read_bytes(),
        None,
    )
    with monkeypatch.context() as mp:
        mp.setenv("FROST_LINUX_PREBUILT", "1")
        mp.setattr(loader.subprocess, "run", capture_make)
        mp.setattr(
            sys,
            "argv",
            ["load_software.py", "vcu118", "linux_boot", "--vector", "--build-only"],
        )
        loader.main()


def test_standalone_asm_prebuilt_has_no_capacity_cflag(tmp_path: Path) -> None:
    """Raw assembly uses ASM_FLAGS and defines _start directly."""
    app = tmp_path / "c_ext_test"
    write_prebuilt(
        app,
        minimal_debug_elf(main=False),
        ASM_SRC="c_ext_test.S",
        ASM_FLAGS="-march=rv64gc -mabi=lp64d",
        BOOT_CFLAGS="-nostdlib",
    )
    result = loader.validate_prebuilt_app(
        app, 161_132_812, "bram", True, ddr_bytes=loader.board_ddr_bytes("x3")
    )
    assert result["startStrategy"] == "reset"


def test_common_prebuilt_requires_cflags(tmp_path: Path) -> None:
    """A truncated common.mk stamp must still fail the board check."""
    app = tmp_path / "hello_world"
    write_prebuilt(app, minimal_debug_elf(), SRC_C="main.c")
    with pytest.raises(ValueError, match="DDR capacity"):
        loader.validate_prebuilt_app(
            app, 161_132_812, "bram", True, ddr_bytes=loader.board_ddr_bytes("x3")
        )


@pytest.mark.parametrize("bits", [None, 30, 31, 32])
def test_prebuilt_checks_board_aperture_and_initialized_ddr(
    tmp_path: Path, bits: int | None
) -> None:
    """Even a single initialized DDR word must reach the matching board."""
    app = tmp_path / "pma_fault_test"
    flags = f"-DFROST_DDR_CAPACITY_LOG2_BYTES={bits}" if bits else ""
    write_prebuilt(app, minimal_debug_elf(writable_ddr=True), CFLAGS=flags)

    def validate() -> None:
        loader.validate_prebuilt_app(
            app, 161_132_812, "bram", True, ddr_bytes=loader.board_ddr_bytes("x3")
        )

    if bits != 30:
        with pytest.raises(ValueError, match="DDR capacity"):
            validate()
    else:
        validate()
        (app / "sw_ddr.txt").write_text("")
        with pytest.raises(ValueError, match="sw_ddr.txt is empty"):
            validate()


@pytest.mark.parametrize("app", ["linux_boot", "opensbi_smoke"])
def test_composite_build_reports_no_single_elf(
    app: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The composite recipes have no single application ELF."""
    monkeypatch.setattr(sys, "argv", ["load_software.py", "x3", app, "--build-only"])
    monkeypatch.setattr(loader, "_linux_boot_preflight", lambda: None)
    monkeypatch.setattr(loader, "compile_app_for_board", lambda *a, **kw: True)
    loader.main()
    output = capsys.readouterr().out
    assert "FROST_BUILD_COMPLETE" in output
    assert "FROST_ELF=" not in output


def test_upper_vcu118_ddr_needs_an_image() -> None:
    """The second GiB of VCU118 DDR needs the same checks as the first."""
    elf = minimal_debug_elf(writable_ddr=True, ddr_address=0xC0000000)
    with pytest.raises(ValueError, match="sw_ddr.txt is empty"):
        loader.inspect_debug_elf(
            elf, True, ddr_image_bytes=0, ddr_bytes=loader.board_ddr_bytes("vcu118")
        )


@pytest.mark.parametrize("mask", range(8))
@pytest.mark.parametrize("vlen", [128, 256, 512])
def test_matrix_app_profile_selects_firmware(
    tmp_path: Path, mask: int, vlen: int
) -> None:
    """Check compile defines for tile-only, single-compute and combined images."""
    _write_vector_board_repo(tmp_path, x3_vlen=256, x3_advertise=True)
    settings = {
        "FROST_VECTOR_ZVVM_STATE": "1",
        "FROST_VECTOR_ZVVM_TILE": str(mask & 1),
        "FROST_VECTOR_ZVVM_INT": str((mask >> 1) & 1),
        "FROST_VECTOR_ZVVM_BF16": str((mask >> 2) & 1),
    }
    for app, required in (("vec_tile_lsu_test", 1), ("vec_matrix_test", 6)):
        assert app in loader.valid_apps_for_board("x3")
        assert app in loader.valid_apps_for_board("vcu118", vector=True)
        assert app not in loader.valid_apps_for_board("vcu118")
        if not mask & required:
            with pytest.raises(ValueError, match="requires its Zvvm datapath"):
                loader.vector_app_make_vars(
                    app, "x3", vlen=vlen, environment=settings, project_root=tmp_path
                )
            continue
        flags = loader.vector_app_make_vars(
            app, "x3", vlen=vlen, environment=settings, project_root=tmp_path
        )["EXTRA_CFLAGS"].split()
        assert f"-DVEC_VLEN={vlen}" in flags
        for key, value in settings.items():
            assert (f"-D{key}=1" in flags) == (value == "1")


def test_loader_matrix_profiles(tmp_path: Path) -> None:
    """Keep the effective state and the per-group firmware options synchronized."""
    _write_vector_board_repo(tmp_path, x3_vlen=256, x3_advertise=True)
    zero = {key: "0" for key in loader.MATRIX_SWITCHES}

    def flags(env: dict[str, str], width: int = 256) -> str:
        return loader.vector_app_make_vars(
            "vec_mem_reserved_forms_test",
            "x3",
            vlen=width,
            environment=env,
            project_root=tmp_path,
        )["EXTRA_CFLAGS"]

    assert flags({}) == "-DVEC_VLEN=256" + MATRIX_DEFAULT_FLAGS
    assert flags(zero) == "-DVEC_VLEN=256"
    assert flags({**zero, "FROST_VECTOR_ZVVM_TILE": "1"}) == (
        "-DVEC_VLEN=256 -DFROST_VECTOR_ZVVM_STATE=1 -DFROST_VECTOR_ZVVM_TILE=1"
    )
    assert flags({}) != flags({"FROST_VECTOR_ZVVM_TILE": "0"})
    assert flags({}, 512) == "-DVEC_VLEN=512" + MATRIX_DEFAULT_FLAGS
    assert flags({**zero, "FROST_VECTOR_ZVVM_INT": "1"}, 512) == (
        "-DVEC_VLEN=512 -DFROST_VECTOR_ZVVM_STATE=1 -DFROST_VECTOR_ZVVM_INT=1"
    )
    with pytest.raises(ValueError, match="conflicts"):
        flags({"EXTRA_CFLAGS": "-DFROST_VECTOR_ZVVM_TILE=0"})


def test_board_builds_pass_the_matrix_switches_to_programs_that_read_them(
    tmp_path: Path,
) -> None:
    """A board build gives each such program the switches, as simulation does.

    The loader and the simulation runner both build from zvvm.ZVVM_STATE_APPS. A
    program whose expected values follow the switches but is missing there
    passes in simulation and fails on a board.
    """
    _write_vector_board_repo(tmp_path, x3_vlen=256, x3_advertise=True)
    reading = {
        source.parent.name
        for source in (ROOT / "sw/apps").glob("*/*.[ch]")
        if source.parent.name != "vec_common"
        and any(
            text in source.read_text(encoding="utf-8", errors="replace")
            for text in ("vt_expected_vtype(", "FROST_VECTOR_ZVVM_")
        )
    }
    assert {
        "vec_alloc_fault_test",
        "vec_cfg_recovery_test",
        "vec_csr_order_test",
    } <= reading
    assert reading <= loader.ZVVM_STATE_APPS

    def defines(app: str, environment: dict[str, str]) -> set[str]:
        make_vars = loader.vector_app_make_vars(
            app, "x3", environment=environment, project_root=tmp_path
        )
        flags = make_vars.get("EXTRA_CFLAGS", "").split()
        return {flag for flag in flags if "FROST_VECTOR_ZVVM" in flag}

    off = {key: "0" for key in loader.MATRIX_SWITCHES}
    for app in sorted(reading):
        assert defines(app, {}) == {f"-D{key}=1" for key in loader.MATRIX_SWITCHES}, app
        if app not in loader.MATRIX_TEST_APPS:
            assert defines(app, off) == set(), app

    # A program without a width setting keeps the caller's.
    for app in ("vec_alloc_fault_test", "vec_smoke"):
        make_vars = loader.vector_app_make_vars(
            app,
            "x3",
            environment={"EXTRA_CFLAGS": "-DVEC_VLEN=128"},
            project_root=tmp_path,
        )
        assert "-DVEC_VLEN=128" in make_vars["EXTRA_CFLAGS"].split(), app


@pytest.mark.parametrize("segment", [False, True], ids=["section", "segment"])
@pytest.mark.parametrize("offset", [1, 4], ids=["short-byte", "short-word"])
def test_prebuilt_ddr_extent(tmp_path: Path, segment: bool, offset: int) -> None:
    """A nonempty DDR image must extend through the last initialized byte."""
    address = 0x80000000 + offset
    elf = bytearray(minimal_debug_elf(writable_ddr=not segment, ddr_address=address))
    if segment:
        # PT_LOAD with four bytes in the file, followed by zero-fill memory.
        struct.pack_into("<Q", elf, 32, len(elf))
        struct.pack_into("<HH", elf, 54, 56, 1)
        elf.extend(struct.pack("<IIQQQQQQ", 1, 6, 64, address, address, 4, 4096, 1))
    app = tmp_path / "hello_world"
    write_prebuilt(app, bytes(elf), FPGA_CPU_CLK_FREQ="1")
    with pytest.raises(ValueError, match=f"covers 4 .*at least {offset + 4}"):
        loader.validate_prebuilt_app(app, 1, "bram", True)
    (app / "sw_ddr.txt").write_bytes(b"00000000\r\n12345678")
    result = loader.validate_prebuilt_app(app, 1, "bram", True)
    assert result["startStrategy"] == "attach"


@pytest.mark.parametrize(
    "change, error",
    (
        ({}, None),
        ({"section": 0}, "outside the board DDR window"),
        ({"memory": 8192}, "load segment reaches"),
        ({"load": True}, "load segment reaches"),
        ({"heap": 4}, "heap reaches"),
    ),
    ids=["fits", "data", "zero-fill", "load-address", "heap"],
)
def test_prebuilt_capability_images_end_below_the_tag_table(
    change: dict[str, int], error: str | None
) -> None:
    """Data, zero fill, load addresses and the heap stay below the tag table."""
    usable = loader.ddr_data_bytes(1 << 30)
    end = 0x80000000 + usable
    address = end if "section" in change else end - 4096
    elf = bytearray(
        minimal_debug_elf(
            writable_ddr=True,
            ddr_address=address,
            heap_end=end + change.get("heap", 0),
        )
    )
    # One load segment: four file bytes, the rest zero filled.
    struct.pack_into("<Q", elf, 32, len(elf))
    struct.pack_into("<HH", elf, 54, 56, 1)
    physical = end if change.get("load") else address
    memory = change.get("memory", 4096)
    elf.extend(struct.pack("<IIQQQQQQ", 1, 6, 64, address, physical, 4, memory, 1))
    if error is None:
        loader.inspect_debug_elf(bytes(elf), True, ddr_bytes=usable, tag_table=True)
        return
    with pytest.raises(ValueError, match=error):
        loader.inspect_debug_elf(bytes(elf), True, ddr_bytes=usable, tag_table=True)
    # Without a tag table the whole bank is the program's.
    loader.inspect_debug_elf(bytes(elf), True, ddr_bytes=1 << 30)


def test_prebuilt_capability_zero_fill_is_checked(tmp_path: Path) -> None:
    """validate_prebuilt_app bounds a capability design's images."""
    memory = loader.ddr_data_bytes(1 << 30) + 4
    elf = bytearray(minimal_debug_elf())
    struct.pack_into("<Q", elf, 32, len(elf))
    struct.pack_into("<HH", elf, 54, 56, 1)
    # Four file bytes at the bottom of DDR, zero filled into the table.
    elf.extend(struct.pack("<IIQQQQQQ", 1, 6, 64, 0x80000000, 0x80000000, 4, memory, 1))
    app = tmp_path / "hello_world"
    write_prebuilt(app, bytes(elf), FPGA_CPU_CLK_FREQ="1")
    loader.validate_prebuilt_app(app, 1, "bram", True)
    with pytest.raises(ValueError, match="load segment reaches"):
        loader.validate_prebuilt_app(app, 1, "bram", True, tag_table=True)


@pytest.mark.parametrize("board", ["x3", "vcu118"])
def test_prebuilt_ddr_boundary(board: str) -> None:
    """Place a word at the top of DDR, then move it one byte and one word."""
    capacity = loader.board_ddr_bytes(board)
    last = 0x80000000 + capacity - 4
    loader.inspect_debug_elf(
        minimal_debug_elf(writable_ddr=True, ddr_address=last),
        True,
        ddr_bytes=capacity,
        ddr_image_bytes=capacity,
    )
    for offset in (1, 4):
        with pytest.raises(ValueError, match="outside the board DDR window"):
            loader.inspect_debug_elf(
                minimal_debug_elf(writable_ddr=True, ddr_address=last + offset),
                True,
                ddr_bytes=capacity,
            )


def test_prebuilt_image_limit(tmp_path: Path) -> None:
    """A full low BRAM fits. Reject the first word beyond it."""
    app = tmp_path / "hello_world"
    write_prebuilt(app, minimal_debug_elf(), FPGA_CPU_CLK_FREQ="1")
    image = app / "sw.txt"
    image.write_bytes(b"00000013\n" * 65536)
    loader.validate_prebuilt_app(app, 1, "bram", True)
    with image.open("a") as stream:
        stream.write("00000013\n")
    with pytest.raises(ValueError, match="sw.txt exceeds"):
        loader.validate_prebuilt_app(app, 1, "bram", True)


@pytest.mark.parametrize(
    ("enabled", "purecap"), [(False, False), (True, False), (True, True), (False, True)]
)
def test_program_abi_and_hardware_selection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, enabled: bool, purecap: bool
) -> None:
    """Select the ABI independently and ignore a simulation's tag memory."""
    seen = []

    def make(
        command: list[str], *, env: dict[str, str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        seen.append(env)
        for file in ("sw.txt", "sw.mem"):
            (tmp_path / file).touch()
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(loader.subprocess, "run", make)
    monkeypatch.setenv("FROST_PURECAP", str(int(purecap)))
    monkeypatch.setenv("FROST_RVY_HYBRID", "1")
    monkeypatch.setenv("FROST_RVY_EXTERNAL_TAGS", "1")
    monkeypatch.setenv(
        "FROST_VERILATOR_EXTRA_ARGS", "+define+FROST_RVY_EXTERNAL_TAGS=1"
    )
    if purecap and not enabled:
        with pytest.raises(ValueError, match="requires RVY"):
            loader.compile_app_for_board(
                "hello_world", tmp_path, 100000000, 0, rvy_hybrid=False
            )
        assert not seen
        return
    assert loader.compile_app_for_board(
        "hello_world", tmp_path, 100000000, 0, rvy_hybrid=enabled
    )
    assert len(seen) == 2
    for environment in seen:
        assert environment["FROST_PURECAP"] == str(int(purecap))
        assert environment["FROST_RVY"] == str(int(enabled))
        assert environment.get("FROST_RVY_HYBRID") == ("1" if enabled else None)
        assert "FROST_RVY_EXTERNAL_TAGS" not in environment
        assert "FROST_VERILATOR_EXTRA_ARGS" not in environment


@pytest.mark.parametrize("mode", ["--skip-build", "--build-only"])
def test_legacy_scalar_record_overrides_omitted_defaults(
    vcu118_project: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Even with the hybrid default, an older scalar image means RVY off."""
    root = vcu118_project
    (root / "sw/apps/hello_world").mkdir()
    image = _write_vcu118_image(root / "fpga/build/vcu118/work", 0)
    profile = programmer.read_image_sidecar(image.with_suffix(".bit.json"))
    assert "rvy" not in profile and "rvy_hybrid" not in profile
    loader.Vcu118Target(root, TARGET).record(image, profile)
    monkeypatch.setattr(loader, "DEFAULT_RVY", True)
    monkeypatch.setattr(loader, "PROJECT_ROOT", root)
    monkeypatch.setattr(loader, "_read_build_config", lambda *_: INTEGER_STAMP)
    monkeypatch.setattr(
        loader,
        "compile_app_for_board",
        lambda *a, **k: not k.get("rvy_hybrid") and not k.get("vector"),
    )
    monkeypatch.setattr(loader, "select_target", lambda *a, **k: TARGET)
    monkeypatch.setattr(loader, "run_vivado", lambda cmd: None)
    clocks = []

    def check(_dir: Path, clock: int, *a: Any, **kw: Any) -> dict[str, str]:
        clocks.append(clock)
        assert not kw.get("tag_table")
        return {"buildConfigSha256": "0" * 64}

    monkeypatch.setattr(loader, "validate_prebuilt_app", check)
    for name in ("FROST_CPU_CLK_HZ", "FROST_PURECAP", "FROST_LINUX_RVY_HYBRID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        sys, "argv", ["load", "vcu118", "hello_world", mode, "--target-exact", TARGET]
    )
    loader.main()
    assert clocks == [loader.VCU118_CLK_HZ]
