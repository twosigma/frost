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

// Drive the caller comparison through both executor interfaces. The first
// pair of independent adds exercises prepared admission. Delay a four-register
// broadcast until the preceding half FMA writes back. Then issue the four
// vector/scalar and wide/narrow A combinations, an all-masked skipping add,
// an all-masked non-skipping compare, and enough two-lane beats to wrap the
// tag pointer. After draining, select the compare/min-max schedule with an
// unmasked compare, then reduce 18 half elements to fill all three partial
// slots. Drain again before selecting the ordered FP16 sum schedule.
module vec_fp_exec_cover #(
    parameter int VLEN = 128,
    parameter bit REG_DATA = 0
) (
    input logic i_clk
);
  logic first = 1;
  logic drain = 0;
  logic [3:0] step = 0;
  logic [4:0] delay = 0;
  wire forward_pair = step < 2;
  wire broadcast = step == 3;
  wire widening = step >= 4 && step <= 7;
  wire masked_cmp = step == 9;
  wire wrap = step == 10;
  wire minmax = step == 12;
  wire [5:0] func = broadcast ? 6'h17 : widening ? (step[1] ? 6'h34 : 6'h30) :
                    (masked_cmp || step == 11) ? 6'h18 : minmax ? 6'h05 :
                    step == 13 ? 6'h03 : step == 2 ? 6'h2c : 0;
  wire scalar = broadcast || (widening && step[0]);
  wire [4:0] vs2 = broadcast ? 0 : step == 1 ? 12 : 8;
  wire [4:0] vs1 = step == 1 ? 28 : 24;
  wire [4:0] vd = broadcast ? 4 : step == 1 ? 20 : 16;
  wire [31:0] word = {func, !(step == 8 || masked_cmp), vs2, vs1, scalar ? 3'd5 : 3'd1, vd, 7'h57};
  wire [1:0] sew = forward_pair || broadcast ? 2 : 1;
  wire [2:0] lmul = wrap ? 3 : (broadcast || minmax) ? 2 : 0;
  wire [15:0] vl = wrap ? 64 : minmax ? 18 : broadcast ? VLEN / 8 : forward_pair ? 4 : 2;

  // Include all registers in each group, even when VL trims the tail.
  function automatic logic [31:0] writes(input logic [3:0] idx);
    case (idx)
      1: return 32'h00100000;
      3: return 32'h000000f0;
      4, 5, 6, 7: return 32'h00030000;
      10: return 32'h00ff0000;
      default: return 32'h00010000;
    endcase
  endfunction
  function automatic logic [31:0] accesses(input logic [3:0] idx);
    case (idx)
      1: return 32'h10101000;
      3: return writes(idx);
      4: return 32'h01030100;
      5: return 32'h00030100;
      6: return 32'h01030300;
      7: return 32'h00030300;
      8, 9: return 32'h01010101;
      10: return 32'hffffff00;
      12: return 32'h01010f00;
      default: return 32'h01010100;
    endcase
  endfunction

  // Keep the head stable while waiting for credit. Supply the successor
  // masks on the same edge that consumes the current instruction.
  wire idle = model.g_integration.g_caller.dut.o_idle;
  wire rst = first || (drain && idle);
  wire prepare = !first && !drain && step < 14;
  wire issue = prepare && delay == 0 && model.g_integration.g_caller.dut.o_ready &&
               (step != 2 || idle);
  always @(posedge i_clk) begin
    first <= 0;
    if (rst) drain <= 0;
    else if (issue && (wrap || minmax)) drain <= 1;
    if (issue) step <= step + 1'b1;
    if (issue && step == 2) delay <= 8;
    else if (delay != 0) delay <= delay - 1'b1;
  end

  // The vector and scalar half inputs both carry a signaling NaN.
  localparam logic [VLEN-1:0] Snan = {VLEN / 16{16'h7c01}};
  vec_fp_lane_dead_ff_equiv_formal #(
      .KIND(3),
      .VLEN(VLEN),
      .REG_DATA(REG_DATA)
  ) model (
      .i_clk,
      .raw_i_rst(rst),
      .raw_i_valid(issue),
      .i_prepare(prepare),
      .raw_i_signed(1'b0),
      .raw_i_neg_prod(1'b0),
      .raw_i_neg_add(1'b0),
      .raw_i_kind('0),
      .raw_i_rm('0),
      .lmul,
      .raw_i_op('0),
      .raw_i_aw(sew),
      .raw_i_bw('0),
      .raw_i_dw('0),
      .raw_i_a(64'hffffffffffff7c01),
      .raw_i_b('0),
      .raw_i_c('0),
      .vl,
      .start('0),
      .word,
      .rw(accesses(step)),
      .wr(writes(step)),
      .next_rw(accesses(step + 1'b1)),
      .next_wr(writes(step + 1'b1)),
      .next_a(issue),
      .next_b(1'b0),
      .data({{VLEN{1'b0}}, Snan, Snan, Snan})
  );
endmodule
