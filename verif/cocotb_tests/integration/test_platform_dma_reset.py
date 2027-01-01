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

"""Check boot SRAM ordering and reset at the SoC's coherent DMA boundary."""

import os
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.handle import Immediate
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge, Timer

from cocotb_tests.axi.axi_models import AxiSlaveMemory
from cocotb_tests.axi.streams import Streams
from cocotb_tests.bram_programmer import program_bram_image
from cocotb_tests.cache_init_monitor import CacheInitMonitor
from cocotb_tests.rvy_pointers import rvy_pointer_instructions
from cocotb_tests.test_real_program import generate_divided_clock, prepare_program_start
from config import RVY, RVY_TAG_TABLE
from encoders.instruction_encode import enc_b, enc_i, enc_i_load, enc_j, enc_lui, enc_s


CPU_PERIOD_PS = int(os.environ.get("FROST_CPU_PERIOD_PS", "0"))


def _check_reset_leaves(dut: Any) -> None:
    """All CPU leaf banks must agree with the SoC's CPU reset."""
    cpu = dut.cpu
    reset = int(dut.soc.o_cpu_rst.value)
    for module in (
        cpu,
        cpu.hart,
        cpu.hart.cpu_inst,
        cpu.cluster_memory,
        cpu.cluster_memory.gen_coherent_tier.home,
    ):
        leaves = module.rst_leaf
        assert int(leaves.value) == ((1 << len(leaves)) - 1 if reset else 0), leaves
    if RVY_TAG_TABLE:
        controller = cpu.cluster_memory.gen_tag_controller.tag_controller
        assert int(controller.i_rst.value) == reset
    if CPU_PERIOD_PS:
        assert int(dut.soc.gen_cached_tier.dma_bridge.i_rst.value) == reset


async def _check_registered_reset(
    dut: Any, clock: Any, resets: list[Any], cpu_side: bool
) -> None:
    """Require each reset on the third edge of its clock after a split-clock request.

    The request passes two synchronizer stages before the reset register.
    """
    for edge in range(1, 4):
        await RisingEdge(clock)
        await Timer(1, unit="ps")
        if cpu_side:
            _check_reset_leaves(dut)
        for reset in resets:
            assert int(reset.value) == (edge == 3), (reset, edge)


def _dma_copy_program() -> list[int]:
    # Program one coherent DMA beat through the hart's MMIO port. Wait for
    # DONE before the hart loads the destination and sends its byte to UART.
    # With RVY the bases are made pointers from PCC (x29 is scratch).
    dma, src, dst, tmp = 5, 6, 7, 28
    return [
        enc_lui(dma, 0x40020),
        enc_i(1, 0, 0, src),
        enc_i(31, src, 1, src),  # slli: DDR starts at 0x8000_0000
        *rvy_pointer_instructions(29, (dma,)),
        enc_s(src, dma, 2, 8),
        enc_i(64, src, 0, dst),
        *rvy_pointer_instructions(29, (dst,)),
        enc_s(dst, dma, 2, 12),
        enc_i(8, 0, 0, tmp),
        enc_s(tmp, dma, 2, 16),  # LEN = 8, MODE resets to COPY
        enc_i(1, 0, 0, tmp),
        enc_s(tmp, dma, 2, 0),  # START
        enc_i_load(0, dma, 2, tmp),
        enc_i(2, tmp, 7, tmp),  # andi: DONE
        enc_b(0, tmp, 0, -8),
        enc_i_load(0, dst, 3, tmp),
        enc_lui(dst, 0x40000),
        *rvy_pointer_instructions(29, (dst,)),
        enc_s(tmp, dst, 0, 0),
        enc_j(0, 0),
    ]


