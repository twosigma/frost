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

"""Compare vector arithmetic legality with Spike across registers and every vtype.

Run in the frost image with ``python3 tests/test_vector_legality_reference.py``
(``--forms fp`` for floating point, ``--forms crypto`` for Zvbc, AES, SHA-2 and GHASH).
The comparison calls the installed reference instruction implementations and
the RTL decoder and dispatch legality module (vec_arith_legality). It does not
copy the reference's formulas.
The sweep requests four elements for OP-VE and one otherwise, with vstart zero.
The crypto forms are also swept over other lengths and nonzero vstart values,
with the ROB head's element-group bounds check on the RTL side. Check the
OP-V and OP-VE control spaces against reference match masks and the
instruction tables. Also check all vector load and store control fields.
Spike omits the general source/source EEW reservation, so the comparator
checks that specification rule separately and reports its cases separately.
An independent integer sweep checks five register layouts at vl=0 across
every register triple and mask setting. Its counts are separate from Spike.
"""

import argparse
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import suite_guard

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "hw" / "sim" / "vector_reference"
HEADERS = Path("/usr/local/include/riscv")


# Each form list and the extensions the reference needs for it.
FORM_SETS = {
    "integer": ("integer_forms.json", "_zvbb"),
    "fp": ("fp_forms.json", "_zfh_zvfh"),
    "crypto": ("crypto_forms.json", "_zvbc_zvkg_zvkned_zvknhb"),
}


def build(build_dir: Path, form_set: str = "integer", vlen: int = 256) -> Path:
    """Build the RTL comparator and link the installed reference library."""
    build_dir.mkdir(parents=True, exist_ok=True)
    form_file, extensions = FORM_SETS[form_set]
    forms = json.loads((SOURCE / form_file).read_text())
    declarations = [
        "#include <riscv/encoding.h>",
        f'static const char isa_extensions[] = "{extensions}";',
    ]
    # OP-V decode spans all three form sets. The table uses match and mask
    # constants only, so a binary still links the selected execution set.
    # The greater-than vector/vector spellings are aliases for less-than
    # with exchanged sources, with no distinct instruction bits.
    aliases = {"vmsgt.vv": "vmslt.vv", "vmsgtu.vv": "vmsltu.vv"}
    names: set[str] = set()
    for filename, _ in FORM_SETS.values():
        names.update(json.loads((SOURCE / filename).read_text()))
    names.difference_update(aliases)
    fixed = [name.upper().replace(".", "_") for name in sorted(names)]
    masks = [f"{{MATCH_{name}, MASK_{name}}}" for name in fixed]
    declarations.append(
        "static const struct { uint32_t match, mask; } op_v[] = {\n"
        + ",\n".join(masks)
        + "\n};"
    )
    entries = []
    for form in forms:
        canonical = aliases.get(form, form)
        name = canonical.replace(".", "_")
        symbol = "fast_rv64i_" + name
        declarations.append(f"extern reg_t {symbol}(processor_t *, insn_t, reg_t);")
        entries.append(
            f'{{"{form}", MATCH_{name.upper()}, MASK_{name.upper()}, {symbol}}}'
        )
    (build_dir / "forms.h").write_text(
        "\n".join(declarations)
        + "\nstruct Form { const char *name; uint32_t match, mask; insn_func_t execute; };\n"
        + "const Form forms[] = {\n"
        + ",\n".join(entries)
        + "\n};\n"
    )
    command = [
        "verilator",
        "--cc",
        "--exe",
        "--build",
        "-j",
        str(min(16, int(os.environ.get("NUMBER_OF_CPU_CORES", "4")))),
        "--top-module",
        "vec_legality_reference",
        f"-GVLEN={vlen}",
        *suite_guard.BASE_RVV_ARGS,
        "--Mdir",
        str(build_dir / "obj"),
        "-CFLAGS",
        f"-std=c++17 -I{build_dir} -I/usr/local/include",
        "-LDFLAGS",
        "-L/usr/local/lib -Wl,-rpath,/usr/local/lib -lriscv",
        str(ROOT / "hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv"),
        str(ROOT / "hw/rtl/cpu_and_mem/cpu/id_stage/instr_decoder.sv"),
        str(ROOT / "hw/rtl/cpu_and_mem/cpu/vector/vec_arith_legality.sv"),
        str(SOURCE / "vec_legality_reference.sv"),
        str(SOURCE / "legality.cpp"),
    ]
    with (build_dir / "build.log").open("w") as log:
        result = subprocess.run(
            command, stdout=log, stderr=subprocess.STDOUT, timeout=600, check=False
        )
    assert result.returncode == 0, f"comparator build failed: {build_dir / 'build.log'}"
    return build_dir / "obj" / "Vvec_legality_reference"


