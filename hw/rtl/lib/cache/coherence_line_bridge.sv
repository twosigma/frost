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
`include "coherence_types.svh"
// A line request owns its identity until the home releases its completion.
module coherence_line_bridge #(
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned ID_BITS = 3,
    parameter int unsigned SOURCE = 0,
    parameter int unsigned PORT_CLASS = 1,
    parameter int unsigned SLOT = 0,
    parameter bit EARLY_RESPONSE = 1'b0,
    parameter bit CLEAN = 1'b0
) (
`ifdef COH_MAINT_OWNED
    input logic [63:0] i_maint_grant_image,
    output logic [63:0] o_maint_response_image,
    output logic [2:0] o_maint_phase,
    output logic [ADDR_WIDTH-1:0] o_maint_address,
    output logic [ID_BITS-1:0] o_maint_id,
`endif
    input logic i_clk,
    input logic i_rst,
    input logic i_fatal_stop,
    input logic i_req_valid,
    output logic o_req_ready,
    input logic i_req_write,
    input logic [ADDR_WIDTH-1:0] i_req_addr,
    input logic [255:0] i_req_data,
    input logic [31:0] i_req_mask,
    input logic [ID_BITS-1:0] i_req_id,
    input logic i_req_non_alloc = 1'b0,
    output logic o_resp_valid,
    output logic [255:0] o_resp_data,
    output logic [ID_BITS-1:0] o_resp_id,
    output logic o_resp_error,
    output logic o_clean_valid,
    output logic [ADDR_WIDTH-1:0] o_clean_addr,
    input logic i_clean_done,
    output logic o_d_valid,
    input logic i_d_ready,
    output logic [ADDR_WIDTH+coherence_pkg::ChDBits-1:0] o_d,
    input logic i_g_valid,
    output logic o_g_ready,
    input logic [ADDR_WIDTH+coherence_pkg::ChGBits-1:0] i_g,
    output logic o_c_valid,
    input logic i_c_ready,
    output logic [ADDR_WIDTH+coherence_pkg::ChCBits-1:0] o_c,
    input logic i_u_valid,
    output logic o_u_ready,
    input logic [ADDR_WIDTH+coherence_pkg::ChUBits-1:0] i_u
);
`ifndef SYNTHESIS
  // Registers power up arbitrary and the reset can reach this module a few
  // cycles after the first edge, so the simulation checks begin at the first
  // reset.
`ifdef FORMAL
  // Formal tasks start from a reset or from an induction state; the checks
  // apply in both.
  wire sim_reset_seen_q = 1'b1;
`else
  logic sim_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) sim_reset_seen_q <= 1'b1;
