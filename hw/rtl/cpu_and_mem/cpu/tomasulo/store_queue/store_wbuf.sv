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
 * plain store or a cached cbo.zero gets an SQ acknowledgement one cycle
 * after absorption. A zero remains pending in the buffer until the L1D
 * allocates the twin record and acknowledges the drain.
 * Each entry holds one 32-byte L1D sector or one 64-byte zero block.
 * A plain store merges into the youngest entry when that entry is unsealed
 * and in the same sector. Otherwise the store allocates at the tail, so
 * entries stay in program order. The head entry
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
 * plain entry conflicts with a load when it holds one of the load's bytes, a
 * zero entry with every load of its block; the newest conflicting entry
 * forwards when it is plain and covers the load's bytes, otherwise the load
 * waits. A load of other bytes of a buffered dword can hit the L0 or read the
 * L1D, whose beat can hold old neighboring bytes. o_fill_veto reports, for the
 * check address and without a register, that an entry or the write being
 * absorbed holds any byte of that dword (or zeroes its block). The LQ then
 * keeps the beat of a read launched in that cycle out of its L0.
 *
 * The LQ skips that check for a load whose beat neither the SQ nor the buffer
 * holds. o_exclude_present_a and o_exclude_present_b are registered sets of
 * the buffered beats, and o_exclude_block vetoes the shortcut while a zero
 * block is held. In the cycle after a write is absorbed the sets do not show
 * it yet, but the SQ still holds the store and names its beat.
 *
 * RVY: each entry has a capability lane per 16-byte granule of its sector.
 * A capability store fills both dwords of its granule and sets the lane
 * with the tag to store; a scalar store into the granule clears the lane,
 * so the granule drains as plain dwords, whose writes clear its tag in
 * memory. A granule with its lane set drains as one capability write (both
 * dwords and the tag, as the SQ writes a capability store). A capability
 * load conflicts with an entry holding any byte of its granule and forwards
 * only from a set lane; a scalar load forwards bytes as above. For a
 * capability load, and for a capability store being absorbed, o_fill_veto
 * covers the granule.
 */
