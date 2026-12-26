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

// verilog_syntax: parse-as-module-body

// Compositional one-frame lockstep induction for gold_vec_engine vs vec_engine
// (KIND == 4, SPLIT_ISSUE == 0, FP_PREDECODED_OVERLAP == 1,
// FP_REGISTERED_HAZARD == 1). All vec_engine control, mutual exclusion, VRF
// read/write/address routing, fabric read register (rf_rdata_q), and group-ALU
// pipeline state machines remain concrete. Unmodified identical storage (u_vrf)
// and every independently proved child executor/lane boundary are shared only
// after asserting exact input-port equality and launch preconditions:
// - u_vrf: identical unmodified vec_vrf on both sides (checked concretely in
//   engine{128,256,512}_cover and vec_vrf_read_arbiter); write enable/addr/be/
//   data and port-4 external read addr are asserted equal every cycle, and
//   ports 0..3 share symbolic read data only when prior-cycle i_raddr matched.
// - u_fp_exec: discharged at its 11-output executor boundary for all
//   unchanged-schedule FP operations (!fp_sched_changed, which excludes
//   streamed vmfeq..vmfge compares, pipelined two-lane vfredmin/vfredmax, and
//   FP16 vfredosum/vfredusum routed through the 3-stage FP16 adder in
//   vec_ordered_sum whose schedules intentionally outpace frozen
//   gold_vec_fp_exec) by caller{128,256,512}_r1_prove and
//   caller128_fp16sum_r{0,1}_prove (exact matching VRF_REG_DATA=1,
//   PREDECODED_OVERLAP=1, REGISTERED_HAZARD=1 configuration; SPLIT_ISSUE=0
//   drives i_prepare=0, constant all-ones masks, predecoded i_overlap, and
//   idle-gated single-context issue; caller*_r1_prove asserts o_raddr equality
//   whenever !o_idle and drives independent i_rdata during PRE/PRE2/non-prepared
//   IDLE, and separately verifies the full caller, ordered-sum, and REG_DATA=1
//   VRF-timing contracts on fp_sched_changed).
// - u_int_exec: discharged at its 10-output executor boundary (STREAM_ISSUE=0)
//   for non-multiply operations by int_exec{128,256,512}_prove (which keeps
//   dut.u_mask and all slide/gather/compress datapaths concrete and uncut,
//   discharges standalone packed vec_mask_unit arithmetic in
//   vec_mask_bit_equiv_v{128,256,512}_prove and concrete vstart/reseed in
//   vec_int_mask_vstart, discharges the u_red.o_acc reduction result cut via
//   vec_int_red_equiv_{gold,dut}{128,256,512}_prove, proves i_rdata is never
//   sampled before age 2, proves cycle-by-cycle equality of all 10 outputs on
//   all non-reduction, non-mask-unit, non-permute/compress, non-group-multiply
//   integer operations, verifies wide reduction transaction control,
//   addressing, ownership, writeback qualifiers, and local vec_red_unit
//   arithmetic, verifies 64-bit vec_mask_unit streaming end-to-end against an
//   independent RVV 1.0 reference with independent SNAP capture and exact
//   two-way boundary o_we, o_waddr, shifted o_wbe, and enabled o_wdata checks,
//   and verifies beat-parallel slides, pipelined gathers, and pipelined
//   vcompress.vm end-to-end against an independent RVV 1.0 reference with
//   independent age-2 operand capture, stage-by-stage barrel-shifter/staging
//   checks, exact two-way boundary o_we/o_waddr/o_wbe/o_wdata checks, and
//   strict earlier completion; note that direct-input vid.v with vstart > 0
//   intentionally writes architectural index i on dut rather than gold's
//   0-based i - vstart). For group multiplies/MACs/dots/widening multiplies,
//   int_exec*_prove verifies decode, beat bounds, VRF addressing, lane
//   occupancy, zero-hole contiguity, progress, and absence of false late-z
//   forwarding with STREAM_ISSUE=0, without comparing final enabled multiply
//   data. Because eng_int_done and the other abstracted u_int_exec boundary
//   outputs are unconstrained shared symbolic signals in engine*_prove, the
//   engine routing proof around u_int_exec is conditional on shared symbolic
//   completion and enabled writes rather than discharging final enabled
//   multiply data equality. Note: vec_int_exec's SPLIT_ISSUE / STREAM_ISSUE=1
//   streaming handoff mode is outside this SPLIT_ISSUE=0 engine equivalence
//   proof (vec_crypto_bypass covers streamed crypto pairs).
// - u_crypto_exec: discharged at its 8-output executor boundary by
//   crypto_exec{128,256,512}_prove (which discharges u_aes via
//   vec_aes_group_equiv and u_ghash/u_clmul+delay via
//   vec_ghash_karatsuba_equiv, and proves i_rdata is never sampled before
//   age 2).
// - gen_lanes[*].u_lane: discharged by vec_int_lane_opt_equiv_prove.
// - vec_engine.e0_gmask_full: identical combinational shift expression on both
//   sides, shared by congruence only when e0_valid_q holds and both shift
//   inputs (rf_rdata_q[3], e0_gbase_q) are asserted equal.

