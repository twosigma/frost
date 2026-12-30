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

"""Drive RISC-V External Debug 0.13.2 checks through platform_top's JTAG TAP."""

import os
from collections import Counter
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.handle import Immediate
from cocotb.triggers import ClockCycles, FallingEdge, Timer

from cocotb_tests.bram_programmer import program_bram_image
from cocotb_tests.debug.jtag_dtm import (
    ABSTRACTCS_BUSY,
    CMDERR_BUSY,
    CMDERR_HALT_RESUME,
    CMDERR_NONE,
    CMDERR_NOT_SUPPORTED,
    CSR_DCSR,
    CSR_DPC,
    CSR_MSTATUS,
    DCSR_CAUSE_HALTREQ,
    DCSR_CAUSE_MASK,
    DCSR_CAUSE_SHIFT,
    DM_ABSTRACTCS,
    DM_COMMAND,
    DM_DATA0,
    DM_DATA1,
    DM_DMCONTROL,
    DM_PROGBUF0,
    DMCONTROL_DMACTIVE,
    DMCONTROL_HALTREQ,
    DMCONTROL_NDMRESET,
    DMCONTROL_RESUMEREQ,
    DMI_OP_NOP,
    DMI_OP_READ,
    DMI_OP_WRITE,
    DMI_STATUS_OK,
    DMSTATUS_ALLHALTED,
    DMSTATUS_ALLHAVERESET,
    DMSTATUS_ALLRESUMEACK,
    DMSTATUS_ALLRUNNING,
    DMSTATUS_ALLUNAVAIL,
    DMSTATUS_ANYHAVERESET,
    DMSTATUS_AUTHENTICATED,
    DMSTATUS_IMPEBREAK,
    DTMCS_DMIHARDRESET,
    DTMCS_DMIRESET,
    INSN_EBREAK,
    INSN_FENCE,
    INSN_FENCE_I,
    INSN_NOP,
    INSN_YMODESWY,
    DebugModule,
    Dtm,
    JtagDriver,
    addi,
    csrr,
    load,
    store,
)
from cocotb_tests.test_real_program import cpu_clock, start_cpu_clock
from config import RVY, RVY_HYBRID
from encoders.instruction_encode import Opcode, UType, enc_b, enc_j

BOOT_ADDR = 0x1000
BOOT_STORE_ADDR = 0x400
BOOT_STORE_SENTINEL = 0x5A
SYSRESET_FLAG_ADDR = 0x408
# Clear the marker once per boot, then spin.
BOOT_STORE_IMAGE = [
    (BOOT_ADDR, store(0, 0, 4, BOOT_STORE_ADDR)),
    (BOOT_ADDR + 4, enc_j(0, 0)),
    (BOOT_STORE_ADDR, BOOT_STORE_SENTINEL),
]
# First boot clears the one-shot flag, waits for i_uart_rx_valid so the
# debugger can activate and assert haltreq while the loader owns BRAM,
# then triggers SYSRESET. The reboot clears the marker and spins at +8.
SYSRESET_BOOT_IMAGE = [
    (BOOT_ADDR, store(0, 0, 4, BOOT_STORE_ADDR)),
    (BOOT_ADDR + 4, load(5, 0, 4, SYSRESET_FLAG_ADDR)),
    (BOOT_ADDR + 8, enc_b(0, 5, 0, 0)),
    (BOOT_ADDR + 12, store(0, 0, 4, SYSRESET_FLAG_ADDR)),
    (BOOT_ADDR + 16, UType.encode(0x40000, 6, Opcode.LUI)),
    (BOOT_ADDR + 20, load(5, 6, 4, 0x24)),
    (BOOT_ADDR + 24, enc_b(0, 5, 0, -4)),
    (BOOT_ADDR + 28, UType.encode(0x4002F, 6, Opcode.LUI)),
    (BOOT_ADDR + 32, UType.encode(0x7, 7, Opcode.LUI)),
    (BOOT_ADDR + 36, addi(7, 7, 0x777)),
    (BOOT_ADDR + 40, store(7, 6, 2, 0)),
    (BOOT_ADDR + 44, enc_j(0, 0)),
    (BOOT_STORE_ADDR, BOOT_STORE_SENTINEL),
    (SYSRESET_FLAG_ADDR, 1),
]
READ_X5 = 0x0032_1005
POSTEXEC_ONLY = 0x0004_0000
DM_PROGBUF7 = DM_PROGBUF0 + 7


async def _start_dtm(
    dut: Any, *, hold_reset: bool = False, image: list[tuple[int, int]] | None = None
) -> Dtm:
    """Load the BRAM image, then reset the TAP to select IDCODE."""
    jtag = JtagDriver(dut, half_period=1)
    dut.i_instr_mem_en.value = 0
    dut.i_instr_mem_we.value = 0
    dut.i_external_interrupt.value = 0
    dut.i_uart_rx_valid.value = 0
    # With external DDR, system reset alone leaves the AXI fabric live.
    dut.i_ddr_axi_rst.value = 1
    dut.i_rst.value = 1
    dut.i_power_on_rst.value = 1
    await Timer(1, unit="ps")
    Clock(dut.i_clk, 10, unit="ns").start()
    Clock(dut.i_clk_div4, 40, unit="ns").start()
    assert bool(int(dut.ASYNC_CPU_CLOCK.value)) == bool(
        os.environ.get("FROST_CPU_PERIOD_PS")
    )
    start_cpu_clock(dut)
    await ClockCycles(dut.i_clk_div4, 4)
    dut.i_power_on_rst.value = 0
    await ClockCycles(dut.i_clk_div4, 4)
    if image is None:
        image = [(BOOT_ADDR, addi(5, 0, 0x5A)), (BOOT_ADDR + 4, enc_j(0, 0))]
    await program_bram_image(dut, image)
    await FallingEdge(dut.i_clk)
    dut.i_ddr_axi_rst.value = 0
    if not hold_reset:
        dut.i_rst.value = 0
    await jtag.reset()
    dtm = Dtm(jtag, idle_cycles=3)
    dtm.trace = os.environ.get("FROST_DMI_TRACE") == "1"
    return dtm


