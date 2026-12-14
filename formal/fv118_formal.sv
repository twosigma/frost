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

// Six serialized vector owners, one wrong-path tail and a younger scalar.
// The table receives completion only from the real head or VMU. Delay the
// rollback and line replies independently, including across generation wrap.
// Include the table with its four local assertions enabled.
`undef SYNTHESIS
`include "vec_vmt.sv"
module fv118_formal (
    input logic i_clk
);
  import riscv_pkg::*;
  localparam int TW = ReorderBufferTagWidth;
  localparam int PW = VmtPpnBits;
  localparam int PA = PhysAddrBits;
  typedef enum logic [3:0] {
    ISSUE,
    BR,
    WRONG,
    SCALAR,
    EXECUTE,
    WB,
    TRAP,
    CLEAN,
    DRAIN,
    WAIT_SCALAR,
    FINISH
  } phase_t;
  phase_t phase;
  logic   rst = 1;
  logic [2:0] n, wait_q;
  logic [TW-1:0] head, commit_tag_q, owner_tag;
  logic commit_q, vret_q, vret_qq, rolled, published;
`ifdef FV118_WITNESS
  // Take the misprediction on publication and stall each response once.
  // The paired BMC varies both choices independently on every cycle.
  logic resolve_branch, reply;
`else
  (* anyseq *) logic resolve_branch, reply;
`endif
  wire faulting = n == 0;
  wire strided = n == 2;
  wire span = !faulting && !strided;
  wire start = !rst && phase == ISSUE;
  wire va = start || phase == WRONG;
  wire dispatch = va || phase == BR || phase == SCALAR;
  wire [TW-1:0] tag_in = head + (start ? 0 : phase == WRONG ? 2 : 1);
  wire partial = phase == EXECUTE && faulting && !rolled && !published && resolve_branch;
  wire trap = phase == TRAP;
  wire vret = phase == WB && !faulting;
  wire sret = phase == WAIT_SCALAR && wait_q == 7;
  wire commit = vret || sret;
  wire empty = phase == ISSUE || phase == CLEAN || phase == FINISH;
  wire [31:0] insn = {strided ? 12'h0b4 : 12'h020, 5'd10 + 5'(n), 3'b110, 5'd8, 7'h07};
  wire [63:0] base = faulting ? 64'h400ff8 : 64'h402000 + (64'(n) << 5);
  wire [PA-1:0] line = faulting ? PA'(32'h83000fe0) : PA'(32'h83100000) + (PA'(n) << 5);
  wire [PW+14:0] expected = {1'b1, line[PA-1:12], line[11:5], line[11:5]};
  logic [4:0] ra;
  logic pub, full, quiet, walk, walk_q, req, wr, pending, answered;
  logic [Sv39VpnBits-1:0] vpn, vpn_q;
  ptw_resp_t leaf;
  fu_complete_t cdb;
  logic [3:0] done, rid, rid_q;
  logic [1:0] idx, pub_idx;
  logic [3:0][1:0] gen;
  logic [PA-1:0] addr;
  vmt_seg_t seg0, seg1;
  vmt_view_t view;
  vmt_entry_t e, y;
  assign e = view[0+:VmtEntryBits];
  assign y = view[VmtEntryBits+:VmtEntryBits];
`ifdef FV118_WITNESS
  assign resolve_branch = pub;
  always_ff @(posedge i_clk) reply <= pending;
