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

// Standalone one-frame lockstep induction proving gold_vec_crypto_exec ==
// vec_crypto_exec (KIND == 6, VRF_REG_DATA == 1) at VLEN = 128, 256, 512.
// Discharges the u_crypto_exec executor-boundary abstraction in engine*_prove:
// - Drives independent i_rdata on gold vs dut before age 2, proving
//   u_crypto_exec never samples registered VRF data earlier than two cycles
//   after instruction acceptance.
// - Proves cycle-by-cycle equality of all 8 u_crypto_exec outputs (o_idle,
//   o_stream_ready, o_final_read, o_we every cycle; o_raddr whenever !o_idle;
//   o_waddr/o_wbe/o_wdata whenever o_we) plus idle-output invariants
//   (o_idle -> !o_stream_ready && !o_final_read && !o_we).
// - Discharges u_aes via vec_aes_group_equiv and u_ghash/u_clmul+delay via
//   vec_ghash_karatsuba_equiv after asserting exact launch pin equality and
//   mutual exclusion; SHA launches one cycle earlier in the DUT. Check
//   its registered launch pins against gold and delay the corresponding
//   symbolic payload by one cycle for the gold return. AES launches on
//   the same cycle and returns two cycles earlier in the DUT.

localparam int unsigned CrBypW = (VLEN == 128) ? 128 : 256;

// ---------------------------------------------------------------------------
// 1. Leaf & combinational congruence contract wires (connect -nomap in .sby)
// ---------------------------------------------------------------------------
wire cr_aes_ret_eq = gold.u_aes.s1_valid && dut.aes_ready;
logic [CrBypW-1:0] cr_aes_val_q, cr_aes_delay_q;
logic [2:0][1:0] cr_now_q[3], cr_hit_q[3];
logic [2:0][255:0] cr_expected;
always_ff @(posedge i_clk) begin
  cr_aes_val_q   <= eng_aes_val[CrBypW-1:0];
  cr_aes_delay_q <= cr_aes_val_q;
  for (int p = 0; p < 3; p++) begin
    cr_now_q[0][p] <= gold.aes_launch && gold.extract.dest.addr == gold.raddr_q[p] &&
        gold.extract.dest.lane == gold.lane ? {gold.active[2], gold.active[0]} : 2'b00;
    cr_hit_q[0][p] <= gold.aes_pipe_q[0] && gold.op_q.dest.addr == gold.raddr_q[p] &&
        gold.op_q.dest.lane == gold.lane ? {gold.active_q[0][2], gold.active_q[0][0]} : 2'b00;
  end
  for (int j = 1; j < 3; j++) begin
    cr_now_q[j] <= cr_now_q[j-1];
    cr_hit_q[j] <= cr_hit_q[j-1];
  end
end

// Within one instruction only unused AES ports can alias an earlier beat
// at distances two and three. Check even these words against the symbolic
// result selected by the gold tags. Live launch pins still match exactly.
always_comb begin
  cr_expected = {gold.d_q, gold.b_q, gold.a_q};
  for (int p = 0; p < 3; p++) begin
    for (int h = 0; h < CrBypW / 128; h++) begin
      if (cr_hit_q[2][p][h]) cr_expected[p][128*h+:128] = cr_aes_delay_q[128*h+:128];
      if (cr_now_q[2][p][h]) cr_expected[p][128*h+:128] = cr_aes_val_q[128*h+:128];
    end
  end
end
wire cr_sha_ret_eq = gold.u_sha.s3_valid && dut.sv;
logic [255:0] cr_sha_val_q;
logic [2:0][255:0] cr_operands_q;
vec_pkg::sha_op_e cr_sha_op_q;
logic cr_wide_q;
always_ff @(posedge i_clk) begin
  cr_sha_val_q <= eng_sha_val;
  cr_operands_q <= {dut.u_sha.i_vs2, dut.u_sha.i_vs1, dut.u_sha.i_vd};
  cr_sha_op_q <= dut.u_sha.i_op;
  cr_wide_q <= dut.u_sha.i_sew64;
end
wire cr_gh_ret_eq = gold.gv && dut.gv;
wire cr_cl_ret_eq = gold.cv && dut.cv;

