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
// Independent elements stream from register snapshots into parallel lanes. A
// FIFO carries each beat's destination and active slots until packed writeback.
// Two tagged contexts retain masks and flags until their writes drain. Reductions retain sequential
// evaluation. Decode and scalar preparation precede element launch. A returned
// tag and result enter a register before write formatting. Broadcasts copy a
// prepared register pattern one register at a time. The accumulated flags
// leave in one registered pulse after the last element, sent only if one is
// set, and o_idle stays low until that pulse has left.
module vec_fp_exec #(
    parameter int unsigned VLEN = 256,
    parameter bit VRF_REG_DATA = 1'b0,
    parameter int unsigned LANES = 2,
    localparam int unsigned Bytes = VLEN / 8,
    localparam int unsigned ByteBits = $clog2(Bytes),
    localparam int unsigned MaskBits = $clog2(VLEN)
) (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic i_prepare = 1'b0,
    input logic [31:0] i_insn,
    input logic [1:0] i_sew,
    input logic [15:0] i_vl,
    i_vstart,
    input logic [63:0] i_scalar,
    input logic [2:0] i_frm,
    input logic [31:0] i_rw_mask,
    i_wr_mask,
    output logic o_ready,
    output logic [31:0] o_wr_mask,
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
  logic [15:0] following_idx;
  logic group_end;
  localparam int TagDepth = 32;
  logic [15:0] tags_q[TagDepth];
  logic [LANES-1:0] tag_active_q[TagDepth];
  logic tag_context_q[TagDepth];
  logic [4:0] tag_vd_q[TagDepth];
  logic [1:0] tag_dw_q[TagDepth];
  logic context_q, context_ready, context_id, context_busy, context_done, context_done_id;
  logic incoming_stream, incoming_broadcast, incoming_overlap, accept_instruction;
  logic producer_finish, serial_finish, reserve_write, context_flags_valid;
  logic [4:0] context_flags;
  logic [4:0] lane_latency, return_remaining_q;
  logic return_context_q, stream_context_q;
  logic [4:0] return_vd_q;
  logic [1:0] return_dw_q;
  logic broadcast_pending_q, broadcast_context_q, broadcast_enqueue, broadcast_grant;
  logic broadcast_last, producer_available;
  logic incoming_forward, first_snapshot_q, final_stream;
  logic [1:0] forwardable_q, forward_allowed;
  logic [1:0] forward_sew_q[2];
  logic [15:0] forward_vl_q[2];
  logic [31:0] forward_mask;
  logic [2:0] forward_sources_q;
  logic forward_owner_q, forward_ready, operands_ready;
  logic [LANES-1:0][63:0] forward_data;
  logic [15:0] operand_idx;
  logic prefetch_window, prefetch_candidate, prefetch_ready, fast_accept, prefetch_write_hazard;
  logic prepare_same, prepare_forward_q, query_same, query_valid_q, query_overlap_q;
  logic [1:0] prepare_match_q, prepare_sew_q;
  logic [15:0] prepare_vl_q, query_vstart_q;
  logic [1:0] prefetch_age_q;
  logic [31:0] prefetch_insn_q, prefetch_rw_q, prepare_wr_q;
  localparam int ForwardBeats = VLEN / (32 * LANES);
  localparam int ForwardBits  = ForwardBeats > 1 ? $clog2(ForwardBeats) : 1;
  logic [15:0] broadcast_next;
  logic [LANES-1:0] stream_active_q, lane_launch, lane_returns, lane_readies;
  logic [LANES-1:0][63:0] stream_a_q, stream_b_q, stream_c_q;
  logic [LANES-1:0][63:0] lane_results;
  logic [LANES-1:0][4:0] lane_exceptions;
  logic stream_result;
  logic [15:0] beat_idx;
  logic [4:0] beat_flags;
  logic [127:0] packed_result;
  logic [15:0] packed_enable;
  logic [4:0] tag_head_q, tag_tail_q;
  logic [5:0] tag_count_q;
  logic return_valid_q;
  logic [15:0] return_byte_q;
  logic [LANES-1:0][63:0] return_data_q;
  logic [LANES-1:0] return_active_q;
  logic [4:0] return_flags_q;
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
  // Two physical lanes share one register snapshot and one packed write port.
  // The aligned first beat masks off slots before vstart.
  assign beat_idx = idx_q & ~16'(LANES - 1);
  assign following_idx = stream_q ? beat_idx + 16'(LANES) : idx_q + 16'd1;
  assign group_end = ((following_idx << group_width) & 16'(Bytes - 1)) == 0;
  assign lane_ready = &(lane_readies | ~stream_active_q);
  assign stream_launch = state == STREAM && (|stream_active_q) && lane_ready &&
      tag_count_q < 6'(TagDepth) &&
      (lane_latency == 0 || lane_latency >= return_remaining_q);
  assign stream_step = state == STREAM && (!(|stream_active_q) || stream_launch);
  assign stream_result = tag_count_q != 0 && (|lane_returns);
  assign o_waddr = stream_we_q ? stream_waddr_q : serial_waddr_q;
  assign o_wdata = stream_we_q ? stream_wdata_q : serial_wdata_q;
  assign o_wbe = stream_we_q ? stream_wbe_q : serial_wbe_q;
  logic [4:0] flags_q, acc_flags_q;
  logic [5:0] f6;
  logic [4:0] vd, vs1, vs2;
  logic scalar_form, reduce_op, conversion, mask_dest;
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
  assign incoming_stream = !(i_insn[14:12] != 5 &&
      (i_insn[31:26] == 1 || i_insn[31:26] == 3 || i_insn[31:26] == 5 ||
       i_insn[31:26] == 7 || i_insn[31:26] == 6'h31 || i_insn[31:26] == 6'h33)) &&
      !(i_insn[31:26] >= 6'h18 && i_insn[31:26] <= 6'h1f) &&
      i_insn[31:26] != 6'h10 && i_insn[31:26] != 6'h17 &&
      i_insn[31:26] != 6'h0e && i_insn[31:26] != 6'h0f;
  assign incoming_broadcast = i_insn[31:26] == 6'h17 && i_insn[25];
  assign incoming_overlap = incoming_broadcast || (incoming_stream &&
      i_insn[31:26] != 6'h20 && i_insn[31:26] != 6'h21 &&
      !(i_insn[31:26] == 6'h13 && i_insn[19:15] != 16));
  // Only complete, same-width source groups use beat forwarding. Other
  // geometries retain the register hazard interlock and their snapshot path.
  assign incoming_forward = i_sew >= 2 && i_vstart == 0 && i_vl != 0 &&
      i_vl <= (16'(Bytes) >> i_sew) && i_insn[25] &&
      i_wr_mask == (32'h1 << i_insn[11:7]) &&
      (i_insn[31:26] == 0 || i_insn[31:26] == 2 || i_insn[31:26] == 6'h24 ||
       i_insn[31:26] == 6'h27 || (i_insn[31:26] >= 6'h28 && i_insn[31:26] <= 6'h2f));
  for (genvar k = 0; k < 2; k++) begin : g_forward_owner
    assign forward_allowed[k] = prepare_match_q[k];
    always_ff @(posedge i_clk) begin
      if (i_rst || accept_instruction || !i_prepare) prepare_match_q[k] <= 1'b0;
      else
        prepare_match_q[k] <= incoming_forward && forwardable_q[k] &&
          i_sew == forward_sew_q[k] && i_vl <= forward_vl_q[k];
      if (accept_instruction && context_id == 1'(k)) begin
        forwardable_q[k] <= incoming_forward;
        forward_sew_q[k] <= i_sew;
        forward_vl_q[k]  <= i_vl;
      end
    end
  end
  assign operand_idx = state == STREAM ? following_idx : beat_idx;
  assign operands_ready = !(|forward_sources_q) || forward_ready;
  // Admission supplies i_prepare only while the FP read ports are owned and
  // the queued instruction has no external register hazard. Require that
  // qualification and the same candidate throughout the complete VRF read.
  assign prefetch_window = context_busy && forwardable_q[context_q] &&
      (state == SNAP || state == EXTRACT || state == STREAM || state == IDLE);
  assign prefetch_candidate = prefetch_window && i_prepare;
  // Decode and length qualification cross a register while the candidate's
  // VRF read is prepared. Any changed descriptor invalidates that result.
  assign query_same = query_valid_q && prefetch_insn_q == i_insn &&
      prefetch_rw_q == i_rw_mask && prepare_wr_q == i_wr_mask &&
      prepare_sew_q == i_sew && prepare_vl_q == i_vl && query_vstart_q == i_vstart;
  assign prepare_same = query_same && i_vstart == 0;
  // A completed third-party owner may have just changed a prefetched source.
  // Its last write must cross the VRF registers unless the current producer
  // replaces that source through qualified forwarding.
  assign prefetch_write_hazard = o_we && i_rw_mask[o_waddr] &&
      !(prepare_same && forward_allowed[context_q] && forward_mask[o_waddr] && o_waddr == vd);
  assign prefetch_ready = prefetch_candidate && prepare_forward_q && prepare_same &&
      !prefetch_write_hazard &&
      prefetch_age_q >= (VRF_REG_DATA ? 2'd3 : 2'd2);
  assign fast_accept = accept_instruction && prefetch_ready;
  always_ff @(posedge i_clk) begin
    if (i_rst || accept_instruction || !prefetch_candidate || prefetch_write_hazard)
      prefetch_age_q <= '0;
    else if (!prepare_same) prefetch_age_q <= 1;
    else if (prefetch_age_q != 3) prefetch_age_q <= prefetch_age_q + 1'b1;
    if (i_rst || accept_instruction || !i_prepare) prepare_forward_q <= 1'b0;
    else prepare_forward_q <= incoming_forward;
    // Query the context hazards from a registered descriptor. The current
    // descriptor must match before a busy executor can accept the result.
    query_valid_q <= !i_rst;
    prefetch_insn_q <= i_insn;
    prefetch_rw_q <= i_rw_mask;
    prepare_wr_q <= i_wr_mask;
    prepare_sew_q <= i_sew;
    prepare_vl_q <= i_vl;
    query_vstart_q <= i_vstart;
    query_overlap_q <= incoming_overlap;
  end
  vec_fp_forward #(
      .VLEN (VLEN),
      .LANES(LANES)
  ) u_forward (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_allocate(accept_instruction),
      .i_allocate_id(context_id),
      .i_return(stream_result && forwardable_q[tag_context_q[tag_head_q]]),
      .i_return_id(tag_context_q[tag_head_q]),
      .i_return_beat(ForwardBits'(tags_q[tag_head_q] / LANES)),
      .i_data(lane_results),
      .i_read_id(forward_owner_q),
      .i_read_beat(ForwardBits'(operand_idx / LANES)),
      .o_ready(forward_ready),
      .o_data(forward_data)
  );
  assign broadcast_next = (broadcast_byte_q & ~16'(Bytes - 1)) + 16'(Bytes);
  assign broadcast_last = broadcast_next >= broadcast_limit_q;
  assign broadcast_grant = broadcast_pending_q && !stream_we_q;
  assign broadcast_enqueue = state == BCAST_FORMAT && broadcast_byte_q < broadcast_limit_q &&
      (!broadcast_pending_q || broadcast_grant);
  assign final_stream = state == STREAM && stream_step && following_idx >= limit_q;
  assign producer_available = state == IDLE || (broadcast_enqueue && broadcast_last);
  assign o_ready = producer_available && context_ready && (!context_busy || query_same);
  assign accept_instruction = i_valid && o_ready;
  assign producer_finish = final_stream || (state == ADDRESS && idx_q >= limit_q) ||
      (state == BCAST_FORMAT && (broadcast_byte_q >= broadcast_limit_q ||
                                (broadcast_enqueue && broadcast_last)));
  assign serial_finish = state == ADDRESS && idx_q >= limit_q && !stream_q;
  assign reserve_write = stream_launch || broadcast_enqueue || (state == FORMAT && write_q);
  assign context_flags_valid = return_valid_q || serial_finish;
  assign context_flags = return_valid_q ? return_flags_q : acc_flags_q;
  vec_fp_contexts u_contexts (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_allocate(accept_instruction),
      .i_overlap(incoming_overlap),
      .i_rw_mask(i_rw_mask),
      .i_wr_mask(i_wr_mask),
      .i_query_overlap(query_overlap_q),
      .i_query_rw_mask(prefetch_rw_q),
      .i_query_wr_mask(prepare_wr_q),
      .i_forward(forward_allowed),
      .o_forward_mask(forward_mask),
      .o_ready(context_ready),
      .o_allocate_id(context_id),
      .o_busy(context_busy),
      .o_wr_mask(o_wr_mask),
      .i_reserve(reserve_write),
      .i_reserve_id(context_q),
      .i_write(o_we),
      .i_write_id(stream_we_q ? stream_context_q :
          broadcast_grant ? broadcast_context_q : context_q),
      .i_finish(producer_finish),
      .i_finish_id(context_q),
      .i_flags_valid(context_flags_valid),
      .i_flags_id(return_valid_q ? return_context_q : context_q),
      .i_flags(context_flags),
      .o_done(context_done),
      .o_done_id(context_done_id),
      .o_flags_valid(o_flags_valid),
      .o_flags(o_flags)
  );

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
  assign lane_valid = lane_returns[0];
  assign lane_result = lane_results[0];
  assign lane_flags = lane_exceptions[0];
  assign lane_launch[0] = stream_q ? stream_launch && stream_active_q[0] :
      (state == LAUNCH && !scalar_move && !merge_op && !slide_op);
  vec_fp_lane u_lane (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(lane_launch[0]),
      .i_kind(lane_kind_q),
      .i_op(lane_op_q),
      .i_aw(aw),
      .i_bw(bw),
      .i_dw(dw),
      .i_rm(lane_rm_q),
      .i_signed(lane_signed_q),
      .i_neg_prod(lane_neg_prod_q),
      .i_neg_add(lane_neg_add_q),
      .i_a(stream_q ? stream_a_q[0] : lane_a),
      .i_b(stream_q ? stream_b_q[0] : lane_b),
      .i_c(stream_q ? stream_c_q[0] : lane_c),
      .o_ready(lane_readies[0]),
      .o_latency(lane_latency),
      .o_valid(lane_returns[0]),
      .o_result(lane_results[0]),
      .o_flags(lane_exceptions[0])
  );
  for (genvar l = 1; l < LANES; l++) begin : g_lane
    assign lane_launch[l] = stream_launch && stream_active_q[l];
    vec_fp_lane u_lane (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_valid(lane_launch[l]),
        .i_kind(lane_kind_q),
        .i_op(lane_op_q),
        .i_aw(aw),
        .i_bw(bw),
        .i_dw(dw),
        .i_rm(lane_rm_q),
        .i_signed(lane_signed_q),
        .i_neg_prod(lane_neg_prod_q),
        .i_neg_add(lane_neg_add_q),
        .i_a(stream_a_q[l]),
        .i_b(stream_b_q[l]),
        .i_c(stream_c_q[l]),
        .o_ready(lane_readies[l]),
        .o_latency(),
        .o_valid(lane_returns[l]),
        .o_result(lane_results[l]),
        .o_flags(lane_exceptions[l])
    );
  end

  always_comb begin
    beat_flags = '0;
    packed_result = '0;
    packed_enable = '0;
    for (int l = 0; l < LANES; l++) begin
      if (lane_returns[l]) beat_flags |= lane_exceptions[l];
      case (return_dw_q)
        0: begin
          packed_result |= 128'(return_data_q[l][7:0]) << (8 * l);
          if (return_active_q[l]) packed_enable |= 16'h1 << l;
        end
        1: begin
          packed_result |= 128'(return_data_q[l][15:0]) << (16 * l);
          if (return_active_q[l]) packed_enable |= 16'h3 << (2 * l);
        end
        2: begin
          packed_result |= 128'(return_data_q[l][31:0]) << (32 * l);
          if (return_active_q[l]) packed_enable |= 16'hf << (4 * l);
        end
        default: begin
          packed_result |= 128'(return_data_q[l]) << (64 * l);
          if (return_active_q[l]) packed_enable |= 16'hff << (8 * l);
        end
      endcase
    end
  end

  assign o_idle = state == IDLE && !context_busy && !o_flags_valid;
  assign o_we   = stream_we_q || broadcast_grant || (state == WRITE && write_q);

  // Control state machine (reset-bearing flops only).
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      state <= IDLE;
    end else begin
      case (state)
        IDLE: if (accept_instruction) state <= fast_accept ? EXTRACT : PRE;
        PRE: state <= VRF_REG_DATA ? PRE2 : SNAP;
        PRE2: state <= SNAP;
        SNAP: state <= broadcast_q ? BCAST_FORMAT : first_snapshot_q ? EXTRACT : ADDRESS;
        ADDRESS: begin
          if (idx_q >= limit_q) begin
            state <= IDLE;
          end else state <= READ;
        end
        READ: state <= VRF_REG_DATA ? READ2 : CAPTURE;
        READ2: state <= CAPTURE;
        CAPTURE: state <= EXTRACT;
        EXTRACT: begin
          if (!stream_q) state <= OPERANDS;
          else if (operands_ready) state <= STREAM;
        end
        OPERANDS: state <= stream_q ? STREAM : LAUNCH;
        LAUNCH: state <= (scalar_move || merge_op || slide_op) ? FORMAT : WAIT_RESULT;
        WAIT_RESULT:
        if (lane_valid) state <= reduce_op && following_idx < limit_q ? ADVANCE : FORMAT;
        FORMAT: state <= WRITE;
        WRITE: state <= ADVANCE;
        ADVANCE: state <= reduce_op && !group_end && following_idx < limit_q ? EXTRACT : ADDRESS;
        STREAM:
        if (stream_step) begin
          if (final_stream) state <= IDLE;
          else if (group_end) state <= ADDRESS;
          else if (!operands_ready) state <= EXTRACT;
        end
        BCAST_FORMAT: begin
          if (producer_finish) state <= accept_instruction ? PRE : IDLE;
        end
        default: state <= IDLE;
      endcase
    end
  end

  // Each accepted beat owns one destination and a mask until its results return.
  // The producer may release its snapshots while older tagged writes remain live.
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      tag_head_q <= '0;
      tag_tail_q <= '0;
      tag_count_q <= '0;
      return_valid_q <= 1'b0;
      stream_we_q <= 1'b0;
      broadcast_pending_q <= 1'b0;
      return_remaining_q <= '0;
    end else begin
      return_valid_q <= stream_result;
      stream_we_q <= return_valid_q;
      if (broadcast_grant) broadcast_pending_q <= 1'b0;
      if (broadcast_enqueue) broadcast_pending_q <= 1'b1;
      if (stream_launch) return_remaining_q <= lane_latency;
      else if (return_remaining_q != 0) return_remaining_q <= return_remaining_q - 1'b1;
      case ({
        stream_launch, stream_result
      })
        2'b10:   tag_count_q <= tag_count_q + 1'b1;
        2'b01:   tag_count_q <= tag_count_q - 1'b1;
        default: ;
      endcase
      if (stream_launch) tag_tail_q <= tag_tail_q + 1'b1;
      if (stream_result) tag_head_q <= tag_head_q + 1'b1;
    end
    if (stream_launch) begin
      tags_q[tag_tail_q] <= beat_idx;
      tag_active_q[tag_tail_q] <= stream_active_q;
      tag_context_q[tag_tail_q] <= context_q;
      tag_vd_q[tag_tail_q] <= vd;
      tag_dw_q[tag_tail_q] <= dw;
    end
    if (stream_result) begin
      return_byte_q <= tags_q[tag_head_q] << tag_dw_q[tag_head_q];
      return_context_q <= tag_context_q[tag_head_q];
      return_vd_q <= tag_vd_q[tag_head_q];
      return_dw_q <= tag_dw_q[tag_head_q];
      return_data_q <= lane_results;
      return_active_q <= tag_active_q[tag_head_q];
      return_flags_q <= beat_flags;
    end
    if (return_valid_q) begin
      stream_context_q <= return_context_q;
      stream_waddr_q <= return_vd_q + 5'(return_byte_q >> ByteBits);
      stream_wdata_q <= VLEN'(packed_result) << (8 * int'(return_byte_q[ByteBits-1:0]));
      stream_wbe_q <= Bytes'(packed_enable) << int'(return_byte_q[ByteBits-1:0]);
    end
  end

  // Reset-free datapath registers (no i_rst fanout on wide datapath flops).
  always_ff @(posedge i_clk) begin
    case (state)
      PRE: begin
        scalar_form <= scalar_form_d;
        reduce_op <= reduce_op_d;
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
        if (first_snapshot_q) begin
          regs_q <= i_rdata[2:0];
          source_idx_q <= '0;
        end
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
      end
      CAPTURE:  regs_q <= i_rdata[2:0];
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
      end
      BCAST_FORMAT:
      if (broadcast_enqueue) begin
        broadcast_context_q <= context_q;
        broadcast_byte_q <= broadcast_next;
        serial_waddr_q <= vd + 5'(broadcast_byte_q >> ByteBits);
        serial_wdata_q <= {(VLEN / 64) {broadcast_pattern_q}};
        for (int b = 0; b < Bytes; b++) begin
          serial_wbe_q[b] <= b >= int'(broadcast_byte_q[ByteBits-1:0]) &&
              ((broadcast_byte_q >> ByteBits) < (broadcast_limit_q >> ByteBits) ||
               b < int'(broadcast_limit_q[ByteBits-1:0]));
        end
      end
      ADVANCE: begin
        idx_q <= following_idx;
        source_idx_q <= following_idx;
      end
      default:  ;
    endcase
    if (stream_q && (state == EXTRACT || (state == STREAM && stream_step))) begin
      for (int l = 0; l < LANES; l++) begin
        automatic logic [15:0] ei = operand_idx + 16'(l);
        automatic
        logic [63:0]
        a = forward_sources_q[0] ? forward_data[l] : cut(
            64'(regs_q[0] >> (8 * int'(ByteBits'(ei << aw)))), aw
        );
        automatic
        logic [63:0]
        b = scalar_form ? scalar_element_q : forward_sources_q[1] ? forward_data[l] : cut(
            64'(regs_q[1] >> (8 * int'(ByteBits'(ei << bw)))), bw
        );
        automatic
        logic [63:0]
        c = forward_sources_q[2] ? forward_data[l] : cut(
            64'(regs_q[2] >> (8 * int'(ByteBits'(ei << dw)))), dw
        );
        stream_a_q[l] <= dest_a_q ? c : swap_ab_q ? b : a;
        stream_b_q[l] <= swap_ab_q ? a : b;
        stream_c_q[l] <= dest_a_q ? a : c;
        stream_active_q[l] <= ei >= idx_q && ei < limit_q && (insn_q[25] || mask_q[MaskBits'(ei)]);
      end
    end
    if (prefetch_candidate) begin
      raddr_q[0] <= i_insn[24:20];
      raddr_q[1] <= i_insn[19:15];
      raddr_q[2] <= i_insn[11:7];
      raddr_q[3] <= '0;
    end
    if (accept_instruction) begin
      insn_q <= i_insn;
      sew_q <= i_sew;
      rm_q <= i_frm;
      vl_q <= i_vl;
      idx_q <= i_vstart;
      limit_q <= i_vl;
      scalar_q <= i_scalar;
      stream_q <= incoming_stream;
      broadcast_q <= incoming_broadcast;
      first_snapshot_q <= incoming_stream && i_vstart == 0 && i_vl != 0;
      forward_sources_q <= {
        forward_mask[i_insn[11:7]],
        forward_mask[i_insn[19:15]] && i_insn[14:12] != 5,
        forward_mask[i_insn[24:20]]
      };
      forward_owner_q <= !context_id;
      context_q <= context_id;
      acc_flags_q <= '0;
      raddr_q[0] <= i_insn[24:20];
      raddr_q[1] <= i_insn[19:15];
      raddr_q[2] <= i_insn[11:7];
      raddr_q[3] <= 5'd0;
    end
    // Once the producer's operands are consumed, its snapshot and decode
    // registers may refresh without waiting for admission. A normal admission
    // replaces these values in PRE/SNAP; a prepared one uses them in EXTRACT.
    if (state == IDLE) begin
      regs_q <= i_rdata[2:0];
      mask_q <= '1;
      source_idx_q <= '0;
      scalar_form <= i_insn[14:12] == 5;
      reduce_op <= 1'b0;
      conversion <= 1'b0;
      mask_dest <= 1'b0;
      scalar_move <= 1'b0;
      merge_op <= 1'b0;
      slide_op <= 1'b0;
      aw <= i_sew;
      bw <= i_sew;
      dw <= i_sew;
      group_width <= i_sew;
      scalar_element_q <= unbox(i_scalar, i_sew);
      lane_kind_q <= 0;
      lane_op_q <= i_insn[31:26] == 6'h24 ? 4'd1 : i_insn[31:26] >= 6'h28 ? 4'd0 : 4'd2;
      lane_rm_q <= i_frm;
      lane_signed_q <= 1'b0;
      lane_neg_prod_q <= i_insn[31:26] >= 6'h28 && i_insn[26];
      lane_neg_add_q <= i_insn[31:26] >= 6'h28 ? i_insn[26] ^ i_insn[27] :
            (i_insn[31:26] == 2 || i_insn[31:26] == 6'h27);
      swap_ab_q <= i_insn[31:26] == 6'h27;
      dest_a_q <= i_insn[31:26] >= 6'h28 && i_insn[31:26] <= 6'h2b;
    end
  end

`ifndef SYNTHESIS
  initial assert (LANES == 1 || LANES == 2);
  always_ff @(posedge i_clk) begin
    if (!i_rst) begin
      assert (!(i_valid && !o_ready));
      if (accept_instruction && context_busy) begin
        assert (query_same && query_overlap_q == incoming_overlap);
      end
      assert (!(serial_finish && return_valid_q));
      assert (!(state == WRITE && (stream_we_q || broadcast_pending_q)));
      assert (tag_count_q <= 6'(TagDepth));
      if (stream_result) begin
        assert (lane_returns == tag_active_q[tag_head_q]);
        assert (tag_count_q != 0);
      end
      if (o_idle)
        assert (tag_count_q == 0 && !return_valid_q && !stream_we_q && !broadcast_pending_q);
      if (stream_launch) assert (idx_q < limit_q && (|stream_active_q));
      if ($past(fast_accept && !i_rst)) begin
        assert (lane_kind_q == lane_kind && lane_op_q == lane_op && lane_rm_q == lane_rm);
        assert (lane_neg_prod_q == lane_neg_prod && lane_neg_add_q == lane_neg_add);
        assert (swap_ab_q == swap_ab && dest_a_q == dest_a);
        assert (aw == aw_d && bw == bw_d && dw == dw_d);
      end
    end
  end
`endif
endmodule
