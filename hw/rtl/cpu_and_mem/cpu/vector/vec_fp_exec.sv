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
// accommodates an extra VRF output register stage in vec_engine. With
// SUM_UNIT=1 (two or four lanes), vec_fp_sum handles FP16, FP32, FP64 and
// widening sum reductions (ordered forms evaluate in index order,
// unordered forms follow a fixed tree of positions independent of the mask,
// FP16 sums retain FP-context issue exclusivity while still executing in
// vec_fp_sum). With SUM_UNIT=0, all sum reductions use the exclusive
// sequential path. Inactive elements contribute no exception flags.
// Independent elements stream from register snapshots into parallel lanes
// (two full lanes plus two reduced FMA/misc lanes when LANES=4; ops outside
// FMA/misc dynamically step at beat width 2 on the full lanes).
// FP compares stream up to LANES elements per cycle, gather active mask bits
// into a snapshot of old vd, and emit one final VRF write. With two or four
// lanes, min/max reductions stream into a pool of partial results across the
// miscellaneous lanes, combine the partials and emit one final write.
// A rolling stream replaces one word while saving its last beat (or reads
// ahead three words in single-beat FP64 mode) and keeps the instruction mask
// for every group.
// A FIFO carries each beat's destination and active slots until packed writeback.
// Contexts keep destination masks and flags until ordered completion.
// With SUM_UNIT all owners release source-only registers on producer finish.
// vec_fp_sum folds ordered sums in index order and uses a fixed tree of
// positions for unordered sums. Both widen sources exactly before adding.
// Without the unit, both forms run sequentially on the dedicated adder.
// Decode and scalar preparation precede element launch. Returned results
// format directly into the packed write registers without an intermediate
// return stage. Streaming masked operations without read-ahead or reduction
// accumulators skip all-masked beats and register groups. Broadcasts copy a
// prepared register pattern one register at a time. The accumulated flags
// leave in one registered pulse after the last element, sent only if one is
// set, and o_idle stays low until that pulse has left.
// With DOT_PAIR an instruction accepted with i_pair shares the register file
// ports with a packed dot in vec_int_exec. It holds PRE or READ until the
// engine grants the read clock, and writes whole registers from
// vec_fp_pair_queue on the clocks the engine grants.
module vec_fp_exec #(
    parameter int unsigned VLEN = 256,
    parameter bit VRF_REG_DATA = 1'b0,
    parameter bit PREDECODED_OVERLAP = 1'b0,
    // The caller states i_rw_mask and i_wr_mask after each edge through
    // i_next_*; see vec_fp_contexts.
    parameter bit REGISTERED_HAZARD = 1'b0,
    parameter int unsigned LANES = (VLEN >= 256) ? 4 : 2,
    parameter bit FP_ROLLING = vec_pkg::FpRolling,
    // Standalone users connect the VRF directly. An engine supplies the
    // selected physical rows and ownership from its shared read mux.
    parameter bit EXTERNAL_READ_MUX = 1'b0,
    parameter bit DOT_PAIR = 1'b0,
    // Run FP16, FP32, FP64 and widening sums in vec_fp_sum (FP32/FP64/widening
    // sums overlap beside the lanes; FP16 sums keep FP-context exclusivity).
    parameter bit SUM_UNIT = vec_pkg::FpSumUnit,
    localparam int unsigned Bytes = VLEN / 8,
    localparam int unsigned ByteBits = $clog2(Bytes),
    localparam int unsigned MaskBits = $clog2(VLEN)
) (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic i_prepare = 1'b0,
    input logic i_overlap = 1'b0,
    input logic [31:0] i_insn,
    input logic [1:0] i_sew,
    input logic [15:0] i_vl,
    i_vstart,
    input logic [63:0] i_scalar,
    input logic [2:0] i_frm,
    input logic [31:0] i_rw_mask,
    i_wr_mask,
    input logic i_next_a = 1'b0,
    input logic [31:0] i_next_a_rw_mask = '0,
    input logic [31:0] i_next_a_wr_mask = '0,
    input logic i_next_b = 1'b0,
    input logic [31:0] i_next_b_rw_mask = '0,
    input logic [31:0] i_next_b_wr_mask = '0,
    output logic o_pmu_fp,
    output logic o_pmu_refill,
    output logic o_pmu_conflict,
    output logic o_ready,
    output logic [31:0] o_wr_mask,
    output logic [31:0] o_rw_mask,
    output logic o_idle,
    output logic o_flags_valid,
    output logic [4:0] o_flags,
    output logic [3:0][4:0] o_raddr,
    input logic [3:0][VLEN-1:0] i_rdata,
    input logic [3:0][4:0] i_selected_addr = '0,
    input logic i_selected_fp = 1'b0,
    // With i_valid, this instruction shares its ports with a packed dot.
    // A read grant is registered: o_raddr is sampled on the edge that ends
    // the granted clock. A write grant says port 0 has no other writer.
    input logic i_pair = 1'b0,
    input logic i_rd_grant = 1'b1,
    input logic i_wr_grant = 1'b1,
    output logic o_rd_req_next,
    // Registered: the sharing instruction needs no further read grant.
    output logic o_rd_done,
`ifdef FROST_VEC_FP_TEST
    // Verification adapter. Only reduce ready and its matching prediction.
    input logic [LANES-1:0] i_block_next = '0,
    input logic [3:0] i_refill_fault = '0,
`endif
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
    // DRAIN and BCAST_WRITE are never entered. DRAIN holds BCAST_FORMAT at
    // the value 17 that the formal harnesses name.
    DRAIN,
    BCAST_FORMAT,
    BCAST_WRITE
  } state_e;
  (* fsm_encoding = "one_hot" *)state_e state;
  state_e state_d;
  // Decode the next phase at the same edge as the local state. Readiness
  // sees current owner permission, including a retiring write on this edge.
  logic idle_port_q, bc_port_q;
  (* dont_touch = "true" *) logic serial_we_q;
  logic pre_q, pre2_q, snap_q, extract_q, issue_q;
  logic reserve_serial;
  // One widest register supplies 1 to 16 beats depending on VLEN and beat
  // width. Decode PRE from the accepted descriptor because aw and dw update on
  // that same edge.
  localparam bit Rolling = FP_ROLLING && (VLEN == 256 || VLEN == 512) &&
      (LANES == 2 || LANES == 4) && VRF_REG_DATA;
  localparam bit Pair = DOT_PAIR && (VLEN == 256 || VLEN == 512) && (LANES == 2 || LANES == 4) &&
      VRF_REG_DATA && EXTERNAL_READ_MUX && REGISTERED_HAZARD;
  localparam bit Sum = SUM_UNIT && (LANES == 2 || LANES == 4);
  localparam bit RedMinMax = (LANES == 2 || LANES == 4);
  localparam int unsigned MmMaxPool = LANES + 1;
  localparam int unsigned MmCntBits = $clog2(MmMaxPool + 1);
  localparam int unsigned MmFltBits = (LANES == 4) ? 5 : 4;
  // A sum streams its elements to its unit instead of the lanes. sum_new_q
  // marks one that has not opened the unit yet.
  logic incoming_sum, incoming_sum_fp16, incoming_consumer, decoded_overlap;
  logic incoming_cmp, incoming_redminmax;
  logic cmp_q, cmp_reserved_q, cmp_prod_done_q, cmp_ne_q, cmp_emit_write;
  logic [ VLEN-1:0] mask_accum_q;
  logic [Bytes-1:0] mask_wbe_q;
  logic redminmax_q, mm_active_q, mm_prod_done_q, mm_pmu_q;
  logic [MmCntBits-1:0] mm_cnt_q, mm_cnt_next;
  logic [MmFltBits-1:0] mm_flt_q, mm_flt_next;
  logic [MmMaxPool-1:0][63:0] mm_acc_q, mm_acc_next;
  logic [4:0] mm_flags_q, mm_ret_flags;
  logic mm_open, mm_can_launch, mm_step, mm_has_stream, mm_emit_write;
  logic [LANES-1:0] mm_s_act, mm_l_launch, mm_r_v;
  logic [LANES-1:0][63:0] mm_l_a, mm_l_b;
  logic sum_q, sum_new_q, sum_issue_q, sum_open, sum_step;
  logic sum_free, sum_ready, sum_done, sum_take, sum_owner, sum_double;
  logic [4:0] sum_vd, sum_flags;
  logic [63:0] sum_result;
  // The unit's operands for the ordered adder.
  logic sum_add;
  logic [1:0] sum_aw, sum_dw;
  logic [2:0] sum_rm;
  logic [63:0] sum_a, sum_b;
  // Owner of the write in the serial write registers, and of the writes of an
  // instruction that shares its ports.
  logic serial_context;
  // The accepted instruction shares its ports. Each input group waits
  // for one read grant, and each destination register for one write grant.
  logic dot_pair_q, dot_pair_d, pair_rd_done_q, pair_wait, pair_take;
  logic [1:0] pair_word_q;
  logic pair_q_valid, pair_q_pop;
  logic [4:0] pair_waddr_q;
  logic [VLEN-1:0] pair_q_data;
  logic overlap_saved_q, roll_shape, roll_eligible, roll_q, roll_d;
  logic roll_arith_same, roll_arith_wide, roll_cvt, roll_unary;
  logic [1:0] widest_d;
  logic [15:0] last_element, last_group, pair_count;
  // An e16 m8 conversion uses up to 16 two-lane beats per register.
  localparam int unsigned RollBits = VLEN == 512 ? 4 : 3;
  logic [RollBits-1:0] last_pair, last_pair_q, due_pair, pair_q, pair_d;
  logic [2:0] last_group_q, group_q, group_d;
  logic [RollBits+3:0] pairs_left_q;
  logic roll_more, roll_short, roll_single, roll_swap, roll_cross, roll_cancel;
  logic request_next, advance_source, advance_source_b, due_d;
  logic op_uses_4lanes_d, op_uses_4lanes_q;
  logic [15:0] beat_width;
  logic [ 2:0] due_q;
  logic [2:0][VLEN/32-1:0] slice_due_q, slice_load;
  logic [2:0][VLEN/32-1:0][2:0] slice_word_q;
  logic due_position, due_hold, due_step;
  logic roll_due, roll_miss, force_addr_q, swapped_q, current_match;
  logic use_b_q, rows_fit;
  logic [3:0][4:0] selected_addr, rf_rows_q, data_rows_q;
  logic selected_fp, rf_fp_q, data_fp_q;
  logic [2:0][4:0] expected_q;
  logic [2:0] expected_word_q;
  logic [3:0] fault;
  logic arriving_fp, veto;
  assign selected_addr = EXTERNAL_READ_MUX ? i_selected_addr : o_raddr;
  assign selected_fp   = !EXTERNAL_READ_MUX || i_selected_fp;
`ifdef FROST_VEC_FP_TEST
  assign fault = i_refill_fault;
`else
  assign fault = '0;
`endif
  typedef struct packed {
    logic valid;
    logic owner;
    logic [2:0] word_idx;
  } read_tag_t;
  read_tag_t addr_tag_q, rf_tag_q, data_tag_q;

  logic [31:0] insn_q;
  logic [ 1:0] sew_q;
  logic [ 2:0] rm_q;
  logic [15:0] vl_q, idx_q, limit_q, source_idx_q;
  // Only the initial, nonempty body can insert a scalar at element zero.
  wire do_insert = idx_q == 0 && vl_q != 0;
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
  logic producer_finish, serial_finish, single_write_finish, reserve_write, context_flags_valid;
  logic [4:0] context_flags;
  logic [4:0] lane_latency, return_remaining_q;
  logic stream_context_q;
  logic broadcast_pending_q, broadcast_context_q, broadcast_enqueue, broadcast_grant;
  logic broadcast_last, producer_available;
  logic broadcast_live_q, broadcast_last_q;
  logic incoming_forward, first_snapshot_q, final_stream;
  logic [1:0] forwardable_q, forward_allowed;
  logic [1:0] forward_sew_q[2];
  logic [15:0] forward_vl_q[2];
  logic [31:0] forward_mask;
  logic forward_hit;
  logic [2:0] forward_sources_q;
  logic forward_owner_q, forward_ready, operands_ready;
  logic [LANES-1:0][63:0] forward_data;
  logic [15:0] operand_idx;
  logic prefetch_window, prefetch_candidate, prefetch_ready, fast_accept, prefetch_write_hazard;
  logic prepare_same, prepare_match_ok, prefetch_rw_hit;
  logic prepare_forward_q, query_same, query_valid_q, query_overlap_q;
  logic [1:0] prepare_match_q, prepare_sew_q;
  logic [15:0] prepare_vl_q, query_vstart_q;
  logic [1:0] prefetch_age_q;
  logic [31:0] prefetch_insn_q, prefetch_rw_q, prepare_wr_q;
  localparam int ForwardBeats = VLEN / (32 * LANES);
  localparam int ForwardBits  = ForwardBeats > 1 ? $clog2(ForwardBeats) : 1;
  logic [15:0] broadcast_next, broadcast_after_next;
  logic [15:0] broadcast_start, broadcast_bound, broadcast_start_next;
  logic [LANES-1:0] stream_active_q, lane_launch, lane_returns, lane_readies;
  logic [LANES-1:0] lane_readies_next, lane_ready_q;
  logic [LANES-1:0] real_ready, real_ready_next;
`ifdef FROST_VEC_FP_TEST
  logic [LANES-1:0] block_q;
  always_ff @(posedge i_clk) block_q <= i_rst ? '0 : i_block_next;
  // Pipelined min/max reductions run solely on non-blocking misc lanes
  // (o_ready/o_ready_next are always 1); ignore synthetic test backpressure on
  // redminmax_q so test harnesses cannot overflow the bounded partial pool.
  assign lane_readies = (RedMinMax && redminmax_q) ? real_ready : (real_ready & ~block_q);
  assign lane_readies_next = (RedMinMax && redminmax_q) ? real_ready_next :
      (real_ready_next & ~i_block_next);
