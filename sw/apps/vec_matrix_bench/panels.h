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

#ifndef MATRIX_PANELS_H
#define MATRIX_PANELS_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* Arguments are A, B, output, bytes per row before replication and
 * the two end pointers. A row block stores its eight output columns
 * contiguously, in column-major order. */
typedef void kernel(const void *, const void *, uint32_t *, size_t, const void *, const void *);

struct panel {
    const char *name;
    kernel *run;
    unsigned rows, stride, left, right;
    const uint8_t *warm, *cold;
    const uint32_t *expected;
    bool scalar_control;
};

extern const struct panel panels[];

#endif
