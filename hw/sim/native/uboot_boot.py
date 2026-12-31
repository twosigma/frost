#!/usr/bin/env python3

#    Copyright (c) 2026 John Goodacre.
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

"""Boot OpenSBI and U-Boot from preloaded DDR on the native simulator.

The U-Boot stage of the boot lanes. Given fw_jump.bin and u-boot.bin
(integer, or the purecap builds of sw/uboot with FROST_PURECAP=1), it packs them
with frost_boot_image.py, builds frost-native and runs it until the console
shows the stop text (U-Boot's prompt by default).

Two settings make the run fit simulation and both are set here:

* The frost top is built with CLK_FREQ_HZ=2000000 and the tree packed with
  --clk 2000000. U-Boot's ns16550_init waits for the transmitter to empty, and
  at the default clock OpenSBI's banner takes about 84 million cycles to drain
  at 115,200 baud; at 2 MHz a character takes 160 cycles. The machine timer
  still advances once per cycle, so the tree's timebase agrees with it.
* The device tree goes to 0x8220_0000, where the board's FSBL puts it:
  the packer's default, 0x8100_0000, is U-Boot's pre-console
  buffer, which U-Boot overwrites before dram_init reads the tree.

The default Zyhybrid and explicit purecap-only designs keep the tags of DDR
in a table at the top of the DDR aperture, far above the dense model's
default 64 MiB. These runs build the sparse DDR model (FROST_WIDE_DDR_TEST)
with the VCU118's 2 GiB aperture (FROST_DDR_CAPACITY_LOG2_BYTES=31), and
--ddr-bytes, the tree's memory size, has to end below the table.

--purecap replaces the packer's integer stub by purecap_ddr_boot_shim.S
(assembled with the RVY LLVM) and builds the design with FROST_RVY=1. Without
--hybrid the tree is packed again with the extensions of the purecap build.
With no options or --hybrid, the integer stub and images use the Zyhybrid
design, which leaves reset in Integer Pointer Mode. Set FROST_RVY=0 to run
integer images without RVY. The run prints the SHA-256 of both images.
--purecap --hybrid boots the
purecap images of FROST_PURECAP_HYBRID=1 on the Zyhybrid design: the stub is the
integer one, and OpenSBI switches to Capability Pointer Mode itself. --app
preloads one more image in the slot after the tree (the packer's initramfs
slot) for a U-Boot built with a boot command that copies it to its load
address and starts it with go; --app-build NAME builds sw/apps/NAME of this
tree as such an application first (FROST_PURECAP_APP=1) and preloads that, so
the run boots the program of the tree it tests. U-Boot's load address,
0x8400_0000, is the end of the default 64 MiB DDR model; --ddr-bytes enlarges
the model and the tree's memory node together.

The length U-Boot copies comes from the image. A U-Boot built with
sw/uboot/configs/frost_purecap_go_sim.config reads it from a 16-byte header
that this script puts in front of the image (the length, then GO_APP_MAGIC).
For a U-Boot whose boot command copies a fixed length, the script reads that
length from the U-Boot image's default environment and stops if the
application is longer: the copy would cut it short without any error.

Run inside the FROST simulation image; the caller takes the heavy-job lock.
"""

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tests"))
try:
    from sim_rvy import HYBRID_DEFINES, resolve_rvy_args, rvy_enabled
finally:
    sys.path.pop(0)

PACKER = ROOT / "linux/buildroot-external/board/frost/frost_boot_image.py"
NATIVE = ROOT / "hw" / "sim" / "native"
PURECAP_SHIM = NATIVE / "purecap_ddr_boot_shim.S"
DWORD_MEM = ROOT / "sw" / "common" / "make_dword_mem.py"
GENERATOR = ROOT / "boards" / "vcu118" / "dts" / "gen_device_tree.py"

SIM_CLK_HZ = 2_000_000
# The DDR of a capability design: the tag table sits at the top of the
# aperture, so the model has to hold it (sparse) at the VCU118's 2 GiB.
RVY_DDR = "-DFROST_WIDE_DDR_TEST -DFROST_DDR_CAPACITY_LOG2_BYTES=31"
UBOOT_DTB_ADDRESS = 0x8220_0000
PURECAP_ARCH = "rv64ymac_zicsr_zifencei_zylg"
PURECAP_ABI = "l64pc128"
DEFAULT_STOP = "frost=> "
# The packer's initramfs slot, 64 KiB after the tree: where --app goes.
APP_SLOT_ADDRESS = UBOOT_DTB_ADDRESS + 0x1_0000
# U-Boot's load address for "go", and the size of the image region of
# sw/common/link_app_purecap.ld at it.
GO_LOAD_ADDRESS = 0x8400_0000
GO_IMAGE_BYTES = 4 << 20
# The header frost_purecap_go_sim.config's boot command reads: the image's
# length (32 bits, little-endian), this word ("FAPP"), 8 bytes of zero.
GO_APP_MAGIC = 0x5050_4146
GO_APP_HEADER_BYTES = 16


