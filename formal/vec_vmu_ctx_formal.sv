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

// The memory unit's two instruction contexts and its posted-store record
// against a ghost of commands in program order (three, or two with NCMD = 2),
// at VLEN 128, 256 or 512. Each command is a byte-element load or store of a
// group of one or two registers from v8..v15: a whole register, two
// registers, a span with a nonzero first element, or one that starts in the
// group's second register, under an arbitrary active mask, so sectors may be
// partly or wholly inactive. It sits at one of eight page offsets, three of
// which cross into a second page, on one of two pages, and is either a
// retired span or a command that must run alone. At VLEN 512 one register
// spans two or three sectors. Every command's VMT segments cover exactly its
// sectors. The caller holds a command for an arbitrary time. The line client
// stalls requests arbitrarily and answers any outstanding identity at any
// time; no fairness is assumed. The production port-4 arbiter grants the VRF
// read port, with free requests and reads from its other two owners, or,
// with VEC_VMU_CTX_FREE_GRANT, the grant is free on every cycle. Requests are
// attributed to commands by their order: every command's active sectors, in
// ascending order, before the next command's.
//
// The control properties check identity conservation, request order and
// kind, completion of each command exactly once after its last response,
// the owners of identities and queued requests, the two contexts plus the
// record, serial-only commands, idle and store-busy outputs, and the ordering
// contract: no request to a sector of an older live store or of the record,
// no store request to a sector of an older live load, no two live loads
// sharing a destination register, no store request carrying a register an
// older load sector has not answered, and no load write of a register an
// older live store has not finished reading. Load-to-store forwarding is
// checked from the interface, byte by byte: a store sector reads a register
// only after every older load sector with a byte of it in the sector's VRF
// window has answered and every older load write of those bytes has landed
// (the VRF read returns the value before a write on the same edge), never
// beside a live serial load, and, when no other owner keeps the read port, on
// the cycle after the last write still to come from an older load identity
// whose registers include the one read and whose 32-byte window meets the
// sector's (the unit's wait rule, which ignores where the windows are cut
// to the commands' bytes). With
// VEC_VMU_ROUTE_PROOF, a watched byte of one load command must reach its
// register with the data its sector's response carried, and a watched byte
// of a later store that reads that register through a one-byte VRF model
// (read-first on a write's edge) must reach the store's request with the
// same data. With VEC_VMU_CTX_ERROR, responses may carry an error: the
// ordinary rules hold until it, and from its edge no request, VRF access,
// completion or VMT release follows and the fatal address names the failing
// sector.
//
// An instruction may read a load's registers from the cycle after the load's
// release flag, o_ctx_load_kept, drops. The harness remembers the first drop:
// no register write of the load may follow it, even if the flag rises again.
// With FAST_TURN the flag drops with the load's last register write, and a
// context takes its next command in its done cycle. A load then owns its
// registers only until the drop, so a live load that has written everything
// may share registers with a younger one.
//
// With EARLY_LOAD, two live loads may share destination registers, and the
// caller may hold back a retired load's register writes from its acceptance
// to an arbitrary later time. No load then writes a register that an older
// live load still owns, and a held load writes nothing.
module vec_vmu_ctx_formal #(
    parameter int unsigned VLEN = 128,
    parameter int unsigned NCMD = 3,
    parameter bit EARLY_LOAD = 1'b1,
    parameter bit FAST_TURN = 1'b1,
    parameter bit STRIDE_SPAN = 1'b1
) (
    input logic i_clk
);
  localparam int unsigned NCmd = NCMD;
  localparam int unsigned VlenB = VLEN / 8;
  localparam int unsigned LogB = $clog2(VlenB);
  localparam int unsigned GrpB = 2 * VlenB;
  localparam int unsigned GrpW = $clog2(GrpB);
  // Sectors one command can span: 32 bytes at VLEN 128, up to 64 at 256 and 512.
  localparam int unsigned NSec = (VLEN > 128) ? 3 : 2;
  localparam int unsigned SegW = 1 + riscv_pkg::VmtPpnBits + 14;
  localparam int unsigned PaW = riscv_pkg::PhysAddrBits;
  // vec_vmu issue states
  localparam logic [1:0] StIdle = 2'd0;
  localparam logic [1:0] StFatal = 2'd2;
  // vec_vmu writeback state
  localparam logic StWbBeat = 1'b1;

  initial begin
    if (VLEN != 128 && VLEN != 256 && VLEN != 512)
      $fatal(1, "vec_vmu_ctx_formal: VLEN must be 128, 256 or 512");
    if (NCMD != 2 && NCMD != 3) $fatal(1, "vec_vmu_ctx_formal: NCMD must be 2 or 3");
  end

  logic f_past_valid = 1'b0;
  logic i_rst;
  assign i_rst = !f_past_valid;

  (* anyseq *) logic f_present, f_req_ready, f_resp_valid, f_resp_error, f_xr_grant;
  (* anyseq *) logic [2:0] f_resp_slot;
  (* anyseq *) logic [255:0] f_resp_data;
  (* anyseq *) logic [VLEN-1:0] f_xr_data;
  (* anyseq *) logic [1:0] f_port_req, f_port_read;
  // The commands are chosen in the reset cycle and then held: the slang
  // frontend leaves an anyconst attribute on an undriven wire, which the
  // script's setundef turns into a free value on every cycle.
  (* anyseq *) logic [NCmd-1:0] f_store_in, f_span_in, f_page_in;
  (* anyseq *) logic [NCmd-1:0][1:0] f_vd_in, f_shape_in;
  (* anyseq *) logic [NCmd-1:0][2:0] f_off_in;
  (* anyseq *) logic [NCmd-1:0][GrpB-1:0] f_mask_in;
  logic [NCmd-1:0] f_store, f_span, f_page;
  logic [NCmd-1:0][1:0] f_vd, f_shape;
  logic [NCmd-1:0][2:0] f_off;
  logic [NCmd-1:0][GrpB-1:0] f_mask;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_store <= f_store_in;
      f_span <= f_span_in;
      f_page <= f_page_in;
      f_vd <= f_vd_in;
      f_shape <= f_shape_in;
      f_off <= f_off_in;
      f_mask <= f_mask_in;
    end
  end

  // The bit of register r among v8..v15
  function automatic logic [7:0] reg_bit(input logic [4:0] r);
    reg_bit = (r[4:3] == 2'b01) ? (8'd1 << r[2:0]) : 8'd0;
  endfunction

  // Registers vd+a..vd+b among v8..v15 (b - a is 0 or 1)
  function automatic logic [7:0] reg_span(input logic [4:0] vd, input logic [1:0] a,
                                          input logic [1:0] b);
    reg_span = ((b != a) ? 8'd3 : 8'd1) << (3'(vd) + 3'(a));
  endfunction

  // Per-command attributes. Elements are bytes, so element e is VRF byte e
  // of the group and lies at page-0 offset c_off + e - c_fb.
  logic [NCmd-1:0][11:0] c_off;
  logic [NCmd-1:0][19:0] c_ppn0, c_ppn1;
  logic [NCmd-1:0][4:0] c_vd;
  logic [NCmd-1:0][15:0] c_fb, c_lb;
  logic [NCmd-1:0][7:0] c_regs;
  logic [NCmd-1:0][8:0] c_first_sec, c_last_sec;
  logic [NCmd-1:0][SegW-1:0] c_seg0, c_seg1;
  // Each sector, relative to the first: whether it has an active byte (and
  // so a request) and the registers its VRF byte range covers.
  logic [NCmd-1:0][NSec-1:0] c_act;
  logic [NCmd-1:0][NSec-1:0][7:0] c_sec_regs;
  // Each sector's 32-byte window and the part of it inside the command's
  // bytes, as bytes of the whole register file (all positive here).
  logic [NCmd-1:0][NSec-1:0][17:0] c_win, c_win_lo, c_win_hi;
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
      if (VLEN == 128) begin
        unique case (f_shape[k])
          2'd0: begin
            c_fb[k] = 16'd0;
            c_lb[k] = 16'd15;
          end
          2'd1: begin
            c_fb[k] = 16'd0;
            c_lb[k] = 16'd31;
          end
          2'd2: begin
            c_fb[k] = 16'd5;
            c_lb[k] = 16'd15;
          end
          default: begin
            c_fb[k] = 16'd11;
            c_lb[k] = 16'd27;
          end
        endcase
      end else if (VLEN == 256) begin
        // One aligned register has exactly one sector. Include the full
        // two-register span, a split across registers, and a restart in
        // the second register.
        unique case (f_shape[k])
          2'd0: begin
            c_fb[k] = 16'd0;
            c_lb[k] = 16'd31;
          end
          2'd1: begin
            c_fb[k] = 16'd0;
            c_lb[k] = 16'd63;
          end
          2'd2: begin
            c_fb[k] = 16'd5;
            c_lb[k] = 16'd46;
          end
          default: begin
            c_fb[k] = 16'd35;
            c_lb[k] = 16'd62;
          end
        endcase
      end else begin
        unique case (f_shape[k])
          2'd0: begin
            c_fb[k] = 16'd0;
            c_lb[k] = 16'd63;
          end
          2'd1: begin
            c_fb[k] = 16'd40;
            c_lb[k] = 16'd87;
          end
          2'd2: begin
            c_fb[k] = 16'd5;
            c_lb[k] = 16'd50;
          end
          default: begin
            c_fb[k] = 16'd70;
            c_lb[k] = 16'd101;
          end
        endcase
      end
      c_ppn0[k] = 20'h80000 + 20'(f_page[k]);
      c_ppn1[k] = 20'h80004 + 20'(f_page[k]);
      c_vd[k] = 5'd8 + {2'b00, f_vd[k], 1'b0};
      c_regs[k] = reg_span(c_vd[k], 2'(c_fb[k] >> LogB), 2'(c_lb[k] >> LogB));
      last_byte = {1'b0, c_off[k]} + 13'(c_lb[k] - c_fb[k]);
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
      for (int j = 0; j < NSec; j++) begin
        logic [8:0] sec;
        logic signed [17:0] base, lo, hi;
        logic [GrpB-1:0] range;
        sec = c_first_sec[k] + 9'(j);
        base = $signed({4'd0, sec, 5'd0}) - $signed({6'd0, c_off[k]}) + $signed({2'd0, c_fb[k]});
        lo = (base < $signed({2'd0, c_fb[k]})) ? $signed({2'd0, c_fb[k]}) : base;
        hi = ((base + 18'sd31) > $signed({2'd0, c_lb[k]})) ?
            $signed({2'd0, c_lb[k]}) : (base + 18'sd31);
        for (int e = 0; e < GrpB; e++) begin
          range[e] = ($signed(18'(e)) >= lo) && ($signed(18'(e)) <= hi);
        end
        c_win[k][j] = 18'(base) + (18'(c_vd[k]) << LogB);
        c_win_lo[k][j] = 18'(lo) + (18'(c_vd[k]) << LogB);
        c_win_hi[k][j] = 18'(hi) + (18'(c_vd[k]) << LogB);
        if (sec <= c_last_sec[k]) begin
          c_sec_regs[k][j] = reg_span(c_vd[k], 2'(lo >>> LogB), 2'(hi >>> LogB));
          c_act[k][j] = |(f_mask[k] & range);
        end else begin
          c_sec_regs[k][j] = '0;
          c_act[k][j] = 1'b0;
        end
      end
    end
  end

  // Reads each store makes of each register: one per active sector whose
  // VRF range covers it.
  logic [NCmd-1:0][7:0][1:0] c_nreads;
  always_comb begin
    for (int c = 0; c < NCmd; c++) begin
      for (int r = 0; r < 8; r++) begin
        c_nreads[c][r] = '0;
        for (int j = 0; j < NSec; j++) begin
          if (c_act[c][j] && c_sec_regs[c][j][r]) c_nreads[c][r] = c_nreads[c][r] + 2'd1;
        end
      end
    end
  end

  // Ghost program state
  logic [1:0] f_acc_q;  // commands accepted so far
  logic [NCmd-1:0] f_live_q, f_done_q;
  logic [1:0] f_cur_k_q, f_cur_j_q;  // request cursor: no earlier active sector waits
  logic [5:0] f_out_q;  // outstanding identities
  logic [5:0][1:0] f_out_cmd_q, f_out_sec_q;
  logic [NCmd-1:0][NSec-1:0] f_resp_q;  // answered sectors
  // Identities attributed to a load sector from its request until the unit
  // frees them.
  logic [5:0] f_attr_q;
  logic [5:0][1:0] f_attr_cmd_q, f_attr_sec_q;
  // A store accepted beside a live load that writes its registers.
  logic [NCmd-1:0] f_fwd_q;
  // The reads each store has made of each register.
  logic [NCmd-1:0][7:0][1:0] f_nread_q;
  // An acknowledgement of each command in the previous cycle.
  logic [NCmd-1:0] f_ack_d1_q;
  logic f_waited_q, f_other_retained_q;
  logic [1:0] f_waited_addr_q;
  logic [4:0] f_wait_reg_q;
  logic f_err_q;
  logic [PaW-1:0] f_err_addr_q;
  // Formal-only sector indices tracking the pipelined stages A, M, L, G.
  logic [8:0] f_m_sec_q, f_l_sec_q, f_g_sec_q;

  logic f_cmd_present;
  logic [1:0] k, iss_k;
  assign f_cmd_present = f_acc_q < 2'(NCmd);
  assign k = f_cmd_present ? f_acc_q : 2'd0;
  // The command the issue datapath runs: the latest accepted.
  assign iss_k = f_acc_q - 2'd1;

  logic dut_ready, dut_idle, dut_idle_next, dut_done, dut_vmt_done_valid, dut_store_busy;
  logic [1:0] dut_vmt_done_idx;
  logic [31:0] dut_load_mask, dut_store_mask;
  logic [1:0] dut_ctx_load_kept;
  logic dut_xr_req, dut_xr_en, dut_xw_en, xr_grant;
  logic [4:0] dut_xr_addr, dut_xw_addr;
  logic [VLEN-1:0] dut_xw_data, xr_data;
  logic [VlenB-1:0] dut_xw_be;
  logic dut_accept_ctx;
  logic [1:0] f_hold_q;  // contexts whose register writes the caller holds
  logic lc_req_valid, lc_req_write, lc_resp_valid, lc_resp_error, dut_fatal;
  logic [PaW-1:0] lc_req_addr, dut_fatal_addr;
  logic [255:0] lc_req_data, lc_resp_data;
  logic [31:0] lc_req_mask;
  logic [3:0] lc_req_id;
  logic cmd_valid;
  assign cmd_valid = f_cmd_present && f_present;
  assign lc_resp_valid = f_resp_valid && (f_resp_slot < 3'd6) && f_out_q[f_resp_slot];
`ifdef VEC_VMU_CTX_ERROR
  assign lc_resp_error = f_resp_error;
`else
  assign lc_resp_error = 1'b0;
`endif

  vec_vmu #(
      .VLEN(VLEN),
      .EARLY_LOAD(EARLY_LOAD),
      .FAST_TURN(FAST_TURN),
      .STRIDE_SPAN(STRIDE_SPAN)
  ) dut (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_fatal_stop(1'b0),
      .i_cmd_valid(cmd_valid),
      .i_ppn0(riscv_pkg::VmtPpnBits'(c_ppn0[k])),
      .i_ppn1(riscv_pkg::VmtPpnBits'(c_ppn1[k])),
      .i_page_offset(c_off[k]),
      .i_first_elem(c_fb[k]),
      .i_last_elem(c_lb[k]),
      .i_eew_log2(2'd0),
      .i_row_stride(64'd0),
      .i_row_count(16'd1),
      .i_active_mask(VLEN'(f_mask[k])),
      .i_is_store(f_store[k]),
      .i_vd_vs3(c_vd[k]),
      .i_reg_mask(32'd0),
      .i_vmt_idx(k),
      .i_free_vmt_on_done(f_span[k]),
      .i_wb_hold(f_hold_q),
      .o_accept_ctx(dut_accept_ctx),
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
      .o_load_mask_kept(),
      .o_store_mask_kept(),
      .o_ctx_mask(),
      .o_ctx_load_kept(dut_ctx_load_kept),
      .o_ctx_store_kept(),
      .o_xr_req(dut_xr_req),
      .i_xr_grant(xr_grant),
      .o_xr_en(dut_xr_en),
      .o_xr_addr(dut_xr_addr),
      .i_xr_data(xr_data),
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
      .i_lc_resp_data(lc_resp_data),
      .i_lc_resp_error(lc_resp_error),
      .o_fatal(dut_fatal),
      .o_fatal_addr(dut_fatal_addr)
  );

  // The VRF read port: the production arbiter, or a free grant. A cycle is
  // fair to the unit when no other owner kept the port with a read.
  logic f_fair;
`ifdef VEC_VMU_CTX_FREE_GRANT
  assign xr_grant = f_xr_grant;
  assign f_fair   = f_xr_grant;
`else
  logic [2:0] port_grant;
  vec_vrf_read_arbiter u_port4 (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_request({dut_xr_req, f_port_req}),
      .i_read({dut_xr_en, f_port_read}),
      .o_grant(port_grant)
  );
  assign xr_grant = port_grant[2];
  assign f_fair   = !f_other_retained_q;
`endif

  logic accept, req_fire, err_now;
  logic [2:0] req_slot;
  // The unit enters its fatal state on the edge of a response error and
  // drops a command presented then, though o_ready may be set; the hart
  // stops on the sticky error.
  assign err_now  = lc_resp_valid && lc_resp_error;
  assign accept   = cmd_valid && dut_ready && !err_now;
  assign req_fire = lc_req_valid && f_req_ready;
  assign req_slot = 3'(lc_req_id - 4'd2);

  // A hold starts as its context takes a retired load and ends once.
  if (EARLY_LOAD) begin : gen_hold
    (* anyseq *) logic [1:0] f_release;
    always_ff @(posedge i_clk) begin
      for (int c = 0; c < 2; c++) begin
        if (i_rst) f_hold_q[c] <= 1'b0;
        else if (accept && (dut_accept_ctx == 1'(c))) f_hold_q[c] <= f_span[k] && !f_store[k];
        else if (f_release[c]) f_hold_q[c] <= 1'b0;
      end
    end
  end else begin : gen_no_hold
    assign f_hold_q = '0;
  end

  // The next expected request: the first active sector at or after the
  // cursor, in command order.
  logic want_valid;
  logic [1:0] want_k, want_j;
  logic [8:0] want_s;
  logic [PaW-1:0] want_pa;
  logic [NCmd-1:0][NSec-1:0] f_unreq;
  logic [NCmd-1:0] f_issued_all;
  always_comb begin
    want_valid = 1'b0;
    want_k = '0;
    want_j = '0;
    for (int c = 0; c < NCmd; c++) begin
      for (int j = 0; j < NSec; j++) begin
        f_unreq[c][j] = c_act[c][j] &&
            ((2'(c) > f_cur_k_q) || ((2'(c) == f_cur_k_q) && (2'(j) >= f_cur_j_q)));
        if (!want_valid && f_unreq[c][j]) begin
          want_valid = 1'b1;
          want_k = 2'(c);
          want_j = 2'(j);
        end
      end
      f_issued_all[c] = !(|f_unreq[c]);
    end
  end
  assign want_s  = c_first_sec[want_k] + 9'(want_j);
  assign want_pa = {(want_s[7] ? c_ppn1[want_k] : c_ppn0[want_k]), want_s[6:0], 5'b00000};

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

  function automatic logic seg_meet(input logic [SegW-1:0] a, input logic [SegW-1:0] b);
    seg_meet = a[SegW-1] && b[SegW-1] && (a[SegW-2:14] == b[SegW-2:14]) &&
               (a[13:7] <= b[6:0]) && (b[13:7] <= a[6:0]);
  endfunction

  logic [1:0] f_live_count;
  always_comb begin
    f_live_count = '0;
    for (int j = 0; j < NCmd; j++) f_live_count = f_live_count + 2'(f_live_q[j]);
  end

  // Registers of older live loads and of live serial loads
  logic [NCmd-1:0][7:0] f_older_load_regs;
  logic [7:0] f_serial_load_regs, f_live_load_regs;
  always_comb begin
    f_serial_load_regs = '0;
    f_live_load_regs   = '0;
    for (int l = 0; l < NCmd; l++) begin
      if (f_live_q[l] && !f_store[l]) begin
        f_live_load_regs = f_live_load_regs | c_regs[l];
        if (!f_span[l]) f_serial_load_regs = f_serial_load_regs | c_regs[l];
      end
    end
    for (int s = 0; s < NCmd; s++) begin
      f_older_load_regs[s] = '0;
      for (int l = 0; l < NCmd; l++) begin
        if ((l < s) && !f_store[l] && f_live_q[l])
          f_older_load_regs[s] = f_older_load_regs[s] | c_regs[l];
      end
    end
  end

  // The store sector a read of register dut_xr_addr belongs to: the store's
  // active sectors whose bytes include that register read it in turn, so it
  // is the one after as many as have read it already. The part of its window
  // in the register, as whole-register-file bytes.
  logic [2:0] rd_r;
  logic [1:0] rd_j;
  logic [17:0] rd_reg_lo, rd_lo, rd_hi;
  always_comb begin
    logic [1:0] seen;
    rd_r = dut_xr_addr[2:0];
    rd_j = '0;
    seen = '0;
    for (int j = 0; j < NSec; j++) begin
      if (c_act[iss_k][j] && (|(c_sec_regs[iss_k][j] & reg_bit(dut_xr_addr)))) begin
        if (seen == f_nread_q[iss_k][rd_r]) rd_j = 2'(j);
        seen = seen + 2'd1;
      end
    end
    rd_reg_lo = 18'(dut_xr_addr) << LogB;
    rd_lo = (c_win_lo[iss_k][rd_j] > rd_reg_lo) ? c_win_lo[iss_k][rd_j] : rd_reg_lo;
    rd_hi = (c_win_hi[iss_k][rd_j] < (rd_reg_lo + 18'(VlenB - 1))) ? c_win_hi[iss_k][rd_j] :
        (rd_reg_lo + 18'(VlenB - 1));
  end

  // Loads whose release flag has dropped, and the live loads that own their
  // registers: until they complete, or with FAST_TURN until that drop.
  logic [NCmd-1:0] f_freed_q, f_owns;
  assign f_owns = f_live_q & ~f_store & ~(FAST_TURN ? f_freed_q : '0);

  // The load sector a write of register dut_xw_addr comes from: the load that
  // owns the register (no two do, but with EARLY_LOAD the oldest owner writes
  // first) and its sector whose window holds the lowest byte written. A
  // writeback beat writes one sector's bytes.
  logic [1:0] wr_l, wr_j;
  logic wr_found;
  logic [NCmd-1:0] xw_owner;  // the live loads that write the register
  always_comb begin
    logic [LogB-1:0] low;
    logic [17:0] byte_at;
    low = '0;
    for (int b = VlenB - 1; b >= 0; b--) begin
      if (dut_xw_be[b]) low = LogB'(b);
    end
    byte_at = (18'(dut_xw_addr) << LogB) + 18'(low);
    wr_l = '0;
    wr_j = '0;
    wr_found = 1'b0;
    for (int l = 0; l < NCmd; l++) begin
      xw_owner[l] = f_owns[l] && (|(c_regs[l] & reg_bit(dut_xw_addr)));
      if (xw_owner[l] && !(EARLY_LOAD && wr_found)) begin
        for (int j = 0; j < NSec; j++) begin
          if (c_act[l][j] && (c_win_lo[l][j] <= byte_at) && (byte_at <= c_win_hi[l][j])) begin
            wr_l = 2'(l);
            wr_j = 2'(j);
            wr_found = 1'b1;
          end
        end
      end
    end
  end

  // Two 32-byte windows that share a byte
  function automatic logic win_meet(input logic [17:0] a, input logic [17:0] b);
    win_meet = (a < b + 18'd32) && (b < a + 18'd32);
  endfunction

  // A write still to come to the store's next read under the unit's wait
  // rule: from an older live load, an active sector not yet requested or one
  // whose identity the unit still holds (attributed by request order), whose
  // registers include the one read and whose 32-byte window meets the
  // reading sector's.
  logic f_wait_now, f_to_come;
  always_comb begin
    f_wait_now = 1'b0;
    for (int l = 0; l < NCmd; l++) begin
      for (int j = 0; j < NSec; j++) begin
        f_to_come = f_unreq[l][j];
        for (int s = 0; s < 6; s++) begin
          if (dut.buf_valid_q[s] && f_attr_q[s] && (f_attr_cmd_q[s] == 2'(l)) &&
              (f_attr_sec_q[s] == 2'(j)))
            f_to_come = 1'b1;
        end
        if ((2'(l) < iss_k) && (f_acc_q != 2'd0) && f_live_q[l] && !f_store[l] && f_to_come &&
            (|(c_sec_regs[l][j] & reg_bit(
                dut_xr_addr
            ))) && win_meet(
                c_win[l][j], c_win[iss_k][rd_j]
            ))
          f_wait_now = 1'b1;
      end
    end
  end

  // Each rule over the commands, gathered into one violation flag.
  logic v_older_store, v_store_after_load, v_drained, v_loads_shared, v_load_order;
  // Of two live loads that share registers, the younger one has an answer
  // while the older one still waits for some.
  logic [NCmd-1:0] f_answered_first;
  logic
      v_write_gather,
      v_store_busy,
      v_load_mask,
      v_store_mask,
      v_owner,
      v_owner_map,
      v_write_after_release,
      v_gather_pending;
  logic v_store_dep;
  logic [1:0] wr_seen;
  logic [NCmd-1:0] f_held;
  always_comb begin
    // A store sector reads a register while an older load sector with a byte
    // of it in the sector's window has not answered, or while an older load
    // sector sharing a byte with that window writes the register on this
    // edge; or an older load sector writes a register after a younger store
    // sector sharing a byte with it read the register (the store's sectors
    // covering a register read it in turn, so the first as many as have read
    // it have).
    v_gather_pending = 1'b0;
    if (dut_xr_en) begin
      for (int l = 0; l < NCmd; l++) begin
        if ((2'(l) < iss_k) && !f_store[l]) begin
          for (int j = 0; j < NSec; j++) begin
            if (c_act[l][j] && !f_resp_q[l][j] && (c_win_lo[l][j] <= rd_hi) &&
                (rd_lo <= c_win_hi[l][j]))
              v_gather_pending = 1'b1;
          end
        end
      end
      if (dut_xw_en && (dut_xw_addr == dut_xr_addr) && wr_found && (wr_l < iss_k) &&
          (c_win_lo[wr_l][wr_j] <= rd_hi) && (rd_lo <= c_win_hi[wr_l][wr_j]))
        v_gather_pending = 1'b1;
    end
    for (int k = 0; k < NCmd; k++) begin
      wr_seen = '0;
      for (int j = 0; j < NSec; j++) begin
        if (c_act[k][j] && (|(c_sec_regs[k][j] & reg_bit(dut_xw_addr)))) begin
          if (dut_xw_en && wr_found && (2'(k) > wr_l) && f_store[k] &&
              (wr_seen < f_nread_q[k][dut_xw_addr[2:0]]) &&
              (c_win_lo[wr_l][wr_j] <= c_win_hi[k][j]) && (c_win_lo[k][j] <= c_win_hi[wr_l][wr_j]))
            v_gather_pending = 1'b1;
          wr_seen = wr_seen + 2'd1;
        end
      end
    end
    // A store request for a sector an older load sector shares a byte with
    // before that load sector answered.
    v_store_dep = 1'b0;
    for (int l = 0; l < NCmd; l++) begin
      if ((2'(l) < want_k) && !f_store[l]) begin
        for (int j = 0; j < NSec; j++) begin
          if (c_act[l][j] && !f_resp_q[l][j] && (c_win_lo[l][j] <= c_win_hi[want_k][want_j]) &&
              (c_win_lo[want_k][want_j] <= c_win_hi[l][j]))
            v_store_dep = 1'b1;
        end
      end
    end
    v_older_store = 1'b0;
    v_store_after_load = 1'b0;
    v_drained = 1'b0;
    v_loads_shared = 1'b0;
    v_load_order = 1'b0;
    f_answered_first = '0;
    v_write_gather = 1'b0;
    v_store_busy = 1'b0;
    v_load_mask = 1'b0;
    v_store_mask = 1'b0;
    // The load that a register write belongs to has already released.
    v_write_after_release = 1'b0;
    for (int j = 0; j < NCmd; j++) begin
      if (f_freed_q[j] && (dut.ctx_vmt_idx_q[dut.xw_ctx_q] == 2'(j))) v_write_after_release = 1'b1;
    end
    for (int c = 0; c < 2; c++) begin
      if (dut.ctx_store_report_q[c] &&
          (!dut.ctx_live_q[c] || !dut.ctx_store_q[c] || dut.ctx_captured_q[c]))
        v_store_mask = 1'b1;
    end
    if (dut_idle && (dut_store_mask != 32'd0)) v_store_mask = 1'b1;
    for (int j = 0; j < NCmd; j++) begin
      // A request to a sector of an older live command.
      if ((2'(j) < want_k) && f_live_q[j] && in_segs(c_seg0[j], c_seg1[j], lc_req_addr)) begin
        if (f_store[j]) v_older_store = 1'b1;
        if (f_store[want_k]) v_store_after_load = 1'b1;
      end
      // A load write of a register an older live load still owns.
      if (dut_xw_en && xw_owner[j] && (2'(j) < dut.ctx_vmt_idx_q[dut.xw_ctx_q]))
        v_load_order = 1'b1;
      // A live command's outputs.
      if (f_live_q[j] && !(dut_done && dut_vmt_done_idx == 2'(j))) begin
        if (f_store[j] && !dut_store_busy) v_store_busy = 1'b1;
        // A load reports its registers while it owns them, and in any case
        // until every sector has answered.
        if (!f_store[j] && ((dut_load_mask[15:8] & c_regs[j]) != c_regs[j]) &&
            (f_owns[j] || (|(c_act[j] & ~f_resp_q[j]))))
          v_load_mask = 1'b1;
      end
      for (int i = 0; i < NCmd; i++) begin
        if (i < j) begin
          // Two loads that own the same destination register.
          if (f_owns[i] && f_owns[j] && ((c_regs[i] & c_regs[j]) != '0)) begin
            v_loads_shared = 1'b1;
            if ((|f_resp_q[j]) && (|(c_act[i] & ~f_resp_q[i]))) f_answered_first[j] = 1'b1;
          end
          // A load write of a register an older live store has not finished
          // reading.
          for (int r = 0; r < 8; r++) begin
            if (dut_xw_en && reg_bit(
                    dut_xw_addr
                ) [r] && f_live_q[j] && !f_store[j] && c_regs[j][r] && f_live_q[i] && f_store[i] &&
                    c_regs[i][r] && (f_nread_q[i][r] < c_nreads[i][r]))
              v_write_gather = 1'b1;
          end
        end
      end
    end
    // Completion while an identity of the command is outstanding.
    for (int s = 0; s < 6; s++) begin
      if (f_out_q[s] && (f_out_cmd_q[s] == dut_vmt_done_idx)) v_drained = 1'b1;
    end
    // Every valid identity and queued request belongs to one live context or
    // to the record, and a requested identity to the command that made it.
    v_owner = 1'b0;
    for (int s = 0; s < 6; s++) begin
      if (dut.buf_valid_q[s]) begin
        if (dut.buf_rec_q[s]) begin
          if (!dut.rec_valid_q || !dut.buf_store_q[s]) v_owner = 1'b1;
          if (f_out_q[s] && (dut.rec_vmt_idx_q != f_out_cmd_q[s])) v_owner = 1'b1;
        end else begin
          if (!dut.ctx_live_q[dut.buf_ctx_q[s]] ||
              (dut.buf_store_q[s] != dut.ctx_store_q[dut.buf_ctx_q[s]]))
            v_owner = 1'b1;
          if (f_out_q[s] && (dut.ctx_vmt_idx_q[dut.buf_ctx_q[s]] != f_out_cmd_q[s])) v_owner = 1'b1;
        end
      end else if (f_out_q[s]) begin
        v_owner = 1'b1;
      end
    end
    for (int e = 0; e < 2; e++) begin
      if (dut.pay_valid_q[e] &&
          (dut.pay_rec_q[e] ? !dut.rec_valid_q : !dut.ctx_live_q[dut.pay_ctx_q[e]]))
        v_owner = 1'b1;
    end
    // Every live command is held by exactly one context or the record, and
    // each holds a live command.
    v_owner_map = 1'b0;
    f_held = '0;
    for (int c = 0; c < 2; c++) begin
      if (dut.ctx_live_q[c] || dut.ctx_done_q[c]) begin
        if ((dut.ctx_vmt_idx_q[c] >= 2'(NCmd)) || !f_live_q[dut.ctx_vmt_idx_q[c]] ||
            f_held[dut.ctx_vmt_idx_q[c]])
          v_owner_map = 1'b1;
        f_held[dut.ctx_vmt_idx_q[c]] = 1'b1;
      end
    end
    if (dut.rec_valid_q || dut.rec_done_q) begin
      if ((dut.rec_vmt_idx_q >= 2'(NCmd)) || !f_live_q[dut.rec_vmt_idx_q] ||
          f_held[dut.rec_vmt_idx_q])
        v_owner_map = 1'b1;
      f_held[dut.rec_vmt_idx_q] = 1'b1;
    end
    if (f_held != f_live_q) v_owner_map = 1'b1;
  end

  logic rec_busy;
  assign rec_busy = dut.rec_valid_q || dut.rec_done_q;

  // The sector address of the identity a response answers
  logic [PaW-1:0] resp_pa;
  always_comb begin
    resp_pa = '0;
    for (int c = 0; c < NCmd; c++) begin
      for (int j = 0; j < NSec; j++) begin
        logic [8:0] sec;
        sec = c_first_sec[c] + 9'(j);
        if ((f_out_cmd_q[f_resp_slot] == 2'(c)) && (f_out_sec_q[f_resp_slot] == 2'(j)))
          resp_pa = {(sec[7] ? c_ppn1[c] : c_ppn0[c]), sec[6:0], 5'b00000};
      end
    end
  end

  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (i_rst) begin
      f_acc_q <= '0;
      f_live_q <= '0;
      f_freed_q <= '0;
      f_done_q <= '0;
      f_cur_k_q <= '0;
      f_cur_j_q <= '0;
      f_out_q <= '0;
      f_resp_q <= '0;
      f_attr_q <= '0;
      f_fwd_q <= '0;
      f_nread_q <= '0;
      f_ack_d1_q <= '0;
      f_waited_q <= 1'b0;
      f_other_retained_q <= 1'b0;
      f_err_q <= 1'b0;
      f_m_sec_q <= '0;
      f_l_sec_q <= '0;
      f_g_sec_q <= '0;
    end else begin
      if (!f_err_q && !err_now) begin
        if (dut.a_adv) f_m_sec_q <= dut.cur_sec_q;
        if (accept && dut.short_load) f_l_sec_q <= dut.cmd_p0_start[13:5];
        else if (dut.m_adv) f_l_sec_q <= f_m_sec_q;
        if (dut.l_handoff) f_g_sec_q <= f_l_sec_q;
      end
      if (accept) begin
        f_acc_q <= f_acc_q + 2'd1;
        f_live_q[k] <= 1'b1;
        f_fwd_q[k] <= f_store[k] && (|(c_regs[k] & f_live_load_regs));
      end
      if (lc_resp_valid) begin
        f_out_q[f_resp_slot] <= 1'b0;
        for (int c = 0; c < NCmd; c++) begin
          for (int j = 0; j < NSec; j++) begin
            if ((f_out_cmd_q[f_resp_slot] == 2'(c)) && (f_out_sec_q[f_resp_slot] == 2'(j)))
              f_resp_q[c][j] <= 1'b1;
          end
        end
      end
      for (int c = 0; c < NCmd; c++) begin
        f_ack_d1_q[c] <= lc_resp_valid && (f_out_cmd_q[f_resp_slot] == 2'(c));
      end
      for (int s = 0; s < 6; s++) begin
        if (!dut.buf_valid_q[s]) f_attr_q[s] <= 1'b0;
      end
      if (req_fire) begin
        f_out_q[req_slot] <= 1'b1;
        f_out_cmd_q[req_slot] <= want_k;
        f_out_sec_q[req_slot] <= want_j;
        f_attr_q[req_slot] <= !f_store[want_k];
        f_attr_cmd_q[req_slot] <= want_k;
        f_attr_sec_q[req_slot] <= want_j;
        f_cur_k_q <= want_k;
        f_cur_j_q <= want_j + 2'd1;
      end
      if (dut_done) begin
        f_live_q[dut_vmt_done_idx] <= 1'b0;
        f_done_q[dut_vmt_done_idx] <= 1'b1;
      end
      for (int c = 0; c < 2; c++) begin
        for (int j = 0; j < NCmd; j++) begin
          if (dut.ctx_live_q[c] && !dut.ctx_store_q[c] && !dut_ctx_load_kept[c] &&
              (dut.ctx_vmt_idx_q[c] == 2'(j)))
            f_freed_q[j] <= 1'b1;
        end
      end
      if (dut_xr_en) begin
        for (int r = 0; r < 8; r++) begin
          if (reg_bit(dut_xr_addr) [r]) f_nread_q[iss_k][r] <= f_nread_q[iss_k][r] + 2'd1;
        end
      end
      // The issuing store waits in stage G for a register with no write to
      // come and has not read it.
      f_waited_q   <= dut.g_rd_valid_q && !dut_xr_en && !f_wait_now && !f_err_q && !err_now;
      f_wait_reg_q <= dut_xr_addr;
`ifndef VEC_VMU_CTX_FREE_GRANT
      f_other_retained_q <= |(f_port_read & port_grant[1:0]);
`endif
      if (err_now) f_err_q <= 1'b1;
      if (err_now && !f_err_q) f_err_addr_q <= resp_pa;

      // The ordinary rules hold until a response error; from the error's
      // edge on, nothing completes and the error rules below apply.
      if (!f_err_q && !err_now) begin
        // Requests: in command and sector order, of the command's kind, on a
        // free identity, after the command was accepted.
        if (req_fire) begin
          p_req_identity : assert ((lc_req_id >= 4'd2) && (lc_req_id < 4'd8) && !f_out_q[req_slot]);
          p_req_accepted : assert (want_valid && (want_k < f_acc_q));
          p_req_order : assert (lc_req_addr == want_pa);
          p_req_kind : assert (lc_req_write == f_store[want_k]);
          // Memory order against every older command still live, including
          // a store held in the record.
          p_after_older_store : assert (!v_older_store);
          p_store_after_older_load : assert (!v_store_after_load);
          // A store request carries no byte of an older load sector that has
          // not answered.
          if (lc_req_write) begin
            p_store_after_dependent_response : assert (!v_store_dep);
          end
        end
        p_pipe_handoff_slot_free :
        assert (!dut.g_valid_q ||
                (!dut.buf_valid_q[dut.alloc_ptr_q] && !dut.pay_valid_q[dut.pay_wr_q]));
        // Completion: once per command, after its last request and response.
        if (dut_done) begin
          p_done_live : assert (dut_vmt_done_idx < f_acc_q && f_live_q[dut_vmt_done_idx]);
          p_done_issued : assert (f_issued_all[dut_vmt_done_idx]);
          p_done_drained : assert (!v_drained);
          p_done_vmt : assert (dut_vmt_done_valid == f_span[dut_vmt_done_idx]);
        end
        // Every live command stays with one owner until it completes, so each
        // completes exactly once.
        p_done_once : assert (!v_owner_map);
        // A VMT entry is released only after the edge that took its command's
        // last acknowledgement.
        if (dut_vmt_done_valid) begin
          p_posted_vmt : assert (!v_drained && !f_ack_d1_q[dut_vmt_done_idx]);
        end
        // Identities and queued requests belong to a live owner.
        p_owner_conservation : assert (!v_owner);
        // Two contexts and the record; the record holds only retired stores.
        p_two_contexts : assert (f_live_count <= 2'd2 + 2'(rec_busy));
        p_serial_stays :
        assert (!rec_busy ||
                ((dut.rec_vmt_idx_q < 2'(NCmd)) && f_store[dut.rec_vmt_idx_q] &&
                 f_span[dut.rec_vmt_idx_q]));
        // A command that must run alone starts in an empty unit.
        if (accept && !f_span[k]) begin
          p_serial_alone : assert (f_live_q == '0);
        end
        // Register order between live commands.
        p_loads_disjoint : assert (EARLY_LOAD || !v_loads_shared);
        if (dut_xr_en) begin
          p_gather_current :
          assert ((f_acc_q != 0) && f_store[iss_k] && (|(c_regs[iss_k] & reg_bit(dut_xr_addr))));
          // A store never reads a register a live serial load writes.
          p_serial_producer : assert (!(|(f_serial_load_regs & reg_bit(dut_xr_addr))));
        end
        // A store sector reads a register only after every older load sector
        // with a byte of it in the sector's window has answered and every
        // older load write of those bytes has landed: none on the read's edge
        // or later.
        p_gather_after_pending_write : assert (!v_gather_pending);
        if (dut_xw_en) begin
          p_write_after_older_gather : assert (!v_write_gather);
        end
        // A store waiting for a register with no write to come to it under
        // the wait rule reads it on the next fair cycle.
        if (f_waited_q && f_fair && !f_err_q && !err_now) begin
          p_fwd_progress : assert (dut_xr_en && (dut_xr_addr == f_wait_reg_q));
        end
        // Outputs that the vector unit orders against.
        if (dut_idle) begin
          p_idle_empty : assert ((f_live_q == '0) && (f_out_q == '0));
        end
        p_store_busy : assert (!v_store_busy);
        p_load_mask : assert (!v_load_mask);
        p_store_mask : assert (!v_store_mask);
      end
      // Pipeline stage ordering holds on every cycle, including after a fatal
      // response error when every stage must be empty.
      p_pipe_stage_order :
      assert ((!dut.a_valid_q || !dut.m_valid_q || (dut.cur_sec_q == f_m_sec_q + 9'd1)) &&
              (!dut.m_valid_q || !dut.l_valid_q || (f_m_sec_q == f_l_sec_q + 9'd1)) &&
              (!dut.l_valid_q || !dut.g_valid_q || (f_l_sec_q > f_g_sec_q)) &&
              (!dut_ready || (!dut.a_valid_q && !dut.m_valid_q && !dut.l_valid_q &&
                              !dut.g_valid_q)) &&
              ((dut.issue_state_q != StFatal) ||
               (!dut.a_valid_q && !dut.m_valid_q && !dut.l_valid_q && !dut.g_valid_q)) &&
              (dut.g_valid_q == (dut.g_rd_valid_q || dut.g_cap_valid_q)) &&
              !(dut.g_last_cap && dut.g_rd_valid_q));
      // The registered flags equal the values they precompute, on every
      // cycle: stage G's last-capture flag is set exactly while it captures
      // its sector's last register, and stage L's empty flag says whether
      // the sector it holds has no active byte.
      p_pipe_last_cap_equiv :
      assert (dut.g_last_cap_q ==
              (dut.g_valid_q && dut.g_cap_valid_q && (dut.g_cap_reg_q == dut.g_reg_hi_q)));
      p_pipe_empty_equiv : assert (!dut.l_valid_q || (dut.l_empty_q == (dut.l_byte_mask_q == '0)));
      // A load writes no register after its release flag has dropped, and a
      // context that takes a command has no write of the last one left.
      if (dut_xw_en) begin
        p_write_before_release : assert (!v_write_after_release);
      end
      if (accept) begin
        p_accept_after_last_write :
        assert (!(dut.xw_en_q && (dut.xw_ctx_q == dut.alloc_ctx)) &&
                !((dut.wb_state_q == StWbBeat) && (dut.wb_ctx_q == dut.alloc_ctx)));
      end
`ifdef VEC_VMU_CTX_ERROR
      // After a response error nothing leaves the unit: no request, no VRF
      // read or write, no completion or VMT release; the fatal address names
      // the failing sector.
      if (f_err_q || err_now) begin
        p_err_no_request : assert (!lc_req_valid);
        p_err_no_done : assert (!dut_done && !dut_vmt_done_valid && !dut_xw_en);
      end
      if (f_err_q) begin
        p_err_no_gather : assert (!dut_xr_en);
        p_err_fatal_addr : assert (dut_fatal && (dut_fatal_addr == f_err_addr_q));
      end
`endif
    end
  end

  if (EARLY_LOAD) begin : gen_early_load
    // The order that replaces p_loads_disjoint, and the caller's hold.
    always_ff @(posedge i_clk) begin
      if (!i_rst && !f_err_q && !err_now) begin
        p_load_write_order : assert (!v_load_order);
        p_held_load_silent : assert (!dut_xw_en || !f_hold_q[dut.xw_ctx_q]);
      end
    end
`ifdef VEC_VMU_CTX_COVER
    // The younger of two loads into one register reads memory beside the
    // older one, is answered first, and still completes.
    logic [NCmd-1:0] f_first_q;
    always_ff @(posedge i_clk) begin
      if (i_rst) f_first_q <= '0;
      else begin
        f_first_q <= f_first_q | f_answered_first;
        c_early_beside_older : cover (v_loads_shared);
        c_early_answered_first : cover (|f_answered_first);
        c_early_completes : cover (dut_done && f_first_q[dut_vmt_done_idx]);
      end
    end
`endif
  end

`ifdef VEC_VMU_ROUTE_PROOF
  // A watched byte of a watched load command: its VRF byte in the group,
  // the sector that carries it, and the response data seen for it. A
  // watched later store may read the same VRF byte; no load between them
  // writes it.
  (* anyseq *) logic [1:0] f_wk_in, f_ws_in;
  (* anyseq *) logic f_ws_en_in;
  (* anyseq *) logic [GrpW-1:0] f_wv_in;
  (* anyseq *) logic [4:0] f_zbyte_in;
  (* anyseq *) logic [7:0] f_cell_init;
  logic [1:0] f_wk, f_ws;
  logic f_ws_en;
  logic [GrpW-1:0] f_wv;
  logic [4:0] f_zbyte;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_wk <= f_wk_in;
      f_ws <= f_ws_in;
      f_ws_en <= f_ws_en_in;
      f_wv <= f_wv_in;
      f_zbyte <= f_zbyte_in;
    end
  end
  logic [12:0] w_lin, ws_lin;
  logic [8:0] w_sec, ws_sec;
  logic [4:0] w_sec_byte, ws_sec_byte;
  logic [4:0] w_reg;
  logic [LogB-1:0] w_reg_byte;
  logic [GrpW:0] ws_v;
  logic ws_in_group;
  assign w_lin = {1'b0, c_off[f_wk]} + 13'(16'(f_wv) - c_fb[f_wk]);
  assign w_sec = w_lin[12:5];
  assign w_sec_byte = w_lin[4:0];
  assign w_reg = c_vd[f_wk] + 5'(f_wv >> LogB);
  assign w_reg_byte = f_wv[LogB-1:0];
  // The store's VRF byte for the watched register byte
  assign ws_in_group = (w_reg >= c_vd[f_ws]) && (w_reg <= c_vd[f_ws] + 5'd1);
  assign ws_v = ((GrpW + 1)'(w_reg - c_vd[f_ws]) << LogB) + (GrpW + 1)'(w_reg_byte);
  assign ws_lin = {1'b0, c_off[f_ws]} + 13'(16'(ws_v) - c_fb[f_ws]);
  assign ws_sec = ws_lin[12:5];
  assign ws_sec_byte = ws_lin[4:0];

  logic f_w_slot_valid_q, f_w_data_valid_q, f_w_written_q, f_ws_early_q;
  logic [2:0] f_w_slot_q;
  logic [7:0] f_w_data_q;
  // One-byte VRF model of the watched register byte: a read returns the
  // value the last write before its edge left, read-first on a write's edge.
  logic [7:0] f_cell_q, f_rd_val_q;
  logic f_rd_hit_q;
  always_comb begin
    xr_data = f_xr_data;
    if (f_rd_hit_q) xr_data[8*w_reg_byte+:8] = f_rd_val_q;
  end
  assign lc_resp_data = f_resp_data;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_w_slot_valid_q <= 1'b0;
      f_w_data_valid_q <= 1'b0;
      f_w_written_q <= 1'b0;
      f_ws_early_q <= 1'b0;
      f_cell_q <= f_cell_init;
      f_rd_hit_q <= 1'b0;
    end else begin
      f_rd_hit_q <= dut_xr_en && (dut_xr_addr == w_reg);
      f_rd_val_q <= f_cell_q;
      if (dut_xw_en && (dut_xw_addr == w_reg) && dut_xw_be[w_reg_byte])
        f_cell_q <= dut_xw_data[8*w_reg_byte+:8];
      if (req_fire && (want_k == f_wk) && (c_first_sec[f_wk] + 9'(want_j) == w_sec)) begin
        f_w_slot_valid_q <= 1'b1;
        f_w_slot_q <= req_slot;
      end
      if (lc_resp_valid && f_w_slot_valid_q && !f_w_data_valid_q && (f_resp_slot == f_w_slot_q))
      begin
        f_w_data_valid_q <= 1'b1;
        f_w_data_q <= f_resp_data[8*w_sec_byte+:8];
      end
      if (accept && (k == f_ws) && !f_w_data_valid_q) f_ws_early_q <= 1'b1;
      // Early loads may both own this byte. Match the write context to
      // the oldest owning command independently of which load we watch.
      // With ordered loads the watched live load has exclusive ownership.
      // The VRF above sees every write in either configuration.
      if (dut_xw_en && dut_xw_be[w_reg_byte] && (dut_xw_addr == w_reg) &&
          (EARLY_LOAD || f_live_q[f_wk]) && (EARLY_LOAD || !f_store[f_wk])) begin
        if (EARLY_LOAD) begin
          p_route_writer : assert (wr_found && wr_l == dut.ctx_vmt_idx_q[dut.xw_ctx_q]);
        end
        if (!EARLY_LOAD || wr_l == f_wk) begin
          p_route_after_response : assert (f_w_data_valid_q);
          p_route_data : assert (dut_xw_data[8*w_reg_byte+:8] == f_w_data_q);
          f_w_written_q <= 1'b1;
        end
      end
      if (dut_done && (dut_vmt_done_idx == f_wk) && !f_store[f_wk]) begin
        p_route_written : assert (f_w_written_q);
      end
      // The watched store byte carries the watched load's response byte.
      if (req_fire && f_ws_en && (want_k == f_ws) && (c_first_sec[f_ws] + 9'(want_j) == ws_sec))
      begin
        p_fwd_route_data :
        assert (lc_req_mask[ws_sec_byte] && f_w_data_valid_q &&
                (lc_req_data[8*ws_sec_byte+:8] == f_w_data_q));
      end
      // Any masked-off byte of a store request carries zero, never stale
      // gather data from an earlier sector.
      if (req_fire && lc_req_write && !lc_req_mask[f_zbyte]) begin
        p_store_masked_zero : assert (lc_req_data[8*f_zbyte+:8] == 8'd0);
      end
    end
  end

  always_comb begin
    if (!i_rst) begin
      assume ((f_wk < 2'(NCmd)) && !f_store[f_wk]);
      assume ((16'(f_wv) >= c_fb[f_wk]) && (16'(f_wv) <= c_lb[f_wk]) && f_mask[f_wk][f_wv]);
      if (f_ws_en) begin
        assume ((f_ws < 2'(NCmd)) && (f_wk < f_ws) && f_store[f_ws] && ws_in_group);
        assume ((16'(ws_v) >= c_fb[f_ws]) && (16'(ws_v) <= c_lb[f_ws]) && f_mask[f_ws][ws_v]);
        // No load between them writes the watched byte.
        for (int m = 0; m < NCmd; m++) begin
          if ((2'(m) > f_wk) && (2'(m) < f_ws))
            assume (f_store[m] || !(|(c_regs[m] & reg_bit(w_reg))));
        end
      end
    end
  end
`else
  assign xr_data = f_xr_data;
  assign lc_resp_data = f_resp_data;
`endif

`ifdef VEC_VMU_OVERWRITE_PROGRAM
  // Longer replay for the same aligned v8 goal. Issue two loads and a
  // store to a different page, returning each request as soon as it is
  // outstanding. Do not constrain the initial cell, response or store data.
  always_comb begin
    assume (f_store_in == 3'b100 && (&f_span_in) && f_page_in == 3'b100);
    assume (f_vd_in == '0 && f_shape_in == '0 && f_off_in == '0 && (&f_mask_in));
    assume (f_wk_in == 1 && f_ws_in == 2 && f_ws_en_in && f_wv_in == '0);
    assume (f_present && f_req_ready && f_resp_valid);
    assume (f_port_req == '0 && f_port_read == '0);
    if (|f_out_q) assume (f_resp_slot < 6 && f_out_q[f_resp_slot]);
  end
`endif

`ifdef VEC_VMU_DATA_WITNESS
  // Keep the safety inputs, including arbitrary competing readers and data.
  // Watch the last writer of the actual byte, not just a command's register.
`ifdef VEC_VMU_ROUTE_PROOF
  logic [7:0] old_byte_q;
  logic last_valid_q, overwritten_q;
  logic [1:0] last_writer_q;
  wire watched_store = req_fire && f_ws_en && want_k == f_ws &&
      (c_first_sec[f_ws] + 9'(want_j) == ws_sec);
`ifdef VEC_VMU_OVERWRITE_WITNESS
  // Watch the second load. The first precedes the watched pair, so
  // no change to the no-intervening-writer premise is needed.
  wire two_loads = overwritten_q && f_wk == 1 && f_ws == 2;
`ifdef VEC_VMU_LONG_WITNESS
  // Focus only the longer goal on three single-register spans at v8.
  // The response data, arbitration and request timing remain symbolic.
  wire selected_pair = two_loads && f_vd == '0 && f_wv == '0 &&
      f_shape == '0 && f_off == '0 && (&f_span) && (&f_mask);
`else
  wire selected_pair = two_loads;
`endif
`else
  wire selected_pair = f_ws_early_q;
`endif
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      last_valid_q  <= 1'b0;
      overwritten_q <= 1'b0;
    end else begin
      if (dut_xw_en && dut_xw_addr == w_reg && dut_xw_be[w_reg_byte]) begin
        old_byte_q <= f_cell_q;
        last_valid_q <= wr_found;
        last_writer_q <= wr_l;
        overwritten_q <= last_valid_q && last_writer_q == 0 && wr_l == 1;
      end
      // Retain an independent trigger even if the actual store data is
      // wrong. Also ask for a trace showing the expected byte on the bus.
      if (watched_store && selected_pair && last_valid_q && last_writer_q == f_wk &&
          f_w_data_valid_q && f_w_data_q != 0 && f_w_data_q != old_byte_q) begin
        c_witness_store : cover (1'b1);
        c_witness_delivered :
        cover (lc_req_mask[ws_sec_byte] && lc_req_data[8*ws_sec_byte+:8] == f_w_data_q);
      end
    end
  end
`elsif VEC_VMU_CTX_FREE_GRANT
  always_ff @(posedge i_clk) begin
    if (!i_rst) begin
      c_witness_denied :
      cover ($past(
          !i_rst && dut_xr_req && !xr_grant && dut.g_rd_valid_q && !f_wait_now
      ) && f_waited_q && xr_grant && dut_xr_addr == f_wait_reg_q && dut_xr_en);
    end
  end
`elsif VEC_VMU_CTX_ERROR
  always_ff @(posedge i_clk) begin
    if (!i_rst) begin
      c_witness_error :
      cover (err_now && !f_err_q && !f_store[f_out_cmd_q[f_resp_slot]] &&
             f_fwd_q[iss_k] && dut.g_rd_valid_q && f_wait_now);
    end
  end
`endif
`endif

`ifdef VEC_VMU_CTX_COVER
  // Reachability of the overlaps the ordering contract allows. Commands are
  // presented as soon as they can be, no other owner uses the read port and
  // all data is zero, which keeps the search shallow; request stalls and
  // response order stay free.
  always_comb begin
    assume (f_present && (f_port_req == 2'b00) && (f_port_read == 2'b00) && f_xr_grant);
    assume ((f_resp_data == '0) && (f_xr_data == '0));
`ifdef VEC_VMU_ROUTE_PROOF
    assume (f_cell_init == 8'd0);
`endif
  end
  logic f_posted_q, f_both_loads_q, f_prev_load_req_q;
  logic [NCmd-1:0] f_ooo_q, f_serial_cap_q, f_waited_serial_q;
  // An older load sector that writes the register read, outside the read's
  // window, has not answered.
  logic f_other_bytes_due;
  always_comb begin
    f_other_bytes_due = 1'b0;
    for (int l = 0; l < NCmd; l++) begin
      if ((2'(l) < iss_k) && !f_store[l]) begin
        for (int j = 0; j < NSec; j++) begin
          if (c_act[l][j] && !f_resp_q[l][j] && (|(c_sec_regs[l][j] & reg_bit(
                  dut_xr_addr
              ))) && !((c_win_lo[l][j] <= rd_hi) && (rd_lo <= c_win_hi[l][j])))
            f_other_bytes_due = 1'b1;
        end
      end
    end
  end
  logic [4:0] f_xw_addr_d1_q, f_xw_addr_d2_q, f_xw_addr_d3_q;
  logic f_xw_d1_q, f_xw_d2_q, f_xw_d3_q;
  logic f_seg_rec;
  // Registers each store has read
  logic [NCmd-1:0][7:0] f_read_regs;
  always_comb begin
    for (int c = 0; c < NCmd; c++) begin
      for (int r = 0; r < 8; r++) f_read_regs[c][r] = f_nread_q[c][r] != 2'd0;
    end
  end
  assign f_seg_rec = seg_meet(
      c_seg0[k], dut.rec_seg0_q
  ) || seg_meet(
      c_seg0[k], dut.rec_seg1_q
  ) || seg_meet(
      c_seg1[k], dut.rec_seg0_q
  ) || seg_meet(
      c_seg1[k], dut.rec_seg1_q
  );
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_posted_q <= 1'b0;
      f_both_loads_q <= 1'b0;
      f_prev_load_req_q <= 1'b0;
      f_ooo_q <= '0;
      f_serial_cap_q <= '0;
      f_waited_serial_q <= '0;
      f_xw_d1_q <= 1'b0;
      f_xw_d2_q <= 1'b0;
      f_xw_d3_q <= 1'b0;
    end else begin
      f_xw_d1_q <= dut_xw_en;
      f_prev_load_req_q <= req_fire && !lc_req_write;
      f_xw_addr_d1_q <= dut_xw_addr;
      f_xw_d2_q <= f_xw_d1_q;
      f_xw_addr_d2_q <= f_xw_addr_d1_q;
      f_xw_d3_q <= f_xw_d2_q;
      f_xw_addr_d3_q <= f_xw_addr_d2_q;
      for (int j = 0; j < NCmd; j++) begin
        if (req_fire && (2'(j) < want_k) && f_live_q[j] && !f_store[j] && !f_store[want_k])
          f_both_loads_q <= 1'b1;
        // A later command's request while an older store waits for its
        // acknowledgements: the store is posted.
        if (req_fire && (2'(j) < want_k) && f_live_q[j] && f_store[j]) f_posted_q <= 1'b1;
        // A load's second sector answered before its first.
        if (lc_resp_valid && (f_out_cmd_q[f_resp_slot] == 2'(j)) && !f_store[j] &&
            (f_out_sec_q[f_resp_slot] != 2'd0) && c_act[j][0] && !f_resp_q[j][0])
          f_ooo_q[j] <= 1'b1;
        // A retired store presented while a live serial load has a sector
        // of its registers still to answer.
        if (cmd_valid && (k == 2'(j)) && f_store[j] && f_span[j]) begin
          for (int l = 0; l < NCmd; l++) begin
            for (int s = 0; s < NSec; s++) begin
              if (f_live_q[l] && !f_store[l] && !f_span[l] && c_act[l][s] && !f_resp_q[l][s] &&
                  (|(c_regs[j] & c_sec_regs[l][s])))
                f_waited_serial_q[j] <= 1'b1;
            end
          end
        end
      end
      // A serial store captures while the record is free and still owns an
      // identity.
      if (dut.capture_last && dut.ctx_store_q[dut.iss_ctx_q] &&
          !dut.ctx_free_vmt_q[dut.iss_ctx_q] && dut.rec_free &&
          (dut.g_last_cap || dut.ctx_slot_busy[dut.iss_ctx_q]))
        f_serial_cap_q[iss_k] <= 1'b1;
      c_two_live : cover (f_live_count == 2'd2);
      // The third command takes a context a completed command freed.
      c_context_reuse : cover (accept && (f_acc_q == 2'd2));
      c_loads_overlap : cover (f_both_loads_q);
      c_posted_store : cover (f_posted_q);
      c_four_identities :
      cover (f_out_q[0] + f_out_q[1] + f_out_q[2] + f_out_q[3] + f_out_q[4] + f_out_q[5] == 3'd4);
      c_reordered : cover (lc_resp_valid && (f_out_cmd_q[f_resp_slot] != 2'd0) && f_live_q[0]);
      // Forwarding: the store waits beside its load, reads on the cycle
      // after the load's write, and reads after the load's second sector
      // answered first; its request is offered two edges and accepted three
      // edges after the load's last write of its first register.
      c_fwd_wait : cover (f_fwd_q[iss_k] && dut.g_rd_valid_q && !dut_xr_req);
      c_fwd_read_after_write :
      cover (dut_xr_en && f_fwd_q[iss_k] && f_xw_d1_q && (f_xw_addr_d1_q == dut_xr_addr));
      c_fwd_second_first : cover (dut_xr_en && f_fwd_q[iss_k] && (|f_ooo_q));
      // A store sector reads a register while another sector of the load
      // writing it, with no byte in the store sector's window, has not
      // answered.
      c_fwd_byte_range : cover (dut_xr_en && f_fwd_q[iss_k] && f_other_bytes_due);
      c_fwd_earliest_request :
      cover (req_fire && lc_req_write && f_fwd_q[want_k] && f_xw_d3_q && (|(reg_bit(
          f_xw_addr_d3_q
      ) & c_sec_regs[want_k][want_j])) && !$past(
          lc_req_valid
      ));
      // Pipelined issue and streaming gather covers.
      c_pipe_consec_loads : cover (req_fire && !lc_req_write && f_prev_load_req_q);
      c_pipe_b2b_read : cover (dut.g_rd_fire && dut.g_cap_valid_q);
      c_pipe_stream_store : cover (dut.l_stream_rd_fire);
      c_pipe_handoff_fwd_wait : cover (dut.l_handoff && dut.l_pending0 && f_fwd_q[iss_k]);
      c_pipe_empty_in_l_with_g : cover (dut.l_valid_q && dut.l_empty && dut.g_valid_q);
      // The record: a move on the capture edge, a deferred move beside a new
      // load, and a move with the last request queued while a new command
      // takes the freed context.
      c_move_capture : cover (dut.move_cap);
      c_move_deferred :
      cover ((|dut.move_def) &&
             ((dut.ctx_live_q[0] && !dut.ctx_store_q[0]) ||
              (dut.ctx_live_q[1] && !dut.ctx_store_q[1])));
      c_move_queued_reuse : cover (accept && (|(dut.pay_valid_q & dut.pay_rec_q)));
      // The record and a context drain on one edge; the record waits.
      c_record_context_drain : cover (dut.rec_valid_q && !dut.rec_slot_busy && (|dut.ctx_drained));
      // A serial store captures while the record is free and completes from
      // its context after its acknowledgement.
      c_serial_store_stays :
      cover (dut_done && f_serial_cap_q[dut_vmt_done_idx] && !dut_vmt_done_valid);
      // A serial command waits only for the record.
      c_serial_waits_record :
      cover (cmd_valid && !f_span[k] && (dut.issue_state_q == StIdle) &&
             !(|dut.ctx_live_q) && !(|dut.ctx_done_q) && dut.rec_valid_q);
      // A store that may forward waits for a record of the same sector.
      c_fwd_waits_record :
      cover (cmd_valid && f_store[k] && f_span[k] && (|(c_regs[k] & f_live_load_regs)) &&
             dut.rec_valid_q && f_seg_rec);
      // The next load of a register a forwarded store read is accepted on the
      // edge after the store's last capture.
      c_next_load_after_capture :
      cover (accept && !f_store[k] && (k != 2'd0) && f_store[k-2'd1] && f_fwd_q[k-2'd1] &&
             (|(c_regs[k] & f_read_regs[k-2'd1])) &&
             $past(
          dut.capture_last && dut.g_last_cap
      ));
      // A retired store waits for a serial load of its registers.
      c_serial_load_then_store : cover (accept && f_waited_serial_q[k]);
`ifdef VEC_VMU_ROUTE_PROOF
      // The watched byte reaches the store's request, which was accepted
      // before the load's response.
      c_route_forwarded :
      cover (req_fire && f_ws_en && (want_k == f_ws) &&
             (c_first_sec[f_ws] + 9'(want_j) == ws_sec) && f_ws_early_q);
`endif
`ifdef VEC_VMU_CTX_ERROR
      // A load sector fails while a forwarded store waits for it, and an
      // acknowledgement of the record fails.
      c_err_forwarded_wait :
      cover (err_now && !f_store[f_out_cmd_q[f_resp_slot]] && f_fwd_q[iss_k] && dut.g_rd_valid_q);
      c_err_record : cover (err_now && dut.buf_rec_q[f_resp_slot] && dut.rec_valid_q);
`endif
    end
  end
  if (FAST_TURN) begin : gen_fast_covers
    // A load releases its registers in the cycle of its last write, a context
    // in the done state takes the next command, and a load that has released
    // its registers waits for the completion of the other context.
    always_ff @(posedge i_clk) begin
      if (!i_rst) begin
        c_fast_release : cover (dut_xw_en && !dut_ctx_load_kept[dut.xw_ctx_q]);
        c_fast_reuse : cover (accept && dut.ctx_done_q[dut.alloc_ctx]);
        c_fast_wait :
        cover (dut.ctx_done_q[0] && dut.ctx_drained[1] && !dut.ctx_store_q[1] &&
               !dut.ctx_load_report_q[1]);
      end
    end
  end
`endif
endmodule
