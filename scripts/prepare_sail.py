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

"""Compose the TestRIG Sail model from two pinned public source archives.

The comparison runs in Integer Pointer Mode with the reset ddc. Import the
Alliance's register representation, compressed bounds, permissions, instruction
mappings and execute clauses into the upstream simulator that supplies RVFI-DII,
the vector extensions and the platform model. All edits are to a build tree.
"""

import sys
from pathlib import Path


def rewrite(source: str, old: str, new: str, expected: int = 1) -> str:
    """Check the pinned number of occurrences before editing upstream code."""
    found = source.count(old)
    if found != expected:
        raise ValueError(f"expected {expected} occurrences of {old!r}, found {found}")
    return source.replace(old, new)


def replace(path: Path, old: str, new: str) -> None:
    """Fail the image build on a missing or ambiguous integration point."""
    path.write_text(rewrite(path.read_text(), old, new))


def marker_index(source: str, marker: str) -> int:
    """Locate a single unambiguous boundary in a pinned source file."""
    if source.count(marker) != 1:
        raise ValueError(f"expected exactly one {marker!r}")
    return source.index(marker)


def section(source: str, start: str, stop: str) -> str:
    """Preserve an upstream block up to the next named declaration."""
    first = marker_index(source, start)
    last = marker_index(source, stop)
    if last <= first:
        raise ValueError(f"expected {start!r} before {stop!r}")
    return source[first:last]


def registers(model: Path, alliance: Path) -> None:
    """Share the entire register file. Integer writes install null metadata."""
    types = [
        "cheri_types",
        "cheri_prelude_64",
        "cheri_prelude_128",
        "cheri_prelude_xlen",
        "cheri_cap_common",
        "cheri_reg_type",
    ]
    # Sail 0.20 uses bits(1) for a bit.
    source = "\n".join((alliance / f"{name}.sail").read_text() for name in types)
    source = rewrite(source, "bool_bits(", "bool_bit(", expected=26)
    source = rewrite(source, "meta, [LE]", "meta, LE")
    (model / "core/reg_type.sail").write_text(source)
    regs = model / "core/regs.sail"
    for number in range(1, 32):
        declaration = f"register x{number:<2} : regtype"
        replace(regs, declaration, declaration + " = zero_reg")
    replace(
        regs,
        "function rX (Regno(r) : regno) -> xlenbits",
        "function rY (Regno(r) : regno) -> regtype",
    )
    replace(regs, "  regval_from_reg(v)\n}", "  v\n}")
    replace(
        regs,
        """function wX (Regno(r) : regno, in_v : xlenbits) -> unit = {
  let v = regval_into_reg(in_v);""",
        "function wY (Regno(r) : regno, v : regtype) -> unit = {",
    )
    replace(
        regs,
        "xreg_write_callback(Regidx(to_bits(r)), in_v)\n}",
        """xreg_write_callback(Regidx(to_bits(r)), regval_from_reg(v))
}

function rX(r : regno) -> xlenbits = regval_from_reg(rY(r))
function wX(r : regno, v : xlenbits) -> unit = wY(r, regval_into_reg(v))

function rY_bits(Regidx(i) : regidx) -> regtype = rY(Regno(unsigned(i)))
function wY_bits(Regidx(i) : regidx, v : regtype) -> unit = wY(Regno(unsigned(i)), v)
overload Y = {rY_bits, wY_bits, rY, wY}""",
    )


def instructions(model: Path, alliance: Path) -> None:
    """Take register operations, excluding changes of execution mode and memory."""
    source = (alliance / "cheri_insts.sail").read_text()
    clauses = (
        section(
            source,
            "union clause instruction = YPERMR",
            "union clause instruction = YMODESW",
        )
        + section(source, "union clause instruction = YADD :", "enum CapAccessType")
        + section(source, "/* Two arg */", "/* Loads and stores */")
    )
    header = source[: marker_index(source, "/* Capability versions")]
    clauses = rewrite(clauses, "bool_to_bits(", "bool_to_bit(", expected=3)
    clauses = rewrite(clauses, "bool_bits(", "bool_bit(")
    (model / "extensions/I/y_insts.sail").write_text(header + clauses)
    replace(
        model / "riscv.sail_project",
        "extensions/I/base_insts.sail,",
        "extensions/I/base_insts.sail,\n        extensions/I/y_insts.sail,",
    )


