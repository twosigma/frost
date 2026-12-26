# Scalar divide and square root

The pipelined FP shim sends FDIV and FSQRT to [fp_div_unit](fp_div_unit.sv).
It accepts one request while idle and presents the NaN-boxed result and flags
for one cycle on completion. A kill discards the operation and returns the
unit to idle on the next edge. The standalone [fp_engine](fp_engine.sv)
has its own iterative arithmetic.

| Operation | Bits per step | Steps H / S / D | Normal cycles H / S / D |
| --- | ---: | --- | --- |
| FDIV | 4 | 4 / 7 / 14 | 9 / 12 / 19 |
| FSQRT | 3 | 4 / 8 / 18 | 8 / 12 / 22 |

These counts include the start sample and assume no early exit. FDIV builds
fifteen divisor multiples in SETUP. FSQRT seeds the leading one in UNPACK
for normal inputs. A subnormal operand adds NORM for division and both NORM
and SETUP for square root. Special cases take three cycles. A power-of-two
divisor takes five cycles and a power-of-four radicand takes four, plus
the same subnormal overhead.

Each root step appends six radicand bits to the remainder. For root prefix
`Q`, the seven parallel trials subtract `(16Q + k)k` for `k = 1..7`.
The largest fitting digit `d` gives the next prefix `8Q + d`, since the
cost is the difference between the squares of the two prefixes at the
same scale. If no digit fits, the step appends zero. These trials use
separate subtractors from division.

A zero remainder with no unread nonzero radicand bits allows an exact
exit. The unit shifts the prefix to the final alignment in one cycle.
The leading bit lands in column 55 for double or 27 for half and single.
Remaining low bits and the final remainder determine rounding and inexact
status. Division also accounts for bits shifted out of a subnormal result
and tests tininess after rounding.
