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

// Port-level checks of the paired fabric and owner resets at the DMA crossing.
// The owner input represents the union of non-fabric reset requests. The
// equal-length pair chains and samplers distribute over that OR.
module cdc_reset_hold_formal #(
    parameter bit COVER_MODE = 0
) (
    (* gclk *) input logic gclk,
    input logic [1:0] i_clk,
    input logic i_por,
    input logic i_fabric,
    input logic i_owner
);
  logic started_q = 0;
  logic [7:0] tick_q = 0;
  always_ff @(posedge gclk) begin
    started_q <= 1;
    tick_q <= tick_q + 1;
  end

  // In the witness, first stop domain one for six domain-zero edges.
  // Then swap the clocks. Inject fabric loss as the acknowledgement
  // crosses the first return synchronizer. Safety has free clocks,
  // including coincident edges and arbitrarily long pauses.
  wire [1:0] pause_clock = {tick_q >= 40 && tick_q < 52, tick_q >= 52 && tick_q < 64};
  wire [1:0] clk = COVER_MODE ? {2{tick_q[0]}} & ~pause_clock : i_clk;
  wire por = !started_q || (COVER_MODE ? tick_q < 2 : i_por);
  wire [1:0] returning;
  logic fired_q = 0;
  wire inject = tick_q >= 64 && returning[0] && !fired_q;
  always_ff @(posedge gclk) if (inject) fired_q <= 1;
  wire fabric_request = !started_q || (COVER_MODE ? tick_q < 2 || inject : i_fabric);
  wire owner_request = !started_q || (COVER_MODE ? tick_q == 40 : i_owner);
  wire [1:0] fabric_pair, owner_pair;
  cdc_reset_pair #(
      .STAGES(5)
  ) fabric_reset (
      .i_arst(fabric_request),
      .i_a_clk(clk[0]),
      .i_b_clk(clk[1]),
      .o_a_rst(fabric_pair[0]),
      .o_b_rst(fabric_pair[1]),
      .o_a_rst_next(),
      .o_b_rst_next()
  );
  cdc_reset_pair #(
      .STAGES(5)
  ) owner_reset (
      .i_arst(owner_request),
      .i_a_clk(clk[0]),
      .i_b_clk(clk[1]),
      .o_a_rst(owner_pair[0]),
      .o_b_rst(owner_pair[1]),
      .o_a_rst_next(),
      .o_b_rst_next()
  );

  wire [1:0] preset, fabric_hold, owner_hold, local_requests;
  logic [1:0] fabric, owner;
  for (genvar n = 0; n < 2; n++) begin : gen_domain
    cdc_reset_sync power_on (
        .i_clk(clk[n]),
        .i_arst(por),
        .o_rst(preset[n]),
        .o_rst_next()
    );
    logic [1:0] fabric_samples, owner_samples;
    assign local_requests[n] = fabric_samples[1] || owner_samples[1];
    wire fabric_next = fabric_samples[1] || fabric_hold[n];
    always_ff @(posedge clk[n] or posedge preset[n]) begin
      if (preset[n]) begin
        fabric_samples <= '1;
        owner_samples <= '1;
        fabric[n] <= 1;
        owner[n] <= 1;
      end else begin
        fabric_samples <= {fabric_samples[0], fabric_pair[n]};
        owner_samples <= {owner_samples[0], owner_pair[n]};
        fabric[n] <= fabric_next;
        owner[n] <= fabric_next || owner_samples[1] || owner_hold[n];
      end
    end
    cdc_reset_hold fabric_link (
        .i_src_clk(clk[n]),
        .i_dst_clk(clk[1-n]),
        .i_src_rst(fabric[n]),
        .i_dst_rst(fabric[1-n]),
        .i_por_src(preset[n]),
        .i_por_dst(preset[1-n]),
        .o_hold(fabric_hold[n])
    );
    cdc_reset_hold owner_link (
        .i_src_clk(clk[n]),
        .i_dst_clk(clk[1-n]),
        .i_src_rst(owner[n]),
        .i_dst_rst(owner[1-n]),
        .i_por_src(preset[n]),
        .i_por_dst(preset[1-n]),
        .o_hold(owner_hold[n])
    );
    assign returning[n] = owner_link.ack_sync_q[0] != owner_link.ack_sync_q[1];
  end

  logic [1:0] prev_clk_q = 0;
  wire  [1:0] rose = clk & ~prev_clk_q;
  always_ff @(posedge gclk) prev_clk_q <= clk;

  // Count an opportunity only after both clocks have advanced. A faster
  // side cannot buy credit for later pauses. Allow five for each pair
  // chain, three for local sampling and registration, then the handshake.
  logic [ 1:0] advanced_q = 0;
  logic [13:0] turns_q = 0;
  always_ff @(posedge gclk) begin
    if (por || fabric_request || owner_request) begin
      advanced_q <= 0;
      turns_q <= 0;
    end else if (&(advanced_q | rose)) begin
      advanced_q <= 0;
      turns_q <= {turns_q[12:0], 1'b1};
    end else advanced_q <= advanced_q | rose;
  end
  wire released = !(|{fabric, owner, fabric_hold, owner_hold});
  always_comb begin
    if (started_q && !por) begin
      p_owner_covers_fabric : assert ((fabric & ~owner) == 0);
      p_no_late_hold : assert (!(|(owner_hold & ~owner)) && !(|(fabric_hold & ~fabric)));
      if (!fabric_request && !owner_request) begin
        if (turns_q[2]) p_presets_clear : assert (preset == 0);
        if (turns_q[10]) p_pairs_clear : assert ({owner_pair, fabric_pair} == 0);
        if (turns_q[13]) p_requests_clear : assert (local_requests == 0);
      end
    end
  end

  // Start a new obligation on each source reset, in each direction.
  // Acknowledgement of an earlier reset cannot satisfy the next one.
  // Use sampled pins and edges, independent of the implementation toggles.
  for (genvar n = 0; n < 4; n++) begin : gen_window
    localparam int Side = n % 2;
    wire [1:0] pins = n < 2 ? fabric : owner;
    wire held = n < 2 ? fabric_hold[Side] : owner_hold[Side];
    logic [1:0] prev_q = 0;
    // Count a fresh service window from the start of each hold. The peer
    // can be in power-on reset. Allow seven peer edges for observation,
    // synchronization and acknowledgement, then three source edges for
    // the return. Neither counter can spend edges that predate the hold.
    logic [6:0] peer_q = 0;
    logic [2:0] return_q = 0;
    logic prev_held_q = 0, requested_q = 0, sampled_q = 0;
    always_ff @(posedge gclk) begin
      if (por || !held) begin
        peer_q   <= 0;
        return_q <= 0;
      end else if (prev_held_q) begin
        if (rose[1-Side]) peer_q <= {peer_q[5:0], 1'b1};
        if (peer_q[6] && rose[Side]) return_q <= {return_q[1:0], 1'b1};
      end
    end
    always_ff @(posedge gclk) begin
      prev_q <= pins;
      prev_held_q <= held;
      if (por || !pins[Side]) begin
        requested_q <= 0;
        sampled_q   <= 0;
      end else begin
        if (held) requested_q <= 1;
        if (prev_held_q && (&prev_q) && rose[1-Side]) sampled_q <= 1;
      end
    end
    always_comb begin
      if (started_q && !por) begin
        p_release_after_service : assert (!return_q[2] || !held);
        if (prev_held_q && !held) p_current_overlap : assert (sampled_q);
        if (prev_q[Side] && !pins[Side])
          p_fresh_handshake : assert (requested_q && sampled_q && rose[Side]);
      end
    end
  end

  if (COVER_MODE) begin : gen_witness
    logic live_q = 0, first_q = 0, second_q = 0, loss_q = 0, paired_q = 0;
    always_ff @(posedge gclk) begin
      if (released && owner_request) live_q <= 1;
      if (live_q && pause_clock[1] && owner_hold[0] && !owner[1]) first_q <= 1;
      if (first_q && pause_clock[0] && (&owner_hold)) second_q <= 1;
      if (second_q && returning[0] && fabric_request) loss_q <= 1;
      if (loss_q && (&fabric_hold) && (&owner)) paired_q <= 1;
    end
    always_comb begin
      c_restart : cover (paired_q && released && !por);
    end
  end
endmodule
