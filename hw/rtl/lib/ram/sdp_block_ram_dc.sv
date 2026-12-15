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
 * Dual-clock simple dual-port block RAM for clock domain crossing.
 * Writes are synchronous to i_write_clock. The read output is registered on
 * i_read_clock, so a read costs one cycle. That register is also what makes
 * the array infer block RAM. The array is zeroed at time 0 for simulation.
 *
 * This is storage with no synchronization of its own. Its users, dc_fifo and
 * async_fifo, make the crossing safe with their pointer synchronizers.
 *
 * The ASIC flow defines FROST_SRAM_MACROS and keeps the array in
 * frost_sram_1w1r (asic/sram), in SRAM macros or flip-flops, with no
 * initial contents. A macro completes a write half a write-clock period
 * after its edge. When the write edge aligns with a rising read-clock edge,
 * as it does with frost's related clocks on the UART receive path, the
 * margin from pointer launch to read is at least two and a half read-clock
 * periods. That covers a write-clock period under five read-clock periods.
 * Users large enough for macros include the NIC's FIFOs, which cross
 * between clocks a factor of two apart, and both UART FIFOs in frost-top
 * simulations of the macros. The transmit FIFO is written on i_clk and
 * read on i_clk_div4. The receive FIFO is written on i_clk_div4 and read on
 * i_clk.
 */
module sdp_block_ram_dc #(
    parameter int unsigned ADDR_WIDTH = 5,  // Address width in bits
    parameter int unsigned DATA_WIDTH = 32  // Data width in bits
) (
    input logic i_write_clock,  // Clock domain for write port
    input logic i_read_clock,  // Clock domain for read port
    input logic i_write_enable,
    input logic [ADDR_WIDTH-1:0] i_write_address,
    input logic [ADDR_WIDTH-1:0] i_read_address,
    input logic [DATA_WIDTH-1:0] i_write_data,
    output logic [DATA_WIDTH-1:0] o_read_data
);

  localparam int unsigned RamDepth = 2 ** ADDR_WIDTH;
`ifdef FROST_SRAM_MACROS
  frost_sram_1w1r #(
      .ADDR_WIDTH  (ADDR_WIDTH),
      .DATA_WIDTH  (DATA_WIDTH),
      .COMMON_CLOCK(1'b0)
  ) u_sram (
      .i_write_clock(i_write_clock),
      .i_bulk_clear (1'b0),
      .i_write_mask (i_write_enable),
      .i_write_address,
      .i_write_data,
      .i_read_clock (i_read_clock),
      .i_read_enable(1'b1),
      .i_read_address,
      .o_read_data
  );
`else
  (* ram_style = "block" *) logic [DATA_WIDTH-1:0] ram[RamDepth];

`ifdef FROST_RANDOM_START
  initial begin
    for (int row = 0; row < RamDepth; row++)
    for (int chunk = 0; chunk < (DATA_WIDTH + 31) / 32; chunk++)
    ram[row] = (ram[row] << 32) | DATA_WIDTH'($urandom);
  end
`else
  initial for (int i = 0; i < RamDepth; ++i) ram[i] = '0;
`endif

  always_ff @(posedge i_write_clock) if (i_write_enable) ram[i_write_address] <= i_write_data;

  always_ff @(posedge i_read_clock) o_read_data <= ram[i_read_address];
`endif

endmodule : sdp_block_ram_dc
