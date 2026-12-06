/*
 *    Copyright 2026 John Goodacre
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
 * Coalescing post-commit write buffer between the store queue's registered
 * write port and the data-memory router (see README.md, "Write buffer").
 *
 * The buffer extends the SQ's committed tail: its stores are committed and
 * not yet written to the L1D, and it holds no coherence permission. A cached
 * plain store or a cached cbo.zero from the SQ is absorbed and acknowledged on
 * the next cycle, as the L1D acknowledges a write. Each entry is one 32-byte
 * L1D sector (a zero entry: one 64-byte block); a plain store merges into the
 * youngest entry when it is unsealed and of the same sector, otherwise it
 * allocates at the tail, so entries stay in program order. The head entry
 * drains one dword per write, with the L1D's store credit, at most two writes
 * outstanding, and a zero entry alone. Loads win the port: the head yields
 * for one cycle after a staged load found the port busy, unless the buffer is
 * nearly full, its head has waited AGE_MAX cycles or a load waits on it.
 *
 * Every other SQ write (SC, uncached, MMIO, Svpbmt NC/IO) passes through to
 * the router. The SQ launches those only with o_sq_store_pending low, which
 * covers every valid entry, so a pass-through write never meets a drain and
 * every ordering rule that waits for the committed stores waits for the
 * buffer as well.
 *
 * Loads: the buffer answers the LQ's sq_check beside the SQ, registered. A
 * plain entry conflicts with a load of its dword (any byte), a zero entry
 * with every load of its block; the newest conflicting entry forwards when
 * it is plain and covers the load's bytes, otherwise the load waits.
 */
