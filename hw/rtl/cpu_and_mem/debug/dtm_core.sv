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

/*
 * RISC-V Debug Transport Module (Debug Spec 0.13.2 section 6.1).
 * dtmcs and dmi JTAG registers with a clock crossing to the core-side Debug
 * Module Interface. jtag_tap supplies the BSCAN-style signals in simulation
 * and portable synthesis. FPGA boards use BSCANE2: USER3 for dtmcs, USER4
 * for dmi. OpenOCD's `riscv set_ir` maps the DTM registers to the FPGA's
 * IDCODE and USER instructions.
 *
 * dtmcs reports version 1 (0.13), abits 7, idle 3 (Run-Test/Idle hint), and
 * sticky dmistat (0 none, 2 failed, 3 busy). Writing one to dmireset clears
 * sticky status. Writing one to dmihardreset also frees the transport
 * immediately. A completed write is not undone. Cancellation discards an
 * outstanding reply and withdraws a request waiting in the debug module.
 *
 * dmi: {address[6:0], data[31:0], op[1:0]}. Update-DR with op = read or write
 * starts a request unless the status is sticky or a request is still in
 * flight. A dmi capture or an attempted operation while a request is in
 * flight sets the sticky busy status (op = 3), the spec's rule for batched
 * scans. A failed response sets the sticky failed status (op = 2), replacing
 * a sticky busy, so dmireset's busy recovery can never hide a failure. The
 * sticky status lasts until dmireset, dmihardreset, or Test-Logic-Reset.
 * Capture-DR returns zero address and data after a hard reset until
 * a new reply is kept. Otherwise it reports the last request address
 * and last retained response. Status is sticky or 3 while busy, else 0.
 *
 * CDC: two-phase toggle handshakes through ASYNC_REG two-flop synchronizers.
 * The TCK domain writes the request payload together with its toggle and
 * holds it through response or cancellation. The core domain likewise
 * holds the response payload until the next request. Only a new request
 * moves the request toggle, so the core side never sees a request twice.
 * Cancellation has its own four-phase handshake. The core echoes the
 * synchronized cancel level and acknowledges the old toggle independently
 * of the DM. TCK waits for both before lowering cancel, then for its echo
 * to fall before reusing the payload. One new scan can wait locally while
 * this completes, even with the core clock stopped.
 * System reset and TRST_N leave the handshakes intact. Power-on reset
 * clears the toggles, synchronizers and handshake state to zero.
 * The core clock runs while power-on reset is held; TCK may be stopped, so
 * its reset asserts asynchronously and releases synchronized to TCK.
 * Either domain may release first. With TCK held, the request toggle stays
 * zero and the running core sees no request. With the core held, TCK can
 * launch one request and hold its payload until the core releases and
 * answers it. Thus release creates no phantom request and cannot strand a
 * busy transport. A stopped TCK holds reset until its clock resumes.
 * Payloads are stable before the receiving domain sees their toggle.
 * DMI section 6.1.5 specifies zero address and data on the first
 * capture. Reset just the payload fields that this capture can see.
 */
module dtm_core (
    // JTAG side (TCK domain, BSCAN-style bundle)
    input  logic i_tck,
    input  logic i_tck_power_on_rst,
    input  logic i_tlr,               // TAP in Test-Logic-Reset
    input  logic i_capture,           // TAP in Capture-DR
    input  logic i_shift,             // TAP in Shift-DR
    input  logic i_update,            // TAP in Update-DR
    input  logic i_sel_dtmcs,
    input  logic i_sel_dmi,
    input  logic i_tdi,
    output logic o_tdo_dtmcs,         // LSB of the dtmcs shift register
    output logic o_tdo_dmi,           // LSB of the dmi shift register

    // Core side: one DMI request at a time, answered by the debug module
    input  logic        i_clk,
    input  logic        i_power_on_rst,
    output logic        o_dmi_req_valid,   // one-cycle pulse
    output logic        o_dmi_cancel,      // discard any unanswered access
    output logic [ 1:0] o_dmi_req_op,      // 1 = read, 2 = write
    output logic [ 6:0] o_dmi_req_addr,
    output logic [31:0] o_dmi_req_data,
    input  logic        i_dmi_resp_valid,  // one-cycle pulse, in order
    input  logic [31:0] i_dmi_resp_data,
    input  logic [ 1:0] i_dmi_resp_op      // 0 = ok, 2 = failed
);

  localparam int unsigned Abits = 7;
  localparam int unsigned DmiWidth = Abits + 32 + 2;
  localparam logic [3:0] DtmVersion = 4'd1;
  localparam logic [2:0] DtmIdleHint = 3'd3;

  // ---------------------------------------------------------------------------
  // Declarations (both domains)
  // ---------------------------------------------------------------------------
  // TCK domain
  logic [        31:0] dtmcs_shift;
  logic [DmiWidth-1:0] dmi_shift;
`ifdef FROST_RANDOM_START
  localparam bit RandomStart = 1'b1;
`else
  localparam bit RandomStart = 1'b0;