async def _start(
    dut: Any, *, halt: bool = True, image: list[tuple[int, int]] | None = None
) -> DebugModule:
    """Connect the debugger to a running hart and optionally halt it."""
    dm = DebugModule(await _start_dtm(dut, image=image))
    await dm.activate()
    status = await dm.wait_status(DMSTATUS_ALLRUNNING)
    assert not status & (DMSTATUS_ALLHALTED | DMSTATUS_ALLUNAVAIL)
    if halt:
        await dm.halt()
    return dm


@cocotb.test()
async def test_halt_overrides_resume(dut: Any) -> None:
    """The DM ignores resumereq when haltreq is also set (§3.12.2)."""
    dm = await _start(dut)
    before = await dm.dmstatus()
    ack = 0b11 << 16  # allresumeack and anyresumeack survive a quick re-halt
    assert before & DMSTATUS_ALLHALTED and not before & ack
    control = DMCONTROL_DMACTIVE | DMCONTROL_HALTREQ | DMCONTROL_RESUMEREQ
    await dm.dtm.write(DM_DMCONTROL, control)
    for _ in range(8):
        status = await dm.dmstatus()
        if status & ack:
            break
        assert status & DMSTATUS_ALLHALTED
    cocotb.log.info(
        f"dmstatus={before:#010x} dmcontrol<={control:#010x} "
        f"dmstatus={status:#010x} resumeack={(status & ack) >> 16:#04b}"
    )
    assert (status & ack) >> 16 == 0


@cocotb.test()
async def test_narrow_read_preserves_data1(dut: Any) -> None:
    """A 32-bit read updates only data0 (§3.6 Table 3.1 and §3.6.1.1)."""
    dm = await _start(dut)
    await dm.write_gpr(5, 0x1122_3344_5566_7788)
    # A stale data0 from the write would also equal the expected result.
    await dm.dtm.write(DM_DATA0, 0)
    await dm.dtm.write(DM_DATA1, 0xDEAD_BEEF)
    assert await dm.dtm.read(DM_DATA1) == 0xDEAD_BEEF
    err = await dm.command(0x0022_1005)
    lo = await dm.dtm.read(DM_DATA0)
    hi = await dm.dtm.read(DM_DATA1)
    cocotb.log.info(
        f"data1<=0xdeadbeef command<=0x00221005 cmderr={err} "
        f"data0={lo:#010x} data1={hi:#010x}"
    )
    assert lo == 0x5566_7788
    assert hi == 0xDEAD_BEEF


if RVY:

    @cocotb.test()
    async def test_rvy_postexec_full_ddata(dut: Any) -> None:
        """With RVY, transfer=1 + postexec=1 moves full capabilities in progbuf."""
        from cocotb_tests.debug.test_debug_rvy import _check_postexec_full_ddata

        dm = await _start(dut)
        await _check_postexec_full_ddata(dm)
        if RVY_HYBRID:
            await dm.exec_progbuf([INSN_YMODESWY])
            await _check_postexec_full_ddata(dm)


async def _start_countdown(dm: DebugModule) -> None:
    # Leave several complete DMI scans between starting the loop and ebreak.
    await dm.write_gpr(5, 1024)
    await dm.write_progbuf(
        [addi(5, 5, -1), enc_b(0, 5, 1, -4), INSN_EBREAK]  # bnez x5, -4
    )
    assert await dm.cmderr() == CMDERR_NONE
    await dm.dtm.write(DM_COMMAND, POSTEXEC_ONLY)
    cs = await dm.abstractcs()
    cocotb.log.info(
        f"command<={POSTEXEC_ONLY:#010x} before access abstractcs={cs:#010x}"
    )
    assert cs & ABSTRACTCS_BUSY, "countdown did not stay busy"


async def _finish_countdown(dm: DebugModule) -> int:
    cs = await dm.abstractcs()
    assert cs & ABSTRACTCS_BUSY, "access missed the busy window"
    # Only the value once busy clears is defined (§3.12.6).
    err = await dm.wait_command()
    if err:
        await dm.clear_cmderr()
    count = await dm.read_gpr(5)
    cocotb.log.info(
        f"after access abstractcs={cs:#010x} completed cmderr={err} x5={count}"
    )
    assert count == 0, "program did not finish the countdown"
    return err


