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
 * FU CDB Adapter
 *
 * One-entry (DEPTH=1) or two-entry FIFO (DEPTH=2) buffer between an FU and
 * the CDB arbiter. Idle inputs pass through with zero latency unless
 * REGISTER_OUTPUT is set for timing. An ungranted result is held until
 * granted; o_result_pending marks occupancy >= 1 and o_result_full marks full
 * occupancy (equal to o_result_pending when DEPTH=1, occupancy == 2 when
 * DEPTH=2). REGISTER_OUTPUT captures inputs before presenting them, adding
 * one cycle (DEPTH=1 only).
 *
 * When DEPTH=1 with ALLOW_GRANT_REFILL, a grant can replace a held result
 * with a new input; a pending adapter ignores new inputs without a grant, and
 * a grant without a refill returns it to idle. When DEPTH=2, occupancy 0
 * captures every valid arrival into held_result for live CDB value restore,
 * occupancy 1 holds the front result and accepts one more arrival (into the
 * front slot on a grant or front-slot partial flush, otherwise into the back
 * slot), and occupancy 2 asserts o_result_full and promotes the back slot to
 * the front slot when the front slot leaves.
 *
 * i_flush clears pending state at the next edge; the arbiter must suppress
 * broadcasts during that cycle. i_flush_en suppresses held and incoming
 * results younger than i_flush_tag, measured from i_rob_head_tag. A squashed
 * input cannot enter the buffer, and squashed held entries are removed
 * independently (compacting a surviving back entry to the front when DEPTH=2).
 */

module fu_cdb_adapter #(
    parameter int unsigned DEPTH = 1,
    parameter bit ALLOW_GRANT_REFILL = 1'b1,
    // Set to 0 only if valid inputs cannot arrive while pending (DEPTH=1).
    // This uses i_fu_result.valid as the payload write enable;
    // ALLOW_GRANT_REFILL still controls result_pending.
    parameter bit ALLOW_GRANT_REFILL_PAYLOAD_WRITE = 1'b1,
    parameter bit REGISTER_OUTPUT = 1'b0,
    // Requires a grant for every valid output unless i_flush discards it,
    // with DEPTH=1, REGISTER_OUTPUT=0 and ALLOW_GRANT_REFILL=0. Pending stays
    // zero. The wrapper uses this for the two highest-priority CDB sources.
    parameter bit ALWAYS_GRANTED = 1'b0,
    // Take the input's partial-flush age compare from i_fu_result_younger,
    // which a producer that selects the input tag late forms ahead of the
    // select. It must equal the tag compare while i_fu_result.valid and
    // i_flush_en are both set; otherwise i_fu_result_younger is ignored.
    parameter bit INPUT_YOUNGER_PRECOMPUTED = 1'b0
) (
    input logic i_clk,
    input logic i_rst_n,

    // FU result input (level signal: valid while result available)
    input riscv_pkg::fu_complete_t i_fu_result,
    // i_fu_result.tag younger than i_flush_tag (INPUT_YOUNGER_PRECOMPUTED only)
    input logic                    i_fu_result_younger,

    // CDB arbiter interface
    output riscv_pkg::fu_complete_t o_fu_complete,
    input  logic                    i_grant,

    // Unqualified held_result.value: the wrapper's pending ALU fallback and
    // captured pass-through value for restore after the CDB register.
    // See the CDB arbiter README, "Live ALU values".
    output logic [riscv_pkg::ValW-1:0] o_held_value,

    // At least one result is held (occupancy >= 1)
    output logic o_result_pending,
    // Buffer is full (occupancy == DEPTH; back-pressure for the producer)
    output logic o_result_full,

    // Pipeline flush (full)
    input logic i_flush,

    // Pipeline flush (partial): discards held and passed-through results younger than tag
    input logic                                        i_flush_en,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_flush_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_rob_head_tag
);