async def _start_dma(
    dut: Any,
    core_clk: Any,
    *,
    clock: Clock | None = None,
    div4_clock: Clock | None = None,
    cpu_clock: Clock | None = None,
    image: list[tuple[int, int]] | None = None,
    reset_ddr: bool = False,
    ddr_line_bytes: int = 64,
) -> AxiSlaveMemory:
    wrapped = hasattr(dut, "i_ddr_axi_rst_n")
    platform = dut.cpu_and_memory_subsystem if wrapped else dut
    reset = dut.i_rst_n if wrapped else dut.i_rst
    ddr_reset = dut.i_ddr_axi_rst_n if wrapped else dut.i_ddr_axi_rst
    for pin in (
        "i_clk",
        "i_cpu_clk",
        "i_clk_div4",
        "i_jtag_tck",
        "i_jtag_trst_n",
        "i_dtm_bscan_tck",
        "i_instr_mem_en",
        "i_instr_mem_we",
        "i_power_on_rst",
        "i_nic_tx_clk",
        "i_nic_rx_clk",
        "i_nic_tx_clk_ok",
        "i_nic_rx_clk_ok",
    ):
        getattr(dut, pin).value = Immediate(0)
    if wrapped:
        await prepare_program_start(dut)
        dut.i_uart_rx.value = 1
    else:
        dut.i_uart_rx_valid.value = 0
        dut.i_uart_tx_ready.value = 1
        reset.value = 0
    ddr_reset.value = int(wrapped)
    await Timer(1, unit="ps")
    reset.value = int(not wrapped)
    ddr_reset.value = int(not wrapped)
    if not wrapped:
        dut.i_power_on_rst.value = 1
    await Timer(1, unit="ps")
    (clock or Clock(dut.i_clk, 10, unit="ns")).start()
    if wrapped:
        cocotb.start_soon(generate_divided_clock(dut, image_loader=lambda _: None))
    else:
        (div4_clock or Clock(dut.i_clk_div4, 40, unit="ns")).start()
    if CPU_PERIOD_PS:
        await Timer(500, unit="ps")
        (cpu_clock or Clock(core_clk, CPU_PERIOD_PS, unit="ps")).start()

    memory = {0: 0x39}
    # The external DDR port uses one AXI beat per L2 line.
    assert len(dut.o_ddr_axi_wstrb) == ddr_line_bytes
    assert len(dut.o_ddr_axi_wdata) == ddr_line_bytes * 8
    assert len(dut.i_ddr_axi_rdata) == ddr_line_bytes * 8
    ram = AxiSlaveMemory(
        dut,
        dut.i_clk,
        "i_ddr_axi_",
        "o_ddr_axi_",
        ddr_line_bytes,
        memory,
        Streams("platform/dma", 21).rng("memory"),
        unique_ids=True,
        # External cancellation precedes the common transport sampler.
        reset=(dut.ddr_axi_reset if wrapped else platform.soc.soc_axi_rst)
        if reset_ddr
        else None,
    )
    try:
        for _ in range(4):
            await RisingEdge(dut.i_clk_div4)
        if not wrapped:
            dut.i_power_on_rst.value = 0
        for _ in range(4):
            await RisingEdge(dut.i_clk_div4)
        assert not int(platform.soc.power_on_rst_div4.value)
        if image is None:
            image = [(pc * 4, word) for pc, word in enumerate(_dma_copy_program())]
        await program_bram_image(dut, image)
        await FallingEdge(dut.i_clk)
        ddr_reset.value = int(wrapped)
        reset.value = int(wrapped)
    except BaseException:
        ram._task.cancel()
        raise

    return ram