`endif
`endif
  `FROST_COHERENCE_TYPES(ADDR_WIDTH)
  wire [3:0] request_slot = SOURCE == 2 ? 4'(i_req_id) : 4'(SLOT);
  typedef enum logic [2:0] {
    Idle,
    Clean,
    Demand,
    Grant,
    Complete,
    Release
  } phase_t;
  phase_t phase_q;
  coh_d_t demand_q;
  coh_g_t grant_in, grant_q;
  coh_c_t completion;
  coh_u_t release_in;
  logic [ID_BITS-1:0] id_q;
  assign grant_in = i_g;
  assign release_in = i_u;
  assign o_req_ready = !i_fatal_stop && phase_q == Idle;
  assign o_clean_valid = phase_q == Clean;
  assign o_clean_addr = demand_q.addr;
  assign o_d_valid = phase_q == Demand;
  assign o_d = demand_q;
  // The home preserves one live request per q and returns its address in G.
  assign o_g_ready = phase_q == Grant && grant_in.q == demand_q.q &&
      (EARLY_RESPONSE || grant_in.addr == demand_q.addr);
  assign completion = {
    demand_q.q,
    grant_q.tid,
    demand_q.addr,
    grant_q.error ? coherence_pkg::Error : coherence_pkg::Consumed,
    1'b1
  };
  assign o_c_valid = phase_q == Complete;
  assign o_c = completion;
  assign o_u_ready = phase_q == Release && release_in.q == demand_q.q &&
      release_in.tid == grant_q.tid && release_in.addr == demand_q.addr;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      phase_q <= Idle;
      demand_q <= '0;
      grant_q <= '0;
      id_q <= '0;
      o_resp_valid <= 1'b0;
      o_resp_id <= '0;
      o_resp_data <= '0;
      o_resp_error <= 1'b0;
    end else begin
      o_resp_valid <= 1'b0;
      case (phase_q)
        Idle:
        if (i_req_valid && o_req_ready) begin
          demand_q <= '0;
          demand_q.opcode <= SOURCE == 2 ?
              (i_req_write ? coherence_pkg::DMAWrite : coherence_pkg::DMARead) :
              (PORT_CLASS == 2 ? coherence_pkg::ReadOncePTW : coherence_pkg::ReadOnceIF);
          demand_q.q <= {2'(SOURCE), 2'(PORT_CLASS), request_slot, 1'b0};
          demand_q.addr <= {i_req_addr[ADDR_WIDTH-1:5], 5'b0};
          demand_q.mask <= SOURCE == 2 ? i_req_mask : '0;
          demand_q.wdata <= SOURCE == 2 ? i_req_data : '0;
          demand_q.non_alloc <= SOURCE == 2 && i_req_non_alloc;
          id_q <= i_req_id;
          phase_q <= CLEAN ? Clean : Demand;
        end
        Clean: if (i_clean_done) phase_q <= Demand;
        Demand: if (i_d_ready) phase_q <= Grant;
        Grant:
        if (i_g_valid && o_g_ready) begin
          grant_q <= grant_in;
          if (EARLY_RESPONSE) begin
            grant_q.data <= '0;
            o_resp_valid <= 1'b1;
            o_resp_id <= id_q;
            o_resp_data <= grant_in.data;
            o_resp_error <= grant_in.error;
          end
          phase_q <= Complete;
        end
        Complete: if (i_c_ready) phase_q <= Release;
        Release:
        if (i_u_valid && o_u_ready) begin
          if (!EARLY_RESPONSE) begin
            o_resp_valid <= 1'b1;
            o_resp_id <= id_q;
            o_resp_data <= grant_q.data;
            o_resp_error <= grant_q.error;
          end
          phase_q <= Idle;
        end
        default: phase_q <= Idle;
      endcase
    end
  end
  localparam bit ValidHart = SOURCE == 0 && (PORT_CLASS == 1 || PORT_CLASS == 2) && SLOT < 2;
  localparam bit ValidDma = SOURCE == 2 && PORT_CLASS == 3 && ID_BITS == 4 &&
      SLOT == 0 && !EARLY_RESPONSE;
  if (!(ValidHart || ValidDma)) begin : gen_invalid
    initial $fatal(1, "coherence_line_bridge: invalid identity");
  end
`ifndef SYNTHESIS
  always_ff @(posedge i_clk) begin
    if (sim_reset_seen_q && !i_rst && i_req_valid && o_req_ready) begin
      assert (i_req_addr[4:0] == 0);
      assert (SOURCE == 2 || !i_req_write);
    end
    if (sim_reset_seen_q && !i_rst && i_g_valid && o_g_ready) begin
      p_grant_address : assert (grant_in.addr == demand_q.addr);
    end
  end