`endif

  logic [1:0] sticky_q = RandomStart ? 'x : 2'd0;  // 0 none, 2 failed, 3 busy
  logic req_toggle_q = RandomStart ? 'x : 1'b0;
  logic [1:0] req_op_q = RandomStart ? 'x : 2'd0;
  // The clock constraints expect one register per address bit.
  (* dont_touch = "true" *) logic [Abits-1:0] req_addr_q = RandomStart ? 'x : '0;
  logic [31:0] req_data_q = RandomStart ? 'x : '0;
  (* ASYNC_REG = "TRUE" *) logic ack_sync1 = RandomStart ? 'x : 1'b0;
  (* ASYNC_REG = "TRUE" *) logic ack_sync2 = RandomStart ? 'x : 1'b0;
  logic ack_seen_q = RandomStart ? 'x : 1'b0;  // last ack consumed
  logic resp_arrived;
  // Mask the capture instead of clearing a request that the core
  // may still be sampling during cancellation.
  logic reset_payload_q = RandomStart ? 'x : 1'b0;
  logic [31:0] resp_data_tck = RandomStart ? 'x : '0;
  logic cancel_q = RandomStart ? 'x : 1'b0;
  (* ASYNC_REG = "TRUE" *) logic cancel_ack_sync1 = RandomStart ? 'x : 1'b0;
  (* ASYNC_REG = "TRUE" *) logic cancel_ack_sync2 = RandomStart ? 'x : 1'b0;
  logic queued_q = RandomStart ? 'x : 1'b0;
  logic [DmiWidth-1:0] queued_dmi_q;
  logic canceling, outstanding, new_request;
  logic hardreset;
  logic resp_keep;
  logic busy;
  logic [1:0] dmi_status;
  logic [31:0] dtmcs_value;
  // Core domain
  (* ASYNC_REG = "TRUE" *) logic req_sync1 = RandomStart ? 'x : 1'b0;
  (* ASYNC_REG = "TRUE" *) logic req_sync2 = RandomStart ? 'x : 1'b0;
  (* ASYNC_REG = "TRUE" *) logic cancel_sync1 = RandomStart ? 'x : 1'b0;
  (* ASYNC_REG = "TRUE" *) logic cancel_sync2 = RandomStart ? 'x : 1'b0;
  logic req_seen_q = RandomStart ? 'x : 1'b0;  // last request toggle serviced
  logic ack_toggle_q = RandomStart ? 'x : 1'b0;
  logic [31:0] resp_data_q = RandomStart ? 'x : '0;
  logic [1:0] resp_op_q = RandomStart ? 'x : 2'd0;

  // ---------------------------------------------------------------------------
  // TCK domain
  // ---------------------------------------------------------------------------
  always_ff @(posedge i_tck or posedge i_tck_power_on_rst) begin
    if (i_tck_power_on_rst) begin
      ack_sync1 <= 1'b0;
      ack_sync2 <= 1'b0;
      cancel_ack_sync1 <= 1'b0;
      cancel_ack_sync2 <= 1'b0;
    end else begin
      ack_sync1 <= ack_toggle_q;
      ack_sync2 <= ack_sync1;
      cancel_ack_sync1 <= cancel_sync2;
      cancel_ack_sync2 <= cancel_ack_sync1;
    end
  end
  // Clear busy when the response is latched, so Capture-DR with busy=0
  // sees the completed response.
  assign outstanding = (req_toggle_q != ack_seen_q);
  assign canceling = cancel_q || cancel_ack_sync2;
  assign busy = queued_q || (outstanding && !canceling);
  assign dmi_status = (sticky_q != 2'd0) ? sticky_q : (busy ? 2'd3 : 2'd0);
  // dmistat is the sticky status: a request merely in flight is not an error.
  // [17] dmihardreset / [16] dmireset read 0, [15] reserved.
  assign dtmcs_value = {14'b0, 3'b000, DtmIdleHint, sticky_q, 6'(Abits), DtmVersion};

  // The synchronized ack arrives after the payload is stable. An abandoned
  // request still completes the handshake, including on the hardreset edge,
  // but its response is discarded.
  assign resp_arrived = (ack_sync2 != ack_seen_q);
  assign hardreset = !i_tlr && i_sel_dtmcs && !i_capture && !i_shift && i_update && dtmcs_shift[17];
  assign resp_keep = resp_arrived && !canceling && !hardreset;
  assign new_request = !i_tlr && i_sel_dmi && !i_capture && !i_shift && i_update &&
      sticky_q == 2'd0 && (dmi_shift[1:0] == 2'd1 || dmi_shift[1:0] == 2'd2);
  always_ff @(posedge i_tck or posedge i_tck_power_on_rst) begin
    if (i_tck_power_on_rst) begin
      ack_seen_q <= 1'b0;
      reset_payload_q <= 1'b0;
      req_addr_q <= '0;
      req_toggle_q <= 1'b0;
      cancel_q <= 1'b0;
      queued_q <= 1'b0;
    end else begin
      if (resp_arrived) ack_seen_q <= ack_sync2;
      if (cancel_ack_sync2 && !outstanding) cancel_q <= 1'b0;
      if (resp_keep) reset_payload_q <= 1'b0;
      if (hardreset) begin
        reset_payload_q <= 1'b1;
        // Repeated hard resets can also discard a locally queued operation.
        queued_q <= 1'b0;
        if (outstanding && !resp_arrived) cancel_q <= 1'b1;
      end else if (!canceling && (queued_q || (new_request && !busy))) begin
        {req_addr_q, req_data_q, req_op_q} <= queued_q ? queued_dmi_q : dmi_shift;
        req_toggle_q <= ~req_toggle_q;
        queued_q <= 1'b0;
      end else if (new_request && !busy) begin
        queued_dmi_q <= dmi_shift;
        queued_q <= 1'b1;
      end
    end
  end
  always_ff @(posedge i_tck or posedge i_tck_power_on_rst) begin
    if (i_tck_power_on_rst) resp_data_tck <= '0;
    else if (resp_keep) resp_data_tck <= resp_data_q;
  end

  always_ff @(posedge i_tck or posedge i_tck_power_on_rst) begin
    if (i_tck_power_on_rst) begin
      sticky_q <= 2'd0;
    end else if (i_tlr) begin
      sticky_q <= 2'd0;
    end else begin
      // dtmcs
      if (i_sel_dtmcs) begin
        if (i_capture) dtmcs_shift <= dtmcs_value;
        else if (i_shift) dtmcs_shift <= {i_tdi, dtmcs_shift[31:1]};
        else if (i_update) begin
          if (dtmcs_shift[16] || dtmcs_shift[17]) sticky_q <= 2'd0;  // dmireset / dmihardreset
        end
      end
      // dmi
      if (i_sel_dmi) begin
        if (i_capture) begin
          dmi_shift <= {req_addr_q, resp_data_tck, dmi_status};
          if (busy && (sticky_q == 2'd0)) sticky_q <= 2'd3;
        end else if (i_shift) begin
          dmi_shift <= {i_tdi, dmi_shift[DmiWidth-1:1]};
        end else if (new_request && busy) begin
          sticky_q <= 2'd3;
        end
      end
      if (i_sel_dmi && i_capture && reset_payload_q) dmi_shift[DmiWidth-1:2] <= '0;
      // A failed response is sticky like busy, and outranks it. Placed last, it
      // also survives a dmireset on the same edge.
      if (resp_keep && (resp_op_q == 2'd2)) sticky_q <= 2'd2;
    end
  end

  assign o_tdo_dtmcs = dtmcs_shift[0];
  assign o_tdo_dmi   = dmi_shift[0];

  // ---------------------------------------------------------------------------
  // Core domain
  // ---------------------------------------------------------------------------
  always_ff @(posedge i_clk) begin
    if (i_power_on_rst) begin
      req_sync1 <= 1'b0;
      req_sync2 <= 1'b0;
      cancel_sync1 <= 1'b0;
      cancel_sync2 <= 1'b0;
    end else begin
      req_sync1 <= req_toggle_q;
      req_sync2 <= req_sync1;
      cancel_sync1 <= cancel_q;
      cancel_sync2 <= cancel_sync1;
    end
  end

  // One request pulse per toggle; the payload is stable by construction.
  assign o_dmi_cancel = cancel_sync2;
  assign o_dmi_req_valid = (req_sync2 != req_seen_q) && !o_dmi_cancel;
  assign o_dmi_req_op = req_op_q;
  assign o_dmi_req_addr = req_addr_q;
  assign o_dmi_req_data = req_data_q;

  always_ff @(posedge i_clk) begin
    if (i_power_on_rst) begin
      req_seen_q   <= 1'b0;
      ack_toggle_q <= 1'b0;
    end else if (o_dmi_cancel) begin
      // Drain even a request that reached the synchronizer during cancel.
      req_seen_q   <= req_sync2;
      ack_toggle_q <= req_sync2;
    end else begin
      if (o_dmi_req_valid) req_seen_q <= req_sync2;
      if (i_dmi_resp_valid) begin
        ack_toggle_q <= req_sync2;
        resp_data_q <= i_dmi_resp_data;
        resp_op_q   <= i_dmi_resp_op;
      end
    end
  end

`ifndef SYNTHESIS
  // Each request needs one response or cancellation before the next launch.
  logic dmi_outstanding_q = 1'b0;
  logic power_on_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) begin
    if (i_power_on_rst) begin
      power_on_reset_seen_q <= 1'b1;
      dmi_outstanding_q <= 1'b0;
    end else if (o_dmi_cancel) begin
      dmi_outstanding_q <= 1'b0;
    end else if (power_on_reset_seen_q) begin
      if (o_dmi_req_valid && dmi_outstanding_q && !i_dmi_resp_valid)
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("dtm_core: DMI request issued while one is outstanding");
      if (i_dmi_resp_valid && !dmi_outstanding_q && !o_dmi_req_valid)
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("dtm_core: DMI response without a request");
      if (o_dmi_req_valid) dmi_outstanding_q <= 1'b1;
      else if (i_dmi_resp_valid) dmi_outstanding_q <= 1'b0;
    end
  end
`endif

endmodule : dtm_core
