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

"""Check flash images, boot-stage bounds and programming without hardware."""

import ctypes
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import zlib

import pytest

from test_fpga_managed_flows import ROOT, _write_vcu118_image, load_module

packer = load_module("flash_packer", "fpga/flash/make_flash_image.py")
programmer = load_module("flash_programmer", "fpga/flash/program_flash.py")


TCL_HARNESS = (
    "proc write_cfgmem {args} {puts $args}\n"
    "set script [lindex $argv 4]\nset argv [lrange $argv 0 3]\nset argc 4\nsource $script\n"
)


def memory_tree(directory: Path, name: str, *, vector: bool = False) -> bytes:
    """Supply a real one-bank DTB for the flash image selection tests."""
    isa = "rv64imafdcv_zvl256b" if vector else "rv64imafdc"
    dts = f"""/dts-v1/;
/ {{
    #address-cells = <2>;
    #size-cells = <2>;
    model = "{name}";
    cpus {{
        #address-cells = <1>;
        #size-cells = <0>;
        cpu@0 {{ device_type = "cpu"; reg = <0>; riscv,isa = "{isa}"; }};
    }};
    memory@80000000 {{ device_type = "memory"; reg = <0 0x80000000 0 0x80000000>; }};
}};
"""
    return subprocess.run(
        ["dtc", "-I", "dts", "-O", "dtb"],
        input=dts.encode(),
        capture_output=True,
        check=True,
        cwd=directory,
    ).stdout


def purecap_tree(mem_size: int = 0x7F000000) -> bytes:
    """Compile the committed purecap tree, with a memory node of mem_size."""
    boards = ROOT / "boards/vcu118/dts"
    text = (boards / "frost_vcu118_purecap.dts").read_text()
    assert "0x00000000 0x7f000000>" in text
    return subprocess.run(
        ["dtc", "-I", "dts", "-O", "dtb"],
        input=text.replace("0x00000000 0x7f000000>", f"0x0 0x{mem_size:x}>").encode(),
        capture_output=True,
        check=True,
        cwd=boards,
    ).stdout


def components(directory: Path) -> dict[str, Path]:
    """Create distinct payloads, including a valid memory node."""
    paths = {}
    for index, name in enumerate(("FSBL", "OpenSBI", "DTB", "U-Boot")):
        path = directory / name
        path.write_bytes(bytes([index + 1]) * 101)
        paths[name] = path
    paths["DTB"].write_bytes(memory_tree(directory, "test"))
    return paths


def test_boot_base_agrees_across_the_flash_tools() -> None:
    """The ROM header, the packer and the programmer place the boot partition together."""
    header = (ROOT / "sw/lib/include/flash_boot.h").read_text()
    match = re.search(r"#define FLASH_BOOT_BASE (0x[0-9a-fA-F]+)u", header)
    assert match is not None
    base = int(match.group(1), 16)
    assert base == packer.FLASH_BASE_OFFSET == 0x0400_0000
    assert [p["flash_abs_offset"] for p in packer.PARTITIONS] == [
        base + 0x100000 * i for i in range(4)
    ]
    tcl = (ROOT / "fpga/flash/program_flash.tcl").read_text()
    assert f"set boot_base 0x{base:08x}" in tcl
    assert base >= 0x300_0000 + 0x100_0000  # clears a 51.9 MB bitstream with margin


def test_flash_headers_and_padding(tmp_path: Path) -> None:
    """All payloads have CRC headers, fixed offsets and erased padding."""
    import zlib

    paths = components(tmp_path)
    output = tmp_path / "flash.bin"
    packer.build_flash_image(ROOT, output, paths)
    image = output.read_bytes()
    assert len(image) == 0x400000
    for index, part in enumerate(packer.PARTITIONS):
        payload = paths[part["name"]].read_bytes()
        offset = index * 0x100000
        header = struct.unpack_from("<8I", image, offset)
        assert header == (
            0x54535246,
            1,
            part["load_addr"],
            len(payload),
            zlib.crc32(payload),
            part["entry_addr"],
            0,
            0,
        )
        assert image[offset + 32 : offset + 32 + len(payload)] == payload
        assert set(image[offset + 32 + len(payload) : offset + 0x100000]) == {255}


