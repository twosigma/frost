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

// Digital subset used by vcu118_clock. The buffered feedback must return
// four consecutive reference edges. Allow the output clocks to run during
// acquisition and stop the VCO after a missing edge. This does not predict
// analog startup, jitter or the device's lock detector latency.
module MMCME4_ADV #(
    parameter string BANDWIDTH = "OPTIMIZED",
    parameter real CLKIN1_PERIOD = 0.0,
    parameter int unsigned DIVCLK_DIVIDE = 1,
    parameter real CLKFBOUT_MULT_F = 1.0,
    parameter real CLKFBOUT_PHASE = 0.0,
    parameter real CLKOUT0_DIVIDE_F = 1.0,
    parameter real CLKOUT0_PHASE = 0.0,
    parameter real CLKOUT0_DUTY_CYCLE = 0.5,
    parameter int unsigned CLKOUT1_DIVIDE = 1,
    parameter real CLKOUT1_PHASE = 0.0,
    parameter real CLKOUT1_DUTY_CYCLE = 0.5,
    parameter string STARTUP_WAIT = "FALSE"
) (
    input  logic CLKIN1,
    CLKIN2,
    CLKINSEL,
    CLKFBIN,
    PWRDWN,
    RST,
    CDDCREQ,
    output logic CLKFBOUT,
    CLKFBOUTB,
    CLKOUT0,
    CLKOUT0B,
    CLKOUT1,
    CLKOUT1B,
    CLKOUT2,
    CLKOUT2B,
    CLKOUT3,
    CLKOUT3B,
    CLKOUT4,
    CLKOUT5,
    CLKOUT6,
    LOCKED,
    CDDCDONE
);
  localparam realtime HalfPeriod = CLKIN1_PERIOD * DIVCLK_DIVIDE / (2 * CLKFBOUT_MULT_F);
  localparam int unsigned Divide0 = int'(CLKOUT0_DIVIDE_F);
  localparam realtime Missing = 1.5 * CLKIN1_PERIOD;

  initial begin
    assert (CLKOUT0_DIVIDE_F == Divide0 && Divide0 > 0 && CLKOUT1_DIVIDE > 0);
    assert (CLKFBOUT_PHASE == 0 && CLKOUT0_PHASE == 0 && CLKOUT1_PHASE == 0);
    assert (CLKOUT0_DUTY_CYCLE == 0.5 && CLKOUT1_DUTY_CYCLE == 0.5);
  end

  wire reset = RST || PWRDWN;
  assign CLKFBOUT = CLKINSEL ? CLKIN1 : CLKIN2;
  realtime last_edge = 0;
  int unsigned qualified = 0;
  always @(posedge CLKFBIN or posedge reset) begin
    if (reset) qualified <= 0;
    else begin
      last_edge <= $realtime;
      if ($realtime - last_edge > Missing) qualified <= 1;
      else if (qualified < 4) qualified <= qualified + 1;
    end
  end

  // A common half-VCO tick keeps both dividers in phase, even for odd
  // integer divisors. The tick rounds to the simulator's picosecond grid.
  int unsigned phase0 = 0, phase1 = 0;
  bit running;
  always #(HalfPeriod) begin
    if (qualified == 0 || $realtime - last_edge > Missing) begin
      running <= 0;
      phase0  <= 0;
      phase1  <= 0;
      CLKOUT0 <= 0;
      CLKOUT1 <= 0;
    end else begin
      running <= 1;
      CLKOUT0 <= phase0 < Divide0;
      CLKOUT1 <= phase1 < CLKOUT1_DIVIDE;
      phase0  <= (phase0 + 1) % (2 * Divide0);
      phase1  <= (phase1 + 1) % (2 * CLKOUT1_DIVIDE);
    end
  end
  assign LOCKED = running && qualified == 4 && !reset;
endmodule

module BUFG (
    input  logic I,
    output logic O
);
  assign O = I;
endmodule
