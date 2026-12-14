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

  /* All dot products are positive. Binary64 encodings are ordered on this
     domain, so neither the reference nor the comparison needs target FP.
     Test the exponent explicitly even when built with -ffast-math. */
  static const uint64_t bounds[][2] = {
/* bounds */
  };
  if (m != 24 || n != 25 || p != 24 || R != 8 || sizeof(t) != sizeof(uint64_t) ||
      m * n != sizeof(bounds) / sizeof(bounds[0]))
    exit(1);
  for (size_t i = 0; i < m * n; ++i) {
    uint64_t bits;
    memcpy(&bits, &c[i], sizeof(bits));
    if (((bits >> 52) & 0x7ff) == 0x7ff || bits < bounds[i][0] || bits > bounds[i][1]) {
      printf("C%d: c[%lu] out of range\n", cid, i);
      exit(1);
    }
  }
