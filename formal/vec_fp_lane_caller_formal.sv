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

// Assume/guarantee boundary for vec_fp_exec. The lane inductions establish
// the fixed return calendar, the ready predicates and prediction, and the
// input and output registers around the actual divide/root controller.
// Exercise that controller here, including format-specific busy and reuse.
// The payloads never influence the launch protocol.
module vec_fp_lane #(
    // The executor routes wide reductions separately. Standalone callers
    // may supply an already-wide operand on either side.
    parameter bit EXECUTOR_ONLY = 1'b0
) (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [2:0] i_kind,
    input logic [3:0] i_op,
    input logic [1:0] i_aw,
    i_bw,
    i_dw,
    input logic [2:0] i_rm,
    input logic i_signed,
    i_neg_prod,
    i_neg_add,
    input logic [63:0] i_a,
    i_b,
    i_c,
    output logic o_pmu_normalize,
    output logic o_ready,
    o_ready_next,
    o_valid,
    output logic [4:0] o_latency,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  `include "vec_fp_lane_protocol.svh"

  logic [10:0] due;
  logic [ 1:0] wide;
  logic [ 1:0] width;
  logic entry, divide, div_v, div_out;
  logic [3:0] ready, ready_next;
  logic [63:0] a, b;
  logic [2:0] rm;
  logic sqrt;
  wire direct = i_kind == 0 && i_aw == i_dw && i_bw == i_dw;
  wire fixed_launch = i_valid && i_kind != 2;
  wire iter_entry = entry && divide;
  wire busy = iter_entry || unit.state != 0 || div_v;
  wire [5:0] limit = width == 1 ? 13 : width == 2 ? 20 : 34;
  wire [5:0] rank = iter_entry ? limit+1 : unit.state == 0 ? 0 :
      unit.state <= 3 ? limit-unit.state : unit.state == 4 ? 6'(unit.cnt)+4 : 8-unit.state;
  assign o_latency = lane_cycles(i_kind, i_aw, i_bw, i_dw);
  assign o_ready = i_kind == 2 ? !entry && ready[i_dw] :
      i_kind == 6 ? i_dw != 0 : !(direct && wide[1]);
  assign o_ready_next = i_kind == 2 ? !(i_valid && o_ready) && ready_next[i_dw] :
      i_kind == 6 ? i_dw != 0 : !(direct && wide[0]);
  assign o_valid = due[0] || div_out;
  (* anyseq *) logic [68:0] payload;
  assign {o_flags, o_result} = payload;
  assign o_pmu_normalize = 0;
  vec_fdivsqrt_multi unit (
      .i_clk,
      .i_rst,
      .i_valid(iter_entry),
      .i_sqrt(sqrt),
      .i_fmt(width),
      .i_rm(rm),
      .i_a(a),
      .i_b(b),
      .o_ready(ready),
      .o_ready_next(ready_next),
      .o_valid(div_v),
      .o_fmt(),
      .o_result(),
      .o_flags()
  );
  always @(posedge i_clk) begin
    if (i_rst) begin
      due <= 0;
      entry <= 0;
      wide <= 0;
      div_out <= 0;
    end else begin
      assert ($onehot0({iter_entry, unit.state != 0, div_v}));
      if ($past(!i_rst && unit.state != 0)) assert (rank < $past(rank));
      assert (!(iter_entry && wide[0]));
      if (busy) begin
        assert (width != 0);
        if (!iter_entry) assert (!entry && unit.o_fmt == width);
        if (unit.state == 4) assert (unit.cnt <= limit - 8);
      end
      if (wide[0]) assert (entry && due[10]);
      if (wide[1]) assert (due[9]);
      if (entry && !divide) assert (|due[10:3]);
      entry <= i_valid;
      wide <= {wide[0], i_valid && i_kind == 0 && !direct};
      due <= (due >> 1) | (fixed_launch ? 11'd1 << (o_latency - 1) : 0);
      div_out <= div_v;
      if (i_valid) begin
        {divide, width, a, b, rm, sqrt} <= {i_kind == 2, i_dw, i_a, i_b, i_rm, i_op[0]};
        // These are exactly the premises at the real lane inputs.
        p_shape : assert (lane_shape(EXECUTOR_ONLY, i_kind, i_aw, i_bw, i_dw));
        p_ready : assert (o_ready);
        p_exclusive : assert (!busy || div_v);
        if (i_kind == 2)
          p_empty :
          assert (!due[10:2]);
          else p_order : assert (o_latency != 0 && (due >> o_latency) == 0);
        for (int k = 0; k < 8; k++) cover (i_kind == k);
        cover (div_v && i_kind == 2);
      end
    end
  end
endmodule

// Reduced lanes have only the fixed FMA and miscellaneous calendars.
// Check the premises of their lane proof, including no iterative launches.
module vec_fp_fma_lite_lane #(
    // The executor routes wide reductions separately. Standalone callers
    // may supply an already-wide operand on either side.
    parameter bit EXECUTOR_ONLY = 1'b0
) (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [2:0] i_kind,
    input logic [3:0] i_op,
    input logic [1:0] i_aw,
    i_bw,
    i_dw,
    input logic [2:0] i_rm,
    input logic i_neg_prod,
    i_neg_add,
    input logic [63:0] i_a,
    i_b,
    i_c,
    output logic o_ready,
    o_ready_next,
    o_valid,
    output logic [4:0] o_latency,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  `include "vec_fp_lane_protocol.svh"
  logic [10:0] due;
  logic [1:0] wide;
  wire direct = i_kind == 0 && i_aw == i_dw && i_bw == i_dw;
  assign o_latency = i_kind <= 1 ? lane_cycles(i_kind, i_aw, i_bw, i_dw) : 0;
  assign o_ready = !(direct && wide[1]);
  assign o_ready_next = !(direct && wide[0]);
  assign o_valid = due[0];
  (* anyseq *) logic [68:0] payload;
  assign {o_flags, o_result} = payload;
  always @(posedge i_clk) begin
    if (i_rst) begin
      due  <= 0;
      wide <= 0;
    end else begin
      if (wide[0]) assert (due[10]);
      if (wide[1]) assert (due[9]);
      wide <= {wide[0], i_valid && i_kind == 0 && !direct};
      due  <= (due >> 1) | (i_valid ? 11'd1 << (o_latency - 1) : 0);
      if (i_valid) begin
        assert (i_kind <= 1 && lane_shape(EXECUTOR_ONLY, i_kind, i_aw, i_bw, i_dw));
        assert (o_ready && o_latency != 0 && (due >> o_latency) == 0);
      end
    end
  end
endmodule

module vec_fp_lane_caller_formal #(
    parameter int VLEN = 256,
    parameter int LANES = 2,
    parameter bit REG_DATA = 1,
    parameter bit COVER_MODE = 0
) (
    input logic i_clk,
    i_rst,
    i_valid,
    i_prepare,
    input logic [31:0] i_insn,
    input logic [1:0] i_sew,
    input logic [2:0] lmul,
    input logic [15:0] i_vl,
    i_vstart,
    input logic [63:0] i_scalar,
    input logic [2:0] i_frm,
    input logic [31:0] i_rw_mask,
    i_wr_mask,
    input logic i_next_a,
    i_next_b,
    input logic [31:0] i_next_a_rw_mask,
    i_next_a_wr_mask,
    i_next_b_rw_mask,
    i_next_b_wr_mask,
    input logic [3:0][VLEN-1:0] i_rdata
);
  `include "vec_fp_lane_protocol.svh"

vec_fp_exec #(
      .VLEN(VLEN),
      .VRF_REG_DATA(REG_DATA),
      .PREDECODED_OVERLAP(REG_DATA),
      .REGISTERED_HAZARD(REG_DATA),
      .LANES(LANES),
      .SUM_UNIT(0)
  ) dut (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_prepare,
      .i_insn,
      .i_sew,
      .i_vl,
      .i_vstart,
      .i_scalar,
      .i_frm,
      .i_rw_mask,
      .i_wr_mask,
      .i_next_a,
      .i_next_b,
      .i_next_a_rw_mask,
      .i_next_a_wr_mask,
      .i_next_b_rw_mask,
      .i_next_b_wr_mask,
      .i_rdata,
      .i_overlap(vec_pkg::vector_fp_overlap(i_insn)),
      .o_pmu_fp(),
      .o_pmu_refill(),
      .o_pmu_conflict(),
      .o_ready(),
      .o_wr_mask(),
      .o_rw_mask(),
      .o_idle(),
      .o_flags_valid(),
      .o_flags(),
      .o_raddr(),
      .o_rd_req_next(),
      .o_rd_done(),
      .o_we(),
      .o_waddr(),
      .o_wdata(),
      .o_wbe()
  );
  logic seen = 0;
  always @(posedge i_clk) begin
    seen <= 1;
    if (!seen) assume (i_rst);
    // Issue requires o_ready.
    // A prepared queue head holds its instruction and SEW through acceptance.
    if (!i_rst && i_valid) begin
      assume (dut.o_ready);
      assume (i_insn[6:0] == 7'h57 && riscv_pkg::vector_fp_ok(i_insn));
      assume (!riscv_pkg::vector_arith_illegal({4'd0, i_sew, lmul}, i_insn, VLEN, i_vl, i_vstart));
      if (REG_DATA && i_prepare && $past(i_prepare && !i_valid && !i_rst))
        assume ({i_insn, i_sew} == $past({i_insn, i_sew}));
    end
  end
  // One unmasked e16 request reaches both lanes. Four elements force
  // a second divide beat. A single-element add instead selects the
  // widening successor, with its first launch opportunity held back.
  // A masked divide can run four disjoint or repeated singleton beats.
  logic [5:0] cycle = 0;
  logic example;
  if (COVER_MODE) begin : g_examples
    always @(posedge i_clk) begin
      cycle <= cycle + 1'b1;
      if (cycle == 1) example <= i_insn == 32'h02881c57;
      assume (i_rst == (cycle == 0) && !i_prepare);
      assume (i_valid == (cycle == 1 || (cycle == 6 && example)));
      if (i_valid) begin
        assume (i_vstart == 0 && i_sew == 1 && !lmul && (i_insn[25] || i_insn[31:26] == 6'h20));
        assume (i_vl == (i_insn == 32'h02881c57 || cycle == 6 ? 1 : i_insn[25] ? 4 : 8));
        if (cycle == 6) assume (i_insn == 32'h4aa61d57);
      end
    end
  end
  `define L0 dut.u_lane
  `define L1 dut.g_lane[1].u_lane
  `define CTX dut.u_contexts
  wire [4:0] st = dut.state;
  wire [1:0] owners = `CTX.valid_q;
  wire head = `CTX.head_q;
  wire tail = `CTX.tail_q;
  wire ctx = dut.context_q;
  wire exclusive = owners[ctx] && !`CTX.overlap_q[ctx];
  wire [5:0] tags = dut.tag_count_q;
  wire [10:0] lite2, lite3;
  if (LANES == 4) begin : g_lite
    assign lite2 = dut.g_lite_lane[2].u_lane.due;
    assign lite3 = dut.g_lite_lane[3].u_lane.due;
    always @(posedge i_clk)
      if (seen && st > 1 && st != 17) begin
        if (!dut.ordered_sum_q) assert (dut.op_uses_4lanes_q == (dut.lane_kind_q <= 1));
        if (st == 15 && dut.lane_kind_q > 1) assert (!dut.stream_active_q[3:2]);
      end
  end else begin : g_full
    assign lite2 = 0;
    assign lite3 = 0;
  end
  wire [10:0] beats = `L0.due | `L1.due | lite2 | lite3;
  wire [1:0] busy = {`L1.busy, `L0.busy};
  wire [1:0] entry = {`L1.iter_entry, `L0.iter_entry};
  wire [1:0] finishing = {`L1.div_v, `L0.div_v};
  wire [1:0] outputs = {`L1.div_out, `L0.div_out};
  // Reconstruct the reservations from the tags and physical controllers.
  // Remove a fully answered head. At most two disjoint beats remain.
  // Of those, the first can already be on its way out of the dividers.
  wire [1:0] saved = dut.iter_done_q;
  wire [1:0] answers = outputs | saved;
  wire iter = |busy || |answers;
  wire [LANES-1:0] mask0 = dut.tag_active_q[dut.tag_head_q];
  wire [1:0] m0 = mask0[1:0];
  wire [LANES-1:0] mask1 = tags >= 2 ? dut.tag_active_q[dut.tag_head_next] : '0;
  wire [LANES-1:0] mask2 = tags >= 3 ? dut.tag_active_q[dut.tag_head_next+5'd1] : '0;
  wire [1:0] m1 = mask1[1:0];
  wire [1:0] m2 = mask2[1:0];
  wire complete = (m0 & ~answers) == 0;
  wire [1:0] retiring = complete ? m0 : '0;
  wire [1:0] first = complete ? m1 : m0;
  wire [1:0] second = complete ? m2 : m1;
  wire first_waits = |(first & busy & ~finishing);
  wire [1:0] reserved = (first_waits ? first : 2'b00) | second;
  wire mm = dut.redminmax_q;
  wire cmp = dut.cmp_q;
  wire serial = st != 0 && !dut.stream_q && !dut.broadcast_q;
  wire ordered = dut.reduce_op_d && (dut.f6 inside {1, 3, 6'h31, 6'h33});
  wire [1:0] source_a = dut.bf_mac_d ? 2 : dut.aw_d;
  wire [1:0] source_b = dut.bf_mac_d ? 2 : dut.bw_d;
  logic [4:0] latest;
  logic [5:0] count, mm_count;
  always_comb begin
    latest = 0;
    count = 0;
    mm_count = 0;
    for (int j = 0; j < 11; j++) begin
      if (beats[j]) begin
        latest = 5'(j + 1);
        count  = count + 1'b1;
      end
      mm_count = mm_count + 6'(`L0.due[j]) + 6'(`L1.due[j]) + 6'(lite2[j]) + 6'(lite3[j]);
    end
  end
  // Each owner's outstanding writes are its prefix/suffix of the tag
  // queue plus the writes outside that queue. Compare and min/max reserve
  // one destination even when they use several lane beats.
  logic [1:0][5:0] held;
  for (genvar k = 0; k < 2; k++) begin : g_writes
    assign held[k] = 6'(dut.stream_we_q && dut.stream_context_q == k) +
        6'(dut.broadcast_pending_q && dut.broadcast_context_q == k) +
        6'(dut.serial_we_q && ctx == k) + 6'(dut.cmp_reserved_q && ctx == k) +
        6'(dut.mm_active_q && ctx == k);
  end
  wire [5:0] older = owners[head] && !cmp ? `CTX.pending_q[head] - held[head] : tags;
  always @(posedge i_clk)
    if (seen) begin
      assert (st <= 15 || st == 17);
      assert (dut.idle_port_q == (st == 0) && dut.bc_port_q == (st == 17));
      assert (dut.issue_q == (st == 15) && dut.snap_q == (st == 3));
      assert (dut.serial_we_q == (st == 13 && dut.write_q));
      if (st != 0 && dut.ordered_more_q) assert (st != 1 && dut.ordered_sum_q);
      assert (head == tail ? owners[0] == owners[1] : owners == (2'b01 << head));
      assert (tags <= 32 && dut.tag_tail_q == 5'(dut.tag_head_q + tags));
      assert (dut.tag_present_q == (tags != 0) && dut.tag_room_q == (tags < 32));
      assert (dut.tag_forward_q == ({2{dut.tag_present_q}} & dut.forwardable_q));
      if (tags != 0) begin
        assert (|owners);
        assert (dut.head_context_q == dut.tag_context_q[dut.tag_head_q]);
      end
      assert (older <= tags);
      for (int k = 0; k < 2; k++) begin
        if (!owners[k])
          assert (held[k] == 0);
          else begin
            assert (`CTX.finished_q[k] == (st == 0 || ctx != k));
            assert (`CTX.pending_q[k] == held[k] + (cmp ? 6'd0 : k == head ? older : tags - older));
          end
      end
      if (owners != 3)
        assert (older == tags);
        else assert (&`CTX.overlap_q);
      for (int k = 0; k < 32; k++) begin
        if (5'(k - dut.tag_head_q) < tags)
          assert (dut.tag_context_q[k] == (5'(k - dut.tag_head_q) < older ? head : !head));
      end
      if (st != 0) begin
        assert (owners[ctx] && ctx == !tail);
        assert (dut.stream_q == (vec_pkg::vector_fp_stream(dut.insn_q) || cmp || mm));
        assert (dut.broadcast_q == (dut.f6 == 6'h17 && dut.insn_q[25]));
        assert (cmp == (dut.f6 >= 6'h18 && dut.f6 <= 6'h1f));
        assert (mm == (dut.insn_q[14:12] != 5 && (dut.f6 == 5 || dut.f6 == 7)));
        assert (exclusive == !vec_pkg::vector_fp_overlap(dut.insn_q));
        assert (dut.stream_q || dut.broadcast_q || exclusive);
        if (exclusive) assert (!dut.broadcast_pending_q && !dut.broadcast_q);
        if (st == 17) assert (dut.broadcast_q);
        if (cmp || mm) assert (!dut.mask_skip_q);
        if (st >= 4 && st <= 15) begin
          assert (!dut.broadcast_q);
          if (st >= 9 && st <= 14) assert (serial);
          if (st == 15) assert (dut.stream_q);
          if ((cmp || mm) && st != 4) assert (!dut.idx_done_q);
        end
        if (st == 1) begin
          if (ordered) assert (serial && dut.dw_d != 0);
          if (!ordered) assert (lane_shape(1, dut.lane_kind, source_a, source_b, dut.dw_d));
          if (dut.lane_kind == 2) assert (exclusive && dut.stream_q);
        end else begin
          assert (dut.ordered_sum_q == ordered);
          assert (dut.scalar_move == dut.scalar_move_d && dut.merge_op == dut.merge_op_d &&
                  dut.slide_op == dut.slide_op_d && dut.reduce_op == dut.reduce_op_d);
          if (!ordered) begin
            assert (lane_shape(1, dut.lane_kind_q, dut.lane_aw, dut.lane_bw, dut.dw));
            if (dut.lane_kind_q == 2) assert (exclusive && dut.stream_q);
          end else assert (serial);
          if (cmp || mm) assert (dut.lane_kind_q == 1 && dut.dw != 0);
        end
        if (dut.first_snapshot_q && st <= 3) assert (!dut.idx_done_q);
      end
      assert (dut.query_overlap_q == vec_pkg::vector_fp_overlap(dut.prefetch_insn_q));
      if (dut.prepare_forward_q) begin
        assert (dut.prepare_sew_q >= 2);
        assert (dut.prefetch_insn_q[31:26] inside {0, 2, 6'h24, 6'h27, [6'h28 : 6'h2f]});
        if (dut.fast_accept && !i_rst)
          assert (i_insn == dut.prefetch_insn_q && i_sew == dut.prepare_sew_q);
      end
      if (st == 15) begin
        if (dut.lane_latency != 0)
          assert (dut.order_ok_q == (dut.lane_latency >= dut.return_remaining_q));
        assert (dut.lane_ready_q == dut.lane_readies);
      end
      if (serial) begin
        assert (exclusive && !dut.stream_we_q && !dut.broadcast_pending_q);
        assert (!tags && !iter && !`L1.due && !lite2 && !lite3 && !dut.return_remaining_q);
        if (st == 11 && !dut.ordered_sum_q)
          assert ($onehot(beats));
          else assert (!beats);
      end
      if (cmp || mm) begin
        assert (exclusive && !iter && !dut.stream_we_q && !dut.broadcast_pending_q);
        assert (!beats[10:4] && !serial && !(cmp && mm));
        if (st == 0) assert (dut.lane_kind_q == 1 && dut.dw != 0);
      end
      if (!cmp)
        assert (!dut.cmp_reserved_q && !dut.cmp_prod_done_q);
        else begin
          assert (dut.cmp_prod_done_q == (st == 0));
          if (st == 0 || tags != 0) assert (dut.cmp_reserved_q);
          if (st inside {1, 2, 3} || (st == 4 && dut.idx_done_q)) assert (!dut.cmp_reserved_q);
        end
      if (!mm)
        assert (!dut.mm_active_q && !dut.mm_prod_done_q && !dut.mm_flt_q);
        else begin
          assert (!tags && !dut.return_remaining_q && dut.mm_flt_q == mm_count);
          assert (dut.mm_active_q == (st == 0 || st inside {5, 6, 7, 8, 15} ||
                (st == 4 && !dut.idx_done_q)));
          assert (dut.mm_prod_done_q == (st == 0));
          if (!dut.mm_active_q) assert (!beats);
        end
      assert (dut.iter_flight_q == iter);
      if (!iter) assert (!(saved | dut.iter_owned_q | dut.iter_front_q));
      if (iter) begin
        assert (!beats && !dut.return_remaining_q && tags != 0 && tags <= 3);
        assert (exclusive && (st == 0 || st inside {4, 5, 6, 7, 8, 15}));
        assert (dut.head_active_q == mask0 && |m0);
        assert (((mask0 | mask1 | mask2) >> 2) == 0);
        assert (dut.head_dw_q == dut.tag_dw_q[dut.tag_head_q]);
        if (tags >= 2) assert ((|m1) && dut.tag_dw_q[dut.tag_head_next] == dut.head_dw_q);
        if (tags >= 3)
          assert (complete && (|m2) && dut.tag_dw_q[dut.tag_head_next+5'd1] == dut.head_dw_q);
        assert (!(outputs & saved));
        assert (dut.stream_result == complete);
        assert (!(first & second));
        assert ((answers & ~(m0 | m1 | m2)) == 0);
        // The outgoing answer and the next instruction to a physical
        // lane may coincide only in the output and entry registers.
        assert ((busy & answers) == (entry & retiring));
        assert ((busy | (answers & ~retiring)) == (first | second));
        if (|entry) assert (entry == (tags == 3 ? m2 : tags == 2 ? m1 : m0));
        if (st != 0) begin
          assert (dut.stream_q && dut.lane_kind_q == 2 && dut.head_dw_q == dut.dw);
          assert (dut.iter_ready_q && dut.iter_owned_q == reserved);
          assert (dut.iter_front_q == (first_waits ? first : second));
          assert (dut.lane_ready_q[1:0] == (~busy | finishing));
        end
        if (dut.stream_launch) begin
          assert (dut.head_context_q == ctx && dut.head_dw_q == dut.dw);
          assert (!(dut.stream_active_q[1:0] & reserved));
          assert (!(dut.stream_active_q[1:0] & busy & ~finishing));
        end
        if (&busy) assert (`L0.width == `L1.width);
        if (st != 0) begin
          if (busy[0]) assert (`L0.width == dut.dw);
          if (busy[1]) assert (`L1.width == dut.dw);
        end
      end else if (!serial && !mm) begin
        assert (dut.return_remaining_q == latest);
        assert (tags == count);
        if (st != 0 && exclusive && !cmp && (st == 1 || dut.lane_kind_q == 2)) assert (!beats);
      end
      if (exclusive && st inside {1, 2, 3}) assert (!tags && !dut.stream_we_q);
      if (st != 0 && exclusive && !cmp && !mm && !serial && st != 1 && dut.lane_kind_q == 2)
        assert (!beats);
      cover (example && cycle == 11 && st == 15 && dut.stream_launch && !i_rst &&
             dut.lane_kind_q == 5 && dut.lane_latency == 4 &&
             dut.return_remaining_q == 4 && beats[3]);
      c_split_overlap :
      cover (!i_rst && iter && tags == 2 && (|dut.iter_done_q) && dut.stream_result && (|entry));
      c_younger_saved : cover (!i_rst && iter && !complete && (|second) && (|(second & saved)));
      c_saved_pop : cover (!i_rst && iter && complete && !outputs && (|saved));
      c_three_tags : cover (!i_rst && iter && tags == 3 && dut.stream_launch);
      c_disjoint :
      cover (!i_rst && iter && dut.stream_launch && (|busy) && !(busy & dut.stream_active_q[1:0]));
    end
  `undef CTX
  `undef L0
  `undef L1
endmodule
