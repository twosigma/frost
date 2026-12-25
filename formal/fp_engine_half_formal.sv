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

// The half-precision operations that fp_engine finishes in a fixed time:
// comparisons, minimum and maximum, sign injection, FCLASS and conversions
// from integers. Each is launched from an arbitrary engine state that reads
// idle, so its result cannot depend on earlier operations. The reference
// works on the binary16 fields and on the integer's value.
module fp_engine_half_formal (
    input logic i_clk,
    input riscv_pkg::instr_op_e i_op,
    input logic [2:0] i_rm,
    input logic [63:0] i_src1,
    i_src2,
    i_src3,
    input logic [4:0] i_fli_index,
    input logic i_half
);
  import riscv_pkg::*;

  localparam logic [15:0] QuietNan = 16'h7E00, Infinity = 16'h7C00, Largest = 16'h7BFF;
  localparam fp_flags_t NoFlags = '0;

  typedef struct packed {
    logic [63:0] value;
    fp_flags_t   flags;
  } outcome_t;

  // An operand without 48 upper ones reads as the canonical NaN.
  function automatic logic [15:0] unbox(input logic [63:0] register_value);
    return &register_value[63:16] ? register_value[15:0] : QuietNan;
  endfunction
  function automatic logic is_nan(input logic [15:0] half);
    return half[14:0] > Infinity[14:0];
  endfunction
  function automatic logic is_signaling(input logic [15:0] half);
    return is_nan(half) && !half[9];
  endfunction
  // The encoding as a signed integer, with both zeros at 0 or, for minimum and
  // maximum, with -0 below +0.
  function automatic logic signed [16:0] order(input logic [15:0] half, input logic split_zeros);
    logic signed [16:0] magnitude;
    magnitude = {2'b00, half[14:0]};
    return half[15] ? -magnitude - 17'(split_zeros) : magnitude;
  endfunction
  function automatic fp_flags_t invalid(input logic condition);
    fp_flags_t flags;
    flags = NoFlags;
    flags.nv = condition;
    return flags;
  endfunction
  function automatic outcome_t half_outcome(input logic [15:0] half, input fp_flags_t flags);
    return '{value: {48'hFFFF_FFFF_FFFF, half}, flags: flags};
  endfunction

  function automatic outcome_t compare(input instr_op_e op, input logic [15:0] a,
                                       input logic [15:0] b);
    logic less, equal, unordered, signaling, result;
    less = order(a, 1'b0) < order(b, 1'b0);
    equal = order(a, 1'b0) == order(b, 1'b0);
    unordered = is_nan(a) || is_nan(b);
    signaling = is_signaling(a) || is_signaling(b);
    case (op)
      FEQ_S:         result = equal;
      FLT_S, FLTQ_S: result = less;
      default:       result = less || equal;
    endcase
    return
    '{
        value: 64'(result && !unordered),
        flags: invalid(op == FLT_S || op == FLE_S ? unordered : signaling)
    }
    ;
  endfunction

  function automatic outcome_t select(input instr_op_e op, input logic [15:0] a,
                                      input logic [15:0] b);
    logic [15:0] result;
    logic maximum, take_a;
    maximum = op == FMAX_S || op == FMAXM_S;
    take_a  = maximum ? order(a, 1'b1) >= order(b, 1'b1) : order(a, 1'b1) <= order(b, 1'b1);
    result  = take_a ? a : b;
    if (is_nan(a) || is_nan(b)) begin
      if (op == FMINM_S || op == FMAXM_S || (is_nan(a) && is_nan(b))) result = QuietNan;
      else result = is_nan(a) ? b : a;
    end
    return half_outcome(result, invalid(is_signaling(a) || is_signaling(b)));
  endfunction

  function automatic outcome_t classify(input logic [15:0] a);
    logic [3:0] index;
    if (is_nan(a)) index = is_signaling(a) ? 4'd8 : 4'd9;
    else if (a[14:0] == Infinity[14:0]) index = a[15] ? 4'd0 : 4'd7;
    else if (a[14:0] == 0) index = a[15] ? 4'd3 : 4'd4;
    else if (a[14:10] == 0) index = a[15] ? 4'd2 : 4'd5;
    else index = a[15] ? 4'd1 : 4'd6;
    return '{value: 64'd1 << index, flags: NoFlags};
  endfunction

  function automatic outcome_t from_integer(input instr_op_e op, input logic [2:0] rm,
                                            input logic [63:0] source);
    logic negative, up, inexact, to_infinity;
    logic [63:0] magnitude, kept, dropped, middle;
    logic [15:0] result;
    fp_flags_t flags;
    int exponent;
    case (op)
      FCVT_S_W:  magnitude = 64'(signed'(source[31:0]));
      FCVT_S_WU: magnitude = 64'(source[31:0]);
      default:   magnitude = source;
    endcase
    negative = (op == FCVT_S_W || op == FCVT_S_L) && magnitude[63];
    if (negative) magnitude = -magnitude;
    exponent = 0;
    for (int i = 0; i < 16; i++) if (magnitude[i]) exponent = i;
    // Eleven significand bits are kept. Every value below 2**11 is exact.
    kept = exponent > 10 ? magnitude >> (exponent - 10) : magnitude << (10 - exponent);
    dropped = exponent > 10 ? magnitude & ((64'd1 << (exponent - 10)) - 64'd1) : 64'd0;
    middle = exponent > 10 ? 64'd1 << (exponent - 11) : 64'd1;
    case (rm)
      3'd0:    up = dropped > middle || (dropped == middle && kept[0]);
      3'd1:    up = 1'b0;
      3'd2:    up = negative && dropped != 0;
      3'd3:    up = !negative && dropped != 0;
      default: up = dropped >= middle;
    endcase
    kept = kept + 64'(up);
    inexact = dropped != 0;
    if (kept[11]) exponent = exponent + 1;
    result = {negative, 5'(exponent + 15), kept[11] ? 10'd0 : kept[9:0]};
    flags = NoFlags;
    flags.nx = inexact;
    if (magnitude == 0) result = 16'd0;
    if (magnitude[63:16] != 0 || (magnitude != 0 && exponent == 16)) begin
      to_infinity = rm == 3'd0 || rm == 3'd4 || (rm == 3'd2 && negative) ||
                    (rm == 3'd3 && !negative);
      result = {negative, to_infinity ? Infinity[14:0] : Largest[14:0]};
      flags.of = 1'b1;
      flags.nx = 1'b1;
    end
    return half_outcome(result, flags);
  endfunction

  wire comparison = i_op inside {FEQ_S, FLT_S, FLE_S, FLTQ_S, FLEQ_S};
  wire selection = i_op inside {FMIN_S, FMAX_S, FMINM_S, FMAXM_S};
  wire injection = i_op inside {FSGNJ_S, FSGNJN_S, FSGNJX_S};
  wire integer_source = i_op inside {FCVT_S_W, FCVT_S_WU, FCVT_S_L, FCVT_S_LU};
  wire [15:0] a = unbox(i_src1), b = unbox(i_src2);
  wire zero_integer = i_op inside {FCVT_S_L, FCVT_S_LU} ? i_src1 == 0 : i_src1[31:0] == 0;

  outcome_t expected, held;
  always_comb begin
    if (comparison) expected = compare(i_op, a, b);
    else if (selection) expected = select(i_op, a, b);
    else if (integer_source) expected = from_integer(i_op, i_rm, i_src1);
    else if (injection)
      expected = half_outcome(
        {(i_op == FSGNJ_S ? 1'b0 : i_op == FSGNJN_S ? 1'b1 : a[15]) ^ b[15], a[14:0]}, NoFlags
      );
    else expected = classify(a);
  end

  // Launch in the first cycle, then count to the operation's fixed latency.
  logic [2:0] age = 0, latency;
  logic conversion, box_missing;
  logic idle, done;
  logic [63:0] result;
  fp_flags_t flags;
  always_ff @(posedge i_clk) begin
    if (age != 7) age <= age + 1'b1;
    if (age == 0) begin
      held <= expected;
      latency <= integer_source && !zero_integer ? 3'd4 : 3'd2;
      conversion <= integer_source;
      box_missing <= !integer_source && !(&i_src1[63:16]);
    end
  end
  always_comb begin
    if (age == 0) begin
      assume (idle);
      assume (i_half);
      assume (comparison || selection || injection || integer_source || i_op == FCLASS_S);
      assume (!integer_source || i_rm <= 3'd4);
    end
  end
  fp_engine #(
      .ENABLE_FMA_DIV(1'b0)
  ) engine (
      .i_clk,
      .i_rst_n (1'b1),
      .i_start (age == 0),
      .i_op,
      .i_rm,
      .i_src1,
      .i_src2,
      .i_src3,
      .i_fli_index,
      .i_half,
      .i_kill  (1'b0),
      .o_idle  (idle),
      .o_done  (done),
      .o_result(result),
      .o_flags (flags)
  );
  always @(posedge i_clk) begin
    if (age != 0 && age <= latency) begin
      a_cycle : assert (done == (age == latency));
      if (done) begin
        a_value : assert (result == held.value);
        a_flags : assert (flags == held.flags);
      end
    end
    if (age != 0 && done) begin
      c_select : cover (!conversion && result[63:16] == '1);
      c_box : cover (box_missing);
      c_invalid : cover (flags.nv);
      c_zero : cover (conversion && latency == 2);
      c_exact : cover (conversion && latency == 4 && flags == NoFlags);
      c_infinity : cover (conversion && result[14:0] == Infinity[14:0] && flags.of);
      c_largest : cover (conversion && result[14:0] == Largest[14:0] && flags.of);
      c_carry : cover (conversion && result[9:0] == 0 && flags.nx && !flags.of);
    end
  end
endmodule
