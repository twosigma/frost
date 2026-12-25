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
  F, D and Zfh floating-point engine with iterative arithmetic and dedicated
  fast paths, including the Zfa operations (FLI, FMINM/FMAXM, FLEQ/FLTQ,
  FROUND/FROUNDNX, FCVTMOD.W.D). i_half selects half precision for an i_op
  that names a single-precision operation. One operation runs at a time.
  Optional Zfbfmin uses a separate converter under the same start, kill and
  completion protocol.

  Moves, comparisons, min/max, FCLASS and sign injection finish after capture
  and decode. Integer-to-FP conversions register magnitude, count leading zeros
  and normalize, then round and pack; zero finishes in decode. Normal finite
  FP-to-integer conversions (other than FCVTMOD.W.D) barrel-shift in decode,
  round, and pack in five cycles; normal FP-to-FP widening packs directly in
  decode in three cycles, and normal in-range narrowing rounds and packs in
  four cycles. Subnormal format conversions, FCVTMOD.W.D, and other operations
  classify operands in two decode cycles and share this datapath:
    R  113-bit accumulator. Column 111 holds the leading bit of a normalized
       significand, column 112 a carry (after an add) or a sign (after a
       subtract), and column 0 is a sticky column: every right shift ORs the
       bits it shifts out into it.
    X  113-bit second operand, same layout.
    Q  56-bit quotient or root bits.
    E, EX  exponents of column 111 of R and X.
  one 113-bit adder, and shifts by one or eight columns. An operand's 53-bit
  significand ({hidden, fraction}, shorter fractions left-aligned) loads at
  columns [111:59], so the three precisions share the datapath and differ only
  in iteration counts, exponent limits and the column where rounding happens
  (59 for double, 88 for single, 101 for half). Rounding happens once, from R's
  full contents, at the result precision. Half precision uses the
  single-precision iteration counts. Widening H to S or D and S to D skips the
  rounding increment and carry check after normalization.

  In the full engine, multiply takes the 106-bit significand product from a pipelined DSP-tiled
  multiplier (dsp_tiled_multiplier_unsigned, 53 x 53) started in decode, and
  loads it into R normalized by one column when its top bit is clear. Divide
  is restoring radix 4: each step evaluates three subtractions in parallel
  (the integer divider's recurrence) on its own remainder register and
  produces two quotient bits (28 steps for double, 14 otherwise). Square
  root is non-restoring, one bit per step (56 or 27 bits). Add and FMA normalize
  both operands and align the one with the smaller exponent into its sticky
  column; the product keeps all 106 bits, so FMA rounds once. FP-to-integer
  conversions leave through R[111:48]. FROUND rounds like a conversion to
  integer, then renormalizes the integer through the result path; FCVTMOD.W.D
  shifts left as well as right so the integer's low 32 bits reach R[79:48].
  Comparisons and min/max order the raw magnitudes in parallel with
  classification. Latency depends on the operation
  and the operands.

  i_start is sampled only while o_idle is high. o_done pulses for one cycle
  with the result: single- and half-precision FP results NaN-boxed, integer
  results (compares, FCLASS, conversions to integer, FMV.X.*) XLEN-correct. i_kill drops
  the operation in progress; the engine is idle again on the next cycle.
*/
// Preserve the arithmetic engine's native synthesis boundary.
// verilog_format: off
`ifdef FROST_XILINX_PRIMS
(* keep_hierarchy = "yes" *)
`endif
// verilog_format: on
module fp_engine #(
    // The pipelined shim issues these classes to separate functional units.
    parameter bit ENABLE_FMA_DIV = 1'b1
) (
    input logic i_clk,
    input logic i_rst_n,

    input logic                        i_start,
    input riscv_pkg::instr_op_e        i_op,
    input logic                 [ 2:0] i_rm,
    input logic                 [63:0] i_src1,
    input logic                 [63:0] i_src2,
    input logic                 [63:0] i_src3,
    // Zfa FLI: index of the constant (the instruction's rs1 field).
    input logic                 [ 4:0] i_fli_index = 5'd0,
    // The operation is half precision where i_op names a single-precision one.
    // The format conversions, bit moves and FLI ignore it: their i_op names
    // every format.
    input logic                        i_half = 1'b0,

    input logic i_kill,

    output logic                        o_idle,
    output logic                        o_done,
    output logic                 [63:0] o_result,
    output riscv_pkg::fp_flags_t        o_flags
);

