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

"""Run the standalone Ethernet MAC/PCS benches in the frost image.

Simulation mode cleans each target before building and writes results to
sim_build/<target>/. During simulation a nonempty COCOTB_TEST_FILTER must
match an executed case. With --verify-results, the runner checks existing
JUnit reports for the selected targets independently of that filter.
"""

import argparse
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from cocotb_report import check_cocotb_report
finally:
    sys.path.pop(0)


# Target: (top, test module, NET10G_MAX_FRAME_BYTES or None for the default).
TARGETS: dict[str, tuple[str, str, int | None]] = {
    "crc": ("eth10g_crc32_64", "test_crc", None),
    "codec": ("codec_tb", "test_codec", None),
    "scrambler": ("scrambler_tb", "test_scrambler", None),
    "sequence": ("sequence_tb", "test_sequence", None),
    "gearbox": ("gearbox_tb", "test_gearbox", None),
    "link": ("link_tb", "test_link", None),
    "tx_reconcile": ("eth10g_tx_reconcile", "test_tx_reconcile", None),
    "mac_tx": ("eth10g_mac_tx", "test_mac_tx", None),
    "mac_rx": ("eth10g_mac_rx", "test_mac_rx", None),
    # Small limits bring the receive MAC's storage limits within a few frames;
    # at both, the largest frame plus its FCS ends on a word boundary.
    "mac_rx_60": ("eth10g_mac_rx", "test_mac_rx", 60),
    "mac_rx_124": ("eth10g_mac_rx", "test_mac_rx", 124),
    "integration": ("eth10g_mac_pcs", "test_integration", None),
    "mac_tx_sram_macros": ("eth10g_mac_tx", "test_mac_tx", None),
    "mac_rx_sram_macros": ("eth10g_mac_rx", "test_mac_rx", None),
    "integration_sram_macros": ("eth10g_mac_pcs", "test_integration", None),
}


def verify_result(target: str, result: Path, *, test_filter: str | None = None) -> None:
    """Require an executed Ethernet selection and no failures."""
    try:
        passed = check_cocotb_report(result, test_filter)
    except RuntimeError as error:
        if isinstance(error.__cause__, FileNotFoundError):
            raise error.__cause__
        raise SystemExit(
            f"{target}: missing tests or failing cocotb result: {error}"
        ) from error
    print(f"{target}: {passed} tests passed", flush=True)


def main() -> None:
    """Run requested benches or check their saved JUnit results."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("targets", nargs="*", choices=[*TARGETS, "all"])
    parser.add_argument(
        "--verify-results",
        action="store_true",
        help=(
            "check existing JUnit reports for the selected targets "
            "independently of COCOTB_TEST_FILTER"
        ),
    )
    args = parser.parse_args()
    if not Path("/.dockerenv").exists():
        parser.error(
            "run in the frost image: ./scripts/frost.py run python3 tests/net10g/run.py"
        )
    selected = args.targets or ["all"]
    if "all" in selected:
        selected = list(TARGETS)
    if not selected:
        parser.error("no Ethernet targets")
    directory = Path(__file__).resolve().parent
    for target in selected:
        top, module, frame_limit = TARGETS[target]
        result = directory / "sim_build" / target / "results.xml"
        if args.verify_results:
            verify_result(target, result)
            continue
        command = [
            "make",
            f"TOPLEVEL={top}",
            f"COCOTB_TEST_MODULES={module}",
            f"SIM_BUILD=sim_build/{target}",
            f"COCOTB_RESULTS_FILE={result}",
        ]
        subprocess.run([*command, "clean"], cwd=directory, check=True)
        result.parent.mkdir(parents=True, exist_ok=True)
        result.unlink(missing_ok=True)
        environment = os.environ.copy()
        if target.endswith("_sram_macros"):
            environment["NET10G_SRAM_MACROS"] = "1"
        if frame_limit is not None:
            environment["NET10G_MAX_FRAME_BYTES"] = str(frame_limit)
        subprocess.run(command, cwd=directory, env=environment, check=True)
        verify_result(target, result, test_filter=environment.get("COCOTB_TEST_FILTER"))


if __name__ == "__main__":
    main()
