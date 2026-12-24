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

// Reachability driver for bf16_retire. It replaces the fetch and predecode
// stages with one short program at the decode input, so every other stage from
// decode to the vector queue and its executors is the production logic. The
// program turns on the FP and vector state, sets vl and vstart, and then runs
// one of the scenarios:
//   0-2  Each BF16 form once, the first of them with a nonzero vstart. The
//        scenario selects which form comes first.
//   3    A multiply delays the retirement of the same three forms, and a
//        branch behind them mispredicts after a chosen delay.
//   4-5  A narrowing or a multiply-add at SEW 32, which traps as illegal.
// BF16_RETIRE_DRAIN fixes scenario 0 for the long search until the vector unit
// drains.
bind cpu_ooo bf16_retire_program bf16_program (
    .clk(i_clk),
    .stall(pipeline_ctrl.stall || post_flush_holdoff_q != 0),
    .flush(pipeline_ctrl.flush),
    .recover(checkpoint_restore),
    .retire({rob_commit_2.valid, rob_commit.valid})
);

module bf16_retire_program (
    input logic clk,
    stall,
    flush,
    recover,
    input logic [1:0] retire
);
  import riscv_pkg::*;
  localparam int Branch = 8, Length = 9;
  // Free, and sampled in reset.
  logic [6:0] choice;
  logic [2:0] scenario;
  logic [3:0] delay;
  // The script connects reset to i_rst and the two packets to the decode input.
  logic [1:0] clocks = 0;
  wire reset = clocks < 2;
  logic [3:0] next, retired, waited;
  from_pd_to_id_t first, second;

  function automatic logic [31:0] form(input logic [1:0] f);
    case (f)
      0: return 32'h4a469157;  // vfwcvtbf16.f.f.v v2, v4
      1: return 32'h4a8e9357;  // vfncvtbf16.f.f.w v6, v8
      default: return 32'heec69557;  // vfwmaccbf16.vv v10, v13, v12
    endcase
  endfunction
  function automatic logic [31:0] word(input logic [3:0] k);
    logic [1:0] f;
    f = scenario < 3 ? scenario[1:0] : 2'd2;
    case (k)
      0: return 32'h000020b7;  // lui x1, 2
      1: return 32'h60008093;  // addi x1, x1, 0x600
      2: return 32'h3000a073;  // csrs mstatus, x1
      // vsetivli x0, 8, e16 or e32, m1, ta, ma
      3: return scenario < 4 ? 32'hcc847057 : 32'hcd047057;
      4: return scenario == 3 ? 32'h02108133 : 32'h0080d073;  // mul x2, x1, x1; csrwi vstart, 1
      5: return scenario == 4 ? 32'h4a2e90d7 : scenario == 5 ? 32'hee621457 : form(f);
      6: return form(f == 2 ? 2'd0 : f + 2'd1);
      7: return form(f == 0 ? 2'd2 : f - 2'd1);
      default: return 32'h00100463;  // beq x0, x1, +8
    endcase
  endfunction
  wire [3:0] retired_next = retired + 4'(retire[0]) + 4'(retire[1]);
  // The branch waits for its delay, which starts once the last BF16 leaves.
  wire hold = next == Branch && (scenario != 3 || waited != delay);

  always_ff @(posedge clk) begin
    if (reset) clocks <= clocks + 1'b1;
    second <= '0;
    second.inject_nop <= 1'b1;
    if (reset) begin
`ifdef BF16_RETIRE_DRAIN
      {delay, scenario} <= '0;
`else
      {delay, scenario} <= choice;
`endif
      next <= 0;
      retired <= 0;
      waited <= 0;
      first <= '0;
      first.inject_nop <= 1'b1;
    end else begin
      retired <= retired_next;
      // A flush restarts at the oldest unretired instruction. A mispredicted
      // branch is the last one and leaves nothing to restart.
      if (flush) begin
        next <= recover ? 4'(Length) : retired_next;
        first.inject_nop <= 1'b1;
      end else if (!stall) begin
        first <= '0;
        first.inject_nop <= next == Length || hold;
        first.program_counter <= 64'h1000 + 64'({next, 2'b00});
        first.instruction <= word(next);
        first.raw_parcel <= 16'(word(next));
        first.source_reg_1_early <= 5'(word(next) >> 15);
        first.source_reg_2_early <= 5'(word(next) >> 20);
        first.btb_predicted_taken <= next == Branch;
        first.btb_predicted_target <= 64'h1000 + 64'({next, 2'b00}) + 64'd8;
        if (next == Branch && hold) waited <= waited + 4'(waited != delay);
        else if (next != Length) next <= next + 1'b1;
      end
    end
  end

  // Each form retires as a legal vector instruction, and the queue and the
  // executors then drain.
  logic [2:0] seen;
  always_ff @(posedge clk)
    if (reset) seen <= '0;
    else begin
      for (int f = 0; f < 3; f++)
      if (cpu_ooo.bf16_retirement.commit && cpu_ooo.bf16_retirement.c.valid &&
            cpu_ooo.bf16_retirement.c.word == form(
              2'(f)
          ))
        seen[f] <= 1'b1;
      c_forms_drained :
      cover (seen == '1 && cpu_ooo.gen_vector_unit.u_vec_unit.count_q == 0 &&
             !cpu_ooo.gen_vector_unit.u_vec_unit.push &&
             cpu_ooo.gen_vector_unit.u_vec_unit.vec_backend_idle);
    end
endmodule
