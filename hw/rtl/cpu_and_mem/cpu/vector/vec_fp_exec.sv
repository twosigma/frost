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

// Committed floating-point execution. Read addresses, element
// extraction, arithmetic and writes are registered. Setting VRF_REG_DATA=1
// accommodates an extra VRF output register stage in vec_engine. Unordered sum
// reductions use the permitted ordered evaluation; inactive elements
// contribute no exception flags.
// Independent elements stream from register snapshots into one lane. A FIFO
// carries their destination indices until writeback; the instruction remains
// busy until every result and write has drained. Reductions retain sequential
// evaluation. FP32/FP64 ordered sums use a dedicated adder, with the rounded
// result forwarded to the next element within a captured register group.
// Widening sums convert each source exactly before adding. Decode and scalar preparation precede element launch. A returned
// tag and result enter a register before write formatting. Broadcasts copy a
// prepared register pattern one register at a time. The accumulated flags
// leave in one registered pulse after the last element, sent only if one is
// set, and o_idle stays low until that pulse has left.
module vec_fp_exec #(
    parameter int unsigned VLEN = 256,
    parameter bit VRF_REG_DATA = 1'b0,
    localparam int unsigned Bytes = VLEN / 8,
    localparam int unsigned ByteBits = $clog2(Bytes),
    localparam int unsigned MaskBits = $clog2(VLEN)
) (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [31:0] i_insn,
    input logic [1:0] i_sew,
    input logic [15:0] i_vl,
    i_vstart,
    input logic [63:0] i_scalar,
    input logic [2:0] i_frm,
    output logic o_idle,
    output logic o_flags_valid,
    output logic [4:0] o_flags,
    output logic [3:0][4:0] o_raddr,
    input logic [3:0][VLEN-1:0] i_rdata,
    output logic o_we,
    output logic [4:0] o_waddr,
    output logic [VLEN-1:0] o_wdata,
    output logic [Bytes-1:0] o_wbe
);
  typedef enum logic [4:0] {
    IDLE,
    PRE,
    PRE2,
    SNAP,
    ADDRESS,
    READ,
    READ2,
    CAPTURE,
    EXTRACT,
    OPERANDS,
    LAUNCH,
    WAIT_RESULT,
    FORMAT,
    WRITE,
    ADVANCE,
    STREAM,
    DRAIN,
    BCAST_FORMAT,
    BCAST_WRITE
  } state_e;
  state_e state;
  logic [31:0] insn_q;
  logic [1:0] sew_q;
  logic [2:0] rm_q;
  logic [15:0] vl_q, idx_q, limit_q, source_idx_q;
  logic [63:0] scalar_q, a_q, b_q, c_q, acc_q, result_q;
  logic [VLEN-1:0] mask_q;
  logic [2:0][VLEN-1:0] regs_q;
  logic [3:0][4:0] raddr_q;
  logic active_q, write_q;
  logic stream_q, broadcast_q, lane_ready, stream_launch, stream_step;
  logic [1:0] group_width;
  logic [15:0] following_idx, following_abyte, following_bbyte, following_dbyte;
  logic group_end;
  localparam int TagDepth = 32;
  logic [15:0] tags_q[TagDepth];
  logic [4:0] tag_head_q, tag_tail_q;
  logic [5:0] tag_count_q;
  logic return_valid_q;
  logic [15:0] return_byte_q;
  logic [63:0] return_data_q;
  logic stream_we_q;
  logic [4:0] stream_waddr_q;
  logic [VLEN-1:0] stream_wdata_q;
  logic [Bytes-1:0] stream_wbe_q;
  logic [4:0] serial_waddr_q;
  logic [VLEN-1:0] serial_wdata_q;
  logic [Bytes-1:0] serial_wbe_q;
  logic [1:0] aw, bw, dw;
  logic [1:0] aw_d, bw_d, dw_d;
  logic [63:0] scalar_element_q, broadcast_pattern_q;
  logic [15:0] broadcast_byte_q, broadcast_limit_q;
  logic [Bytes-1:0] element_be_q;
  assign following_idx = idx_q + 16'd1;
  assign following_abyte = following_idx << aw;
  assign following_bbyte = following_idx << bw;
  assign following_dbyte = following_idx << dw;
  assign group_end = ((following_idx << group_width) & 16'(Bytes - 1)) == 0;
  assign stream_launch = state == STREAM && active_q && lane_ready && tag_count_q < 6'(TagDepth);
  assign stream_step = state == STREAM && (!active_q || stream_launch);
  assign o_waddr = stream_q ? stream_waddr_q : serial_waddr_q;
  assign o_wdata = stream_q ? stream_wdata_q : serial_wdata_q;
  assign o_wbe = stream_q ? stream_wbe_q : serial_wbe_q;
  logic [4:0] flags_q, acc_flags_q;
  logic [5:0] f6;
  logic [4:0] vd, vs1, vs2;
  logic scalar_form, reduce_op, conversion, mask_dest;
  logic ordered_sum_q;
  logic scalar_move, merge_op, slide_op;
  logic scalar_form_d, reduce_op_d, wide_d, conversion_d, narrowing_d, mask_dest_d;
  logic scalar_move_d, merge_op_d, slide_op_d;
  logic [15:0] next_source_idx, abyte, abyte_addr, bbyte, dbyte;
  assign f6 = insn_q[31:26];
  assign vd = insn_q[11:7];
  assign vs1 = insn_q[19:15];
  assign vs2 = insn_q[24:20];
  assign scalar_form_d = insn_q[14:12] == 5;
  assign reduce_op_d = !scalar_form_d &&
      (f6 == 1 || f6 == 3 || f6 == 5 || f6 == 7 || f6 == 6'h31 || f6 == 6'h33);
  assign conversion_d = f6 == 6'h12;
  assign wide_d = f6 >= 6'h30 || (conversion_d && vs1[4:3] == 1);
  assign narrowing_d = conversion_d && vs1[4:3] == 2;
  assign mask_dest_d = f6 >= 6'h18 && f6 <= 6'h1f;
  assign scalar_move_d = f6 == 6'h10;
  assign merge_op_d = f6 == 6'h17;
  assign slide_op_d = f6 == 6'h0e || f6 == 6'h0f;
  assign aw_d = sew_q + 2'(narrowing_d || f6 == 6'h34 || f6 == 6'h36);
  assign dw_d = sew_q + 2'(wide_d);
  assign bw_d = reduce_op_d ? dw_d : sew_q;
  assign next_source_idx = slide_op ? (f6[0] ? idx_q + 16'd1 : idx_q - 16'd1) : idx_q;
  assign abyte = source_idx_q << aw;
  assign abyte_addr = next_source_idx << aw;
  assign bbyte = (reduce_op ? 16'd0 : idx_q) << bw;
  assign dbyte = (reduce_op ? 16'd0 : idx_q) << dw;
  assign o_raddr = raddr_q;

  function automatic logic [63:0] cut(input logic [63:0] x, input logic [1:0] w);
    case (w)
      0: cut = 64'(x[7:0]);
      1: cut = 64'(x[15:0]);
      2: cut = 64'(x[31:0]);
      default: cut = x;
    endcase
  endfunction
  function automatic logic [63:0] unbox(input logic [63:0] x, input logic [1:0] w);
    case (w)
      1: unbox = x[63:16] == '1 ? 64'(x[15:0]) : 64'h7e00;
      2: unbox = x[63:32] == '1 ? 64'(x[31:0]) : 64'h7fc00000;
      default: unbox = x;
    endcase
  endfunction

  logic [2:0] lane_kind, lane_rm, lane_kind_q, lane_rm_q;
  logic [3:0] lane_op, lane_op_q;
  logic lane_signed, lane_neg_prod, lane_neg_add;
  logic lane_signed_q, lane_neg_prod_q, lane_neg_add_q;
  logic swap_ab, dest_a, swap_ab_q, dest_a_q;
  logic [63:0] lane_a, lane_b, lane_c;
  logic lane_valid;
  logic [63:0] lane_result;
  logic [4:0] lane_flags;
  logic regular_valid, ordered_valid, ordered_launch, ordered_continue, serial_start;
  logic ordered_feedback;
  logic [63:0] regular_result, ordered_result, ordered_next_a_q;
  logic [4:0] regular_flags, ordered_flags;
  logic ordered_next_active_q, ordered_more_q;
  assign ordered_feedback = state == WAIT_RESULT && ordered_more_q;
  assign ordered_continue = ordered_feedback && ordered_valid;
  assign ordered_launch = ordered_sum_q && (state == LAUNCH || ordered_continue);
  assign lane_valid = ordered_sum_q ? ordered_valid : regular_valid;
  assign lane_result = ordered_sum_q ? ordered_result : regular_result;
  assign lane_flags = ordered_sum_q ? ordered_flags : regular_flags;
  vec_ordered_sum u_ordered_sum (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(ordered_launch),
      .i_aw(aw),
      .i_dw(dw),
      .i_rm(lane_rm_q),
      .i_a(ordered_feedback ? ordered_next_a_q : a_q),
      .i_acc(ordered_feedback && active_q ? ordered_result : acc_q),
      .o_valid(ordered_valid),
      .o_result(ordered_result),
      .o_flags(ordered_flags)
  );
  always_ff @(posedge i_clk) begin
    if (state == WAIT_RESULT) begin
      ordered_more_q <= ordered_sum_q && aw == dw && following_idx < limit_q && !group_end;
      ordered_next_a_q <= cut(64'(regs_q[0] >> (8 * int'(following_abyte[ByteBits-1:0]))), aw);
      ordered_next_active_q <= insn_q[25] || mask_q[MaskBits'(following_idx)];
    end
  end
  assign lane_a = dest_a_q ? c_q : swap_ab_q ? b_q : a_q;
  assign lane_b = swap_ab_q ? a_q : reduce_op ? acc_q : b_q;
  assign lane_c = dest_a_q ? a_q : c_q;
  always_comb begin
    lane_kind = 0;
    lane_op = 0;
    lane_rm = rm_q;
    lane_signed = vs1[0];
    lane_neg_prod = 1'b0;
    lane_neg_add = 1'b0;
    swap_ab = 1'b0;
    dest_a = 1'b0;
    if (conversion) begin
      lane_kind = vs1[2] && !vs1[1] ? 3'd5 : vs1[1] && !vs1[2] ? 3'd4 : 3'd3;
      if (vs1[2:1] == 3) lane_rm = 1;
      if (vs1 == 21) lane_rm = 5;
    end else if (f6 == 6'h13) begin
      if (vs1 == 0) begin
        lane_kind = 2;
        lane_op   = 1;
      end else if (vs1 == 16) begin
        lane_kind = 1;
        lane_op   = 8;
      end else begin
        lane_kind = 6;
        lane_op   = vs1 == 4 ? 4'd1 : 4'd0;
      end
    end else if (mask_dest) begin
      lane_kind = 1;
      case (f6)
        6'h18, 6'h1c: lane_op = 0;
        6'h1b, 6'h1d: lane_op = 1;
        default: lane_op = 2;
      endcase
      if (f6 == 6'h1d || f6 == 6'h1f) begin
        swap_ab = 1'b1;
      end
    end else if (f6 == 4 || f6 == 5 || f6 == 6 || f6 == 7) begin
      lane_kind = 1;
      lane_op   = f6[1] ? 4'd4 : 4'd3;
    end else if (f6 == 8 || f6 == 9 || f6 == 10) begin
      lane_kind = 1;
      lane_op   = 4'd5 + {2'b0, f6[1:0]};
    end else if (f6 == 6'h20 || f6 == 6'h21) begin
      lane_kind = 2;
      if (f6[0]) begin
        swap_ab = 1'b1;
      end
    end else if ((f6 >= 6'h28 && f6 <= 6'h2f) || f6 >= 6'h3c) begin
      lane_neg_prod = f6[0];
      lane_neg_add  = f6[0] ^ f6[1];
      if (!f6[2]) begin
        dest_a = 1'b1;
      end
    end else if (f6 == 6'h24 || f6 == 6'h38) lane_op = 1;
    else begin
      lane_op = 2;
      lane_neg_add = f6 == 2 || f6 == 6'h27 || f6 == 6'h32 || f6 == 6'h36;
      if (f6 == 6'h27) begin
        swap_ab = 1'b1;
      end
    end
  end
  assign serial_start = state == LAUNCH && !ordered_sum_q && !scalar_move && !merge_op && !slide_op;
  vec_fp_lane u_lane (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(stream_launch || serial_start),
      .i_kind(lane_kind_q),
      .i_op(lane_op_q),
      .i_aw(aw),
      .i_bw(bw),
      .i_dw(dw),
      .i_rm(lane_rm_q),
      .i_signed(lane_signed_q),
      .i_neg_prod(lane_neg_prod_q),
      .i_neg_add(lane_neg_add_q),
      .i_a(lane_a),
      .i_b(lane_b),
      .i_c(lane_c),
      .o_ready(lane_ready),
      .o_valid(regular_valid),
      .o_result(regular_result),
      .o_flags(regular_flags)
  );
  assign o_idle = (state == IDLE) && !o_flags_valid;
  assign o_we   = stream_q ? stream_we_q : ((state == WRITE && write_q) || state == BCAST_WRITE);

  // Control state machine (reset-bearing flops only).
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      state <= IDLE;
      o_flags_valid <= 1'b0;
    end else begin
      o_flags_valid <= 1'b0;
      case (state)
        IDLE: if (i_valid) state <= PRE;
        PRE: state <= VRF_REG_DATA ? PRE2 : SNAP;
        PRE2: state <= SNAP;
        SNAP: state <= broadcast_q ? BCAST_FORMAT : ADDRESS;
        ADDRESS: begin
          if (idx_q >= limit_q) begin
            if (stream_q) state <= DRAIN;
            else begin
              o_flags_valid <= |acc_flags_q;
              state <= IDLE;
            end
          end else state <= READ;
        end
        READ: state <= VRF_REG_DATA ? READ2 : CAPTURE;
        READ2: state <= CAPTURE;
        CAPTURE: state <= EXTRACT;
        EXTRACT: state <= OPERANDS;
        OPERANDS: state <= stream_q ? STREAM : LAUNCH;
        LAUNCH: state <= (scalar_move || merge_op || slide_op) ? FORMAT : WAIT_RESULT;
        WAIT_RESULT:
        if (lane_valid && !ordered_continue)
          state <= reduce_op && following_idx < limit_q ? ADVANCE : FORMAT;
        FORMAT: state <= WRITE;
        WRITE: state <= ADVANCE;
        ADVANCE: state <= reduce_op && !group_end && following_idx < limit_q ? EXTRACT : ADDRESS;
        STREAM: if (stream_step && (group_end || following_idx >= limit_q)) state <= ADDRESS;
        DRAIN:
        if (tag_count_q == 0 && !return_valid_q && !stream_we_q) begin
          o_flags_valid <= |acc_flags_q;
          state <= IDLE;
        end
        BCAST_FORMAT: state <= broadcast_byte_q < broadcast_limit_q ? BCAST_WRITE : IDLE;
        BCAST_WRITE: state <= BCAST_FORMAT;
        default: state <= IDLE;
      endcase
    end
  end

  // Each accepted element owns one destination until its lane result returns.
  // An instruction cannot release the shared VRF port with any tag, selected
  // result or write live.
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      tag_head_q <= '0;
      tag_tail_q <= '0;
      tag_count_q <= '0;
      return_valid_q <= 1'b0;
      stream_we_q <= 1'b0;
    end else begin
      return_valid_q <= stream_q && lane_valid;
      stream_we_q <= return_valid_q;
      case ({
        stream_launch, stream_q && lane_valid
      })
        2'b10:   tag_count_q <= tag_count_q + 1'b1;
        2'b01:   tag_count_q <= tag_count_q - 1'b1;
        default: ;
      endcase
      if (stream_launch) tag_tail_q <= tag_tail_q + 1'b1;
      if (stream_q && lane_valid) tag_head_q <= tag_head_q + 1'b1;
    end
    if (stream_launch) tags_q[tag_tail_q] <= idx_q;
    if (stream_q && lane_valid) begin
      return_byte_q <= tags_q[tag_head_q] << dw;
      return_data_q <= lane_result;
    end
    if (return_valid_q) begin
      stream_waddr_q <= vd + 5'(return_byte_q >> ByteBits);
      stream_wdata_q <= VLEN'(return_data_q) << (8 * int'(return_byte_q[ByteBits-1:0]));
      stream_wbe_q   <= element_be_q << int'(return_byte_q[ByteBits-1:0]);
    end
  end

  // Reset-free datapath registers (no i_rst fanout on wide datapath flops).
  always_ff @(posedge i_clk) begin
    if (stream_q && lane_valid) acc_flags_q <= acc_flags_q | lane_flags;
    case (state)
      IDLE:
      if (i_valid) begin
        insn_q <= i_insn;
        sew_q <= i_sew;
        rm_q <= i_frm;
        vl_q <= i_vl;
        idx_q <= i_vstart;
        limit_q <= i_vl;
        scalar_q <= i_scalar;
        stream_q <= !(i_insn[14:12] != 5 &&
            (i_insn[31:26] == 1 || i_insn[31:26] == 3 || i_insn[31:26] == 5 ||
             i_insn[31:26] == 7 || i_insn[31:26] == 6'h31 || i_insn[31:26] == 6'h33)) &&
            !(i_insn[31:26] >= 6'h18 && i_insn[31:26] <= 6'h1f) &&
            i_insn[31:26] != 6'h10 && i_insn[31:26] != 6'h17 &&
            i_insn[31:26] != 6'h0e && i_insn[31:26] != 6'h0f;
        broadcast_q <= i_insn[31:26] == 6'h17 && i_insn[25];
        acc_flags_q <= '0;
        raddr_q[0] <= i_insn[24:20];
        raddr_q[1] <= i_insn[19:15];
        raddr_q[2] <= i_insn[11:7];
        raddr_q[3] <= 5'd0;
      end
      PRE: begin
        scalar_form <= scalar_form_d;
        reduce_op <= reduce_op_d;
        ordered_sum_q <= reduce_op_d && dw_d >= 2 &&
            (f6 == 1 || f6 == 3 || f6 == 6'h31 || f6 == 6'h33);
        conversion <= conversion_d;
        mask_dest <= mask_dest_d;
        scalar_move <= scalar_move_d;
        merge_op <= merge_op_d;
        slide_op <= slide_op_d;
        aw <= aw_d;
        bw <= bw_d;
        dw <= dw_d;
        group_width <= aw_d > dw_d ? aw_d : dw_d;
        scalar_element_q <= unbox(scalar_q, sew_q);
        case (dw_d)
          0: element_be_q <= Bytes'(1);
          1: element_be_q <= Bytes'(3);
          2: element_be_q <= Bytes'(15);
          default: element_be_q <= Bytes'(255);
        endcase
      end
      SNAP: begin
        lane_kind_q <= lane_kind;
        lane_op_q <= lane_op;
        lane_rm_q <= lane_rm;
        lane_signed_q <= lane_signed;
        lane_neg_prod_q <= lane_neg_prod;
        lane_neg_add_q <= lane_neg_add;
        swap_ab_q <= swap_ab;
        dest_a_q <= dest_a;
        broadcast_byte_q <= idx_q << dw;
        broadcast_limit_q <= limit_q << dw;
        case (dw)
          1: broadcast_pattern_q <= {4{scalar_element_q[15:0]}};
          2: broadcast_pattern_q <= {2{scalar_element_q[31:0]}};
          default: broadcast_pattern_q <= scalar_element_q;
        endcase
        mask_q <= i_rdata[3];
        if (scalar_move) begin
          limit_q <= idx_q < vl_q ? 16'd1 : 16'd0;
          idx_q   <= 0;
        end
      end
      ADDRESS: begin
        source_idx_q <= next_source_idx;
        raddr_q[0]   <= vs2 + 5'(abyte_addr >> ByteBits);
        raddr_q[1]   <= vs1 + 5'(bbyte >> ByteBits);
        raddr_q[2]   <= mask_dest ? vd : (vd + 5'(dbyte >> ByteBits));
        raddr_q[3]   <= 5'd0;
        if (idx_q >= limit_q && !stream_q) o_flags <= acc_flags_q;
      end
      CAPTURE: regs_q <= i_rdata[2:0];
      EXTRACT: begin
        a_q <= cut(64'(regs_q[0] >> (8 * int'(abyte[ByteBits-1:0]))), aw);
        b_q <= scalar_form ? scalar_element_q : cut(
            64'(regs_q[1] >> (8 * int'(bbyte[ByteBits-1:0]))), bw
        );
        c_q <= cut(64'(regs_q[2] >> (8 * int'(dbyte[ByteBits-1:0]))), dw);
        if (reduce_op && idx_q == 0) acc_q <= cut(64'(regs_q[1]), dw);
        active_q <= scalar_move || merge_op || insn_q[25] || mask_q[MaskBits'(idx_q)];
        flags_q  <= '0;
      end
      OPERANDS: write_q <= reduce_op ? idx_q + 1 == limit_q : active_q;
      LAUNCH: begin
        if (scalar_move || merge_op || slide_op) begin
          result_q <= a_q;
          if (scalar_move || (merge_op && (insn_q[25] || mask_q[MaskBits'(idx_q)])) ||
              (slide_op && ((!f6[0] && idx_q == 0) || (f6[0] && idx_q+1 == vl_q))))
            result_q <= b_q;
        end
      end
      WAIT_RESULT:
      if (lane_valid) begin
        if (ordered_continue) begin
          idx_q <= following_idx;
          source_idx_q <= following_idx;
          a_q <= ordered_next_a_q;
          active_q <= ordered_next_active_q;
          write_q <= following_idx + 16'd1 == limit_q;
        end
        result_q <= reduce_op && !active_q ? acc_q : lane_result;
        if (mask_dest && f6 == 6'h1c) result_q <= lane_result ^ 64'd1;
        if (reduce_op && active_q) acc_q <= lane_result;
        flags_q <= active_q ? lane_flags : 5'b0;
        if (reduce_op && following_idx < limit_q && active_q)
          acc_flags_q <= acc_flags_q | lane_flags;
      end
      FORMAT: begin
        serial_waddr_q <= vd + 5'(dbyte >> ByteBits);
        serial_wdata_q <= VLEN'(result_q) << (8 * int'(dbyte[ByteBits-1:0]));
        serial_wbe_q   <= ((Bytes'(1) << (4'd1 << dw)) - Bytes'(1)) << int'(dbyte[ByteBits-1:0]);
        if (mask_dest) begin
          serial_waddr_q <= vd;
          serial_wdata_q <= (regs_q[2] & ~(VLEN'(1) << idx_q)) | (VLEN'(result_q[0]) << idx_q);
          serial_wbe_q   <= Bytes'(1) << (idx_q >> 3);
        end
        acc_flags_q <= acc_flags_q | flags_q;
      end
      STREAM:
      if (stream_step) begin
        idx_q <= following_idx;
        a_q <= cut(64'(regs_q[0] >> (8 * int'(following_abyte[ByteBits-1:0]))), aw);
        b_q <= scalar_form ? scalar_element_q : cut(
            64'(regs_q[1] >> (8 * int'(following_bbyte[ByteBits-1:0]))), bw
        );
        c_q <= cut(64'(regs_q[2] >> (8 * int'(following_dbyte[ByteBits-1:0]))), dw);
        active_q <= insn_q[25] || mask_q[MaskBits'(following_idx)];
      end
      DRAIN: o_flags <= acc_flags_q;
      BCAST_FORMAT: begin
        serial_waddr_q <= vd + 5'(broadcast_byte_q >> ByteBits);
        serial_wdata_q <= {(VLEN / 64) {broadcast_pattern_q}};
        for (int b = 0; b < Bytes; b++) begin
          serial_wbe_q[b] <= b >= int'(broadcast_byte_q[ByteBits-1:0]) &&
              ((broadcast_byte_q >> ByteBits) < (broadcast_limit_q >> ByteBits) ||
               b < int'(broadcast_limit_q[ByteBits-1:0]));
        end
      end
      BCAST_WRITE: broadcast_byte_q <= (broadcast_byte_q & ~16'(Bytes - 1)) + 16'(Bytes);
      ADVANCE: begin
        idx_q <= following_idx;
        source_idx_q <= following_idx;
      end
      default: ;
    endcase
  end

`ifndef SYNTHESIS
  always_ff @(posedge i_clk) begin
    if (!i_rst) begin
      assert (!(i_valid && !o_idle));
      assert (tag_count_q <= 6'(TagDepth));
      if (stream_q && lane_valid) begin
        assert (tag_count_q != 0 && state != IDLE);
        assert (tags_q[tag_head_q] < limit_q);
      end
      if (o_idle || o_flags_valid) assert (tag_count_q == 0 && !return_valid_q && !stream_we_q);
      if (stream_launch) assert (idx_q < limit_q && active_q);
    end
  end
`endif
endmodule