module store_wbuf #(
    parameter int unsigned DEPTH = riscv_pkg::StoreWbufDepth,
    // The youngest entry stays open for GATHER idle cycles, plus one for
    // a repeated byte address, or until a younger entry arrives.
    // With GATHER=1, vec_perf_bench_v128's memcpy_256 took 161 cycles
    // in vector code and 159 in scalar code. Keep the measured default.
    parameter int unsigned GATHER = 4,
    // A head that has waited AGE_MAX cycles drains ahead of loads.
    parameter int unsigned AGE_MAX = 16,
    // The LQ L0's lowest tag bit (3 + log2 of its depth), whose three bits
    // fold into o_drain_index_lo (store_queue L0_HASH_LSB).
    parameter int unsigned L0_HASH_LSB = 3 + $clog2(riscv_pkg::NormalLqL0Depth)
) (
    input logic i_clk,
    input logic i_rst_n,
    // A retired fence separates independent store streams.
    input logic i_fence,

    // The store queue's registered write port.
    input  logic                                                        i_sq_write_en,
    input  logic                 [                 riscv_pkg::XLEN-1:0] i_sq_write_addr,
    input  logic                 [          riscv_pkg::MemDataBits-1:0] i_sq_write_data,
    input  logic                 [          riscv_pkg::MemStrbBits-1:0] i_sq_write_byte_en,
    input  riscv_pkg::mem_size_e                                        i_sq_write_size,
    input  logic                                                        i_sq_write_buffered,
    input  logic                                                        i_sq_write_is_mmio,
    input  logic                                                        i_sq_write_is_cached,
    input  logic                                                        i_sq_write_sc,
    input  logic                                                        i_sq_write_zero,
    input  logic                                                        i_sq_write_more,
    input  logic                 [riscv_pkg::ReorderBufferTagWidth-1:0] i_sq_write_tag,
    // RVY: the write is a capability store (store_queue o_mem_write_cap):
    // i_sq_write_data is its granule's low dword, i_sq_write_hi the high
    // dword and i_sq_write_ctag the tag. Zero without RVY.
    input  logic                                                        i_sq_write_cap = 1'b0,
    input  logic                 [                 riscv_pkg::XLEN-1:0] i_sq_write_hi = '0,
    input  logic                                                        i_sq_write_ctag = 1'b0,
    // The SQ's cursor store waits for the buffer to drain (store_queue
    // o_cursor_waits_drain): drain at once, ahead of gathering and loads.
    input  logic                                                        i_sq_waits_drain = 1'b0,
    output logic                                                        o_sq_write_done,
    output logic                                                        o_sq_write_error,
    // The SQ's cached-write credit and its pending-store status.
    output logic                                                        o_sq_store_ready,
    output logic                                                        o_sq_store_pending,

    // The L1D's credit and pending records.
    input logic i_l1d_store_ready,
    input logic i_l1d_store_pending,

    // The router-facing write port: a buffer drain or a pass-through write.
    output logic                                                        o_write_en,
    output logic                 [                 riscv_pkg::XLEN-1:0] o_write_addr,
    output logic                 [          riscv_pkg::MemDataBits-1:0] o_write_data,
    output logic                 [          riscv_pkg::MemStrbBits-1:0] o_write_byte_en,
    output riscv_pkg::mem_size_e                                        o_write_size,
    output logic                                                        o_write_buffered,
    output logic                                                        o_write_is_mmio,
    output logic                                                        o_write_is_cached,
    output logic                                                        o_write_sc,
    output logic                                                        o_write_zero,
    output logic                                                        o_write_more,
    output logic                                                        o_next_same,
    output logic                 [riscv_pkg::ReorderBufferTagWidth-1:0] o_write_tag,
    // RVY: the write on the port is a capability write, with its high dword
    // and tag (the i_sq_write_cap shape). Zero without RVY.
    output logic                                                        o_write_cap,
    output logic                 [                 riscv_pkg::XLEN-1:0] o_write_hi,
    output logic                                                        o_write_ctag,
    input  logic                                                        i_write_done,
    input  logic                                                        i_write_error,

    // The LQ's store-to-load check (same capture as the SQ's).
    input  logic                                                i_check_capture_valid,
    input  logic                          [riscv_pkg::XLEN-1:0] i_check_addr,
    input  riscv_pkg::mem_size_e                                i_check_size,
    // RVY: the load is a capability load (its whole granule and tag).
    input  logic                                                i_check_cap = 1'b0,
    output riscv_pkg::sq_forward_result_t                       o_forward,
    // The buffer holds or absorbs a byte of the check address's dword in this
    // cycle. It is valid whether or not the check is captured.
    output logic                                                o_fill_veto,
`ifdef WBUF_FILL_VETO_PROOF
    // The address on the LQ's memory port, and the buffer's own answer to
    // whether an entry (bit 0) or the absorbed write (bit 1) has a byte of its
    // dword.
    input  logic                          [riscv_pkg::XLEN-1:0] i_f_read_addr,
    output logic                          [                1:0] o_f_held_beat,
`endif
    // A staged load found the port busy this cycle.
    input  logic                                                i_lq_launch_blocked,

    output logic                       o_empty,
    output logic [$clog2(DEPTH+1)-1:0] o_count,
    // A drain write is on the router port this cycle, and its L0 index bits
    // [2:0] (lq_l0_cache l0_index) and write-through permission
    // (riscv_pkg::pma_writethrough_ok of its address), registered with it.
    output logic                       o_drain_write,
    // The same address before the SQ mux, for parallel fill comparisons.
    output logic [riscv_pkg::XLEN-1:0] o_drain_addr,
    output logic [                2:0] o_drain_index_lo,
    output logic                       o_drain_writethrough,
    // The buffered beats for the LQ's advance exclusion check: the values of
    // address bits [6:3] and {[8:7],[5:4]} over every dword held, and a veto.
    // While the veto is low, a beat missing from either set is not buffered,
    // or its write was absorbed in the last cycle and the SQ still names it.
    output logic [               15:0] o_exclude_present_a,
    output logic [               15:0] o_exclude_present_b,
    output logic                       o_exclude_block
);

  localparam int unsigned XLEN  = riscv_pkg::XLEN;
  localparam int unsigned FLEN  = riscv_pkg::FLEN;
  localparam int unsigned IdxW  = $clog2(DEPTH);
  localparam int unsigned CntW  = $clog2(DEPTH + 1);
  localparam int unsigned SecW  = XLEN - 5;
  localparam int unsigned AgeW  = $clog2(AGE_MAX + 1);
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
  // RVY: per granule of an entry's sector, its capability lane (driven in
  // gen_rvy_lanes; zero without RVY).
  logic [DEPTH-1:0][1:0] ent_cap;

  logic [IdxW-1:0] head_q, dptr_q;
  logic [CntW-1:0] count_q;
  wire [IdxW-1:0] tail = head_q + IdxW'(count_q);
  wire [IdxW-1:0] yng = tail - IdxW'(1);

  // Empty leaves a flop: the LQ's issue gate reads it beside the SQ's own
  // empty, so a flop loads the next value of |v_q (v_next below). It holds
  // nonempty so that its power-on and reset value, zero, reads as empty.
  logic nonempty_q;
  assign o_empty = !nonempty_q;
  assign o_count = count_q;

  // ===========================================================================
  // Absorb, merge, pass-through
  // ===========================================================================
  logic absorb, pass, alloc;
  // merge stays a net of its own, so the gather data and mask write enables
  // read it directly rather than through the next-state selects below.
  (* keep = "true" *) logic merge;
  logic urgent, drain_now, dptr_is_yng;
  assign absorb = i_sq_write_en && i_sq_write_is_cached && !i_sq_write_sc && !i_sq_write_is_mmio;
  assign pass = i_sq_write_en && !absorb;
  assign dptr_is_yng = count_q != '0 && dptr_q == yng;

  // Compare sectors in parallel so the youngest index selects one match
  // bit without feeding the wide address comparison.
  logic [DEPTH-1:0] sector_match;
  for (genvar i = 0; i < DEPTH; i++) begin : gen_sector_match
    assign sector_match[i] = sec_q[i] == i_sq_write_addr[XLEN-1:5];
  end

  // A forced drain may seal the youngest entry this cycle, so a store then
  // allocates instead of merging; every term is registered.
  assign merge = absorb && !i_sq_write_zero && count_q != '0 && !zero_q[yng] && !sealed_q[yng] &&
      !(dptr_is_yng && drain_now) && sector_match[yng];
  assign alloc = absorb && !merge;

  wire [1:0] sq_dw = i_sq_write_addr[4:3];
  // RVY: an absorbed capability store also writes the granule's high dword.
  wire in_cap = riscv_pkg::RVY && i_sq_write_cap;
  wire [1:0] sq_dw_hi = {sq_dw[1], 1'b1};

  // ===========================================================================
  // Drain decision (registered write next cycle)
  // ===========================================================================
  logic [1:0] inflight_q;  // drain writes decided and not yet done (0..2)
  logic [1:0] last_fifo_q;  // last-write flag per outstanding drain, oldest in bit 0
  logic zero_inflight_q;
  logic [2:0] pt_inflight_q;  // pass-through writes on the bus or awaiting done
  logic lq_blocked_q, fwd_wait_q, sq_waits_q;
  logic [AgeW-1:0] head_wait_q;
  logic [IdleW-1:0] idle_q;
  logic dr_en_q;
  logic absorb_done_q;

  wire own_done = i_write_done && inflight_q != 2'd0;
  wire pt_done = i_write_done && inflight_q == 2'd0;

  wire d_avail = v_q[dptr_q] && pend_q[dptr_q] != 4'd0;
  wire d_zero = zero_q[dptr_q];
  // Forced: the drain entry has waited AGE_MAX cycles, a load waits on the
  // buffer, or the SQ's next store waits for it to drain (an SC, uncached or
  // Zicbom store); it then drains even the youngest entry, ahead of merging
  // stores.
  // Urgent: forced, or the buffer is nearly full; either overrides yielding.
  assign drain_now = head_wait_q >= AgeW'(AGE_MAX) || fwd_wait_q || sq_waits_q;
  assign urgent = count_q >= CntW'(DEPTH - 1) || drain_now;
  wire open_youngest = dptr_is_yng && !sealed_q[dptr_q] && !d_zero &&
      idle_q < IdleW'(GATHER) && !drain_now;
  wire eligible = d_avail && !open_youngest && !(dptr_is_yng && absorb && !drain_now);
  wire yield = lq_blocked_q && !urgent;
  wire [1:0] inflight_after_done = inflight_q - {1'b0, own_done};
  wire room = inflight_after_done < 2'd2;
  wire zero_ok = d_zero ? (inflight_q == 2'd0) : 1'b1;
  // The L1D's credit arrives late: it counts this cycle's write on the router
  // port, which can be this buffer's own drain (dr_en_q, the router's cached
  // strobes, the L1D's store push, its credit). fire_pre is fire without the
  // credit, from registers and the SQ's registered port. Each register that
  // fire updates has its next state for both values of fire on kept nets
  // (*_n0, *_n1 below), so the credit only selects between them in the
  // register's last LUT.
  (* keep = "true" *) logic fire_pre;
  assign fire_pre = eligible && !yield && room && zero_ok && !zero_inflight_q && !pass &&
      pt_inflight_q == 3'd0;
  wire fire = fire_pre && i_l1d_store_ready;

  // Lowest pending dword of the drain entry.
  logic [1:0] fire_dw;
  always_comb begin
    fire_dw = 2'd0;
    for (int d = 3; d >= 0; d--) if (pend_q[dptr_q][d]) fire_dw = 2'(d);
  end
  // RVY: a granule with its capability lane set drains both dwords at once.
  wire fire_cap = riscv_pkg::RVY && !d_zero && ent_cap[dptr_q][fire_dw[1]];
  wire [3:0] pend_after = pend_q[dptr_q] & ~(4'b0001 << fire_dw) &
      ~(fire_cap ? (4'b0010 << fire_dw) : 4'b0000);
  wire fire_last = d_zero || pend_after == 4'd0;
  wire [IdxW-1:0] dnext = dptr_q + IdxW'(1);
  wire more_behind = dnext != tail && v_q[dnext] && !zero_q[dnext];
  wire [XLEN-1:0] fire_l0_addr = d_zero ? {sec_q[dptr_q], 5'b0} : {sec_q[dptr_q], fire_dw, 3'b000};

  // ===========================================================================
  // Sequential state
  // ===========================================================================
  logic [XLEN-1:0] dr_addr_q;
  logic [63:0] dr_data_q;
  logic [7:0] dr_strb_q;
  logic dr_zero_q, dr_more_q, dr_buffered_q, nsame_q;

  // Give a repeated byte write one extra cycle to merge with the next.
  // A streaming copy touches each byte once, so it keeps the usual
  // window. Age and demand still override gathering on the same edge.
  logic [SecW-1:0] byte_sector_q;
  logic [31:0] seen_q;
  logic extend_gather_q;
  wire byte_write = i_sq_write_size == riscv_pkg::MEM_SIZE_BYTE && !i_sq_write_zero;
  wire same_sector = byte_sector_q == i_sq_write_addr[XLEN-1:5];
  wire [31:0] byte_bit = 32'd1 << i_sq_write_addr[4:0];
  always_ff @(posedge i_clk) begin
    if (absorb) byte_sector_q <= i_sq_write_addr[XLEN-1:5];
    if (!i_rst_n || i_fence) begin
      seen_q <= '0;
      extend_gather_q <= 1'b0;
    end else begin
      extend_gather_q <= absorb && byte_write && same_sector && seen_q[i_sq_write_addr[4:0]];
      if (pass || (absorb && !byte_write)) seen_q <= '0;
      else if (absorb) seen_q <= same_sector ? seen_q | byte_bit : byte_bit;
    end
  end

  // The head frees on its last write's done.
  wire free_head = own_done && last_fifo_q[0];

  // The valid bits' next value: a free clears the head, then an allocation
  // sets the tail.
  logic [DEPTH-1:0] v_next;
  always_comb begin
    v_next = v_q;
    if (free_head) v_next[head_q] = 1'b0;
    if (alloc) v_next[tail] = 1'b1;
  end

  // Next state of the registers that fire updates, without a drain (_n0) and
  // with one (_n1). A drain seals its entry, clears the dword's pending bit,
  // advances the cursor after the entry's last dword and pushes its last flag;
  // an allocation or a merge this cycle applies after it, as does a free.
  (* keep = "true" *) logic [AgeW-1:0] head_wait_n0;
  (* keep = "true" *) logic [DEPTH-1:0] sealed_n0, sealed_n1;
  (* keep = "true" *) logic [DEPTH-1:0][3:0] pend_n0, pend_n1;
  (* keep = "true" *) logic [IdxW-1:0] dptr_n1;
  (* keep = "true" *) logic nsame_n1, zero_inflight_n0, zero_inflight_n1;
  (* keep = "true" *) logic [1:0] inflight_n0, inflight_n1, last_fifo_n0, last_fifo_n1;
  always_comb begin
    // The head's wait count restarts on a drain (_n1 is zero).
    if (!d_avail) head_wait_n0 = '0;
    else if (head_wait_q != AgeW'(AGE_MAX)) head_wait_n0 = head_wait_q + AgeW'(1);
    else head_wait_n0 = head_wait_q;
    sealed_n0 = sealed_q;
    sealed_n1 = sealed_q;
    sealed_n1[dptr_q] = 1'b1;
    for (int i = 0; i < DEPTH; i++) begin
      pend_n0[i] = pend_q[i];
      pend_n1[i] = pend_q[i];
    end
    pend_n1[dptr_q] = d_zero ? 4'd0 : pend_after;
    // Absorb: allocate at the tail or merge into the youngest entry.
    if (alloc) begin
      sealed_n0[tail] = 1'b0;
      sealed_n1[tail] = 1'b0;
      pend_n0[tail]   = i_sq_write_zero ? 4'b0001 : (4'b0001 << sq_dw);
      pend_n1[tail]   = i_sq_write_zero ? 4'b0001 : (4'b0001 << sq_dw);
      if (in_cap) begin
        pend_n0[tail][sq_dw_hi] = 1'b1;
        pend_n1[tail][sq_dw_hi] = 1'b1;
      end
    end else if (merge) begin
      pend_n0[yng][sq_dw] = 1'b1;
      pend_n1[yng][sq_dw] = 1'b1;
      if (in_cap) begin
        pend_n0[yng][sq_dw_hi] = 1'b1;
        pend_n1[yng][sq_dw_hi] = 1'b1;
      end
    end
    dptr_n1 = fire_last ? dnext : dptr_q;
    nsame_n1 = !d_zero && !fire_last;
    // A zero drain is in flight until its entry frees.
    zero_inflight_n0 = zero_inflight_q && !(free_head && zero_q[head_q]);
    zero_inflight_n1 = (zero_inflight_q || d_zero) && !(free_head && zero_q[head_q]);
    // Outstanding drains: a drain pushes its last flag, a done pops bit 0.
    inflight_n0 = inflight_q - {1'b0, own_done};
    last_fifo_n0 = own_done ? {1'b0, last_fifo_q[1]} : last_fifo_q;
    inflight_n1 = inflight_q + {1'b0, !own_done};
    last_fifo_n1 = last_fifo_q;
    if (!own_done) last_fifo_n1[inflight_q[0]] = fire_last;
    // One pops from bit 0, one pushes behind the remaining one.
    else if (inflight_q == 2'd1) last_fifo_n1[0] = fire_last;
    else last_fifo_n1 = {fire_last, last_fifo_q[1]};
  end

  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      v_q <= '0;
      nonempty_q <= 1'b0;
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
      sq_waits_q <= 1'b0;
      head_wait_q <= '0;
      idle_q <= '0;
      dr_en_q <= 1'b0;
      nsame_q <= 1'b0;
      absorb_done_q <= 1'b0;
      for (int i = 0; i < DEPTH; i++) pend_q[i] <= '0;
    end else begin
      lq_blocked_q <= i_lq_launch_blocked;
      sq_waits_q <= i_sq_waits_drain;
      absorb_done_q <= absorb;
      dr_en_q <= fire;
      if (absorb || extend_gather_q) idle_q <= '0;
      else if (idle_q != IdleW'(GATHER)) idle_q <= idle_q + IdleW'(1);
      pt_inflight_q <= pt_inflight_q + {2'b0, pass} - {2'b0, pt_done};

      // Drain: the credit selects each next state.
      head_wait_q <= fire ? '0 : head_wait_n0;
      sealed_q <= fire ? sealed_n1 : sealed_n0;
      for (int i = 0; i < DEPTH; i++) pend_q[i] <= fire ? pend_n1[i] : pend_n0[i];
      if (fire) dptr_q <= dptr_n1;
      if (fire) nsame_q <= nsame_n1;
      zero_inflight_q <= fire ? zero_inflight_n1 : zero_inflight_n0;
      inflight_q <= fire ? inflight_n1 : inflight_n0;
      last_fifo_q <= fire ? last_fifo_n1 : last_fifo_n0;

      // Free the head on its last write's done; absorb: allocate at the tail.
      v_q <= v_next;
      nonempty_q <= |v_next;
      if (free_head) head_q <= head_q + IdxW'(1);
      count_q <= count_q + CntW'(alloc) - CntW'(free_head);
      if (alloc) zero_q[tail] <= i_sq_write_zero;
    end
  end

`ifdef FROST_RVY
  // Prepare each dword's data and strobes in parallel with the sector
  // match. The late merge decision chooses between replacing the tail
  // dword and updating individual bytes of the youngest entry. Only odd
  // dwords can take the upper half of a capability store.
  for (genvar d = 0; d < 4; d++) begin : gen_dword
    wire lower = sq_dw == 2'(d);
    wire upper = in_cap && sq_dw_hi == 2'(d);
    wire [63:0] payload = (d % 2 == 1 && in_cap) ? i_sq_write_hi : i_sq_write_data;
    (* keep = "true" *) logic [7:0] strobes;
    assign strobes = upper ? 8'hff : (lower ? i_sq_write_byte_en : 8'h00);
    wire [7:0] fresh = i_sq_write_zero && !upper ? 8'h00 : strobes;
    for (genvar i = 0; i < DEPTH; i++) begin : gen_entry
      wire  new_entry = absorb && tail == IdxW'(i);
      wire  youngest = yng == IdxW'(i);
      (* keep = "true" *)logic replace_word;
      assign replace_word = new_entry && (lower || upper);
      always_ff @(posedge i_clk) begin
        if (merge ? youngest : new_entry) mask_q[i][d] <= fresh | ({8{merge}} & mask_q[i][d]);
        for (int b = 0; b < 8; b++)
        if (merge ? (youngest && strobes[b]) : replace_word)
          data_q[i][d][b*8+:8] <= payload[b*8+:8];
      end
    end
  end
`endif

  // Payload (no reset; read only under valid masks). The drain payload loads
  // the dword that would drain on every cycle, so the credit does not reach
  // it: it is read only with dr_en_q, which follows a fire cycle, and a fire
  // cycle loads the dword that fires. The drain's L0 index bits and
  // write-through permission are outputs of their own and load only on fire.
  always_ff @(posedge i_clk) begin
`ifdef FROST_RVY
    if (alloc) begin
      sec_q[tail] <= i_sq_write_addr[XLEN-1:5];
      buffered_q[tail] <= i_sq_write_buffered;
    end
`else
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
`endif
    dr_addr_q <= fire_l0_addr;
    dr_data_q <= d_zero ? 64'd0 : data_q[dptr_q][fire_dw];
    dr_strb_q <= d_zero ? 8'hff : mask_q[dptr_q][fire_dw];
    dr_zero_q <= d_zero;
    dr_more_q <= !d_zero && (!fire_last || more_behind);
    dr_buffered_q <= buffered_q[dptr_q];
    if (fire) begin
      o_drain_index_lo <= fire_l0_addr[5:3] ^ fire_l0_addr[L0_HASH_LSB+:3];
      o_drain_writethrough <= riscv_pkg::pma_writethrough_ok(fire_l0_addr);
    end
  end

  // ===========================================================================
  // Router port, SQ handshake
  // ===========================================================================
  assign o_drain_write = dr_en_q;
  assign o_drain_addr = dr_addr_q;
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
  assign o_sq_store_ready   = (count_q + CntW'(absorb)) < CntW'(DEPTH);
  assign o_sq_store_pending = i_l1d_store_pending || |v_q;

  // ===========================================================================
  // Store-to-load check
  // ===========================================================================
  // The lanes a load reads, as in the SQ's check and the load unit.
  wire [7:0] ld_mask = riscv_pkg::mem_strobe_for(2'(i_check_size), i_check_addr[2:0]);
  wire [1:0] ld_dw = i_check_addr[4:3];
  // RVY: a capability load reads both dwords of its granule.
  wire ld_cap = riscv_pkg::RVY && i_check_cap;
  wire [1:0] ld_dw_hi = {ld_dw[1], 1'b1};
  // One address compare per entry serves both decisions: row_dword (the entry
  // holds any byte of the dword) and row_overlap (it holds a requested byte).
  logic [DEPTH-1:0] row_dword, row_overlap, cover_load;
  logic [IdxW-1:0] age[DEPTH];
  always_comb begin
    for (int i = 0; i < DEPTH; i++) begin
      logic block_eq, plain_row, zero_row;
      logic [7:0] row_mask, row_mask_hi;
      block_eq = sec_q[i][SecW-1:1] == i_check_addr[XLEN-1:6];
      plain_row = v_q[i] && !zero_q[i] && block_eq && sec_q[i][0] == i_check_addr[5];
      zero_row = v_q[i] && zero_q[i] && block_eq;
      row_mask = mask_q[i][ld_dw];
      // RVY: a capability load reads its whole granule, so any byte of either
      // dword overlaps it, and only the granule's lane covers it.
      row_mask_hi = ld_cap ? mask_q[i][ld_dw_hi] : 8'h00;
      row_dword[i] = zero_row || (plain_row && |{row_mask_hi, row_mask});
      row_overlap[i] = zero_row ||
          (plain_row && |{row_mask_hi, row_mask & (ld_cap ? 8'hff : ld_mask)});
      cover_load[i] = plain_row && (ld_cap ? ent_cap[i][ld_dw[1]] :
          (row_mask & ld_mask) == ld_mask);
      age[i] = IdxW'(i) - head_q;
    end
  end
  // The buffer's answer for the write it absorbs in this cycle, which is not an
  // entry yet: a load that overlaps it matches without forwarding, checks again
  // and then finds the entry. The store's SQ slot stays live until the SQ takes
  // o_sq_write_done for it, and a match there has priority over this one.
  // RVY: a capability store or load overlaps its whole granule, so the write
  // also matches a load of the granule's other dword, and vetoes its fill.
  wire rvy_same_granule = (in_cap || ld_cap) && i_sq_write_addr[XLEN-1:4] == i_check_addr[XLEN-1:4];
  wire absorb_same = absorb && (i_sq_write_zero ?
      i_sq_write_addr[XLEN-1:6] == i_check_addr[XLEN-1:6] :
      i_sq_write_addr[XLEN-1:3] == i_check_addr[XLEN-1:3] || rvy_same_granule);
  wire absorb_conf = absorb_same &&
      (i_sq_write_zero || |(i_sq_write_byte_en & ld_mask) || in_cap || ld_cap);
  // An entry stays valid until the L1D's done, after its drain wrote the L0. It
  // vetoes fills until then, since a read launched in that window can return
  // the bytes the drain replaced.
  assign o_fill_veto = (|row_dword) || absorb_same;
  logic found;
  logic [IdxW-1:0] win, win_age;
  always_comb begin
    found = 1'b0;
    win = '0;
    win_age = '0;
    for (int i = 0; i < DEPTH; i++)
    if (row_overlap[i] && (!found || age[i] >= win_age)) begin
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
      o_forward.match <= i_check_capture_valid && (found || absorb_conf);
      o_forward.can_forward <= i_check_capture_valid && found && cover_load[win] && !absorb_conf;
      fwd_wait_q <= i_check_capture_valid && found && !cover_load[win];
    end
    if (i_check_capture_valid) fwd_data_q <= data_q[win][ld_dw];
  end

  // ===========================================================================
  // RVY capability lanes
  // ===========================================================================
  if (riscv_pkg::RVY) begin : gen_rvy_lanes
    localparam int unsigned ValW = riscv_pkg::ValW;
    logic [1:0] cap_q[DEPTH], ctag_q[DEPTH];
    logic dr_cap_q, dr_ctag_q;
    logic [XLEN-1:0] dr_hi_q;
    logic fwd_cap_q, fwd_ctag_q;
    logic [63:0] fwd_hi_q;
    // An allocation sets the written granule's lane for a capability store
    // and clears both; a merge sets or clears the written granule's lane.
    always_ff @(posedge i_clk) begin
      if (alloc) begin
        cap_q[tail]  <= in_cap ? 2'b01 << sq_dw[1] : 2'b00;
        ctag_q[tail] <= in_cap && i_sq_write_ctag ? 2'b01 << sq_dw[1] : 2'b00;
      end else if (merge) begin
        cap_q[yng][sq_dw[1]]  <= in_cap;
        ctag_q[yng][sq_dw[1]] <= in_cap && i_sq_write_ctag;
      end
      dr_cap_q  <= fire_cap;
      dr_ctag_q <= fire_cap && ctag_q[dptr_q][fire_dw[1]];
      dr_hi_q   <= fire_cap ? data_q[dptr_q][{fire_dw[1], 1'b1}] : '0;
      if (i_check_capture_valid) begin
        fwd_cap_q  <= ld_cap;
        fwd_ctag_q <= ctag_q[win][ld_dw[1]];
        fwd_hi_q   <= data_q[win][ld_dw_hi];
      end
    end
    for (genvar i = 0; i < DEPTH; i++) begin : gen_ent
      assign ent_cap[i] = cap_q[i];
    end
    assign o_write_cap = dr_en_q ? dr_cap_q : i_sq_write_cap;
    assign o_write_hi = dr_en_q ? dr_hi_q : i_sq_write_hi;
    assign o_write_ctag = dr_en_q ? dr_ctag_q : i_sq_write_ctag;
    // A capability forward carries the granule as the SQ holds it: the low
    // dword, the high dword and the tag above them.
    assign o_forward.data = fwd_cap_q ?
        ValW'({fwd_ctag_q, fwd_hi_q, fwd_data_q}) : ValW'(fwd_data_q);
  end else begin : gen_no_rvy_lanes
    assign ent_cap = '0;
    assign o_write_cap = 1'b0;
    assign o_write_hi = '0;
    assign o_write_ctag = 1'b0;
    assign o_forward.data = FLEN'(fwd_data_q);
    logic unused_rvy;
    assign unused_rvy = ^{i_sq_write_cap, i_sq_write_hi, i_sq_write_ctag, i_check_cap};
  end

  // The SQ sees the absorbed write's done (registered) or a pass-through
  // done from the router. They never coincide: a pass-through write launches
  // only with the buffer and the SQ's write pipeline empty.
  assign o_sq_write_done = absorb_done_q || pt_done;

  // ===========================================================================
  // Buffered beats for the LQ's exclusion check
  // ===========================================================================
  // A dword is live from the cycle after its first byte is absorbed until its
  // entry frees, so the L1D has every byte before the beat leaves the sets.
  // The sets use lq_sq_exclusion's two key groups and only registered entry
  // state. They show an absorbed write one cycle after its entry does, for an
  // allocation and for a merge that adds a dword. The SQ names the store in
  // that cycle and the next: its slot stays live until the registered done, and
  // a load's own sets follow the slot by one cycle. This handoff is checked by
  // formal/lq_sq_commit_window.sby. block_q covers a zero entry, whose sector
  // names half of its block.
  // No reset: a value left from before reset only sends loads to the check.
  logic [15:0] present_a_q, present_b_q;
  logic block_q;
  logic [DEPTH-1:0][3:0] dword_live;
  for (genvar i = 0; i < DEPTH; i++) begin : gen_dword_live
    for (genvar d = 0; d < 4; d++) begin : gen_dword
      assign dword_live[i][d] = v_q[i] && (zero_q[i] || |mask_q[i][d]);
    end
  end
  for (genvar k = 0; k < 16; k++) begin : gen_present
    localparam logic [3:0] Key = 4'(k);
    logic [DEPTH-1:0] in_a, in_b;
    for (genvar i = 0; i < DEPTH; i++) begin : gen_entry
      assign in_a[i] = dword_live[i][Key[1:0]] && sec_q[i][1:0] == Key[3:2];
      assign in_b[i] = |dword_live[i][{Key[0], 1'b0}+:2] &&
          {sec_q[i][3:2], sec_q[i][0]} == Key[3:1];
    end
    always_ff @(posedge i_clk) begin
      present_a_q[k] <= |in_a;
      present_b_q[k] <= |in_b;
    end
  end
  always_ff @(posedge i_clk) block_q <= |(v_q & zero_q);
  assign o_exclude_present_a = present_a_q;
  assign o_exclude_present_b = present_b_q;
  assign o_exclude_block = block_q;

`ifdef WBUF_EXCLUSION_PROOF
  // ===========================================================================
  // Exclusion outputs (formal/store_wbuf_exclusion.sby)
  // ===========================================================================
  // One-step induction from any state, with no assumption on any input. The
  // reference for a conflict is the fill veto's compare: an entry holds a byte
  // of the load's beat. The sets and the veto are also compared with the
  // entries' own addresses for an arbitrary key value. The covers start from
  // a reset.
  (* anyconst *) logic [3:0] f_key;
  logic f_past_q = 1'b0;
  logic f_reset_seen_q = 1'b0;
  logic f_in_a, f_in_b, f_in_a_q, f_in_b_q;
  logic f_absorb_q, f_absorb_zero_q, f_zero_held_q, f_freed_q, f_new_dword_q, f_merged_q;
  logic [XLEN-1:0] f_absorb_addr_q;
  always_comb begin
    f_in_a = 1'b0;
    f_in_b = 1'b0;
    for (int i = 0; i < DEPTH; i++) begin
      for (int d = 0; d < 4; d++) begin
        logic [XLEN-1:0] dword_addr;
        dword_addr = {sec_q[i], 5'b0} + XLEN'(8 * d);
        if (v_q[i] && (zero_q[i] || mask_q[i][d] != 8'd0)) begin
          if (dword_addr[6:3] == f_key) f_in_a = 1'b1;
          if ({dword_addr[8:7], dword_addr[5:4]} == f_key) f_in_b = 1'b1;
        end
      end
    end
  end
  always_ff @(posedge i_clk) begin
    f_past_q <= 1'b1;
    if (!i_rst_n) f_reset_seen_q <= 1'b1;
    f_in_a_q <= f_in_a;
    f_in_b_q <= f_in_b;
    f_absorb_q <= i_sq_write_en && i_sq_write_is_cached && !i_sq_write_sc && !i_sq_write_is_mmio;
    f_zero_held_q <= |(v_q & zero_q);
    f_freed_q <= !i_rst_n || free_head;
    // The absorbed write makes a dword live: by allocation, or by a merge.
    f_new_dword_q <= i_rst_n && absorb && !i_sq_write_zero && |i_sq_write_byte_en &&
        (alloc || mask_q[yng][sq_dw] == 8'd0);
    f_merged_q <= i_rst_n && merge;
    f_absorb_addr_q <= i_sq_write_addr;
    f_absorb_zero_q <= i_sq_write_zero;
  end
  wire f_check_named = o_exclude_present_a[i_check_addr[6:3]] &&
      o_exclude_present_b[{i_check_addr[8:7], i_check_addr[5:4]}];
  wire f_absorb_named = o_exclude_present_a[f_absorb_addr_q[6:3]] &&
      o_exclude_present_b[{f_absorb_addr_q[8:7], f_absorb_addr_q[5:4]}];
  // The last absorbed store still has a live SQ slot. Count one beat
  // for a plain store and every beat for a zero block. For a capability
  // count only the two beats of the granule, even though the real SQ
  // vetoes every key for that slot.
`ifdef FROST_RVY
  logic f_absorb_cap_q;
  always_ff @(posedge i_clk) f_absorb_cap_q <= i_sq_write_cap;
  wire f_same_granule = i_check_addr[8:4] == f_absorb_addr_q[8:4];
  wire f_queue_names = f_absorb_q && (f_absorb_zero_q || (f_same_granule &&
      (f_absorb_cap_q || i_check_cap || i_check_addr[3] == f_absorb_addr_q[3])));
  // Capability loads always probe. Their row_dword can see a byte in
  // the upper beat even when the lower beat has no buffered bytes.
  wire f_high_named = o_exclude_present_a[{i_check_addr[6:4], 1'b1}] &&
      o_exclude_present_b[{i_check_addr[8:7], i_check_addr[5:4]}];
  wire f_load_named = f_check_named || (i_check_cap && f_high_named);
`else
  wire f_load_named = f_check_named;
  wire f_queue_names = f_absorb_q && (f_absorb_zero_q || i_check_addr[8:3] == f_absorb_addr_q[8:3]);
`endif
  always_comb
    if (f_past_q) begin
      // A conflict must appear in both sets for one of the load's beats,
      // raise the veto or match the SQ slot of the last absorbed write.
      p_exclude_names_conflict :
      assert (row_dword == '0 || o_exclude_block || f_load_named || f_queue_names);
      // The sets are the entries' key values of the cycle before.
      p_exclude_sets_exact :
      assert (o_exclude_present_a[f_key] == f_in_a_q && o_exclude_present_b[f_key] == f_in_b_q);
      // They differ from the entries' present values only in the cycle after an
      // absorbed write, or by the beats of an entry that has just freed.
      p_exclude_sets_current :
      assert (f_freed_q || f_absorb_q ||
              (o_exclude_present_a[f_key] == f_in_a && o_exclude_present_b[f_key] == f_in_b));
      p_exclude_block_exact : assert (o_exclude_block == f_zero_held_q);
    end
  always_comb
    if (f_reset_seen_q) begin
      // The sets alone would miss an allocated dword, a merged dword and the
      // upper sector of a zero block.
      c_exclude_alloc_needs_queue :
      cover (f_new_dword_q && !f_merged_q && !f_absorb_named && !o_exclude_block);
      c_exclude_merge_needs_queue :
      cover (f_new_dword_q && f_merged_q && !f_absorb_named && !o_exclude_block);
      c_exclude_zero_needs_veto : cover (!f_absorb_q && found && !f_check_named);
`ifdef FROST_RVY
      c_exclude_high_needs_queue :
      cover (f_absorb_q && f_absorb_cap_q && !f_absorb_zero_q && f_absorb_addr_q[3:0] == '0 &&
             !i_check_cap && f_same_granule && i_check_addr[3] &&
             row_dword != '0 && !f_check_named && !o_exclude_block);
      c_exclude_load_high_only :
      cover (i_check_cap && i_check_addr[3:0] == '0 && row_dword != '0 && f_high_named &&
             !f_check_named && !o_exclude_block && !f_absorb_q);
`endif
      // The buffer holds a plain store that the sets show, and allows the
      // shortcut for this beat.
      c_exclude_beside_store :
      cover (i_rst_n && |v_q && !f_absorb_q && !o_exclude_block && !f_check_named);
    end
`elsif WBUF_LOAD_SCAN_PROOF
  // ===========================================================================
  // Load verdict and fill veto (formal/store_wbuf.sby scan_bmc and scan_cover)
  // ===========================================================================
  // Walk the entries from the oldest to the youngest and compare byte by byte.
  // The entries, the load and the SQ's write are free, so scan_bmc checks
  // one edge from every buffer state. The covers start from reset.
  // RVY builds walk the 16 bytes of the granule: f_want marks those the load's
  // beat holds (all of them for a capability load), f_lane those it reads.
  localparam int unsigned FBytes = riscv_pkg::RVY ? 16 : 8;
  logic [FBytes-1:0] f_want, f_lane, f_entry, f_absorb_byte;
  logic f_found, f_full, f_dword, f_younger, f_absorb_dword, f_win_high_only;
  logic [IdxW-1:0] f_win;
  always_comb begin
    // A load reads the naturally aligned lanes that contain its address.
    for (int b = 0; b < FBytes; b++) begin
      f_want[b] = !riscv_pkg::RVY || ld_cap || (b >= 8) == i_check_addr[3];
      f_lane[b] = ld_cap || (f_want[b] &&
          (3'(b) >> 2'(i_check_size)) == (i_check_addr[2:0] >> 2'(i_check_size)));
    end
    f_found = 1'b0;
    f_full = 1'b0;
    f_dword = 1'b0;
    f_younger = 1'b0;
    f_win_high_only = 1'b0;
    f_win = '0;
    f_entry = '0;
    for (int k = 0; k < DEPTH; k++) begin
      logic [IdxW-1:0] e;
      e = head_q + IdxW'(k);
      for (int b = 0; b < FBytes; b++)
      f_entry[b] = f_want[b] && v_q[e] &&
            (zero_q[e] ? sec_q[e][SecW-1:1] == i_check_addr[XLEN-1:6] :
            sec_q[e] == i_check_addr[XLEN-1:5] &&
            mask_q[e][riscv_pkg::RVY ? {i_check_addr[4], b >= 8} : i_check_addr[4:3]][b%8]);
      if (|f_entry) begin
        f_dword   = 1'b1;
        f_younger = f_found;
      end
      if (|(f_entry & f_lane)) begin
        f_found = 1'b1;
        f_full = !zero_q[e] && (ld_cap ? ent_cap[e][i_check_addr[4]] : (f_lane & ~f_entry) == '0);
        f_win = e;
        f_younger = 1'b0;
        f_win_high_only = riscv_pkg::RVY && !(|f_entry[7:0]);
      end
    end
    f_absorb_dword = i_sq_write_en && i_sq_write_is_cached && !i_sq_write_sc &&
        !i_sq_write_is_mmio && (i_sq_write_zero ?
        i_sq_write_addr[XLEN-1:6] == i_check_addr[XLEN-1:6] :
        i_sq_write_addr[XLEN-1:4] == i_check_addr[XLEN-1:4] &&
        (in_cap || ld_cap || i_sq_write_addr[3] == i_check_addr[3]));
    // The bytes the write puts into the walked dword or granule.
    for (int b = 0; b < FBytes; b++)
    f_absorb_byte[b] = f_absorb_dword && f_want[b] && (i_sq_write_zero || in_cap ||
        ((!riscv_pkg::RVY || (b >= 8) == i_sq_write_addr[3]) && i_sq_write_byte_en[b%8]));
  end

  logic f_edge_q = 1'b0;
  logic f_reset_q = 1'b0;
  logic f_match_q, f_can_q, f_wait_q;
  logic f_beside_q, f_younger_q, f_absorb_beside_q;
  logic [FBytes-1:0] f_bytes_q;
  logic [FBytes*8-1:0] f_data_q;
  wire f_absorb_hit = |(f_absorb_byte & f_lane);
  // Only the load's own lanes count on a forward.
  logic f_bytes_equal;
  always_comb begin
    f_bytes_equal = 1'b1;
    for (int b = 0; b < FBytes; b++)
    if (f_bytes_q[b] && o_forward.data[b*8+:8] != f_data_q[b*8+:8]) f_bytes_equal = 1'b0;
  end
  always_ff @(posedge i_clk) begin
    f_edge_q <= 1'b1;
    if (!i_rst_n) f_reset_q <= 1'b1;
    f_match_q <= i_rst_n && i_check_capture_valid && (f_found || f_absorb_hit);
    f_can_q <= i_rst_n && i_check_capture_valid && f_found && f_full && !f_absorb_hit;
    f_wait_q <= i_rst_n && i_check_capture_valid && f_found && !f_full;
    // A forward to a scalar load holds its dword at bit 0, one to a capability
    // load the whole granule.
    f_bytes_q <= ld_cap ? '1 : FBytes'(f_lane[7:0] | f_lane[FBytes-1-:8]);
    f_data_q <= (FBytes * 8)'({
      data_q[f_win][{i_check_addr[4], 1'b1}], data_q[f_win][i_check_addr[4:3]]
    });
    // Bytes of the dword, none of them the load's, in an entry; in an entry
    // younger than the winner; and in the write absorbed beside the check.
    f_beside_q <= i_rst_n && i_check_capture_valid && f_dword && !f_found && !f_absorb_dword;
    f_younger_q <= f_younger;
    f_absorb_beside_q <= f_absorb_dword && !f_absorb_hit;
  end
  always_comb begin
    p_scan_veto : assert (o_fill_veto == (f_dword || f_absorb_dword));
    p_scan_winner : assert (found == f_found && (!f_found || win == f_win));
    if (f_edge_q) begin
      p_scan_match : assert (o_forward.match == f_match_q);
      p_scan_forward : assert (o_forward.can_forward == f_can_q);
      p_scan_wait : assert (fwd_wait_q == f_wait_q);
      p_scan_bytes : assert (!f_can_q || f_bytes_equal);
    end
    if (f_reset_q && i_rst_n) begin
      // A load of other bytes passes an entry that has not begun to drain, and
      // does not force it to.
      c_scan_beside :
      cover (f_beside_q && !o_forward.match && !fwd_wait_q && count_q == CntW'(1) &&
             pend_q[head_q] != 4'd0 && inflight_q == 2'd0 && !drain_now);
      c_scan_older_forward : cover (f_can_q && f_younger_q);
      c_scan_partial_wait : cover (f_wait_q && fwd_wait_q);
      c_scan_forward_beside_absorb : cover (f_can_q && f_absorb_beside_q);
      // The drain has left the buffer and its done has not come back.
      c_scan_veto_until_done :
      cover (o_fill_veto && !f_absorb_dword && count_q == CntW'(1) &&
             pend_q[head_q] == 4'd0 && !dr_en_q && inflight_q == 2'd1);
    end
  end
  if (riscv_pkg::RVY) begin : gen_f_scan_rvy
    // The shapes of a capability store and load (store_queue
    // p_rvy_cap_store_shape), and a scalar store writes at least one byte.
    always_comb begin
      if (i_sq_write_en && i_sq_write_cap)
        assume (i_sq_write_addr[3:0] == '0 && i_sq_write_byte_en == 8'hff && !i_sq_write_zero);
      if (i_sq_write_en && !i_sq_write_zero) assume (|i_sq_write_byte_en);
      if (i_check_cap)
        assume (i_check_addr[3:0] == '0 && i_check_size == riscv_pkg::MEM_SIZE_DOUBLE);
    end
    // Check a symbolic byte and its valid bit across one update from any
    // state. Allocation clears the other masks. A merge preserves bytes
    // outside the strobe, and a capability also writes the high dword.
    (* anyconst *) logic [IdxW-1:0] f_row;
    (* anyconst *) logic [1:0] f_dw;
    (* anyconst *) logic [2:0] f_offset;
    wire [7:0] f_byte = data_q[f_row][f_dw][f_offset*8+:8];
    wire f_valid = mask_q[f_row][f_dw][f_offset];
    logic [7:0] f_byte_q;
    logic f_valid_q;
    always_ff @(posedge i_clk) begin
      f_byte_q  <= f_byte;
      f_valid_q <= f_valid;
      if (alloc && tail == f_row) begin
        f_valid_q <= !i_sq_write_zero && sq_dw == f_dw && i_sq_write_byte_en[f_offset];
        if (sq_dw == f_dw) f_byte_q <= i_sq_write_data[f_offset*8+:8];
      end else if (merge && yng == f_row && sq_dw == f_dw && i_sq_write_byte_en[f_offset]) begin
        f_valid_q <= 1'b1;
        f_byte_q  <= i_sq_write_data[f_offset*8+:8];
      end
      if (((alloc && tail == f_row) || (merge && yng == f_row)) && in_cap && sq_dw_hi == f_dw) begin
        f_valid_q <= 1'b1;
        f_byte_q  <= i_sq_write_hi[f_offset*8+:8];
      end
    end
    always_comb if (f_edge_q) p_scan_gather : assert ({f_valid, f_byte} == {f_valid_q, f_byte_q});

    logic f_cap_q, f_ctag_q, f_high_q, f_absorb_high_q;
    // The high dword of a capability store, met by a scalar load of that dword,
    // and a younger scalar store to the other dword of a capability load's
    // granule, above an older entry whose lane is set.
    logic f_lane_below;
    always_comb begin
      f_lane_below = 1'b0;
      for (int i = 0; i < DEPTH; i++)
      if (v_q[i] && !zero_q[i] && sec_q[i] == i_check_addr[XLEN-1:5] && IdxW'(i) != f_win)
        f_lane_below |= ent_cap[i][i_check_addr[4]];
    end
    always_ff @(posedge i_clk) begin
      f_cap_q <= ld_cap;
      f_ctag_q <= gen_rvy_lanes.ctag_q[f_win][i_check_addr[4]];
      f_absorb_high_q <= i_rst_n && f_absorb_dword && in_cap && !ld_cap && i_check_addr[3];
      f_high_q <= i_rst_n && i_check_capture_valid && ld_cap && f_found && !f_full &&
          f_lane_below && f_win_high_only;
    end
    always_comb begin
      if (f_edge_q) begin
        p_scan_tag :
        assert (!(f_can_q && f_cap_q) || o_forward.data[riscv_pkg::YMemW-1] == f_ctag_q);
      end
      if (f_reset_q && i_rst_n) begin
        c_scan_high_absorbed : cover (f_absorb_high_q);
        c_scan_high_newer : cover (f_high_q && o_forward.match && !o_forward.can_forward);
      end
    end
  end
`elsif FORMAL
  // ===========================================================================
  // Formal properties (formal/store_wbuf.sby)
  // ===========================================================================
  // One symbolic byte, f_addr. The harness side of the environment is assumed
  // here for the standalone tasks. The SQ needs the previous cycle's credit
  // and the oldest launched drain can wait arbitrarily long for completion.
  // The response diagnostic also allows serial pass-through writes, with
  // next-cycle scalar drain replies and arbitrary delay for a zero write.
  // The wrapper diagnostic supplies a real SQ and tracks router replies.
  //   - no lost store: an entry that holds the byte has written it before it
  //     frees;
  //   - no reordering: the drain writes of the byte carry strictly increasing
  //     absorption sequence numbers, and each carries its entry's value;
  //   - forwarding exact: while an entry holds the byte, or a write of it is
  //     absorbed, a load of the byte matches, and a forward carries the
  //     latest absorbed value;
  //   - pending covers every buffered store; drains follow L1D credit.
  (* anyconst *) logic [XLEN-1:0] f_addr;
  logic f_past_q = 1'b0;
  always_ff @(posedge i_clk) f_past_q <= 1'b1;
  always_comb if (!f_past_q) assume (!i_rst_n);

  // Count beats seen at the router, independently of the internal decisions
  // and their last-beat FIFO. At most one response per cycle, never for a
  // beat just arriving on the port. No fairness or maximum delay assumption.
  logic [1:0] f_outstanding_q;
`ifdef WRAPPER_MEMORY_BOUNDARY
  localparam bit TrackPass = 1;
`elsif WBUF_RESPONSE_PROOF
  localparam bit TrackPass = 1;
`else
  localparam bit TrackPass = 0;
`endif
  // The serial paths have separate reply owners. A pass completion cannot
  // retire a drain or return its credit. Count launches at the router pins.
  wire f_pass_done = TrackPass && i_write_done && f_outstanding_q == 0;
  wire f_drain_done = i_write_done && !f_pass_done;
  logic [2:0] f_pass_debt_q;
  always_ff @(posedge i_clk)
    if (!i_rst_n) f_pass_debt_q <= '0;
    else f_pass_debt_q <= f_pass_debt_q + 3'(o_write_en && !o_drain_write) - 3'(f_pass_done);
  logic f_ready_q, f_l1d_ready_q, f_waits_q, f_absorb_q;
  always_ff @(posedge i_clk) begin
    f_ready_q <= o_sq_store_ready;
    f_l1d_ready_q <= i_l1d_store_ready;
    f_waits_q <= i_rst_n && i_sq_waits_drain;
    f_absorb_q <= i_rst_n && absorb;
    if (!i_rst_n) f_outstanding_q <= '0;
    else f_outstanding_q <= f_outstanding_q + 2'(o_drain_write) - 2'(f_drain_done);
  end
`ifdef WRAPPER_MEMORY_BOUNDARY
  // The wrapper supplies the real SQ and the router reply model.
`elsif WBUF_RESPONSE_PROOF
  `include "store_wbuf_responses.svh"
`else
  always_comb begin
    assume (!i_sq_write_sc && !i_sq_write_is_mmio && i_sq_write_is_cached);
    if (i_sq_write_en) assume (f_ready_q && i_rst_n);
    // Every write and load lies in the symbolic byte's 128-byte window, so
    // entries, merges and conflicts meet it (the rest of an address only
    // selects equal or unequal sectors, which this window covers).
    if (i_sq_write_en) assume (i_sq_write_addr[XLEN-1:7] == f_addr[XLEN-1:7]);
    if (i_check_capture_valid) assume (i_check_addr[XLEN-1:7] == f_addr[XLEN-1:7]);
    if (i_sq_write_en && i_sq_write_zero)
      assume (i_sq_write_byte_en == 8'hff && i_sq_write_addr[5:0] == 6'd0);
    if (i_rst_n && i_write_done) assume (f_outstanding_q != 0);
    assume (!i_write_error);
    // RVY: a capability store is one granule-aligned doubleword write with
    // every byte enabled (store_queue p_rvy_cap_store_shape), and a
    // capability load reads an aligned granule.
    if (i_sq_write_en && riscv_pkg::RVY && i_sq_write_cap)
      assume (i_sq_write_addr[3:0] == '0 && i_sq_write_byte_en == 8'hff &&
              i_sq_write_size == riscv_pkg::MEM_SIZE_DOUBLE && !i_sq_write_zero);
    if (i_sq_write_en && riscv_pkg::RVY && !i_sq_write_cap) assume (!i_sq_write_ctag);
    // Every store writes at least one byte; a write of none would touch no
    // granule and still clear a lane it merges into.
    if (i_sq_write_en && riscv_pkg::RVY && !i_sq_write_zero) assume (|i_sq_write_byte_en);
    if (i_check_capture_valid && riscv_pkg::RVY && i_check_cap)
      assume (i_check_addr[3:0] == '0 && i_check_size == riscv_pkg::MEM_SIZE_DOUBLE);
  end
`endif

  // Does a write cover the symbolic byte, and with which value?
  // RVY: a capability write covers both dwords of its granule, the high one
  // from its high-dword lane.
  wire f_sq_hits = i_sq_write_zero ?
      i_sq_write_addr[XLEN-1:6] == f_addr[XLEN-1:6] :
      (riscv_pkg::RVY && i_sq_write_cap) ? i_sq_write_addr[XLEN-1:4] == f_addr[XLEN-1:4] :
      i_sq_write_addr[XLEN-1:3] == f_addr[XLEN-1:3] && i_sq_write_byte_en[f_addr[2:0]];
  wire [7:0] f_sq_val = i_sq_write_zero ? 8'd0 :
      (riscv_pkg::RVY && i_sq_write_cap && f_addr[3]) ? i_sq_write_hi[f_addr[2:0]*8+:8] :
      i_sq_write_data[f_addr[2:0]*8+:8];
  wire f_dr_hits = o_write_zero ?
      o_write_addr[XLEN-1:6] == f_addr[XLEN-1:6] :
      (riscv_pkg::RVY && o_write_cap) ? o_write_addr[XLEN-1:4] == f_addr[XLEN-1:4] :
      o_write_addr[XLEN-1:3] == f_addr[XLEN-1:3] && o_write_byte_en[f_addr[2:0]];
  wire [7:0] f_dr_val = o_write_zero ? 8'd0 :
      (riscv_pkg::RVY && o_write_cap && f_addr[3]) ? o_write_hi[f_addr[2:0]*8+:8] :
      o_write_data[f_addr[2:0]*8+:8];

  logic [7:0] f_seq_q, f_latest_q, f_written_seq_q;
  logic f_any_q;
  logic [DEPTH-1:0] f_has_q, f_done_q;
  logic [7:0] f_eseq_q[DEPTH];
  logic [7:0] f_eval_q[DEPTH];
  // The drain on the bus this cycle came from the entry chosen a cycle ago.
  logic [IdxW-1:0] f_fire_idx_q;
  wire [IdxW-1:0] f_bus_idx = f_fire_idx_q;
`ifdef WRAPPER_MEMORY_BOUNDARY
  // The real SQ drives this instance. The wrapper tracks response debt.
  logic [DEPTH-1:0] f_merged_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) f_merged_q <= '0;
    else begin
      if (f_past_q && $past(i_rst_n && zero_inflight_q && i_write_done))
        p_wbuf_zero_pop : assert (head_q == $past(head_q) + IdxW'(1));
      if (alloc) f_merged_q[tail] <= 0;
      if (merge) f_merged_q[yng] <= 1;
      c_wbuf_merged_lookup :
      cover (dr_en_q && f_merged_q[f_fire_idx_q] &&
          i_check_capture_valid && i_check_addr[XLEN-1:3] == o_write_addr[XLEN-1:3]);
    end
  end
`endif
  // At launch the sealed entry's pending mask already excludes this beat.
  // Remember the two most recent launches. With one response owed the newest
  // beat completes, with two the previous one does, even on a refill cycle.
  logic [1:0] f_last_q;
  logic [IdxW-1:0] f_recent_idx_q, f_previous_idx_q;
  logic f_zero_q;
  always_ff @(posedge i_clk) begin
    if (o_drain_write) begin
      f_last_q <= {f_last_q[0], pend_q[f_bus_idx] == 4'd0};
      f_previous_idx_q <= f_recent_idx_q;
      f_recent_idx_q <= f_bus_idx;
      f_zero_q <= o_write_zero;
    end
  end
  wire f_last_done = f_drain_done && f_last_q[f_outstanding_q==2];
  wire [IdxW-1:0] f_oldest_idx = f_outstanding_q == 2 ? f_previous_idx_q : f_recent_idx_q;
  wire f_cursor_ready = f_waits_q && d_avail && !d_zero && !zero_inflight_q &&
      i_l1d_store_ready && (inflight_q < 2 || f_drain_done) &&
      (!TrackPass || (f_pass_debt_q == 0 && !pass));
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      f_seq_q <= '0;
      f_any_q <= 1'b0;
      f_written_seq_q <= '0;
      f_has_q <= '0;
      f_done_q <= '0;
    end else begin
      if (absorb && f_sq_hits) begin
        f_seq_q <= f_seq_q + 8'd1;
        f_latest_q <= f_sq_val;
        f_any_q <= 1'b1;
      end
      if (alloc) begin
        f_has_q[tail]  <= f_sq_hits;
        f_done_q[tail] <= 1'b0;
        f_eseq_q[tail] <= f_seq_q + 8'd1;
        f_eval_q[tail] <= f_sq_val;
      end else if (merge && f_sq_hits) begin
        f_has_q[yng]  <= 1'b1;
        f_eseq_q[yng] <= f_seq_q + 8'd1;
        f_eval_q[yng] <= f_sq_val;
      end
      if (dr_en_q && f_dr_hits) begin
        f_written_seq_q <= f_eseq_q[f_bus_idx];
        f_done_q[f_bus_idx] <= 1'b1;
      end
    end
    if (fire) f_fire_idx_q <= dptr_q;
  end

  logic [CntW-1:0] f_valid_count;
  always_comb begin
    f_valid_count = '0;
    for (int i = 0; i < DEPTH; i++) f_valid_count = f_valid_count + CntW'(v_q[i]);
  end
  logic [DEPTH-1:0] f_held;
  always_comb for (int i = 0; i < DEPTH; i++) f_held[i] = v_q[i] && f_has_q[i];

  // The load check: a load whose bytes include f_addr.
  wire [7:0] f_ld_mask = riscv_pkg::mem_strobe_for(2'(i_check_size), i_check_addr[2:0]);
  wire f_ld_hits = (riscv_pkg::RVY && i_check_cap) ? i_check_addr[XLEN-1:4] == f_addr[XLEN-1:4] :
      i_check_addr[XLEN-1:3] == f_addr[XLEN-1:3] && f_ld_mask[f_addr[2:0]];
  logic f_chk_q, f_chk_held_q, f_chk_absorb_q, f_chk_cap_q;
  logic [7:0] f_chk_val_q;
  always_ff @(posedge i_clk) begin
    f_chk_q <= i_rst_n && i_check_capture_valid && f_ld_hits;
    f_chk_cap_q <= riscv_pkg::RVY && i_check_cap;
    f_chk_held_q <= |f_held;
    f_chk_absorb_q <= absorb && f_sq_hits;
    f_chk_val_q <= f_latest_q;
  end

  // The forwarded byte at f_addr: a capability forward holds the granule.
  wire [7:0] f_fwd_byte = (riscv_pkg::RVY && f_chk_cap_q) ? o_forward.data[f_addr[3:0]*8+:8] :
      o_forward.data[f_addr[2:0]*8+:8];
  always_comb
    if (f_past_q && i_rst_n) begin
      // Drains: with credit, at most two outstanding, a zero write alone.
      if (dr_en_q) begin
        p_drain_after_credit : assert (f_l1d_ready_q);
        p_drain_value :
        assert (!f_dr_hits || (f_has_q[f_bus_idx] && f_dr_val == f_eval_q[f_bus_idx]));
        p_drain_order : assert (!f_dr_hits || f_eseq_q[f_bus_idx] > f_written_seq_q);
        p_drain_valid : assert (v_q[f_bus_idx]);
      end
      p_inflight_bound : assert (inflight_q <= 2'd2);
      p_inflight_exact : assert (3'(inflight_q) == 3'(f_outstanding_q) + 3'(o_drain_write));
      p_zero_alone : assert (!o_drain_write || f_outstanding_q == 0 || !(o_write_zero || f_zero_q));
      p_held_until_done : assert (f_outstanding_q == 0 || (head_q == f_oldest_idx && v_q[head_q]));
      p_free_on_last_done : assert ((own_done && last_fifo_q[0]) == f_last_done);
      p_sq_done_owner : assert (o_sq_write_done == (f_absorb_q || f_pass_done));
      p_cursor_forces_drain : assert (!f_cursor_ready || fire);
      p_count_bound : assert (count_q <= CntW'(DEPTH));
      p_pending_covers : assert (!(|v_q) || o_sq_store_pending);
      p_count_matches : assert (f_valid_count == count_q);
      // An entry that held the byte has written it before it frees.
      for (int i = 0; i < DEPTH; i++)
      if (f_has_q[i] && v_q[i] && pend_q[i] == 4'd0 && !sealed_q[i])
        assert (1'b0);  // an unsealed entry with the byte is pending
      // Forwarding.
      if (f_chk_q && f_chk_held_q) p_held_matches : assert (o_forward.match);
      if (f_chk_q && f_chk_absorb_q) p_absorb_matches : assert (o_forward.match);
      if (f_chk_q && o_forward.can_forward)
        p_forward_latest : assert (f_chk_held_q && !f_chk_absorb_q && f_fwd_byte == f_chk_val_q);
    end
  // No lost store: freeing an entry that held the byte requires its write.
  always_ff @(posedge i_clk)
    if (f_past_q && i_rst_n && own_done && last_fifo_q[0] && f_has_q[head_q])
      p_free_after_write : assert (f_done_q[head_q]);
  // The latest absorbed value of the byte is in memory once nothing holds it.
  logic [7:0] f_mem_q;
  logic f_mem_valid_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) f_mem_valid_q <= 1'b0;
    else if (dr_en_q && f_dr_hits) begin
      f_mem_q <= f_dr_val;
      f_mem_valid_q <= 1'b1;
    end
  end
  always_comb
    if (f_past_q && i_rst_n && f_any_q && !(|f_held) && !(absorb && f_sq_hits))
      p_latest_in_memory : assert (f_mem_valid_q && f_mem_q == f_latest_q);

  // RVY: the capability tag of the symbolic byte's granule. The tag in
  // memory is set by a capability write with its tag and cleared by any
  // other write of the granule; once no entry holds a byte of the granule it
  // equals the tag of the last absorbed write of the granule, and a forward to
  // a capability load carries that tag.
  if (riscv_pkg::RVY) begin : gen_f_rvy_tag
    wire [XLEN-1:4] f_g = f_addr[XLEN-1:4];
    wire f_sq_g = i_sq_write_zero ? i_sq_write_addr[XLEN-1:6] == f_addr[XLEN-1:6] :
        i_sq_write_addr[XLEN-1:4] == f_g && (i_sq_write_cap || |i_sq_write_byte_en);
    wire f_dr_g = o_write_zero ? o_write_addr[XLEN-1:6] == f_addr[XLEN-1:6] :
        o_write_addr[XLEN-1:4] == f_g && |o_write_byte_en;
    logic f_tag_latest_q, f_tag_any_q, f_mem_tag_q, f_mem_tag_valid_q, f_chk_tag_q;
    logic [DEPTH-1:0] f_g_held;
    always_comb
      for (int i = 0; i < DEPTH; i++)
        f_g_held[i] = v_q[i] && (zero_q[i] ? sec_q[i][SecW-1:1] == f_addr[XLEN-1:6] :
          sec_q[i] == f_addr[XLEN-1:5] &&
          |{mask_q[i][{f_addr[4], 1'b1}], mask_q[i][{f_addr[4], 1'b0}]});
    always_ff @(posedge i_clk) begin
      if (!i_rst_n) begin
        f_tag_any_q <= 1'b0;
        f_mem_tag_valid_q <= 1'b0;
      end else begin
        if (absorb && f_sq_g) begin
          f_tag_latest_q <= in_cap && i_sq_write_ctag;
          f_tag_any_q <= 1'b1;
        end
        if (dr_en_q && f_dr_g) begin
          f_mem_tag_q <= o_write_cap && o_write_ctag;
          f_mem_tag_valid_q <= 1'b1;
        end
      end
      f_chk_tag_q <= f_tag_latest_q;
    end
    always_comb
      if (f_past_q && i_rst_n) begin
        if (f_tag_any_q && !(|f_g_held) && !(absorb && f_sq_g))
          p_tag_latest_in_memory : assert (f_mem_tag_valid_q && f_mem_tag_q == f_tag_latest_q);
        if (f_chk_q && f_chk_cap_q && o_forward.can_forward)
          p_cap_forward_tag : assert (o_forward.data[riscv_pkg::YMemW-1] == f_chk_tag_q);
        if (dr_en_q && o_write_cap)
          p_cap_drain_shape :
          assert (o_write_addr[3:0] == '0 && o_write_byte_en == 8'hff && !o_write_zero);
        if (dr_en_q && !o_write_cap) p_scalar_drain_no_tag : assert (!o_write_ctag);
      end
    always_ff @(posedge i_clk)
      if (f_past_q && i_rst_n) begin
        c_cap_drain : cover (dr_en_q && o_write_cap && o_write_ctag && f_dr_g);
        c_cap_forward : cover (f_chk_q && f_chk_cap_q && o_forward.can_forward && f_chk_tag_q);
        c_lane_cleared :
        cover (merge && !in_cap && ent_cap[yng][sq_dw[1]] && i_sq_write_addr[XLEN-1:4] == f_g);
      end
  end

  // An idle cycle with an acknowledgement owed distinguishes a late response
  // from a next-cycle response, including after the final launch.
  logic f_delayed_q;
  always_ff @(posedge i_clk)
    f_delayed_q <= i_rst_n && f_outstanding_q != 0 && !o_drain_write && !i_write_done;
  always_ff @(posedge i_clk)
    if (f_past_q && i_rst_n) begin
      c_merge : cover (merge && f_sq_hits);
      c_forward : cover (f_chk_q && o_forward.can_forward);
      c_absorb_match : cover (f_chk_q && f_chk_absorb_q && !f_chk_held_q);
      c_full : cover (count_q == CntW'(DEPTH));
      c_two_out : cover (inflight_q == 2'd2);
`ifndef WBUF_RESPONSE_PROOF
      // This pair needs delayed scalar replies. The serial response task
      // requires next-cycle scalar service and exercises delayed zeros.
      c_two_waiting : cover (f_outstanding_q == 2 && !i_write_done);
      c_pop_refill : cover (f_delayed_q && f_outstanding_q == 2 && i_write_done && fire);
`endif
      c_late_last_done :
      cover (f_delayed_q && f_outstanding_q == 1 && f_last_done && count_q == 1 &&
             !o_drain_write && !absorb && !i_l1d_store_pending);
      c_cursor_beats_gather_and_yield :
      cover (f_cursor_ready && fire && lq_blocked_q && count_q == 1 && dptr_is_yng &&
             !sealed_q[dptr_q] && idle_q < IdleW'(GATHER) && !fwd_wait_q &&
             head_wait_q < AgeW'(AGE_MAX) && !absorb);
      c_zero_drain : cover (dr_en_q && o_write_zero);
      c_yield : cover (lq_blocked_q && d_avail && !fire && i_l1d_store_ready);
    end

  // A credit can refer to the preceding drain across a bubble.
`ifdef FV115
  logic fv_claim, fv_plain, fv_gap, fv_more;
  logic [XLEN-1:5] fv_sector;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      fv_claim <= 0;
      fv_plain <= 0;
      fv_gap <= 0;
      fv_more <= 0;
      fv_sector <= '0;
    end else begin
      fv_claim <= o_next_same;
      fv_gap   <= o_next_same && !o_drain_write;
      fv_more  <= o_drain_write && o_write_more && !o_write_zero;
      if (o_drain_write) begin
        fv_sector <= o_write_addr[XLEN-1:5];
        fv_plain  <= !o_write_zero;
      end
      if (f_past_q) begin
        if (o_next_same) p_claim_plain : assert (o_drain_write ? !o_write_zero : fv_plain);
        if (fv_claim && o_drain_write)
          p_claim_sector : assert (!o_write_zero && o_write_addr[XLEN-1:5] == fv_sector);
        c_claim_gap : cover (fv_gap && o_drain_write);
        c_more_other :
        cover (fv_more && o_drain_write && !o_write_zero && o_write_addr[XLEN-1:5] != fv_sector);
      end
    end
  end
`endif
`endif

`ifdef WBUF_FILL_VETO_PROOF
  // The reference of formal/tomasulo_wbuf_fill.sby. Read every entry
  // and the absorbed write at the address of the read itself.
  logic f_wbuf_run_q = 1'b0;
  always_ff @(posedge i_clk) f_wbuf_run_q <= 1'b1;
  logic f_entries_cached;
  always_comb begin
    f_entries_cached = 1'b1;
    o_f_held_beat[0] = 1'b0;
    o_f_held_beat[1] = i_sq_write_en && i_sq_write_is_cached && !i_sq_write_sc &&
        !i_sq_write_is_mmio && (i_sq_write_zero ?
        i_sq_write_addr[XLEN-1:6] == i_f_read_addr[XLEN-1:6] :
        i_sq_write_addr[XLEN-1:3] == i_f_read_addr[XLEN-1:3]);
    for (int e = 0; e < DEPTH; e++)
    if (v_q[e]) begin
      if (zero_q[e] ? sec_q[e][SecW-1:1] == i_f_read_addr[XLEN-1:6] :
          sec_q[e] == i_f_read_addr[XLEN-1:5] && mask_q[e][i_f_read_addr[4:3]] != 8'h00)
        o_f_held_beat[0] = 1'b1;
      if (!riscv_pkg::pma_cached_ok({sec_q[e], 5'b0})) f_entries_cached = 1'b0;
    end
    if (f_wbuf_run_q && i_rst_n) p_fill_entries_cached : assert (f_entries_cached);
  end
`endif

`ifndef SYNTHESIS
`ifndef FORMAL
  // Random start leaves registers and resets arbitrary, and a clock edge can
  // come before reset: check only after reset has been sampled.
  logic sim_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (!i_rst_n) sim_reset_seen_q <= 1'b1;
  always @(posedge i_clk)
    if (sim_reset_seen_q && i_rst_n) begin
      if (pass)
        p_pass_alone :
        assert (o_empty && !dr_en_q && inflight_q == 2'd0)
        else $error("store_wbuf: pass-through write beside buffered stores");
      if (absorb)
        p_absorb_room :
        assert (count_q < CntW'(DEPTH) || merge)
        else $error("store_wbuf: absorbed write without room");
      if (unused_drain_error)
        p_drain_no_error :
        assert (1'b0)
        else $error("store_wbuf: write error with a buffered write in flight");
      if (i_write_done && inflight_q == 2'd0)
        p_pass_done_owned :
        assert (pt_inflight_q != 3'd0)
        else $error("store_wbuf: write done with nothing outstanding");
      if (absorb_done_q) p_done_exclusive : assert (!pt_done);
    end
`endif
`endif

endmodule