localparam int EngLanes = VLEN / 64;

// ---------------------------------------------------------------------------
// 1. Contract payload wires (bound via connect -nomap in .sby)
// ---------------------------------------------------------------------------
logic fp_busy_q, int_busy_q, crypto_busy_q;
logic [1:0] fp_age_q, int_age_q, crypto_age_q;

// u_fp_exec boundary outputs (11 outputs)
(* keep *) wire fp_idle_val = !fp_busy_q;
(* keep *) wire fp_ready_val = fp_busy_q ? eng_fp_ready : 1'b1;
(* keep *) wire [31:0] fp_wr_mask_val = fp_busy_q ? eng_fp_wr_mask : 32'd0;
(* keep *) wire [31:0] fp_rw_mask_val = fp_busy_q ? eng_fp_rw_mask : 32'd0;
(* keep *) wire fp_flags_valid_val = fp_busy_q ? eng_fp_flags_valid : 1'b0;
(* keep *) wire [4:0] fp_flags_gold = eng_fp_flags;
(* keep *) wire [4:0] fp_flags_dut = fp_flags_valid_val ? eng_fp_flags : eng_fp_flags_other;
(* keep *) wire [3:0][4:0] fp_raddr_gold = eng_fp_raddr;
(* keep *) wire [3:0][4:0] fp_raddr_dut = fp_busy_q ? eng_fp_raddr : eng_fp_raddr_other;
(* keep *) wire fp_we_val = fp_busy_q ? eng_fp_we : 1'b0;
(* keep *) wire [4:0] fp_waddr_gold = eng_fp_waddr;
(* keep *) wire [4:0] fp_waddr_dut = fp_we_val ? eng_fp_waddr : eng_fp_waddr_other;
(* keep *) wire [Bytes-1:0] fp_wbe_gold = eng_fp_wbe;
(* keep *) wire [Bytes-1:0] fp_wbe_dut = fp_we_val ? eng_fp_wbe : eng_fp_wbe_other;
(* keep *) wire [VLEN-1:0] fp_wdata_gold = eng_fp_wdata;
logic [VLEN-1:0] fp_wdata_dut_comb;
always_comb begin
  for (int b = 0; b < Bytes; b++)
  fp_wdata_dut_comb[8*b+:8] =
        (fp_we_val && eng_fp_wbe[b]) ? eng_fp_wdata[8*b+:8] : eng_fp_wdata_other[8*b+:8];
end
(* keep *) wire [VLEN-1:0] fp_wdata_dut = fp_wdata_dut_comb;

// u_int_exec boundary outputs (10 outputs)
(* keep *) wire int_idle_val = !int_busy_q;
(* keep *) wire int_stream_ready_val = int_busy_q ? eng_int_stream_ready : 1'b0;
(* keep *) wire int_final_read_val = int_busy_q ? eng_int_final_read : 1'b0;
(* keep *) wire int_finishing_val = int_busy_q ? eng_int_finishing : 1'b0;
(* keep *) wire int_sat_val = int_busy_q ? eng_int_sat : 1'b0;
(* keep *) wire [3:0][4:0] int_raddr_gold = eng_int_raddr;
(* keep *) wire [3:0][4:0] int_raddr_dut = int_busy_q ? eng_int_raddr : eng_int_raddr_other;
(* keep *) wire int_we_val = int_busy_q ? eng_int_we : 1'b0;
(* keep *) wire [4:0] int_waddr_gold = eng_int_waddr;
(* keep *) wire [4:0] int_waddr_dut = int_we_val ? eng_int_waddr : eng_int_waddr_other;
(* keep *) wire [Bytes-1:0] int_wbe_gold = eng_int_wbe;
(* keep *) wire [Bytes-1:0] int_wbe_dut = int_we_val ? eng_int_wbe : eng_int_wbe_other;
(* keep *) wire [VLEN-1:0] int_wdata_gold = eng_int_wdata;
logic [VLEN-1:0] int_wdata_dut_comb;
always_comb begin
  for (int b = 0; b < Bytes; b++)
  int_wdata_dut_comb[8*b+:8] =
        (int_we_val && eng_int_wbe[b]) ? eng_int_wdata[8*b+:8] : eng_int_wdata_other[8*b+:8];