`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (!i_rst_n) reset_seen_q <= 1'b1;
`endif

  // ---------------------------------------------------------------------------
  // Age comparison for partial flush
  // ---------------------------------------------------------------------------
  localparam int unsigned TagW = riscv_pkg::ReorderBufferTagWidth;

  function automatic logic is_younger(input logic [TagW-1:0] entry_tag,
                                      input logic [TagW-1:0] flush_tag,
                                      input logic [TagW-1:0] head);
    // Tags below head follow tags at or above it. Within either range,
    // numeric order holds; crossing head reverses that order.
    is_younger = (entry_tag > flush_tag) ^ ((entry_tag < head) ^ (flush_tag < head));
  endfunction

  // ---------------------------------------------------------------------------
  // Internal state
  // ---------------------------------------------------------------------------
  // held_result / result_pending hold the single entry (DEPTH=1) or front FIFO
  // entry (DEPTH=2). slot1_result / slot1_valid hold the back FIFO entry when
  // DEPTH=2 and are tied low when DEPTH=1.
  logic                    result_pending;
  riscv_pkg::fu_complete_t held_result;
  logic                    slot1_valid;
  riscv_pkg::fu_complete_t slot1_result;

  // ---------------------------------------------------------------------------
  // Partial flush detection (combinational)
  // ---------------------------------------------------------------------------
  logic                    partial_flush_held;
  logic                    partial_flush_slot1;
  logic                    partial_flush_input;

  assign partial_flush_held = i_flush_en & result_pending & is_younger(
      held_result.tag, i_flush_tag, i_rob_head_tag
  );
  // Filter incoming results even while pending: a squashed refill could
  // otherwise survive the flush and broadcast to a reused ROB tag.
  logic input_younger;
  generate
    if (INPUT_YOUNGER_PRECOMPUTED) begin : gen_input_younger_precomputed
      assign input_younger = i_fu_result_younger;
`ifndef SYNTHESIS
      // The precomputed compare matters only for a valid input during a
      // partial flush. Simulation samples settled values at the clock edge.
`ifdef FORMAL
      wire younger_reset_seen_q = 1'b1;
      always_comb
`else
      logic younger_reset_seen_q = 1'b0;
      always_ff @(posedge i_clk) if (!i_rst_n) younger_reset_seen_q <= 1'b1;
      always @(posedge i_clk)
`endif
        if (younger_reset_seen_q && i_rst_n && i_fu_result.valid && i_flush_en)
          p_input_younger_matches_tag :
          assert (i_fu_result_younger == is_younger(i_fu_result.tag, i_flush_tag, i_rob_head_tag));
`endif
    end else begin : gen_input_younger_compare
      assign input_younger = is_younger(i_fu_result.tag, i_flush_tag, i_rob_head_tag);
      logic unused_input_younger;
      assign unused_input_younger = i_fu_result_younger;
    end
  endgenerate
  assign partial_flush_input = i_flush_en & i_fu_result.valid & input_younger;

  // ---------------------------------------------------------------------------
  // Output logic (combinational)
  // ---------------------------------------------------------------------------
  // Partial flush kills only valid; consumers must ignore invalid payloads.
  // Full-flush output suppression is the CDB arbiter's responsibility.
  always_comb begin
    if (result_pending) begin
      o_fu_complete       = held_result;
      o_fu_complete.valid = !partial_flush_held;
    end else if (!REGISTER_OUTPUT) begin
      o_fu_complete       = i_fu_result;
      o_fu_complete.valid = i_fu_result.valid && !partial_flush_input;
    end else begin
      o_fu_complete = '0;
    end
  end

  assign o_result_pending = result_pending;
  assign o_result_full    = (DEPTH == 2) ? slot1_valid : result_pending;
  assign o_held_value     = held_result.value;

  // ---------------------------------------------------------------------------
  // Register logic
  // ---------------------------------------------------------------------------
  generate
    if (DEPTH == 2) begin : gen_depth2
`ifdef FROST_SIM_ASSERTIONS
      initial begin
        if (REGISTER_OUTPUT || ALWAYS_GRANTED || !ALLOW_GRANT_REFILL ||
            !ALLOW_GRANT_REFILL_PAYLOAD_WRITE)
          $fatal(1, "fu_cdb_adapter: DEPTH=2 requires default combinational refill mode");
      end
`endif

      assign partial_flush_slot1 = i_flush_en & slot1_valid & is_younger(
          slot1_result.tag, i_flush_tag, i_rob_head_tag
      );

      logic slot0_survives;
      logic slot0_stays;
      logic slot0_leave;
      logic slot1_survives;
      logic input_survives;
      logic back_survives;

      assign slot0_survives = result_pending && !partial_flush_held;
      assign slot0_stays    = slot0_survives && !i_grant;
      assign slot0_leave    = i_grant || partial_flush_held;
      assign slot1_survives = slot1_valid && !partial_flush_slot1;
      assign input_survives = i_fu_result.valid && !partial_flush_input;
      assign back_survives  = slot1_valid ? slot1_survives : input_survives;

      always_ff @(posedge i_clk) begin
        if (!i_rst_n) begin
          result_pending <= 1'b0;
          slot1_valid    <= 1'b0;
        end else if (i_flush) begin
          result_pending <= 1'b0;
          slot1_valid    <= 1'b0;
        end else begin
          result_pending <= result_pending ? (slot0_stays || back_survives) :
                                             (input_survives && !i_grant);
          slot1_valid    <= slot0_stays && back_survives;
        end
      end

      // At occupancy 0, every valid input writes held_result (including granted
      // or flushed pass-throughs) so o_held_value restores the live value after
      // the CDB register. At occupancy 1, a front departure pulls the input
      // into held_result; otherwise the input lands in slot1_result. At
      // occupancy 2, a front departure promotes slot1_result into held_result.
      always_ff @(posedge i_clk) begin
        if (slot1_valid ? slot0_leave :
            (i_fu_result.valid && (!result_pending || slot0_leave))) begin
          held_result <= slot1_valid ? slot1_result : i_fu_result;
        end
      end

      always_ff @(posedge i_clk) begin
        if (!slot1_valid && i_fu_result.valid) begin
          slot1_result <= i_fu_result;
        end
      end
    end else begin : gen_depth1
`ifdef FROST_SIM_ASSERTIONS
      initial begin
        if (DEPTH != 1) $fatal(1, "fu_cdb_adapter: unsupported DEPTH=%0d", DEPTH);
      end
