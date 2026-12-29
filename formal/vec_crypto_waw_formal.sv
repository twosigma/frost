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

// Three back-to-back committed crypto instructions through the production VIQ
// and vec_crypto_exec at VLEN=256 (VRF_REG_DATA=1). Proves youngest-wins
// seven-tap bypass priority when P1 and P2 both match P3's read, and direct
// S=4 cross-sub-engine GHASH/GMUL -> AES/SHA-256 handoffs across:
//   family == 0: e32 256b dual AES / 256b dual GHASH WAW+RAW (S=2 for AES
//                and S=4 for GHASH producers and split lo/hi
//                half-forwarding when vl2=4 overwrites lo only)
//   family == 1: e64 4-lane Zvbc carry S=4 WAW+RAW (5'b10100) and mixed-vl
//                4-lane preservation (all vl1,vl2,vl3 in 1..4)
//   family == 2: e32 cross-op 256b dual SHA-256 <-> 256b dual AES / 256b dual
//                GHASH half-forwarding in both directions (including split
//                lo/hi bypass and S=4 GHASH -> dual AES/SHA-256 spacing)
//   family == 3: direct e32 256b dual GHASH/GMUL -> dual AES/SHA-256 RAW
//                handoff at S>=4 (forbidding S=3) with mixed vl in {4,8}
//                across all three reader ports (vs2/p0, vs1/p1, vd/p2).
module vec_crypto_waw_formal #(
    parameter int VLEN = 256
) (
    input logic clk,
    input logic [255:0] raw_gh,
    other_gh,
    raw_aes,
    other_aes,
    raw_sha,
    other_sha,
    raw_cl,
    other_cl,
    input logic [1:0] raw_family,
    input logic [1:0] raw_p3_mode,
    input logic [2:0] raw_vl1,
    raw_vl2,
    raw_vl3,
    input logic [1:0] raw_gap2,
    raw_gap3,
    input logic raw_hi1,
    raw_hi2,
    raw_hi3,
    input logic [63:0] raw_scalar,
    input logic [4:0] raw_watch_r,
    input logic [VLEN-1:0] raw_watch_seed,
    input logic [2:0][VLEN-1:0] raw_free_rd
);
  localparam int Bytes = VLEN / 8;
  logic [5:0] cycle = 0;

  // Latch the symbolic 3-op transaction on the reset edge and hold it stable.
  logic [1:0] saved_family;
  logic saved_hi1, saved_hi2, saved_hi3;
  logic [1:0] saved_p3_mode, saved_gap2, saved_gap3;
  logic [2:0] saved_vl1, saved_vl2, saved_vl3;
  logic [63:0] saved_scalar;
  logic [4:0] saved_watch_r;
  wire [1:0] family = cycle == 0 ? raw_family : saved_family;
  wire [1:0] p3_mode = cycle == 0 ? raw_p3_mode : saved_p3_mode;
  wire [2:0] vl1_raw = cycle == 0 ? raw_vl1 : saved_vl1;
  wire [2:0] vl2_raw = cycle == 0 ? raw_vl2 : saved_vl2;
  wire [2:0] vl3_raw = cycle == 0 ? raw_vl3 : saved_vl3;
  wire [1:0] gap2 = cycle == 0 ? raw_gap2 : saved_gap2;
  wire [1:0] gap3 = cycle == 0 ? raw_gap3 : saved_gap3;
  wire hi1 = cycle == 0 ? raw_hi1 : saved_hi1;
  wire hi2 = cycle == 0 ? raw_hi2 : saved_hi2;
  wire hi3 = cycle == 0 ? raw_hi3 : saved_hi3;
  wire [63:0] scalar_val = cycle == 0 ? raw_scalar : saved_scalar;
  wire [4:0] watch_r = cycle == 0 ? raw_watch_r : saved_watch_r;
  always @(posedge clk) begin
    if (cycle == 0) begin
      saved_family <= raw_family;
      saved_p3_mode <= raw_p3_mode;
      saved_vl1 <= raw_vl1;
      saved_vl2 <= raw_vl2;
      saved_vl3 <= raw_vl3;
      saved_gap2 <= raw_gap2;
      saved_gap3 <= raw_gap3;
      saved_hi1 <= raw_hi1;
      saved_hi2 <= raw_hi2;
      saved_hi3 <= raw_hi3;
      saved_scalar <= raw_scalar;
      saved_watch_r <= raw_watch_r;
    end else begin
      assume ($stable(
          {
            family,
            p3_mode,
            vl1_raw,
            vl2_raw,
            vl3_raw,
            gap2,
            gap3,
            hi1,
            hi2,
            hi3,
            scalar_val,
            watch_r
          }
      ));
    end
  end

  wire rst = cycle == 0;
  wire carry = family == 2'd1;
  wire cross_sha = family == 2'd2;
  wire gh_direct = family == 2'd3;
  wire [8:0] vt = {4'b0, carry ? 2'd3 : 2'd2, 3'd0};  // m1, e32 or e64

  // Legal lengths: e32 m1 uses vl in {4, 8}; carry m1 uses vl in 1..4.
  wire [15:0] vl1 = carry ? {13'd0, vl1_raw} : (vl1_raw[0] ? 16'd8 : 16'd4);
  wire [15:0] vl2 = carry ? {13'd0, vl2_raw} : (vl2_raw[0] ? 16'd8 : 16'd4);
  wire [15:0] vl3 = carry ? {13'd0, vl3_raw} : (vl3_raw[0] ? 16'd8 : 16'd4);

  // family == 0 (e32 AES/GHASH):
  //   P1: hi1 ? vghsh.vv v8, v16, v20 : vaesem.vv v8, v16
  //   P2: vaeskf1.vi v8, v20, 1         (non-destructive WAW on v8)
  //   P3: p3_mode==0: vaesem.vv  v8, v24       (destructive RAW on v8 via vd/p2)
  //       p3_mode==1: vaesem.vv  v12, v8       (RAW on v8 via vs2/p0)
  //       p3_mode==2: vghsh.vv   v12, v24, v8  (RAW on v8 via vs1/p1)
  // family == 1 (carry, Zvbc):
  //   P1: vclmul[h].vv v8, v16, v20     (producer on v8)
  //   P2: vclmul[h].vv v8, v20, v24     (non-destructive WAW on v8)
  //   P3: p3_mode==0: vclmul[h].vv v12, v8, v24  (RAW on v8 via vs2/p0)
  //       p3_mode==1: vclmul[h].vv v12, v24, v8  (RAW on v8 via vs1/p1)
  //       p3_mode==2: vclmul[h].vx v8, v8, x24   (RAW on v8 via vs2/p0, scalar b, WAW v8)
  // family == 2 (e32 cross-op 256b dual SHA-256 <-> 256b AES/GHASH):
  //   hi1 == 0: P1=vsha2cl v8, v16, v20 -> P2=vaeskf1 v8, v24, 1 ->
  //             P3: 0=vsha2cl v12,v8,v24 | 1=vaesem v12,v8 | 2=vghsh v12,v24,v8
  //   hi1 == 1: P1=(hi2 ? vghsh v8,v16,v20 : vaesem v8,v16) -> P2=vaeskf1 v8, v24, 1 ->
  //             P3: 0=vsha2cl v12,v8,v24 | 1=vsha2ch v12,v24,v8 | 2=vsha2cl v8,v16,v24
  // family == 3 (direct e32 256b dual GHASH/GMUL -> AES/SHA-256 at S>=4):
  //   P1: hi1 ? vgmul.vv v8, v16 : vghsh.vv v8, v16, v20
  //   P2: p3_mode==0: vaesem.vv v8, v24            (AES RAW on vd/p2)
  //       p3_mode==1: vaesem.vv v12, v8            (AES RAW on vs2/p0)
  //       p3_mode==2: hi2 ? vsha2ch.vv v12, v24, v8 : vsha2cl.vv v12, v8, v24 (p1/p0)
  //   P3: vaesem.vv v16, v24 (independent follower to confirm clean drain)
  wire [31:0] insn1 = carry ? {5'b00110, hi1, 1'b1, 5'd16, 5'd20, 3'd2, 5'd8, 7'h57} :
      gh_direct ? (hi1 ? {6'h28, 1'b1, 5'd16, 5'd17, 3'd2, 5'd8, 7'h77} :
                         {6'h2c, 1'b1, 5'd16, 5'd20, 3'd2, 5'd8, 7'h77}) :
      cross_sha ? (hi1 ? (hi2 ? {6'h2c, 1'b1, 5'd16, 5'd20, 3'd2, 5'd8, 7'h77} :
                                {6'h28, 1'b1, 5'd16, 5'd2,  3'd2, 5'd8, 7'h77}) :
                         {6'h2f, 1'b1, 5'd16, 5'd20, 3'd2, 5'd8, 7'h77}) :
      (hi1 ? {6'h2c, 1'b1, 5'd16, 5'd20, 3'd2, 5'd8, 7'h77} :
             {6'h28, 1'b1, 5'd16, 5'd2,  3'd2, 5'd8, 7'h77});
  wire [31:0] insn2 = carry ? {5'b00110, hi2, 1'b1, 5'd20, 5'd24, 3'd2, 5'd8, 7'h57} :
      gh_direct ? (
          p3_mode == 2'd0 ? {6'h28, 1'b1, 5'd24, 5'd2,  3'd2, 5'd8,  7'h77} :
          p3_mode == 2'd1 ? {6'h28, 1'b1, 5'd8,  5'd2,  3'd2, 5'd12, 7'h77} :
                            (hi2 ? {6'h2e, 1'b1, 5'd24, 5'd8,  3'd2, 5'd12, 7'h77} :
                                   {6'h2f, 1'b1, 5'd8,  5'd24, 3'd2, 5'd12, 7'h77})
      ) :
      cross_sha ? {6'h22, 1'b1, 5'd24, 5'd1, 3'd2, 5'd8, 7'h77} :
                  {6'h22, 1'b1, 5'd20, 5'd1, 3'd2, 5'd8, 7'h77};
  wire [31:0] insn3 = carry ? (
      p3_mode == 2'd0 ? {5'b00110, hi3, 1'b1, 5'd8,  5'd24, 3'd2, 5'd12, 7'h57} :
      p3_mode == 2'd1 ? {5'b00110, hi3, 1'b1, 5'd24, 5'd8,  3'd2, 5'd12, 7'h57} :
                        {5'b00110, hi3, 1'b1, 5'd8,  5'd24, 3'd6, 5'd8,  7'h57}
  ) : gh_direct ? {6'h28, 1'b1, 5'd24, 5'd2, 3'd2, 5'd16, 7'h77} : cross_sha ? (
      hi1 ? (
          p3_mode == 2'd0 ? {6'h2f, 1'b1, 5'd8,  5'd24, 3'd2, 5'd12, 7'h77} :
          p3_mode == 2'd1 ? {6'h2e, 1'b1, 5'd24, 5'd8,  3'd2, 5'd12, 7'h77} :
                            {6'h2f, 1'b1, 5'd16, 5'd24, 3'd2, 5'd8,  7'h77}
      ) : (
          p3_mode == 2'd0 ? {6'h2f, 1'b1, 5'd8,  5'd24, 3'd2, 5'd12, 7'h77} :
          p3_mode == 2'd1 ? {6'h28, 1'b1, 5'd8,  5'd2,  3'd2, 5'd12, 7'h77} :
                            {6'h2c, 1'b1, 5'd24, 5'd8,  3'd2, 5'd12, 7'h77}
      )
  ) : (
      p3_mode == 2'd0 ? {6'h28, 1'b1, 5'd24, 5'd2,  3'd2, 5'd8,  7'h77} :
      p3_mode == 2'd1 ? {6'h28, 1'b1, 5'd8,  5'd2,  3'd2, 5'd12, 7'h77} :
                        {6'h2c, 1'b1, 5'd24, 5'd8,  3'd2, 5'd12, 7'h77}
  );

  wire [5:0] commit1_cyc = 6'd5;
  wire [5:0] commit2_cyc = 6'd6 + {4'd0, gap2};
  wire [5:0] commit3_cyc = 6'd7 + {4'd0, gap2} + {4'd0, gap3};
  wire alloc_v = cycle == 6'd1 || cycle == 6'd2 || cycle == 6'd3;
  wire [31:0] alloc_insn = cycle == 6'd1 ? insn1 : cycle == 6'd2 ? insn2 : insn3;
  wire retire = cycle == commit1_cyc || cycle == commit2_cyc || cycle == commit3_cyc;
  wire [4:0] commit_tag = cycle == commit1_cyc ? 5'd1 : cycle == commit2_cyc ? 5'd2 : 5'd3;
  wire [15:0] commit_vl = cycle == commit1_cyc ? vl1 : cycle == commit2_cyc ? vl2 : vl3;

  vec_unit #(
      .VLEN(VLEN)
  ) viq (
      .i_clk(clk),
      .i_rst(rst),
      .i_fatal_stop('0),
      .i_alloc(alloc_v),
      .i_alloc_tag(cycle[4:0]),
      .i_alloc_is_varith(1'b1),
      .i_alloc_fault('0),
      .i_alloc_is_vtox('0),
      .i_alloc_is_vmem('0),
      .i_alloc_is_vload('0),
      .i_alloc_is_vcfg('0),
      .i_alloc_vtype(vt),
      .i_alloc_vmt_idx('0),
      .i_alloc_insn(alloc_insn),
      .i_alloc_2('0),
      .i_alloc_tag_2('0),
      .i_commit_valid(retire),
      .i_commit_tag(commit_tag),
      .i_commit_exception('0),
      .i_commit_value(scalar_val),
      .i_vcfg_commit_valid('0),
      .i_vl(commit_vl),
      .i_vtype(vt),
      .i_vstart('0),
      .i_vxrm('0),
      .i_frm('0),
      .i_alloc_is_vfscalar('0),
      .i_fp_read_data('0),
      .i_head_tag(cycle < commit1_cyc ? 5'd1 : cycle < commit2_cyc ? 5'd2 : 5'd3),
      .i_rob_empty(1'b1),
      .i_head_safe('0),
      .i_flush_all('0),
      .i_flush_spec('0),
      .i_flush_en('0),
      .i_flush_tag('0),
      .i_csr_wb_pending('0),
      .i_sq_committed_empty('0),
      .i_int_take_armed('0),
      .i_rf_read_data('0),
      .i_translate('0),
      .i_eff_priv_u('0),
      .i_sum('0),
      .i_mxr('0),
      .i_pm_mode(riscv_pkg::pm_mode_t'(0)),
      .i_tlb_invalidate('0),
      .i_walk_req_ready('0),
      .i_walk_resp_valid('0),
      .i_walk_resp('0),
      .i_lc_req_ready('0),
      .i_lc_resp_valid('0),
      .i_lc_resp_id('0),
      .i_lc_resp_data('0),
      .i_lc_resp_error('0),
      .i_unc_port_ready('0),
      .i_unc_resp_valid('0),
      .i_unc_resp_data('0),
      .i_unc_resp_error('0),
      .i_grant(1'b1)
  );

  logic [1:0] issued;
  logic [3:0][4:0] addr;
  logic [3:0][VLEN-1:0] pipe, rd;
  logic [VLEN-1:0] watch_phys, watch_arch;
  logic we, idle;
  logic [VLEN-1:0] data;
  logic [Bytes-1:0] be;
  logic [4:0] wa;

  vec_crypto_exec #(
      .VLEN(VLEN),
      .VRF_REG_DATA(1)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(viq.pop_crypto_exec),
      .i_insn(viq.e_insn),
      .i_sew(viq.e_vtype[4:3]),
      .i_vstart(viq.e_vstart),
      .i_vl(viq.e_vl),
      .i_scalar(viq.e_scalar),
      .o_idle(idle),
      .o_raddr(addr),
      .i_rdata(rd),
      .o_we(we),
      .o_waddr(wa),
      .o_wbe(be),
      .o_wdata(data)
  );

  // Per-op decode of the instruction currently reading in dut (m1, single reg per operand).
  wire [31:0] cur_insn = issued == 2'd1 ? insn1 : issued == 2'd2 ? insn2 : insn3;
  wire [15:0] cur_vl = issued == 2'd1 ? vl1 : issued == 2'd2 ? vl2 : vl3;
  wire [4:0] src_a = cur_insn[24:20];
  wire [4:0] src_b = cur_insn[19:15];
  wire [4:0] dest = cur_insn[11:7];
  wire cur_vx = carry && (cur_insn[14:12] == 3'd6);
  wire cur_hi = cur_insn[26];
  wire cur_gmul = !carry && (cur_insn[31:26] == 6'h28) && (cur_insn[19:15] == 5'd17);
  wire cur_gh = !carry && ((cur_insn[31:26] == 6'h2c) || cur_gmul);
  wire cur_kf1 = !carry && (cur_insn[31:26] == 6'h22);
  wire cur_sha_cl = !carry && (cur_insn[31:26] == 6'h2f);
  wire cur_sha_ch = !carry && (cur_insn[31:26] == 6'h2e);
  wire cur_sha = cur_sha_cl || cur_sha_ch;
  wire cur_aes = !carry && !cur_gh && !cur_sha;
  wire cur_dual = !carry;
  wire [2:0] cur_op = carry ? (cur_hi ? 3'd4 : 3'd3) :
      cur_sha_ch ? 3'd6 : cur_sha_cl ? 3'd5 : cur_gh ? 3'd2 : cur_kf1 ? 3'd1 : 3'd0;
  wire read = dut.read_fire;
  wire [3:0] ir_d = carry ? {
    (dut.idx_q + 16'd3) < cur_vl,
    (dut.idx_q + 16'd2) < cur_vl,
    (dut.idx_q + 16'd1) < cur_vl,
    1'b1
  } : {{2{(dut.idx_q + 16'd4) < cur_vl}}, 2'b11};
  wire [8:0] bitpos = 9'd0;

  logic [255:0] gh, aes, digest, cl_vec, cl1;
  logic [7:0] token;
  logic [7:0][3:0] token_ir;
  logic [2:0] vx_pipe, gmul_pipe;
  logic [5:0] issue1_cyc, issue2_cyc;
  logic [2:0] op_pipe[8];
  logic [4:0] tag[8];
  logic [8:0] pos[8];
  logic [255:0] result[4], sa[3], sb[3], sd[3];

  // The symbolic AES product is available to a dependent read at age two.
  // Advance a separate copy to age four for the ordered shadow update.
  logic [255:0] aes_at3, aes_at4;
  always @(posedge clk) begin
    aes_at3 <= 256'(aes);
    aes_at4 <= aes_at3;
  end
  wire [255:0] value = (op_pipe[3] >= 3'd5) ? digest :
      (op_pipe[3] >= 3'd3) ? cl1 : (op_pipe[3] == 3'd2) ? gh : aes_at4;
  wire [255:0] group_mask = {
    {64{token_ir[3][3]}}, {64{token_ir[3][2]}}, {64{token_ir[3][1]}}, {64{token_ir[3][0]}}
  };
  wire [VLEN-1:0] shadow_mask = VLEN'(group_mask);
  wire [VLEN-1:0] shadow_data = VLEN'(value);
  // Forward same-cycle token[3] architectural updates so S=4 consumers read the new value.
  wire [VLEN-1:0] committed = (token[3] && tag[3] == watch_r) ?
      ((watch_arch & ~shadow_mask) | (shadow_data & shadow_mask)) : watch_arch;

  // Overlay both younger AES writes in program order. Each half can
  // have a different producer when the second writer has a shorter vl.
  logic [255:0] watch_arch_cur;
  always_comb begin
    watch_arch_cur = committed;
    for (int h = 0; h < 2; h++) begin
      if (token[2] && op_pipe[2] <= 1 && tag[2] == watch_r && token_ir[2][2*h])
        watch_arch_cur[128*h+:128] = aes_at3[128*h+:128];
      if (token[1] && op_pipe[1] <= 1 && tag[1] == watch_r && token_ir[1][2*h])
        watch_arch_cur[128*h+:128] = aes[128*h+:128];
    end
  end

  wire [255:0] a = watch_arch_cur;
  wire [255:0] b = (carry && cur_vx) ? {scalar_val, scalar_val, scalar_val, scalar_val} :
      watch_arch_cur;
  wire [255:0] d = watch_arch_cur;

  wire w_a_lo_d = (watch_r == src_a);
  wire w_b_lo_d = cur_vx || (watch_r == src_b);
  wire w_d_lo_d = (watch_r == dest);
  logic [2:0] w_a_lo, w_b_lo, w_d_lo;

  gold_vec_aes_group aes_ref (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(read),
      .i_op(cur_kf1 ? vec_pkg::VA_KF1 : vec_pkg::VA_EM),
      .i_rnd(cur_kf1 ? 4'd1 : 4'd2),
      .i_state(d[127:0]),
      .i_key(a[127:0]),
      .o_valid(),
      .o_result(aes[127:0])
  );
  gold_vec_aes_group aes_ref_hi (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(read),
      .i_op(cur_kf1 ? vec_pkg::VA_KF1 : vec_pkg::VA_EM),
      .i_rnd(cur_kf1 ? 4'd1 : 4'd2),
      .i_state(d[255:128]),
      .i_key(a[255:128]),
      .o_valid(),
      .o_result(aes[255:128])
  );
  gold_vec_ghash_group #(
      .REG_INPUT(1'b0)
  ) gh_ref (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(read),
      .i_gmul(cur_gmul),
      .i_vd(d[127:0]),
      .i_vs2(a[127:0]),
      .i_vs1(b[127:0]),
      .o_valid(),
      .o_result(gh[127:0])
  );
  gold_vec_ghash_group #(
      .REG_INPUT(1'b0)
  ) gh_ref_hi (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(read),
      .i_gmul(cur_gmul),
      .i_vd(d[255:128]),
      .i_vs2(a[255:128]),
      .i_vs1(b[255:128]),
      .o_valid(),
      .o_result(gh[255:128])
  );
  vec_sha2_group #(
      .REG_INPUT(1'b0)
  ) sha_ref (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(read && cur_sha),
      .i_op(cur_sha_ch ? vec_pkg::VS_CH : vec_pkg::VS_CL),
      .i_sew64(1'b0),
      .i_vd(d),
      .i_vs2(a),
      .i_vs1(b),
      .o_valid(),
      .o_result(digest)
  );
  gold_vec_clmul_lane cl_ref (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(read),
      .i_high(cur_hi),
      .i_a(a[63:0]),
      .i_b(b[63:0]),
      .o_valid(),
      .o_result(cl_vec[63:0]),
      .o_product()
  );
  gold_vec_clmul_lane cl_ref1 (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(read && ir_d[1]),
      .i_high(cur_hi),
      .i_a(a[127:64]),
      .i_b(b[127:64]),
      .o_valid(),
      .o_result(cl_vec[127:64]),
      .o_product()
  );
  gold_vec_clmul_lane cl_ref2 (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(read),
      .i_high(cur_hi),
      .i_a(a[191:128]),
      .i_b(b[191:128]),
      .o_valid(),
      .o_result(cl_vec[191:128]),
      .o_product()
  );
  gold_vec_clmul_lane cl_ref3 (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(read && ir_d[3]),
      .i_high(cur_hi),
      .i_a(a[255:192]),
      .i_b(b[255:192]),
      .o_valid(),
      .o_result(cl_vec[255:192]),
      .o_product()
  );

  if (1'b1) begin : g_products
    wire is_em1 = op_pipe[1] == 3'd0;
    wire is_kf1 = op_pipe[1] == 3'd1;
    wire is_aes1 = is_em1 || is_kf1;
    wire is_gh1 = op_pipe[1] == 3'd2;
    wire is_cl1 = (op_pipe[1] == 3'd3) || (op_pipe[1] == 3'd4);
    wire is_gh2 = op_pipe[2] == 3'd2;
    wire is_cl2 = (op_pipe[2] == 3'd3) || (op_pipe[2] == 3'd4);
    wire is_sha2 = op_pipe[2] >= 3'd5;
    wire match_aes = dut.u_aes.i_valid && dut.g_aes_hi.u_aes_hi.i_valid &&
        dut.u_aes.i_op == (is_kf1 ? vec_pkg::VA_KF1 : vec_pkg::VA_EM) &&
        dut.u_aes.i_rnd == (is_kf1 ? 4'd1 : 4'd2) &&
        dut.g_aes_hi.u_aes_hi.i_op == dut.u_aes.i_op &&
        dut.g_aes_hi.u_aes_hi.i_rnd == dut.u_aes.i_rnd &&
        (!w_a_lo[1] || dut.u_aes.i_key == sa[1][127:0]) &&
        (is_kf1 || !w_d_lo[1] || dut.u_aes.i_state == sd[1][127:0]) &&
        (!token_ir[1][2] ||
         ((!w_a_lo[1] || dut.g_aes_hi.u_aes_hi.i_key == sa[1][255:128]) &&
          (is_kf1 || !w_d_lo[1] || dut.g_aes_hi.u_aes_hi.i_state == sd[1][255:128])));
    wire match_gh = dut.u_ghash.i_valid && dut.g_ghash_hi.u_ghash_hi.i_valid &&
        dut.u_ghash.i_gmul == gmul_pipe[1] && !dut.u_ghash.i_carry &&
        dut.g_ghash_hi.u_ghash_hi.i_gmul == gmul_pipe[1] && !dut.g_ghash_hi.u_ghash_hi.i_carry &&
        (!w_d_lo[1] || dut.u_ghash.i_vd == sd[1][127:0]) &&
        (!w_a_lo[1] || dut.u_ghash.i_vs2 == sa[1][127:0]) &&
        (gmul_pipe[1] || !w_b_lo[1] || dut.u_ghash.i_vs1 == sb[1][127:0]) &&
        (!token_ir[1][2] ||
         ((!w_d_lo[1] || dut.g_ghash_hi.u_ghash_hi.i_vd == sd[1][255:128]) &&
          (!w_a_lo[1] || dut.g_ghash_hi.u_ghash_hi.i_vs2 == sa[1][255:128]) &&
          (gmul_pipe[1] || !w_b_lo[1] || dut.g_ghash_hi.u_ghash_hi.i_vs1 == sb[1][255:128])));
    wire match_cl = dut.u_ghash.i_carry && dut.g_ghash_hi.u_ghash_hi.i_carry &&
        !dut.u_ghash.i_valid && !dut.g_ghash_hi.u_ghash_hi.i_valid &&
        dut.u_ghash.i_high == (op_pipe[1] == 3'd4) &&
        dut.g_ghash_hi.u_ghash_hi.i_high == (op_pipe[1] == 3'd4) &&
        dut.u_ghash.i_c1_en == token_ir[1][1] &&
        dut.g_ghash_hi.u_ghash_hi.i_c1_en == token_ir[1][3] &&
        (!w_a_lo[1] || dut.u_ghash.i_a == sa[1][63:0]) &&
        (!w_b_lo[1] || dut.u_ghash.i_b == sb[1][63:0]) &&
        (!token_ir[1][1] ||
         ((!w_a_lo[1] || dut.u_ghash.i_a1 == sa[1][127:64]) &&
          (!w_b_lo[1] || dut.u_ghash.i_b1 == sb[1][127:64]))) &&
        (!token_ir[1][2] ||
         ((!w_a_lo[1] || dut.g_ghash_hi.u_ghash_hi.i_a == sa[1][191:128]) &&
          (!w_b_lo[1] || dut.g_ghash_hi.u_ghash_hi.i_b == sb[1][191:128]))) &&
        (!token_ir[1][3] ||
         ((!w_a_lo[1] || dut.g_ghash_hi.u_ghash_hi.i_a1 == sa[1][255:192]) &&
          (!w_b_lo[1] || dut.g_ghash_hi.u_ghash_hi.i_b1 == sb[1][255:192])));
    wire match_sha = dut.u_sha.i_valid && !dut.u_sha.i_sew64 &&
        dut.u_sha.i_op == ((op_pipe[1] == 3'd6) ? vec_pkg::VS_CH : vec_pkg::VS_CL) &&
        (!w_d_lo[1] || dut.u_sha.i_vd[127:0] == sd[1][127:0]) &&
        (!w_a_lo[1] || dut.u_sha.i_vs2[127:0] == sa[1][127:0]) &&
        (!w_b_lo[1] || dut.u_sha.i_vs1[127:0] == sb[1][127:0]) &&
        (!token_ir[1][2] ||
         ((!w_d_lo[1] || dut.u_sha.i_vd[255:128] == sd[1][255:128]) &&
          (!w_a_lo[1] || dut.u_sha.i_vs2[255:128] == sa[1][255:128]) &&
          (!w_b_lo[1] || dut.u_sha.i_vs1[255:128] == sb[1][255:128])));
    logic [3:0] aligned;
    logic [2:0] al_op[4];
    logic [255:0] gr_delay[3];
    logic [255:0] ar_delay[3], sr_delay[3];
    logic [255:0] cr_delay[4];
    always @(posedge clk) begin
      aligned  <= rst ? 4'd0 : {aligned[2:0], token[2]};
      al_op[0] <= op_pipe[2];
      for (int i = 1; i < 4; i++) al_op[i] <= al_op[i-1];
      if (!rst) begin
        assert (!viq.pop_grp && !viq.pop_int_exec && !viq.pop_fp_exec && !viq.pop_mx_exec &&
            !viq.fp_candidate);
        assert (!viq.vmu_cmd_valid && !viq.vmem_desc_valid_q && !viq.xw_en);
        assert (viq.is_vmem_q == '0);
      end
      if (!rst && token[1]) begin
        if (is_aes1)
          assert (match_aes);
          else assert (!dut.u_aes.i_valid && !dut.g_aes_hi.u_aes_hi.i_valid);
        if (is_gh1)
          assert (match_gh);
          else assert (!dut.u_ghash.i_valid && !dut.g_ghash_hi.u_ghash_hi.i_valid);
        if (is_cl1)
          assert (match_cl);
          else assert (!dut.u_ghash.i_carry && !dut.g_ghash_hi.u_ghash_hi.i_carry);
        if (op_pipe[1] >= 3'd5)
          assert (match_sha);
          else assert (!dut.u_sha.i_valid);
      end
      if (!rst && token[2]) begin
        assert (is_cl2 ? dut.u_ghash.c_valid_q[0] : is_sha2 ? dut.u_sha.s1_valid :
                is_gh2 ? dut.u_ghash.g_valid_q[0] : dut.u_aes.s1_valid);
        assert ($onehot(
            {
              dut.u_aes.s1_valid,
              dut.u_ghash.g_valid_q[0],
              dut.u_ghash.c_valid_q[0],
              dut.u_sha.s1_valid
            }
        ));
      end
      ar_delay[0] <= raw_aes;
      gr_delay[0] <= raw_gh;
      sr_delay[0] <= raw_sha;
      cr_delay[0] <= raw_cl;
      for (int i = 1; i < 3; i++) begin
        ar_delay[i] <= ar_delay[i-1];
        gr_delay[i] <= gr_delay[i-1];
        sr_delay[i] <= sr_delay[i-1];
      end
      for (int i = 1; i < 4; i++) cr_delay[i] <= cr_delay[i-1];
    end
    (* keep *) wire [63:0] zero64 = 64'd0;
    (* keep *) wire [255:0] ar = aligned[0] && (al_op[0] <= 3'd1) ? ar_delay[1] : other_aes;
    (* keep *) wire [255:0] gr = aligned[2] && (al_op[2] == 3'd2) ? gr_delay[1] : other_gh;
    (* keep *) wire [255:0] sr = aligned[2] && (al_op[2] >= 3'd5) ? sr_delay[1] : other_sha;
    (* keep *)
    wire [255:0] cr = aligned[2] && (al_op[2] == 3'd3 || al_op[2] == 3'd4) ? cr_delay[2] : other_cl;
  end

  function automatic logic [VLEN-1:0] write_bytes(input logic [VLEN-1:0] old_data,
                                                  input logic [VLEN-1:0] new_data,
                                                  input logic [Bytes-1:0] strobes);
    for (int j = 0; j < Bytes; j++)
    write_bytes[8*j+:8] = strobes[j] ? new_data[8*j+:8] : old_data[8*j+:8];
  endfunction

  wire [Bytes-1:0] enable = {
    {8{token_ir[7][3]}}, {8{token_ir[7][2]}}, {8{token_ir[7][1]}}, {8{token_ir[7][0]}}
  };
  wire [VLEN-1:0] expected = VLEN'(result[3]);

  always @(posedge clk) begin
    assume (p3_mode <= 2'd2);
    assume (!carry || (vl1_raw >= 3'd1 && vl1_raw <= 3'd4 &&
                       vl2_raw >= 3'd1 && vl2_raw <= 3'd4 &&
                       vl3_raw >= 3'd1 && vl3_raw <= 3'd4));
    assume (gap2 <= 2'd2 && gap3 <= 2'd3);
    assume (!gh_direct || (gap3 == 2'd0 && vl3_raw == vl2_raw && !hi3));

    if (cycle < 6'd35) cycle <= cycle + 6'd1;
    for (int p = 0; p < 3; p++) pipe[p] <= (addr[p] == watch_r) ? watch_phys : raw_free_rd[p];
    pipe[3] <= raw_free_rd[0];
    for (int p = 0; p < 4; p++) rd[p] <= pipe[p];

    cl1   <= cl_vec;
    sa[0] <= a;
    sb[0] <= b;
    sd[0] <= d;
    for (int i = 1; i < 3; i++) begin
      sa[i] <= sa[i-1];
      sb[i] <= sb[i-1];
      sd[i] <= sd[i-1];
    end
    result[0] <= value;
    for (int i = 1; i < 4; i++) result[i] <= result[i-1];
    op_pipe[0] <= cur_op;
    tag[0] <= dest;
    pos[0] <= bitpos;
    for (int i = 1; i < 8; i++) begin
      op_pipe[i] <= op_pipe[i-1];
      tag[i] <= tag[i-1];
      pos[i] <= pos[i-1];
    end

    if (rst) begin
      watch_phys <= raw_watch_seed;
      watch_arch <= raw_watch_seed;
      w_a_lo <= '0;
      w_b_lo <= '0;
      w_d_lo <= '0;
      token <= '0;
      token_ir <= '0;
      vx_pipe <= '0;
      gmul_pipe <= '0;
      issue1_cyc <= '0;
      issue2_cyc <= '0;
      issued <= '0;
    end else begin
      w_a_lo <= {w_a_lo[1:0], w_a_lo_d};
      w_b_lo <= {w_b_lo[1:0], w_b_lo_d};
      w_d_lo <= {w_d_lo[1:0], w_d_lo_d};
      token <= {token[6:0], read};
      token_ir <= {token_ir[6:0], {4{read}} & ir_d};
      vx_pipe <= {vx_pipe[1:0], cur_vx};
      gmul_pipe <= {gmul_pipe[1:0], cur_gmul};

      if (token[3] && tag[3] == watch_r) begin
        for (int l = 0; l < VLEN / 64; l++)
        if (shadow_mask[64*l]) watch_arch[64*l+:64] <= shadow_data[64*l+:64];
      end
      if (we && wa == watch_r) watch_phys <= write_bytes(watch_phys, data, be);

      if (viq.pop_crypto_exec) begin
        assert (dut.accept && issued < 2'd3);
        assert (viq.e_insn == (issued == 2'd0 ? insn1 : issued == 2'd1 ? insn2 : insn3));
        assert (viq.e_vl == (issued == 2'd0 ? vl1 : issued == 2'd1 ? vl2 : vl3));
        assert (viq.e_vtype == vt);
        if (issued == 2'd0) issue1_cyc <= cycle;
        else if (issued == 2'd1) begin
          issue2_cyc <= cycle;
          if (gh_direct) assert (cycle - issue1_cyc >= 6'd4);
          assert (cycle - issue1_cyc >= 6'd2);
        end else begin
          assert (cycle - issue2_cyc >= 6'd2);
        end
        issued <= issued + 2'd1;
      end

      assert (dut.valid_q[0] == token[2]);
      if (token[2]) assert (dut.active_q[0] == token_ir[2]);
      if (token[1]) begin
        if (carry) begin
          for (int k = 0; k < 4; k++) begin
            if (token_ir[1][k]) begin
              if (w_a_lo[1]) assert (dut.sha_input[0][64*k+:64] == sa[1][64*k+:64]);
              if (!vx_pipe[1] && w_b_lo[1]) assert (dut.sha_input[1][64*k+:64] == sb[1][64*k+:64]);
            end
          end
        end else if (op_pipe[1] >= 3'd5) begin
          if (w_a_lo[1]) assert (dut.sha_input[0][127:0] == sa[1][127:0]);
          if (w_b_lo[1]) assert (dut.sha_input[1][127:0] == sb[1][127:0]);
          if (w_d_lo[1]) assert (dut.sha_input[2][127:0] == sd[1][127:0]);
          if (token_ir[1][2]) begin
            if (w_a_lo[1]) assert (dut.sha_input[0][255:128] == sa[1][255:128]);
            if (w_b_lo[1]) assert (dut.sha_input[1][255:128] == sb[1][255:128]);
            if (w_d_lo[1]) assert (dut.sha_input[2][255:128] == sd[1][255:128]);
          end
        end else begin
          if (w_a_lo[1]) assert (dut.sha_input[0][127:0] == sa[1][127:0]);
          if (op_pipe[1] != 3'd1 && w_d_lo[1]) assert (dut.sha_input[2][127:0] == sd[1][127:0]);
          if (op_pipe[1] == 3'd2 && !gmul_pipe[1] && w_b_lo[1])
            assert (dut.sha_input[1][127:0] == sb[1][127:0]);
          if (token_ir[1][2]) begin
            if (w_a_lo[1]) assert (dut.sha_input[0][255:128] == sa[1][255:128]);
            if (op_pipe[1] != 3'd1 && w_d_lo[1])
              assert (dut.sha_input[2][255:128] == sd[1][255:128]);
            if (op_pipe[1] == 3'd2 && !gmul_pipe[1] && w_b_lo[1])
              assert (dut.sha_input[1][255:128] == sb[1][255:128]);
          end
        end
      end

      if (dut.launch)
        for (int p = 0; p < 3; p++)
        for (int w = 0; w < 4; w++) assert ($onehot(dut.select_q[p][w]));
      assert (we == token[7]);
      if (we) begin
        assert (wa == tag[7] && be == enable);
        for (int j = 0; j < Bytes; j++) if (be[j]) assert (data[8*j+:8] == expected[8*j+:8]);
      end

      if (cycle == 6'd33) begin
        assert (issued == 2'd3 && idle && watch_phys == watch_arch);
      end

      c_two_ages :
      cover (!carry && issued == 3 && dut.launch && dut.aes_now_q[1][0] == 2'b01 &&
             dut.bypass_q[1][0][4] && dut.bypass_hi_q[1][0][4] &&
             dut.select_q[0][0][7] && dut.select_q[0][2][5]);
      // Witness multi-hit youngest-wins bypass on e32 dual-AES/GHASH WAW+RAW,
      // 4-lane carry S=4 partial-vl mixed RAW, and S=4 VIQ handoff from dual
      // GHASH/GMUL to dual AES/SHA-256 (both direct and 3-op split lo/hi).
      cover (family == 2'd0 && !hi1 && p3_mode == 2'd0 && issued == 2'd3 && dut.launch &&
             dut.bypass_q[1][2] == 5'b10100);
      cover (family == 2'd0 && !hi1 && vl1 == 16'd8 && vl2 == 16'd4 && vl3 == 16'd8 &&
             p3_mode == 2'd1 && issued == 2'd3 && dut.launch &&
             dut.bypass_q[1][0] == 5'b10100 && dut.bypass_hi_q[1][0] == 5'b00100);
      cover (family == 2'd0 && hi1 && vl1 == 16'd8 && vl2 == 16'd4 && vl3 == 16'd8 &&
             p3_mode == 2'd2 && issued == 2'd3 && dut.launch &&
             dut.bypass_q[1][1] == 5'b10100 && dut.bypass_hi_q[1][1] == 5'b00100);
      cover (family == 2'd0 && hi1 && vl1 == 16'd8 && vl2 == 16'd4 && vl3 == 16'd8 &&
             p3_mode == 2'd1 && issued == 2'd3 && dut.launch &&
             dut.bypass_q[1][0] == 5'b10100 && dut.bypass_hi_q[1][0] == 5'b00100);
      cover (carry && p3_mode == 2'd0 && issued == 2'd3 && dut.launch &&
             dut.bypass_q[1][0] == 5'b10100);
      cover (carry && vl1 == 16'd4 && vl2 == 16'd1 && vl3 == 16'd4 && issued == 2'd3 &&
             dut.launch && dut.bypass_q[1][0] == 5'b10100 &&
             dut.bypass_l1_q[1][0] == 5'b00100 && dut.bypass_hi_q[1][0] == 5'b00100 &&
             dut.bypass_l3_q[1][0] == 5'b00100);
      cover (carry && vl1 == 16'd4 && vl2 == 16'd2 && vl3 == 16'd4 && issued == 2'd3 &&
             dut.launch && dut.bypass_q[1][0] == 5'b10100 &&
             dut.bypass_l1_q[1][0] == 5'b10100 && dut.bypass_hi_q[1][0] == 5'b00100 &&
             dut.bypass_l3_q[1][0] == 5'b00100);
      cover (carry && vl1 == 16'd4 && vl2 == 16'd3 && vl3 == 16'd4 && issued == 2'd3 &&
             dut.launch && dut.bypass_q[1][0] == 5'b10100 &&
             dut.bypass_l1_q[1][0] == 5'b10100 && dut.bypass_hi_q[1][0] == 5'b10100 &&
             dut.bypass_l3_q[1][0] == 5'b00100);
      cover (cross_sha && !hi1 && vl1 == 16'd8 && vl2 == 16'd4 && vl3 == 16'd8 &&
             p3_mode == 2'd0 && issued == 2'd3 && dut.launch &&
             dut.bypass_q[1][0] == 5'b10100 && dut.bypass_hi_q[1][0] == 5'b00100);
      cover (cross_sha && !hi1 && vl1 == 16'd8 && vl2 == 16'd4 && vl3 == 16'd8 &&
             p3_mode == 2'd1 && issued == 2'd3 && dut.launch &&
             dut.bypass_q[1][0] == 5'b10100 && dut.bypass_hi_q[1][0] == 5'b00100);
      cover (cross_sha && !hi1 && vl1 == 16'd8 && vl2 == 16'd4 && vl3 == 16'd8 &&
             p3_mode == 2'd2 && issued == 2'd3 && dut.launch &&
             dut.bypass_q[1][1] == 5'b10100 && dut.bypass_hi_q[1][1] == 5'b00100);
      cover (cross_sha && hi1 && !hi2 && vl1 == 16'd8 && vl2 == 16'd8 && vl3 == 16'd8 &&
             p3_mode == 2'd0 && issued == 2'd3 && dut.launch &&
             dut.bypass_q[1][0] == 5'b10100 && dut.bypass_hi_q[1][0] == 5'b10100);
      cover (cross_sha && hi1 && hi2 && vl1 == 16'd8 && vl2 == 16'd4 && vl3 == 16'd8 &&
             p3_mode == 2'd0 && issued == 2'd3 && dut.launch &&
             dut.bypass_q[1][0] == 5'b10100 && dut.bypass_hi_q[1][0] == 5'b00100);
      // Direct S=4 handoffs from dual GHASH/GMUL to dual AES and SHA-256.
      cover (gh_direct && !hi1 && p3_mode == 2'd1 && vl1 == 16'd8 && vl2 == 16'd8 &&
             issued >= 2'd2 && dut.launch && (issue2_cyc - issue1_cyc == 6'd4) &&
             dut.bypass_q[1][0] == 5'b10000 && dut.bypass_hi_q[1][0] == 5'b10000);
      cover (gh_direct && hi1 && p3_mode == 2'd1 && vl1 == 16'd8 && vl2 == 16'd8 &&
             issued >= 2'd2 && dut.launch && (issue2_cyc - issue1_cyc == 6'd4) &&
             dut.bypass_q[1][0] == 5'b10000 && dut.bypass_hi_q[1][0] == 5'b10000);
      cover (gh_direct && !hi1 && p3_mode == 2'd2 && !hi2 && vl1 == 16'd8 && vl2 == 16'd8 &&
             issued >= 2'd2 && dut.launch && (issue2_cyc - issue1_cyc == 6'd4) &&
             dut.bypass_q[1][0] == 5'b10000 && dut.bypass_hi_q[1][0] == 5'b10000);
      cover (gh_direct && !hi1 && p3_mode == 2'd2 && hi2 && vl1 == 16'd4 && vl2 == 16'd8 &&
             issued >= 2'd2 && dut.launch && (issue2_cyc - issue1_cyc == 6'd4) &&
             dut.bypass_q[1][1] == 5'b10000 && dut.bypass_hi_q[1][1] == 5'b00000);
      cover (gh_direct && !hi1 && p3_mode == 2'd0 && vl1 == 16'd8 && vl2 == 16'd8 &&
             issued >= 2'd2 && dut.launch && (issue2_cyc - issue1_cyc == 6'd4) &&
             dut.bypass_q[1][2] == 5'b10000 && dut.bypass_hi_q[1][2] == 5'b10000);
    end
  end
endmodule
