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

// An external ROB offers a completed head of any class and keeps its identity
// until the serialization handshake ends. No response latency, load, drain,
// interrupt, hold or flush ordering is assumed.
module rob_serializer_formal (
    input logic i_clk,
    input logic i_reset,
    input logic i_flush_all,
    input logic i_flush_en,
    input logic i_commit_hold,
    input logic i_early_recovery_en,
    input logic i_interrupt_pending,
    input logic i_sq_committed_empty,
    input logic i_fence_i_sync_done,
    input logic i_csr_done,
    input logic i_mret_done,
    input logic i_trap_taken,
    input logic i_sfence_ops_ready,
    input logic i_ready,
    input logic i_fault,
    input logic [3:0] i_kind
);
  localparam logic [3:0] Wfi = 1, Fence = 2, FenceI = 3, Sfence = 4,
      Csr = 5, Translation = 6, Xret = 7, Amo = 8, Lr = 9;

  logic started, saved_fault, drained, acknowledged, translation_retired;
  logic wfi_wake_seen;
  logic [3:0] saved_kind;
  logic booted = 1'b0;
  always_ff @(posedge i_clk) booted <= 1'b1;
  wire rst_n = booted && !i_reset;
  wire ready = started || i_ready;
  wire fault = started ? saved_fault : i_fault;
  wire [3:0] kind = started ? saved_kind : i_kind;
  wire native_fence = kind == FenceI || kind == Sfence;
  wire csr = kind == Csr || kind == Translation;

  riscv_pkg::serial_state_e state;
  logic sync_req, window, fence_event, translation_event, stall, retire_stall;
  rob_serializer dut (
      .i_clk,
      .i_rst_n(rst_n),
      .i_flush_all,
      .i_flush_en,
      .i_commit_hold,
      .i_early_recovery_en,
      .i_interrupt_pending,
      .i_sq_committed_empty,
      .i_fence_i_sync_done,
      .i_csr_done,
      .i_mret_done,
      .i_trap_taken,
      .head_ready(ready),
      .head_exception(fault),
      .head_is_wfi(kind == Wfi),
      .head_is_csr(csr),
      .head_is_fence(kind == Fence),
      .head_is_fence_i(native_fence),
      .head_is_mret(kind == Xret),
      .head_is_amo(kind == Amo),
      .head_is_lr(kind == Lr),
      .head_is_sfence(kind == Sfence),
      .head_csr_may_change_translation(kind == Translation),
      .i_sfence_ops_ready,
      .o_serial_state(state),
      .o_fence_i_sync_req(sync_req),
      .o_sfence_window(window),
      .o_native_fence_commit_event(fence_event),
      .o_translation_csr_commit_event_q(translation_event),
      .o_commit_stall(stall),
      .o_commit_stall_for_retire(retire_stall)
  );

  // Score each outstanding obligation from accepted inputs alone. A drain
  // sampled when a native fence starts counts. Cache done before the request
  // and CSR done before execution do not. Translation requires a new drain
  // sample *after* the acknowledgement, even on an empty queue. An interrupt
  // seen during WFI ownership satisfies that head's wake obligation.
  wire  permit = !(i_flush_all || i_flush_en || i_commit_hold || i_early_recovery_en);
  wire  wfi_owned = started && !fault && kind == Wfi;
  wire  sync_due = started && !fault && native_fence && drained;
  wire  translation_due = started && !fault && kind == Translation && acknowledged;
  logic complete;
  always_comb begin
    case (kind)
      Wfi: complete = i_interrupt_pending || (wfi_owned && wfi_wake_seen);
      Fence: complete = i_sq_committed_empty;
      FenceI, Sfence: complete = sync_due && i_fence_i_sync_done;
      Csr: complete = started && i_csr_done;
      Translation: complete = translation_due && i_sq_committed_empty;
      Xret: complete = started && i_mret_done;
      default: complete = 1'b1;
    endcase
    if (fault) complete = 1'b0;
  end
  wire accept = !started && ready && permit && !complete &&
      (fault || kind != Sfence || i_sfence_ops_ready);
  wire expected_retire = ready && permit && complete;
  // This is the ROB consumer's qualification. The serializer itself has
  // no commit output. A partial flush blocks commit but can retain the head.
  wire retire = ready && !fault && permit && !retire_stall;

  // WFI, native fences and translation CSRs keep the head through a blocked
  // response. Plain FENCE, xRET and ordinary CSR can release on the response
  // and retry from IDLE if the head survives.
  wire release_owner = fault ? i_trap_taken :
      (complete && (permit || !(kind == Wfi || native_fence || kind == Translation)));
  always_ff @(posedge i_clk) begin
    if (!rst_n || i_flush_all) begin
      started <= 1'b0;
      drained <= 1'b0;
      acknowledged <= 1'b0;
      wfi_wake_seen <= 1'b0;
      translation_retired <= 1'b0;
    end else begin
      translation_retired <= expected_retire && kind == Translation;
      if (accept) begin
        saved_kind <= kind;
        saved_fault <= fault;
        started <= 1'b1;
        drained <= i_sq_committed_empty;
        acknowledged <= 1'b0;
        wfi_wake_seen <= 1'b0;
      end else if (started) begin
        started <= !release_owner;
        drained <= drained || i_sq_committed_empty;
        acknowledged <= acknowledged || i_csr_done;
        if (wfi_owned && i_interrupt_pending) wfi_wake_seen <= 1'b1;
      end
    end
  end

  wire idle = state == riscv_pkg::SERIAL_IDLE;
  wire waiting_wfi = state == riscv_pkg::SERIAL_WFI_WAIT;
  wire waiting_sq = state == riscv_pkg::SERIAL_WAIT_SQ;
  wire executing_csr = state == riscv_pkg::SERIAL_CSR_EXEC;
  always_ff @(posedge i_clk) begin
    if (rst_n) begin
      // A start consumes one eligible offer. No return to IDLE or second
      // execution phase is possible before its response or cancellation.
      assert (idle == !started);
      assert ((state == riscv_pkg::SERIAL_TRAP_WAIT) == (started && fault));
      assert (waiting_wfi == wfi_owned);
      assert ((state == riscv_pkg::SERIAL_MRET_EXEC) == (started && !fault && kind == Xret));
      assert (waiting_sq == (started && !fault && (kind == Fence || native_fence) && !drained));
      assert (executing_csr == (started && !fault && csr && !translation_due));
      assert ((state == riscv_pkg::SERIAL_CSR_TRANSLATION_DRAIN) == translation_due);
      assert ((state == riscv_pkg::SERIAL_FENCE_I_SYNC) == sync_due);

      assert (sync_req == sync_due);
      assert (window == (sync_due && kind == Sfence));
      assert (retire_stall == !complete);
      assert (stall == (!complete || ((sync_due || translation_due) && !permit)));
      assert (retire == expected_retire);
      assert (fence_event == (expected_retire && native_fence));
      assert (translation_event == translation_retired);
      if ($past(!rst_n || i_flush_all)) begin
        assert (idle && !sync_req && !window && !fence_event && !translation_event);
      end
      if ($past(rst_n && sync_req && !retire && !i_flush_all)) assert (sync_req);
      if ($past(rst_n && accept)) assert (!idle);

      cover (waiting_wfi && i_interrupt_pending && retire);
      cover (idle && ready && kind == Wfi && retire);
      c_wfi_retire_on_saved_wake :
      cover (idle && $past(
          rst_n && waiting_wfi && !i_interrupt_pending && retire
      ) && $past(
          rst_n && waiting_wfi && !i_interrupt_pending && !permit && !i_flush_all && !stall, 2
      ) && $past(
          rst_n && waiting_wfi && i_interrupt_pending && !permit && !i_flush_all && !wfi_wake_seen,
          3
      ));
      c_wfi_flush_discards_wake :
      cover (waiting_wfi && !i_interrupt_pending && permit && stall && retire_stall && $past(
          rst_n && idle && accept && !fault && kind == Wfi
      ) && $past(
          rst_n && waiting_wfi && !i_interrupt_pending && wfi_wake_seen && i_flush_all && !stall, 2
      ));
      cover (waiting_sq && kind == Fence && retire);
      cover (kind == FenceI && fence_event && $past(rst_n && waiting_sq));
      cover (window && fence_event && $past(
          rst_n && sync_req && i_commit_hold && i_fence_i_sync_done
      ));
      cover (kind == Sfence && waiting_sq && $past(
          rst_n && accept
      ) && $past(
          rst_n && idle && ready && kind == Sfence && !i_sfence_ops_ready && permit, 2
      ));
      cover (translation_event && $past(rst_n && translation_due && retire && !i_csr_done));
      cover (translation_due && !i_sq_committed_empty && !retire && !i_csr_done);
      cover (sync_req && i_flush_en && i_fence_i_sync_done && !retire && !fence_event);
      cover (idle && !ready && !i_flush_all && i_fence_i_sync_done && $past(
          rst_n && sync_req && i_fence_i_sync_done && i_flush_all && !i_flush_en &&
                   !i_commit_hold && !i_early_recovery_en && !retire && !fence_event
      ));
      cover (idle && !translation_event && $past(
          rst_n && translation_due && i_flush_all && i_sq_committed_empty
      ));
      cover (started && fault && kind == Sfence && !i_sfence_ops_ready && i_trap_taken);
      cover (executing_csr && kind == Csr && retire);
      cover (state == riscv_pkg::SERIAL_MRET_EXEC && retire);
    end
  end
endmodule
