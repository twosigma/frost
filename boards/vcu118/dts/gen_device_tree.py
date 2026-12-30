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

"""Generate the VCU118 device tree of each FROST build from one description.

The description is frost_vcu118.dts, the tree of the integer build (RVY off),
together with the VARIANTS table below, which says how each other build's
tree differs from it: the extensions it advertises, how much of the DDR4 its
memory node declares, and its model string. Nothing else about the board is
written twice.

  integer        RVY off. The output is frost_vcu118.dts itself, with its ISA
                 properties rendered again from the parsed extension list.
  purecap        RVY on, purecap only: frost_vcu118_purecap.dts.
  hybrid-linux   RVY on with Zyhybrid, booting the integer firmware and Linux.
                 Written on request only.
  hybrid-linux-vector
                 The same with the vector unit. Its base is the integer vector
                 build's tree, frost_vcu118_vector.dts, whose vector extensions
                 and rated clock it keeps. Written on request only; sw/uboot's
                 build_vector_dtb.py --rvy-hybrid gives the compiled tree the
                 ISA of another VLEN or vector setting.

A tree other than the integer one is written as an overlay: it includes
frost_vcu118.dts and gives the properties that differ again. dtc replaces a
property's value in place, so the compiled tree has the base's node and
property order.

A CheriBSD tree for the hybrid build is not generated: it must describe the
APLIC in direct delivery mode with no IMSIC nodes, and the shape of that
description has not been settled.

Usage:
  gen_device_tree.py --variant purecap            write to standard output
  gen_device_tree.py --variant purecap -o FILE    write FILE
  gen_device_tree.py --write                      rewrite the committed trees
  gen_device_tree.py --check                      fail if a committed tree is stale
  gen_device_tree.py --variant purecap --cpu-clock-hz 100000000 -o FILE
                                                  the tree for a slower CPU clock
"""

import argparse
import re
import sys
from dataclasses import dataclass, replace
from pathlib import Path

DTS_DIRECTORY = Path(__file__).resolve().parent
BASE_NAME = "frost_vcu118.dts"
VECTOR_BASE_NAME = "frost_vcu118_vector.dts"

# Svyrg is part of every RVY build and of no other (riscv_pkg::RVYSvyrg = RVY),
# so every RVY tree advertises "svyrg" once the Svyrg logic is in the design.
# Set this to True in the commit that merges that logic; nothing else changes.
SVYRG_RTL_MERGED = True

# The capability tag table takes the top 1/128 of the DDR4: one tag bit for
# each 16-byte granule. The core gives an access fault there, so the memory
# node of an RVY tree ends below it.
TAG_TABLE_FRACTION = 128


@dataclass(frozen=True)
class Variant:
    """How one build's tree differs from the integer tree.

    add names extensions with the extension each one follows in the list.
    base_name is the integer tree of the same build without RVY.
    """

    rvy: bool
    committed_name: str | None
    model: str | None = None
    remove: tuple[str, ...] = ()
    add: tuple[tuple[str, str], ...] = ()
    purpose: str = ""
    notes: tuple[str, ...] = ()
    base_name: str = BASE_NAME


VARIANTS: dict[str, Variant] = {
    "integer": Variant(rvy=False, committed_name=BASE_NAME),
    # RV64Y has no Zcd, so "c" becomes "zca" ("zcb" is already listed); the
    # purecap build has no pointer masking; "y" and "zylg" are the names of the
    # riscv-cheri specification. The names are a proposal: no kernel for this
    # specification version fixes them yet.
    "purecap": Variant(
        rvy=True,
        committed_name="frost_vcu118_purecap.dts",
        model="FROST RV64Y VCU118 (purecap, OpenSBI, U-Boot)",
        remove=("c", "ssnpm"),
        add=(("y", "d"), ("zca", "zbs"), ("zylg", "zkt")),
        purpose=(
            "FROST VCU118 device tree for the RVY purecap boot (boot ROM, FSBL, OpenSBI\n"
            "and U-Boot built with FROST_PURECAP=1)."
        ),
        notes=(
            '"c" is replaced by "zca" (RV64Y has',
            'no Zcd; Zcb is already listed), pointer masking ("ssnpm") is not',
            'offered, and "y" and "zylg" are added.',
        ),
    ),
    # Integer pointer mode keeps Zcd, so "c" stays and "zcd" is listed with it,
    # and has pointer masking ("ssnpm").
    "hybrid-linux": Variant(
        rvy=True,
        committed_name=None,
        model="FROST RV64Y VCU118 (hybrid, OpenSBI, U-Boot)",
        add=(
            ("y", "c"),
            ("zca", "zbs"),
            ("zcd", "zcb"),
            ("zylg", "zkt"),
            ("zyhybrid", "zylg"),
        ),
        purpose=(
            "FROST VCU118 device tree for the RVY hybrid build booting the integer\n"
            "firmware and Linux."
        ),
        notes=(
            '"y", "zylg" and "zyhybrid" are added, with "zca" and "zcd" beside "c"',
            "for integer pointer mode.",
        ),
    ),
}