@cocotb.test()
async def test_countdown_controls(dut: Any) -> None:
    """The loop succeeds alone, and a data read during it reports busy."""
    dm = await _start(dut)
    await _start_countdown(dm)
    assert await _finish_countdown(dm) == CMDERR_NONE
    await _start_countdown(dm)
    await dm.dtm.read(DM_DATA0)
    assert await _finish_countdown(dm) == CMDERR_BUSY


@cocotb.test()
async def test_abstractcs_write_while_busy(dut: Any) -> None:
    """Writing zero to abstractcs during a command reports busy (§3.12.6)."""
    dm = await _start(dut)
    await _start_countdown(dm)
    await dm.dtm.write(DM_ABSTRACTCS, 0)
    cocotb.log.info("abstractcs<=0")
    assert await _finish_countdown(dm) == CMDERR_BUSY


@cocotb.test()
async def test_progbuf_read_while_busy(dut: Any) -> None:
    """Program buffer reads during a command report busy (§§3.12.6, 3.12.12)."""
    dm = await _start(dut)
    await _start_countdown(dm)
    word = await dm.dtm.read(DM_PROGBUF0)
    cocotb.log.info(f"progbuf0={word:#010x}")
    assert await _finish_countdown(dm) == CMDERR_BUSY


@cocotb.test()
async def test_command_reads_zero(dut: Any) -> None:
    """Both write-only command fields read as zero (§3.12.7 and Table 1.2)."""
    dm = await _start(dut)
    for command, expected in (
        (READ_X5, CMDERR_NONE),
        (READ_X5 | (0xFF << 24), CMDERR_NOT_SUPPORTED),
    ):
        err = await dm.command(command, expect=expected)
        value = await dm.dtm.read(DM_COMMAND)
        cocotb.log.info(f"command<={command:#010x} cmderr={err} command={value:#010x}")
        assert value == 0


@cocotb.test()
async def test_unsupported_option_while_running(dut: Any) -> None:
    """Unsupported options report error 2 even on a running hart (§§3.6, 3.12.6)."""
    dm = await _start(dut, halt=False)
    postincrement = READ_X5 | (1 << 19)
    status = await dm.dmstatus()
    assert status & DMSTATUS_ALLRUNNING and not status & DMSTATUS_ALLUNAVAIL
    await dm.dtm.write(DM_COMMAND, postincrement)
    running = await dm.wait_command()
    await dm.clear_cmderr()
    assert await dm.cmderr() == CMDERR_NONE
    plain = await dm.command(READ_X5, expect=CMDERR_HALT_RESUME)
    await dm.clear_cmderr()
    await dm.halt()
    halted = await dm.command(postincrement, expect=CMDERR_NOT_SUPPORTED)
    cocotb.log.info(
        f"dmstatus={status:#010x} command<={postincrement:#010x} "
        f"running cmderr={running} plain running={plain} postincrement halted={halted}"
    )
    assert running == CMDERR_NOT_SUPPORTED


@cocotb.test()
async def test_dmihardreset_forgets_request(dut: Any) -> None:
    """Hard reset frees the DTM before the outstanding reply arrives (§6.1.4)."""
    dtm = await _start_dtm(dut, hold_reset=True)
    # System reset delays the response. Use single scans so retries cannot
    # hide busy, and access only dmcontrol during reset (§3.2).
    first, _, _ = await dtm.dmi_scan(DMI_OP_READ, DM_DMCONTROL, 0)
    assert first == DMI_STATUS_OK
    before = await dtm.dtmcs_write(DTMCS_DMIHARDRESET)
    cleared = await dtm.dtmcs_read()
    assert (before >> 10) & 3 == DMI_STATUS_OK
    assert cleared & 0xF == 1 and (cleared >> 10) & 3 == DMI_STATUS_OK
    status, _, _ = await dtm.dmi_scan(DMI_OP_WRITE, DM_DMCONTROL, DMCONTROL_DMACTIVE)
    sticky = (await dtm.dtmcs_read() >> 10) & 3
    cocotb.log.info(
        f"rst=1 read dmcontrol capture={first} dtmcs={before:#010x} "
        f"dtmcs<={DTMCS_DMIHARDRESET:#010x} dtmcs={cleared:#010x} "
        f"dmcontrol<=1 capture={status} dmistat={sticky}"
    )
    assert sticky == status

    # Let the DM answer, clear sticky status and see whether the write ran.
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    await dtm.jtag.idle(16)
    await dtm.dtmcs_write(DTMCS_DMIRESET)
    control = await dtm.read(DM_DMCONTROL)
    await dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
    active = await dtm.read(DM_DMCONTROL)
    cocotb.log.info(f"rst=0 dmcontrol={control:#x} dmcontrol<=1 read={active:#x}")
    assert active == DMCONTROL_DMACTIVE and dtm.busy_retries == 0
    assert control == DMCONTROL_DMACTIVE
    assert status == DMI_STATUS_OK


@cocotb.test()
async def test_inactive_dmstatus(dut: Any) -> None:
    """Inactive dmstatus retains version and authenticated (§§3.12.1, 3.12.2)."""
    dm = await _start(dut, halt=False)
    await dm.dtm.write(DM_DMCONTROL, 0)
    await ClockCycles(dut.i_clk, 8)
    control = await dm.dtm.read(DM_DMCONTROL)
    assert control == 0
    inactive = await dm.dmstatus()
    await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
    active = await dm.dmstatus()
    cocotb.log.info(
        f"dmcontrol={control:#x} dmstatus={inactive:#010x} "
        f"dmcontrol<=1 dmstatus={active:#010x}"
    )
    fields = DMSTATUS_AUTHENTICATED | 0xF
    expected = DMSTATUS_AUTHENTICATED | 2
    assert active & fields == expected
    assert inactive & fields == expected


