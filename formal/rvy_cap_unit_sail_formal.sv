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
 *    Copyright (c) 2026 John Goodacre.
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

// rvy_cap_unit against the SystemVerilog generated from the CHERI Alliance
// Sail model (sailref/rvy_entry.sail), one group of instructions per build:
//   RVY_SAIL_G1  YBASER, YTOPR, YLENR
//   RVY_SAIL_G3  YPERMR (the generator does not finish on YPERMC's clause)
//   RVY_SAIL_G4  YBNDSW (register and immediate), YBNDSRW, YAMASK
//   RVY_SAIL_G5  YSS, YBLD
// The environment issues any number of operations at any time, all of them
// the one arbitrary operation f_op on the one arbitrary pair of operands,
// with any flushes and any acceptance; operands carry consistent derived
// fields (the derived-field invariant is the guarantee of the unit's
// sources). Every completion the unit presents must then be the reference
// result. YBNDSWI's length is the immediate as decode expanded it.
module rvy_cap_unit_sail_formal (
    input logic i_clk,
    input logic i_rst_n,
    input riscv_pkg::rs_issue_t i_rs_issue,
    input logic i_issue_valid,
    input logic i_accepted,
    input logic i_flush,
    input logic i_flush_en,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_flush_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_rob_head_tag,
    // The arbitrary operation and operands; held constant by assumption.
    input logic [7:0] f_op,
    input logic [riscv_pkg::ValW-1:0] f_c1,
    input logic [riscv_pkg::ValW-1:0] f_c2,
    input logic f_use_imm,
    input logic [63:0] f_imm
);
  localparam int unsigned W  = riscv_pkg::ValW;
  localparam int unsigned KW = 8 + 2 * W + 1 + 64;
  logic [KW-1:0] f_const_q;
  always_ff @(posedge i_clk) f_const_q <= {f_op, f_c1, f_c2, f_use_imm, f_imm};

  riscv_pkg::fu_complete_t done;
  logic busy;
  rvy_cap_unit dut (
      .i_clk,
      .i_rst_n,
      .i_rs_issue,
      .i_issue_valid,
      .o_fu_complete(done),
      .i_accepted,
      .o_busy(busy),
      .i_flush,
      .i_flush_en,
      .i_flush_tag,
      .i_rob_head_tag
  );

  function automatic logic dti_ok(input logic [W-1:0] v);
    logic [riscv_pkg::YDrvW-1:0] want;
    want   = riscv_pkg::yderive(v[127:64]) ^ riscv_pkg::YDrvZero;
    dti_ok = (v[W-1:129] == want);
  endfunction

  logic t1, t2;
  logic [63:0] m1, a1, m2, a2;
  assign {t1, m1, a1} = f_c1[128:0];
  assign {t2, m2, a2} = f_c2[128:0];

  // Expected result: tag, metadata, address.
  logic e_tag;
  logic [63:0] e_meta, e_addr;
  logic op_ok;
`ifdef RVY_SAIL_G1
  t_RvyG1 r;
  sail_toplevel u_ref (
      .arg0(m1),
      .arg1(a1),
      .sail_return(r)
  );
  always_comb begin
    {e_tag, e_meta, e_addr} = '0;
    op_ok = 1'b1;
    unique case (f_op)
      8'(riscv_pkg::YBASER): e_addr = r.ybaser;
      8'(riscv_pkg::YTOPR): e_addr = r.ytopr;
      8'(riscv_pkg::YLENR): e_addr = r.ylenr;
      default: op_ok = 1'b0;
    endcase
  end
`elsif RVY_SAIL_G3
  logic [63:0] r;
  sail_toplevel u_ref (
      .arg0(t1),
      .arg1(m1),
      .arg2(a1),
      .sail_return(r)
  );
  always_comb begin
    {e_tag, e_meta, e_addr} = '0;
    op_ok = 1'b1;
    unique case (f_op)
      8'(riscv_pkg::YPERMR): e_addr = r;
      default: op_ok = 1'b0;
    endcase
  end
`elsif RVY_SAIL_G4
  `define RVY_SAIL_TAGGED
  t_RvyG4 r;
  logic [63:0] len;
  assign len = (f_op == 8'(riscv_pkg::YAMASK)) ? a1 : (f_use_imm ? f_imm : a2);
  sail_toplevel u_ref (
      .arg0(t1),
      .arg1(m1),
      .arg2(a1),
      .arg3(len),
      .sail_return(r)
  );
  always_comb begin
    {e_tag, e_meta, e_addr} = '0;
    op_ok = 1'b1;
    unique case (f_op)
      8'(riscv_pkg::YBNDSW): {e_tag, e_meta, e_addr} = {r.ybndsw.tag, r.ybndsw.meta, r.ybndsw.addr};
      8'(riscv_pkg::YBNDSRW):
      {e_tag, e_meta, e_addr} = {r.ybndsrw.tag, r.ybndsrw.meta, r.ybndsrw.addr};
      8'(riscv_pkg::YAMASK): e_addr = r.yamask;
      default: op_ok = 1'b0;
    endcase
  end
`elsif RVY_SAIL_G5
  `define RVY_SAIL_TAGGED
  t_RvyG5 r;
  sail_toplevel u_ref (
      .arg0(t1),
      .arg1(m1),
      .arg2(a1),
      .arg3(t2),
      .arg4(m2),
      .arg5(a2),
      .sail_return(r)
  );
  always_comb begin
    {e_tag, e_meta, e_addr} = '0;
    op_ok = 1'b1;
    unique case (f_op)
      8'(riscv_pkg::YSS): e_addr = 64'(r.yss);
      8'(riscv_pkg::YBLD): {e_tag, e_meta, e_addr} = {r.ybld.tag, r.ybld.meta, r.ybld.addr};
      default: op_ok = 1'b0;
    endcase
  end
`endif

  logic [W-1:0] e_value;
  assign e_value = W'({riscv_pkg::yderive(e_meta) ^ riscv_pkg::YDrvZero, e_tag, e_meta, e_addr});

  logic f_init = 1'b1;
  always_ff @(posedge i_clk) f_init <= 1'b0;
  always_comb begin
    if (f_init) assume (!i_rst_n);
    if (!f_init) assume ({f_op, f_c1, f_c2, f_use_imm, f_imm} == f_const_q);
    assume (op_ok);
    assume (dti_ok(f_c1) && dti_ok(f_c2));
    if (i_issue_valid) begin
      assume (!busy);
      assume (8'(i_rs_issue.op) == f_op);
      assume (i_rs_issue.src1_value == f_c1 && i_rs_issue.src2_value == f_c2);
      assume (i_rs_issue.use_imm == f_use_imm && i_rs_issue.imm == f_imm);
    end
  end
  always_comb begin
    if (!f_init && i_rst_n && done.valid) begin
      p_result : assert (done.value == e_value);
      p_no_exception : assert (!done.exception);
    end
    c_result : cover (!f_init && i_rst_n && done.valid);
`ifdef RVY_SAIL_TAGGED
    c_tagged : cover (!f_init && i_rst_n && done.valid && done.value[128]);
`endif
  end
endmodule