@cocotb.test()
@cocotb.parametrize(warm=[False, True])
async def boot_sram_input_fence(dut: Any, warm: bool) -> None:
    """After the boot writer reports idle, FENCE I,R must expose its data."""
    clk = dut.i_cpu_clk if CPU_PERIOD_PS else dut.i_clk
    data, status = 0x20100, 0x40023004
    words = [
        enc_lui(11, 0x08100),
        enc_i(4, 11, 1, 11),  # P = 0x81000000
        enc_lui(12, data >> 12),
        enc_i(data & 0xFFF, 12, 0, 12),
        enc_lui(13, status >> 12),
        enc_i(1, 0, 0, 14),
        enc_s(12, 13, 2, 16),  # BOOT_SRAM_ADDR
        enc_i_load(0 if warm else 8, 12, 2, 7),
        enc_s(14, 13, 2, 20),  # BOOT_SRAM_DATA = 1
        enc_i_load(0, 11, 3, 10),
        enc_i_load(0, 10, 6, 5),  # lwu SYS_STATUS through the cold pointer
        0x0820000F,  # fence i,r
        enc_i_load(0, 12, 2, 6),
        enc_j(0, 0),
    ]
    image = [(4 * i, value) for i, value in enumerate(words)] + [
        (data, 0),
        (data + 8, 0),
    ]
    ram = await _start_dma(dut, clk, image=image, reset_ddr=True)
    ram.mem.update(enumerate(status.to_bytes(8, "little"), 0x1000000))
    # Hold DDR AR until the independent programming clock has written D.
    # Only the pointer uses DDR. All instructions are in the low code copy.
    ram.ready_bias = 0.0
    soc, cpu = dut.soc, dut.cpu.hart.cpu_inst
    lq = cpu.u_tomasulo.u_lq
    commits: dict[int, tuple[int, int]] = {}
    programmed = False
    # With RVY the program starts after the clearing of the block RAM's tags, and
    # the pointer waits for that of main memory's.
    release, limit = (2048, 65536) if RVY else (512, 4096)
    for cycle in range(limit):
        await RisingEdge(clk)
        if int(soc.slice_dmem_we.value) and int(soc.prog_port_addr.value) == data:
            assert int(soc.prog_port_data.value) == 1
            if not programmed:
                dut._log.info("Boot writer D=1 at %d", cycle)
            programmed = True
        if cycle == release:
            assert programmed and int(soc.slice_all_done.value), commits
            ram.ready_bias = 1.0
        if int(lq.fast_resp_now.value) and int(lq.fast_addr.value) == data:
            dut._log.info("D response %#x at %d", int(lq.i_mem_read_data.value), cycle)
        if int(lq.cache_hit_fast_path.value) and int(lq.sq_check_addr_q.value) == data:
            dut._log.info("D hit at %d", cycle)
        if int(cpu.trap_taken.value):
            assert int(cpu.trap_no_csr.value) and int(cpu.rob_trap_cause.value) == 24
            dut._log.info("Load replay at %d", cycle)
        for prefix in ("dbg_commit_", "dbg_commit_2_"):
            if int(getattr(cpu, prefix + "valid").value):
                pc = int(getattr(cpu, prefix + "pc").value)
                val = int(getattr(cpu, prefix + "value").value)
                commits[pc] = cycle, val
        if 48 in commits:
            break
    assert not ram.violations and ram.reads[0][1] == 0x1000000
    dut._log.info("warm=%s PC -> (cycle, value) %s", warm, commits)
    assert commits[28][1] == 0
    assert commits[36][1] == status
    assert commits[40][1] >> 16 == 0x4652 and not commits[40][1] & 2
    assert release < commits[40][0] <= commits[44][0] <= commits[48][0]
    assert commits[48][1] == 1, "SRAM_BUSY cleared but the load retired stale data"


async def _wait_for_completion(
    core_clk: Any, bridge: Any, ingress: Any, write: bool
) -> None:
    # A read becomes due after G. A write becomes due when the home
    # presents U from its registered release arbiter after C.
    # Assert the request *before* this edge so the following edge samples
    # bridge reset just as the ingress would register its response.
    for _ in range(8000):
        await FallingEdge(core_clk)
        if write:
            trigger = (
                int(bridge.w_id_busy_q.value) & 1
                and int(ingress.o_c_valid.value)
                and int(ingress.i_c_ready.value)
            )
        else:
            trigger = (
                int(bridge.r_id_busy_q.value) & 1
                and int(ingress.i_g_valid.value)
                and int(ingress.o_g_ready.value)
            )
        if trigger:
            break
    else:
        raise AssertionError("DMA did not reach its completion handshake")
    if write:
        # The home accepts C on this edge, then selects its release on the
        # next. The ingress will see U after that selection.
        await FallingEdge(core_clk)


