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


"""Compare issue, register use, retirement and bus activity on every clock."""

from collections import Counter
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from typing import Any

import cocotb
from cocotb_tests.integration.operand_forms import Instruction, disassemble
from cocotb_tests.integration.test_cpu_top import System
from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_interface import unpack_cdb_broadcast
from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_model import FU_MUL
from cocotb_tests.tomasulo.reservation_station.rs_interface import unpack_rs_issue
from cocotb_tests.tomasulo.fu_shims.fp_shim_interface import _parse_instr_op_enum
from cocotb_tests.tomasulo.reorder_buffer.reorder_buffer_interface import unpack_commit

INPUT = 0x18000
REPORT = 0x40000000
MARCH = "rv64gcv_zba_zbb_zbc_zbkb_zbkx_zcb_zicond_zvbb_zvbc_zvkg_zvkned_zvknhb"


def _program() -> str:
    """Use one straight-line image and vary only the input load response."""
    # s0 and s1 hold the input and a second operand. Keep them live across
    # groups. Alternate independent operations with immediate consumers.
    code = [
        ".text",
        ".option push",
        ".option norvc",
        f"li t0, {INPUT}",
        "ld s0, 0(t0)",
        "xori s1, s0, 5",
        "lui a0, 1",
        "auipc a1, 1",
    ]
    for op in "addi slti sltiu ori andi slli srli srai addiw slliw srliw sraiw rori roriw".split():
        code.append(f"{op} a0, s0, 5")
    for op in (
        "mul add mulh sub mulw sll mulhsu slt mulhu sltu clmul xor clmulh srl "
        "sra or and addw subw sllw srlw sraw rol ror rolw rorw andn orn xnor "
        "pack packh packw xperm4 xperm8 czero.eqz czero.nez"
    ).split():
        code += [f"{op} a0, s1, s0", "xor a1, a0, s0"]
    code += [
        "brev8 a0, s0",
        "rev8 a1, s1",
        ".option pop",
        "c.nop",
        "c.mv a0, s0",
        "c.addi a0, 1",
        "c.addiw a0, 1",
        "c.lui a1, 1",
        "c.srli a0, 1",
        "c.srai a0, 1",
        "c.andi a0, 7",
        "c.sub a0, s0",
        "c.xor a0, s1",
        "c.or a0, s0",
        "c.and a0, s1",
        "c.subw a0, s0",
        "c.addw a0, s1",
        "c.slli a0, 1",
        "c.add a0, s0",
        "c.mul a0, s1",
        "c.not a0",
        "c.zext.b a0",
        ".option norvc",
        "li t0, 0x6600",  # mstatus.FS and VS
        "csrs mstatus, t0",
        "fmv.w.x ft0, s0",
        "li t6, 1",  # public scalar index and slide distance
        "vsetvli t1, zero, e32, m8, tu, mu",
        "vmv.v.x v0, s0",
        "vmv.v.x v8, s0",
        "vmv.v.x v16, s1",
        "vmv.v.x v24, s0",
        "vsetvli t1, zero, e32, m1, tu, mu",
        "vmv.v.i v4, 1",  # public vector indices, including the EI16 view
    ]
    # v0 is carry or merge data. All instructions execute unpredicated.
    for op in "vbrev vbrev8 vrev8 vclz vctz vcpop".split():
        code.append(f"{op}.v v24, v8")
    for op in (
        "vandn vrol vror vwsll vadd vsub vand vor vxor vsll vsrl vsra "
        "vwadd vwaddu vwsub vwsubu vmseq vmsne vmslt vmsltu vmsle vmsleu "
        "vmadc vmsbc vmul vmulh vmulhu vmulhsu vwmul vwmulu vwmulsu"
    ).split():
        code += [f"{op}.vv v24, v8, v16", f"{op}.vx v24, v8, s0"]
    for op in (
        "vror vwsll vadd vrsub vand vor vxor vsll vsrl vsra "
        "vmseq vmsne vmsle vmsleu vmsgt vmsgtu vmadc"
    ).split():
        code.append(f"{op}.vi v24, v8, 3")
    for op in "vrsub vmsgt vmsgtu".split():
        code.append(f"{op}.vx v24, v8, s0")
    for op in "vwadd vwaddu vwsub vwsubu vnsrl vnsra".split():
        code += [f"{op}.wv v24, v8, v16", f"{op}.wx v24, v8, s0"]
    for op in "vnsrl vnsra".split():
        code.append(f"{op}.wi v24, v8, 1")
    for op in "vadc vmadc vsbc vmsbc vmerge".split():
        code += [f"{op}.vvm v24, v8, v16, v0", f"{op}.vxm v24, v8, s0, v0"]
    for op in "vadc vmadc vmerge".split():
        code.append(f"{op}.vim v24, v8, 1, v0")
    for op in "vmand vmnand vmandn vmxor vmor vmnor vmorn vmxnor".split():
        code.append(f"{op}.mm v24, v8, v16")
    for op in "vmacc vmadd vnmsac vnmsub vwmacc vwmaccu vwmaccsu".split():
        code += [f"{op}.vv v24, v8, v16", f"{op}.vx v24, s0, v8"]
    code += [
        "vwmaccus.vx v24, s0, v8",
        "vmv.v.v v24, v8",
        "vmv1r.v v24, v8",
        "vmv2r.v v24, v8",
        "vmv4r.v v24, v8",
        "vmv8r.v v24, v8",
        "vrgather.vv v24, v8, v4",
        "vrgatherei16.vv v24, v8, v4",
        "vrgather.vx v24, v8, t6",
        "vrgather.vi v24, v8, 1",
    ]
    for direction in ("up", "down"):
        code += [
            f"vslide{direction}.vx v24, v8, t6",
            f"vslide{direction}.vi v24, v8, 1",
            f"vslide1{direction}.vx v24, v8, s0",
            f"vfslide1{direction}.vf v24, v8, ft0",
        ]
    for op in "vaesdf vaesdm vaesef vaesem".split():
        code += [f"{op}.vv v24, v8", f"{op}.vs v24, v16"]
    code += [
        "vaesz.vs v24, v16",
        "vaeskf1.vi v24, v8, 1",
        "vaeskf2.vi v24, v16, 2",
        "vghsh.vv v24, v8, v16",
        "vgmul.vv v24, v8",
    ]
    for width in ("e32, m1", "e64, m2"):
        code.append(f"vsetvli t1, zero, {width}, tu, mu")
        for op in "vsha2ms vsha2ch vsha2cl".split():
            code.append(f"{op}.vv v24, v8, v16")
    code.append("vsetvli t1, zero, e64, m1, tu, mu")
    for factor in (2, 4, 8):
        for op in ("vsext", "vzext"):
            code.append(f"{op}.vf{factor} v24, v8")
    for op in ("vclmul", "vclmulh"):
        code += [f"{op}.vv v24, v8, v16", f"{op}.vx v24, v8, s0"]
    # Consume a vector result, then require a scalar round trip. Only the
    # public success word reaches the bus, after the vector queue drains.
    code += [
        "vmv.x.s t2, v24",
        "xor t3, t2, s0",
        "vmv.s.x v2, t3",
        "vmv.x.s t4, v2",
        "xor t4, t4, t3",
        "addi t4, t4, 1",
        f"li t0, {REPORT}",
        "sd t4, 0(t0)",
        "fence iorw, iorw",
        "wfi",
        "j .",  # Keep speculative fetch after WFI on a legal instruction.
    ]
    return "\n".join(code) + "\n"


