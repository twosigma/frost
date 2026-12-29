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

// DOT_FP_PAIR lets an FP instruction join a packed dot. FP_ROLLING lets an FP
// instruction read its next register group ahead. Bound to vec_unit with both
// options on, these checks show that no instruction does both, and that nothing
// issues beside an instruction that reads ahead. The program, stalls, flushes and
// memory traffic are free, and the proof is by induction.
//
// The integer executor, register file, FP lanes and memory units have free
// outputs. The proof assumes three facts about its surroundings:
//   - The integer executor is idle after reset, stays idle until it accepts an
//     instruction, and offers a handoff only while it is busy. vec_int_idle proves
//     this on the executor and assumes p_int_handoff in return. The outputs in
//     question come from registers, so neither proof uses the other's result for
//     the same clock.
//   - A committed instruction arrives with the class recorded at dispatch.
//     p_class shows that every recorded class names at most one executor.
//   - Commit leaves room in the queue for every arrival. vec_fp_roll_csr checks
//     the count.
module vec_fp_exclusive_formal #(
    parameter int unsigned ClassW = 3
) (
    input logic i_clk,
    input logic i_rst,
    input logic [ClassW-1:0] alloc_class,
    input logic push,
    input logic [ClassW-1:0] push_class,
    input logic [2:0] head_q,
    input logic [2:0] tail_q,
    input logic [3:0] count_q,
    input logic [141:0] viq_q[8],
    input logic [ClassW-1:0] viq_class_q[8],
    input logic [10:0] viq_stream_q[8],
    input logic [4:0] viq_pair_q[8],
    input logic stream_clear_q,
    input logic pop_grp,
    input logic pop_int_exec,
    input logic pop_crypto_exec,
    input logic pop_mx_exec,
    input logic int_idle,
    input logic mx_idle,
    input logic dot_owned_q,
    input logic join_fp,
    input logic group_empty,
    input logic aux_idle,
    input logic crypto_idle,
    input logic fp_idle,
    input logic int_finishing,
    input logic int_stream_ready,
    // An FP instruction that joined a dot is in flight, seen by the issue logic
    // and by the FP executor.
    input logic pair_fp_q,
    input logic dot_pair_q,
    // The instruction in the FP executor reads ahead.
    input logic roll_q,
    input logic roll_retry_q,
    input logic [4:0] fp_state,
    input logic [5:0] fp_op,
    input logic [2:0] lane_kind,
    input logic iter_flight,
    input logic [1:0] owned,
    active,
    input logic launch
);
  `include "vec_stream_form.svh"
  // The queue's three records, laid out as in vec_unit.
  typedef struct packed {
    logic [31:0] insn;
    logic [63:0] scalar;
    logic [15:0] vl;
    logic [8:0]  vtype;
    logic [15:0] vstart;
    logic [4:0]  rounding;
  } entry_t;
  typedef struct packed {
    logic valid, mul, mac, wide, long_run, single;
    logic [4:0] vd;
  } stream_t;
  typedef struct packed {logic dot, cvt, fma, scale, grp;} pair_class_t;
  localparam logic [ClassW-1:0] ClassGroup = 0, ClassInt = 1, ClassFp = 2;

  // Every queued instruction belongs to one executor. Its sharing marks agree
  // with that executor, and its stream mark agrees with the instruction.
  logic [7:0] form, entry_ok;
  always_comb begin
    for (int i = 0; i < 8; i++) begin
      entry_t entry;
      stream_t stream;
      pair_class_t pair;
      entry = entry_t'(viq_q[i]);
      stream = stream_t'(viq_stream_q[i]);
      pair = pair_class_t'(viq_pair_q[i]);
      form[i] = stream_form(entry.insn, entry.vl, entry.vstart);
      entry_ok[i] = $onehot0(viq_class_q[i]) && (!stream.valid || form[i]) &&
          (!pair.dot || viq_class_q[i] == ClassInt) &&
          (!(pair.cvt || pair.fma || pair.scale) ||
           (viq_class_q[i] == ClassFp && entry.insn[31:26] inside {6'h12, 6'h2c, 6'h38})) &&
          (!pair.grp || viq_class_q[i] == ClassGroup);
    end
  end
  logic entries_ok;
  always_comb begin
    entries_ok = 1'b1;
    for (int i = 0; i < 8; i++) begin
      if ({1'b0, 3'(i) - head_q} < count_q) entries_ok &= entry_ok[i];
    end
  end
  stream_t head_stream;
  assign head_stream = stream_t'(viq_stream_q[head_q]);

  logic past = 1'b0, int_quiet_q;
  always_ff @(posedge i_clk) begin
    past <= 1'b1;
    int_quiet_q <= i_rst || (int_idle && !pop_int_exec);
  end
  always_comb begin
    if (!past) assume (i_rst);
    if (past) assume (!int_quiet_q || int_idle);
    assume (!(int_finishing || int_stream_ready) || !int_idle);
    assume (!push || $onehot0(push_class));
    assume (!(push && count_q == 8));
    p_class : assert ($onehot0(alloc_class));
    if (past) begin
      p_queue : assert (count_q <= 8 && tail_q == head_q + count_q[2:0] && entries_ok);
      p_stream_clear : assert (!stream_clear_q || (count_q != 0 && head_stream.valid));
      p_int_handoff :
      assert (!pop_int_exec || aux_idle || int_finishing || (int_stream_ready && form[head_q]));
      // A stale dot owner could admit join_fp while the matrix unit
      // holds port 0. Track this even before an FP issue.
      p_matrix_owner : assert (mx_idle || (!dot_owned_q && !join_fp));
      if (!fp_idle) begin
        p_same_view : assert (pair_fp_q == dot_pair_q);
        p_exclusive : assert (!(pair_fp_q && roll_q));
        p_alone_beside_dot :
        assert (mx_idle && (pair_fp_q || (aux_idle && crypto_idle && group_empty)));
        p_no_matrix : assert (mx_idle && !pop_mx_exec);
        p_no_crypto : assert (crypto_idle);
        p_roll_alone :
        assert (!roll_q || !(pop_grp || pop_int_exec || pop_crypto_exec || pop_mx_exec || join_fp));
      end
      p_roll_unpaired : assert (!((roll_q || roll_retry_q) && dot_pair_q));
      if (dot_pair_q && fp_state != 0) begin
        p_pair_op : assert (fp_op inside {6'h12, 6'h2c, 6'h38});
        p_pair_kind : assert (fp_state == 1 || lane_kind != 2);
      end
      if (iter_flight && launch && lane_kind == 2) begin
        p_iter_alone :
        assert (!fp_idle && !pair_fp_q && !dot_pair_q &&
            !(pop_grp || pop_int_exec || pop_crypto_exec || pop_mx_exec || join_fp));
        p_iter_disjoint : assert (!(active & owned));
        c_iter_overlap : cover (!i_rst);
        c_iter_disjoint : cover (!i_rst && (|owned) && (|active));
      end
      if (ClassW == 4) c_matrix : cover (pop_mx_exec);
      c_int : cover (push && push_class == ClassInt);
      c_roll : cover (!fp_idle && roll_q);
      c_join : cover (join_fp);
      c_dot_beside_fp : cover (pair_fp_q && pop_int_exec);
    end
  end
endmodule

bind vec_unit vec_fp_exclusive_formal #(
    .ClassW(ClassW)
) exclusive (
    .i_clk,
    .i_rst,
    .alloc_class,
    .push,
    .push_class,
    .head_q,
    .tail_q,
    .count_q,
    .viq_q,
    .viq_class_q,
    .viq_stream_q,
    .viq_pair_q(gen_pair.viq_pair_q),
    .stream_clear_q,
    .pop_grp,
    .pop_int_exec,
    .pop_crypto_exec,
    .pop_mx_exec,
    .int_idle(u_engine.int_exec_idle),
    .mx_idle(u_engine.mx_idle),
    .dot_owned_q,
    .join_fp,
    .group_empty,
    .aux_idle,
    .crypto_idle,
    .fp_idle,
    .int_finishing(eng_int_finishing),
    .int_stream_ready(eng_int_stream_ready),
    .pair_fp_q,
    .dot_pair_q(u_engine.u_fp_exec.dot_pair_q),
    .roll_q(u_engine.u_fp_exec.roll_q),
    .roll_retry_q(u_engine.u_fp_exec.roll_retry_q),
    .fp_state(u_engine.u_fp_exec.state),
    .fp_op(u_engine.u_fp_exec.f6),
    .lane_kind(u_engine.u_fp_exec.lane_kind_q),
    .owned(u_engine.u_fp_exec.iter_owned_q),
    .active(u_engine.u_fp_exec.stream_active_q[1:0]),
    .iter_flight(u_engine.u_fp_exec.iter_flight_q),
    .launch(u_engine.u_fp_exec.stream_launch)
);
