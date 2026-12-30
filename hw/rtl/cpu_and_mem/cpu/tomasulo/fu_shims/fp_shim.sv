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
 * FP shim (CDB slot 4, FP_RS)
 *
 * Starts each FP_RS issue on fp_engine, which runs every FP compute operation
 * one at a time, and packs the engine's result into fu_complete_t for the CDB
 * adapter. One tag register tracks the operation in the engine. o_fu_busy is
 * high whenever a nonsquashed operation occupies the engine, its result cycle
 * included. The wrapper also stops FP_RS while the adapter holds a result,
 * so the engine's one-cycle result always finds the adapter free.
 *
 * A full flush, or a partial flush that covers the operation (the ROB-age
 * compare the rest of the back end uses), kills it in the engine, which is
 * idle again on the next cycle. With LAUNCH_SQUASH=0, an issue the same flush
 * covers never starts.
 * A flush in the result cycle itself is left to the adapter, which sees the
 * same flush.
 *
 * With LAUNCH_SQUASH, a flushed issue starts and a registered squash bit
 * kills it in its first decode cycle. There is no valid completion, and
 * o_fu_busy stays low. Fast operations may write result and flag registers
 * during that cycle. The engine cannot take an issue then, so
 * LAUNCH_SQUASH requires a bubble after a flushed issue. FP_RS provides it:
 * the flush clears the squashed stage2 packet and blocks refill.
 *
 * Half-precision operations arrive as their single-precision member of
 * instr_op_e. The format bit of the instruction, in jalr_imm, tells every
 * unit below to compute them at half precision.
 *
 * PIPELINE also sends every FDIV and FSQRT to fp_div_unit (radix-16 divide
 * and radix-8 square root), which shares the engine's tag, kill, busy and
 * completion: one of the two holds an operation at a time.
 *
 * PIPELINE sends FADD, FSUB, FMUL and the FMA forms (fp_op_fma) to
 * fp_fma_pipe and the 2-cycle scalar fast operations (fp_op_fast: FSGNJ/N/X,
 * FMIN/FMAX/FMINM/FMAXM, FEQ/FLT/FLE/FLTQ/FLEQ, FCLASS, FMV.X.*, FMV.*.X,
 * FLI.* and VARITH_F across .H/.S/.D) to an inlined 2-stage fast pipeline
 * (FastDepth = 2), one per cycle, while fp_engine/fp_div_unit keep only the
 * multi-cycle blocking operations (FDIV, FSQRT, FCVT, FCVTMOD, FROUND).
 * FP_RS presents an engine operation only while the engine is idle (its
 * divide gate on o_fu_busy and the engine adapter), and a pipelined operation
 * whenever o_pipe_busy is low, so both FMA and fast operations pass a running
 * divide, square root or conversion.
 *
 * Separate trackers carry each operation's valid bit, ROB tag and flushed bit
 * for fp_fma_pipe (PipeDepth = riscv_pkg::FpPipeDepth) and the fast pipeline
 * (FastDepth = 2); a flush marks entries and they leave the tail without a
 * completion. Unflushed FMA tail results write directly into the shared
 * 16-entry result FIFO (LUTRAM payload, CDB slot 6). Unflushed fast-pipe tail
 * results also write directly into the result FIFO write port when the FMA
 * tail is not live and the 8-entry fast skid FIFO is empty; otherwise they
 * enter the fast skid FIFO and drain into the result FIFO write port whenever
 * the FMA tail is not live. Flushed skid heads drop without pushing the
 * result FIFO. Because at most one pipelined operation launches per cycle,
 * skid occupancy never exceeds PipeDepth - FastDepth = 5 entries. Keeping the
 * merge strictly on the result FIFO write port preserves the registered
 * o_pipe_complete read path unchanged. A registered credit, o_pipe_busy,
 * bounds the next-state sum of both trackers, the fast skid FIFO and the
 * result FIFO within FifoDepth, so neither FIFO can overflow.
 *
 * Forward wake: in the cycle before an operation's result reaches the tail
 * register, o_fwd_wake_valid and o_fwd_wake_tag name it (unflushed), and in
 * the next cycle o_fwd_value is its result. An unflushed FMA entry in
 * PipeDepth - 2 has priority; otherwise an unflushed fast-pipe entry in
 * FastDepth - 2 is offered whenever the fast skid FIFO is empty and no
 * simultaneous live FMA/fast tail collision will push into it on this edge,
 * which guarantees that any surviving fast offer bypasses the skid FIFO
 * directly into the result FIFO next cycle. FP_RS uses the pair to issue a
 * dependent operation so that it reads the result straight from the selected
 * tail register (7 cycles for FMA, 2 cycles for a direct-path fast operation).
 * The CDB broadcast still follows through the FIFO.
 */
module fp_shim #(
    parameter bit LAUNCH_SQUASH = 1'b0,
    parameter bit PIPELINE = 1'b0
) (
    input logic i_clk,
    input logic i_rst_n,

    // From FP_RS (issue output)
    input riscv_pkg::rs_issue_t i_rs_issue,

    // FU completion to CDB adapter
    output riscv_pkg::fu_complete_t o_fu_complete,

    // The engine holds a nonsquashed operation
    output logic o_fu_busy,

    // PIPELINE: FIFO head to the pipeline's CDB adapter, and its pop
    output riscv_pkg::fu_complete_t o_pipe_complete,
    input  logic                    i_pipe_accepted,

    // PIPELINE: no credit for another pipelined operation (registered)
    output logic o_pipe_busy,
    // PIPELINE: operations remain in the tracker or result FIFO.
    output logic o_pipe_active,

    // PIPELINE: forward wake (tag one cycle ahead of the tail value)
    output logic                                        o_fwd_wake_valid,
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_fwd_wake_tag,
    output logic [                 riscv_pkg::FLEN-1:0] o_fwd_value,

    // Pipeline flush (full)
    input logic i_flush,

    // Pipeline flush (partial): kill an operation younger than the tag
    input logic                                        i_flush_en,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_flush_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_rob_head_tag
);

