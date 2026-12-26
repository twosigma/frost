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

"""Run explicitly owned CI pytest nodes and require one real pass per ID."""

import argparse
from collections import Counter
from pathlib import Path

import pytest


AXIL_CHECKER_VIOLATIONS = (
    "aw.valid",
    "aw.addr",
    "aw.prot",
    "w.valid",
    "w.data",
    "w.strb",
    "b.valid",
    "b.resp",
    "ar.valid",
    "ar.addr",
    "ar.prot",
    "r.valid",
    "r.data",
    "r.resp",
)

NEGATIVE_PROBES = {
    "frost_unlisted_signal_probe": (
        "test_unlisted_signal_probe_fails_with_clear_message",
    ),
    "frost_deliberate_assertion_violation": (
        "test_deliberate_assertion_violation_fires_in_selective_flow",
    ),
    "device_shield_stall_probe": ("test_device_shield_stall_trips_the_shield_check",),
    "completion_owner_drop_debug": (
        "test_completion_owner_catches_dropped_dispatch[debug]",
    ),
    "completion_owner_drop_step": (
        "test_completion_owner_catches_dropped_dispatch[step]",
    ),
    "axil_checker_violation": tuple(
        f"test_axil_checker_rejects_held_change[{pin}]"
        for pin in AXIL_CHECKER_VIOLATIONS
    ),
}

GROUPS = {
    "axi-four-state": [
        f"tests/test_axi_checker_negative.py::test_axi_monitor[four_state_unknown_{case}]"
        for case in (
            "unstrobed_wdata",
            "strobed_wdata",
            "active_rdata",
            "wlast",
            "awcache",
            "awready",
            "bresp",
            "rlast",
        )
    ],
    "negative": [
        f"tests/test_frost_signal_visibility.py::{case}"
        for cases in NEGATIVE_PROBES.values()
        for case in cases
    ],
    "reference": [
        f"tests/test_vector_legality_reference.py::test_{kind}_legality_reference[{width}]"
        for kind in ("integer", "fp", "crypto")
        for width in (128, 256, 512)
    ]
    + [
        f"tests/test_riscv_vector_tests.py::test_complete_rtl_inventory[{width}]"
        for width in (128, 256, 512)
    ],
    "controls": [
        "tests/test_riscv_vector_tests.py::test_native_parity_and_corrupt_check",
        "tests/test_riscv_vector_tests.py::test_native_rejects_modified_rtl",
    ],
    "dependencies": [
        "tests/test_coremark_build.py::test_refused_profile[sw.elf]",
        "tests/test_coremark_build.py::test_refused_profile[linux]",
        *(
            f"tests/test_coremark_regression.py::test_static_linux_install[{mode}]"
            for mode in ("pgo", "tuned", "o3", "o3-rvc")
        ),
        "tests/test_software_debug_profiles.py::test_custom_backends_rebuild_on_debug_profile_changes[coremark_pro]",
        "tests/test_riscv_vector_tests.py::test_frost_image_equivalence_and_bounds",
        "tests/test_arch_compliance.py::test_optional_vector_suite_matches_references",
        "tests/test_arch_compliance.py::test_ddr_misaligned_references",
        *(
            f"tests/test_arch_compliance.py::test_arch_compliance_ci_coverage[{tier}]"
            for tier in ("bram", "ddr")
        ),
        *(
            f"tests/test_riscv_tests.py::test_riscv_tests_ci_coverage[{tier}]"
            for tier in ("bram-p", "ddr-p", "ddr-v")
        ),
        *(
            f"tests/test_riscv_benchmark_checks.py::test_benchmark_rejects_corruption[{case}]"
            for case in (
                "dhrystone-Int_Glob++;",
                "dhrystone-Arr_1_Glob[38]++;",
                "dhrystone-Arr_2_Glob[8][7]++;",
                "dhrystone-Ptr_Glob->Ptr_Comp = Ptr_Glob;",
                "dhrystone-Next_Ptr_Glob->variant.var_1.Str_Comp[29]++;",
                "dhrystone-Str_1_Loc[30] = '!';",
                "dhrystone-Int_2_Loc++;",
                "qsort-qsort",
                "rsort-rsort",
                "median-untouched",
                "multiply-untouched",
                "multiply-miss first product",
                "multiply-stuck instret",
                "vvadd-untouched",
                "spmv-untouched",
                "mm-nan",
                "mm-zero matrix",
            )
        ),
    ],
    "kernel": [
        "tests/test_hw_regression_linux_stage.py::test_the_banner_of_the_pinned_kernel_reads_as_the_pin",
    ],
}


class Passes:
    """Skips, expected failures and collection alone cannot satisfy a required node."""

    def __init__(self) -> None:
        """Start with no successful calls."""
        self.ids: list[str] = []
        self.collected: list[str] = []
        self.skipped: list[str] = []

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        """Record the selected cases for suites run by file."""
        self.collected = [item.nodeid for item in session.items]

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        """Track skips from any phase and actual call passes."""
        if report.skipped:
            self.skipped.append(report.nodeid)
        elif (
            report.when == "call" and report.passed and not hasattr(report, "wasxfail")
        ):
            self.ids.append(report.nodeid)


def main() -> int:
    """Resolve one CI group and compare its required and passed nodes."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("group", choices=[*GROUPS, "bridge"])
    group = parser.parse_args().group
    if group == "bridge":
        paths = ["tools/vscode-frost/test/test_serial_bridge.py"]
    else:
        paths = GROUPS[group]
    if group == "dependencies":
        from test_arch_compliance import SUITE_ROOT
        from test_riscv_tests import ISA_DIR

        for directory in (SUITE_ROOT, ISA_DIR):
            if not directory.is_dir():
                raise SystemExit(f"Missing required suite: {directory}")
    if Path.cwd() != Path(__file__).resolve().parents[1]:
        raise SystemExit("Run from the repository root")
    passes = Passes()
    status = pytest.main(["-v", "-rs", *paths], plugins=[passes])
    if status:
        return int(status)
    required = passes.collected if group == "bridge" else paths
    if (
        not required
        or len(set(required)) != len(required)
        or passes.skipped
        or Counter(passes.ids) != Counter(required)
    ):
        raise SystemExit(
            f"Required {required}, passed {passes.ids}, skipped {passes.skipped}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
