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
// One single-beat write on S01. Cocotb controls start and the slave.
// Give the model asynchronous assertion so it can drop both VALIDs even
// with its clock stopped, provided the board actually resets the loader.
module jtag_write_model (
    input logic clk,
    input logic aresetn
);
  logic start, awready, wready, bvalid;
  logic busy, awvalid, wvalid, bready;
  wire [31:0] awaddr = 32'h40;
  wire [31:0] wdata = 32'h12345678;
  wire [ 3:0] wstrb = '1;

  assign bready = busy && !awvalid && !wvalid;
  always_ff @(posedge clk or negedge aresetn) begin
    if (!aresetn) begin
      busy <= 1'b0;
      awvalid <= 1'b0;
      wvalid <= 1'b0;
    end else if (!busy && start) begin
      busy <= 1'b1;
      awvalid <= 1'b1;
      wvalid <= 1'b1;
    end else begin
      if (awready) awvalid <= 1'b0;
      if (wready) wvalid <= 1'b0;
      if (bready && bvalid) busy <= 1'b0;
    end
  end
endmodule
