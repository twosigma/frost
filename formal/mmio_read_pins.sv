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

// Keep the response registers from soc_top. Neither the peripheral mux nor
// the reset synchronizer constrains the inputs to the comparison.
module mmio_read_side (
    input logic i_clk
);
  soc_top #(
      .ENABLE_CACHED_TIER(0),
      .USE_BEHAVIORAL_DDR(0)
  ) dut (
      .i_clk
  );
endmodule

// Replaced by the flattened portable instance in the proof.
(* blackbox *)
module mmio_read_portable (
    input logic i_clk
);
endmodule

module mmio_read_pins (
    input logic i_clk,
    input logic rst_core,
    input logic capture,
    input logic load_valid,
    input logic [63:0] data
);
  mmio_read_portable p (.i_clk);
  mmio_read_side x (.i_clk);
  wire [63:0] p_data, x_data;
  wire p_valid, x_valid;

  // Only capture writes data, even across reset. Check the storage contract
  // from the first write and the separate response contract from the first
  // edge that determines validity independently of its initial value.
  logic written = 0;
  logic valid_known = 0;
  logic [63:0] expected;
  logic valid;
  always @(posedge i_clk) begin
    if (capture) begin
      written  <= 1;
      expected <= data;
    end
    if (rst_core || capture || !load_valid) valid_known <= 1;
    if (rst_core) valid <= 0;
    else valid <= capture || (valid && load_valid);
  end
  always_comb begin
    if (valid_known) begin
      assert (p_valid == valid && x_valid == valid);
      if (valid) assert (written);
    end
    if (written) begin
      assert (p_data == expected);
      assert (x_data == p_data);
    end
  end

  // Capture, stall with changing input, replace, release, and exercise
  // both values of CE during reset. Inspect the state after each edge.
  wire data_matches = written && p_data == expected && x_data == expected;
  wire response = valid_known && valid && p_valid && x_valid && data_matches;
  wire cleared = valid_known && !valid && !p_valid && !x_valid && data_matches;
  always @(posedge i_clk) begin
    cover (response && p_data != 0 && $past(capture));
    cover (response && $past(response && !capture && data != p_data));
    cover (response && $past(response && capture && data != p_data));
    cover (cleared && $past(response && !rst_core && !load_valid && !capture));
    cover (cleared && p_data != 0 && $past(rst_core && capture));
    cover (cleared && p_data != 0 && $past(response && rst_core && !capture));
  end
endmodule
