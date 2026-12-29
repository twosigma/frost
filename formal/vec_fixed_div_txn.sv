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

// One active or masked element at VLEN 128, with symbolic width, both
// operand forms and all quotient/remainder modes. Check the actual lane
// request and the enabled bytes for *every* response and latency. The
// uncut lane in vec_fixed_div_formal proves the service contract.
module vec_fixed_div_txn (
    input logic clk,
    input logic [1:0] size,
    mode,
    rounding,
    input logic scalar,
    enabled,
    input logic [127:0] lhs,
    rhs,
    old_vd,
    input logic [63:0] scalar_rhs,
    input logic [5:0] delay,
    input logic [63:0] answer
);
  logic [7:0] cycle = 0;
  logic [1:0] sew, op;
  logic vx, active;
  logic [127:0] a, b, c;
  logic [63:0] x;
  logic [ 5:0] latency;
  logic [3:0][127:0] pipe, rd;
  logic [3:0][4:0] addr;
  logic [4:0] wa;
  logic [15:0] be;
  logic [127:0] data;
  logic we, sat, idle;
  wire rst = cycle == 0;
  wire [31:0] word = {4'b1000, op, 1'b0, 5'd8, 5'd24, vx, 2'b10, 5'd16, 7'h57};

  // The transaction launches only lane zero at cycle 6. In the lane,
  // PREP, ALIGN, up to 32 digit steps and SIGN follow the launch.
  // Sample an independent result on the return edge, including the
  // shortest two-cycle service. Include every delay for every input pair.
  (* keep *) wire due;
  assign due = active && cycle == 8'd6 + latency;
  logic [63:0] result;
  wire  [15:0] enables = (16'd1 << (1 << sew)) - 1;
  function automatic logic [63:0] extend(input logic [63:0] val);
    case (sew)
      0: return {{56{op[0] && val[7]}}, val[7:0]};
      1: return {{48{op[0] && val[15]}}, val[15:0]};
      2: return {{32{op[0] && val[31]}}, val[31:0]};
      default: return val;
    endcase
  endfunction
  vec_int_exec #(
      .VLEN(128)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(cycle == 1),
      .i_insn(word),
      .i_sew(sew),
      .i_lmul(0),
      .i_vl(1),
      .i_vstart(0),
      .i_scalar(x),
      .i_vxrm(rounding),
      .o_raddr(addr),
      .i_rdata(rd),
      .o_we(we),
      .o_wbe(be),
      .o_waddr(wa),
      .o_wdata(data),
      .o_sat(sat),
      .o_idle(idle)
  );

  always @(posedge clk) begin
    cycle <= cycle + 1;
    if (rst) begin
      {sew, op, vx, active, a, b, c, x} <= {
        size, mode, scalar, enabled, lhs, rhs, old_vd, scalar_rhs
      };
      latency <= delay >= 2 && delay <= 36 ? delay : 6'd2;
    end
    for (int p = 0; p < 4; p++) begin
      case (addr[p])
        8: pipe[p] <= a;
        24: pipe[p] <= b;
        0: pipe[p] <= {128{active}};
        default: pipe[p] <= c;
      endcase
      rd[p] <= pipe[p];
    end
    assert (dut.u_div.i_rst == rst);
    if (!rst) begin
      assert (!sat && !dut.mul_ovalid && !dut.fx_valid_q);
      assert (dut.div_lane_ivalid == 4'(active && cycle == 6));
      assert (dut.u_div.i_valid == (active && cycle == 6));
      if (dut.u_div.i_valid) begin
        assert (dut.u_div.i_signed == op[0] && dut.u_div.i_rem == op[1]);
        assert (dut.u_div.i_a == extend(a[63:0]) && dut.u_div.i_b == extend(vx ? x : b[63:0]));
      end
      assert (dut.div_lane_ovalid == 4'(due) && dut.div_valid == due);
      if (due) begin
        assert (dut.div_result == answer);
        result <= answer;
      end
      assert (we == (active && cycle == 8'd8 + latency));
      if (we) begin
        assert (wa == 16 && be == enables);
        for (int k = 0; k < 8; k++) if (enables[k]) assert (data[8*k+:8] == result[8*k+:8]);
      end
      assert (idle == (cycle == 1 || (active ? cycle > 8'd8 + latency : cycle >= 5)));
    end
  end
endmodule
