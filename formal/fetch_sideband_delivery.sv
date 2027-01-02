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

// The direct-bank cut uses fetch_sideband_store at the two hart depths.
// Bank 0 reads the next index when word 0 is odd. The strict port
// instead uses the actual two slot arrays and its own fill record.
module fetch_store_checks #(
    parameter bit Direct = 1,
    parameter int Words  = 8
) (
    input logic i_clk,
    input logic i_rst,
    input logic [1:0] owners,
    input logic reload
);
  localparam int Width  = riscv_pkg::ImemSidebandWidth;
  localparam int Offset = $clog2(Words) + 2;
  logic started = 0;
  // Capture a pair from an independently indexed bank. The store lemma
  // certifies all words of any valid direct row. Neither payload is fixed
  // here, so mismatched selects are observable even with unrelated fills.
  logic [1:0] clean_q;
  logic [63:0] reference;
  logic [2*Width-1:0] sideband;
  for (genvar i = 0; i < 2; i++) begin : gen_word
    wire [riscv_pkg::PhysAddrBits-1:0] pa = i == 0 ? fetch_provider.fetch_pa0 :
        fetch_provider.fetch_pa1;
    wire [$clog2(Words)-1:0] w = pa[$clog2(Words)+1:2];
    wire parity = pa[$clog2(Words)+2];
    if (Direct) begin : gen_direct
      always_ff @(posedge i_clk) begin
        clean_q[i] <= w == 0 && fetch_provider.word0_pos[0] ?
            fetch_provider.vs_valid_q[fetch_provider.direct_idx1] :
            fetch_provider.vs_valid_q[fetch_provider.direct_idx0];
        reference[i*32+:32] <= fetch_provider.direct_bank_data[w*32+:32];
        sideband[i*Width+:Width] <= fetch_provider.direct_bank_sb[w*Width+:Width];
      end
    end else begin : gen_slot
      always_ff @(posedge i_clk) begin
        clean_q[i] <= fetch_provider.slot_valid_q[parity] && !fetch_provider.slot_error_q[parity];
        reference[i*32+:32] <= fetch_provider.slot_data_q[parity][w*32+:32];
        sideband[i*Width+:Width] <= fetch_provider.slot_sb_q[parity][w*Width+:Width];
      end
    end
  end
  if (!Direct) begin : gen_install
    wire [Words*Width-1:0] expected;
    for (genvar w = 0; w < Words; w++) begin : gen_dec
      assign expected[w*Width+:Width] = riscv_pkg::imem_make_sideband(
          fetch_provider.i_line_resp_rdata[w*32+:32]
      );
    end
    for (genvar p = 0; p < 2; p++) begin : gen_parity
      logic installed;
      logic [Words*32-1:0] data;
      logic [Words*Width-1:0] sb;
      always_ff @(posedge i_clk) begin
        if (i_rst || fetch_provider.invalidate) installed <= 0;
        else if (fetch_provider.grp_install[p][Words] && fetch_provider.fill_busy_q[p]) begin
          installed <= !fetch_provider.i_line_resp_error;
          data <= fetch_provider.i_line_resp_rdata;
          sb <= expected;
        end
        if (started && fetch_provider.slot_valid_q[p] && !fetch_provider.slot_error_q[p])
          p_slot_word :
          assert (installed && fetch_provider.slot_data_q[p] == data &&
                    fetch_provider.slot_sb_q[p] == sb);
      end
    end
  end
  for (genvar p = 0; p < 2; p++) begin : gen_enables
    always @(posedge i_clk) begin
      if (started)
        p_fill_copies :
        assert (fetch_provider.grp_busy_q[p] == {Words+1{fetch_provider.fill_busy_q[p]}} &&
                fetch_provider.grp_discard_q[p] == {Words+1{fetch_provider.fill_discard_q[p]}});
    end
  end

  wire split = fetch_provider.ask_split_q;
  wire lead = fetch_provider.owns_line0;
  wire [riscv_pkg::PhysAddrBits-1:0] pa0 = fetch_provider.ask_pa0_q;
  wire [riscv_pkg::PhysAddrBits-1:0] pa1 = fetch_provider.ask_pa1_q;
  wire cached0 = riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(pa0));
  wire cached1 = riscv_pkg::pma_cached_ok(riscv_pkg::XLEN'(pa1));
  always @(posedge i_clk) begin
    started <= 1;
    if (started) begin
      p_held_offsets :
      assert (pa0[11:2] == fetch_provider.ask_q[11:2] &&
              pa1[11:2] == pa0[11:2] + 10'd1 &&
              fetch_provider.ask_word1_pos_q == pa1[Offset:2] &&
              ((&pa0[4:2]) ||
               pa1[riscv_pkg::PhysAddrBits-1:5] == pa0[riscv_pkg::PhysAddrBits-1:5]));
      // An owed window looks up its two lines as the registered fill candidates.
      p_held_lines :
      assert (fetch_provider.ask_straddle_q == &pa0[Offset-1:2] &&
              fetch_provider.cand_line_q[pa0[Offset]] == pa0[riscv_pkg::PhysAddrBits-1:Offset] &&
              fetch_provider.cand_line_q[pa1[Offset]] == pa1[riscv_pkg::PhysAddrBits-1:Offset]);
      // A captured request is split when its two words are in different memory
      // tiers. A faulted request is never split.
      if (fetch_provider.ask_pa_valid_q)
        p_held_tiers :
        assert (split == (cached0 != cached1 && !fetch_provider.ask_fault0_q &&
                          !fetch_provider.ask_fault1_q));
      // A split owner follows the live selection, so both providers hold its
      // split request and owners[0] leads it. fetch_owner_lead separately
      // proves under the core's translation-context and redirect rules that
      // every non-faulting IF accept takes word 0 from a provider that leads
      // its held request, closing the single-owner split-request case here.
      if (fetch_provider.ask_pa_valid_q && !reload && ^owners)
        p_held_split : assert (split && (lead == (owners[0] == fetch_provider.CACHED_PROVIDER)));
      if (fetch_provider.o_instr_valid) begin
        p_published :
        assert (fetch_provider.ask_pa_valid_q && (split || lead) &&
                fetch_provider.o_served_word == fetch_provider.ask_q[63:2]);
        p_certificate :
        assert (split ? (lead || fetch_provider.o_instr_word1_ready) :
                (fetch_provider.o_served_fault0 || (&pa0[4:2]) ||
                 fetch_provider.o_instr_word1_ready));
        if (lead && !fetch_provider.o_served_fault0)
          p_provider_first :
          assert (clean_q[0] && fetch_provider.o_instr[31:0] == reference[31:0] &&
                  fetch_provider.o_instr_sideband[0*Width+:Width] == sideband[0*Width+:Width]);
        if (fetch_provider.o_instr_word1_ready && !fetch_provider.o_served_fault1)
          p_provider_second :
          assert (clean_q[1] && fetch_provider.o_instr[63:32] == reference[63:32] &&
                  fetch_provider.o_instr_sideband[1*Width+:Width] == sideband[1*Width+:Width]);
      end
    end
  end
endmodule

bind fetch_provider fetch_store_checks #(
    .Direct(DIRECT_LOOKUP),
    .Words (LINE_BYTES / 4)
) store_checks (
    .i_clk,
    .i_rst,
    .owners(frost_hart.provider_q),
    .reload(frost_hart.split_retarget_q)
);