@cocotb.test()
async def test_idcode_manufacturer(dut: Any) -> None:
    """The generic TAP must report a JEP106 manufacturer ID (§6.1.3)."""
    dtm = await _start_dtm(dut)
    # Shift the default DR first, before any instruction scan.
    idcode = await dtm.jtag.scan_dr(0, 32)
    manufacturer = (idcode >> 1) & 0x7FF
    identity = manufacturer & 0x7F
    cocotb.log.info(
        f"reset IDCODE={idcode:#010x} ManufId={manufacturer:#05x} "
        f"bank={manufacturer >> 7} identity={identity}"
    )
    assert idcode & 1
    assert idcode == await dtm.idcode()
    assert 1 <= identity <= 126, f"invalid JEP106 identity {identity}"


async def _store_ebreak(dm: DebugModule, initial: int) -> int:
    """Replace progbuf7 relative to the PC and read it via the hart and DMI."""
    await dm.write_gpr(6, INSN_EBREAK)
    await dm.write_gpr(7, 0)
    await dm.dtm.write(DM_PROGBUF7, initial)
    await dm.write_progbuf(
        [
            UType.encode(0, 5, Opcode.AUIPC),
            store(6, 5, 4, 28),
            INSN_FENCE_I,
            load(7, 5, 4, 28),
            INSN_EBREAK,
        ]
    )
    assert await dm.dtm.read(DM_PROGBUF7) == initial
    err = await dm.command(POSTEXEC_ONLY)
    loaded = await dm.read_gpr(7)
    word = await dm.dtm.read(DM_PROGBUF7)
    cocotb.log.info(
        f"progbuf7<={initial:#010x} command<={POSTEXEC_ONLY:#010x} "
        f"cmderr={err} x7={loaded:#010x} progbuf7={word:#010x}"
    )
    assert loaded == INSN_EBREAK
    return word


@cocotb.test()
async def test_progbuf_store_readback(dut: Any) -> None:
    """DMI reads reflect hart stores to the program buffer (§§3.7, 3.12.12)."""
    dm = await _start(dut)
    assert (await dm.abstractcs() >> 24) & 0x1F == 8
    assert await dm.dmstatus() & DMSTATUS_IMPEBREAK
    assert not (await dm.read_csr(CSR_MSTATUS)) & (1 << 17), "MPRV set"
    nop_readback = await _store_ebreak(dm, INSN_NOP)

    # Repeat with an observable instruction at word 7, then change only word 0.
    increment = addi(8, 8, 1)
    await dm.write_gpr(8, 0x42)
    addi_readback = await _store_ebreak(dm, increment)
    assert await dm.read_gpr(8) == 0x42
    jump = enc_j(0, 28)
    await dm.dtm.write(DM_PROGBUF0, jump)
    await dm.command(POSTEXEC_ONLY)
    x8 = await dm.read_gpr(8)
    after_jump = await dm.dtm.read(DM_PROGBUF7)
    # A DMI rewrite of word 7 makes the same jump execute the increment.
    await dm.dtm.write(DM_PROGBUF7, increment)
    await dm.command(POSTEXEC_ONLY)
    control = await dm.read_gpr(8)
    cocotb.log.info(
        f"progbuf0<={jump:#010x} x8=0x42->{x8:#x} progbuf7={after_jump:#010x} "
        f"progbuf7<={increment:#010x} x8={control:#x}"
    )
    assert x8 == 0x42 and control == 0x43
    readbacks = (nop_readback, addi_readback, after_jump)
    assert readbacks == (INSN_EBREAK,) * 3


async def _watch_boot_stores(dut: Any, writes: list[tuple[int, int]]) -> None:
    """Record writes to the marker at the BRAM port on the SoC clock."""
    bram = dut.soc.data_memory
    edge = FallingEdge(dut.i_clk)
    while True:
        # The next rising edge samples the address and byte enables.
        await edge
        mask = int(bram.i_port_b_byte_write_enable.value)
        if mask and int(bram.port_b_word_address.value) == BOOT_STORE_ADDR // 8:
            writes.append((mask, int(bram.i_port_b_write_data.value) & 0xFFFF_FFFF))


