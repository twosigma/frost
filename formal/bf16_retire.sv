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

// Observe the integrated queue, tracker, trap and registered commit bus.
// Overwrite every ROB slot on either allocation. A squashed entry cannot
// reappear at the head until that slot has been allocated again.
bind cpu_ooo bf16_retire bf16_retirement (
    .clk(i_clk),
    .rst(rst_self)
);

module bf16_retire (
    input logic clk,
    rst
);
  import riscv_pkg::*;
  typedef struct packed {
    logic valid, vector_op, fault, fetch, page, high;
    logic [31:0] word;
    logic [63:0] pc;
    logic [15:0] start;
    logic [8:0] vt;
  } record_t;
  record_t slot[ReorderBufferDepth], h, c, new_entry;
  wire [31:0] x = cpu_ooo.rob_alloc_req.insn_bits;
  wire cvt = (x & 32'hfc0ff07f) == 32'h480e9057 || (x & 32'hfc0ff07f) == 32'h48069057;
  wire mac = (x & 32'hfc00707f) == 32'hec001057 || (x & 32'hfc00707f) == 32'hec005057;
  wire scalar = (x & 32'hfff0007f) == 32'h40600053 || (x & 32'hfff0007f) == 32'h44800053;
  wire alloc = cpu_ooo.gen_vector_unit.vec_alloc;
  wire alloc2 = cpu_ooo.rob_alloc_req_2.alloc_valid && cpu_ooo.rob_alloc_resp_2.alloc_ready;
  wire arith = cpu_ooo.gen_vector_unit.vec_alloc_is_varith;
  wire [15:0] first = cpu_ooo.gen_vector_unit.vec_start_spec;
  wire [8:0] vt = cpu_ooo.vec_vtype_spec;
  wire invalid_rm = (scalar && x[14:12] != 7 ? x[14:12] : cpu_ooo.frm_csr) > 4;
  wire invalid_vector = !vector_bf16(
      x
  ) || cpu_ooo.csr_mstatus_vs_off || vector_arith_illegal(
      vt, x, 256, 0, first
  );
  wire illegal = cpu_ooo.csr_mstatus_fs_off || invalid_rm || (scalar ? !Zfbfmin : invalid_vector);
  wire fetch = cpu_ooo.from_id_to_ex.is_fetch_fault;
  wire commit = cpu_ooo.rob_commit.valid && !cpu_ooo.rob_commit.exception;
  logic sampled;
  assign new_entry = {
    scalar || cvt || mac,
    cvt || mac,
    illegal || fetch,
    fetch,
    cpu_ooo.from_id_to_ex.is_fetch_fault_page,
    cpu_ooo.from_id_to_ex.pc_relative_precomputed != cpu_ooo.rob_alloc_req.pc,
    x,
    cpu_ooo.rob_alloc_req.pc,
    first,
    vt
  };
  assign h = slot[cpu_ooo.head_tag];
  assign c = slot[cpu_ooo.rob_commit.tag];
  always_ff @(posedge clk) begin
    sampled <= !rst;
    if (rst) begin
      for (int i = 0; i < ReorderBufferDepth; i++) slot[i] <= '0;
    end else begin
      if (alloc) slot[cpu_ooo.rob_alloc_resp.alloc_tag] <= new_entry;
      if (alloc2) slot[cpu_ooo.rob_alloc_resp_2.alloc_tag] <= '0;
      if (alloc && new_entry.valid) begin
        if (fetch || illegal) assert (!(arith && !cpu_ooo.gen_vector_unit.vec_alloc_fault));
        if (!fetch && !illegal) assert (!cpu_ooo.from_id_to_ex.is_illegal_instruction);
        if (arith) begin
          p_bf_alloc_ready : assert (cpu_ooo.gen_vector_unit.vec_arith_ready);
          p_bf_alloc_tracked : assert (cpu_ooo.gen_vector_unit.vec_tracker_valid);
          assert (cpu_ooo.rob_alloc_req.fp_dyn_rm);
          assert (cpu_ooo.vec_arith_illegal == vector_arith_illegal(vt, x, 256, 0, first));
        end
        if (!fetch && !scalar && !illegal)
          assert (arith && !cpu_ooo.gen_vector_unit.vec_alloc_fault);
        if (fetch || (!scalar && !vector_bf16(x))) p_bf_alloc_fetch : assert (!arith);
      end
      if (h.valid && cpu_ooo.head_valid && h.fault)
        assert (!cpu_ooo.gen_vector_unit.u_vec_unit.head_uses_viq_q[cpu_ooo.head_tag]);
      if (cpu_ooo.trap_pending && h.valid) begin
        assert (h.fault && cpu_ooo.rob_trap_pc == h.pc);
        assert (cpu_ooo.rob_trap_cause_remapped == (h.fetch ? (h.page ? 12 : 1) : 2));
        if (h.fetch) begin
          assert (cpu_ooo.csr_trap_value == h.pc + (h.high ? 2 : 0));
        end else begin
          assert (cpu_ooo.csr_trap_value == {32'b0, h.word});
        end
        cover (!h.fetch && h.word == 32'h4a2e90d7);
        cover (!h.fetch && h.word == 32'hee621457);
      end
      if (commit && c.valid) begin
        assert (!c.fault);
        if (c.vector_op) begin
          assert (cpu_ooo.gen_vector_unit.u_vec_unit.varith_commit_only);
          assert (c.start == cpu_ooo.csr_vec_vstart && c.vt == cpu_ooo.csr_vec_vtype);
          assert (!vector_arith_illegal(c.vt, c.word, 256, cpu_ooo.csr_vec_vl, c.start));
          assert (cpu_ooo.frm_csr <= 4);
        end
      end
      if (sampled && $past(commit && c.valid && c.vector_op)) begin
        assert (cpu_ooo.gen_vector_unit.u_vec_unit.push);
        assert (cpu_ooo.gen_vector_unit.u_vec_unit.cpush_entry_q == $past(
            {c.word, cpu_ooo.rob_commit.value[63:0], cpu_ooo.csr_vec_vl,
                  c.vt, c.start, cpu_ooo.csr_vec_vxrm, cpu_ooo.frm_csr}
        ));
        assert (cpu_ooo.csr_vec_vstart == 0);
      end
      if (sampled)
        p_port_push :
        assert (cpu_ooo.gen_vector_unit.u_vec_unit.push == $past(
            cpu_ooo.gen_vector_unit.u_vec_unit.varith_commit_only
        ));
      if (VectorZvfbfmin) begin
        cover (commit && c.valid && c.vector_op && c.start != 0);
        cover (cpu_ooo.checkpoint_restore && cpu_ooo.gen_vector_unit.u_vec_unit.push);
      end
    end
  end
endmodule

bind vec_unit bf16_ports bf16_reservations (
    .clk(i_clk),
    .rst(i_rst)
);
module bf16_ports (
    input logic clk,
    rst
);
  logic [31:0] writing_load_mask;
  always_comb begin
`ifdef BF16_RETIRE_IDLE_VMU
    // The program covers replace the memory unit with an idle interface.
    // Its load mask is zero and there are no internal contexts to inspect.
    writing_load_mask = vec_unit.vmu_load_mask;
`else
    writing_load_mask = 32'd0;
    for (int c = 0; c < 2; c++) begin
      if (vec_unit.u_vmu.ctx_load_report_q[c] && !vec_unit.vmu_wb_hold[c])
        writing_load_mask = writing_load_mask | vec_unit.vmu_ctx_mask[32*c+:32];
    end
`endif
  end
  always_ff @(posedge clk)
    if (!rst) begin
      p_port_onehot :
      assert ($onehot0({vec_unit.ov_xr_en, vec_unit.vhead_vrf_read_en, vec_unit.vmu_xr_en}));
      p_port_grant :
      assert (({vec_unit.vmu_xr_en, vec_unit.vhead_vrf_read_en, vec_unit.ov_xr_en} &
             ~vec_unit.port4_grant) == 0);
      assert (!(vec_unit.vmu_xw_en && vec_unit.vhead_vrf_write_en));
      assert (((vec_unit.arith_res_rd | vec_unit.arith_res_wr) & writing_load_mask) == 0);
      assert ((vec_unit.arith_res_wr & vec_unit.vmu_store_mask) == 0);
      if (vec_unit.xw_en) begin
        assert (!vec_unit.arith_res_rd[vec_unit.xw_addr]);
        assert (!vec_unit.arith_res_wr[vec_unit.xw_addr]);
      end
      if (vec_unit.vmu_xr_en) assert (!vec_unit.arith_res_wr[vec_unit.vmu_xr_addr]);
    end
endmodule
