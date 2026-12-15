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

`ifndef SYNTHESIS
`ifndef FORMAL
// At a single-request DMA master a complete line is available from the
// cycle after its command. Observe that command independently of AXI
// handshakes. No second command, AWREADY or WREADY can be a prerequisite.
module axi_source_checker (
    input logic i_clk,
    input logic i_rst,
    input logic i_start,
    input logic i_write,
    input logic [7:0] i_len,
    input logic i_awvalid,
    input logic i_awready,
    input logic i_wvalid,
    input logic i_wready,
    input logic i_arvalid,
    input logic i_arready,
    input logic i_rvalid,
    input logic i_rready
);
  logic armed = 1'b0;
  logic aw_due, ar_due;
  logic [8:0] w_due, r_due;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      armed <= 1'b1;
      aw_due <= 1'b0;
      ar_due <= 1'b0;
      w_due <= 0;
      r_due <= 0;
    end else if (armed) begin
      if ((aw_due && !i_awvalid) || (ar_due && !i_arvalid))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("axi_checker DMA: available address withheld");
      if (w_due != 0 && !i_wvalid)
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("axi_checker DMA: available W withheld with %0d beats due", w_due);
      if (r_due != 0 && i_rvalid && !i_rready)
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("axi_checker DMA: R blocked with %0d beats due", r_due);
      if (i_start) begin
        aw_due <= i_write;
        ar_due <= !i_write;
        w_due <= i_write ? 9'(i_len) + 1'b1 : 9'd0;
        r_due <= i_write ? 9'd0 : 9'(i_len) + 1'b1;
      end else begin
        if (i_awvalid && i_awready) aw_due <= 1'b0;
        if (i_arvalid && i_arready) ar_due <= 1'b0;
        if (i_wvalid && i_wready && w_due != 0) w_due <= w_due - 1'b1;
        if (i_rvalid && i_rready && r_due != 0) r_due <= r_due - 1'b1;
      end
    end
  end
endmodule : axi_source_checker
`endif
`endif