(* keep *) wire [CrBypW-1:0] cr_aes_gold = cr_aes_delay_q;
(* keep *) wire [CrBypW-1:0] cr_aes_dut =
    cr_aes_ret_eq ? eng_aes_val[CrBypW-1:0] : eng_aes_other[CrBypW-1:0];
(* keep *) wire [255:0] cr_sha_gold = cr_sha_val_q;
(* keep *) wire [255:0] cr_sha_dut = cr_sha_ret_eq ? eng_sha_val : eng_sha_other;
(* keep *) wire [CrBypW-1:0] cr_gh_gold = eng_gh_val[CrBypW-1:0];
(* keep *) wire [CrBypW-1:0] cr_gh_dut =
    cr_gh_ret_eq ? eng_gh_val[CrBypW-1:0] : eng_gh_other[CrBypW-1:0];
(* keep *) wire [CrBypW-1:0] cr_cl_gold = eng_cl2_val[CrBypW-1:0];
(* keep *) wire [CrBypW-1:0] cr_cl_dut =
    cr_cl_ret_eq ? eng_cl2_val[CrBypW-1:0] : eng_cl2_other[CrBypW-1:0];

wire cr_grp_eq = gold.read_valid_q[1] && dut.read_valid_q[1];
(* keep *) wire [2:0][127:0] cr_grp_gold = eng_cr_grp_val;
(* keep *) wire [2:0][127:0] cr_grp_dut = cr_grp_eq ? eng_cr_grp_val : eng_cr_grp_other;

// ---------------------------------------------------------------------------
// 2. One-frame lockstep and leaf/boundary assertions
// ---------------------------------------------------------------------------
wire [1:0] cst = gold.state;
wire [4:0] g_aes_v = {
  gold.aes_valid_q,
  gold.u_aes.o_valid,
  gold.u_aes.s2_valid,
  gold.u_aes.s1_valid,
  gold.u_aes.s0_valid
};
wire [4:0] d_aes_v = {
  dut.aes_valid_q, dut.av, dut.aes_mid_valid_q, dut.aes_ready, dut.u_aes.s1_valid
};
wire [3:0] g_sha_v = {
  gold.u_sha.o_valid, gold.u_sha.s3_valid, gold.u_sha.s2_valid, gold.u_sha.s1_valid
};
wire [3:0] d_sha_v = {dut.sv_q, dut.u_sha.o_valid, dut.u_sha.s3_valid, dut.u_sha.s2_valid};
wire [4:0] g_gh_v = {
  gold.gv_q,
  gold.u_ghash.o_valid,
  gold.u_ghash.lane_valid,
  gold.u_ghash.u_ll.s1_valid,
  gold.u_ghash.u_ll.s0_valid
};
wire [4:0] d_gh_v = {dut.gv_q, dut.u_ghash.o_valid, dut.u_ghash.g_valid_q};
wire [4:0] g_cl_v = {
  gold.cv4_q, gold.cv, gold.u_clmul.o_valid, gold.u_clmul.s1_valid, gold.u_clmul.s0_valid
};
wire [4:0] d_cl_v = {dut.cv4_q, dut.u_ghash.o_carry_valid, dut.u_ghash.c_valid_q};

// KIND 6 accepts only at idle. Each non-split AES or SHA read advances one beat.
// At VLEN 512 two beats share a register. Even the two-cycle tap
// targets a different register from the current destination at every width.
localparam int unsigned CrBeatsPerReg = VLEN == 512 ? 2 : 1;
wire [15:0] cr_beat = gold.idx_q >> (gold.dual_op ? 3 : 2);
wire [15:0] cr_last_reg = (gold.last_idx_q >> (gold.dual_op ? 3 : 2)) / CrBeatsPerReg;
wire [4:0] cr_vd = gold.insn_q[11:7];
wire [4:0] cr_vs2 = gold.insn_q[24:20];
wire [4:0] cr_vs1 = gold.insn_q[19:15];
wire [4:0] cr_offset = 5'(cr_beat / CrBeatsPerReg);
wire [3:0] cr_pending = {gold.valid_q[1:0], gold.read_valid_q};
wire [3:0][4:0] cr_pending_addr = {
  gold.s4_tag.addr, gold.op_q.dest.addr, gold.read1_q.dest.addr, gold.read0_q.dest.addr
};

