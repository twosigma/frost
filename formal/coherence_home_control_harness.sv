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

`include "coherence_types.svh"

// Control interleavings span four cache capacities and three completion identities.
// The four-way configurations let prefetches allocate and meet the fill
// reserve, the last available way and the last write-back slot.
module coherence_home_control_harness #(
    parameter int unsigned LINE_BYTES = 32,
    parameter int unsigned WAYS = 1,
    parameter int unsigned FILLS = 2,
    parameter int unsigned PREFETCH_RESERVE = FILLS / 4,
    parameter bit ULTRA = 1'b0,
    parameter int unsigned PREFETCH_SLOTS = 0,
    parameter bit FAST_TAG_LAUNCH = 1'b0,
    // The home's fast D port (and its late write data). A demand the
    // environment presents with i_fast set goes to the fast port instead of
    // the D port, under the fast port's contract: a legal hart demand, never
    // DMAWrite, whose identity no live slot holds.
    parameter bit FAST_D = 1'b0,
    localparam int unsigned AddressBits = $clog2(8 * LINE_BYTES * WAYS)
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_stop,
    input logic i_d_valid,
    input logic i_fast,
    input logic [32+coherence_pkg::ChDBits-1:0] i_d,
    input logic i_p_ready,
    input logic i_r_valid,
    input logic [32+coherence_pkg::ChRBits-1:0] i_r,
    input logic i_w_valid,
    input logic [32+coherence_pkg::ChWBits-1:0] i_w,
    input logic i_wa_ready,
    input logic i_g_ready,
    input logic i_c_valid,
    input logic [32+coherence_pkg::ChCBits-1:0] i_c,
    input logic i_u_ready,
    input logic i_mem_ready,
    input logic i_mem_valid,
    input logic [4:0] i_mem_id,
    input logic i_mem_error
);
  `FROST_COHERENCE_TYPES(32)
  coh_d_t demand;
  wire fast_offer = FAST_D && i_fast;
  coh_r_t reply;
  coh_w_t put;
  coh_c_t completion;
  always_comb begin
    demand = i_d;
    demand.addr[31:AddressBits] = '0;
    demand.wdata = '0;
`ifdef COHERENCE_HOME_WAYS4_PROOF
    // Zicbom CMOs always drive non_alloc = 0 (coherence_cmo_agent.sv); only
    // DMA requests carry non_alloc.
    if (coherence_pkg::is_cmo(demand.opcode)) demand.non_alloc = 1'b0;
`endif
    reply = i_r;
    reply.addr[31:AddressBits] = '0;
    reply.data = '0;
    put = i_w;
    put.addr[31:AddressBits] = '0;
    put.data = '0;
    completion = i_c;
    completion.addr[31:AddressBits] = '0;
  end
`ifdef COHERENCE_HOME_CMO_WITNESS
  `define FROST_CMO_OBSERVE(signal) signal
  logic witness_d_ready, witness_p_valid, witness_r_ready;
  logic witness_g_valid, witness_c_ready, witness_u_valid, witness_mem_req;
  logic [4:0] witness_mem_req_id;
  coh_p_t witness_p;
  coh_g_t witness_g;

  typedef enum logic [1:0] {
    AbsentClean,
    ResidentClean,
    DirtyFlush,
    DirtyInval
  } witness_case_t;
  // Latch the scenario once at reset: read_slang leaves (* anyconst *) on an
  // undriven wire, which free_undefined.ys turns into a per-cycle free input.
  (* anyseq *) witness_case_t witness_case_in;
  witness_case_t witness_case;
  logic witness_reset_seen = 1'b0;
  logic [1:0] witness_demands;
  logic [1:0] witness_releases;
  logic witness_initial;
  coh_d_t witness_d;
  coh_r_t witness_r;
  coh_c_t witness_c;
  logic witness_r_valid, witness_c_valid, witness_mem_valid;
  logic [4:0] witness_mem_id;

  // A GetS installs clean data. GetMZero installs a modified copy.
  always_comb begin
    witness_initial = witness_case != AbsentClean && witness_demands == 0;
    witness_d = '0;
    witness_d.size = 3'd3;
    if (witness_initial) begin
      if (witness_case == ResidentClean) witness_d.opcode = coherence_pkg::GetS;
      else witness_d.opcode = coherence_pkg::GetMZero;
    end else begin
      case (witness_case)
        DirtyInval: witness_d.opcode = coherence_pkg::InvalBlock;
        DirtyFlush: witness_d.opcode = coherence_pkg::FlushBlock;
        default:    witness_d.opcode = coherence_pkg::CleanBlock;
      endcase
      witness_d.q.port_class = 2'd3;
      witness_d.q.id = 4'(coherence_pkg::CmoId);
    end
  end

  // Reply to the home's accepted probes, grants and memory commands.
  always_ff @(posedge i_clk) begin
    witness_reset_seen <= 1'b1;
    assume (i_rst == !witness_reset_seen);
    if (i_rst) begin
      witness_case <= witness_case_in;
      witness_demands <= 0;
      witness_releases <= 0;
      witness_r_valid <= 0;
      witness_c_valid <= 0;
      witness_mem_valid <= 0;
      witness_mem_id <= 0;
      witness_r <= '0;
      witness_c <= '0;
    end else begin
      assume (!i_stop && !i_w_valid && i_wa_ready && i_u_ready && i_mem_ready && !i_mem_error);
      assume (i_d_valid == (witness_demands == 0 ||
          (witness_case != AbsentClean && witness_demands == 1 &&
           (!FAST_TAG_LAUNCH || witness_releases != 0))));
      assume (i_d == witness_d);
      assume (i_p_ready == !witness_r_valid && i_r_valid == witness_r_valid);
      assume (i_r == witness_r);
      assume (i_g_ready == !witness_c_valid && i_c_valid == witness_c_valid);
      assume (i_c == witness_c);
      assume (i_mem_valid == witness_mem_valid && i_mem_id == witness_mem_id);
      if (i_d_valid && witness_d_ready) witness_demands <= witness_demands + 1'b1;
      if (witness_u_valid && i_u_ready) witness_releases <= witness_releases + 1'b1;
      if (witness_p_valid && i_p_ready) begin
        witness_r_valid <= 1'b1;
        witness_r <= '0;
        witness_r.tid <= witness_p.tid;
        witness_r.addr <= witness_p.addr;
        witness_r.clear <= 1'b1;
      end else if (i_r_valid && witness_r_ready) witness_r_valid <= 1'b0;
      if (witness_g_valid && i_g_ready) begin
        witness_c_valid <= 1'b1;
        witness_c <= '0;
        witness_c.q <= witness_g.q;
        witness_c.tid <= witness_g.tid;
        witness_c.addr <= witness_g.addr;
        witness_c.status <= coherence_pkg::Consumed;
        witness_c.write_done <= 1'b1;
      end else if (i_c_valid && witness_c_ready) witness_c_valid <= 1'b0;
      witness_mem_valid <= witness_mem_req && i_mem_ready;
      if (witness_mem_req && i_mem_ready) witness_mem_id <= witness_mem_req_id;
    end
  end
