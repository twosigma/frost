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
    input logic pbmt_io,
    input logic [63:0] address,
    input logic [2:0] copy_take,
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
  wire p_pbmt_io, x_pbmt_io;
  wire [63:0] p_address, x_address;
  localparam int CopyWidth = riscv_pkg::PhysAddrBits - 3;
  wire [3*CopyWidth-1:0] p_copies, x_copies;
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

  // Check the shared pin connections as well as agreement between the DUTs.
  // Both selects may be high. Give each priority case distinct data.
  logic [63:0] selected;
  always_comb begin
    selected = other_value;
    if (select_forward) selected = forward_value;
    if (select_response) selected = response_value;
    assert (p_value == selected);
  end
  for (genvar row = 0; row < 4; row++) begin : gen_select
    always_comb begin
      cover ({select_response, select_forward} == 2'(row) && other_value != response_value &&
             other_value != forward_value && forward_value != response_value &&
             p_value == selected && x_value == selected);
    end
  end

  // Control is defined after any edge. Sticky flags need a reset. The
  // payload and each address replica instead need their own first write.
  logic past_valid = 0;
  logic [10:0] expected_control;
  logic [7:0] expected_inval, expected_suppress;
  logic [$bits({address, pbmt_io, payload})-1:0] expected_payload;
  always @(posedge i_clk) begin
    past_valid <= 1;
    if (!i_rst_n || i_flush_all) expected_control <= '0;
    else expected_control <= control;
    if (!i_rst_n) begin
      expected_inval <= '0;
      expected_suppress <= '0;
    end else begin
      expected_inval <= (launch & {8{launch_conflict}}) |
          (~launch & (expected_inval | invalidate | probe));
      expected_suppress <= ~launch & (expected_suppress | (probe & is_lr));
    end
    if (take) expected_payload <= {address, pbmt_io, payload};
  end
  always_comb begin
    if (past_valid) assert (p_control == expected_control && x_control == expected_control);
    if (reset_seen) assert (p_flags == {expected_suppress, expected_inval});
    if (payload_seen) begin
      assert ({p_address, p_pbmt_io, p_payload} == expected_payload);
      assert ({x_address, x_pbmt_io} == {p_address, p_pbmt_io});
    end
  end

  // Exercise each copy in isolation. A capture on a different enable must
  // leave this copy unchanged even when the incoming address differs.
  for (genvar n = 0; n < 3; n++) begin : gen_copy
    logic seen = 0;
    logic [CopyWidth-1:0] expected;
    wire [CopyWidth-1:0] portable = p_copies[n*CopyWidth+:CopyWidth];
    wire [CopyWidth-1:0] primitive_q = x_copies[n*CopyWidth+:CopyWidth];
    wire matches_copy = seen && portable == expected && primitive_q == expected;
    always @(posedge i_clk) begin
      if (copy_take[n]) begin
        seen <= 1;
        expected <= address[3+:CopyWidth];
      end
      cover (matches_copy && portable != 0 && $past(!take && copy_take == (3'b001 << n)));
      cover (matches_copy && portable != p_address[3+:CopyWidth] && $past(take && !copy_take[n]));
    end
    always_comb begin
      if (seen) assert (portable == expected && primitive_q == expected);
    end
  end

  wire control_clear = reset_seen && p_control == 0 && x_control == 0;
  wire payload_matches = payload_seen && {p_address, p_pbmt_io, p_payload} == expected_payload &&
      {x_address, x_pbmt_io, x_payload} == expected_payload;
  wire payload_changes = p_address != address && p_payload != payload && p_pbmt_io != pbmt_io;
  always @(posedge i_clk) begin
    cover (control_clear && $past(i_rst_n && i_flush_all && p_control != 0 && control != 0));
    cover (control_clear && p_flags == 0 && x_flags == 0 && $past(
        reset_seen && !i_rst_n && p_flags != 0 && p_control != 0
    ));
    cover (reset_seen && p_control == '1 && x_control == '1 &&
           p_flags[8] && p_flags[0] && x_flags == p_flags);
    cover (reset_seen && !p_flags[8] && !p_flags[0] && x_flags == p_flags && $past(
        reset_seen && i_rst_n && p_flags[8] && launch[0] && !launch_conflict
    ));
    cover (payload_matches && p_pbmt_io && p_address != 0 && p_payload != 0 && $past(
        take && i_rst_n && !i_flush_all
    ));
    cover (payload_matches && $past(payload_seen && !take && i_flush_all && payload_changes));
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
