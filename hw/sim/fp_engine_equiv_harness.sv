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

/*
  Compare fp_engine results and flags bit for bit with Berkeley SoftFloat
  through fp_softfloat_ref.c (DPI-C), using Spike's RISC-V arithmetic library.
  One operation runs at a time.

  Directed vectors use i_ext_valid/o_ext_ready and take priority over the
  xorshift generator enabled by i_gen_enable. The generator chooses F/D/Zfh
  compute operations, rounding modes, and operand classes; correlated
  operands exercise cancellation, and conversions to half precision draw
  operands around the half range and its rounding ties. The format bit
  i_ext_half, random for a generated vector, selects half precision beside an
  operation with a half form. It must not affect any other operation.

  With i_kill_enable, cancel with kill or unit reset i_kill_delay cycles
  after start (zero is first decode, or a random 0..31 for generated vectors).
  Check any already-visible completion, launch a distinguishable sentinel
  at the first idle sample, drain, then replay. Change live inputs immediately
  after every start. Only the unit holding the request may pulse done.

  Counters report results; o_fail_* holds the first mismatch and o_max_latency
  the longest observed engine latency.
*/
module fp_engine_equiv_harness #(
    // Vectors the internal generator produces before it stops and raises
    // o_done. Directed vectors count too. A longer sweep runs with
    // FROST_VERILATOR_EXTRA_ARGS=-GVECTOR_TARGET=<n>.
    parameter int unsigned VECTOR_TARGET = 100000,
    // Cycles a single operation may take before it is counted as a timeout.
    parameter int unsigned WAIT_LIMIT = 1024,
    // Route FDIV and FSQRT to fp_div_unit, as fp_shim does with PIPELINE.
    parameter bit DIV_UNIT = 1'b0
) (
    input logic i_clk,
    input logic i_rst_n,

    input logic        i_gen_enable,
    input logic [63:0] i_seed,

    input  logic        i_ext_valid,
    input  logic [ 7:0] i_ext_op,
    input  logic        i_ext_half,
    input  logic [ 2:0] i_ext_rm,
    input  logic [63:0] i_ext_a,
    input  logic [63:0] i_ext_b,
    input  logic [63:0] i_ext_c,
    output logic        o_ext_ready,

    input logic       i_kill_enable,
    input logic       i_use_reset,
    input logic [9:0] i_kill_delay,

    output logic         o_done,
    output logic [ 31:0] o_vector_target,
    output logic [ 31:0] o_near_count,
    output logic [  7:0] o_near_bins,
    output logic [ 47:0] o_half_bins,
    output logic [ 15:0] o_integer_bins,
    // Each half-precision operation in each rounding mode, and near
    // cancellations of a sum (bit 0) and of a fused operation (bit 1).
    output logic [159:0] o_half_op_bins,
    output logic [  1:0] o_half_near_bins,
    output logic [ 63:0] o_vectors,
    output logic [ 31:0] o_mismatches,
    output logic [ 31:0] o_timeouts,
    output logic [ 31:0] o_kills,
    output logic [ 31:0] o_resets,
    output logic [ 31:0] o_visible_done,
    output logic [ 31:0] o_early_done,
    output logic [ 31:0] o_sentinels,
    output logic [ 63:0] o_starts,
    output logic [ 63:0] o_completions,
    output logic [  7:0] o_last_kill_op,
    output logic [  9:0] o_last_kill_delay,
    output logic [ 31:0] o_kill_leaks,
    output logic [ 31:0] o_kill_stuck,
    output logic [ 31:0] o_max_latency,
    output logic [ 31:0] o_last_latency,

    output logic        o_fail_valid,
    output logic [ 7:0] o_fail_op,
    output logic        o_fail_half,
    output logic [ 2:0] o_fail_rm,
    output logic [63:0] o_fail_a,
    output logic [63:0] o_fail_b,
    output logic [63:0] o_fail_c,
    output logic [63:0] o_fail_dut,
    output logic [63:0] o_fail_ref,
    output logic [ 4:0] o_fail_dut_flags,
    output logic [ 4:0] o_fail_ref_flags
);

  // ===========================================================================
  // Operation table
  // ===========================================================================
  localparam int unsigned NumOps = 64;

  // Arithmetic operations appear more than once so they dominate the mix.
  function automatic riscv_pkg::instr_op_e op_at(input logic [5:0] idx);
    case (idx)
      6'd0: op_at = riscv_pkg::FADD_S;
      6'd1: op_at = riscv_pkg::FSUB_S;
      6'd2: op_at = riscv_pkg::FMUL_S;
      6'd3: op_at = riscv_pkg::FDIV_S;
      6'd4: op_at = riscv_pkg::FSQRT_S;
      6'd5: op_at = riscv_pkg::FMADD_S;
      6'd6: op_at = riscv_pkg::FMSUB_S;
      6'd7: op_at = riscv_pkg::FNMADD_S;
      6'd8: op_at = riscv_pkg::FNMSUB_S;
      6'd9: op_at = riscv_pkg::FSGNJ_S;
      6'd10: op_at = riscv_pkg::FSGNJN_S;
      6'd11: op_at = riscv_pkg::FSGNJX_S;
      6'd12: op_at = riscv_pkg::FMIN_S;
      6'd13: op_at = riscv_pkg::FMAX_S;
      6'd14: op_at = riscv_pkg::FCVT_W_S;
      6'd15: op_at = riscv_pkg::FCVT_WU_S;
      6'd16: op_at = riscv_pkg::FMV_X_W;
      6'd17: op_at = riscv_pkg::FMV_W_X;
      6'd18: op_at = riscv_pkg::FEQ_S;
      6'd19: op_at = riscv_pkg::FLT_S;
      6'd20: op_at = riscv_pkg::FLE_S;
      6'd21: op_at = riscv_pkg::FCLASS_S;
      6'd22: op_at = riscv_pkg::FCVT_S_W;
      6'd23: op_at = riscv_pkg::FCVT_S_WU;
      6'd24: op_at = riscv_pkg::FCVT_L_S;
      6'd25: op_at = riscv_pkg::FCVT_LU_S;
      6'd26: op_at = riscv_pkg::FCVT_S_L;
      6'd27: op_at = riscv_pkg::FCVT_S_LU;
      6'd28: op_at = riscv_pkg::FADD_D;
      6'd29: op_at = riscv_pkg::FSUB_D;
      6'd30: op_at = riscv_pkg::FMUL_D;
      6'd31: op_at = riscv_pkg::FDIV_D;
      6'd32: op_at = riscv_pkg::FSQRT_D;
      6'd33: op_at = riscv_pkg::FMADD_D;
      6'd34: op_at = riscv_pkg::FMSUB_D;
      6'd35: op_at = riscv_pkg::FNMADD_D;
      6'd36: op_at = riscv_pkg::FNMSUB_D;
      6'd37: op_at = riscv_pkg::FSGNJ_D;
      6'd38: op_at = riscv_pkg::FSGNJN_D;
      6'd39: op_at = riscv_pkg::FSGNJX_D;
      6'd40: op_at = riscv_pkg::FMIN_D;
      6'd41: op_at = riscv_pkg::FMAX_D;
      6'd42: op_at = riscv_pkg::FCVT_W_D;
      6'd43: op_at = riscv_pkg::FCVT_WU_D;
      6'd44: op_at = riscv_pkg::FCVT_S_D;
      6'd45: op_at = riscv_pkg::FCVT_D_S;
      6'd46: op_at = riscv_pkg::FEQ_D;
      6'd47: op_at = riscv_pkg::FLT_D;
      6'd48: op_at = riscv_pkg::FLE_D;
      6'd49: op_at = riscv_pkg::FCLASS_D;
      6'd50: op_at = riscv_pkg::FCVT_D_W;
      6'd51: op_at = riscv_pkg::FCVT_D_WU;
      6'd52: op_at = riscv_pkg::FCVT_L_D;
      6'd53: op_at = riscv_pkg::FCVT_LU_D;
      6'd54: op_at = riscv_pkg::FCVT_D_L;
      6'd55: op_at = riscv_pkg::FCVT_D_LU;
      6'd56: op_at = riscv_pkg::FMV_X_D;
      6'd57: op_at = riscv_pkg::FMV_D_X;
      6'd58: op_at = riscv_pkg::FMADD_D;
      6'd59: op_at = riscv_pkg::FMADD_S;
      6'd60: op_at = riscv_pkg::FADD_D;
      6'd61: op_at = riscv_pkg::FSUB_S;
      6'd62: op_at = riscv_pkg::FNMSUB_D;
      default: op_at = riscv_pkg::FMSUB_S;
    endcase
  endfunction

  // Half-precision conversions and moves, and Zfa operations, one vector in
  // eight. The rounding operations appear more than once.
  function automatic riscv_pkg::instr_op_e ext_op_at(input logic [4:0] idx);
    case (idx)
      5'd0: ext_op_at = riscv_pkg::FCVT_S_H;
      5'd1: ext_op_at = riscv_pkg::FCVT_D_H;
      5'd2: ext_op_at = riscv_pkg::FCVT_H_S;
      5'd3: ext_op_at = riscv_pkg::FCVT_H_D;
      5'd4: ext_op_at = riscv_pkg::FMV_X_H;
      5'd5: ext_op_at = riscv_pkg::FMV_H_X;
      5'd6: ext_op_at = riscv_pkg::FCVT_H_S;
      5'd7: ext_op_at = riscv_pkg::FCVT_H_D;
      5'd8: ext_op_at = riscv_pkg::FLI_S;
      5'd9: ext_op_at = riscv_pkg::FLI_D;
      5'd10: ext_op_at = riscv_pkg::FMINM_S;
      5'd11: ext_op_at = riscv_pkg::FMAXM_S;
      5'd12: ext_op_at = riscv_pkg::FMINM_D;
      5'd13: ext_op_at = riscv_pkg::FMAXM_D;
      5'd14: ext_op_at = riscv_pkg::FROUND_S;
      5'd15: ext_op_at = riscv_pkg::FROUNDNX_S;
      5'd16: ext_op_at = riscv_pkg::FROUND_D;
      5'd17: ext_op_at = riscv_pkg::FROUNDNX_D;
      5'd18: ext_op_at = riscv_pkg::FCVTMOD_W_D;
      5'd19: ext_op_at = riscv_pkg::FLEQ_S;
      5'd20: ext_op_at = riscv_pkg::FLTQ_S;
      5'd21: ext_op_at = riscv_pkg::FLEQ_D;
      5'd22: ext_op_at = riscv_pkg::FLTQ_D;
      5'd23: ext_op_at = riscv_pkg::FLI_H;
      5'd24: ext_op_at = riscv_pkg::FROUND_D;
      5'd25: ext_op_at = riscv_pkg::FROUNDNX_S;
      5'd26: ext_op_at = riscv_pkg::FROUND_S;
      5'd27: ext_op_at = riscv_pkg::FROUNDNX_D;
      5'd28: ext_op_at = riscv_pkg::FMINM_S;
      5'd29: ext_op_at = riscv_pkg::FMAXM_D;
      5'd30: ext_op_at = riscv_pkg::FLTQ_S;
      default: ext_op_at = riscv_pkg::FCVTMOD_W_D;
    endcase
  endfunction

  import "DPI-C" function int fp_softfloat_ref(
    input string op,
    input int rm,
    input longint unsigned a,
    input longint unsigned b,
    input longint unsigned c,
    output longint unsigned result,
    output int flags
  );

  // Source operand kinds of an operation.
  function automatic logic op_is_double_src(input riscv_pkg::instr_op_e op);
    case (op)
      riscv_pkg::FADD_D, riscv_pkg::FSUB_D, riscv_pkg::FMUL_D, riscv_pkg::FDIV_D,
      riscv_pkg::FSQRT_D, riscv_pkg::FMADD_D, riscv_pkg::FMSUB_D, riscv_pkg::FNMADD_D,
      riscv_pkg::FNMSUB_D, riscv_pkg::FSGNJ_D, riscv_pkg::FSGNJN_D, riscv_pkg::FSGNJX_D,
      riscv_pkg::FMIN_D, riscv_pkg::FMAX_D, riscv_pkg::FCVT_W_D, riscv_pkg::FCVT_WU_D,
      riscv_pkg::FCVT_S_D, riscv_pkg::FEQ_D, riscv_pkg::FLT_D, riscv_pkg::FLE_D,
      riscv_pkg::FCLASS_D, riscv_pkg::FCVT_L_D, riscv_pkg::FCVT_LU_D, riscv_pkg::FMV_X_D,
      riscv_pkg::FCVT_H_D, riscv_pkg::FMINM_D, riscv_pkg::FMAXM_D, riscv_pkg::FROUND_D,
      riscv_pkg::FROUNDNX_D, riscv_pkg::FCVTMOD_W_D, riscv_pkg::FLEQ_D, riscv_pkg::FLTQ_D:
      op_is_double_src = 1'b1;
      default: op_is_double_src = 1'b0;
    endcase
  endfunction

  function automatic logic op_has_int_src(input riscv_pkg::instr_op_e op);
    case (op)
      riscv_pkg::FCVT_S_W, riscv_pkg::FCVT_S_WU, riscv_pkg::FCVT_S_L, riscv_pkg::FCVT_S_LU,
      riscv_pkg::FCVT_D_W, riscv_pkg::FCVT_D_WU, riscv_pkg::FCVT_D_L, riscv_pkg::FCVT_D_LU,
      riscv_pkg::FMV_W_X, riscv_pkg::FMV_D_X, riscv_pkg::FMV_H_X,
      riscv_pkg::FLI_S, riscv_pkg::FLI_D, riscv_pkg::FLI_H:
      op_has_int_src = 1'b1;
      default: op_has_int_src = 1'b0;
    endcase
  endfunction

  function automatic logic op_is_half_src(input riscv_pkg::instr_op_e op);
    op_is_half_src = (op == riscv_pkg::FCVT_S_H) || (op == riscv_pkg::FCVT_D_H) ||
        (op == riscv_pkg::FMV_X_H);
  endfunction

  function automatic logic op_is_half_dst(input riscv_pkg::instr_op_e op);
    op_is_half_dst = (op == riscv_pkg::FCVT_H_S) || (op == riscv_pkg::FCVT_H_D);
  endfunction

  function automatic logic op_is_f2i(input riscv_pkg::instr_op_e op);
    case (op)
      riscv_pkg::FCVT_W_S, riscv_pkg::FCVT_WU_S, riscv_pkg::FCVT_L_S, riscv_pkg::FCVT_LU_S,
      riscv_pkg::FCVT_W_D, riscv_pkg::FCVT_WU_D, riscv_pkg::FCVT_L_D, riscv_pkg::FCVT_LU_D,
      riscv_pkg::FCVTMOD_W_D, riscv_pkg::FROUND_S, riscv_pkg::FROUNDNX_S, riscv_pkg::FROUND_D,
      riscv_pkg::FROUNDNX_D:
      op_is_f2i = 1'b1;
      default: op_is_f2i = 1'b0;
    endcase
  endfunction

  // ===========================================================================
  // Stimulus generator
  // ===========================================================================
  logic [63:0] rnd_a, rnd_b, rnd_c, rnd_d, rnd_e;

  function automatic logic [63:0] xorshift64(input logic [63:0] value);
    logic [63:0] step;
    begin
      step = value ^ (value << 13);
      step = step ^ (step >> 7);
      step = step ^ (step << 17);
      xorshift64 = step;
    end
  endfunction

  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      rnd_a <= (i_seed == '0) ? 64'h0123_4567_89AB_CDEF : i_seed;
      rnd_b <= ~i_seed ^ 64'hDEAD_BEEF_CAFE_F00D;
      rnd_c <= {i_seed[31:0], i_seed[63:32]} ^ 64'h5555_AAAA_3333_CCCC;
      rnd_d <= {i_seed[15:0], i_seed[63:16]} ^ 64'h0F0F_1234_F0F0_5678;
      rnd_e <= {i_seed[47:0], i_seed[63:48]} ^ 64'h9E37_79B9_7F4A_7C15;
    end else begin
      rnd_a <= xorshift64(rnd_a);
      rnd_b <= xorshift64(rnd_b);
      rnd_c <= xorshift64(rnd_c);
      rnd_d <= xorshift64(rnd_d);
      rnd_e <= xorshift64(rnd_e);
    end
  end

  import fp_equiv_stimulus_pkg::*;

  // Walk both signs, both retained parities, and the predecessor, tie
  // and successor in normal and subnormal half intervals. The guard moves
  // left by one place for every binade below -14. At -25 the hidden bit
  // itself is the tie, so decrementing the packed value crosses a binade.
  logic [4:0] half_case[2];
  function automatic logic [63:0] near_half(input logic [63:0] value, input logic d,
                                            input logic [63:0] raw, input logic [4:0] idx);
    int e, cut, offset;
    logic [63:0] v, unit_step;
    v = value;
    if (!raw[41]) begin
      e = int'(raw[37:32]) % 48 - 28;
      if (d) v[62:52] = 11'(1023 + e);
      else v[30:23] = 8'(127 + e);
      return v;
    end
    offset = int'(idx) % 3;
    if (idx >= 24) e = -25;
    else if (idx >= 18 && raw[39]) e = -24;
    else if (idx >= 12) e = -15 - int'(raw[37:32]) % 9;
    else e = int'(raw[37:32]) % 30 - 14;
    if (d) v = {idx[0], 11'(1023 + e), value[51:0]};
    else v = {32'hffff_ffff, idx[0], 8'(127 + e), value[22:0]};
    if (e == -25) begin
      if (d) v[51:0] = 0;
      else v[22:0] = 0;
    end else begin
      cut = (d ? 42 : 13) + (e < -14 ? -14 - e : 0);
      unit_step = 64'd1 << cut;
      v = (v & ~(unit_step - 1)) | (unit_step >> 1);
      if (e != -24) v[cut] = (int'(idx) % 12) >= 6;
    end
    return v + 64'(offset) - 1;
  endfunction

  // Classify the final packed input independently of the generator's
  // schedule. Exclude malformed NaN boxes and non-conversion opcodes.
  function automatic logic [47:0] half_bin(input logic d, input logic [63:0] v);
    int e, cut, idx;
    logic [63:0] halfway, residue;
    if (!d && v[63:32] != '1) return 0;
    e = d ? int'(v[62:52]) - 1023 : int'(v[30:23]) - 127;
    if (e < -24 || e > 15) return 0;
    cut = (d ? 52 : 23) - (e >= -14 ? 10 : e + 24);
    halfway = 64'd1 << (cut - 1);
    residue = v & (2 * halfway - 1);
    if (residue < halfway - 1 || residue > halfway + 1) return 0;
    idx = (d ? 24 : 0) + (e < -14 ? 12 : 0) +
        (v[d ? 63 : 31] ? 6 : 0) + ((e == -24 || v[cut]) ? 3 : 0) + int'(residue + 1 - halfway);
    return 48'd1 << idx;
  endfunction

  function automatic logic [15:0] integer_bin(input logic d, input logic [63:0] v);
    int e;
    if (!d && v[63:32] != '1) return 0;
    e = d ? int'(v[62:52]) - 1023 : int'(v[30:23]) - 127;
    if (e >= 30 && e <= 33) return 16'd1 << ((d ? 8 : 0) + e - 30);
    if (e >= 62 && e <= 65) return 16'd1 << ((d ? 12 : 4) + e - 62);
    return 0;
  endfunction

  // Integer operand shapes for conversions to FP and the FMV moves.
  function automatic logic [63:0] shape_int(input logic [63:0] raw, input logic [3:0] class_sel);
    begin
      case (class_sel)
        4'd0, 4'd1: shape_int = raw;
        4'd2: shape_int = {56'b0, raw[7:0]};
        4'd3: shape_int = 64'd1 << raw[5:0];
        4'd4: shape_int = (64'd1 << raw[5:0]) - 64'd1;
        4'd5: shape_int = (64'd1 << raw[5:0]) + 64'd1;
        4'd6: shape_int = -{56'b0, raw[7:0]};
        4'd7: shape_int = 64'h8000_0000_0000_0000;
        4'd8: shape_int = '1;
        4'd9: shape_int = {{32{raw[31]}}, raw[31:0]};
        4'd10: shape_int = {32'b0, raw[31:0]};
        4'd11: shape_int = 64'h0000_0000_8000_0000;
        4'd12: shape_int = raw >> raw[37:32];
        4'd13: shape_int = {raw[63:40], 40'hFF_FFFF_FFFF};
        4'd14: shape_int = '0;
        default: shape_int = {raw[63:32], 32'hFFFF_FFFF};
      endcase
    end
  endfunction

  // ===========================================================================
  // Sequencer
  // ===========================================================================
  typedef enum logic [2:0] {
    SEQ_IDLE,
    SEQ_LAUNCH,
    SEQ_WAIT,
    SEQ_DRAIN,
    SEQ_FINISH
  } seq_state_e;
  typedef enum logic [1:0] {
    NORMAL,
    CANCEL,
    SENTINEL,
    REPLAY
  } phase_e;
  typedef struct packed {
    riscv_pkg::instr_op_e op;
    logic half;  // the format bit, with no meaning beside some operations
    logic [2:0] rm;
    logic [63:0] a, b, c;
  } request_t;

  // Cover the whole single-vector latency budget before a killed result
  // could be indistinguishable from the replay.
  localparam int unsigned DrainCycles = 400;
  seq_state_e seq_state;
  phase_e phase;
  request_t cur, original;
  logic [31:0] wait_count;
  logic [9:0] kill_delay_q;
  logic use_reset_q;
  logic gen_ready;

  assign gen_ready = i_gen_enable && (o_vectors < 64'(VECTOR_TARGET));
  assign o_vector_target = 32'(VECTOR_TARGET);
  assign o_ext_ready = seq_state == SEQ_IDLE;
  assign o_done = (o_vectors >= 64'(VECTOR_TARGET)) && o_ext_ready;

  // Generated vector
  riscv_pkg::instr_op_e gen_op;
  logic gen_d, gen_half, gen_h;
  logic [63:0] gen_a, gen_b, gen_c;
  logic [11:0] gen_prod_exp;
  always_comb begin
    gen_op = (rnd_e[63:61] == 3'b111) ? ext_op_at(rnd_e[60:56]) : op_at(rnd_e[5:0]);
    gen_d = op_is_double_src(gen_op);
    gen_half = rnd_d[48];
    gen_h = gen_half && has_half(gen_op);
    if (op_has_int_src(gen_op)) begin
      gen_a = shape_int(rnd_a, rnd_e[11:8]);
    end else if (op_is_half_src(gen_op)) begin
      gen_a = shape_h(rnd_a, rnd_e[11:8], rnd_e[30] && rnd_e[31] && rnd_e[32]);
    end else begin
      gen_a = shape_fp(
        rnd_a,
        op_is_f2i(
          gen_op
        ) && rnd_e[40] ? 4'd14 : rnd_e[11:8],
        gen_d,
        gen_d ? 12'd1023 : 12'd127,
        '0,
        rnd_e[30] && rnd_e[31] && rnd_e[32],
        1'b0
      );
    end
    if (op_is_half_dst(gen_op) && rnd_e[40])
      gen_a = near_half(gen_a, gen_d, rnd_d, half_case[gen_d]);
    // FCVTMOD.W.D: exponents 0..127, across the 32-bit range, the left
    // shifts (64..83) and the all-zero low bits beyond.
    if ((gen_op == riscv_pkg::FCVTMOD_W_D) && rnd_e[41])
      gen_a[62:52] = 11'd1023 + {4'b0, rnd_d[38:32]};
    gen_b = shape_fp(
      rnd_b,
      rnd_e[15:12],
      gen_d,
      gen_d ? {1'b0, gen_a[62:52]} : {4'b0, gen_a[30:23]},
      gen_d ? gen_a[51:0] : {gen_a[22:0], 29'b0},
      rnd_e[33] && rnd_e[34] && rnd_e[35],
      1'b0
    );
    // An FMA addend correlated with the product's exponent.
    gen_prod_exp = gen_d ? ({1'b0, gen_a[62:52]} + {1'b0, gen_b[62:52]} - 12'd1023) :
        ({4'b0, gen_a[30:23]} + {4'b0, gen_b[30:23]} - 12'd127);
    gen_c = shape_fp(
      rnd_c,
      rnd_e[19:16],
      gen_d,
      gen_prod_exp,
      gen_d ? gen_a[51:0] : {gen_a[22:0], 29'b0},
      rnd_e[36] && rnd_e[37] && rnd_e[38],
      1'b0
    );
    if (cancel_class(gen_op, rnd_e))
      {gen_a, gen_b, gen_c} = near_cancel(gen_op, gen_d, rnd_a, rnd_b, rnd_c);
    if (gen_h) begin
      if (!op_has_int_src(gen_op))
        gen_a = shape_h(rnd_a, rnd_e[11:8], rnd_e[30] && rnd_e[31] && rnd_e[32]);
      // Integers of at most 18 bits, on both sides of the largest half.
      else if (rnd_e[40]) gen_a = 64'($signed(rnd_a[17:0]) >>> rnd_a[22:20]);
      gen_b = shape_h(rnd_b, rnd_e[15:12], rnd_e[33] && rnd_e[34] && rnd_e[35]);
      gen_c = shape_h(rnd_c, rnd_e[19:16], rnd_e[36] && rnd_e[37] && rnd_e[38]);
      if (cancel_class(gen_op, rnd_e))
        {gen_a, gen_b, gen_c} = near_cancel_h(gen_op, rnd_a, rnd_b, rnd_c);
    end
  end

  logic [2:0] gen_rm;
  assign gen_rm = (rnd_d[2:0] > 3'd4) ? {1'b0, rnd_d[4:3]} : rnd_d[2:0];

  // Position of an operation among the 32 with a half form.
  function automatic logic [4:0] half_op_index(input riscv_pkg::instr_op_e op);
    half_op_index = 0;
    for (int k = 0; k < 256; k++)
    if (k < int'(op) && has_half(riscv_pkg::instr_op_e'(k))) half_op_index++;
  endfunction

  logic [7:0] near_bins;
  assign near_bins = !gen_h && cancel_class(
      gen_op, rnd_e
  ) ? cancel_bin(
      gen_op, gen_d, gen_a, gen_b, gen_c
  ) : 0;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      o_near_count <= 0;
      o_near_bins  <= 0;
    end else if (o_ext_ready && !i_ext_valid && gen_ready && |near_bins) begin
      o_near_count <= o_near_count + 1;
      o_near_bins  <= o_near_bins | near_bins;
    end
  end

  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      o_integer_bins <= 0;
      o_half_near_bins <= 0;
      o_half_op_bins <= 0;
      o_half_bins <= 0;
      half_case[0] <= 0;
      half_case[1] <= 0;
    end else if (o_ext_ready && !i_ext_valid && gen_ready) begin
      if (op_is_half_dst(gen_op)) begin
        if (rnd_e[40] && rnd_d[41])
          half_case[gen_d] <= half_case[gen_d] == 29 ? 0 : half_case[gen_d] + 1;
        o_half_bins <= o_half_bins | half_bin(gen_d, gen_a);
      end
      if (gen_h) begin
        o_half_op_bins[32*gen_rm+32'(half_op_index(gen_op))] <= 1'b1;
        if (cancel_class(gen_op, rnd_e)) o_half_near_bins[is_fused(gen_op)] <= 1'b1;
      end else if (gen_op inside {riscv_pkg::FCVT_W_S, riscv_pkg::FCVT_WU_S, riscv_pkg::FCVT_L_S,
                   riscv_pkg::FCVT_LU_S, riscv_pkg::FCVT_W_D, riscv_pkg::FCVT_WU_D,
                   riscv_pkg::FCVT_L_D, riscv_pkg::FCVT_LU_D})
        o_integer_bins <= o_integer_bins | integer_bin(gen_d, gen_a);
    end
  end

  // Pick a different opcode on the same unit. Change both result and flags
  // with respect to the original SoftFloat answer, even for NaNs and zeros.
  function automatic request_t sentinel_for(input riscv_pkg::instr_op_e op,
                                            input logic [63:0] result, input logic [4:0] flags);
    request_t req;
    req = '0;
    if (DIV_UNIT && (op == riscv_pkg::FDIV_D || op == riscv_pkg::FSQRT_D)) begin
      // Opposite precision, opposite result sign. Divide by zero iff the
      // original was exact and flag-free.
      req.op = riscv_pkg::FDIV_S;
      req.a  = {32'hFFFF_FFFF, ~result[31], 31'h3F80_0000};
      req.b  = (flags == 0) ? 64'hFFFF_FFFF_0000_0000 : 64'hFFFF_FFFF_3F80_0000;
    end else if (DIV_UNIT && (op == riscv_pkg::FDIV_S || op == riscv_pkg::FSQRT_S)) begin
      req.op = riscv_pkg::FDIV_D;
      req.a  = {~result[63], 63'h3FF0_0000_0000_0000};
      req.b  = (flags == 0) ? '0 : 64'h3FF0_0000_0000_0000;
    end else if (flags != 0) begin
      req.op = (op == riscv_pkg::FCLASS_D) ? riscv_pkg::FCLASS_S : riscv_pkg::FCLASS_D;
      // +0 -> 16, +1 -> 64, no flags.
      if (req.op == riscv_pkg::FCLASS_S)
        req.a = (result == 16) ? 64'hFFFF_FFFF_3F80_0000 : 64'hFFFF_FFFF_0000_0000;
      else req.a = (result == 16) ? 64'h3FF0_0000_0000_0000 : '0;
    end else if (result == 0) begin
      // Converting infinity gives INT_MAX and NV.
      req.op = (op == riscv_pkg::FCVT_W_D) ? riscv_pkg::FCVT_W_S : riscv_pkg::FCVT_W_D;
      req.a  = (req.op == riscv_pkg::FCVT_W_S) ? 64'hFFFF_FFFF_7F80_0000 : 64'h7FF0_0000_0000_0000;
    end else begin
      // Ordered comparison with a signalling NaN gives zero and NV.
      req.op = (op == riscv_pkg::FLT_D) ? riscv_pkg::FLT_S : riscv_pkg::FLT_D;
      req.a  = (req.op == riscv_pkg::FLT_S) ? 64'hFFFF_FFFF_7F80_0001 : 64'h7FF0_0000_0000_0001;
      req.b  = (req.op == riscv_pkg::FLT_S) ? 64'hFFFF_FFFF_0000_0000 : '0;
    end
    return req;
  endfunction

  logic e_idle, e_done, d_idle, d_done;
  logic [63:0] e_result, d_result, eng_result, ref_res;
  riscv_pkg::fp_flags_t e_flags, d_flags, eng_flags;
  logic [4:0] ref_flg;
  logic ref_known, is_div_op, eng_idle, eng_start, eng_done, cancel_now, eng_kill, unit_rst_n;

  assign is_div_op = DIV_UNIT &&
      (cur.op == riscv_pkg::FDIV_S || cur.op == riscv_pkg::FDIV_D ||
       cur.op == riscv_pkg::FSQRT_S || cur.op == riscv_pkg::FSQRT_D);
  assign eng_idle = e_idle && d_idle;
  assign eng_start = seq_state == SEQ_LAUNCH && eng_idle;
  assign eng_done = is_div_op ? d_done : e_done;
  assign eng_result = is_div_op ? d_result : e_result;
  assign eng_flags = is_div_op ? d_flags : e_flags;
  assign cancel_now = seq_state == SEQ_WAIT && phase == CANCEL && wait_count == 32'(kill_delay_q);
  assign eng_kill = cancel_now && !use_reset_q;
  // Reset only the units. The outstanding request and verdict survive.
  assign unit_rst_n = i_rst_n && !(cancel_now && use_reset_q);

  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      seq_state <= SEQ_IDLE;
      phase <= NORMAL;
      o_vectors <= '0;
      o_mismatches <= '0;
      o_timeouts <= '0;
      o_kills <= '0;
      o_resets <= '0;
      o_visible_done <= '0;
      o_early_done <= '0;
      o_sentinels <= '0;
      o_starts <= '0;
      o_completions <= '0;
      o_kill_leaks <= '0;
      o_kill_stuck <= '0;
      o_max_latency <= '0;
      o_last_latency <= '0;
      o_fail_valid <= 1'b0;
      wait_count <= '0;
    end else begin
      // WAIT starts only on start && idle and ends on the first response
      // or cancellation. This also rejects collisions and repeated pulses.
      if ((e_done && (seq_state != SEQ_WAIT || is_div_op)) ||
          (d_done && (seq_state != SEQ_WAIT || !is_div_op)))
        o_kill_leaks <= o_kill_leaks + 1;
      if ((seq_state != SEQ_WAIT && !eng_idle) ||
          (seq_state == SEQ_WAIT && (is_div_op ? (d_idle || !e_idle) : (e_idle || !d_idle))))
        o_kill_stuck <= o_kill_stuck + 1;

      case (seq_state)
        SEQ_IDLE: begin
          if (i_ext_valid || gen_ready) begin
            phase <= i_kill_enable ? CANCEL : NORMAL;
            use_reset_q <= i_use_reset;
            kill_delay_q <= (!i_ext_valid && i_kill_delay == 0) ? 10'(rnd_d[9:5]) : i_kill_delay;
            if (i_ext_valid) begin
              cur <= '{
                  riscv_pkg::instr_op_e'(i_ext_op),
                  i_ext_half,
                  i_ext_rm,
                  i_ext_a,
                  i_ext_b,
                  i_ext_c
              };
            end else begin
              cur <= '{gen_op, gen_half, gen_rm, gen_a, gen_b, gen_c};
            end
            seq_state <= SEQ_LAUNCH;
          end
        end

        SEQ_LAUNCH: begin
          if (eng_start) begin
            longint unsigned r;
            int f;
            ref_known <= fp_softfloat_ref(
                ref_name(
                    cur.op, cur.half && has_half(cur.op)
                ),
                int'(cur.rm),
                cur.a,
                cur.b,
                cur.c,
                r,
                f
            ) != 0;
            if (phase == SENTINEL && (r == ref_res || 5'(f) == ref_flg || cur.op == original.op))
              $fatal(1, "Indistinguishable cancellation sentinel");
            ref_res <= r;
            ref_flg <= 5'(f);
            o_starts <= o_starts + 1;
            wait_count <= '0;
            seq_state <= SEQ_WAIT;
          end
        end

        SEQ_WAIT: begin
          wait_count <= wait_count + 1;
          // DONE is already visible on the edge sampling a late kill/reset.
          // Compare it exactly as a completion before that edge.
          if (eng_done) begin
            o_completions  <= o_completions + 1;
            o_last_latency <= wait_count + 1;
            if (wait_count + 1 > o_max_latency) o_max_latency <= wait_count + 1;
            if (!ref_known || eng_result !== ref_res || eng_flags !== ref_flg) begin
              o_mismatches <= o_mismatches + 1;
              if (!o_fail_valid) begin
                o_fail_valid <= 1'b1;
                o_fail_op <= 8'(cur.op);
                o_fail_half <= cur.half;
                o_fail_rm <= cur.rm;
                o_fail_a <= cur.a;
                o_fail_b <= cur.b;
                o_fail_c <= cur.c;
                o_fail_dut <= eng_result;
                o_fail_ref <= ref_res;
                o_fail_dut_flags <= eng_flags;
                o_fail_ref_flags <= ref_flg;
              end
            end
          end
          if (phase == CANCEL && (cancel_now || eng_done)) begin
            if (eng_done) begin
              if (cancel_now) o_visible_done <= o_visible_done + 1;
              else o_early_done <= o_early_done + 1;
            end else begin
              o_last_kill_op <= 8'(cur.op);
              o_last_kill_delay <= wait_count[9:0];
              if (use_reset_q) o_resets <= o_resets + 1;
              else o_kills <= o_kills + 1;
            end
            original <= cur;
            cur <= sentinel_for(cur.op, ref_res, ref_flg);
            phase <= SENTINEL;
            seq_state <= SEQ_LAUNCH;
          end else if (eng_done && phase == SENTINEL) begin
            o_sentinels <= o_sentinels + 1;
            wait_count  <= '0;
            seq_state   <= SEQ_DRAIN;
          end else if (eng_done) begin
            seq_state <= SEQ_FINISH;
          end else if (wait_count >= WAIT_LIMIT) begin
            o_timeouts <= o_timeouts + 1;
            seq_state  <= SEQ_FINISH;
          end
        end

        SEQ_DRAIN: begin
          wait_count <= wait_count + 1;
          if (wait_count == DrainCycles - 1) begin
            cur <= original;
            phase <= REPLAY;
            seq_state <= SEQ_LAUNCH;
          end
        end

        SEQ_FINISH: begin
          o_vectors <= o_vectors + 1;
          seq_state <= SEQ_IDLE;
        end

        default: seq_state <= SEQ_IDLE;
      endcase
    end
  end

  // Drive unrelated live inputs from the first decode cycle onward.
  // The request used for routing and the reference remains immutable.
  request_t live;
  always_comb begin
    live = cur;
    if (!eng_start) begin
      live.op = (cur.op == riscv_pkg::FADD_S) ? riscv_pkg::FMUL_D : riscv_pkg::FADD_S;
      live.half = !cur.half;
      live.rm = (cur.rm == 4) ? 0 : cur.rm + 1'b1;
      live.a = ~cur.a;
      live.b = ~cur.b;
      live.c = ~cur.c;
    end
  end

  fp_engine u_engine (
      .i_clk      (i_clk),
      .i_rst_n    (unit_rst_n),
      .i_start    (eng_start && !is_div_op),
      .i_op       (live.op),
      .i_half     (live.half),
      .i_rm       (live.rm),
      .i_src1     (live.a),
      .i_src2     (live.b),
      .i_src3     (live.c),
      .i_fli_index(live.a[4:0]),
      .i_kill     (eng_kill),
      .o_idle     (e_idle),
      .o_done     (e_done),
      .o_result   (e_result),
      .o_flags    (e_flags)
  );

  if (DIV_UNIT) begin : g_div_unit
    fp_div_unit u_div (
        .i_clk   (i_clk),
        .i_rst_n (unit_rst_n),
        .i_start (eng_start && is_div_op),
        .i_op    (live.op),
        .i_half  (live.half),
        .i_rm    (live.rm),
        .i_src1  (live.a),
        .i_src2  (live.b),
        .i_kill  (eng_kill),
        .o_idle  (d_idle),
        .o_done  (d_done),
        .o_result(d_result),
        .o_flags (d_flags)
    );
  end else begin : g_no_div_unit
    assign d_idle   = 1'b1;
    assign d_done   = 1'b0;
    assign d_result = '0;
    assign d_flags  = '0;
  end

endmodule : fp_engine_equiv_harness
