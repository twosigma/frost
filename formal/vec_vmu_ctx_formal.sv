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

// The memory unit's two instruction contexts against a ghost of three
// commands in program order, at VLEN 128. Each command is a load or store of
// 16 or 32 bytes (one or two registers from v8..v15) at one of eight page
// offsets, three of which cross into a second page, on one of two pages; it
// is a retired span or an element-run/partial command that must run alone.
// Every command's VMT segments cover exactly its sectors. The caller holds a
// command for an arbitrary time, as vec_unit does while older arithmetic
// owns its registers. The line client stalls requests arbitrarily and
// answers any outstanding identity at any time. Requests are attributed to
// commands by their order: every command's sectors, in ascending order,
// before the next command's.
//
// The control properties check identity conservation, request order and
// kind, completion of each command exactly once after its last response,
// the two-context limit, serial-only commands, idle and store-busy outputs,
// and the ordering contract: no request to a sector of an older live store,
// no store request to a sector of an older live load, no two live loads
// sharing a destination register, no gather of a register an older live
// load still writes, and no load write of a register an older live store has
// not finished reading. With VEC_VMU_ROUTE_PROOF, a watched byte of one load
// command must reach its register with the data its sector's response
// carried, under arbitrary response order across the contexts.
module vec_vmu_ctx_formal (
    input logic i_clk
);
  localparam int unsigned VLEN = 128;
  localparam int unsigned NCmd = 3;
  localparam int unsigned SegW = 1 + riscv_pkg::VmtPpnBits + 14;
  localparam int unsigned PaW  = riscv_pkg::PhysAddrBits;

  logic f_past_valid = 1'b0;
  logic i_rst;
  assign i_rst = !f_past_valid;

  (* anyseq *) logic f_present, f_req_ready, f_resp_valid, f_xr_grant;
  (* anyseq *) logic [2:0] f_resp_slot;
  (* anyseq *) logic [255:0] f_resp_data;
  (* anyseq *) logic [VLEN-1:0] f_xr_data;
  (* anyconst *) logic [NCmd-1:0] f_store, f_two, f_page, f_span;
  (* anyconst *)logic [NCmd-1:0][ 1:0] f_vd;
  (* anyconst *)logic [NCmd-1:0][ 2:0] f_off;

  // Per-command attributes
  logic [NCmd-1:0][11:0] c_off;
  logic [NCmd-1:0][19:0] c_ppn0, c_ppn1;
  logic [NCmd-1:0][ 4:0] c_vd;
  logic [NCmd-1:0][31:0] c_regs;
  logic [NCmd-1:0][8:0] c_first_sec, c_last_sec;
  logic [NCmd-1:0][SegW-1:0] c_seg0, c_seg1;
  always_comb begin
    for (int k = 0; k < NCmd; k++) begin
      logic [12:0] last_byte;
      unique case (f_off[k])
        3'd0: c_off[k] = 12'h000;
        3'd1: c_off[k] = 12'h008;
        3'd2: c_off[k] = 12'h010;
        3'd3: c_off[k] = 12'h020;
        3'd4: c_off[k] = 12'h0F8;
        3'd5: c_off[k] = 12'hFE8;
        3'd6: c_off[k] = 12'hFF0;
        default: c_off[k] = 12'hFF8;
      endcase
      c_ppn0[k] = 20'h80000 + 20'(f_page[k]);
      c_ppn1[k] = 20'h80004 + 20'(f_page[k]);
      c_vd[k] = 5'd8 + {2'b00, f_vd[k], 1'b0};
      c_regs[k] = (f_two[k] ? 32'd3 : 32'd1) << c_vd[k];
      last_byte = {1'b0, c_off[k]} + (f_two[k] ? 13'd31 : 13'd15);
      c_first_sec[k] = {2'b00, c_off[k][11:5]};
      c_last_sec[k] = last_byte[12:5];
      c_seg0[k] = {
        1'b1,
        riscv_pkg::VmtPpnBits'(c_ppn0[k]),
        c_off[k][11:5],
        last_byte[12] ? 7'd127 : last_byte[11:5]
      };
      c_seg1[k] = last_byte[12] ?
          {1'b1, riscv_pkg::VmtPpnBits'(c_ppn1[k]), 7'd0, last_byte[11:5]} : '0;
    end
  end

  // Ghost program state
  logic [1:0] f_acc_q;  // commands accepted so far
  logic [NCmd-1:0] f_live_q, f_done_q;
  logic [1:0] f_rq_k_q;  // command of the next expected request
  logic [8:0] f_rq_s_q;  // its next expected sector
  logic [5:0] f_out_q;  // outstanding identities
  logic [5:0][1:0] f_out_cmd_q;

  logic [1:0] f_next;
  logic f_cmd_present;
  assign f_next = f_acc_q;
  assign f_cmd_present = f_acc_q < 2'(NCmd);

  logic dut_ready, dut_idle, dut_idle_next, dut_done, dut_vmt_done_valid, dut_store_busy;
  logic [1:0] dut_vmt_done_idx;
  logic [31:0] dut_load_mask, dut_store_mask;
  logic dut_xr_req, dut_xr_en, dut_xw_en;
  logic [4:0] dut_xr_addr, dut_xw_addr;
  logic [  VLEN-1:0] dut_xw_data;
  logic [VLEN/8-1:0] dut_xw_be;
  logic lc_req_valid, lc_req_write, lc_resp_valid;
  logic [PaW-1:0] lc_req_addr;
  logic [255:0] lc_req_data;
  logic [31:0] lc_req_mask;
  logic [3:0] lc_req_id;
  logic cmd_valid;
  logic [1:0] k;
  assign k = f_cmd_present ? f_next : 2'd0;
  assign cmd_valid = f_cmd_present && f_present;
  assign lc_resp_valid = f_resp_valid && (f_resp_slot < 3'd6) && f_out_q[f_resp_slot];

  vec_vmu #(
      .VLEN(VLEN)
  ) dut (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_fatal_stop(1'b0),
      .i_cmd_valid(cmd_valid),
      .i_ppn0(riscv_pkg::VmtPpnBits'(c_ppn0[k])),
      .i_ppn1(riscv_pkg::VmtPpnBits'(c_ppn1[k])),
      .i_page_offset(c_off[k]),
      .i_first_elem(16'd0),
      .i_last_elem(f_two[k] ? 16'd31 : 16'd15),
      .i_eew_log2(2'd0),
      .i_row_stride(64'd0),
      .i_row_count(16'd1),
      .i_active_mask('1),
      .i_is_store(f_store[k]),
      .i_vd_vs3(c_vd[k]),
      .i_vmt_idx(k),
      .i_free_vmt_on_done(f_span[k]),
      .i_seg0(c_seg0[k]),
      .i_seg1(c_seg1[k]),
      .o_ready(dut_ready),
      .o_idle(dut_idle),
      .o_idle_next(dut_idle_next),
      .o_done(dut_done),
      .o_vmt_done_valid(dut_vmt_done_valid),
      .o_vmt_done_idx(dut_vmt_done_idx),
      .o_load_mask(dut_load_mask),
      .o_store_mask(dut_store_mask),
      .o_store_busy(dut_store_busy),
      .o_xr_req(dut_xr_req),
      .i_xr_grant(f_xr_grant),
      .o_xr_en(dut_xr_en),
      .o_xr_addr(dut_xr_addr),
      .i_xr_data(f_xr_data),
      .o_xw_en(dut_xw_en),
      .o_xw_addr(dut_xw_addr),
      .o_xw_data(dut_xw_data),
      .o_xw_be(dut_xw_be),
      .o_lc_req_valid(lc_req_valid),
      .i_lc_req_ready(f_req_ready),
      .o_lc_req_write(lc_req_write),
      .o_lc_req_addr(lc_req_addr),
      .o_lc_req_data(lc_req_data),
      .o_lc_req_mask(lc_req_mask),
      .o_lc_req_id(lc_req_id),
      .i_lc_resp_valid(lc_resp_valid),
      .i_lc_resp_id(4'd2 + {1'b0, f_resp_slot}),
      .i_lc_resp_data(f_resp_data),
      .i_lc_resp_error(1'b0),
      .o_fatal(),
      .o_fatal_addr()
  );

  logic accept, req_fire;
  logic [2:0] req_slot;
  logic [PaW-1:0] want_pa;
  logic [8:0] want_s;
  assign accept   = cmd_valid && dut_ready;
  assign req_fire = lc_req_valid && f_req_ready;
  assign req_slot = 3'(lc_req_id - 4'd2);
  assign want_s   = f_rq_s_q;
  assign want_pa  = {(want_s[7] ? c_ppn1[f_rq_k_q] : c_ppn0[f_rq_k_q]), want_s[6:0], 5'b00000};

  // A sector of command j's VMT segments
  function automatic logic in_segs(input logic [SegW-1:0] s0, input logic [SegW-1:0] s1,
                                   input logic [PaW-1:0] pa);
    logic [19:0] ppn;
    logic [ 6:0] sec;
    ppn = pa[31:12];
    sec = pa[11:5];
    in_segs = (s0[SegW-1] && (s0[SegW-2:14] == riscv_pkg::VmtPpnBits'(ppn)) &&
               (sec >= s0[13:7]) && (sec <= s0[6:0])) ||
              (s1[SegW-1] && (s1[SegW-2:14] == riscv_pkg::VmtPpnBits'(ppn)) &&
               (sec >= s1[13:7]) && (sec <= s1[6:0]));
  endfunction

  // The command whose request is next has issued all earlier requests.
  logic [NCmd-1:0] f_issued_all;
  always_comb begin
    for (int j = 0; j < NCmd; j++) f_issued_all[j] = (2'(j) < f_rq_k_q);
  end

  logic [1:0] f_live_count;
  always_comb begin
    f_live_count = '0;
    for (int j = 0; j < NCmd; j++) f_live_count = f_live_count + 2'(f_live_q[j]);
  end

  // Each rule over the commands, gathered into one violation flag.
  logic v_older_store, v_store_after_load, v_drained, v_loads_shared;
  logic v_gather_load, v_write_gather, v_store_busy, v_load_mask;
  always_comb begin
    v_older_store = 1'b0;
    v_store_after_load = 1'b0;
    v_drained = 1'b0;
    v_loads_shared = 1'b0;
    v_gather_load = 1'b0;
    v_write_gather = 1'b0;
    v_store_busy = 1'b0;
    v_load_mask = 1'b0;
    for (int j = 0; j < NCmd; j++) begin
      // A request to a sector of an older live command.
      if ((2'(j) < f_rq_k_q) && f_live_q[j] && in_segs(c_seg0[j], c_seg1[j], lc_req_addr)) begin
        if (f_store[j]) v_older_store = 1'b1;
        if (f_store[f_rq_k_q]) v_store_after_load = 1'b1;
      end
      // A gather of a register an older live load still writes.
      if ((2'(j) < 2'(f_acc_q - 2'd1)) && f_live_q[j] && !f_store[j] && c_regs[j][dut_xr_addr])
        v_gather_load = 1'b1;
      // A live command's outputs.
      if (f_live_q[j] && !(dut_done && dut_vmt_done_idx == 2'(j))) begin
        if (f_store[j] && !dut_store_busy) v_store_busy = 1'b1;
        if (!f_store[j] && ((dut_load_mask & c_regs[j]) != c_regs[j])) v_load_mask = 1'b1;
      end
      for (int i = 0; i < NCmd; i++) begin
        if (i < j) begin
          // Two live loads sharing a destination register.
          if (f_live_q[i] && f_live_q[j] && !f_store[i] && !f_store[j] &&
              ((c_regs[i] & c_regs[j]) != '0))
            v_loads_shared = 1'b1;
          // A load write of a register an older live store has not gathered.
          if (f_live_q[j] && !f_store[j] && c_regs[j][dut_xw_addr] && f_live_q[i] && f_store[i] &&
              c_regs[i][dut_xw_addr] && !f_issued_all[i])
            v_write_gather = 1'b1;
        end
      end
    end
    // Completion while an identity of the command is outstanding.
    for (int s = 0; s < 6; s++) begin
      if (f_out_q[s] && (f_out_cmd_q[s] == dut_vmt_done_idx)) v_drained = 1'b1;
    end
  end

`ifdef VEC_VMU_ROUTE_PROOF
  // A watched byte of a watched load command: its index in the command's
  // bytes, the sector that carries it, and the response data seen for it.
  (* anyconst *)logic [ 1:0] f_wk;
  (* anyconst *)logic [ 4:0] f_wb;
  logic [12:0] w_lin;
  logic [ 8:0] w_sec;
  logic [ 4:0] w_sec_byte;
  logic [ 4:0] w_reg;
  logic [ 3:0] w_reg_byte;
  logic f_w_slot_valid_q, f_w_data_valid_q, f_w_written_q;
  logic [2:0] f_w_slot_q;
  logic [7:0] f_w_data_q;
  assign w_lin = {1'b0, c_off[f_wk]} + {8'd0, f_wb};
  assign w_sec = w_lin[12:5];
  assign w_sec_byte = w_lin[4:0];
  assign w_reg = c_vd[f_wk] + 5'(f_wb[4]);
  assign w_reg_byte = f_wb[3:0];
`endif

  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (i_rst) begin
      f_acc_q  <= '0;
      f_live_q <= '0;
      f_done_q <= '0;
      f_rq_k_q <= '0;
      f_rq_s_q <= c_first_sec[0];
      f_out_q  <= '0;
`ifdef VEC_VMU_ROUTE_PROOF
      f_w_slot_valid_q <= 1'b0;
      f_w_data_valid_q <= 1'b0;
      f_w_written_q <= 1'b0;
`endif
    end else begin
      if (accept) begin
        f_acc_q <= f_acc_q + 2'd1;
        f_live_q[f_next] <= 1'b1;
      end
      if (lc_resp_valid) f_out_q[f_resp_slot] <= 1'b0;
      if (req_fire) begin
        f_out_q[req_slot] <= 1'b1;
        f_out_cmd_q[req_slot] <= f_rq_k_q;
        if (f_rq_s_q == c_last_sec[f_rq_k_q]) begin
          f_rq_k_q <= f_rq_k_q + 2'd1;
          if (f_rq_k_q < 2'(NCmd - 1)) f_rq_s_q <= c_first_sec[2'(f_rq_k_q+2'd1)];
        end else begin
          f_rq_s_q <= f_rq_s_q + 9'd1;
        end
      end
      if (dut_done) begin
        f_live_q[dut_vmt_done_idx] <= 1'b0;
        f_done_q[dut_vmt_done_idx] <= 1'b1;
      end

      // Requests: in command and sector order, of the command's kind, on a
      // free identity, after the command was accepted.
      if (req_fire) begin
        p_req_identity : assert ((lc_req_id >= 4'd2) && (lc_req_id < 4'd8) && !f_out_q[req_slot]);
        p_req_accepted : assert ((f_rq_k_q < 2'(NCmd)) && (f_rq_k_q < f_acc_q));
        p_req_order : assert (lc_req_addr == want_pa);
        p_req_kind : assert (lc_req_write == f_store[f_rq_k_q]);
        // Memory order against every older command still live.
        p_after_older_store : assert (!v_older_store);
        p_store_after_older_load : assert (!v_store_after_load);
      end
      // Completion: once per command, after its last request and response.
      if (dut_done) begin
        p_done_live : assert (dut_vmt_done_idx < f_acc_q && f_live_q[dut_vmt_done_idx]);
        p_done_issued : assert (f_issued_all[dut_vmt_done_idx]);
        p_done_drained : assert (!v_drained);
        p_done_vmt : assert (dut_vmt_done_valid == f_span[dut_vmt_done_idx]);
      end
      // Two contexts; a command that must run alone starts in an empty unit.
      p_two_contexts : assert (f_live_count <= 2'd2);
      if (accept && !f_span[f_next]) begin
        p_serial_alone : assert (f_live_q == '0);
      end
      // Register order between live commands.
      p_loads_disjoint : assert (!v_loads_shared);
      if (dut_xr_en) begin
        p_gather_current :
        assert ((f_acc_q != 0) && f_store[2'(f_acc_q-2'd1)] &&
                                   c_regs[2'(f_acc_q-2'd1)][dut_xr_addr]);
        p_gather_after_older_load : assert (!v_gather_load);
      end
      if (dut_xw_en) begin
        p_write_after_older_gather : assert (!v_write_gather);
      end
      // Outputs that the vector unit orders against.
      if (dut_idle) begin
        p_idle_empty : assert ((f_live_q == '0) && (f_out_q == '0));
      end
      p_store_busy : assert (!v_store_busy);
      p_load_mask : assert (!v_load_mask);
`ifdef VEC_VMU_ROUTE_PROOF
      if (req_fire && (f_rq_k_q == f_wk) && (f_rq_s_q == w_sec)) begin
        f_w_slot_valid_q <= 1'b1;
        f_w_slot_q <= req_slot;
      end
      if (lc_resp_valid && f_w_slot_valid_q && !f_w_data_valid_q &&
          (f_resp_slot == f_w_slot_q)) begin
        f_w_data_valid_q <= 1'b1;
        f_w_data_q <= f_resp_data[8*w_sec_byte+:8];
      end
      if (dut_xw_en && dut_xw_be[w_reg_byte] && (dut_xw_addr == w_reg) && f_live_q[f_wk] &&
          !f_store[f_wk]) begin
        p_route_after_response : assert (f_w_data_valid_q);
        p_route_data : assert (dut_xw_data[8*w_reg_byte+:8] == f_w_data_q);
        f_w_written_q <= 1'b1;
      end
      if (dut_done && (dut_vmt_done_idx == f_wk) && !f_store[f_wk]) begin
        p_route_written : assert (f_w_written_q);
      end
`endif
    end
  end

`ifdef VEC_VMU_ROUTE_PROOF
  always_comb assume ((f_wk < 2'(NCmd)) && (f_two[f_wk] || !f_wb[4]));
`endif

`ifdef VEC_VMU_CTX_COVER
  // Reachability of the overlaps the ordering contract allows. Commands are
  // presented as soon as they can be, the read port is always granted and
  // all data is zero, which keeps the search shallow; request stalls and
  // response order stay free.
  always_comb begin
    assume (f_present && f_xr_grant);
    assume ((f_resp_data == '0) && (f_xr_data == '0));
  end
  logic f_posted_q, f_both_loads_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_posted_q     <= 1'b0;
      f_both_loads_q <= 1'b0;
    end else begin
      for (int j = 0; j < NCmd; j++) begin
        if (req_fire && (2'(j) < f_rq_k_q) && f_live_q[j] && !f_store[j] && !f_store[f_rq_k_q])
          f_both_loads_q <= 1'b1;
        // A later command's request while an older store waits for its
        // acknowledgements: the store is posted.
        if (req_fire && (2'(j) < f_rq_k_q) && f_live_q[j] && f_store[j]) f_posted_q <= 1'b1;
      end
      c_two_live : cover (f_live_count == 2'd2);
      // The third command takes a context a completed command freed.
      c_context_reuse : cover (accept && (f_acc_q == 2'd2));
      c_loads_overlap : cover (f_both_loads_q);
      c_posted_store : cover (f_posted_q);
      c_four_identities :
      cover (f_out_q[0] + f_out_q[1] + f_out_q[2] + f_out_q[3] + f_out_q[4] + f_out_q[5] == 3'd4);
      c_reordered : cover (lc_resp_valid && (f_out_cmd_q[f_resp_slot] != 2'd0) && f_live_q[0]);
    end
  end
`endif
endmodule