@cocotb.test()
@cocotb.parametrize(source=("ndmreset", "sysreset", "ddr_axi_rst"))
async def test_first_halt_out_of_reset_before_park_write(dut: Any, source: str) -> None:
    """A held halt request prevents the boot store while the loader owns BRAM."""
    image = SYSRESET_BOOT_IMAGE if source == "sysreset" else BOOT_STORE_IMAGE
    dm = DebugModule(await _start_dtm(dut, image=image))
    halt = DMCONTROL_DMACTIVE | DMCONTROL_HALTREQ
    clk = cpu_clock(dut)
    module = dut.soc.u_debug_module
    await FallingEdge(dut.i_clk_div4)
    dut.i_instr_mem_addr.value = 0
    dut.i_instr_mem_we.value = 0
    dut.i_instr_mem_en.value = 1
    await dm.activate()
    writes: list[tuple[int, int]] = []
    watcher: Any = None
    try:
        if source == "ndmreset":
            await dm.dtm.write(DM_DMCONTROL, halt | DMCONTROL_NDMRESET)
            for _ in range(32):
                if int(dut.soc.o_cpu_rst.value):
                    break
                await FallingEdge(clk)
            assert int(dut.soc.o_cpu_rst.value)
            assert not int(module.slice_clean.value)
            # Observe only stores after this reset. Keep the programming port
            # busy long enough for the boot image to run if the halt is missed.
            watcher = cocotb.start_soon(_watch_boot_stores(dut, writes))
            await dm.dtm.write(DM_DMCONTROL, halt)
        elif source == "sysreset":
            await dm.dtm.write(DM_DMCONTROL, halt)
            assert not int(module.slice_clean.value)
            assert not int(module.o_ndmreset.value)
            assert not int(dut.soc.sysreset_q.value)
            await FallingEdge(dut.i_clk)
            dut.i_uart_rx_valid.value = 1
            for _ in range(1000):
                if int(dut.soc.sysreset_q.value) and int(dut.soc.o_cpu_rst.value):
                    break
                await FallingEdge(dut.i_clk)
            assert int(dut.soc.sysreset_q.value) and int(dut.soc.o_cpu_rst.value)
            dut.i_uart_rx_valid.value = 0
            watcher = cocotb.start_soon(_watch_boot_stores(dut, writes))
        else:
            assert not int(dut.USE_BEHAVIORAL_DDR.value)
            await dm.dtm.write(DM_DMCONTROL, halt)
            assert not int(module.slice_clean.value)
            assert not int(module.o_ndmreset.value)
            await FallingEdge(dut.i_clk)
            dut.i_ddr_axi_rst.value = 1
            for _ in range(32):
                if int(dut.soc.o_cpu_rst.value):
                    break
                await FallingEdge(clk)
            assert int(dut.soc.o_cpu_rst.value)
            watcher = cocotb.start_soon(_watch_boot_stores(dut, writes))
            await ClockCycles(dut.i_clk, 8)
            await FallingEdge(dut.i_clk)
            dut.i_ddr_axi_rst.value = 0

        await ClockCycles(clk, 1024)
        assert await dm.dtm.read(DM_DMCONTROL) == DMCONTROL_DMACTIVE
        assert (await dm.dmstatus()) & DMSTATUS_ALLUNAVAIL
        if source == "sysreset":
            assert not int(dut.soc.sysreset_q.value)
        await FallingEdge(dut.i_clk_div4)
        dut.i_instr_mem_en.value = 0
        status = await dm.wait_status(DMSTATUS_ALLHALTED)
        assert status & DMSTATUS_ALLHAVERESET
        await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
        dpc = await dm.read_dpc()
        assert dpc == BOOT_ADDR and not writes, (hex(dpc), writes)

        # Control for the boot image and bus monitor.
        await dm.resume()
        await dm.halt()
        spin_pc = BOOT_ADDR + (8 if source == "sysreset" else 4)
        assert await dm.read_dpc() == spin_pc
        assert writes == [(0xF, 0)], writes
    finally:
        dut.i_instr_mem_en.value = 0
        dut.i_uart_rx_valid.value = 0
        dut.i_ddr_axi_rst.value = 0
        if watcher is not None:
            watcher.cancel()


