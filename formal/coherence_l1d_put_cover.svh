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

// Two scalar stores dirty both halves of A. A conflicting cbo.zero of B
// evicts them on the lower grant and the upper twin. Drain one slot by W
// and the other by a snapshot probe. Maintain B after both acknowledgements.
logic warmed = 0;
logic reset_present, sent, held, first, credit;
logic [1:0] issued, retired, offered;
logic [7:0] prior0, prior1;
wire [7:0] lower = warmed ? 8'hb2 : 8'ha4;
wire [7:0] upper = lower | 8'h01;
wire [1:0] warm_slots = {packet[1].data[7:0] == upper, packet[0].data[7:0] == lower};
wire both = &live && &warm_slots && dut.wb[0] == packet[0] && dut.wb[1] == packet[1];
wire stalled = w_valid && !w_ready && w == packet[0] && both;
wire resetting = seen && !warmed && (reset_present ? stalled :
    owed && row.maintenance && dut.freeze == row && &offered);
assign rst = !seen || resetting;
assign addr = issued == 0 ? 32'h80000000 : issued == 1 ? 32'h80000020 : 32'h80000040;
assign mask = seen && issued == retired && issued != 3 && credit ? 8'hff : 0;
assign zero = issued == 2;
assign data = {8{issued == 0 ? lower : upper}};
assign maint = retired == 3 && !live && !dut.o_maint_done;
assign line_req = !reset_present;

// Only one request is outstanding. Echo the D and C identities on G and U.
always_ff @(posedge i_clk) begin
  credit <= !rst && store_ready;
  if (!seen) reset_present <= i_reset_present;
  if (resetting) warmed <= 1;
  if (rst) begin
    issued  <= 0;
    retired <= 0;
    g_valid <= 0;
    u_valid <= 0;
  end else begin
    if (|mask) issued <= issued + 1'b1;
    if (g_valid && g_ready) g_valid <= 0;
    if (u_valid && u_ready) begin
      u_valid <= 0;
      retired <= retired + 1'b1;
    end
    for (int e = 0; e < 3; e++) begin
      if (d_valid[e]) begin
        g_valid <= 1;
        g.q <= d[e].q;
        g.addr <= d[e].addr;
        g.tid <= 6'(issued);
        g.error <= 0;
        g.opcode <= d[e].opcode == coherence_pkg::GetMZero ?
            coherence_pkg::GrantMZero : coherence_pkg::GrantM;
        g.data <= d[e].opcode == coherence_pkg::GetMZero ? '0 : {32{8'hd3}};
      end
      if (c_valid[e]) begin
        u_valid <= 1;
        u <= {c[e].q, c[e].tid, c[e].addr};
      end
    end
  end
end

// Probe either slot while W is blocked. Return WA only after the complete
// R (including a stall) or ordinary W handshake, using that packet's key.
assign w_ready = retired == 3 && w.put_id != reset_present && !wa_valid;
assign p_valid = retired == 3 && w_valid && w.put_id == reset_present && !sent;
assign r_ready = held;
always_comb begin
  p = '0;
  p.addr = reset_present ? 32'h80000020 : 32'h80000000;
  p.tid = 6'd7;
  p.opcode = coherence_pkg::ProbeSnapshot;
end
always_ff @(posedge i_clk) begin
  if (both && !warmed) begin
    prior0 <= packet[0].data[7:0];
    prior1 <= packet[1].data[7:0];
  end
  if (rst) begin
    sent <= 0;
    held <= 0;
    first <= 1;
    offered <= 0;
    wa_valid <= 0;
  end else begin
    if (p_valid && p_ready) sent <= 1;
    if (r_valid) held <= 1;
    if (w_valid && offer && w == packet[choice]) begin
      offered[choice] <= 1;
      first <= 0;
    end
    if (wa_valid && wa_ready) wa_valid <= 0;
    if (w_valid && w_ready) begin
      wa_valid <= 1;
      wa <= {w.hart, w.put_id, w.epoch, w.addr, 1'b0, 6'd5 + 6'(w.put_id), 1'b0};
    end
    if (r_valid && r_ready) begin
      wa_valid <= 1;
      wa <= {r.hart, r.put_id, r.put_epoch, r.addr, r.absorbed, r.tid, 1'b0};
    end
  end
end

wire clean_row = owed && dut.freeze == row;
wire copied_probe = r_valid && r.absorbed && r.data_valid && r.put_id == reset_present &&
    copied && r.data == snapshot && snapshot == packet[r.put_id].data && !wa_valid;
wire reused = warmed && &offered && prior0 == 8'ha4 && prior1 == 8'ha5 &&
    packet[0].data[7:0] == 8'hb2 && packet[1].data[7:0] == 8'hb3;
always_ff @(posedge i_clk)
  if (seen) begin
    c_grant : cover (clean_row && $past(grant) && row.data[7:0] == lower);
    c_twin : cover (clean_row && $past(twin) && row.data[7:0] == upper && live[0]);
    c_line : cover (clean_row && $past(maintenance && dut.maint_line_q && dut.array_hit));
    c_sweep : cover (clean_row && $past(maintenance && !dut.maint_line_q));
    c_both : cover (both && &present && $past(take[1]));
    c_first : cover (warmed && first && w_valid && w == packet[0] && w.data[7:0] == lower);
    c_freeze_reset : cover (resetting && owed && dut.phase_q == Freeze);
    c_present_reset : cover (resetting && stalled && &present && $past(w_valid && !w_ready));
    c_reuse_freeze : cover (reused && !reset_present);
    c_reuse_present : cover (reused && reset_present);
    c_copy :
    cover (copied && dut.reply_q.data == snapshot && $past(
        respond && matched
    ) && dut.probe_snapshot && live[owner] && !wa_valid);
    c_probe0 : cover (copied_probe && !reset_present && held && $stable(r));
    c_probe1 : cover (copied_probe && reset_present && held && $stable(r));
    c_absorbed : cover (copied_probe && absorbed[choice] && w_valid == !WITHDRAW);
    c_cancel : cover (wa_valid && wa_ready && wa.absorbed && $past(copied_probe && r_ready));
    c_ordinary : cover (wa_valid && wa_ready && !wa.absorbed && $past(w_valid && w_ready));
  end