def _image() -> tuple[bytes, list[Instruction]]:
    with TemporaryDirectory() as name:
        root = Path(name)
        obj, image = root / "code.o", root / "code.bin"
        subprocess.run(
            ["riscv64-linux-as", f"-march={MARCH}", "-o", obj, "-"],
            input=_program(),
            text=True,
            check=True,
            timeout=30,
        )
        subprocess.run(
            ["riscv64-linux-objcopy", "-j", ".text", "-O", "binary", obj, image],
            check=True,
            timeout=30,
        )
        return image.read_bytes(), disassemble(obj)


def _pcs(boot: int, image: bytes) -> list[int]:
    """Require every instruction up to the terminating, uninterruptible WFI."""
    assert image[-8:] == bytes.fromhex("730050106f000000")
    offsets = []
    i = 0
    while i < len(image) - 8:
        offsets.append(boot + i)
        i += 4 if image[i] & 3 == 3 else 2
    assert i == len(image) - 8
    return offsets


_ADDRESS_FIELDS = "id addr len size burst lock cache prot qos region user"
_CHANNELS = {
    "ar": _ADDRESS_FIELDS,
    "aw": _ADDRESS_FIELDS,
    "w": "strb last user data",
    "r": "id resp last user data",
    "b": "id resp user",
}


