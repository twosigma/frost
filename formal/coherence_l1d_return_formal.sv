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

`include "coherence_types.svh"

module coherence_l1d_return_formal #(
    parameter bit OVERLAP = 1'b1,
    parameter bit WITNESS = 1'b0
) (
    input logic i_clk,
    input logic [3:0] i_scenario,
    input logic [63:0] reset_data,
    input logic reset_error,
    input logic i_rst,
    input logic i_ready,
    input logic i_stop,
    input logic i_read,
    input logic [2:0] i_id,
    input logic [1:0] i_kind,
    input logic [2:0] i_size,
    input logic [1:0] i_tag,
    input logic [31:0] i_addr,
    input logic [7:0] i_mask,
    input logic [63:0] i_data,
    input logic i_atomic,
    input logic i_sc,
    input logic i_zero,
    input logic i_more,
    input logic i_next,
    input logic [1:0] i_write_tag,
    input logic i_protected,
    input logic i_sc_valid,
    input logic [31:0] i_sc_addr,
    input logic [2:0] i_sc_size,
    input logic [1:0] i_sc_tag,
    input logic i_commit,
    input logic i_sc_ready,
    input logic i_reserved,
    input logic [31:0] i_reserved_addr,
    input logic [2:0] i_reserved_size,
    input logic i_maint,
    input logic i_line,
    input logic [31:0] i_maint_addr,
    input logic i_admit,
    input logic i_clean,
    input logic i_inval,
    input logic [2:0] i_d_ready,
    input logic i_p_valid,
    input logic [61:0] i_p,
    input logic i_r_ready,
    input logic i_w_ready,
    input logic i_wa_valid,
    input logic [42:0] i_wa,
    input logic i_g_valid,
    input logic [306:0] i_g,
    input logic [2:0] i_c_ready,
    input logic i_u_valid,
    input logic [46:0] i_u
);
  `FROST_COHERENCE_TYPES(32)
  logic seen = 1'b0;
  logic rst, ready, stop, read_en, g_valid, u_valid, valid, error, g_ready, u_ready;
  logic [2:0] id, read_id, d_valid, c_valid;
  logic [1:0] kind;
  logic [31:0] addr;
  logic [7:0] mask;
  logic [63:0] data;
  coh_g_t g;
  coh_u_t u;
  coh_d_t [2:0] d;
  coh_c_t [2:0] c;

  coherence_l1d #(
      .CACHE_BYTES(64),
      .WAYS(1),
      .TAG_BITS(2),
      .MISSES(3),
      .STORE_RECORDS(4),
      .WRITE_OVERLAP(OVERLAP)
  ) dut (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_fatal_stop(stop),
      .i_read_valid(read_en),
      .i_read_id(read_id),
      .i_read_kind(kind),
      .i_read_size(WITNESS ? 3'd3 : i_size),
      .i_read_tag(WITNESS ? '0 : i_tag),
      .i_address(addr),
      .o_read_valid(valid),
      .i_read_ready(ready),
      .o_read_id(id),
      .o_read_data(data),
      .o_read_error(error),
      .i_write_mask(mask),
      .i_write_data(WITNESS ? 64'h55 : i_data),
      .i_write_atomic(!WITNESS && i_atomic),
      .i_write_sc(!WITNESS && i_sc),
      .i_write_zero(!WITNESS && i_zero),
      .i_write_more(!WITNESS && i_more),
      .i_next_same(!WITNESS && i_next),
      .i_write_tag(WITNESS ? '0 : i_write_tag),
      .i_atomic_protected(WITNESS || i_protected),
      .i_sc_valid(!WITNESS && i_sc_valid),
      .i_sc_address(i_sc_addr),
      .i_sc_size(i_sc_size),
      .i_sc_tag(i_sc_tag),
      .i_sc_commit(!WITNESS && i_commit),
      .i_sc_result_ready(WITNESS ? seen : i_sc_ready),
      .i_reservation_valid(!WITNESS && i_reserved),
      .i_reservation_addr(i_reserved_addr),
      .i_reservation_size(i_reserved_size),
      .i_maint_valid(!WITNESS && i_maint),
      .i_maint_line(i_line),
      .i_maint_address(i_maint_addr),
      .i_cut_admit_ready(WITNESS ? seen : i_admit),
      .i_cut_admit_clean(WITNESS || i_clean),
      .i_cut_inval_done(WITNESS || i_inval),
      .o_d_valid(d_valid),
      .i_d_ready(WITNESS ? {3{seen}} : i_d_ready),
      .o_d(d),
      .i_p_valid(!WITNESS && i_p_valid),
      .i_p(i_p),
      .i_r_ready(WITNESS ? seen : i_r_ready),
      .i_w_ready(WITNESS ? seen : i_w_ready),
      .i_wa_valid(!WITNESS && i_wa_valid),
      .i_wa(i_wa),
      .i_g_valid(g_valid),
      .o_g_ready(g_ready),
      .i_g(g),
      .o_c_valid(c_valid),
      .i_c_ready(WITNESS ? {3{seen}} : i_c_ready),
      .o_c(c),
      .i_u_valid(u_valid),
      .o_u_ready(u_ready),
      .i_u(u)
  );

  // Scan ready slots in service order. Rebuild the bypass mux from the
  // producers, independently of rd_result, bypass_id and bypass_data.
  wire row = |dut.rd_ready_q;
  wire path = dut.s3_valid_q && dut.path_hit;
  wire grant = dut.grant_bypass_ctx && dut.grant_bypass_ep_any;
  wire fill = dut.grant_answer || dut.install_read;
  wire hit = dut.read_hit;
  localparam logic [3:0] LocalReadReady = 4'd10;
  wire local_hit = dut.phase_q == LocalReadReady;
  wire bypass = grant || path || fill || hit;
  logic [2:0] ref_rr, row_id, winner;
  logic [63:0] word;
  always_comb begin
    row_id = ref_rr;
    for (int offset = 0; offset < 8; offset++) begin
      if (dut.rd_ready_q[row_id]) break;
      row_id = row_id + 1'b1;
    end
    if (row) begin
      winner = row_id;
      word   = dut.rd_data_q[row_id];
    end else if (grant) begin
      winner = dut.bypass_slot;
      word   = dut.grant_other.data[64*dut.grant_word_offset+:64];
    end else if (path) begin
      winner = dut.s3_slot_q;
      word   = dut.path_dword;
    end else if (fill) begin
      winner = dut.fill_read_slot;
      word   = dut.grant_q.data[64*dut.rd_addr_q[winner][4:3]+:64];
    end else if (local_hit) begin
      winner = dut.atomic_read_q;
      word   = dut.image_q[64*dut.atomic_addr_q[4:3]+:64];
    end else begin
      winner = dut.selected_read_q;
      word   = dut.array_data[64*dut.rd_addr_q[winner][4:3]+:64];
    end
  end

  // The reference owns its own valid and stall state. Its payload resets
  // to zero. The two reset inputs reach the real Q through the SBY script.
  logic ref_valid, ref_error, written;
  logic [ 2:0] ref_id;
  logic [63:0] ref_data;
  always_ff @(posedge i_clk) begin
    if (rst) begin
      seen <= 1'b1;
      ref_valid <= 1'b0;
      ref_id <= '0;
      ref_rr <= '0;
      written <= 1'b0;
      ref_error <= 1'b0;
      ref_data <= '0;
    end else if (ready || !ref_valid) begin
      ref_valid <= row || bypass;
      ref_error <= row ? dut.rd_error_q[row_id] : 1'b0;
      if (row) ref_rr <= row_id + 1'b1;
      if (row || bypass) begin
        written  <= 1'b1;
        ref_id   <= winner;
        ref_data <= word;
      end
    end
  end

  if (!WITNESS) begin : gen_proof
    assign rst = i_rst;
    assign ready = i_ready;
    assign stop = i_stop;
    assign read_en = i_read;
    assign read_id = i_id;
    assign kind = i_kind;
    assign addr = i_addr;
    assign mask = i_mask;
    assign g_valid = i_g_valid;
    assign g = i_g;
    assign u_valid = i_u_valid;
    assign u = i_u;

    // A failed grant writes zero unless a higher-priority writer takes
    // that slot. Follow the actual row through stalls until replacement.
    logic [7:0] failed;
    for (genvar s = 0; s < 8; s++) begin : gen_failure
      wire other = dut.gen_read_capture[s].array_capture ||
          dut.gen_read_capture[s].grant_capture || dut.gen_read_capture[s].local_capture ||
          dut.gen_read_capture[s].path_capture;
      always_ff @(posedge i_clk) begin
        if (rst || other) failed[s] <= 1'b0;
        else if (dut.fail_clear_q && dut.fail_clear_slot_q == 3'(s)) failed[s] <= 1'b1;
        if (seen && failed[s]) p_zero_row : assert (dut.rd_data_q[s] == 0);
      end
    end

    always_ff @(posedge i_clk) begin
      if (seen) begin
        p_rr : assert (dut.rd_response_rr_q == ref_rr);
        p_valid : assert (valid == ref_valid);
        // The router passes ID through even on idle cycles.
        p_id : assert (id == ref_id);
        if (valid || ref_valid) begin
          p_data : assert (data == ref_data);
          p_error : assert (error == ref_error);
        end
        if (written) p_since_write : assert (data == ref_data);
        if ($past(rst)) begin
          p_free_reset : assert ({data, error} == $past({reset_data, reset_error}));
          p_empty : assert (!valid && id == 0);
        end else if ($past(valid && !ready)) begin
          p_hold : assert (valid && $stable({id, data, error}));
        end else begin
          if (!valid) p_idle : assert (!error && $stable(data));
          if ($past(row && failed[row_id])) p_failed : assert (valid && data == 0);
        end
      end
    end
  end else begin : gen_witness
    `include "coherence_l1d_return_cover.svh"
  end
endmodule
