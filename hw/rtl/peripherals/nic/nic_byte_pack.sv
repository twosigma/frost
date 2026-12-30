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
 * nic_byte_pack: places a frame's 8-byte beats into 32-byte line writes at
 * any byte address.
 *
 * Input byte j of the frame lands at address A + j for j < LIMIT, with no
 * other strobe set (A = i_addr and LIMIT = i_limit, both taken at
 * i_start). Beats arrive on the valid/ready input, each with its byte count
 * (1..8, only the last beat may be short) and a last flag. The engine keeps
 * at most one frame in the packer at a time.
 *
 * The two-line window starts at the line containing A. Rotate each beat by A
 * mod 8 within eight lanes. Wrapped lanes go to chunk pos/8 + 1 and the rest
 * to chunk pos/8 in the two-line window. Full nonfinal beats preserve
 * rotation.
 * When pos reaches the upper line, issue the completed lower line and shift
 * the window down. The last beat flushes both lines. Empty lines are skipped;
 * strobes cover only bytes below LIMIT. The engine reports truncation.
 *
 * A register holds each line write until the front-end accepts it. A
 * two-beat input queue keeps ready independent of rotation, byte limits and
 * line-write backpressure; it accepts one beat per cycle until the queue
 * fills behind a stalled completed line. Start and flush discard both
 * queued beats.
 */
module nic_byte_pack #(
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned LINE_BYTES = 32
) (
    input logic i_clk,
    input logic i_rst,

    // Frame start: latches the address and the byte limit, clears the window.
    // Flush: the frame is abandoned; the window and a waiting write are dropped.
    input logic                  i_flush,
    input logic                  i_start,
    input logic [ADDR_WIDTH-1:0] i_addr,
    input logic [          15:0] i_limit,

    // Beats.
    input  logic        i_beat_valid,
    output logic        o_beat_ready,
    input  logic [63:0] i_beat_data,
    input  logic [ 3:0] i_beat_bytes,  // 1..8
    input  logic        i_beat_last,

    // Line writes.
    output logic                    o_wr_valid,
    input  logic                    i_wr_ready,
    output logic [  ADDR_WIDTH-1:0] o_wr_addr,
    output logic [LINE_BYTES*8-1:0] o_wr_wdata,
    output logic [  LINE_BYTES-1:0] o_wr_wstrb,

    output logic o_busy  // a frame is in the packer (until its last write left)
);

