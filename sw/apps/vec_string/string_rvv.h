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

#ifndef STRING_RVV_H
#define STRING_RVV_H

#include <stddef.h>

void *memmove_rvv(void *dst, const void *src, size_t n);

/* First-byte exits precede vector configuration. Scans and comparisons use
 * callable bulk entries; the copy body is also available inline below. */
int memcmp_rvv_bulk(const void *a, const void *b, size_t n);
size_t strlen_rvv_bulk(const char *s);
char *strchr_rvv_bulk(const char *s, int c);
char *strcpy_rvv_bulk(char *dst, const char *src);

void *memcpy_rvv(void *dst, const void *src, size_t n);
void *memset_rvv(void *dst, int c, size_t n);

static inline __attribute__((always_inline)) int memcmp_rvv(const void *a, const void *b, size_t n)
{
    if (!n)
        return 0;
    int difference = *(const unsigned char *) a - *(const unsigned char *) b;
    __asm__ goto("beqz %0, %l[bulk]" : : "r"(difference) : "memory" : bulk);
    return difference;
bulk:
    return memcmp_rvv_bulk(a, b, n);
}

static inline __attribute__((always_inline)) size_t strlen_rvv(const char *s)
{
    size_t first = *(const unsigned char *) s;
    __asm__ goto("bnez %0, %l[bulk]" : : "r"(first) : "memory" : bulk);
    return 0;
bulk:
    return strlen_rvv_bulk(s);
}

static inline __attribute__((always_inline)) char *strchr_rvv(const char *s, int c)
{
    /* Keep a first-byte hit on the fallthrough path; compare full registers. */
    unsigned long first = *(const unsigned char *) s;
    __asm__ goto("bne %0, %1, %l[bulk]"
                 :
                 : "r"(first), "r"((unsigned long) (unsigned char) c)
                 : "memory"
                 : bulk);
    return (char *) s;
bulk:
    return first ? strchr_rvv_bulk(s, (unsigned char) c) : NULL;
}

static inline __attribute__((always_inline)) char *strcpy_rvv(char *dst, const char *src)
{
    register unsigned long byte __asm__("a5") = *(const unsigned char *) src;
    *dst = (char) byte;
check:
    __asm__ goto("bnez %0, %l[bulk]" : : "r"(byte) : "memory" : bulk);
    return dst;
bulk:;
    register const char *in __asm__("a1") = src;
    register char *out __asm__("a0") = dst;
    register unsigned long terminal __asm__("a2");
    __asm__ volatile(
#define RVV_COPY_OP(...) #__VA_ARGS__ "\n\t"
#include "string_copy.inc"
#undef RVV_COPY_OP
        "sb a2, 0(a0)"
        : "+r"(in), "+r"(out), "=r"(terminal)
        :
        : "vl",
          "vtype",
          "t0",
          "t1",
          "t2",
          "v8",
          "v9",
          "v10",
          "v11",
          "v12",
          "v13",
          "v14",
          "v15",
          "v16",
          "memory");
    byte = terminal;
    goto check;
}

#endif
