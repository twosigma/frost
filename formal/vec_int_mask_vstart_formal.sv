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

// Two mask instructions with no reset in between. The scan and ID cases
// prime their own state. The other cases prime iota with two set bits.
module vec_int_mask_vstart_formal (
    input logic clk,
    input logic [2:0] variant
);
  logic [7:0] cycle = 0;
  // Hold the symbolic transaction across all phases, including retirement.
  // read_slang leaves undriven anyconst wires free to change each cycle.
  always @(posedge clk) if (cycle != 0) assume ($stable(variant));

  logic [1:0] completed;
  logic running;
  logic [3:0] writes, returns;
  wire rst = cycle == 0;
  wire second = completed == 1;
  wire scan = variant == 2;
  wire id_op = variant == 3 || (variant == 4 && second);
  wire masked = second && variant == 1;
  wire crossing = second && variant == 6;
  wire empty = second && variant == 5;
  wire [15:0] start = !second ? 0 : crossing ? 3 : 1;
  wire [15:0] vl = empty ? 1 : crossing ? 5 : masked ? 3 : 2;
  wire [31:0] word = {
    6'h14, !masked, id_op ? 5'd0 : 5'd16, scan ? 5'd1 : id_op ? 5'd17 : 5'd16, 3'd2, 5'd8, 7'h57
  };
  logic idle, we, sat;
  logic [3:0][4:0] addr;
  logic [3:0][127:0] rd, pipe;
  logic [127:0] data, dest;
  logic [15:0] be;
  logic [4:0] wa;
  wire issue = !rst && idle && !running && completed < 2;
  vec_int_exec #(
      .VLEN(128)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(issue),
      .i_insn(word),
      .i_sew(2),
      .i_lmul(crossing ? 1 : 0),
      .i_vstart(start),
      .i_vl(vl),
      .i_scalar(0),
      .i_vxrm(0),
      .o_raddr(addr),
      .i_rdata(rd),
      .o_idle(idle),
      .o_sat(sat),
      .o_we(we),
      .o_waddr(wa),
      .o_wdata(data),
      .o_wbe(be)
  );
  wire [3:0] element = start[3:0] + writes + masked;
  // The first bad suffix can be a packed scan bit or an element write.
  // Check both encodings at the same architectural data assertion.
  wire suffix_matches = scan ? data[1:0] == (second ? 2 : 0) :
      data[32*element[1:0]+:32] == (id_op || !second ? writes : 0);
  always @(posedge clk) begin
    assume (variant <= 6);
    if (cycle < 112) cycle <= cycle + 1;
    for (int p = 0; p < 4; p++) begin
      case (addr[p])
        0: pipe[p] <= 4;
        8: pipe[p] <= dest;
        16: pipe[p] <= second ? 0 : 3;
        default: pipe[p] <= 0;
      endcase
      rd[p] <= pipe[p];
    end
    if (rst) begin
      {running, completed, writes, returns, dest} <= 0;
    end else begin
      assert (!sat);
      if (issue) begin
        assert (dut.accept);
        running <= 1;
        writes  <= 0;
        returns <= 0;
      end
      if (dut.mask_valid) begin
        assert (running);
        returns <= returns + 1;
      end
      if (we) begin
        assert (running && !empty && element < vl && wa == 8 + element[2]);
        assert (suffix_matches);
        if (scan) begin
          assert (be == 1);
          dest[7:0] <= data[7:0];
        end else begin
          assert (be == (16'hf << (4 * element[1:0])));
        end
        writes <= writes + 1;
      end
      if (running && idle) begin
        assert (returns == vl - start && writes == vl - start - masked);
        if (!second && !scan && !id_op) assert (dut.u_mask.count_q == 2);
        running   <= 0;
        completed <= completed + 1;
      end
      if (cycle == 110) assert (completed == 2 && idle);
      cover (issue && !second);
      cover (issue && second);
      cover (dut.mask_valid && !second);
      cover (dut.mask_valid && second);
      cover (we && !second && writes == 1);
      cover (we && variant == 0 && second && wa == 8 && be == 16'h00f0 && data[63:32] == 0);
      cover (running && idle && !second);
    end
  end
  for (genvar v = 0; v <= 6; v++)
  always @(posedge clk) cover (!rst && variant == v && completed == 2 && idle);
endmodule
