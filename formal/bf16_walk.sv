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

// A registered queue head and an arbitrary successor on either input.
// Commands use real m4 descriptors, including legal narrowing and widening
// aliases. No return, completion, scheduling or data assumption is needed.
//
// With WATCH the register file holds one 32-bit word at an arbitrary place and
// the mask bits in v0. A read returns arbitrary data everywhere else, and the
// operand checks apply to the elements whose source is the watched word. The
// place is arbitrary and fixed for a trace, so the checks cover every element.
module bf16_walk #(
    parameter int VLEN = 256,
    localparam int N = VLEN / 32,
    localparam int Bits = $clog2(N),
    localparam int MaxVl = 8 * N,
    parameter bit OWNERS   = 0,
    parameter bit REG_DATA = 1,
    parameter bit WATCH    = 0
) (
    input logic clk,
    rst,
    offer,
    source_b,
    input logic [31:0] word,
    input logic [Bits+3:0] length,
    input logic [Bits+2:0] start,
    input logic [63:0] scalar,
    input logic [2:0] mode,
    // Read only with WATCH.
    input logic [4:0] any_row,
    input logic [Bits-1:0] any_word,
    input logic [3:0][VLEN-1:0] any_read
);
  typedef struct packed {
    logic [31:0] insn, rw, wr;
    logic [15:0] vl, first;
    logic [63:0] fs;
    logic [2:0] rm;
  } command_t;
  command_t candidate, head, active;
  logic past_valid = 0;
  logic pending, ready, accept, legal, refill, idle, flags_valid;
  logic [31:0] wr, rw;
  logic [4:0] flags;
  logic [3:0][4:0] addresses;
  logic [3:0][VLEN-1:0] read1, read2;
  logic we;
  logic [4:0] addr;
  logic [VLEN-1:0] data;
  logic [VLEN/8-1:0] be;
  logic [VLEN-1:0] write_mask;
  typedef logic [31:0][VLEN-1:0] image_t;
  image_t memory, updated, old;
  // The watched place, its word and the mask bits, now and at acceptance.
  logic [4:0] watch_row, row_q;
  logic [Bits-1:0] watch_word, word_place_q;
  logic [31:0] word_q, word_now, word_next, old_word;
  logic [MaxVl-1:0] mask_q, mask_next, old_mask;
  logic [3:0][VLEN-1:0] watched_read;
  wire narrow = word[31:26] == 18 && word[19:15] == 29;
  wire vv = word[31:26] == 59 && word[14:12] == 1;
  wire [4:0] d = word[11:7], a = word[24:20], b = word[19:15];
  wire [31:0] dst = (narrow ? 32'hf : 32'hff) << d;
  wire [31:0] src = (narrow ? 32'hff : 32'hf) << a;
  wire [31:0] rhs = vv ? 32'hf << b : '0;
  // The first clock is a reset, and only a legal command enters the queue.
  // Both are built into the harness, so the safety tasks have no assumption.
  // The covers assume that their driver offers only legal commands. That keeps
  // the control of a trace constant, and the search short.
  wire reset = rst || !past_valid;
  assign accept = pending && ready && !reset;
  assign refill = offer && (legal || !WATCH) && (!pending || accept) && !reset;
  always_comb begin
    legal = length <= MaxVl && mode < 5 && word[6:0] == 7'h57 &&
        ((word[31:26] == 18 && word[14:12] == 1 && (b == 13 || b == 29)) ||
         (word[31:26] == 59 && (vv || word[14:12] == 5))) &&
        !(|d[1:0]) && !(|a[1:0]) && (narrow ? !a[2] : !d[2]) &&
        (!vv || (!(|b[1:0]) && !(|(rhs & dst)))) && (word[25] || !(dst[0] || src[0] || rhs[0])) &&
        (!(|(src & dst)) || (word[31:26] == 18 && (narrow ? d == a : a == d + 4)));
    candidate = {
      word, dst | src | rhs | 32'(!word[25]), dst, 16'(length), 16'(start), scalar, mode
    };
    updated = memory;
    // Decode the row once. A separate variable part-select write for
    // each byte would cascade VLEN/8 shifts of the entire register image.
    for (int i = 0; i < VLEN / 8; i++) write_mask[8*i+:8] = {8{be[i]}};
    for (int r = 0; r < 32; r++) begin
      if (!WATCH && we && addr == 5'(r))
        updated[r] = (memory[r] & ~write_mask) | (data & write_mask);
    end
    // Free in the first clock, and then held.
    watch_row = past_valid ? row_q : any_row;
    watch_word = past_valid ? word_place_q : any_word;
    // A watched mask word starts as that part of the mask bits.
    word_now   = !past_valid && watch_row == 0 && watch_word < MaxVl / 32 ?
        mask_q[32*watch_word[Bits-3:0]+:32] : word_q;
    word_next = word_now;
    mask_next = mask_q;
    if (we && addr == watch_row)
      word_next = (word_now & ~write_mask[32*watch_word+:32]) |
          (data[32*watch_word+:32] & write_mask[32*watch_word+:32]);
    if (we && addr == 0)
      mask_next = (mask_q & ~write_mask[MaxVl-1:0]) | (data[MaxVl-1:0] & write_mask[MaxVl-1:0]);
    for (int i = 0; i < 4; i++) begin
      watched_read[i] = any_read[i];
      if (addresses[i] == 0) watched_read[i][MaxVl-1:0] = mask_q;
      if (addresses[i] == watch_row) watched_read[i][32*watch_word+:32] = word_now;
    end
  end
  always_ff @(posedge clk) begin
    past_valid <= 1;
    pending <= !reset && (refill || (pending && !accept));
    if (refill) head <= candidate;
    if (!WATCH && refill) assume (legal);
    // The physical array is unreset, reads precede same-edge writes.
    memory <= WATCH ? '0 : updated;
    word_q <= word_next;
    mask_q <= mask_next;
    row_q <= watch_row;
    word_place_q <= watch_word;
    for (int i = 0; i < 4; i++) read1[i] <= WATCH ? watched_read[i] : memory[addresses[i]];
    read2 <= read1;
    if (accept) begin
      old <= WATCH ? '0 : updated;
      old_word <= word_next;
      old_mask <= mask_next;
      active <= head;
    end
  end
  vec_fp_exec #(
      .VLEN(VLEN),
      .LANES(2),
      .VRF_REG_DATA(REG_DATA),
      .REGISTERED_HAZARD(OWNERS)
  ) dut (
      .i_clk(clk),
      .i_rst(reset),
      .i_valid(accept),
      .i_prepare(pending),
      .i_overlap(1'b1),
      .i_insn(head.insn),
      .i_sew(2'd1),
      .i_vl(head.vl),
      .i_vstart(head.first),
      .i_scalar(head.fs),
      .i_frm(head.rm),
      .i_rw_mask(head.rw),
      .i_wr_mask(head.wr),
      .i_next_a(refill && !source_b),
      .i_next_b(refill && source_b),
      .i_next_a_rw_mask(candidate.rw),
      .i_next_b_rw_mask(candidate.rw),
      .i_next_a_wr_mask(candidate.wr),
      .i_next_b_wr_mask(candidate.wr),
      .o_ready(ready),
      .o_wr_mask(wr),
      .o_rw_mask(rw),
      .o_idle(idle),
      .o_flags_valid(flags_valid),
      .o_flags(flags),
      .o_raddr(addresses),
      .i_rdata(REG_DATA ? read2 : read1),
      .o_we(we),
      .o_waddr(addr),
      .o_wdata(data),
      .o_wbe(be)
  );

  wire is_mac = active.insn[31:26] == 59;
  wire is_n = !is_mac && active.insn[19:15] == 29;
  wire is_vf = active.insn[14:12] == 5;
  wire [4:0] va = active.insn[24:20], vb = active.insn[19:15], vd = active.insn[11:7];
  logic [15:0] index;
  logic [1:0] live;
  logic [1:0][31:0] av, cv;
  logic [1:0][15:0] bv;
  logic [1:0] known_a, known_b, known_c;  // the source is watched, or every one is
  typedef struct packed {
    logic [1:0] lanes;
    logic slot;
    logic [4:0] regno;
    logic [VLEN/8-1:0] enables;
    logic [VLEN-1:0] bytes_out;
    logic [4:0] raised;
  } beat_t;
  beat_t pipe[10], launch, returned;
  logic [5:0] inflight;
  logic [1:0][5:0] debt;
  logic [4:0] front, back;
  wire walking = dut.state == 15;
  wire advance = walking && !dut.stall_beat;
  wire fire = advance && |live;
  wire write_due = |pipe[9].lanes;
  wire return_due = |pipe[8].lanes;
  wire last = index + 2 >= active.vl;
  always_comb begin
    launch = '0;
    launch.regno = vd + 5'(index >> (is_n ? Bits + 1 : Bits));
    launch.slot = dut.context_q;
    returned = pipe[8];
    for (int l = 0; l < 2; l++) begin
      logic [15:0] i;
      logic [Bits+1:0] offset;
      i = index + 16'(l);
      offset = is_n ? (Bits + 2)'(i << 1) : (Bits + 2)'(i << 2);
      live[l] = i >= active.first && i < active.vl &&
          (active.insn[25] || (WATCH ? old_mask[i%MaxVl] : old[0][i]));
      known_a[l] = !WATCH || (is_n ? watch_row == va + 5'(i / N) && watch_word == Bits'(i % N) :
                                     watch_row == va + 5'(i / (2*N)) &&
                                     watch_word == Bits'(i % (2*N) / 2));
      known_b[l] = !WATCH || is_vf ||
          (watch_row == vb + 5'(i / (2*N)) && watch_word == Bits'(i % (2*N) / 2));
      known_c[l] = !WATCH || (watch_row == vd + 5'(i / N) && watch_word == Bits'(i % N));
      if (WATCH) begin
        av[l] = is_n ? old_word : {16'd0, old_word[16*(i%2)+:16]};
        bv[l] = old_word[16*(i%2)+:16];
        cv[l] = old_word;
      end else begin
        av[l] = is_n ? old[int'(va)+i/N][32*(i%N)+:32] :
                       {16'd0, old[int'(va)+i/(2*N)][16*(i%(2*N))+:16]};
        bv[l] = old[int'(vb)+i/(2*N)][16*(i%(2*N))+:16];
        cv[l] = old[int'(vd)+i/N][32*(i%N)+:32];
      end
      if (is_vf) bv[l] = (&active.fs[63:16]) ? active.fs[15:0] : 16'h7fc0;
      launch.lanes[l] = advance && live[l];
      if (launch.lanes[l]) launch.enables |= (VLEN / 8)'(is_n ? 3 : 15) << offset;
      if (pipe[8].lanes[l]) returned.raised |= dut.lane_exceptions[l];
    end
    // The arithmetic proofs check the data at return. Independently
    // reconstruct the byte order by scattering enabled bytes into W0.
    begin
      logic [5:0] first_byte;
      logic half, lane;
      // Two or four bytes for each element.
      half = $countones(pipe[8].enables) == (pipe[8].lanes == 3 ? 4 : 2);
      first_byte = 0;
      lane = 1'b0;
      for (int k = VLEN / 8 - 1; k >= 0; k--) if (pipe[8].enables[k]) first_byte = 6'(k);
      if (!pipe[8].lanes[0]) first_byte -= half ? 6'd2 : 6'd4;
      for (int k = 0; k < VLEN / 8; k++)
      if (pipe[8].enables[k]) begin
        lane = 6'(k) - first_byte >= (half ? 6'd2 : 6'd4);
        returned.bytes_out[8*k+:8] = half ? dut.lane_results[lane][8*(k%2)+:8] :
                                            dut.lane_results[lane][8*(k%4)+:8];
      end
    end
    inflight = 0;
    debt = '0;
    for (int t = 0; t < 10; t++)
    if (|pipe[t].lanes) begin
      if (t < 9) inflight++;
      debt[pipe[t].slot] = debt[pipe[t].slot] + 1'b1;
    end
  end
  always_ff @(posedge clk) begin
    if (accept) index <= head.first & 16'hfffe;
    else if (advance) index <= index + 2;
    if (reset) begin
      front <= 0;
      back  <= 0;
      for (int t = 0; t < 10; t++) pipe[t] <= '0;
    end else begin
      if (fire) back <= back + 1'b1;
      if (return_due) front <= front + 1'b1;
      pipe[0] <= launch;
      for (int t = 1; t < 10; t++) pipe[t] <= t == 9 ? returned : pipe[t-1];
    end
    if (past_valid) begin
      assert (dut.tag_count_q == inflight && dut.tag_head_q == front && dut.tag_tail_q == back);
      assert (dut.lane_launch == launch.lanes && dut.lane_returns == pipe[8].lanes);
      assert (dut.reserve_write == fire && dut.stream_result == return_due);
      assert (we == write_due);
      if (return_due) begin
        assert (dut.tag_active_q[front] == pipe[8].lanes);
        assert (dut.tag_context_q[front] == pipe[8].slot);
        assert (dut.head_active_q == pipe[8].lanes && dut.head_context_q == pipe[8].slot);
        assert (dut.beat_flags == returned.raised);
      end
      if (we) begin
        assert (addr == pipe[9].regno && be == pipe[9].enables);
        assert (dut.stream_context_q == pipe[9].slot && wr[addr]);
        for (int k = 0; k < VLEN / 8; k++)
        if (be[k]) assert (data[8*k+:8] == pipe[9].bytes_out[8*k+:8]);
      end
      if (walking) begin
        assert (dut.beat_idx == index && dut.stream_active_q == live && dut.stream_step == advance);
        assert (dut.lane_latency == 9 && dut.lane_rm_q == active.rm && dut.dw == (is_n ? 1 : 2));
        assert (dut.aw == (is_n ? 2 : 1) && dut.bw == 1 && dut.lane_bw == (is_mac ? 2 : 1));
        assert (dut.lane_aw == (is_mac || is_n ? 2 : 1) && dut.lane_op_q == 4'(is_n));
        assert (dut.lane_kind_q == (is_mac ? 0 : 7) && dut.expand_q == is_mac);
        assert (!(dut.lane_neg_prod_q || dut.lane_neg_add_q || dut.swap_ab_q || dut.dest_a_q));
        for (int l = 0; l < 2; l++)
        if (live[l]) begin
          if (known_a[l])
            assert (dut.stream_a[l] == (is_mac ? {32'd0, av[l][15:0], 16'd0} : 64'(av[l])));
          if (is_mac && known_b[l]) assert (dut.stream_b[l] == {32'd0, bv[l], 16'd0});
          if (is_mac && known_c[l]) assert (dut.stream_c_q[l] == 64'(cv[l]));
        end
      end
      if (dut.producer_finish) assert ((advance && last) || active.first >= active.vl);
      if (accept) assert (!dut.prefetch_ready && !dut.incoming_forward);
      if (!$past(reset)) begin
        if ($past(walking && dut.stall_beat))
          assert (walking && $stable(
              dut.regs_q
          ) && $stable(
              dut.stream_a_q
          ) && $stable(
              dut.stream_b_q
          ) && $stable(
              dut.stream_c_q
          ) && $stable(
              index
          ));
        if ($past(dut.bf_roll_take)) assert (walking && index[Bits-1:0] == N - 2);
        if ($past(dut.bf_roll_swap && !dut.bf_roll_take))
          assert (walking && index[Bits-1:0] == N - 2 &&
                  !dut.bf_roll_installed_q && !dut.bf_roll_q);
        if ($past(advance && !last && index[Bits-1:0] == N - 2))
          assert (walking == $past(dut.bf_roll_installed_q));
      end
      cover (fire && live == 2 && active.first == 7);
      cover (fire && live == 1 && last);
      cover (dut.producer_finish && active.first == active.vl);
      cover (dut.producer_finish && active.vl == MaxVl && is_n && va == vd);
      cover (dut.producer_finish && active.vl == MaxVl && !is_mac && va == vd + 4);
      cover (fire && back == 31 && return_due);
      cover (reset && return_due && we);
      if (riscv_pkg::VectorBf16Rolling && REG_DATA) begin
`ifdef BF16_WALK_STRESS
        cover (dut.bf_roll_take && $past(walking && dut.stall_beat));
        cover (dut.bf_roll_swap && !dut.bf_roll_take);
`else
        if (dut.bf_roll_swap) assert (dut.bf_roll_take);
`endif
        cover (dut.bf_roll_take && index == 7 * N - 4 && is_mac && is_vf);
      end
    end
  end

  // Keep reservations until the last physical write. An allocation may
  // replace the completing slot on that same edge, including a flag pulse.
  logic [1:0] occupied, finished;
  logic [1:0][4:0] accrued;
  logic [1:0][31:0] reads, writes;
  logic oldest, tail, completion, done_q, id_q;
  logic [4:0] done_flags;
  // For the flag witness, require the first scalar MAC to start with
  // v8[0] = 1 and v0[0] = 0. The signaling NaN in the scalar operand
  // must raise NV on its own. This is a cover goal, never an assumption
  // on the initial register file or on the watched-word proofs.
  logic flag_operands;
  if (OWNERS && !WATCH) begin : g_flag_operands
    always_ff @(posedge clk)
      if (!past_valid)
        flag_operands <= memory[8][15:0] == 16'h3f80 && memory[0][31:0] == 0;
  end else begin : g_free_operands
    assign flag_operands = 1'b1;
  end
  logic [31:0] expected_rw, expected_wr;
  logic blocked, empty_end;
  assign empty_end = dut.state == 4 && active.first >= active.vl;
  wire end_of_command = empty_end || (advance && last);
  always_comb begin
    completion = occupied[oldest] &&
        (finished[oldest] || (end_of_command && oldest == dut.context_q)) &&
        !(fire && oldest == dut.context_q) &&
        (debt[oldest] == 0 || (debt[oldest] == 1 && write_due && pipe[9].slot == oldest));
    expected_rw = 0;
    expected_wr = 0;
    blocked = 0;
    for (int k = 0; k < 2; k++)
    if (occupied[k]) begin
      expected_rw |= (vec_pkg::FpSumUnit && finished[k]) ? writes[k] : reads[k];
      expected_wr |= writes[k];
      if (!(completion && oldest == 1'(k)))
        blocked |= tail == 1'(k) || |(head.rw & writes[k]) ||
            (!vec_pkg::FpSumUnit && |(head.wr & reads[k]));
    end
  end
  always_ff @(posedge clk) begin
    if (reset) begin
      occupied <= 0;
      finished <= 0;
      oldest <= 0;
      tail <= 0;
      done_q <= 0;
      done_flags <= 0;
    end else begin
      done_q <= completion;
      id_q <= oldest;
      done_flags <= completion ? accrued[oldest] : 0;
      if (return_due) accrued[pipe[8].slot] <= accrued[pipe[8].slot] | returned.raised;
      if (end_of_command) finished[dut.context_q] <= 1;
      if (completion) begin
        occupied[oldest] <= 0;
        oldest <= !oldest;
      end
      if (accept) begin
        occupied[tail] <= 1;
        finished[tail] <= 0;
        accrued[tail] <= 0;
        reads[tail] <= head.rw;
        writes[tail] <= head.wr;
        tail <= !tail;
      end
    end
    if (past_valid) begin
      assert (dut.u_contexts.valid_q == occupied && dut.context_id == tail);
      assert (dut.producer_finish == end_of_command);
      assert (wr == expected_wr && rw == expected_rw);
      assert (dut.context_done == done_q && flags_valid == (|done_flags));
      if (done_q) assert (dut.context_done_id == id_q && flags == done_flags);
      assert (idle == (!(|occupied) && !(|done_flags)));
      assert (!accept || !blocked);
      if (OWNERS && pending && dut.state == 0) assert (ready == !blocked);
      for (int k = 0; k < 2; k++) begin
        if (occupied[k]) begin
          assert (dut.u_contexts.pending_q[k] == debt[k]);
          assert (dut.u_contexts.flags_q[k] == accrued[k]);
        end else assert (debt[k] == 0);
      end
      if (OWNERS) begin
        cover (&occupied && completion && accept && we && !reset);
        cover (flags_valid && &occupied && !idle && flag_operands && (WATCH || flags == 5'b10000));
        cover (pending && blocked && dut.state == 0 && |(head.wr & rw));
        cover (accept && refill && source_b && we && !reset);
        cover (fire && back == 0 && front != 0);
      end
    end
  end

  if (WATCH) begin : g_state
    `include "bf16_walk_state.svh"
  end
endmodule

// Reachability driver only. Use the same queue, arbitrary initial VRF,
// two lanes, control inputs and cover statements as the safety harness.
// The solver can offer either alias, or disjoint scalar MACs whose
// signaling NaN raises flags. Short commands exercise recycling while
// full groups let the tag pointers wrap.
module bf16_walk_cover #(
    parameter int VLEN = 256,
    localparam int N = VLEN / 32,
    localparam int Bits = $clog2(N),
    localparam int MaxVl = 8 * N,
    parameter bit OWNERS = 0,
    parameter bit REG_DATA = 1
) (
    input logic clk,
    reset_in_flight,
    input logic [2:0] scenario
);
  logic [7:0] cycle = 0;
  logic rst, offer;
  logic [2:0] choice;
  always_ff @(posedge clk) cycle <= cycle + 1'b1;

  if (OWNERS) begin : g_owners
    // Recycle the first slot on W0. The second MAC is disjoint, but
    // the third needs the first destination. It starts at element 7
    // and leaves an empty command waiting behind it. With no stalls
    // the launches are on cycles 6, 11 and 24, with W0 on cycle 16.
    // A late command stays queued until acceptance or reset.
    localparam int Restart = 33;
    localparam int LastBeat = Restart + 5 + MaxVl / 2 +
        (riscv_pkg::VectorBf16Rolling && REG_DATA ? 0 : 28);
`ifdef BF16_WALK_STRESS
    // The two stress inputs are free every cycle in the safety model.
    // For witnesses, offer stall and token loss independently at the
    // first swap. A stall can retry on the next cycle. With neither
    // selected the same driver can still fill the ring without a gap.
    (* keep *)wire stall_input = cycle == Restart + 4 + N / 2 && scenario[0];
    (* keep *)wire drop_input = cycle == Restart + 4 + N / 2 && scenario[1];
`endif
    always_comb begin
      rst = cycle == 0 || cycle == Restart || cycle == LastBeat + 9;
      offer = cycle == 1 || cycle == 2 || cycle == 8 || cycle == 16 ||
          cycle == Restart + 1 || cycle == LastBeat;
      case (cycle)
        1: choice = 3;
        2: choice = 4;
        8: choice = 6;
        16: choice = 5;
        // Start a fresh tag ring. Either alias or a scalar MAC fills
        // it with a full group. Offer a disjoint successor on the earliest
        // final beat so its launch precedes the last return. Reset
        // when the last group's returns and writes overlap.
        Restart + 1: choice = scenario < 2 ? scenario : 3'd2;
        default: choice = 4;
      endcase
    end
  end else begin : g_walk
    logic [2:0] first;
    always_ff @(posedge clk) if (cycle == 0) first <= scenario;
    assign choice = first;
    // Offer reset at the write and return overlap, one cycle earlier
    // without the second VRF register.
    assign rst = cycle == 0 || (reset_in_flight && (cycle == 18 || (!REG_DATA && cycle == 17)));
    assign offer = cycle == 1;
  end
  logic [31:0] word;
  logic [Bits+3:0] length;
  always_comb begin
    case (choice)
      0: word = 32'h4a469057;  // widen v4 into v0-v7
      1: word = 32'h4a8e9457;  // narrow v8-v15 into v8
      2, 3: word = 32'hee805057;  // accumulate v8 into v0-v7
      6: word = OWNERS ? 32'hee805057 : 32'hef805857;
      default: word = 32'hef805857;  // accumulate v24 into v16-v23
    endcase
    case (choice)
      3, 4: length = 1;
      5: length = 0;
      6: length = 8;
      default: length = MaxVl;
    endcase
  end
  bf16_walk #(
      .VLEN(VLEN),
      .OWNERS(OWNERS),
      .REG_DATA(REG_DATA)
  ) walk (
      .clk(clk),
      .rst(rst),
      .offer(offer),
      .source_b(1'b1),
      .word(word),
      .length(length),
      .start((Bits + 3)'(choice == 6 ? 7 : 0)),
      .scalar(64'hffffffffffff7f81),
      .mode(3'd0),
      .any_row('0),
      .any_word('0),
      .any_read('0)
  );
endmodule