@pytest.mark.parametrize(
    "malformed", [False, True], ids=["missing-isa", "bad-structure"]
)
def test_flash_rejects_unverifiable_hart(
    tmp_path: Path,
    malformed: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Reject invalid CPU descriptions before packing or programming flash."""
    paths = components(tmp_path)
    boot = tmp_path / "flash.bin"
    packer.build_flash_image(ROOT, boot, paths)
    original = boot.read_bytes()
    path = paths["DTB"]
    if malformed:
        damaged = bytearray(path.read_bytes())
        offset = int.from_bytes(damaged[8:12], "big")
        damaged[offset : offset + 4] = b"\xff" * 4
        path.write_bytes(damaged)
    else:
        subprocess.run(["fdtput", "-d", path, "/cpus/cpu@0", "riscv,isa"], check=True)
    blob = path.read_bytes()
    diagnostic = "unknown FDT token" if malformed else "lacks riscv,isa"
    with pytest.raises(ValueError, match=diagnostic):
        packer.build_flash_image(ROOT, boot, paths)
    assert boot.read_bytes() == original

    raw = bytearray(original)
    part = 0x200000
    struct.pack_into("<II", raw, part + 12, len(blob), zlib.crc32(blob))
    start = part + packer.HEADER_SIZE
    raw[start : start + len(blob)] = blob
    boot.write_bytes(raw)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "program_flash.py",
            "--boot-image",
            str(boot),
            "--boot-only",
            "--output-dir",
            str(tmp_path / "out"),
            "--prepare-only",
        ],
    )
    monkeypatch.setattr(
        programmer.subprocess, "run", lambda *a, **k: pytest.fail("preparation started")
    )
    with pytest.raises(SystemExit) as stopped:
        programmer.main()
    assert stopped.value.code == 2 and diagnostic in capsys.readouterr().err


@pytest.mark.parametrize(
    "name,capacity",
    [("FSBL", 0x13C00), ("OpenSBI", 0xFFFE0), ("DTB", 0x20000), ("U-Boot", 0xFFFE0)],
)
@pytest.mark.parametrize("extra", [-1, 1])
def test_flash_rejects_invalid_sizes(
    tmp_path: Path, name: str, capacity: int, extra: int
) -> None:
    """Empty and overflowing components cannot overwrite an adjacent partition."""
    paths = components(tmp_path)
    paths[name].write_bytes(bytes(0 if extra == -1 else capacity + extra))
    output = tmp_path / "flash.bin"
    output.write_bytes(b"preserve")
    with pytest.raises(ValueError, match=name):
        packer.build_flash_image(ROOT, output, paths)
    assert output.read_bytes() == b"preserve"


def test_boot_header_bounds(tmp_path: Path) -> None:
    """Execute the firmware's validator on overflow, alignment and entry errors."""
    source = tmp_path / "header.c"
    source.write_text(
        '#include "flash_boot.h"\nint check(flash_image_hdr_t *h) { return flash_image_valid(h, 0x4000, 0x13c00); }\n'
    )
    library = tmp_path / "header.so"
    subprocess.run(
        [
            "cc",
            "-shared",
            "-fPIC",
            "-I",
            str(ROOT / "sw/lib/include"),
            str(source),
            "-o",
            str(library),
        ],
        check=True,
    )
    check = ctypes.CDLL(str(library)).check
    valid = [0x54535246, 1, 0x4000, 0x13C00, 0, 0x4000, 0, 0]
    assert check((ctypes.c_uint32 * 8)(*valid)) == 1
    for field, value in [
        (0, 0),
        (1, 2),
        (2, 0x4001),
        (2, 0xFFFFFFFC),
        (3, 0),
        (3, 0x13C01),
        (3, 0xFFFFFFFF),
        (5, 0x4002),
        (5, 0x80000000),
        (6, 1),
        (7, 1),
    ]:
        bad = valid.copy()
        bad[field] = value
        assert check((ctypes.c_uint32 * 8)(*bad)) == 0, (field, value)


def test_flash_prepare_does_not_discover_hardware(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preparation uses argv paths and never acquires a cable."""
    comp_dir = tmp_path / "comps"
    comp_dir.mkdir()
    boot = tmp_path / "boot image.bin"
    packer.build_flash_image(tmp_path, boot, components(comp_dir))
    bit = tmp_path / "fpga image.bit"
    bit.write_bytes(b"bit")
    calls: list[list[str]] = []
    monkeypatch.setattr(
        programmer.subprocess, "run", lambda cmd, **kw: calls.append(cmd)
    )
    monkeypatch.setattr(
        programmer, "select_target", lambda *a, **kw: pytest.fail("hardware access")
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "program_flash.py",
            "--boot-image",
            str(boot),
            "--fpga-image",
            str(bit),
            "--output-dir",
            str(tmp_path / "out"),
            "--prepare-only",
        ],
    )
    programmer.main()
    assert len(calls) == 1 and calls[0][-4:-1] == ["prepare", str(boot), str(bit)]


@pytest.mark.parametrize("boot_only", [False, True])
def test_cfgmem_uses_bitstream_conversion(tmp_path: Path, boot_only: bool) -> None:
    """Tcl passes .bit through loadbit and software through loaddata."""
    boot = tmp_path / "boot image.bin"
    boot.write_bytes(bytes(0x400000))
    bit = tmp_path / "fpga image.bit"
    bit.write_bytes(b"bit")
    harness = tmp_path / "test.tcl"
    harness.write_text(
        "proc write_cfgmem {args} {puts $args}\nset script [lindex $argv 4]\nset argv [lrange $argv 0 3]\nset argc 4\nsource $script\n"
    )
    result = subprocess.run(
        [
            "tclsh",
            str(harness),
            "prepare",
            str(boot),
            "" if boot_only else str(bit),
            str(tmp_path / "out.bin"),
            str(ROOT / "fpga/flash/program_flash.tcl"),
        ],
        text=True,
        capture_output=True,
    )
    # The production script takes four arguments, excluding the harness path.
    assert result.returncode == 0, result.stderr
    assert "-loaddata" in result.stdout
    assert ("-loadbit" in result.stdout) == (not boot_only)


def test_cfgmem_rejects_a_bitstream_that_reaches_the_boot_partition(
    tmp_path: Path,
) -> None:
    """A configuration image larger than the space below the boot partition is refused."""
    boot = tmp_path / "boot.bin"
    boot.write_bytes(bytes(0x400000))
    bit = tmp_path / "big.bit"
    with bit.open("wb") as handle:
        handle.truncate(0x0400_0001)
    harness = tmp_path / "test.tcl"
    harness.write_text(TCL_HARNESS)
    result = subprocess.run(
        [
            "tclsh",
            str(harness),
            "prepare",
            str(boot),
            str(bit),
            str(tmp_path / "o.bin"),
            str(ROOT / "fpga/flash/program_flash.tcl"),
        ],
        text=True,
        capture_output=True,
    )
    assert result.returncode != 0
    assert "exceeds the space below the boot partition" in result.stderr + result.stdout


@pytest.mark.parametrize(
    "part,failure", [("xcvu9p", False), ("xcvu9p", True), ("xcux35", False)]
)
def test_flash_program_cleanup(tmp_path: Path, part: str, failure: bool) -> None:
    """The flash transaction rejects other devices and closes failed sessions."""
    cfg = tmp_path / "config.bin"
    cfg.write_bytes(b"cfg")
    cfg.with_suffix(".prm").write_text("prm")
    harness = tmp_path / "hardware.tcl"
    harness.write_text(r"""
set script [lindex $argv 0]
set part [lindex $argv 1]
set failure [lindex $argv 2]
set argv [lrange $argv 3 end]
set argc [llength $argv]
proc open_hw_manager {} {}
proc connect_hw_server {args} {puts "CONNECT:$args"}
proc get_hw_targets {} {return cable1}
proc current_hw_target {target} {puts "TARGET:$target"}
proc open_hw_target {} {}
proc get_hw_devices {} {return device0}
proc get_property {name object} {
    if {$name eq "PART"} {return $::part}
    return config0
}
proc get_cfgmem_parts {name} {return $name}
proc create_hw_cfgmem {args} {puts CREATE_CFG}
proc set_property {args} {}
proc create_hw_bitstream {args} {}
proc program_hw_devices {args} {}
proc refresh_hw_device {args} {}
proc program_hw_cfgmem {args} {
    puts PROGRAM_FLASH
    if {$::failure} {error "injected flash failure"}
}
proc close_hw_target {} {puts CLOSE_TARGET}
proc disconnect_hw_server {} {puts DISCONNECT_SERVER}
proc close_hw_manager {} {puts CLOSE_MANAGER}
source $script
""")
    result = subprocess.run(
        [
            "tclsh",
            str(harness),
            str(ROOT / "fpga/flash/program_flash.tcl"),
            part,
            str(int(failure)),
            "program",
            str(cfg),
            "cable1",
            "localhost:3219",
        ],
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == int(failure or part != "xcvu9p"), result.stderr
    assert result.stdout.endswith("CLOSE_TARGET\nDISCONNECT_SERVER\nCLOSE_MANAGER\n")
    assert ("PROGRAM_FLASH" in result.stdout) == (part == "xcvu9p")
    assert "TARGET:cable1" in result.stdout


def test_flash_listing_needs_no_images(monkeypatch: pytest.MonkeyPatch) -> None:
    """Listing cables never prepares configuration data or requires image files."""
    calls = []
    monkeypatch.setattr(sys, "argv", ["program_flash.py", "--list-targets"])
    monkeypatch.setattr(programmer, "select_target", lambda *a, **kw: calls.append(kw))
    monkeypatch.setattr(
        programmer.subprocess, "run", lambda *a, **kw: pytest.fail("Vivado preparation")
    )
    programmer.main()
    assert len(calls) == 1 and calls[0]["list_only"] is True


def test_flash_packer_vector_selects_vector_dtb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--vector picks boards/vcu118/frost_vector.dtb unless --dtb overrides it."""
    fake_repo = tmp_path / "repo"
    scalar_dtb = memory_tree(tmp_path, "SCLR")
    vector_dtb = memory_tree(tmp_path, "VECT", vector=True)
    custom_dtb = memory_tree(tmp_path, "CUST", vector=True)
    for part in packer.PARTITIONS:
        target = fake_repo / str(part["default_file"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(scalar_dtb if part["name"] == "DTB" else b"X" * 64)
    vec_target = fake_repo / packer.VECTOR_DTB_FILES[256]
    vec_target.parent.mkdir(parents=True, exist_ok=True)
    vec_target.write_bytes(vector_dtb)
    custom_path = tmp_path / "custom.dtb"
    custom_path.write_bytes(custom_dtb)

    out_default = tmp_path / "default.bin"
    out_vector = tmp_path / "vector.bin"
    out_override = tmp_path / "override.bin"
    packer.build_flash_image(fake_repo, out_default)
    packer.build_flash_image(fake_repo, out_vector, vector=True)
    packer.build_flash_image(fake_repo, out_override, {"DTB": custom_path}, vector=True)

    dtb_off = 0x200000 + packer.HEADER_SIZE
    assert out_default.read_bytes()[dtb_off : dtb_off + len(scalar_dtb)] == scalar_dtb
    assert out_vector.read_bytes()[dtb_off : dtb_off + len(vector_dtb)] == vector_dtb
    assert out_override.read_bytes()[dtb_off : dtb_off + len(custom_dtb)] == custom_dtb

    captured: list[tuple[dict[str, Path], bool, int | None, bool | None, bool]] = []

    def capture(
        _root: Path,
        _out: Path,
        comps: dict[str, Path],
        *,
        vector: bool,
        vlen: int | None,
        zvvm: bool | None,
        rvy_hybrid: bool,
    ) -> None:
        captured.append((comps, vector, vlen, zvvm, rvy_hybrid))

    monkeypatch.setattr(packer, "build_flash_image", capture)
    argv = ["make_flash_image.py", "-o", str(tmp_path / "cli.bin"), "--vector"]
    for extra in (
        [],
        ["--zvvm"],
        ["--no-rvy-hybrid"],
        ["--no-rvy-hybrid", "--zvvm"],
        ["--no-rvy-hybrid", "--vlen", "128", "--no-zvvm"],
    ):
        monkeypatch.setattr(sys, "argv", [*argv, *extra])
        packer.main()
    monkeypatch.setattr(sys, "argv", argv[:-1])
    packer.main()
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--no-rvy-hybrid"])
    packer.main()
    assert captured == [
        ({}, True, None, None, True),
        ({}, True, None, True, True),
        ({}, True, None, None, False),
        ({}, True, None, True, False),
        ({}, True, 128, False, False),
        ({}, True, None, None, True),
        ({}, False, None, None, False),
    ]


def test_vector_dtb_rebuilds_for_isa_switches(tmp_path: Path) -> None:
    """Rebuild the same device tree when a hardware ISA switch changes."""
    meta = load_module("vcu118_meta_dtb_rebuild_test", "fpga/common/vcu118_metadata.py")
    dtb = tmp_path / "frost_vector_v512.dtb"
    command = [
        "make",
        "-C",
        str(ROOT / "sw/uboot"),
        "dtb",
        "RVY_HYBRID=0",
        "VECTOR=1",
        "VLEN=512",
        f"VCU118_DTB={dtb}",
    ]
    dot_extensions = {"zvdot4a8i", "zvqdotq"}
    for setting in (1, 0):
        subprocess.run(
            [*command, f"FROST_VECTOR_DOT4={setting}"],
            check=True,
            capture_output=True,
            timeout=15,
        )
        properties = meta.verify_dtb_vector_properties(
            dtb.read_bytes(), expected_vector=True, expected_vlen=512, source=str(dtb)
        )
        expected = dot_extensions if setting else set()
        for extensions in properties.values():
            advertised = dot_extensions & extensions
            assert advertised == expected, f"FROST_VECTOR_DOT4={setting}"


def test_flash_vlen_selection_and_mismatch_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Pack matching firmware at every width and reject conflicting metadata."""
    meta = load_module("vcu118_meta_flash_test", "fpga/common/vcu118_metadata.py")
    repo = tmp_path / "repo"
    for part in packer.PARTITIONS:
        target = repo / str(part["default_file"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"X" * 64)
    boots: dict[int, Path] = {}
    images: dict[int, Path] = {}
    dtbs: dict[int, Path] = {}
    for vlen in (0, 128, 256, 512):
        flags = ["VECTOR=1", f"VLEN={vlen}"] if vlen else ["VECTOR=0"]
        dtb = (
            repo / packer.VECTOR_DTB_FILES[vlen]
            if vlen
            else repo / "boards/vcu118/frost.dtb"
        )
        subprocess.run(
            [
                "make",
                "-B",
                "-C",
                str(ROOT / "sw/uboot"),
                "dtb",
                "RVY_HYBRID=0",
                *flags,
                f"VCU118_DTB={dtb}",
            ],
            check=True,
            capture_output=True,
            timeout=15,
        )
        dtbs[vlen] = dtb
        payload = dtb.read_bytes()
        properties = meta.verify_dtb_vector_properties(
            payload, expected_vector=bool(vlen), expected_vlen=vlen, source=str(dtb)
        )
        assert properties["riscv,isa"] == properties["riscv,isa-extensions"]
        assert ("v" in properties["riscv,isa"]) == bool(vlen)
        assert ("", "soc@0", "spi@40023000", "flash@0") in meta.fdt_nodes(payload)
        bf16 = {"zfbfmin", "zvfbfmin", "zvfbfwma"}
        assert bf16 & properties["riscv,isa"] == (bf16 if vlen else {"zfbfmin"})
        boot = boots[vlen] = tmp_path / f"flash_{vlen}.bin"
        packer.build_flash_image(repo, boot, vector=bool(vlen), vlen=vlen or None)
        assert meta.extract_dtb_from_flash_image(boot) == payload

        images[vlen] = _write_vcu118_image(tmp_path / f"config_{vlen}", vlen)

    # A supplied DTB must also match the requested width.
    with pytest.raises(ValueError, match="expected VLEN 512"):
        packer.build_flash_image(
            repo, tmp_path / "wrong.bin", {"DTB": dtbs[128]}, vector=True, vlen=512
        )
    with pytest.raises(ValueError, match="expected VLEN 256"):
        packer.build_flash_image(
            repo, tmp_path / "default_wrong.bin", {"DTB": dtbs[128]}, vector=True
        )

    calls: list[list[str]] = []
    monkeypatch.setattr(
        programmer.subprocess, "run", lambda cmd, **k: calls.append(cmd)
    )
    monkeypatch.setattr(
        programmer, "select_target", lambda *a, **k: pytest.fail("cable touched")
    )

    def prepare(boot: Path, *args: str, error: str | None = None) -> None:
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "program_flash.py",
                "--boot-image",
                str(boot),
                "--output-dir",
                str(tmp_path / "out"),
                "--prepare-only",
                *args,
            ],
        )
        calls.clear()
        if error is None:
            programmer.main()
            assert len(calls) == 1 and calls[0][-4] == "prepare"
        else:
            with pytest.raises(SystemExit) as stopped:
                programmer.main()
            assert stopped.value.code == 2 and error in capsys.readouterr().err
            assert not calls

    for vlen, boot in boots.items():
        expected = ["--vlen", str(vlen)] if vlen else []
        prepare(boot, "--fpga-image", str(images[vlen]))
        prepare(boot, "--fpga-image", str(images[vlen]), *expected)
        prepare(boot, "--boot-only", *expected)
        other = 256 if vlen != 256 else 512
        mismatch = f"expected VLEN {vlen}" if vlen else "scalar target"
        prepare(boots[other], "--fpga-image", str(images[vlen]), error=mismatch)
        prepare(
            boot,
            "--fpga-image",
            str(images[vlen]),
            "--vlen",
            str(other),
            error="conflicts with configuration metadata",
        )
        if vlen:
            prepare(boot, "--boot-only", "--vlen", str(other), error="expected VLEN")
            if vlen == 256:
                prepare(boot, "--boot-only")
            else:
                prepare(boot, "--boot-only", error="expected VLEN 256")
    prepare(boots[0], "--fpga-image", str(images[256]), error="requires 'v'")

    unrecorded = tmp_path / "unrecorded.bit"
    unrecorded.write_bytes(b"configuration without a record")
    for vlen in (0, 256):
        prepare(boots[vlen], "--fpga-image", str(unrecorded))
    explicit_width = ("--fpga-image", str(unrecorded), "--vlen", "256")
    prepare(boots[256], *explicit_width)
    prepare(boots[0], *explicit_width, error="requires 'v'")
    for vlen in (128, 512):
        prepare(boots[vlen], "--fpga-image", str(unrecorded), error="expected VLEN 256")
        prepare(
            boots[vlen],
            "--fpga-image",
            str(unrecorded),
            "--vlen",
            str(vlen),
            error="configuration metadata is required",
        )
    images[512].write_bytes(b"wrong configuration")
    prepare(
        boots[512],
        "--fpga-image",
        str(images[512]),
        error="does not match its metadata",
    )

    for offset, replacement in ((0x200000, b"NOPE"), (0x200004, struct.pack("<I", 99))):
        bad_boot = tmp_path / "bad.bin"
        raw = bytearray(boots[256].read_bytes())
        raw[offset : offset + len(replacement)] = replacement
        bad_boot.write_bytes(raw)
        for arguments in (
            ("--boot-only",),
            ("--fpga-image", str(images[256])),
            ("--fpga-image", str(unrecorded)),
        ):
            prepare(bad_boot, *arguments, error="invalid FRST header")
            prepare(bad_boot, *arguments, "--vlen", "256", error="invalid FRST header")


def test_flash_cli_rejects_invalid_width_options(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Require a supported width and a vector profile for explicit lengths."""
    command = ["make", "-n", "-B", "-C", str(ROOT / "sw/uboot"), "dtb", "RVY_HYBRID=0"]
    for options, diagnostic in (
        (["VECTOR=1", "VLEN=64"], "VLEN must be 128, 256 or 512"),
        (["VECTOR=0", "VLEN=128"], "VLEN requires VECTOR=1"),
    ):
        result = subprocess.run(
            [*command, *options], capture_output=True, text=True, timeout=15
        )
        assert result.returncode != 0 and diagnostic in result.stderr
    ambient = subprocess.run(
        [*command, "VECTOR=0"],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
        env={**os.environ, "VLEN": "512"},
    )
    assert "frost.dtb" in ambient.stdout

    for options, diagnostic in (
        (["--no-vector", "--vlen", "256"], "--vlen requires --vector"),
        (["--vector", "--vlen", "64"], "invalid choice"),
    ):
        monkeypatch.setattr(
            sys,
            "argv",
            ["make_flash_image.py", "--output", str(tmp_path / "bad.bin"), *options],
        )
        with pytest.raises(SystemExit) as stopped:
            packer.main()
        assert stopped.value.code == 2 and diagnostic in capsys.readouterr().err


def test_vcu118_metadata_rejects_nul_separated_and_malformed_riscv_isa(
    tmp_path: Path,
) -> None:
    """fdt_cpu_isa_info rejects NUL-separated, empty, unterminated, or spaced ISA props."""
    meta_mod = load_module("vcu118_meta_isa_test", "fpga/common/vcu118_metadata.py")

    def build_dtb(isa_raw: bytes | None, ext_raw: bytes | None = None) -> bytes:
        def pad4(data: bytes) -> bytes:
            rem = len(data) & 3
            return data if rem == 0 else data + b"\x00" * (4 - rem)

        strings = b"device_type\0reg\0riscv,isa\0riscv,isa-extensions\0"
        off_type = 0
        off_reg = strings.index(b"reg\0")
        off_isa = strings.index(b"riscv,isa\0")
        off_ext = strings.index(b"riscv,isa-extensions\0")
        parts = [
            struct.pack(">I", 1),
            pad4(b"\0"),
            struct.pack(">I", 1),
            pad4(b"cpus\0"),
            struct.pack(">I", 1),
            pad4(b"cpu@0\0"),
            struct.pack(">3I", 3, 4, off_type),
            b"cpu\0",
            struct.pack(">4I", 3, 4, off_reg, 0),
        ]
        if isa_raw is not None:
            parts.extend([struct.pack(">3I", 3, len(isa_raw), off_isa), pad4(isa_raw)])
        if ext_raw is not None:
            parts.extend([struct.pack(">3I", 3, len(ext_raw), off_ext), pad4(ext_raw)])
        parts.extend(
            [
                struct.pack(">I", 2),
                struct.pack(">I", 2),
                struct.pack(">I", 2),
                struct.pack(">I", 9),
            ]
        )
        struct_block = b"".join(parts)
        rsvmap = b"\0" * 16
        off_struct = 40 + len(rsvmap)
        off_strings = off_struct + len(struct_block)
        totalsize = off_strings + len(strings)
        header = struct.pack(
            ">10I",
            0xD00DFEED,
            totalsize,
            off_struct,
            off_strings,
            40,
            17,
            16,
            0,
            len(strings),
            len(struct_block),
        )
        return header + rsvmap + struct_block + strings

    # Valid single-string riscv,isa and string-list riscv,isa-extensions still parse.
    valid = build_dtb(b"rv64imafdcv_zvl256b\0", b"i\0m\0a\0f\0d\0c\0v\0zvl256b\0")
    info = meta_mod.fdt_cpu_isa_info(valid)
    assert info["has_cpu_isa"] is True
    assert "v" in info["isa_tokens"] and "zvl256b" in info["isa_tokens"]
    assert info["ext_tokens"] == ["i", "m", "a", "f", "d", "c", "v", "zvl256b"]

    # Embedded NUL (multi-string riscv,isa), empty bytes, missing NUL, whitespace, non-ASCII.
    for bad_isa, pattern in (
        (b"rv64imafdcv_zvl256b_zvqdotq\0extra\0", "riscv,isa must be a single"),
        (b"rv64imafdcv_zvl256b\0\0", "riscv,isa must be a single"),
        (b"\0", "riscv,isa must be a single"),
        (b"", "riscv,isa must be a non-empty NUL-terminated string"),
        (b"rv64imafdc", "riscv,isa must be a non-empty NUL-terminated string"),
        (b" rv64imafdc\0", "riscv,isa must not contain whitespace"),
        (b"rv64imafdc extra\0", "riscv,isa must not contain whitespace"),
        (b"rv64imafdc\xff\0", "riscv,isa must be ASCII"),
    ):
        blob = build_dtb(bad_isa)
        with pytest.raises(ValueError, match=pattern):
            meta_mod.fdt_cpu_isa_info(blob)
        with pytest.raises(ValueError, match=pattern):
            meta_mod.verify_dtb_vector_config(
                blob, expected_vector=True, expected_vlen=256, source="synthetic"
            )

    # Malformed riscv,isa-extensions string lists fail closed too.
    for bad_ext, pattern in (
        (b"", "riscv,isa-extensions must be a non-empty NUL-terminated string list"),
        (
            b"i\0v",
            "riscv,isa-extensions must be a non-empty NUL-terminated string list",
        ),
        (b"\0", "riscv,isa-extensions contains an empty string entry"),
        (b"i\0\0v\0", "riscv,isa-extensions contains an empty string entry"),
        (b"i\0 v\0", "riscv,isa-extensions must not contain whitespace"),
        (b"i\0\xff\0", "riscv,isa-extensions must be ASCII"),
    ):
        blob = build_dtb(b"rv64imafdcv_zvl256b\0", bad_ext)
        with pytest.raises(ValueError, match=pattern):
            meta_mod.fdt_cpu_isa_info(blob)

    # Also verify dtc-compiled multi-string riscv,isa is rejected.
    dts = tmp_path / "multi_isa.dts"
    dtb_path = tmp_path / "multi_isa.dtb"
    dts.write_text(
        "/dts-v1/;\n/ {\n"
        "    cpus {\n"
        "        #address-cells = <1>;\n"
        "        #size-cells = <0>;\n"
        '        cpu@0 { device_type = "cpu"; reg = <0>; '
        'riscv,isa = "rv64imafdcv_zvl256b_zvqdotq", "extra"; };\n'
        "    };\n"
        "};\n"
    )
    subprocess.run(
        ["dtc", "-I", "dts", "-O", "dtb", "-o", str(dtb_path), str(dts)], check=True
    )
    with pytest.raises(ValueError, match="riscv,isa must be a single"):
        meta_mod.fdt_cpu_isa_info(dtb_path.read_bytes())


def _boot_stage(tmp_path: Path, stage: str, hz: int) -> Path:
    """Build a small entry point for the chip selects and FSBL probe loops."""
    firmware = ROOT / "sw/apps" / stage / f"{stage}.c"
    source = tmp_path / f"{stage}.c"
    # Map the controller as RAM and supply both ready bits. Keep the code,
    # stack and host exit word below the controller and outside the DDR bank.
    source.write_text(f"""
#define main stage_main
#include "{firmware}"
#undef main
void uart_puts(const char *s) {{}}
void uart_printf(const char *fmt, ...) {{}}
int main(void) {{
    spi_cs_select();
    spi_cs_deselect();
    BOOT_SYS_STATUS_REG = SYS_STATUS_DDR_CAL | SYS_STATUS_DDR_SCRUB;
    {"dram_init_and_verify();" if stage == "fsbl" else ""}
    return 0;
}}
""")
    elf = tmp_path / f"{stage}.elf"
    subprocess.run(
        [
            "riscv64-linux-gcc",
            "-O2",
            "-march=rv64gc_zicbom",
            "-ffreestanding",
            "-fno-stack-protector",
            "-mabi=lp64d",
            "-mcmodel=medany",
            "-nostdlib",
            "-static",
            "-no-pie",
            "-Wl,--no-relax,--build-id=none,-Ttext=0x20000000",
            f"-DFPGA_CPU_CLK_FREQ={hz}",
            "-I",
            ROOT / "sw/lib/include",
            ROOT / "sw/apps/strings_test/memcpy_host_start.S",
            source,
            "-o",
            elf,
        ],
        check=True,
        timeout=30,
    )
    return elf


def _boot_stores(elf: Path, base: int, size: int) -> list[tuple[int, int]]:
    """Trace stores from a boot stage or the U-Boot stand-in."""
    # Stop in the first clear. Logging the entire scrub would record hundreds
    # of thousands of stores that the full system simulation already checks.
    trace = elf.with_suffix(".log")
    with trace.open("w") as log:
        subprocess.run(
            [
                "spike",
                "--isa=rv64gc_zicbom",
                f"-m0x1fff0000:0x200000,0x40023000:0x1000,0x4002f000:0x1000,{base:#x}:{size:#x}",
                "--instructions=8192",
                "--log-commits",
                elf,
            ],
            stdin=subprocess.DEVNULL,
            stderr=log,
            check=True,
            timeout=15,
        )
    stores = []
    for address, value in re.findall(
        r" mem (0x[0-9a-f]+) 0x([0-9a-f]+)$", trace.read_text(), re.M
    ):
        addr = int(address, 16)
        # Spike prints one pair of digits per byte written. A narrow zero
        # store would leave half of the tagged doubleword in memory.
        if addr >= base:
            assert len(value) == (16 if elf.stem == "fsbl" else 8), (address, value)
        stores.append((addr, int(value, 16)))
    return stores


def test_boot_chain_parameters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the optional system bench in step with the ROM, FSBL and DDR model."""
    monkeypatch.syspath_prepend(str(ROOT / "verif"))
    from cocotb_tests import vcu118_flash as flash
    from test_run_cocotb import TEST_REGISTRY

    clocks = []
    for stage in ("bootrom", "fsbl"):
        stamp = tmp_path / f"{stage}.config"
        subprocess.run(
            ["make", "-s", "MEM_CONFIG=bram", f"BUILD_CONFIG_FILE={stamp}", stamp],
            cwd=ROOT / "sw/apps" / stage,
            check=True,
            timeout=30,
        )
        clocks.append(flash.build_clock(stamp))

    params = flash.boot_parameters(*clocks)
    bootrom_keys = sorted(
        key for key, cfg in TEST_REGISTRY.items() if cfg.app_name == "bootrom"
    )
    assert {"flash_boot_fsbl", "vcu118_boot_chain", "vcu118_boot_checks"} <= set(
        bootrom_keys
    )
    for key in bootrom_keys:
        args = TEST_REGISTRY[key].verilator_extra_args
        (bits,) = [
            int(arg.split("=")[1])
            for arg in args
            if arg.startswith("-DFROST_DDR_CAPACITY_LOG2_BYTES=")
        ]
        assert params.size == 1 << bits, key
        assert "-DFROST_WIDE_DDR_TEST" in args, key
    for key in ("vcu118_boot_sram", "vcu118_boot_sram_async"):
        assert (
            f"-GCLK_FREQ_HZ={flash.SCALAR}" in TEST_REGISTRY[key].verilator_extra_args
        )

    # Check both trees and the OpenSBI link and jump addresses even when
    # the manual simulation jobs are disabled.
    for vector in (False, True):
        flash.board_dtb(tmp_path / "vcu118.dtb", params, vector=vector)
    opensbi = load_module("opensbi_layout", "linux/opensbi_build.py")
    assert flash.OPENSBI == opensbi.FW_TEXT_START
    assert flash.UBOOT == flash.OPENSBI + opensbi.FW_JUMP_OFFSET
    size = params.size
    assert params.marker + params.block == flash.OPENSBI + size
    assert all(addr != params.marker for addr, _ in params.probes)
    assert all(
        not start <= params.marker < start + length for start, length in params.scrub
    )

    for stage, hz in zip(("bootrom", "fsbl"), clocks, strict=True):
        stores = _boot_stores(_boot_stage(tmp_path, stage, hz), flash.OPENSBI, size)
        selected, released = [data for addr, data in stores if addr == 0x40023000]
        assert released == selected | 1
        assert selected & 0xFF == 0 and 2 * (selected >> 8) == params.sck_clocks
        if stage == "fsbl":
            # Demand the first two clear stores as well. The first alone
            # looks just like a zero restore of the base probe.
            writes = [(addr, data) for addr, data in stores if addr >= flash.OPENSBI]
            assert writes[: len(params.probes) + 2] == [
                *params.probes,
                (flash.OPENSBI, 0),
                (flash.OPENSBI + 8, 0),
            ]

    binary = flash._link(
        tmp_path,
        "uboot",
        flash.UBOOT,
        MARKER=params.marker,
        KEEP=flash.KEEP,
        POISON=flash.POISON,
    )
    stores = _boot_stores(binary.with_suffix(".elf"), flash.OPENSBI, size)
    assert [(addr, data) for addr, data in stores if addr >= flash.OPENSBI] == [
        (params.marker, flash.KEEP),
        (flash.OPENSBI, flash.POISON),
    ]


def test_dtb_reselects_matrix_groups(tmp_path: Path) -> None:
    """A change in hardware or publication settings must rebuild both ISA properties."""
    dtb = tmp_path / "tree.dtb"
    options = [
        "make",
        "-C",
        str(ROOT / "sw/uboot"),
        "dtb",
        "RVY_HYBRID=0",
        f"VCU118_DTB={dtb}",
        f"BUILD_DIR={tmp_path / 'build'}",
    ]
    clean = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("FROST_VECTOR_ZVVM_")
        and k not in {"FROST_LINUX_ZVVM", "VLEN", "MAKEFLAGS", "MAKEOVERRIDES"}
    }
    names = {
        "zvvmtls",
        "zvvmttls",
        "zvvi16i32mm",
        "zvvi8i32mm",
        "zvvi4i32mm",
        "zvvbf16fp32mm",
    }

    def check(expected: set[str], *settings: str, vector: int = 1) -> None:
        subprocess.run(
            [*options, f"VECTOR={vector}", *settings],
            check=True,
            timeout=30,
            env=clean,
        )
        for prop, sep in (("riscv,isa", "_"), ("riscv,isa-extensions", " ")):
            data = subprocess.check_output(
                ["fdtget", "-t", "s", str(dtb), "/cpus/cpu@0", prop],
                text=True,
                timeout=10,
            )
            assert names.intersection(data.strip().split(sep)) == expected

    check(names)
    check(names, "VLEN=128")
    check(names, "VLEN=512")
    check(set(), "VLEN=512", "FROST_LINUX_ZVVM=0")
    check(set(), "VLEN=128", "FROST_LINUX_ZVVM=0")
    check(set(), "FROST_LINUX_ZVVM=0")
    check(
        {"zvvmtls", "zvvmttls"}, "FROST_VECTOR_ZVVM_INT=0", "FROST_VECTOR_ZVVM_BF16=0"
    )
    check(names)
    check(set(), vector=0)


def test_matrix_profile_in_image_metadata() -> None:
    """Use a complete hardware selection and reject partial or impossible profiles."""
    from fpga.common.zvvm import SWITCHES, recorded_switches

    metadata: dict[str, object] = {"vlen": 128, "vector": True}
    assert recorded_switches(metadata) == {}
    bits = dict.fromkeys(SWITCHES, 0)
    metadata["fp_switches"] = bits
    bits["FROST_VECTOR_ZVVM_BF16"] = 1
    assert recorded_switches(metadata) == {k: str(v) for k, v in bits.items()}
    assert recorded_switches({**metadata, "vlen": 512}) == recorded_switches(metadata)
    with pytest.raises(ValueError, match="VLEN"):
        recorded_switches({**metadata, "vlen": 1024})
    with pytest.raises(ValueError, match="VECTOR"):
        recorded_switches({**metadata, "vector": False})
    del bits["FROST_VECTOR_ZVVM_STATE"]
    with pytest.raises(ValueError, match="four integer"):
        recorded_switches(metadata)


@pytest.mark.parametrize(
    "options, variant, clock, output",
    (
        ([], "hybrid-linux-vector", 125_000_000, "frost_hybrid_vector.dtb"),
        (["VECTOR=0"], "hybrid-linux", 100_000_000, "frost_hybrid.dtb"),
        (
            ["FPGA_CPU_CLK_FREQ=150000000"],
            "hybrid-linux-vector",
            150_000_000,
            "frost_hybrid_vector.dtb",
        ),
    ),
)
def test_default_firmware_is_for_the_hybrid_design(
    options: list[str], variant: str, clock: int, output: str
) -> None:
    """The flash firmware's tree is the default bitstream's, at its clock."""
    environment = {
        name: value
        for name, value in os.environ.items()
        if name not in ("FPGA_CPU_CLK_FREQ", "FROST_CPU_CLK_HZ", "VLEN")
    }
    command = ["make", "-B", "-n", "-C", str(ROOT / "sw/uboot"), "dtb", *options]
    dry = subprocess.run(
        command, capture_output=True, text=True, timeout=15, env=environment
    )
    assert dry.returncode == 0, dry.stderr
    assert f"--variant {variant}" in dry.stdout
    assert f"--cpu-clock-hz {clock}" in dry.stdout
    assert output in dry.stdout


@pytest.mark.parametrize("vlen", (128, 256, 512))
def test_flash_image_takes_the_hybrid_vector_tree_of_the_vlen(
    tmp_path: Path, vlen: int
) -> None:
    """A hybrid vector image packs sw/uboot's tree for its vector length."""
    name = "frost_hybrid_vector" + (f"_v{vlen}" if vlen != 256 else "") + ".dtb"
    assert packer.HYBRID_VECTOR_DTB_FILES[vlen] == f"boards/vcu118/{name}"
    fake_repo = tmp_path / "repo"
    for part in packer.PARTITIONS:
        target = fake_repo / str(part["default_file"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"X" * 64)
    boot_image = load_module(
        "frost_boot_image_flash_hybrid_vlen_test",
        "linux/buildroot-external/board/frost/frost_boot_image.py",
    )
    dts = boot_image.gen_dts(
        clk_hz=125_000_000,
        initrd_range=None,
        bootargs="",
        model="flash",
        mem_size=boot_image.RVY_MEM_LIMITS["vcu118"],
        board="vcu118",
        vector=True,
        vlen=vlen,
        rvy_hybrid=True,
    )
    tree = boot_image.compile_dtb(dts, tmp_path, "dtc")
    (fake_repo / packer.HYBRID_VECTOR_DTB_FILES[vlen]).write_bytes(tree)
    out = tmp_path / "flash.bin"
    packer.build_flash_image(fake_repo, out, vector=True, vlen=vlen, rvy_hybrid=True)
    meta = load_module("vcu118_meta_hybrid_vlen_test", "fpga/common/vcu118_metadata.py")
    assert meta.extract_dtb_from_flash_image(out) == tree
    programmer._check_flash_boot_vlen(
        out, expected_vector=True, expected_vlen=vlen, expected_rvy_hybrid=True
    )


def test_flash_tools_check_the_rvy_design(tmp_path: Path) -> None:
    """A flash image needs the device tree of the design it is packed for."""
    fake_repo = tmp_path / "repo"
    for part in packer.PARTITIONS:
        target = fake_repo / str(part["default_file"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"X" * 64)
    boot_image = load_module(
        "frost_boot_image_flash_rvy_test",
        "linux/buildroot-external/board/frost/frost_boot_image.py",
    )
    for hybrid, name in (
        (True, packer.HYBRID_VECTOR_DTB_FILE),
        (False, packer.VECTOR_DTB_FILE),
    ):
        dts = boot_image.gen_dts(
            clk_hz=162_500_000,
            initrd_range=None,
            bootargs="",
            model="flash",
            mem_size=boot_image.RVY_MEM_LIMITS["vcu118"],
            board="vcu118",
            vector=True,
            rvy_hybrid=hybrid,
        )
        work = tmp_path / f"tree-{int(hybrid)}"
        work.mkdir()
        (fake_repo / name).write_bytes(boot_image.compile_dtb(dts, work, "dtc"))
    for hybrid in (True, False):
        out = tmp_path / f"flash-{int(hybrid)}.bin"
        packer.build_flash_image(fake_repo, out, vector=True, rvy_hybrid=hybrid)
        programmer._check_flash_boot_vlen(out, expected_rvy_hybrid=hybrid)
        with pytest.raises(ValueError, match="DTB extensions are not those of"):
            programmer._check_flash_boot_vlen(out, expected_rvy_hybrid=not hybrid)
    wrong = {"DTB": fake_repo / packer.VECTOR_DTB_FILE}
    with pytest.raises(ValueError, match="not those of the RVY hybrid design"):
        packer.build_flash_image(
            fake_repo, tmp_path / "bad.bin", wrong, vector=True, rvy_hybrid=True
        )
    # A capability-only design takes its own tree, not a tree without RVY.
    plain = tmp_path / "flash-0.bin"
    with pytest.raises(ValueError, match="not those of the purecap-only RVY design"):
        programmer._check_flash_boot_vlen(
            plain, expected_rvy_hybrid=False, expected_rvy=True
        )
    (tmp_path / "purecap.dtb").write_bytes(purecap_tree())
    out = tmp_path / "flash-purecap.bin"
    packer.build_flash_image(
        fake_repo, out, {"DTB": tmp_path / "purecap.dtb"}, rvy_hybrid=False
    )
    programmer._check_flash_boot_vlen(
        out, expected_vector=False, expected_rvy_hybrid=False, expected_rvy=True
    )


@pytest.mark.parametrize("hybrid", (True, False), ids=("hybrid", "purecap"))
def test_flash_tools_refuse_memory_in_the_tag_table(
    tmp_path: Path, hybrid: bool
) -> None:
    """A capability design's tree must end its memory below the tag table."""
    boot_image = load_module(
        "frost_boot_image_flash_memory_test",
        "linux/buildroot-external/board/frost/frost_boot_image.py",
    )
    paths = components(tmp_path)
    sizes = {"good": boot_image.RVY_MEM_LIMITS["vcu118"], "whole": 2 << 30}
    trees = {}
    for label, size in sizes.items():
        if not hybrid:
            trees[label] = purecap_tree(size)
            continue
        dts = boot_image.gen_dts(
            clk_hz=162_500_000,
            initrd_range=None,
            bootargs="",
            model="flash",
            mem_size=size,
            board="vcu118",
            vector=False,
            rvy_hybrid=True,
        )
        (tmp_path / label).mkdir()
        trees[label] = boot_image.compile_dtb(dts, tmp_path / label, "dtc")
    out = tmp_path / "flash.bin"
    paths["DTB"].write_bytes(trees["good"])
    packer.build_flash_image(tmp_path, out, paths, rvy_hybrid=hybrid)
    programmer._check_flash_boot_vlen(out, expected_vector=False)
    paths["DTB"].write_bytes(trees["whole"])
    with pytest.raises(ValueError, match="keeps its capability tags"):
        packer.build_flash_image(tmp_path, tmp_path / "bad.bin", paths)
    # The programmer reads the tree from the packed image.
    data = bytearray(out.read_bytes())
    start = 0x200000 + packer.HEADER_SIZE
    data[start : start + len(trees["whole"])] = trees["whole"]
    out.write_bytes(data)
    with pytest.raises(ValueError, match="keeps its capability tags"):
        programmer._check_flash_boot_vlen(out, expected_vector=False)
