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

"""Run the flash boot chain to small stand-in payloads on the native simulator.

The FSBL test image of the flash boot lane: from reset the
boot ROM loads the FSBL from SPI flash and checks its CRC; the FSBL checks and
zeroes DDR, loads the OpenSBI, device-tree and U-Boot partitions with their
CRCs and enters the OpenSBI stand-in with a0 and a1 as it would hand them to
OpenSBI; the stand-in checks them (sw/apps/fsbl_standin_opensbi) and enters
the U-Boot stand-in, which prints <<PASS>>.

The payloads are a few hundred bytes each, so the FSBL's loads take thousands
of cycles instead of the 120 million that the real OpenSBI and U-Boot take over
the simulated SPI. The programs are built with compile_app as a lane builds
them (integer, or purecap with --purecap), the tree is compiled by dtc, and the
image is packed by fpga/flash/make_flash_image.py, unchanged. frost-native
serves it with --spi-flash (spi_flash_peer.h), the C++ counterpart of
verif/cocotb_tests/spi_flash_model.py: the chain is about 3 million cycles,
most of them the FSBL's zeroing of 2.3 MiB of DDR, which a cocotb lane (about
600 to 1,200 cycles a second) does not finish in 40 minutes.

The native simulator and flash_boot_fsbl share the following design settings.
ENABLE_1G_ETH=1 (the boot and SPI controller), CLK_FREQ_HZ=2000000 (both
stages drain the UART before they jump), a sparse 2 GiB DDR aperture
(FROST_WIDE_DDR_TEST, FROST_DDR_CAPACITY_LOG2_BYTES=31: the FSBL checks words
up to 0xC000_0000 of the VCU118's 2 GiB). By default the chain runs integer
programs on the Zyhybrid design. FROST_RVY=0 runs them without RVY. The
explicit --hybrid and --purecap options select the hybrid and purecap-only
designs respectively. The run prints the SHA-256 of every image it loads.

Run inside the FROST simulation image; the caller takes the heavy-job lock.
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tests"))
try:
    from sim_rvy import HYBRID_DEFINES, resolve_rvy_args, simulation_rvy_settings
finally:
    sys.path.pop(0)

APPS = ROOT / "sw" / "apps"
NATIVE = ROOT / "hw" / "sim" / "native"
FLASH_TOOLS = ROOT / "fpga" / "flash"
DEVICE_TREE = APPS / "fsbl_standin_opensbi" / "fsbl_standin.dts"

PROGRAMS = {
    "FSBL": "fsbl",
    "OpenSBI": "fsbl_standin_opensbi",
    "U-Boot": "fsbl_standin_uboot",
}
DESIGN = (
    "-GENABLE_1G_ETH=1",
    "-GCLK_FREQ_HZ=2000000",
    "-DFROST_WIDE_DDR_TEST",
    "-DFROST_DDR_CAPACITY_LOG2_BYTES=31",
)
# Every text, in this order, ends a passing run's console.
MARKERS = (
    "FSBL CRC-32 verified",
    "FROST 2nd-Stage Bootloader",
    "boot regions scrubbed",
    "OpenSBI",
    "CRC OK",
    "DeviceTree",
    "CRC OK",
    "U-Boot",
    "CRC OK",
    "Handing off to OpenSBI",
    "[OpenSBI stand-in] entered",
    "[OpenSBI stand-in] a0 and a1 OK",
    "[U-Boot stand-in] entered",
    "<<PASS>>",
)
FAIL_TEXTS = ("HALT:", "<<FAIL>>")


def run(command: list[str], **kwargs: object) -> None:
    """Run a command, echoing it, and stop on failure."""
    print("+ " + " ".join(command), flush=True)
    subprocess.run(command, check=True, **kwargs)  # type: ignore[call-overload]


def design_defines(purecap: bool, hybrid: bool) -> tuple[str, ...]:
    """Return the Verilator arguments of the design the chain runs on."""
    flags = DESIGN
    if purecap:
        flags += ("+define+FROST_RVY=1",)
    elif hybrid:
        flags += HYBRID_DEFINES
    return tuple(resolve_rvy_args(" ".join(flags), os.environ).split())


def print_sha256(label: str, path: Path) -> None:
    """Print an image's size and SHA-256."""
    data = path.read_bytes()
    print(
        f"image {label}: {path.name} {len(data)} bytes sha256 "
        f"{hashlib.sha256(data).hexdigest()}",
        flush=True,
    )