`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) reset_seen_q <= 1'b1;
`endif
  localparam int unsigned OffsetBits  = $clog2(LINE_BYTES);
  localparam int unsigned WindowBytes = 2 * LINE_BYTES;
  localparam int unsigned NumChunks   = WindowBytes / 8;

  function automatic logic [7:0] mk_room_mask(input logic [15:0] r);
    for (int j = 0; j < 8; j++) mk_room_mask[j] = (r[15:3] != 13'd0) || (r[2:0] > 3'(j));
  endfunction

  // ---- frame state ---------------------------------------------------------------
  logic [ADDR_WIDTH-1:0] win_base_q;  // line address of window byte 0
  logic [2:0] rot_q;  // A mod 8
  logic [7:0] rot_wrap_q;  // lane < rot_q (lands in chunk pos/8 + 1)
  logic [OffsetBits:0] pos_q;  // next byte's position in the window (0..63)
  logic [NumChunks-1:0] chunk_eq_q;  // one-hot decode of pos_q[OffsetBits:3]
  logic [15:0] room_q;  // bytes still allowed before LIMIT
  logic [7:0] room_mask_q;  // bit j = (j < room_q)
  logic active_q, flushing_q, lower_any_q;
  logic [7:0] win_data_q[WindowBytes];
  logic [WindowBytes-1:0] win_strb_q;

  // ---- input queue ----------------------------------------------------------------
  // Two slots decouple ready from beat processing and write backpressure.
  // After the last beat is queued, ready stays low until i_start; active_q
  // stays high until that beat is placed.
  logic accepting_q;
  logic [1:0] beat_count_q;
  logic beat_rd_q, beat_wr_q;
  logic [63:0] beat_data_q[2];
  logic [3:0] beat_bytes_q[2];
  logic [7:0] beat_keep_q[2];
  logic beat_last_q[2];
  logic [63:0] beat_data;
  logic [3:0] beat_bytes;
  logic [7:0] beat_keep;
  logic beat_last, beat_push, beat_fire;
  assign beat_data = beat_data_q[beat_rd_q];
  assign beat_bytes = beat_bytes_q[beat_rd_q];
  assign beat_keep = beat_keep_q[beat_rd_q];
  assign beat_last = beat_last_q[beat_rd_q];
  assign o_beat_ready = accepting_q && !beat_count_q[1];
  assign beat_push = i_beat_valid && o_beat_ready;

  always_ff @(posedge i_clk) begin
    if (i_rst || i_flush || i_start) begin
      accepting_q  <= !i_rst && !i_flush && i_start;
      beat_count_q <= '0;
      beat_rd_q    <= 1'b0;
      beat_wr_q    <= 1'b0;
    end else begin
      beat_count_q <= beat_count_q + 2'(beat_push) - 2'(beat_fire);
      if (beat_push) begin
        beat_wr_q <= !beat_wr_q;
        if (i_beat_last) accepting_q <= 1'b0;
      end
      if (beat_fire) beat_rd_q <= !beat_rd_q;
    end
  end

  always_ff @(posedge i_clk) begin
    if (beat_push) begin
      beat_data_q[beat_wr_q]  <= i_beat_data;
      beat_bytes_q[beat_wr_q] <= i_beat_bytes;
      beat_last_q[beat_wr_q]  <= i_beat_last;
      for (int j = 0; j < 8; j++) beat_keep_q[beat_wr_q][j] <= (j < int'(i_beat_bytes));
    end
  end

  // ---- beat rotation and placement -------------------------------------------------
  // Rotate the 8 beat bytes cyclically by rot_q. Lanes below rot_q wrap into
  // chunk pos/8 + 1; the rest stay in chunk pos/8.
  logic [7:0] byte_keep;
  assign byte_keep = beat_keep & room_mask_q;
  logic [3:0] bytes_kept_now;  // bytes of this beat that fit under the limit
  always_comb begin
    bytes_kept_now = '0;
    for (int j = 0; j < 8; j++) begin
      if (byte_keep[j]) bytes_kept_now = 4'(j + 1);
    end
  end

  logic [7:0] rot8[8];
  logic [7:0] rot8_en;
  always_comb begin
    for (int lane = 0; lane < 8; lane++) begin
      logic [2:0] src;
      src = 3'(lane) - rot_q;
      rot8[lane]    = beat_data[src*8+:8];
      rot8_en[lane] = byte_keep[src];
    end
  end

  logic [7:0] win_data_n[WindowBytes];
  logic [WindowBytes-1:0] win_strb_n;
  always_comb begin
    // The window as if the queue's head beat were placed (committed only on beat_fire).
    for (int c = 0; c < int'(NumChunks); c++) begin
      for (int lane = 0; lane < 8; lane++) begin
        logic hit_b;
        hit_b = rot8_en[lane] && (rot_wrap_q[lane] ? ((c > 0) && chunk_eq_q[c-1]) : chunk_eq_q[c]);
        win_data_n[8*c+lane] = hit_b ? rot8[lane] : win_data_q[8*c+lane];
        win_strb_n[8*c+lane] = hit_b || win_strb_q[8*c+lane];
      end
    end
  end

  // ---- output register -------------------------------------------------------------
  logic out_valid_q;
  logic [ADDR_WIDTH-1:0] out_addr_q;
  logic [LINE_BYTES*8-1:0] out_wdata_q;
  logic [LINE_BYTES-1:0] out_wstrb_q;
  assign o_wr_valid = out_valid_q;
  assign o_wr_addr  = out_addr_q;
  assign o_wr_wdata = out_wdata_q;
  assign o_wr_wstrb = out_wstrb_q;
  // Issue only into an empty output register, without a same-cycle bypass.
  logic out_free;
  assign out_free = !out_valid_q;

  // A queued beat is placed when the packer is active, not flushing, and the lower
  // line can be issued this cycle if the beat completes it.
  logic lower_complete_after;  // the lower line is complete once this beat is placed
  logic [OffsetBits:0] pos_after, pos_wrap;
  assign pos_after = pos_q + (OffsetBits + 1)'(beat_bytes);
  assign pos_wrap = pos_after - (OffsetBits + 1)'(LINE_BYTES);
  assign lower_complete_after = (pos_after >= (OffsetBits + 1)'(LINE_BYTES)) || beat_last;
  // Skip completed lines with no strobes. A beat adds a lower-line byte
  // exactly when it is nonempty, below LIMIT, and its first byte lands below
  // LINE_BYTES. That position is chunk_base + rot_q, so pos_q's top bit
  // suffices to choose the half.
  logic beat_adds_lower;
  assign beat_adds_lower = !pos_q[OffsetBits] && beat_keep[0] && room_mask_q[0];
  logic lower_issue;
  assign lower_issue = lower_complete_after && (lower_any_q || beat_adds_lower);
`ifndef SYNTHESIS
  always_ff @(posedge i_clk) begin
    if (reset_seen_q && !i_rst && (|beat_count_q) && active_q) begin
      assert (lower_issue == (lower_complete_after && (|win_strb_n[LINE_BYTES-1:0])))
      else $error("lower_issue diverged from the placed-strobe form");
    end
  end
`endif
  assign beat_fire = (|beat_count_q) && active_q && !flushing_q && (!lower_issue || out_free);

  assign o_busy = active_q || flushing_q || out_valid_q;

  logic [15:0] room_next;
  logic upper_any_after;
  assign room_next = room_q - 16'(bytes_kept_now);
  assign upper_any_after = |win_strb_n[WindowBytes-1:LINE_BYTES];

  // Control state reset/flushed synchronously.
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      active_q    <= 1'b0;
      flushing_q  <= 1'b0;
      out_valid_q <= 1'b0;
      win_strb_q  <= '0;
      lower_any_q <= 1'b0;
      pos_q       <= '0;
      chunk_eq_q  <= NumChunks'(1);
      room_q      <= '0;
      room_mask_q <= '0;
    end else begin
      if (out_valid_q && i_wr_ready) out_valid_q <= 1'b0;

      if (i_flush) begin
        active_q    <= 1'b0;
        flushing_q  <= 1'b0;
        out_valid_q <= 1'b0;
        win_strb_q  <= '0;
        lower_any_q <= 1'b0;
      end else if (i_start) begin
        active_q    <= 1'b1;
        flushing_q  <= 1'b0;
        pos_q       <= (OffsetBits + 1)'(i_addr[OffsetBits-1:0]);
        chunk_eq_q  <= NumChunks'(1) << i_addr[OffsetBits-1:3];
        room_q      <= i_limit;
        room_mask_q <= mk_room_mask(i_limit);
        win_strb_q  <= '0;
        lower_any_q <= 1'b0;
      end else if (beat_fire) begin
        room_q      <= room_next;
        room_mask_q <= mk_room_mask(room_next);
        if (lower_complete_after) begin
          // Issue the lower line if it holds a byte; shift the window down one line.
          if (lower_issue) out_valid_q <= 1'b1;
          win_strb_q  <= {{LINE_BYTES{1'b0}}, win_strb_n[WindowBytes-1:LINE_BYTES]};
          lower_any_q <= upper_any_after;
          pos_q       <= pos_wrap;
          chunk_eq_q  <= NumChunks'(1) << pos_wrap[OffsetBits:3];
          if (beat_last) begin
            // The upper half may still hold bytes: flush it next.
            active_q   <= 1'b0;
            flushing_q <= upper_any_after;
          end
        end else begin
          win_strb_q  <= win_strb_n;
          lower_any_q <= lower_any_q || beat_adds_lower;
          pos_q       <= pos_after;
          chunk_eq_q  <= NumChunks'(1) << pos_after[OffsetBits:3];
        end
      end else if (flushing_q && out_free) begin
        out_valid_q <= 1'b1;
        win_strb_q  <= '0;
        lower_any_q <= 1'b0;
        flushing_q  <= 1'b0;
      end
    end
  end

  // Datapath registers guarded by win_strb_q and out_valid_q: keep i_rst,
  // i_flush and beat placement logic off the output register enables.
  always_ff @(posedge i_clk) begin
    if (i_start) begin
      win_base_q <= {i_addr[ADDR_WIDTH-1:OffsetBits], {OffsetBits{1'b0}}};
      rot_q      <= i_addr[2:0];
      for (int lane = 0; lane < 8; lane++) rot_wrap_q[lane] <= (lane < int'(i_addr[2:0]));
    end else if (beat_fire && lower_complete_after) begin
      win_base_q <= win_base_q + ADDR_WIDTH'(LINE_BYTES);
    end

    if (beat_fire) begin
      for (int b = 0; b < int'(LINE_BYTES); b++) begin
        win_data_q[b] <= lower_complete_after ? win_data_n[LINE_BYTES+b] : win_data_n[b];
        win_data_q[LINE_BYTES+b] <= win_data_n[LINE_BYTES+b];
      end
    end

    if (out_free) begin
      out_addr_q <= win_base_q;
      for (int b = 0; b < int'(LINE_BYTES); b++) begin
        out_wdata_q[b*8+:8] <= flushing_q ? win_data_q[b] : win_data_n[b];
      end
      out_wstrb_q <= flushing_q ? win_strb_q[LINE_BYTES-1:0] : win_strb_n[LINE_BYTES-1:0];
    end
  end
endmodule : nic_byte_pack
