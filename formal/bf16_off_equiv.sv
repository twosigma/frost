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

module bf16_off_equiv #(
    parameter int unsigned VLEN = 256,
    parameter bit REGISTERED = 1,
    // Pair the registers of both copies, for the induction tasks.
    parameter bit INDUCTION = 0
) (
    input logic i_clk,
    i_rst,
    offer,
    i_prepare,
    i_overlap,
    cbo,
    start,
    kill,
    fetch,
    input logic [31:0] i_insn,
    i_rw_mask,
    i_wr_mask,
    input logic [8:0] vtype,
    input logic [15:0] i_vl,
    i_vstart,
    input logic [63:0] i_scalar,
    b,
    c,
    input logic [2:0] i_frm,
    input logic [3:0][VLEN-1:0] i_rdata,
    input logic i_next_a,
    i_next_b,
    input logic [31:0] i_next_a_rw_mask,
    i_next_a_wr_mask,
    i_next_b_rw_mask,
    i_next_b_wr_mask
);
  import riscv_pkg::*;
  logic past_valid = 0;
  instr_op_e op, original_op;
  logic bad, original_bad, geometry_bad, original_geometry_bad;
  logic [1:0] i_sew;
  assign i_sew = vtype[4:3];
  instr_decoder #(
      .VECTOR(1)
  ) id (
      .i_instr(instr_t'(i_insn)),
      .i_cbo_inval_flush(cbo),
      .o_instr_op(op),
      .o_illegal(bad)
  );
  baseline_instr_decoder #(
      .VECTOR(1)
  ) old_id (
      .i_instr(instr_t'(i_insn)),
      .i_cbo_inval_flush(cbo),
      .o_instr_op(original_op),
      .o_illegal(original_bad)
  );
  vec_arith_legality geometry (
      .i_vtype(vtype),
      .i_insn(i_insn),
      .i_vl(i_vl),
      .i_vstart(i_vstart),
      .o_illegal(geometry_bad)
  );
  baseline_vec_arith_legality old_geometry (
      .i_vtype(vtype),
      .i_insn(i_insn),
      .i_vl(i_vl),
      .i_vstart(i_vstart),
      .o_illegal(original_geometry_bad)
  );

  wire new_vector = VectorZvfbfmin && ((i_insn & 32'hfc0ff07f) == 32'h48069057 ||
      (i_insn & 32'hfc0ff07f) == 32'h480e9057 ||
      (Zfbfmin && VectorZvfbfwma && (i_insn & 32'hfc00307f) == 32'hec001057));
  wire new_scalar = Zfbfmin && ((i_insn & 32'hfff0007f) == 32'h40600053 ||
      (i_insn & 32'hfff0007f) == 32'h44800053) && i_insn[14:12] != 5 && i_insn[14:12] != 6;
  // XPERM4 and XPERM8 are integer operations that the frozen decoder rejects.
  wire new_xperm = (i_insn & 32'hfe00707f) == 32'h28002033 ||
      (i_insn & 32'hfe00707f) == 32'h28004033;
  // Format H shares OP-FP space with reserved words and FCVT.BF16.S.
  wire half_format = i_insn[26:25] == 2'b10 && (i_insn[6:0] == OPC_OP_FP ||
      i_insn[6:0] == OPC_FMADD || i_insn[6:0] == OPC_FMSUB ||
      i_insn[6:0] == OPC_FNMSUB || i_insn[6:0] == OPC_FNMADD);
  // Match the legal Zfh and Zfa H encodings independently of the decoder
  // under test. The caller has already selected format H and an FP opcode.
  function automatic logic scalar_half_encoding(input instr_t insn);
    logic rm_ok;
    rm_ok = insn.funct3 != 3'd5 && insn.funct3 != 3'd6;
    if (insn.opcode != OPC_OP_FP) return rm_ok;  // Fused multiply-add forms
    case (insn.funct7[6:2])
      5'h00, 5'h01, 5'h02, 5'h03: return rm_ok;  // FADD, FSUB, FMUL, FDIV
      5'h04: return insn.funct3 <= 3'd2;  // FSGNJ forms
      5'h05: return insn.funct3 <= 3'd3;  // FMIN/FMAX, including Zfa
      5'h08: return rm_ok && insn.source_reg_2 inside {5'd0, 5'd1, 5'd4, 5'd5};
      5'h0B: return rm_ok && insn.source_reg_2 == 5'd0;  // FSQRT
      5'h14: return insn.funct3 <= 3'd5 && insn.funct3 != 3'd3;  // Comparisons
      5'h18, 5'h1A: return rm_ok && insn.source_reg_2 <= 5'd3;  // Integer conversions
      5'h1C: return insn.funct3 <= 3'd1 && insn.source_reg_2 == 5'd0;  // FMV, FCLASS
      5'h1E: return insn.funct3 == 3'd0 && insn.source_reg_2 <= 5'd1;  // FMV, FLI
      default: return 1'b0;
    endcase
  endfunction
  wire new_half = original_bad && half_format && scalar_half_encoding(instr_t'(i_insn));
  // The frozen scalar engine uses the iterative shifter for finite
  // FP-to-integer conversions (other than FCVTMOD.W.D) and normal-range
  // FP-to-FP conversions. Exclude only those newly accelerated launches on
  // scalar starts, keeping special operands, FCVTMOD.W.D, subnormal format
  // conversions, and all decoder and vector comparisons unrestricted.
  function automatic logic is_fast_fcvt_dec(input logic [3:0] cls_i, input logic src_d,
                                            input logic src_h, input logic dst_d, input logic dst_h,
                                            input logic int_w, input logic int_u, input logic alt,
                                            input logic [63:0] v);
    logic box_ok, sign, exp_zero, e_max, frac_zero, special, widen;
    logic [10:0] e;
    logic signed [13:0] ea, limit, emin;
    begin
      is_fast_fcvt_dec = 1'b0;
      box_ok = src_h ? (&v[63:16]) : (&v[63:32]);
      e = src_d ? v[62:52] : (src_h ? (box_ok ? {6'b0, v[14:10]} : 11'h01F) :
          (box_ok ? {3'b0, v[30:23]} : 11'h0FF));
      e_max = src_d ? (&e) : (src_h ? (&e[4:0]) : (&e[7:0]));
      exp_zero = (e == '0);
      frac_zero = src_d ? (v[51:0] == '0) : (src_h ? (v[9:0] == '0) : (v[22:0] == '0));
      sign = src_d ? v[63] : (box_ok && (src_h ? v[15] : v[31]));
      ea = $signed({3'b0, exp_zero ? 11'd1 : e}) -
          (src_d ? 14'sd1023 : (src_h ? 14'sd15 : 14'sd127));
      if (cls_i == 4'd7 && !alt) begin
        limit = int_w ? 14'sd31 : 14'sd63;
        special = e_max || (exp_zero && frac_zero) || (ea > limit) ||
            ((ea == limit) && !(int_u ^ sign));
        is_fast_fcvt_dec = !special;
      end else if (cls_i == 4'd5) begin
        widen = (dst_d && !src_d) || (!dst_d && !dst_h && src_h);
        emin = dst_d ? -14'sd1022 : (dst_h ? -14'sd14 : -14'sd126);
        is_fast_fcvt_dec = !e_max && !exp_zero && (widen || (ea >= emin));
      end
    end
  endfunction

  function automatic logic is_fast_fcvt_op(input instr_op_e fop, input logic [63:0] v);
    logic [3:0] cls_i;
    logic src_d, src_h, dst_d, dst_h, int_w, int_u;
    begin
      cls_i = 4'd0;
      if (fop inside {FCVT_W_S, FCVT_WU_S, FCVT_L_S, FCVT_LU_S,
                      FCVT_W_D, FCVT_WU_D, FCVT_L_D, FCVT_LU_D})
        cls_i = 4'd7;
      else if (fop inside {FCVT_D_S, FCVT_S_H, FCVT_D_H, FCVT_S_D, FCVT_H_S, FCVT_H_D})
        cls_i = 4'd5;
      src_d = fop inside {FCVT_W_D, FCVT_WU_D, FCVT_L_D, FCVT_LU_D, FCVT_S_D, FCVT_H_D};
      src_h = fop inside {FCVT_S_H, FCVT_D_H};
      dst_d = fop inside {FCVT_D_S, FCVT_D_H};
      dst_h = fop inside {FCVT_H_S, FCVT_H_D};
      int_w = fop inside {FCVT_W_S, FCVT_WU_S, FCVT_W_D, FCVT_WU_D};
      int_u = fop inside {FCVT_WU_S, FCVT_LU_S, FCVT_WU_D, FCVT_LU_D};
      is_fast_fcvt_op = is_fast_fcvt_dec(cls_i, src_d, src_h, dst_d, dst_h, int_w, int_u, 1'b0, v);
    end
  endfunction

  wire fast_fcvt_scalar = is_fast_fcvt_op(op, i_scalar);
  from_id_to_ex_t packet;
  always_comb begin
    packet = '0;
    packet.insn_bits = i_insn;
    packet.instruction_operation = op;
    packet.is_illegal_instruction = bad;
    packet.is_fetch_fault = fetch;
    if (!past_valid) assume (i_rst);
    if (offer || i_prepare || start) assume (!(new_vector || new_scalar || new_half));
    // The FP engine starts only for FP operations.
    if (start) assume (!new_xperm);
    if (start && !bad) assume (!fast_fcvt_scalar);
    if (!new_vector && !new_scalar && !new_half) begin
      if (new_xperm) begin
        assert (original_bad && !bad);
        assert (op == (i_insn[14] ? XPERM8 : XPERM4));
      end else begin
        p_decoder_illegal : assert (bad == original_bad);
        // The two decoders may assign different operations to illegal H words.
        if (!bad || (!Zfbfmin && !half_format)) assert (op == original_op);
      end
      assert (vector_fp_ok(i_insn) == baseline_rules::vector_fp_ok(i_insn));
      assert (geometry_bad == original_geometry_bad);
      assert (vector_arith_illegal(
          vtype, i_insn, VLEN, i_vl, i_vstart
      ) == baseline_rules::vector_arith_illegal(
          vtype, i_insn, VLEN, i_vl, i_vstart
      ));
      assert (vector_restart_ok(i_insn) == baseline_rules::vector_restart_ok(i_insn));
      assert (vector_exception_checks(
          packet, 1, 256
      ) == baseline_rules::vector_exception_checks(
          packet, 1
      ));
    end
  end

  typedef struct packed {
    logic ready;
    logic [31:0] wr, rw;
    logic idle, pulse;
    logic [4:0] flags;
    logic [3:0][4:0] raddr;
    logic we;
    logic [4:0] addr;
    logic [VLEN-1:0] data;
    logic [VLEN/8-1:0] be;
  } signals_t;
  signals_t left, right;
  // The frozen executor consumes the first lane pulse of each beat and still
  // snapshots vector registers for scalar inserts. It cannot model
  // independent divide/square-root returns or the direct insert schedule.
  wire iterative = (i_insn[31:26] inside {6'h20, 6'h21}) ||
      (i_insn[31:26] == 6'h13 && i_insn[19:15] == 0);
  wire scalar_insert = (i_insn[14:12] == 3'd5) && (i_insn[31:26] == 6'h10);
  wire i_valid = offer && left.ready && !iterative && !scalar_insert;
  baseline_vec_fp_exec #(
      .VLEN(VLEN),
      .VRF_REG_DATA(REGISTERED),
      .REGISTERED_HAZARD(REGISTERED)
  ) gold (
      .o_ready(left.ready),
      .o_wr_mask(left.wr),
      .o_rw_mask(left.rw),
      .o_idle(left.idle),
      .o_flags_valid(left.pulse),
      .o_flags(left.flags),
      .o_raddr(left.raddr),
      .o_we(left.we),
      .o_waddr(left.addr),
      .o_wdata(left.data),
      .o_wbe(left.be),
      .*
  );
  vec_fp_exec #(
      .LANES(2),
      .VLEN(VLEN),
      .VRF_REG_DATA(REGISTERED),
      .REGISTERED_HAZARD(REGISTERED)
  ) dut (
      .o_ready(right.ready),
      .o_wr_mask(right.wr),
      .o_rw_mask(right.rw),
      .o_idle(right.idle),
      .o_flags_valid(right.pulse),
      .o_flags(right.flags),
      .o_raddr(right.raddr),
      .o_we(right.we),
      .o_waddr(right.addr),
      .o_wdata(right.data),
      .o_wbe(right.be),
      // The reference predates the performance counter and port sharing outputs.
      .o_pmu_fp(),
      .o_pmu_refill(),
      .o_pmu_conflict(),
      .o_rd_req_next(),
      .o_rd_done(),
      .*
  );
  logic [1:0] idle, done;
  logic [1:0][63:0] results;
  logic [1:0][ 4:0] flags;
  baseline_fp_engine old_engine (
      .i_clk(i_clk),
      .i_rst_n(!i_rst),
      .i_start(start && !original_bad),
      .i_op(original_op),
      .i_rm(i_frm),
      .i_src1(i_scalar),
      .i_src2(b),
      .i_src3(c),
      .i_fli_index(i_insn[19:15]),
      .i_kill(kill),
      .o_idle(idle[0]),
      .o_done(done[0]),
      .o_result(results[0]),
      .o_flags(flags[0])
  );
  fp_engine engine (
      .i_clk(i_clk),
      .i_rst_n(!i_rst),
      .i_start(start && !bad),
      .i_op(op),
      .i_rm(i_frm),
      .i_src1(i_scalar),
      .i_src2(b),
      .i_src3(c),
      .i_fli_index(i_insn[19:15]),
      .i_kill(kill),
      .o_idle(idle[1]),
      .o_done(done[1]),
      .o_result(results[1]),
      .o_flags(flags[1])
  );

  always_ff @(posedge i_clk) begin
    past_valid <= 1;
    if (past_valid) begin
      assert (idle[0] == idle[1] && done[0] == done[1]);
      if (done[0]) assert ({results[0], flags[0]} == {results[1], flags[1]});
      assert ({left.ready,left.wr,left.rw,left.idle,left.pulse,left.we} ==
              {right.ready,right.wr,right.rw,right.idle,right.pulse,right.we});
      if (left.pulse) assert (left.flags == right.flags);
      if (left.we) begin
        assert (left.addr == right.addr && left.be == right.be);
        for (int i = 0; i < VLEN / 8; i++)
        if (left.be[i]) assert (left.data[8*i+:8] == right.data[8*i+:8]);
      end
      assert (gold.state == dut.state && gold.stream_step == dut.stream_step);
      assert (gold.tag_count_q == dut.tag_count_q && gold.tag_head_q == dut.tag_head_q &&
              gold.tag_tail_q == dut.tag_tail_q && gold.context_done == dut.context_done);
      assert (gold.lane_launch == dut.lane_launch && gold.lane_returns == dut.lane_returns);
      assert (!dut.bf_roll_request && !dut.bf_roll_take && !dut.u_lane.bf_valid);
      if (gold.state != 0) assert (left.raddr == right.raddr);
      if (gold.state == 15 || gold.state == 10) begin
        assert (gold.lane_readies == dut.lane_readies);
        assert (gold.lane_readies_next == dut.lane_readies_next);
        assert (gold.lane_latency == dut.lane_latency && !dut.expand_q && dut.lane_kind_q != 7);
        assert ({gold.aw,gold.bw,gold.dw,gold.lane_kind_q,gold.lane_op_q,gold.lane_rm_q} ==
                {dut.lane_aw,dut.lane_bw,dut.dw,dut.lane_kind_q,dut.lane_op_q,dut.lane_rm_q});
      end
      for (int l = 0; l < 2; l++) begin
        if (gold.lane_launch[l] && gold.stream_q)
          assert ({gold.stream_a_q[l],gold.stream_b_q[l],gold.stream_c_q[l]} ==
                  {dut.stream_a[l],dut.stream_b[l],dut.stream_c_q[l]});
        if (gold.lane_returns[l])
          assert ({gold.lane_results[l],gold.lane_exceptions[l]} ==
                  {dut.lane_results[l],dut.lane_exceptions[l]});
      end
      if (gold.lane_launch[0] && !gold.stream_q)
        assert ({gold.lane_a, gold.lane_b, gold.lane_c} == {dut.lane_a, dut.lane_b, dut.lane_c});
      cover (i_prepare && i_valid && !bad);
      cover (left.we && left.pulse);
      cover (done[0] && !i_rst);
      cover (i_rst && gold.tag_count_q != 0);
      if (!VectorZvfbfmin) cover (i_valid && i_insn == 32'h4a2e90d7 && bad);
    end
  end
  if (INDUCTION) begin : g_induction
    `include "bf16_off_state.svh"
  end
endmodule

// Existential witnesses only. Keep both implementations and the original
// checks together in bf16_off_equiv. Bounded checks and induction use that
// module directly with every primary input free.
module bf16_off_cover #(
    parameter int unsigned VLEN = 256,
    parameter bit REGISTERED = 1
) (
    input logic i_clk,
    restart,
    scalar,
    reserved
);
  // A signaling NaN in VFMIN raises NV. A following independent broadcast
  // can keep writing through the cycle that reports the older flags.
  logic [4:0] cycle = 0;
  always_ff @(posedge i_clk) cycle <= cycle + 1'b1;
  // Start with a reset prefix so the write and flag pulse can coincide
  // in the cover window. Later, allow a fresh start with a scalar move
  // or a disabled conversion, or reset an outstanding vector operation.
  wire i_rst = cycle < 10 || (cycle >= 17 && restart);
  logic [1:0] choice;
  logic [31:0] insn;
  always_comb begin
    choice = 0;
    if (cycle > 10 && cycle < 18) choice = 1;
    if (cycle >= 18) begin
      if (scalar) choice = 2;
      else if (reserved && !riscv_pkg::VectorZvfbfmin) choice = 3;
    end
    case (choice)
      0: insn = 32'h122190d7;  // vfmin.vv v1, v2, v3
      1: insn = 32'h5e005257;  // vfmv.v.f v4, f0
      2: insn = 32'he00080d3;  // fmv.x.w x1, f1
      default: insn = 32'h4a2e90d7;  // reserved without vector BF16 conversion
    endcase
  end
  bf16_off_equiv #(
      .VLEN(VLEN),
      .REGISTERED(REGISTERED)
  ) comparison (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .offer(choice != 2),
      .i_prepare(choice != 2),
      .i_overlap(1'b1),
      .cbo(1'b0),
      .start(choice == 2),
      .kill(1'b0),
      .fetch(1'b0),
      .i_insn(insn),
      .i_rw_mask(choice == 1 ? 32'h30 : 32'he),
      .i_wr_mask(choice == 1 ? 32'h30 : 32'h2),
      .vtype(choice == 1 ? 9'h11 : 9'h10),
      .i_vl(choice == 1 ? 16'd16 : 16'd2),
      .i_vstart('0),
      .i_scalar('1),
      .b('0),
      .c('0),
      .i_frm('0),
      .i_rdata({(VLEN / 8) {32'h7f800001}}),
      .i_next_a(choice == 0),
      .i_next_b(1'b0),
      .i_next_a_rw_mask(32'h30),
      .i_next_a_wr_mask(32'h30),
      .i_next_b_rw_mask('0),
      .i_next_b_wr_mask('0)
  );
endmodule