@cocotb.test()
@cocotb.parametrize(source=("sysreset", "ddr_axi_rst"), offset=(-1, 0, 1))
async def test_first_halt_at_reset_release_edge(
    dut: Any, source: str, offset: int
) -> None:
    """Align a JTAG halt write with the last common-clock CPU reset edge."""
    if int(dut.ASYNC_CPU_CLOCK.value):
        return
    assert not int(dut.USE_BEHAVIORAL_DDR.value)
    image = SYSRESET_BOOT_IMAGE if source == "sysreset" else BOOT_STORE_IMAGE
    dm = DebugModule(await _start_dtm(dut, image=image))
    jtag = dm.dtm.jtag
    module = dut.soc.u_debug_module
    await FallingEdge(dut.i_clk_div4)
    dut.i_instr_mem_addr.value = 0
    dut.i_instr_mem_we.value = 0
    dut.i_instr_mem_en.value = 1
    await dm.activate()

    # DMI is selected. Shift the halt request and pause TCK before Update-DR.
    control = DMCONTROL_DMACTIVE | DMCONTROL_HALTREQ
    packet = (DM_DMCONTROL << 34) | (control << 2) | DMI_OP_WRITE
    for tms in (1, 0, 0):
        await jtag.clock(tms, 0)
    for bit in range(41):
        await jtag.clock(int(bit == 40), (packet >> bit) & 1)
    await jtag.clock(1, 0)

    writes: list[tuple[int, int]] = []
    watcher: Any = None
    releaser: Any = None
    try:
        await FallingEdge(dut.i_clk)
        if source == "sysreset":
            dut.i_uart_rx_valid.value = 1
            for _ in range(1000):
                await FallingEdge(dut.i_clk)
                if int(dut.soc.sysreset_q.value):
                    break
            assert int(dut.soc.sysreset_q.value)
            dut.i_uart_rx_valid.value = 0
            # S0 raises SYSRESET, S64 clears it, S65 drops rst_core and S66
            # drops o_cpu_rst. Update at S63 lands the DMI write at S66.
            await ClockCycles(dut.i_clk, 62 + offset)
            await FallingEdge(dut.i_clk)
        else:
            dut.i_ddr_axi_rst.value = 1
            await ClockCycles(dut.i_clk, 8)
            await FallingEdge(dut.i_clk)
            assert int(dut.soc.rst_core.value) and int(dut.soc.o_cpu_rst.value)

            async def release_fabric() -> None:
                await ClockCycles(dut.i_clk, 2 - offset)
                await FallingEdge(dut.i_clk)
                dut.i_ddr_axi_rst.value = 0

            releaser = cocotb.start_soon(release_fabric())

        watcher = cocotb.start_soon(_watch_boot_stores(dut, writes))
        await jtag.clock(0, 0)
        await ClockCycles(dut.i_clk, 1)
        await FallingEdge(dut.i_clk)
        assert int(module.dmi_write.value)
        assert int(module.i_dmi_req_addr.value) == DM_DMCONTROL
        assert int(dut.soc.rst_core.value) == int(offset < 0)
        assert int(dut.soc.o_cpu_rst.value) == int(offset <= 0)
        assert not int(module.slice_clean.value)
        await jtag.idle(3)
        response = await dm.dtm.dmi_scan(DMI_OP_NOP, DM_DMCONTROL, 0)
        assert response[0] == DMI_STATUS_OK
        await ClockCycles(dut.i_clk, 1024)
        status = await dm.dmstatus()
        if offset > 0:
            assert not int(module.o_ndmreset.value)
        await FallingEdge(dut.i_clk_div4)
        dut.i_instr_mem_en.value = 0
        await dm.wait_status(DMSTATUS_ALLHALTED)
        await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
        dpc = await dm.read_dpc()
        if offset <= 0:
            assert status & DMSTATUS_ALLUNAVAIL, hex(status)
            assert dpc == BOOT_ADDR and not writes, (hex(dpc), writes)
        else:
            assert status & DMSTATUS_ALLRUNNING, hex(status)
            assert not (status & DMSTATUS_ALLUNAVAIL), hex(status)
            spin_pc = BOOT_ADDR + (8 if source == "sysreset" else 4)
            assert dpc == spin_pc and writes == [(0xF, 0)], (hex(dpc), writes)
    finally:
        dut.i_instr_mem_en.value = 0
        dut.i_uart_rx_valid.value = 0
        dut.i_ddr_axi_rst.value = 0
        if releaser is not None:
            releaser.cancel()
        if watcher is not None:
            watcher.cancel()


@cocotb.test()
@cocotb.parametrize(after_fatal_stop=(False, True))
async def test_halt_out_of_reset_dpc(dut: Any, after_fatal_stop: bool) -> None:
    """Reset (§§3.2, 4.5, 4.8.2) must halt before executing at BOOT_ADDR."""
    dm = await _start(dut, image=BOOT_STORE_IMAGE)
    # The boot program only uses x0, leaving x5-x7 as scratch for the probes.
    read_marker = load(7, 0, 4, BOOT_STORE_ADDR, unsigned=True)
    await dm.exec_progbuf([csrr(5, CSR_DPC), read_marker])
    assert await dm.read_gpr(5) == BOOT_ADDR + 4
    assert await dm.read_gpr(7, size=32) == 0, "initial boot store did not run"
    await dm.exec_progbuf(
        [addi(7, 0, BOOT_STORE_SENTINEL), store(7, 0, 4, BOOT_STORE_ADDR), INSN_FENCE]
    )
    await dm.resume()

    havereset = DMSTATUS_ALLHAVERESET | DMSTATUS_ANYHAVERESET
    await dm.ack_havereset()
    assert not (await dm.dmstatus()) & havereset

    halt = DMCONTROL_DMACTIVE | DMCONTROL_HALTREQ
    cpu = dut.cpu
    if after_fatal_stop:
        # Inject at the adapter's registered error output. The CPU latches
        # the stop from this signal and core reset clears both registers.
        cpu.hart.uncached_adapter.o_fatal_error.value = Immediate(1)
        await dm.dtm.write(DM_DMCONTROL, halt)
        status = await dm.dmstatus()
        assert int(cpu.hart_fatal_stop_q.value), "the CPU did not latch the fatal stop"
        assert status & DMSTATUS_ALLUNAVAIL, f"fatally stopped hart status {status:#x}"
        assert not status & (DMSTATUS_ALLRUNNING | DMSTATUS_ALLHALTED | havereset)
        assert not int(cpu.o_debug_mode.value), "haltreq took effect during fatal stop"

    writes: list[tuple[int, int]] = []
    watcher = cocotb.start_soon(_watch_boot_stores(dut, writes))
    # Back-to-back DMI writes give the shortest reset pulse this driver issues.
    # Only dmcontrol accesses are defined while ndmreset is asserted.
    await dm.dtm.write(DM_DMCONTROL, halt | DMCONTROL_NDMRESET)
    await dm.dtm.write(DM_DMCONTROL, halt)
    status = await dm.wait_status(DMSTATUS_ALLHALTED)
    assert status & havereset == havereset, f"reset did not set both bits: {status:#x}"
    assert not status & DMSTATUS_ALLUNAVAIL and not int(cpu.hart_fatal_stop_q.value)
    assert int(dut.soc.u_debug_module.i_parked.value), "hart did not park after reset"
    await dm.exec_progbuf([csrr(5, CSR_DPC), csrr(6, CSR_DCSR), read_marker])
    dpc = await dm.read_gpr(5)
    cause = (await dm.read_gpr(6, size=32) & DCSR_CAUSE_MASK) >> DCSR_CAUSE_SHIFT
    assert cause == DCSR_CAUSE_HALTREQ
    assert dpc == BOOT_ADDR
    assert await dm.read_gpr(7, size=32) == BOOT_STORE_SENTINEL

    await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
    sticky = await dm.dmstatus()
    assert sticky & havereset == havereset, f"reset bits did not stick: {sticky:#x}"
    await dm.ack_havereset()
    acked = await dm.dmstatus()
    assert acked & DMSTATUS_ALLHALTED and not acked & havereset, f"{acked:#x}"
    assert not writes, f"boot store reached memory before resume: {writes}"

    resumed = await dm.resume()
    assert not resumed & havereset, (
        f"reset bits set again after acknowledgement: {resumed:#x}"
    )
    await dm.halt()
    await dm.exec_progbuf([read_marker])
    assert await dm.read_gpr(7, size=32) == 0, "boot store missing after resume"
    assert writes == [(0xF, 0)], f"expected one boot word store after resume: {writes}"
    watcher.cancel()
    cocotb.log.info(
        "after_fatal_stop=%s async_cpu_clock=%d dpc=%#x dcsr.cause=%d "
        "dmstatus=%#x acked=%#x boot stores before/after resume=0/%d",
        after_fatal_stop,
        int(dut.ASYNC_CPU_CLOCK.value),
        dpc,
        cause,
        status,
        acked,
        len(writes),
    )


