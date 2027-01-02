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

// Compose at the L1D pins. Live packets agree, while all 256 idle W bits
// can differ on every cycle. The producer accepts arbitrary P, WA and ready
// inputs, including the traffic generated here.
module coherence_l1d_put_home_formal (
    input logic i_clk,
    input logic i_rst,
    input logic [1:0] i_stages,
    input logic i_stop,
    input logic i_w_valid,
    input logic [291:0] i_w,
    input logic [255:0] i_idle,
    input logic i_r_valid,
    input logic [306:0] i_r,
    input logic i_wa_ready,
    input logic i_d_valid,
    input logic [343:0] i_d,
    input logic i_c_valid,
    input logic [49:0] i_c,
    input logic i_p_ready,
    input logic i_g_ready,
    input logic i_u_ready,
    input logic i_mem_ready,
    input logic i_mem_valid,
    input logic [4:0] i_mem_id,
    input logic [511:0] i_mem_data,
    input logic i_mem_error
);
  `FROST_COHERENCE_TYPES(32)
  logic seen = 0;
  logic [1:0] stages;
  wire rst = !seen || i_rst;
  logic [3:0] w_valid, r_valid, wa_valid, w_ready, r_ready, wa_ready;
  logic home_w_ready, home_r_ready, home_wa_valid;
  coh_w_t [3:0] w;
  coh_r_t [3:0] r;
  coh_r_t response;
  coh_wa_t [3:0] wa;
  coh_wa_t home_wa;
  wire [291:0] raw_w = i_w_valid ? i_w : {i_w[291:257], i_idle, i_w[0]};
  always_ff @(posedge i_clk) begin
    seen <= 1;
    if (rst) stages <= i_stages;
  end

  // Compare the actual mirror, reply and acknowledgement transport with
  // the originating packets. A mirror can mask an already consumed offer.
  for (genvar n = 0; n <= 3; n++) begin : gen_length
    coherence_link #(
        .WIDTH (292),
        .KIND  (2),
        .STAGES(n)
    ) link_w (
        .i_clk,
        .i_rst(rst),
        .i_stopped(i_stop),
        .i_valid(i_w_valid),
        .i_payload(raw_w),
        .o_ready(w_ready[n]),
        .o_valid(w_valid[n]),
        .o_payload(w[n]),
        .i_ready(home_w_ready)
    );
    coherence_link #(
        .WIDTH (307),
        .KIND  (0),
        .STAGES(n)
    ) link_r (
        .i_clk,
        .i_rst(rst),
        .i_stopped(i_stop),
        .i_valid(i_r_valid),
        .i_payload(i_r),
        .o_ready(r_ready[n]),
        .o_valid(r_valid[n]),
        .o_payload(r[n]),
        .i_ready(home_r_ready)
    );
    coherence_link #(
        .WIDTH (43),
        .KIND  (0),
        .STAGES(n)
    ) link_wa (
        .i_clk,
        .i_rst(rst),
        .i_stopped(i_stop),
        .i_valid(home_wa_valid),
        .i_payload(home_wa),
        .o_ready(wa_ready[n]),
        .o_valid(wa_valid[n]),
        .o_payload(wa[n]),
        .i_ready(i_wa_ready)
    );
    if (n == 0) begin : gen_direct
      always_ff @(posedge i_clk) begin
        p_direct :
        assert ((w_valid[n] == i_w_valid) && (!w_valid[n] || w[n] == i_w) &&
            {r_valid[n], r[n], wa_valid[n], wa[n]} == {i_r_valid, i_r, home_wa_valid, home_wa});
        p_ready :
        assert ({w_ready[n], r_ready[n], wa_ready[n]} == {home_w_ready, home_r_ready, i_wa_ready});
      end
    end else begin : gen_staged
      logic [n-1:0] history;
      wire fresh = link_w.gen_mirror.seq_stage_q[n-1] != link_w.gen_mirror.consumed_q;
      always_ff @(posedge i_clk) begin
        history <= rst ? '0 : (history << 1) | 1'b1;
        if (seen) begin
          p_return : assert (w_ready[n] == (history[n-1] && $past(w_valid[n] && home_w_ready, n)));
          p_w :
          assert (w_valid[n] == (history[n-1] && $past(
              i_w_valid, n
          ) && fresh) && (!w_valid[n] || w[n] == $past(
              i_w, n
          )));
          p_r :
          assert (r_valid[n] == (history[n-1] && $past(
              i_r_valid, n
          )) && (!r_valid[n] || r[n] == $past(
              i_r, n
          )));
          p_wa :
          assert (wa_valid[n] == (history[n-1] && $past(
              home_wa_valid, n
          )) && (!wa_valid[n] || wa[n] == $past(
              home_wa, n
          )));
        end
      end
    end
  end

  always_ff @(posedge i_clk) p_always_ready : assert (&r_ready[3:1] && &wa_ready[3:1]);

  coherence_home #(
      .CACHE_BYTES(128),
      .WAYS(1),
      .NUM_WB(1),
      .COMPLETIONS(2),
      .RESULTS(1),
      .FILLS(1),
      .PREFETCH_RESERVE(0),
      .PREFETCH_SLOTS(0),
      .ULTRA(0),
      .PARALLEL_READ(0)
  ) home (
      .i_clk,
      .i_rst(rst),
      .i_fatal_stop(i_stop),
      .i_d_valid,
      .i_d,
      .i_fast_valid(1'b0),
      .i_fast_d('0),
      .i_p_ready,
      .i_r_valid(r_valid[stages]),
      .o_r_ready(home_r_ready),
      .i_r(r[stages]),
      .i_r_key({response.tid, response.addr[31:5]}),
      .i_w_valid(w_valid[stages]),
      .o_w_ready(home_w_ready),
      .i_w(w[stages]),
      .o_wa_valid(home_wa_valid),
      .i_wa_ready(wa_ready[stages]),
      .o_wa(home_wa),
      .i_g_ready,
      .i_c_valid,
      .i_c,
      .i_u_ready,
      .i_mem_req_ready(i_mem_ready),
      .i_mem_resp_valid(i_mem_valid),
      .i_mem_resp_id(i_mem_id),
      .i_mem_resp_data(i_mem_data),
      .i_mem_resp_error(i_mem_error)
  );

  // The home samples W once for selection and again for its Put slot.
  // No invalid W payload can enter either register, even during a stall.
  wire choose = !home.put_selected_q && w_valid[stages];
  wire accept = w_valid[stages] && home_w_ready;
  for (genvar s = 0; s < 2; s++) begin : gen_slot
    wire store = accept && w[stages].put_id == 1'(s);
    coh_w_t stored;
    assign stored = home.put_q[s];
    localparam logic [5:0] Tid = 6'(coherence_pkg::put_base(1, 1) + s);
    always_ff @(posedge i_clk)
      if (seen && !$past(rst)) begin
        if ($past(store)) begin
          p_put : assert (stored == $past(w[stages]));
        end else p_hold : assert ($stable(stored));
        if (home.ack_valid[2+s])
          p_ordinary :
          assert (home.ack_payload[2+s] ==
              {stored.hart, stored.put_id, stored.epoch, stored.addr, 1'b0, Tid, 1'b0});
        if ($past(home.run && home.wb_take_reply[0][s]))
          p_fill : assert (home.wb_data_q[0][256*s+:256] == $past(r[stages].data));
      end
  end

  // An absorbed R supplies the selected half and the cancellation key.
  // The engine and the fill recall have separate WA sources.
  coh_wa_t key;
  assign response = r[stages];
  assign key = {
    response.hart, response.put_id, response.put_epoch, response.addr, 1'b1, response.tid, 1'b0
  };
  wire cancel = r_valid[stages] && response.absorbed && !response.error;
  wire upper = home.gen_engine[0].service.upper;
  always_ff @(posedge i_clk)
    if (seen && !$past(rst)) begin
      if ($past(choose)) begin
        p_select : assert (home.put_selected_q && home.selected_put_q == $past(w[stages]));
      end else p_selected_hold : assert ($stable(home.selected_put_q));
      if ($past(cancel && home.engine_r_ready[0])) begin
        p_engine_ack : assert (home.gen_engine[0].service.ack_q == $past(key));
        if ($past(response.data_valid))
          p_image :
          assert (home.gen_engine[0].service.image_q[256*$past(
              upper
          )+:256] == $past(
              response.data
          ));
      end
      if ($past(cancel && home.fill_r_ready[0]))
        p_fill_ack : assert (home.fill_ack_q[0] == $past(key));
      if ($past(!home.ack_arbiter.selected_q && home.ack_arbiter.found)) begin
        p_issue : assert (home.ack_out == $past(home.ack_payload[home.ack_arbiter.pick]));
      end else p_ack_hold : assert ($stable(home.ack_out));
    end
endmodule