`endif

      assign slot1_valid         = 1'b0;
      assign slot1_result        = '0;
      assign partial_flush_slot1 = 1'b0;

      // ALWAYS_GRANTED removes pending state and its payload mux.
      if (ALWAYS_GRANTED) begin : gen_always_granted
        assign result_pending = 1'b0;
`ifndef SYNTHESIS
        initial begin
`ifdef FROST_SIM_ASSERTIONS
          if (!(!REGISTER_OUTPUT && !ALLOW_GRANT_REFILL))
            $fatal(1, "fu_cdb_adapter: invalid static configuration");
`else
          assert (!REGISTER_OUTPUT && !ALLOW_GRANT_REFILL);
`endif
        end
        always_ff @(posedge i_clk) begin
          if (reset_seen_q && i_rst_n && o_fu_complete.valid && !i_flush) begin
            p_valid_result_is_granted : assert (i_grant);
          end
        end
`endif
      end else begin : gen_pending_state
        always_ff @(posedge i_clk) begin
          if (!i_rst_n) begin
            result_pending <= 1'b0;
          end else if (i_flush || partial_flush_held) begin
            result_pending <= 1'b0;
          end else if (result_pending && i_grant) begin
            // Refills must obey the same partial-flush filter as idle captures.
            result_pending <= ALLOW_GRANT_REFILL && i_fu_result.valid && !partial_flush_input;
          end else if (!result_pending && i_fu_result.valid && !partial_flush_input) begin
            result_pending <= REGISTER_OUTPUT || !i_grant;
          end
        end
      end

      // held_result needs no reset: result_pending gates its use in o_fu_complete.
      // Capturing idle inputs during grant/flush is safe; a later pending capture
      // overwrites stale data. The wrapper's o_held_value uses require every idle
      // input to be captured, including inputs granted in the same cycle.
      if (ALLOW_GRANT_REFILL_PAYLOAD_WRITE) begin : gen_grant_refill_payload_write
        // Capture an idle input or a granted refill.
        always_ff @(posedge i_clk) begin
          if ((ALLOW_GRANT_REFILL && result_pending && i_grant && i_fu_result.valid) ||
              (!result_pending && i_fu_result.valid)) begin
            held_result <= i_fu_result;
          end
        end
      end else begin : gen_unqualified_payload_write
        // Requires i_fu_result.valid -> !result_pending, so this is equivalent
        // to the idle-capture arm above.
        always_ff @(posedge i_clk) begin
          if (i_fu_result.valid) begin
            held_result <= i_fu_result;
          end
        end
      end
    end
  endgenerate

  // ===========================================================================
  // Formal Verification
  // ===========================================================================