@cocotb.test()
async def test_ndmreset_releases_halted_hart(dut: Any) -> None:
    """A halted hart runs after ndmreset unless haltreq is held (§3.2).

    The section also recommends keeping the halt state across a system reset.
    FROST follows its last paragraph, where the hart executes normally.
    test_halt_out_of_reset_dpc holds haltreq. Here the hart is halted past
    its boot store, so a second store shows that it restarted instead of
    resuming.
    """
    dm = await _start(dut, image=BOOT_STORE_IMAGE)
    read_marker = load(7, 0, 4, BOOT_STORE_ADDR, unsigned=True)
    await dm.exec_progbuf([csrr(5, CSR_DPC), read_marker])
    assert await dm.read_gpr(5) == BOOT_ADDR + 4
    assert await dm.read_gpr(7, size=32) == 0, "initial boot store did not run"
    await dm.exec_progbuf(
        [addi(7, 0, BOOT_STORE_SENTINEL), store(7, 0, 4, BOOT_STORE_ADDR), INSN_FENCE]
    )
    await dm.ack_havereset()
    havereset = DMSTATUS_ALLHAVERESET | DMSTATUS_ANYHAVERESET
    before = await dm.dmstatus()
    assert before & DMSTATUS_ALLHALTED and not before & havereset
    assert not int(dut.soc.u_debug_module.o_haltreq.value)

    writes: list[tuple[int, int]] = []
    watcher = cocotb.start_soon(_watch_boot_stores(dut, writes))
    await dm.ndmreset(True)
    held = await dm.dmstatus()
    assert held & DMSTATUS_ALLUNAVAIL and not held & DMSTATUS_ALLHALTED
    assert not writes
    await dm.ndmreset(False)
    await dm.wait_status(DMSTATUS_ALLRUNNING)
    for _ in range(4):
        status = await dm.dmstatus()
        assert status & DMSTATUS_ALLRUNNING and status & havereset == havereset
        assert not status & (DMSTATUS_ALLHALTED | DMSTATUS_ALLUNAVAIL)
        assert not status & DMSTATUS_ALLRESUMEACK, "reset acknowledged as a resume"
    assert writes == [(0xF, 0)], f"expected one new boot store: {writes}"

    await dm.halt()
    await dm.exec_progbuf([csrr(5, CSR_DPC), csrr(6, CSR_DCSR), read_marker])
    dpc = await dm.read_gpr(5)
    cause = (await dm.read_gpr(6, size=32) & DCSR_CAUSE_MASK) >> DCSR_CAUSE_SHIFT
    assert (dpc, cause) == (BOOT_ADDR + 4, DCSR_CAUSE_HALTREQ)
    assert await dm.read_gpr(7, size=32) == 0
    assert len(writes) == 1
    watcher.cancel()
    cocotb.log.info(
        "halted dmstatus=%#x ndmreset=%#x released=%#x boot stores=%s later dpc=%#x",
        before,
        held,
        status,
        writes,
        dpc,
    )


