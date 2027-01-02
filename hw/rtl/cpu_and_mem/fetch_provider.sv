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
 * Instruction fetch provider for the PMA-selected memory tier. Cached
 * requests use two parity-mapped line slots before L1I; strict uncached requests
 * use two 8-byte slots connected to the outgoing AXI master. Filled words
 * receive their predecode sideband through imem_predecode_line.
 *
 * The owed request uses the virtual PC as its identity and holds the physical
 * word pair, required width, faults, and prefetch permission. An unresolved
 * request starts no fill and re-samples the live PC with its translation result.
 * Faulted words need no fill. Payload, served tags, and readiness register
 * together; publication requires the served virtual and physical request to
 * match the next owed request. A held window cannot publish across a retarget,
 * even when its VA is unchanged. Invalidation expires the saved translation
 * and suppresses publication on the invalidating cycle itself.
 *
 * i_retarget covers explicit redirects, served-window resteers, trap, xRET, and
 * FENCE-class flushes, and collapsed-lead transfers that clear entry-line
 * realignment onto a fetch-line boundary. It also re-latches an unchanged VA
 * after translation, cache, or required-width state changes. Other accepted F0
 * steering advances through ordinary progress; an unresolved ask follows the
 * live translation sample.
 *
 * With PAIRED_PROVIDER, a fault-free page crossing may span two memory
 * tiers. Each provider fills and presents only its own word in that case.
 * The caller holds the PC until both parts are valid and joins their data,
 * sideband and fault bits using the registered per-word provider selects.
 * Each port advances on its own valid, so the caller must also retarget
 * both ports when changing split windows, even if the owners stay the same.
 *
 * Each slot has one fill engine. The window's two lines can fill concurrently.
 * A non-straddling window may prefetch the following line. A straddling
 * window can publish on word 0 alone when the request permits realignment.
 * Complete entry or predicted windows require word 1 as well. The registered
 * word-1 certificate lets F1 retain a complete prediction when both words
 * are present. Sequential streams realign after their entry line. Retargeted fills
 * complete into their slots because the line port cannot abort. Invalidation
 * discards pending fills so pre-fence.i data cannot revalidate a slot.
 * Strict uncached retargets also discard buffered bytes and pending fills.
 * Only a coincident error still owed at the same PC can survive that discard.
 *
 * Replaced slot lines enter a VICTIM_LINES-deep store. A hit copies back in one
 * cycle and frees its entry. Evictions use a free entry before round-robin
 * replacement, preserving enclosing-loop lines when an inner loop frees space.
 * The two slots and victim store hold 2 + VICTIM_LINES lines, including the
 * prefetched line after a loop. Straight-line loops of up to VICTIM_LINES lines
 * re-enter without L1I traffic; the default six-entry store also holds a
 * seven-line loop plus its prefetch. Invalidation drops slots and victim lines.
 *
 * DIRECT_LOOKUP instead uses that storage as a direct-mapped instruction
 * cache, read directly when forming a window. Successful fills remain there
 * until conflict replacement or invalidation; there is no copy/eviction step.
 * For direct Normal memory the response, its predecode, physical identity,
 * error ownership and discard state travel together for one clock before
 * installation. The engine stays occupied through that clock. A concurrent
 * invalidate drops the line at either edge. Resident hits use the arrays
 * directly. Strict uncached requests bypass the return register.
 * Ordinary fills remain parity-mapped. After a published xRET, a registered
 * xRET retarget (i_retarget && i_xret_retarget) spends the hint to arm refill
 * priority, letting a missing cached demand use the idle opposite engine while
 * an unrelated fill drains; intervening non-xRET retargets leave the hint
 * intact. Direct fault records are indexed by physical parity and retain only
 * owned errors; a late unrelated success or abandoned failure cannot overwrite
 * a live demand fault. Errors expire when their candidate window is abandoned,
 * including accepted branch steering. An error response for an abandoned line
 * drains without retaining a fault; an owned error remains visible until
 * recovery or progress.
 */
