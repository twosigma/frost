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
 * Integer MUL/DIV shim
 *
 * Translates rs_issue_t from the MUL reservation station into the integer
 * multiplier, carry-less multiplier, and divider ports. Packs their results
 * into fu_complete_t for the CDB adapters and arbiter.
 *
 * Signal flow:  MUL_RS -> int_muldiv_shim -> multiplier -> fu_complete_t (slot 1)
 *                                         -> divider    -> fu_complete_t (slot 2)
 *
 * Op decode:
 *   MUL, MULH, MULHSU, MULHU -> full-width multiplier path
 *     (riscv_pkg::MulPipeDepth-cycle latency, pipelined; MUL takes
 *     MulPipeDepth-2 cycles when MUL_LOW_EARLY=1 by tapping the tiled core's
 *     registered low XLEN bits two cycles before S_final)
 *   MULW -> dedicated unsigned 32-bit multiplier (1 cycle, 3 with
 *     MULW_TWO_STAGE=0)
 *   CLMUL, CLMULH, CLMULR -> carry-less multiplier (1 cycle, 2 with
 *     CL_TWO_STAGE=1)
 *   DIV, DIVU, REM, REMU and their W forms -> radix-16 divider, one
 *     operation at a time, with three setup cycles and leading-zero skipping.
 *     Full-width results take at most XLEN/4 + 3 cycles, W forms XLEN/8 + 3.
 * SHORT_WORD_OPS=0 sends MULW through the full-width multiplier, so
 * MULW_TWO_STAGE has no effect. Otherwise MULW_TWO_STAGE=1 computes MULW from
 * a 17x17 product and two 15x15 products.
 *
 * The multiplier path is pipelined. A shift register as deep as the
 * full-width unit tracks its in-flight operations, carrying each one's ROB
 * tag and result select. DIRECT_MUL presents the tracker tail directly and
 * requires acceptance of every unsquashed result; admission is gated only by
 * completion-slot collisions, allowing up to MulPipeDepth live operations in
 * flight (one start per cycle for a homogeneous stream). Otherwise a 4-entry
 * result FIFO holds completions waiting for the CDB adapter, and credit-based
 * back-pressure (o_fu_busy) bounds unflushed operations plus FIFO occupancy
 * to four. With MUL_LOW_EARLY=1, 64-bit MUL enters stage 2 and waits while a
 * live 6-stage operation is about to shift from stage 1 into stage 2. A MULW
 * or carry-less multiply enters the tracker partway down, at the stage that
 * aligns with its product, and waits while a live operation is about to move
 * into that stage. Both one-cycle operations enter the final stage directly.
 *
 * The divider holds one operation, and then its result until the DIV adapter
 * takes it; o_div_busy is high from the start until then. MUL_RS
 * (DIVIDE_ISSUE_GATE) presents a divide only while the divider is idle, so
 * every divide issue starts unless a flush in the same cycle squashes it, and
 * the multiplies in the station keep issuing while divides wait there.
 *
 * With VECTOR set, VSETVLI, VSETIVLI and VSETVL go to the vector-config unit
 * (vec_cfg_unit), whose result is registered the cycle after issue and held
 * until the vector-config adapter (CDB slot 5) takes it. MUL_RS gates these
 * ops like divides, and o_div_busy also covers a held vector-config result,
 * so no result is ever dropped. The same registered result is presented as
 * the side record of its ROB tag (o_vcfg_record). A flush covering the held
 * operation kills it, as it kills a divide.
 *
 * With riscv_pkg::RVY, the capability inspection and manipulation operations
 * go to the capability unit (rvy_cap_unit), a three-cycle pipeline with its
 * own result FIFO. Its results leave through the divider's completion port
 * (slot 2) whenever the divider is not presenting one, and its occupancy
 * joins o_fu_busy. Without RVY none of this is elaborated.
 */
