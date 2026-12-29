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

// A single legal packed dot with disjoint register groups. Distinct words
// identify each element and operand. The lane proof checks arbitrary data.
module vec_dot_exec_formal #(
    parameter int unsigned VLEN = 256,
    localparam int Words = VLEN / 32
) (
    input logic i_clk,
    input logic [2*Words+5:0] i_case
);
  logic [4:0] cycle = '0;
  logic [1:0] op;
  logic vx, vm, two, restart;
  logic [2*Words-1:0] mask;
  wire scalar = vx || op == 3;
  wire [15:0] vl = two ? 16'(2 * Words - 1) : 16'(Words - 1);
  wire [15:0] start = two && restart ? 16'(Words + 1) : 1;
  wire [31:0] insn = {3'b101, op, 1'b0, vm, 5'd8, 5'd10, scalar ? 3'b110 : 3'b010, 5'd12, 7'h57};
  localparam logic [31:0] ScalarWord = 32'h3081fe07;
  logic [3:0][4:0] addr;
  logic [3:0][VLEN-1:0] pipe, data;
  logic idle, sat, we;
  logic [4:0] dest;
  logic [VLEN-1:0] value;
  logic [VLEN/8-1:0] be;

  function automatic logic [31:0] word(input logic [4:0] regno, input int k);
    case (regno)
      8, 9: return 32'h81237ff0 + k;
      10, 11: return 32'h852afe08 + k;
      12, 13: return 32'hffffff00 + k;
      default: return '0;
    endcase
  endfunction

  function automatic logic [31:0] expected(input int k);
    logic [31:0] a, b, total;
    a = word(8, k);
    b = scalar ? ScalarWord : word(10, k);
    total = word(12, k);
    for (int j = 0; j < 4; j++) begin
      int x, y;
      x = int'(a[8*j+:8]);
      y = int'(b[8*j+:8]);
      if ((op == 1 || op == 2) && x >= 128) x -= 256;
      if (op[1] && y >= 128) y -= 256;
      total += x * y;
    end
    return total;
  endfunction

  vec_int_exec #(
      .VLEN(VLEN)
  ) dut (
      .i_clk,
      .i_rst(cycle == 0),
      .i_valid(cycle == 1),
      .i_insn(insn),
      .i_sew(2'd2),
      .i_lmul({2'd0, two}),
      .i_vl(vl),
      .i_vstart(start),
      .i_scalar({32'hdeadbeef, ScalarWord}),
      .i_vxrm('0),
      .o_stream_ready(),
      .o_final_read(),
      .o_finishing(),
      .o_idle(idle),
      .o_sat(sat),
      .o_raddr(addr),
      .i_rdata(data),
      .o_we(we),
      .o_waddr(dest),
      .o_wdata(value),
      .o_wbe(be)
  );

  // Two-cycle read response. Each destination beat consumes the initial
  // accumulator before writing it, and no source aliases the destination.
  logic [2*Words-1:0] active, writes, seen;
  logic complete_words, correct_data;
  always_comb begin
    complete_words = 1'b1;
    correct_data   = 1'b1;
    for (int k = 0; k < 2 * Words; k++) begin
      active[k] = k >= start && k < vl && (vm || mask[k]);
      writes[k] = we && dest == 5'(12 + k / Words) && |be[4*(k%Words)+:4];
      if (writes[k]) begin
        if (!(&be[4*(k%Words)+:4])) complete_words = 1'b0;
        if (value[32*(k%Words)+:32] != expected(k)) correct_data = 1'b0;
      end
    end
  end

  always @(posedge i_clk) begin
    cycle <= cycle + 1'b1;
    for (int p = 0; p < 4; p++) begin
      for (int k = 0; k < Words; k++)
      pipe[p][32*k+:32] <= addr[p] == 0 && k == 0 ? 32'(mask) : word(
          addr[p], k + (addr[p][0] ? Words : 0)
      );
      data[p] <= pipe[p];
    end
    if (cycle == 0) begin
      {op, vx, vm, two, restart, mask} <= i_case;
      seen <= '0;
    end else begin
      seen <= seen | writes;
      p_no_sat : assert (!sat);
      if (we) p_group : assert (dest == 12 || (two && dest == 13));
      p_active : assert ((writes & ~active) == 0);
      p_once : assert ((writes & seen) == 0);
      p_words : assert (complete_words);
      p_values : assert (correct_data);
      if (cycle == 23) begin
        p_done : assert (idle && seen == active);
        c_cross : cover (idle && seen[Words-1] && seen[Words]);
        c_restart : cover (idle && start == 16'(Words + 1) && seen[Words+1]);
        c_mask : cover (idle && !vm && seen[2] && !seen[3] && seen[4]);
        c_empty : cover (idle && !vm && active == 0 && seen == 0);
      end
    end
  end
  for (genvar k = 0; k < 7; k++) begin : gen_encoding
    always @(posedge i_clk)
      c_result :
      cover (cycle == 23 && idle && seen != 0 && {op, scalar} == 3'(k < 6 ? k : 7));
  end
endmodule