async def _check_restarted_copy(
    dut: Any, core_clk: Any, bridge: Any, ingress: Any, ram: AxiSlaveMemory
) -> None:
    requests, replies = [], []
    for _ in range(8000):
        await RisingEdge(core_clk)
        if int(ingress.i_req_valid.value) and int(ingress.o_req_ready.value):
            requests.append(int(ingress.i_req_id.value))
            if int(ingress.i_req_write.value):
                assert int(ingress.i_req_addr.value) == 0x80000040
                assert int(ingress.i_req_mask.value) == 0xFF
                assert int(ingress.i_req_data.value) & 0xFFFFFFFFFFFFFFFF == 0xA5
            else:
                assert int(ingress.i_req_addr.value) == 0x80000000
        if int(ingress.o_resp_valid.value):
            replies.append(int(ingress.o_resp_id.value))
            assert not int(ingress.o_resp_error.value)
            if replies[-1] == 8:
                assert int(ingress.o_resp_data.value) & 0xFF == 0xA5
        if int(dut.o_uart_wr_en.value):
            assert int(dut.o_uart_wr_data.value) == 0xA5
            break
    else:
        raise AssertionError("Restarted firmware did not report its fresh data")
    assert requests == replies == [8, 0]
    assert not int(bridge.r_id_busy_q.value) and not int(bridge.w_id_busy_q.value)
    assert not int(bridge.rbuf_valid_q.value) and not int(bridge.wbt_out_q[0].value)
    assert not int(ingress.occupied_q.value) and not int(ingress.count_q.value)
    ram.trace.report()
    assert not ram.violations, ram.violations
    dut._log.info("Recovered request/response IDs %s, fresh UART byte 0xa5", replies)


@cocotb.test(skip=CPU_PERIOD_PS == 0)
@cocotb.parametrize(write=[False, True])
async def independent_ddr_pulse(dut: Any, write: bool) -> None:
    """Cancel a live DMA line with a DDR pulse between independent clock edges."""
    soc, core_clk = dut.soc, dut.i_cpu_clk
    init = CacheInitMonitor(dut, core_clk)
    bridge = soc.gen_cached_tier.dma_bridge
    ingress = dut.cpu.cluster_memory.gen_coherent_tier.gen_dma_ingress.ingress
    ram = await _start_dma(dut, core_clk, reset_ddr=True)
    await _wait_for_completion(core_clk, bridge, ingress, write)
    assert int(ingress.occupied_q.value) & (1 << (0 if write else 8))
    await Timer(1, unit="ps")
    ram.mem[0] = 0xA5
    dut.i_ddr_axi_rst.value = 1
    await Timer(1, unit="ps")
    # No reset register has seen a clock edge. The reset pair holds the request.
    assert not int(soc.soc_axi_rst.value) and not int(dut.cpu.i_axi_rst.value)
    assert not int(ingress.i_rst.value) and not int(bridge.i_rst.value)
    _check_reset_leaves(dut)
    assert not int(soc.rst_core.value)
    dut.i_ddr_axi_rst.value = 0

    async def reset_samples(clock: Any, reset: Any, cpu_side: bool) -> int:
        resets = (
            [ingress.i_rst, bridge.i_rst, dut.cpu.i_axi_rst]
            if cpu_side
            else [soc.soc_axi_rst, soc.rst_core]
        )
        await _check_registered_reset(dut, clock, resets, cpu_side)
        for edge in range(32):
            await RisingEdge(clock)
            if cpu_side:
                _check_reset_leaves(dut)
            if not int(reset.value):
                return edge
            await Timer(1, unit="ps")
            if edge == 0 and cpu_side:
                assert not int(ingress.occupied_q.value)
                assert not int(bridge.r_id_busy_q.value)
                assert not int(bridge.w_id_busy_q.value)
            if edge == 0 and not cpu_side:
                assert int(soc.gen_cached_tier.dma_engine.i_rst.value)
        raise AssertionError("Paired reset did not release")

    soc_edges = cocotb.start_soon(reset_samples(dut.i_clk, soc.soc_axi_rst, False))
    cpu_edges = await reset_samples(core_clk, ingress.i_rst, True)
    fabric_edges = await soc_edges
    assert fabric_edges >= 2 and cpu_edges >= 2
    dut._log.info(
        "DDR-only pulse sampled on %d SoC and %d CPU edges", fabric_edges, cpu_edges
    )
    await _check_restarted_copy(dut, core_clk, bridge, ingress, ram)
    init.check(2)


