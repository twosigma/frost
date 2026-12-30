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

// Writes low-BRAM images over JTAG without reprogramming the FPGA. Images for
// the cached region go through the board's separate DDR JTAG master.
//
// The CPU and the loader share the BRAM. The first offered write puts the CPU
// in reset, and a gate between the two AXI cores holds that write until the
// CPU clock domain has handed the BRAM over. A successful release command
// ends that reset. The loader must restart the image after an interrupted load.
//
// The CPU issues nothing new in reset, but bus writes it issued earlier still
// finish. A BRAM store can wait behind a DDR write for as long as the DDR
// withholds AWREADY or WREADY, so no fixed delay covers it. The handover
// therefore needs the CPU in reset and no DDR write address or data waiting,
// both for DRAIN_CYCLES CPU clocks in a row. Everything else on the way to the
// BRAM finishes within that time. With RVY the handover also waits for all
// CPU AXI responses, so no earlier write can overtake a DDR image load.
//
// The bridge, the BRAM controller and the programming port share the CPU/4
// clock. PG174 rates the bridge for clocks up to 200 MHz; the CPU clock is
// faster. The board reset can assert while CPU/4 is stopped. It clears the
// loader reset, the gate and unsampled memory strobes without a clock edge,
// so an unsampled write interrupted by the stop cannot reach the BRAM when
// the clock returns. A strobe already sampled before the stop can still
// finish updating the latched instruction copy on the first returning CPU/4
// edge while the image-load hold remains asserted.
module xilinx_bram_loader #(
    parameter int unsigned DRAIN_CYCLES = 1024
) (
    input  logic i_clk,                // CPU clock
    input  logic i_clk_div4,
    input  logic i_rst_n,              // Active-low board reset, asserted asynchronously
    input  logic i_core_rst,           // SoC reset, registered on the CPU clock
    input  logic i_ddr_write_waiting,  // Pending DDR write, or any undrained AXI request with RVY
`ifdef FROST_RVY
    input  logic i_ddr_load_busy,
    output logic o_ddr_load_enable,
`endif

    // Active-low CPU resets: the startup delay and the image load
    output logic o_programming_rst_n,
    output logic o_image_load_rst_n,

    // BRAM programming port
    output logic        o_mem_en,
    output logic [ 3:0] o_mem_we,
    output logic [17:0] o_mem_addr,
    output logic [31:0] o_mem_wrdata
);
  // AXI4-Lite from the JTAG-to-AXI bridge. The write address and data
  // handshakes pass through the gate and have one set of names on each side.
  logic [31:0] axi_write_address;
  logic [ 2:0] axi_write_protection;
  logic        bridge_awvalid;
  logic        bridge_awready;
  logic [18:0] controller_awaddr;
  logic        controller_awvalid;
  logic        controller_awready;
  logic [31:0] axi_write_data;
  logic [ 3:0] axi_write_strobe;  // Byte-level write enables
  logic        bridge_wvalid;
  logic        bridge_wready;
  logic        controller_wvalid;
  logic        controller_wready;
  logic [ 1:0] axi_write_response;
  logic        axi_write_response_valid;
  logic        axi_write_response_ready;
  logic [31:0] axi_read_address;
  logic [ 2:0] axi_read_protection;
  logic        axi_read_address_valid;
  logic        axi_read_address_ready;
  logic [31:0] axi_read_data;
  logic [ 1:0] axi_read_response;
  logic        axi_read_data_valid;
  logic        axi_read_data_ready;

  // The controller's 512 KiB window is twice the memory. The lower half is the
  // image, and the upper half never reaches the memory. The bridge addresses
  // 4 GiB. Every address above the image selects the upper half, so none
  // aliases onto the memory.
  logic        controller_mem_en;
  logic [ 3:0] controller_mem_we;
  logic [18:0] controller_mem_addr;

  // On X3 the board reset combines CPU clock lock (GTY or MMCM) with DDR
  // readiness. Assert without a clock edge and release on the second one.
  /* verilator lint_off SYNCASYNCNET */
  (* ASYNC_REG = "TRUE" *)logic [ 1:0] rst_n_div4_sync = '0;
  /* verilator lint_on SYNCASYNCNET */
  always_ff @(posedge i_clk_div4 or negedge i_rst_n) begin
    if (!i_rst_n) rst_n_div4_sync <= '0;
    else rst_n_div4_sync <= {rst_n_div4_sync[0], 1'b1};
  end
  logic rst_n_div4;
  assign rst_n_div4 = rst_n_div4_sync[1];

  // Hold the loader and CPU in reset briefly after the board-level reset
  // releases so clocks are stable before any BRAM write or instruction fetch.
  // The two AXI cores sample this level as an ordinary synchronous reset.
  /* verilator lint_off SYNCASYNCNET */
  logic [15:0] programming_reset_counter = '0;
  logic        programming_reset_n = 1'b0;
  /* verilator lint_on SYNCASYNCNET */
  always_ff @(posedge i_clk_div4 or negedge rst_n_div4) begin
    if (!rst_n_div4) begin
      programming_reset_counter <= '0;
      programming_reset_n <= 1'b0;
    end else if (!programming_reset_n) begin
      programming_reset_counter <= programming_reset_counter + 1'b1;
      if (&programming_reset_counter) begin
        programming_reset_n <= 1'b1;
      end
    end
  end
  assign o_programming_rst_n = programming_reset_n;

  // A write is active from its first offer to its response. Until its first
  // clock in reset the bridge can still show an offer from before the reset.
  logic aw_taken_q = 1'b0;
  logic w_taken_q = 1'b0;
  logic write_offer;
  assign write_offer = bridge_awvalid || bridge_wvalid;
  logic write_active;
  assign write_active = programming_reset_n && (write_offer || aw_taken_q || w_taken_q);

  // Hold the CPU while JTAG writes the image. The first write offered starts
  // the hold, whatever its address and strobes. Only a write of LoadCompleteKey
  // with all four strobes to LoadCommandAddress, the window's last word, ends
  // it, and the loader sends that after the last image word. The hold's latest
  // completed write decides: any newer write half offered beside or after the
  // key cancels it. After a completed key sees an idle clock edge with no
  // write active, release_auth_q registers positive release authorization and
  // lifts the hold on the next clock if no new write has started. Reset clears
  // release_auth_q asynchronously, so skewed reset arrival across the gate and
  // activity paths cannot look like release permission if every clear and its
  // effect arrive within one CPU/4 clock. There is no timeout
  // and a board reset does not end the hold, so a load that stalls or fails
  // leaves the CPU in reset until a load completes a successful release,
  // or the FPGA is configured again. FPGA configuration starts without a hold,
  // so the built-in image runs without a loader. The address and key must match
  // fpga/load_software/file_to_bram.tcl.
  localparam logic [31:0] LoadCommandAddress = 32'h0007_FFFC;
  localparam logic [31:0] LoadCompleteKey = 32'h444F_4E45;  // "DONE"
  logic gate_open = 1'b0;
  logic image_load_reset_n = 1'b1;
  logic release_q = 1'b0;  // Completed key with no newer write offer
  logic release_auth_q = 1'b0;  // Registered positive release authorization
  always_ff @(posedge i_clk_div4) begin
    if (write_active) image_load_reset_n <= 1'b0;
    else if (release_auth_q) image_load_reset_n <= 1'b1;
  end
  assign o_image_load_rst_n = image_load_reset_n;
`ifdef FROST_RVY
  // Admit DDR addresses only after the CPU grants ownership. Close on
  // the key response, before the first edge that can authorize release.
  assign o_ddr_load_enable = gate_open && !image_load_reset_n && !release_q;
`endif

  // Hand the BRAM over once per hold. The loader asks on CPU/4 and the CPU
  // clock domain answers. The request drops with the hold, and the next one
  // waits until the previous grant has gone, so a grant is never reused.
  // CPU/4 comes from the CPU clock. All three crossings are timed.
  localparam int unsigned DrainBits = $clog2(DRAIN_CYCLES + 1);
  logic own_request = 1'b0, own_grant = 1'b0;
  logic own_request_s, own_grant_s, ddr_write_waiting_s;
  logic [DrainBits-1:0] quiet_count = '0;
  cdc_sync own_request_sync (
      .i_clk  (i_clk),
      .i_rst  (1'b0),
      .i_async(own_request),
      .o_sync (own_request_s)
  );
  cdc_sync own_grant_sync (
      .i_clk  (i_clk_div4),
      .i_rst  (1'b0),
      .i_async(own_grant),
      .o_sync (own_grant_s)
  );
  // The board can mask the DDR valids without a clock edge.
  cdc_sync ddr_write_waiting_sync (
      .i_clk  (i_clk),
      .i_rst  (1'b0),
      .i_async(i_ddr_write_waiting),
      .o_sync (ddr_write_waiting_s)
  );
  always_ff @(posedge i_clk) begin
    if (!own_request_s || !i_core_rst || ddr_write_waiting_s) begin
      quiet_count <= '0;
      own_grant   <= 1'b0;
    end else if (quiet_count != DrainBits'(DRAIN_CYCLES)) begin
      quiet_count <= quiet_count + 1'b1;
    end else begin
      own_grant <= 1'b1;
    end
  end

  // Pass one write at a time. The gate closes only between writes, so neither
  // AXI core sees an offer withdrawn. The accepted address and data show whether
  // a write is the release command, and an OKAY response puts it into effect. The
  // BRAM strobes cannot show it: a write without byte enables has none, and the
  // controller raises them before it accepts the write.
  logic aw_command_q = 1'b0, w_key_q = 1'b0;
  always_ff @(posedge i_clk_div4 or negedge programming_reset_n) begin
    if (!programming_reset_n) begin
      own_request    <= 1'b0;
      gate_open      <= 1'b0;
      aw_taken_q     <= 1'b0;
      w_taken_q      <= 1'b0;
      aw_command_q   <= 1'b0;
      w_key_q        <= 1'b0;
      release_q      <= 1'b0;
      release_auth_q <= 1'b0;
    end else begin
      own_request <= !image_load_reset_n && (own_request || !own_grant_s);
      gate_open <= !image_load_reset_n && own_request && own_grant_s &&
          (write_active || !release_q);
      release_auth_q <= !image_load_reset_n && release_q && !write_active && !release_auth_q;
`ifdef FROST_RVY
      // A DDR address can be accepted on the key response edge itself.
      // Keep the hold until the last accepted DDR response is consumed.
      if (i_ddr_load_busy) release_auth_q <= 1'b0;
`endif
      if (image_load_reset_n || write_offer) release_q <= 1'b0;
      if (axi_write_response_valid && axi_write_response_ready) begin
        aw_taken_q <= 1'b0;
        w_taken_q <= 1'b0;
        aw_command_q <= 1'b0;
        w_key_q <= 1'b0;
        release_q    <= !image_load_reset_n && aw_taken_q && w_taken_q &&
            (axi_write_response == 2'b00) &&
            aw_command_q && w_key_q && !write_offer;
      end else begin
        if (controller_awvalid && controller_awready) begin
          aw_taken_q   <= 1'b1;
          aw_command_q <= axi_write_address == LoadCommandAddress;
        end
        if (controller_wvalid && controller_wready) begin
          w_taken_q <= 1'b1;
          w_key_q   <= (&axi_write_strobe) && axi_write_data == LoadCompleteKey;
        end
      end
    end
  end
  assign controller_awaddr  = {|axi_write_address[31:18], axi_write_address[17:0]};
  assign controller_awvalid = bridge_awvalid && gate_open && !aw_taken_q;
  assign bridge_awready     = controller_awready && gate_open && !aw_taken_q;
  assign controller_wvalid  = bridge_wvalid && gate_open && !w_taken_q;
  assign bridge_wready      = controller_wready && gate_open && !w_taken_q;

  // Mask the port as well, because a strobe must not outlive the gate while the
  // clock is stopped. The window's upper half never reaches the memory.
  assign o_mem_en           = controller_mem_en && gate_open && !controller_mem_addr[18];
  assign o_mem_we           = controller_mem_we & {4{gate_open && !controller_mem_addr[18]}};
  assign o_mem_addr         = controller_mem_addr[17:0];

  // JTAG-to-AXI bridge IP: turns JTAG commands into AXI transactions.
  jtag_axi_0 jtag_to_axi_bridge (
      .aclk(i_clk_div4),
      .aresetn(programming_reset_n),
      // AXI master write address channel
      .m_axi_awaddr(axi_write_address),
      .m_axi_awprot(axi_write_protection),
      .m_axi_awvalid(bridge_awvalid),
      .m_axi_awready(bridge_awready),
      // AXI master write data channel
      .m_axi_wdata(axi_write_data),
      .m_axi_wstrb(axi_write_strobe),
      .m_axi_wvalid(bridge_wvalid),
      .m_axi_wready(bridge_wready),
      // AXI master write response channel
      .m_axi_bresp(axi_write_response),
      .m_axi_bvalid(axi_write_response_valid),
      .m_axi_bready(axi_write_response_ready),
      // AXI master read address channel
      .m_axi_araddr(axi_read_address),
      .m_axi_arprot(axi_read_protection),
      .m_axi_arvalid(axi_read_address_valid),
      .m_axi_arready(axi_read_address_ready),
      // AXI master read data channel
      .m_axi_rdata(axi_read_data),
      .m_axi_rresp(axi_read_response),
      .m_axi_rvalid(axi_read_data_valid),
      .m_axi_rready(axi_read_data_ready)
  );

  // The BRAM controller's slave addresses have the width of its BRAM address.
  localparam int unsigned BramCtrlAddrMsb = $bits(controller_mem_addr) - 1;

  // AXI-to-BRAM controller IP: turns AXI transactions into BRAM port accesses,
  // giving JTAG memory-mapped write access to instruction memory.
  axi_bram_ctrl_0 axi_to_bram_controller (
      .s_axi_aclk   (i_clk_div4),
      .s_axi_aresetn(programming_reset_n),
      // AXI slave write address channel
      .s_axi_awaddr (controller_awaddr),
      .s_axi_awprot (axi_write_protection),
      .s_axi_awvalid(controller_awvalid),
      .s_axi_awready(controller_awready),
      // AXI slave write data channel
      .s_axi_wdata  (axi_write_data),
      .s_axi_wstrb  (axi_write_strobe),
      .s_axi_wvalid (controller_wvalid),
      .s_axi_wready (controller_wready),
      // AXI slave write response channel
      .s_axi_bresp  (axi_write_response),
      .s_axi_bvalid (axi_write_response_valid),
      .s_axi_bready (axi_write_response_ready),
      // AXI slave read address channel
      .s_axi_araddr (axi_read_address[BramCtrlAddrMsb:0]),
      .s_axi_arprot (axi_read_protection),
      .s_axi_arvalid(axi_read_address_valid),
      .s_axi_arready(axi_read_address_ready),
      // AXI slave read data channel
      .s_axi_rdata  (axi_read_data),
      .s_axi_rresp  (axi_read_response),
      .s_axi_rvalid (axi_read_data_valid),
      .s_axi_rready (axi_read_data_ready),
      // BRAM port for instruction memory access
      .bram_clk_a   (  /*not connected*/),
      .bram_en_a    (controller_mem_en),
      .bram_we_a    (controller_mem_we),
      .bram_addr_a  (controller_mem_addr),
      .bram_wrdata_a(o_mem_wrdata),
      // TODO: support JTAG reads of instruction memory as well as writes.
      .bram_rddata_a('0)                                    // Reads return zero
  );

`ifndef SYNTHESIS
  // The CPU must be in reset whenever the loader writes its memory.
  always @(posedge i_clk_div4) begin
    if (o_mem_en && (|o_mem_we)) assert (i_core_rst);
  end
`endif
endmodule : xilinx_bram_loader
