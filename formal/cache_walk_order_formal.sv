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

// One obligation per accepted walk. Only the peer replies are constrained.
// Offers may change while blocked and neither ready has a fairness assumption.
module cache_walk_order_formal (
    input logic i_clk,
    input logic i_rst,
    input logic i_walk_req_valid,
    input logic [31:0] i_walk_req_addr,
    input logic [1:0] i_walk_req_id,
    input logic i_probe_req_ready,
    input logic i_probe_ack_valid,
    input logic i_down_req_ready,
    input logic i_down_resp_valid,
    input logic [1:0] i_down_resp_id,
    input logic i_down_resp_error,
    input logic [255:0] i_down_resp_rdata
);
  logic o_walk_req_ready, o_walk_resp_valid, o_walk_resp_error;
  logic [1:0] o_walk_resp_id, o_down_req_id;
  logic [255:0] o_walk_resp_rdata;
  logic o_probe_req_valid, o_probe_release_valid, o_down_req_valid;
  logic [31:0] o_probe_req_addr, o_down_req_addr;
  logic [3:0] o_probe_req_id;
  walker_coherence_sequencer dut (.*);

  logic started = 0;
  logic live, probed, acknowledged, issued, release_due;
  logic [31:0] line;
  logic [ 1:0] tag;
  logic probe_stall, read_stall, unaligned;
  wire accept = i_walk_req_valid && o_walk_req_ready;
  wire probe = o_probe_req_valid && i_probe_req_ready;
  wire issue = o_down_req_valid && i_down_req_ready;

  always_ff @(posedge i_clk) begin
    started <= 1;
    if (!started) assume (i_rst);
    if (i_rst) begin
      live <= 0;
      probed <= 0;
      acknowledged <= 0;
      issued <= 0;
      release_due <= 0;
    end else begin
      // The L1D demux returns only this probe's ack. L2 echoes the fired ID.
      if (i_probe_ack_valid) assume (probed && !acknowledged);
      if (i_down_resp_valid) assume (issued && i_down_resp_id == tag);

      if (accept) begin
        live <= 1;
        line <= i_walk_req_addr & 32'hffff_ffe0;
        tag <= i_walk_req_id;
        unaligned <= |i_walk_req_addr[4:0];
        probe_stall <= 0;
        read_stall <= 0;
      end
      if (o_probe_req_valid && !i_probe_req_ready) probe_stall <= 1;
      if (o_down_req_valid && !i_down_req_ready) read_stall <= 1;
      if (probe) probed <= 1;
      if (i_probe_ack_valid) acknowledged <= 1;
      if (issue) issued <= 1;
      release_due <= issue;
      if (i_down_resp_valid) begin
        live <= 0;
        probed <= 0;
        acknowledged <= 0;
        issued <= 0;
      end

      assert (o_walk_req_ready == !live);
      assert (o_probe_req_valid == (live && !probed));
      if (o_probe_req_valid) assert (o_probe_req_addr == line && o_probe_req_id == 11);
      assert (o_down_req_valid == (acknowledged && !issued));
      if (o_down_req_valid) begin
        assert (live && probed && acknowledged);
        assert (o_down_req_addr == line && o_down_req_id == tag);
      end
      assert (o_probe_release_valid == release_due);
      assert (o_walk_resp_valid == i_down_resp_valid);
      if (o_walk_resp_valid) begin
        assert (live && issued && o_walk_resp_id == tag);
        assert (o_walk_resp_error == i_down_resp_error);
        assert (o_walk_resp_rdata == i_down_resp_rdata);
      end

      // Strengthen induction over arbitrary latency between handshakes.
      assert ((!issued || acknowledged) && (!acknowledged || probed) && (!probed || live));
      assert (dut.state_q == (issued ? 4 : acknowledged ? 3 : probed ? 2 : live ? 1 : 0));
      if (live) assert ({dut.line_q, 5'b0} == line && dut.id_q == tag);
      c_stalled_read :
      cover (o_walk_resp_valid && !o_walk_resp_error && unaligned &&
                              probe_stall && read_stall && tag == 3 && o_walk_resp_rdata[255]);
      c_stalled_error :
      cover (o_walk_resp_valid && o_walk_resp_error && probe_stall &&
                               read_stall && i_walk_req_valid && i_walk_req_id != tag);
    end
  end
endmodule
