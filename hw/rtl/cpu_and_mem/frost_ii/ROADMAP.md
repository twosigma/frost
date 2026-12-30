# FROST-II Roadmap

Nothing on this page is implemented. The sizes are starting points: a
performance model has to confirm each one before any RTL is written. See the
[README](README.md) for when work starts and how FROST-II fits into the
repository.

## Target design

The FROST column gives the default X3 build of the original core.

| Area | FROST | FROST-II |
|---|---|---|
| Instruction cache | 64 KiB, four-way | 64 KiB, eight-way, with parity |
| Fetch | 8 bytes per cycle | 64 bytes per cycle, with predecode data for each 16-bit parcel stored when a line fills |
| Decoded-instruction cache | None | 2,048 micro-operations, eight-way, eight read per cycle |
| Branch targets | 256-entry BTB and 1,024-entry backing BTB | 16K-entry, eight-way BTB |
| Branch direction | Four tagged tables with a bimodal fallback | Ten-table TAGE-SC-L |
| Indirect targets | Three tables of 256 entries | 4K-entry target cache |
| Return stack | 16 entries | 64 entries with checkpoints |
| Decode | Two instructions per cycle | Eight per cycle |
| Instruction fusion | None | `AUIPC` with `ADDI` or `JALR`, `LUI` with `ADDI`, and compare with branch |
| Rename, dispatch and commit | Two per cycle | Ten per cycle |
| Register storage | Values in the reorder buffer and architectural register files | Physical register files: 192 64-bit integer and 160 256-bit vector registers |
| Issue queues | 34 scalar entries in four reservation stations | 180 entries: 64 integer, 56 load and store, 60 vector and matrix |
| Reorder buffer | 32 entries | 448 entries in two banks |
| Integer units | Two ALUs and one multiply and divide unit | Six ALUs: two with branches and Zicfilp, two with single-cycle multiply, pipelined divide and Zba, Zbb and Zbs, two general with Zacas |
| Loads and stores | One scalar address per cycle | Four address units: three for loads and one for stores, with two load data paths and one store data path |
| Data cache | 128 KiB, four-way, 32-byte sectors, up to eight requests in flight | 64 KiB, eight-way, 64-byte blocks, 32 misses in flight |
| Vector and matrix | One 256-bit engine | Two 256-bit pipes, each for vector, floating-point and matrix work, with matrix results accumulated in `v0`–`v31` |
| Shared caches | 2 MiB, four-way L2 | 16-way, non-inclusive victim L2, and a system-level cache of 4 MiB per core, partitioned with Ssqosid, on a coherent mesh |
| TLBs | 16 instruction, 16 data, 2,048 second-level | 128 instruction, 128 data, 4,096 second-level (16-way) |
| Error protection | DDR ECC with error reporting | SECDED ECC on the L1D, L2, L3 and register files, parity on the L1I, BTB and decoded-instruction cache, and poison passed on with bad data |

For silicon, SRAM access and the wakeup and select loop of the issue queues
will need their own pipeline stages.

## Order of work

1. Confirm the sizes with a performance model and rank the changes by what they
   gain for the area they take.
2. Build a first version for the X3, three or four instructions wide, and
   measure how well it fits. Other boards follow if there is room.
3. Grow the design toward the table above. The full design is likely to outgrow
   the boards, so its last steps may run only in simulation until there is
   silicon.
