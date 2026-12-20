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

/* Each loader trial gets its own chroot on the guest tmpfs. No running
 * interpreter, global search directory or staged executable is replaced. */
static void private_copy(const char *from, const char *to)
{
    int in = open(from, O_RDONLY), out = open(to, O_CREAT | O_WRONLY | O_EXCL, 0755);
    if (in < 0 || out < 0)
        exit(2);
    char buf[16384];
    ssize_t n;
    while ((n = read(in, buf, sizeof(buf))) > 0)
        if (write(out, buf, n) != n)
            exit(2);
    if (n || close(in) || close(out))
        exit(2);
    char a[65], b[65];
    hash_file(from, a);
    hash_file(to, b);
    if (strcmp(a, b))
        exit(2);
}

static int loader_child(const char *root, const char *binary, int expected)
{
    int err[2];
    FILE *diagnostic = tmpfile();
    if (!diagnostic || pipe2(err, O_CLOEXEC))
        exit(2);
    trace_set("tracing_on", "0");
    trace_set("current_tracer", "nop");
    trace_set("events/enable", "0");
    trace_set("events/sched/sched_process_exec/enable", "1");
    trace_set("trace", "\n");
    trace_set("tracing_on", "1");
    int pid = fork();
    if (pid < 0)
        exit(2);
    if (!pid) {
        close(err[0]);
        if (dup2(fileno(diagnostic), 2) < 0 || chroot(root) || chdir("/"))
            _exit(126);
        alarm(30);
        execl(binary, binary, "loader", (char *) NULL);
        int why = errno;
        if (write(err[1], &why, sizeof(why)) != sizeof(why))
            _exit(126);
        _exit(127);
    }
    close(err[1]);
    int status, why = 0;
    if (waitpid(pid, &status, 0) != pid)
        exit(2);
    trace_set("tracing_on", "0");
    ssize_t n = read(err[0], &why, sizeof(why));
    close(err[0]);
    FILE *trace = fopen(TRACE "trace", "r");
    if (!trace)
        exit(2);
    char line[1024], wanted[128];
    snprintf(wanted, sizeof(wanted), "filename=%s pid=%d ", binary, pid);
    int events = 0;
    while (fgets(line, sizeof(line), trace))
        events += strstr(line, wanted) != NULL;
    fclose(trace);
    printf("[%d,%d,%d,%zd,%d,%d,", expected, pid, status, n, why, events);
    attachment(diagnostic);
    fclose(diagnostic);
    putchar(']');
    return !WIFEXITED(status) || WEXITSTATUS(status) != (expected ? 127 : 0) ||
           n != (expected == 1 ? (ssize_t) sizeof(int) : 0) ||
           why != (expected == 1 ? ENOENT : 0) || events != (expected != 1);
}

static int loader_trials(unsigned i, const char *pie, int musl)
{
    char root[80], exe[128], twin[40], static_path[128], lib[160], fixture[128], loader[160];
    snprintf(root, sizeof(root), "/tmp/rva23-%u", i);
    if (mkdir(root, 0755))
        exit(2);
    snprintf(lib, sizeof(lib), "%s/lib", root);
    if (mkdir(lib, 0755))
        exit(2);
    const char *ld = musl ? "/lib/ld-musl-riscv64.so.1" : "/lib/ld-linux-riscv64-lp64d.so.1";
    snprintf(loader, sizeof(loader), "%s%s", root, ld);
    private_copy(ld, loader);
    if (!musl) {
        snprintf(lib, sizeof(lib), "%s/lib/libc.so.6", root);
        private_copy(!access("/lib/libc.so.6", R_OK) ? "/lib/libc.so.6"
                                                     : "/lib/riscv64-linux-gnu/libc.so.6",
                     lib);
    }
    snprintf(fixture, sizeof(fixture), "%s/lib/libstatefixture.so", root);
    private_copy("libstatefixture.so", fixture);
    snprintf(exe, sizeof(exe), "%s/%s", root, pie);
    private_copy(pie, exe);
    cell_name(i - 1, twin);
    snprintf(static_path, sizeof(static_path), "%s/%s", root, twin);
    private_copy(twin, static_path);
    stamp("loader");
    printf("\"cell\":\"%s\",\"attempts\":[", pie);
    int failed = loader_child(root, exe + strlen(root), 0);
    for (int kind = 1; kind <= 2; kind++) {
        const char *missing = kind == 1 ? loader : fixture;
        if (unlink(missing))
            exit(2);
        putchar(',');
        failed |= loader_child(root, exe + strlen(root), kind);
        putchar(',');
        failed |= loader_child(root, static_path + strlen(root), 0);
        private_copy(kind == 1 ? ld : "libstatefixture.so", missing);
        putchar(',');
        failed |= loader_child(root, exe + strlen(root), 0);
    }
    puts("]}");
    return failed;
}
