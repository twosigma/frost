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
 * nic_byte_unpack: turns 32-byte lines at any byte alignment into a frame's
 * contiguous 8-byte beats.
 *
 * The frame is the LEN bytes at address A, byte offset OFF inside its
 * first line (LEN = i_len and OFF = i_offset, both taken at i_start). The
 * engine keeps the line addresses and feeds the lines that cover
 * [A, A + LEN) in address order through the valid/ready line input. Every
 * beat carries 8 bytes except the last, which carries the remaining 1..8
 * bytes and the last flag. o_beat_data lane 0 is the lowest address.
 *
 * A two-line window holds the current and next lines. Each beat selects
 * 16 bytes at chunk pos/8 and rotates down by A mod 8, which stays constant
 * for the frame. The window advances when pos reaches the upper line; input
 * fills the freed half. Offer a beat only when all bytes it needs are present.
 * The last beat frees the window.
 */
module nic_byte_unpack #(
    parameter int unsigned LINE_BYTES = 32
) (
    input logic i_clk,
    input logic i_rst,

    input logic                          i_flush,   // abandon the frame, drop the window
    input logic                          i_start,
    input logic [$clog2(LINE_BYTES)-1:0] i_offset,
    input logic [                  15:0] i_len,

    // Lines, in address order.
    input  logic                    i_line_valid,
    output logic                    o_line_ready,
    input  logic [LINE_BYTES*8-1:0] i_line_data,

    // Beats.
    output logic        o_beat_valid,
    input  logic        i_beat_ready,
    output logic [63:0] o_beat_data,
    output logic [ 3:0] o_beat_bytes,
    output logic        o_beat_last,

    output logic o_busy
);
  localparam int unsigned OffsetBits  = $clog2(LINE_BYTES);
  localparam int unsigned WindowBytes = 2 * LINE_BYTES;

  function automatic logic [3:0] mk_beat_bytes(input logic [15:0] rem);
    mk_beat_bytes = (rem >= 16'd8) ? 4'd8 : rem[3:0];
  endfunction

  logic active_q;
  logic [2:0] rot_q;
  logic [OffsetBits:0] pos_q;  // next byte's position in the window
  logic [15:0] remaining_q;  // bytes still to deliver
  logic [3:0] beat_bytes_q;  // min(8, remaining_q)
  logic rem_nz_q;  // remaining_q != 0
  logic beat_last_q;  // remaining_q <= 8
  logic [OffsetBits+1:0] beat_end_q;  // pos_q + beat_bytes_q
  logic needs_lower_q;  // chunk_base < LINE_BYTES
  logic needs_upper_q;  // beat_end_q > LINE_BYTES
  logic crosses_q;  // beat_end_q >= LINE_BYTES
  logic [1:0] have_q;  // window halves present (bit 0 lower, bit 1 upper)
  logic [7:0] win_q[WindowBytes];

  // The next beat needs the chunk at pos and, when it straddles, the next
  // chunk; both must be in a half the window holds.
  logic [OffsetBits:0] chunk_base;
  assign chunk_base = {pos_q[OffsetBits:3], 3'b000};
  logic present;
  assign present = (!needs_lower_q || have_q[0]) && (!needs_upper_q || have_q[1]);

  // Take the next line into the first missing half.
  assign o_line_ready = active_q && !(&have_q);
  logic line_fire;
  assign line_fire = i_line_valid && o_line_ready;

  // Beat extraction: 16 bytes from the chunk pair, rotated down by rot.
  logic [7:0] pair[16];
  always_comb begin
    for (int i = 0; i < 16; i++) begin
      pair[i] = ((int'(chunk_base) + i) < int'(WindowBytes)) ? win_q[int'(chunk_base)+i] : 8'h00;
    end
    for (int j = 0; j < 8; j++) o_beat_data[j*8+:8] = pair[int'(rot_q)+j];
  end
  assign o_beat_valid = active_q && present && rem_nz_q;
  assign o_beat_bytes = beat_bytes_q;
  assign o_beat_last  = beat_last_q;
  logic beat_fire;
  assign beat_fire = o_beat_valid && i_beat_ready;

  assign o_busy = active_q;

  logic [1:0] have_n;
  always_comb begin
    have_n = have_q;
    if (line_fire) begin
      if (!have_q[0]) have_n[0] = 1'b1;
      else have_n[1] = 1'b1;
    end
  end

  logic [OffsetBits:0] pos_start, pos_next;
  logic [3:0] bb_start, bb_next;
  logic [15:0] rem_next;
  logic [OffsetBits+1:0] end_start, end_next;
  assign pos_start = (OffsetBits + 1)'(i_offset);
  assign bb_start = mk_beat_bytes(i_len);
  assign end_start = (OffsetBits + 2)'(pos_start) + (OffsetBits + 2)'(bb_start);

  assign rem_next = remaining_q - 16'(beat_bytes_q);
  assign bb_next = mk_beat_bytes(rem_next);
  assign pos_next = beat_last_q ? pos_q :
      (crosses_q ? (OffsetBits + 1)'(beat_end_q - (OffsetBits + 2)'(LINE_BYTES)) :
                   (OffsetBits + 1)'(beat_end_q));
  assign end_next = (OffsetBits + 2)'(pos_next) + (OffsetBits + 2)'(bb_next);

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      active_q      <= 1'b0;
      have_q        <= '0;
      pos_q         <= '0;
      remaining_q   <= '0;
      beat_bytes_q  <= '0;
      rem_nz_q      <= 1'b0;
      beat_last_q   <= 1'b1;
      beat_end_q    <= '0;
      needs_lower_q <= 1'b1;
      needs_upper_q <= 1'b0;
      crosses_q     <= 1'b0;
    end else begin
      if (i_flush) begin
        active_q      <= 1'b0;
        have_q        <= '0;
        remaining_q   <= '0;
        beat_bytes_q  <= '0;
        rem_nz_q      <= 1'b0;
        beat_last_q   <= 1'b1;
        beat_end_q    <= (OffsetBits + 2)'(pos_q);
        needs_lower_q <= !pos_q[OffsetBits];
        needs_upper_q <= ((OffsetBits + 2)'(pos_q) > (OffsetBits + 2)'(LINE_BYTES));
        crosses_q     <= ((OffsetBits + 2)'(pos_q) >= (OffsetBits + 2)'(LINE_BYTES));
      end else if (i_start) begin
        active_q      <= 1'b1;
        pos_q         <= pos_start;
        remaining_q   <= i_len;
        beat_bytes_q  <= bb_start;
        rem_nz_q      <= (i_len != 16'd0);
        beat_last_q   <= (i_len <= 16'd8);
        beat_end_q    <= end_start;
        needs_lower_q <= 1'b1;
        needs_upper_q <= (end_start > (OffsetBits + 2)'(LINE_BYTES));
        crosses_q     <= (end_start >= (OffsetBits + 2)'(LINE_BYTES));
        have_q        <= '0;
      end else if (beat_fire) begin
        remaining_q   <= rem_next;
        beat_bytes_q  <= bb_next;
        rem_nz_q      <= (rem_next != 16'd0);
        beat_last_q   <= (rem_next <= 16'd8);
        beat_end_q    <= end_next;
        needs_lower_q <= !pos_next[OffsetBits];
        needs_upper_q <= (end_next > (OffsetBits + 2)'(LINE_BYTES));
        crosses_q     <= (end_next >= (OffsetBits + 2)'(LINE_BYTES));
        if (beat_last_q) begin
          active_q <= 1'b0;
          have_q   <= '0;
        end else if (crosses_q) begin
          have_q <= {1'b0, have_n[1]};
          pos_q  <= pos_next;
        end else begin
          have_q <= have_n;
          pos_q  <= pos_next;
        end
      end else begin
        have_q <= have_n;
      end
    end
  end

  // Window datapath guarded by have_q: keep i_rst, i_flush and beat geometry
  // off the upper half, and use registered crosses_q for the lower half shift.
  always_ff @(posedge i_clk) begin
    if (i_start) rot_q <= i_offset[2:0];

    if (line_fire && have_q[0]) begin
      for (int b = 0; b < int'(LINE_BYTES); b++) win_q[LINE_BYTES+b] <= i_line_data[b*8+:8];
    end

    if ((beat_fire && crosses_q) || (line_fire && !have_q[0])) begin
      for (int b = 0; b < int'(LINE_BYTES); b++) begin
        win_q[b] <= (beat_fire && crosses_q) ?
            ((line_fire && have_q[0]) ? i_line_data[b*8+:8] : win_q[LINE_BYTES+b]) :
            i_line_data[b*8+:8];
      end
    end
  end
endmodule : nic_byte_unpack
