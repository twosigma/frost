#!/usr/bin/env python3
#    Copyright 2026 John Goodacre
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

"""Pack multi-stage boot components into a single SPI NOR flash image for VCU118.

SPI Flash Layout:
  Offsets below 0x0400_0000: FPGA configuration image (64 MiB)
  Offset 0x0400_0000 (Rel +0x000000): FSBL       (load 0x0000_4000, entry 0x0000_4000)
  Offset 0x0410_0000 (Rel +0x100000): OpenSBI    (load 0x8000_0000, entry 0x8000_0000)
  Offset 0x0420_0000 (Rel +0x200000): DTB        (load 0x8220_0000, entry 0x8220_0000)
  Offset 0x0430_0000 (Rel +0x300000): U-Boot     (load 0x8020_0000, entry 0x8020_0000)
"""

import argparse
from pathlib import Path
import struct
import sys
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "common"))
sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "linux/buildroot-external/board/frost")
)
from frost_boot_image import DDR_BASE, dtb_memory_size  # noqa: E402
from vcu118_metadata import (  # noqa: E402
    VCU118_DEFAULT_VECTOR_VLEN,
    verify_dtb_rvy_hybrid,
    verify_dtb_vector_config,
)

IMAGE_MAGIC_FROST = 0x54535246  # "FRST"
IMAGE_VERSION = 1
HEADER_SIZE = 32

# Must equal FLASH_BOOT_BASE in sw/lib/include/flash_boot.h.
FLASH_BASE_OFFSET = 0x0400_0000

PARTITIONS = [
    {
        "name": "FSBL",
        "flash_abs_offset": 0x0400_0000,
        "load_addr": 0x0000_4000,
        "entry_addr": 0x0000_4000,
        "default_file": "sw/apps/fsbl/sw.bin",
    },
    {
        "name": "OpenSBI",
        "flash_abs_offset": 0x0410_0000,
        "load_addr": 0x8000_0000,
        "entry_addr": 0x8000_0000,
        "default_file": "sw/uboot/build/opensbi/platform/generic/firmware/fw_jump.bin",
    },
    {
        "name": "DTB",
        "flash_abs_offset": 0x0420_0000,
        "load_addr": 0x8220_0000,
        "entry_addr": 0x8220_0000,
        "default_file": "boards/vcu118/frost.dtb",
    },
    {
        "name": "U-Boot",
        "flash_abs_offset": 0x0430_0000,
        "load_addr": 0x8020_0000,
        "entry_addr": 0x8020_0000,
        "default_file": "sw/uboot/u-boot.bin",
    },
]

VECTOR_DTB_FILE = "boards/vcu118/frost_vector.dtb"
HYBRID_DTB_FILE = "boards/vcu118/frost_hybrid.dtb"
HYBRID_VECTOR_DTB_FILE = "boards/vcu118/frost_hybrid_vector.dtb"


def make_header(load_addr: int, entry_addr: int, payload_len: int, crc32: int) -> bytes:
    """Encode the fixed boot-stage image header."""
    return struct.pack(
        "<8I",
        IMAGE_MAGIC_FROST,
        IMAGE_VERSION,
        load_addr,
        payload_len,
        crc32,
        entry_addr,
        0,
        0,
    )


