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


"""Mixed-width retirement and direction training against the Spike commit log."""

import re
import subprocess
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, NamedTuple

from cocotb_tests.integration.test_cpu_top import System

from .frontend_targets import Targets, direction

_BOOT = 0x8000_1000

# The five-instruction chain advances 14 bytes. Its starting offsets visit
# all 32 halfwords of a line before repeating. Each tile includes all four
# width transitions. The adjacent reads count the first read itself.
_PROGRAM = """
    .text
    .globl _start
    .option norelax
_start:
    csrr s4, instret
    csrr s5, instret
    sub s6, s5, s4
    li s0, 1
    li s1, 12
    li s2, -1
    li s3, 3
    .rept 32
    c.addi s0, 1
    c.addi s0, -1
    .option push
    .option norvc
    addi s0, s0, 3
    addi s0, s0, -2
    .option pop
    c.addi s0, 2
    .endr

    # A long producer at the head lets several fall-through branches finish
    # before retirement. A taken prediction must be undone without losing
    # either branch of a pair.
loop:
    divu t2, s2, s3
    .rept 5
    c.beqz s0, after
    bne s0, s0, after
    .endr
    c.addi s0, 1
after:
    andi t1, s1, 1
    beqz t1, call
    c.addi s0, 4
call:
    # Alternate two return sites through the same JALR. The odd operand
    # exercises bit-zero clearing. The link uses the alternate link register.
    lla t3, targets
    slli t1, t1, 2
    add t3, t3, t1
    jalr t0, 1(t3)
    c.addi s1, -1
    bne s1, zero, loop
    csrr s7, instret
    sub s8, s7, s4
    .word 0x0000006f
targets:
    c.addi s0, 5
    c.jr t0
    c.addi s0, -3
    c.jr t0
"""


class _Step(NamedTuple):
    pc: int
    insn: int
    rd: int
    value: int

    @property
    def size(self) -> int:
        return 4 if self.insn & 3 == 3 else 2


def _reference(source: str) -> tuple[bytes, list[_Step]]:
    """Run a bounded self-contained image, ignoring Spike's reset ROM."""
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        asm, elf, binary = (root / name for name in ("code.s", "code.elf", "code.bin"))
        asm.write_text(source)
        subprocess.run(
            [
                "riscv64-linux-gcc",
                "-march=rv64gc_zicntr",
                "-mabi=lp64d",
                "-nostdlib",
                "-static",
                "-no-pie",
                f"-Wl,--build-id=none,--no-relax,-Ttext={_BOOT:#x}",
                str(asm),
                "-o",
                str(elf),
            ],
            check=True,
            timeout=30,
        )
        subprocess.run(
            [
                "riscv64-linux-objcopy",
                "-j",
                ".text",
                "-O",
                "binary",
                str(elf),
                str(binary),
            ],
            check=True,
            timeout=30,
        )
        image = binary.read_bytes()
        line = re.compile(
            r"core\s+0:\s+3\s+(0x\w+)\s+\((0x\w+)\)(?:\s+x\s*(\d+)\s+(0x\w+))?"
        )
        steps: list[_Step] = []
        with (root / "spike.log").open("w+") as trace:
            subprocess.run(
                [
                    "spike",
                    "--isa=rv64gc_zicntr",
                    "--log-commits",
                    "--instructions=4096",
                    "-m0x80000000:0x400000",
                    str(elf),
                ],
                stdout=trace,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                check=True,
                timeout=15,
            )
            trace.seek(0)
            for record in trace:
                match = line.match(record)
                if not match:
                    continue
                pc, insn, rd, value = match.groups()
                step = _Step(
                    int(pc, 16), int(insn, 16), int(rd or 0), int(value or "0", 16)
                )
                if not steps and step.pc != _BOOT:
                    continue
                pos = step.pc - _BOOT
                assert 0 <= pos <= len(image) - step.size
                assert (
                    int.from_bytes(image[pos : pos + step.size], "little") == step.insn
                )
                steps.append(step)
                if step.insn == 0x6F:
                    return image, steps
        raise AssertionError(
            f"Spike did not reach the stop loop, last steps {steps[-4:]}"
        )


