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

/*
 * nic_completion: one ring's ordered status writes and error events.
 *
 * The engine can start the next descriptor as soon as we take this one.
 * Keep the write, including any RX checksum, until a successful response.
 * A retry has the same priority as the original write and never takes a
 * new descriptor. Only the RESET drain can abandon an accepted write.
 */
module nic_completion #(
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned LINE_BYTES = 32
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_stop,
`ifndef SYNTHESIS
`ifndef FORMAL
    input logic i_sim_hold = 1'b0,
`endif
`endif

    input  logic                  i_valid,
    output logic                  o_taken,
    output logic                  o_busy,
    input  logic [ADDR_WIDTH-1:0] i_addr,       // byte address of the status word
    input  logic [          31:0] i_word,
    input  logic [          15:0] i_bytes,
    input  logic                  i_write_pair,
    input  logic [          31:0] i_other_word, // RX checksum and, in wide mode, buffer length

    // Status writes have first choice of the engine's DMA request port.
    output logic                    o_req_valid,
    input  logic                    i_req_ready,
    output logic [  ADDR_WIDTH-1:0] o_req_addr,
    output logic [LINE_BYTES*8-1:0] o_req_wdata,
    output logic [  LINE_BYTES-1:0] o_req_wstrb,

    // All responses for this direction, one per cycle.
    input  logic        i_resp_valid,
    input  logic [ 1:0] i_resp_kind,
    input  logic        i_resp_error,
    input  logic        i_data_err_seen,
    output logic        o_desc_err,
    output logic        o_complete,
    output logic [ 2:0] o_complete_flags,
    output logic [15:0] o_complete_bytes
);
  localparam int unsigned OffsetBits = $clog2(LINE_BYTES);
  logic inflight_q, retry_q, status_resp, fire;
  logic [ADDR_WIDTH-1:0] addr_q, addr;
  logic [31:0] word_q, other_q, word, other;
  logic pair_q, pair;
  logic [63:0] data;
  logic [7:0] strb;
  logic [OffsetBits-1:0] offset;
  assign status_resp = i_resp_valid && (i_resp_kind == nic_pkg::ReqKindStatus);
  assign o_busy = inflight_q || retry_q;
  assign o_req_valid = !i_stop && !inflight_q && (retry_q || i_valid);
  assign fire = o_req_valid && i_req_ready;
  assign o_taken = fire && !retry_q;

  // Word 2 holds status in legacy mode and word 3 in extended mode.
  assign addr = retry_q ? addr_q : i_addr;
  assign word = retry_q ? word_q : i_word;
  assign other = retry_q ? other_q : i_other_word;
  assign pair = retry_q ? pair_q : i_write_pair;
  assign offset = {addr[OffsetBits-1:3], 3'b000};
  assign data = addr[2] ? {word, other} : {other, word};
  assign strb = pair ? 8'hFF : (addr[2] ? 8'hF0 : 8'h0F);
  assign o_req_addr = addr & ~ADDR_WIDTH'(LINE_BYTES - 1);
  assign o_req_wdata = (LINE_BYTES * 8)'(data) << (8 * offset);
  assign o_req_wstrb = LINE_BYTES'(strb) << offset;

  // Count a buffer failure on its first failed response, even if status
  // later fails too. Count each failed ring access independently. Only a
  // malformed descriptor needs an ERR count at completion.
  logic malformed_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      inflight_q       <= 1'b0;
      retry_q          <= 1'b0;
      o_complete       <= 1'b0;
      o_complete_flags <= '0;
      o_complete_bytes <= '0;
      o_desc_err       <= 1'b0;
    end else begin
      o_complete <= status_resp && !i_resp_error;
      o_desc_err <= !i_stop && i_resp_valid &&
          (i_resp_error ? (i_resp_kind != nic_pkg::ReqKindData || !i_data_err_seen) :
                          (status_resp && malformed_q));
      if (o_taken) begin
        addr_q <= i_addr;
        word_q <= i_word;
        other_q <= i_other_word;
        pair_q <= i_write_pair;
        o_complete_flags <= i_word[19:17];
        o_complete_bytes <= i_bytes;
        malformed_q <= i_word[nic_pkg::StatusBitErr] && !i_word[nic_pkg::StatusBitAbort] &&
            !i_data_err_seen;
      end
      if (fire) inflight_q <= 1'b1;
      if (fire || i_stop) retry_q <= 1'b0;
      if (status_resp) begin
        inflight_q <= 1'b0;
        retry_q <= i_resp_error && !i_stop;
      end
    end
  end

`ifndef SYNTHESIS
`ifndef FORMAL
  bit reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) begin
    if (i_rst) reset_seen_q <= 1'b1;
    if (!i_sim_hold && reset_seen_q && !i_rst && status_resp && !inflight_q)
`ifdef FROST_SIM_ASSERTIONS
      assert (1'b0) else
`endif
      $error("nic_completion: status response with no status write in flight");
  end
`endif
`endif
endmodule : nic_completion
