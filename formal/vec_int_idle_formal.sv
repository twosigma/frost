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

// Bound to vec_int_exec with streaming issue, for every instruction it can be
// given: once idle, the executor stays idle until it accepts an instruction, and
// it offers a handoff only while it is busy. vec_fp_exclusive assumes both. This
// proof assumes in return that an instruction arrives only at an idle or finishing
// executor, or as a stream that replaces one whose last read is under way.
//
// Stream results return through fixed pipelines, so the executor is busy as long
// as a tag travels in one of them. The checks before p_quiet relate those tags
// to the state and to the one-hot position of the last read. The register file,
// multiplier, reduction and divide units have free outputs.
module vec_int_idle_formal (
    input logic i_clk,
    input logic i_rst,
    input logic i_valid,
    input logic [31:0] i_insn,
    input logic [15:0] i_vl,
    input logic [15:0] i_vstart,
    input logic o_idle,
    input logic o_finishing,
    input logic o_stream_ready,
    input logic idle,
    input logic prepare,
    input logic product_feed,
    input logic product_wait,
    input logic reduction_feed,
    input logic reduction_wait,
    input logic starts_stream,
    // Product and reduction tags, youngest in bit 0, and the last read's position.
    input logic [8:0] product_tags,
    input logic [7:0] reduction_tags,
    input logic [8:0] final_read_q
);
  `include "vec_stream_form.svh"
  logic past = 1'b0, quiet_q, finishing_q;
  always_ff @(posedge i_clk) begin
    past <= 1'b1;
    quiet_q <= i_rst || (o_idle && !i_valid);
    finishing_q <= !i_rst && o_finishing;
  end
  logic drained, stepping, streams, one_read;
  logic [8:0] younger;
  assign drained = product_tags == '0 && reduction_tags == '0;
  assign stepping = !(idle || prepare || product_feed || product_wait || reduction_feed ||
                      reduction_wait);
  assign streams = stream_form(i_insn, i_vl, i_vstart);
  assign one_read = $onehot(final_read_q);
  // The positions behind the last read. No tag may be there.
  assign younger = final_read_q - 9'd1;
  always_comb begin
    if (!past) assume (i_rst);
    assume (!i_valid || o_idle || o_finishing || (o_stream_ready && streams));
    if (past) begin
      if (idle) p_idle : assert (drained && final_read_q[7:0] == '0);
      if (stepping) p_stepping : assert (drained && final_read_q == '0);
      if (prepare) p_prepare : assert (final_read_q == '0 && (drained || starts_stream));
      if (product_feed || reduction_feed) p_feed : assert (final_read_q == '0);
      if (reduction_feed) p_reduction_feed : assert (!product_tags[0]);
      if (product_wait || reduction_wait) begin
        p_wait :
        assert (one_read && (product_tags & younger) == '0 &&
                ({1'b0, reduction_tags} & younger) == '0);
      end
      if (reduction_wait) begin
        p_reduction_wait : assert (!final_read_q[8] && (product_tags & {younger[7:0], 1'b1}) == '0);
      end
      p_quiet : assert (!quiet_q || o_idle);
      p_offer : assert (!(o_finishing || o_stream_ready) || !o_idle);
      c_replace : cover (i_valid && o_stream_ready && !o_finishing && reduction_wait);
      c_drain : cover (o_idle && finishing_q);
    end
  end
endmodule

bind vec_int_exec vec_int_idle_formal idle_contract (
    .i_clk,
    .i_rst,
    .i_valid,
    .i_insn,
    .i_vl,
    .i_vstart,
    .o_idle,
    .o_finishing,
    .o_stream_ready,
    .idle(state == IDLE),
    .prepare(state == PRE),
    .product_feed(state == GM_LAUNCH),
    .product_wait(state == GM_WAIT),
    .reduction_feed(state == GR_FEED),
    .reduction_wait(state == GR_WAIT),
    .starts_stream(body && !offset_start && (grp_mul_op || reduce_op)),
    .product_tags({gm_valid_q, gm_read_q}),
    .reduction_tags({red_last_sr_q, red_read_q}),
    .final_read_q
);