async def check_stream(dut: Any, source: str) -> Counter[str]:
    """Match ordered PCs, integer writes, instret reads and IF training."""
    image, steps = _reference(source)
    pairs = {
        (a.pc % 64, a.size, b.size)
        for a, b in zip(steps, steps[1:])
        if a.pc + a.size == b.pc
    }
    system = System(dut, boot=_BOOT)
    system.memory.update(enumerate(image, _BOOT))
    await system.reset()
    cpu = dut.hart.cpu_inst
    fetch = cpu.if_stage_inst
    targets = Targets(cpu, _BOOT, image)
    counts: Counter[str] = Counter()
    counts["widths"] = len(pairs)
    # A taken branch may name the very next instruction. Recover its
    # condition from prior Spike writes before sampling the DUT.
    registers = {0: 0}
    outcomes: dict[int, tuple[int, bool]] = {}
    coincident: set[tuple[int, int, bool]] = set()
    for i, step in enumerate(steps[:-1]):
        branch = direction(step.pc, step.insn, steps[i + 1].pc, registers)
        if branch is not None:
            index, taken, same = branch
            outcomes[i] = index, taken
            if same:
                coincident.add((step.pc % 64, step.size, taken))
        if step.rd:
            registers[step.rd] = step.value
    for _, width, taken in coincident:
        counts[f"next_{width}_{taken}"] += 1

    # Distinct branch PCs at one direction index exercise aliasing.
    owners: dict[int, set[int]] = {}
    retired = 0
    held: tuple[int, bool] | None = None
    csr_write: tuple[int, int] | None = None
    for _ in range(20000):
        await system.step()
        if csr_write is not None:
            assert int(cpu.dbg_port0_int_we.value)
            assert (
                int(cpu.dbg_port0_int_addr.value),
                int(cpu.dbg_port0_int_data.value),
            ) == csr_write
            csr_write = None
        targets.before_retirement(system.cycle)
        pcs = system.committed_pcs()
        assert int(dut.o_debug_commit_valid.value) == (1 << len(pcs)) - 1
        assert int(cpu.instruction_retired_count.value) == len(pcs)
        counts["dual"] += len(pcs) == 2
        counts["redirect"] += int(cpu.early_mispredict_active.value)
        updates: list[tuple[int, bool] | None] = [None, None]
        for slot, pc in enumerate(pcs):
            step = steps[retired]
            where = f"cycle {system.cycle} slot {slot + 1} instruction {retired} at {step.pc:#x}"
            assert pc == step.pc, where
            prefix = "dbg_rob_commit_2_reg_" if slot else "dbg_rob_commit_reg_"
            valid = int(getattr(cpu, prefix + "dest_valid").value)
            rd = int(getattr(cpu, prefix + "dest_reg").value) if valid else 0
            assert rd == step.rd, where
            if step.insn & 127 == 0x73:
                # Spike executes its boot ROM before _start. FROST starts
                # here, so instret must equal this instruction's index.
                assert step.insn >> 20 == 0xC02
                csr_write = (rd, retired)
                counts["instret"] += 1
            elif rd:
                assert int(getattr(cpu, prefix + "value").value) == step.value, where
            retired += 1
            # The final JAL jumps to itself.
            targets.retire(
                pc, step.insn, steps[retired].pc if retired < len(steps) else pc
            )
            update = outcomes.get(retired - 1)
            if update is not None:
                counts["branches"] += 1
                owners.setdefault(update[0], set()).add(pc)
                updates[slot] = update

        # The registered update and commit PCs describe the same edge.
        # Slot 1 wins. A deferred second branch beats a fresh slot 2, but
        # if slot 1 blocks it, only the newest deferred branch survives.
        targets.check_update(system.cycle)
        first, second = updates
        expected = first or held or second
        counts["pair"] += bool(first and second)
        counts["drain"] += bool(held and not first)
        counts["pass"] += bool(second and not first and not held)
        counts["replace"] += bool(held and first and second)
        if second and (held or first):
            held = second
        elif not first:
            held = None
        actual = None
        if int(fetch.i_dir_update_valid.value):
            actual = (
                int(fetch.i_dir_update_idx.value),
                bool(fetch.i_dir_update_taken.value),
            )
        assert actual == expected, (system.cycle, pcs, actual, expected)
        if retired == len(steps):
            break
    assert retired == len(steps), (retired, steps[retired])
    assert not held and csr_write is None
    counts.update(targets.counts)
    counts["retired"] = retired
    counts["aliases"] = sum(len(pcs_at_index) > 1 for pcs_at_index in owners.values())
    dut._log.info("Commit stream %s", counts)
    assert counts["instret"] == 3
    return counts


async def check_frontend_stream(dut: Any) -> None:
    """Exercise every instruction width transition and the update priorities."""
    counts = await check_stream(dut, _PROGRAM)
    assert counts["widths"] == 32 * 2 * 2
    assert all(
        counts[key]
        for key in (
            "dual",
            "redirect",
            "pair",
            "drain",
            "pass",
            "replace",
            "push",
            "btb_early",
            "btb_late",
            "btb_direct",
            "btb_indirect",
        )
    ), counts


# Enter each tile at its LUI or directly at its upper half. Those bits
# encode C.BEQZ s1,+2. Both that instruction and the native branch target
# their own fall-through. A stride of 14 covers all 32 halfword offsets.
_OVERLAP = """
    .text
    .globl _start
    .option norelax
_start:
    csrr s4, instret
    csrr s5, instret
    sub s6, s5, s4
    li s2, 4
    li a0, 0
pass:
    c.addi s2, -1
    srli s1, s2, 1
    andi t1, s2, 1
    slli t1, t1, 1
    lla t3, overlay
    add t3, t3, t1
    li t2, 32
visit:
    jalr ra, 1(t3)
    addi t3, t3, 14
    addi t2, t2, -1
    bnez t2, visit
    bnez s2, pass
    csrr s7, instret
    sub s8, s7, s4
    .word 0x0000006f

    .org 4094
overlay:
    .rept 32
    .word 0xc0890537
    c.addi a0, 1
    .option push
    .option norvc
    bne s1, zero, 1f
    .option pop
1:
    c.jr ra
    c.nop
    .endr
"""


async def check_overlapping_branches(dut: Any) -> None:
    """Cover both outcomes even though the next PC never exposes them."""
    counts = await check_stream(dut, _OVERLAP)
    for size in (2, 4):
        for taken in (False, True):
            assert counts[f"next_{size}_{taken}"] == 32, counts
    assert counts["push"] == counts["pop"] == 128, counts
    assert counts["dual"]