module int_muldiv_shim #(
    parameter bit SHORT_WORD_OPS = 1'b1,
    parameter bit DIRECT_MUL = 1'b0,
    parameter bit CL_TWO_STAGE = riscv_pkg::ClMulTwoStage,
    parameter bit VECTOR = 1'b0,
    parameter int unsigned VLEN = 256,
    // Keep the existing parameter name for callers selecting the low-word
    // implementation. It now produces the registered word in one cycle.
    parameter bit MULW_TWO_STAGE = 1'b1,
    parameter bit MUL_LOW_EARLY = 1'b1
) (
    input logic i_clk,
    input logic i_rst_n,

    // From MUL reservation station (issue output)
    input riscv_pkg::rs_issue_t i_rs_issue,

    // FU completions to CDB adapters
    output riscv_pkg::fu_complete_t o_mul_fu_complete,  // -> adapter -> arbiter slot 1
    output riscv_pkg::fu_complete_t o_div_fu_complete,  // -> adapter -> arbiter slot 2
    output riscv_pkg::fu_complete_t o_vcfg_fu_complete,  // -> adapter -> arbiter slot 5
    output riscv_pkg::vcfg_record_t o_vcfg_record,  // the held result's side record

    // Early multiply wakeup (DIRECT_MUL). o_mul_is_cl marks
    // o_mul_fu_complete as a carry-less product while it is valid.
    // o_mul_next_tag is the tag o_mul_fu_complete carries next cycle, if a
    // multiply completes then. A vacant slot allows a one-cycle launch to supply the preview.
    output logic                                        o_mul_is_cl,
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_mul_next_tag,

    // Back-pressure: a completion-slot collision, or no MUL FIFO credit (DIRECT_MUL=0)
    output logic o_fu_busy,

    // The divider holds an operation or an untaken result, so MUL_RS must not
    // present a divide
    output logic o_div_busy,

    // Pipeline flush (full)
    input logic i_flush,

    // Pipeline flush (partial): suppress in-flight results younger than the tag
    input logic                                        i_flush_en,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_flush_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_rob_head_tag,

    // MUL / DIV result consumed by downstream adapter
    input logic i_mul_accepted,
    input logic i_div_accepted,
    input logic i_vcfg_accepted = 1'b0
);

  // ---------------------------------------------------------------------------
  // Op decode (combinational)
  // ---------------------------------------------------------------------------
  logic is_mul;
  logic is_div;
  // The result select also names the source unit: with SHORT_WORD_OPS set, a
  // MUL_SEL_SEXT_W entry takes its product from the word multiplier.
  typedef enum logic [1:0] {
    MUL_SEL_LOW,    // MUL: low XLEN bits of the product
    MUL_SEL_HIGH,   // MULH/MULHSU/MULHU: high XLEN bits
    MUL_SEL_SEXT_W, // MULW: sext32 of the low 32 product bits (RV64 only)
    MUL_SEL_CL     // Carry-less product selected inside cl_multiplier
  } mul_result_sel_e;
  mul_result_sel_e mul_result_sel;
  logic mul_is_short_word, mul_is_cl, mul_is_short, mul_is_low64_early;
  assign mul_is_cl = i_rs_issue.op == riscv_pkg::CLMUL ||
      i_rs_issue.op == riscv_pkg::CLMULH || i_rs_issue.op == riscv_pkg::CLMULR;
  assign mul_is_short_word = SHORT_WORD_OPS && i_rs_issue.op == riscv_pkg::MULW;
  assign mul_is_short = mul_is_short_word || mul_is_cl;
  assign mul_is_low64_early = MUL_LOW_EARLY && (i_rs_issue.op == riscv_pkg::MUL);

  always_comb begin
    mul_result_sel = MUL_SEL_LOW;
    case (i_rs_issue.op)
      riscv_pkg::MUL, riscv_pkg::MULH, riscv_pkg::MULHSU, riscv_pkg::MULHU, riscv_pkg::MULW,
      riscv_pkg::CLMUL, riscv_pkg::CLMULH, riscv_pkg::CLMULR: begin
        is_mul = 1'b1;
        is_div = 1'b0;
      end
      riscv_pkg::DIV, riscv_pkg::DIVU, riscv_pkg::REM, riscv_pkg::REMU,
      riscv_pkg::DIVW, riscv_pkg::DIVUW, riscv_pkg::REMW, riscv_pkg::REMUW: begin
        is_mul = 1'b0;
        is_div = 1'b1;
      end
      default: begin
        is_mul = 1'b0;
        is_div = 1'b0;
      end
    endcase
    case (i_rs_issue.op)
      riscv_pkg::MULH, riscv_pkg::MULHSU, riscv_pkg::MULHU: mul_result_sel = MUL_SEL_HIGH;
      riscv_pkg::MULW: mul_result_sel = MUL_SEL_SEXT_W;
      riscv_pkg::CLMUL, riscv_pkg::CLMULH, riscv_pkg::CLMULR: mul_result_sel = MUL_SEL_CL;
      default: mul_result_sel = MUL_SEL_LOW;
    endcase
  end

  // ---------------------------------------------------------------------------
  // Age comparison for partial flush
  // ---------------------------------------------------------------------------
  localparam int unsigned TagW = riscv_pkg::ReorderBufferTagWidth;

  function automatic logic is_younger(input logic [TagW-1:0] entry_tag,
                                      input logic [TagW-1:0] flush_tag,
                                      input logic [TagW-1:0] head);
    logic [TagW:0] entry_age;
    logic [TagW:0] flush_age;
    begin
      entry_age  = {1'b0, entry_tag} - {1'b0, head};
      flush_age  = {1'b0, flush_tag} - {1'b0, head};
      is_younger = entry_age > flush_age;
    end
  endfunction

  // ---------------------------------------------------------------------------
  // MUL path: MulPipeDepth-stage pipeline with optional result buffering
  // ---------------------------------------------------------------------------
  logic multiplier_valid_input;
  logic multiplier_valid_output;

  logic mul_busy;

  assign multiplier_valid_input = is_mul & i_rs_issue.valid & ~mul_busy;

  // Multiplier operand mux, (XLEN+1)-bit: only the sign extension varies.
  // In the full-width fallback MULW takes the zero-extended default. Its low
  // 32 product bits depend only on the operands' low words.
  localparam int unsigned MulXlen = riscv_pkg::XLEN;
  logic signed [MulXlen:0] mul_operand_a;
  logic signed [MulXlen:0] mul_operand_b;

  always_comb begin
    case (i_rs_issue.op)
      riscv_pkg::MULH: begin
        mul_operand_a = {i_rs_issue.src1_value[MulXlen-1], i_rs_issue.src1_value[MulXlen-1:0]};
        mul_operand_b = {i_rs_issue.src2_value[MulXlen-1], i_rs_issue.src2_value[MulXlen-1:0]};
      end
      riscv_pkg::MULHSU: begin
        mul_operand_a = {i_rs_issue.src1_value[MulXlen-1], i_rs_issue.src1_value[MulXlen-1:0]};
        mul_operand_b = {1'b0, i_rs_issue.src2_value[MulXlen-1:0]};
      end
      default: begin
        mul_operand_a = {1'b0, i_rs_issue.src1_value[MulXlen-1:0]};
        mul_operand_b = {1'b0, i_rs_issue.src2_value[MulXlen-1:0]};
      end
    endcase
  end

  logic [2*MulXlen-1:0] mul_product;
  logic [  MulXlen-1:0] mul_product_low_early;
  logic                 mul_low_valid;

  multiplier u_multiplier (
      .i_clk                  (i_clk),
      .i_rst                  (~i_rst_n),
      .i_operand_a            (mul_operand_a),
      .i_operand_b            (mul_operand_b),
      .i_valid_input          (multiplier_valid_input && !mul_is_short),
      .o_product_result       (mul_product),
      .o_product_low_early    (mul_product_low_early),
      .o_valid_output         (multiplier_valid_output),
      .o_low_valid            (mul_low_valid),
      .o_completing_next_cycle()
  );

  // ---------------------------------------------------------------------------
  // MUL in-flight shift register. Its depth is riscv_pkg::MulPipeDepth, which
  // multiplier.sv checks against its own latency.
  // ---------------------------------------------------------------------------
  localparam int unsigned MulPipeDepth = riscv_pkg::MulPipeDepth;
  localparam int unsigned LowMulDepth = MUL_LOW_EARLY ? (MulPipeDepth - 2) : MulPipeDepth;
  localparam int unsigned LowMulInsert = MulPipeDepth - LowMulDepth;
  localparam int unsigned WordTileDepth = riscv_pkg::dsp_tiled_stages(32, 32, 27, 35);
  localparam int unsigned WordMulDepth = MULW_TWO_STAGE ? 1 : WordTileDepth;
  localparam int unsigned ClMulDepth = CL_TWO_STAGE ? 2 : 1;
  localparam int unsigned WordMulInsert = MulPipeDepth - WordMulDepth;
  localparam int unsigned ClMulInsert = MulPipeDepth - ClMulDepth;

  logic [63:0] word_mul_product;
  logic word_mul_valid;
  if (SHORT_WORD_OPS && !MULW_TWO_STAGE) begin : gen_word_multiplier
    // Use the spare stage of the three-cycle word multiply to register inputs.
    dsp_tiled_multiplier_unsigned #(
        .A_WIDTH(32),
        .B_WIDTH(32),
        .INPUT_REGISTER(1'b1)
    ) u_word_multiplier (
        .i_clk,
        .i_rst(~i_rst_n),
        .i_valid_input(multiplier_valid_input && mul_is_short_word),
        .i_operand_a(i_rs_issue.src1_value[31:0]),
        .i_operand_b(i_rs_issue.src2_value[31:0]),
        .o_product_result(word_mul_product),
        .o_valid_output(word_mul_valid),
        .o_completing_next_cycle()
    );
  end
  if (SHORT_WORD_OPS && MULW_TWO_STAGE) begin : gen_word_multiplier_low
    // The partial products form from the station's operands in the issue cycle.
    mul_low_half u_word_multiplier (
        .i_clk,
        .i_rst(~i_rst_n),
        .i_valid_input(multiplier_valid_input && mul_is_short_word),
        .i_operand_a(i_rs_issue.src1_value[31:0]),
        .i_operand_b(i_rs_issue.src2_value[31:0]),
        .o_product_low(word_mul_product[31:0]),
        .o_valid_output(word_mul_valid)
    );
    assign word_mul_product[63:32] = '0;
  end
  if (!SHORT_WORD_OPS) begin : gen_no_word_multiplier
    assign word_mul_product = '0;
    assign word_mul_valid   = 1'b0;
  end

  logic [63:0] cl_result;
  logic cl_valid;
  cl_multiplier #(
      .TWO_STAGE(CL_TWO_STAGE)
  ) u_cl_multiplier (
      .i_clk,
      .i_rst(~i_rst_n),
      .i_valid_input(multiplier_valid_input && mul_is_cl),
      .i_operand_a(i_rs_issue.src1_value[63:0]),
      .i_operand_b(i_rs_issue.src2_value[63:0]),
      .i_reverse(i_rs_issue.op != riscv_pkg::CLMUL),
      .i_high(i_rs_issue.op == riscv_pkg::CLMULH),
      .o_result(cl_result),
      .o_valid_output(cl_valid)
  );

  // Individual flat arrays avoid less portable unpacked-array-of-packed-struct storage.
  logic                       mul_trk_valid  [MulPipeDepth];
  logic            [TagW-1:0] mul_trk_tag    [MulPipeDepth];
  mul_result_sel_e            mul_trk_rsel   [MulPipeDepth];  // low / high / sext-low32
  logic                       mul_trk_flushed[MulPipeDepth];

  always_ff @(posedge i_clk) begin
    // --- Control: valid + flushed (with reset) ---
    if (!i_rst_n) begin
      for (int i = 0; i < MulPipeDepth; i++) begin
        mul_trk_valid[i]   <= 1'b0;
        mul_trk_flushed[i] <= 1'b0;
      end
    end else if (i_flush) begin
      for (int i = 0; i < MulPipeDepth; i++) begin
        mul_trk_valid[i] <= 1'b0;
      end
    end else begin
      for (int i = MulPipeDepth - 1; i >= 1; i--) begin
        mul_trk_valid[i] <= mul_trk_valid[i-1];
        if (mul_trk_valid[i-1] && i_flush_en && is_younger(
                mul_trk_tag[i-1], i_flush_tag, i_rob_head_tag
            ))
          mul_trk_flushed[i] <= 1'b1;
        else mul_trk_flushed[i] <= mul_trk_flushed[i-1];
      end
      if (multiplier_valid_input && !mul_is_short && !mul_is_low64_early) begin
        mul_trk_valid[0] <= 1'b1;
        if (i_flush_en && is_younger(i_rs_issue.rob_tag, i_flush_tag, i_rob_head_tag))
          mul_trk_flushed[0] <= 1'b1;
        else mul_trk_flushed[0] <= 1'b0;
      end else begin
        mul_trk_valid[0]   <= 1'b0;
        mul_trk_flushed[0] <= 1'b0;
      end
      // Low-half 64-bit MUL taps the tiled core two cycles before S_final,
      // entering at stage 2 when MUL_LOW_EARLY is set.
      if (multiplier_valid_input && mul_is_low64_early) begin
        mul_trk_valid[LowMulInsert] <= 1'b1;
        mul_trk_flushed[LowMulInsert] <= i_flush_en && is_younger(
            i_rs_issue.rob_tag, i_flush_tag, i_rob_head_tag
        );
      end
      // The word and carry-less multipliers share the tracker tail. Each
      // operation enters at the stage that aligns with its product; mul_busy
      // holds it off while a live entry is about to shift into that stage.
      if (multiplier_valid_input && mul_is_short_word) begin
        mul_trk_valid[WordMulInsert] <= 1'b1;
        mul_trk_flushed[WordMulInsert] <= i_flush_en && is_younger(
            i_rs_issue.rob_tag, i_flush_tag, i_rob_head_tag
        );
      end
      if (multiplier_valid_input && mul_is_cl) begin
        mul_trk_valid[ClMulInsert] <= 1'b1;
        mul_trk_flushed[ClMulInsert] <= i_flush_en && is_younger(
            i_rs_issue.rob_tag, i_flush_tag, i_rob_head_tag
        );
      end
    end
  end

  // --- Data: tag + result-select shift register (no reset) ---
  always_ff @(posedge i_clk) begin
    for (int i = MulPipeDepth - 1; i >= 1; i--) begin
      mul_trk_tag[i]  <= mul_trk_tag[i-1];
      mul_trk_rsel[i] <= mul_trk_rsel[i-1];
    end
    if (multiplier_valid_input && !mul_is_short && !mul_is_low64_early) begin
      mul_trk_tag[0]  <= i_rs_issue.rob_tag;
      mul_trk_rsel[0] <= mul_result_sel;
    end
    if (multiplier_valid_input && mul_is_low64_early) begin
      mul_trk_tag[LowMulInsert]  <= i_rs_issue.rob_tag;
      mul_trk_rsel[LowMulInsert] <= mul_result_sel;
    end
    if (multiplier_valid_input && mul_is_short_word) begin
      mul_trk_tag[WordMulInsert]  <= i_rs_issue.rob_tag;
      mul_trk_rsel[WordMulInsert] <= mul_result_sel;
    end
    if (multiplier_valid_input && mul_is_cl) begin
      mul_trk_tag[ClMulInsert]  <= i_rs_issue.rob_tag;
      mul_trk_rsel[ClMulInsert] <= mul_result_sel;
    end
  end

  logic [$clog2(MulPipeDepth+1)-1:0] mul_inflight_count;
  always_comb begin
    mul_inflight_count = '0;
    for (int i = 0; i < MulPipeDepth; i++) begin
      if (mul_trk_valid[i] && !mul_trk_flushed[i]) mul_inflight_count = mul_inflight_count + 1;
    end
  end

  localparam int unsigned MulFifoDepth = 4;
  logic [$clog2(MulFifoDepth+1)-1:0] mul_fifo_count;
  logic [riscv_pkg::FLEN-1:0] mul_fifo_value_wr_data;

  // The adapter suppresses same-cycle flushes before CDB arbitration.
  logic mul_completing;
  assign mul_completing = mul_trk_valid[MulPipeDepth-1] && !mul_trk_flushed[MulPipeDepth-1];

  // Result selection from the tracker tail: MUL takes the low product word,
  // MULH/MULHSU/MULHU the high word, MULW the sext32 of the low word,
  // and carry-less operations the carry-less unit result.
  logic [MulXlen-1:0] mul_result_xlen;
  always_comb begin
    case (mul_trk_rsel[MulPipeDepth-1])
      MUL_SEL_CL: mul_result_xlen = cl_result;
      MUL_SEL_HIGH: mul_result_xlen = mul_product[2*MulXlen-1:MulXlen];
      MUL_SEL_SEXT_W:
      mul_result_xlen = SHORT_WORD_OPS ?
          {{(MulXlen - 32) {word_mul_product[31]}}, word_mul_product[31:0]} :
          {{(MulXlen - 32) {mul_product[31]}}, mul_product[31:0]};
      default: mul_result_xlen = MUL_LOW_EARLY ? mul_product_low_early : mul_product[MulXlen-1:0];
    endcase
  end
  assign mul_fifo_value_wr_data = riscv_pkg::FLEN'(mul_result_xlen);

  // Same-cycle partial flush classification of the tracker tail.
  logic mul_push_entry_flush_young;
  assign mul_push_entry_flush_young = i_flush_en && is_younger(
      mul_trk_tag[MulPipeDepth-1], i_flush_tag, i_rob_head_tag
  );

  // The penultimate entry wins the next completion slot when live.
  // Otherwise a one-cycle word or carry-less product can take the slot.
  assign o_mul_is_cl = DIRECT_MUL && mul_trk_rsel[MulPipeDepth-1] == MUL_SEL_CL;
  assign o_mul_next_tag = ((ClMulDepth == 1 || (SHORT_WORD_OPS && WordMulDepth == 1)) &&
      (!mul_trk_valid[MulPipeDepth-2] || mul_trk_flushed[MulPipeDepth-2])) ?
      i_rs_issue.rob_tag : mul_trk_tag[MulPipeDepth-2];

  if (DIRECT_MUL) begin : gen_direct_mul
    assign mul_fifo_count = '0;
    always_comb begin
      o_mul_fu_complete = '0;
      o_mul_fu_complete.valid = mul_completing;
      o_mul_fu_complete.tag = mul_trk_tag[MulPipeDepth-1];
      o_mul_fu_complete.value = riscv_pkg::ValW'(mul_fifo_value_wr_data);
    end
  end else begin : gen_buffered_mul
    // ---------------------------------------------------------------------------
    // MUL result FIFO (4 entries, FF control with LUTRAM payload)
    // ---------------------------------------------------------------------------

    logic [                TagW-1:0] mul_fifo_tag      [MulFifoDepth];
    logic [     riscv_pkg::FLEN-1:0] mul_fifo_value_rd;
    logic [        MulFifoDepth-1:0] mul_fifo_valid;
    logic [        MulFifoDepth-1:0] mul_fifo_flushed;
    logic                            mul_fifo_push;

    logic [$clog2(MulFifoDepth)-1:0] mul_fifo_wr_ptr;
    logic [$clog2(MulFifoDepth)-1:0] mul_fifo_rd_ptr;

    sdp_dist_ram #(
        .ADDR_WIDTH($clog2(MulFifoDepth)),
        .DATA_WIDTH(riscv_pkg::FLEN)
    ) u_mul_fifo_value (
        .i_clk,
        .i_write_enable (mul_fifo_push),
        .i_write_address(mul_fifo_wr_ptr),
        .i_write_data   (mul_fifo_value_wr_data),
        .i_read_address (mul_fifo_rd_ptr),
        .o_read_data    (mul_fifo_value_rd)
    );

    // Pop an accepted result or a head already marked flushed.
    logic mul_fifo_pop;
    logic mul_fifo_head_flushed;
    assign mul_fifo_head_flushed = mul_fifo_valid[mul_fifo_rd_ptr] &&
                                   mul_fifo_flushed[mul_fifo_rd_ptr];
    assign mul_fifo_pop = (mul_fifo_count != '0) && (i_mul_accepted || mul_fifo_head_flushed);

    // Every result spends at least one cycle in the FIFO. A same-cycle bypass
    // would feed the wrapper's accept logic back into mul_fifo_push.
    assign mul_fifo_push = mul_completing;

    always_ff @(posedge i_clk) begin
      if (!i_rst_n) begin
        for (int i = 0; i < MulFifoDepth; i++) begin
          mul_fifo_valid[i]   <= 1'b0;
          mul_fifo_flushed[i] <= 1'b0;
        end
        mul_fifo_wr_ptr <= '0;
        mul_fifo_rd_ptr <= '0;
        mul_fifo_count  <= '0;
      end else if (i_flush) begin
        for (int i = 0; i < MulFifoDepth; i++) begin
          mul_fifo_valid[i]   <= 1'b0;
          mul_fifo_flushed[i] <= 1'b0;
        end
        mul_fifo_wr_ptr <= '0;
        mul_fifo_rd_ptr <= '0;
        mul_fifo_count  <= '0;
      end else begin
        if (i_flush_en) begin
          for (int i = 0; i < MulFifoDepth; i++) begin
            if (mul_fifo_valid[i] && !mul_fifo_flushed[i] && is_younger(
                    mul_fifo_tag[i], i_flush_tag, i_rob_head_tag
                )) begin
              mul_fifo_flushed[i] <= 1'b1;
            end
          end
        end

        if (mul_fifo_push) begin
          mul_fifo_tag[mul_fifo_wr_ptr] <= mul_trk_tag[MulPipeDepth-1];
          mul_fifo_valid[mul_fifo_wr_ptr] <= 1'b1;
          mul_fifo_flushed[mul_fifo_wr_ptr] <=
              mul_trk_flushed[MulPipeDepth-1] || mul_push_entry_flush_young;
          mul_fifo_wr_ptr <= mul_fifo_wr_ptr + 1;
        end

        // Popping leaves the slot's flags set. mul_fifo_count gates their use
        // for popping and output, and the next push overwrites them.
        if (mul_fifo_pop) begin
          mul_fifo_rd_ptr <= mul_fifo_rd_ptr + 1;
        end

        case ({
          mul_fifo_push, mul_fifo_pop
        })
          2'b10:   mul_fifo_count <= mul_fifo_count + 1;
          2'b01:   mul_fifo_count <= mul_fifo_count - 1;
          default: mul_fifo_count <= mul_fifo_count;  // 2'b00 or 2'b11
        endcase
      end
    end

    // The registered flushed bit suppresses younger results after the flush
    // edge; the adapter filters them during the flush cycle. The tag is
    // unspecified while valid is low and the adapter uses it only with valid.
    always_comb begin
      o_mul_fu_complete.tag = mul_fifo_tag[mul_fifo_rd_ptr];
      if (mul_fifo_count != '0 && !mul_fifo_flushed[mul_fifo_rd_ptr]) begin
        o_mul_fu_complete.valid     = 1'b1;
        o_mul_fu_complete.value     = riscv_pkg::ValW'(mul_fifo_value_rd);
        o_mul_fu_complete.exception = 1'b0;
        o_mul_fu_complete.exc_cause = riscv_pkg::exc_cause_t'('0);
        o_mul_fu_complete.fp_flags  = riscv_pkg::fp_flags_t'('0);
      end else begin
        o_mul_fu_complete.valid     = 1'b0;
        o_mul_fu_complete.value     = '0;
        o_mul_fu_complete.exception = 1'b0;
        o_mul_fu_complete.exc_cause = riscv_pkg::exc_cause_t'('0);
        o_mul_fu_complete.fp_flags  = riscv_pkg::fp_flags_t'('0);
      end
    end

  end

  // With DIRECT_MUL=0, four credits cover all live multiplies and buffered
  // results so the 4-entry result FIFO cannot overflow. With DIRECT_MUL=1,
  // every surviving tail result is accepted on the completion cycle, so no
  // FIFO credit cap is needed and admission is gated solely by completion-slot
  // collisions.
  logic [5:0] mul_total_occupancy;
  logic       mul_credit_full;
  assign mul_total_occupancy = 6'(mul_fifo_count) + 6'(mul_inflight_count);
  assign mul_credit_full = !DIRECT_MUL && (mul_total_occupancy >= 6'(MulFifoDepth));
  // The RS's registered op is independent of ready and valid, so these
  // completion-slot collision checks create no ready/valid loop and never
  // stall six-stage multiplies; a four-stage MUL stalls only behind a live
  // stage-1 entry, and short ops stall only behind their insertion stage.
  // An entry marked flushed may be overwritten, so it holds nothing off.
  assign mul_busy = mul_credit_full ||
      (mul_is_low64_early && mul_trk_valid[1] && !mul_trk_flushed[1]) ||
      (mul_is_short_word && mul_trk_valid[WordMulInsert-1] &&
       !mul_trk_flushed[WordMulInsert-1]) ||
      (mul_is_cl && mul_trk_valid[ClMulInsert-1] && !mul_trk_flushed[ClMulInsert-1]);

  // ---------------------------------------------------------------------------
  // Divider path: one radix-16 divider, one operation at a time
  // ---------------------------------------------------------------------------
  logic div_is_signed, div_is_w, div_is_rem;
  assign div_is_signed = (i_rs_issue.op == riscv_pkg::DIV) || (i_rs_issue.op == riscv_pkg::REM) ||
      (i_rs_issue.op == riscv_pkg::DIVW) || (i_rs_issue.op == riscv_pkg::REMW);
  assign div_is_w = (i_rs_issue.op == riscv_pkg::DIVW) || (i_rs_issue.op == riscv_pkg::DIVUW) ||
      (i_rs_issue.op == riscv_pkg::REMW) || (i_rs_issue.op == riscv_pkg::REMUW);
  assign div_is_rem = (i_rs_issue.op == riscv_pkg::REM) || (i_rs_issue.op == riscv_pkg::REMU) ||
      (i_rs_issue.op == riscv_pkg::REMW) || (i_rs_issue.op == riscv_pkg::REMUW);

  logic div_idle, div_done;
  logic [riscv_pkg::XLEN-1:0] div_result;
  logic [TagW-1:0] div_tag_q;

  // The RS still presents an instruction that a flush squashes in the same
  // cycle, so a divide issue covered by that flush does not start.
  logic div_start;
  assign div_start = is_div && i_rs_issue.valid && !(i_flush || (i_flush_en && is_younger(
      i_rs_issue.rob_tag, i_flush_tag, i_rob_head_tag
  )));

  // A full flush, or a partial flush that covers the operation, kills it, and
  // the divider is idle on the next cycle. A result presented in the flush
  // cycle itself is also dropped by the adapter, which sees the same flush.
  logic div_kill;
  assign div_kill = !div_idle && (i_flush || (i_flush_en && is_younger(
      div_tag_q, i_flush_tag, i_rob_head_tag
  )));

  // Load the tag while idle, alongside the divider's operand registers.
  always_ff @(posedge i_clk) begin
    if (div_idle) div_tag_q <= i_rs_issue.rob_tag;
  end

  divider #(
      .WIDTH(riscv_pkg::XLEN)
  ) u_divider (
      .i_clk      (i_clk),
      .i_rst      (~i_rst_n),
      .i_start    (div_start),
      .i_kill     (div_kill),
      // With RVY the completion port is shared with the capability unit
      // (below), and an acceptance takes the divider's result only while the
      // divider presents one.
      .i_accept   (riscv_pkg::RVY ? (i_div_accepted && div_done) : i_div_accepted),
      .i_is_signed(div_is_signed),
      .i_is_word  (div_is_w),
      .i_is_rem   (div_is_rem),
      .i_dividend (i_rs_issue.src1_value[riscv_pkg::XLEN-1:0]),
      .i_divisor  (i_rs_issue.src2_value[riscv_pkg::XLEN-1:0]),
      .o_idle     (div_idle),
      .o_done     (div_done),
      .o_result   (div_result)
  );

  // The divider holds its result until the adapter takes it (i_div_accepted).
  // Tag and value are not qualified with valid: the DIV adapter registers its
  // output and captures its input only with valid.
  //
  // With RVY the capability unit (below) shares this completion port. The
  // divider's result goes first; an acceptance while the divider presents
  // none takes the unit's result.
  riscv_pkg::fu_complete_t cu_complete;  // driven only with RVY
  logic cu_busy;  // driven only with RVY
  always_comb begin
    o_div_fu_complete.valid     = div_done;
    o_div_fu_complete.tag       = div_tag_q;
    o_div_fu_complete.value     = riscv_pkg::ValW'(div_result);
    o_div_fu_complete.exception = 1'b0;
    o_div_fu_complete.exc_cause = riscv_pkg::exc_cause_t'('0);
    o_div_fu_complete.fp_flags  = riscv_pkg::fp_flags_t'('0);
    if (riscv_pkg::RVY && !div_done) o_div_fu_complete = cu_complete;
  end

  // ---------------------------------------------------------------------------
  // Capability unit (RVY only)
  // ---------------------------------------------------------------------------
  // Without RVY nothing here exists: cu_complete and cu_busy have no driver,
  // and every use of them is under a constant riscv_pkg::RVY test, so the
  // default build is upstream's logic.
  if (riscv_pkg::RVY) begin : gen_cap_unit
    logic is_cu;
    assign is_cu = riscv_pkg::rvy_is_cu_op(i_rs_issue.op);
    rvy_cap_unit u_cap_unit (
        .i_clk,
        .i_rst_n,
        .i_rs_issue,
        .i_issue_valid(is_cu && i_rs_issue.valid && !cu_busy),
        .o_fu_complete(cu_complete),
        .i_accepted   (i_div_accepted && !div_done),
        .o_busy       (cu_busy),
        .i_flush,
        .i_flush_en,
        .i_flush_tag,
        .i_rob_head_tag
    );
  end

  // A divide never raises o_fu_busy: MUL_RS keeps divides back while
  // o_div_busy is high, so the multiplier never waits for the divider.
  // ---------------------------------------------------------------------------
  // Vector-config unit (VECTOR only)
  // ---------------------------------------------------------------------------
  logic vcfg_busy;
  if (VECTOR) begin : gen_vcfg
    logic is_vcfg, vcfg_start, vcfg_kill;
    logic vill, rs1_x0;
    /* verilator lint_off UNUSEDSIGNAL */
    logic vcfg_written, vcfg_bs, vcfg_altfmt_a, vcfg_altfmt_b;
    /* verilator lint_on UNUSEDSIGNAL */
    logic [7:0] vtype;
    logic [15:0] vlmax, vl;
    assign is_vcfg = (i_rs_issue.op == riscv_pkg::VSETVLI) ||
        (i_rs_issue.op == riscv_pkg::VSETIVLI) || (i_rs_issue.op == riscv_pkg::VSETVL);
    assign vcfg_start = is_vcfg && i_rs_issue.valid && !(i_flush || (i_flush_en && is_younger(
        i_rs_issue.rob_tag, i_flush_tag, i_rob_head_tag
    )));
    vec_cfg_unit #(
        .VLEN(VLEN)
    ) u_vec_cfg_unit (
        .i_op       (i_rs_issue.op),
        .i_avl      (i_rs_issue.src1_value[riscv_pkg::XLEN-1:0]),
        .i_vtype    (i_rs_issue.src2_value[riscv_pkg::XLEN-1:0]),
        .i_imm      (i_rs_issue.csr_addr),
        .i_rs1_field(i_rs_issue.csr_imm),
        .o_vill     (vill),
        .o_vtype    (vtype),
        .o_written  (vcfg_written),
        .o_bs       (vcfg_bs),
        .o_altfmt_a (vcfg_altfmt_a),
        .o_altfmt_b (vcfg_altfmt_b),
        .o_rs1_x0   (rs1_x0),
        .o_vlmax    (vlmax),
        .o_vl       (vl)
    );
    logic held_valid_q;
    logic [TagW-1:0] held_tag_q;
    logic held_vill_q, held_rs1_x0_q;
    logic [7:0] held_vtype_q;
    logic [15:0] held_vlmax_q, held_vl_q;
    logic [3:0] held_zvvm;
    assign vcfg_kill = held_valid_q && (i_flush || (i_flush_en && is_younger(
        held_tag_q, i_flush_tag, i_rob_head_tag
    )));
    always_ff @(posedge i_clk) begin
      if (!i_rst_n) held_valid_q <= 1'b0;
      else if (vcfg_kill || i_vcfg_accepted) held_valid_q <= 1'b0;
      else if (vcfg_start) held_valid_q <= 1'b1;
      if (vcfg_start && !held_valid_q) begin
        held_tag_q <= i_rs_issue.rob_tag;
        held_vill_q <= vill;
        held_vtype_q <= vtype;
        held_rs1_x0_q <= rs1_x0;
        held_vlmax_q <= vlmax;
        held_vl_q <= vl;
      end
    end
    if (riscv_pkg::zvvm_state_enabled(VECTOR, VLEN)) begin : gen_vcfg_zvvm
      logic [3:0] held_zvvm_q;
      always_ff @(posedge i_clk) begin
        if (vcfg_start && !held_valid_q)
          held_zvvm_q <= {vcfg_written, vcfg_bs, vcfg_altfmt_a, vcfg_altfmt_b};
      end
      assign held_zvvm = held_zvvm_q;
    end else begin : gen_no_vcfg_zvvm
      assign held_zvvm = 4'b0;
    end
    assign vcfg_busy = held_valid_q;
    always_comb begin
      o_vcfg_record = '0;
      o_vcfg_record.valid = held_valid_q;
      o_vcfg_record.tag = held_tag_q;
      o_vcfg_record.vill = held_vill_q;
      o_vcfg_record.vtype = held_vtype_q;
      o_vcfg_record.written = held_zvvm[3];
      o_vcfg_record.bs = held_zvvm[2];
      o_vcfg_record.altfmt_a = held_zvvm[1];
      o_vcfg_record.altfmt_b = held_zvvm[0];
      o_vcfg_record.rs1_x0 = held_rs1_x0_q;
      o_vcfg_record.vlmax = held_vlmax_q;
      o_vcfg_record.vl = held_vl_q;
      o_vcfg_fu_complete.valid = held_valid_q;
      o_vcfg_fu_complete.tag = held_tag_q;
      o_vcfg_fu_complete.value = riscv_pkg::ValW'(held_vl_q);
      o_vcfg_fu_complete.exception = 1'b0;
      o_vcfg_fu_complete.exc_cause = riscv_pkg::exc_cause_t'('0);
      o_vcfg_fu_complete.fp_flags = riscv_pkg::fp_flags_t'('0);
    end