module fetch_sideband_delivery (
    input logic i_clk,
    input logic i_rst
);
  `include "fetch_window_contract.svh"
  logic started = 0;
  wire  accept = if_stage.f1_accept || if_stage.f1_collapsed_accept;
  wire  ready = if_stage.i_instr_word1_ready;
  wire  fault0 = if_stage.f1_fault0_eff;
  wire  fault1 = if_stage.i_instr_fault1;
  wire  short_win = if_stage.f1_short_win;
  wire  span_tail = if_stage.f1_is_span_tail;
  wire  split = ^frost_hart.provider_q;
  localparam int Width = riscv_pkg::ImemSidebandWidth;
  wire [1:0] sourced;
  for (genvar i = 0; i < 2; i++) begin : gen_owner
    wire owner = frost_hart.provider_q[i];
    wire [31:0] data = frost_hart.fetch_instr[owner][i*32+:32];
    wire [Width-1:0] sb = frost_hart.fetch_sideband[owner][i*Width+:Width];
    wire fault = i == 0 ? frost_hart.served_fault0[owner] : frost_hart.served_fault1[owner];
    assign sourced[i] = frost_hart.fetch_valid[owner] && !fault &&
        (i == 0 || frost_hart.fetch_word1_ready[owner]) &&
        if_stage.i_instr[i*32+:32] == data && if_stage.i_instr_sideband[i*Width+:Width] == sb;
  end

  // A stalled fetch can hold the two PCs indefinitely. Prove agreement
  // at the translation input from the first reset edge onward.
  always_comb begin
    if (started) p_translation_pc : assert (if_stage.u_immu.i_pc == if_stage.pc);
  end

  always @(posedge i_clk) begin
    started <= 1;
    if (!started) a_reset : assume (i_rst);
    if (started && !i_rst) begin
      p_select_copies :
      assert (frost_hart.provider_ctl_q == frost_hart.provider_q &&
              frost_hart.provider_btb_q == frost_hart.provider_q);
      // IMMU page offsets are independent of the lookup result. Fetch PC
      // supplies its registered page-end flag alongside the address.
      p_short_at_end :
      assert (!if_stage.f1_req_valid_q || !if_stage.f1_req_q.short_win ||
              (&if_stage.f1_req_q.pc[4:2]));
      p_page_end : assert (if_stage.pc_page_cross == (&if_stage.pc[11:2]));
      if (accept) begin
        p_width : assert (fault0 || short_win || span_tail || ready);
        p_coherent_window :
        assert (qualified_fetch_window(sourced, fault0, short_win, span_tail, ready, fault1));
        if (split) p_split_ready : assert (ready);

        c_short : cover (short_win && !fault0 && !ready);
        c_split : cover (split && ready && !fault0 && !fault1);
        c_fault_first : cover (fault0 && !ready);
        c_fault_second : cover (!short_win && !span_tail && !fault0 && ready && fault1);
        c_low : cover (!fault0 && !frost_hart.provider_q[0] && if_stage.f1_collapsed_accept);
        c_high : cover (!fault0 && frost_hart.provider_q[0] && if_stage.f1_accept);
      end
    end
  end
endmodule

bind if_stage fetch_sideband_delivery delivery (
    .i_clk,
    .i_rst(i_pipeline_ctrl.reset)
);
