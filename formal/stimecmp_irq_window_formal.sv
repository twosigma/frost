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

// Bind at the registered ROB commit bus. The CSR file, the two refresh
// registers and both interrupt selectors run together on the core clock.
module stimecmp_irq_window_formal (
    input logic i_clk,
    input logic i_rst,
    input riscv_pkg::reorder_buffer_commit_t i_commit,
    input logic [63:0] i_mtime,
    input logic [63:0] i_compare,
    input logic i_pending,
    input logic i_stce,
    input logic i_write_allowed,
    input logic i_xret,
    input logic i_sw_stip,
    input logic i_stip,
    input logic i_trap_stip,
    input logic i_imsic_change,
    input logic i_extra,
    input logic i_update,
    input logic i_trap_update,
    input logic i_stie,
    input logic i_deleg_sti,
    input logic i_lcof,
    input logic i_deleg_lcof,
    input logic [6:0] i_m_sources,
    input logic [3:0] i_s_sources,
    input logic [63:0] i_m_cause,
    input logic [63:0] i_s_cause,
    input logic i_m_armed,
    input logic i_s_armed,
    input logic i_open,
    input logic i_waiting,
    input logic i_drain,
    input logic i_take_m,
    input logic i_take_s,
    input logic i_irq_taken,
    input logic i_trap_taken,
    input logic i_to_s,
    input logic [63:0] i_cause
);
  wire commit = i_commit.valid && i_commit.is_csr && !i_commit.exception;
  wire write_timer = commit && i_commit.csr_addr == riscv_pkg::CsrStimecmp &&
      i_commit.csr_op[1:0] != 0;
  logic [63:0] next_compare;
  always_comb begin
    next_compare = i_compare;
    if (write_timer) begin
      case (i_commit.csr_op[1:0])
        2'b01:   next_compare = i_commit.value;
        2'b10:   next_compare = i_compare | i_commit.value;
        2'b11:   next_compare = i_compare & ~i_commit.value;
        default: next_compare = i_compare;
      endcase
    end
  end

  // Independently scan the sampled sources. A live arrival cannot replace
  // the sample, and a withdrawn winner cannot take on the release edge.
  function automatic logic [6:0] winner(input logic [6:0] sources);
    winner = '0;
    for (int k = 6; k >= 0; k--) begin
      if (sources[k]) winner = 7'd1 << k;
    end
  endfunction

  function automatic logic [63:0] cause(input logic [6:0] pick);
    case (pick)
      7'b0000001: cause = riscv_pkg::IntMachineExternal;
      7'b0000010: cause = riscv_pkg::IntMachineSoftware;
      7'b0000100: cause = riscv_pkg::IntMachineTimer;
      7'b0001000: cause = riscv_pkg::IntSupervisorExternal;
      7'b0010000: cause = riscv_pkg::IntSupervisorSoftware;
      7'b0100000: cause = riscv_pkg::IntSupervisorTimer;
      7'b1000000: cause = riscv_pkg::IntLocalCounterOverflow;
      default: cause = '0;
    endcase
  endfunction

  wire timer = i_stip && i_stie;
  wire [6:0] m_sources = {i_lcof && !i_deleg_lcof, timer && !i_deleg_sti, i_m_sources[4:0]};
  wire [6:0] s_sources = {i_lcof && i_deleg_lcof, timer && i_deleg_sti, i_s_sources[1:0], 3'b0};
  logic [6:0] m_pick_q, s_pick_q;
  wire expect_m = i_open && i_m_armed && |(m_pick_q & m_sources);
  wire expect_s = i_open && i_s_armed && !(|m_pick_q) && |(s_pick_q & s_sources);

  logic past_valid = 1'b0;
  logic [2:0] write_q = '0;
  logic after_arm_q = 1'b0;
  always @(posedge i_clk) begin
    past_valid <= 1'b1;
    write_q <= i_rst ? '0 : {write_q[1:0], write_timer};
    // A lone rising STIP can first arm at T+3. With neither class
    // armed there is no retry mask, so T+4 also uses a full sample.
    after_arm_q <= write_q[2] && !i_rst && !i_update && !i_m_armed && !i_s_armed;
    m_pick_q <= winner(m_sources);
    s_pick_q <= winner(s_sources);
    p_effective_stip : assert (i_stip == (i_stce ? i_pending : i_sw_stip));
    p_trap_input : assert (i_trap_stip == i_stip);
    if (past_valid) begin
      p_storage : assert (i_compare == $past(i_rst ? '1 : next_compare));
      p_pending : assert (i_pending == $past(!i_rst && i_mtime >= i_compare));
      p_extra_sample : assert (i_extra == $past(!i_rst && (write_timer || i_imsic_change)));
    end

    // T writes the CSR. T+1 compares against it and T+2 samples the
    // result. Neither old sample may cause an architectural interrupt.
    if (write_q[0] || write_q[1]) begin
      p_hold : assert (i_update && i_trap_update);
      p_no_take : assert (!i_take_m && !i_take_s && !i_irq_taken);
      p_drain : assert (!i_waiting || i_drain);
    end
    if (write_q[1]) begin
      p_refreshed : assert (i_pending == ($past(i_mtime) >= $past(next_compare, 2)));
    end
    if (!$past(commit) && ((write_q[2] && !$past(commit, 2)) || after_arm_q)) begin
      p_release : assert (!i_update && !i_trap_update);
    end

    // Check both registered causes even if the winner disappears or
    // another CSR extends the hold. Test delivery against independent
    // picks and the ordinary take gates on the first unrestricted edge.
    if (write_q[2] || after_arm_q) begin
      p_m_priority : assert (i_m_cause == cause(m_pick_q));
      p_s_priority : assert (i_s_cause == cause(s_pick_q));
      if (!i_update) begin
        p_m_take : assert (i_take_m == expect_m);
        p_s_take : assert (i_take_s == expect_s);
        p_entry : assert (i_irq_taken == (expect_m || expect_s));
        if (expect_m || expect_s) begin
          p_cause : assert (i_to_s == expect_s && i_cause == cause(expect_s ? s_pick_q : m_pick_q));
        end
      end
    end
  end

  // Witnesses start at reset with spaced CSR commits. Time stays fixed
  // through release so only the write can change the comparison.
  logic setup_q = 1'b0;
  logic [63:0] write_time_q;
  logic wrote_q = 1'b0;
  logic compared_q = 1'b0;
  logic sampled_q = 1'b0;
  logic arming_q = 1'b0;
  wire quiet = !i_rst && i_stce && i_open && !commit && !i_xret && i_mtime == write_time_q;
  wire lone_timer = timer && !i_lcof && !(|i_m_sources[4:0]) && !(|i_s_sources[1:0]);
  wire armed_timer = (i_m_armed && i_m_cause == riscv_pkg::IntSupervisorTimer) ||
      (i_s_armed && i_s_cause == riscv_pkg::IntSupervisorTimer);
  wire stale_overflow = i_m_armed && i_m_cause == riscv_pkg::IntLocalCounterOverflow &&
      m_sources == 7'b1100000 && i_drain;
  wire took_timer = i_irq_taken && i_cause == riscv_pkg::IntSupervisorTimer;
  always @(posedge i_clk) begin
    if (i_rst) setup_q <= 1'b1;
    else if (i_trap_taken || (commit && (i_update || i_xret))) setup_q <= 1'b0;
    if (write_timer) write_time_q <= i_mtime;
    wrote_q <= setup_q && !i_rst && write_timer && i_write_allowed && i_stce && i_open &&
        !i_update && !i_trap_taken && !i_xret && i_pending == (i_mtime >= i_compare) &&
        i_pending != (i_mtime >= next_compare);
    compared_q <= wrote_q && quiet && i_extra && i_update && !i_trap_taken;
    sampled_q <= compared_q && quiet && !i_extra && i_update && !i_trap_taken;
    arming_q <= sampled_q && quiet && !i_update && !i_trap_taken && lone_timer && i_drain &&
        !i_m_armed && !i_s_armed && $past(
        lone_timer && i_drain
    );
    c_timer_arms_then_takes : cover (arming_q && quiet && !i_update && lone_timer && took_timer);
    if (sampled_q && quiet && !i_update) begin
      c_clear :
      cover (!i_trap_taken && !i_pending && $past(lone_timer && armed_timer && i_drain, 2));
      // At T+2 the old LCOFI pick is armed and live. Only refresh
      // prevents it from winning before the higher STIP is sampled.
      c_timer_beats_overflow :
      cover (i_take_m && took_timer && timer && i_lcof && $past(stale_overflow));
      c_overflow_after_clear :
      cover (i_take_s && i_irq_taken && i_cause == riscv_pkg::IntLocalCounterOverflow &&
             !i_pending && $past(
          s_sources == 7'b1100000 && i_drain, 2
      ));
    end
  end
endmodule

bind cpu_ooo stimecmp_irq_window_formal timer_window (
    .i_clk(i_clk),
    .i_rst(rst_self),
    .i_commit(rob_commit),
    .i_mtime(i_mtime),
    .i_compare(csr_file_inst.stimecmp),
    .i_pending(csr_file_inst.stimecmp_pending_q),
    .i_stce(csr_file_inst.menvcfg_stce),
    .i_write_allowed(!csr_stimecmp_blocked && csr_priv != riscv_pkg::PrivU),
    .i_xret(xret_taken),
    .i_sw_stip(csr_file_inst.mip_stip),
    .i_stip(csr_file_inst.stip_eff),
    .i_trap_stip(trap_unit_inst.stip),
    .i_imsic_change(|{imsic_we, imsic_claim}),
    .i_extra(csr_irq_extra_sample_q),
    .i_update(csr_irq_update_q),
    .i_trap_update(trap_unit_inst.i_csr_irq_update),
    .i_stie(trap_unit_inst.i_mie[riscv_pkg::MieStiBit]),
    .i_deleg_sti(csr_mideleg_s[1]),
    .i_lcof(csr_lcof_pending && trap_unit_inst.i_mie[riscv_pkg::MieLcofBit]),
    .i_deleg_lcof(csr_mideleg_lcof),
    .i_m_sources(trap_unit_inst.m_sources),
    .i_s_sources(trap_unit_inst.s_sources),
    .i_m_cause(trap_unit_inst.m_int_cause),
    .i_s_cause(trap_unit_inst.s_int_cause),
    .i_m_armed(trap_unit_inst.m_take_armed_q && trap_unit_inst.m_int_pending &&
               trap_unit_inst.m_int_globally_enabled && !trap_unit_inst.mret_interrupt_inhibit),
    .i_s_armed(trap_unit_inst.s_take_armed_q && trap_unit_inst.s_int_pending &&
               trap_unit_inst.s_int_globally_enabled && !trap_unit_inst.mret_interrupt_inhibit),
    .i_open(!trap_unit_inst.i_pipeline_stall && trap_unit_inst.i_sq_committed_empty &&
            !trap_unit_inst.i_amo_at_head && !trap_unit_inst.i_device_read_at_head &&
            !trap_unit_inst.trap_taken_prev && !trap_unit_inst.d_take_ready_raw),
    .i_waiting(trap_unit_inst.m_int_pending_comb || trap_unit_inst.s_int_pending_comb ||
               trap_unit_inst.m_int_eligible || trap_unit_inst.s_int_eligible),
    .i_drain(trap_drain_wait),
    .i_take_m(trap_unit_inst.take_trap_m),
    .i_take_s(trap_unit_inst.take_trap_s),
    .i_irq_taken(trap_taken && trap_unit_inst.interrupt_ready && !trap_unit_inst.d_int_take_ready),
    .i_trap_taken(trap_taken),
    .i_to_s(trap_to_s),
    .i_cause(trap_cause_internal)
);
