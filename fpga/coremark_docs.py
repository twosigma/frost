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

"""Publish a complete X3 CoreMark record and its two README views."""

import argparse
import importlib
from pathlib import Path
import re
import shlex
import textwrap

from fpga.coremark_results import (
    BASELINE,
    BOARD_CONFIG,
    ENVIRONMENTS,
    LINUX_LABELS,
    MODES,
    Measurement,
    Record,
    ddr_clock_mhz,
    gcc_version,
)

ROOT = Path(__file__).resolve().parents[1]
HEADLINE_START = "\nIt reaches "


def _section(text: str, start: str, end: str, body: str) -> str:
    """Replace a delimited block, failing before publication if it moved."""
    if text.count(start) != 1:
        raise ValueError(f"expected one CoreMark section starting with {start!r}")
    before, _, tail = text.partition(start)
    _, stop, after = tail.partition(end)
    if not stop:
        raise ValueError(f"missing end of CoreMark section: {end!r}")
    return before + start + body + stop + after


def _report_line(row: Measurement, ratio: str) -> str:
    """List benchmark options in addition to the flags printed by the port."""
    place = row.variant.split("-", 1)[0]
    if row.system is not None:
        memory = (
            f"DDR4 code, data and stack, {LINUX_LABELS[row.system]}, {ratio}:1 memory"
        )
    else:
        memory = {
            "bram": "On-chip code, data and stack, 1:1 memory",
            "ddr": f"DDR4 code, data and stack, MMU off, {ratio}:1 memory",
            "sv39": f"DDR4 code, data and stack, MMU on, {ratio}:1 memory",
        }[place]
    options = shlex.split(row.flags)
    for arg in row.extra_options():
        if not arg.startswith(
            (
                "-DUART_",
                "-DTOMASULO_",
                "-DMEM_LOCATION=",
                "-DFROST_",
                "-Wl,--defsym=__frost_ddr_usable_bytes=",
            )
        ):
            options.append(arg)
    return (
        f"CoreMark/MHz 1.0 : {row.coremark_per_mhz:.2f} / GCC {gcc_version(row.compiler)} "
        f"{shlex.join(options)} / {memory}, 1:1 cache"
    )


def _reports(rows: list[Measurement], ratio: str) -> str:
    """Give each table row its reporting line in the same order."""
    lines = "\n".join(_report_line(row, ratio) for row in rows)
    return f"""Each line gives the performance score, compiler options, memory placement
and clock ratios. It omits include paths (`-I`), linker scripts (`-T`), UART
and profiling counter settings, the CPU clock, capacity defines, the DDR
capacity symbol and the strings that the port prints about itself.

```text
{lines}
```"""