def build_flash_image(
    repo_root: Path,
    output_path: Path,
    components: dict[str, Path] | None = None,
    *,
    vector: bool = False,
    vlen: int | None = None,
    rvy_hybrid: bool | None = None,
) -> None:
    """Pack validated payloads into four nonoverlapping flash partitions.

    ``rvy_hybrid`` selects and requires the RVY hybrid design's device tree
    (True) or that of a design without it (False); None accepts either.
    """
    vector_dtb = HYBRID_VECTOR_DTB_FILE if rvy_hybrid else VECTOR_DTB_FILE
    if vlen is not None:
        if not vector:
            raise ValueError(
                "--vlen requires --vector; flash supports only default VLEN 256 "
                "(non-default VLENs are supported over JTAG loading only)"
            )
        if vlen != VCU118_DEFAULT_VECTOR_VLEN:
            raise ValueError(
                f"--vlen {vlen} is not supported in flash images; flash supports "
                "only default VLEN 256 (non-default VLENs are supported over JTAG loading only)"
            )
    effective_vlen = VCU118_DEFAULT_VECTOR_VLEN if vector else 0
    image = bytearray(b"\xff" * 0x400000)
    for part in PARTITIONS:
        name = str(part["name"])
        default_file = str(part["default_file"])
        if name == "DTB" and vector:
            default_file = vector_dtb
        elif name == "DTB" and rvy_hybrid:
            default_file = HYBRID_DTB_FILE
        source = (components or {}).get(name, repo_root / default_file)
        payload = source.read_bytes()
        capacity = {"FSBL": 0x13C00, "DTB": 0x20000}.get(name, 0x100000 - HEADER_SIZE)
        if not 0 < len(payload) <= capacity:
            raise ValueError(f"{name}: payload must contain 1..{capacity} bytes")
        if name == "DTB":
            if len(payload) < 40 or payload[:4] != b"\xd0\x0d\xfe\xed":
                raise ValueError("DTB: expected a flattened device tree")
            if int.from_bytes(payload[4:8], "big") != len(payload):
                raise ValueError("DTB: total size does not match the payload")
            memory = dtb_memory_size(payload, 2 << 30)
            if int(part["load_addr"]) + capacity > DDR_BASE + memory:
                raise ValueError("DTB: memory bank does not cover the flash DTB slot")
            try:
                isa = verify_dtb_vector_config(
                    payload,
                    expected_vector=vector,
                    expected_vlen=effective_vlen,
                    source=str(source),
                )
            except ValueError as error:
                raise ValueError(
                    f"{error} (non-default VLENs are supported over JTAG loading only)"
                ) from error
            if rvy_hybrid is not None:
                verify_dtb_rvy_hybrid(isa, rvy_hybrid, str(source))
        header = make_header(
            int(part["load_addr"]),
            int(part["entry_addr"]),
            len(payload),
            zlib.crc32(payload),
        )
        offset = int(part["flash_abs_offset"]) - FLASH_BASE_OFFSET
        image[offset : offset + HEADER_SIZE + len(payload)] = header + payload
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(image)


def main() -> None:
    """Build a boot image from the selected component files."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-o", "--output", required=True, type=Path)
    parser.add_argument("--fsbl", type=Path)
    parser.add_argument("--opensbi", type=Path)
    parser.add_argument("--dtb", type=Path)
    parser.add_argument("--uboot", type=Path)
    parser.add_argument(
        "--vector",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Take the VLEN-256 vector build's DTB when --dtb is omitted (default: on, but off with --no-rvy-hybrid)",
    )
    parser.add_argument(
        "--rvy-hybrid",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Pack for the RVY hybrid design, build.py's default; --no-rvy-hybrid packs for an image built with --no-rvy",
    )
    parser.add_argument(
        "--vlen",
        type=int,
        default=None,
        help="Vector register length in bits (flash supports only default VLEN 256; non-default VLENs are supported over JTAG loading only)",
    )
    args = parser.parse_args()
    if args.vector is None:
        args.vector = args.rvy_hybrid
    if args.vlen is not None and not args.vector:
        parser.error(
            "--vlen requires --vector; flash supports only default VLEN 256 "
            "(non-default VLENs are supported over JTAG loading only)"
        )
    if args.vlen is not None and args.vlen != VCU118_DEFAULT_VECTOR_VLEN:
        parser.error(
            f"--vlen {args.vlen} is not supported in flash images; flash supports "
            "only default VLEN 256 (non-default VLENs are supported over JTAG loading only)"
        )
    components = {
        name: path
        for name, path in (
            ("FSBL", args.fsbl),
            ("OpenSBI", args.opensbi),
            ("DTB", args.dtb),
            ("U-Boot", args.uboot),
        )
        if path is not None
    }
    try:
        kwargs: dict[str, object] = {
            "vector": args.vector,
            "rvy_hybrid": args.rvy_hybrid,
        }
        if args.vlen is not None:
            kwargs["vlen"] = args.vlen
        build_flash_image(
            Path(__file__).resolve().parents[2],
            args.output,
            components,
            **kwargs,  # type: ignore[arg-type]
        )
    except (ValueError, OSError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
