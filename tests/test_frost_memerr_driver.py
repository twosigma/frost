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

"""Check frost_memerr's reporting, packaging and hardware interface.

DKMS and linux/debian_kernel.py build the same module. The driver's register
offsets and bits are the unit's (hw/rtl/cpu_and_mem/memory_error_unit.sv) and
the bare-metal header's (sw/lib/include/memory_error.h).
Replay captures at individual MMIO accesses in the probe and interrupt paths.
The slow tests run on the pinned RISC-V kernel under QEMU: the scrub worker,
and the interrupt handler with a software model of the unit.
"""

import errno
import importlib.util
import re
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DRIVER_DIR = REPO_ROOT / "linux" / "frost-memerr"
DRIVER_SOURCE = DRIVER_DIR / "frost_memerr.c"
DKMS_CONF = DRIVER_DIR / "dkms.conf"
KBUILD_MAKEFILE = DRIVER_DIR / "Makefile"
KCONFIG = DRIVER_DIR / "Kconfig"
DEBIAN_KERNEL = REPO_ROOT / "linux" / "debian_kernel.py"
BOARD_DIR = REPO_ROOT / "linux" / "buildroot-external" / "board" / "frost"
DT_BINDING = BOARD_DIR / "frost,memory-error.yaml"
PACKER = BOARD_DIR / "frost_boot_image.py"
UNIT_RTL = REPO_ROOT / "hw" / "rtl" / "cpu_and_mem" / "memory_error_unit.sv"
BARE_METAL_HEADER = REPO_ROOT / "sw" / "lib" / "include" / "memory_error.h"
SPDX = "SPDX-License-Identifier: GPL-2.0-only OR BSD-2-Clause"

# The driver's register names, the bare-metal header's, and the RTL's.
REGISTERS = {
    "CAPS": "CAPS",
    "STATUS": "STATUS",
    "IRQ_EN": "IRQ_EN",
    "CE_COUNT": "CE_COUNT",
    "UE_COUNT": "UE_COUNT",
    "AXI_RD_ERRS": "AXI_RD_ERRS",
    "AXI_WR_ERRS": "AXI_WR_ERRS",
    "CE_ADDR": "CE_ADDR",
    "UE_ADDR": "UE_ADDR",
    "AXI_ERR": "AXI_ERR",
    "ECC_POLLS": "ECC_POLLS",
}


def _dkms_conf() -> dict[str, str]:
    """Return dkms.conf's assignments (it is sourced by bash: KEY="value")."""
    values = {}
    for line in DKMS_CONF.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(r'([A-Z_]+(?:\[\d+\])?)="([^"$`\\]*)"', line)
        assert match is not None, f"dkms.conf: not a plain assignment: {line!r}"
        values[match.group(1)] = match.group(2)
    return values


def _driver_macro(name: str) -> str:
    matches = re.findall(rf'^{name}\("([^"]*)"\);$', DRIVER_SOURCE.read_text(), re.M)
    assert len(matches) == 1, f"{name}: {matches}"
    return matches[0]


def _defines(text: str, prefix: str) -> dict[str, int]:
    """Return the numeric #defines that start with prefix, by their suffix."""
    return {
        match.group(1): int(match.group(2), 0)
        for match in re.finditer(
            rf"^#define {prefix}([A-Z_0-9]+) (0x[0-9A-Fa-f]+|\d+)u?$", text, re.M
        )
    }


