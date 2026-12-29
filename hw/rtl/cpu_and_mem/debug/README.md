# Debug slice writer

See the [RTL overview](../../README.md#debug) for DMI capture, abstract
commands and resume acknowledgements.

`debug_slice_writer` drains the debug module's words and copies debugger
stores from the low BRAM data memory into instruction memory. The loader
owns every divided-clock edge with `i_instr_mem_en` asserted. There is no
ready signal back to the loader. It can leave the port continuously busy,
so progress is measured in free edges at the FIFO head.

If a required slice write still needs the programming port, a loader that
keeps `i_instr_mem_en` high can keep reset asserted indefinitely for a
pending first halt. The Debug Module has no timeout. Once the last write has
used the port, its completion can reach the module even while the loader
owns the port. During the hold, DMI remains responsive and reports the hart
unavailable.
Release it by freeing the programming port (`i_instr_mem_en` low for enough
divided-clock edges to finish publication), clearing `haltreq` with
`ndmreset` clear, or deactivating the module (`dmactive` clear).

| Request | Action on the first free edge | Completion of the programming write |
| --- | --- | --- |
| Debug module write | Write both memories | Same edge |
| Mirror | Address the data row | First free edge after the one-clock capture, at latest the third free edge including the read |

For a mirror starting at edge R, `MirrorRead` saves the selected half of
the synchronous data row at R + 1, even if the loader uses that edge.
`MirrorWrite` writes only the instruction copy and pops the FIFO once.
With no contention or a strictly alternating loader the write is at R + 2.
If the first write slot is busy, the writer holds its word until the first
opening. It never has to restart the read. Two free clocks in a row are
unnecessary.

The loader can change the same word between read and write. The writer
merges the enabled bytes on the capture edge and every stalled write edge.
It ignores changes to the other half of the row. This preserves later
loader bytes without using the data RAM's output after a write, which is
undefined on the ASIC. Ordinary data stores cannot be undone by a mirror
because the mirror never writes data memory.

The completion counter advances two divided-clock edges after the write
to cover the instruction memory pipeline. Its Gray code crosses back to
the request clock through two registers. The bounds above exclude that
delay, FIFO crossing, earlier requests and cancellation by reset.

`i_rst_div4` must release on a divided-clock edge. `i_rst` can last one
request clock if `i_rst_div4` is high when `i_rst` falls. The request side
then leaves reset first, so the completion count and FIFO read pointer from
before the reset can cross back to it. With `ASYNC_CPU_CLOCK=1`, `soc_top`
synchronizes the request side's reset, and the divided side can leave reset
first. In either order, `o_req_ready` and `o_all_done` stay low until two
request-clock edges have sampled both resets low, when both synchronizers
hold the cleared values.

The external programming interface on `platform_top` and `frost` can run
independently of debug traffic. The Xilinx board wrapper additionally
asserts image-load reset on a programming write. The `debug_fence_test`
bench uses the independent interface, holds the port busy during a JTAG
program-buffer patch, then alternates loader writes to a different row
with free slots. It checks both patched instructions after FENCE.I.
`debug_slice_writer` unit tests check the exact write, pop and completion
timing, byte updates to a held mirror and the restart after one-clock and
long resets.
