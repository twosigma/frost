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

"""External-DDR platform leg: PBMT alias reads, DMA engine order and a timer interrupt.

Run ./scripts/frost.py cocotb rva23_alias_device. One test drives a single
S-mode program on platform_top with external DDR and checks, from retirement
values, AXI requests and engine register writes:

1. A dirty cached store, then an Svpbmt NC alias read of the same line, which
   must return the stored doubleword rather than the older DDR bytes.
2. Two cold alias reads, one NC and one IO, whose DDR responses are held. A
   machine timer interrupt is armed to rise while each response is
   outstanding. The reads retire once, the IO read launches once and the trap
   returns after it, while the NC read is cancelled at its commit point and
   replayed. Every window is binned as the interrupt rising before the
   request, inside the window or after the response.
3. The DMA engine copies the dirtied line while a START store sits behind the
   held IO alias read. START is written exactly once, after the read retired,
   and only the polled status moves from BUSY to DONE. The status word is the
   last engine write and the copied bytes equal the ordered image.

Responses are held at the DDR slave with its R-channel stall and released a
bounded time after the timer rose. The core takes a timer interrupt at the
commit point of the load, so the trap itself follows the response; the summary
line reports the cycle of every event.
"""

from collections import defaultdict
from typing import Any

import cocotb
from cocotb.triggers import RisingEdge
from encoders.instruction_encode import enc_i, enc_lui
from testrig import atomics

from cocotb_tests.integration import rva23_events as ev
from cocotb_tests.integration.pbmt import (
    DDR_BASE,
    FENCE_IORW,
    S_PC,
    enter_supervisor,
    map_page,
    put64,
)
from cocotb_tests.integration.test_coherent_cpu_faults import literal
from cocotb_tests.integration.test_cpu_top import addi, csr, load, store
from cocotb_tests.integration.test_platform_dma_reset import _start_dma
from cocotb_tests.mmu.test_ptw_walk_cache import A, D, PBMT_IO, PBMT_NC, R, V, W, pte

HANDLER = 0x1800
MRET = 0x30200073
DMA_BASE = 0x4002_0000
# Physical lines. S is dirtied and copied, C1 and C2 are the cold alias lines,
# D receives the copy and E the completion status.
PA_S, PA_C1, PA_C2, PA_D, PA_E = (
    0x8100_0000,
    0x8200_0000,
    0x8210_0000,
    0x8130_0000,
    0x8140_0000,
)
# Virtual pages of the same lines: S has a normal and (DATA_VA) an NC mapping.
VA_N, VA_C1, VA_C2, VA_D, VA_E = 0x11000, 0x12000, 0x13000, 0x14000, 0x15000
PATTERN = 0x1122_3344_5566_7788  # stored over the first doubleword of S
COLD = {PA_C1: 0x0BAD_C0DE_C1C1_0001, PA_C2: 0x0BAD_C0DE_C2C2_0002}
WARM = {PA_C1 + 0x40: 0x5151_5151_5151_5151, PA_C2 + 0x40: 0x6262_6262_6262_6262}
STATUS_VALUE = 0x5AFE_C0DE
TIMER_TICKS = 260  # mtime counts every cycle
HOLD = 60  # cycles a response stays held after the timer rose
GIVE_UP = 3000  # longest hold when the timer never rises
LIMIT = 60000
MASK64 = (1 << 64) - 1


def handler() -> list[int]:
    """M-mode trap handler: send the cause marker and mepc over the UART, then return."""
    return [
        csr(29, 0, 0x341, 2),  # csrr x29, mepc
        csr(31, 0, 0x342, 2),  # csrr x31, mcause
        enc_i(0xFF, 31, 7, 31),
        enc_i(0x50, 31, 6, 31),  # 0x57 for a machine timer interrupt
        enc_lui(30, 0x40000),
        store(31, 30, 0, 0),  # UART byte 0: marker
        store(29, 30, 0, 0),  # UART byte 1: mepc bits 7:0
        enc_i(8, 29, 5, 29),  # srli x29, x29, 8
        store(29, 30, 0, 0),  # UART byte 2: mepc bits 15:8
        addi(31, 0, -1),
        store(31, 30, 0x1C, 2),  # mtimecmp high = all ones: no further interrupt
        MRET,
    ]


