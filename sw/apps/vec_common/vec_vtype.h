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

#ifndef VEC_VTYPE_H
#define VEC_VTYPE_H

/* Expected CSR readback for base vector programs using the default formats.
 * A legal configuration reports the supported lambda for its element width.
 * An illegal configuration reads as vill alone. */
static inline unsigned long vt_expected_vtype(unsigned long type)
{
#if defined(FROST_VECTOR_ZVVM_STATE) && FROST_VECTOR_ZVVM_STATE
    if (!(type >> 63)) {
        unsigned long sew = (type >> 3) & 7;
        unsigned long lambda = sew == 0 ? 3 : sew == 1 ? 2 : 1;
        return type | (lambda << 60);
    }
#endif
    return type;
}

#endif
