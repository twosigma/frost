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

// Unit-level relational proof, including the production arithmetic children.
// Only non-packed execution masks, gather indices and variable slide amounts are shared.
// Carry-in masks remain independent data. No result/operand equality is assumed.
module zvkt_exec_formal #(
    parameter int unsigned KIND = 0,
    parameter int unsigned VLEN = 256,
    parameter int unsigned FP_LANES = (VLEN >= 256) ? 4 : 2,
    parameter bit REG_DATA = 1'b1,
    // The FP slide cover tasks read idle stand-ins for the FP lanes and the
    // ordered-sum adder (zvkt_fp_idle_units.sv); the slide proofs use the real
    // units and check that slides leave every lane empty.
    parameter bit IDLE_FP_UNITS = 1'b0
) (
    input logic i_clk
);
  (* anyseq *) logic rst, valid;
  (* anyseq *) logic [31:0] insn;
  (* anyseq *) logic [1:0] sew, vxrm;
  (* anyseq *) logic [2:0] lmul;
  (* anyseq *) logic [15:0] vl, vstart;
  (* anyseq *) logic [1:0][63:0] scalar;
  (* anyseq *) logic [1:0][3:0][VLEN-1:0] data;
  logic [1:0] idle, we;
  logic [1:0][3:0][4:0] raddr;
  logic [1:0][4:0] waddr;
  (* anyseq *) logic pair_grant, pair_yield;
  (* anyseq *) logic [31:0] rw_mask, wr_mask;
  (* anyseq *) logic fp_prepare;
  (* anyseq *) logic [3:0][4:0] selected_addr;
  (* anyseq *) logic selected_fp;
  logic [1:0] stream_ready, finishing, final_read, slot_next;
  // Drive the same issue pulse into both copies, including the last read
  // and drain of an older product. The queue may withhold any such pulse.
  // Compare readiness itself below. Never assume agreement to admit work.
  wire int_replace = KIND == 0 && valid && !idle[0] && (finishing[0] || stream_ready[0]);
  logic [1:0][3:0][VLEN-1:0] operand_data;
  logic [1:0][63:0] scalar_data;
  logic started = 1'b0;
  logic [31:0] running_insn;
  logic [1:0] running_sew;
  logic [2:0] running_lmul;
  logic [15:0] running_start, running_vl;
  logic issued, wrote, different, legal_q;
  logic split_seen, crypto_completed_different, crypto_launch, crypto_replace;
  logic [15:0] vlmax;
  assign vlmax = lmul[2] ? (16'(VLEN/8) >> (4'(sew) + (4'd8 - {1'b0,lmul}))) :
      ((16'(VLEN/8) << lmul) >> sew);
  logic iv, mv, carry_data, gather_vector, scalar_control;
  logic carry_mask_different, crypto_operand_different, crypto_split;
  logic [5:0] f6;
  assign f6 = insn[31:26];
  assign iv = insn[14:12] inside {3'd0, 3'd3, 3'd4};
  assign mv = insn[14:12] inside {3'd2, 3'd6};
  localparam int MulLanes = VLEN == 512 ? vec_pkg::MulLanes512 : VLEN / 64;
  wire extra_mul_op = MulLanes == 8 && (riscv_pkg::vector_dot4(
      insn
  ) || (insn[14:12] inside {3'd0, 3'd4} && f6 == 6'h27));
  // The product pipeline also fixes the write schedule across mask changes.
  wire product_mask = KIND == 0 && MulLanes == 8 &&
      ((running_insn[14:12] inside {3'd2, 3'd6} &&
        running_insn[31:26] >= 6'h24) ||
       (running_insn[14:12] inside {3'd0, 3'd4} && running_insn[31:26] == 6'h27));
  assign carry_data = KIND == 0 && (running_insn[14:12] inside {3'd0,3'd3,3'd4}) &&
      (running_insn[31:26] inside {6'h10,6'h11,6'h12,6'h13});
  wire extend_data = KIND == 0 && running_insn[14:12] == 2 && running_insn[31:26] == 18;
  assign gather_vector = KIND == 0 && running_insn[14:12] == 0 &&
      (running_insn[31:26] inside {6'h0c,6'h0e});
  assign scalar_control = KIND == 0 && insn[14:12] == 4 && (f6 inside {6'h0c, 6'h0e, 6'h0f});
  if (KIND == 0) begin : gen_stream_witness
    // Reach a legal successor both on the last read and on a final write.
    wire legal_next = !riscv_pkg::vector_arith_illegal(
        {4'b0, sew, lmul}, insn, VLEN, vl, vstart
    ) && vl <= vlmax;
    always_ff @(posedge i_clk) begin
      if (started && !rst && legal_q) begin
        cover (legal_next && int_replace && final_read[0] && stream_ready[0]);
        cover (legal_next && int_replace && finishing[0]);
        cover (final_read[0] && $past(!rst && pair_grant && gen_copy[0].gen_int.dut.state == 24));
      end
    end
  end
  if (KIND == 0) begin : gen_carry_witness
    assign carry_mask_different = gen_copy[0].gen_int.dut.mask0_q !=
        gen_copy[1].gen_int.dut.mask0_q;
  end else begin : gen_no_carry_witness
    assign carry_mask_different = 1'b0;
  end
  if (KIND == 0) begin : gen_packed_mask_witness
    logic seen, multibeat, different_sources;
    // ML_WRITE consumes this initialized 64-bit slice of the SNAP operands.
    // Differences must overlap active bits in both sources of the operation.
    wire different_active_sources =
        (|((gen_copy[0].gen_int.dut.ml_a ^ gen_copy[1].gen_int.dut.ml_a) &
            gen_copy[0].gen_int.dut.ml_active)) &&
        (|((gen_copy[0].gen_int.dut.ml_b ^ gen_copy[1].gen_int.dut.ml_b) &
            gen_copy[0].gen_int.dut.ml_active));
    always_ff @(posedge i_clk) begin
      if (rst || (valid && idle[0])) begin
        seen <= 1'b0;
        multibeat <= 1'b0;
        different_sources <= 1'b0;
      end else if (gen_copy[0].gen_int.dut.state == 29) begin
        seen <= 1'b1;
        multibeat <= multibeat || seen;
        different_sources <= different_sources || different_active_sources;
      end
      if (started && !rst) begin
        for (int mask_op = 24; mask_op < 32; mask_op++) begin
          cover (legal_q && issued && idle[0] && wrote && multibeat && different_sources &&
              running_insn[14:12] == 2 && running_insn[31:26] == 6'(mask_op) &&
              running_start[5:0] != 0 && running_vl[5:0] != 0);
        end
      end
    end
  end
  if (KIND == 1) begin : gen_crypto_witness
    assign crypto_split   = gen_copy[0].gen_crypto.dut.split_group;
    assign crypto_launch  = gen_copy[0].gen_crypto.dut.valid_q[0];
    assign crypto_replace = valid && gen_copy[0].gen_crypto.dut.o_stream_ready;
    // Witness the low 64 bits of the first active vs2 group on its
    // capture edge. Require the VRF source in both copies. This avoids
    // pulling the entire arithmetic feedback loop into each cover.
    // Scalar keys always use lane zero, even on a restart. A split
    // SHA-512 transfer captures this word in the low half.
    localparam int unsigned R  = REG_DATA ? 1 : 0;
    localparam int unsigned LW = $clog2(VLEN / 64);
    wire [LW-1:0] base_lane = gen_copy[0].gen_crypto.dut.extract.key ? '0 :
        gen_copy[0].gen_crypto.dut.extract.dest.lane;
    wire [3:0] act0 = gen_copy[0].gen_crypto.dut.active;
    wire [LW-1:0] lane = act0[0] ? base_lane :
        act0[1] ? (base_lane | LW'(1)) :
        act0[2] ? (base_lane | LW'(2)) : (base_lane | LW'(3));
    wire [2:0][4:0] bypass0 = gen_copy[0].gen_crypto.dut.bypass_q[R];
    wire [2:0][4:0] bypass1 = gen_copy[1].gen_crypto.dut.bypass_q[R];
    wire [2:0][4:0] bypass_l1_0 = gen_copy[0].gen_crypto.dut.bypass_l1_q[R];
    wire [2:0][4:0] bypass_l1_1 = gen_copy[1].gen_crypto.dut.bypass_l1_q[R];
    wire [2:0][4:0] bypass_hi0 = gen_copy[0].gen_crypto.dut.bypass_hi_q[R];
    wire [2:0][4:0] bypass_hi1 = gen_copy[1].gen_crypto.dut.bypass_hi_q[R];
    wire [2:0][4:0] bypass_l3_0 = gen_copy[0].gen_crypto.dut.bypass_l3_q[R];
    wire [2:0][4:0] bypass_l3_1 = gen_copy[1].gen_crypto.dut.bypass_l3_q[R];
    assign crypto_operand_different = gen_copy[0].gen_crypto.dut.read_valid_q[R] &&
        gen_copy[0].gen_crypto.dut.extract.first && (|act0) &&
        !(|bypass0[0]) && !(|bypass1[0]) && !(|bypass_l1_0[0]) && !(|bypass_l1_1[0]) &&
        !(|bypass_hi0[0]) && !(|bypass_hi1[0]) && !(|bypass_l3_0[0]) && !(|bypass_l3_1[0]) &&
        operand_data[0][0][64*lane+:64] != operand_data[1][0][64*lane+:64];
  end else begin : gen_no_crypto_witness
    assign crypto_operand_different = 1'b0;
    assign crypto_split = 1'b0;
    assign crypto_launch = 1'b0;
    assign crypto_replace = 1'b0;
  end
  if (KIND == 1 && REG_DATA) begin : gen_crypto_stream_bypass
    logic first_producer_q;
    logic [2:0] replacement_q;
    wire legal_replacement = vl <= vlmax && !riscv_pkg::vector_crypto_illegal(
        {4'b0, sew, lmul}, insn, VLEN, vl, vstart
    );
    // A busy accept is a streaming replacement. Start with an empty pipe
    // after reset so only the producer can supply the first bypass.
    wire replacement_base = gen_copy[0].gen_crypto.dut.accept && !idle[0] && first_producer_q &&
        legal_q && legal_replacement && running_insn[25] && insn[25] &&
        running_start == 0 && running_vl != 0 && vstart == 0 && vl != 0 &&
        lmul == running_lmul && sew == running_sew && insn[6:0] == running_insn[6:0] &&
        insn[24:20] == running_insn[11:7];
    wire replacement = replacement_base && (
        (insn[6:0] == riscv_pkg::OPC_OP_VE && (sew == 2'd2 || sew == 2'd3)) ||
        (insn[6:0] == riscv_pkg::OPC_OP_V && sew == 2'd3));
    // Slot 2 forwards o_wdata (distance 6 non-split, distance 8 VLEN=128 split);
    // slot 4 forwards aes_align_q, gr, cr or sr for non-split producers.
    wire prod_is_ghash = (running_insn[6:0] == riscv_pkg::OPC_OP_VE) &&
        ((running_insn[31:26] == 6'h2c) ||
         (running_insn[31:26] == 6'h28 && running_insn[19:15] == 5'd17));
    wire bypassed_vs2 = !rst && replacement_q[2] && we[0] &&
        gen_copy[0].gen_crypto.dut.extract.first && (|gen_copy[0].gen_crypto.dut.active) &&
        !gen_copy[0].gen_crypto.dut.extract.key && !gen_copy[0].gen_crypto.dut.extract.dest.split &&
        gen_copy[0].gen_crypto.dut.bypass_q[1][0][2];
    wire bypassed_aes_s4 = !rst && replacement_q[2] &&
        gen_copy[0].gen_crypto.dut.extract.first && (|gen_copy[0].gen_crypto.dut.active) &&
        !gen_copy[0].gen_crypto.dut.extract.key && !gen_copy[0].gen_crypto.dut.extract.dest.split &&
        gen_copy[0].gen_crypto.dut.bypass_q[1][0][4];
    // Witness a differing GHASH/GMUL raw VRF operand on the upper 128-bit half
    // (low half at VLEN=128) with a shared odd/nonzero H multiplier and equal
    // vs1 (bijection in GF(2^128), guaranteeing distinct gr outputs without
    // referencing byp_data or the arithmetic feedback loop) forwarded at S=4
    // to a non-GHASH consumer.
    logic prod_ghash_diff_d, prod_ghash_diff_q, s4_hi_active;
    wire prod_no_byp = (gen_copy[0].gen_crypto.dut.bypass_q[1] == '0) &&
        (gen_copy[1].gen_crypto.dut.bypass_q[1] == '0) &&
        (gen_copy[0].gen_crypto.dut.bypass_hi_q[1] == '0) &&
        (gen_copy[1].gen_crypto.dut.bypass_hi_q[1] == '0);
    if (VLEN == 128) begin : gen_ghash_s4_128
      assign prod_ghash_diff_d = gen_copy[0].gen_crypto.dut.ghash_launch &&
          gen_copy[0].gen_crypto.dut.extract.first && prod_no_byp &&
          (operand_data[0][0][127:0] == operand_data[1][0][127:0]) &&
          operand_data[0][0][0] &&
          (operand_data[0][1][127:0] == operand_data[1][1][127:0]) &&
          (operand_data[0][2][127:0] != operand_data[1][2][127:0]);
      assign s4_hi_active = 1'b1;
    end else begin : gen_ghash_s4_wide
      assign prod_ghash_diff_d = gen_copy[0].gen_crypto.dut.ghash_launch &&
          gen_copy[0].gen_crypto.dut.extract.first &&
          gen_copy[0].gen_crypto.dut.active[2] && prod_no_byp &&
          (operand_data[0][0][255:128] == operand_data[1][0][255:128]) &&
          operand_data[0][0][128] &&
          (operand_data[0][1][255:128] == operand_data[1][1][255:128]) &&
          (operand_data[0][2][255:128] != operand_data[1][2][255:128]);
      assign s4_hi_active = gen_copy[0].gen_crypto.dut.bypass_hi_q[1][0][4] &&
          gen_copy[0].gen_crypto.dut.active[2];
    end
    wire bypassed_ghash_s4 = bypassed_aes_s4 && prod_is_ghash && prod_ghash_diff_q &&
        !gen_copy[0].gen_crypto.dut.extract.dest.carry &&
        !gen_copy[0].gen_crypto.dut.extract.dest.wide &&
        !gen_copy[0].gen_crypto.dut.extract.ghash &&
        gen_copy[0].gen_crypto.dut.gv && s4_hi_active;
    wire bypassed_sha_s4 = bypassed_aes_s4 && gen_copy[0].gen_crypto.dut.sv &&
        gen_copy[0].gen_crypto.dut.sha_launch && s4_hi_active && different;
    wire bypassed_split = !rst && replacement_q[2] && we[0] &&
        gen_copy[0].gen_crypto.dut.extract.first && gen_copy[0].gen_crypto.dut.extract.dest.split &&
        gen_copy[0].gen_crypto.dut.bypass_q[1][0][2];

    always_ff @(posedge i_clk) begin
      // The first request follows acceptance by one clock. Two registered
      // read stages take it to extraction, where a zero start selects group 0.
      if (rst) begin
        first_producer_q <= 1'b0;
        prod_ghash_diff_q <= 1'b0;
        replacement_q <= '0;
      end else begin
        if (valid && idle[0]) begin
          first_producer_q  <= !issued;
          prod_ghash_diff_q <= 1'b0;
        end else if (first_producer_q && prod_ghash_diff_d) begin
          prod_ghash_diff_q <= 1'b1;
        end
        replacement_q <= {replacement_q[1:0], replacement};
      end
      // The registered launch confirms the group that consumed the operand.
      if (started && !rst) begin
        stream_bypass :
        cover (crypto_launch && $past(
            bypassed_vs2 &&
            !gen_copy[0].gen_crypto.dut.extract.dest.carry &&
            !gen_copy[0].gen_crypto.dut.extract.dest.wide
        ));
        stream_bypass_aes_s2 :
        cover (crypto_launch && $past(
            replacement_q[2] && gen_copy[0].gen_crypto.dut.aes_launch &&
            gen_copy[0].gen_crypto.dut.aes_ready && gen_copy[0].gen_crypto.dut.extract.first &&
            !gen_copy[0].gen_crypto.dut.extract.key &&
            gen_copy[0].gen_crypto.dut.aes_now_q[1][0][0] &&
            gen_copy[0].gen_crypto.dut.select_q[0][0][7]
        ));
        stream_bypass_aes_s4 :
        cover (crypto_launch && $past(
            bypassed_aes_s4 &&
            !gen_copy[0].gen_crypto.dut.extract.dest.carry &&
            !gen_copy[0].gen_crypto.dut.extract.dest.wide
        ));
        stream_bypass_ghash_s4 : cover (crypto_launch && $past(bypassed_ghash_s4));
        stream_bypass_sha_s4 : cover (crypto_launch && $past(bypassed_sha_s4));
        stream_bypass_carry :
        cover (crypto_launch && $past(
            bypassed_vs2 && gen_copy[0].gen_crypto.dut.extract.dest.carry
        ));
        if (VLEN > 128) begin
          stream_bypass_wide :
          cover (crypto_launch && $past(
              bypassed_vs2 && gen_copy[0].gen_crypto.dut.extract.dest.wide
          ));
        end else begin
          stream_bypass_split :
          cover (gen_copy[0].gen_crypto.dut.read_valid_q[1] && bypassed_split);
        end
      end
    end
  end
  always_comb begin
    if (!started) assume (rst);
    // Choose the specified integer subset. Width/length controls are otherwise
    // unrestricted, so the proof also includes empty bodies and fractional LMUL.
    if (KIND == 0) begin
      assume (riscv_pkg::vector_int_exec_ok(insn));
      assume (extra_mul_op || (iv && (f6 inside {6'h0c,6'h0e,6'h0f,6'h10,6'h11,6'h12,6'h13})) ||
          (mv && (f6 inside {6'h0e,6'h0f,6'h10,6'h12,6'h18,6'h19,6'h1a,6'h1b,
                             6'h1c,6'h1d,6'h1e,6'h1f,6'h24,6'h25,6'h26,6'h27,
                             6'h29,6'h2b,6'h2d,6'h2f,6'h38,6'h3a,6'h3b,6'h3c,
                             6'h3d,6'h3e,6'h3f})));
    end else if (KIND == 1)
      assume (riscv_pkg::vector_crypto_ok(insn));
      else begin
        assume (insn[6:0] == 7'h57 && insn[14:12] == 5);
        assume (f6 == 6'h0e || f6 == 6'h0f);
        // The FP executor accepts an instruction only while ready; o_idle
        // equals o_ready for FP slides, which never overlap.
        if (started && !rst && valid) assume (idle[0]);
      end
    operand_data = data;
    scalar_data  = scalar;
    if (scalar_control) scalar_data[1] = scalar[0];
    if (gather_vector) operand_data[1][1] = data[0][1];
    // Even an all-masked extension reserves the same write slots.
    if (!carry_data && !extend_data && !product_mask) operand_data[1][3] = data[0][3];
  end
  for (genvar c = 0; c < 2; c++) begin : gen_copy
    if (KIND == 0) begin : gen_int
      vec_int_exec #(
          .VLEN(VLEN),
          .STREAM_ISSUE(1'b1)
      ) dut (
          .i_clk(i_clk),
          .i_rst(rst),
          .i_valid((valid && idle[0]) || int_replace),
          .i_pair_yield(pair_yield),
          .i_pair_grant(pair_grant),
          .i_insn(insn),
          .i_sew(sew),
          .i_lmul(lmul),
          .i_vl(vl),
          .i_vstart(vstart),
          .i_scalar(scalar_data[c]),
          .i_vxrm(vxrm),
          .o_stream_ready(stream_ready[c]),
          .o_final_read(final_read[c]),
          .o_finishing(finishing[c]),
          .o_rd_slot_next(slot_next[c]),
          .o_idle(idle[c]),
          .o_sat(),
          .o_raddr(raddr[c]),
          .i_rdata(operand_data[c]),
          .o_we(we[c]),
          .o_waddr(waddr[c]),
          .o_wdata(),
          .o_wbe()
      );
    end else if (KIND == 1) begin : gen_crypto
      vec_crypto_exec #(
          .VLEN(VLEN),
          .VRF_REG_DATA(REG_DATA)
      ) dut (
          .i_clk(i_clk),
          .i_rst(rst),
          .i_valid(valid),
          .i_insn(insn),
          .i_sew(sew),
          .i_vl(vl),
          .i_vstart(vstart),
          .i_scalar(scalar_data[c]),
          .o_stream_ready(),
          .o_final_read(),
          .o_idle(idle[c]),
          .o_raddr(raddr[c]),
          .i_rdata(operand_data[c]),
          .o_we(we[c]),
          .o_waddr(waddr[c]),
          .o_wdata(),
          .o_wbe()
      );
    end else begin : gen_fp_slide
      vec_fp_exec #(
          .VLEN(VLEN),
          .LANES(FP_LANES),
          .DOT_PAIR(VLEN >= 256),
          .FP_ROLLING(VLEN >= 256 && vec_pkg::FpRolling),
          .EXTERNAL_READ_MUX(1'b1),
          .PREDECODED_OVERLAP(1'b1),
          .REGISTERED_HAZARD(1'b1),
          .VRF_REG_DATA(REG_DATA)
      ) dut (
          .i_clk(i_clk),
          .i_rst(rst),
          .i_valid(valid),
          .i_insn(insn),
          .i_sew(sew),
          .i_vl(vl),
          .i_vstart(vstart),
          .i_scalar(scalar_data[c]),
          .i_frm(3'b0),
          .i_rw_mask(rw_mask),
          .i_wr_mask(wr_mask),
          .i_prepare(fp_prepare && !idle[0]),
          .i_selected_addr(selected_addr),
          .i_selected_fp(selected_fp),
          .o_ready(),
          .o_wr_mask(),
          .o_rw_mask(),
          .o_idle(idle[c]),
          .o_flags_valid(),
          .o_flags(),
          .o_raddr(raddr[c]),
          .i_rdata(operand_data[c]),
          .o_we(we[c]),
          .o_waddr(waddr[c]),
          .o_wdata(),
          .o_wbe()
      );
    end
  end
  // Proved control-state relations expose the induction argument. Data
  // results are free. Compare write enables at the public predicates.
  // Preserve the layout of long hierarchical assertion expressions.
  // verilog_format: off
  if (KIND == 0) begin : gen_relation_0
    // Short packed beats and their last tags. A last beat leaves
    // no younger work when ownership returns to the issue port.
    wire [5:0] busy = {gen_copy[0].gen_int.dut.fx_valid_q,
        gen_copy[0].gen_int.dut.fx_pipe_q[4:0]};
    wire [1:0][5:0] last;
    wire [6:0] live_tag = gen_copy[0].gen_int.dut.gm_valid_q | {4'b0, busy[4:2]};
    // The first packed read snapshots v0. A mask used as a carry is
    // operand data (vm high in the feed). Only an unequal execution
    // predicate can waive the additional byte-enable comparison.
    wire r1_live = busy[0] || gen_copy[0].gen_int.dut.gm_read_q[0];
    wire ex_live = busy[1] || gen_copy[0].gen_int.dut.gm_read_q[1];
    wire r1_first = r1_live && gen_copy[0].gen_int.dut.r1_q.first;
    wire ex_first = ex_live && gen_copy[0].gen_int.dut.ex_q.first;
    wire saved_equal = gen_copy[0].gen_int.dut.mask0_q == gen_copy[1].gen_int.dut.mask0_q;
    wire ex_pred = ex_first ? !gen_copy[0].gen_int.dut.ex_q.vm : saved_equal;
    wire r1_pred = r1_first ? !gen_copy[0].gen_int.dut.r1_q.vm : ex_pred;
    // A nonzero vstart may skip beats. The first element of each
    // read still starts at a multiple of the packed beat size.
    function automatic logic aligned(input logic [15:0] base, input logic [1:0] sew,
                                      input logic wide);
      logic [15:0] count;
      count = 16'(8 * MulLanes) >> ({1'b0, sew} + 3'(wide));
      return (base & (count - 1'b1)) == 0;
    endfunction
    // Track the mask role from the accepted instruction, including an
    // older product still reading as the next instruction takes over.
    logic [1:0] predicate_pipe;
    logic same_predicates;
    always_ff @(posedge i_clk) begin
      predicate_pipe <= {predicate_pipe[0], !running_insn[25] && !carry_data};
      if (rst) same_predicates <= 1'b1;
      else if (ex_first && predicate_pipe[1] &&
               operand_data[0][3] != operand_data[1][3])
        same_predicates <= 1'b0;
    end
    for (genvar c = 0; c < 2; c++) begin : gen_packed
      assign last[c] = {gen_copy[c].gen_int.dut.fx_last_q,
          gen_copy[c].gen_int.dut.fx_last_pipe_q[2:0],
          gen_copy[c].gen_int.dut.ex_q.last, gen_copy[c].gen_int.dut.r1_q.last};
    end
    // A paired read can hide the last-beat flag for a cycle. Prove its
    // value in each copy even while the multiply stream is paused.
    for (genvar c = 0; c < 2; c++) begin : gen_last_read
      always_comb begin
        if (started && !rst && gen_copy[c].gen_int.dut.state == 6'd24)
          assert (gen_copy[c].gen_int.dut.stream_last_q ==
              (gen_copy[c].gen_int.dut.rd_beat_q == gen_copy[c].gen_int.dut.rd_last_q));
      end
    end
    always_comb begin
      if (started && !rst) begin
        // An accepted instruction initializes all four read selectors.
        // The last product can still be writing after that handoff.
        if (issued) assert (raddr[0] == raddr[1]);
        if (we[0]) assert (waddr[0] == waddr[1]);
        assert (gen_copy[0].gen_int.dut.o_pmu_iter == gen_copy[1].gen_int.dut.o_pmu_iter);
        assert (slot_next[0] == slot_next[1]);
        assert (final_read[0] == final_read[1]);
        assert (stream_ready[0] == stream_ready[1]);
        assert (finishing[0] == finishing[1]);
        assert (gen_copy[0].gen_int.dut.accept == gen_copy[1].gen_int.dut.accept);
        assert (gen_copy[0].gen_int.dut.rd_mul == gen_copy[1].gen_int.dut.rd_mul);
        assert (gen_copy[0].gen_int.dut.pipe_write == gen_copy[1].gen_int.dut.pipe_write);
        assert (gen_copy[0].gen_int.dut.state == gen_copy[1].gen_int.dut.state);
        // Equal idle bits alone would let both copies accept in a busy
        // state during induction. Prove each registered decode as well.
        assert (idle[0] == (gen_copy[0].gen_int.dut.state == 0 && !we[0]));
        assert (idle[1] == (gen_copy[1].gen_int.dut.state == 0 && !we[1]));
        if (!issued)
          assert (gen_copy[0].gen_int.dut.state == 0 && gen_copy[1].gen_int.dut.state == 0);
        assert (gen_copy[0].gen_int.dut.mul_lane_ovalid == gen_copy[1].gen_int.dut.mul_lane_ovalid);
        assert (gen_copy[0].gen_int.dut.mask_valid == gen_copy[1].gen_int.dut.mask_valid);
        assert (gen_copy[0].gen_int.dut.div_valid == gen_copy[1].gen_int.dut.div_valid);
        assert (gen_copy[0].gen_int.dut.fx_pipe_q == gen_copy[1].gen_int.dut.fx_pipe_q);
        assert (gen_copy[0].gen_int.dut.fx_valid_q == gen_copy[1].gen_int.dut.fx_valid_q);
        assert (gen_copy[0].gen_int.dut.fx_read == gen_copy[1].gen_int.dut.fx_read);
        assert (gen_copy[0].gen_int.dut.fx_pipe_q[8:5] == 0);
        if (|busy) assert (gen_copy[0].gen_int.dut.state inside {37, 38});
        assert ((last[0] & busy) == (last[1] & busy));
        for (int k = 0; k < 6; k++)
          if (busy[k] && last[0][k]) begin
            assert (gen_copy[0].gen_int.dut.state == 38);
            assert ((busy & ((6'd1 << k) - 1)) == 0);
          end
        if (gen_copy[0].gen_int.dut.state inside {37, 38}) begin
          assert (carry_data || extend_data);
          assert (gen_copy[0].gen_int.dut.rd_beat_q == gen_copy[1].gen_int.dut.rd_beat_q);
          assert (gen_copy[0].gen_int.dut.rd_last_q == gen_copy[1].gen_int.dut.rd_last_q);
        end
        // The packed pipe borrows the first three product tags. Track
        // the destination and position through each active stage.
        if (gen_copy[0].gen_int.dut.state == 1)
          assert (gen_copy[0].gen_int.dut.rd_first_q);
        if (r1_live) begin
          assert (aligned(gen_copy[0].gen_int.dut.r1_q.base, gen_copy[0].gen_int.dut.r1_q.sew,
                          gen_copy[0].gen_int.dut.r1_q.wide));
          assert (gen_copy[0].gen_int.dut.r1_q.vm == !predicate_pipe[0]);
          assert (gen_copy[0].gen_int.dut.r1_q.first == gen_copy[1].gen_int.dut.r1_q.first);
          assert (gen_copy[0].gen_int.dut.r1_q.vm == gen_copy[1].gen_int.dut.r1_q.vm);
          assert (gen_copy[0].gen_int.dut.r1_q.sew == gen_copy[1].gen_int.dut.r1_q.sew);
          assert (gen_copy[0].gen_int.dut.r1_q.wide == gen_copy[1].gen_int.dut.r1_q.wide);
          assert (gen_copy[0].gen_int.dut.r1_q.vl == gen_copy[1].gen_int.dut.r1_q.vl);
          assert (gen_copy[0].gen_int.dut.r1_q.start == gen_copy[1].gen_int.dut.r1_q.start);
          assert (gen_copy[0].gen_int.dut.r1_q.base == gen_copy[1].gen_int.dut.r1_q.base);
          assert (gen_copy[0].gen_int.dut.r1_q.vd == gen_copy[1].gen_int.dut.r1_q.vd);
          assert (gen_copy[0].gen_int.dut.r1_q.lane == gen_copy[1].gen_int.dut.r1_q.lane);
          assert (gen_copy[0].gen_int.dut.r1_q.mul_op[3] == gen_copy[1].gen_int.dut.r1_q.mul_op[3]);
          assert (gen_copy[0].gen_int.dut.r1_q.mac == gen_copy[1].gen_int.dut.r1_q.mac);
          assert (gen_copy[0].gen_int.dut.r1_q.swap_ac == gen_copy[1].gen_int.dut.r1_q.swap_ac);
        end
        if (ex_live) begin
          assert (aligned(gen_copy[0].gen_int.dut.ex_q.base, gen_copy[0].gen_int.dut.ex_q.sew,
                          gen_copy[0].gen_int.dut.ex_q.wide));
          assert (gen_copy[0].gen_int.dut.ex_q.vm == !predicate_pipe[1]);
          assert (gen_copy[0].gen_int.dut.ex_q.first == gen_copy[1].gen_int.dut.ex_q.first);
          assert (gen_copy[0].gen_int.dut.ex_q.vm == gen_copy[1].gen_int.dut.ex_q.vm);
          assert (gen_copy[0].gen_int.dut.ex_q.sew == gen_copy[1].gen_int.dut.ex_q.sew);
          assert (gen_copy[0].gen_int.dut.ex_q.wide == gen_copy[1].gen_int.dut.ex_q.wide);
          assert (gen_copy[0].gen_int.dut.ex_q.vl == gen_copy[1].gen_int.dut.ex_q.vl);
          assert (gen_copy[0].gen_int.dut.ex_q.start == gen_copy[1].gen_int.dut.ex_q.start);
          assert (gen_copy[0].gen_int.dut.ex_q.base == gen_copy[1].gen_int.dut.ex_q.base);
          assert (gen_copy[0].gen_int.dut.ex_q.vd == gen_copy[1].gen_int.dut.ex_q.vd);
          assert (gen_copy[0].gen_int.dut.ex_q.lane == gen_copy[1].gen_int.dut.ex_q.lane);
          assert (gen_copy[0].gen_int.dut.ex_q.mul_op[3] == gen_copy[1].gen_int.dut.ex_q.mul_op[3]);
          assert (gen_copy[0].gen_int.dut.ex_q.mac == gen_copy[1].gen_int.dut.ex_q.mac);
          assert (gen_copy[0].gen_int.dut.ex_q.swap_ac == gen_copy[1].gen_int.dut.ex_q.swap_ac);
        end
        for (int k = 0; k < $bits(live_tag); k++)
          if (live_tag[k])
            assert (gen_copy[0].gen_int.dut.gm_tag_q[k] == gen_copy[1].gen_int.dut.gm_tag_q[k]);
        if (busy[5]) begin
          assert (gen_copy[0].gen_int.dut.fx_vd_q == gen_copy[1].gen_int.dut.fx_vd_q);
          assert (gen_copy[0].gen_int.dut.fx_upper_q == gen_copy[1].gen_int.dut.fx_upper_q);
        end
        if (carry_data) begin
          if (busy[0]) assert (gen_copy[0].gen_int.dut.r1_q.vm);
          if (busy[1]) assert (gen_copy[0].gen_int.dut.ex_q.vm);
          if (busy[2]) assert (gen_copy[0].gen_int.dut.act_q == gen_copy[1].gen_int.dut.act_q);
          if (busy[3]) assert (gen_copy[0].gen_int.dut.be_q[1] == gen_copy[1].gen_int.dut.be_q[1]);
          if (busy[4]) assert (gen_copy[0].gen_int.dut.be_q[2] == gen_copy[1].gen_int.dut.be_q[2]);
          if (busy[5]) assert (gen_copy[0].gen_int.dut.fx_be_q == gen_copy[1].gen_int.dut.fx_be_q);
        end
        if (same_predicates) begin
          // Useful-beat events can depend on the execution predicate.
          // A carry mask remains data on its path to the counters.
          assert (gen_copy[0].gen_int.dut.o_pmu_integer == gen_copy[1].gen_int.dut.o_pmu_integer);
          assert (gen_copy[0].gen_int.dut.o_pmu_mul == gen_copy[1].gen_int.dut.o_pmu_mul);
          assert (gen_copy[0].gen_int.dut.o_pmu_dot == gen_copy[1].gen_int.dut.o_pmu_dot);
          // Until the first response, the saved predicate can be stale.
          // A younger read must see that response or the saved word.
          if (ex_live && !gen_copy[0].gen_int.dut.ex_q.first &&
              !gen_copy[0].gen_int.dut.ex_q.vm) assert (saved_equal);
          if (r1_live && !r1_first && !gen_copy[0].gen_int.dut.r1_q.vm)
            assert (ex_pred);
          if (gen_copy[0].gen_int.dut.state inside {24,37} &&
              !gen_copy[0].gen_int.dut.rd_first_q && !gen_copy[0].gen_int.dut.rd.vm)
            assert (r1_pred);
          if (live_tag[0]) assert (gen_copy[0].gen_int.dut.act_q == gen_copy[1].gen_int.dut.act_q);
          for (int k = 1; k < $bits(live_tag); k++)
            if (live_tag[k])
              assert (gen_copy[0].gen_int.dut.be_q[k] == gen_copy[1].gen_int.dut.be_q[k]);
          if (busy[5]) assert (gen_copy[0].gen_int.dut.fx_be_q == gen_copy[1].gen_int.dut.fx_be_q);
          if (we[0]) assert (gen_copy[0].gen_int.dut.o_wbe == gen_copy[1].gen_int.dut.o_wbe);
        end
        // A carry-mask write collects selected bytes until the last
        // return. The first beat clears the old byte enables.
        if (gen_copy[0].gen_int.dut.state inside {37,38}) begin
          if (gen_copy[0].gen_int.dut.rd_first_q) assert (busy == 0);
          if (busy[0] && r1_first) assert (busy[5:1] == 0);
          if (busy[1] && ex_first) assert (busy[5:2] == 0);
          if (gen_copy[0].gen_int.dut.state == 38)
            assert (!gen_copy[0].gen_int.dut.rd_first_q);
          if (gen_copy[0].gen_int.dut.carry_mask && same_predicates) begin
            if (busy[2]) begin
              assert (gen_copy[0].gen_int.dut.cm_group_q == gen_copy[1].gen_int.dut.cm_group_q);
              assert (gen_copy[0].gen_int.dut.cm_low_q == gen_copy[1].gen_int.dut.cm_low_q);
            end
            if (busy[3]) begin
              assert (gen_copy[0].gen_int.dut.cm_group_ex_q ==
                      gen_copy[1].gen_int.dut.cm_group_ex_q);
              assert (gen_copy[0].gen_int.dut.cm_select_q == gen_copy[1].gen_int.dut.cm_select_q);
            end
            if (!gen_copy[0].gen_int.dut.rd_first_q &&
                !(busy[0] && r1_first) && !(busy[1] && ex_first))
              assert (gen_copy[0].gen_int.dut.cm_be_q == gen_copy[1].gen_int.dut.cm_be_q);
          end
        end
        assert (gen_copy[0].gen_int.dut.u_mask.s0_valid == gen_copy[1].gen_int.dut.u_mask.s0_valid);
        assert (gen_copy[0].gen_int.dut.u_mask.s1_valid == gen_copy[1].gen_int.dut.u_mask.s1_valid);
        assert (gen_copy[0].gen_int.dut.u_mul.s0_valid == gen_copy[1].gen_int.dut.u_mul.s0_valid);
        assert (gen_copy[0].gen_int.dut.u_mul.sa_valid == gen_copy[1].gen_int.dut.u_mul.sa_valid);
        assert (gen_copy[0].gen_int.dut.u_mul.s2_valid == gen_copy[1].gen_int.dut.u_mul.s2_valid);
        assert (gen_copy[0].gen_int.dut.u_mul.pv[0] == gen_copy[1].gen_int.dut.u_mul.pv[0]);
        assert (gen_copy[0].gen_int.dut.u_mul.pv[1] == gen_copy[1].gen_int.dut.u_mul.pv[1]);
        assert (gen_copy[0].gen_int.dut.u_mul.pv[2] == gen_copy[1].gen_int.dut.u_mul.pv[2]);
        assert (gen_copy[0].gen_int.dut.byp_valid_q == gen_copy[1].gen_int.dut.byp_valid_q);
        // Each of the ten recent product slots carries a destination
        // and byte enables for forwarding old accumulator values.
        for (int k = 0; k < 10; k++) begin
          if (gen_copy[0].gen_int.dut.byp_valid_q[k]) begin
            assert (gen_copy[0].gen_int.dut.byp_vd_q[k] == gen_copy[1].gen_int.dut.byp_vd_q[k]);
            if (same_predicates)
              assert (gen_copy[0].gen_int.dut.byp_be_q[k] == gen_copy[1].gen_int.dut.byp_be_q[k]);
          end
        end
        assert (!gen_copy[0].gen_int.dut.u_div.busy_q && !gen_copy[1].gen_int.dut.u_div.busy_q);
        // The read and return tags advance independently of operand data.
        assert (gen_copy[0].gen_int.dut.gm_read_q == gen_copy[1].gen_int.dut.gm_read_q);
        // Widening uses half the multiplier lanes. The first read
        // captures the predicate. Pair both controls through the two
        // read stages so the induction does not need a pipeline fill.
        if (issued)
          assert (gen_copy[0].gen_int.dut.rd_first_q == gen_copy[1].gen_int.dut.rd_first_q);
        assert (gen_copy[0].gen_int.dut.gm_valid_q == gen_copy[1].gen_int.dut.gm_valid_q);
        assert (gen_copy[0].gen_int.dut.final_read_q == gen_copy[1].gen_int.dut.final_read_q);
        assert (!gen_copy[0].gen_int.dut.red_read_q && !gen_copy[1].gen_int.dut.red_read_q);
        assert (!gen_copy[0].gen_int.dut.red_last_sr_q && !gen_copy[1].gen_int.dut.red_last_sr_q);
        assert (gen_copy[0].gen_int.dut.state <= 3 ||
            gen_copy[0].gen_int.dut.state inside {[22:25]} ||
            gen_copy[0].gen_int.dut.state inside {29, 37, 38});
        if (gen_copy[0].gen_int.dut.state == 5'd22)
          assert (gen_copy[0].gen_int.dut.slide_op);
        if (gen_copy[0].gen_int.dut.state == 5'd23)
          assert (gen_copy[0].gen_int.dut.gather_op);
        if (gen_copy[0].gen_int.dut.state inside {5'd24, 5'd25})
          assert (gen_copy[0].gen_int.dut.grp_mul_op);
        // Inserts leave PRE directly. Of the covered instructions only
        // mask logic enters PRE_RD, SNAP or the mask write state.
        if (gen_copy[0].gen_int.dut.state inside {2, 3, 29})
          assert (gen_copy[0].gen_int.dut.mask_logic);
        if (issued) begin
          assert (gen_copy[0].gen_int.dut.insn_q == gen_copy[1].gen_int.dut.insn_q);
          assert (gen_copy[0].gen_int.dut.sew_q == gen_copy[1].gen_int.dut.sew_q);
          assert (gen_copy[0].gen_int.dut.vl_q == gen_copy[1].gen_int.dut.vl_q);
          assert (gen_copy[0].gen_int.dut.do_insert == gen_copy[1].gen_int.dut.do_insert);
          assert (gen_copy[0].gen_int.dut.insn_q == running_insn);
          assert (
              (gen_copy[0].gen_int.dut.fx_op == (carry_data || extend_data))
              && !gen_copy[0].gen_int.dut.divide_op
              && !gen_copy[0].gen_int.dut.compress
              && !gen_copy[0].gen_int.dut.reduce_op
              && (!gen_copy[0].gen_int.dut.fractional ||
                  (MulLanes == 8 && gen_copy[0].gen_int.dut.grp_mul_op))
              && !gen_copy[0].gen_int.dut.mask_unit_op
          );
          assert (riscv_pkg::vector_int_exec_ok(running_insn));
          // Product predicates may differ. Prove they never reach a
          // serial state whose progress requires equal mask snapshots.
          if (product_mask) begin
            assert (gen_copy[0].gen_int.dut.grp_mul_op);
            assert (gen_copy[0].gen_int.dut.state inside {6'd0, 6'd1, 6'd24, 6'd25});
          end
          assert (gen_copy[0].gen_int.dut.lmul_q == gen_copy[1].gen_int.dut.lmul_q);
          assert (gen_copy[0].gen_int.dut.vstart_q == gen_copy[1].gen_int.dut.vstart_q);
          assert (gen_copy[0].gen_int.dut.vlmax_q == gen_copy[1].gen_int.dut.vlmax_q);
          if (gen_copy[0].gen_int.dut.state == 5'd22) begin
            assert (gen_copy[0].gen_int.dut.sl_iss_q == gen_copy[1].gen_int.dut.sl_iss_q);
            assert (gen_copy[0].gen_int.dut.sl_cap_v0_q == gen_copy[1].gen_int.dut.sl_cap_v0_q);
            assert (gen_copy[0].gen_int.dut.sl_rd_v_q == gen_copy[1].gen_int.dut.sl_rd_v_q);
            assert (gen_copy[0].gen_int.dut.sl_s1_v_q == gen_copy[1].gen_int.dut.sl_s1_v_q);
            assert (gen_copy[0].gen_int.dut.sl_done_q == gen_copy[1].gen_int.dut.sl_done_q);
            assert (gen_copy[0].gen_int.dut.sl_up_q == gen_copy[1].gen_int.dut.sl_up_q);
            assert (gen_copy[0].gen_int.dut.sl_1_q == gen_copy[1].gen_int.dut.sl_1_q);
            assert (gen_copy[0].gen_int.dut.sl_off_oob_q == gen_copy[1].gen_int.dut.sl_off_oob_q);
            assert (gen_copy[0].gen_int.dut.sl_first_g_q == gen_copy[1].gen_int.dut.sl_first_g_q);
            assert (gen_copy[0].gen_int.dut.sl_last_g_q == gen_copy[1].gen_int.dut.sl_last_g_q);
            assert (gen_copy[0].gen_int.dut.sl_g_q == gen_copy[1].gen_int.dut.sl_g_q);
            assert (gen_copy[0].gen_int.dut.sl_reg_off_q == gen_copy[1].gen_int.dut.sl_reg_off_q);
            assert (gen_copy[0].gen_int.dut.sl_byte_off_q == gen_copy[1].gen_int.dut.sl_byte_off_q);
            assert (gen_copy[0].gen_int.dut.sl_byte_zero_q ==
                    gen_copy[1].gen_int.dut.sl_byte_zero_q);
            assert (gen_copy[0].gen_int.dut.sl_vstart_blo_q ==
                    gen_copy[1].gen_int.dut.sl_vstart_blo_q);
            assert (gen_copy[0].gen_int.dut.sl_vlm1_bhi_q ==
                    gen_copy[1].gen_int.dut.sl_vlm1_bhi_q);
            if (gen_copy[0].gen_int.dut.sl_rd_v_q[0])
              assert (gen_copy[0].gen_int.dut.sl_r1_g_q == gen_copy[1].gen_int.dut.sl_r1_g_q);
            if (gen_copy[0].gen_int.dut.sl_rd_v_q[1])
              assert (gen_copy[0].gen_int.dut.sl_ex_g_q == gen_copy[1].gen_int.dut.sl_ex_g_q);
            if (gen_copy[0].gen_int.dut.sl_s1_v_q) begin
              assert (gen_copy[0].gen_int.dut.sl_s1_g_q == gen_copy[1].gen_int.dut.sl_s1_g_q);
              assert (gen_copy[0].gen_int.dut.sl_s1_wbe_q == gen_copy[1].gen_int.dut.sl_s1_wbe_q);
            end
            if (gen_copy[0].gen_int.dut.sl_cap_v0_q)
              assert (!gen_copy[0].gen_int.dut.sl_rd_v_q[1] &&
                      !gen_copy[0].gen_int.dut.sl_s1_v_q &&
                      !gen_copy[0].gen_int.dut.sl_done_q);
            else
              assert (gen_copy[0].gen_int.dut.mask0_q == gen_copy[1].gen_int.dut.mask0_q);
          end
          if (gen_copy[0].gen_int.dut.state == 5'd23) begin
            assert (gen_copy[0].gen_int.dut.ga_sc_q == !gather_vector);
            assert (gen_copy[0].gen_int.dut.ga_bw_q == gen_copy[1].gen_int.dut.ga_bw_q);
            assert (gen_copy[0].gen_int.dut.ga_sc_q == gen_copy[1].gen_int.dut.ga_sc_q);
            assert (gen_copy[0].gen_int.dut.ga_single_q == gen_copy[1].gen_int.dut.ga_single_q);
            assert (gen_copy[0].gen_int.dut.ga_iss_q == gen_copy[1].gen_int.dut.ga_iss_q);
            assert (gen_copy[0].gen_int.dut.ga_cap_q == gen_copy[1].gen_int.dut.ga_cap_q);
            assert (gen_copy[0].gen_int.dut.ga_r1_v_q == gen_copy[1].gen_int.dut.ga_r1_v_q);
            assert (gen_copy[0].gen_int.dut.ga_ex_v_q == gen_copy[1].gen_int.dut.ga_ex_v_q);
            assert (gen_copy[0].gen_int.dut.ga_g3_v_q == gen_copy[1].gen_int.dut.ga_g3_v_q);
            assert (gen_copy[0].gen_int.dut.ga_g4_v_q == gen_copy[1].gen_int.dut.ga_g4_v_q);
            assert (gen_copy[0].gen_int.dut.ga_g5_v_q == gen_copy[1].gen_int.dut.ga_g5_v_q);
            assert (gen_copy[0].gen_int.dut.ga_done_q == gen_copy[1].gen_int.dut.ga_done_q);
            assert (gen_copy[0].gen_int.dut.ga_sc_phase_q == gen_copy[1].gen_int.dut.ga_sc_phase_q);
            if (gen_copy[0].gen_int.dut.ga_sc_q) begin
              assert (gen_copy[0].gen_int.dut.sl_first_g_q == gen_copy[1].gen_int.dut.sl_first_g_q);
              assert (gen_copy[0].gen_int.dut.sl_last_g_q == gen_copy[1].gen_int.dut.sl_last_g_q);
              assert (gen_copy[0].gen_int.dut.sl_ex_g_q == gen_copy[1].gen_int.dut.sl_ex_g_q);
              assert (gen_copy[0].gen_int.dut.sl_vstart_blo_q ==
                      gen_copy[1].gen_int.dut.sl_vstart_blo_q);
              assert (gen_copy[0].gen_int.dut.sl_vlm1_bhi_q ==
                      gen_copy[1].gen_int.dut.sl_vlm1_bhi_q);
              if (gen_copy[0].gen_int.dut.ga_sc_phase_q >= 2'd2)
                assert (gen_copy[0].gen_int.dut.mask0_q == gen_copy[1].gen_int.dut.mask0_q);
            end else begin
              assert (gen_copy[0].gen_int.dut.perm_idx_q == gen_copy[1].gen_int.dut.perm_idx_q);
              if (gen_copy[0].gen_int.dut.ga_r1_v_q)
                assert (gen_copy[0].gen_int.dut.perm_r1_idx_q ==
                        gen_copy[1].gen_int.dut.perm_r1_idx_q);
              if (gen_copy[0].gen_int.dut.ga_ex_v_q)
                assert (gen_copy[0].gen_int.dut.perm_ex_idx_q ==
                        gen_copy[1].gen_int.dut.perm_ex_idx_q);
              if (gen_copy[0].gen_int.dut.ga_g3_v_q)
                assert (gen_copy[0].gen_int.dut.ga_g3_idx_q == gen_copy[1].gen_int.dut.ga_g3_idx_q);
              if (gen_copy[0].gen_int.dut.ga_g4_v_q)
                assert (gen_copy[0].gen_int.dut.ga_g4_idx_q == gen_copy[1].gen_int.dut.ga_g4_idx_q);
              if (gen_copy[0].gen_int.dut.ga_g5_v_q)
                assert (gen_copy[0].gen_int.dut.ga_g5_idx_q == gen_copy[1].gen_int.dut.ga_g5_idx_q);
              if (gen_copy[0].gen_int.dut.ga_cap_q)
                assert (!gen_copy[0].gen_int.dut.ga_ex_v_q &&
                        !gen_copy[0].gen_int.dut.ga_g3_v_q &&
                        !gen_copy[0].gen_int.dut.ga_g4_v_q &&
                        !gen_copy[0].gen_int.dut.ga_g5_v_q &&
                        !gen_copy[0].gen_int.dut.ga_done_q);
              else
                assert (gen_copy[0].gen_int.dut.mask0_q == gen_copy[1].gen_int.dut.mask0_q);
            end
          end
          // Acceptance initializes the beat index, one edge before
          // preparation installs the limit and any restart offset.
          if (gen_copy[0].gen_int.dut.state == 1)
            assert (gen_copy[0].gen_int.dut.rd_beat_q == 0 &&
                    gen_copy[1].gen_int.dut.rd_beat_q == 0);
          if (gen_copy[0].gen_int.dut.state inside {5'd24, 5'd25}) begin
            assert (gen_copy[0].gen_int.dut.rd_beat_q == gen_copy[1].gen_int.dut.rd_beat_q);
            assert (gen_copy[0].gen_int.dut.rd_last_q == gen_copy[1].gen_int.dut.rd_last_q);
          end
          if (gen_copy[0].gen_int.dut.state == 2 ||
              gen_copy[0].gen_int.dut.state == 3 ||
              gen_copy[0].gen_int.dut.state == 29) begin
            assert (gen_copy[0].gen_int.dut.ml_beat_q == gen_copy[1].gen_int.dut.ml_beat_q);
            assert (
                gen_copy[0].gen_int.dut.ml_first_beat_q
                == gen_copy[1].gen_int.dut.ml_first_beat_q
            );
            assert (
                gen_copy[0].gen_int.dut.ml_last_beat_q
                == gen_copy[1].gen_int.dut.ml_last_beat_q
            );
            assert (gen_copy[0].gen_int.dut.ml_last_bit_q == gen_copy[1].gen_int.dut.ml_last_bit_q);
          end
          if (running_insn[14:12] == 3 || (running_insn[14:12] == 4 &&
              (running_insn[31:26] inside {6'h0c,6'h0e,6'h0f}))) begin
            assert (gen_copy[0].gen_int.dut.scalar_q == gen_copy[1].gen_int.dut.scalar_q);
          end
        end
      end
    end
    for (genvar l = 1; l < MulLanes; l++) begin : gen_mul_rel
      always_comb begin
        if (started && !rst) begin
          assert (gen_copy[0].gen_int.dut.gen_mul[l].u_mul.s0_valid ==
                  gen_copy[1].gen_int.dut.gen_mul[l].u_mul.s0_valid);
          assert (gen_copy[0].gen_int.dut.gen_mul[l].u_mul.sa_valid ==
                  gen_copy[1].gen_int.dut.gen_mul[l].u_mul.sa_valid);
          assert (gen_copy[0].gen_int.dut.gen_mul[l].u_mul.s2_valid ==
                  gen_copy[1].gen_int.dut.gen_mul[l].u_mul.s2_valid);
          assert (gen_copy[0].gen_int.dut.gen_mul[l].u_mul.pv[0] ==
                  gen_copy[1].gen_int.dut.gen_mul[l].u_mul.pv[0]);
          assert (gen_copy[0].gen_int.dut.gen_mul[l].u_mul.pv[1] ==
                  gen_copy[1].gen_int.dut.gen_mul[l].u_mul.pv[1]);
          assert (gen_copy[0].gen_int.dut.gen_mul[l].u_mul.pv[2] ==
                  gen_copy[1].gen_int.dut.gen_mul[l].u_mul.pv[2]);
        end
      end
    end
  end
  if (KIND == 1) begin : gen_relation_1
    always @(posedge i_clk) begin
      if (started && !rst) begin
        assert (gen_copy[0].gen_crypto.dut.o_pmu_crypto == gen_copy[1].gen_crypto.dut.o_pmu_crypto);
        assert (gen_copy[0].gen_crypto.dut.state == gen_copy[1].gen_crypto.dut.state);
        if (!issued)
          assert (gen_copy[0].gen_crypto.dut.state == 0 && gen_copy[1].gen_crypto.dut.state == 0);
        assert (
            gen_copy[0].gen_crypto.dut.u_aes.s1_valid
            == gen_copy[1].gen_crypto.dut.u_aes.s1_valid
        );
        assert (
            gen_copy[0].gen_crypto.dut.aes_ready
            == gen_copy[1].gen_crypto.dut.aes_ready
        );
        assert (
            gen_copy[0].gen_crypto.dut.u_sha.s0_valid
            == gen_copy[1].gen_crypto.dut.u_sha.s0_valid
        );
        assert (
            gen_copy[0].gen_crypto.dut.u_sha.s1_valid
            == gen_copy[1].gen_crypto.dut.u_sha.s1_valid
        );
        assert (
            gen_copy[0].gen_crypto.dut.u_sha.s2_valid
            == gen_copy[1].gen_crypto.dut.u_sha.s2_valid
        );
        assert (
            gen_copy[0].gen_crypto.dut.u_sha.s3_valid
            == gen_copy[1].gen_crypto.dut.u_sha.s3_valid
        );
        assert (gen_copy[0].gen_crypto.dut.u_ghash.g_valid_q ==
                gen_copy[1].gen_crypto.dut.u_ghash.g_valid_q);
        assert (gen_copy[0].gen_crypto.dut.u_ghash.c_valid_q ==
                gen_copy[1].gen_crypto.dut.u_ghash.c_valid_q);
        assert (gen_copy[0].gen_crypto.dut.u_ghash.u_ll.s0_valid ==
                gen_copy[1].gen_crypto.dut.u_ghash.u_ll.s0_valid);
        assert (gen_copy[0].gen_crypto.dut.u_ghash.u_ll.s1_valid ==
                gen_copy[1].gen_crypto.dut.u_ghash.u_ll.s1_valid);
        assert (gen_copy[0].gen_crypto.dut.u_ghash.u_ll.o_valid ==
                gen_copy[1].gen_crypto.dut.u_ghash.u_ll.o_valid);
        assert (gen_copy[0].gen_crypto.dut.u_ghash.u_mid.s0_valid ==
                gen_copy[1].gen_crypto.dut.u_ghash.u_mid.s0_valid);
        assert (gen_copy[0].gen_crypto.dut.u_ghash.u_mid.s1_valid ==
                gen_copy[1].gen_crypto.dut.u_ghash.u_mid.s1_valid);
        assert (gen_copy[0].gen_crypto.dut.u_ghash.u_mid.o_valid ==
                gen_copy[1].gen_crypto.dut.u_ghash.u_mid.o_valid);
        assert (!(gen_copy[0].gen_crypto.dut.launch &&
                  gen_copy[0].gen_crypto.dut.extract.ghash &&
                  gen_copy[0].gen_crypto.dut.extract.dest.carry));
        assert ((gen_copy[0].gen_crypto.dut.u_ghash.g_valid_q &
                  gen_copy[0].gen_crypto.dut.u_ghash.c_valid_q) == 0);
        assert (gen_copy[0].gen_crypto.dut.u_ghash.u_ll.s0_valid ==
                (gen_copy[0].gen_crypto.dut.u_ghash.g_valid_q[0] ||
                  gen_copy[0].gen_crypto.dut.u_ghash.c_valid_q[0]));
        assert ((gen_copy[0].gen_crypto.dut.u_ghash.u_ll.s0_valid &&
                  !gen_copy[0].gen_crypto.dut.u_ghash.c_valid_q[0]) ==
                gen_copy[0].gen_crypto.dut.u_ghash.g_valid_q[0]);
        assert (gen_copy[0].gen_crypto.dut.u_ghash.u_ll.s1_valid ==
                (gen_copy[0].gen_crypto.dut.u_ghash.g_valid_q[1] ||
                  gen_copy[0].gen_crypto.dut.u_ghash.c_valid_q[1]));
        assert ((gen_copy[0].gen_crypto.dut.u_ghash.u_ll.s1_valid &&
                  !gen_copy[0].gen_crypto.dut.u_ghash.c_valid_q[1]) ==
                gen_copy[0].gen_crypto.dut.u_ghash.g_valid_q[1]);
        assert (gen_copy[0].gen_crypto.dut.u_ghash.u_ll.o_valid ==
                (gen_copy[0].gen_crypto.dut.u_ghash.g_valid_q[2] ||
                  gen_copy[0].gen_crypto.dut.u_ghash.c_valid_q[2]));
        assert ((gen_copy[0].gen_crypto.dut.u_ghash.u_ll.o_valid &&
                  !gen_copy[0].gen_crypto.dut.u_ghash.c_valid_q[2]) ==
                gen_copy[0].gen_crypto.dut.u_ghash.g_valid_q[2]);
        assert ($onehot0({gen_copy[0].gen_crypto.dut.sv_q, gen_copy[0].gen_crypto.dut.gv_q,
                           gen_copy[0].gen_crypto.dut.aes_valid_q,
                  gen_copy[0].gen_crypto.dut.cv4_q}));
        assert ((gen_copy[0].gen_crypto.dut.sv_q || gen_copy[0].gen_crypto.dut.gv_q ||
                 gen_copy[0].gen_crypto.dut.aes_valid_q ||
                  gen_copy[0].gen_crypto.dut.cv4_q) == gen_copy[0].gen_crypto.dut.valid_q[4]);
        assert (!(gen_copy[1].gen_crypto.dut.launch &&
                  gen_copy[1].gen_crypto.dut.extract.ghash &&
                  gen_copy[1].gen_crypto.dut.extract.dest.carry));
        assert ((gen_copy[1].gen_crypto.dut.u_ghash.g_valid_q &
                  gen_copy[1].gen_crypto.dut.u_ghash.c_valid_q) == 0);
        assert (gen_copy[1].gen_crypto.dut.u_ghash.u_ll.s0_valid ==
                (gen_copy[1].gen_crypto.dut.u_ghash.g_valid_q[0] ||
                  gen_copy[1].gen_crypto.dut.u_ghash.c_valid_q[0]));
        assert ((gen_copy[1].gen_crypto.dut.u_ghash.u_ll.s0_valid &&
                  !gen_copy[1].gen_crypto.dut.u_ghash.c_valid_q[0]) ==
                gen_copy[1].gen_crypto.dut.u_ghash.g_valid_q[0]);
        assert (gen_copy[1].gen_crypto.dut.u_ghash.u_ll.s1_valid ==
                (gen_copy[1].gen_crypto.dut.u_ghash.g_valid_q[1] ||
                  gen_copy[1].gen_crypto.dut.u_ghash.c_valid_q[1]));
        assert ((gen_copy[1].gen_crypto.dut.u_ghash.u_ll.s1_valid &&
                  !gen_copy[1].gen_crypto.dut.u_ghash.c_valid_q[1]) ==
                gen_copy[1].gen_crypto.dut.u_ghash.g_valid_q[1]);
        assert (gen_copy[1].gen_crypto.dut.u_ghash.u_ll.o_valid ==
                (gen_copy[1].gen_crypto.dut.u_ghash.g_valid_q[2] ||
                  gen_copy[1].gen_crypto.dut.u_ghash.c_valid_q[2]));
        assert ((gen_copy[1].gen_crypto.dut.u_ghash.u_ll.o_valid &&
                  !gen_copy[1].gen_crypto.dut.u_ghash.c_valid_q[2]) ==
                gen_copy[1].gen_crypto.dut.u_ghash.g_valid_q[2]);
        assert ($onehot0({gen_copy[1].gen_crypto.dut.sv_q, gen_copy[1].gen_crypto.dut.gv_q,
                           gen_copy[1].gen_crypto.dut.aes_valid_q,
                  gen_copy[1].gen_crypto.dut.cv4_q}));
        assert ((gen_copy[1].gen_crypto.dut.sv_q || gen_copy[1].gen_crypto.dut.gv_q ||
                 gen_copy[1].gen_crypto.dut.aes_valid_q ||
                  gen_copy[1].gen_crypto.dut.cv4_q) == gen_copy[1].gen_crypto.dut.valid_q[4]);
        assert (gen_copy[0].gen_crypto.dut.av == gen_copy[1].gen_crypto.dut.av);
        assert (gen_copy[0].gen_crypto.dut.aes_valid_q == gen_copy[1].gen_crypto.dut.aes_valid_q);
        assert (gen_copy[0].gen_crypto.dut.aes_pipe_q == gen_copy[1].gen_crypto.dut.aes_pipe_q);
        assert (gen_copy[0].gen_crypto.dut.ghash_pipe_q == gen_copy[1].gen_crypto.dut.ghash_pipe_q);
        assert (gen_copy[0].gen_crypto.dut.carry_pipe_q == gen_copy[1].gen_crypto.dut.carry_pipe_q);
        assert (gen_copy[0].gen_crypto.dut.sha_pipe_q == gen_copy[1].gen_crypto.dut.sha_pipe_q);
        assert (gen_copy[0].gen_crypto.dut.sv_q == gen_copy[1].gen_crypto.dut.sv_q);
        assert (gen_copy[0].gen_crypto.dut.sv == gen_copy[1].gen_crypto.dut.sv);
        assert (gen_copy[0].gen_crypto.dut.gv == gen_copy[1].gen_crypto.dut.gv);
        assert (gen_copy[0].gen_crypto.dut.gv_q == gen_copy[1].gen_crypto.dut.gv_q);
        assert (gen_copy[0].gen_crypto.dut.cv == gen_copy[1].gen_crypto.dut.cv);
        assert (gen_copy[0].gen_crypto.dut.cv4_q == gen_copy[1].gen_crypto.dut.cv4_q);
        assert (gen_copy[0].gen_crypto.dut.o_stream_ready ==
                gen_copy[1].gen_crypto.dut.o_stream_ready);
        assert (gen_copy[0].gen_crypto.dut.o_final_read == gen_copy[1].gen_crypto.dut.o_final_read);
        assert (gen_copy[0].gen_crypto.dut.read_valid_q == gen_copy[1].gen_crypto.dut.read_valid_q);
        assert (gen_copy[0].gen_crypto.dut.valid_q == gen_copy[1].gen_crypto.dut.valid_q);
        assert (gen_copy[0].gen_crypto.dut.last_q == gen_copy[1].gen_crypto.dut.last_q);
        assert (gen_copy[0].gen_crypto.dut.write_active_q ==
                gen_copy[1].gen_crypto.dut.write_active_q);
        assert (gen_copy[0].gen_crypto.dut.split_q == gen_copy[1].gen_crypto.dut.split_q);
        if (gen_copy[0].gen_crypto.dut.split_q[0])
          assert (gen_copy[0].gen_crypto.dut.split_addr_q ==
                  gen_copy[1].gen_crypto.dut.split_addr_q);
        if (gen_copy[0].gen_crypto.dut.split_q[1])
          assert (gen_copy[0].gen_crypto.dut.split_delay_addr_q ==
                  gen_copy[1].gen_crypto.dut.split_delay_addr_q);
        if (we[0]) begin
          assert (waddr[0] == waddr[1]);
          assert (gen_copy[0].gen_crypto.dut.o_wbe == gen_copy[1].gen_crypto.dut.o_wbe);
        end
        assert (gen_copy[0].gen_crypto.dut.aes_mid_valid_q ==
                gen_copy[1].gen_crypto.dut.aes_mid_valid_q);
        for (int j = 0; j < (REG_DATA ? 2 : 1); j++) begin
          if (gen_copy[0].gen_crypto.dut.read_valid_q[j]) begin
            assert (gen_copy[0].gen_crypto.dut.bypass_q[j] ==
                    gen_copy[1].gen_crypto.dut.bypass_q[j]);
            assert (gen_copy[0].gen_crypto.dut.bypass_l1_q[j] ==
                    gen_copy[1].gen_crypto.dut.bypass_l1_q[j]);
            assert (gen_copy[0].gen_crypto.dut.bypass_hi_q[j] ==
                    gen_copy[1].gen_crypto.dut.bypass_hi_q[j]);
            assert (gen_copy[0].gen_crypto.dut.bypass_l3_q[j] ==
                    gen_copy[1].gen_crypto.dut.bypass_l3_q[j]);
            assert (gen_copy[0].gen_crypto.dut.aes_now_q[j] ==
                    gen_copy[1].gen_crypto.dut.aes_now_q[j]);
            assert (gen_copy[0].gen_crypto.dut.aes_hit_q[j] ==
                    gen_copy[1].gen_crypto.dut.aes_hit_q[j]);
          end
        end
        if (REG_DATA && gen_copy[0].gen_crypto.dut.read_valid_q[1])
          assert (gen_copy[0].gen_crypto.dut.select_q == gen_copy[1].gen_crypto.dut.select_q);
        // Tags shift through bubbles too. A split high write can draw
        // carry from a newer tag. After the first read, relate that
        // control even in the two slots following the split launch.
        begin
          logic live;
          live = |gen_copy[0].gen_crypto.dut.split_q;
          for (int j = 4; j >= 0; j--) begin
            live |= gen_copy[0].gen_crypto.dut.valid_q[j];
            if (live)
              assert (gen_copy[0].gen_crypto.dut.tag_q[j] ==
                      gen_copy[1].gen_crypto.dut.tag_q[j]);
            if (gen_copy[0].gen_crypto.dut.valid_q[j])
              assert (gen_copy[0].gen_crypto.dut.active_q[j] ==
                      gen_copy[1].gen_crypto.dut.active_q[j]);
          end
          live |= gen_copy[0].gen_crypto.dut.read_valid_q[REG_DATA ? 1 : 0];
          if (live)
            assert (gen_copy[0].gen_crypto.dut.extract.dest ==
                    gen_copy[1].gen_crypto.dut.extract.dest);
          if (live || gen_copy[0].gen_crypto.dut.read_valid_q[0])
            assert (gen_copy[0].gen_crypto.dut.read0_q.dest ==
                    gen_copy[1].gen_crypto.dut.read0_q.dest);
          if (live || gen_copy[0].gen_crypto.dut.read_valid_q[0])
            assert (issued);
        end
        assert ((|gen_copy[0].gen_crypto.dut.write_active_q) == we[0]);
        if (we[0])
          assert (gen_copy[0].gen_crypto.dut.write_q == gen_copy[1].gen_crypto.dut.write_q);
        if (gen_copy[0].gen_crypto.dut.launch)
          assert (gen_copy[0].gen_crypto.dut.extract == gen_copy[1].gen_crypto.dut.extract);
        if (issued) begin
          assert (gen_copy[0].gen_crypto.dut.insn_q == gen_copy[1].gen_crypto.dut.insn_q);
          assert (gen_copy[0].gen_crypto.dut.sew_q == gen_copy[1].gen_crypto.dut.sew_q);
          assert (gen_copy[0].gen_crypto.dut.idx_q == gen_copy[1].gen_crypto.dut.idx_q);
          assert (gen_copy[0].gen_crypto.dut.last_idx_q == gen_copy[1].gen_crypto.dut.last_idx_q);
          assert (gen_copy[0].gen_crypto.dut.final_q == gen_copy[1].gen_crypto.dut.final_q);
          assert (gen_copy[0].gen_crypto.dut.vstart_lo_q ==
                  gen_copy[1].gen_crypto.dut.vstart_lo_q);
          assert (gen_copy[0].gen_crypto.dut.vl_m1_lo_q ==
                  gen_copy[1].gen_crypto.dut.vl_m1_lo_q);
          assert (gen_copy[0].gen_crypto.dut.first_q == gen_copy[1].gen_crypto.dut.first_q);
          assert (gen_copy[0].gen_crypto.dut.pause_q == gen_copy[1].gen_crypto.dut.pause_q);
          assert (raddr[0] == raddr[1]);
          if (legal_q) assert (gen_copy[0].gen_crypto.dut.insn_q == running_insn);
        end
        // Before the first response the saved masks may be unrelated.
        // Every later request has either seen that response or has a
        // first request ahead of it. Mask data itself is shared control.
        begin
          logic mask_ready;
          mask_ready = gen_copy[0].gen_crypto.dut.mask_q == gen_copy[1].gen_crypto.dut.mask_q;
          if (gen_copy[0].gen_crypto.dut.read_valid_q[REG_DATA ? 1 : 0]) begin
            assert (gen_copy[0].gen_crypto.dut.extract == gen_copy[1].gen_crypto.dut.extract);
            mask_ready |= gen_copy[0].gen_crypto.dut.extract.first;
            assert (mask_ready);
          end
          if (REG_DATA && gen_copy[0].gen_crypto.dut.read_valid_q[0]) begin
            assert (gen_copy[0].gen_crypto.dut.read0_q == gen_copy[1].gen_crypto.dut.read0_q);
            mask_ready |= gen_copy[0].gen_crypto.dut.read0_q.first;
            assert (mask_ready);
          end
          if (gen_copy[0].gen_crypto.dut.state == 1)
            assert (mask_ready || gen_copy[0].gen_crypto.dut.first_q);
        end
      end
    end
    // One unit owns each launched slot, from its own input (age 0) to the write
    // port (age 4), where the asserts above check it. The induction window is
    // shorter than that, so relate the units to the slots at ages 0 to 3 too.
    for (genvar c = 0; c < 2; c++) begin : gen_slot_owner
      wire [3:0] aes = {
        gen_copy[c].gen_crypto.dut.av,
        gen_copy[c].gen_crypto.dut.aes_mid_valid_q,
        gen_copy[c].gen_crypto.dut.aes_ready,
        gen_copy[c].gen_crypto.dut.u_aes.s1_valid
      };
      wire [3:0] sha = {
        gen_copy[c].gen_crypto.dut.sv,
        gen_copy[c].gen_crypto.dut.u_sha.s3_valid,
        gen_copy[c].gen_crypto.dut.u_sha.s2_valid,
        gen_copy[c].gen_crypto.dut.u_sha.s1_valid
      };
      wire [3:0] ghash = {
        gen_copy[c].gen_crypto.dut.gv, gen_copy[c].gen_crypto.dut.u_ghash.g_valid_q
      };
      wire [3:0] carry = {
        gen_copy[c].gen_crypto.dut.cv, gen_copy[c].gen_crypto.dut.u_ghash.c_valid_q
      };
      always_ff @(posedge i_clk) begin
        if (started && !rst) begin
          for (int age = 0; age < 4; age++)
            assert ($onehot0({aes[age], sha[age], ghash[age], carry[age]}));
          assert ((aes | sha | ghash | carry) == gen_copy[c].gen_crypto.dut.valid_q[3:0]);
          assert (gen_copy[c].gen_crypto.dut.aes_pipe_q == aes[2:0]);
          assert (gen_copy[c].gen_crypto.dut.ghash_pipe_q == ghash[2:0]);
          assert (gen_copy[c].gen_crypto.dut.carry_pipe_q == carry[2:0]);
          assert (gen_copy[c].gen_crypto.dut.sha_pipe_q == sha[2:0]);
        end
      end
    end
  end
  if (KIND == 2) begin : gen_relation_2
    always_ff @(posedge i_clk) begin
      if (started && !rst) begin
        if (issued) assert (raddr[0] == raddr[1]);
        if (we[0]) assert (waddr[0] == waddr[1]);
        if (we[0])
          assert (gen_copy[0].gen_fp_slide.dut.o_wbe == gen_copy[1].gen_fp_slide.dut.o_wbe);
        assert (gen_copy[0].gen_fp_slide.dut.o_pmu_fp == gen_copy[1].gen_fp_slide.dut.o_pmu_fp);
        assert (gen_copy[0].gen_fp_slide.dut.o_pmu_refill ==
                gen_copy[1].gen_fp_slide.dut.o_pmu_refill);
        assert (gen_copy[0].gen_fp_slide.dut.o_pmu_conflict ==
                gen_copy[1].gen_fp_slide.dut.o_pmu_conflict);
        assert (gen_copy[0].gen_fp_slide.dut.o_wr_mask == gen_copy[1].gen_fp_slide.dut.o_wr_mask);
        assert (gen_copy[0].gen_fp_slide.dut.o_rw_mask == gen_copy[1].gen_fp_slide.dut.o_rw_mask);
        assert (gen_copy[0].gen_fp_slide.dut.state == gen_copy[1].gen_fp_slide.dut.state);
        // The RTL's own check runs only after simulation has seen reset, so
        // induction can start with idx_done_q out of step with idx_q and limit_q.
        if (gen_copy[0].gen_fp_slide.dut.state != 0)
          assert (
              gen_copy[0].gen_fp_slide.dut.idx_done_q
              == (gen_copy[0].gen_fp_slide.dut.idx_q >= gen_copy[0].gen_fp_slide.dut.limit_q)
          );
        if (gen_copy[1].gen_fp_slide.dut.state != 0)
          assert (
              gen_copy[1].gen_fp_slide.dut.idx_done_q
              == (gen_copy[1].gen_fp_slide.dut.idx_q >= gen_copy[1].gen_fp_slide.dut.limit_q)
          );
        if (gen_copy[0].gen_fp_slide.dut.state != 0)
          assert (!gen_copy[0].gen_fp_slide.dut.first_snapshot_q ||
                  gen_copy[0].gen_fp_slide.dut.stream_q);
        if (gen_copy[1].gen_fp_slide.dut.state != 0)
          assert (!gen_copy[1].gen_fp_slide.dut.first_snapshot_q ||
                  gen_copy[1].gen_fp_slide.dut.stream_q);
        if (!issued)
          assert (
              gen_copy[0].gen_fp_slide.dut.state
              == 0
              && gen_copy[1].gen_fp_slide.dut.state
              == 0
          );
        assert (
            !gen_copy[0].gen_fp_slide.dut.o_flags_valid
            && !gen_copy[1].gen_fp_slide.dut.o_flags_valid
        );
        if (issued) begin
          assert (gen_copy[0].gen_fp_slide.dut.insn_q == gen_copy[1].gen_fp_slide.dut.insn_q);
          assert (gen_copy[0].gen_fp_slide.dut.sew_q == gen_copy[1].gen_fp_slide.dut.sew_q);
          assert (gen_copy[0].gen_fp_slide.dut.vl_q == gen_copy[1].gen_fp_slide.dut.vl_q);
          assert (gen_copy[0].gen_fp_slide.dut.idx_q == gen_copy[1].gen_fp_slide.dut.idx_q);
          assert (gen_copy[0].gen_fp_slide.dut.limit_q == gen_copy[1].gen_fp_slide.dut.limit_q);
          assert (gen_copy[0].gen_fp_slide.dut.insn_q == running_insn);
          assert (running_insn[14:12] == 5 &&
              (running_insn[31:26] == 6'h0e || running_insn[31:26] == 6'h0f));
          assert (
              gen_copy[0].gen_fp_slide.dut.acc_flags_q
              == 0
              && gen_copy[1].gen_fp_slide.dut.acc_flags_q
              == 0
          );
          if (gen_copy[0].gen_fp_slide.dut.state >= 4) begin
            assert (gen_copy[0].gen_fp_slide.dut.mask_q == gen_copy[1].gen_fp_slide.dut.mask_q);
          end
          if (gen_copy[0].gen_fp_slide.dut.state >= 10) begin
            assert (gen_copy[0].gen_fp_slide.dut.active_q == gen_copy[1].gen_fp_slide.dut.active_q);
            assert (
                gen_copy[0].gen_fp_slide.dut.flags_q
                == 0
                && gen_copy[1].gen_fp_slide.dut.flags_q
                == 0
            );
          end
          if (gen_copy[0].gen_fp_slide.dut.state >= 11) begin
            assert (gen_copy[0].gen_fp_slide.dut.write_q == gen_copy[1].gen_fp_slide.dut.write_q);
          end
        end
      end
    end
    // Each lane has an entry, a return selector and a result strobe. Full
    // lanes also have independent divide and estimate state.
`define ZVKT_LANE_EMPTY(lane) \
    assert (!lane.entry_valid_q && lane.select_valid_q == 0 && !lane.o_valid)
    if (!IDLE_FP_UNITS) begin : gen_lanes_empty
      for (genvar c = 0; c < 2; c++) begin : gen_copy_lanes
        always_ff @(posedge i_clk) begin
          if (started && !rst) begin
            `ZVKT_LANE_EMPTY(gen_copy[c].gen_fp_slide.dut.u_lane);
            `ZVKT_LANE_EMPTY(gen_copy[c].gen_fp_slide.dut.g_lane[1].u_lane);
            assert (
                gen_copy[c].gen_fp_slide.dut.u_lane.u_div.state == 0
                && gen_copy[c].gen_fp_slide.dut.u_lane.u_estimate.valid_q == 0
                && !gen_copy[c].gen_fp_slide.dut.u_lane.u_estimate.o_valid
                && gen_copy[c].gen_fp_slide.dut.g_lane[1].u_lane.u_div.state == 0
                && gen_copy[c].gen_fp_slide.dut.g_lane[1].u_lane.u_estimate.valid_q == 0
                && !gen_copy[c].gen_fp_slide.dut.g_lane[1].u_lane.u_estimate.o_valid
            );
            assert (gen_copy[c].gen_fp_slide.dut.u_ordered_sum.widen_valid_q == 0);
          end
        end
        for (genvar l = 2; l < FP_LANES; l++) begin : gen_lite_empty
          always_ff @(posedge i_clk) begin
            if (started && !rst)
              `ZVKT_LANE_EMPTY(gen_copy[c].gen_fp_slide.dut.g_lite_lane[l].u_lane);
          end
        end
        for (genvar d = 1; d <= 3; d++) begin : gen_adder_empty
          always_ff @(posedge i_clk) begin
            if (started && !rst)
              assert (gen_copy[c].gen_fp_slide.dut.u_ordered_sum.g_format[d].u_add.valid_q == 0);
          end
        end
      end
    end
`undef ZVKT_LANE_EMPTY
    // A slide owns one context. No sum opens, so the reset-empty queue
    // cannot feed the adder or return a write to the shared serial port.
    for (genvar c = 0; c < 2; c++) begin : gen_slide_owner
      if (vec_pkg::FpSumUnit) begin : gen_sum_empty
        always_ff @(posedge i_clk) begin
          if (started && !rst) begin
            assert (
                gen_copy[c].gen_fp_slide.dut.g_sum.u_sum.count_q == 0
                && !gen_copy[c].gen_fp_slide.dut.g_sum.u_sum.unordered_q
                && !gen_copy[c].gen_fp_slide.dut.g_sum.u_sum.a_valid_q
                && !gen_copy[c].gen_fp_slide.dut.g_sum.u_sum.b_valid_q
                && gen_copy[c].gen_fp_slide.dut.g_sum.u_sum.in_flight_q == 0
            );
          end
        end
      end
      always_ff @(posedge i_clk) begin
        if (started && !rst) begin
          // sum_q has no reset and gets its first value on acceptance.
          if (issued) assert (!gen_copy[c].gen_fp_slide.dut.sum_q);
          assert (
              !gen_copy[c].gen_fp_slide.dut.sum_new_q
              && !gen_copy[c].gen_fp_slide.dut.sum_open
              && !gen_copy[c].gen_fp_slide.dut.sum_issue_q
              && gen_copy[c].gen_fp_slide.dut.sum_free
              && !gen_copy[c].gen_fp_slide.dut.sum_ready
              && !gen_copy[c].gen_fp_slide.dut.sum_done
              && !gen_copy[c].gen_fp_slide.dut.sum_take
          );
          assert (
              gen_copy[c].gen_fp_slide.dut.lane_launch == 0
              && !gen_copy[c].gen_fp_slide.dut.ordered_launch
              && !gen_copy[c].gen_fp_slide.dut.ordered_valid
          );
          assert (
              gen_copy[c].gen_fp_slide.dut.tag_count_q == 0
              && !gen_copy[c].gen_fp_slide.dut.stream_we_q
              && !gen_copy[c].gen_fp_slide.dut.broadcast_pending_q
              && !gen_copy[c].gen_fp_slide.dut.cmp_q
              && !gen_copy[c].gen_fp_slide.dut.cmp_reserved_q
              && !gen_copy[c].gen_fp_slide.dut.cmp_prod_done_q
              && !gen_copy[c].gen_fp_slide.dut.redminmax_q
              && !gen_copy[c].gen_fp_slide.dut.mm_active_q
              && !gen_copy[c].gen_fp_slide.dut.mm_prod_done_q
              && gen_copy[c].gen_fp_slide.dut.mm_flt_q == 0
              && !gen_copy[c].gen_fp_slide.dut.mask_skip_q
          );
          // WAIT_RESULT, STREAM, DRAIN, BCAST_FORMAT and BCAST_WRITE.
          assert (
              !(gen_copy[c].gen_fp_slide.dut.state inside {5'd11, 5'd15, 5'd16, 5'd17, 5'd18})
          );
          // A slide never joins a paired product. It accepts another
          // operation precisely when the lone context has drained.
          assert (gen_copy[c].gen_fp_slide.dut.o_ready == idle[c]);
          assert (gen_copy[c].gen_fp_slide.dut.idle_port_q ==
                  (gen_copy[c].gen_fp_slide.dut.state == 0));
          assert (!gen_copy[c].gen_fp_slide.dut.dot_pair_q);
          assert (!gen_copy[c].gen_fp_slide.dut.o_rd_req_next);
          assert (gen_copy[c].gen_fp_slide.dut.o_rd_done);
          // A context's flags are cleared when it is allocated.
          assert (
              (!gen_copy[c].gen_fp_slide.dut.u_contexts.valid_q[0]
               || gen_copy[c].gen_fp_slide.dut.u_contexts.flags_q[0] == 0)
              && (!gen_copy[c].gen_fp_slide.dut.u_contexts.valid_q[1]
                  || gen_copy[c].gen_fp_slide.dut.u_contexts.flags_q[1] == 0)
          );
          if (gen_copy[c].gen_fp_slide.dut.state == 0) begin
            assert (
                gen_copy[c].gen_fp_slide.dut.u_contexts.valid_q == 0
                && gen_copy[c].gen_fp_slide.dut.u_contexts.head_q
                == gen_copy[c].gen_fp_slide.dut.u_contexts.tail_q
            );
          end else begin
            assert (
                gen_copy[c].gen_fp_slide.dut.u_contexts.valid_q
                == (2'b01 << gen_copy[c].gen_fp_slide.dut.context_q)
            );
            assert (
                gen_copy[c].gen_fp_slide.dut.u_contexts.head_q
                == gen_copy[c].gen_fp_slide.dut.context_q
                && gen_copy[c].gen_fp_slide.dut.u_contexts.tail_q
                != gen_copy[c].gen_fp_slide.dut.context_q
            );
            assert (
                !gen_copy[c].gen_fp_slide.dut.u_contexts.finished_q[
                gen_copy[c].gen_fp_slide.dut.context_q]
            );
            // WRITE (13) holds the one reserved write until it issues.
            assert (
                gen_copy[c].gen_fp_slide.dut.u_contexts.pending_q[
                gen_copy[c].gen_fp_slide.dut.context_q]
                == ((gen_copy[c].gen_fp_slide.dut.state == 13 &&
                     gen_copy[c].gen_fp_slide.dut.write_q) ? 6'd1 : 6'd0)
            );
            assert (
                !gen_copy[c].gen_fp_slide.dut.stream_q
                && !gen_copy[c].gen_fp_slide.dut.broadcast_q
            );
          end
          // A slide never forwards beats or rolls into the next register.
          // An idle context's forwardable bit can be stale.
          if (gen_copy[c].gen_fp_slide.dut.state != 0)
            assert (!gen_copy[c].gen_fp_slide.dut.forwardable_q[
                    gen_copy[c].gen_fp_slide.dut.context_q]);
          assert (gen_copy[c].gen_fp_slide.dut.pre_q ==
                  (gen_copy[c].gen_fp_slide.dut.state == 1));
          assert (!gen_copy[c].gen_fp_slide.dut.roll_q);
          assert (!gen_copy[c].gen_fp_slide.dut.roll_retry_q);
          assert (!gen_copy[c].gen_fp_slide.dut.bf_roll_q);
          assert (!gen_copy[c].gen_fp_slide.dut.request_next);
          assert (!gen_copy[c].gen_fp_slide.dut.prefetch_candidate);
          // Registered decode is valid after PRE.
          if (gen_copy[c].gen_fp_slide.dut.state >= 2) begin
            assert (gen_copy[c].gen_fp_slide.dut.aw == gen_copy[c].gen_fp_slide.dut.aw_d);
            assert (gen_copy[c].gen_fp_slide.dut.bw == gen_copy[c].gen_fp_slide.dut.bw_d);
            assert (gen_copy[c].gen_fp_slide.dut.dw == gen_copy[c].gen_fp_slide.dut.dw_d);
            assert (
                gen_copy[c].gen_fp_slide.dut.slide_op
                && !gen_copy[c].gen_fp_slide.dut.scalar_move
                && !gen_copy[c].gen_fp_slide.dut.merge_op
                && !gen_copy[c].gen_fp_slide.dut.reduce_op
                && !gen_copy[c].gen_fp_slide.dut.ordered_sum_q
                && !gen_copy[c].gen_fp_slide.dut.mask_dest
                && !gen_copy[c].gen_fp_slide.dut.conversion
            );
          end
        end
      end
    end
  end
  // verilog_format: on
  // Check the present state directly, like the integer state relation.
  // Thus the base and a single arbitrary transition suffice for induction.
  if (KIND == 0) begin : gen_integer_outputs
    always_comb begin
      if (started && !rst) begin
        assert (idle[0] == idle[1]);
        assert (we[0] == we[1]);
      end
    end
  end
  always_ff @(posedge i_clk) begin
    started <= 1'b1;
    if (rst) begin
      issued <= 1'b0;
      wrote <= 1'b0;
      different <= 1'b0;
      legal_q <= 1'b0;
      running_insn <= '0;
      split_seen <= 1'b0;
      crypto_completed_different <= 1'b0;
    end else begin
      if ((valid && idle[0]) || int_replace) begin
        legal_q <= !int_replace && !riscv_pkg::vector_arith_illegal(
            {4'b0, sew, lmul}, insn, VLEN, vl, vstart
        ) && vl <= vlmax;
        running_insn <= insn;
        running_sew <= sew;
        running_lmul <= lmul;
        running_start <= vstart;
        running_vl <= vl;
        issued <= 1'b1;
        wrote <= 1'b0;
        split_seen <= 1'b0;
        different <= KIND != 1 && scalar_data[0] != scalar_data[1];
      end
      if (KIND != 1 && !idle[0] && data[0][0] != data[1][0]) different <= 1'b1;
      // Completion covers describe isolated instructions. The relational
      // assertions also run on arbitrary replacements during drain.
      if (crypto_replace) legal_q <= 1'b0;
      if (crypto_operand_different) different <= 1'b1;
      if (KIND == 1 && legal_q && issued && idle[0] && wrote && different)
        crypto_completed_different <= 1'b1;
      if (we[0]) wrote <= 1'b1;
      if (KIND == 1) begin
        if (!idle[0] && crypto_split && we[0]) split_seen <= 1'b1;
      end
    end
    if (started && !rst) begin
      if (KIND != 0) begin
        assert (idle[0] == idle[1]);
        assert (we[0] == we[1]);
      end
      cover (legal_q && issued && idle[0] && wrote && different);
      // An empty crypto body has no operand capture; first witness a completed
      // nonempty operation with differing consumed operands in that trace.
      cover (legal_q && issued && idle[0] && !wrote && running_vl == 0 &&
          (KIND != 1 || crypto_completed_different));
      cover (legal_q && issued && idle[0] && wrote && running_start != 0 &&
          (KIND != 1 || different));
      cover (legal_q && issued && idle[0] && wrote && !running_insn[25] && different);
      for (int s = 0; s < 4; s++) begin
        if (KIND == 0 || (KIND == 1 && s >= 2) || (KIND == 2 && s >= 1))
          cover (legal_q && issued && idle[0] && wrote && running_sew == 2'(s) &&
              (KIND != 1 || different));
      end
      if (KIND == 1) begin
        for (int f = 0; f < 64; f++) begin
          if (f inside {12, 13, 34, 40, 41, 42, 44, 45, 46, 47})
            cover (legal_q && issued && idle[0] && wrote && different &&
                running_insn[31:26] == 6'(f));
        end
      end
      if (KIND == 1) begin
        // Distinct encodings sharing funct6 need distinct completed witnesses.
        for (int subop = 0; subop < 4; subop++) begin
          cover (legal_q && issued && idle[0] && wrote && different &&
              running_insn[31:26] == 6'h28 && running_insn[19:15] == 5'(subop));
          cover (legal_q && issued && idle[0] && wrote && different &&
              running_insn[31:26] == 6'h29 && running_insn[19:15] == 5'(subop));
        end
        cover (legal_q && issued && idle[0] && wrote && different &&
            running_insn[31:26] == 6'h28 && running_insn[19:15] == 17);
        cover (legal_q && issued && idle[0] && wrote && different &&
            running_insn[31:26] == 6'h29 && running_insn[19:15] == 7);
        for (int sha_op = 45; sha_op <= 47; sha_op++) begin
          for (int sha_sew = 2; sha_sew <= 3; sha_sew++)
          cover (legal_q && issued && idle[0] && wrote && different &&
                running_insn[31:26] == 6'(sha_op) && running_sew == 2'(sha_sew) &&
                (VLEN != 128 || sha_sew != 3 || split_seen));
        end
      end
      if (KIND == 2) begin
        cover (legal_q && issued && idle[0] && wrote && running_insn[31:26] == 6'h0e);
        cover (legal_q && issued && idle[0] && wrote && running_insn[31:26] == 6'h0f);
      end
      if (KIND == 0) begin
        cover (legal_q && issued && idle[0] && wrote && running_lmul > 4);
        cover (legal_q && issued && idle[0] && wrote && running_lmul == 3);
        cover (legal_q && we[0] && carry_data && carry_mask_different);
        cover (legal_q && issued && idle[0] && wrote && running_insn[31:26] == 6'h25);
        cover (legal_q && issued && idle[0] && wrote && running_insn[31:26] == 6'h3d);
        cover (legal_q && issued && idle[0] && wrote && gather_vector);
        // Completed witnesses for the remaining distinct integer control paths.
        for (int f = 0; f < 64; f++) begin
          if (f == 16)
            cover (legal_q && issued && idle[0] && wrote &&
                (running_insn[14:12] inside {3'd0,3'd3,3'd4}) &&
                running_insn[31:26] == 6'(f));
          if (f inside {18, 24})
            cover (legal_q && issued && idle[0] && wrote &&
                (running_insn[14:12] inside {3'd2,3'd6}) &&
                running_insn[31:26] == 6'(f));
        end
        cover (legal_q && issued && idle[0] && wrote &&
            running_insn[14:12] == 4 && running_insn[31:26] == 6'h0e);
        cover (legal_q && issued && idle[0] && wrote &&
            running_insn[14:12] == 6 && running_insn[31:26] == 6'h0e);
        cover (legal_q && issued && idle[0] && wrote &&
            running_insn[14:12] == 6 && running_insn[31:26] == 6'h10);
      end
    end
  end
endmodule
