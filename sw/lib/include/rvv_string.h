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

#ifndef FROST_RVV_STRING_H
#define FROST_RVV_STRING_H

#include <stddef.h>

/* Use after enabling vector state on RV64V with Zbb. Each call may
 * change vl, vtype and caller-saved vector registers. Use ordinary RAM
 * with 4 KiB or larger pages. Bounded calls never access bytes beyond n. */
void *rvv_memcpy(void *dst, const void *src, size_t n);
void *rvv_memmove(void *dst, const void *src, size_t n);
void *rvv_memset(void *dst, int c, size_t n);
int rvv_memcmp(const void *a, const void *b, size_t n);
void *rvv_memchr(const void *p, int c, size_t n);
void *rvv_memrchr(const void *p, int c, size_t n);
size_t rvv_strlen(const char *s);
size_t rvv_strnlen(const char *s, size_t n);
int rvv_strcmp(const char *a, const char *b);
int rvv_strncmp(const char *a, const char *b, size_t n);
char *rvv_strchr(const char *s, int c);
char *rvv_strstr(const char *s, const char *needle);

#endif