def run(command: list[str], **kwargs: object) -> None:
    """Run a command, echoing it, and stop on failure."""
    print("+ " + " ".join(command), flush=True)
    subprocess.run(command, check=True, **kwargs)  # type: ignore[call-overload]


def design_defines(purecap: bool, hybrid: bool) -> str:
    """Return the Verilator arguments of the design the run boots."""
    design = f"-GCLK_FREQ_HZ={SIM_CLK_HZ}"
    if hybrid:
        design = " ".join((design, *HYBRID_DEFINES))
    elif purecap:
        design += " +define+FROST_RVY=1"
    design = resolve_rvy_args(design, os.environ)
    if rvy_enabled(design):
        design += f" {RVY_DDR}"
    return design


def load_packer() -> ModuleType:
    """Import the boot image packer, which also holds the memory limits."""
    sys.path.insert(0, str(PACKER.parent))
    try:
        import frost_boot_image as packer
    finally:
        sys.path.pop(0)
    return packer


def purecap_device_tree(packed: Path, out: Path) -> Path:
    """Compile the packed tree again with the purecap build's extensions.

    ``packed`` is the integer tree the packer wrote (frost.dts). The extensions
    change as boards/vcu118/dts/gen_device_tree.py says for the purecap build;
    the memory node, clocks and boot arguments stay.
    """
    spec = importlib.util.spec_from_file_location("gen_device_tree", GENERATOR)
    assert spec is not None and spec.loader is not None
    trees = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = trees
    spec.loader.exec_module(trees)
    text = packed.read_text(encoding="utf-8")
    listed = trees.EXTENSIONS_PATTERN.search(text)
    if listed is None:
        sys.exit(f"uboot_boot.py: {packed} lists no riscv,isa-extensions")
    lines = trees.variant_extension_lines(
        trees.parse_extension_lines(listed[2]), trees.VARIANTS["purecap"]
    )
    override = (
        "\n&{/cpus/cpu@0} {\n"
        f'\triscv,isa = "{trees.isa_string("rv64i", lines)}";\n'
        f"{trees.render_extensions(chr(9), lines)}\n"
        "};\n"
    )
    source = out / "frost_purecap.dts"
    source.write_text(text + override, encoding="utf-8")
    blob = out / "frost_purecap.dtb"
    run(["dtc", "-I", "dts", "-O", "dtb", "-o", str(blob), str(source)])
    return blob


def rvy_llvm(given: str | None) -> Path:
    """Return the RVY LLVM: --llvm or FROST_RVY_LLVM."""
    candidates = (given, os.environ.get("FROST_RVY_LLVM"))
    for candidate in candidates:
        if candidate and (Path(candidate) / "bin" / "clang").is_file():
            return Path(candidate)
    sys.exit("uboot_boot.py: --purecap needs the RVY LLVM (--llvm or FROST_RVY_LLVM)")


def write_purecap_shim(out: Path, llvm: Path) -> None:
    """Assemble the purecap stub; write sw.mem and sw.txt as the packer does."""
    elf = out / "purecap_shim.elf"
    binary = out / "purecap_shim.bin"
    script = out / "purecap_shim.ld"
    script.write_text(
        "ENTRY(_start)\nPHDRS { a PT_LOAD; }\n"
        "SECTIONS {\n  .text 0x0 : { *(.text.start) } :a\n"
        "  /DISCARD/ : { *(.riscv.attributes) *(.comment) *(.data) *(.bss) }\n}\n"
    )
    run(
        [
            str(llvm / "bin" / "clang"),
            "--target=riscv64-unknown-elf",
            f"-march={PURECAP_ARCH}",
            f"-mabi={PURECAP_ABI}",
            "-nostdlib",
            "-static",
            "-fuse-ld=lld",
            f"-DDTB_ADDRESS=0x{UBOOT_DTB_ADDRESS:x}",
            f"-Wl,-T,{script},--build-id=none",
            str(PURECAP_SHIM),
            "-o",
            str(elf),
        ]
    )
    run([str(llvm / "bin" / "llvm-objcopy"), "-O", "binary", str(elf), str(binary)])
    words = load_packer().to_words(binary.read_bytes())
    (out / "sw.mem").write_text("@00000000\n" + "\n".join(words) + "\n")
    (out / "sw.txt").write_text("\n".join(words) + "\n")