VARIANTS["hybrid-linux-vector"] = replace(
    VARIANTS["hybrid-linux"],
    model="FROST RV64Y VCU118 Vector (hybrid, OpenSBI, U-Boot)",
    purpose=(
        "FROST VCU118 device tree for the RVY hybrid build with the vector unit,\n"
        "booting Linux."
    ),
    base_name=VECTOR_BASE_NAME,
)

# The extension that "svyrg" follows: the last of the base list.
SVYRG_AFTER = "svvptc"

ISA_BASE_PATTERN = re.compile(r'riscv,isa-base = "([^"]+)";')
ISA_PATTERN = re.compile(r'^(\t+)riscv,isa = "([^"]+)";$', re.M)
EXTENSIONS_PATTERN = re.compile(r"^(\t+)riscv,isa-extensions = ([^;]+);$", re.M)
MEMORY_PATTERN = re.compile(
    r"^\tmemory@([0-9a-f]+) \{\n(?:.*\n)*?"
    r"\t\treg = <0x([0-9a-f]{8}) 0x([0-9a-f]{8})\n"
    r"\t\t       0x([0-9a-f]{8}) 0x([0-9a-f]{8})>;",
    re.M,
)


class DescriptionError(Exception):
    """The base tree or a variant does not have the expected form."""


def parse_extension_lines(statement: str) -> list[list[str]]:
    """Return the extensions of a riscv,isa-extensions value, line by line."""
    lines = []
    for line in statement.split("\n"):
        names = re.findall(r'"([^"]+)"', line)
        if re.sub(r'"[^"]+"|[,\s]', "", line) or not names:
            raise DescriptionError(f"unexpected riscv,isa-extensions line: {line!r}")
        lines.append(names)
    return lines


def variant_extension_lines(
    base_lines: list[list[str]], variant: Variant, *, svyrg: bool | None = None
) -> list[list[str]]:
    """Apply a variant's additions and removals, keeping the base's line breaks.

    An addition follows the name it is anchored to, except that a single letter
    follows the last single letter of that line, so the riscv,isa letters stay
    in canonical order ("y" comes after "v").

    svyrg overrides SVYRG_RTL_MERGED; it has an effect on RVY variants only.
    """
    additions = list(variant.add)
    if variant.rvy and (SVYRG_RTL_MERGED if svyrg is None else svyrg):
        additions.append(("svyrg", SVYRG_AFTER))
    lines = [list(line) for line in base_lines]
    listed = {name for line in lines for name in line}
    for name, after in additions:
        if name in listed:
            raise DescriptionError(f"{name} is already listed")
        line = next((line for line in lines if after in line), None)
        if line is None:
            raise DescriptionError(f"{name} follows {after}, which is not listed")
        position = line.index(after) + 1
        if len(name) == 1:
            position = max(i for i, other in enumerate(line) if len(other) == 1) + 1
        line.insert(position, name)
        listed.add(name)
    for name in variant.remove:
        line = next((line for line in lines if name in line), None)
        if line is None:
            raise DescriptionError(f"{name} is removed but not listed")
        line.remove(name)
    return [line for line in lines if line]


def isa_string(isa_base: str, lines: list[list[str]]) -> str:
    """Return the riscv,isa string of an extension list.

    Single-letter extensions follow the base without a separator, the base's
    own letter left out; each longer name follows an underscore.
    """
    names = [name for line in lines for name in line]
    letters = "".join(n for n in names if len(n) == 1 and n != isa_base[-1])
    return "_".join([isa_base + letters, *(n for n in names if len(n) > 1)])


def render_extensions(indent: str, lines: list[list[str]]) -> str:
    """Return the riscv,isa-extensions property, one source line per list line."""
    rows = [", ".join(f'"{name}"' for name in line) for line in lines]
    return f"{indent}riscv,isa-extensions = " + f",\n{indent}\t".join(rows) + ";"


