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

// Elaborate the same production queue twice. The script shares the inputs
// to the four cones after flattening, keeping their actual LUTs and flops.
module lq_pin_side (
    input logic i_clk,
    input logic i_rst_n,
    input logic i_flush_all
);
  load_queue #(
      .CACHE_NORMAL_MEMORY(1),
      .L0_CACHE_DEPTH(512),
      .L0_STORE_DEFER(1),
      .CACHE_UNCACHED_DATA(0),
      .MEM_RESPONSE_ERRORS(1),
      .ENABLE_SQ_FORWARD_FAST_PATH(1),
      .PROBE_LAUNCH(1)
  ) dut (
      .i_clk,
      .i_rst_n,
      .i_flush_all
  );
endmodule

// Declare the portable side's interface for standalone source elaboration.
// Yosys supplies its implementation from the first, flattened load queue.
(* blackbox *)
module lq_portable (
    input logic i_clk,
    input logic i_rst_n,
    input logic i_flush_all
);
endmodule

module lq_state_pins (
    input logic i_clk,
    input logic i_rst_n,
    input logic i_flush_all,
    input logic [63:0] other_value,
    input logic [63:0] forward_value,
    input logic [63:0] response_value,
    input logic select_forward,
    input logic select_response,
    input logic [10:0] control,
    input logic take,
    input logic [16:0] payload,
    input logic [7:0] launch,
    input logic [7:0] invalidate,
    input logic [7:0] probe,
    input logic [7:0] is_lr,
    input logic launch_conflict
);
  lq_portable p (.*);
  lq_pin_side x (.*);

  // Observation wires connected in lq_state_pins.sby.
  wire [63:0] p_value, x_value;
  wire [10:0] p_control, x_control;
  wire [16:0] p_payload, x_payload;
  wire [15:0] p_flags, x_flags;

  // The portable payload has no reset. Only its first enabled edge
  // establishes a value, including when that edge coincides with reset.
  logic reset_seen = 0;
  logic payload_seen = 0;
  always @(posedge i_clk) begin
    if (!i_rst_n) reset_seen <= 1;
    if (take) payload_seen <= 1;
  end

  always_comb begin
    assert (p_value == x_value);
    if (reset_seen) begin
      assert (p_control == x_control);
      assert (p_flags == x_flags);
    end
    if (payload_seen) assert (p_payload == x_payload);
  end

  // Hold a nonzero SQ index while a probe sets slot 0's invalid bit
  // and a cached launch without a fill conflict clears slot 1's sticky bit
  // on the same edge.
  logic collision = 0;
  always @(posedge i_clk) begin
    collision <= reset_seen && i_rst_n && !i_flush_all && payload_seen && !take &&
        p_control[0] && p_payload[2:0] != 0 && p_flags[1:0] == 2'b10 &&
        launch == 8'h02 && probe == 8'h01 && invalidate == 0 && !launch_conflict;
    cover (collision && p_flags[1:0] == 2'b01);
  end

  // A cached launch with a fill conflict sets its slot's invalid bit
  // instead of clearing it, with no probe or invalidation on the same edge.
  logic seeded = 0;
  always @(posedge i_clk) begin
    seeded <= reset_seen && i_rst_n && !i_flush_all && p_flags[1:0] == 2'b00 &&
        launch == 8'h02 && probe == 0 && invalidate == 0 && launch_conflict;
    cover (seeded && p_flags[1:0] == 2'b10);
  end
endmodule
