/*
 *    Copyright 2026 John Goodacre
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
 * nic_pause_tx: the transmit half of IEEE 802.3x flow control, in the TX MAC clock domain,
 * between the TX FIFO and the transmit MAC.
 *
 * Honouring received pause. A pause event from the receive half (i_pause_ev, one cycle, with
 * i_pause_interval) loads a timer with pause_time quanta of 512 bit times: QTICKS = 8 words at
 * 10GBASE-R, 64 byte times on GMII (i_tick marks an enabled XGMII word or one GMII byte time).
 * The FIFO stops offering new frames immediately. The countdown waits for the transmission
 * already on the wire to finish, then counts enabled ticks, skipping gearbox gaps. A new
 * interval replaces the old one. Zero quanta or clearing i_rx_en releases the hold immediately.
 * The MAC also checks o_paused before launching buffered data. The o_t_pause tag
 * exempts locally generated PAUSE frames from this hold. If both banks
 * could remain full, leave the output stage available for those frames.
 *
 * Generating pause. i_want_pause (a level from the receive half) while i_tx_en is set sends one
 * pause request frame (pause_time = i_interval_cfg) and then repeats it every pause_time / 2 while the level
 * stays high, so the peer is held without gaps; when the level falls (or i_tx_en clears) after a
 * pause request, one release frame (pause_time 0) follows. Pause frames go out between frames, never inside
 * one. Nothing is sent without i_tx_en, except the release frame that ends a pause already sent.
 *
 * The MAC side is registered (a one-entry pipeline stage), so the multiplexing between FIFO and
 * pause frames stays out of the MAC's input timing.
 *
 * o_paused counts TX MAC clocks under the hold, including the wait for frame completion.
 * o_tx_pause_ev pulses when a pause frame's last beat is accepted.
 */