@dataclass(frozen=True)
class Base:
    """What the generator reads from the integer tree."""

    text: str
    isa_base: str
    isa_indent: str
    extension_lines: list[list[str]]
    memory_unit: str
    memory_base: int
    memory_size: int


def base_source(name: str) -> str:
    """Return the integer tree that a variant starts from."""
    return (DTS_DIRECTORY / VARIANTS[name].base_name).read_text()


def read_base(text: str) -> Base:
    """Parse the integer tree's ISA properties and memory node."""
    isa_base = ISA_BASE_PATTERN.search(text)
    isa = ISA_PATTERN.search(text)
    extensions = EXTENSIONS_PATTERN.search(text)
    memory = MEMORY_PATTERN.search(text)
    if not (isa_base and isa and extensions and memory):
        raise DescriptionError("base tree: ISA properties or memory node not found")
    lines = parse_extension_lines(extensions[2])
    if isa[2] != isa_string(isa_base[1], lines):
        raise DescriptionError("base tree: riscv,isa and riscv,isa-extensions differ")
    return Base(
        text=text,
        isa_base=isa_base[1],
        isa_indent=isa[1],
        extension_lines=lines,
        memory_unit=memory[1],
        memory_base=int(memory[2] + memory[3], 16),
        memory_size=int(memory[4] + memory[5], 16),
    )


def render_integer(base: Base) -> str:
    """Return the integer tree: the base with its ISA properties rendered again."""
    lines = variant_extension_lines(base.extension_lines, VARIANTS["integer"])
    text = ISA_PATTERN.sub(
        lambda m: f'{m[1]}riscv,isa = "{isa_string(base.isa_base, lines)}";',
        base.text,
        count=1,
    )
    return EXTENSIONS_PATTERN.sub(
        lambda m: render_extensions(m[1], lines), text, count=1
    )


def cells(value: int) -> str:
    """Return a 64-bit value as two 32-bit cells."""
    return f"0x{value >> 32:08x} 0x{value & 0xFFFFFFFF:08x}"


def render_overlay(base: Base, name: str, *, svyrg: bool | None = None) -> str:
    """Return the tree of an RVY variant as an overlay on the integer tree."""
    variant = VARIANTS[name]
    lines = variant_extension_lines(base.extension_lines, variant, svyrg=svyrg)
    with_svyrg = any("svyrg" in line for line in lines)
    table = base.memory_size // TAG_TABLE_FRACTION
    size = base.memory_size - table
    gib, mib = base.memory_size >> 30, table >> 20
    if base.memory_size != gib << 30 or table != mib << 20:
        raise DescriptionError("base tree: memory size is not a whole number of GiB")
    notes = list(variant.notes)
    if with_svyrg:
        notes[-1] = notes[-1].rstrip(".") + ";"
        notes.append('"svyrg" is added, as Svyrg is part of every RVY build.')
    note_text = "\n".join(f" *     {note}" for note in notes[1:])
    purpose = "\n".join(f" * {line}" for line in variant.purpose.split("\n"))
    return f"""// SPDX-License-Identifier: Apache-2.0
/*
 * Copyright (c) 2026 John Goodacre.
 *
 * GENERATED by gen_device_tree.py (variant "{name}"); do not edit. Change the
 * description there and run it with --write.
 *
{purpose} It is {variant.base_name} with:
 *
 *   - the memory node ending below the capability tag table, which takes the
 *     top 1/{TAG_TABLE_FRACTION} of the {gib} GiB DDR4 ({mib} MiB). U-Boot relocates itself to the
 *     top of the memory this node declares;
 *   - the ISA strings of the RVY build: {notes[0]}
{note_text}
 */

/include/ "{variant.base_name}"

/ {{
\tmodel = "{variant.model}";

\tcpus {{
\t\tcpu@0 {{
{base.isa_indent}riscv,isa = "{isa_string(base.isa_base, lines)}";
{render_extensions(base.isa_indent, lines)}
\t\t}};
\t}};

\tmemory@{base.memory_unit} {{
\t\treg = <{cells(base.memory_base)}
\t\t       {cells(size)}>; /* {gib} GiB DDR4 less the {mib} MiB tag table */
\t}};
}};
"""


def generate(
    name: str, base_text: str | None = None, *, svyrg: bool | None = None
) -> str:
    """Return the device tree source of one variant."""
    if name not in VARIANTS:
        raise DescriptionError(f"unknown variant {name!r}")
    if base_text is None:
        base_text = base_source(name)
    base = read_base(base_text)
    if not VARIANTS[name].rvy:
        return render_integer(base)
    return render_overlay(base, name, svyrg=svyrg)


