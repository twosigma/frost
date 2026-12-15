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
  Valid/ready UART receiver (8N1 by default). Verifies the start bit and samples data
  LSB-first at each bit midpoint, then verifies the stop bit. A break delivers
  one zero byte tagged with o_break. A completed frame or break is dropped if
  the output still holds an unaccepted byte. Clear discards that pending byte
  while leaving serial reception running.
 */
module uart_rx #(
    parameter int unsigned DATA_WIDTH  = 8,
    parameter int unsigned CLK_FREQ_HZ = 322265625,
    parameter int unsigned BAUD_RATE   = 115200
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_clear,

    input logic i_uart,

    output logic [DATA_WIDTH-1:0] o_data,
    output logic                  o_break,
    output logic                  o_valid,
    input  logic                  i_ready
);

  localparam int unsigned ClockCyclesPerBit = CLK_FREQ_HZ / BAUD_RATE;
  localparam int unsigned PrescalerCounterWidth = 19;

  // Half-bit delay for sampling in the middle of each bit
  localparam int unsigned HalfBitCycles = ClockCyclesPerBit / 2;

  // One start bit, DATA_WIDTH data bits, no parity, one stop bit.
  localparam int unsigned FrameCycles = (DATA_WIDTH + 2) * ClockCyclesPerBit;
  localparam int unsigned LowCountWidth = $clog2(FrameCycles + 2);

  typedef enum logic [1:0] {
    STATE_IDLE      = 2'b00,  // Waiting for a low start bit
    STATE_START_BIT = 2'b01,  // Verifying start bit at mid-bit
    STATE_DATA_BITS = 2'b10,  // Receiving data bits (LSB first)
    STATE_STOP_BIT  = 2'b11   // Verifying stop bit
  } uart_state_t;

  uart_state_t current_state, next_state;

  // Two-stage synchronizer for i_uart, which is asynchronous to i_clk.
  (* ASYNC_REG = "TRUE" *)
  logic [1:0] uart_input_sync;
  logic uart_input_synchronized;
  always_ff @(posedge i_clk) begin
    uart_input_sync[0] <= i_uart;
    uart_input_sync[1] <= uart_input_sync[0];
  end
  assign uart_input_synchronized = uart_input_sync[1];

  // Count every synchronized low sample, including those between bit centers.
  // Only the first low can start a frame. The first sample beyond a full
  // frame signals a break, then saturation prevents a repeat until mark.
  logic [LowCountWidth-1:0] low_cycles;
  logic start_bit, break_detected;
  always_ff @(posedge i_clk) begin
    if (i_rst) low_cycles <= '0;
    else if (uart_input_synchronized) low_cycles <= '0;
    else if (!(&low_cycles)) low_cycles <= low_cycles + 1'b1;
  end
  assign start_bit = !uart_input_synchronized && low_cycles == 0;
  assign break_detected = !uart_input_synchronized && low_cycles == LowCountWidth'(FrameCycles);

  logic [DATA_WIDTH-1:0] data_shift_register;  // Holds data being received
  logic [DATA_WIDTH-1:0] data_output_register;  // Holds completed received data
  logic [PrescalerCounterWidth-1:0] baud_rate_prescaler_counter;
  logic [$clog2(DATA_WIDTH+1)-1:0] bits_remaining_counter;  // Remaining DATA_WIDTH bits
  logic output_valid_registered;
  logic good_stop, publish_frame;

  assign o_data = data_output_register;
  assign o_valid = output_valid_registered;
  assign good_stop = current_state == STATE_STOP_BIT && baud_rate_prescaler_counter == 0 &&
      uart_input_synchronized;
  assign publish_frame = (good_stop || break_detected) &&
      (!output_valid_registered || i_ready || i_clear);

  // FSM state.
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      current_state <= STATE_IDLE;
    end else begin
      current_state <= next_state;
    end
  end

  // FSM transitions.
  always_comb begin
    next_state = current_state;

    unique case (current_state)
      STATE_IDLE: begin
        if (start_bit) begin
          next_state = STATE_START_BIT;
        end
      end

      STATE_START_BIT: begin
        // At mid-bit, verify this is a real start bit (still low)
        if (baud_rate_prescaler_counter == 0) begin
          if (!uart_input_synchronized) begin
            next_state = STATE_DATA_BITS;
          end else begin
            // A high line at mid-bit is a false start.
            next_state = STATE_IDLE;
          end
        end
      end

      STATE_DATA_BITS: begin
        if (baud_rate_prescaler_counter == 0 && bits_remaining_counter == 1) begin
          next_state = STATE_STOP_BIT;
        end
      end

      STATE_STOP_BIT: begin
        if (baud_rate_prescaler_counter == 0) begin
          next_state = STATE_IDLE;
        end
      end

      default: next_state = STATE_IDLE;
    endcase
  end

  // Output-valid control register.
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      output_valid_registered <= 1'b0;
    end else if (publish_frame) begin
      output_valid_registered <= 1'b1;
    end else if (i_ready || i_clear) begin
      output_valid_registered <= 1'b0;
    end
  end

  // Datapath registers. The resettable state and output-valid controls gate
  // when these payload values are consumed, so these flops do not need reset.
  always_ff @(posedge i_clk) begin
    if (publish_frame) begin
      data_output_register <= break_detected ? '0 : data_shift_register;
      o_break <= break_detected;
    end

    unique case (current_state)
      STATE_IDLE: begin
        if (start_bit) begin
          // The start bit begins here. Wait half a bit period so the next
          // check lands at its midpoint.
          baud_rate_prescaler_counter <= PrescalerCounterWidth'(HalfBitCycles - 1);
          bits_remaining_counter <= ($clog2(DATA_WIDTH + 1))'(DATA_WIDTH);  // Frame width
          data_shift_register <= '0;
        end
      end

      STATE_START_BIT: begin
        if (baud_rate_prescaler_counter > 0) begin
          baud_rate_prescaler_counter <= baud_rate_prescaler_counter - 1;
        end else begin
          // Mid-bit of the start bit. A full bit period from here lands at the
          // midpoint of the first data bit.
          if (!uart_input_synchronized) begin
            baud_rate_prescaler_counter <= PrescalerCounterWidth'(ClockCyclesPerBit - 1);
          end
          // A high line is a false start. The FSM returns to IDLE, so the
          // counters need no update.
        end
      end

      STATE_DATA_BITS: begin
        if (baud_rate_prescaler_counter > 0) begin
          baud_rate_prescaler_counter <= baud_rate_prescaler_counter - 1;
        end else begin
          // Sample current bit at mid-bit, shift into MSB (LSB first
          // reception). The FSM leaves this state at the last bit's sample,
          // where bits_remaining_counter is 1, so the counter is never 0
          // here, and this reload also times the stop-bit check.
          data_shift_register <= {uart_input_synchronized, data_shift_register[DATA_WIDTH-1:1]};
          bits_remaining_counter <= bits_remaining_counter - 1;
          baud_rate_prescaler_counter <= PrescalerCounterWidth'(ClockCyclesPerBit - 1);
        end
      end

      STATE_STOP_BIT: begin
        // Discard a bad stop. The low counter keeps running in IDLE, so
        // this same low can qualify as a break but cannot start a frame.
        if (baud_rate_prescaler_counter > 0) begin
          baud_rate_prescaler_counter <= baud_rate_prescaler_counter - 1;
        end
      end

      default: begin
        baud_rate_prescaler_counter <= '0;
        bits_remaining_counter <= '0;
      end
    endcase
  end

endmodule : uart_rx
