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

// Bind to the CPU so that the raw registered commit, vector unit, CSR
// address, scalar reports and trap/step controls share the same history.
module vec_fp_roll_csr_formal #(
    parameter int unsigned ClassW = 3,
    parameter logic [2:0] Matrix = 0
) (
    input logic clk,
    rst,
    raw_valid,
    raw_exception,
    unit_valid,
    unit_exception,
    input logic commit_arith,
    staged,
    pending,
    csr_commit,
    fp_report,
    scalar_report,
    input logic suppressed,
    forwarded,
    step,
    trap,
    redirect,
    issuing,
    rolling,
    input logic [11:0] address,
    input logic [2:0] op,
    frm,
    unit_frm,
    input logic [4:0] fp_flags,
    scalar_flags,
    accrued,
    input logic [7:0] data,
    input logic [3:0] count,
    input logic [2:0] head,
    tail,
    input logic [7:0] valid,
    input logic [ClassW-1:0] classes[8],
    input logic [1:0] effects[8],
    input logic pressure,
    active,
    active_flag,
    other_live,
    paired_fp,
    fp_idle,
    fp_live,
    input logic [141:0] entries[8],
    input logic [16+ClassW:0] staged_meta,
    raw_meta,
    head_meta,
    input logic [ClassW-1:0] alloc_class,
    input logic mx_report,
    input logic [31:0] staged_insn,
    raw_insn,
    input logic head_valid,
    head_fault,
    head_arith,
    head_csr,
    allocating,
    allocating_arith,
    stored_arith,
    head_uses_queue,
    input logic [31:0] head_insn,
    input logic [11:0] head_addr,
    input logic waiting,
    ack,
    translation,
    input riscv_pkg::serial_state_e serial
);
  // Induction facts are checked along with the status properties. A
  // marked row follows its instruction from the ROB through the queue,
  // then remains active through the last registered report.
  function automatic logic marks_fp(input logic [31:0] insn);
    return insn[6:0] == riscv_pkg::OPC_OP_V && insn[13:12] == 1;
  endfunction
  // Class bit 1 selects the ordinary FP executor. The optional fourth
  // class bit selects both matrix executors, only funct3=001 writes flags.
  function automatic logic fp_writer(input logic [ClassW-1:0] kind, input logic [31:0] insn);
    return kind[1] || (ClassW == 4 && kind[ClassW-1] && insn[14:12] == 3'b001);
  endfunction
  logic ring_ok;
  always_comb begin
    ring_ok = count <= 8 && tail == head + 3'(count);
    for (int k = 0; k < 8; k++) begin
      ring_ok &= valid[k] == ({1'b0, (3'(k) - head)} < count);
      if (valid[k] && fp_writer(classes[k], entries[k][141-:32])) ring_ok &= effects[k][1];
    end
  end
  wire [4:0] occupied = {1'b0, count} + 5'(staged);
  wire capacity = occupied + 5'(commit_arith) <= 8 && (pressure || occupied < 6);
  wire owners = (!other_live || active) && (!(fp_live || fp_report) || (active && active_flag));
  // The first head cycle precedes the registered metadata write.
  wire head_class = allocating ? allocating_arith : stored_arith;
  wire [ClassW-1:0] head_exec = allocating ? alloc_class : head_meta[7+:ClassW];
  wire head_marked = !head_arith || !fp_writer(head_exec, head_insn) || marks_fp(head_insn);
  wire head_ok = !head_valid || head_fault || (head_arith == head_class &&
      head_arith == head_uses_queue && !(head_arith && head_csr) && head_marked);
  wire raw_ok = !commit_arith || (!csr_commit && (!fp_writer(
      raw_meta[7+:ClassW], raw_insn
  ) || marks_fp(
      raw_insn
  )));
  wire staged_ok = !staged || !fp_writer(
      staged_meta[7+:ClassW], staged_insn
  ) || marks_fp(
      staged_insn
  );
  wire metadata = head_ok && raw_ok && staged_ok;
  wire serial_ok = (serial == riscv_pkg::SERIAL_IDLE || serial == riscv_pkg::SERIAL_TRAP_WAIT ||
      serial == riscv_pkg::SERIAL_CSR_EXEC) &&
      ((serial == riscv_pkg::SERIAL_CSR_EXEC) == (waiting || ack)) &&
      (!(waiting || ack) || (head_valid && !head_fault && head_csr && !translation && !raw_valid));
  wire head_flags = head_addr == riscv_pkg::CsrFflags || head_addr == riscv_pkg::CsrFcsr;

  logic past = 0;
  logic [7:0] previous, merged;
  logic [4:0] next_flags;
  logic [2:0] next_frm;
  wire access_flags = csr_commit &&
      (address == riscv_pkg::CsrFflags || address == riscv_pkg::CsrFcsr);
  always_comb begin
    case (address)
      riscv_pkg::CsrFflags: previous = {3'b0, accrued};
      riscv_pkg::CsrFrm: previous = {5'b0, frm};
      default: previous = {frm, accrued};
    endcase
    case (op[1:0])
      1: merged = data;
      2: merged = previous | data;
      3: merged = previous & ~data;
      default: merged = previous;
    endcase
    next_flags = accrued | (fp_report ? fp_flags : 5'd0);
    if (scalar_report && !suppressed && !(csr_commit && address == riscv_pkg::CsrFrm && !fp_report))
      next_flags |= scalar_flags;
    if (access_flags) next_flags = merged[4:0];
    next_frm = frm;
    if (csr_commit && address == riscv_pkg::CsrFrm) next_frm = merged[2:0];
    if (csr_commit && address == riscv_pkg::CsrFcsr) next_frm = merged[7:5];
  end
  always @(posedge clk) begin
    past <= 1;
    if (!past) assume (rst);
    if (past) begin
      p_raw : assert (unit_valid == raw_valid && unit_exception == raw_exception);
      p_staged : assert (staged == $past(!rst && commit_arith));
      p_exception : assert (!raw_exception || !commit_arith);
      p_mode : assert (vec_pkg::FpRolling || !rolling);
      p_frm_path : assert (frm == unit_frm);
      p_fflags : assert (accrued == ($past(rst) ? 0 : $past(next_flags)));
      p_frm : assert (frm == ($past(rst) ? 0 : $past(next_frm)));
      p_suppress : assert (suppressed == $past(!rst && access_flags && forwarded));
      if (!rst) begin
        p_wait :
        assert ((!access_flags || !pending) && serial_ok && (!ack || !head_flags || !pending));
        // Pairing may retain the CSR entry after a read. The FP port
        // can still be busy after the context has stopped accepting work.
        p_pair_owner : assert (!paired_fp || (active && active_flag));
        p_fp_owner : assert (fp_idle || (active && active_flag));
        p_pending : assert ((!fp_report || pending) && ring_ok && capacity && owners && metadata);
        p_nonzero : assert (!fp_report || fp_flags != 0);
        c_issue : cover (issuing);
        if (Matrix[2]) c_matrix_report : cover (mx_report && pending);
        c_report : cover (fp_report && scalar_report);
        c_clear : cover (access_flags && accrued != 0 && next_flags == 0);
        c_frm : cover (csr_commit && address == riscv_pkg::CsrFrm && pending);
        c_redirect : cover (redirect && pending);
        c_trap : cover (trap && pending);
        c_step : cover (step && pending);
        if (vec_pkg::FpRolling) c_rolling : cover (rolling);
      end
    end
  end
endmodule

bind cpu_ooo vec_fp_roll_csr_formal #(
    .ClassW(riscv_pkg::zvvm_compute_enabled(1'b1, VLEN) ? 4 : 3),
    .Matrix(riscv_pkg::zvvm_datapaths(1'b1, VLEN))
) fp_status (
    .clk(i_clk),
    .rst(rst_self),
    .raw_valid(rob_commit.valid),
    .raw_exception(rob_commit.exception),
    .unit_valid(gen_vector_unit.u_vec_unit.i_commit_valid),
    .unit_exception(gen_vector_unit.u_vec_unit.i_commit_exception),
    .commit_arith(gen_vector_unit.u_vec_unit.varith_commit_only),
    .staged(gen_vector_unit.u_vec_unit.cpush_valid_q),
    .pending(vec_csr_pending[1]),
    .csr_commit(csr_commit_fire),
    .fp_report(vec_fp_flags_valid),
    .scalar_report(csr_file_inst.i_fp_flags_valid),
    .suppressed(csr_file_inst.fflags_suppress_forwarded_wb),
    .forwarded(csr_file_inst.i_fp_flags_ma_valid || csr_file_inst.i_fp_flags_wb_valid),
    .step(step_done_q),
    .trap(trap_taken),
    .redirect(flush_all),
    .issuing(gen_vector_unit.u_vec_unit.pop_fp_exec),
    .rolling(gen_vector_unit.u_vec_unit.u_engine.u_fp_exec.roll_q),
    .address(rob_commit.csr_addr),
    .op(rob_commit.csr_op),
    .frm(csr_file_inst.frm),
    .unit_frm(gen_vector_unit.u_vec_unit.i_frm),
    .fp_flags(vec_fp_flags),
    .scalar_flags(csr_file_inst.i_fp_flags),
    .accrued(csr_file_inst.fflags),
    .data(csr_write_data_from_commit[7:0]),
    .count(gen_vector_unit.u_vec_unit.count_q),
    .head(gen_vector_unit.u_vec_unit.head_q),
    .tail(gen_vector_unit.u_vec_unit.tail_q),
    .valid(gen_vector_unit.u_vec_unit.viq_valid_q),
    .classes(gen_vector_unit.u_vec_unit.viq_class_q),
    .effects(gen_vector_unit.u_vec_unit.viq_csr_q),
    .pressure(gen_vector_unit.u_vec_unit.queue_pressure_q),
    .active(gen_vector_unit.u_vec_unit.non_grp_busy_q),
    .active_flag(gen_vector_unit.u_vec_unit.active_csr_q[1]),
    .other_live(gen_vector_unit.u_vec_unit.u_engine.clients.live),
    // A joined FP instruction also owns the active CSR entry. A dot may
    // issue alongside it and retain that entry even after its last read.
    .paired_fp(gen_vector_unit.u_vec_unit.pair_fp_q),
    .fp_idle(gen_vector_unit.u_vec_unit.fp_idle),
    .fp_live(gen_vector_unit.u_vec_unit.u_engine.u_fp_exec.context_busy ||
        gen_vector_unit.u_vec_unit.u_engine.clients.mx_fp_live),
    .mx_report(gen_vector_unit.u_vec_unit.u_engine.mx_flags_valid),
    .entries(gen_vector_unit.u_vec_unit.viq_q),
    // Seven register footprint bits below the class in each metadata record.
    .staged_meta(gen_vector_unit.u_vec_unit.cpush_meta_q),
    .raw_meta(gen_vector_unit.u_vec_unit.rob_meta_q[rob_commit.tag]),
    .staged_insn(gen_vector_unit.u_vec_unit.cpush_entry_q[141-:32]),
    .raw_insn(gen_vector_unit.u_vec_unit.insn_q[rob_commit.tag]),
    .head_valid(source.valid_q),
    .head_fault(source.fault_q),
    .head_arith(source.arithmetic_q),
    .head_csr(source.csr_q),
    .allocating(gen_vector_unit.u_vec_unit.alloc_q_valid),
    .allocating_arith(gen_vector_unit.u_vec_unit.alloc_q_is_varith),
    .stored_arith(gen_vector_unit.u_vec_unit.is_varith_q[head_tag]),
    .head_uses_queue(gen_vector_unit.u_vec_unit.head_uses_viq_q[head_tag]),
    .alloc_class(gen_vector_unit.u_vec_unit.alloc_class),
    .head_meta(gen_vector_unit.u_vec_unit.rob_meta_q[head_tag]),
    .head_insn(gen_vector_unit.u_vec_unit.insn_q[head_tag]),
    .head_addr(rob_trap_insn[31:20]),
    .waiting(csr_vec_wait_q),
    .ack(csr_done_ack),
    .translation(u_tomasulo.u_rob.rob_serializer_inst.translation_csr_owner_q),
    .serial(u_tomasulo.u_rob.serial_state)
);

// A ready ROB head stands for the speculative machine. Present its
// allocation to the vector tag tables one cycle before it reaches the
// head. Keep the tag and instruction until retirement or a full flush.
// Alternating tags separate a retiring entry from its replacement even
// when the registered commit and metadata write coincide.
module vec_fp_roll_head (
    input logic clk,
    rst,
    retire,
    redirect,
    squash
);
  (* anyseq *) logic offer, fault, arithmetic, csr, second, crypto;
  (* anyseq *)logic [31:0] insn;
  (* anyseq *)logic [63:0] operand;
  (* anyseq *) logic [4:0] flags, flags2;

  logic valid_q, tag_q, fault_q, csr_q, arithmetic_q;
  logic [31:0] insn_q;
  logic [63:0] operand_q;

  wire allocate = offer && (!valid_q || retire) && !rst && !redirect && !squash;
  localparam int TagW = riscv_pkg::ReorderBufferTagWidth;
  wire [TagW-1:0] alloc_tag = TagW'(!tag_q);
  wire [TagW-1:0] head_tag = TagW'(tag_q);
  // Allow either FP form, arbitrary OP-V fields and OP-VE groups.
  // A non-vector head is a CSR operation or a scalar flag source.
  wire [6:0] opcode = crypto && insn[14:12] == 3'b010 ? riscv_pkg::OPC_OP_VE : riscv_pkg::OPC_OP_V;
  wire [31:0] instruction = arithmetic ? {insn[31:7], opcode} : {insn[31:7], 7'h73};
  wire empty = !valid_q;
  wire ready = valid_q && !fault_q;
  wire [11:0] addr = insn_q[31:20];
  wire [2:0] op = insn_q[14:12];

  wire scalar = !arithmetic_q && !csr_q;
  wire pairable = !csr_q;

  always_ff @(posedge clk) begin
    if (rst || redirect) begin
      valid_q <= 0;
      tag_q   <= 0;
    end else begin
      if (retire || allocate) valid_q <= allocate;
      if (allocate) begin
        tag_q <= !tag_q;
        fault_q <= fault;
        csr_q <= csr && !arithmetic;
        arithmetic_q <= arithmetic;
        insn_q <= instruction;
        operand_q <= operand;
      end
    end
  end
endmodule

bind cpu_ooo vec_fp_roll_head source (
    .clk(i_clk),
    .rst(rst_self),
    .retire(rob_commit_valid_raw),
    .redirect(flush_all),
    .squash(flush_en || commit_recovery_flush_after_head)
);

// A stream-ready or finishing indication requires outstanding work
// on that executor. Neither abstract client can start itself. Their
// latency, final read and all other client outputs remain arbitrary.
module vec_fp_roll_clients #(
    parameter bit MatrixFp = 0
) (
    input logic clk,
    rst,
    issue_int,
    issue_crypto,
    issue_mx,
    mx_is_fp,
    idle_mx,
    idle_int,
    idle_crypto,
    ready_int,
    finish_int,
    ready_crypto
);
  logic int_live, crypto_live;
  // Track the concrete matrix controller and its selected format until
  // idle, including the final cycle when a BF16 report may still fire.
  logic mx_fp_q;
  wire  mx_fp_live = !idle_mx && mx_fp_q;
  wire  live = int_live || crypto_live || !idle_mx;
  // Relate the shadow to the concrete flag pipeline. These are induction
  // invariants, including when a new operation has zero active columns.
  if (MatrixFp) begin : gen_matrix_owner
    wire [13:1] last = vec_engine.gen_mx_exec.u_matrix_exec.gen_bf16_exec.last_q;
    wire busy = vec_engine.gen_mx_exec.u_matrix_exec.gen_bf16_exec.busy_q;
    wire [2:0] state = vec_engine.gen_mx_exec.u_matrix_exec.gen_bf16_exec.state_q;
    // BF_IDLE and BF_DRAIN in the production controller.
    wire idle = state == 3'd0;
    wire drain = state == 3'd5;
    logic past = 0;
    always @(posedge clk) begin
      past <= 1;
      if (past && !rst) begin
        p_matrix_owner : assert (busy == !idle && (!busy || mx_fp_q));
        p_matrix_drain : assert ($onehot0(last) && ((|last) == drain));
        p_matrix_flags : assert (!vec_engine.mx_flags_valid || last[13]);
      end
    end
  end
  always_ff @(posedge clk) begin
    if (issue_mx) mx_fp_q <= mx_is_fp;
    int_live <= !rst && (issue_int || (int_live && !idle_int));
    crypto_live <= !rst && (issue_crypto || (crypto_live && !idle_crypto));
    if (!rst) begin
      a_integer : assume (!(ready_int || finish_int) || int_live);
      a_crypto : assume (!ready_crypto || crypto_live);
    end
  end
endmodule

bind vec_engine vec_fp_roll_clients #(
    .MatrixFp(ZvvmEnabled[2])
) clients (
    .clk(i_clk),
    .rst(i_rst),
    .issue_int(i_int_valid),
    .issue_crypto(i_crypto_valid),
    .issue_mx(i_mx_valid),
    .mx_is_fp(i_insn[14:12] == 3'b001),
    .idle_mx(mx_idle),
    .idle_int(int_exec_idle),
    .idle_crypto(crypto_idle),
    .ready_int(o_int_stream_ready),
    .finish_int(o_int_finishing),
    .ready_crypto(o_crypto_stream_ready)
);