`ifndef SYNTHESIS
`ifndef FORMAL
    logic vcfg_reset_seen_q = 1'b0;
    always @(posedge i_clk) begin
      if (!i_rst_n) vcfg_reset_seen_q <= 1'b1;
      if (vcfg_reset_seen_q && i_rst_n && is_vcfg && i_rs_issue.valid && held_valid_q) begin
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0)
        else $error("int_muldiv_shim: vector-config op presented while a result is held");
`else
        $error("int_muldiv_shim: vector-config op presented while a result is held");
`endif
      end
    end
`endif
`endif
  end else begin : gen_no_vcfg
    assign vcfg_busy = 1'b0;
    assign o_vcfg_record = '0;
    assign o_vcfg_fu_complete = '0;
  end

  assign o_div_busy = !div_idle || vcfg_busy;
  // With RVY the capability unit's occupancy also holds MUL_RS issue.
  assign o_fu_busy  = mul_busy || (riscv_pkg::RVY && cu_busy);

`ifndef SYNTHESIS
`ifndef FORMAL
  // Simulation checks: the MUL tracker tail must line up with its unit's
  // output valid, and a divide may only be presented while the divider is
  // idle. The RS retires its entry on the issue cycle, so a divide presented
  // while the divider is busy would be lost.
  logic reset_seen_q = 1'b0;
  always @(posedge i_clk) begin
    if (!i_rst_n) reset_seen_q <= 1'b1;
    if (reset_seen_q && i_rst_n) begin
      if (mul_completing && !(mul_trk_rsel[MulPipeDepth-1] == MUL_SEL_CL ? cl_valid :
          SHORT_WORD_OPS &&
          mul_trk_rsel[MulPipeDepth-1] == MUL_SEL_SEXT_W ?
          word_mul_valid :
          MUL_LOW_EARLY && mul_trk_rsel[MulPipeDepth-1] == MUL_SEL_LOW ?
          mul_low_valid : multiplier_valid_output)) begin
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0)
        else $error("int_muldiv_shim: MUL tracker/data pipeline mismatch");