# The base tree gives every clock as the board's rated CPU clock: the timer's
# timebase and the clock-frequency of the UART, both NICs and the SPI flash
# controller all count the CPU clock.
CPU_CLOCK_PATTERN = re.compile(
    r"^(\t+(?:timebase-frequency|clock-frequency) = )<(\d+)>;$", re.M
)


def with_cpu_clock(name: str, hz: int, base_text: str | None = None) -> str:
    """Return one variant's tree for a CPU clock other than the rated one.

    The tree is written whole, without /include/, so it compiles from any
    directory: the base tree with each CPU clock property set to ``hz``,
    followed for an RVY variant by that variant's overlay. It is written on
    request only (build.py --cpu-clock-hz), never committed.
    """
    if name not in VARIANTS:
        raise DescriptionError(f"unknown variant {name!r}")
    if base_text is None:
        base_text = base_source(name)
    found = CPU_CLOCK_PATTERN.findall(base_text)
    rated = {int(value) for _, value in found}
    if len(found) != 5 or len(rated) != 1:
        raise DescriptionError("base tree: expected five equal CPU clock properties")
    if not 0 < hz <= 0xFFFFFFFF:
        raise DescriptionError(f"CPU clock {hz} Hz does not fit one cell")
    rated_hz = rated.pop()
    base = generate("integer", base_text) if name == "integer" else base_text
    clocked = CPU_CLOCK_PATTERN.sub(lambda m: f"{m[1]}<{hz}>;", base)
    note = (
        f"/*\n * GENERATED by gen_device_tree.py --variant {name} --cpu-clock-hz {hz}:\n"
        f" * the {name} tree with the CPU clock at {hz} Hz instead of the rated\n"
        f" * {rated_hz} Hz (timebase and the UART, NIC and SPI clocks). Not committed.\n"
        " */\n"
    )
    if not VARIANTS[name].rvy:
        return note + clocked
    overlay = generate(name, base_text)
    base_name = VARIANTS[name].base_name
    include = f'/include/ "{base_name}"\n'
    if overlay.count(include) != 1:
        raise DescriptionError(f"variant {name!r} does not include {base_name} once")
    return note + clocked + "\n" + overlay.replace(include, "")


def advertised(name: str, *, svyrg: bool | None = None) -> tuple[str, list[str]]:
    """Return the riscv,isa string and the extension list of one variant."""
    base = read_base(base_source(name))
    lines = variant_extension_lines(base.extension_lines, VARIANTS[name], svyrg=svyrg)
    return isa_string(base.isa_base, lines), [n for line in lines for n in line]


def main() -> int:
    """Write one variant, or check or rewrite the committed trees."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--variant", choices=sorted(VARIANTS))
    parser.add_argument("-o", "--output", type=Path)
    parser.add_argument("--write", action="store_true", help="rewrite committed trees")
    parser.add_argument("--check", action="store_true", help="fail on a stale tree")
    parser.add_argument("--isa", action="store_true", help="print the ISA string only")
    parser.add_argument(
        "--cpu-clock-hz",
        type=int,
        metavar="HZ",
        help="write the variant's tree for this CPU clock (a bitstream built with "
        "build.py --cpu-clock-hz); the tree is whole, without /include/",
    )
    args = parser.parse_args()
    if args.cpu_clock_hz is not None and (args.write or args.check or args.isa):
        parser.error("--cpu-clock-hz writes one --variant; it is never committed")
    if args.write or args.check:
        stale = []
        for name, variant in VARIANTS.items():
            if variant.committed_name is None:
                continue
            path = DTS_DIRECTORY / variant.committed_name
            text = generate(name)
            if not path.exists() or path.read_text() != text:
                stale.append(variant.committed_name)
                if args.write:
                    path.write_text(text)
        if stale and args.check:
            print(f"stale: {', '.join(stale)}; run {Path(__file__).name} --write")
            return 1
        return 0
    if args.variant is None:
        parser.error("give --variant, --write or --check")
    if args.isa:
        print(advertised(args.variant)[0])
        return 0
    if args.cpu_clock_hz is not None:
        text = with_cpu_clock(args.variant, args.cpu_clock_hz)
    else:
        text = generate(args.variant)
    if args.output is None:
        sys.stdout.write(text)
    else:
        args.output.write_text(text)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except DescriptionError as error:
        sys.exit(f"gen_device_tree.py: {error}")
