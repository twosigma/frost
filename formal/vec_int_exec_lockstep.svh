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

// One-frame induction for gold_vec_int_exec and vec_int_exec (KIND == 5,
// STREAM_ISSUE == 0) at VLEN = 128, 256, 512. The engine check assumes
// a common completion and write interface. Different schedules below
// need separate transaction checks.
// - Drives independent i_rdata before age 2. Later reads share a port
//   value each cycle. Values may change between the two sampling cycles.
// - For divides, check the serial and pooled control paths, including
//   the group range and joint release after either side finishes first.
//   Divider results, mask, replicated data and nonzero element byte
//   enables are symbolic. This does not prove arithmetic, selection of
//   enabled bytes, equality of write streams or eventual completion.
// - A scalar insert writes in the first cycle after PRE. Compare the enabled
//   bytes then and again against the serial write. Check idle and finishing
//   against this schedule even when vstart suppresses the write.
// - Outside scalar insert, packed arithmetic, divide, reduction, mask, permute and group
//   multiply, and for empty reductions, proves exact cycle-by-cycle
//   equality of all 10 u_int_exec outputs (o_idle, o_stream_ready,
//   o_final_read, o_finishing, o_sat, o_we every cycle; o_raddr whenever
//   !o_idle; o_waddr/o_wbe and enabled o_wdata whenever o_we) plus
//   idle-output invariants.
// - Packed arithmetic transactions check read address progression, pipeline tags,
//   enabled writes and saturation pulses independently of the serial
//   schedule. vec_fixed_packed checks the arithmetic and live issue.
// - For group multiplies/MACs/dots/widening multiplies (mul_txn_q == 1, where
//   dut streams 2/4/8 64-bit lanes per beat vs 1 lane in gold), proves decode,
//   beat bounds, source/destination VRF addressing, lane occupancy, zero-hole
//   pipeline contiguity, progress (d_mul_rem <= g_mul_rem), and zero false
//   late-z forwarding in STREAM_ISSUE=0 (concrete arithmetic and late-z
//   forwarding data checks live in vec_dot_lane, vec_dot_exec,
//   vec_mul512, vec_fixed_mul_div_equiv, and cocotb).
// - For nonempty reductions check control, active elements, addressing
//   and writeback with a common symbolic accumulator result on the
//   respective final returns. vec_int_red_equiv checks the arithmetic
//   with an immutable register file.
// - For mask prefix scans (vmsbf/vmsof/vmsif), viota.m, and vid.v (where dut
//   streams 64-bit beats through concrete, uncut vec_mask_unit in
//   MS_FEED/MS_WAIT and exits empty bodies in PRE), captures vs2, v0, and old
//   vd independently from dut_rdata at age-2 SNAP, proves strict earlier
//   completion (d_ms_rem < g_ms_rem, where d_ms_rem is an upper bound when a
//   masked-off final iota/ID beat suppresses the trailing write), proves
//   concrete u_mask pipeline stages (s0, s1, found_q/count_q/index_q, o_result)
//   against an independent per-element RVV 1.0 reference, and checks every
//   cycle's registered executor boundary outputs (exact o_idle and two-way o_we equality
//   catching both omitted and spurious writes, o_waddr, shifted o_wbe, and
//   enabled o_wdata) plus complete beat coverage at o_idle. Direct-input
//   vid.v with vstart > 0 (disallowed by CPU dispatch) intentionally produces
//   RVV 1.0 architectural element indices i on dut rather than gold's 0-based
//   i - vstart. Standalone packed vec_mask_unit arithmetic across all SEWs and
//   carries is also proved in vec_mask_bit_equiv, and concrete vstart/reseed
//   behavior is proved in vec_int_mask_vstart and vec_int_exec_mask.
// - For vector slides (vslideup/down, vslide1up/down), gathers
//   (vrgather.vv/.vx/.vi, vrgatherei16.vv), and vcompress.vm (where dut
//   executes beat-parallel slides/scalar gathers in SLIDE_RUN/GATHER_RUN and
//   1-element/cycle pipelined vector gathers/compress in GATHER_RUN/COMP_RUN,
//   exiting empty bodies in PRE), captures v0, vs1, and vs2 independently from
//   dut_rdata at age 2, proves strict earlier completion (d_perm_rem <
//   g_perm_rem), proves concrete uncut pipeline stages (two-stage coarse/fine
//   barrel shifter, independent RVV 1.0 byte-enable/zero/insert predicates,
//   index lookup and source addressing, and compress staging buffer), and
//   checks every cycle's registered executor boundary outputs (exact two-way
//   o_we, o_waddr, o_wbe, and enabled o_wdata) plus complete coverage at
//   o_idle. The reference decodes the accepted word independently, including
//   the slide direction, one-element slides, scalar gathers and EI16 width.

localparam int IntLanes = VLEN / 64;
localparam int IntLaneBits = $clog2(IntLanes);
localparam int IntRedLanes = (IntLanes >= 4) ? 4 : IntLanes;
localparam int IntRedActW = 8 * IntRedLanes;
localparam int IntRedShiftBase = (IntRedLanes == 4) ? 5 : 4;
localparam int IntRedRegShift = (VLEN == 512) ? 1 : 0;
localparam int IntByteBits = $clog2(Bytes);
localparam int IntMaskBits = $clog2(VLEN);
localparam int IntMaskCountBits = $clog2(VLEN + 1);
localparam int IntMulLanes = (VLEN == 512) ? vec_pkg::MulLanes512 : IntLanes;
localparam int IntMulActW = 8 * IntMulLanes;
localparam int IntMulShiftBase = $clog2(IntMulActW);
localparam int IntMulBeatsPerReg = IntLanes / IntMulLanes;
localparam int IntMulBeatShift = (IntMulBeatsPerReg > 1) ? $clog2(IntMulBeatsPerReg) : 0;
localparam int IntWideMulLanes = IntMulLanes / 2;
localparam int IntWideWidth = 128 * IntWideMulLanes;
localparam int IntWideActW = 8 * IntWideMulLanes;
localparam int IntWideShiftBase = $clog2(IntWideActW);
localparam int IntWideSrcBeats = IntLanes / IntWideMulLanes;
localparam int IntWideSrcShift = $clog2(IntWideSrcBeats);
localparam int IntWideDstBeats = VLEN / IntWideWidth;
localparam int IntWideDstShift = (IntWideDstBeats > 1) ? $clog2(IntWideDstBeats) : 0;

// ---------------------------------------------------------------------------
// 0. Independent RVV 1.0 reduction reference functions (no shared RTL helpers)
// ---------------------------------------------------------------------------
function automatic logic ref_red_signed(input vec_pkg::red_op_e op);
  ref_red_signed = (op == vec_pkg::VR_MIN || op == vec_pkg::VR_MAX || op == vec_pkg::VR_WSUM);
endfunction

function automatic logic [63:0] ref_red_comb64(input vec_pkg::red_op_e op, input logic a_act,
                                               input logic [63:0] a, input logic b_act,
                                               input logic [63:0] b);
  if (!a_act) ref_red_comb64 = b;
  else if (!b_act) ref_red_comb64 = a;
  else begin
    case (op)
      vec_pkg::VR_AND:  ref_red_comb64 = a & b;
      vec_pkg::VR_OR:   ref_red_comb64 = a | b;
      vec_pkg::VR_XOR:  ref_red_comb64 = a ^ b;
      vec_pkg::VR_MINU: ref_red_comb64 = (a < b) ? a : b;
      vec_pkg::VR_MIN:  ref_red_comb64 = ($signed(a) < $signed(b)) ? a : b;
      vec_pkg::VR_MAXU: ref_red_comb64 = (a > b) ? a : b;
      vec_pkg::VR_MAX:  ref_red_comb64 = ($signed(a) > $signed(b)) ? a : b;
      default:          ref_red_comb64 = a + b;
    endcase
  end
endfunction

function automatic logic [63:0] ref_red_ext_elem(input logic [63:0] w, input vec_pkg::sew_e sew,
                                                 input logic sgn);
  case (sew)
    vec_pkg::SEW8:  ref_red_ext_elem = sgn ? 64'($signed(w[7:0])) : 64'(w[7:0]);
    vec_pkg::SEW16: ref_red_ext_elem = sgn ? 64'($signed(w[15:0])) : 64'(w[15:0]);
    vec_pkg::SEW32: ref_red_ext_elem = sgn ? 64'($signed(w[31:0])) : 64'(w[31:0]);
    default:        ref_red_ext_elem = w;
  endcase
endfunction

function automatic logic [63:0] ref_red_ext_init(
    input logic [63:0] init_w, input vec_pkg::red_op_e op, input vec_pkg::sew_e sew);
  vec_pkg::sew_e w;
  w = (op == vec_pkg::VR_WSUMU || op == vec_pkg::VR_WSUM) ?
      ((sew == vec_pkg::SEW64) ? vec_pkg::SEW64 : vec_pkg::sew_e'(sew + 2'd1)) : sew;
  ref_red_ext_init = ref_red_ext_elem(init_w, w, ref_red_signed(op));
endfunction

function automatic logic [63:0] ref_red_cut64(input logic [63:0] acc, input vec_pkg::red_op_e op,
                                              input vec_pkg::sew_e sew);
  vec_pkg::sew_e w;
  w = (op == vec_pkg::VR_WSUMU || op == vec_pkg::VR_WSUM) ?
      ((sew == vec_pkg::SEW64) ? vec_pkg::SEW64 : vec_pkg::sew_e'(sew + 2'd1)) : sew;
  case (w)
    vec_pkg::SEW8:  ref_red_cut64 = 64'(acc[7:0]);
    vec_pkg::SEW16: ref_red_cut64 = 64'(acc[15:0]);
    vec_pkg::SEW32: ref_red_cut64 = 64'(acc[31:0]);
    default:        ref_red_cut64 = acc;
  endcase
endfunction

function automatic logic [9:0] ref_red_comb10(input vec_pkg::red_op_e op, input logic a_act,
                                              input logic [9:0] a, input logic b_act,
                                              input logic [9:0] b);
  if (!a_act) ref_red_comb10 = b;
  else if (!b_act) ref_red_comb10 = a;
  else begin
    case (op)
      vec_pkg::VR_AND:  ref_red_comb10 = a & b;
      vec_pkg::VR_OR:   ref_red_comb10 = a | b;
      vec_pkg::VR_XOR:  ref_red_comb10 = a ^ b;
      vec_pkg::VR_MINU: ref_red_comb10 = (a < b) ? a : b;
      vec_pkg::VR_MIN:  ref_red_comb10 = ($signed(a) < $signed(b)) ? a : b;
      vec_pkg::VR_MAXU: ref_red_comb10 = (a > b) ? a : b;
      vec_pkg::VR_MAX:  ref_red_comb10 = ($signed(a) > $signed(b)) ? a : b;
      default:          ref_red_comb10 = a + b;
    endcase
  end
endfunction

