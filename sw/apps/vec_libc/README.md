# Vector memory and string routines

The [header](../../lib/include/rvv_string.h) declares twelve explicit
`rvv_` entry points. Link [rvv_string.S](../../lib/src/rvv_string.S) as
assembly in an RV64V program with Zbb. The caller must have vector state
enabled and available. Calls may overwrite vector registers and change
`vl` and `vtype`. Ordinary programs can keep using the scalar
[string library](../../lib/src/string.c).

## Choosing a path

Keep scalar calls for short arguments: in native Verilator 5.054
cached-DDR weighted sweeps (VLEN 256/512, delays 40–56, 306 wins / 142
losses / 4 ties of 452 means), unbroken wins through the largest
tested size begin at 2B aligned for `strcmp` (64–256B unaligned), 8B
for `memchr`/`memmove`/`strncmp`/`strnlen`, 15B for `memcmp`, 21B for
`strlen`, 32B for `memrchr`, 64B for `memcpy`, 96B/128B (VLEN 256/512)
for `strchr`/`strstr`, and 320B for `memset`. Short unaligned
`strcmp`, `strchr` and `strstr` enter wide vector scans and can lose
by over 100 simulated cycles.

- `rvv_memcpy` and `rvv_memset` use unrolled word operations on aligned
  buffers. A copy with different source and destination byte offsets
  within a word can use byte vectors. With equal offsets, the copy can
  advance both pointers to word alignment together. An unaligned fill
  of 16 through 128 bytes fits in one m8 group.
- `rvv_memmove` works backwards when the destination begins inside a
  later part of the source. Each strip is loaded before it is stored.
- `rvv_strlen` tests aligned words with `orc.b` after an initial byte
  scan. At VLEN 512, `rvv_strnlen` checks the first aligned word
  before it switches to vector strips for large bounds. Both handle a
  short remainder a byte at a time.
- `rvv_memcmp`, `rvv_strcmp` and `rvv_strncmp` compare aligned words
  or scan byte vectors when either pointer is unaligned. A long
  bounded string comparison at VLEN 512 can also use vectors on
  aligned inputs. String comparisons stop at the first mismatch or NUL.
- `rvv_strchr` and `rvv_memchr` combine a short prefix check with a
  vector search for the first match. Only a string search stops at NUL.
  `rvv_memrchr` visits groups in reverse order and selects the greatest
  matching index. Its groups have at most 256 bytes so every index fits
  in an unsigned byte. `rvv_strstr` finds candidate starts with
  `rvv_strchr` and allows overlapping matches.

Use ordinary little-endian RAM. Scans can inspect bytes past a NUL
within the same accessible page. A word load is naturally aligned.
A vector scan stops at the next 4 KiB boundary of either input before
advancing. A bounded scan also respects the supplied length. The
transfer routines require valid source and destination ranges for the
complete transfer. Use `rvv_memmove` for overlapping copies.

## Checks and timing

Run the Spike cases from the repository root with

```sh
./scripts/frost.py run python3 -m pytest tests/test_vector_reference.py -k vec_libc
```

Spike exercises all pairs of byte offsets modulo 64, overlap distances
from 1 through 65, high bytes, embedded NULs, and both operand orders
next to an inaccessible page. It runs matching VLEN builds at 128, 256
and 512 bits and the 128-bit build on wider machines.

For the shorter boundary sweep and per-call cycle measurements, run

```sh
DDR_MODEL_LATENCY=46 \
FROST_VERILATOR_EXTRA_ARGS='-GVECTOR=1 -GVLEN=256 -GDDR_MODEL_LATENCY_JITTER=0 -GDDR_MODEL_REORDER=0' \
    ./scripts/frost.py native vec_libc --mem-config ddr --threads 4
```

Each `LIB` line gives the function, length, destination or first argument
offset and the two fenced cycle counts. The second buffer stays word
aligned. The timer warms each complete call once. Transfers use separate
buffers. Comparisons use equal inputs and searches miss. The scalar
reference comes from `string.c`, with simple byte searches for
`memchr` and `memrchr`. The results include dispatch and assume vector
state is already enabled. Short calls can take longer than the scalar
routines.