`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (!i_rst_n) reset_seen_q <= 1'b1;
`endif

  // ===========================================================================
  // Operation decode
  // ===========================================================================
  typedef enum logic [3:0] {
    CL_ADD,
    CL_MUL,
    CL_FMA,
    CL_DIV,
    CL_SQRT,
    CL_F2F,     // FCVT.S.D, FCVT.D.S, FCVT.{S,D}.H, FCVT.H.{S,D}
    CL_I2F,     // FCVT.{S,D,H}.{W,WU,L,LU}
    CL_F2I,     // FCVT.{W,WU,L,LU}.{S,D,H}
    CL_CMP,     // FEQ, FLT, FLE
    CL_MINMAX,
    CL_CLASS,
    CL_SGNJ,
    CL_MVXF,    // FMV.X.W/D/H and OPFVF scalar transport
    CL_MVFX,    // FMV.W.X, FMV.D.X, FMV.H.X, and Zfa FLI.S, FLI.D, FLI.H
    CL_RND      // Zfa FROUND, FROUNDNX
  } op_class_e;

  typedef struct packed {
    op_class_e  cls;
    logic       src_d;  // FP source operands are double precision
    logic       dst_d;  // FP result is double precision
    logic       src_h;  // FP source operands are half precision
    logic       dst_h;  // FP result is half precision
    logic       neg_b;  // FSUB: negate operand 2
    logic       neg_p;  // FNMSUB, FNMADD: negate the product
    logic       neg_c;  // FMSUB, FNMADD: negate the addend
    // CMP: 0 FEQ, 1 FLT, 2 FLE. MINMAX: 0 FMIN, 1 FMAX. SGNJ: 0 J, 1 JN, 2 JX.
    logic [1:0] fn;
    logic       int_w;  // 32-bit integer form (and FMV.X.W)
    logic       int_u;  // unsigned integer form
    // Zfa form: MINMAX FMINM/FMAXM (any NaN gives the canonical NaN), CMP
    // FLEQ/FLTQ (quiet), MVFX FLI, F2I FCVTMOD.W.D (modular), RND FROUNDNX (NX).
    logic       alt;
  } op_dec_t;

  function automatic op_dec_t decode_op(input riscv_pkg::instr_op_e op, input logic half);
    op_dec_t d;
    d = '0;
    d.cls = CL_MVFX;
    case (op)
      riscv_pkg::FADD_S: d.cls = CL_ADD;
      riscv_pkg::FSUB_S: begin
        d.cls   = CL_ADD;
        d.neg_b = 1'b1;
      end
      riscv_pkg::FMUL_S: d.cls = CL_MUL;
      riscv_pkg::FMADD_S: d.cls = CL_FMA;
      riscv_pkg::FMSUB_S: begin
        d.cls   = CL_FMA;
        d.neg_c = 1'b1;
      end
      riscv_pkg::FNMSUB_S: begin
        d.cls   = CL_FMA;
        d.neg_p = 1'b1;
      end
      riscv_pkg::FNMADD_S: begin
        d.cls   = CL_FMA;
        d.neg_p = 1'b1;
        d.neg_c = 1'b1;
      end
      riscv_pkg::FDIV_S: d.cls = CL_DIV;
      riscv_pkg::FSQRT_S: d.cls = CL_SQRT;
      riscv_pkg::FSGNJ_S: d.cls = CL_SGNJ;
      riscv_pkg::FSGNJN_S: begin
        d.cls = CL_SGNJ;
        d.fn  = 2'd1;
      end
      riscv_pkg::FSGNJX_S: begin
        d.cls = CL_SGNJ;
        d.fn  = 2'd2;
      end
      riscv_pkg::FMIN_S: d.cls = CL_MINMAX;
      riscv_pkg::FMAX_S: begin
        d.cls = CL_MINMAX;
        d.fn  = 2'd1;
      end
      riscv_pkg::FEQ_S: d.cls = CL_CMP;
      riscv_pkg::FLT_S: begin
        d.cls = CL_CMP;
        d.fn  = 2'd1;
      end
      riscv_pkg::FLE_S: begin
        d.cls = CL_CMP;
        d.fn  = 2'd2;
      end
      riscv_pkg::FCLASS_S: d.cls = CL_CLASS;
      riscv_pkg::FCVT_W_S: begin
        d.cls   = CL_F2I;
        d.int_w = 1'b1;
      end
      riscv_pkg::FCVT_WU_S: begin
        d.cls   = CL_F2I;
        d.int_w = 1'b1;
        d.int_u = 1'b1;
      end
      riscv_pkg::FCVT_L_S: d.cls = CL_F2I;
      riscv_pkg::FCVT_LU_S: begin
        d.cls   = CL_F2I;
        d.int_u = 1'b1;
      end
      riscv_pkg::FCVT_S_W: begin
        d.cls   = CL_I2F;
        d.int_w = 1'b1;
      end
      riscv_pkg::FCVT_S_WU: begin
        d.cls   = CL_I2F;
        d.int_w = 1'b1;
        d.int_u = 1'b1;
      end
      riscv_pkg::FCVT_S_L: d.cls = CL_I2F;
      riscv_pkg::FCVT_S_LU: begin
        d.cls   = CL_I2F;
        d.int_u = 1'b1;
      end
      riscv_pkg::FMV_X_W: begin
        d.cls   = CL_MVXF;
        d.int_w = 1'b1;
      end
      riscv_pkg::FMV_W_X: d.cls = CL_MVFX;

      riscv_pkg::FADD_D: begin
        d.cls   = CL_ADD;
        d.src_d = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FSUB_D: begin
        d.cls   = CL_ADD;
        d.neg_b = 1'b1;
        d.src_d = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FMUL_D: begin
        d.cls   = CL_MUL;
        d.src_d = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FMADD_D: begin
        d.cls   = CL_FMA;
        d.src_d = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FMSUB_D: begin
        d.cls   = CL_FMA;
        d.neg_c = 1'b1;
        d.src_d = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FNMSUB_D: begin
        d.cls   = CL_FMA;
        d.neg_p = 1'b1;
        d.src_d = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FNMADD_D: begin
        d.cls   = CL_FMA;
        d.neg_p = 1'b1;
        d.neg_c = 1'b1;
        d.src_d = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FDIV_D: begin
        d.cls   = CL_DIV;
        d.src_d = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FSQRT_D: begin
        d.cls   = CL_SQRT;
        d.src_d = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FSGNJ_D: begin
        d.cls   = CL_SGNJ;
        d.src_d = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FSGNJN_D: begin
        d.cls = CL_SGNJ;
        d.fn = 2'd1;
        d.src_d = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FSGNJX_D: begin
        d.cls = CL_SGNJ;
        d.fn = 2'd2;
        d.src_d = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FMIN_D: begin
        d.cls   = CL_MINMAX;
        d.src_d = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FMAX_D: begin
        d.cls = CL_MINMAX;
        d.fn = 2'd1;
        d.src_d = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FEQ_D: begin
        d.cls   = CL_CMP;
        d.src_d = 1'b1;
      end
      riscv_pkg::FLT_D: begin
        d.cls   = CL_CMP;
        d.fn    = 2'd1;
        d.src_d = 1'b1;
      end
      riscv_pkg::FLE_D: begin
        d.cls   = CL_CMP;
        d.fn    = 2'd2;
        d.src_d = 1'b1;
      end
      riscv_pkg::FCLASS_D: begin
        d.cls   = CL_CLASS;
        d.src_d = 1'b1;
      end
      riscv_pkg::FCVT_W_D: begin
        d.cls   = CL_F2I;
        d.int_w = 1'b1;
        d.src_d = 1'b1;
      end
      riscv_pkg::FCVT_WU_D: begin
        d.cls   = CL_F2I;
        d.int_w = 1'b1;
        d.int_u = 1'b1;
        d.src_d = 1'b1;
      end
      riscv_pkg::FCVT_L_D: begin
        d.cls   = CL_F2I;
        d.src_d = 1'b1;
      end
      riscv_pkg::FCVT_LU_D: begin
        d.cls   = CL_F2I;
        d.int_u = 1'b1;
        d.src_d = 1'b1;
      end
      riscv_pkg::FCVT_D_W: begin
        d.cls   = CL_I2F;
        d.int_w = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FCVT_D_WU: begin
        d.cls   = CL_I2F;
        d.int_w = 1'b1;
        d.int_u = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FCVT_D_L: begin
        d.cls   = CL_I2F;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FCVT_D_LU: begin
        d.cls   = CL_I2F;
        d.int_u = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FCVT_S_D: begin
        d.cls   = CL_F2F;
        d.src_d = 1'b1;
      end
      riscv_pkg::FCVT_D_S: begin
        d.cls   = CL_F2F;
        d.dst_d = 1'b1;
      end
      // OPFVF transports raw scalar bits to the ROB and committed vector queue.
      // NaN boxing and arithmetic flags belong to each active vector element.
      riscv_pkg::FMV_X_D, riscv_pkg::VARITH_F: d.cls = CL_MVXF;
      riscv_pkg::FMV_D_X: begin
        d.cls   = CL_MVFX;
        d.dst_d = 1'b1;
      end

      // Half-precision conversions and moves
      riscv_pkg::FCVT_S_H: begin
        d.cls   = CL_F2F;
        d.src_h = 1'b1;
      end
      riscv_pkg::FCVT_D_H: begin
        d.cls   = CL_F2F;
        d.src_h = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FCVT_H_S: begin
        d.cls   = CL_F2F;
        d.dst_h = 1'b1;
      end
      riscv_pkg::FCVT_H_D: begin
        d.cls   = CL_F2F;
        d.src_d = 1'b1;
        d.dst_h = 1'b1;
      end
      riscv_pkg::FMV_X_H: begin
        d.cls   = CL_MVXF;
        d.src_h = 1'b1;
      end
      riscv_pkg::FMV_H_X: begin
        d.cls   = CL_MVFX;
        d.dst_h = 1'b1;
      end

      // Zfa
      riscv_pkg::FLI_S: begin
        d.cls = CL_MVFX;
        d.alt = 1'b1;
      end
      riscv_pkg::FLI_D: begin
        d.cls   = CL_MVFX;
        d.alt   = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FLI_H: begin
        d.cls   = CL_MVFX;
        d.alt   = 1'b1;
        d.dst_h = 1'b1;
      end
      riscv_pkg::FMINM_S: begin
        d.cls = CL_MINMAX;
        d.alt = 1'b1;
      end
      riscv_pkg::FMAXM_S: begin
        d.cls = CL_MINMAX;
        d.fn  = 2'd1;
        d.alt = 1'b1;
      end
      riscv_pkg::FMINM_D: begin
        d.cls   = CL_MINMAX;
        d.alt   = 1'b1;
        d.src_d = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FMAXM_D: begin
        d.cls   = CL_MINMAX;
        d.fn    = 2'd1;
        d.alt   = 1'b1;
        d.src_d = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FLTQ_S: begin
        d.cls = CL_CMP;
        d.fn  = 2'd1;
        d.alt = 1'b1;
      end
      riscv_pkg::FLEQ_S: begin
        d.cls = CL_CMP;
        d.fn  = 2'd2;
        d.alt = 1'b1;
      end
      riscv_pkg::FLTQ_D: begin
        d.cls   = CL_CMP;
        d.fn    = 2'd1;
        d.alt   = 1'b1;
        d.src_d = 1'b1;
      end
      riscv_pkg::FLEQ_D: begin
        d.cls   = CL_CMP;
        d.fn    = 2'd2;
        d.alt   = 1'b1;
        d.src_d = 1'b1;
      end
      riscv_pkg::FROUND_S: d.cls = CL_RND;
      riscv_pkg::FROUNDNX_S: begin
        d.cls = CL_RND;
        d.alt = 1'b1;
      end
      riscv_pkg::FROUND_D: begin
        d.cls   = CL_RND;
        d.src_d = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FROUNDNX_D: begin
        d.cls   = CL_RND;
        d.alt   = 1'b1;
        d.src_d = 1'b1;
        d.dst_d = 1'b1;
      end
      riscv_pkg::FCVTMOD_W_D: begin
        d.cls   = CL_F2I;
        d.int_w = 1'b1;
        d.alt   = 1'b1;
        d.src_d = 1'b1;
      end
      default: ;
    endcase
    // Conversions between formats, bit moves (OPFVF transport among them) and
    // FLI are complete above. The other classes take half precision from half.
    case (d.cls)
      CL_F2F, CL_MVXF, CL_MVFX: ;
      default:
      if (half && !d.src_d && !d.dst_d) begin
        d.src_h = 1'b1;
        d.dst_h = 1'b1;
      end
    endcase
    decode_op = d;
  endfunction

  // ===========================================================================
  // Operand fields and classes
  // ===========================================================================
  // Fields of an operand at a precision. A single-precision operand whose upper
  // 32 bits are not all ones, or a half-precision operand whose upper 48 bits
  // are not all ones, reads as the canonical NaN; its fraction is left-aligned
  // in the double layout.
  function automatic logic [10:0] field_exp(input logic [63:0] v, input logic box_ok,
                                            input logic is_d, input logic is_h);
    if (is_d) field_exp = v[62:52];
    else if (is_h) field_exp = box_ok ? {6'b0, v[14:10]} : 11'h01F;
    else field_exp = box_ok ? {3'b0, v[30:23]} : 11'h0FF;
  endfunction

  function automatic logic [51:0] field_frac(input logic [63:0] v, input logic box_ok,
                                             input logic is_d, input logic is_h);
    if (is_d) field_frac = v[51:0];
    else if (is_h) field_frac = box_ok ? {v[9:0], 42'b0} : {1'b1, 51'b0};
    else field_frac = box_ok ? {v[22:0], 29'b0} : {1'b1, 51'b0};
  endfunction

  typedef struct packed {
    logic sign;
    logic zero;
    logic infinite;
    logic nan;
    logic snan;
    logic exp_zero;  // zero or subnormal
    logic box_ok;  // upper 32 (single) or 48 (half) bits all ones
  } fp_class_t;

  function automatic fp_class_t classify(input logic [63:0] v, input logic is_d, input logic is_h);
    fp_class_t c;
    logic [10:0] e;
    logic [51:0] f;
    logic e_max;
    begin
      c.box_ok = is_h ? (&v[63:16]) : (&v[63:32]);
      e = field_exp(v, c.box_ok, is_d, is_h);
      f = field_frac(v, c.box_ok, is_d, is_h);
      e_max = is_d ? (&e) : (is_h ? (&e[4:0]) : (&e[7:0]));
      c.sign = is_d ? v[63] : (c.box_ok && (is_h ? v[15] : v[31]));
      c.exp_zero = (e == '0);
      c.zero = c.exp_zero && (f == '0);
      c.infinite = e_max && (f == '0);
      c.nan = e_max && (f != '0);
      c.snan = c.nan && !f[51];
      classify = c;
    end
  endfunction

  // Unbiased exponent of the leading significand column (subnormals take the
  // minimum normal exponent).
  function automatic logic signed [13:0] unbiased_exp(input logic [63:0] v, input logic is_d,
                                                      input logic is_h);
    logic [10:0] e;
    begin
      e = field_exp(v, is_h ? (&v[63:16]) : (&v[63:32]), is_d, is_h);
      unbiased_exp = $signed({3'b0, (e == '0) ? 11'd1 : e}) -
          (is_d ? 14'sd1023 : (is_h ? 14'sd15 : 14'sd127));
    end
  endfunction

  function automatic logic [63:0] pack_fp(input logic sign, input logic [10:0] expf,
                                          input logic [51:0] frac, input logic is_d,
                                          input logic is_h);
    if (is_d) pack_fp = {sign, expf, frac};
    else if (is_h) pack_fp = {48'hFFFF_FFFF_FFFF, sign, expf[4:0], frac[51:42]};
    else pack_fp = {32'hFFFF_FFFF, sign, expf[7:0], frac[51:29]};
  endfunction

  // Zfa FLI constants: -1, the minimum normal, 2^-16, 2^-15, 2^-8, 2^-7,
  // 2^-4, 2^-3, 0.25, 0.3125, 0.375, 0.4375, 0.5, 0.625, 0.75, 0.875, 1,
  // 1.25, 1.5, 1.75, 2, 2.5, 3, 4, 8, 16, 128, 256, 2^15, 2^16 (+inf in H),
  // +inf, NaN.
  function automatic logic [63:0] fli_value(input logic [4:0] idx, input logic is_d,
                                            input logic is_h);
    logic signed [7:0] e;
    logic [1:0] m;
    begin
      m = 2'b00;
      case (idx)
        5'd2: e = -8'sd16;
        5'd3: e = -8'sd15;
        5'd4: e = -8'sd8;
        5'd5: e = -8'sd7;
        5'd6: e = -8'sd4;
        5'd7: e = -8'sd3;
        5'd8, 5'd9, 5'd10, 5'd11: e = -8'sd2;
        5'd12, 5'd13, 5'd14, 5'd15: e = -8'sd1;
        5'd20, 5'd21: e = 8'sd1;
        5'd22: e = 8'sd1;
        5'd23: e = 8'sd2;
        5'd24: e = 8'sd3;
        5'd25: e = 8'sd4;
        5'd26: e = 8'sd7;
        5'd27: e = 8'sd8;
        5'd28: e = 8'sd15;
        5'd29: e = 8'sd16;
        default: e = 8'sd0;  // -1 and 1..1.75
      endcase
      if ((idx >= 5'd8 && idx <= 5'd19) || idx == 5'd21) m = idx[1:0];
      if (idx == 5'd22) m = 2'b10;
      if (is_d) fli_value = {idx == 5'd0, 11'(12'sd1023 + 12'(e)), m, 50'b0};
      else if (is_h) fli_value = {48'hFFFF_FFFF_FFFF, idx == 5'd0, 5'(9'sd15 + 9'(e)), m, 8'b0};
      else fli_value = {32'hFFFF_FFFF, idx == 5'd0, 8'(9'sd127 + 9'(e)), m, 21'b0};
      case (idx)
        5'd1:
        fli_value = is_d ? 64'h0010_0000_0000_0000 :
                    is_h ? 64'hFFFF_FFFF_FFFF_0400 : 64'hFFFF_FFFF_0080_0000;
        5'd2: if (is_h) fli_value = 64'hFFFF_FFFF_FFFF_0100;
        5'd3: if (is_h) fli_value = 64'hFFFF_FFFF_FFFF_0200;
        5'd29: if (is_h) fli_value = 64'hFFFF_FFFF_FFFF_7C00;
        5'd30:
        fli_value = is_d ? 64'h7FF0_0000_0000_0000 :
                    is_h ? 64'hFFFF_FFFF_FFFF_7C00 : 64'hFFFF_FFFF_7F80_0000;
        5'd31:
        fli_value = is_d ? 64'h7FF8_0000_0000_0000 :
                    is_h ? 64'hFFFF_FFFF_FFFF_7E00 : 64'hFFFF_FFFF_7FC0_0000;
        default: ;
      endcase
    end
  endfunction

  function automatic logic [5:0] clz64(input logic [63:0] v);
    logic [ 5:0] cnt;
    logic [31:0] v32;
    logic [15:0] v16;
    logic [ 7:0] v8;
    logic [ 3:0] v4;
    begin
      cnt = 6'd0;
      if (v[63:32] == 32'd0) begin
        cnt[5] = 1'b1;
        v32 = v[31:0];
      end else begin
        v32 = v[63:32];
      end
      if (v32[31:16] == 16'd0) begin
        cnt[4] = 1'b1;
        v16 = v32[15:0];
      end else begin
        v16 = v32[31:16];
      end
      if (v16[15:8] == 8'd0) begin
        cnt[3] = 1'b1;
        v8 = v16[7:0];
      end else begin
        v8 = v16[15:8];
      end
      if (v8[7:4] == 4'd0) begin
        cnt[2] = 1'b1;
        v4 = v8[3:0];
      end else begin
        v4 = v8[7:4];
      end
      case (v4)
        4'b0001: cnt[1:0] = 2'd3;
        4'b0010, 4'b0011: cnt[1:0] = 2'd2;
        4'b0100, 4'b0101, 4'b0110, 4'b0111: cnt[1:0] = 2'd1;
        default: cnt[1:0] = 2'd0;
      endcase
      clz64 = cnt;
    end
  endfunction

  // ===========================================================================
  // State
  // ===========================================================================
  typedef enum logic [5:0] {
    ST_IDLE,
    ST_DEC1,        // classify the operands, registered
    ST_DEC2,        // special operands and floating-point A load
    ST_LOADB,       // set product exponent and pipeline countdown
    ST_XFER,        // R <= X through the adder, X <= operand B
    ST_MUL,         // wait for and capture the significand product
    ST_FMA_C,       // addend into X
    ST_NORM_OPS,    // normalize subnormal operands, then set up alignment
    ST_RSHIFT,      // right shift R or X by sh_cnt, then continue at ret_q
    ST_ADD,
    ST_NEGATE,      // negative difference: R <= -R
    ST_DIV_SETUP,
    ST_DIV,         // radix-4 divide steps
    ST_DIV_FIX,     // unused (kept so the state encoding stays fixed)
    ST_SQRT_SETUP,
    ST_SQRT,        // non-restoring square-root steps
    ST_SQRT_FIX,    // restore a negative final remainder, last root bit
    ST_QFIN,        // remainder sticky, clear R
    ST_QXFER,       // quotient or root into R
    ST_I2F_NEG,     // reserved state number
    ST_F2I_RPREP,
    ST_F2I_ROUND,
    ST_F2I_CHECK,
    ST_F2I_NEG,     // saturate, or negate a negative result
    ST_INT_OUT,     // integer result from R[111:48]
    ST_CMP_SUB,     // reserved state numbers keep ST_I2F_NORM at 34
    ST_CMP_EVAL,
    ST_CMP_OUT,
    ST_BE_NORM,     // carry fix, exact zero, left normalize, tininess
    ST_BE_RPREP,
    ST_BE_ROUND,
    ST_BE_CARRY,
    ST_BE_PACK,
    ST_DONE,
    ST_I2F_NORM,    // align the registered integer magnitude
    ST_I2F_ROUND,   // round and pack the normalized integer
    ST_F2I_LSHIFT,  // FCVTMOD.W.D: shift R left by sh_cnt (exponent above 63)
    ST_BF16,
    ST_F2I_SHIFT,   // round and increment the barrel-shifted integer magnitude
    ST_F2I_PACK,    // range-check, sign, saturate and pack fast F2I
    ST_F2F_ROUND    // increment, overflow-check and pack fast narrowing F2F
  } state_e;

  typedef enum logic [1:0] {
    RET_ADD,
    RET_SQRT,
    RET_F2I,
    RET_BE
  } shift_ret_e;

  state_e state_q, state_d;

  // Use a LUT ROM for decode timing.
  (* rom_style = "distributed" *) op_dec_t dec_q;
  logic [2:0] rm_q;
  logic [63:0] opa_q, opb_q, opc_q;
  // Zfa FLI constant, looked up at capture so the fast result path selects a register.
  logic [63:0] fli_q;

  // Operands B and C are half precision only in half arithmetic. A conversion
  // from half precision has one operand.
  logic arith_h;
  assign arith_h = dec_q.src_h && dec_q.dst_h;

  fp_class_t ca_q, cb_q, cc_q;
  logic signed [13:0] ea_q, eb_q, ec_q;
  logic f2i_over_q;  // F2I operand exponent above the integer range
  logic f2i_edge_q;  // F2I operand exponent at the top of the range

  logic [112:0] r_q, r_d;
  logic [112:0] x_q, x_d;
  logic [55:0] q_q, q_d;
  logic signed [13:0] e_q, e_d;
  logic signed [13:0] ex_q, ex_d;
  logic [5:0] cnt_q, cnt_d;
  logic [6:0] sh_cnt_q, sh_cnt_d;
  logic sh_x_q, sh_x_d;  // shift X instead of R
  logic sh_collapse_q, sh_collapse_d;
  shift_ret_e ret_q, ret_d;

  logic sr_q, sr_d;  // sign of R, the result sign
  logic sx_q, sx_d;  // sign of X
  logic zr_q, zr_d;  // R's operand is zero (add, FMA)
  logic zx_q, zx_d;  // X's operand is zero (or X unused)
  logic eff_sub_q, eff_sub_d;
  logic qlast_q, qlast_d;  // last square-root bit, held for ST_SQRT_FIX
  logic rem_nz_q, rem_nz_d;
  logic tiny_q, tiny_d;
  logic inexact_q, inexact_d;
  logic round_up_q, round_up_d;
  logic oor_q, oor_d;
  logic zero_res_q, zero_res_d;

  logic [63:0] res_q, res_d;
  riscv_pkg::fp_flags_t flags_q, flags_d;

  assign o_idle   = (state_q == ST_IDLE);
  assign o_done   = (state_q == ST_DONE);
  assign o_result = res_q;
  assign o_flags  = flags_q;

  logic bf_op, bf_done;
  logic [63:0] bf_result;
  logic [4:0] bf_flags;
  if (riscv_pkg::Zfbfmin) begin : g_bf16
    logic narrow, narrow_q;
    logic [31:0] data, result;
    assign narrow = i_op == riscv_pkg::FCVT_BF16_S;
    assign bf_op = narrow || i_op == riscv_pkg::FCVT_S_BF16;
    assign data = narrow ? ((&i_src1[63:32]) ? i_src1[31:0] : 32'h7fc00000) :
        ((&i_src1[63:16]) ? {16'd0, i_src1[15:0]} : 32'h00007fc0);
    always_ff @(posedge i_clk) begin
      if (i_start && o_idle) narrow_q <= narrow;
    end
    // The converter has no flush input. A kill also resets it, so the result
    // of a killed conversion cannot complete the next one. The scalar engine
    // does not need the vector lane's FMA alignment stages (3 cycles + ST_DONE
    // = 4 cycles total).
    bf16_convert #(
        .EXTRA_PIPE(0)
    ) u_convert (
        .i_clk(i_clk),
        .i_rst(!i_rst_n || (i_kill && !o_idle)),
        .i_valid(i_start && o_idle && bf_op),
        .i_narrow(narrow),
        .i_rm(i_rm),
        .i_data(data),
        .o_valid(bf_done),
        .o_result(result),
        .o_flags(bf_flags)
    );
    assign bf_result = narrow_q ? {48'hffffffffffff, result[15:0]} : {32'hffffffff, result};
  end else begin : g_no_bf16
    assign bf_op = 1'b0;
    assign bf_done = 1'b0;
    assign bf_result = '0;
    assign bf_flags = '0;
  end

  // F2I: the integer range's top exponent. FROUND: one below the fraction
  // width, so f2i_over_q marks an operand that is already integral.
  logic signed [13:0] f2i_limit;
  assign f2i_limit = (dec_q.cls == CL_RND) ?
      (dec_q.src_d ? 14'sd51 : (dec_q.src_h ? 14'sd9 : 14'sd22)) :
      (dec_q.int_w ? 14'sd31 : 14'sd63);

  // ===========================================================================
  // Operand loads
  // ===========================================================================
  typedef enum logic [1:0] {
    SEL_A,
    SEL_B,
    SEL_C
  } ld_sel_e;

  ld_sel_e ld_sel;
  logic [63:0] ld_raw;
  fp_class_t ld_cls;
  logic signed [13:0] ld_exp;
  always_comb begin
    unique case (ld_sel)
      SEL_B: begin
        ld_raw = opb_q;
        ld_cls = cb_q;
        ld_exp = eb_q;
      end
      SEL_C: begin
        ld_raw = opc_q;
        ld_cls = cc_q;
        ld_exp = ec_q;
      end
      default: begin
        ld_raw = opa_q;
        ld_cls = ca_q;
        ld_exp = ea_q;
      end
    endcase
  end

  // Only floating-point operands reach the shared iterative datapath.
  logic [ 10:0] ld_expf;
  logic [ 51:0] ld_frac;
  logic [112:0] ld_word;
  assign ld_expf = field_exp(ld_raw, ld_cls.box_ok, dec_q.src_d, dec_q.src_h);
  assign ld_frac = field_frac(ld_raw, ld_cls.box_ok, dec_q.src_d, dec_q.src_h);
  assign ld_word = {1'b0, !ld_cls.exp_zero, ld_frac, 59'b0};

  // ===========================================================================
  // Result-precision constants and rounding bits
  // ===========================================================================
  logic signed [13:0] emin_p, floor_p, floor_step8_p, emax_p, bias_p;
  assign emin_p = dec_q.dst_d ? -14'sd1022 : (dec_q.dst_h ? -14'sd14 : -14'sd126);
  assign floor_p = dec_q.dst_d ? -14'sd1023 : (dec_q.dst_h ? -14'sd15 : -14'sd127);
  assign floor_step8_p = dec_q.dst_d ? -14'sd1015 : (dec_q.dst_h ? -14'sd7 : -14'sd119);
  assign emax_p = dec_q.dst_d ? 14'sd1023 : (dec_q.dst_h ? 14'sd15 : 14'sd127);
  assign bias_p = dec_q.dst_d ? 14'sd1023 : (dec_q.dst_h ? 14'sd15 : 14'sd127);

  // Significand R[111:59] (double), R[111:88] (single) or R[111:101] (half),
  // then guard, round and sticky.
  logic rb_lsb, rb_guard, rb_round, rb_sticky, rb_all_ones;
  logic sticky_low;  // |R[56:0], shared by every precision
  assign sticky_low = |r_q[56:0];
  always_comb begin
    if (dec_q.dst_d) begin
      rb_lsb      = r_q[59];
      rb_guard    = r_q[58];
      rb_round    = r_q[57];
      rb_sticky   = sticky_low;
      rb_all_ones = &r_q[111:59];
    end else if (dec_q.dst_h) begin
      rb_lsb      = r_q[101];
      rb_guard    = r_q[100];
      rb_round    = r_q[99];
      rb_sticky   = sticky_low | (|r_q[98:57]);
      rb_all_ones = &r_q[111:101];
    end else begin
      rb_lsb      = r_q[88];
      rb_guard    = r_q[87];
      rb_round    = r_q[86];
      rb_sticky   = sticky_low | (|r_q[85:57]);
      rb_all_ones = &r_q[111:88];
    end
  end

  // Tininess after rounding: below the minimum normal, unless the value sits
  // in the binade just below it with an all-ones significand that rounds up
  // into it. A value left unnormalized at the floor exponent is below half the
  // minimum normal and always tiny.
  logic be_tiny;
  assign be_tiny = (e_q < emin_p) && !((e_q == floor_p) && r_q[111] && rb_all_ones &&
      riscv_pkg::fp_compute_round_up(
      rm_q, rb_guard, rb_round, rb_sticky, 1'b1, sr_q
  ));

  // Integer rounding bits: LSB at column 48.
  logic ib_guard, ib_round, ib_sticky;
  assign ib_guard  = r_q[47];
  assign ib_round  = r_q[46];
  assign ib_sticky = |r_q[45:0];

  // F2I range check of the rounded magnitude R[112:48].
  logic [64:0] f2i_mag;
  logic f2i_oor;
  assign f2i_mag = r_q[112:48];
  always_comb begin
    if (dec_q.int_u) begin
      if (sr_q) f2i_oor = (f2i_mag != '0);
      else f2i_oor = dec_q.int_w ? (f2i_mag[64:32] != '0) : f2i_mag[64];
    end else if (sr_q) begin
      f2i_oor = dec_q.int_w ?
          ((f2i_mag[64:32] != '0) || (f2i_mag[31] && (f2i_mag[30:0] != '0))) :
          (f2i_mag[64] || (f2i_mag[63] && (f2i_mag[62:0] != '0)));
    end else begin
      f2i_oor = dec_q.int_w ? (f2i_mag[64:31] != '0) : (f2i_mag[64:63] != '0);
    end
  end

  // ===========================================================================
  // Significand multiplier
  // ===========================================================================
  // Operands {hidden, fraction}, shorter fractions left-aligned as in
  // the datapath, registered in ST_DEC1 and multiplied from ST_DEC2. Double:
  // R = a * b * 2^6. Single: a and b carry 29 low zero bits each, so
  // R = a24 * b24 * 2^64, the columns the shift-and-add multiply produced.
  // Half: 42 zero bits each, R = a11 * b11 * 2^90. An
  // improperly boxed operand is a NaN, whose product is never used.
  localparam int unsigned MulWidth = 53;
  function automatic logic [MulWidth-1:0] mul_sig(input logic [62:0] v, input logic is_d,
                                                  input logic is_h);
    if (is_d) mul_sig = {v[62:52] != '0, v[51:0]};
    else if (is_h) mul_sig = {v[14:10] != '0, v[9:0], 42'b0};
    else mul_sig = {v[30:23] != '0, v[22:0], 29'b0};
  endfunction

  logic [MulWidth-1:0] mul_a_q, mul_b_q;
  logic [2*MulWidth-1:0] mul_prod;
  localparam int unsigned MulStages = riscv_pkg::dsp_tiled_stages(MulWidth, MulWidth, 27, 35);
  localparam logic [5:0] MulWait = 6'(MulStages - 2);

  localparam int unsigned DivRemWidth = MulWidth + 1;
  logic [DivRemWidth-1:0] div_rem_q;
  logic [1:0] div_digit;
  if (ENABLE_FMA_DIV) begin : g_fma_div
    /* verilator lint_off UNUSEDSIGNAL */
    logic mul_valid, mul_completing;  // unused: ST_MUL counts MulWait instead
    /* verilator lint_on UNUSEDSIGNAL */

    always_ff @(posedge i_clk) begin
      if (state_q == ST_DEC1) begin
        mul_a_q <= mul_sig(opa_q[62:0], dec_q.src_d, arith_h);
        mul_b_q <= mul_sig(opb_q[62:0], dec_q.src_d, arith_h);
      end
    end

    // The operands hold from ST_DEC1 until the next operation's ST_DEC1, so the
    // product of the multiply started in ST_DEC2 stays at the output from
    // MulStages cycles later until then. ST_LOADB loads cnt with MulWait and
    // ST_MUL takes the product when cnt reaches zero, MulStages cycles after
    // ST_DEC2. Killing the operation returns the engine to idle. A product
    // already in flight drains before the next multiply reaches its capture cycle.
    dsp_tiled_multiplier_unsigned #(
        .A_WIDTH(MulWidth),
        .B_WIDTH(MulWidth)
    ) u_sig_mul (
        .i_clk,
        .i_rst(1'b0),  // only its unused valid chain resets
        .i_valid_input(state_q == ST_DEC2),
        .i_operand_a(mul_a_q),
        .i_operand_b(mul_b_q),
        .o_product_result(mul_prod),
        .o_valid_output(mul_valid),
        .o_completing_next_cycle(mul_completing)
    );

    logic [DivRemWidth-1:0] div_rem_d, div_d1_q;
    logic [DivRemWidth+1:0] div_d3_q;  // 3D
    logic [DivRemWidth+1:0] div_shifted;  // 4 * rem
    logic [DivRemWidth+2:0] div_diff1, div_diff2, div_diff3;

    assign div_shifted = {div_rem_q, 2'b00};
    assign div_diff1   = {1'b0, div_shifted} - {3'b0, div_d1_q};
    assign div_diff2   = {1'b0, div_shifted} - {2'b0, div_d1_q, 1'b0};
    assign div_diff3   = {1'b0, div_shifted} - {1'b0, div_d3_q};

    always_comb begin
      if (!div_diff3[DivRemWidth+2]) begin
        div_rem_d = div_diff3[DivRemWidth-1:0];
        div_digit = 2'b11;
      end else if (!div_diff2[DivRemWidth+2]) begin
        div_rem_d = div_diff2[DivRemWidth-1:0];
        div_digit = 2'b10;
      end else if (!div_diff1[DivRemWidth+2]) begin
        div_rem_d = div_diff1[DivRemWidth-1:0];
        div_digit = 2'b01;
      end else begin
        div_rem_d = div_shifted[DivRemWidth-1:0];
        div_digit = 2'b00;
      end
    end

    always_ff @(posedge i_clk) begin
      if (state_q == ST_DIV_SETUP) begin
        div_rem_q <= {1'b0, r_q[111:59]};
        div_d1_q  <= {x_q[111:59], 1'b0};
        div_d3_q  <= {x_q[111:59], 2'b00} + {1'b0, x_q[111:59], 1'b0};
      end else if (state_q == ST_DIV) begin
        div_rem_q <= div_rem_d;
      end
    end
  end else begin : g_no_fma_div
    assign mul_a_q = '0;
    assign mul_b_q = '0;
    assign mul_prod = '0;
    assign div_rem_q = '0;
    assign div_digit = '0;
  end

  // The product for R. A product below 2 (top bit clear) loads one column
  // higher with E - 1, the step normalization would take next: always for
  // FMA (its operands normalize without an exponent floor), and for FMUL
  // while E is above the floor exponent.
  logic prod_shift;
  logic [112:0] prod_word;
  assign prod_shift = ENABLE_FMA_DIV && !mul_prod[2*MulWidth-1] &&
                      ((dec_q.cls == CL_FMA) || (e_q > floor_p));
  always_comb begin
    if (state_q != ST_MUL) prod_word = '0;
    else if (prod_shift) prod_word = {1'b0, mul_prod[2*MulWidth-2:0], 7'b0};
    else prod_word = {1'b0, mul_prod, 6'b0};
  end

  // ===========================================================================
  // Adder and register next-value selects
  // ===========================================================================
  typedef enum logic [1:0] {
    A_R,
    A_SHL2,
    A_TRUNC  // R[112:48], the integer of a conversion, with columns 47:0 cleared
  } a_sel_e;

  typedef enum logic [1:0] {
    B_ZERO,
    B_X,
    B_QT,
    B_CONST
  } b_sel_e;

  typedef enum logic [1:0] {
    K_D,  // column 59
    K_S,  // column 88
    K_INT,  // column 48
    K_H  // column 101
  } const_sel_e;

  typedef enum logic [2:0] {
    R_HOLD,
    R_SUM,
    R_SHR1,  // sum >> 1, sticky
    R_SHR8,  // sum >> 8, sticky
    R_SHL1,
    R_SHL8,
    R_CLEAR,
    R_COLLAPSE
  } r_sel_e;

  typedef enum logic [2:0] {
    X_HOLD,
    X_LOAD,
    X_SHR1,
    X_SHR8,
    X_SHL1,
    X_COLLAPSE
  } x_sel_e;

  a_sel_e a_sel;
  b_sel_e b_sel;
  const_sel_e k_sel;
  r_sel_e r_sel;
  x_sel_e x_sel;
  logic inv_a, inv_b, cin;
  logic [1:0] qt_low;  // columns 55:54 of the QT vector
  logic qt_b0;  // column 0 of the QT vector

  logic [112:0] a_in, b_in, sum;
  logic [112:0] qt_vec, const_vec;

  always_comb begin
    unique case (a_sel)
      A_SHL2:  a_in = {r_q[110:0], 2'b0};
      A_TRUNC: a_in = {r_q[112:48], 48'b0};
      default: a_in = r_q;
    endcase
  end

  // Quotient or root at [111:56] (a square-root trial value {Q, 01} or
  // {Q, 11} at [111:54]), with an optional bit at column 0.
  assign qt_vec = {1'b0, q_q, qt_low, 53'b0, qt_b0};

  always_comb begin
    const_vec = '0;
    unique case (k_sel)
      K_S:     const_vec[88] = 1'b1;
      K_INT:   const_vec[48] = 1'b1;
      K_H:     const_vec[101] = 1'b1;
      default: const_vec[59] = 1'b1;
    endcase
  end

  always_comb begin
    unique case (b_sel)
      B_X:     b_in = x_q;
      B_QT:    b_in = qt_vec;
      B_CONST: b_in = const_vec;
      default: b_in = '0;
    endcase
  end

  assign sum = (a_in ^ {113{inv_a}}) + (b_in ^ {113{inv_b}}) + {112'b0, cin};

  function automatic logic [112:0] shr1(input logic [112:0] v);
    shr1 = {1'b0, v[112:2], v[1] | v[0]};
  endfunction

  function automatic logic [112:0] shr8(input logic [112:0] v);
    shr8 = {8'b0, v[112:9], |v[8:0]};
  endfunction

  function automatic logic [112:0] collapse(input logic [112:0] v);
    collapse = {112'b0, |v};
  endfunction

  logic fast_r_load;
  logic [112:0] fast_r_data;
  logic [112:0] r_d_iter;
  always_comb begin
    unique case (r_sel)
      R_SUM:      r_d_iter = sum;
      R_SHR1:     r_d_iter = shr1(sum);
      R_SHR8:     r_d_iter = shr8(sum);
      R_SHL1:     r_d_iter = {r_q[111:0], 1'b0};
      R_SHL8:     r_d_iter = {r_q[104:0], 8'b0};
      // Zero, except in ST_MUL, where it is the significand product.
      R_CLEAR:    r_d_iter = prod_word;
      R_COLLAPSE: r_d_iter = collapse(r_q);
      default:    r_d_iter = r_q;
    endcase
  end
  assign r_d = fast_r_load ? fast_r_data : r_d_iter;

  always_comb begin
    unique case (x_sel)
      X_LOAD:     x_d = ld_word;
      X_SHR1:     x_d = shr1(x_q);
      X_SHR8:     x_d = shr8(x_q);
      X_SHL1:     x_d = {x_q[111:0], 1'b0};
      X_COLLAPSE: x_d = collapse(x_q);
      default:    x_d = x_q;
    endcase
  end

  // General exponent arithmetic. Normalization prepares its constant updates
  // independently so its late conditions select data after arithmetic.
  typedef enum logic [1:0] {
    EP_E,
    EP_EX,
    EP_ZERO
  } ep_sel_e;

  typedef enum logic [2:0] {
    EQ_ZERO,
    EQ_M1,
    EQ_M8,
    EQ_LD,     // the selected operand's exponent
    EQ_NOTEX,  // ~EX (with cin: -EX)
    EQ_29,
    EQ_63
  } eq_sel_e;

  ep_sel_e ep_sel;
  eq_sel_e eq_sel;
  logic e_load, e_cin, e_sqrt;
  logic ex_load, ex_dec;
  logic signed [13:0] e_p, e_qv, e_sum;
  logic signed [13:0] sqrt_e_even;  // square-root exponent made even
  logic e_norm_inc, e_norm_dec1, e_norm_dec8, e_norm_min;
  (* keep = "true" *) logic signed [13:0] e_norm_inc_value;
  (* keep = "true" *) logic signed [13:0] e_norm_dec1_value;
  (* keep = "true" *) logic signed [13:0] e_norm_dec8_value;
  wire e_norm_any;
  wire signed [13:0] e_norm_result;

  always_comb begin
    unique case (ep_sel)
      EP_EX:   e_p = ex_q;
      EP_ZERO: e_p = '0;
      default: e_p = e_q;
    endcase
    unique case (eq_sel)
      EQ_M1:    e_qv = -14'sd1;
      EQ_M8:    e_qv = -14'sd8;
      EQ_LD:    e_qv = ld_exp;
      EQ_NOTEX: e_qv = ~ex_q;
      EQ_29:    e_qv = 14'sd29;
      EQ_63:    e_qv = 14'sd63;
      default:  e_qv = '0;
    endcase
  end

  assign e_sum = e_p + e_qv + $signed({13'b0, e_cin});
  assign e_norm_inc_value = e_q + 14'sd1;
  assign e_norm_dec1_value = e_q - 14'sd1;
  assign e_norm_dec8_value = e_q - 14'sd8;
`ifdef FROST_XILINX_PRIMS
  (* dont_touch = "true" *) LUT4 #(
      .INIT(16'hfffe)
  ) u_e_norm_any (
      .I0(e_norm_inc),
      .I1(e_norm_dec1),
      .I2(e_norm_dec8),
      .I3(e_norm_min),
      .O (e_norm_any)
  );
`else
  assign e_norm_any = e_norm_inc || e_norm_dec1 || e_norm_dec8 || e_norm_min;
`endif
  for (genvar bit_index = 0; bit_index < 14; bit_index++) begin : gen_e_norm_result
    wire partial;
`ifdef FROST_XILINX_PRIMS
    (* dont_touch = "true" *) LUT6 #(
        .INIT(64'hfefcfaf0eeccaa00)
    ) u_partial (
        .I0(e_norm_inc_value[bit_index]),
        .I1(e_norm_dec1_value[bit_index]),
        .I2(e_norm_dec8_value[bit_index]),
        .I3(e_norm_inc),
        .I4(e_norm_dec1),
        .I5(e_norm_dec8),
        .O (partial)
    );
    (* dont_touch = "true" *) LUT5 #(
        .INIT(32'hfcccaaaa)
    ) u_select (
        .I0(e_sum[bit_index]),
        .I1(partial),
        .I2(e_norm_min),
        .I3(emin_p[bit_index]),
        .I4(e_norm_any),
        .O (e_norm_result[bit_index])
    );
`else
    assign partial = (e_norm_inc && e_norm_inc_value[bit_index]) ||
        (e_norm_dec1 && e_norm_dec1_value[bit_index]) ||
        (e_norm_dec8 && e_norm_dec8_value[bit_index]);
    assign e_norm_result[bit_index] = e_norm_any ?
        (partial || (e_norm_min && emin_p[bit_index])) : e_sum[bit_index];
`endif
  end
  logic fast_e_load;
  logic signed [13:0] fast_e_data;
  assign sqrt_e_even = e_q - $signed({13'b0, e_q[0]});
  assign e_d = fast_e_load ? fast_e_data :
      (e_sqrt ? (sqrt_e_even >>> 1) : (e_load ? e_norm_result : e_q));
  assign ex_d = ex_load ? ld_exp : (ex_dec ? (ex_q - 14'sd1) : ex_q);

  // ===========================================================================
  // Results
  // ===========================================================================
  // FP results: pack(sign, exponent field, fraction field) at the result
  // precision. Integer results: from R[111:48] or a small constant.
  typedef enum logic [2:0] {
    FE_BIASED,  // datapath: E + bias, or 0 for a subnormal
    FE_ONES,
    FE_MAXN,
    FE_ZERO,
    FE_LD       // the selected operand's field
  } fe_sel_e;

  typedef enum logic [2:0] {
    FF_R,
    FF_ZERO,
    FF_ONES,
    FF_QNAN,
    FF_LD
  } ff_sel_e;

  typedef enum logic [2:0] {
    IR_R64,  // R[111:48]
    IR_RW,  // R[79:48] sign-extended
    IR_SATP,
    IR_SATN,
    IR_ZERO
  } ir_sel_e;

  logic res_load, res_is_fp;
  logic fp_sign;
  fe_sel_e fe_sel;
  ff_sel_e ff_sel;
  ir_sel_e ir_sel;

  logic signed [13:0] be_biased;
  logic [10:0] fp_expf;
  logic [51:0] fp_frac;
  assign be_biased = e_q + bias_p;

  always_comb begin
    unique case (fe_sel)
      FE_ONES: fp_expf = 11'h7FF;
      FE_MAXN: fp_expf = 11'h7FE;  // single: low 8 bits 0xFE; half: low 5 bits 0x1E
      FE_ZERO: fp_expf = '0;
      FE_LD:   fp_expf = ld_expf;
      default: fp_expf = r_q[111] ? be_biased[10:0] : 11'd0;
    endcase
    unique case (ff_sel)
      FF_ZERO: fp_frac = '0;
      FF_ONES: fp_frac = '1;
      FF_QNAN: fp_frac = {1'b1, 51'b0};
      FF_LD: fp_frac = ld_frac;
      default:
      fp_frac = dec_q.dst_d ? r_q[110:59] :
          (dec_q.dst_h ? {r_q[110:101], 42'b0} : {r_q[110:88], 29'b0});
    endcase
  end

  // Saturation values of a conversion to integer (W forms sign-extended).
  logic [63:0] sat_pos, sat_neg;
  always_comb begin
    if (dec_q.int_u) begin
      sat_pos = '1;
      sat_neg = '0;
    end else if (dec_q.int_w) begin
      sat_pos = 64'h0000_0000_7FFF_FFFF;
      sat_neg = 64'hFFFF_FFFF_8000_0000;
    end else begin
      sat_pos = 64'h7FFF_FFFF_FFFF_FFFF;
      sat_neg = 64'h8000_0000_0000_0000;
    end
  end

  logic [63:0] int_res;
  always_comb begin
    unique case (ir_sel)
      IR_RW:    int_res = {{32{r_q[79]}}, r_q[79:48]};
      IR_SATP:  int_res = sat_pos;
      IR_SATN:  int_res = sat_neg;
      IR_ZERO:  int_res = '0;
      default:  int_res = r_q[111:48];
    endcase
  end

  // ===========================================================================
  // Fast paths for moves, comparisons, classification and integer conversion
  // ===========================================================================
  logic [63:0] fast_i2f_int;
  logic is_fast_op;
  always_comb begin
    unique case (dec_q.cls)
      CL_MVXF, CL_MVFX, CL_SGNJ, CL_CLASS, CL_CMP, CL_MINMAX: is_fast_op = 1'b1;
      CL_I2F: is_fast_op = (fast_i2f_int == '0);
      default: is_fast_op = 1'b0;
    endcase
  end

  fp_class_t ca_comb, cb_comb;
  assign ca_comb = classify(opa_q, dec_q.src_d, dec_q.src_h);
  assign cb_comb = classify(opb_q, dec_q.src_d, dec_q.src_h);

  logic [9:0] fast_class_mask;
  always_comb begin
    fast_class_mask = '0;
    if (ca_comb.nan) fast_class_mask[ca_comb.snan ? 8 : 9] = 1'b1;
    else if (ca_comb.infinite) fast_class_mask[ca_comb.sign ? 0 : 7] = 1'b1;
    else if (ca_comb.zero) fast_class_mask[ca_comb.sign ? 3 : 4] = 1'b1;
    else if (ca_comb.exp_zero) fast_class_mask[ca_comb.sign ? 2 : 5] = 1'b1;
    else fast_class_mask[ca_comb.sign ? 1 : 6] = 1'b1;
  end

  logic fast_sgnj_sign;
  always_comb begin
    unique case (dec_q.fn)
      2'd1:    fast_sgnj_sign = !cb_comb.sign;
      2'd2:    fast_sgnj_sign = ca_comb.sign ^ cb_comb.sign;
      default: fast_sgnj_sign = cb_comb.sign;
    endcase
  end

  logic [63:0] fast_sgnj_res;
  always_comb begin
    if (dec_q.dst_d) begin
      fast_sgnj_res = {fast_sgnj_sign, opa_q[62:0]};
    end else begin
      fast_sgnj_res = pack_fp(
        fast_sgnj_sign,
        field_exp(
          opa_q, ca_comb.box_ok, 1'b0, dec_q.src_h
        ),
        field_frac(
          opa_q, ca_comb.box_ok, 1'b0, dec_q.src_h
        ),
        1'b0,
        dec_q.dst_h
      );
    end
  end

  logic [62:0] fast_mag_a, fast_mag_b;
  always_comb begin
    if (dec_q.src_d) begin
      fast_mag_a = opa_q[62:0];
      fast_mag_b = opb_q[62:0];
    end else if (dec_q.src_h) begin
      fast_mag_a = {48'b0, opa_q[14:0]};
      fast_mag_b = {48'b0, opb_q[14:0]};
    end else begin
      fast_mag_a = {32'b0, opa_q[30:0]};
      fast_mag_b = {32'b0, opb_q[30:0]};
    end
  end
  logic fast_mag_lt, fast_mag_eq;
  assign fast_mag_lt = (fast_mag_a < fast_mag_b);
  assign fast_mag_eq = (fast_mag_a == fast_mag_b);

  logic fast_a_lt_b, fast_a_eq_b;
  always_comb begin
    if (ca_comb.zero && cb_comb.zero) begin
      fast_a_lt_b = 1'b0;
      fast_a_eq_b = 1'b1;
    end else if (ca_comb.sign != cb_comb.sign) begin
      fast_a_lt_b = ca_comb.sign;
      fast_a_eq_b = 1'b0;
    end else begin
      fast_a_lt_b = ca_comb.sign ? !(fast_mag_lt || fast_mag_eq) : fast_mag_lt;
      fast_a_eq_b = fast_mag_eq;
    end
  end

  logic fast_cmp_bit;
  logic fast_cmp_nv;
  always_comb begin
    fast_cmp_nv  = 1'b0;
    fast_cmp_bit = 1'b0;
    unique case (dec_q.fn)
      2'd0: begin
        fast_cmp_bit = !(ca_comb.nan || cb_comb.nan) && fast_a_eq_b;
        fast_cmp_nv  = ca_comb.snan || cb_comb.snan;
      end
      // FLTQ and FLEQ (Zfa) raise NV only for a signalling NaN.
      2'd1: begin
        fast_cmp_bit = !(ca_comb.nan || cb_comb.nan) && fast_a_lt_b;
        fast_cmp_nv  = dec_q.alt ? (ca_comb.snan || cb_comb.snan) : (ca_comb.nan || cb_comb.nan);
      end
      default: begin
        fast_cmp_bit = !(ca_comb.nan || cb_comb.nan) && (fast_a_lt_b || fast_a_eq_b);
        fast_cmp_nv  = dec_q.alt ? (ca_comb.snan || cb_comb.snan) : (ca_comb.nan || cb_comb.nan);
      end
    endcase
  end

  logic fast_minmax_pick_b;
  always_comb begin
    if (ca_comb.nan) fast_minmax_pick_b = 1'b1;
    else if (cb_comb.nan) fast_minmax_pick_b = 1'b0;
    else if (ca_comb.zero && cb_comb.zero) fast_minmax_pick_b = !(ca_comb.sign ^ dec_q.fn[0]);
    else fast_minmax_pick_b = !(fast_a_lt_b ^ dec_q.fn[0]);
  end

  // FMINM/FMAXM (Zfa) return the canonical NaN when either operand is a NaN.
  logic [63:0] fast_minmax_res;
  always_comb begin
    if ((ca_comb.nan && cb_comb.nan) || (dec_q.alt && (ca_comb.nan || cb_comb.nan))) begin
      fast_minmax_res = dec_q.dst_d ? 64'h7FF8_0000_0000_0000 :
          (dec_q.dst_h ? 64'hFFFF_FFFF_FFFF_7E00 : 64'hFFFF_FFFF_7FC0_0000);
    end else if (fast_minmax_pick_b) begin
      fast_minmax_res = dec_q.dst_d ? opb_q : pack_fp(
        cb_comb.sign,
        field_exp(
          opb_q, cb_comb.box_ok, 1'b0, dec_q.src_h
        ),
        field_frac(
          opb_q, cb_comb.box_ok, 1'b0, dec_q.src_h
        ),
        1'b0,
        dec_q.dst_h
      );
    end else begin
      fast_minmax_res = dec_q.dst_d ? opa_q : pack_fp(
        ca_comb.sign,
        field_exp(
          opa_q, ca_comb.box_ok, 1'b0, dec_q.src_h
        ),
        field_frac(
          opa_q, ca_comb.box_ok, 1'b0, dec_q.src_h
        ),
        1'b0,
        dec_q.dst_h
      );
    end
  end

  always_comb begin
    if (dec_q.int_w) begin
      fast_i2f_int = dec_q.int_u ? {32'b0, opa_q[31:0]} : {{32{opa_q[31]}}, opa_q[31:0]};
    end else begin
      fast_i2f_int = opa_q;
    end
  end

  logic fast_i2f_sign;
  logic [63:0] fast_i2f_abs;
  assign fast_i2f_sign = !dec_q.int_u && fast_i2f_int[63];
  assign fast_i2f_abs  = fast_i2f_sign ? (-fast_i2f_int) : fast_i2f_int;

  logic [63:0] fast_i2f_abs_q, fast_i2f_norm_q;
  logic [5:0] fast_i2f_lz, fast_i2f_lz_q;
  assign fast_i2f_lz = clz64(fast_i2f_abs_q);

  always_ff @(posedge i_clk) begin
    if (state_q == ST_DEC1) begin
      fast_i2f_abs_q <= fast_i2f_abs;
    end
    if (state_q == ST_I2F_NORM) begin
      fast_i2f_lz_q   <= fast_i2f_lz;
      fast_i2f_norm_q <= fast_i2f_abs_q << fast_i2f_lz;
    end
  end

  logic [10:0] fast_i2f_d_exp;
  logic fast_i2f_d_round_up, fast_i2f_d_inexact, fast_i2f_d_carry;
  logic [51:0] fast_i2f_d_frac;
  always_comb begin
    fast_i2f_d_exp = 11'd1086 - {5'b0, fast_i2f_lz_q};
    fast_i2f_d_round_up = riscv_pkg::fp_compute_round_up(
      rm_q,
      fast_i2f_norm_q[10],
      fast_i2f_norm_q[9],
      |fast_i2f_norm_q[8:0],
      fast_i2f_norm_q[11],
      fast_i2f_sign
    );
    fast_i2f_d_inexact = fast_i2f_norm_q[10] || fast_i2f_norm_q[9] || (|fast_i2f_norm_q[8:0]);
    {fast_i2f_d_carry, fast_i2f_d_frac} =
        {1'b0, fast_i2f_norm_q[62:11]} + {52'b0, fast_i2f_d_round_up};
    if (fast_i2f_d_carry) begin
      fast_i2f_d_exp  = fast_i2f_d_exp + 11'd1;
      fast_i2f_d_frac = '0;
    end
  end

  logic [7:0] fast_i2f_s_exp;
  logic fast_i2f_s_round_up, fast_i2f_s_inexact, fast_i2f_s_carry;
  logic [22:0] fast_i2f_s_frac;
  always_comb begin
    fast_i2f_s_exp = 8'd190 - {2'b0, fast_i2f_lz_q};
    fast_i2f_s_round_up = riscv_pkg::fp_compute_round_up(
      rm_q,
      fast_i2f_norm_q[39],
      fast_i2f_norm_q[38],
      |fast_i2f_norm_q[37:0],
      fast_i2f_norm_q[40],
      fast_i2f_sign
    );
    fast_i2f_s_inexact = fast_i2f_norm_q[39] || fast_i2f_norm_q[38] || (|fast_i2f_norm_q[37:0]);
    {fast_i2f_s_carry, fast_i2f_s_frac} =
        {1'b0, fast_i2f_norm_q[62:40]} + {23'b0, fast_i2f_s_round_up};
    if (fast_i2f_s_carry) begin
      fast_i2f_s_exp  = fast_i2f_s_exp + 8'd1;
      fast_i2f_s_frac = '0;
    end
  end

  // An integer is never below the half-precision normal range, but it can lie
  // above it: from 2^16 on (lz < 48), or when it rounds up to 2^16.
  logic [4:0] fast_i2f_h_exp;
  logic fast_i2f_h_round_up, fast_i2f_h_inexact, fast_i2f_h_carry;
  logic fast_i2f_h_overflow, fast_i2f_h_to_max;
  logic [9:0] fast_i2f_h_frac;
  always_comb begin
    fast_i2f_h_exp = 5'(7'd78 - {1'b0, fast_i2f_lz_q});
    fast_i2f_h_round_up = riscv_pkg::fp_compute_round_up(
      rm_q,
      fast_i2f_norm_q[52],
      fast_i2f_norm_q[51],
      |fast_i2f_norm_q[50:0],
      fast_i2f_norm_q[53],
      fast_i2f_sign
    );
    fast_i2f_h_inexact = |fast_i2f_norm_q[52:0];
    {fast_i2f_h_carry, fast_i2f_h_frac} =
        {1'b0, fast_i2f_norm_q[62:53]} + {10'b0, fast_i2f_h_round_up};
    if (fast_i2f_h_carry) begin
      fast_i2f_h_exp  = fast_i2f_h_exp + 5'd1;
      fast_i2f_h_frac = '0;
    end
    fast_i2f_h_overflow = (fast_i2f_lz_q < 6'd48);
    fast_i2f_h_to_max = (rm_q == riscv_pkg::FRM_RTZ) ||
        ((rm_q == riscv_pkg::FRM_RDN) && !fast_i2f_sign) ||
        ((rm_q == riscv_pkg::FRM_RUP) && fast_i2f_sign);
  end

  logic [63:0] fast_i2f_res;
  riscv_pkg::fp_flags_t fast_i2f_flags;
  always_comb begin
    fast_i2f_flags = '0;
    if (fast_i2f_int == 64'd0) begin
      fast_i2f_res = dec_q.dst_d ? 64'd0 :
          (dec_q.dst_h ? 64'hFFFF_FFFF_FFFF_0000 : 64'hFFFF_FFFF_0000_0000);
    end else if (dec_q.dst_d) begin
      fast_i2f_res = {fast_i2f_sign, fast_i2f_d_exp, fast_i2f_d_frac};
      fast_i2f_flags.nx = fast_i2f_d_inexact;
    end else if (dec_q.dst_h) begin
      if (fast_i2f_h_overflow) begin
        fast_i2f_res = {48'hFFFF_FFFF_FFFF, fast_i2f_sign, fast_i2f_h_to_max ? 15'h7BFF : 15'h7C00};
      end else begin
        fast_i2f_res = {48'hFFFF_FFFF_FFFF, fast_i2f_sign, fast_i2f_h_exp, fast_i2f_h_frac};
      end
      fast_i2f_flags.of = fast_i2f_h_overflow || (&fast_i2f_h_exp);
      fast_i2f_flags.nx = fast_i2f_h_overflow || fast_i2f_h_inexact;
    end else begin
      fast_i2f_res = {32'hFFFF_FFFF, fast_i2f_sign, fast_i2f_s_exp, fast_i2f_s_frac};
      fast_i2f_flags.nx = fast_i2f_s_inexact;
    end
  end

  logic [63:0] fast_res;
  riscv_pkg::fp_flags_t fast_flags;
  always_comb begin
    fast_flags = '0;
    fast_res   = '0;
    unique case (dec_q.cls)
      CL_MVXF: begin
        if (dec_q.src_h) fast_res = {{48{opa_q[15]}}, opa_q[15:0]};
        else fast_res = dec_q.int_w ? {{32{opa_q[31]}}, opa_q[31:0]} : opa_q;
      end
      CL_MVFX: begin
        if (dec_q.alt) fast_res = fli_q;
        else if (dec_q.dst_d) fast_res = opa_q;
        else if (dec_q.dst_h) fast_res = {48'hFFFF_FFFF_FFFF, opa_q[15:0]};
        else fast_res = {32'hFFFF_FFFF, opa_q[31:0]};
      end
      CL_CLASS: begin
        fast_res = {54'b0, fast_class_mask};
      end
      CL_SGNJ: begin
        fast_res = fast_sgnj_res;
      end
      CL_CMP: begin
        fast_res = {63'b0, fast_cmp_bit};
        fast_flags.nv = fast_cmp_nv;
      end
      CL_MINMAX: begin
        fast_res = fast_minmax_res;
        fast_flags.nv = ca_comb.snan || cb_comb.snan;
      end
      CL_I2F: begin  // a zero integer
        fast_res = dec_q.dst_d ? 64'd0 :
            (dec_q.dst_h ? 64'hFFFF_FFFF_FFFF_0000 : 64'hFFFF_FFFF_0000_0000);
      end
      default: ;
    endcase
  end

  logic [63:0] res_calc;
  assign res_calc = res_is_fp ? pack_fp(
      fp_sign, fp_expf, fp_frac, dec_q.dst_d, dec_q.dst_h
  ) : int_res;

  logic fast_cvt_res_en;
  logic [63:0] fast_cvt_res;
  assign res_d = (riscv_pkg::Zfbfmin && state_q == ST_BF16 && bf_done) ? bf_result :
      (state_q == ST_DEC1 && is_fast_op) ? fast_res :
      (state_q == ST_I2F_ROUND) ? fast_i2f_res :
      fast_cvt_res_en ? fast_cvt_res : (!res_load ? res_q : res_calc);

  // ===========================================================================
  // Decode cycle 2: special operands
  // ===========================================================================
  logic sign_p;  // FMA product sign
  logic sign_c;  // FMA addend sign
  logic inf_times_zero;
  assign sign_p = ca_q.sign ^ cb_q.sign ^ dec_q.neg_p;
  assign sign_c = cc_q.sign ^ dec_q.neg_c;
  assign inf_times_zero = (ca_q.infinite && cb_q.zero) || (ca_q.zero && cb_q.infinite);

  typedef enum logic [1:0] {
    SP_NONE,
    SP_QNAN,
    SP_INF,
    SP_ZERO
  } sp_kind_e;

  sp_kind_e sp_kind;
  logic sp_sign;
  riscv_pkg::fp_flags_t sp_flags;

  always_comb begin
    sp_kind  = SP_NONE;
    sp_sign  = 1'b0;
    sp_flags = '0;
    unique case (dec_q.cls)
      CL_ADD: if (ENABLE_FMA_DIV) begin
        if (ca_q.nan || cb_q.nan) begin
          sp_kind = SP_QNAN;
          sp_flags.nv = ca_q.snan || cb_q.snan;
        end else if (ca_q.infinite && cb_q.infinite &&
                     (ca_q.sign != (cb_q.sign ^ dec_q.neg_b))) begin
          sp_kind = SP_QNAN;
          sp_flags.nv = 1'b1;
        end else if (ca_q.infinite) begin
          sp_kind = SP_INF;
          sp_sign = ca_q.sign;
        end else if (cb_q.infinite) begin
          sp_kind = SP_INF;
          sp_sign = cb_q.sign ^ dec_q.neg_b;
        end
      end

      CL_MUL: if (ENABLE_FMA_DIV) begin
        sp_sign = ca_q.sign ^ cb_q.sign;
        if (ca_q.nan || cb_q.nan) begin
          sp_kind = SP_QNAN;
          sp_flags.nv = ca_q.snan || cb_q.snan;
        end else if (inf_times_zero) begin
          sp_kind = SP_QNAN;
          sp_flags.nv = 1'b1;
        end else if (ca_q.infinite || cb_q.infinite) begin
          sp_kind = SP_INF;
        end else if (ca_q.zero || cb_q.zero) begin
          sp_kind = SP_ZERO;
        end
      end

      CL_FMA: if (ENABLE_FMA_DIV) begin
        if (ca_q.nan || cb_q.nan || cc_q.nan) begin
          sp_kind = SP_QNAN;
          sp_flags.nv = ca_q.snan || cb_q.snan || cc_q.snan || inf_times_zero;
        end else if (inf_times_zero) begin
          sp_kind = SP_QNAN;
          sp_flags.nv = 1'b1;
        end else if (ca_q.infinite || cb_q.infinite) begin
          if (cc_q.infinite && (sign_c != sign_p)) begin
            sp_kind = SP_QNAN;
            sp_flags.nv = 1'b1;
          end else begin
            sp_kind = SP_INF;
            sp_sign = sign_p;
          end
        end else if (cc_q.infinite) begin
          sp_kind = SP_INF;
          sp_sign = sign_c;
        end
      end

      CL_DIV: if (ENABLE_FMA_DIV) begin
        sp_sign = ca_q.sign ^ cb_q.sign;
        if (ca_q.nan || cb_q.nan) begin
          sp_kind = SP_QNAN;
          sp_flags.nv = ca_q.snan || cb_q.snan;
        end else if ((ca_q.infinite && cb_q.infinite) || (ca_q.zero && cb_q.zero)) begin
          sp_kind = SP_QNAN;
          sp_flags.nv = 1'b1;
        end else if (ca_q.infinite) begin
          sp_kind = SP_INF;
        end else if (cb_q.infinite) begin
          sp_kind = SP_ZERO;
        end else if (cb_q.zero) begin
          sp_kind = SP_INF;
          sp_flags.dz = 1'b1;
        end else if (ca_q.zero) begin
          sp_kind = SP_ZERO;
        end
      end

      CL_SQRT: if (ENABLE_FMA_DIV) begin
        if (ca_q.nan) begin
          sp_kind = SP_QNAN;
          sp_flags.nv = ca_q.snan;
        end else if (ca_q.sign && !ca_q.zero) begin
          sp_kind = SP_QNAN;
          sp_flags.nv = 1'b1;
        end else if (ca_q.infinite) begin
          sp_kind = SP_INF;
        end else if (ca_q.zero) begin
          sp_kind = SP_ZERO;
          sp_sign = ca_q.sign;
        end
      end

      CL_F2F: begin
        sp_sign = ca_q.sign;
        if (ca_q.nan) begin
          sp_kind = SP_QNAN;
          sp_flags.nv = ca_q.snan;
        end else if (ca_q.infinite) begin
          sp_kind = SP_INF;
        end else if (ca_q.zero) begin
          sp_kind = SP_ZERO;
        end
      end

      // FROUND/FROUNDNX keep infinities and zeros; NaNs give the canonical NaN.
      CL_RND: begin
        sp_sign = ca_q.sign;
        if (ca_q.nan) begin
          sp_kind = SP_QNAN;
          sp_flags.nv = ca_q.snan;
        end else if (ca_q.infinite) begin
          sp_kind = SP_INF;
        end else if (ca_q.zero) begin
          sp_kind = SP_ZERO;
        end
      end

      default: ;
    endcase
    if (sp_kind == SP_QNAN) sp_sign = 1'b0;
  end

  // F2I: zero returns zero. NaNs, infinities, and out-of-range exponents
  // saturate with NV. At the top exponent, only unsigned positive or signed
  // negative operands can remain in range.
  logic f2i_special, f2i_sat;
  always_comb begin
    f2i_special = ca_q.nan || ca_q.infinite || ca_q.zero || f2i_over_q ||
        (f2i_edge_q && !(dec_q.int_u ^ ca_q.sign));
    f2i_sat = !ca_q.zero;
  end

  // ===========================================================================
  // Sequencer
  // ===========================================================================
  logic [5:0] div_steps, qbits;
  assign div_steps = dec_q.src_d ? 6'd28 : 6'd14;
  assign qbits = dec_q.src_d ? 6'd56 : 6'd27;

  // Keep the 113-bit zero test balanced before normalization selects the
  // exponent operation. Sharing partial reductions with the other R tests
  // otherwise creates a deep chain before normalization selection.
  (* keep = "true" *) logic [18:0] r_nonzero_chunks;
  (* keep = "true" *) logic [3:0] r_nonzero_groups;
  logic r_nonzero;
  for (genvar chunk = 0; chunk < 19; chunk++) begin : gen_r_nonzero_chunks
    localparam int BITS = ((113 - 6 * chunk) < 6) ? (113 - 6 * chunk) : 6;
    assign r_nonzero_chunks[chunk] = |r_q[6*chunk+:BITS];
  end
  for (genvar group_idx = 0; group_idx < 4; group_idx++) begin : gen_r_nonzero_groups
    localparam int CHUNKS = ((19 - 6 * group_idx) < 6) ? (19 - 6 * group_idx) : 6;
    assign r_nonzero_groups[group_idx] = |r_nonzero_chunks[6*group_idx+:CHUNKS];
  end
  assign r_nonzero = |r_nonzero_groups;

  logic r_needs_norm, x_needs_norm, r_top8_zero;
  assign r_needs_norm = ENABLE_FMA_DIV && !zr_q && !r_q[111];
  assign x_needs_norm = ENABLE_FMA_DIV && !zx_q && !x_q[111];
  assign r_top8_zero  = (r_q[111:104] == '0);

  // Alignment: EX - E, and its magnitude (collapse from 128 columns).
  logic signed [13:0] align_diff;
  logic [13:0] align_abs;
  assign align_diff = ex_q - e_q;
  assign align_abs  = align_diff[13] ? 14'(-align_diff) : 14'(align_diff);

  logic signed [13:0] denorm_diff;  // emin - E
  logic signed [13:0] denorm_collapse_p, denorm_wrap_p;
  logic denorm_positive, denorm_collapse;
  logic signed [13:0] f2i_diff;  // 63 - EX (F2I shift, set up in ST_XFER)
  assign denorm_diff = emin_p - e_q;
  assign denorm_collapse_p = dec_q.dst_d ? -14'sd1150 : (dec_q.dst_h ? -14'sd142 : -14'sd254);
  assign denorm_wrap_p = dec_q.dst_d ? 14'sd7170 : (dec_q.dst_h ? 14'sd8178 : 14'sd8066);
  // Direct exponent comparisons include the signed subtraction's wraparound.
  assign denorm_positive = (e_q < emin_p) || (e_q > denorm_wrap_p);
  assign denorm_collapse = (e_q <= denorm_collapse_p) || (e_q > denorm_wrap_p);
  assign f2i_diff = 14'sd63 - ex_q;
  logic [6:0] f2i_lshift;  // EX - 63, modulo 128 (FCVTMOD.W.D left shift)
  assign f2i_lshift = ex_q[6:0] - 7'd63;

  logic sh_step8;  // this shift step moves eight columns
  assign sh_step8 = (sh_cnt_q >= 7'd8);

  // NX reporting: every operation except FROUND (Zfa), which never raises it.
  logic fround_nx;
  assign fround_nx = (dec_q.cls != CL_RND) || dec_q.alt;

  // FCVTMOD.W.D always truncates (its encoding admits only rm = RTZ).
  logic [2:0] f2i_rm;
  assign f2i_rm = ((dec_q.cls == CL_F2I) && dec_q.alt) ? riscv_pkg::FRM_RTZ : rm_q;

  logic ovf_to_max;
  assign ovf_to_max = (rm_q == riscv_pkg::FRM_RTZ) ||
      ((rm_q == riscv_pkg::FRM_RDN) && !sr_q) || ((rm_q == riscv_pkg::FRM_RUP) && sr_q);

  // Fast five-cycle FP-to-integer conversion (excluding modular FCVTMOD.W.D).
  logic [52:0] f2i_sig;
  logic f2i_tiny;
  logic signed [13:0] f2i_exp_p1;
  logic [6:0] f2i_amt;
  logic [116:0] f2i_fixed;
  logic f2i_inc;
  logic [64:0] f2i_rounded_mag;
  logic f2i_fast_fits;
  logic [63:0] f2i_fast_raw64, f2i_fast_res;
  assign f2i_sig = dec_q.src_d ? {!ca_q.exp_zero, opa_q[51:0]} :
      (dec_q.src_h ? {!ca_q.exp_zero, opa_q[9:0], 42'b0} : {!ca_q.exp_zero, opa_q[22:0], 29'b0});
  assign f2i_tiny = (ea_q < -14'sd1);
  assign f2i_exp_p1 = ea_q + 14'sd1;
  assign f2i_amt = f2i_exp_p1[6:0];
  assign f2i_fixed = f2i_tiny ? 117'b0 : ({64'b0, f2i_sig} << f2i_amt);
  assign f2i_inc = riscv_pkg::fp_compute_round_up(
      rm_q, round_up_q, 1'b0, inexact_q, r_q[0], ca_q.sign
  );
  assign f2i_rounded_mag = {1'b0, r_q[63:0]} + {64'b0, f2i_inc};
  always_comb begin
    if (dec_q.int_u) begin
      if (ca_q.sign) f2i_fast_fits = (r_q[64:0] == 65'd0);
      else f2i_fast_fits = dec_q.int_w ? (r_q[64:32] == 33'd0) : !r_q[64];
    end else if (dec_q.int_w) begin
      f2i_fast_fits = ca_q.sign ? (r_q[64:0] <= 65'h0_0000_0000_8000_0000) :
          (r_q[64:0] < 65'h0_0000_0000_8000_0000);
    end else begin
      f2i_fast_fits = ca_q.sign ? (r_q[64:0] <= 65'h0_8000_0000_0000_0000) :
          (r_q[64:0] < 65'h0_8000_0000_0000_0000);
    end
    f2i_fast_raw64 = ca_q.sign ? (-r_q[63:0]) : r_q[63:0];
    if (!f2i_fast_fits) f2i_fast_res = ca_q.sign ? sat_neg : sat_pos;
    else begin
      f2i_fast_res = dec_q.int_w ?
          {{32{f2i_fast_raw64[31]}}, f2i_fast_raw64[31:0]} : f2i_fast_raw64;
    end
  end

  // Fast three-cycle widening and four-cycle normal-range narrowing FP-to-FP conversions.
  logic f2f_is_widen, f2f_narrow_fast;
  logic signed [13:0] f2f_exp_biased;
  logic [51:0] f2f_widen_frac;
  logic [63:0] f2f_widen_res;
  logic [22:0] f2f_frac_hi;
  logic f2f_g, f2f_r, f2f_s, f2f_round_up;
  logic [34:0] f2f_pack_s;
  logic [21:0] f2f_pack_h;
  logic f2f_ovf_s, f2f_ovf_h, f2f_ovf_to_max;
  logic [63:0] f2f_narrow_res;
  riscv_pkg::fp_flags_t f2f_narrow_flags;
  assign f2f_is_widen = (dec_q.cls == CL_F2F) &&
      ((dec_q.dst_d && !dec_q.src_d) || (!dec_q.dst_d && !dec_q.dst_h && dec_q.src_h));
  assign f2f_narrow_fast = !ca_q.exp_zero && (ea_q >= emin_p);
  assign f2f_exp_biased = ea_q + bias_p;
  assign f2f_widen_frac = dec_q.src_h ? {opa_q[9:0], 42'b0} : {opa_q[22:0], 29'b0};
  assign f2f_widen_res = pack_fp(
      ca_q.sign, f2f_exp_biased[10:0], f2f_widen_frac, dec_q.dst_d, 1'b0
  );
  always_comb begin
    if (dec_q.src_d && !dec_q.dst_h) begin
      f2f_frac_hi = opa_q[51:29];
      f2f_g = opa_q[28];
      f2f_r = opa_q[27];
      f2f_s = |opa_q[26:0];
    end else if (dec_q.src_d) begin
      f2f_frac_hi = {13'b0, opa_q[51:42]};
      f2f_g = opa_q[41];
      f2f_r = opa_q[40];
      f2f_s = |opa_q[39:0];
    end else begin
      f2f_frac_hi = {13'b0, opa_q[22:13]};
      f2f_g = opa_q[12];
      f2f_r = opa_q[11];
      f2f_s = |opa_q[10:0];
    end
  end
  assign f2f_round_up = riscv_pkg::fp_compute_round_up(
      rm_q, f2f_g, f2f_r, f2f_s, f2f_frac_hi[0], ca_q.sign
  );
  assign f2f_pack_s = {e_q[11:0], r_q[22:0]} + {34'b0, round_up_q};
  assign f2f_pack_h = {e_q[11:0], r_q[9:0]} + {21'b0, round_up_q};
  assign f2f_ovf_s = (f2f_pack_s[34:23] >= 12'd255);
  assign f2f_ovf_h = (f2f_pack_h[21:10] >= 12'd31);
  assign f2f_ovf_to_max = (rm_q == riscv_pkg::FRM_RTZ) ||
      ((rm_q == riscv_pkg::FRM_RDN) && !ca_q.sign) ||
      ((rm_q == riscv_pkg::FRM_RUP) && ca_q.sign);
  always_comb begin
    f2f_narrow_flags = '0;
    if (dec_q.dst_h) begin
      if (f2f_ovf_h) begin
        f2f_narrow_res = {48'hFFFF_FFFF_FFFF, ca_q.sign, f2f_ovf_to_max ? 15'h7BFF : 15'h7C00};
        f2f_narrow_flags.of = 1'b1;
        f2f_narrow_flags.nx = 1'b1;
      end else begin
        f2f_narrow_res = {48'hFFFF_FFFF_FFFF, ca_q.sign, f2f_pack_h[14:0]};
        f2f_narrow_flags.nx = inexact_q;
      end
    end else begin
      if (f2f_ovf_s) begin
        f2f_narrow_res = {
          32'hFFFF_FFFF, ca_q.sign, f2f_ovf_to_max ? 31'h7F7F_FFFF : 31'h7F80_0000
        };
        f2f_narrow_flags.of = 1'b1;
        f2f_narrow_flags.nx = 1'b1;
      end else begin
        f2f_narrow_res = {32'hFFFF_FFFF, ca_q.sign, f2f_pack_s[30:0]};
        f2f_narrow_flags.nx = inexact_q;
      end
    end
  end

  always_comb begin
    state_d = state_q;
    q_d = q_q;
    cnt_d = cnt_q;
    sh_cnt_d = sh_cnt_q;
    sh_x_d = sh_x_q;
    sh_collapse_d = sh_collapse_q;
    ret_d = ret_q;
    sr_d = sr_q;
    sx_d = sx_q;
    zr_d = zr_q;
    zx_d = zx_q;
    eff_sub_d = eff_sub_q;
    qlast_d = qlast_q;
    rem_nz_d = rem_nz_q;
    tiny_d = tiny_q;
    inexact_d = inexact_q;
    round_up_d = round_up_q;
    oor_d = oor_q;
    zero_res_d = zero_res_q;
    flags_d = flags_q;

    ld_sel = SEL_A;
    a_sel = A_R;
    b_sel = B_ZERO;
    k_sel = K_D;
    r_sel = R_HOLD;
    x_sel = X_HOLD;
    inv_a = 1'b0;
    inv_b = 1'b0;
    cin = 1'b0;
    qt_low = 2'b00;
    qt_b0 = 1'b0;
    ep_sel = EP_E;
    eq_sel = EQ_ZERO;
    e_load = 1'b0;
    e_cin = 1'b0;
    e_sqrt = 1'b0;
    e_norm_inc = 1'b0;
    e_norm_dec1 = 1'b0;
    e_norm_dec8 = 1'b0;
    e_norm_min = 1'b0;
    ex_load = 1'b0;
    ex_dec = 1'b0;
    res_load = 1'b0;
    res_is_fp = 1'b1;
    fp_sign = sr_q;
    fe_sel = FE_BIASED;
    ff_sel = FF_R;
    ir_sel = IR_R64;
    fast_r_load = 1'b0;
    fast_r_data = '0;
    fast_e_load = 1'b0;
    fast_e_data = '0;
    fast_cvt_res_en = 1'b0;
    fast_cvt_res = '0;

    unique case (state_q)
      ST_IDLE: begin
        // Make the idle self-loop explicit so late issue readiness selects
        // the next state without feeding the shared enable for iterative states.
        if (i_start) state_d = bf_op ? ST_BF16 : ST_DEC1;
        else state_d = ST_IDLE;
      end

      ST_BF16: begin
        if (bf_done) begin
          flags_d = riscv_pkg::fp_flags_t'(bf_flags);
          state_d = ST_DONE;
        end
        // Without Zfbfmin this state is unused, so leave it as the default does.
        if (!riscv_pkg::Zfbfmin) state_d = ST_IDLE;
      end

      ST_DEC1: begin
        if (is_fast_op) begin
          flags_d = fast_flags;
          state_d = ST_DONE;
        end else if (dec_q.cls == CL_I2F) begin
          flags_d = '0;
          state_d = ST_I2F_NORM;
        end else begin
          state_d = ST_DEC2;
        end
      end

      ST_I2F_NORM: state_d = ST_I2F_ROUND;

      ST_I2F_ROUND: begin
        flags_d = fast_i2f_flags;
        state_d = ST_DONE;
      end

      ST_DEC2: begin
        eff_sub_d = 1'b0;
        zero_res_d = 1'b0;
        tiny_d = 1'b0;
        inexact_d = 1'b0;
        r_sel = R_CLEAR;
        // Shared X-to-R transfer for all retained slow operations.
        x_sel = X_LOAD;
        ex_load = 1'b1;
        sx_d = ca_q.sign;
        zx_d = ca_q.zero;
        sr_d = ca_q.sign;
        flags_d = sp_flags;
        if (sp_kind != SP_NONE) begin
          res_load = 1'b1;
          fp_sign  = sp_sign;
          fe_sel   = (sp_kind == SP_ZERO) ? FE_ZERO : FE_ONES;
          ff_sel   = (sp_kind == SP_QNAN) ? FF_QNAN : FF_ZERO;
          state_d  = ST_DONE;
        end else begin
          unique case (dec_q.cls)
            CL_F2I: begin
              if (dec_q.alt) begin
                // FCVTMOD.W.D: zero gives 0; a NaN or infinity gives 0 with NV.
                if (ca_q.nan || ca_q.infinite || ca_q.zero) begin
                  res_load = 1'b1;
                  res_is_fp = 1'b0;
                  ir_sel = IR_ZERO;
                  flags_d.nv = !ca_q.zero;
                  state_d = ST_DONE;
                end else begin
                  state_d = ST_XFER;
                end
              end else if (f2i_special) begin
                res_load = 1'b1;
                res_is_fp = 1'b0;
                ir_sel = !f2i_sat ? IR_ZERO : ((ca_q.sign && !ca_q.nan) ? IR_SATN : IR_SATP);
                flags_d.nv = f2i_sat;
                state_d = ST_DONE;
              end else begin
                fast_r_load = 1'b1;
                fast_r_data = {49'b0, f2i_fixed[116:53]};
                round_up_d = f2i_fixed[52];
                inexact_d = (|f2i_fixed[51:0]) || f2i_tiny;
                state_d = ST_F2I_SHIFT;
              end
            end
            CL_F2F: begin
              if (f2f_is_widen) begin
                if (!ca_q.exp_zero) begin
                  fast_cvt_res_en = 1'b1;
                  fast_cvt_res = f2f_widen_res;
                  flags_d = '0;
                  state_d = ST_DONE;
                end else begin
                  state_d = ST_XFER;
                end
              end else if (f2f_narrow_fast) begin
                fast_r_load = 1'b1;
                fast_r_data = {90'b0, f2f_frac_hi};
                fast_e_load = 1'b1;
                fast_e_data = f2f_exp_biased;
                round_up_d = f2f_round_up;
                inexact_d = f2f_g || f2f_r || f2f_s;
                state_d = ST_F2F_ROUND;
              end else begin
                state_d = ST_XFER;
              end
            end
            CL_MUL, CL_FMA: if (ENABLE_FMA_DIV) begin
              sr_d = sign_p;
              zr_d = ca_q.zero || cb_q.zero;
              // A zero product (FMA only; FMUL's is a special case) adds
              // nothing: continue with R = 0 and the addend.
              state_d = (ca_q.zero || cb_q.zero) ? ST_FMA_C : ST_LOADB;
            end
            CL_DIV: if (ENABLE_FMA_DIV) begin
              sr_d = ca_q.sign ^ cb_q.sign;
              state_d = ST_XFER;
            end
            CL_RND: begin
              if (f2i_over_q) begin
                // Already integral: the operand itself.
                res_load = 1'b1;
                fp_sign  = ca_q.sign;
                fe_sel   = FE_LD;
                ff_sel   = FF_LD;
                state_d  = ST_DONE;
              end else begin
                state_d = ST_XFER;
              end
            end
            CL_SQRT: if (ENABLE_FMA_DIV) begin
              sr_d = 1'b0;
              state_d = ST_XFER;
            end
            default: state_d = ST_XFER;
          endcase
        end
      end

      ST_LOADB: if (ENABLE_FMA_DIV) begin
        // Product exponent; the multiplier started in ST_DEC2.
        ep_sel  = EP_EX;
        eq_sel  = EQ_LD;
        ld_sel  = SEL_B;
        e_cin   = 1'b1;
        e_load  = 1'b1;
        cnt_d   = MulWait;
        state_d = ST_MUL;
      end

      ST_XFER: begin
        // R was cleared in ST_DEC2, so the adder passes X.
        b_sel  = B_X;
        r_sel  = R_SUM;
        ep_sel = EP_EX;
        e_load = 1'b1;
        unique case (dec_q.cls)
          CL_ADD: if (ENABLE_FMA_DIV) begin
            sr_d = sx_q;
            zr_d = zx_q;
            ld_sel = SEL_B;
            x_sel = X_LOAD;
            ex_load = 1'b1;
            sx_d = cb_q.sign ^ dec_q.neg_b;
            zx_d = cb_q.zero;
            state_d = ST_NORM_OPS;
          end
          CL_DIV: if (ENABLE_FMA_DIV) begin
            zr_d = 1'b0;
            ld_sel = SEL_B;
            x_sel = X_LOAD;
            ex_load = 1'b1;
            zx_d = 1'b0;
            state_d = ST_NORM_OPS;
          end
          CL_SQRT: if (ENABLE_FMA_DIV) begin
            zr_d = 1'b0;
            zx_d = 1'b1;
            state_d = ST_NORM_OPS;
          end
          CL_F2I, CL_RND: begin
            // Shift the integer LSB to column 48 (E = 63). Only FCVTMOD.W.D
            // reaches here with an exponent above 63: it shifts left, and
            // from 21 columns on its low 32 integer bits are all zero.
            ep_sel = EP_ZERO;
            eq_sel = EQ_63;
            sh_x_d = 1'b0;
            ret_d  = RET_F2I;
            if (f2i_diff[13]) begin
              sh_collapse_d = (f2i_diff <= -14'sd21);
              sh_cnt_d = f2i_lshift;
              state_d = ST_F2I_LSHIFT;
            end else begin
              sh_collapse_d = (f2i_diff >= 14'sd128);
              sh_cnt_d = f2i_diff[6:0];
              state_d = (f2i_diff == '0) ? ST_F2I_RPREP : ST_RSHIFT;
            end
          end
          default: state_d = ST_BE_NORM;  // CL_F2F
        endcase
      end

      ST_MUL: if (ENABLE_FMA_DIV) begin
        // Wait for the product. FMA loads its addend into X meanwhile (the
        // work of ST_FMA_C), so the sum starts as soon as the product lands.
        if (dec_q.cls == CL_FMA) begin
          ld_sel = SEL_C;
          x_sel = X_LOAD;
          ex_load = 1'b1;
          sx_d = sign_c;
          zx_d = cc_q.zero;
        end
        cnt_d = cnt_q - 6'd1;
        if (cnt_q == '0) begin
          r_sel   = R_CLEAR;  // the product (prod_word)
          eq_sel  = prod_shift ? EQ_M1 : EQ_ZERO;
          e_load  = 1'b1;
          state_d = (dec_q.cls == CL_FMA) ? ST_NORM_OPS : ST_BE_NORM;
        end
      end

      ST_FMA_C: if (ENABLE_FMA_DIV) begin
        ld_sel = SEL_C;
        x_sel = X_LOAD;
        ex_load = 1'b1;
        sx_d = sign_c;
        zx_d = cc_q.zero;
        state_d = ST_NORM_OPS;
      end

      ST_NORM_OPS: if (ENABLE_FMA_DIV) begin
        if (r_needs_norm) begin
          r_sel  = r_top8_zero ? R_SHL8 : R_SHL1;
          eq_sel = r_top8_zero ? EQ_M8 : EQ_M1;
          e_load = 1'b1;
        end
        if (x_needs_norm) begin
          x_sel  = X_SHL1;
          ex_dec = 1'b1;
        end
        if (!r_needs_norm && !x_needs_norm) begin
          unique case (dec_q.cls)
            CL_DIV: state_d = ST_DIV_SETUP;
            CL_SQRT: state_d = ST_SQRT_SETUP;
            default: begin
              // Add and FMA: align the smaller-exponent operand. A zero operand
              // needs no alignment (R = 0 takes X's exponent).
              ret_d = RET_ADD;
              sh_x_d = align_diff[13];
              sh_collapse_d = (align_abs >= 14'd128);
              sh_cnt_d = align_abs[6:0];
              ep_sel = EP_EX;
              if (zx_q) begin
                state_d = ST_ADD;
              end else if (zr_q) begin
                e_load  = 1'b1;
                state_d = ST_ADD;
              end else begin
                e_load  = !align_diff[13];
                state_d = (align_diff == '0) ? ST_ADD : ST_RSHIFT;
              end
            end
          endcase
        end
      end

      ST_RSHIFT: begin
        if (sh_collapse_q) begin
          if (ENABLE_FMA_DIV && sh_x_q) x_sel = X_COLLAPSE;
          else r_sel = R_COLLAPSE;
          sh_cnt_d = '0;
        end else begin
          if (ENABLE_FMA_DIV && sh_x_q) x_sel = sh_step8 ? X_SHR8 : X_SHR1;
          else r_sel = sh_step8 ? R_SHR8 : R_SHR1;
          sh_cnt_d = sh_cnt_q - (sh_step8 ? 7'd8 : 7'd1);
        end
        if (sh_collapse_q || (sh_cnt_q == 7'd1) || (sh_cnt_q == 7'd8)) begin
          unique case (ret_q)
            RET_SQRT: if (ENABLE_FMA_DIV) state_d = ST_SQRT;
            RET_F2I:  state_d = ST_F2I_RPREP;
            RET_BE:   state_d = ST_BE_RPREP;
            default: if (ENABLE_FMA_DIV) state_d = ST_ADD;
          endcase
        end
      end

      ST_ADD: if (ENABLE_FMA_DIV) begin
        b_sel = B_X;
        inv_b = sr_q ^ sx_q;
        cin = sr_q ^ sx_q;
        r_sel = R_SUM;
        eff_sub_d = sr_q ^ sx_q;
        state_d = (sr_q ^ sx_q) ? ST_NEGATE : ST_BE_NORM;
      end

      ST_NEGATE: if (ENABLE_FMA_DIV) begin
        if (r_q[112]) begin
          inv_a = 1'b1;
          cin   = 1'b1;
          r_sel = R_SUM;
          sr_d  = !sr_q;
        end
        state_d = ST_BE_NORM;
      end

      ST_DIV_SETUP: if (ENABLE_FMA_DIV) begin
        // E = E_A - E_B; the recurrence loads a, D and 3D (see above).
        eq_sel = EQ_NOTEX;
        e_cin = 1'b1;
        e_load = 1'b1;
        q_d = '0;
        cnt_d = div_steps;
        state_d = ST_DIV;
      end

      ST_DIV: if (ENABLE_FMA_DIV) begin
        // Two quotient bits per step. The last step of a single or half
        // operation leaves its 28 bits left-aligned in Q, as double's 56 are,
        // so the leading quotient bit lands at column 111 at every precision.
        cnt_d = cnt_q - 6'd1;
        if ((cnt_q == 6'd1) && !dec_q.src_d) q_d = {q_q[25:0], div_digit, 28'b0};
        else q_d = {q_q[53:0], div_digit};
        if (cnt_q == 6'd1) state_d = ST_QFIN;
      end

      ST_SQRT_SETUP: if (ENABLE_FMA_DIV) begin
        // An odd exponent moves one factor of two into the radicand: its first
        // bit pair then starts one column higher. The radicand goes below the
        // remainder field R[111:54], first pair at R[53:52].
        e_sqrt = 1'b1;
        sh_x_d = 1'b0;
        sh_collapse_d = 1'b0;
        sh_cnt_d = e_q[0] ? 7'd58 : 7'd59;
        ret_d = RET_SQRT;
        q_d = '0;
        cnt_d = qbits;
        state_d = ST_RSHIFT;
      end

      ST_SQRT: if (ENABLE_FMA_DIV) begin
        // Non-restoring: Pk = 4Pk-1 + pair - (4Q + 1) if Pk-1 >= 0, else
        // 4Pk-1 + pair + (4Q + 3). Root bit k is Pk >= 0.
        a_sel = A_SHL2;
        b_sel = B_QT;
        qt_low = r_q[112] ? 2'b11 : 2'b01;
        inv_b = !r_q[112];
        cin = !r_q[112];
        r_sel = R_SUM;
        cnt_d = cnt_q - 6'd1;
        if (cnt_q == 6'd1) begin
          // Q must still hold the root without its last bit for the fix-up.
          qlast_d = !sum[112];
          state_d = ST_SQRT_FIX;
        end else begin
          q_d = {q_q[54:0], !sum[112]};
        end
      end

      ST_SQRT_FIX: if (ENABLE_FMA_DIV) begin
        if (r_q[112]) begin
          b_sel  = B_QT;
          qt_low = 2'b01;
          r_sel  = R_SUM;
        end
        q_d = {q_q[54:0], qlast_q};
        state_d = ST_QFIN;
      end

      ST_QFIN: if (ENABLE_FMA_DIV) begin
        rem_nz_d = (ENABLE_FMA_DIV && dec_q.cls == CL_DIV) ? (div_rem_q != '0) : r_nonzero;
        r_sel = R_CLEAR;
        state_d = ST_QXFER;
      end

      ST_QXFER: if (ENABLE_FMA_DIV) begin
        // Quotient or root to R[111:56], the remainder as sticky. A single or
        // half root has 27 bits, at R[82:56]; its quotient is already
        // left-aligned.
        b_sel   = B_QT;
        qt_b0   = rem_nz_q;
        r_sel   = R_SUM;
        eq_sel  = EQ_29;
        e_load  = !dec_q.dst_d && (dec_q.cls == CL_SQRT);
        state_d = ST_BE_NORM;
      end

      ST_F2I_LSHIFT: begin
        if (sh_collapse_q) begin
          r_sel   = R_CLEAR;
          state_d = ST_F2I_RPREP;
        end else begin
          r_sel = sh_step8 ? R_SHL8 : R_SHL1;
          sh_cnt_d = sh_cnt_q - (sh_step8 ? 7'd8 : 7'd1);
          if ((sh_cnt_q == 7'd1) || (sh_cnt_q == 7'd8)) state_d = ST_F2I_RPREP;
        end
      end

      ST_F2I_RPREP: begin
        round_up_d =
            riscv_pkg::fp_compute_round_up(f2i_rm, ib_guard, ib_round, ib_sticky, r_q[48], sr_q);
        inexact_d = ib_guard || ib_round || ib_sticky;
        state_d = ST_F2I_ROUND;
      end

      ST_F2I_ROUND: begin
        b_sel = round_up_q ? B_CONST : B_ZERO;
        k_sel = K_INT;
        r_sel = R_SUM;
        // FROUND renormalizes the rounded integer (E = 63) as an FP value,
        // without the rounding bits below it.
        if (dec_q.cls == CL_RND) a_sel = A_TRUNC;
        state_d = (dec_q.cls == CL_RND) ? ST_BE_NORM : ST_F2I_CHECK;
      end

      ST_F2I_CHECK: begin
        oor_d   = f2i_oor;
        state_d = ST_F2I_NEG;
      end

      ST_F2I_NEG: begin
        // FCVTMOD.W.D never saturates: it keeps the integer's low 32 bits.
        if (oor_q && !dec_q.alt) begin
          res_load = 1'b1;
          res_is_fp = 1'b0;
          ir_sel = sr_q ? IR_SATN : IR_SATP;
          flags_d = '0;
          flags_d.nv = 1'b1;
          state_d = ST_DONE;
        end else begin
          if (sr_q && !dec_q.int_u) begin
            // Two's complement of the integer at [111:48]; the bits below
            // are not part of the result.
            inv_a = 1'b1;
            b_sel = B_CONST;
            k_sel = K_INT;
            r_sel = R_SUM;
          end
          state_d = ST_INT_OUT;
        end
      end

      ST_INT_OUT: begin
        res_load  = 1'b1;
        res_is_fp = 1'b0;
        flags_d   = '0;
        ir_sel = dec_q.int_w ? IR_RW : IR_R64;
        if (dec_q.alt) begin
          // FCVTMOD.W.D still sign-extends the low word on overflow.
          flags_d.nv = f2i_over_q || oor_q;
          flags_d.nx = inexact_q && !(f2i_over_q || oor_q);
        end else flags_d.nx = inexact_q;
        state_d = ST_DONE;
      end

      ST_BE_NORM: begin
        if (r_q[112]) begin
          r_sel = R_SHR1;
          e_norm_inc = 1'b1;
          e_load = 1'b1;
        end else if (!r_nonzero) begin
          zero_res_d = 1'b1;
          state_d = ST_BE_PACK;
        end else if (!r_q[111] && (e_q > floor_p)) begin
          e_load = 1'b1;
          if (r_top8_zero && (e_q >= floor_step8_p)) begin
            r_sel = R_SHL8;
            e_norm_dec8 = 1'b1;
          end else begin
            r_sel = R_SHL1;
            e_norm_dec1 = 1'b1;
          end
        end else begin
          tiny_d = be_tiny;
          if (denorm_positive) begin
            // Subnormal result: shift right to the minimum exponent.
            e_norm_min = 1'b1;
            e_load = 1'b1;
            sh_x_d = 1'b0;
            sh_collapse_d = denorm_collapse;
            sh_cnt_d = denorm_diff[6:0];
            ret_d = RET_BE;
            state_d = ST_RSHIFT;
          end else begin
            state_d = ST_BE_RPREP;
          end
        end
      end

      ST_BE_RPREP: begin
        round_up_d =
            riscv_pkg::fp_compute_round_up(rm_q, rb_guard, rb_round, rb_sticky, rb_lsb, sr_q);
        // inexact_q is zero here except after FROUND's integer rounding.
        inexact_d = rb_guard || rb_round || rb_sticky || inexact_q;
        // Widening a finite value is exact, including a source subnormal
        // after normalization. No increment or carry can change the result.
        if (dec_q.cls == CL_F2F && (dec_q.src_h || dec_q.dst_d)) state_d = ST_BE_PACK;
        else state_d = ST_BE_ROUND;
      end

      ST_BE_ROUND: begin
        b_sel   = round_up_q ? B_CONST : B_ZERO;
        k_sel   = dec_q.dst_d ? K_D : (dec_q.dst_h ? K_H : K_S);
        r_sel   = R_SUM;
        state_d = ST_BE_CARRY;
      end

      ST_BE_CARRY: begin
        if (r_q[112]) begin
          r_sel = R_SHR1;
          e_norm_inc = 1'b1;
          e_load = 1'b1;
        end
        state_d = ST_BE_PACK;
      end

      ST_BE_PACK: begin
        res_load = 1'b1;
        flags_d  = '0;
        if (zero_res_q) begin
          fp_sign = (ENABLE_FMA_DIV && eff_sub_q) ? (rm_q == riscv_pkg::FRM_RDN) : sr_q;
          fe_sel = FE_ZERO;
          ff_sel = FF_ZERO;
          // Only FROUNDNX reaches a zero result inexact.
          flags_d.nx = inexact_q && fround_nx;
        end else if (e_q > emax_p) begin
          fe_sel = ovf_to_max ? FE_MAXN : FE_ONES;
          ff_sel = ovf_to_max ? FF_ONES : FF_ZERO;
          flags_d.of = 1'b1;
          flags_d.nx = 1'b1;
        end else begin
          flags_d.uf = tiny_q && inexact_q;
          flags_d.nx = inexact_q && fround_nx;
        end
        state_d = ST_DONE;
      end

      ST_F2I_SHIFT: begin
        fast_r_load = 1'b1;
        fast_r_data = {48'b0, f2i_rounded_mag};
        inexact_d = round_up_q || inexact_q;
        state_d = ST_F2I_PACK;
      end

      ST_F2I_PACK: begin
        fast_cvt_res_en = 1'b1;
        fast_cvt_res = f2i_fast_res;
        flags_d = '0;
        if (!f2i_fast_fits) flags_d.nv = 1'b1;
        else flags_d.nx = inexact_q;
        state_d = ST_DONE;
      end

      ST_F2F_ROUND: begin
        fast_cvt_res_en = 1'b1;
        fast_cvt_res = f2f_narrow_res;
        flags_d = f2f_narrow_flags;
        state_d = ST_DONE;
      end

      ST_DONE: state_d = ST_IDLE;

      default: state_d = ST_IDLE;
    endcase

    if (i_kill && (state_q != ST_IDLE)) state_d = ST_IDLE;
  end

  always_ff @(posedge i_clk) begin
    if (!i_rst_n) state_q <= ST_IDLE;
    else state_q <= state_d;
  end

  always_ff @(posedge i_clk) begin
    if (i_start && (state_q == ST_IDLE)) begin
      dec_q <= decode_op(i_op, i_half);
      rm_q  <= i_rm;
      opa_q <= i_src1;
      opb_q <= i_src2;
      opc_q <= ENABLE_FMA_DIV ? i_src3 : '0;
      fli_q <= fli_value(i_fli_index, i_op == riscv_pkg::FLI_D, i_op == riscv_pkg::FLI_H);
    end
    if (state_q == ST_DEC1) begin
      ca_q <= classify(opa_q, dec_q.src_d, dec_q.src_h);
      cb_q <= ENABLE_FMA_DIV ? classify(opb_q, dec_q.src_d, arith_h) : '0;
      cc_q <= ENABLE_FMA_DIV ? classify(opc_q, dec_q.src_d, arith_h) : '0;
      ea_q <= unbiased_exp(opa_q, dec_q.src_d, dec_q.src_h);
      eb_q <= ENABLE_FMA_DIV ? unbiased_exp(opb_q, dec_q.src_d, arith_h) : '0;
      ec_q <= ENABLE_FMA_DIV ? unbiased_exp(opc_q, dec_q.src_d, arith_h) : '0;
      f2i_over_q <= (unbiased_exp(opa_q, dec_q.src_d, dec_q.src_h) > f2i_limit);
      f2i_edge_q <= (unbiased_exp(opa_q, dec_q.src_d, dec_q.src_h) == f2i_limit);
    end
    r_q <= r_d;
    x_q <= x_d;
    q_q <= ENABLE_FMA_DIV ? q_d : '0;
    e_q <= e_d;
    ex_q <= ex_d;
    cnt_q <= ENABLE_FMA_DIV ? cnt_d : '0;
    sh_cnt_q <= sh_cnt_d;
    sh_x_q <= sh_x_d;
    sh_collapse_q <= sh_collapse_d;
    ret_q <= ret_d;
    sr_q <= sr_d;
    sx_q <= sx_d;
    zr_q <= ENABLE_FMA_DIV ? zr_d : 1'b0;
    zx_q <= zx_d;
    eff_sub_q <= ENABLE_FMA_DIV ? eff_sub_d : '0;
    qlast_q <= ENABLE_FMA_DIV ? qlast_d : 1'b0;
    rem_nz_q <= ENABLE_FMA_DIV ? rem_nz_d : 1'b0;
    tiny_q <= tiny_d;
    inexact_q <= inexact_d;
    round_up_q <= round_up_d;
    oor_q <= oor_d;
    zero_res_q <= zero_res_d;
    res_q <= res_d;
    flags_q <= flags_d;
  end

`ifndef SYNTHESIS
  always_ff @(posedge i_clk) begin
    if (reset_seen_q && i_rst_n && state_q == ST_BE_RPREP && state_d == ST_BE_PACK) begin
      p_exact_widen : assert (!(rb_guard || rb_round || rb_sticky || inexact_q || r_q[112]));
    end
    if (reset_seen_q && i_rst_n && i_start && (state_q != ST_IDLE)) begin
`ifdef FROST_SIM_ASSERTIONS
      assert (1'b0) else
`endif
      $error("fp_engine: start while busy (op %0d)", i_op);
    end
  end
`endif

endmodule : fp_engine
