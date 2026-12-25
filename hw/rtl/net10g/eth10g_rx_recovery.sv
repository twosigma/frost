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

// Hold the startup request low through twelve fresh round trips. This
// flushes an interrupted high even if RX stopped with its reply in flight.
// Only then refill the return chain and require a real low then high.
module eth10g_rx_recovery (
    input  logic i_tx_clk,
    input  logic i_tx_rst,
    input  logic i_rx_clk,
    input  logic i_rx_rst,
    input  logic i_down,
    input  logic i_progress,
    input  logic i_local_fault,
    input  logic i_remote_fault,
    output logic o_local_fault,
    output logic o_remote_fault
);
  logic [3:0] count_q;
  always_ff @(posedge i_tx_clk) begin
    if (i_tx_rst || i_down) count_q <= 0;
    else if (i_progress && count_q != 12) count_q <= count_q + 1'b1;
  end
  // Qualify both synchronous TX pipes and the fault mux on the same
  // edge. Registering this term would let one more MAC beat through.
  wire hold_low = i_tx_rst || i_down || count_q != 12;
  // Register RX fault levels before synchronization. TX resets to local fault.
  // The two bits are synchronized separately, so change only one per RX
  // clock. A change from one fault class to the other sets both bits for one
  // clock, which TX treats as a local fault, and never shows no fault.
  logic rx_local_fault_q, rx_remote_fault_q, local_fault_s;
  always_ff @(posedge i_rx_clk) begin
    if (i_rx_rst) begin
      rx_local_fault_q  <= 1'b1;
      rx_remote_fault_q <= rx_remote_fault_q && !rx_local_fault_q;
    end else begin
      rx_local_fault_q <= i_local_fault ||
          (rx_local_fault_q && i_remote_fault != rx_remote_fault_q);
      rx_remote_fault_q <= i_remote_fault ||
          (rx_remote_fault_q && i_local_fault && !rx_local_fault_q);
    end
  end
  cdc_sync #(
      .WIDTH(2),
      .RESET_VALUE(2'b01)
  ) fault_sync (
      .i_clk  (i_tx_clk),
      .i_rst  (hold_low),
      .i_async({rx_remote_fault_q, rx_local_fault_q}),
      .o_sync ({o_remote_fault, local_fault_s})
  );
  // Require a low then a high from RX. Reset the return synchronizer
  // high so its reset value cannot count as the low. Neither a cold 0
  // nor a 1 left over from an earlier run can qualify a stopped RX clock.
  logic tx_request_q, rx_reply, tx_reply;
  always_ff @(posedge i_tx_clk) begin
    if (hold_low) tx_request_q <= 1'b0;
    else if (!tx_reply) tx_request_q <= 1'b1;
  end
  cdc_sync startup_request (
      .i_clk  (i_rx_clk),
      .i_rst  (i_rx_rst),
      .i_async(tx_request_q),
      .o_sync (rx_reply)
  );
  // Give a fault sampled on the replying RX edge a head start into TX.
  cdc_sync #(
      .STAGES(3),
      .RESET_VALUE(1'b1)
  ) startup_reply (
      .i_clk  (i_tx_clk),
      .i_rst  (hold_low),
      .i_async(rx_reply),
      .o_sync (tx_reply)
  );
  assign o_local_fault = hold_low || local_fault_s || !tx_request_q || !tx_reply;

endmodule