`else
  `define FROST_CMO_OBSERVE(signal)
`endif

  coherence_home #(
      .NUM_WB(2),
      .COMPLETIONS(3),
      .RESULTS(2),
      .PREFETCH_SLOTS(PREFETCH_SLOTS),
      .FILLS(FILLS),
      .PREFETCH_RESERVE(PREFETCH_RESERVE),
      .LINE_BYTES(LINE_BYTES),
      .CACHE_BYTES(2 * LINE_BYTES * WAYS),
      .WAYS(WAYS),
      .ULTRA(ULTRA),
      .FAST_TAG_LAUNCH(FAST_TAG_LAUNCH),
      .D_DATA_LATE(FAST_D),
      .FAST_D(FAST_D)
  ) home (
      .i_clk,
      .i_rst,
      .i_fatal_stop(i_stop),
      .i_d_valid(i_d_valid && !fast_offer),
      .o_d_ready(`FROST_CMO_OBSERVE(witness_d_ready)),
      .i_d(demand),
      .i_fast_valid(i_d_valid && fast_offer),
      .o_fast_ready(),
      .i_fast_d(demand),
      .o_p_valid(`FROST_CMO_OBSERVE(witness_p_valid)),
      .i_p_ready,
      .o_p(`FROST_CMO_OBSERVE(witness_p)),
      .i_r_valid,
      .o_r_ready(`FROST_CMO_OBSERVE(witness_r_ready)),
      .i_r(reply),
      .i_r_key({2{reply.tid, reply.addr[31:5]}}),
      .i_w_valid,
      .o_w_ready(),
      .i_w(put),
      .o_wa_valid(),
      .i_wa_ready,
      .o_wa(),
      .o_g_valid(`FROST_CMO_OBSERVE(witness_g_valid)),
      .i_g_ready,
      .o_g(`FROST_CMO_OBSERVE(witness_g)),
      .i_c_valid,
      .o_c_ready(`FROST_CMO_OBSERVE(witness_c_ready)),
      .i_c(completion),
      .o_u_valid(`FROST_CMO_OBSERVE(witness_u_valid)),
      .i_u_ready,
      .o_u(),
      .o_prefetch_room(),
      .o_accepted(),
      .o_accepted_opcode(),
      .o_accepted_q(),
      .o_accepted_addr(),
      .o_mem_req_valid(`FROST_CMO_OBSERVE(witness_mem_req)),
      .i_mem_req_ready(i_mem_ready),
      .o_mem_req_write(),
      .o_mem_req_addr(),
      .o_mem_req_data(),
      .o_mem_req_mask(),
      .o_mem_req_id(`FROST_CMO_OBSERVE(witness_mem_req_id)),
      .i_mem_resp_valid(i_mem_valid),
      .i_mem_resp_id(i_mem_id),
      .i_mem_resp_data('0),
      .i_mem_resp_error(i_mem_error),
      .o_perf_events(),
      .o_write_perf_events(),
      .o_fatal(),
      .o_fatal_addr()
  );
  `undef FROST_CMO_OBSERVE
  if (FAST_D) begin : gen_fast_contract
    always_comb
      if (!i_rst && i_d_valid && fast_offer) begin
        assume (demand.q.src == 2'd0 && demand.q.epoch == 1'b0 && coherence_pkg::legal_q(
            demand.q
        ) && coherence_pkg::legal_opcode(
            demand.q, demand.opcode
        ) && demand.opcode != coherence_pkg::DMAWrite && demand.addr[4:0] == 0);
        for (int slot = 0; slot < 3; slot++)
        if (home.completions.live[slot]) assume (home.completions.work_identity[slot] != demand.q);
      end
  end

`ifdef COHERENCE_HOME_CMO_FAST_COVER
  // Track a CleanBlock or FlushBlock that enters through FAST_TAG_LAUNCH
  // direct admission selection and direct tag launch without a parallel read,
  // allocates fill 0 on a dirty block, writes it back, and reaches GrantAck.
  localparam logic [3:0] CmoFillFree = 4'd0;
  localparam logic [3:0] CmoFillCmoGrant = 4'd11;
  logic f_cmo_direct_d_q;
  logic f_cmo_direct_lookup_q;
  logic f_cmo_fill0_fast_q;
  wire f_cmo_direct_d_clean_or_flush = home.completions.gen_fast_state.direct_d_select &&
      (demand.opcode == coherence_pkg::CleanBlock || demand.opcode == coherence_pkg::FlushBlock);
  wire f_cmo_direct_tag_clean_or_flush = home.direct_tag_valid && home.work_cmo &&
      !home.array_req_spec &&
      (home.work.opcode == coherence_pkg::CleanBlock ||
       home.work.opcode == coherence_pkg::FlushBlock);
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_cmo_direct_d_q <= 1'b0;
      f_cmo_direct_lookup_q <= 1'b0;
      f_cmo_fill0_fast_q <= 1'b0;
    end else begin
      if (f_cmo_direct_d_clean_or_flush) f_cmo_direct_d_q <= 1'b1;
      else if (home.completions.accept_work || !home.completions.work_selected_q)
        f_cmo_direct_d_q <= 1'b0;

      if (f_cmo_direct_tag_clean_or_flush && f_cmo_direct_d_q) f_cmo_direct_lookup_q <= 1'b1;
      else if (home.run && ((home.tag_request_valid && home.tag_request_ready) ||
                            home.direct_tag_valid || home.array_response))
        f_cmo_direct_lookup_q <= 1'b0;

      if (home.run && home.array_response && home.decision_fill && home.fill_free_index == '0)
        f_cmo_fill0_fast_q <= f_cmo_direct_lookup_q;
      else if (home.fill_phase_q[0] == CmoFillFree ||
               (home.run && home.forward_accept && home.forward_pick[0]))
        f_cmo_fill0_fast_q <= 1'b0;

      c_cmo_fast_dirty_grant :
      cover (home.run && home.forward_accept && home.forward_pick[0] &&
             home.fill_phase_q[0] == CmoFillCmoGrant && home.fill_dirty_q[0] &&
             !home.fill_cmo_inval_q[0] && f_cmo_fill0_fast_q);
    end
  end
`endif

`ifdef COHERENCE_HOME_ULTRA_PROOF
  // Inductive strengthening for the unbounded UltraRAM home control proof:
  // link the packed tag RAM's read pipeline, open parallel-read stages and
  // each engine's taken-parallel-read wait counter to the array's pipeline.
  localparam int unsigned UltraTagLatency = 3;
  localparam int unsigned UltraDataLatency = 6;
  localparam logic [2:0] PhaseTags = 3'd3;
  localparam logic [2:0] PhaseSelect = 3'd4;
  localparam logic [2:0] PhaseReply = 3'd5;
  wire [1:0] f_ultra_tag_pipe = {
    home.array.gen_tag_ultra.tags.read_valid_pipe[1],
    home.array.gen_tag_ultra.tags.read_valid_pipe[0]
  };
  wire [UltraDataLatency:0] f_ultra_stage_valid = home.array.read_valid_q & ~home.array.read_open_q;
  wire [2:0][2:0] f_ultra_stage_token = {
    home.array.read_token_q[6], home.array.read_token_q[5], home.array.read_token_q[4]
  };
  wire [1:0][3:0] f_ultra_spec_wait = {home.f_spec_wait_q[1], home.f_spec_wait_q[0]};
  wire [2:0][1:0] f_ultra_comp_buf = {
    home.completions.buffer_index_q[2],
    home.completions.buffer_index_q[1],
    home.completions.buffer_index_q[0]
  };
  always_ff @(posedge i_clk) begin
    if (!i_rst) begin
      if (home.array.phase_q == PhaseTags) begin
        p_ultra_tag_count_range :
        assert (home.array.count_q != '0 && int'(home.array.count_q) <= UltraTagLatency);
        if (int'(home.array.count_q) < UltraTagLatency) begin
          p_ultra_tag_pipe0_clear : assert (!f_ultra_tag_pipe[0]);
          if (int'(home.array.count_q) == 1)
            p_ultra_tag_pipe1_clear : assert (!f_ultra_tag_pipe[1]);
        end
      end
      if (home.array.phase_q == PhaseSelect || home.array.phase_q == PhaseReply)
        p_ultra_tag_pipe_idle : assert (f_ultra_tag_pipe == '0);
      if (home.array.o_resp_valid)
        p_ultra_resp_way_range : assert (int'(home.array.o_resp_way) < WAYS);
      if (home.read_arbiter.selected_q)
        p_ultra_row_way_range : assert (int'(home.row_request.way) < WAYS);
      if (home.update_arbiter.selected_q)
        p_ultra_update_way_range : assert (int'(home.update_request.way) < WAYS);
      for (int engine = 0; engine < 2; engine++) assert (int'(home.engine_way[engine]) < WAYS);
      for (int put = 0; put < 2; put++) assert (int'(home.put_way_q[put]) < WAYS);
      if (home.run && home.array.FoldSelect)
        p_ultra_open_before_reply :
        assert (home.array.read_open_q[UltraDataLatency:UltraTagLatency+1] == '0);
      p_ultra_grant_next_range : assert (int'(home.completions.grant_next_q) < 3);
      if (home.completions.grant_selected_q) begin
        p_ultra_grant_slot_range : assert (int'(home.completions.grant_slot_q) < 3);
        p_ultra_grant_buf_range : assert (int'(home.completions.grant_buffer_q) < 3);
      end
      if (home.completions.work_selected_q)
        p_ultra_work_slot_range : assert (int'(home.completions.work_slot_q) < 3);
      for (int slot = 0; slot < 3; slot++)
      if (home.completions.buffer_owned_q[slot]) assert (int'(f_ultra_comp_buf[slot]) < 3);
      for (int engine = 0; engine < 2; engine++) begin
        if (home.f_spec_wait_valid_q[engine]) begin
          assert (int'(f_ultra_spec_wait[engine]) <= 2);
          assert (f_ultra_stage_valid[4+int'(f_ultra_spec_wait[engine])] &&
              f_ultra_stage_token[f_ultra_spec_wait[engine][1:0]] == 3'(engine));
        end
      end
`ifdef COHERENCE_HOME_ULTRA_COVER
      c_ultra_spec_read_delivered :
      cover (home.run && home.f_spec_wait_valid_q[0] && home.array_data_valid &&
             (home.array_data_token == '0));
      c_ultra_put_ack :
      cover (home.run && ((home.put_phase_q[0] == 3'd5) || (home.put_phase_q[1] == 3'd5)));
      c_ultra_fill_wake_error :
      cover (home.run && ((home.fill_wake[0] && home.fill_error_q[0] && !home.fill_prefetch_q[0]) ||
                          (home.fill_wake[1] && home.fill_error_q[1] && !home.fill_prefetch_q[1])));
`endif
    end
  end
`endif
`ifdef COHERENCE_HOME_WAYS4_PROOF
  // Non-power-of-two slot/buffer index bounds (COMPLETIONS=3, Buffers=3) and
  // tag-RAM residency invariants for FillInstallWait/FillReady needed for
  // read_slang induction on the 4-way control proof.
  localparam logic [3:0] W4FillFree = 4'd0;
  localparam logic [3:0] W4FillInstallWait = 4'd7;
  localparam logic [3:0] W4FillReady = 4'd8;
  localparam logic [2:0] W4ArrInit = 3'd0;
  localparam logic [2:0] W4ArrInitDrain = 3'd1;
  localparam logic [2:0] W4ArrTags = 3'd3;
  localparam logic [2:0] W4ArrSelect = 3'd4;
  localparam logic [2:0] W4ArrReply = 3'd5;
  wire [2:0][1:0] f_ways4_comp_buf = {
    home.completions.buffer_index_q[2],
    home.completions.buffer_index_q[1],
    home.completions.buffer_index_q[0]
  };
  // A tag RAM entry as {state, address bits 31:6}. A 32-byte line's tag is
  // those bits; a 64-byte line's leaves out bit 6, which its row gives back.
  localparam int unsigned W4Entry  = LINE_BYTES == 64 ? 27 : 28;
  // The UltraRAM packs entries in whole nine-bit write lanes.
  localparam int unsigned W4Stride = ((W4Entry + 8) / 9) * 9;
  function automatic logic [27:0] f_w4_line(input logic [W4Entry-1:0] raw, input logic row);
    logic [31:0] address;
    address = 32'({raw[W4Entry-3:0], row}) << $clog2(LINE_BYTES);
    if (LINE_BYTES == 64) address[6] = home.array.l2_set(address);
    f_w4_line = {raw[W4Entry-1-:2], address[31:6]};
  endfunction
  wire [25:0] f_w4_query = home.array.o_query_addr[31:6];
  logic [3:0][1:0][27:0] f_w4_ram;
  logic [3:0][27:0] f_w4_rdata, f_w4_tagsq;
  logic [3:0][27:0] f_w4_ultra_rd0, f_w4_ultra_rd1;
  logic [1:0] f_w4_ultra_rv, f_w4_ultra_rg;
  if (ULTRA) begin : gen_w4_ram_ultra
    assign f_w4_ultra_rv = {
      home.array.gen_tag_ultra.tags.read_valid_pipe[1],
      home.array.gen_tag_ultra.tags.read_valid_pipe[0]
    };
    assign f_w4_ultra_rg = {
      home.array.gen_tag_ultra.tags.read_group_pipe[1],
      home.array.gen_tag_ultra.tags.read_group_pipe[0]
    };
    for (genvar w = 0; w < 4; w++) begin : gen_w4_ram
      assign f_w4_ram[w][0] = f_w4_line(
          home.array.gen_tag_ultra.tags.gen_bank[
              w/2].gen_hardware_storage.memory[0][(w%2)*W4Stride+:W4Entry],
          1'b0
      );
      assign f_w4_ram[w][1] = f_w4_line(
          home.array.gen_tag_ultra.tags.gen_bank[
              w/2].gen_hardware_storage.memory[1][(w%2)*W4Stride+:W4Entry],
          1'b1
      );
      assign f_w4_ultra_rd0[w] = f_w4_line(
          home.array.gen_tag_ultra.tags.gen_bank[
              w/2].gen_hardware_storage.rd_pipe[0][(w%2)*W4Stride+:W4Entry],
          home.array.set_q
      );
      assign f_w4_ultra_rd1[w] = f_w4_line(
          home.array.gen_tag_ultra.tags.gen_bank[
              w/2].gen_hardware_storage.rd_pipe[1][(w%2)*W4Stride+:W4Entry],
          home.array.set_q
      );
      assign f_w4_rdata[w] = f_w4_line(home.array.tag_rdata[w], home.array.set_q);
      assign f_w4_tagsq[w] = f_w4_line(home.array.tags_q[w], home.array.set_q);
    end
  end else begin : gen_w4_ram_block
    assign f_w4_ultra_rv  = '0;
    assign f_w4_ultra_rg  = '0;
    assign f_w4_ultra_rd0 = '0;
    assign f_w4_ultra_rd1 = '0;
    for (genvar w = 0; w < 4; w++) begin : gen_w4_ram
      assign f_w4_ram[w][0] = f_w4_line(
          home.array.gen_tag_block.gen_way[w].tags.o_f_ram[0+:W4Entry], 1'b0
      );
      assign f_w4_ram[w][1] = f_w4_line(
          home.array.gen_tag_block.gen_way[w].tags.o_f_ram[W4Entry+:W4Entry], 1'b1
      );
      assign f_w4_rdata[w] = f_w4_line(home.array.tag_rdata[w], home.array.set_q);
      assign f_w4_tagsq[w] = f_w4_line(home.array.tags_q[w], home.array.set_q);
    end
  end
  coh_d_t f_w4_slot_req[3];
  for (genvar s = 0; s < 3; s++) begin : gen_w4_slot_req
    assign f_w4_slot_req[s] = home.completions.work[s];
  end
  always_ff @(posedge i_clk) begin
    if (!i_rst) begin
      for (int slot = 0; slot < 3; slot++)
      if (home.completions.work_valid[slot] && coherence_pkg::is_cmo(f_w4_slot_req[slot].opcode))
        assert (!f_w4_slot_req[slot].non_alloc);
      for (int engine = 0; engine < 2; engine++)
      if (!home.engine_idle[engine] && coherence_pkg::is_cmo(home.engine_opcode[engine]))
        assert (!home.engine_non_alloc[engine]);
      if (home.array.phase_q == W4ArrReply && !home.array.o_resp_hit &&
          home.array.o_resp_available && int'(home.array.o_resp_token) < 2 &&
          home.engine_non_alloc[home.array.o_resp_token[0]])
        assert (home.array.o_resp_way == '0);
      if (home.array.o_resp_valid)
        p_ways4_resp_way_range : assert (int'(home.array.o_resp_way) < WAYS);
      if (home.read_arbiter.selected_q)
        p_ways4_row_way_range : assert (int'(home.row_request.way) < WAYS);
      if (home.update_arbiter.selected_q)
        p_ways4_update_way_range : assert (int'(home.update_request.way) < WAYS);
      for (int engine = 0; engine < 2; engine++) assert (int'(home.engine_way[engine]) < WAYS);
      for (int put = 0; put < 2; put++) assert (int'(home.put_way_q[put]) < WAYS);
      p_ways4_grant_next_range : assert (int'(home.completions.grant_next_q) < 3);
      if (home.completions.grant_selected_q) begin
        p_ways4_grant_slot_range : assert (int'(home.completions.grant_slot_q) < 3);
        p_ways4_grant_buf_range : assert (int'(home.completions.grant_buffer_q) < 3);
      end
      if (home.completions.work_selected_q)
        p_ways4_work_slot_range : assert (int'(home.completions.work_slot_q) < 3);
      for (int slot = 0; slot < 3; slot++)
      if (home.completions.buffer_owned_q[slot]) assert (int'(f_ways4_comp_buf[slot]) < 3);

      // Unique valid tags per set in tag RAM once initialization sweep completes,
      // and cleared sets during initialization.
      if (home.array.phase_q == W4ArrInit) begin
        for (int s = 0; s < 2; s++) begin
          if (s < int'(home.array.init_set_q)) begin
            for (int w = 0; w < 4; w++) assert (f_w4_ram[w][s] == f_w4_line('0, 1'(s)));
          end
        end
      end else begin
        for (int s = 0; s < 2; s++) begin
          for (int w0 = 0; w0 < 4; w0++) begin
            for (int w1 = w0 + 1; w1 < 4; w1++) begin
              if ((f_w4_ram[w0][s][27:26] != 2'b0) && (f_w4_ram[w1][s][27:26] != 2'b0))
                assert (f_w4_ram[w0][s][25:0] != f_w4_ram[w1][s][25:0]);
            end
          end
        end
      end
      if (home.array.phase_q == W4ArrTags) begin
        if (ULTRA) begin
          if (home.array.count_q == 3) begin
            assert (f_w4_ultra_rv[0]);
            assert (!f_w4_ultra_rg[0]);
            for (int w = 0; w < 4; w++) assert (f_w4_ultra_rd0[w] == f_w4_ram[w][home.array.set_q]);
          end else if (home.array.count_q == 2) begin
            assert (f_w4_ultra_rv[1]);
            assert (!f_w4_ultra_rg[1]);
            for (int w = 0; w < 4; w++) assert (f_w4_ultra_rd1[w] == f_w4_ram[w][home.array.set_q]);
          end else begin
            assert (home.array.count_q == 1);
            for (int w = 0; w < 4; w++) assert (f_w4_rdata[w] == f_w4_ram[w][home.array.set_q]);
          end
        end else begin
          assert (home.array.count_q == 1);
          for (int w = 0; w < 4; w++) assert (f_w4_rdata[w] == f_w4_ram[w][home.array.set_q]);
        end
      end
      if (home.array.phase_q == W4ArrSelect) begin
        assert (!ULTRA);
        for (int w = 0; w < 4; w++) assert (f_w4_tagsq[w] == f_w4_ram[w][home.array.set_q]);
      end
      if (home.array.phase_q == W4ArrReply) begin
        assert (home.array.o_resp_state ==
                f_w4_ram[home.array.o_resp_way][home.array.set_q][27:26]);
        assert (home.array.o_resp_addr[31:6] ==
                f_w4_ram[home.array.o_resp_way][home.array.set_q][25:0]);
        assert (home.array.l2_set(home.array.o_resp_addr) == home.array.set_q);
        if (home.array.o_resp_hit) begin
          assert (f_w4_ram[home.array.o_resp_way][home.array.set_q][27:26] != 2'b0);
          assert (f_w4_ram[home.array.o_resp_way][home.array.set_q][25:0] == f_w4_query);
        end else begin
          for (int w = 0; w < 4; w++)
          assert (!(f_w4_ram[w][home.array.set_q][27:26] != 2'b0 &&
                      f_w4_ram[w][home.array.set_q][25:0] == f_w4_query));
        end
      end
      for (int engine = 0; engine < 2; engine++) begin
        if (home.f_engine_pinned[engine]) begin
          assert (home.array.phase_q != W4ArrInit && home.array.phase_q != W4ArrInitDrain);
          assert (f_w4_ram[home.engine_way[engine]][home.array.l2_set(
              home.engine_addr[engine]
          )][27:26] != 2'b0);
          assert (f_w4_ram[home.engine_way[engine]][home.array.l2_set(
              home.engine_addr[engine]
          )][25:0] == home.engine_addr[engine][31:6]);
        end
      end
      for (int put = 0; put < 2; put++) begin
        assert (int'(home.put_phase_q[put]) <= 6);
        if (home.put_phase_q[put] == 3'd3 || home.put_phase_q[put] == 3'd4) begin
          assert (home.array.phase_q != W4ArrInit && home.array.phase_q != W4ArrInitDrain);
          assert (f_w4_ram[home.put_way_q[put]][home.array.l2_set(
              home.put_addr[put]
          )][27:26] != 2'b0);
          assert (f_w4_ram[home.put_way_q[put]][home.array.l2_set(
              home.put_addr[put]
          )][25:0] == home.put_addr[put][31:6]);
        end
      end
      if (home.update_request_valid && home.update_request.tag_write) begin
        if (home.update_request.state != 2'b0) begin
          for (int w = 0; w < 4; w++)
          if (w != int'(home.update_request.way))
            assert (!(f_w4_ram[w][home.array.l2_set(
                home.update_request.addr
            )][27:26] != 2'b0 && f_w4_ram[w][home.array.l2_set(
                home.update_request.addr
            )][25:0] == home.update_request.addr[31:6]));
        end
        for (int engine = 0; engine < 2; engine++)
        if (home.f_engine_pinned[engine] &&
              home.update_request.way == home.engine_way[engine] &&
              home.array.l2_set(
                home.update_request.addr
            ) == home.array.l2_set(
                home.engine_addr[engine]
            ))
          assert (home.update_request.state != 2'b0 &&
                    home.update_request.addr[31:6] == home.engine_addr[engine][31:6]);
        for (int put = 0; put < 2; put++)
        if ((home.put_phase_q[put] == 3'd3 || home.put_phase_q[put] == 3'd4) &&
              home.update_request.way == home.put_way_q[put] &&
              home.array.l2_set(
                home.update_request.addr
            ) == home.array.l2_set(
                home.put_addr[put]
            ))
          assert (home.update_request.state != 2'b0 &&
                    home.update_request.addr[31:6] == home.put_addr[put][31:6]);
        for (int fill = 0; fill < FILLS; fill++)
        if ((home.fill_phase_q[fill] == W4FillInstallWait ||
               home.fill_phase_q[fill] == W4FillReady) &&
              home.update_request.way == home.fill_way_q[fill] &&
              home.array.l2_set(
                home.update_request.addr
            ) == home.array.l2_set(
                home.fill_addr_q[fill]
            ))
          assert (home.update_request.state != 2'b0 &&
                    home.update_request.addr[31:6] == home.fill_addr_q[fill][31:6]);
      end
      for (int fill = 0; fill < FILLS; fill++) begin
        assert (int'(home.fill_phase_q[fill]) <= 11);
        if (home.fill_phase_q[fill] != W4FillFree) begin
          assert (home.array.phase_q != W4ArrInit && home.array.phase_q != W4ArrInitDrain);
          assert (home.array.l2_set(
              home.fill_old_addr_q[fill]
          ) == home.array.l2_set(
              home.fill_addr_q[fill]
          ));
          if (home.fill_cmo_q[fill]) begin
            assert (home.fill_phase_q[fill] != 4'd5 && home.fill_phase_q[fill] != 4'd6 &&
                    home.fill_phase_q[fill] != W4FillInstallWait &&
                    home.fill_phase_q[fill] != W4FillReady);
            if (!home.fill_cmo_hit_q[fill])
              assert (home.fill_phase_q[fill] != 4'd3 && home.fill_phase_q[fill] != 4'd4);
          end
          if ((!home.fill_cmo_q[fill] || home.fill_cmo_hit_q[fill]) &&
              home.fill_phase_q[fill] != W4FillInstallWait &&
              home.fill_phase_q[fill] != W4FillReady &&
              home.fill_phase_q[fill] != 4'd9) begin
            if (f_w4_ram[home.fill_way_q[fill]][home.array.l2_set(
                    home.fill_addr_q[fill]
                )][27:26] != 2'b0) begin
              if (home.fill_cmo_q[fill])
                assert (f_w4_ram[home.fill_way_q[fill]][home.array.l2_set(
                    home.fill_addr_q[fill]
                )][25:0] == home.fill_addr_q[fill][31:6]);
                else
                  assert (home.fill_victim_q[fill] &&
                        f_w4_ram[home.fill_way_q[fill]][home.array.l2_set(
                      home.fill_addr_q[fill]
                  )][25:0] == home.fill_old_addr_q[fill][31:6]);
            end
            for (int engine = 0; engine < 2; engine++)
            if (home.f_engine_pinned[engine])
              assert (!(home.fill_way_q[fill] == home.engine_way[engine] && home.array.l2_set(
                  home.fill_addr_q[fill]
              ) == home.array.l2_set(
                  home.engine_addr[engine]
              )));
            for (int put = 0; put < 2; put++)
            if (home.put_phase_q[put] == 3'd3 || home.put_phase_q[put] == 3'd4)
              assert (!(home.fill_way_q[fill] == home.put_way_q[put] && home.array.l2_set(
                  home.fill_addr_q[fill]
              ) == home.array.l2_set(
                  home.put_addr[put]
              )));
          end
        end
        if (home.fill_phase_q[fill] != W4FillFree && !home.fill_cmo_q[fill] &&
            home.fill_phase_q[fill] != W4FillInstallWait &&
            home.fill_phase_q[fill] != W4FillReady &&
            home.fill_phase_q[fill] != 4'd9) begin
          for (int w = 0; w < 4; w++)
          assert (!(f_w4_ram[w][home.array.l2_set(
              home.fill_addr_q[fill]
          )][27:26] != 2'b0 && f_w4_ram[w][home.array.l2_set(
              home.fill_addr_q[fill]
          )][25:0] == home.fill_addr_q[fill][31:6]));
        end
        if (home.fill_phase_q[fill] == W4FillInstallWait ||
            home.fill_phase_q[fill] == W4FillReady) begin
          assert (f_w4_ram[home.fill_way_q[fill]][home.array.l2_set(
              home.fill_addr_q[fill]
          )][27:26] != 2'b0);
          assert (f_w4_ram[home.fill_way_q[fill]][home.array.l2_set(
              home.fill_addr_q[fill]
          )][25:0] == home.fill_addr_q[fill][31:6]);
          if (home.array.phase_q == W4ArrReply && home.array.set_q == home.array.l2_set(
                  home.fill_addr_q[fill]
              ) && f_w4_query == home.fill_addr_q[fill][31:6]) begin
            assert (home.array.o_resp_hit && home.array.o_resp_way == home.fill_way_q[fill]);
          end
        end
      end
    end
  end
  // One request outstanding per line. A line's tags and bytes may pair wrongly
  // below the home if a read of it passes its write-back, whose answer may be
  // an error, so no request leaves for a line that has one outstanding: reads
  // and writes, in both orders. The monitor holds each identity from its
  // acceptance until its answer, and a refused write's until reset. The named
  // facts under it are proved with it.
  localparam int unsigned LineLow = $clog2(LINE_BYTES);
  logic [31:0] f_line_busy_q, f_line_refused_q;
  logic [31:0][31:LineLow] f_line_addr_q;
  wire [4:0] f_line_id = home.o_mem_req_id;
  wire [31:LineLow] f_line_req = home.o_mem_req_addr[31:LineLow];
  logic f_line_free, f_line_slots, f_line_writes, f_line_owner, f_line_held, f_line_absent;
  always_comb begin
    f_line_free = 1'b1;
    f_line_slots = 1'b1;
    f_line_writes = 1'b1;
    f_line_owner = 1'b1;
    f_line_absent = 1'b1;
    f_line_held = f_line_busy_q == (home.f_memory_pending_q | f_line_refused_q) &&
        (home.f_memory_pending_q & f_line_refused_q) == '0 &&
        (f_line_refused_q & ~32'h0003_0000) == '0;
    for (int id = 0; id < 32; id++)
    if (f_line_busy_q[id] && f_line_addr_q[id] == f_line_req) f_line_free = 1'b0;
    for (int wb = 0; wb < 2; wb++) begin
      // A write-back slot, from its reservation to its good answer, and a
      // fill whose read is wanted, presented or outstanding.
      for (int fill = 0; fill < FILLS; fill++)
      if (home.wb_valid_q[wb] && home.fill_phase_q[fill] != W4FillFree &&
          !home.fill_cmo_q[fill] && !home.fill_done_q[fill] &&
          home.wb_addr_q[wb][31:LineLow] == home.fill_addr_q[fill][31:LineLow])
        f_line_slots = 1'b0;
      if (f_line_id == 5'(16 + wb) && home.wb_addr_q[wb][31:LineLow] != f_line_req)
        f_line_owner = 1'b0;
      if (f_line_busy_q[16+wb] && home.wb_addr_q[wb][31:LineLow] != f_line_addr_q[16+wb])
        f_line_held = 1'b0;
      if (f_line_refused_q[16+wb] &&
          !(home.wb_valid_q[wb] && home.wb_frozen_q[wb] && home.wb_sent_q[wb]))
        f_line_held = 1'b0;
    end
    if ((&home.wb_valid_q) && home.wb_addr_q[0][31:LineLow] == home.wb_addr_q[1][31:LineLow])
      f_line_writes = 1'b0;
    for (int fill = 0; fill < FILLS; fill++) begin
      // A failed recall stops the home a cycle later. Until then the line its
      // fill reads is still in no way, as in the phases before.
      if (home.fill_phase_q[fill] == 4'd9 && !home.fill_cmo_q[fill])
        for (int w = 0; w < 4; w++)
        if (f_w4_ram[w][home.array.l2_set(
                home.fill_addr_q[fill]
            )][27:26] != 2'b0 && f_w4_ram[w][home.array.l2_set(
                home.fill_addr_q[fill]
            )][25:0] == home.fill_addr_q[fill][31:6])
          f_line_absent = 1'b0;
      if (f_line_id == 5'(fill) && home.fill_addr_q[fill][31:LineLow] != f_line_req)
        f_line_owner = 1'b0;
      if (f_line_busy_q[fill] && home.fill_addr_q[fill][31:LineLow] != f_line_addr_q[fill])
        f_line_held = 1'b0;
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_line_busy_q <= '0;
      f_line_refused_q <= '0;
    end else begin
      if (home.o_mem_req_valid && i_mem_ready) begin
        f_line_busy_q[f_line_id] <= 1'b1;
        f_line_addr_q[f_line_id] <= f_line_req;
      end
      if (i_mem_valid) begin
        f_line_busy_q[i_mem_id] <= i_mem_id[4] && i_mem_error;
        if (i_mem_id[4] && i_mem_error) f_line_refused_q[i_mem_id] <= 1'b1;
      end
      if (home.o_mem_req_valid) begin
        p_line_one_request : assert (f_line_free);
        p_line_request_owner : assert (f_line_owner);
      end
      p_line_write_read : assert (f_line_slots);
      p_line_write_write : assert (f_line_writes);
      p_line_identity_held : assert (f_line_held);
      p_line_absent : assert (f_line_absent);
    end
  end
`endif
`ifdef COHERENCE_HOME_FAST_D_COVER
  // Reachability of fast-D admission, dispatch, deferral (same-block conflict
  // cancellation or fast-port backpressure), and geometry-specific concurrency.
  logic f_fast_d_past = 1'b0;
  logic [2:0] f_fast_d_slot_q;
  wire f_fast_d_admit = i_d_valid && fast_offer && home.o_fast_ready;
  wire f_fast_d_d_admit = i_d_valid && !fast_offer && home.o_d_ready;
  always_ff @(posedge i_clk) begin
    f_fast_d_past <= 1'b1;
    if (i_rst) f_fast_d_slot_q <= '0;
    else begin
      for (int s = 0; s < 3; s++) begin
        if (f_fast_d_admit && home.completions.main_free_index == 2'(s)) f_fast_d_slot_q[s] <= 1'b1;
        else if (home.completions.release_fire[s] ||
                 (f_fast_d_d_admit && home.completions.free_slot_index == 2'(s)))
          f_fast_d_slot_q[s] <= 1'b0;
      end
    end
    if (f_fast_d_past && !i_rst) begin
      c_fast_d_admit : cover (FAST_D && f_fast_d_admit);
      c_fast_d_dispatch :
      cover (FAST_D && home.completions.accept_work &&
             f_fast_d_slot_q[home.completions.work_slot_q]);
      c_fast_d_defer : cover (FAST_D && home.completions.fast_cancel);
      c_fast_d_backpressure : cover (FAST_D && i_d_valid && fast_offer && !home.o_fast_ready);
    end
  end
  if (LINE_BYTES == 64) begin : gen_fast_d64_cover
    always_ff @(posedge i_clk)
      if (f_fast_d_past && !i_rst)
        c_fast_d_upper : cover (FAST_D && f_fast_d_admit && demand.addr[5]);
  end
  if (PREFETCH_SLOTS != 0) begin : gen_fast_d_part_cover
    always_ff @(posedge i_clk)
      if (f_fast_d_past && !i_rst)
        c_fast_d_with_prefetch_live : cover (FAST_D && f_fast_d_admit && home.completions.live[2]);
  end
`endif
endmodule
