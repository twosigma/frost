# Building a vector image

Choose the number of floating-point lanes at synthesis with
`--vector-fp-lanes`. VLEN sets the number of bits in each vector register.
The lane count sets how many independent elements can start together on
operations such as floating-point multiply-add.

| Target | VLEN in bits | Default FP lanes | Choices |
| --- | --- | --- | --- |
| X3 | 256 | 4 | 2, 4 |
| VCU118 with `--vector` | 128 | 2 | 2 |
| VCU118 with `--vector` | 256 (default), 512 | 2 | 2, 4 |

For example, from the repository root on a host with Vivado installed, use
one of the following commands.

```sh
./fpga/build/build.py x3 --vector-fp-lanes 2
./fpga/build/build.py vcu118 --vector
./fpga/build/build.py vcu118 --vector --vlen 512 --vector-fp-lanes 4
```

Scalar builds reject the option. The synthesis record stores
`vector_fp_lanes` in `netlist_config.json` on X3 and
`vcu118_netlist_config.json` on VCU118. Image completion records and the
VCU118 image sidecar also carry this field. Zero means the vector unit is
absent. The programmer rejects invalid counts in the completion record
and any disagreement with the VCU118 sidecar. Older images without a
lane count remain usable.

Repeat a non-default lane count when resuming or forking X3. VCU118
inherits the recorded count on resume. A conflicting count or a netlist
from a schema without this field requires fresh synthesis. The loader and
device tree use the same vector ISA settings for either lane count.

After synthesis, vector builds check that the register file maps to simple
dual-port block RAM with port B in `READ_FIRST` mode, common clock domains
and the same non-inverted clock net on both ports. A read on the same edge
as a write to the same register returns the pre-write value.

Each hart needs one register file with two writer images and five copies
of each image. At VLEN 128, 256 and 512 the expected counts per hart are
20, 40 and 80 RAMB36E2 equivalents. Two RAMB18E2 cells count as one
RAMB36E2. Both boards build one hart. The check rejects missing banks
and any distributed RAM or UltraRAM mixed into the register file. Changing a
build Tcl script invalidates the stage records and requires restarting
from synthesis.

See [FP execution and area](../../docs/vector_fp_lanes.md) and the
[FPGA guide](../README.md) for the other hardware options and software
packaging rules.
