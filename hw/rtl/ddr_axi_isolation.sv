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

// Hardware DDR cancellation boundary. The interconnect cancels accepted
// halves and suppresses old responses before the first new transaction.
// SYSRESET, debug reset and programming holds must leave this path live.
module ddr_axi_isolation #(
    parameter bit BEHAVIORAL = 0,
    parameter bit SPLIT = 0
) (
    input logic i_clk,
    input logic i_reset_n,
    input logic [4:0] i_controls,  // AWVALID, WVALID, ARVALID, BREADY, RREADY
    output logic o_mask,
    output logic o_transport_reset,
    output logic [4:0] o_controls
);
  if (BEHAVIORAL) begin : gen_model
    // soc_top uses its system reset for behavioral transport.
    assign o_transport_reset = 1'b0;
    assign o_mask = 1'b0;
    assign o_controls = i_controls;
  end else begin : gen_hardware
    // In common mode even a late first sample sets distribution by E4.
    // The mask remains asserted at E5 when transport samples reset.
    localparam int unsigned Stages = SPLIT ? 3 : 4;
    /* verilator lint_off PROCASSINIT */
    (* ASYNC_REG = "TRUE", SHREG_EXTRACT = "NO" *) logic [Stages-1:0] release_q = '0;
    (* DONT_TOUCH = "TRUE" *) logic mask_q = 1'b1;
    /* verilator lint_on PROCASSINIT */
    always_ff @(posedge i_clk or negedge i_reset_n) begin
      if (!i_reset_n) begin
        release_q <= '0;
        mask_q <= 1'b1;
      end else begin
        release_q <= {release_q[Stages-2:0], 1'b1};
        mask_q <= !release_q[Stages-1];
      end
    end
    assign o_mask = mask_q;
    if (SPLIT) begin : gen_split
      // The split platform has its own asynchronous catcher.
      assign o_transport_reset = mask_q;
      assign o_controls = i_controls & {5{!mask_q}};
    end else begin : gen_common
      // Clock-only assertion and release. Only the distribution flop may
      // replicate. Nothing between the two resolving stages may fan out.
      /* verilator lint_off PROCASSINIT */
      (* ASYNC_REG = "TRUE", SHREG_EXTRACT = "NO", DONT_TOUCH = "TRUE" *)
      logic [1:0] sample_q = '1;
      (* MAX_FANOUT = 256 *) logic distribution_q = 1'b1;
      /* verilator lint_on PROCASSINIT */
      always_ff @(posedge i_clk) begin
        sample_q <= {sample_q[0], mask_q};
        distribution_q <= sample_q[1];
      end
      assign o_transport_reset = distribution_q;
      assign o_controls = i_controls & {5{!mask_q && !distribution_q}};
    end
  end
endmodule
