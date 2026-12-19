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

// The two boards share the input buffer and the free-running divider.
// Termination and power settings have no digital effect.
module IBUFDS #(
    parameter string DIFF_TERM = "FALSE",
    parameter string IBUF_LOW_PWR = "TRUE"
) (
    input  logic I,
    IB,
    output logic O
);
  assign O = I;
endmodule

module IBUFDS_GTE4 #(
    parameter bit REFCLK_EN_TX_PATH = 0,
    parameter logic [1:0] REFCLK_HROW_CK_SEL = 0,
    parameter logic [1:0] REFCLK_ICNTL_RX = 0
) (
    input  logic I,
    IB,
    CEB,
    output logic O,
    ODIV2
);
  assign O = I && !CEB;
  assign ODIV2 = O;
endmodule

// The X3 reset tests drive the oscillator and lock indication separately.
module MMCME2_ADV #(
    parameter real CLKIN1_PERIOD = 0.0,
    parameter int DIVCLK_DIVIDE = 1,
    parameter real CLKFBOUT_MULT_F = 1.0,
    parameter real CLKOUT0_DIVIDE_F = 1.0
) (
    input  logic CLKIN1,
    CLKIN2,
    CLKINSEL,
    CLKFBIN,
    RST,
    PWRDWN,
    output logic CLKFBOUT,
    CLKOUT0,
    LOCKED
);
  logic oscillator, lock;
  assign CLKFBOUT = CLKIN1;
  assign CLKOUT0  = oscillator && !RST && !PWRDWN;
  assign LOCKED   = lock && !RST && !PWRDWN;
endmodule

// Only the non-inverted, always enabled 1, 2 and 4 configurations.
module BUFGCE_DIV #(
    parameter int unsigned BUFGCE_DIVIDE = 1,
    parameter bit IS_CE_INVERTED = 0,
    parameter bit IS_CLR_INVERTED = 0,
    parameter bit IS_I_INVERTED = 0
) (
    input  logic I,
    CE,
    CLR,
    output logic O
);
  initial begin
    assert (BUFGCE_DIVIDE inside {1, 2, 4});
    assert (!(IS_CE_INVERTED || IS_CLR_INVERTED || IS_I_INVERTED));
  end
  if (BUFGCE_DIVIDE == 1) begin : gen_main
    // Update both clock outputs together so their consumers sample the
    // same pre-edge values, including on a coincident rising edge.
    always @(posedge I or negedge I) O <= I && CE && !CLR;
  end else begin : gen_divide
    int unsigned phase = 0;
    always_ff @(posedge I or posedge CLR) begin
      if (CLR) begin
        phase <= 0;
        O <= 1'b0;
      end else if (CE) begin
        O <= phase < BUFGCE_DIVIDE / 2;
        phase <= (phase + 1) % BUFGCE_DIVIDE;
      end
    end
  end
endmodule
