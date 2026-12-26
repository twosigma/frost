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
from pathlib import Path
import shlex

from fpga.coremark_results import BASELINE, Measurement, Record, gcc_version

ROOT = Path(__file__).resolve().parents[1]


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
    memory = {
        "bram": "On-chip code, data and stack, 1:1 memory",
        "ddr": f"DDR4 code, data and stack, MMU off, {ratio}:1 memory",
        "sv39": f"DDR4 code, data and stack, MMU on, {ratio}:1 memory",
        "linux": f"DDR4 code, data and stack, Debian Linux, {ratio}:1 memory",
    }[place]
    options = shlex.split(row.flags)
    extra = iter(shlex.split(row.extra_flags))
    for arg in extra:
        if arg in ("-I", "-T"):
            next(extra)
        elif not arg.startswith(
            (
                "-I",
                "-T",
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


def _details(record: Record) -> str:
    """Keep the two long-run measurements distinct from the simulation."""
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


def documents(record: Record, root: Path) -> dict[Path, str]:
    """Render every result, including the comparisons outside the tables."""
    record.check_complete()
    if (record.board, record.vector) != ("x3", True):
        raise ValueError("the README requires an X3 record")
    for row in record.measurements:
        if "-mcmodel=medany" not in shlex.split(row.flags) or (
            row.variant.startswith("linux-") and "musl" not in row.compiler
        ):
            raise ValueError(f"{row.variant} differs from the guide's description")
    ranked = record.ranked()
    gcc = gcc_version(ranked[0].compiler)
    ratio = f"{record.ddr_mhz / record.cpu_mhz:.1f}"
    scores = {row.variant: row.coremark_per_mhz for row in ranked}
    plain, compressed = scores["linux-o3"], scores["linux-o3-rvc"]
    span = " to ".join(sorted({f"{plain:.2f}", f"{compressed:.2f}"}, key=float))
    best = max(scores[f"{place}-pgo"] for place in ("bram", "ddr", "sv39"))
    readme = root / "README.md"
    guide = root / BASELINE.with_name("README.md")
    summary = _section(
        readme.read_text(),
        "[CoreMark®](#coremark) scores\n",
        "\n\n",
        f"{span} CoreMark/MHz with plain `-O3` under Linux and up to "
        f"{best:.2f} with a\nCoreMark profile on bare metal.",
    )
    summary = _section(
        summary,
        "## CoreMark\n\n",
        " Both builds run from DDR",
        f"""{record.table(summary=True)}

These are single-threaded CoreMark® 1.0 scores on one X3 hardware build, all
compiled with GCC {gcc}, without compressed instructions unless the row says
so. For an optimized Linux application, the closest comparison is {compressed:.2f} if it
uses compressed instructions and {plain:.2f} if it does not.""",
    )
    full = _section(
        guide.read_text(),
        "## Benchmark results\n\n",
        "\n\nHow it is compiled",
        f"""The [CoreMark® 1.0 record](scores.json) covers one complete run of the
regression on the X3 (Alveo X3522PV). All {len(ranked)} builds use the same hardware
without the optional profiling counters, one benchmark thread and GCC {gcc}.
The table sorts the scores by throughput on the performance data, divided by
the CPU clock in MHz. The last column gives the validation throughput on the
same scale. Each run lasts at least ten seconds and passes validation.

{record.table()}""",
    )
    full = _section(full, "The DDR4 memory clock is ", " times the core clock.", ratio)
    reports = "\n".join(_report_line(row, ratio) for row in ranked)
    full = _section(
        full,
        "<!-- coremark-reports -->\n",
        "\n</details>",
        f"\n```text\n{reports}\n```\n",
    )
    full = _section(
        full,
        "The default build in on-chip memory in detail\n\n",
        "\n\nThe single-iteration Verilator",
        _details(record),
    )
    return {readme: summary, guide: full}


def publish(path: Path, root: Path = ROOT) -> None:
    """Validate the input and both destinations before changing any file."""
    record = Record.read(path)
    result = documents(record, root)
    record.write(root / BASELINE, success=True)
    for document, text in result.items():
        document.write_text(text)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("record", type=Path)
    publish(parser.parse_args().record)
