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

// A byte queue at the two handshakes. A queued end marker closes the
// queue to new bytes until the FIFO takes the rest of that frame.
module nic_tx_beat_merge_formal (
    input logic        i_clk,
    input logic        i_rst,
    input logic        i_flush,
    input logic        i_in_valid,
    input logic [63:0] i_in_data,
    input logic [ 3:0] i_in_bytes,
    input logic        i_seg_last,
    input logic        i_frame_end,
    input logic        i_out_ready
);
  logic o_in_ready, o_out_valid, o_busy;
  logic [63:0] o_out_data;
  logic [ 3:0] o_out_code;
  nic_tx_beat_merge dut (.*);

  logic started = 1'b0;
  logic [2:0] count;
  logic [55:0] queue_bytes;
  logic closed;
  wire push = i_in_valid && o_in_ready;
  wire pop = o_out_valid && i_out_ready;
  wire last = i_seg_last && i_frame_end;

  // Preview the entire stream before removing an output beat. Unused
  // input lanes are arbitrary. They must never become part of the queue.
  logic [119:0] stream;
  wire [3:0] size = {1'b0, count} + (i_in_valid && !closed ? i_in_bytes : 4'd0);
  wire complete = closed || (i_in_valid && last);
  wire offer = complete || size >= 8;
  always_comb begin
    stream = '0;
    for (int j = 0; j < 7; j++) begin
      if (j < count) stream[8*j+:8] = queue_bytes[8*j+:8];
    end
    for (int j = 0; j < 8; j++) begin
      if (i_in_valid && !closed && j < i_in_bytes) stream[8*(int'(count)+j)+:8] = i_in_data[8*j+:8];
    end
  end

  always_ff @(posedge i_clk) begin
    started <= 1'b1;
    if (!started) assume (i_rst);
    if (i_in_valid) begin
      assume (i_in_bytes >= 1 && i_in_bytes <= 8);
      assume (i_seg_last || i_in_bytes == 8);
    end
    if (i_rst || i_flush) begin
      count <= '0;
      queue_bytes <= '0;
      closed <= 1'b0;
    end else if (push || pop) begin
      // A pop consumes the first eight bytes or the entire short final beat.
      count <= pop && size < 8 ? 3'd0 : size[2:0];
      queue_bytes <= pop ? stream[119:64] : stream[55:0];
      closed <= complete && size > 8;
    end
  end

  always_comb begin
    if (started) begin
      // Strengthen induction with the representation of the unconsumed
      // prefix. The queue above never reads any internal state.
      assert (dut.held_n_q == (closed ? 0 : count));
      assert (dut.tail_q == closed);
      if (closed) begin
        assert (count != 0 && dut.tail_n_q == count);
        assert (dut.tail_q_data == {8'b0, queue_bytes});
      end else begin
        for (int j = 0; j < 7; j++) begin
          if (j < count) assert (dut.held_q[8*j+:8] == queue_bytes[8*j+:8]);
        end
      end

      assert (o_busy == closed);
      if (i_in_valid) assert (o_in_ready == (!closed && (!offer || i_out_ready)));
      assert (o_out_valid == offer);
      if (offer) begin
        p_bytes : assert (o_out_data == stream[63:0]);
        p_last : assert (o_out_code[3] == (complete && size <= 8));
        p_length : assert ({1'b0, o_out_code[2:0]} + 4'd1 == (size < 8 ? size : 4'd8));
      end
    end
  end

  // Reach a poisoned short segment, an overflowing final beat and a
  // stalled tail with a successor waiting. Also abort both kinds of residue.
  logic stalled, flushed, finished;
  logic tail_wait;
  logic [67:0] tail_word;
  always_ff @(posedge i_clk) begin
    tail_wait <= !i_rst && !i_flush && closed && !i_out_ready;
    tail_word <= {o_out_code, o_out_data};
    if (started && tail_wait) begin
      p_stalled_tail : assert (o_out_valid && {o_out_code, o_out_data} == tail_word);
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      stalled  <= 1'b0;
      flushed  <= 1'b0;
      finished <= 1'b0;
    end else begin
      stalled  <= !i_flush && closed && i_in_valid && !i_out_ready;
      flushed  <= i_flush && count != 0 && !closed;
      finished <= !i_flush && stalled && closed && pop;
      if (started) begin
        poisoned : cover (!i_flush && push && !last && i_in_bytes == 3 && (&i_in_data[63:24]));
        longest_tail : cover (!i_flush && push && last && size == 15 && pop);
        exact_end : cover (!i_flush && push && last && count != 0 && size == 8 && pop);
        next_frame : cover (!i_flush && finished && push && last && pop);
        after_flush : cover (!i_flush && flushed && push && last && i_in_bytes == 1 && pop);
        flush_tail : cover (i_flush && closed && !i_out_ready);
      end
    end
  end
endmodule : nic_tx_beat_merge_formal
