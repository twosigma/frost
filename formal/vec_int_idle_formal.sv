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
module vec_int_idle_formal #(
    parameter int unsigned VLEN = 256
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_valid,
    input logic [31:0] i_insn,
    input logic [15:0] i_vl,
    input logic [15:0] i_vstart,
    input logic o_idle,
    input logic o_we,
    input logic last_reduction,
    input logic [1:0] sew_q,
    input logic [2:0] red_stages_q,
    input logic [2:0] red_stages_cur,
    input logic o_finishing,
    input logic o_stream_ready,
    input logic stream_last_q,
    input logic [6:0] rd_beat_q,
    input logic [6:0] rd_last_q,
    input logic idle,
    input logic prepare,
    input logic product_feed,
    input logic product_wait,
    input logic reduction_feed,
    input logic reduction_wait,
    input logic fixed_wait,
    input logic fixed_feed,
    input logic [8:0] fixed_tags,
    input logic [8:0] fixed_last,
    input logic fixed_valid,
    input logic fixed_final,
    input logic fractional,
    input logic starts_stream,
    // Reads advance from bit zero. The arithmetic tags indicate time to write.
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
  logic [8:0] younger, red_window;
  // The marker keeps shifting after an early return. Only positions up
  // through the selected return slot can represent work in flight.
  assign red_window = (9'd1 << ({1'b0, red_stages_q} + 4'd2)) - 9'd1;

  // Independently schedule the write from the last read. There are
  // two read stages, three to six arithmetic stages and a
  // registered write. An accepted replacement does not cancel that write.
  // A 128-bit executor reduces two 64-bit lanes, wider ones reduce four.
  // Count levels from SEW independently of the executor's stage select.
  wire [2:0] expected_stages = VLEN == 128 ? 3'd6 - {1'b0, sew_q} :
                               sew_q == 3 ? 3'd4 : sew_q == 2 ? 3'd5 : 3'd6;
  localparam int unsigned MinStages = VLEN == 128 ? 3 : 4;
  logic [8:0] due_q;
  logic [8:0] single_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      due_q <= '0;
      single_q <= '0;
    end else begin
      due_q <= due_q >> 1;
      single_q <= i_valid ? '0 : single_q >> 1;
      if (last_reduction) begin
        case (expected_stages)
          3'd3: {single_q[5], due_q[5]} <= {prepare, 1'b1};
          3'd4: {single_q[6], due_q[6]} <= {prepare, 1'b1};
          3'd5: {single_q[7], due_q[7]} <= {prepare, 1'b1};
          default: {single_q[8], due_q[8]} <= {prepare, 1'b1};
        endcase
      end
    end
  end
  assign drained = product_tags == '0 && reduction_tags == '0;
  assign stepping = !(idle || prepare || product_feed || product_wait || reduction_feed ||
                      reduction_wait);
  assign streams = stream_form(i_insn, i_vl, i_vstart);
  assign one_read = $onehot(final_read_q);
  // The positions behind the last read. No tag may be there.
  assign younger = final_read_q - 9'd1;
  always_comb begin
    if (!past) assume (i_rst);
    assume (i_rst || !i_valid || o_idle || o_finishing || (o_stream_ready && streams));
    if (past) begin
      if (idle)
        p_idle : assert (drained && $onehot0(final_read_q) && (final_read_q & red_window) == '0);
      // Before shifting, a shorter reduction must not claim a slot
      // that an earlier last read will reach on the same edge.
      p_no_red_collide :
      assert (!(last_reduction && (expected_stages == 3 ? due_q[6] :
          expected_stages == 4 ? due_q[7] : expected_stages == 5 ? due_q[8] : 1'b0)));
      // No younger beat may survive the final packed arithmetic write.
      if (!fixed_feed && !fixed_wait) assert (fixed_tags == 0 && !fixed_valid);
      if (!fractional) assert (fixed_tags[8:5] == 0);
      for (int k = 0; k < 9; k++)
      if (fixed_tags[k] && fixed_last[k])
        assert (fixed_wait && (fixed_tags & ((9'd1 << k) - 9'd1)) == 0);
      if (fixed_valid && fixed_final) assert (fixed_wait && fixed_tags == 0);
      // A wait always has a final read advancing toward writeback.
      if (fixed_wait)
        p_progress : assert (|(fixed_tags & fixed_last) || (fixed_valid && fixed_final));
      p_return : assert (reduction_tags[7] == due_q[1]);
      p_write : assert (!due_q[0] || o_we);
      if (single_q[0]) p_single : assert (o_we && o_finishing);
      c_single : cover (single_q[0] && o_finishing && sew_q == 0);
      c_early : cover (single_q[0] && o_finishing && sew_q == 3);
      if (stepping) p_stepping : assert (drained && final_read_q == '0);
      if (prepare) p_prepare : assert (final_read_q == '0 && (drained || starts_stream));
      if (product_feed || reduction_feed) begin
        p_feed : assert (final_read_q == '0);
        // The handoff flag describes the current read even when a
        // paired read pauses a multiply on its last beat.
        p_stream_last : assert (stream_last_q == (rd_beat_q == rd_last_q));
      end
      // PRE captures the stage count. It must still describe the
      // instruction when a long feed reaches its last read.
      if (reduction_feed || reduction_wait) p_stages : assert (red_stages_q == expected_stages);
      if (reduction_feed)
        p_reduction_feed : assert (!product_tags[0] && red_stages_q == red_stages_cur);
      if (product_wait || reduction_wait) begin
        p_wait :
        assert (one_read && (product_tags & younger) == '0 &&
                ({1'b0, reduction_tags} & younger) == '0);
      end
      if (reduction_wait) begin
        // A shorter reduction must leave correspondingly fewer product
        // stages outstanding. Products have seven arithmetic stages.
        p_reduction_wait :
        assert (red_stages_q inside {[MinStages:6]} && (final_read_q & red_window) != '0 &&
                (product_tags & ((final_read_q << (7 - red_stages_q)) - 9'd1)) == '0);
      end
      // The idle output has its own register, prepared one step ahead.
      p_decode : assert (o_idle == (idle && !o_we));
      p_quiet : assert (!quiet_q || o_idle);
      p_offer : assert (!(o_finishing || o_stream_ready) || !o_idle);
      c_replace : cover (i_valid && o_stream_ready && !o_finishing && reduction_wait);
      c_drain : cover (o_idle && finishing_q);
    end
  end
endmodule

bind vec_int_exec vec_int_idle_formal #(
    .VLEN(VLEN)
) idle_contract (
    .i_clk,
    .i_rst,
    .i_valid,
    .i_insn,
    .i_vl,
    .i_vstart,
    .o_idle,
    .o_we,
    .last_reduction(rd_red && rd_last),
    .sew_q,
    .red_stages_q,
    .red_stages_cur,
    .o_finishing,
    .o_stream_ready,
    .stream_last_q,
    .rd_beat_q,
    .rd_last_q,
    .idle(state == IDLE),
    .prepare(state == PRE),
    .product_feed(state == GM_LAUNCH),
    .product_wait(state == GM_WAIT),
    .reduction_feed(state == GR_FEED),
    .reduction_wait(state == GR_WAIT),
    .fixed_wait(state == FX_WAIT),
    .fixed_feed(state == FX_FEED),
    .fixed_tags(fx_pipe_q),
    .fixed_last({fx_last_pipe_q, ex_q.last, r1_q.last}),
    .fixed_valid(fx_valid_q),
    .fixed_final(fx_last_q),
    .fractional,
    .starts_stream(body && !offset_start && (grp_mul_op || reduce_op)),
    .product_tags({gm_valid_q, gm_read_q}),
    // Count down to bit zero in the arithmetic pipe. Reverse these
    // bits so an early exit skips positions in the advancing age mask.
    .reduction_tags({
      red_last_sr_q[0],
      red_last_sr_q[1],
      red_last_sr_q[2],
      red_last_sr_q[3],
      red_last_sr_q[4],
      red_last_sr_q[5],
      red_read_q
    }),
    .final_read_q
);
