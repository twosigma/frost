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

/* Low BRAM wire format, little endian. Lengths include the record header. */
#ifndef RVA23_RECORD_H
#define RVA23_RECORD_H
#include <stdint.h>

typedef unsigned long word;
struct header {
    uint32_t magic, version, suite, slice, count, bytes, failures, reserved;
};
struct record {
    uint32_t id, phase, length, ordinal;
    word data[];
};
struct frame {
    word x[32], cause, pc, tval, status, fcsr, vstart, vl, vtype, vcsr, vlenb;
};

#define SIGNATURE 0x1c000ul
#define LIMIT 0x24000ul
#define POISON 0xa5a5a5a5a5a5a5a5ul
#define U_ALIAS 0x100000000ul
#define WINDOW 0x40000000ul
#define ROOT 0x81000000ul
#define FRAME0 0x81100000ul
#define FRAME1 0x81109000ul
#define SPARE 0x81112000ul

extern volatile struct frame s_frame, m_frame;
extern char u_begin[], u_end[], s_vector[], m_vector[], return_m[];
extern void enter(word result, word block, word arg, word other, word pc, word supervisor);
extern const word probes[];
#endif