function automatic logic [63:0] ref_l4_s0_elem(input vec_pkg::red_op_e op, input vec_pkg::sew_e sew,
                                               input logic [255:0] word, input logic [31:0] act,
                                               input int k);
  logic sgn;
  logic [9:0] p10;
  sgn = ref_red_signed(op);
  p10 = 10'd0;
  case (sew)
    vec_pkg::SEW8: begin
      p10 = ref_red_comb10(
          op,
          act[2*k],
          sgn ? 10'($signed(
              word[16*k+:8]
          )) : 10'(word[16*k+:8]),
          act[2*k+1],
          sgn ? 10'($signed(
              word[16*k+8+:8])) : 10'(word[16*k+8+:8])
      );
      ref_l4_s0_elem = sgn ? 64'($signed(p10)) : 64'(p10);
    end
    vec_pkg::SEW16: begin
      ref_l4_s0_elem = ref_red_ext_elem({48'd0, word[16*k+:16]}, vec_pkg::SEW16, sgn);
    end
    vec_pkg::SEW32: begin
      ref_l4_s0_elem = (k < 8) ? ref_red_ext_elem({32'd0, word[32*k+:32]}, vec_pkg::SEW32, sgn) :
          64'd0;
    end
    default: begin
      ref_l4_s0_elem = (k < 4) ? word[64*k+:64] : 64'd0;
    end
  endcase
endfunction

function automatic logic [2:0] ref_red_stages(input logic [1:0] sew);
  if (IntRedLanes == 2) begin
    case (sew)
      2'd3:    ref_red_stages = 3'd3;
      2'd2:    ref_red_stages = 3'd4;
      2'd1:    ref_red_stages = 3'd5;
      default: ref_red_stages = 3'd6;
    endcase
  end else begin
    case (sew)
      2'd3:    ref_red_stages = 3'd4;
      2'd2:    ref_red_stages = 3'd5;
      default: ref_red_stages = 3'd6;
    endcase
  end
endfunction

// Independent RVV 1.0 mask-unit reference functions (no shared RTL helpers).
function automatic logic [63:0] ref_mask_slice_a(input logic [VLEN-1:0] vs2, input logic scan,
                                                 input logic [1:0] sew, input logic [5:0] beat);
  logic [63:0] res;
  logic [15:0] base, e_idx;
  res  = 64'd0;
  base = 16'(beat) << (3 - sew);
  if (scan) begin
    for (int j = 0; j < 64; j++) begin
      e_idx  = {10'(beat[IntLaneBits-1:0]), 6'(j)};
      res[j] = vs2[e_idx[IntMaskBits-1:0]];
    end
  end else begin
    for (int k = 0; k < 8; k++) begin
      if (k < (8 >> sew)) begin
        e_idx  = base + 16'(k);
        res[k] = vs2[e_idx[IntMaskBits-1:0]];
      end
    end
  end
  ref_mask_slice_a = res;
endfunction

function automatic logic [63:0] ref_mask_slice_act(
    input logic [VLEN-1:0] v0, input logic vm, input logic scan, input logic [1:0] sew,
    input logic [15:0] vl_v, input logic [15:0] vstart_v, input logic [5:0] beat);
  logic [63:0] res;
  logic [15:0] base, e_idx;
  res  = 64'd0;
  base = 16'(beat) << (3 - sew);
  if (scan) begin
    for (int j = 0; j < 64; j++) begin
      e_idx  = {10'(beat[IntLaneBits-1:0]), 6'(j)};
      res[j] = (e_idx >= vstart_v) && (e_idx < vl_v) && (vm || v0[e_idx[IntMaskBits-1:0]]);
    end
  end else begin
    for (int k = 0; k < 8; k++) begin
      e_idx = base + 16'(k);
      res[k] = (k < (8 >> sew)) && (e_idx >= vstart_v) && (e_idx < vl_v) &&
          (vm || v0[e_idx[IntMaskBits-1:0]]);
    end
  end
  ref_mask_slice_act = res;
endfunction

function automatic logic [63:0] ref_mask_id_abs(input logic [5:0] beat, input logic [1:0] sew);
  logic [63:0] res;
  logic [15:0] base, e_idx;
  res  = 64'd0;
  base = 16'(beat) << (3 - sew);
  case (sew)
    2'd0: begin
      for (int k = 0; k < 8; k++) begin
        e_idx = base + 16'(k);
        res[8*k+:8] = e_idx[7:0];
      end
    end
    2'd1: begin
      for (int k = 0; k < 4; k++) begin
        e_idx = base + 16'(k);
        res[16*k+:16] = e_idx[15:0];
      end
    end
    2'd2: begin
      for (int k = 0; k < 2; k++) begin
        e_idx = base + 16'(k);
        res[32*k+:32] = {16'd0, e_idx};
      end
    end
    default: res = {48'd0, base};
  endcase
  ref_mask_id_abs = res;
endfunction

// Independent RVV 1.0 slide/gather/compress reference functions.
function automatic logic [63:0] ref_perm_elem64(
    input logic [VLEN-1:0] vec, input logic [IntByteBits-1:0] boff, input logic [1:0] w);
  logic [63:0] lane;
  lane = 64'd0;
  for (int unsigned l = 0; l < IntLanes; l++) begin
    if (boff[IntByteBits-1:3] == IntLaneBits'(l)) lane = vec[64*l+:64];
  end
  case (w)
    2'd0: begin
      case (boff[2:0])
        3'd0:    ref_perm_elem64 = 64'(lane[7:0]);
        3'd1:    ref_perm_elem64 = 64'(lane[15:8]);
        3'd2:    ref_perm_elem64 = 64'(lane[23:16]);
        3'd3:    ref_perm_elem64 = 64'(lane[31:24]);
        3'd4:    ref_perm_elem64 = 64'(lane[39:32]);
        3'd5:    ref_perm_elem64 = 64'(lane[47:40]);
        3'd6:    ref_perm_elem64 = 64'(lane[55:48]);
        default: ref_perm_elem64 = 64'(lane[63:56]);
      endcase
    end
    2'd1: begin
      case (boff[2:1])
        2'd0:    ref_perm_elem64 = 64'(lane[15:0]);
        2'd1:    ref_perm_elem64 = 64'(lane[31:16]);
        2'd2:    ref_perm_elem64 = 64'(lane[47:32]);
        default: ref_perm_elem64 = 64'(lane[63:48]);
      endcase
    end
    2'd2:    ref_perm_elem64 = boff[2] ? 64'(lane[63:32]) : 64'(lane[31:0]);
    default: ref_perm_elem64 = lane;
  endcase
endfunction

function automatic logic [VLEN-1:0] ref_perm_rep(input logic [63:0] x, input logic [1:0] w);
  logic [63:0] w64;
  case (w)
    2'd0:    w64 = {8{x[7:0]}};
    2'd1:    w64 = {4{x[15:0]}};
    2'd2:    w64 = {2{x[31:0]}};
    default: w64 = x;
  endcase
  ref_perm_rep = {IntLanes{w64}};
endfunction

function automatic logic [9:0] ref_perm_sl_pair(input logic [4:0] base_vs2, input logic [2:0] g,
                                                input logic up, input logic [2:0] roff,
                                                input logic bzero);
  logic [4:0] lo_r, hi_r;
  if (!up) begin
    lo_r = base_vs2 + {2'b00, g} + {2'b00, roff};
    hi_r = lo_r + 5'd1;
  end else if (bzero) begin
    lo_r = base_vs2 + {2'b00, g} - {2'b00, roff};
    hi_r = lo_r;
  end else begin
    lo_r = base_vs2 + {2'b00, g} - {2'b00, roff} - 5'd1;
    hi_r = base_vs2 + {2'b00, g} - {2'b00, roff};
  end
  ref_perm_sl_pair = {hi_r, lo_r};
endfunction

function automatic logic [VLEN+55:0] ref_perm_sl_coarse(
    input logic [VLEN-1:0] hi, input logic [VLEN-1:0] lo, input logic [IntByteBits-1:0] rshift);
  logic [2*VLEN-1:0] pair;
  pair = {hi, lo};
  ref_perm_sl_coarse = '0;
  for (int unsigned l = 0; l < IntLanes; l++) begin
    if (rshift[IntByteBits-1:3] == IntLaneBits'(l)) ref_perm_sl_coarse = pair[64*l+:(VLEN+56)];
  end
endfunction

function automatic logic [VLEN-1:0] ref_perm_sl_fine(input logic [VLEN+55:0] s1,
                                                     input logic [IntByteBits-1:0] rshift);
  case (rshift[2:0])
    3'd0:    ref_perm_sl_fine = s1[0+:VLEN];
    3'd1:    ref_perm_sl_fine = s1[8+:VLEN];
    3'd2:    ref_perm_sl_fine = s1[16+:VLEN];
    3'd3:    ref_perm_sl_fine = s1[24+:VLEN];
    3'd4:    ref_perm_sl_fine = s1[32+:VLEN];
    3'd5:    ref_perm_sl_fine = s1[40+:VLEN];
    3'd6:    ref_perm_sl_fine = s1[48+:VLEN];
    default: ref_perm_sl_fine = s1[56+:VLEN];
  endcase
endfunction

function automatic logic [Bytes-1:0] ref_perm_elem_be(input logic [IntByteBits-1:0] boff,
                                                      input logic [1:0] sew);
  logic [Bytes-1:0] res;
  logic [IntByteBits-1:0] bv;
  res = '0;
  for (int unsigned b = 0; b < Bytes; b++) begin
    bv = IntByteBits'(b);
    case (sew)
      2'd0:    res[b] = bv == boff;
      2'd1:    res[b] = bv[IntByteBits-1:1] == boff[IntByteBits-1:1];
      2'd2:    res[b] = bv[IntByteBits-1:2] == boff[IntByteBits-1:2];
      default: res[b] = bv[IntByteBits-1:3] == boff[IntByteBits-1:3];
    endcase
  end
  ref_perm_elem_be = res;
endfunction

// ---------------------------------------------------------------------------
// 1. Auxiliary ghost trackers (reset-initialized, zero assumptions)
// ---------------------------------------------------------------------------
logic int_stream_seen;
logic red_txn_q;
logic [31:0] red_insn_q;
logic [1:0] red_sew_q;
logic [2:0] red_lmul_q;
logic [15:0] red_vl_q, red_vstart_q;
logic [4:0] red_vd_exp_q, red_vs1_exp_q, red_vs2_exp_q;
logic [Bytes-1:0] red_be_exp_q;
logic red_wide_exp_q;
vec_pkg::red_op_e red_op_exp_q;
logic [63:0] red_txn_val_q;
logic red_dut_wrote_q;
logic [4:0] red_dut_waddr_q;
logic [Bytes-1:0] red_dut_wbe_q;
logic [63:0] red_dut_wdata_q;
logic [6:0] red_r1_beat_q, red_ex_beat_q;
logic mask_txn_q, mask_empty_q, mask_scan_q, mask_id_q;
logic [31:0] mask_insn_q;
logic [ 1:0] mask_sew_q;
logic [ 2:0] mask_lmul_q;
logic [15:0] mask_vl_q, mask_vstart_q;
logic [4:0] mask_vd_q, mask_vs2_q;
vec_pkg::mask_op_e mask_op_exp_q;
logic [5:0] mask_start_beat_q, mask_last_beat_q;
logic mask_snap_done_q, mask_carry_valid_q, mask_wb_all_done_q;
logic [VLEN-1:0] mask_snap_vs2_q, mask_snap_v0_q, mask_snap_vd_q;
logic mask_ref_found_q;
logic [IntMaskCountBits-1:0] mask_ref_count_q, mask_ref_index_q;
logic [63:0] mask_ref_res_q;
logic mask_exp_we_q;
logic [4:0] mask_exp_waddr_q;
logic [Bytes-1:0] mask_exp_wbe_q;
logic [63:0] mask_exp_wdata_q;
logic perm_txn_q, perm_empty_q, perm_ga_single_q;
logic [31:0] perm_insn_q;
logic [1:0] perm_sew_q;
// Decode the word captured on acceptance. In particular funct6 0x0e
// selects a 16-bit gather index in OPIVV and an upward slide otherwise.
wire [5:0] perm_f6 = perm_insn_q[31:26];
wire [2:0] perm_f3 = perm_insn_q[14:12];
wire perm_vx_vi = perm_f3 inside {3'd4, 3'd3};
wire perm_slide = (perm_f6 inside {6'h0e, 6'h0f}) && (perm_vx_vi || perm_f3 == 3'd6);
wire perm_sl_up = perm_slide && perm_f6 == 6'h0e;
wire perm_sl_1 = perm_slide && perm_f3 == 3'd6;
wire perm_ei16 = perm_f6 == 6'h0e && perm_f3 == 3'd0;
wire perm_ga_sc = perm_f6 == 6'h0c && perm_vx_vi;
wire perm_gather = perm_ga_sc || perm_ei16 || (perm_f6 == 6'h0c && perm_f3 == 3'd0);
wire [1:0] perm_ga_bw = perm_ei16 ? 2'd1 : perm_sew_q;
wire perm_compress = perm_f6 == 6'h17 && perm_f3 == 3'd2;
logic [2:0] perm_lmul_q;
logic [15:0] perm_vl_q, perm_vstart_q;
logic [IntMaskBits:0] perm_vlmax_q;
logic [63:0] perm_scalar_q;
logic [4:0] perm_vd_q, perm_vs1_q, perm_vs2_q;
logic [2:0] perm_first_g_q, perm_last_g_q, perm_start_g_q, perm_end_g_q, perm_exp_sl_g_q;
logic perm_v0_cap_q, perm_vs2_cap_q, perm_wb_done_q;
logic [VLEN-1:0] perm_snap_v0_q, perm_snap_vs2_q, perm_snap_vs1_q;
logic [VLEN-1:0] perm_sl_lo_q, perm_sl_hi_q;
logic [63:0] perm_ga_sc_val_q;
logic perm_ga_g3_valid_q, perm_ga_g4_valid_q, perm_ga_g5_valid_q;
logic [IntByteBits-1:0] perm_ga_g3_byte_q, perm_ga_g4_byte_q, perm_ga_g5_byte_q;
logic [4:0] perm_ga_g3_reg_q;
logic [VLEN-1:0] perm_cp_buf_q;
logic [Bytes-1:0] perm_cp_be_q;
logic [15:0] perm_cp_out_q;
logic perm_exp_we_q;
logic [4:0] perm_exp_waddr_q;
logic [Bytes-1:0] perm_exp_wbe_q;
logic [VLEN-1:0] perm_exp_wdata_q;
logic mul_txn_q, mul_wide_q, mul_mac_q, mul_swap_ab_q, mul_swap_ac_q, mul_scalar_b_q;
logic mul_offset_q;
logic [31:0] mul_insn_q;
logic [1:0] mul_sew_q;
logic [2:0] mul_lmul_q;
logic [15:0] mul_vl_q, mul_vstart_q;
logic [63:0] mul_scalar_q;
logic [4:0] mul_vd_q, mul_vs1_q, mul_vs2_q;
vec_pkg::mul_op_e mul_op_q;
logic [6:0] mul_start_beat_q, mul_last_beat_q, mul_g_start_beat_q, mul_g_last_beat_q;
logic [6:0] mul_r1_beat_q, mul_ex_beat_q;
logic [6:0] mul_tag_beat_q[7];
logic [6:0] mul_byp_beat_q[10];
logic [9:0] mul_byp_from_txn_q;
logic [3:0] mul_byp_clean_q;
logic div_txn_q, div_empty_q, div_v0_cap_q;
logic [31:0] div_insn_q;
logic [ 1:0] div_sew_q;
logic [ 2:0] div_lmul_q;
logic [15:0] div_vl_q, div_vstart_q;
logic [4:0] div_vd_q, div_vs1_q, div_vs2_q;
logic [2:0] div_first_g_q, div_last_g_q;
logic [IntByteBits-1:0] div_vstart_elo_q, div_vlm1_elo_q;
logic [IntByteBits:0] div_pend_lo_q;

// Combinational reference computation for perm_txn_q.
logic [63:0] perm_sl_off_c;
logic perm_sl_oob_c, perm_sl_bzero_c;
logic [IntMaskBits-1:0] perm_sl_off_bytes_c;
logic [IntMaskBits:0] perm_sl_dlim_c;
logic [2:0] perm_sl_roff_c;
logic [IntByteBits-1:0] perm_sl_boff_c, perm_sl_rshift_c;
logic [IntByteBits-1:0] perm_vstart_blo_c, perm_vlm1_blo_c, perm_vlm1_bhi_c;
logic [Bytes-1:0] perm_sl_s1_wbe_c, perm_sl_s1_zero_c, perm_sl_s1_ins_c, perm_ga_sc_wbe_c;
logic [VLEN-1:0] perm_sl_wb_wdata_c;
logic [63:0] perm_ga_ex_val_c;
logic perm_ga_wb_v_c, perm_ga_wb_valid_c, perm_ga_wb_act_c, perm_ga_wb_last_c;
logic [IntMaskBits-1:0] perm_ga_wb_idx_c;
logic [IntByteBits-1:0] perm_ga_wb_byte_c;
logic [Bytes-1:0] perm_ga_wb_wbe_c;
logic [4:0] perm_ga_wb_waddr_c;
logic [VLEN-1:0] perm_ga_wb_wdata_c;
logic perm_cp_m1_c, perm_cp_sel_c, perm_cp_full_c, perm_cp_last_c;
logic [Bytes-1:0] perm_cp_elem_be_c, perm_cp_next_be_c;
logic [VLEN-1:0] perm_cp_next_buf_c;
logic [4:0] perm_cp_waddr_c;

always_comb begin
  logic [15:0] vl_m1_c, byte_idx_c, elem_idx_c;
  logic [VLEN-1:0] sl_fine_c, sl_rep_c, cp_rep_c;
  logic [63:0] ga_elem_c, cp_elem_c;
  logic [IntMaskBits+2:0] ga_dbyte_c, cp_dbyte_c;
  vl_m1_c = perm_vl_q - 16'd1;
  perm_sl_off_c = perm_sl_1 ? 64'd1 : perm_scalar_q;
  perm_sl_oob_c = perm_sl_off_c >= 64'(perm_vlmax_q);
  perm_sl_off_bytes_c = perm_sl_off_c[IntMaskBits-1:0] << perm_sew_q;
  perm_sl_dlim_c = (perm_vlmax_q << perm_sew_q) - {1'b0, perm_sl_off_bytes_c};
  perm_sl_roff_c = perm_sl_off_bytes_c[IntMaskBits-1:IntByteBits];
  perm_sl_boff_c = perm_sl_off_bytes_c[IntByteBits-1:0];
  perm_sl_bzero_c = perm_sl_boff_c == '0;
  perm_sl_rshift_c = perm_sl_up ? (IntByteBits'(1'b0) - perm_sl_boff_c) : perm_sl_boff_c;
  perm_vstart_blo_c = IntByteBits'(perm_vstart_q << perm_sew_q);
  perm_vlm1_blo_c = IntByteBits'(vl_m1_c << perm_sew_q);
  perm_vlm1_bhi_c = perm_vlm1_blo_c | ((IntByteBits'(1'b1) << perm_sew_q) - IntByteBits'(1'b1));

  sl_fine_c = ref_perm_sl_fine(dut.sl_s1_q, perm_sl_rshift_c);
  sl_rep_c = ref_perm_rep(perm_scalar_q, perm_sew_q);
  begin
    logic [IntMaskBits:0] sl_off_lo_c;
    logic [Bytes-1:0] v0_m0_c;
    logic [(Bytes/2)-1:0] v0_m1_c;
    logic [(Bytes/4)-1:0] v0_m2_c;
    logic [(Bytes/8)-1:0] v0_m3_c;
    sl_off_lo_c = perm_sl_off_c[IntMaskBits:0];
    v0_m0_c = '0;
    v0_m1_c = '0;
    v0_m2_c = '0;
    v0_m3_c = '0;
    for (int unsigned g = 0; g < 8; g++) begin
      if (perm_exp_sl_g_q == 3'(g)) begin
        v0_m0_c = perm_snap_v0_q[g*Bytes+:Bytes];
        v0_m1_c = perm_snap_v0_q[g*(Bytes/2)+:(Bytes/2)];
        v0_m2_c = perm_snap_v0_q[g*(Bytes/4)+:(Bytes/4)];
        v0_m3_c = perm_snap_v0_q[g*(Bytes/8)+:(Bytes/8)];
      end
    end
    for (int unsigned b = 0; b < Bytes; b++) begin
      logic in_body_c, unmasked_c, mbit_c;
      logic [IntMaskBits-1:0] elem_m_c;
      byte_idx_c = ({13'd0, perm_exp_sl_g_q} << IntByteBits) | 16'(b);
      elem_idx_c = byte_idx_c >> perm_sew_q;
      elem_m_c   = elem_idx_c[IntMaskBits-1:0];
      in_body_c  = (elem_idx_c >= perm_vstart_q) && (elem_idx_c < perm_vl_q);
      case (perm_sew_q)
        2'd0:    mbit_c = v0_m0_c[b];
        2'd1:    mbit_c = v0_m1_c[b>>1];
        2'd2:    mbit_c = v0_m2_c[b>>2];
        default: mbit_c = v0_m3_c[b>>3];
      endcase
      unmasked_c = perm_insn_q[25] || mbit_c;
      perm_ga_sc_wbe_c[b] = in_body_c && unmasked_c;
      if (perm_sl_up) begin
        perm_sl_s1_wbe_c[b] = in_body_c && unmasked_c &&
            (perm_sl_1 || (!perm_sl_oob_c && ({1'b0, elem_m_c} >= sl_off_lo_c)));
        perm_sl_s1_zero_c[b] = 1'b0;
        perm_sl_s1_ins_c[b] = perm_sl_1 && (elem_m_c == '0);
      end else begin
        perm_sl_s1_wbe_c[b] = in_body_c && unmasked_c;
        perm_sl_s1_zero_c[b] = perm_sl_oob_c ||
            (({2'b00, elem_m_c} + {1'b0, sl_off_lo_c}) >= {1'b0, perm_vlmax_q});
        perm_sl_s1_ins_c[b] = perm_sl_1 && (elem_idx_c == vl_m1_c);
      end
      perm_sl_wb_wdata_c[8*b+:8] = perm_sl_s1_ins_c[b] ? sl_rep_c[8*b+:8] :
          (perm_sl_s1_zero_c[b] ? 8'd0 : sl_fine_c[8*b+:8]);
    end
  end

  perm_ga_ex_val_c =
      ref_perm_elem64(dut_rdata[1], IntByteBits'(dut.perm_ex_idx_q << perm_ga_bw), perm_ga_bw);
  perm_ga_wb_v_c = perm_ga_single_q ? dut.ga_g3_v_q : dut.ga_g5_v_q;
  perm_ga_wb_idx_c = perm_ga_single_q ? dut.ga_g3_idx_q : dut.ga_g5_idx_q;
  perm_ga_wb_valid_c = perm_ga_single_q ? perm_ga_g3_valid_q : perm_ga_g5_valid_q;
  perm_ga_wb_byte_c = perm_ga_single_q ? perm_ga_g3_byte_q : perm_ga_g5_byte_q;
  perm_ga_wb_act_c = perm_insn_q[25] || perm_snap_v0_q[perm_ga_wb_idx_c];
  perm_ga_wb_last_c = perm_ga_single_q ?
      (!dut.ga_iss_q && !dut.ga_r1_v_q && !dut.ga_ex_v_q) :
      (!dut.ga_iss_q && !dut.ga_r1_v_q && !dut.ga_ex_v_q && !dut.ga_g3_v_q && !dut.ga_g4_v_q);
  ga_dbyte_c = (IntMaskBits + 3)'(perm_ga_wb_idx_c) << perm_sew_q;
  perm_ga_wb_waddr_c = perm_vd_q + 5'(ga_dbyte_c >> IntByteBits);
  perm_ga_wb_wbe_c = ref_perm_elem_be(ga_dbyte_c[IntByteBits-1:0], perm_sew_q);
  ga_elem_c = perm_ga_wb_valid_c ? ref_perm_elem64(
      perm_ga_single_q ? perm_snap_vs2_q : dut_rdata[0], perm_ga_wb_byte_c, perm_sew_q) : 64'd0;
  perm_ga_wb_wdata_c = ref_perm_rep(ga_elem_c, perm_sew_q);

  cp_dbyte_c = (IntMaskBits + 3)'(perm_cp_out_q[IntMaskBits-1:0]) << perm_sew_q;
  perm_cp_waddr_c = perm_vd_q + 5'(cp_dbyte_c >> IntByteBits);
  perm_cp_elem_be_c = ref_perm_elem_be(cp_dbyte_c[IntByteBits-1:0], perm_sew_q);
  perm_cp_m1_c = perm_snap_vs1_q[dut.perm_ex_idx_q];
  perm_cp_sel_c = perm_cp_m1_c && (perm_insn_q[25] || perm_snap_v0_q[dut.perm_ex_idx_q]);
  perm_cp_full_c = perm_cp_m1_c && perm_cp_elem_be_c[Bytes-1];
  perm_cp_last_c = dut.perm_ex_idx_q == vl_m1_c[IntMaskBits-1:0];
  perm_cp_next_be_c = perm_cp_be_q | (perm_cp_sel_c ? perm_cp_elem_be_c : '0);
  cp_elem_c =
      ref_perm_elem64(dut_rdata[0], IntByteBits'(dut.perm_ex_idx_q << perm_sew_q), perm_sew_q);
  cp_rep_c = ref_perm_rep(cp_elem_c, perm_sew_q);
  for (int unsigned b = 0; b < Bytes; b++) begin
    perm_cp_next_buf_c[8*b+:8] = (perm_cp_sel_c && perm_cp_elem_be_c[b]) ?
        cp_rep_c[8*b+:8] : perm_cp_buf_q[8*b+:8];
  end
end

// Combinational Stage-2 and writeback reference computation for mask_txn_q.
logic [5:0] mask_s1_beat_c;
logic mask_s2_found_next_c;
logic [IntMaskCountBits-1:0] mask_s2_count_next_c, mask_s2_index_next_c;
logic [63:0] mask_s2_res_next_c;
logic mask_wb_we_next_c;
logic [4:0] mask_wb_waddr_next_c;
logic [Bytes-1:0] mask_wb_wbe_next_c;
logic [63:0] mask_wb_wdata_next_c;

always_comb begin
  logic [63:0] s1_a_c, s1_act_c, wb_act_c, wb_old_c;
  logic [7:0] wb_bbe_c;
  logic s1_first_c, hit_c;
  logic [IntMaskCountBits:0] c_wide_c, idx_wide_c;
  mask_s1_beat_c = (dut.state == 6'd30) ? (dut.ms_beat_q - 6'd2) :
      (dut.u_mask.s0_valid ? (mask_last_beat_q - 6'd1) : mask_last_beat_q);
  s1_first_c = (mask_s1_beat_c == mask_start_beat_q);
  s1_a_c = ref_mask_slice_a(mask_snap_vs2_q, mask_scan_q, mask_sew_q, mask_s1_beat_c);
  s1_act_c = ref_mask_slice_act(
    mask_snap_v0_q,
    mask_insn_q[25],
    mask_scan_q,
    mask_sew_q,
    mask_vl_q,
    mask_vstart_q,
    mask_s1_beat_c
  );
  mask_s2_found_next_c = s1_first_c ? 1'b0 : mask_ref_found_q;
  c_wide_c = {1'b0, s1_first_c ? IntMaskCountBits'(0) : mask_ref_count_q};
  idx_wide_c = {1'b0, s1_first_c ? IntMaskCountBits'(0) : mask_ref_index_q};
  mask_s2_res_next_c = 64'd0;
  hit_c = 1'b0;
  case (mask_op_exp_q)
    vec_pkg::VK_SBF, vec_pkg::VK_SIF, vec_pkg::VK_SOF: begin
      for (int j = 0; j < 64; j++) begin
        hit_c = s1_act_c[j] && s1_a_c[j];
        if (!mask_s2_found_next_c) begin
          if (mask_op_exp_q == vec_pkg::VK_SBF) mask_s2_res_next_c[j] = s1_act_c[j] && !hit_c;
          else if (mask_op_exp_q == vec_pkg::VK_SIF) mask_s2_res_next_c[j] = s1_act_c[j];
          else mask_s2_res_next_c[j] = hit_c;
        end
        if (hit_c) mask_s2_found_next_c = 1'b1;
      end
    end
    vec_pkg::VK_IOTA: begin
      case (mask_sew_q)
        2'd0: begin
          for (int k = 0; k < 8; k++) begin
            mask_s2_res_next_c[8*k+:8] = c_wide_c[7:0];
            if (s1_act_c[k] && s1_a_c[k]) c_wide_c = c_wide_c + (IntMaskCountBits + 1)'(1);
          end
        end
        2'd1: begin
          for (int k = 0; k < 4; k++) begin
            mask_s2_res_next_c[16*k+:16] = 16'(c_wide_c);
            if (s1_act_c[k] && s1_a_c[k]) c_wide_c = c_wide_c + (IntMaskCountBits + 1)'(1);
          end
        end
        2'd2: begin
          for (int k = 0; k < 2; k++) begin
            mask_s2_res_next_c[32*k+:32] = 32'(c_wide_c);
            if (s1_act_c[k] && s1_a_c[k]) c_wide_c = c_wide_c + (IntMaskCountBits + 1)'(1);
          end
        end
        default: begin
          mask_s2_res_next_c = 64'(c_wide_c[IntMaskCountBits-1:0]);
          if (s1_act_c[0] && s1_a_c[0]) c_wide_c = c_wide_c + (IntMaskCountBits + 1)'(1);
        end
      endcase
    end
    default: begin  // vec_pkg::VK_ID
      case (mask_sew_q)
        2'd0: begin
          for (int k = 0; k < 8; k++) begin
            mask_s2_res_next_c[8*k+:8] = idx_wide_c[7:0];
            idx_wide_c = idx_wide_c + (IntMaskCountBits + 1)'(1);
          end
        end
        2'd1: begin
          for (int k = 0; k < 4; k++) begin
            mask_s2_res_next_c[16*k+:16] = 16'(idx_wide_c);
            idx_wide_c = idx_wide_c + (IntMaskCountBits + 1)'(1);
          end
        end
        2'd2: begin
          for (int k = 0; k < 2; k++) begin
            mask_s2_res_next_c[32*k+:32] = 32'(idx_wide_c);
            idx_wide_c = idx_wide_c + (IntMaskCountBits + 1)'(1);
          end
        end
        default: begin
          mask_s2_res_next_c = 64'(idx_wide_c[IntMaskCountBits-1:0]);
          idx_wide_c = idx_wide_c + (IntMaskCountBits + 1)'(1);
        end
      endcase
    end
  endcase
  mask_s2_count_next_c = c_wide_c[IntMaskCountBits-1:0];
  mask_s2_index_next_c = idx_wide_c[IntMaskCountBits-1:0];

  wb_act_c = ref_mask_slice_act(
    mask_snap_v0_q,
    mask_insn_q[25],
    mask_scan_q,
    mask_sew_q,
    mask_vl_q,
    mask_vstart_q,
    dut.ms_wb_beat_q
  );
  wb_old_c = mask_snap_vd_q[64*int'(dut.ms_wb_beat_q[IntLaneBits-1:0])+:64];
  wb_bbe_c = 8'd0;
  for (int unsigned b = 0; b < 8; b++) wb_bbe_c[b] = wb_act_c[3'(b>>mask_sew_q)];
  mask_wb_we_next_c = mask_scan_q || (|wb_bbe_c);
  mask_wb_waddr_next_c =
      mask_scan_q ? mask_vd_q : (mask_vd_q + 5'(dut.ms_wb_beat_q >> IntLaneBits));
  mask_wb_wbe_next_c = (mask_scan_q ? Bytes'(8'hff) : Bytes'(wb_bbe_c)) <<
      {dut.ms_wb_beat_q[IntLaneBits-1:0], 3'b000};
  if (mask_scan_q) begin
    mask_wb_wdata_next_c = (wb_act_c & mask_ref_res_q) | (~wb_act_c & wb_old_c);
  end else if (mask_id_q) begin
    mask_wb_wdata_next_c = ref_mask_id_abs(dut.ms_wb_beat_q, mask_sew_q);
  end else begin
    mask_wb_wdata_next_c = mask_ref_res_q;
  end
end

wire red_pre_launch = (gold.state == 5'd1) && gold.reduce_op && gold.body;
wire mask_pre_launch = (gold.state == 5'd1) && (gold.mask_scan || gold.iota || gold.id_op);
wire perm_pre_launch = (gold.state == 5'd1) && (gold.permute || gold.compress);
wire [18:0] mul_occ = {mul_byp_from_txn_q, dut.gm_valid_q, dut.gm_read_q};
// Preserve instruction identity through the reference schedule translation.
// Saturation arithmetic is checked separately. Here the pulse follows a
// live fractional write with the correct SEW, never an older product.
logic mul_sat_q;
if (IntMulLanes == 8) begin : g_frac_contract
  logic [31:0] issued_q;
  always @(posedge i_clk) begin
    if (i_valid) issued_q <= word;
    if (i_rst) mul_sat_q <= 1'b0;
    else mul_sat_q <= dut.gm_valid_q[6] && dut.fractional && |(dut.mul_overflow & dut.gm_wbe_next);
  end
  always_comb begin
    if (seen) begin
      // The controller can return to IDLE with a final write pending.
      // Keep the issued word live through that write.
      p_idle_decode : assert (dut.o_idle == (dut.state == 6'd0 && !dut.o_we));
      if (!dut.o_idle) assert (dut.insn_q == issued_q);
      if (mul_txn_q) begin
        if (dut.fractional) assert (!dut.o_stream_ready);
        for (int k = 0; k < 9; k++) begin
          if ({dut.gm_valid_q, dut.gm_read_q} & (9'd1 << k))
            assert (dut.gen_smul.frac_q[k] == dut.fractional);
        end
      end
    end
  end
end else begin : g_no_frac_contract
  assign mul_sat_q = 1'b0;
end

wire mul_pre_launch = (gold.state == 5'd1) && gold.grp_mul_op && gold.body;
wire fx_mask_dest = gold.carry_op && gold.f6[0];
wire fx_decode = gold.carry_op || gold.extend_op ||
    (gold.iv && (gold.f6 inside {6'h20,6'h21,6'h22,6'h23,6'h2a,6'h2b,6'h2e,6'h2f} ||
    gold.fractional)) || (gold.mv && gold.f6 inside {6'h08,6'h09,6'h0a,6'h0b});
// Predict one read per beat, starting at the first destination register.
// The high half of that register can contain the first active element.
// The two read stages, return taps and final write follow this counter,
// independently of the executor's read, tag and write enables.
logic fx_txn_q, fx_feed_q, fx_first_q, fx_wrote_q, fx_sat_q;
logic [8:0] fx_reads_q, fx_ends_q;
logic fx_wb_q, fx_final_q;
logic [6:0] fx_beat_q;
wire [6:0] fx_first_beat = 7'(gold.first_g_raw) << IntMulBeatShift;
wire [6:0] fx_last_beat = 7'((gold.vl_q - 16'd1) >> (IntMulShiftBase - gold.sew_q));
wire fx_end = fx_beat_q == fx_last_beat;
wire fx_launch = gold.state == 1 && fx_decode;
wire [3:0] fx_tap = gold.fractional ? 4'd8 : 4'd4;
logic [VLEN-1:0] fx_mask_q;
logic [6:0] fx_index_q[10];
logic [1:0] fx_initial_q;
logic [IntMulActW-1:0] fx_act, fx_bytes, fx_act_q, fx_be_q[3:9];
logic [4:0] fx_addr_q;
logic [Bytes-1:0] fx_en_q;
logic [VLEN-1:0] fx_data_q;
// Split mask selection from the per-element checks. Each transaction
// proves the beat base and the first-read flag at the execute stage.
// Packed operations also check the selected mask against the saved copy.
wire [VLEN-1:0] ex_mask = dut.ex_q.first ? dut.i_rdata[3] : dut.mask0_q;
wire [VLEN-1:0] fx_mask = fx_initial_q[1] ? dut_rdata[3] : fx_mask_q;
wire [15:0] fx_base = 16'(fx_index_q[1]) << (IntMulShiftBase - gold.sew_q);
wire [4:0] fx_vd_exp = gold.vd + 5'(fx_index_q[9] >> IntMulBeatShift);
wire fx_upper_exp = IntMulBeatsPerReg == 2 && fx_index_q[9][0];
wire [IntMulActW-1:0] fx_be_exp = fx_be_q[9];

always_comb begin
  for (int e = 0; e < IntMulActW; e++) begin
    logic [15:0] idx;
    idx = dut.ex_q.base + 16'(e);
    fx_act[e] = (e << gold.sew_q) < IntMulActW && idx >= gold.vstart_q &&
        idx < gold.vl_q && (gold.carry_op || gold.insn_q[25] || ex_mask[IntMaskBits'(idx)]);
  end
  for (int b = 0; b < IntMulActW; b++) fx_bytes[b] = fx_act_q[b>>gold.sew_q];
end

always @(posedge i_clk) begin
  if (i_rst) begin
    fx_txn_q <= 0;
    fx_feed_q <= 0;
    fx_reads_q <= 0;
    fx_ends_q <= 0;
    fx_wb_q <= 0;
    fx_final_q <= 0;
    fx_wrote_q <= 0;
    fx_sat_q <= 0;
  end else begin
    if (gold.state == 1) fx_txn_q <= fx_decode;
    else if (gold.o_idle && dut.o_idle) fx_txn_q <= 0;
    if (fx_launch) begin
      fx_feed_q  <= gold.body;
      fx_beat_q  <= fx_first_beat;
      fx_first_q <= 1;
    end else if (fx_feed_q) begin
      fx_feed_q  <= !fx_end;
      fx_beat_q  <= fx_beat_q + 7'd1;
      fx_first_q <= 0;
    end
    fx_reads_q <= {fx_reads_q[7:5], fx_reads_q[4] && gold.fractional, fx_reads_q[3:0], fx_feed_q};
    fx_ends_q <= {fx_ends_q[7:0], fx_feed_q && fx_end};
    fx_wb_q <= fx_reads_q[fx_tap];
    fx_final_q <= fx_ends_q[fx_tap];
    fx_wrote_q <= fx_wb_q && (fx_mask_dest ? fx_final_q : gold.extend_op || (|fx_be_exp));
    // Arithmetic is checked separately. Qualify its saturation per byte
    // with the independently reconstructed mask, including inactive beats.
    fx_sat_q <= fx_wb_q && (|(fx_be_exp & dut.fx_sat));
  end
  fx_initial_q <= {fx_initial_q[0], fx_first_q};
  if (fx_reads_q[1] && fx_initial_q[1]) fx_mask_q <= dut_rdata[3];
  fx_index_q[0] <= fx_beat_q;
  for (int k = 1; k <= 8; k++) fx_index_q[k] <= fx_index_q[k-1];
  fx_index_q[9] <= fx_index_q[fx_tap];
  fx_act_q <= fx_act;
  fx_be_q[3] <= fx_bytes;
  for (int k = 4; k <= 8; k++) fx_be_q[k] <= fx_be_q[k-1];
  fx_be_q[9] <= fx_be_q[fx_tap];
  // vec_fixed_packed checks the mask accumulator independently. Here
  // also check that just the last beat commits its data and enables.
  fx_addr_q <= fx_mask_dest ? gold.vd : fx_vd_exp;
  fx_en_q <= fx_mask_dest ? dut.cm_be_q : Bytes'(fx_be_exp) << (fx_upper_exp ? IntMulActW : 0);
  fx_data_q <= fx_mask_dest ? dut.cm_data_q : {IntMulBeatsPerReg{dut.fx_result}};
end

// Conservative clocks to idle. The serial reference spends at least
// eleven per element from ADDRESS to ADDRESS. Count its shortest path
// including the final empty address check. Allow the packed executor a
// trailing write even if its last beat is completely masked.
logic [15:0] fx_gold_rem, fx_dut_rem;
always_comb begin
  case (gold.state)
    2, 3, 4: fx_gold_rem = (gold.idx_q >= gold.limit_q ? 16'd5 : 16'd16) - 16'(gold.state);
    5, 6, 7, 8, 9: fx_gold_rem = 16'd16 - 16'(gold.state);
    14, 15: fx_gold_rem = 16'd20 - 16'(gold.state);
    16, 17, 18, 19, 20, 21: fx_gold_rem = 16'd23 - 16'(gold.state);
    default: fx_gold_rem = 0;
  endcase
  if (gold.state != 0 && gold.idx_q < gold.limit_q)
    fx_gold_rem += 16'd11 * (gold.limit_q - gold.idx_q - 16'd1);
  fx_dut_rem = fx_wrote_q ? 16'd1 : 16'd0;
  if (fx_wb_q && fx_final_q) fx_dut_rem = 16'd2;
  for (int k = 0; k < 9; k++)
  if (fx_reads_q[k] && fx_ends_q[k]) fx_dut_rem = (gold.fractional ? 16'd11 : 16'd7) - 16'(k);
  if (fx_feed_q) fx_dut_rem = 16'(fx_last_beat - fx_beat_q) + (gold.fractional ? 16'd12 : 16'd8);
end
wire div_pre_launch = (gold.state == 5'd1) && gold.divide_op;
wire gold_div_done_next = gold.state == 5'd0 || (gold.state == 5'd4 && gold.idx_q >= gold.limit_q);
wire dut_div_done_next = (dut.state == 6'd0) ||
    (dut.state == 6'd36 && dut.div_g_q == div_last_g_q) ||
    (dut.state == 6'd34 && dut.div_snap_pending == '0 && dut.div_g_q == div_last_g_q);
wire red_mode = red_pre_launch || red_txn_q;

always @(posedge i_clk) begin
  if (i_rst) begin
    int_stream_seen <= 1'b0;
    red_txn_q <= 1'b0;
    red_insn_q <= 32'd0;
    red_sew_q <= 2'd0;
    red_lmul_q <= 3'd0;
    red_vl_q <= 16'd0;
    red_vstart_q <= 16'd0;
    red_vd_exp_q <= 5'd0;
    red_vs1_exp_q <= 5'd0;
    red_vs2_exp_q <= 5'd0;
    red_be_exp_q <= '0;
    red_wide_exp_q <= 1'b0;
    red_op_exp_q <= vec_pkg::VR_SUM;
    red_txn_val_q <= 64'd0;
    red_dut_wrote_q <= 1'b0;
    red_dut_waddr_q <= 5'd0;
    red_dut_wbe_q <= '0;
    red_dut_wdata_q <= '0;
    red_r1_beat_q <= 7'd0;
    red_ex_beat_q <= 7'd0;
    mask_txn_q <= 1'b0;
    mask_empty_q <= 1'b0;
    mask_scan_q <= 1'b0;
    mask_id_q <= 1'b0;
    mask_insn_q <= 32'd0;
    mask_sew_q <= 2'd0;
    mask_lmul_q <= 3'd0;
    mask_vl_q <= 16'd0;
    mask_vstart_q <= 16'd0;
    mask_vd_q <= 5'd0;
    mask_vs2_q <= 5'd0;
    mask_op_exp_q <= vec_pkg::VK_SBF;
    mask_start_beat_q <= 6'd0;
    mask_last_beat_q <= 6'd0;
    mask_snap_done_q <= 1'b0;
    mask_carry_valid_q <= 1'b0;
    mask_wb_all_done_q <= 1'b0;
    mask_snap_vs2_q <= '0;
    mask_snap_v0_q <= '0;
    mask_snap_vd_q <= '0;
    mask_ref_found_q <= 1'b0;
    mask_ref_count_q <= '0;
    mask_ref_index_q <= '0;
    mask_ref_res_q <= 64'd0;
    mask_exp_we_q <= 1'b0;
    mask_exp_waddr_q <= 5'd0;
    mask_exp_wbe_q <= '0;
    mask_exp_wdata_q <= 64'd0;
    perm_txn_q <= 1'b0;
    perm_empty_q <= 1'b0;
    perm_ga_single_q <= 1'b0;
    perm_insn_q <= 32'd0;
    perm_sew_q <= 2'd0;
    perm_lmul_q <= 3'd0;
    perm_vl_q <= 16'd0;
    perm_vstart_q <= 16'd0;
    perm_vlmax_q <= '0;
    perm_scalar_q <= 64'd0;
    perm_vd_q <= 5'd0;
    perm_vs1_q <= 5'd0;
    perm_vs2_q <= 5'd0;
    perm_first_g_q <= 3'd0;
    perm_last_g_q <= 3'd0;
    perm_start_g_q <= 3'd0;
    perm_end_g_q <= 3'd0;
    perm_exp_sl_g_q <= 3'd0;
    perm_v0_cap_q <= 1'b0;
    perm_vs2_cap_q <= 1'b0;
    perm_wb_done_q <= 1'b0;
    perm_snap_v0_q <= '0;
    perm_snap_vs2_q <= '0;
    perm_snap_vs1_q <= '0;
    perm_sl_lo_q <= '0;
    perm_sl_hi_q <= '0;
    perm_ga_sc_val_q <= 64'd0;
    perm_ga_g3_valid_q <= 1'b0;
    perm_ga_g4_valid_q <= 1'b0;
    perm_ga_g5_valid_q <= 1'b0;
    perm_ga_g3_byte_q <= '0;
    perm_ga_g4_byte_q <= '0;
    perm_ga_g5_byte_q <= '0;
    perm_ga_g3_reg_q <= 5'd0;
    perm_cp_buf_q <= '0;
    perm_cp_be_q <= '0;
    perm_cp_out_q <= 16'd0;
    perm_exp_we_q <= 1'b0;
    perm_exp_waddr_q <= 5'd0;
    perm_exp_wbe_q <= '0;
    perm_exp_wdata_q <= '0;
    mul_txn_q <= 1'b0;
    mul_wide_q <= 1'b0;
    mul_mac_q <= 1'b0;
    mul_swap_ab_q <= 1'b0;
    mul_swap_ac_q <= 1'b0;
    mul_scalar_b_q <= 1'b0;
    mul_offset_q <= 1'b0;
    mul_insn_q <= 32'd0;
    mul_sew_q <= 2'd0;
    mul_lmul_q <= 3'd0;
    mul_vl_q <= 16'd0;
    mul_vstart_q <= 16'd0;
    mul_scalar_q <= 64'd0;
    mul_vd_q <= 5'd0;
    mul_vs1_q <= 5'd0;
    mul_vs2_q <= 5'd0;
    mul_op_q <= vec_pkg::VM_MUL;
    mul_start_beat_q <= 7'd0;
    mul_last_beat_q <= 7'd0;
    mul_g_start_beat_q <= 7'd0;
    mul_g_last_beat_q <= 7'd0;
    mul_r1_beat_q <= 7'd0;
    mul_ex_beat_q <= 7'd0;
    for (int i = 0; i < 7; i++) mul_tag_beat_q[i] <= 7'd0;
    for (int i = 0; i < 10; i++) mul_byp_beat_q[i] <= 7'd0;
    mul_byp_from_txn_q <= 10'd0;
    mul_byp_clean_q <= 4'd0;
    div_txn_q <= 1'b0;
    div_empty_q <= 1'b0;
    div_v0_cap_q <= 1'b0;
    div_insn_q <= 32'd0;
    div_sew_q <= 2'd0;
    div_lmul_q <= 3'd0;
    div_vl_q <= 16'd0;
    div_vstart_q <= 16'd0;
    div_vd_q <= 5'd0;
    div_vs1_q <= 5'd0;
    div_vs2_q <= 5'd0;
    div_first_g_q <= 3'd0;
    div_last_g_q <= 3'd0;
    div_vstart_elo_q <= '0;
    div_vlm1_elo_q <= '0;
    div_pend_lo_q <= '0;
  end else begin
    if (gold.accept) begin
      perm_insn_q <= word;
      int_stream_seen <= 1'b0;
    end else if (gold.gm_read_q[1] && gold.ex_q.first) begin
      int_stream_seen <= 1'b1;
    end

    red_r1_beat_q <= dut.rd_beat_q;
    red_ex_beat_q <= red_r1_beat_q;

    if (red_pre_launch) begin
      red_txn_q <= 1'b1;
      red_insn_q <= gold.insn_q;
      red_sew_q <= gold.sew_q;
      red_lmul_q <= gold.lmul_q;
      red_vl_q <= gold.vl_q;
      red_vstart_q <= gold.vstart_q;
      red_vd_exp_q <= gold.raddr_q[2];
      red_vs1_exp_q <= gold.raddr_q[1];
      red_vs2_exp_q <= gold.raddr_q[0];
      red_be_exp_q <= Bytes'((8'd1 << (4'd1 << (gold.sew_q + 2'(gold.wide_reduce)))) - 8'd1);
      red_wide_exp_q <= gold.wide_reduce;
      red_op_exp_q <= gold.rd.red_op;
      red_txn_val_q <= eng_cl_val;
      red_dut_wrote_q <= 1'b0;
      red_dut_waddr_q <= 5'd0;
      red_dut_wbe_q <= '0;
      red_dut_wdata_q <= '0;
    end else if (red_txn_q) begin
      if (dut.we_q) begin
        red_dut_wrote_q <= 1'b1;
        red_dut_waddr_q <= dut.waddr_q;
        red_dut_wbe_q   <= dut.wbe_q;
        red_dut_wdata_q <= dut.wdata_q[63:0];
      end
      if (gold.state == 5'd0 && gold.we_q) begin
        red_txn_q <= 1'b0;
        red_dut_wrote_q <= 1'b0;
      end
    end

    if (mask_pre_launch) begin
      mask_txn_q <= 1'b1;
      mask_empty_q <= !gold.body;
      mask_scan_q <= gold.mask_scan;
      mask_id_q <= gold.id_op;
      mask_insn_q <= gold.insn_q;
      mask_sew_q <= gold.sew_q;
      mask_lmul_q <= gold.lmul_q;
      mask_vl_q <= gold.vl_q;
      mask_vstart_q <= gold.vstart_q;
      mask_vd_q <= gold.raddr_q[2];
      mask_vs2_q <= gold.raddr_q[0];
      mask_op_exp_q <= gold.mask_op;
      mask_start_beat_q <= dut.ms_start_beat_d;
      mask_last_beat_q <= dut.ms_end_beat_d;
      mask_snap_done_q <= 1'b0;
      mask_carry_valid_q <= 1'b0;
      mask_wb_all_done_q <= !gold.body;
      mask_ref_found_q <= 1'b0;
      mask_ref_count_q <= '0;
      mask_ref_index_q <= '0;
      mask_ref_res_q <= 64'd0;
      mask_exp_we_q <= 1'b0;
      mask_exp_waddr_q <= 5'd0;
      mask_exp_wbe_q <= '0;
      mask_exp_wdata_q <= 64'd0;
    end else if (mask_txn_q) begin
      if (!mask_empty_q && dut.state == 6'd3) begin
        // Independently capture age-2 VRF inputs directly from dut_rdata at SNAP.
        mask_snap_done_q <= 1'b1;
        mask_snap_vs2_q  <= dut_rdata[0];
        mask_snap_vd_q   <= dut_rdata[2];
        mask_snap_v0_q   <= dut_rdata[3];
      end
      if (!mask_empty_q && (dut.state == 6'd30 || dut.state == 6'd31) && dut.u_mask.s1_valid) begin
        mask_carry_valid_q <= 1'b1;
        mask_ref_found_q   <= mask_s2_found_next_c;
        mask_ref_count_q   <= mask_s2_count_next_c;
        mask_ref_index_q   <= mask_s2_index_next_c;
        mask_ref_res_q     <= mask_s2_res_next_c;
      end
      if (!mask_empty_q && (dut.state == 6'd30 || dut.state == 6'd31) && dut.u_mask.o_valid) begin
        mask_exp_we_q    <= mask_wb_we_next_c;
        mask_exp_waddr_q <= mask_wb_waddr_next_c;
        mask_exp_wbe_q   <= mask_wb_wbe_next_c;
        mask_exp_wdata_q <= mask_wb_wdata_next_c;
        if (dut.ms_wb_beat_q == mask_last_beat_q) mask_wb_all_done_q <= 1'b1;
      end else begin
        mask_exp_we_q <= 1'b0;
      end
      if (gold.state == 5'd4 && gold.idx_q >= gold.limit_q) begin
        mask_txn_q <= 1'b0;
        mask_exp_we_q <= 1'b0;
      end
    end

    if (perm_pre_launch) begin
      perm_txn_q <= 1'b1;
      perm_empty_q <= !gold.body;
      perm_ga_single_q <= (gold.lmul_q == 3'd0) || gold.lmul_q[2];
      perm_sew_q <= gold.sew_q;
      perm_lmul_q <= gold.lmul_q;
      perm_vl_q <= gold.vl_q;
      perm_vstart_q <= gold.vstart_q;
      perm_vlmax_q <= gold.vlmax_q;
      perm_scalar_q <= gold.scalar_q;
      perm_vd_q <= gold.raddr_q[2];
      perm_vs1_q <= gold.raddr_q[1];
      perm_vs2_q <= gold.raddr_q[0];
      perm_first_g_q <= gold.first_g_raw[2:0];
      perm_last_g_q <= gold.last_g_raw[2:0];
      perm_start_g_q <= perm_sl_up ? gold.last_g_raw[2:0] : gold.first_g_raw[2:0];
      perm_end_g_q <= perm_sl_up ? gold.first_g_raw[2:0] : gold.last_g_raw[2:0];
      perm_exp_sl_g_q <= perm_sl_up ? gold.last_g_raw[2:0] : gold.first_g_raw[2:0];
      perm_v0_cap_q <= 1'b0;
      perm_vs2_cap_q <= 1'b0;
      perm_wb_done_q <= !gold.body;
      perm_ga_sc_val_q <= 64'd0;
      perm_ga_g3_valid_q <= 1'b0;
      perm_ga_g4_valid_q <= 1'b0;
      perm_ga_g5_valid_q <= 1'b0;
      perm_ga_g3_byte_q <= '0;
      perm_ga_g4_byte_q <= '0;
      perm_ga_g5_byte_q <= '0;
      perm_ga_g3_reg_q <= 5'd0;
      perm_cp_buf_q <= '0;
      perm_cp_be_q <= '0;
      perm_cp_out_q <= 16'd0;
      perm_exp_we_q <= 1'b0;
      perm_exp_waddr_q <= 5'd0;
      perm_exp_wbe_q <= '0;
      perm_exp_wdata_q <= '0;
    end else if (perm_txn_q) begin
      perm_exp_we_q <= 1'b0;
      if (!perm_empty_q) begin
        if (perm_slide && dut.state == 6'd22) begin
          if (dut.sl_rd_v_q[0] && dut.sl_cap_v0_q) begin
            perm_v0_cap_q  <= 1'b1;
            perm_snap_v0_q <= dut_rdata[3];
          end
          if (dut.sl_rd_v_q[1]) begin
            perm_sl_lo_q <= dut_rdata[0];
            perm_sl_hi_q <= dut_rdata[1];
          end
          if (dut.sl_s1_v_q) begin
            perm_exp_we_q    <= |perm_sl_s1_wbe_c;
            perm_exp_waddr_q <= perm_vd_q + {2'b00, perm_exp_sl_g_q};
            perm_exp_wbe_q   <= perm_sl_s1_wbe_c;
            perm_exp_wdata_q <= perm_sl_wb_wdata_c;
            if (perm_exp_sl_g_q == perm_end_g_q) perm_wb_done_q <= 1'b1;
            else
              perm_exp_sl_g_q <= perm_sl_up ? (perm_exp_sl_g_q - 3'd1) : (perm_exp_sl_g_q + 3'd1);
          end
        end else if (perm_gather && perm_ga_sc && dut.state == 6'd23 && !dut.ga_done_q) begin
          if (dut.ga_sc_phase_q == 2'd1) begin
            perm_v0_cap_q  <= 1'b1;
            perm_snap_v0_q <= dut_rdata[3];
          end else if (dut.ga_sc_phase_q == 2'd2) begin
            perm_vs2_cap_q <= 1'b1;
            perm_ga_sc_val_q <= (perm_scalar_q < 64'(perm_vlmax_q)) ? ref_perm_elem64(
                dut_rdata[0], IntByteBits'(perm_scalar_q[IntByteBits-1:0] << perm_sew_q), perm_sew_q
            ) : 64'd0;
          end else if (dut.ga_sc_phase_q == 2'd3) begin
            perm_exp_we_q    <= |perm_ga_sc_wbe_c;
            perm_exp_waddr_q <= perm_vd_q + {2'b00, perm_exp_sl_g_q};
            perm_exp_wbe_q   <= perm_ga_sc_wbe_c;
            perm_exp_wdata_q <= ref_perm_rep(perm_ga_sc_val_q, perm_sew_q);
            if (perm_exp_sl_g_q == perm_last_g_q) perm_wb_done_q <= 1'b1;
            else perm_exp_sl_g_q <= perm_exp_sl_g_q + 3'd1;
          end
        end else if (perm_gather && !perm_ga_sc && dut.state == 6'd23 && !dut.ga_done_q) begin
          if (dut.ga_r1_v_q && dut.ga_cap_q) begin
            perm_v0_cap_q   <= 1'b1;
            perm_snap_v0_q  <= dut_rdata[3];
            perm_snap_vs2_q <= dut_rdata[0];
          end
          if (dut.ga_ex_v_q) begin
            perm_ga_g3_valid_q <= perm_ga_ex_val_c < 64'(perm_vlmax_q);
            perm_ga_g3_byte_q <= IntByteBits'(perm_ga_ex_val_c[IntByteBits-1:0] << perm_sew_q);
            perm_ga_g3_reg_q   <= perm_vs2_q +
                5'((perm_ga_ex_val_c[IntMaskBits-1:0] << perm_sew_q) >> IntByteBits);
          end
          if (!perm_ga_single_q && dut.ga_g3_v_q) begin
            perm_ga_g4_valid_q <= perm_ga_g3_valid_q;
            perm_ga_g4_byte_q  <= perm_ga_g3_byte_q;
          end
          if (!perm_ga_single_q && dut.ga_g4_v_q) begin
            perm_ga_g5_valid_q <= perm_ga_g4_valid_q;
            perm_ga_g5_byte_q  <= perm_ga_g4_byte_q;
          end
          if (perm_ga_wb_v_c) begin
            perm_exp_we_q    <= perm_ga_wb_act_c;
            perm_exp_waddr_q <= perm_ga_wb_waddr_c;
            perm_exp_wbe_q   <= perm_ga_wb_wbe_c;
            perm_exp_wdata_q <= perm_ga_wb_wdata_c;
            if (perm_ga_wb_last_c) perm_wb_done_q <= 1'b1;
          end
        end else if (perm_compress && dut.state == 6'd26) begin
          if (dut.cp_r1_v_q && dut.cp_cap_q) begin
            perm_v0_cap_q   <= 1'b1;
            perm_snap_vs1_q <= dut_rdata[1];
            perm_snap_v0_q  <= dut_rdata[3];
          end
          if (dut.cp_ex_v_q) begin
            if (perm_cp_full_c || perm_cp_last_c) begin
              perm_exp_we_q    <= |perm_cp_next_be_c;
              perm_exp_waddr_q <= perm_cp_waddr_c;
              perm_exp_wbe_q   <= perm_cp_next_be_c;
              perm_exp_wdata_q <= perm_cp_next_buf_c;
              perm_cp_be_q     <= '0;
              if (perm_cp_last_c) perm_wb_done_q <= 1'b1;
            end else begin
              perm_cp_be_q  <= perm_cp_next_be_c;
              perm_cp_buf_q <= perm_cp_next_buf_c;
            end
            if (perm_cp_m1_c) perm_cp_out_q <= perm_cp_out_q + 16'd1;
          end
        end
      end
      if (gold.state == 5'd4 && gold.idx_q >= gold.limit_q) begin
        perm_txn_q    <= 1'b0;
        perm_exp_we_q <= 1'b0;
      end
    end

    mul_r1_beat_q <= dut.rd_beat_q;
    mul_ex_beat_q <= mul_r1_beat_q;
    mul_tag_beat_q[0] <= mul_ex_beat_q;
    for (int i = 1; i < 7; i++) mul_tag_beat_q[i] <= mul_tag_beat_q[i-1];
    mul_byp_beat_q[0] <= mul_tag_beat_q[6];
    for (int i = 1; i < 10; i++) mul_byp_beat_q[i] <= mul_byp_beat_q[i-1];

    if (mul_pre_launch) begin
      mul_txn_q <= 1'b1;
      mul_wide_q <= gold.wide_mul;
      mul_mac_q <= gold.wide_mac;
      // vwmaccsu swaps the signed operand (vs1 for VV, rs1 for
      // VX) into the first multiplier port. vwmaccus requires VX.
      mul_swap_ab_q <= gold.wide_mul && (gold.f6 == 6'h3f);
      mul_swap_ac_q <= (gold.f6 == 6'h29) || (gold.f6 == 6'h2b);
      mul_scalar_b_q <= gold.use_scalar;
      mul_offset_q <= gold.offset_start;
      mul_insn_q <= dut.insn_q;
      mul_sew_q <= gold.sew_q;
      mul_lmul_q <= gold.lmul_q;
      mul_vl_q <= gold.vl_q;
      mul_vstart_q <= gold.vstart_q;
      mul_scalar_q <= gold.scalar_q;
      mul_vd_q <= gold.vd;
      mul_vs1_q <= gold.vs1;
      mul_vs2_q <= gold.vs2;
      mul_op_q <= gold.rd.mul_op;
      mul_start_beat_q <= gold.wide_mul ? (7'(gold.first_g_raw) << IntWideSrcShift) :
          (7'(gold.first_g_raw) << IntMulBeatShift);
      mul_last_beat_q <= dut.last_beat;
      mul_g_start_beat_q <= 7'(gold.first_g_raw) << IntLaneBits;
      mul_g_last_beat_q <= gold.last_beat;
      mul_byp_from_txn_q <= 10'd0;
      mul_byp_clean_q <= 4'd3;
    end else if (mul_txn_q) begin
      mul_byp_from_txn_q <= {mul_byp_from_txn_q[8:0], dut.gm_valid_q[6]};
      if (mul_byp_clean_q < 4'd10) mul_byp_clean_q <= mul_byp_clean_q + 4'd1;
      if (gold.state == 5'd0 && gold.we_q) begin
        mul_txn_q <= 1'b0;
        mul_byp_from_txn_q <= 10'd0;
      end
    end

    if (div_pre_launch) begin
      div_txn_q <= 1'b1;
      div_empty_q <= !gold.body;
      div_v0_cap_q <= 1'b0;
      div_insn_q <= gold.insn_q;
      div_sew_q <= gold.sew_q;
      div_lmul_q <= gold.lmul_q;
      div_vl_q <= gold.vl_q;
      div_vstart_q <= gold.vstart_q;
      div_vd_q <= gold.vd;
      div_vs1_q <= gold.vs1;
      div_vs2_q <= gold.vs2;
      div_first_g_q <= gold.first_g_raw[2:0];
      div_last_g_q <= gold.last_g_raw[2:0];
      div_vstart_elo_q <= dut.div_vstart_elo_d;
      div_vlm1_elo_q <= dut.div_vlm1_elo_d;
      div_pend_lo_q <= '0;
    end else if (div_txn_q) begin
      if (!div_empty_q && (dut.state == 6'd34)) begin
        div_pend_lo_q <= (dut.div_g_q == div_first_g_q) ? {1'b0, div_vstart_elo_q} : '0;
        if (dut.div_cap_v0_q) begin
          div_v0_cap_q <= 1'b1;
        end
      end else if (!div_empty_q && (dut.state == 6'd35) && dut.div_issue_fire) begin
        div_pend_lo_q <= {1'b0, dut.div_pend_elem} + (IntByteBits + 1)'(1);
      end
      if (gold_div_done_next && dut_div_done_next) begin
        div_txn_q <= 1'b0;
      end
    end
  end
end

// ---------------------------------------------------------------------------
// 2. Leaf & combinational congruence contract wires (connect -nomap in .sby)
// ---------------------------------------------------------------------------
wire int_mul_ret_eq = !mul_txn_q && gold.mul_ovalid && dut.mul_ovalid;
(* keep *) wire [191:0] int_mul_gold = eng_mul_val;
(* keep *) wire [191:0] int_mul_dut = int_mul_ret_eq ? eng_mul_val : eng_mul_other;
(* keep *) wire [191:0] int_mul1_dut = eng_lane_val[191:0];
(* keep *) wire [191:0] int_mul2_dut = eng_lane_val[383:192];
(* keep *) wire [191:0] int_mul3_dut = eng_lane_val[575:384];
(* keep *) wire [191:0] int_mul4_dut = eng_lane_val[767:576];
(* keep *) wire [191:0] int_mul5_dut = eng_lane_other[383:192];
(* keep *) wire [191:0] int_mul6_dut = eng_lane_other[575:384];
(* keep *) wire [191:0] int_mul7_dut = eng_lane_other[767:576];
// Only the gold vec_mask_unit's result is cut. Gold feeds that unit one
// element at SEW64. The DUT's packed vec_mask_unit remains concrete.
(* keep *) wire [63:0] int_mask_gold = misc_value[63:0];
// Share red_txn_val_q ONLY on gold's and dut's respective final reduction
// return edges during an active reduction transaction; otherwise independent.
// The concrete dut.u_red datapath (se -> s1 -> s2 -> s3 -> s4 -> acc_cut) is
// simultaneously proved stage-by-stage against the RVV 1.0 reference below.
(* keep *)
wire [63:0] int_red_gold =
    (red_txn_q && gold.red_valid && gold.red_last_sr_q[5]) ? red_txn_val_q : estimate_value[63:0];
(* keep *) wire [63:0] int_red_dut =
    (red_txn_q && dut.red_valid && dut.red_last_sr_q[0]) ? red_txn_val_q : f2i_value[63:0];
(* keep *) wire [64:0] int_fix_gold = i2f_value[64:0];
(* keep *) wire [63:0] int_div_gold = fd_value[63:0];
(* keep *) wire [63:0] int_div_dut = eng_div_other;
(* keep *) wire [63:0] int_div1_dut = eng_lane_other[63:0];
(* keep *) wire [63:0] int_div2_dut = eng_lane_other[127:64];
(* keep *) wire [63:0] int_div3_dut = eng_lane_other[191:128];
// Abstract pool data replication, mask selection and element enables.
// The separate arithmetic check does not connect a result to its byte
// position in a pool write.
(* keep *) wire [VLEN-1:0] int_div_wbrep_dut = eng_int_wdata_other;
(* keep *) wire [Bytes-1:0] int_div_gmask_dut = eng_int_wbe_other;
(* keep *) wire [Bytes-1:0] int_div_wbbe_dut = (|eng_cr_wbe_other) ? eng_cr_wbe_other : Bytes'(1);

// Only mask logical writes share this merge. Keep the source and
// destination offsets concrete for element extraction and byte alignment.
wire int_ml_eq = (gold.state == 5'd29) && (dut.state == 6'd29);
(* keep *) wire [63:0] int_ml_merged_gold = eng_cl_val;
(* keep *) wire [63:0] int_ml_merged_dut = int_ml_eq ? eng_cl_val : eng_cl_other;

// ---------------------------------------------------------------------------
// 3. Leaf pipeline valid vectors (generate-scoped for u_red and gen_mul)
// ---------------------------------------------------------------------------
wire [4:0] ist = gold.state;
wire [31:0] mapped_insn = mul_ref_word(dut.insn_q);
wire insert_txn = gold.scalar_move && ist >= 5'd2 && ist <= 5'd21;
wire insert_live = gold.vstart_q == 0 && gold.vl_q != 0;
wire [Bytes-1:0] insert_be = (Bytes'(1) << (4'd1 << gold.sew_q)) - Bytes'(1);
wire [6:0] g_mul_v = {
  gold.u_mul.o_valid,
  gold.u_mul.s2_valid,
  gold.u_mul.pv[2],
  gold.u_mul.pv[1],
  gold.u_mul.pv[0],
  gold.u_mul.sa_valid,
  gold.u_mul.s0_valid
};
wire [6:0] d_mul_v = {
  dut.u_mul.o_valid,
  dut.u_mul.s2_valid,
  dut.u_mul.pv[2],
  dut.u_mul.pv[1],
  dut.u_mul.pv[0],
  dut.u_mul.sa_valid,
  dut.u_mul.s0_valid
};
logic [IntMulLanes-1:0][6:0] d_mul_v_all;
assign d_mul_v_all[0] = d_mul_v;
for (genvar l = 1; l < IntMulLanes; l++) begin : g_dmul_v
  assign d_mul_v_all[l] = {
    dut.gen_mul[l].u_mul.o_valid,
    dut.gen_mul[l].u_mul.s2_valid,
    dut.gen_mul[l].u_mul.pv[2],
    dut.gen_mul[l].u_mul.pv[1],
    dut.gen_mul[l].u_mul.pv[0],
    dut.gen_mul[l].u_mul.sa_valid,
    dut.gen_mul[l].u_mul.s0_valid
  };
end
wire [5:0] g_red_v = {
  gold.u_red.o_valid,
  gold.u_red.gen_l1.s3_valid,
  gold.u_red.gen_l1.s2_valid,
  gold.u_red.gen_l1.s1_valid,
  gold.u_red.gen_l1.se_valid,
  gold.u_red.gen_l1.s0_valid
};
logic [5:0] d_red_v;
if (IntRedLanes == 2) begin : g_dred_v2
  assign d_red_v = {
    dut.u_red.o_valid,
    dut.u_red.gen_l2.s4_valid,
    dut.u_red.gen_l2.s3_valid,
    dut.u_red.gen_l2.s2_valid,
    dut.u_red.gen_l2.s1_valid,
    dut.u_red.gen_l2.se_valid
  };
end else begin : g_dred_v4
  assign d_red_v = {
    dut.u_red.o_valid,
    dut.u_red.gen_l4.s4_valid,
    dut.u_red.gen_l4.s3_valid,
    dut.u_red.gen_l4.s2_valid,
    dut.u_red.gen_l4.s1_valid,
    dut.u_red.gen_l4.se_valid
  };
end
wire [4:0] g_fix_v = {
  gold.u_fixed.o_valid, gold.u_fixed.v3, gold.u_fixed.v2, gold.u_fixed.v1, gold.u_fixed.v0
};
wire [2:0] g_msk_v = {gold.u_mask.o_valid, gold.u_mask.s1_valid, gold.u_mask.s0_valid};
wire [2:0] d_msk_v = {dut.u_mask.o_valid, dut.u_mask.s1_valid, dut.u_mask.s0_valid};
logic [3:0] d_div_busy, d_div_oval, d_div_ival, d_div_pow2;
logic [3:0][2:0] d_div_state;
logic [3:0][4:0] d_div_steps;
assign d_div_busy[0]  = dut.u_div.busy_q;
assign d_div_oval[0]  = dut.u_div.o_valid;
assign d_div_ival[0]  = dut.u_div.i_valid;
assign d_div_state[0] = dut.u_div.state_q;
assign d_div_steps[0] = dut.u_div.steps_left_q;
assign d_div_pow2[0]  = dut.u_div.pow2_q;
for (genvar dk = 1; dk < 4; dk++) begin : g_div_obs
  assign d_div_busy[dk]  = dut.gen_div[dk].u_div.busy_q;
  assign d_div_oval[dk]  = dut.gen_div[dk].u_div.o_valid;
  assign d_div_ival[dk]  = dut.gen_div[dk].u_div.i_valid;
  assign d_div_state[dk] = dut.gen_div[dk].u_div.state_q;
  assign d_div_steps[dk] = dut.gen_div[dk].u_div.steps_left_q;
  assign d_div_pow2[dk]  = dut.gen_div[dk].u_div.pow2_q;
end

// Exact remaining cycles until final_read_q shifts out to 0 during red_txn_q.
logic [7:0] g_red_rem_end, d_red_rem_end;
always_comb begin
  g_red_rem_end = 8'd0;
  if (gold.state == 5'd27) begin
    g_red_rem_end = 8'(gold.rd_last_q - gold.rd_beat_q) + 8'd10;
  end else begin
    for (int k = 0; k < 9; k++) begin
      if (gold.final_read_q[k]) g_red_rem_end = 8'(9 - k);
    end
  end

  d_red_rem_end = 8'd0;
  if (dut.state == 6'd27) begin
    d_red_rem_end = 8'(dut.rd_last_q - dut.rd_beat_q) + 8'd10;
  end else begin
    for (int k = 0; k < 9; k++) begin
      if (dut.final_read_q[k]) d_red_rem_end = 8'(9 - k);
    end
  end
end

// Exact remaining cycles until gold o_idle, and sound upper bound for dut
// (dut may return one cycle earlier when a masked-off final iota/ID beat
// suppresses we_q).
logic [15:0] g_ms_rem, d_ms_rem, g_ms_rem_e;
always_comb begin
  g_ms_rem_e = (gold.limit_q > gold.idx_q) ? (gold.limit_q - gold.idx_q) : 16'd0;
  g_ms_rem   = 16'd0;
  if (mask_empty_q) begin
    case (gold.state)
      5'd2: g_ms_rem = 16'd3;
      5'd3: g_ms_rem = 16'd2;
      5'd4: g_ms_rem = 16'd1;
      default: g_ms_rem = 16'd0;
    endcase
  end else begin
    case (gold.state)
      5'd2: g_ms_rem = (g_ms_rem_e * 16'd13) + 16'd3;
      5'd3: g_ms_rem = (g_ms_rem_e * 16'd13) + 16'd2;
      5'd4: g_ms_rem = (g_ms_rem_e == 16'd0) ? 16'd1 : ((g_ms_rem_e * 16'd13) + 16'd1);
      5'd5: g_ms_rem = g_ms_rem_e * 16'd13;
      5'd6: g_ms_rem = (g_ms_rem_e * 16'd13) - 16'd1;
      5'd7: g_ms_rem = (g_ms_rem_e * 16'd13) - 16'd2;
      5'd8: g_ms_rem = (g_ms_rem_e * 16'd13) - 16'd3;
      5'd9: g_ms_rem = (g_ms_rem_e * 16'd13) - 16'd4;
      5'd14: g_ms_rem = (g_ms_rem_e * 16'd13) - 16'd5;
      5'd15: g_ms_rem = (g_ms_rem_e * 16'd13) - (g_msk_v[0] ? 16'd6 : g_msk_v[1] ? 16'd7 : 16'd8);
      5'd19: g_ms_rem = (g_ms_rem_e * 16'd13) - 16'd9;
      5'd20: g_ms_rem = (g_ms_rem_e * 16'd13) - 16'd10;
      5'd21: g_ms_rem = (g_ms_rem_e * 16'd13) - 16'd11;
      default: g_ms_rem = 16'd0;
    endcase
  end

  d_ms_rem = 16'd0;
  if (!mask_empty_q) begin
    case (dut.state)
      6'd2: d_ms_rem = 16'(dut.ms_last_beat_q - dut.ms_start_beat_q) + 16'd7;
      6'd3: d_ms_rem = 16'(dut.ms_last_beat_q - dut.ms_start_beat_q) + 16'd6;
      6'd30: d_ms_rem = 16'(dut.ms_last_beat_q - dut.ms_beat_q) + 16'd5;
      6'd31: d_ms_rem = d_msk_v[0] ? 16'd4 : d_msk_v[1] ? 16'd3 : 16'd2;
      6'd0: d_ms_rem = dut.we_q ? 16'd1 : 16'd0;
      default: d_ms_rem = 16'd0;
    endcase
  end
end

// Exact remaining cycles until gold o_idle, and exact (slide/gather) or sound
// upper bound (compress) for dut during perm_txn_q.
logic [15:0] g_perm_rem, d_perm_rem, g_perm_rem_e;
always_comb begin
  logic [15:0] rem_iss_c;
  g_perm_rem_e = (gold.limit_q > gold.idx_q) ? (gold.limit_q - gold.idx_q) : 16'd0;
  g_perm_rem   = 16'd0;
  if (perm_empty_q) begin
    case (gold.state)
      5'd2: g_perm_rem = 16'd3;
      5'd3: g_perm_rem = 16'd2;
      5'd4: g_perm_rem = 16'd1;
      default: g_perm_rem = 16'd0;
    endcase
  end else if (!perm_compress) begin
    case (gold.state)
      5'd2: g_perm_rem = (g_perm_rem_e * 16'd14) + 16'd3;
      5'd3: g_perm_rem = (g_perm_rem_e * 16'd14) + 16'd2;
      5'd4: g_perm_rem = (g_perm_rem_e == 16'd0) ? 16'd1 : ((g_perm_rem_e * 16'd14) + 16'd1);
      5'd5: g_perm_rem = g_perm_rem_e * 16'd14;
      5'd6: g_perm_rem = (g_perm_rem_e * 16'd14) - 16'd1;
      5'd7: g_perm_rem = (g_perm_rem_e * 16'd14) - 16'd2;
      5'd8: g_perm_rem = (g_perm_rem_e * 16'd14) - 16'd3;
      5'd9: g_perm_rem = (g_perm_rem_e * 16'd14) - 16'd4;
      5'd10: g_perm_rem = (g_perm_rem_e * 16'd14) - 16'd5;
      5'd11: g_perm_rem = (g_perm_rem_e * 16'd14) - 16'd6;
      5'd12: g_perm_rem = (g_perm_rem_e * 16'd14) - 16'd7;
      5'd13: g_perm_rem = (g_perm_rem_e * 16'd14) - 16'd8;
      5'd14: g_perm_rem = (g_perm_rem_e * 16'd14) - 16'd9;
      5'd19: g_perm_rem = (g_perm_rem_e * 16'd14) - 16'd10;
      5'd20: g_perm_rem = (g_perm_rem_e * 16'd14) - 16'd11;
      5'd21: g_perm_rem = (g_perm_rem_e * 16'd14) - 16'd12;
      default: g_perm_rem = 16'd0;
    endcase
  end else begin
    case (gold.state)
      5'd2: g_perm_rem = (g_perm_rem_e * 16'd10) + 16'd3;
      5'd3: g_perm_rem = (g_perm_rem_e * 16'd10) + 16'd2;
      5'd4: g_perm_rem = (g_perm_rem_e == 16'd0) ? 16'd1 : ((g_perm_rem_e * 16'd10) + 16'd1);
      5'd5: g_perm_rem = g_perm_rem_e * 16'd10;
      5'd6: g_perm_rem = (g_perm_rem_e * 16'd10) - 16'd1;
      5'd7: g_perm_rem = (g_perm_rem_e * 16'd10) - 16'd2;
      5'd8: g_perm_rem = (g_perm_rem_e * 16'd10) - 16'd3;
      5'd9: g_perm_rem = (g_perm_rem_e * 16'd10) - 16'd4;
      5'd14: g_perm_rem = (g_perm_rem_e * 16'd10) - 16'd5;
      5'd19: g_perm_rem = (g_perm_rem_e * 16'd10) - 16'd6;
      5'd20: g_perm_rem = (g_perm_rem_e * 16'd10) - 16'd7;
      5'd21: g_perm_rem = (g_perm_rem_e * 16'd10) - 16'd8;
      default: g_perm_rem = 16'd0;
    endcase
  end

  rem_iss_c  = 16'd0;
  d_perm_rem = 16'd0;
  if (!perm_empty_q) begin
    if (dut.state == 6'd0) begin
      d_perm_rem = dut.we_q ? 16'd1 : 16'd0;
    end else if (perm_slide) begin
      rem_iss_c = 16'(perm_sl_up ? (dut.sl_g_q - perm_end_g_q) : (perm_end_g_q - dut.sl_g_q)) +
          16'd1;
      if (dut.sl_iss_q) d_perm_rem = rem_iss_c + 16'd4;
      else if (dut.sl_rd_v_q[0]) d_perm_rem = 16'd4;
      else if (dut.sl_rd_v_q[1]) d_perm_rem = 16'd3;
      else if (dut.sl_s1_v_q) d_perm_rem = 16'd2;
      else d_perm_rem = 16'd1;
    end else if (perm_gather && perm_ga_sc) begin
      if (dut.ga_done_q) d_perm_rem = 16'd1;
      else if (dut.ga_sc_phase_q == 2'd0) d_perm_rem = 16'(perm_last_g_q - perm_first_g_q) + 16'd5;
      else if (dut.ga_sc_phase_q == 2'd1) d_perm_rem = 16'(perm_last_g_q - perm_first_g_q) + 16'd4;
      else if (dut.ga_sc_phase_q == 2'd2) d_perm_rem = 16'(perm_last_g_q - perm_first_g_q) + 16'd3;
      else d_perm_rem = 16'(perm_last_g_q - perm_exp_sl_g_q) + 16'd2;
    end else if (perm_gather) begin
      rem_iss_c = (perm_vl_q - 16'd1) - 16'(dut.perm_idx_q) + 16'd1;
      if (perm_ga_single_q) begin
        if (dut.ga_iss_q) d_perm_rem = rem_iss_c + 16'd4;
        else if (dut.ga_r1_v_q) d_perm_rem = 16'd4;
        else if (dut.ga_ex_v_q) d_perm_rem = 16'd3;
        else if (dut.ga_g3_v_q) d_perm_rem = 16'd2;
        else d_perm_rem = 16'd1;
      end else begin
        if (dut.ga_iss_q) d_perm_rem = rem_iss_c + 16'd6;
        else if (dut.ga_r1_v_q) d_perm_rem = 16'd6;
        else if (dut.ga_ex_v_q) d_perm_rem = 16'd5;
        else if (dut.ga_g3_v_q) d_perm_rem = 16'd4;
        else if (dut.ga_g4_v_q) d_perm_rem = 16'd3;
        else if (dut.ga_g5_v_q) d_perm_rem = 16'd2;
        else d_perm_rem = 16'd1;
      end
    end else begin
      rem_iss_c = (perm_vl_q - 16'd1) - 16'(dut.perm_idx_q) + 16'd1;
      if (dut.cp_iss_q) d_perm_rem = rem_iss_c + 16'd3;
      else if (dut.cp_r1_v_q) d_perm_rem = 16'd3;
      else d_perm_rem = 16'd2;
    end
  end
end

// Exact remaining cycles until o_idle during mul_txn_q (gold vs dut).
logic [7:0] g_mul_rem, d_mul_rem;
always_comb begin
  g_mul_rem = 8'd0;
  if (gold.state == 5'd24) begin
    g_mul_rem = 8'(gold.rd_last_q - gold.rd_beat_q) + 8'd11;
  end else if (gold.state == 5'd25) begin
    for (int k = 0; k < 9; k++) begin
      if (gold.final_read_q[k]) g_mul_rem = 8'(10 - k);
    end
  end else if (gold.we_q) begin
    g_mul_rem = 8'd1;
  end

  d_mul_rem = 8'd0;
  if (dut.state == 6'd24) begin
    d_mul_rem = 8'(dut.rd_last_q - dut.rd_beat_q) + 8'd11;
  end else if (dut.state == 6'd25) begin
    for (int k = 0; k < 9; k++) begin
      if (dut.final_read_q[k]) d_mul_rem = 8'(10 - k);
    end
  end else if (dut.we_q) begin
    d_mul_rem = 8'd1;
  end
end

// Remaining-cycle upper bounds for gold and dut during div_txn_q under
// variable-latency radix-4 vec_div_lane (each strictly decreases while active).
function automatic logic [15:0] div_lane_rem_ub(input logic [2:0] st, input logic pow2,
                                                input logic [4:0] steps);
  case (st)
    3'd1:    div_lane_rem_ub = 16'd35;
    3'd2:    div_lane_rem_ub = pow2 ? 16'd1 : (16'd3 + 16'(steps));
    3'd3:    div_lane_rem_ub = 16'd2 + 16'(steps);
    3'd4:    div_lane_rem_ub = 16'd1;
    default: div_lane_rem_ub = 16'd0;
  endcase
endfunction

logic [IntByteBits:0] div_cur_lo_off_c, div_cur_hi_off_c;

logic [15:0] g_div_rem, d_div_rem, g_div_rem_e;
always_comb begin
  logic [15:0] g_div_46_c, div_next_base_c, div_cur_lo_c;
  logic [15:0] div_fut_el_c, div_fut_grps_c, div_rem_el_c, div_rem_40_c;
  logic [15:0] div_pend_ub_c, div_lanes_work_c;
  logic [IntByteBits:0] div_epg_c;
  g_div_rem_e = (gold.limit_q > gold.idx_q) ? (gold.limit_q - gold.idx_q) : 16'd0;
  g_div_46_c  = (g_div_rem_e << 5) + (g_div_rem_e << 3) + (g_div_rem_e << 2) + (g_div_rem_e << 1);
  g_div_rem   = 16'd0;
  if (div_empty_q) begin
    case (gold.state)
      5'd2: g_div_rem = 16'd3;
      5'd3: g_div_rem = 16'd2;
      5'd4: g_div_rem = 16'd1;
      default: g_div_rem = 16'd0;
    endcase
  end else begin
    case (gold.state)
      5'd2: g_div_rem = g_div_46_c + 16'd3;
      5'd3: g_div_rem = g_div_46_c + 16'd2;
      5'd4: g_div_rem = (g_div_rem_e == 16'd0) ? 16'd1 : (g_div_46_c + 16'd1);
      5'd5: g_div_rem = g_div_46_c;
      5'd6: g_div_rem = g_div_46_c - 16'd1;
      5'd7: g_div_rem = g_div_46_c - 16'd2;
      5'd8: g_div_rem = g_div_46_c - 16'd3;
      5'd9: g_div_rem = g_div_46_c - 16'd4;
      5'd14: g_div_rem = g_div_46_c - 16'd5;
      5'd15:
      g_div_rem = gold.u_div.o_valid ? (g_div_46_c - 16'd41) :
          (g_div_46_c - 16'd41 +
           div_lane_rem_ub(gold.u_div.state_q, gold.u_div.pow2_q, gold.u_div.steps_left_q));
      5'd19: g_div_rem = g_div_46_c - 16'd42;
      5'd20: g_div_rem = g_div_46_c - 16'd43;
      5'd21: g_div_rem = g_div_46_c - 16'd44;
      default: g_div_rem = 16'd0;
    endcase
  end

  div_epg_c = (IntByteBits + 1)'(Bytes) >> div_sew_q;
  div_cur_lo_off_c = (dut.div_g_q == div_first_g_q) ? {1'b0, div_vstart_elo_q} : '0;
  div_cur_hi_off_c = (dut.div_g_q == div_last_g_q) ? {1'b0, div_vlm1_elo_q} :
      (div_epg_c - (IntByteBits + 1)'(1));

  div_next_base_c = ((16'(dut.div_g_q) + 16'd1) << IntByteBits) >> div_sew_q;
  div_cur_lo_c = (dut.div_g_q == div_first_g_q) ? div_vstart_q :
      ((16'(dut.div_g_q) << IntByteBits) >> div_sew_q);
  div_fut_el_c = (dut.div_g_q < div_last_g_q) ? (div_vl_q - div_next_base_c) : 16'd0;
  div_fut_grps_c = (dut.div_g_q < div_last_g_q) ? 16'(div_last_g_q - dut.div_g_q) : 16'd0;
  div_pend_ub_c = (dut.div_pending_mask_q == '0) ? 16'd0 :
      (16'(div_cur_hi_off_c) + 16'd1 - 16'(div_pend_lo_q));

  div_rem_el_c = 16'd0;
  case (dut.state)
    6'd32, 6'd33, 6'd34: div_rem_el_c = div_vl_q - div_cur_lo_c;
    6'd35:               div_rem_el_c = div_pend_ub_c + div_fut_el_c;
    6'd36:               div_rem_el_c = div_fut_el_c;
    default:             div_rem_el_c = 16'd0;
  endcase
  div_rem_40_c = (div_rem_el_c << 5) + (div_rem_el_c << 3);

  div_lanes_work_c = dut.div_launch_valid_q ? 16'd39 : 16'd0;
  for (int k = 0; k < 4; k++) begin
    if (d_div_busy[k])
      div_lanes_work_c = div_lanes_work_c + div_lane_rem_ub(
        d_div_state[k], d_div_pow2[k], d_div_steps[k]
      ) + 16'd3;
    else if (d_div_oval[k]) div_lanes_work_c = div_lanes_work_c + 16'd3;
    else if (dut.div_lane_done_q[k]) div_lanes_work_c = div_lanes_work_c + 16'd2;
  end

  d_div_rem = 16'd0;
  if (!div_empty_q) begin
    case (dut.state)
      6'd32:   d_div_rem = div_rem_40_c + (div_fut_grps_c << 2) + 16'd4;
      6'd33:   d_div_rem = div_rem_40_c + (div_fut_grps_c << 2) + 16'd3;
      6'd34:   d_div_rem = div_rem_40_c + (div_fut_grps_c << 2) + 16'd2;
      6'd35:   d_div_rem = div_rem_40_c + div_lanes_work_c + (div_fut_grps_c << 2) + 16'd1;
      6'd36:   d_div_rem = div_rem_40_c + (div_fut_grps_c << 2) + 16'd1;
      default: d_div_rem = 16'd0;
    endcase
  end
end

// ---------------------------------------------------------------------------
// 4. One-frame inductive assertions (lockstep + transactional red / mask)
// ---------------------------------------------------------------------------
always_comb begin
  logic [2:0] d_stages;
  logic [15:0] e_idx, ms_base, ms_wb_base;
  logic [9:0] ms_id_exp;
  logic [5:0] ms_sr_b0, ms_sr_b1;
  logic exp_act;
  logic [4:0] eff_waddr;
  logic [Bytes-1:0] eff_wbe;
  logic [VLEN-1:0] eff_wdata;
  logic [5:0] ms_fed;
  logic [63:0] ms_a_ref, ms_act_ref, ms_x1_ref, ms_low_ref, ms_bel_ref;
  logic [3:0] ms_pref_ref[8];
  logic [3:0] ms_wpop_ref;
  logic ms_f1_ref;
  logic [6:0] ms_done_beats;
  logic [15:0] ms_id_lane_exp;
  d_stages = 3'd0;
  e_idx = 16'd0;
  ms_base = 16'd0;
  ms_wb_base = 16'd0;
  ms_id_exp = 10'd0;
  ms_sr_b0 = 6'd0;
  ms_sr_b1 = 6'd0;
  exp_act = 1'b0;
  eff_waddr = 5'd0;
  eff_wbe = '0;
  eff_wdata = '0;
  ms_fed = 6'd0;
  ms_a_ref = 64'd0;
  ms_act_ref = 64'd0;
  ms_x1_ref = 64'd0;
  ms_low_ref = 64'd0;
  ms_bel_ref = 64'd0;
  for (int k = 0; k < 8; k++) ms_pref_ref[k] = 4'd0;
  ms_wpop_ref = 4'd0;
  ms_f1_ref = 1'b0;
  ms_done_beats = 7'd0;
  ms_id_lane_exp = 16'd0;
  if (seen) begin
    assert ($onehot0({fx_txn_q, red_txn_q, mask_txn_q, perm_txn_q, mul_txn_q, div_txn_q}));
    assert (dut.s2_wide_mac_en_q == (dut.gm_valid_q[5] && dut.s2_tag.wide && dut.s2_tag.mac));
    assert (dut.s2_late_z_en_q == (dut.gm_valid_q[5] && !dut.s2_tag.wide && !dut.s2_tag.swap_ac));
    for (int k = 0; k < 9; k++) begin
      assert (dut.byp_match_q[k] == (dut.byp_valid_q[k] && (dut.byp_vd_q[k] == dut.s2_tag.vd)));
    end
    assert (dut.wb_match_q == (dut.gm_valid_q[6] && (dut.wb.vd == dut.s2_tag.vd)));
    assert (dut.wb_late_z_match_q ==
            (dut.gm_valid_q[6] && !(dut.wb.wide && dut.wb.mac) && (dut.wb.vd == dut.s2_tag.vd)));
    // Age-2 registered VRF sampling invariants (matches engine_prove contract).
    assert (int_age_q <= 2'd2);
    if (ist == 5'd1) assert (int_age_q == 2'd0);
    if (ist == 5'd2) assert (int_age_q == 2'd1);
    if (!gold.o_idle && int_age_q == 2'd0) assert (ist == 5'd1);
    if (!gold.o_idle && int_age_q == 2'd1)
      assert ((ist inside {5'd2, 5'd24, 5'd25, 5'd27, 5'd28}) &&
              !gold.gm_read_q[1] && !gold.red_read_q[1] &&
              !dut.gm_read_q[1] && !dut.red_read_q[1]);
    if (ist != 5'd20) assert (!gold.o_sat);
    assert (dut.fx_pipe_q == fx_reads_q && dut.fx_valid_q == fx_wb_q);
    assert (!(fx_sat_q && mul_sat_q));
    assert (dut.o_sat == (fx_sat_q || mul_sat_q) && (!dut.o_sat || dut.o_we));
    if (!fx_txn_q) begin
      assert (!fx_feed_q && fx_reads_q == 0 && !fx_wb_q && !fx_wrote_q && !fx_sat_q);
      assert (!dut.fx_read && dut.state != 38);
    end

    // Idle-output invariants hold unconditionally on BOTH gold and dut.
    if (gold.o_idle)
      assert (!gold.o_stream_ready && !gold.o_final_read && !gold.o_finishing &&
              !gold.o_sat && !gold.o_we);
    if (dut.o_idle)
      assert (!dut.o_stream_ready && !dut.o_final_read && !dut.o_finishing &&
              !dut.o_sat && !dut.o_we && !dut.byp_valid_q[0]);

    if (fx_txn_q) begin
      assert (fx_decode && dut.fx_op && gold.insn_q == dut.insn_q);
      assert (gold.sew_q == dut.sew_q && gold.vl_q == dut.vl_q && gold.vstart_q == dut.vstart_q);
      assert (ist <= 21 && !(ist inside {1, 10, 11, 12, 13}));
      assert (dut.state inside {0, 37, 38});
      assert (!dut.o_final_read && !dut.o_stream_ready);
      assert (dut.o_we == fx_wrote_q);
      assert (gold.limit_q == gold.vl_q && gold.vl_q <= 16'(VLEN));
      assert (gold.fractional == dut.fractional);
      assert (gold.insn_q[6:0] == 7'h57 && riscv_pkg::vector_int_exec_ok(gold.insn_q));
      if (ist >= 5) assert (gold.idx_q < gold.limit_q);
      if (ist == 0) assert (gold.o_idle);
      if (gold.o_idle) assert (dut.o_idle);
      assert (fx_dut_rem <= fx_gold_rem);
      assert ((dut.state == 37) == fx_feed_q);
      if (dut.state == 38) assert (|(fx_reads_q & fx_ends_q) || (fx_wb_q && fx_final_q));
      assert (dut.raddr_q[3] == 0);
      if (fx_feed_q) begin
        assert (dut.rd_beat_q == fx_beat_q && fx_beat_q <= fx_last_beat);
        assert (dut.rd_first_q == fx_first_q);
      end
      if (fx_reads_q[0]) begin
        assert (dut.r1_q.first == fx_initial_q[0]);
        assert (dut.r1_q.vd == gold.vd + 5'(fx_index_q[0] >> IntMulBeatShift));
        assert (dut.r1_q.lane == IntLaneBits'(IntMulBeatShift != 0 && fx_index_q[0][0]));
        assert (!dut.r1_q.wide && dut.r1_q.sew == gold.sew_q);
        assert (dut.r1_q.base == 16'(fx_index_q[0]) << (IntMulShiftBase - gold.sew_q));
        assert ({dut.r1_q.start, dut.r1_q.vl, dut.r1_q.vm} ==
                {gold.vstart_q, gold.vl_q, gold.insn_q[25] || gold.carry_op});
      end
      if (fx_reads_q[1]) begin
        assert (int_age_q == 2 && dut.ex_q.first == fx_initial_q[1]);
        assert (ex_mask == fx_mask);
        assert (dut.ex_q.vd == gold.vd + 5'(fx_index_q[1] >> IntMulBeatShift));
        assert (dut.ex_q.lane == IntLaneBits'(IntMulBeatShift != 0 && fx_index_q[1][0]));
        assert (!dut.ex_q.wide && dut.ex_q.sew == gold.sew_q && dut.ex_q.base == fx_base);
        assert ({dut.ex_q.start, dut.ex_q.vl, dut.ex_q.vm} ==
                {gold.vstart_q, gold.vl_q, gold.insn_q[25] || gold.carry_op});
      end
      if (fx_feed_q || |fx_reads_q[1:0]) assert (!gold.o_idle);
      if ((fx_feed_q && !fx_first_q) || |fx_reads_q[1:0]) assert (int_age_q != 0);
      // A later beat may see the old mask only until the first response.
      if (fx_reads_q[1] && !fx_initial_q[1]) assert (dut.mask0_q == fx_mask_q);
      if (fx_reads_q[0] && !fx_initial_q[0])
        assert ((fx_reads_q[1] && fx_initial_q[1]) || dut.mask0_q == fx_mask_q);
      if (fx_feed_q && !fx_first_q)
        assert ((|(fx_reads_q[1:0] & fx_initial_q)) || dut.mask0_q == fx_mask_q);
      if (fx_reads_q[2]) assert (dut.act_q == fx_act_q);
      for (int k = 2; k <= 8; k++) begin
        if (fx_reads_q[k]) begin
          assert (!dut.gm_tag_q[k-2][IntLaneBits+9]);
          assert (dut.gm_tag_q[k-2][IntLaneBits+:7] ==
                  {gold.sew_q, 5'(gold.vd + (fx_index_q[k] >> IntMulBeatShift))});
          assert (dut.gm_tag_q[k-2][0] == (IntMulBeatShift != 0 && fx_index_q[k][0]));
        end
      end
      for (int k = 3; k <= 8; k++) if (fx_reads_q[k]) assert (dut.be_q[k-2] == fx_be_q[k]);
      if (fx_wb_q) begin
        assert (dut.fx_vd_q == fx_vd_exp);
        assert (dut.fx_upper_q == fx_upper_exp);
        assert (dut.fx_be_q == fx_be_exp);
      end
      if (fx_wrote_q) begin
        assert (dut.o_waddr == fx_addr_q && dut.o_wbe == fx_en_q &&
                (gold.extend_op || fx_mask_dest || |fx_en_q));
        for (int b = 0; b < Bytes; b++)
        if (fx_en_q[b]) assert (dut.o_wdata[8*b+:8] == fx_data_q[8*b+:8]);
      end
      assert (dut.gm_read_q == 0 && dut.gm_valid_q == 0 && dut.red_read_q == 0 &&
              dut.red_last_sr_q == 0 && dut.final_read_q == 0 && !dut.byp_valid_q[0]);
      assert (gold.gm_read_q == 0 && gold.gm_valid_q == 0 && gold.red_read_q == 0 &&
              gold.red_last_sr_q == 0 && gold.final_read_q == 0);
      assert (d_red_v == 0 && g_red_v == 0 && g_msk_v == 0 && d_msk_v == 0);
      assert (dut.mul_rem_q == 0 && dut.red_rem_q == 0 && !red_dut_wrote_q);
      assert (d_div_busy == 0 && d_div_oval == 0 && d_div_ival == 0 && d_div_state == 0);
      assert (!dut.div_launch_valid_q && dut.div_lane_busy_q == 0 && dut.div_lane_done_q == 0);
      assert (!gold.u_div.busy_q && !gold.u_div.o_valid && gold.u_div.state_q == 0);
      for (int l = 0; l < IntMulLanes; l++)
      assert (d_mul_v_all[l] == (gold.fractional ? fx_reads_q[8:2] : 7'd0));
      if (ist == 15 && gold.fractional)
        assert ($onehot(g_mul_v));
        else assert (g_mul_v == 0);
      if (ist == 18 || (ist == 15 && !gold.fractional))
        assert ($onehot(g_fix_v));
        else assert (g_fix_v == 0);
      if (!gold.fractional) assert (fx_reads_q[8:5] == 0);
      if (dut.state == 0) assert (!fx_wb_q && fx_reads_q == 0);
      if (dut.state == 37) begin
        assert (dut.rd_beat_q <= dut.rd_last_q);
        assert (dut.rd_last_q == ((dut.vl_q - 1) >> (IntMulShiftBase - dut.sew_q)));
        assert (dut.rd_last_q <= 15);
        if (gold.extend_op)
          assert (dut.raddr_q[0] == 5'(gold.vs2 + ((fx_beat_q >> IntMulBeatShift) >>
                  (gold.vs1 >= 6 ? 1 : gold.vs1 >= 4 ? 2 : 3))));
          else
            assert (dut.raddr_q[0] == 5'(dut.vs2 +
                ((dut.rd_beat_q >> (dut.narrow ? 0 : IntMulBeatShift)) <<
                 (dut.narrow && IntMulBeatsPerReg == 1))));
        if (fx_mask_dest) assert (dut.raddr_q[2] == gold.vd);
        assert (dut.raddr_q[1] == 5'(dut.vs1 + (dut.rd_beat_q >> IntMulBeatShift)));
        if (dut.narrow && IntMulBeatsPerReg == 1) assert (dut.raddr_q[2] == dut.raddr_q[0] + 5'd1);
      end
      for (int k = 0; k <= 8; k++)
      if (fx_reads_q[k] && fx_ends_q[k])
        assert (dut.state == 38 && (fx_reads_q & ((9'd1 << k) - 9'd1)) == 0);
      if (fx_reads_q[0]) assert (dut.r1_q.last == fx_ends_q[0]);
      if (fx_reads_q[1]) assert (dut.ex_q.last == fx_ends_q[1]);
      for (int k = 2; k <= 8; k++)
      if (fx_reads_q[k]) assert (dut.fx_last_pipe_q[k-2] == fx_ends_q[k]);
      if (fx_wb_q) assert (dut.fx_last_q == fx_final_q);
      if (fx_final_q && fx_wb_q) assert (dut.state == 38 && fx_reads_q == 0);
    end else if (!red_txn_q && !mask_txn_q && !perm_txn_q && !mul_txn_q && !div_txn_q) begin
      // ---------------------------------------------------------------------
      // 4a. Non-reduction, non-mask-unit, non-perm, non-mul-stream,
      //     non-divide ops, empty mul/red, IDLE, PRE
      // ---------------------------------------------------------------------
      assert (!red_dut_wrote_q);
      assert (ist <= 5'd21 || ist == 5'd29);
      if (insert_txn) begin
        assert (dut.state == 0 && !gold.o_sat && dut.scalar_move);
        assert (dut.o_we == (ist == 2 && insert_live));
        assert (dut.o_finishing == dut.o_we && dut.o_idle == !dut.o_we);
        assert (!dut.o_stream_ready && !dut.o_final_read);
        assert (gold.o_we == (ist == 20));
        // No new issue before both sides are idle. The new output stays
        // registered throughout the reference instruction.
        if (insert_live) begin
          assert (dut.waddr_q == gold.vd && dut.wbe_q == insert_be);
          for (int b = 0; b < 8; b++)
          if (insert_be[b]) assert (dut.wdata_q[8*b+:8] == gold.scalar_q[8*b+:8]);
        end
      end else begin
        assert (dut.state == {1'b0, ist});
        assert (gold.we_q == dut.we_q);
      end
      assert ({gold.o_sat, gold.gm_read_q, gold.red_read_q,
               gold.gm_valid_q, gold.red_last_sr_q, gold.final_read_q} ==
              {dut.o_sat, dut.gm_read_q, dut.red_read_q,
               dut.gm_valid_q, dut.red_last_sr_q, dut.final_read_q});
      assert (gold.gm_read_q == 2'd0 && gold.gm_valid_q == 7'd0);
      assert (gold.red_read_q == 2'd0 && gold.red_last_sr_q == 6'd0);
      assert (g_red_v == 6'd0 && d_red_v == 6'd0);
      assert (dut.red_rem_q == 4'd0 && dut.mul_rem_q == 4'd0);
      assert (g_mul_v == d_mul_v);
      for (int l = 1; l < IntMulLanes; l++) assert (d_mul_v_all[l] == 7'd0);
      assert (dut.mul_late_z_en == '0);
      assert (g_msk_v == 3'd0 && d_msk_v == 3'd0);
      assert (!gold.u_div.busy_q && !gold.u_div.o_valid && gold.u_div.state_q == 3'd0);
      assert (d_div_busy == 4'd0 && d_div_oval == 4'd0 && d_div_ival == 4'd0 && d_div_state == '0);
      assert (!dut.div_launch_valid_q && dut.div_lane_busy_q == 4'd0 &&
              dut.div_lane_done_q == 4'd0);

      // Scalar inserts finish earlier. Their held result still has to
      // match the serial reference on its original write cycle below.
      if (!insert_txn)
        assert ({gold.o_idle, gold.o_stream_ready, gold.o_finishing, gold.o_sat, gold.o_we} ==
                {dut.o_idle, dut.o_stream_ready, dut.o_finishing, dut.o_sat, dut.o_we});
      if (!red_pre_launch && !mul_pre_launch) assert (gold.o_final_read == dut.o_final_read);
      if (!gold.o_idle) assert (gold.o_raddr == dut.o_raddr);
      if (gold.we_q) begin
        assert ({gold.waddr_q, gold.wbe_q} == {dut.waddr_q, dut.wbe_q});
        for (int b = 0; b < Bytes; b++)
        if (gold.wbe_q[b]) assert (gold.wdata_q[8*b+:8] == dut.wdata_q[8*b+:8]);
      end

      // Stream and leaf occupancy invariants across all non-stream states.
      if (ist == 5'd0 && gold.we_q)
        assert (gold.final_read_q[7:0] == 8'd0);
        else assert (gold.final_read_q == 9'd0);
      if (ist == 5'd15 && gold.fractional)
        assert ($onehot(g_mul_v));
        else assert (g_mul_v == 7'd0);
      if (ist == 5'd18 ||
          (ist == 5'd15 && !gold.simple_op && !gold.mask_op_sel &&
           !gold.reduce_op && !gold.multiply_op && !gold.divide_op))
        assert ($onehot(g_fix_v));
        else assert (g_fix_v == 5'd0);

      // State-class & datapath lockstep when active.
      if (ist != 5'd0) begin
        assert (gold.insn_q[6:0] == 7'h57 && riscv_pkg::vector_int_exec_ok(gold.insn_q));
        assert (gold.vl_q <= 16'(VLEN) && gold.limit_q <= 16'(VLEN));
        assert (gold.lmul_q != 3'd4 && gold.vlmax_q != '0 &&
                gold.vlmax_q == (gold.lmul_q[2] ?
                    ((IntMaskBits + 1)'(Bytes) >> (4'(gold.sew_q) + (4'd8 - {1'b0, gold.lmul_q}))) :
                    (((IntMaskBits + 1)'(Bytes) << gold.lmul_q[1:0]) >> gold.sew_q)) &&
                16'(gold.vlmax_q) <= (16'(VLEN) >> gold.sew_q) && gold.vl_q <= 16'(gold.vlmax_q));
        assert ({gold.insn_q, gold.sew_q, gold.lmul_q, gold.rm_q, gold.vl_q, gold.vstart_q,
                 gold.out_idx_q, gold.vlmax_q, gold.scalar_q,
                 gold.raddr_q} ==
                {mapped_insn, dut.sew_q, dut.lmul_q, dut.rm_q, dut.vl_q, dut.vstart_q,
                 dut.out_idx_q, dut.vlmax_q, dut.scalar_q,
                 dut.raddr_q});
        if (!insert_txn || ist < 4)
          assert (gold.idx_q == gold.vstart_q && gold.limit_q == gold.vl_q);
        if (ist == 5'd1) begin
          assert (dut.byp_valid_q[1:0] == 2'b00);
          assert (!int_stream_seen && gold.rd_first_q && gold.rd_beat_q == 0);
          assert ({gold.rd_first_q, gold.rd_beat_q} == {dut.rd_first_q, dut.rd_beat_q});
          if (gold.scalar_move) begin
            assert (dut.do_insert == insert_live);
            assert (gold.raddr_q[0] == gold.vs2 && gold.raddr_q[1] == gold.vs1);
            assert (gold.raddr_q[2] == gold.vd && gold.raddr_q[3] == 0);
          end
          if (fx_decode) begin
            assert (dut.fx_op && gold.body == dut.body);
            assert (gold.idx_q == gold.vstart_q && gold.limit_q == gold.vl_q);
            assert (gold.raddr_q[3] == 5'd0);
            if (gold.body) begin
              assert (fx_first_beat <= fx_last_beat && fx_last_beat <= 7'd15);
              assert (16'(fx_last_beat - fx_first_beat) <= gold.vl_q - gold.vstart_q);
            end
          end
          if (mul_pre_launch) begin
            assert (dut.grp_mul_op && dut.body &&
                    gold.wide_mul == dut.wide_mul && gold.wide_mac == dut.wide_mac &&
                    gold.offset_start == dut.offset_start &&
                    gold.use_scalar == dut.use_scalar &&
                    gold.rd.mul_op == dut.rd.mul_op &&
                    !(gold.wide_mul && (gold.lmul_q == 3'd3 || gold.sew_q == 2'd3)) &&
                    gold.last_g_raw <= {12'd0, gold.max_g} &&
                    gold.first_g_raw <= gold.last_g_raw &&
                    dut.last_beat <= 7'd15 && gold.last_beat <= 7'd63 &&
                    dut.last_beat <= gold.last_beat &&
                    (dut.last_beat - (gold.wide_mul ?
                        (7'(gold.first_g_raw) << IntWideSrcShift) :
                        (7'(gold.first_g_raw) << IntMulBeatShift))) <=
                    (gold.last_beat - (7'(gold.first_g_raw) << IntLaneBits)) &&
                    gold.raddr_q[0] == gold.vs2 && gold.raddr_q[1] == gold.vs1 &&
                    gold.raddr_q[2] == gold.vd && gold.raddr_q[3] == 5'd0);
          end
          if (red_pre_launch) begin
            assert (!dut.red_stall && gold.rd_red && dut.rd_red);
            assert (dut.last_beat <= gold.last_beat);
            assert (gold.last_beat <= 7'd63 && dut.last_beat <= 7'd31);
            assert (dut.red_stages_cur == ref_red_stages(dut.sew_q));
            assert (gold.rd.red_op == dut.rd.red_op);
            assert (gold.wide_reduce == dut.wide_reduce);
            assert (gold.raddr_q[3] == 5'd0);
          end
          if (mask_pre_launch) begin
            assert (dut.mask_unit_op && gold.mask_scan == dut.mask_scan &&
                    gold.iota == dut.iota && gold.id_op == dut.id_op &&
                    gold.mask_op == dut.mask_op);
            assert (gold.idx_q == gold.vstart_q && gold.limit_q == gold.vl_q);
            assert (gold.raddr_q[3] == 5'd0 && gold.raddr_q[2] == gold.vd &&
                    gold.raddr_q[1] == gold.vs1 && gold.raddr_q[0] == gold.vs2);
          end
          if (perm_pre_launch) begin
            assert (gold.insn_q == perm_insn_q);
            assert (dut.gather_ei16 == perm_ei16 && dut.gather_scalar == perm_ga_sc);
            assert (dut.slide_up == perm_sl_up && dut.slide_down == (perm_slide && !perm_sl_up));
            assert (dut.slide1 == perm_sl_1);
            assert ((dut.slide_op || dut.gather_op || dut.compress) &&
                    gold.compress == dut.compress &&
                    (gold.permute == (dut.slide_op || dut.gather_op)));
            assert (gold.idx_q == gold.vstart_q && gold.limit_q == gold.vl_q);
            assert (gold.raddr_q[3] == 5'd0 && gold.raddr_q[2] == gold.vd &&
                    gold.raddr_q[1] == gold.vs1 && gold.raddr_q[0] == gold.vs2);
          end
          if (div_pre_launch) begin
            assert (gold.divide_op && dut.divide_op);
            assert (gold.body == dut.body && gold.offset_start == dut.offset_start);
            assert (gold.idx_q == gold.vstart_q && gold.limit_q == gold.vl_q);
            assert (gold.raddr_q[3] == 5'd0 && gold.raddr_q[2] == gold.vd &&
                    gold.raddr_q[1] == gold.vs1 && gold.raddr_q[0] == gold.vs2);
            if (gold.body)
              assert (gold.first_g_raw <= gold.last_g_raw &&
                      gold.last_g_raw <= {12'd0, gold.max_g} && gold.last_g_raw <= 16'd7);
          end
        end else begin
          assert (!dut.fx_op && !(ist inside {5'd16, 5'd17, 5'd18}));
          assert (!gold.grp_mul_op && !dut.grp_mul_op);
          assert (!gold.reduce_op && !dut.reduce_op);
          assert (!gold.divide_op && !dut.divide_op);
          assert (!(gold.mask_scan || gold.iota || gold.id_op) && !dut.mask_unit_op);
          assert (!(gold.permute || gold.compress) &&
                  !(dut.slide_op || dut.gather_op || dut.compress));
          assert (!(ist inside {5'd10, 5'd11, 5'd12, 5'd13}));
          assert (!gold.compress_q);
          assert (gold.scalar_move || gold.mask_logic);
          assert (gold.dw_q == gold.sew_q && gold.mask_dest_q == gold.mask_dest);
          assert (ist != 15);
          if (gold.scalar_move) begin
            assert (gold.raddr_q[0] == gold.vs2 && gold.raddr_q[1] == gold.vs1);
            assert (gold.raddr_q[2] == gold.vd && gold.raddr_q[3] == 0);
          end
        end
        if (ist >= 5'd4 && ist <= 5'd21) assert (!gold.mask_logic);
        if (ist >= 5'd5 && ist <= 5'd20) assert (gold.idx_q < gold.limit_q);
        if (ist inside {5'd2, 5'd3, 5'd29}) begin
          assert ({gold.ml_beat_q, gold.ml_first_beat_q, gold.ml_last_beat_q,
                   gold.ml_last_bit_q, gold.ml_same_src_q} ==
                  {dut.ml_beat_q, dut.ml_first_beat_q, dut.ml_last_beat_q,
                   dut.ml_last_bit_q, dut.ml_same_src_q});
        end
        if (ist == 5'd29) begin
          assert (gold.mask_logic);
          assert ({gold.mask0_q, gold.mask1_q, gold.mask2_q, gold.regs_q[2]} ==
                  {dut.mask0_q, dut.mask1_q, dut.mask2_q, dut.regs_q[2]});
        end

        // Only the reference visits the single-element loop.
        if (ist >= 4 && ist <= 21) begin
          assert (insert_txn && gold.limit_q == 16'(insert_live));
          assert (gold.idx_q == 0 || (ist == 4 && gold.idx_q == 1));
          if (ist >= 9 && ist <= 19) assert (gold.active_q && !gold.sat_q);
          if (ist >= 14 && ist <= 19) assert (gold.write_element_q);
          if (ist != 4) assert (insert_live);
          if (ist == 19) begin
            for (int b = 0; b < 8; b++)
            if (insert_be[b]) assert (gold.result_q[8*b+:8] == gold.scalar_q[8*b+:8]);
          end
        end
      end

      assert (!gold.u_red.i_valid && !dut.u_red.i_valid);
      assert (!gold.mul_lane_valid && dut.mul_lane_valid == '0);
      assert (!gold.u_mask.i_valid && !dut.u_mask.i_valid);
      assert (!gold.u_fixed.i_valid);
      assert (!gold.u_div.i_valid && d_div_ival == 4'd0);
    end else if (red_txn_q) begin
      // ---------------------------------------------------------------------
      // 4b. Active nonempty integer reduction transaction (red_txn_q == 1)
      // ---------------------------------------------------------------------
      d_stages = ref_red_stages(red_sew_q);

      assert (!(gold.mask_scan || gold.iota || gold.id_op) && !dut.mask_unit_op);

      assert (int_age_q >= 2'd1);
      assert (!gold.o_idle);
      if (!i_rst) assert (!gold.accept && !dut.accept);
      assert (!gold.o_sat && !dut.o_sat);
      assert (gold.gm_read_q == 2'd0 && gold.gm_valid_q == 7'd0);
      assert (dut.gm_read_q == 2'd0 && dut.gm_valid_q == 7'd0 && dut.mul_rem_q == 4'd0);
      assert (g_mul_v == 7'd0 && d_mul_v == 7'd0);
      for (int l = 1; l < IntMulLanes; l++) assert (d_mul_v_all[l] == 7'd0);
      assert (g_msk_v == 3'd0 && d_msk_v == 3'd0);
      assert (g_fix_v == 5'd0);
      assert (!gold.u_div.busy_q && !gold.u_div.o_valid && d_div_busy == 4'd0 &&
              d_div_oval == 4'd0 && !dut.div_launch_valid_q &&
              dut.div_lane_busy_q == 4'd0 && dut.div_lane_done_q == 4'd0);
      assert (!gold.mul_lane_valid && dut.mul_lane_valid == '0);
      assert (!gold.u_mask.i_valid && !dut.u_mask.i_valid);
      assert (!gold.u_fixed.i_valid);
      assert (!gold.u_div.i_valid && d_div_ival == 4'd0);

      // Immutable transaction configuration invariants on both gold and dut.
      assert (red_insn_q[6:0] == 7'h57 && riscv_pkg::vector_int_exec_ok(red_insn_q));
      assert (red_vl_q != 16'd0 && red_vl_q <= 16'(VLEN) && red_vstart_q < red_vl_q);
      assert (red_be_exp_q == Bytes'((8'd1 << (4'd1 << (red_sew_q + 2'(red_wide_exp_q)))) - 8'd1));
      assert (gold.reduce_op && dut.reduce_op);
      assert (gold.wide_reduce == red_wide_exp_q && dut.wide_reduce == red_wide_exp_q);
      assert (gold.insn_q == red_insn_q && dut.insn_q == red_insn_q);
      assert (gold.sew_q == red_sew_q && dut.sew_q == red_sew_q);
      assert (gold.lmul_q == red_lmul_q && dut.lmul_q == red_lmul_q);
      assert (gold.vl_q == red_vl_q && dut.vl_q == red_vl_q);
      assert (gold.vstart_q == red_vstart_q && dut.vstart_q == red_vstart_q);
      assert (dut.red_stages_q == d_stages);
      assert (gold.rd.red_op == red_op_exp_q && dut.rd.red_op == red_op_exp_q);
      assert (gold.raddr_q[1] == red_vs1_exp_q && dut.raddr_q[1] == red_vs1_exp_q);
      assert (gold.raddr_q[2] == red_vd_exp_q && dut.raddr_q[2] == red_vd_exp_q);
      assert (gold.raddr_q[3] == 5'd0 && dut.raddr_q[3] == 5'd0);

      // Gold reduction state invariants.
      assert (ist inside {5'd0, 5'd27, 5'd28});
      assert (gold.rd_last_q == 7'((red_vl_q - 16'd1) >> (3 - red_sew_q)));
      if (ist == 5'd27) begin
        assert (!gold.we_q && gold.final_read_q == 9'd0 && gold.red_last_sr_q == 6'd0);
        assert (gold.rd_beat_q >= 7'd1 && gold.rd_beat_q <= gold.rd_last_q);
        assert (gold.red_read_q[0] && !gold.r1_q.last);
        if (gold.red_read_q[1]) assert (!gold.ex_q.last);
      end else if (ist == 5'd28) begin
        assert (!gold.we_q && $onehot(gold.final_read_q[7:0]) && !gold.final_read_q[8]);
        if (gold.final_read_q[0]) begin
          assert (gold.red_read_q[0] && gold.r1_q.last);
          if (gold.red_read_q[1]) assert (!gold.ex_q.last);
          assert (gold.red_last_sr_q == 6'd0);
        end else if (gold.final_read_q[1]) begin
          assert (gold.red_read_q == 2'b10 && gold.ex_q.last);
          assert (gold.red_last_sr_q == 6'd0);
        end else begin
          assert (gold.red_read_q == 2'b00);
          for (int k = 0; k < 6; k++) begin
            if (gold.final_read_q[k+2]) begin
              assert (gold.red_last_sr_q == (6'd1 << k));
              assert (g_red_v[k]);
              for (int j = 0; j < k; j++) assert (!g_red_v[j]);
              assert (gold.red_vd_q[k] == red_vd_exp_q);
              assert (gold.red_be_q[k] == red_be_exp_q[7:0]);
            end
          end
        end
      end else begin
        // ist == IDLE during red_txn_q: gold's writeback cycle!
        assert (gold.we_q && gold.final_read_q == 9'h100);
        assert (gold.red_read_q == 2'd0 && gold.red_last_sr_q == 6'd0 && g_red_v == 6'd0);
        assert (gold.waddr_q == red_vd_exp_q && gold.wbe_q == red_be_exp_q &&
                gold.wdata_q == VLEN'(red_txn_val_q));
      end
      if (gold.red_read_q[0]) begin
        assert (gold.r1_q.vd == red_vd_exp_q && gold.r1_q.sew == red_sew_q &&
                gold.r1_q.wide == red_wide_exp_q);
      end
      if (gold.red_read_q[1]) begin
        assert (gold.ex_q.vd == red_vd_exp_q && gold.ex_q.sew == red_sew_q &&
                gold.ex_q.wide == red_wide_exp_q);
      end

      // DUT wide reduction state, timing, addressing, and active-mask invariants.
      assert (dut.state inside {6'd0, 6'd27, 6'd28});
      assert (dut.rd_last_q == 7'((red_vl_q - 16'd1) >> (IntRedShiftBase - red_sew_q)));
      assert (g_red_rem_end >= 8'd1 && d_red_rem_end <= g_red_rem_end);

      if (dut.state == 6'd27) begin
        assert (!dut.we_q && !red_dut_wrote_q);
        assert (dut.final_read_q == 9'd0 && dut.red_last_sr_q == 6'd0);
        assert (dut.red_rem_q == {1'b0, d_stages} + 4'd1);
        assert (dut.rd_beat_q >= 7'd1 && dut.rd_beat_q <= dut.rd_last_q);
        assert (!dut.rd_first_q);
        assert (dut.raddr_q[0] == red_vs2_exp_q + 5'(dut.rd_beat_q >> IntRedRegShift));
        assert (dut.red_read_q[0] && (red_r1_beat_q + 7'd1 == dut.rd_beat_q) && !dut.r1_q.last);
        if (dut.red_read_q[1]) begin
          assert ((red_ex_beat_q + 7'd1 == red_r1_beat_q) && !dut.ex_q.last);
        end
      end else if (dut.state == 6'd28) begin
        assert (!dut.we_q && !red_dut_wrote_q);
        assert ($onehot(
            dut.final_read_q
        ) && (dut.final_read_q >> ({1'b0, d_stages} + 4'd2)) == 9'd0);
        for (int k = 0; k < 8; k++) begin
          if (dut.final_read_q[k])
            assert (dut.red_rem_q == (k < int'(d_stages) + 1 ? 4'(int'(d_stages) + 1 - k) : 4'd0));
        end
        if (dut.final_read_q[0]) begin
          assert (dut.red_read_q[0] && red_r1_beat_q == dut.rd_last_q && dut.r1_q.last);
          if (dut.red_read_q[1]) assert (!dut.ex_q.last);
          assert (dut.red_last_sr_q == 6'd0);
        end else if (dut.final_read_q[1]) begin
          assert (dut.red_read_q == 2'b10 && red_ex_beat_q == dut.rd_last_q && dut.ex_q.last);
          assert (dut.red_last_sr_q == 6'd0);
        end else begin
          assert (dut.red_read_q == 2'b00);
          for (int k = 0; k < 6; k++) begin
            if (k < int'(d_stages) && dut.final_read_q[k+2]) begin
              assert (dut.red_last_sr_q == (6'd1 << (int'(d_stages) - 1 - k)));
              assert (dut.red_vd_q[int'(d_stages)-1-k] == red_vd_exp_q);
              assert (dut.red_be_q[int'(d_stages)-1-k] == red_be_exp_q[7:0]);
              if (k < int'(d_stages) - 1) begin
                assert (d_red_v[k]);
                for (int j = 0; j < k; j++) assert (!d_red_v[j]);
              end else begin
                assert (d_red_v == 6'b100000);
              end
            end
          end
        end
      end else begin
        // dut.state == IDLE during red_txn_q
        assert (dut.red_read_q == 2'd0 && dut.red_last_sr_q == 6'd0 && d_red_v == 6'd0);
        assert (dut.red_rem_q == 4'd0);
        if (dut.we_q) begin
          assert (!red_dut_wrote_q);
          assert (dut.final_read_q == (9'd1 << ({1'b0, d_stages} + 4'd2)));
          assert (dut.waddr_q == red_vd_exp_q && dut.wbe_q == red_be_exp_q &&
                  dut.wdata_q == VLEN'(red_txn_val_q));
        end else begin
          assert (red_dut_wrote_q);
          assert (red_dut_waddr_q == red_vd_exp_q && red_dut_wbe_q == red_be_exp_q &&
                  red_dut_wdata_q == red_txn_val_q);
          assert ($onehot0(dut.final_read_q));
          for (int k = 0; k < 9; k++) begin
            if (k < int'(d_stages) + 3) assert (!dut.final_read_q[k]);
          end
        end
      end

      // DUT reduction beat metadata & concrete active-mask verification.
      if (dut.red_read_q[0]) begin
        assert (red_r1_beat_q <= dut.rd_last_q);
        assert (dut.r1_q.first == (red_r1_beat_q == 7'd0));
        assert (dut.r1_q.last == (red_r1_beat_q == dut.rd_last_q));
        assert (dut.r1_q.lane == ((IntRedRegShift == 0) ? '0 : IntLaneBits'(red_r1_beat_q[0])));
        assert (dut.r1_q.base == (16'(red_r1_beat_q) << (IntRedShiftBase - red_sew_q)));
        assert (dut.r1_q.vd == red_vd_exp_q && dut.r1_q.sew == red_sew_q &&
                dut.r1_q.wide == red_wide_exp_q && dut.r1_q.vm == red_insn_q[25] &&
                dut.r1_q.vl == red_vl_q && dut.r1_q.start == red_vstart_q &&
                dut.r1_q.red_op == red_op_exp_q);
      end
      if (dut.red_read_q[1]) begin
        assert (int_age_q == 2'd2);
        assert (red_ex_beat_q <= dut.rd_last_q);
        assert (dut.ex_q.first == (red_ex_beat_q == 7'd0));
        assert (dut.ex_q.last == (red_ex_beat_q == dut.rd_last_q));
        assert (dut.ex_q.lane == ((IntRedRegShift == 0) ? '0 : IntLaneBits'(red_ex_beat_q[0])));
        assert (dut.ex_q.base == (16'(red_ex_beat_q) << (IntRedShiftBase - red_sew_q)));
        if (dut.ex_q.last) begin
          assert (dut.ex_q.base < red_vl_q &&
                  (dut.ex_q.base + (16'(IntRedActW) >> red_sew_q)) >= red_vl_q);
        end
        assert (dut.ex_q.vd == red_vd_exp_q && dut.ex_q.sew == red_sew_q &&
                dut.ex_q.wide == red_wide_exp_q && dut.ex_q.vm == red_insn_q[25] &&
                dut.ex_q.vl == red_vl_q && dut.ex_q.start == red_vstart_q &&
                dut.ex_q.red_op == red_op_exp_q);
        assert (dut.u_red.i_valid && dut.u_red.i_first == dut.ex_q.first &&
                dut.u_red.i_op == red_op_exp_q &&
                dut.u_red.i_sew == vec_pkg::sew_e'(red_sew_q) &&
                dut.u_red.i_init == dut.i_rdata[1][63:0]);
        assert (dut.u_red.i_word ==
                ((IntRedRegShift == 0) ? dut.i_rdata[0][64*IntRedLanes-1:0] :
                 (dut.ex_q.lane[0] ? dut.regs_q[0][VLEN-1-:64*IntRedLanes] :
                  dut.i_rdata[0][64*IntRedLanes-1:0])));
        for (int k = 0; k < IntRedActW; k++) begin
          e_idx = dut.ex_q.base + 16'(k);
          exp_act = (k < (IntRedActW >> red_sew_q)) && (e_idx < red_vl_q) &&
              (e_idx >= red_vstart_q) &&
              (red_insn_q[25] || ex_mask[e_idx[IntMaskBits-1:0]]);
          assert (dut.u_red.i_act[k] == exp_act);
        end
      end

      // End-of-transaction architectural equality check when gold writes back.
      if (gold.we_q) begin
        assert (red_dut_wrote_q || dut.we_q);
        eff_waddr = red_dut_wrote_q ? red_dut_waddr_q : dut.waddr_q;
        eff_wbe   = red_dut_wrote_q ? red_dut_wbe_q : dut.wbe_q;
        eff_wdata = red_dut_wrote_q ? VLEN'(red_dut_wdata_q) : dut.wdata_q;
        assert (gold.waddr_q == eff_waddr);
        assert (gold.wbe_q == eff_wbe);
        assert (gold.wdata_q == eff_wdata);
      end
    end else if (mask_txn_q) begin
      // ---------------------------------------------------------------------
      // 4c. Active mask-unit transaction (vmsbf/vmsof/vmsif/viota/vid)
      // ---------------------------------------------------------------------
      assert (!red_dut_wrote_q);
      assert (int_age_q >= 2'd1);
      assert (!gold.o_idle);
      if (!i_rst) assert (!gold.accept && !dut.accept);
      assert (!gold.o_sat && !dut.o_sat);
      assert (!gold.o_stream_ready && !dut.o_stream_ready);
      assert (!gold.o_final_read && !dut.o_final_read);
      assert (gold.gm_read_q == 2'd0 && gold.gm_valid_q == 7'd0 &&
              gold.red_read_q == 2'd0 && gold.red_last_sr_q == 6'd0 &&
              gold.final_read_q == 9'd0);
      assert (dut.gm_read_q == 2'd0 && dut.gm_valid_q == 7'd0 &&
              dut.red_read_q == 2'd0 && dut.red_last_sr_q == 6'd0 &&
              dut.final_read_q == 9'd0 && dut.mul_rem_q == 4'd0 &&
              dut.red_rem_q == 4'd0);
      assert (g_mul_v == 7'd0 && d_mul_v == 7'd0);
      for (int l = 1; l < IntMulLanes; l++) assert (d_mul_v_all[l] == 7'd0);
      assert (g_red_v == 6'd0 && d_red_v == 6'd0);
      assert (g_fix_v == 5'd0);
      assert (!gold.u_div.busy_q && !gold.u_div.o_valid && d_div_busy == 4'd0 &&
              d_div_oval == 4'd0 && !dut.div_launch_valid_q &&
              dut.div_lane_busy_q == 4'd0 && dut.div_lane_done_q == 4'd0);
      assert (!gold.mul_lane_valid && dut.mul_lane_valid == '0);
      assert (!gold.u_red.i_valid && !dut.u_red.i_valid);
      assert (!gold.u_fixed.i_valid);
      assert (!gold.u_div.i_valid && d_div_ival == 4'd0);

      // Immutable transaction configuration invariants on both gold and dut.
      assert (mask_insn_q[6:0] == 7'h57 && riscv_pkg::vector_int_exec_ok(mask_insn_q));
      assert (mask_vl_q <= (16'(VLEN) >> mask_sew_q) && mask_vl_q <= 16'(VLEN));
      assert (mask_empty_q == (mask_vstart_q >= mask_vl_q));
      assert (gold.insn_q == mask_insn_q && dut.insn_q == mask_insn_q);
      assert (gold.sew_q == mask_sew_q && dut.sew_q == mask_sew_q);
      assert (gold.lmul_q == mask_lmul_q && dut.lmul_q == mask_lmul_q);
      assert (gold.vl_q == mask_vl_q && dut.vl_q == mask_vl_q);
      assert (gold.vstart_q == mask_vstart_q && dut.vstart_q == mask_vstart_q);
      assert (gold.limit_q == mask_vl_q);
      assert (gold.vd == mask_vd_q && dut.vd == mask_vd_q);
      assert (gold.vs2 == mask_vs2_q && dut.vs2 == mask_vs2_q);
      assert (gold.mask_scan == mask_scan_q && dut.mask_scan == mask_scan_q);
      assert (gold.id_op == mask_id_q && dut.id_op == mask_id_q);
      assert ((gold.mask_scan || gold.iota || gold.id_op) && dut.mask_unit_op);
      assert (gold.mask_op == mask_op_exp_q && dut.mask_op == mask_op_exp_q);
      assert (mask_op_exp_q >= vec_pkg::VK_SBF && mask_op_exp_q <= vec_pkg::VK_ID);
      assert (g_ms_rem >= 16'd1 && d_ms_rem < g_ms_rem);

      // Check completion and writeback every cycle. The expected idle pin
      // requires all scheduled beats to be done and no write at the boundary.
      // Check the address, byte enables and written bytes against the reference.
      p_mask_completion : assert (dut.o_idle == (mask_wb_all_done_q && !mask_exp_we_q));
      assert (dut.o_we == mask_exp_we_q);
      if (mask_exp_we_q) begin
        assert (dut.o_waddr == mask_exp_waddr_q);
        assert (dut.o_wbe == mask_exp_wbe_q);
        assert (mask_exp_wbe_q != '0);
        for (int unsigned b = 0; b < Bytes; b++) begin
          if (mask_exp_wbe_q[b]) assert (dut.o_wdata[8*b+:8] == mask_exp_wdata_q[8*(b&7)+:8]);
        end
      end

      if (mask_empty_q) begin
        // Empty body (vstart >= vl): dut exits in PRE with zero writes while
        // gold traverses PRE_RD -> SNAP -> ADDRESS -> IDLE with zero writes.
        assert (ist inside {5'd2, 5'd3, 5'd4});
        assert (gold.idx_q == mask_vstart_q && !gold.we_q && g_msk_v == 3'd0);
        assert (!gold.u_mask.i_valid);
        assert (dut.state == 6'd0 && !dut.we_q && !mask_exp_we_q && mask_wb_all_done_q &&
                d_msk_v == 3'd0 && !dut.u_mask.i_valid);
      end else begin
        // Nonempty body: prove exact beat bounds, independent age-2 SNAP
        // capture from dut_rdata, concrete u_mask pipeline stages and carry
        // state, complete registered boundary writebacks, and completion
        // strictly ahead of gold.
        assert (mask_vl_q != 16'd0 && mask_vstart_q < mask_vl_q);
        assert (mask_start_beat_q ==
                (mask_scan_q ? 6'(mask_vstart_q >> 6) : 6'(mask_vstart_q >> (3 - mask_sew_q))));
        assert (mask_last_beat_q ==
                (mask_scan_q ? 6'((mask_vl_q - 16'd1) >> 6) :
                 6'((mask_vl_q - 16'd1) >> (3 - mask_sew_q))));
        assert (mask_start_beat_q <= mask_last_beat_q);
        if (mask_scan_q)
          assert (mask_last_beat_q < 6'(IntLanes));
          else assert (mask_last_beat_q <= 6'(Bytes - 1));
        assert (dut.ms_start_beat_q == mask_start_beat_q && dut.ms_last_beat_q == mask_last_beat_q);
        assert (dut.ml_first_beat_q == IntLaneBits'(mask_vstart_q >> 6));
        assert (dut.ml_last_beat_q == IntLaneBits'((mask_vl_q - 16'd1) >> 6));
        assert (dut.ml_last_bit_q == 6'(mask_vl_q - 16'd1));
        assert (dut.ms_vstart_lo_q ==
                ((mask_sew_q == 2'd0) ? mask_vstart_q[2:0] :
                 (mask_sew_q == 2'd1) ? {1'b0, mask_vstart_q[1:0]} :
                 (mask_sew_q == 2'd2) ? {2'b00, mask_vstart_q[0]} : 3'd0));
        assert (dut.ms_last_lo_q ==
                ((mask_sew_q == 2'd0) ? 3'(mask_vl_q - 16'd1) :
                 (mask_sew_q == 2'd1) ? {1'b0, 2'(mask_vl_q - 16'd1)} :
                 (mask_sew_q == 2'd2) ? {2'b00, 1'(mask_vl_q - 16'd1)} : 3'd0));

        // Gold element-by-element state invariants.
        assert (ist inside {5'd2, 5'd3, 5'd4, 5'd5, 5'd6, 5'd7, 5'd8, 5'd9,
                            5'd14, 5'd15, 5'd19, 5'd20, 5'd21});
        assert ((ist == 5'd2) == (dut.state == 6'd2));
        assert ((ist == 5'd3) == (dut.state == 6'd3));
        if (ist == 5'd2)
          assert (int_age_q == 2'd1);
          else assert (int_age_q == 2'd2);
        if (ist inside {5'd2, 5'd3}) begin
          assert (gold.idx_q == mask_vstart_q);
          assert (dut.raddr_q == {5'd0, mask_vd_q, mask_insn_q[19:15], mask_vs2_q});
          assert (gold.raddr_q == dut.raddr_q);
        end else if (ist == 5'd4) begin
          assert (gold.idx_q >= mask_vstart_q && gold.idx_q <= mask_vl_q);
        end else begin
          assert (gold.idx_q >= mask_vstart_q && gold.idx_q < mask_vl_q);
        end
        if (ist == 5'd15)
          assert ($onehot(g_msk_v));
          else assert (g_msk_v == 3'd0);
        if (ist inside {5'd9, 5'd14, 5'd15, 5'd19}) assert (!gold.sat_q);
        if (ist != 5'd20) assert (!gold.we_q);

        // DUT 64-bit mask-unit state, snapshot, and completion invariants.
        assert (dut.state inside {6'd0, 6'd2, 6'd3, 6'd30, 6'd31});
        assert (mask_snap_done_q == !(dut.state inside {6'd2, 6'd3}));
        assert (mask_wb_all_done_q == (dut.state == 6'd0));
        if (mask_snap_done_q) begin
          assert (dut.mask2_q == mask_snap_vs2_q);
          assert (dut.mask0_q == mask_snap_v0_q);
          if (mask_scan_q) assert (dut.regs_q[2] == mask_snap_vd_q);
        end
        assert (mask_carry_valid_q ==
                (dut.state == 6'd0 ||
                 ((dut.state == 6'd30 || dut.state == 6'd31) &&
                  (d_msk_v[2] || dut.ms_wb_beat_q > mask_start_beat_q))));
        if (dut.state inside {6'd2, 6'd3}) begin
          assert (!dut.we_q && !mask_exp_we_q && d_msk_v == 3'd0 && !dut.u_mask.i_valid);
          assert (dut.ms_first_q && dut.ms_beat_q == mask_start_beat_q &&
                  dut.ms_wb_beat_q == mask_start_beat_q);
        end else if (dut.state == 6'd30) begin
          assert (dut.u_mask.i_valid);
          assert (dut.ms_beat_q >= mask_start_beat_q && dut.ms_beat_q <= mask_last_beat_q);
          ms_fed = dut.ms_beat_q - mask_start_beat_q;
          assert (dut.ms_first_q == (ms_fed == 6'd0));
          if (ms_fed == 6'd0) begin
            assert (d_msk_v == 3'b000 && dut.ms_wb_beat_q == mask_start_beat_q && !dut.we_q &&
                    !mask_exp_we_q);
          end else if (ms_fed == 6'd1) begin
            assert (d_msk_v == 3'b001 && dut.ms_wb_beat_q == mask_start_beat_q && !dut.we_q &&
                    !mask_exp_we_q);
          end else if (ms_fed == 6'd2) begin
            assert (d_msk_v == 3'b011 && dut.ms_wb_beat_q == mask_start_beat_q && !dut.we_q &&
                    !mask_exp_we_q);
          end else begin
            assert (d_msk_v == 3'b111 && dut.ms_wb_beat_q == dut.ms_beat_q - 6'd3);
            if (ms_fed == 6'd3) assert (!dut.we_q && !mask_exp_we_q);
          end

          // Concrete u_mask input verification against independent SNAP data.
          assert (dut.u_mask.i_first == (dut.ms_beat_q == mask_start_beat_q));
          assert (dut.u_mask.i_op == mask_op_exp_q);
          assert (dut.u_mask.i_sew == vec_pkg::sew_e'(mask_sew_q));
          assert (dut.u_mask.i_b == 64'd0);
          ms_a_ref = ref_mask_slice_a(mask_snap_vs2_q, mask_scan_q, mask_sew_q, dut.ms_beat_q);
          ms_act_ref = ref_mask_slice_act(
            mask_snap_v0_q,
            mask_insn_q[25],
            mask_scan_q,
            mask_sew_q,
            mask_vl_q,
            mask_vstart_q,
            dut.ms_beat_q
          );
          assert (dut.u_mask.i_act == ms_act_ref);
          if (mask_scan_q) begin
            assert (dut.u_mask.i_a == ms_a_ref);
          end else begin
            assert (dut.u_mask.i_a[63:8] == 56'd0);
            for (int k = 0; k < 8; k++) begin
              if (k < (8 >> mask_sew_q)) assert (dut.u_mask.i_a[k] == ms_a_ref[k]);
            end
          end
        end else if (dut.state == 6'd31) begin
          assert (!dut.u_mask.i_valid && !dut.ms_first_q);
          assert (d_msk_v != 3'b000 && d_msk_v != 3'b101);
          assert (dut.ms_wb_beat_q >= mask_start_beat_q && dut.ms_wb_beat_q <= mask_last_beat_q);
          assert ((7'(dut.ms_wb_beat_q) + 7'($countones(
              d_msk_v
          ))) == (7'(mask_last_beat_q) + 7'd1));
          if (d_msk_v == 3'b100)
            assert (dut.ms_wb_beat_q == mask_last_beat_q);
            else if (d_msk_v[2]) assert (dut.ms_wb_beat_q < mask_last_beat_q);
          if (!d_msk_v[2] || dut.ms_wb_beat_q == mask_start_beat_q)
            assert (!dut.we_q && !mask_exp_we_q);
        end else begin
          // dut.state == IDLE during mask_txn_q: all beats [start..last] done.
          assert (d_msk_v == 3'd0 && !dut.u_mask.i_valid);
          assert (dut.ms_wb_beat_q == 6'(mask_last_beat_q + 6'd1));
        end

        // Concrete uncut dut.u_mask stage-0, stage-1, carry-state, and o_result
        // inductive invariants against the independent RVV 1.0 reference.
        if (dut.state == 6'd30 || dut.state == 6'd31) begin
          ms_sr_b0 = (dut.state == 6'd30) ? (dut.ms_beat_q - 6'd1) : mask_last_beat_q;
          ms_sr_b1 = (dut.state == 6'd30) ? (dut.ms_beat_q - 6'd2) :
              (d_msk_v[0] ? (mask_last_beat_q - 6'd1) : mask_last_beat_q);
          if (d_msk_v[0]) begin
            ms_a_ref = ref_mask_slice_a(mask_snap_vs2_q, mask_scan_q, mask_sew_q, ms_sr_b0);
            ms_act_ref = ref_mask_slice_act(
              mask_snap_v0_q,
              mask_insn_q[25],
              mask_scan_q,
              mask_sew_q,
              mask_vl_q,
              mask_vstart_q,
              ms_sr_b0
            );
            assert (dut.u_mask.s0_first == (ms_sr_b0 == mask_start_beat_q));
            assert (dut.u_mask.s0_op == mask_op_exp_q);
            assert (dut.u_mask.s0_sew == vec_pkg::sew_e'(mask_sew_q));
            assert (dut.u_mask.s0_act == ms_act_ref);
            if (mask_scan_q) begin
              assert (dut.u_mask.s0_a == ms_a_ref);
            end else begin
              assert (dut.u_mask.s0_a[63:8] == 56'd0);
              for (int k = 0; k < 8; k++) begin
                if (k < (8 >> mask_sew_q)) assert (dut.u_mask.s0_a[k] == ms_a_ref[k]);
              end
              assert (dut.ms_act_sr_q[0] == ms_act_ref[7:0]);
            end
          end
          if (d_msk_v[1]) begin
            ms_a_ref = ref_mask_slice_a(mask_snap_vs2_q, mask_scan_q, mask_sew_q, ms_sr_b1);
            ms_act_ref = ref_mask_slice_act(
              mask_snap_v0_q,
              mask_insn_q[25],
              mask_scan_q,
              mask_sew_q,
              mask_vl_q,
              mask_vstart_q,
              ms_sr_b1
            );
            ms_x1_ref = ms_a_ref & ms_act_ref;
            assert (dut.u_mask.s1_first == (ms_sr_b1 == mask_start_beat_q));
            assert (dut.u_mask.s1_op == mask_op_exp_q);
            assert (dut.u_mask.s1_sew == vec_pkg::sew_e'(mask_sew_q));
            assert (dut.u_mask.s1_act == ms_act_ref);
            if (mask_scan_q) begin
              ms_f1_ref  = 1'b0;
              ms_low_ref = 64'd0;
              ms_bel_ref = 64'd0;
              for (int j = 0; j < 64; j++) begin
                ms_bel_ref[j] = !ms_f1_ref && !ms_x1_ref[j];
                ms_low_ref[j] = !ms_f1_ref && ms_x1_ref[j];
                if (ms_x1_ref[j]) ms_f1_ref = 1'b1;
              end
              assert (dut.u_mask.s1_any == ms_f1_ref);
              assert (dut.u_mask.s1_lowest == ms_low_ref);
              assert (dut.u_mask.s1_below == ms_bel_ref);
            end else begin
              ms_wpop_ref = 4'd0;
              for (int k = 0; k < 8; k++) begin
                ms_pref_ref[k] = ms_wpop_ref;
                if (k < (8 >> mask_sew_q) && ms_x1_ref[k]) ms_wpop_ref = ms_wpop_ref + 4'd1;
              end
              for (int k = 0; k < 8; k++) assert (dut.u_mask.s1_prefix[k] == ms_pref_ref[k]);
              assert (dut.u_mask.s1_word_pop == ms_wpop_ref);
              assert (dut.ms_act_sr_q[1] == ms_act_ref[7:0]);
            end
          end
        end

        if (mask_carry_valid_q) begin
          assert (dut.u_mask.found_q == mask_ref_found_q);
          assert (dut.u_mask.count_q == mask_ref_count_q);
          assert (dut.u_mask.index_q == mask_ref_index_q);
          if (mask_id_q) begin
            ms_done_beats = (dut.state == 6'd0) ?
                ((7'(mask_last_beat_q) - 7'(mask_start_beat_q)) + 7'd1) :
                ((7'(dut.ms_wb_beat_q) - 7'(mask_start_beat_q)) + (d_msk_v[2] ? 7'd1 : 7'd0));
            assert (mask_ref_index_q == IntMaskCountBits'(ms_done_beats << (3 - mask_sew_q)));
          end
        end

        if ((dut.state == 6'd30 || dut.state == 6'd31) && dut.mask_valid) begin
          assert (dut.u_mask.o_result == mask_ref_res_q);
          if (!mask_scan_q) begin
            ms_act_ref = ref_mask_slice_act(
              mask_snap_v0_q,
              mask_insn_q[25],
              1'b0,
              mask_sew_q,
              mask_vl_q,
              mask_vstart_q,
              dut.ms_wb_beat_q
            );
            assert (dut.ms_wb_elem_act == ms_act_ref[7:0]);
            if (mask_id_q) begin
              // Prove absolute RVV 1.0 index independently of dut.mask_result.
              ms_wb_base = 16'(dut.ms_wb_beat_q - mask_start_beat_q) << (3 - mask_sew_q);
              case (mask_sew_q)
                2'd0:
                for (int k = 0; k < 8; k++) begin
                  ms_id_lane_exp = ms_wb_base + 16'(k);
                  assert (mask_ref_res_q[8*k+:8] == ms_id_lane_exp[7:0]);
                end
                2'd1:
                for (int k = 0; k < 4; k++) begin
                  ms_id_lane_exp = ms_wb_base + 16'(k);
                  assert (mask_ref_res_q[16*k+:16] == ms_id_lane_exp[15:0]);
                end
                2'd2:
                for (int k = 0; k < 2; k++) begin
                  ms_id_lane_exp = ms_wb_base + 16'(k);
                  assert (mask_ref_res_q[32*k+:32] == {16'd0, ms_id_lane_exp});
                end
                default: assert (mask_ref_res_q == {48'd0, ms_wb_base});
              endcase
            end
          end
        end
      end
    end else if (perm_txn_q) begin
      // ---------------------------------------------------------------------
      // 4d. Active slide / gather / compress transaction (perm_txn_q == 1)
      // ---------------------------------------------------------------------
      assert (!red_dut_wrote_q);
      assert (int_age_q >= 2'd1);
      assert (!gold.o_idle);
      if (!i_rst) assert (!gold.accept && !dut.accept);
      assert (!gold.o_sat && !dut.o_sat);
      assert (!gold.o_stream_ready && !dut.o_stream_ready);
      assert (!gold.o_final_read && !dut.o_final_read);
      assert (gold.gm_read_q == 2'd0 && gold.gm_valid_q == 7'd0 &&
              gold.red_read_q == 2'd0 && gold.red_last_sr_q == 6'd0 &&
              gold.final_read_q == 9'd0);
      assert (dut.gm_read_q == 2'd0 && dut.gm_valid_q == 7'd0 &&
              dut.red_read_q == 2'd0 && dut.red_last_sr_q == 6'd0 &&
              dut.final_read_q == 9'd0 && dut.mul_rem_q == 4'd0 &&
              dut.red_rem_q == 4'd0);
      assert (g_mul_v == 7'd0 && d_mul_v == 7'd0);
      for (int l = 1; l < IntMulLanes; l++) assert (d_mul_v_all[l] == 7'd0);
      assert (g_red_v == 6'd0 && d_red_v == 6'd0);
      assert (g_msk_v == 3'd0 && d_msk_v == 3'd0);
      assert (g_fix_v == 5'd0);
      assert (!gold.u_div.busy_q && !gold.u_div.o_valid && d_div_busy == 4'd0 &&
              d_div_oval == 4'd0 && !dut.div_launch_valid_q &&
              dut.div_lane_busy_q == 4'd0 && dut.div_lane_done_q == 4'd0);
      assert (!gold.mul_lane_valid && dut.mul_lane_valid == '0);
      assert (!gold.u_mask.i_valid && !dut.u_mask.i_valid);
      assert (!gold.u_red.i_valid && !dut.u_red.i_valid);
      assert (!gold.u_fixed.i_valid);
      assert (!gold.u_div.i_valid && d_div_ival == 4'd0);

      // Immutable transaction configuration invariants on both gold and dut.
      assert (perm_insn_q[6:0] == 7'h57 && riscv_pkg::vector_int_exec_ok(perm_insn_q));
      assert (perm_vlmax_q != '0 && 16'(perm_vlmax_q) <= (16'(VLEN) >> perm_sew_q));
      assert (perm_vl_q <= 16'(perm_vlmax_q) && perm_vl_q <= 16'(VLEN));
      assert (perm_empty_q == (perm_vstart_q >= perm_vl_q));
      assert ($onehot({perm_slide, perm_gather, perm_compress}));
      assert (gold.insn_q == perm_insn_q && dut.insn_q == perm_insn_q);
      assert (gold.sew_q == perm_sew_q && dut.sew_q == perm_sew_q);
      assert (gold.lmul_q == perm_lmul_q && dut.lmul_q == perm_lmul_q);
      assert (gold.vl_q == perm_vl_q && dut.vl_q == perm_vl_q);
      assert (gold.vstart_q == perm_vstart_q && dut.vstart_q == perm_vstart_q);
      assert (gold.vlmax_q == perm_vlmax_q && dut.vlmax_q == perm_vlmax_q);
      assert (gold.scalar_q == perm_scalar_q && dut.scalar_q == perm_scalar_q);
      assert (gold.limit_q == perm_vl_q);
      assert (gold.vd == perm_vd_q && dut.vd == perm_vd_q);
      assert (gold.vs1 == perm_vs1_q && dut.vs1 == perm_vs1_q);
      assert (gold.vs2 == perm_vs2_q && dut.vs2 == perm_vs2_q);
      assert (gold.compress == perm_compress && dut.compress == perm_compress);
      assert (gold.permute == (perm_slide || perm_gather));
      assert (dut.slide_op == perm_slide && dut.gather_op == perm_gather);
      assert (dut.slide_up == perm_sl_up && dut.slide1 == perm_sl_1);
      assert (dut.slide_down == (perm_slide && !perm_sl_up));
      assert (dut.gather_scalar == perm_ga_sc && dut.gather_ei16 == perm_ei16);
      assert (perm_ga_single_q == ((perm_lmul_q == 3'd0) || perm_lmul_q[2]));
      assert (perm_ga_bw == (dut.gather_ei16 ? 2'd1 : perm_sew_q));
      assert (g_perm_rem >= 16'd1 && d_perm_rem < g_perm_rem);

      // Complete registered executor boundary writeback verification on EVERY
      // cycle of perm_txn_q: exact two-way o_we, address, byte enables, and
      // every enabled byte of o_wdata checked against the independent ref.
      assert (dut.o_we == perm_exp_we_q);
      if (perm_exp_we_q) begin
        assert (dut.o_waddr == perm_exp_waddr_q);
        assert (dut.o_wbe == perm_exp_wbe_q);
        assert (perm_exp_wbe_q != '0);
        for (int unsigned b = 0; b < Bytes; b++) begin
          if (perm_exp_wbe_q[b]) assert (dut.o_wdata[8*b+:8] == perm_exp_wdata_q[8*b+:8]);
        end
      end

      if (perm_empty_q) begin
        assert (ist inside {5'd2, 5'd3, 5'd4});
        assert (gold.idx_q == perm_vstart_q && !gold.we_q);
        assert (dut.state == 6'd0 && !dut.we_q && !perm_exp_we_q && perm_wb_done_q);
      end else begin
        assert (perm_vl_q != 16'd0 && perm_vstart_q < perm_vl_q);
        assert (perm_first_g_q == 3'((perm_vstart_q << perm_sew_q) >> IntByteBits));
        assert (perm_last_g_q == 3'(((perm_vl_q - 16'd1) << perm_sew_q) >> IntByteBits));
        assert (perm_first_g_q <= perm_last_g_q);
        assert (perm_start_g_q == (perm_sl_up ? perm_last_g_q : perm_first_g_q));
        assert (perm_end_g_q == (perm_sl_up ? perm_first_g_q : perm_last_g_q));
        assert (16'(perm_last_g_q - perm_first_g_q) < (perm_vl_q - perm_vstart_q));

        // Gold element-by-element state invariants.
        if (perm_compress)
          assert (ist inside {5'd2, 5'd3, 5'd4, 5'd5, 5'd6, 5'd7, 5'd8, 5'd9,
                              5'd14, 5'd19, 5'd20, 5'd21});
          else
            assert (ist inside {5'd2, 5'd3, 5'd4, 5'd5, 5'd6, 5'd7, 5'd8, 5'd9,
                              5'd10, 5'd11, 5'd12, 5'd13, 5'd14, 5'd19, 5'd20, 5'd21});
        if (ist == 5'd2)
          assert (int_age_q == 2'd1);
          else assert (int_age_q == 2'd2);
        if (ist inside {5'd2, 5'd3})
          assert (gold.idx_q == perm_vstart_q);
          else if (ist == 5'd4)
            assert (gold.idx_q >= perm_vstart_q && gold.idx_q <= perm_vl_q);
            else assert (gold.idx_q >= perm_vstart_q && gold.idx_q < perm_vl_q);
        if (ist inside {5'd9, 5'd10, 5'd11, 5'd12, 5'd13, 5'd14, 5'd19}) assert (!gold.sat_q);
        if (ist != 5'd20) assert (!gold.we_q);

        if (perm_slide) begin
          // Full-VLEN beat-parallel 2-stage barrel-shifted slide invariants.
          assert (dut.state inside {6'd0, 6'd22});
          assert (perm_wb_done_q == (dut.state == 6'd0 || dut.sl_done_q));
          assert (perm_exp_sl_g_q >= perm_first_g_q && perm_exp_sl_g_q <= perm_last_g_q);
          assert (dut.sl_up_q == perm_sl_up && dut.sl_1_q == perm_sl_1 &&
                  dut.sl_off_oob_q == perm_sl_oob_c && dut.sl_byte_zero_q == perm_sl_bzero_c &&
                  dut.sl_first_g_q == perm_first_g_q && dut.sl_last_g_q == perm_last_g_q &&
                  dut.sl_reg_off_q == perm_sl_roff_c && dut.sl_byte_off_q == perm_sl_boff_c &&
                  dut.sl_dlim_reg_q == perm_sl_dlim_c[IntMaskBits:IntByteBits] &&
                  dut.sl_dlim_byte_q == perm_sl_dlim_c[IntByteBits-1:0] &&
                  dut.sl_rshift_q == perm_sl_rshift_c &&
                  dut.sl_vstart_blo_q == perm_vstart_blo_c &&
                  dut.sl_vlm1_blo_q == perm_vlm1_blo_c &&
                  dut.sl_vlm1_bhi_q == perm_vlm1_bhi_c);
          if (dut.state == 6'd22) begin
            assert (dut.sl_iss_q || (|dut.sl_rd_v_q) || dut.sl_s1_v_q || dut.sl_done_q);
            if (dut.sl_done_q) begin
              assert (!dut.sl_iss_q && dut.sl_rd_v_q == 2'b00 && !dut.sl_s1_v_q &&
                      perm_exp_sl_g_q == perm_end_g_q);
            end else if (!dut.sl_s1_v_q) begin
              assert (perm_exp_sl_g_q == perm_start_g_q);
              if (!dut.sl_cap_v0_q) assert (dut.sl_rd_v_q[1] && dut.sl_ex_g_q == perm_start_g_q);
            end
            if (dut.sl_cap_v0_q) begin
              assert (!dut.sl_rd_v_q[1] && !dut.sl_s1_v_q && !dut.sl_done_q &&
                      !perm_v0_cap_q && !dut.we_q && !perm_exp_we_q && dut.raddr_q[3] == 5'd0);
              if (dut.sl_rd_v_q[0])
                assert (int_age_q == 2'd2 && dut.sl_r1_g_q == perm_start_g_q);
                else assert (dut.sl_iss_q && dut.sl_g_q == perm_start_g_q);
            end else begin
              assert (perm_v0_cap_q && int_age_q == 2'd2 && dut.mask0_q == perm_snap_v0_q);
            end
            if (dut.sl_iss_q) begin
              assert (dut.sl_g_q >= perm_first_g_q && dut.sl_g_q <= perm_last_g_q);
              assert (dut.raddr_q[1:0] == ref_perm_sl_pair(
                  perm_vs2_q, dut.sl_g_q, perm_sl_up, perm_sl_roff_c, perm_sl_bzero_c
              ));
            end
            if (dut.sl_rd_v_q[0]) begin
              assert (int_age_q == 2'd2);
              assert (dut.sl_r1_g_q >= perm_first_g_q && dut.sl_r1_g_q <= perm_last_g_q);
              if (dut.sl_iss_q)
                assert (dut.sl_r1_g_q != perm_end_g_q &&
                        dut.sl_r1_g_q ==
                        (perm_sl_up ? (dut.sl_g_q + 3'd1) : (dut.sl_g_q - 3'd1)));
                else assert (dut.sl_r1_g_q == perm_end_g_q);
            end
            if (dut.sl_rd_v_q[1]) begin
              assert (int_age_q == 2'd2);
              assert (dut.sl_ex_g_q >= perm_first_g_q && dut.sl_ex_g_q <= perm_last_g_q);
              if (dut.sl_rd_v_q[0])
                assert (dut.sl_ex_g_q != perm_end_g_q &&
                        dut.sl_ex_g_q ==
                        (perm_sl_up ? (dut.sl_r1_g_q + 3'd1) : (dut.sl_r1_g_q - 3'd1)));
                else assert (!dut.sl_iss_q && dut.sl_ex_g_q == perm_end_g_q);
            end
            if (dut.sl_s1_v_q) begin
              assert (int_age_q == 2'd2);
              assert (dut.sl_s1_g_q == perm_exp_sl_g_q);
              assert (dut.sl_s1_g_q >= perm_first_g_q && dut.sl_s1_g_q <= perm_last_g_q);
              if (dut.sl_rd_v_q[1])
                assert (dut.sl_s1_g_q != perm_end_g_q &&
                        dut.sl_s1_g_q ==
                        (perm_sl_up ? (dut.sl_ex_g_q + 3'd1) : (dut.sl_ex_g_q - 3'd1)));
                else assert (!dut.sl_iss_q && !dut.sl_rd_v_q[0] && dut.sl_s1_g_q == perm_end_g_q);
              assert (dut.sl_s1_q == ref_perm_sl_coarse(
                  perm_sl_hi_q, perm_sl_lo_q, perm_sl_rshift_c
              ));
              assert (dut.sl_s1_wbe_q == perm_sl_s1_wbe_c);
              assert (dut.sl_s1_zero_q == perm_sl_s1_zero_c);
              assert (dut.sl_s1_ins_q == perm_sl_s1_ins_c);
            end
          end else begin
            assert (!dut.we_q && !perm_exp_we_q && !dut.sl_done_q &&
                    perm_exp_sl_g_q == perm_end_g_q);
          end
        end else if (perm_gather && perm_ga_sc) begin
          // Full-VLEN beat-parallel scalar gather (vrgather.vx/.vi).
          assert (dut.state inside {6'd0, 6'd23});
          assert (perm_wb_done_q == (dut.state == 6'd0 || dut.ga_done_q));
          assert (perm_exp_sl_g_q >= perm_first_g_q && perm_exp_sl_g_q <= perm_last_g_q);
          if (dut.state == 6'd23) begin
            assert (dut.ga_sc_q);
            assert (dut.ga_sc_valid_q == (perm_scalar_q < 64'(perm_vlmax_q)));
            assert (dut.ga_sc_byte_q == IntByteBits'(perm_scalar_q[IntByteBits-1:0] << perm_sew_q));
            assert (dut.sl_first_g_q == perm_first_g_q && dut.sl_last_g_q == perm_last_g_q &&
                    dut.sl_vstart_blo_q == perm_vstart_blo_c &&
                    dut.sl_vlm1_bhi_q == perm_vlm1_bhi_c);
            if (dut.ga_sc_phase_q == 2'd0) begin
              assert (!dut.ga_done_q && !perm_v0_cap_q && !perm_vs2_cap_q &&
                      !dut.we_q && !perm_exp_we_q &&
                      perm_exp_sl_g_q == perm_first_g_q && dut.sl_ex_g_q == perm_exp_sl_g_q &&
                      dut.raddr_q[3] == 5'd0 &&
                      dut.raddr_q[0] == perm_vs2_q +
                          5'((perm_scalar_q[IntMaskBits-1:0] << perm_sew_q) >> IntByteBits));
            end else if (dut.ga_sc_phase_q == 2'd1) begin
              assert (int_age_q == 2'd2 && !dut.ga_done_q && !perm_v0_cap_q && !perm_vs2_cap_q &&
                      !dut.we_q && !perm_exp_we_q &&
                      perm_exp_sl_g_q == perm_first_g_q && dut.sl_ex_g_q == perm_exp_sl_g_q &&
                      dut.raddr_q[3] == 5'd0);
            end else if (dut.ga_sc_phase_q == 2'd2) begin
              assert (int_age_q == 2'd2 && !dut.ga_done_q && perm_v0_cap_q && !perm_vs2_cap_q &&
                      !dut.we_q && !perm_exp_we_q && dut.mask0_q == perm_snap_v0_q &&
                      perm_exp_sl_g_q == perm_first_g_q && dut.sl_ex_g_q == perm_exp_sl_g_q);
            end else begin
              assert (int_age_q == 2'd2 && perm_v0_cap_q && perm_vs2_cap_q &&
                      dut.mask0_q == perm_snap_v0_q && dut.a_q == perm_ga_sc_val_q &&
                      dut.sl_ex_g_q == perm_exp_sl_g_q);
              if (dut.ga_done_q) assert (perm_exp_sl_g_q == perm_last_g_q);
            end
          end else begin
            assert (!dut.we_q && !perm_exp_we_q && !dut.ga_done_q &&
                    perm_exp_sl_g_q == perm_last_g_q);
          end
        end else if (perm_gather) begin
          // Pipelined 1-element/cycle vector gather (vrgather.vv/.ei16.vv).
          assert (dut.state inside {6'd0, 6'd23});
          assert (perm_wb_done_q == (dut.state == 6'd0 || dut.ga_done_q));
          if (dut.state == 6'd23) begin
            assert (!dut.ga_sc_q && dut.ga_single_q == perm_ga_single_q &&
                    dut.ga_bw_q == perm_ga_bw);
            if (perm_ga_single_q) assert (!dut.ga_g4_v_q && !dut.ga_g5_v_q);
            assert (dut.ga_iss_q || dut.ga_r1_v_q || dut.ga_ex_v_q || dut.ga_g3_v_q ||
                    dut.ga_g4_v_q || dut.ga_g5_v_q || dut.ga_done_q);
            if (dut.ga_done_q) begin
              assert (!dut.ga_iss_q && !dut.ga_r1_v_q && !dut.ga_ex_v_q &&
                      !dut.ga_g3_v_q && !dut.ga_g4_v_q && !dut.ga_g5_v_q);
            end
            if (dut.ga_cap_q) begin
              assert (!dut.ga_ex_v_q && !dut.ga_g3_v_q && !dut.ga_g4_v_q && !dut.ga_g5_v_q &&
                      !dut.ga_done_q && !perm_v0_cap_q && !dut.we_q && !perm_exp_we_q &&
                      dut.raddr_q[3] == 5'd0 &&
                      (!perm_ga_single_q || dut.raddr_q[0] == perm_vs2_q));
              if (dut.ga_r1_v_q)
                assert (int_age_q == 2'd2 && dut.perm_r1_idx_q == perm_vstart_q[IntMaskBits-1:0]);
                else assert (dut.ga_iss_q && dut.perm_idx_q == perm_vstart_q[IntMaskBits-1:0]);
            end else begin
              assert (perm_v0_cap_q && int_age_q == 2'd2 && dut.mask0_q == perm_snap_v0_q &&
                      (!perm_ga_single_q || dut.regs_q[0] == perm_snap_vs2_q));
            end
            if (dut.ga_iss_q) begin
              assert (16'(dut.perm_idx_q) >= perm_vstart_q && 16'(dut.perm_idx_q) < perm_vl_q);
              assert (dut.raddr_q[1] ==
                      perm_vs1_q + 5'((16'(dut.perm_idx_q) << perm_ga_bw) >> IntByteBits));
            end
            if (dut.ga_r1_v_q) begin
              assert (int_age_q == 2'd2);
              assert (16'(dut.perm_r1_idx_q) >= perm_vstart_q &&
                      16'(dut.perm_r1_idx_q) < perm_vl_q);
              if (dut.ga_iss_q)
                assert (dut.perm_idx_q == dut.perm_r1_idx_q + IntMaskBits'(1));
                else assert (16'(dut.perm_r1_idx_q) == perm_vl_q - 16'd1);
            end
            if (dut.ga_ex_v_q) begin
              assert (int_age_q == 2'd2);
              assert (16'(dut.perm_ex_idx_q) >= perm_vstart_q &&
                      16'(dut.perm_ex_idx_q) < perm_vl_q);
              if (dut.ga_r1_v_q)
                assert (dut.perm_r1_idx_q == dut.perm_ex_idx_q + IntMaskBits'(1));
                else assert (!dut.ga_iss_q && 16'(dut.perm_ex_idx_q) == perm_vl_q - 16'd1);
            end
            if (dut.ga_g3_v_q) begin
              assert (int_age_q == 2'd2);
              assert (16'(dut.ga_g3_idx_q) >= perm_vstart_q && 16'(dut.ga_g3_idx_q) < perm_vl_q);
              assert (dut.ga_g3_valid_q == perm_ga_g3_valid_q &&
                      dut.ga_g3_byte_q == perm_ga_g3_byte_q);
              if (!perm_ga_single_q) assert (dut.raddr_q[0] == perm_ga_g3_reg_q);
              if (dut.ga_ex_v_q)
                assert (dut.perm_ex_idx_q == dut.ga_g3_idx_q + IntMaskBits'(1));
                else
                  assert (!dut.ga_iss_q && !dut.ga_r1_v_q &&
                        16'(dut.ga_g3_idx_q) == perm_vl_q - 16'd1);
            end
            if (dut.ga_g4_v_q) begin
              assert (int_age_q == 2'd2 && !perm_ga_single_q);
              assert (16'(dut.ga_g4_idx_q) >= perm_vstart_q && 16'(dut.ga_g4_idx_q) < perm_vl_q);
              assert (dut.ga_g4_valid_q == perm_ga_g4_valid_q &&
                      dut.ga_g4_byte_q == perm_ga_g4_byte_q);
              if (dut.ga_g3_v_q)
                assert (dut.ga_g3_idx_q == dut.ga_g4_idx_q + IntMaskBits'(1));
                else
                  assert (!dut.ga_iss_q && !dut.ga_r1_v_q && !dut.ga_ex_v_q &&
                        16'(dut.ga_g4_idx_q) == perm_vl_q - 16'd1);
            end
            if (dut.ga_g5_v_q) begin
              assert (int_age_q == 2'd2 && !perm_ga_single_q);
              assert (16'(dut.ga_g5_idx_q) >= perm_vstart_q && 16'(dut.ga_g5_idx_q) < perm_vl_q);
              assert (dut.ga_g5_valid_q == perm_ga_g5_valid_q &&
                      dut.ga_g5_byte_q == perm_ga_g5_byte_q);
              if (dut.ga_g4_v_q)
                assert (dut.ga_g4_idx_q == dut.ga_g5_idx_q + IntMaskBits'(1));
                else
                  assert (!dut.ga_iss_q && !dut.ga_r1_v_q && !dut.ga_ex_v_q && !dut.ga_g3_v_q &&
                        16'(dut.ga_g5_idx_q) == perm_vl_q - 16'd1);
            end
          end else begin
            assert (!dut.we_q && !perm_exp_we_q && !dut.ga_done_q);
          end
        end else begin
          // Pipelined 1-source-element/cycle vcompress.vm with VLEN staging buffer.
          assert (dut.state inside {6'd0, 6'd26});
          assert (perm_wb_done_q == (dut.state == 6'd0));
          assert (dut.out_idx_q == perm_cp_out_q);
          if (dut.state == 6'd26) begin
            assert (dut.cp_iss_q || dut.cp_r1_v_q || dut.cp_ex_v_q);
            assert (dut.cp_be_q == perm_cp_be_q);
            assert (dut.cp_elem_be_q == perm_cp_elem_be_c);
            for (int unsigned b = 0; b < Bytes; b++) begin
              if (perm_cp_be_q[b]) assert (dut.cp_buf_q[8*b+:8] == perm_cp_buf_q[8*b+:8]);
            end
            if (dut.cp_cap_q) begin
              assert (!dut.cp_ex_v_q && !perm_v0_cap_q && !dut.we_q && !perm_exp_we_q &&
                      dut.raddr_q[1] == perm_vs1_q && dut.raddr_q[3] == 5'd0 &&
                      perm_cp_be_q == '0 && perm_cp_out_q == 16'd0);
              if (dut.cp_r1_v_q)
                assert (int_age_q == 2'd2 && dut.perm_r1_idx_q == perm_vstart_q[IntMaskBits-1:0]);
                else assert (dut.cp_iss_q && dut.perm_idx_q == perm_vstart_q[IntMaskBits-1:0]);
            end else begin
              assert (perm_v0_cap_q && int_age_q == 2'd2 &&
                      dut.mask1_q == perm_snap_vs1_q && dut.mask0_q == perm_snap_v0_q);
            end
            if (dut.cp_iss_q) begin
              assert (16'(dut.perm_idx_q) >= perm_vstart_q && 16'(dut.perm_idx_q) < perm_vl_q);
              assert (dut.raddr_q[0] ==
                      perm_vs2_q + 5'((16'(dut.perm_idx_q) << perm_sew_q) >> IntByteBits));
            end
            if (dut.cp_r1_v_q) begin
              assert (int_age_q == 2'd2);
              assert (dut.cp_r1_last_q == (16'(dut.perm_r1_idx_q) == perm_vl_q - 16'd1));
              assert (16'(dut.perm_r1_idx_q) >= perm_vstart_q &&
                      16'(dut.perm_r1_idx_q) < perm_vl_q);
              if (dut.cp_iss_q)
                assert (dut.perm_idx_q == dut.perm_r1_idx_q + IntMaskBits'(1));
                else assert (16'(dut.perm_r1_idx_q) == perm_vl_q - 16'd1);
            end
            if (dut.cp_ex_v_q) begin
              assert (dut.cp_m1_q == perm_cp_m1_c);
              assert (dut.cp_sel_q == perm_cp_sel_c);
              assert (dut.cp_sel_lane_q == {IntLanes{perm_cp_sel_c}});
              assert (dut.cp_last_q == perm_cp_last_c);
              assert (int_age_q == 2'd2);
              assert (16'(dut.perm_ex_idx_q) >= perm_vstart_q &&
                      16'(dut.perm_ex_idx_q) < perm_vl_q);
              if (dut.cp_r1_v_q)
                assert (dut.perm_r1_idx_q == dut.perm_ex_idx_q + IntMaskBits'(1));
                else assert (!dut.cp_iss_q && 16'(dut.perm_ex_idx_q) == perm_vl_q - 16'd1);
            end
          end else begin
            if (dut.o_idle) assert (!dut.we_q && !perm_exp_we_q);
          end
        end
      end
    end else if (mul_txn_q) begin
      // ---------------------------------------------------------------------
      // 4e. Active multi-lane multiply / MAC / dot / widening transaction
      //     (mul_txn_q == 1): 128/256/512b beat-parallel dut vs 64b gold
      // ---------------------------------------------------------------------
      assert (!red_dut_wrote_q);
      assert (int_age_q >= 2'd1);
      assert (!gold.o_idle);
      if (!i_rst) assert (!gold.accept && !dut.accept);
      assert (!gold.o_sat && dut.o_sat == mul_sat_q);
      if (dut.o_sat) assert (dut.o_we && dut.fractional);
      assert (gold.red_read_q == 2'd0 && gold.red_last_sr_q == 6'd0);
      assert (dut.red_read_q == 2'd0 && dut.red_last_sr_q == 6'd0 && dut.red_rem_q == 4'd0);
      assert (g_red_v == 6'd0 && d_red_v == 6'd0);
      assert (g_msk_v == 3'd0 && d_msk_v == 3'd0);
      assert (g_fix_v == 5'd0);
      assert (!gold.u_div.busy_q && !gold.u_div.o_valid && d_div_busy == 4'd0 &&
              d_div_oval == 4'd0 && !dut.div_launch_valid_q &&
              dut.div_lane_busy_q == 4'd0 && dut.div_lane_done_q == 4'd0);
      assert (!gold.u_mask.i_valid && !dut.u_mask.i_valid);
      assert (!gold.u_red.i_valid && !dut.u_red.i_valid);
      assert (!gold.u_fixed.i_valid);
      assert (!gold.u_div.i_valid && d_div_ival == 4'd0);

      // Immutable transaction configuration invariants on both gold and dut.
      assert (mul_insn_q[6:0] == 7'h57 && riscv_pkg::vector_int_exec_ok(mul_insn_q));
      assert (mul_vl_q != 16'd0 && mul_vl_q <= 16'(VLEN) && mul_vstart_q < mul_vl_q);
      assert (gold.grp_mul_op && dut.grp_mul_op);
      assert (gold.insn_q == mul_ref_word(mul_insn_q) && dut.insn_q == mul_insn_q);
      assert (gold.sew_q == mul_sew_q && dut.sew_q == mul_sew_q);
      assert (gold.lmul_q == mul_lmul_q && dut.lmul_q == mul_lmul_q);
      assert (gold.vl_q == mul_vl_q && dut.vl_q == mul_vl_q);
      assert (gold.vstart_q == mul_vstart_q && dut.vstart_q == mul_vstart_q);
      assert (gold.scalar_q == mul_scalar_q && dut.scalar_q == mul_scalar_q);
      assert (gold.wide_mul == mul_wide_q && dut.wide_mul == mul_wide_q);
      assert (gold.wide_mac == mul_mac_q && dut.wide_mac == mul_mac_q);
      assert (mul_swap_ab_q == (mul_wide_q && (gold.f6 == 6'h3f)));
      assert (mul_swap_ac_q == ((gold.f6 == 6'h29) || (gold.f6 == 6'h2b)));
      assert (mul_scalar_b_q == gold.use_scalar && dut.use_scalar == mul_scalar_b_q);
      assert (mul_offset_q == gold.offset_start && dut.offset_start == mul_offset_q);
      assert (mul_op_q == gold.rd.mul_op && dut.rd.mul_op == mul_op_q);
      assert (mul_lmul_q != 3'd4 && !(mul_wide_q && (mul_lmul_q == 3'd3 || mul_sew_q == 2'd3)));
      assert (gold.vd == mul_vd_q && dut.vd == mul_vd_q);
      assert (gold.vs1 == mul_vs1_q && dut.vs1 == mul_vs1_q);
      assert (gold.vs2 == mul_vs2_q && dut.vs2 == mul_vs2_q);
      assert (gold.raddr_q[3] == 5'd0 && dut.raddr_q[3] == 5'd0);
      assert (mul_start_beat_q <= mul_last_beat_q && mul_last_beat_q <= 7'd15);
      assert ((mul_last_beat_q >> (mul_wide_q ? IntWideDstShift : IntMulBeatShift)) <= 7'd7);
      assert (mul_g_start_beat_q <= mul_g_last_beat_q && mul_g_last_beat_q <= 7'd63);
      assert (g_mul_rem >= 8'd1 && d_mul_rem <= g_mul_rem);

      // Gold 64-bit multiply stream state invariants.
      assert (ist inside {5'd0, 5'd24, 5'd25});
      assert (gold.rd_last_q == mul_g_last_beat_q);
      assert (g_mul_v == gold.gm_valid_q);
      if (ist == 5'd24) begin
        assert (gold.rd_beat_q >= mul_g_start_beat_q && gold.rd_beat_q <= mul_g_last_beat_q);
        assert (gold.final_read_q == 9'd0);
      end else if (ist == 5'd25) begin
        assert ($onehot(gold.final_read_q));
        if (gold.final_read_q[0]) begin
          assert (gold.gm_read_q[0]);
        end else if (gold.final_read_q[1]) begin
          assert (gold.gm_read_q == 2'b10);
        end else begin
          assert (gold.gm_read_q == 2'b00);
          for (int k = 0; k < 7; k++) begin
            if (gold.final_read_q[k+2]) begin
              assert (gold.gm_valid_q[k]);
              for (int j = 0; j < k; j++) assert (!gold.gm_valid_q[j]);
            end
          end
        end
      end else begin
        assert (gold.we_q && gold.final_read_q == 9'd0 &&
                gold.gm_read_q == 2'd0 && gold.gm_valid_q == 7'd0);
      end

      // DUT 128/256/512-bit multi-lane multiply stream state, addressing,
      // active-mask, lane occupancy, and zero-false-bypass invariants.
      assert (dut.state inside {6'd0, 6'd24, 6'd25});
      assert (dut.rd_last_q == mul_last_beat_q);
      assert (d_mul_v == dut.gm_valid_q);
      for (int l = 1; l < IntMulLanes; l++) begin
        assert (d_mul_v_all[l] == (((l < IntWideMulLanes) || !mul_wide_q) ? dut.gm_valid_q : 7'd0));
      end

      // Bypass-ring cleanliness: any stale bit from a prior transaction shifts
      // out strictly before beat 0 reaches Stage 5.
      assert (mul_byp_clean_q >= 4'd3 && mul_byp_clean_q <= 4'd10);
      if (dut.gm_read_q[1]) assert (mul_byp_clean_q >= 4'd4);
      for (int k = 0; k < 5; k++) begin
        if (dut.gm_valid_q[k]) assert (mul_byp_clean_q >= 4'(k + 5));
      end
      if (dut.gm_valid_q[5] || dut.gm_valid_q[6] || (|mul_byp_from_txn_q))
        assert (mul_byp_clean_q == 4'd10);
      for (int k = 0; k < 10; k++) begin
        if (k < int'(mul_byp_clean_q))
          assert (dut.byp_valid_q[k] == mul_byp_from_txn_q[k]);
          else assert (!mul_byp_from_txn_q[k]);
      end

      if (dut.state == 6'd24) begin
        assert (dut.final_read_q == 9'd0);
        assert (dut.rd_beat_q >= mul_start_beat_q && dut.rd_beat_q <= mul_last_beat_q);
        assert (dut.rd_first_q == (dut.rd_beat_q == mul_start_beat_q));
        assert (dut.gm_read_q[0] == (dut.rd_beat_q > mul_start_beat_q));
        assert (dut.mul_rem_q == (dut.gm_read_q[0] ? 4'd8 : 4'd0));
        assert (dut.raddr_q[0] ==
                mul_vs2_q + 5'(dut.rd_beat_q >> (mul_wide_q ? IntWideSrcShift : IntMulBeatShift)));
        assert (dut.raddr_q[1] ==
                mul_vs1_q + 5'(dut.rd_beat_q >> (mul_wide_q ? IntWideSrcShift : IntMulBeatShift)));
        assert (dut.raddr_q[2] ==
                mul_vd_q + 5'(dut.rd_beat_q >> (mul_wide_q ? IntWideDstShift : IntMulBeatShift)));
        if (dut.gm_read_q[0])
          assert (mul_r1_beat_q + 7'd1 == dut.rd_beat_q);
          else
            assert (dut.gm_read_q == 2'b00 && dut.gm_valid_q == 7'd0 &&
                     mul_byp_from_txn_q == 10'd0);
      end else if (dut.state == 6'd25) begin
        assert ($onehot(dut.final_read_q));
        for (int k = 0; k < 9; k++) begin
          if (dut.final_read_q[k]) assert (dut.mul_rem_q == (k < 8 ? 4'(8 - k) : 4'd0));
        end
        if (dut.final_read_q[0]) begin
          assert (dut.gm_read_q[0] && mul_r1_beat_q == mul_last_beat_q);
        end else if (dut.final_read_q[1]) begin
          assert (dut.gm_read_q == 2'b10 && mul_ex_beat_q == mul_last_beat_q);
        end else begin
          assert (dut.gm_read_q == 2'b00);
          for (int k = 0; k < 7; k++) begin
            if (dut.final_read_q[k+2]) begin
              assert (dut.gm_valid_q[k] && mul_tag_beat_q[k] == mul_last_beat_q);
              for (int j = 0; j < k; j++) assert (!dut.gm_valid_q[j]);
            end
          end
        end
      end else begin
        assert (dut.gm_read_q == 2'd0 && dut.gm_valid_q == 7'd0 && dut.mul_rem_q == 4'd0);
        assert (dut.final_read_q == 9'd0);
      end

      // Contiguous pipeline beat progression invariants (no bubbles in STREAM_ISSUE=0).
      for (int b = 1; b < 18; b++) begin
        if ((|(mul_occ & ((19'd1 << b) - 19'd1))) && (|(mul_occ >> (b + 1)))) assert (mul_occ[b]);
      end
      if (dut.gm_read_q[1] && dut.gm_read_q[0]) assert (mul_ex_beat_q + 7'd1 == mul_r1_beat_q);
      if (dut.gm_valid_q[0] && dut.gm_read_q[1]) assert (mul_tag_beat_q[0] + 7'd1 == mul_ex_beat_q);
      for (int k = 1; k < 7; k++) begin
        if (dut.gm_valid_q[k] && dut.gm_valid_q[k-1])
          assert (mul_tag_beat_q[k] + 7'd1 == mul_tag_beat_q[k-1]);
      end
      if (mul_byp_from_txn_q[0] && dut.gm_valid_q[6])
        assert (mul_byp_beat_q[0] + 7'd1 == mul_tag_beat_q[6]);
      for (int k = 1; k < 10; k++) begin
        if (mul_byp_from_txn_q[k] && mul_byp_from_txn_q[k-1])
          assert (mul_byp_beat_q[k] + 7'd1 == mul_byp_beat_q[k-1]);
      end

      // Beat metadata, active-mask, and lane launch pin verification.
      if (dut.gm_read_q[0]) begin
        assert (mul_r1_beat_q >= mul_start_beat_q && mul_r1_beat_q <= mul_last_beat_q);
        assert (dut.r1_q.first == (mul_r1_beat_q == mul_start_beat_q));
        assert (dut.r1_q.wide == mul_wide_q && dut.r1_q.mac == mul_mac_q &&
                dut.r1_q.swap_ab == mul_swap_ab_q && dut.r1_q.swap_ac == mul_swap_ac_q &&
                dut.r1_q.scalar_b == mul_scalar_b_q && dut.r1_q.vm == mul_insn_q[25] &&
                dut.r1_q.sew == mul_sew_q && dut.r1_q.vl == mul_vl_q &&
                dut.r1_q.start == mul_vstart_q && dut.r1_q.mul_op == mul_op_q);
        assert (dut.r1_q.vd ==
                mul_vd_q + 5'(mul_r1_beat_q >> (mul_wide_q ? IntWideDstShift : IntMulBeatShift)));
        assert (dut.r1_q.lane ==
                (mul_wide_q ?
                 ((IntWideSrcBeats == 2) ? IntLaneBits'(mul_r1_beat_q[0]) :
                  IntLaneBits'(mul_r1_beat_q[1:0])) :
                 ((IntMulBeatsPerReg == 1) ? '0 : IntLaneBits'(mul_r1_beat_q[0]))));
        assert (dut.r1_q.base ==
                (16'(mul_r1_beat_q) <<
                 ((mul_wide_q ? IntWideShiftBase : IntMulShiftBase) - mul_sew_q)));
      end
      if (dut.gm_read_q[1]) begin
        assert (int_age_q == 2'd2);
        assert (mul_ex_beat_q >= mul_start_beat_q && mul_ex_beat_q <= mul_last_beat_q);
        assert (dut.ex_q.first == (mul_ex_beat_q == mul_start_beat_q));
        assert (dut.ex_q.wide == mul_wide_q && dut.ex_q.mac == mul_mac_q &&
                dut.ex_q.swap_ab == mul_swap_ab_q && dut.ex_q.swap_ac == mul_swap_ac_q &&
                dut.ex_q.scalar_b == mul_scalar_b_q && dut.ex_q.vm == mul_insn_q[25] &&
                dut.ex_q.sew == mul_sew_q && dut.ex_q.vl == mul_vl_q &&
                dut.ex_q.start == mul_vstart_q && dut.ex_q.mul_op == mul_op_q);
        assert (dut.ex_q.vd ==
                mul_vd_q + 5'(mul_ex_beat_q >> (mul_wide_q ? IntWideDstShift : IntMulBeatShift)));
        assert (dut.ex_q.lane ==
                (mul_wide_q ?
                 ((IntWideSrcBeats == 2) ? IntLaneBits'(mul_ex_beat_q[0]) :
                  IntLaneBits'(mul_ex_beat_q[1:0])) :
                 ((IntMulBeatsPerReg == 1) ? '0 : IntLaneBits'(mul_ex_beat_q[0]))));
        assert (dut.ex_q.base ==
                (16'(mul_ex_beat_q) <<
                 ((mul_wide_q ? IntWideShiftBase : IntMulShiftBase) - mul_sew_q)));
        assert (dut.mul_op == mul_op_q);
        for (int l = 0; l < IntMulLanes; l++) begin
          assert (dut.mul_lane_valid[l] == ((l == 0) || (l < IntWideMulLanes) || !mul_wide_q));
        end
        if (IntMulActW >= 32 && !i_rst)
          c_full_byte_beat : cover (!mul_wide_q && mul_sew_q == 0 && &dut.mul_act_in);
        // A full beat may have 64 active bytes.
        for (int unsigned k = 0; k < IntMulActW; k++) begin
          e_idx = dut.ex_q.base + 16'(k);
          exp_act = (k < ((mul_wide_q ? IntWideActW : IntMulActW) >> mul_sew_q)) &&
              (e_idx < mul_vl_q) && (e_idx >= mul_vstart_q) &&
              (mul_insn_q[25] || ex_mask[e_idx[IntMaskBits-1:0]]);
          assert (dut.mul_act_in[k] == exp_act);
        end
      end else begin
        assert (dut.mul_lane_valid == '0);
      end

      // Tag, bypass-ring metadata, and strict no-false-bypass proof across
      // all VLENs, SEWs, LMULs, ops, vstart, and vl in STREAM_ISSUE=0.
      for (int k = 0; k < 7; k++) begin
        if (dut.gm_valid_q[k]) begin
          assert (mul_tag_beat_q[k] >= mul_start_beat_q && mul_tag_beat_q[k] <= mul_last_beat_q);
          assert (dut.gm_tag_q[k] == {
            mul_wide_q,
            mul_mac_q,
            mul_swap_ac_q,
            mul_sew_q,
            mul_vd_q + 5'(mul_tag_beat_q[k] >> (mul_wide_q ? IntWideDstShift : IntMulBeatShift)),
            mul_wide_q ?
                ((IntWideSrcBeats == 2) ? IntLaneBits'(mul_tag_beat_q[k][0]) :
                 IntLaneBits'(mul_tag_beat_q[k][1:0])) :
                ((IntMulBeatsPerReg == 1) ? '0 : IntLaneBits'(mul_tag_beat_q[k][0]))
          });
        end
      end
      for (int k = 0; k < 10; k++) begin
        if (mul_byp_from_txn_q[k]) begin
          assert (mul_byp_beat_q[k] >= mul_start_beat_q && mul_byp_beat_q[k] <= mul_last_beat_q);
          assert (dut.byp_vd_q[k] ==
                  mul_vd_q +
                  5'(mul_byp_beat_q[k] >> (mul_wide_q ? IntWideDstShift : IntMulBeatShift)));
          if (IntMulBeatsPerReg == 2) begin
            if (!mul_byp_beat_q[k][0])
              assert (dut.byp_be_q[k][Bytes-1:Bytes/2] == '0);
              else assert (dut.byp_be_q[k][Bytes/2-1:0] == '0);
          end
        end
      end
      if (dut.gm_valid_q[5]) begin
        assert (mul_byp_clean_q == 4'd10);
        for (int k = 0; k < 9; k++) begin
          if (mul_byp_from_txn_q[k]) assert (mul_byp_beat_q[k] + 7'(k + 2) == mul_tag_beat_q[5]);
        end
      end
      if (dut.gm_valid_q[6]) begin
        assert (mul_byp_clean_q == 4'd10);
        for (int k = 0; k < 10; k++) begin
          if (mul_byp_from_txn_q[k]) assert (mul_byp_beat_q[k] + 7'(k + 1) == mul_tag_beat_q[6]);
        end
      end
      assert (dut.mul_late_z_en == '0);
      // A standalone multiply must take its own addend unchanged
      // at the input to the last stage, even for adjacent beats.
      assert (dut.wide_addend_next == dut.wide_addend_q[5]);
    end else begin
      // ---------------------------------------------------------------------
      // 4f. Active 4-lane dynamic-dispatch divide pool transaction (div_txn_q)
      // ---------------------------------------------------------------------
      assert (!red_dut_wrote_q);
      assert (int_age_q >= 2'd1);
      // The two schedules sample the same port on different cycles.
      // Either may take the fast path. A finished side must have
      // traversed its entire range and wait for its peer.
      if (gold.o_idle) p_serial_complete : assert (gold.idx_q == div_vl_q);
      if (dut.o_idle && !div_empty_q) p_pool_complete : assert (dut.div_g_q == div_last_g_q);
      if (!i_rst) assert (!gold.accept && !dut.accept);
      assert (!gold.o_sat && !dut.o_sat);
      assert (!gold.o_stream_ready && !dut.o_stream_ready);
      assert (!gold.o_final_read && !dut.o_final_read);
      assert (!dut.o_finishing);
      assert (gold.gm_read_q == 2'd0 && gold.gm_valid_q == 7'd0 &&
              gold.red_read_q == 2'd0 && gold.red_last_sr_q == 6'd0 &&
              gold.final_read_q == 9'd0);
      assert (dut.gm_read_q == 2'd0 && dut.gm_valid_q == 7'd0 &&
              dut.red_read_q == 2'd0 && dut.red_last_sr_q == 6'd0 &&
              dut.final_read_q == 9'd0 && dut.mul_rem_q == 4'd0 &&
              dut.red_rem_q == 4'd0);
      assert (g_mul_v == 7'd0 && d_mul_v == 7'd0);
      for (int l = 1; l < IntMulLanes; l++) assert (d_mul_v_all[l] == 7'd0);
      assert (g_red_v == 6'd0 && d_red_v == 6'd0);
      assert (g_msk_v == 3'd0 && d_msk_v == 3'd0);
      assert (g_fix_v == 5'd0);
      assert (!gold.mul_lane_valid && dut.mul_lane_valid == '0);
      assert (!gold.u_mask.i_valid && !dut.u_mask.i_valid);
      assert (!gold.u_red.i_valid && !dut.u_red.i_valid);
      assert (!gold.u_fixed.i_valid);

      // Immutable transaction configuration invariants on both gold and dut.
      assert (div_insn_q[6:0] == 7'h57 && riscv_pkg::vector_int_exec_ok(div_insn_q));
      assert (div_lmul_q != 3'd4 && div_vl_q <= (16'(VLEN) >> div_sew_q) && div_vl_q <= 16'(VLEN));
      assert (div_empty_q == (div_vstart_q >= div_vl_q));
      assert (gold.divide_op && dut.divide_op);
      assert (gold.insn_q == div_insn_q && dut.insn_q == div_insn_q);
      assert (gold.sew_q == div_sew_q && dut.sew_q == div_sew_q);
      assert (gold.lmul_q == div_lmul_q && dut.lmul_q == div_lmul_q);
      assert (gold.vl_q == div_vl_q && dut.vl_q == div_vl_q);
      assert (gold.vstart_q == div_vstart_q && dut.vstart_q == div_vstart_q);
      assert (gold.limit_q == div_vl_q);
      assert (gold.vd == div_vd_q && dut.vd == div_vd_q);
      assert (gold.vs1 == div_vs1_q && dut.vs1 == div_vs1_q);
      assert (gold.vs2 == div_vs2_q && dut.vs2 == div_vs2_q);
      assert (gold.raddr_q[3] == 5'd0 && dut.raddr_q[3] == 5'd0);
      p_joint_busy : assert (!gold.o_idle || !dut.o_idle);
      if (!i_rst && !div_empty_q) begin
        c_serial_first : cover (gold.o_idle && !dut.o_idle);
        c_pool_first : cover (dut.o_idle && !gold.o_idle);
      end
      assert ((g_div_rem != 16'd0) == !gold.o_idle);
      assert ((d_div_rem != 16'd0) == !dut.o_idle);

      if (div_empty_q) begin
        assert (ist inside {5'd2, 5'd3, 5'd4});
        assert (gold.idx_q == div_vstart_q && gold.idx_q >= gold.limit_q);
        assert (!gold.we_q && !gold.u_div.busy_q && !gold.u_div.o_valid && !gold.u_div.i_valid);
        assert (dut.state == 6'd0 && !dut.we_q && !dut.div_launch_valid_q &&
                dut.div_lane_busy_q == 4'd0 && dut.div_lane_done_q == 4'd0 &&
                d_div_busy == 4'd0 && d_div_oval == 4'd0 && d_div_ival == 4'd0);
      end else begin
        assert (div_vl_q != 16'd0 && div_vstart_q < div_vl_q);
        assert (div_first_g_q <= div_last_g_q);
        assert (((16'(div_first_g_q) << IntByteBits) >> div_sew_q) <= div_vstart_q &&
                div_vstart_q < (((16'(div_first_g_q) + 16'd1) << IntByteBits) >> div_sew_q));
        assert (((16'(div_last_g_q) << IntByteBits) >> div_sew_q) < div_vl_q &&
                div_vl_q <= (((16'(div_last_g_q) + 16'd1) << IntByteBits) >> div_sew_q));
        assert (dut.div_first_g_q == div_first_g_q && dut.div_last_g_q == div_last_g_q &&
                dut.div_vstart_elo_q == div_vstart_elo_q &&
                dut.div_vlm1_elo_q == div_vlm1_elo_q);
        assert (16'(div_vstart_elo_q) ==
                (div_vstart_q - ((16'(div_first_g_q) << IntByteBits) >> div_sew_q)));
        assert (16'(div_vlm1_elo_q) ==
                ((div_vl_q - 16'd1) - ((16'(div_last_g_q) << IntByteBits) >> div_sew_q)));
        assert (dut.div_g_q >= div_first_g_q && dut.div_g_q <= div_last_g_q);

        // The serial executor visits every element, including masked ones.
        assert (ist inside {5'd0, 5'd2, 5'd3, 5'd4, 5'd5, 5'd6, 5'd7, 5'd8, 5'd9,
                            5'd14, 5'd15, 5'd19, 5'd20, 5'd21});
        if (ist == 5'd2)
          assert (int_age_q == 2'd1);
          else assert (int_age_q == 2'd2);
        if (ist inside {5'd2, 5'd3})
          assert (gold.idx_q == div_vstart_q);
          else if (ist inside {5'd0, 5'd4})
            assert (gold.idx_q >= div_vstart_q && gold.idx_q <= div_vl_q);
            else assert (gold.idx_q >= div_vstart_q && gold.idx_q < div_vl_q);
        if (ist == 5'd15) begin
          assert (gold.u_div.busy_q ^ gold.u_div.o_valid);
          assert (gold.u_div.state_q <= 3'd4);
          assert (gold.u_div.busy_q == (gold.u_div.state_q != 3'd0));
        end else begin
          assert (!gold.u_div.busy_q && !gold.u_div.o_valid && gold.u_div.state_q == 3'd0);
        end
        if (ist inside {5'd9, 5'd14, 5'd15, 5'd19}) assert (!gold.sat_q);
        if (ist != 5'd20) assert (!gold.we_q);

        // DUT 4-lane divider pool invariants.
        assert (dut.state inside {6'd0, 6'd32, 6'd33, 6'd34, 6'd35, 6'd36});
        assert (dut.we_q == (dut.state == 6'd36));
        if (dut.div_cap_v0_q) begin
          assert ((dut.state inside {6'd32, 6'd33, 6'd34}) &&
                  (dut.div_g_q == div_first_g_q) && !div_v0_cap_q);
        end else begin
          assert (div_v0_cap_q && (int_age_q == 2'd2));
        end
        if (dut.state == 6'd35) begin
          assert (int_age_q == 2'd2);
          assert (dut.waddr_q == div_vd_q + {2'b00, dut.div_g_q});
          assert (div_pend_lo_q >= div_cur_lo_off_c &&
                  div_pend_lo_q <= (div_cur_hi_off_c + (IntByteBits + 1)'(1)));
          for (int unsigned i = 0; i < Bytes; i++) begin
            if (((IntByteBits + 1)'(i) < div_pend_lo_q) ||
                ((IntByteBits + 1)'(i) > div_cur_hi_off_c))
              assert (!dut.div_pending_mask_q[i]);
          end
          assert ((dut.div_pending_mask_q != '0) || dut.div_launch_valid_q ||
                  (dut.div_lane_busy_q != 4'd0) || (dut.div_lane_done_q != 4'd0));
          for (int k = 0; k < 4; k++) begin
            assert (dut.div_lane_busy_q[k] == (d_div_busy[k] ^ d_div_oval[k]));
            assert (!(d_div_busy[k] && d_div_oval[k]));
            assert (d_div_state[k] <= 3'd4);
            assert (d_div_busy[k] == (d_div_state[k] != 3'd0));
            assert (!(dut.div_lane_busy_q[k] && dut.div_lane_done_q[k]));
            assert (!(dut.div_launch_valid_q && (dut.div_launch_lane_q == 2'(k)) &&
                      (dut.div_lane_busy_q[k] || dut.div_lane_done_q[k])));
          end
        end else begin
          assert (!dut.div_launch_valid_q && dut.div_lane_busy_q == 4'd0 &&
                  dut.div_lane_done_q == 4'd0 && d_div_busy == 4'd0 &&
                  d_div_oval == 4'd0 && d_div_ival == 4'd0);
          if (dut.state == 6'd32) begin
            assert (dut.raddr_q[0] == div_vs2_q + {2'b00, dut.div_g_q} &&
                    dut.raddr_q[1] == div_vs1_q + {2'b00, dut.div_g_q});
          end else if (dut.state == 6'd34) begin
            assert (int_age_q == 2'd2);
            // The group's elements were decoded one state earlier.
            assert (dut.div_own_q == dut.div_own);
          end else if (dut.state == 6'd36) begin
            assert (int_age_q == 2'd2 && dut.waddr_q == div_vd_q + {2'b00, dut.div_g_q} &&
                    dut.wbe_q != '0);
          end
        end
      end
    end
  end
end

// ---------------------------------------------------------------------------
// 5. Stage-by-stage inductive arithmetic equivalence of dut.u_red (LANES=2/4)
//    against the independent RVV 1.0 reference (all 10 ops, all 4 SEWs).
// ---------------------------------------------------------------------------
if (IntRedLanes == 2) begin : g_red_arith_l2
  always_comb begin
    logic s0, sg1, sg2, sg3, sg4;
    logic [63:0] exp1, exp2, exp3, exp_acc;
    vec_pkg::red_op_e op1, op2, op3;
    s0      = 1'b0;
    sg1     = 1'b0;
    sg2     = 1'b0;
    sg3     = 1'b0;
    sg4     = 1'b0;
    exp1    = 64'd0;
    exp2    = 64'd0;
    exp3    = 64'd0;
    exp_acc = 64'd0;
    op1     = vec_pkg::VR_SUM;
    op2     = vec_pkg::VR_SUM;
    op3     = vec_pkg::VR_SUM;
    if (seen && red_txn_q) begin
      // Internal stage config & early-exit suppression invariants.
      if (dut.u_red.gen_l2.se_valid) begin
        assert (dut.u_red.gen_l2.se_op == red_op_exp_q &&
                dut.u_red.gen_l2.se_sew == vec_pkg::sew_e'(red_sew_q));
      end
      if (dut.u_red.gen_l2.s1_valid) begin
        assert (dut.u_red.gen_l2.s1_op == red_op_exp_q &&
                dut.u_red.gen_l2.s1_sew == vec_pkg::sew_e'(red_sew_q));
      end
      if (dut.u_red.gen_l2.s2_valid) begin
        assert (red_sew_q != 2'd3);
        assert (dut.u_red.gen_l2.s2_op == red_op_exp_q &&
                dut.u_red.gen_l2.s2_sew == vec_pkg::sew_e'(red_sew_q));
      end
      if (dut.u_red.gen_l2.s3_valid) begin
        assert (red_sew_q < 2'd2);
        assert (dut.u_red.gen_l2.s3_op == red_op_exp_q &&
                dut.u_red.gen_l2.s3_sew == vec_pkg::sew_e'(red_sew_q));
      end
      if (dut.u_red.gen_l2.s4_valid) begin
        assert (red_sew_q == 2'd0);
        assert (dut.u_red.gen_l2.s4_op == red_op_exp_q &&
                dut.u_red.gen_l2.s4_sew == vec_pkg::sew_e'(red_sew_q));
      end

      // Stage 0 (extraction from 128-bit i_word).
      if (dut.u_red.i_valid) begin
        s0 = ref_red_signed(dut.u_red.i_op);
        assert (dut.u_red.gen_l2.init_ext == ref_red_ext_init(
            dut.u_red.i_init, dut.u_red.i_op, dut.u_red.i_sew
        ));
        for (int k = 0; k < 16; k++) begin
          assert (dut.u_red.gen_l2.e_act_d[k] ==
                  ((k < (16 >> dut.u_red.i_sew)) && dut.u_red.i_act[k]));
        end
        if (dut.u_red.gen_l2.e_act_d[0])
          assert (dut.u_red.gen_l2.e0_d == ref_red_ext_elem(
              dut.u_red.i_word[63:0], dut.u_red.i_sew, s0
          ));
        if (dut.u_red.gen_l2.e_act_d[1]) begin
          case (dut.u_red.i_sew)
            vec_pkg::SEW8:
            exp1 = ref_red_ext_elem({56'd0, dut.u_red.i_word[15:8]}, vec_pkg::SEW8, s0);
            vec_pkg::SEW16:
            exp1 = ref_red_ext_elem({48'd0, dut.u_red.i_word[31:16]}, vec_pkg::SEW16, s0);
            vec_pkg::SEW32:
            exp1 = ref_red_ext_elem({32'd0, dut.u_red.i_word[63:32]}, vec_pkg::SEW32, s0);
            default: exp1 = dut.u_red.i_word[127:64];
          endcase
          assert (dut.u_red.gen_l2.e1_d == exp1);
        end
        if (dut.u_red.gen_l2.e_act_d[2]) begin
          exp2 = (dut.u_red.i_sew == vec_pkg::SEW8) ?
              ref_red_ext_elem({56'd0, dut.u_red.i_word[23:16]}, vec_pkg::SEW8, s0) :
              (dut.u_red.i_sew == vec_pkg::SEW16) ?
              ref_red_ext_elem({48'd0, dut.u_red.i_word[47:32]}, vec_pkg::SEW16, s0) :
              ref_red_ext_elem({32'd0, dut.u_red.i_word[95:64]}, vec_pkg::SEW32, s0);
          assert ((s0 ? 64'($signed(dut.u_red.gen_l2.e2_d)) : 64'(dut.u_red.gen_l2.e2_d)) == exp2);
        end
        if (dut.u_red.gen_l2.e_act_d[3]) begin
          exp3 = (dut.u_red.i_sew == vec_pkg::SEW8) ?
              ref_red_ext_elem({56'd0, dut.u_red.i_word[31:24]}, vec_pkg::SEW8, s0) :
              (dut.u_red.i_sew == vec_pkg::SEW16) ?
              ref_red_ext_elem({48'd0, dut.u_red.i_word[63:48]}, vec_pkg::SEW16, s0) :
              ref_red_ext_elem({32'd0, dut.u_red.i_word[127:96]}, vec_pkg::SEW32, s0);
          assert ((s0 ? 64'($signed(dut.u_red.gen_l2.e3_d)) : 64'(dut.u_red.gen_l2.e3_d)) == exp3);
        end
        if (dut.u_red.gen_l2.e_act_d[4])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l2.e4_d
          )) : 64'(dut.u_red.gen_l2.e4_d)) ==
              ((dut.u_red.i_sew == vec_pkg::SEW8) ? ref_red_ext_elem(
              {56'd0, dut.u_red.i_word[39:32]}, vec_pkg::SEW8, s0
          ) : ref_red_ext_elem(
              {48'd0, dut.u_red.i_word[79:64]}, vec_pkg::SEW16, s0
          )));
        if (dut.u_red.gen_l2.e_act_d[5])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l2.e5_d
          )) : 64'(dut.u_red.gen_l2.e5_d)) ==
              ((dut.u_red.i_sew == vec_pkg::SEW8) ? ref_red_ext_elem(
              {56'd0, dut.u_red.i_word[47:40]}, vec_pkg::SEW8, s0
          ) : ref_red_ext_elem(
              {48'd0, dut.u_red.i_word[95:80]}, vec_pkg::SEW16, s0
          )));
        if (dut.u_red.gen_l2.e_act_d[6])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l2.e6_d
          )) : 64'(dut.u_red.gen_l2.e6_d)) ==
              ((dut.u_red.i_sew == vec_pkg::SEW8) ? ref_red_ext_elem(
              {56'd0, dut.u_red.i_word[55:48]}, vec_pkg::SEW8, s0
          ) : ref_red_ext_elem(
              {48'd0, dut.u_red.i_word[111:96]}, vec_pkg::SEW16, s0
          )));
        if (dut.u_red.gen_l2.e_act_d[7])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l2.e7_d
          )) : 64'(dut.u_red.gen_l2.e7_d)) ==
              ((dut.u_red.i_sew == vec_pkg::SEW8) ? ref_red_ext_elem(
              {56'd0, dut.u_red.i_word[63:56]}, vec_pkg::SEW8, s0
          ) : ref_red_ext_elem(
              {48'd0, dut.u_red.i_word[127:112]}, vec_pkg::SEW16, s0
          )));
        if (dut.u_red.gen_l2.e_act_d[8]) assert (dut.u_red.gen_l2.e8_d == dut.u_red.i_word[71:64]);
        if (dut.u_red.gen_l2.e_act_d[9]) assert (dut.u_red.gen_l2.e9_d == dut.u_red.i_word[79:72]);
        if (dut.u_red.gen_l2.e_act_d[10])
          assert (dut.u_red.gen_l2.e10_d == dut.u_red.i_word[87:80]);
        if (dut.u_red.gen_l2.e_act_d[11])
          assert (dut.u_red.gen_l2.e11_d == dut.u_red.i_word[95:88]);
        if (dut.u_red.gen_l2.e_act_d[12])
          assert (dut.u_red.gen_l2.e12_d == dut.u_red.i_word[103:96]);
        if (dut.u_red.gen_l2.e_act_d[13])
          assert (dut.u_red.gen_l2.e13_d == dut.u_red.i_word[111:104]);
        if (dut.u_red.gen_l2.e_act_d[14])
          assert (dut.u_red.gen_l2.e14_d == dut.u_red.i_word[119:112]);
        if (dut.u_red.gen_l2.e_act_d[15])
          assert (dut.u_red.gen_l2.e15_d == dut.u_red.i_word[127:120]);
      end

      // Level 1 (16 -> 8).
      if (dut.u_red.gen_l2.se_valid) begin
        sg1 = ref_red_signed(dut.u_red.gen_l2.se_op);
        op1 = dut.u_red.gen_l2.se_op;
        if (dut.u_red.gen_l2.se_act[0] || dut.u_red.gen_l2.se_act[1])
          assert (dut.u_red.gen_l2.s1_l0_d == ref_red_comb64(
              op1,
              dut.u_red.gen_l2.se_act[0],
              dut.u_red.gen_l2.se_e0,
              dut.u_red.gen_l2.se_act[1],
              dut.u_red.gen_l2.se_e1
          ));
        if (dut.u_red.gen_l2.se_act[2] || dut.u_red.gen_l2.se_act[3])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l2.s1_l1_d
          )) : 64'(dut.u_red.gen_l2.s1_l1_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l2.se_act[2],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e2
              )) : 64'(dut.u_red.gen_l2.se_e2),
              dut.u_red.gen_l2.se_act[3],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e3)) : 64'(dut.u_red.gen_l2.se_e3)
          ));
        if (dut.u_red.gen_l2.se_act[4] || dut.u_red.gen_l2.se_act[5])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l2.s1_l2_d
          )) : 64'(dut.u_red.gen_l2.s1_l2_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l2.se_act[4],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e4
              )) : 64'(dut.u_red.gen_l2.se_e4),
              dut.u_red.gen_l2.se_act[5],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e5)) : 64'(dut.u_red.gen_l2.se_e5)
          ));
        if (dut.u_red.gen_l2.se_act[6] || dut.u_red.gen_l2.se_act[7])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l2.s1_l3_d
          )) : 64'(dut.u_red.gen_l2.s1_l3_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l2.se_act[6],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e6
              )) : 64'(dut.u_red.gen_l2.se_e6),
              dut.u_red.gen_l2.se_act[7],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e7)) : 64'(dut.u_red.gen_l2.se_e7)
          ));
        if (dut.u_red.gen_l2.se_act[8] || dut.u_red.gen_l2.se_act[9])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l2.s1_l4_d
          )) : 64'(dut.u_red.gen_l2.s1_l4_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l2.se_act[8],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e8
              )) : 64'(dut.u_red.gen_l2.se_e8),
              dut.u_red.gen_l2.se_act[9],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e9)) : 64'(dut.u_red.gen_l2.se_e9)
          ));
        if (dut.u_red.gen_l2.se_act[10] || dut.u_red.gen_l2.se_act[11])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l2.s1_l5_d
          )) : 64'(dut.u_red.gen_l2.s1_l5_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l2.se_act[10],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e10
              )) : 64'(dut.u_red.gen_l2.se_e10),
              dut.u_red.gen_l2.se_act[11],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e11)) : 64'(dut.u_red.gen_l2.se_e11)
          ));
        if (dut.u_red.gen_l2.se_act[12] || dut.u_red.gen_l2.se_act[13])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l2.s1_l6_d
          )) : 64'(dut.u_red.gen_l2.s1_l6_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l2.se_act[12],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e12
              )) : 64'(dut.u_red.gen_l2.se_e12),
              dut.u_red.gen_l2.se_act[13],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e13)) : 64'(dut.u_red.gen_l2.se_e13)
          ));
        if (dut.u_red.gen_l2.se_act[14] || dut.u_red.gen_l2.se_act[15])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l2.s1_l7_d
          )) : 64'(dut.u_red.gen_l2.s1_l7_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l2.se_act[14],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e14
              )) : 64'(dut.u_red.gen_l2.se_e14),
              dut.u_red.gen_l2.se_act[15],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e15)) : 64'(dut.u_red.gen_l2.se_e15)
          ));
      end

      // Level 2 (8 -> 4).
      if (dut.u_red.gen_l2.s1_valid && dut.u_red.gen_l2.s1_sew != vec_pkg::SEW64) begin
        sg2 = ref_red_signed(dut.u_red.gen_l2.s1_op);
        op2 = dut.u_red.gen_l2.s1_op;
        if (dut.u_red.gen_l2.s1_act[0] || dut.u_red.gen_l2.s1_act[1])
          assert (dut.u_red.gen_l2.s2_l0_d == ref_red_comb64(
              op2,
              dut.u_red.gen_l2.s1_act[0],
              dut.u_red.gen_l2.s1_l0,
              dut.u_red.gen_l2.s1_act[1],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l2.s1_l1)) : 64'(dut.u_red.gen_l2.s1_l1)
          ));
        if (dut.u_red.gen_l2.s1_act[2] || dut.u_red.gen_l2.s1_act[3])
          assert ((sg2 ? 64'($signed(
              dut.u_red.gen_l2.s2_l1_d
          )) : 64'(dut.u_red.gen_l2.s2_l1_d)) == ref_red_comb64(
              op2,
              dut.u_red.gen_l2.s1_act[2],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l2.s1_l2
              )) : 64'(dut.u_red.gen_l2.s1_l2),
              dut.u_red.gen_l2.s1_act[3],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l2.s1_l3)) : 64'(dut.u_red.gen_l2.s1_l3)
          ));
        if (dut.u_red.gen_l2.s1_act[4] || dut.u_red.gen_l2.s1_act[5])
          assert ((sg2 ? 64'($signed(
              dut.u_red.gen_l2.s2_l2_d
          )) : 64'(dut.u_red.gen_l2.s2_l2_d)) == ref_red_comb64(
              op2,
              dut.u_red.gen_l2.s1_act[4],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l2.s1_l4
              )) : 64'(dut.u_red.gen_l2.s1_l4),
              dut.u_red.gen_l2.s1_act[5],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l2.s1_l5)) : 64'(dut.u_red.gen_l2.s1_l5)
          ));
        if (dut.u_red.gen_l2.s1_act[6] || dut.u_red.gen_l2.s1_act[7])
          assert ((sg2 ? 64'($signed(
              dut.u_red.gen_l2.s2_l3_d
          )) : 64'(dut.u_red.gen_l2.s2_l3_d)) == ref_red_comb64(
              op2,
              dut.u_red.gen_l2.s1_act[6],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l2.s1_l6
              )) : 64'(dut.u_red.gen_l2.s1_l6),
              dut.u_red.gen_l2.s1_act[7],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l2.s1_l7)) : 64'(dut.u_red.gen_l2.s1_l7)
          ));
      end

      // Level 3 (4 -> 2).
      if (dut.u_red.gen_l2.s2_valid && dut.u_red.gen_l2.s2_sew < vec_pkg::SEW32) begin
        sg3 = ref_red_signed(dut.u_red.gen_l2.s2_op);
        op3 = dut.u_red.gen_l2.s2_op;
        if (dut.u_red.gen_l2.s2_act[0] || dut.u_red.gen_l2.s2_act[1])
          assert (dut.u_red.gen_l2.s3_l0_d == ref_red_comb64(
              op3,
              dut.u_red.gen_l2.s2_act[0],
              dut.u_red.gen_l2.s2_l0,
              dut.u_red.gen_l2.s2_act[1],
              sg3 ? 64'($signed(
                  dut.u_red.gen_l2.s2_l1)) : 64'(dut.u_red.gen_l2.s2_l1)
          ));
        if (dut.u_red.gen_l2.s2_act[2] || dut.u_red.gen_l2.s2_act[3])
          assert ((sg3 ? 64'($signed(
              dut.u_red.gen_l2.s3_l1_d
          )) : 64'(dut.u_red.gen_l2.s3_l1_d)) == ref_red_comb64(
              op3,
              dut.u_red.gen_l2.s2_act[2],
              sg3 ? 64'($signed(
                  dut.u_red.gen_l2.s2_l2
              )) : 64'(dut.u_red.gen_l2.s2_l2),
              dut.u_red.gen_l2.s2_act[3],
              sg3 ? 64'($signed(
                  dut.u_red.gen_l2.s2_l3)) : 64'(dut.u_red.gen_l2.s2_l3)
          ));
      end

      // Level 4 (2 -> 1).
      if (dut.u_red.gen_l2.s3_valid && dut.u_red.gen_l2.s3_sew == vec_pkg::SEW8) begin
        sg4 = ref_red_signed(dut.u_red.gen_l2.s3_op);
        if (dut.u_red.gen_l2.s3_act[0] || dut.u_red.gen_l2.s3_act[1])
          assert (dut.u_red.gen_l2.s4_word_d == ref_red_comb64(
              dut.u_red.gen_l2.s3_op,
              dut.u_red.gen_l2.s3_act[0],
              dut.u_red.gen_l2.s3_l0,
              dut.u_red.gen_l2.s3_act[1],
              sg4 ? 64'($signed(
                  dut.u_red.gen_l2.s3_l1)) : 64'(dut.u_red.gen_l2.s3_l1)
          ));
      end

      // Early-exit merge and accumulator.
      assert ($onehot0(
          {
            dut.u_red.gen_l2.tap_s1,
            dut.u_red.gen_l2.tap_s2,
            dut.u_red.gen_l2.tap_s3,
            dut.u_red.gen_l2.tap_s4
          }
      ));
      if (dut.u_red.gen_l2.fin_valid) begin
        exp_acc = ref_red_comb64(
          dut.u_red.gen_l2.fin_op,
          1'b1,
          dut.u_red.gen_l2.fin_first ? dut.u_red.gen_l2.fin_init : dut.u_red.gen_l2.acc_q,
          dut.u_red.gen_l2.fin_act,
          dut.u_red.gen_l2.fin_word
        );
        assert (dut.u_red.gen_l2.acc_next == exp_acc);
        assert (dut.u_red.gen_l2.acc_cut == ref_red_cut64(
            exp_acc, dut.u_red.gen_l2.fin_op, dut.u_red.gen_l2.fin_sew
        ));
      end
    end
  end
end else begin : g_red_arith_l4
  always_comb begin
    logic s0, sg1, sg2, sg3, sg4;
    logic [15:0] exp_ea;
    logic [63:0] exp_acc;
    vec_pkg::red_op_e op0, op1, op2, op3;
    vec_pkg::sew_e sew0;
    s0      = 1'b0;
    sg1     = 1'b0;
    sg2     = 1'b0;
    sg3     = 1'b0;
    sg4     = 1'b0;
    exp_ea  = 16'd0;
    exp_acc = 64'd0;
    op0     = vec_pkg::VR_SUM;
    op1     = vec_pkg::VR_SUM;
    op2     = vec_pkg::VR_SUM;
    op3     = vec_pkg::VR_SUM;
    sew0    = vec_pkg::SEW8;
    if (seen && red_txn_q) begin
      // Internal stage config & early-exit suppression invariants.
      if (dut.u_red.gen_l4.se_valid) begin
        assert (dut.u_red.gen_l4.se_op == red_op_exp_q &&
                dut.u_red.gen_l4.se_sew == vec_pkg::sew_e'(red_sew_q));
      end
      if (dut.u_red.gen_l4.s1_valid) begin
        assert (dut.u_red.gen_l4.s1_op == red_op_exp_q &&
                dut.u_red.gen_l4.s1_sew == vec_pkg::sew_e'(red_sew_q));
      end
      if (dut.u_red.gen_l4.s2_valid) begin
        assert (dut.u_red.gen_l4.s2_op == red_op_exp_q &&
                dut.u_red.gen_l4.s2_sew == vec_pkg::sew_e'(red_sew_q));
      end
      if (dut.u_red.gen_l4.s3_valid) begin
        assert (red_sew_q != 2'd3);
        assert (dut.u_red.gen_l4.s3_op == red_op_exp_q &&
                dut.u_red.gen_l4.s3_sew == vec_pkg::sew_e'(red_sew_q));
      end
      if (dut.u_red.gen_l4.s4_valid) begin
        assert (red_sew_q < 2'd2);
        assert (dut.u_red.gen_l4.s4_op == red_op_exp_q &&
                dut.u_red.gen_l4.s4_sew == vec_pkg::sew_e'(red_sew_q));
      end

      // Stage 0 (extraction + SEW8 fixed byte-pair fold from 256-bit i_word).
      if (dut.u_red.i_valid) begin
        op0  = dut.u_red.i_op;
        sew0 = dut.u_red.i_sew;
        s0   = ref_red_signed(op0);
        assert (dut.u_red.gen_l4.init_ext == ref_red_ext_init(dut.u_red.i_init, op0, sew0));
        for (int k = 0; k < 16; k++) begin
          if (sew0 == vec_pkg::SEW8) exp_ea[k] = dut.u_red.i_act[2*k] || dut.u_red.i_act[2*k+1];
          else if (sew0 == vec_pkg::SEW16) exp_ea[k] = dut.u_red.i_act[k];
          else if (sew0 == vec_pkg::SEW32) exp_ea[k] = (k < 8) && dut.u_red.i_act[k];
          else exp_ea[k] = (k < 4) && dut.u_red.i_act[k];
        end
        assert (dut.u_red.gen_l4.e_act_d == exp_ea);
        if (exp_ea[0])
          assert (dut.u_red.gen_l4.e0_d == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 0
          ));
        if (exp_ea[1])
          assert (dut.u_red.gen_l4.e1_d == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 1
          ));
        if (exp_ea[2])
          assert (dut.u_red.gen_l4.e2_d == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 2
          ));
        if (exp_ea[3])
          assert (dut.u_red.gen_l4.e3_d == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 3
          ));
        if (exp_ea[4])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e4_d
          )) : 64'(dut.u_red.gen_l4.e4_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 4
          ));
        if (exp_ea[5])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e5_d
          )) : 64'(dut.u_red.gen_l4.e5_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 5
          ));
        if (exp_ea[6])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e6_d
          )) : 64'(dut.u_red.gen_l4.e6_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 6
          ));
        if (exp_ea[7])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e7_d
          )) : 64'(dut.u_red.gen_l4.e7_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 7
          ));
        if (exp_ea[8])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e8_d
          )) : 64'(dut.u_red.gen_l4.e8_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 8
          ));
        if (exp_ea[9])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e9_d
          )) : 64'(dut.u_red.gen_l4.e9_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 9
          ));
        if (exp_ea[10])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e10_d
          )) : 64'(dut.u_red.gen_l4.e10_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 10
          ));
        if (exp_ea[11])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e11_d
          )) : 64'(dut.u_red.gen_l4.e11_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 11
          ));
        if (exp_ea[12])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e12_d
          )) : 64'(dut.u_red.gen_l4.e12_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 12
          ));
        if (exp_ea[13])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e13_d
          )) : 64'(dut.u_red.gen_l4.e13_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 13
          ));
        if (exp_ea[14])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e14_d
          )) : 64'(dut.u_red.gen_l4.e14_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 14
          ));
        if (exp_ea[15])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e15_d
          )) : 64'(dut.u_red.gen_l4.e15_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 15
          ));
      end

      // Level 1 (16 -> 8).
      if (dut.u_red.gen_l4.se_valid) begin
        sg1 = ref_red_signed(dut.u_red.gen_l4.se_op);
        op1 = dut.u_red.gen_l4.se_op;
        if (dut.u_red.gen_l4.se_act[0] || dut.u_red.gen_l4.se_act[1])
          assert (dut.u_red.gen_l4.s1_l0_d == ref_red_comb64(
              op1,
              dut.u_red.gen_l4.se_act[0],
              dut.u_red.gen_l4.se_e0,
              dut.u_red.gen_l4.se_act[1],
              dut.u_red.gen_l4.se_e1
          ));
        if (dut.u_red.gen_l4.se_act[2] || dut.u_red.gen_l4.se_act[3])
          assert (dut.u_red.gen_l4.s1_l1_d == ref_red_comb64(
              op1,
              dut.u_red.gen_l4.se_act[2],
              dut.u_red.gen_l4.se_e2,
              dut.u_red.gen_l4.se_act[3],
              dut.u_red.gen_l4.se_e3
          ));
        if (dut.u_red.gen_l4.se_act[4] || dut.u_red.gen_l4.se_act[5])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l4.s1_l2_d
          )) : 64'(dut.u_red.gen_l4.s1_l2_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l4.se_act[4],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e4
              )) : 64'(dut.u_red.gen_l4.se_e4),
              dut.u_red.gen_l4.se_act[5],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e5)) : 64'(dut.u_red.gen_l4.se_e5)
          ));
        if (dut.u_red.gen_l4.se_act[6] || dut.u_red.gen_l4.se_act[7])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l4.s1_l3_d
          )) : 64'(dut.u_red.gen_l4.s1_l3_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l4.se_act[6],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e6
              )) : 64'(dut.u_red.gen_l4.se_e6),
              dut.u_red.gen_l4.se_act[7],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e7)) : 64'(dut.u_red.gen_l4.se_e7)
          ));
        if (dut.u_red.gen_l4.se_act[8] || dut.u_red.gen_l4.se_act[9])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l4.s1_l4_d
          )) : 64'(dut.u_red.gen_l4.s1_l4_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l4.se_act[8],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e8
              )) : 64'(dut.u_red.gen_l4.se_e8),
              dut.u_red.gen_l4.se_act[9],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e9)) : 64'(dut.u_red.gen_l4.se_e9)
          ));
        if (dut.u_red.gen_l4.se_act[10] || dut.u_red.gen_l4.se_act[11])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l4.s1_l5_d
          )) : 64'(dut.u_red.gen_l4.s1_l5_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l4.se_act[10],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e10
              )) : 64'(dut.u_red.gen_l4.se_e10),
              dut.u_red.gen_l4.se_act[11],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e11)) : 64'(dut.u_red.gen_l4.se_e11)
          ));
        if (dut.u_red.gen_l4.se_act[12] || dut.u_red.gen_l4.se_act[13])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l4.s1_l6_d
          )) : 64'(dut.u_red.gen_l4.s1_l6_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l4.se_act[12],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e12
              )) : 64'(dut.u_red.gen_l4.se_e12),
              dut.u_red.gen_l4.se_act[13],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e13)) : 64'(dut.u_red.gen_l4.se_e13)
          ));
        if (dut.u_red.gen_l4.se_act[14] || dut.u_red.gen_l4.se_act[15])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l4.s1_l7_d
          )) : 64'(dut.u_red.gen_l4.s1_l7_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l4.se_act[14],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e14
              )) : 64'(dut.u_red.gen_l4.se_e14),
              dut.u_red.gen_l4.se_act[15],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e15)) : 64'(dut.u_red.gen_l4.se_e15)
          ));
      end

      // Level 2 (8 -> 4).
      if (dut.u_red.gen_l4.s1_valid) begin
        sg2 = ref_red_signed(dut.u_red.gen_l4.s1_op);
        op2 = dut.u_red.gen_l4.s1_op;
        if (dut.u_red.gen_l4.s1_act[0] || dut.u_red.gen_l4.s1_act[1])
          assert (dut.u_red.gen_l4.s2_l0_d == ref_red_comb64(
              op2,
              dut.u_red.gen_l4.s1_act[0],
              dut.u_red.gen_l4.s1_l0,
              dut.u_red.gen_l4.s1_act[1],
              dut.u_red.gen_l4.s1_l1
          ));
        if (dut.u_red.gen_l4.s1_act[2] || dut.u_red.gen_l4.s1_act[3])
          assert ((sg2 ? 64'($signed(
              dut.u_red.gen_l4.s2_l1_d
          )) : 64'(dut.u_red.gen_l4.s2_l1_d)) == ref_red_comb64(
              op2,
              dut.u_red.gen_l4.s1_act[2],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l4.s1_l2
              )) : 64'(dut.u_red.gen_l4.s1_l2),
              dut.u_red.gen_l4.s1_act[3],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l4.s1_l3)) : 64'(dut.u_red.gen_l4.s1_l3)
          ));
        if (dut.u_red.gen_l4.s1_act[4] || dut.u_red.gen_l4.s1_act[5])
          assert ((sg2 ? 64'($signed(
              dut.u_red.gen_l4.s2_l2_d
          )) : 64'(dut.u_red.gen_l4.s2_l2_d)) == ref_red_comb64(
              op2,
              dut.u_red.gen_l4.s1_act[4],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l4.s1_l4
              )) : 64'(dut.u_red.gen_l4.s1_l4),
              dut.u_red.gen_l4.s1_act[5],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l4.s1_l5)) : 64'(dut.u_red.gen_l4.s1_l5)
          ));
        if (dut.u_red.gen_l4.s1_act[6] || dut.u_red.gen_l4.s1_act[7])
          assert ((sg2 ? 64'($signed(
              dut.u_red.gen_l4.s2_l3_d
          )) : 64'(dut.u_red.gen_l4.s2_l3_d)) == ref_red_comb64(
              op2,
              dut.u_red.gen_l4.s1_act[6],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l4.s1_l6
              )) : 64'(dut.u_red.gen_l4.s1_l6),
              dut.u_red.gen_l4.s1_act[7],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l4.s1_l7)) : 64'(dut.u_red.gen_l4.s1_l7)
          ));
      end

      // Level 3 (4 -> 2).
      if (dut.u_red.gen_l4.s2_valid && dut.u_red.gen_l4.s2_sew != vec_pkg::SEW64) begin
        sg3 = ref_red_signed(dut.u_red.gen_l4.s2_op);
        op3 = dut.u_red.gen_l4.s2_op;
        if (dut.u_red.gen_l4.s2_act[0] || dut.u_red.gen_l4.s2_act[1])
          assert (dut.u_red.gen_l4.s3_l0_d == ref_red_comb64(
              op3,
              dut.u_red.gen_l4.s2_act[0],
              dut.u_red.gen_l4.s2_l0,
              dut.u_red.gen_l4.s2_act[1],
              sg3 ? 64'($signed(
                  dut.u_red.gen_l4.s2_l1)) : 64'(dut.u_red.gen_l4.s2_l1)
          ));
        if (dut.u_red.gen_l4.s2_act[2] || dut.u_red.gen_l4.s2_act[3])
          assert ((sg3 ? 64'($signed(
              dut.u_red.gen_l4.s3_l1_d
          )) : 64'(dut.u_red.gen_l4.s3_l1_d)) == ref_red_comb64(
              op3,
              dut.u_red.gen_l4.s2_act[2],
              sg3 ? 64'($signed(
                  dut.u_red.gen_l4.s2_l2
              )) : 64'(dut.u_red.gen_l4.s2_l2),
              dut.u_red.gen_l4.s2_act[3],
              sg3 ? 64'($signed(
                  dut.u_red.gen_l4.s2_l3)) : 64'(dut.u_red.gen_l4.s2_l3)
          ));
      end

      // Level 4 (2 -> 1).
      if (dut.u_red.gen_l4.s3_valid && dut.u_red.gen_l4.s3_sew < vec_pkg::SEW32) begin
        sg4 = ref_red_signed(dut.u_red.gen_l4.s3_op);
        if (dut.u_red.gen_l4.s3_act[0] || dut.u_red.gen_l4.s3_act[1])
          assert (dut.u_red.gen_l4.s4_word_d == ref_red_comb64(
              dut.u_red.gen_l4.s3_op,
              dut.u_red.gen_l4.s3_act[0],
              dut.u_red.gen_l4.s3_l0,
              dut.u_red.gen_l4.s3_act[1],
              sg4 ? 64'($signed(
                  dut.u_red.gen_l4.s3_l1)) : 64'(dut.u_red.gen_l4.s3_l1)
          ));
      end

      // Early-exit merge and accumulator.
      assert ($onehot0(
          {dut.u_red.gen_l4.tap_s2, dut.u_red.gen_l4.tap_s3, dut.u_red.gen_l4.tap_s4}
      ));
      if (dut.u_red.gen_l4.fin_valid) begin
        exp_acc = ref_red_comb64(
          dut.u_red.gen_l4.fin_op,
          1'b1,
          dut.u_red.gen_l4.fin_first ? dut.u_red.gen_l4.fin_init : dut.u_red.gen_l4.acc_q,
          dut.u_red.gen_l4.fin_act,
          dut.u_red.gen_l4.fin_word
        );
        assert (dut.u_red.gen_l4.acc_next == exp_acc);
        assert (dut.u_red.gen_l4.acc_cut == ref_red_cut64(
            exp_acc, dut.u_red.gen_l4.fin_op, dut.u_red.gen_l4.fin_sew
        ));
      end
    end
  end
end
