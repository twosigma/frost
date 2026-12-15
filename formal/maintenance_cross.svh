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

wire  tail0 = if_tail[0] && complete_q[0] && request_address[0] == 32'h80000020;
wire  failed = tail0 && !permit_u && ptw_tail && line_live_q && line_resp && line_error;
logic killed;
always_ff @(posedge i_clk) begin
  if (rst) killed <= 0;
  else begin
    if (released[0] || walk_ready) killed <= 0;
    else if (failed && !poisoned_q && discard) killed <= 1;
    c_maint_owned_kill_now : cover (failed && !poisoned_q && discard);
    c_maint_owned_kill_prior : cover (failed && poisoned_q && !discard);
    c_maint_owned_drain_u : cover (killed && drain_pending_q && walk_ready && tail0 && released[0]);
  end
end
wire held = home_c_valid && !home_c_ready && completion.q == 9'h162 &&
            home_d_valid && !home_d_ready && demand.q == 9'h164;
logic was_done;
logic [1:0] turn;
wire rise = fence_done && !was_done;
always_ff @(posedge i_clk) begin
  if (rst) begin
    was_done <= 0;
    turn <= 0;
  end else begin
    was_done <= fence_done;
    if (!held || rise) turn <= (held && rise && !fence_seen_q) ? 1 : 0;
    else if (turn == 1 && !fence_done && !fence_sync) turn <= 2;
    else if (turn == 2 && fence_sync) turn <= 3;
    else if (turn == 3 && !fence_sync) turn <= 0;
    c_maint_owned_second_req : cover (turn == 2 && held && fence_sync && !fence_done);
    c_maint_owned_second_done : cover (turn == 3 && held && fence_sync && rise);
  end
end

wire take_d = home_d_valid && home_d_ready;
wire take_g = g_valid && (|g_ready);
wire take_c = home_c_valid && home_c_ready;
wire take_u = u_valid && (|u_ready);
wire final_byte = final_write && store_byte == stored_pte[15:8];
wire [255:0] initial_line = `FROST_MAINT_IMAGE(first_pte);
wire [255:0] final_line = `FROST_MAINT_IMAGE(stored_pte);
wire [255:0] expected_line = cross_phase == Old ? initial_line : final_line;
logic [8:0] age;
logic rewrote;
logic [1:0] snapshots, acknowledgements, sweeps, fences;
logic [Slots-1:0] occupied, granted, completed;
logic [Slots-1:0][8:0] key;
logic [Slots-1:0][AddrWidth-1:0] location;
logic [Slots-1:0][5:0] identifier;