def _reference_settings(record: Record, iterations: str) -> str:
    """Recommend a divider only when both clocks match the X3 design."""
    rated = BOARD_CONFIG["x3"]["clock_freq"]
    ddr = ddr_clock_mhz("x3")
    build = importlib.import_module("fpga.build.build")
    for divider in build.CPU_CLOCK_DIV_CHOICES:
        if not record.same_clocks((rated // divider) / 1e6, ddr):
            continue
        if divider == 1:
            return f"""use the default X3 clocks and turn profiling
counters off. Leave `FROST_CPU_CLK_HZ` unset. {iterations}"""
        settings = f"""set the
[CPU clock divider](../../../fpga/README.md#divided-clock-builds) to {divider}
and turn profiling counters off. Export `FROST_CPU_CLK_HZ` with the
value printed for that build."""
        break
    else:
        settings = """use the CPU and DDR clocks in the
[record](scores.json) and turn profiling counters off.
Export `FROST_CPU_CLK_HZ` with that CPU clock in Hz."""
    return f"""{settings} {iterations}
At the default X3 clock only the on-chip thresholds apply."""


def _details(record: Record) -> str:
    """Give the full performance and validation figures for the on-chip build."""
    rows = {m.dataset: m for m in record.measurements if m.variant == "bram-pgo"}
    lines = [
        "Only the run with the performance data gives a CoreMark score.",
        "",
        "| Data set | `seedcrc` | Iterations | Iterations/s/MHz | Iterations/s | Cycles/iteration | Total ticks | Elapsed (s) |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for dataset in ("performance", "validation"):
        row = rows[dataset]
        assert row.ticks is not None
        lines.append(
            f"| {dataset.capitalize()} | `0x{row.crcs[0]}` | {row.iterations:,} | "
            f"{row.coremark_per_mhz:.2f} ({row.coremark_per_mhz:.6f}) | "
            f"{row.iterations / row.seconds:.6f} | {row.ticks / row.iterations:,.2f} | "
            f"{row.ticks:,} | {row.seconds:.3f} |"
        )
    return "\n".join(lines)


def _headline(ranked: list[Measurement]) -> str:
    """Lead the README with the highest score, then the highest on Linux."""
    best = ranked[0]
    place, mode = best.variant.split("-", 1)
    where = (
        f"on {LINUX_LABELS[best.system]}"
        if best.system is not None
        else ENVIRONMENTS[place].intro
    )
    text = (
        f"**{best.coremark_per_mhz:.2f} [CoreMark®/MHz](#coremark)** "
        f"{where} ({MODES[mode].intro})"
    )
    if place != "linux":
        linux = next(row for row in ranked if row.system is not None)
        assert linux.system is not None
        text += (
            f", and **{linux.coremark_per_mhz:.2f}** on {LINUX_LABELS[linux.system]}"
        )
    text += "."
    indent = " " * len(HEADLINE_START.rpartition("\n")[2])
    return textwrap.fill(
        text, 79, initial_indent=indent, break_long_words=False, break_on_hyphens=False
    )[len(indent) :]


def _check_guide_options(row: Measurement) -> None:
    """Require the stock code model, ISA extensions and tuning the guide names."""
    options = row.common_options() + row.extra_options()

    def last(prefix: str) -> str:
        return next(
            (option for option in reversed(options) if option.startswith(prefix)), ""
        )

    if (
        last("-mcmodel=") != "-mcmodel=medany"
        or last("-mabi=") != "-mabi=lp64d"
        or (row.variant.startswith("linux-") and "musl" not in row.compiler)
    ):
        raise ValueError(f"{row.variant} differs from the guide's description")
    extensions = last("-march=").split("_")[1:]
    if not all(
        any(re.fullmatch(ext + r"(?:\d+(?:p\d+)?)?", token) for token in extensions)
        for ext in ("zbc", "zbkc")
    ):
        raise ValueError(f"{row.variant} lacks the guide's Zbc and Zbkc options")
    if row.variant.endswith(("-tuned", "-pgo")):
        required = {
            "-mtune=": "-mtune=generic-ooo",
            "-fira-algorithm=": "-fira-algorithm=CB",
            "--param=max-inline-insns-auto=": "--param=max-inline-insns-auto=200",
        }
        toggles = ("unroll-loops", "selective-scheduling")
        if any(last(prefix) != value for prefix, value in required.items()) or any(
            next(
                (
                    option
                    for option in reversed(options)
                    if option in (f"-f{toggle}", f"-fno-{toggle}")
                ),
                "",
            )
            != f"-f{toggle}"
            for toggle in toggles
        ):
            raise ValueError(f"{row.variant} differs from the guide's tuning flags")


def _clock_note(record: Record) -> str:
    """State the clocks of a record that did not use the X3 defaults."""
    target = BOARD_CONFIG["x3"]["clock_freq"]
    ddr = ddr_clock_mhz("x3")
    if record.same_clocks(target / 1e6, ddr):
        return ""
    if record.same_clocks((target // 2) / 1e6, ddr):
        return (
            f" The CPU ran at half of its {target / 1e6:.0f} MHz target clock, "
            "where DDR is faster relative to the core."
        )
    return (
        f" The CPU clock was {record.cpu_mhz:.2f} MHz and the DDR4 clock "
        f"{record.ddr_mhz:.2f} MHz."
    )


def documents(record: Record, root: Path) -> dict[Path, str]:
    """Render the front page's headline and grid, and the guide's full results."""
    record.check_complete()
    if (record.board, record.vector) != ("x3", True):
        raise ValueError("the README requires an X3 record")
    for row in record.measurements:
        _check_guide_options(row)
    ranked = record.ranked()
    gcc = gcc_version(ranked[0].compiler)
    ratio = f"{record.ddr_mhz / record.cpu_mhz:.1f}"
    overview = textwrap.fill(
        f"The best of the {len(ranked)} scores is {ranked[0].coremark_per_mhz:.2f} "
        "CoreMark/MHz. Each is a single-threaded CoreMark® 1.0 run of at least ten "
        f"seconds on the X3, compiled with GCC {gcc}, and each program passed "
        "CoreMark's validation run. The hardware was built with [RVY](#rvy-cheri), "
        f"and the programs use integer pointers.{_clock_note(record)}",
        79,
        break_long_words=False,
        break_on_hyphens=False,
    )
    readme = root / "README.md"
    guide = root / BASELINE.with_name("README.md")
    summary = _section(
        readme.read_text(),
        HEADLINE_START,
        "\n\n",
        _headline(ranked),
    )
    summary = _section(
        summary,
        "## CoreMark®\n\n",
        "\n\nCoreMark is a registered trademark",
        f"""{overview}

{record.table(summary=True)}

The [CoreMark guide](sw/apps/coremark/README.md#benchmark-results) has the flags
and the full reporting lines.""",
    )
    counts = {row.iterations for row in record.measurements}
    if len(counts) == 1:
        count = counts.pop()
        example = f"The X3 record uses {count:,}."
        instruction = f"Use {count:,} iterations per data set."
    else:
        example = "The X3 iteration counts vary."
        instruction = "Check the count for each data set in the record."
    full = _section(
        guide.read_text(),
        "These examples use 30,000 iterations. ",
        "\nIncrease the count",
        example,
    )
    full = _section(
        full,
        "To match the X3 record, ",
        "\n\nFrom the repository root, run the first command",
        _reference_settings(record, instruction),
    )
    full = _section(
        full,
        "## Benchmark results\n\n",
        "\n\nHow it is compiled",
        f"""The [CoreMark® 1.0 record](scores.json) covers the complete CoreMark group
at FROST revision `{record.commit[:12]}` on the X3 (Alveo X3522PV).
All {len(ranked)} builds use the same hardware without the optional profiling
counters, one benchmark thread and GCC {gcc}.
The table sorts the scores by throughput on the performance data, divided by
the CPU clock in MHz. The last column gives the validation throughput on the
same scale. Each run lasts at least ten seconds and passes validation.

{record.table()}""",
    )
    full = _section(full, "The DDR4 memory clock is ", " times the core clock.", ratio)
    full = _section(
        full,
        "<!-- coremark-reports -->\n\n",
        "\n\n</details>",
        _reports(ranked, ratio),
    )
    full = _section(
        full,
        "The default build in on-chip memory in detail\n\n",
        "\n\n<!-- /coremark-details -->",
        _details(record),
    )
    return {readme: summary, guide: full}


def publish(path: Path, root: Path = ROOT) -> None:
    """Validate the input and both destinations before changing any file."""
    record = Record.read(path)
    if record.linux_system == "ubuntu" and record.image_sha256 is None:
        raise ValueError("publishing Ubuntu scores requires a full three-round record")
    result = documents(record, root)
    record.write(root / BASELINE, success=True)
    for document, text in result.items():
        document.write_text(text)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("record", type=Path)
    publish(parser.parse_args().record)
