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

"""Program a supported FPGA board over JTAG."""

import argparse
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "common"))
from hw_target import (
    BOARD_VENDOR_INFO,
    add_target_args,
    select_target,
    validate_target_args,
)
from vcu118_metadata import (
    read_image_sidecar as read_image_sidecar,
    check_image_completion as check_image_completion,
    file_sha256 as file_sha256,
    Vcu118Target,
)


def main() -> None:
    """Load a compiled bitstream into FPGA configuration memory."""
    parser = argparse.ArgumentParser(
        description="Program FPGA bitstream to specified board via JTAG"
    )
    parser.add_argument(
        "board",
        choices=list(BOARD_VENDOR_INFO),
        help="Target board",
    )
    parser.add_argument(
        "remote_host",
        nargs="?",
        default="",
        help="Remote server hostname or IP (port 3121 will be used)",
    )
    parser.add_argument(
        "--vivado-path",
        default="vivado",
        help="Path to Vivado executable (default: vivado from PATH)",
    )
    parser.add_argument(
        "--bitstream",
        type=Path,
        metavar="PATH",
        help="Bitstream to program (default: fpga/build/<board>/work/<board>_frost.bit)",
    )
    add_target_args(parser, managed=True)
    args = parser.parse_args()
    validate_target_args(parser, args)
    target_options = dict(
        hw_server_url=args.hw_server_url,
        target_exact=args.target_exact,
        non_interactive=args.non_interactive,
    )

    # Listing targets does not require programming a device.
    if args.list_targets:
        select_target(
            args.vivado_path,
            args.remote_host,
            list_only=True,
            board=args.board,
            **target_options,
        )
        return

    # Validate the file before discovery can acquire the cable.
    script_dir = Path(__file__).parent.resolve()
    project_root = script_dir.parent.parent
    image = (
        args.bitstream
        or (
            project_root
            / "fpga"
            / "build"
            / args.board
            / "work"
            / f"{args.board}_frost.bit"
        )
    ).resolve()
    try:
        if image.suffix.lower() != ".bit" or not image.is_file():
            parser.error(f"expected an existing .bit file: {image}")
        with image.open("rb") as stream:
            if not stream.read(1):
                parser.error(f"empty .bit file: {image}")
        profile = check_image_completion(image, args.board)
    except (OSError, ValueError) as error:
        parser.error(str(error))

    selected_target = select_target(
        args.vivado_path,
        args.remote_host,
        target_pattern=args.target,
        board=args.board,
        **target_options,
    )

    if not selected_target:
        parser.error("a hardware target is required")
    tcl_script = script_dir / "program_bitstream.tcl"

    # Vivado options must precede -tclargs or Tcl receives them as arguments.
    vivado_command = [
        args.vivado_path,
        "-mode",
        "batch",
        "-nojournal",
        "-nolog",
        "-source",
        str(tcl_script),
        "-tclargs",
        str(project_root),
        args.board,
        selected_target,
        args.remote_host,
        str(image),
        args.hw_server_url or "",
    ]

    subprocess.run(vivado_command, check=True)
    if args.board == "vcu118":
        try:
            Vcu118Target(
                project_root,
                selected_target,
                remote_host=args.remote_host,
                hw_server_url=args.hw_server_url,
            ).record(image, profile)
        except (OSError, ValueError) as error:
            parser.error(str(error))


if __name__ == "__main__":
    main()
