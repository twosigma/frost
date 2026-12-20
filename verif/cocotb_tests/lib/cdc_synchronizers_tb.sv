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

// Each output slice belongs to one depth. The two-stage reset has no early tap.
module cdc_synchronizers_tb (
    input  logic        i_clk,
    input  logic        i_rst,
    input  logic        i_arst,
    input  logic [ 3:0] i_async,
    output logic [15:0] o_sync,
    output logic [ 3:0] o_rst,
    output logic [ 2:0] o_rst_next
);
  for (genvar i = 0; i < 4; i++) begin : gen_depth
    cdc_sync #(
        .WIDTH(4),
        .STAGES(i + 2),
        .RESET_VALUE(4'b1010)
    ) u_level (
        .i_clk,
        .i_rst,
        .i_async,
        .o_sync(o_sync[4*i+:4])
    );

    if (i == 0) begin : gen_default
      cdc_reset_sync u_reset (
          .i_clk,
          .i_arst,
          .o_rst(o_rst[i]),
          .o_rst_next()
      );
    end else begin : gen_early
      cdc_reset_sync #(
          .STAGES(i + 2)
      ) u_reset (
          .i_clk,
          .i_arst,
          .o_rst(o_rst[i]),
          .o_rst_next(o_rst_next[i-1])
      );
    end
  end
endmodule
