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

// One full source register, two independently initialized destinations.
// Only the cover tasks choose concrete data. The BMC inputs are free.
module vec_mixed_mac_formal #(
    parameter int W = 32,
    parameter bit COVER_MODE = 0
) (
    input logic clk,
    input logic source_su,
    source_vx,
    source_vm,
    input logic [127:0] source_vs2,
    source_vs1,
    source_v0,
    input logic [63:0] source_rs1,
    input logic [255:0] source_vd
);
  localparam int Sew = $clog2(W / 8);
  localparam int PerBeat = 64 / W;
  localparam int Bytes = 2 * W / 8;
  logic [4:0] cycle = 0;
  wire rst = cycle == 0;
  logic su, vx, vm;
  logic [127:0] vs2, vs1, v0;
  logic [ 63:0] rs1;
  logic [255:0] vd;

  // Function 62 takes an unsigned scalar. Function 63 takes a signed
  // vector or scalar. Hold the instruction and all VRF inputs from reset.
  always @(posedge clk) begin
    cycle <= cycle + 1;
    if (rst) begin
      su  <= source_su;
      vx  <= !source_su || source_vx;
      vm  <= COVER_MODE || source_vm;
      vs2 <= COVER_MODE ? (128'd2 << W) | 128'd2 : source_vs2;
      vs1 <= COVER_MODE ? (128'({W{1'b1}}) << W) | 128'd1 : source_vs1;
      rs1 <= COVER_MODE ? 64'd1 : source_rs1;
      v0  <= source_v0;
      vd  <= COVER_MODE ? '0 : source_vd;
    end
  end

  wire [31:0] insn = {5'b11111, su, vm, 5'd8, 5'd24, vx, 2'b10, 5'd16, 7'h57};
  logic [3:0][4:0] addr;
  logic [3:0][127:0] pipe, rd;
  logic [127:0] data;
  logic [ 15:0] be;
  logic [  4:0] wa;
  logic idle, sat, we;
  vec_int_exec #(
      .VLEN(128)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(cycle == 1),
      .i_insn(insn),
      .i_sew(Sew),
      .i_lmul(0),
      .i_vl(128 / W),
      .i_vstart(0),
      .i_scalar(rs1),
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
  always @(posedge clk) begin
    for (int p = 0; p < 4; p++) begin
      case (addr[p])
        0: pipe[p] <= v0;
        8: pipe[p] <= vs2;
        24: pipe[p] <= vs1;
        16: pipe[p] <= vd[127:0];
        17: pipe[p] <= vd[255:128];
        default: pipe[p] <= 'x;
      endcase
      rd[p] <= pipe[p];
    end
  end

  // Reads at 2 and 3 reach the lane two registers later. The lane
  // registers its inputs and then the extended operands (6 and 7).
  // Check both pins before using them in the reference multiply. The
  // accumulator and byte enables come directly from the saved inputs.
  wire upper = cycle == 7;
  wire [63:0] a = upper ? vs2[127:64] : vs2[63:0];
  wire [63:0] b = upper ? vs1[127:64] : vs1[63:0];
  logic [255:0] expected;
  wire [31:0] enables;
  for (genvar k = 0; k < PerBeat; k++) begin : g_element
    localparam int Pin = W == 8 ? 9 : 33;
    wire [W-1:0] lhs = a[W*k+:W];
    wire [W-1:0] rhs = vx ? rs1[W-1:0] : b[W*k+:W];
    wire signed [Pin-1:0] x, y;
    if (W == 8) begin : g_byte
      assign x = dut.u_mul.sa_a8x[k];
      assign y = dut.u_mul.sa_a8y[k];
    end else begin : g_wide
      assign x = dut.u_mul.sa_ax[k];
      assign y = dut.u_mul.sa_ay[k];
    end
    always_comb begin
      if (cycle == 6 || cycle == 7) begin
        a_signed : assert (x == Pin'($signed(su ? rhs : lhs)));
        a_unsigned : assert (y == Pin'(su ? lhs : rhs));
      end
    end
    wire [2*W-1:0] product = x * y;
    for (genvar h = 0; h < 2; h++) begin : g_half
      localparam int N = h * PerBeat + k;
      assign enables[Bytes*N+:Bytes] = {Bytes{vm || v0[N]}};
      always @(posedge clk) if (cycle == 6 + h) expected[2*W*N+:2*W] <= vd[2*W*N+:2*W] + product;
    end
  end

  // The seven-stage lane returns at 11/12. The output register writes
  // at 12/13, even with zero enables. Check another full read-to-write
  // latency of ten clocks (14 through 23) for late or repeated writes.
  always_comb begin
    if (!rst) begin
      assert (dut.u_mul.sa_valid == (cycle == 6 || cycle == 7));
      if (dut.u_mul.sa_valid) assert (dut.u_mul.sa_sew == Sew);
      assert (dut.mul_ovalid == (cycle == 11 || cycle == 12));
      assert (we == (cycle == 12 || cycle == 13));
      assert (idle == (cycle == 1 || cycle >= 14));
      assert (!sat && !dut.div_launch_valid_q);
      if (dut.mul_ovalid) begin
        assert (dut.wb.vd == (cycle == 11 ? 16 : 17));
        assert (dut.wide_res == (cycle == 11 ? expected[127:0] : expected[255:128]));
      end
      // The last registered address, enables and data hold while idle.
      if (cycle >= 12) begin
        assert (wa == (cycle == 12 ? 16 : 17));
        a_mask : assert (be == (cycle == 12 ? enables[15:0] : enables[31:16]));
        assert (data == (cycle == 12 ? expected[127:0] : expected[255:128]));
      end
    end
  end

  // Witness both complete writes. The vector form must use different
  // adjacent elements of vs1 and return +2 and -2 on the first beat.
  logic low, high, opposite;
  always @(posedge clk) begin
    if (rst) begin
      low <= 0;
      high <= 0;
      opposite <= 0;
    end else begin
      if (cycle == 12 && we && wa == 16 && &be) begin
        low <= 1;
        opposite <= data[2*W-1:0] == (2 * W)'(2) && data[2*W+:2*W] == (2 * W)'(-2);
      end
      if (cycle == 13 && we && wa == 17 && &be) high <= 1;
    end
  end
  always_comb begin
    if (cycle >= 14 && idle && low && high) begin
      c_vwmaccus_vx : cover (!su && vx);
      c_vwmaccsu_vx : cover (su && vx);
      c_vwmaccsu_vv : cover (su && !vx && vs1[W+:W] != vs1[W-1:0] && opposite);
    end
  end
endmodule