class Trace:
    """Sample before each edge, including stalls and cycles without transfers."""

    def __init__(self, system: System, secret: int) -> None:
        """Collect control samples and independent evidence of differing results."""
        self.system = system
        self.secret = secret
        self.read_id: int | None = None
        self.inputs = 0
        self.pcs: list[int] = []
        self.samples: list[dict[str, int]] = []
        self.products: list[int] = []
        self.vector_bytes: list[int] = []

    def sample(self) -> None:
        """Compare complete active packets except the one private input word."""
        d = self.system.dut
        row: dict[str, int] = {}
        for channel, fields in _CHANNELS.items():
            producer, consumer = (
                ("o", "i") if channel in ("ar", "aw", "w") else ("i", "o")
            )
            for field in ("valid", "ready", *fields.split()):
                if field not in ("valid", "ready") and not row[channel + "valid"]:
                    break
                prefix = consumer if field == "ready" else producer
                key = channel + field
                row[key] = int(getattr(d, f"{prefix}_axi_{key}").value)
        if row["rvalid"] and row["rid"] == self.read_id:
            assert row["rdata"] == self.secret
            row["rdata"] ^= self.secret
            if row["rready"]:
                self.inputs += 1
                self.read_id = None
        if row["arvalid"] and row["arready"] and row["araddr"] == INPUT:
            assert self.read_id is None and row["arsize"] >= 3
            self.read_id = row["arid"]
        # System also checks that the disabled coherence port stays idle.
        for name in (
            "o_axi_idle",
            "o_rst_done",
            "o_debug_commit_valid",
            "o_fatal_error",
        ):
            row[name] = int(getattr(d, name).value)
        for slot, pc in enumerate(self.system.committed_pcs()):
            self.pcs.append(pc)
            row[f"pc{slot}"] = pc

        cpu = d.hart.cpu_inst
        w = cpu.u_tomasulo
        # Only the first integer issue port carries a PC. Match the
        # other ports by ROB tag against both registered commit packets.
        for slot, commit_port in enumerate(("o_commit", "o_commit_2")):
            if row["o_debug_commit_valid"] & (1 << slot):
                packet = unpack_commit(int(getattr(w, commit_port).value))
                assert packet["valid"] and packet["pc"] == row[f"pc{slot}"]
                row[f"tag{slot}"] = packet["tag"]
        row["wfi"] = int(cpu.wfi_waiting_q.value)
        assert not cpu.dbg_trap_taken_raw.value, self.pcs[-4:]
        for issue_port in (
            "o_rs_issue",
            "int_rs_issue_2_w",
            "o_mul_rs_issue",
            "o_mem_rs_issue",
            "o_fp_rs_issue",
        ):
            issue = unpack_rs_issue(int(getattr(w, issue_port).value))
            if issue["valid"]:
                row[issue_port] = issue["rob_tag"]
                row[issue_port + "_op"] = issue["op"]
        for signal in (
            "o_cdb_grant",
            "int_b2b_lane_admitted",
            "int_b2b_lane_valid",
            "int_cl_injected",
            "o_rs_count",
            "o_mul_rs_count",
        ):
            row[signal] = int(getattr(w, signal).value)
        for lane in ("o_cdb", "o_cdb_2"):
            result = unpack_cdb_broadcast(int(getattr(w, lane).value))
            if result.valid:
                assert not result.exception, (
                    result,
                    len(self.pcs),
                    [hex(x) for x in self.pcs[-6:]],
                )
                row[lane] = result.tag
                row[lane + "_fu"] = result.fu_type
                if result.fu_type == FU_MUL:
                    self.products.append(result.value)
        unit = cpu.gen_vector_unit.u_vec_unit
        for signal in (
            "pop_grp",
            "pop_int_exec",
            "pop_crypto_exec",
            "pop_fp_exec",
            "ov_accept",
            "eng_int_final_read",
            "eng_crypto_final_read",
            "eng_idle",
            "count_q",
            "eng_wr_mask",
            "eng_rd_mask",
            "port4_grant",
            "eng_int_stream_ready",
            "eng_int_finishing",
            "eng_crypto_stream_ready",
            "eng_grp_ready",
        ):
            row[signal] = int(getattr(unit, signal).value)
        for path in ("pop_grp", "pop_int_exec", "pop_fp_exec", "pop_crypto_exec"):
            if row[path]:
                row[path + "_word"] = int(unit.e_insn.value)
        if row["ov_accept"]:
            tag = int(unit.ov_pick_tag.value)
            row["ov_accept_word"] = int(unit.insn_q[tag].value)
        # The event word is sampled again on its way to the CSR file.
        row["vector_events"] = int(unit.o_vec_pmu_pulse_q.value)
        row["hpm_events"] = int(cpu.hpm_vec_pmu_q.value)
        engine = unit.u_engine
        # The VRF continuously addresses its rows. Idle selectors can hold
        # unreset state, including the preceding run's last instruction.
        # Compare ownership every cycle, and row numbers while in use.
        for signal in ("crypto_idle", "fp_rd_sel", "aux_idle", "seq_issue_fire"):
            row[signal] = int(getattr(engine, signal).value)
        if (
            not row["crypto_idle"]
            or row["fp_rd_sel"]
            or not row["aux_idle"]
            or row["seq_issue_fire"]
        ):
            row["rf_raddr"] = int(engine.rf_raddr.value) & ((1 << 20) - 1)
        for signal in ("ov_xr_en", "vhead_vrf_read_en", "vmu_xr_en"):
            row[signal] = int(getattr(unit, signal).value)
            if row[signal]:
                row["xr_addr"] = int(engine.rf_raddr.value) >> 20
        row["rf_we"] = int(engine.rf_we.value)
        for port in range(2):
            if row["rf_we"] & (1 << port):
                row[f"vd{port}"] = (int(engine.rf_waddr.value) >> (5 * port)) & 31
                size = len(engine.rf_wbe) // 2
                row[f"be{port}"] = (int(engine.rf_wbe.value) >> (size * port)) & (
                    (1 << size) - 1
                )
                data = int(engine.rf_wdata.value) >> (8 * size * port)
                for byte in range(size):
                    if row[f"be{port}"] & (1 << byte):
                        self.vector_bytes.append((data >> (8 * byte)) & 255)
        self.samples.append(row)


