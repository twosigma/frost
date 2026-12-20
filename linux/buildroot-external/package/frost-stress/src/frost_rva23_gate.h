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


/* A private file descriptor survives the scalar exec. Only the observer
 * wakes the blocked worker, after arming the trace for that exact PID. */
#include <linux/futex.h>
#include <stddef.h>
#include <sys/mman.h>

struct first_gate {
    unsigned wait, previous;
    unsigned long ready, armed, wake, acquired;
    unsigned long before, returned, dumped, second;
};

static inline unsigned long time_sample(void)
{
    unsigned long ticks;
    __asm__ volatile("rdtime %0" : "=r"(ticks)::"memory");
    return ticks;
}

static inline struct first_gate *map_gate(int fd)
{
    return mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
}
