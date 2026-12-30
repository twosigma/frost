# Counted Zvk architecture tests in DDR

Enable `arch_zvk` in a regular manual CI run. Each of the three DDR rows
builds a traced vector simulator for its VLEN and runs all five disjoint
file shards. The scalar push matrix and the standalone 128-bit references stay
unchanged.

With the pinned `riscv-arch-test` submodule checked out, run any combination
of shards from the repository root. Use 128, 256 or 512 for `--vlen`.

```sh
./scripts/frost.py run bash -c '
  make -C tests clean &&
  python3 tests/test_arch_compliance.py --zvk-shard keys sha vx --vlen 256 --mem-config ddr'
```

| Shard | Files | What the runner checks |
| --- | ---: | --- |
| `bits` | 10 | Bit operations and carry-less multiply |
| `aes` | 8 | AES final and middle rounds in both .vs and .vv forms |
| `keys` | 5 | AES key schedules, round zero and GCM |
| `sha` | 6 | SHA-256 and SHA-512 compression and message schedules |
| `vx` | 3 | Scalar-operand AND-NOT and rotates |

Spike runs a separate RV64 build for every file and width. Both compilers and
Spike use the same vector ISA and length. A pass requires a fresh, successful
cocotb case, exact signature equality, the requested hardware length and the
ordered retirement PCs of the operations that fit at LMUL 1. At 128 the runner
also checks each available committed signature. Wider signatures are temporary.

| Per input | VLEN 128 | VLEN 256 | VLEN 512 |
| --- | ---: | ---: | ---: |
| AES, GCM and SHA-256 instructions / four-element groups | 11 / 11 | 12 / 13 | 14 / 20 |
| SHA-512 instructions / four-element groups | 0 / 0 | 11 / 11 | 12 / 13 |
| VX instructions | 21 | 25 | 28 |

The three SHA-512 files at 128 are **fill controls**. All four-element e64
groups exceed the register capacity. Each control must match its pin and
retire zero SHA instructions. At 256 and 512 the runner checks the positions
of all live result groups, including the extra group in the eight-element case.

Only the counted builds use local register corrections. The VX files keep
the scalar operands in x3 and x5 and move the data pointer and cached length
to x8 and x10. In the two SHA-256 compression files and all three SHA-512
files, `inst_8` loads the destination into v18 so it no longer aliases v16.
The five inputs without pins use live Spike references even at 128.

The `sha` shard also runs `zvk_sha_overlap.S` separately. Each original
overlap that fits must trap with cause 2 at the expected instruction. The
signature checks the faulting PC, instruction word, vector type and VL.
A failed build, timeout, skipped test or missing report fails the run.