end
(* keep *) wire [VLEN-1:0] int_wdata_dut = int_wdata_dut_comb;

// u_crypto_exec boundary outputs (8 outputs)
(* keep *) wire cr_idle_val = !crypto_busy_q;
(* keep *) wire cr_stream_ready_val = crypto_busy_q ? eng_cr_stream_ready : 1'b0;
(* keep *) wire cr_final_read_val = crypto_busy_q ? eng_cr_final_read : 1'b0;
(* keep *) wire [3:0][4:0] cr_raddr_gold = eng_cr_raddr;
(* keep *) wire [3:0][4:0] cr_raddr_dut = crypto_busy_q ? eng_cr_raddr : eng_cr_raddr_other;
(* keep *) wire cr_we_val = crypto_busy_q ? eng_cr_we : 1'b0;
(* keep *) wire [4:0] cr_waddr_gold = eng_cr_waddr;
(* keep *) wire [4:0] cr_waddr_dut = cr_we_val ? eng_cr_waddr : eng_cr_waddr_other;
(* keep *) wire [Bytes-1:0] cr_wbe_gold = eng_cr_wbe;
(* keep *) wire [Bytes-1:0] cr_wbe_dut = cr_we_val ? eng_cr_wbe : eng_cr_wbe_other;
(* keep *) wire [VLEN-1:0] cr_wdata_gold = eng_cr_wdata;
logic [VLEN-1:0] cr_wdata_dut_comb;
always_comb begin
  for (int b = 0; b < Bytes; b++)
  cr_wdata_dut_comb[8*b+:8] =
        (cr_we_val && eng_cr_wbe[b]) ? eng_cr_wdata[8*b+:8] : eng_cr_wdata_other[8*b+:8];
end
(* keep *) wire [VLEN-1:0] cr_wdata_dut = cr_wdata_dut_comb;

// gen_lanes[*].u_lane outputs (discharged by vec_int_lane_opt_equiv_prove)
wire gl_ret_eq = gold.w_valid_q && dut.w_valid_q;
(* keep *) wire [831:0] gl_gold = eng_lane_val;
(* keep *) wire [831:0] gl_dut = gl_ret_eq ? eng_lane_val : eng_lane_other;

// Pure combinational wide-shifter congruence on identical e0_gmask_full
wire eng_e0_mask_eq = gold.e0_valid_q && dut.e0_valid_q;
(* keep *) wire [VLEN-1:0] eng_e0_mask_gold = eng_e0_mask_val;
(* keep *) wire [VLEN-1:0] eng_e0_mask_dut = eng_e0_mask_eq ? eng_e0_mask_val : eng_e0_mask_other;

// Sound over-approximation for unreachable compare-mask accumulator mres_q:
// gold.mres_q and dut.mres_q are driven by independent unconstrained inputs
// (zero sharing). Any reachable mwr_pending_q would immediately falsify
// rf_wdata[0] equality, while pruning the dead mres_q / w_act_sh_d / gcmp
// wide-shift fanin cone cleanly.
(* keep *) wire [VLEN-1:0] mres_gold = eng_mres_g;
(* keep *) wire [VLEN-1:0] mres_dut = eng_mres_d;

// Unmodified u_vrf outputs
logic [3:0] vrf_rd_eq_q;
logic vrf_xr_eq_g_q, vrf_xr_eq_d_q;
(* keep *) wire [4:0][VLEN-1:0] vrf_gold = {
  (observe && vrf_xr_eq_g_q) ? observed : eng_vrf_xr_g,
  eng_vrf_val[3],
  eng_vrf_val[2],
  eng_vrf_val[1],
  eng_vrf_val[0]
};
(* keep *) wire [4:0][VLEN-1:0] vrf_dut = {
  (observe && vrf_xr_eq_d_q) ? observed : eng_vrf_xr_d,
  vrf_rd_eq_q[3] ? eng_vrf_val[3] : eng_vrf_other[3],
  vrf_rd_eq_q[2] ? eng_vrf_val[2] : eng_vrf_other[2],
  vrf_rd_eq_q[1] ? eng_vrf_val[1] : eng_vrf_other[1],
  vrf_rd_eq_q[0] ? eng_vrf_val[0] : eng_vrf_other[0]
};