def _debian_kernel() -> ModuleType:
    """Import linux/debian_kernel.py by path (it is a script, not a package)."""
    spec = importlib.util.spec_from_file_location("debian_kernel", DEBIAN_KERNEL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_dkms_package_matches_the_driver() -> None:
    """dkms.conf builds frost_memerr.ko from this directory at MODULE_VERSION.

    DKMS skips a kernel that lacks one of the Kconfig dependencies, which
    BUILD_EXCLUSIVE_CONFIG repeats.
    """
    conf = _dkms_conf()
    assert conf["PACKAGE_VERSION"] == _driver_macro("MODULE_VERSION")
    assert conf["PACKAGE_NAME"] == DRIVER_DIR.name
    assert conf["BUILT_MODULE_NAME[0]"] == DRIVER_SOURCE.stem
    assert conf["DEST_MODULE_LOCATION[0]"].startswith(("/kernel", "/updates", "/extra"))
    depends = re.search(
        r"^config FROST_MEMERR\n(?:\t.*\n)*?\tdepends on (.+)$",
        KCONFIG.read_text(),
        re.M,
    )
    assert depends is not None
    assert conf["BUILD_EXCLUSIVE_CONFIG"].split() == [
        f"CONFIG_{symbol.strip()}" for symbol in depends.group(1).split("&&")
    ]


@pytest.mark.parametrize(
    ("args", "obj_m"),
    [
        (["CONFIG_FROST_MEMERR=m"], "frost_memerr.o"),
        ([], ""),
        (["KBUILD_EXTMOD=/usr/src/frost-memerr"], "frost_memerr.o"),
    ],
    ids=["in-tree-module", "not-selected", "external-module"],
)
def test_kbuild_makefile_serves_both_builds(args: list[str], obj_m: str) -> None:
    """In the kernel tree Kconfig selects the driver; out of tree it is a module."""
    printer = "\t@echo 'obj-m=$(obj-m)'\n"
    result = subprocess.run(
        ["make", "--no-print-directory", "-s", "-f", "-", *args],
        input=f"include {KBUILD_MAKEFILE}\n.PHONY: print-vars\nprint-vars:\n{printer}",
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == f"obj-m={obj_m}"


def test_driver_binds_the_device_tree_node() -> None:
    """The driver matches the compatible the binding documents and the packer emits."""
    source = DRIVER_SOURCE.read_text()
    table = re.search(
        r"of_device_id frost_memerr_of_match\[\] = \{(.*?)\n\};", source, re.S
    )
    assert table is not None
    assert re.findall(r'\.compatible = "([^"]+)"', table.group(1)) == [
        "frost,memory-error"
    ]
    assert "MODULE_DEVICE_TABLE(of, frost_memerr_of_match);" in source
    assert re.search(r"^    const: frost,memory-error$", DT_BINDING.read_text(), re.M)
    assert 'compatible = "frost,memory-error";' in PACKER.read_text()


def test_driver_license_and_build() -> None:
    """The license headers, and debian_kernel.py's entry for the module."""
    assert _driver_macro("MODULE_LICENSE") == "Dual BSD/GPL"
    assert DRIVER_SOURCE.read_text().splitlines()[0] == f"// {SPDX}"
    for path in (KCONFIG, KBUILD_MAKEFILE, DKMS_CONF):
        assert path.read_text().splitlines()[0] == f"# {SPDX}", path.name
    helper = _debian_kernel()
    assert helper.MEMERR.directory == DRIVER_DIR
    assert helper.MEMERR.name == DRIVER_SOURCE.stem
    assert helper.MEMERR in helper.DRIVERS


def test_register_map_matches_the_hardware() -> None:
    """The driver, the bare-metal header and the RTL's map agree.

    The RTL documents each offset in its header comment, as "0xNN NAME".
    """
    driver = _defines(DRIVER_SOURCE.read_text(), "MEMERR_")
    header = _defines(BARE_METAL_HEADER.read_text(), "MEMORY_ERROR_")
    rtl = {
        match.group(2): int(match.group(1), 16)
        for match in re.finditer(
            r"^ \*   (0x[0-9A-F]{2}) ([A-Z_]+) ", UNIT_RTL.read_text(), re.M
        )
    }
    for name, rtl_name in REGISTERS.items():
        assert driver[name] == header[name] == rtl[rtl_name], name
    # STATUS and IRQ_EN bits.
    status = re.search(
        r"0x04 STATUS +W1C +bit 0 CE, bit 1 UE, bit 2 AXI read error,\s+\*\s+"
        r"bit 3 AXI write error, bit 4 new CE_ADDR, bit 5\s+\*\s+new UE_ADDR",
        UNIT_RTL.read_text(),
    )
    assert status is not None
    assert "#define MEMERR_CE BIT(0)" in DRIVER_SOURCE.read_text()
    assert "#define MEMERR_UE BIT(1)" in DRIVER_SOURCE.read_text()
    assert "#define MEMERR_AXI_RD BIT(2)" in DRIVER_SOURCE.read_text()
    assert "#define MEMERR_AXI_WR BIT(3)" in DRIVER_SOURCE.read_text()
    assert "#define MEMERR_CE_ADDR_NEW BIT(4)" in DRIVER_SOURCE.read_text()
    assert "#define MEMERR_UE_ADDR_NEW BIT(5)" in DRIVER_SOURCE.read_text()
    assert "#define MEMORY_ERROR_CE_ADDR_NEW (1u << 4)" in BARE_METAL_HEADER.read_text()
    assert "#define MEMORY_ERROR_UE_ADDR_NEW (1u << 5)" in BARE_METAL_HEADER.read_text()
    assert "#define MEMORY_ERROR_APLIC_SOURCE 5u" in BARE_METAL_HEADER.read_text()


def test_sysfs_attributes_are_documented() -> None:
    """The public sysfs table includes every hardware and software counter."""
    source = DRIVER_SOURCE.read_text()
    attrs = set(re.findall(r"&dev_attr_(\w+)\.attr,", source))
    readme = (DRIVER_DIR / "README.md").read_text()
    table = readme.split("| Attribute | Contents |", 1)[1].split("\n\n", 1)[0]
    documented = {
        name
        for row in table.splitlines()
        if row.startswith("|")
        for name in re.findall(r"`(\w+)`", row.split("|")[1])
    }
    assert attrs == documented
    assert {"scrubbed_lines", "scrub_skipped", "patrol_lines", "patrol_passes"} <= attrs


def test_scrub_line_size_matches_the_ddr_port() -> None:
    """The scrubber must cover one whole line at FROST's DDR port."""
    driver = _defines(DRIVER_SOURCE.read_text(), "MEMERR_")
    frost = (REPO_ROOT / "hw/rtl/frost.sv").read_text()
    size = re.search(r"parameter int unsigned L2_LINE_BYTES = (\d+),", frost)
    assert size is not None
    assert driver["LINE_BYTES"] == int(size.group(1))


def _build_replay(driver: str, directory: Path) -> Callable[..., list[str]]:
    """Compile the driver's paths with the MMIO, kernel log and workqueue fixture.

    Probe must mask the device and exclude IRQ dispatch while acknowledging STATUS.
    """

    def section(start: str, end: str) -> str:
        pos = driver.index(start)
        return driver[pos : driver.index(end, pos)]

    fixture = Path(__file__).parent / "fixtures" / "memerr_mmio.c.in"
    program = fixture.read_text().replace(
        "@REGISTERS_AND_STATE@",
        section("#define MEMERR_CAPS ", "struct memerr_ram_check"),
    )
    program = program.replace(
        "@QUEUE_AND_REPORTING@",
        section("static void frost_memerr_queue_scrub", "static int memerr_count_ram")
        + section(
            "DEFINE_SHOW_ATTRIBUTE(memerr_selftest);", "static ssize_t memerr_show32"
        ),
    )
    program = program.replace(
        "@PROBE@",
        section("static void frost_memerr_stop", "static const struct of_device_id"),
    )
    binary = directory / "driver"
    subprocess.run(
        ["cc", "-std=gnu11", "-Wall", "-Werror", "-x", "c", "-", "-o", str(binary)],
        input=program,
        text=True,
        check=True,
    )

    def run(
        entry: str,
        event: str,
        first: int = 0x180000040,
        *captures: tuple[str, int],
    ) -> list[str]:
        args = [str(binary), entry, event, str(first)]
        for when, addr in captures:
            args.extend([when, str(addr)])
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        return result.stdout.splitlines()

    return run


@pytest.fixture(scope="module")
def replay(tmp_path_factory: pytest.TempPathFactory) -> Callable[..., list[str]]:
    """Return a function that replays one scenario and returns the log."""
    return _build_replay(DRIVER_SOURCE.read_text(), tmp_path_factory.mktemp("memerr"))


@pytest.mark.parametrize("entry", ["irq", "probe"])
@pytest.mark.parametrize("address", ["different", "same"])
@pytest.mark.parametrize(
    "event", ["before-sample", "before-clear", "on-clear", "after-clear", "log"]
)
def test_ce_capture_across_ack(
    replay: Callable[..., list[str]], entry: str, address: str, event: str
) -> None:
    """A pending second capture belongs to the next IRQ, even at the same address."""
    a = 0x180000040
    b = a if address == "same" else 0x280000080
    lines = replay(entry, "ce", a, (event, b))
    pending = event in ("on-clear", "after-clear", "log")
    if event == "before-sample":
        expected = [b]  # A was overwritten before the first read.
    elif event == "before-clear" and a == b:
        expected = [a]  # No change in either the address or the sticky bit.
    else:
        expected = [a, b]
    assert [line for line in lines if line.startswith("queue ")] == [
        f"queue {addr:#x}" for addr in expected
    ]
    assert lines.count("schedule") == len(expected)
    assert [
        line
        for line in lines
        if line.startswith("warn corrected memory error captured")
    ] == [f"warn corrected memory error captured at {addr:#x}" for addr in expected]
    assert [line for line in lines if line.startswith("pending")] == [
        "pending 17" if pending else "pending 0",
        "pending 0",
        "pending 0",
        "pending 0",
    ]
    if pending:
        assert lines[: lines.index("pending 17")].count("schedule") == 1
    deltas = [
        int(line.split()[1]) for line in lines if " corrected memory errors" in line
    ]
    assert deltas == ([1, 1] if event == "log" else [2])
    assert [line for line in lines if line.startswith("clear ")] == ["clear 17"] * (
        2 if pending else 1
    )


CE_A, CE_B, CE_C = 0x84000040, 0x84000080, 0x840000C0


def _ce_report(addr: int) -> list[str]:
    return [
        f"warn corrected memory error captured at {addr:#x}",
        f"queue {addr:#x}",
        "schedule",
    ]


@pytest.mark.parametrize("entry", ["irq", "probe"])
@pytest.mark.parametrize(
    ("second", "third", "next_lines"),
    [
        (("before-clear", CE_B), ("after-readback", CE_C), [CE_B, CE_C]),
        (("on-clear", CE_B), ("next-irq", CE_C), [CE_B, CE_C]),
        (("after-clear", CE_B), ("next-irq", CE_A), [CE_B, CE_A]),
        (("before-clear", CE_B), ("after-readback", CE_B), [CE_B]),
        (("before-clear", CE_A), ("after-readback", CE_C), [CE_C]),
        (("before-clear", CE_B), ("on-clear", CE_C), [CE_C]),  # B never read.
    ],
)
def test_ce_readback_across_overwrite(
    replay: Callable[..., list[str]],
    entry: str,
    second: tuple[str, int],
    third: tuple[str, int],
    next_lines: list[int],
) -> None:
    """Keep a distinct readback even if the pending bit outlives its address."""
    lines = replay(entry, "ce", CE_A, second, third)
    late = third[0] == "next-irq"
    count = 2 if late else 3
    assert lines == [
        "clear 17",
        f"warn {count} corrected memory errors ({count} so far)",
        *_ce_report(CE_A),
        "pending 17",
        "clear 17",
        *(["warn 1 corrected memory errors (3 so far)"] if late else []),
        *(line for addr in next_lines for line in _ce_report(addr)),
        "pending 0",
        "pending 0",
        "pending 0",
    ]


@pytest.mark.parametrize("entry", ["irq", "probe"])
def test_ce_after_drain(replay: Callable[..., list[str]], entry: str) -> None:
    """A later CE must not requeue the saved address after its IRQ drained it."""
    lines = replay(entry, "ce", CE_A, ("on-clear", CE_B), ("after-drain", CE_C))
    assert lines == [
        "clear 17",
        "warn 2 corrected memory errors (2 so far)",
        *_ce_report(CE_A),
        "pending 17",
        "clear 17",
        *_ce_report(CE_B),
        "pending 0",
        "clear 17",
        "warn 1 corrected memory errors (3 so far)",
        *_ce_report(CE_C),
        "pending 0",
        "pending 0",
    ]


@pytest.mark.parametrize(
    "event", ["mixed", "muted", "ce-limit", "address-only", "full"]
)
def test_ce_readback_reporting(replay: Callable[..., list[str]], event: str) -> None:
    """Address ownership is independent of counts, UE, rate limits and FIFO space."""
    lines = replay("irq", event, CE_A, ("before-clear", CE_B), ("after-readback", CE_C))
    mask = 16 if event == "address-only" else 17
    pending = mask | 34 if event == "mixed" else mask
    assert [s for s in lines if s.startswith(("clear ", "pending "))] == [
        f"clear {mask}",
        f"pending {pending}",
        f"clear {pending}",
        "pending 0",
        "pending 0",
        "pending 0",
    ]
    addresses = [CE_A, CE_B, CE_C]
    accepted = [CE_A] if event == "full" else addresses
    assert [s for s in lines if s.startswith("queue ")] == [
        f"queue {addr:#x}" for addr in accepted
    ]
    assert lines.count("schedule") == len(accepted)
    assert [s for s in lines if s.startswith(("full ", "skipped "))] == (
        [f"full {CE_B:#x}", "skipped 1", f"full {CE_C:#x}", "skipped 2"]
        if event == "full"
        else []
    )
    if event == "muted":
        assert not any(s.startswith("warn ") for s in lines)
    else:
        assert [
            s for s in lines if s.startswith("warn corrected memory error captured")
        ] == [_ce_report(addr)[0] for addr in addresses]
    if event == "mixed":
        assert [s for s in lines if s.startswith("crit ")] == [
            "crit uncorrectable memory error (1 so far)",
            "crit uncorrectable memory error captured at 0x280000080",
        ]
    if event == "ce-limit":
        assert [s for s in lines if "saturated" in s] == [
            "warn at least 4294967295 corrected memory errors (4294967295 so far, saturated)",
            "warn corrected memory error (counter saturated)",
        ]
    if event == "address-only":
        assert not any("corrected memory errors" in s for s in lines)


def test_continuous_captures_leave_an_interrupt_pending(
    replay: Callable[..., list[str]],
) -> None:
    """One acknowledgement per entry bounds work under continuous captures."""
    lines = replay("probe", "continuous")
    assert lines.count("pending 17") == 4
    assert lines.count("clear 17") == 4
    assert [line for line in lines if line.startswith("queue")] == [
        f"queue {0x180000040 + 64 * i:#x}" for i in range(4)
    ]


def test_probe_action_failure(replay: Callable[..., list[str]]) -> None:
    """A failed cleanup registration leaves the IRQ disabled and the CE pending."""
    assert replay("probe", "action-failure") == ["pending 17"]


def test_remove_excludes_late_irq(replay: Callable[..., list[str]]) -> None:
    """A pending interrupt must not enqueue a scrub after cancellation."""
    assert replay("probe", "remove") == ["pending 17"]


def test_remove_with_ce_readback(replay: Callable[..., list[str]]) -> None:
    """Removal accounts for a deferred scrub without clearing the pending report."""
    assert replay(
        "probe",
        "remove-pending",
        CE_A,
        ("before-clear", CE_B),
        ("after-readback", CE_C),
    ) == [
        "clear 17",
        "warn 3 corrected memory errors (3 so far)",
        *_ce_report(CE_A),
        "pending 17",
        "skipped 1",
        "stopped 17",
    ]


def test_muted_warning_still_queues_a_scrub(replay: Callable[..., list[str]]) -> None:
    """A rate-limited message must not suppress the scrub."""
    lines = replay("irq", "muted")
    assert lines[:4] == ["clear 17", "queue 0x180000040", "schedule", "pending 0"]


def test_ue_capture_and_unsampled_status(replay: Callable[..., list[str]]) -> None:
    """Keep the original UE address and leave a newly asserted kind alone."""
    lines = replay("irq", "ue")
    assert [line.split()[-1] for line in lines if "captured at" in line] == [
        "0x180000040",
        "0x280000080",
    ]
    assert "pending 34" in lines and "schedule" not in lines
    lines = replay("irq", "new-kind")
    assert "pending 2" in lines
    assert any("address not captured" in line for line in lines)


@pytest.mark.parametrize("entry", ["irq", "probe"])
def test_axi_id_is_independent_of_count_samples(
    replay: Callable[..., list[str]], entry: str
) -> None:
    """A write with a different ID arrives after both count reads."""
    lines = replay(entry, "axi")
    assert "pending 8" in lines
    first = lines.index("pending 8")
    assert [line for line in lines[:first] if "error responses" in line] == [
        "err 1 DDR read error responses (1 so far)"
    ]
    assert [line for line in lines[first:] if "error responses" in line] == [
        "err 1 DDR write error responses (1 so far)"
    ]
    assert (
        "err latest AXI error (independent sample): write, response 3, id 19"
        in lines[:first]
    )
    assert lines[-1] == "pending 0"


def test_probe_keeps_counts_without_stale_addresses(
    replay: Callable[..., list[str]],
) -> None:
    """Reload sees counters that survived earlier clears, without replaying addresses."""
    lines = replay("probe", "history")
    assert "warn 7 corrected memory errors (7 so far)" in lines
    assert "err 3 DDR read error responses (3 so far)" in lines
    assert lines.count("pending 0") == 4 and "schedule" not in lines


@pytest.mark.parametrize("bit", range(4), ids=["ce", "ue", "read", "write"])
def test_saturated_counts_still_report_sticky_errors(
    replay: Callable[..., list[str]], bit: int
) -> None:
    """Check the last visible increase and another event after saturation."""
    lines = replay("probe", "saturate", bit)
    assert lines.count("pending 0") == 4
    startup, limit, repeat, quiet, _ = "\n".join(lines).split("pending 0")
    kinds = ("corrected memory", "uncorrectable memory", "DDR read", "DDR write")
    for index, label in enumerate(kinds):
        assert label in startup
        [last_delta] = [line for line in limit.splitlines() if label in line]
        assert "saturated" in last_delta
        if index != 1:  # UE reports its total, the other kinds also report deltas.
            assert "at least 1 " in last_delta
        assert (label in repeat) == (index == bit)
    assert "saturated" in repeat and "unlimited" not in repeat
    assert "0 DDR" not in repeat and "0 corrected" not in repeat
    assert not quiet.strip()


def _refused_read_report(total: int, count: int = 1) -> list[str]:
    """Return what one interrupt for refused reads does. The mask comes first."""
    return [
        "enable 17",
        "clear 4",
        *([f"err {count} DDR read error responses ({total} so far)"] if count else []),
        "err latest AXI error (independent sample): read, response 2, id 7",
        "unmask in 10 ms",
    ]


REFUSED_LOAD = [*_refused_read_report(1), "load fault after 1 interrupts"]


def test_refused_load_reaches_its_fault(replay: Callable[..., list[str]]) -> None:
    """The delayed work enables the kinds, and the load's second error is reported."""
    assert replay("masked", "fault") == [
        *REFUSED_LOAD,
        "pending 4",
        "enable 63",
        *_refused_read_report(2),
        "enable 63",
    ]


def test_refused_load_without_the_mask(tmp_path: Path) -> None:
    """A handler that only clears STATUS returns to a load that interrupts again."""
    mask = (
        "\tif (status & MEMERR_FAULT)\n"
        "\t\twritel(MEMERR_ALL & ~MEMERR_FAULT, me->base + MEMERR_IRQ_EN);\n"
    )
    driver = DRIVER_SOURCE.read_text()
    assert driver.count(mask) == 1
    lines = _build_replay(driver.replace(mask, ""), tmp_path)("masked", "fault")
    assert lines[-1] == "no load fault"
    assert lines.count("clear 4") == 1001


def test_corrected_error_while_masked(replay: Callable[..., list[str]]) -> None:
    """A corrected error is logged and scrubbed at once. The masked kind stays pending."""
    assert replay("masked", "ce", CE_A) == [
        *REFUSED_LOAD,
        "clear 17",
        "warn 1 corrected memory errors (1 so far)",
        *_ce_report(CE_A),
        *_refused_read_report(2)[2:4],
        "pending 4",
        "enable 63",
        *_refused_read_report(2, 0),
        "enable 63",
    ]


def test_remove_while_masked(replay: Callable[..., list[str]]) -> None:
    """Removal leaves the unit masked, even if the delayed work has started."""
    assert replay("masked", "stop") == [
        *REFUSED_LOAD,
        "pending 4",
        "enable 0",
        "enable 63",
        "enable 0",
        "stopped 4",
    ]


def test_reload_while_masked(replay: Callable[..., list[str]]) -> None:
    """The next probe reports the pending error and enables every kind."""
    lines = replay("masked", "stop-and-start")
    assert lines[lines.index("stopped 4") + 1 :] == [
        "enable 0",
        "clear 4",
        *_refused_read_report(2, 2)[2:4],
        "enable 63",
        *_refused_read_report(3),
        "load fault after 1 interrupts",
        "enable 63",
        *_refused_read_report(4),
        "enable 63",
    ]


def test_handler_and_removal_on_two_cpus(replay: Callable[..., list[str]]) -> None:
    """Removal can start before any of the handler's register accesses.

    The fixture checks that it leaves no work and no enabled kind behind.
    """
    lines = replay("masked", "handler-and-stop")
    left = [line for line in lines if line.startswith("stopped ")]
    # The handler's second access reads IRQ_EN. Once that is masked, the error
    # is left to the next probe.
    assert len(left) > 10
    assert left == ["stopped 4"] * 2 + ["stopped 0"] * (len(left) - 2)


def test_handler_and_delayed_work_on_two_cpus(
    replay: Callable[..., list[str]],
) -> None:
    """The work can enable the kinds before any access of a corrected error's handler.

    The fixture checks that every error is reported and every kind enabled.
    """
    lines = replay("masked", "handler-and-work", CE_A)
    orders = lines.count("load fault after 1 interrupts")
    assert orders > 10
    assert [line for line in lines if line.startswith("queue ")] == [
        f"queue {CE_A + 64 * i:#x}" for i in range(orders)
    ]
    assert [line for line in lines if line in ("clear 21", "clear 17")] == [
        "clear 21"
    ] * 2 + ["clear 17"] * (orders - 2)


def test_scrub_amo_uses_exception_table_recovery() -> None:
    """The scrub word helper guards amoadd.d directly with _ASM_EXTABLE."""
    source = DRIVER_SOURCE.read_text()
    helper = re.search(
        r"static int memerr_scrub_word\(u64 \*word\)\n\{(.*?)\n\}", source, re.S
    )
    assert helper is not None
    body = helper.group(1)
    assert "amoadd.d zero, zero," in body
    assert "_ASM_EXTABLE(" in body
    assert "atomic64_add(0," not in source


def test_scrub_cleans_line_with_zicbom_before_unmap() -> None:
    """The temporary mapping covers both the AMOs and guarded DDR writeback."""
    source = DRIVER_SOURCE.read_text()
    block = source[source.index("static int memerr_clean_block(") :]
    block, line = block.split("static int memerr_clean_line(")
    line, scrub = line.split("static int frost_memerr_scrub_line(")
    assert "CBO_CLEAN(a0)" in block and "_ASM_EXTABLE(1b, 3b)" in block
    assert "(-EFAULT)" in block
    assert "IS_ENABLED(CONFIG_RISCV_ISA_ZICBOM)" in line
    assert "riscv_isa_extension_available(NULL, ZICBOM)" in line
    assert "riscv_cbom_block_size" in line
    assert line.index("memerr_clean_block(") < line.index("mb();")
    assert (
        scrub.index("memerr_scrub_word(")
        < scrub.index("if (!err)\n\t\terr = memerr_clean_line(words);")
        < scrub.index("vunmap(mapping)")
        < scrub.index("atomic64_inc(&me->scrubbed_lines)")
    )


def _boot_with_module(directory: Path, name: str) -> str:
    """Load tests/fixtures/<name>.c.in in the pinned kernel and return its log.

    build_module stages a single translation unit, so the driver's text goes
    into the fixture. The fixture replaces the driver's registration.
    """
    kernel = _debian_kernel()
    driver = replace(kernel.MEMERR, directory=directory, name=name)
    fixture = REPO_ROOT / "tests" / "fixtures" / f"{name}.c.in"
    (directory / f"{name}.c").write_text(
        fixture.read_text().replace(
            '#include "frost_memerr.c"', DRIVER_SOURCE.read_text()
        )
    )
    (directory / "Makefile").write_text(f"obj-m := {name}.o\n")
    module = kernel.build_module(driver=driver)

    # A minimal initramfs just loads the fixture and powers down.
    init = directory / "init"
    subprocess.run(
        [kernel.cross_prefix() + "gcc", "-static", "-x", "c", "-", "-o", init],
        input=r"""
#include <fcntl.h>
#include <sys/reboot.h>
#include <sys/syscall.h>
#include <unistd.h>

int main(void)
{
    syscall(SYS_finit_module, open("/test.ko", O_RDONLY), "", 0);
    return reboot(RB_POWER_OFF);
}
""",
        text=True,
        check=True,
    )
    archive = directory / "initramfs.cpio"
    archive.write_bytes(
        kernel.cpio_entry("init", 0o100755, init.read_bytes(), ino=1)
        + kernel.cpio_entry("test.ko", 0o100644, module.read_bytes(), ino=2)
        + kernel.cpio_entry("TRAILER!!!", 0)
    )
    boot = subprocess.run(
        [
            "qemu-system-riscv64",
            "-M",
            "virt",
            "-cpu",
            "rv64,zicbom=true,cbom_blocksize=64",
            "-m",
            "512M",
            "-smp",
            "2",
            "-nographic",
            "-no-reboot",
            "-kernel",
            kernel.kernel_image(),
            "-initrd",
            archive,
            "-append",
            "console=ttyS0 oops=panic panic=1",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=120,
    )
    log = boot.stdout
    assert boot.returncode == 0, log[-3000:]
    assert not re.search(r"Oops|Kernel panic|BUG:|WARNING:", log), log[-3000:]
    return log


@pytest.mark.slow
def test_scrub_recovers_from_amo_access_fault(tmp_path: Path) -> None:
    """Recover a CBO page fault and AMO access faults, then race a writer."""
    log = _boot_with_module(tmp_path, "frost_memerr_scrub")
    assert "FROST_SCRUB_PASS" in log, log[-3000:]
    reports = re.findall(r"scrub failed at line (0x[0-9a-f]+) \((-?\d+)\)", log)
    assert [int(code) for _, code in reports] == [-errno.EFAULT, -errno.EFAULT]
    queued, manual = (int(addr, 16) for addr, _ in reports)
    line_bytes = _defines(DRIVER_SOURCE.read_text(), "MEMERR_")["LINE_BYTES"]
    assert queued % line_bytes == 0 and manual == queued + line_bytes


@pytest.mark.slow
def test_refused_reads_under_linux(tmp_path: Path) -> None:
    """Each read reaches its fault, also while the driver is removed and bound again."""
    log = _boot_with_module(tmp_path, "frost_memerr_irq")
    assert "FROST_MEMERR_IRQ_PASS" in log, log[-3000:]
