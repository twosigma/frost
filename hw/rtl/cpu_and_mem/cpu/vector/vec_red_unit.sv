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
  The vector unit's reduction unit: vredsum, vredand, vredor, vredxor,
  vredminu, vredmin, vredmaxu, vredmax, and the widening vwredsumu and
  vwredsum. An instruction is a series of one-cycle steps, each LANES 64-bit
  words (LANES in {1, 2, 4}) of SEW elements with an active bit per element
  (i_act, element k at bit k); the first step, marked by i_first, also brings
  the scalar operand vs1[0] in i_init. Inactive elements are bypassed by
  per-node active flags rather than substituting 64-bit identities. o_acc
  holds the reduction of vs1[0] and every active element up to and including
  the step, so the last step's value is the result: SEW bits wide, or 2*SEW
  bits for the widening sums, zero-extended to 64 bits.

  Element positions that can only be active at narrow SEWs use narrow datapaths
  through the tree before extending to 64 bits where they join element 0. Each
  combine node shares one comparator across signed and unsigned min/max.
  With LANES == 1, every step's output appears six pipeline registers after
  input acceptance (five cycles after the input cycle). With LANES == 2 or 4,
  wider SEWs exit early once their active sub-tree completes:
    LANES == 2 (128-bit): SEW64=3, SEW32=4, SEW16=5, SEW8=6 stages.
    LANES == 4 (256-bit): SEW64=4, SEW32=5, SEW16=6, SEW8=6 stages.

  Standalone ordering contract for LANES == 2 or 4: callers must space input
  steps so their exit cycles increase strictly (t_new + S_new > t_prev + S_prev).
  For example, at LANES == 2 an SEW8 step at cycle t exits at t+5, so an SEW64
  step must not enter before t+4 (t+3 would collide at t+5, and earlier entry
  would overtake the older step). Same-SEW steps naturally satisfy strict
  ordering back-to-back, and vec_int_exec enforces this spacing in PRE.
