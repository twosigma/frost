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


"""Expected operand timing paths from the ISA form and assembled word."""

from pathlib import Path
import re
import subprocess
from typing import NamedTuple


class Instruction(NamedTuple):
    """One disassembled instruction with its byte offset in the test image."""

    offset: int
    word: int
    name: str
    path: str

    @property
    def scalar_op(self) -> str:
        """Operation in the issue packet, after compressed expansion."""
        assert self.path in {"alu", "mul"}
        expansion = {
            "c.nop": "addi",
            "c.mv": "add",
            "c.not": "xori",
            "c.zext.b": "andi",
        }
        name = expansion.get(self.name, self.name.removeprefix("c."))
        return name.upper().replace(".", "_")


def _forms(names: str, suffixes: str) -> set[str]:
    return {f"{n}.{s}" for n in names.split() for s in suffixes.split()}


# Keep the inventory independent of the assembly loops. The C extension
# expands before execution. C.MUL is the only compressed product here.
_ALU = set(
    """
    lui auipc addi slti sltiu xori ori andi slli srli srai
    add sub sll slt sltu xor srl sra or and
    addiw slliw srliw sraiw addw subw sllw srlw sraw
    c.nop c.addi c.addiw c.lui c.srli c.srai c.andi c.sub c.xor c.or c.and
    c.subw c.addw c.slli c.mv c.add c.not c.zext.b
    rol ror rori rolw rorw roriw andn orn xnor
    pack packh packw brev8 rev8 xperm4 xperm8 czero.eqz czero.nez
""".split()
)
_MUL = set("mul mulh mulhsu mulhu mulw c.mul clmul clmulh".split())
_GROUP = (
    _forms("vbrev vbrev8 vrev8 vclz vctz vcpop vmv1r vmv2r vmv4r vmv8r", "v")
    | _forms("vandn vrol vsub vmslt vmsltu", "vv vx")
    | _forms(
        "vror vwsll vadd vmseq vmsne vmsle vmsleu vand vor vxor vsll vsrl vsra",
        "vv vx vi",
    )
    | _forms("vrsub vmsgt vmsgtu", "vx vi")
    | _forms("vwadd vwaddu vwsub vwsubu", "vv vx wv wx")
    | _forms("vnsrl vnsra", "wv wx wi")
    | _forms("vmv.v", "v x i")
    | _forms("vmerge", "vvm vxm vim")
)
_INT = (
    _forms("vadc vmadc", "vvm vxm vim")
    | _forms("vsbc vmsbc", "vvm vxm")
    | _forms("vmadc vmsbc", "vv vx")
    | _forms("vsext vzext", "vf2 vf4 vf8")
    | _forms("vmand vmnand vmandn vmxor vmor vmnor vmorn vmxnor", "mm")
    | _forms("vmul vmulh vmulhu vmulhsu vwmul vwmulu vwmulsu", "vv vx")
    | _forms("vmacc vmadd vnmsac vnmsub vwmacc vwmaccu vwmaccsu", "vv vx")
    | _forms("vslideup vslidedown", "vx vi")
    | _forms("vrgather", "vv vx vi")
    | {
        "vmv.s.x",
        "vmadc.vi",
        "vwmaccus.vx",
        "vrgatherei16.vv",
        "vslide1up.vx",
        "vslide1down.vx",
    }
)
_CRYPTO = (
    _forms("vclmul vclmulh", "vv vx")
    | _forms("vaesdf vaesdm vaesef vaesem", "vv vs")
    | _forms("vsha2ms vsha2ch vsha2cl vghsh vgmul", "vv")
    | {"vaesz.vs", "vaeskf1.vi", "vaeskf2.vi"}
)
_PATHS = {
    "alu": _ALU,
    "mul": _MUL,
    "pop_grp": _GROUP,
    "pop_int_exec": _INT,
    "pop_crypto_exec": _CRYPTO,
    "pop_fp_exec": {"vfslide1up.vf", "vfslide1down.vf"},
    "ov_accept": {"vmv.x.s"},
}


def disassemble(obj: Path) -> list[Instruction]:
    """Require every covered form. Leave out setup and the stop sequence."""
    paths = {name: path for path, names in _PATHS.items() for name in names}
    assert len(_ALU) + len(_MUL) == 72 + 2
    assert len(paths) == 72 + 2 + 169 + 16
    dump = subprocess.check_output(
        ["riscv64-linux-objdump", "-d", "-M", "no-aliases", obj], text=True, timeout=30
    )
    found = []
    entries = re.findall(r"^\s*([\da-f]+):\s+([\da-f]+)\s+(\S+)", dump, re.MULTILINE)
    for addr, bits, op in entries:
        off, word = int(addr, 16), int(bits, 16)
        # Without aliases objdump spells C.NOP as c.addi zero,0.
        name = "c.nop" if word == 1 else op
        if name in paths:
            found.append(Instruction(off, word, name, paths[name]))
    missing = set(paths) - {insn.name for insn in found}
    assert not missing, sorted(missing)
    return found
