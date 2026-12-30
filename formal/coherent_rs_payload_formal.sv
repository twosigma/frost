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

module coherent_rs_payload_formal #(
    parameter int unsigned ADDR_WIDTH = 4,
`ifdef FROST_RVY
    parameter int unsigned DATA_WIDTH = riscv_pkg::ValW,
`else
    parameter int unsigned DATA_WIDTH = 7,
`endif
    localparam int unsigned DEPTH = 1 << ADDR_WIDTH
) (
    input logic i_clk,
    input logic [1:0] i_write_enable,
    input logic [1:0][ADDR_WIDTH-1:0] i_write_address,
    input logic [1:0][DATA_WIDTH-1:0] i_write_data
);
  for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_read
    logic [DATA_WIDTH-1:0] payload, reference_payload;
    coherent_rs_payload_store #(
        .ADDR_WIDTH(ADDR_WIDTH),
        .DATA_WIDTH(DATA_WIDTH)
    ) dut (
        .i_clk,
        .i_write_enable,
        .i_write_address,
        .i_write_data,
        .i_read_onehot(DEPTH'(1) << entry),
        .o_read_data  (payload)
    );
    mwp_dist_ram #(
        .ADDR_WIDTH(ADDR_WIDTH),
        .DATA_WIDTH(DATA_WIDTH),
        .NUM_WRITE_PORTS(2)
    ) reference_store (
        .i_clk,
        .i_write_enable,
        .i_write_address,
        .i_write_data,
        .i_read_address(ADDR_WIDTH'(entry)),
        .o_read_data(reference_payload)
    );
    always_comb assert (payload == reference_payload);
  end
endmodule
