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

// Arbitrary clock stops and repeated asynchronous requests. The five
// platform controls are independent, including during detection.
module soc_fabric_reset_formal (
    (* gclk *) input logic gclk,
    input logic clk,
    reset_n,
    late,
    ready,
    input logic [4:0] controls
);
  logic mask, transport;
  logic [4:0] pins;
  ddr_axi_isolation dut (
      .i_clk(clk),
      .i_reset_n(reset_n),
      .i_controls(controls),
      .o_mask(mask),
      .o_transport_reset(transport),
      .o_controls(pins)
  );

  // Reference measured in rising edges since the last caught assertion.
  // Also check the overlap budget with a one-edge miss on first capture.
  logic [3:0] age = 0;
  logic [2:0] settled = '1, delayed = '1;
  logic sampled = 0;
  always_ff @(posedge clk or negedge reset_n) begin
    if (!reset_n) begin
      age <= 0;
      sampled <= 0;
    end else begin
      if (age < 12) age <= age + 1'b1;
      if (transport && delayed[2]) sampled <= 1;
    end
  end
  always_ff @(posedge clk) begin
    settled <= {settled[1:0], mask};
    delayed <= {delayed[1:0], mask && !(reset_n && age == 0 && late)};
    if (reset_n) begin
      assert (mask == (age < 5));
      assert (transport == settled[2]);
      if (age == 4) assert (mask && transport && delayed[2]);
      if (age >= 8) assert (!transport && !delayed[2]);
    end
  end

  // Track halves and replies at one reusable ID. The external peer
  // cancels unconditionally. The internal copy may advance until it
  // samples transport reset. No pre-reset ownership may survive reopening.
  logic [2:0] owner = 0, peer = 0;
  wire [2:0] retire = {{2{pins[1] && &peer[2:1]}}, pins[0] && peer[0]};
  always_ff @(posedge clk or negedge reset_n) begin
    if (!reset_n) peer <= 0;
    else peer <= (peer & ~retire) | (pins[4:2] & {3{ready}});
  end
  always_ff @(posedge clk) begin
    if (transport) owner <= 0;
    else owner <= (owner & ~retire) | (controls[4:2] & {3{ready}});
    if (!mask && !transport) begin
      assert (sampled && owner == peer);
      assert (!(retire & ~owner));
    end
  end

  logic past_valid = 0, lost_read = 0;
  logic [4:0] stalled = 0, previous;
  logic old_reset_n, old_clk, old_transport, old_ready, old_read;
  logic [3:0] old_age;
  wire fell = past_valid && old_reset_n && !reset_n;
  wire rose = clk && !old_clk;
  always_ff @(posedge gclk) begin
    past_valid <= 1;
    old_reset_n <= reset_n;
    old_clk <= clk;
    old_transport <= transport;
    old_age <= age;
    old_read <= peer[0];
    old_ready <= ready;
    previous <= pins;
    if (fell) begin
      stalled <= previous & {5{!old_ready}};
      if (old_read) lost_read <= 1;
    end
  end
  always_comb begin
    assert (pins == (mask || transport ? 5'b0 : controls));
    if (!reset_n) assert (mask && pins == 0);
    if (past_valid && !rose) assert (old_transport == transport);
    cover (lost_read && peer[0] && !mask && !transport && pins[0]);
    cover (fell && !rose && !transport && !pins);
    cover (reset_n && age == 3 && !delayed[2] && transport && mask);
    cover (fell && old_age == 6);
  end
  for (genvar i = 0; i < 5; i++) begin : gen_offer
    always_comb cover (stalled[i] && mask && !pins[i] && ready);
  end
endmodule
