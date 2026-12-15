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

// These inputs select a delay, never an outcome. Observe the two interface
// handshakes independently of the later probe hit and private array write.
`ifdef GRANT_PROBE_RACE
localparam bit ProbeRace = 1;
`else
localparam bit ProbeRace = 0;
`endif
`ifdef GRANT_CLEAN
localparam bit CleanRace = 1;
`else
localparam bit CleanRace = 0;
`endif
`ifdef GRANT_BUSY_READ
localparam bit BusyRead = 1;
`else
localparam bit BusyRead = 0;
`endif
localparam bit LineRace = ProbeRace && HISTORY != 4;
localparam bit ExtraRead = BusyRead || (ProbeRace && HISTORY == 4);
localparam logic [31:0] Target38 = HISTORY == 4 ? Head + 32 : HISTORY == 3 ? Pair + 32 : Pair;
localparam logic [31:0] Other38 = HISTORY == 4 ? Pair : Pair + 512;
localparam logic [2:0] Class38 = HISTORY == 4 || HISTORY == 3 ? coherence_pkg::GrantS :
    coherence_pkg::GrantMZero;
localparam logic [1:0] Probe38 = CleanRace
    ? coherence_pkg::ProbeRead : coherence_pkg::ProbeInvalidate;
// Module scope
wire last38 = watch_word == 2'd3 && warm_value == 8'h35 && pair_value == 8'ha6;
wire normal38 = cluster.hart.phase_q == 4'd5;  // Update
wire freeze38 = cluster.hart.phase_q == PhaseFreeze;
wire upper38 = cluster.hart.update_addr_q[5];


wire [2:0] written_ep = cluster.hart.operation_q == OpTwin ?
    cluster.hart.twin_ep_q : cluster.hart.grant_ep_q;
logic [5:0] delay_q;
logic side_sent, line_done, aux_sent, aux_done, aux_installed;
wire raw_response;
assign read_response = raw_response && (!ExtraRead || response_read_id != 7);
wire aux_response = ExtraRead && raw_response && response_read_id == 7;
wire [31:0] aux_sector = Head + (BusyRead ? 96 : 32);
wire [31:0] aux_address = aux_sector + 32'(watch_word * 8);
wire race_stage = stage_q == (CleanRace ? 4 : 5);
wire issue_aux = ExtraRead && !aux_sent && (BusyRead ?
    cluster.hart.grant_install && cluster.hart.grant_twin &&
    cluster.hart.update_addr_q == Pair : cmo_valid && race_stage);
wire target_offer = ProbeRace && cluster.g_valid && !hold_grant &&
    cluster.grant.q.src == 0 && cluster.grant.q.port_class == 0 &&
    cluster.grant.addr == Target38 && cluster.grant.opcode == Class38 &&
    (HISTORY != 3 || (prefetch_requested_q && cluster.grant.q.id == prefetch_ep_q));
wire side_hold = target_offer && (!side_sent || delay_q != 0);
wire send_line = LineRace && target_offer && !side_sent;
wire deferred_cmo = ProbeRace && HISTORY == 4 && race_stage;
wire send_cmo = deferred_cmo ? target_offer && !side_sent && cmo_ready : cmo_valid;
always_ff @(posedge i_clk) begin
  if (rst) begin
    delay_q <= i_delay;
    side_sent <= 0;
    line_done <= 0;
    aux_sent <= 0;
    aux_done <= 0;
    aux_installed <= 0;
  end else begin
    if (side_sent && delay_q != 0) delay_q <= delay_q - 1'b1;
    if ((send_line && line_ready) || (deferred_cmo && send_cmo && cmo_ready)) begin
      p_side_once : assert (!side_sent);
      side_sent <= 1;
    end
    if (LineRace && line_response) begin
      p_line_once : assert (side_sent && !line_done && !line_error);
      line_done <= 1;
    end
    if (issue_aux) begin
      p_side_credit :
      assert (!read_valid && !(|cpu_write_mask) && !aux_sent &&
          !cluster.hart.rd_valid_q[7] && !aux_response);
      aux_sent <= 1;
    end
    if (aux_response) begin
      p_side_word :
      assert (aux_sent && !aux_done && !read_error && read_data == data_word(pair_value));
      aux_done <= 1;
    end
    if (ExtraRead && array_write && cluster.hart.operation_q == OpGrant &&
        cluster.hart.update_addr_q == aux_sector && !cluster.hart.selected_grant_store) begin
      p_side_install :
      assert (aux_sent && !aux_installed &&
          cluster.hart.state_q == coherence_pkg::Shared && cluster.hart.update_mask_q == '1 &&
          cluster.hart.image_q == (256'(data_word(
          pair_value
      )) << (64 * int'(watch_word))));
      aux_installed <= 1;
    end
    if (cycle_q == 10'(CHECK_CYCLE)) begin
      if (ExtraRead) p_aux_done : assert (aux_done && aux_installed);
      if (LineRace) p_line_done : assert (line_done);
    end
  end
end
logic [2:0] order38, ep38;
if (ProbeRace) begin : gen_probe_race
  wire g38 = cluster.l1d_g_valid && cluster.l1d_grant.q.src == 0 &&
    cluster.l1d_grant.q.port_class == 0 && cluster.l1d_g_ready &&
    cluster.l1d_grant.addr == Target38 && cluster.l1d_grant.opcode == Class38 &&
    (HISTORY != 3 || (prefetch_requested_q && cluster.l1d_grant.q.id == prefetch_ep_q));
  wire p38 = cluster.l1d_p_valid && cluster.l1d_p_ready &&
    cluster.l1d_probe.addr == Other38 && cluster.l1d_probe.opcode == Probe38;

  always_ff @(posedge i_clk) begin
    if (rst) begin
      order38 <= 0;
      ep38 <= 0;
    end else if (!$past(rst)) begin
      if (g38) ep38 <= cluster.l1d_grant.q.id[2:0];
      order38 <= order38 | {g38 && $past(p38), g38 && p38, $past(g38) && p38};
      c38_pg : cover (last38 && $past(p38) && g38);
      c38_gp : cover (last38 && $past(g38) && p38);
      c38_tie : cover (last38 && g38 && p38);
    end
  end

end else begin : gen_no_probe_race
  assign ep38 = '0;
  assign order38 = '0;
end
if (BusyRead) begin : gen_deferred_twin
  wire defer38 = freeze38 && cluster.hart.operation_q == OpTwin &&
    cluster.hart.update_addr_q == Pair + 32 && cluster.hart.rd_valid_q[7] &&
    cluster.hart.wb_freeze_ready[cluster.hart.freeze_slot_q];
  always_ff @(posedge i_clk)
    if (!rst && !$past(rst)) begin
      c38_live_victim : cover (last38 && defer38);
      c38_later_write :
      cover (last38 && $past(
          defer38
      ) && normal38 && array_write && cluster.hart.operation_q == OpTwin &&
          cluster.hart.update_addr_q == Pair + 32);
    end
end
