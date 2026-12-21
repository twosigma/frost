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

// Drive only the public ports. Four idle clocks precede reset. A store
// obtains Modified permission for the local AMO and array-hit histories.
typedef enum logic [3:0] {
  Reuse,
  Failure,
  Pair,
  Warm,
  Local,
  ArrayHit,
  Stop,
  Install,
  Merge
} scenario_t;
scenario_t scenario;
logic [5:0] age = 0;
logic warmed = 0, stopped = 0;
logic merged, held, retired, store_done, follow, first;
logic [63:0] prior_data;
wire pair = scenario == Pair;
wire merge = scenario == Merge;
wire store_first = scenario == Local || scenario == ArrayHit || merge;
wire warm_reset = seen && !warmed && scenario == Warm && held && valid;
always_ff @(posedge i_clk) if (age == 4) scenario <= scenario_t'(i_scenario);
assign rst = age == 4 || warm_reset;
assign stop = seen && (stopped || (scenario == Stop && valid));
assign ready = seen && !stop && (scenario != Warm || warmed) &&
    (!pair || (row && path) || age >= 41);
assign mask = store_first && age == 8 ? 8'hff : '0;
wire repeat_read = !merge && !follow && (store_first ? store_done :
    pair ? (valid && row && age >= 32) : scenario == Reuse && retired && age >= 28);
assign read_en = seen && !rst && ((!store_first && age == 8) ||
    (pair && age == 9) || (merge && (age == 10 || age == 11)) || repeat_read);
assign read_id = (pair && age == 9) || (merge && age == 11) ?
    3'd1 : pair && repeat_read ? 3'd2 : 3'd0;
assign kind = scenario == Local ? 2'd2 :
    (scenario == ArrayHit || scenario == Install) ? 2'd1 : 2'd0;
assign addr = pair && age == 9 ? 32'h80001020 :
    ((repeat_read && !store_first) || warmed || (merge && age == 11)) ? 32'h80000008 : 32'h80000000;

// The pair waits for both D handshakes, then sends two distinct grants
// back to back. Echo the accepted identities on G and on release after C.
logic [2:0] pending, releases;
logic sent;
coh_d_t [2:0] requests;
coh_u_t [2:0] release_key;
wire [1:0] ep = pending[0] ? 0 : pending[1] ? 1 : 2;
wire [1:0] done = releases[0] ? 0 : releases[1] ? 1 : 2;
assign g_valid = seen && |pending && (!pair || sent || &pending[2:1]);
assign u_valid = seen && |releases;
assign u = release_key[done];
always_comb begin
  g = '0;
  g.q = requests[ep].q;
  g.addr = requests[ep].addr;
  g.tid = 6'(ep) + 1'b1;
  g.opcode = store_first ? coherence_pkg::GrantM : coherence_pkg::GrantS;
  // Error is required on a failed load. Leave the input beat nonzero.
  if (scenario == Failure) begin
    g.opcode = coherence_pkg::GrantFail;
    g.error  = 1'b1;
  end
  g.data = {64'h44, 64'h33, 64'h22, 32'h11, g.addr};
end

always_ff @(posedge i_clk) begin
  age <= warm_reset ? 5 : age + 1'b1;
  if (warm_reset) warmed <= 1;
  if (stop) stopped <= 1;
  if (rst) begin
    pending <= '0;
    releases <= '0;
    sent <= 0;
    merged <= 0;
    retired <= 0;
    first <= 1;
    held <= 0;
    follow <= 0;
    store_done <= 0;
  end else if (seen) begin
    for (int e = 0; e < 3; e++) begin
      if (d_valid[e]) begin
        requests[e] <= d[e];
        pending[e]  <= 1;
      end
      if (c_valid[e]) begin
        release_key[e] <= {c[e].q, c[e].tid, c[e].addr};
        releases[e] <= 1;
      end
    end
    if (g_valid && g_ready) begin
      sent <= 1;
      pending[ep] <= 0;
    end
    if (u_valid && u_ready) begin
      releases[done] <= 0;
      if (store_first) store_done <= 1;
    end
    if (dut.merge_hit_slots[1]) merged <= 1;
    if (repeat_read) follow <= 1;
    held <= valid && !ready;
    if (valid) first <= 0;
    if (valid && ready) begin
      retired <= 1;
      prior_data <= data;
    end
  end
end

wire matched = valid && ref_valid && {id, data, error} == {ref_id, ref_data, ref_error};
wire take = !rst && (!valid || ready);
always_ff @(posedge i_clk)
  if (seen) begin
    c_idle :
    cover (!valid && data != 0 && !error && age == 8 && $past(
        !valid && !error, 2
    ) && $past(
        !valid && error, 3
    ));
    c_grant : cover (matched && first && $past(take && !row && grant));
    c_path : cover (matched && $past(take && !row && !grant && path));
    c_fill : cover (matched && $past(take && !row && !grant && !path && fill));
    c_install : cover (matched && $past(take && !row && !grant && !path && dut.install_read));
    c_local :
    cover (matched && data == 64'h55 && $past(
        take && !row && !grant && !path && !fill && hit && local_hit
    ));
    c_hit :
    cover (matched && data == 64'h55 && $past(
        take && !row && !grant && !path && !fill && hit && !local_hit
    ));
    c_merged : cover (merged && matched && id == 1 && data == 64'h22 && $past(take && row));
    c_row : cover (matched && !error && $past(take && row));
    c_priority :
    cover (matched && $past(
        take && row && path && row_id != dut.s3_slot_q && word != dut.path_dword
    ) && id == $past(
        row_id
    ));
    c_buffered : cover (pair && matched && id == 2 && data == 64'h22 && $past(take && row));
    c_fail :
    cover (scenario == Failure && sent && matched && error && data == 0 && $past(take && row));
    c_blocked_fill : cover (matched && held && row && $past(!ready && dut.grant_answer));
    c_blocked : cover (matched && held && row && !ready && $stable({id, data, error}));
    c_fatal : cover (matched && held && stopped && $stable({id, data, error}));
    c_reuse :
    cover (scenario == Reuse && matched && follow && retired && id == 0 && prior_data != data);
    c_reset : cover (warm_reset && matched && !ready);
    c_restart : cover (warmed && first && matched && id == 0 && data == 64'h22);
  end
if (OVERLAP) begin : gen_concurrent
  always_ff @(posedge i_clk)
    if (seen && !rst)
      c_handoff :
      cover (dut.write_commit && dut.grant_install && dut.retiring.ep == 1 &&
        dut.next_grant_q && dut.next_grant_ep_q == 2 && dut.ep_install == 3'b010 &&
        dut.lookup_addr_q[5] != dut.update_addr_q[5] && $past(
          dut.overlap_grant
      ));
end else begin : gen_serial
  always_ff @(posedge i_clk)
    if (seen && !rst)
      c_serial :
      cover (pair && dut.write_commit && dut.grant_install && dut.retiring.ep == 1 &&
        dut.ep_grant_valid[2] && !dut.next_lookup);
end
