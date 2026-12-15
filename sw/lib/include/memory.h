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

#ifndef MEMORY_H
#define MEMORY_H

#include <stddef.h>
#include <stdint.h>

typedef struct {
    char *const start;
    uint32_t pos;
    uint32_t capacity;
} arena_t;

/* Create a new arena on the heap. On failure, start is NULL and capacity is zero. */
arena_t arena_alloc(uint32_t size);
/* Release the arena. No-op on this bare-metal platform (see memory.c for details). */
void arena_release(arena_t *arena);

/* Allocate `size` bytes on arena. 16 byte aligned. Returns NULL if out of space. */
void *arena_push(arena_t *arena, uint32_t size);
/* Allocate `size` bytes on arena and zero the data. 16 byte aligned. */
void *arena_push_zero(arena_t *arena, uint32_t size);
/* Push to arena with `align` byte alignment of the returned pointer. Returns
 * NULL without changing the arena if `align` is not a nonzero power of two or
 * if the allocation does not fit. */
char *arena_push_align(arena_t *arena, uint32_t size, uint8_t align);

/* Pop `size` bytes from the end of an arena. */
void arena_pop(arena_t *arena, uint32_t size);
/* Empty the arena. Its memory is not zeroed. */
void arena_clear(arena_t *arena);

/* Allocate 16-byte-aligned storage. Zero-size, overflowing, and out-of-heap
 * requests return NULL. Individual blocks including metadata must fit in
 * uint32_t. Coalesced free extents can span the full RV64 heap. */
void *malloc(size_t size);
void free(void *ptr);

/* Allocate and zero an array of nmemb elements of `size` bytes each. */
void *calloc(size_t nmemb, size_t size);

/* Resize a previously malloc'd block, preserving its existing contents. */
void *realloc(void *ptr, size_t size);

#endif /* MEMORY_H */
