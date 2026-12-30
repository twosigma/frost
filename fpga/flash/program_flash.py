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

"""Prepare or program a VCU118 configuration and software flash image."""

import argparse
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "common"))
sys.path.insert(
    1, str(Path(__file__).resolve().parents[2] / "linux/buildroot-external/board/frost")
)
# These standalone tools live on the two paths added above at runtime.
from frost_boot_image import (  # type: ignore[import-not-found]  # noqa: E402
    verify_dtb_below_tag_table,
)
from hw_target import add_target_args, select_target, validate_target_args
from zvvm import Profile as MatrixProfile, recorded_switches
from vcu118_metadata import (
    VCU118_DEFAULT_VECTOR_VLEN,
    VCU118_VECTOR_VLENS,
    extract_dtb_from_flash_image,
    read_bitstream_sidecar,
    verify_dtb_rvy_hybrid,
    verify_dtb_vector_config,
)


def _check_flash_boot_vlen(
    boot: Path,
    *,
    expected_vector: bool | None = None,
    expected_vlen: int | None = None,
    expected_rvy_hybrid: bool | None = None,
    expected_rvy: bool | None = None,
    matrix: MatrixProfile | None = None,
) -> None:
    """Verify the packed DTB's vector config and, when known, the RVY design.

    A tree of a design with RVY must end its memory below the capability tag
    table.
    """
    dtb_blob = extract_dtb_from_flash_image(boot)
    isa = verify_dtb_vector_config(
        dtb_blob,
        expected_vector=expected_vector,
        expected_vlen=expected_vlen
        if expected_vlen is not None
        else VCU118_DEFAULT_VECTOR_VLEN,
        source=f"flash boot image {boot}",
        matrix=matrix,
    )
    if expected_rvy_hybrid is not None:
        verify_dtb_rvy_hybrid(
            isa, expected_rvy_hybrid, f"flash boot image {boot}", rvy=expected_rvy
        )
    verify_dtb_below_tag_table(dtb_blob, isa, "vcu118", f"flash boot image {boot}")



def main() -> None:
    """Validate inputs, prepare configuration data, then select the exact cable."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.set_defaults(remote_host="")
    parser.add_argument("--boot-image", type=Path)
    parser.add_argument("--fpga-image", type=Path)
    parser.add_argument("--boot-only", action="store_true")
    parser.add_argument(
        "--vlen",
        type=int,
        choices=VCU118_VECTOR_VLENS,
        help="Expected vector length in bits, inferred from configuration metadata when available",
    )
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--vivado-path", default="vivado")
    add_target_args(parser, managed=True)
    args = parser.parse_args()
    validate_target_args(parser, args)
    if args.list_targets:
        select_target(
            args.vivado_path,
            "",
            board="vcu118",
            list_only=True,
            hw_server_url=args.hw_server_url,
            non_interactive=args.non_interactive,
        )
        return
    if args.boot_image is None or args.output_dir is None:
        parser.error("--boot-image and --output-dir are required")
    if args.boot_only == bool(args.fpga_image):
        parser.error("select either --fpga-image or --boot-only")
    boot = args.boot_image.resolve()
    if not boot.is_file() or boot.stat().st_size != 0x400000:
        parser.error("--boot-image must be a four-MiB image from make_flash_image.py")
    bit = args.fpga_image.resolve() if args.fpga_image else None
    if bit is not None and (
        not bit.is_file() or bit.suffix.lower() != ".bit" or not bit.stat().st_size
    ):
        parser.error("--fpga-image must be a nonempty .bit file")
    try:
        bit_meta = read_bitstream_sidecar(bit) if bit is not None else None
    except (OSError, ValueError) as error:
        parser.error(str(error))
    expected_vector = True if args.vlen is not None else None
    expected_vlen = args.vlen or VCU118_DEFAULT_VECTOR_VLEN
    if bit_meta is not None:
        expected_vector = bool(bit_meta["vector"])
        expected_vlen = int(bit_meta["vlen"])
        if args.vlen is not None and args.vlen != expected_vlen:
            profile = f"VLEN {expected_vlen}" if expected_vector else "a scalar core"
            parser.error(
                f"--vlen {args.vlen} conflicts with configuration metadata for {profile}"
            )
    elif bit is not None and expected_vlen != VCU118_DEFAULT_VECTOR_VLEN:
        parser.error(
            f"VCU118 configuration metadata is required for VLEN {expected_vlen}"
        )
    try:
        switches = recorded_switches(bit_meta) if bit_meta is not None else {}
        _check_flash_boot_vlen(
            boot,
            expected_vector=expected_vector,
            expected_vlen=expected_vlen,
            expected_rvy_hybrid=(
                bool(bit_meta.get("rvy_hybrid", False))
                if bit_meta is not None
                else None
            ),
            expected_rvy=(
                bool(bit_meta.get("rvy", False)) if bit_meta is not None else None
            ),
            matrix=MatrixProfile.from_env(
                switches, bool(expected_vector), expected_vlen or 256
            )
            if switches
            else None,
        )
    except (OSError, ValueError) as error:
        parser.error(str(error))
    output = args.output_dir.resolve()
    cfg = output / "frost_flash_cfg.bin"
    if cfg in (boot, bit):
        parser.error("output must not overwrite an input")
    output.mkdir(parents=True, exist_ok=True)
    script = Path(__file__).with_suffix(".tcl").resolve()
    command = [
        args.vivado_path,
        "-mode",
        "batch",
        "-nojournal",
        "-nolog",
        "-source",
        str(script),
        "-tclargs",
    ]
    subprocess.run(
        [*command, "prepare", str(boot), str(bit or ""), str(cfg)], check=True
    )
    if args.prepare_only:
        return
    target = select_target(
        args.vivado_path,
        "",
        target_pattern=args.target,
        board="vcu118",
        hw_server_url=args.hw_server_url,
        target_exact=args.target_exact,
        non_interactive=args.non_interactive,
    )
    subprocess.run(
        [*command, "program", str(cfg), target, args.hw_server_url or ""], check=True
    )


if __name__ == "__main__":
    main()