*/
module vec_red_unit #(
    parameter  int unsigned LANES = 1,
    localparam int unsigned Width = 64 * LANES,
    localparam int unsigned ActW  = 8 * LANES
) (
    input  logic                         i_clk,
    input  logic                         i_rst,
    input  logic                         i_valid,
    input  logic                         i_first,
    input  vec_pkg::red_op_e             i_op,
    input  vec_pkg::sew_e                i_sew,
    input  logic             [Width-1:0] i_word,
    input  logic             [ ActW-1:0] i_act,
    input  logic             [     63:0] i_init,
    output logic                         o_valid,
    output logic             [     63:0] o_acc
);

  function automatic logic is_signed(input vec_pkg::red_op_e op);
    is_signed = (op == vec_pkg::VR_MIN) || (op == vec_pkg::VR_MAX) || (op == vec_pkg::VR_WSUM);
  endfunction

  function automatic logic [9:0] combine10(input vec_pkg::red_op_e op, input logic [9:0] x,
                                           input logic [9:0] y);
    logic sgn, want_max, lt, take_y;
    logic [9:0] xc, yc;
    sgn = (op == vec_pkg::VR_MIN) || (op == vec_pkg::VR_MAX);
    want_max = (op == vec_pkg::VR_MAXU) || (op == vec_pkg::VR_MAX);
    xc = {x[9] ^ sgn, x[8:0]};
    yc = {y[9] ^ sgn, y[8:0]};
    lt = xc < yc;
    take_y = want_max ? lt : !lt;
    unique case (op)
      vec_pkg::VR_AND: combine10 = x & y;
      vec_pkg::VR_OR: combine10 = x | y;
      vec_pkg::VR_XOR: combine10 = x ^ y;
      vec_pkg::VR_MINU, vec_pkg::VR_MIN, vec_pkg::VR_MAXU, vec_pkg::VR_MAX:
      combine10 = take_y ? y : x;
      default: combine10 = x + y;
    endcase
  endfunction

  function automatic logic [10:0] combine11(input vec_pkg::red_op_e op, input logic [10:0] x,
                                            input logic [10:0] y);
    logic sgn, want_max, lt, take_y;
    logic [10:0] xc, yc;
    sgn = (op == vec_pkg::VR_MIN) || (op == vec_pkg::VR_MAX);
    want_max = (op == vec_pkg::VR_MAXU) || (op == vec_pkg::VR_MAX);
    xc = {x[10] ^ sgn, x[9:0]};
    yc = {y[10] ^ sgn, y[9:0]};
    lt = xc < yc;
    take_y = want_max ? lt : !lt;
    unique case (op)
      vec_pkg::VR_AND: combine11 = x & y;
      vec_pkg::VR_OR: combine11 = x | y;
      vec_pkg::VR_XOR: combine11 = x ^ y;
      vec_pkg::VR_MINU, vec_pkg::VR_MIN, vec_pkg::VR_MAXU, vec_pkg::VR_MAX:
      combine11 = take_y ? y : x;
      default: combine11 = x + y;
    endcase
  endfunction

  function automatic logic [11:0] combine12(input vec_pkg::red_op_e op, input logic [11:0] x,
                                            input logic [11:0] y);
    logic sgn, want_max, lt, take_y;
    logic [11:0] xc, yc;
    sgn = (op == vec_pkg::VR_MIN) || (op == vec_pkg::VR_MAX);
    want_max = (op == vec_pkg::VR_MAXU) || (op == vec_pkg::VR_MAX);
    xc = {x[11] ^ sgn, x[10:0]};
    yc = {y[11] ^ sgn, y[10:0]};
    lt = xc < yc;
    take_y = want_max ? lt : !lt;
    unique case (op)
      vec_pkg::VR_AND: combine12 = x & y;
      vec_pkg::VR_OR: combine12 = x | y;
      vec_pkg::VR_XOR: combine12 = x ^ y;
      vec_pkg::VR_MINU, vec_pkg::VR_MIN, vec_pkg::VR_MAXU, vec_pkg::VR_MAX:
      combine12 = take_y ? y : x;
      default: combine12 = x + y;
    endcase
  endfunction

  function automatic logic [16:0] combine17(input vec_pkg::red_op_e op, input logic [16:0] x,
                                            input logic [16:0] y);
    logic sgn, want_max, lt, take_y;
    logic [16:0] xc, yc;
    sgn = (op == vec_pkg::VR_MIN) || (op == vec_pkg::VR_MAX);
    want_max = (op == vec_pkg::VR_MAXU) || (op == vec_pkg::VR_MAX);
    xc = {x[16] ^ sgn, x[15:0]};
    yc = {y[16] ^ sgn, y[15:0]};
    lt = xc < yc;
    take_y = want_max ? lt : !lt;
    unique case (op)
      vec_pkg::VR_AND: combine17 = x & y;
      vec_pkg::VR_OR: combine17 = x | y;
      vec_pkg::VR_XOR: combine17 = x ^ y;
      vec_pkg::VR_MINU, vec_pkg::VR_MIN, vec_pkg::VR_MAXU, vec_pkg::VR_MAX:
      combine17 = take_y ? y : x;
      default: combine17 = x + y;
    endcase
  endfunction

  function automatic logic [17:0] combine18(input vec_pkg::red_op_e op, input logic [17:0] x,
                                            input logic [17:0] y);
    logic sgn, want_max, lt, take_y;
    logic [17:0] xc, yc;
    sgn = (op == vec_pkg::VR_MIN) || (op == vec_pkg::VR_MAX);
    want_max = (op == vec_pkg::VR_MAXU) || (op == vec_pkg::VR_MAX);
    xc = {x[17] ^ sgn, x[16:0]};
    yc = {y[17] ^ sgn, y[16:0]};
    lt = xc < yc;
    take_y = want_max ? lt : !lt;
    unique case (op)
      vec_pkg::VR_AND: combine18 = x & y;
      vec_pkg::VR_OR: combine18 = x | y;
      vec_pkg::VR_XOR: combine18 = x ^ y;
      vec_pkg::VR_MINU, vec_pkg::VR_MIN, vec_pkg::VR_MAXU, vec_pkg::VR_MAX:
      combine18 = take_y ? y : x;
      default: combine18 = x + y;
    endcase
  endfunction

  function automatic logic [18:0] combine19(input vec_pkg::red_op_e op, input logic [18:0] x,
                                            input logic [18:0] y);
    logic sgn, want_max, lt, take_y;
    logic [18:0] xc, yc;
    sgn = (op == vec_pkg::VR_MIN) || (op == vec_pkg::VR_MAX);
    want_max = (op == vec_pkg::VR_MAXU) || (op == vec_pkg::VR_MAX);
    xc = {x[18] ^ sgn, x[17:0]};
    yc = {y[18] ^ sgn, y[17:0]};
    lt = xc < yc;
    take_y = want_max ? lt : !lt;
    unique case (op)
      vec_pkg::VR_AND: combine19 = x & y;
      vec_pkg::VR_OR: combine19 = x | y;
      vec_pkg::VR_XOR: combine19 = x ^ y;
      vec_pkg::VR_MINU, vec_pkg::VR_MIN, vec_pkg::VR_MAXU, vec_pkg::VR_MAX:
      combine19 = take_y ? y : x;
      default: combine19 = x + y;
    endcase
  endfunction

  function automatic logic [32:0] combine33(input vec_pkg::red_op_e op, input logic [32:0] x,
                                            input logic [32:0] y);
    logic sgn, want_max, lt, take_y;
    logic [32:0] xc, yc;
    sgn = (op == vec_pkg::VR_MIN) || (op == vec_pkg::VR_MAX);
    want_max = (op == vec_pkg::VR_MAXU) || (op == vec_pkg::VR_MAX);
    xc = {x[32] ^ sgn, x[31:0]};
    yc = {y[32] ^ sgn, y[31:0]};
    lt = xc < yc;
    take_y = want_max ? lt : !lt;
    unique case (op)
      vec_pkg::VR_AND: combine33 = x & y;
      vec_pkg::VR_OR: combine33 = x | y;
      vec_pkg::VR_XOR: combine33 = x ^ y;
      vec_pkg::VR_MINU, vec_pkg::VR_MIN, vec_pkg::VR_MAXU, vec_pkg::VR_MAX:
      combine33 = take_y ? y : x;
      default: combine33 = x + y;
    endcase
  endfunction

  function automatic logic [33:0] combine34(input vec_pkg::red_op_e op, input logic [33:0] x,
                                            input logic [33:0] y);
    logic sgn, want_max, lt, take_y;
    logic [33:0] xc, yc;
    sgn = (op == vec_pkg::VR_MIN) || (op == vec_pkg::VR_MAX);
    want_max = (op == vec_pkg::VR_MAXU) || (op == vec_pkg::VR_MAX);
    xc = {x[33] ^ sgn, x[32:0]};
    yc = {y[33] ^ sgn, y[32:0]};
    lt = xc < yc;
    take_y = want_max ? lt : !lt;
    unique case (op)
      vec_pkg::VR_AND: combine34 = x & y;
      vec_pkg::VR_OR: combine34 = x | y;
      vec_pkg::VR_XOR: combine34 = x ^ y;
      vec_pkg::VR_MINU, vec_pkg::VR_MIN, vec_pkg::VR_MAXU, vec_pkg::VR_MAX:
      combine34 = take_y ? y : x;
      default: combine34 = x + y;
    endcase
  endfunction

  function automatic logic [63:0] combine64(input vec_pkg::red_op_e op, input logic [63:0] x,
                                            input logic [63:0] y);
    logic sgn, want_max, lt, take_y;
    logic [63:0] xc, yc;
    sgn = (op == vec_pkg::VR_MIN) || (op == vec_pkg::VR_MAX);
    want_max = (op == vec_pkg::VR_MAXU) || (op == vec_pkg::VR_MAX);
    xc = {x[63] ^ sgn, x[62:0]};
    yc = {y[63] ^ sgn, y[62:0]};
    lt = xc < yc;
    take_y = want_max ? lt : !lt;
    unique case (op)
      vec_pkg::VR_AND: combine64 = x & y;
      vec_pkg::VR_OR: combine64 = x | y;
      vec_pkg::VR_XOR: combine64 = x ^ y;
      vec_pkg::VR_MINU, vec_pkg::VR_MIN, vec_pkg::VR_MAXU, vec_pkg::VR_MAX:
      combine64 = take_y ? y : x;
      default: combine64 = x + y;
    endcase
  endfunction

  // Extend element 0 of a word at width sew to 64 bits.
  function automatic logic [63:0] elem0_ext(input logic [63:0] word, input vec_pkg::sew_e sew,
                                            input logic sgn);
    unique case (sew)
      vec_pkg::SEW8:  elem0_ext = sgn ? 64'($signed(word[7:0])) : 64'(word[7:0]);
      vec_pkg::SEW16: elem0_ext = sgn ? 64'($signed(word[15:0])) : 64'(word[15:0]);
      vec_pkg::SEW32: elem0_ext = sgn ? 64'($signed(word[31:0])) : 64'(word[31:0]);
      default:        elem0_ext = word;
    endcase
  endfunction

  function automatic logic [63:0] extend_init(input logic [63:0] init_word,
                                              input vec_pkg::red_op_e op, input vec_pkg::sew_e sew);
    vec_pkg::sew_e w;
    w = sew;
    if (op == vec_pkg::VR_WSUMU || op == vec_pkg::VR_WSUM)
      w = (sew == vec_pkg::SEW64) ? vec_pkg::SEW64 : vec_pkg::sew_e'(sew + 2'd1);
    extend_init = elem0_ext(init_word, w, is_signed(op));
  endfunction

  function automatic logic [63:0] cut_acc(input logic [63:0] acc, input vec_pkg::red_op_e op,
                                          input vec_pkg::sew_e sew);
    vec_pkg::sew_e w;
    w = sew;
    if (op == vec_pkg::VR_WSUMU || op == vec_pkg::VR_WSUM)
      w = (sew == vec_pkg::SEW64) ? vec_pkg::SEW64 : vec_pkg::sew_e'(sew + 2'd1);
    unique case (w)
      vec_pkg::SEW8:  cut_acc = 64'(acc[7:0]);
      vec_pkg::SEW16: cut_acc = 64'(acc[15:0]);
      vec_pkg::SEW32: cut_acc = 64'(acc[31:0]);
      default:        cut_acc = acc;
    endcase
  endfunction

  // Separate generate conditions keep the register paths identical across
  // readers that assign different scopes to a directly nested else-if.
  if (LANES == 1) begin : gen_l1
    // Stage 0: input registers.
    logic s0_valid, s0_first;
    vec_pkg::red_op_e s0_op;
    vec_pkg::sew_e s0_sew;
    logic [63:0] s0_word, s0_init;
    logic [7:0] s0_act;
    always_ff @(posedge i_clk) begin
      if (i_rst) s0_valid <= 1'b0;
      else s0_valid <= i_valid;
      s0_first <= i_first;
      s0_op    <= i_op;
      s0_sew   <= i_sew;
      s0_word  <= i_word;
      s0_init  <= i_init;
      s0_act   <= i_act;
    end

    // Per-position element extraction and active flags.
    logic [ 7:0] e_act_d;
    logic [63:0] e0_d;
    logic [31:0] e1_d;
    logic [15:0] e2_d, e3_d;
    logic [7:0] e4_d, e5_d, e6_d, e7_d;
    logic [63:0] init_ext;
    always_comb begin
      logic sgn;
      logic [3:0] nelem;
      sgn = is_signed(s0_op);
      unique case (s0_sew)
        vec_pkg::SEW8:  nelem = 4'd8;
        vec_pkg::SEW16: nelem = 4'd4;
        vec_pkg::SEW32: nelem = 4'd2;
        default:        nelem = 4'd1;
      endcase
      for (int k = 0; k < 8; k++) e_act_d[k] = (k < int'(nelem)) && s0_act[k];

      e0_d = elem0_ext(s0_word, s0_sew, sgn);
      unique case (s0_sew)
        vec_pkg::SEW8:  e1_d = sgn ? 32'($signed(s0_word[15:8])) : 32'(s0_word[15:8]);
        vec_pkg::SEW16: e1_d = sgn ? 32'($signed(s0_word[31:16])) : 32'(s0_word[31:16]);
        default:        e1_d = s0_word[63:32];
      endcase
      if (s0_sew == vec_pkg::SEW8) begin
        e2_d = sgn ? 16'($signed(s0_word[23:16])) : 16'(s0_word[23:16]);
        e3_d = sgn ? 16'($signed(s0_word[31:24])) : 16'(s0_word[31:24]);
      end else begin
        e2_d = s0_word[47:32];
        e3_d = s0_word[63:48];
      end
      e4_d = s0_word[39:32];
      e5_d = s0_word[47:40];
      e6_d = s0_word[55:48];
      e7_d = s0_word[63:56];

      init_ext = extend_init(s0_init, s0_op, s0_sew);
    end

    logic se_valid, se_first;
    vec_pkg::red_op_e se_op;
    vec_pkg::sew_e se_sew;
    logic [7:0] se_act;
    logic [63:0] se_e0, se_init;
    logic [31:0] se_e1;
    logic [15:0] se_e2, se_e3;
    logic [7:0] se_e4, se_e5, se_e6, se_e7;
    always_ff @(posedge i_clk) begin
      if (i_rst) se_valid <= 1'b0;
      else se_valid <= s0_valid;
      se_first <= s0_first;
      se_op    <= s0_op;
      se_sew   <= s0_sew;
      se_act   <= e_act_d;
      se_e0    <= e0_d;
      se_e1    <= e1_d;
      se_e2    <= e2_d;
      se_e3    <= e3_d;
      se_e4    <= e4_d;
      se_e5    <= e5_d;
      se_e6    <= e6_d;
      se_e7    <= e7_d;
      se_init  <= init_ext;
    end

    // Tree level 1.
    logic se_sgn;
    logic [63:0] se_e1_64, s1_l0_d;
    logic [16:0] se_e2_17, se_e3_17, s1_l1_d;
    logic [9:0] se_e4_10, se_e5_10, se_e6_10, se_e7_10, s1_l2_d, s1_l3_d;
    assign se_sgn = is_signed(se_op);
    assign se_e1_64 = se_sgn ? 64'($signed(se_e1)) : 64'(se_e1);
    assign se_e2_17 = se_sgn ? 17'($signed(se_e2)) : 17'(se_e2);
    assign se_e3_17 = se_sgn ? 17'($signed(se_e3)) : 17'(se_e3);
    assign se_e4_10 = se_sgn ? 10'($signed(se_e4)) : 10'(se_e4);
    assign se_e5_10 = se_sgn ? 10'($signed(se_e5)) : 10'(se_e5);
    assign se_e6_10 = se_sgn ? 10'($signed(se_e6)) : 10'(se_e6);
    assign se_e7_10 = se_sgn ? 10'($signed(se_e7)) : 10'(se_e7);
    assign s1_l0_d = !se_act[0] ? se_e1_64 : (!se_act[1] ? se_e0 : combine64(
        se_op, se_e0, se_e1_64
    ));
    assign s1_l1_d = !se_act[2] ? se_e3_17 : (!se_act[3] ? se_e2_17 : combine17(
        se_op, se_e2_17, se_e3_17
    ));
    assign s1_l2_d = !se_act[4] ? se_e5_10 : (!se_act[5] ? se_e4_10 : combine10(
        se_op, se_e4_10, se_e5_10
    ));
    assign s1_l3_d = !se_act[6] ? se_e7_10 : (!se_act[7] ? se_e6_10 : combine10(
        se_op, se_e6_10, se_e7_10
    ));

    logic s1_valid, s1_first;
    vec_pkg::red_op_e s1_op;
    vec_pkg::sew_e s1_sew;
    logic [3:0] s1_act;
    logic [63:0] s1_l0, s1_init;
    logic [16:0] s1_l1;
    logic [9:0] s1_l2, s1_l3;
    always_ff @(posedge i_clk) begin
      if (i_rst) s1_valid <= 1'b0;
      else s1_valid <= se_valid;
      s1_first  <= se_first;
      s1_op     <= se_op;
      s1_sew    <= se_sew;
      s1_act[0] <= se_act[0] || se_act[1];
      s1_act[1] <= se_act[2] || se_act[3];
      s1_act[2] <= se_act[4] || se_act[5];
      s1_act[3] <= se_act[6] || se_act[7];
      s1_l0     <= s1_l0_d;
      s1_l1     <= s1_l1_d;
      s1_l2     <= s1_l2_d;
      s1_l3     <= s1_l3_d;
      s1_init   <= se_init;
    end

    // Tree level 2.
    logic s1_sgn;
    logic [63:0] s1_l1_64, s2_l0_d;
    logic [10:0] s1_l2_11, s1_l3_11, s2_l1_d;
    assign s1_sgn = is_signed(s1_op);
    assign s1_l1_64 = s1_sgn ? 64'($signed(s1_l1)) : 64'(s1_l1);
    assign s1_l2_11 = s1_sgn ? 11'($signed(s1_l2)) : 11'(s1_l2);
    assign s1_l3_11 = s1_sgn ? 11'($signed(s1_l3)) : 11'(s1_l3);
    assign s2_l0_d = !s1_act[0] ? s1_l1_64 : (!s1_act[1] ? s1_l0 : combine64(
        s1_op, s1_l0, s1_l1_64
    ));
    assign s2_l1_d = !s1_act[2] ? s1_l3_11 : (!s1_act[3] ? s1_l2_11 : combine11(
        s1_op, s1_l2_11, s1_l3_11
    ));

    logic s2_valid, s2_first;
    vec_pkg::red_op_e s2_op;
    vec_pkg::sew_e s2_sew;
    logic [1:0] s2_act;
    logic [63:0] s2_l0, s2_init;
    logic [10:0] s2_l1;
    always_ff @(posedge i_clk) begin
      if (i_rst) s2_valid <= 1'b0;
      else s2_valid <= s1_valid;
      s2_first  <= s1_first;
      s2_op     <= s1_op;
      s2_sew    <= s1_sew;
      s2_act[0] <= s1_act[0] || s1_act[1];
      s2_act[1] <= s1_act[2] || s1_act[3];
      s2_l0     <= s2_l0_d;
      s2_l1     <= s2_l1_d;
      s2_init   <= s1_init;
    end

    // Tree level 3.
    logic s2_sgn;
    logic [63:0] s2_l1_64, s3_word_d;
    assign s2_sgn = is_signed(s2_op);
    assign s2_l1_64 = s2_sgn ? 64'($signed(s2_l1)) : 64'(s2_l1);
    assign s3_word_d = !s2_act[0] ? s2_l1_64 : (!s2_act[1] ? s2_l0 : combine64(
        s2_op, s2_l0, s2_l1_64
    ));

    logic s3_valid, s3_first, s3_act;
    vec_pkg::red_op_e s3_op;
    vec_pkg::sew_e s3_sew;
    logic [63:0] s3_word, s3_init;
    always_ff @(posedge i_clk) begin
      if (i_rst) s3_valid <= 1'b0;
      else s3_valid <= s2_valid;
      s3_first <= s2_first;
      s3_op    <= s2_op;
      s3_sew   <= s2_sew;
      s3_act   <= s2_act[0] || s2_act[1];
      s3_word  <= s3_word_d;
      s3_init  <= s2_init;
    end

    // The running value: the scalar operand on an instruction's first step.
    logic [63:0] acc_q, acc_in, acc_next, acc_cut;
    assign acc_in   = s3_first ? s3_init : acc_q;
    assign acc_next = s3_act ? combine64(s3_op, acc_in, s3_word) : acc_in;
    assign acc_cut  = cut_acc(acc_next, s3_op, s3_sew);
    always_ff @(posedge i_clk) begin
      if (i_rst) o_valid <= 1'b0;
      else o_valid <= s3_valid;
      if (s3_valid) acc_q <= acc_next;
      o_acc <= acc_cut;
    end
  end

  if (LANES == 2) begin : gen_l2
    // 128-bit reduction tree (up to 16 elements). Stage 0 extracts directly
    // from the already-registered VRF read word.
    logic [15:0] e_act_d;
    logic [63:0] e0_d, e1_d, init_ext;
    logic [31:0] e2_d, e3_d;
    logic [15:0] e4_d, e5_d, e6_d, e7_d;
    logic [7:0] e8_d, e9_d, e10_d, e11_d, e12_d, e13_d, e14_d, e15_d;
    always_comb begin
      logic sgn;
      sgn = is_signed(i_op);
      unique case (i_sew)
        vec_pkg::SEW8:  e_act_d = i_act;
        vec_pkg::SEW16: e_act_d = {8'd0, i_act[7:0]};
        vec_pkg::SEW32: e_act_d = {12'd0, i_act[3:0]};
        default:        e_act_d = {14'd0, i_act[1:0]};
      endcase

      e0_d = elem0_ext(i_word[63:0], i_sew, sgn);
      unique case (i_sew)
        vec_pkg::SEW8:  e1_d = sgn ? 64'($signed(i_word[15:8])) : 64'(i_word[15:8]);
        vec_pkg::SEW16: e1_d = sgn ? 64'($signed(i_word[31:16])) : 64'(i_word[31:16]);
        vec_pkg::SEW32: e1_d = sgn ? 64'($signed(i_word[63:32])) : 64'(i_word[63:32]);
        default:        e1_d = i_word[127:64];
      endcase
      unique case (i_sew)
        vec_pkg::SEW8: begin
          e2_d = sgn ? 32'($signed(i_word[23:16])) : 32'(i_word[23:16]);
          e3_d = sgn ? 32'($signed(i_word[31:24])) : 32'(i_word[31:24]);
        end
        vec_pkg::SEW16: begin
          e2_d = sgn ? 32'($signed(i_word[47:32])) : 32'(i_word[47:32]);
          e3_d = sgn ? 32'($signed(i_word[63:48])) : 32'(i_word[63:48]);
        end
        default: begin
          e2_d = i_word[95:64];
          e3_d = i_word[127:96];
        end
      endcase
      if (i_sew == vec_pkg::SEW8) begin
        e4_d = sgn ? 16'($signed(i_word[39:32])) : 16'(i_word[39:32]);
        e5_d = sgn ? 16'($signed(i_word[47:40])) : 16'(i_word[47:40]);
        e6_d = sgn ? 16'($signed(i_word[55:48])) : 16'(i_word[55:48]);
        e7_d = sgn ? 16'($signed(i_word[63:56])) : 16'(i_word[63:56]);
      end else begin
        e4_d = i_word[79:64];
        e5_d = i_word[95:80];
        e6_d = i_word[111:96];
        e7_d = i_word[127:112];
      end
      e8_d = i_word[71:64];
      e9_d = i_word[79:72];
      e10_d = i_word[87:80];
      e11_d = i_word[95:88];
      e12_d = i_word[103:96];
      e13_d = i_word[111:104];
      e14_d = i_word[119:112];
      e15_d = i_word[127:120];
      init_ext = extend_init(i_init, i_op, i_sew);
    end

    logic se_valid, se_first;
    vec_pkg::red_op_e se_op;
    vec_pkg::sew_e se_sew;
    logic [15:0] se_act;
    logic [63:0] se_e0, se_e1, se_init;
    logic [31:0] se_e2, se_e3;
    logic [15:0] se_e4, se_e5, se_e6, se_e7;
    logic [7:0] se_e8, se_e9, se_e10, se_e11, se_e12, se_e13, se_e14, se_e15;
    always_ff @(posedge i_clk) begin
      if (i_rst) se_valid <= 1'b0;
      else se_valid <= i_valid;
      se_first <= i_first;
      se_op    <= i_op;
      se_sew   <= i_sew;
      se_act   <= e_act_d;
      se_e0    <= e0_d;
      se_e1    <= e1_d;
      se_e2    <= e2_d;
      se_e3    <= e3_d;
      se_e4    <= e4_d;
      se_e5    <= e5_d;
      se_e6    <= e6_d;
      se_e7    <= e7_d;
      se_e8    <= e8_d;
      se_e9    <= e9_d;
      se_e10   <= e10_d;
      se_e11   <= e11_d;
      se_e12   <= e12_d;
      se_e13   <= e13_d;
      se_e14   <= e14_d;
      se_e15   <= e15_d;
      se_init  <= init_ext;
    end

    // Tree level 1 (16 -> 8). SEW64 completes here.
    logic se_sgn;
    logic [63:0] s1_l0_d;
    logic [32:0] se_e2_33, se_e3_33, s1_l1_d;
    logic [16:0] se_e4_17, se_e5_17, se_e6_17, se_e7_17, s1_l2_d, s1_l3_d;
    logic [9:0] se_e8_10, se_e9_10, se_e10_10, se_e11_10;
    logic [9:0] se_e12_10, se_e13_10, se_e14_10, se_e15_10;
    logic [9:0] s1_l4_d, s1_l5_d, s1_l6_d, s1_l7_d;
    assign se_sgn = is_signed(se_op);
    assign se_e2_33 = se_sgn ? 33'($signed(se_e2)) : 33'(se_e2);
    assign se_e3_33 = se_sgn ? 33'($signed(se_e3)) : 33'(se_e3);
    assign se_e4_17 = se_sgn ? 17'($signed(se_e4)) : 17'(se_e4);
    assign se_e5_17 = se_sgn ? 17'($signed(se_e5)) : 17'(se_e5);
    assign se_e6_17 = se_sgn ? 17'($signed(se_e6)) : 17'(se_e6);
    assign se_e7_17 = se_sgn ? 17'($signed(se_e7)) : 17'(se_e7);
    assign se_e8_10 = se_sgn ? 10'($signed(se_e8)) : 10'(se_e8);
    assign se_e9_10 = se_sgn ? 10'($signed(se_e9)) : 10'(se_e9);
    assign se_e10_10 = se_sgn ? 10'($signed(se_e10)) : 10'(se_e10);
    assign se_e11_10 = se_sgn ? 10'($signed(se_e11)) : 10'(se_e11);
    assign se_e12_10 = se_sgn ? 10'($signed(se_e12)) : 10'(se_e12);
    assign se_e13_10 = se_sgn ? 10'($signed(se_e13)) : 10'(se_e13);
    assign se_e14_10 = se_sgn ? 10'($signed(se_e14)) : 10'(se_e14);
    assign se_e15_10 = se_sgn ? 10'($signed(se_e15)) : 10'(se_e15);
    assign s1_l0_d = !se_act[0] ? se_e1 : (!se_act[1] ? se_e0 : combine64(se_op, se_e0, se_e1));
    assign s1_l1_d = !se_act[2] ? se_e3_33 : (!se_act[3] ? se_e2_33 : combine33(
        se_op, se_e2_33, se_e3_33
    ));
    assign s1_l2_d = !se_act[4] ? se_e5_17 : (!se_act[5] ? se_e4_17 : combine17(
        se_op, se_e4_17, se_e5_17
    ));
    assign s1_l3_d = !se_act[6] ? se_e7_17 : (!se_act[7] ? se_e6_17 : combine17(
        se_op, se_e6_17, se_e7_17
    ));
    assign s1_l4_d = !se_act[8] ? se_e9_10 : (!se_act[9] ? se_e8_10 : combine10(
        se_op, se_e8_10, se_e9_10
    ));
    assign s1_l5_d = !se_act[10] ? se_e11_10 : (!se_act[11] ? se_e10_10 : combine10(
        se_op, se_e10_10, se_e11_10
    ));
    assign s1_l6_d = !se_act[12] ? se_e13_10 : (!se_act[13] ? se_e12_10 : combine10(
        se_op, se_e12_10, se_e13_10
    ));
    assign s1_l7_d = !se_act[14] ? se_e15_10 : (!se_act[15] ? se_e14_10 : combine10(
        se_op, se_e14_10, se_e15_10
    ));

    logic s1_valid, s1_first;
    vec_pkg::red_op_e s1_op;
    vec_pkg::sew_e s1_sew;
    logic [7:0] s1_act;
    logic [63:0] s1_l0, s1_init;
    logic [32:0] s1_l1;
    logic [16:0] s1_l2, s1_l3;
    logic [9:0] s1_l4, s1_l5, s1_l6, s1_l7;
    always_ff @(posedge i_clk) begin
      if (i_rst) s1_valid <= 1'b0;
      else s1_valid <= se_valid;
      s1_first <= se_first;
      s1_op    <= se_op;
      s1_sew   <= se_sew;
      for (int k = 0; k < 8; k++) s1_act[k] <= se_act[2*k] || se_act[2*k+1];
      s1_l0   <= s1_l0_d;
      s1_l1   <= s1_l1_d;
      s1_l2   <= s1_l2_d;
      s1_l3   <= s1_l3_d;
      s1_l4   <= s1_l4_d;
      s1_l5   <= s1_l5_d;
      s1_l6   <= s1_l6_d;
      s1_l7   <= s1_l7_d;
      s1_init <= se_init;
    end

    // Tree level 2 (8 -> 4). SEW32 completes here.
    logic s1_sgn;
    logic [63:0] s1_l1_64, s2_l0_d;
    logic [17:0] s1_l2_18, s1_l3_18, s2_l1_d;
    logic [10:0] s1_l4_11, s1_l5_11, s1_l6_11, s1_l7_11, s2_l2_d, s2_l3_d;
    assign s1_sgn = is_signed(s1_op);
    assign s1_l1_64 = s1_sgn ? 64'($signed(s1_l1)) : 64'(s1_l1);
    assign s1_l2_18 = s1_sgn ? 18'($signed(s1_l2)) : 18'(s1_l2);
    assign s1_l3_18 = s1_sgn ? 18'($signed(s1_l3)) : 18'(s1_l3);
    assign s1_l4_11 = s1_sgn ? 11'($signed(s1_l4)) : 11'(s1_l4);
    assign s1_l5_11 = s1_sgn ? 11'($signed(s1_l5)) : 11'(s1_l5);
    assign s1_l6_11 = s1_sgn ? 11'($signed(s1_l6)) : 11'(s1_l6);
    assign s1_l7_11 = s1_sgn ? 11'($signed(s1_l7)) : 11'(s1_l7);
    assign s2_l0_d = !s1_act[0] ? s1_l1_64 : (!s1_act[1] ? s1_l0 : combine64(
        s1_op, s1_l0, s1_l1_64
    ));
    assign s2_l1_d = !s1_act[2] ? s1_l3_18 : (!s1_act[3] ? s1_l2_18 : combine18(
        s1_op, s1_l2_18, s1_l3_18
    ));
    assign s2_l2_d = !s1_act[4] ? s1_l5_11 : (!s1_act[5] ? s1_l4_11 : combine11(
        s1_op, s1_l4_11, s1_l5_11
    ));
    assign s2_l3_d = !s1_act[6] ? s1_l7_11 : (!s1_act[7] ? s1_l6_11 : combine11(
        s1_op, s1_l6_11, s1_l7_11
    ));

    logic s2_valid, s2_first;
    vec_pkg::red_op_e s2_op;
    vec_pkg::sew_e s2_sew;
    logic [3:0] s2_act;
    logic [63:0] s2_l0, s2_init;
    logic [17:0] s2_l1;
    logic [10:0] s2_l2, s2_l3;
    always_ff @(posedge i_clk) begin
      if (i_rst) s2_valid <= 1'b0;
      else s2_valid <= s1_valid && (s1_sew != vec_pkg::SEW64);
      s2_first <= s1_first;
      s2_op    <= s1_op;
      s2_sew   <= s1_sew;
      for (int k = 0; k < 4; k++) s2_act[k] <= s1_act[2*k] || s1_act[2*k+1];
      s2_l0   <= s2_l0_d;
      s2_l1   <= s2_l1_d;
      s2_l2   <= s2_l2_d;
      s2_l3   <= s2_l3_d;
      s2_init <= s1_init;
    end

    // Tree level 3 (4 -> 2). SEW16 completes here.
    logic s2_sgn;
    logic [63:0] s2_l1_64, s3_l0_d;
    logic [11:0] s2_l2_12, s2_l3_12, s3_l1_d;
    assign s2_sgn = is_signed(s2_op);
    assign s2_l1_64 = s2_sgn ? 64'($signed(s2_l1)) : 64'(s2_l1);
    assign s2_l2_12 = s2_sgn ? 12'($signed(s2_l2)) : 12'(s2_l2);
    assign s2_l3_12 = s2_sgn ? 12'($signed(s2_l3)) : 12'(s2_l3);
    assign s3_l0_d = !s2_act[0] ? s2_l1_64 : (!s2_act[1] ? s2_l0 : combine64(
        s2_op, s2_l0, s2_l1_64
    ));
    assign s3_l1_d = !s2_act[2] ? s2_l3_12 : (!s2_act[3] ? s2_l2_12 : combine12(
        s2_op, s2_l2_12, s2_l3_12
    ));

    logic s3_valid, s3_first;
    vec_pkg::red_op_e s3_op;
    vec_pkg::sew_e s3_sew;
    logic [1:0] s3_act;
    logic [63:0] s3_l0, s3_init;
    logic [11:0] s3_l1;
    always_ff @(posedge i_clk) begin
      if (i_rst) s3_valid <= 1'b0;
      else s3_valid <= s2_valid && (s2_sew != vec_pkg::SEW32);
      s3_first  <= s2_first;
      s3_op     <= s2_op;
      s3_sew    <= s2_sew;
      s3_act[0] <= s2_act[0] || s2_act[1];
      s3_act[1] <= s2_act[2] || s2_act[3];
      s3_l0     <= s3_l0_d;
      s3_l1     <= s3_l1_d;
      s3_init   <= s2_init;
    end

    // Tree level 4 (2 -> 1). SEW8 completes here.
    logic s3_sgn;
    logic [63:0] s3_l1_64, s4_word_d;
    assign s3_sgn = is_signed(s3_op);
    assign s3_l1_64 = s3_sgn ? 64'($signed(s3_l1)) : 64'(s3_l1);
    assign s4_word_d = !s3_act[0] ? s3_l1_64 : (!s3_act[1] ? s3_l0 : combine64(
        s3_op, s3_l0, s3_l1_64
    ));

    logic s4_valid, s4_first, s4_act;
    vec_pkg::red_op_e s4_op;
    vec_pkg::sew_e s4_sew;
    logic [63:0] s4_word, s4_init;
    always_ff @(posedge i_clk) begin
      if (i_rst) s4_valid <= 1'b0;
      else s4_valid <= s3_valid && (s3_sew == vec_pkg::SEW8);
      s4_first <= s3_first;
      s4_op    <= s3_op;
      s4_sew   <= s3_sew;
      s4_act   <= s3_act[0] || s3_act[1];
      s4_word  <= s4_word_d;
      s4_init  <= s3_init;
    end

    // Early-exit merge into the running accumulator.
    logic tap_s1, tap_s2, tap_s3, tap_s4;
    logic fin_valid, fin_first, fin_act;
    vec_pkg::red_op_e fin_op;
    vec_pkg::sew_e fin_sew;
    logic [63:0] fin_word, fin_init;
    assign tap_s1 = s1_valid && (s1_sew == vec_pkg::SEW64);
    assign tap_s2 = s2_valid && (s2_sew == vec_pkg::SEW32);
    assign tap_s3 = s3_valid && (s3_sew == vec_pkg::SEW16);
    assign tap_s4 = s4_valid;
    always_comb begin
      fin_valid = tap_s1 || tap_s2 || tap_s3 || tap_s4;
      if (tap_s1) begin
        fin_first = s1_first;
        fin_op    = s1_op;
        fin_sew   = s1_sew;
        fin_act   = s1_act[0];
        fin_word  = s1_l0;
        fin_init  = s1_init;
      end else if (tap_s2) begin
        fin_first = s2_first;
        fin_op    = s2_op;
        fin_sew   = s2_sew;
        fin_act   = s2_act[0];
        fin_word  = s2_l0;
        fin_init  = s2_init;
      end else if (tap_s3) begin
        fin_first = s3_first;
        fin_op    = s3_op;
        fin_sew   = s3_sew;
        fin_act   = s3_act[0];
        fin_word  = s3_l0;
        fin_init  = s3_init;
      end else begin
        fin_first = s4_first;
        fin_op    = s4_op;
        fin_sew   = s4_sew;
        fin_act   = s4_act;
        fin_word  = s4_word;
        fin_init  = s4_init;
      end
    end

    logic [63:0] acc_q, acc_in, acc_next, acc_cut;
    assign acc_in   = fin_first ? fin_init : acc_q;
    assign acc_next = fin_act ? combine64(fin_op, acc_in, fin_word) : acc_in;
    assign acc_cut  = cut_acc(acc_next, fin_op, fin_sew);
    always_ff @(posedge i_clk) begin
      if (i_rst) o_valid <= 1'b0;
      else o_valid <= fin_valid;
      if (fin_valid) acc_q <= acc_next;
      o_acc <= acc_cut;
    end

`ifndef SYNTHESIS
`ifndef FORMAL
    logic ru_reset_seen_q = 1'b0;
    always @(posedge i_clk) begin
      if (i_rst) ru_reset_seen_q <= 1'b1;
      if (ru_reset_seen_q && !i_rst) begin
        assert ($onehot0({tap_s1, tap_s2, tap_s3, tap_s4}))
        else $error("vec_red_unit(LANES=2): overlapping SEW exit taps");
      end
    end
`endif
`endif
  end

  if (LANES != 1 && LANES != 2) begin : gen_l4
    // 256-bit reduction tree (up to 32 elements).
    // Stage 0 extracts SEW16/32/64 directly from the registered input word and
    // pairs adjacent fixed SEW8 bytes through 10-bit combine nodes so SEW8 and
    // SEW16 share the 16 -> 8 -> 4 -> 2 -> 1 tree in six total stages.
    logic [15:0] e_act_d;
    logic [63:0] e0_d, e1_d, e2_d, e3_d, init_ext;
    logic [31:0] e4_d, e5_d, e6_d, e7_d;
    logic [15:0] e8_d, e9_d, e10_d, e11_d, e12_d, e13_d, e14_d, e15_d;
    always_comb begin
      logic sgn;
      logic [15:0] se8_act;
      logic [9:0] se8_val[16];
      sgn = is_signed(i_op);
      for (int k = 0; k < 16; k++) begin
        logic [9:0] b0, b1;
        b0 = sgn ? 10'($signed(i_word[16*k+:8])) : 10'(i_word[16*k+:8]);
        b1 = sgn ? 10'($signed(i_word[16*k+8+:8])) : 10'(i_word[16*k+8+:8]);
        se8_act[k] = i_act[2*k] || i_act[2*k+1];
        se8_val[k] = !i_act[2*k] ? b1 : (!i_act[2*k+1] ? b0 : combine10(i_op, b0, b1));
      end

      unique case (i_sew)
        vec_pkg::SEW8:  e_act_d = se8_act;
        vec_pkg::SEW16: e_act_d = i_act[15:0];
        vec_pkg::SEW32: e_act_d = {8'd0, i_act[7:0]};
        default:        e_act_d = {12'd0, i_act[3:0]};
      endcase

      unique case (i_sew)
        vec_pkg::SEW8: begin
          e0_d = sgn ? 64'($signed(se8_val[0])) : 64'(se8_val[0]);
          e1_d = sgn ? 64'($signed(se8_val[1])) : 64'(se8_val[1]);
          e2_d = sgn ? 64'($signed(se8_val[2])) : 64'(se8_val[2]);
          e3_d = sgn ? 64'($signed(se8_val[3])) : 64'(se8_val[3]);
        end
        vec_pkg::SEW16: begin
          e0_d = sgn ? 64'($signed(i_word[15:0])) : 64'(i_word[15:0]);
          e1_d = sgn ? 64'($signed(i_word[31:16])) : 64'(i_word[31:16]);
          e2_d = sgn ? 64'($signed(i_word[47:32])) : 64'(i_word[47:32]);
          e3_d = sgn ? 64'($signed(i_word[63:48])) : 64'(i_word[63:48]);
        end
        vec_pkg::SEW32: begin
          e0_d = sgn ? 64'($signed(i_word[31:0])) : 64'(i_word[31:0]);
          e1_d = sgn ? 64'($signed(i_word[63:32])) : 64'(i_word[63:32]);
          e2_d = sgn ? 64'($signed(i_word[95:64])) : 64'(i_word[95:64]);
          e3_d = sgn ? 64'($signed(i_word[127:96])) : 64'(i_word[127:96]);
        end
        default: begin
          e0_d = i_word[63:0];
          e1_d = i_word[127:64];
          e2_d = i_word[191:128];
          e3_d = i_word[255:192];
        end
      endcase

      unique case (i_sew)
        vec_pkg::SEW8: begin
          e4_d = sgn ? 32'($signed(se8_val[4])) : 32'(se8_val[4]);
          e5_d = sgn ? 32'($signed(se8_val[5])) : 32'(se8_val[5]);
          e6_d = sgn ? 32'($signed(se8_val[6])) : 32'(se8_val[6]);
          e7_d = sgn ? 32'($signed(se8_val[7])) : 32'(se8_val[7]);
        end
        vec_pkg::SEW16: begin
          e4_d = sgn ? 32'($signed(i_word[79:64])) : 32'(i_word[79:64]);
          e5_d = sgn ? 32'($signed(i_word[95:80])) : 32'(i_word[95:80]);
          e6_d = sgn ? 32'($signed(i_word[111:96])) : 32'(i_word[111:96]);
          e7_d = sgn ? 32'($signed(i_word[127:112])) : 32'(i_word[127:112]);
        end
        default: begin
          e4_d = i_word[159:128];
          e5_d = i_word[191:160];
          e6_d = i_word[223:192];
          e7_d = i_word[255:224];
        end
      endcase

      if (i_sew == vec_pkg::SEW8) begin
        e8_d  = sgn ? 16'($signed(se8_val[8])) : 16'(se8_val[8]);
        e9_d  = sgn ? 16'($signed(se8_val[9])) : 16'(se8_val[9]);
        e10_d = sgn ? 16'($signed(se8_val[10])) : 16'(se8_val[10]);
        e11_d = sgn ? 16'($signed(se8_val[11])) : 16'(se8_val[11]);
        e12_d = sgn ? 16'($signed(se8_val[12])) : 16'(se8_val[12]);
        e13_d = sgn ? 16'($signed(se8_val[13])) : 16'(se8_val[13]);
        e14_d = sgn ? 16'($signed(se8_val[14])) : 16'(se8_val[14]);
        e15_d = sgn ? 16'($signed(se8_val[15])) : 16'(se8_val[15]);
      end else begin
        e8_d  = i_word[143:128];
        e9_d  = i_word[159:144];
        e10_d = i_word[175:160];
        e11_d = i_word[191:176];
        e12_d = i_word[207:192];
        e13_d = i_word[223:208];
        e14_d = i_word[239:224];
        e15_d = i_word[255:240];
      end
      init_ext = extend_init(i_init, i_op, i_sew);
    end

    logic se_valid, se_first;
    vec_pkg::red_op_e se_op;
    vec_pkg::sew_e se_sew;
    logic [15:0] se_act;
    logic [63:0] se_e0, se_e1, se_e2, se_e3, se_init;
    logic [31:0] se_e4, se_e5, se_e6, se_e7;
    logic [15:0] se_e8, se_e9, se_e10, se_e11, se_e12, se_e13, se_e14, se_e15;
    always_ff @(posedge i_clk) begin
      if (i_rst) se_valid <= 1'b0;
      else se_valid <= i_valid;
      se_first <= i_first;
      se_op    <= i_op;
      se_sew   <= i_sew;
      se_act   <= e_act_d;
      se_e0    <= e0_d;
      se_e1    <= e1_d;
      se_e2    <= e2_d;
      se_e3    <= e3_d;
      se_e4    <= e4_d;
      se_e5    <= e5_d;
      se_e6    <= e6_d;
      se_e7    <= e7_d;
      se_e8    <= e8_d;
      se_e9    <= e9_d;
      se_e10   <= e10_d;
      se_e11   <= e11_d;
      se_e12   <= e12_d;
      se_e13   <= e13_d;
      se_e14   <= e14_d;
      se_e15   <= e15_d;
      se_init  <= init_ext;
    end

    // Tree level 1 (16 -> 8).
    logic se_sgn;
    logic [63:0] s1_l0_d, s1_l1_d;
    logic [32:0] se_e4_33, se_e5_33, se_e6_33, se_e7_33, s1_l2_d, s1_l3_d;
    logic [16:0] se_e8_17, se_e9_17, se_e10_17, se_e11_17;
    logic [16:0] se_e12_17, se_e13_17, se_e14_17, se_e15_17;
    logic [16:0] s1_l4_d, s1_l5_d, s1_l6_d, s1_l7_d;
    assign se_sgn = is_signed(se_op);
    assign se_e4_33 = se_sgn ? 33'($signed(se_e4)) : 33'(se_e4);
    assign se_e5_33 = se_sgn ? 33'($signed(se_e5)) : 33'(se_e5);
    assign se_e6_33 = se_sgn ? 33'($signed(se_e6)) : 33'(se_e6);
    assign se_e7_33 = se_sgn ? 33'($signed(se_e7)) : 33'(se_e7);
    assign se_e8_17 = se_sgn ? 17'($signed(se_e8)) : 17'(se_e8);
    assign se_e9_17 = se_sgn ? 17'($signed(se_e9)) : 17'(se_e9);
    assign se_e10_17 = se_sgn ? 17'($signed(se_e10)) : 17'(se_e10);
    assign se_e11_17 = se_sgn ? 17'($signed(se_e11)) : 17'(se_e11);
    assign se_e12_17 = se_sgn ? 17'($signed(se_e12)) : 17'(se_e12);
    assign se_e13_17 = se_sgn ? 17'($signed(se_e13)) : 17'(se_e13);
    assign se_e14_17 = se_sgn ? 17'($signed(se_e14)) : 17'(se_e14);
    assign se_e15_17 = se_sgn ? 17'($signed(se_e15)) : 17'(se_e15);
    assign s1_l0_d = !se_act[0] ? se_e1 : (!se_act[1] ? se_e0 : combine64(se_op, se_e0, se_e1));
    assign s1_l1_d = !se_act[2] ? se_e3 : (!se_act[3] ? se_e2 : combine64(se_op, se_e2, se_e3));
    assign s1_l2_d = !se_act[4] ? se_e5_33 : (!se_act[5] ? se_e4_33 : combine33(
        se_op, se_e4_33, se_e5_33
    ));
    assign s1_l3_d = !se_act[6] ? se_e7_33 : (!se_act[7] ? se_e6_33 : combine33(
        se_op, se_e6_33, se_e7_33
    ));
    assign s1_l4_d = !se_act[8] ? se_e9_17 : (!se_act[9] ? se_e8_17 : combine17(
        se_op, se_e8_17, se_e9_17
    ));
    assign s1_l5_d = !se_act[10] ? se_e11_17 : (!se_act[11] ? se_e10_17 : combine17(
        se_op, se_e10_17, se_e11_17
    ));
    assign s1_l6_d = !se_act[12] ? se_e13_17 : (!se_act[13] ? se_e12_17 : combine17(
        se_op, se_e12_17, se_e13_17
    ));
    assign s1_l7_d = !se_act[14] ? se_e15_17 : (!se_act[15] ? se_e14_17 : combine17(
        se_op, se_e14_17, se_e15_17
    ));

    logic s1_valid, s1_first;
    vec_pkg::red_op_e s1_op;
    vec_pkg::sew_e s1_sew;
    logic [7:0] s1_act;
    logic [63:0] s1_l0, s1_l1, s1_init;
    logic [32:0] s1_l2, s1_l3;
    logic [16:0] s1_l4, s1_l5, s1_l6, s1_l7;
    always_ff @(posedge i_clk) begin
      if (i_rst) s1_valid <= 1'b0;
      else s1_valid <= se_valid;
      s1_first <= se_first;
      s1_op    <= se_op;
      s1_sew   <= se_sew;
      for (int k = 0; k < 8; k++) s1_act[k] <= se_act[2*k] || se_act[2*k+1];
      s1_l0   <= s1_l0_d;
      s1_l1   <= s1_l1_d;
      s1_l2   <= s1_l2_d;
      s1_l3   <= s1_l3_d;
      s1_l4   <= s1_l4_d;
      s1_l5   <= s1_l5_d;
      s1_l6   <= s1_l6_d;
      s1_l7   <= s1_l7_d;
      s1_init <= se_init;
    end

    // Tree level 2 (8 -> 4). SEW64 completes here.
    logic s1_sgn;
    logic [63:0] s2_l0_d;
    logic [33:0] s1_l2_34, s1_l3_34, s2_l1_d;
    logic [17:0] s1_l4_18, s1_l5_18, s1_l6_18, s1_l7_18, s2_l2_d, s2_l3_d;
    assign s1_sgn = is_signed(s1_op);
    assign s1_l2_34 = s1_sgn ? 34'($signed(s1_l2)) : 34'(s1_l2);
    assign s1_l3_34 = s1_sgn ? 34'($signed(s1_l3)) : 34'(s1_l3);
    assign s1_l4_18 = s1_sgn ? 18'($signed(s1_l4)) : 18'(s1_l4);
    assign s1_l5_18 = s1_sgn ? 18'($signed(s1_l5)) : 18'(s1_l5);
    assign s1_l6_18 = s1_sgn ? 18'($signed(s1_l6)) : 18'(s1_l6);
    assign s1_l7_18 = s1_sgn ? 18'($signed(s1_l7)) : 18'(s1_l7);
    assign s2_l0_d = !s1_act[0] ? s1_l1 : (!s1_act[1] ? s1_l0 : combine64(s1_op, s1_l0, s1_l1));
    assign s2_l1_d = !s1_act[2] ? s1_l3_34 : (!s1_act[3] ? s1_l2_34 : combine34(
        s1_op, s1_l2_34, s1_l3_34
    ));
    assign s2_l2_d = !s1_act[4] ? s1_l5_18 : (!s1_act[5] ? s1_l4_18 : combine18(
        s1_op, s1_l4_18, s1_l5_18
    ));
    assign s2_l3_d = !s1_act[6] ? s1_l7_18 : (!s1_act[7] ? s1_l6_18 : combine18(
        s1_op, s1_l6_18, s1_l7_18
    ));

    logic s2_valid, s2_first;
    vec_pkg::red_op_e s2_op;
    vec_pkg::sew_e s2_sew;
    logic [3:0] s2_act;
    logic [63:0] s2_l0, s2_init;
    logic [33:0] s2_l1;
    logic [17:0] s2_l2, s2_l3;
    always_ff @(posedge i_clk) begin
      if (i_rst) s2_valid <= 1'b0;
      else s2_valid <= s1_valid;
      s2_first <= s1_first;
      s2_op    <= s1_op;
      s2_sew   <= s1_sew;
      for (int k = 0; k < 4; k++) s2_act[k] <= s1_act[2*k] || s1_act[2*k+1];
      s2_l0   <= s2_l0_d;
      s2_l1   <= s2_l1_d;
      s2_l2   <= s2_l2_d;
      s2_l3   <= s2_l3_d;
      s2_init <= s1_init;
    end

    // Tree level 3 (4 -> 2). SEW32 completes here.
    logic s2_sgn;
    logic [63:0] s2_l1_64, s3_l0_d;
    logic [18:0] s2_l2_19, s2_l3_19, s3_l1_d;
    assign s2_sgn = is_signed(s2_op);
    assign s2_l1_64 = s2_sgn ? 64'($signed(s2_l1)) : 64'(s2_l1);
    assign s2_l2_19 = s2_sgn ? 19'($signed(s2_l2)) : 19'(s2_l2);
    assign s2_l3_19 = s2_sgn ? 19'($signed(s2_l3)) : 19'(s2_l3);
    assign s3_l0_d = !s2_act[0] ? s2_l1_64 : (!s2_act[1] ? s2_l0 : combine64(
        s2_op, s2_l0, s2_l1_64
    ));
    assign s3_l1_d = !s2_act[2] ? s2_l3_19 : (!s2_act[3] ? s2_l2_19 : combine19(
        s2_op, s2_l2_19, s2_l3_19
    ));

    logic s3_valid, s3_first;
    vec_pkg::red_op_e s3_op;
    vec_pkg::sew_e s3_sew;
    logic [1:0] s3_act;
    logic [63:0] s3_l0, s3_init;
    logic [18:0] s3_l1;
    always_ff @(posedge i_clk) begin
      if (i_rst) s3_valid <= 1'b0;
      else s3_valid <= s2_valid && (s2_sew != vec_pkg::SEW64);
      s3_first  <= s2_first;
      s3_op     <= s2_op;
      s3_sew    <= s2_sew;
      s3_act[0] <= s2_act[0] || s2_act[1];
      s3_act[1] <= s2_act[2] || s2_act[3];
      s3_l0     <= s3_l0_d;
      s3_l1     <= s3_l1_d;
      s3_init   <= s2_init;
    end

    // Tree level 4 (2 -> 1). SEW16 and SEW8 complete here.
    logic s3_sgn;
    logic [63:0] s3_l1_64, s4_word_d;
    assign s3_sgn = is_signed(s3_op);
    assign s3_l1_64 = s3_sgn ? 64'($signed(s3_l1)) : 64'(s3_l1);
    assign s4_word_d = !s3_act[0] ? s3_l1_64 : (!s3_act[1] ? s3_l0 : combine64(
        s3_op, s3_l0, s3_l1_64
    ));

    logic s4_valid, s4_first, s4_act;
    vec_pkg::red_op_e s4_op;
    vec_pkg::sew_e s4_sew;
    logic [63:0] s4_word, s4_init;
    always_ff @(posedge i_clk) begin
      if (i_rst) s4_valid <= 1'b0;
      else s4_valid <= s3_valid && (s3_sew != vec_pkg::SEW32);
      s4_first <= s3_first;
      s4_op    <= s3_op;
      s4_sew   <= s3_sew;
      s4_act   <= s3_act[0] || s3_act[1];
      s4_word  <= s4_word_d;
      s4_init  <= s3_init;
    end

    // Early-exit merge into the running accumulator.
    logic tap_s2, tap_s3, tap_s4;
    logic fin_valid, fin_first, fin_act;
    vec_pkg::red_op_e fin_op;
    vec_pkg::sew_e fin_sew;
    logic [63:0] fin_word, fin_init;
    assign tap_s2 = s2_valid && (s2_sew == vec_pkg::SEW64);
    assign tap_s3 = s3_valid && (s3_sew == vec_pkg::SEW32);
    assign tap_s4 = s4_valid;
    always_comb begin
      fin_valid = tap_s2 || tap_s3 || tap_s4;
      if (tap_s2) begin
        fin_first = s2_first;
        fin_op    = s2_op;
        fin_sew   = s2_sew;
        fin_act   = s2_act[0];
        fin_word  = s2_l0;
        fin_init  = s2_init;
      end else if (tap_s3) begin
        fin_first = s3_first;
        fin_op    = s3_op;
        fin_sew   = s3_sew;
        fin_act   = s3_act[0];
        fin_word  = s3_l0;
        fin_init  = s3_init;
      end else begin
        fin_first = s4_first;
        fin_op    = s4_op;
        fin_sew   = s4_sew;
        fin_act   = s4_act;
        fin_word  = s4_word;
        fin_init  = s4_init;
      end
    end

    logic [63:0] acc_q, acc_in, acc_next, acc_cut;
    assign acc_in   = fin_first ? fin_init : acc_q;
    assign acc_next = fin_act ? combine64(fin_op, acc_in, fin_word) : acc_in;
    assign acc_cut  = cut_acc(acc_next, fin_op, fin_sew);
    always_ff @(posedge i_clk) begin
      if (i_rst) o_valid <= 1'b0;
      else o_valid <= fin_valid;
      if (fin_valid) acc_q <= acc_next;
      o_acc <= acc_cut;
    end

`ifndef SYNTHESIS
`ifndef FORMAL
    logic ru_reset_seen_q = 1'b0;
    always @(posedge i_clk) begin
      if (i_rst) ru_reset_seen_q <= 1'b1;
      if (ru_reset_seen_q && !i_rst) begin
        assert ($onehot0({tap_s2, tap_s3, tap_s4}))
        else $error("vec_red_unit(LANES=4): overlapping SEW exit taps");
      end
    end
`endif
`endif
  end

endmodule