def arm_timer() -> list[int]:
    """Set mtimecmp to mtime + ticks, low word first so it never fires early."""
    return [
        load(14, 1, 0x10, 2),
        addi(14, 14, TIMER_TICKS),
        store(14, 1, 0x18, 2),
        store(0, 1, 0x1C, 2),
        FENCE_IORW,
    ]


def program() -> tuple[list[int], dict[str, int]]:
    """Return the S-mode words at S_PC and the PC of each instruction of interest."""
    words: list[int] = []
    pcs: dict[str, int] = {}

    def emit(*items: int, at: str | None = None) -> None:
        if at:
            assert at not in pcs, at
            pcs[at] = S_PC + 4 * len(words)
        words.extend(items)

    for reg, value in (
        (5, DMA_BASE),
        (11, VA_N),
        (12, PATTERN),
        (16, VA_C1),
        (17, VA_C2),
        (19, VA_D),
        (20, VA_E),
        (7, 1),
    ):
        emit(*literal(reg, value))
    emit(store(12, 11, 0, 3), at="store")  # dirty store through the normal mapping
    emit(load(13, 10, 0, 3), at="alias_s")  # NC alias read of the same line
    emit(load(14, 16, 0x40, 3), at="warm1")  # fills the TLB for the cold NC read
    emit(load(14, 17, 0x40, 3), at="warm2")
    emit(FENCE_IORW, at="arm1")
    emit(*arm_timer())
    emit(load(15, 16, 0, 3), at="win1")  # cold NC alias read, response held
    emit(FENCE_IORW)
    for offset, value in (
        (ev.ENGINE_SRC, PA_S),
        (ev.ENGINE_DST, PA_D),
        (ev.ENGINE_LEN, 64),
        (ev.ENGINE_MODE, ev.MODE_STATUS),
        (ev.ENGINE_STATUS_ADDR, PA_E),
        (ev.ENGINE_STATUS_VALUE, STATUS_VALUE),
    ):
        emit(*literal(8, value))
        emit(store(8, 5, offset, 2), at=f"setup{offset:02x}")
    emit(FENCE_IORW, at="arm2")
    emit(*arm_timer())
    emit(load(18, 17, 0, 3), at="win2")  # cold IO alias read, response held
    emit(store(7, 5, ev.ENGINE_CTRL, 2), at="start")  # START, younger than the read
    emit(load(6, 5, ev.ENGINE_CTRL, 2), at="poll")
    emit(enc_i(ev.ENGINE_DONE, 6, 7, 4))
    emit(atomics.branch("beq", 4, 0, -8).word)
    emit(FENCE_IORW)
    emit(load(21, 20, 0, 6), at="status")
    for i in range(8):
        emit(load(22 + i, 19, 8 * i, 3), at=f"d{i}")
    emit(0x6F, at="end")
    return words, pcs


def image_of_s(ddr: bytes) -> bytes:
    """Ordered image of S: the DDR bytes with the dirty store over doubleword 0."""
    return PATTERN.to_bytes(8, "little") + ddr[8:]


class Window:
    """One held alias read and the events around it."""

    def __init__(self, kind: str, pa: int, arm: int) -> None:
        """Name the attribute, the DDR line and the PC whose retirement arms the hold."""
        self.kind, self.pa, self.arm = kind, pa, arm
        self.armed: int | None = None
        self.ar: list[int] = []  # DDR slave request cycles
        self.starts: list[int] = []  # CPU alias request cycles
        self.rise: int | None = None  # cycle the timer interrupt rose
        self.release: int | None = None
        self.handler: list[int] = []

    @property
    def alias(self) -> int:
        """Address of the alias window at the CPU boundary."""
        return self.pa | (1 << 30)

    @property
    def line(self) -> int:
        """DDR slave address (offset from the aperture base) of the line."""
        return self.pa - DDR_BASE