def csrs(model: Path) -> None:
    """Expose the hybrid CSR fields and the initial unbounded authority."""
    extensions = model / "core/extensions.sail"
    replace(
        extensions,
        "// Vector Operations\n",
        """enum clause extension = Ext_Y
mapping clause extensionName = Ext_Y <-> "y"
function clause hartSupports(Ext_Y) = xlen == 64
function clause currentlyEnabled(Ext_Y) = hartSupports(Ext_Y)
enum clause extension = Ext_Zyhybrid
mapping clause extensionName = Ext_Zyhybrid <-> "zyhybrid"
function clause hartSupports(Ext_Zyhybrid) = xlen == 64
function clause currentlyEnabled(Ext_Zyhybrid) = hartSupports(Ext_Zyhybrid)
// Vector Operations
""",
    )
    replace(extensions, "  Ext_V,\n  Ext_H,", "  Ext_V,\n  Ext_H,\n  Ext_Y,")
    replace(extensions, "  Ext_Zvl65536b,", "  Ext_Zvl65536b,\n  Ext_Zyhybrid,")
    replace(
        model / "sys/sys_control.sail",
        "  misa[X]   = bool_to_bit(plat_has_non_standard_extensions);",
        """  misa[X]   = bool_to_bit(plat_has_non_standard_extensions);
  misa[Y]   = bool_to_bit(hartSupports(Ext_Y));""",
    )
    # RVY allocates exception codes 32 through 36. Allow precisely those
    # additional bits in the platform's delegation mask. The normal CSR
    # write path already applies that mask.
    replace(
        model / "postlude/validate_config.sail",
        "if (medelegation.bits & reserved_exception_mask()) != zeros() then {",
        """let y_exceptions : bits(64) = if hartSupports(Ext_Y) then 0x0000_001F_0000_0000 else zeros();
    if (medelegation.bits & reserved_exception_mask() & ~(y_exceptions)) != zeros() then {""",
    )
    regs = model / "core/sys_regs.sail"
    for name in ("MEnvcfg", "SEnvcfg"):
        header = f"bitfield {name} : bits(64) = {{"
        replace(regs, header, header + "\n  Y      : 9,")
        update = f"let v = Mk_{name}(v);\n  [o with"
        replace(regs, update, update + "\n    Y = if xlen == 64 then v[Y] else 0b0,")
    stateen = model / "extensions/Stateen/stateen_regs.sail"
    for name, width in (("Mstateen0", 64), ("Sstateen0", 32)):
        header = f"bitfield {name} : bits({width}) = {{"
        replace(stateen, header, header + "\n  TIDC : 3,")
        field = f"legalize_csr_bit({name.lower()}_fcsr,"
        line = next(line for line in stateen.read_text().splitlines() if field in line)
        replace(
            stateen, line, "    TIDC = if xlen == 64 then v[TIDC] else 0b0,\n" + line
        )
    with regs.open("a") as output:
        output.write("""
function cheri_registers_enabled() -> bool = misa[Y] == 0b1 & (match cur_privilege {
  Machine => true,
  Supervisor => menvcfg[Y] == 0b1,
  User => menvcfg[Y] == 0b1 & read_senvcfg()[Y] == 0b1,
  _ => false,
})
""")
    # The corpus reads ddc and derives capabilities in general registers.
    # Never silently compare an access under an authority we did not model.
    replace(
        model / "extensions/Zicsr/zicsr_insts.sail",
        "  match check_CSR_result(csr, cur_privilege, access_type) {",
        """  if csr == 0x03f & cheri_registers_enabled() then {
    assert(access_type == CSRRead, "TestRIG requires the reset ddc");
    csr_read_callback(csr, root_cap.address);
    Y(rd) = root_cap;
    RETIRE_SUCCESS
  } else match check_CSR_result(csr, cur_privilege, access_type) {""",
    )


def prepare(upstream: Path, alliance: Path) -> None:
    """Add RV64Y register behavior to a fresh copy of the upstream tree."""
    model = upstream / "model"
    cheri = alliance / "model/cheri"
    registers(model, cheri)
    instructions(model, cheri)
    csrs(model)
    replace(
        upstream / "c_emulator/sail_riscv_version.cpp.in",
        'return "@sail_riscv_release_version@";',
        'return "@sail_riscv_release_version@-frost-rvy";',
    )


if __name__ == "__main__":
    prepare(Path(sys.argv[1]), Path(sys.argv[2]))