async def _run(dut: Any, image: bytes, secret: int, fast: bool) -> Trace:
    system = System(dut)
    system.fast_axi = fast
    system.memory.update(enumerate(image, system.boot))
    system.memory.update(enumerate(secret.to_bytes(8, "little"), INPUT))
    trace = Trace(system, secret)
    expected = _pcs(system.boot, image)
    await system.reset()
    system.before_edge = trace.sample
    for _ in range(12000):
        await system.step()
        last = trace.samples[-1]
        if last["wfi"] and last["o_axi_idle"] and system.completed_writes:
            break
    else:
        raise AssertionError((trace.pcs[-4:], system.transactions[-4:]))
    assert trace.pcs == expected, (len(trace.pcs), trace.pcs[-6:], expected[-6:])
    assert trace.inputs == 1 and trace.read_id is None
    assert not (
        system.reads or system.replies or system.r or system.b or system.aw or system.w
    )
    assert [(address, data) for _, address, data in system.effects] == [(REPORT, 1)]
    # Require an active backend and useful group, multiply, FP and
    # crypto beats (selectors 0x20, 0x21, 0x22, 0x24 and 0x25).
    for event in (0, 1, 2, 4, 5):
        assert any(row["hpm_events"] & (1 << event) for row in trace.samples), event
    for key in (
        "o_rs_issue",
        "int_rs_issue_2_w",
        "o_mul_rs_issue",
        "o_mem_rs_issue",
        "o_fp_rs_issue",
        "o_cdb_2",
        "pop_grp",
        "pop_int_exec",
        "pop_crypto_exec",
        "pop_fp_exec",
        "ov_accept",
        "rf_raddr",
        "xr_addr",
    ):
        assert any(key in r and (key + "_op" in r or r[key]) for r in trace.samples), (
            key
        )
    cocotb.log.info(
        "AXI fast=%s, %d cycles, %d instructions retired, %d transactions",
        fast,
        len(trace.samples),
        len(trace.pcs),
        len(system.transactions),
    )
    return trace