def default_boot_command(payload: Path) -> str | None:
    """Return the bootcmd of U-Boot's built-in default environment, if any."""
    data = payload.read_bytes()
    start = data.find(b"\0bootcmd=")
    if start < 0:
        return None
    start += len(b"\0bootcmd=")
    return data[start : data.index(b"\0", start)].decode("ascii", "replace")


def build_app(name: str, out: Path, llvm: Path, cross: str) -> Path:
    """Build sw/apps/NAME of this tree as a "go" application; return its sw.bin."""
    source = out / "app-src"
    if source.exists():
        shutil.rmtree(source)
    shutil.copytree(ROOT / "sw", source, ignore=shutil.ignore_patterns("build*"))
    run(
        [
            "make",
            "-C",
            str(source / "apps" / name),
            "FROST_PURECAP=1",
            "FROST_PURECAP_APP=1",
            f"FROST_RVY_LLVM={llvm}",
            f"FROST_PURECAP_OBJCOPY={cross}objcopy",
        ]
    )
    for suffix in ("bin", "elf"):
        shutil.copyfile(
            source / "apps" / name / f"sw.{suffix}", out / f"{name}.{suffix}"
        )
    shutil.rmtree(source)
    return out / f"{name}.bin"


def go_app_image(app: Path, payload: Path, out: Path) -> Path:
    """Return the image to preload for APP: with a length header if U-Boot reads one.

    Stops when the application cannot be started whole: larger than the go
    region, no boot command, or a boot command that copies a fixed length
    shorter than the application.
    """
    image = app.read_bytes()
    print(
        f"uboot_boot.py: application {app}: {len(image)} (0x{len(image):x}) bytes, "
        f"sha256 {hashlib.sha256(image).hexdigest()}",
        flush=True,
    )
    if len(image) > GO_IMAGE_BYTES:
        sys.exit(
            f"uboot_boot.py: {app} is larger than the go image region ({GO_IMAGE_BYTES} bytes)"
        )
    command = default_boot_command(payload)
    print(f"uboot_boot.py: U-Boot boot command: {command!r}", flush=True)
    if command is None:
        sys.exit(f"uboot_boot.py: {payload} has no boot command to start --app with")
    if f"*{APP_SLOT_ADDRESS:x}" in command:
        header = struct.pack("<II8x", len(image), GO_APP_MAGIC)
        assert len(header) == GO_APP_HEADER_BYTES
        framed = out / "go-app.img"
        framed.write_bytes(header + image)
        return framed
    fixed = re.search(
        r"cp\.b\s+([0-9a-fA-Fx]+)\s+([0-9a-fA-Fx]+)\s+([0-9a-fA-Fx]+)", command
    )
    if fixed is None:
        sys.exit("uboot_boot.py: the boot command copies no image: cannot start --app")
    source, length = int(fixed.group(1), 16), int(fixed.group(3), 16)
    if source != APP_SLOT_ADDRESS:
        sys.exit(
            f"uboot_boot.py: the boot command copies from 0x{source:x}, not the slot 0x{APP_SLOT_ADDRESS:x}"
        )
    if len(image) > length:
        sys.exit(
            f"uboot_boot.py: the boot command copies 0x{length:x} bytes but {app} is "
            f"0x{len(image):x}: the application would be cut short. Use a U-Boot built with "
            "sw/uboot/configs/frost_purecap_go_sim.config, which takes the length from the image."
        )
    if len(image) < length:
        print(
            f"uboot_boot.py: note: the boot command copies 0x{length:x} bytes, the application "
            f"is 0x{len(image):x}",
            flush=True,
        )
    return app