`ifdef FORMAL

  // Reset is asserted on the first cycle and is free afterwards, so it can
  // also arrive while a result is held or passing through.
  initial assume (!i_rst_n);

  reg f_past_valid;
  initial f_past_valid = 1'b0;
  always @(posedge i_clk) f_past_valid <= 1'b1;

  generate
    if (DEPTH == 2) begin : gen_formal_depth2
      // Independent unsigned extended-subtraction age oracle
      function automatic logic f_ref_younger(input logic [TagW-1:0] entry_tag,
                                             input logic [TagW-1:0] flush_tag,
                                             input logic [TagW-1:0] head);
        logic [TagW:0] entry_age;
        logic [TagW:0] flush_age;
        begin
          entry_age     = {1'b0, entry_tag} - {1'b0, head};
          flush_age     = {1'b0, flush_tag} - {1'b0, head};
          f_ref_younger = (entry_age > flush_age);
        end
      endfunction

      // Precomputed input age must match the tag compare whenever used.
      always_comb begin
        if (INPUT_YOUNGER_PRECOMPUTED && i_fu_result.valid && i_flush_en) begin
          a_input_younger_matches_tag :
          assume (i_fu_result_younger ==
                  f_ref_younger(i_fu_result.tag, i_flush_tag, i_rob_head_tag));
        end
      end

      // Prove the production age helper matches unsigned extended subtraction.
      always_comb begin
        p_age_fn_slot0 :
        assert (is_younger(held_result.tag, i_flush_tag, i_rob_head_tag) ==
                f_ref_younger(held_result.tag, i_flush_tag, i_rob_head_tag));
        p_age_fn_slot1 :
        assert (is_younger(slot1_result.tag, i_flush_tag, i_rob_head_tag) ==
                f_ref_younger(slot1_result.tag, i_flush_tag, i_rob_head_tag));
        p_age_fn_input :
        assert (is_younger(i_fu_result.tag, i_flush_tag, i_rob_head_tag) ==
                f_ref_younger(i_fu_result.tag, i_flush_tag, i_rob_head_tag));
      end

      // Independent two-entry FIFO reference model
      logic                    [1:0] f_q_count;
      riscv_pkg::fu_complete_t       f_q0;
      riscv_pkg::fu_complete_t       f_q1;

      logic                          f_kill_q0;
      logic                          f_kill_q1;
      logic                          f_kill_in;
      assign f_kill_q0 = i_flush_en && (f_q_count >= 2'd1) &&
          f_ref_younger(f_q0.tag, i_flush_tag, i_rob_head_tag);
      assign f_kill_q1 = i_flush_en && (f_q_count == 2'd2) &&
          f_ref_younger(f_q1.tag, i_flush_tag, i_rob_head_tag);
      assign f_kill_in = i_flush_en && i_fu_result.valid &&
          f_ref_younger(i_fu_result.tag, i_flush_tag, i_rob_head_tag);

      logic                    [1:0] f_next_count;
      riscv_pkg::fu_complete_t       f_next_q0;
      riscv_pkg::fu_complete_t       f_next_q1;
      always_comb begin
        f_next_count = 2'd0;
        f_next_q0    = '0;
        f_next_q1    = '0;
        if (!i_flush) begin
          if ((f_q_count >= 2'd1) && !f_kill_q0 && !i_grant) begin
            f_next_q0    = f_q0;
            f_next_count = 2'd1;
          end
          if ((f_q_count == 2'd2) && !f_kill_q1) begin
            if (f_next_count == 2'd0) begin
              f_next_q0    = f_q1;
              f_next_count = 2'd1;
            end else begin
              f_next_q1    = f_q1;
              f_next_count = 2'd2;
            end
          end
          if ((f_q_count < 2'd2) && i_fu_result.valid && !f_kill_in) begin
            if ((f_q_count == 2'd0) && i_grant) begin
              // Pass-through granted on arrival: does not remain buffered.
            end else if (f_next_count == 2'd0) begin
              f_next_q0    = i_fu_result;
              f_next_count = 2'd1;
            end else begin
              f_next_q1    = i_fu_result;
              f_next_count = 2'd2;
            end
          end
        end
      end

      always_ff @(posedge i_clk) begin
        if (!i_rst_n) begin
          f_q_count <= 2'd0;
          f_q0      <= '0;
          f_q1      <= '0;
        end else begin
          f_q_count <= f_next_count;
          f_q0      <= f_next_q0;
          f_q1      <= f_next_q1;
        end
      end

      logic                    f_ref_out_valid;
      riscv_pkg::fu_complete_t f_ref_out_pkt;
      assign f_ref_out_valid =
          (f_q_count >= 2'd1) ? !f_kill_q0 : (i_fu_result.valid && !f_kill_in);
      assign f_ref_out_pkt = (f_q_count >= 2'd1) ? f_q0 : i_fu_result;

      always_comb begin
        if (f_past_valid) begin
          p_count_range : assert (f_q_count <= 2'd2);
          p_compacted_valid : assert (!slot1_valid || result_pending);
          p_pending_matches_ref : assert (o_result_pending == (f_q_count >= 2'd1));
          p_full_matches_ref : assert (o_result_full == (f_q_count == 2'd2));
          p_slot0_matches_ref : assert (!result_pending || (held_result == f_q0));
          p_slot1_matches_ref : assert (!slot1_valid || (slot1_result == f_q1));
          p_out_valid_matches_ref : assert (o_fu_complete.valid == f_ref_out_valid);
          if (f_ref_out_valid) begin
            p_out_payload_matches_ref :
            assert (o_fu_complete.tag == f_ref_out_pkt.tag &&
                    o_fu_complete.value == f_ref_out_pkt.value &&
                    o_fu_complete.exception == f_ref_out_pkt.exception &&
                    o_fu_complete.exc_cause == f_ref_out_pkt.exc_cause &&
                    o_fu_complete.fp_flags == f_ref_out_pkt.fp_flags);
          end
          if (result_pending && !partial_flush_held) begin
            p_held_value_matches_output : assert (o_held_value == o_fu_complete.value);
          end
        end
      end

      always @(posedge i_clk) begin
        if (f_past_valid && i_rst_n && $past(i_rst_n && !result_pending && i_fu_result.valid)) begin
          p_live_value_captured : assert (o_held_value == $past(i_fu_result.value));
        end
      end

      always @(posedge i_clk) begin
        if (f_past_valid && !$past(i_rst_n)) begin
          p_reset_idle : assert (!result_pending && !slot1_valid);
        end
        if (f_past_valid && i_rst_n && $past(i_rst_n && i_flush)) begin
          p_flush_clears : assert (!result_pending && !slot1_valid);
        end
      end

      always @(posedge i_clk) begin
        if (f_past_valid && i_rst_n && $past(
                i_rst_n && result_pending && i_grant && !i_fu_result.valid &&
                !i_flush && !i_flush_en
            )) begin
          p_grant_drains_strictly : assert (f_q_count < $past(f_q_count));
        end
      end

      // Watch-tag non-reappearance after partial or full flush
      (* anyconst *) logic [TagW-1:0] f_watch_tag;

      logic f_watch_accept;
      assign f_watch_accept =
          !slot1_valid && i_fu_result.valid && (i_fu_result.tag == f_watch_tag);

      logic f_watch_present_or_accept;
      assign f_watch_present_or_accept =
          (result_pending && held_result.tag == f_watch_tag) ||
          (slot1_valid && slot1_result.tag == f_watch_tag) ||
          f_watch_accept;

      logic f_watch_squashed_now;
      assign f_watch_squashed_now = f_watch_present_or_accept &&
          (i_flush || (i_flush_en && f_ref_younger(f_watch_tag, i_flush_tag, i_rob_head_tag)));

      logic f_watch_dead_q;
      initial f_watch_dead_q = 1'b0;
      always @(posedge i_clk) begin
        if (!i_rst_n) f_watch_dead_q <= 1'b0;
        else if (f_watch_squashed_now) f_watch_dead_q <= 1'b1;
        else if (f_watch_accept) f_watch_dead_q <= 1'b0;
      end

      always_comb begin
        if (f_past_valid) begin
          p_watch_slot0_clean :
          assert (!(f_watch_dead_q && result_pending && held_result.tag == f_watch_tag));
          p_watch_slot1_clean :
          assert (!(f_watch_dead_q && slot1_valid && slot1_result.tag == f_watch_tag));
          if (i_rst_n && f_watch_dead_q && !(!result_pending && f_watch_accept) &&
              o_fu_complete.valid) begin
            p_no_stale_output : assert (o_fu_complete.tag != f_watch_tag);
          end
        end
      end

      // A killed tag can return with a different payload. Follow its
      // replacement through the back entry even if the front is blocked.
      logic f_back_killed_q;
      wire f_reuse_back = f_watch_dead_q && f_watch_accept && result_pending &&
          !partial_flush_held && !i_grant && !partial_flush_input && !i_flush;
      always_ff @(posedge i_clk) begin
        if (!i_rst_n || i_flush || f_watch_accept) f_back_killed_q <= 1'b0;
        else if (partial_flush_slot1 && slot1_result.tag == f_watch_tag)
          f_back_killed_q <= 1'b1;
      end

      always @(posedge i_clk) begin
        if (f_past_valid && $past(i_rst_n && f_reuse_back)) begin
          p_reused_back_payload : assert (slot1_valid && slot1_result == $past(i_fu_result));
        end
        if (f_past_valid && i_rst_n) begin
          cover_killed_back_reused : cover (f_back_killed_q && f_reuse_back);
        end
      end

      always @(posedge i_clk) begin
        if (i_rst_n) begin
          cover_passthrough_granted : cover (!result_pending && i_fu_result.valid && i_grant);
          cover_fill_to_two :
          cover (f_past_valid && $past(result_pending && !slot1_valid) && slot1_valid);
          cover_stream_at_one :
          cover (result_pending && !slot1_valid && !partial_flush_held && i_grant &&
                 i_fu_result.valid && !partial_flush_input && !i_flush);
          cover_drain_two_to_one :
          cover (f_past_valid && $past(slot1_valid && !partial_flush_held && i_grant && !i_flush) &&
                 result_pending && !slot1_valid);
          cover_pflush_kill_slot0_keep_slot1 :
          cover (slot1_valid && partial_flush_held && !partial_flush_slot1 && !i_flush);
          cover_pflush_keep_slot0_kill_slot1 :
          cover (slot1_valid && !partial_flush_held && partial_flush_slot1 && !i_flush);
          cover_pflush_kill_both :
          cover (slot1_valid && partial_flush_held && partial_flush_slot1 && !i_flush);
          cover_pflush_keep_both_ooo_tags :
          cover (slot1_valid && !partial_flush_held && !partial_flush_slot1 && i_flush_en &&
                 !i_flush && is_younger(held_result.tag, slot1_result.tag, i_rob_head_tag));
          cover_pflush_occ1_kill_slot0_keep_input :
          cover (result_pending && !slot1_valid && partial_flush_held && i_fu_result.valid &&
                 !partial_flush_input && !i_flush);
          cover_pflush_occ1_keep_slot0_kill_input :
          cover (result_pending && !slot1_valid && !partial_flush_held && partial_flush_input &&
                 !i_flush);
          cover_full_flush_at_two : cover (slot1_valid && i_flush);
          cover_watch_squashed_slot1 :
          cover (f_watch_squashed_now && slot1_valid && slot1_result.tag == f_watch_tag);
          cover_output_while_watch_dead :
          cover (f_watch_dead_q && !f_watch_accept && o_fu_complete.valid);
        end
        if (f_past_valid && !i_rst_n) begin
          cover_reset_while_full : cover (slot1_valid);
        end
      end
    end else begin : gen_formal_depth1

  // -------------------------------------------------------------------------
  // Structural constraints (assumes)
  // -------------------------------------------------------------------------

  // A grant requires a held result or a valid input.
  always_comb begin
    a_no_grant_while_idle : assume (!i_grant || result_pending || i_fu_result.valid);

    if (!ALLOW_GRANT_REFILL_PAYLOAD_WRITE) begin
      // The caller must establish this invariant. In tomasulo_wrapper, the
      // single-entry primary ALU adapter blocks its RS issue-ready input while
      // pending.
      a_no_input_while_pending : assume (!(result_pending && i_fu_result.valid));
    end
  end

  // A precomputed age compare equals the tag compare whenever it is used.
  // The producer forms it; simulation checks p_input_younger_matches_tag in
  // the core, and coherent_local_atomic checks the memory adapter's.
  always_comb begin
    if (INPUT_YOUNGER_PRECOMPUTED && i_fu_result.valid && i_flush_en) begin
      a_input_younger_matches_tag :
      assume (i_fu_result_younger == is_younger(i_fu_result.tag, i_flush_tag, i_rob_head_tag));
    end
  end

  // The arbiter grants every valid output of an always-granted adapter
  // unless a full flush discards it, which mul_adapter_grant proves.
  always_comb begin
    if (ALWAYS_GRANTED && o_fu_complete.valid && !i_flush) begin
      a_always_granted : assume (i_grant);
    end
  end

  // -------------------------------------------------------------------------
  // Safety assertions
  // -------------------------------------------------------------------------

  // When idle and no input: output is invalid
  always_comb begin
    if (!result_pending && !i_fu_result.valid) begin
      p_idle_no_input_no_valid : assert (!o_fu_complete.valid);
    end
  end

  // When pending and not partially flushed: output is always valid
  always_comb begin
    if (i_rst_n && result_pending && !partial_flush_held) begin
      p_pending_valid : assert (o_fu_complete.valid);
    end
  end

  // When idle with valid input and not partially flushed: pass-through mode
  // presents output immediately; registered-output mode captures first.
  always_comb begin
    if (!REGISTER_OUTPUT && !result_pending && i_fu_result.valid && !partial_flush_input) begin
      p_passthrough_valid : assert (o_fu_complete.valid);
      p_passthrough_exc :
      assert (o_fu_complete.exception == i_fu_result.exception &&
              o_fu_complete.exc_cause == i_fu_result.exc_cause &&
              o_fu_complete.fp_flags == i_fu_result.fp_flags);
    end
    if (REGISTER_OUTPUT && !result_pending) begin
      p_registered_idle_output_invalid : assert (!o_fu_complete.valid);
    end
  end

  // A completion is never offered for a result that a partial flush kills in
  // this cycle, whether held or passing through.
  always_comb begin
    if (result_pending && partial_flush_held) begin
      p_partial_flush_held_suppresses_valid : assert (!o_fu_complete.valid);
    end
    if (!REGISTER_OUTPUT && !result_pending && partial_flush_input) begin
      p_partial_flush_input_suppresses_valid : assert (!o_fu_complete.valid);
    end
  end

  // Without grant refill, a grant always empties the adapter: a result
  // arriving with the grant is not captured.
  always @(posedge i_clk) begin
    if (f_past_valid && !ALLOW_GRANT_REFILL && $past(result_pending && i_grant)) begin
      p_no_grant_refill : assert (!result_pending);
    end
  end

  // o_result_pending mirrors internal state
  always_comb begin
    p_pending_equals_output : assert (o_result_pending == result_pending);
  end

  // Tag stable while pending (no grant, no flush, no partial flush)
  always @(posedge i_clk) begin
    if (f_past_valid && i_rst_n && $past(
            i_rst_n
        ) && $past(
            result_pending
        ) && result_pending && !partial_flush_held && !$past(
            i_grant
        ) && !$past(
            i_flush
        ) && !$past(
            partial_flush_held
        )) begin
      p_tag_stable : assert (o_fu_complete.tag == $past(o_fu_complete.tag));
    end
  end

  // Value stable while pending (no grant, no flush, no partial flush)
  always @(posedge i_clk) begin
    if (f_past_valid && i_rst_n && $past(
            i_rst_n
        ) && $past(
            result_pending
        ) && result_pending && !partial_flush_held && !$past(
            i_grant
        ) && !$past(
            i_flush
        ) && !$past(
            partial_flush_held
        )) begin
      p_value_stable : assert (o_fu_complete.value == $past(o_fu_complete.value));
    end
  end

  // Exception fields stable while pending (no grant, no flush, no partial flush)
  always @(posedge i_clk) begin
    if (f_past_valid && i_rst_n && $past(
            i_rst_n
        ) && $past(
            result_pending
        ) && result_pending && !partial_flush_held && !$past(
            i_grant
        ) && !$past(
            i_flush
        ) && !$past(
            partial_flush_held
        )) begin
      p_exc_stable :
      assert (o_fu_complete.exception == $past(
          o_fu_complete.exception
      ) && o_fu_complete.exc_cause == $past(
          o_fu_complete.exc_cause
      ) && o_fu_complete.fp_flags == $past(
          o_fu_complete.fp_flags
      ));
    end
  end

  // Pass-through: tag matches input (when not partially flushed)
  always_comb begin
    if (!REGISTER_OUTPUT && !result_pending && i_fu_result.valid && !partial_flush_input) begin
      p_passthrough_tag : assert (o_fu_complete.tag == i_fu_result.tag);
    end
  end

  // Pass-through: value matches input (when not partially flushed)
  always_comb begin
    if (!REGISTER_OUTPUT && !result_pending && i_fu_result.valid && !partial_flush_input) begin
      p_passthrough_value : assert (o_fu_complete.value == i_fu_result.value);
    end
  end

  // Latch correctness: after captured idle input, next-cycle output matches.
  always @(posedge i_clk) begin
    if (f_past_valid && i_rst_n && $past(
            i_rst_n
        ) && !$past(
            result_pending
        ) && $past(
            i_fu_result.valid
        ) && (REGISTER_OUTPUT || !$past(
            i_grant
        )) && !$past(
            i_flush
        ) && !$past(
            partial_flush_input
        ) && !partial_flush_held) begin
      p_latch_correct : assert (o_fu_complete == $past(i_fu_result));
    end
  end

  // In this mode, every valid input is captured and must arrive while idle.
  always @(posedge i_clk) begin
    if (f_past_valid && i_rst_n && !ALLOW_GRANT_REFILL_PAYLOAD_WRITE && $past(
            i_rst_n
        ) && $past(
            i_fu_result.valid
        )) begin
      p_simplified_payload_capture : assert (held_result == $past(i_fu_result));
    end
  end

  // Grant clears pending (when no new input, no flush)
  always @(posedge i_clk) begin
    if (f_past_valid && i_rst_n && $past(
            result_pending
        ) && $past(
            i_grant
        ) && !$past(
            i_fu_result.valid
        ) && !$past(
            i_flush
        ) && !$past(
            partial_flush_held
        )) begin
      p_grant_clears : assert (!result_pending);
    end
  end

  // Flush clears pending
  always @(posedge i_clk) begin
    if (f_past_valid && i_rst_n && $past(i_flush)) begin
      p_flush_clears : assert (!result_pending);
    end
  end

  // Partial flush of held result clears pending
  always @(posedge i_clk) begin
    if (f_past_valid && i_rst_n && $past(partial_flush_held) && !$past(i_flush)) begin
      p_partial_flush_clears : assert (!result_pending);
    end
  end

  // A reset edge leaves the adapter idle, whatever it held.
  always @(posedge i_clk) begin
    if (f_past_valid && !$past(i_rst_n)) begin
      p_reset_idle : assert (!result_pending);
    end
  end

  // -------------------------------------------------------------------------
  // Cover properties
  // -------------------------------------------------------------------------
  always @(posedge i_clk) begin
    if (i_rst_n) begin
      cover_idle : cover (!result_pending && !i_fu_result.valid);

      cover_passthrough_granted : cover (!result_pending && i_fu_result.valid && i_grant);

      cover_passthrough_not_granted : cover (!result_pending && i_fu_result.valid && !i_grant);

      cover_grant_clears : cover (result_pending && i_grant && !i_fu_result.valid);

      cover_back_to_back : cover (result_pending && i_grant && i_fu_result.valid);

      cover_flush_pending : cover (result_pending && i_flush);

      cover_coincident_full_and_partial_flush : cover (result_pending && i_flush && i_flush_en);

      cover_partial_flush_pending : cover (partial_flush_held);

      cover_partial_flush_passthrough : cover (partial_flush_input);
    end
    if (f_past_valid && !i_rst_n) begin
      cover_reset_while_pending : cover (result_pending);
    end
    if (i_rst_n) begin
      cover_partial_flush_held_offered : cover (result_pending && partial_flush_held);
    end
  end

  if (REGISTER_OUTPUT) begin : gen_registered_output_cover
      // A captured result reaches the registered output.
      always @(posedge i_clk) begin
        if (i_rst_n) cover_registered_output_valid : cover (o_fu_complete.valid);
      end
    end
    if (!ALLOW_GRANT_REFILL_PAYLOAD_WRITE) begin : gen_simplified_payload_cover
      always @(posedge i_clk) begin
        if (f_past_valid && i_rst_n && $past(i_rst_n) && $past(i_fu_result.valid)) begin
          cover_simplified_payload_capture : cover (result_pending);
        end
      end
    end

  // -------------------------------------------------------------------------
  // A tag squashed in held state or an incoming refill must not reappear on a
  // valid output until a new input presents it under ROB tag reuse. See the
  // tomasulo README, "CDB priority and tag reuse".
  // -------------------------------------------------------------------------
  (* anyconst *) logic [TagW-1:0] f_watch_tag;

  logic f_watch_squashed_now;
  assign f_watch_squashed_now = (i_flush_en && is_younger(
      f_watch_tag, i_flush_tag, i_rob_head_tag
  ) && ((result_pending && held_result.tag == f_watch_tag) ||
        (i_fu_result.valid && i_fu_result.tag == f_watch_tag))) ||
      (i_flush && ((result_pending && held_result.tag == f_watch_tag) ||
                   (i_fu_result.valid && i_fu_result.tag == f_watch_tag)));

  logic f_watch_refire;
  assign f_watch_refire = i_fu_result.valid && (i_fu_result.tag == f_watch_tag);

  logic f_watch_dead_q;
  initial f_watch_dead_q = 1'b0;
  always @(posedge i_clk) begin
    if (!i_rst_n) f_watch_dead_q <= 1'b0;
    else if (f_watch_squashed_now) f_watch_dead_q <= 1'b1;
    else if (f_watch_refire) f_watch_dead_q <= 1'b0;
  end

  always_comb begin
    if (i_rst_n && f_watch_dead_q && !f_watch_refire && o_fu_complete.valid) begin
      p_no_stale_output : assert (o_fu_complete.tag != f_watch_tag);
    end
  end

  always @(posedge i_clk) begin
    if (i_rst_n) begin
      cover_watch_squashed_held : cover (f_watch_squashed_now && result_pending);
      cover_watch_squashed_refill :
      cover (f_watch_squashed_now && result_pending && i_grant && i_fu_result.valid);
      cover_output_while_watch_dead :
      cover (f_watch_dead_q && !f_watch_refire && o_fu_complete.valid);
    end
  end

  // Cover the adapter staying pending for two or more cycles (contention),
  // counting grant-refill cycles.
  reg [1:0] f_pending_count;
  initial f_pending_count = 2'd0;
  always @(posedge i_clk) begin
    if (!i_rst_n || !result_pending) f_pending_count <= 2'd0;
    else if (f_pending_count < 2'd3) f_pending_count <= f_pending_count + 2'd1;
  end

  always @(posedge i_clk) begin
    if (i_rst_n) begin
      cover_multi_cycle_pending : cover (f_pending_count >= 2'd2 && result_pending);
    end
  end

  if (ALWAYS_GRANTED) begin : gen_always_granted_formal
      // Even without pending state, every valid input updates o_held_value.
      always @(posedge i_clk) begin
        if (f_past_valid && i_rst_n && $past(i_rst_n && i_fu_result.valid)) begin
          p_always_granted_held_value : assert (o_held_value == $past(i_fu_result.value));
        end
      end

      always @(posedge i_clk) begin
        if (i_rst_n) begin
          cover_always_granted_passthrough_non_younger :
          cover (i_fu_result.valid && i_flush_en && !i_fu_result_younger && !i_flush &&
                 o_fu_complete.valid && i_grant);
          cover_always_granted_full_flush :
          cover (i_fu_result.valid && i_flush && o_fu_complete.valid);
          cover_always_granted_coincident_flush :
          cover (i_fu_result.valid && i_flush && i_flush_en && o_fu_complete.valid);
          cover_always_granted_held_value :
          cover (f_past_valid && $past(i_rst_n && i_fu_result.valid) &&
                 (o_held_value == $past(i_fu_result.value)) && (o_held_value != '0));
        end
      end
    end
    end
  endgenerate

`endif  // FORMAL

endmodule
