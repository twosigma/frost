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


"""Check that the program reaches every listed form in the formal input domain."""

from pathlib import Path
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "verif"))
from cocotb_tests.cpu_structs import RS_ISSUE_FIELDS
from cocotb_tests.integration.operand_forms import Instruction
from cocotb_tests.integration.test_operand_timing import _image
from cocotb_tests.tomasulo.fu_shims.fp_shim_interface import _parse_instr_op_enum

FORMAL = Path(__file__).resolve().parents[1] / "formal"
FAST_PYTHON_WEIGHT = 206.0
FAST_PYTHON_SHARDABLE = True


def _read_command(bench: str, task: str) -> str:
    """Use the safety task's sources and parameters, including the real FP lanes."""
    sby = (FORMAL / f"{bench}.sby").read_text()
    manifest = {
        Path(x).name: (FORMAL / x).resolve()
        for x in sby.split("[files]")[-1].splitlines()
        if x.endswith(".sv")
    }
    (line,) = [
        x.split(": ", 1)[1]
        for x in sby.splitlines()
        if x.startswith(f"{task}: read_slang ")
    ]
    return " ".join(str(manifest.get(x, x)) for x in line.split())


def _vector_fields(insn: Instruction) -> str:
    """Keep only the instruction selector, including subcodes in operand fields."""
    mask = [(31, 26), (14, 12), (6, 0)]
    if insn.word & 127 == 0x77:
        mask.append((25, 25))
        if insn.word >> 26 in (0x28, 0x29):
            mask.append((19, 15))
    elif insn.name == "vmv.s.x":
        mask.append((25, 20))
    elif insn.name.startswith(("vsext.", "vzext.")):
        mask.append((19, 15))
    elif insn.name.endswith(".mm") or insn.name.startswith(
        ("vadc.", "vmadc.", "vsbc.", "vmsbc.")
    ):
        mask.append((25, 25))
    return " ".join(
        f"-set insn[{hi}:{lo}] {(insn.word >> lo) & ((1 << (hi - lo + 1)) - 1)}"
        for hi, lo in mask
    )


def _turn_assumptions_into_goals(bench: str, task: str, ports: str) -> str:
    """Test the real assumptions on one issue clock with free input pins."""
    read = _read_command(bench, task)
    pins = " ".join(f"w:{x}" for x in ("started", "rst", *ports.split()))
    return f"""{read}
hierarchy -top {bench}_formal
script {FORMAL}/free_undefined.ys
chformal -assert -cover -remove
chformal -assume -assume2assert
chformal -lower
setattr -unset keep
cutpoint {pins}
setattr -set keep 1 {pins}
opt_clean -purge
select -assert-min 1 t:$assert
"""


def _check(tmp_path: Path, yosys: str) -> None:
    ys = tmp_path / "domain.ys"
    ys.write_text(yosys)
    r = subprocess.run(
        ["yosys", "-s", ys],
        cwd=tmp_path,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=180,
    )
    assert not r.returncode, r.stdout[-2300:]


@pytest.mark.parametrize(
    "task", ["alu", "alu_hint", "mul", "mul_direct", "mul_full", "mul_direct_full"]
)
def test_scalar_proof_inputs(tmp_path: Path, task: str) -> None:
    """Leave the ALU operation free. Check every multiply encoding by operation."""
    yosys = _turn_assumptions_into_goals("zkt_scalar", task, "control")
    sat = "sat -prove-asserts -set started 1 -set rst 0"
    if task.startswith("alu"):
        yosys += f"{sat} -verify\n"
    else:
        _, insns = _image()
        names = {i.scalar_op for i in insns if i.path == "mul"}
        assert len(names) == 7
        # All register, immediate and data bits remain free.
        fields = dict(RS_ISSUE_FIELDS)
        offset = 0
        for name, width in reversed(RS_ISSUE_FIELDS):
            if name == "op":
                break
            offset += width
        sat += f" -set control[{offset + fields['op'] - 1}:{offset}]"
        codes = _parse_instr_op_enum()
        yosys += f"{sat} {codes['DIVU']} -falsify\n"
        for name in sorted(names | {"CLMULR"}):
            yosys += f"log Checking {name}\n{sat} {codes[name]} -verify\n"
    _check(tmp_path, yosys)


@pytest.mark.parametrize("width", [128, 256, 512])
@pytest.mark.parametrize(
    "task, path",
    [("int", "pop_int_exec"), ("crypto", "pop_crypto_exec"), ("slide", "pop_fp_exec")],
)
def test_vector_proof_inputs(tmp_path: Path, width: int, task: str, path: str) -> None:
    """No form routed to a restricted executor may be excluded by its assumptions."""
    _, ops = _image()
    forms = {i.name: i for i in ops if i.path == path}
    assert forms
    yosys = _turn_assumptions_into_goals(
        "zvkt_exec", f"{task}{width}", "valid idle insn"
    )
    # Allow stream replacement as well as a fresh issue. The FP slide
    # model issues only on idle and proves idle equivalent to ready.
    sat = "sat -prove-asserts -set started 1 -set rst 0 -set valid 1"
    if task == "slide":
        sat += " -set idle 3"
    # An all-zero word has the wrong opcode for every executor.
    yosys += f"{sat} -falsify -set insn 0\n"
    for name, insn in sorted(forms.items()):
        yosys += f"log Checking {name}\n{sat} -verify {_vector_fields(insn)}\n"
    _check(tmp_path, yosys)


def test_inventory() -> None:
    """The disassembled forms must occur at their offsets in the actual binary."""
    image, ops = _image()
    assert all(
        int.from_bytes(
            image[i.offset : i.offset + (2 if i.word & 3 != 3 else 4)], "little"
        )
        == i.word
        for i in ops
    )