// ---------------------------------------------------------------------------
// 2. Auxiliary ghost trackers (reset-initialized, zero assumptions)
// ---------------------------------------------------------------------------
always @(posedge i_clk) begin
  if (i_rst) begin
    fp_busy_q <= 1'b0;
    fp_age_q <= 2'd0;
    int_busy_q <= 1'b0;
    int_age_q <= 2'd0;
    crypto_busy_q <= 1'b0;
    crypto_age_q <= 2'd0;
    vrf_rd_eq_q <= 4'd0;
    vrf_xr_eq_g_q <= 1'b0;
    vrf_xr_eq_d_q <= 1'b0;
  end else begin
    for (int r = 0; r < 4; r++)
    vrf_rd_eq_q[r] <= !loading && (gold.u_vrf.i_raddr[r] == dut.u_vrf.i_raddr[r]);
    vrf_xr_eq_g_q <= !loading && (gold.u_vrf.i_raddr[4] == i_b[4:0]);
    vrf_xr_eq_d_q <= !loading && (dut.u_vrf.i_raddr[4] == i_b[4:0]);

    if (!fp_busy_q) begin
      if (gold.u_fp_exec.i_valid) begin
        fp_busy_q <= 1'b1;
        fp_age_q  <= 2'd0;
      end
    end else if (eng_fp_done) begin
      fp_busy_q <= 1'b0;
      fp_age_q  <= 2'd0;
    end else if (fp_age_q != 2'd2) begin
      fp_age_q <= fp_age_q + 2'd1;
    end

    if (!int_busy_q) begin
      if (gold.u_int_exec.i_valid) begin
        int_busy_q <= 1'b1;
        int_age_q  <= 2'd0;
      end
    end else if (eng_int_done) begin
      int_busy_q <= 1'b0;
      int_age_q  <= 2'd0;
    end else if (int_age_q != 2'd2) begin
      int_age_q <= int_age_q + 2'd1;
    end

    if (!crypto_busy_q) begin
      if (gold.u_crypto_exec.i_valid && eng_cr_start) begin
        crypto_busy_q <= 1'b1;
        crypto_age_q  <= 2'd0;
      end
    end else if (eng_cr_done) begin
      crypto_busy_q <= 1'b0;
      crypto_age_q  <= 2'd0;
    end else if (crypto_age_q != 2'd2) begin
      crypto_age_q <= crypto_age_q + 2'd1;
    end
  end
end

// ---------------------------------------------------------------------------
// 3. Unmodified u_vrf input equality & read-address contract checks
// ---------------------------------------------------------------------------
logic [VLEN-1:0] vrf_wmask;
always_comb begin
  for (int b = 0; b < Bytes; b++) vrf_wmask[8*b+:8] = {8{gold.u_vrf.i_wbe[0][b]}};
end

always_comb begin
  if (seen) begin
    assert (gold.u_vrf.i_we == dut.u_vrf.i_we);
    assert (gold.u_vrf.i_we[1] == loading);
    if (loading) begin
      assert (!gold.u_vrf.i_we[0]);
      assert (gold.u_vrf.i_waddr[1] == init[4:0] && dut.u_vrf.i_waddr[1] == init[4:0]);
      assert (gold.u_vrf.i_wbe[1] == '1 && dut.u_vrf.i_wbe[1] == '1);
      assert (gold.u_vrf.i_wdata[1] == data[0] && dut.u_vrf.i_wdata[1] == data[0]);
    end
    if (gold.u_vrf.i_we[0]) begin
      assert (gold.u_vrf.i_waddr[0] == dut.u_vrf.i_waddr[0] &&
              gold.u_vrf.i_wbe[0] == dut.u_vrf.i_wbe[0]);
      assert (((gold.u_vrf.i_wdata[0] ^ dut.u_vrf.i_wdata[0]) & vrf_wmask) == '0);
    end
    assert (gold.u_vrf.i_raddr[4] == i_b[4:0] && dut.u_vrf.i_raddr[4] == i_b[4:0]);
    if (observe) assert (vrf_xr_eq_g_q && vrf_xr_eq_d_q);
  end
end

// ---------------------------------------------------------------------------
// 4. Top-level engine, mutual exclusion, VRF read pipeline & group-ALU
// ---------------------------------------------------------------------------
wire grp_busy_g = gold.seq_valid_q || gold.grp_pipe_busy;
wire grp_busy_d = dut.seq_valid_q || dut.grp_pipe_busy;

wire rf_rd_s1 = gold.r1_valid_q ||
    (int_busy_q && int_age_q >= 2'd1) ||
    (crypto_busy_q && crypto_age_q >= 2'd1) ||
    (fp_busy_q && fp_age_q >= 2'd1);

wire rf_rd_s2 = gold.e0_valid_q ||
    (int_busy_q && int_age_q == 2'd2) ||
    (crypto_busy_q && crypto_age_q == 2'd2) ||
    (fp_busy_q && fp_age_q == 2'd2);

always_comb begin
  if (seen) begin
    // Harness init/observe/loading invariants and top-level mutual exclusion.
    assert (init <= 6'd32);
    if (loading) begin
      assert (!observe && !issued && !wrote);
      assert (gold.o_idle && dut.o_idle);
      assert (!gold.rf_we[0] && !dut.rf_we[0]);
    end
    if (observe) begin
      assert (!loading);
      assert (gold.o_xr_data == observed && dut.o_xr_data == observed);
    end
    assert ($onehot0({grp_busy_g, !gold.aux_idle, !gold.fp_idle, !gold.crypto_idle}));
    assert ($onehot0({grp_busy_d, !dut.aux_idle, !dut.fp_idle, !dut.crypto_idle}));

    // VRF read pipeline lockstep on live executor reads.
    if (rf_rd_s1) begin
      assert (&vrf_rd_eq_q);
      assert (gold.rf_rdata[3:0] == dut.rf_rdata[3:0]);
    end
    if (rf_rd_s2) assert (gold.rf_rdata_q[3:0] == dut.rf_rdata_q[3:0]);
    if (int_busy_q || crypto_busy_q || fp_busy_q || gold.seq_issue_fire)
      assert (gold.rf_raddr == dut.rf_raddr);

    // Group-ALU control pipeline lockstep (only group_shift reaches seq_accept
    // under KIND == 4's legal instruction set, so compare/MWR is unreachable).
    assert ({gold.seq_valid_q, gold.seq_started_q, gold.r1_valid_q, gold.e0_valid_q,
             gold.e1_valid_q, gold.e2_valid_q, gold.w_valid_q, gold.mwr_pending_q,
             gold.pipe_tail_wr_mask_q, gold.o_unsupported} ==
            {dut.seq_valid_q, dut.seq_started_q, dut.r1_valid_q, dut.e0_valid_q,
             dut.e1_valid_q, dut.e2_valid_q, dut.w_valid_q, dut.mwr_pending_q,
             dut.pipe_tail_wr_mask_q, dut.o_unsupported});
    assert (!gold.mwr_pending_q);
    if (gold.r1_valid_q && gold.r1_last_q) assert (!gold.seq_valid_q);
    if (gold.e0_valid_q && gold.e0_last_q) assert (!(gold.seq_valid_q || gold.r1_valid_q));
    if (gold.e1_valid_q && gold.e1_last_q)
      assert (!(gold.seq_valid_q || gold.r1_valid_q || gold.e0_valid_q));
    if (gold.e2_valid_q && gold.e2_last_q)
      assert (!(gold.seq_valid_q || gold.r1_valid_q || gold.e0_valid_q || gold.e1_valid_q));
    if (gold.w_valid_q && gold.w_last_q)
      assert (!(gold.seq_valid_q || gold.r1_valid_q || gold.e0_valid_q || gold.e1_valid_q ||
                gold.e2_valid_q));

    if (gold.seq_valid_q) begin
      assert (gold.seq_sew_q >= 2'd1 && !gold.seq_mask_dest_q);
      assert ({gold.seq_ok_q, gold.seq_no_body_q, gold.seq_mask_dest_q, gold.seq_unary_q,
               gold.seq_use_scalar_q, gold.seq_masked_q, gold.seq_need_vs2_q,
               gold.seq_need_vs1_q, gold.seq_need_v0_q, gold.seq_op_q, gold.seq_vd_q,
               gold.seq_sew_q, gold.seq_width_q, gold.seq_epr_shift_q, gold.seq_last_g_q,
               gold.seq_vl_q, gold.seq_vstart_q, gold.seq_scalar_q, gold.seq_wr_mask_q,
               gold.seq_rd_mask_q, gold.seq_g_q, gold.seq_on_last_q,
               gold.r_vs2_addr_q, gold.r_vs1_addr_q} ==
              {dut.seq_ok_q, dut.seq_no_body_q, dut.seq_mask_dest_q, dut.seq_unary_q,
               dut.seq_use_scalar_q, dut.seq_masked_q, dut.seq_need_vs2_q,
               dut.seq_need_vs1_q, dut.seq_need_v0_q, dut.seq_op_q, dut.seq_vd_q,
               dut.seq_sew_q, dut.seq_width_q, dut.seq_epr_shift_q, dut.seq_last_g_q,
               dut.seq_vl_q, dut.seq_vstart_q, dut.seq_scalar_q, dut.seq_wr_mask_q,
               dut.seq_rd_mask_q, dut.seq_g_q, dut.seq_on_last_q,
               dut.r_vs2_addr_q, dut.r_vs1_addr_q});
    end
    if (gold.r1_valid_q) begin
      assert (gold.r1_sew_q >= 2'd1 && !gold.r1_mask_dest_q);
      assert ({gold.r1_op_q, gold.r1_sew_q, gold.r1_mask_dest_q, gold.r1_masked_q,
               gold.r1_use_scalar_q, gold.r1_first_q, gold.r1_last_q, gold.r1_width_q,
               gold.r1_high_q, gold.r1_vd_reg_q, gold.r1_gbase_q, gold.r1_vl_q,
               gold.r1_vstart_q, gold.r1_scalar_q} ==
              {dut.r1_op_q, dut.r1_sew_q, dut.r1_mask_dest_q, dut.r1_masked_q,
               dut.r1_use_scalar_q, dut.r1_first_q, dut.r1_last_q, dut.r1_width_q,
               dut.r1_high_q, dut.r1_vd_reg_q, dut.r1_gbase_q, dut.r1_vl_q,
               dut.r1_vstart_q, dut.r1_scalar_q});
    end
    if (gold.e0_valid_q) begin
      assert (gold.e0_sew_q >= 2'd1 && !gold.e0_mask_dest_q);
      assert ({gold.e0_width_q, gold.e0_high_q, gold.e0_op_q, gold.e0_sew_q,
               gold.e0_mask_dest_q, gold.e0_masked_q, gold.e0_use_scalar_q,
               gold.e0_first_q, gold.e0_last_q, gold.e0_vd_reg_q, gold.e0_gbase_q,
               gold.e0_vl_q, gold.e0_vstart_q, gold.e0_scalar_q} ==
              {dut.e0_width_q, dut.e0_high_q, dut.e0_op_q, dut.e0_sew_q,
               dut.e0_mask_dest_q, dut.e0_masked_q, dut.e0_use_scalar_q,
               dut.e0_first_q, dut.e0_last_q, dut.e0_vd_reg_q, dut.e0_gbase_q,
               dut.e0_vl_q, dut.e0_vstart_q, dut.e0_scalar_q});
    end
    if (gold.e1_valid_q) begin
      assert (gold.e1_sew_q >= 2'd1 && !gold.e1_mask_dest_q);
      assert ({gold.e1_narrow_q, gold.e1_high_q, gold.e1_sew_q, gold.e1_mask_dest_q,
               gold.e1_masked_q, gold.e1_last_q, gold.e1_vd_reg_q, gold.e1_gbase_q,
               gold.e1_vl_q, gold.e1_vstart_q, gold.e1_gmask_q} ==
              {dut.e1_narrow_q, dut.e1_high_q, dut.e1_sew_q, dut.e1_mask_dest_q,
               dut.e1_masked_q, dut.e1_last_q, dut.e1_vd_reg_q, dut.e1_gbase_q,
               dut.e1_vl_q, dut.e1_vstart_q, dut.e1_gmask_q});
    end
    if (gold.e2_valid_q) begin
      assert (gold.e2_sew_q >= 2'd1 && !gold.e2_mask_dest_q);
      assert ({gold.e2_narrow_q, gold.e2_high_q, gold.e2_sew_q, gold.e2_mask_dest_q,
               gold.e2_last_q, gold.e2_vd_reg_q, gold.e2_gbase_q, gold.e2_act_q} ==
              {dut.e2_narrow_q, dut.e2_high_q, dut.e2_sew_q, dut.e2_mask_dest_q,
               dut.e2_last_q, dut.e2_vd_reg_q, dut.e2_gbase_q, dut.e2_act_q});
    end
    if (gold.w_valid_q) begin
      assert (gold.w_sew_q >= 2'd1 && !gold.w_mask_dest_q);
      assert ({gold.w_narrow_q, gold.w_sew_q, gold.w_mask_dest_q, gold.w_last_q,
               gold.w_vd_reg_q, gold.w_gbase_q, gold.w_wbe_q} ==
              {dut.w_narrow_q, dut.w_sew_q, dut.w_mask_dest_q, dut.w_last_q,
               dut.w_vd_reg_q, dut.w_gbase_q, dut.w_wbe_q});
    end
  end
end

// Group-ALU lane valid lockstep and launch pin checks (vec_int_lane_opt_equiv).
for (genvar l = 0; l < EngLanes; l++) begin : g_gl
  always_comb
    if (seen) begin
      assert ({gold.gen_lanes[l].u_lane.o_valid, gold.gen_lanes[l].u_lane.s1_valid,
               gold.gen_lanes[l].u_lane.s0_valid} ==
              {gold.w_valid_q, gold.e2_valid_q, gold.e1_valid_q});
      assert ({dut.gen_lanes[l].u_lane.o_valid, dut.gen_lanes[l].u_lane.s1_valid,
               dut.gen_lanes[l].u_lane.s0_valid} ==
              {dut.w_valid_q, dut.e2_valid_q, dut.e1_valid_q});
      if (gold.e0_valid_q) begin
        assert ({gold.gen_lanes[l].u_lane.i_op, gold.gen_lanes[l].u_lane.i_sew,
                 gold.gen_lanes[l].u_lane.i_a, gold.gen_lanes[l].u_lane.i_b,
                 gold.gen_lanes[l].u_lane.i_mask} ==
                {dut.gen_lanes[l].u_lane.i_op, dut.gen_lanes[l].u_lane.i_sew,
                 dut.gen_lanes[l].u_lane.i_a, dut.gen_lanes[l].u_lane.i_b,
                 dut.gen_lanes[l].u_lane.i_mask});
      end
    end
end

// ---------------------------------------------------------------------------
// 5. u_int_exec executor-boundary contract (discharged by int_exec*_prove)
// ---------------------------------------------------------------------------
always_comb begin
  if (seen) begin
    assert (int_age_q <= 2'd2);
    if (!int_busy_q) assert (int_age_q == 2'd0);
    if (loading) assert (!int_busy_q);
    if (int_busy_q) assert (!gold.u_int_exec.i_valid && !dut.u_int_exec.i_valid);

    assert ({gold.u_int_exec.i_rst, gold.u_int_exec.i_valid, gold.u_int_exec.i_insn,
             gold.u_int_exec.i_sew, gold.u_int_exec.i_lmul, gold.u_int_exec.i_vl,
             gold.u_int_exec.i_vstart, gold.u_int_exec.i_scalar, gold.u_int_exec.i_vxrm} ==
            {dut.u_int_exec.i_rst, dut.u_int_exec.i_valid, dut.u_int_exec.i_insn,
             dut.u_int_exec.i_sew, dut.u_int_exec.i_lmul, dut.u_int_exec.i_vl,
             dut.u_int_exec.i_vstart, dut.u_int_exec.i_scalar, dut.u_int_exec.i_vxrm});
    if (int_busy_q && int_age_q == 2'd2) assert (gold.u_int_exec.i_rdata == dut.u_int_exec.i_rdata);

    if (!i_rst && gold.u_int_exec.i_valid) begin
      assert (!loading && gold.u_int_exec.o_idle);
      assert (gold.u_int_exec.i_insn[6:0] == 7'h57 && riscv_pkg::vector_int_exec_ok(
          gold.u_int_exec.i_insn
      ));
      assert (gold.u_int_exec.i_vl <= 16'(VLEN));
    end
  end
end

// ---------------------------------------------------------------------------
// 6. u_crypto_exec executor-boundary contract (discharged by crypto_exec*_prove)
// ---------------------------------------------------------------------------
always_comb begin
  if (seen) begin
    assert (crypto_age_q <= 2'd2);
    if (!crypto_busy_q) assert (crypto_age_q == 2'd0);
    if (loading) assert (!crypto_busy_q);
    if (crypto_busy_q) assert (!gold.u_crypto_exec.i_valid && !dut.u_crypto_exec.i_valid);

    assert ({gold.u_crypto_exec.i_rst, gold.u_crypto_exec.i_valid, gold.u_crypto_exec.i_insn,
             gold.u_crypto_exec.i_sew, gold.u_crypto_exec.i_vl, gold.u_crypto_exec.i_vstart,
             gold.u_crypto_exec.i_scalar} ==
            {dut.u_crypto_exec.i_rst, dut.u_crypto_exec.i_valid, dut.u_crypto_exec.i_insn,
             dut.u_crypto_exec.i_sew, dut.u_crypto_exec.i_vl, dut.u_crypto_exec.i_vstart,
             dut.u_crypto_exec.i_scalar});
    if (crypto_busy_q && crypto_age_q == 2'd2)
      assert (gold.u_crypto_exec.i_rdata == dut.u_crypto_exec.i_rdata);

    if (!i_rst && gold.u_crypto_exec.i_valid) begin
      assert (!loading && gold.u_crypto_exec.o_idle);
      assert (riscv_pkg::vector_crypto_ok(gold.u_crypto_exec.i_insn));
    end
  end
end

// ---------------------------------------------------------------------------
// 7. u_fp_exec executor-boundary contract (discharged by caller*_r1_prove)
// ---------------------------------------------------------------------------
always_comb begin
  if (seen) begin
    assert (fp_age_q <= 2'd2);
    if (!fp_busy_q) assert (fp_age_q == 2'd0);
    if (loading) assert (!fp_busy_q);
    if (fp_busy_q) assert (!gold.u_fp_exec.i_valid && !dut.u_fp_exec.i_valid);

    assert ({gold.u_fp_exec.i_rst, gold.u_fp_exec.i_valid, gold.u_fp_exec.i_prepare,
             gold.u_fp_exec.i_overlap, gold.u_fp_exec.i_insn, gold.u_fp_exec.i_sew,
             gold.u_fp_exec.i_vl, gold.u_fp_exec.i_vstart, gold.u_fp_exec.i_scalar,
             gold.u_fp_exec.i_frm, gold.u_fp_exec.i_rw_mask, gold.u_fp_exec.i_wr_mask,
             gold.u_fp_exec.i_next_a, gold.u_fp_exec.i_next_a_rw_mask,
             gold.u_fp_exec.i_next_a_wr_mask, gold.u_fp_exec.i_next_b,
             gold.u_fp_exec.i_next_b_rw_mask, gold.u_fp_exec.i_next_b_wr_mask} ==
            {dut.u_fp_exec.i_rst, dut.u_fp_exec.i_valid, dut.u_fp_exec.i_prepare,
             dut.u_fp_exec.i_overlap, dut.u_fp_exec.i_insn, dut.u_fp_exec.i_sew,
             dut.u_fp_exec.i_vl, dut.u_fp_exec.i_vstart, dut.u_fp_exec.i_scalar,
             dut.u_fp_exec.i_frm, dut.u_fp_exec.i_rw_mask, dut.u_fp_exec.i_wr_mask,
             dut.u_fp_exec.i_next_a, dut.u_fp_exec.i_next_a_rw_mask,
             dut.u_fp_exec.i_next_a_wr_mask, dut.u_fp_exec.i_next_b,
             dut.u_fp_exec.i_next_b_rw_mask, dut.u_fp_exec.i_next_b_wr_mask});

    if (fp_busy_q && fp_age_q == 2'd2) assert (gold.u_fp_exec.i_rdata == dut.u_fp_exec.i_rdata);

    assert (!gold.u_fp_exec.i_prepare && !gold.u_fp_exec.i_next_a && !gold.u_fp_exec.i_next_b);
    assert (gold.u_fp_exec.i_rw_mask == 32'hffffffff && gold.u_fp_exec.i_wr_mask == 32'hffffffff);
    if (!i_rst && gold.u_fp_exec.i_valid) begin
      assert (!loading && gold.u_fp_exec.o_idle && gold.u_fp_exec.o_ready);
      assert (gold.u_fp_exec.i_overlap == vec_pkg::vector_fp_overlap(gold.u_fp_exec.i_insn));
      assert (gold.u_fp_exec.i_insn[6:0] == 7'h57 && riscv_pkg::vector_fp_ok(
          gold.u_fp_exec.i_insn
      ) && !(gold.u_fp_exec.i_insn[14:12] == 3'd1 && gold.u_fp_exec.i_insn[31:26] == 6'h10) &&
          !(gold.u_fp_exec.i_insn[14:12] == 3'd1 && gold.u_fp_exec.i_sew == 2'd1 &&
            (gold.u_fp_exec.i_insn[31:26] == 6'h01 || gold.u_fp_exec.i_insn[31:26] == 6'h03)));
    end
  end
end