module store_wbuf #(
    parameter int unsigned DEPTH = riscv_pkg::StoreWbufDepth,
    // The youngest entry stays open for merging until it has been idle for
    // GATHER cycles (or another entry is behind it).
    parameter int unsigned GATHER = 4,
    // A head that has waited AGE_MAX cycles drains ahead of loads.
    parameter int unsigned AGE_MAX = 16
) (
    input logic i_clk,
    input logic i_rst_n,

    // The store queue's registered write port.
    input logic                                        i_sq_write_en,
    input logic                 [riscv_pkg::XLEN-1:0]  i_sq_write_addr,
    input logic                 [riscv_pkg::MemDataBits-1:0] i_sq_write_data,
    input logic                 [riscv_pkg::MemStrbBits-1:0] i_sq_write_byte_en,
    input riscv_pkg::mem_size_e                        i_sq_write_size,
    input logic                                        i_sq_write_buffered,
    input logic                                        i_sq_write_is_mmio,
    input logic                                        i_sq_write_is_cached,
    input logic                                        i_sq_write_sc,
    input logic                                        i_sq_write_zero,
    input logic                                        i_sq_write_more,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_sq_write_tag,
    output logic                                       o_sq_write_done,
    output logic                                       o_sq_write_error,
    // The SQ's cached-write credit and its pending-store status.
    output logic                                       o_sq_store_ready,
    output logic                                       o_sq_store_pending,

    // The L1D's credit and pending records.
    input logic i_l1d_store_ready,
    input logic i_l1d_store_pending,

    // The router-facing write port: a buffer drain or a pass-through write.
    output logic                                        o_write_en,
    output logic                 [riscv_pkg::XLEN-1:0]  o_write_addr,
    output logic                 [riscv_pkg::MemDataBits-1:0] o_write_data,
    output logic                 [riscv_pkg::MemStrbBits-1:0] o_write_byte_en,
    output riscv_pkg::mem_size_e                        o_write_size,
    output logic                                        o_write_buffered,
    output logic                                        o_write_is_mmio,
    output logic                                        o_write_is_cached,
    output logic                                        o_write_sc,
    output logic                                        o_write_zero,
    output logic                                        o_write_more,
    output logic                                        o_next_same,
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_write_tag,
    input  logic                                        i_write_done,
    input  logic                                        i_write_error,

    // The LQ's store-to-load check (same capture as the SQ's).
    input  logic                                 i_check_capture_valid,
    input  logic                 [riscv_pkg::XLEN-1:0] i_check_addr,
    input  riscv_pkg::mem_size_e                 i_check_size,
    output riscv_pkg::sq_forward_result_t        o_forward,
    // A staged load found the port busy this cycle.
    input  logic                                 i_lq_launch_blocked,

    output logic                         o_empty,
    output logic [$clog2(DEPTH+1)-1:0]   o_count,
    // A drain write is on the router port this cycle.
    output logic                         o_drain_write
);

  localparam int unsigned XLEN = riscv_pkg::XLEN;
  localparam int unsigned FLEN = riscv_pkg::FLEN;
  localparam int unsigned IdxW = $clog2(DEPTH);
  localparam int unsigned CntW = $clog2(DEPTH + 1);
  localparam int unsigned SecW = XLEN - 5;
  localparam int unsigned AgeW = $clog2(AGE_MAX + 1);
  localparam int unsigned IdleW = $clog2(GATHER + 1);

  if (DEPTH < 2 || (DEPTH & (DEPTH - 1)) != 0) begin : gen_depth_check
    $error("store_wbuf: DEPTH must be a power of two of at least 2");
  end

  // ===========================================================================
  // Entry state
  // ===========================================================================
  logic [DEPTH-1:0] v_q, zero_q, sealed_q;
  logic [SecW-1:0] sec_q[DEPTH];
  logic [3:0][63:0] data_q[DEPTH];
  logic [3:0][7:0] mask_q[DEPTH];
  // Dwords not yet written to the L1D (a zero entry uses bit 0).
  logic [3:0] pend_q[DEPTH];
  logic [DEPTH-1:0] buffered_q;

  logic [IdxW-1:0] head_q, dptr_q;
  logic [CntW-1:0] count_q;
  wire [IdxW-1:0] tail = head_q + IdxW'(count_q);
  wire [IdxW-1:0] yng = tail - IdxW'(1);

  assign o_empty = ~|v_q;
  assign o_count = count_q;

  // ===========================================================================
  // Absorb, merge, pass-through
  // ===========================================================================
  logic absorb, pass, merge, alloc;
  logic urgent, drain_now, dptr_is_yng;
  assign absorb = i_sq_write_en && i_sq_write_is_cached && !i_sq_write_sc && !i_sq_write_is_mmio;
  assign pass = i_sq_write_en && !absorb;
  assign dptr_is_yng = count_q != '0 && dptr_q == yng;
  // A forced drain may seal the youngest entry this cycle, so a store then
  // allocates instead of merging; every term is registered.
  assign merge = absorb && !i_sq_write_zero && count_q != '0 && !zero_q[yng] && !sealed_q[yng] &&
      !(dptr_is_yng && drain_now) && sec_q[yng] == i_sq_write_addr[XLEN-1:5];
  assign alloc = absorb && !merge;

  wire [1:0] sq_dw = i_sq_write_addr[4:3];

  // ===========================================================================
  // Drain decision (registered write next cycle)
  // ===========================================================================
  logic [1:0] inflight_q;  // drain writes decided and not yet done (0..2)
  logic [1:0] last_fifo_q;  // last-write flag per outstanding drain, oldest in bit 0
  logic zero_inflight_q;
  logic [2:0] pt_inflight_q;  // pass-through writes on the bus or awaiting done
  logic lq_blocked_q, fwd_wait_q;
  logic [AgeW-1:0] head_wait_q;
  logic [IdleW-1:0] idle_q;
  logic dr_en_q;
  logic absorb_done_q;

  wire own_done = i_write_done && inflight_q != 2'd0;
  wire pt_done = i_write_done && inflight_q == 2'd0;

  wire d_avail = v_q[dptr_q] && pend_q[dptr_q] != 4'd0;
  wire d_zero = zero_q[dptr_q];
  // Forced: the drain entry has waited AGE_MAX cycles or a load waits on the
  // buffer; it then drains even the youngest entry, ahead of merging stores.
  // Urgent: forced, or the buffer is nearly full; either overrides yielding.
  assign drain_now = head_wait_q >= AgeW'(AGE_MAX) || fwd_wait_q;
  assign urgent = count_q >= CntW'(DEPTH - 1) || drain_now;
  wire open_youngest = dptr_is_yng && !sealed_q[dptr_q] && !d_zero &&
      idle_q < IdleW'(GATHER) && !drain_now;
  wire eligible = d_avail && !open_youngest && !(dptr_is_yng && absorb && !drain_now);
  wire yield = lq_blocked_q && !urgent;
  wire [1:0] inflight_after_done = inflight_q - {1'b0, own_done};
  wire room = inflight_after_done < 2'd2;
  wire zero_ok = d_zero ? (inflight_q == 2'd0) : 1'b1;
  wire fire = eligible && !yield && i_l1d_store_ready && room && zero_ok && !zero_inflight_q &&
      !pass && pt_inflight_q == 3'd0;

  // Lowest pending dword of the drain entry.
  logic [1:0] fire_dw;
  always_comb begin
    fire_dw = 2'd0;
    for (int d = 3; d >= 0; d--) if (pend_q[dptr_q][d]) fire_dw = 2'(d);
  end
  wire [3:0] pend_after = pend_q[dptr_q] & ~(4'b1 << fire_dw);
  wire fire_last = d_zero || pend_after == 4'd0;
  wire [IdxW-1:0] dnext = dptr_q + IdxW'(1);
  wire more_behind = dnext != tail && v_q[dnext] && !zero_q[dnext];

  // ===========================================================================
  // Sequential state
  // ===========================================================================
  logic [XLEN-1:0] dr_addr_q;
  logic [63:0] dr_data_q;
  logic [7:0] dr_strb_q;
  logic dr_zero_q, dr_more_q, dr_buffered_q, nsame_q;

  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      v_q <= '0;
      zero_q <= '0;
      sealed_q <= '0;
      head_q <= '0;
      dptr_q <= '0;
      count_q <= '0;
      inflight_q <= '0;
      last_fifo_q <= '0;
      zero_inflight_q <= 1'b0;
      pt_inflight_q <= '0;
      lq_blocked_q <= 1'b0;
      head_wait_q <= '0;
      idle_q <= '0;
      dr_en_q <= 1'b0;
      nsame_q <= 1'b0;
      absorb_done_q <= 1'b0;
      for (int i = 0; i < DEPTH; i++) pend_q[i] <= '0;
    end else begin
      lq_blocked_q <= i_lq_launch_blocked;
      absorb_done_q <= absorb;
      dr_en_q <= fire;
      if (absorb) idle_q <= '0;
      else if (idle_q != IdleW'(GATHER)) idle_q <= idle_q + IdleW'(1);
      if (!d_avail || fire) head_wait_q <= '0;
      else if (head_wait_q != AgeW'(AGE_MAX)) head_wait_q <= head_wait_q + AgeW'(1);
      pt_inflight_q <= pt_inflight_q + {2'b0, pass} - {2'b0, pt_done};

      // Drain: seal, clear the dword's pending bit, advance the cursor.
      if (fire) begin
        sealed_q[dptr_q] <= 1'b1;
        pend_q[dptr_q] <= d_zero ? 4'd0 : pend_after;
        if (fire_last) dptr_q <= dnext;
        nsame_q <= !d_zero && !fire_last;
        if (d_zero) zero_inflight_q <= 1'b1;
      end
      // Outstanding drains: push the last flag on fire, pop on done.
      unique case ({fire, own_done})
        2'b10: begin
          last_fifo_q[inflight_q[0]] <= fire_last;
          inflight_q <= inflight_q + 2'd1;
        end
        2'b01: begin
          last_fifo_q <= {1'b0, last_fifo_q[1]};
          inflight_q <= inflight_q - 2'd1;
        end
        2'b11: begin
          // One pops from bit 0, one pushes behind the remaining one.
          if (inflight_q == 2'd1) last_fifo_q[0] <= fire_last;
          else last_fifo_q <= {fire_last, last_fifo_q[1]};
        end
        default: ;
      endcase

      // Free the head on its last write's done.
      if (own_done && last_fifo_q[0]) begin
        v_q[head_q] <= 1'b0;
        head_q <= head_q + IdxW'(1);
        if (zero_q[head_q]) zero_inflight_q <= 1'b0;
      end
      count_q <= count_q + CntW'(alloc) - CntW'(own_done && last_fifo_q[0]);

      // Absorb: allocate at the tail or merge into the youngest entry.
      if (alloc) begin
        v_q[tail] <= 1'b1;
        zero_q[tail] <= i_sq_write_zero;
        sealed_q[tail] <= 1'b0;
        pend_q[tail] <= i_sq_write_zero ? 4'b0001 : (4'b1 << sq_dw);
      end else if (merge) begin
        pend_q[yng][sq_dw] <= 1'b1;
      end
    end
  end

  // Payload (no reset; read only under valid masks).
  always_ff @(posedge i_clk) begin
    if (alloc) begin
      sec_q[tail] <= i_sq_write_addr[XLEN-1:5];
      buffered_q[tail] <= i_sq_write_buffered;
      for (int d = 0; d < 4; d++) mask_q[tail][d] <= '0;
      mask_q[tail][sq_dw] <= i_sq_write_zero ? 8'h00 : i_sq_write_byte_en;
      data_q[tail][sq_dw] <= i_sq_write_data;
    end else if (merge) begin
      mask_q[yng][sq_dw] <= mask_q[yng][sq_dw] | i_sq_write_byte_en;
      for (int b = 0; b < 8; b++)
        if (i_sq_write_byte_en[b]) data_q[yng][sq_dw][b*8+:8] <= i_sq_write_data[b*8+:8];
    end
    if (fire) begin
      dr_addr_q <= d_zero ? {sec_q[dptr_q], 5'b0} : {sec_q[dptr_q], fire_dw, 3'b000};
      dr_data_q <= d_zero ? 64'd0 : data_q[dptr_q][fire_dw];
      dr_strb_q <= d_zero ? 8'hff : mask_q[dptr_q][fire_dw];
      dr_zero_q <= d_zero;
      dr_more_q <= !d_zero && (!fire_last || more_behind);
      dr_buffered_q <= buffered_q[dptr_q];
    end
  end

  // ===========================================================================
  // Router port, SQ handshake
  // ===========================================================================
  assign o_drain_write = dr_en_q;
  assign o_write_en = dr_en_q || pass;
  assign o_write_addr = dr_en_q ? dr_addr_q : i_sq_write_addr;
  assign o_write_data = dr_en_q ? dr_data_q : i_sq_write_data;
  assign o_write_byte_en = dr_en_q ? dr_strb_q : i_sq_write_byte_en;
  assign o_write_size = dr_en_q ? riscv_pkg::MEM_SIZE_DOUBLE : i_sq_write_size;
  assign o_write_buffered = dr_en_q ? dr_buffered_q : i_sq_write_buffered;
  assign o_write_is_mmio = dr_en_q ? 1'b0 : i_sq_write_is_mmio;
  assign o_write_is_cached = dr_en_q ? 1'b1 : i_sq_write_is_cached;
  assign o_write_sc = dr_en_q ? 1'b0 : i_sq_write_sc;
  assign o_write_zero = dr_en_q ? dr_zero_q : i_sq_write_zero;
  assign o_write_more = dr_en_q ? dr_more_q : i_sq_write_more;
  assign o_write_tag = dr_en_q ? '0 : i_sq_write_tag;
  assign o_next_same = nsame_q;

  // Pass-through completions go to the SQ (absorbed writes complete above).
  assign o_sq_write_error = i_write_error && inflight_q == 2'd0;
  wire unused_drain_error = i_write_error && inflight_q != 2'd0;
  // Room for the next cycle's write, counting the absorbed write on the SQ
  // bus now (a write that merges still reserves an entry).
  assign o_sq_store_ready = (count_q + CntW'(absorb)) < CntW'(DEPTH);
  assign o_sq_store_pending = i_l1d_store_pending || |v_q;

  // ===========================================================================
  // Store-to-load check
  // ===========================================================================
  wire [7:0] ld_mask = riscv_pkg::mem_strobe_for(2'(i_check_size), i_check_addr[2:0]);
  wire [1:0] ld_dw = i_check_addr[4:3];
  logic [DEPTH-1:0] conf, cover_load;
  logic [IdxW-1:0] age[DEPTH];
  always_comb begin
    for (int i = 0; i < DEPTH; i++) begin
      logic plain_hit, zero_hit;
      plain_hit = v_q[i] && !zero_q[i] && sec_q[i] == i_check_addr[XLEN-1:5] &&
          |mask_q[i][ld_dw];
      zero_hit = v_q[i] && zero_q[i] && sec_q[i][SecW-1:1] == i_check_addr[XLEN-1:6];
      conf[i] = plain_hit || zero_hit;
      cover_load[i] = plain_hit && (mask_q[i][ld_dw] & ld_mask) == ld_mask;
      age[i] = IdxW'(i) - head_q;
    end
  end
  logic found;
  logic [IdxW-1:0] win, win_age;
  always_comb begin
    found = 1'b0;
    win = '0;
    win_age = '0;
    for (int i = 0; i < DEPTH; i++)
      if (conf[i] && (!found || age[i] >= win_age)) begin
        found = 1'b1;
        win = IdxW'(i);
        win_age = age[i];
      end
  end
  logic [63:0] fwd_data_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      o_forward.match <= 1'b0;
      o_forward.can_forward <= 1'b0;
      fwd_wait_q <= 1'b0;
    end else begin
      o_forward.match <= i_check_capture_valid && found;
      o_forward.can_forward <= i_check_capture_valid && found && cover_load[win];
      fwd_wait_q <= i_check_capture_valid && found && !cover_load[win];
    end
    if (i_check_capture_valid) fwd_data_q <= data_q[win][ld_dw];
  end
  assign o_forward.data = FLEN'(fwd_data_q);

  // The SQ sees the absorbed write's done (registered) or a pass-through
  // done from the router. They never coincide: a pass-through write launches
  // only with the buffer and the SQ's write pipeline empty.
  assign o_sq_write_done = absorb_done_q || pt_done;

`ifndef SYNTHESIS
`ifndef FORMAL
  logic sim_armed_q;
  always_ff @(posedge i_clk) sim_armed_q <= i_rst_n;
  always @(posedge i_clk)
    if (sim_armed_q === 1'b1 && i_rst_n) begin
      if (pass)
        p_pass_alone :
        assert (o_empty && !dr_en_q && inflight_q == 2'd0)
        else $error("store_wbuf: pass-through write beside buffered stores");
      if (absorb)
        p_absorb_room :
        assert (count_q < CntW'(DEPTH) || merge)
        else $error("store_wbuf: absorbed write without room");
      if (unused_drain_error)
        p_drain_no_error : assert (1'b0) else $error("store_wbuf: error on a buffered write");
      if (i_write_done && inflight_q == 2'd0)
        p_pass_done_owned :
        assert (pt_inflight_q != 3'd0)
        else $error("store_wbuf: write done with nothing outstanding");
      if (absorb_done_q) p_done_exclusive : assert (!pt_done);
    end
`endif
`endif

endmodule
