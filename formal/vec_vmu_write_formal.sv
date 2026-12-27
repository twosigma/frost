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

// Check the mapping in the forward direction. Add each sector byte to the
// signed sector base, then scatter the bytes that land in this register.
module vec_vmu_write_formal #(
    parameter  int unsigned VLEN  = 256,
    localparam int unsigned Bytes = VLEN / 8
) (
    input logic i_clk,
    input logic i_rst,
    input logic stop,
    input logic beat,
    input logic [1:0] cancel,
    input logic ctx,
    input logic [4:0] vd,
    input logic [2:0] row,
    input logic [2:0] last_row,
    input logic signed [14:0] base,
    input logic [255:0] sector,
    input logic [31:0] mask,
    input logic o_xw_en,
    input logic [4:0] o_xw_addr,
    input logic [VLEN-1:0] o_xw_data,
    input logic [Bytes-1:0] o_xw_be
);
  logic [VLEN-1:0] data;
  logic [Bytes-1:0] enable;
  logic started = 0;
  wire launch = !i_rst && beat && !stop && !cancel[ctx];
  always_comb begin
    enable = 0;
    data   = 0;
    for (int b = 0; b < 32; b++) begin
      int position;
      position = int'(base) + b;
      if (position >= 0 && (position / int'(Bytes)) == int'(row)) begin
        enable[position%Bytes] = mask[b];
        data[8*(position%Bytes)+:8] = sector[8*b+:8];
      end
    end
  end
  always_ff @(posedge i_clk) begin
    if (!started) assume (i_rst);
    started <= 1;
    if (started) begin
      p_enable : assert (o_xw_en == ($past(launch && |enable) && !stop && !cancel[$past(ctx)]));
      c_high_byte : cover (o_xw_en && o_xw_be[31]);
      if (o_xw_en) begin
        p_address : assert (o_xw_addr == $past(vd + 5'(row)));
        p_bytes : assert (o_xw_be == $past(enable) && o_xw_data == $past(data));
      end
      if ($past(launch && row != last_row))
        p_next :
        assert (beat && row == $past(row) + 3'd1 && $stable({base, vd, ctx, sector, mask}));
    end
  end
endmodule

bind vec_vmu vec_vmu_write_formal #(
    .VLEN(VLEN)
) check_write (
    .i_clk,
    .i_rst,
    .stop(i_fatal_stop || resp_error_now || fatal_q),
    .beat(wb_state_q == WB_BEAT),
    .cancel(ctx_cancel_now),
    .ctx(wb_ctx_q),
    .vd(wb_vd_q),
    .row(wb_reg_cur_q),
    .last_row(wb_reg_hi_q),
    .base(wb_vrf_base_q),
    .sector(wb_data_q),
    .mask(wb_mask_q),
    .o_xw_en,
    .o_xw_addr,
    .o_xw_data,
    .o_xw_be
);
