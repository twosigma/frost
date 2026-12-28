/*
 *    Copyright 2026 Two Sigma Open Source, LLC
 *
 *    Licensed under the Apache License, Version 2.0 (the "License");
 *    you may not use this file except in compliance with the License.
 *    You may obtain a copy of the License at
 *
 *        http://www.apache.org/licenses/LICENSE-2.0
 *
 *    Unless required by applicable law or agreed to in writing, software
 *    distributed under the License is distributed on an "AS IS" BASIS,
 *    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *    See the License for the specific language governing permissions and
 *    limitations under the License.
 */

// We compose the variable-latency router and trap unit with a model of the
// core's read shield for one physical MMIO or PBMT=IO head load under
// arbitrary MTIP, MEIP and debug halt requests, with zero explicit formal
// assumptions.
module mmio_shield_haltreq (
    input logic i_clk,
    input logic i_rst,
    input logic i_dbg_haltreq,
    input logic i_mtip,
    input logic i_meip,
    input logic i_sq_committed_empty,
    input logic i_sq_write_en,
    input logic i_uncached_read_ready,
    input logic i_uncached_read_valid,
    input logic i_lq_read_en,
    input logic i_pbmt_io_mode,
    input logic i_commit_when_ready
);
  localparam int unsigned XLEN = riscv_pkg::XLEN;

  logic init_done_q = 1'b0;
  always_ff @(posedge i_clk) init_done_q <= 1'b1;
  wire rst = !init_done_q || i_rst;

  logic trap_taken, trap_drain_wait, int_take_armed;
  logic trap_to_d, trap_to_s, trap_save_m, trap_enter_d;
  logic [XLEN-1:0] trap_cause;
  logic device_request_pending, lq_req_valid, unc_read_en, mmio_read_pulse;
  logic device_read_shield_q;
  logic launched_q, resp_seen_q, pbmt_io_q;

  wire flush_all = trap_taken;
  wire rob_commit_valid = !rst && !flush_all && launched_q &&
      (resp_seen_q || i_uncached_read_valid) && i_commit_when_ready;
  wire device_start_hold = int_take_armed && (!device_read_shield_q || rob_commit_valid);
  wire accept_device = unc_read_en;

  // Match the LQ/router contract for one ROB-head device read: the LQ does not
  // present a second request while one is parked or in flight, and no SQ write
  // runs while committed stores are empty.
  wire lq_en_env = i_lq_read_en && !lq_req_valid && !launched_q && !i_sq_write_en && !flush_all;
  wire [XLEN-1:0] read_addr = i_pbmt_io_mode ? 64'h0000_0000_C024_0000 : 64'h0000_0000_4000_0004;
  wire [1:0] read_kind = i_pbmt_io_mode ? riscv_pkg::LqReadDevice : riscv_pkg::LqReadLoad;

  always_ff @(posedge i_clk) begin
    if (rst || flush_all) begin
      device_read_shield_q <= 1'b0;
      launched_q <= 1'b0;
      resp_seen_q <= 1'b0;
      pbmt_io_q <= 1'b0;
    end else begin
      if (device_request_pending) device_read_shield_q <= 1'b1;
      else if (rob_commit_valid) device_read_shield_q <= 1'b0;

      if (lq_en_env) pbmt_io_q <= i_pbmt_io_mode;

      if (rob_commit_valid) begin
        launched_q  <= 1'b0;
        resp_seen_q <= 1'b0;
      end else begin
        if (accept_device) launched_q <= 1'b1;
        if (launched_q && i_uncached_read_valid) resp_seen_q <= 1'b1;
      end
    end
  end

  data_mem_request_router #(
      .XLEN(XLEN),
      .VARIABLE_UNCACHED(1'b1)
  ) u_router (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_flush_all(flush_all),
      .i_coherent_read_kind(read_kind),
      .i_sq_mem_write_en(i_sq_write_en && !i_sq_committed_empty),
      .i_sq_mem_write_addr(64'h0000_0000_8000_0000),
      .i_sq_mem_write_data(64'd0),
      .i_sq_mem_write_byte_en(8'hFF),
      .i_sq_mem_write_is_mmio(1'b0),
      .i_sq_mem_write_is_cached(1'b1),
      .i_amo_mem_write_en(1'b0),
      .i_amo_mem_write_addr(64'd0),
      .i_amo_mem_write_data(64'd0),
      .i_amo_mem_write_is_dword(1'b0),
      .i_amo_mem_write_is_cached(1'b0),
      .i_lq_mem_read_en(lq_en_env),
      .i_lq_mem_read_addr(read_addr),
      .i_lq_mem_addr_valid(lq_en_env),
      .i_lq_mem_read_id(3'd0),
      .i_lq_mem_read_no_merge(1'b0),
      .i_lq_mem_read_size(riscv_pkg::MEM_SIZE_WORD),
      .i_lq_mem_read_is_mmio(1'b1),
      .i_sq_committed_empty(i_sq_committed_empty),
      .i_data_mem_rd_data(64'd0),
      .i_cached_read_data(64'd0),
      .i_cached_read_id(3'd0),
      .i_cached_read_valid(1'b0),
      .i_cached_write_done(1'b0),
      .i_cached_write_inflight(1'b0),
      .i_uncached_read_request_ready(i_uncached_read_ready),
      .o_uncached_read_enable(unc_read_en),
      .i_uncached_read_valid(i_uncached_read_valid && launched_q),
      .o_mmio_read_pulse(mmio_read_pulse),
      .o_lq_mem_request_valid(lq_req_valid),
      .o_device_request_pending(device_request_pending),
      .i_device_start_hold(device_start_hold)
  );

  riscv_pkg::interrupt_t irqs;
  always_comb begin
    irqs = '0;
    irqs.mtip = i_mtip;
    irqs.meip = i_meip;
  end

  trap_unit #(
      .XLEN(XLEN)
  ) u_trap (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_pipeline_stall(1'b0),
      .i_csr_irq_update(1'b0),
      .i_sq_committed_empty(i_sq_committed_empty),
      .o_trap_drain_wait(trap_drain_wait),
      .i_amo_at_head(1'b0),
      .i_device_read_at_head(device_read_shield_q),
      .o_int_take_armed(int_take_armed),
      .i_mstatus(64'h0000_0000_0000_0008),
      .i_mie(64'h0000_0000_0000_0880),
      .i_mtvec(64'h0000_0000_0000_0100),
      .i_mepc(64'd0),
      .i_stvec(64'd0),
      .i_sepc(64'd0),
      .i_mstatus_mie_direct(1'b1),
      .i_sstatus_sie_direct(1'b0),
      .i_mideleg_s(3'b000),
      .i_medeleg(16'd0),
      .i_priv(2'b11),
      .i_s_pending(3'b000),
      .i_lcof_pending(1'b0),
      .i_mideleg_lcof(1'b0),
      .i_interrupts(irqs),
      .i_exception_valid(1'b0),
      .i_exception_cause('0),
      .i_exception_tval(64'd0),
      .i_exception_tval_pm_mode(2'd0),
      .i_exception_tval_virt(1'b0),
      .i_exception_pc(64'h1000),
      .i_exception_assist(1'b0),
      .i_exception_next_pc(64'h1004),
      .i_interrupt_pc(64'h1000),
      .i_mret_start(1'b0),
      .i_sret_start(1'b0),
      .i_wfi_start(1'b0),
      .i_debug_mode(1'b0),
      .i_dbg_haltreq(i_dbg_haltreq),
      .i_dbg_step_req(1'b0),
      .i_dbg_step_armed(1'b0),
      .i_dbg_go(1'b0),
      .i_dbg_go_target(64'd0),
      .i_dcsr_ebreak(3'b000),
      .i_dpc(64'd0),
      .i_dret_start(1'b0),
      .o_trap_taken(trap_taken),
      .o_trap_to_s(trap_to_s),
      .o_trap_cause(trap_cause),
      .o_trap_save_m(trap_save_m),
      .o_trap_enter_d(trap_enter_d),
      .o_trap_to_d(trap_to_d)
  );

  // Track one accepted read class followed through commit under a sustained
  // Debug halt or MTIP timer source, with no intervening read launch.
  logic dbg_in_flight_q = 1'b0;
  logic dbg_deferred_q = 1'b0;
  logic dbg_deferred_io_q = 1'b0;
  logic mtip_in_flight_q = 1'b0;
  logic mtip_deferred_q = 1'b0;
  logic mtip_deferred_io_q = 1'b0;

  always_ff @(posedge i_clk) begin
    if (rst || trap_taken || lq_en_env || accept_device) begin
      dbg_in_flight_q <= 1'b0;
      dbg_deferred_q  <= 1'b0;
    end else if (!i_dbg_haltreq) begin
      dbg_in_flight_q <= 1'b0;
      dbg_deferred_q  <= 1'b0;
    end else if (rob_commit_valid && dbg_in_flight_q) begin
      dbg_deferred_q    <= 1'b1;
      dbg_deferred_io_q <= pbmt_io_q;
      dbg_in_flight_q   <= 1'b0;
    end else if (launched_q && !rob_commit_valid) begin
      dbg_in_flight_q <= 1'b1;
    end

    if (rst || trap_taken || lq_en_env || accept_device) begin
      mtip_in_flight_q <= 1'b0;
      mtip_deferred_q  <= 1'b0;
    end else if (!i_mtip || i_meip || i_dbg_haltreq) begin
      mtip_in_flight_q <= 1'b0;
      mtip_deferred_q  <= 1'b0;
    end else if (rob_commit_valid && mtip_in_flight_q) begin
      mtip_deferred_q    <= 1'b1;
      mtip_deferred_io_q <= pbmt_io_q;
      mtip_in_flight_q   <= 1'b0;
    end else if (launched_q && !rob_commit_valid) begin
      mtip_in_flight_q <= 1'b1;
    end

    if (!rst) begin
      p_accept_only_shielded : assert (!accept_device || device_read_shield_q);
      p_no_trap_while_launched : assert (!(launched_q && trap_taken));
      p_no_trap_on_accept : assert (!(accept_device && trap_taken));
      p_no_double_launch : assert (!(launched_q && accept_device));
      p_mmio_pulse_matches_physical : assert (mmio_read_pulse == (accept_device && !pbmt_io_q));
      p_ind_launched_shielded : assert (!launched_q || device_read_shield_q);
      p_ind_launched_no_park : assert (!launched_q || !lq_req_valid);

      c_haltreq_cancels_parked :
      cover (lq_req_valid && !launched_q && !accept_device &&
             trap_taken && trap_to_d && trap_enter_d && !trap_to_s &&
             i_dbg_haltreq && !i_mtip && !i_meip);
      c_haltreq_deferred_mmio :
      cover (dbg_deferred_q && !dbg_deferred_io_q && !launched_q &&
             trap_taken && trap_to_d && trap_enter_d && !trap_to_s &&
             i_dbg_haltreq && !i_mtip && !i_meip);
      c_haltreq_deferred_pbmt_io :
      cover (dbg_deferred_q && dbg_deferred_io_q && !launched_q &&
             trap_taken && trap_to_d && trap_enter_d && !trap_to_s &&
             i_dbg_haltreq && !i_mtip && !i_meip);
      c_timer_irq_deferred_mmio :
      cover (mtip_deferred_q && !mtip_deferred_io_q && !launched_q &&
             trap_taken && trap_save_m && !trap_to_d && !trap_to_s &&
             (trap_cause == riscv_pkg::IntMachineTimer) &&
             i_mtip && !i_meip && !i_dbg_haltreq);
      c_timer_irq_deferred_pbmt_io :
      cover (mtip_deferred_q && mtip_deferred_io_q && !launched_q &&
             trap_taken && trap_save_m && !trap_to_d && !trap_to_s &&
             (trap_cause == riscv_pkg::IntMachineTimer) &&
             i_mtip && !i_meip && !i_dbg_haltreq);
    end
  end
endmodule
