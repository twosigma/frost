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

// Two executions share instruction/control streams but no operand values.
// Reset is initially asserted; subsequent resets, stalls and flushes are free.
module zkt_scalar_formal #(
    parameter bit MULTIPLY = 1'b0,
    parameter bit HINT = 1'b0,
    parameter bit DIRECT = 1'b0,
    parameter bit SHORT = 1'b1
) (
    input logic i_clk
);
  (* anyseq *) logic rst, flush, flush_en, grant, writes_hint, input_younger;
  (* anyseq *) logic [riscv_pkg::ReorderBufferTagWidth-1:0] flush_tag, head_tag;
  (* anyseq *) riscv_pkg::rs_issue_t control;
  (* anyseq *) logic [1:0][riscv_pkg::FLEN-1:0] src1, src2, src3;
  (* anyseq *)logic [1:0][63:0] immediate;
  (* anyseq *)logic [1:0][ 5:0] shift_hint;
  localparam bit Alu2Depth2 = !MULTIPLY && HINT;
  logic [1:0] busy, pending, full;
  riscv_pkg::fu_complete_t result[2], complete[2];
  logic started = 1'b0;
  logic [1:0] div_busy, is_cl;
  logic [1:0][riscv_pkg::ReorderBufferTagWidth-1:0] next_tag;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] witness_tag_q;
  logic first_mul_q, isolated_mul_q, issued_q, completed_q;
  logic buffered_different_q, slot1_different_q, stalled_q, result_different, granted;
  assign result_different = MULTIPLY ?
      (isolated_mul_q && result[0].valid && result[0].tag == witness_tag_q) :
      (control.op == riscv_pkg::ADD && !control.use_imm && control.valid && writes_hint &&
       result[0].valid && src1[0] != src1[1] && src2[0] != src2[1]);
  assign granted = complete[0].valid && complete[1].valid && (DIRECT || grant) &&
      !flush && !flush_en && (!MULTIPLY ||
      (complete[0].tag == witness_tag_q && complete[1].tag == witness_tag_q &&
       complete[0].value[0] != complete[1].value[0]));
  wire czero_difference = granted && !pending[0] && !control.use_imm &&
      src1[0] != src1[1] && src2[0] == 0 && src2[1] != 0 &&
      complete[0].value != complete[1].value;
  logic [1:0] seen_ops;
  logic mul_op;
  assign mul_op = control.op inside {
    riscv_pkg::MUL, riscv_pkg::MULH, riscv_pkg::MULHSU, riscv_pkg::MULHU,
    riscv_pkg::MULW, riscv_pkg::CLMUL, riscv_pkg::CLMULH, riscv_pkg::CLMULR
  };
  always_comb begin
    if (!started) assume (rst);
    if (MULTIPLY) assume (mul_op);
  end
  for (genvar c = 0; c < 2; c++) begin : gen_copy
    riscv_pkg::rs_issue_t issue;
    always_comb begin
      issue = control;
      issue.src1_value = src1[c];
      issue.src2_value = src2[c];
      issue.src3_value = src3[c];
      issue.imm = immediate[c];
    end
    if (MULTIPLY) begin : gen_mul
      int_muldiv_shim #(
          .VECTOR(1'b1),
          .SHORT_WORD_OPS(SHORT),
          .DIRECT_MUL(DIRECT)
      ) dut (
          .i_clk(i_clk),
          .i_rst_n(!rst),
          .i_rs_issue(issue),
          .o_mul_fu_complete(result[c]),
          .o_div_fu_complete(),
          .o_vcfg_fu_complete(),
          .o_vcfg_record(),
          .o_fu_busy(busy[c]),
          .o_div_busy(div_busy[c]),
          .o_mul_is_cl(is_cl[c]),
          .o_mul_next_tag(next_tag[c]),
          .i_flush(flush),
          .i_flush_en(flush_en),
          .i_flush_tag(flush_tag),
          .i_rob_head_tag(head_tag),
          .i_mul_accepted(DIRECT || !pending[c]),
          .i_div_accepted(1'b1),
          .i_vcfg_accepted(1'b1)
      );
    end else begin : gen_alu
      int_alu_shim #(
          .USE_SHIFT_AMOUNT_HINT(HINT)
      ) dut (
          .i_clk(i_clk),
          .i_rst_n(!rst),
          .i_rs_issue(issue),
          .i_issue_writes_cdb_hint(writes_hint),
          .i_shift_amount_hint(shift_hint[c]),
          .o_fu_complete(result[c]),
          .o_fu_busy(busy[c])
      );
    end
    fu_cdb_adapter #(
        .DEPTH(Alu2Depth2 ? 2 : 1),
        .ALLOW_GRANT_REFILL(!MULTIPLY),
        .ALLOW_GRANT_REFILL_PAYLOAD_WRITE(MULTIPLY || Alu2Depth2),
        .INPUT_YOUNGER_PRECOMPUTED(Alu2Depth2),
        .ALWAYS_GRANTED(MULTIPLY && DIRECT)
    ) adapter (
        .i_clk(i_clk),
        .i_rst_n(!rst),
        .i_fu_result(result[c]),
        .i_fu_result_younger(input_younger),
        .o_fu_complete(complete[c]),
        .o_held_value(),
        .i_grant(DIRECT || grant),
        .o_result_pending(pending[c]),
        .o_result_full(full[c]),
        .i_flush(flush),
        .i_flush_en(flush_en),
        .i_flush_tag(flush_tag),
        .i_rob_head_tag(head_tag)
    );
  end
  always_ff @(posedge i_clk) begin
    started <= 1'b1;
    if (rst) begin
      first_mul_q <= 1'b1;
      isolated_mul_q <= 1'b0;
      issued_q <= 1'b0;
      completed_q <= 1'b0;
      seen_ops <= '0;
      buffered_different_q <= 1'b0;
      slot1_different_q <= 1'b0;
      stalled_q <= 1'b0;
    end else begin
      // Only witness the first product after reset. A second launch before
      // the first FU return invalidates the witness. The shim can launch
      // while the adapter is full, so track every accepted issue here.
      if (MULTIPLY && control.valid && !busy[0]) begin
        first_mul_q <= 1'b0;
        if (first_mul_q) witness_tag_q <= control.rob_tag;
        isolated_mul_q <= first_mul_q && control.op == riscv_pkg::MUL &&
            src1[0][0] != src1[1][0] && src2[0][0] != src2[1][0];
      end
      if (flush || flush_en || result[0].valid) isolated_mul_q <= 1'b0;
      if (control.valid && !busy[0] && !full[0] && !flush && !flush_en) begin
        issued_q <= 1'b1;
      end
      // Associate bypass completions and held results with their own operands.
      if (flush || flush_en) begin
        issued_q <= 1'b0;
        buffered_different_q <= 1'b0;
        slot1_different_q <= 1'b0;
        stalled_q <= 1'b0;
      end else begin
        if (Alu2Depth2) begin
          if (!pending[0]) begin
            buffered_different_q <= result[0].valid && !grant && result_different;
            slot1_different_q <= 1'b0;
            stalled_q <= 1'b0;
          end else if (!full[0]) begin
            if (grant) begin
              buffered_different_q <= result[0].valid && result_different;
              slot1_different_q <= 1'b0;
              stalled_q <= 1'b0;
            end else begin
              if (buffered_different_q) stalled_q <= 1'b1;
              if (result[0].valid) slot1_different_q <= result_different;
            end
          end else if (grant) begin
            buffered_different_q <= slot1_different_q;
            slot1_different_q <= 1'b0;
            stalled_q <= slot1_different_q;
          end else if (buffered_different_q) begin
            stalled_q <= 1'b1;
          end
        end else begin
          if (!pending[0] || grant) begin
            buffered_different_q <= result[0].valid && result_different;
            stalled_q <= 1'b0;
          end
          if (pending[0] && !grant && buffered_different_q) stalled_q <= 1'b1;
          // The single-entry ALU adapter writes its payload on every valid FU
          // input, even while pending. Discard the old witness on overwrite/refill.
          if (!MULTIPLY && pending[0] && result[0].valid) begin
            buffered_different_q <= 1'b0;
            stalled_q <= 1'b0;
          end
        end
        if (granted && (pending[0] ? buffered_different_q : result_different)) completed_q <= 1'b1;
      end
      if (MULTIPLY && result[0].valid) seen_ops <= {seen_ops[0], 1'b1};
    end
    if (started && !rst) begin
      assert (busy[0] == busy[1]);
      assert (pending[0] == pending[1]);
      assert (full[0] == full[1]);
      assert (result[0].valid == result[1].valid);
      assert (complete[0].valid == complete[1].valid);
      if (result[0].valid) assert (result[0].tag == result[1].tag);
      if (complete[0].valid) assert (complete[0].tag == complete[1].tag);
      if (MULTIPLY) begin
        assert (div_busy[0] == div_busy[1]);
        if (DIRECT) begin
          // INT_RS captures this tag before the product is offered.
          assert (next_tag[0] == next_tag[1]);
          if (result[0].valid) begin
            assert (is_cl[0] == is_cl[1]);
            assert (result[0].tag == $past(next_tag[0]));
          end
        end
      end
      cover (completed_q && !flush && !flush_en);
      cover (completed_q && control.valid && !busy[0]);
      cover (completed_q && flush_en);
      cover (completed_q && flush);
      if (!MULTIPLY) cover (granted && !pending[0] && result_different && result[0].valid);
      // Both Zicond conditions and both Zbkx permutations change the value.
      if (!MULTIPLY) begin
        cover (czero_difference && control.op == riscv_pkg::CZERO_EQZ);
        cover (czero_difference && control.op == riscv_pkg::CZERO_NEZ);
        cover (result[0].valid && control.op == riscv_pkg::XPERM4 &&
            result[0].value != result[1].value);
        cover (result[0].valid && control.op == riscv_pkg::XPERM8 &&
            result[0].value != result[1].value);
      end
      if (!DIRECT) begin
        cover (pending[0] && !grant && completed_q && !flush && !flush_en);
        cover (granted && pending[0] && stalled_q && buffered_different_q &&
            (MULTIPLY || complete[0].value != complete[1].value));
      end
      if (Alu2Depth2) begin
        cover (granted && full[0] && buffered_different_q && slot1_different_q &&
            complete[0].value != complete[1].value);
      end
      if (MULTIPLY) begin
        cover (seen_ops[1]);
        cover (busy[0] && issued_q);
      end
    end
  end
endmodule
