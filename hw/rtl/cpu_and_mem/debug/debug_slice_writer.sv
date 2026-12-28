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
 * Writes the debug execution slice and mirrors debugger stores into the low
 * BRAM instruction copy. Requests cross from the core to the div4 programming
 * port through dc_fifo, which requires phase-locked clocks. The loader has
 * priority at that port. A mirror saves its read result so the read and
 * write can use isolated openings. A newer loader write to the same word
 * updates the saved bytes before the mirror reaches the instruction copy.
 *
 * Two request kinds:
 *   WRITE  {word address, data}: the word goes to both copies exactly like a
 *          loader write (the debug module's park / abstract / progbuf words).
 *   MIRROR {word address}: the data copy already holds the word (a store in
 *          Debug Mode landed it); read it back through the data copy's port
 *          A and write it into the instruction copy only. Port A samples a
 *          64-bit row, so soc_top keeps younger stores off port B until
 *          completion, even for writes to the sibling word. Selecting the
 *          addressed 32 bits of that row preserves the untouched bytes of
 *          partial stores such as a halfword c.ebreak breakpoint.
 *
 * A one-entry stage registers each accepted request before the FIFO, so the
 * FIFO's write port starts at flip-flops. Accepted requests increment the
 * core request counter; completed writes increment a div4 counter
 * synchronized back in Gray code. o_all_done compares them, so it also
 * covers a request waiting in the stage. Completion waits past
 * imem_predecode's port-A stage so the word is visible to fetch. soc_top
 * arbitrates requests: the debug module can wait, but a refused store snoop
 * becomes a sticky command error.
 *
 * Reset both sides together. i_rst can last one clock if i_rst_div4 is high
 * when i_rst falls and a div4 edge releases it. The core side then leaves
 * reset first, and the old completion count and FIFO read pointer can cross
 * back to it. The writer accepts no request and reports no completion until
 * two clocks after i_rst_div4 falls. By then both sides have reset and both
 * synchronizers hold the cleared values.
 */
module debug_slice_writer #(
    parameter int unsigned MEM_BYTE_ADDR_WIDTH = 18,
    parameter int unsigned DEPTH = 32
) (
    // Core domain
    input  logic                           i_clk,
    input  logic                           i_rst,
    input  logic                           i_req_valid,
    input  logic                           i_req_mirror,
    input  logic [MEM_BYTE_ADDR_WIDTH-1:2] i_req_word_addr,
    input  logic [                   31:0] i_req_data,
    output logic                           o_req_ready,
    output logic                           o_all_done,

    // div4 domain: the loader owns the port while i_port_busy is high.
    input logic i_clk_div4,
    input logic i_rst_div4,
    input logic i_port_busy,
    input logic [MEM_BYTE_ADDR_WIDTH-1:2] i_loader_word_addr,
    input logic [3:0] i_loader_we,
    input logic [31:0] i_loader_data,
    output logic [31:0] o_port_a_byte_addr,
    output logic [31:0] o_port_a_data,
    output logic o_imem_we,  // instruction copy word write
    output logic o_dmem_we,  // data copy word write (WRITE kind only)
    input logic [63:0] i_dmem_rd_data  // data copy port-A read data (dword row)
);

  localparam int unsigned WordAddrBits = MEM_BYTE_ADDR_WIDTH - 2;
  localparam int unsigned ReqBits = 1 + WordAddrBits + 32;
  // Keep the request/completion count difference below the wrap distance.
  // Allow DEPTH FIFO entries, one staged request, two writes awaiting
  // completion and up to two completion updates crossing the synchronizer.
  localparam int unsigned CountBits = 8;
  localparam logic [63:0] MaxOutstanding = 64'(DEPTH) + 64'd5;

  if (MaxOutstanding >= (64'd1 << CountBits)) begin : gen_invalid_depth
    // Vivado uses an initial block for parameter diagnostics. The generate
    // error is visible to lint and AST-only elaboration.
`ifdef FROST_VIVADO_SYNTH
    initial $fatal(1, "debug_slice_writer: DEPTH can make request and completion counts alias");
`else
    $error("debug_slice_writer: DEPTH can make request and completion counts alias");
`endif
  end

  // ---------------------------------------------------------------------------
  // Core domain: input stage, request FIFO push and request counter
  // ---------------------------------------------------------------------------
  // The stage takes a request while it is empty or its entry enters the FIFO
  // in the same cycle. Its payload loads whenever it can take one; only a
  // valid entry is pushed.
  logic fifo_ready;
  logic stage_valid_q;
  logic [ReqBits-1:0] stage_q;
  logic accept;
  // Hold off requests and completion until the core sees i_rst_div4 low.
  // The ASIC placement hook recognizes the _sync_q chain name.
  (* ASYNC_REG = "TRUE" *) logic [1:0] restart_sync_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) restart_sync_q <= 2'b11;
    else restart_sync_q <= {restart_sync_q[0], i_rst_div4};
  end
  // Requests come from the SoC bus, which i_rst does not cover.
  assign o_req_ready = !i_rst && !restart_sync_q[1] && (!stage_valid_q || fifo_ready);
  assign accept = i_req_valid && o_req_ready;
  always_ff @(posedge i_clk) begin
    if (i_rst) stage_valid_q <= 1'b0;
    else if (o_req_ready) stage_valid_q <= i_req_valid;
    if (o_req_ready) stage_q <= {i_req_mirror, i_req_word_addr, i_req_data};
  end

  logic [CountBits-1:0] req_count_q;
  if (1'b1) begin : gen_coherent_request_count
    coherent_debug_request_count #(
        .WIDTH(CountBits)
    ) counter (
        .i_clk,
        .i_rst,
        .i_valid(i_req_valid),
        .i_ready(o_req_ready),
        .o_count(req_count_q)
    );
  end

  logic [ReqBits-1:0] fifo_out;
  logic fifo_out_valid, fifo_pop;
  dc_fifo #(
      .DATA_WIDTH(ReqBits),
      .DEPTH(DEPTH)
  ) u_req_fifo (
      .i_clk        (i_clk),
      .i_rst        (i_rst),
      .i_write_clear(1'b0),
      .i_data       (stage_q),
      .i_valid      (stage_valid_q),
      .o_ready      (fifo_ready),
      .o_almost_full(),
      .o_empty      (),
      .o_clk        (i_clk_div4),
      .o_rst        (i_rst_div4),
      .i_read_clear (1'b0),
      .o_data       (fifo_out),
      .o_valid      (fifo_out_valid),
      .i_ready      (fifo_pop)
  );

  // ---------------------------------------------------------------------------
  // div4 domain: engine
  // ---------------------------------------------------------------------------
  logic req_mirror;
  logic [WordAddrBits-1:0] req_word_addr;
  logic [31:0] req_data;
  assign {req_mirror, req_word_addr, req_data} = fifo_out;

  typedef enum logic [1:0] {
    Idle,
    MirrorRead,  // capture the row addressed in Idle, even if the loader is back
    MirrorWrite  // write the saved word in the first available slot
  } state_e;
  state_e state_q;

  logic [31:0] req_byte_addr;
  assign req_byte_addr = 32'(req_word_addr) << 2;

  // The data RAM returns the row one edge after we present its address.
  // The loader can replace that row on the capture edge or any later edge.
  // Merge only its writes to this word. In particular, the RAM output after
  // a loader write need not be valid. State qualifies the unreset payload.
  logic [31:0] read_word, mirror_word_q;
  logic loader_hit;
  assign read_word  = req_word_addr[0] ? i_dmem_rd_data[63:32] : i_dmem_rd_data[31:0];
  assign loader_hit = i_port_busy && (i_loader_word_addr == req_word_addr);
  for (genvar lane = 0; lane < 4; lane++) begin : gen_mirror_byte
    always_ff @(posedge i_clk_div4) begin
      if (loader_hit && i_loader_we[lane]) mirror_word_q[lane*8+:8] <= i_loader_data[lane*8+:8];
      else if (state_q == MirrorRead) mirror_word_q[lane*8+:8] <= read_word[lane*8+:8];
    end
  end

  // WRITE takes one programming cycle. MIRROR presents the address in Idle,
  // saves the word in MirrorRead, then writes in MirrorWrite. The FIFO holds the
  // request until its programming write is issued; completion is tracked
  // separately, until the word is visible to fetch.
  logic write_fire;
  logic imem_write;
  always_comb begin
    fifo_pop = 1'b0;
    imem_write = 1'b0;
    o_dmem_we = 1'b0;
    o_port_a_byte_addr = req_byte_addr;
    o_port_a_data = req_data;
    unique case (state_q)
      Idle: begin
        if (fifo_out_valid && !i_port_busy) begin
          if (req_mirror) begin
            // Read the row for capture in MirrorRead.
          end else begin
            imem_write = 1'b1;
            o_dmem_we  = 1'b1;
            fifo_pop   = 1'b1;
          end
        end
      end
      MirrorRead: begin
        // Capture the registered row without using the port.
      end
      MirrorWrite: begin
        if (!i_port_busy) begin
          o_port_a_data = mirror_word_q;
          imem_write    = 1'b1;
          fifo_pop      = 1'b1;
        end
      end
      default: ;
    endcase
  end
  assign o_imem_we  = imem_write;
  assign write_fire = imem_write;

  always_ff @(posedge i_clk_div4) begin
    if (i_rst_div4) begin
      state_q <= Idle;
    end else begin
      unique case (state_q)
        Idle: if (fifo_out_valid && !i_port_busy && req_mirror) state_q <= MirrorRead;
        MirrorRead: state_q <= MirrorWrite;
        MirrorWrite: if (!i_port_busy) state_q <= Idle;
        default: state_q <= Idle;
      endcase
    end
  end

  // Delay completion two div4 edges after write_fire is sampled, past the
  // imem_predecode port-A stage. Synchronize the count back in Gray code.
  logic [1:0] write_delay_q;
  logic [CountBits-1:0] done_count_q;
  always_ff @(posedge i_clk_div4) begin
    if (i_rst_div4) begin
      write_delay_q <= 2'b00;
      done_count_q  <= '0;
    end else begin
      write_delay_q <= {write_delay_q[0], write_fire};
      if (write_delay_q[1]) done_count_q <= done_count_q + 1'b1;
    end
  end
  logic [CountBits-1:0] done_gray_div4;
  assign done_gray_div4 = done_count_q ^ (done_count_q >> 1);

  (* ASYNC_REG = "TRUE" *)logic [CountBits-1:0] done_gray_sync1;
  (* ASYNC_REG = "TRUE" *)logic [CountBits-1:0] done_gray_sync2;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      done_gray_sync1 <= '0;
      done_gray_sync2 <= '0;
    end else begin
      done_gray_sync1 <= done_gray_div4;
      done_gray_sync2 <= done_gray_sync1;
    end
  end
  logic [CountBits-1:0] done_count_core;
  always_comb begin
    done_count_core[CountBits-1] = done_gray_sync2[CountBits-1];
    for (int i = CountBits - 2; i >= 0; i--) begin
      done_count_core[i] = done_count_core[i+1] ^ done_gray_sync2[i];
    end
  end
  assign o_all_done = !restart_sync_q[1] && (req_count_q == done_count_core);

`ifndef SYNTHESIS
  // The comparison is unnecessary when the bound covers every count distance.
  localparam logic [CountBits-1:0] CountLimit = CountBits'(MaxOutstanding);
  logic div4_reset_seen_q = 1'b0;
  logic [1:0] div4_reset_seen_core_q = '0;
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk_div4) if (i_rst_div4) div4_reset_seen_q <= 1'b1;
  always_ff @(posedge i_clk) begin
    if (i_rst) reset_seen_q <= 1'b1;
    // Match the completion counter's synchronizer before comparing counts.
    div4_reset_seen_core_q <= {div4_reset_seen_core_q[0], div4_reset_seen_q};
    if (CountLimit != '1 && reset_seen_q && div4_reset_seen_core_q[1] && !i_rst && !i_rst_div4 &&
        ((req_count_q - done_count_core) > CountLimit)) begin
`ifdef FROST_SIM_ASSERTIONS
      assert (1'b0)
      else $error("debug_slice_writer: request/done counters diverged");
`else
      $error("debug_slice_writer: request/done counters diverged");
`endif
    end
  end
`endif

endmodule : debug_slice_writer