`else
  assign lane_readies = real_ready;
  assign lane_readies_next = real_ready_next;
`endif
  logic order_ok_q, idx_done_q, take_b_q;
  logic [LANES-1:0][63:0] stream_a_q, stream_b_q, stream_c_q;
  logic [LANES-1:0][63:0] lane_results;
  logic [LANES-1:0][ 4:0] lane_exceptions;
  // Variable-latency iterative divide/sqrt (kind == 2) only executes on the
  // full lanes (0..IterLanes-1). Each lane saves one early result until
  // its own tag reaches the head, including when a younger beat wins.
  localparam int unsigned IterLanes = (LANES >= 2) ? 2 : 1;
  logic [2:0] lane_kind, lane_rm, lane_kind_q, lane_rm_q;
  logic iter_flight_q, iter_ready_q;
  logic [IterLanes-1:0] iter_done_q;
  logic [IterLanes-1:0][63:0] iter_res_q;
  logic [IterLanes-1:0][4:0] iter_flags_q;
  logic [LANES-1:0] joined_returns;
  logic [LANES-1:0][63:0] joined_results;
  logic [LANES-1:0][4:0] joined_exceptions;
  logic stream_result;
  logic [15:0] beat_idx;
  logic [4:0] beat_flags;
  localparam int unsigned PackedBits  = 64 * LANES;
  localparam int unsigned PackedBytes = 8 * LANES;
  logic [ PackedBits-1:0] packed_result;
  logic [PackedBytes-1:0] packed_enable;
  localparam int unsigned HeadByteBits = VLEN == 512 && Pair ? 8 : 7;
  localparam int unsigned MaxSkipElems = 4 * Bytes;
  localparam int unsigned MaxSkipBits = $clog2(MaxSkipElems);
  localparam int unsigned MaxGroupElems = Bytes / 2;
  localparam int unsigned GroupElemBits = $clog2(MaxGroupElems);
  localparam int unsigned MinBeatLanes = (LANES >= 2) ? 2 : 1;
  localparam int unsigned MaxGroupBeats = MaxGroupElems / MinBeatLanes;
  localparam int unsigned BeatIdxBits = $clog2(MaxGroupBeats);
  localparam int unsigned LaneShiftBase = (LANES >= 2) ? 1 : 0;
  localparam int unsigned W2BeatBits = (BeatIdxBits > 1) ? (BeatIdxBits - 1) : 1;
  localparam int unsigned W3BeatBits = (BeatIdxBits > 2) ? (BeatIdxBits - 2) : 1;
  logic [4:0] tag_head_q, tag_tail_q, tag_head_next;
  logic [5:0] tag_count_q, tag_count_d;
  logic tag_present_q, tag_room_q;
  logic [1:0] tag_forward_q;
  logic [MaskBits-1:0] head_idx_q;
  logic [HeadByteBits-1:0] head_byte_q;
  logic [4:0] head_waddr_q;
  logic [LANES-1:0] head_active_q;
  logic head_context_q;
  logic [1:0] head_dw_q;
  logic snap_to_stream, capture_to_stream;
  logic mask_skip_q, snap_b0_active;
  logic [15:0] eff_following_idx;
  logic eff_group_end, eff_final_stream, stream_raddr_step;
  logic [7:0] snap_group_active, group_active_q;
  logic snap_any_active;
  logic [2:0] snap_grp0, cur_grp, cur_grp_q;
  logic [MaxGroupBeats-1:0] snap_g0_beats, snap_g0_rem, cur_grp_beats_q;
  logic [MaxGroupBeats-1:0] read_grp_beats, read_grp_beats_q;
  logic [MaskBits-1:0] skip_next_idx_q;
  logic skip_next_group_end_q, skip_next_final_q;
  logic [2:0] skip_next_grp_q;
  logic snap_la_found, snap_next_grp_found;
  logic [BeatIdxBits-1:0] snap_la_pos;
  logic [2:0] snap_next_grp;
  logic [15:0] snap_la_elem;
  logic la_beat_found, la_grp_found, read_b_found;
  logic [BeatIdxBits-1:0] la_beat_pos, read_b_pos, beat_in_grp;
  logic [2:0] la_next_grp;
  logic [15:0] la_beat_elem, read_first_elem;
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
  // Physical lanes share one register snapshot and one packed write port.
  // At LANES=4, ops outside FMA/misc execute at beat_width=2 on the two full
  // lanes. The aligned first beat masks off slots before vstart.
  assign beat_width = (LANES == 4) ? (op_uses_4lanes_q ? 16'd4 : 16'd2) : 16'(LANES);
  assign beat_idx   = idx_q & ~(beat_width - 16'd1);
  // A beat can only advance within a four-element block or to the
  // start of the next one. Compare both candidates in parallel so that
  // the width selects a verdict independently of the index increment.
  // The block increment wraps at the same 16-bit boundary as the index.
  logic [1:0] last_slot, next_slot;
  logic [13:0] next_block;
  logic block_done, slot_done, following_done;
  assign last_slot = idx_q[1:0] | {stream_q && LANES == 4 && op_uses_4lanes_q, stream_q};
  assign next_slot = last_slot + 2'd1;
  assign next_block = idx_q[15:2] + 14'd1;
  assign following_idx = (&last_slot) ? {next_block, 2'b00} : {idx_q[15:2], next_slot};
  // A block advance can reach a limit at the start of the next block.
  // Test that adjacency without waiting for next_block. Adding one
  // toggles bit zero. Each higher bit toggles exactly when the bit
  // below changes from one to zero. At wrap only limit zero is done.
  wire adjacent_block = (idx_q[2] != limit_q[2]) &&
      ((idx_q[15:3] ^ limit_q[15:3]) == (idx_q[14:2] & ~limit_q[14:2]));
  assign block_done = (!(&idx_q[15:2]) && idx_q[15:2] >= limit_q[15:2]) ||
      (adjacent_block && limit_q[1:0] == 0);
  assign slot_done = idx_q[15:2] > limit_q[15:2] ||
      (idx_q[15:2] == limit_q[15:2] && next_slot >= limit_q[1:0]);
  assign following_done = (&last_slot) ? block_done : slot_done;
  // A register ends when the last element of the beat has all its
  // within-register index bits set. A stream rounds down to a whole beat,
  // including the first beat after a restart.
  always_comb begin
    logic [ByteBits-1:0] idx_low;
    idx_low = idx_q[ByteBits-1:0];
    if (stream_q && LANES > 1) idx_low[0] = 1'b1;
    if (stream_q && LANES == 4 && op_uses_4lanes_q) idx_low[1:0] = 2'b11;
    case (group_width)
      2'd0: group_end = &idx_low;
      2'd1: group_end = &idx_low[ByteBits-2:0];
      2'd2: group_end = &idx_low[ByteBits-3:0];
      default: group_end = &idx_low[ByteBits-4:0];
    endcase
  end
  // Launch reads registered verdicts. The lane controls change only in PRE
  // and SNAP (or on fast_accept into EXTRACT), before STREAM, so each lane's
  // readiness after an edge (o_ready_next) and the in-order return check are
  // known a cycle early. STREAM never directly follows a reset edge, where the
  // prediction can differ.
  assign lane_ready = &(lane_ready_q | ~stream_active_q);
  // The proof can stop a whole beat or drop a lookahead token. Neither
  // control exists in a production build.
`ifdef BF16_WALK_STRESS
  (* anyseq *) logic stall_beat, drop_token;
`else
  wire stall_beat = 1'b0;
  wire drop_token = 1'b0;
`endif
  // The two full lanes can work on different masked beats. Reserve each
  // lane once and release at most one reservation per clock, in FIFO order.
  // The front mask is the oldest reservation. Any other owned lane is
  // the next reservation, necessarily a singleton on the opposite lane.
  logic [IterLanes-1:0] iter_owned_q, iter_front_q;
  wire [IterLanes-1:0] iter_start = (stream_launch && lane_kind_q == 3'd2) ?
      stream_active_q[IterLanes-1:0] : '0;
  // When these units become idle, the last result is one lane register
  // away. A new entry can start then. Its result cannot reach a saved
  // slot before the old tag retires. The ordinary ready check still
  // observes injected stalls, which do not delay a unit already running.
  wire iter_release = &(real_ready_next[IterLanes-1:0] | ~iter_front_q);
  wire [IterLanes-1:0] iter_keep = iter_owned_q & ~(iter_release ? iter_front_q : '0);
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      iter_owned_q <= '0;
      iter_front_q <= '0;
      iter_ready_q <= 1'b1;
    end else begin
      // Only the result tags remain live while the instruction drains.
      // Preparation in IDLE can already change the width used for ready.
      iter_owned_q <= idle_port_q ? '0 : iter_keep | iter_start;
      iter_front_q <= idle_port_q ? '0 : !(|iter_keep) ? iter_start :
          iter_release ? iter_keep : iter_front_q;
      iter_ready_q <= stream_launch ? lane_kind_q == 3'd2 :
          tag_count_q == 0 || (tag_count_q == 1 && stream_result) ||
          (iter_flight_q && head_context_q == context_q && head_dw_q == dw);
    end
  end
  wire iter_slot = iter_ready_q && !(|(iter_owned_q & stream_active_q[IterLanes-1:0]));
  assign stream_launch = issue_q && !redminmax_q && !stall_beat && (|stream_active_q) &&
      lane_ready && tag_room_q && order_ok_q &&
      (lane_kind_q == 3'd2 ? iter_slot : !iter_flight_q);
  assign stream_step = (issue_q && !redminmax_q && !stall_beat &&
      (!(|stream_active_q) || stream_launch)) || sum_step || mm_step;
  // A launch sets return_remaining_q to lane_latency; otherwise it counts down.
  logic [4:0] remaining_next;
  assign remaining_next = return_remaining_q - 5'(return_remaining_q != 0);
  always_ff @(posedge i_clk) begin
    lane_ready_q <= lane_readies_next;
    order_ok_q   <= i_rst || stream_launch || lane_latency == 0 || lane_latency >= remaining_next;
  end
  always_comb begin
    joined_returns    = lane_returns;
    joined_results    = lane_results;
    joined_exceptions = lane_exceptions;
    for (int l = 0; l < IterLanes; l++) begin
      joined_returns[l] = iter_done_q[l] | lane_returns[l];
      if (iter_done_q[l]) begin
        joined_results[l]    = iter_res_q[l];
        joined_exceptions[l] = iter_flags_q[l];
      end
    end
  end
  assign tag_head_next = tag_head_q + 5'd1;
  // A fully saved younger beat can retire without another return pulse.
  wire beat_return = iter_flight_q ?
      (joined_returns & head_active_q) == head_active_q : |lane_returns;
  assign stream_result = tag_present_q && beat_return;
  assign o_waddr = dot_pair_q ? pair_waddr_q : stream_we_q ? stream_waddr_q : serial_waddr_q;
  assign o_wdata = dot_pair_q ? pair_q_data : stream_we_q ? stream_wdata_q : serial_wdata_q;
  assign o_wbe = dot_pair_q ? '1 : stream_we_q ? stream_wbe_q : serial_wbe_q;
  logic [4:0] flags_q, acc_flags_q;
  logic [5:0] f6;
  logic [4:0] vd, vs1, vs2;
  logic scalar_form, reduce_op, conversion, mask_dest;
  logic ordered_sum_q;
  logic scalar_move, merge_op, slide_op;
  logic bf_d, bf_mac_d, bf_q, bf_mac_q, expand_q;
  assign bf_d = riscv_pkg::vector_bf16(insn_q);
  assign bf_mac_d = riscv_pkg::vector_bf16_mac(insn_q);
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
  assign narrowing_d = (conversion_d && vs1[4:3] == 2) || riscv_pkg::vector_bf16_narrow(insn_q);
  assign mask_dest_d = f6 >= 6'h18 && f6 <= 6'h1f;
  assign scalar_move_d = f6 == 6'h10;
  assign merge_op_d = f6 == 6'h17;
  assign slide_op_d = f6 == 6'h0e || f6 == 6'h0f;
  wire use_b_d = !scalar_form_d && !conversion_d && f6 != 6'h13;
  wire wide_vs2_d = f6 == 6'h34 || f6 == 6'h36;
  assign aw_d = sew_q + 2'(narrowing_d || wide_vs2_d);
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

  // Each element starts at a multiple of its size, so one aligned word
  // contains it in full. Select that word before selecting the subfield.
  function automatic logic [63:0] read_element(
      input logic [VLEN-1:0] row, input logic [ByteBits-1:0] offset, input logic [1:0] width);
    logic [63:0] word_data;
    word_data = row[64*int'(offset[ByteBits-1:3])+:64];
    case (width)
      0: read_element = 64'(word_data[8*int'(offset[2:0])+:8]);
      1: read_element = 64'(word_data[16*int'(offset[2:1])+:16]);
      2: read_element = 64'(word_data[32*int'(offset[2])+:32]);
      default: read_element = word_data;
    endcase
  endfunction

  function automatic logic [63:0] unbox(input logic [63:0] x, input logic [1:0] w);
    case (w)
      1: unbox = x[63:16] == '1 ? 64'(x[15:0]) : 64'h7e00;
      2: unbox = x[63:32] == '1 ? 64'(x[31:0]) : 64'h7fc00000;
      default: unbox = x;
    endcase
  endfunction

  logic [3:0] lane_op, lane_op_q;
  logic lane_signed, lane_neg_prod, lane_neg_add;
  logic lane_signed_q, lane_neg_prod_q, lane_neg_add_q;
  logic swap_ab, dest_a, swap_ab_q, dest_a_q;
  logic [63:0] lane_a, lane_b, lane_c;
  logic lane_valid;
  logic [63:0] lane_result;
  logic [4:0] lane_flags;
  assign incoming_sum_fp16 = Sum && i_insn[14:12] == 3'd1 && i_sew == 2'd1 &&
      (i_insn[31:26] == 6'h01 || i_insn[31:26] == 6'h03);
  assign incoming_sum = (Sum && vec_pkg::vector_fp_sum(i_insn, i_sew)) || incoming_sum_fp16;
  assign incoming_cmp = i_insn[31:26] >= 6'h18 && i_insn[31:26] <= 6'h1f;
  assign incoming_redminmax = RedMinMax && i_insn[14:12] != 5 &&
      (i_insn[31:26] == 6'h05 || i_insn[31:26] == 6'h07);
  assign incoming_stream = vec_pkg::vector_fp_stream(
      i_insn
  ) || incoming_sum || incoming_cmp || incoming_redminmax;
  assign incoming_broadcast = i_insn[31:26] == 6'h17 && i_insn[25];
  assign decoded_overlap = vec_pkg::vector_fp_overlap(
      i_insn
  ) || (Sum && vec_pkg::vector_fp_sum(
      i_insn, i_sew
  ));
  assign incoming_overlap = PREDECODED_OVERLAP ? i_overlap : decoded_overlap;
  // Only complete, same-width source groups use beat forwarding. Other
  // geometries retain the register hazard interlock and their snapshot path.
  logic forward_shape;
  assign forward_shape = !riscv_pkg::vector_bf16(
      i_insn
  ) && i_sew >= 2 && i_vstart == 0 && i_vl != 0 && i_vl <= (16'(Bytes) >> i_sew) && i_insn[25] &&
      i_wr_mask == (32'h1 << i_insn[11:7]);
  assign incoming_forward = forward_shape &&
      (i_insn[31:26] == 0 || i_insn[31:26] == 2 || i_insn[31:26] == 6'h24 ||
       i_insn[31:26] == 6'h27 || (i_insn[31:26] >= 6'h28 && i_insn[31:26] <= 6'h2f));
  // A same-width sum can take its elements from a producer in flight. Its own
  // result is never forwarded.
  assign incoming_consumer = incoming_forward ||
      (forward_shape && incoming_sum && i_insn[31:30] == 2'b00);
  for (genvar k = 0; k < 2; k++) begin : g_forward_owner
    assign forward_allowed[k] = prepare_match_q[k];
    // Qualify each owner with next cycle's tag presence before the
    // returning beat chooses its forwarding path.
    always_ff @(posedge i_clk) begin
      if (i_rst) tag_forward_q[k] <= 1'b0;
      else if (accept_instruction && context_id == 1'(k))
        tag_forward_q[k] <= tag_count_d != 0 && incoming_forward;
      else tag_forward_q[k] <= tag_count_d != 0 && forwardable_q[k];
    end
    always_ff @(posedge i_clk) begin
      if (i_rst || accept_instruction || !i_prepare) prepare_match_q[k] <= 1'b0;
      else
        prepare_match_q[k] <= incoming_consumer && forwardable_q[k] &&
          i_sew == forward_sew_q[k] && i_vl <= forward_vl_q[k];
      if (accept_instruction && context_id == 1'(k)) begin
        forwardable_q[k] <= incoming_forward;
        forward_sew_q[k] <= i_sew;
        forward_vl_q[k]  <= i_vl;
      end
    end
  end
  assign operand_idx = state == STREAM ? following_idx : beat_idx;
  // A sum also waits here for the unit to finish an earlier one.
  assign operands_ready = (!(|forward_sources_q) || forward_ready) && !(sum_new_q && !sum_free);
  // Admission supplies i_prepare only while the FP read ports are owned and
  // the queued instruction has no external register hazard. Require that
  // qualification and the same candidate throughout the complete VRF read.
  assign prefetch_window = context_busy && forwardable_q[context_q] &&
      (state == SNAP || state == EXTRACT || state == STREAM || state == IDLE);
  assign prefetch_candidate = prefetch_window && i_prepare && !roll_q;
  // Decode and length qualification cross a register while the candidate's
  // VRF read is prepared. Any changed descriptor invalidates that result.
  assign query_same = query_valid_q && prefetch_insn_q == i_insn &&
      prefetch_rw_q == i_rw_mask && prepare_wr_q == i_wr_mask &&
      prepare_sew_q == i_sew && prepare_vl_q == i_vl && query_vstart_q == i_vstart;
  assign prepare_same = query_same && i_vstart == 0;
  // With REGISTERED_HAZARD the queued head descriptor stays constant while
  // i_prepare remains high without acceptance, and prepare_forward_q already
  // qualifies i_vstart == 0. Keeping the descriptor comparator and queue read
  // mask off the fast-accept path keeps the queue storage out of state and
  // offset enables. A VRF write on cycle 0 (prefetch_age_q == 0) coincides
  // with latching raddr_q, so the cycle-1 VRF read already sees the new data.
  assign prepare_match_ok = REGISTERED_HAZARD ? 1'b1 : prepare_same;
  assign prefetch_rw_hit = REGISTERED_HAZARD ?
      (prefetch_age_q != 0 && prefetch_rw_q[o_waddr]) : i_rw_mask[o_waddr];
  // A completed third-party owner may have just changed a prefetched source.
  // Its last write must cross the VRF registers unless the current producer
  // replaces that source through qualified forwarding.
  assign prefetch_write_hazard = o_we && prefetch_rw_hit &&
      !(prepare_match_ok && forward_allowed[context_q] && forward_hit && o_waddr == vd);
  assign prefetch_ready = prefetch_candidate && prepare_forward_q && prepare_match_ok &&
      !prefetch_write_hazard &&
      prefetch_age_q >= (VRF_REG_DATA ? 2'd3 : 2'd2);
  assign fast_accept = accept_instruction && prefetch_ready;
  always_ff @(posedge i_clk) begin
    if (i_rst || accept_instruction || !prefetch_candidate || prefetch_write_hazard)
      prefetch_age_q <= '0;
    else if (!prepare_match_ok) prefetch_age_q <= 1;
    else if (prefetch_age_q != 3) prefetch_age_q <= prefetch_age_q + 1'b1;
    if (i_rst || accept_instruction || !i_prepare) prepare_forward_q <= 1'b0;
    else prepare_forward_q <= incoming_consumer;
    // Query the context hazards from a registered descriptor when
    // REGISTERED_HAZARD is disabled; the current descriptor must match before
    // a busy executor can accept the result.
    query_valid_q <= !i_rst;
    prefetch_insn_q <= i_insn;
    prefetch_rw_q <= i_rw_mask;
    prepare_wr_q <= i_wr_mask;
    prepare_sew_q <= i_sew;
    prepare_vl_q <= i_vl;
    query_vstart_q <= i_vstart;
    query_overlap_q <= incoming_overlap;
  end
  wire forward_return = beat_return && (head_context_q ? tag_forward_q[1] : tag_forward_q[0]);
  vec_fp_forward #(
      .VLEN (VLEN),
      .LANES(LANES)
  ) u_forward (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_allocate(accept_instruction),
      .i_allocate_id(context_id),
      .i_return(forward_return),
      .i_return_id(head_context_q),
      .i_return_beat(ForwardBits'(head_idx_q / LANES)),
      .i_data(lane_results),
      .i_read_id(forward_owner_q),
      .i_read_beat(ForwardBits'(operand_idx / LANES)),
      .o_ready(forward_ready),
      .o_data(forward_data)
  );
  assign broadcast_start = idx_q << dw;
  assign broadcast_bound = limit_q << dw;
  assign broadcast_start_next = (broadcast_start & ~(16'(Bytes - 1))) + 16'(Bytes);
  assign broadcast_next = (broadcast_byte_q & ~(16'(Bytes - 1))) + 16'(Bytes);
  assign broadcast_after_next = broadcast_next + 16'(Bytes);
  assign broadcast_last = broadcast_last_q;
  assign broadcast_grant = broadcast_pending_q && !stream_we_q;
  assign broadcast_enqueue = bc_port_q && broadcast_live_q &&
      (!broadcast_pending_q || broadcast_grant);
  // Outside a rolling stream, advance equal-width data ports together.
  // Use the general address stage for mixed widths and for a context
  // whose ports may already be preparing another head.
  wire step_registers = LANES * 64 <= VLEN && aw == dw && bw == dw &&
      !forwardable_q[context_q] && !roll_q && !force_addr_q;
  // The 32-bit side determines the boundary for both conversions and MACs.
  // Hold the request through both VRF registers. The penultimate step saves
  // the final operands from the old snapshot and installs the next group.
  localparam bit Bf16Rolling = riscv_pkg::VectorBf16Rolling && riscv_pkg::VectorZvfbfmin &&
      (VLEN == 256 || VLEN == 512) && VRF_REG_DATA && LANES == 2;
  localparam int unsigned BfShift = ByteBits - 2;
  localparam logic [15:0] BfElems = 16'(VLEN / 32);
  logic bf_roll_q, bf_roll_installed_q;
  logic bf_roll_request, bf_roll_swap, bf_roll_take, bf_roll_match;
  logic [15:0] bf_roll_index, bf_next_group;
  assign bf_next_group = (beat_idx & ~(BfElems - 16'd1)) + BfElems;
  assign bf_roll_swap = Bf16Rolling && bf_roll_q && stream_step &&
      beat_idx[BfShift-1:0] == BfShift'(BfElems - 16'd4) && bf_next_group < limit_q;
  assign bf_roll_take = bf_roll_swap && bf_roll_match;
  assign bf_roll_index = state == SNAP ? BfElems : bf_next_group + BfElems;
  assign bf_roll_request = Bf16Rolling && ((state == SNAP && bf_roll_q) || bf_roll_take) &&
      bf_roll_index < limit_q;
  if (Bf16Rolling) begin : g_bf_roll
    // The group and owner stay fixed for every repeated VRF sample.
    // A new request restarts the age. A stall can age a token but cannot
    // consume it or change the installed snapshot.
    logic [2:0] age_q;
    logic bf_owner_q;
    logic [2:0] bf_group_q;
    wire same_group = bf_owner_q == context_q && bf_group_q == bf_next_group[BfShift+:3];
    assign bf_roll_match = !drop_token && age_q[2] && same_group;
    always_ff @(posedge i_clk) begin
      if (i_rst || accept_instruction || producer_finish) begin
        bf_roll_q <= 1'b0;
        age_q <= '0;
        bf_roll_installed_q <= 1'b0;
      end else begin
        if (state == PRE)
          bf_roll_q <= !dot_pair_q && bf_d && stream_q && first_snapshot_q && vl_q > BfElems &&
              vec_pkg::vector_fp_overlap(
              insn_q
          ) && !(|forward_sources_q) && !prefetch_candidate;
        if (bf_roll_request) begin
          bf_owner_q <= context_q;
          bf_group_q <= bf_roll_index[BfShift+:3];
          age_q <= 3'b001;
        end else if (bf_roll_swap) age_q <= '0;
        else age_q <= {|age_q[2:1], age_q[0], 1'b0};
        if (bf_roll_swap) begin
          bf_roll_installed_q <= bf_roll_match;
          // Keep the saved last pair and fall back to ADDRESS after it.
          if (!bf_roll_match) bf_roll_q <= 1'b0;
        end else if (stream_step && group_end) bf_roll_installed_q <= 1'b0;
      end
    end
  end else begin : g_no_bf_roll
    assign bf_roll_q = 1'b0;
    assign bf_roll_match = 1'b0;
    assign bf_roll_installed_q = 1'b0;
  end

  assign final_stream = stream_step && following_done;
  // Restrict masked beat and register skipping strictly to non-rolling,
  // non-accumulator streaming ops (never slides, merges, moves, or reductions).
  // Registered in PRE to keep mask-skip decode off SNAP/READ/STREAM paths.
  logic limit_fits_skip_d, mask_skip_d;
  always_comb begin
    case (widest_d)
      2'd1:
      limit_fits_skip_d = (limit_q[15:MaxSkipBits+1] == '0) &&
          (!limit_q[MaxSkipBits] || limit_q[MaxSkipBits-1:0] == '0);
      2'd2:
      limit_fits_skip_d = (limit_q[15:MaxSkipBits] == '0) &&
          (!limit_q[MaxSkipBits-1] || limit_q[MaxSkipBits-2:0] == '0);
      2'd3:
      limit_fits_skip_d = (limit_q[15:MaxSkipBits-1] == '0) &&
          (!limit_q[MaxSkipBits-2] || limit_q[MaxSkipBits-3:0] == '0);
      default: limit_fits_skip_d = 1'b0;
    endcase
  end
  assign mask_skip_d = stream_q && !insn_q[25] && !roll_eligible && !dot_pair_q &&
      !cmp_q && !redminmax_q && !sum_q && !sum_new_q && !bf_d && !(|forward_sources_q) &&
      limit_fits_skip_d;
  always_ff @(posedge i_clk) begin
    if (i_rst || accept_instruction) mask_skip_q <= 1'b0;
    else if (state == PRE) mask_skip_q <= mask_skip_d;
  end
  wire mask_skip = mask_skip_q && !roll_q && !bf_roll_q && !force_addr_q;
  function automatic logic [2:0] elem_group(input logic [15:0] ei);
    case (group_width)
      2'd1:    elem_group = 3'(ei >> (ByteBits - 1));
      2'd2:    elem_group = 3'(ei >> (ByteBits - 2));
      default: elem_group = 3'(ei >> (ByteBits - 3));
    endcase
  endfunction
  function automatic logic [15:0] beat_to_elem(input logic [2:0] grp,
                                               input logic [BeatIdxBits-1:0] b);
    logic [15:0] beat_off;
    beat_off = (LANES == 4 && op_uses_4lanes_q) ? (16'(b) << 2) : (16'(b) << LaneShiftBase);
    case (group_width)
      2'd1:    beat_to_elem = (16'(grp) << (ByteBits - 1)) | beat_off;
      2'd2:    beat_to_elem = (16'(grp) << (ByteBits - 2)) | beat_off;
      default: beat_to_elem = (16'(grp) << (ByteBits - 3)) | beat_off;
    endcase
  endfunction
  function automatic logic [3:0] tzcnt8(input logic [7:0] v);
    logic lo_any;
    logic [3:0] h;
    lo_any = |v[3:0];
    h = lo_any ? v[3:0] : v[7:4];
    tzcnt8 = {|v, !lo_any, !(h[0] | h[1]), !h[0] & (h[1] | !h[2])};
  endfunction
  function automatic logic [BeatIdxBits:0] tzcnt_beats(input logic [MaxGroupBeats-1:0] v);
    logic [3:0] r0, r1, r2, r3;
    logic [31:0] vp;
    logic lo16, lo8;
    vp = 32'(v);
    r0 = tzcnt8(vp[7:0]);
    r1 = tzcnt8(vp[15:8]);
    r2 = tzcnt8(vp[23:16]);
    r3 = tzcnt8(vp[31:24]);
    if (MaxGroupBeats <= 8) begin
      tzcnt_beats = {r0[3], BeatIdxBits'(r0[2:0])};
    end else if (MaxGroupBeats <= 16) begin
      lo8 = r0[3];
      tzcnt_beats = (BeatIdxBits + 1)'({r0[3] | r1[3], !lo8, lo8 ? r0[2:0] : r1[2:0]});
    end else begin
      lo16 = r0[3] | r1[3];
      lo8 = lo16 ? r0[3] : r2[3];
      tzcnt_beats = (BeatIdxBits + 1)'({
        r0[3] | r1[3] | r2[3] | r3[3],
        !lo16,
        !lo8,
        lo16 ? (lo8 ? r0[2:0] : r1[2:0]) : (lo8 ? r2[2:0] : r3[2:0])
      });
    end
  endfunction
  // PRE (direct reads) or PRE2 (registered reads) supplies both ends
  // of the snapshot interval. Neither index changes on entry to SNAP.
  // Qualify all eight possible register groups before the mask arrives.
  // limit_fits_skip_d bounds a skipping stream to MaxSkipElems. Keep
  // the extra limit bit for a stream that fills all eight groups.
  logic [MaxSkipElems-1:0] snap_range_q;
  always_ff @(posedge i_clk) begin
    if (state == PRE || state == PRE2) begin
      for (int e = 0; e < MaxSkipElems; e++)
      snap_range_q[e] <= (idx_q <= 16'(e)) && (16'(e) < 16'(limit_q[MaxSkipBits:0]));
    end
  end
  wire [MaxSkipElems-1:0] snap_eff = i_rdata[3][MaxSkipElems-1:0] & snap_range_q;
  logic [MaxSkipElems/MinBeatLanes-1:0] snap_beats;
  always_comb begin
    logic [MaxGroupBeats-1:0] snap_g0_beats2;
    for (int j = 0; j < MaxSkipElems / MinBeatLanes; j++) begin
      snap_beats[j] = |snap_eff[MinBeatLanes*j+:MinBeatLanes];
    end
    snap_group_active = 8'd0;
    for (int g = 0; g < 8; g++) begin
      case (group_width)
        2'd1:
        snap_group_active[g] = |snap_beats[(g*(Bytes/(2*MinBeatLanes)))+:(Bytes/(2*MinBeatLanes))];
        2'd2:
        snap_group_active[g] = |snap_beats[(g*(Bytes/(4*MinBeatLanes)))+:(Bytes/(4*MinBeatLanes))];
        default:
        snap_group_active[g] = |snap_beats[(g*(Bytes/(8*MinBeatLanes)))+:(Bytes/(8*MinBeatLanes))];
      endcase
    end
    case (group_width)
      2'd1: snap_g0_beats2 = snap_beats[0+:MaxGroupBeats];
      2'd2: snap_g0_beats2 = MaxGroupBeats'(snap_beats[0+:(Bytes/(4*MinBeatLanes))]);
      default: snap_g0_beats2 = MaxGroupBeats'(snap_beats[0+:(Bytes/(8*MinBeatLanes))]);
    endcase
    if (LANES == 4 && op_uses_4lanes_q) begin
      snap_g0_beats = '0;
      for (int b = 0; b < MaxGroupBeats / 2; b++) begin
        snap_g0_beats[b] = |snap_g0_beats2[2*b+:2];
      end
    end else begin
      snap_g0_beats = snap_g0_beats2;
    end
  end
  // Group the cast so the complement applies to the mask, never its width.
  assign snap_g0_rem = snap_g0_beats & ~(MaxGroupBeats'(1));
  assign {snap_any_active, snap_grp0} = tzcnt8(snap_group_active);
  assign snap_b0_active = snap_g0_beats[0];
  assign {snap_la_found, snap_la_pos} = tzcnt_beats(snap_g0_rem);
  assign {snap_next_grp_found, snap_next_grp} = tzcnt8(snap_group_active & 8'hfe);
  assign snap_la_elem = beat_to_elem(3'd0, snap_la_pos);
  assign cur_grp = elem_group(beat_idx);
  // Shared 8-bit priority encoder for CAPTURE, EXTRACT, and STREAM lookahead.
  assign {la_beat_found, la_beat_pos} = tzcnt_beats(cur_grp_beats_q);
  assign la_beat_elem = beat_to_elem(cur_grp_q, la_beat_pos);
  assign {la_grp_found, la_next_grp} = tzcnt8(group_active_q & (8'hfe << cur_grp_q));
  // Per-group active beat extractor used in READ (after ADDRESS or STREAM).
  always_comb begin
    logic [MaxGroupElems-1:0] grp_m, grp_eff;
    logic [GroupElemBits-1:0] lo_k, lim_lo;
    logic [3:0] lim_hi;
    logic [BeatIdxBits-1:0] beat_in_grp2;
    logic [MaxGroupBeats-1:0] read_grp_beats2;
    case (group_width)
      2'd1: begin
        grp_m = mask_q[(int'(cur_grp_q)*(Bytes/2))+:MaxGroupElems];
        lo_k = idx_q[GroupElemBits-1:0];
        lim_hi = limit_q[GroupElemBits+:4];
        lim_lo = limit_q[GroupElemBits-1:0];
        beat_in_grp2 = idx_q[LaneShiftBase+:BeatIdxBits];
      end
      2'd2: begin
        grp_m = MaxGroupElems'(mask_q[(int'(cur_grp_q)*(Bytes/4))+:(Bytes/4)]);
        lo_k = GroupElemBits'(idx_q[GroupElemBits-2:0]);
        lim_hi = limit_q[(GroupElemBits-1)+:4];
        lim_lo = GroupElemBits'(limit_q[GroupElemBits-2:0]);
        beat_in_grp2 = BeatIdxBits'(idx_q[LaneShiftBase+:W2BeatBits]);
      end
      default: begin
        grp_m = MaxGroupElems'(mask_q[(int'(cur_grp_q)*(Bytes/8))+:(Bytes/8)]);
        lo_k = GroupElemBits'(idx_q[GroupElemBits-3:0]);
        lim_hi = limit_q[(GroupElemBits-2)+:4];
        lim_lo = GroupElemBits'(limit_q[GroupElemBits-3:0]);
        beat_in_grp2 = (BeatIdxBits > 2) ? BeatIdxBits'(idx_q[LaneShiftBase+:W3BeatBits]) : '0;
      end
    endcase
    beat_in_grp = (LANES == 4 && op_uses_4lanes_q) ? (beat_in_grp2 >> 1) : beat_in_grp2;
    for (int k = 0; k < MaxGroupElems; k++) begin
      logic ge_lo, lt_hi;
      ge_lo = (GroupElemBits'(k) >= lo_k);
      lt_hi = ({1'b0, cur_grp_q} < lim_hi) ||
          ({1'b0, cur_grp_q} == lim_hi && GroupElemBits'(k) < lim_lo);
      grp_eff[k] = grp_m[k] && ge_lo && lt_hi;
    end
    for (int b = 0; b < MaxGroupBeats; b++) begin
      read_grp_beats2[b] = |grp_eff[MinBeatLanes*b+:MinBeatLanes];
    end
    if (LANES == 4 && op_uses_4lanes_q) begin
      read_grp_beats = '0;
      for (int b = 0; b < MaxGroupBeats / 2; b++) begin
        read_grp_beats[b] = |read_grp_beats2[2*b+:2];
      end
    end else begin
      read_grp_beats = read_grp_beats2;
    end
  end
  wire [MaxGroupBeats-1:0] read_eff_beats = VRF_REG_DATA ? read_grp_beats_q : read_grp_beats;
  assign {read_b_found, read_b_pos} = tzcnt_beats(read_eff_beats);
  assign read_first_elem = beat_to_elem(cur_grp_q, read_b_pos);
  wire snap_direct = (state == SNAP) && stream_q && !broadcast_q && first_snapshot_q &&
      !(roll_q && roll_short) && (!mask_skip || snap_b0_active);
  (* keep = "true" *) logic capture_direct;
  assign capture_direct = (state == CAPTURE) && stream_q;
  assign snap_to_stream = snap_direct && operands_ready;
  assign capture_to_stream = capture_direct && operands_ready;
  assign eff_following_idx = mask_skip ? (skip_next_final_q ? limit_q : 16'(skip_next_idx_q)) :
      following_idx;
  assign eff_group_end = mask_skip ? skip_next_group_end_q : group_end;
  assign eff_final_stream = stream_step && (mask_skip ? skip_next_final_q : following_done);
  assign stream_raddr_step = (state == STREAM) && stream_step && eff_group_end && step_registers &&
      !eff_final_stream && (!mask_skip || (4'(skip_next_grp_q) == (4'(cur_grp_q) + 4'd1)));
  assign producer_available = idle_port_q || (broadcast_enqueue && broadcast_last);
  assign o_ready = producer_available && context_ready &&
      (REGISTERED_HAZARD || !context_busy || query_same);
  // Acceptance relies on i_valid implying o_ready, including under SYNTHESIS.
  // vec_unit.sv gates split FP issue with readiness; vec_engine.sv gates unified
  // issue with idle. The assertion below checks the contract outside SYNTHESIS.
  assign accept_instruction = i_valid;
  // Reductions and scalar inserts have one write. All flags are ready
  // by WRITE, so neither needs to advance to another element.
  assign single_write_finish = state == WRITE && (reduce_op || scalar_move);
  assign producer_finish = eff_final_stream || single_write_finish ||
      (state == ADDRESS && idx_done_q) ||
      (state == BCAST_FORMAT && (!broadcast_live_q ||
                                (broadcast_enqueue && broadcast_last)));
  assign serial_finish = !stream_q && (single_write_finish || (state == ADDRESS && idx_done_q));
  assign reserve_serial = state == FORMAT && write_q;
  // A sharing instruction reserves each packed register write once, with the
  // launch of its last beat, and releases it when port 0 takes the write.
  // Streamed compares reserve one write on the first active beat; pipelined
  // min/max reductions reserve one write at SNAP when vstart < vl.
  assign reserve_write = (stream_launch && (!dot_pair_q || group_end) &&
      (!cmp_q || !cmp_reserved_q)) || broadcast_enqueue || reserve_serial || sum_open || mm_open;
  // A paired request writes only on a grant. Qualify the request here
  // so the owner and the pair queue can check the grant in parallel.
  logic pair_grant;
  (* keep = "true" *)logic context_write;
  assign pair_grant = dot_pair_q && i_wr_grant;
  assign context_write = o_we && (!dot_pair_q || pair_grant);
  assign context_flags_valid = stream_result || serial_finish || sum_take || mm_emit_write;
  assign context_flags = stream_result ? beat_flags :
      sum_take ? sum_flags : mm_emit_write ? mm_flags_q : acc_flags_q;
  vec_fp_contexts #(
      .REGISTERED_HAZARD(REGISTERED_HAZARD),
      .SOURCE_RELEASE(Sum)
  ) u_contexts (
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
      .i_forward_addr(o_waddr),
      .o_forward_mask(forward_mask),
      .o_forward_hit(forward_hit),
      .i_next_a(i_next_a),
      .i_next_a_rw_mask(i_next_a_rw_mask),
      .i_next_a_wr_mask(i_next_a_wr_mask),
      .i_next_b(i_next_b),
      .i_next_b_rw_mask(i_next_b_rw_mask),
      .i_next_b_wr_mask(i_next_b_wr_mask),
      .o_pmu_conflict(o_pmu_conflict),
      .o_ready(context_ready),
      .o_allocate_id(context_id),
      .o_busy(context_busy),
      .o_wr_mask(o_wr_mask),
      .o_rw_mask(o_rw_mask),
      .i_reserve(reserve_write),
      .i_reserve_id(context_q),
      .i_write(context_write),
      .i_write_id(stream_we_q ? stream_context_q :
          broadcast_grant ? broadcast_context_q : serial_context),
      .i_finish(producer_finish),
      .i_finish_id(context_q),
      .i_flags_valid(context_flags_valid),
      .i_flags_id(stream_result ? head_context_q : sum_take ? sum_owner : context_q),
      .i_flags(context_flags),
      .o_done(context_done),
      .o_done_id(context_done_id),
      .o_flags_valid(o_flags_valid),
      .o_flags(o_flags)
  );

  logic ordered_valid, ordered_launch, ordered_continue, serial_start;
  logic ordered_feedback;
  // A non-final reduction has no element write to retire. Advance the
  // source index with the accumulator, including at a register boundary.
  wire  reduction_more = reduce_op && !following_done;
  logic [63:0] ordered_result, ordered_next_a_q;
  logic [4:0] ordered_flags;
  logic ordered_next_active_q, ordered_more_q;
  assign ordered_feedback = state == WAIT_RESULT && ordered_more_q;
  assign ordered_continue = ordered_feedback && ordered_valid;
  assign ordered_launch   = Sum ? sum_add : ordered_sum_q && (state == LAUNCH || ordered_continue);
  // The adder's operand choices, ordered_feedback and ordered_feedback &&
  // active_q, registered a cycle ahead. WAIT_RESULT follows the LAUNCH of a
  // computed element and lasts until a result that does not continue the sum;
  // continuation clears on reset or accept and loads only in WAIT_RESULT.
  logic ordered_more_d, feedback_d, feedback_q, feedback_active_q;
  assign ordered_more_d = ordered_sum_q && aw == dw && !following_done && !group_end;
  always_comb begin
    if (state == LAUNCH) feedback_d = !(merge_op || slide_op) && ordered_more_q;
    else if (state == WAIT_RESULT)
      feedback_d = !(lane_valid && !ordered_continue) && ordered_more_d;
    else feedback_d = 1'b0;
  end
  always_ff @(posedge i_clk) begin
    feedback_q <= !i_rst && feedback_d;
    feedback_active_q <= !i_rst && feedback_d &&
        (ordered_continue ? ordered_next_active_q : active_q);
  end
  if (Sum) begin : g_sum
    // The unit opens as the first beat's operands are captured and reserves the
    // sum's one write. The last beat finishes the producer; when context
    // permission allows overlap (FP32/FP64/widening sums; FP16 sums remain
    // exclusive among FP contexts), the executor can accept its next
    // instruction while the unit adds.
    assign sum_issue_q = state == STREAM && sum_q;
    assign sum_step = sum_issue_q && sum_ready;
    // Share the direct transitions with the state machine. Check operand
    // readiness once for all three ways of starting a sum.
    assign sum_open = (extract_q || snap_direct || capture_direct) && sum_new_q && operands_ready;
    // The result takes the serial write registers and the flag port in a clock
    // that neither a returned beat nor a broadcast uses. The write follows.
    assign sum_take = sum_done && !stream_result && !cmp_emit_write && !mm_emit_write &&
        !bc_port_q && !broadcast_pending_q;
    always_ff @(posedge i_clk) begin
      if (i_rst) sum_new_q <= 1'b0;
      else if (accept_instruction) sum_new_q <= incoming_sum;
      else if (sum_open) sum_new_q <= 1'b0;
      if (accept_instruction) sum_q <= incoming_sum;
      if (sum_take) serial_context <= sum_owner;
      else if (state == FORMAT || dot_pair_q) serial_context <= context_q;
    end
    vec_fp_sum #(
        .LANES(LANES)
    ) u_sum (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_open(sum_open),
        .i_aw(aw),
        .i_dw(dw),
        .i_rm(rm_q),
        .i_owner(context_q),
        .i_vd(vd),
        .o_free(sum_free),
        .i_beat(sum_issue_q),
        .i_last(sum_open ? (f6 == 6'h01 || f6 == 6'h31) : following_done),
        // At open, pass the last lane index in the low log2(LANES) bits.
        // A masked position there must be distinguishable from the tail.
        .i_active(sum_issue_q ? stream_active_q : LANES'(limit_q - 16'd1)),
        .i_data(stream_a_q),
        .i_seed(stream_b_q[0]),
        .o_ready(sum_ready),
        .o_done(sum_done),
        .i_take(sum_take),
        .o_owner(sum_owner),
        .o_vd(sum_vd),
        .o_double(sum_double),
        .o_result(sum_result),
        .o_flags(sum_flags),
        .o_add(sum_add),
        .o_add_aw(sum_aw),
        .o_add_dw(sum_dw),
        .o_add_rm(sum_rm),
        .o_add_a(sum_a),
        .o_add_b(sum_b),
        .i_add_valid(ordered_valid),
        .i_add_result(ordered_result),
        .i_add_flags(ordered_flags)
    );
  end else begin : g_no_sum
    assign sum_q = 1'b0;
    assign sum_new_q = 1'b0;
    assign sum_issue_q = 1'b0;
    assign sum_step = 1'b0;
    assign sum_open = 1'b0;
    assign sum_free = 1'b1;
    assign sum_ready = 1'b0;
    assign sum_done = 1'b0;
    assign sum_take = 1'b0;
    assign sum_owner = 1'b0;
    assign sum_vd = '0;
    assign sum_double = 1'b0;
    assign sum_result = '0;
    assign sum_flags = '0;
    assign sum_add = 1'b0;
    assign sum_aw = '0;
    assign sum_dw = '0;
    assign sum_rm = '0;
    assign sum_a = '0;
    assign sum_b = '0;
    assign serial_context = context_q;
  end
  // Keep the unordered FP64 tree fixed. Every node, even a copy
  // or a hole, still takes five clocks. The ordered recurrence
  // uses the fourth clock directly.
  logic add_valid;
  logic [63:0] add_result;
  logic [4:0] add_flags;
  if (Sum) begin : g_tree_delay
    logic align_q, valid_q;
    logic [63:0] result_q;
    logic [ 4:0] flags_q;
    always_ff @(posedge i_clk) begin
      if (i_rst) align_q <= 1'b0;
      else if (sum_open) align_q <= dw == 3 && (f6 == 6'h01 || f6 == 6'h31);
      valid_q  <= !i_rst && add_valid;
      result_q <= add_result;
      flags_q  <= add_flags;
    end
    assign ordered_valid  = align_q ? valid_q : add_valid;
    assign ordered_result = align_q ? result_q : add_result;
    assign ordered_flags  = align_q ? flags_q : add_flags;
  end else begin : g_no_tree_delay
    assign ordered_valid  = add_valid;
    assign ordered_result = add_result;
    assign ordered_flags  = add_flags;
  end

  vec_ordered_sum u_ordered_sum (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(ordered_launch),
      .i_aw(Sum ? sum_aw : aw),
      .i_dw(Sum ? sum_dw : dw),
      .i_rm(Sum ? sum_rm : lane_rm_q),
      .i_a(Sum ? sum_a : feedback_q ? ordered_next_a_q : a_q),
      .i_acc(Sum ? sum_b : feedback_active_q ? ordered_result : acc_q),
      .o_valid(add_valid),
      .o_result(add_result),
      .o_flags(add_flags)
  );
  always_ff @(posedge i_clk) begin
    if (i_rst || accept_instruction) ordered_more_q <= 1'b0;
    else if (state == WAIT_RESULT) ordered_more_q <= ordered_more_d;
    if (state == WAIT_RESULT) begin
      ordered_next_a_q <= read_element(regs_q[0], ByteBits'(following_idx << aw), aw);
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
    if (riscv_pkg::VectorZvfbfmin && bf_d) begin
      // Direct FMADD.S with old vd as C. Both sign controls stay clear.
      lane_signed = 1'b0;
      if (!bf_mac_d) begin
        lane_kind = 7;
        lane_op   = 4'(vs1[4]);
      end
    end else if (conversion_d) begin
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
    end else if (mask_dest_d) begin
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
  assign op_uses_4lanes_d = (LANES == 4) && (lane_kind == 3'd0 || lane_kind == 3'd1);
  // Pipelined LANES-lane vfredmin.vs / vfredmax.vs token-pool reducer.
  // Seeds acc[0] with vs1[0] at SNAP (zero synthetic identities), streams up
  // to LANES active elements/cycle across all vec_fp_misc_multi lanes, and
  // collapses the bounded pool (at most LANES+1 stored partials) to one write.
  if (RedMinMax && LANES == 4) begin : g_redminmax4
    localparam int unsigned MmPoolCap = 2 * LANES + 1;
    localparam int unsigned MmTotalBits = $clog2(MmPoolCap + 1);
    localparam int unsigned MmMaxFlt = (1 << MmFltBits) - 1 - LANES;
    logic [MmPoolCap*64-1:0] mm_pool;
    logic [MmTotalBits-1:0] mm_total, mm_pairs, pool_idx;
    logic [MmCntBits-1:0] append_idx, pair_idx;
    logic mm_base_v;
    logic [63:0] mm_base_val;
    logic [MmFltBits-1:0] mm_l_cnt, mm_r_cnt;

    assign mm_open = snap_q && redminmax_q && !idx_done_q;
    assign mm_can_launch = (&lane_ready_q) && (mm_flt_q <= MmFltBits'(MmMaxFlt));
    assign mm_step = issue_q && redminmax_q && !stall_beat &&
        (!(|stream_active_q) || mm_can_launch);
    // Pack the candidate stream independently of lane readiness. Only a
    // granted launch consumes the pool, including its unpaired element.
    assign mm_has_stream = issue_q && redminmax_q && !stall_beat;
    assign mm_s_act = mm_has_stream ? stream_active_q : '0;
    assign mm_r_v = mm_active_q ? lane_returns : '0;
    assign mm_emit_write = mm_active_q && mm_prod_done_q &&
        mm_flt_q == '0 && mm_cnt_q == MmCntBits'(1);

    always_comb begin
      mm_ret_flags = 5'd0;
      mm_r_cnt = '0;
      for (int l = 0; l < LANES; l++) begin
        if (mm_r_v[l]) begin
          mm_ret_flags |= lane_exceptions[l];
          mm_r_cnt += MmFltBits'(1);
        end
      end
      mm_pool = '0;
      for (int i = 0; i < MmMaxPool; i++) begin
        mm_pool[i*64+:64] = mm_acc_q[i];
      end
      pool_idx = MmTotalBits'(mm_cnt_q);
      for (int l = 0; l < LANES; l++) begin
        if (mm_s_act[l]) begin
          for (int p = 0; p < MmPoolCap; p++) begin
            if (pool_idx == MmTotalBits'(p)) mm_pool[p*64+:64] = stream_a_q[l];
          end
          pool_idx = pool_idx + MmTotalBits'(1);
        end
      end
      mm_total = pool_idx;
      mm_pairs = mm_total >> 1;
      mm_l_launch = '0;
      mm_l_a = '0;
      mm_l_b = '0;
      mm_l_cnt = '0;
      if (mm_active_q && mm_can_launch) begin
        for (int l = 0; l < LANES; l++) begin
          if (MmTotalBits'(l) < mm_pairs) begin
            mm_l_launch[l] = 1'b1;
            mm_l_a[l] = mm_pool[2*l*64+:64];
            mm_l_b[l] = mm_pool[(2*l+1)*64+:64];
            mm_l_cnt += MmFltBits'(1);
          end
        end
      end
      // One element survives if the partial count and stream have
      // opposite parity. Compute this before selecting return slots.
      mm_base_v   = mm_active_q && (mm_cnt_q[0] ^ (mm_has_stream && (^stream_active_q)));
      mm_base_val = 64'd0;
      // An odd pool keeps its last item. Appended elements follow
      // every saved partial, in ascending lane order.
      for (int p = 0; p < MmMaxPool; p += 2) begin
        if (mm_cnt_q == MmCntBits'(p + 1)) mm_base_val = mm_acc_q[p];
      end
      for (int l = 0; l < LANES; l++) begin
        if (mm_s_act[l]) mm_base_val = stream_a_q[l];
      end
      if (!mm_total[0] || mm_total > MmTotalBits'(MmPoolCap)) mm_base_val = 64'd0;
    end

    assign mm_flt_next = mm_flt_q + mm_l_cnt - mm_r_cnt;

    always_comb begin
      mm_acc_next = mm_acc_q;
      if (mm_can_launch && mm_base_v) mm_acc_next[0] = mm_base_val;
      // Returns follow that survivor on a launch. Without a grant
      // they append to the saved partials, in the same order.
      pair_idx   = MmCntBits'(mm_base_v);
      append_idx = mm_cnt_q;
      for (int l = 0; l < LANES; l++) begin
        if (mm_r_v[l]) begin
          for (int p = 0; p < MmMaxPool; p++) begin
            if (mm_can_launch ? pair_idx == MmCntBits'(p) : append_idx == MmCntBits'(p))
              mm_acc_next[p] = lane_results[l];
          end
          pair_idx   = pair_idx + MmCntBits'(1);
          append_idx = append_idx + MmCntBits'(1);
        end
      end
      mm_cnt_next = (mm_can_launch ? MmCntBits'(mm_base_v) : mm_cnt_q) + MmCntBits'(mm_r_cnt);
    end

    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        redminmax_q <= 1'b0;
        mm_active_q <= 1'b0;
        mm_prod_done_q <= 1'b0;
        mm_cnt_q <= '0;
        mm_flt_q <= '0;
        mm_pmu_q <= 1'b0;
      end else begin
        mm_pmu_q <= issue_q && redminmax_q && mm_step && (|stream_active_q);
        if (accept_instruction) begin
          redminmax_q <= incoming_redminmax;
          mm_active_q <= 1'b0;
          mm_prod_done_q <= 1'b0;
          mm_cnt_q <= '0;
          mm_flt_q <= '0;
        end else if (mm_open) begin
          mm_active_q <= 1'b1;
          mm_prod_done_q <= 1'b0;
          mm_cnt_q <= MmCntBits'(1);
          mm_flt_q <= '0;
        end else if (mm_emit_write) begin
          redminmax_q <= 1'b0;
          mm_active_q <= 1'b0;
          mm_prod_done_q <= 1'b0;
          mm_cnt_q <= '0;
          mm_flt_q <= '0;
        end else begin
          if (state == ADDRESS && idx_done_q && redminmax_q) redminmax_q <= 1'b0;
          if (mm_active_q) begin
            if (final_stream && redminmax_q) mm_prod_done_q <= 1'b1;
            mm_cnt_q <= mm_cnt_next;
            mm_flt_q <= mm_flt_next;
          end
        end
      end
    end

    always_ff @(posedge i_clk) begin
      if (mm_open) begin
        mm_acc_q[0] <= cut(64'(i_rdata[1]), dw);
        mm_flags_q  <= 5'd0;
      end else if (mm_active_q) begin
        mm_acc_q   <= mm_acc_next;
        mm_flags_q <= mm_flags_q | mm_ret_flags;
      end
    end
  end else if (RedMinMax) begin : g_redminmax
    logic mm_s_two, mm_s_one, mm_push_s, mm_keep, mm_base_v;
    logic [1:0] mm_pop, mm_rem;
    logic [63:0] mm_s_only, mm_keep_val, mm_base_val;

    assign mm_open = snap_q && redminmax_q && !idx_done_q;
    assign mm_can_launch = (&lane_ready_q) && (mm_flt_q <= 4'd13);
    assign mm_step = issue_q && redminmax_q && !stall_beat &&
        (!(|stream_active_q) || mm_can_launch);
    assign mm_has_stream = issue_q && redminmax_q && !stall_beat && mm_can_launch;
    assign mm_s_act = mm_has_stream ? stream_active_q : 2'b00;
    assign mm_s_two = mm_s_act == 2'b11;
    assign mm_s_one = mm_s_act[0] ^ mm_s_act[1];
    assign mm_s_only = mm_s_act[0] ? stream_a_q[0] : stream_a_q[1];
    assign mm_r_v = mm_active_q ? lane_returns : 2'b00;
    assign mm_ret_flags = (mm_r_v[0] ? lane_exceptions[0] : 5'd0) |
        (mm_r_v[1] ? lane_exceptions[1] : 5'd0);
    assign mm_emit_write = mm_active_q && mm_prod_done_q && mm_flt_q == 4'd0 && mm_cnt_q == 2'd1;

    always_comb begin
      mm_l_launch = 2'b00;
      mm_l_a = '0;
      mm_l_b = '0;
      mm_pop = 2'd0;
      mm_push_s = 1'b0;
      if (mm_active_q && mm_can_launch) begin
        if (mm_s_two) begin
          if (mm_cnt_q >= 2'd2) begin
            mm_l_launch = 2'b11;
            mm_l_a[0] = stream_a_q[0];
            mm_l_b[0] = mm_acc_q[0];
            mm_l_a[1] = stream_a_q[1];
            mm_l_b[1] = mm_acc_q[1];
            mm_pop = 2'd2;
          end else begin
            mm_l_launch = 2'b01;
            mm_l_a[0] = stream_a_q[0];
            mm_l_b[0] = stream_a_q[1];
            mm_pop = 2'd0;
          end
        end else if (mm_s_one) begin
          if (mm_cnt_q == 2'd3) begin
            mm_l_launch = 2'b11;
            mm_l_a[0] = mm_s_only;
            mm_l_b[0] = mm_acc_q[0];
            mm_l_a[1] = mm_acc_q[1];
            mm_l_b[1] = mm_acc_q[2];
            mm_pop = 2'd3;
          end else if (mm_cnt_q >= 2'd1) begin
            mm_l_launch = 2'b01;
            mm_l_a[0] = mm_s_only;
            mm_l_b[0] = mm_acc_q[0];
            mm_pop = 2'd1;
          end else begin
            mm_push_s = 1'b1;
          end
        end else if (mm_cnt_q >= 2'd2) begin
          mm_l_launch = 2'b01;
          mm_l_a[0] = mm_acc_q[0];
          mm_l_b[0] = mm_acc_q[1];
          mm_pop = 2'd2;
        end
      end
    end

    assign mm_rem = mm_cnt_q - mm_pop;
    assign mm_keep = mm_rem != 2'd0;
    assign mm_keep_val = mm_pop == 2'd0 ? mm_acc_q[0] : mm_pop == 2'd1 ? mm_acc_q[1] : mm_acc_q[2];
    assign mm_base_v = mm_keep || mm_push_s;
    assign mm_base_val = mm_push_s ? mm_s_only : mm_keep_val;
    assign mm_flt_next = mm_flt_q + 4'(mm_l_launch[0]) + 4'(mm_l_launch[1]) -
        4'(mm_r_v[0]) - 4'(mm_r_v[1]);

    always_comb begin
      mm_acc_next = mm_acc_q;
      mm_cnt_next = 2'(mm_base_v) + 2'(mm_r_v[0]) + 2'(mm_r_v[1]);
      if (mm_base_v) mm_acc_next[0] = mm_base_val;
      else if (mm_r_v[0]) mm_acc_next[0] = lane_results[0];
      else if (mm_r_v[1]) mm_acc_next[0] = lane_results[1];
      case ({
        mm_base_v, mm_r_v[0], mm_r_v[1]
      })
        3'b110, 3'b111: mm_acc_next[1] = lane_results[0];
        3'b101, 3'b011: mm_acc_next[1] = lane_results[1];
        default: ;
      endcase
      if (mm_base_v && mm_r_v[0] && mm_r_v[1]) mm_acc_next[2] = lane_results[1];
    end

    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        redminmax_q <= 1'b0;
        mm_active_q <= 1'b0;
        mm_prod_done_q <= 1'b0;
        mm_cnt_q <= 2'd0;
        mm_flt_q <= 4'd0;
        mm_pmu_q <= 1'b0;
      end else begin
        mm_pmu_q <= issue_q && redminmax_q && mm_step && (|stream_active_q);
        if (accept_instruction) begin
          redminmax_q <= incoming_redminmax;
          mm_active_q <= 1'b0;
          mm_prod_done_q <= 1'b0;
          mm_cnt_q <= 2'd0;
          mm_flt_q <= 4'd0;
        end else if (mm_open) begin
          mm_active_q <= 1'b1;
          mm_prod_done_q <= 1'b0;
          mm_cnt_q <= 2'd1;
          mm_flt_q <= 4'd0;
        end else if (mm_emit_write) begin
          redminmax_q <= 1'b0;
          mm_active_q <= 1'b0;
          mm_prod_done_q <= 1'b0;
          mm_cnt_q <= 2'd0;
          mm_flt_q <= 4'd0;
        end else begin
          if (state == ADDRESS && idx_done_q && redminmax_q) redminmax_q <= 1'b0;
          if (mm_active_q) begin
            if (final_stream && redminmax_q) mm_prod_done_q <= 1'b1;
            mm_cnt_q <= mm_cnt_next;
            mm_flt_q <= mm_flt_next;
          end
        end
      end
    end

    always_ff @(posedge i_clk) begin
      if (mm_open) begin
        mm_acc_q[0] <= cut(64'(i_rdata[1]), dw);
        mm_flags_q  <= 5'd0;
      end else if (mm_active_q) begin
        mm_acc_q   <= mm_acc_next;
        mm_flags_q <= mm_flags_q | mm_ret_flags;
      end
    end
  end else begin : g_no_redminmax
    assign redminmax_q = 1'b0;
    assign mm_active_q = 1'b0;
    assign mm_prod_done_q = 1'b0;
    assign mm_pmu_q = 1'b0;
    assign mm_cnt_q = '0;
    assign mm_cnt_next = '0;
    assign mm_flt_q = '0;
    assign mm_flt_next = '0;
    assign mm_acc_q = '0;
    assign mm_acc_next = '0;
    assign mm_flags_q = 5'd0;
    assign mm_ret_flags = 5'd0;
    assign mm_open = 1'b0;
    assign mm_can_launch = 1'b0;
    assign mm_step = 1'b0;
    assign mm_has_stream = 1'b0;
    assign mm_s_act = '0;
    assign mm_l_launch = '0;
    assign mm_r_v = '0;
    assign mm_l_a = '0;
    assign mm_l_b = '0;
    assign mm_emit_write = 1'b0;
  end

  // Serial results come from lane 0, or from the dedicated adder for FP sums.
  assign lane_valid = ordered_sum_q ? ordered_valid : lane_returns[0];
  assign lane_result = ordered_sum_q ? ordered_result : lane_results[0];
  assign lane_flags = ordered_sum_q ? ordered_flags : lane_exceptions[0];
  assign serial_start = state == LAUNCH && !ordered_sum_q && !merge_op && !slide_op;
  assign lane_launch[0] = redminmax_q ? mm_l_launch[0] :
      stream_q ? stream_launch && stream_active_q[0] : serial_start;
  logic [LANES-1:0] pmu_normalize;
  // Addressing and return tags use architectural widths. Expand only
  // the lane inputs, retaining signaling payloads through FMA classify.
  logic [1:0] lane_aw, lane_bw;
  logic [LANES-1:0][63:0] stream_a, stream_b;
  assign lane_aw = riscv_pkg::Bf16Mac && expand_q ? 2'd2 : aw;
  assign lane_bw = riscv_pkg::Bf16Mac && expand_q ? 2'd2 : bw;
  for (genvar l = 0; l < LANES; l++) begin : g_expand
    assign stream_a[l] = riscv_pkg::Bf16Mac && expand_q ?
        {32'd0, stream_a_q[l][15:0], 16'd0} : stream_a_q[l];
    assign stream_b[l] = riscv_pkg::Bf16Mac && expand_q ?
        {32'd0, stream_b_q[l][15:0], 16'd0} : stream_b_q[l];
  end
  vec_fp_lane #(
      .EXECUTOR_ONLY(1'b1)
  ) u_lane (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(lane_launch[0]),
      .i_kind(lane_kind_q),
      .i_op(lane_op_q),
      .i_aw(lane_aw),
      .i_bw(lane_bw),
      .i_dw(dw),
      .i_rm(lane_rm_q),
      .i_signed(lane_signed_q),
      .i_neg_prod(lane_neg_prod_q),
      .i_neg_add(lane_neg_add_q),
      .i_a(redminmax_q ? mm_l_a[0] : stream_q ? stream_a[0] : lane_a),
      .i_b(redminmax_q ? mm_l_b[0] : stream_q ? stream_b[0] : lane_b),
      .i_c(stream_q ? stream_c_q[0] : lane_c),
      .o_pmu_normalize(pmu_normalize[0]),
      .o_ready(real_ready[0]),
      .o_ready_next(real_ready_next[0]),
      .o_latency(lane_latency),
      .o_valid(lane_returns[0]),
      .o_result(lane_results[0]),
      .o_flags(lane_exceptions[0])
  );
  for (genvar l = 1; l < (LANES > 2 ? 2 : LANES); l++) begin : g_lane
    assign lane_launch[l] = (RedMinMax && redminmax_q) ? mm_l_launch[l] :
        stream_launch && stream_active_q[l];
    vec_fp_lane #(
        .EXECUTOR_ONLY(1'b1)
    ) u_lane (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_valid(lane_launch[l]),
        .i_kind(lane_kind_q),
        .i_op(lane_op_q),
        .i_aw(lane_aw),
        .i_bw(lane_bw),
        .i_dw(dw),
        .i_rm(lane_rm_q),
        .i_signed(lane_signed_q),
        .i_neg_prod(lane_neg_prod_q),
        .i_neg_add(lane_neg_add_q),
        .i_a((RedMinMax && redminmax_q) ? mm_l_a[l] : stream_a[l]),
        .i_b((RedMinMax && redminmax_q) ? mm_l_b[l] : stream_b[l]),
        .i_c(stream_c_q[l]),
        .o_pmu_normalize(pmu_normalize[l]),
        .o_ready(real_ready[l]),
        .o_ready_next(real_ready_next[l]),
        .o_latency(),
        .o_valid(lane_returns[l]),
        .o_result(lane_results[l]),
        .o_flags(lane_exceptions[l])
    );
  end
  for (genvar l = 2; l < LANES; l++) begin : g_lite_lane
    assign lane_launch[l] = (RedMinMax && redminmax_q) ? mm_l_launch[l] :
        stream_launch && stream_active_q[l];
    assign pmu_normalize[l] = 1'b0;
    vec_fp_fma_lite_lane #(
        .EXECUTOR_ONLY(1'b1)
    ) u_lane (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_valid(lane_launch[l]),
        .i_kind(lane_kind_q),
        .i_op(lane_op_q),
        .i_aw(lane_aw),
        .i_bw(lane_bw),
        .i_dw(dw),
        .i_rm(lane_rm_q),
        .i_neg_prod(lane_neg_prod_q),
        .i_neg_add(lane_neg_add_q),
        .i_a((RedMinMax && redminmax_q) ? mm_l_a[l] : stream_a[l]),
        .i_b((RedMinMax && redminmax_q) ? mm_l_b[l] : stream_b[l]),
        .i_c(stream_c_q[l]),
        .o_ready(real_ready[l]),
        .o_ready_next(real_ready_next[l]),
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
      if (joined_returns[l] && head_active_q[l]) beat_flags |= joined_exceptions[l];
      case (head_dw_q)
        0: begin
          packed_result |= PackedBits'(joined_results[l][7:0]) << (8 * l);
          if (head_active_q[l]) packed_enable |= PackedBytes'(8'h01) << l;
        end
        1: begin
          packed_result |= PackedBits'(joined_results[l][15:0]) << (16 * l);
          if (head_active_q[l]) packed_enable |= PackedBytes'(8'h03) << (2 * l);
        end
        2: begin
          packed_result |= PackedBits'(joined_results[l][31:0]) << (32 * l);
          if (head_active_q[l]) packed_enable |= PackedBytes'(8'h0f) << (4 * l);
        end
        default: begin
          packed_result |= PackedBits'(joined_results[l]) << (64 * l);
          if (head_active_q[l]) packed_enable |= PackedBytes'(8'hff) << (8 * l);
        end
      endcase
    end
  end

  assign o_idle = idle_port_q && !context_busy && !o_flags_valid;
  // For a sharing instruction this is a request. i_wr_grant makes it a write.
  assign o_we   = dot_pair_q ? pair_q_valid : (stream_we_q || broadcast_grant || serial_we_q);

  // PRE and READ present o_raddr. A sharing instruction repeats either state
  // until the engine grants the clock. Both states leave o_raddr unchanged,
  // and PRE reloads only values derived from the accepted descriptor.
  if (Pair) begin : g_dot_pair
    logic rd_state;
    assign rd_state   = state == PRE || state == READ;
    assign dot_pair_d = accept_instruction ? i_pair : dot_pair_q;
    assign pair_wait  = dot_pair_q && rd_state && !i_rd_grant;
    assign pair_take  = dot_pair_q && rd_state && i_rd_grant;
    // Only a fresh PRE, a stalled read or a register boundary can
    // request the ports. A scalar insert leaves PRE even without a
    // grant. Forwarded operands affect EXTRACT and STREAM, never this
    // request. stream_raddr_step already excludes the final beat.
    wire hold_read = pair_wait && (state == READ || !scalar_move_d);
    wire start_read = (state == ADDRESS && !idx_done_q) ||
        (stream_raddr_step && !roll_cross && !bf_roll_installed_q);
    assign o_rd_req_next = accept_instruction ? (i_pair && !prefetch_ready) :
        (hold_read || (dot_pair_q && start_read));
    assign o_rd_done = !dot_pair_q || pair_rd_done_q;
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        dot_pair_q <= 1'b0;
        pair_rd_done_q <= 1'b0;
        pair_word_q <= '0;
      end else begin
        dot_pair_q <= dot_pair_d;
        if (accept_instruction) begin
          pair_rd_done_q <= 1'b0;
          pair_word_q <= '0;
        end else if (pair_take) begin
          pair_rd_done_q <= pair_word_q == ((VLEN == 512 && vl_q == 32) ? 2'd1 : 2'd3);
          pair_word_q <= pair_word_q + 2'd1;
        end
      end
      if (accept_instruction) pair_waddr_q <= i_insn[11:7];
      else if (pair_q_pop) pair_waddr_q <= pair_waddr_q + 5'd1;
    end
    logic pair_beat_wide;
    if (LANES == 4) begin : g_pair_wide
      assign pair_beat_wide = |head_active_q[3:2];
    end else begin : g_pair_narrow
      assign pair_beat_wide = 1'b0;
    end
    vec_fp_pair_queue #(
        .VLEN (VLEN),
        .LANES(LANES)
    ) u_pair_queue (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_clear(accept_instruction && i_pair),
        .i_beat(dot_pair_q && stream_result),
        .i_beat_reg(head_byte_q[ByteBits+:2]),
        .i_beat_bank(head_byte_q[ByteBits-1:3]),
        .i_beat_data(packed_result[32*LANES-1:0]),
        .i_grant(pair_grant),
        .o_valid(pair_q_valid),
        .o_data(pair_q_data),
        .o_pop(pair_q_pop),
        .i_beat_wide(pair_beat_wide)
    );
  end else begin : g_no_dot_pair
    assign dot_pair_q = 1'b0;
    assign dot_pair_d = 1'b0;
    assign pair_wait = 1'b0;
    assign pair_take = 1'b0;
    assign pair_rd_done_q = 1'b0;
    assign pair_word_q = '0;
    assign pair_waddr_q = '0;
    assign pair_q_valid = 1'b0;
    assign pair_q_data = '0;
    assign pair_q_pop = 1'b0;
    assign o_rd_req_next = 1'b0;
    assign o_rd_done = 1'b1;
    logic unused;
    assign unused = &{1'b0, i_pair, i_rd_grant, i_wr_grant, dot_pair_d, pair_take, pair_rd_done_q,
                      pair_word_q};
  end

  // Pick the next phase assuming a pending operand is unavailable.
  // A same-cycle forwarded result can only redirect an address or
  // extraction phase to STREAM. Resolve that choice after the other
  // transitions, keeping lane returns out of the phase decoder.
  state_e local_next;
  logic stream_if_ready, capture_nonstream;
  always_comb begin
    local_next = state;
    stream_if_ready = 1'b0;
    case (state)
      IDLE: ;
      PRE: begin
        // Keep pre_q, pre2_q and snap_q aligned with both vfmv.s.f exits from PRE.
        if (scalar_move_d) local_next = do_insert ? FORMAT : ADDRESS;
        else if (!pair_wait) local_next = VRF_REG_DATA ? PRE2 : SNAP;
      end
      PRE2: local_next = SNAP;
      SNAP: begin
        stream_if_ready = snap_direct;
        if (broadcast_q) local_next = BCAST_FORMAT;
        else if (first_snapshot_q && (!mask_skip || snap_group_active[0])) local_next = EXTRACT;
        else local_next = ADDRESS;
      end
      ADDRESS: begin
        if (idx_done_q) begin
          local_next = IDLE;
        end else local_next = READ;
      end
      READ: if (!pair_wait) local_next = VRF_REG_DATA ? READ2 : CAPTURE;
      READ2: local_next = CAPTURE;
      CAPTURE: begin
        stream_if_ready = stream_q;
        local_next = EXTRACT;
      end
      EXTRACT: begin
        if (!stream_q) local_next = OPERANDS;
        else stream_if_ready = 1'b1;
      end
      OPERANDS: local_next = stream_q ? STREAM : LAUNCH;
      LAUNCH: local_next = (merge_op || slide_op) ? FORMAT : WAIT_RESULT;
      WAIT_RESULT:
      if (lane_valid && !ordered_continue) begin
        if (reduction_more) local_next = group_end ? ADDRESS : EXTRACT;
        else local_next = FORMAT;
      end
      FORMAT: local_next = WRITE;
      WRITE: local_next = (reduce_op || scalar_move) ? IDLE : ADVANCE;
      ADVANCE: local_next = ADDRESS;
      STREAM:
      if (stream_step) begin
        if (eff_final_stream) local_next = IDLE;
        else if (roll_cross) local_next = STREAM;
        else if (eff_group_end && !bf_roll_installed_q)
          local_next = stream_raddr_step ? READ : ADDRESS;
        else begin
          stream_if_ready = 1'b1;
          local_next = EXTRACT;
        end
      end
      BCAST_FORMAT: begin
        if (producer_finish) local_next = IDLE;
      end
      default: local_next = IDLE;
    endcase
    // Decode the current instruction's capture before applying a new
    // admission. A forwarded operand can replace EXTRACT with STREAM.
    capture_nonstream = stream_q && ((local_next == SNAP && first_snapshot_q) ||
        local_next == CAPTURE ||
        (local_next == EXTRACT && !(stream_if_ready && operands_ready)));
    // A new instruction starts in PRE or EXTRACT. Only a prefetched
    // stream needs the lanes enabled on the first cycle.
    if (accept_instruction) begin
      stream_if_ready = 1'b0;
      local_next = prefetch_ready ? EXTRACT : PRE;
      capture_nonstream = incoming_stream && prefetch_ready;
    end
  end

  wire enter_direct = stream_if_ready && operands_ready;
  wire next_in_stream = local_next == STREAM || enter_direct;
  wire next_extract = local_next == EXTRACT && !enter_direct;
  assign state_d = enter_direct ? STREAM : local_next;

  always_ff @(posedge i_clk) state <= i_rst ? IDLE : state_d;

  // The next-state function also feeds separate observation flops, so the
  // observer puts no load on the state bits that the issue path reads.
  (* equivalent_register_removal = "no", keep = "true" *) logic
      pmu_refill_q, pmu_launch_q, pmu_insert_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      pmu_refill_q <= 1'b0;
      pmu_launch_q <= 1'b0;
      pmu_insert_q <= 1'b0;
    end else begin
      pmu_refill_q <= !enter_direct && (local_next == ADDRESS || local_next == READ ||
          local_next == READ2 || local_next == CAPTURE || local_next == EXTRACT);
      pmu_launch_q <= local_next == LAUNCH;
      pmu_insert_q <= !accept_instruction && reserve_serial && scalar_move;
    end
  end

  // Stream returns already carry the matching active mask. The ordered
  // feedback launch consumes the NEXT element, including across mask holes.
  // Count a broadcast at each write grant and a pipelined min/max
  // reduction once per active stream beat. Count a scalar insert at
  // WRITE because it no longer visits LAUNCH.
  assign o_pmu_fp = (stream_result && (|head_active_q)) ||
      (pmu_launch_q && active_q) || (ordered_continue && ordered_next_active_q) ||
      pmu_insert_q || broadcast_grant || (Sum && ordered_launch) || mm_pmu_q;
  assign o_pmu_refill = (pmu_refill_q && stream_q) || (|pmu_normalize);

  // FORMAT accepts no instruction, so WRITE follows on the next edge with the
  // same write_q. This register equals the strobe decoded from both, or the
  // strobe of a sum's result.
  always_ff @(posedge i_clk) serial_we_q <= !i_rst && (reserve_serial || sum_take);

  if (Rolling) begin : g_phase
    // Keep the two exit predicates separate from the local state fanout.
    // No current readiness, retirement, or allocation decision is delayed.
    (* dont_touch = "true" *) logic idle_q, broadcast_phase_q;
    assign idle_port_q = idle_q;
    assign bc_port_q   = broadcast_phase_q;
    always_ff @(posedge i_clk) begin
      idle_q <= i_rst || local_next == IDLE;
      // Each phase has a short list of predecessors. Rolling always uses
      // registered reads, so SNAP follows PRE2 even after a denied grant.
      broadcast_phase_q <= !i_rst && !accept_instruction &&
          ((state == SNAP && broadcast_q) || (state == BCAST_FORMAT && !producer_finish));
      pre_q <= !i_rst && (accept_instruction ? !prefetch_ready :
          (state == PRE && !scalar_move_d && pair_wait));
      pre2_q <= !i_rst && !accept_instruction && state == PRE && !scalar_move_d && !pair_wait;
      snap_q <= !i_rst && !accept_instruction && state == PRE2;
      extract_q <= !i_rst && next_extract;
      issue_q <= !i_rst && next_in_stream && !sum_q;
    end
  end else begin : g_original
    assign idle_port_q = state == IDLE;
    assign bc_port_q = state == BCAST_FORMAT;
    assign pre_q = state == PRE;
    assign pre2_q = state == PRE2;
    assign snap_q = state == SNAP;
    assign extract_q = state == EXTRACT;
    assign issue_q = state == STREAM && !sum_q;
  end

  assign roll_arith_same = (insn_q[14:12] == 1 || scalar_form_d) &&
      (f6 == 6'h00 || f6 == 6'h02 || f6 == 6'h04 || f6 == 6'h06 ||
       (f6 >= 6'h08 && f6 <= 6'h0a) || f6 == 6'h24 ||
       (scalar_form_d && f6 == 6'h27) || (f6 >= 6'h28 && f6 <= 6'h2f));
  assign roll_arith_wide = (sew_q == 1 || sew_q == 2) &&
      (insn_q[14:12] == 1 || scalar_form_d) &&
      (f6 == 6'h30 || f6 == 6'h32 || f6 == 6'h34 || f6 == 6'h36 ||
       f6 == 6'h38 || f6 >= 6'h3c ||
       (riscv_pkg::VectorZvfbfwma && !Bf16Rolling && sew_q == 1 && bf_mac_d));
  assign roll_cvt = insn_q[14:12] == 1 && f6 == 6'h12 &&
      ((vs1[4:3] == 2'b00 && vs1[2:1] != 2'b10) ||
       ((sew_q == 1 || sew_q == 2) && vs1[4:3] == 2'b01 && vs1 != 5'd13) ||
       (riscv_pkg::VectorZvfbfmin && !Bf16Rolling && sew_q == 1 &&
        (vs1 == 5'd13 || (LANES == 4 && vs1 == 5'd29))));
  assign roll_unary = insn_q[14:12] == 1 && f6 == 6'h13 && vs1 == 5'd16;
  assign roll_shape = insn_q[6:0] == 7'h57 && sew_q != 0 &&
      (roll_arith_same || roll_arith_wide || roll_cvt || roll_unary);
  assign widest_d = aw_d > dw_d ? aw_d : dw_d;
  assign last_element = vl_q != 0 ? vl_q - 16'd1 : 16'd0;
  assign pair_count = op_uses_4lanes_d ? ((vl_q >> 2) + 16'(|vl_q[1:0])) :
      ((vl_q >> 1) + 16'(vl_q[0]));
  always_comb begin
    case (widest_d)
      1: begin
        last_group = last_element >> (ByteBits - 1);
        last_pair  = op_uses_4lanes_d ? RollBits'(VLEN / 64 - 1) : RollBits'(VLEN / 32 - 1);
      end
      2: begin
        last_group = last_element >> (ByteBits - 2);
        last_pair  = op_uses_4lanes_d ? RollBits'(VLEN / 128 - 1) : RollBits'(VLEN / 64 - 1);
      end
      default: begin
        last_group = last_element >> (ByteBits - 3);
        last_pair  = op_uses_4lanes_d ? RollBits'(VLEN / 256 - 1) : RollBits'(VLEN / 128 - 1);
      end
    endcase
  end
  // In an eligible operation each port reads either SEW or twice SEW.
  // Compute both last row offsets directly from the element count.
  // An eight-row group bound is checked separately by roll_eligible.
  // The low three base bits can take an offset up to their complement
  // when the base is in the final eight registers.
  function automatic logic row_fits(input logic [4:0] base, input logic [2:0] offset);
    row_fits = !(&base[4:3]) || (offset <= ~base[2:0]);
  endfunction
  // Adjacent three-bit slices give the SEW and double-width offsets.
  // A 64-bit operation never widens.
  logic [3:0] row_window;
  always_comb begin
    case (sew_q)
      2'd1: row_window = last_element[ByteBits-2+:4];
      2'd2: row_window = last_element[ByteBits-3+:4];
      default: row_window = {last_element[ByteBits-3+:3], 1'b0};
    endcase
  end
  wire [2:0] last_sew = row_window[3:1];
  wire [2:0] last_double = row_window[2:0];
  // A widening operation reads vs2 at destination width only for
  // the .w forms. A vector vs1, when present, always uses SEW.
  // BF16 narrowing consumes twice as many source rows as destination
  // rows. The eight-row limit applies to the wider side.
  wire fits_vd = row_fits(vd, wide_d ? last_double : last_sew);
  wire fits_vs2 = row_fits(vs2, wide_vs2_d ? last_double : last_sew);
  wire fits_vs1 = !use_b_d || row_fits(vs1, last_sew);
  wire fits_narrow_vd = row_fits(vd, {1'b0, last_element[ByteBits:ByteBits-1]});
  wire fits_narrow_vs2 = row_fits(vs2, last_element[ByteBits:ByteBits-2]);
  assign rows_fit = (LANES == 4 && narrowing_d) ?
      (fits_narrow_vd && fits_narrow_vs2) : (fits_vd && fits_vs2 && fits_vs1);
  assign roll_eligible = Rolling && !dot_pair_q && rows_fit && first_snapshot_q &&
      overlap_saved_q && roll_shape &&
      !forwardable_q[context_q] && forward_sources_q == 0 && last_group != 0 && last_group < 8;
  assign roll_more = group_q < last_group_q;
  assign roll_short = last_pair_q == RollBits'(1);
  // One beat per register occurs only for FP64 on four lanes at VLEN 256.
  assign roll_single = (LANES == 4) && (last_pair_q == '0);
  assign due_pair = (last_pair_q == '0) ? '0 : (last_pair_q - 1'b1);
  // The final beat leaves the old snapshot on the penultimate step (or the
  // single beat directly extracts the arriving next word in roll_single). A
  // masked hole consumes a position even though it reserves no write.
  assign roll_due = issue_q && due_position;
  assign roll_swap = roll_due && stream_step && current_match;
  assign roll_miss = roll_due && stream_step && !current_match;
  assign roll_cross = roll_single ? roll_swap :
      (roll_q && swapped_q && roll_more && pair_q == last_pair_q && stream_step);
  assign roll_cancel = roll_due && (roll_short || roll_single) && !stream_step;
  // A stalled beat loses the optional responses already in flight.
  // Rebuild the first missing row through ADDRESS. Its registered read
  // then has the same lead time as the first read of an instruction.
  logic roll_retry_q;
  wire  roll_restart = roll_retry_q && state == ADDRESS;
  always_ff @(posedge i_clk) begin
    if (!Rolling || i_rst || accept_instruction || state == ADDRESS) roll_retry_q <= 1'b0;
    else if (roll_cancel) roll_retry_q <= 1'b1;
  end
  assign roll_d = pre_q ? roll_eligible : roll_restart ||
      roll_q && !roll_cancel && !roll_miss && !final_stream && !accept_instruction;
  assign group_d = pre_q ? '0 : group_q + 3'(roll_cross || roll_restart);
  assign pair_d = pre_q || roll_cross || roll_restart ? '0 :
      pair_q + RollBits'(roll_q && !roll_single && stream_step && !final_stream);
  // Only predecode the position. Qualify the bank enables with the step
  // on the actual capture edge, so a stalled last beat can wait in place.
  // An accept, PRE and a lookahead miss never lead to this position, so the
  // decode leaves them out. The late step joins last.
  assign due_position = roll_q && roll_more && pair_q == due_pair;
  assign due_hold = due_position && (issue_q ? (!roll_short && !roll_single) :
      stream_q && (state == OPERANDS || (extract_q && operands_ready) ||
                   snap_to_stream || capture_to_stream));
  assign due_step = roll_q && roll_more && !following_done &&
      (roll_single ? (roll_swap && group_q + 3'd1 < last_group_q) :
       (swapped_q && pair_q == last_pair_q ? roll_short && group_q + 3'd1 < last_group_q :
        pair_q == last_pair_q - RollBits'(2) &&
        (!group_end || bf_roll_installed_q) && operands_ready));
  assign due_d = stream_step ? due_step : due_hold;

  // For single-beat groups (LANES=4 FP64) lead by 3: request 1 at PRE, 2 at
  // PRE2, 3 at SNAP, and g+4 at each crossing. For two-beat groups request 1
  // at PRE2, 2 at EXTRACT and g+3 at each crossing. A missed step in either
  // short regime discards lookahead because the following word may overtake
  // it. On a refill, request the next row at READ. Single-beat rows also
  // request at READ2 and CAPTURE, two-beat rows at CAPTURE. Longer groups
  // request 1 at SNAP and g+2 at each swap.
  // The address tag is the leading request. Compare its registered
  // position once for all schedules, including a restart midway through.
  wire refill_read = state == READ || state == CAPTURE || (roll_single && state == READ2);
  wire lead_read = roll_single ? pre2_q || snap_q || roll_cross :
      roll_short ? pre2_q || extract_q || roll_cross : snap_q || roll_swap;
  // Resolve the running schedule in parallel with first-row admission.
  (* keep = "true" *) logic advance_read;
  assign advance_read = roll_q && addr_tag_q.word_idx < last_group_q && (refill_read || lead_read);
  assign request_next = (pre_q && roll_eligible && last_pair == '0) || advance_read;
  wire use_b_req = pre_q ? use_b_d : use_b_q;
  // Each group is one register of the wider operand. Narrowing uses a
  // new source each time and advances the destination every other group.
  assign advance_source = narrowing_d || (pre_q ? (aw_d == dw_d) : (aw == dw)) ||
      addr_tag_q.word_idx[0];
  assign advance_source_b = (pre_q ? (bw_d == dw_d) : (bw == dw)) || addr_tag_q.word_idx[0];

  // The requested word can lead the consumer by up to three. Derive the
  // expected key independently from the accepted bases and the *consumer*
  // position. The descriptor, widths and owner stay fixed until the last beat
  // steps.
  logic roll_more_next_q;
  wire roll_cross_arm = (roll_single ? (roll_due && current_match) :
      (roll_q && swapped_q && roll_more && pair_q == last_pair_q)) && roll_more_next_q;
  wire word_update = pre_q || roll_restart || (roll_cross_arm && stream_step);
  logic [2:0] next_word;
  assign next_word = pre_q ? 3'd1 : group_q + 3'd2;
  always_ff @(posedge i_clk) begin
    if (word_update) begin
      expected_word_q <= next_word;
      expected_q[0] <= vs2 + (5'(next_word) >> (widest_d - aw_d));
      expected_q[1] <= vs1 + (5'(next_word) >> (dw_d - bw_d));
      expected_q[2] <= vd + (5'(next_word) >> (widest_d - dw_d));
      use_b_q <= use_b_d;
    end
    // Mirror both registered read stages even on a repeated address.
    rf_rows_q <= selected_addr;
    rf_fp_q <= selected_fp;
    data_rows_q <= rf_rows_q;
    data_fp_q <= rf_fp_q;
  end

  // Compare the actual response on this edge, including route and owner.
  // A previous match gives no credit. Faults affect only this consumer
  // view of an optional response, never production routing or data.
  read_tag_t arriving;
  logic [2:0][4:0] arriving_rows;
  always_comb begin
    arriving = data_tag_q;
    arriving_rows = data_rows_q[2:0];
    if (fault == 1) arriving.valid = 1'b0;
    if (fault == 2) arriving.owner = !data_tag_q.owner;
    if (fault == 3) arriving.word_idx[0] = !data_tag_q.word_idx[0];
    for (int r = 0; r < 3; r++) begin
      if (fault == 4'(4 + r)) arriving_rows[r][0] = !data_rows_q[r][0];
    end
  end
  assign arriving_fp = data_fp_q && fault != 7;
  assign veto = fault == 8;
  wire packet_match = arriving.valid && arriving.owner == context_q && arriving_fp && !veto &&
      arriving_rows[0] == expected_q[0] && (!use_b_q || arriving_rows[1] == expected_q[1]) &&
      arriving_rows[2] == expected_q[2];
  assign current_match = packet_match && arriving.word_idx == expected_word_q;

  // Once a response is lost the physical address may already lead by a
  // word. Suppress even the equal-width increment and rebuild from idx.
  always_ff @(posedge i_clk) begin
    if (!Rolling || i_rst || accept_instruction || state == ADDRESS) force_addr_q <= 1'b0;
    else if (roll_cancel || roll_miss) force_addr_q <= 1'b1;
    if (i_rst || !roll_d || roll_cross) swapped_q <= 1'b0;
    else if (roll_swap) swapped_q <= 1'b1;
  end

  always_ff @(posedge i_clk) begin
    if (!Rolling || i_rst) begin
      overlap_saved_q <= 1'b0;
      roll_q <= 1'b0;
      roll_more_next_q <= 1'b0;
      group_q <= '0;
      pair_q <= '0;
      pairs_left_q <= '0;
      last_group_q <= '0;
      last_pair_q <= '0;
    end else begin
      if (accept_instruction) overlap_saved_q <= incoming_overlap;
      roll_q <= roll_d;
      roll_more_next_q <= ({1'b0, group_d} + 4'd1) < {1'b0, pre_q ? last_group[2:0] : last_group_q};
      group_q <= group_d;
      pair_q <= pair_d;
      if (pre_q) begin
        last_group_q <= last_group[2:0];
        last_pair_q  <= last_pair;
        pairs_left_q <= pair_count[RollBits+3:0];
      end else if ((roll_q || roll_retry_q) && stream_step) pairs_left_q <= pairs_left_q - 1'b1;
    end
  end

  // The registered address is sampled by the VRF, then by vec_engine.
  // Tag held addresses too. The first sample precedes PRE qualification.
  always_ff @(posedge i_clk) begin
    if (!Rolling || i_rst) begin
      addr_tag_q <= '0;
      rf_tag_q   <= '0;
      data_tag_q <= '0;
    end else if (accept_instruction) begin
      addr_tag_q.valid <= incoming_stream && i_vstart == 0 && i_vl != 0 && !prefetch_ready;
      addr_tag_q.owner <= context_id;
      addr_tag_q.word_idx <= '0;
      rf_tag_q.valid <= 1'b0;
      data_tag_q.valid <= 1'b0;
    end else if (roll_restart) begin
      addr_tag_q.valid <= 1'b1;
      addr_tag_q.owner <= context_q;
      addr_tag_q.word_idx <= group_d;
      rf_tag_q.valid <= 1'b0;
      data_tag_q.valid <= 1'b0;
    end else if (!roll_d) begin
      addr_tag_q.valid <= 1'b0;
      rf_tag_q.valid   <= 1'b0;
      data_tag_q.valid <= 1'b0;
    end else begin
      if (request_next) addr_tag_q.word_idx <= addr_tag_q.word_idx + 3'd1;
      rf_tag_q   <= addr_tag_q;
      data_tag_q <= rf_tag_q;
    end
  end

  wire capture = (snap_q && first_snapshot_q) || state == CAPTURE ||
      (state == IDLE && prepare_forward_q) || bf_roll_take;
  if (Rolling) begin : g_snapshot
    for (genvar r = 0; r < 3; r++) begin : g_bank
      assign due_q[r] = slice_due_q[r][0];
      (* keep = "true" *) wire bank_word_update;
      assign bank_word_update = pre_q || roll_restart || (roll_cross_arm && stream_step);
      for (genvar b = 0; b < VLEN / 32; b++) begin : g_slice
        // Resolve the word check alongside the physical route and rows.
        // Each copy drives just one 32-bit snapshot enable.
        (* keep = "true", dont_touch = "true" *) logic due_local_q;
        (* keep = "true", dont_touch = "true" *) logic [2:0] word_local_q;
        (* keep = "true" *) always_ff @(posedge i_clk) begin
          if (i_rst) due_local_q <= 1'b0;
          else due_local_q <= due_d;
          if (bank_word_update) word_local_q <= next_word;
        end
        (* max_fanout = 32 *) wire load;
        assign load = capture || (due_local_q && stream_step && packet_match &&
            arriving.word_idx == word_local_q);
        assign slice_due_q[r][b] = due_local_q;
        assign slice_word_q[r][b] = word_local_q;
        assign slice_load[r][b] = load;
        always_ff @(posedge i_clk) begin
          if (load) regs_q[r][32*b+:32] <= i_rdata[r][32*b+:32];
        end
      end
    end
  end else begin : g_plain_snapshot
    assign due_q = '0;
    assign slice_due_q = '0;
    assign slice_word_q = '0;
    assign slice_load = {3 * (VLEN / 32) {capture}};
    always_ff @(posedge i_clk) if (capture) regs_q <= i_rdata[2:0];
  end

  // Streamed FP compare mask-bit accumulation and single final write trigger.
  // Emitting one cycle after the last returning beat keeps mask_accum_q updates
  // purely registered and strictly disjoint from stream_result.
  assign cmp_emit_write = cmp_q && cmp_prod_done_q && !tag_present_q && !stream_result;
  if (LANES == 4) begin : g_cmp_accum4
    always_ff @(posedge i_clk) begin
      if (state == SNAP && cmp_q) begin
        mask_accum_q <= i_rdata[2];
        mask_wbe_q <= '0;
        cmp_ne_q <= f6 == 6'h1c;
      end else if (stream_result && cmp_q) begin
        for (int k = 0; k < VLEN / 4; k++) begin
          if (head_idx_q[MaskBits-1:2] == (MaskBits - 2)'(k)) begin
            if (head_active_q[0]) mask_accum_q[4*k] <= lane_results[0][0] ^ cmp_ne_q;
            if (head_active_q[1]) mask_accum_q[4*k+1] <= lane_results[1][0] ^ cmp_ne_q;
            if (head_active_q[2]) mask_accum_q[4*k+2] <= lane_results[2][0] ^ cmp_ne_q;
            if (head_active_q[3]) mask_accum_q[4*k+3] <= lane_results[3][0] ^ cmp_ne_q;
          end
        end
        if (|head_active_q) mask_wbe_q[head_idx_q[MaskBits-1:3]] <= 1'b1;
      end
    end
  end else if (LANES == 2) begin : g_cmp_accum2
    always_ff @(posedge i_clk) begin
      if (state == SNAP && cmp_q) begin
        mask_accum_q <= i_rdata[2];
        mask_wbe_q <= '0;
        cmp_ne_q <= f6 == 6'h1c;
      end else if (stream_result && cmp_q) begin
        for (int k = 0; k < VLEN / 2; k++) begin
          if (head_idx_q[MaskBits-1:1] == (MaskBits - 1)'(k)) begin
            if (head_active_q[0]) mask_accum_q[2*k] <= lane_results[0][0] ^ cmp_ne_q;
            if (head_active_q[1]) mask_accum_q[2*k+1] <= lane_results[1][0] ^ cmp_ne_q;
          end
        end
        if (|head_active_q) mask_wbe_q[head_idx_q[MaskBits-1:3]] <= 1'b1;
      end
    end
  end else begin : g_cmp_accum1
    always_ff @(posedge i_clk) begin
      if (state == SNAP && cmp_q) begin
        mask_accum_q <= i_rdata[2];
        mask_wbe_q <= '0;
        cmp_ne_q <= f6 == 6'h1c;
      end else if (stream_result && cmp_q) begin
        if (head_active_q[0]) begin
          mask_accum_q[head_idx_q] <= lane_results[0][0] ^ cmp_ne_q;
          mask_wbe_q[head_idx_q[MaskBits-1:3]] <= 1'b1;
        end
      end
    end
  end

  // Decode occupancy for the next cycle alongside the tag pointers. The
  // return join and launch both see the count after this edge, including a
  // simultaneous return and launch that replaces the only outstanding tag.
  always_comb begin
    case ({
      stream_launch, stream_result
    })
      2'b10:   tag_count_d = tag_count_q + 1'b1;
      2'b01:   tag_count_d = tag_count_q - 1'b1;
      default: tag_count_d = tag_count_q;
    endcase
  end

  // Each accepted beat owns one destination and a mask until its results return.
  // The producer may release its snapshots while older tagged writes remain live.
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      tag_head_q <= '0;
      tag_tail_q <= '0;
      tag_count_q <= '0;
      tag_present_q <= 1'b0;
      tag_room_q <= 1'b1;
      iter_flight_q <= 1'b0;
      iter_done_q <= '0;
      stream_we_q <= 1'b0;
      broadcast_pending_q <= 1'b0;
      return_remaining_q <= '0;
      cmp_q <= 1'b0;
      cmp_reserved_q <= 1'b0;
      cmp_prod_done_q <= 1'b0;
    end else begin
      stream_we_q <= (stream_result && !dot_pair_q && !cmp_q) || cmp_emit_write || mm_emit_write;
      if (broadcast_grant) broadcast_pending_q <= 1'b0;
      if (broadcast_enqueue) broadcast_pending_q <= 1'b1;
      if (stream_launch) return_remaining_q <= lane_latency;
      else if (return_remaining_q != 0) return_remaining_q <= return_remaining_q - 1'b1;
      tag_count_q <= tag_count_d;
      tag_present_q <= tag_count_d != 0;
      tag_room_q <= tag_count_d < 6'(TagDepth);
      if (stream_launch) tag_tail_q <= tag_tail_q + 1'b1;
      // A pop retires just the head, even on a simultaneous launch.
      if (stream_launch && lane_kind_q == 3'd2) iter_flight_q <= 1'b1;
      else if (stream_result && tag_count_q == 6'd1) iter_flight_q <= 1'b0;
      if (stream_result) tag_head_q <= tag_head_next;
      if (iter_flight_q) begin
        for (int l = 0; l < IterLanes; l++) begin
          iter_done_q[l] <= joined_returns[l] && !(stream_result && head_active_q[l]);
        end
      end
      if (accept_instruction) begin
        cmp_q <= incoming_cmp;
        cmp_reserved_q <= 1'b0;
        cmp_prod_done_q <= 1'b0;
      end else if (cmp_emit_write) begin
        cmp_q <= 1'b0;
        cmp_reserved_q <= 1'b0;
        cmp_prod_done_q <= 1'b0;
      end else if (cmp_q) begin
        if (stream_launch) cmp_reserved_q <= 1'b1;
        if (final_stream) begin
          if (cmp_reserved_q || stream_launch) cmp_prod_done_q <= 1'b1;
          else cmp_q <= 1'b0;
        end else if (state == ADDRESS && idx_done_q) begin
          cmp_q <= 1'b0;
        end
      end
    end
    if (iter_flight_q) begin
      for (int l = 0; l < IterLanes; l++) begin
        if (lane_returns[l]) begin
          iter_res_q[l]   <= lane_results[l];
          iter_flags_q[l] <= lane_exceptions[l];
        end
      end
    end
    if (stream_launch) begin
      tags_q[tag_tail_q] <= beat_idx;
      tag_active_q[tag_tail_q] <= stream_active_q;
      tag_context_q[tag_tail_q] <= context_q;
      tag_vd_q[tag_tail_q] <= vd;
      tag_dw_q[tag_tail_q] <= dw;
    end
    if ((tag_count_q == 6'd0 || (tag_count_q == 6'd1 && stream_result)) && stream_launch) begin
      head_idx_q <= beat_idx[MaskBits-1:0];
      head_byte_q <= HeadByteBits'(beat_idx << dw);
      head_waddr_q <= vd + 5'((beat_idx << dw) >> ByteBits);
      head_active_q <= stream_active_q;
      head_context_q <= context_q;
      head_dw_q <= dw;
    end else if (stream_result && tag_count_q > 6'd1) begin
      head_idx_q <= tags_q[tag_head_next][MaskBits-1:0];
      head_byte_q <= HeadByteBits'(tags_q[tag_head_next] << tag_dw_q[tag_head_next]);
      head_waddr_q <= tag_vd_q[tag_head_next] +
          5'((tags_q[tag_head_next] << tag_dw_q[tag_head_next]) >> ByteBits);
      head_active_q <= tag_active_q[tag_head_next];
      head_context_q <= tag_context_q[tag_head_next];
      head_dw_q <= tag_dw_q[tag_head_next];
    end
    if (cmp_emit_write) begin
      stream_context_q <= context_q;
      stream_waddr_q <= vd;
      stream_wdata_q <= mask_accum_q;
      stream_wbe_q <= mask_wbe_q;
    end else if (mm_emit_write) begin
      stream_context_q <= context_q;
      stream_waddr_q <= vd;
      stream_wdata_q <= VLEN'(mm_acc_q[0]);
      stream_wbe_q <= (Bytes'(1) << (4'd1 << dw)) - Bytes'(1);
    end else if (stream_result) begin
      stream_context_q <= head_context_q;
      stream_waddr_q <= head_waddr_q;
      stream_wdata_q <= VLEN'(packed_result) << (8 * int'(head_byte_q[ByteBits-1:0]));
      stream_wbe_q <= Bytes'(packed_enable) << int'(head_byte_q[ByteBits-1:0]);
    end
  end

  // Byte offsets {a, b, c} of element ei in its register, the lane operands
  // {a, b, c} at those offsets after the operand swaps, and whether element ei
  // is active and not below first. The per-lane loops below call these rather
  // than declare loop variables, which read_verilog rejects.
  function automatic logic [3*ByteBits-1:0] element_offsets(input logic [15:0] ei);
    element_offsets = {ByteBits'(ei << aw), ByteBits'(ei << bw), ByteBits'(ei << dw)};
  endfunction
  function automatic logic [3*ByteBits-1:0] element_offsets_lane(input logic [15:0] base_ei,
                                                                 input int unsigned lane_i);
    logic [ByteBits-1:0] ei_l;
    if (LANES == 4 && op_uses_4lanes_q) ei_l = {base_ei[ByteBits-1:2], 2'(lane_i)};
    else if (LANES > 1) ei_l = {base_ei[ByteBits-1:1], 1'(lane_i)};
    else ei_l = base_ei[ByteBits-1:0];
    element_offsets_lane = {ByteBits'(ei_l << aw), ByteBits'(ei_l << bw), ByteBits'(ei_l << dw)};
  endfunction
  function automatic logic [191:0] lane_operands(input logic [3*ByteBits-1:0] offsets,
                                                 input logic [63:0] fwd,
                                                 input logic [2:0][VLEN-1:0] src_regs);
    logic [63:0] a, b, c;
    a = forward_sources_q[0] ? fwd : read_element(src_regs[0], offsets[2*ByteBits+:ByteBits], aw);
    b = scalar_form ? scalar_element_q :
        forward_sources_q[1] ? fwd : read_element(src_regs[1], offsets[ByteBits+:ByteBits], bw);
    c = forward_sources_q[2] ? fwd : read_element(src_regs[2], offsets[0+:ByteBits], dw);
    lane_operands = {dest_a_q ? c : swap_ab_q ? b : a, swap_ab_q ? a : b, dest_a_q ? a : c};
  endfunction
  function automatic logic lane_active(input logic [15:0] ei, input logic [15:0] first);
    lane_active = ei >= first && ei < limit_q && (insn_q[25] || mask_q[MaskBits'(ei)]);
  endfunction

  // Operands are captured directly in SNAP/CAPTURE (folding into STREAM when
  // ready), in EXTRACT on a stall or non-zero first active beat in group 0,
  // and on each STREAM step for the following beat. PRE and READ/READ2 load
  // beat_idx offsets ahead of SNAP/CAPTURE so direct extraction reads
  // registered offsets.
  logic [LANES-1:0][3*ByteBits-1:0] stream_offsets_q;
  // Prepare the byte offsets in parallel with forwarding and select
  // them at the register. At SNAP a masked stream takes the
  // lookahead on a direct launch or when it skips an inactive first
  // beat in group zero. A denied active beat retries its own offsets.
  wire use_snap_lookahead = state == SNAP && mask_skip && (snap_to_stream ||
      (first_snapshot_q && snap_group_active[0] && !snap_b0_active));
  wire use_read_first = ((VRF_REG_DATA && state == READ2) ||
      (!VRF_REG_DATA && state == READ)) && mask_skip && read_b_found && read_b_pos > beat_in_grp;
  // element_offsets_lane aligns the base for WAIT_RESULT as well.
  wire use_following =
      snap_to_stream || capture_to_stream || state == EXTRACT || state == WAIT_RESULT;
  wire use_lookahead = mask_skip && (state == STREAM || state == EXTRACT || capture_to_stream);
  wire [15:0] after_beat = following_idx + beat_width;
  logic [LANES-1:0][ByteBits-1:0] pre_ei;
  always_comb begin
    for (int l = 0; l < LANES; l++) begin
      if (LANES == 4 && op_uses_4lanes_d) pre_ei[l] = {idx_q[ByteBits-1:2], 2'(l)};
      else if (LANES > 1) pre_ei[l] = {idx_q[ByteBits-1:1], 1'(l)};
      else pre_ei[l] = idx_q[ByteBits-1:0];
    end
  end
  // Predecode the operand source and per-lane capture enables one cycle
  // ahead. Each source-select copy controls a slice of the three rows.
  // All lanes read the same selected rows at their own byte offsets.
  wire next_roll_single = (LANES == 4) && ((pre_q ? last_pair : last_pair_q) == '0);
  wire stream_src_rdata_d = local_next == SNAP || local_next == CAPTURE ||
      (Rolling && next_in_stream && roll_d && next_roll_single);
  (* keep = "true", dont_touch = "true" *) logic [LANES-1:0] stream_src_rdata_q;
  (* keep = "true", dont_touch = "true" *) logic [LANES-1:0] stream_nonstream_en_q;
  (* keep = "true", dont_touch = "true" *) logic [LANES-1:0] stream_in_stream_q;
  (* keep = "true", dont_touch = "true" *) logic [LANES-1:0] stream_op_en;
  localparam int unsigned SliceBits = VLEN / LANES;
  logic [2:0][VLEN-1:0] stream_rows;
  for (genvar r = 0; r < 3; r++) begin : g_operand_row
    for (genvar s = 0; s < LANES; s++) begin : g_slice
      assign stream_rows[r][s*SliceBits+:SliceBits] = stream_src_rdata_q[s] ?
          i_rdata[r][s*SliceBits+:SliceBits] : regs_q[r][s*SliceBits+:SliceBits];
    end
  end
  always_ff @(posedge i_clk) begin
    stream_src_rdata_q <= {LANES{!i_rst && stream_src_rdata_d}};
    stream_nonstream_en_q <= {LANES{!i_rst && capture_nonstream}};
    // Only the current instruction can enter or stay in STREAM.
    stream_in_stream_q <= {LANES{!i_rst && stream_q && next_in_stream}};
  end
  always_comb begin
    for (int l = 0; l < LANES; l++) begin
      stream_op_en[l] = stream_nonstream_en_q[l] || (stream_in_stream_q[l] && stream_step);
    end
  end
  always_ff @(posedge i_clk) begin
    if (fast_accept) begin
      for (int l = 0; l < LANES; l++) begin
        stream_offsets_q[l] <= {
          ByteBits'(16'(l) << prepare_sew_q),
          ByteBits'(16'(l) << prepare_sew_q),
          ByteBits'(16'(l) << prepare_sew_q)
        };
      end
    end else if (state == PRE) begin
      for (int l = 0; l < LANES; l++) begin
        stream_offsets_q[l] <= {
          ByteBits'(pre_ei[l] << aw_d), ByteBits'(pre_ei[l] << bw_d), ByteBits'(pre_ei[l] << dw_d)
        };
      end
    end else if ((!VRF_REG_DATA && state == READ) || state == READ2 || state == SNAP ||
                 state == CAPTURE || state == WAIT_RESULT ||
                 (state == EXTRACT && (!stream_q || operands_ready)) ||
                 (state == STREAM && stream_step && operands_ready)) begin
      for (int l = 0; l < LANES; l++) begin
        if (use_snap_lookahead) stream_offsets_q[l] <= element_offsets_lane(snap_la_elem, l);
        else if (use_read_first) stream_offsets_q[l] <= element_offsets_lane(read_first_elem, l);
        else if (use_lookahead) stream_offsets_q[l] <= element_offsets_lane(la_beat_elem, l);
        else if (state == STREAM) stream_offsets_q[l] <= element_offsets_lane(after_beat, l);
        else if (use_following) stream_offsets_q[l] <= element_offsets_lane(following_idx, l);
        else stream_offsets_q[l] <= element_offsets_lane(beat_idx, l);
      end
    end
    // When operands_ready is low, SNAP/CAPTURE enter EXTRACT, EXTRACT stays in
    // EXTRACT, and STREAM returns to EXTRACT, so overwriting stream_*_q is
    // invisible until operands_ready rises. Keeping operands_ready off this
    // wide register enable reduces fanout.
    for (int l = 0; l < LANES; l++) begin
      if (stream_op_en[l]) begin
        {stream_a_q[l], stream_b_q[l], stream_c_q[l]} <=
            lane_operands(stream_offsets_q[l], forward_data[l], stream_rows);
      end
    end
  end

  // idx_done_q tracks idx_q >= limit_q. A reduction moves only when
  // another element follows, so its index advance leaves this bit clear.
  always_ff @(posedge i_clk) begin
    if (accept_instruction) idx_done_q <= i_vstart >= i_vl;
    else if (state == PRE && scalar_move_d) idx_done_q <= !do_insert;
    else if (state == SNAP && mask_skip && !snap_any_active) idx_done_q <= 1'b1;
    else if (stream_step || state == ADVANCE)
      idx_done_q <= state == STREAM && mask_skip ? skip_next_final_q : following_done;
  end

  // Dedicated mask-skip tracking registers (separated from raddr_q/broadcast
  // updates so synthesis does not entangle rolling read-ahead with skip logic).
  always_ff @(posedge i_clk) begin
    if (state == SNAP) begin
      group_active_q <= snap_group_active;
      if (mask_skip) begin
        if (snap_to_stream) begin
          cur_grp_q <= 3'd0;
          if (snap_la_found) begin
            skip_next_idx_q <= snap_la_elem[MaskBits-1:0];
            skip_next_group_end_q <= 1'b0;
            skip_next_final_q <= 1'b0;
            cur_grp_beats_q <= snap_g0_rem & ~(MaxGroupBeats'(1) << snap_la_pos);
          end else if (snap_next_grp_found) begin
            skip_next_idx_q <= MaskBits'(beat_to_elem(snap_next_grp, '0));
            skip_next_group_end_q <= 1'b1;
            skip_next_final_q <= 1'b0;
            skip_next_grp_q <= snap_next_grp;
            cur_grp_beats_q <= '0;
          end else begin
            skip_next_group_end_q <= 1'b1;
            skip_next_final_q <= 1'b1;
            cur_grp_beats_q <= '0;
          end
        end else if (snap_any_active) begin
          if (first_snapshot_q && snap_group_active[0]) begin
            cur_grp_q <= 3'd0;
            if (!snap_b0_active)
              cur_grp_beats_q <= snap_g0_rem & ~(MaxGroupBeats'(1) << snap_la_pos);
            else cur_grp_beats_q <= snap_g0_rem;
          end else begin
            cur_grp_q <= snap_grp0;
          end
        end
      end
    end else if (state == READ && !pair_wait) begin
      if (VRF_REG_DATA) begin
        read_grp_beats_q <= read_grp_beats;
      end else if (mask_skip) begin
        if (read_b_found) cur_grp_beats_q <= read_grp_beats & ~(MaxGroupBeats'(1) << read_b_pos);
        else cur_grp_beats_q <= '0;
      end
    end else if (VRF_REG_DATA && state == READ2 && mask_skip) begin
      if (read_b_found) cur_grp_beats_q <= read_grp_beats_q & ~(MaxGroupBeats'(1) << read_b_pos);
      else cur_grp_beats_q <= '0;
    end else if (mask_skip &&
                 ((state == CAPTURE && capture_to_stream) ||
                  (state == EXTRACT && operands_ready) ||
                  (state == STREAM && stream_step && !eff_final_stream && !eff_group_end))) begin
      if (la_beat_found) begin
        skip_next_idx_q <= la_beat_elem[MaskBits-1:0];
        skip_next_group_end_q <= 1'b0;
        skip_next_final_q <= 1'b0;
        cur_grp_beats_q <= cur_grp_beats_q & ~(MaxGroupBeats'(1) << la_beat_pos);
      end else if (la_grp_found) begin
        skip_next_idx_q <= MaskBits'(beat_to_elem(la_next_grp, '0));
        skip_next_group_end_q <= 1'b1;
        skip_next_final_q <= 1'b0;
        skip_next_grp_q <= la_next_grp;
        cur_grp_beats_q <= '0;
      end else begin
        skip_next_group_end_q <= 1'b1;
        skip_next_final_q <= 1'b1;
        cur_grp_beats_q <= '0;
      end
    end else if (state == STREAM && stream_step && mask_skip && !eff_final_stream &&
                 eff_group_end) begin
      cur_grp_q <= skip_next_grp_q;
    end
  end

  // Reset-free datapath registers (no i_rst fanout on wide datapath flops).
  always_ff @(posedge i_clk) begin
    case (state)
      PRE: begin
        // vfmv.s.f has no vector operand or rounding. Route the unboxed
        // scalar through the serial write port. Suppressed inserts use
        // the ordinary empty-instruction completion in ADDRESS.
        if (scalar_move_d) begin
          idx_q <= 0;
          limit_q <= 16'(do_insert);
          result_q <= unbox(scalar_q, sew_q);
          flags_q <= 0;
          write_q <= do_insert;
        end
        scalar_form <= scalar_form_d;
        reduce_op <= reduce_op_d;
        ordered_sum_q <= !Sum && reduce_op_d && dw_d >= 1 &&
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
        bf_q <= bf_d;
        bf_mac_q <= bf_mac_d;
        expand_q <= bf_mac_d;
        lane_kind_q <= lane_kind;
        op_uses_4lanes_q <= op_uses_4lanes_d;
        lane_op_q <= lane_op;
        lane_rm_q <= lane_rm;
        lane_signed_q <= lane_signed;
        lane_neg_prod_q <= lane_neg_prod;
        lane_neg_add_q <= lane_neg_add;
        swap_ab_q <= swap_ab;
        dest_a_q <= dest_a;
        scalar_element_q <= bf_mac_d && scalar_form_d ?
            ((&scalar_q[63:16]) ? 64'(scalar_q[15:0]) : 64'h7fc0) : unbox(
            scalar_q, sew_q
        );
      end
      SNAP: begin
        broadcast_byte_q  <= broadcast_start;
        broadcast_limit_q <= broadcast_bound;
        // Register progress decisions before formatting the first word.
        broadcast_live_q  <= broadcast_start < broadcast_bound;
        broadcast_last_q  <= broadcast_start_next >= broadcast_bound;
        case (dw)
          1: broadcast_pattern_q <= {4{scalar_element_q[15:0]}};
          2: broadcast_pattern_q <= {2{scalar_element_q[31:0]}};
          default: broadcast_pattern_q <= scalar_element_q;
        endcase
        mask_q <= i_rdata[3];
        if (first_snapshot_q) begin
          source_idx_q <= '0;
          for (int l = 0; l < LANES; l++) begin
            stream_active_q[l] <= (l < 2 || op_uses_4lanes_q) && (beat_idx + 16'(l)) >= idx_q &&
                (beat_idx + 16'(l)) < limit_q &&
                (insn_q[25] || i_rdata[3][MaskBits'(beat_idx + 16'(l))]);
          end
        end
        if (mask_skip && !snap_to_stream) begin
          if (!snap_any_active) begin
            idx_q <= limit_q;
          end else if (first_snapshot_q && snap_group_active[0]) begin
            if (!snap_b0_active) begin
              idx_q <= snap_la_elem;
              source_idx_q <= snap_la_elem;
            end
          end else if (snap_grp0 > cur_grp) begin
            idx_q <= beat_to_elem(snap_grp0, '0);
          end
        end
      end
      ADDRESS: begin
        source_idx_q <= next_source_idx;
        raddr_q[0]   <= vs2 + 5'(abyte_addr >> ByteBits);
        raddr_q[1]   <= vs1 + 5'(bbyte >> ByteBits);
        raddr_q[2]   <= mask_dest ? vd : (vd + 5'(dbyte >> ByteBits));
        raddr_q[3]   <= 5'd0;
      end
      READ: begin
        if (!VRF_REG_DATA && mask_skip && !pair_wait && read_b_found &&
            read_b_pos > beat_in_grp) begin
          idx_q <= read_first_elem;
          source_idx_q <= read_first_elem;
        end
      end
      READ2: begin
        if (VRF_REG_DATA && mask_skip && read_b_found && read_b_pos > beat_in_grp) begin
          idx_q <= read_first_elem;
          source_idx_q <= read_first_elem;
        end
      end
      CAPTURE: begin
        if (stream_q) begin
          for (int l = 0; l < LANES; l++) begin
            stream_active_q[l] <= (l < 2 || op_uses_4lanes_q) &&
                lane_active(beat_idx + 16'(l), idx_q);
          end
        end
      end
      EXTRACT: begin
        a_q <= read_element(regs_q[0], abyte[ByteBits-1:0], aw);
        b_q <= scalar_form ? scalar_element_q : read_element(regs_q[1], bbyte[ByteBits-1:0], bw);
        c_q <= read_element(regs_q[2], dbyte[ByteBits-1:0], dw);
        if (reduce_op && idx_q == 0) acc_q <= cut(64'(regs_q[1]), dw);
        active_q <= merge_op || insn_q[25] || mask_q[MaskBits'(idx_q)];
        flags_q  <= '0;
        for (int l = 0; l < LANES; l++) begin
          stream_active_q[l] <= (l < 2 || op_uses_4lanes_q) &&
              lane_active(beat_idx + 16'(l), idx_q);
        end
      end
      OPERANDS: begin
        write_q <= reduce_op ? idx_q + 1 == limit_q : active_q;
        // LAUNCH follows with the same element.
        take_b_q <= (merge_op && (insn_q[25] || mask_q[MaskBits'(idx_q)])) ||
            (slide_op && ((!f6[0] && idx_q == 0) || (f6[0] && idx_q + 1 == vl_q)));
      end
      LAUNCH: begin
        if (merge_op || slide_op) result_q <= take_b_q ? b_q : a_q;
      end
      WAIT_RESULT:
      if (lane_valid) begin
        if (reduction_more) begin
          idx_q <= following_idx;
          source_idx_q <= following_idx;
        end
        if (ordered_continue) begin
          a_q <= ordered_next_a_q;
          active_q <= ordered_next_active_q;
          write_q <= following_idx + 16'd1 == limit_q;
        end
        result_q <= reduce_op && !active_q ? acc_q : lane_result;
        if (reduce_op && active_q) acc_q <= lane_result;
        flags_q <= active_q ? lane_flags : 5'b0;
        // Include the final active element here too. FORMAT repeats its OR,
        // which leaves the accumulated flags unchanged.
        if (reduce_op && active_q) acc_flags_q <= acc_flags_q | lane_flags;
      end
      FORMAT: begin
        serial_waddr_q <= vd + 5'(dbyte >> ByteBits);
        serial_wdata_q <= VLEN'(result_q) << (8 * int'(dbyte[ByteBits-1:0]));
        serial_wbe_q <= ((Bytes'(1) << (4'd1 << dw)) - Bytes'(1)) << int'(dbyte[ByteBits-1:0]);
        acc_flags_q <= acc_flags_q | flags_q;
      end
      STREAM:
      if (stream_step) begin
        idx_q <= eff_following_idx;
        if (stream_raddr_step) begin
          source_idx_q <= eff_following_idx;
          raddr_q[0]   <= raddr_q[0] + 5'd1;
          if (!reduce_op) raddr_q[1] <= raddr_q[1] + 5'd1;
          if (!mask_dest && !reduce_op) raddr_q[2] <= raddr_q[2] + 5'd1;
        end
        for (int l = 0; l < LANES; l++) begin
          stream_active_q[l] <= (l < 2 || op_uses_4lanes_q) &&
              lane_active(eff_following_idx + 16'(l), 16'd0);
        end
      end
      BCAST_FORMAT:
      if (broadcast_enqueue) begin
        broadcast_context_q <= context_q;
        broadcast_byte_q <= broadcast_next;
        broadcast_live_q <= broadcast_next < broadcast_limit_q;
        broadcast_last_q <= broadcast_after_next >= broadcast_limit_q;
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
      default: ;
    endcase
    if (bf_roll_request) begin
      raddr_q[0] <= vs2 + 5'(bf_roll_index >> (aw == 2 ? BfShift : BfShift + 1));
      raddr_q[1] <= vs1 + 5'(bf_roll_index >> (BfShift + 1));
      raddr_q[2] <= vd + 5'(bf_roll_index >> (dw == 2 ? BfShift : BfShift + 1));
    end
    // Address parity belongs to the leading request. A narrow port uses
    // both halves of a narrow register before that port advances.
    if (request_next) begin
      if (advance_source) raddr_q[0] <= raddr_q[0] + 5'd1;
      if (use_b_req && advance_source_b) raddr_q[1] <= raddr_q[1] + 5'd1;
      raddr_q[2] <= raddr_q[2] + 5'(!narrowing_d || addr_tag_q.word_idx[0]);
    end else if (prefetch_candidate) begin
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
    if (sum_take) begin
      serial_waddr_q <= sum_vd;
      // Sum byte enables cover at most the low 64 bits.
      serial_wdata_q[63:0] <= sum_result;
      serial_wbe_q <= sum_double ? Bytes'(8'hff) : (sum_dw == 2'd2 ? Bytes'(8'h0f) : Bytes'(8'h03));
    end
    // Once the producer's operands are consumed and a prepared candidate is
    // eligible for fast admission, its snapshot and decode registers refresh
    // without waiting for admission. A normal admission replaces these values
    // in PRE/SNAP; a prepared one uses them in EXTRACT. Guard against active
    // min/max collapse or compare drain in IDLE, which never fast-accept and
    // still rely on the live instruction's decode registers.
    if (state == IDLE && prepare_forward_q && !mm_active_q && !cmp_q) begin
      mask_q <= '1;
      source_idx_q <= '0;
      bf_q <= 1'b0;
      bf_mac_q <= 1'b0;
      expand_q <= 1'b0;
      scalar_form <= prefetch_insn_q[14:12] == 5;
      // Among the instructions prepared here only the two sums have these bits.
      reduce_op <= Sum && prefetch_insn_q[31:28] == 0 && prefetch_insn_q[26];
      ordered_sum_q <= 1'b0;
      conversion <= 1'b0;
      mask_dest <= 1'b0;
      scalar_move <= 1'b0;
      merge_op <= 1'b0;
      slide_op <= 1'b0;
      aw <= prepare_sew_q;
      bw <= prepare_sew_q;
      dw <= prepare_sew_q;
      group_width <= prepare_sew_q;
      scalar_element_q <= unbox(i_scalar, prepare_sew_q);
      lane_kind_q <= 0;
      op_uses_4lanes_q <= (LANES == 4);
      lane_op_q <= prefetch_insn_q[31:26] == 6'h24 ? 4'd1 :
          prefetch_insn_q[31:26] >= 6'h28 ? 4'd0 : 4'd2;
      lane_rm_q <= i_frm;
      lane_signed_q <= 1'b0;
      lane_neg_prod_q <= prefetch_insn_q[31:26] >= 6'h28 && prefetch_insn_q[26];
      lane_neg_add_q <= prefetch_insn_q[31:26] >= 6'h28 ?
          prefetch_insn_q[26] ^ prefetch_insn_q[27] :
          (prefetch_insn_q[31:26] == 2 || prefetch_insn_q[31:26] == 6'h27);
      swap_ab_q <= prefetch_insn_q[31:26] == 6'h27;
      dest_a_q <= prefetch_insn_q[31:26] >= 6'h28 && prefetch_insn_q[31:26] <= 6'h2b;
    end
  end

  if (!((VLEN == 128 && LANES == 2) ||
        ((VLEN == 256 || VLEN == 512) && (LANES == 2 || LANES == 4)))) begin : gen_bad_fp_lanes
    $fatal(1, "vec_fp_exec requires 2 FP lanes at VLEN 128 or 2 or 4 at VLEN 256 or 512");
`ifndef SYNTHESIS
    // Some simulators allow elaboration diagnostics to be demoted to warnings.
    initial $fatal(1, "vec_fp_exec requires 2 FP lanes at VLEN 128 or 2 or 4 at VLEN 256 or 512");
`endif
  end

`ifndef SYNTHESIS
  // Checks start at the first reset: registers are arbitrary before it in
  // random-start simulation.
  logic sim_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) sim_reset_seen_q <= 1'b1;
  // A forwardable instruction has no masked holes or group crossings.
  // Once started it must launch every clock, except for injected stalls.
  logic sim_next_launch_q;
`ifdef FROST_VEC_FP_TEST
  // A denied lane can leave a hole in the next owner's forwarded beats.
  // Sample readiness at launch, when it describes the following beat.
  logic [1:0] sim_stalled_q;
  logic sim_gap_q;
  wire sim_denied = issue_q && |(stream_active_q & block_q);
  wire sim_gap = stream_launch && forwardable_q[context_q] && !eff_final_stream &&
      (|forward_sources_q) && sim_stalled_q[forward_owner_q] && !forward_ready;
  always_ff @(posedge i_clk) begin
    sim_gap_q <= !i_rst && sim_gap;
    if (i_rst) sim_stalled_q <= '0;
    else if (accept_instruction) sim_stalled_q[context_id] <= 1'b0;
    else if ((sim_next_launch_q && sim_denied) || sim_gap) sim_stalled_q[context_q] <= 1'b1;
  end
`endif
  always_ff @(posedge i_clk) begin
    sim_next_launch_q <= !i_rst && stream_launch && forwardable_q[context_q] && !eff_final_stream;
    if (sim_reset_seen_q && !i_rst && sim_next_launch_q) begin
`ifdef FROST_VEC_FP_TEST
      assert (stream_launch || sim_denied || (sim_gap_q && state == EXTRACT));
`else
      assert (stream_launch);
`endif
    end
  end
  always @(posedge i_clk) begin
    if (sim_reset_seen_q && !i_rst) begin
      assert (!(i_valid && !o_ready));
      assert (stream_src_rdata_q == {LANES{stream_src_rdata_q[0]}});
      // Check the operand captured by each lane, including retries and
      // refills. Read the reference row with that lane's own select.
      // Other cycles and unused bytes may contain unwritten data.
      for (int l = 0; l < LANES; l++) begin
        if (stream_op_en[l]) begin
          logic [2:0][VLEN-1:0] reference_rows;
          reference_rows = stream_src_rdata_q[l] ? i_rdata[2:0] : regs_q;
          assert (read_element(
              stream_rows[0], stream_offsets_q[l][2*ByteBits+:ByteBits], aw
          ) === cut(
              64'(reference_rows[0] >> (8 * int'(stream_offsets_q[l][2*ByteBits+:ByteBits]))), aw
          ));
          assert (read_element(
              stream_rows[1], stream_offsets_q[l][ByteBits+:ByteBits], bw
          ) === cut(
              64'(reference_rows[1] >> (8 * int'(stream_offsets_q[l][ByteBits+:ByteBits]))), bw
          ));
          assert (read_element(
              stream_rows[2], stream_offsets_q[l][0+:ByteBits], dw
          ) === cut(
              64'(reference_rows[2] >> (8 * int'(stream_offsets_q[l][0+:ByteBits]))), dw
          ));
        end
      end
      if (PREDECODED_OVERLAP && i_valid) assert (i_overlap == decoded_overlap);
      if (!REGISTERED_HAZARD && accept_instruction && context_busy) begin
        assert (query_same && query_overlap_q == incoming_overlap);
      end
      if (REGISTERED_HAZARD && accept_instruction && (|forward_allowed)) begin
        assert (prepare_same);
      end
      if (REGISTERED_HAZARD && prefetch_candidate && prefetch_age_q != 0) begin
        assert (query_same);
        assert ($stable({i_scalar, i_frm, i_overlap}));
      end
      if (REGISTERED_HAZARD && fast_accept) begin
        assert (prepare_same);
      end
      assert (!(serial_finish && stream_result));
      if (state == BCAST_FORMAT) begin
        assert (broadcast_live_q == (broadcast_byte_q < broadcast_limit_q));
        assert (broadcast_last_q == (broadcast_next >= broadcast_limit_q));
      end
      assert (!(state == WRITE && (stream_we_q || broadcast_pending_q)));
      assert (tag_count_q <= 6'(TagDepth));
      assert (tag_present_q == (tag_count_q != 0));
      assert (tag_room_q == (tag_count_q < 6'(TagDepth)));
      // A context that has never been allocated can have an unknown
      // forwarding class. Match it exactly when a tag is present.
      assert (tag_forward_q === ({2{tag_present_q}} & forwardable_q));
      if (tag_count_q != 0) begin
        assert (head_idx_q == tags_q[tag_head_q][MaskBits-1:0]);
        assert (head_byte_q == HeadByteBits'(tags_q[tag_head_q] << tag_dw_q[tag_head_q]));
        assert (head_waddr_q == tag_vd_q[tag_head_q] +
                5'((tags_q[tag_head_q] << tag_dw_q[tag_head_q]) >> ByteBits));
        assert (head_active_q == tag_active_q[tag_head_q]);
        assert (head_context_q == tag_context_q[tag_head_q]);
        assert (head_dw_q == tag_dw_q[tag_head_q]);
      end
      if (stream_result) begin
        assert ((joined_returns & head_active_q) == tag_active_q[tag_head_q]);
        assert (iter_flight_q || joined_returns == head_active_q);
        assert (tag_count_q != 0);
      end
      if (iter_flight_q) begin
        // At most one retiring tag in addition to two disjoint masks.
        assert (tag_count_q != 0 && tag_count_q <= 3);
        if (tag_count_q == 3) begin
          assert (stream_result);
          assert (!(|(tag_active_q[tag_head_next] & tag_active_q[tag_head_next+5'd1])));
        end
        if (tag_count_q == 2 && !stream_result)
          assert (!(|(head_active_q & tag_active_q[tag_head_next])));
        if (stream_launch) begin
          assert (lane_kind_q == 3'd2 && head_dw_q == dw && head_context_q == context_q);
          assert (!(|(iter_owned_q & iter_start)));
        end
        if (|lane_returns) begin
          assert ((lane_returns & ~(head_active_q |
              (tag_count_q >= 2 ? tag_active_q[tag_head_next] : '0))) == '0);
          assert ((lane_returns[IterLanes-1:0] & iter_done_q) == '0);
        end
      end else begin
        assert (iter_done_q == '0 && iter_owned_q == '0 && iter_front_q == '0);
      end
      if (o_idle)
        assert (tag_count_q == 0 && !iter_flight_q && iter_done_q == '0 && !stream_we_q &&
                !broadcast_pending_q && !pair_q_valid && !cmp_q && !cmp_reserved_q &&
                !cmp_prod_done_q && !redminmax_q && !mm_active_q && !mm_prod_done_q &&
                mm_flt_q == 0);
      if (cmp_q || redminmax_q) assert (!dot_pair_q && !roll_q && !bf_roll_q && !sum_q);
      assert (!(cmp_q && redminmax_q));
      if (cmp_q) begin
        assert (!(cmp_emit_write && !cmp_reserved_q));
        if (stream_result)
          assert (LANES == 1 || (LANES == 4 ? (head_idx_q[1:0] == 2'b00) : !head_idx_q[0]));
      end
      if (mm_active_q) begin
        assert (redminmax_q && !stream_launch && tag_count_q == 0 && !stream_result);
        assert (!(mm_emit_write && ((|mm_r_v) || (|mm_l_launch))));
      end
      if (stream_launch) assert (idx_q < limit_q && (|stream_active_q));
      if ($past(fast_accept && !i_rst)) begin
        assert (lane_kind_q == lane_kind && lane_op_q == lane_op && lane_rm_q == lane_rm);
        assert (op_uses_4lanes_q == op_uses_4lanes_d);
        assert (lane_neg_prod_q == lane_neg_prod && lane_neg_add_q == lane_neg_add);
        assert (swap_ab_q == swap_ab && dest_a_q == dest_a);
        assert (aw == aw_d && bw == bw_d && dw == dw_d && !ordered_sum_q);
        assert (reduce_op == reduce_op_d);
      end
    end
  end
  if (LANES == 4) begin : g_check_mm_pool
    always_ff @(posedge i_clk) begin
      if (sim_reset_seen_q && !i_rst) begin
        if (mm_active_q) assert (mm_cnt_q <= MmCntBits'(MmMaxPool));
        if (|lane_launch[LANES-1:2])
          assert (op_uses_4lanes_q && (lane_kind_q == 3'd0 || lane_kind_q == 3'd1));
        if (!op_uses_4lanes_q && stream_q && issue_q) assert (stream_active_q[LANES-1:2] == '0);
      end
    end
  end else if (RedMinMax) begin : g_check_mm_pool2
    always_ff @(posedge i_clk) begin
      if (sim_reset_seen_q && !i_rst && mm_active_q) begin
        assert (g_redminmax.mm_pop <= mm_cnt_q);
        assert (g_redminmax.mm_rem <= 2'd1);
        assert (!(g_redminmax.mm_keep && g_redminmax.mm_push_s));
      end
    end
  end
  // Check the step and row bounds against direct calculations, and
  // each registered verdict against the decision it replaces.
  always_ff @(posedge i_clk) begin
    if (sim_reset_seen_q && !i_rst) begin
      if (state == SNAP && mask_skip) begin
        for (int e = 0; e < MaxSkipElems; e++)
        assert (snap_range_q[e] == (idx_q <= 16'(e) && 16'(e) < limit_q));
      end
      if (stream_if_ready) assert (local_next == EXTRACT || local_next == ADDRESS);
      assert (next_in_stream == (state_d == STREAM));
      assert (next_extract == (state_d == EXTRACT));
      if (state != IDLE && state != PRE) begin
        assert (following_idx == (stream_q ? beat_idx + beat_width : idx_q + 16'd1));
        assert (following_done == (following_idx >= limit_q));
      end
      if (pre_q && roll_shape && last_group < 8) begin
        assert (rows_fit == (6'(vd) + (6'(last_group) >> (widest_d - dw_d)) < 32 &&
                6'(vs2) + (6'(last_group) >> (widest_d - aw_d)) < 32 &&
                (!use_b_d || 6'(vs1) + (6'(last_group) >> (widest_d - bw_d)) < 32)));
      end
      if (|lane_launch && lane_kind_q == 0 && (aw != dw || bw != dw))
        assert (dw == sew_q + 2'd1 && dw >= 2 && bw == sew_q && (aw == sew_q || aw == dw));
      if ($past(i_rst)) begin
        assert (!roll_q && !swapped_q && !force_addr_q && !context_busy && !o_we);
        assert (!cmp_q && !cmp_reserved_q && !cmp_prod_done_q && !redminmax_q && !mm_active_q);
        assert (!iter_flight_q && iter_done_q == '0);
        assert (!addr_tag_q.valid && !rf_tag_q.valid && !data_tag_q.valid);
        assert (!o_flags_valid && !context_done && !stream_result);
      end
      assert (idle_port_q == (state == IDLE));
      assert (bc_port_q == (state == BCAST_FORMAT));
      assert (serial_we_q == ((state == WRITE && write_q) || $past(sum_take && !i_rst)));
      assert (!(serial_we_q && (stream_we_q || broadcast_pending_q)));
      assert (!(sum_take && (serial_finish || reserve_serial)));
      assert (pre_q == (state == PRE) && pre2_q == (state == PRE2));
      assert (snap_q == (state == SNAP) && extract_q == (state == EXTRACT));
      assert (issue_q == (state == STREAM && !sum_q));
      if (roll_q) begin
        if ($past(roll_q)) begin
          assert ($stable({insn_q, context_q, sew_q, scalar_q, vl_q, aw, bw, dw, rm_q}));
        end
        assert (Rolling && first_snapshot_q && overlap_saved_q && roll_shape);
        assert (bw <= dw);
        if (aw > dw) assert (LANES == 4 && riscv_pkg::vector_bf16_narrow(insn_q));
        assert (!forwardable_q[context_q] && forward_sources_q == 0 && !prefetch_candidate);
        assert (addr_tag_q.valid && addr_tag_q.owner == context_q);
        assert (addr_tag_q.word_idx <= last_group_q && o_raddr[3] == 0);
        assert (o_raddr[0] == vs2 + (5'(addr_tag_q.word_idx) >> (group_width - aw)));
        if (use_b_q) assert (o_raddr[1] == vs1 + (5'(addr_tag_q.word_idx) >> (dw - bw)));
        assert (o_raddr[2] == vd + (5'(addr_tag_q.word_idx) >> (group_width - dw)));
        assert (selected_fp && selected_addr == o_raddr);
        if (request_next) assert (addr_tag_q.word_idx < last_group_q);
        if (roll_due && stream_step && fault == 0) assert (current_match);
        if (snap_q || roll_swap) begin
          assert (data_fp_q);
          assert (data_tag_q.valid && data_tag_q.owner == context_q);
          assert (data_tag_q.word_idx == (snap_q ? 3'd0 : group_q + 3'd1));
          assert (data_rows_q[0] == vs2 + (5'(data_tag_q.word_idx) >> (group_width - aw)));
          if (use_b_q) assert (data_rows_q[1] == vs1 + (5'(data_tag_q.word_idx) >> (dw - bw)));
          assert (data_rows_q[2] == vd + (5'(data_tag_q.word_idx) >> (group_width - dw)));
          assert (data_rows_q[3] == 0);
        end
        if (issue_q) begin
          assert (group_q <= last_group_q && pair_q <= last_pair_q);
          assert (idx_q ==
                  ((16'(group_q) << (ByteBits - int'(group_width))) + 16'(pair_q) * beat_width));
          assert (16'(pairs_left_q) == (op_uses_4lanes_q ?
                  ((vl_q - idx_q + 16'd3) >> 2) : ((vl_q - idx_q + 16'd1) >> 1)));
          if (roll_more) begin
            assert (swapped_q == (!roll_single && pair_q == last_pair_q));
            assert (expected_word_q == group_q + 3'd1);
          end
          assert (roll_cross == (group_end && stream_step && !final_stream && !roll_miss));
        end
      end
      assert (due_q == {3{roll_due}});
      assert (slice_due_q == {3 * (VLEN / 32) {roll_due}});
      if (roll_q) assert (slice_word_q == {3 * (VLEN / 32) {expected_word_q}});
      assert (slice_load == {3 * (VLEN / 32) {capture || roll_swap}});
      assert ((due_q & {3{stream_step && current_match}}) == {3{roll_swap}});
      if ((Rolling || Pair) && state == SNAP) assert (data_fp_q && data_rows_q[3] == 0);
      if ((Rolling || Pair) && state == CAPTURE) begin
        p_capture_rows : assert (data_fp_q && data_rows_q == $past(raddr_q, 2));
        if (!roll_q) assert (data_rows_q == raddr_q);
        if (roll_q) begin
          assert (data_tag_q.valid && data_tag_q.owner == context_q);
          assert (data_tag_q.word_idx == group_q);
        end
      end
      if (ordered_sum_q && (state == WAIT_RESULT || state == LAUNCH))
        assert (!roll_q && !request_next && !roll_swap);
      if (force_addr_q) assert (!roll_q && !request_next && !step_registers);
      if ($past(roll_miss && !i_rst)) assert ($stable(regs_q) && force_addr_q);
      if ($past((roll_cancel || roll_miss) && !i_rst))
        assert (!roll_q && !addr_tag_q.valid && !rf_tag_q.valid && !data_tag_q.valid);
      if ($past(roll_swap && !i_rst)) assert (regs_q == $past(i_rdata[2:0]));
      if ($past(issue_q && !stream_step && !i_rst)) begin
        assert ($stable({idx_q, stream_active_q, stream_offsets_q, regs_q, mask_q}));
        assert ($stable({stream_a_q, stream_b_q, stream_c_q, insn_q, rm_q, lane_rm_q}));
        if ($past(roll_q)) assert ($stable({group_q, pair_q, pairs_left_q}));
      end
      if (state != IDLE) assert (idx_done_q == (idx_q >= limit_q));
      if (state == READ && stream_q) begin
        assert (raddr_q[0] == vs2 + 5'(abyte_addr >> ByteBits));
        // A later group of a sum needs its elements alone. The other two
        // addresses step with them, and what they read is not used.
        if (!sum_q || idx_q == 0) begin
          assert (raddr_q[1] == vs1 + 5'(bbyte >> ByteBits));
          assert (raddr_q[2] == (mask_dest ? vd : vd + 5'(dbyte >> ByteBits)));
        end
      end
      // The two read-ahead forms share the snapshot and address registers.
      assert (!(roll_q && bf_roll_q));
      if (bf_roll_request) assert (!prefetch_candidate && bf_roll_index < limit_q);
      if (state == STREAM && riscv_pkg::vector_bf16(insn_q)) begin
        assert (!forwardable_q[context_q] && forward_sources_q == 0);
        assert (lane_latency == 9 && lane_rm_q == rm_q);
        assert (!dest_a_q && !swap_ab_q && !lane_neg_add_q && !lane_neg_prod_q);
        assert (bf_mac_q ? (lane_kind_q == 0 && lane_op_q == 0 && lane_aw == 2 &&
                lane_bw == 2 && dw == 2) : lane_kind_q == 7);
      end
      if (state == STREAM) begin
        assert (lane_ready_q == lane_readies);
        assert (order_ok_q == (lane_latency == 0 || lane_latency >= return_remaining_q));
      end
      if (stream_q && (state == EXTRACT || state == OPERANDS ||
          (state == STREAM && (!mask_skip || !skip_next_group_end_q)))) begin
        for (int l = 0; l < LANES; l++) begin
          if (l < 2 || op_uses_4lanes_q)
            assert (stream_offsets_q[l] == element_offsets(
                (state == EXTRACT ? beat_idx : eff_following_idx) + 16'(l)
            ));
        end
      end
      if (state != IDLE && state != PRE && scalar_move) begin
        assert (!stream_q && !broadcast_q && !reduce_op && idx_q == 0);
        assert (idx_done_q ? state == ADDRESS : (state inside {FORMAT, WRITE}) && write_q);
      end
      if (state == LAUNCH)
        assert (!scalar_move && take_b_q == (
            (merge_op && (insn_q[25] || mask_q[MaskBits'(idx_q)])) ||
            (slide_op && ((!f6[0] && idx_q == 0) || (f6[0] && idx_q + 1 == vl_q)))));
      assert (feedback_q == ordered_feedback &&
              feedback_active_q == (ordered_feedback && active_q));
    end
  end
  // A sharing instruction is a full, unmasked stream with a 32-bit
  // destination. It takes one read grant and one write per register.
  // Every capture uses the response to a granted read.
  if (Pair) begin : g_check_dot_pair
    logic taken_q, taken_d1_q;
    // A row that an earlier word of this instruction has yet to write.
    // pair_waddr_q names the first unwritten register.
    logic row_unwritten;
    always_comb begin
      row_unwritten = 1'b0;
      for (int k = 0; k < 4; k++) begin
        if (k >= int'(5'(pair_waddr_q - vd)) && k < int'(pair_word_q) &&
            (raddr_q[0] == vd + 5'(k) || raddr_q[2] == vd + 5'(k) ||
             (!scalar_form && !conversion && raddr_q[1] == vd + 5'(k))))
          row_unwritten = 1'b1;
      end
    end
    always_ff @(posedge i_clk) begin
      taken_q <= !i_rst && pair_take;
      taken_d1_q <= !i_rst && taken_q;
      if (sim_reset_seen_q && !i_rst) begin
        p_pair_request :
        assert (o_rd_req_next == (dot_pair_d && (state_d == PRE || state_d == READ)));
        if (accept_instruction && i_pair) assert (o_idle && incoming_stream && !prefetch_ready);
        if (dot_pair_q) begin
          p_pair_exclusive :
          assert (!roll_q && !bf_roll_q && !bf_roll_request && !prefetch_candidate &&
                  !broadcast_q && stream_q);
          p_pair_source :
          assert (first_snapshot_q && forward_sources_q == 0 && !forwardable_q[context_q]);
          if (state != IDLE && state != PRE)
            p_pair_shape :
            assert (dw == 2 && (vl_q == 16'(VLEN / 8) || (VLEN == 512 && vl_q == 32)) &&
                    insn_q[25]);
          if (pair_take)
            p_pair_word : assert (pair_word_q == (state == READ ? idx_q[ByteBits-2+:2] : 2'd0));
          if (state == CAPTURE || (state == SNAP && first_snapshot_q))
            p_pair_provenance : assert (taken_d1_q);
          if (pair_rd_done_q) p_pair_read_done : assert (state != PRE && state != READ);
          if (pair_take) p_pair_rows : assert (!row_unwritten);
          if (stream_result)
            p_pair_beat :
            assert (head_dw_q == 2 &&
                    (g_dot_pair.pair_beat_wide ?
                     ((&head_active_q) && head_byte_q[3:0] == 0) :
                     (&head_active_q[1:0] && head_byte_q[2:0] == 0)) &&
                    ((tags_q[tag_head_q] << tag_dw_q[tag_head_q]) >> (ByteBits + 2)) == 0 &&
                    head_context_q == context_q);
          p_pair_writer : assert (!stream_we_q && !serial_we_q && !broadcast_pending_q);
          p_pair_context_write : assert (context_write == pair_q_pop);
          p_pair_no_sum : assert (!sum_q && !sum_done && sum_free);
          if (pair_q_pop) p_pair_write_owner : assert (serial_context == context_q);
        end
      end
    end
  end
`endif
endmodule