always_ff @(posedge i_clk) begin
  if (rst) begin
    cross_phase <= Old;
    age <= 0;
    got_m <= 0;
    if_sent <= 0;
    if_received <= 0;
    if_released <= 0;
    upper_c <= 0;
    walk_sent <= 0;
    failed_line <= 0;
    walk_released <= 0;
    dma_first <= 0;
    dma_released <= 0;
    rewrote <= 0;
    snapshots <= 0;
    acknowledgements <= 0;
    fences <= 0;
    sweeps <= 0;
    occupied <= 0;
    granted <= 0;
    completed <= 0;
  end else begin
    if (!(&age)) age <= age + 1;
    if (take_d && demand.opcode == coherence_pkg::GetM) begin
      assert (!got_m);
      got_m <= 1;
    end
    if (fetch && if_ready) if_sent <= {if_sent[1:0], 1'b1};
    if (if_resp) begin
      assert (if_received != if_sent && !if_error && if_response_id == 4'(if_received == 1));
      if (if_received != 1) assert (if_data == expected_line);
      if_received <= {if_received[1:0], 1'b1};
    end
    if (walk && walk_ready) walk_sent <= {walk_sent[0], 1'b1};
    if (line_resp && line_error) failed_line <= 1;
    if (line_resp && !line_error) assert (cross_phase == NewWalk && line_data == final_line);
    if (walk_resp) assert (cross_phase == NewWalk && !published_walk_q);
    if (take_c && completion.q[8:5] == 1 && completion.addr[5]) upper_c <= 1;
    if (take_c && completion.q[8:5] == 2 && cross_phase < Dma)
      assert (completion.status == coherence_pkg::Error);
    if (take_d && demand.q == 9'h162) dma_first <= 1;
    if (take_u) begin
      if (release_message.q[8:5] == 1) if_released <= {if_released[1:0], 1'b1};
      if (release_message.q[8:5] == 2) walk_released <= {walk_released[0], 1'b1};
      if (release_message.q[8:7] == 2) dma_released <= {dma_released[0], 1'b1};
    end
    case (cross_phase)
      Old: if (if_received[0] && if_released[0]) cross_phase <= Upper;
      Upper: if (upper_c) cross_phase <= FailWalk;
      FailWalk: if (failed_line && walk_ready) cross_phase <= Drain;
      Drain: if (if_received[1] && if_released[1] && walk_released[0]) cross_phase <= Dma;
      Dma: if (held) cross_phase <= FirstFence;
      FirstFence: if (fence_done) cross_phase <= Drop;
      Drop: cross_phase <= Gap;
      Gap: cross_phase <= SecondFence;
      SecondFence: if (fence_done) cross_phase <= Retire;
      Retire: if (&dma_released) cross_phase <= NewIf;
      NewIf: if (if_received[2] && if_released[2]) cross_phase <= NewWalk;
      NewWalk: if (published_walk_q && walk_released[1]) cross_phase <= Complete;
      default: cross_phase <= Complete;
    endcase

    if (final_byte) begin
      assert (!rewrote && update_pending_q && !updated && acknowledgements == 0);
      rewrote <= 1;
    end
    if (r_valid && r_ready && reply.addr == 32'h80000000) begin
      assert (snapshots < 3 && reply.state == coherence_pkg::Modified &&
          !reply.absorbed && reply.data_valid == (snapshots < 2));
      if (reply.data_valid) assert (reply.data == expected_line);
      snapshots <= snapshots + 1;
    end
    if (update_valid && update_ready) assert (update_data == expected_line && &update_mask);
    if (updated) begin
      assert (home_data_q == expected_line && acknowledgements < 2);
      acknowledgements <= acknowledgements + 1;
    end
    if (result_valid && !result.addr[5] && result.q[8:5] == 1)
      assert (result.data == expected_line && acknowledgements == snapshots);
    if (take_g && !grant.addr[5] && grant.q[8:5] == 1) assert (grant.data == expected_line);
    if (sweep_start) begin
      assert (sweeps == fences && sweeps < 2);
      sweeps <= sweeps + 1;
    end
    if (rise) begin
      assert (held && sweeps == fences + 1);
      fences <= fences + 1;
    end
    if (!$past(rst)) begin
      assert (early_if == $past(take_g && grant.q[8:5] == 1));
      assert (line_resp == $past(take_g && grant.q[8:5] == 2));
      if ($past(home_d_valid && !home_d_ready)) assert (home_d_valid && demand == $past(demand));
      if ($past(home_c_valid && !home_c_ready))
        assert (home_c_valid && completion == $past(completion));
    end
    if (take_d) begin
      assert (!occupied[free_slot] && !duplicate);
      occupied[free_slot] <= 1;
      key[free_slot] <= demand.q;
      location[free_slot] <= demand.addr;
    end
    if (take_g) begin
      assert (occupied[grant_slot] && !granted[grant_slot] && key[grant_slot] == grant.q &&
          location[grant_slot] == grant.addr);
      granted[grant_slot] <= 1;
      identifier[grant_slot] <= grant.tid;
    end
    if (take_c) begin
      assert (granted[completion_slot] && !completed[completion_slot] &&
          key[completion_slot] == completion.q && location[completion_slot] == completion.addr &&
          identifier[completion_slot] == completion.tid);
      completed[completion_slot] <= 1;
    end
    if (take_u) begin
      assert (completed[release_slot] && key[release_slot] == release_message.q &&
          location[release_slot] == release_message.addr && identifier[release_slot] ==
              release_message.tid);
      occupied[release_slot]  <= 0;
      granted[release_slot]   <= 0;
      completed[release_slot] <= 0;
    end
    assert (age < 379 || cross_phase == Complete);
    c_maint_owned_wait : cover (update_pending_q && !permit_update);
    c_maint_owned_write : cover (final_byte && update_pending_q && !permit_update);
    if (cross_phase == Complete) begin
      assert (got_m && snapshots == 3 && acknowledgements == 2 && rewrote &&
          !occupied && !home_live_q && fences == 2 && sweeps == 2 && published_if_q &&
              published_walk_q);
      c_maint_owned_late :
      cover (discard_late && rewrote && published_if_q && published_walk_q &&
          acknowledgements == 2 && fences == 2);
      c_maint_owned_early :
      cover (!discard_late && rewrote && published_if_q && published_walk_q &&
          acknowledgements == 2 && fences == 2);
    end
  end
end
