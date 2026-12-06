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

// verilog_syntax: parse-as-module-body
// Joint assertions for the real mirror link and its two put owners.
if (LINK_STAGES != 0) begin : gen_route_writeback
  logic [1:0][1:0] put_phase;
  logic [1:0] put_absorbed;
  logic [1:0][5:0] put_tid;
  logic [1:0][LINK_STAGES-1:0] ordinary_ack, absorbed_ack;
  coh_w_t home_put[2], private_put[2];
  wire  returning = |link_w.gen_mirror.return_q;
  // A stopped sender may see returned ready after its public valid falls.
  // Its put endpoint still accepts the return; the link sequence stays held.
  logic stopped_return_q;
  always_ff @(posedge i_clk) begin
    if (rst) stopped_return_q <= 1'b0;
    else if (l1d_w_ready && !l1d_w_valid) stopped_return_q <= 1'b1;
  end
  for (genvar wb = 0; wb < 2; wb++) begin : gen_put
    assign put_phase[wb] = hart.gen_put[wb].put.phase_q;
    assign put_absorbed[wb] = hart.gen_put[wb].put.absorbed_q;
    assign put_tid[wb] = hart.gen_put[wb].put.absorb_tid_q;
    assign home_put[wb] = foundation.home.put_q[wb];
    assign private_put[wb] = hart.wb[wb];
    always_ff @(posedge i_clk)
      if (!rst && foundation.home.put_busy_q[wb])
        p_route_home_put_owner :
        assert(hart.wb_live[wb] &&
          home_put[wb].addr==hart.wb_addr[wb] && home_put[wb].put_id==1'(wb) &&
          !home_put[wb].hart && !home_put[wb].epoch &&
          (put_phase[wb]==2 || (put_phase[wb]==1 && !put_absorbed[wb] &&
           returning && hart.wb_selected_q && hart.wb_select_q==1'(wb))));
    for (genvar stage = 0; stage < LINK_STAGES; stage++) begin : gen_ack
      coh_wa_t packet;
      assign packet = link_wa.gen_always.payload_q[stage*(AddrWidth+11)+:(AddrWidth+11)];
      assign ordinary_ack[wb][stage]=link_wa.gen_always.valid_q[stage] &&
          packet.put_id==1'(wb) && !packet.absorbed;
      assign absorbed_ack[wb][stage]=link_wa.gen_always.valid_q[stage] &&
          packet.put_id==1'(wb) && packet.absorbed;
      always_ff @(posedge i_clk)
        if (!rst) begin
          if (ordinary_ack[wb][stage])
            p_route_ordinary_ack_phase :
            assert (put_phase[wb] == 2 && !foundation.home.put_busy_q[wb]);
          if (absorbed_ack[wb][stage])
            p_route_absorbed_ack_phase :
            assert (put_phase[wb] == 1 && put_absorbed[wb] && put_tid[wb] == packet.tid);
        end
    end
  end
  always_ff @(posedge i_clk)
    if (!rst) begin
      p_route_w_return_unique : assert ($onehot0(link_w.gen_mirror.return_q));
      p_route_w_stopped_return : assert (!stopped_return_q || fatal);
      p_route_w_sequence :
      assert((link_w.gen_mirror.consumed_q==link_w.gen_mirror.seq_q)==
        (returning || stopped_return_q));
      if (returning)
        p_route_w_return_owner :
        assert(hart.wb_selected_q && hart.wb_live[hart.wb_select_q] &&
          foundation.home.put_busy_q[hart.wb_select_q] &&
          home_put[hart.wb_select_q].addr==hart.wb_addr[hart.wb_select_q] &&
          !(|ordinary_ack[hart.wb_select_q]) && !foundation.home.put_selected_q &&
          put_phase[hart.wb_select_q]==1 && !put_absorbed[hart.wb_select_q]);
      if (link_w.gen_mirror.return_q[0])
        p_route_w_return_first : assert (foundation.home.put_phase_q[hart.wb_select_q] == 1);
    end
  if (LINK_STAGES >= 2) begin : gen_return_second
    always_ff @(posedge i_clk)
      if (!rst && link_w.gen_mirror.return_q[1])
        p_route_w_return_before_ack :
        assert(!(foundation.home.ack_arbiter.selected_q &&
          foundation.home.ack_arbiter.selected_port_q==3'(4+hart.wb_select_q)));
  end
  for (genvar stage = 0; stage < LINK_STAGES; stage++) begin : gen_pipe
    coh_w_t packet;
    assign packet = link_w.gen_mirror.payload_q[stage*(AddrWidth+260)+:(AddrWidth+260)];
    wire unconsumed=link_w.gen_mirror.valid_q[stage] &&
        link_w.gen_mirror.seq_stage_q[stage]!=link_w.gen_mirror.consumed_q;
    always_ff @(posedge i_clk)
      if (!rst) begin
        if (returning && link_w.gen_mirror.valid_q[stage])
          p_route_w_return_sequence :
          assert (link_w.gen_mirror.seq_stage_q[stage] == link_w.gen_mirror.seq_q);
        if (link_w.gen_mirror.return_q[stage])
          p_route_w_return_payload :
          assert(hart.wb_selected_q &&
            hart.wb_valid[hart.wb_select_q] && !hart.wb_absorbed[hart.wb_select_q] &&
            l1d_w==link_w.gen_mirror.consumed_payload_q[stage*(AddrWidth+260)+:(AddrWidth+260)]);
        if (unconsumed) begin
          p_route_w_pipe_owner :
          assert(!returning &&
            link_w.gen_mirror.seq_stage_q[stage]==link_w.gen_mirror.seq_q &&
            packet==private_put[packet.put_id] && hart.wb_live[packet.put_id] &&
            put_phase[packet.put_id]==1);
          if (!put_absorbed[packet.put_id])
            p_route_w_pipe_selected :
            assert (hart.wb_selected_q && hart.wb_select_q == packet.put_id);
            else begin
              p_route_w_absorbed_before_ack :
              assert (!(stage == 0 && l1d_r_valid) && !(|absorbed_ack[packet.put_id]));
            end
        end
      end
    for (genvar younger = 0; younger < stage; younger++) begin : gen_younger
      always_ff @(posedge i_clk)
        if (!rst && unconsumed && link_w.gen_mirror.valid_q[younger])
          p_route_w_younger_sequence :
          assert (link_w.gen_mirror.seq_stage_q[younger] == link_w.gen_mirror.seq_q);
    end
    for (genvar rs = 0; rs < LINK_STAGES; rs++) begin : gen_reply
      coh_r_t packet_r;
      assign packet_r = link_r.gen_always.payload_q[rs*(AddrWidth+275)+:(AddrWidth+275)];
      always_ff @(posedge i_clk)
        if (!rst && unconsumed && put_absorbed[packet.put_id] && stage < rs + 2)
          p_route_w_before_absorbed_reply :
          assert(!(link_r.gen_always.valid_q[rs] &&
            packet_r.absorbed && packet_r.put_id==packet.put_id));
    end
    for (genvar engine = 0; engine < 2; engine++) begin : gen_engine
      coh_wa_t ack;
      assign ack = foundation.home.gen_engine[engine].service.ack_q;
      always_ff @(posedge i_clk)
        if (!rst && unconsumed && put_absorbed[packet.put_id])
          p_route_w_before_engine_ack :
          assert(!(foundation.home.gen_engine[engine].service.phase_q==2 &&
            foundation.home.gen_engine[engine].service.probe_phase_q==3 && ack.put_id==
                packet.put_id));
    end
    for (genvar fill = 0; fill < 2; fill++) begin : gen_fill
      coh_wa_t ack;
      assign ack = foundation.home.fill_ack_q[fill];
      always_ff @(posedge i_clk)
        if (!rst && unconsumed && put_absorbed[packet.put_id])
          p_route_w_before_fill_ack :
          assert(!(foundation.home.fill_phase_q[fill]==1 &&
            foundation.home.recall_phase_q[fill]==2 && ack.put_id==packet.put_id));
    end
  end
end

// A stopped return has left the mirror, and each unconsumed register carries
// the current sequence. These facts complement the original mirror checks.
if (LINK_STAGES != 0) begin : gen_mirror_registers
  wire returning = |link_w.gen_mirror.return_q;
  always_ff @(posedge i_clk)
    if (!rst)
      p_mirror_stopped_no_return : assert (!gen_route_writeback.stopped_return_q || !returning);
  for (genvar stage = 0; stage < LINK_STAGES; stage++) begin : gen_stage
    wire unconsumed = link_w.gen_mirror.valid_q[stage] &&
        link_w.gen_mirror.seq_stage_q[stage] != link_w.gen_mirror.consumed_q;
    always_ff @(posedge i_clk)
      if (!rst && unconsumed)
        p_mirror_pipe_sequence :
        assert (!returning && link_w.gen_mirror.seq_stage_q[stage] == link_w.gen_mirror.seq_q);
  end
end

// Header ownership can be proved before carrying every data bit through W.
// The original full-packet checks remain in the writeback proof.
if (LINK_STAGES == 3) begin : gen_write_control
  function automatic logic same_header(input coh_w_t left, input coh_w_t right);
    return {left.hart, left.put_id, left.epoch, left.addr, left.maintenance} ==
        {right.hart, right.put_id, right.epoch, right.addr, right.maintenance};
  endfunction
  for (genvar stage = 0; stage < LINK_STAGES; stage++) begin : gen_stage
    coh_w_t packet, consumed, offered;
    assign packet   = link_w.gen_mirror.payload_q[stage*(AddrWidth+260)+:(AddrWidth+260)];
    assign consumed = link_w.gen_mirror.consumed_payload_q[stage*(AddrWidth+260)+:(AddrWidth+260)];
    assign offered  = l1d_w;
    wire unconsumed = link_w.gen_mirror.valid_q[stage] &&
        link_w.gen_mirror.seq_stage_q[stage] != link_w.gen_mirror.consumed_q;
    always_ff @(posedge i_clk)
      if (!rst) begin
        if (unconsumed)
          p_wcontrol_pipe_owner :
          assert(!gen_route_writeback.returning &&
              link_w.gen_mirror.seq_stage_q[stage] == link_w.gen_mirror.seq_q &&
              same_header(
              packet, gen_route_writeback.private_put[packet.put_id]
          ) && hart.wb_live[packet.put_id] && gen_route_writeback.put_phase[packet.put_id] == 1);
        if (link_w.gen_mirror.return_q[stage])
          p_wcontrol_return_owner :
          assert(hart.wb_selected_q && hart.wb_valid[hart.wb_select_q] &&
              !hart.wb_absorbed[hart.wb_select_q] && same_header(
              offered, consumed
          ));
      end
  end
end