@cocotb.test()
async def rva23_alias_device(dut: Any) -> None:
    """Order a dirty store, held alias reads, a timer interrupt and a DMA engine copy."""
    assert int(dut.CACHED_SIZE_BYTES.value) == 1 << 30
    body, pcs = program()
    prologue = literal(2, HANDLER) + [csr(0, 2, 0x305)]  # mtvec
    prologue += literal(2, 1 << 7) + [
        csr(0, 2, 0x304)
    ]  # mie.MTIE; mstatus.MIE stays clear
    image = [(4 * i, w) for i, w in enumerate(prologue + enter_supervisor())]
    image += [(S_PC + 4 * i, w) for i, w in enumerate(body)]
    image += [(HANDLER + 4 * i, w) for i, w in enumerate(handler())]
    assert S_PC + 4 * len(body) < HANDLER, "program overlaps the handler"
    ram = await _start_dma(dut, dut.i_clk, image=image, reset_ddr=True)

    # Memory image: page tables, then the lines of data.
    map_page(ram.mem, PA_S, "NC", base=DDR_BASE)
    rw = V | R | W | A | D
    for va, pa, pbmt in (
        (VA_N, PA_S, 0),
        (VA_C1, PA_C1, PBMT_NC),
        (VA_C2, PA_C2, PBMT_IO),
        (VA_D, PA_D, 0),
        (VA_E, PA_E, 0),
    ):
        put64(ram.mem, 0xC000 + 8 * (va >> 12), pte(pa >> 12, rw, pbmt))
    s_ddr = bytes((0x30 + 7 * i) & 0xFF for i in range(64))
    ram.mem.update(enumerate(s_ddr, PA_S - DDR_BASE))
    for pa, value in (*COLD.items(), *WARM.items()):
        put64(ram.mem, pa - DDR_BASE, value)
    want_s = image_of_s(s_ddr)

    cpu = dut.cpu.hart.cpu_inst
    engine = dut.soc.gen_cached_tier.dma_engine.engine
    windows = [Window("NC", PA_C1, pcs["arm1"]), Window("IO", PA_C2, pcs["arm2"])]
    commits: dict[int, list[tuple[int, int]]] = defaultdict(list)
    uart: list[int] = []
    handlers: list[int] = []
    registers: list[tuple[int, int]] = []
    register_cycles: list[int] = []
    requests: list[tuple[bool, int]] = []
    alias_starts: list[tuple[int, int]] = []
    gen = dut.soc.gen_cached_tier
    mtip_before = 0
    reads_seen = 0
    active = 0
    finished = 0
    for cycle in range(1, LIMIT + 1):
        await RisingEdge(dut.i_clk)
        for prefix in ("dbg_commit_", "dbg_commit_2_"):
            if int(getattr(cpu, prefix + "valid").value):
                pc = int(getattr(cpu, prefix + "pc").value)
                commits[pc].append((cycle, int(getattr(cpu, prefix + "value").value)))
                if pc == HANDLER:
                    handlers.append(cycle)
                    if active < len(windows):
                        windows[active].handler.append(cycle)
                for index, window in enumerate(windows):
                    if pc == window.arm and window.armed is None:
                        window.armed = cycle
                        active = index
                        ram.stall.add("r")
                if pc == pcs["end"] and not finished:
                    finished = cycle
        for _, address, *_ in ram.reads[reads_seen:]:
            for window in windows:
                if window.armed is not None and address == window.line:
                    window.ar.append(cycle)
        reads_seen = len(ram.reads)
        if int(gen.alias_start.value):
            alias_starts.append((cycle, int(dut.soc.local_addr.value)))
            for window in windows:
                if window.armed is not None and alias_starts[-1][1] == window.alias:
                    window.starts.append(cycle)
        mtip = int(dut.soc.mtip_registered.value)
        if mtip and not mtip_before:
            current = windows[active]
            if current.armed is not None and current.rise is None:
                current.rise = cycle
        mtip_before = mtip
        if int(dut.o_uart_wr_en.value):
            uart.append(int(dut.o_uart_wr_data.value))
        if int(engine.i_wr_en.value):
            registers.append(
                (int(engine.i_wr_offset.value), int(engine.i_wr_data.value))
            )
            register_cycles.append(cycle)
        if int(engine.o_dma_req_valid.value) and int(engine.i_dma_req_ready.value):
            requests.append(
                (
                    bool(int(engine.o_dma_req_write.value)),
                    int(engine.o_dma_req_addr.value),
                )
            )
        window = windows[min(active, len(windows) - 1)]
        if window.armed is not None and window.release is None:
            # Never release before the request has left. Release a short time
            # after the timer rose, so the interrupt rises while the response
            # is outstanding, or give up if it never rises.
            if window.ar and (
                (window.rise is not None and cycle >= window.rise + HOLD)
                or cycle >= window.ar[0] + GIVE_UP
            ):
                ram.stall.discard("r")
                window.release = cycle
            else:
                assert cycle - window.armed < 6000, (
                    f"{window.kind} alias read never reached DDR"
                )
        if finished and cycle >= finished + 30:
            break
    else:
        raise AssertionError(
            f"program did not finish: last commits "
            f"{ {hex(p): c[-1] for p, c in list(commits.items())[-6:]} } uart={uart} windows="
            f"{[(w.kind, w.armed, w.ar, w.release, w.handler) for w in windows]}"
        )

    problems: list[tuple[str, str]] = []

    def check(name: str, function: Any, *args: Any) -> Any:
        """Run one check and keep going so one run reports every failing claim."""
        try:
            return function(*args)
        except AssertionError as error:
            problems.append((name, str(error)))
        return None

    def once(name: str) -> int:
        """Value of an instruction that retired exactly once."""
        seen = commits.get(pcs[name], [])
        assert len(seen) == 1, f"{name} retired {len(seen)} times"
        return seen[0][1] & MASK64

    def expect(name: str, want: int) -> None:
        got = once(name)
        assert got == want, f"{name} read {got:#x}, want {want:#x}"

    def require(condition: bool, message: str) -> None:
        assert condition, message

    bins: dict[str, str] = {}
    traps: dict[str, tuple[int, int]] = {}
    check(
        "retired once",
        ev.check_exactly_once,
        commits,
        [
            pcs[n]
            for n in (
                "store",
                "alias_s",
                "warm1",
                "warm2",
                "win1",
                "win2",
                "start",
                "status",
            )
        ]
        + [pcs[f"d{i}"] for i in range(8)],
    )
    check("alias read behind the dirty store", expect, "alias_s", PATTERN)
    check("warm NC alias", expect, "warm1", WARM[PA_C1 + 0x40])
    check("warm IO alias", expect, "warm2", WARM[PA_C2 + 0x40])
    check("cold NC alias value", expect, "win1", COLD[PA_C1])
    check("cold IO alias value", expect, "win2", COLD[PA_C2])
    # Each handler run sends its marker, then mepc as two bytes.
    mepcs = [uart[i + 1] | uart[i + 2] << 8 for i in range(0, len(uart) - 2, 3)]
    for number, window in enumerate(windows):
        check(
            f"{window.kind} alias requests",
            ev.check_alias_requests,
            window.kind,
            window.line,
            [window.line] * len(window.ar),
        )
        where = check(
            f"{window.kind} interrupt window",
            ev.classify_window,
            window.ar,
            window.release or 0,
            window.rise or 0,
        )
        bins[window.kind] = where or "unclassified"
        mepc = mepcs[number] if number < len(mepcs) else 0
        load_pc = pcs["win1" if number == 0 else "win2"]
        traps[window.kind] = (mepc, load_pc)
        check(
            f"{window.kind} replay contract",
            ev.check_interrupt_contract,
            window.kind,
            where or "before",
            len(window.starts),
            mepc,
            load_pc,
        )
    check(
        "one interrupt per armed timer",
        require,
        len(handlers) == 2,
        f"handler runs {handlers}",
    )
    check(
        "interrupt marker bytes",
        require,
        len(uart) == 6 and uart[0::3] == [0x57, 0x57],
        f"UART bytes {uart}",
    )

    # Engine: exactly one START, written after the IO read's response, with the
    # registers in program order, and the polled status moving BUSY to DONE.
    setup = [
        (ev.ENGINE_SRC, PA_S),
        (ev.ENGINE_DST, PA_D),
        (ev.ENGINE_LEN, 64),
        (ev.ENGINE_MODE, ev.MODE_STATUS),
        (ev.ENGINE_STATUS_ADDR, PA_E),
        (ev.ENGINE_STATUS_VALUE, STATUS_VALUE),
    ]
    check("engine register writes", ev.check_engine_registers, registers, setup)
    check(
        "engine data and status writes", ev.check_engine_data, requests, PA_D, 64, PA_E
    )
    polls = [v for _, v in commits.get(pcs["poll"], [])]
    check("status polls", ev.check_status_polls, polls)
    start_cycle = register_cycles[-1] if register_cycles else 0
    io = windows[1]

    def start_follows_read() -> None:
        """Require the START write to follow the older IO read's retirement."""
        assert io.release is not None, "the IO response was never released"
        read_retired = commits[pcs["win2"]][0][0]
        assert io.release < read_retired < start_cycle, (
            f"released {io.release}, IO read retired {read_retired}, START written {start_cycle}"
        )

    check("START after the held IO read", start_follows_read)
    # How far each register write precedes the retirement record of its store.
    stores = [pcs[f"setup{o:02x}"] for o, _ in setup] + [pcs["start"]]
    lags = [
        commits[pc][0][0] - cycle if commits.get(pc) else None
        for pc, cycle in zip(stores, register_cycles, strict=False)
    ]
    check("status word", expect, "status", STATUS_VALUE)
    copied = b"".join(
        (commits[pcs[f"d{i}"]][0][1] & MASK64).to_bytes(8, "little")
        if commits.get(pcs[f"d{i}"])
        else b"?" * 8
        for i in range(8)
    )
    check(
        "copied bytes equal the ordered image",
        require,
        copied == want_s,
        f"copied {copied.hex()} != ordered image {want_s.hex()}",
    )
    check("slave violations", require, not ram.violations, f"{ram.violations}")

    dut._log.info(
        "rva23_alias_device: windows %s; DDR AR cycles %s; CPU alias launches %s; "
        "timer rose %s; response released %s; handler %s; trap (mepc, load) %s; "
        "START written %d; register write to store retirement lags %s; "
        "status polls %s; engine requests %s; uart %s; R fires %s; %d cycles",
        bins,
        [w.ar for w in windows],
        [w.starts for w in windows],
        [w.rise for w in windows],
        [w.release for w in windows],
        [w.handler for w in windows],
        {k: (hex(a), hex(b)) for k, (a, b) in traps.items()},
        start_cycle,
        lags,
        polls,
        [(w, hex(a)) for w, a in requests],
        [hex(b) for b in uart],
        ram.r_fires[-4:],
        finished,
    )
    for name, message in problems:
        dut._log.error("FAIL %s: %s", name, message)
    assert not problems, f"{len(problems)} failed claims, first: {problems[0]}"
    inside = [kind for kind, where in bins.items() if where == "inside"]
    assert inside, (
        f"no timer interrupt landed inside an alias window: {bins}; the cross stays open"
    )