@cocotb.test()
async def test_system_reset_clears_module(dut: Any) -> None:
    """System reset without power-on reset restores the module's reset state.

    §3.12.2 allows a reset of the whole platform to do this. A held haltreq
    is dropped with the rest, and a DMI read started during the reset
    completes after it with the inactive value.
    """
    dm = await _start(dut)
    dtm = dm.dtm
    await dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE | DMCONTROL_HALTREQ)
    words = {DM_PROGBUF0: 0xA5A5_5A5A, DM_PROGBUF7: 0x5A5A_A5A5, DM_DATA0: 0x1234_5678}
    for addr, word in words.items():
        await dtm.write(addr, word)
    assert {addr: await dtm.read(addr) for addr in words} == words
    assert int(dut.soc.u_debug_module.o_haltreq.value)
    assert await dm.dmstatus() & DMSTATUS_ALLHALTED

    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 1
    status, _, _ = await dtm.dmi_scan(DMI_OP_READ, DM_DMCONTROL, 0)
    assert status == DMI_STATUS_OK
    await dtm.jtag.idle(16)
    assert int(dut.soc.u_dtm.busy.value), "the module answered during system reset"
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    await dtm.jtag.idle(16)
    status, control, _ = await dtm.dmi_scan(DMI_OP_NOP, DM_DMCONTROL, 0)
    assert (status, control) == (DMI_STATUS_OK, 0)
    inactive = await dm.dmstatus()
    assert inactive == DMSTATUS_IMPEBREAK | DMSTATUS_AUTHENTICATED | 2

    await dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
    running = await dm.wait_status(DMSTATUS_ALLRUNNING)
    assert not running & (DMSTATUS_ALLHALTED | DMSTATUS_ALLUNAVAIL)
    assert await dtm.read(DM_DMCONTROL) == DMCONTROL_DMACTIVE
    assert {addr: await dtm.read(addr) for addr in words} == dict.fromkeys(words, 0)
    assert await dm.dmstatus() & DMSTATUS_ALLRUNNING, "the old haltreq survived"
    await dm.halt()
    assert await dm.read_dpc() == BOOT_ADDR + 4
    cocotb.log.info(
        "after system reset dmcontrol=%#x dmstatus=%#x, reactivated=%#x",
        control,
        inactive,
        running,
    )


@cocotb.test()
@cocotb.parametrize(queued=(False, True))
async def test_ndmreset_cancels_resume(dut: Any, queued: bool) -> None:
    """A resume that ndmreset overtakes never reaches the hart.

    Either one write sets resumereq and ndmreset, or ndmreset arrives while
    the resume waits for a program-buffer word to reach memory. The hart then
    halts again with a clean slice, where a surviving request would release it.
    """
    dm = await _start(dut)
    module = dut.soc.u_debug_module
    cpu = dut.cpu.hart.cpu_inst
    clock = cpu_clock(dut)
    events: Counter[str] = Counter()

    async def watch() -> None:
        acknowledged = int(module.resumeack_q.value)
        while True:
            await FallingEdge(clock)
            previous, acknowledged = acknowledged, int(module.resumeack_q.value)
            events["go"] += int(module.o_go.value)
            events["dret"] += int(cpu.dret_taken.value)
            events["ack"] += int(acknowledged > previous)
            events["reset"] += int(module.i_core_in_reset.value)

    watcher = cocotb.start_soon(watch())
    # The watcher sees an ordinary resume.
    await dm.resume()
    await dm.halt()
    counts = dict(events)
    assert counts["go"] and counts["dret"] == counts["ack"] == 1, counts
    assert not counts["reset"], counts
    await dm.write_gpr(5, 0)  # the boot program loads 0x5A
    await dm.ack_havereset()
    events.clear()

    resume = DMCONTROL_DMACTIVE | DMCONTROL_RESUMEREQ
    if queued:
        await FallingEdge(dut.i_clk_div4)
        dut.i_instr_mem_en.value = 1  # the loader owns the port and writes nothing
        await dm.dtm.write(DM_PROGBUF0, INSN_NOP)
        await dm.dtm.write(DM_DMCONTROL, resume)
        assert int(module.res_busy.value) and not int(module.slice_clean.value)
        await dm.ndmreset(True)
    else:
        await dm.dtm.write(DM_DMCONTROL, resume | DMCONTROL_NDMRESET)
    assert events["reset"] and not int(module.res_busy.value)
    await dm.ndmreset(False)
    if RVY:
        # The first fetch waits for the clear of the low RAM's tags. Request
        # the halt when the boot has begun, as it has by now without RVY.
        master = dut.cpu.cluster_memory.memory_fabric.master
        while not int(master.tags_cleared_q.value):
            await FallingEdge(clock)
        await ClockCycles(clock, 64)
    await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE | DMCONTROL_HALTREQ)
    await dm.wait_status(DMSTATUS_ALLHALTED)
    await FallingEdge(dut.i_clk_div4)
    dut.i_instr_mem_en.value = 0
    await ClockCycles(clock, 256)
    assert int(module.slice_clean.value) and int(module.i_parked.value)
    status = await dm.dmstatus()
    assert status & DMSTATUS_ALLHALTED and status & DMSTATUS_ALLHAVERESET
    assert not status & DMSTATUS_ALLRESUMEACK
    counts = dict(events)
    cocotb.log.info("queued=%s dmstatus=%#x events=%s", queued, status, counts)
    assert not (counts["go"] or counts["dret"] or counts["ack"]), counts

    await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
    assert await dm.read_gpr(5) == 0x5A, "the hart did not reboot"
    assert await dm.read_dpc() == BOOT_ADDR + 4
    await dm.resume()
    assert events["dret"] == events["ack"] == 1, events
    watcher.cancel()