`endif
`ifdef FORMAL
  logic f_past_valid = 1'b0;
  logic f_response_debt_q;
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid) assume (i_rst);
    if (i_rst) f_response_debt_q <= 0;
    else begin
      if (o_resp_valid) begin
        assert (f_response_debt_q);
        f_response_debt_q <= 0;
      end
      if (i_req_valid && o_req_ready) f_response_debt_q <= 1;
    end
    if (!i_rst && i_req_valid && o_req_ready) begin
      assume (i_req_addr[4:0] == 0);
      assume (SOURCE == 2 || !i_req_write);
    end
    // The standalone reader uses the home's per-identity address contract.
    if (EARLY_RESPONSE && !i_rst && phase_q == Grant && i_g_valid && grant_in.q == demand_q.q)
      a_home_grant_address : assume (grant_in.addr == demand_q.addr);
    if (f_past_valid && !i_rst && !$past(i_rst)) begin
      if ($past(i_req_valid && o_req_ready))
        assert (demand_q.non_alloc == (SOURCE == 2 && $past(i_req_non_alloc)));
      if ($past(o_d_valid && !i_d_ready)) begin
        assert (o_d_valid);
        assert (o_d == $past(o_d));
      end
      if ($past(o_c_valid && !i_c_ready)) begin
        assert (o_c_valid);
        assert (o_c == $past(o_c));
      end
      if (EARLY_RESPONSE) begin
        assert (o_resp_valid == $past(i_g_valid && o_g_ready));
        assert (f_response_debt_q == (phase_q == Clean || phase_q == Demand ||
            phase_q == Grant || o_resp_valid));
        if (o_resp_valid) begin
          assert (o_resp_data == $past(grant_in.data));
          assert (o_resp_error == $past(grant_in.error));
        end
      end else begin
        if (o_resp_valid) assert ($past(i_u_valid && o_u_ready));
        assert (f_response_debt_q == (phase_q != Idle || o_resp_valid));
        if (o_resp_valid) begin
          assert (o_resp_data == $past(grant_q.data));
          assert (o_resp_error == $past(grant_q.error));
        end
      end
      if (o_resp_valid) assert (o_resp_id == $past(id_q));
      if ($past(phase_q != Idle) && phase_q == Idle) assert ($past(i_u_valid && o_u_ready));
      if (phase_q != Idle) begin
        assert (demand_q.q[8:7] == 2'(SOURCE));
        assert (demand_q.q[6:5] == 2'(PORT_CLASS));
        assert (demand_q.q[4:1] == (SOURCE == 2 ? 4'(id_q) : 4'(SLOT)));
        assert (!demand_q.q[0]);
      end
      if (phase_q != Idle && $past(phase_q != Idle)) begin
        assert (id_q == $past(id_q));
        assert (demand_q == $past(demand_q));
      end
      if (o_c_valid) begin
        assert (completion.q == grant_q.q);
        assert (completion.addr == grant_q.addr);
      end
      cover (o_resp_valid && !o_resp_error);
      cover (o_resp_valid && o_resp_error);
      c_d_stall : cover ($past(o_d_valid && !i_d_ready) && o_d_valid);
      if ($past(i_fatal_stop)) assert (!$past(o_req_ready));
    end
    if (f_past_valid && i_rst) begin
      cover ($past(phase_q == Demand));
      cover ($past(phase_q == Grant));
      cover ($past(phase_q == Complete));
      cover ($past(phase_q == Release));
    end
  end
`ifdef BRIDGE_REQUEST_WITNESS
  logic f_released_q;
  logic [ADDR_WIDTH-1:0] f_released_addr_q;
  logic [8:0] f_released_id_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_released_q <= 1'b0;
    end else begin
      if (i_u_valid && o_u_ready) begin
        f_released_q <= 1'b1;
        f_released_id_q <= demand_q.q;
        f_released_addr_q <= demand_q.addr;
      end
      if (f_past_valid) begin
        if (EARLY_RESPONSE) begin
          c_witness_reuse :
          cover (f_released_q && i_g_valid && o_g_ready && grant_in.q == f_released_id_q &&
                 demand_q.addr != f_released_addr_q);
        end else begin
          c_witness_dma : cover (SOURCE == 2 && i_req_valid && o_req_ready && i_req_write);
        end
      end
    end
  end
`endif
  if (EARLY_RESPONSE) begin : gen_early_resp_covers
    always_ff @(posedge i_clk) begin
      if (f_past_valid && !i_rst && !$past(i_rst)) begin
        cover (phase_q == Complete && !i_c_ready && !f_response_debt_q);
        cover (phase_q == Release && !i_u_valid && !f_response_debt_q);
        cover (i_fatal_stop && phase_q == Release && !f_response_debt_q);
      end
    end
  end else begin : gen_late_resp_covers
    always_ff @(posedge i_clk) begin
      if (f_past_valid && !i_rst && !$past(i_rst)) begin
        c_late_c_stall : cover ($past(o_c_valid && !i_c_ready) && o_c_valid);
        c_late_fatal_release : cover (i_fatal_stop && phase_q == Release && f_response_debt_q);
        c_late_dma_write_resp :
        cover (o_resp_valid &&
               (SOURCE != 2 ||
                (demand_q.opcode == coherence_pkg::DMAWrite && demand_q.non_alloc)) &&
               $past(
            i_u_valid && o_u_ready
        ));
      end
    end
  end
`endif
`ifdef COH_MAINT_OWNED
  always_ff @(posedge i_clk)
    if (!i_rst) begin
      p_maint_owned_bridge_phase : assert (phase_q <= Release);
      if (phase_q != Idle) begin
        p_maint_owned_bridge_opcode :
        assert (demand_q.opcode ==
            (SOURCE == 2 ? coherence_pkg::DMARead :
             PORT_CLASS == 2 ? coherence_pkg::ReadOncePTW : coherence_pkg::ReadOnceIF));
        p_maint_owned_bridge_identity :
        assert (demand_q.q[8:7] == 2'(SOURCE) && demand_q.q[6:5] == 2'(PORT_CLASS) &&
            demand_q.q[4:1] == (SOURCE == 2 ? 4'(id_q) : 4'(SLOT)) && !demand_q.q[0]);
        if (SOURCE == 2) p_maint_owned_dma_id : assert (id_q == i_req_id);
      end
      if (!$past(i_rst)) begin
        if ($past(o_d_valid && !i_d_ready))
          p_maint_owned_bridge_d_hold : assert (o_d_valid && o_d == $past(o_d));
        if ($past(o_c_valid && !i_c_ready))
          p_maint_owned_bridge_c_hold : assert (o_c_valid && o_c == $past(o_c));
      end
    end
`endif
`ifdef COH_MAINT_OWNED
  assign o_maint_phase = phase_q;
  assign o_maint_address = demand_q.addr;
  assign o_maint_id = id_q;
  if (SOURCE == 0) begin : gen_maint_payload
    always_ff @(posedge i_clk)
      if (!i_rst) begin
        if (i_g_valid && o_g_ready)
          p_maint_if_grant_address : assert (grant_in.addr == demand_q.addr);
        if (o_resp_valid) p_maint_if_response_id : assert (o_resp_id == id_q);
        if (o_resp_valid && !o_resp_error && demand_q.addr[5])
          p_maint_if_upper_response : assert (o_resp_data == {4{64'h200004cf}});
      end
  end
`endif
`ifdef COH_MAINT_OWNED
  if (SOURCE == 0) begin : gen_maint_latest_payload
    // Follow the independently sampled read through G to its response.
    always_ff @(posedge i_clk)
      if (i_rst) o_maint_response_image <= 0;
      else if (i_g_valid && o_g_ready) o_maint_response_image <= i_maint_grant_image;
    always_ff @(posedge i_clk)
      if (!i_rst && o_resp_valid && !o_resp_error && demand_q.addr == 32'h80000000)
        p_maint_if_latest_response : assert (o_resp_data == {4{o_maint_response_image}});
  end else begin : gen_maint_unused_image
    assign o_maint_response_image = '0;
  end
`endif
`ifdef COH_MAINT_OWNED
  if (SOURCE == 0 && EARLY_RESPONSE) begin : gen_maint_response_phase
    always_ff @(posedge i_clk)
      if (!i_rst && o_resp_valid)
        p_maint_if_response_phase : assert (phase_q == Complete);
  end
`endif
`ifdef COH_MAINT_OWNED
  if (SOURCE == 0) begin : gen_maint_walk_image
    always_ff @(posedge i_clk)
      if (!i_rst && o_resp_valid && !o_resp_error)
        p_maint_ptw_response_image :
        assert ((o_resp_data & {4{64'hfffffffffffffcdf}}) == {4{demand_q.addr[5] ?
            64'h200004cf : 64'h200000cf}});
  end
`endif
endmodule
