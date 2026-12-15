#    Copyright 2026 Two Sigma Open Source, LLC
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

"""Common raw FMA operands for the vector lanes and scalar SoftFloat harness."""

import random
from itertools import product

RANDOM_SUBNORMAL_FMAS = 6000


def subnormal_fmas(width: int, seed: int) -> list[tuple[int, int, int, int]]:
    """Return (rm, a, b, c) with subnormal c and a product near min normal."""
    frac = {16: 10, 32: 23, 64: 52}[width]
    bias = (1 << (width - frac - 2)) - 1
    sign = 1 << (width - 1)

    # A least subnormal times 2**(frac + n) gives 2**n times min normal.
    # Cross the normal boundary, the binade with quarter-ulp addends, and
    # the next binade where even the guard bit can sit just above sticky.
    cases = []
    for n, sp, sc, c, rm in product((0, 2, 3), (0, sign), (0, sign), (1, 3), range(5)):
        cases.append((rm, sp | 1, (bias + frac + n) << frac, sc | c))

    rng = random.Random(seed)
    for _ in range(RANDOM_SUBNORMAL_FMAS):
        # Vary the number of leading zeros in the subnormal factor. Compensate
        # with b's exponent so |a*b| stays in [0.5, 8) times min normal.
        bit = rng.choice((0, rng.randrange(frac)))
        a = (1 << bit) | rng.getrandbits(bit)
        b = (bias + frac - bit + rng.randrange(-1, 3)) << frac
        if bit == 0:
            b |= rng.getrandbits(frac)
        if rng.getrandbits(1):
            a, b = b, a
        c = rng.choice((1, 3, rng.randrange(1, 1 << frac)))
        a |= rng.choice((0, sign))
        c |= rng.choice((0, sign))
        cases.append((rng.randrange(5), a, b, c))
    return cases