`else
        $error("int_muldiv_shim: MUL tracker/data pipeline mismatch");
`endif
      end
      if (DIRECT_MUL && mul_completing && !i_flush && !mul_push_entry_flush_young &&
          !i_mul_accepted) begin
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0)
        else $error("int_muldiv_shim: direct MUL result was not accepted");
`else
        $error("int_muldiv_shim: direct MUL result was not accepted");
`endif
      end
      if (is_div && i_rs_issue.valid && !div_idle) begin
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0)
        else
          $error(
              "int_muldiv_shim: divide issue of tag %0d while the divider is busy",
              i_rs_issue.rob_tag
          );
`else
        $error("int_muldiv_shim: divide issue of tag %0d while the divider is busy",
               i_rs_issue.rob_tag);
`endif
      end
      // RVY: MUL_RS holds issue while o_fu_busy is set, which includes the
      // capability unit's occupancy; an operation issued to a busy unit
      // would be lost.
      if (riscv_pkg::RVY && riscv_pkg::rvy_is_cu_op(i_rs_issue.op) && i_rs_issue.valid && cu_busy)
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error(
            "int_muldiv_shim: capability operation of tag %0d issued while the unit is busy",
            i_rs_issue.rob_tag
        );
    end
  end
`endif
`endif

`ifdef FORMAL
  logic f_past_valid = 1'b0;
  // Valid histories of the multipliers, which flushes do not affect. The
  // per-stage assertions below tie each live tracker entry to the unit
  // holding its operation, which makes tail/data alignment inductive.
  logic [MulPipeDepth-1:0] f_full_mul;
  logic [WordMulDepth-1:0] f_word_mul;
  logic [ClMulDepth-1:0] f_cl_mul;
  logic [TagW-1:0] f_full_tag[MulPipeDepth], f_low_tag[LowMulDepth];
  logic [TagW-1:0] f_word_tag[WordMulDepth], f_cl_tag[ClMulDepth];
  mul_result_sel_e f_full_rsel[MulPipeDepth];
  logic [MulPipeDepth-1:0] f_full_live;
  logic [LowMulDepth-1:0] f_low_live;
  logic [WordMulDepth-1:0] f_word_live;
  logic [ClMulDepth-1:0] f_cl_live;
  always @(posedge i_clk) begin
    f_full_tag[0] <= i_rs_issue.rob_tag;
    f_low_tag[0]  <= i_rs_issue.rob_tag;
    f_word_tag[0] <= i_rs_issue.rob_tag;
    f_cl_tag[0]   <= i_rs_issue.rob_tag;
    case (i_rs_issue.op)
      riscv_pkg::MULH, riscv_pkg::MULHSU, riscv_pkg::MULHU: f_full_rsel[0] <= MUL_SEL_HIGH;
      riscv_pkg::MULW: f_full_rsel[0] <= MUL_SEL_SEXT_W;
      default: f_full_rsel[0] <= MUL_SEL_LOW;
    endcase
    for (int stage = 1; stage < MulPipeDepth; stage++) f_full_rsel[stage] <= f_full_rsel[stage-1];
    for (int stage = 1; stage < MulPipeDepth; stage++) f_full_tag[stage] <= f_full_tag[stage-1];
    for (int stage = 1; stage < LowMulDepth; stage++) f_low_tag[stage] <= f_low_tag[stage-1];
    for (int stage = 1; stage < WordMulDepth; stage++) f_word_tag[stage] <= f_word_tag[stage-1];
    for (int stage = 1; stage < ClMulDepth; stage++) f_cl_tag[stage] <= f_cl_tag[stage-1];
  end
  always @(posedge i_clk) begin
    if (!i_rst_n) begin
      f_full_mul <= '0;
      f_word_mul <= '0;
      f_cl_mul   <= '0;
    end else begin
      f_full_mul <= {f_full_mul[MulPipeDepth-2:0], multiplier_valid_input && !mul_is_short};
      f_word_mul <= (f_word_mul << 1) | WordMulDepth'(multiplier_valid_input && mul_is_short_word);
      f_cl_mul   <= (f_cl_mul << 1) | ClMulDepth'(multiplier_valid_input && mul_is_cl);
    end
  end
  // Independent source histories keep squashed operations dead even when a
  // later issue reuses their ROB tag. Each source advances at its own latency.
  always @(posedge i_clk) begin
    if (!i_rst_n || i_flush) begin
      f_full_live <= '0;
      f_low_live  <= '0;
      f_word_live <= '0;
      f_cl_live   <= '0;
    end else begin
      f_full_live[0] <= multiplier_valid_input && !mul_is_short && !mul_is_low64_early &&
          !(i_flush_en && is_younger(
          i_rs_issue.rob_tag, i_flush_tag, i_rob_head_tag
      ));
      f_low_live[0] <= multiplier_valid_input && mul_is_low64_early && !(i_flush_en && is_younger(
          i_rs_issue.rob_tag, i_flush_tag, i_rob_head_tag
      ));
      f_word_live[0] <= multiplier_valid_input && mul_is_short_word && !(i_flush_en && is_younger(
          i_rs_issue.rob_tag, i_flush_tag, i_rob_head_tag
      ));
      f_cl_live[0] <= multiplier_valid_input && mul_is_cl && !(i_flush_en && is_younger(
          i_rs_issue.rob_tag, i_flush_tag, i_rob_head_tag
      ));
      for (int stage = 1; stage < MulPipeDepth; stage++)
      f_full_live[stage] <= f_full_live[stage-1] && !(i_flush_en && is_younger(
          f_full_tag[stage-1], i_flush_tag, i_rob_head_tag
      ));
      for (int stage = 1; stage < LowMulDepth; stage++)
      f_low_live[stage] <= f_low_live[stage-1] && !(i_flush_en && is_younger(
          f_low_tag[stage-1], i_flush_tag, i_rob_head_tag
      ));
      for (int stage = 1; stage < WordMulDepth; stage++)
      f_word_live[stage] <= f_word_live[stage-1] && !(i_flush_en && is_younger(
          f_word_tag[stage-1], i_flush_tag, i_rob_head_tag
      ));
      for (int stage = 1; stage < ClMulDepth; stage++)
      f_cl_live[stage] <= f_cl_live[stage-1] && !(i_flush_en && is_younger(
          f_cl_tag[stage-1], i_flush_tag, i_rob_head_tag
      ));
    end
  end
  for (genvar stage = 0; stage < MulPipeDepth; stage++) begin : gen_f_mul_owner
    logic f_stage_low, f_stage_word, f_stage_cl;
    if (MUL_LOW_EARLY && stage >= LowMulInsert) begin : gen_stage_low
      assign f_stage_low = f_low_live[stage-LowMulInsert];
    end else begin : gen_no_stage_low
      assign f_stage_low = 1'b0;
    end
    if (stage >= WordMulInsert) begin : gen_stage_word
      assign f_stage_word = f_word_live[stage-WordMulInsert];
    end else begin : gen_no_stage_word
      assign f_stage_word = 1'b0;
    end
    if (stage >= ClMulInsert) begin : gen_stage_cl
      assign f_stage_cl = f_cl_live[stage-ClMulInsert];
    end else begin : gen_no_stage_cl
      assign f_stage_cl = 1'b0;
    end
    if (MUL_LOW_EARLY) begin : gen_owner_low_early
      always @(posedge i_clk) begin
        if (f_past_valid && i_rst_n && mul_trk_valid[stage] && !mul_trk_flushed[stage]) begin
          if (mul_trk_rsel[stage] == MUL_SEL_CL) begin
            if (stage >= ClMulInsert) begin
              assert (f_cl_live[stage-ClMulInsert]);
              assert (mul_trk_tag[stage] == f_cl_tag[stage-ClMulInsert]);
            end else assert (1'b0);
          end else if (SHORT_WORD_OPS && mul_trk_rsel[stage] == MUL_SEL_SEXT_W) begin
            if (stage >= WordMulInsert) begin
              assert (f_word_live[stage-WordMulInsert]);
              assert (mul_trk_tag[stage] == f_word_tag[stage-WordMulInsert]);
            end else assert (1'b0);
          end else if (mul_trk_rsel[stage] == MUL_SEL_LOW) begin
            if (stage >= LowMulInsert) begin
              assert (f_low_live[stage-LowMulInsert]);
              assert (mul_trk_tag[stage] == f_low_tag[stage-LowMulInsert]);
            end else assert (1'b0);
          end else begin
            assert (f_full_live[stage]);
            assert (mul_trk_rsel[stage] == f_full_rsel[stage]);
            assert (mul_trk_tag[stage] == f_full_tag[stage]);
          end
          if (stage < WordMulInsert && stage < ClMulInsert && stage < LowMulInsert)
            assert (f_full_live[stage]);
        end
        if (f_past_valid && i_rst_n) begin
          assert ((mul_trk_valid[stage] && !mul_trk_flushed[stage]) ==
              (f_full_live[stage] || f_stage_low || f_stage_word || f_stage_cl));
          if (stage >= LowMulInsert) assert (!(f_full_live[stage] && f_stage_low));
          if (stage >= WordMulInsert) begin
            assert (!(f_full_live[stage] && f_stage_word));
            if (stage >= LowMulInsert) assert (!(f_stage_low && f_stage_word));
          end
          if (stage >= ClMulInsert) begin
            assert (!(f_full_live[stage] && f_stage_cl));
            if (stage >= LowMulInsert) assert (!(f_stage_low && f_stage_cl));
          end
          if (stage >= WordMulInsert && stage >= ClMulInsert)
            assert (!(f_stage_word && f_stage_cl));
        end
      end
    end else begin : gen_owner_full_only
      always @(posedge i_clk) begin
        if (f_past_valid && i_rst_n && mul_trk_valid[stage] && !mul_trk_flushed[stage]) begin
          if (mul_trk_rsel[stage] == MUL_SEL_CL) begin
            if (stage >= ClMulInsert) begin
              assert (f_cl_live[stage-ClMulInsert]);
              assert (mul_trk_tag[stage] == f_cl_tag[stage-ClMulInsert]);
            end else assert (1'b0);
          end else if (SHORT_WORD_OPS && mul_trk_rsel[stage] == MUL_SEL_SEXT_W) begin
            if (stage >= WordMulInsert) begin
              assert (f_word_live[stage-WordMulInsert]);
              assert (mul_trk_tag[stage] == f_word_tag[stage-WordMulInsert]);
            end else assert (1'b0);
          end else begin
            assert (f_full_live[stage]);
            assert (mul_trk_rsel[stage] == f_full_rsel[stage]);
            assert (mul_trk_tag[stage] == f_full_tag[stage]);
          end
          if (stage < WordMulInsert && stage < ClMulInsert) assert (f_full_live[stage]);
        end
        if (f_past_valid && i_rst_n) begin
          assert ((mul_trk_valid[stage] && !mul_trk_flushed[stage]) ==
              (f_full_live[stage] || f_stage_word || f_stage_cl));
          if (stage >= WordMulInsert) assert (!(f_full_live[stage] && f_stage_word));
          if (stage >= ClMulInsert) assert (!(f_full_live[stage] && f_stage_cl));
          if (stage >= WordMulInsert && stage >= ClMulInsert)
            assert (!(f_stage_word && f_stage_cl));
        end
      end
    end
  end

  // The issue contract MUL_RS's divide gate provides: a divide is presented
  // only while the divider is idle.
  always_comb begin
    if (f_past_valid && i_rst_n) assume (!(is_div && i_rs_issue.valid) || div_idle);
  end

  if (VECTOR) begin : gen_f_vcfg
    // Track the outstanding issue at the port, independently of the unit's
    // start, kill, held and busy signals. A partial flush can kill either
    // the incoming instruction or the one waiting for acceptance.
    logic f_vcfg_issue, f_vcfg_held;
    logic [TagW-1:0] f_vcfg_tag, f_vcfg_age, f_flush_age;
    assign f_vcfg_issue = i_rs_issue.valid && (i_rs_issue.op == riscv_pkg::VSETVLI ||
        i_rs_issue.op == riscv_pkg::VSETIVLI || i_rs_issue.op == riscv_pkg::VSETVL);
    assign f_vcfg_age = (f_vcfg_issue ? i_rs_issue.rob_tag : f_vcfg_tag) - i_rob_head_tag;
    assign f_flush_age = i_flush_tag - i_rob_head_tag;

    always @(posedge i_clk) begin
      if (f_vcfg_issue) f_vcfg_tag <= i_rs_issue.rob_tag;
      if (!i_rst_n) f_vcfg_held <= 1'b0;
      else if (i_flush || (i_flush_en && f_vcfg_age > f_flush_age)) f_vcfg_held <= 1'b0;
      else f_vcfg_held <= f_vcfg_issue || (f_vcfg_held && !i_vcfg_accepted);

      if (f_past_valid && i_rst_n) begin
        // MUL_RS gates VSET with divider busy. The wrapper only accepts
        // a valid completion when the configuration adapter has room.
        assume (!f_vcfg_issue || !o_div_busy);
        assume (!i_vcfg_accepted || o_vcfg_fu_complete.valid);
        p_vcfg_record_valid : assert (o_vcfg_record.valid == f_vcfg_held);
        p_vcfg_complete_valid : assert (o_vcfg_fu_complete.valid == f_vcfg_held);
        if (f_vcfg_held) begin
          p_vcfg_record_tag : assert (o_vcfg_record.tag == f_vcfg_tag);
          p_vcfg_complete_tag : assert (o_vcfg_fu_complete.tag == f_vcfg_tag);
        end
      end
    end
  end

  // Divider flushed-tag discipline: once a flush squashes the watched divide,
  // held or issuing, its tag does not appear on a valid DIV completion again
  // until a new divide starts with the same tag value (a reallocated ROB
  // entry). The proof tracks one arbitrary (anyconst) tag.
  (* anyconst *) logic [TagW-1:0] f_watch_tag;
  logic f_watch_squashed_now, f_watch_dead_q;
  assign f_watch_squashed_now = ((!div_idle && div_tag_q == f_watch_tag) ||
      (is_div && i_rs_issue.valid && i_rs_issue.rob_tag == f_watch_tag)) &&
      (i_flush || (i_flush_en && is_younger(
      f_watch_tag, i_flush_tag, i_rob_head_tag
  )));
  logic [TagW-1:0] f_started_tag;
  always @(posedge i_clk) begin
    if (!i_rst_n) f_watch_dead_q <= 1'b0;
    else if (f_watch_squashed_now) f_watch_dead_q <= 1'b1;
    else if (div_start && i_rs_issue.rob_tag == f_watch_tag) f_watch_dead_q <= 1'b0;
    if (div_start && div_idle) f_started_tag <= i_rs_issue.rob_tag;
  end

  always @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid)
      assume (!i_rst_n);
      else assume (i_rst_n);
    if (f_past_valid && i_rst_n) begin
`ifndef F_MULDIV_ALIGNMENT
      // Check occupancy bound separately from multiplier pipeline alignment:
      // buffered mode bounds live tracker plus FIFO entries to MulFifoDepth;
      // direct mode has no FIFO and bounds live tracker entries to MulPipeDepth.
      if (DIRECT_MUL) begin
        assert (mul_total_occupancy <= 6'(MulPipeDepth));
        if (is_mul && !mul_is_short && !mul_is_low64_early) assert (!mul_busy);
        if (mul_total_occupancy == 6'(MulPipeDepth)) assert (o_mul_fu_complete.valid);
      end else begin
        assert (mul_total_occupancy <= 6'(MulFifoDepth));
      end
      // No live entry shifts into the stage a short multiply enters.
      if (multiplier_valid_input && mul_is_short)
        assert (mul_is_cl ? !mul_trk_valid[ClMulInsert-1] || mul_trk_flushed[ClMulInsert-1] :
                !mul_trk_valid[WordMulInsert-1] || mul_trk_flushed[WordMulInsert-1]);
      // Divider: busy until its result is taken, a completion carries the tag
      // of the divide that started last, and a squashed divide never completes.
      // A held vector configuration also blocks issue on this port.
      p_div_busy : assert (o_div_busy == (!div_idle || o_vcfg_record.valid));
      // With RVY the completion port also carries the capability unit's results.
      assert (!o_div_fu_complete.valid || o_div_busy || (riscv_pkg::RVY && cu_complete.valid));
      if ($past(i_rst_n) && $past(div_kill)) assert (div_idle);
      if (!div_idle) assert (div_tag_q == f_started_tag);
      if (f_watch_dead_q && !div_idle) assert (div_tag_q != f_watch_tag);
      // A divide's completion (with RVY the port also carries the capability
      // unit's, whose tags this watch does not follow).
      if (f_watch_dead_q && o_div_fu_complete.valid && !(riscv_pkg::RVY && !div_done))
        assert (o_div_fu_complete.tag != f_watch_tag);
`else
      // Each surviving completion must select the matching multiplier's result.
      assert (f_full_mul[MulPipeDepth-1] == multiplier_valid_output);
      assert (f_word_mul[WordMulDepth-1] == word_mul_valid);
      assert (f_cl_mul[ClMulDepth-1] == cl_valid);
      if (mul_completing && mul_trk_rsel[MulPipeDepth-1] == MUL_SEL_CL)
        assert (mul_fifo_value_wr_data == cl_result);
      if (mul_completing)
        assert (mul_trk_rsel[MulPipeDepth-1] == MUL_SEL_CL ? cl_valid :
            SHORT_WORD_OPS && mul_trk_rsel[MulPipeDepth-1] == MUL_SEL_SEXT_W ?
            word_mul_valid :
            MUL_LOW_EARLY && mul_trk_rsel[MulPipeDepth-1] == MUL_SEL_LOW ?
            mul_low_valid : multiplier_valid_output);
`endif
      if (DIRECT_MUL) begin
        assert (o_mul_fu_complete.valid == (f_full_live[MulPipeDepth-1] ||
            (MUL_LOW_EARLY && f_low_live[LowMulDepth-1]) ||
            f_word_live[WordMulDepth-1] || f_cl_live[ClMulDepth-1]));
        // INT_RS captures the preview on the edge before completion.
        if (o_mul_fu_complete.valid) assert (o_mul_fu_complete.tag == $past(o_mul_next_tag));
        if (f_full_live[MulPipeDepth-1]) begin
          assert (o_mul_fu_complete.tag == f_full_tag[MulPipeDepth-1]);
          case (f_full_rsel[MulPipeDepth-1])
            MUL_SEL_HIGH:
            assert (o_mul_fu_complete.value == riscv_pkg::ValW'(mul_product[2*MulXlen-1:MulXlen]));
            MUL_SEL_SEXT_W:
            // The carrier holds the sign-extended word zero-extended to ValW.
            assert (o_mul_fu_complete.value == riscv_pkg::ValW'(
                $unsigned(riscv_pkg::FLEN'($signed(mul_product[31:0])))));
            default: assert (o_mul_fu_complete.value == riscv_pkg::ValW'(mul_product[MulXlen-1:0]));
          endcase
        end
        if (f_word_live[WordMulDepth-1]) begin
          assert (o_mul_fu_complete.tag == f_word_tag[WordMulDepth-1]);
          assert (o_mul_fu_complete.value == riscv_pkg::ValW'(
              $unsigned(riscv_pkg::FLEN'($signed(word_mul_product[31:0])))));
        end
        if (f_cl_live[ClMulDepth-1]) begin
          assert (o_mul_fu_complete.tag == f_cl_tag[ClMulDepth-1]);
          assert (o_mul_fu_complete.value == riscv_pkg::ValW'(cl_result));
        end
        if (o_mul_fu_complete.valid)
          assert (!o_mul_fu_complete.exception && o_mul_fu_complete.fp_flags == '0);
      end
      cover (mul_completing && mul_trk_rsel[MulPipeDepth-1] == MUL_SEL_SEXT_W);
      cover (mul_completing && mul_trk_rsel[MulPipeDepth-1] == MUL_SEL_CL);
      cover (mul_is_short && mul_busy && mul_total_occupancy < 4);
      cover (o_div_fu_complete.valid && !i_div_accepted);
      cover (div_kill && !o_div_fu_complete.valid);
      cover (multiplier_valid_input && o_div_busy);
      if (VECTOR) begin
        c_vcfg_stalled :
        cover (div_idle && o_div_busy && o_vcfg_record.valid && !i_vcfg_accepted &&
               !i_flush && !i_flush_en && $past(
            i_rst_n && o_vcfg_record.valid && !i_vcfg_accepted && !i_flush && !i_flush_en
        ));
        c_vcfg_handoff :
        cover (div_idle && o_div_busy && o_vcfg_record.valid && i_vcfg_accepted &&
               !i_flush && !i_flush_en && $past(
            i_rst_n && i_rs_issue.valid &&
               i_rs_issue.op == riscv_pkg::VSETVL && !o_div_busy && !i_flush && !i_flush_en
        ));
      end
      if (SHORT_WORD_OPS && ClMulInsert > WordMulInsert) begin
        // A word product in the preceding slot blocks a carry-less issue.
        // The two products can then leave in consecutive cycles.
        cover (mul_is_cl && mul_busy && mul_total_occupancy < 4 &&
            f_word_live[WordMulDepth-ClMulDepth-1]);
        cover (multiplier_valid_input && mul_is_cl && f_word_live[WordMulDepth-ClMulDepth]);
        cover (f_cl_live[ClMulDepth-1] && $past(f_word_live[WordMulDepth-1]));
      end
      if (SHORT_WORD_OPS && WordMulDepth == ClMulDepth) begin
        // Both operations enter the tail directly, in either order.
        cover (f_word_live[0] && $past(f_cl_live[0]));
        cover (f_cl_live[0] && $past(f_word_live[0]));
        cover (f_word_live[0] && $past(f_cl_live[0]) && multiplier_valid_input && mul_is_cl);
      end
      if (SHORT_WORD_OPS && WordMulInsert > ClMulInsert) begin
        // A carry-less multiply holds off a MULW for one cycle. The next cycle
        // takes it, and their products leave the tail in consecutive cycles.
        cover (mul_is_short_word && mul_busy && mul_total_occupancy < 4 && f_cl_live[ClMulDepth-2]);
        cover (multiplier_valid_input && mul_is_short_word && f_cl_live[ClMulDepth-1]);
        cover (f_word_live[WordMulDepth-1] && $past(f_cl_live[ClMulDepth-1]));
      end
      if (DIRECT_MUL) begin
        // Occupancy 5 admitted without stalling, full-depth occupancy 6
        // accepting a seventh 6-stage multiply as the tail completes,
        // overwriting a flushed predecessor stage on a short multiply, and a
        // partial flush across ROB tag wrap (31->0) at occupancy >= 5 with a
        // surviving tail completion.
        cover (mul_total_occupancy == 6'd5 && multiplier_valid_input);
        cover (mul_total_occupancy == 6'(MulPipeDepth) && o_mul_fu_complete.valid &&
            multiplier_valid_input && !mul_is_short && !mul_is_low64_early);
        cover (multiplier_valid_input && mul_is_cl &&
            mul_trk_valid[ClMulInsert-1] && mul_trk_flushed[ClMulInsert-1]);
        cover (mul_total_occupancy >= 6'd5 && o_mul_fu_complete.valid &&
            !i_flush && i_flush_en && (i_flush_tag < i_rob_head_tag) &&
            !mul_push_entry_flush_young);
      end
    end
  end

  if (MUL_LOW_EARLY) begin : gen_f_low_early_checks
    always @(posedge i_clk) begin
      if (f_past_valid && i_rst_n) begin
`ifndef F_MULDIV_ALIGNMENT
        // No live entry shifts into stage 2 when a 4-stage MUL enters.
        if (multiplier_valid_input && mul_is_low64_early)
          assert (!mul_trk_valid[LowMulInsert-1] || mul_trk_flushed[LowMulInsert-1]);
`else
        assert (f_full_mul[LowMulDepth-1] == mul_low_valid);
        if (mul_completing && mul_trk_rsel[MulPipeDepth-1] == MUL_SEL_LOW)
          assert (mul_fifo_value_wr_data == riscv_pkg::FLEN'(mul_product_low_early));
`endif
        // A 6-stage multiply holds off a 4-stage MUL for one cycle. The next
        // cycle takes it, and their products leave in consecutive cycles.
        cover (mul_is_low64_early && mul_busy && mul_total_occupancy < 4 && f_full_live[1]);
        cover (multiplier_valid_input && mul_is_low64_early && f_full_live[2]);
        cover (f_low_live[LowMulDepth-1] && $past(f_full_live[MulPipeDepth-1]));
      end
    end
    if (DIRECT_MUL) begin : gen_f_low_early_direct
      always @(posedge i_clk) begin
        if (f_past_valid && i_rst_n) begin
`ifndef F_MULDIV_ALIGNMENT
          if (is_mul && mul_is_low64_early &&
              (!mul_trk_valid[LowMulInsert-1] || mul_trk_flushed[LowMulInsert-1]))
            assert (!mul_busy);
`endif
          if (f_low_live[LowMulDepth-1]) begin
            assert (o_mul_fu_complete.tag == f_low_tag[LowMulDepth-1]);
            assert (o_mul_fu_complete.value == riscv_pkg::FLEN'(mul_product_low_early));
          end
          // Four consecutive 4-stage MULs in flight admitting a fifth on the
          // tail-completion cycle, and a 4-stage MUL overwriting a flushed
          // stage-1 entry without stalling.
          cover ((&f_low_live) && o_mul_fu_complete.valid &&
              multiplier_valid_input && mul_is_low64_early);
          cover (multiplier_valid_input && mul_is_low64_early &&
              mul_trk_valid[1] && mul_trk_flushed[1]);
        end
      end
    end
  end
`endif

endmodule : int_muldiv_shim
