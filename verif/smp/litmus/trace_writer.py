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

"""Write a solver execution as the traces that the RTL would record.

The result has the form that ``smp/order_check.py`` reads: one RVFI record per
retired instruction for each hart, and a memory event log in the format of
``hw/sim/frost_smp_trace.sv``.  Each hart's stream starts with instructions that load
the test's initial registers.  Memory operations enter the log in the execution's
global memory order.  Like the RTL, the log has no entry for a load that forwards all
its bytes from the hart's own pending stores.  A load that forwards only some of them
has an entry for the rest, so that every byte from memory has its read.  The RVFI
record of a load has no address.  An instruction's RVFI order also serves as its
reorder-buffer tag.
"""

from __future__ import annotations

import json
from collections import Counter

from .program import (
    BLOCK_BYTES,
    CODE_BASE,
    CODE_STRIDE,
    IMPLICIT_READS,
    Ins,
    LitmusError,
    encode,
    parse_instruction,
)
from .rvwmo import Execution, Op

SECTOR_BYTES = 32
Record = dict[str, object]


def _load_immediate(register: int, value: int) -> list[tuple[Ins, int]]:
    """Return instructions that load an unsigned value, with their results."""
    name = f"x{register}"
    # Ten bits at a time, from the top.
    shift = max(0, value.bit_length() - 10)
    held = value >> shift
    steps = [(parse_instruction(f"addi {name},x0,{held}"), held)]
    while shift:
        count = min(10, shift)
        shift -= count
        held <<= count
        steps.append((parse_instruction(f"slli {name},{name},{count}"), held))
        low = value >> shift & ((1 << count) - 1)
        if low:
            held += low
            steps.append((parse_instruction(f"addi {name},{name},{low}"), held))
    return steps


def rvfi_streams(execution: Execution) -> dict[int, list[Record]]:
    """Return the RVFI records of every hart."""
    program = execution.program
    # A load, AMO or SC retires once it has its result, and in program order.
    answered = {
        (event["hart"], event["tag"]): int(str(event["t"]))
        for event in event_log(execution)
        if event["ev"] in ("load", "amo", "sc")
    }
    streams: dict[int, list[Record]] = {}
    for hart, steps in enumerate(execution.steps):
        if hart in program.devices:
            continue
        stream: list[Record] = []
        base = CODE_BASE + hart * CODE_STRIDE
        times = [0]

        def retire(pc: int, word: int, rd: int, value: int, store: Record) -> None:
            order = len(stream)
            times.append(max(times[-1], answered.get((hart, order), 0)))
            stream.append(
                {
                    "hart": hart,
                    "order": order,
                    "tag": order,
                    "t": times[-1],
                    "insn": f"{word:#010x}",
                    "pc_rdata": f"{pc:#x}",
                    "rd_addr": rd,
                    "rd_wdata": f"{value:#x}",
                    "mem_addr": "0x0",
                    "mem_wmask": "0x0",
                    "mem_wdata": "0x0",
                    **store,
                }
            )

        for register, value in sorted(program.registers[hart].items()):
            for ins, result in _load_immediate(register, value):
                retire(base + 4 * len(stream), encode(ins), register, result, {})
        body = base + 4 * len(stream)
        for step in steps:
            ins = step.ins
            value = execution.results.get((hart, step.index), (0,))[0]
            rd = ins.rd if ins.rd < 32 else 0
            store: Record = {}
            access = execution.accesses.get((hart, step.index, 0))
            if access is not None and access.written is not None and ins.size:
                if ins.name != "vse32.v":
                    store = {
                        "mem_addr": f"{access.address:#x}",
                        "mem_wmask": f"{(1 << access.size) - 1:#x}",
                        "mem_wdata": f"{access.written:#x}",
                    }
            if ins.name in IMPLICIT_READS:
                # The implicit read belongs to an instruction that shows its value.
                word = encode(parse_instruction(f"addi x{rd},x0,{value & 0x7FF}"))
            else:
                target = program.labels[hart].get(ins.target, step.position)
                word = encode(ins, 4 * (target - step.position))
            retire(body + 4 * step.position, word, rd, value if rd else 0, store)
        streams[hart] = stream
    return streams