def compare(binary: Path, vlen: int, output: Path, *, negative: bool = False) -> None:
    """Run a bounded sweep and require the expected comparison outcome."""
    command = [str(binary), str(vlen)] + (["negative"] if negative else [])
    with output.open("w") as log:
        result = subprocess.run(
            command, stdout=log, stderr=subprocess.STDOUT, timeout=1200, check=False
        )
    text = output.read_text()
    if negative:
        assert result.returncode == 1 and "MISMATCH" in text
    else:
        assert result.returncode == 0 and "TOTAL " in text and "mismatches=0" in text, (
            f"legality comparison failed: {output}"
        )


@pytest.mark.slow
@pytest.mark.skipif(
    not HEADERS.is_dir() or shutil.which("verilator") is None,
    reason="needs the frost image's reference headers and Verilator",
)
@pytest.mark.parametrize("vlen", (128, 256, 512))
def test_integer_legality_reference(tmp_path: Path, vlen: int) -> None:
    """Compare each integer form at matching RTL and reference lengths."""
    binary = build(tmp_path / f"v{vlen}", "integer", vlen)
    log = tmp_path / f"legality_integer_{vlen}.log"
    compare(binary, vlen, log)
    assert log.read_text().count("EMPTY op=") == 5
    if vlen == 128:
        compare(binary, vlen, tmp_path / "negative_integer.log", negative=True)
        mismatch = subprocess.run(
            [str(binary), "256"], capture_output=True, text=True, timeout=30
        )
        assert mismatch.returncode == 2 and "VLEN mismatch" in mismatch.stderr


@pytest.mark.slow
@pytest.mark.skipif(
    not HEADERS.is_dir() or shutil.which("verilator") is None,
    reason="needs the frost image's reference headers and Verilator",
)
@pytest.mark.parametrize("vlen", (128, 256, 512))
def test_fp_legality_reference(tmp_path: Path, vlen: int) -> None:
    """Compare each fp form at matching RTL and reference lengths."""
    binary = build(tmp_path / f"v{vlen}", "fp", vlen)
    compare(binary, vlen, tmp_path / f"legality_fp_{vlen}.log")
    if vlen == 128:
        compare(binary, vlen, tmp_path / "negative_fp.log", negative=True)
        mismatch = subprocess.run(
            [str(binary), "256"], capture_output=True, text=True, timeout=30
        )
        assert mismatch.returncode == 2 and "VLEN mismatch" in mismatch.stderr


@pytest.mark.slow
@pytest.mark.skipif(
    not HEADERS.is_dir() or shutil.which("verilator") is None,
    reason="needs the frost image's reference headers and Verilator",
)
@pytest.mark.parametrize("vlen", (128, 256, 512))
def test_crypto_legality_reference(tmp_path: Path, vlen: int) -> None:
    """Compare the crypto forms with the reference configured for the same group capacity."""
    binary = build(tmp_path, "crypto", vlen)
    log = tmp_path / f"legality_crypto_{vlen}.log"
    compare(binary, vlen, log)
    text = log.read_text()
    assert "OP-V accepted=663746 checked=1048576 errors=0" in text
    assert "VMEM accepted=12502 checked=32768" in text
    assert "OP-VE accepted=202 checked=36606" in text
    if vlen == 128:
        compare(binary, vlen, tmp_path / "negative_crypto.log", negative=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vlen", type=int, choices=(128, 256, 512), default=256)
    parser.add_argument(
        "--build-dir", type=Path, default=Path(".pytest_cache/vector_legality")
    )
    parser.add_argument("--negative-control", action="store_true")
    parser.add_argument("--forms", choices=sorted(FORM_SETS), default="integer")
    args = parser.parse_args()
    build_path = args.build_dir.resolve() / args.forms / f"v{args.vlen}"
    executable = build(build_path, args.forms, args.vlen)
    compare(
        executable,
        args.vlen,
        build_path / f"legality_{args.vlen}.log",
        negative=args.negative_control,
    )