`endif
  wire resp = pending && reply;
  always_comb begin
    leaf = '0;
    leaf.vpn = vpn_q;
    leaf.ppn = vpn_q == 'h400 ? 'h83000 : 'h83100;
    leaf.perm_r = 1;
    leaf.perm_w = 1;
    leaf.perm_d = 1;
    leaf.fault_kind = vpn_q == 'h401 ? DFAULT_PAGE : DFAULT_NONE;
  end
  vec_vmt tab (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_alloc_valid(va),
      .i_alloc_tag(tag_in),
      .o_full(full),
      .o_alloc_idx(idx),
      .i_commit_valid(commit),
      .i_commit_tag(head),
      .i_flush_all(trap),
      .i_flush_en(partial),
      .i_flush_tag(TW'(1)),
      .i_head_tag(head),
      .i_range_valid(pub),
      .i_range_idx(pub_idx),
      .i_range_seg0(seg0),
      .i_range_seg1(seg1),
      .i_done_mask(done),
      .o_view(view),
      .o_gen(gen),
      .o_quiet_q(quiet)
  );
  vec_unit #(
      .VLEN(128)
  ) u (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_fatal_stop(0),
      .i_alloc(dispatch),
      .i_alloc_tag(tag_in),
      .i_alloc_is_vmem(va),
      .i_alloc_is_vload(va),
      .i_alloc_is_varith(0),
      .i_alloc_fault(0),
      .i_alloc_is_vtox(0),
      .i_alloc_is_vcfg(0),
      .i_alloc_is_vfscalar(0),
      .i_alloc_vtype(9'h10),
      .i_alloc_vmt_idx(idx),
      .i_alloc_insn(va ? insn : 32'd0),
      .i_alloc_2(0),
      .i_alloc_tag_2('0),
      .i_commit_valid(commit_q),
      .i_commit_tag(commit_tag_q),
      .i_commit_exception(0),
      .i_commit_value('0),
      .i_vcfg_commit_valid(0),
      .i_vl(16'd4),
      .i_vtype(9'h10),
      .i_vstart(n == 1 ? 16'd2 : 16'd0),
      .i_vxrm('0),
      .i_frm('0),
      .i_fp_read_data('0),
      .i_head_tag(head),
      .i_rob_empty(empty),
      .i_head_safe(!trap),
      .i_flush_all(trap),
      .i_flush_spec(trap),
      .i_flush_en(partial),
      .i_flush_tag(TW'(1)),
      .i_csr_wb_pending(0),
      .i_sq_committed_empty(1),
      .i_int_take_armed(0),
      .o_rf_read_addr(ra),
      .i_rf_read_data(ra == 20 ? 64'd8 : base),
      .i_translate(1),
      .i_eff_priv_u(0),
      .i_sum(0),
      .i_mxr(0),
      .i_pm_mode(EnvcfgPmmOff),
      .i_tlb_invalidate(0),
      .o_walk_req_valid(walk),
      .o_walk_vpn(vpn),
      .i_walk_req_ready(1),
      .i_walk_resp_valid(walk_q),
      .i_walk_resp(leaf),
      .o_vmt_range_valid(pub),
      .o_vmt_range_idx(pub_idx),
      .o_vmt_range_seg0(seg0),
      .o_vmt_range_seg1(seg1),
      .o_vmt_done_mask(done),
      .o_lc_req_valid(req),
      .o_lc_req_id(rid),
      .o_lc_req_addr(addr),
      .o_lc_req_write(wr),
      .i_lc_req_ready(1),
      .i_lc_resp_valid(resp),
      .i_lc_resp_id(rid_q),
      .i_lc_resp_data('0),
      .i_lc_resp_error(0),
      .i_grant(1),
      .o_vtox_complete(cdb)
  );
  always_comb
    assume (u.eng_idle && u.eng_grp_ready && u.eng_fp_ready &&
                      u.eng_rd_mask == 0 && u.eng_wr_mask == 0);

  // Alternative scalar queue views of the same younger word access.
  wire sv = !faulting && (phase == EXECUTE || phase == WB ||
                         phase == DRAIN || phase == WAIT_SCALAR);
  wire [63:0] sa = n == 1 ? 64'h83000fe0 : 64'(line);
  logic [2:0] age;
  logic [1:0] holds[2];
  for (genvar k = 0; k < 2; k++) begin : gen_rows
    vec_hold_rows #(
        .DEPTH(2),
        .DIRECT_ADDR(k == 1),
        .CURSOR_ONLY(k == 1)
    ) r (
        .i_clk(i_clk),
        .i_rst(rst),
        .i_valid({1'b0, sv}),
        .i_tag_flat({TW'(0), TW'(owner_tag + 1)}),
        .i_head_tag(head),
        .i_atomic('0),
        .i_block_flat('0),
        .i_cursor_idx('0),
        .i_vmt(view),
        .i_upd_valid(k == 0 && sv && age == 2),
        .i_upd_idx('0),
        .i_upd_addr(sa),
        .i_upd_size(2'd2),
        .i_addr_flat({64'd0, sa}),
        .i_size_flat(4'b0010),
        .i_addr_valid({1'b0, sv && age >= 3}),
        .o_hold_d(holds[k])
    );
  end
  wire [1:0] blocked = {holds[1][0], holds[0][0]};
  logic [2:0] queued_n, accepted_n, request_n, response_n;
  logic [1:0] owned_gen;
  logic queued, active, ctx, returned, stalled, known_d;
  logic joined, partial_d, trap_d, trap_dd, released_d, changed, wrapped;
  wire head_due = strided && vret_qq;
  wire mem_due = span && u.vmu_done;
  always_ff @(posedge i_clk) begin
    rst <= 0;
    if (rst) begin
      phase <= ISSUE;
      head <= 0;
      n <= 0;
      wait_q <= 0;
      age <= 0;
      {commit_q, vret_q, vret_qq, rolled, published, walk_q, pending, answered} <= '0;
      {queued, active, returned, stalled, known_d, joined, partial_d, trap_d, trap_dd} <= '0;
      {released_d, changed, wrapped} <= '0;
    end else begin
      commit_q <= commit;
      commit_tag_q <= head;
      vret_q <= vret;
      vret_qq <= vret_q;
      if (commit) head <= head + 1'b1;
      if (!sv) age <= 0;
      else if (age < 5) age <= age + 1'b1;
      walk_q <= walk;
      if (walk) vpn_q <= vpn;
      partial_d <= partial;
      trap_d <= trap;
      trap_dd <= trap_d;
      released_d <= done[0];
      known_d <= e.live && e.range_known;
      if (partial) rolled <= 1;
      if (partial && pub && y.live && y.rob_tag == 2) joined <= 1;
      case (phase)
        ISSUE: begin
          owner_tag <= head;
          owned_gen <= gen[0] + 2'd1;
          {published, answered, returned, stalled} <= 0;
          phase <= faulting ? BR : SCALAR;
        end
        BR: phase <= WRONG;
        WRONG, SCALAR: phase <= EXECUTE;
        EXECUTE: if (cdb.valid) phase <= WB;
        WB: phase <= faulting ? TRAP : DRAIN;
        TRAP: phase <= CLEAN;
        CLEAN: begin
          n <= 1;
          phase <= ISSUE;
        end
        DRAIN:
        if (done[0]) begin
          wait_q <= 0;
          phase  <= WAIT_SCALAR;
        end
        WAIT_SCALAR:
        if (sret) begin
          if (n == 5) phase <= FINISH;
          else begin
            n <= n + 1'b1;
            phase <= ISSUE;
          end
        end else wait_q <= wait_q + 1'b1;
        FINISH: phase <= FINISH;
        default: assert (0);
      endcase

      p_order : assert (!(partial || trap) || !(dispatch || commit));
      p_alloc : assert (!va || (!full && idx == (start ? 0 : 1)));
      if (start) p_empty : assert (!e.live && !pending && !active && !queued);
      if (partial_d) p_delay_y : assert (y.live && !y.retired && !y.range_known);
      if (rolled && !partial_d) p_gone_y : assert (!y.live);
      if (trap_d) p_delay_0 : assert (e.live && !e.retired && e.range_known);
      if (trap_dd) p_reuse : assert (start && n == 1 && !e.live && idx == 0);
      if (phase != ISSUE && phase != FINISH && phase != WAIT_SCALAR) begin
        p_current :
        assert (e.live && e.rob_tag == owner_tag && gen[0] == owned_gen &&
                            gen[0] == 2'(n + 1) && e.retired == (phase == DRAIN));
        p_range :
        assert (e.range_known == published && (!published || (e.seg0 == expected && e.seg1 == 0)));
      end
      if (pub) begin
        p_publish :
        assert (phase == EXECUTE && !strided && !published &&
            !trap && !trap_d && pub_idx == 0 && seg0 == expected && seg1 == 0 &&
            !u.u_head_mmu.preparing_q && u.u_head_mmu.tag_q == owner_tag);
        published <= 1;
      end
      if (cdb.valid)
        p_cdb :
        assert (phase == EXECUTE && cdb.tag == owner_tag &&
          cdb.exception == faulting && published == !strided &&
          (!faulting || cdb.exc_cause == ExcLoadPageFault));
      if (sv && e.live) begin
        if (n != 1 || !e.range_known) p_wait : assert (&blocked);
        if (n == 1 && known_d && age == 5) p_miss : assert (blocked == 0);
      end
      if (released_d) p_release : assert (!e.live && quiet && blocked == 0);

      // One command per owner here. Give the real command its shadow
      // identity on launch, then carry it across acceptance and response.
      if (u.desc_launch_valid) begin
        p_launch :
        assert (!queued && !active && !pending && !answered &&
            u.desc_launch_vmt_idx == 0 && u.desc_launch_free_vmt == span &&
            (faulting ? pub : strided ? (phase == EXECUTE && u.desc_launch_run_sector)
                                      : (vret_q && commit_tag_q == owner_tag)));
        queued   <= 1;
        queued_n <= n;
      end
      if (u.vmu_accept) begin
        p_accept :
        assert (queued && queued_n == n && !active &&
            u.vmem_desc_vmt_idx_q == 0 && u.vmem_desc_free_vmt_q == span);
        queued <= 0;
        active <= 1;
        accepted_n <= queued_n;
        ctx <= u.u_vmu.alloc_ctx;
      end
      if (req) begin
        p_req :
        assert (active && !answered && !pending && accepted_n == n &&
                        !wr && addr == line && rid >= 2 && rid < 8);
        pending <= 1;
        rid_q <= rid;
        request_n <= accepted_n;
      end
      if (pending && !reply) stalled <= 1;
      if (resp) begin
        p_reply : assert (active && request_n == n && !answered);
        pending <= 0;
        answered <= 1;
        response_n <= request_n;
      end
      if (u.vmu_done) begin
        p_response_owner :
        assert (active && !returned && !pending && answered &&
            response_n == n && accepted_n == n && u.u_vmu.ctx_done_q[ctx] &&
            u.u_vmu.ctx_vmt_idx_q[ctx] == 0 && !u.u_vmu.rec_done_q);
        active   <= 0;
        returned <= 1;
      end
      p_head :
      assert (u.zero_vmt_done_valid == head_due &&
                       (!head_due || (returned && u.zero_vmt_done_idx == 0)));
      p_mem : assert (u.vmu_vmt_done_valid == mem_due && (!mem_due || u.vmu_vmt_done_idx == 0));
      p_mask : assert (done == {3'b0, head_due || mem_due});
      if (|done)
        p_owner :
        assert (phase == DRAIN && e.live && e.retired &&
          e.rob_tag == owner_tag && gen[0] == owned_gen && response_n == n);

      c_rollback :
      cover (joined && partial_d && y.live && e.live && e.range_known && e.seg0 == expected);
      if (joined && n == 1 && sv && age == 5 && e.live && e.range_known &&
          known_d && e.seg0 == expected && blocked == 0)
        changed <= 1;
      c_changed : cover (changed && n == 1 && mem_due && done[0]);
      if (changed && n == 3 && gen[0] == 0 && e.retired && stalled &&
          answered && response_n == n && (&blocked) && mem_due && done[0])
        wrapped <= 1;
      c_wrap : cover (wrapped && n == 3 && released_d && !e.live && blocked == 0);
      c_alias :
      cover (wrapped && phase == FINISH && gen[0] == 2 &&
                       returned && response_n == 5 && !e.live && quiet);
    end
  end
endmodule
