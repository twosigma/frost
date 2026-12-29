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

/* Time complete calls using one untimed call to warm each implementation.
 * Use equal inputs and missing search targets to force full scans. */
typedef uintptr_t (*callback)(char *, char *, size_t);

static void *find_forward(char *p, size_t n)
{
    for (size_t i = 0; i < n; ++i)
        if (p[i] == 'x')
            return p + i;
    return NULL;
}

static void *find_reverse(char *p, size_t n)
{
    while (n)
        if (p[--n] == 'x')
            return p + n;
    return NULL;
}

#define CALL(name, expr)                                                                           \
    static uintptr_t name(char *a, char *b, size_t n)                                              \
    {                                                                                              \
        (void) b;                                                                                  \
        (void) n;                                                                                  \
        return (uintptr_t) (expr);                                                                 \
    }
#define COMPARE(name, ref, test)                                                                   \
    CALL(scalar_##name, ref)                                                                       \
    CALL(grouped_##name, test)

COMPARE(memcpy, memcpy(a, b, n), rvv_memcpy(a, b, n))
COMPARE(memset, memset(a, 'a', n), rvv_memset(a, 'a', n))
COMPARE(memmove, memmove(a, b, n), rvv_memmove(a, b, n))
COMPARE(memcmp, memcmp(a, b, n), rvv_memcmp(a, b, n))
COMPARE(strlen, strlen(a), rvv_strlen(a))
COMPARE(strnlen, strnlen(a, n), rvv_strnlen(a, n))
COMPARE(strcmp, strcmp(a, b), rvv_strcmp(a, b))
COMPARE(strncmp, strncmp(a, b, n), rvv_strncmp(a, b, n))
COMPARE(strchr, strchr(a, 'x'), rvv_strchr(a, 'x'))
COMPARE(memchr, find_forward(a, n), rvv_memchr(a, 'x', n))
COMPARE(memrchr, find_reverse(a, n), rvv_memrchr(a, 'x', n))
COMPARE(strstr, strstr(a, "xy"), rvv_strstr(a, "xy"))
#undef COMPARE
#undef CALL

#define PAIR(name) {#name, scalar_##name, grouped_##name}
static const struct {
    const char *name;
    callback reference;
    callback candidate;
} methods[] = {
    PAIR(memcpy),
    PAIR(memset),
    PAIR(memmove),
    PAIR(memcmp),
    PAIR(strlen),
    PAIR(strnlen),
    PAIR(strcmp),
    PAIR(strncmp),
    PAIR(strchr),
    PAIR(memchr),
    PAIR(memrchr),
    PAIR(strstr),
};
#undef PAIR

static inline uint64_t stamp(void)
{
    uint64_t c;
    __asm__ volatile("fence rw,rw\nrdcycle %0" : "=r"(c)::"memory");
    return c;
}

static __attribute__((noinline)) uint64_t
measure(callback f, char *a, char *b, size_t n, int writes, uintptr_t *result)
{
    f(a, b, n);
    if (writes)
        memset(a, 0x5a, n);
    uint64_t t = stamp();
    uintptr_t r = f(a, b, n);
    uint64_t elapsed = stamp() - t;
    *result = r;
    return elapsed;
}

static void time_calls(void)
{
    const size_t lengths[] = {4, 16, 64, 256, 1024};
    memset(buf1, 'a', sizeof buf1);
    memset(buf2, 'a', sizeof buf2);
    for (size_t offset = 0; offset <= 1; ++offset) {
        char *a = (char *) buf1 + 64 + offset;
        char *b = (char *) buf2 + 192;
        for (size_t i = 0; i < COUNT(lengths); ++i) {
            size_t n = lengths[i];
            a[n] = b[n] = 0;
            for (size_t j = 0; j < COUNT(methods); ++j) {
                uintptr_t left, right;
                int writes = j < 3;
                uint64_t sc = measure(methods[j].reference, a, b, n, writes, &left);
                uint64_t vc = measure(methods[j].candidate, a, b, n, writes, &right);
                VT_EQ(left, right, "timed return");
                if (writes)
                    VT_EQ(memcmp(a, b, n), 0, "timed transfer");
                vt_puts("LIB ");
                vt_puts(methods[j].name);
                vt_puts(" n=");
                vt_dec(n);
                vt_puts(" offset=");
                vt_dec(offset);
                vt_puts(" scalar=");
                vt_dec(sc);
                vt_puts(" rvv=");
                vt_dec(vc);
                vt_puts("\n");
            }
            a[n] = b[n] = 'a';
        }
    }
}