module nic_pause_tx #(
    // 1 = GMII (64 byte times per quantum), 0 = 10GBASE-R (8 words per quantum)
    parameter bit GMII_MODE = 1'b0
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_tick,
    input logic i_tx_busy,
    input logic i_tx_no_prefetch,

    input logic [47:0] i_mac,
    input logic        i_rx_en,
    input logic        i_tx_en,
    input logic [15:0] i_interval_cfg,
    input logic        i_want_pause,
    input logic        i_pause_ev,
    input logic [15:0] i_pause_interval,

    // TX FIFO side: {abort, csum[14:0], code[3:0], data[63:0]}.
    input  logic [83:0] i_f_word,
    input  logic        i_f_valid,
    output logic        o_f_ready,
    // MAC side.
    output logic [83:0] o_t_word,
    output logic        o_t_valid,
    output logic        o_t_pause,
    input  logic        i_t_ready,

    output logic o_paused,
    output logic o_tx_pause_ev
);
  localparam int unsigned QShift = GMII_MODE ? 6 : 3;
  localparam int unsigned TimerBits = 16 + QShift;

  // ---- received pause: the timer -----------------------------------------------------------
  logic [TimerBits-1:0] timer_q;
  logic paused, wait_end_q;
  assign paused   = (timer_q != '0);
  assign o_paused = paused;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      // The event mailbox resets with either MAC domain, so no event from before a TX-only
      // reset arrives after it.
      timer_q    <= '0;
      wait_end_q <= 1'b0;
    end else if (!i_rx_en) begin
      timer_q    <= '0;
      wait_end_q <= 1'b0;
    end else if (i_pause_ev) begin
      timer_q    <= TimerBits'(i_pause_interval) << QShift;
      // Check the outgoing word after this edge, including a simultaneous start.
      wait_end_q <= i_pause_interval != '0;
    end else if (paused && i_tick && !(wait_end_q && i_tx_busy)) begin
      // Later locally generated PAUSE frames do not extend a running timer.
      timer_q    <= timer_q - 1'b1;
      wait_end_q <= 1'b0;
    end
  end

  // ---- generated pause --------------------------------------------------------------------
  typedef enum logic [1:0] {
    G_IDLE,
    G_B0,
    G_B1,
    G_B2
  } gen_e;
  gen_e gen_q;
  logic pause_sent_q, kind_release_q;
  logic [TimerBits-2:0] refresh_q;
  logic [15:0] interval_q;
  logic f_at_start_q;

  // The configured pause interval arrives whole (a mailbox message from the core). A zero
  // interval keeps the previous one.
  always_ff @(posedge i_clk) begin
    if (i_rst) interval_q <= 16'hFFFF;
    else if (i_interval_cfg != '0) interval_q <= i_interval_cfg;
  end

  logic want, refresh_zero, pend_pause, pend_release, pending;
  assign want         = i_want_pause && i_tx_en;
  assign refresh_zero = (refresh_q == '0);
  assign pend_pause   = want && (!pause_sent_q || refresh_zero);
  assign pend_release = pause_sent_q && !want;
  assign pending      = pend_pause || pend_release;

  logic sel_gen, blk, up_ready, m_valid, out_valid_q;
  logic [$bits(o_t_word)-1:0] m_word, out_word_q;
  assign sel_gen   = (gen_q != G_IDLE);
  // A stalled first beat must never block a local PAUSE behind two held
  // data frames. Finish staging an already admitted packet as usual.
  assign blk       = f_at_start_q && (paused || pending || i_tx_no_prefetch);
  // The pipeline stage takes a beat when it is empty or the MAC takes its beat.
  assign up_ready  = !out_valid_q || i_t_ready;
  assign o_f_ready = !sel_gen && !blk && up_ready;

  logic [15:0] interval_sent;
  assign interval_sent = kind_release_q ? 16'h0 : interval_q;
  always_comb begin
    m_word  = i_f_word;
    m_valid = i_f_valid && !blk && !sel_gen;
    unique case (gen_q)
      G_B0: begin
        m_word  = {16'b0, 4'h7, i_mac[15:8], i_mac[7:0], 8'h01, 8'h00, 8'h00, 8'hC2, 8'h80, 8'h01};
        m_valid = 1'b1;
      end
      G_B1: begin
        m_word = {
          16'b0,
          4'h7,
          8'h01,
          8'h00,
          8'h08,
          8'h88,
          i_mac[47:40],
          i_mac[39:32],
          i_mac[31:24],
          i_mac[23:16]
        };
        m_valid = 1'b1;
      end
      G_B2: begin
        // Two bytes of pause_time, high byte first; the MAC pads the frame to 60 bytes.
        m_word  = {16'b0, 4'h9, 48'b0, interval_sent[7:0], interval_sent[15:8]};
        m_valid = 1'b1;
      end
      default: begin
      end
    endcase
    // The checksum request fields are don't-cares for a pause frame (its enable bit is 0), so
    // they bypass the multiplexer and stay off the MAC's checksum timing paths.
    m_word[82:69] = i_f_word[82:69];
  end

  assign o_t_valid = out_valid_q;
  assign o_t_word  = out_word_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      out_valid_q <= 1'b0;
      o_t_pause   <= 1'b0;
    end else if (up_ready) begin
      out_valid_q <= m_valid;
      out_word_q  <= m_word;
      o_t_pause   <= sel_gen;
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      gen_q          <= G_IDLE;
      pause_sent_q   <= 1'b0;
      kind_release_q <= 1'b0;
      refresh_q      <= '0;
      f_at_start_q   <= 1'b1;
      o_tx_pause_ev  <= 1'b0;
    end else begin
      o_tx_pause_ev <= 1'b0;
      if (refresh_q != '0 && i_tick) refresh_q <= refresh_q - 1'b1;
      if (i_f_valid && o_f_ready) f_at_start_q <= i_f_word[67];
      unique case (gen_q)
        G_IDLE: begin
          if (f_at_start_q && pending) begin
            kind_release_q <= pend_release && !pend_pause;
            gen_q          <= G_B0;
          end
        end
        G_B0:    if (up_ready) gen_q <= G_B1;
        G_B1:    if (up_ready) gen_q <= G_B2;
        G_B2: begin
          if (up_ready) begin
            gen_q         <= G_IDLE;
            o_tx_pause_ev <= 1'b1;
            if (kind_release_q) begin
              pause_sent_q <= 1'b0;
            end else begin
              pause_sent_q <= 1'b1;
              // Refresh at half the pause time
              refresh_q    <= (TimerBits - 1)'(interval_q) << (QShift - 1);
            end
          end
        end
        default: gen_q <= G_IDLE;
      endcase
    end
  end
endmodule : nic_pause_tx