always_comb begin
  if (seen && cst == 2'd1 && !gold.split_group) begin
    if (gold.valid_q[1]) assert (gold.sha_pipe_q[1] == gold.sha);
    if (!gold.clmul && !gold.ghash) begin
      assert (!gold.pause_q && gold.sew_q[1]);
      assert (gold.idx_q[1:0] == 0 && gold.last_idx_q[1:0] == 0);
      if (gold.dual_op) assert (!gold.idx_q[2] && !gold.last_idx_q[2]);
      assert (gold.idx_q <= gold.last_idx_q && cr_last_reg < 8);
      assert (gold.final_q == (gold.idx_q == gold.last_idx_q));
      if (gold.sha) begin
        assert (5'(cr_vd - cr_vs2) > cr_last_reg && 5'(cr_vd - cr_vs1) > cr_last_reg);
      end else begin
        assert (gold.sew_q == 2);
        assert (gold.scalar_key || cr_vd == cr_vs2 || 5'(cr_vd - cr_vs2) > cr_last_reg);
      end
      if (!gold.scalar_key) assert (gold.raddr_q[0] == cr_vs2 + cr_offset);
      assert (gold.raddr_q[1] == cr_vs1 + cr_offset);
      assert (gold.raddr_q[2] == cr_vd + cr_offset);
      if (gold.valid_q[0]) assert (gold.tag_q[0] == gold.op_q.dest);
      for (int k = 0; k < 4; k++) begin
        if (cr_pending[k]) begin
          assert (cr_beat >= k + 1);
          assert (cr_pending_addr[k] == cr_vd + 5'((cr_beat - (k + 1)) / CrBeatsPerReg));
        end
      end
    end
  end
end

always_comb begin
  if (seen) begin
    // Age-2 registered VRF sampling invariants (matches engine_prove contract).
    assert (crypto_age_q <= 2'd2);
    if (!gold.o_idle && crypto_age_q == 2'd0)
      assert (gold.read_valid_q == 2'd0 && gold.valid_q == 5'd0 &&
              gold.split_q == 2'd0 && !gold.write_valid_q);
    if (!gold.o_idle && crypto_age_q == 2'd1)
      assert (!gold.read_valid_q[1] && gold.valid_q == 5'd0 &&
              gold.split_q == 2'd0 && !gold.write_valid_q);

    assert (cst <= 2'd2);
    assert ({gold.state, gold.last_q, gold.read_valid_q, gold.valid_q, gold.aes_pipe_q,
             gold.ghash_pipe_q, gold.carry_pipe_q, gold.sha_pipe_q,
             gold.split_q, gold.write_valid_q, gold.write_active_q} ==
            {dut.state, dut.last_q, dut.read_valid_q, dut.valid_q, dut.aes_pipe_q,
             dut.ghash_pipe_q, dut.carry_pipe_q, dut.sha_pipe_q,
             dut.split_q, dut.write_valid_q, dut.write_active_q});
    assert (gold.write_valid_q == (|gold.write_active_q));
    if (VLEN == 128) assert (gold.write_active_q[3:2] == 2'b00);
    assert (g_aes_v == d_aes_v);
    if (gold.u_aes.s2_valid) assert (dut.aes_mid_q == cr_aes_val_q);
    if (gold.av) assert (dut.aes_align_q == cr_aes_delay_q);
    for (int j = 0; j < 3; j++) begin
      if (j == 0 ? gold.read_valid_q[0] : j == 1 ? gold.read_valid_q[1] : gold.valid_q[0]) begin
        if (j < 2) begin
          assert (dut.aes_now_q[j] == cr_now_q[j]);
          assert (dut.aes_hit_q[j] == cr_hit_q[j]);
        end
        if (|cr_now_q[j] || |cr_hit_q[j]) begin
          if (|cr_now_q[j]) assert (g_aes_v[j]);
          if (|cr_hit_q[j]) assert (g_aes_v[j+1]);
          assert (!gold.sha && !gold.clmul && !gold.ghash);
          assert (!(|cr_now_q[j][2]) && !(|cr_hit_q[j][2]));
          if (|cr_now_q[j][0] || |cr_hit_q[j][0]) assert (gold.scalar_key);
        end
      end
    end
    assert (gold.aes_pipe_q == g_aes_v[2:0]);
    assert (g_sha_v == d_sha_v);
    if (gold.sv) begin
      assert (dut.s4_align_q == cr_sha_val_q[CrBypW-1:0]);
      if (VLEN == 128) assert (dut.split_align_q == cr_sha_val_q[255:128]);
    end
    assert (g_gh_v == d_gh_v);
    assert (gold.ghash_pipe_q == g_gh_v[2:0]);
    assert (g_cl_v == d_cl_v);
    assert (gold.carry_pipe_q == g_cl_v[2:0]);
    assert (gold.sha_pipe_q == {g_sha_v[1:0], gold.valid_q[0] && gold.op_q.sha});
    for (int k = 0; k < 4; k++) begin
      assert ($onehot0({g_aes_v[k+1], g_sha_v[k], g_gh_v[k+1], g_cl_v[k+1]}));
      assert ((g_aes_v[k+1] || g_sha_v[k] || g_gh_v[k+1] || g_cl_v[k+1]) == gold.valid_q[k+1]);
    end
    assert (g_aes_v[0] == (gold.valid_q[0] && !gold.op_q.dest.carry &&
                           !gold.op_q.sha && !gold.op_q.ghash));
    assert (g_gh_v[0] == (gold.valid_q[0] && gold.op_q.ghash));
    assert (g_cl_v[0] == (gold.valid_q[0] && gold.op_q.dest.carry));
    if (gold.aes_valid_q || gold.gv_q || gold.cv4_q) assert (gold.s4_align_q == dut.s4_align_q);

    // Executor boundary output obligations discharged for engine_prove.
    assert ({gold.o_idle, gold.o_stream_ready, gold.o_final_read, gold.o_we} ==
            {dut.o_idle, dut.o_stream_ready, dut.o_final_read, dut.o_we});
    if (gold.o_idle) assert (!gold.o_stream_ready && !gold.o_final_read && !gold.o_we);
    if (!gold.o_idle) assert (gold.o_raddr == dut.o_raddr);

    if (cst == 2'd0) begin
      assert (gold.last_q[7:0] == 8'd0);
      assert (gold.read_valid_q == 2'd0 && gold.valid_q == 5'd0 &&
              gold.split_q == 2'd0 && !gold.write_valid_q);
    end else begin
      assert (riscv_pkg::vector_crypto_ok(gold.insn_q));
      assert ({gold.insn_q, gold.sew_q, gold.idx_q, gold.last_idx_q, gold.scalar_q,
               gold.first_q, gold.pause_q, gold.final_q, gold.vstart_lo_q, gold.vl_m1_lo_q,
               gold.raddr_q} ==
              {dut.insn_q, dut.sew_q, dut.idx_q, dut.last_idx_q, dut.scalar_q,
               dut.first_q, dut.pause_q, dut.final_q, dut.vstart_lo_q, dut.vl_m1_lo_q,
               dut.raddr_q});
      if (!gold.clmul && !gold.dual_op) begin
        assert (gold.vstart_lo_q == 2'd0);
        assert (gold.vl_m1_lo_q == ((VLEN >= 256) ? 2'd3 : 2'd1));
      end
      if (VLEN == 128) begin
        assert (gold.vstart_lo_q[1] == 1'b0);
        assert (gold.vl_m1_lo_q[1] == 1'b0);
      end
      if (!gold.split_group) assert (gold.split_q == 2'd0);
      if (cst == 2'd1) begin
        assert (gold.last_q == 10'd0);
      end else begin
        assert ($onehot(gold.last_q));
        if (!gold.split_group) assert (gold.last_q[9:8] == 2'd0);
        if (gold.read_valid_q[0]) assert (gold.last_q[0]);
        if (gold.read_valid_q[1]) assert (|gold.last_q[1:0]);
        for (int k = 0; k < 5; k++) begin
          if (gold.valid_q[k]) assert ((gold.last_q & ((10'd1 << (k + 3)) - 10'd1)) != 0);
        end
        if (gold.split_q[0]) assert (|gold.last_q[7:0]);
        if (gold.split_q[1]) assert (|gold.last_q[8:0]);
        if (gold.write_valid_q) assert (gold.split_group ? (|gold.last_q) : (|gold.last_q[7:0]));
      end

      if (gold.read_valid_q[0]) begin
        assert (gold.read0_q.sha == gold.sha && gold.read0_q.ghash == gold.ghash);
        assert (gold.read0_q.key == gold.scalar_key);
        assert ({gold.read0_q, gold.scalar_pipe_q[0]} == {dut.read0_q, dut.scalar_pipe_q[0]});
        assert (gold.read0_q.dest.carry == gold.clmul);
        if (!gold.clmul) assert (!gold.read0_q.masked);
        if (!gold.clmul && !gold.dual_op)
          assert (gold.read0_q.in_range == ((VLEN >= 256) ? 4'b1111 : 4'b0011));
        if (VLEN == 128) assert (gold.read0_q.in_range[3:2] == 2'b00);
        assert (gold.read0_q.dest.wide == (!gold.clmul && gold.sew_q == 2'd3));
        assert (gold.read0_q.dest.split == gold.split_group);
        assert (gold.read0_q.dest.dual == gold.dual_op);
        if (gold.split_group) assert (gold.read0_q.sha);
        if (!gold.split_group) assert (!gold.read0_q.high_half);
        if (gold.read0_q.first) assert (!gold.read_valid_q[1]);
        assert (!(gold.read0_q.dest.carry && gold.read0_q.ghash));
        assert (!(gold.read0_q.dest.carry && gold.read0_q.sha));
        assert (!(gold.read0_q.ghash && gold.read0_q.sha));
        assert (gold.read0_q.aes_op <= vec_pkg::VA_KF2);
        assert (gold.bypass_q[0] == dut.bypass_q[0]);
        assert (gold.bypass_l1_q[0] == dut.bypass_l1_q[0]);
        assert (gold.bypass_hi_q[0] == dut.bypass_hi_q[0]);
        assert (gold.bypass_l3_q[0] == dut.bypass_l3_q[0]);
        for (int p = 0; p < 3; p++) begin
          if (gold.bypass_q[0][p][0] || gold.bypass_l1_q[0][p][0] ||
              gold.bypass_hi_q[0][p][0] || gold.bypass_l3_q[0][p][0])
            assert (gold.prev_q == dut.prev_q);
          if (gold.bypass_q[0][p][1] || gold.bypass_l1_q[0][p][1] ||
              gold.bypass_hi_q[0][p][1] || gold.bypass_l3_q[0][p][1])
            assert (gold.write_valid_q && gold.o_wdata[CrBypW-1:0] == dut.o_wdata[CrBypW-1:0]);
          if (gold.bypass_q[0][p][2])
            assert ((gold.valid_q[4] && (|gold.active_q[4])) || gold.split_high);
          if (gold.bypass_l1_q[0][p][2] || gold.bypass_hi_q[0][p][2] || gold.bypass_l3_q[0][p][2])
            assert (gold.valid_q[4] && (|gold.active_q[4]));
          if (gold.bypass_q[0][p][3] || gold.bypass_l1_q[0][p][3] ||
              gold.bypass_hi_q[0][p][3] || gold.bypass_l3_q[0][p][3])
            assert (gold.valid_q[3] && (|gold.active_q[3]) &&
                    (gold.av || gold.gv || gold.cv || gold.u_sha.s3_valid));
          if (gold.bypass_q[0][p][4] || gold.bypass_l1_q[0][p][4] ||
              gold.bypass_hi_q[0][p][4] || gold.bypass_l3_q[0][p][4])
            assert (gold.valid_q[2] && (|gold.active_q[2]) &&
                    (gold.aes_pipe_q[2] || gold.ghash_pipe_q[2] || gold.carry_pipe_q[2]));
        end
      end
      if (gold.read_valid_q[1]) begin
        assert (gold.read1_q.sha == gold.sha && gold.read1_q.ghash == gold.ghash);
        assert (gold.read1_q.key == gold.scalar_key);
        for (int p = 0; p < 3; p++) begin
          for (int w = 0; w < CrBypW / 64; w++) begin
            logic [4:0] history;
            logic [6:0] hits;
            logic [7:0] sel;
            history = w < 2 ? gold.bypass_q[1][p] : gold.bypass_hi_q[1][p];
            if (gold.clmul && w == 1) history = gold.bypass_l1_q[1][p];
            if (gold.clmul && w == 3) history = gold.bypass_l3_q[1][p];
            hits   = {cr_now_q[1][p][w/2], cr_hit_q[1][p][w/2], history};
            sel[0] = !(|hits);
            for (int k = 0; k < 7; k++) sel[k+1] = hits[k] && !(|(hits >> (k + 1)));
            assert (dut.select_q[p][w] == sel);
          end
        end
        assert ({gold.read1_q, gold.scalar_pipe_q[1]} == {dut.read1_q, dut.scalar_pipe_q[1]});
        assert (gold.read1_q.dest.carry == gold.clmul);
        if (!gold.clmul) assert (!gold.read1_q.masked);
        if (!gold.clmul && !gold.dual_op)
          assert (gold.read1_q.in_range == ((VLEN >= 256) ? 4'b1111 : 4'b0011));
        if (VLEN == 128) assert (gold.read1_q.in_range[3:2] == 2'b00);
        assert (gold.read1_q.dest.wide == (!gold.clmul && gold.sew_q == 2'd3));
        assert (gold.read1_q.dest.split == gold.split_group);
        assert (gold.read1_q.dest.dual == gold.dual_op);
        if (gold.split_group) assert (gold.read1_q.sha);
        if (!gold.split_group) assert (!gold.read1_q.high_half);
        assert (!(gold.read1_q.dest.carry && gold.read1_q.ghash));
        assert (!(gold.read1_q.dest.carry && gold.read1_q.sha));
        assert (!(gold.read1_q.ghash && gold.read1_q.sha));
        assert (gold.read1_q.aes_op <= vec_pkg::VA_KF2);
        assert (gold.bypass_q[1] == dut.bypass_q[1]);
        assert (gold.bypass_l1_q[1] == dut.bypass_l1_q[1]);
        assert (gold.bypass_hi_q[1] == dut.bypass_hi_q[1]);
        assert (gold.bypass_l3_q[1] == dut.bypass_l3_q[1]);
        for (int p = 0; p < 3; p++) begin
          if (gold.bypass_q[1][p][0] || gold.bypass_l1_q[1][p][0] ||
              gold.bypass_hi_q[1][p][0] || gold.bypass_l3_q[1][p][0])
            assert (gold.older_q == dut.older_q);
          if (gold.bypass_q[1][p][1] || gold.bypass_l1_q[1][p][1] ||
              gold.bypass_hi_q[1][p][1] || gold.bypass_l3_q[1][p][1])
            assert (gold.prev_q == dut.prev_q);
          if (gold.bypass_q[1][p][2] || gold.bypass_l1_q[1][p][2] ||
              gold.bypass_hi_q[1][p][2] || gold.bypass_l3_q[1][p][2])
            assert (gold.write_valid_q && gold.o_wdata[CrBypW-1:0] == dut.o_wdata[CrBypW-1:0]);
          if (gold.bypass_q[1][p][3] || gold.bypass_l1_q[1][p][3] ||
              gold.bypass_hi_q[1][p][3] || gold.bypass_l3_q[1][p][3])
            assert (gold.valid_q[4] && (gold.aes_valid_q || gold.gv_q || gold.cv4_q || gold.sv));
          if (gold.bypass_q[1][p][4] || gold.bypass_l1_q[1][p][4] ||
              gold.bypass_hi_q[1][p][4] || gold.bypass_l3_q[1][p][4])
            assert (gold.valid_q[3] && (gold.av || gold.gv || gold.cv));
        end
      end
      if (gold.first_q) assert (gold.read_valid_q == 2'd0);
      if (!gold.first_q &&
          !(gold.read_valid_q[0] && gold.read0_q.first) &&
          !(gold.read_valid_q[1] && gold.read1_q.first)) begin
        assert ({gold.mask_q, gold.key_q} == {dut.mask_q, dut.key_q});
      end
      if (gold.split_group) assert (gold.sha);
      if (gold.split_group && cst == 2'd1 && gold.idx_q[1]) begin
        if (gold.pause_q)
          assert (gold.read_valid_q[0] && !gold.read0_q.high_half);
          else assert (gold.read_valid_q[1] && !gold.read1_q.high_half);
      end
      if ((gold.read_valid_q[0] && gold.read0_q.high_half) ||
          (gold.read_valid_q[1] && gold.read1_q.high_half)) begin
        assert (gold.low_q == dut.low_q);
      end
      if (gold.valid_q[0]) begin
        assert ({cr_expected[0], cr_expected[1], cr_expected[2], gold.active_q[0], gold.tag_q[0]} ==
                {cr_operands_q, dut.active_q[0], dut.tag_q[0]});
        if (!gold.clmul && !gold.dual_op)
          assert (gold.active_q[0] == ((VLEN >= 256) ? 4'b1111 : 4'b0011));
        if (!gold.clmul && !gold.dual_op)
          assert (gold.op_q.in_range == ((VLEN >= 256) ? 4'b1111 : 4'b0011));
        if (VLEN == 128) assert (gold.active_q[0][3:2] == 2'b00);
        assert (gold.tag_q[0][1] == gold.split_group);
        assert (gold.tag_q[0][0] == gold.dual_op);
        assert (gold.op_q.sha == gold.sha && gold.op_q.ghash == gold.ghash);
        assert (gold.op_q.dest.carry == gold.clmul);
        if (gold.split_group) assert (gold.op_q.sha);
        assert (!(gold.op_q.dest.carry && gold.op_q.ghash));
        assert (!(gold.op_q.dest.carry && gold.op_q.sha));
        assert (!(gold.op_q.ghash && gold.op_q.sha));
        assert (gold.op_q.aes_op <= vec_pkg::VA_KF2);
      end
      for (int k = 1; k < 5; k++) begin
        if (gold.valid_q[k]) begin
          assert ({gold.active_q[k], gold.tag_q[k]} == {dut.active_q[k], dut.tag_q[k]});
          if (!gold.clmul && !gold.dual_op)
            assert (gold.active_q[k] == ((VLEN >= 256) ? 4'b1111 : 4'b0011));
          if (VLEN == 128) assert (gold.active_q[k][3:2] == 2'b00);
          assert (gold.tag_q[k][1] == gold.split_group);
          assert (gold.tag_q[k][0] == gold.dual_op);
          if (gold.split_group) assert (g_sha_v[k-1]);
        end
      end
      if (gold.split_q[0]) begin
        assert ({gold.split_data_q, gold.split_addr_q} == {dut.split_data_q, dut.split_addr_q});
      end
      if (gold.split_q[1]) begin
        assert ({gold.split_delay_q, gold.split_delay_addr_q} ==
                {dut.split_delay_q, dut.split_delay_addr_q});
      end
      if (gold.write_valid_q) begin
        assert (gold.write_q.split == gold.split_group);
        assert ({gold.write_q.addr, gold.write_q.split, gold.o_wdata, gold.o_wbe} ==
                {dut.write_q.addr, dut.write_q.split, dut.o_wdata, dut.o_wbe});
        if (!gold.split_group)
          assert ({gold.write_q.lane, gold.write_q.carry, gold.write_q.wide, gold.write_q.dual} ==
                  {dut.write_q.lane, dut.write_q.carry, dut.write_q.wide, dut.write_q.dual});
      end
    end

    // Leaf launch pin checks (vec_aes_group_equiv & vec_ghash_karatsuba_equiv).
    assert (gold.u_aes.i_valid == dut.u_aes.i_valid);
    if (gold.u_aes.i_valid) begin
      assert (gold.u_aes.i_op <= vec_pkg::VA_KF2);
      assert ({gold.u_aes.i_op, gold.u_aes.i_rnd, gold.u_aes.i_state, gold.u_aes.i_key} ==
              {dut.u_aes.i_op, dut.u_aes.i_rnd, dut.u_aes.i_state, dut.u_aes.i_key});
    end
    if (gold.launch) assert (gold.extract == dut.extract);
    assert (gold.u_sha.i_valid == dut.u_sha.s1_valid);
    if (gold.u_sha.i_valid) begin
      assert ({gold.u_sha.i_op, gold.u_sha.i_sew64, gold.u_sha.i_vs2, gold.u_sha.i_vs1,
               gold.u_sha.i_vd} == {cr_sha_op_q, cr_wide_q, cr_operands_q});
    end
    assert (gold.u_ghash.i_valid == dut.u_ghash.i_valid);
    assert (gold.u_clmul.i_valid == dut.u_ghash.i_carry);
    assert (gold.u_clmul1.i_valid == (dut.u_ghash.i_carry && dut.u_ghash.i_c1_en));
    assert (!(gold.u_ghash.i_valid && gold.u_clmul.i_valid));
    if (gold.u_ghash.i_valid) begin
      assert ({gold.u_ghash.i_gmul, gold.u_ghash.i_vd, gold.u_ghash.i_vs2, gold.u_ghash.i_vs1} ==
              {dut.u_ghash.i_gmul, dut.u_ghash.i_vd, dut.u_ghash.i_vs2, dut.u_ghash.i_vs1});
    end
    if (gold.u_clmul.i_valid) begin
      assert ({gold.u_clmul.i_high, gold.u_clmul.i_a, gold.u_clmul.i_b,
               gold.u_clmul1.i_high, gold.u_clmul1.i_a, gold.u_clmul1.i_b} ==
              {dut.u_ghash.i_high, dut.u_ghash.i_a, dut.u_ghash.i_b,
               dut.u_ghash.i_high, dut.u_ghash.i_a1, dut.u_ghash.i_b1});
    end
  end
end
if (VLEN >= 256) begin : g_hi_chk
  always_comb begin
    if (seen) begin
      assert (gold.g_aes_hi.u_aes_hi.i_valid == dut.g_aes_hi.u_aes_hi.i_valid);
      if (gold.g_aes_hi.u_aes_hi.i_valid) begin
        assert ({gold.g_aes_hi.u_aes_hi.i_op, gold.g_aes_hi.u_aes_hi.i_rnd,
                 gold.g_aes_hi.u_aes_hi.i_state, gold.g_aes_hi.u_aes_hi.i_key} ==
                {dut.g_aes_hi.u_aes_hi.i_op, dut.g_aes_hi.u_aes_hi.i_rnd,
                 dut.g_aes_hi.u_aes_hi.i_state, dut.g_aes_hi.u_aes_hi.i_key});
      end
      assert (gold.g_ghash_hi.u_ghash_hi.i_valid == dut.g_ghash_hi.u_ghash_hi.i_valid);
      assert (gold.g_ghash_hi.u_clmul2.i_valid == dut.g_ghash_hi.u_ghash_hi.i_carry);
      assert (gold.g_ghash_hi.u_clmul3.i_valid ==
              (dut.g_ghash_hi.u_ghash_hi.i_carry && dut.g_ghash_hi.u_ghash_hi.i_c1_en));
      assert (!(gold.g_ghash_hi.u_ghash_hi.i_valid && gold.g_ghash_hi.u_clmul2.i_valid));
      if (gold.g_ghash_hi.u_ghash_hi.i_valid) begin
        assert ({gold.g_ghash_hi.u_ghash_hi.i_gmul, gold.g_ghash_hi.u_ghash_hi.i_vd,
                 gold.g_ghash_hi.u_ghash_hi.i_vs2, gold.g_ghash_hi.u_ghash_hi.i_vs1} ==
                {dut.g_ghash_hi.u_ghash_hi.i_gmul, dut.g_ghash_hi.u_ghash_hi.i_vd,
                 dut.g_ghash_hi.u_ghash_hi.i_vs2, dut.g_ghash_hi.u_ghash_hi.i_vs1});
      end
      if (gold.g_ghash_hi.u_clmul2.i_valid) begin
        assert ({gold.g_ghash_hi.u_clmul2.i_high, gold.g_ghash_hi.u_clmul2.i_a,
                 gold.g_ghash_hi.u_clmul2.i_b, gold.g_ghash_hi.u_clmul3.i_high,
                 gold.g_ghash_hi.u_clmul3.i_a, gold.g_ghash_hi.u_clmul3.i_b} ==
                {dut.g_ghash_hi.u_ghash_hi.i_high, dut.g_ghash_hi.u_ghash_hi.i_a,
                 dut.g_ghash_hi.u_ghash_hi.i_b, dut.g_ghash_hi.u_ghash_hi.i_high,
                 dut.g_ghash_hi.u_ghash_hi.i_a1, dut.g_ghash_hi.u_ghash_hi.i_b1});
      end
    end
  end
end