def main(argv: list[str] | None = None) -> int:
    """Pack, build and run; return frost-native's status."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--firmware", required=True, help="fw_jump.bin")
    parser.add_argument("--payload", required=True, help="u-boot.bin")
    apps = parser.add_mutually_exclusive_group()
    apps.add_argument("--app", help="an image to preload after the device tree")
    apps.add_argument(
        "--app-build",
        metavar="NAME",
        help="build sw/apps/NAME as a go application (needs --purecap) and preload it",
    )
    parser.add_argument("--out", required=True, help="output directory")
    parser.add_argument(
        "--purecap", action="store_true", help="RVY design, purecap images and stub"
    )
    parser.add_argument(
        "--hybrid",
        action="store_true",
        help="Zyhybrid design by default (FROST_RVY=0 disables RVY). "
        "With --purecap, use an integer stub and the purecap images "
        "built with FROST_PURECAP_HYBRID=1",
    )
    parser.add_argument("--llvm", help="RVY LLVM install prefix (with --purecap)")
    parser.add_argument(
        "--stop", default=DEFAULT_STOP, help="console text that ends the run"
    )
    parser.add_argument("--max-cycles", type=int, default=60_000_000)
    parser.add_argument(
        "--ddr-bytes",
        type=lambda text: int(text, 0),
        default=0x400_0000,
        help="DDR model size and the tree's memory size (default 64 MiB); below "
        "the tag table whenever RVY is enabled",
    )
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument(
        "--jobs", type=int, default=8, help="compile jobs for the model"
    )
    parser.add_argument(
        "--cross", default="riscv64-linux-", help="integer stub toolchain"
    )
    args = parser.parse_args(argv)
    try:
        design = design_defines(args.purecap, args.hybrid)
    except ValueError as error:
        parser.error(str(error))
    if rvy_enabled(design):
        limit = load_packer().RVY_MEM_LIMITS["vcu118"]
        if args.ddr_bytes > limit:
            parser.error(
                f"--ddr-bytes: memory must end below the capability tag table, "
                f"at most 0x{limit:x}"
            )

    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    for image in (args.firmware, args.payload):
        data = Path(image).read_bytes()
        print(
            f"uboot_boot.py: image {image}: {len(data)} bytes, "
            f"sha256 {hashlib.sha256(data).hexdigest()}",
            flush=True,
        )
    app = Path(args.app) if args.app else None
    if args.app_build:
        if not args.purecap or args.hybrid:
            sys.exit(
                "uboot_boot.py: --app-build builds an application for the purecap "
                "design: give --purecap, without --hybrid"
            )
        app = build_app(args.app_build, out, rvy_llvm(args.llvm), args.cross)
    if app is not None:
        app = go_app_image(app, Path(args.payload), out)
    pack = [
        sys.executable,
        str(PACKER),
        "--firmware",
        args.firmware,
        "--payload",
        args.payload,
        "--out",
        str(out),
        "--cross",
        args.cross,
        "--bootargs",
        "",
        "--board",
        "vcu118",
        "--clk",
        str(SIM_CLK_HZ),
        "--simulation",
        "--dtb-address",
        hex(UBOOT_DTB_ADDRESS),
        "--mem-size",
        hex(args.ddr_bytes),
        "--model",
        "FROST U-Boot boot lane" + (" (purecap)" if args.purecap else ""),
    ]
    if args.hybrid or (not args.purecap and rvy_enabled(design)):
        pack.append("--rvy-hybrid")
    if app is not None:
        pack += ["--initrd", str(app)]
    run(pack)
    if args.purecap and not args.hybrid:
        # The packer writes the integer tree for this board; pack the images
        # again with the purecap build's extensions in it.
        tree = purecap_device_tree(out / "frost.dts", out)
        run([*pack, "--rvy-purecap", "--dtb", str(tree)])
        write_purecap_shim(out, rvy_llvm(args.llvm))
    run([sys.executable, str(DWORD_MEM), str(out / "sw.mem"), str(out / "sw64.mem")])
    for name in ("frost.dtb", "sw.mem", "sw_ddr.mem"):
        data = (out / name).read_bytes()
        print(
            f"uboot_boot.py: loaded {name}: {len(data)} bytes, "
            f"sha256 {hashlib.sha256(data).hexdigest()}",
            flush=True,
        )

    sim_build = out / "sim_build"
    run(
        [
            "make",
            "-C",
            str(NATIVE),
            "build",
            f"THREADS={args.threads}",
            f"NUMBER_OF_CPU_CORES={args.jobs}",
            f"SIM_BUILD={sim_build}",
            f"DDR_MODEL_BYTES={args.ddr_bytes}",
            f"FROST_VERILATOR_EXTRA_ARGS={design}",
        ]
    )
    (model,) = sim_build.glob("model_*/frost-native")
    command = [
        str(model),
        "--mem-dir",
        str(out),
        "--threads",
        str(args.threads),
        "--stop",
        args.stop,
        "--max-cycles",
        str(args.max_cycles),
        "--uart-out",
        str(out / "uart.txt"),
        "--summary-json",
        str(out / "summary.json"),
    ]
    print("+ " + " ".join(command), flush=True)
    status = subprocess.run(command, check=False, stdout=subprocess.DEVNULL).returncode
    summary = json.loads((out / "summary.json").read_text())
    marker_cycle = summary["marker_cycle"]
    if marker_cycle is None:
        message = f"did not reach {args.stop!r} in {summary['cycles']} cycles"
    else:
        message = f"reached {args.stop!r} at cycle {marker_cycle}"
    print(f"uboot_boot.py: {message} ({summary['stop_reason']}, exit {status})")
    return status


if __name__ == "__main__":
    sys.exit(main())
