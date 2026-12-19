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

// Track one arbitrary row. Neither address port is constrained, so a read
// may move away from the watched row and come back after any number of writes.
module sdp_dist_ram_formal #(
    parameter int unsigned ADDR_WIDTH = 5,
    parameter int unsigned DATA_WIDTH = 32
) (
    input logic                  i_clk,
    input logic                  i_write_enable,
    input logic [ADDR_WIDTH-1:0] i_write_address,
    input logic [ADDR_WIDTH-1:0] i_read_address,
    input logic [DATA_WIDTH-1:0] i_write_data,
    input logic [ADDR_WIDTH-1:0] i_watch
);
  logic [DATA_WIDTH-1:0] read_data;
  sdp_dist_ram #(
      .ADDR_WIDTH(ADDR_WIDTH),
      .DATA_WIDTH(DATA_WIDTH)
  ) dut (
      .i_clk,
      .i_write_enable,
      .i_write_address,
      .i_read_address,
      .i_write_data,
      .o_read_data(read_data)
  );

  // Use the first frame's free choice permanently, including that frame.
  logic started = 1'b0;
  logic [ADDR_WIDTH-1:0] watch_q;
  wire [ADDR_WIDTH-1:0] watch = started ? watch_q : i_watch;
  logic [DATA_WIDTH-1:0] expected = '0;
  wire selected = i_read_address == watch;
  wire targeted = i_write_address == watch;
  always_ff @(posedge i_clk) begin
    started <= 1'b1;
    if (!started) watch_q <= i_watch;
    if (i_write_enable && targeted) expected <= i_write_data;
  end

  // The storage invariant carries induction through cycles with a different
  // read address. Only the sampled write inputs determine the expected word.
  always_comb begin
    p_storage : assert (dut.ram[watch] == expected);
    p_read : assert (!selected || read_data == expected);
  end

  // Witness an overwrite with the old value on the port at the write edge,
  // a rejected overwrite, and a return after writing a different row.
  logic overwrite = 1'b0;
  logic disabled = 1'b0;
  logic elsewhere = 1'b0;
  always_ff @(posedge i_clk) begin
    overwrite <= selected && targeted && i_write_enable && expected != '0 &&
        i_write_data != expected && read_data == expected;
    disabled <= selected && targeted && !i_write_enable && expected != '0 &&
        i_write_data != expected;
    elsewhere <= !selected && !targeted && i_write_enable && expected != '0 &&
        i_write_data != expected;
    c_update : cover (overwrite && selected && read_data == expected);
    c_disabled : cover (disabled && selected && read_data == expected);
    c_return : cover (elsewhere && selected && read_data == expected);
  end
endmodule
