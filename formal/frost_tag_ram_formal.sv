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

/*
 *    Copyright (c) 2026 John Goodacre.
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

// The two RAMs of frost_tag_controller for its proof, in place of
// hw/rtl/lib/ram: the same ports and timing, with arbitrary initial contents
// instead of zeros, and an arbitrary result for a block RAM read of the word
// written in the same cycle, which a block RAM or an SRAM macro does not
// define. The controller must rely on neither.
module sdp_block_ram #(  // verilog_lint: waive module-filename
    parameter int unsigned ADDR_WIDTH = 5,
    parameter int unsigned DATA_WIDTH = 32,
    parameter int unsigned SUPPORT_BULK_CLEAR = 0
) (
    input logic i_clk,
    input logic i_write_enable,
    input logic i_bulk_clear,
    input logic [ADDR_WIDTH-1:0] i_write_address,
    input logic [ADDR_WIDTH-1:0] i_read_address,
    input logic [DATA_WIDTH-1:0] i_write_data,
    output logic [DATA_WIDTH-1:0] o_read_data
);
  logic [DATA_WIDTH-1:0] ram[2**ADDR_WIDTH];
  (* anyseq *) logic [DATA_WIDTH-1:0] f_collision;
  always_ff @(posedge i_clk) begin
    if (i_write_enable) ram[i_write_address] <= i_write_data;
    o_read_data <= (i_write_enable && i_write_address == i_read_address) ? f_collision :
        ram[i_read_address];
  end
endmodule : sdp_block_ram

module sdp_dist_ram #(  // verilog_lint: waive module-filename
    parameter int unsigned ADDR_WIDTH = 5,
    parameter int unsigned DATA_WIDTH = 32
) (
    input logic i_clk,
    input logic i_write_enable,
    input logic [ADDR_WIDTH-1:0] i_write_address,
    input logic [ADDR_WIDTH-1:0] i_read_address,
    input logic [DATA_WIDTH-1:0] i_write_data,
    output logic [DATA_WIDTH-1:0] o_read_data
);
  logic [DATA_WIDTH-1:0] ram[2**ADDR_WIDTH];
  always_ff @(posedge i_clk) if (i_write_enable) ram[i_write_address] <= i_write_data;
  assign o_read_data = ram[i_read_address];
endmodule : sdp_dist_ram