@cocotb.test()
@cocotb.parametrize(
    write=[False, True], pulse_ps=[10000, 1] if CPU_PERIOD_PS else [10000, 2]
)
async def reset_at_response(dut: Any, write: bool, pulse_ps: int) -> None:
    """Reset while a coherent reply is due, then reuse its ID and credit."""
    core_clk = dut.i_cpu_clk if CPU_PERIOD_PS else dut.i_clk
    init = CacheInitMonitor(dut, core_clk)
    bridge = dut.soc.gen_cached_tier.dma_bridge
    ingress = dut.cpu.cluster_memory.gen_coherent_tier.gen_dma_ingress.ingress
    ram = await _start_dma(dut, core_clk)
    await _wait_for_completion(core_clk, bridge, ingress, write)
    # Put the request between edges of both clocks. In independent mode
    # the shortest pulse ends before either clock can sample the input.
    await Timer(4999 if not CPU_PERIOD_PS and pulse_ps == 2 else 1, unit="ps")
    assert not int(ingress.i_rst.value) and not int(bridge.i_rst.value)
    assert not int(ingress.o_resp_valid.value)
    ident = 0 if write else 8
    assert int(ingress.occupied_q.value) & (1 << ident)
    if write:
        assert int(bridge.wbt_out_q[0].value) == 1
    dut.i_rst.value = 1
    # External DDR contents survive core-only reset. The next load must
    # return this byte even if the interrupted read used the same sub-ID.
    ram.mem[0] = 0xA5
    if CPU_PERIOD_PS:
        await Timer(1, unit="ps")
        assert not int(ingress.i_rst.value) and not int(bridge.i_rst.value)
        _check_reset_leaves(dut)
        assert not int(dut.cpu.i_axi_rst.value)

        async def release() -> None:
            if pulse_ps > 1:
                await Timer(pulse_ps - 1, unit="ps")
            dut.i_rst.value = 0

        # The CPU reset is registered, so the reply already due is delivered
        # before the reset takes effect. The reset must still clear the
        # bridge and ingress together, even after the shortest pulse.
        cocotb.start_soon(release())
        reset_edges, replied = 0, False
        for edge in range(1, 33):
            await RisingEdge(core_clk)
            await Timer(1, unit="ps")
            _check_reset_leaves(dut)
            in_reset = int(ingress.i_rst.value)
            assert in_reset == int(bridge.i_rst.value)
            assert not int(dut.cpu.i_axi_rst.value)
            replied |= bool(int(ingress.o_resp_valid.value))
            if edge <= 3:
                assert in_reset == (edge == 3), edge
            elif not in_reset:
                break
            reset_edges += in_reset
        else:
            raise AssertionError("Paired DMA resets did not release")
        assert reset_edges >= 2
        dut._log.info(
            "write=%s pulse=%d ps, both DMA resets high for %d CPU edges, reply=%s",
            write,
            pulse_ps,
            reset_edges,
            replied,
        )
    else:
        await ReadOnly()
        assert not int(ingress.i_rst.value) and not int(bridge.i_rst.value)
        samples = []
        for edge in range(3):
            await RisingEdge(core_clk)
            await Timer(1, unit="ps")
            _check_reset_leaves(dut)
            samples.append(
                (
                    int(bridge.i_rst.value),
                    int(ingress.i_rst.value),
                    int(ingress.o_resp_valid.value),
                )
            )
            assert not int(dut.cpu.i_axi_rst.value)
            if edge == 0:
                assert int(ingress.pick_valid.value), (
                    "Response must be due at the reset edge"
                )
                assert int(ingress.pick_id.value) == ident
                if not write:
                    # The response will read the selected grant slot after this edge.
                    slot = int(ingress.pick_slot.value)
                    assert int(ingress.data_q[slot].value) & 0xFF == 0x39
                if pulse_ps == 10000:
                    await FallingEdge(core_clk)
                    await Timer(1, unit="ps")
                dut.i_rst.value = 0
        dut._log.info(
            "write=%s pulse=%d ps post-edge (bridge reset, ingress reset, response)=%s "
            "write debt=%d read buffer=%#x read owners=%#x",
            write,
            pulse_ps,
            samples,
            int(bridge.wbt_out_q[0].value),
            int(bridge.rbuf_valid_q.value),
            int(bridge.r_id_busy_q.value),
        )
        assert samples == [(1, 1, 0), (0, 1, 0), (0, 0, 0)]
    assert int(bridge.wbt_out_q[0].value) == 0
    assert int(bridge.rbuf_valid_q.value) == 0
    assert not int(bridge.w_id_busy_q.value) and not int(bridge.r_id_busy_q.value)
    assert not int(ingress.o_resp_valid.value) and not int(ingress.count_q.value)
    assert int(ingress.occupied_q.value) == 0
    await _check_restarted_copy(dut, core_clk, bridge, ingress, ram)
    init.check(2)
