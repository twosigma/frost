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

// A single accepted standalone transaction. The CPU independently traps
// attempts with nonzero vstart. Witness is for covers on the pre-fix RTL.
module vec_scalar_insert_vstart_formal #(
    parameter bit FP = 0,
    parameter bit Witness = 0
) (
    input logic clk,
    input logic [1:0] sew,
    input logic [15:0] start,
    vl,
    input logic [63:0] scalar
);
  logic [5:0] cycle = 0;
  // Hold the symbolic transaction across all phases, including retirement.
  // read_slang leaves undriven anyconst wires free to change each cycle.
  always @(posedge clk) if (cycle != 0) assume ($stable({sew, start, vl}));

  wire rst = cycle == 0;
  wire issue = cycle == 1;
  wire insert = start == 0 && vl != 0;
  // Only the issue payload is architectural. Later scalar inputs can
  // change freely. A malformed narrow FP box contributes a canonical NaN.
  logic [63:0] issued;
  always @(posedge clk) if (issue) issued <= scalar;
  wire [63:0] element = (FP && sew == 1 && !(&issued[63:16])) ? 64'h7e00 :
      (FP && sew == 2 && !(&issued[63:32])) ? 64'h7fc00000 : issued;
  wire [4:0] vd = FP ? 8 : 16;
  wire [15:0] be = (16'd1 << (1 << sew)) - 1;
  wire [127:0] old = FP ? {4{32'd7}} : {2{64'haaaaaaaaaaaaaaaa}};
  logic [127:0] image, data, expected;
  logic [3:0][4:0] addr;
  logic [3:0][127:0] rd, pipe;
  logic idle, ready, we, effect, finish, done;
  logic [ 4:0] wa;
  logic [15:0] enable;
  logic left, wrote, finished, completed;
  if (FP) begin : g_fp
    vec_fp_exec #(
        .VLEN(128),
        .VRF_REG_DATA(1)
    ) dut (
        .i_clk(clk),
        .i_rst(rst),
        .i_valid(issue),
        .i_prepare(1'b0),
        .i_insn(32'h42055457),
        .i_sew(sew),
        .i_vstart(start),
        .i_vl(vl),
        .i_scalar(scalar),
        .i_frm(0),
        .i_rw_mask(32'h100),
        .i_wr_mask(32'h100),
        .o_ready(ready),
        .o_raddr(addr),
        .i_rdata(rd),
        .o_idle(idle),
        .o_flags_valid(effect),
        .o_we(we),
        .o_waddr(wa),
        .o_wdata(data),
        .o_wbe(enable)
    );
    assign finish = dut.producer_finish;
    assign done   = dut.context_done;
    always @(posedge clk)
      if (!rst) begin
        if (dut.context_flags_valid) assert (dut.context_flags == 0);
        assert (dut.o_pmu_fp == (insert && cycle == 4));
        if (cycle == 3) begin
          assert (dut.scalar_move && dut.idx_q == 0);
          assert (dut.state == (dut.idx_done_q ? 4 : 12));
          assert (dut.idx_done_q == (dut.idx_q >= dut.limit_q));
        end
        assert (finish == ((cycle == 3 && dut.idx_done_q) || (cycle == 4 && !dut.idx_done_q)));
      end
  end else begin : g_int
    vec_int_exec #(
        .VLEN(128)
    ) dut (
        .i_clk(clk),
        .i_rst(rst),
        .i_valid(issue),
        .i_insn(32'h42056857),
        .i_sew(sew),
        .i_lmul(0),
        .i_vstart(start),
        .i_vl(vl),
        .i_scalar(scalar),
        .i_vxrm(0),
        .o_raddr(addr),
        .i_rdata(rd),
        .o_idle(idle),
        .o_sat(effect),
        .o_we(we),
        .o_waddr(wa),
        .o_wdata(data),
        .o_wbe(enable)
    );
    assign ready  = idle;
    assign finish = dut.state == 1;
    assign done   = left && idle && !completed;
    always @(posedge clk)
      if (!rst) begin
        assert (finish == (cycle == 2));
        assert (dut.o_finishing == we);
        assert (!dut.o_pmu_iter);
        if (cycle == 3) assert (we == $past(dut.o_pmu_integer));
        if (cycle != 2) assert (!dut.o_pmu_integer);
      end
  end
  always_comb begin
    expected = old;
    for (int b = 0; b < 8; b++) if (insert && be[b]) expected[b*8+:8] = element[b*8+:8];
  end
  always @(posedge clk) begin
    assume (!FP || sew >= 1);
    assume (vl <= (16 >> sew));
    if (cycle < 33) cycle <= cycle + 1;
    for (int p = 0; p < 4; p++) begin
      pipe[p] <= addr[p] == vd ? image : '0;
      rd[p]   <= pipe[p];
    end
    if (rst) begin
      image <= old;
      {left, wrote, finished, completed} <= '0;
    end else begin
      if (issue) assert (idle && ready);
      assert (!effect);
      if (!idle) left <= 1;
      if (finish) finished <= 1;
      if (we) begin
        assert (cycle == (FP ? 4 : 3));
        assert (!wrote && wa == vd && enable == be);
        if (!Witness) assert (insert);
        for (int b = 0; b < 8; b++)
        if (enable[b]) begin
          assert (data[b*8+:8] == element[b*8+:8]);
          image[b*8+:8] <= data[b*8+:8];
        end
        wrote <= 1;
      end
      if (done) begin
        assert (left && finished && !completed);
        if (!Witness) assert (wrote == insert && image == expected);
        completed <= 1;
      end
      if (cycle >= (FP ? 8 : 5)) assert (completed && idle);
      cover (issue && ready);
      cover (done && wrote && start == 0 && vl == 2);
      cover (done && !wrote && start == 0 && vl == 0);
      cover (done && !wrote && start == vl && vl == 1);
      cover (done && !wrote && start == vl && vl == 2);
      cover (done && !wrote && start == 3 && vl == 2);
      cover (done && !wrote && start == 1 && vl == 0);
      cover (done && !wrote && start == 16'hffff);
      cover (done && wrote == Witness && start == 1 && vl == 2 && sew == (FP ? 2 : 3));
    end
  end
endmodule
