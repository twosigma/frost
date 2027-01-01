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
 * Parameterized reservation station. The wrapper's instances use these depths:
 *   INT_RS=16 (riscv_pkg::IntRsDepth),
 *   MUL_RS=4, MEM_RS=8, FP_RS=6 (riscv_pkg::FpRsDepth)
 *
 * Sources wake from either CDB lane or from done repair. A CDB match in the
 * dispatch cycle is delivered one cycle later from registered lane values,
 * keeping live CDB data and compares off the dispatch writes. Optional
 * allocation-indexed repair avoids comparing repair tags against every
 * resident entry. Port 0 issues the lowest ready index by default, or the
 * oldest ready branch (else oldest ready entry) when AGE_BRANCH_SCHED is set;
 * DUAL_ISSUE (INT_RS) adds port 1, which issues the lowest (or oldest, under
 * AGE_BRANCH_SCHED) ready non-branch entry other than port 0's pick, with its
 * own payload storage and stage2 register. Optional src3 supports FMA. Partial
 * and full flushes clear validity.
 *
 * Control and source fields stay in FFs for parallel wakeup and flush scans.
 * Dispatch payloads have two write ports and are read at issue. Coherent INT
 * port 1 and port 0's opcode use registers; other payload fields use
 * distributed RAM. MEM look-ahead also keeps a register copy of the load class.
 * Valid bits qualify payload use. The INT instance keeps
 * the XLEN-wide pc, link address and predicted target in a ROB-tag-indexed
 * side RAM read behind its port-0 stage2 tag (TAG_INDEXED_BRANCH_PAYLOAD), so
 * the per-entry payload and both stage2 banks carry no XLEN branch words.
 */

module reservation_station #(
    parameter bit PREPARE_ISSUE_CONTROLS = 1'b0,
    parameter int unsigned DEPTH = 8,
    parameter bit HAS_SRC3 = 1'b1,
    // Precompute lookahead winners for both CDB lane-valid bits and read the
    // load class directly with the first-ready one-hot mask.
    parameter bit PREISSUE_VALID_COFACTOR = 1'b0,
    // MEM_RS: precompute the winner for each combination of the two raw CDB
    // lane valids and the early-load token (eight candidates).
    parameter bit PREISSUE_RAW_WAKEUP = 1'b0,
    // With PREISSUE_VALID_COFACTOR, export candidate ready vectors and entry
    // ROB tags so the LQ can match tags before selecting the ready winner.
    parameter bit PREISSUE_READY_EXPORT = 1'b0,
    // Produce a one-hot lowest-index ready winner for issue selection and
    // pre-issue candidate exports (for a PREISSUE_READY_ONEHOT consumer).
    // Requires the generic single-issue selector.
    parameter bit ONEHOT_INDEX_ISSUE = 1'b0,
    parameter bit DISPATCH_REPAIR_BYPASS = 1'b1,
    parameter bit ISSUE_REPAIR_BYPASS = 1'b1,
    // Route repair channels 1-3 to slot 1's saved allocation index and
    // channels 4-6 to slot 2's, one cycle after dispatch. This replaces the
    // resident tag scan without changing wakeup timing. Requires both
    // DISPATCH_REPAIR_BYPASS and ISSUE_REPAIR_BYPASS to be disabled.
    parameter bit ALLOC_INDEXED_REPAIR = 1'b0,
    parameter bit TRACK_INT_WRITEBACK_HINT = 1'b0,
    parameter bit SPECULATIVE_DATA_WRITES = 1'b0,
    // With speculative writes, prefill free entries with slot-1 source values
    // and put slot-2 values at its allocation target. Only rs_valid makes
    // these values observable. alloc_sel_2 selects slot 2 directly from
    // rs_valid and must equal the alloc_idx_2 decode for every free entry.
    parameter bit BROADCAST_FREE_SOURCE_VALUES = 1'b0,
    // Duplicate src1/src2 tags for issue-time CDB compares. Speculative writes
    // complement a slot's tags when it does not target this RS, preventing
    // register merging. Committed writes use normal tags, so both banks must
    // match for every valid entry.
    parameter bit ISSUE_CDB_TAG_SHADOW = 1'b0,
    // With ISSUE_CDB_META_ANCHORS, the number of register copies of the issue
    // tags (i_issue_cdb_tag_bank, i_issue_cdb_2_tag_bank). Each holds the same
    // value as i_issue_cdb_tag / i_issue_cdb_2_tag; entry e's issue compares
    // read copy e * ISSUE_CDB_TAG_BANKS / DEPTH, so each copy has a share of
    // the entries' load. 1 uses the single tag.
    parameter int unsigned ISSUE_CDB_TAG_BANKS = 1,
    // Use separate valid/tag inputs for issue bypass. Their lane identities
    // match i_cdb and i_cdb_2, which supply resident wakeup and deferred capture.
    // When disabled, issue bypass also uses i_cdb and i_cdb_2.
    parameter bit ISSUE_CDB_META_ANCHORS = 1'b0,
    // Capture port 0's final src1/src2 operands in stage2, including CDB and
    // repair bypasses, as port 1 does. Requires HAS_SRC3=0. When disabled,
    // stage2 stores resident or repair values and masks for a later CDB mux.
    parameter bit CAPTURE_PRIMARY_EFFECTIVE_OPERANDS = 1'b0,
    // INT only: a second copy of the stage2 ROB tag for branch checkpoint and
    // age compares, to reduce fanout. The copy loads only on issue_fire, while
    // stage2_rob_tag also loads on idle i_fu_ready cycles, so the two are
    // equal whenever stage2_valid is set.
    parameter bit BRANCH_PREDICATE_TAG_ANCHOR = 1'b0,
    parameter bit TRUST_DISPATCH_VALID = 1'b0,
    // The previous occupancy can omit a two-slot allocation. Only a reserve
    // of at least two permits registered status independent of current
    // dispatch. Smaller reserves use the exact next occupancy.
    parameter int unsigned DISPATCH_STATUS_RESERVE = 0,
    // One registered full flag per independent dispatch decision.
    parameter int unsigned FULL_COPIES = 1,
    // INT only: an independent selector, payload copy and stage2 bank serve
    // the lowest ready nonbranch entry other than port 0's pick. Branches
    // stay on port 0, which has the branch-resolution path.
    parameter bit DUAL_ISSUE = 1'b0,
    // Limit port 1 to entries [0, ISSUE2_WINDOW); 0 or a value above DEPTH
    // selects the whole station. Port 0 sees every entry. Lowest-free
    // allocation fills the window first.
    parameter int unsigned ISSUE2_WINDOW = 0,
    // INT only: schedule oldest ready branch on port 0 (else oldest ready
    // entry) and oldest other ready nonbranch on port 1 using a triangular
    // age matrix. Requires DUAL_ISSUE and full-depth port-1 window.
    parameter bit AGE_BRANCH_SCHED = 1'b0,
    // Enable same-cycle issue bypass from CDB lane 1, like lane 0. When
    // disabled, lane 1 wakes dependents through registered capture a cycle later.
    parameter bit LANE1_ISSUE_BYPASS = 1'b1,
    // Lane 1 can carry a completion a cycle before its registered broadcast.
    // Dispatch then compares its sources with i_dispatch_cdb_2_valid and
    // i_dispatch_cdb_2_tag, which leave that early completion out, instead of
    // i_cdb_2. A source dispatched beside it stays plainly unready and can
    // issue on the broadcast; a deferred capture would cost it a cycle.
    parameter bit DISPATCH_CDB_2_VIEW = 1'b0,
    // INT only: store pc, link_addr and predicted_target by ROB tag. Port 0
    // reads them with its stage2 tag in the o_issue cycle. When disabled,
    // those outputs are zero. A dispatched tag must not already be live in
    // the station, including stage2.
    parameter bit TAG_INDEXED_BRANCH_PAYLOAD = 1'b0,
    // MUL_RS only: block the readiness of divides and vector-config ops while
    // the divider or the vector-config unit holds one, or stage2 holds one.
    // Every issued one then finds its unit idle; multiplies can pass waiting
    // ones. Requires DUAL_ISSUE=0.
    // This parameter also marks the station that feeds int_muldiv_shim, which
    // decodes o_issue.op into its busy output without o_issue.valid. With it
    // set, stage2_op keeps the issue_fire load (gen_stage2_op_issue_fire), so
    // o_issue.op stays at the last issued op while stage 2 is empty. A
    // station feeding that shim must set this parameter.
    parameter bit DIVIDE_ISSUE_GATE = 1'b0,
    // FP only: forward wake from a fixed-latency producer (fp_shim). A source
    // whose tag equals i_fwd_wake_tag counts as ready; an entry issued on it
    // takes i_fwd_value, which arrives the next cycle, the cycle o_issue
    // presents it (and a held stage2 packet keeps that value). A matching
    // entry that stays resident schedules a capture when neither flush input
    // is asserted on the wake edge. It captures i_fwd_value on the following
    // edge even during a flush, making the source ready. If a flush blocks
    // the wake, a surviving entry waits for the producer's CDB broadcast.
    // Requires the generic station form:
    // PREPARE_ISSUE_CONTROLS, CAPTURE_PRIMARY_EFFECTIVE_OPERANDS,
    // ALLOC_INDEXED_REPAIR and DUAL_ISSUE off.
    parameter bit FWD_WAKE = 1'b0,
    // FP only, with DIVIDE_ISSUE_GATE: the gated class is every FP operation
    // the FP pipeline does not execute (fp_engine operations), instead of the
    // integer divides.
    parameter bit FP_ENGINE_GATE = 1'b0,
    // Back-to-back wakeup. A packet in either of INT_RS's stage-2 registers
    // (lane 0 for port 0, lane 1 for port 1) that writes the CDB wakes its
    // consumers for issue in the same cycle, and an entry issued on it
    // captures that lane's ALU result (i_b2b_value or i_b2b_value_2), which
    // the ALU computes from the stage-2 payload in that cycle. Port 0 always
    // issues on a wake; port 1 also issues on a wake when B2B_PORT1 is set.
    // The wake changes no resident state: an entry that does not issue waits
    // for the CDB broadcast. INT_RS reads the lanes from its own stage-2
    // registers, which requires PREPARE_ISSUE_CONTROLS,
    // CAPTURE_PRIMARY_EFFECTIVE_OPERANDS, DUAL_ISSUE and
    // TRACK_INT_WRITEBACK_HINT. Both forms require HAS_SRC3 and FWD_WAKE off.
    parameter bit B2B_WAKEUP = 1'b0,
    // INT only, with B2B_WAKEUP: allow port 1 to wake and capture operands
    // from both back-to-back ALU lanes.
    parameter bit B2B_PORT1 = 1'b0,
    // Register admission with the producer packet using next cycle's guard.
    // External lanes receive the producer's already-qualified register copies.
    parameter bit B2B_REGISTER_ADMISSION = 1'b0,
    // With B2B_WAKEUP: read INT_RS's lanes from i_b2b_lane_valid and
    // i_b2b_lane_tag, register copies INT_RS exports (MEM_RS and MUL_RS).
    // Requires DUAL_ISSUE off.
    parameter bit B2B_EXTERNAL_LANES = 1'b0,
    // With B2B_WAKEUP and internal lanes: the number of register copies of
    // both lanes on o_b2b_lane_valid and o_b2b_lane_tag, one per station
    // that wakes from them.
    parameter int unsigned B2B_LANE_EXPORTS = 0,
    // MEM_RS only: one bit per entry marks an FP store (is_fp_mem with
    // mem_needs_sq). Every allocation writes the bit, and o_has_fp_store is
    // set while a valid entry carries it. When disabled, the station has no
    // such bits and o_has_fp_store is zero.
    parameter bit TRACK_FP_STORE = 1'b0,
    // formal/reservation_station.sby uses free inputs and assumes dispatch
    // requirements. formal/tomasulo_wrapper.sby sets this to 0: its real
    // routing, capacity and flush logic must satisfy those requirements.
    // The branch-payload tag constraint becomes an assertion in that mode;
    // station-specific covers run only in the standalone environment.
    parameter bit FORMAL_STANDALONE_ENV = 1'b1
) (
    input logic i_clk,
    input logic i_rst_n,
    input logic i_b2b_allow = 1'b1,
    input logic i_b2b_allow_next = 1'b1,

    // =========================================================================
    // Dispatch Interface (from Dispatch Unit)
    // =========================================================================
    input riscv_pkg::rs_dispatch_t i_dispatch,
    // Slot-2 dispatch packet, valid only when routed to this RS.
    input riscv_pkg::rs_dispatch_t i_dispatch_2,
    // Registered intent that slot 1 targets this RS, before bundle admission.
    //   1. alloc_idx_2 always uses i_intent_1. When dispatch_fire_2 is true,
    //      bundle atomicity requires i_intent_1 == dispatch_fire, so this
    //      chooses the same index as a dispatch_fire-based select.
    //   2. Speculative slot-2 writes use intent to choose capacity. A blocked
    //      dispatch can only write a free entry; rs_valid stays clear.
    //   3. ISSUE_CDB_TAG_SHADOW uses intent to choose slot 1's normal or
    //      complemented tag.
    input logic i_intent_1,
    output logic [FULL_COPIES-1:0] o_full,
    // Registered: at most one free entry, so a two-slot bundle cannot fit.
    // With DISPATCH_STATUS_RESERVE >= 2, use the previous occupancy with
    // that many entries held back.
    output logic o_full_for_2,

    // =========================================================================
    // CDB Snoop / Wakeup
    // =========================================================================
    input riscv_pkg::cdb_broadcast_t i_cdb,

    // Second CDB lane; LANE1_ISSUE_BYPASS controls same-cycle issue bypass.
    input riscv_pkg::cdb_broadcast_t i_cdb_2,

    // DISPATCH_CDB_2_VIEW only: lane 1 without an early completion. When valid
    // it equals i_cdb_2.
    input logic                                        i_dispatch_cdb_2_valid = 1'b0,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_dispatch_cdb_2_tag = '0,

    // Optional narrow issue-only CDB views. When ISSUE_CDB_META_ANCHORS=1,
    // only these valid/tag fields feed the live issue/readiness compares;
    // operand values still come from i_cdb/i_cdb_2 on the capture edge.
    input logic                                        i_issue_cdb_valid,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_issue_cdb_tag,
    input logic                                        i_issue_cdb_2_valid,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_issue_cdb_2_tag,
    input logic [ISSUE_CDB_TAG_BANKS-1:0][riscv_pkg::ReorderBufferTagWidth-1:0]
        i_issue_cdb_tag_bank = '0,
    input logic [ISSUE_CDB_TAG_BANKS-1:0][riscv_pkg::ReorderBufferTagWidth-1:0]
        i_issue_cdb_2_tag_bank = '0,

    // Registered ROB-done repair wakeups from dispatch. These carry operands
    // whose CDB broadcast happened before the consumer was dispatched.
    // Channels 1-3: slot-1 sources. Channels 4-6: slot-2 sources. In generic
    // mode the tags CAM-snoop resident entries; ALLOC_INDEXED_REPAIR instead
    // uses the saved allocation targets and ignores these tags in synthesis.
    input logic                                        i_repair_valid_1,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_repair_tag_1,
    input logic [                 riscv_pkg::ValW-1:0] i_repair_value_1,
    input logic                                        i_repair_valid_2,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_repair_tag_2,
    input logic [                 riscv_pkg::ValW-1:0] i_repair_value_2,
    input logic                                        i_repair_valid_3,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_repair_tag_3,
    input logic [                 riscv_pkg::ValW-1:0] i_repair_value_3,
    input logic                                        i_repair_valid_4,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_repair_tag_4,
    input logic [                 riscv_pkg::ValW-1:0] i_repair_value_4,
    input logic                                        i_repair_valid_5,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_repair_tag_5,
    input logic [                 riscv_pkg::ValW-1:0] i_repair_value_5,
    input logic                                        i_repair_valid_6,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_repair_tag_6,
    input logic [                 riscv_pkg::ValW-1:0] i_repair_value_6,

    // =========================================================================
    // Issue Interface (to Functional Unit)
    // =========================================================================
    output riscv_pkg::rs_issue_t                                        o_issue,
    input  logic                                                        i_fu_ready,
    // DIVIDE_ISSUE_GATE only: the divider or the vector-config unit holds an
    // operation or its result.
    input  logic                                                        i_divider_busy,
    // FWD_WAKE only: the producer's tag one cycle before its value.
    input  logic                                                        i_fwd_wake_valid = 1'b0,
    input  logic                 [riscv_pkg::ReorderBufferTagWidth-1:0] i_fwd_wake_tag = '0,
    input  logic                 [                 riscv_pkg::FLEN-1:0] i_fwd_value = '0,
    // B2B_WAKEUP only: the ALU results of the packets in INT_RS's two
    // stage-2 registers, valid whenever the register holds a packet.
    input  logic                 [                 riscv_pkg::ValW-1:0] i_b2b_value = '0,
    input  logic                 [                 riscv_pkg::ValW-1:0] i_b2b_value_2 = '0,
    // B2B_EXTERNAL_LANES only: INT_RS's lanes, lane k at index k.
    input  logic                 [                                 1:0] i_b2b_lane_valid = '0,
    input logic [1:0] i_b2b_lane_admitted = '0,
    input  logic [1:0][riscv_pkg::ReorderBufferTagWidth-1:0] i_b2b_lane_tag = '0,
    // B2B_LANE_EXPORTS: copy c of the lanes at index c, lane k at index k.
    output logic [(B2B_LANE_EXPORTS > 0 ? B2B_LANE_EXPORTS : 1)-1:0][1:0] o_b2b_lane_valid,
    output logic [(B2B_LANE_EXPORTS > 0 ? B2B_LANE_EXPORTS : 1)-1:0][1:0] o_b2b_lane_admitted,
    output logic [(B2B_LANE_EXPORTS > 0 ? B2B_LANE_EXPORTS : 1)-1:0][1:0]
                 [riscv_pkg::ReorderBufferTagWidth-1:0] o_b2b_lane_tag,
    output logic                                                        o_issue_writes_cdb_hint,
    // Same-edge copy of the stage2 ROB tag used only by branch-resolution
    // predicates (BRANCH_PREDICATE_TAG_ANCHOR). Off, it aliases stage2_rob_tag.
    output logic                 [riscv_pkg::ReorderBufferTagWidth-1:0] o_branch_predicate_tag,
    // Stage2 holds a JALR (o_issue.is_jalr without the issue packet), for
    // logic that feeds i_fu_ready. It loads only on issue_fire, so while
    // stage 2 is empty it keeps the last issued packet's bit.
    output logic                                                        o_issue_is_jalr,
    // Stage2 offers a result (o_issue.valid without i_fu_ready), for logic that
    // feeds i_fu_ready or that applies it last.
    output logic                                                        o_issue_staged,
`ifdef FROST_RVY
    // Effective barrel amount when the primary operands are captured at issue.
    output logic [5:0] o_issue_shift_amount,
    // MEM_RS: src1 is a valid, unsealed capability with finite bounds.
    output logic o_mem_bounds_pending,
`endif

    // Second issue port (DUAL_ISSUE only; tied off otherwise).
    output riscv_pkg::rs_issue_t       o_issue_2,
    input  logic                       i_fu_ready_2,
    // Stage2b offers a result (o_issue_2.valid without i_fu_ready_2).
    output logic                       o_issue_2_staged,
    output logic                       o_issue_writes_cdb_hint_2,
    // Effective barrel amount captured on the same edge as port-1 operands.
    output logic                 [5:0] o_issue_shift_amount_2,

    // =========================================================================
    // Current Issue Payload Peek (combinational, independent of i_fu_ready)
    // =========================================================================
    output logic o_next_issue_valid,
    output logic o_next_issue_is_sc,
    output logic o_next_issue_needs_lq,

    // =========================================================================
    // Pre-issue look-ahead during stage2 capture, one cycle before the earliest
    // o_issue fire. Stage2 may hold while the FU is busy. MEM_RS exposes the
    // selected tag and mem_needs_lq so the LQ can register its address-update
    // match before downstream issue.
    // =========================================================================
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_pre_issue_rob_tag,
    // Four merged-valid or eight raw-wakeup outcomes and their selector. The
    // LQ registers their CAM results and the selector on the same edge.
    output logic [(PREISSUE_RAW_WAKEUP ? 8 : 4)*riscv_pkg::ReorderBufferTagWidth-1:0]
        o_pre_issue_rob_tags,
    output logic [(PREISSUE_RAW_WAKEUP ? 3 : 2)-1:0] o_pre_issue_sel,
    // PREISSUE_READY_EXPORT: candidate c's ready vector at [c*DEPTH +: DEPTH]
    // (its winner is the lowest set bit, entry 0 when none is set) and entry
    // e's ROB tag at [e*ReorderBufferTagWidth +: ReorderBufferTagWidth].
    // Zero otherwise.
    output logic [(PREISSUE_RAW_WAKEUP ? 8 : 4)*DEPTH-1:0] o_pre_issue_ready,
    output logic [DEPTH*riscv_pkg::ReorderBufferTagWidth-1:0] o_pre_issue_entry_tags,
    input logic [2:0] i_pre_issue_raw_valid,
    input logic [3*riscv_pkg::ReorderBufferTagWidth-1:0] i_pre_issue_raw_tags,
    output logic o_pre_issue_needs_lq,

    // =========================================================================
    // Flush Control
    // =========================================================================
    input logic                                        i_flush_en,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_flush_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_rob_head_tag,
    input logic                                        i_flush_all,

    // =========================================================================
    // Status / Debug
    // =========================================================================
    output logic                       o_empty,
    output logic [$clog2(DEPTH+1)-1:0] o_count,
    // TRACK_FP_STORE: a resident entry is an FP store. Like o_count, it leaves
    // out a packet held in stage2.
    output logic                       o_has_fp_store,

    // =========================================================================
    // Head-wait diagnostic observation (combinational, for perf counters)
    // =========================================================================
    // Report whether the queried ROB tag is resident, ready or in stage2.
    // Used only for head-wait performance counters.
    input  logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_head_query_tag,
    output logic                                        o_head_query_in_rs,
    output logic                                        o_head_query_rs_ready,
    output logic                                        o_head_query_in_stage2,

    // Registered performance event: port 0 fires with another ready entry.
    // It measures single-port limits only; port-1 issue is not subtracted.
    output logic o_perf_two_ready_one_issued
);

  // ===========================================================================
  // Local Parameters
  // ===========================================================================
  localparam int unsigned ReorderBufferTagWidth = riscv_pkg::ReorderBufferTagWidth;
  localparam int unsigned XLEN = riscv_pkg::XLEN;
  localparam int unsigned ValW = riscv_pkg::ValW;
  localparam int unsigned CheckpointIdWidth = riscv_pkg::CheckpointIdWidth;
  localparam int unsigned CountWidth = $clog2(DEPTH + 1);
  localparam int unsigned DispatchFullThreshold =
      (DISPATCH_STATUS_RESERVE >= DEPTH) ? 0 : (DEPTH - DISPATCH_STATUS_RESERVE);
  localparam int unsigned DispatchFullFor2Threshold =
      ((DISPATCH_STATUS_RESERVE + 1) >= DEPTH) ? 0 :
      (DEPTH - DISPATCH_STATUS_RESERVE - 1);

  // ===========================================================================
  // Helper Functions
  // ===========================================================================

  // Check if entry_tag is younger than flush_tag (relative to rob_head)
  function automatic logic should_flush_entry(input logic [ReorderBufferTagWidth-1:0] entry_tag,
                                              input logic [ReorderBufferTagWidth-1:0] flush_tag,
                                              input logic [ReorderBufferTagWidth-1:0] head);
    logic [ReorderBufferTagWidth:0] entry_age;
    logic [ReorderBufferTagWidth:0] flush_age;
    begin
      entry_age = {1'b0, entry_tag} - {1'b0, head};
      flush_age = {1'b0, flush_tag} - {1'b0, head};
      should_flush_entry = entry_age > flush_age;
    end
  endfunction

  function automatic logic [DEPTH-1:0] index_to_onehot(input logic [$clog2(DEPTH)-1:0] index);
    begin
      index_to_onehot = '0;
      index_to_onehot[index] = 1'b1;
    end
  endfunction

  function automatic logic int_rs_writes_cdb(input riscv_pkg::instr_op_e op);
    begin
      case (op)
        riscv_pkg::BEQ,
        riscv_pkg::BNE,
        riscv_pkg::BLT,
        riscv_pkg::BGE,
        riscv_pkg::BLTU,
        riscv_pkg::BGEU:
        int_rs_writes_cdb = 1'b0;
        default: int_rs_writes_cdb = 1'b1;
      endcase
    end
  endfunction

  function automatic logic done_repair_match(input logic [ReorderBufferTagWidth-1:0] tag);
    begin
      if (ALLOC_INDEXED_REPAIR) begin
        done_repair_match = 1'b0;
      end else begin
        done_repair_match =
            (i_repair_valid_1 && tag == i_repair_tag_1) ||
            (i_repair_valid_2 && tag == i_repair_tag_2) ||
            (i_repair_valid_3 && tag == i_repair_tag_3) ||
            (i_repair_valid_4 && tag == i_repair_tag_4) ||
            (i_repair_valid_5 && tag == i_repair_tag_5) ||
            (i_repair_valid_6 && tag == i_repair_tag_6);
      end
    end
  endfunction

  function automatic logic [ValW-1:0] done_repair_value(
      input logic [ReorderBufferTagWidth-1:0] tag);
    begin
      if (ALLOC_INDEXED_REPAIR) begin
        done_repair_value = '0;
      end else if (i_repair_valid_1 && tag == i_repair_tag_1) begin
        done_repair_value = i_repair_value_1;
      end else if (i_repair_valid_2 && tag == i_repair_tag_2) begin
        done_repair_value = i_repair_value_2;
      end else if (i_repair_valid_3 && tag == i_repair_tag_3) begin
        done_repair_value = i_repair_value_3;
      end else if (i_repair_valid_4 && tag == i_repair_tag_4) begin
        done_repair_value = i_repair_value_4;
      end else if (i_repair_valid_5 && tag == i_repair_tag_5) begin
        done_repair_value = i_repair_value_5;
      end else if (i_repair_valid_6 && tag == i_repair_tag_6) begin
        done_repair_value = i_repair_value_6;
      end else begin
        done_repair_value = '0;
      end
    end
  endfunction

  // ===========================================================================
  // Dispatch Field Extraction
  // ===========================================================================

  wire                                              dispatch_valid = i_dispatch.valid;
  wire                  [ReorderBufferTagWidth-1:0] dispatch_rob_tag = i_dispatch.rob_tag;
  riscv_pkg::instr_op_e                             dispatch_op;
  assign dispatch_op = i_dispatch.op;
  wire dispatch_src1_ready = i_dispatch.src1_ready;
  wire [ReorderBufferTagWidth-1:0] dispatch_src1_tag = i_dispatch.src1_tag;
  wire [ValW-1:0] dispatch_src1_value = i_dispatch.src1_value;
  wire dispatch_src2_ready = i_dispatch.src2_ready;
  wire [ReorderBufferTagWidth-1:0] dispatch_src2_tag = i_dispatch.src2_tag;
  wire [ValW-1:0] dispatch_src2_value = i_dispatch.src2_value;
  wire dispatch_src3_ready = i_dispatch.src3_ready;
  wire [ReorderBufferTagWidth-1:0] dispatch_src3_tag = i_dispatch.src3_tag;
  wire [ValW-1:0] dispatch_src3_value = i_dispatch.src3_value;
  wire [XLEN-1:0] dispatch_imm = i_dispatch.imm;
  wire [11:0] dispatch_jalr_imm = i_dispatch.jalr_imm;
  wire dispatch_use_imm = i_dispatch.use_imm;
  wire [2:0] dispatch_rm = i_dispatch.rm;
  wire dispatch_predicted_target_ok = i_dispatch.predicted_target_ok;
  wire dispatch_is_compressed = i_dispatch.is_compressed;
  wire dispatch_predicted_taken = i_dispatch.predicted_taken;
  wire dispatch_is_fp_mem = i_dispatch.is_fp_mem;
  wire dispatch_mem_needs_lq = i_dispatch.mem_needs_lq;
  wire dispatch_mem_needs_sq = i_dispatch.mem_needs_sq;
  riscv_pkg::mem_size_e dispatch_mem_size;
  assign dispatch_mem_size = i_dispatch.mem_size;
  wire dispatch_mem_signed = i_dispatch.mem_signed;
  wire [11:0] dispatch_csr_addr = i_dispatch.csr_addr;
  wire [4:0] dispatch_csr_imm = i_dispatch.csr_imm;
  wire dispatch_has_checkpoint = i_dispatch.has_checkpoint;
  wire [CheckpointIdWidth-1:0] dispatch_checkpoint_id = i_dispatch.checkpoint_id;
  wire dispatch_is_call = i_dispatch.is_call;
  wire dispatch_is_return = i_dispatch.is_return;
  wire dispatch_src1_repair_match =
      DISPATCH_REPAIR_BYPASS && !dispatch_src1_ready && done_repair_match(
      dispatch_src1_tag
  );
  wire dispatch_src2_repair_match =
      DISPATCH_REPAIR_BYPASS && !dispatch_src2_ready && done_repair_match(
      dispatch_src2_tag
  );
  wire dispatch_src3_repair_match =
      DISPATCH_REPAIR_BYPASS && !dispatch_src3_ready && done_repair_match(
      dispatch_src3_tag
  );
  wire [ValW-1:0] dispatch_src1_stored_value = dispatch_src1_repair_match ? done_repair_value(
      dispatch_src1_tag
  ) : dispatch_src1_value;
  wire [ValW-1:0] dispatch_src2_stored_value = dispatch_src2_repair_match ? done_repair_value(
      dispatch_src2_tag
  ) : dispatch_src2_value;
  wire [ValW-1:0] dispatch_src3_stored_value = dispatch_src3_repair_match ? done_repair_value(
      dispatch_src3_tag
  ) : dispatch_src3_value;
  // Lane 1 as both dispatch slots compare it, for the match and the deferral.
  wire dispatch_cdb_2_valid = DISPATCH_CDB_2_VIEW ? i_dispatch_cdb_2_valid : i_cdb_2.valid;
  wire [ReorderBufferTagWidth-1:0] dispatch_cdb_2_tag =
      DISPATCH_CDB_2_VIEW ? i_dispatch_cdb_2_tag : i_cdb_2.tag;
  wire dispatch_src1_cdb0_match =
      !dispatch_src1_ready && i_cdb.valid && dispatch_src1_tag == i_cdb.tag;
  wire dispatch_src2_cdb0_match =
      !dispatch_src2_ready && i_cdb.valid && dispatch_src2_tag == i_cdb.tag;
  wire dispatch_src3_cdb0_match =
      !dispatch_src3_ready && i_cdb.valid && dispatch_src3_tag == i_cdb.tag;
  wire dispatch_src1_cdb1_match =
      !dispatch_src1_ready && dispatch_cdb_2_valid && dispatch_src1_tag == dispatch_cdb_2_tag;
  wire dispatch_src2_cdb1_match =
      !dispatch_src2_ready && dispatch_cdb_2_valid && dispatch_src2_tag == dispatch_cdb_2_tag;
  wire dispatch_src3_cdb1_match =
      !dispatch_src3_ready && dispatch_cdb_2_valid && dispatch_src3_tag == dispatch_cdb_2_tag;

  // Register a dispatch-cycle CDB match as {pend, lane}, then write its
  // saved lane value and set ready at the next edge. Without a repair issue
  // bypass, the source cannot issue during that delivery cycle because its
  // stored ready bit is still clear. A dispatch repair bypass already supplies
  // the value and ready bit, so it needs no deferred capture.
  (* keep = "true" *)
  wire dispatch_src1_cdb_defer_if_unready;
  assign dispatch_src1_cdb_defer_if_unready =
      ((i_cdb.valid && dispatch_src1_tag == i_cdb.tag) ||
       (dispatch_cdb_2_valid && dispatch_src1_tag == dispatch_cdb_2_tag)) &&
      !(DISPATCH_REPAIR_BYPASS && done_repair_match(
      dispatch_src1_tag
  ));
  wire dispatch_src1_cdb_defer = !dispatch_src1_ready && dispatch_src1_cdb_defer_if_unready;
  (* keep = "true" *)
  wire dispatch_src2_cdb_defer_if_unready;
  assign dispatch_src2_cdb_defer_if_unready =
      ((i_cdb.valid && dispatch_src2_tag == i_cdb.tag) ||
       (dispatch_cdb_2_valid && dispatch_src2_tag == dispatch_cdb_2_tag)) &&
      !(DISPATCH_REPAIR_BYPASS && done_repair_match(
      dispatch_src2_tag
  ));
  wire dispatch_src2_cdb_defer = !dispatch_src2_ready && dispatch_src2_cdb_defer_if_unready;
  (* keep = "true" *)
  wire dispatch_src3_cdb_defer_if_unready;
  assign dispatch_src3_cdb_defer_if_unready =
      ((i_cdb.valid && dispatch_src3_tag == i_cdb.tag) ||
       (dispatch_cdb_2_valid && dispatch_src3_tag == dispatch_cdb_2_tag)) &&
      !(DISPATCH_REPAIR_BYPASS && done_repair_match(
      dispatch_src3_tag
  ));
  wire dispatch_src3_cdb_defer = !dispatch_src3_ready && dispatch_src3_cdb_defer_if_unready;
  // Delivery lane: 0 selects i_cdb, 1 selects i_cdb_2. Distinct lane tags
  // permit at most one match; the guard preserves lane-0 priority otherwise.
  wire dispatch_src1_cdb_defer_lane = dispatch_src1_cdb1_match && !dispatch_src1_cdb0_match;
  wire dispatch_src2_cdb_defer_lane = dispatch_src2_cdb1_match && !dispatch_src2_cdb0_match;
  wire dispatch_src3_cdb_defer_lane = dispatch_src3_cdb1_match && !dispatch_src3_cdb0_match;

  // Slot-2 field aliases; valid packets are already routed to this RS.
  wire dispatch_valid_2 = i_dispatch_2.valid;
  wire [ReorderBufferTagWidth-1:0] dispatch_rob_tag_2 = i_dispatch_2.rob_tag;
  riscv_pkg::instr_op_e dispatch_op_2;
  assign dispatch_op_2 = i_dispatch_2.op;
  wire dispatch_src1_ready_2 = i_dispatch_2.src1_ready;
  wire [ReorderBufferTagWidth-1:0] dispatch_src1_tag_2 = i_dispatch_2.src1_tag;
  wire [ValW-1:0] dispatch_src1_value_2 = i_dispatch_2.src1_value;
  wire dispatch_src2_ready_2 = i_dispatch_2.src2_ready;
  wire [ReorderBufferTagWidth-1:0] dispatch_src2_tag_2 = i_dispatch_2.src2_tag;
  wire [ValW-1:0] dispatch_src2_value_2 = i_dispatch_2.src2_value;
  wire dispatch_src3_ready_2 = i_dispatch_2.src3_ready;
  wire [ReorderBufferTagWidth-1:0] dispatch_src3_tag_2 = i_dispatch_2.src3_tag;
  wire [ValW-1:0] dispatch_src3_value_2 = i_dispatch_2.src3_value;
  wire [XLEN-1:0] dispatch_imm_2 = i_dispatch_2.imm;
  wire [11:0] dispatch_jalr_imm_2 = i_dispatch_2.jalr_imm;
  wire dispatch_use_imm_2 = i_dispatch_2.use_imm;
  wire [2:0] dispatch_rm_2 = i_dispatch_2.rm;
  wire dispatch_predicted_target_ok_2 = i_dispatch_2.predicted_target_ok;
  wire dispatch_is_compressed_2 = i_dispatch_2.is_compressed;
  wire dispatch_predicted_taken_2 = i_dispatch_2.predicted_taken;
  wire dispatch_is_fp_mem_2 = i_dispatch_2.is_fp_mem;
  wire dispatch_mem_needs_lq_2 = i_dispatch_2.mem_needs_lq;
  wire dispatch_mem_needs_sq_2 = i_dispatch_2.mem_needs_sq;
  riscv_pkg::mem_size_e dispatch_mem_size_2;
  assign dispatch_mem_size_2 = i_dispatch_2.mem_size;
  wire dispatch_mem_signed_2 = i_dispatch_2.mem_signed;
  wire [11:0] dispatch_csr_addr_2 = i_dispatch_2.csr_addr;
  wire [4:0] dispatch_csr_imm_2 = i_dispatch_2.csr_imm;
  wire dispatch_has_checkpoint_2 = i_dispatch_2.has_checkpoint;
  wire [CheckpointIdWidth-1:0] dispatch_checkpoint_id_2 = i_dispatch_2.checkpoint_id;
  wire dispatch_is_call_2 = i_dispatch_2.is_call;
  wire dispatch_is_return_2 = i_dispatch_2.is_return;
  wire dispatch_src1_repair_match_2 =
      DISPATCH_REPAIR_BYPASS && !dispatch_src1_ready_2 && done_repair_match(
      dispatch_src1_tag_2
  );
  wire dispatch_src2_repair_match_2 =
      DISPATCH_REPAIR_BYPASS && !dispatch_src2_ready_2 && done_repair_match(
      dispatch_src2_tag_2
  );
  wire dispatch_src3_repair_match_2 =
      DISPATCH_REPAIR_BYPASS && !dispatch_src3_ready_2 && done_repair_match(
      dispatch_src3_tag_2
  );
  wire [ValW-1:0] dispatch_src1_stored_value_2 = dispatch_src1_repair_match_2 ? done_repair_value(
      dispatch_src1_tag_2
  ) : dispatch_src1_value_2;
  wire [ValW-1:0] dispatch_src2_stored_value_2 = dispatch_src2_repair_match_2 ? done_repair_value(
      dispatch_src2_tag_2
  ) : dispatch_src2_value_2;
  wire [ValW-1:0] dispatch_src3_stored_value_2 = dispatch_src3_repair_match_2 ? done_repair_value(
      dispatch_src3_tag_2
  ) : dispatch_src3_value_2;
  wire dispatch_src1_cdb0_match_2 =
      !dispatch_src1_ready_2 && i_cdb.valid && dispatch_src1_tag_2 == i_cdb.tag;
  wire dispatch_src2_cdb0_match_2 =
      !dispatch_src2_ready_2 && i_cdb.valid && dispatch_src2_tag_2 == i_cdb.tag;
  wire dispatch_src3_cdb0_match_2 =
      !dispatch_src3_ready_2 && i_cdb.valid && dispatch_src3_tag_2 == i_cdb.tag;
  wire dispatch_src1_cdb1_match_2 =
      !dispatch_src1_ready_2 && dispatch_cdb_2_valid && dispatch_src1_tag_2 == dispatch_cdb_2_tag;
  wire dispatch_src2_cdb1_match_2 =
      !dispatch_src2_ready_2 && dispatch_cdb_2_valid && dispatch_src2_tag_2 == dispatch_cdb_2_tag;
  wire dispatch_src3_cdb1_match_2 =
      !dispatch_src3_ready_2 && dispatch_cdb_2_valid && dispatch_src3_tag_2 == dispatch_cdb_2_tag;

  // Slot-2 deferred CDB capture.
  (* keep = "true" *)
  wire dispatch_src1_cdb_defer_if_unready_2;
  assign dispatch_src1_cdb_defer_if_unready_2 =
      ((i_cdb.valid && dispatch_src1_tag_2 == i_cdb.tag) ||
       (dispatch_cdb_2_valid && dispatch_src1_tag_2 == dispatch_cdb_2_tag)) &&
      !(DISPATCH_REPAIR_BYPASS && done_repair_match(
      dispatch_src1_tag_2
  ));
  wire dispatch_src1_cdb_defer_2 = !dispatch_src1_ready_2 && dispatch_src1_cdb_defer_if_unready_2;
  (* keep = "true" *)
  wire dispatch_src2_cdb_defer_if_unready_2;
  assign dispatch_src2_cdb_defer_if_unready_2 =
      ((i_cdb.valid && dispatch_src2_tag_2 == i_cdb.tag) ||
       (dispatch_cdb_2_valid && dispatch_src2_tag_2 == dispatch_cdb_2_tag)) &&
      !(DISPATCH_REPAIR_BYPASS && done_repair_match(
      dispatch_src2_tag_2
  ));
  wire dispatch_src2_cdb_defer_2 = !dispatch_src2_ready_2 && dispatch_src2_cdb_defer_if_unready_2;
  (* keep = "true" *)
  wire dispatch_src3_cdb_defer_if_unready_2;
  assign dispatch_src3_cdb_defer_if_unready_2 =
      ((i_cdb.valid && dispatch_src3_tag_2 == i_cdb.tag) ||
       (dispatch_cdb_2_valid && dispatch_src3_tag_2 == dispatch_cdb_2_tag)) &&
      !(DISPATCH_REPAIR_BYPASS && done_repair_match(
      dispatch_src3_tag_2
  ));
  wire dispatch_src3_cdb_defer_2 = !dispatch_src3_ready_2 && dispatch_src3_cdb_defer_if_unready_2;
  wire dispatch_src1_cdb_defer_lane_2 = dispatch_src1_cdb1_match_2 && !dispatch_src1_cdb0_match_2;
  wire dispatch_src2_cdb_defer_lane_2 = dispatch_src2_cdb1_match_2 && !dispatch_src2_cdb0_match_2;
  wire dispatch_src3_cdb_defer_lane_2 = dispatch_src3_cdb1_match_2 && !dispatch_src3_cdb0_match_2;

  // ===========================================================================
  // Stage 2 Pipeline Register
  // ===========================================================================
  // Stage2 holds the selected payload and operands for downstream issue.
  // It presents a one-shot valid when fu_ready is high; branch words may
  // come from the tag-indexed side RAM.

  logic [1:0] prepare_next;
`ifdef FROST_RVY
  // INT_RS keeps an address-changing operation resident for one extra
  // edge. The shim samples the address then checks representability.
  // Treat that edge as backpressure on just this port. The payload,
  // branch recovery and the adapter all use their ordinary hold rules.
  logic prepare_addr, prepare_addr_2;
  wire fu_ready = i_fu_ready && !prepare_addr;
  wire fu_ready_2 = i_fu_ready_2 && !prepare_addr_2;

  function automatic logic needs_address(input logic [riscv_pkg::InstrOpWidth-1:0] op);
    needs_address = TRACK_INT_WRITEBACK_HINT && riscv_pkg::rvy_is_alu_op(op) &&
        (op != riscv_pkg::YMV);
  endfunction
`else
  assign prepare_next = '0;
  wire fu_ready = i_fu_ready;
  wire fu_ready_2 = i_fu_ready_2;
`endif

  logic stage2_valid;
  logic [ReorderBufferTagWidth-1:0] stage2_rob_tag;
  // Limit opcode fanout to the FU decode. The op and branch-op enums are
  // two-state, so these registers start at zero (IEEE 1800 6.8). Native Yosys
  // and Vivado ignore that implicit value; the initializers state it.
  (* max_fanout = 48 *) riscv_pkg::instr_op_e stage2_op = riscv_pkg::instr_op_e'(0);
  logic stage2_is_divide;  // DIVIDE_ISSUE_GATE: the entry's divide bit, loaded with stage2
  logic stage2_is_sc;
  logic [ValW-1:0] stage2_src1_value;
  logic [ValW-1:0] stage2_src2_value;
  logic [ValW-1:0] stage2_src3_value;
  logic [XLEN-1:0] stage2_imm;
  logic [11:0] stage2_jalr_imm;
  logic stage2_use_imm;
  logic stage2_writes_cdb_hint;
  logic [2:0] stage2_rm;
  logic stage2_predicted_taken;
  logic stage2_predicted_target_ok;
  logic stage2_is_compressed;
  logic stage2_is_fp_mem;
  logic stage2_mem_needs_lq;
  logic stage2_mem_needs_sq;
  riscv_pkg::mem_size_e stage2_mem_size;
  logic stage2_mem_signed;
  logic [11:0] stage2_csr_addr;
  logic [4:0] stage2_csr_imm;
  logic stage2_has_checkpoint;
  logic [CheckpointIdWidth-1:0] stage2_checkpoint_id;
  logic stage2_is_call;
  logic stage2_is_return;
  logic stage2_is_branch_class;
  logic stage2_is_jal;
  logic stage2_is_jalr;
  riscv_pkg::branch_taken_op_e stage2_branch_op = riscv_pkg::branch_taken_op_e'(0);

  // Masks select captured CDB values after stage2 when operands are not
  // captured fully resolved. Replicate mask bits for fanout.
  (* max_fanout = 8 *) logic [ValW-1:0] stage2_src1_bypass_mask;
  (* max_fanout = 8 *) logic [ValW-1:0] stage2_src1_bypass_mask_l1;
  (* max_fanout = 8 *) logic [ValW-1:0] stage2_src2_bypass_mask;
  (* max_fanout = 8 *) logic [ValW-1:0] stage2_src2_bypass_mask_l1;
  (* max_fanout = 8 *) logic [ValW-1:0] stage2_src3_bypass_mask;
  (* max_fanout = 8 *) logic [ValW-1:0] stage2_src3_bypass_mask_l1;
  logic [ValW-1:0] stage2_cdb_value;  // lane-0 CDB value captured at issue time
  logic [ValW-1:0] stage2_cdb_value_l1;  // lane-1 CDB value captured at issue time

  // FWD_WAKE: per-source forward masks, the first cycle after the issue edge
  // (i_fwd_value is the forwarded result then), and its copy for a held packet.
  (* max_fanout = 8 *) logic [ValW-1:0] stage2_src1_fwd_mask;
  (* max_fanout = 8 *) logic [ValW-1:0] stage2_src2_fwd_mask;
  (* max_fanout = 8 *) logic [ValW-1:0] stage2_src3_fwd_mask;
  (* max_fanout = 16 *) logic stage2_fwd_first_q;
  logic [riscv_pkg::FLEN-1:0] stage2_fwd_value_q;
  logic [ValW-1:0] stage2_fwd_value;  // zero-extended, as an FP result is on the CDB
`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (!i_rst_n) reset_seen_q <= 1'b1;

`ifndef FORMAL
  // Simulation-only reference for CAPTURE_PRIMARY_EFFECTIVE_OPERANDS. It
  // tracks stage2 lifetime and independently records the three-arm CDB bypass
  // result on every issue edge.
  logic primary_operand_oracle_valid_q;
  logic [ValW-1:0] primary_src1_value_oracle_q;
  logic [ValW-1:0] primary_src2_value_oracle_q;
`endif
`endif

  // Stage 2 control signals
  logic stage2_should_flush;  // Stage2 holds a packet covered by the flush
  logic stage2_accept;  // Stage2 content consumed by FU this cycle
  logic can_issue_to_stage2;  // Stage2 is empty or being consumed, so the RS may load it

  // ===========================================================================
  // Storage: control fields and dispatch payloads
  // ===========================================================================
  //
  // Control fields (FFs): rs_valid, rs_src*_ready/tag/value, rs_use_imm,
  //   rs_rob_tag. These need parallel CDB tag compare/write and flush scan.
  // Payload fields: op, imm, rm, and the branch/prediction/mem/csr fields.
  //   Written once at dispatch, read once at issue (one copy per issue port).
  //   Coherent INT port 1 and port 0's opcode use registers. Other payload
  //   fields use distributed RAM.

  // 1-bit packed vectors (for bulk operations)
  logic [DEPTH-1:0] rs_valid;
  logic [DEPTH-1:0] rs_src1_ready;
  logic [DEPTH-1:0] rs_src2_ready;
  logic [DEPTH-1:0] rs_src3_ready_q;
  logic [DEPTH-1:0] rs_src3_ready;
  logic [DEPTH-1:0] rs_use_imm;
  // Port-1 shift controls in FFs, read with the operand one-hot select.
  logic [DEPTH-1:0] rs_shift_uses_imm;
  logic [5:0] rs_shift_imm[DEPTH];
  /* verilator lint_off UNUSEDSIGNAL */
  logic [6:0] dispatch_shift_controls, dispatch_shift_controls_2;  // bit 0 only
  /* verilator lint_on UNUSEDSIGNAL */
  assign dispatch_shift_controls   = riscv_pkg::projected_shift_controls(i_dispatch.op);
  assign dispatch_shift_controls_2 = riscv_pkg::projected_shift_controls(i_dispatch_2.op);
  logic [DEPTH-1:0] rs_writes_cdb_hint;
  // A parallel branch-class bit lets port 1 exclude branches before reading
  // its payload.
  logic [DEPTH-1:0] rs_is_branch_class;
  // Integer divide pre-decode in FFs, for the DIVIDE_ISSUE_GATE ready scan.
  logic [DEPTH-1:0] rs_is_divide;

  // Multi-bit FF arrays (need parallel CDB snoop / flush compare)
  logic [ReorderBufferTagWidth-1:0] rs_rob_tag[DEPTH];

  logic [ReorderBufferTagWidth-1:0] rs_src1_tag[DEPTH];
  logic [ReorderBufferTagWidth-1:0] rs_src1_issue_tag[DEPTH];
  logic [ValW-1:0] rs_src1_value[DEPTH];

  logic [ReorderBufferTagWidth-1:0] rs_src2_tag[DEPTH];
  logic [ReorderBufferTagWidth-1:0] rs_src2_issue_tag[DEPTH];
  logic [ValW-1:0] rs_src2_value[DEPTH];

  logic [ReorderBufferTagWidth-1:0] rs_src3_tag[DEPTH];
  logic [ValW-1:0] rs_src3_value[DEPTH];

  // Without src3, tie it ready so synthesis can remove its storage and wakeup.
  assign rs_src3_ready = HAS_SRC3 ? rs_src3_ready_q : {DEPTH{1'b1}};

  // Pending flags reset; saved lane values do not. A pending source blocks
  // live CDB issue bypass until its deferred delivery completes.
  logic [DEPTH-1:0] src1_cdb_pend;
  logic [DEPTH-1:0] src1_cdb_pend_lane;
  logic [DEPTH-1:0] src2_cdb_pend;
  logic [DEPTH-1:0] src2_cdb_pend_lane;
  logic [DEPTH-1:0] src3_cdb_pend;
  logic [DEPTH-1:0] src3_cdb_pend_lane;
  logic [ValW-1:0] cdb0_value_q;
  logic [ValW-1:0] cdb1_value_q;

  // ===========================================================================
  // Internal Signals
  // ===========================================================================

  logic full;
  logic full_for_2;
  logic empty;
  logic [CountWidth-1:0] count;
  logic [CountWidth-1:0] count_next;
  // Limit dispatch-status fanout.
`ifdef FROST_XILINX_PRIMS
  (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
`endif
  (* max_fanout = 32 *) logic dispatch_full_q;
  (* max_fanout = 32 *) logic dispatch_full_for_2_q;

  // Select the first two free entries. Slot 2 uses the second when slot 1
  // also targets this RS, otherwise the first; capacity checks must agree.
  logic [$clog2(DEPTH)-1:0] free_idx;
  logic free_found;
  logic [$clog2(DEPTH)-1:0] free_idx_2;
  logic free_found_2;
  // Effective slot-2 alloc index: free_idx_2 when slot-1 also targets this
  // RS (i_intent_1; slot-1 takes free_idx), else free_idx.
  logic [$clog2(DEPTH)-1:0] alloc_idx_2;
  logic data_write_1_en;
  logic data_write_2_en;

  // Save each slot's allocation target for its next-cycle repair response.
  logic [DEPTH-1:0] repair_slot1_target_q;
  logic [DEPTH-1:0] repair_slot2_target_q;
  logic [DEPTH-1:0] indexed_src1_repair;
  logic [DEPTH-1:0] indexed_src2_repair;
  logic [DEPTH-1:0] indexed_src3_repair;

  // Each pending delivery belongs to an allocation token. Select its saved
  // CDB value once per slot and source, or use that slot's repair value when
  // no delivery is pending. Preserve write priority even if repair and CDB
  // data differ.
  function automatic logic [ValW-1:0] deferred_or_repair(
      input logic [DEPTH-1:0] target, input logic [DEPTH-1:0] pending,
      input logic [DEPTH-1:0] pending_lane, input logic [ValW-1:0] lane0_value,
      input logic [ValW-1:0] lane1_value, input logic [ValW-1:0] repair_value);
    deferred_or_repair = (|(target & pending)) ?
        ((|(target & pending & pending_lane)) ? lane1_value : lane0_value) : repair_value;
  endfunction

  logic [ValW-1:0] indexed_delivery_1;
  logic [ValW-1:0] indexed_delivery_2;
  logic [ValW-1:0] indexed_delivery_3;
  logic [ValW-1:0] indexed_delivery_4;
  logic [ValW-1:0] indexed_delivery_5;
  logic [ValW-1:0] indexed_delivery_6;

  assign indexed_delivery_1 = deferred_or_repair(
      repair_slot1_target_q,
      src1_cdb_pend,
      src1_cdb_pend_lane,
      cdb0_value_q,
      cdb1_value_q,
      i_repair_value_1
  );
  assign indexed_delivery_2 = deferred_or_repair(
      repair_slot1_target_q,
      src2_cdb_pend,
      src2_cdb_pend_lane,
      cdb0_value_q,
      cdb1_value_q,
      i_repair_value_2
  );
  assign indexed_delivery_3 = deferred_or_repair(
      repair_slot1_target_q,
      src3_cdb_pend,
      src3_cdb_pend_lane,
      cdb0_value_q,
      cdb1_value_q,
      i_repair_value_3
  );
  assign indexed_delivery_4 = deferred_or_repair(
      repair_slot2_target_q,
      src1_cdb_pend,
      src1_cdb_pend_lane,
      cdb0_value_q,
      cdb1_value_q,
      i_repair_value_4
  );
  assign indexed_delivery_5 = deferred_or_repair(
      repair_slot2_target_q,
      src2_cdb_pend,
      src2_cdb_pend_lane,
      cdb0_value_q,
      cdb1_value_q,
      i_repair_value_5
  );
  assign indexed_delivery_6 = deferred_or_repair(
      repair_slot2_target_q,
      src3_cdb_pend,
      src3_cdb_pend_lane,
      cdb0_value_q,
      cdb1_value_q,
      i_repair_value_6
  );

  assign indexed_src1_repair = ALLOC_INDEXED_REPAIR ?
      ((repair_slot1_target_q & {DEPTH{i_repair_valid_1}}) |
       (repair_slot2_target_q & {DEPTH{i_repair_valid_4}})) : '0;
  assign indexed_src2_repair = ALLOC_INDEXED_REPAIR ?
      ((repair_slot1_target_q & {DEPTH{i_repair_valid_2}}) |
       (repair_slot2_target_q & {DEPTH{i_repair_valid_5}})) : '0;
  assign indexed_src3_repair = (ALLOC_INDEXED_REPAIR && HAS_SRC3) ?
      ((repair_slot1_target_q & {DEPTH{i_repair_valid_3}}) |
       (repair_slot2_target_q & {DEPTH{i_repair_valid_6}})) : '0;

  // Dispatch condition
  (* max_fanout = 32 *) logic dispatch_fire;
  // Slot-2 dispatch fire condition. Slot-2 needs room for itself, considering
  // whether slot-1 is also consuming a slot this cycle.
  (* max_fanout = 32 *) logic dispatch_fire_2;

  // Issue selection
  logic [DEPTH-1:0] entry_ready;
  logic [DEPTH-1:0] entry_ready_unranked;
  // When ONEHOT_INDEX_ISSUE is set, mask out rows that have a lower-index
  // ready row so entry_ready and each pre-issue candidate are one-hot.
  (* keep = "true" *) logic [DEPTH-1:0] issue_index_mask[DEPTH];
  for (genvar row = 0; row < DEPTH; row++) begin : gen_issue_index_row
    for (genvar other = 0; other < DEPTH; other++) begin : gen_issue_index_other
      assign issue_index_mask[row][other] = ONEHOT_INDEX_ISSUE && (other < row);
    end
  end
  function automatic logic [DEPTH-1:0] select_lowest_ready(input logic [DEPTH-1:0] ready);
    for (int row = 0; row < DEPTH; row++)
      select_lowest_ready[row] = ready[row] && !(|(ready & issue_index_mask[row]));
  endfunction
  logic [$clog2(DEPTH)-1:0] issue_idx;
  logic any_ready;
  logic issue_fire;
  // Declare port-1 state for shared count and valid logic; tie off when disabled.
  logic [$clog2(DEPTH)-1:0] issue_idx_2;
  logic [DEPTH-1:0] issue_sel_2;
  logic any_ready_2;
  logic issue_fire_2;
  logic [DEPTH-1:0] coherent_issue2_clear_mask;
  logic stage2b_valid;
  // B2B_WAKEUP: the lane matches of port 1's winner's sources, {src2 lane 1,
  // src2 lane 0, src1 lane 1, src1 lane 0}, which are clear whenever port 1
  // issues with B2B_PORT1=0; and stage2b's accept and flush terms.
  logic [3:0] issue2_b2b_sel;
  logic stage2b_accept_any;
  logic b2b_lane_1_next_hint;
  logic primary_issue_use_imm, primary_issue_hint, primary_issue_divide;
  logic stage2b_flush_any;
  logic stage2b_head_query_match;
  logic [(2**$clog2(DEPTH))-1:0] issue_sel_2_ohread;

  // Age-branch scheduling controls (tied to zero when AGE_BRANCH_SCHED=0).
  localparam int unsigned AgeTriBits = (DEPTH > 1) ? ((DEPTH * (DEPTH - 1)) / 2) : 1;
  localparam int unsigned AgeNumGroups = (DEPTH + 3) / 4;
  localparam int unsigned AgeGroupIdxWidth = (AgeNumGroups > 1) ? $clog2(AgeNumGroups) : 1;
  localparam int unsigned AgeIdxWidth = (DEPTH > 1) ? $clog2(DEPTH) : 1;
  logic [1:0] issue_valid_case;
  logic [AgeTriBits-1:0] age_tri;
  logic [DEPTH-1:0] age_p0_oh_choice[4];
  logic [3:0] age_p0_valid_choice;
  logic [AgeNumGroups*2-1:0] age_p0_pick_choice[4];
  logic [AgeGroupIdxWidth-1:0] age_p0_gidx_choice[4];
  logic [3:0] age_p1_valid_choice;
  logic [AgeIdxWidth-1:0] age_p1_idx_choice[4];
  logic [DEPTH-1:0] age_p1_oh_choice[4];
  logic [DEPTH-1:0] age_p0_oh_live;
  logic age_p1_valid_live;
  logic [AgeIdxWidth-1:0] age_p1_idx_live;
  logic [DEPTH-1:0] age_p1_oh_live;

  // ===========================================================================
  // Payload storage: dispatch-only fields, read at issue
  // ===========================================================================
  // Each issue port reads a payload copy with common dispatch writes. rs_valid
  // qualifies all uses, making stale payloads harmless.

  localparam int unsigned PayloadWidth =
      riscv_pkg::InstrOpWidth + XLEN + 12 + 3 + 1 + 1 + 1 + 1 + 1 + 1 + 2 + 1 + 12 +
      5 + 1 + CheckpointIdWidth + 1 + 1 + 1 + 1 + 1 + 3;

  // Decode branch class at dispatch. Inline fully qualified enums because
  // Yosys cannot resolve them in package functions. These sets match
  // riscv_pkg::is_branch_or_jump_op, is_jal_op and is_jalr_op;
  // rs_branch_op_of supplies the branch direction operation.
  function automatic logic rs_is_branch_class_op(riscv_pkg::instr_op_e op);
    case (op)
      riscv_pkg::BEQ, riscv_pkg::BNE, riscv_pkg::BLT, riscv_pkg::BGE,
      riscv_pkg::BLTU, riscv_pkg::BGEU, riscv_pkg::JAL, riscv_pkg::JALR:
      rs_is_branch_class_op = 1'b1;
      default: rs_is_branch_class_op = 1'b0;
    endcase
  endfunction

  function automatic riscv_pkg::branch_taken_op_e rs_branch_op_of(riscv_pkg::instr_op_e op);
    case (op)
      riscv_pkg::BEQ:                  rs_branch_op_of = riscv_pkg::BREQ;
      riscv_pkg::BNE:                  rs_branch_op_of = riscv_pkg::BRNE;
      riscv_pkg::BLT:                  rs_branch_op_of = riscv_pkg::BRLT;
      riscv_pkg::BGE:                  rs_branch_op_of = riscv_pkg::BRGE;
      riscv_pkg::BLTU:                 rs_branch_op_of = riscv_pkg::BRLTU;
      riscv_pkg::BGEU:                 rs_branch_op_of = riscv_pkg::BRGEU;
      riscv_pkg::JAL, riscv_pkg::JALR: rs_branch_op_of = riscv_pkg::JUMP;
      default:                         rs_branch_op_of = riscv_pkg::NULL;
    endcase
  endfunction

  // Ops held back while the divider (or the vector-config unit, which shares
  // the gate) holds an operation or an untaken result.
  function automatic logic rs_is_divide_op(riscv_pkg::instr_op_e op);
    if (FP_ENGINE_GATE) begin
      // fp_engine/fp_div_unit operations: everything but the pipelined FP list
      // (FMA and fast scalar FP ops in fp_shim).
      case (op)
        riscv_pkg::FADD_S, riscv_pkg::FSUB_S, riscv_pkg::FMUL_S, riscv_pkg::FMADD_S,
        riscv_pkg::FMSUB_S, riscv_pkg::FNMADD_S, riscv_pkg::FNMSUB_S, riscv_pkg::FADD_D,
        riscv_pkg::FSUB_D, riscv_pkg::FMUL_D, riscv_pkg::FMADD_D, riscv_pkg::FMSUB_D,
        riscv_pkg::FNMADD_D, riscv_pkg::FNMSUB_D, riscv_pkg::FSGNJ_S, riscv_pkg::FSGNJN_S,
        riscv_pkg::FSGNJX_S, riscv_pkg::FSGNJ_D, riscv_pkg::FSGNJN_D, riscv_pkg::FSGNJX_D,
        riscv_pkg::FMIN_S, riscv_pkg::FMAX_S, riscv_pkg::FMIN_D, riscv_pkg::FMAX_D,
        riscv_pkg::FMINM_S, riscv_pkg::FMAXM_S, riscv_pkg::FMINM_D, riscv_pkg::FMAXM_D,
        riscv_pkg::FEQ_S, riscv_pkg::FLT_S, riscv_pkg::FLE_S, riscv_pkg::FEQ_D,
        riscv_pkg::FLT_D, riscv_pkg::FLE_D, riscv_pkg::FLTQ_S, riscv_pkg::FLEQ_S,
        riscv_pkg::FLTQ_D, riscv_pkg::FLEQ_D, riscv_pkg::FCLASS_S, riscv_pkg::FCLASS_D,
        riscv_pkg::FMV_X_W, riscv_pkg::FMV_X_D, riscv_pkg::FMV_X_H, riscv_pkg::VARITH_F,
        riscv_pkg::FMV_W_X, riscv_pkg::FMV_D_X, riscv_pkg::FMV_H_X, riscv_pkg::FLI_S,
        riscv_pkg::FLI_D, riscv_pkg::FLI_H:
        rs_is_divide_op = 1'b0;
        default: rs_is_divide_op = 1'b1;
      endcase
    end else begin
      case (op)
        riscv_pkg::DIV, riscv_pkg::DIVU, riscv_pkg::REM, riscv_pkg::REMU,
        riscv_pkg::DIVW, riscv_pkg::DIVUW, riscv_pkg::REMW, riscv_pkg::REMUW,
        riscv_pkg::VSETVLI, riscv_pkg::VSETIVLI, riscv_pkg::VSETVL:
        rs_is_divide_op = 1'b1;
        default: rs_is_divide_op = 1'b0;
      endcase
    end
  endfunction

  logic dispatch_is_divide, dispatch_is_divide_2;
  assign dispatch_is_divide   = DIVIDE_ISSUE_GATE && rs_is_divide_op(dispatch_op);
  assign dispatch_is_divide_2 = DIVIDE_ISSUE_GATE && rs_is_divide_op(dispatch_op_2);

  logic dispatch_is_branch_class, dispatch_is_branch_class_2;
  logic dispatch_is_jal, dispatch_is_jal_2;
  logic dispatch_is_jalr, dispatch_is_jalr_2;
  riscv_pkg::branch_taken_op_e dispatch_branch_op, dispatch_branch_op_2;
  assign dispatch_is_branch_class = rs_is_branch_class_op(dispatch_op);
  assign dispatch_is_jal = (dispatch_op == riscv_pkg::JAL);
  assign dispatch_is_jalr = (dispatch_op == riscv_pkg::JALR);
  assign dispatch_branch_op = rs_branch_op_of(dispatch_op);
  assign dispatch_is_branch_class_2 = rs_is_branch_class_op(dispatch_op_2);
  assign dispatch_is_jal_2 = (dispatch_op_2 == riscv_pkg::JAL);
  assign dispatch_is_jalr_2 = (dispatch_op_2 == riscv_pkg::JALR);
  assign dispatch_branch_op_2 = rs_branch_op_of(dispatch_op_2);

  logic [PayloadWidth-1:0] payload_wr_data;
  logic [PayloadWidth-1:0] payload_wr_data_2;
  logic [PayloadWidth-1:0] payload_rd_data;

  assign payload_wr_data = {
    dispatch_op,  // InstrOpWidth  op
    dispatch_imm,  // XLEN  imm
    dispatch_jalr_imm,  // 12  jalr_imm
    dispatch_rm,  //  3  rm
    dispatch_predicted_taken,  //  1  predicted_taken
    dispatch_predicted_target_ok,  //  1  predicted_target_ok
    dispatch_is_compressed,  //  1  is_compressed
    dispatch_is_fp_mem,  //  1  is_fp_mem
    dispatch_mem_needs_lq,  //  1  mem_needs_lq
    dispatch_mem_needs_sq,  //  1  mem_needs_sq
    2'(dispatch_mem_size),  //  2  mem_size
    dispatch_mem_signed,  //  1  mem_signed
    dispatch_csr_addr,  // 12  csr_addr
    dispatch_csr_imm,  //  5  csr_imm
    dispatch_has_checkpoint,  //  1  has_checkpoint
    dispatch_checkpoint_id,  //  CheckpointIdWidth  checkpoint_id
    dispatch_is_call,  //  1  is_call
    dispatch_is_return,  //  1  is_return
    dispatch_is_branch_class,  //  1  is_branch_class
    dispatch_is_jal,  //  1  is_jal
    dispatch_is_jalr,  //  1  is_jalr
    3'(dispatch_branch_op)  //  3  branch_op
  };

  assign payload_wr_data_2 = {
    dispatch_op_2,
    dispatch_imm_2,
    dispatch_jalr_imm_2,
    dispatch_rm_2,
    dispatch_predicted_taken_2,
    dispatch_predicted_target_ok_2,
    dispatch_is_compressed_2,
    dispatch_is_fp_mem_2,
    dispatch_mem_needs_lq_2,
    dispatch_mem_needs_sq_2,
    2'(dispatch_mem_size_2),
    dispatch_mem_signed_2,
    dispatch_csr_addr_2,
    dispatch_csr_imm_2,
    dispatch_has_checkpoint_2,
    dispatch_checkpoint_id_2,
    dispatch_is_call_2,
    dispatch_is_return_2,
    dispatch_is_branch_class_2,
    dispatch_is_jal_2,
    dispatch_is_jalr_2,
    3'(dispatch_branch_op_2)
  };

  // Both dispatch slots can write, including slot 2 alone in this RS.
  // INT selects a winner within each four-entry payload group, then selects
  // the winning group. The direct one-hot selection also clears validity.
  // With no ready entry, it selects entry zero and issue_fire stays low.
  localparam int unsigned PayloadDepth = 1 << $clog2(DEPTH);
  localparam int unsigned PayloadGroups = (DEPTH + 3) / 4;
  localparam int unsigned PayloadGroupIdxWidth = (PayloadGroups > 1) ? $clog2(PayloadGroups) : 1;
  logic [1:0] payload_group_pick[PayloadGroups];
  logic [PayloadGroupIdxWidth-1:0] payload_group_idx;
  (* keep = "true" *) logic [PayloadDepth-1:0] primary_issue_onehot;
`ifdef FROST_RVY
  localparam bit PredecodeAddress = TRACK_INT_WRITEBACK_HINT && DUAL_ISSUE &&
      CAPTURE_PRIMARY_EFFECTIVE_OPERANDS && PREPARE_ISSUE_CONTROLS;
  localparam bit PrefillPayload = PredecodeAddress && ISSUE_CDB_TAG_SHADOW &&
      BROADCAST_FREE_SOURCE_VALUES && SPECULATIVE_DATA_WRITES;
  localparam int unsigned ShiftImmLsb = PayloadWidth - riscv_pkg::InstrOpWidth - XLEN;
  logic [PayloadWidth-1:0] payload_row[DEPTH];
  logic [DEPTH-1:0] payload_first;
`endif
  if (CAPTURE_PRIMARY_EFFECTIVE_OPERANDS) begin : gen_primary_payload_grouped
    if (AGE_BRANCH_SCHED && PREPARE_ISSUE_CONTROLS) begin : gen_age_primary_mask
      (* keep = "true" *) logic [PayloadDepth-1:0] p0_mask_choice[4];
      for (genvar valids = 0; valids < 4; valids++) begin : gen_valids
        for (genvar entry = 0; entry < int'(PayloadDepth); entry++) begin : gen_bit
          if (entry == 0) begin : gen_zero
            assign p0_mask_choice[valids][entry] =
                age_p0_oh_choice[valids][0] || !age_p0_valid_choice[valids];
          end else if (entry < int'(DEPTH)) begin : gen_entry
            assign p0_mask_choice[valids][entry] = age_p0_oh_choice[valids][entry];
          end else begin : gen_padding
            assign p0_mask_choice[valids][entry] = 1'b0;
          end
        end
      end
      assign primary_issue_onehot = issue_valid_case[1] ?
          (issue_valid_case[0] ? p0_mask_choice[3] : p0_mask_choice[2]) :
          (issue_valid_case[0] ? p0_mask_choice[1] : p0_mask_choice[0]);
    end else begin : gen_select
      for (genvar entry = 0; entry < int'(PayloadDepth); entry++) begin : gen_entry_sel
        if (entry == 0) begin : gen_zero
          assign primary_issue_onehot[entry] = entry_ready[0] || !any_ready;
        end else if (entry < int'(DEPTH)) begin : gen_entry
          assign primary_issue_onehot[entry] = entry_ready[entry] && !(|entry_ready[entry-1:0]);
        end else begin : gen_padding
          assign primary_issue_onehot[entry] = 1'b0;
        end
      end
    end
`ifdef COHERENT_RS_CONTROL_LOCAL_PROOF
    always_comb begin
      p_coherent_primary_opcode_mask :
      assert (primary_issue_onehot == (PayloadDepth'(1) << issue_idx));
    end
`endif
    localparam int unsigned RamPayloadWidth = PayloadWidth - riscv_pkg::InstrOpWidth;
    logic [riscv_pkg::InstrOpWidth-1:0] opcode;
`ifdef FROST_RVY
    logic [5:0] shift_imm;
    if (PrefillPayload) begin : gen_prefill_opcode
      // Share the opcode and the immediate's shift field with the second
      // port's row bank. The primary shift amount reads the same rows.
      always_comb begin
        opcode = '0;
        shift_imm = '0;
        for (int row = 0; row < DEPTH; row++) begin
          opcode |= payload_row[row][PayloadWidth-1 -: riscv_pkg::InstrOpWidth] &
              {riscv_pkg::InstrOpWidth{primary_issue_onehot[row]}};
          shift_imm |= payload_row[row][ShiftImmLsb+:6] & {6{primary_issue_onehot[row]}};
        end
      end
    end else begin : gen_accepted
      assign shift_imm = '0;
`endif
      // The primary winner mask reads the opcode independently of the RAM address.
      coherent_rs_payload_store #(
          .ADDR_WIDTH($clog2(DEPTH)),
          .DATA_WIDTH(riscv_pkg::InstrOpWidth)
      ) opcode_store (
          .i_clk,
          .i_write_enable({dispatch_fire_2, dispatch_fire}),
          .i_write_address({alloc_idx_2, free_idx}),
          .i_write_data({dispatch_op_2, dispatch_op}),
          .i_read_onehot(primary_issue_onehot),
          .o_read_data(opcode)
      );
`ifdef FROST_RVY
    end
`endif
    (* keep = "true" *) logic [RamPayloadWidth-1:0] group_payload[PayloadGroups];
    for (genvar g = 0; g < int'(PayloadGroups); g++) begin : gen_payload_group
      mwp_dist_ram #(
          .ADDR_WIDTH(2),
          .DATA_WIDTH(RamPayloadWidth),
          .NUM_WRITE_PORTS(2)
      ) u_payload_ram (
          .i_clk,
          .i_write_enable({
            dispatch_fire_2 && ((int'(alloc_idx_2) >> 2) == g),
            dispatch_fire && ((int'(free_idx) >> 2) == g)
          }),
          .i_write_address({2'(alloc_idx_2), 2'(free_idx)}),
          .i_read_address(payload_group_pick[g]),
          .i_write_data({payload_wr_data_2[RamPayloadWidth-1:0],
                         payload_wr_data[RamPayloadWidth-1:0]}),
          .o_read_data(group_payload[g])
      );
    end
    always_comb begin
      payload_rd_data = {opcode, group_payload[payload_group_idx]};
`ifdef FROST_RVY
      if (PrefillPayload) payload_rd_data[ShiftImmLsb+:6] = shift_imm;
`endif
    end
`ifndef SYNTHESIS
`ifndef FORMAL
    logic [riscv_pkg::InstrOpWidth-1:0] reference_opcode;
    logic [5:0] reference_shift_imm;
    mwp_dist_ram #(
        .ADDR_WIDTH($clog2(DEPTH)),
        .DATA_WIDTH(riscv_pkg::InstrOpWidth + 6),
        .NUM_WRITE_PORTS(2)
    ) reference_opcode_store (
        .i_clk,
        .i_write_enable({dispatch_fire_2, dispatch_fire}),
        .i_write_address({alloc_idx_2, free_idx}),
        .i_read_address(issue_idx),
        .i_write_data({dispatch_op_2, dispatch_imm_2[5:0], dispatch_op, dispatch_imm[5:0]}),
        .o_read_data({reference_opcode, reference_shift_imm})
    );
    always @(posedge i_clk) begin
      if (reset_seen_q && i_rst_n && issue_fire) begin
        p_primary_opcode_exact : assert (opcode == reference_opcode);
        p_primary_shift_imm_exact :
        assert (payload_rd_data[PayloadWidth-riscv_pkg::InstrOpWidth-XLEN+:6] ==
                reference_shift_imm);
      end
    end
`endif
`endif
  end else begin : gen_primary_payload_binary
    assign primary_issue_onehot = '0;
    assign payload_group_idx = '0;
    for (genvar g = 0; g < int'(PayloadGroups); g++) assign payload_group_pick[g] = '0;
    mwp_dist_ram #(
        .ADDR_WIDTH     ($clog2(DEPTH)),
        .DATA_WIDTH     (PayloadWidth),
        .NUM_WRITE_PORTS(2)
    ) u_payload_ram (
        .i_clk,
        .i_write_enable ({dispatch_fire_2, dispatch_fire}),
        .i_write_address({alloc_idx_2, free_idx}),
        .i_read_address (issue_idx),
        .i_write_data   ({payload_wr_data_2, payload_wr_data}),
        .o_read_data    (payload_rd_data)
    );
  end

  // Unpack the combinational payload read for issue_idx.
  logic [riscv_pkg::InstrOpWidth-1:0] pl_op_bits;
  logic [                   XLEN-1:0] pl_imm;
  logic [                       11:0] pl_jalr_imm;
  logic [                        2:0] pl_rm;
  logic                               pl_predicted_taken;
  logic                               pl_predicted_target_ok;
  logic                               pl_is_compressed;
  logic                               pl_is_fp_mem;
  logic                               pl_mem_needs_lq;
  logic                               pl_mem_needs_sq;
  logic [                        1:0] pl_mem_size_bits;
  logic                               pl_mem_signed;
  logic [                       11:0] pl_csr_addr;
  logic [                        4:0] pl_csr_imm;
  logic                               pl_has_checkpoint;
  logic [      CheckpointIdWidth-1:0] pl_checkpoint_id;
  logic                               pl_is_call;
  logic                               pl_is_return;
  logic                               pl_is_branch_class;
  logic                               pl_is_jal;
  logic                               pl_is_jalr;
  logic [                        2:0] pl_branch_op_bits;

  assign {pl_op_bits, pl_imm, pl_jalr_imm, pl_rm, pl_predicted_taken,
          pl_predicted_target_ok, pl_is_compressed,
          pl_is_fp_mem, pl_mem_needs_lq, pl_mem_needs_sq,
          pl_mem_size_bits, pl_mem_signed,
          pl_csr_addr, pl_csr_imm,
          pl_has_checkpoint, pl_checkpoint_id, pl_is_call, pl_is_return,
          pl_is_branch_class, pl_is_jal, pl_is_jalr, pl_branch_op_bits} = payload_rd_data;

  // ===========================================================================
  // Combinational Logic
  // ===========================================================================

  // --- Count, full, empty ---
  // Register occupancy, recomputing it from surviving entries on a flush.
  // Otherwise subtract issues, then select among zero, one or two additions
  // for dispatch.
  logic [CountWidth-1:0] count_after_issue;
  logic [CountWidth-1:0] count_after_issue_p1;
  logic [CountWidth-1:0] count_after_issue_p2;
  assign count_after_issue = count - CountWidth'(issue_fire) - CountWidth'(issue_fire_2);
  assign count_after_issue_p1 = count_after_issue + CountWidth'(1);
  assign count_after_issue_p2 = count_after_issue + CountWidth'(2);

  always_comb begin
    count_next = count;
    if (i_flush_all) begin
      count_next = '0;
    end else if (i_flush_en) begin
      count_next = '0;
      for (int i = 0; i < DEPTH; i++) begin
        count_next = count_next +
            {{(CountWidth - 1) {1'b0}},
             (rs_valid[i] && !should_flush_entry(rs_rob_tag[i], i_flush_tag, i_rob_head_tag))};
      end
    end else begin
      unique case ({
        dispatch_fire, dispatch_fire_2
      })
        2'b11:   count_next = count_after_issue_p2;
        2'b10:   count_next = count_after_issue_p1;
        2'b01:   count_next = count_after_issue_p1;
        default: count_next = count_after_issue;
      endcase
    end
  end

  // Precompute exact full flags for each dispatch width.
  // Flush uses the count of surviving entries.
  logic dispatch_full_next;
  logic dispatch_full_for_2_next;
  logic coherent_full, coherent_full_for_2;
  logic [CountWidth-1:0] coherent_count_next;
  if (PREPARE_ISSUE_CONTROLS) begin : gen_coherent_capacity
    logic [CountWidth-1:0] flush_count;
    always_comb begin
      if (i_flush_all) begin
        flush_count = '0;
      end else begin
        flush_count = '0;
        for (int entry = 0; entry < DEPTH; entry++) begin
          flush_count += CountWidth'(rs_valid[entry] && !should_flush_entry(
                                     rs_rob_tag[entry], i_flush_tag, i_rob_head_tag));
        end
      end
    end
`ifdef COHERENT_RS_CONTROL_LOCAL_PROOF
    always_comb begin
      p_flush_count_exact : assert (!(i_flush_all || i_flush_en) || flush_count == count_next);
      p_coherent_count_exact : assert (coherent_count_next == count_next);
    end
`endif
    coherent_rs_capacity #(
        .DEPTH(DEPTH)
    ) capacity (
        .i_count(count),
        .i_issue({issue_fire_2, issue_fire}),
        .i_dispatch({dispatch_fire_2, dispatch_fire}),
        .i_flush(i_flush_all || i_flush_en),
        .i_flush_count(flush_count),
        .o_count_next(coherent_count_next),
        .o_full(coherent_full),
        .o_full_for_2(coherent_full_for_2)
    );
`ifndef SYNTHESIS
    always @(posedge i_clk) begin
      if (
`ifndef FORMAL
          reset_seen_q &&
`endif
          i_rst_n) begin
        p_capacity_full_exact : assert (coherent_full == (count_next == CountWidth'(DEPTH)));
        p_capacity_two_exact :
        assert (coherent_full_for_2 == (count_next >= CountWidth'(DEPTH - 1)));
      end
    end
`endif
  end
  always_comb begin
    if (i_flush_all || i_flush_en) begin
      dispatch_full_next       = count_next == CountWidth'(DEPTH);
      dispatch_full_for_2_next = count_next >= CountWidth'(DEPTH - 1);
    end else begin
      unique case ({
        dispatch_fire, dispatch_fire_2
      })
        2'b11: begin
          dispatch_full_next       = count_after_issue_p2 == CountWidth'(DEPTH);
          dispatch_full_for_2_next = count_after_issue_p2 >= CountWidth'(DEPTH - 1);
        end
        2'b10, 2'b01: begin
          dispatch_full_next       = count_after_issue_p1 == CountWidth'(DEPTH);
          dispatch_full_for_2_next = count_after_issue_p1 >= CountWidth'(DEPTH - 1);
        end
        default: begin
          dispatch_full_next       = count_after_issue == CountWidth'(DEPTH);
          dispatch_full_for_2_next = count_after_issue >= CountWidth'(DEPTH - 1);
        end
      endcase
    end
    if (PREPARE_ISSUE_CONTROLS) begin
      dispatch_full_next = coherent_full;
      dispatch_full_for_2_next = coherent_full_for_2;
    end
  end

  assign full = (count == CountWidth'(DEPTH));
  // full_for_2: there is room for at most 1 more entry, so a 2-wide bundle
  // cannot fit even if neither slot has been allocated yet.
  assign full_for_2 = full || (count == CountWidth'(DEPTH - 1));
  assign empty = (count == '0);

  // Free indices are encoded from the parallel first/second-free masks below.
  // Both retain the serial search's index-zero not-found result.

  // Intent selects the first or second free entry; see the i_intent_1
  // requirements above.
  assign alloc_idx_2 = i_intent_1 ? free_idx_2 : free_idx;

  // --- Dispatch fire conditions ---
  // Flush controls validity and count, so payload writes need no flush gate.
  // A coincident write goes to an invalid entry and cannot become visible.
  assign dispatch_fire = TRUST_DISPATCH_VALID ? dispatch_valid : (dispatch_valid && !full);
  // Slot 2 needs two free entries if slot 1 fires here, otherwise one.
  assign dispatch_fire_2 = TRUST_DISPATCH_VALID ?
                           dispatch_valid_2 :
                           (dispatch_valid_2 && (dispatch_fire ? !full_for_2 : !full));

`ifndef SYNTHESIS
  // Trusted valids must already include the appropriate capacity checks.
  // Check at the capture edge, since consumers are clocked and refused
  // valids may change between edges. Full flush is exempt: it clears valid
  // state and count regardless of a stale dispatch packet.
  always_ff @(posedge i_clk) begin
    if (reset_seen_q && TRUST_DISPATCH_VALID && i_rst_n && !i_flush_all
`ifndef FORMAL
        && !$isunknown({dispatch_valid, dispatch_valid_2, full, full_for_2})
`endif
        ) begin
      p_trusted_dispatch_fire_exact : assert (dispatch_fire == (dispatch_valid && !full));
      p_trusted_dispatch_fire_2_exact :
      assert (dispatch_fire_2 ==
              (dispatch_valid_2 && ((dispatch_valid && !full) ? !full_for_2 : !full)));
    end
    // Exported status must conservatively cover live occupancy for trusted
    // valids, including the cycle after both slots allocate.
    if (reset_seen_q && TRUST_DISPATCH_VALID && i_rst_n
`ifndef FORMAL
        && !$isunknown({full, full_for_2, dispatch_full_q, dispatch_full_for_2_q})
`endif
        ) begin
      p_trusted_status_conservative : assert (!full || dispatch_full_q);
      p_trusted_status_for_2_conservative : assert (!full_for_2 || dispatch_full_for_2_q);
    end
  end
`endif

  // Speculative writes may fill a free entry while dispatch is blocked; only
  // dispatch_fire or dispatch_fire_2 sets rs_valid. Slot 2 uses intent to
  // select capacity.
  assign data_write_1_en = SPECULATIVE_DATA_WRITES ? !full : dispatch_fire;
  assign data_write_2_en = SPECULATIVE_DATA_WRITES ?
                           (i_intent_1 ? !full_for_2 : !full) : dispatch_fire_2;

  // --- One-hot slot-2 allocation select ---
  // Select a free entry with exactly one lower free entry when slot 1 also
  // targets this RS, or none when slot 2 is alone. Nibble free counts and
  // prefix reductions compute these masks directly from rs_valid.
  //
  // Match the binary selectors' fallbacks: free_idx_2 is zero with fewer than
  // two free entries, so under i_intent_1 only a sole free entry at zero can
  // match. If nothing is free, !rs_valid excludes the index-zero fallback.
  // Encode payload, tag and control indices from the same masks. Preserve
  // nibble boundaries for timing.
  localparam int unsigned AllocNibbles = (DEPTH + 3) / 4;
  logic [4*AllocNibbles-1:0] alloc_valid_padded;
  (* keep = "true" *) logic [AllocNibbles-1:0] nib_all_valid;  // no free entry in this nibble
  (* keep = "true" *)
  logic [AllocNibbles-1:0] nib_one_free;  // exactly one free entry in this nibble
  (* keep = "true" *) logic [AllocNibbles-1:0] nib_pfx_all_valid;  // no free entry in lower nibbles
  (* keep = "true" *)
  logic [AllocNibbles-1:0] nib_pfx_one_free;  // exactly one free entry in lower nibbles
  logic [DEPTH-1:0] ent_first_free_in_nib;  // free, no free entry below it in its nibble
  logic [DEPTH-1:0] ent_second_free_in_nib;  // free, one free entry below it in its nibble
  (* keep = "true" *) logic [DEPTH-1:0] none_free_below;  // free_idx == i (given entry i is free)
  (* keep = "true" *) logic [DEPTH-1:0] one_free_below;  // free_idx_2 == i (given entry i is free)
  logic [DEPTH-1:0] alloc_sel_2;

  // Loop masks become constants on unrolling, permitting flat reductions.
  function automatic logic [3:0] nib_below_mask(input int unsigned r);
    nib_below_mask = 4'((32'd1 << r) - 32'd1);
  endfunction
  function automatic logic [AllocNibbles-1:0] nib_lower_mask(input int unsigned n);
    nib_lower_mask = AllocNibbles'((32'd1 << n) - 32'd1);
  endfunction

  always_comb begin
    // Entries past DEPTH read as valid (never free).
    alloc_valid_padded = '1;
    alloc_valid_padded[DEPTH-1:0] = rs_valid;
    for (int n = 0; n < AllocNibbles; n++) begin
      nib_all_valid[n] = &alloc_valid_padded[4*n+:4];
      nib_one_free[n]  = 1'b0;
      for (int m = 0; m < 4; m++) begin
        nib_one_free[n] |= !alloc_valid_padded[4*n+m] &
            (&(alloc_valid_padded[4*n+:4] | 4'(32'd1 << m)));
      end
    end
    for (int n = 0; n < AllocNibbles; n++) begin
      nib_pfx_all_valid[n] = &(nib_all_valid | ~nib_lower_mask(n));
      nib_pfx_one_free[n]  = 1'b0;
      for (int m = 0; m < n; m++) begin
        nib_pfx_one_free[n] |= nib_one_free[m] &
            (&(nib_all_valid | ~nib_lower_mask(n) | AllocNibbles'(32'd1 << m)));
      end
    end
    for (int i = 0; i < DEPTH; i++) begin
      ent_first_free_in_nib[i] = !rs_valid[i] &
          (&(alloc_valid_padded[(i/4)*4+:4] | ~nib_below_mask(i % 4)));
      ent_second_free_in_nib[i] = 1'b0;
      for (int m = 0; m < i % 4; m++) begin
        ent_second_free_in_nib[i] |= !rs_valid[i] & !alloc_valid_padded[(i/4)*4+m] &
            (&(alloc_valid_padded[(i/4)*4+:4] | ~nib_below_mask(i % 4) | 4'(32'd1 << m)));
      end
      none_free_below[i] = ent_first_free_in_nib[i] & nib_pfx_all_valid[i/4];
      one_free_below[i] = (ent_second_free_in_nib[i] & nib_pfx_all_valid[i/4]) |
          (ent_first_free_in_nib[i] & nib_pfx_one_free[i/4]);
    end
    // free_idx_2 not-found fallback: index 0 when at most one entry is free.
    one_free_below[0] = !rs_valid[0] & (&rs_valid[DEPTH-1:1]);
    for (int i = 0; i < DEPTH; i++) begin
      alloc_sel_2[i] = data_write_2_en & (i_intent_1 ? one_free_below[i] : none_free_below[i]);
    end
  end

`ifdef FROST_RVY
  // Only the first free row can take slot 1. Slot 2 either takes that
  // row alone or follows slot 1 into the second free row. Any other
  // prefill stays invisible and gets replaced on the allocation edge.
  // Keep dispatch acceptance off the wide register enables and data.
  if (PrefillPayload) begin : gen_payload_rows
    assign payload_first = {DEPTH{i_intent_1}} & none_free_below;
    for (genvar row = 0; row < DEPTH; row++) begin : gen_row
      logic [PayloadWidth-1:0] packet = '0;
      assign payload_row[row] = packet;
      always_ff @(posedge i_clk) begin
        if (!rs_valid[row])
          packet <= payload_first[row] ? payload_wr_data : payload_wr_data_2;
      end
    end
`ifndef SYNTHESIS
    always @(posedge i_clk) begin
      if (reset_seen_q && i_rst_n && !i_flush_all && !i_flush_en) begin
        if (dispatch_fire) begin
          p_payload_first : assert (!rs_valid[free_idx] && payload_first[free_idx]);
        end
        if (dispatch_fire_2) begin
          p_payload_second : assert (!rs_valid[alloc_idx_2] && !payload_first[alloc_idx_2]);
        end
      end
    end
`endif
  end else begin : gen_no_payload_rows
    assign payload_first = '0;
    for (genvar row = 0; row < DEPTH; row++) assign payload_row[row] = '0;
  end
`endif

  logic [DEPTH-1:0] coherent_alloc1_target, coherent_alloc2_target;
  // MEM_RS and MUL_RS use the same one-hot allocation as INT_RS. They
  // qualify speculative tag writes with capacity independently of issue.
  // A committed allocation still requires dispatch_fire.
  localparam bit LocalMulWrites = PREPARE_ISSUE_CONTROLS && DIVIDE_ISSUE_GATE &&
      SPECULATIVE_DATA_WRITES && ALLOC_INDEXED_REPAIR && !BROADCAST_FREE_SOURCE_VALUES &&
      !HAS_SRC3 && !FWD_WAKE;
  localparam bit LocalTagWrites = LocalMulWrites || (ONEHOT_INDEX_ISSUE &&
      SPECULATIVE_DATA_WRITES && ALLOC_INDEXED_REPAIR && !HAS_SRC3);
  localparam bit OnehotAllocation = PREPARE_ISSUE_CONTROLS || LocalTagWrites;
  logic [DEPTH-1:0] tag_write_1, tag_write_2, tag_write_pair;
  if (!LocalTagWrites) begin : gen_no_tag_writes
    assign tag_write_1 = '0;
    assign tag_write_2 = '0;
    assign tag_write_pair = '0;
  end
  if (OnehotAllocation) begin : gen_coherent_allocation_targets
    (* keep = "true" *) logic [DEPTH-1:0] first_target, second_target;
    // Entry 0 is the first target when it is free or no entry is free, and the
    // second target when at most one entry is free. Reductions of the valid
    // bits and nibble counts form both directly, so entry 0's next valid state
    // does not wait on the other entries' search results.
    logic at_most_one_free;
    always_comb begin
      at_most_one_free = &nib_all_valid;
      for (int n = 0; n < AllocNibbles; n++)
        at_most_one_free |= nib_one_free[n] & (&(nib_all_valid | AllocNibbles'(32'd1 << n)));
    end
    assign first_target[DEPTH-1:1] = none_free_below[DEPTH-1:1];
    assign first_target[0] = !rs_valid[0] || (&rs_valid[DEPTH-1:1]);
    assign second_target[DEPTH-1:1] = one_free_below[DEPTH-1:1];
    assign second_target[0] = at_most_one_free;
    assign coherent_alloc1_target = first_target;
    assign coherent_alloc2_target = i_intent_1 ? second_target : first_target;
    if (LocalTagWrites) begin : gen_tag_writes
      for (genvar row = 0; row < DEPTH; row++) begin : gen_row
`ifdef FROST_XILINX_PRIMS
        (* keep = "true" *)
`endif
        wire alone, paired;
        assign alone = !full && first_target[row];
        assign paired = !full_for_2 && second_target[row];
        assign tag_write_1[row] = alone;
        assign tag_write_2[row] = i_intent_1 ? paired : alone;
        assign tag_write_pair[row] = paired;
      end
    end
`ifdef COHERENT_RS_CONTROL_LOCAL_PROOF
    always_comb begin
      p_alloc1_target_exact : assert (coherent_alloc1_target == index_to_onehot(free_idx));
      p_alloc2_target_exact : assert (coherent_alloc2_target == index_to_onehot(alloc_idx_2));
    end
`endif
`ifndef SYNTHESIS
`ifdef FORMAL
    always @(posedge i_clk) begin
`else
    always @(posedge i_clk) if (reset_seen_q) begin
`endif
      p_alloc1_target_exact : assert (coherent_alloc1_target == index_to_onehot(free_idx));
      p_alloc2_target_exact : assert (coherent_alloc2_target == index_to_onehot(alloc_idx_2));
    end
`endif
  end else begin : gen_line_allocation_targets
    assign coherent_alloc1_target = '0;
    assign coherent_alloc2_target = '0;
  end

  always_comb begin
    free_idx   = '0;
    free_idx_2 = '0;
    for (int i = 0; i < DEPTH; i++) begin
      free_idx |= $clog2(DEPTH)'(i) & {$clog2(DEPTH) {none_free_below[i]}};
      free_idx_2 |= $clog2(DEPTH)'(i) & {$clog2(DEPTH) {one_free_below[i]}};
    end
    free_found   = |none_free_below;
    // Index zero in one_free_below is only the not-found fallback.
    free_found_2 = |one_free_below[DEPTH-1:1];
  end

  // Strict lower-triangular age matrix for AGE_BRANCH_SCHED: age_tri[i*(i-1)/2 + j] == 1
  // iff entry j is strictly older than entry i (0 <= j < i < DEPTH). Generated strictly
  // inside if (AGE_BRANCH_SCHED) so disabled stations keep zero age registers.
  if (AGE_BRANCH_SCHED) begin : gen_age_tri
    wire [DEPTH-1:0] age_d1_oh = {DEPTH{dispatch_fire && !i_flush_all && !i_flush_en}} &
        (PREPARE_ISSUE_CONTROLS ? coherent_alloc1_target : index_to_onehot(free_idx));
    wire [DEPTH-1:0] age_d2_oh = {DEPTH{dispatch_fire_2 && !i_flush_all && !i_flush_en}} &
        (PREPARE_ISSUE_CONTROLS ? coherent_alloc2_target : index_to_onehot(alloc_idx_2));
    always_ff @(posedge i_clk) begin
      if (!i_rst_n) begin
        age_tri <= '0;
      end else begin
        // Slot 2 has priority over slot 1 (strictly younger on 2-wide alloc).
        // Dead rows are masked by rs_valid in readiness, so no flush clears are needed.
        for (int i = 1; i < int'(DEPTH); i++) begin
          for (int j = 0; j < i; j++) begin
            if (age_d2_oh[i]) age_tri[(i*(i-1))/2+j] <= 1'b1;
            else if (age_d2_oh[j]) age_tri[(i*(i-1))/2+j] <= 1'b0;
            else if (age_d1_oh[i]) age_tri[(i*(i-1))/2+j] <= 1'b1;
            else if (age_d1_oh[j]) age_tri[(i*(i-1))/2+j] <= 1'b0;
          end
        end
      end
    end

`ifndef SYNTHESIS
    // The ROB's circular order is independent of the station's allocation policy.
    function automatic logic age_matches_rob(input int i, input int j);
      logic [ReorderBufferTagWidth-1:0] di, dj;
      di = rs_rob_tag[i] - i_rob_head_tag;
      dj = rs_rob_tag[j] - i_rob_head_tag;
      age_matches_rob = di != dj && age_tri[(i*(i-1))/2+j] == (dj < di);
    endfunction

`ifndef FORMAL
    always @(posedge i_clk) begin
      if (reset_seen_q && i_rst_n) begin
        for (int i = 1; i < int'(DEPTH); i++) begin
          for (int j = 0; j < i; j++) begin
            if (rs_valid[i] && rs_valid[j]) begin
              p_age_rob_order : assert (age_matches_rob(i, j))
              else $error("RS: age of rows %0d and %0d disagrees with ROB order", i, j);
            end
          end
        end
      end
    end
`elsif RS_AGE_ROB_PROOF
    // Arbitrary fixed pair. No other pair needs to be in order for the
    // chosen one to preserve order as rows enter or leave the station.
    (* anyconst *) logic [AgeIdxWidth-1:0] hi, lo;
    always_comb assume (hi > lo);
    wire [ReorderBufferTagWidth-1:0] hi_distance = rs_rob_tag[hi] - i_rob_head_tag;
    wire [ReorderBufferTagWidth-1:0] lo_distance = rs_rob_tag[lo] - i_rob_head_tag;
    always @(posedge i_clk) begin
      if (reset_seen_q && i_rst_n && rs_valid[hi] && rs_valid[lo]) begin
        p_age_rob_order : assert (age_matches_rob(int'(hi), int'(lo)));
      end
    end

    // Standalone ROB contract. Dispatch appends in slot order and the head
    // cannot retire past a waiting instruction. Tags can wrap or have gaps.
    wire push1 = dispatch_fire && !i_flush_all && !i_flush_en;
    wire push2 = dispatch_fire_2 && !i_flush_all && !i_flush_en;
    wire [ReorderBufferTagWidth-1:0] d1 = dispatch_rob_tag - i_rob_head_tag;
    wire [ReorderBufferTagWidth-1:0] d2 = dispatch_rob_tag_2 - i_rob_head_tag;
    always @(posedge i_clk) begin
      // The head advances by at most the two commit slots.
      if (reset_seen_q && $past(i_rst_n))
        assume (i_rob_head_tag - $past(i_rob_head_tag) <= ReorderBufferTagWidth'(2));
      if (i_rst_n && !i_flush_all && i_flush_en) assume (!dispatch_valid && !dispatch_valid_2);
      if (push2) assume (i_intent_1 == dispatch_valid);
      // Dispatch cannot send more instructions than there are free rows.
      if (i_rst_n && (push1 || push2)) assume (!(&rs_valid));
      if (i_rst_n && push1 && push2) assume (!$onehot(~rs_valid));
      if (i_rst_n && push1 && push2) assume (d1 < d2);
      if (i_rst_n && rs_valid[hi]) begin
        if (push1) assume (hi_distance < d1);
        if (push2) assume (hi_distance < d2);
      end
      if (i_rst_n && rs_valid[lo]) begin
        if (push1) assume (lo_distance < d1);
        if (push2) assume (lo_distance < d2);
      end
      if (reset_seen_q && $past(i_rst_n && !i_flush_all && rs_valid[hi]))
        assume (i_rob_head_tag - $past(i_rob_head_tag) <= $past(hi_distance));
      if (reset_seen_q && $past(i_rst_n && !i_flush_all && rs_valid[lo]))
        assume (i_rob_head_tag - $past(i_rob_head_tag) <= $past(lo_distance));
      if (reset_seen_q && $past(i_rst_n && push1))
        assume (i_rob_head_tag - $past(i_rob_head_tag) <= $past(d1));
      if (reset_seen_q && $past(i_rst_n && push2))
        assume (i_rob_head_tag - $past(i_rob_head_tag) <= $past(d2));
      c_age_rob_wrap :
      cover (reset_seen_q && i_rst_n && hi == 1 && lo == 0 &&
             rs_valid[0] && rs_valid[1] && age_tri[0] &&
             $past(i_rst_n && push1 && push2 && dispatch_rob_tag > dispatch_rob_tag_2) &&
             rs_rob_tag[0] == $past(dispatch_rob_tag) &&
             rs_rob_tag[1] == $past(dispatch_rob_tag_2));
    end
`endif
`endif
  end else begin : gen_no_age_tri
    assign age_tri = '0;
  end

`ifdef RS_ALLOC_LOCAL_PROOF
  logic [$clog2(DEPTH)-1:0] free_idx_ref, free_idx_2_ref;
  logic free_found_ref, free_found_2_ref;
  always_comb begin
    free_idx_ref = '0;
    free_idx_2_ref = '0;
    free_found_ref = 1'b0;
    free_found_2_ref = 1'b0;
    for (int i = 0; i < DEPTH; i++) begin
      if (!rs_valid[i]) begin
        if (!free_found_ref) begin
          free_idx_ref   = $clog2(DEPTH)'(i);
          free_found_ref = 1'b1;
        end else if (!free_found_2_ref) begin
          free_idx_2_ref   = $clog2(DEPTH)'(i);
          free_found_2_ref = 1'b1;
        end
      end
    end
    p_alloc_first_index : assert (free_idx == free_idx_ref);
    p_alloc_second_index : assert (free_idx_2 == free_idx_2_ref);
    p_alloc_first_found : assert (free_found == free_found_ref);
    p_alloc_second_found : assert (free_found_2 == free_found_2_ref);
  end
`endif

  // --- CDB bypass wakeup per entry ---
  // A matching broadcast makes an unready source eligible this cycle.
  logic [DEPTH-1:0] src1_cdb_bypass;
  logic [DEPTH-1:0] src2_cdb_bypass;
  logic [DEPTH-1:0] src3_cdb_bypass;
  // Distinct CDB tags make the lane bypass masks mutually exclusive per source.
  logic [DEPTH-1:0] src1_cdb_bypass_l1;
  logic [DEPTH-1:0] src2_cdb_bypass_l1;
  logic [DEPTH-1:0] src3_cdb_bypass_l1;
  logic issue_cdb_valid;
  logic [ReorderBufferTagWidth-1:0] issue_cdb_tag;
  logic issue_cdb_2_valid;
  logic [ReorderBufferTagWidth-1:0] issue_cdb_2_tag;
  assign issue_cdb_valid = ISSUE_CDB_META_ANCHORS ? i_issue_cdb_valid : i_cdb.valid;
  assign issue_cdb_tag = ISSUE_CDB_META_ANCHORS ? i_issue_cdb_tag : i_cdb.tag;
  assign issue_cdb_2_valid = ISSUE_CDB_META_ANCHORS ? i_issue_cdb_2_valid : i_cdb_2.valid;
  assign issue_cdb_2_tag = ISSUE_CDB_META_ANCHORS ? i_issue_cdb_2_tag : i_cdb_2.tag;
  // Each entry's issue tags: its bank's register copy, or the single tag.
  logic [ReorderBufferTagWidth-1:0] entry_cdb_tag[DEPTH];
  logic [ReorderBufferTagWidth-1:0] entry_cdb_2_tag[DEPTH];
  for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_entry_cdb_tag
    if (ISSUE_CDB_META_ANCHORS && ISSUE_CDB_TAG_BANKS > 1) begin : gen_bank
      localparam int unsigned Bank = entry * ISSUE_CDB_TAG_BANKS / DEPTH;
      assign entry_cdb_tag[entry] = i_issue_cdb_tag_bank[Bank];
      assign entry_cdb_2_tag[entry] = i_issue_cdb_2_tag_bank[Bank];
    end else begin : gen_single
      assign entry_cdb_tag[entry] = issue_cdb_tag;
      assign entry_cdb_2_tag[entry] = issue_cdb_2_tag;
    end
  end
`ifndef SYNTHESIS
`ifndef FORMAL
  // The copies hold the same value as the single tags once clocked.
  always @(posedge i_clk)
    if (reset_seen_q && i_rst_n && ISSUE_CDB_META_ANCHORS && ISSUE_CDB_TAG_BANKS > 1)
      for (int bank = 0; bank < int'(ISSUE_CDB_TAG_BANKS); bank++) begin
        p_issue_cdb_tag_bank_equal : assert (i_issue_cdb_tag_bank[bank] == i_issue_cdb_tag);
        p_issue_cdb_2_tag_bank_equal : assert (i_issue_cdb_2_tag_bank[bank] == i_issue_cdb_2_tag);
      end
`endif
`endif
  // Split tag compares into parallel lower and upper halves when
  // PREPARE_ISSUE_CONTROLS is set, keeping the per-entry match bits so
  // readiness choices and bypass selectors share shallow logic cones.
  localparam int unsigned IssueTagLoBits =
      (ReorderBufferTagWidth > 3) ? 3 : ReorderBufferTagWidth;
  (* keep = "true" *) logic [DEPTH-1:0] src1_cdb0_match, src1_cdb1_match, src1_cdb_both;
  (* keep = "true" *) logic [DEPTH-1:0] src2_cdb0_match, src2_cdb1_match, src2_cdb_both;
  if (PREPARE_ISSUE_CONTROLS) begin : gen_issue_cdb_match
    for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_entry
      wire [ReorderBufferTagWidth-1:0] src1_tag =
          ISSUE_CDB_TAG_SHADOW ? rs_src1_issue_tag[entry] : rs_src1_tag[entry];
      wire [ReorderBufferTagWidth-1:0] src2_tag =
          ISSUE_CDB_TAG_SHADOW ? rs_src2_issue_tag[entry] : rs_src2_tag[entry];
      (* keep = "true" *) logic s1_c0_lo, s1_c0_hi, s1_c1_lo, s1_c1_hi;
      (* keep = "true" *) logic s2_c0_lo, s2_c0_hi, s2_c1_lo, s2_c1_hi;
      assign s1_c0_lo = (src1_tag[IssueTagLoBits-1:0] ==
                         entry_cdb_tag[entry][IssueTagLoBits-1:0]);
      assign s2_c0_lo = (src2_tag[IssueTagLoBits-1:0] ==
                         entry_cdb_tag[entry][IssueTagLoBits-1:0]);
      if (ReorderBufferTagWidth > IssueTagLoBits) begin : gen_hi
        assign s1_c0_hi = !rs_src1_ready[entry] && !src1_cdb_pend[entry] &&
            (src1_tag[ReorderBufferTagWidth-1:IssueTagLoBits] ==
             entry_cdb_tag[entry][ReorderBufferTagWidth-1:IssueTagLoBits]);
        assign s2_c0_hi = !rs_src2_ready[entry] && !src2_cdb_pend[entry] &&
            (src2_tag[ReorderBufferTagWidth-1:IssueTagLoBits] ==
             entry_cdb_tag[entry][ReorderBufferTagWidth-1:IssueTagLoBits]);
      end else begin : gen_no_hi
        assign s1_c0_hi = !rs_src1_ready[entry] && !src1_cdb_pend[entry];
        assign s2_c0_hi = !rs_src2_ready[entry] && !src2_cdb_pend[entry];
      end
      if (LANE1_ISSUE_BYPASS) begin : gen_l1
        assign s1_c1_lo = (src1_tag[IssueTagLoBits-1:0] ==
                           entry_cdb_2_tag[entry][IssueTagLoBits-1:0]);
        assign s2_c1_lo = (src2_tag[IssueTagLoBits-1:0] ==
                           entry_cdb_2_tag[entry][IssueTagLoBits-1:0]);
        if (ReorderBufferTagWidth > IssueTagLoBits) begin : gen_hi
          assign s1_c1_hi = !rs_src1_ready[entry] && !src1_cdb_pend[entry] &&
              (src1_tag[ReorderBufferTagWidth-1:IssueTagLoBits] ==
               entry_cdb_2_tag[entry][ReorderBufferTagWidth-1:IssueTagLoBits]);
          assign s2_c1_hi = !rs_src2_ready[entry] && !src2_cdb_pend[entry] &&
              (src2_tag[ReorderBufferTagWidth-1:IssueTagLoBits] ==
               entry_cdb_2_tag[entry][ReorderBufferTagWidth-1:IssueTagLoBits]);
        end else begin : gen_no_hi
          assign s1_c1_hi = !rs_src1_ready[entry] && !src1_cdb_pend[entry];
          assign s2_c1_hi = !rs_src2_ready[entry] && !src2_cdb_pend[entry];
        end
      end else begin : gen_no_l1
        assign s1_c1_lo = 1'b0;
        assign s1_c1_hi = 1'b0;
        assign s2_c1_lo = 1'b0;
        assign s2_c1_hi = 1'b0;
      end
      assign src1_cdb0_match[entry] = s1_c0_lo && s1_c0_hi;
      assign src1_cdb1_match[entry] = s1_c1_lo && s1_c1_hi;
      assign src1_cdb_both[entry]   = (s1_c0_lo && s1_c0_hi) || (s1_c1_lo && s1_c1_hi);
      assign src2_cdb0_match[entry] = s2_c0_lo && s2_c0_hi;
      assign src2_cdb1_match[entry] = s2_c1_lo && s2_c1_hi;
      assign src2_cdb_both[entry]   = (s2_c0_lo && s2_c0_hi) || (s2_c1_lo && s2_c1_hi);
    end
  end else begin : gen_no_issue_cdb_match
    assign src1_cdb0_match = '0;
    assign src1_cdb1_match = '0;
    assign src1_cdb_both   = '0;
    assign src2_cdb0_match = '0;
    assign src2_cdb1_match = '0;
    assign src2_cdb_both   = '0;
  end

  // 3-bit selector encodes 0=none, 1..6=repair channel index.
  logic [2:0] src1_repair_sel[DEPTH];
  logic [2:0] src2_repair_sel[DEPTH];
  logic [2:0] src3_repair_sel[DEPTH];

  // A pending dispatch delivery keeps its source unready. Block live CDB
  // bypass so reuse of that tag cannot substitute a different producer's
  // value. Current pipeline latency prevents reuse within this one-cycle
  // window, but the pending bit enforces the rule directly.
  always_comb begin
    for (int i = 0; i < DEPTH; i++) begin
      if (PREPARE_ISSUE_CONTROLS) begin
        src1_cdb_bypass[i]    = issue_cdb_valid && src1_cdb0_match[i];
        src2_cdb_bypass[i]    = issue_cdb_valid && src2_cdb0_match[i];
        src1_cdb_bypass_l1[i] = LANE1_ISSUE_BYPASS && issue_cdb_2_valid && src1_cdb1_match[i];
        src2_cdb_bypass_l1[i] = LANE1_ISSUE_BYPASS && issue_cdb_2_valid && src2_cdb1_match[i];
      end else begin
        src1_cdb_bypass[i] = issue_cdb_valid && !rs_src1_ready[i] && !src1_cdb_pend[i] &&
            (ISSUE_CDB_TAG_SHADOW ? rs_src1_issue_tag[i] : rs_src1_tag[i]) == entry_cdb_tag[i];
        src2_cdb_bypass[i] = issue_cdb_valid && !rs_src2_ready[i] && !src2_cdb_pend[i] &&
            (ISSUE_CDB_TAG_SHADOW ? rs_src2_issue_tag[i] : rs_src2_tag[i]) == entry_cdb_tag[i];
        src1_cdb_bypass_l1[i] = LANE1_ISSUE_BYPASS && issue_cdb_2_valid && !rs_src1_ready[i] &&
            !src1_cdb_pend[i] &&
            (ISSUE_CDB_TAG_SHADOW ? rs_src1_issue_tag[i] : rs_src1_tag[i]) == entry_cdb_2_tag[i];
        src2_cdb_bypass_l1[i] = LANE1_ISSUE_BYPASS && issue_cdb_2_valid && !rs_src2_ready[i] &&
            !src2_cdb_pend[i] &&
            (ISSUE_CDB_TAG_SHADOW ? rs_src2_issue_tag[i] : rs_src2_tag[i]) == entry_cdb_2_tag[i];
      end
      src1_repair_sel[i] = 3'd0;
      src2_repair_sel[i] = 3'd0;
      if (ISSUE_REPAIR_BYPASS && !ALLOC_INDEXED_REPAIR && !rs_src1_ready[i]) begin
        if (i_repair_valid_1 && rs_src1_tag[i] == i_repair_tag_1) begin
          src1_repair_sel[i] = 3'd1;
        end else if (i_repair_valid_2 && rs_src1_tag[i] == i_repair_tag_2) begin
          src1_repair_sel[i] = 3'd2;
        end else if (i_repair_valid_3 && rs_src1_tag[i] == i_repair_tag_3) begin
          src1_repair_sel[i] = 3'd3;
        end else if (i_repair_valid_4 && rs_src1_tag[i] == i_repair_tag_4) begin
          src1_repair_sel[i] = 3'd4;
        end else if (i_repair_valid_5 && rs_src1_tag[i] == i_repair_tag_5) begin
          src1_repair_sel[i] = 3'd5;
        end else if (i_repair_valid_6 && rs_src1_tag[i] == i_repair_tag_6) begin
          src1_repair_sel[i] = 3'd6;
        end
      end
      if (ISSUE_REPAIR_BYPASS && !ALLOC_INDEXED_REPAIR && !rs_src2_ready[i]) begin
        if (i_repair_valid_1 && rs_src2_tag[i] == i_repair_tag_1) begin
          src2_repair_sel[i] = 3'd1;
        end else if (i_repair_valid_2 && rs_src2_tag[i] == i_repair_tag_2) begin
          src2_repair_sel[i] = 3'd2;
        end else if (i_repair_valid_3 && rs_src2_tag[i] == i_repair_tag_3) begin
          src2_repair_sel[i] = 3'd3;
        end else if (i_repair_valid_4 && rs_src2_tag[i] == i_repair_tag_4) begin
          src2_repair_sel[i] = 3'd4;
        end else if (i_repair_valid_5 && rs_src2_tag[i] == i_repair_tag_5) begin
          src2_repair_sel[i] = 3'd5;
        end else if (i_repair_valid_6 && rs_src2_tag[i] == i_repair_tag_6) begin
          src2_repair_sel[i] = 3'd6;
        end
      end
      if (HAS_SRC3) begin
        src3_cdb_bypass[i] = issue_cdb_valid && !rs_src3_ready[i] && !src3_cdb_pend[i] &&
            rs_src3_tag[i] == entry_cdb_tag[i];
        src3_cdb_bypass_l1[i] = LANE1_ISSUE_BYPASS && issue_cdb_2_valid &&
            !rs_src3_ready[i] && !src3_cdb_pend[i] && rs_src3_tag[i] == entry_cdb_2_tag[i];
        src3_repair_sel[i] = 3'd0;
        if (ISSUE_REPAIR_BYPASS && !ALLOC_INDEXED_REPAIR && !rs_src3_ready[i]) begin
          if (i_repair_valid_1 && rs_src3_tag[i] == i_repair_tag_1) begin
            src3_repair_sel[i] = 3'd1;
          end else if (i_repair_valid_2 && rs_src3_tag[i] == i_repair_tag_2) begin
            src3_repair_sel[i] = 3'd2;
          end else if (i_repair_valid_3 && rs_src3_tag[i] == i_repair_tag_3) begin
            src3_repair_sel[i] = 3'd3;
          end else if (i_repair_valid_4 && rs_src3_tag[i] == i_repair_tag_4) begin
            src3_repair_sel[i] = 3'd4;
          end else if (i_repair_valid_5 && rs_src3_tag[i] == i_repair_tag_5) begin
            src3_repair_sel[i] = 3'd5;
          end else if (i_repair_valid_6 && rs_src3_tag[i] == i_repair_tag_6) begin
            src3_repair_sel[i] = 3'd6;
          end
        end
      end else begin
        src3_cdb_bypass[i] = 1'b0;
        src3_cdb_bypass_l1[i] = 1'b0;
        src3_repair_sel[i] = 3'd0;
      end
    end
  end

  // --- Forward wake (FWD_WAKE) ---
  // Registers only: the producer's tag input is the shim's tracker register.
  // A source with a deferred CDB delivery or a forward capture pending does
  // not match.
  logic [DEPTH-1:0] src1_fwd_wake, src2_fwd_wake, src3_fwd_wake;
  logic [DEPTH-1:0] src1_fwd_pend, src2_fwd_pend, src3_fwd_pend;
  always_comb begin
    for (int i = 0; i < DEPTH; i++) begin
      src1_fwd_wake[i] = FWD_WAKE && i_fwd_wake_valid && rs_valid[i] && !rs_src1_ready[i] &&
          !src1_cdb_pend[i] && !src1_fwd_pend[i] && rs_src1_tag[i] == i_fwd_wake_tag;
      src2_fwd_wake[i] = FWD_WAKE && i_fwd_wake_valid && rs_valid[i] && !rs_src2_ready[i] &&
          !src2_cdb_pend[i] && !src2_fwd_pend[i] && rs_src2_tag[i] == i_fwd_wake_tag;
      src3_fwd_wake[i] = FWD_WAKE && HAS_SRC3 && i_fwd_wake_valid && rs_valid[i] &&
          !rs_src3_ready[i] && !src3_cdb_pend[i] && !src3_fwd_pend[i] &&
          rs_src3_tag[i] == i_fwd_wake_tag;
    end
  end
  // The stage-2 operand mux ORs the CDB and forward arms. Check the actual
  // per-row enables, including lane 1 and source 3, before they form a mask.
`ifndef SYNTHESIS
`ifndef FORMAL
`define FP_STATION_CHECKS_PROOF
`endif
`endif
`ifdef FP_FORWARD_WAKE_PROOF
`define FP_STATION_CHECKS_PROOF
`endif
`ifdef FP_STATION_CHECKS_PROOF
  if (FWD_WAKE) begin : gen_forward_source_checks
`ifdef FP_FORWARD_WAKE_PROOF
    logic armed = 1'b0;
    always @(posedge i_clk) if (!i_rst_n) armed <= 1'b1;
`define FP_STATION_CHECK(name, condition) name: assert (condition);
`else
    wire armed = reset_seen_q;
`define FP_STATION_CHECK(name, condition) begin : name if (!(condition)) $error("%m"); end
`endif
    wire [DEPTH-1:0] forward_rows = src1_fwd_wake | src2_fwd_wake | src3_fwd_wake;
    always @(posedge i_clk) if (i_rst_n && armed) begin
      `FP_STATION_CHECK(p_src1_exclusive,
                        !(|(src1_fwd_wake & (src1_cdb_bypass | src1_cdb_bypass_l1))))
      `FP_STATION_CHECK(p_src2_exclusive,
                        !(|(src2_fwd_wake & (src2_cdb_bypass | src2_cdb_bypass_l1))))
      `FP_STATION_CHECK(p_src3_exclusive,
                        !(|(src3_fwd_wake & (src3_cdb_bypass | src3_cdb_bypass_l1))))
    end

    // A consumer can leave the station before its producer broadcasts. Keep
    // its ROB tag across issue, and remove only the consumers a flush covers.
    logic [riscv_pkg::ReorderBufferDepth-1:0] consumers, killed;
    always_comb begin
      consumers = '0;
      for (int row = 0; row < DEPTH; row++)
        if (forward_rows[row]) consumers[rs_rob_tag[row]] = 1'b1;
      for (int t = 0; t < riscv_pkg::ReorderBufferDepth; t++)
        killed[t] = i_flush_all || (i_flush_en &&
            should_flush_entry(ReorderBufferTagWidth'(t), i_flush_tag, i_rob_head_tag));
    end
`ifdef FP_FORWARD_WAKE_PROOF
    (* anyseq *) logic [ReorderBufferTagWidth-1:0] reset_choice;
    logic [ReorderBufferTagWidth-1:0] watched_producer;
    always @(posedge i_clk) if (!i_rst_n) watched_producer <= reset_choice;
    localparam int Watches = 1;
`else
    localparam int Watches = riscv_pkg::ReorderBufferDepth;
`endif
    for (genvar k = 0; k < Watches; k++) begin : gen_producer
`ifdef FP_FORWARD_WAKE_PROOF
      wire [ReorderBufferTagWidth-1:0] tag = watched_producer;
`else
      wire [ReorderBufferTagWidth-1:0] tag = ReorderBufferTagWidth'(k);
`endif
      logic [riscv_pkg::ReorderBufferDepth-1:0] consumers_q;
      wire broadcast = (i_cdb.valid && i_cdb.tag == tag) || (i_cdb_2.valid && i_cdb_2.tag == tag);
      always @(posedge i_clk) begin
        if (!i_rst_n) consumers_q <= '0;
        else begin
          if (armed && killed[tag]) begin
            `FP_STATION_CHECK(p_flush_covers_consumers, (consumers_q & ~killed) == '0)
          end
          if (killed[tag] || broadcast) consumers_q <= '0;
          else if (i_flush_en) consumers_q <= consumers_q & ~killed;
          else if (i_fwd_wake_valid && i_fwd_wake_tag == tag)
            consumers_q <= consumers_q | consumers;
        end
      end
`ifdef FP_FORWARD_WAKE_PROOF
      always @(posedge i_clk) if (armed && i_rst_n) begin
        c_consumer_forward :
        cover (|consumers && i_fwd_wake_tag == tag && !i_flush_en && !i_flush_all);
        c_flush_forwarded_consumer : cover (|consumers_q && killed[tag] && !i_flush_all);
      end
`endif
    end
  end
`undef FP_STATION_CHECK
`undef FP_STATION_CHECKS_PROOF
`endif

  // --- Back-to-back wakeup (B2B_WAKEUP) ---
  // Lane 0 is INT_RS port 0's stage 2 and lane 1 is port 1's. A lane is
  // valid while its stage-2 register holds a packet that writes the CDB. The
  // packet's ALU result is final then, including while the functional unit
  // holds it, so the lane needs no ready term. Each entry compares against
  // its bank's register copy of the lane's valid bit and tag. A ready or
  // pending source does not match, as for the CDB lanes. INT_RS keeps one
  // copy per issue-tag bank, then B2B_LANE_EXPORTS copies for the stations
  // that read its lanes; those stations read the copies (B2B_EXTERNAL_LANES).
  // Keep the copies apart for fanout.
  // INT port 1 with tracked hints and internal lanes. int_rs_writes_cdb is
  // false only for conditional branches, which are branch class, and port 1
  // selects only valid nonbranch rows. Its selected hint is therefore its
  // winner's presence, and each lane-1 copy equals stage2b_valid.
  // rs_int_equiv proves the row relation from reset rather than assuming it.
  localparam bit Port1HintIsPresence = PREPARE_ISSUE_CONTROLS && DUAL_ISSUE &&
      TRACK_INT_WRITEBACK_HINT && B2B_WAKEUP && !B2B_EXTERNAL_LANES;

`ifdef FROST_RVY
  // A resident producer can wake a consumer only once its checked
  // result is available. Apply the same mask to local and exported
  // copies, including those for the memory and multiply stations.
  wire [1:0] result_ready = {~prepare_addr_2, ~prepare_addr};
  // Local registered lanes already exclude the preparation cycle
  // at the admission edge. Raw producer copies still need the mask.
  wire [1:0] admitted_ready = B2B_WAKEUP && B2B_REGISTER_ADMISSION &&
      !B2B_EXTERNAL_LANES ? 2'b11 : result_ready;
`endif
  localparam int unsigned B2bCopies = ISSUE_CDB_TAG_BANKS + B2B_LANE_EXPORTS;
  (* keep = "true", equivalent_register_removal = "no" *)
  logic [B2bCopies-1:0] b2b_valid_bank_0, b2b_valid_bank_1;
  (* keep = "true", equivalent_register_removal = "no" *)
  logic [B2bCopies-1:0][ReorderBufferTagWidth-1:0] b2b_tag_bank_0, b2b_tag_bank_1;
  (* keep = "true", equivalent_register_removal = "no" *)
  logic [B2bCopies-1:0] b2b_admitted_bank_0, b2b_admitted_bank_1;
  for (genvar c = 0; c < (B2B_LANE_EXPORTS > 0 ? B2B_LANE_EXPORTS : 1); c++) begin : gen_b2b_export
    if (c < B2B_LANE_EXPORTS) begin : gen_copy
`ifdef FROST_RVY
      assign o_b2b_lane_valid[c] = result_ready & {
        b2b_valid_bank_1[ISSUE_CDB_TAG_BANKS+c], b2b_valid_bank_0[ISSUE_CDB_TAG_BANKS+c]
      };
      assign o_b2b_lane_admitted[c] = admitted_ready & {
        b2b_admitted_bank_1[ISSUE_CDB_TAG_BANKS+c],
        b2b_admitted_bank_0[ISSUE_CDB_TAG_BANKS+c]
      };
`else
      assign o_b2b_lane_valid[c] = {
        b2b_valid_bank_1[ISSUE_CDB_TAG_BANKS+c], b2b_valid_bank_0[ISSUE_CDB_TAG_BANKS+c]
      };
      assign o_b2b_lane_admitted[c] = {
        b2b_admitted_bank_1[ISSUE_CDB_TAG_BANKS+c],
        b2b_admitted_bank_0[ISSUE_CDB_TAG_BANKS+c]
      };
`endif
      assign o_b2b_lane_tag[c] = {
        b2b_tag_bank_1[ISSUE_CDB_TAG_BANKS+c], b2b_tag_bank_0[ISSUE_CDB_TAG_BANKS+c]
      };
    end else begin : gen_none
      assign o_b2b_lane_valid[c] = '0;
      assign o_b2b_lane_admitted[c] = '0;
      assign o_b2b_lane_tag[c] = '0;
    end
  end
  // Admission is a separate copy of the producer validity. Qualifying its
  // next value at the edge preserves the current guard's exact cycle while
  // keeping that guard out of the consumer selection cone. Raw exports keep
  // their original meaning for producer observation and operand capture.
  // Qualify the data with the new packet's preparation bit. A late
  // address choice need not join reset or flush. A held producer can
  // qualify again on the next edge, when its tag check is available.
  if (B2B_WAKEUP && B2B_REGISTER_ADMISSION) begin : gen_b2b_registered_admission
    if (B2B_EXTERNAL_LANES) begin : gen_external
      assign b2b_admitted_bank_0 = {B2bCopies{i_b2b_lane_admitted[0]}};
      assign b2b_admitted_bank_1 = {B2bCopies{i_b2b_lane_admitted[1]}};
    end else begin : gen_internal
      for (genvar bank = 0; bank < B2bCopies; bank++) begin : gen_bank
        always_ff @(posedge i_clk) begin
          if (!i_rst_n || stage2_should_flush) b2b_admitted_bank_0[bank] <= 1'b0;
          else b2b_admitted_bank_0[bank] <= i_b2b_allow_next && !prepare_next[0] &&
              (issue_fire ? (TRACK_INT_WRITEBACK_HINT && primary_issue_hint) :
               (!stage2_accept && b2b_valid_bank_0[bank]));
          if (Port1HintIsPresence) begin
            if (!i_rst_n) b2b_admitted_bank_1[bank] <= 1'b0;
            else b2b_admitted_bank_1[bank] <= i_b2b_allow_next && !prepare_next[1] &&
                !stage2b_flush_any &&
                ((fu_ready_2 && !i_flush_all && !i_flush_en && any_ready_2) ||
                 (!fu_ready_2 && b2b_valid_bank_1[bank]));
          end else begin
            if (!i_rst_n || stage2b_flush_any) b2b_admitted_bank_1[bank] <= 1'b0;
            else b2b_admitted_bank_1[bank] <= i_b2b_allow_next && !prepare_next[1] &&
                (issue_fire_2 ? (TRACK_INT_WRITEBACK_HINT &&
                 b2b_lane_1_next_hint) :
                 (!stage2b_accept_any && b2b_valid_bank_1[bank]));
          end
        end
      end
`ifndef SYNTHESIS
`define FROST_CHECK_ADMISSION
`elsif RS_SPLIT_HISTORY
`define FROST_CHECK_ADMISSION
`endif
`ifdef FROST_CHECK_ADMISSION
`undef FROST_CHECK_ADMISSION
      logic allow_reference_q;
      logic admission_initialized = 1'b0;
      always_ff @(posedge i_clk) begin
        allow_reference_q <= i_b2b_allow_next;
        if (!i_rst_n) admission_initialized <= 1'b1;
      end
      always @(posedge i_clk) begin
        if (admission_initialized && i_rst_n) begin
          p_b2b_admission_0 : assert (b2b_admitted_bank_0 ==
`ifdef FROST_RVY
              (b2b_valid_bank_0 & {B2bCopies{allow_reference_q && result_ready[0]}}));
`else
              (b2b_valid_bank_0 & {B2bCopies{allow_reference_q}}));
`endif
          p_b2b_admission_1 : assert (b2b_admitted_bank_1 ==
`ifdef FROST_RVY
              (b2b_valid_bank_1 & {B2bCopies{allow_reference_q && result_ready[1]}}));
`else
              (b2b_valid_bank_1 & {B2bCopies{allow_reference_q}}));
`endif
`ifdef FORMAL
          c_b2b_admission_closed : cover (|b2b_valid_bank_0 && !allow_reference_q);
          c_b2b_admission_reopen : cover ($past(!allow_reference_q && |b2b_valid_bank_0) &&
              allow_reference_q && |b2b_admitted_bank_0);
          c_b2b_admission_lane1 : cover (|b2b_admitted_bank_1 && $past(issue_fire_2));
`ifdef RS_B2B_WAKEUP_PROOF
          // Reopen on the same stalled producer. A new issue cannot
          // stand in for the producer that saw the closed guard.
          c_b2b_admission_resident :
          cover ($past(admission_initialized && i_rst_n && !allow_reference_q &&
                       |b2b_valid_bank_0 && stage2_valid && !stage2_accept &&
                       !stage2_should_flush && !issue_fire) &&
                 allow_reference_q && |b2b_admitted_bank_0 &&
                 b2b_tag_bank_0[0] == $past(b2b_tag_bank_0[0]));
          // Port 1 consumes a producer while a different one arrives.
          c_b2b_admission_refill :
          cover ($past(admission_initialized && i_rst_n && |b2b_valid_bank_1 &&
                       stage2b_accept_any && issue_fire_2) && |b2b_admitted_bank_1 &&
                 b2b_tag_bank_1[0] != $past(b2b_tag_bank_1[0]));
`endif
`endif
        end
      end
`endif
    end
  end else begin : gen_b2b_combinational_admission
    assign b2b_admitted_bank_0 = b2b_valid_bank_0 & {B2bCopies{i_b2b_allow}};
    assign b2b_admitted_bank_1 = b2b_valid_bank_1 & {B2bCopies{i_b2b_allow}};
  end
`ifdef FROST_RVY
  wire [ISSUE_CDB_TAG_BANKS-1:0] b2b_match_valid_0 =
      b2b_admitted_bank_0[ISSUE_CDB_TAG_BANKS-1:0] & {ISSUE_CDB_TAG_BANKS{admitted_ready[0]}};
  wire [ISSUE_CDB_TAG_BANKS-1:0] b2b_match_valid_1 =
      b2b_admitted_bank_1[ISSUE_CDB_TAG_BANKS-1:0] & {ISSUE_CDB_TAG_BANKS{admitted_ready[1]}};
`else
  wire [ISSUE_CDB_TAG_BANKS-1:0] b2b_match_valid_0 =
      b2b_admitted_bank_0[ISSUE_CDB_TAG_BANKS-1:0];
  wire [ISSUE_CDB_TAG_BANKS-1:0] b2b_match_valid_1 =
      b2b_admitted_bank_1[ISSUE_CDB_TAG_BANKS-1:0];
`endif
  (* keep = "true" *) logic [DEPTH-1:0] src1_b2b_0, src1_b2b_1, src2_b2b_0, src2_b2b_1;
  (* keep = "true" *) logic [DEPTH-1:0] src1_b2b_or_ready, src2_b2b_or_ready;
  for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_b2b_match
    localparam int unsigned Bank = entry * ISSUE_CDB_TAG_BANKS / DEPTH;
    wire [ReorderBufferTagWidth-1:0] src1_tag =
        ISSUE_CDB_TAG_SHADOW ? rs_src1_issue_tag[entry] : rs_src1_tag[entry];
    wire [ReorderBufferTagWidth-1:0] src2_tag =
        ISSUE_CDB_TAG_SHADOW ? rs_src2_issue_tag[entry] : rs_src2_tag[entry];
    if (B2B_WAKEUP && PREPARE_ISSUE_CONTROLS) begin : gen_split_b2b
      (* keep = "true" *) logic s1_b0_lo, s1_b0_hi, s1_b1_lo, s1_b1_hi;
      (* keep = "true" *) logic s2_b0_lo, s2_b0_hi, s2_b1_lo, s2_b1_hi;
      assign s1_b0_lo = (src1_tag[IssueTagLoBits-1:0] ==
                         b2b_tag_bank_0[Bank][IssueTagLoBits-1:0]);
      assign s1_b1_lo = (src1_tag[IssueTagLoBits-1:0] ==
                         b2b_tag_bank_1[Bank][IssueTagLoBits-1:0]);
      assign s2_b0_lo = (src2_tag[IssueTagLoBits-1:0] ==
                         b2b_tag_bank_0[Bank][IssueTagLoBits-1:0]);
      assign s2_b1_lo = (src2_tag[IssueTagLoBits-1:0] ==
                         b2b_tag_bank_1[Bank][IssueTagLoBits-1:0]);
      if (ReorderBufferTagWidth > IssueTagLoBits) begin : gen_hi
        assign s1_b0_hi = b2b_match_valid_0[Bank] &&
            (src1_tag[ReorderBufferTagWidth-1:IssueTagLoBits] ==
             b2b_tag_bank_0[Bank][ReorderBufferTagWidth-1:IssueTagLoBits]);
        assign s1_b1_hi = b2b_match_valid_1[Bank] &&
            (src1_tag[ReorderBufferTagWidth-1:IssueTagLoBits] ==
             b2b_tag_bank_1[Bank][ReorderBufferTagWidth-1:IssueTagLoBits]);
        assign s2_b0_hi = b2b_match_valid_0[Bank] &&
            (src2_tag[ReorderBufferTagWidth-1:IssueTagLoBits] ==
             b2b_tag_bank_0[Bank][ReorderBufferTagWidth-1:IssueTagLoBits]);
        assign s2_b1_hi = b2b_match_valid_1[Bank] &&
            (src2_tag[ReorderBufferTagWidth-1:IssueTagLoBits] ==
             b2b_tag_bank_1[Bank][ReorderBufferTagWidth-1:IssueTagLoBits]);
      end else begin : gen_no_hi
        assign s1_b0_hi = b2b_match_valid_0[Bank];
        assign s1_b1_hi = b2b_match_valid_1[Bank];
        assign s2_b0_hi = b2b_match_valid_0[Bank];
        assign s2_b1_hi = b2b_match_valid_1[Bank];
      end
      assign src1_b2b_0[entry] = !rs_src1_ready[entry] && !src1_cdb_pend[entry] &&
          s1_b0_lo && s1_b0_hi;
      assign src1_b2b_1[entry] = !rs_src1_ready[entry] && !src1_cdb_pend[entry] &&
          s1_b1_lo && s1_b1_hi;
      assign src2_b2b_0[entry] = !rs_src2_ready[entry] && !src2_cdb_pend[entry] &&
          s2_b0_lo && s2_b0_hi;
      assign src2_b2b_1[entry] = !rs_src2_ready[entry] && !src2_cdb_pend[entry] &&
          s2_b1_lo && s2_b1_hi;
      assign src1_b2b_or_ready[entry] = rs_src1_ready[entry] ||
          (!src1_cdb_pend[entry] && ((s1_b0_lo && s1_b0_hi) || (s1_b1_lo && s1_b1_hi)));
      assign src2_b2b_or_ready[entry] = rs_src2_ready[entry] ||
          (!src2_cdb_pend[entry] && ((s2_b0_lo && s2_b0_hi) || (s2_b1_lo && s2_b1_hi)));
    end else begin : gen_direct_b2b
      wire src1_open = B2B_WAKEUP && !rs_src1_ready[entry] && !src1_cdb_pend[entry];
      wire src2_open = B2B_WAKEUP && !rs_src2_ready[entry] && !src2_cdb_pend[entry];
      assign src1_b2b_0[entry] = src1_open && b2b_match_valid_0[Bank] &&
          src1_tag == b2b_tag_bank_0[Bank];
      assign src1_b2b_1[entry] = src1_open && b2b_match_valid_1[Bank] &&
          src1_tag == b2b_tag_bank_1[Bank];
      assign src2_b2b_0[entry] = src2_open && b2b_match_valid_0[Bank] &&
          src2_tag == b2b_tag_bank_0[Bank];
      assign src2_b2b_1[entry] = src2_open && b2b_match_valid_1[Bank] &&
          src2_tag == b2b_tag_bank_1[Bank];
      assign src1_b2b_or_ready[entry] = rs_src1_ready[entry] ||
          src1_b2b_0[entry] || src1_b2b_1[entry];
      assign src2_b2b_or_ready[entry] = rs_src2_ready[entry] ||
          src2_b2b_0[entry] || src2_b2b_1[entry];
    end
  end

  // --- Divide gate (DIVIDE_ISSUE_GATE) ---
  // Only load a divide into stage2 while both stage2 and the divider are
  // free of divides. Since stage2 is the divider's only source, it remains
  // idle until that divide issues, even across a ready-low hold.
  // stage2_is_divide must match the stage2_op decode.
  logic divide_blocked;
  assign divide_blocked = DIVIDE_ISSUE_GATE &&
      (i_divider_busy || (stage2_valid && stage2_is_divide));

  // --- Ready check per entry ---
  // entry_ready_unranked counts the back-to-back lanes. entry_ready_port1
  // includes them when B2B_PORT1 is set and leaves them out otherwise.
  // entry_ready holds the port-0 one-hot winner when AGE_BRANCH_SCHED is set,
  // else select_lowest_ready(entry_ready_unranked).
  logic [DEPTH-1:0] entry_ready_port1;
  always_comb begin
    for (int i = 0; i < DEPTH; i++) begin
      entry_ready_unranked[i] = rs_valid[i] && !(rs_is_divide[i] && divide_blocked) &&
          (rs_src1_ready[i] || src1_cdb_bypass[i] || src1_cdb_bypass_l1[i] ||
           src1_fwd_wake[i] || src1_b2b_0[i] || src1_b2b_1[i] || (src1_repair_sel[i] != 3'd0))
      && (rs_src2_ready[i] || src2_cdb_bypass[i] || src2_cdb_bypass_l1[i] ||
          src2_fwd_wake[i] || src2_b2b_0[i] || src2_b2b_1[i] || (src2_repair_sel[i] != 3'd0)) &&
          (rs_src3_ready[i] || src3_cdb_bypass[i] || src3_cdb_bypass_l1[i] ||
           src3_fwd_wake[i] || (src3_repair_sel[i] != 3'd0));
      entry_ready_port1[i] = B2B_PORT1 ? entry_ready_unranked[i] :
          (rs_valid[i] && !(rs_is_divide[i] && divide_blocked) &&
           (rs_src1_ready[i] || src1_cdb_bypass[i] || src1_cdb_bypass_l1[i] ||
            src1_fwd_wake[i] || (src1_repair_sel[i] != 3'd0))
      // Stores need src2 data even when the address uses an immediate.
      // Dispatch marks unused operands ready, so always require src2 readiness.
      && (rs_src2_ready[i] || src2_cdb_bypass[i] || src2_cdb_bypass_l1[i] ||
          src2_fwd_wake[i] || (src2_repair_sel[i] != 3'd0)) &&
          (rs_src3_ready[i] || src3_cdb_bypass[i] || src3_cdb_bypass_l1[i] ||
           src3_fwd_wake[i] || (src3_repair_sel[i] != 3'd0)));
    end
  end

  assign entry_ready =
      AGE_BRANCH_SCHED ? age_p0_oh_live : select_lowest_ready(entry_ready_unranked);

  // Prepare readiness for both CDB validity bits before choosing a payload:
  // issue_ready_choice for port 1, and issue_ready_choice_b2b, which also
  // counts the back-to-back lanes, for port 0. issue_alu_ready_choice holds
  // the nonbranch rows of the latter. A row's class is known from dispatch,
  // so qualify it here, beside the wakeup, rather than in the age selector.
  // Only the age scheduler uses the precomputed nonbranch masks. Dual issue
  // without age scheduling reads branch class directly.
  assign issue_valid_case = {issue_cdb_2_valid, issue_cdb_valid};
  (* keep = "true" *) logic [DEPTH-1:0] issue_ready_choice[4];
  (* keep = "true" *) logic [DEPTH-1:0] issue_ready_choice_b2b[4];
  (* keep = "true" *) logic [DEPTH-1:0] issue_alu_ready_choice[4];
  if (PREPARE_ISSUE_CONTROLS) begin : gen_issue_ready_choices
    for (genvar valids = 0; valids < 4; valids++) begin : gen_valid_choice
      localparam bit Valid0 = (valids & 1) != 0;
      localparam bit Valid1 = (valids & 2) != 0;
      for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_ready
        wire base = rs_valid[entry] && !(rs_is_divide[entry] && divide_blocked);
        wire src1_cdb_v = (Valid0 && Valid1) ? src1_cdb_both[entry] :
            Valid0 ? src1_cdb0_match[entry] :
            Valid1 ? src1_cdb1_match[entry] : 1'b0;
        wire src2_cdb_v = (Valid0 && Valid1) ? src2_cdb_both[entry] :
            Valid0 ? src2_cdb0_match[entry] :
            Valid1 ? src2_cdb1_match[entry] : 1'b0;
        wire src1_rep = ISSUE_REPAIR_BYPASS && !ALLOC_INDEXED_REPAIR &&
            (src1_repair_sel[entry] != 3'd0);
        wire src2_rep = ISSUE_REPAIR_BYPASS && !ALLOC_INDEXED_REPAIR &&
            (src2_repair_sel[entry] != 3'd0);
        wire src3_ok = !HAS_SRC3 || rs_src3_ready[entry] || (src3_repair_sel[entry] != 3'd0) ||
            (Valid0 && !rs_src3_ready[entry] && !src3_cdb_pend[entry] &&
             rs_src3_tag[entry] == entry_cdb_tag[entry]) ||
            (LANE1_ISSUE_BYPASS && Valid1 &&
             !rs_src3_ready[entry] && !src3_cdb_pend[entry] &&
             rs_src3_tag[entry] == entry_cdb_2_tag[entry]);
        assign issue_ready_choice_b2b[valids][entry] = base &&
            (src1_b2b_or_ready[entry] || src1_rep || src1_cdb_v) &&
            (src2_b2b_or_ready[entry] || src2_rep || src2_cdb_v) && src3_ok;
        assign issue_alu_ready_choice[valids][entry] = AGE_BRANCH_SCHED && base &&
            !rs_is_branch_class[entry] &&
            (src1_b2b_or_ready[entry] || src1_rep || src1_cdb_v) &&
            (src2_b2b_or_ready[entry] || src2_rep || src2_cdb_v) && src3_ok;
        assign issue_ready_choice[valids][entry] = B2B_PORT1 ?
            issue_ready_choice_b2b[valids][entry] :
            (base && (rs_src1_ready[entry] || src1_rep || src1_cdb_v) &&
             (rs_src2_ready[entry] || src2_rep || src2_cdb_v) && src3_ok);
      end
    end
`ifdef COHERENT_RS_CONTROL_LOCAL_PROOF
`ifdef FORMAL
    always_comb begin
`elsif SYNTHESIS
    always_comb begin
`else
    always @(posedge i_clk) begin
`endif
      p_primary_readiness_exact :
      assert (issue_ready_choice_b2b[issue_valid_case] == entry_ready_unranked);
      p_port1_readiness_exact : assert (issue_ready_choice[issue_valid_case] == entry_ready_port1);
      p_alu_readiness_exact :
      assert (issue_alu_ready_choice[issue_valid_case] ==
          (AGE_BRANCH_SCHED ? entry_ready_unranked & ~rs_is_branch_class : '0));
    end
`endif
`ifndef SYNTHESIS
`ifndef FORMAL
`ifndef COHERENT_RS_CONTROL_LOCAL_PROOF
    always @(posedge i_clk) begin
      p_primary_readiness_exact :
      assert (issue_ready_choice_b2b[issue_valid_case] == entry_ready_unranked);
      p_port1_readiness_exact : assert (issue_ready_choice[issue_valid_case] == entry_ready_port1);
      p_alu_readiness_exact :
      assert (issue_alu_ready_choice[issue_valid_case] ==
          (AGE_BRANCH_SCHED ? entry_ready_unranked & ~rs_is_branch_class : '0));
    end
`endif
`endif
`endif
  end else begin : gen_issue_ready_direct
    for (genvar valids = 0; valids < 4; valids++) begin : gen_valid_choice
      assign issue_ready_choice[valids] = entry_ready_port1;
      assign issue_ready_choice_b2b[valids] = entry_ready_unranked;
      assign issue_alu_ready_choice[valids] = '0;
    end
  end

  if (AGE_BRANCH_SCHED) begin : gen_age_branch_sched
    if (PREPARE_ISSUE_CONTROLS) begin : gen_cofac
      // The four readiness masks share one branch class and age order.
      // Resolve the pairwise priorities in parallel with the wakeup matches.
      for (genvar valids = 0; valids < 4; valids++) begin : gen_valid_choice
        rs_age_branch_selector #(
            .DEPTH(DEPTH),
            .B2B_PORT1(B2B_PORT1),
            .USE_POP1(1'b1),
            .FAST_VALID(1'b1),
            .PRE_SPLIT(1'b0)
        ) u_age_br_sel (
            .i_ready_p0(issue_ready_choice_b2b[valids]),
            .i_ready_p1(issue_ready_choice[valids]),
            .i_r_br_pre('0),
            .i_r_alu0_pre(issue_alu_ready_choice[valids]),
            .i_branch_class(rs_is_branch_class),
            .i_age_tri(age_tri),
            .o_p0_oh(age_p0_oh_choice[valids]),
            .o_p0_valid(age_p0_valid_choice[valids]),
            .o_p0_group_pick(age_p0_pick_choice[valids]),
            .o_p0_group_idx(age_p0_gidx_choice[valids]),
            .o_p1_valid(age_p1_valid_choice[valids]),
            .o_p1_idx(age_p1_idx_choice[valids]),
            .o_p1_oh(age_p1_oh_choice[valids])
        );
      end
      assign age_p0_oh_live    = age_p0_oh_choice[issue_valid_case];
      assign age_p1_valid_live = age_p1_valid_choice[issue_valid_case];
      assign age_p1_idx_live   = age_p1_idx_choice[issue_valid_case];
      assign age_p1_oh_live    = age_p1_oh_choice[issue_valid_case];
    end else begin : gen_direct
      for (genvar valids = 0; valids < 4; valids++) begin : gen_unused_choice
        assign age_p0_oh_choice[valids]    = '0;
        assign age_p0_valid_choice[valids] = 1'b0;
        assign age_p0_pick_choice[valids]  = '0;
        assign age_p0_gidx_choice[valids]  = '0;
        assign age_p1_valid_choice[valids] = 1'b0;
        assign age_p1_idx_choice[valids]   = '0;
        assign age_p1_oh_choice[valids]    = '0;
      end
      logic age_direct_p0_valid_unused;
      logic [AgeNumGroups*2-1:0] age_direct_p0_pick_unused;
      logic [AgeGroupIdxWidth-1:0] age_direct_p0_gidx_unused;
      rs_age_branch_selector #(
          .DEPTH(DEPTH),
          .B2B_PORT1(B2B_PORT1),
          .USE_POP1(1'b1),
          .FAST_VALID(1'b1),
          .PRE_SPLIT(1'b0)
      ) u_age_br_sel (
          .i_ready_p0(entry_ready_unranked),
          .i_ready_p1(entry_ready_port1),
          .i_r_br_pre('0),
          .i_r_alu0_pre(entry_ready_unranked & ~rs_is_branch_class),
          .i_branch_class(rs_is_branch_class),
          .i_age_tri(age_tri),
          .o_p0_oh(age_p0_oh_live),
          .o_p0_valid(age_direct_p0_valid_unused),
          .o_p0_group_pick(age_direct_p0_pick_unused),
          .o_p0_group_idx(age_direct_p0_gidx_unused),
          .o_p1_valid(age_p1_valid_live),
          .o_p1_idx(age_p1_idx_live),
          .o_p1_oh(age_p1_oh_live)
      );
    end
`ifdef FORMAL
`ifdef COHERENT_RS_CONTROL_LOCAL_PROOF
`define FROST_RS_AGE_ASSUME_TRANSITIVE
`endif
`ifdef RS_ISSUE_CLEAR_LOCAL_PROOF
`define FROST_RS_AGE_ASSUME_TRANSITIVE
`endif
`ifdef FROST_RS_AGE_ASSUME_TRANSITIVE
`undef FROST_RS_AGE_ASSUME_TRANSITIVE
    // Unreset local proofs start from arbitrary age_tri; assume strict
    // transitivity over all unordered live triples 0 <= i < j < k < DEPTH
    // (discharged inductively from reset by formal/rs_age_branch_selector.sby).
    // Vectorized per pair (i, j) with k > j so Yosys elaborates without a
    // 560-iteration procedural loop.
    logic [DEPTH-1:0] f_age_older[DEPTH];
    for (genvar gi = 0; gi < int'(DEPTH); gi++) begin : gen_f_age_older_row
      for (genvar gj = 0; gj < int'(DEPTH); gj++) begin : gen_f_age_older_col
        if (gi == gj) assign f_age_older[gi][gj] = 1'b0;
        else if (gi > gj) assign f_age_older[gi][gj] = age_tri[(gi*(gi-1))/2+gj];
        else assign f_age_older[gi][gj] = ~age_tri[(gj*(gj-1))/2+gi];
      end
    end
    logic [AgeTriBits-1:0] f_age_pair_trans_ok;
    for (genvar gj = 1; gj < int'(DEPTH); gj++) begin : gen_f_age_trans_j
      localparam logic [DEPTH-1:0] HiMaskK =
          (gj + 1 < int'(DEPTH)) ? ~((DEPTH'(1) << (gj + 1)) - DEPTH'(1)) : '0;
      for (genvar gi = 0; gi < gj; gi++) begin : gen_f_age_trans_i
        wire [DEPTH-1:0] hi_k = rs_valid & HiMaskK;
        wire ij_older = age_tri[(gj*(gj-1))/2+gi];
        wire cyc_fwd = ij_older && |(hi_k & f_age_older[gi] & ~f_age_older[gj]);
        wire cyc_rev = !ij_older && |(hi_k & f_age_older[gj] & ~f_age_older[gi]);
        assign f_age_pair_trans_ok[(gj*(gj-1))/2+gi] =
            !(rs_valid[gi] && rs_valid[gj]) || !(cyc_fwd || cyc_rev);
      end
    end
    wire f_age_tri_transitive = &f_age_pair_trans_ok;
    // The D16 sel_equiv and sel_p1 tasks in rs_age_branch_selector.sby
    // prove both B2B_PORT1 settings from f_age_tri_transitive alone. For
    // every subset of rs_valid, o_p0_valid == |o_p0_oh and o_p1_valid ==
    // |o_p1_oh. Including these consequences in this single assumption
    // keeps the exact 560-triple contract
    // without forcing unreset local proofs to re-prove GT_16.
    wire f_age_selector_valid_conseq =
        (!PREPARE_ISSUE_CONTROLS ||
         (age_p0_valid_choice[issue_valid_case] == (|age_p0_oh_live))) &&
        (age_p1_valid_live == (|age_p1_oh_live));
    always_comb begin
      a_age_tri_transitive : assume (f_age_tri_transitive && f_age_selector_valid_conseq);
    end
`endif
`endif
  end else begin : gen_no_age_branch_sched
    for (genvar valids = 0; valids < 4; valids++) begin : gen_unused_choice
      assign age_p0_oh_choice[valids]    = '0;
      assign age_p0_valid_choice[valids] = 1'b0;
      assign age_p0_pick_choice[valids]  = '0;
      assign age_p0_gidx_choice[valids]  = '0;
      assign age_p1_valid_choice[valids] = 1'b0;
      assign age_p1_idx_choice[valids]   = '0;
      assign age_p1_oh_choice[valids]    = '0;
    end
    assign age_p0_oh_live    = '0;
    assign age_p1_valid_live = 1'b0;
    assign age_p1_idx_live   = '0;
    assign age_p1_oh_live    = '0;
  end

  // --- Issue selection (priority encoder: lowest ready index) ---
  // With CAPTURE_PRIMARY_EFFECTIVE_OPERANDS, issue_idx comes from the grouped
  // select below, which equals this scan for every ready vector.
  logic [$clog2(DEPTH)-1:0] issue_idx_scan;
  logic any_ready_scan;
  always_comb begin
    issue_idx_scan = '0;
    any_ready_scan = 1'b0;
    for (int i = 0; i < DEPTH; i++) begin
      if (ONEHOT_INDEX_ISSUE) begin
        issue_idx_scan |= $clog2(DEPTH)'(i) & {$clog2(DEPTH){entry_ready[i]}};
        any_ready_scan |= entry_ready[i];
      end else if (entry_ready[i] && !any_ready_scan) begin
        issue_idx_scan = $clog2(DEPTH)'(i);
        any_ready_scan = 1'b1;
      end
    end
  end

  // With effective operand capture, select the lowest ready entry within
  // each group of four, then the lowest ready group. Use the same selection
  // for index, metadata, operands and bypass flags. It must match the serial
  // scan; with no ready entry the index is zero.
  logic issue_src1_bypass, issue_src1_bypass_l1, issue_src2_bypass, issue_src2_bypass_l1;
  // B2B_WAKEUP: the primary winner's sources woken by lane 0 or lane 1.
  logic issue_src1_b2b_0, issue_src1_b2b_1, issue_src2_b2b_0, issue_src2_b2b_1;
  logic [ReorderBufferTagWidth-1:0] primary_issue_tag;
  logic [ValW-1:0] issue_src1_resident, issue_src2_resident;
  logic [ValW-1:0] issue_src1_final, issue_src2_final;
  logic [ValW-1:0] src1_resident[DEPTH];
  logic [ValW-1:0] src2_resident[DEPTH];
  always_comb begin
    for (int i = 0; i < DEPTH; i++) begin
      src1_resident[i] = (src1_repair_sel[i] != 3'd0) ? repair_value_for_sel(src1_repair_sel[i]) :
          rs_src1_value[i];
      src2_resident[i] = (src2_repair_sel[i] != 3'd0) ? repair_value_for_sel(src2_repair_sel[i]) :
          rs_src2_value[i];
    end
  end
  if (CAPTURE_PRIMARY_EFFECTIVE_OPERANDS) begin : gen_issue_group_select
    localparam int unsigned NumGroups = (DEPTH + 3) / 4;
    localparam int unsigned GroupIdxWidth = (NumGroups > 1) ? $clog2(NumGroups) : 1;
    localparam int unsigned NumGroupSlots = 1 << GroupIdxWidth;
    localparam int unsigned HalfFlen = riscv_pkg::FLEN / 2;
    logic [3:0] group_ready[NumGroupSlots];
    // Keep group selection independent of the combined index.
    (* keep = "true" *) logic [NumGroupSlots-1:0] group_any;
    (* keep = "true" *) logic [1:0] group_pick[NumGroupSlots];
    (* keep = "true" *) logic [GroupIdxWidth-1:0] group_idx;
    // Preserve per-group results for the second selection step.
    (* keep = "true" *) logic [ValW-1:0] group_src1_resident[NumGroupSlots];
    (* keep = "true" *) logic [ValW-1:0] group_src2_resident[NumGroupSlots];
    (* keep = "true" *) logic [ReorderBufferTagWidth+2:0] group_metadata[NumGroupSlots];
    assign payload_group_idx = PayloadGroupIdxWidth'(group_idx);
    for (genvar g = 0; g < int'(PayloadGroups); g++) begin : gen_payload_pick
      assign payload_group_pick[g] = group_pick[g];
    end
    for (genvar g = 0; g < NumGroupSlots; g++) begin : gen_group_ready
      for (genvar j = 0; j < 4; j++) begin : gen_entry
        if (4 * g + j < DEPTH) assign group_ready[g][j] = entry_ready[4*g+j];
        else assign group_ready[g][j] = 1'b0;
      end
    end

    if (PREPARE_ISSUE_CONTROLS) begin : gen_prepared_group_select
      // Pre-select per-group picks, winning group index, and B2B/CDB source
      // selects for each of the four CDB-valid combinations in parallel, then
      // choose once on issue_valid_case. Separate select copies drive lower and
      // upper operand halves so resident and payload muxes do not share fanout.
      (* keep = "true" *) logic [NumGroupSlots*2-1:0] pick_choice[4];
      (* keep = "true" *) logic [NumGroupSlots-1:0] group_any_choice[4];
      (* keep = "true" *) logic [GroupIdxWidth-1:0] group_idx_choice[4];
      (* keep = "true" *) logic [3:0] any_ready_choice;
      (* keep = "true" *) logic [3:0] win_b2b_choice[4];
      (* keep = "true" *) logic [3:0] win_bypass_choice[4];
      (* keep = "true", dont_touch = "true" *) logic [1:0] group_pick_src1_lo[NumGroupSlots];
      (* keep = "true", dont_touch = "true" *) logic [1:0] group_pick_src1_hi[NumGroupSlots];
      (* keep = "true", dont_touch = "true" *) logic [1:0] group_pick_src2_lo[NumGroupSlots];
      (* keep = "true", dont_touch = "true" *) logic [1:0] group_pick_src2_hi[NumGroupSlots];
      (* keep = "true", dont_touch = "true" *) logic [GroupIdxWidth-1:0] group_idx_src1_lo;
      (* keep = "true", dont_touch = "true" *) logic [GroupIdxWidth-1:0] group_idx_src1_hi;
      (* keep = "true", dont_touch = "true" *) logic [GroupIdxWidth-1:0] group_idx_src2_lo;
      (* keep = "true", dont_touch = "true" *) logic [GroupIdxWidth-1:0] group_idx_src2_hi;
      // These two half-word selects implement the same function. Preserve
      // the mux boundary during synthesis, but allow implementation to
      // remove a buffer between copies or replicate the driver.
      // Per source, src1 in the low bits: issue_b2b_*[1] takes an ALU lane and
      // issue_b2b_*[0] is set for lane 0; issue_bypass_* has a bit per CDB lane.
      (* keep = "true", max_fanout = 32 *) logic [3:0] issue_b2b_lo, issue_b2b_hi;
      (* keep = "true", max_fanout = 32 *) logic [3:0] issue_bypass_lo, issue_bypass_hi;
      (* keep = "true" *) logic [ValW-1:0] issue_src1_alu, issue_src2_alu;
      (* keep = "true" *) logic [ValW-1:0] issue_src1_cdb, issue_src2_cdb;

      // Each row's forwarding flags in the order of {issue_bypass_*, issue_b2b_*},
      // padded to whole groups.
      logic [7:0] row_forward[4*NumGroupSlots];
      for (genvar row = 0; row < 4 * NumGroupSlots; row++) begin : gen_row_forward
        if (row < DEPTH) begin : gen_in_range
          assign row_forward[row] = {
            src2_cdb1_match[row],
            src2_cdb0_match[row],
            src1_cdb1_match[row],
            src1_cdb0_match[row],
            src2_b2b_1[row] || src2_b2b_0[row],
            src2_b2b_0[row],
            src1_b2b_1[row] || src1_b2b_0[row],
            src1_b2b_0[row]
          };
        end else begin : gen_pad
          assign row_forward[row] = '0;
        end
      end

      // Age pick: the flags in which a row differs from row zero.
      localparam int unsigned FlipGroups = (DEPTH + 1) / 3;
      (* keep = "true" *) logic [7:0] row_differs[DEPTH];
      for (genvar row = 0; row < DEPTH; row++) begin : gen_row_differs
        assign row_differs[row] = AGE_BRANCH_SCHED ? row_forward[row] ^ row_forward[0] : '0;
      end

      for (genvar valids = 0; valids < 4; valids++) begin : gen_case
        localparam bit Valid0 = (valids & 1) != 0;
        localparam bit Valid1 = (valids & 2) != 0;
        // The flags that this case can set, in row_forward's order.
        localparam logic [7:0] CaseLanes = {{2{LANE1_ISSUE_BYPASS && Valid1, Valid0}}, 4'hF};
        for (genvar g = 0; g < NumGroupSlots; g++) begin : gen_group
          logic [3:0] ready_bits;
          for (genvar j = 0; j < 4; j++) begin : gen_entry
            if (4 * g + j < DEPTH) begin : gen_in_range
              assign ready_bits[j] = AGE_BRANCH_SCHED ?
                  age_p0_oh_choice[valids][4*g+j] : issue_ready_choice_b2b[valids][4*g+j];
            end else begin : gen_pad
              assign ready_bits[j] = 1'b0;
            end
          end
          if (AGE_BRANCH_SCHED) begin : gen_age_pick
            if (g < NumGroups) begin : gen_live_group
              assign pick_choice[valids][2*g+:2] = age_p0_pick_choice[valids][2*g+:2];
            end else begin : gen_pad_group
              assign pick_choice[valids][2*g+:2] = 2'd0;
            end
          end else begin : gen_lowest_pick
            wire [1:0] g_pick = ready_bits[0] ? 2'd0 : ready_bits[1] ? 2'd1 :
                ready_bits[2] ? 2'd2 : ready_bits[3] ? 2'd3 : 2'd0;
            assign pick_choice[valids][2*g+:2] = g_pick;
          end
          assign group_any_choice[valids][g] = |ready_bits;
        end
        if (AGE_BRANCH_SCHED) begin : gen_age_group_idx
          assign any_ready_choice[valids] = age_p0_valid_choice[valids];
          assign group_idx_choice[valids] = age_p0_gidx_choice[valids];
          // The pick is one-hot or empty, even if the age relation contains a
          // cycle, and an empty pick reads row zero as the encoded one does.
          // Start from row zero's flags and flip those that differ in the
          // picked row, three rows per group. This needs no test for an
          // empty pick, and the late pick enters one gate of each group.
          (* keep = "true" *) logic [7:0] group_flip[FlipGroups];
          always_comb begin
            {win_bypass_choice[valids], win_b2b_choice[valids]} = row_forward[0] & CaseLanes;
            for (int group = 0; group < int'(FlipGroups); group++) begin
              group_flip[group] = '0;
              for (int row = 3 * group + 1; row < 3 * group + 4; row++)
              if (row < int'(DEPTH))
                group_flip[group] |= row_differs[row] & CaseLanes &
                    {8{age_p0_oh_choice[valids][row]}};
              {win_bypass_choice[valids], win_b2b_choice[valids]} ^= group_flip[group];
            end
          end
        end else begin : gen_lowest_group_idx
          assign any_ready_choice[valids] = |group_any_choice[valids];
          // Preserve each group's flags for the second selection step.
          (* keep = "true" *) logic [7:0] group_forward[NumGroupSlots];
          for (genvar g = 0; g < NumGroupSlots; g++) begin : gen_group_forward
            assign group_forward[g] = CaseLanes & row_forward[4*g+32'(pick_choice[valids][2*g+:2])];
          end
          always_comb begin
            group_idx_choice[valids] = '0;
            for (int g = int'(NumGroupSlots) - 1; g >= 0; g--) begin
              if (group_any_choice[valids][g]) group_idx_choice[valids] = GroupIdxWidth'(g);
            end
            {win_bypass_choice[valids], win_b2b_choice[valids]} = '0;
            for (int g = 0; g < int'(NumGroupSlots); g++) begin
              if (group_idx_choice[valids] == GroupIdxWidth'(g))
                {win_bypass_choice[valids], win_b2b_choice[valids]} = group_forward[g];
            end
          end
        end
      end

      assign group_any = issue_valid_case[1] ?
          (issue_valid_case[0] ? group_any_choice[3] : group_any_choice[2]) :
          (issue_valid_case[0] ? group_any_choice[1] : group_any_choice[0]);
      assign group_idx = issue_valid_case[1] ?
          (issue_valid_case[0] ? group_idx_choice[3] : group_idx_choice[2]) :
          (issue_valid_case[0] ? group_idx_choice[1] : group_idx_choice[0]);
      assign group_idx_src1_lo = issue_valid_case[1] ?
          (issue_valid_case[0] ? group_idx_choice[3] : group_idx_choice[2]) :
          (issue_valid_case[0] ? group_idx_choice[1] : group_idx_choice[0]);
      assign group_idx_src1_hi = issue_valid_case[1] ?
          (issue_valid_case[0] ? group_idx_choice[3] : group_idx_choice[2]) :
          (issue_valid_case[0] ? group_idx_choice[1] : group_idx_choice[0]);
      assign group_idx_src2_lo = issue_valid_case[1] ?
          (issue_valid_case[0] ? group_idx_choice[3] : group_idx_choice[2]) :
          (issue_valid_case[0] ? group_idx_choice[1] : group_idx_choice[0]);
      assign group_idx_src2_hi = issue_valid_case[1] ?
          (issue_valid_case[0] ? group_idx_choice[3] : group_idx_choice[2]) :
          (issue_valid_case[0] ? group_idx_choice[1] : group_idx_choice[0]);
      assign any_ready = any_ready_choice[issue_valid_case];
      assign issue_b2b_lo = issue_valid_case[1] ?
          (issue_valid_case[0] ? win_b2b_choice[3] : win_b2b_choice[2]) :
          (issue_valid_case[0] ? win_b2b_choice[1] : win_b2b_choice[0]);
      assign issue_b2b_hi = issue_valid_case[1] ?
          (issue_valid_case[0] ? win_b2b_choice[3] : win_b2b_choice[2]) :
          (issue_valid_case[0] ? win_b2b_choice[1] : win_b2b_choice[0]);
      assign issue_bypass_lo = issue_valid_case[1] ?
          (issue_valid_case[0] ? win_bypass_choice[3] : win_bypass_choice[2]) :
          (issue_valid_case[0] ? win_bypass_choice[1] : win_bypass_choice[0]);
      assign issue_bypass_hi = issue_valid_case[1] ?
          (issue_valid_case[0] ? win_bypass_choice[3] : win_bypass_choice[2]) :
          (issue_valid_case[0] ? win_bypass_choice[1] : win_bypass_choice[0]);

`ifdef COHERENT_RS_CONTROL_LOCAL_PROOF
      if (AGE_BRANCH_SCHED) begin : gen_primary_forwarding_proof
        // Scan the live grant outside the prepared group reductions. A
        // missing winner must still select row zero for both halves.
        wire [3:0] f_b2b = {
          src2_b2b_1[issue_idx_scan] || src2_b2b_0[issue_idx_scan], src2_b2b_0[issue_idx_scan],
          src1_b2b_1[issue_idx_scan] || src1_b2b_0[issue_idx_scan], src1_b2b_0[issue_idx_scan]
        };
        wire [3:0] f_bypass = {
          src2_cdb_bypass_l1[issue_idx_scan], src2_cdb_bypass[issue_idx_scan],
          src1_cdb_bypass_l1[issue_idx_scan], src1_cdb_bypass[issue_idx_scan]
        };
        always_comb begin
          p_primary_index_exact : assert (issue_idx == issue_idx_scan);
          p_primary_b2b_exact : assert (issue_b2b_lo == f_b2b && issue_b2b_hi == f_b2b);
          p_primary_bypass_exact :
          assert (issue_bypass_lo == f_bypass && issue_bypass_hi == f_bypass);
        end
      end
`endif
`ifndef SYNTHESIS
`ifndef FORMAL
      always @(posedge i_clk) begin
        if (reset_seen_q && i_rst_n && issue_fire) begin
          p_forward_halves_match :
          assert (issue_bypass_lo === issue_bypass_hi && issue_b2b_lo === issue_b2b_hi);
        end
      end
`endif
`endif

      for (genvar g = 0; g < NumGroupSlots; g++) begin : gen_group_pick
        wire [1:0] pick_0 = pick_choice[0][2*g+:2];
        wire [1:0] pick_1 = pick_choice[1][2*g+:2];
        wire [1:0] pick_2 = pick_choice[2][2*g+:2];
        wire [1:0] pick_3 = pick_choice[3][2*g+:2];
        assign group_pick[g] = issue_valid_case[1] ?
            (issue_valid_case[0] ? pick_3 : pick_2) :
            (issue_valid_case[0] ? pick_1 : pick_0);
        assign group_pick_src1_lo[g] = issue_valid_case[1] ?
            (issue_valid_case[0] ? pick_3 : pick_2) :
            (issue_valid_case[0] ? pick_1 : pick_0);
        assign group_pick_src1_hi[g] = issue_valid_case[1] ?
            (issue_valid_case[0] ? pick_3 : pick_2) :
            (issue_valid_case[0] ? pick_1 : pick_0);
        assign group_pick_src2_lo[g] = issue_valid_case[1] ?
            (issue_valid_case[0] ? pick_3 : pick_2) :
            (issue_valid_case[0] ? pick_1 : pick_0);
        assign group_pick_src2_hi[g] = issue_valid_case[1] ?
            (issue_valid_case[0] ? pick_3 : pick_2) :
            (issue_valid_case[0] ? pick_1 : pick_0);
`ifdef COHERENT_RS_CONTROL_LOCAL_PROOF
        always_comb begin
          assert (group_pick[g] ==
              (group_ready[g][0] ? 2'd0 : group_ready[g][1] ? 2'd1 :
               group_ready[g][2] ? 2'd2 : group_ready[g][3] ? 2'd3 : 2'd0));
        end
`endif
        always_comb begin
          group_metadata[g] = '0;
          group_src1_resident[g] = '0;
          group_src2_resident[g] = '0;
          for (int j = 0; j < 4; j++) begin
            if (((4 * g + j) < int'(DEPTH)) && (group_pick[g] == 2'(j))) begin
              group_metadata[g] = {
                rs_rob_tag[4*g+j], rs_use_imm[4*g+j], rs_writes_cdb_hint[4*g+j],
                rs_is_divide[4*g+j]
              };
            end
            if (((4 * g + j) < int'(DEPTH)) && (group_pick_src1_lo[g] == 2'(j))) begin
              group_src1_resident[g][HalfFlen-1:0] = src1_resident[4*g+j][HalfFlen-1:0];
            end
            if (((4 * g + j) < int'(DEPTH)) && (group_pick_src1_hi[g] == 2'(j))) begin
              group_src1_resident[g][ValW-1:HalfFlen] = src1_resident[4*g+j][ValW-1:HalfFlen];
            end
            if (((4 * g + j) < int'(DEPTH)) && (group_pick_src2_lo[g] == 2'(j))) begin
              group_src2_resident[g][HalfFlen-1:0] = src2_resident[4*g+j][HalfFlen-1:0];
            end
            if (((4 * g + j) < int'(DEPTH)) && (group_pick_src2_hi[g] == 2'(j))) begin
              group_src2_resident[g][ValW-1:HalfFlen] = src2_resident[4*g+j][ValW-1:HalfFlen];
            end
          end
        end
      end

      always_comb begin
        issue_src1_resident = '0;
        issue_src2_resident = '0;
        for (int g = 0; g < int'(NumGroupSlots); g++) begin
          if (group_idx_src1_lo == GroupIdxWidth'(g))
            issue_src1_resident[HalfFlen-1:0] = group_src1_resident[g][HalfFlen-1:0];
          if (group_idx_src1_hi == GroupIdxWidth'(g))
            issue_src1_resident[ValW-1:HalfFlen] = group_src1_resident[g][ValW-1:HalfFlen];
          if (group_idx_src2_lo == GroupIdxWidth'(g))
            issue_src2_resident[HalfFlen-1:0] = group_src2_resident[g][HalfFlen-1:0];
          if (group_idx_src2_hi == GroupIdxWidth'(g))
            issue_src2_resident[ValW-1:HalfFlen] = group_src2_resident[g][ValW-1:HalfFlen];
        end
      end
      assign {issue_src2_bypass_l1, issue_src2_bypass, issue_src1_bypass_l1, issue_src1_bypass} =
          issue_bypass_lo;
      assign {issue_src2_b2b_0, issue_src1_b2b_0} = {issue_b2b_lo[2], issue_b2b_lo[0]};
      assign issue_src1_b2b_1 = issue_b2b_lo[1] && !issue_b2b_lo[0];
      assign issue_src2_b2b_1 = issue_b2b_lo[3] && !issue_b2b_lo[2];

      // Port 0 forms the common data bus (CDB) and ALU candidates alongside the stored operand
      // read. The final choice fits in one six-input lookup table per bit.
      // An ALU lane precedes the CDB, and two CDB matches are ORed.
      for (genvar half = 0; half < 2; half++) begin : gen_operand_half
        localparam int unsigned Lsb = (half == 0) ? 0 : HalfFlen;
        localparam int unsigned Width = (half == 0) ? HalfFlen : ValW - HalfFlen;
        wire [3:0] b2b = (half == 0) ? issue_b2b_lo : issue_b2b_hi;
        wire [3:0] bypass = (half == 0) ? issue_bypass_lo : issue_bypass_hi;
        assign issue_src1_alu[Lsb+:Width] =
            b2b[0] ? i_b2b_value[Lsb+:Width] : i_b2b_value_2[Lsb+:Width];
        assign issue_src2_alu[Lsb+:Width] =
            b2b[2] ? i_b2b_value[Lsb+:Width] : i_b2b_value_2[Lsb+:Width];
        assign issue_src1_cdb[Lsb+:Width] = (i_cdb.value[Lsb+:Width] & {Width{bypass[0]}}) |
            (i_cdb_2.value[Lsb+:Width] & {Width{bypass[1]}});
        assign issue_src2_cdb[Lsb+:Width] = (i_cdb.value[Lsb+:Width] & {Width{bypass[2]}}) |
            (i_cdb_2.value[Lsb+:Width] & {Width{bypass[3]}});
        assign issue_src1_final[Lsb+:Width] = b2b[1] ? issue_src1_alu[Lsb+:Width] :
            |bypass[1:0] ? issue_src1_cdb[Lsb+:Width] : issue_src1_resident[Lsb+:Width];
        assign issue_src2_final[Lsb+:Width] = b2b[3] ? issue_src2_alu[Lsb+:Width] :
            |bypass[3:2] ? issue_src2_cdb[Lsb+:Width] : issue_src2_resident[Lsb+:Width];
      end
    end else begin : gen_direct_group_select
      (* keep = "true" *) logic [3:0] group_bypass[NumGroupSlots];
      (* keep = "true" *) logic [3:0] group_b2b[NumGroupSlots];
      (* keep = "true" *) logic src1_bypass, src1_bypass_l1, src2_bypass, src2_bypass_l1;
      assign any_ready = any_ready_scan;
      for (genvar g = 0; g < NumGroupSlots; g++) begin : gen_group_pick
        assign group_pick[g] = group_ready[g][0] ? 2'd0 : group_ready[g][1] ? 2'd1 :
            group_ready[g][2] ? 2'd2 : group_ready[g][3] ? 2'd3 : 2'd0;
`ifdef COHERENT_RS_CONTROL_LOCAL_PROOF
        always_comb begin
          assert (group_pick[g] ==
              (group_ready[g][0] ? 2'd0 : group_ready[g][1] ? 2'd1 :
               group_ready[g][2] ? 2'd2 : group_ready[g][3] ? 2'd3 : 2'd0));
        end
`endif
      end
      always_comb begin
        for (int g = 0; g < int'(NumGroupSlots); g++) begin
          group_src1_resident[g] = '0;
          group_src2_resident[g] = '0;
          group_bypass[g] = '0;
          group_b2b[g] = '0;
          group_metadata[g] = '0;
          group_any[g] = |group_ready[g];
          // Zero when the group has no ready entry, so the issue index below
          // is zero with no entry ready, like the scan.
          for (int j = 0; j < 4; j++) begin
            if (((4 * g + j) < int'(DEPTH)) && (group_pick[g] == 2'(j))) begin
              group_metadata[g] = {
                rs_rob_tag[4*g+j], rs_use_imm[4*g+j], rs_writes_cdb_hint[4*g+j],
                rs_is_divide[4*g+j]
              };
              group_src1_resident[g] = src1_resident[4*g+j];
              group_src2_resident[g] = src2_resident[4*g+j];
              group_bypass[g] = {
                src2_cdb_bypass_l1[4*g+j],
                src2_cdb_bypass[4*g+j],
                src1_cdb_bypass_l1[4*g+j],
                src1_cdb_bypass[4*g+j]
              };
              group_b2b[g] = {
                src2_b2b_1[4*g+j], src2_b2b_0[4*g+j], src1_b2b_1[4*g+j], src1_b2b_0[4*g+j]
              };
            end
          end
        end
        group_idx = '0;
        for (int g = int'(NumGroupSlots) - 1; g >= 0; g--) begin
          if (group_any[g]) group_idx = GroupIdxWidth'(g);
        end
      end
      assign issue_src1_resident = group_src1_resident[group_idx];
      assign issue_src2_resident = group_src2_resident[group_idx];
      assign {src2_bypass_l1, src2_bypass, src1_bypass_l1, src1_bypass} = group_bypass[group_idx];
      assign issue_src1_bypass = src1_bypass;
      assign issue_src1_bypass_l1 = src1_bypass_l1;
      assign issue_src2_bypass = src2_bypass;
      assign issue_src2_bypass_l1 = src2_bypass_l1;
      assign {issue_src2_b2b_1, issue_src2_b2b_0, issue_src1_b2b_1, issue_src1_b2b_0} =
          group_b2b[group_idx];
      assign issue_src1_final = issue_src1_b2b_0 ? i_b2b_value : issue_src1_b2b_1 ? i_b2b_value_2 :
          ((issue_src1_resident & {ValW{!issue_src1_bypass && !issue_src1_bypass_l1}}) |
           (i_cdb.value & {ValW{issue_src1_bypass}}) |
           (i_cdb_2.value & {ValW{issue_src1_bypass_l1}}));
      assign issue_src2_final = issue_src2_b2b_0 ? i_b2b_value : issue_src2_b2b_1 ? i_b2b_value_2 :
          ((issue_src2_resident & {ValW{!issue_src2_bypass && !issue_src2_bypass_l1}}) |
           (i_cdb.value & {ValW{issue_src2_bypass}}) |
           (i_cdb_2.value & {ValW{issue_src2_bypass_l1}}));
    end

    // Encode the index for indexed consumers. Payload, metadata and validity
    // use the direct group selections.
    assign issue_idx = $clog2(DEPTH)'({group_idx, group_pick[group_idx]});
    assign {primary_issue_tag, primary_issue_use_imm, primary_issue_hint, primary_issue_divide} =
        group_metadata[group_idx];
  end else begin : gen_issue_bypass_indexed
    assign any_ready = any_ready_scan;
    assign {primary_issue_tag, primary_issue_use_imm, primary_issue_hint, primary_issue_divide} = {
      rs_rob_tag[issue_idx],
      rs_use_imm[issue_idx],
      rs_writes_cdb_hint[issue_idx],
      rs_is_divide[issue_idx]
    };
    assign issue_idx = issue_idx_scan;
    assign issue_src1_bypass = src1_cdb_bypass[issue_idx];
    assign issue_src1_bypass_l1 = src1_cdb_bypass_l1[issue_idx];
    assign issue_src2_bypass = src2_cdb_bypass[issue_idx];
    assign issue_src2_bypass_l1 = src2_cdb_bypass_l1[issue_idx];
    assign issue_src1_resident = src1_resident[issue_idx];
    assign issue_src2_resident = src2_resident[issue_idx];
    assign {issue_src2_b2b_1, issue_src2_b2b_0, issue_src1_b2b_1, issue_src1_b2b_0} = {
      src2_b2b_1[issue_idx], src2_b2b_0[issue_idx], src1_b2b_1[issue_idx], src1_b2b_0[issue_idx]
    };
    assign issue_src1_final = issue_src1_b2b_0 ? i_b2b_value : issue_src1_b2b_1 ? i_b2b_value_2 :
        ((issue_src1_resident & {ValW{!issue_src1_bypass && !issue_src1_bypass_l1}}) |
         (i_cdb.value & {ValW{issue_src1_bypass}}) |
         (i_cdb_2.value & {ValW{issue_src1_bypass_l1}}));
    assign issue_src2_final = issue_src2_b2b_0 ? i_b2b_value : issue_src2_b2b_1 ? i_b2b_value_2 :
        ((issue_src2_resident & {ValW{!issue_src2_bypass && !issue_src2_bypass_l1}}) |
         (i_cdb.value & {ValW{issue_src2_bypass}}) |
         (i_cdb_2.value & {ValW{issue_src2_bypass_l1}}));
  end
`ifndef SYNTHESIS
`ifdef FORMAL
  always_comb begin
`else
  always @(posedge i_clk) begin
`endif
    if (any_ready
`ifndef FORMAL
        && !$isunknown(
            {
              issue_idx,
              src1_cdb_bypass,
              src1_cdb_bypass_l1,
              src2_cdb_bypass,
              src2_cdb_bypass_l1,
              issue_src1_bypass,
              issue_src1_bypass_l1,
              issue_src2_bypass,
              issue_src2_bypass_l1
            }
        )
`endif
        ) begin
      p_issue_bypass_flags_match_index :
      assert (issue_src1_bypass == src1_cdb_bypass[issue_idx] &&
              issue_src1_bypass_l1 == src1_cdb_bypass_l1[issue_idx] &&
              issue_src2_bypass == src2_cdb_bypass[issue_idx] &&
              issue_src2_bypass_l1 == src2_cdb_bypass_l1[issue_idx]);
      // Case equality permits an unknown resident value when CDB supplies the
      // operand. Check only grouped selection; the indexed mode is identical.
      if (CAPTURE_PRIMARY_EFFECTIVE_OPERANDS) begin
        p_issue_resident_values_match_index :
        assert (issue_src1_resident === src1_resident[issue_idx] &&
                issue_src2_resident === src2_resident[issue_idx]);
      end
    end
    if (CAPTURE_PRIMARY_EFFECTIVE_OPERANDS
`ifndef FORMAL
        && !$isunknown(entry_ready)
`endif
        ) begin
      p_issue_idx_matches_scan : assert (issue_idx == issue_idx_scan);
    end
  end
`endif

  // --- Head-wait diagnostic observation ---
  // Scan for an entry whose rob_tag matches the query tag. At most one entry
  // can match by construction (each in-flight rob_tag is unique).
  logic [DEPTH-1:0] head_query_match;
  always_comb begin
    for (int i = 0; i < DEPTH; i++) begin
      head_query_match[i] = rs_valid[i] && (rs_rob_tag[i] == i_head_query_tag);
    end
  end
  assign o_head_query_in_rs = |head_query_match;
  assign o_head_query_rs_ready = |(head_query_match & entry_ready_unranked);
  assign o_head_query_in_stage2 = (stage2_valid && (stage2_rob_tag == i_head_query_tag)) ||
      stage2b_head_query_match;

  // --- Stage 2 control ---
  // Full flushes squash every valid packet; partial flushes squash younger ones.
  assign stage2_should_flush = stage2_valid && (i_flush_all || (i_flush_en && should_flush_entry(
      stage2_rob_tag, i_flush_tag, i_rob_head_tag
  )));

  // Stage2 content consumed by downstream FU this cycle (one-shot pulse).
  assign stage2_accept = stage2_valid && fu_ready && !stage2_should_flush;

  // RS may load stage2 when it is empty or being consumed this cycle.
  assign can_issue_to_stage2 = !stage2_valid || stage2_accept;

  // Loading stage2 requires fu_ready; this register does not decouple
  // issue from downstream readiness. Block refills during any flush because
  // the ready scan still sees the pre-flush valid bits.
  assign issue_fire = any_ready && fu_ready && can_issue_to_stage2 && !i_flush_all && !i_flush_en;

  // Duplicate the stage2 tag for branch checkpoint and age compares.
  generate
    if (BRANCH_PREDICATE_TAG_ANCHOR) begin : gen_branch_predicate_tag_anchor
      (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
      logic [ReorderBufferTagWidth-1:0] stage2_branch_predicate_tag;

      always_ff @(posedge i_clk) begin
        // Loads only on issue_fire outside reset. stage2_rob_tag loads on
        // every fu_ready cycle; both take primary_issue_tag at each issue
        // and neither changes while stage 2 holds a packet without
        // fu_ready, so they agree whenever stage2_valid is set.
        if (i_rst_n && issue_fire) stage2_branch_predicate_tag <= primary_issue_tag;
      end

      assign o_branch_predicate_tag = stage2_branch_predicate_tag;

`ifndef SYNTHESIS
`ifndef FORMAL
      // Neither tag has a reset, and stage2_rob_tag also loads on idle
      // fu_ready cycles, so compare only while stage2_valid is set.
      always_ff @(posedge i_clk) begin
        if (reset_seen_q && i_rst_n && stage2_valid) begin
          assert (stage2_branch_predicate_tag == stage2_rob_tag)
          else $error("reservation_station: branch predicate tag twin differs from stage2_rob_tag");
        end
      end
`endif
`endif
    end else begin : gen_no_branch_predicate_tag_anchor
      assign o_branch_predicate_tag = stage2_rob_tag;
    end
  endgenerate

  // ===========================================================================
  // Tag-indexed branch payload (INT only): pc, link_addr, predicted_target
  // ===========================================================================
  // Store branch PC, link and predicted target by ROB tag for port 0's
  // recovery and JALR target checks. JALR's CDB link result travels in imm.
  // Both dispatch slots write; a duplicate stage2 tag supplies the read
  // address for fanout. A valid stage2 packet reads only its own dispatch's
  // row: completion is required before tag reuse, and flush clears stage2
  // on the same edge. Other stations and port 1 do not use these fields.
  generate
    if (TAG_INDEXED_BRANCH_PAYLOAD) begin : gen_tag_indexed_branch_payload
      localparam int unsigned BranchPayloadWidth = 3 * XLEN;

      (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
      logic [ReorderBufferTagWidth-1:0] stage2_branch_payload_tag;

      always_ff @(posedge i_clk) begin
        // Loads only on issue_fire outside reset, so it equals
        // stage2_rob_tag whenever stage2_valid is set (see the predicate tag
        // copy above).
        if (i_rst_n && issue_fire) stage2_branch_payload_tag <= primary_issue_tag;
      end

      logic [BranchPayloadWidth-1:0] branch_payload_rd_data;
      mwp_dist_ram #(
          .ADDR_WIDTH     (ReorderBufferTagWidth),
          .DATA_WIDTH     (BranchPayloadWidth),
          .NUM_WRITE_PORTS(2)
      ) u_branch_payload_ram (
          .i_clk,
          .i_write_enable({dispatch_fire_2, dispatch_fire}),
          .i_write_address({dispatch_rob_tag_2, dispatch_rob_tag}),
          .i_read_address(stage2_branch_payload_tag),
          .i_write_data({
            i_dispatch_2.pc,
            i_dispatch_2.link_addr,
            i_dispatch_2.predicted_target,
            i_dispatch.pc,
            i_dispatch.link_addr,
            i_dispatch.predicted_target
          }),
          .o_read_data(branch_payload_rd_data)
      );

      assign o_issue.pc = branch_payload_rd_data[3*XLEN-1:2*XLEN];
      assign o_issue.link_addr = branch_payload_rd_data[2*XLEN-1:XLEN];
      assign o_issue.predicted_target = branch_payload_rd_data[XLEN-1:0];

`ifndef SYNTHESIS
      // Formal requires dispatch tags to be distinct from live tags in resident
      // entries and stage2. Simulation permits identical payload rewrites to
      // live rows and requires two slots naming one tag to agree.
      // Flush cycles are exempt; the core does not dispatch then and killed
      // entries leave on that edge.
      function automatic logic branch_payload_tag_live(input logic [ReorderBufferTagWidth-1:0] tag);
        branch_payload_tag_live = stage2_valid && (stage2_rob_tag == tag);
        for (int i = 0; i < DEPTH; i++) begin
          if (rs_valid[i] && (rs_rob_tag[i] == tag)) branch_payload_tag_live = 1'b1;
        end
      endfunction
      wire [BranchPayloadWidth-1:0] branch_payload_wr_data_1 = {
        i_dispatch.pc, i_dispatch.link_addr, i_dispatch.predicted_target
      };
      wire [BranchPayloadWidth-1:0] branch_payload_wr_data_2 = {
        i_dispatch_2.pc, i_dispatch_2.link_addr, i_dispatch_2.predicted_target
      };
`ifdef FORMAL
      // The standalone model assumes tag uniqueness; the wrapper contains the
      // allocator and asserts the same requirements.
      if (FORMAL_STANDALONE_ENV) begin : gen_assume_branch_payload_ownership
        always_comb begin
          if (dispatch_fire && !i_flush_all && !i_flush_en) begin
            assume (!branch_payload_tag_live(dispatch_rob_tag));
          end
          if (dispatch_fire_2 && !i_flush_all && !i_flush_en) begin
            assume (!branch_payload_tag_live(dispatch_rob_tag_2));
          end
          if (dispatch_fire && dispatch_fire_2) assume (dispatch_rob_tag != dispatch_rob_tag_2);
        end
      end else begin : gen_assert_branch_payload_ownership
        // Check live entries only after reset clears rs_valid and stage2_valid.
        always_comb begin
          if (i_rst_n && dispatch_fire && !i_flush_all && !i_flush_en) begin
            p_branch_payload_slot1_tag_not_live :
            assert (!branch_payload_tag_live(dispatch_rob_tag));
          end
          if (i_rst_n && dispatch_fire_2 && !i_flush_all && !i_flush_en) begin
            p_branch_payload_slot2_tag_not_live :
            assert (!branch_payload_tag_live(dispatch_rob_tag_2));
          end
          if (i_rst_n && dispatch_fire && dispatch_fire_2) begin
            p_branch_payload_slot_tags_distinct : assert (dispatch_rob_tag != dispatch_rob_tag_2);
          end
        end
      end
`else
      // Simulation shadow of the RAM, written in the RAM's port order (slot 2
      // wins a same-tag collision, like the live-value table).
      logic [BranchPayloadWidth-1:0] branch_payload_shadow[2**ReorderBufferTagWidth];
      always_ff @(posedge i_clk) begin
        if (dispatch_fire) branch_payload_shadow[dispatch_rob_tag] <= branch_payload_wr_data_1;
        if (dispatch_fire_2) branch_payload_shadow[dispatch_rob_tag_2] <= branch_payload_wr_data_2;
      end
      always_ff @(posedge i_clk) begin
        if (reset_seen_q && i_rst_n && !i_flush_all && !i_flush_en) begin
          if (dispatch_fire && branch_payload_tag_live(dispatch_rob_tag)) begin
            assert (branch_payload_shadow[dispatch_rob_tag] == branch_payload_wr_data_1)
            else
              $error(
                  "reservation_station: slot-1 dispatch changed live payload for ROB tag %0d",
                  dispatch_rob_tag
              );
          end
          if (dispatch_fire_2 && branch_payload_tag_live(dispatch_rob_tag_2)) begin
            assert (branch_payload_shadow[dispatch_rob_tag_2] == branch_payload_wr_data_2)
            else
              $error(
                  "reservation_station: slot-2 dispatch changed live payload for ROB tag %0d",
                  dispatch_rob_tag_2
              );
          end
          if (dispatch_fire && dispatch_fire_2 && (dispatch_rob_tag == dispatch_rob_tag_2)) begin
            assert (branch_payload_wr_data_1 == branch_payload_wr_data_2)
            else
              $error(
                  "reservation_station: both slots dispatch ROB tag %0d with different rows",
                  dispatch_rob_tag
              );
          end
        end
        if (reset_seen_q && i_rst_n && stage2_valid) begin
          assert (stage2_branch_payload_tag == stage2_rob_tag)
          else $error("reservation_station: branch payload tag twin differs from stage2_rob_tag");
        end
      end

      // Carry each packet's branch words through a separate simulation copy.
      // The tag-indexed RAM must return those same words in stage2.
      logic [BranchPayloadWidth-1:0] branch_payload_entry_shadow  [DEPTH];
      logic [BranchPayloadWidth-1:0] branch_payload_stage2_shadow;
      always_ff @(posedge i_clk) begin
        if (dispatch_fire) branch_payload_entry_shadow[free_idx] <= branch_payload_wr_data_1;
        if (dispatch_fire_2) branch_payload_entry_shadow[alloc_idx_2] <= branch_payload_wr_data_2;
        if (i_rst_n && issue_fire) begin
          branch_payload_stage2_shadow <= branch_payload_entry_shadow[issue_idx];
        end
      end
      always_ff @(posedge i_clk) begin
        if (reset_seen_q && i_rst_n && stage2_valid) begin
          assert (branch_payload_rd_data == branch_payload_stage2_shadow)
          else
            $error(
                "reservation_station: side RAM row for ROB tag %0d differs from the stage2 packet",
                stage2_rob_tag
            );
        end
      end
`endif
`endif
    end else begin : gen_no_tag_indexed_branch_payload
      assign o_issue.pc = '0;
      assign o_issue.link_addr = '0;
      assign o_issue.predicted_target = '0;
    end
  endgenerate

  // --- Issue-width performance event ---
  // Port 0 fires with at least two ready entries. x & (x-1) clears the lowest
  // set bit, so a nonzero result means at least two were set. Register for
  // counter timing; port-1 issue is not subtracted.
  logic perf_two_ready_one_issued_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      perf_two_ready_one_issued_q <= 1'b0;
    end else begin
      perf_two_ready_one_issued_q <=
          issue_fire && |(entry_ready_unranked & (entry_ready_unranked - 1'b1));
    end
  end
  assign o_perf_two_ready_one_issued = perf_two_ready_one_issued_q;

  function automatic logic [ValW-1:0] repair_value_for_sel(input logic [2:0] sel);
    begin
      case (sel)
        3'd1: repair_value_for_sel = i_repair_value_1;
        3'd2: repair_value_for_sel = i_repair_value_2;
        3'd3: repair_value_for_sel = i_repair_value_3;
        3'd4: repair_value_for_sel = i_repair_value_4;
        3'd5: repair_value_for_sel = i_repair_value_5;
        3'd6: repair_value_for_sel = i_repair_value_6;
        default: repair_value_for_sel = '0;
      endcase
    end
  endfunction

  // --- Current issue payload peek ---
  // The generic RS reads this from stage2.
  assign o_next_issue_valid = stage2_valid;
  assign o_next_issue_is_sc = stage2_valid && stage2_is_sc;
  assign o_next_issue_needs_lq = stage2_valid && stage2_mem_needs_lq;

  // Expose the selected tag and mem_needs_lq while loading stage2 so the
  // LQ can register its address-update match before downstream issue.
  if (PREISSUE_VALID_COFACTOR) begin : gen_preissue_cofactor
    // Use four merged-lane-valid combinations, or eight combinations of raw
    // lane occupancy and early-load eligibility for MEM_RS.
    localparam int NumCandidates = PREISSUE_RAW_WAKEUP ? 8 : 4;
    logic [ReorderBufferTagWidth-1:0] candidate_tag[NumCandidates];
    logic [DEPTH-1:0] candidate_ready[NumCandidates];
    for (genvar valids = 0; valids < NumCandidates; valids++) begin : gen_candidate
      localparam bit Valid0 = PREISSUE_RAW_WAKEUP ?
          (((valids & 1) != 0) || ((valids & 4) != 0)) : ((valids & 1) != 0);
      localparam bit Valid1 = PREISSUE_RAW_WAKEUP ?
          (((valids & 2) != 0) || (((valids & 1) != 0) && ((valids & 4) != 0))) :
          ((valids & 2) != 0);
      wire [ReorderBufferTagWidth-1:0] tag0 = PREISSUE_RAW_WAKEUP ?
          (((valids & 1) != 0) ?
           i_pre_issue_raw_tags[0 +: ReorderBufferTagWidth] :
           i_pre_issue_raw_tags[2*ReorderBufferTagWidth +: ReorderBufferTagWidth]) :
          issue_cdb_tag;
      wire [ReorderBufferTagWidth-1:0] tag1 = PREISSUE_RAW_WAKEUP ?
          ((((valids & 1) != 0) && ((valids & 2) == 0)) ?
           i_pre_issue_raw_tags[2*ReorderBufferTagWidth +: ReorderBufferTagWidth] :
           i_pre_issue_raw_tags[ReorderBufferTagWidth +: ReorderBufferTagWidth]) :
          issue_cdb_2_tag;
      logic [DEPTH-1:0] ready;
      logic [$clog2(DEPTH)-1:0] index;
      logic found;
      always_comb begin
        for (int entry = 0; entry < DEPTH; entry++) begin
          ready[entry] = rs_valid[entry] &&
              (rs_src1_ready[entry] || (src1_repair_sel[entry] != 3'd0) ||
               src1_b2b_0[entry] || src1_b2b_1[entry] ||
               (Valid0 && !rs_src1_ready[entry] && !src1_cdb_pend[entry] &&
                (ISSUE_CDB_TAG_SHADOW ? rs_src1_issue_tag[entry] : rs_src1_tag[entry]) ==
                    tag0) ||
               (LANE1_ISSUE_BYPASS && Valid1 &&
                !rs_src1_ready[entry] && !src1_cdb_pend[entry] &&
                (ISSUE_CDB_TAG_SHADOW ? rs_src1_issue_tag[entry] : rs_src1_tag[entry]) ==
                    tag1)) &&
              (rs_src2_ready[entry] || (src2_repair_sel[entry] != 3'd0) ||
               src2_b2b_0[entry] || src2_b2b_1[entry] ||
               (Valid0 && !rs_src2_ready[entry] && !src2_cdb_pend[entry] &&
                (ISSUE_CDB_TAG_SHADOW ? rs_src2_issue_tag[entry] : rs_src2_tag[entry]) ==
                    tag0) ||
               (LANE1_ISSUE_BYPASS && Valid1 &&
                !rs_src2_ready[entry] && !src2_cdb_pend[entry] &&
                (ISSUE_CDB_TAG_SHADOW ? rs_src2_issue_tag[entry] : rs_src2_tag[entry]) ==
                    tag1)) &&
              (rs_src3_ready[entry] || (src3_repair_sel[entry] != 3'd0) ||
               (HAS_SRC3 && Valid0 && !rs_src3_ready[entry] && !src3_cdb_pend[entry] &&
                rs_src3_tag[entry] == tag0) ||
               (HAS_SRC3 && LANE1_ISSUE_BYPASS && Valid1 &&
                !rs_src3_ready[entry] && !src3_cdb_pend[entry] &&
                rs_src3_tag[entry] == tag1));
        end
        ready = select_lowest_ready(ready);
        index = '0;
        found = 1'b0;
        for (int entry = 0; entry < DEPTH; entry++) begin
          if (ONEHOT_INDEX_ISSUE) begin
            index |= $clog2(DEPTH)'(entry) & {$clog2(DEPTH){ready[entry]}};
            found |= ready[entry];
          end else if (ready[entry] && !found) begin
            index = $clog2(DEPTH)'(entry);
            found = 1'b1;
          end
        end
      end
      assign candidate_ready[valids] = ready;
      if (PREISSUE_READY_EXPORT) begin : gen_tag
        // The LQ matches through the exported ready vectors, so this tag
        // feeds only the look-ahead tag outputs and their checks.
        assign candidate_tag[valids] = rs_rob_tag[index];
      end else begin : gen_tag
        (* keep = "true" *) logic [ReorderBufferTagWidth-1:0] kept_tag;
        assign kept_tag = rs_rob_tag[index];
        assign candidate_tag[valids] = kept_tag;
      end
      assign o_pre_issue_rob_tags[valids*ReorderBufferTagWidth +: ReorderBufferTagWidth] =
          candidate_tag[valids];
    end
    if (PREISSUE_READY_EXPORT) begin : gen_ready_export
      // Keep each exported ready vector separate for the LQ's per-entry selection.
      (* keep = "true" *) logic [DEPTH-1:0] export_ready[NumCandidates];
      for (genvar c = 0; c < NumCandidates; c++) begin : gen_export
        // The early-load token fills only an empty lane. With both lanes valid,
        // candidates 7 and 3 therefore have identical tags and ready vectors.
        localparam int Source = (PREISSUE_RAW_WAKEUP && (c == 7)) ? 3 : c;
        assign export_ready[c] = candidate_ready[Source];
        assign o_pre_issue_ready[c*DEPTH+:DEPTH] = export_ready[c];
      end
      for (genvar e = 0; e < DEPTH; e++) begin : gen_export_tag
        assign o_pre_issue_entry_tags[e*ReorderBufferTagWidth +: ReorderBufferTagWidth] =
            rs_rob_tag[e];
      end
`ifdef RS_PRETAG_LOCAL_PROOF
      // Each candidate's lowest ready entry supplies its tag; no ready entry
      // selects zero. The chosen candidate must match issue_idx and any_ready.
      logic [$clog2(DEPTH)-1:0] f_first[NumCandidates];
      always_comb begin
        for (int c = 0; c < NumCandidates; c++) begin
          f_first[c] = '0;
          for (int entry = DEPTH - 1; entry >= 0; entry--) begin
            if (o_pre_issue_ready[c*DEPTH+entry]) f_first[c] = $clog2(DEPTH)'(entry);
          end
        end
      end
      for (genvar c = 0; c < NumCandidates; c++) begin : gen_f_candidate
        always_comb begin
          if (ONEHOT_INDEX_ISSUE)
          assert ($onehot0(o_pre_issue_ready[c*DEPTH+:DEPTH]));
          assert (o_pre_issue_entry_tags[f_first[c]*ReorderBufferTagWidth +:
                                         ReorderBufferTagWidth] ==
                  o_pre_issue_rob_tags[c*ReorderBufferTagWidth +: ReorderBufferTagWidth]);
        end
      end
      always_comb begin
        assert (f_first[o_pre_issue_sel] == issue_idx);
        assert ((|o_pre_issue_ready[o_pre_issue_sel*DEPTH+:DEPTH]) == any_ready);
`ifdef RS_PRETAG_READY_VECTOR_PROOF
        assert (o_pre_issue_ready[o_pre_issue_sel*DEPTH+:DEPTH] == entry_ready);
`endif
      end
`endif
    end else begin : gen_no_ready_export
      assign o_pre_issue_ready = '0;
      assign o_pre_issue_entry_tags = '0;
    end
    if (PREISSUE_RAW_WAKEUP) begin : gen_raw_select
      assign o_pre_issue_sel = i_pre_issue_raw_valid;
      wire [ReorderBufferTagWidth-1:0] low_tag = i_pre_issue_raw_valid[1] ?
          (i_pre_issue_raw_valid[0] ? candidate_tag[3] : candidate_tag[2]) :
          (i_pre_issue_raw_valid[0] ? candidate_tag[1] : candidate_tag[0]);
      wire [ReorderBufferTagWidth-1:0] high_tag = i_pre_issue_raw_valid[1] ?
          (i_pre_issue_raw_valid[0] ? candidate_tag[7] : candidate_tag[6]) :
          (i_pre_issue_raw_valid[0] ? candidate_tag[5] : candidate_tag[4]);
      assign o_pre_issue_rob_tag = i_pre_issue_raw_valid[2] ? high_tag : low_tag;
    end else begin : gen_merged_select
      assign o_pre_issue_sel = {issue_cdb_2_valid, issue_cdb_valid};
      assign o_pre_issue_rob_tag = issue_cdb_2_valid ?
          (issue_cdb_valid ? candidate_tag[3] : candidate_tag[2]) :
          (issue_cdb_valid ? candidate_tag[1] : candidate_tag[0]);
    end
  end else begin : gen_preissue_direct
    assign o_pre_issue_rob_tag = rs_rob_tag[issue_idx];
    assign o_pre_issue_rob_tags = {(PREISSUE_RAW_WAKEUP ? 8 : 4) {o_pre_issue_rob_tag}};
    assign o_pre_issue_sel = '0;
    assign o_pre_issue_ready = '0;
    assign o_pre_issue_entry_tags = '0;
  end
`ifdef RS_PRETAG_LOCAL_PROOF
  always_comb assert (o_pre_issue_rob_tag == rs_rob_tag[issue_idx]);
`endif
`ifndef SYNTHESIS
  always @(posedge i_clk) begin
    if (
`ifndef FORMAL
        reset_seen_q &&
`endif
        i_rst_n && any_ready) assert (o_pre_issue_rob_tag == rs_rob_tag[issue_idx]);
  end
`endif
  if (PREISSUE_VALID_COFACTOR) begin : gen_preissue_load_class
    // Read the load class directly from the winning ready entry, alongside
    // the payload address encoder. Both dispatch slots write the same bit as
    // the payload RAM, with slot 2 winning a simultaneous write to one row.
    wire [PayloadDepth-1:0] select_load;
    wire needs_lq;
    for (genvar entry = 0; entry < int'(PayloadDepth); entry++) begin : gen_select
      if ((entry == 0) || (ONEHOT_INDEX_ISSUE && entry < DEPTH)) begin : gen_onehot
        assign select_load[entry] = entry_ready[entry];
      end else if (entry < int'(DEPTH)) begin : gen_entry
        assign select_load[entry] = entry_ready[entry] && !(|entry_ready[entry-1:0]);
      end else begin : gen_padding
        assign select_load[entry] = 1'b0;
      end
    end
    coherent_rs_payload_store #(
        .ADDR_WIDTH($clog2(DEPTH)),
        .DATA_WIDTH(1)
    ) load_class (
        .i_clk,
        .i_write_enable({dispatch_fire_2, dispatch_fire}),
        .i_write_address({alloc_idx_2, free_idx}),
        .i_write_data({dispatch_mem_needs_lq_2, dispatch_mem_needs_lq}),
        .i_read_onehot(select_load),
        .o_read_data(needs_lq)
    );
    assign o_pre_issue_needs_lq = issue_fire && needs_lq;
`ifndef SYNTHESIS
`ifndef FORMAL
    always @(posedge i_clk) begin
      if (reset_seen_q && i_rst_n && issue_fire)
        assert (needs_lq == pl_mem_needs_lq);
    end
`endif
`endif
  end else begin : gen_preissue_load_class_indexed
    assign o_pre_issue_needs_lq = issue_fire && pl_mem_needs_lq;
  end

  // --- Issue port assignment ---
  // Payload is driven continuously; valid requires stage2_valid and FU ready.
  // Output valid omits flush for timing. A squashed packet can still issue,
  // so its consumers must discard it:
  //   - LQ/SQ full flush ignores the update. Partial flush clears the matching
  //     entry on the same edge, making any address write unobservable.
  //   - FU shims and CDB adapters discard flushed results; the arbiter also
  //     drops them on full flush.
  //   - dmmu registers memory issues and must apply its iss_killed age check
  //     so a delayed fault or address cannot reach a reused ROB tag.
  // A flushed stage2 packet is not accepted internally and is cleared at the edge.
  assign o_issue.valid = stage2_valid && fu_ready;
  assign o_issue.rob_tag = stage2_rob_tag;
  assign o_issue.op = stage2_op;
  // Effective operand capture stores final src1/src2 values. Otherwise,
  // a three-way CDB mux follows stage2.
  generate
    if (CAPTURE_PRIMARY_EFFECTIVE_OPERANDS) begin : gen_primary_effective_operand_outputs
      assign o_issue.src1_value = stage2_src1_value;
      assign o_issue.src2_value = stage2_src2_value;
      // FWD_WAKE is off in this form; its src1/src2 masks stay zero.
      logic unused_fwd_masks;
      assign unused_fwd_masks = ^{stage2_src1_fwd_mask, stage2_src2_fwd_mask};
    end else begin : gen_primary_legacy_operand_outputs
      // Select the CDB value captured at issue. Keep the expressions on the
      // ports and replicate mask bits for fanout.
      assign o_issue.src1_value =
          (stage2_src1_value & ~stage2_src1_bypass_mask & ~stage2_src1_bypass_mask_l1 &
           ~stage2_src1_fwd_mask) |
          (stage2_cdb_value & stage2_src1_bypass_mask) |
          (stage2_cdb_value_l1 & stage2_src1_bypass_mask_l1) |
          (stage2_fwd_value & stage2_src1_fwd_mask);
      assign o_issue.src2_value =
          (stage2_src2_value & ~stage2_src2_bypass_mask & ~stage2_src2_bypass_mask_l1 &
           ~stage2_src2_fwd_mask) |
          (stage2_cdb_value & stage2_src2_bypass_mask) |
          (stage2_cdb_value_l1 & stage2_src2_bypass_mask_l1) |
          (stage2_fwd_value & stage2_src2_fwd_mask);
    end
  endgenerate
  assign o_issue.src3_value = HAS_SRC3 ?
      ((stage2_src3_value & ~stage2_src3_bypass_mask & ~stage2_src3_bypass_mask_l1 &
        ~stage2_src3_fwd_mask) |
       (stage2_cdb_value & stage2_src3_bypass_mask) |
       (stage2_cdb_value_l1 & stage2_src3_bypass_mask_l1) |
       (stage2_fwd_value & stage2_src3_fwd_mask)) : '0;
  // The forwarded result is live the cycle after the issue edge; a packet
  // held longer reads its captured copy.
  assign stage2_fwd_value = ValW'(stage2_fwd_first_q ? i_fwd_value : stage2_fwd_value_q);
  assign o_issue.imm = stage2_imm;
  assign o_issue.jalr_imm = stage2_jalr_imm;
  assign o_issue.use_imm = stage2_use_imm;
  assign o_issue.rm = stage2_rm;
  assign o_issue.predicted_taken = stage2_predicted_taken;
  assign o_issue.predicted_target_ok = stage2_predicted_target_ok;
  assign o_issue.is_compressed = stage2_is_compressed;
  // predicted_target, pc and link_addr come from the tag-indexed side RAM
  // (gen_tag_indexed_branch_payload above), not from the payload RAM or stage2.
  assign o_issue.is_fp_mem = stage2_is_fp_mem;
  assign o_issue.mem_needs_lq = stage2_mem_needs_lq;
  assign o_issue.mem_needs_sq = stage2_mem_needs_sq;
  assign o_issue.mem_size = stage2_mem_size;
  assign o_issue.mem_signed = stage2_mem_signed;
  assign o_issue.csr_addr = stage2_csr_addr;
  assign o_issue.csr_imm = stage2_csr_imm;
  assign o_issue.has_checkpoint = stage2_has_checkpoint;
  assign o_issue.checkpoint_id = stage2_checkpoint_id;
  assign o_issue.is_call = stage2_is_call;
  assign o_issue.is_return = stage2_is_return;
  assign o_issue.is_branch_class = stage2_is_branch_class;
  assign o_issue.is_jal = stage2_is_jal;
  assign o_issue.is_jalr = stage2_is_jalr;
  assign o_issue_is_jalr = stage2_is_jalr;
`ifdef FROST_RVY
  // Decode the extra address cycle at dispatch. Both issue ports
  // select this bit in parallel with the opcode, so producer admission
  // need not wait for a range check on the winning operation.
  // Read three rows per LUT, then OR the six groups for a 16-row
  // station. Pad the last group with zeros for any depth.
  localparam int unsigned AddressGroups = (DEPTH + 2) / 3;
  logic [DEPTH-1:0] address_row;
  if (PredecodeAddress) begin : gen_address_rows
    // Use the same write condition and data choice as the opcode.
    for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_row
      logic prepare = 1'b0;
      always_ff @(posedge i_clk) begin
        if (PrefillPayload) begin
          if (!rs_valid[entry])
            prepare <= payload_first[entry] ? needs_address(dispatch_op) :
                needs_address(dispatch_op_2);
        end else if (dispatch_fire_2 && alloc_idx_2 == $clog2(DEPTH)'(entry))
          prepare <= needs_address(dispatch_op_2);
        else if (dispatch_fire && free_idx == $clog2(DEPTH)'(entry))
          prepare <= needs_address(dispatch_op);
      end
      assign address_row[entry] = prepare;
    end
    if (AGE_BRANCH_SCHED) begin : gen_prepared_pick
      // Read the bit with each of the four prepared picks and choose on the
      // live CDB valids last, so it does not wait for the loaded live mask.
      // The old mask adds row zero only when the prepared valid bit is clear, which also
      // prevents issue.
      (* keep = "true" *) logic [3:0] prepare_choice;
      for (genvar valids = 0; valids < 4; valids++) begin : gen_valid_choice
        wire [3*AddressGroups-1:0] hits =
            (3*AddressGroups)'(address_row & age_p0_oh_choice[valids]);
        (* keep = "true" *) logic [AddressGroups-1:0] group_hit;
        for (genvar g = 0; g < AddressGroups; g++) begin : gen_group
          assign group_hit[g] = |hits[3*g+:3];
        end
        assign prepare_choice[valids] = |group_hit;
      end
      assign prepare_next[0] = issue_fire && prepare_choice[issue_valid_case];
    end else begin : gen_live_pick
      assign prepare_next[0] = issue_fire && |(address_row & primary_issue_onehot[DEPTH-1:0]);
    end
  end else begin : gen_address_decode
    assign address_row = '0;
    assign prepare_next[0] = issue_fire && needs_address(pl_op_bits);
  end
  if (TRACK_INT_WRITEBACK_HINT) begin : gen_prepare_addr
    always_ff @(posedge i_clk) begin
      prepare_addr <= i_rst_n && prepare_next[0];
    end
  end else begin : gen_no_prepare_addr
    // Non-integer stations have no preparation cycle, even before reset.
    assign prepare_addr = 1'b0;
  end
  assign o_issue_staged = stage2_valid && !prepare_addr;
  assign o_issue_2_staged = stage2b_valid && !prepare_addr_2;
`else
  assign o_issue_staged = stage2_valid;
  assign o_issue_2_staged = stage2b_valid;
`endif
  assign o_issue.branch_op = stage2_branch_op;

  assign o_issue_writes_cdb_hint = stage2_writes_cdb_hint;

  // ===========================================================================
  // Second Issue Port (DUAL_ISSUE): select, payload copy, stage2b, o_issue_2
  // ===========================================================================
  generate
    if (DUAL_ISSUE) begin : gen_issue2
      // Port 1 excludes port 0's pick even when port 0 is blocked. With
      // AGE_BRANCH_SCHED, the shared age-branch selector supplies port 1's
      // oldest other ready nonbranch across the whole station. Without
      // AGE_BRANCH_SCHED, if the window contains any ready entry its lowest
      // is also the global lowest; otherwise port 1 stays idle. With
      // B2B_WAKEUP and !B2B_PORT1, port 1 picks from readiness without the
      // back-to-back lanes and excludes port 0's lane-inclusive pick
      // (LOWER_READY). With B2B_PORT1, port 1 includes both lanes.
      localparam int unsigned Issue2Window =
          (ISSUE2_WINDOW == 0 || ISSUE2_WINDOW > DEPTH) ? DEPTH : ISSUE2_WINDOW;
      logic [$clog2(Issue2Window)-1:0] issue_idx_2_window;
      (* max_fanout = 48 *) logic [Issue2Window-1:0] issue_sel_2_window;
      // The second source and the opcode read the same prepared row.
      // Give each 32-bit slice its own final four-way selection. In the
      // capability station the 26-bit tail can also drive the opcode.
      localparam int unsigned GrantBits = 32;
      localparam int unsigned GrantSlices = (ValW + GrantBits - 1) / GrantBits;
      logic [Issue2Window-1:0] src2_grant[GrantSlices];
      logic coherent_issue2_use_imm;
      logic [ReorderBufferTagWidth-1:0] coherent_issue2_rob_tag;
      logic coherent_issue2_writes_cdb_hint;
      logic [3:0] coherent_issue2_b2b_lo;
      logic [3:0] coherent_issue2_b2b_hi;
      logic coherent_shift_uses_imm;
      if (PREPARE_ISSUE_CONTROLS) begin : gen_coherent_second_selector
        wire [1:0] live_case = {issue_cdb_2_valid, issue_cdb_valid};
        (* keep = "true" *) logic [Issue2Window-1:0] ready_choice[4];
        (* keep = "true" *) logic [Issue2Window-1:0] lower_choice[4];
        (* keep = "true" *) logic [3:0] valid_choice;
        (* keep = "true" *) logic [3:0] use_imm_choice;
        (* keep = "true" *) logic [ReorderBufferTagWidth-1:0] tag_choice[4];
        (* keep = "true" *) logic [3:0] hint_choice;
        (* keep = "true" *) logic [$clog2(Issue2Window)-1:0] index_choice[4];
        (* keep = "true" *) logic [Issue2Window-1:0] onehot_choice[4];
        for (genvar valids = 0; valids < 4; valids++) begin : gen_valid_choice
          assign ready_choice[valids] = issue_ready_choice[valids][Issue2Window-1:0];
          assign lower_choice[valids] = issue_ready_choice_b2b[valids][Issue2Window-1:0];
          assign use_imm_choice[valids] = |(rs_use_imm[Issue2Window-1:0] & onehot_choice[valids]);
          // With Port1HintIsPresence the selected hint is the selector's
          // presence output, which is also zero when nothing is selected.
          assign hint_choice[valids] = Port1HintIsPresence ? valid_choice[valids] :
              |(rs_writes_cdb_hint[Issue2Window-1:0] & onehot_choice[valids]);
          always_comb begin
            tag_choice[valids] = '0;
            for (int entry = 0; entry < Issue2Window; entry++)
              tag_choice[valids] |= rs_rob_tag[entry] &
                  {ReorderBufferTagWidth{onehot_choice[valids][entry]}};
          end
          if (AGE_BRANCH_SCHED) begin : gen_age_p1_choice
            assign valid_choice[valids]  = age_p1_valid_choice[valids];
            assign index_choice[valids]  = $clog2(Issue2Window)'(age_p1_idx_choice[valids]);
            assign onehot_choice[valids] = age_p1_oh_choice[valids][Issue2Window-1:0];
          end else begin : gen_lowest_p1_choice
            coherent_rs_issue2_selector #(
                .DEPTH(Issue2Window),
                .LOWER_READY(B2B_WAKEUP && !B2B_PORT1)
            ) selector (
                .i_ready(ready_choice[valids]),
                .i_lower_ready(lower_choice[valids]),
                .i_branch_class(rs_is_branch_class[Issue2Window-1:0]),
                .o_issue_2_valid(valid_choice[valids]),
                .o_issue_2_idx(index_choice[valids]),
                .o_issue_2_onehot(onehot_choice[valids])
            );
          end
        end
        if (B2B_PORT1) begin : gen_coherent_issue2_b2b
          (* keep = "true" *) logic [3:0] issue2_b2b_choice[4];
          (* keep = "true" *) logic [3:0] shift_uses_imm_choice;
          // As on port 0, allow the two halves to share a driver. The
          // low half also selects the six shift-amount bits.
          (* keep = "true", max_fanout = 32 *) logic [3:0] b2b_lo;
          (* keep = "true", max_fanout = 32 *) logic [3:0] b2b_hi;
          for (genvar valids = 0; valids < 4; valids++) begin : gen_b2b_choice
            // Read three entries per group, then OR the groups, so the
            // selects settle no later than the operand they override.
            localparam int unsigned Groups = (Issue2Window + 2) / 3;
            (* keep = "true" *) logic [4:0] group_choice[Groups];
            logic [4:0] choice;
            for (genvar group = 0; group < Groups; group++) begin : gen_group
              always_comb begin
                group_choice[group] = '0;
                for (int i = 3 * group; i < 3 * group + 3 && i < Issue2Window; i++)
                  group_choice[group] |= {rs_shift_uses_imm[i], src2_b2b_1[i], src2_b2b_0[i],
                      src1_b2b_1[i], src1_b2b_0[i]} & {5{onehot_choice[valids][i]}};
              end
            end
            always_comb begin
              choice = '0;
              for (int group = 0; group < Groups; group++) choice |= group_choice[group];
            end
            assign {shift_uses_imm_choice[valids], issue2_b2b_choice[valids]} = choice;
          end
          assign b2b_lo = live_case[1] ?
              (live_case[0] ? issue2_b2b_choice[3] : issue2_b2b_choice[2]) :
              (live_case[0] ? issue2_b2b_choice[1] : issue2_b2b_choice[0]);
          assign b2b_hi = live_case[1] ?
              (live_case[0] ? issue2_b2b_choice[3] : issue2_b2b_choice[2]) :
              (live_case[0] ? issue2_b2b_choice[1] : issue2_b2b_choice[0]);
`ifndef SYNTHESIS
`ifndef FORMAL
          always @(posedge i_clk) begin
            if (reset_seen_q && i_rst_n && issue_fire_2) begin
              p_issue2_forward_halves_match : assert (b2b_lo === b2b_hi);
            end
          end
`endif
`endif
          assign coherent_issue2_b2b_lo  = b2b_lo;
          assign coherent_issue2_b2b_hi  = b2b_hi;
          assign coherent_shift_uses_imm = shift_uses_imm_choice[live_case];
        end else begin : gen_no_coherent_issue2_b2b
          assign coherent_issue2_b2b_lo  = '0;
          assign coherent_issue2_b2b_hi  = '0;
          assign coherent_shift_uses_imm = 1'b0;
        end
        assign coherent_issue2_use_imm = use_imm_choice[live_case];
        assign coherent_issue2_rob_tag = tag_choice[live_case];
        assign coherent_issue2_writes_cdb_hint = hint_choice[live_case];
        assign any_ready_2 = valid_choice[live_case];
        assign issue_idx_2_window = index_choice[live_case];
        assign issue_sel_2_window = onehot_choice[live_case];
        for (genvar slice = 0; slice < GrantSlices; slice++) begin : gen_src2_pick
`ifdef FROST_XILINX_PRIMS
          // Keep primitive outputs on a packed signal before assigning the array.
          wire [Issue2Window-1:0] grant;
          for (genvar row = 0; row < Issue2Window; row++) begin : gen_row
            // I5:I4 selects one of the four prepared grants on I3:I0.
            (* dont_touch = "true" *) LUT6 #(
                .INIT(64'hff00_f0f0_cccc_aaaa)
            ) u_pick (
                .I0(onehot_choice[0][row]),
                .I1(onehot_choice[1][row]),
                .I2(onehot_choice[2][row]),
                .I3(onehot_choice[3][row]),
                .I4(live_case[0]),
                .I5(live_case[1]),
                .O (grant[row])
            );
          end
          assign src2_grant[slice] = grant;
`else
          assign src2_grant[slice] = issue_sel_2_window;
`endif
`ifndef SYNTHESIS
`ifndef FORMAL
          always @(posedge i_clk) begin
            if (reset_seen_q && i_rst_n)
              p_src2_grant : assert (src2_grant[slice] === issue_sel_2_window);
          end
`endif
`endif
        end
`ifdef COHERENT_RS_CONTROL_LOCAL_PROOF
        logic f_valid;
        logic [$clog2(Issue2Window)-1:0] f_index;
        logic [Issue2Window-1:0] f_onehot;
        if (AGE_BRANCH_SCHED) begin : gen_formal_age_ref
          logic [AgeIdxWidth-1:0] f_age_idx;
          logic [DEPTH-1:0] f_age_oh;
          logic [DEPTH-1:0] f_age_p0_oh;
          logic f_age_p0_valid_unused;
          logic [AgeNumGroups*2-1:0] f_age_p0_pick_unused;
          logic [AgeGroupIdxWidth-1:0] f_age_p0_gidx_unused;
          // Compare the four prepared masks with a live-readiness instance
          // using separate branch and ALU ranks. formal/rs_age_branch_selector.sby
          // separately proves USE_POP1=1, FAST_VALID=1, PRE_SPLIT=0/1 against
          // the textbook golden reference under exhaustive transitivity.
          rs_age_branch_selector #(
              .DEPTH(DEPTH),
              .B2B_PORT1(B2B_PORT1),
              .USE_POP1(1'b1),
              .FAST_VALID(1'b1),
              .PRE_SPLIT(1'b1)
          ) formal_selector (
              .i_ready_p0(entry_ready_unranked),
              .i_ready_p1(entry_ready_port1),
              .i_r_br_pre(entry_ready_unranked & rs_is_branch_class),
              .i_r_alu0_pre(entry_ready_unranked & ~rs_is_branch_class),
              .i_branch_class(rs_is_branch_class),
              .i_age_tri(age_tri),
              .o_p0_oh(f_age_p0_oh),
              .o_p0_valid(f_age_p0_valid_unused),
              .o_p0_group_pick(f_age_p0_pick_unused),
              .o_p0_group_idx(f_age_p0_gidx_unused),
              .o_p1_valid(f_valid),
              .o_p1_idx(f_age_idx),
              .o_p1_oh(f_age_oh)
          );
          always_comb begin
            p_primary_grant_exact : assert (age_p0_oh_live == f_age_p0_oh);
          end
          assign f_index  = $clog2(Issue2Window)'(f_age_idx);
          assign f_onehot = f_age_oh[Issue2Window-1:0];
        end else begin : gen_formal_lowest_ref
          rs_issue2_selector #(
              .DEPTH(Issue2Window),
              .LOWER_READY(B2B_WAKEUP && !B2B_PORT1)
          ) formal_selector (
              .i_ready(entry_ready_port1[Issue2Window-1:0]),
              .i_lower_ready(entry_ready_unranked[Issue2Window-1:0]),
              .i_branch_class(rs_is_branch_class[Issue2Window-1:0]),
              .o_issue_2_valid(f_valid),
              .o_issue_2_idx(f_index),
              .o_issue_2_onehot(f_onehot)
          );
        end
`ifdef FORMAL
        always_comb begin
`elsif SYNTHESIS
        always_comb begin
`else
        always @(posedge i_clk) begin
`endif
          p_ready_choice_exact :
          assert (ready_choice[live_case] == entry_ready_port1[Issue2Window-1:0]);
          p_lower_choice_exact :
          assert (lower_choice[live_case] == entry_ready_unranked[Issue2Window-1:0]);
          p_issue_valid_exact : assert (any_ready_2 == f_valid);
          p_issue_index_exact : assert (issue_idx_2_window == f_index);
          p_issue_onehot_exact : assert (issue_sel_2_window == f_onehot);
        end
`endif
`ifndef SYNTHESIS
`ifndef FORMAL
        logic reference_valid;
        logic [$clog2(Issue2Window)-1:0] reference_index;
        logic [Issue2Window-1:0] reference_onehot;
        if (AGE_BRANCH_SCHED) begin : gen_sim_age_ref
          logic [AgeIdxWidth-1:0] ref_age_idx;
          logic [DEPTH-1:0] ref_age_oh;
          logic [DEPTH-1:0] ref_age_p0_oh;
          logic ref_age_p0_valid_unused;
          logic [AgeNumGroups*2-1:0] ref_age_p0_pick_unused;
          logic [AgeGroupIdxWidth-1:0] ref_age_p0_gidx_unused;
          rs_age_branch_selector #(
              .DEPTH(DEPTH),
              .B2B_PORT1(B2B_PORT1),
              .USE_POP1(1'b0),
              .FAST_VALID(1'b0),
              .PRE_SPLIT(1'b1)
          ) reference_selector (
              .i_ready_p0(entry_ready_unranked),
              .i_ready_p1(entry_ready_port1),
              .i_r_br_pre(entry_ready_unranked & rs_is_branch_class),
              .i_r_alu0_pre(entry_ready_unranked & ~rs_is_branch_class),
              .i_branch_class(rs_is_branch_class),
              .i_age_tri(age_tri),
              .o_p0_oh(ref_age_p0_oh),
              .o_p0_valid(ref_age_p0_valid_unused),
              .o_p0_group_pick(ref_age_p0_pick_unused),
              .o_p0_group_idx(ref_age_p0_gidx_unused),
              .o_p1_valid(reference_valid),
              .o_p1_idx(ref_age_idx),
              .o_p1_oh(ref_age_oh)
          );
          assign reference_index  = $clog2(Issue2Window)'(ref_age_idx);
          assign reference_onehot = ref_age_oh[Issue2Window-1:0];

          // Check branch priority and age against a selector that ranks
          // the two ready classes separately, without the CDB case mux.
          always @(posedge i_clk) begin
            if (reset_seen_q && !$isunknown(
                    {live_case, entry_ready_unranked, rs_is_branch_class, age_tri}
                ))
              p_primary_rank_exact : assert (age_p0_oh_live == ref_age_p0_oh);
          end
        end else begin : gen_sim_lowest_ref
          rs_issue2_selector #(
              .DEPTH(Issue2Window),
              .LOWER_READY(B2B_WAKEUP && !B2B_PORT1)
          ) reference_selector (
              .i_ready(entry_ready_port1[Issue2Window-1:0]),
              .i_lower_ready(entry_ready_unranked[Issue2Window-1:0]),
              .i_branch_class(rs_is_branch_class[Issue2Window-1:0]),
              .o_issue_2_valid(reference_valid),
              .o_issue_2_idx(reference_index),
              .o_issue_2_onehot(reference_onehot)
          );
        end
        always @(posedge i_clk) begin
`ifndef COHERENT_RS_CONTROL_LOCAL_PROOF
          p_ready_choice_exact :
          assert (ready_choice[live_case] == entry_ready_port1[Issue2Window-1:0]);
          p_lower_choice_exact :
          assert (lower_choice[live_case] == entry_ready_unranked[Issue2Window-1:0]);
`endif
          if (reset_seen_q && !$isunknown(
                  {live_case, entry_ready_port1[Issue2Window-1:0],
                   entry_ready_unranked[Issue2Window-1:0], rs_is_branch_class[Issue2Window-1:0],
                   age_tri}
              ))
            p_issue_selection_exact :
            assert (
              {any_ready_2, issue_idx_2_window, issue_sel_2_window} ===
              {reference_valid, reference_index, reference_onehot});
        end
`endif
`endif
      end else begin : gen_line_second_selector
        for (genvar slice = 0; slice < GrantSlices; slice++) begin : gen_src2_pick
          assign src2_grant[slice] = issue_sel_2_window;
        end
        assign coherent_issue2_use_imm = 1'b0;
        assign coherent_issue2_rob_tag = '0;
        assign coherent_issue2_writes_cdb_hint = 1'b0;
        assign coherent_issue2_b2b_lo = '0;
        assign coherent_issue2_b2b_hi = '0;
        assign coherent_shift_uses_imm = 1'b0;
        if (AGE_BRANCH_SCHED) begin : gen_age_p1_direct
          assign any_ready_2        = age_p1_valid_live;
          assign issue_idx_2_window = $clog2(Issue2Window)'(age_p1_idx_live);
          assign issue_sel_2_window = age_p1_oh_live[Issue2Window-1:0];
        end else begin : gen_lowest_p1_direct
          rs_issue2_selector #(
              .DEPTH(Issue2Window),
              .LOWER_READY(B2B_WAKEUP && !B2B_PORT1)
          ) u_issue2_selector (
              .i_ready         (entry_ready_port1[Issue2Window-1:0]),
              .i_lower_ready   (entry_ready_unranked[Issue2Window-1:0]),
              .i_branch_class  (rs_is_branch_class[Issue2Window-1:0]),
              .o_issue_2_valid (any_ready_2),
              .o_issue_2_idx   (issue_idx_2_window),
              .o_issue_2_onehot(issue_sel_2_window)
          );
        end
      end
      assign issue_idx_2 = $clog2(DEPTH)'(issue_idx_2_window);
      always_comb begin
        issue_sel_2 = '0;
        issue_sel_2[Issue2Window-1:0] = issue_sel_2_window;
      end

      always_comb begin
        issue_sel_2_ohread = '0;
        issue_sel_2_ohread[DEPTH-1:0] = issue_sel_2;
      end

      logic [PayloadWidth-1:0] payload_rd_data_b;
      if (PREPARE_ISSUE_CONTROLS) begin : gen_coherent_second_payload
        localparam int unsigned PayloadRows = 2 ** $clog2(DEPTH);
`ifdef FROST_RVY
        if (PrefillPayload) begin : gen_prefill_port
          localparam int unsigned OpWidth = riscv_pkg::InstrOpWidth;
          always_comb begin
            payload_rd_data_b = '0;
            for (int row = 0; row < Issue2Window; row++) begin
              payload_rd_data_b |= payload_row[row] & {
                {OpWidth{src2_grant[GrantSlices-1][row]}},
                {(PayloadWidth - OpWidth) {issue_sel_2[row]}}
              };
            end
          end
        end else begin : gen_accepted
`endif
          coherent_rs_payload_store #(
              .ADDR_WIDTH($clog2(DEPTH)),
              .DATA_WIDTH(PayloadWidth)
          ) payload_store (
              .i_clk,
              .i_write_enable({dispatch_fire_2, dispatch_fire}),
              .i_write_address({alloc_idx_2, free_idx}),
              .i_write_data({payload_wr_data_2, payload_wr_data}),
              .i_read_onehot(issue_sel_2_ohread),
              .o_read_data(payload_rd_data_b)
          );
`ifdef FROST_RVY
        end
`endif
`ifndef SYNTHESIS
`ifndef FORMAL
        logic [PayloadWidth-1:0] reference_payload;
        mwp_dist_ram_ohread #(
            .ADDR_WIDTH($clog2(DEPTH)),
            .DATA_WIDTH(PayloadWidth),
            .NUM_WRITE_PORTS(2)
        ) reference_store (
            .i_clk,
            .i_read_check_enable(reset_seen_q),
            .i_write_enable({dispatch_fire_2, dispatch_fire}),
            .i_write_address({alloc_idx_2, free_idx}),
            .i_read_address(issue_idx_2),
            .i_read_onehot(issue_sel_2_ohread),
            .i_write_data({payload_wr_data_2, payload_wr_data}),
            .o_read_data(reference_payload)
        );
        always @(posedge i_clk) begin
          if (reset_seen_q && i_rst_n && issue_fire_2) begin
            p_second_payload_mask : assert (issue_sel_2_ohread == (PayloadRows'(1) << issue_idx_2));
            p_second_payload_exact : assert (payload_rd_data_b == reference_payload);
          end
        end
`endif
`endif
      end else begin : gen_direct_second_payload
        // The second RAM copy shares dispatch writes and uses port 1's one-hot
        // winner for its LVT read.
        mwp_dist_ram_ohread #(
            .ADDR_WIDTH     ($clog2(DEPTH)),
            .DATA_WIDTH     (PayloadWidth),
            .NUM_WRITE_PORTS(2)
        ) u_payload_ram_2 (
            .i_clk,
`ifndef SYNTHESIS
`ifndef FORMAL
            .i_read_check_enable(reset_seen_q),
`endif
`endif
            .i_write_enable ({dispatch_fire_2, dispatch_fire}),
            .i_write_address({alloc_idx_2, free_idx}),
            .i_read_address (issue_idx_2),
            .i_read_onehot  (issue_sel_2_ohread),
            .i_write_data   ({payload_wr_data_2, payload_wr_data}),
            .o_read_data    (payload_rd_data_b)
        );

      end

      logic [riscv_pkg::InstrOpWidth-1:0] pl2_op_bits;
      logic [                   XLEN-1:0] pl2_imm;
      logic [                       11:0] pl2_jalr_imm;
      logic [                        2:0] pl2_rm;
      logic                               pl2_predicted_taken;
      logic                               pl2_predicted_target_ok;
      logic                               pl2_is_compressed;
      logic                               pl2_is_fp_mem;
      logic                               pl2_mem_needs_lq;
      logic                               pl2_mem_needs_sq;
      logic [                        1:0] pl2_mem_size_bits;
      logic                               pl2_mem_signed;
      logic [                       11:0] pl2_csr_addr;
      logic [                        4:0] pl2_csr_imm;
      logic                               pl2_has_checkpoint;
      logic [      CheckpointIdWidth-1:0] pl2_checkpoint_id;
      logic                               pl2_is_call;
      logic                               pl2_is_return;
      logic                               pl2_is_branch_class;
      logic                               pl2_is_jal;
      logic                               pl2_is_jalr;
      logic [                        2:0] pl2_branch_op_bits;

      assign {pl2_op_bits, pl2_imm, pl2_jalr_imm, pl2_rm, pl2_predicted_taken,
              pl2_predicted_target_ok, pl2_is_compressed,
              pl2_is_fp_mem, pl2_mem_needs_lq, pl2_mem_needs_sq,
              pl2_mem_size_bits, pl2_mem_signed,
              pl2_csr_addr, pl2_csr_imm,
              pl2_has_checkpoint, pl2_checkpoint_id, pl2_is_call, pl2_is_return,
              pl2_is_branch_class, pl2_is_jal, pl2_is_jalr, pl2_branch_op_bits} = payload_rd_data_b;

      // stage2b pipeline register bank. Its operand FFs capture the final
      // issue-time values (live CDB, resident, or repair); there is no
      // operand mux after these registers.
      logic [ReorderBufferTagWidth-1:0] stage2b_rob_tag;
      // Limit port-1 opcode fanout. Two-state initial values as for stage2_op.
      (* max_fanout = 48 *) riscv_pkg::instr_op_e stage2b_op = riscv_pkg::instr_op_e'(0);
      logic [ValW-1:0] stage2b_src1_value;
      logic [ValW-1:0] stage2b_src2_value;
      logic [ValW-1:0] stage2b_src3_value;
      logic [XLEN-1:0] stage2b_imm;
      logic [11:0] stage2b_jalr_imm;
      logic stage2b_use_imm;
      logic [5:0] stage2b_shift_amount;
      logic stage2b_writes_cdb_hint;
      logic [2:0] stage2b_rm;
      logic stage2b_predicted_taken;
      logic stage2b_predicted_target_ok;
      logic stage2b_is_compressed;
      logic stage2b_is_fp_mem;
      logic stage2b_mem_needs_lq;
      logic stage2b_mem_needs_sq;
      riscv_pkg::mem_size_e stage2b_mem_size;
      logic stage2b_mem_signed;
      logic [11:0] stage2b_csr_addr;
      logic [4:0] stage2b_csr_imm;
      logic stage2b_has_checkpoint;
      logic [CheckpointIdWidth-1:0] stage2b_checkpoint_id;
      logic stage2b_is_call;
      logic stage2b_is_return;
      logic stage2b_is_branch_class;
      logic stage2b_is_jal;
      logic stage2b_is_jalr;
      riscv_pkg::branch_taken_op_e stage2b_branch_op = riscv_pkg::branch_taken_op_e'(0);

      logic [ReorderBufferTagWidth-1:0] issue2_rob_tag_selected;
      logic [ValW-1:0] issue2_src1_value_selected;
      logic [ValW-1:0] issue2_src2_value_selected;
      logic [ValW-1:0] issue2_src3_value_selected;
      logic issue2_src1_cdb_bypass_selected;
      logic issue2_src2_cdb_bypass_selected;
      logic issue2_src3_cdb_bypass_selected;
      logic issue2_src1_cdb_bypass_l1_selected;
      logic issue2_src2_cdb_bypass_l1_selected;
      logic issue2_src3_cdb_bypass_l1_selected;
      logic issue2_use_imm_selected;
      logic issue2_writes_cdb_hint_selected;
      logic [ValW-1:0] issue2_src1_value_effective;
      logic [ValW-1:0] issue2_src2_value_effective;
      logic [ValW-1:0] issue2_src3_value_effective;
      logic issue2_shift_uses_imm_selected;
      logic [5:0] issue2_shift_imm_selected;

      logic stage2b_should_flush;
      logic stage2b_accept;
      logic can_issue_to_stage2b;

`ifndef SYNTHESIS
`ifndef FORMAL
      // Simulation-only reference. It follows the stage2b valid lifetime and
      // independently records the three-arm CDB bypass result on each issue
      // edge, so the captured operands are checked across stalls, flushes,
      // and back-to-back refill.
      logic stage2b_operand_oracle_valid_q;
      logic [ValW-1:0] stage2b_src1_value_oracle_q;
      logic [ValW-1:0] stage2b_src2_value_oracle_q;
      logic [ValW-1:0] stage2b_src3_value_oracle_q;
`endif
`endif

      // Resolve each entry's CDB bypass before the one-hot operand read. Lane 0
      // wins duplicate matches. The grant arrives last, so it passes only a
      // read of three entries per group and an OR of the groups. KEEP holds
      // both levels; a chain through the entries would delay the grant. With
      // B2B_PORT1, apply the back-to-back ALU result at the final post-select
      // mux stage, parameterized on ValW.
      localparam int unsigned Port1HalfFlen = riscv_pkg::FLEN / 2;
      localparam int unsigned ReadGroups = (Issue2Window + 2) / 3;
      (* keep = "true" *) logic [ValW-1:0] issue2_src1_entry[Issue2Window];
      (* keep = "true" *) logic [ValW-1:0] issue2_src2_entry[Issue2Window];
      (* keep = "true" *) logic [ValW-1:0] issue2_src1_group[ReadGroups];
      (* keep = "true" *) logic [ValW-1:0] issue2_src2_group[ReadGroups];
      (* keep = "true" *) logic [ValW-1:0] issue2_src1_non_b2b;
      (* keep = "true" *) logic [ValW-1:0] issue2_src2_non_b2b;
      wire [3:0] issue2_b2b_mux_lo = PREPARE_ISSUE_CONTROLS ?
          coherent_issue2_b2b_lo : issue2_b2b_sel;
      wire [3:0] issue2_b2b_mux_hi = PREPARE_ISSUE_CONTROLS ?
          coherent_issue2_b2b_hi : issue2_b2b_sel;
      logic [ValW-1:0] issue2_src2_mask[Issue2Window];
      for (genvar entry = 0; entry < Issue2Window; entry++) begin : gen_issue2_entry
        for (genvar b = 0; b < ValW; b++) begin : gen_mask
          assign issue2_src2_mask[entry][b] = src2_grant[b/GrantBits][entry];
        end
        // Drive the wide data muxes with the valid-qualified selects.
        // Keep the bare tag matches local to the readiness choices.
        (* keep = "true", max_fanout = 48 *) logic [1:0] bypass1, bypass2;
        assign bypass1 = {src1_cdb_bypass_l1[entry], src1_cdb_bypass[entry]};
        assign bypass2 = {src2_cdb_bypass_l1[entry], src2_cdb_bypass[entry]};
        assign issue2_src1_entry[entry] = bypass1[0] ? i_cdb.value :
            bypass1[1] ? i_cdb_2.value : src1_resident[entry];
        assign issue2_src2_entry[entry] = bypass2[0] ? i_cdb.value :
            bypass2[1] ? i_cdb_2.value : src2_resident[entry];
      end
      for (genvar group = 0; group < ReadGroups; group++) begin : gen_issue2_group
        always_comb begin
          issue2_src1_group[group] = '0;
          issue2_src2_group[group] = '0;
          for (int i = 3 * group; i < 3 * group + 3 && i < Issue2Window; i++) begin
            issue2_src1_group[group] |= issue2_src1_entry[i] & {ValW{issue_sel_2[i]}};
            issue2_src2_group[group] |= issue2_src2_entry[i] & issue2_src2_mask[i];
          end
        end
      end
      always_comb begin
        issue2_src1_non_b2b = '0;
        issue2_src2_non_b2b = '0;
        for (int group = 0; group < ReadGroups; group++) begin
          issue2_src1_non_b2b |= issue2_src1_group[group];
          issue2_src2_non_b2b |= issue2_src2_group[group];
        end
        issue2_src3_value_effective = '0;
        for (int i = 0; i < DEPTH; i++) begin
          if (HAS_SRC3) begin
            issue2_src3_value_effective |= (src3_cdb_bypass[i] ? i_cdb.value :
                src3_cdb_bypass_l1[i] ? i_cdb_2.value :
                (src3_repair_sel[i] != 3'd0) ? repair_value_for_sel(src3_repair_sel[i]) :
                rs_src3_value[i]) & {ValW{issue_sel_2[i]}};
          end
        end
      end
      if (B2B_PORT1) begin : gen_issue2_b2b_postmux
        assign issue2_src1_value_effective[Port1HalfFlen-1:0] =
            issue2_b2b_mux_lo[0] ? i_b2b_value[Port1HalfFlen-1:0] :
            issue2_b2b_mux_lo[1] ? i_b2b_value_2[Port1HalfFlen-1:0] :
            issue2_src1_non_b2b[Port1HalfFlen-1:0];
        assign issue2_src1_value_effective[ValW-1:Port1HalfFlen] =
            issue2_b2b_mux_hi[0] ? i_b2b_value[ValW-1:Port1HalfFlen] :
            issue2_b2b_mux_hi[1] ? i_b2b_value_2[ValW-1:Port1HalfFlen] :
            issue2_src1_non_b2b[ValW-1:Port1HalfFlen];
        assign issue2_src2_value_effective[Port1HalfFlen-1:0] =
            issue2_b2b_mux_lo[2] ? i_b2b_value[Port1HalfFlen-1:0] :
            issue2_b2b_mux_lo[3] ? i_b2b_value_2[Port1HalfFlen-1:0] :
            issue2_src2_non_b2b[Port1HalfFlen-1:0];
        assign issue2_src2_value_effective[ValW-1:Port1HalfFlen] =
            issue2_b2b_mux_hi[2] ? i_b2b_value[ValW-1:Port1HalfFlen] :
            issue2_b2b_mux_hi[3] ? i_b2b_value_2[ValW-1:Port1HalfFlen] :
            issue2_src2_non_b2b[ValW-1:Port1HalfFlen];
      end else begin : gen_issue2_no_b2b_postmux
        assign issue2_src1_value_effective = issue2_src1_non_b2b;
        assign issue2_src2_value_effective = issue2_src2_non_b2b;
      end

      always_comb begin
        issue2_rob_tag_selected = '0;
        issue2_src1_value_selected = '0;
        issue2_src2_value_selected = '0;
        issue2_src3_value_selected = '0;
        issue2_src1_cdb_bypass_selected = 1'b0;
        issue2_src2_cdb_bypass_selected = 1'b0;
        issue2_src3_cdb_bypass_selected = 1'b0;
        issue2_src1_cdb_bypass_l1_selected = 1'b0;
        issue2_src2_cdb_bypass_l1_selected = 1'b0;
        issue2_src3_cdb_bypass_l1_selected = 1'b0;
        issue2_use_imm_selected = 1'b0;
        issue2_writes_cdb_hint_selected = 1'b0;

        issue2_shift_uses_imm_selected = 1'b0;
        issue2_shift_imm_selected = '0;
        for (int i = 0; i < DEPTH; i++) begin
          issue2_rob_tag_selected |= rs_rob_tag[i] & {ReorderBufferTagWidth{issue_sel_2[i]}};
          issue2_shift_uses_imm_selected |= rs_shift_uses_imm[i] & issue_sel_2[i];
          issue2_shift_imm_selected |= rs_shift_imm[i] & {6{issue_sel_2[i]}};
          issue2_src1_value_selected |= ((src1_repair_sel[i] != 3'd0) ? repair_value_for_sel(
              src1_repair_sel[i]
          ) : rs_src1_value[i]) & {ValW{issue_sel_2[i]}};
          issue2_src2_value_selected |= ((src2_repair_sel[i] != 3'd0) ? repair_value_for_sel(
              src2_repair_sel[i]
          ) : rs_src2_value[i]) & {ValW{issue_sel_2[i]}};
          issue2_src1_cdb_bypass_selected |= src1_cdb_bypass[i] & issue_sel_2[i];
          issue2_src2_cdb_bypass_selected |= src2_cdb_bypass[i] & issue_sel_2[i];
          issue2_src1_cdb_bypass_l1_selected |= src1_cdb_bypass_l1[i] & issue_sel_2[i];
          issue2_src2_cdb_bypass_l1_selected |= src2_cdb_bypass_l1[i] & issue_sel_2[i];
          issue2_use_imm_selected |= rs_use_imm[i] & issue_sel_2[i];
          issue2_writes_cdb_hint_selected |= rs_writes_cdb_hint[i] & issue_sel_2[i];
          if (HAS_SRC3) begin
            issue2_src3_value_selected |= ((src3_repair_sel[i] != 3'd0) ? repair_value_for_sel(
                src3_repair_sel[i]
            ) : rs_src3_value[i]) & {ValW{issue_sel_2[i]}};
            issue2_src3_cdb_bypass_selected |= src3_cdb_bypass[i] & issue_sel_2[i];
            issue2_src3_cdb_bypass_l1_selected |= src3_cdb_bypass_l1[i] & issue_sel_2[i];
          end
        end
      end

      // The shift amount and second operand use the same live CDB / B2B
      // priority and capture/hold lifetime.
      logic [5:0] coherent_shift_amount;
      if (PREPARE_ISSUE_CONTROLS) begin : gen_coherent_shift_amount
        (* keep = "true" *) logic [5:0] shift_choice[Issue2Window];
        (* keep = "true" *) logic [5:0] shift_group[ReadGroups];
        (* keep = "true" *) logic [5:0] coherent_shift_non_b2b;
        for (genvar entry = 0; entry < Issue2Window; entry++) begin : gen_entry
          assign shift_choice[entry] = rs_shift_uses_imm[entry] ?
              rs_shift_imm[entry] : issue2_src2_entry[entry][5:0];
        end
        for (genvar group = 0; group < ReadGroups; group++) begin : gen_group
          always_comb begin
            shift_group[group] = '0;
            for (int i = 3 * group; i < 3 * group + 3 && i < Issue2Window; i++)
              shift_group[group] |= shift_choice[i] & {6{issue_sel_2[i]}};
          end
        end
        always_comb begin
          coherent_shift_non_b2b = '0;
          for (int group = 0; group < ReadGroups; group++)
            coherent_shift_non_b2b |= shift_group[group];
        end
        if (B2B_PORT1) begin : gen_shift_b2b_postmux
          assign coherent_shift_amount = coherent_shift_uses_imm ? coherent_shift_non_b2b :
              issue2_b2b_mux_lo[2] ? i_b2b_value[5:0] :
              issue2_b2b_mux_lo[3] ? i_b2b_value_2[5:0] :
              coherent_shift_non_b2b;
        end else begin : gen_shift_no_b2b
          assign coherent_shift_amount = coherent_shift_non_b2b;
        end
`ifdef COHERENT_RS_CONTROL_LOCAL_PROOF
        always_comb begin
          p_shift_choice_exact :
          assert (coherent_shift_amount ==
              (issue2_shift_uses_imm_selected ? issue2_shift_imm_selected :
               issue2_src2_value_effective[5:0]));
        end
`endif
`ifndef SYNTHESIS
        always @(posedge i_clk) begin
          if (
`ifndef FORMAL
              reset_seen_q &&
`endif
              i_rst_n && issue_fire_2) begin
            p_shift_capture_exact :
            assert (coherent_shift_amount ==
                (issue2_shift_uses_imm_selected ? issue2_shift_imm_selected :
                 issue2_src2_value_effective[5:0]));
          end
        end
`endif
      end else begin : gen_no_coherent_shift_amount
        assign coherent_shift_amount = '0;
      end

      assign stage2b_should_flush = stage2b_valid &&
          (i_flush_all || (i_flush_en && should_flush_entry(
          stage2b_rob_tag, i_flush_tag, i_rob_head_tag
      )));
      assign stage2b_accept = stage2b_valid && fu_ready_2 && !stage2b_should_flush;
      assign can_issue_to_stage2b = !stage2b_valid || stage2b_accept;
      assign issue_fire_2 = any_ready_2 && fu_ready_2 && can_issue_to_stage2b &&
          !i_flush_all && !i_flush_en;

      assign coherent_issue2_clear_mask = issue_sel_2 &
          {DEPTH{fu_ready_2 && can_issue_to_stage2b && !i_flush_all && !i_flush_en}};
`ifdef COHERENT_RS_CONTROL_LOCAL_PROOF
      always_comb begin
        p_coherent_use_imm_exact : assert (coherent_issue2_use_imm == issue2_use_imm_selected);
        p_coherent_tag_exact : assert (coherent_issue2_rob_tag == issue2_rob_tag_selected);
        // Local state is arbitrary here. With Port1HintIsPresence the hints
        // agree whenever every valid nonbranch row in the window writes the
        // CDB, the relation rs_int_equiv proves from reset.
        p_coherent_hint_exact :
        assert (coherent_issue2_writes_cdb_hint == issue2_writes_cdb_hint_selected ||
            (Port1HintIsPresence && |(rs_valid[Issue2Window-1:0] &
                ~rs_is_branch_class[Issue2Window-1:0] & ~rs_writes_cdb_hint[Issue2Window-1:0])));
        p_coherent_clear_mask_exact :
        assert (coherent_issue2_clear_mask == ({DEPTH{issue_fire_2}} & issue_sel_2));
      end
      if (PREPARE_ISSUE_CONTROLS && B2B_PORT1) begin : gen_coherent_issue2_b2b_proof
        always_comb begin
          p_coherent_issue2_b2b_exact :
          assert (coherent_issue2_b2b_lo == issue2_b2b_sel &&
                  coherent_issue2_b2b_hi == issue2_b2b_sel);
          p_coherent_shift_uses_imm_exact :
          assert (coherent_shift_uses_imm == issue2_shift_uses_imm_selected);
        end
      end
`endif
`ifndef SYNTHESIS
      always @(posedge i_clk) begin
        if (reset_seen_q && PREPARE_ISSUE_CONTROLS && i_rst_n) begin
          p_coherent_clear_capture_exact :
          assert (coherent_issue2_clear_mask == ({DEPTH{issue_fire_2}} & issue_sel_2));
          p_coherent_tag_capture_exact :
          assert (coherent_issue2_rob_tag == issue2_rob_tag_selected);
          p_coherent_hint_capture_exact :
          assert (coherent_issue2_writes_cdb_hint == issue2_writes_cdb_hint_selected);
          if (issue_fire_2)
            p_coherent_use_imm_capture_exact :
            assert (coherent_issue2_use_imm == issue2_use_imm_selected);
        end
      end
`endif
      always_ff @(posedge i_clk) begin
        if (!i_rst_n) begin
          stage2b_valid <= 1'b0;
        end else if (stage2b_should_flush) begin
          stage2b_valid <= 1'b0;
        end else if (issue_fire_2) begin
          stage2b_valid <= 1'b1;
        end else if (stage2b_accept) begin
          stage2b_valid <= 1'b0;
        end
      end

      // B2B_WAKEUP: lane matches of port 1's selected winner. When B2B_PORT1
      // is disabled, port 1 picks from readiness without the lanes so these
      // bits stay clear whenever port 1 issues; when B2B_PORT1 is enabled,
      // they drive port 1's post-select B2B operand/shift muxes and checks.
      assign issue2_b2b_sel = {
        |(src2_b2b_1 & issue_sel_2),
        |(src2_b2b_0 & issue_sel_2),
        |(src1_b2b_1 & issue_sel_2),
        |(src1_b2b_0 & issue_sel_2)
      };
      assign b2b_lane_1_next_hint = PREPARE_ISSUE_CONTROLS ?
          coherent_issue2_writes_cdb_hint : issue2_writes_cdb_hint_selected;
      assign stage2b_accept_any = stage2b_accept;
      assign stage2b_flush_any = stage2b_should_flush;

      // Lane 1: register copies of stage2b_valid && stage2b_writes_cdb_hint
      // and of stage2b_rob_tag, as for lane 0.
      if (B2B_WAKEUP && !B2B_EXTERNAL_LANES) begin : gen_b2b_lane_1
        always_ff @(posedge i_clk) begin
          for (int bank = 0; bank < int'(B2bCopies); bank++) begin
            if (Port1HintIsPresence) begin
              // Every packet port 1 issues writes the CDB, so each copy equals
              // stage2b_valid. Without FU readiness nothing issues or leaves,
              // so the copy holds. With it, stage2b is free to load, and the
              // copy takes the winner's presence unless a flush blocks issue.
              // A flush of the held packet clears the copy.
              if (!i_rst_n) b2b_valid_bank_1[bank] <= 1'b0;
              else
                b2b_valid_bank_1[bank] <= !stage2b_should_flush &&
                    ((fu_ready_2 && !i_flush_all && !i_flush_en && any_ready_2) ||
                     (!fu_ready_2 && b2b_valid_bank_1[bank]));
            end else begin
              if (!i_rst_n || stage2b_should_flush) b2b_valid_bank_1[bank] <= 1'b0;
              else if (issue_fire_2)
                b2b_valid_bank_1[bank] <= TRACK_INT_WRITEBACK_HINT &&
                    (PREPARE_ISSUE_CONTROLS ? coherent_issue2_writes_cdb_hint :
                     issue2_writes_cdb_hint_selected);
              else if (stage2b_accept) b2b_valid_bank_1[bank] <= 1'b0;
            end
            if (fu_ready_2)
              b2b_tag_bank_1[bank] <= PREPARE_ISSUE_CONTROLS ?
                  coherent_issue2_rob_tag : issue2_rob_tag_selected;
          end
        end
      end else if (!B2B_WAKEUP) begin : gen_no_b2b_lane_1
        assign b2b_valid_bank_1 = '0;
        assign b2b_tag_bank_1 = '0;
      end

`ifdef FROST_RVY
      if (PredecodeAddress && AGE_BRANCH_SCHED) begin : gen_prepared_pick
        // As on port 0: read the bit with each prepared pick, choose last.
        (* keep = "true" *) logic [3:0] prepare_choice;
        for (genvar valids = 0; valids < 4; valids++) begin : gen_valid_choice
          wire [3*AddressGroups-1:0] hits =
              (3*AddressGroups)'(address_row & age_p1_oh_choice[valids]);
          (* keep = "true" *) logic [AddressGroups-1:0] group_hit;
          for (genvar g = 0; g < AddressGroups; g++) begin : gen_group
            assign group_hit[g] = |hits[3*g+:3];
          end
          assign prepare_choice[valids] = |group_hit;
        end
        assign prepare_next[1] = issue_fire_2 && prepare_choice[issue_valid_case];
      end else begin : gen_live_pick
        assign prepare_next[1] = issue_fire_2 && (PredecodeAddress ?
            |(address_row & issue_sel_2) : needs_address(pl2_op_bits));
      end
`ifndef SYNTHESIS
      always_ff @(posedge i_clk) begin
        if (reset_seen_q && i_rst_n) begin
          p_prepare_primary :
          assert (prepare_next[0] == (issue_fire && needs_address(pl_op_bits)));
          p_prepare_second :
          assert (prepare_next[1] == (issue_fire_2 && needs_address(pl2_op_bits)));
        end
      end
`endif
      always_ff @(posedge i_clk) begin
        prepare_addr_2 <= i_rst_n && prepare_next[1];
      end
`endif

      // Stage2b payload: no reset, loads on every cycle with fu_ready_2,
      // read only while stage2b_valid is set (as for stage2 above).
`ifdef RS_STAGE2_PAYLOAD_HAVOC
      (* anyseq *) logic [$bits({
          stage2b_rob_tag, stage2b_op, stage2b_src1_value, stage2b_src2_value,
          stage2b_shift_amount, stage2b_src3_value, stage2b_imm, stage2b_jalr_imm,
          stage2b_use_imm, stage2b_writes_cdb_hint, stage2b_rm, stage2b_predicted_taken,
          stage2b_predicted_target_ok, stage2b_is_compressed, stage2b_is_fp_mem,
          stage2b_mem_needs_lq, stage2b_mem_needs_sq, stage2b_mem_size, stage2b_mem_signed,
          stage2b_csr_addr, stage2b_csr_imm, stage2b_has_checkpoint, stage2b_checkpoint_id,
          stage2b_is_call, stage2b_is_return, stage2b_is_branch_class, stage2b_is_jal,
          stage2b_is_jalr, stage2b_branch_op
      })-1:0] f_stage2b_havoc;
`endif
      always_ff @(posedge i_clk) begin
        if (fu_ready_2) begin
          stage2b_rob_tag <= PREPARE_ISSUE_CONTROLS ?
              coherent_issue2_rob_tag : issue2_rob_tag_selected;
          stage2b_op <= riscv_pkg::instr_op_e'(pl2_op_bits);
          // Live CDB data overrides resident or repair data. Distinct lane tags
          // allow at most one live match.
          stage2b_src1_value <= issue2_src1_value_effective;
          stage2b_src2_value <= issue2_src2_value_effective;
          if (PREPARE_ISSUE_CONTROLS) stage2b_shift_amount <= coherent_shift_amount;
          else
            stage2b_shift_amount <= issue2_shift_uses_imm_selected ? issue2_shift_imm_selected :
              issue2_src2_value_effective[5:0];
          if (HAS_SRC3) begin
            stage2b_src3_value <= issue2_src3_value_effective;
          end
          stage2b_imm <= pl2_imm;
          stage2b_jalr_imm <= pl2_jalr_imm;
          if (PREPARE_ISSUE_CONTROLS) stage2b_use_imm <= coherent_issue2_use_imm;
          else stage2b_use_imm <= issue2_use_imm_selected;
          stage2b_writes_cdb_hint <= TRACK_INT_WRITEBACK_HINT ?
              (PREPARE_ISSUE_CONTROLS ? coherent_issue2_writes_cdb_hint :
               issue2_writes_cdb_hint_selected) : 1'b0;
          stage2b_rm <= pl2_rm;
          stage2b_predicted_taken <= pl2_predicted_taken;
          stage2b_predicted_target_ok <= pl2_predicted_target_ok;
          stage2b_is_compressed <= pl2_is_compressed;
          stage2b_is_fp_mem <= pl2_is_fp_mem;
          stage2b_mem_needs_lq <= pl2_mem_needs_lq;
          stage2b_mem_needs_sq <= pl2_mem_needs_sq;
          stage2b_mem_size <= riscv_pkg::mem_size_e'(pl2_mem_size_bits);
          stage2b_mem_signed <= pl2_mem_signed;
          stage2b_csr_addr <= pl2_csr_addr;
          stage2b_csr_imm <= pl2_csr_imm;
          stage2b_has_checkpoint <= pl2_has_checkpoint;
          stage2b_checkpoint_id <= pl2_checkpoint_id;
          stage2b_is_call <= pl2_is_call;
          stage2b_is_return <= pl2_is_return;
          stage2b_is_branch_class <= pl2_is_branch_class;
          stage2b_is_jal <= pl2_is_jal;
          stage2b_is_jalr <= pl2_is_jalr;
          stage2b_branch_op <= riscv_pkg::branch_taken_op_e'(pl2_branch_op_bits);
        end
`ifdef RS_STAGE2_PAYLOAD_HAVOC
        if (!issue_fire_2 && (!stage2b_valid || fu_ready_2 || stage2b_should_flush)) begin
          {
            stage2b_rob_tag, stage2b_op, stage2b_src1_value, stage2b_src2_value,
            stage2b_shift_amount, stage2b_src3_value, stage2b_imm, stage2b_jalr_imm,
            stage2b_use_imm, stage2b_writes_cdb_hint, stage2b_rm, stage2b_predicted_taken,
            stage2b_predicted_target_ok, stage2b_is_compressed, stage2b_is_fp_mem,
            stage2b_mem_needs_lq, stage2b_mem_needs_sq, stage2b_mem_size, stage2b_mem_signed,
            stage2b_csr_addr, stage2b_csr_imm, stage2b_has_checkpoint, stage2b_checkpoint_id,
            stage2b_is_call, stage2b_is_return, stage2b_is_branch_class, stage2b_is_jal,
            stage2b_is_jalr, stage2b_branch_op
          } <= f_stage2b_havoc;
        end
`endif
      end
`ifndef SYNTHESIS
`ifndef FORMAL
      // The stage2b payload changes only at an issue_fire_2 edge while stage2b_valid is
      // set, so it equals the capture of the packet it holds.
      wire [$bits({
          stage2b_rob_tag,
          stage2b_op,
          stage2b_use_imm,
          stage2b_src1_value,
          stage2b_src2_value,
          stage2b_shift_amount,
          stage2b_src3_value,
          stage2b_imm,
          stage2b_jalr_imm,
          stage2b_writes_cdb_hint,
          stage2b_rm,
          stage2b_predicted_taken,
          stage2b_predicted_target_ok,
          stage2b_is_compressed,
          stage2b_is_fp_mem,
          stage2b_mem_needs_lq,
          stage2b_mem_needs_sq,
          stage2b_mem_size,
          stage2b_mem_signed,
          stage2b_csr_addr,
          stage2b_csr_imm,
          stage2b_has_checkpoint,
          stage2b_checkpoint_id,
          stage2b_is_call,
          stage2b_is_return,
          stage2b_is_branch_class,
          stage2b_is_jal,
          stage2b_is_jalr,
          stage2b_branch_op})-1:0] f_stage2b_payload = {
          stage2b_rob_tag,
          stage2b_op,
          stage2b_use_imm,
          stage2b_src1_value,
          stage2b_src2_value,
          stage2b_shift_amount,
          stage2b_src3_value,
          stage2b_imm,
          stage2b_jalr_imm,
          stage2b_writes_cdb_hint,
          stage2b_rm,
          stage2b_predicted_taken,
          stage2b_predicted_target_ok,
          stage2b_is_compressed,
          stage2b_is_fp_mem,
          stage2b_mem_needs_lq,
          stage2b_mem_needs_sq,
          stage2b_mem_size,
          stage2b_mem_signed,
          stage2b_csr_addr,
          stage2b_csr_imm,
          stage2b_has_checkpoint,
          stage2b_checkpoint_id,
          stage2b_is_call,
          stage2b_is_return,
          stage2b_is_branch_class,
          stage2b_is_jal,
          stage2b_is_jalr,
          stage2b_branch_op};
      logic f_stage2b_loaded_q;
      logic [$bits(f_stage2b_payload)-1:0] f_stage2b_payload_q;
      always_ff @(posedge i_clk) begin
        f_stage2b_loaded_q <= i_rst_n && issue_fire_2;
        if (f_stage2b_loaded_q) f_stage2b_payload_q <= f_stage2b_payload;
        if (reset_seen_q && i_rst_n && stage2b_valid && !f_stage2b_loaded_q)
          p_stage2b_payload_held : assert (f_stage2b_payload == f_stage2b_payload_q)
          else $error("RS: stage2b payload changed while stage2b_valid held");
      end
`endif
`endif

`ifndef SYNTHESIS
`ifndef FORMAL
      always_ff @(posedge i_clk) begin
        if (!i_rst_n) begin
          stage2b_operand_oracle_valid_q <= 1'b0;
        end else begin
          if (reset_seen_q) begin
            assert (stage2b_operand_oracle_valid_q == stage2b_valid)
            else $error("RS: issue-2 operand oracle valid diverged from stage2b");
          end
          if (reset_seen_q && stage2b_valid) begin
            assert (stage2b_src1_value == stage2b_src1_value_oracle_q)
            else $error("RS: issue-2 src1 effective capture differs from the reference");
            assert (stage2b_src2_value == stage2b_src2_value_oracle_q)
            else $error("RS: issue-2 src2 effective capture differs from the reference");
            if (HAS_SRC3) begin
              assert (stage2b_src3_value == stage2b_src3_value_oracle_q)
              else $error("RS: issue-2 src3 effective capture differs from the reference");
            end
          end

          if (stage2b_should_flush) begin
            stage2b_operand_oracle_valid_q <= 1'b0;
          end else if (issue_fire_2) begin
            stage2b_operand_oracle_valid_q <= 1'b1;
            if (reset_seen_q) begin
              assert (!(issue2_src1_cdb_bypass_selected && issue2_src1_cdb_bypass_l1_selected))
              else $error("RS: issue-2 src1 matched both CDB lanes");
            end
            if (reset_seen_q) begin
              assert (!(issue2_src2_cdb_bypass_selected && issue2_src2_cdb_bypass_l1_selected))
              else $error("RS: issue-2 src2 matched both CDB lanes");
            end
            stage2b_src1_value_oracle_q <= (B2B_PORT1 && issue2_b2b_sel[0]) ? i_b2b_value :
                (B2B_PORT1 && issue2_b2b_sel[1]) ? i_b2b_value_2 :
                issue2_src1_cdb_bypass_selected ? i_cdb.value :
                issue2_src1_cdb_bypass_l1_selected ? i_cdb_2.value : issue2_src1_value_selected;
            stage2b_src2_value_oracle_q <= (B2B_PORT1 && issue2_b2b_sel[2]) ? i_b2b_value :
                (B2B_PORT1 && issue2_b2b_sel[3]) ? i_b2b_value_2 :
                issue2_src2_cdb_bypass_selected ? i_cdb.value :
                issue2_src2_cdb_bypass_l1_selected ? i_cdb_2.value : issue2_src2_value_selected;
            if (HAS_SRC3) begin
              if (reset_seen_q) begin
                assert (!(issue2_src3_cdb_bypass_selected && issue2_src3_cdb_bypass_l1_selected))
                else $error("RS: issue-2 src3 matched both CDB lanes");
              end
              stage2b_src3_value_oracle_q <= issue2_src3_cdb_bypass_selected ? i_cdb.value :
                  issue2_src3_cdb_bypass_l1_selected ? i_cdb_2.value : issue2_src3_value_selected;
            end
          end else if (stage2b_accept) begin
            stage2b_operand_oracle_valid_q <= 1'b0;
          end
        end
      end
`endif
`endif

      // Port-1 issue follows the same flush rule: its CDB adapter drops flushed
      // results, and the arbiter also drops them on full flush.
      assign o_issue_2.valid = stage2b_valid && fu_ready_2;
      assign o_issue_2.rob_tag = stage2b_rob_tag;
      assign o_issue_2.op = stage2b_op;
      // Drive the captured operands directly from stage2b for timing.
      assign o_issue_2.src1_value = stage2b_src1_value;
      assign o_issue_2.src2_value = stage2b_src2_value;
      assign o_issue_2.src3_value = HAS_SRC3 ? stage2b_src3_value : '0;
      assign o_issue_2.imm = stage2b_imm;
      assign o_issue_2.jalr_imm = stage2b_jalr_imm;
      assign o_issue_2.use_imm = stage2b_use_imm;
      assign o_issue_2.rm = stage2b_rm;
      assign o_issue_2.predicted_taken = stage2b_predicted_taken;
      assign o_issue_2.predicted_target_ok = stage2b_predicted_target_ok;
      assign o_issue_2.is_compressed = stage2b_is_compressed;
      // Branches never issue on port 1, so it carries no predicted target,
      // pc or link address.
      assign o_issue_2.predicted_target = '0;
      assign o_issue_2.is_fp_mem = stage2b_is_fp_mem;
      assign o_issue_2.mem_needs_lq = stage2b_mem_needs_lq;
      assign o_issue_2.mem_needs_sq = stage2b_mem_needs_sq;
      assign o_issue_2.mem_size = stage2b_mem_size;
      assign o_issue_2.mem_signed = stage2b_mem_signed;
      assign o_issue_2.csr_addr = stage2b_csr_addr;
      assign o_issue_2.csr_imm = stage2b_csr_imm;
      assign o_issue_2.pc = '0;
      assign o_issue_2.link_addr = '0;
      assign o_issue_2.has_checkpoint = stage2b_has_checkpoint;
      assign o_issue_2.checkpoint_id = stage2b_checkpoint_id;
      assign o_issue_2.is_call = stage2b_is_call;
      assign o_issue_2.is_return = stage2b_is_return;
      assign o_issue_2.is_branch_class = stage2b_is_branch_class;
      assign o_issue_2.is_jal = stage2b_is_jal;
      assign o_issue_2.is_jalr = stage2b_is_jalr;
      assign o_issue_2.branch_op = stage2b_branch_op;
      assign o_issue_writes_cdb_hint_2 = stage2b_writes_cdb_hint;
      assign o_issue_shift_amount_2 = stage2b_shift_amount;

`ifndef SYNTHESIS
      // Check the captured relationship while occupied, including ready-low
      // holds and the pre-flush cycle. Payload is intentionally unreset.
      logic [6:0] stage2b_shift_controls_check;
      assign stage2b_shift_controls_check = riscv_pkg::projected_shift_controls(stage2b_op);
      always_ff @(posedge i_clk) begin
        if (reset_seen_q && i_rst_n && stage2b_valid) begin
          p_issue2_shift_amount_matches_payload :
          assert (
              stage2b_shift_amount == (stage2b_shift_controls_check[0] ?
              stage2b_imm[5:0] : stage2b_src2_value[5:0]));
        end
      end
`endif

      assign stage2b_head_query_match = stage2b_valid && (stage2b_rob_tag == i_head_query_tag);

`ifdef RS_STAGE2_PAYLOAD_EQUIV_LOCAL_PROOF
      // Reference copy with the issue_fire_2 stage2b load enable.
      logic [ReorderBufferTagWidth-1:0] f_ref_stage2b_rob_tag;
      riscv_pkg::instr_op_e f_ref_stage2b_op;
      logic [ValW-1:0] f_ref_stage2b_src1_value;
      logic [ValW-1:0] f_ref_stage2b_src2_value;
      logic [ValW-1:0] f_ref_stage2b_src3_value;
      logic [XLEN-1:0] f_ref_stage2b_imm;
      logic [11:0] f_ref_stage2b_jalr_imm;
      logic f_ref_stage2b_use_imm;
      logic [5:0] f_ref_stage2b_shift_amount;
      logic f_ref_stage2b_writes_cdb_hint;
      logic [2:0] f_ref_stage2b_rm;
      logic f_ref_stage2b_predicted_taken;
      logic f_ref_stage2b_predicted_target_ok;
      logic f_ref_stage2b_is_compressed;
      logic f_ref_stage2b_is_fp_mem;
      logic f_ref_stage2b_mem_needs_lq;
      logic f_ref_stage2b_mem_needs_sq;
      riscv_pkg::mem_size_e f_ref_stage2b_mem_size;
      logic f_ref_stage2b_mem_signed;
      logic [11:0] f_ref_stage2b_csr_addr;
      logic [4:0] f_ref_stage2b_csr_imm;
      logic f_ref_stage2b_has_checkpoint;
      logic [CheckpointIdWidth-1:0] f_ref_stage2b_checkpoint_id;
      logic f_ref_stage2b_is_call;
      logic f_ref_stage2b_is_return;
      logic f_ref_stage2b_is_branch_class;
      logic f_ref_stage2b_is_jal;
      logic f_ref_stage2b_is_jalr;
      riscv_pkg::branch_taken_op_e f_ref_stage2b_branch_op;

      always_ff @(posedge i_clk) begin
        if (!i_rst_n) begin
        end else if (stage2b_should_flush) begin
        end else if (issue_fire_2) begin
          f_ref_stage2b_rob_tag <= PREPARE_ISSUE_CONTROLS ?
              coherent_issue2_rob_tag : issue2_rob_tag_selected;
          f_ref_stage2b_op <= riscv_pkg::instr_op_e'(pl2_op_bits);
          f_ref_stage2b_src1_value <= issue2_src1_value_effective;
          f_ref_stage2b_src2_value <= issue2_src2_value_effective;
          if (PREPARE_ISSUE_CONTROLS) f_ref_stage2b_shift_amount <= coherent_shift_amount;
          else
            f_ref_stage2b_shift_amount <= issue2_shift_uses_imm_selected ?
                issue2_shift_imm_selected : issue2_src2_value_effective[5:0];
          if (HAS_SRC3) begin
            f_ref_stage2b_src3_value <= issue2_src3_value_effective;
          end
          f_ref_stage2b_imm <= pl2_imm;
          f_ref_stage2b_jalr_imm <= pl2_jalr_imm;
          if (PREPARE_ISSUE_CONTROLS) f_ref_stage2b_use_imm <= coherent_issue2_use_imm;
          else f_ref_stage2b_use_imm <= issue2_use_imm_selected;
          f_ref_stage2b_writes_cdb_hint <= TRACK_INT_WRITEBACK_HINT ?
              (PREPARE_ISSUE_CONTROLS ? coherent_issue2_writes_cdb_hint :
               issue2_writes_cdb_hint_selected) : 1'b0;
          f_ref_stage2b_rm <= pl2_rm;
          f_ref_stage2b_predicted_taken <= pl2_predicted_taken;
          f_ref_stage2b_predicted_target_ok <= pl2_predicted_target_ok;
          f_ref_stage2b_is_compressed <= pl2_is_compressed;
          f_ref_stage2b_is_fp_mem <= pl2_is_fp_mem;
          f_ref_stage2b_mem_needs_lq <= pl2_mem_needs_lq;
          f_ref_stage2b_mem_needs_sq <= pl2_mem_needs_sq;
          f_ref_stage2b_mem_size <= riscv_pkg::mem_size_e'(pl2_mem_size_bits);
          f_ref_stage2b_mem_signed <= pl2_mem_signed;
          f_ref_stage2b_csr_addr <= pl2_csr_addr;
          f_ref_stage2b_csr_imm <= pl2_csr_imm;
          f_ref_stage2b_has_checkpoint <= pl2_has_checkpoint;
          f_ref_stage2b_checkpoint_id <= pl2_checkpoint_id;
          f_ref_stage2b_is_call <= pl2_is_call;
          f_ref_stage2b_is_return <= pl2_is_return;
          f_ref_stage2b_is_branch_class <= pl2_is_branch_class;
          f_ref_stage2b_is_jal <= pl2_is_jal;
          f_ref_stage2b_is_jalr <= pl2_is_jalr;
          f_ref_stage2b_branch_op <= riscv_pkg::branch_taken_op_e'(pl2_branch_op_bits);
        end
      end

      reg f_stage2b_equiv_past_valid;
      initial f_stage2b_equiv_past_valid = 1'b0;
      always @(posedge i_clk) f_stage2b_equiv_past_valid <= 1'b1;

      always_comb begin
        if (f_stage2b_equiv_past_valid && stage2b_valid) begin
          p_stage2b_payload_equiv :
          assert ({stage2b_rob_tag, stage2b_op, stage2b_src1_value, stage2b_src2_value,
                   stage2b_shift_amount, stage2b_imm, stage2b_jalr_imm, stage2b_use_imm,
                   stage2b_writes_cdb_hint, stage2b_rm, stage2b_predicted_taken,
                   stage2b_predicted_target_ok, stage2b_is_compressed, stage2b_is_fp_mem,
                   stage2b_mem_needs_lq, stage2b_mem_needs_sq, stage2b_mem_size,
                   stage2b_mem_signed, stage2b_csr_addr, stage2b_csr_imm,
                   stage2b_has_checkpoint, stage2b_checkpoint_id, stage2b_is_call,
                   stage2b_is_return, stage2b_is_branch_class, stage2b_is_jal,
                   stage2b_is_jalr, stage2b_branch_op} ==
                  {f_ref_stage2b_rob_tag, f_ref_stage2b_op, f_ref_stage2b_src1_value,
                   f_ref_stage2b_src2_value, f_ref_stage2b_shift_amount, f_ref_stage2b_imm,
                   f_ref_stage2b_jalr_imm, f_ref_stage2b_use_imm,
                   f_ref_stage2b_writes_cdb_hint, f_ref_stage2b_rm,
                   f_ref_stage2b_predicted_taken, f_ref_stage2b_predicted_target_ok,
                   f_ref_stage2b_is_compressed, f_ref_stage2b_is_fp_mem,
                   f_ref_stage2b_mem_needs_lq, f_ref_stage2b_mem_needs_sq,
                   f_ref_stage2b_mem_size, f_ref_stage2b_mem_signed,
                   f_ref_stage2b_csr_addr, f_ref_stage2b_csr_imm,
                   f_ref_stage2b_has_checkpoint, f_ref_stage2b_checkpoint_id,
                   f_ref_stage2b_is_call, f_ref_stage2b_is_return,
                   f_ref_stage2b_is_branch_class, f_ref_stage2b_is_jal,
                   f_ref_stage2b_is_jalr, f_ref_stage2b_branch_op});
          if (HAS_SRC3) begin
            p_stage2b_src3_equiv : assert (stage2b_src3_value == f_ref_stage2b_src3_value);
          end
        end
      end
`ifdef RS_STAGE2_PAYLOAD_EQUIV_COVER
      always @(posedge i_clk) begin
        if (f_stage2b_equiv_past_valid && i_rst_n && $past(i_rst_n)) begin
          cover_stage2b_ready_fall :
          cover ($past(issue_fire_2) && stage2b_valid && !fu_ready_2);
          cover_stage2b_back_to_back :
          cover ($past(issue_fire_2) && stage2b_accept && issue_fire_2);
          cover_stage2b_held_then_flushed :
          cover ($past(stage2b_valid && !fu_ready_2 && !stage2b_should_flush) &&
                 stage2b_valid && stage2b_should_flush);
        end
      end
`endif
`endif

      // No sideband is_sc mirror: SC issues via MEM_RS, never a DUAL_ISSUE
      // (INT) reservation station.

`ifndef SYNTHESIS
`ifndef FORMAL
      // Port-1 discipline: never a branch-class entry, never port 0's entry.
      always_ff @(posedge i_clk) begin
        if (reset_seen_q && i_rst_n && issue_fire_2) begin
          assert (rs_valid[issue_idx_2] && entry_ready_port1[issue_idx_2])
          else $error("issue2 fired a non-ready entry");
          assert (!rs_is_branch_class[issue_idx_2])
          else $error("issue2 fired a branch-class entry");
          assert (!(issue_fire && (issue_idx == issue_idx_2)))
          else $error("both issue ports fired the same entry");
        end
      end
`endif
`endif
    end else begin : gen_no_issue2
      assign issue_idx_2 = '0;
      assign issue_sel_2 = '0;
      assign any_ready_2 = 1'b0;
      assign issue_fire_2 = 1'b0;
      assign coherent_issue2_clear_mask = '0;
      assign stage2b_valid = 1'b0;
`ifdef FROST_RVY
      assign prepare_next[1] = 1'b0;
      assign prepare_addr_2 = 1'b0;
`endif
      assign stage2b_head_query_match = 1'b0;
      assign o_issue_2 = '0;
      assign o_issue_writes_cdb_hint_2 = 1'b0;
      assign o_issue_shift_amount_2 = '0;
      if (!(B2B_WAKEUP && B2B_EXTERNAL_LANES)) begin : gen_no_b2b_lane_1
        assign b2b_valid_bank_1 = '0;
        assign b2b_tag_bank_1 = '0;
      end
      assign issue2_b2b_sel = '0;
      assign b2b_lane_1_next_hint = 1'b0;
      assign stage2b_accept_any = 1'b0;
      assign stage2b_flush_any = 1'b0;
      logic unused_fu_ready_2;
      assign unused_fu_ready_2 = ^{fu_ready_2, i_b2b_value_2};
    end
  endgenerate

  // --- Status outputs ---
  logic dispatch_full_d;
  assign dispatch_full_d = DISPATCH_STATUS_RESERVE < 2 ?
      dispatch_full_next : count >= CountWidth'(DispatchFullThreshold);
  // Keep the primary process too, so it cannot merge into a local copy.
`ifdef FROST_XILINX_PRIMS
  (* keep = "true" *)
`endif
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) dispatch_full_q <= 1'b0;
    else dispatch_full_q <= dispatch_full_d;
  end
  assign o_full[0] = dispatch_full_q;
  // Each copy samples the primary flag's input, including the reserved
  // capacity mode. Keep the flops distinct through register merging.
  for (genvar c = 1; c < FULL_COPIES; c++) begin : gen_dispatch_full
`ifdef FROST_XILINX_PRIMS
    (* keep = "true", dont_touch = "true", equivalent_register_removal = "no" *)
`endif
    logic full_q;
`ifdef FROST_XILINX_PRIMS
    (* keep = "true" *)
`endif
    always_ff @(posedge i_clk) begin
      if (!i_rst_n) full_q <= 1'b0;
      else full_q <= dispatch_full_d;
    end
    assign o_full[c] = full_q;
`ifdef FORMAL
    always_comb if (!$initstate) assert (full_q == dispatch_full_q);
`else
`ifndef SYNTHESIS
    always_ff @(posedge i_clk)
      if (reset_seen_q) assert (full_q == dispatch_full_q);
`endif
`endif
  end
  assign o_full_for_2 = dispatch_full_for_2_q;
  assign o_empty = empty;
  assign o_count = count;

  // ===========================================================================
  // Sequential Logic
  // ===========================================================================

  // Save allocation targets for next-cycle done repair. Flush discards the
  // targets because it also prevents dispatch from setting rs_valid.
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_flush_all || i_flush_en) begin
      repair_slot1_target_q <= '0;
      repair_slot2_target_q <= '0;
    end else begin
      if (OnehotAllocation) begin
        repair_slot1_target_q <= {DEPTH{ALLOC_INDEXED_REPAIR && dispatch_fire}} &
            coherent_alloc1_target;
        repair_slot2_target_q <= {DEPTH{ALLOC_INDEXED_REPAIR && dispatch_fire_2}} &
            coherent_alloc2_target;
      end else begin
        repair_slot1_target_q <= (ALLOC_INDEXED_REPAIR && dispatch_fire) ? index_to_onehot(
            free_idx
        ) : '0;
        repair_slot2_target_q <= (ALLOC_INDEXED_REPAIR && dispatch_fire_2) ? index_to_onehot(
            alloc_idx_2
        ) : '0;
      end
    end
  end

  // Clear validity with the direct issue masks. A nonfiring port clears
  // nothing; each mask must match its selected entry.
  logic [DEPTH-1:0] issue1_clear_mask;
  assign issue1_clear_mask = {DEPTH{issue_fire}} & primary_issue_onehot[DEPTH-1:0];
  logic [DEPTH-1:0] issue2_clear_mask;
  if (PREPARE_ISSUE_CONTROLS) begin : gen_coherent_issue2_clear
    assign issue2_clear_mask = coherent_issue2_clear_mask;
  end else begin : gen_line_issue2_clear
    assign issue2_clear_mask = {DEPTH{issue_fire_2}} & issue_sel_2;
  end

`ifdef RS_ISSUE_CLEAR_LOCAL_PROOF
  logic [DEPTH-1:0] f_issue2_clear_mask;
  always_comb begin
    f_issue2_clear_mask = '0;
    if (issue_fire_2) f_issue2_clear_mask[issue_idx_2] = 1'b1;
    assert (issue2_clear_mask == f_issue2_clear_mask);
  end
`endif

`ifdef RS_DIVIDE_GATE_LOCAL_PROOF
  // Model a divider that becomes busy after a nonflushed divide issue and
  // finishes on an arbitrary later cycle. Payload and other inputs are free.
  // stage2_is_divide represents the opcode decode; its consistency is checked
  // separately. A staged divide must imply an idle divider until it issues.
  logic f_gate_past_valid = 1'b0;
  always_comb if (!f_gate_past_valid) assume (!i_rst_n);
  (* anyseq *)logic f_divider_finish;
  logic f_divider_busy;
  always @(posedge i_clk) begin
    f_gate_past_valid <= 1'b1;
    if (f_gate_past_valid) assume (i_rst_n);
    if (!i_rst_n) f_divider_busy <= 1'b0;
    else if (o_issue.valid && stage2_is_divide && !stage2_should_flush) f_divider_busy <= 1'b1;
    else if (f_divider_finish) f_divider_busy <= 1'b0;
  end
  always_comb begin
    assume (i_divider_busy == f_divider_busy);
    if (i_rst_n) begin
      assert (!(stage2_valid && stage2_is_divide && f_divider_busy));
      assert (!(o_issue.valid && stage2_is_divide && i_divider_busy));
    end
  end
  if (FP_ENGINE_GATE) begin : gen_fp_engine_gate_check
`ifdef RS_FP_GATE_ROWS
    // An arbitrary induction state may contain a row which has never won in
    // the induction window. Relate its cached class to the actual opcode in
    // the last writer's payload bank, including throughout a long ready stall.
    for (genvar row = 0; row < DEPTH; row++) begin : gen_gate_row
      wire bank = gen_primary_payload_binary.u_payload_ram.lvt_eff[row];
      wire [riscv_pkg::InstrOpWidth-1:0] op0 =
          gen_primary_payload_binary.u_payload_ram.g_banks[0].u_bank.ram[row]
              [PayloadWidth-1 -: riscv_pkg::InstrOpWidth];
      wire [riscv_pkg::InstrOpWidth-1:0] op1 =
          gen_primary_payload_binary.u_payload_ram.g_banks[1].u_bank.ram[row]
              [PayloadWidth-1 -: riscv_pkg::InstrOpWidth];
      always @(posedge i_clk) if (i_rst_n && rs_valid[row])
        p_row_opcode : assert (rs_is_divide[row] ==
            rs_is_divide_op(riscv_pkg::instr_op_e'(bank ? op1 : op0)));
    end
`endif
    // The issued opcode comes from the payload RAM. Check it independently
    // of the resident divide bit used to filter the issue candidates.
    always @(posedge i_clk) begin
      if (i_rst_n && stage2_valid) begin
        p_fp_gate_payload : assert (stage2_is_divide == rs_is_divide_op(stage2_op));
        p_fp_engine_issue_idle :
        assert (!(o_issue.valid && rs_is_divide_op(o_issue.op) && i_divider_busy));
      end
      if (i_rst_n) begin
        c_fma_passes_busy_engine :
        cover (i_divider_busy && |(rs_valid & rs_is_divide) &&
               o_issue.valid && o_issue.op == riscv_pkg::FMADD_D);
        c_divide_after_engine_release :
        cover (f_gate_past_valid && $past(i_divider_busy) && !i_divider_busy &&
               |(rs_valid & rs_is_divide));
        c_flushed_engine_launch :
        cover (o_issue.valid && stage2_is_divide && stage2_should_flush);
      end
    end
  end
  always @(posedge i_clk) begin
    // A pipeline operation issues while an engine operation waits.
    if (i_rst_n)
      cover (i_divider_busy && |(rs_valid & rs_is_divide) && o_issue.valid && !stage2_is_divide);
  end
`endif

  // Entry valid state: a full flush clears every entry, a partial flush
  // clears younger entries, and otherwise allocations set entries and both
  // issue clears clear them. The issue clears follow the issue selection and
  // apply last, to entries that neither flush nor allocate.
  logic [DEPTH-1:0] rs_valid_alloc, rs_valid_issue_clear, rs_valid_next;
  (* keep = "true" *) logic [DEPTH-1:0] rs_valid_hold, rs_valid_clearable;
  always_comb begin
    for (int entry = 0; entry < DEPTH; entry++) begin
      rs_valid_alloc[entry] = OnehotAllocation ?
          ((dispatch_fire && coherent_alloc1_target[entry]) ||
           (dispatch_fire_2 && coherent_alloc2_target[entry])) :
          ((dispatch_fire && int'(free_idx) == entry) ||
           (dispatch_fire_2 && int'(alloc_idx_2) == entry));
      rs_valid_hold[entry] = i_flush_all ? 1'b0 :
          i_flush_en ? (rs_valid[entry] &&
                        !should_flush_entry(rs_rob_tag[entry], i_flush_tag, i_rob_head_tag)) :
          (rs_valid_alloc[entry] || rs_valid[entry]);
      rs_valid_clearable[entry] = !i_flush_all && !i_flush_en && !rs_valid_alloc[entry];
      rs_valid_issue_clear[entry] = issue2_clear_mask[entry] ||
          (CAPTURE_PRIMARY_EFFECTIVE_OPERANDS ? issue1_clear_mask[entry] :
           (issue_fire && int'(issue_idx) == entry));
    end
    rs_valid_next = rs_valid_hold & ~(rs_valid_clearable & rs_valid_issue_clear);
  end

  // --- Resident FP stores (TRACK_FP_STORE) ---
  // The write targets repeat rs_valid_alloc, so the class lands in the row
  // that becomes valid. A flush allocates no row; the write is off then, so a
  // surviving row keeps its class.
  if (TRACK_FP_STORE) begin : gen_fp_store_track
    logic [DEPTH-1:0] fp_store_q;
    always_ff @(posedge i_clk) begin
      if (!i_rst_n) fp_store_q <= '0;
      else if (!i_flush_all && !i_flush_en) begin
        for (int entry = 0; entry < DEPTH; entry++) begin
          if (OnehotAllocation ? (dispatch_fire && coherent_alloc1_target[entry]) :
              (dispatch_fire && int'(free_idx) == entry))
            fp_store_q[entry] <= dispatch_is_fp_mem && dispatch_mem_needs_sq;
          if (OnehotAllocation ? (dispatch_fire_2 && coherent_alloc2_target[entry]) :
              (dispatch_fire_2 && int'(alloc_idx_2) == entry))
            fp_store_q[entry] <= dispatch_is_fp_mem_2 && dispatch_mem_needs_sq_2;
        end
      end
    end
    assign o_has_fp_store = |(rs_valid & fp_store_q);
  end else begin : gen_no_fp_store_track
    assign o_has_fp_store = 1'b0;
  end
`ifndef SYNTHESIS
  // The prioritized form rs_valid_next replaces.
  logic [DEPTH-1:0] reference_valid_next;
  always_comb begin
    reference_valid_next = rs_valid;
    if (i_flush_all) reference_valid_next = '0;
    else if (i_flush_en) begin
      for (int i = 0; i < DEPTH; i++)
      if (rs_valid[i] && should_flush_entry(rs_rob_tag[i], i_flush_tag, i_rob_head_tag))
        reference_valid_next[i] = 1'b0;
    end else begin
      if (CAPTURE_PRIMARY_EFFECTIVE_OPERANDS)
        reference_valid_next = rs_valid & ~issue2_clear_mask & ~issue1_clear_mask;
      else begin
        reference_valid_next = rs_valid & ~issue2_clear_mask;
        if (issue_fire) reference_valid_next[issue_idx] = 1'b0;
      end
      if (PREPARE_ISSUE_CONTROLS) begin
        for (int entry = 0; entry < DEPTH; entry++) begin
          if (dispatch_fire && coherent_alloc1_target[entry]) reference_valid_next[entry] = 1'b1;
          if (dispatch_fire_2 && coherent_alloc2_target[entry]) reference_valid_next[entry] = 1'b1;
        end
      end else begin
        if (dispatch_fire) reference_valid_next[free_idx] = 1'b1;
        if (dispatch_fire_2) reference_valid_next[alloc_idx_2] = 1'b1;
      end
    end
  end
`ifdef FORMAL
  always_comb
`else
  always @(posedge i_clk)
`endif
  begin
    if (
`ifndef FORMAL
        reset_seen_q &&
`endif
        i_rst_n) p_valid_next_exact : assert (rs_valid_next == reference_valid_next);
  end
`endif

  // --- Control signals (with reset) ---
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      rs_valid      <= '0;
      rs_src1_ready <= '0;
      rs_src2_ready <= '0;
      if (HAS_SRC3) rs_src3_ready_q <= '0;
      rs_use_imm            <= '0;
      rs_writes_cdb_hint    <= '0;
      src1_cdb_pend         <= '0;
      src2_cdb_pend         <= '0;
      src3_cdb_pend         <= '0;
      count                 <= '0;
      dispatch_full_for_2_q <= 1'b0;
    end else begin
      if (PREPARE_ISSUE_CONTROLS) count <= coherent_count_next;
      else count <= count_next;
      dispatch_full_for_2_q <= DISPATCH_STATUS_RESERVE < 2 ?
          dispatch_full_for_2_next : count >= CountWidth'(DispatchFullFor2Threshold);

      // rs_valid_next applies flushes, issue clears and allocations.
      rs_valid <= rs_valid_next;
      if (!i_flush_all && !i_flush_en) begin
        if (OnehotAllocation) begin
          for (int entry = 0; entry < DEPTH; entry++) begin
            if (dispatch_fire && coherent_alloc1_target[entry]) begin
              if (TRACK_INT_WRITEBACK_HINT)
                rs_writes_cdb_hint[entry] <= int_rs_writes_cdb(dispatch_op);

              // Capture dispatch readiness, including repair bypass when enabled.
              // Indexed repair and deferred CDB matches set ready one cycle later.
              rs_src1_ready[entry] <= dispatch_src1_ready || dispatch_src1_repair_match;
              rs_src2_ready[entry] <= dispatch_src2_ready || dispatch_src2_repair_match;
              if (HAS_SRC3) begin
                rs_src3_ready_q[entry] <= dispatch_src3_ready || dispatch_src3_repair_match;
              end
              rs_use_imm[entry] <= dispatch_use_imm;
              rs_shift_uses_imm[entry] <= dispatch_shift_controls[0];
              rs_shift_imm[entry] <= dispatch_imm[5:0];
              // Write pending flags on every dispatch, including zero when unmatched,
              // so reallocation cannot inherit a stale delivery.
              src1_cdb_pend[entry] <= dispatch_src1_cdb_defer;
              src1_cdb_pend_lane[entry] <= dispatch_src1_cdb_defer_lane;
              src2_cdb_pend[entry] <= dispatch_src2_cdb_defer;
              src2_cdb_pend_lane[entry] <= dispatch_src2_cdb_defer_lane;
              if (HAS_SRC3) begin
                src3_cdb_pend[entry] <= dispatch_src3_cdb_defer;
                src3_cdb_pend_lane[entry] <= dispatch_src3_cdb_defer_lane;
              end
            end

            // Slot 2 takes priority when both allocation targets name this entry.
            if (dispatch_fire_2 && coherent_alloc2_target[entry]) begin
              if (TRACK_INT_WRITEBACK_HINT)
                rs_writes_cdb_hint[entry] <= int_rs_writes_cdb(dispatch_op_2);

              rs_src1_ready[entry] <= dispatch_src1_ready_2 || dispatch_src1_repair_match_2;
              rs_src2_ready[entry] <= dispatch_src2_ready_2 || dispatch_src2_repair_match_2;
              if (HAS_SRC3) begin
                rs_src3_ready_q[entry] <= dispatch_src3_ready_2 || dispatch_src3_repair_match_2;
              end
              rs_use_imm[entry] <= dispatch_use_imm_2;
              rs_shift_uses_imm[entry] <= dispatch_shift_controls_2[0];
              rs_shift_imm[entry] <= dispatch_imm_2[5:0];
              src1_cdb_pend[entry] <= dispatch_src1_cdb_defer_2;
              src1_cdb_pend_lane[entry] <= dispatch_src1_cdb_defer_lane_2;
              src2_cdb_pend[entry] <= dispatch_src2_cdb_defer_2;
              src2_cdb_pend_lane[entry] <= dispatch_src2_cdb_defer_lane_2;
              if (HAS_SRC3) begin
                src3_cdb_pend[entry] <= dispatch_src3_cdb_defer_2;
                src3_cdb_pend_lane[entry] <= dispatch_src3_cdb_defer_lane_2;
              end
            end
          end
        end else begin
          if (dispatch_fire) begin
            if (TRACK_INT_WRITEBACK_HINT)
              rs_writes_cdb_hint[free_idx] <= int_rs_writes_cdb(dispatch_op);

            // Capture dispatch readiness, including repair bypass when enabled.
            // Indexed repair and deferred CDB matches set ready one cycle later.
            rs_src1_ready[free_idx] <= dispatch_src1_ready || dispatch_src1_repair_match;
            rs_src2_ready[free_idx] <= dispatch_src2_ready || dispatch_src2_repair_match;
            if (HAS_SRC3) begin
              rs_src3_ready_q[free_idx] <= dispatch_src3_ready || dispatch_src3_repair_match;
            end
            rs_use_imm[free_idx] <= dispatch_use_imm;
            rs_shift_uses_imm[free_idx] <= dispatch_shift_controls[0];
            rs_shift_imm[free_idx] <= dispatch_imm[5:0];
            // Write pending flags on every dispatch, including zero when unmatched,
            // so reallocation cannot inherit a stale delivery.
            src1_cdb_pend[free_idx] <= dispatch_src1_cdb_defer;
            src1_cdb_pend_lane[free_idx] <= dispatch_src1_cdb_defer_lane;
            src2_cdb_pend[free_idx] <= dispatch_src2_cdb_defer;
            src2_cdb_pend_lane[free_idx] <= dispatch_src2_cdb_defer_lane;
            if (HAS_SRC3) begin
              src3_cdb_pend[free_idx] <= dispatch_src3_cdb_defer;
              src3_cdb_pend_lane[free_idx] <= dispatch_src3_cdb_defer_lane;
            end
          end

          // Slot 2 writes a distinct entry, so the allocation writes cannot collide.
          if (dispatch_fire_2) begin
            if (TRACK_INT_WRITEBACK_HINT)
              rs_writes_cdb_hint[alloc_idx_2] <= int_rs_writes_cdb(dispatch_op_2);

            rs_src1_ready[alloc_idx_2] <= dispatch_src1_ready_2 || dispatch_src1_repair_match_2;
            rs_src2_ready[alloc_idx_2] <= dispatch_src2_ready_2 || dispatch_src2_repair_match_2;
            if (HAS_SRC3) begin
              rs_src3_ready_q[alloc_idx_2] <= dispatch_src3_ready_2 || dispatch_src3_repair_match_2;
            end
            rs_use_imm[alloc_idx_2] <= dispatch_use_imm_2;
            rs_shift_uses_imm[alloc_idx_2] <= dispatch_shift_controls_2[0];
            rs_shift_imm[alloc_idx_2] <= dispatch_imm_2[5:0];
            src1_cdb_pend[alloc_idx_2] <= dispatch_src1_cdb_defer_2;
            src1_cdb_pend_lane[alloc_idx_2] <= dispatch_src1_cdb_defer_lane_2;
            src2_cdb_pend[alloc_idx_2] <= dispatch_src2_cdb_defer_2;
            src2_cdb_pend_lane[alloc_idx_2] <= dispatch_src2_cdb_defer_lane_2;
            if (HAS_SRC3) begin
              src3_cdb_pend[alloc_idx_2] <= dispatch_src3_cdb_defer_2;
              src3_cdb_pend_lane[alloc_idx_2] <= dispatch_src3_cdb_defer_lane_2;
            end
          end
        end
      end

      // CDB and repair wakeup: ready bits.
      if (i_cdb.valid || i_cdb_2.valid || i_repair_valid_1 || i_repair_valid_2 ||
        i_repair_valid_3 || i_repair_valid_4 || i_repair_valid_5 || i_repair_valid_6) begin
        for (int i = 0; i < DEPTH; i++) begin
          if (rs_valid[i]) begin
            if (!rs_src1_ready[i] &&
                ((i_cdb.valid && rs_src1_tag[i] == i_cdb.tag) ||
                 (i_cdb_2.valid && rs_src1_tag[i] == i_cdb_2.tag) ||
                 indexed_src1_repair[i] ||
                 done_repair_match(
                    rs_src1_tag[i]
                ))) begin
              rs_src1_ready[i] <= 1'b1;
            end
            if (!rs_src2_ready[i] &&
                ((i_cdb.valid && rs_src2_tag[i] == i_cdb.tag) ||
                 (i_cdb_2.valid && rs_src2_tag[i] == i_cdb_2.tag) ||
                 indexed_src2_repair[i] ||
                 done_repair_match(
                    rs_src2_tag[i]
                ))) begin
              rs_src2_ready[i] <= 1'b1;
            end
            if (HAS_SRC3 && !rs_src3_ready[i] &&
                ((i_cdb.valid && rs_src3_tag[i] == i_cdb.tag) ||
                 (i_cdb_2.valid && rs_src3_tag[i] == i_cdb_2.tag) ||
                 indexed_src3_repair[i] ||
                 done_repair_match(
                    rs_src3_tag[i]
                ))) begin
              rs_src3_ready_q[i] <= 1'b1;
            end
          end
        end
      end

      // Set ready and clear pending one cycle after a dispatch CDB match.
      // Flush can make these writes unobservable by clearing rs_valid on the
      // same edge. The newly allocated entry is still resident before this
      // edge, so delivery cannot collide with allocation into a free entry.
      for (int i = 0; i < DEPTH; i++) begin
        if (src1_cdb_pend[i]) begin
          rs_src1_ready[i] <= 1'b1;
          src1_cdb_pend[i] <= 1'b0;
        end
        if (src2_cdb_pend[i]) begin
          rs_src2_ready[i] <= 1'b1;
          src2_cdb_pend[i] <= 1'b0;
        end
        if (HAS_SRC3 && src3_cdb_pend[i]) begin
          rs_src3_ready_q[i] <= 1'b1;
          src3_cdb_pend[i]   <= 1'b0;
        end
      end

      // FWD_WAKE: the forward capture of a woken entry that did not issue.
      for (int i = 0; i < DEPTH; i++) begin
        if (src1_fwd_pend[i]) rs_src1_ready[i] <= 1'b1;
        if (src2_fwd_pend[i]) rs_src2_ready[i] <= 1'b1;
        if (HAS_SRC3 && src3_fwd_pend[i]) rs_src3_ready_q[i] <= 1'b1;
      end

    end
  end

  // Resolve write priority per source before the wide mux. Deferred CDB
  // delivery and ordinary repair share each slot's data bus.
  function automatic logic [5:0] indexed_write_select(
      input logic dispatch1, input logic dispatch2, input logic resident, input logic ready,
      input logic live0, input logic live1, input logic target1, input logic target2,
      input logic repair1, input logic repair2, input logic pending);
    logic take_c0, take_c1, take_r1, take_r2, any_resident;
    begin
      take_c0 = resident && !ready && live0;
      take_c1 = resident && !ready && !live0 && live1;
      take_r1 = resident && !ready && !live0 && !live1 && target1 && repair1;
      take_r2 = resident && !ready && !live0 && !live1 &&
          !(target1 && repair1) && target2 && repair2;
      any_resident = take_c0 || take_c1 || take_r1 || take_r2;
      indexed_write_select[0] = !pending && !any_resident && !dispatch2 && dispatch1;
      indexed_write_select[1] = !pending && !any_resident && dispatch2;
      indexed_write_select[2] = !pending && take_c0;
      indexed_write_select[3] = !pending && take_c1;
      indexed_write_select[4] = (pending && target1) || (!pending && take_r1);
      indexed_write_select[5] = (pending && !target1) || (!pending && take_r2);
    end
  endfunction

  // A bank has a pair of selects, one per dispatch slot. INT_RS banks the
  // repair choice. MEM_RS and MUL_RS bank the dispatch choice. The first
  // copy supplies any common write enable.
  localparam int unsigned WriteBanks = DUAL_ISSUE || LocalTagWrites ? 3 : 1;
  localparam int unsigned BankBits = (ValW + WriteBanks - 1) / WriteBanks;

  function automatic logic [ValW-1:0] bank_mask(
      input logic [2*WriteBanks-1:0] pair, input int unsigned lane);
    logic [WriteBanks*BankBits-1:0] mask;
    for (int bank = 0; bank < WriteBanks; bank++)
      mask[bank*BankBits+:BankBits] = {BankBits{pair[2*bank+lane]}};
    bank_mask = mask[ValW-1:0];
  endfunction

  function automatic logic [ValW-1:0] indexed_write_value(
      input logic [2*WriteBanks-1:0] dispatch, input logic [1:0] live,
      input logic [2*WriteBanks-1:0] repair,
      input logic [ValW-1:0] dispatch1, input logic [ValW-1:0] dispatch2,
      input logic [ValW-1:0] live0, input logic [ValW-1:0] live1, input logic [ValW-1:0] delivery1,
      input logic [ValW-1:0] delivery2);
    indexed_write_value =
        (bank_mask(dispatch, 0) & dispatch1) | (bank_mask(dispatch, 1) & dispatch2) |
        ({ValW{live[0]}} & live0) | ({ValW{live[1]}} & live1) |
        (bank_mask(repair, 0) & delivery1) | (bank_mask(repair, 1) & delivery2);
  endfunction

  localparam int unsigned EntryIndexWidth = $clog2(DEPTH);
  logic [DEPTH-1:0] indexed_dispatch1_write, indexed_dispatch2_write;
  (* keep = "true" *) logic [5:0] indexed_src1_write_sel[DEPTH];
  logic [ValW-1:0] indexed_src1_write_data[DEPTH];
  (* keep = "true" *) logic [5:0] indexed_src2_write_sel[DEPTH];
  logic [ValW-1:0] indexed_src2_write_data[DEPTH];
  (* keep = "true" *) logic [5:0] indexed_src3_write_sel[DEPTH];
  logic [ValW-1:0] indexed_src3_write_data[DEPTH];
`ifdef FROST_RVY
  logic [DEPTH-1:0] indexed_src1_enable, indexed_src2_enable;
  localparam int unsigned LastBank = (WriteBanks - 1) * BankBits;
  logic [WriteBanks-1:0] mul_src1_write[DEPTH], mul_src2_write[DEPTH];
`endif
  for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_indexed_value_write
`ifdef FROST_RVY
    if (LocalMulWrites) begin : gen_mul_writes
      // With slot 1 held, both speculative writes address the first
      // row. Only the paired row depends on the hold-qualified intent.
`ifdef FROST_XILINX_PRIMS
      (* keep = "true" *)
`endif
      wire first_or_waiting_1, first_or_waiting_2;
      assign first_or_waiting_1 = tag_write_1[entry] || src1_cdb_pend[entry] ||
          (rs_valid[entry] && !rs_src1_ready[entry]);
      assign first_or_waiting_2 = tag_write_1[entry] || src2_cdb_pend[entry] ||
          (rs_valid[entry] && !rs_src2_ready[entry]);
      for (genvar bank = 0; bank < WriteBanks; bank++) begin : gen_bank
`ifdef FROST_XILINX_PRIMS
        (* keep = "true" *) wire write1, write2;
        (* dont_touch = "true" *) LUT3 #(.INIT(8'hea)) u_write1 (
            .I0(first_or_waiting_1), .I1(tag_write_pair[entry]), .I2(i_intent_1), .O(write1)
        );
        (* dont_touch = "true" *) LUT3 #(.INIT(8'hea)) u_write2 (
            .I0(first_or_waiting_2), .I1(tag_write_pair[entry]), .I2(i_intent_1), .O(write2)
        );
        assign mul_src1_write[entry][bank] = write1;
        assign mul_src2_write[entry][bank] = write2;
`else
        assign mul_src1_write[entry][bank] =
            first_or_waiting_1 || (tag_write_pair[entry] && i_intent_1);
        assign mul_src2_write[entry][bank] =
            first_or_waiting_2 || (tag_write_pair[entry] && i_intent_1);
`endif
      end
    end else begin : gen_other_writes
      assign mul_src1_write[entry] = '0;
      assign mul_src2_write[entry] = '0;
    end
    if (ALLOC_INDEXED_REPAIR && SPECULATIVE_DATA_WRITES && !HAS_SRC3 && !FWD_WAKE)
        begin : gen_prefill_enable
      // Give a waiting operand a write every cycle. With no qualified
      // source the masked data bus is zero, including the capability tag.
      // Only the original wakeup or deferred delivery sets ready. Keeping
      // the qualification on data preserves live and repair priority when
      // an uncached store response delays the staged load.
      wire dispatch_write = BROADCAST_FREE_SOURCE_VALUES ? !rs_valid[entry] :
          indexed_dispatch1_write[entry] || indexed_dispatch2_write[entry];
      assign indexed_src1_enable[entry] = LocalMulWrites ? mul_src1_write[entry][0] :
          dispatch_write || src1_cdb_pend[entry] || (rs_valid[entry] && !rs_src1_ready[entry]);
      assign indexed_src2_enable[entry] = LocalMulWrites ? mul_src2_write[entry][0] :
          dispatch_write || src2_cdb_pend[entry] || (rs_valid[entry] && !rs_src2_ready[entry]);
`ifndef SYNTHESIS
      always_ff @(posedge i_clk) begin
        if (reset_seen_q && i_rst_n) begin
          // Unnamed assertions give each generated row distinct cells in Yosys.
          assert (indexed_src1_enable[entry] == ((|indexed_src1_write_sel[entry]) ||
              (rs_valid[entry] && !rs_src1_ready[entry])));
          assert (indexed_src2_enable[entry] == ((|indexed_src2_write_sel[entry]) ||
              (rs_valid[entry] && !rs_src2_ready[entry])));
          if (indexed_src1_enable[entry] && !(|indexed_src1_write_sel[entry])) begin
            assert (indexed_src1_write_data[entry] == '0);
          end
          if (indexed_src2_enable[entry] && !(|indexed_src2_write_sel[entry])) begin
            assert (indexed_src2_write_data[entry] == '0);
          end
          // A waiting value cannot feed either issue port. A same-cycle
          // wakeup must supply its own value instead.
          if ((issue_fire && issue_idx == EntryIndexWidth'(entry)) ||
              (issue_fire_2 && issue_sel_2[entry])) begin
            assert (rs_src1_ready[entry] || src1_cdb_bypass[entry] ||
                src1_cdb_bypass_l1[entry] || (src1_repair_sel[entry] != '0) ||
                (((issue_fire && issue_idx == EntryIndexWidth'(entry)) || B2B_PORT1) &&
                 (src1_b2b_0[entry] || src1_b2b_1[entry])));
            assert (rs_src2_ready[entry] || src2_cdb_bypass[entry] ||
                src2_cdb_bypass_l1[entry] || (src2_repair_sel[entry] != '0) ||
                (((issue_fire && issue_idx == EntryIndexWidth'(entry)) || B2B_PORT1) &&
                 (src2_b2b_0[entry] || src2_b2b_1[entry])));
          end
        end
      end
`endif
    end else begin : gen_selected_enable
      assign indexed_src1_enable[entry] = |indexed_src1_write_sel[entry];
      assign indexed_src2_enable[entry] = |indexed_src2_write_sel[entry];
    end
`endif
    if (ALLOC_INDEXED_REPAIR) begin : gen_enabled
      wire [2*WriteBanks-1:0] src1_delivery_sel, src2_delivery_sel;
      wire [2*WriteBanks-1:0] src1_dispatch_sel, src2_dispatch_sel;
      if (LocalTagWrites) begin : gen_row_dispatch
        // A prefill can select slot 2 only on a free row, even when the
        // binary selector falls back to zero.
        assign indexed_dispatch1_write[entry] = BROADCAST_FREE_SOURCE_VALUES ?
            (!rs_valid[entry] && !tag_write_2[entry]) : tag_write_1[entry];
        assign indexed_dispatch2_write[entry] = BROADCAST_FREE_SOURCE_VALUES ?
            (!rs_valid[entry] && tag_write_2[entry]) : tag_write_2[entry];
`ifndef SYNTHESIS
        always_ff @(posedge i_clk) begin
          if (reset_seen_q && i_rst_n) begin
            assert (tag_write_1[entry] ==
                (data_write_1_en && free_idx == EntryIndexWidth'(entry)));
            assert (tag_write_2[entry] ==
                (data_write_2_en && alloc_idx_2 == EntryIndexWidth'(entry)));
            if (BROADCAST_FREE_SOURCE_VALUES)
              assert (indexed_dispatch2_write[entry] == alloc_sel_2[entry]);
          end
        end
`endif
      end else
`ifdef FROST_RVY
      if (BROADCAST_FREE_SOURCE_VALUES && SPECULATIVE_DATA_WRITES) begin : gen_prefill_masks
        // Check available space before slot 1 intent selects the row.
        // Keep the full-for-two check even for the index-zero fallback.
        (* keep = "true" *) wire alone;
        (* keep = "true" *) wire paired;
        assign alone = !full && none_free_below[entry];
        assign paired = !full_for_2 && one_free_below[entry];
        wire second = i_intent_1 ? paired : alone;
        assign indexed_dispatch1_write[entry] = !rs_valid[entry] && !second;
        assign indexed_dispatch2_write[entry] = !rs_valid[entry] && second;
`ifndef SYNTHESIS
        always_ff @(posedge i_clk) begin
          if (reset_seen_q && i_rst_n) begin
            assert (second == alloc_sel_2[entry]);
          end
        end
`endif
      end else
`endif
      begin : gen_dispatch_masks
        assign indexed_dispatch1_write[entry] = BROADCAST_FREE_SOURCE_VALUES ?
            (!rs_valid[entry] && !alloc_sel_2[entry]) :
            (data_write_1_en && free_idx == EntryIndexWidth'(entry));
        assign indexed_dispatch2_write[entry] = BROADCAST_FREE_SOURCE_VALUES ?
            (!rs_valid[entry] && alloc_sel_2[entry]) :
            (data_write_2_en && alloc_idx_2 == EntryIndexWidth'(entry));
      end
`ifndef FROST_XILINX_PRIMS
      assign indexed_src1_write_sel[entry] = indexed_write_select(
          indexed_dispatch1_write[entry],
          indexed_dispatch2_write[entry],
          rs_valid[entry],
          rs_src1_ready[entry],
          i_cdb.valid && rs_src1_tag[entry] == i_cdb.tag,
          i_cdb_2.valid && rs_src1_tag[entry] == i_cdb_2.tag,
          repair_slot1_target_q[entry],
          repair_slot2_target_q[entry],
          i_repair_valid_1,
          i_repair_valid_4,
          src1_cdb_pend[entry]
      );
      assign src1_dispatch_sel = {WriteBanks{indexed_src1_write_sel[entry][1:0]}};
      assign src1_delivery_sel = {WriteBanks{indexed_src1_write_sel[entry][5:4]}};
`endif
      assign indexed_src1_write_data[entry] = indexed_write_value(
          src1_dispatch_sel,
          indexed_src1_write_sel[entry][3:2],
          src1_delivery_sel,
          dispatch_src1_stored_value,
          dispatch_src1_stored_value_2,
          i_cdb.value,
          i_cdb_2.value,
          indexed_delivery_1,
          indexed_delivery_4
      );
`ifndef FROST_XILINX_PRIMS
      assign indexed_src2_write_sel[entry] = indexed_write_select(
          indexed_dispatch1_write[entry],
          indexed_dispatch2_write[entry],
          rs_valid[entry],
          rs_src2_ready[entry],
          i_cdb.valid && rs_src2_tag[entry] == i_cdb.tag,
          i_cdb_2.valid && rs_src2_tag[entry] == i_cdb_2.tag,
          repair_slot1_target_q[entry],
          repair_slot2_target_q[entry],
          i_repair_valid_2,
          i_repair_valid_5,
          src2_cdb_pend[entry]
      );
      assign src2_dispatch_sel = {WriteBanks{indexed_src2_write_sel[entry][1:0]}};
      assign src2_delivery_sel = {WriteBanks{indexed_src2_write_sel[entry][5:4]}};
`endif
      assign indexed_src2_write_data[entry] = indexed_write_value(
          src2_dispatch_sel,
          indexed_src2_write_sel[entry][3:2],
          src2_delivery_sel,
          dispatch_src2_stored_value,
          dispatch_src2_stored_value_2,
          i_cdb.value,
          i_cdb_2.value,
          indexed_delivery_2,
          indexed_delivery_5
      );
`ifdef FROST_XILINX_PRIMS
      // Repair-valid arrives after the ROB lookup. Prepare the resident/CDB
      // priority first, then apply both repair channels in each final select
      // LUT. Pending delivery retains priority over every other write.
      for (genvar source_index = 0; source_index < (HAS_SRC3 ? 3 : 2);
          source_index++) begin : gen_native_select
        wire ready, pending, repair1, repair2;
        wire [ReorderBufferTagWidth-1:0] tag;
        wire [5:0] selected;
        localparam int unsigned RepairBanks = DUAL_ISSUE && source_index < 2 ? WriteBanks : 1;
        localparam int unsigned DispatchBanks = LocalTagWrites ? WriteBanks : 1;
        (* keep = "true" *) wire [2*RepairBanks-1:0] delivery_sel;
        (* keep = "true" *) wire [2*DispatchBanks-1:0] dispatch_sel;
        assign selected[1:0] = dispatch_sel[1:0];
        assign selected[5:4] = delivery_sel[1:0];
        wire live0 = i_cdb.valid && tag == i_cdb.tag;
        wire live1 = i_cdb_2.valid && tag == i_cdb_2.tag;
        (* keep = "true" *) wire resident_wait;
        assign resident_wait = rs_valid[entry] && !ready;
        (* keep = "true" *) wire repair1_possible;
        assign repair1_possible = !pending && resident_wait &&
            !live0 && !live1 && repair_slot1_target_q[entry];
        (* keep = "true" *) wire repair2_possible;
        assign repair2_possible = !pending && resident_wait &&
            !live0 && !live1 && repair_slot2_target_q[entry];
        (* keep = "true" *) wire pending1;
        assign pending1 = pending && repair_slot1_target_q[entry];
        (* keep = "true" *) wire pending2;
        assign pending2 = pending && !repair_slot1_target_q[entry];
        if (source_index == 0) begin : gen_source1
          assign ready = rs_src1_ready[entry];
          assign pending = src1_cdb_pend[entry];
          assign repair1 = i_repair_valid_1;
          assign repair2 = i_repair_valid_4;
          assign tag = rs_src1_tag[entry];
          assign indexed_src1_write_sel[entry] = selected;
          assign src1_delivery_sel = {(WriteBanks/RepairBanks){delivery_sel}};
          assign src1_dispatch_sel = {(WriteBanks/DispatchBanks){dispatch_sel}};
        end else if (source_index == 1) begin : gen_source2
          assign ready = rs_src2_ready[entry];
          assign pending = src2_cdb_pend[entry];
          assign repair1 = i_repair_valid_2;
          assign repair2 = i_repair_valid_5;
          assign tag = rs_src2_tag[entry];
          assign indexed_src2_write_sel[entry] = selected;
          assign src2_delivery_sel = {(WriteBanks/RepairBanks){delivery_sel}};
          assign src2_dispatch_sel = {(WriteBanks/DispatchBanks){dispatch_sel}};
        end else begin : gen_source3
          assign ready = rs_src3_ready_q[entry];
          assign pending = src3_cdb_pend[entry];
          assign repair1 = i_repair_valid_3;
          assign repair2 = i_repair_valid_6;
          assign tag = rs_src3_tag[entry];
          assign indexed_src3_write_sel[entry] = selected;
        end
`ifdef FROST_RVY
        if (BROADCAST_FREE_SOURCE_VALUES) begin : gen_prefill
          // The dispatch masks already exclude occupied rows, the
          // only rows that can take a live broadcast or a repair.
          if (LocalTagWrites) begin : gen_row
            // Slot 2 owns the chosen row. Neither prefill can take a
            // resident row or displace a pending delivery.
            for (genvar bank = 0; bank < DispatchBanks; bank++) begin : gen_dispatch_bank
              (* dont_touch = "true" *) LUT3 #(.INIT(8'h01)) u_dispatch1 (
                  .I0(tag_write_2[entry]), .I1(rs_valid[entry]), .I2(pending),
                  .O(dispatch_sel[2*bank])
              );
              (* dont_touch = "true" *) LUT3 #(.INIT(8'h02)) u_dispatch2 (
                  .I0(tag_write_2[entry]), .I1(rs_valid[entry]), .I2(pending),
                  .O(dispatch_sel[2*bank+1])
              );
            end
          end else begin : gen_single
            assign dispatch_sel[0] = !pending && indexed_dispatch1_write[entry];
            assign dispatch_sel[1] = !pending && indexed_dispatch2_write[entry];
          end
        end else begin : gen_indexed
`endif
        (* keep = "true" *) wire resident_live;
        assign resident_live = resident_wait && (live0 || live1);
        (* keep = "true" *) wire dispatch1_possible;
        assign dispatch1_possible = !pending && !resident_live &&
            !indexed_dispatch2_write[entry] && indexed_dispatch1_write[entry];
        (* keep = "true" *) wire dispatch2_possible;
        assign dispatch2_possible = !pending && !resident_live &&
            indexed_dispatch2_write[entry];
        (* keep = "true" *) wire repair1_blocks;
        assign repair1_blocks = resident_wait && repair_slot1_target_q[entry];
        (* keep = "true" *) wire repair2_blocks;
        assign repair2_blocks = resident_wait && repair_slot2_target_q[entry];
        for (genvar bank = 0; bank < DispatchBanks; bank++) begin : gen_dispatch_bank
          (* dont_touch = "true" *) LUT5 #(.INIT(32'h002a2a2a)) u_dispatch1 (
              .I0(dispatch1_possible), .I1(repair1_blocks), .I2(repair1),
              .I3(repair2_blocks), .I4(repair2), .O(dispatch_sel[2*bank])
          );
          (* dont_touch = "true" *) LUT5 #(.INIT(32'h002a2a2a)) u_dispatch2 (
              .I0(dispatch2_possible), .I1(repair1_blocks), .I2(repair1),
              .I3(repair2_blocks), .I4(repair2), .O(dispatch_sel[2*bank+1])
          );
        end
`ifdef FROST_RVY
        end
`endif
        assign selected[2] = !pending && resident_wait && live0;
        assign selected[3] = !pending && resident_wait && !live0 && live1;
        for (genvar bank = 0; bank < RepairBanks; bank++) begin : gen_repair_bank
          (* dont_touch = "true" *) LUT3 #(.INIT(8'hea)) u_repair1 (
              .I0(pending1), .I1(repair1_possible), .I2(repair1), .O(delivery_sel[2*bank])
          );
          (* dont_touch = "true" *) LUT5 #(.INIT(32'haaeaeaea)) u_repair2 (
              .I0(pending2), .I1(repair2_possible), .I2(repair2),
              .I3(repair_slot1_target_q[entry]), .I4(repair1), .O(delivery_sel[2*bank+1])
          );
        end
      end
`endif
      if (HAS_SRC3) begin : gen_src3
`ifndef FROST_XILINX_PRIMS
        assign indexed_src3_write_sel[entry] = indexed_write_select(
            indexed_dispatch1_write[entry],
            indexed_dispatch2_write[entry],
            rs_valid[entry],
            rs_src3_ready[entry],
            i_cdb.valid && rs_src3_tag[entry] == i_cdb.tag,
            i_cdb_2.valid && rs_src3_tag[entry] == i_cdb_2.tag,
            repair_slot1_target_q[entry],
            repair_slot2_target_q[entry],
            i_repair_valid_3,
            i_repair_valid_6,
            src3_cdb_pend[entry]
        );
`endif
        assign indexed_src3_write_data[entry] = indexed_write_value(
            {WriteBanks{indexed_src3_write_sel[entry][1:0]}},
            indexed_src3_write_sel[entry][3:2],
            {WriteBanks{indexed_src3_write_sel[entry][5:4]}},
            dispatch_src3_stored_value,
            dispatch_src3_stored_value_2,
            i_cdb.value,
            i_cdb_2.value,
            indexed_delivery_3,
            indexed_delivery_6
        );
      end else begin : gen_no_src3
        assign indexed_src3_write_sel[entry]  = '0;
        assign indexed_src3_write_data[entry] = '0;
      end
    end else begin : gen_disabled
      assign indexed_dispatch1_write[entry] = 1'b0;
      assign indexed_dispatch2_write[entry] = 1'b0;
      assign indexed_src1_write_sel[entry]  = '0;
      assign indexed_src1_write_data[entry] = '0;
      assign indexed_src2_write_sel[entry]  = '0;
      assign indexed_src2_write_data[entry] = '0;
      assign indexed_src3_write_sel[entry]  = '0;
      assign indexed_src3_write_data[entry] = '0;
    end
  end

  // --- Data signals (no reset) ---
  always_ff @(posedge i_clk) begin
    // Speculative issue-tag writes complement tags for slots not targeting
    // this RS, preventing merging with the normal bank. Committed writes
    // always use normal tags. Slot 2 wins when it shares free_idx with a
    // speculative slot-1 write.
    if (ISSUE_CDB_TAG_SHADOW) begin
      if (data_write_1_en) begin
        rs_src1_issue_tag[free_idx] <= i_intent_1 ? dispatch_src1_tag : ~dispatch_src1_tag;
        rs_src2_issue_tag[free_idx] <= i_intent_1 ? dispatch_src2_tag : ~dispatch_src2_tag;
      end
      if (data_write_2_en) begin
        rs_src1_issue_tag[alloc_idx_2] <=
            dispatch_valid_2 ? dispatch_src1_tag_2 : ~dispatch_src1_tag_2;
        rs_src2_issue_tag[alloc_idx_2] <=
            dispatch_valid_2 ? dispatch_src2_tag_2 : ~dispatch_src2_tag_2;
      end
    end

    // Generic and indexed modes apply the same source writes. In broadcast
    // mode, free entries get slot 1's values except at the slot-2 target.
    // Only allocated entries become valid; other prefills remain unobservable.
    // alloc_sel_2 must equal data_write_2_en && alloc_idx_2 == i for every
    // free entry. Use its direct mask for timing.
    if (BROADCAST_FREE_SOURCE_VALUES && !ALLOC_INDEXED_REPAIR) begin
      for (int i = 0; i < DEPTH; i++) begin
        if (!rs_valid[i]) begin
          if (alloc_sel_2[i]) begin
            rs_src1_value[i] <= dispatch_src1_stored_value_2;
            rs_src2_value[i] <= dispatch_src2_stored_value_2;
            if (HAS_SRC3) rs_src3_value[i] <= dispatch_src3_stored_value_2;
          end else begin
            rs_src1_value[i] <= dispatch_src1_stored_value;
            rs_src2_value[i] <= dispatch_src2_stored_value;
            if (HAS_SRC3) rs_src3_value[i] <= dispatch_src3_stored_value;
          end
        end
      end
    end

    if (LocalTagWrites) begin
      for (int row = 0; row < DEPTH; row++) begin
        // Both slots may prefill the first row. The second slot wins.
        if (tag_write_1[row] || tag_write_2[row]) begin
          rs_rob_tag[row] <= tag_write_2[row] ? dispatch_rob_tag_2 : dispatch_rob_tag;
          rs_src1_tag[row] <= tag_write_2[row] ? dispatch_src1_tag_2 : dispatch_src1_tag;
          rs_src2_tag[row] <= tag_write_2[row] ? dispatch_src2_tag_2 : dispatch_src2_tag;
          rs_is_branch_class[row] <= tag_write_2[row] ?
              dispatch_is_branch_class_2 : dispatch_is_branch_class;
          rs_is_divide[row] <= tag_write_2[row] ? dispatch_is_divide_2 : dispatch_is_divide;
        end
      end
    end else if (data_write_1_en) begin
      rs_rob_tag[free_idx] <= dispatch_rob_tag;
      rs_is_branch_class[free_idx] <= dispatch_is_branch_class;
      rs_is_divide[free_idx] <= dispatch_is_divide;

      rs_src1_tag[free_idx] <= dispatch_src1_tag;
      if (!BROADCAST_FREE_SOURCE_VALUES && !ALLOC_INDEXED_REPAIR)
        rs_src1_value[free_idx] <= dispatch_src1_stored_value;

      rs_src2_tag[free_idx] <= dispatch_src2_tag;
      if (!BROADCAST_FREE_SOURCE_VALUES && !ALLOC_INDEXED_REPAIR)
        rs_src2_value[free_idx] <= dispatch_src2_stored_value;

      // Source 3 (FMA only)
      if (HAS_SRC3) begin
        rs_src3_tag[free_idx] <= dispatch_src3_tag;
        if (!BROADCAST_FREE_SOURCE_VALUES && !ALLOC_INDEXED_REPAIR)
          rs_src3_value[free_idx] <= dispatch_src3_stored_value;
      end
    end

    // Dispatch resolves intra-bundle RAW dependencies before either slot
    // reaches the station.
    if (!LocalTagWrites && data_write_2_en) begin
      rs_rob_tag[alloc_idx_2] <= dispatch_rob_tag_2;
      rs_is_branch_class[alloc_idx_2] <= dispatch_is_branch_class_2;
      rs_is_divide[alloc_idx_2] <= dispatch_is_divide_2;

      rs_src1_tag[alloc_idx_2] <= dispatch_src1_tag_2;
      if (!BROADCAST_FREE_SOURCE_VALUES && !ALLOC_INDEXED_REPAIR)
        rs_src1_value[alloc_idx_2] <= dispatch_src1_stored_value_2;

      rs_src2_tag[alloc_idx_2] <= dispatch_src2_tag_2;
      if (!BROADCAST_FREE_SOURCE_VALUES && !ALLOC_INDEXED_REPAIR)
        rs_src2_value[alloc_idx_2] <= dispatch_src2_stored_value_2;

      if (HAS_SRC3) begin
        rs_src3_tag[alloc_idx_2] <= dispatch_src3_tag_2;
        if (!BROADCAST_FREE_SOURCE_VALUES && !ALLOC_INDEXED_REPAIR)
          rs_src3_value[alloc_idx_2] <= dispatch_src3_stored_value_2;
      end
    end

    // CDB and repair wakeup: source values.
    if (!ALLOC_INDEXED_REPAIR && (i_cdb.valid || i_cdb_2.valid ||
        i_repair_valid_1 || i_repair_valid_2 || i_repair_valid_3 ||
        i_repair_valid_4 || i_repair_valid_5 || i_repair_valid_6)) begin
      for (int i = 0; i < DEPTH; i++) begin
        if (rs_valid[i]) begin
          if (!rs_src1_ready[i] && i_cdb.valid && rs_src1_tag[i] == i_cdb.tag) begin
            rs_src1_value[i] <= i_cdb.value;
          end else if (!rs_src1_ready[i] && i_cdb_2.valid && rs_src1_tag[i] == i_cdb_2.tag) begin
            rs_src1_value[i] <= i_cdb_2.value;
          end else if (!rs_src1_ready[i] && done_repair_match(rs_src1_tag[i])) begin
            rs_src1_value[i] <= done_repair_value(rs_src1_tag[i]);
          end

          if (!rs_src2_ready[i] && i_cdb.valid && rs_src2_tag[i] == i_cdb.tag) begin
            rs_src2_value[i] <= i_cdb.value;
          end else if (!rs_src2_ready[i] && i_cdb_2.valid && rs_src2_tag[i] == i_cdb_2.tag) begin
            rs_src2_value[i] <= i_cdb_2.value;
          end else if (!rs_src2_ready[i] && done_repair_match(rs_src2_tag[i])) begin
            rs_src2_value[i] <= done_repair_value(rs_src2_tag[i]);
          end

          if (HAS_SRC3 && !rs_src3_ready[i] && i_cdb.valid && rs_src3_tag[i] == i_cdb.tag) begin
            rs_src3_value[i] <= i_cdb.value;
          end else if (HAS_SRC3 && !rs_src3_ready[i] && i_cdb_2.valid &&
                       rs_src3_tag[i] == i_cdb_2.tag) begin
            rs_src3_value[i] <= i_cdb_2.value;
          end else if (HAS_SRC3 && !rs_src3_ready[i] && done_repair_match(rs_src3_tag[i])) begin
            rs_src3_value[i] <= done_repair_value(rs_src3_tag[i]);
          end
        end
      end
    end

    // Capture CDB lane values every cycle; pending flags qualify their use
    // for deferred delivery.
    cdb0_value_q <= i_cdb.value;
    cdb1_value_q <= i_cdb_2.value;

    // Indexed stations use the shared selects; generic stations apply
    // deferred delivery last.
    for (int i = 0; i < DEPTH; i++) begin
      if (ALLOC_INDEXED_REPAIR) begin
`ifdef FROST_RVY
        if (LocalMulWrites) begin
          for (int bank = 0; bank < int'(WriteBanks) - 1; bank++) begin
            if (mul_src1_write[i][bank])
              rs_src1_value[i][bank*BankBits+:BankBits] <=
                  indexed_src1_write_data[i][bank*BankBits+:BankBits];
            if (mul_src2_write[i][bank])
              rs_src2_value[i][bank*BankBits+:BankBits] <=
                  indexed_src2_write_data[i][bank*BankBits+:BankBits];
          end
          if (mul_src1_write[i][WriteBanks-1])
            rs_src1_value[i][ValW-1:LastBank] <= indexed_src1_write_data[i][ValW-1:LastBank];
          if (mul_src2_write[i][WriteBanks-1])
            rs_src2_value[i][ValW-1:LastBank] <= indexed_src2_write_data[i][ValW-1:LastBank];
        end else begin
          if (indexed_src1_enable[i]) rs_src1_value[i] <= indexed_src1_write_data[i];
          if (indexed_src2_enable[i]) rs_src2_value[i] <= indexed_src2_write_data[i];
        end
`else
        if (|indexed_src1_write_sel[i]) rs_src1_value[i] <= indexed_src1_write_data[i];
        if (|indexed_src2_write_sel[i]) rs_src2_value[i] <= indexed_src2_write_data[i];
`endif
        if (HAS_SRC3 && (|indexed_src3_write_sel[i]))
          rs_src3_value[i] <= indexed_src3_write_data[i];
      end else begin
        if (src1_cdb_pend[i])
          rs_src1_value[i] <= src1_cdb_pend_lane[i] ? cdb1_value_q : cdb0_value_q;
        if (src2_cdb_pend[i])
          rs_src2_value[i] <= src2_cdb_pend_lane[i] ? cdb1_value_q : cdb0_value_q;
        if (HAS_SRC3 && src3_cdb_pend[i])
          rs_src3_value[i] <= src3_cdb_pend_lane[i] ? cdb1_value_q : cdb0_value_q;
      end
      if (src1_fwd_pend[i]) rs_src1_value[i] <= ValW'(i_fwd_value);
      if (src2_fwd_pend[i]) rs_src2_value[i] <= ValW'(i_fwd_value);
      if (HAS_SRC3 && src3_fwd_pend[i]) rs_src3_value[i] <= ValW'(i_fwd_value);
    end
  end

  // ===========================================================================
  // Stage 2 Pipeline Register: Sequential Logic
  // ===========================================================================
  // stage2_valid keeps the reset, flush, issue_fire and accept terms below:
  // it sets on issue_fire and clears on reset, on a flush that covers the
  // packet, and on stage2_accept without a refill. The payload registers
  // after it load on every fu_ready cycle instead (see the comment there).
  // These keep the issue_fire load, so they hold the last issued packet's
  // value while stage 2 is empty:
  //   - The divider issue gate reads stage2_op even while the stage is empty.
  //   - The wrapper qualifies stage2_is_jalr with stage2_valid, as it does
  //     for stage2_is_sc and the branch predicate and payload tag copies.

  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      stage2_valid <= 1'b0;
    end else if (stage2_should_flush) begin
      // Flush squash: clear stage2. No refill is possible here because
      // issue_fire is suppressed during flush (!i_flush_all && !i_flush_en).
      stage2_valid <= 1'b0;
    end else if (issue_fire) begin
      // Load on empty fill or simultaneous acceptance and refill.
      stage2_valid <= 1'b1;
    end else if (stage2_accept) begin
      // Consumed by FU with no new entry ready: go empty.
      stage2_valid <= 1'b0;
    end
    // else: stage2_valid && !stage2_accept && !stage2_should_flush: hold while blocked.
  end

  // B2B_WAKEUP lane 0: register copies of stage2_valid &&
  // stage2_writes_cdb_hint, with stage2_valid's load terms, and of
  // stage2_rob_tag, with its fu_ready load. With external lanes, every
  // copy of each lane is INT_RS's copy on the inputs.
  if (B2B_WAKEUP && B2B_EXTERNAL_LANES) begin : gen_b2b_external_lanes
    assign b2b_valid_bank_0 = {B2bCopies{i_b2b_lane_valid[0]}};
    assign b2b_valid_bank_1 = {B2bCopies{i_b2b_lane_valid[1]}};
    assign b2b_tag_bank_0 = {B2bCopies{i_b2b_lane_tag[0]}};
    assign b2b_tag_bank_1 = {B2bCopies{i_b2b_lane_tag[1]}};
  end else if (B2B_WAKEUP) begin : gen_b2b_lane_0
    always_ff @(posedge i_clk) begin
      for (int bank = 0; bank < int'(B2bCopies); bank++) begin
        if (!i_rst_n || stage2_should_flush) b2b_valid_bank_0[bank] <= 1'b0;
        else if (issue_fire)
          b2b_valid_bank_0[bank] <= TRACK_INT_WRITEBACK_HINT && primary_issue_hint;
        else if (stage2_accept) b2b_valid_bank_0[bank] <= 1'b0;
        if (fu_ready) b2b_tag_bank_0[bank] <= primary_issue_tag;
      end
    end
  end else begin : gen_no_b2b_lane_0
    assign b2b_valid_bank_0 = '0;
    assign b2b_tag_bank_0 = '0;
  end

  // FWD_WAKE: a woken source of an entry that stays resident (not issued
  // this cycle, no flush) captures i_fwd_value on the next edge. Dispatch
  // cannot target the entry then, since it is still valid.
  logic [DEPTH-1:0] fwd_stays;
  always_comb begin
    for (int i = 0; i < DEPTH; i++)
      fwd_stays[i] = !(issue_fire && issue_idx == $clog2(DEPTH)'(i)) && !i_flush_all && !i_flush_en;
  end
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || !FWD_WAKE) begin
      src1_fwd_pend <= '0;
      src2_fwd_pend <= '0;
      src3_fwd_pend <= '0;
    end else begin
      src1_fwd_pend <= src1_fwd_wake & fwd_stays;
      src2_fwd_pend <= src2_fwd_wake & fwd_stays;
      src3_fwd_pend <= src3_fwd_wake & fwd_stays;
    end
  end

  // FWD_WAKE: the first cycle after an issue edge, and the forwarded result
  // captured at its end for a packet that is still held.
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) stage2_fwd_first_q <= 1'b0;
    else stage2_fwd_first_q <= FWD_WAKE && issue_fire;
    if (stage2_fwd_first_q) stage2_fwd_value_q <= i_fwd_value;
  end
  // Stage2 payload: no reset, and it loads on every cycle with fu_ready.
  // Every reader takes it only while stage2_valid is set, and the payload
  // equals the issue_fire capture whenever stage2_valid is set:
  //   - issue_fire implies fu_ready, so each issue loads the same values;
  //   - with fu_ready and no issue_fire, stage2 is empty, accepted or
  //     flushed, so stage2_valid is clear after the edge;
  //   - without fu_ready the payload holds, as a blocked packet needs.
  // The flush terms (flush_en replicas, the stage2 age compare) and the
  // ready scan leave the payload enable.
`ifdef RS_STAGE2_PAYLOAD_HAVOC
  (* anyseq *) logic [$bits({
      stage2_rob_tag, stage2_is_divide, stage2_src1_value, stage2_src2_value,
      stage2_src1_bypass_mask, stage2_src2_bypass_mask, stage2_src1_bypass_mask_l1,
      stage2_src2_bypass_mask_l1, stage2_src3_value, stage2_src3_bypass_mask,
      stage2_src3_bypass_mask_l1, stage2_cdb_value, stage2_cdb_value_l1, stage2_imm,
      stage2_jalr_imm, stage2_use_imm, stage2_writes_cdb_hint, stage2_rm, stage2_predicted_taken,
      stage2_predicted_target_ok, stage2_is_compressed, stage2_is_fp_mem, stage2_mem_needs_lq,
      stage2_mem_needs_sq, stage2_mem_size, stage2_mem_signed, stage2_csr_addr, stage2_csr_imm,
      stage2_has_checkpoint, stage2_checkpoint_id, stage2_is_call, stage2_is_return,
      stage2_is_branch_class, stage2_is_jal, stage2_branch_op
  })-1:0] f_stage2_havoc;
`endif
  always_ff @(posedge i_clk) begin
    if (fu_ready) begin
      stage2_rob_tag <= primary_issue_tag;
      stage2_is_divide <= primary_issue_divide;
      if (CAPTURE_PRIMARY_EFFECTIVE_OPERANDS) begin
        stage2_src1_fwd_mask <= '0;
        stage2_src2_fwd_mask <= '0;
        stage2_src1_value <= issue_src1_final;
        stage2_src2_value <= issue_src2_final;
      end else begin
        // Store resident, repair or back-to-back data and bypass masks. The
        // output mux uses the captured CDB lane value for bypassed sources; a
        // source woken by a back-to-back lane has no bypass mask.
        stage2_src1_value <= issue_src1_b2b_0 ? i_b2b_value : issue_src1_b2b_1 ? i_b2b_value_2 :
            (src1_repair_sel[issue_idx] != 3'd0) ? repair_value_for_sel(
            src1_repair_sel[issue_idx]
        ) : rs_src1_value[issue_idx];
        stage2_src2_value <= issue_src2_b2b_0 ? i_b2b_value : issue_src2_b2b_1 ? i_b2b_value_2 :
            (src2_repair_sel[issue_idx] != 3'd0) ? repair_value_for_sel(
            src2_repair_sel[issue_idx]
        ) : rs_src2_value[issue_idx];
        stage2_src1_bypass_mask <= {ValW{src1_cdb_bypass[issue_idx]}};
        stage2_src2_bypass_mask <= {ValW{src2_cdb_bypass[issue_idx]}};
        stage2_src1_bypass_mask_l1 <= {ValW{src1_cdb_bypass_l1[issue_idx]}};
        stage2_src2_bypass_mask_l1 <= {ValW{src2_cdb_bypass_l1[issue_idx]}};
        stage2_src1_fwd_mask <= {ValW{src1_fwd_wake[issue_idx]}};
        stage2_src2_fwd_mask <= {ValW{src2_fwd_wake[issue_idx]}};
      end
      if (!HAS_SRC3) stage2_src3_fwd_mask <= '0;
      if (HAS_SRC3) begin
        stage2_src3_value <= (src3_repair_sel[issue_idx] != 3'd0) ? repair_value_for_sel(
            src3_repair_sel[issue_idx]
        ) : rs_src3_value[issue_idx];
        stage2_src3_bypass_mask <= {ValW{src3_cdb_bypass[issue_idx]}};
        stage2_src3_bypass_mask_l1 <= {ValW{src3_cdb_bypass_l1[issue_idx]}};
        stage2_src3_fwd_mask <= {ValW{src3_fwd_wake[issue_idx]}};
      end
      stage2_cdb_value <= i_cdb.value;
      stage2_cdb_value_l1 <= i_cdb_2.value;
      stage2_imm <= pl_imm;
      stage2_jalr_imm <= pl_jalr_imm;
      stage2_use_imm <= primary_issue_use_imm;
      stage2_writes_cdb_hint <= TRACK_INT_WRITEBACK_HINT ? primary_issue_hint : 1'b0;
      stage2_rm <= pl_rm;
      stage2_predicted_taken <= pl_predicted_taken;
      stage2_predicted_target_ok <= pl_predicted_target_ok;
      stage2_is_compressed <= pl_is_compressed;
      stage2_is_fp_mem <= pl_is_fp_mem;
      stage2_mem_needs_lq <= pl_mem_needs_lq;
      stage2_mem_needs_sq <= pl_mem_needs_sq;
      stage2_mem_size <= riscv_pkg::mem_size_e'(pl_mem_size_bits);
      stage2_mem_signed <= pl_mem_signed;
      stage2_csr_addr <= pl_csr_addr;
      stage2_csr_imm <= pl_csr_imm;
      stage2_has_checkpoint <= pl_has_checkpoint;
      stage2_checkpoint_id <= pl_checkpoint_id;
      stage2_is_call <= pl_is_call;
      stage2_is_return <= pl_is_return;
      stage2_is_branch_class <= pl_is_branch_class;
      stage2_is_jal <= pl_is_jal;
      stage2_branch_op <= riscv_pkg::branch_taken_op_e'(pl_branch_op_bits);
    end
`ifdef RS_STAGE2_PAYLOAD_HAVOC
    // Formal payload twin only (rs_payload_twin.sby): a stage2 that holds no
    // packet after this edge takes an arbitrary payload.
    if (!issue_fire && (!stage2_valid || fu_ready || stage2_should_flush)) begin
      {
        stage2_rob_tag, stage2_is_divide, stage2_src1_value, stage2_src2_value,
        stage2_src1_bypass_mask, stage2_src2_bypass_mask, stage2_src1_bypass_mask_l1,
        stage2_src2_bypass_mask_l1, stage2_src3_value, stage2_src3_bypass_mask,
        stage2_src3_bypass_mask_l1, stage2_cdb_value, stage2_cdb_value_l1, stage2_imm,
        stage2_jalr_imm, stage2_use_imm, stage2_writes_cdb_hint, stage2_rm,
        stage2_predicted_taken, stage2_predicted_target_ok, stage2_is_compressed,
        stage2_is_fp_mem, stage2_mem_needs_lq, stage2_mem_needs_sq, stage2_mem_size,
        stage2_mem_signed, stage2_csr_addr, stage2_csr_imm, stage2_has_checkpoint,
        stage2_checkpoint_id, stage2_is_call, stage2_is_return, stage2_is_branch_class,
        stage2_is_jal, stage2_branch_op
      } <= f_stage2_havoc;
    end
`endif
  end

  // int_muldiv_shim decodes o_issue.op into o_fu_busy (mul_is_short) without a
  // stage2_valid gate, feeding mul_rs_fu_ready. Keep stage2_op on issue_fire in
  // the multiply/divide station so an empty stage2 retains the last issued op.
  generate
    if (DIVIDE_ISSUE_GATE) begin : gen_stage2_op_issue_fire
      always_ff @(posedge i_clk) begin
        if (i_rst_n && issue_fire) stage2_op <= riscv_pkg::instr_op_e'(pl_op_bits);
      end
    end else begin : gen_stage2_op_fu_ready
`ifdef RS_STAGE2_PAYLOAD_HAVOC
      (* anyseq *) riscv_pkg::instr_op_e f_stage2_op_havoc;
`endif
      always_ff @(posedge i_clk) begin
        if (fu_ready) stage2_op <= riscv_pkg::instr_op_e'(pl_op_bits);
`ifdef RS_STAGE2_PAYLOAD_HAVOC
        if (!issue_fire && (!stage2_valid || fu_ready || stage2_should_flush)) begin
          stage2_op <= f_stage2_op_havoc;
        end
`endif
      end
    end
  endgenerate

`ifdef FROST_RVY
  // Classify candidate authorities before selecting the source. This
  // follows the indexed MEM_RS data path, including both live CDB lanes
  // and either back-to-back lane. Repairs here arrive through storage.
  if (ALLOC_INDEXED_REPAIR && !CAPTURE_PRIMARY_EFFECTIVE_OPERANDS && !FWD_WAKE)
      begin : gen_mem_bounds
    function automatic logic needs_bounds(input riscv_pkg::yval_t cap);
      riscv_pkg::ydrv_t d;
      logic infinite;
      d = riscv_pkg::ydrv(cap);
      infinite = d.e == 6'd52 && d.t_msb[0] && cap.meta[11:3] == '0 &&
          (!cap.meta[riscv_pkg::YMetaEF] || cap.meta[2:0] == '0);
      needs_bounds = cap.ctag && !cap.meta[riscv_pkg::YMetaCT] && !d.malformed && !infinite;
    endfunction

    (* keep = "true" *) wire [DEPTH-1:0] resident;
    for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_resident
      assign resident[entry] = needs_bounds(rs_src1_value[entry]);
    end
    wire stored = issue_src1_b2b_0 ? needs_bounds(i_b2b_value) :
        issue_src1_b2b_1 ? needs_bounds(i_b2b_value_2) : resident[issue_idx];
    // Use the same masked OR as the payload even for coincident matches.
    always_ff @(posedge i_clk) begin
      if (fu_ready) begin
        case ({src1_cdb_bypass_l1[issue_idx], src1_cdb_bypass[issue_idx]})
          2'b01: o_mem_bounds_pending <= needs_bounds(i_cdb.value);
          2'b10: o_mem_bounds_pending <= needs_bounds(i_cdb_2.value);
          2'b11: o_mem_bounds_pending <= needs_bounds(i_cdb.value | i_cdb_2.value);
          default: o_mem_bounds_pending <= stored;
        endcase
      end
    end
`ifdef RVY_MEM_BOUNDS_PROOF
    // The packet and the request load together. Even before reset, the
    // first payload load establishes their relation. No assumptions on
    // lane collisions, garbage in free entries, or derived bits.
    logic loaded = 1'b0;
    always_ff @(posedge i_clk) begin
      if (fu_ready) loaded <= 1'b1;
      if (loaded) begin
        p_no_forward : assert (!stage2_src1_fwd_mask);
        p_o_mem_bounds_pending : assert (o_mem_bounds_pending == needs_bounds(o_issue.src1_value));
        c_hold : cover (stage2_valid && o_mem_bounds_pending && !fu_ready);
        c_flush : cover (stage2_valid && !o_mem_bounds_pending && stage2_should_flush);
      end
      c_forward0 : cover (issue_fire && issue_src1_b2b_0 && needs_bounds(i_b2b_value));
      c_forward1 : cover (issue_fire && issue_src1_b2b_1 && needs_bounds(i_b2b_value_2));
      c_cdb0 : cover (issue_fire && src1_cdb_bypass[issue_idx] && needs_bounds(i_cdb.value));
      c_cdb1 : cover (issue_fire && src1_cdb_bypass_l1[issue_idx] && needs_bounds(i_cdb_2.value));
    end

    // Also check the predicate itself on every packed capability, using
    // the reference's full 65-bit top and base.
    riscv_pkg::yval_t raw;
    rvy_cap_reference::ref_bounds_t bounds;
    assign raw = riscv_pkg::yval_t'(i_cdb.value);
    assign bounds = rvy_cap_reference::ref_decode(raw.addr, raw.meta);
    always_comb begin
      p_reference :
      assert (needs_bounds(riscv_pkg::ymake(raw.addr, raw.meta, raw.ctag)) ==
          (raw.ctag && !raw.meta[riscv_pkg::YMetaCT] && !bounds.mal &&
           !(bounds.base == '0 && bounds.top[64])));
    end
`endif
  end else begin : gen_no_mem_bounds
    assign o_mem_bounds_pending = 1'b0;
  end

  // The primary barrel drives the next instruction's bypass operands.
  // Move the immediate select ahead of the barrel. Capture exactly the
  // operand the ALU would use, including both CDB and ALU bypass lanes.
  if (CAPTURE_PRIMARY_EFFECTIVE_OPERANDS && TRACK_INT_WRITEBACK_HINT) begin : gen_primary_shift
    logic [5:0] amount;
    if (PrefillPayload) begin : gen_row_amount
      // Take the immediate or resolve the CDB lanes in every row while the
      // rows are ranked. The winner then passes only a read of three rows
      // per group and an OR before the ALU lanes. An idle port reads row
      // zero like the packet, so decode the row's own payload fields.
      localparam int unsigned ReadGroups = (DEPTH + 2) / 3;
      wire [DEPTH-1:0] winner = primary_issue_onehot[DEPTH-1:0];
      logic [DEPTH-1:0] row_takes_imm;
      (* keep = "true" *) logic [5:0] row_amount[DEPTH];
      (* keep = "true" *) logic [5:0] group_amount[ReadGroups];
      (* keep = "true" *) logic [2:0] group_takes[ReadGroups];
      (* keep = "true" *) logic [5:0] settled_amount;
      (* keep = "true" *) logic takes_imm, takes_lane_0, takes_lane_1;
      for (genvar row = 0; row < DEPTH; row++) begin : gen_entry
        /* verilator lint_off UNUSEDSIGNAL */
        wire [6:0] controls = riscv_pkg::projected_shift_controls(
            riscv_pkg::instr_op_e'(payload_row[row][PayloadWidth-1 -: riscv_pkg::InstrOpWidth]));
        /* verilator lint_on UNUSEDSIGNAL */
        assign row_takes_imm[row] = controls[0];
        // Merge the lanes as the primary operand does.
        assign row_amount[row] = controls[0] ? payload_row[row][ShiftImmLsb+:6] :
            (src2_cdb_bypass[row] || src2_cdb_bypass_l1[row]) ?
            ((i_cdb.value[5:0] & {6{src2_cdb_bypass[row]}}) |
             (i_cdb_2.value[5:0] & {6{src2_cdb_bypass_l1[row]}})) : src2_resident[row][5:0];
      end
      for (genvar group = 0; group < ReadGroups; group++) begin : gen_group
        always_comb begin
          group_amount[group] = '0;
          group_takes[group]  = '0;
          for (int row = 3 * group; row < 3 * group + 3 && row < DEPTH; row++) begin
            group_amount[group] |= row_amount[row] & {6{winner[row]}};
            group_takes[group] |= {row_takes_imm[row], src2_b2b_1[row], src2_b2b_0[row]} &
                {3{winner[row]}};
          end
        end
      end
      always_comb begin
        settled_amount = '0;
        {takes_imm, takes_lane_1, takes_lane_0} = '0;
        for (int group = 0; group < ReadGroups; group++) begin
          settled_amount |= group_amount[group];
          {takes_imm, takes_lane_1, takes_lane_0} |= group_takes[group];
        end
      end
      assign amount = takes_imm ? settled_amount : takes_lane_0 ? i_b2b_value[5:0] :
          takes_lane_1 ? i_b2b_value_2[5:0] : settled_amount;
    end else begin : gen_packet_amount
      logic [6:0] controls;
      assign controls = riscv_pkg::projected_shift_controls(riscv_pkg::instr_op_e'(pl_op_bits));
      assign amount   = controls[0] ? pl_imm[5:0] : issue_src2_final[5:0];
    end
    always_ff @(posedge i_clk) begin
      if (fu_ready) o_issue_shift_amount <= amount;
    end
`ifdef RVY_RS_SHIFT_PROOF
    // Check an arbitrary row against the binary write addresses.
    // Qualify allocations by available rows and the dispatch intent
    // contract. A live row holds unconditionally, even through a flush.
    (* anyseq *) logic [$clog2(DEPTH)-1:0] candidate;
    logic [$clog2(DEPTH)-1:0] watched;
    logic past_valid = 1'b0;
    wire [PayloadWidth-1:0] packet = payload_row[watched];
    always_ff @(posedge i_clk) begin
      watched <= candidate;
      past_valid <= 1'b1;
      if (past_valid) begin
        if ($past(rs_valid[candidate])) begin
          p_hold_payload : assert (packet == $past(payload_row[candidate]));
        end
        if ($past(!rs_valid[candidate] && dispatch_fire && i_intent_1 &&
            candidate == free_idx)) begin
          p_first_payload : assert (packet == $past(payload_wr_data));
        end
        if ($past(!rs_valid[candidate] && dispatch_fire_2 && candidate == alloc_idx_2 &&
            (!i_intent_1 || free_idx != alloc_idx_2))) begin
          p_second_payload : assert (packet == $past(payload_wr_data_2));
        end
      end
    end
    logic [DEPTH-1:0] row_prepare;
    for (genvar row = 0; row < DEPTH; row++) begin : gen_row_check
      assign row_prepare[row] =
          needs_address(payload_row[row][PayloadWidth-1 -: riscv_pkg::InstrOpWidth]);
    end
    always_comb begin
      p_opcode_rows : assert (address_row == row_prepare);
      // rs_age_branch_selector proves the one-hot winner masks from
      // reset. An arbitrary induction state can have cyclic age order.
      if ($onehot0(primary_issue_onehot)) begin
        p_primary_pick : assert (prepare_next[0] == (issue_fire && needs_address(pl_op_bits)));
      end
      if ($onehot0(issue_sel_2)) begin
        p_second_pick :
        assert (prepare_next[1] == (issue_fire_2 && needs_address(gen_issue2.pl2_op_bits)));
      end
      c_both_prepare : cover ((&prepare_next) &&
          $onehot(primary_issue_onehot) && $onehot(issue_sel_2));
    end

    // Derive the reference from the public issue packet, independently
    // of the lookup, bypass choices and shift register inputs. Before
    // the first load, both unreset payloads have arbitrary contents.
    // The winner mask, one-hot in every reachable state, names row zero
    // when nothing is ready.
    logic loaded = 1'b0;
    logic [6:0] packet_controls;
    assign packet_controls = riscv_pkg::projected_shift_controls(o_issue.op);
    always_ff @(posedge i_clk) begin
      if (fu_ready) loaded <= $onehot(primary_issue_onehot);
      if (loaded) begin
        p_o_issue_shift_amount :
        assert (o_issue_shift_amount ==
            (packet_controls[0] ? o_issue.imm[5:0] : o_issue.src2_value[5:0]));
        c_hold : cover (o_issue_staged && !fu_ready && o_issue_shift_amount != '0);
        c_imm : cover (o_issue.valid && o_issue.op == riscv_pkg::SLLI &&
            o_issue.imm[5:0] != o_issue.src2_value[5:0]);
        c_reg : cover (o_issue.valid && o_issue.op == riscv_pkg::SLL &&
            o_issue.imm[5:0] != o_issue.src2_value[5:0]);
      end
    end
`endif
`ifndef SYNTHESIS
    logic [6:0] held_controls;
    assign held_controls = riscv_pkg::projected_shift_controls(stage2_op);
    always_ff @(posedge i_clk) begin
      if (reset_seen_q && i_rst_n && stage2_valid) begin
        p_primary_shift_amount_matches_payload :
        assert (o_issue_shift_amount ==
            (held_controls[0] ? stage2_imm[5:0] : stage2_src2_value[5:0]));
      end
    end
`endif
  end else begin : gen_no_primary_shift
    assign o_issue_shift_amount = '0;
  end
`endif

  // Keep the JALR bit with the issued packet. The wrapper checks it only
  // for a staged instruction when deciding whether ALU2 may take a writer.
  always_ff @(posedge i_clk) begin
    if (i_rst_n && issue_fire) stage2_is_jalr <= pl_is_jalr;
  end
`ifndef SYNTHESIS
`ifndef FORMAL
  // The stage2 payload changes only at an issue_fire edge while stage2_valid is
  // set, so it equals the capture of the packet it holds.
  wire [$bits({
      stage2_rob_tag,
      stage2_op,
      stage2_is_divide,
      stage2_src1_value,
      stage2_src2_value,
      stage2_src1_bypass_mask,
      stage2_src2_bypass_mask,
      stage2_src1_bypass_mask_l1,
      stage2_src2_bypass_mask_l1,
      stage2_src3_value,
      stage2_src3_bypass_mask,
      stage2_src3_bypass_mask_l1,
      stage2_cdb_value,
      stage2_cdb_value_l1,
      stage2_imm,
      stage2_jalr_imm,
      stage2_use_imm,
      stage2_writes_cdb_hint,
      stage2_rm,
      stage2_predicted_taken,
      stage2_predicted_target_ok,
      stage2_is_compressed,
      stage2_is_fp_mem,
      stage2_mem_needs_lq,
      stage2_mem_needs_sq,
      stage2_mem_size,
      stage2_mem_signed,
      stage2_csr_addr,
      stage2_csr_imm,
      stage2_has_checkpoint,
      stage2_checkpoint_id,
      stage2_is_call,
      stage2_is_return,
      stage2_is_branch_class,
      stage2_is_jal,
      stage2_branch_op})-1:0] f_stage2_payload = {
      stage2_rob_tag,
      stage2_op,
      stage2_is_divide,
      stage2_src1_value,
      stage2_src2_value,
      stage2_src1_bypass_mask,
      stage2_src2_bypass_mask,
      stage2_src1_bypass_mask_l1,
      stage2_src2_bypass_mask_l1,
      stage2_src3_value,
      stage2_src3_bypass_mask,
      stage2_src3_bypass_mask_l1,
      stage2_cdb_value,
      stage2_cdb_value_l1,
      stage2_imm,
      stage2_jalr_imm,
      stage2_use_imm,
      stage2_writes_cdb_hint,
      stage2_rm,
      stage2_predicted_taken,
      stage2_predicted_target_ok,
      stage2_is_compressed,
      stage2_is_fp_mem,
      stage2_mem_needs_lq,
      stage2_mem_needs_sq,
      stage2_mem_size,
      stage2_mem_signed,
      stage2_csr_addr,
      stage2_csr_imm,
      stage2_has_checkpoint,
      stage2_checkpoint_id,
      stage2_is_call,
      stage2_is_return,
      stage2_is_branch_class,
      stage2_is_jal,
      stage2_branch_op};
  logic f_stage2_loaded_q;
  logic [$bits(f_stage2_payload)-1:0] f_stage2_payload_q;
  always_ff @(posedge i_clk) begin
    f_stage2_loaded_q <= i_rst_n && issue_fire;
    if (f_stage2_loaded_q) f_stage2_payload_q <= f_stage2_payload;
    if (reset_seen_q && i_rst_n && stage2_valid && !f_stage2_loaded_q)
      p_stage2_payload_held : assert (f_stage2_payload == f_stage2_payload_q)
      else $error("RS: stage2 payload changed while stage2_valid held");
  end
`endif
`endif

`ifndef SYNTHESIS
`ifndef FORMAL
  generate
    if (CAPTURE_PRIMARY_EFFECTIVE_OPERANDS) begin : gen_primary_operand_capture_oracle
      always_ff @(posedge i_clk) begin
        if (!i_rst_n) begin
          primary_operand_oracle_valid_q <= 1'b0;
        end else begin
          if (reset_seen_q) begin
            assert (primary_operand_oracle_valid_q == stage2_valid)
            else $error("RS: primary operand oracle valid diverged from stage2");
          end
          if (reset_seen_q && stage2_valid) begin
            assert (stage2_src1_value == primary_src1_value_oracle_q)
            else $error("RS: primary src1 effective capture differs from the reference");
            assert (stage2_src2_value == primary_src2_value_oracle_q)
            else $error("RS: primary src2 effective capture differs from the reference");
          end

          if (stage2_should_flush) begin
            primary_operand_oracle_valid_q <= 1'b0;
          end else if (issue_fire) begin
            primary_operand_oracle_valid_q <= 1'b1;
            primary_src1_value_oracle_q <=
                src1_b2b_0[issue_idx] ? i_b2b_value : src1_b2b_1[issue_idx] ? i_b2b_value_2 :
                (((src1_repair_sel[issue_idx] != 3'd0) ? repair_value_for_sel(
                src1_repair_sel[issue_idx]
            ) : rs_src1_value[issue_idx]) &
                {ValW{!src1_cdb_bypass[issue_idx] && !src1_cdb_bypass_l1[issue_idx]}}) |
                (i_cdb.value & {ValW{src1_cdb_bypass[issue_idx]}}) |
                (i_cdb_2.value & {ValW{src1_cdb_bypass_l1[issue_idx]}});
            primary_src2_value_oracle_q <=
                src2_b2b_0[issue_idx] ? i_b2b_value : src2_b2b_1[issue_idx] ? i_b2b_value_2 :
                (((src2_repair_sel[issue_idx] != 3'd0) ? repair_value_for_sel(
                src2_repair_sel[issue_idx]
            ) : rs_src2_value[issue_idx]) &
                {ValW{!src2_cdb_bypass[issue_idx] && !src2_cdb_bypass_l1[issue_idx]}}) |
                (i_cdb.value & {ValW{src2_cdb_bypass[issue_idx]}}) |
                (i_cdb_2.value & {ValW{src2_cdb_bypass_l1[issue_idx]}});
          end else if (stage2_accept) begin
            primary_operand_oracle_valid_q <= 1'b0;
          end
        end
      end
    end
  endgenerate
`endif
`endif

  // No reset: this sideband is only observed when stage2_valid is set.
  always_ff @(posedge i_clk) begin
    if (issue_fire) begin
      stage2_is_sc <= (riscv_pkg::instr_op_e'(pl_op_bits) == riscv_pkg::SC);
    end
  end


`ifdef FORMAL
`ifdef RS_ONEHOT_INDEX_PROOF
  if (ONEHOT_INDEX_ISSUE) begin : gen_onehot_index_proof
    localparam int IndexWidth = $clog2(DEPTH);
    logic [IndexWidth-1:0] f_index_winner;
    logic f_found;
    always_comb begin
      f_index_winner = '0;
      f_found = 1'b0;
      for (int row = DEPTH - 1; row >= 0; row--) begin
        if (entry_ready_unranked[row]) begin
          f_found = 1'b1;
          f_index_winner = IndexWidth'(row);
        end
      end
      p_onehot_index_ready : assert ($onehot0(entry_ready));
      p_onehot_index_eligible : assert (any_ready == f_found);
      p_onehot_index_winner : assert (!f_found || issue_idx == f_index_winner);
    end
  end
`endif
`endif

  // ===========================================================================
  // Simulation Assertions
  // ===========================================================================
`ifndef SYNTHESIS
`ifndef FORMAL
  initial begin
    if (ONEHOT_INDEX_ISSUE && (DUAL_ISSUE || PREPARE_ISSUE_CONTROLS ||
                               CAPTURE_PRIMARY_EFFECTIVE_OPERANDS))
      $error("ONEHOT_INDEX_ISSUE requires the generic single-issue selector");
    if (ALLOC_INDEXED_REPAIR && (DISPATCH_REPAIR_BYPASS || ISSUE_REPAIR_BYPASS))
      $error("ALLOC_INDEXED_REPAIR requires both repair bypass parameters disabled");
    if (BROADCAST_FREE_SOURCE_VALUES && !SPECULATIVE_DATA_WRITES)
      $error("BROADCAST_FREE_SOURCE_VALUES requires SPECULATIVE_DATA_WRITES");
    if (CAPTURE_PRIMARY_EFFECTIVE_OPERANDS && HAS_SRC3)
      $error("CAPTURE_PRIMARY_EFFECTIVE_OPERANDS requires HAS_SRC3=0");
    if (DIVIDE_ISSUE_GATE && DUAL_ISSUE)
      $error("DIVIDE_ISSUE_GATE requires DUAL_ISSUE=0");
    if (FWD_WAKE && (PREPARE_ISSUE_CONTROLS || CAPTURE_PRIMARY_EFFECTIVE_OPERANDS ||
                     ALLOC_INDEXED_REPAIR || DUAL_ISSUE))
      $error("FWD_WAKE requires the generic station form");
    if (FP_ENGINE_GATE && !DIVIDE_ISSUE_GATE)
      $error("FP_ENGINE_GATE requires DIVIDE_ISSUE_GATE");
    if (B2B_WAKEUP && !B2B_EXTERNAL_LANES &&
        (!PREPARE_ISSUE_CONTROLS || !CAPTURE_PRIMARY_EFFECTIVE_OPERANDS || !DUAL_ISSUE ||
         !TRACK_INT_WRITEBACK_HINT || HAS_SRC3 || FWD_WAKE))
      $error("B2B_WAKEUP with internal lanes requires the dual-issue INT station form");
    if (B2B_WAKEUP && B2B_EXTERNAL_LANES && (DUAL_ISSUE || HAS_SRC3 || FWD_WAKE))
      $error("B2B_EXTERNAL_LANES requires a single-issue station without src3 or FWD_WAKE");
    if (B2B_LANE_EXPORTS != 0 && (!B2B_WAKEUP || B2B_EXTERNAL_LANES))
      $error("B2B_LANE_EXPORTS requires B2B_WAKEUP with internal lanes");
    if (AGE_BRANCH_SCHED && (!DUAL_ISSUE || !CAPTURE_PRIMARY_EFFECTIVE_OPERANDS ||
                             ONEHOT_INDEX_ISSUE || PREISSUE_VALID_COFACTOR ||
                             DIVIDE_ISSUE_GATE || FWD_WAKE || HAS_SRC3))
      $error("AGE_BRANCH_SCHED requires the dual-issue INT station form");
    if (AGE_BRANCH_SCHED && (ISSUE2_WINDOW != 0) && (ISSUE2_WINDOW < DEPTH))
      $error("AGE_BRANCH_SCHED requires full-depth port-1 window (ISSUE2_WINDOW == 0 or >= DEPTH)");
    if (B2B_PORT1 && (!B2B_WAKEUP || !DUAL_ISSUE || B2B_EXTERNAL_LANES))
      $error("B2B_PORT1 requires B2B_WAKEUP with internal lanes on a dual-issue station");
  end

  // B2B_WAKEUP: each lane's register copies equal the stage-2 state they
  // copy, and a valid entry's source woken by a lane matches no other lane,
  // stage 2 or CDB. A match on both CDB lanes is outside this check.
  always @(posedge i_clk) begin
    if (B2B_WAKEUP && reset_seen_q && i_rst_n) begin
      for (int bank = 0; bank < int'(B2B_EXTERNAL_LANES ? 0 : B2bCopies); bank++) begin
        p_b2b_lane_0_valid_copy :
        assert (b2b_valid_bank_0[bank] == (stage2_valid && stage2_writes_cdb_hint));
        p_b2b_lane_1_valid_copy :
        assert (b2b_valid_bank_1[bank] == (stage2b_valid && o_issue_writes_cdb_hint_2));
        if (stage2_valid) p_b2b_lane_0_tag_copy : assert (b2b_tag_bank_0[bank] == stage2_rob_tag);
        if (stage2b_valid)
          p_b2b_lane_1_tag_copy : assert (b2b_tag_bank_1[bank] == o_issue_2.rob_tag);
      end
      // Without B2B_PORT1, port 1 issues no entry on a lane wake.
      if (issue_fire_2 && !B2B_PORT1) p_b2b_port1_no_lane_sim : assert (issue2_b2b_sel == '0);
      for (int i = 0; i < DEPTH; i++) begin
        if (rs_valid[i]) begin
          p_b2b_src1_one_lane :
          assert (!(src1_b2b_0[i] && (src1_b2b_1[i] || src1_cdb_bypass[i] ||
                                      src1_cdb_bypass_l1[i])) &&
                  !(src1_b2b_1[i] && (src1_cdb_bypass[i] || src1_cdb_bypass_l1[i])));
          p_b2b_src2_one_lane :
          assert (!(src2_b2b_0[i] && (src2_b2b_1[i] || src2_cdb_bypass[i] ||
                                      src2_cdb_bypass_l1[i])) &&
                  !(src2_b2b_1[i] && (src2_cdb_bypass[i] || src2_cdb_bypass_l1[i])));
        end
      end
    end
  end

  always @(posedge i_clk) begin
    if (reset_seen_q && i_rst_n) begin
      // Warn on refused dispatch requests.
      if (dispatch_valid && full && !i_flush_all && !i_flush_en)
        $warning("RS: dispatch attempted when full");

      if (dispatch_valid_2 && dispatch_fire && full_for_2 && !i_flush_all && !i_flush_en)
        $warning("RS: slot-2 dispatch attempted when full_for_2 (and slot-1 firing)");

      // Slot-1 and slot-2 must never target the same physical entry.
      if (dispatch_fire && dispatch_fire_2 && !i_flush_all && !i_flush_en &&
          (free_idx == alloc_idx_2))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("RS: slot-1 and slot-2 alloc collide on entry %0d", free_idx);

      // The slot-2 value select must equal the binary allocation decode on
      // every free entry.
      if (!$isunknown({rs_valid, i_intent_1, data_write_2_en})) begin
        assert (alloc_sel_2 == (data_write_2_en ? (index_to_onehot(alloc_idx_2) & ~rs_valid) : '0))
        else $error("RS: alloc_sel_2 %b disagrees with alloc_idx_2 %0d", alloc_sel_2, alloc_idx_2);
      end

      // Loading stage2 requires a ready entry.
      if (issue_fire && !entry_ready[issue_idx])
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("RS: issue fired for non-ready entry %0d", issue_idx);

      // The divide gate reads stage2's divide bit in place of its opcode.
      if (DIVIDE_ISSUE_GATE && stage2_valid && (stage2_is_divide != rs_is_divide_op(stage2_op)))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("RS: stage2 divide bit %0d disagrees with its opcode", stage2_is_divide);

      if (ALLOC_INDEXED_REPAIR) begin
        assert ($onehot0(repair_slot1_target_q))
        else $error("RS: slot-1 indexed-repair target is not one-hot");
        assert ($onehot0(repair_slot2_target_q))
        else $error("RS: slot-2 indexed-repair target is not one-hot");
        assert ((repair_slot1_target_q & repair_slot2_target_q) == '0)
        else $error("RS: indexed-repair dispatch targets overlap");

        for (int i = 0; i < DEPTH; i++) begin
          if ((repair_slot1_target_q[i] || repair_slot2_target_q[i]) && !rs_valid[i])
`ifdef FROST_SIM_ASSERTIONS
            assert (1'b0) else
`endif
            $error("RS: indexed-repair target %0d is not resident", i);

          // The wrapper response channels must remain aligned with the
          // dispatch packet whose local allocation token was captured.
          if (repair_slot1_target_q[i] && i_repair_valid_1)
            assert (rs_src1_tag[i] == i_repair_tag_1)
            else $error("RS: slot-1 src1 repair tag misaligned");
          if (repair_slot1_target_q[i] && i_repair_valid_2)
            assert (rs_src2_tag[i] == i_repair_tag_2)
            else $error("RS: slot-1 src2 repair tag misaligned");
          if (HAS_SRC3 && repair_slot1_target_q[i] && i_repair_valid_3)
            assert (rs_src3_tag[i] == i_repair_tag_3)
            else $error("RS: slot-1 src3 repair tag misaligned");
          if (repair_slot2_target_q[i] && i_repair_valid_4)
            assert (rs_src1_tag[i] == i_repair_tag_4)
            else $error("RS: slot-2 src1 repair tag misaligned");
          if (repair_slot2_target_q[i] && i_repair_valid_5)
            assert (rs_src2_tag[i] == i_repair_tag_5)
            else $error("RS: slot-2 src2 repair tag misaligned");
          if (HAS_SRC3 && repair_slot2_target_q[i] && i_repair_valid_6)
            assert (rs_src3_tag[i] == i_repair_tag_6)
            else $error("RS: slot-2 src3 repair tag misaligned");
        end
      end

      if (ISSUE_CDB_TAG_SHADOW) begin
        for (int i = 0; i < DEPTH; i++) begin
          if (rs_valid[i]) begin
            assert (rs_src1_issue_tag[i] == rs_src1_tag[i])
            else $error("RS: valid entry %0d src1 issue-tag shadow mismatch", i);
            assert (rs_src2_issue_tag[i] == rs_src2_tag[i])
            else $error("RS: valid entry %0d src2 issue-tag shadow mismatch", i);
          end
        end
      end

      // A pending flag lasts one cycle on a resident, unready source. Any
      // simultaneous repair for that source must equal the saved CDB value.
      for (int i = 0; i < DEPTH; i++) begin
        if (src1_cdb_pend[i]) begin
          assert (rs_valid[i])
          else $error("RS: entry %0d src1 pend on an invalid entry", i);
          assert (!rs_src1_ready[i])
          else $error("RS: entry %0d src1 pend with ready already set", i);
          if (done_repair_match(rs_src1_tag[i]))
            assert (done_repair_value(
                rs_src1_tag[i]
            ) == (src1_cdb_pend_lane[i] ? cdb1_value_q : cdb0_value_q))
            else $error("RS: entry %0d src1 deferred/CAM-repair value mismatch", i);
          if (ALLOC_INDEXED_REPAIR && repair_slot1_target_q[i] && i_repair_valid_1)
            assert (i_repair_value_1 == (src1_cdb_pend_lane[i] ? cdb1_value_q : cdb0_value_q))
            else $error("RS: entry %0d src1 deferred/indexed-repair value mismatch", i);
          if (ALLOC_INDEXED_REPAIR && repair_slot2_target_q[i] && i_repair_valid_4)
            assert (i_repair_value_4 == (src1_cdb_pend_lane[i] ? cdb1_value_q : cdb0_value_q))
            else $error("RS: entry %0d src1 deferred/indexed-repair value mismatch", i);
        end
        if (src2_cdb_pend[i]) begin
          assert (rs_valid[i])
          else $error("RS: entry %0d src2 pend on an invalid entry", i);
          assert (!rs_src2_ready[i])
          else $error("RS: entry %0d src2 pend with ready already set", i);
          if (done_repair_match(rs_src2_tag[i]))
            assert (done_repair_value(
                rs_src2_tag[i]
            ) == (src2_cdb_pend_lane[i] ? cdb1_value_q : cdb0_value_q))
            else $error("RS: entry %0d src2 deferred/CAM-repair value mismatch", i);
          if (ALLOC_INDEXED_REPAIR && repair_slot1_target_q[i] && i_repair_valid_2)
            assert (i_repair_value_2 == (src2_cdb_pend_lane[i] ? cdb1_value_q : cdb0_value_q))
            else $error("RS: entry %0d src2 deferred/indexed-repair value mismatch", i);
          if (ALLOC_INDEXED_REPAIR && repair_slot2_target_q[i] && i_repair_valid_5)
            assert (i_repair_value_5 == (src2_cdb_pend_lane[i] ? cdb1_value_q : cdb0_value_q))
            else $error("RS: entry %0d src2 deferred/indexed-repair value mismatch", i);
        end
        if (HAS_SRC3 && src3_cdb_pend[i]) begin
          assert (rs_valid[i])
          else $error("RS: entry %0d src3 pend on an invalid entry", i);
          assert (!rs_src3_ready[i])
          else $error("RS: entry %0d src3 pend with ready already set", i);
          if (done_repair_match(rs_src3_tag[i]))
            assert (done_repair_value(
                rs_src3_tag[i]
            ) == (src3_cdb_pend_lane[i] ? cdb1_value_q : cdb0_value_q))
            else $error("RS: entry %0d src3 deferred/CAM-repair value mismatch", i);
          if (ALLOC_INDEXED_REPAIR && repair_slot1_target_q[i] && i_repair_valid_3)
            assert (i_repair_value_3 == (src3_cdb_pend_lane[i] ? cdb1_value_q : cdb0_value_q))
            else $error("RS: entry %0d src3 deferred/indexed-repair value mismatch", i);
          if (ALLOC_INDEXED_REPAIR && repair_slot2_target_q[i] && i_repair_valid_6)
            assert (i_repair_value_6 == (src3_cdb_pend_lane[i] ? cdb1_value_q : cdb0_value_q))
            else $error("RS: entry %0d src3 deferred/indexed-repair value mismatch", i);
        end
      end

    end
  end
`endif
`endif

  // ===========================================================================
  // Formal Verification
  // ===========================================================================
`ifdef FORMAL
`ifndef RS_PRETAG_LOCAL_PROOF
`ifndef RS_STAGE2_PAYLOAD_EQUIV_LOCAL_PROOF

  initial assume (!i_rst_n);

  reg f_past_valid;
  initial f_past_valid = 1'b0;
  always @(posedge i_clk) f_past_valid <= 1'b1;

  // Force reset to deassert after initial cycle
  always @(posedge i_clk) begin
    if (f_past_valid) assume (i_rst_n);
  end

  // -------------------------------------------------------------------------
  // Assumptions
  // -------------------------------------------------------------------------
  // Constrain free inputs only in the standalone model; the wrapper's real
  // dispatch logic must satisfy these requirements.

  generate
    if (FORMAL_STANDALONE_ENV) begin : gen_formal_dispatch_contract
      // Dispatch must not coincide with a partial flush. Full flushes may
      // coincide with stale dispatch packets; the flush branch below wins and
      // clears valid state, so those packets are ignored.
      always_comb begin
        if (i_flush_en) assume (!dispatch_valid);
      end

      // No dispatch when full
      always_comb begin
        if (full && !i_flush_all && !i_flush_en) assume (!dispatch_valid);
      end

      // Slot-2 dispatch follows the same flush / capacity rules.
      always_comb begin
        if (i_flush_en) assume (!dispatch_valid_2);
        // Slot-2 needs room for itself given whether slot-1 is also firing.
        if (dispatch_valid && full_for_2 && !i_flush_all && !i_flush_en) assume (!dispatch_valid_2);
        if (!dispatch_valid && full && !i_flush_all && !i_flush_en) assume (!dispatch_valid_2);
      end

      // The wrapper drives i_intent_1 from the same per-RS slot-1 decode that
      // produces i_dispatch.valid. The slot-2 alloc index relies on that
      // contract to choose the second free entry when both slots target this RS.
      always_comb begin
        assume (i_intent_1 == dispatch_valid);
      end
    end
  endgenerate

  // The stage2 divide bit must match its opcode. With the real divider
  // connected, a presented divide must find it idle; the shim cannot queue it.
  generate
    if (DIVIDE_ISSUE_GATE) begin : gen_formal_divide_gate
      always_comb begin
        if (i_rst_n) begin
          p_stage2_divide_bit :
          assert (!stage2_valid || (stage2_is_divide == rs_is_divide_op(stage2_op)));
          if (!FORMAL_STANDALONE_ENV) begin
            p_divide_issue_finds_divider_idle :
            assert (!(o_issue.valid && rs_is_divide_op(o_issue.op) && i_divider_busy));
          end
          p_divide_gate_requires_single_issue : assert (!DUAL_ISSUE);
        end
      end
    end
  endgenerate

  // -------------------------------------------------------------------------
  // Combinational assertions
  // -------------------------------------------------------------------------

  always_comb begin
    if (ALLOC_INDEXED_REPAIR) begin
      p_indexed_repair_mode_exclusive : assert (!DISPATCH_REPAIR_BYPASS && !ISSUE_REPAIR_BYPASS);
      // Repair targets are meaningful only after reset clears their registers.
      if (i_rst_n) begin
        p_indexed_repair_slot1_onehot : assert ($onehot0(repair_slot1_target_q));
        p_indexed_repair_slot2_onehot : assert ($onehot0(repair_slot2_target_q));
        p_indexed_repair_targets_disjoint :
        assert ((repair_slot1_target_q & repair_slot2_target_q) == '0);
      end
    end
    if (BROADCAST_FREE_SOURCE_VALUES)
      p_broadcast_free_values_requires_speculation : assert (SPECULATIVE_DATA_WRITES);
    if (i_rst_n && ISSUE_CDB_TAG_SHADOW) begin
      for (int i = 0; i < DEPTH; i++) begin
        if (rs_valid[i]) begin
          // Labels omitted: Yosys rejects duplicate names from loop unrolling.
          assert (rs_src1_issue_tag[i] == rs_src1_tag[i]);
          assert (rs_src2_issue_tag[i] == rs_src2_tag[i]);
        end
      end
    end
  end

  always_comb begin
    if (i_rst_n) begin
      p_full_iff_all_valid : assert (full == (&rs_valid));
    end
  end

  always_comb begin
    if (i_rst_n) begin
      p_empty_iff_none_valid : assert (empty == (rs_valid == '0));
    end
  end

  // Yosys does not support 'automatic' inside always_comb, so the
  // intermediate variable is declared outside the block.
  logic [CountWidth-1:0] f_expected_count;
  always_comb begin
    f_expected_count = '0;
    for (int i = 0; i < DEPTH; i++) begin
      f_expected_count = f_expected_count + {{(CountWidth - 1) {1'b0}}, rs_valid[i]};
    end
  end
  always_comb begin
    if (i_rst_n) begin
      p_count_matches_popcount : assert (count == f_expected_count);
    end
  end

  // The fixed-depth one-hot slot-2 allocation select equals the alloc_idx_2
  // decode on every free entry, for every rs_valid pattern.
  always_comb begin
    if (i_rst_n) begin
      p_alloc_sel_2_matches_index :
      assert (alloc_sel_2 == (data_write_2_en ? (index_to_onehot(alloc_idx_2) & ~rs_valid) : '0));
    end
  end

  always_comb begin
    if (i_rst_n && issue_fire) begin
      p_issue_entry_was_valid : assert (rs_valid[issue_idx]);
      p_issue_entry_was_ready : assert (entry_ready[issue_idx]);
    end
  end

  always_comb begin
    if (i_rst_n && o_issue.valid) begin
      p_stage2_output_coherent : assert (stage2_valid);
    end
  end

  // -------------------------------------------------------------------------
  // Sequential assertions
  // -------------------------------------------------------------------------

  always @(posedge i_clk) begin
    if (f_past_valid && i_rst_n && $past(i_rst_n)) begin

      if (ALLOC_INDEXED_REPAIR) begin
        if ($past(dispatch_fire) && !$past(i_flush_all) && !$past(i_flush_en)) begin
          p_indexed_repair_slot1_tracks_dispatch :
          assert (repair_slot1_target_q == index_to_onehot($past(free_idx)));
        end else begin
          p_indexed_repair_slot1_clears : assert (repair_slot1_target_q == '0);
        end

        if ($past(dispatch_fire_2) && !$past(i_flush_all) && !$past(i_flush_en)) begin
          p_indexed_repair_slot2_tracks_dispatch :
          assert (repair_slot2_target_q == index_to_onehot($past(alloc_idx_2)));
        end else begin
          p_indexed_repair_slot2_clears : assert (repair_slot2_target_q == '0);
        end
      end

      // Committed dispatch must retain its packet's source values at the next
      // edge. This mode disables dispatch repair bypass; a dispatch-cycle CDB
      // match still leaves the packet value until the deferred delivery edge.
      if (BROADCAST_FREE_SOURCE_VALUES && !DISPATCH_REPAIR_BYPASS && !$past(
              i_flush_all
          ) && !$past(
              i_flush_en
          )) begin
        if ($past(dispatch_fire)) begin
          p_broadcast_slot1_src1_exact :
          assert (rs_src1_value[$past(free_idx)] == $past(dispatch_src1_value));
          p_broadcast_slot1_src2_exact :
          assert (rs_src2_value[$past(free_idx)] == $past(dispatch_src2_value));
          if (HAS_SRC3) begin
            p_broadcast_slot1_src3_exact :
            assert (rs_src3_value[$past(free_idx)] == $past(dispatch_src3_value));
          end
        end
        if ($past(dispatch_fire_2)) begin
          p_broadcast_slot2_src1_exact :
          assert (rs_src1_value[$past(alloc_idx_2)] == $past(dispatch_src1_value_2));
          p_broadcast_slot2_src2_exact :
          assert (rs_src2_value[$past(alloc_idx_2)] == $past(dispatch_src2_value_2));
          if (HAS_SRC3) begin
            p_broadcast_slot2_src3_exact :
            assert (rs_src3_value[$past(alloc_idx_2)] == $past(dispatch_src3_value_2));
          end
        end
      end

      if ($past(dispatch_fire) && !$past(i_flush_all) && !$past(i_flush_en)) begin
        p_dispatch_sets_valid : assert (rs_valid[$past(free_idx)]);
      end

      if ($past(dispatch_fire_2) && !$past(i_flush_all) && !$past(i_flush_en)) begin
        p_dispatch_2_sets_valid : assert (rs_valid[$past(alloc_idx_2)]);
      end

      if ($past(issue_fire) && !$past(i_flush_all) && !$past(i_flush_en)) begin
        p_issue_clears_valid : assert (!rs_valid[$past(issue_idx)]);
      end

      if ($past(i_flush_all)) begin
        p_flush_all_empties : assert (rs_valid == '0);
        p_flush_all_empties_stage2 : assert (!stage2_valid);
      end

      // CDB snoop sets ready bit when tag matches (all entries checked).
      // Labels omitted: Yosys rejects duplicate names from loop unrolling.
      for (int i = 0; i < DEPTH; i++) begin
        if ($past(
                i_cdb.valid
            ) && $past(
                rs_valid[i]
            ) && !$past(
                i_flush_all
            ) && !$past(
                i_flush_en
            )) begin
          if (!$past(rs_src1_ready[i]) && $past(rs_src1_tag[i]) == $past(i_cdb.tag))
            assert (rs_src1_ready[i]);
          if (!$past(rs_src2_ready[i]) && $past(rs_src2_tag[i]) == $past(i_cdb.tag))
            assert (rs_src2_ready[i]);
          if (HAS_SRC3 && !$past(rs_src3_ready[i]) && $past(rs_src3_tag[i]) == $past(i_cdb.tag))
            assert (rs_src3_ready[i]);
        end
      end

      // Partial flush only invalidates younger entries
      if ($past(i_flush_en) && !$past(i_flush_all)) begin
        for (int i = 0; i < DEPTH; i++) begin
          if ($past(
                  rs_valid[i]
              ) && !should_flush_entry(
                  $past(rs_rob_tag[i]), $past(i_flush_tag), $past(i_rob_head_tag)
              )) begin
            assert (rs_valid[i]);
          end
        end
      end

    end

    if (f_past_valid && i_rst_n && !$past(i_rst_n)) begin
      p_reset_clears_all : assert (rs_valid == '0);
    end
  end

  // Check deferred delivery in steps: dispatch captures pending and lane
  // bits plus the broadcast value; the following edge sets ready and clears
  // pending. The final value-array write is not asserted here: observing it
  // adds the done-repair CAM muxes to the standalone solver model. Simulation
  // checks repair and saved CDB values agree. Labels are omitted because
  // Yosys rejects duplicate names from loop unrolling.
  always @(posedge i_clk) begin
    if (f_past_valid && i_rst_n && $past(i_rst_n)) begin
      // The central lane copies track the broadcast values one cycle behind.
      p_deferred_lane0_copy : assert (cdb0_value_q == $past(i_cdb.value));
      p_deferred_lane1_copy : assert (cdb1_value_q == $past(i_cdb_2.value));
      for (int i = 0; i < DEPTH; i++) begin
        // A dispatch-cycle CDB match registers the pend pair at the
        // allocated entry (both lane encodings, plus the slot-2 path).
        if ($past(
                dispatch_fire
            ) && !$past(
                i_flush_all
            ) && !$past(
                i_flush_en
            ) && $past(
                free_idx
            ) == $clog2(
                DEPTH
            )'(i)) begin
          if ($past(dispatch_src1_cdb0_match) && !$past(dispatch_src1_repair_match))
            assert (src1_cdb_pend[i] && !src1_cdb_pend_lane[i]);
          if ($past(
                  dispatch_src1_cdb1_match
              ) && !$past(
                  dispatch_src1_cdb0_match
              ) && !$past(
                  dispatch_src1_repair_match
              ))
            assert (src1_cdb_pend[i] && src1_cdb_pend_lane[i]);
        end
        if ($past(
                dispatch_fire_2
            ) && !$past(
                i_flush_all
            ) && !$past(
                i_flush_en
            ) && $past(
                alloc_idx_2
            ) == $clog2(
                DEPTH
            )'(i)) begin
          if ($past(dispatch_src1_cdb0_match_2) && !$past(dispatch_src1_repair_match_2))
            assert (src1_cdb_pend[i] && !src1_cdb_pend_lane[i]);
        end
        // Delivery: one cycle after pend, the source is ready and the pend
        // flag has retired.
        if ($past(src1_cdb_pend[i])) begin
          assert (rs_src1_ready[i]);
          assert (!src1_cdb_pend[i]);
        end
        if ($past(src2_cdb_pend[i])) begin
          assert (rs_src2_ready[i]);
          assert (!src2_cdb_pend[i]);
        end
        if (HAS_SRC3 && $past(src3_cdb_pend[i])) begin
          assert (rs_src3_ready[i]);
          assert (!src3_cdb_pend[i]);
        end
      end
    end
  end

  // -------------------------------------------------------------------------
  // Cover properties
  // -------------------------------------------------------------------------
  // Covers use the standalone input environment.
  generate
    if (FORMAL_STANDALONE_ENV) begin : gen_formal_covers
      always @(posedge i_clk) begin
        if (i_rst_n) begin
          cover_dispatch_and_issue : cover (dispatch_fire && issue_fire);

          // A broadcast overlaps a live entry; operand tags need not match.
          cover_cdb_wakeup : cover (i_cdb.valid && |rs_valid);

          cover_full : cover (full);

          cover_partial_flush : cover (i_flush_en && |rs_valid);

          // Entry dispatched in the cycle the CDB broadcasts its src1 tag
          cover_cdb_bypass_at_dispatch :
          cover (dispatch_fire && i_cdb.valid && !dispatch_src1_ready
                 && dispatch_src1_tag == i_cdb.tag);

          cover_deferred_cdb_delivery : cover (|src1_cdb_pend);

          cover_dispatch_2_wide : cover (dispatch_fire && dispatch_fire_2);

          cover_dispatch_2_only : cover (dispatch_fire_2 && !dispatch_fire);

          // Stage2 back-to-back: consumed and refilled in the same cycle
          cover_stage2_back_to_back : cover (stage2_accept && issue_fire);

          cover_stage2_flush : cover (stage2_should_flush);

          cover_stage2_blocked : cover (stage2_valid && !fu_ready && !stage2_should_flush);

          // The per-entry checks above reach the last entry: a wakeup, a
          // partial flush it survives, and a pend captured at dispatch.
          cover_last_entry_cdb_wakeup :
          cover (i_cdb.valid && rs_valid[DEPTH-1] && !i_flush_all && !i_flush_en &&
                 !rs_src1_ready[DEPTH-1] && rs_src1_tag[DEPTH-1] == i_cdb.tag);
          cover_last_entry_survives_partial_flush :
          cover (i_flush_en && !i_flush_all && rs_valid[DEPTH-1] &&
                 !should_flush_entry(rs_rob_tag[DEPTH-1], i_flush_tag, i_rob_head_tag));
          cover_last_entry_pend_capture :
          cover (dispatch_fire && !i_flush_all && !i_flush_en &&
                 free_idx == $clog2(DEPTH)'(DEPTH - 1) &&
                 dispatch_src1_cdb0_match && !dispatch_src1_repair_match);
          cover_last_entry_pend_delivery : cover (src1_cdb_pend[DEPTH-1]);
        end
      end
    end
  endgenerate

`ifdef RS_B2B_WAKEUP_PROOF
`define FROST_CHECK_WAKE
`endif
`endif  // RS_STAGE2_PAYLOAD_EQUIV_LOCAL_PROOF
`endif  // RS_PRETAG_LOCAL_PROOF
`endif  // FORMAL

`ifdef RS_SPLIT_HISTORY
`define FROST_CHECK_WAKE
  logic f_past_valid = 0;
  always_ff @(posedge i_clk) f_past_valid <= 1;
  if (DUAL_ISSUE && B2B_WAKEUP) begin : gen_split_history
    `include "rs_fold_delivery.svh"
    `include "rs_split.svh"
  end
`define FROST_WAKE_CONTRACT(pred) assert (pred)
`else
`define FROST_WAKE_CONTRACT(pred) assume (pred)
`endif
`ifdef FROST_CHECK_WAKE
`undef FROST_CHECK_WAKE
  // Back-to-back wakeup, with i_b2b_value and i_b2b_value_2 driven by the ALU
  // shims of both ports (formal/rs_b2b_wakeup_formal.sv). The environment
  // keeps live stage-2 tags off the CDB lanes and out of allocation, as the
  // ROB does. Each lane's register copies equal the stage-2 state they copy,
  // and a source matches at most one wakeup. Each issue edge captures the
  // woken ALU result in stage 2. For a watched producer that a consumer takes
  // its result from, the producer stays in its stage-2 register with the
  // packet its ALU read, until the unit takes it or a flush removes it, so
  // every later consumer and the unit see the same combinational result.
  if (B2B_WAKEUP && DUAL_ISSUE) begin : gen_b2b_proof
    wire [ReorderBufferTagWidth-1:0] stage2b_tag = o_issue_2.rob_tag;
    always_comb begin
`ifdef RS_SPLIT_HISTORY
      if (i_rst_n) begin
`endif
      if (i_cdb.valid) begin
        `FROST_WAKE_CONTRACT(!(stage2_valid && i_cdb.tag == stage2_rob_tag));
        `FROST_WAKE_CONTRACT(!(stage2b_valid && i_cdb.tag == stage2b_tag));
      end
      if (i_cdb_2.valid) begin
        `FROST_WAKE_CONTRACT(!(stage2_valid && i_cdb_2.tag == stage2_rob_tag));
        `FROST_WAKE_CONTRACT(!(stage2b_valid && i_cdb_2.tag == stage2b_tag));
      end
      if (dispatch_fire && !i_flush_all && !i_flush_en)
        `FROST_WAKE_CONTRACT(!(stage2b_valid && dispatch_rob_tag == stage2b_tag));
      if (dispatch_fire_2 && !i_flush_all && !i_flush_en)
        `FROST_WAKE_CONTRACT(!(stage2b_valid && dispatch_rob_tag_2 == stage2b_tag));
`ifdef RS_SPLIT_HISTORY
      end
`endif
    end

    // A source a lane wakes matches no other lane, stage 2 or CDB.
    function automatic logic b2b_one_wake(
        input logic [DEPTH-1:0] lane_0, input logic [DEPTH-1:0] lane_1,
        input logic [DEPTH-1:0] cdb_0, input logic [DEPTH-1:0] cdb_1);
      b2b_one_wake = ((lane_0 & (lane_1 | cdb_0 | cdb_1)) | (lane_1 & (cdb_0 | cdb_1))) == '0;
    endfunction
    always_comb begin
      if (i_rst_n && f_past_valid) begin
        p_b2b_lane_0_valid :
        assert (b2b_valid_bank_0 == {B2bCopies{stage2_valid && stage2_writes_cdb_hint}});
        p_b2b_lane_1_valid :
        assert (b2b_valid_bank_1 ==
                {B2bCopies{stage2b_valid && o_issue_writes_cdb_hint_2}});
        p_b2b_lane_0_tag :
        assert (!stage2_valid || b2b_tag_bank_0 == {B2bCopies{stage2_rob_tag}});
        p_b2b_lane_1_tag :
        assert (!stage2b_valid || b2b_tag_bank_1 == {B2bCopies{stage2b_tag}});
        p_b2b_src1_one_wake :
        assert (b2b_one_wake(src1_b2b_0, src1_b2b_1, src1_cdb_bypass, src1_cdb_bypass_l1));
        p_b2b_src2_one_wake :
        assert (b2b_one_wake(src2_b2b_0, src2_b2b_1, src2_cdb_bypass, src2_cdb_bypass_l1));
      end
    end

    // Port 0's (and, with B2B_PORT1, port 1's) issues on each lane this cycle.
    wire port0_lane0 = issue_fire && (issue_src1_b2b_0 || issue_src2_b2b_0);
    wire port0_lane1 = issue_fire && (issue_src1_b2b_1 || issue_src2_b2b_1);
    wire port1_lane0 = B2B_PORT1 && issue_fire_2 && (issue2_b2b_sel[0] || issue2_b2b_sel[2]);
    wire port1_lane1 = B2B_PORT1 && issue_fire_2 && (issue2_b2b_sel[1] || issue2_b2b_sel[3]);
    if (!B2B_PORT1) begin : gen_b2b_port1_no_lane
      always_comb begin
        if (i_rst_n && f_past_valid && issue_fire_2)
          p_b2b_port1_no_lane : assert (issue2_b2b_sel == '0);
      end
    end

    // The watched producer in either stage-2 register, and the packet fields
    // its ALU reads (port 1's shift amount included).
    (* anyconst *) logic [ReorderBufferTagWidth-1:0] f_watched;
    wire held_0 = stage2_valid && stage2_rob_tag == f_watched;
    wire held_1 = stage2b_valid && stage2b_tag == f_watched;
    wire capture_0 = (port0_lane0 || port1_lane0) && held_0;
    wire capture_1 = (port0_lane1 || port1_lane1) && held_1;
    wire take_0 = held_0 && stage2_accept;
    wire take_1 = held_1 && stage2b_accept_any;
    wire removed = (held_0 && stage2_should_flush) || (held_1 && stage2b_flush_any);
    localparam int unsigned PacketWidth = riscv_pkg::InstrOpWidth + 1 + XLEN + 2 * ValW + 5 + 6;
    wire [PacketWidth-1:0] packet_0 = {
      stage2_op,
      stage2_use_imm,
      stage2_imm,
      stage2_src1_value,
      stage2_src2_value,
      stage2_csr_imm,
      6'd0
    };
    wire [PacketWidth-1:0] packet_1 = {
      o_issue_2.op,
      o_issue_2.use_imm,
      o_issue_2.imm,
      o_issue_2.src1_value,
      o_issue_2.src2_value,
      o_issue_2.csr_imm,
      o_issue_shift_amount_2
    };
    logic f_recorded_q, f_lane_q;
    logic [PacketWidth-1:0] f_packet_q;
    always @(posedge i_clk) begin
      if (!i_rst_n) begin
        f_recorded_q <= 1'b0;
      end else begin
        if (f_recorded_q) begin
          // A consumer took the producer's result while the unit held the
          // producer: the producer stays in the same stage-2 register, with
          // the packet its ALU read then, until it leaves.
          p_b2b_producer_stays : assert (f_lane_q ? held_1 : held_0);
          p_b2b_producer_unchanged : assert ((f_lane_q ? packet_1 : packet_0) == f_packet_q);
        end
        if (take_0 || take_1 || removed) begin
          f_recorded_q <= 1'b0;
        end else if (capture_0 || capture_1) begin
          f_recorded_q <= 1'b1;
          f_lane_q <= capture_1;
          f_packet_q <= capture_1 ? packet_1 : packet_0;
        end
      end
    end

    // Each issue edge captures the woken word into the stage-2 operand.
    logic [3:0] f_port0_wake_q;
    logic [ValW-1:0] f_word_0_q, f_word_1_q;
    always @(posedge i_clk) begin
      f_port0_wake_q <= (i_rst_n && issue_fire) ?
          {issue_src2_b2b_1, issue_src2_b2b_0, issue_src1_b2b_1, issue_src1_b2b_0} : '0;
      f_word_0_q <= i_b2b_value;
      f_word_1_q <= i_b2b_value_2;
      if (i_rst_n && f_past_valid) begin
        if (f_port0_wake_q[0]) p_b2b_port0_src1_lane0 : assert (stage2_src1_value == f_word_0_q);
        if (f_port0_wake_q[1]) p_b2b_port0_src1_lane1 : assert (stage2_src1_value == f_word_1_q);
        if (f_port0_wake_q[2]) p_b2b_port0_src2_lane0 : assert (stage2_src2_value == f_word_0_q);
        if (f_port0_wake_q[3]) p_b2b_port0_src2_lane1 : assert (stage2_src2_value == f_word_1_q);
      end
    end

    if (B2B_PORT1) begin : gen_b2b_port1_proof
      logic [3:0] f_port1_wake_q;
      always @(posedge i_clk) begin
        f_port1_wake_q <= (i_rst_n && issue_fire_2) ? issue2_b2b_sel : '0;
        if (i_rst_n && f_past_valid) begin
          if (f_port1_wake_q[0])
            p_b2b_port1_src1_lane0 : assert (o_issue_2.src1_value == f_word_0_q);
          if (f_port1_wake_q[1])
            p_b2b_port1_src1_lane1 : assert (o_issue_2.src1_value == f_word_1_q);
          if (f_port1_wake_q[2])
            p_b2b_port1_src2_lane0 : assert (o_issue_2.src2_value == f_word_0_q);
          if (f_port1_wake_q[3])
            p_b2b_port1_src2_lane1 : assert (o_issue_2.src2_value == f_word_1_q);
          c_b2b_port1_lane0 : cover (port1_lane0);
          c_b2b_port1_lane1 : cover (port1_lane1);
        end
      end
    end

    // A port-0 stage-2 packet that issued on a lane, for the chain of three.
    logic f_stage2_b2b_q;
    always @(posedge i_clk) begin
      if (!i_rst_n || stage2_should_flush) f_stage2_b2b_q <= 1'b0;
      else if (issue_fire) f_stage2_b2b_q <= port0_lane0 || port0_lane1;
      else if (stage2_accept) f_stage2_b2b_q <= 1'b0;
    end
    always @(posedge i_clk) begin
      if (i_rst_n && f_past_valid) begin
        c_b2b_port0_lane0 : cover (port0_lane0);
        c_b2b_port0_lane1 : cover (port0_lane1);
        c_b2b_capture_while_held : cover (f_recorded_q && take_1);
        c_b2b_chain_of_three : cover (f_stage2_b2b_q && port0_lane0);
      end
    end
  end

  // MEM_RS and MUL_RS forms, with INT_RS's lanes and their words on free
  // inputs. The environment keeps the lane tags distinct and off the CDB
  // lanes, as INT_RS's live stage-2 tags are. A source a lane wakes matches
  // no other lane, stage 2 or CDB, and an entry issued on a lane presents
  // that lane's word of the issue cycle as its operand.
  if (B2B_WAKEUP && B2B_EXTERNAL_LANES) begin : gen_b2b_external_proof
    always_comb begin
`ifdef RS_SPLIT_HISTORY
      if (i_rst_n) begin
`endif
      if (i_b2b_lane_valid[0] && i_b2b_lane_valid[1])
        `FROST_WAKE_CONTRACT(i_b2b_lane_tag[0] != i_b2b_lane_tag[1]);
      for (int k = 0; k < 2; k++) begin
        if (i_b2b_lane_valid[k] && i_cdb.valid) `FROST_WAKE_CONTRACT(i_cdb.tag !=
            i_b2b_lane_tag[k]);
        if (i_b2b_lane_valid[k] && i_cdb_2.valid) `FROST_WAKE_CONTRACT(i_cdb_2.tag !=
            i_b2b_lane_tag[k]);
      end
`ifdef RS_SPLIT_HISTORY
      end
`endif
    end
    function automatic logic one_wake(
        input logic [DEPTH-1:0] lane_0, input logic [DEPTH-1:0] lane_1,
        input logic [DEPTH-1:0] cdb_0, input logic [DEPTH-1:0] cdb_1);
      one_wake = ((lane_0 & (lane_1 | cdb_0 | cdb_1)) | (lane_1 & (cdb_0 | cdb_1))) == '0;
    endfunction
    always_comb begin
      if (i_rst_n && f_past_valid) begin
        p_b2b_ext_src1_one_wake :
        assert (one_wake(src1_b2b_0, src1_b2b_1, src1_cdb_bypass, src1_cdb_bypass_l1));
        p_b2b_ext_src2_one_wake :
        assert (one_wake(src2_b2b_0, src2_b2b_1, src2_cdb_bypass, src2_cdb_bypass_l1));
      end
    end
    logic [3:0] f_wake_q;
    logic [ValW-1:0] f_word_0_q, f_word_1_q;
    always @(posedge i_clk) begin
      f_wake_q <= (i_rst_n && issue_fire) ?
          {issue_src2_b2b_1, issue_src2_b2b_0, issue_src1_b2b_1, issue_src1_b2b_0} : '0;
      f_word_0_q <= i_b2b_value;
      f_word_1_q <= i_b2b_value_2;
      if (i_rst_n && f_past_valid) begin
        if (f_wake_q[0]) p_b2b_ext_src1_lane0 : assert (o_issue.src1_value == f_word_0_q);
        if (f_wake_q[1]) p_b2b_ext_src1_lane1 : assert (o_issue.src1_value == f_word_1_q);
        if (f_wake_q[2]) p_b2b_ext_src2_lane0 : assert (o_issue.src2_value == f_word_0_q);
        if (f_wake_q[3]) p_b2b_ext_src2_lane1 : assert (o_issue.src2_value == f_word_1_q);
        c_b2b_ext_lane0 : cover (issue_fire && (issue_src1_b2b_0 || issue_src2_b2b_0));
        c_b2b_ext_lane1 : cover (issue_fire && (issue_src1_b2b_1 || issue_src2_b2b_1));
        c_b2b_ext_both_lanes : cover (issue_fire && issue_src1_b2b_0 && issue_src2_b2b_1);
      end
    end
  end
`endif

`undef FROST_WAKE_CONTRACT

`ifdef RS_DISPATCH_DEFER_LOCAL_PROOF
  // Reference equations, with the ready qualification inside both CDB matches.
  wire [ReorderBufferTagWidth:0] f_dispatch_lane1 = DISPATCH_CDB_2_VIEW ?
      {i_dispatch_cdb_2_valid, i_dispatch_cdb_2_tag} : {i_cdb_2.valid, i_cdb_2.tag};
  always_comb begin
    assert ({dispatch_src1_cdb1_match, dispatch_src2_cdb1_match, dispatch_src3_cdb1_match,
             dispatch_src1_cdb1_match_2, dispatch_src2_cdb1_match_2,
             dispatch_src3_cdb1_match_2} == {
        !dispatch_src1_ready && {1'b1, dispatch_src1_tag} == f_dispatch_lane1,
        !dispatch_src2_ready && {1'b1, dispatch_src2_tag} == f_dispatch_lane1,
        !dispatch_src3_ready && {1'b1, dispatch_src3_tag} == f_dispatch_lane1,
        !dispatch_src1_ready_2 && {1'b1, dispatch_src1_tag_2} == f_dispatch_lane1,
        !dispatch_src2_ready_2 && {1'b1, dispatch_src2_tag_2} == f_dispatch_lane1,
        !dispatch_src3_ready_2 && {1'b1, dispatch_src3_tag_2} == f_dispatch_lane1});
    assert (dispatch_src1_cdb_defer ==
        ((dispatch_src1_cdb0_match || dispatch_src1_cdb1_match) &&
         !dispatch_src1_repair_match));
    assert (dispatch_src2_cdb_defer ==
        ((dispatch_src2_cdb0_match || dispatch_src2_cdb1_match) &&
         !dispatch_src2_repair_match));
    assert (dispatch_src3_cdb_defer ==
        ((dispatch_src3_cdb0_match || dispatch_src3_cdb1_match) &&
         !dispatch_src3_repair_match));
    assert (dispatch_src1_cdb_defer_2 ==
        ((dispatch_src1_cdb0_match_2 || dispatch_src1_cdb1_match_2) &&
         !dispatch_src1_repair_match_2));
    assert (dispatch_src2_cdb_defer_2 ==
        ((dispatch_src2_cdb0_match_2 || dispatch_src2_cdb1_match_2) &&
         !dispatch_src2_repair_match_2));
    assert (dispatch_src3_cdb_defer_2 ==
        ((dispatch_src3_cdb0_match_2 || dispatch_src3_cdb1_match_2) &&
         !dispatch_src3_repair_match_2));
  end
`endif

`ifdef RS_INDEXED_DEFERRED_FOLD_LOCAL_PROOF
  function automatic logic [ValW:0] f_original_indexed_write(
      input logic dispatch1, input logic dispatch2, input logic resident, input logic ready,
      input logic live0, input logic live1, input logic target1, input logic target2,
      input logic repair1, input logic repair2, input logic pending, input logic lane,
      input logic [ValW-1:0] d1, input logic [ValW-1:0] d2, input logic [ValW-1:0] c0,
      input logic [ValW-1:0] c1, input logic [ValW-1:0] r1, input logic [ValW-1:0] r2,
      input logic [ValW-1:0] q0, input logic [ValW-1:0] q1);
    begin
      f_original_indexed_write = '0;
      if (dispatch1) f_original_indexed_write = {1'b1, d1};
      if (dispatch2) f_original_indexed_write = {1'b1, d2};
      if (resident && !ready) begin
        if (live0) f_original_indexed_write = {1'b1, c0};
        else if (live1) f_original_indexed_write = {1'b1, c1};
        else if (target1 && repair1) f_original_indexed_write = {1'b1, r1};
        else if (target2 && repair2) f_original_indexed_write = {1'b1, r2};
      end
      if (pending) f_original_indexed_write = {1'b1, lane ? q1 : q0};
    end
  endfunction

  for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_fold_write_proof
    wire [ValW:0] reference_src1 = f_original_indexed_write(
        indexed_dispatch1_write[entry],
        indexed_dispatch2_write[entry],
        rs_valid[entry],
        rs_src1_ready[entry],
        i_cdb.valid && rs_src1_tag[entry] == i_cdb.tag,
        i_cdb_2.valid && rs_src1_tag[entry] == i_cdb_2.tag,
        repair_slot1_target_q[entry],
        repair_slot2_target_q[entry],
        i_repair_valid_1,
        i_repair_valid_4,
        src1_cdb_pend[entry],
        src1_cdb_pend_lane[entry],
        dispatch_src1_stored_value,
        dispatch_src1_stored_value_2,
        i_cdb.value,
        i_cdb_2.value,
        i_repair_value_1,
        i_repair_value_4,
        cdb0_value_q,
        cdb1_value_q
    );
    always_comb begin
      if (i_rst_n) begin
        assert ($onehot0(indexed_src1_write_sel[entry]));
`ifdef FROST_RVY
        assert (indexed_src1_enable[entry] == (reference_src1[ValW] ||
            (SPECULATIVE_DATA_WRITES && !HAS_SRC3 && !FWD_WAKE &&
             rs_valid[entry] && !rs_src1_ready[entry])));
`else
        assert ((|indexed_src1_write_sel[entry]) == reference_src1[ValW]);
`endif
        if (reference_src1[ValW])
          assert (indexed_src1_write_data[entry] == reference_src1[ValW-1:0]);
      end
    end
    wire [ValW:0] reference_src2 = f_original_indexed_write(
        indexed_dispatch1_write[entry],
        indexed_dispatch2_write[entry],
        rs_valid[entry],
        rs_src2_ready[entry],
        i_cdb.valid && rs_src2_tag[entry] == i_cdb.tag,
        i_cdb_2.valid && rs_src2_tag[entry] == i_cdb_2.tag,
        repair_slot1_target_q[entry],
        repair_slot2_target_q[entry],
        i_repair_valid_2,
        i_repair_valid_5,
        src2_cdb_pend[entry],
        src2_cdb_pend_lane[entry],
        dispatch_src2_stored_value,
        dispatch_src2_stored_value_2,
        i_cdb.value,
        i_cdb_2.value,
        i_repair_value_2,
        i_repair_value_5,
        cdb0_value_q,
        cdb1_value_q
    );
    always_comb begin
      if (i_rst_n) begin
        assert ($onehot0(indexed_src2_write_sel[entry]));
`ifdef FROST_RVY
        assert (indexed_src2_enable[entry] == (reference_src2[ValW] ||
            (SPECULATIVE_DATA_WRITES && !HAS_SRC3 && !FWD_WAKE &&
             rs_valid[entry] && !rs_src2_ready[entry])));
`else
        assert ((|indexed_src2_write_sel[entry]) == reference_src2[ValW]);
`endif
        if (reference_src2[ValW])
          assert (indexed_src2_write_data[entry] == reference_src2[ValW-1:0]);
      end
    end
    if (HAS_SRC3) begin : gen_src3
      wire [ValW:0] reference_src3 = f_original_indexed_write(
          indexed_dispatch1_write[entry],
          indexed_dispatch2_write[entry],
          rs_valid[entry],
          rs_src3_ready[entry],
          i_cdb.valid && rs_src3_tag[entry] == i_cdb.tag,
          i_cdb_2.valid && rs_src3_tag[entry] == i_cdb_2.tag,
          repair_slot1_target_q[entry],
          repair_slot2_target_q[entry],
          i_repair_valid_3,
          i_repair_valid_6,
          src3_cdb_pend[entry],
          src3_cdb_pend_lane[entry],
          dispatch_src3_stored_value,
          dispatch_src3_stored_value_2,
          i_cdb.value,
          i_cdb_2.value,
          i_repair_value_3,
          i_repair_value_6,
          cdb0_value_q,
          cdb1_value_q
      );
      always_comb begin
        if (i_rst_n) begin
          assert ($onehot0(indexed_src3_write_sel[entry]));
          assert ((|indexed_src3_write_sel[entry]) == reference_src3[ValW]);
          if (reference_src3[ValW])
            assert (indexed_src3_write_data[entry] == reference_src3[ValW-1:0]);
        end
      end
    end
  end

  // Check shared delivery control and values under the standalone dispatch
  // requirements and reset. Repair and CDB values remain arbitrary.
  reg f_fold_past_valid;
  initial f_fold_past_valid = 1'b0;
  always @(posedge i_clk) f_fold_past_valid <= 1'b1;
  initial assume (!i_rst_n);
  always @(posedge i_clk) begin
    if (f_fold_past_valid) assume (i_rst_n);
  end
  always_comb begin
    // Apply the same dispatch requirements as the standalone station.
    if (i_flush_en) begin
      assume (!dispatch_valid);
      assume (!dispatch_valid_2);
    end
    if (full && !i_flush_all && !i_flush_en) assume (!dispatch_valid);
    if (dispatch_valid && full_for_2 && !i_flush_all && !i_flush_en) assume (!dispatch_valid_2);
    if (!dispatch_valid && full && !i_flush_all && !i_flush_en) assume (!dispatch_valid_2);

`ifdef RS_FOLD_DELIVERY
    if (!i_flush_all && !i_flush_en) begin
      if (dispatch_fire) assume (i_intent_1);
      if (dispatch_fire_2) assume (i_intent_1 == dispatch_fire);
    end
`else
    assume (i_intent_1 == dispatch_valid);
`endif
    if (i_rst_n) begin
      assert ($onehot0(repair_slot1_target_q));
      assert ($onehot0(repair_slot2_target_q));
      assert ((src1_cdb_pend & ~(repair_slot1_target_q | repair_slot2_target_q)) == '0);
      assert ((src2_cdb_pend & ~(repair_slot1_target_q | repair_slot2_target_q)) == '0);
      if (HAS_SRC3)
        assert ((src3_cdb_pend & ~(repair_slot1_target_q | repair_slot2_target_q)) == '0);
      for (int entry = 0; entry < DEPTH; entry++) begin
        if (repair_slot1_target_q[entry] && !src1_cdb_pend[entry])
          assert (indexed_delivery_1 == i_repair_value_1);
        if (repair_slot2_target_q[entry] && !src1_cdb_pend[entry])
          assert (indexed_delivery_4 == i_repair_value_4);
        if (src1_cdb_pend[entry])
          assert ((repair_slot1_target_q[entry] ? indexed_delivery_1 : indexed_delivery_4) ==
                  (src1_cdb_pend_lane[entry] ? cdb1_value_q : cdb0_value_q));
        if (repair_slot1_target_q[entry] && !src2_cdb_pend[entry])
          assert (indexed_delivery_2 == i_repair_value_2);
        if (repair_slot2_target_q[entry] && !src2_cdb_pend[entry])
          assert (indexed_delivery_5 == i_repair_value_5);
        if (src2_cdb_pend[entry])
          assert ((repair_slot1_target_q[entry] ? indexed_delivery_2 : indexed_delivery_5) ==
                  (src2_cdb_pend_lane[entry] ? cdb1_value_q : cdb0_value_q));
        if (HAS_SRC3) begin
          if (repair_slot1_target_q[entry] && !src3_cdb_pend[entry])
            assert (indexed_delivery_3 == i_repair_value_3);
          if (repair_slot2_target_q[entry] && !src3_cdb_pend[entry])
            assert (indexed_delivery_6 == i_repair_value_6);
          if (src3_cdb_pend[entry])
            assert ((repair_slot1_target_q[entry] ? indexed_delivery_3 : indexed_delivery_6) ==
                  (src3_cdb_pend_lane[entry] ? cdb1_value_q : cdb0_value_q));
        end
      end
      cover (dispatch_fire_2 && !dispatch_fire);
      cover ((|src1_cdb_pend) && (|src2_cdb_pend));
      cover ((|src1_cdb_pend) && i_flush_all);
      cover ((|src2_cdb_pend) && i_flush_en);
    end
  end
`endif
`ifdef RS_PRIMARY_PAYLOAD_LOCAL_PROOF
  always_comb begin
    if (CAPTURE_PRIMARY_EFFECTIVE_OPERANDS) begin
      p_primary_payload_select_matches_index :
      assert (primary_issue_onehot == (PayloadDepth'(1) << issue_idx));
    end
  end
`endif
`ifdef RS_PRIMARY_PAYLOAD_LOCAL_PROOF
  always_comb begin
    assert ({primary_issue_tag, primary_issue_use_imm, primary_issue_hint, primary_issue_divide} ==
            {rs_rob_tag[issue_idx], rs_use_imm[issue_idx],
             rs_writes_cdb_hint[issue_idx], rs_is_divide[issue_idx]});
    if (CAPTURE_PRIMARY_EFFECTIVE_OPERANDS) begin
      assert (issue1_clear_mask == ({DEPTH{issue_fire}} & index_to_onehot(issue_idx)));
      assert ($clog2(
          DEPTH
      )'({payload_group_idx, payload_group_pick[payload_group_idx]}) == issue_idx);
    end
  end
`endif

`ifdef RS_STAGE2_PAYLOAD_EQUIV_LOCAL_PROOF
  // Compare the fu_ready stage2 payload load against the issue_fire capture
  // across flushes, stalls, back-to-back issues, and mid-run resets.
  initial assume (!i_rst_n);

  reg f_stage2_equiv_past_valid;
  initial f_stage2_equiv_past_valid = 1'b0;
  always @(posedge i_clk) f_stage2_equiv_past_valid <= 1'b1;

  reg f_stage2_issue_seen_q;
  initial f_stage2_issue_seen_q = 1'b0;
  always @(posedge i_clk) begin
    if (i_rst_n && issue_fire) f_stage2_issue_seen_q <= 1'b1;
  end

  logic [ReorderBufferTagWidth-1:0] f_ref_stage2_rob_tag;
  riscv_pkg::instr_op_e f_ref_stage2_op;
  logic f_ref_stage2_is_divide;
  logic [ValW-1:0] f_ref_stage2_src1_value;
  logic [ValW-1:0] f_ref_stage2_src2_value;
  logic [ValW-1:0] f_ref_stage2_src3_value;
  logic [ValW-1:0] f_ref_stage2_src1_bypass_mask;
  logic [ValW-1:0] f_ref_stage2_src1_bypass_mask_l1;
  logic [ValW-1:0] f_ref_stage2_src2_bypass_mask;
  logic [ValW-1:0] f_ref_stage2_src2_bypass_mask_l1;
  logic [ValW-1:0] f_ref_stage2_src3_bypass_mask;
  logic [ValW-1:0] f_ref_stage2_src3_bypass_mask_l1;
  logic [ValW-1:0] f_ref_stage2_cdb_value;
  logic [ValW-1:0] f_ref_stage2_cdb_value_l1;
  logic [XLEN-1:0] f_ref_stage2_imm;
  logic [11:0] f_ref_stage2_jalr_imm;
  logic f_ref_stage2_use_imm;
  logic f_ref_stage2_writes_cdb_hint;
  logic [2:0] f_ref_stage2_rm;
  logic f_ref_stage2_predicted_taken;
  logic f_ref_stage2_predicted_target_ok;
  logic f_ref_stage2_is_compressed;
  logic f_ref_stage2_is_fp_mem;
  logic f_ref_stage2_mem_needs_lq;
  logic f_ref_stage2_mem_needs_sq;
  riscv_pkg::mem_size_e f_ref_stage2_mem_size;
  logic f_ref_stage2_mem_signed;
  logic [11:0] f_ref_stage2_csr_addr;
  logic [4:0] f_ref_stage2_csr_imm;
  logic f_ref_stage2_has_checkpoint;
  logic [CheckpointIdWidth-1:0] f_ref_stage2_checkpoint_id;
  logic f_ref_stage2_is_call;
  logic f_ref_stage2_is_return;
  logic f_ref_stage2_is_branch_class;
  logic f_ref_stage2_is_jal;
  logic f_ref_stage2_is_jalr;
  riscv_pkg::branch_taken_op_e f_ref_stage2_branch_op;

  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
    end else if (stage2_should_flush) begin
    end else if (issue_fire) begin
      f_ref_stage2_rob_tag <= primary_issue_tag;
      f_ref_stage2_op <= riscv_pkg::instr_op_e'(pl_op_bits);
      f_ref_stage2_is_divide <= primary_issue_divide;
      if (CAPTURE_PRIMARY_EFFECTIVE_OPERANDS) begin
        f_ref_stage2_src1_value <= issue_src1_final;
        f_ref_stage2_src2_value <= issue_src2_final;
      end else begin
        f_ref_stage2_src1_value <= src1_b2b_0[issue_idx] ? i_b2b_value :
            src1_b2b_1[issue_idx] ? i_b2b_value_2 : (src1_repair_sel[issue_idx] != 3'd0) ?
            repair_value_for_sel(src1_repair_sel[issue_idx]) : rs_src1_value[issue_idx];
        f_ref_stage2_src2_value <= src2_b2b_0[issue_idx] ? i_b2b_value :
            src2_b2b_1[issue_idx] ? i_b2b_value_2 : (src2_repair_sel[issue_idx] != 3'd0) ?
            repair_value_for_sel(src2_repair_sel[issue_idx]) : rs_src2_value[issue_idx];
        f_ref_stage2_src1_bypass_mask <= {ValW{src1_cdb_bypass[issue_idx]}};
        f_ref_stage2_src2_bypass_mask <= {ValW{src2_cdb_bypass[issue_idx]}};
        f_ref_stage2_src1_bypass_mask_l1 <= {ValW{src1_cdb_bypass_l1[issue_idx]}};
        f_ref_stage2_src2_bypass_mask_l1 <= {ValW{src2_cdb_bypass_l1[issue_idx]}};
      end
      if (HAS_SRC3) begin
        f_ref_stage2_src3_value <= (src3_repair_sel[issue_idx] != 3'd0) ? repair_value_for_sel(
            src3_repair_sel[issue_idx]
        ) : rs_src3_value[issue_idx];
        f_ref_stage2_src3_bypass_mask <= {ValW{src3_cdb_bypass[issue_idx]}};
        f_ref_stage2_src3_bypass_mask_l1 <= {ValW{src3_cdb_bypass_l1[issue_idx]}};
      end
      f_ref_stage2_cdb_value <= i_cdb.value;
      f_ref_stage2_cdb_value_l1 <= i_cdb_2.value;
      f_ref_stage2_imm <= pl_imm;
      f_ref_stage2_jalr_imm <= pl_jalr_imm;
      f_ref_stage2_use_imm <= primary_issue_use_imm;
      f_ref_stage2_writes_cdb_hint <= TRACK_INT_WRITEBACK_HINT ? primary_issue_hint : 1'b0;
      f_ref_stage2_rm <= pl_rm;
      f_ref_stage2_predicted_taken <= pl_predicted_taken;
      f_ref_stage2_predicted_target_ok <= pl_predicted_target_ok;
      f_ref_stage2_is_compressed <= pl_is_compressed;
      f_ref_stage2_is_fp_mem <= pl_is_fp_mem;
      f_ref_stage2_mem_needs_lq <= pl_mem_needs_lq;
      f_ref_stage2_mem_needs_sq <= pl_mem_needs_sq;
      f_ref_stage2_mem_size <= riscv_pkg::mem_size_e'(pl_mem_size_bits);
      f_ref_stage2_mem_signed <= pl_mem_signed;
      f_ref_stage2_csr_addr <= pl_csr_addr;
      f_ref_stage2_csr_imm <= pl_csr_imm;
      f_ref_stage2_has_checkpoint <= pl_has_checkpoint;
      f_ref_stage2_checkpoint_id <= pl_checkpoint_id;
      f_ref_stage2_is_call <= pl_is_call;
      f_ref_stage2_is_return <= pl_is_return;
      f_ref_stage2_is_branch_class <= pl_is_branch_class;
      f_ref_stage2_is_jal <= pl_is_jal;
      f_ref_stage2_is_jalr <= pl_is_jalr;
      f_ref_stage2_branch_op <= riscv_pkg::branch_taken_op_e'(pl_branch_op_bits);
    end
  end

  always_comb begin
    if (f_stage2_equiv_past_valid && stage2_valid) begin
      p_stage2_payload_equiv :
      assert ({stage2_rob_tag, stage2_op, stage2_is_divide, stage2_src1_value, stage2_src2_value,
               stage2_cdb_value, stage2_cdb_value_l1, stage2_imm, stage2_jalr_imm,
               stage2_use_imm, stage2_writes_cdb_hint, stage2_rm, stage2_predicted_taken,
               stage2_predicted_target_ok, stage2_is_compressed, stage2_is_fp_mem,
               stage2_mem_needs_lq, stage2_mem_needs_sq, stage2_mem_size, stage2_mem_signed,
               stage2_csr_addr, stage2_csr_imm, stage2_has_checkpoint, stage2_checkpoint_id,
               stage2_is_call, stage2_is_return, stage2_is_branch_class, stage2_is_jal,
               stage2_is_jalr, stage2_branch_op} ==
              {f_ref_stage2_rob_tag, f_ref_stage2_op, f_ref_stage2_is_divide,
               f_ref_stage2_src1_value, f_ref_stage2_src2_value, f_ref_stage2_cdb_value,
               f_ref_stage2_cdb_value_l1, f_ref_stage2_imm, f_ref_stage2_jalr_imm,
               f_ref_stage2_use_imm, f_ref_stage2_writes_cdb_hint, f_ref_stage2_rm,
               f_ref_stage2_predicted_taken, f_ref_stage2_predicted_target_ok,
               f_ref_stage2_is_compressed, f_ref_stage2_is_fp_mem, f_ref_stage2_mem_needs_lq,
               f_ref_stage2_mem_needs_sq, f_ref_stage2_mem_size, f_ref_stage2_mem_signed,
               f_ref_stage2_csr_addr, f_ref_stage2_csr_imm, f_ref_stage2_has_checkpoint,
               f_ref_stage2_checkpoint_id, f_ref_stage2_is_call, f_ref_stage2_is_return,
               f_ref_stage2_is_branch_class, f_ref_stage2_is_jal, f_ref_stage2_is_jalr,
               f_ref_stage2_branch_op});
      if (!CAPTURE_PRIMARY_EFFECTIVE_OPERANDS) begin
        p_stage2_bypass_mask_equiv :
        assert ({stage2_src1_bypass_mask, stage2_src2_bypass_mask,
                 stage2_src1_bypass_mask_l1, stage2_src2_bypass_mask_l1} ==
                {f_ref_stage2_src1_bypass_mask, f_ref_stage2_src2_bypass_mask,
                 f_ref_stage2_src1_bypass_mask_l1, f_ref_stage2_src2_bypass_mask_l1});
      end
      if (HAS_SRC3) begin
        p_stage2_src3_equiv :
        assert ({stage2_src3_value, stage2_src3_bypass_mask, stage2_src3_bypass_mask_l1} ==
                {f_ref_stage2_src3_value, f_ref_stage2_src3_bypass_mask,
                 f_ref_stage2_src3_bypass_mask_l1});
      end
    end
    if (f_stage2_issue_seen_q) begin
      p_stage2_jalr_held_equiv : assert (o_issue_is_jalr == f_ref_stage2_is_jalr);
      if (DIVIDE_ISSUE_GATE) begin
        p_stage2_mul_op_held_equiv : assert (o_issue.op == f_ref_stage2_op);
      end
    end
  end

  if (FWD_WAKE) begin : gen_forward_operand_proof
    // Observe any resident row. A pending delivery writes the value that
    // follows the wake, including when a flush clears the row on that edge.
    (* anyconst *) logic [$clog2(DEPTH)-1:0] f_row;
    logic [2:0] f_match, f_cdb;
    logic [3*ValW-1:0] f_masks, f_expected_masks, f_operands;
    assign f_masks = {stage2_src3_fwd_mask, stage2_src2_fwd_mask, stage2_src1_fwd_mask};
    assign f_expected_masks = {{ValW{f_match[2]}}, {ValW{f_match[1]}}, {ValW{f_match[0]}}};
    assign f_operands = {o_issue.src1_value, o_issue.src2_value, o_issue.src3_value};
    assign f_match[0] = i_fwd_wake_valid && !rs_src1_ready[issue_idx] &&
        !src1_cdb_pend[issue_idx] && !src1_fwd_pend[issue_idx] &&
        rs_src1_tag[issue_idx] == i_fwd_wake_tag;
    assign f_cdb[0] = src1_cdb_bypass[issue_idx] || src1_cdb_bypass_l1[issue_idx];
    assign f_match[1] = i_fwd_wake_valid && !rs_src2_ready[issue_idx] &&
        !src2_cdb_pend[issue_idx] && !src2_fwd_pend[issue_idx] &&
        rs_src2_tag[issue_idx] == i_fwd_wake_tag;
    assign f_cdb[1] = src2_cdb_bypass[issue_idx] || src2_cdb_bypass_l1[issue_idx];
    assign f_match[2] = i_fwd_wake_valid && !rs_src3_ready[issue_idx] &&
        !src3_cdb_pend[issue_idx] && !src3_fwd_pend[issue_idx] &&
        rs_src3_tag[issue_idx] == i_fwd_wake_tag;
    assign f_cdb[2] = src3_cdb_bypass[issue_idx] || src3_cdb_bypass_l1[issue_idx];

    always @(posedge i_clk) begin
      if (f_stage2_equiv_past_valid && i_rst_n && $past(i_rst_n)) begin
        if ($past(issue_fire)) begin
          p_forward_mask : assert (f_masks == $past(f_expected_masks));
          if ($past(f_match[0] && !f_cdb[0]))
            p_forward_src1 : assert (o_issue.src1_value == ValW'(i_fwd_value));
          if ($past(f_match[1] && !f_cdb[1]))
            p_forward_src2 : assert (o_issue.src2_value == ValW'(i_fwd_value));
          if ($past(f_match[2] && !f_cdb[2]))
            p_forward_src3 : assert (o_issue.src3_value == ValW'(i_fwd_value));
        end
        if ($past(stage2_valid && !stage2_accept && !stage2_should_flush))
          p_held_forward_operands :
          assert (stage2_valid && f_operands == $past(f_operands));
        if (int'(f_row) < DEPTH) begin
          if ($past(src1_fwd_pend[f_row]))
            p_resident_forward_src1 :
            assert (rs_src1_ready[f_row] && rs_src1_value[f_row] == ValW'($past(i_fwd_value)));
          if ($past(src2_fwd_pend[f_row]))
            p_resident_forward_src2 :
            assert (rs_src2_ready[f_row] && rs_src2_value[f_row] == ValW'($past(i_fwd_value)));
          if ($past(src3_fwd_pend[f_row]))
            p_resident_forward_src3 :
            assert (rs_src3_ready[f_row] && rs_src3_value[f_row] == ValW'($past(i_fwd_value)));
        end
      end
    end
  end

`ifdef RS_STAGE2_PAYLOAD_EQUIV_COVER
  always @(posedge i_clk) begin
    if (f_stage2_equiv_past_valid && i_rst_n && $past(i_rst_n)) begin
      cover_stage2_ready_fall :
      cover ($past(issue_fire) && stage2_valid && !fu_ready);
      cover_stage2_flush_in_issue_cycle :
      cover (any_ready && fu_ready && can_issue_to_stage2 && i_flush_en && !issue_fire);
      cover_stage2_partial_flush_after_issue :
      cover ($past(issue_fire) && stage2_valid && i_flush_en && !i_flush_all &&
             stage2_should_flush);
      cover_stage2_back_to_back :
      cover ($past(issue_fire) && stage2_accept && issue_fire);
      cover_stage2_held_then_flushed :
      cover ($past(stage2_valid && !fu_ready && !stage2_should_flush) &&
             stage2_valid && stage2_should_flush);
    end
    if (f_stage2_equiv_past_valid && !i_rst_n) begin
      cover_stage2_midrun_reset :
      cover ($past(stage2_valid && i_rst_n));
    end
  end
`endif
`endif


`ifdef RS_FOLD_DELIVERY
`include "rs_fold_delivery.svh"
`endif

`ifdef RS_MEM_HISTORY
`include "rs_mem_history.svh"
`endif

endmodule
