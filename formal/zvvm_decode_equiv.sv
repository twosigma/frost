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

// Combinational decode predicate and legality proof for Zvvm 0.9.0.
// Proves riscv_pkg::{vector_matrix_ok, vector_tile_ok, matrix_head_illegal,
// vector_matrix_illegal, vector_tile_illegal} against independent reference
// oracles across VLEN 128, 256, and 512, and verifies instr_decoder,
// instr_operand_classifier and vec_arith_legality across the tile,
// integer and BF16 switch configurations.
module zvvm_decode_equiv #(
    parameter logic [2:0] EXPECT_PATHS = 3'b111,
    parameter bit         EXPECT_STATE = 1'b1
) (
    input logic [31:0] i_insn,
    input logic        i_int_en,
    input logic        i_bf16_en,
    input logic        i_tile_en,
    input logic [ 8:0] i_vtype,
    input logic [15:0] i_vl,
    input logic        i_start_nonzero,
    input logic [ 1:0] i_altfmt,
    input logic        i_cbo_inval_flush
);
  import riscv_pkg::*;

  // -------------------------------------------------------------------------
  // Independent reference oracles
  // -------------------------------------------------------------------------
  function automatic logic ref_matrix_ok(input logic [31:0] insn, input logic int_en,
                                         input logic bf16_en);
    logic is_opv, vm, is_vw, is_vq, is_v8w, is_bf16;
    is_opv = (insn[6:0] == 7'b1010111);
    vm = insn[25];
    is_vw = (insn[31:26] == 6'b111001) && (insn[14:12] == 3'b000);
    is_vq = (insn[31:26] == 6'b111010) && (insn[14:12] == 3'b000);
    is_v8w = (insn[31:26] == 6'b111011) && (insn[14:12] == 3'b000);
    is_bf16 = (insn[31:26] == 6'b010101) && (insn[14:12] == 3'b001);
    ref_matrix_ok = is_opv && vm &&
        ((int_en && (is_vw || is_vq || is_v8w)) || (bf16_en && is_bf16));
  endfunction

  function automatic logic ref_tile_ok(input logic [31:0] insn, input logic tile_en);
    logic is_load_fp, is_store_fp, is_width7, is_mew1, is_mop_hi0;
    is_load_fp = (insn[6:0] == 7'b0000111);
    is_store_fp = (insn[6:0] == 7'b0100111);
    is_width7 = (insn[14:12] == 3'b111);
    is_mew1 = insn[28];
    is_mop_hi0 = !insn[27];
    ref_tile_ok = tile_en && (is_load_fp || is_store_fp) && is_width7 && is_mew1 && is_mop_hi0;
  endfunction

  // Build explicit 32-bit VRF register-set masks to verify max(ec, p0) overlap.
  function automatic logic [31:0] reg_group_mask(input logic [4:0] base, input int unsigned count);
    logic [31:0] m;
    m = 32'b0;
    for (int unsigned i = 0; i < 32; i++) begin
      if ((i >= int'(base)) && (i < int'(base) + count)) m[i] = 1'b1;
    end
    reg_group_mask = m;
  endfunction

  function automatic logic ref_matrix_illegal(input logic [8:0] vt, input logic [31:0] insn,
                                              input int unsigned vlen, input logic start_nonzero);
    int unsigned c_regs, ab_regs;
    logic [4:0] vd, vs1, vs2;
    logic [31:0] c_mask, a_mask, b_mask;
    logic aligned_ok, overlap;
    if (vlen != 128 && vlen != 256 && vlen != 512) begin
      ref_matrix_illegal = 1'b1;
    end else if (vt[8] || (vt[5:3] != 3'd2) || vt[2] || start_nonzero) begin
      ref_matrix_illegal = 1'b1;
    end else begin
      c_regs = vlen / 32;
      ab_regs = 1 << vt[1:0];
      vd = insn[11:7];
      vs1 = insn[19:15];
      vs2 = insn[24:20];
      aligned_ok = ((int'(vd) % c_regs) == 0) && ((int'(vs1) % ab_regs) == 0) &&
          ((int'(vs2) % ab_regs) == 0) && ((int'(vd) + c_regs) <= 32) &&
          ((int'(vs1) + ab_regs) <= 32) && ((int'(vs2) + ab_regs) <= 32);
      c_mask = reg_group_mask(vd, c_regs);
      a_mask = reg_group_mask(vs1, ab_regs);
      b_mask = reg_group_mask(vs2, ab_regs);
      overlap = (|(c_mask & a_mask)) || (|(c_mask & b_mask));
      ref_matrix_illegal = !aligned_ok || overlap;
    end
  endfunction

  function automatic logic ref_head_illegal(input logic [31:0] insn, input logic [2:0] vl_low,
                                            input logic [1:0] lmul_low, input logic start_nonzero,
                                            input logic [1:0] altfmt);
    int unsigned lmul;
    logic is_bf16;
    lmul = 1 << lmul_low;
    is_bf16 = (insn[14:12] == 3'b001);
    ref_head_illegal = start_nonzero || ((int'(vl_low) % lmul) != 0) ||
        (is_bf16 && (altfmt != 2'b11));
  endfunction

  function automatic logic ref_tile_illegal(input logic [8:0] vt, input logic [31:0] insn,
                                            input int unsigned vlen, input logic [15:0] vl);
    int unsigned lam, lmul, group_elems;
    logic [2:0] vsew, vlmul, ov, lam_code;
    logic [4:0] vd;
    logic is_load, vm;
    vsew  = vt[5:3];
    vlmul = vt[2:0];
    if ((vlen != 128 && vlen != 256 && vlen != 512) || vt[8] || (vsew > 3'd3) || vlmul[2]) begin
      ref_tile_illegal = 1'b1;
    end else begin
      lam = (vsew == 3'd0) ? 4 : (vsew == 3'd1) ? 2 : 1;
      lam_code = (vsew == 3'd0) ? 3'd3 : (vsew == 3'd1) ? 3'd2 : 3'd1;
      lmul = 1 << vlmul[1:0];
      group_elems = lam * lmul;
      ov = insn[31:29];
      vd = insn[11:7];
      is_load = (insn[6:0] == 7'h07);
      vm = insn[25];
      ref_tile_illegal = ((ov != 3'd0) && (ov != lam_code)) ||
          ((int'(vl) % group_elems) != 0) ||
          ((int'(vd) % lmul) != 0) ||
          (is_load && !vm && (vd == 5'd0));
    end
  endfunction

  // -------------------------------------------------------------------------
  // Decoder, classifier, and arithmetic legality instances
  // -------------------------------------------------------------------------
  localparam logic [2:0] Paths = zvvm_datapaths(1'b1, 256);
  instr_op_e dec_vec_op, dec_novec_op, dec_128_op, dec_512_op;
  logic dec_128_illegal, dec_512_illegal;

  instr_decoder #(
      .VECTOR(1'b1),
      .VLEN  (128)
  ) u_dec_128 (
      .i_instr          (instr_t'(i_insn)),
      .i_cbo_inval_flush(i_cbo_inval_flush),
      .o_instr_op       (dec_128_op),
      .o_illegal        (dec_128_illegal)
  );
  instr_decoder #(
      .VECTOR(1'b1),
      .VLEN  (512)
  ) u_dec_512 (
      .i_instr          (instr_t'(i_insn)),
      .i_cbo_inval_flush(i_cbo_inval_flush),
      .o_instr_op       (dec_512_op),
      .o_illegal        (dec_512_illegal)
  );
  logic dec_vec_illegal, dec_novec_illegal;
  instr_decoder #(
      .VECTOR(1'b1)
  ) u_dec_vec (
      .i_instr          (instr_t'(i_insn)),
      .i_cbo_inval_flush(i_cbo_inval_flush),
      .o_instr_op       (dec_vec_op),
      .o_illegal        (dec_vec_illegal)
  );
  instr_decoder #(
      .VECTOR(1'b0)
  ) u_dec_novec (
      .i_instr          (instr_t'(i_insn)),
      .i_cbo_inval_flush(i_cbo_inval_flush),
      .o_instr_op       (dec_novec_op),
      .o_illegal        (dec_novec_illegal)
  );

  logic cls_has_int_dest, cls_has_fp_dest, cls_uses_int_rs1, cls_uses_int_rs2;
  logic cls_uses_fp_rs1, cls_uses_fp_rs2, cls_uses_fp_rs3, cls_has_fp_flags;
  logic [2:0] cls_rs_type;
  instr_operand_classifier #(
      .VECTOR(1'b1)
  ) u_cls_vec (
      .i_instr            (instr_t'(i_insn)),
      .i_inject_nop       (1'b0),
      .i_illegal          (dec_vec_illegal),
      .i_fetch_fault      (1'b0),
      .o_has_int_dest     (cls_has_int_dest),
      .o_has_fp_dest      (cls_has_fp_dest),
      .o_uses_int_rs1     (cls_uses_int_rs1),
      .o_uses_int_rs2     (cls_uses_int_rs2),
      .o_uses_fp_rs1      (cls_uses_fp_rs1),
      .o_uses_fp_rs2      (cls_uses_fp_rs2),
      .o_uses_fp_rs3      (cls_uses_fp_rs3),
      .o_rs_type          (cls_rs_type),
      .o_is_int_store     (),
      .o_is_branch_or_jump(),
      .o_is_fence         (),
      .o_is_fence_i       (),
      .o_is_sfence_vma    (),
      .o_is_csr_imm       (),
      .o_has_fp_flags     (cls_has_fp_flags),
      .o_needs_lq         (),
      .o_needs_sq         ()
  );

  logic leg_v128_illegal, leg_v256_illegal, leg_v512_illegal;
  vec_arith_legality #(
      .VLEN(128)
  ) u_leg_v128 (
      .i_vtype  (i_vtype),
      .i_insn   (i_insn),
      .i_vl     (i_vl),
      .i_vstart ({15'b0, i_start_nonzero}),
      .o_illegal(leg_v128_illegal)
  );
  vec_arith_legality #(
      .VLEN(256)
  ) u_leg_v256 (
      .i_vtype  (i_vtype),
      .i_insn   (i_insn),
      .i_vl     (i_vl),
      .i_vstart ({15'b0, i_start_nonzero}),
      .o_illegal(leg_v256_illegal)
  );
  vec_arith_legality #(
      .VLEN(512)
  ) u_leg_v512 (
      .i_vtype  (i_vtype),
      .i_insn   (i_insn),
      .i_vl     (i_vl),
      .i_vstart ({15'b0, i_start_nonzero}),
      .o_illegal(leg_v512_illegal)
  );

  logic [31:0] masked_insn;
  assign masked_insn = {i_insn[31:26], 1'b0, i_insn[24:0]};

  always_comb begin
    // Decode predicates match exact Zvvm 0.9.0 encodings.
    assert (vector_matrix_ok(
        i_insn, i_int_en, i_bf16_en
    ) == ref_matrix_ok(
        i_insn, i_int_en, i_bf16_en
    ));
    assert (vector_tile_ok(i_insn, i_tile_en) == ref_tile_ok(i_insn, i_tile_en));

    // Masked matrix compute (vm = 0) is always rejected.
    assert (!vector_matrix_ok(masked_insn, 1'b1, 1'b1));
    // Disabled gates reject every encoding.
    assert (!vector_matrix_ok(i_insn, 1'b0, 1'b0));
    assert (!vector_tile_ok(i_insn, 1'b0));

    assert (ZvvmLanded == 3'b111);
    assert (Paths == EXPECT_PATHS);
    assert (zvvm_datapaths(1'b1, 128) == EXPECT_PATHS);
    assert (zvvm_state_enabled(1'b1, 128) == EXPECT_STATE);
    assert (zvvm_state_enabled(1'b1, 256) == EXPECT_STATE);
    assert (zvvm_datapaths(1'b1, 512) == EXPECT_PATHS);
    assert (zvvm_state_enabled(1'b1, 512) == EXPECT_STATE);
    assert (!zvvm_state_enabled(1'b0, 256));
    assert (dec_128_op == dec_vec_op && dec_128_illegal == dec_vec_illegal);
    assert (dec_512_op == dec_vec_op && dec_512_illegal == dec_vec_illegal);
    if (vector_matrix_ok(i_insn, Paths[1], Paths[2])) begin
      assert (!dec_vec_illegal);
      assert (dec_vec_op == VARITH_M);
      assert (dec_novec_illegal);
      assert (cls_rs_type == RS_NONE);
      assert (!cls_has_int_dest && !cls_has_fp_dest);
      assert (!cls_uses_int_rs1 && !cls_uses_int_rs2);
      assert (!cls_uses_fp_rs1 && !cls_uses_fp_rs2 && !cls_uses_fp_rs3);
      assert (cls_has_fp_flags == (i_insn[14:12] == 3'b001));
      assert (leg_v128_illegal == vector_matrix_illegal(i_vtype, i_insn, 128, 1'b0));
      assert (leg_v256_illegal == vector_matrix_illegal(i_vtype, i_insn, 256, 1'b0));
      assert (leg_v512_illegal == vector_matrix_illegal(i_vtype, i_insn, 512, 1'b0));
    end else if (vector_matrix_ok(i_insn, 1'b1, 1'b1)) begin
      assert (dec_vec_illegal);
      assert (dec_novec_illegal);
    end
    // VECTOR=0 always traps tile words regardless of Paths[0].
    if (vector_tile_ok(i_insn, 1'b1)) begin
      assert (dec_novec_illegal);
    end
    if (!Paths[0]) begin
      if (vector_tile_ok(i_insn, 1'b1)) begin
        assert (dec_vec_illegal);
      end
    end else begin
      // With TILE=1 and VECTOR=1, exact tile words decode to VLOAD/VSTORE.
      if (vector_tile_ok(i_insn, 1'b1)) begin
        assert (!dec_vec_illegal);
        assert (dec_vec_op == (i_insn[5] ? VSTORE : VLOAD));
      end
      // Every non-tile mew=1 vector-memory word (bit 27 == 1 or width != 111)
      // remains illegal.
      if (is_vector_mem(
              i_insn[6:0], i_insn[14:12]
          ) && i_insn[28] && !vector_tile_ok(
              i_insn, 1'b1
          )) begin
        assert (dec_vec_illegal);
        assert (dec_novec_illegal);
      end
    end

    // Matrix dispatch legality matches register-set overlap oracle across VLEN 128/256/512.
    assert (vector_matrix_illegal(
        i_vtype, i_insn, 128, i_start_nonzero
    ) == ref_matrix_illegal(
        i_vtype, i_insn, 128, i_start_nonzero
    ));
    assert (vector_matrix_illegal(
        i_vtype, i_insn, 256, i_start_nonzero
    ) == ref_matrix_illegal(
        i_vtype, i_insn, 256, i_start_nonzero
    ));
    assert (vector_matrix_illegal(
        i_vtype, i_insn, 512, i_start_nonzero
    ) == ref_matrix_illegal(
        i_vtype, i_insn, 512, i_start_nonzero
    ));

    // Fractional LMUL (vlmul[2] == 1) is always rejected for matrix and tile ops.
    if (i_vtype[2]) begin
      assert (vector_matrix_illegal(i_vtype, i_insn, 128, 1'b0));
      assert (vector_matrix_illegal(i_vtype, i_insn, 256, 1'b0));
      assert (vector_tile_illegal(i_vtype, i_insn, 128, i_vl));
      assert (vector_tile_illegal(i_vtype, i_insn, 256, i_vl));
      assert (vector_matrix_illegal(i_vtype, i_insn, 512, 1'b0));
      assert (vector_tile_illegal(i_vtype, i_insn, 512, i_vl));
    end

    // Matrix head check matches specification oracle; VL = 0 is divisible by all LMUL.
    assert (matrix_head_illegal(
        i_insn, i_vl[2:0], i_vtype[1:0], i_start_nonzero, i_altfmt
    ) == ref_head_illegal(
        i_insn, i_vl[2:0], i_vtype[1:0], i_start_nonzero, i_altfmt
    ));
    if (!i_start_nonzero && (i_vl == 16'd0) && (i_insn[14:12] == 3'b000)) begin
      assert (!matrix_head_illegal(i_insn, i_vl[2:0], i_vtype[1:0], 1'b0, i_altfmt));
    end

    // Tile legality matches specification oracle across VLEN 128/256/512.
    assert (vector_tile_illegal(
        i_vtype, i_insn, 128, i_vl
    ) == ref_tile_illegal(
        i_vtype, i_insn, 128, i_vl
    ));
    assert (vector_tile_illegal(
        i_vtype, i_insn, 256, i_vl
    ) == ref_tile_illegal(
        i_vtype, i_insn, 256, i_vl
    ));
    assert (vector_tile_illegal(
        i_vtype, i_insn, 512, i_vl
    ) == ref_tile_illegal(
        i_vtype, i_insn, 512, i_vl
    ));

    // Reachability covers across key architectural corner cases.
    cover (vector_matrix_ok(
        i_insn, 1'b1, 1'b0
    ) && !vector_matrix_illegal(
        i_vtype, i_insn, 256, i_start_nonzero
    ) && !matrix_head_illegal(
        i_insn, i_vl[2:0], i_vtype[1:0], i_start_nonzero, i_altfmt
    ));
    cover (vector_matrix_ok(
        i_insn, 1'b0, 1'b1
    ) && !vector_matrix_illegal(
        i_vtype, i_insn, 256, i_start_nonzero
    ) && !matrix_head_illegal(
        i_insn, i_vl[2:0], i_vtype[1:0], i_start_nonzero, i_altfmt
    ));
    // C-overlap rejection at VL = 0 with LMUL > EMUL_C (VLEN=128, ec=2, p0=3, vd=4, vs1=0).
    cover ((i_vl == 16'd0) && !i_vtype[8] && (i_vtype[5:3] == 3'd2) && (i_vtype[2:0] == 3'd3) &&
           (i_insn[11:7] == 5'd4) && (i_insn[19:15] == 5'd0) && (i_insn[24:20] == 5'd8) &&
           vector_matrix_illegal(
        i_vtype, i_insn, 128, 1'b0
    ));
    // C-overlap rejection at VL = 0 with EMUL_C > LMUL (VLEN=256, ec=3, p0=0, vd=8, vs2=10).
    cover ((i_vl == 16'd0) && !i_vtype[8] && (i_vtype[5:3] == 3'd2) && (i_vtype[2:0] == 3'd0) &&
           (i_insn[11:7] == 5'd8) && (i_insn[19:15] == 5'd0) && (i_insn[24:20] == 5'd10) &&
           vector_matrix_illegal(
        i_vtype, i_insn, 256, 1'b0
    ));
    // Masked tile store from v0 is legal; masked tile load to v0 is illegal.
    cover (vector_tile_ok(
        i_insn, 1'b1
    ) && (i_insn[6:0] == 7'h27) && !i_insn[25] && (i_insn[11:7] == 5'd0) && !vector_tile_illegal(
        i_vtype, i_insn, 256, i_vl
    ));
    cover (vector_tile_ok(
        i_insn, 1'b1
    ) && (i_insn[6:0] == 7'h07) && !i_insn[25] && (i_insn[11:7] == 5'd0) && vector_tile_illegal(
        i_vtype, i_insn, 256, i_vl
    ));
    // vm = 0 matrix word rejected.
    cover ((i_insn[6:0] == 7'h57) && !i_insn[25] && (i_insn[31:26] == 6'h39) &&
           (i_insn[14:12] == 3'b000) && !vector_matrix_ok(
        i_insn, 1'b1, 1'b1
    ));
    // Tile decode acceptance when TILE=1 (all 4 forms) and reserved mew=1 traps.
    if (Paths[0]) begin
      cover (!dec_vec_illegal && (dec_vec_op == VLOAD) && vector_tile_ok(
          i_insn, 1'b1
      ) && !i_insn[26]);
      cover (!dec_vec_illegal && (dec_vec_op == VSTORE) && vector_tile_ok(
          i_insn, 1'b1
      ) && !i_insn[26]);
      cover (!dec_vec_illegal && (dec_vec_op == VLOAD) && vector_tile_ok(
          i_insn, 1'b1
      ) && i_insn[26]);
      cover (!dec_vec_illegal && (dec_vec_op == VSTORE) && vector_tile_ok(
          i_insn, 1'b1
      ) && i_insn[26]);
      cover (is_vector_mem(
          i_insn[6:0], i_insn[14:12]
      ) && i_insn[28] && i_insn[27] && dec_vec_illegal);
      cover (is_vector_mem(
          i_insn[6:0], i_insn[14:12]
      ) && i_insn[28] && !i_insn[27] && (i_insn[14:12] != 3'b111) && dec_vec_illegal);
    end
    // Enabled integer matrix decode and dispatch legality reachability.
    if (Paths[1]) begin
      cover (!dec_vec_illegal && (dec_vec_op == VARITH_M) && (i_insn[31:26] == 6'b111001) &&
             !leg_v256_illegal);
      cover (!dec_vec_illegal && (dec_vec_op == VARITH_M) && (i_insn[31:26] == 6'b111010) &&
             !leg_v256_illegal);
      cover (!dec_vec_illegal && (dec_vec_op == VARITH_M) && (i_insn[31:26] == 6'b111011) &&
             !leg_v128_illegal);
      // The largest int4 tile consumes all registers. Reach both aligned
      // destinations and a forbidden overlap in the upper eight of C.
      cover (!dec_512_illegal && (dec_512_op == VARITH_M) && (i_insn[31:26] == 6'b111011) &&
             !leg_v512_illegal && i_vtype[2:0] == 3'd3 && i_insn[11:7] == 5'd0 &&
             i_insn[19:15] == 5'd16 && i_insn[24:20] == 5'd24 && i_vl == 16'd128);
      cover (!dec_512_illegal && (dec_512_op == VARITH_M) && (i_insn[31:26] == 6'b111011) &&
             !leg_v512_illegal && i_vtype[2:0] == 3'd3 && i_insn[11:7] == 5'd16 &&
             i_insn[19:15] == 5'd0 && i_insn[24:20] == 5'd8 && i_vl == 16'd128);
      cover (!dec_512_illegal && (dec_512_op == VARITH_M) && (i_insn[31:26] == 6'b111011) &&
             leg_v512_illegal && i_vtype == 9'h10 && i_insn[11:7] == 5'd0 &&
             i_insn[19:15] == 5'd15 && i_insn[24:20] == 5'd16 && i_vl == 16'd0);
      if (!Paths[2]) cover (vector_matrix_ok(i_insn, 1'b0, 1'b1) && dec_vec_illegal);
      if (!Paths[0]) cover (vector_tile_ok(i_insn, 1'b1) && dec_vec_illegal);
    end
    // Enabled BF16 matrix decode, fp_flags classification, and altfmt head-trap reachability.
    if (Paths[2]) begin
      cover (!dec_vec_illegal && (dec_vec_op == VARITH_M) && (i_insn[31:26] == 6'b010101) &&
             (i_insn[14:12] == 3'b001) && cls_has_fp_flags && !leg_v256_illegal &&
             !matrix_head_illegal(
          i_insn, i_vl[2:0], i_vtype[1:0], 1'b0, 2'b11
      ));
      cover (!dec_vec_illegal && (dec_vec_op == VARITH_M) && (i_insn[31:26] == 6'b010101) &&
             (i_insn[14:12] == 3'b001) && cls_has_fp_flags && !leg_v128_illegal &&
             matrix_head_illegal(
          i_insn, i_vl[2:0], i_vtype[1:0], 1'b0, i_altfmt
      ) && (i_altfmt != 2'b11));
      if (!Paths[1]) cover (vector_matrix_ok(i_insn, 1'b1, 1'b0) && dec_vec_illegal);
      if (!Paths[0]) cover (vector_tile_ok(i_insn, 1'b1) && dec_vec_illegal);
    end
  end
endmodule

// Sequential end-to-end proof for Zvvm vtype state (state only and default):
// connects vec_cfg_unit -> vcfg_commit_t -> csr_file + vec_vtype_tracker and
// checks architectural vtype readback, lambda encoding, altfmt export, bit-8
// and reserved-bit vill clearing, save/restore round-trip, and tracker
// 9-bit invariance.
module zvvm_state_equiv #(
    parameter int unsigned VLEN = 256,
    parameter logic [2:0] EXPECT_PATHS = 3'b111
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_commit_vcfg,
    input riscv_pkg::instr_op_e i_op,
    input logic [63:0] i_avl,
    input logic [63:0] i_vtype,
    input logic [11:0] i_imm,
    input logic [4:0] i_rs1_field,
    input logic i_rd_x0,
    input logic i_restore_prev_vtype,
    input logic i_csr_read_enable,
    input logic [11:0] i_csr_address,
    input logic i_trk_alloc
);
  import riscv_pkg::*;

  logic past_valid = 1'b0;
  logic initial_state;
  initial_state u_init (.o_initial(initial_state));

  // Optionally feed back the previously read architectural vtype to prove
  // lossless vsetvl save/restore round-trip.
  logic [63:0] csr_rdata_comb;
  logic [63:0] saved_vtype_q;
  logic [63:0] eff_vtype;
  assign eff_vtype = i_restore_prev_vtype ? saved_vtype_q : i_vtype;

  // vec_cfg_unit under test.
  logic cfg_vill, cfg_written, cfg_bs, cfg_altfmt_a, cfg_altfmt_b, cfg_rs1_x0;
  logic [7:0] cfg_vtype;
  logic [15:0] cfg_vlmax, cfg_vl;

  vec_cfg_unit #(
      .VLEN(VLEN)
  ) u_cfg (
      .i_op       (i_op),
      .i_avl      (i_avl),
      .i_vtype    (eff_vtype),
      .i_imm      (i_imm),
      .i_rs1_field(i_rs1_field),
      .o_vill     (cfg_vill),
      .o_vtype    (cfg_vtype),
      .o_written  (cfg_written),
      .o_bs       (cfg_bs),
      .o_altfmt_a (cfg_altfmt_a),
      .o_altfmt_b (cfg_altfmt_b),
      .o_rs1_x0   (cfg_rs1_x0),
      .o_vlmax    (cfg_vlmax),
      .o_vl       (cfg_vl)
  );

  vcfg_commit_t commit_pkt;
  always_comb begin
    commit_pkt = '0;
    commit_pkt.valid = i_commit_vcfg && ((i_op == VSETVLI) || (i_op == VSETIVLI) ||
                                         (i_op == VSETVL));
    commit_pkt.vill = cfg_vill;
    commit_pkt.vtype = cfg_vtype;
    commit_pkt.written = cfg_written;
    commit_pkt.bs = cfg_bs;
    commit_pkt.altfmt_a = cfg_altfmt_a;
    commit_pkt.altfmt_b = cfg_altfmt_b;
    commit_pkt.keep = cfg_rs1_x0 && i_rd_x0;
    commit_pkt.vlmax = cfg_vlmax;
    commit_pkt.vl = cfg_vl;
  end

  logic [15:0] csr_vl, csr_vstart;
  logic [8:0] csr_vtype;
  logic [1:0] csr_altfmt;

  csr_file #(
      .PERF_COUNTERS(0),
      .VECTOR       (1'b1),
      .VLEN         (VLEN)
  ) u_csr (
      .i_clk                       (i_clk),
      .i_rst                       (i_rst),
      .i_csr_read_enable           (i_csr_read_enable),
      .i_csr_address               (i_csr_address),
      .i_csr_op                    (3'b000),
      .i_csr_write_data            (64'd0),
      .i_csr_write_enable          (1'b0),
      .o_csr_read_data             (),
      .o_csr_read_data_comb        (csr_rdata_comb),
      .i_instruction_retired_count (2'd0),
      .o_hpm_perf_event_select     (),
      .i_interrupts                ('0),
      .i_mtime                     (64'd0),
      .i_seip_line                 (1'b0),
      .o_m_iselect                 (),
      .o_s_iselect                 (),
      .o_m_select_onehot           (),
      .o_s_select_onehot           (),
      .o_m_ireg_we                 (),
      .o_s_ireg_we                 (),
      .o_m_topei_claim             (),
      .o_s_topei_claim             (),
      .o_ireg_keep                 (),
      .o_ireg_set                  (),
      .o_stateen_blocked           (),
      .o_mireg_illegal             (),
      .o_sireg_illegal             (),
      .o_stopei_illegal            (),
      .i_trap_taken                (1'b0),
      .i_trap_to_s                 (1'b0),
      .i_trap_pc                   (64'd0),
      .i_trap_cause                (64'd0),
      .i_trap_value                (64'd0),
      .i_trap_save_m               (1'b0),
      .i_trap_save_s               (1'b0),
      .i_trap_enter_d              (1'b0),
      .i_mret_taken                (1'b0),
      .i_sret_taken                (1'b0),
      .i_trap_to_d                 (1'b0),
      .i_trap_dbg_cause            (3'd0),
      .i_dret_taken                (1'b0),
      .i_dbg_data                  (64'd0),
      .o_dbg_data_we               (),
      .o_dbg_data_wdata            (),
      .o_mstatus                   (),
      .o_mie                       (),
      .o_mtvec                     (),
      .o_mtvec_traps_misaligned    (),
      .o_mepc                      (),
      .o_stvec                     (),
      .o_sepc                      (),
      .o_mstatus_mie_direct        (),
      .o_sstatus_sie_direct        (),
      .o_medeleg                   (),
      .o_mideleg_s                 (),
      .o_s_pending                 (),
      .o_lcof_pending              (),
      .o_mideleg_lcof              (),
      .o_priv                      (),
      .o_mcounteren                (),
      .o_scounteren                (),
      .o_counter_blocked           (),
      .o_stimecmp_blocked          (),
      .o_sret_illegal              (),
      .o_sfence_illegal            (),
      .o_wfi_illegal               (),
      .o_priv_is_u                 (),
      .o_csr_translation_flush_req (),
      .o_csr_tlb_flush_all_req     (),
      .o_translation_active        (),
      .o_queue_translation_active  (),
      .o_mmu_sum                   (),
      .o_mmu_mxr                   (),
      .o_mmu_eff_priv_u            (),
      .o_mmu_pm_mode               (),
      .o_mmu_asid                  (),
      .o_fetch_translation_active  (),
      .o_fetch_priv_u              (),
      .o_fetch_asid                (),
      .o_satp_root_ppn             (),
      .o_menvcfg_pbmte             (),
      .o_mstatus_fs_off            (),
      .o_mstatus_vs_off            (),
      .i_vcfg_commit               (commit_pkt),
      .i_varith_commit             (1'b0),
      .i_vtox_commit               (1'b0),
      .i_vec_vxsat_set             (1'b0),
      .o_vec_vxrm                  (),
      .i_vstore_commit             (1'b0),
      .i_vmem_fault_vstart_valid   (1'b0),
      .i_vmem_fault_vstart         (16'd0),
      .i_vmem_vs_dirty             (1'b0),
      .i_vl_trim_valid             (1'b0),
      .i_vl_trim                   (16'd0),
      .o_vec_vl                    (csr_vl),
      .o_vec_vtype                 (csr_vtype),
      .o_vec_altfmt                (csr_altfmt),
      .o_vec_vstart                (csr_vstart),
      .o_cbo_zero_illegal          (),
      .o_cbo_cf_illegal            (),
      .o_cbo_inval_illegal         (),
      .o_cbo_inval_flush           (),
      .o_wrs_nto_illegal           (),
      .o_debug_mode                (),
      .o_dcsr_step                 (),
      .o_dcsr_ebreak               (),
      .o_dpc                       (),
      .i_fp_flags                  ('0),
      .i_fp_flags_valid            (1'b0),
      .i_fp_dest_write             (1'b0),
      .i_fp_flags_wb_valid         (1'b0),
      .i_fp_flags_ma               ('0),
      .i_fp_flags_ma_valid         (1'b0),
      .o_frm                       (),
      .o_perf_counter_select       (),
      .o_perf_snapshot_capture     (),
      .o_perf_cache_previous_select(),
      .i_perf_counter_data         (64'd0),
      .i_perf_counter_csr_half     (32'd0),
      .i_perf_counter_count        (32'd0)
  );

  // vec_vtype_tracker remains unchanged at 9 bits when ZvvmState=1.
  logic trk_valid;
  logic [8:0] trk_vtype;
  vec_vtype_tracker #(
      .VLEN(VLEN)
  ) u_trk (
      .i_clk                (i_clk),
      .i_rst                (i_rst),
      .i_alloc              (i_trk_alloc),
      .i_alloc_op           (i_op),
      .i_alloc_imm          (i_imm),
      .i_ckpt_save          (1'b0),
      .i_ckpt_id            ('0),
      .i_restore            (1'b0),
      .i_restore_id         ('0),
      .i_flush_all          (1'b0),
      .i_vcfg_in_flight     (1'b0),
      .i_arch_vtype         (csr_vtype),
      .i_arch_vstart_nonzero(1'b0),
      .i_arch_reload        (1'b0),
      .o_vstart_nonzero     (),
      .o_vtype              (trk_vtype),
      .o_valid              (trk_valid)
  );

  // -------------------------------------------------------------------------
  // Independent architectural shadow vtype model
  // -------------------------------------------------------------------------
  function automatic logic ref_base_illegal(input logic [7:0] low8);
    logic [2:0] sew, lmul;
    sew = low8[5:3];
    lmul = low8[2:0];
    ref_base_illegal = sew[2] || (lmul == 3'b100) ||
        (lmul[2] && ((sew == 3'd3) ||
                     ((sew == 3'd2) && (lmul != 3'b111)) ||
                     ((sew == 3'd1) && (lmul == 3'b101))));
  endfunction

  function automatic logic [2:0] ref_lambda_code(input logic [2:0] sew);
    case (sew)
      3'd0:       ref_lambda_code = 3'd3;
      3'd1:       ref_lambda_code = 3'd2;
      3'd2, 3'd3: ref_lambda_code = 3'd1;
      default:    ref_lambda_code = 3'd0;
    endcase
  endfunction

  logic shadow_vill_q;
  logic [7:0] shadow_low_q;
  logic [2:0] shadow_fmt_q;  // {bs, altfmt_A, altfmt_B}
  logic [63:0] shadow_vtype;
  logic [1:0] shadow_altfmt;

  assign shadow_vtype = shadow_vill_q ? 64'h8000_0000_0000_0000 : {1'b0, ref_lambda_code(
      shadow_low_q[5:3]
  ), shadow_fmt_q, 49'b0, shadow_low_q};
  assign shadow_altfmt = shadow_vill_q ? 2'b00 : {shadow_fmt_q[0], shadow_fmt_q[1]};

  logic ref_req_vill;
  logic [63:0] ref_req_word;
  always_comb begin
    if (i_op == VSETVLI) ref_req_word = {53'b0, i_imm[10:0]};
    else if (i_op == VSETIVLI) ref_req_word = {54'b0, i_imm[9:0]};
    else ref_req_word = eff_vtype;

    if (i_op == VSETVL)
      ref_req_vill = ref_req_word[63] || (|ref_req_word[56:8]) || ref_base_illegal(
        ref_req_word[7:0]
      );
    else ref_req_vill = (|ref_req_word[63:8]) || ref_base_illegal(ref_req_word[7:0]);
  end

  always_ff @(posedge i_clk) begin
    past_valid <= 1'b1;
    if (i_rst) begin
      shadow_vill_q <= 1'b1;
      shadow_low_q  <= 8'd0;
      shadow_fmt_q  <= 3'd0;
      saved_vtype_q <= 64'h8000_0000_0000_0000;
    end else begin
      saved_vtype_q <= shadow_vtype;
      if (commit_pkt.valid) begin
        shadow_vill_q <= ref_req_vill;
        shadow_low_q  <= ref_req_vill ? 8'd0 : ref_req_word[7:0];
        if (ref_req_vill) shadow_fmt_q <= 3'd0;
        else if (i_op == VSETVL) shadow_fmt_q <= ref_req_word[59:57];
      end
    end
  end

  logic prev_trk_imm_q, prev_trk_reg_q;
  logic [8:0] prev_trk_imm_vt_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      prev_trk_imm_q    <= 1'b0;
      prev_trk_reg_q    <= 1'b0;
      prev_trk_imm_vt_q <= 9'b0;
    end else begin
      prev_trk_imm_q <= i_trk_alloc && ((i_op == VSETVLI) || (i_op == VSETIVLI));
      prev_trk_reg_q <= i_trk_alloc && (i_op == VSETVL);
      prev_trk_imm_vt_q <= {cfg_vill, cfg_vtype};
    end
  end

  always_comb begin
    if (!past_valid) assume (i_rst);

    assert (zvvm_state_enabled(1'b1, VLEN));
    assert (zvvm_datapaths(1'b1, VLEN) == EXPECT_PATHS);
    assert (ZvvmLanded == 3'b111);

    // vec_cfg_unit combinational checks.
    if ((i_op == VSETVLI) || (i_op == VSETIVLI) || (i_op == VSETVL)) begin
      assert (cfg_vill == ref_req_vill);
      assert (cfg_vtype == (ref_req_vill ? 8'd0 : ref_req_word[7:0]));
      assert (cfg_written == (!ref_req_vill && (i_op == VSETVL)));
      assert (cfg_bs == (cfg_written ? eff_vtype[59] : 1'b0));
      assert (cfg_altfmt_a == (cfg_written ? eff_vtype[58] : 1'b0));
      assert (cfg_altfmt_b == (cfg_written ? eff_vtype[57] : 1'b0));
    end

    // Architectural CSR state matches shadow model in every reachable state.
    if (!initial_state) begin
      assert (u_csr.gen_vector_csrs.vill_q == shadow_vill_q);
      assert (u_csr.gen_vector_csrs.vtype_low_q == shadow_low_q);
      assert (u_csr.gen_vector_csrs.gen_zvvm_vtype.vtype_bs_q == shadow_fmt_q[2]);
      assert (u_csr.gen_vector_csrs.gen_zvvm_vtype.vtype_altfmt_a_q == shadow_fmt_q[1]);
      assert (u_csr.gen_vector_csrs.gen_zvvm_vtype.vtype_altfmt_b_q == shadow_fmt_q[0]);
      assert (shadow_vill_q ? ((shadow_low_q == 8'd0) && (shadow_fmt_q == 3'd0)) :
              !ref_base_illegal(
          shadow_low_q
      ));
      assert (saved_vtype_q[63] || (saved_vtype_q[56:8] == 49'b0));
      assert (saved_vtype_q[63] ? (saved_vtype_q[62:0] == 63'b0) : !ref_base_illegal(
          saved_vtype_q[7:0]
      ));
      // Tracker stays strictly 9 bits: immediate forms install {vill, low8},
      // vsetvl clears valid.
      if (prev_trk_imm_q) begin
        assert (trk_valid);
        assert (trk_vtype == prev_trk_imm_vt_q);
      end
      if (prev_trk_reg_q) begin
        assert (!trk_valid);
      end

      assert (csr_vtype == {shadow_vill_q, shadow_low_q});
      assert (csr_altfmt == shadow_altfmt);
      assert (u_csr.gen_vector_csrs.vtype_value == shadow_vtype);
      if (i_csr_read_enable && (i_csr_address == CsrVtype)) begin
        assert (csr_rdata_comb == shadow_vtype);
      end
      // Save/restore round-trip: feeding back a non-vill architectural vtype
      // via vsetvl never sets vill and reproduces identical vtype fields.
      if (i_restore_prev_vtype && (i_op == VSETVL) && !saved_vtype_q[63]) begin
        assert (!cfg_vill);
        assert (cfg_written);
        assert ({cfg_bs, cfg_altfmt_a, cfg_altfmt_b} == saved_vtype_q[59:57]);
        assert (cfg_vtype == saved_vtype_q[7:0]);
      end
    end
  end

  always_ff @(posedge i_clk) begin
    if (past_valid && !i_rst) begin
      // Reachability covers:
      // 1. vsetvl sets all 3 format bits {bs, altfmt_A, altfmt_B} = 111.
      cover (!shadow_vill_q && (shadow_fmt_q == 3'b111) && (csr_altfmt == 2'b11));
      // 2. vsetvli changes SEW while preserving non-zero format bits and updating lambda.
      cover (commit_pkt.valid && (i_op == VSETVLI) && !cfg_vill &&
             (shadow_fmt_q == 3'b101) && (cfg_vtype[5:3] == 3'd0));
      // 3. Bit 8 on vsetvl triggers vill and clears non-zero format bits.
      cover (commit_pkt.valid && (i_op == VSETVL) && eff_vtype[8] &&
             (eff_vtype[63:9] == 55'b0) && cfg_vill && (shadow_fmt_q != 3'b0));
      // 4. Save/restore round-trip via CsrVtype readback.
      cover (commit_pkt.valid && i_restore_prev_vtype && (i_op == VSETVL) &&
             !saved_vtype_q[63] && (saved_vtype_q[59:57] == 3'b110));
      // 5. Tracker accepts immediate config and invalidates on vsetvl.
      cover (prev_trk_imm_q && trk_valid);
      cover (prev_trk_reg_q && !trk_valid);
    end
  end
endmodule
