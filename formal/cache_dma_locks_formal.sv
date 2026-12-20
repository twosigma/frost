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

// Score the component's three locks from pin transactions. The model has no
// issue register. Its ready-to-issue phase lasts until the L2 handshake.
module cache_dma_locks_formal (
    input logic i_clk,
    input logic i_rst,
    input logic i_dma_req_valid,
    input logic i_dma_req_write,
    input logic [31:0] i_dma_req_addr,
    input logic [255:0] i_dma_req_wdata,
    input logic [31:0] i_dma_req_wstrb,
    input logic [2:0] i_dma_req_id,
    input logic i_probe_req_ready,
    input logic i_probe_ack_valid,
    input logic [3:0] i_probe_ack_id,
    input logic i_coh_admit_ready,
    input logic i_coh_inval_done,
    input logic i_down_req_ready,
    input logic i_down_resp_valid,
    input logic i_down_resp_error,
    input logic [2:0] i_down_resp_id,
    input logic [255:0] i_down_resp_rdata
);
  logic o_dma_req_ready, o_dma_resp_valid, o_dma_resp_error;
  logic [2:0] o_dma_resp_id, o_down_req_id;
  logic [255:0] o_dma_resp_rdata, o_down_req_wdata;
  logic o_probe_req_valid, o_probe_req_inval, o_probe_release_valid;
  logic [3:0] o_probe_req_id, o_probe_release_id;
  logic o_coh_admit_valid, o_coh_inval_valid, o_coh_release_valid;
  logic [1:0] o_coh_admit_slot, o_coh_inval_slot, o_coh_release_slot;
  logic [31:0] o_coh_admit_addr, o_probe_req_addr, o_down_req_addr, o_down_req_wstrb;
  logic o_down_req_valid, o_down_req_write;

  dma_coherence_sequencer #(
      .PROBE_ID_BITS(4),
      .PROBE_ID_BASE(8)
  ) dut (
      .*
  );

  typedef enum logic [2:0] {
    Free,
    Admit,
    Probe,
    WaitAck,
    Invalidate,
    Issue,
    InFlight,
    Returning
  } phase_t;
  phase_t phase[3];
  logic [2:0] tag[3];
  logic [26:0] line[3];
  logic [2:0] write_op;
  logic [255:0] data[3];
  logic [31:0] mask[3];
  logic [2:0] live, conflict, reused, probing, waiting, issued, returning, owner;
  logic [1:0] issue_slot;
  logic started = 0;
  logic release_due, write_release_due, reply, due;
  logic [1:0] release_slot;
  logic [2:0] reply_id, due_id;
  logic reply_error, due_error;
  logic [255:0] reply_data, due_data;

  // Decode by line or client ID, independent of the DUT's internal selection.
  always_comb begin
    issue_slot = '0;
    for (int k = 0; k < 3; k++) begin
      live[k] = phase[k] != Free;
      conflict[k] = live[k] && line[k] == i_dma_req_addr[31:5];
      reused[k] = live[k] && tag[k] == i_dma_req_id;
      probing[k] = phase[k] == Probe;
      waiting[k] = phase[k] == WaitAck && i_probe_ack_id == 4'(8 + k);
      issued[k] = phase[k] == InFlight && tag[k] == i_down_resp_id;
      returning[k] = phase[k] == Returning;
      owner[k] = phase[k] == Issue && tag[k] == o_down_req_id;
      if (owner[k]) issue_slot = 2'(k);
    end
  end
  wire [1:0] vacancy = !live[0] ? 0 : !live[1] ? 1 : 2;
  wire accept = i_dma_req_valid && o_dma_req_ready;
  wire issue = o_down_req_valid && i_down_req_ready;
  wire full = &live;
  wire [1:0] probe_slot = o_probe_req_id[1:0];

  always_ff @(posedge i_clk) begin
    started <= 1;
    if (!started) assume (i_rst);
    if (i_rst) begin
      for (int k = 0; k < 3; k++) phase[k] <= Free;
      release_due <= 0;
      write_release_due <= 0;
      reply <= 0;
      due <= 0;
    end else begin
      // External masters use fresh IDs and reply once to fired requests.
      // All ready/done inputs, latencies and orders between IDs are free.
      if (accept) begin
        assume (!(|reused));
        if (i_dma_req_write) assume (|i_dma_req_wstrb);
      end
      if (i_probe_ack_valid) assume (|waiting);
      if (i_down_resp_valid) assume (|issued);

      assert (o_dma_req_ready == (!full && !(|conflict)));
      if (accept) begin
        phase[vacancy] <= i_dma_req_write ? Admit : Probe;
        tag[vacancy] <= i_dma_req_id;
        line[vacancy] <= i_dma_req_addr[31:5];
        write_op[vacancy] <= i_dma_req_write;
        data[vacancy] <= i_dma_req_wdata;
        mask[vacancy] <= i_dma_req_wstrb;
      end

      if (o_coh_admit_valid) begin
        assert (o_coh_admit_slot < 3 && phase[o_coh_admit_slot] == Admit);
        assert (o_coh_admit_addr == {line[o_coh_admit_slot], 5'b0});
        if (i_coh_admit_ready) phase[o_coh_admit_slot] <= Probe;
      end
      assert (o_probe_req_valid == (|probing));
      if (o_probe_req_valid) begin
        assert (o_probe_req_id >= 8 && o_probe_req_id <= 10 && probing[probe_slot]);
        assert (o_probe_req_addr == {line[probe_slot], 5'b0});
        assert (o_probe_req_inval == write_op[probe_slot]);
        if (i_probe_req_ready) phase[probe_slot] <= WaitAck;
      end
      if (o_coh_inval_valid) begin
        assert (o_coh_inval_slot < 3 && phase[o_coh_inval_slot] == Invalidate);
        if (i_coh_inval_done) phase[o_coh_inval_slot] <= Issue;
      end
      if (o_down_req_valid) begin
        assert ($onehot(owner));
        assert (o_down_req_addr == {line[issue_slot], 5'b0});
        assert (o_down_req_write == write_op[issue_slot]);
        assert (o_down_req_wstrb == (write_op[issue_slot] ? mask[issue_slot] : '0));
        if (o_down_req_write) assert (o_down_req_wdata == data[issue_slot]);
        if (issue) phase[issue_slot] <= InFlight;
      end
      if (!$past(i_rst)) begin
        if ($past(o_coh_admit_valid && !i_coh_admit_ready))
          assert (o_coh_admit_valid && o_coh_admit_slot == $past(o_coh_admit_slot));
        if ($past(o_coh_inval_valid && !i_coh_inval_done))
          assert (o_coh_inval_valid && o_coh_inval_slot == $past(o_coh_inval_slot));
        if ($past(o_down_req_valid && !i_down_req_ready))
          assert (o_down_req_valid && o_down_req_id == $past(o_down_req_id));
      end
      release_due <= issue;
      write_release_due <= issue && write_op[issue_slot];
      release_slot <= issue_slot;
      assert (o_probe_release_valid == release_due);
      if (release_due) assert (o_probe_release_id == 8 + release_slot);
      assert (o_coh_release_valid == write_release_due);
      if (write_release_due) assert (o_coh_release_slot == release_slot);

      // Sample the complete downstream packet twice. A lock survives the
      // release and becomes reusable exactly as the matching reply appears.
      reply <= i_down_resp_valid;
      reply_id <= i_down_resp_id;
      reply_error <= i_down_resp_error;
      reply_data <= i_down_resp_rdata;
      due <= reply;
      due_id <= reply_id;
      due_error <= reply_error;
      due_data <= reply_data;
      assert (o_dma_resp_valid == due);
      if (due) begin
        assert (o_dma_resp_id == due_id);
        assert (o_dma_resp_error == due_error);
        assert (o_dma_resp_rdata == due_data);
      end

      for (int k = 0; k < 3; k++) begin
        if (i_probe_ack_valid && waiting[k]) phase[k] <= write_op[k] ? Invalidate : Issue;
        if (i_down_resp_valid && issued[k]) phase[k] <= Returning;
        if (returning[k]) phase[k] <= Free;
        for (int j = k + 1; j < 3; j++) begin
          if (live[k] && live[j]) begin
            assert (line[k] != line[j]);
            assert (tag[k] != tag[j]);
          end
        end
      end
    end
  end

  // Induction lemmas only. No assumptions depend on the implementation state.
  always_ff @(posedge i_clk) begin
    if (!i_rst) begin
      assert (dut.entry_valid == live);
      assert (reply == (|returning) && $onehot0(returning));
      assert (dut.down_resp_valid_q == reply);
      if (reply) begin
        assert (dut.down_resp_id_q == reply_id);
        assert (dut.down_resp_error_q == reply_error);
        assert (dut.down_resp_rdata_q == reply_data);
      end
      if (o_down_req_valid) assert (dut.out_slot_q == issue_slot);
      for (int k = 0; k < 3; k++) begin
        if (returning[k]) assert (tag[k] == reply_id);
        if (phase[k] == Admit || phase[k] == Invalidate) assert (write_op[k]);
        if (live[k]) begin
          assert (dut.id_q[k] == tag[k] && dut.line_q[k] == line[k]);
          assert (dut.write_q[k] == write_op[k]);
          if (write_op[k]) begin
            assert (dut.wdata_q[k] == data[k]);
            assert (dut.wstrb_q[k] == mask[k]);
          end
          assert (!dut.older_q[k][k]);
          for (int j = k + 1; j < 3; j++) begin
            if (live[j]) assert (dut.older_q[k][j] != dut.older_q[j][k]);
          end
        end
        if (phase[k] == Issue) begin
          assert (dut.state_q[k] == ((o_down_req_valid && owner[k]) ? 6 : 5));
        end else if (phase[k] == Returning) begin
          assert (dut.state_q[k] == 6);
        end else begin
          assert (dut.state_q[k] == phase[k]);
        end
      end
      if (full)
        assert (!(dut.older_q[0][1] == dut.older_q[1][2] &&
                          dut.older_q[1][2] == dut.older_q[2][0]));
    end
  end

  // Keep a history for a single write, including the return of its own
  // response. Also witness a later L2 request overtaking the first one.
  logic [2:0] stalls;
  logic seen_issue, first_pending;
  logic [2:0] first_id;
  always_ff @(posedge i_clk) begin
    if (i_rst || !live[0]) begin
      stalls <= '0;
    end else begin
      if (o_probe_req_valid && probe_slot == 0 && !i_probe_req_ready) stalls[0] <= 1;
      if (o_coh_inval_valid && o_coh_inval_slot == 0 && !i_coh_inval_done) stalls[1] <= 1;
      if (o_down_req_valid && issue_slot == 0 && !i_down_req_ready) stalls[2] <= 1;
      c_write_stalls : cover (returning[0] && write_op[0] && &stalls);
    end
    if (i_rst) begin
      seen_issue <= 0;
      first_pending <= 0;
    end else begin
      // Use only the first issue since reset. Any other reply necessarily
      // belongs to a later issue, even if earlier slots have been reused.
      if (!seen_issue && issue) begin
        seen_issue <= 1;
        first_pending <= 1;
        first_id <= o_down_req_id;
      end
      if (first_pending && i_down_resp_valid && first_id == i_down_resp_id) first_pending <= 0;
      c_overtake : cover (first_pending && i_down_resp_valid && i_down_resp_id != first_id);
    end
  end

  // Distinguish each stalled stage and witness release with another free
  // slot, so the same-line rejection cannot be explained by a full table.
  always_ff @(posedge i_clk) begin
    if (!i_rst) begin
      c_full : cover (full && i_dma_req_valid && !(|conflict) && !o_dma_req_ready);
      c_probe :
      cover (full && o_probe_req_valid && !i_probe_req_ready &&
                       i_coh_inval_done && i_down_req_ready);
      c_inval :
      cover (o_coh_inval_valid && !i_coh_inval_done && i_probe_req_ready && i_down_req_ready);
      c_issue :
      cover (o_down_req_valid && !i_down_req_ready && i_probe_req_ready && i_coh_inval_done);
      c_collision :
      cover (!full && o_coh_release_valid && i_dma_req_valid &&
                           conflict[o_coh_release_slot] && !(|reused) && !o_dma_req_ready);
      c_return_pair : cover (due && reply && due_id != reply_id && due_error != reply_error);
      c_last_first : cover (full && returning[2] && phase[0] == InFlight && phase[1] == InFlight);
    end
  end
endmodule