def order_of(execution: Execution, op: Op) -> int:
    """Return the RVFI order of the instruction that performs an operation."""
    preamble = sum(
        len(_load_immediate(register, value))
        for register, value in execution.program.registers[op[0]].items()
    )
    return preamble + op[1]


def event_log(execution: Execution) -> list[Record]:
    """Return the memory event log."""
    program = execution.program
    log: list[Record] = []
    version: Counter[int] = Counter()
    placed: set[Op] = set()

    def write(kind: str, **fields: object) -> None:
        log.append({"n": len(log), "t": 10 * len(log), "ev": kind, **fields})

    write("open", schema=1, site="litmus", hart=-1, line_bytes=BLOCK_BYTES)
    for address, size in program.locations.values():
        # The rest of a location's first block reads as zero.
        for sector in (address, address + SECTOR_BYTES):
            data = sum(
                program.memory.get(sector + i, 0) << 8 * i for i in range(SECTOR_BYTES)
            )
            write("init", addr=f"{sector:#x}", mask="0xffffffff", data=f"{data:#x}")
        assert size <= BLOCK_BYTES
    for op in execution.order:
        access, step = execution.accesses[op], execution.steps[op[0]][op[1]]
        name, sector = step.ins.name, access.address // SECTOR_BYTES
        # Which granules of a read come from the hart's own pending stores.
        forwarded = [
            writer is not None and writer not in placed for _, writer in access.writers
        ]
        placed.add(op)
        if access.kind == "R" and forwarded and all(forwarded):
            continue
        written = access.kind in "WA"
        if written:
            version[sector] += 1
        device = op[0] in program.devices
        fields: Record = {
            "hart": -1 if device else op[0],
            "addr": f"{access.address:#x}",
        }
        if access.kind != "C":
            mask = (1 << access.size) - 1
            if access.kind == "R" and any(forwarded):
                grain = access.size // len(forwarded)
                for i, own in enumerate(forwarded):
                    if own:
                        mask &= ~(((1 << grain) - 1) << grain * i)
            fields["mask"] = f"{mask:#x}"
            value = access.written if written else access.read
            fields["data"] = f"{value:#x}"
        now = 10 * len(log)
        fields["t0"] = now - 5
        if written:
            fields["ver"] = version[sector]
        elif access.kind != "C":
            fields["v0"] = fields["v1"] = version[sector]
        if device:
            # The device sees its accesses finish in the order of its program.
            fields |= {"src": "dma", "t0": 10 * op[1] + 1, "t": 10 * op[1] + 5}
            write("write" if written else "read", **fields)
        elif access.kind == "N":
            raise LitmusError(f"{name} has no trace form")
        elif access.kind in "IT":
            fields |= {"src": "ptw" if access.kind == "T" else "if"}
            write("read", order=order_of(execution, op), **fields)
        elif name in ("vle32.v", "vse32.v"):
            write("write" if written else "read", src="vmu", **fields)
        elif access.kind == "C":
            write("cmo", op=name.removeprefix("cbo."), **fields)
        else:
            fields["tag"] = order_of(execution, op)
            if access.kind == "A":
                write("amo", old=f"{access.read:#x}", **fields)
            elif name.startswith("sc."):
                write("sc", ok=1, **fields)
            elif written:
                write("store", op="zero" if name == "cbo.zero" else "store", **fields)
            else:
                write("load", op="lr" if name.startswith("lr.") else "load", **fields)
    return log


def lines(records: list[Record]) -> list[str]:
    """Return records as JSON lines."""
    return [json.dumps(record) for record in records]
