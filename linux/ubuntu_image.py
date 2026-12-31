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


"""Extract the raw RISC-V Linux Image from an Ubuntu EFI zboot kernel."""

import argparse
import os
from pathlib import Path
import struct
import subprocess
import tempfile


MAX_IMAGE = 128 << 20
ZBOOT_HEADER = b"MZ\0\0zimg"
RISCV_HEADER = b"RISCV\0\0\0RSC\x05"


def extract(source: Path, destination: Path) -> None:
    """Unwrap the Zstandard payload and verify the RISC-V boot header."""
    with source.open("rb") as stream:
        header = stream.read(64)
        if header[:8] != ZBOOT_HEADER or header[24:32] != b"zstd\0\0\0\0":
            raise ValueError("expected a Zstandard EFI zboot image")
        offset, length = struct.unpack_from("<II", header, 8)
        if (
            offset < len(header)
            or not 0 < length <= MAX_IMAGE
            or offset + length > os.fstat(stream.fileno()).st_size
        ):
            raise ValueError("invalid EFI zboot payload bounds")
        stream.seek(offset)
        payload = stream.read(length)

    with tempfile.TemporaryDirectory(
        prefix=".ubuntu-image-", dir=destination.parent
    ) as work:
        image = Path(work) / "Image"
        with image.open("wb") as output:
            subprocess.run(
                ["zstd", "-dqc", "-M128M"],
                input=payload,
                stdout=output,
                timeout=60,
                check=True,
            )
        with image.open("rb") as stream:
            header = stream.read(64)
        if header[48:60] != RISCV_HEADER:
            raise ValueError("invalid RISC-V Linux Image signature")
        address, footprint = struct.unpack_from("<QQ", header, 8)
        if address != 2 << 20 or not image.stat().st_size <= footprint <= MAX_IMAGE:
            raise ValueError("invalid RISC-V Linux Image offset or footprint")
        image.chmod(0o644)
        os.link(image, destination)


def main() -> None:
    """Read an EFI kernel and write its raw Linux Image."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        extract(args.source, args.destination)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