def _check_paths(trace: Trace, instructions: list[Instruction]) -> None:
    # Match scalar issue against retirement by tag. Vector arithmetic
    # leaves the VIQ after commit, so count its actual instruction words
    # at the executor inputs, including repeated encodings.
    expected = Counter(
        (x.path, x.offset if x.path in ("alu", "mul") else x.word) for x in instructions
    )
    scalar = {x.offset: x for x in instructions if x.path in ("alu", "mul")}
    codes = _parse_instr_op_enum()
    observed: Counter[tuple[str, int]] = Counter()
    pending: dict[int, tuple[str, int]] = {}
    for row in trace.samples:
        for slot in range(2):
            if f"tag{slot}" in row:
                issued = pending.pop(row[f"tag{slot}"], None)
                offset = row[f"pc{slot}"] - trace.system.boot
                if offset in scalar:
                    insn = scalar[offset]
                    assert issued and issued[1] == codes[insn.scalar_op], (insn, issued)
                    observed[issued[0], offset] += 1
        for port in ("o_rs_issue", "int_rs_issue_2_w", "o_mul_rs_issue"):
            if port in row:
                pending[row[port]] = (
                    "mul" if port == "o_mul_rs_issue" else "alu",
                    row[port + "_op"],
                )
        for path in (
            "pop_grp",
            "pop_int_exec",
            "pop_fp_exec",
            "pop_crypto_exec",
            "ov_accept",
        ):
            if row[path]:
                observed[(path, row[path + "_word"])] += 1
    assert observed == expected, {
        "extra": observed - expected,
        "missing": expected - observed,
    }


def _compare(reference: Trace, other: Trace) -> None:
    assert len(reference.samples) == len(other.samples)
    for cycle, (left, right) in enumerate(
        zip(reference.samples, other.samples, strict=True)
    ):
        if left != right:
            diff = {
                k: (left.get(k), right.get(k))
                for k in left.keys() | right.keys()
                if left.get(k) != right.get(k)
            }
            raise AssertionError(f"cycle {cycle} differs in {diff}")
    assert reference.products != other.products, "identical multiply results"
    assert reference.vector_bytes != other.vector_bytes, "identical vector writes"


@cocotb.test()
async def operand_timing(dut: Any) -> None:
    """Retire the same binary under two bus schedules with different operands."""
    image, instructions = _image()
    for fast in (False, True):
        reference = await _run(dut, image, 0, fast)
        _check_paths(reference, instructions)
        for secret in (0xFFFFFFFFFFFFFFFF, 0x800000007F800001, 0xA13C78549E20C6DF):
            _compare(reference, await _run(dut, image, secret, fast))