module fetch_provider #(
    parameter int unsigned LINE_BYTES = 32,
    parameter bit ENABLE_RESPONSE_ERRORS = 1'b0,
    // Uncached instruction memory uses 8-byte windows and no victim store.
    // The caller forbids prefetch and supplies PMA faults for device regions.
    parameter bit CACHED_PROVIDER = 1'b1,
    // Line-port transaction id width. Each slot's fill engine keeps one fill
    // in flight, tagged with the slot number (ids 0 and 1); the echo is
    // checked in simulation.
    parameter int unsigned LINE_ID_BITS = 3,
    // Victim-store depth, or direct-cache line count with DIRECT_LOOKUP.
    // Zero disables the victim store; the direct cache requires a power of two.
    parameter int unsigned VICTIM_LINES = 6,
    parameter bit DIRECT_LOOKUP = 1'b0,
    // The front end's realign boundary: a window at the last word of such a
    // line may publish word 0 alone unless i_need_word1 is set. Must match
    // fetch_pc_decoupled and if_stage.
    parameter int unsigned FETCH_LINE_BYTES = 32,
    // The caller supplies a second provider for cross-tier fetch windows.
    parameter bit PAIRED_PROVIDER = 1'b0
) (
    input logic i_clk,
    input logic i_rst,

    // Virtual request address. Registered i_fetch_replay_consume identifies
    // last cycle's replay consumption, so its PC advance is not a redirect.
    // The core holds o_pc at the owed request throughout the replay stall.
    input logic [riscv_pkg::XLEN-1:0] i_pc,
    // Physical request corresponding to i_pc. The two aligned words
    // have consecutive page offsets modulo the page size. Their page
    // numbers may be unrelated at a page crossing.
    input logic [riscv_pkg::PhysAddrBits-1:0] i_pa0,
    input logic [riscv_pkg::PhysAddrBits-1:0] i_pa1,
    input logic i_pa_valid,
    input logic i_fault0,
    input logic i_fault0_page,
    input logic i_fault1,
    input logic i_fault1_page,
    input logic i_line_after_ok,
    // if_stage's registered cached-retarget pulse (see the header). Ordinary
    // F0 BTB steering advances PC through normal progress; explicit redirects,
    // F1 resteers, and collapsed-lead boundary entry reloads pulse i_retarget.
    input logic i_retarget,
    // Registered xRET-redirect qualifier paired with i_retarget. Only an xRET
    // retarget spends the locally observed xRET refill-priority hint; other
    // retargets leave it armed until the next xRET retarget, fence.i
    // (i_invalidate), or reset. The same holds if a published xRET never
    // redirects (it traps, an interrupt wins arm 1 in the same cycle, or a
    // debug entry takes it).
    input logic i_xret_retarget = 1'b0,
    // Optional replay-consume qualifier (tied low by the decoupled front end).
    input logic i_fetch_replay_consume,
    // Request both words even at the fetch-line boundary. Capture this with
    // the VA, physical pair and translation flags; live hints cannot change
    // the width of a held request.
    input logic i_need_word1 = 1'b0,
    // Optional pipeline-stall gate (tied low by the decoupled front end, which
    // absorbs back-end stalls in its parcel queue). When asserted, registered
    // stall gates publication without gating fill addresses.
    input logic i_pipeline_stall,
    output logic [63:0] o_instr,
    output logic [riscv_pkg::ImemFetchSidebandWidth-1:0] o_instr_sideband,
    // Payload-aligned metadata in physical {odd, even} order, for timing.
    output logic [7:0] o_pc_metadata_by_parity,
    output logic [3:0] o_pc_pairability_by_parity,
    output logic [1:0] o_slot2_start_valid_lo_by_parity,
    output logic o_instr_bank_sel_r,
    // Payload-aligned S, S+1, and S-1 word tags for IF coverage checks.
    output logic [riscv_pkg::XLEN-3:0] o_served_word,
    output logic [riscv_pkg::XLEN-3:0] o_served_last_word,
    output logic [riscv_pkg::XLEN-3:0] o_served_prev_word,
    output logic o_served_prev_word_valid,
    // Per-word fault flags of the served window ({fault, page kind}). A
    // line-end response can omit word 1 when it was not required; consumers
    // must check o_instr_word1_ready before using that word.
    output logic o_served_fault0,
    output logic o_served_fault0_page,
    output logic o_served_fault1,
    output logic o_served_fault1_page,
    // Registered with the payload and served identity. A set bit certifies
    // resident word-1 bytes or a word-1 fault from this provider. It is only
    // consumed with o_instr_valid; a fault is never a usable instruction.
    output logic o_instr_word1_ready,
    output logic o_instr_valid,
    // Next valid value before reset/invalidate clearing. frost_rvfi_platform
    // applies those clears to its local registered copy on the same edge,
    // and masks that copy with the current invalidate as o_instr_valid does.
    output logic o_instr_valid_next,
    // Passive performance observer: the cache supplies a source-registered
    // "demand miss outstanding" level. This block adds the fetch-progress
    // qualifier so prefetch misses hidden behind a ready window do not count.
    input logic i_l1i_miss_outstanding,
    output logic o_perf_miss_stall,

    // L1I line port (master, read-only: write/wdata/wstrb tied inactive).
    output logic o_line_req_valid,
    input logic i_line_req_ready,
    output logic o_line_req_write,
    output logic [riscv_pkg::PhysAddrBits-1:0] o_line_req_addr,
    output logic [LINE_BYTES*8-1:0] o_line_req_wdata,
    output logic [LINE_BYTES-1:0] o_line_req_wstrb,
    output logic [LINE_ID_BITS-1:0] o_line_req_id,
    input logic i_line_resp_valid,
    input logic i_line_resp_error = 1'b0,
    input logic [LINE_ID_BITS-1:0] i_line_resp_id,
    input logic [LINE_BYTES*8-1:0] i_line_resp_rdata,

    // Drop buffered lines and the saved translation (the FENCE-class flush;
    // reset also invalidates).
    input logic i_invalidate
);

  localparam int unsigned LineBits = LINE_BYTES * 8;
  localparam int unsigned OffsetBits = $clog2(LINE_BYTES);  // 5 for 32 B
  localparam int unsigned LineAddrBits = riscv_pkg::PhysAddrBits - OffsetBits;
  localparam int unsigned WordsPerLine = LINE_BYTES / 4;
  localparam int unsigned WordSelBits = $clog2(WordsPerLine);
  localparam int unsigned SbWidth = riscv_pkg::ImemSidebandWidth;
  localparam int unsigned LineSbBits = WordsPerLine * SbWidth;

  // Strict uncached fetch must reread bytes after a redirect. Keep this
  // separate from an explicit flush, which also discards coincident errors.
  wire uncached_retarget = !CACHED_PROVIDER && !DIRECT_LOOKUP && i_retarget;
  wire invalidate = i_invalidate || uncached_retarget;

  // ===========================================================================
  // Owed-ask tracking
  // ===========================================================================
  logic [riscv_pkg::XLEN-1:0] ask_q;  // the VA whose window is owed/presented
  logic [riscv_pkg::XLEN-1:0] pc_prev_q;
  logic accepted_prev_q;

  // A stalled presentation is not consumed. Track acceptance so a redirect
  // after such a presentation is not mistaken for normal PC progress.
  logic accepted_now;
  assign accepted_now = o_instr_valid && !i_pipeline_stall;

  // The ask's physical side, latched with the ask and re-sampled every cycle
  // until the selected-VA result is visible. Refresh the VA as well: a saved
  // window can be accepted while its live translation is invalid, then steer
  // the PC before translation resolves again.
  logic [riscv_pkg::PhysAddrBits-1:0] ask_pa0_q, ask_pa1_q;
  // Straddle and next-line values captured with the physical request.
  logic [LineAddrBits-1:0] ask_line_next_q;
  (* max_fanout = 64 *) logic ask_straddle_q;
  logic ask_pa_valid_q;
  logic ask_fault0_q, ask_fault0_page_q, ask_fault1_q, ask_fault1_page_q;
  logic ask_after_ok_q;
  logic ask_need_word1_q;
  logic load_split, ask_split_q, fetch_split;
  wire load_cached0 = riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(i_pa0));
  wire owns_line0 = CACHED_PROVIDER == riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(ask_pa0_q));
  assign load_split = PAIRED_PROVIDER && (load_cached0 != riscv_pkg::fetch_word1_cached(
      load_cached0, i_pa1, i_pa_valid, i_fault0, i_fault1
  ));
  assign fetch_split = o_instr_valid ? load_split : ask_split_q;
  logic fetch_need_word1;
  assign fetch_need_word1 = o_instr_valid ? i_need_word1 : ask_need_word1_q;
  // PC movement after an unaccepted cycle is a redirect unless it follows
  // replay consumption. Ordinary accepted F0 steering instead advances the
  // request through ask_load. Explicit redirects, F1 resteers, and
  // collapsed-lead boundary entry reloads need i_retarget even after
  // acceptance.
  //
  // A faulted leading word can belong to the other provider after a resteer.
  // Re-sync that request when the live PC differs. Also take ownership when
  // translation selects this provider but its owed PA belongs to the other
  // tier. Replay may have masked the PC movement, leaving that inactive ask
  // behind; it can never become publishable here. This includes a cached-page
  // boundary whose next page faults and is presented by the uncached provider.
  // An unresolved ask already reloads. Its stale PA cannot change providers
  // and discard a fault when the translation becomes valid again.
  //
  // Only an owed request compares its faulted VA, so the live lookup and the
  // owed one each have a retarget term that needs no o_instr_valid.
  logic retarget_now, retarget_live, retarget_owed, provider_handoff;
  assign provider_handoff = ask_pa_valid_q && i_pa_valid &&
      (CACHED_PROVIDER == load_cached0) && !owns_line0;
  assign retarget_live = (!accepted_prev_q && !i_fetch_replay_consume && (i_pc != pc_prev_q)) ||
      i_retarget || provider_handoff;
  assign retarget_owed = retarget_live || (ask_fault0_q && (i_pc != ask_q));
  assign retarget_now = o_instr_valid ? retarget_live : retarget_owed;

  // Use the same next request for state update and publication matching.
  // An unresolved physical request re-samples the live translation below.
  // Its VA must follow that sample even when accepted_prev_q masks movement.
  logic [riscv_pkg::XLEN-1:0] ask_d;
  logic ask_load;
  assign ask_load = o_instr_valid || retarget_now || !ask_pa_valid_q;
  assign ask_d = ask_load ? i_pc : ask_q;

  // The ask presented this cycle. Its window is due next cycle, along with the
  // decision on that window's validity.
  logic [riscv_pkg::XLEN-1:0] fetch_addr;
  // Form the live PC's window on a valid cycle to sustain one window per
  // cycle. Otherwise hold the owed request, including through stalls.
  // A retargeted held request still reaches this mux for one cycle, but cannot
  // publish: even an unchanged VA may now name a different PA or fault.
  assign fetch_addr = o_instr_valid ? i_pc : ask_q;

  // The physical pair of the window being formed (same select as fetch_addr).
  logic [riscv_pkg::PhysAddrBits-1:0] fetch_pa0, fetch_pa1;
  logic fetch_pa_valid, fetch_fault0, fetch_fault0_page, fetch_fault1, fetch_fault1_page;
  assign fetch_pa0 = o_instr_valid ? i_pa0 : ask_pa0_q;
  assign fetch_pa1 = o_instr_valid ? i_pa1 : ask_pa1_q;
  assign fetch_pa_valid = o_instr_valid ? i_pa_valid : ask_pa_valid_q;
  assign fetch_fault0 = o_instr_valid ? i_fault0 : ask_fault0_q;
  assign fetch_fault0_page = o_instr_valid ? i_fault0_page : ask_fault0_page_q;
  assign fetch_fault1 = o_instr_valid ? i_fault1 : ask_fault1_q;
  assign fetch_fault1_page = o_instr_valid ? i_fault1_page : ask_fault1_page_q;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      ask_q           <= '0;
      pc_prev_q       <= '0;
      accepted_prev_q <= 1'b0;
    end else begin
      ask_q           <= ask_d;
      pc_prev_q       <= i_pc;
      accepted_prev_q <= accepted_now;
    end
  end

  // Candidate line per parity, captured with the same physical request.
  logic [1:0][LineAddrBits-1:0] cand_line_q;
  logic [1:0][LineAddrBits-1:0] load_cand_line;
  logic [LineAddrBits-1:0] load_line0, load_line_next, load_line_after;
  logic load_line_carry;
  assign load_line0 = i_pa0[riscv_pkg::PhysAddrBits-1:OffsetBits];
  assign {load_line_carry, load_line_next} = {1'b0, load_line0} + 1'b1;
  assign load_line_after = (&i_pa0[OffsetBits-1:2]) ?
      i_pa1[riscv_pkg::PhysAddrBits-1:OffsetBits] : load_line_next;
  for (genvar p = 0; p < 2; p++) begin : gen_load_candidate
    assign load_cand_line[p] = (load_line0[0] == 1'(p)) ? load_line0 : load_line_after;
  end

  // Positions are {line parity, word index}. Capture word 1 and the even
  // word's positions with the request for the window muxes.
  localparam int unsigned WordPosBits = WordSelBits + 1;
  logic [WordPosBits-1:0] load_word0_pos, load_word1_pos, load_even_pos;
  logic [WordPosBits-1:0] ask_word1_pos_q, ask_even_pos_q;
  assign load_word0_pos = i_pa0[OffsetBits:2];
  assign load_word1_pos = load_word0_pos + 1'b1;
  assign load_even_pos  = i_pa0[2] ? load_word1_pos : load_word0_pos;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      ask_pa0_q         <= '0;
      ask_pa1_q         <= riscv_pkg::PhysAddrBits'(4);
      ask_line_next_q   <= LineAddrBits'(1);
      ask_straddle_q    <= 1'b0;
      ask_fault0_q      <= 1'b0;
      ask_fault0_page_q <= 1'b0;
      ask_fault1_q      <= 1'b0;
      ask_fault1_page_q <= 1'b0;
      ask_after_ok_q    <= 1'b1;
      ask_need_word1_q  <= 1'b0;
      cand_line_q[0]    <= '0;
      cand_line_q[1]    <= LineAddrBits'(1);
      ask_word1_pos_q   <= WordPosBits'(1);
      ask_even_pos_q    <= '0;
    end else if (ask_load) begin
      ask_pa0_q         <= i_pa0;
      ask_pa1_q         <= i_pa1;
      ask_line_next_q   <= load_line_next;
      ask_straddle_q    <= &i_pa0[OffsetBits-1:2];
      ask_fault0_q      <= i_fault0;
      ask_fault0_page_q <= i_fault0_page;
      ask_fault1_q      <= i_fault1;
      ask_fault1_page_q <= i_fault1_page;
      // A wrapped address can pass PMA as executable low memory. Only a
      // speculative successor uses this permission. A straddle uses PA1.
      ask_after_ok_q    <= i_line_after_ok && !load_line_carry;
      ask_need_word1_q  <= i_need_word1;
      for (int p = 0; p < 2; p++) begin
        cand_line_q[p] <= load_cand_line[p];
      end
      ask_word1_pos_q <= load_word1_pos;
      ask_even_pos_q  <= load_even_pos;
    end
  end

  // Only a paired provider can owe a partial window. A standalone
  // provider always owes the entire request, even while ask_load is low.
  if (PAIRED_PROVIDER) begin : gen_split_request
    always_ff @(posedge i_clk) begin
      if (i_rst) ask_split_q <= 1'b0;
      else if (ask_load) ask_split_q <= load_split;
    end
  end else begin : gen_single_provider
    assign ask_split_q = 1'b0;
  end

  // A flush expires faults as well as data. Retained translation fields are
  // unusable until a fresh live sample supplies their validity again.
  always_ff @(posedge i_clk) begin
    if (i_rst || invalidate) ask_pa_valid_q <= 1'b0;
    else if (ask_load) ask_pa_valid_q <= i_pa_valid;
  end

  // ===========================================================================
  // Two-line fetch buffer (parity-mapped slots) + per-word sideband
  // ===========================================================================
  logic [1:0] slot_valid_q;
  // Fault records carry identity, never executable bytes or victim entries.
  logic [1:0] slot_error_q;
  logic [1:0][LineAddrBits-1:0] slot_line_q;
  logic [1:0][LineBits-1:0] slot_data_q;
  logic [1:0][LineSbBits-1:0] slot_sb_q;

  // A fault belongs to the owed candidate window, including its next line.
  // Accepted F0 steering can abandon that window without i_retarget. Only a
  // resolved reload can rule out the old tag. A short window may still owe
  // the following line's fault while the next PC waits for translation.
  localparam int unsigned LineCmpChunkBits = 3;
  localparam int unsigned LineCmpChunks = (LineAddrBits + LineCmpChunkBits - 1) / LineCmpChunkBits;
  localparam int unsigned LineCmpGroupBits = 6;
  localparam int unsigned LineCmpGroups = (LineCmpChunks + LineCmpGroupBits - 1) / LineCmpGroupBits;
  localparam bit LastLineCmpGroupFolds =
      (LineCmpChunks - (LineCmpGroups - 1) * LineCmpGroupBits) <= 4;

  logic [1:0][LineAddrBits-1:0] fill_line_q;
  logic [1:0] slot_error_owned, fill_error_owned;
  logic [1:0] fill_error_live, fill_error_held;
  wire [LineAddrBits-1:0] load_pa1_line = i_pa1[riscv_pkg::PhysAddrBits-1:OffsetBits];
  wire load_straddle = &i_pa0[OffsetBits-1:2];
  for (genvar p = 0; p < 2; p++) begin : gen_error_owner
    // Used only on ask_load. Keep existing records through a translation
    // gap. Installing a new error below still requires a valid physical match.
    assign slot_error_owned[p] = !i_pa_valid || slot_line_q[p] == load_cand_line[p];
    wire owner_parity = DIRECT_LOOKUP ? fill_line_q[p][0] : 1'(p);
    // Compare registered fill tags against live PA0/PA1 before ask_load
    // arrives, subtracting 1 on the registered side to avoid the live adder.
    wire [LineAddrBits-1:0] fill_line_prev = fill_line_q[p] - LineAddrBits'(1);
    wire fill_eq_line0 = (fill_line_q[p] == load_line0);
    wire fill_eq_next = (fill_line_prev == load_line0);
    wire fill_eq_pa1 = (fill_line_q[p] == load_pa1_line);
    wire fill_eq_after = load_straddle ? fill_eq_pa1 : fill_eq_next;
    assign fill_error_live[p] =
        i_pa_valid && ((load_line0[0] == owner_parity) ? fill_eq_line0 : fill_eq_after);
    assign fill_error_held[p] = ask_pa_valid_q && (fill_line_q[p] == cand_line_q[owner_parity]);
    assign fill_error_owned[p] = ask_load ? fill_error_live[p] : fill_error_held[p];
  end

  // The window's two word addresses (current word + next word), physical.
  // Inside one physical page, aligned word 1 is aligned word 0 + 4; across a
  // translated page boundary it is the mapped next page's base and may be far
  // away.
  logic [riscv_pkg::PhysAddrBits-1:0] win_addr0, win_addr1;
  assign win_addr0 = {fetch_pa0[riscv_pkg::PhysAddrBits-1:2], 2'b00};
  assign win_addr1 = {fetch_pa1[riscv_pkg::PhysAddrBits-1:2], 2'b00};

  logic [LineAddrBits-1:0] win_line0, win_line1;
  assign win_line0 = win_addr0[riscv_pkg::PhysAddrBits-1:OffsetBits];
  assign win_line1 = win_addr1[riscv_pkg::PhysAddrBits-1:OffsetBits];

  localparam int unsigned DirectIndexBits = VICTIM_LINES > 1 ? $clog2(VICTIM_LINES) : 1;
  // A valid direct-cache entry's low line bits are its write index.
  function automatic logic direct_tag_match(input logic [LineAddrBits-1:0] stored_line,
                                            input logic [LineAddrBits-1:0] query_line);
    direct_tag_match = (stored_line >> DirectIndexBits) == (query_line >> DirectIndexBits);
  endfunction

  // ---- Victim store ----------------------------------------------------------
  // Each line lives in one place. Copying frees its victim entry; replacing
  // a slot saves its old line. Do not refetch a line awaiting victim storage.
  localparam int unsigned VictimLines   = (VICTIM_LINES > 0) ? VICTIM_LINES : 1;
  localparam int unsigned VictimPtrBits = (VictimLines > 1) ? $clog2(VictimLines) : 1;
  logic [VictimLines-1:0] vs_valid_q;
  logic [LineAddrBits-1:0] vs_line_q[VictimLines];
  logic [LineBits-1:0] vs_data_q[VictimLines];
  logic [LineSbBits-1:0] vs_sb_q[VictimLines];
  // Normal-memory fills never borrow an engine. Its parity selects a
  // separate write port, so the saved ID gates the write but does
  // not select the payload RAM address. Cached xRET fills can borrow.
  localparam bit SplitBanks = DIRECT_LOOKUP && !CACHED_PROVIDER &&
      VICTIM_LINES >= 4 && LINE_BYTES == 32;
  localparam int unsigned Rows = SplitBanks ? VictimLines / 2 : VictimLines;
  localparam int unsigned RowBits = Rows > 1 ? $clog2(Rows) : 1;
  logic [31:0] direct_data_q[WordsPerLine][Rows];
  logic [SbWidth-1:0] direct_sb_q[WordsPerLine][Rows];
  logic [31:0] odd_data_q[WordsPerLine][Rows];
  logic [SbWidth-1:0] odd_sb_q[WordsPerLine][Rows];

  function automatic logic [31:0] direct_word(input int unsigned w,
                                              input logic [DirectIndexBits-1:0] idx);
    logic [RowBits-1:0] row;
    row = RowBits'(idx >> SplitBanks);
    direct_word = SplitBanks && idx[0] ? odd_data_q[w][row] : direct_data_q[w][row];
  endfunction

  function automatic logic [SbWidth-1:0] direct_sideband(input int unsigned w,
                                                         input logic [DirectIndexBits-1:0] idx);
    logic [RowBits-1:0] row;
    row = RowBits'(idx >> SplitBanks);
    direct_sideband = SplitBanks && idx[0] ? odd_sb_q[w][row] : direct_sb_q[w][row];
  endfunction

  logic clean_present0, clean_present1;
  logic error_present0, error_present1;
  logic present0, present1;
  wire [DirectIndexBits-1:0] direct_idx0 = win_line0[DirectIndexBits-1:0];
  wire [DirectIndexBits-1:0] direct_idx1 = win_line1[DirectIndexBits-1:0];
  // Compare both fault-record parities with the live lines in parallel with a
  // balanced tree, then select by the query line's parity bit.
  (* keep = "true" *) logic [1:0][LineCmpChunks-1:0] win0_err_eq_l1, win1_err_eq_l1;
  (* keep = "true" *) logic [1:0][LineCmpGroups-1:0] win0_err_eq_l2, win1_err_eq_l2;
  logic [1:0] win0_err_match, win1_err_match;
  for (genvar p = 0; p < 2; p++) begin : gen_win_err_cmp
    for (genvar chunk = 0; chunk < LineCmpChunks; chunk++) begin : gen_chunk
      localparam int unsigned FirstBit = chunk * LineCmpChunkBits;
      localparam int unsigned ChunkWidth =
          (LineAddrBits - FirstBit < LineCmpChunkBits) ?
          (LineAddrBits - FirstBit) : LineCmpChunkBits;
      assign win0_err_eq_l1[p][chunk] =
          slot_line_q[p][FirstBit+:ChunkWidth] == load_line0[FirstBit+:ChunkWidth];
      assign win1_err_eq_l1[p][chunk] =
          slot_line_q[p][FirstBit+:ChunkWidth] == load_pa1_line[FirstBit+:ChunkWidth];
    end
    for (genvar grp = 0; grp < LineCmpGroups; grp++) begin : gen_grp
      localparam int unsigned FirstChunk = grp * LineCmpGroupBits;
      localparam int unsigned GroupWidth =
          (LineCmpChunks - FirstChunk < LineCmpGroupBits) ?
          (LineCmpChunks - FirstChunk) : LineCmpGroupBits;
      if (LastLineCmpGroupFolds && (grp == LineCmpGroups - 1)) begin : gen_folded_grp
        assign win0_err_eq_l2[p][grp] =
            slot_valid_q[p] && slot_error_q[p] && (&win0_err_eq_l1[p][FirstChunk+:GroupWidth]);
        assign win1_err_eq_l2[p][grp] =
            slot_valid_q[p] && slot_error_q[p] && (&win1_err_eq_l1[p][FirstChunk+:GroupWidth]);
      end else begin : gen_plain_grp
        assign win0_err_eq_l2[p][grp] = &win0_err_eq_l1[p][FirstChunk+:GroupWidth];
        assign win1_err_eq_l2[p][grp] = &win1_err_eq_l1[p][FirstChunk+:GroupWidth];
      end
    end
    if (LastLineCmpGroupFolds) begin : gen_folded_match
      assign win0_err_match[p] = &win0_err_eq_l2[p];
      assign win1_err_match[p] = &win1_err_eq_l2[p];
    end else begin : gen_plain_match
      assign win0_err_match[p] = slot_valid_q[p] && slot_error_q[p] && (&win0_err_eq_l2[p]);
      assign win1_err_match[p] = slot_valid_q[p] && slot_error_q[p] && (&win1_err_eq_l2[p]);
    end
  end
  // o_instr_valid arrives late, after an invalidation. Look up the live and the
  // owed request side by side and let it select between the results instead of
  // between the addresses. The owed lines are the registered fill candidates:
  // word 0 has the candidate of its own parity, and word 1 shares that line
  // unless the request straddles.
  logic live_error0, live_error1, live_clean0, live_clean1;
  logic owed_error0, owed_error1;
  logic [1:0] cand_clean, cand_error;
  wire [DirectIndexBits-1:0] live_idx0 = load_line0[DirectIndexBits-1:0];
  wire [DirectIndexBits-1:0] live_idx1 = load_pa1_line[DirectIndexBits-1:0];
  wire owed_parity0 = ask_pa0_q[OffsetBits];
  wire owed_parity1 = owed_parity0 ^ ask_straddle_q;
  assign live_error0 = !retarget_live && (load_line0[0] ? win0_err_match[1] : win0_err_match[0]);
  assign live_error1 = !retarget_live && (load_pa1_line[0] ? win1_err_match[1] : win1_err_match[0]);
  assign owed_error0 = !retarget_owed && cand_error[owed_parity0];
  assign owed_error1 = !retarget_owed && cand_error[owed_parity1];
  // Separate clean data hits from fault records so readiness combines them in
  // one final stage. An expiring error record supplies neither bytes nor fault.
  assign live_clean0 = DIRECT_LOOKUP ? (vs_valid_q[live_idx0] && direct_tag_match(
      vs_line_q[live_idx0], load_line0
  )) : slot_valid_q[load_line0[0]] && !slot_error_q[load_line0[0]] &&
      slot_line_q[load_line0[0]] == load_line0;
  assign live_clean1 = DIRECT_LOOKUP ? (vs_valid_q[live_idx1] && direct_tag_match(
      vs_line_q[live_idx1], load_pa1_line
  )) : slot_valid_q[load_pa1_line[0]] && !slot_error_q[load_pa1_line[0]] &&
      slot_line_q[load_pa1_line[0]] == load_pa1_line;
  assign error_present0 = o_instr_valid ? live_error0 : owed_error0;
  assign error_present1 = o_instr_valid ? live_error1 : owed_error1;
  assign clean_present0 = o_instr_valid ? live_clean0 : cand_clean[owed_parity0];
  assign clean_present1 = o_instr_valid ? live_clean1 : cand_clean[owed_parity1];
  assign present0 = error_present0 || clean_present0;
  assign present1 = error_present1 || clean_present1;

  // Positions are {line parity, word index}. IMMU preserves page offsets:
  // fetch_pa1[OffsetBits:2] is fetch_pa0[OffsetBits:2] + 1, including across
  // translated page boundaries. Both request addresses load together.
  // Word 1's carry flips parity. The even word is word 0 when PA bit 2 is
  // clear, else word 1; the odd word stays in word 0's line.
  logic [WordPosBits-1:0] word0_pos, word1_pos, even_pos, odd_pos;
  logic [WordPosBits-1:0] live_word0_pos, live_word1_pos;
  assign live_word0_pos = i_pa0[OffsetBits:2];
  assign live_word1_pos = live_word0_pos + 1'b1;
  assign word0_pos = fetch_pa0[OffsetBits:2];
  assign word1_pos = o_instr_valid ? live_word1_pos : ask_word1_pos_q;
  assign even_pos = o_instr_valid ? (i_pa0[2] ? live_word1_pos : live_word0_pos) : ask_even_pos_q;
  assign odd_pos = {fetch_pa0[OffsetBits:3], 1'b1};

  logic [31:0] ddr_word0, ddr_word1;
  logic [SbWidth-1:0] ddr_sb0, ddr_sb1, ddr_sb_even, ddr_sb_odd;
  logic [  LineBits-1:0] direct_bank_data;
  logic [LineSbBits-1:0] direct_bank_sb;
  if (DIRECT_LOOKUP) begin : gen_direct_read_banks
    // Word 1 enters the next line only when word 0 is the line's last word,
    // which wraps word 1 to bank 0. Banks 1..WordsPerLine-1 always read word
    // 0's line index.
    for (genvar w = 0; w < WordsPerLine; w++) begin : gen_word
      logic [DirectIndexBits-1:0] read_index;
      if (w == 0) begin : gen_wrap_bank
        assign read_index = word0_pos[0] ? direct_idx1 : direct_idx0;
      end else begin : gen_same_line_bank
        assign read_index = direct_idx0;
      end
      assign direct_bank_data[w*32+:32] = direct_word(int'(w), read_index);
      assign direct_bank_sb[w*SbWidth+:SbWidth] = direct_sideband(int'(w), read_index);
    end
  end else begin : gen_no_direct_read_banks
    assign direct_bank_data = '0;
    assign direct_bank_sb   = '0;
  end
  wire [LineBits-1:0] window_line0 = DIRECT_LOOKUP ? direct_bank_data :
      slot_data_q[word0_pos[WordSelBits]];
  wire [LineBits-1:0] window_line1 = DIRECT_LOOKUP ? direct_bank_data :
      slot_data_q[word1_pos[WordSelBits]];
  wire [LineSbBits-1:0] window_sb0 = DIRECT_LOOKUP ? direct_bank_sb :
      slot_sb_q[word0_pos[WordSelBits]];
  wire [LineSbBits-1:0] window_sb1 = DIRECT_LOOKUP ? direct_bank_sb :
      slot_sb_q[word1_pos[WordSelBits]];
  assign ddr_word0 = window_line0[word0_pos[WordSelBits-1:0]*32+:32];
  assign ddr_word1 = window_line1[word1_pos[WordSelBits-1:0]*32+:32];
  assign ddr_sb0 = window_sb0[word0_pos[WordSelBits-1:0]*SbWidth+:SbWidth];
  assign ddr_sb1 = window_sb1[word1_pos[WordSelBits-1:0]*SbWidth+:SbWidth];
  assign ddr_sb_even = DIRECT_LOOKUP ? (fetch_addr[2] ? ddr_sb1 : ddr_sb0) :
      slot_sb_q[even_pos[WordSelBits]][even_pos[WordSelBits-1:0]*SbWidth+:SbWidth];
  assign ddr_sb_odd = DIRECT_LOOKUP ? (fetch_addr[2] ? ddr_sb0 : ddr_sb1) :
      slot_sb_q[odd_pos[WordSelBits]][odd_pos[WordSelBits-1:0]*SbWidth+:SbWidth];

  // Select IF metadata directly by physical parity, for timing.
  logic [3:0] ddr_pc_metadata_even, ddr_pc_metadata_odd;
  logic [1:0] ddr_pc_pairability_even, ddr_pc_pairability_odd;
  logic ddr_slot2_start_valid_lo_even, ddr_slot2_start_valid_lo_odd;
  assign ddr_pc_metadata_even = {
    ddr_sb_even[riscv_pkg::ImemSbPairableNativeHi],
    ddr_sb_even[riscv_pkg::ImemSbPairableCompressedHi],
    ddr_sb_even[riscv_pkg::ImemSbIsCompressedHi],
    ddr_sb_even[riscv_pkg::ImemSbIsCompressedLo]
  };
  assign ddr_pc_metadata_odd = {
    ddr_sb_odd[riscv_pkg::ImemSbPairableNativeHi],
    ddr_sb_odd[riscv_pkg::ImemSbPairableCompressedHi],
    ddr_sb_odd[riscv_pkg::ImemSbIsCompressedHi],
    ddr_sb_odd[riscv_pkg::ImemSbIsCompressedLo]
  };
  assign ddr_pc_pairability_even = {
    ddr_sb_even[riscv_pkg::ImemSbPairableNativeLo], ddr_sb_even[riscv_pkg::ImemSbEvenLocalPairValid]
  };
  assign ddr_pc_pairability_odd = {
    ddr_sb_odd[riscv_pkg::ImemSbPairableNativeLo], ddr_sb_odd[riscv_pkg::ImemSbEvenLocalPairValid]
  };
  assign ddr_slot2_start_valid_lo_even = ddr_sb_even[riscv_pkg::ImemSbSlot2StartValidLo];
  assign ddr_slot2_start_valid_lo_odd = ddr_sb_odd[riscv_pkg::ImemSbSlot2StartValidLo];

`ifndef SYNTHESIS
  logic ask_line_next_armed_q = 1'b0;
  logic [riscv_pkg::XLEN-1:0] ask_pa_pc_ref_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) ask_pa_pc_ref_q <= '0;
    else if (ask_load) ask_pa_pc_ref_q <= i_pc;
    if (ask_line_next_armed_q && !i_rst) begin
      p_ask_translation_identity : assert (ask_q == ask_pa_pc_ref_q);
    end
  end
  // Reference word selection uses fetch_pa1 and the virtual word parity.
  logic [WordSelBits-1:0] word_sel1_ref;
  logic [SbWidth-1:0] ddr_sb1_ref;
  logic [31:0] ddr_word1_ref;
  logic [SbWidth-1:0] ddr_sb_even_ref, ddr_sb_odd_ref;
  assign word_sel1_ref = win_addr1[2+:WordSelBits];
  assign ddr_word1_ref = DIRECT_LOOKUP ? direct_word(
      int'(word_sel1_ref), direct_idx1
  ) : slot_data_q[win_line1[0]][word_sel1_ref*32+:32];
  assign ddr_sb1_ref = DIRECT_LOOKUP ? direct_sideband(
      int'(word_sel1_ref), direct_idx1
  ) : slot_sb_q[win_line1[0]][word_sel1_ref*SbWidth+:SbWidth];
  assign ddr_sb_even_ref = fetch_addr[2] ? ddr_sb1_ref : ddr_sb0;
  assign ddr_sb_odd_ref = fetch_addr[2] ? ddr_sb0 : ddr_sb1_ref;
  // Armed after the first reset, like the ask checks below: before it the
  // ask registers hold no related pair.
  always_ff @(posedge i_clk) begin
    if (ask_line_next_armed_q && !i_rst && !$isunknown({fetch_pa0, fetch_pa1, fetch_addr[2]})) begin
      p_window_pair_offset_contract :
      assert (fetch_pa1[OffsetBits:2] == WordPosBits'(fetch_pa0[OffsetBits:2] + 1'b1) &&
              fetch_addr[2] == fetch_pa0[2]);
    end
    if (ask_line_next_armed_q && !i_rst && !$isunknown(
            {word1_pos, win_line1[0], word_sel1_ref, even_pos, odd_pos}
        )) begin
      p_window_word_positions_exact :
      assert (word1_pos == {win_line1[0], word_sel1_ref} &&
              ask_word1_pos_q == WordPosBits'(ask_pa0_q[OffsetBits:2] + 1'b1) &&
              ask_even_pos_q == (ask_pa0_q[2] ? WordPosBits'(ask_pa0_q[OffsetBits:2] + 1'b1) :
                                                ask_pa0_q[OffsetBits:2]));
    end
    if (ask_line_next_armed_q && !i_rst && !$isunknown(
            {ddr_word1, ddr_word1_ref, ddr_sb1, ddr_sb1_ref,
                     ddr_sb_even, ddr_sb_even_ref, ddr_sb_odd, ddr_sb_odd_ref}
        )) begin
      p_window_word1_exact : assert (ddr_word1 == ddr_word1_ref && ddr_sb1 == ddr_sb1_ref);
      p_window_parity_words_exact :
      assert (ddr_sb_even == ddr_sb_even_ref && ddr_sb_odd == ddr_sb_odd_ref);
    end
  end
`endif

  // ===========================================================================
  // Window readiness (computed for the presented ask, registered with its tag)
  // ===========================================================================
  logic load_high, fetch_high;
  assign load_high  = CACHED_PROVIDER == load_cached0;
  assign fetch_high = o_instr_valid ? load_high : owns_line0;

  // A faulted word needs no line (its bytes are never used); an unresolved
  // pair forms no window at all.
  //
  // Sequential realignment can consume only word 0 at a fetch-line boundary.
  // A request that needs word 1 waits for its bytes or fault as well. The
  // requirement belongs to the same live or owed request as both words.
  // Independently report word-1 availability with the response so IF can
  // retain a predicted window when both words are already resident.
  // A straddling window may prefetch the next line within this tier.
  localparam int unsigned RealignOffsetBits = $clog2(FETCH_LINE_BYTES);
  logic window_fault0, window_fault1;
  logic window_short;
  assign window_short  = &fetch_pa0[RealignOffsetBits-1:2];
  assign window_fault0 = fetch_fault0 || error_present0;
  assign window_fault1 = fetch_fault1 || error_present1;
  // word1_optional: word 0 alone completes the request. A line-aligned window
  // holds both words in one line unless it is short, so only the request's
  // own need for word 1 matters there.
  function automatic logic words_ready(input logic high, input logic split,
                                       input logic word1_optional, input logic fault0,
                                       input logic error0, input logic clean0, input logic fault1,
                                       input logic error1, input logic clean1);
    // In a split window high identifies the word-0 owner. The other provider
    // contributes word 1, including any bus error on that read.
    if (split) words_ready = high ? error0 || clean0 : error1 || clean1;
    else
      words_ready = high &&
          (fault0 || error0 || (clean0 && (word1_optional || fault1 || error1 || clean1)));
  endfunction

  // A live window samples the same request as ask_load. An owed window is
  // publishable only without retarget, which replaces even an unchanged VA's
  // translation. Readiness then implies ask_pa_valid_q, so ask_load is false
  // and the owed request remains owed. No address comparison is needed.
  // Invalidation separately kills the registered window and its translation.
  //
  // IF forms i_need_word1 from this cycle's response validity, so it arrives
  // last. Decide the live window for both of its values beforehand.
  localparam bit LineAligned = LINE_BYTES == FETCH_LINE_BYTES;
  (* keep = "true" *) logic live_pair_ready, live_word0_ready, owed_publishable;
  logic live_publishable, window_publishable;
  assign live_pair_ready = i_pa_valid && words_ready(
      load_high,
      load_split,
      1'b0,
      i_fault0,
      live_error0,
      live_clean0,
      i_fault1,
      live_error1,
      live_clean1
  );
  assign live_word0_ready = i_pa_valid && words_ready(
      load_high,
      load_split,
      LineAligned || (&i_pa0[RealignOffsetBits-1:2]),
      i_fault0,
      live_error0,
      live_clean0,
      i_fault1,
      live_error1,
      live_clean1
  );
  assign live_publishable = live_pair_ready || (live_word0_ready && !i_need_word1);
  assign owed_publishable = ask_pa_valid_q && !retarget_owed && words_ready(
      owns_line0,
      ask_split_q,
      !ask_need_word1_q && (LineAligned || (&ask_pa0_q[RealignOffsetBits-1:2])),
      ask_fault0_q,
      cand_error[owed_parity0],
      cand_clean[owed_parity0],
      ask_fault1_q,
      cand_error[owed_parity1],
      cand_clean[owed_parity1]
  );
  assign window_publishable = o_instr_valid ? live_publishable : owed_publishable;

`ifndef SYNTHESIS
  // Line-aligned readiness relies on a non-short window's two words sharing
  // one line (page offsets are preserved, and the line lies inside one page).
  if (LINE_BYTES == FETCH_LINE_BYTES) begin : gen_ready_line_aligned_check
`ifdef FORMAL
    wire check_reset_seen_q = 1'b1;
`else
    // Registered resets can start deasserted with arbitrary state in simulation.
    wire check_reset_seen_q = ask_line_next_armed_q;
`endif
    always_ff @(posedge i_clk) begin
      if (check_reset_seen_q && !i_rst && fetch_pa_valid && !$isunknown(
              {fetch_pa0, fetch_pa1}
          )) begin
        p_window_short_is_straddle : assert (window_short == (win_line1 != win_line0));
        p_window_word1_follows_word0 :
        assert (window_short || (present1 == present0 && error_present1 == error_present0));
      end
    end
  end
`endif

  logic [63:0] ddr_instr_q;
  logic [2*SbWidth-1:0] ddr_sb_pair_q;
  // Register physical-parity metadata with the payload, for timing.
  (* keep = "true", max_fanout = 16 *) logic [7:0] pc_metadata_by_parity_q;
  (* keep = "true", max_fanout = 16 *) logic [3:0] pc_pairability_by_parity_q;
  (* keep = "true", max_fanout = 16 *) logic [1:0] slot2_start_valid_lo_by_parity_q;
  logic bank_sel_q;
  logic [riscv_pkg::XLEN-1:0] served_addr_q;
  logic [riscv_pkg::XLEN-3:0] served_last_word_q;
  logic [riscv_pkg::XLEN-3:0] served_prev_word_q;
  logic served_prev_word_valid_q;
  logic served_fault0_q, served_fault0_page_q, served_fault1_q, served_fault1_page_q;
  logic window_ready_q;
  logic pipeline_stall_q;

  // Registered stall preserves IF's first-cycle capture, then holds the
  // owed window until release. A mid-stall fill remains available.
  // window_ready_q includes both the tier check and request ownership.
  // Invalidation must also suppress the current presentation: otherwise F0
  // can launch the live PC on the edge that expires its saved translation.
  // Resampling the advanced PC would then abandon the request still owed to
  // F1, causing an uncached invalidate-on-resteer loop.
  assign o_instr_valid = window_ready_q && !pipeline_stall_q && !invalidate;
  assign o_instr_valid_next = window_publishable && !i_pipeline_stall;

  always_ff @(posedge i_clk) begin
    if (i_rst || invalidate) begin
      window_ready_q   <= 1'b0;
      pipeline_stall_q <= 1'b0;
    end else begin
      // An invalidation clears this flop, so its select omits that late term.
      window_ready_q <= (window_ready_q && !pipeline_stall_q) ? live_publishable : owed_publishable;
      pipeline_stall_q <= i_pipeline_stall;
    end
    served_addr_q <= fetch_addr;
    // Window identity stays virtual: word 1 is always VA word 0 + 1.
    served_last_word_q <= fetch_addr[riscv_pkg::XLEN-1:2] + 1'b1;
    served_prev_word_q <= fetch_addr[riscv_pkg::XLEN-1:2] - 1'b1;
    served_prev_word_valid_q <= |fetch_addr[riscv_pkg::XLEN-1:2];
    o_instr_word1_ready <= fetch_pa_valid && !(fetch_split && fetch_high) &&
        (fetch_fault1 || error_present1 || clean_present1);
    served_fault0_q <= window_fault0;
    served_fault0_page_q <= fetch_fault0_page;
    served_fault1_q <= window_fault1;
    served_fault1_page_q <= fetch_fault1_page;
    bank_sel_q <= fetch_addr[2];
    ddr_instr_q <= {ddr_word1, ddr_word0};
    ddr_sb_pair_q <= {ddr_sb1, ddr_sb0};
    pc_metadata_by_parity_q <= {ddr_pc_metadata_odd, ddr_pc_metadata_even};
    pc_pairability_by_parity_q <= {ddr_pc_pairability_odd, ddr_pc_pairability_even};
    slot2_start_valid_lo_by_parity_q <= {
      ddr_slot2_start_valid_lo_odd, ddr_slot2_start_valid_lo_even
    };
  end

  assign o_instr = ddr_instr_q;
  assign o_instr_sideband = ddr_sb_pair_q;
  assign o_pc_metadata_by_parity = pc_metadata_by_parity_q;
  assign o_pc_pairability_by_parity = pc_pairability_by_parity_q;
  assign o_slot2_start_valid_lo_by_parity = slot2_start_valid_lo_by_parity_q;
  assign o_instr_bank_sel_r = bank_sel_q;
  assign o_served_word = served_addr_q[riscv_pkg::XLEN-1:2];
  assign o_served_last_word = served_last_word_q;
  assign o_served_prev_word = served_prev_word_q;
  assign o_served_prev_word_valid = served_prev_word_valid_q;
  assign o_served_fault0 = served_fault0_q;
  assign o_served_fault0_page = served_fault0_page_q;
  assign o_served_fault1 = served_fault1_q;
  assign o_served_fault1_page = served_fault1_page_q;

  // ===========================================================================
  // Miss engines: one fill in flight per slot (window line + following line)
  // ===========================================================================
  // Each parity can fill concurrently from the registered request. A
  // straddle uses word 1's physical line, including across pages. Otherwise
  // prefetch requires i_line_after_ok and a representable, same-tier successor.
  // The two lines have opposite parity because each page has an even number
  // of lines. Candidate selection trails a new request by one cycle.
  logic [LineAddrBits-1:0] fill_line0, fill_line_after;
  logic fill_straddle;
  assign fill_line0 = ask_pa0_q[riscv_pkg::PhysAddrBits-1:OffsetBits];
  assign fill_straddle = ask_straddle_q;
  assign fill_line_after = fill_straddle ?
      ask_pa1_q[riscv_pkg::PhysAddrBits-1:OffsetBits] : ask_line_next_q;

`ifndef SYNTHESIS
  always_ff @(posedge i_clk) begin
    if (i_rst) ask_line_next_armed_q <= 1'b1;
    if (ask_line_next_armed_q) begin
      p_ask_line_next_matches : assert (ask_line_next_q == fill_line0 + 1'b1);
      p_no_wrapped_prefetch : assert (!ask_after_ok_q || !(&fill_line0));
      p_ask_straddle_matches : assert (ask_straddle_q == &ask_pa0_q[OffsetBits-1:2]);
    end
  end
`endif

  // Faulted words are not fetched. A Bare prefetch may cross a page
  // boundary, but must stay on this provider's bus.
  // cand_line_q holds the candidate selected by straddle and parity.
  logic [1:0] cand_is_line0;
  logic [1:0][LineAddrBits-1:0] cand_line;
  logic [1:0] cand_present;
  logic [1:0] cand_fetchable;
  always_comb begin
    for (int p = 0; p < 2; p++) begin
      logic [riscv_pkg::XLEN-1:0] candidate_pa;
      candidate_pa = riscv_pkg::XLEN'({cand_line_q[p], {OffsetBits{1'b0}}});
      cand_is_line0[p] = (fill_line0[0] == 1'(p));
      cand_line[p] = cand_line_q[p];
      if (cand_is_line0[p]) begin
        cand_fetchable[p] = owns_line0 && !ask_fault0_q;
      end else if (fill_straddle) begin
        cand_fetchable[p] = (owns_line0 ^ ask_split_q) && !ask_fault0_q && !ask_fault1_q &&
            (CACHED_PROVIDER == riscv_pkg::pma_cached_ok(candidate_pa));
      end else begin
        cand_fetchable[p] = owns_line0 && !ask_fault0_q && ask_after_ok_q &&
            riscv_pkg::pma_fetch_ok(candidate_pa) &&
            (CACHED_PROVIDER == riscv_pkg::pma_cached_ok(candidate_pa));
      end
      cand_clean[p] = DIRECT_LOOKUP ? vs_valid_q[cand_line_q[p][DirectIndexBits-1:0]] &&
          direct_tag_match(vs_line_q[cand_line_q[p][DirectIndexBits-1:0]], cand_line_q[p]) :
          slot_valid_q[p] && !slot_error_q[p] && slot_line_q[p] == cand_line_q[p];
      cand_error[p] = slot_valid_q[p] && slot_error_q[p] && slot_line_q[p] == cand_line_q[p];
      cand_present[p] = cand_clean[p] || cand_error[p];
    end
  end

`ifndef SYNTHESIS
  logic [LineAddrBits-1:0] line_pa1;
  logic [1:0][LineAddrBits-1:0] cand_line_ref;
  assign line_pa1 = ask_pa1_q[riscv_pkg::PhysAddrBits-1:OffsetBits];
  function automatic logic cand_pick(input logic is_line0, input logic straddle,
                                     input logic eq_line0, input logic eq_pa1, input logic eq_next);
    cand_pick = is_line0 ? eq_line0 : (straddle ? eq_pa1 : eq_next);
  endfunction
  always_comb begin
    for (int p = 0; p < 2; p++) begin
      cand_line_ref[p] = cand_is_line0[p] ? fill_line0 : fill_line_after;
    end
  end
  always_ff @(posedge i_clk) begin
    if (ask_line_next_armed_q && !$isunknown({cand_line_q, cand_line_ref})) begin
      p_cand_line_q_exact : assert (cand_line_q == cand_line_ref);
    end
  end
`endif

  logic [1:0] fill_busy_q;
  logic [1:0] fill_sent_q;
  logic [1:0] fill_discard_q;
  (* keep = "true" *) logic perf_miss_stall_q;

  logic [VictimPtrBits-1:0] vs_wr_ptr_q;
  // Hold evicted slot contents until the victim-store write, for timing.
  logic [1:0] ev_pending_q;
  logic [1:0][LineAddrBits-1:0] ev_line_q;
  logic [1:0][LineBits-1:0] ev_data_q;
  logic [1:0][LineSbBits-1:0] ev_sb_q;

  // A line lives in one entry, so at most one hit bit is set and matching
  // entry indices can be ORed.
  logic [1:0][VictimLines-1:0] vs_hit_vec;
  logic [1:0] vs_hit;
  (* max_fanout = 64 *) logic [1:0][VictimPtrBits-1:0] vs_hit_idx;
  if (DIRECT_LOOKUP) begin : gen_indexed_victims
    initial begin
      if (VICTIM_LINES < 2 || (VICTIM_LINES & (VICTIM_LINES - 1)) != 0)
        $fatal(1, "indexed victim store depth must be a power of two");
    end
    for (genvar p = 0; p < 2; p++) begin : gen_lookup
      assign vs_hit_idx[p] = cand_line_q[p][VictimPtrBits-1:0];
      assign vs_hit[p] = vs_valid_q[vs_hit_idx[p]] && direct_tag_match(
          vs_line_q[vs_hit_idx[p]], cand_line_q[p]
      );
      // A whole-slice driver avoids partial packed-array processes and
      // keeps the one-hot vector combinational in both synthesis flows.
      assign vs_hit_vec[p] = VictimLines'(vs_hit[p]) << vs_hit_idx[p];
    end
  end else begin : gen_associative_victims
    always_comb begin
      for (int p = 0; p < 2; p++) begin
        vs_hit_idx[p] = '0;
        for (int v = 0; v < int'(VictimLines); v++) begin
          vs_hit_vec[p][v] = (VICTIM_LINES > 0) &&
            ({vs_valid_q[v], vs_line_q[v]} == {1'b1, cand_line_q[p]});
          vs_hit_idx[p] |= {VictimPtrBits{vs_hit_vec[p][v]}} & VictimPtrBits'(v);
        end
        vs_hit[p] = |vs_hit_vec[p];
      end
    end
  end

`ifndef SYNTHESIS
  // Reference lookup selects among three line comparisons; highest hit wins.
  logic [1:0] vs_hit_ref;
  logic [1:0][VictimPtrBits-1:0] vs_hit_idx_ref;
  always_comb begin
    for (int p = 0; p < 2; p++) begin
      vs_hit_ref[p] = 1'b0;
      vs_hit_idx_ref[p] = '0;
      for (int v = 0; v < int'(VictimLines); v++) begin
        if ((VICTIM_LINES > 0) && vs_valid_q[v] && cand_pick(
                cand_is_line0[p],
                fill_straddle,
                vs_line_q[v] == fill_line0,
                vs_line_q[v] == line_pa1,
                vs_line_q[v] == ask_line_next_q
            )) begin
          vs_hit_ref[p] = 1'b1;
          vs_hit_idx_ref[p] = VictimPtrBits'(v);
        end
      end
    end
  end
  always_ff @(posedge i_clk) begin
    if (ask_line_next_armed_q && !$isunknown({vs_hit_vec, vs_hit_ref, vs_hit_idx_ref})) begin
      p_vs_hit_onehot : assert ($onehot0(vs_hit_vec[0]) && $onehot0(vs_hit_vec[1]));
      p_vs_hit_idx_exact :
      assert (vs_hit == vs_hit_ref &&
        (!vs_hit[0] || vs_hit_idx[0] == vs_hit_idx_ref[0]) &&
        (!vs_hit[1] || vs_hit_idx[1] == vs_hit_idx_ref[1]));
    end
  end
`endif

  // Copy a victim hit or fetch a miss when the slot is absent and idle.
  // Copies exclude fill responses and invalidation, keeping both write ports
  // uncontended. Prioritize the window's own line, then the other parity.
  // A copy waits for its slot's pending eviction. A fill also waits if that
  // eviction holds the wanted line, which can be copied once stored.
  // Suppress fills and copies on i_retarget (when ask_pa0_q / cand_line_q
  // still hold the abandoned pre-redirect PC while the new target loads) and
  // on i_invalidate (when cache validity is clearing at the same edge).
  logic [1:0] want_cand, want_fill, copy_now;
  logic [1:0] copy_reg_ok;
  logic [1:0] copy_base;
  logic [1:0] direct_cand_inflight;
  logic [1:0][LineAddrBits-1:0] fill_alloc_line;
  logic borrow_demand;
  logic published_xret;
  logic xret_seen_q, xret_refill_priority_q;
  function automatic logic is_xret(input logic [31:0] instruction);
    is_xret = instruction == 32'h30200073 || instruction == 32'h10200073 ||
        instruction == 32'h7b200073;
  endfunction
  // A partial window cannot classify a spanning instruction by itself.
  assign published_xret = o_instr_valid && !ask_split_q && (is_xret(
      ddr_instr_q[31:0]
  ) || (o_instr_word1_ready && (is_xret(
      ddr_instr_q[47:16]
  ) || is_xret(
      ddr_instr_q[63:32]
  ))));
  // A locally published xRET may redirect behind an unrelated fill. Remember
  // that hint in registers and spend it only on an xRET retarget; intervening
  // non-xRET retargets clear any active priority without consuming the hint.
  // This state feeds fill allocation only, never window publication.
  always_ff @(posedge i_clk) begin
    if (i_rst || i_invalidate || !CACHED_PROVIDER || !DIRECT_LOOKUP) begin
      xret_seen_q <= 1'b0;
      xret_refill_priority_q <= 1'b0;
    end else begin
      if (published_xret) xret_seen_q <= 1'b1;
      if (i_retarget) begin
        if (i_xret_retarget) begin
          xret_refill_priority_q <= xret_seen_q || published_xret;
          xret_seen_q <= 1'b0;
        end else begin
          xret_refill_priority_q <= 1'b0;
        end
      end else if (o_instr_valid && served_addr_q == ask_q) begin
        xret_refill_priority_q <= 1'b0;
      end
    end
  end
  always_comb begin
    for (int p = 0; p < 2; p++) begin
      direct_cand_inflight[p] =
          (fill_busy_q[0] && fill_line_q[0] == cand_line_q[p]) ||
          (fill_busy_q[1] && fill_line_q[1] == cand_line_q[p]);
    end
    borrow_demand = CACHED_PROVIDER && DIRECT_LOOKUP && xret_refill_priority_q &&
        ask_pa_valid_q && !i_retarget && !i_invalidate &&
        cand_fetchable[fill_line0[0]] && !cand_present[fill_line0[0]] &&
        !direct_cand_inflight[fill_line0[0]] && fill_busy_q[fill_line0[0]] &&
        !fill_busy_q[~fill_line0[0]];

    for (int p = 0; p < 2; p++) begin
      want_cand[p] = ask_pa_valid_q && !i_retarget && !i_invalidate &&
          cand_fetchable[p] && !cand_present[p] && !fill_busy_q[p];
      want_fill[p] = want_cand[p] && !vs_hit[p] &&
          (!DIRECT_LOOKUP || !direct_cand_inflight[p]) &&
          !((VICTIM_LINES > 0) && ev_pending_q[p] && (ev_line_q[p] == cand_line_q[p]));
      fill_alloc_line[p] = cand_line[p];
      if (borrow_demand && fill_line0[0] != 1'(p)) begin
        want_fill[p] = 1'b1;
        fill_alloc_line[p] = fill_line0;
      end
      copy_reg_ok[p] = ask_pa_valid_q && !i_retarget && !i_invalidate &&
          cand_fetchable[p] && !fill_busy_q[p] && !ev_pending_q[p];
      copy_base[p] = copy_reg_ok[p] && vs_hit[p] && !cand_present[p];
    end
    for (int p = 0; p < 2; p++) begin
      // p is an int: ~p would be -1/-2, outside the two-bit vector.
      copy_now[p] = !DIRECT_LOOKUP && !i_line_resp_valid && !i_invalidate && copy_base[p] &&
          ((fill_line0[0] == 1'(p)) || !copy_base[p ^ 1]);
    end
  end
  logic copy_slot;
  assign copy_slot = copy_now[1];

`ifndef SYNTHESIS
  // Reference copy arbitration with explicit priority.
  logic [1:0] copy_now_ref;
  always_comb begin
    copy_now_ref = '0;
    if (!DIRECT_LOOKUP && !i_line_resp_valid && !i_invalidate) begin
      if (want_cand[fill_line0[0]] && vs_hit[fill_line0[0]] && !ev_pending_q[fill_line0[0]])
        copy_now_ref[fill_line0[0]] = 1'b1;
      else if (want_cand[~fill_line0[0]] && vs_hit[~fill_line0[0]] && !ev_pending_q[~fill_line0[0]])
        copy_now_ref[~fill_line0[0]] = 1'b1;
    end
  end
  always_ff @(posedge i_clk) begin
    if (ask_line_next_armed_q && !$isunknown({copy_now, copy_now_ref})) begin
      p_copy_now_exact : assert (copy_now == copy_now_ref);
    end
  end
`endif

  // Request presentation: prefer the engine matching fill_line0's parity
  // (normally the demand line; after a borrow, that engine holds the
  // unrelated fill and is still presented first if unsent). One request per
  // cycle on the port.
  logic [1:0] req_pending;
  logic req_sel;
  assign req_pending       = fill_busy_q & ~fill_sent_q;
  assign req_sel           = req_pending[fill_line0[0]] ? fill_line0[0] : ~fill_line0[0];

  assign o_line_req_valid  = |req_pending;
  assign o_line_req_write  = 1'b0;
  assign o_line_req_addr   = {fill_line_q[req_sel], {OffsetBits{1'b0}}};
  assign o_line_req_wdata  = '0;
  assign o_line_req_wstrb  = '0;
  assign o_line_req_id     = LINE_ID_BITS'(req_sel);
  assign o_perf_miss_stall = perf_miss_stall_q;

  localparam bit RegisterReturn = DIRECT_LOOKUP && !CACHED_PROVIDER;
  wire input_slot = i_line_resp_id[0];
  logic [LineSbBits-1:0] input_sideband;
  imem_predecode_line #(
      .LINE_BYTES(LINE_BYTES)
  ) fill_predecode (
      .i_line(i_line_resp_rdata),
      .o_sideband(input_sideband)
  );

  logic resp_valid, resp_slot, resp_error, resp_discard, resp_owned;
  logic [LineAddrBits-1:0] resp_line;
  logic [LineBits-1:0] resp_data;
  logic [LineSbBits-1:0] fill_sideband;
  if (RegisterReturn) begin : gen_normal_return
    // The slot cannot be reused until the packet drains. Discard is a
    // sticky per-request epoch, so even repeated fences cannot wrap it.
    logic owned_q;
    always_ff @(posedge i_clk) begin
      if (i_rst) resp_valid <= 1'b0;
      else resp_valid <= i_line_resp_valid;
      if (i_line_resp_valid) begin
        resp_slot <= input_slot;
        resp_error <= i_line_resp_error;
        resp_line <= fill_line_q[input_slot];
        resp_data <= i_line_resp_rdata;
        fill_sideband <= input_sideband;
        resp_discard <= fill_discard_q[input_slot] || i_invalidate;
        owned_q <= fill_error_owned[input_slot];
      end
    end
    // Apply the same abandonment rule as a resident fault record. A
    // response discarded on arrival cannot gain an owner on the next PC.
    assign resp_owned = owned_q && !retarget_now &&
        (!ask_load || !i_pa_valid || resp_line == load_cand_line[resp_line[0]]);
  end else begin : gen_direct_return
    assign resp_valid = i_line_resp_valid;
    assign resp_slot = input_slot;
    assign resp_error = i_line_resp_error;
    assign resp_line = fill_line_q[input_slot];
    assign resp_data = i_line_resp_rdata;
    assign fill_sideband = input_sideband;
    assign resp_discard = fill_discard_q[input_slot];
    assign resp_owned = fill_error_owned[input_slot];
  end

  // Engine next state, shared by the engine registers and the per-group
  // copies of busy and discard below. Draining a response ends its fill. An
  // invalidate marks in-flight fills discarded: the line port has no abort,
  // so they complete, but their pre-invalidate data must not re-validate a
  // slot.
  logic [1:0] resp_for_slot;
  // Both translations must own the returning line. The opposite parity
  // belongs to this instruction window only when word 1 crosses a line.
  wire same_request = uncached_retarget && !i_invalidate && i_pc == ask_q &&
      i_pa0 == ask_pa0_q && !i_fault0 && !ask_fault0_q;
  logic [1:0] keep_retarget_error;
  logic [1:0] fill_busy_next;
  logic [1:0] fill_discard_next;
  always_comb begin
    for (int p = 0; p < 2; p++) begin
      resp_for_slot[p] = resp_valid && (resp_slot == 1'(p));
      keep_retarget_error[p] = ENABLE_RESPONSE_ERRORS && same_request &&
          resp_for_slot[p] && resp_error && fill_busy_q[p] && fill_sent_q[p] &&
          !fill_discard_q[p] && fill_error_held[p] && fill_error_live[p] &&
          (cand_is_line0[p] || (ask_straddle_q && !ask_fault1_q && !i_fault1));
      fill_busy_next[p] = fill_busy_q[p] ? !resp_for_slot[p] : want_fill[p];
      fill_discard_next[p] = (fill_busy_q[p] && resp_for_slot[p]) ? 1'b0 :
          (fill_discard_q[p] || (invalidate && fill_busy_q[p]));
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      fill_busy_q     <= '0;
      fill_discard_q  <= '0;
      fill_sent_q     <= '0;
      slot_error_q    <= '0;
      slot_valid_q[0] <= 1'b0;
      slot_valid_q[1] <= 1'b0;
    end else begin
      fill_busy_q    <= fill_busy_next;
      fill_discard_q <= fill_discard_next;
      if (invalidate) begin
        slot_valid_q[0] <= 1'b0;
        slot_valid_q[1] <= 1'b0;
      end

      for (int p = 0; p < 2; p++) begin
        // A retry after recovery must ask memory again, not replay a cached
        // failure. Successful buffer lines keep the usual retarget behavior.
        if (slot_error_q[p] && (retarget_now || (ask_load && !slot_error_owned[p])))
          slot_valid_q[p] <= 1'b0;
        if (!fill_busy_q[p]) begin
          if (want_fill[p]) begin
            fill_sent_q[p] <= 1'b0;
            fill_line_q[p] <= fill_alloc_line[p];
          end
        end else begin
          if (o_line_req_valid && i_line_req_ready && (req_sel == 1'(p))) fill_sent_q[p] <= 1'b1;
          if (resp_for_slot[p]) begin
            fill_sent_q[p] <= 1'b0;
            if (keep_retarget_error[p]) begin
              slot_valid_q[p] <= 1'b1;
              slot_error_q[p] <= 1'b1;
            end else if (!DIRECT_LOOKUP && !fill_discard_q[p] && !invalidate) begin
              // An owned demand error still publishes even on a same-edge
              // retarget. An abandoned error drains without retaining a
              // fault for a later visit; successful lines remain cacheable.
              slot_valid_q[p] <= !ENABLE_RESPONSE_ERRORS || !resp_error || fill_error_owned[p];
              slot_error_q[p] <= ENABLE_RESPONSE_ERRORS && resp_error;
            end
          end
        end
        // A copy from the victim store validates the slot. copy_now is built
        // to exclude cycles carrying a response or an invalidate.
        if (copy_now[p]) begin
          slot_valid_q[p] <= 1'b1;
          slot_error_q[p] <= 1'b0;
        end
      end
      // Direct-cache fault records remain indexed by physical line parity,
      // independently of the engine serving a borrowed demand.
      if (DIRECT_LOOKUP && ENABLE_RESPONSE_ERRORS && resp_valid &&
          fill_busy_q[resp_slot] && !resp_discard && !i_invalidate &&
          resp_error && resp_owned) begin
        // An unrelated success or abandoned error must not overwrite a live
        // demand fault when both engines happen to carry the same parity.
        slot_valid_q[resp_line[0]] <= 1'b1;
        slot_error_q[resp_line[0]] <= 1'b1;
      end
    end
  end

  // Responses install only while busy; victim copies require idle. Thus
  // the registered busy bit selects the payload source for every write.
  // Per-word and tag groups have identical busy/discard copies for fanout;
  // DONT_TOUCH preserves them.
  localparam int unsigned SlotGroups = WordsPerLine + 1;  // the words, then the tag
  localparam int unsigned TagGroup   = WordsPerLine;
  (* dont_touch = "true" *)logic [1:0][SlotGroups-1:0] grp_busy_q;
  (* dont_touch = "true" *)logic [1:0][SlotGroups-1:0] grp_discard_q;
  logic [1:0][SlotGroups-1:0] grp_install;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      grp_busy_q    <= '0;
      grp_discard_q <= '0;
    end else begin
      for (int p = 0; p < 2; p++) begin
        grp_busy_q[p]    <= {SlotGroups{fill_busy_next[p]}};
        grp_discard_q[p] <= {SlotGroups{fill_discard_next[p]}};
      end
    end
  end
  always_comb begin
    for (int p = 0; p < 2; p++) begin
      for (int g = 0; g < SlotGroups; g++) begin
        // The payload registers and direct arrays have no reset.
        grp_install[p][g] = !i_rst && (copy_now[p] ||
            (grp_busy_q[p][g] && resp_for_slot[p] && !grp_discard_q[p][g] && !invalidate));
      end
    end
  end
  // Fault tags follow physical parity. Cached responses select the
  // live or held owner. Normal also checks ownership through drain.
  wire direct_err_resp = DIRECT_LOOKUP && ENABLE_RESPONSE_ERRORS &&
      grp_install[resp_slot][TagGroup] && resp_error;
  wire direct_err_live = fill_error_live[resp_slot];
  wire direct_err_held = fill_error_held[resp_slot];
  (* max_fanout = 16 *) logic [1:0] direct_err_slot_we;
  for (genvar p = 0; p < 2; p++) begin : gen_direct_err_slot_we
    wire direct_err_for_p = direct_err_resp && (resp_line[0] == 1'(p));
    assign direct_err_slot_we[p] =
        direct_err_for_p && (RegisterReturn ? resp_owned :
                             (ask_load ? direct_err_live : direct_err_held));
  end
  always_ff @(posedge i_clk) begin
    for (int p = 0; p < 2; p++) begin
      for (int w = 0; w < WordsPerLine; w++) begin
        if (grp_install[p][w]) begin
          slot_data_q[p][w*32+:32] <= grp_busy_q[p][w] ?
              resp_data[w*32+:32] : vs_data_q[vs_hit_idx[p]][w*32+:32];
          slot_sb_q[p][w*SbWidth+:SbWidth] <= grp_busy_q[p][w] ?
              fill_sideband[w*SbWidth+:SbWidth] : vs_sb_q[vs_hit_idx[p]][w*SbWidth+:SbWidth];
        end
      end
      // Retain only the fault tag on a strict uncached retarget.
      if (!DIRECT_LOOKUP && (grp_install[p][TagGroup] || keep_retarget_error[p])) begin
        slot_line_q[p] <= grp_busy_q[p][TagGroup] ? fill_line_q[p] : cand_line[p];
      end
      if (direct_err_slot_we[p]) slot_line_q[p] <= resp_line;
    end
  end

`ifndef SYNTHESIS
  // The copies take the engine's next state, so they agree from the first
  // edge.
  logic grp_copies_armed_q = 1'b0;
  always_ff @(posedge i_clk) begin
    if (i_rst) grp_copies_armed_q <= 1'b1;
    if (grp_copies_armed_q) begin
      for (int p = 0; p < 2; p++) begin
        p_group_busy_copies_match : assert (grp_busy_q[p] == {SlotGroups{fill_busy_q[p]}});
        p_group_discard_copies_match : assert (grp_discard_q[p] == {SlotGroups{fill_discard_q[p]}});
      end
    end
  end
`endif

  // Capture old slot contents while no eviction is pending. A slot write
  // marks that capture pending; it then holds until stored. Drain one per
  // cycle, slot 0 first. Copies wait for a pending eviction, and consecutive
  // responses to one slot require reissue, so pending data cannot be replaced.
  // Copying frees an entry; invalidation drops stored and pending evictions.
  logic [1:0] slot_write;
  always_comb begin
    for (int p = 0; p < 2; p++) begin
      slot_write[p] = copy_now[p] ||
          (resp_valid && (resp_slot == 1'(p)) && !fill_discard_q[p] && !invalidate);
    end
  end

  logic ev_write;
  logic ev_sel;
  assign ev_write = |ev_pending_q;
  assign ev_sel   = ~ev_pending_q[0];

  always_ff @(posedge i_clk) begin
    if (i_rst || invalidate || DIRECT_LOOKUP) begin
      ev_pending_q <= '0;
    end else begin
      if (ev_write) ev_pending_q[ev_sel] <= 1'b0;
      for (int p = 0; p < 2; p++) begin
        if (slot_write[p]) ev_pending_q[p] <= slot_valid_q[p] && !slot_error_q[p];
        if (!ev_pending_q[p]) begin
          ev_line_q[p] <= slot_line_q[p];
          ev_data_q[p] <= slot_data_q[p];
          ev_sb_q[p]   <= slot_sb_q[p];
        end
      end
    end
  end

  // Use the lowest free entry, else the round-robin pointer. Advance the
  // pointer only when used. An entry released this cycle still appears valid.
  logic vs_free_found;
  logic [VictimPtrBits-1:0] vs_free_idx;
  logic [VictimPtrBits-1:0] vs_wr_idx;
  always_comb begin
    vs_free_found = 1'b0;
    vs_free_idx   = '0;
    for (int v = int'(VictimLines) - 1; v >= 0; v--) begin
      if (!vs_valid_q[v]) begin
        vs_free_found = 1'b1;
        vs_free_idx   = VictimPtrBits'(v);
      end
    end
  end
  assign vs_wr_idx = DIRECT_LOOKUP ? ev_line_q[ev_sel][VictimPtrBits-1:0] :
      vs_free_found ? vs_free_idx : vs_wr_ptr_q;

  logic direct_fill;
  assign direct_fill = resp_valid && fill_busy_q[resp_slot] && fill_sent_q[resp_slot] &&
      !resp_discard && !(ENABLE_RESPONSE_ERRORS && resp_error);
  // Both halves see the saved data and predecode. Only the draining
  // engine writes, even when another ID arrives on this edge. Its row
  // stays locked and its local discard copies include any fence up to
  // receipt. Invalidation on the drain edge still cancels every write.
  // The unsplit tag and the cached provider keep their shared port.
  wire [SlotGroups-1:0] direct_install;
  wire [1:0][WordsPerLine-1:0] half_install;
  for (genvar g = 0; g < SlotGroups; g++) begin : gen_group_install
    if (SplitBanks && g < TagGroup) begin : gen_split_port
      for (genvar p = 0; p < 2; p++) begin : gen_half
        (* keep = "true" *) logic ready;
        assign ready = grp_busy_q[p][g] && !grp_discard_q[p][g] && fill_sent_q[p] &&
            !(ENABLE_RESPONSE_ERRORS && resp_error);
        assign half_install[p][g] = ready && resp_for_slot[p] && !i_invalidate;
      end
      assign direct_install[g] = half_install[0][g] || half_install[1][g];
    end else begin : gen_shared_port
      (* keep = "true" *) logic ready;
      assign ready = grp_busy_q[resp_slot][g] &&
          !(RegisterReturn ? resp_discard : grp_discard_q[resp_slot][g]) &&
          fill_sent_q[resp_slot] && !(ENABLE_RESPONSE_ERRORS && resp_error);
      assign direct_install[g] = ready && resp_valid && !i_invalidate;
      if (g < TagGroup) begin : gen_idle_halves
        assign half_install[0][g] = 1'b0;
        assign half_install[1][g] = 1'b0;
      end
    end
  end

  always_ff @(posedge i_clk) begin
    // Each word's busy/discard copies qualify its data and predecode write.
    // The tag has a separate group. Reset and invalidation suppress every group.
    if (DIRECT_LOOKUP && !i_rst) begin
      for (int w = 0; w < WordsPerLine; w++) begin
        if (SplitBanks) begin
          if (half_install[0][w]) begin
            direct_data_q[w][fill_line_q[0][RowBits:1]] <= resp_data[w*32+:32];
            direct_sb_q[w][fill_line_q[0][RowBits:1]]   <= fill_sideband[w*SbWidth+:SbWidth];
          end
          if (half_install[1][w]) begin
            odd_data_q[w][fill_line_q[1][RowBits:1]] <= resp_data[w*32+:32];
            odd_sb_q[w][fill_line_q[1][RowBits:1]]   <= fill_sideband[w*SbWidth+:SbWidth];
          end
        end else if (direct_install[w]) begin
          direct_data_q[w][resp_line[RowBits-1:0]] <= resp_data[w*32+:32];
          direct_sb_q[w][resp_line[RowBits-1:0]]   <= fill_sideband[w*SbWidth+:SbWidth];
        end
      end
      if (direct_install[TagGroup]) vs_line_q[resp_line[DirectIndexBits-1:0]] <= resp_line;
    end
    if (i_rst || invalidate) begin
      vs_valid_q  <= '0;
      vs_wr_ptr_q <= '0;
    end else if (DIRECT_LOOKUP) begin
      if (direct_fill) begin
        vs_valid_q[resp_line[DirectIndexBits-1:0]] <= 1'b1;
      end
    end else begin
      // Release first so a same-cycle store write to that entry wins, for the
      // case where the round-robin pointer happens to sit there.
      if (|copy_now) vs_valid_q[vs_hit_idx[copy_slot]] <= 1'b0;
      if (ev_write && (VICTIM_LINES > 0)) begin
        vs_valid_q[vs_wr_idx] <= 1'b1;
        vs_line_q[vs_wr_idx] <= ev_line_q[ev_sel];
        vs_data_q[vs_wr_idx] <= ev_data_q[ev_sel];
        vs_sb_q[vs_wr_idx] <= ev_sb_q[ev_sel];
        if (!DIRECT_LOOKUP && !vs_free_found)
          vs_wr_ptr_q <= (vs_wr_ptr_q == VictimPtrBits'(VictimLines - 1)) ? '0 : vs_wr_ptr_q + 1'b1;
      end
    end
  end

  // Count cycles in which a confirmed L1I miss blocks a live cached fetch.
  // Either word may need L1I. Exclude backend stalls, BRAM-only windows
  // and discarded pre-fence fills.
  always_ff @(posedge i_clk) begin
    if (i_rst || invalidate) begin
      perf_miss_stall_q <= 1'b0;
    end else begin
      perf_miss_stall_q <= i_pa_valid &&
          (load_cached0 || load_split) &&
          i_l1i_miss_outstanding && !window_ready_q && !i_pipeline_stall && !pipeline_stall_q &&
          !(|fill_discard_q);
    end
  end

`ifndef SYNTHESIS
  // Reference: select the request first, then look it up. The results that
  // o_instr_valid selects must agree.
  logic window_ready, same_tier_ready;
  logic [1:0] win_clean_ref, win_error_ref;
  always_comb begin
    for (int w = 0; w < 2; w++) begin
      logic [LineAddrBits-1:0] line_ref;
      line_ref = (w == 0) ? win_line0 : win_line1;
      win_clean_ref[w] = DIRECT_LOOKUP ?
          vs_valid_q[line_ref[DirectIndexBits-1:0]] && direct_tag_match(
          vs_line_q[line_ref[DirectIndexBits-1:0]], line_ref) : slot_valid_q[line_ref[0]] &&
          !slot_error_q[line_ref[0]] && slot_line_q[line_ref[0]] == line_ref;
      win_error_ref[w] = !retarget_now && slot_valid_q[line_ref[0]] &&
          slot_error_q[line_ref[0]] && slot_line_q[line_ref[0]] == line_ref;
    end
  end
  assign same_tier_ready = fetch_high && fetch_pa_valid && (fetch_fault0 || win_error_ref[0] ||
      (win_clean_ref[0] && (fetch_fault1 || win_error_ref[1] || win_clean_ref[1] ||
       (!fetch_need_word1 && (LineAligned || window_short)))));
  assign window_ready = fetch_split ? fetch_pa_valid && (fetch_high ?
      win_error_ref[0] || win_clean_ref[0] : win_error_ref[1] || win_clean_ref[1]) :
      same_tier_ready;
  always_ff @(posedge i_clk) begin
    if (ask_line_next_armed_q && !i_rst && !$isunknown(
            {clean_present1, clean_present0, error_present1, error_present0,
                     win_clean_ref, win_error_ref}
        )) begin
      p_window_lookup_exact :
      assert ({clean_present1, clean_present0} == win_clean_ref &&
              {error_present1, error_present0} == win_error_ref);
    end
  end

  // Check registered readiness against a retained-window retarget veto and
  // the full served/owed VA comparison after capture.
  logic window_ready_reference_q;
  logic window_retarget_reference_q;
  logic publishability_oracle_valid_q;
  always_ff @(posedge i_clk) begin
    if (i_rst || invalidate) begin
      window_ready_reference_q      <= 1'b0;
      window_retarget_reference_q   <= 1'b0;
      publishability_oracle_valid_q <= 1'b0;
    end else begin
      window_ready_reference_q      <= window_ready;
      window_retarget_reference_q   <= !o_instr_valid && retarget_now;
      publishability_oracle_valid_q <= 1'b1;
    end

    if (ask_line_next_armed_q && !i_rst && publishability_oracle_valid_q) begin
      p_folded_publishability_matches_live_tags :
      assert (window_ready_q == (window_ready_reference_q && !window_retarget_reference_q &&
                                (served_addr_q == ask_q)));
    end
  end

  // The fabric cannot be stalled. Every sampled response must release
  // exactly one engine on the following edge, unless reset intervenes.
  if (RegisterReturn) begin : gen_check_normal_return
    logic [1:0] expected_drain_q;
    always_ff @(posedge i_clk) begin
      if (ask_line_next_armed_q && !i_rst)
        p_normal_drain : assert (resp_for_slot == expected_drain_q);
      expected_drain_q <= i_rst || !i_line_resp_valid ? 2'b00 : 2'b01 << input_slot;
    end
  end

  // Protocol checks (simulation only).
  always_ff @(posedge i_clk) begin
    if (ask_line_next_armed_q && !i_rst) begin
      if (i_line_resp_valid && (i_line_resp_id >> 1) != '0) begin
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0)
        else $error("fetch_provider: line response id %0d (expected 0 or 1)", i_line_resp_id);
`else
        $error("fetch_provider: line response id %0d (expected 0 or 1)", i_line_resp_id);
`endif
      end
      if (i_line_resp_valid && (!(fill_busy_q[input_slot] && fill_sent_q[input_slot]) ||
          (RegisterReturn && resp_valid && input_slot == resp_slot))) begin
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0)
        else
          $error("fetch_provider: line response for slot %0d with no fill in flight", input_slot);
`else
        $error("fetch_provider: line response for slot %0d with no fill in flight", input_slot);
`endif
      end
      if (!invalidate) begin
        for (int p = 0; p < 2; p++) begin
          if (slot_write[p])
            assert (!ev_pending_q[p])
            else $error("fetch_provider: slot %0d overwrote a pending eviction shadow", p);
        end
      end
    end
  end

  // A store write never duplicates a valid entry. An entry a copy releases
  // on the same edge holds a line of the other parity, so it cannot match.
  logic vs_write_line_stored;
  always_comb begin
    vs_write_line_stored = 1'b0;
    for (int v = 0; v < int'(VictimLines); v++) begin
      if (vs_valid_q[v] && (vs_line_q[v] == ev_line_q[ev_sel])) vs_write_line_stored = 1'b1;
    end
  end
  always_ff @(posedge i_clk) begin
    if (ask_line_next_armed_q && !i_rst && !invalidate && ev_write && (VICTIM_LINES > 0)) begin
      p_victim_store_write_is_unique : assert (!vs_write_line_stored);
    end
  end
`endif

`ifdef FETCH_SHADOW_CAPTURE_PROOF
  // Reference captures only on the slot-write enable. While a
  // shadow is pending, every tag/data/predecode bit must equal that reference.
  // All architectural consumers of the shadow are gated by its pending bit.
  localparam int unsigned ShadowPayloadBits = LineAddrBits + LineBits + LineSbBits;
  logic [1:0][ShadowPayloadBits-1:0] f_shadow_ref;
  logic f_shadow_past_valid = 1'b0;
  always_ff @(posedge i_clk) begin
    f_shadow_past_valid <= 1'b1;
    if (!f_shadow_past_valid) assume (i_rst);
    if (!i_rst && i_line_resp_valid) begin
      assume (i_line_resp_id <= LINE_ID_BITS'(1));
`ifndef FETCH_ACCEPTED
      assume (fill_busy_q[resp_slot] && fill_sent_q[resp_slot]);
`endif
    end
    for (int p = 0; p < 2; p++) begin
      if (!i_rst && !i_invalidate && slot_write[p])
        f_shadow_ref[p] <= {slot_line_q[p], slot_data_q[p], slot_sb_q[p]};
      if (f_shadow_past_valid) begin
        if (!i_rst && !i_invalidate && slot_write[p]) assert (!ev_pending_q[p]);
        if (ev_pending_q[p]) assert ({ev_line_q[p], ev_data_q[p], ev_sb_q[p]} == f_shadow_ref[p]);
      end
    end
    if (f_shadow_past_valid && !i_rst) begin
      if (i_retarget || i_invalidate) begin
        assert (want_fill == '0);
        assert (copy_now == '0);
      end
      if ($past(!i_rst && (i_retarget || i_invalidate)))
        assert ((fill_busy_q & ~$past(fill_busy_q)) == '0);
      cover (!i_invalidate && ev_pending_q[0] && slot_write[1]);
      cover (!i_invalidate && ev_pending_q[1] && slot_write[0]);
      cover (i_invalidate && (|ev_pending_q));
    end
  end

  // Grouped writes must match a whole-slot reference after the first write;
  // every group's busy and discard copies must match the engine. Track fills
  // outstanding at invalidation independently of fill_discard_q.
  logic [1:0][ShadowPayloadBits-1:0] f_slot_ref;
  logic [1:0] f_slot_ref_valid = 2'b00;
  logic [1:0] f_shadow_discard_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_shadow_discard_q <= 2'b00;
    end else begin
      for (int p = 0; p < 2; p++) begin
        if (fill_busy_q[p] && resp_for_slot[p]) f_shadow_discard_q[p] <= 1'b0;
        else if (i_invalidate && fill_busy_q[p]) f_shadow_discard_q[p] <= 1'b1;
      end
    end
    for (int p = 0; p < 2; p++) begin
      if (!i_rst && fill_busy_q[p] && resp_for_slot[p] &&
          !f_shadow_discard_q[p] && !i_invalidate) begin
        f_slot_ref[p] <= {fill_line_q[p], i_line_resp_rdata, fill_sideband};
        f_slot_ref_valid[p] <= 1'b1;
      end
      if (!i_rst && copy_now[p]) begin
        f_slot_ref[p] <= {cand_line[p], vs_data_q[vs_hit_idx[p]], vs_sb_q[vs_hit_idx[p]]};
        f_slot_ref_valid[p] <= 1'b1;
      end
      if (f_shadow_past_valid) begin
        assert (grp_busy_q[p] == {SlotGroups{fill_busy_q[p]}});
        assert (grp_discard_q[p] == {SlotGroups{fill_discard_q[p]}});
        if (f_slot_ref_valid[p])
          assert ({slot_line_q[p], slot_data_q[p], slot_sb_q[p]} == f_slot_ref[p]);
      end
    end
    if (f_shadow_past_valid) assert (fill_discard_q == f_shadow_discard_q);
  end
`endif

`ifdef FETCH_DIRECT_CAPTURE_PROOF
  // Compare grouped writes with a whole-line reference, including invalid
  // entries after their first write. The watched index is arbitrary and constant.
  // This boundary starts at installation. The store proof separately
  // checks each delayed packet against its accepted command and raw response.
  (* anyconst *) logic [DirectIndexBits-1:0] f_direct_index;
  logic f_direct_past_valid = 1'b0;
  logic f_direct_ref_valid;
  logic f_direct_ref_written = 1'b0;
  logic [1:0] f_direct_discard_q;
  logic [LineAddrBits+LineBits+LineSbBits-1:0] f_direct_ref_payload;
  logic [LineBits-1:0] f_direct_entry_data;
  logic [LineSbBits-1:0] f_direct_entry_sb;
  always_comb begin
    for (int w = 0; w < WordsPerLine; w++) begin
      f_direct_entry_data[w*32+:32] = direct_word(int'(w), f_direct_index);
      f_direct_entry_sb[w*SbWidth+:SbWidth] = direct_sideband(int'(w), f_direct_index);
    end
  end
  always_ff @(posedge i_clk) begin
    f_direct_past_valid <= 1'b1;
    if (!f_direct_past_valid) assume (i_rst);
    // Off a line's last word, the IMMU places word 1 in word 0's physical line
    // (immu.sv p_word1_same_page).
    if (!(&i_pa0[OffsetBits-1:2]))
      assume (i_pa1[riscv_pkg::PhysAddrBits-1:OffsetBits] ==
              i_pa0[riscv_pkg::PhysAddrBits-1:OffsetBits]);
    if (!i_rst && i_line_resp_valid) begin
      assume (i_line_resp_id <= LINE_ID_BITS'(1));
`ifndef FETCH_ACCEPTED
      assume (fill_busy_q[input_slot] && fill_sent_q[input_slot] &&
              !(RegisterReturn && resp_valid && input_slot == resp_slot));
`endif
    end
    if (i_rst) begin
      f_direct_discard_q <= 2'b00;
    end else begin
      for (int p = 0; p < 2; p++) begin
        if (fill_busy_q[p] && resp_for_slot[p]) f_direct_discard_q[p] <= 1'b0;
        else if (i_invalidate && fill_busy_q[p]) f_direct_discard_q[p] <= 1'b1;
      end
    end
    if (i_rst || i_invalidate) begin
      f_direct_ref_valid <= 1'b0;
    end else if (resp_valid && fill_busy_q[resp_slot] && fill_sent_q[resp_slot] &&
        !f_direct_discard_q[resp_slot] && !(ENABLE_RESPONSE_ERRORS && resp_error) &&
        fill_line_q[resp_slot][DirectIndexBits-1:0] == f_direct_index) begin
      f_direct_ref_valid   <= 1'b1;
      f_direct_ref_written <= 1'b1;
      f_direct_ref_payload <= {fill_line_q[resp_slot], resp_data, fill_sideband};
    end
    if (f_direct_past_valid) begin
      assert (fill_discard_q == f_direct_discard_q);
      if (i_retarget || i_invalidate) begin
        assert (want_fill == '0);
        assert (copy_now == '0);
      end
      if (!i_rst && $past(!i_rst && (i_retarget || i_invalidate)))
        assert ((fill_busy_q & ~$past(fill_busy_q)) == '0);
      cover (!i_rst && i_retarget && |(fill_busy_q & ~fill_sent_q));
      cover (!i_rst && i_retarget && resp_valid && fill_sent_q[resp_slot]);
      assert (vs_valid_q[f_direct_index] == f_direct_ref_valid);
      // Full stored tags are the lookup reference. A valid entry's low
      // line bits identify its write index.
      for (int entry = 0; entry < int'(VictimLines); entry++) begin
        if (vs_valid_q[entry])
          assert (vs_line_q[entry][DirectIndexBits-1:0] == DirectIndexBits'(entry));
      end
      assert (present0 == (error_present0 ||
          (vs_valid_q[direct_idx0] && vs_line_q[direct_idx0] == win_line0)));
      assert (present1 == (error_present1 ||
          (vs_valid_q[direct_idx1] && vs_line_q[direct_idx1] == win_line1)));
      for (int p = 0; p < 2; p++) begin
        assert (vs_hit[p] == (vs_valid_q[vs_hit_idx[p]] &&
            vs_line_q[vs_hit_idx[p]] == cand_line_q[p]));
        assert (cand_present[p] ==
            ((vs_valid_q[cand_line_q[p][DirectIndexBits-1:0]] &&
              vs_line_q[cand_line_q[p][DirectIndexBits-1:0]] == cand_line_q[p]) ||
             (slot_valid_q[p] && slot_error_q[p] && slot_line_q[p] == cand_line_q[p])));
      end
      cover (vs_valid_q[direct_idx0] && !error_present0 && !present0 &&
             vs_line_q[direct_idx0] != win_line0);
      // Check the request even during reset. The array write itself holds
      // on reset, as does the watched payload below.
      assert (direct_install == {SlotGroups{!i_invalidate && direct_fill}});
      if (f_direct_ref_written)
        assert ({vs_line_q[f_direct_index], f_direct_entry_data,
                 f_direct_entry_sb} == f_direct_ref_payload);
      assert (word1_pos == WordPosBits'(word0_pos + 1'b1) &&
              ask_word1_pos_q == WordPosBits'(ask_pa0_q[OffsetBits:2] + 1'b1));
      assert ((&ask_pa0_q[OffsetBits-1:2]) ||
              (ask_pa1_q[riscv_pkg::PhysAddrBits-1:OffsetBits] ==
               ask_pa0_q[riscv_pkg::PhysAddrBits-1:OffsetBits]));
      // Each owed word is looked up through a fill candidate.
      assert (cand_line_q[owed_parity0] == ask_pa0_q[riscv_pkg::PhysAddrBits-1:OffsetBits] &&
              cand_line_q[owed_parity1] == ask_pa1_q[riscv_pkg::PhysAddrBits-1:OffsetBits]);
      assert (ddr_word0 == direct_word(int'(word0_pos[WordSelBits-1:0]), direct_idx0));
      assert (ddr_word1 == direct_word(int'(word1_pos[WordSelBits-1:0]), direct_idx1));
      assert (ddr_sb0 == direct_sideband(int'(word0_pos[WordSelBits-1:0]), direct_idx0));
      assert (ddr_sb1 == direct_sideband(int'(word1_pos[WordSelBits-1:0]), direct_idx1));
      cover (i_invalidate && direct_fill);
      cover (i_rst && direct_fill);
      cover (vs_valid_q[f_direct_index] && resp_valid && resp_error &&
             fill_line_q[resp_slot][DirectIndexBits-1:0] == f_direct_index);
      cover (word0_pos[WordSelBits-1:0] == WordSelBits'(WordsPerLine - 1) &&
             vs_valid_q[direct_idx0] && vs_valid_q[direct_idx1] && o_instr_valid &&
             !window_fault0 && !window_fault1);
    end
  end
`endif

`ifdef FETCH_PAIR_PROOF
  // Record which VA accompanied each physical sample. The incoming pair's
  // page offsets follow the IMMU's live-PC wiring even while invalid; upper
  // address bits, validity, faults, PC movement, and retarget remain free.
  // Sample the physical pair and translation flags beside the output window.
  // Only active-request bus errors may augment its faults; clean words must
  // have resident data, independently of the publication readiness logic.
  logic f_pair_past_valid = 1'b0;
  logic [riscv_pkg::XLEN-1:0] f_pair_pa_pc_q, f_pair_served_pc_q;
  logic [riscv_pkg::PhysAddrBits-1:0] f_pair_served_pa0_q, f_pair_served_pa1_q;
  logic f_pair_served_valid_q;
  logic [3:0] f_pair_served_translation_q;
  logic [1:0] f_pair_error_q, f_pair_data_q;
  // A boundary window may omit word 1 only when its held request permits it.
  logic f_pair_short_q;
  logic f_pair_owed_need1_q, f_pair_served_need1_q;
  wire f_pair_raw_error0 = slot_valid_q[win_line0[0]] && slot_error_q[win_line0[0]] &&
      slot_line_q[win_line0[0]] == win_line0;
  wire f_pair_raw_error1 = slot_valid_q[win_line1[0]] && slot_error_q[win_line1[0]] &&
      slot_line_q[win_line1[0]] == win_line1;
  wire f_pair_same_va = retarget_now && !i_invalidate && i_pc == ask_q;
  // The owed pair is ready without an error record, which a retarget expires.
  wire f_pair_owed_ready = ask_pa_valid_q && words_ready(
      owns_line0,
      ask_split_q,
      !ask_need_word1_q && (LineAligned || (&ask_pa0_q[RealignOffsetBits-1:2])),
      ask_fault0_q,
      1'b0,
      clean_present0,
      ask_fault1_q,
      1'b0,
      clean_present1
  );
  wire f_pair_replace = f_pair_same_va && !o_instr_valid && f_pair_owed_ready &&
      !window_fault0 && !window_fault1 && i_pa_valid && !i_fault0 && !i_fault1 &&
      (i_pa0 != ask_pa0_q || i_pa1 != ask_pa1_q);
  logic f_pair_invalidated_fault_q;
  wire f_pair_fault_retry = f_pair_invalidated_fault_q && f_pair_same_va &&
      i_pa_valid && !i_fault0 && !i_fault1;
  wire f_pair_error_retry = f_pair_same_va && (f_pair_raw_error0 || f_pair_raw_error1) &&
      i_pa_valid && !i_fault0 && !i_fault1;
  logic f_pair_recovery_q;
  logic [riscv_pkg::XLEN-1:0] f_pair_recovery_pc_q;
  logic [riscv_pkg::PhysAddrBits-1:0] f_pair_recovery_pa0_q, f_pair_recovery_pa1_q;
  logic f_pair_clean_accept_q;
  logic f_pair_refresh_seen_q;
  logic [riscv_pkg::XLEN-1:0] f_pair_refresh_pc_q;
  wire f_pair_refresh = f_pair_clean_accept_q && accepted_prev_q &&
      !o_instr_valid && !ask_pa_valid_q &&
      !retarget_now && !i_pa_valid && (i_pc != ask_q);
  always_ff @(posedge i_clk) begin
    f_pair_past_valid <= 1'b1;
    if (!f_pair_past_valid) assume (i_rst);
    assume (i_pa0[11:0] == i_pc[11:0]);
    assume (i_pa1[11:2] == 10'(i_pa0[11:2] + 1'b1));
    // Off a page's last word, the IMMU gives word 1 word 0's page
    // (immu.sv p_word1_same_page).
    if (!(&i_pa0[11:2]))
      assume (i_pa1[riscv_pkg::PhysAddrBits-1:12] == i_pa0[riscv_pkg::PhysAddrBits-1:12]);
    if (!i_rst && i_line_resp_valid) begin
      assume (i_line_resp_id <= LINE_ID_BITS'(1));
`ifndef FETCH_ACCEPTED
      assume (fill_busy_q[resp_slot] && fill_sent_q[resp_slot]);
`endif
    end
    if (i_rst) begin
      f_pair_pa_pc_q <= '0;
      f_pair_owed_need1_q <= 1'b0;
    end else if (ask_load) begin
      f_pair_pa_pc_q <= i_pc;
      f_pair_owed_need1_q <= i_need_word1;
    end
    f_pair_served_pc_q <= o_instr_valid ? i_pc : f_pair_pa_pc_q;
    f_pair_served_need1_q <= o_instr_valid ? i_need_word1 : f_pair_owed_need1_q;
    f_pair_served_pa0_q <= fetch_pa0;
    f_pair_served_pa1_q <= fetch_pa1;
    f_pair_served_valid_q <= fetch_pa_valid;
    f_pair_served_translation_q <= {
      fetch_fault0, fetch_fault0_page, fetch_fault1, fetch_fault1_page
    };
    // Use raw records for the oracle, independently of error_present's veto.
    f_pair_error_q <= {2{!retarget_now}} & {f_pair_raw_error1, f_pair_raw_error0};
    f_pair_data_q[0] <= DIRECT_LOOKUP ?
        vs_valid_q[direct_idx0] && vs_line_q[direct_idx0] == win_line0 :
        slot_valid_q[win_line0[0]] && !slot_error_q[win_line0[0]] &&
        slot_line_q[win_line0[0]] == win_line0;
    f_pair_short_q <= window_short;
    f_pair_data_q[1] <= DIRECT_LOOKUP ?
        vs_valid_q[direct_idx1] && vs_line_q[direct_idx1] == win_line1 :
        slot_valid_q[win_line1[0]] && !slot_error_q[win_line1[0]] &&
        slot_line_q[win_line1[0]] == win_line1;
    f_pair_invalidated_fault_q <= !i_rst && i_invalidate && ask_pa_valid_q &&
        (ask_fault0_q || ask_fault1_q);
    if (i_rst || i_invalidate) f_pair_recovery_q <= 1'b0;
    else if (f_pair_replace || f_pair_fault_retry || f_pair_error_retry) begin
      f_pair_recovery_q <= 1'b1;
      f_pair_recovery_pc_q <= i_pc;
      f_pair_recovery_pa0_q <= i_pa0;
      f_pair_recovery_pa1_q <= i_pa1;
    end else if (retarget_now || i_pc != f_pair_recovery_pc_q) f_pair_recovery_q <= 1'b0;
    if (i_rst) f_pair_clean_accept_q <= 1'b0;
    else
      f_pair_clean_accept_q <= accepted_now && !i_invalidate && !retarget_now &&
        !o_served_fault0 && !o_served_fault1 && !i_pa_valid && i_pc == served_addr_q;

    if (i_rst || i_invalidate || retarget_now) f_pair_refresh_seen_q <= 1'b0;
    else if (f_pair_refresh) begin
      f_pair_refresh_seen_q <= 1'b1;
      f_pair_refresh_pc_q   <= i_pc;
    end else if (i_pc != f_pair_refresh_pc_q) f_pair_refresh_seen_q <= 1'b0;

    if (f_pair_past_valid && !i_rst) begin
      // Check every pending line, including speculative and borrowed fills.
      p_pair_leading_line : assert (cand_line_q[fill_line0[0]] == fill_line0);
      // The owed word 1 is looked up through the fill candidate of its parity.
      p_pair_word1_line :
      assert (cand_line_q[owed_parity1] == ask_pa1_q[riscv_pkg::PhysAddrBits-1:OffsetBits] &&
              ask_pa1_q[OffsetBits] == owed_parity1);
      p_pair_fill0_owner :
      assert (!fill_busy_q[0] || (CACHED_PROVIDER == riscv_pkg::pma_cached_ok(
          riscv_pkg::XLEN'({fill_line_q[0], {OffsetBits{1'b0}}})
      )));
      p_pair_fill1_owner :
      assert (!fill_busy_q[1] || (CACHED_PROVIDER == riscv_pkg::pma_cached_ok(
          riscv_pkg::XLEN'({fill_line_q[1], {OffsetBits{1'b0}}})
      )));
      p_pair_owed_identity : assert (ask_q == f_pair_pa_pc_q);
      p_pair_owed_width : assert (ask_need_word1_q == f_pair_owed_need1_q);
      p_pair_selected_width :
      assert (fetch_need_word1 == (o_instr_valid ? i_need_word1 : f_pair_owed_need1_q));
      p_pair_selected_identity : assert (fetch_addr == (o_instr_valid ? i_pc : f_pair_pa_pc_q));
      p_pair_page_offset : assert (fetch_addr[11:0] == fetch_pa0[11:0]);
      p_pair_adjacent_words :
      assert (fetch_pa1[OffsetBits:2] == WordPosBits'(fetch_pa0[OffsetBits:2] + 1'b1));
      // Outside a short window, the held word 1 lies in word 0's fetch line.
      p_pair_held_same_line :
      assert ((&ask_pa0_q[RealignOffsetBits-1:2]) ||
              ask_pa1_q[riscv_pkg::PhysAddrBits-1:RealignOffsetBits] ==
              ask_pa0_q[riscv_pkg::PhysAddrBits-1:RealignOffsetBits]);
      if (o_instr_valid) begin
        p_pair_published_identity :
        assert (o_served_word == f_pair_served_pc_q[riscv_pkg::XLEN-1:2]);
        p_pair_published_physical :
        assert ({f_pair_served_pa0_q, f_pair_served_pa1_q} == {ask_pa0_q, ask_pa1_q});
        p_pair_published_validity : assert (ask_pa_valid_q && f_pair_served_valid_q);
        p_pair_published_width : assert (f_pair_served_need1_q == ask_need_word1_q);
        p_pair_published_translation :
        assert (f_pair_served_translation_q == {
          ask_fault0_q, ask_fault0_page_q, ask_fault1_q, ask_fault1_page_q
        });
        p_pair_published_faults :
        assert ({o_served_fault0, o_served_fault0_page, o_served_fault1, o_served_fault1_page} == {
          ask_fault0_q || f_pair_error_q[0], ask_fault0_page_q,
          ask_fault1_q || f_pair_error_q[1], ask_fault1_page_q
        });
        p_pair_published_payload :
        assert ((o_served_fault0 || f_pair_data_q[0]) &&
                (o_served_fault0 || o_served_fault1 ||
                 (f_pair_short_q && !f_pair_served_need1_q) || f_pair_data_q[1]));
        p_pair_word1_certificate :
        assert (o_instr_word1_ready ==
                (f_pair_served_valid_q && (o_served_fault1 || f_pair_data_q[1])));
        p_pair_required_word1 :
        assert (!f_pair_served_need1_q || o_served_fault0 || o_instr_word1_ready);
      end
      if ($past(i_invalidate)) p_pair_invalidate_expires : assert (!ask_pa_valid_q);
      if ($past(!i_rst && !o_instr_valid && retarget_now))
        p_pair_retarget_discards_held_window : assert (!o_instr_valid);
      if (DIRECT_LOOKUP) begin
        for (int k = 0; k < VICTIM_LINES; k++) begin
          if (vs_valid_q[k]) assert (vs_line_q[k][DirectIndexBits-1:0] == DirectIndexBits'(k));
        end
      end
      cover (f_pair_refresh && i_pc[2] != ask_q[2]);
      cover (f_pair_refresh && i_pc[2] == ask_q[2]);
      cover (f_pair_refresh_seen_q && !i_invalidate && !retarget_now && o_instr_valid &&
             i_pa_valid && i_pc == f_pair_refresh_pc_q &&
             o_served_word == f_pair_refresh_pc_q[riscv_pkg::XLEN-1:2] &&
             !o_served_fault0 && !o_served_fault1);
      cover (f_pair_replace);
      cover (o_instr_valid && f_pair_short_q && f_pair_served_need1_q &&
             o_instr_word1_ready && !o_served_fault0 && !o_served_fault1);
      cover (o_instr_valid && f_pair_short_q && f_pair_served_need1_q &&
             !o_served_fault0 && o_served_fault1);
      cover (o_instr_valid && f_pair_short_q && !f_pair_served_need1_q &&
             !o_served_fault0 && !o_instr_word1_ready);
      cover (f_pair_same_va && ask_need_word1_q != i_need_word1);
      cover (f_pair_fault_retry);
      cover (f_pair_error_retry && !o_instr_valid);
      cover (f_pair_error_retry && o_instr_valid);
      cover (f_pair_recovery_q && !i_invalidate && !retarget_now && o_instr_valid &&
             o_served_word == f_pair_recovery_pc_q[riscv_pkg::XLEN-1:2] &&
             f_pair_served_pa0_q == f_pair_recovery_pa0_q &&
             f_pair_served_pa1_q == f_pair_recovery_pa1_q &&
             !o_served_fault0 && !o_served_fault1);
    end
  end
`endif

`ifdef FETCH_ERROR_OWNERSHIP_PROOF
  // Check the fault record against full physical identities independently of
  // the per-parity candidate registers used by the implementation.
  function automatic logic f_error_owner(input logic parity,
                                         input logic [LineAddrBits-1:0] line_addr);
    logic [riscv_pkg::PhysAddrBits-1:0] pa0, pa1;
    logic valid_pa;
    logic [LineAddrBits-1:0] first_line, other_line;
    begin
      pa0 = ask_load ? i_pa0 : ask_pa0_q;
      pa1 = ask_load ? i_pa1 : ask_pa1_q;
      valid_pa = ask_load ? i_pa_valid : ask_pa_valid_q;
      first_line = pa0[riscv_pkg::PhysAddrBits-1:OffsetBits];
      other_line = (&pa0[OffsetBits-1:2]) ?
          pa1[riscv_pkg::PhysAddrBits-1:OffsetBits] : first_line + 1'b1;
      f_error_owner = valid_pa && (line_addr ==
          (parity == first_line[0] ? first_line : other_line));
    end
  endfunction
  // Evaluate reference identities continuously before sampling them with
  // $past; a function temporary inside a conditional process is not history.
  logic [1:0] f_fill_owned, f_slot_owned, f_keep_slot;
  logic [1:0][LineAddrBits-1:0] f_held_candidate;
  for (genvar p = 0; p < 2; p++) begin : gen_error_reference
    assign f_fill_owned[p] = f_error_owner(
        DIRECT_LOOKUP ? fill_line_q[p][0] : 1'(p), fill_line_q[p]
    );
    assign f_slot_owned[p] = f_error_owner(1'(p), slot_line_q[p]);
    assign f_keep_slot[p] = !retarget_now && (!ask_load || !i_pa_valid || f_slot_owned[p]);
    assign f_held_candidate[p] = (ask_pa0_q[OffsetBits] == 1'(p)) ?
        ask_pa0_q[riscv_pkg::PhysAddrBits-1:OffsetBits] :
        ((&ask_pa0_q[OffsetBits-1:2]) ? ask_pa1_q[riscv_pkg::PhysAddrBits-1:OffsetBits] :
         ask_pa0_q[riscv_pkg::PhysAddrBits-1:OffsetBits] + 1'b1);
  end
  // Independent direct-mode fault-record oracle. Engine ids need not be
  // line parity after borrowing, so only a currently owned failed response
  // may replace the record for that physical parity. Successful cache fills
  // and abandoned failures leave other owned records intact.
  logic [1:0] f_direct_error_valid;
  logic [1:0][LineAddrBits-1:0] f_direct_error_line;
  always_ff @(posedge i_clk) begin
    for (int p = 0; p < 2; p++) begin
      if (i_rst || i_invalidate) begin
        f_direct_error_valid[p] <= 1'b0;
      end else begin
        if (f_direct_error_valid[p] && (retarget_now || (ask_load && i_pa_valid && !f_error_owner(
                1'(p), f_direct_error_line[p]
            ))))
          f_direct_error_valid[p] <= 1'b0;
        if (i_line_resp_valid && fill_busy_q[resp_slot] && !fill_discard_q[resp_slot] &&
            i_line_resp_error && fill_line_q[resp_slot][0] == 1'(p) &&
            f_fill_owned[resp_slot]) begin
          f_direct_error_valid[p] <= 1'b1;
          f_direct_error_line[p]  <= fill_line_q[resp_slot];
        end
      end
    end
  end
  logic [1:0] f_borrowed_q;
  logic f_xret_after_intervening_q;
  logic f_xret_spent_after_intervening_q;
  always_ff @(posedge i_clk) begin
    for (int e = 0; e < 2; e++) begin
      if (i_rst) f_borrowed_q[e] <= 1'b0;
      else if (!fill_busy_q[e] && want_fill[e])
        f_borrowed_q[e] <= borrow_demand && (fill_line0[0] != 1'(e));
    end
    if (i_rst || i_invalidate || !CACHED_PROVIDER || !DIRECT_LOOKUP) begin
      f_xret_after_intervening_q <= 1'b0;
      f_xret_spent_after_intervening_q <= 1'b0;
    end else begin
      if (xret_seen_q && i_retarget && !i_xret_retarget) f_xret_after_intervening_q <= 1'b1;
      else if (i_retarget && i_xret_retarget) f_xret_after_intervening_q <= 1'b0;

      if (i_retarget) begin
        f_xret_spent_after_intervening_q <=
            f_xret_after_intervening_q && xret_seen_q && i_xret_retarget;
      end else if (o_instr_valid && served_addr_q == ask_q) begin
        f_xret_spent_after_intervening_q <= 1'b0;
      end
    end
  end
  logic f_error_past_valid = 1'b0;
  always_ff @(posedge i_clk) begin
    f_error_past_valid <= 1'b1;
    if (!f_error_past_valid) assume (i_rst);
    // Word 1 has the next word's page offset, and off a page's last word it
    // lies in word 0's page (immu.sv p_word1_same_page).
    assume (i_pa1[11:2] == 10'(i_pa0[11:2] + 1'b1));
    if (!(&i_pa0[11:2]))
      assume (i_pa1[riscv_pkg::PhysAddrBits-1:12] == i_pa0[riscv_pkg::PhysAddrBits-1:12]);
    // The owed word 1 is looked up through the fill candidate of its parity.
    if (f_error_past_valid)
      assert (cand_line_q[owed_parity1] == ask_pa1_q[riscv_pkg::PhysAddrBits-1:OffsetBits] &&
              ask_pa1_q[OffsetBits] == owed_parity1);
    if (!i_rst && i_line_resp_valid) begin
      assume (i_line_resp_id <= LINE_ID_BITS'(1));
`ifndef FETCH_ACCEPTED
      assume (fill_busy_q[resp_slot] && fill_sent_q[resp_slot]);
`endif
    end
    if (f_error_past_valid && DIRECT_LOOKUP) begin
      assert (error_present0 == (!retarget_now && f_direct_error_valid[win_line0[0]] &&
              f_direct_error_line[win_line0[0]] == win_line0));
      assert (error_present1 == (!retarget_now && f_direct_error_valid[win_line1[0]] &&
              f_direct_error_line[win_line1[0]] == win_line1));
      if ($past(!i_rst && !i_invalidate && CACHED_PROVIDER && i_retarget && !i_xret_retarget)) begin
        assert (!xret_refill_priority_q);
        if ($past(xret_seen_q || published_xret)) assert (xret_seen_q);
      end
      if ($past(!i_rst && !i_invalidate && CACHED_PROVIDER && i_retarget && i_xret_retarget)) begin
        assert (!xret_seen_q && (xret_refill_priority_q == $past(xret_seen_q || published_xret)));
      end
    end
    if (f_error_past_valid) begin
      if (DIRECT_LOOKUP) begin
        cover (!i_rst && borrow_demand);
        cover (!i_rst && f_xret_spent_after_intervening_q &&
               xret_refill_priority_q && !xret_seen_q);
        cover (!i_rst && f_xret_spent_after_intervening_q && borrow_demand);
        cover (!i_rst && !i_invalidate && !fill_discard_q[0] &&
               resp_for_slot[0] && i_line_resp_error &&
               f_fill_owned[0] && f_borrowed_q[0]);
        cover (!i_rst && !i_invalidate && !fill_discard_q[1] &&
               resp_for_slot[1] && i_line_resp_error &&
               f_fill_owned[1] && f_borrowed_q[1]);
      end
    end
    for (int p = 0; p < 2; p++) begin
      if (f_error_past_valid) begin
        assert (cand_line_q[p] == f_held_candidate[p]);
        if (DIRECT_LOOKUP) begin
          assert (slot_valid_q[p] == f_direct_error_valid[p]);
          // A resolved ask must own the full tag. An unresolved ask can
          // only carry the preceding record and cannot publish it.
          if (slot_valid_q[p])
            assert (ask_pa_valid_q ? slot_line_q[p] == f_held_candidate[p] :
                (!o_instr_valid && $past(
                slot_valid_q[p] && !retarget_now
            ) && slot_line_q[p] == $past(
                LineAddrBits'(slot_line_q[p])
            )));
          if (f_direct_error_valid[p])
            assert (slot_error_q[p] && slot_line_q[p] == f_direct_error_line[p]);
          if ($past(
                  !i_rst && !i_invalidate && f_keep_slot[p] && slot_valid_q[p] && slot_error_q[p]
              ))
            assert (slot_valid_q[p] && slot_error_q[p] && slot_line_q[p] == $past(
                LineAddrBits'(slot_line_q[p])
            ));
          if ($past(
                  !i_rst && !i_invalidate && i_line_resp_valid &&
                    fill_busy_q[resp_slot] && !fill_discard_q[resp_slot] &&
                    i_line_resp_error && fill_line_q[resp_slot][0] == 1'(p) &&
                    f_fill_owned[resp_slot]
              )) begin
            assert (slot_valid_q[p] && slot_error_q[p]);
            assert (slot_line_q[p] == $past(LineAddrBits'(fill_line_q[resp_slot])));
          end
          if ($past(
                  !i_rst && !i_invalidate && i_line_resp_valid &&
                    fill_busy_q[resp_slot] && !fill_discard_q[resp_slot] &&
                    i_line_resp_error && fill_line_q[resp_slot][0] == 1'(p) &&
                    !f_fill_owned[resp_slot]
              ))
            // An unowned response cannot install a tag. During a translation
            // gap even a duplicate response leaves the original tag intact.
            assert (!$past(
                direct_err_slot_we[p]
            ) && slot_valid_q[p] == $past(
                slot_valid_q[p] && f_keep_slot[p]
            ) && (!slot_valid_q[p] || (ask_pa_valid_q ? slot_line_q[p] != $past(
                LineAddrBits'(fill_line_q[resp_slot])
            ) : slot_line_q[p] == $past(
                LineAddrBits'(slot_line_q[p])
            ))));
          cover (!i_rst && resp_for_slot[p] && i_line_resp_error &&
                 fill_line_q[p][0] != 1'(p) && f_fill_owned[p]);
          cover (!i_rst && slot_valid_q[p] && slot_error_q[p] &&
                 i_line_resp_valid && !i_line_resp_error &&
                 fill_line_q[resp_slot][0] == 1'(p) &&
                 fill_line_q[resp_slot] != slot_line_q[p]);
        end
        if ($past(i_rst || i_invalidate)) assert (!slot_valid_q[p]);
        if (!DIRECT_LOOKUP && $past(
                !i_rst && !i_invalidate && fill_busy_q[p] && resp_for_slot[p] && !fill_discard_q[p]
            )) begin
          assert (slot_valid_q[p] == !$past(i_line_resp_error && !f_fill_owned[p]));
          assert (slot_error_q[p] == $past(i_line_resp_error));
        end
        if (!DIRECT_LOOKUP && $past(
                !i_rst && !i_invalidate && !resp_for_slot[p] && !copy_now[p] &&
                  slot_error_q[p] && !f_keep_slot[p]
            ))
          assert (!slot_valid_q[p]);
        if (!DIRECT_LOOKUP && $past(
                !i_rst && !i_invalidate && f_keep_slot[p] &&
                  !resp_for_slot[p] && !copy_now[p] && slot_valid_q[p] && slot_error_q[p]
            ))
          assert (slot_valid_q[p] && slot_error_q[p] && slot_line_q[p] == $past(
              LineAddrBits'(slot_line_q[p])
          ));
        cover (!i_rst && !retarget_now && accepted_prev_q && ask_load && i_pa_valid &&
               slot_valid_q[p] && slot_error_q[p] && !f_slot_owned[p]);
        cover (!i_rst && !i_invalidate && !retarget_now && !ask_pa_valid_q &&
               slot_valid_q[p] && slot_error_q[p] && f_slot_owned[p]);
        cover (!i_rst && !i_invalidate && retarget_now && resp_for_slot[p] &&
               i_line_resp_error && f_fill_owned[p]);
        cover (!i_rst && !i_invalidate && resp_for_slot[p] &&
               i_line_resp_error && !f_fill_owned[p]);
      end
    end
  end
`endif

`ifdef FROST_DEBUG_FETCH_ILA
  // Fetch ILA mirrors (build.py --debug-ila). Marked aliases the debug core
  // probes; nothing here feeds the design. Low address bits suffice: the
  // capture is keyed on a page offset.
  (* mark_debug = "true" *) logic [15:0] dbg_ila_fp_pc;
  (* mark_debug = "true" *) logic [15:0] dbg_ila_fp_ask;
  (* mark_debug = "true" *) logic [15:0] dbg_ila_fp_served;
  (* mark_debug = "true" *) logic dbg_ila_fp_window_ready;
  (* mark_debug = "true" *) logic dbg_ila_fp_instr_valid;
  (* mark_debug = "true" *) logic dbg_ila_fp_served_fault0;
  (* mark_debug = "true" *) logic dbg_ila_fp_served_fault1;
  (* mark_debug = "true" *) logic dbg_ila_fp_retarget_now;
  (* mark_debug = "true" *) logic dbg_ila_fp_retarget_in;
  (* mark_debug = "true" *) logic dbg_ila_fp_pa_valid;
  (* mark_debug = "true" *) logic dbg_ila_fp_fault0;
  (* mark_debug = "true" *) logic dbg_ila_fp_fault1;
  (* mark_debug = "true" *) logic [1:0] dbg_ila_fp_fill_busy;
  (* mark_debug = "true" *) logic [1:0] dbg_ila_fp_slot_valid;
  (* mark_debug = "true" *) logic dbg_ila_fp_line_resp_valid;
  (* mark_debug = "true" *) logic dbg_ila_fp_invalidate;
  (* mark_debug = "true" *) logic dbg_ila_fp_pipeline_stall;
  (* mark_debug = "true" *) logic dbg_ila_fp_accepted_prev;
  (* mark_debug = "true" *) logic dbg_ila_fp_replay_consume;
  (* mark_debug = "true" *) logic [31:0] dbg_ila_fp_word0;
  assign dbg_ila_fp_pc = i_pc[15:0];
  assign dbg_ila_fp_ask = ask_q[15:0];
  assign dbg_ila_fp_served = served_addr_q[15:0];
  assign dbg_ila_fp_window_ready = window_ready_q;
  assign dbg_ila_fp_instr_valid = o_instr_valid;
  assign dbg_ila_fp_served_fault0 = served_fault0_q;
  assign dbg_ila_fp_served_fault1 = served_fault1_q;
  assign dbg_ila_fp_retarget_now = retarget_now;
  assign dbg_ila_fp_retarget_in = i_retarget;
  assign dbg_ila_fp_pa_valid = i_pa_valid;
  assign dbg_ila_fp_fault0 = i_fault0;
  assign dbg_ila_fp_fault1 = i_fault1;
  assign dbg_ila_fp_fill_busy = fill_busy_q;
  assign dbg_ila_fp_slot_valid = slot_valid_q;
  assign dbg_ila_fp_line_resp_valid = i_line_resp_valid;
  assign dbg_ila_fp_invalidate = invalidate;
  assign dbg_ila_fp_pipeline_stall = i_pipeline_stall;
  assign dbg_ila_fp_accepted_prev = accepted_prev_q;
  assign dbg_ila_fp_replay_consume = i_fetch_replay_consume;
  assign dbg_ila_fp_word0 = ddr_instr_q[31:0];
`endif


`ifdef FETCH_ACCEPTED
  `include "fetch_accepted.svh"
`endif

endmodule : fetch_provider
