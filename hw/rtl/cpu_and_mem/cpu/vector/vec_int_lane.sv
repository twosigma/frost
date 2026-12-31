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
  One 64-bit integer lane of the vector unit: element-wise integer, logical,
  shift, Zvbb and compare operations at SEW 8, 16, 32 or 64. Operand a is the
  vs2 element group, b the vs1 element group or the replicated scalar, and
  i_mask holds the v0 bit of each element (element k of the lane at bit k)
  for merges. Results come out a fixed three cycles after the input is
  taken, whatever the operation and operand values (an input register and
  two computing stages), so every operation has data-independent latency.
  Compares put one bit per element in o_mask (bit k for element k) and zero
  o_result; other operations zero o_mask. For narrowing shifts, o_narrow
  packs the low half of each shifted element in the same output stage.

  The adder works on 72 bits: each byte is followed by a separator bit. Inside
  an element the separator propagates the carry (a-side 1, b-side 0); at an
  element boundary both sides equal the carry-in, so the separator stops the
  carry, injects the next element's carry-in, and its sum bit is the carry out
  of the element below it. Subtraction adds the inverted operand with a
  carry-in of 1, so that bit is 1 exactly when a >= b, unsigned.
*/
module vec_int_lane (
    input  logic                    i_clk,
    input  logic                    i_rst,
    input  logic                    i_valid,
    input  vec_pkg::int_op_e        i_op,
    input  vec_pkg::sew_e           i_sew,
    input  logic             [63:0] i_a,
    input  logic             [63:0] i_b,
    input  logic             [ 7:0] i_mask,
    output logic                    o_valid,
    output logic             [63:0] o_result,
    output logic             [31:0] o_narrow,
    output logic             [ 7:0] o_mask
);


  // --------------------------------------------------------------------------
  // Stage 0: input registers
  // --------------------------------------------------------------------------
  logic s0_valid;
  vec_pkg::int_op_e s0_op;
  vec_pkg::sew_e s0_sew;
  logic [63:0] s0_a, s0_b;
  logic [7:0] s0_mask;
  logic s0_shift_left, s0_shift_sra, s0_shift_rot;
  always_ff @(posedge i_clk) begin
    if (i_rst) s0_valid <= 1'b0;
    else s0_valid <= i_valid;
    s0_op <= i_op;
    s0_sew <= i_sew;
    s0_a <= i_a;
    s0_b <= i_b;
    s0_mask <= i_mask;
    s0_shift_left <= (i_op == vec_pkg::VI_SLL) || (i_op == vec_pkg::VI_ROL);
    s0_shift_sra <= (i_op == vec_pkg::VI_SRA);
    s0_shift_rot <= (i_op != vec_pkg::VI_SLL) && (i_op != vec_pkg::VI_SRL);
  end

  // Byte i starts an element.
  function automatic logic [7:0] element_starts(input vec_pkg::sew_e sew);
    unique case (sew)
      vec_pkg::SEW8: element_starts = 8'b1111_1111;
      vec_pkg::SEW16: element_starts = 8'b0101_0101;
      vec_pkg::SEW32: element_starts = 8'b0001_0001;
      default: element_starts = 8'b0000_0001;
    endcase
  endfunction

  // Byte i is the top byte of an element.
  function automatic logic [7:0] element_tops(input vec_pkg::sew_e sew);
    unique case (sew)
      vec_pkg::SEW8: element_tops = 8'b1111_1111;
      vec_pkg::SEW16: element_tops = 8'b1010_1010;
      vec_pkg::SEW32: element_tops = 8'b1000_1000;
      default: element_tops = 8'b1000_0000;
    endcase
  endfunction

  // --------------------------------------------------------------------------
  // Stage 1: adder, byte compares, logic, shifts, per-byte counts
  // --------------------------------------------------------------------------
  logic [7:0] starts, tops;
  assign starts = element_starts(s0_sew);
  assign tops   = element_tops(s0_sew);

  logic op_add, op_rsub;
  assign op_add  = (s0_op == vec_pkg::VI_ADD);
  assign op_rsub = (s0_op == vec_pkg::VI_RSUB);

  // Every non-add arithmetic use (sub, rsub, min/max, compares) subtracts.
  logic [63:0] add_x, add_y;
  logic cin;
  assign add_x = op_rsub ? s0_b : s0_a;
  assign add_y = op_add ? s0_b : (op_rsub ? ~s0_a : ~s0_b);
  assign cin   = !op_add;

  logic [71:0] ext_x, ext_y, ext_sum;
  always_comb begin
    for (int i = 0; i < 8; i++) begin
      ext_x[9*i+:8] = add_x[8*i+:8];
      ext_y[9*i+:8] = add_y[8*i+:8];
      // The separator above byte i: a boundary when byte i is an element top.
      ext_x[9*i+8]  = tops[i] ? cin : 1'b1;
      ext_y[9*i+8]  = tops[i] ? cin : 1'b0;
    end
  end
  assign ext_sum = ext_x + ext_y + 72'(cin);

  logic [63:0] sum;
  logic [ 7:0] carry_out;  // valid at element tops: a >= b unsigned (subtract)
  always_comb begin
    for (int i = 0; i < 8; i++) begin
      sum[8*i+:8]  = ext_sum[9*i+:8];
      carry_out[i] = ext_sum[9*i+8];
    end
  end

  logic [7:0] byte_eq;
  always_comb for (int i = 0; i < 8; i++) byte_eq[i] = (s0_a[8*i+:8] == s0_b[8*i+:8]);

  // Reverse the lane at both ends for a left shift or rotate. This also
  // reverses the element order, so take each distance from the mirrored
  // element of B without reversing the bits of the distance itself.
  logic left;
  logic [63:0] right_stage[7];
  logic [63:0] shift_sel;
  assign left = s0_shift_left;
  for (genvar i = 0; i < 64; i++) begin : g_direction
    assign right_stage[0][i] = left ? s0_a[63-i] : s0_a[i];
    assign shift_sel[i] = left ? right_stage[6][63-i] : right_stage[6][i];
  end
  // Select the step enable separately so each bit needs just one bypass
  // mux. Steps at least as wide as the element always bypass the tap.
  // The narrow port observes ROR for every non-shift opcode, even ADD.
  for (genvar k = 0; k < 6; k++) begin : g_step
    for (genvar i = 0; i < 64; i++) begin : g_bit
      logic [3:0] rhs, step;
      for (genvar f = 0; f < 4; f++) begin : g_width
        localparam int W = 8 << f;
        localparam int Base = i / W * W;
        localparam int P = i - Base;
        localparam int D = 1 << k;
        if (D >= W) begin : g_pass
          assign step[f] = 1'b0;
          assign rhs[f]  = 1'b0;
        end else begin : g_shift
          wire r = right_stage[k][Base+(P+D)%W];
          wire fill_r = s0_shift_sra ? s0_a[Base+W-1] : s0_shift_rot && r;
          assign step[f] = left ? s0_b[64-W-Base+k] : s0_b[Base+k];
          assign rhs[f]  = P + D >= W ? fill_r : r;
        end
      end
      assign right_stage[k+1][i] = step[s0_sew] ? rhs[s0_sew] : right_stage[k][i];
    end
  end

  // Register byte counts only. Wider counts are composed after S1.
  logic [3:0] lz8[8], tz8[8], pop8[8];
  always_comb begin
    for (int i = 0; i < 8; i++) begin
      lz8[i] = 4'd8;
      tz8[i] = 4'd8;
      for (int j = 0; j < 8; j++) if (s0_a[8*i+j]) lz8[i] = 4'(7 - j);
      for (int j = 7; j >= 0; j--) if (s0_a[8*i+j]) tz8[i] = 4'(j);
      pop8[i] = 4'($countones(s0_a[8*i+:8]));
    end
  end

  logic s1_valid;
  vec_pkg::int_op_e s1_op;
  vec_pkg::sew_e s1_sew;
  logic [63:0] s1_a, s1_b, s1_sum, s1_shift;
  logic [7:0] s1_mask, s1_carry, s1_byte_eq;
  logic [3:0] s1_lz8[8], s1_tz8[8], s1_pop8[8];
  logic [4:0] s1_lz16[4], s1_tz16[4], s1_pop16[4];
  logic [5:0] s1_lz32[2], s1_tz32[2], s1_pop32[2];
  always_ff @(posedge i_clk) begin
    if (i_rst) s1_valid <= 1'b0;
    else s1_valid <= s0_valid;
    s1_op <= s0_op;
    s1_sew <= s0_sew;
    s1_a <= s0_a;
    s1_b <= s0_b;
    s1_mask <= s0_mask;
    s1_sum <= sum;
    s1_carry <= carry_out;
    s1_byte_eq <= byte_eq;
    s1_shift <= shift_sel;
    for (int e = 0; e < 8; e++) begin
      s1_lz8[e]  <= lz8[e];
      s1_tz8[e]  <= tz8[e];
      s1_pop8[e] <= pop8[e];
    end
  end

  always_comb begin
    for (int i = 0; i < 4; i++) begin
      s1_lz16[i]  = s1_lz8[2*i+1] == 8 ? 5'd8 + 5'(s1_lz8[2*i]) : 5'(s1_lz8[2*i+1]);
      s1_tz16[i]  = s1_tz8[2*i] == 8 ? 5'd8 + 5'(s1_tz8[2*i+1]) : 5'(s1_tz8[2*i]);
      s1_pop16[i] = 5'(s1_pop8[2*i]) + 5'(s1_pop8[2*i+1]);
    end
    for (int i = 0; i < 2; i++) begin
      s1_lz32[i]  = s1_lz16[2*i+1] == 16 ? 6'd16 + 6'(s1_lz16[2*i]) : 6'(s1_lz16[2*i+1]);
      s1_tz32[i]  = s1_tz16[2*i] == 16 ? 6'd16 + 6'(s1_tz16[2*i+1]) : 6'(s1_tz16[2*i]);
      s1_pop32[i] = 6'(s1_pop16[2*i]) + 6'(s1_pop16[2*i+1]);
    end
  end

  // --------------------------------------------------------------------------
  // Stage 2: per-element flags, counts, reversals and the result select
  // --------------------------------------------------------------------------
  // Per-element flags, kept at the element's highest byte index for the
  // replication below: eq, a < b unsigned, a < b signed.
  logic [7:0] el_eq, el_ltu, el_lt;
  logic [7:0] tops2;
  assign tops2 = element_tops(s1_sew);
  always_comb begin
    for (int i = 0; i < 8; i++) begin
      logic a_neg, b_neg;
      el_eq[i]  = 1'b0;
      el_ltu[i] = 1'b0;
      el_lt[i]  = 1'b0;
      a_neg     = s1_a[8*i+7];
      b_neg     = s1_b[8*i+7];
      if (tops2[i]) begin
        el_ltu[i] = !s1_carry[i];
        el_lt[i]  = (a_neg && !b_neg) || ((a_neg == b_neg) && !s1_carry[i]);
      end
    end
    unique case (s1_sew)
      vec_pkg::SEW8: el_eq = s1_byte_eq;
      vec_pkg::SEW16: for (int k = 0; k < 4; k++) el_eq[2*k+1] = &s1_byte_eq[2*k+:2];
      vec_pkg::SEW32: for (int k = 0; k < 2; k++) el_eq[4*k+3] = &s1_byte_eq[4*k+:4];
      default: el_eq[7] = &s1_byte_eq;
    endcase
  end

  // Byte i of an element whose top byte is i | (SEW/8 - 1), and that
  // element's index within the lane, i / (SEW/8).
  function automatic int top_byte(input int i, input vec_pkg::sew_e sew);
    unique case (sew)
      vec_pkg::SEW8: top_byte = i;
      vec_pkg::SEW16: top_byte = i | 1;
      vec_pkg::SEW32: top_byte = i | 3;
      default: top_byte = 7;
    endcase
  endfunction

  function automatic int element_index(input int i, input vec_pkg::sew_e sew);
    unique case (sew)
      vec_pkg::SEW8: element_index = i;
      vec_pkg::SEW16: element_index = i / 2;
      vec_pkg::SEW32: element_index = i / 4;
      default: element_index = 0;
    endcase
  endfunction

  // Replicate each element's flag (held at its top byte) to all its bytes.
  function automatic logic [7:0] spread(input logic [7:0] at_top, input vec_pkg::sew_e sew);
    for (int i = 0; i < 8; i++) spread[i] = at_top[top_byte(i, sew)];
  endfunction

  // Pack each element's flag (held at its top byte) into bit k for element k.
  function automatic logic [7:0] pack(input logic [7:0] at_top, input vec_pkg::sew_e sew);
    pack = '0;
    for (int i = 0; i < 8; i++) if (top_byte(i, sew) == i) pack[element_index(i, sew)] = at_top[i];
  endfunction

  // The merge mask of each byte (element k's bit spread over its bytes).
  logic [7:0] merge_bytes;
  always_comb for (int i = 0; i < 8; i++) merge_bytes[i] = s1_mask[element_index(i, s1_sew)];

  // Element counts from the per-byte counts.
  logic [63:0] count_clz, count_ctz, count_pop;
  always_comb begin
    count_clz = '0;
    count_ctz = '0;
    count_pop = '0;
    unique case (s1_sew)
      vec_pkg::SEW8:
      for (int k = 0; k < 8; k++) begin
        count_clz[8*k+:8] = 8'(s1_lz8[k]);
        count_ctz[8*k+:8] = 8'(s1_tz8[k]);
        count_pop[8*k+:8] = 8'(s1_pop8[k]);
      end
      vec_pkg::SEW16:
      for (int k = 0; k < 4; k++) begin
        count_clz[16*k+:16] = 16'(s1_lz16[k]);
        count_ctz[16*k+:16] = 16'(s1_tz16[k]);
        count_pop[16*k+:16] = 16'(s1_pop16[k]);
      end
      vec_pkg::SEW32:
      for (int k = 0; k < 2; k++) begin
        count_clz[32*k+:32] = 32'(s1_lz32[k]);
        count_ctz[32*k+:32] = 32'(s1_tz32[k]);
        count_pop[32*k+:32] = 32'(s1_pop32[k]);
      end
      default: begin
        logic [6:0] lz, tz, pc;
        lz = (s1_lz32[1] == 6'd32) ? 7'(7'd32 + 7'(s1_lz32[0])) : 7'(s1_lz32[1]);
        tz = (s1_tz32[0] == 6'd32) ? 7'(7'd32 + 7'(s1_tz32[1])) : 7'(s1_tz32[0]);
        pc = 7'(7'(s1_pop32[0]) + 7'(s1_pop32[1]));
        count_clz = 64'(lz);
        count_ctz = 64'(tz);
        count_pop = 64'(pc);
      end
    endcase
  end

  // Bit and byte reversals within each element.
  logic [63:0] brev8_v, rev8_v, brev_v;
  always_comb begin
    for (int i = 0; i < 8; i++) for (int j = 0; j < 8; j++) brev8_v[8*i+j] = s1_a[8*i+7-j];
    unique case (s1_sew)
      vec_pkg::SEW8: rev8_v = s1_a;
      vec_pkg::SEW16:
      for (int k = 0; k < 4; k++) rev8_v[16*k+:16] = {s1_a[16*k+:8], s1_a[16*k+8+:8]};
      vec_pkg::SEW32:
      for (int k = 0; k < 2; k++)
      for (int j = 0; j < 4; j++) rev8_v[32*k+8*j+:8] = s1_a[32*k+8*(3-j)+:8];
      default: for (int j = 0; j < 8; j++) rev8_v[8*j+:8] = s1_a[8*(7-j)+:8];
    endcase
    // A bit reverse is the byte reverse of the per-byte bit reverse.
    unique case (s1_sew)
      vec_pkg::SEW8: brev_v = brev8_v;
      vec_pkg::SEW16:
      for (int k = 0; k < 4; k++) brev_v[16*k+:16] = {brev8_v[16*k+:8], brev8_v[16*k+8+:8]};
      vec_pkg::SEW32:
      for (int k = 0; k < 2; k++)
      for (int j = 0; j < 4; j++) brev_v[32*k+8*j+:8] = brev8_v[32*k+8*(3-j)+:8];
      default: for (int j = 0; j < 8; j++) brev_v[8*j+:8] = brev8_v[8*(7-j)+:8];
    endcase
  end

  logic [7:0] lt_bytes, ltu_bytes;
  assign lt_bytes  = spread(el_lt, s1_sew);
  assign ltu_bytes = spread(el_ltu, s1_sew);

  // Use one result arm for bitwise logic and byte selection. The output
  // for (a, b) = (0, 0) is always zero. The other three truth table entries
  // are a_only, b_only and both. Selecting A or B makes the first two
  // complementary and sets both to one.
  logic [7:0] a_only, b_only;
  logic both;
  logic [63:0] logic_result;
  always_comb begin
    unique case (s1_op)
      vec_pkg::VI_MINU: a_only = ltu_bytes;
      vec_pkg::VI_MIN: a_only = lt_bytes;
      vec_pkg::VI_MAXU: a_only = ~ltu_bytes;
      vec_pkg::VI_MAX: a_only = ~lt_bytes;
      vec_pkg::VI_MERGE: a_only = ~merge_bytes;
      vec_pkg::VI_AND, vec_pkg::VI_MV: a_only = '0;
      default: a_only = '1;
    endcase
    unique case (s1_op)
      vec_pkg::VI_AND, vec_pkg::VI_ANDN: b_only = '0;
      vec_pkg::VI_OR, vec_pkg::VI_XOR: b_only = '1;
      default: b_only = ~a_only;
    endcase
    both = s1_op != vec_pkg::VI_XOR && s1_op != vec_pkg::VI_ANDN;
    for (int i = 0; i < 64; i++) begin
      logic_result[i] = s1_a[i] ? (s1_b[i] ? both : a_only[i/8]) : (s1_b[i] && b_only[i/8]);
    end
  end

  logic [63:0] result;
  logic [ 7:0] mask_at_top;
  always_comb begin
    result = '0;
    mask_at_top = '0;
    unique case (s1_op)
      vec_pkg::VI_ADD, vec_pkg::VI_SUB, vec_pkg::VI_RSUB: result = s1_sum;
      vec_pkg::VI_AND, vec_pkg::VI_OR, vec_pkg::VI_XOR, vec_pkg::VI_ANDN,
      vec_pkg::VI_MINU, vec_pkg::VI_MIN, vec_pkg::VI_MAXU, vec_pkg::VI_MAX,
      vec_pkg::VI_MERGE, vec_pkg::VI_MV:
      result = logic_result;
      vec_pkg::VI_SLL, vec_pkg::VI_SRL, vec_pkg::VI_SRA, vec_pkg::VI_ROL, vec_pkg::VI_ROR:
      result = s1_shift;
      vec_pkg::VI_BREV: result = brev_v;
      vec_pkg::VI_BREV8: result = brev8_v;
      vec_pkg::VI_REV8: result = rev8_v;
      vec_pkg::VI_CLZ: result = count_clz;
      vec_pkg::VI_CTZ: result = count_ctz;
      vec_pkg::VI_CPOP: result = count_pop;
      vec_pkg::VI_MSEQ: mask_at_top = el_eq;
      vec_pkg::VI_MSNE: mask_at_top = ~el_eq & element_tops(s1_sew);
      vec_pkg::VI_MSLTU: mask_at_top = el_ltu;
      vec_pkg::VI_MSLT: mask_at_top = el_lt;
      vec_pkg::VI_MSLEU: mask_at_top = el_ltu | el_eq;
      vec_pkg::VI_MSLE: mask_at_top = el_lt | el_eq;
      vec_pkg::VI_MSGTU: mask_at_top = ~(el_ltu | el_eq) & element_tops(s1_sew);
      default: mask_at_top = ~(el_lt | el_eq) & element_tops(s1_sew);  // vec_pkg::VI_MSGT
    endcase
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) o_valid <= 1'b0;
    else o_valid <= s1_valid;
    // Pack locally before the engine combines the lanes into a half word.
    unique case (s1_sew)
      vec_pkg::SEW16:
      o_narrow <= {s1_shift[55:48], s1_shift[39:32], s1_shift[23:16], s1_shift[7:0]};
      vec_pkg::SEW32: o_narrow <= {s1_shift[47:32], s1_shift[15:0]};
      default: o_narrow <= s1_shift[31:0];
    endcase
    o_result <= result;
    o_mask   <= pack(mask_at_top, s1_sew);
  end

endmodule