`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (!i_rst_n) reset_seen_q <= 1'b1;
`endif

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

  logic eng_idle, eng_done;
  logic [riscv_pkg::FLEN-1:0] eng_result;
  riscv_pkg::fp_flags_t eng_flags;
  logic [TagW-1:0] tag_q;

  logic launch_flushed, start, kill, squash_q;
  assign launch_flushed = i_flush || (i_flush_en && is_younger(
      i_rs_issue.rob_tag, i_flush_tag, i_rob_head_tag
  ));

  // With PIPELINE, the engine takes only the operations the pipelines do not.
  // FP_RS's engine gate (FP_ENGINE_GATE) uses the same combined list.
  function automatic logic fp_op_fma(input riscv_pkg::instr_op_e op);
    case (op)
      riscv_pkg::FADD_S, riscv_pkg::FSUB_S, riscv_pkg::FMUL_S, riscv_pkg::FMADD_S,
      riscv_pkg::FMSUB_S, riscv_pkg::FNMADD_S, riscv_pkg::FNMSUB_S, riscv_pkg::FADD_D,
      riscv_pkg::FSUB_D, riscv_pkg::FMUL_D, riscv_pkg::FMADD_D, riscv_pkg::FMSUB_D,
      riscv_pkg::FNMADD_D, riscv_pkg::FNMSUB_D:
      fp_op_fma = 1'b1;
      default: fp_op_fma = 1'b0;
    endcase
  endfunction

  function automatic logic fp_op_fast(input riscv_pkg::instr_op_e op);
    case (op)
      riscv_pkg::FSGNJ_S, riscv_pkg::FSGNJN_S, riscv_pkg::FSGNJX_S,
      riscv_pkg::FSGNJ_D, riscv_pkg::FSGNJN_D, riscv_pkg::FSGNJX_D,
      riscv_pkg::FMIN_S, riscv_pkg::FMAX_S, riscv_pkg::FMIN_D, riscv_pkg::FMAX_D,
      riscv_pkg::FMINM_S, riscv_pkg::FMAXM_S, riscv_pkg::FMINM_D, riscv_pkg::FMAXM_D,
      riscv_pkg::FEQ_S, riscv_pkg::FLT_S, riscv_pkg::FLE_S,
      riscv_pkg::FEQ_D, riscv_pkg::FLT_D, riscv_pkg::FLE_D,
      riscv_pkg::FLTQ_S, riscv_pkg::FLEQ_S, riscv_pkg::FLTQ_D, riscv_pkg::FLEQ_D,
      riscv_pkg::FCLASS_S, riscv_pkg::FCLASS_D,
      riscv_pkg::FMV_X_W, riscv_pkg::FMV_X_D, riscv_pkg::FMV_X_H, riscv_pkg::VARITH_F,
      riscv_pkg::FMV_W_X, riscv_pkg::FMV_D_X, riscv_pkg::FMV_H_X,
      riscv_pkg::FLI_S, riscv_pkg::FLI_D, riscv_pkg::FLI_H:
      fp_op_fast = 1'b1;
      default: fp_op_fast = 1'b0;
    endcase
  endfunction

  function automatic logic fp_op_pipelined(input riscv_pkg::instr_op_e op);
    fp_op_pipelined = fp_op_fma(op) || fp_op_fast(op);
  endfunction

  typedef enum logic [2:0] {
    FAST_MVXF   = 3'd0,
    FAST_MVFX   = 3'd1,
    FAST_SGNJ   = 3'd2,
    FAST_CLASS  = 3'd3,
    FAST_CMP    = 3'd4,
    FAST_MINMAX = 3'd5
  } fast_cls_e;

  typedef struct packed {
    fast_cls_e  cls;
    logic [1:0] fn;
    logic       is_d;
    logic       is_h;
    logic       int_w;
    logic       alt;
  } fast_dec_t;

  typedef struct packed {
    logic sign;
    logic zero;
    logic infinite;
    logic nan;
    logic snan;
    logic exp_zero;
    logic box_ok;
  } fast_class_t;

  function automatic fast_dec_t fast_decode_op(input riscv_pkg::instr_op_e op, input logic half);
    fast_dec_t d;
    begin
      d = '0;
      case (op)
        riscv_pkg::FSGNJ_S: d.cls = FAST_SGNJ;
        riscv_pkg::FSGNJN_S: begin
          d.cls = FAST_SGNJ;
          d.fn  = 2'd1;
        end
        riscv_pkg::FSGNJX_S: begin
          d.cls = FAST_SGNJ;
          d.fn  = 2'd2;
        end
        riscv_pkg::FSGNJ_D: begin
          d.cls  = FAST_SGNJ;
          d.is_d = 1'b1;
        end
        riscv_pkg::FSGNJN_D: begin
          d.cls  = FAST_SGNJ;
          d.fn   = 2'd1;
          d.is_d = 1'b1;
        end
        riscv_pkg::FSGNJX_D: begin
          d.cls  = FAST_SGNJ;
          d.fn   = 2'd2;
          d.is_d = 1'b1;
        end
        riscv_pkg::FMIN_S: d.cls = FAST_MINMAX;
        riscv_pkg::FMAX_S: begin
          d.cls = FAST_MINMAX;
          d.fn  = 2'd1;
        end
        riscv_pkg::FMIN_D: begin
          d.cls  = FAST_MINMAX;
          d.is_d = 1'b1;
        end
        riscv_pkg::FMAX_D: begin
          d.cls  = FAST_MINMAX;
          d.fn   = 2'd1;
          d.is_d = 1'b1;
        end
        riscv_pkg::FMINM_S: begin
          d.cls = FAST_MINMAX;
          d.alt = 1'b1;
        end
        riscv_pkg::FMAXM_S: begin
          d.cls = FAST_MINMAX;
          d.fn  = 2'd1;
          d.alt = 1'b1;
        end
        riscv_pkg::FMINM_D: begin
          d.cls  = FAST_MINMAX;
          d.alt  = 1'b1;
          d.is_d = 1'b1;
        end
        riscv_pkg::FMAXM_D: begin
          d.cls  = FAST_MINMAX;
          d.fn   = 2'd1;
          d.alt  = 1'b1;
          d.is_d = 1'b1;
        end
        riscv_pkg::FEQ_S: d.cls = FAST_CMP;
        riscv_pkg::FLT_S: begin
          d.cls = FAST_CMP;
          d.fn  = 2'd1;
        end
        riscv_pkg::FLE_S: begin
          d.cls = FAST_CMP;
          d.fn  = 2'd2;
        end
        riscv_pkg::FEQ_D: begin
          d.cls  = FAST_CMP;
          d.is_d = 1'b1;
        end
        riscv_pkg::FLT_D: begin
          d.cls  = FAST_CMP;
          d.fn   = 2'd1;
          d.is_d = 1'b1;
        end
        riscv_pkg::FLE_D: begin
          d.cls  = FAST_CMP;
          d.fn   = 2'd2;
          d.is_d = 1'b1;
        end
        riscv_pkg::FLTQ_S: begin
          d.cls = FAST_CMP;
          d.fn  = 2'd1;
          d.alt = 1'b1;
        end
        riscv_pkg::FLEQ_S: begin
          d.cls = FAST_CMP;
          d.fn  = 2'd2;
          d.alt = 1'b1;
        end
        riscv_pkg::FLTQ_D: begin
          d.cls  = FAST_CMP;
          d.fn   = 2'd1;
          d.alt  = 1'b1;
          d.is_d = 1'b1;
        end
        riscv_pkg::FLEQ_D: begin
          d.cls  = FAST_CMP;
          d.fn   = 2'd2;
          d.alt  = 1'b1;
          d.is_d = 1'b1;
        end
        riscv_pkg::FCLASS_S: d.cls = FAST_CLASS;
        riscv_pkg::FCLASS_D: begin
          d.cls  = FAST_CLASS;
          d.is_d = 1'b1;
        end
        riscv_pkg::FMV_X_W: begin
          d.cls   = FAST_MVXF;
          d.int_w = 1'b1;
        end
        riscv_pkg::FMV_X_H: begin
          d.cls  = FAST_MVXF;
          d.is_h = 1'b1;
        end
        riscv_pkg::FMV_X_D, riscv_pkg::VARITH_F: d.cls = FAST_MVXF;
        riscv_pkg::FMV_W_X: d.cls = FAST_MVFX;
        riscv_pkg::FMV_D_X: begin
          d.cls  = FAST_MVFX;
          d.is_d = 1'b1;
        end
        riscv_pkg::FMV_H_X: begin
          d.cls  = FAST_MVFX;
          d.is_h = 1'b1;
        end
        riscv_pkg::FLI_S: begin
          d.cls = FAST_MVFX;
          d.alt = 1'b1;
        end
        riscv_pkg::FLI_D: begin
          d.cls  = FAST_MVFX;
          d.alt  = 1'b1;
          d.is_d = 1'b1;
        end
        riscv_pkg::FLI_H: begin
          d.cls  = FAST_MVFX;
          d.alt  = 1'b1;
          d.is_h = 1'b1;
        end
        default: ;
      endcase
      case (d.cls)
        FAST_MVXF, FAST_MVFX: ;
        default: if (half && !d.is_d) d.is_h = 1'b1;
      endcase
      fast_decode_op = d;
    end
  endfunction

  function automatic logic [10:0] fast_field_exp(input logic [63:0] v, input logic box_ok,
                                                 input logic is_d, input logic is_h);
    if (is_d) fast_field_exp = v[62:52];
    else if (is_h) fast_field_exp = box_ok ? {6'b0, v[14:10]} : 11'h01F;
    else fast_field_exp = box_ok ? {3'b0, v[30:23]} : 11'h0FF;
  endfunction

  function automatic logic [51:0] fast_field_frac(input logic [63:0] v, input logic box_ok,
                                                  input logic is_d, input logic is_h);
    if (is_d) fast_field_frac = v[51:0];
    else if (is_h) fast_field_frac = box_ok ? {v[9:0], 42'b0} : {1'b1, 51'b0};
    else fast_field_frac = box_ok ? {v[22:0], 29'b0} : {1'b1, 51'b0};
  endfunction

  function automatic fast_class_t fast_classify(input logic [63:0] v, input logic is_d,
                                                input logic is_h);
    fast_class_t c;
    logic [10:0] e;
    logic [51:0] f;
    logic e_max;
    begin
      c.box_ok = is_h ? (&v[63:16]) : (&v[63:32]);
      e = fast_field_exp(v, c.box_ok, is_d, is_h);
      f = fast_field_frac(v, c.box_ok, is_d, is_h);
      e_max = is_d ? (&e) : (is_h ? (&e[4:0]) : (&e[7:0]));
      c.sign = is_d ? v[63] : (c.box_ok && (is_h ? v[15] : v[31]));
      c.exp_zero = (e == '0);
      c.zero = c.exp_zero && (f == '0);
      c.infinite = e_max && (f == '0);
      c.nan = e_max && (f != '0);
      c.snan = c.nan && !f[51];
      fast_classify = c;
    end
  endfunction

  function automatic logic [63:0] fast_pack_fp(input logic sign, input logic [10:0] expf,
                                               input logic [51:0] frac, input logic is_d,
                                               input logic is_h);
    if (is_d) fast_pack_fp = {sign, expf, frac};
    else if (is_h) fast_pack_fp = {48'hFFFF_FFFF_FFFF, sign, expf[4:0], frac[51:42]};
    else fast_pack_fp = {32'hFFFF_FFFF, sign, expf[7:0], frac[51:29]};
  endfunction

  function automatic logic [63:0] fast_fli_value(input logic [4:0] idx, input logic is_d,
                                                 input logic is_h);
    logic signed [7:0] e;
    logic [1:0] m;
    begin
      m = 2'b00;
      case (idx)
        5'd2: e = -8'sd16;
        5'd3: e = -8'sd15;
        5'd4: e = -8'sd8;
        5'd5: e = -8'sd7;
        5'd6: e = -8'sd4;
        5'd7: e = -8'sd3;
        5'd8, 5'd9, 5'd10, 5'd11: e = -8'sd2;
        5'd12, 5'd13, 5'd14, 5'd15: e = -8'sd1;
        5'd20, 5'd21: e = 8'sd1;
        5'd22: e = 8'sd1;
        5'd23: e = 8'sd2;
        5'd24: e = 8'sd3;
        5'd25: e = 8'sd4;
        5'd26: e = 8'sd7;
        5'd27: e = 8'sd8;
        5'd28: e = 8'sd15;
        5'd29: e = 8'sd16;
        default: e = 8'sd0;
      endcase
      if ((idx >= 5'd8 && idx <= 5'd19) || idx == 5'd21) m = idx[1:0];
      if (idx == 5'd22) m = 2'b10;
      if (is_d) fast_fli_value = {idx == 5'd0, 11'(12'sd1023 + 12'(e)), m, 50'b0};
      else if (is_h)
        fast_fli_value = {48'hFFFF_FFFF_FFFF, idx == 5'd0, 5'(9'sd15 + 9'(e)), m, 8'b0};
      else fast_fli_value = {32'hFFFF_FFFF, idx == 5'd0, 8'(9'sd127 + 9'(e)), m, 21'b0};
      case (idx)
        5'd1:
        fast_fli_value = is_d ? 64'h0010_0000_0000_0000 :
            is_h ? 64'hFFFF_FFFF_FFFF_0400 : 64'hFFFF_FFFF_0080_0000;
        5'd2: if (is_h) fast_fli_value = 64'hFFFF_FFFF_FFFF_0100;
        5'd3: if (is_h) fast_fli_value = 64'hFFFF_FFFF_FFFF_0200;
        5'd29: if (is_h) fast_fli_value = 64'hFFFF_FFFF_FFFF_7C00;
        5'd30:
        fast_fli_value = is_d ? 64'h7FF0_0000_0000_0000 :
            is_h ? 64'hFFFF_FFFF_FFFF_7C00 : 64'hFFFF_FFFF_7F80_0000;
        5'd31:
        fast_fli_value = is_d ? 64'h7FF8_0000_0000_0000 :
            is_h ? 64'hFFFF_FFFF_FFFF_7E00 : 64'hFFFF_FFFF_7FC0_0000;
        default: ;
      endcase
    end
  endfunction

  // Half precision for an operation with an _S member. The units ignore this
  // bit for the others, whose members name their formats.
  logic half_fmt;
  assign half_fmt = i_rs_issue.jalr_imm[riscv_pkg::FpHalfFmtBit];

  logic is_fma_op, is_fast_op, is_pipe_op, eng_issue;
  assign is_fma_op  = PIPELINE && fp_op_fma(i_rs_issue.op);
  assign is_fast_op = PIPELINE && fp_op_fast(i_rs_issue.op);
  assign is_pipe_op = is_fma_op || is_fast_op;
  assign eng_issue  = i_rs_issue.valid && !is_pipe_op;

  if (LAUNCH_SQUASH) begin : g_launch_squash
    assign start = eng_issue && eng_idle;
    assign kill = squash_q || (!eng_idle && (i_flush || (i_flush_en && is_younger(
        tag_q, i_flush_tag, i_rob_head_tag
    ))));
    always_ff @(posedge i_clk) begin
      if (!i_rst_n) squash_q <= 1'b0;
      else squash_q <= start && launch_flushed;
    end
  end else begin : g_launch_gated
    assign start = eng_issue && eng_idle && !launch_flushed;
    assign kill = !eng_idle && (i_flush || (i_flush_en && is_younger(
        tag_q, i_flush_tag, i_rob_head_tag
    )));
    assign squash_q = 1'b0;
  end

  always_ff @(posedge i_clk) begin
    if (start) tag_q <= i_rs_issue.rob_tag;
  end

`ifdef FORMAL
`ifndef FP_SHIM_REAL_ENGINES
`define FP_SHIM_ABSTRACT_PROOF
`endif
`ifndef FP_FULL_REUSE
`define FP_SHIM_ABSTRACT_PIPE
`endif
`elsif FP_SHIM_ABSTRACT_PROOF
`define FP_SHIM_ABSTRACT_PIPE
`endif
`ifdef FP_SHIM_ABSTRACT_PROOF
  // The engine can finish on any busy cycle. A kill returns it to idle.
  (* anyseq *) logic f_eng_finish;
  (* anyseq *) logic [riscv_pkg::FLEN-1:0] f_eng_result;
  (* anyseq *) logic [4:0] f_eng_flags;
  logic f_eng_busy, f_eng_done;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      f_eng_busy <= 1'b0;
      f_eng_done <= 1'b0;
    end else if (kill) begin
      f_eng_busy <= 1'b0;
      f_eng_done <= 1'b0;
    end else if (start) begin
      f_eng_busy <= 1'b1;
    end else if (f_eng_done) begin
      f_eng_busy <= 1'b0;
      f_eng_done <= 1'b0;
    end else if (f_eng_busy && f_eng_finish) begin
      f_eng_done <= 1'b1;
    end
  end
  assign eng_idle   = !f_eng_busy;
  assign eng_done   = f_eng_done;
  assign eng_result = f_eng_result;
  assign eng_flags  = riscv_pkg::fp_flags_t'(f_eng_flags);
`else
  logic is_div_op;
  assign is_div_op = PIPELINE &&
      (i_rs_issue.op == riscv_pkg::FDIV_S || i_rs_issue.op == riscv_pkg::FDIV_D ||
       i_rs_issue.op == riscv_pkg::FSQRT_S || i_rs_issue.op == riscv_pkg::FSQRT_D);
  logic e_idle, e_done, d_idle, d_done;
  logic [riscv_pkg::FLEN-1:0] e_result, d_result;
  riscv_pkg::fp_flags_t e_flags, d_flags;

  if (PIPELINE) begin : g_div_unit
    fp_div_unit u_div (
        .i_clk   (i_clk),
        .i_rst_n (i_rst_n),
        .i_start (start && is_div_op),
        .i_op    (i_rs_issue.op),
        .i_half  (half_fmt),
        .i_rm    (i_rs_issue.rm),
        .i_src1  (i_rs_issue.src1_value[riscv_pkg::FLEN-1:0]),
        .i_src2  (i_rs_issue.src2_value[riscv_pkg::FLEN-1:0]),
        .i_kill  (kill),
        .o_idle  (d_idle),
        .o_done  (d_done),
        .o_result(d_result),
        .o_flags (d_flags)
    );
  end else begin : g_no_div_unit
    assign d_idle   = 1'b1;
    assign d_done   = 1'b0;
    assign d_result = '0;
    assign d_flags  = '0;
  end

  assign eng_idle   = e_idle && d_idle;
  assign eng_done   = e_done || d_done;
  assign eng_result = d_done ? d_result : e_result;
  assign eng_flags  = d_done ? d_flags : e_flags;

  // A pipelined shim routes adds, products, divides and square roots elsewhere.
  fp_engine #(.ENABLE_FMA_DIV(!PIPELINE)) u_engine (
      .i_clk      (i_clk),
      .i_rst_n    (i_rst_n),
      .i_start    (start && !is_div_op),
      .i_op       (i_rs_issue.op),
      .i_rm       (i_rs_issue.rm),
      // FP operands are the low FLEN bits of the value carriers.
      .i_src1     (i_rs_issue.src1_value[riscv_pkg::FLEN-1:0]),
      .i_src2     (i_rs_issue.src2_value[riscv_pkg::FLEN-1:0]),
      .i_src3     (i_rs_issue.src3_value[riscv_pkg::FLEN-1:0]),
      // Zfa FLI's constant index (dispatch places the rs1 field in imm).
      .i_fli_index(i_rs_issue.imm[4:0]),
      .i_half     (half_fmt),
      .i_kill     (kill),
      .o_idle     (e_idle),
      .o_done     (e_done),
      .o_result   (e_result),
      .o_flags    (e_flags)
  );
`endif

  assign o_fu_busy = !eng_idle && !squash_q;

  always_comb begin
    o_fu_complete.valid     = eng_done;
    o_fu_complete.tag       = tag_q;
    o_fu_complete.value     = riscv_pkg::ValW'(eng_result);
    o_fu_complete.exception = 1'b0;
    o_fu_complete.exc_cause = riscv_pkg::exc_cause_t'('0);
    o_fu_complete.fp_flags  = eng_flags;
  end

`ifndef SYNTHESIS
`ifndef FORMAL
  // The RS removes an entry on issue, so issuing while the engine is busy
  // loses it. This also forbids issue in a squashed start's decode cycle.
  always @(posedge i_clk) begin
    if (reset_seen_q && i_rst_n && eng_issue && !eng_idle) begin
`ifdef FROST_SIM_ASSERTIONS
      assert (1'b0) else
`endif
      $error("fp_shim: issue of tag %0d while the engine is busy", i_rs_issue.rob_tag);
    end
  end
`endif
`endif


  // ===========================================================================
  // Formal Verification
  // ===========================================================================
`ifdef FORMAL

  initial assume (!i_rst_n);

  reg f_past_valid;
  initial f_past_valid = 1'b0;
  always @(posedge i_clk) f_past_valid <= 1'b1;

  // FP_RS presents an engine operation only while the engine is free.
  always_comb begin
    if (i_rst_n) begin

`ifdef FP_FULL_REUSE
      assert (!eng_issue || !o_fu_busy);
`else
      assume (!eng_issue || !o_fu_busy);
`endif
      // The station leaves a bubble after an issue covered by a flush.

`ifdef FP_FULL_REUSE
      if (squash_q) p_engine_squash_bubble : assert (!eng_issue);
`else
      if (squash_q) a_engine_squash_bubble : assume (!eng_issue);
`endif
    end
  end

  // Busy exactly while the engine holds an operation, result cycle included,
  // and a result only while busy.
  always_comb begin
    if (i_rst_n) begin
      p_busy_is_engine : assert (o_fu_busy == (!eng_idle && !squash_q));
      p_complete_only_when_busy : assert (!o_fu_complete.valid || o_fu_busy);
`ifdef FP_SHIM_REAL_ENGINES
      p_div_and_engine_mutex : assert (e_idle || d_idle);
      p_div_done_implies_div_busy : assert (!d_done || !d_idle);
      p_eng_done_implies_eng_busy : assert (!e_done || !e_idle);
      p_div_and_eng_done_mutex : assert (!(e_done && d_done));
`endif
    end
  end

  // A kill leaves the engine idle on the next cycle, so FP_RS may issue again.
  always @(posedge i_clk) begin
    if (f_past_valid && i_rst_n && $past(i_rst_n) && $past(kill)) begin
      p_kill_frees_engine : assert (!o_fu_busy);
    end
  end

  // ---------------------------------------------------------------------------
  // A squashed tag must not complete until a new operation starts with it.
  // The ROB and RS cannot distinguish a stale completion from a reused tag
  // (tomasulo README, "CDB priority and tag reuse"). Track one arbitrary tag.
  // ---------------------------------------------------------------------------
  (* anyconst *) logic [TagW-1:0] f_watch_tag;

  logic f_watch_held;  // the watched tag is the operation in the engine
  assign f_watch_held = o_fu_busy && (tag_q == f_watch_tag);

  logic f_watch_issue;
  assign f_watch_issue = eng_issue && (i_rs_issue.rob_tag == f_watch_tag);

  logic f_watch_squashed_now;
  assign f_watch_squashed_now = (f_watch_held || f_watch_issue) &&
      (i_flush || (i_flush_en && is_younger(
      f_watch_tag, i_flush_tag, i_rob_head_tag
  )));

  logic f_watch_dead_q;
  initial f_watch_dead_q = 1'b0;
  always @(posedge i_clk) begin
    if (!i_rst_n) f_watch_dead_q <= 1'b0;
    else if (f_watch_squashed_now) f_watch_dead_q <= 1'b1;
    else if (start && (i_rs_issue.rob_tag == f_watch_tag)) f_watch_dead_q <= 1'b0;
  end

  always_comb begin
    if (i_rst_n && f_watch_dead_q && o_fu_complete.valid) begin
      p_no_stale_complete : assert (o_fu_complete.tag != f_watch_tag);
    end
  end

  // A completion carries the tag of the operation that started last.
  logic [TagW-1:0] f_started_tag;
  always @(posedge i_clk) begin
    if (start) f_started_tag <= i_rs_issue.rob_tag;
  end
  always_comb begin
    if (i_rst_n && o_fu_complete.valid) begin
      p_complete_tag : assert (o_fu_complete.tag == f_started_tag);
    end
  end

  // Inductive strengthening (fp_shim_pipe.sby proves): the engine holds the
  // last started tag, and a squashed watched tag is not the one it holds.
  always_comb begin
    if (i_rst_n && !eng_idle) begin
      p_busy_holds_started_tag : assert (tag_q == f_started_tag);
      if (squash_q) p_squash_before_result : assert (!eng_done);
      if (f_watch_dead_q && !squash_q) p_dead_not_held : assert (tag_q != f_watch_tag);
    end
  end

  always @(posedge i_clk) begin
    cover_reset_while_busy : cover (f_past_valid && !i_rst_n && !eng_idle);
    if (i_rst_n) begin
      cover_complete : cover (o_fu_complete.valid);
      cover_kill : cover (kill);
      if (LAUNCH_SQUASH) begin
        c_delayed_launch_kill : cover (squash_q && !eng_idle && kill && !o_fu_busy);
      end
      cover_launch_flushed : cover (i_rs_issue.valid && launch_flushed);
      cover_watch_dead_then_reused :
      cover (f_watch_dead_q && start && (i_rs_issue.rob_tag == f_watch_tag));
`ifdef FP_SHIM_REAL_ENGINES
      c_real_eng_start_and_complete : cover (!e_idle && e_done);
      if (LAUNCH_SQUASH) begin
        c_real_eng_squash_before_result : cover (squash_q && !e_idle && !e_done);
      end
      if (PIPELINE) begin
        c_real_div_start_and_kill : cover (!d_idle && kill);
        if (LAUNCH_SQUASH) begin
          c_real_div_squash_before_result : cover (squash_q && !d_idle && !d_done);
        end
        c_real_div_complete : cover (d_done);
      end
`endif
    end
  end

`endif  // FORMAL

  // ===========================================================================
  // Pipelined paths (PIPELINE): fp_fma_pipe + 2-stage fast scalar FP pipeline
  // ===========================================================================
  localparam int unsigned PipeDepth = riscv_pkg::FpPipeDepth;
  localparam int unsigned FastDepth = 2;
  localparam int unsigned FastSkidDepth = 8;
  localparam int unsigned FastSkidAw = $clog2(FastSkidDepth);
  localparam int unsigned FastSkidMax = PipeDepth - FastDepth;
  localparam int unsigned FifoDepth = 16;
  localparam int unsigned FifoAw = $clog2(FifoDepth);

  if (PIPELINE) begin : g_pipe
    logic fma_in, fast_in, pipe_in;
    assign fma_in  = i_rs_issue.valid && is_fma_op;
    assign fast_in = i_rs_issue.valid && is_fast_op;
    assign pipe_in = fma_in || fast_in;

    // The standalone control proofs use arbitrary datapath results to cover
    // tags, flushes and credits; fp_fma_pipe_equiv and fp_shim_fast_pipe_equiv
    // cover the arithmetic.
    logic [riscv_pkg::FLEN-1:0] pipe_result;
    riscv_pkg::fp_flags_t pipe_flags;
    logic pipe_valid_unused;
`ifdef FP_SHIM_ABSTRACT_PIPE
    (* anyseq *) logic [riscv_pkg::FLEN-1:0] f_pipe_result;
    (* anyseq *) logic [4:0] f_pipe_flags;
    assign pipe_result = f_pipe_result;
    assign pipe_flags = riscv_pkg::fp_flags_t'(f_pipe_flags);
    assign pipe_valid_unused = 1'b0;
`else
    fp_fma_pipe #(
        .ENABLE_FP16(1'b1)
    ) u_pipe (
        .i_clk   (i_clk),
        .i_rst_n (i_rst_n),
        .i_valid (fma_in),
        .i_op    (i_rs_issue.op),
        .i_rm    (i_rs_issue.rm),
        .i_src1  (i_rs_issue.src1_value[riscv_pkg::FLEN-1:0]),
        .i_src2  (i_rs_issue.src2_value[riscv_pkg::FLEN-1:0]),
        .i_src3  (i_rs_issue.src3_value[riscv_pkg::FLEN-1:0]),
        .i_half  (half_fmt),
        .o_valid (pipe_valid_unused),
        .o_result(pipe_result),
        .o_flags (pipe_flags)
    );
`endif

    // --- FMA Tracker: entry k is the operation in fp_fma_pipe register k+1 ---
    logic [PipeDepth-1:0] trk_valid, trk_flushed;
    logic [TagW-1:0] trk_tag[PipeDepth];

    always_ff @(posedge i_clk) begin
      if (!i_rst_n) begin
        trk_valid   <= '0;
        trk_flushed <= '0;
      end else if (i_flush) begin
        trk_valid   <= '0;
        trk_flushed <= '0;
      end else begin
        trk_valid[0] <= fma_in;
        trk_flushed[0] <= fma_in && i_flush_en && is_younger(
            i_rs_issue.rob_tag, i_flush_tag, i_rob_head_tag
        );
        for (int k = 1; k < PipeDepth; k++) begin
          trk_valid[k] <= trk_valid[k-1];
          trk_flushed[k] <= trk_valid[k-1] && (trk_flushed[k-1] || (i_flush_en && is_younger(
              trk_tag[k-1], i_flush_tag, i_rob_head_tag
          )));
        end
      end
    end

    always_ff @(posedge i_clk) begin
      trk_tag[0] <= i_rs_issue.rob_tag;
      for (int k = 1; k < PipeDepth; k++) trk_tag[k] <= trk_tag[k-1];
    end

    // --- Fast-FP Tracker: entry k is in fast-pipe register k+1 (FastDepth=2) ---
    logic [FastDepth-1:0] fast_trk_valid, fast_trk_flushed;
    logic [TagW-1:0] fast_trk_tag[FastDepth];

    always_ff @(posedge i_clk) begin
      if (!i_rst_n) begin
        fast_trk_valid   <= '0;
        fast_trk_flushed <= '0;
      end else if (i_flush) begin
        fast_trk_valid   <= '0;
        fast_trk_flushed <= '0;
      end else begin
        fast_trk_valid[0] <= fast_in;
        fast_trk_flushed[0] <= fast_in && i_flush_en && is_younger(
            i_rs_issue.rob_tag, i_flush_tag, i_rob_head_tag
        );
        for (int k = 1; k < FastDepth; k++) begin
          fast_trk_valid[k] <= fast_trk_valid[k-1];
          fast_trk_flushed[k] <= fast_trk_valid[k-1] && (fast_trk_flushed[k-1] ||
              (i_flush_en && is_younger(
              fast_trk_tag[k-1], i_flush_tag, i_rob_head_tag
          )));
        end
      end
    end

    always_ff @(posedge i_clk) begin
      fast_trk_tag[0] <= i_rs_issue.rob_tag;
      for (int k = 1; k < FastDepth; k++) fast_trk_tag[k] <= fast_trk_tag[k-1];
    end

    // --- 2-Stage Fast Scalar FP Pipeline (matches fp_engine ST_DEC1 bit-for-bit) ---
    logic [riscv_pkg::FLEN-1:0] fast_result;
    riscv_pkg::fp_flags_t fast_flags;
`ifdef FP_SHIM_ABSTRACT_PIPE
    (* anyseq *) logic [riscv_pkg::FLEN-1:0] f_fast_result;
    (* anyseq *) logic [4:0] f_fast_flags;
    assign fast_result = f_fast_result;
    assign fast_flags  = riscv_pkg::fp_flags_t'(f_fast_flags);
`else
    fast_dec_t fast_s1_dec;
    logic [riscv_pkg::FLEN-1:0] fast_s1_opa, fast_s1_opb;
    logic [4:0] fast_s1_fli_idx;

    always_ff @(posedge i_clk) begin
      if (fast_in) begin
        fast_s1_dec     <= fast_decode_op(i_rs_issue.op, half_fmt);
        fast_s1_opa     <= i_rs_issue.src1_value[riscv_pkg::FLEN-1:0];
        fast_s1_opb     <= i_rs_issue.src2_value[riscv_pkg::FLEN-1:0];
        fast_s1_fli_idx <= i_rs_issue.imm[4:0];
      end
    end

    fast_class_t fast_ca, fast_cb;
    assign fast_ca = fast_classify(fast_s1_opa, fast_s1_dec.is_d, fast_s1_dec.is_h);
    assign fast_cb = fast_classify(fast_s1_opb, fast_s1_dec.is_d, fast_s1_dec.is_h);

    logic [9:0] fast_class_mask;
    always_comb begin
      fast_class_mask = '0;
      if (fast_ca.nan) fast_class_mask[fast_ca.snan ? 8 : 9] = 1'b1;
      else if (fast_ca.infinite) fast_class_mask[fast_ca.sign ? 0 : 7] = 1'b1;
      else if (fast_ca.zero) fast_class_mask[fast_ca.sign ? 3 : 4] = 1'b1;
      else if (fast_ca.exp_zero) fast_class_mask[fast_ca.sign ? 2 : 5] = 1'b1;
      else fast_class_mask[fast_ca.sign ? 1 : 6] = 1'b1;
    end

    logic fast_sgnj_sign;
    always_comb begin
      unique case (fast_s1_dec.fn)
        2'd1:    fast_sgnj_sign = !fast_cb.sign;
        2'd2:    fast_sgnj_sign = fast_ca.sign ^ fast_cb.sign;
        default: fast_sgnj_sign = fast_cb.sign;
      endcase
    end

    logic [63:0] fast_sgnj_res;
    always_comb begin
      if (fast_s1_dec.is_d) begin
        fast_sgnj_res = {fast_sgnj_sign, fast_s1_opa[62:0]};
      end else begin
        fast_sgnj_res = fast_pack_fp(
            fast_sgnj_sign,
            fast_field_exp(fast_s1_opa, fast_ca.box_ok, 1'b0, fast_s1_dec.is_h),
            fast_field_frac(fast_s1_opa, fast_ca.box_ok, 1'b0, fast_s1_dec.is_h),
            1'b0,
            fast_s1_dec.is_h
        );
      end
    end

    logic [62:0] fast_mag_a, fast_mag_b;
    always_comb begin
      if (fast_s1_dec.is_d) begin
        fast_mag_a = fast_s1_opa[62:0];
        fast_mag_b = fast_s1_opb[62:0];
      end else if (fast_s1_dec.is_h) begin
        fast_mag_a = {48'b0, fast_s1_opa[14:0]};
        fast_mag_b = {48'b0, fast_s1_opb[14:0]};
      end else begin
        fast_mag_a = {32'b0, fast_s1_opa[30:0]};
        fast_mag_b = {32'b0, fast_s1_opb[30:0]};
      end
    end
    logic fast_mag_lt, fast_mag_eq;
    assign fast_mag_lt = (fast_mag_a < fast_mag_b);
    assign fast_mag_eq = (fast_mag_a == fast_mag_b);

    logic fast_a_lt_b, fast_a_eq_b;
    always_comb begin
      if (fast_ca.zero && fast_cb.zero) begin
        fast_a_lt_b = 1'b0;
        fast_a_eq_b = 1'b1;
      end else if (fast_ca.sign != fast_cb.sign) begin
        fast_a_lt_b = fast_ca.sign;
        fast_a_eq_b = 1'b0;
      end else begin
        fast_a_lt_b = fast_ca.sign ? !(fast_mag_lt || fast_mag_eq) : fast_mag_lt;
        fast_a_eq_b = fast_mag_eq;
      end
    end

    logic fast_cmp_bit, fast_cmp_nv;
    always_comb begin
      fast_cmp_nv  = 1'b0;
      fast_cmp_bit = 1'b0;
      unique case (fast_s1_dec.fn)
        2'd0: begin
          fast_cmp_bit = !(fast_ca.nan || fast_cb.nan) && fast_a_eq_b;
          fast_cmp_nv  = fast_ca.snan || fast_cb.snan;
        end
        2'd1: begin
          fast_cmp_bit = !(fast_ca.nan || fast_cb.nan) && fast_a_lt_b;
          fast_cmp_nv  = fast_s1_dec.alt ?
              (fast_ca.snan || fast_cb.snan) : (fast_ca.nan || fast_cb.nan);
        end
        default: begin
          fast_cmp_bit = !(fast_ca.nan || fast_cb.nan) && (fast_a_lt_b || fast_a_eq_b);
          fast_cmp_nv  = fast_s1_dec.alt ?
              (fast_ca.snan || fast_cb.snan) : (fast_ca.nan || fast_cb.nan);
        end
      endcase
    end

    logic fast_minmax_pick_b;
    always_comb begin
      if (fast_ca.nan) fast_minmax_pick_b = 1'b1;
      else if (fast_cb.nan) fast_minmax_pick_b = 1'b0;
      else if (fast_ca.zero && fast_cb.zero)
        fast_minmax_pick_b = !(fast_ca.sign ^ fast_s1_dec.fn[0]);
      else fast_minmax_pick_b = !(fast_a_lt_b ^ fast_s1_dec.fn[0]);
    end

    logic [63:0] fast_minmax_res;
    always_comb begin
      if ((fast_ca.nan && fast_cb.nan) ||
          (fast_s1_dec.alt && (fast_ca.nan || fast_cb.nan))) begin
        fast_minmax_res = fast_s1_dec.is_d ? 64'h7FF8_0000_0000_0000 :
            (fast_s1_dec.is_h ? 64'hFFFF_FFFF_FFFF_7E00 : 64'hFFFF_FFFF_7FC0_0000);
      end else if (fast_minmax_pick_b) begin
        fast_minmax_res = fast_s1_dec.is_d ? fast_s1_opb : fast_pack_fp(
            fast_cb.sign,
            fast_field_exp(fast_s1_opb, fast_cb.box_ok, 1'b0, fast_s1_dec.is_h),
            fast_field_frac(fast_s1_opb, fast_cb.box_ok, 1'b0, fast_s1_dec.is_h),
            1'b0,
            fast_s1_dec.is_h
        );
      end else begin
        fast_minmax_res = fast_s1_dec.is_d ? fast_s1_opa : fast_pack_fp(
            fast_ca.sign,
            fast_field_exp(fast_s1_opa, fast_ca.box_ok, 1'b0, fast_s1_dec.is_h),
            fast_field_frac(fast_s1_opa, fast_ca.box_ok, 1'b0, fast_s1_dec.is_h),
            1'b0,
            fast_s1_dec.is_h
        );
      end
    end

    logic [riscv_pkg::FLEN-1:0] fast_s1_res;
    riscv_pkg::fp_flags_t fast_s1_flags;
    always_comb begin
      fast_s1_flags = '0;
      fast_s1_res   = '0;
      unique case (fast_s1_dec.cls)
        FAST_MVXF: begin
          if (fast_s1_dec.is_h) fast_s1_res = {{48{fast_s1_opa[15]}}, fast_s1_opa[15:0]};
          else
            fast_s1_res = fast_s1_dec.int_w ? {{32{fast_s1_opa[31]}}, fast_s1_opa[31:0]} :
                fast_s1_opa;
        end
        FAST_MVFX: begin
          if (fast_s1_dec.alt)
            fast_s1_res = fast_fli_value(fast_s1_fli_idx, fast_s1_dec.is_d, fast_s1_dec.is_h);
          else if (fast_s1_dec.is_d) fast_s1_res = fast_s1_opa;
          else if (fast_s1_dec.is_h) fast_s1_res = {48'hFFFF_FFFF_FFFF, fast_s1_opa[15:0]};
          else fast_s1_res = {32'hFFFF_FFFF, fast_s1_opa[31:0]};
        end
        FAST_CLASS: fast_s1_res = {54'b0, fast_class_mask};
        FAST_SGNJ:  fast_s1_res = fast_sgnj_res;
        FAST_CMP: begin
          fast_s1_res      = {63'b0, fast_cmp_bit};
          fast_s1_flags.nv = fast_cmp_nv;
        end
        FAST_MINMAX: begin
          fast_s1_res      = fast_minmax_res;
          fast_s1_flags.nv = fast_ca.snan || fast_cb.snan;
        end
        default: ;
      endcase
    end

    logic [riscv_pkg::FLEN-1:0] fast_s2_res;
    riscv_pkg::fp_flags_t fast_s2_flags;
    always_ff @(posedge i_clk) begin
      if (fast_trk_valid[0]) begin
        fast_s2_res   <= fast_s1_res;
        fast_s2_flags <= fast_s1_flags;
      end
    end
    assign fast_result = fast_s2_res;
    assign fast_flags  = fast_s2_flags;
`endif

    // --- Tail arbitration & 8-entry fast skid FIFO (merges onto FIFO write port) ---
    logic fma_tail_live, fma_tail_flush_young;
    assign fma_tail_live = trk_valid[PipeDepth-1] && !trk_flushed[PipeDepth-1];
    assign fma_tail_flush_young = i_flush_en && is_younger(
        trk_tag[PipeDepth-1], i_flush_tag, i_rob_head_tag
    );

    logic fast_tail_live, fast_tail_flush_young;
    assign fast_tail_live = fast_trk_valid[FastDepth-1] && !fast_trk_flushed[FastDepth-1];
    assign fast_tail_flush_young = i_flush_en && is_younger(
        fast_trk_tag[FastDepth-1], i_flush_tag, i_rob_head_tag
    );

    logic [TagW-1:0] fast_skid_tag[FastSkidDepth];
    logic [FastSkidDepth-1:0] fast_skid_flushed;
    logic [FastSkidAw-1:0] fast_skid_wr_ptr, fast_skid_rd_ptr;
    logic [FastSkidAw:0] fast_skid_count;
    logic [riscv_pkg::FLEN+5-1:0] fast_skid_rd_data;
    logic fast_skid_nonempty, fast_skid_head_flushed, fast_skid_head_flush_young;
    logic fast_direct_push, fast_skid_push, fast_skid_drain_live, fast_skid_pop;

    assign fast_skid_nonempty = (fast_skid_count != '0);
    assign fast_skid_head_flushed = fast_skid_flushed[fast_skid_rd_ptr];
    assign fast_skid_head_flush_young = i_flush_en && is_younger(
        fast_skid_tag[fast_skid_rd_ptr], i_flush_tag, i_rob_head_tag
    );
    // Direct empty-skid entry writes the fast-pipe tail straight into the
    // shared result FIFO write port whenever the FMA tail is idle and skid is
    // empty, avoiding an extra skid cycle while keeping o_pipe_complete untouched.
    assign fast_direct_push = fast_tail_live && !fma_tail_live && !fast_skid_nonempty;
    assign fast_skid_push = fast_tail_live && !fast_direct_push;
    assign fast_skid_drain_live = fast_skid_nonempty && !fast_skid_head_flushed && !fma_tail_live;
    assign fast_skid_pop = fast_skid_nonempty && (fast_skid_head_flushed || !fma_tail_live);

    // --- Forward wake: FMA priority, else direct-path fast tail ---
    // Eligibility is derived solely from registered state. Blocking fast_offer
    // while the fast skid FIFO is nonempty or a live tail collision will push
    // into it this edge guarantees every surviving fast offer enters the result
    // FIFO directly next cycle. Selecting o_fwd_wake_tag with (!fma_offer &&
    // fast_trk_valid[FastDepth-2]) qualifies the FMA offer before the tag mux
    // (1 LUT level on data-tag inputs, 2 on FMA valid/flushed in mapped
    // LUT2+LUT4 logic) while preserving the FMA default when fast pipe is idle.
    logic fma_offer, fast_offer, fwd_from_fast_q;
    assign fma_offer = trk_valid[PipeDepth-2] && !trk_flushed[PipeDepth-2];
    assign fast_offer = fast_trk_valid[FastDepth-2] && !fast_trk_flushed[FastDepth-2] &&
        !fma_offer && !fast_skid_nonempty && !(fast_tail_live && fma_tail_live);

    always_ff @(posedge i_clk) begin
      if (!i_rst_n) fwd_from_fast_q <= 1'b0;
      else fwd_from_fast_q <= fast_offer;
    end

    assign o_fwd_wake_valid = fma_offer || fast_offer;
    assign o_fwd_wake_tag =
        (!fma_offer && fast_trk_valid[FastDepth-2]) ?
        fast_trk_tag[FastDepth-2] : trk_tag[PipeDepth-2];
    assign o_fwd_value = fwd_from_fast_q ? fast_result : pipe_result;

    sdp_dist_ram #(
        .ADDR_WIDTH(FastSkidAw),
        .DATA_WIDTH(riscv_pkg::FLEN + 5)
    ) u_fast_skid_payload (
        .i_clk,
        .i_write_enable (fast_skid_push),
        .i_write_address(fast_skid_wr_ptr),
        .i_write_data   ({fast_flags, fast_result}),
        .i_read_address (fast_skid_rd_ptr),
        .o_read_data    (fast_skid_rd_data)
    );

    always_ff @(posedge i_clk) begin
      if (!i_rst_n || i_flush) begin
        fast_skid_flushed <= '0;
        fast_skid_wr_ptr  <= '0;
        fast_skid_rd_ptr  <= '0;
        fast_skid_count   <= '0;
      end else begin
        if (i_flush_en) begin
          for (int i = 0; i < FastSkidDepth; i++) begin
            if (is_younger(fast_skid_tag[i], i_flush_tag, i_rob_head_tag))
              fast_skid_flushed[i] <= 1'b1;
          end
        end
        if (fast_skid_push) begin
          fast_skid_tag[fast_skid_wr_ptr]     <= fast_trk_tag[FastDepth-1];
          fast_skid_flushed[fast_skid_wr_ptr] <= fast_tail_flush_young;
          fast_skid_wr_ptr                    <= fast_skid_wr_ptr + 1'b1;
        end
        if (fast_skid_pop) fast_skid_rd_ptr <= fast_skid_rd_ptr + 1'b1;
        case ({
          fast_skid_push, fast_skid_pop
        })
          2'b10:   fast_skid_count <= fast_skid_count + 1'b1;
          2'b01:   fast_skid_count <= fast_skid_count - 1'b1;
          default: ;
        endcase
      end
    end

    // --- Shared Result FIFO ---
    logic [TagW-1:0] fifo_tag[FifoDepth];
    logic [FifoDepth-1:0] fifo_flushed;
    logic [FifoAw-1:0] fifo_wr_ptr, fifo_rd_ptr;
    logic [FifoAw:0] fifo_count;
    logic fifo_push, fifo_pop, fifo_head_flushed, fifo_nonempty;
    logic [riscv_pkg::FLEN+5-1:0] fifo_rd_data;
    logic [TagW-1:0] fifo_wr_tag;
    logic fifo_wr_flushed;
    logic [riscv_pkg::FLEN+5-1:0] fifo_wr_data;

    assign fifo_push = fma_tail_live || fast_skid_drain_live || fast_direct_push;
    assign fifo_nonempty = (fifo_count != '0);
    assign fifo_head_flushed = fifo_flushed[fifo_rd_ptr];
    assign fifo_pop = fifo_nonempty && (i_pipe_accepted || fifo_head_flushed);

    always_comb begin
      if (fma_tail_live) begin
        fifo_wr_tag     = trk_tag[PipeDepth-1];
        fifo_wr_flushed = fma_tail_flush_young;
        fifo_wr_data    = {pipe_flags, pipe_result};
      end else if (fast_skid_drain_live) begin
        fifo_wr_tag     = fast_skid_tag[fast_skid_rd_ptr];
        fifo_wr_flushed = fast_skid_head_flush_young;
        fifo_wr_data    = fast_skid_rd_data;
      end else begin
        fifo_wr_tag     = fast_trk_tag[FastDepth-1];
        fifo_wr_flushed = fast_tail_flush_young;
        fifo_wr_data    = {fast_flags, fast_result};
      end
    end

    sdp_dist_ram #(
        .ADDR_WIDTH(FifoAw),
        .DATA_WIDTH(riscv_pkg::FLEN + 5)
    ) u_fifo_payload (
        .i_clk,
        .i_write_enable (fifo_push),
        .i_write_address(fifo_wr_ptr),
        .i_write_data   (fifo_wr_data),
        .i_read_address (fifo_rd_ptr),
        .o_read_data    (fifo_rd_data)
    );

    always_ff @(posedge i_clk) begin
      if (!i_rst_n || i_flush) begin
        fifo_flushed <= '0;
        fifo_wr_ptr  <= '0;
        fifo_rd_ptr  <= '0;
        fifo_count   <= '0;
      end else begin
        if (i_flush_en) begin
          for (int i = 0; i < FifoDepth; i++) begin
            if (is_younger(fifo_tag[i], i_flush_tag, i_rob_head_tag)) fifo_flushed[i] <= 1'b1;
          end
        end
        if (fifo_push) begin
          fifo_tag[fifo_wr_ptr] <= fifo_wr_tag;
          fifo_flushed[fifo_wr_ptr] <= fifo_wr_flushed;
          fifo_wr_ptr <= fifo_wr_ptr + 1'b1;
        end
        if (fifo_pop) fifo_rd_ptr <= fifo_rd_ptr + 1'b1;
        case ({
          fifo_push, fifo_pop
        })
          2'b10:   fifo_count <= fifo_count + 1'b1;
          2'b01:   fifo_count <= fifo_count - 1'b1;
          default: ;
        endcase
      end
    end

    // The registered flushed bit drops results a flush marked earlier; the
    // adapter filters a same-cycle flush. Payload is unspecified without valid.
`ifdef FP_FORWARD_ROUTE_PROOF
    // The downstream proof ranges over every FIFO head and arbitrary stalls.
    (* anyseq *) riscv_pkg::fu_complete_t route_head;
    assign o_pipe_complete = route_head;
`else
    always_comb begin
      o_pipe_complete          = '0;
      o_pipe_complete.valid    = fifo_nonempty && !fifo_head_flushed;
      o_pipe_complete.tag      = fifo_tag[fifo_rd_ptr];
      o_pipe_complete.value    = riscv_pkg::ValW'(fifo_rd_data[riscv_pkg::FLEN-1:0]);
      o_pipe_complete.fp_flags = riscv_pkg::fp_flags_t'(fifo_rd_data[riscv_pkg::FLEN+:5]);
    end
`endif

    // --- Credit: both trackers (flushed or not) + fast skid + result FIFO ---
    // Registered from next-state counts: an issue is allowed only while the
    // occupancy after the edge leaves room for it, so every entry reaching
    // either tail finds a free FIFO/skid slot.
    logic [$clog2(PipeDepth+1)-1:0] fma_trk_next_count;
    logic [$clog2(FastDepth+1)-1:0] fast_trk_next_count;
    logic [FastSkidAw:0] fast_skid_next_count;
    logic [FifoAw:0] fifo_next_count;
    always_comb begin
      fma_trk_next_count = $clog2(PipeDepth + 1)'(fma_in);
      for (int k = 0; k < PipeDepth - 1; k++)
      fma_trk_next_count = fma_trk_next_count + $clog2(PipeDepth + 1)'(trk_valid[k]);
      fast_trk_next_count = $clog2(FastDepth + 1)'(fast_in) +
          $clog2(FastDepth + 1)'(fast_trk_valid[0]);
      fast_skid_next_count = fast_skid_count + (FastSkidAw + 1)'(fast_skid_push) -
          (FastSkidAw + 1)'(fast_skid_pop);
      fifo_next_count = fifo_count + (FifoAw + 1)'(fifo_push) - (FifoAw + 1)'(fifo_pop);
    end
    logic pipe_busy_q;
    always_ff @(posedge i_clk) begin
      if (!i_rst_n) pipe_busy_q <= 1'b0;
      else
        pipe_busy_q <= !i_flush &&
            ((FifoAw + 2)'(fma_trk_next_count) + (FifoAw + 2)'(fast_trk_next_count) +
             (FifoAw + 2)'(fast_skid_next_count) + (FifoAw + 2)'(fifo_next_count) >=
             (FifoAw + 2)'(FifoDepth));
    end
    assign o_pipe_busy = pipe_busy_q;
    assign o_pipe_active = (|trk_valid) || (|fast_trk_valid) || fast_skid_nonempty || fifo_nonempty;

    logic unused_pipe;
    assign unused_pipe = pipe_valid_unused;

`ifndef SYNTHESIS
`ifndef FORMAL
    always @(posedge i_clk) begin
      if (reset_seen_q && i_rst_n) begin
        if (pipe_in && pipe_busy_q)
          $error("fp_shim: pipelined issue of tag %0d without a credit", i_rs_issue.rob_tag);
        if (fifo_push && !fifo_pop && fifo_count == (FifoAw + 1)'(FifoDepth))
          $error("fp_shim: result FIFO overflow");
        if (fast_skid_push && !fast_skid_pop && fast_skid_count == (FastSkidAw + 1)'(FastSkidDepth))
          $error("fp_shim: fast skid FIFO overflow");
        if (fast_skid_count > (FastSkidAw + 1)'(FastSkidMax))
          $error("fp_shim: fast skid occupancy %0d exceeded bound %0d",
                 fast_skid_count, FastSkidMax);
        if (trk_valid[PipeDepth-1] && !pipe_valid_unused)
          $error("fp_shim: tracker tail without a pipeline result");
      end
    end
`endif
`endif

    // The standalone shim assumes this predicate at issue. Use the identical
    // predicate at its integrated boundary, where the real allocator and
    // station supply the issue. The modular distance selects occupied slots.
`ifndef SYNTHESIS
`define FP_LIVE_TAG_PROOF
`elsif FP_FORWARD_WAKE_PROOF
`define FP_LIVE_TAG_PROOF
`elsif FORMAL
`define FP_LIVE_TAG_PROOF
`endif
`ifdef FP_LIVE_TAG_PROOF
    logic [FifoDepth-1:0] f_slot_used;
    logic [FastSkidDepth-1:0] f_skid_slot_used;
    logic f_tag_live;
    // Physical owners between the forward-data edge and the FIFO transfer,
    // plus live fast-pipeline and fast-skid owners for ROB completion tracking.
    // The wrapper joins these to the adapter and both registered CDB lanes.
    logic [riscv_pkg::ReorderBufferDepth-1:0] forward_resident;
    always_comb begin
      f_tag_live = 1'b0;
      forward_resident = '0;
      if (fma_tail_live) forward_resident[trk_tag[PipeDepth-1]] = 1'b1;
      for (int k = 0; k < PipeDepth; k++)
        if (trk_valid[k] && !trk_flushed[k] && trk_tag[k] == i_rs_issue.rob_tag)
          f_tag_live = 1'b1;
      for (int k = 0; k < FastDepth; k++)
        if (fast_trk_valid[k] && !fast_trk_flushed[k]) begin
          forward_resident[fast_trk_tag[k]] = 1'b1;
          if (fast_trk_tag[k] == i_rs_issue.rob_tag) f_tag_live = 1'b1;
        end
      for (int i = 0; i < FastSkidDepth; i++) begin
        logic [FastSkidAw-1:0] skid_dist;
        skid_dist = FastSkidAw'(i) - fast_skid_rd_ptr;
        f_skid_slot_used[i] = {1'b0, skid_dist} < fast_skid_count;
        if (f_skid_slot_used[i] && !fast_skid_flushed[i]) begin
          forward_resident[fast_skid_tag[i]] = 1'b1;
          if (fast_skid_tag[i] == i_rs_issue.rob_tag) f_tag_live = 1'b1;
        end
      end
      for (int i = 0; i < FifoDepth; i++) begin
        logic [FifoAw-1:0] distance;
        distance = FifoAw'(i) - fifo_rd_ptr;
        f_slot_used[i] = {1'b0, distance} < fifo_count;
        if (f_slot_used[i] && !fifo_flushed[i]) begin
          forward_resident[fifo_tag[i]] = 1'b1;
          if (fifo_tag[i] == i_rs_issue.rob_tag) f_tag_live = 1'b1;
        end
      end
    end
`ifdef FP_FORWARD_WAKE_PROOF
    always @(posedge i_clk) if (i_rst_n && pipe_in)
      p_pipeline_fresh_tag : assert (!f_tag_live);
`elsif FORMAL

`ifdef FP_FULL_REUSE
    always_comb if (i_rst_n) assert (!pipe_in || !f_tag_live);
`else
    always_comb if (i_rst_n) assume (!pipe_in || !f_tag_live);
`endif
`else
    always @(posedge i_clk) if (reset_seen_q && i_rst_n && pipe_in && f_tag_live)
      $error("fp_shim: pipelined issue reuses live tag %0d", i_rs_issue.rob_tag);
`endif
`undef FP_LIVE_TAG_PROOF
`endif

`ifdef FORMAL
    // FP_RS presents a pipelined operation only with a credit.

`ifdef FP_FULL_REUSE
    always_comb if (i_rst_n) assert (!pipe_in || !pipe_busy_q);
`else
    always_comb if (i_rst_n) assume (!pipe_in || !pipe_busy_q);
`endif

    logic [FifoAw+1:0] f_occupancy;
    logic [FastSkidAw:0] f_fast_skid_credit;
    always_comb begin
      f_occupancy = (FifoAw + 2)'(fifo_count) + (FifoAw + 2)'(fast_skid_count);
      for (int k = 0; k < PipeDepth; k++) f_occupancy = f_occupancy + (FifoAw + 2)'(trk_valid[k]);
      for (int k = 0; k < FastDepth; k++)
      f_occupancy = f_occupancy + (FifoAw + 2)'(fast_trk_valid[k]);
      f_fast_skid_credit = fast_skid_count;
      for (int k = FastDepth; k < PipeDepth; k++)
      f_fast_skid_credit = f_fast_skid_credit + (FastSkidAw + 1)'(trk_valid[k]);
    end

`ifdef FP_FULL_REUSE
`include "fp_pipe_full_reuse.svh"
`endif
    always_comb begin
      if (i_rst_n) begin
        p_occupancy_bound : assert (f_occupancy <= (FifoAw + 2)'(FifoDepth));
        p_no_fifo_overflow :
        assert (!(fifo_push && !fifo_pop && fifo_count == (FifoAw + 1)'(FifoDepth)));
        p_count_bound : assert (fifo_count <= (FifoAw + 1)'(FifoDepth));
        p_pointer_relation : assert (fifo_wr_ptr - fifo_rd_ptr == fifo_count[FifoAw-1:0]);
        p_flushed_only_valid : assert ((trk_flushed & ~trk_valid) == '0);
        p_fast_flushed_only_valid : assert ((fast_trk_flushed & ~fast_trk_valid) == '0);
        p_trk_fast_mutex : assert ((trk_valid[FastDepth-1:0] & fast_trk_valid) == '0);
        p_fast_skid_credit_inv : assert (f_fast_skid_credit <= (FastSkidAw + 1)'(FastSkidMax));
        p_fast_skid_bound : assert (fast_skid_count <= (FastSkidAw + 1)'(FastSkidMax));
        p_no_fast_skid_overflow :
        assert (!(fast_skid_push && !fast_skid_pop &&
                  fast_skid_count == (FastSkidAw + 1)'(FastSkidDepth)));
        p_fast_skid_ptr_rel :
        assert (fast_skid_wr_ptr - fast_skid_rd_ptr == fast_skid_count[FastSkidAw-1:0]);
      end
    end

    // Ghost shift registers of FMA and fast issues: every tracker entry is the
    // issue k + 1 cycles earlier with the same tag, flushed once covered.
    logic [PipeDepth-1:0] f_iss_valid;
    logic [TagW-1:0] f_iss_tag[PipeDepth];
    logic [FastDepth-1:0] f_fast_iss_valid;
    logic [TagW-1:0] f_fast_iss_tag[FastDepth];
    always @(posedge i_clk) begin
      if (!i_rst_n || i_flush) begin
        f_iss_valid      <= '0;
        f_fast_iss_valid <= '0;
      end else begin
        f_iss_valid      <= {f_iss_valid[PipeDepth-2:0], fma_in};
        f_fast_iss_valid <= {f_fast_iss_valid[FastDepth-2:0], fast_in};
      end
      f_iss_tag[0]      <= i_rs_issue.rob_tag;
      f_fast_iss_tag[0] <= i_rs_issue.rob_tag;
      for (int k = 1; k < PipeDepth; k++) f_iss_tag[k] <= f_iss_tag[k-1];
      for (int k = 1; k < FastDepth; k++) f_fast_iss_tag[k] <= f_fast_iss_tag[k-1];
    end
    always_comb begin
      if (i_rst_n) begin
        for (int k = 0; k < PipeDepth; k++) begin
          assert (trk_valid[k] == f_iss_valid[k]);  // FMA tracker valid matches the issue
          if (trk_valid[k]) assert (trk_tag[k] == f_iss_tag[k]);  // and its tag
        end
        for (int k = 0; k < FastDepth; k++) begin
          assert (fast_trk_valid[k] == f_fast_iss_valid[k]);  // fast tracker valid matches issue
          if (fast_trk_valid[k]) assert (fast_trk_tag[k] == f_fast_iss_tag[k]);  // and its tag
        end
      end
    end

    // The wake names the entry that reaches the selected tail next cycle, and
    // any surviving fast offer enters the result FIFO directly. (64-bit value
    // identity is proved in fp_forward_fifo_formal and fp_shim_fast_pipe_equiv
    // so fp_shim_pipe stays a pure control/tag proof without payload bits.)
    always @(posedge i_clk) begin
      if (f_past_valid && i_rst_n && $past(
              i_rst_n
          ) && $past(
              o_fwd_wake_valid
          ) && !$past(
              i_flush
          )) begin
        p_wake_then_tail :
        assert (fwd_from_fast_q == $past(
            fast_offer
        ) && (fwd_from_fast_q ?
            (fast_trk_valid[FastDepth-1] && fast_trk_tag[FastDepth-1] == $past(
                o_fwd_wake_tag
            ) && !fma_tail_live && !fast_skid_nonempty &&
             (!fast_tail_live || (fast_direct_push && fifo_push && fifo_wr_tag == $past(
                 o_fwd_wake_tag
             )))) :
            (trk_valid[PipeDepth-1] && trk_tag[PipeDepth-1] == $past(
                o_fwd_wake_tag
            ) && (!fma_tail_live || (fifo_push && fifo_wr_tag == $past(
                o_fwd_wake_tag
            ))))));
      end
    end

    // A squashed pipelined operation never completes and never wakes until
    // a new issue reuses its tag.
    logic f_pwatch_live_issue, f_pwatch_squash, f_pwatch_dead_q;
    assign f_pwatch_live_issue = pipe_in && (i_rs_issue.rob_tag == f_watch_tag);
    assign f_pwatch_squash = (i_flush || (i_flush_en && is_younger(
        f_watch_tag, i_flush_tag, i_rob_head_tag
    ))) && (f_pwatch_live_issue || (|(trk_valid & ~trk_flushed)) ||
            (|(fast_trk_valid & ~fast_trk_flushed)) || fast_skid_nonempty || fifo_nonempty);
    always @(posedge i_clk) begin
      if (!i_rst_n) f_pwatch_dead_q <= 1'b0;
      else if (f_pwatch_squash) f_pwatch_dead_q <= 1'b1;
      else if (f_pwatch_live_issue) f_pwatch_dead_q <= 1'b0;
    end
    always_comb begin
      if (i_rst_n && f_pwatch_dead_q) begin
        p_pipe_no_stale_complete :
        assert (!(o_pipe_complete.valid && o_pipe_complete.tag == f_watch_tag &&
                                             !(i_flush_en && is_younger(
            f_watch_tag, i_flush_tag, i_rob_head_tag
        ))));
        p_pipe_no_stale_wake : assert (!(o_fwd_wake_valid && o_fwd_wake_tag == f_watch_tag));
      end
    end

    // A watched issue completes at most once. Count its valid completion
    // only when the adapter accepts it.
    logic [1:0] f_pwatch_done;
    logic f_pwatch_open;
    always @(posedge i_clk) begin
      if (!i_rst_n || f_pwatch_squash) begin
        f_pwatch_open <= 1'b0;
        f_pwatch_done <= '0;
      end else if (f_pwatch_live_issue) begin
        f_pwatch_open <= 1'b1;
        f_pwatch_done <= '0;
      end else if (f_pwatch_open && o_pipe_complete.valid && i_pipe_accepted &&
                   o_pipe_complete.tag == f_watch_tag && f_pwatch_done != 2'd3) begin
        f_pwatch_done <= f_pwatch_done + 2'd1;
      end
    end
    always_comb begin
      if (i_rst_n) p_pipe_at_most_once : assert (f_pwatch_done <= 2'd1);
    end

    // Inductive strengthening: live (unflushed) entries carrying the watched
    // tag across both trackers, the fast skid FIFO, and the result FIFO.
    logic [5:0] f_live_watch;
    always_comb begin
      f_live_watch = '0;
      for (int k = 0; k < PipeDepth; k++)
      if (trk_valid[k] && !trk_flushed[k] && trk_tag[k] == f_watch_tag) f_live_watch += 6'd1;
      for (int k = 0; k < FastDepth; k++)
      if (fast_trk_valid[k] && !fast_trk_flushed[k] && fast_trk_tag[k] == f_watch_tag)
        f_live_watch += 6'd1;
      for (int i = 0; i < FastSkidDepth; i++)
      if (f_skid_slot_used[i] && !fast_skid_flushed[i] && fast_skid_tag[i] == f_watch_tag)
        f_live_watch += 6'd1;
      for (int i = 0; i < FifoDepth; i++)
      if (f_slot_used[i] && !fifo_flushed[i] && fifo_tag[i] == f_watch_tag) f_live_watch += 6'd1;
    end
    // Live tags are pairwise distinct (the issue assumption keeps them so).
    localparam int unsigned NLive = PipeDepth + FastDepth + FastSkidDepth + FifoDepth;
    logic [NLive-1:0] f_live;
    logic [ TagW-1:0] f_live_tag[NLive];
    always_comb begin
      for (int k = 0; k < PipeDepth; k++) begin
        f_live[k] = trk_valid[k] && !trk_flushed[k];
        f_live_tag[k] = trk_tag[k];
      end
      for (int k = 0; k < FastDepth; k++) begin
        f_live[PipeDepth+k] = fast_trk_valid[k] && !fast_trk_flushed[k];
        f_live_tag[PipeDepth+k] = fast_trk_tag[k];
      end
      for (int i = 0; i < FastSkidDepth; i++) begin
        f_live[PipeDepth+FastDepth+i] = f_skid_slot_used[i] && !fast_skid_flushed[i];
        f_live_tag[PipeDepth+FastDepth+i] = fast_skid_tag[i];
      end
      for (int i = 0; i < FifoDepth; i++) begin
        f_live[PipeDepth+FastDepth+FastSkidDepth+i] = f_slot_used[i] && !fifo_flushed[i];
        f_live_tag[PipeDepth+FastDepth+FastSkidDepth+i] = fifo_tag[i];
      end
    end
    logic f_live_distinct;
    always_comb begin
      f_live_distinct = 1'b1;
      for (int a = 0; a < NLive; a++)
      for (int b = a + 1; b < NLive; b++)
      if (f_live[a] && f_live[b] && f_live_tag[a] == f_live_tag[b]) f_live_distinct = 1'b0;
    end
    always_comb begin
      if (i_rst_n) begin
        p_live_tags_distinct : assert (f_live_distinct);
        p_live_watch_unique : assert (f_live_watch <= 6'd1);
        if (f_pwatch_dead_q) p_dead_has_no_live : assert (f_live_watch == '0);
        if (f_pwatch_open && f_pwatch_done == '0) p_open_is_live : assert (f_live_watch == 6'd1);
        if (f_pwatch_done != '0) p_done_has_no_live : assert (f_live_watch == '0);
        if (!f_pwatch_open) p_closed_has_no_done : assert (f_pwatch_done == '0);
        if (!f_pwatch_open) p_closed_has_no_live : assert (f_live_watch == '0);
      end
    end

    always @(posedge i_clk) begin
      cover_pipe_reset_while_active :
      cover (f_past_valid && !i_rst_n &&
             (fifo_nonempty || fast_skid_nonempty || (|trk_valid) || (|fast_trk_valid)));
      if (i_rst_n) begin
        cover_pipe_complete : cover (o_pipe_complete.valid && i_pipe_accepted);
`ifndef FP_SHIM_REAL_ENGINES
        // The 16-entry FIFO fills in 17 cycles after reset. The abstract
        // cover reaches that state. The real-engine cover stops at depth 16.
        // Both safety proofs use induction.
        cover_pipe_busy : cover (pipe_busy_q);
`endif
        cover_pipe_wake : cover (o_fwd_wake_valid);
        cover_fast_fwd_wake : cover (fast_offer);
        cover_fast_fwd_data : cover (fwd_from_fast_q && fast_direct_push);
        cover_fast_fwd_fma_collision :
        cover (fma_offer && fast_trk_valid[FastDepth-2] && !fast_trk_flushed[FastDepth-2]);
        cover_fast_fwd_skid_suppress :
        cover (fast_trk_valid[FastDepth-2] && !fast_trk_flushed[FastDepth-2] &&
               !fma_offer && !fast_offer);
        cover_pipe_once : cover (f_pwatch_done == 2'd1);
        cover_pipe_flushed_head : cover (fifo_nonempty && fifo_head_flushed);
        cover_fast_direct_push : cover (fast_direct_push);
        cover_fast_skid_push : cover (fast_skid_push);
        cover_fast_skid_drain : cover (fast_skid_drain_live);
        cover_fast_skid_flushed_head : cover (fast_skid_nonempty && fast_skid_head_flushed);
        cover_fast_skid_max : cover (fast_skid_count == (FastSkidAw + 1)'(FastSkidMax));
      end
    end
`endif
  end else begin : g_no_pipe
    assign o_pipe_complete  = '0;
    assign o_pipe_busy      = 1'b0;
    assign o_pipe_active = 1'b0;
    assign o_fwd_wake_valid = 1'b0;
    assign o_fwd_wake_tag   = '0;
    assign o_fwd_value      = '0;
    logic unused_no_pipe;
    assign unused_no_pipe = i_pipe_accepted;
  end

`ifdef FORMAL
`ifndef FP_SHIM_REAL_ENGINES
`undef FP_SHIM_ABSTRACT_PROOF
`endif
`undef FP_SHIM_ABSTRACT_PIPE
`elsif FP_SHIM_ABSTRACT_PROOF
`undef FP_SHIM_ABSTRACT_PIPE
`endif
endmodule : fp_shim