def markers_in_order(text: str) -> bool:
    """Return whether every marker appears, each after the one before."""
    position = 0
    for marker in MARKERS:
        found = text.find(marker, position)
        if found < 0:
            return False
        position = found + len(marker)
    return True


def main(argv: list[str] | None = None) -> int:
    """Build, pack and run; return 0 when the console shows the whole chain."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True, help="output directory")
    builds = parser.add_mutually_exclusive_group()
    builds.add_argument(
        "--purecap", action="store_true", help="RVY design and programs"
    )
    builds.add_argument(
        "--hybrid",
        action="store_true",
        help="Zyhybrid design with integer programs (default, FROST_RVY=0 disables RVY)",
    )
    parser.add_argument("--max-cycles", type=int, default=8_000_000)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument(
        "--jobs", type=int, default=8, help="compile jobs for the model"
    )
    args = parser.parse_args(argv)
    try:
        design = " ".join(design_defines(args.purecap, args.hybrid))
        memory = simulation_rvy_settings(design, os.environ)
    except ValueError as error:
        parser.error(str(error))
    memory["sparse_capacity_bits"] = 31

    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(APPS))
    sys.path.insert(0, str(FLASH_TOOLS))
    try:
        from compile_app import compile_app
        import make_flash_image as packer
    finally:
        del sys.path[:2]

    for app in ("bootrom", *PROGRAMS.values()):
        if not compile_app(
            app,
            verbose=True,
            clean_first=True,
            purecap=args.purecap,
            simulation_memory=memory,
        ):
            return 2
    dtb = out / "fsbl_standin.dtb"
    run(["dtc", "-I", "dts", "-O", "dtb", "-o", str(dtb), str(DEVICE_TREE)])
    payloads = {name: APPS / app / "sw.bin" for name, app in PROGRAMS.items()}
    payloads["DTB"] = dtb
    for name, path in payloads.items():
        print(f"payload {name}: {path} ({path.stat().st_size} bytes)", flush=True)
        print_sha256(name, path)
    image = out / "spi_flash.bin"
    packer.build_flash_image(ROOT, image, payloads)
    print_sha256("flash", image)
    for name in ("sw.mem", "sw64.mem", "sw_ddr.mem"):
        shutil.copy(APPS / "bootrom" / name, out / name)
        print_sha256(f"boot ROM {name}", out / name)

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
            f"FROST_VERILATOR_EXTRA_ARGS={design}",
        ]
    )
    (model,) = sim_build.glob("model_*/frost-native")
    command = [
        str(model),
        "--mem-dir",
        str(out),
        "--spi-flash",
        str(image),
        "--threads",
        str(args.threads),
        "--stop",
        "<<PASS>>",
        "--max-cycles",
        str(args.max_cycles),
        "--uart-out",
        str(out / "uart.txt"),
        "--summary-json",
        str(out / "summary.json"),
    ]
    print("+ " + " ".join(command), flush=True)
    status = subprocess.run(command, check=False, stdout=subprocess.DEVNULL).returncode
    console = (out / "uart.txt").read_text(errors="replace")
    summary = json.loads((out / "summary.json").read_text())
    failed = [text for text in FAIL_TEXTS if text in console]
    passed = status == 0 and markers_in_order(console) and not failed
    print(
        f"flash_boot.py: {'PASS' if passed else 'FAIL'}; native status {status}; "
        f"cycles {summary.get('marker_cycle') or summary.get('cycles')}; "
        f"failure texts {failed}"
    )
    if not os.environ.get("FLASH_BOOT_KEEP_BUILD"):
        shutil.rmtree(sim_build, ignore_errors=True)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
