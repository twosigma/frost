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
#define FROST_RVA23_PREEXEC_ERR_TAG 0x50524501u

struct preexec_error {
    uint32_t tag;
    int32_t err;
};

_Static_assert(sizeof(int) == 4, "execve errno packet width");
_Static_assert(sizeof(struct preexec_error) == 8, "pre-exec packet width");

static int write_all(int fd, const void *buf, size_t len)
{
    const unsigned char *p = buf;
    while (len) {
        ssize_t written = write(fd, p, len);
        if (written < 0 && errno == EINTR)
            continue;
        if (written <= 0)
            return -1;
        p += written;
        len -= (size_t) written;
    }
    return 0;
}

static void private_copy(const char *from, const char *to, char digest_out[65])
{
    int in = open(from, O_RDONLY), out = open(to, O_CREAT | O_WRONLY | O_EXCL, 0755);
    if (in < 0 || out < 0)
        exit(2);
    char buf[16384];
    ssize_t n;
    for (;;) {
        n = read(in, buf, sizeof(buf));
        if (n < 0 && errno == EINTR)
            continue;
        if (n < 0)
            exit(2);
        if (!n)
            break;
        if (write_all(out, buf, (size_t) n))
            exit(2);
    }
    if (close(in) || close(out))
        exit(2);
    char a[65], b[65];
    hash_file(from, a);
    hash_file(to, b);
    if (strcmp(a, b))
        exit(2);
    memcpy(digest_out, b, 65);
}

static int mark_cloexec(int fd)
{
    int flags = fcntl(fd, F_GETFD);
    return flags < 0 || fcntl(fd, F_SETFD, flags | FD_CLOEXEC) < 0 ? -1 : 0;
}

static int normalize_capture_fd(int fd)
{
    if (fd < 0 || mark_cloexec(fd))
        return -1;
    if (fd >= 3)
        return fd;
    /* Move stdio-range capture FDs to >= 3 so dup2 onto 1 and 2 cannot cross-alias. */
    return fcntl(fd, F_DUPFD_CLOEXEC, 3);
}

static int file_checked(const char *path)
{
    unsigned char data[16384];
    FILE *stream = fopen(path, "rb");
    if (!stream) {
        fputs("null", stdout);
        return 0;
    }
    size_t n = fread(data, 1, sizeof(data), stream);
    int bad = ferror(stream) || n == sizeof(data);
    if (fclose(stream) || bad)
        return -1;
    hex(data, n);
    return 0;
}

static void kill_and_reap(pid_t pid)
{
    if (pid > 0) {
        (void) kill(pid, SIGKILL);
        int st;
        while (waitpid(pid, &st, 0) < 0 && errno == EINTR)
            ;
    }
}

static int loader_child(const char *root, const char *binary, int expected, int musl)
{
    int err[2];
    FILE *diagnostic = tmpfile(), *payload_out = tmpfile();
    if (!diagnostic || !payload_out || pipe2(err, O_CLOEXEC))
        exit(2);
    int orig_diag_fd = fileno(diagnostic), orig_out_fd = fileno(payload_out);
    int diag_fd = normalize_capture_fd(orig_diag_fd);
    int out_fd = normalize_capture_fd(orig_out_fd);
    int err_write = err[1] >= 3 ? err[1] : fcntl(err[1], F_DUPFD_CLOEXEC, 3);
    if (diag_fd < 0 || out_fd < 0 || err_write < 0)
        exit(2);
    if (err_write != err[1] && close(err[1]))
        exit(2);
    char expected_line[256];
    int want_len = 0;
    if (expected == 2) {
        want_len = musl ? snprintf(expected_line,
                                   sizeof(expected_line),
                                   "Error loading shared library libstatefixture.so: "
                                   "No such file or directory (needed by %s)\n",
                                   binary)
                        : snprintf(expected_line,
                                   sizeof(expected_line),
                                   "%s: error while loading shared libraries: libstatefixture.so: "
                                   "cannot open shared object file: No such file or directory\n",
                                   binary);
        if (want_len <= 0 || (size_t) want_len >= sizeof(expected_line))
            exit(2);
    }
    char wanted[128], path[160];
    trace_set("tracing_on", "0");
    trace_set("current_tracer", "nop");
    trace_set("events/enable", "0");
    trace_set("events/sched/sched_process_exec/enable", "1");
    trace_set("trace", "\n");
    trace_set("tracing_on", "1");
    if (fflush(stdout))
        exit(2);
    int pid = fork();
    if (pid < 0)
        exit(2);
    if (!pid) {
        close(err[0]);
        /* All capture FDs are >= 3 and FD_CLOEXEC; dup2 clears FD_CLOEXEC on 1 and 2. */
        if (dup2(out_fd, STDOUT_FILENO) < 0 || chroot(root) != 0 || chdir("/") != 0 ||
            dup2(diag_fd, STDERR_FILENO) < 0) {
            struct preexec_error pkt = {FROST_RVA23_PREEXEC_ERR_TAG, errno};
            (void) write_all(err_write, &pkt, sizeof(pkt));
            _exit(126);
        }
        char *const env[] = {"LC_ALL=C", "LANG=C", "PATH=/bin:/usr/bin", NULL};
        alarm(30);
        execle(binary, binary, "loader", "stop", (char *) NULL, env);
        int why = errno;
        if (write_all(err_write, &why, sizeof(why)))
            _exit(126);
        _exit(127);
    }
    if (close(err_write)) {
        kill_and_reap(pid);
        exit(2);
    }
    if (diag_fd != orig_diag_fd)
        close(diag_fd);
    if (out_fd != orig_out_fd)
        close(out_fd);
    int status = 0, why = 0, stopped = 0;
    printf("{\"kind\":%d,\"pid\":%d,\"obs\":", expected, pid);
    for (int n = 0;; n++) {
        pid_t waited = waitpid(pid, &status, WUNTRACED | WNOHANG);
        if (waited < 0) {
            if (errno == EINTR)
                continue;
            kill_and_reap(pid);
            exit(2);
        }
        if (waited == pid) {
            if (!WIFSTOPPED(status))
                break;
            if (stopped || WSTOPSIG(status) != SIGSTOP) {
                kill_and_reap(pid);
                exit(2);
            }
            if (trace_set_checked("tracing_on", "0"))
                goto cleanup_stopped;
            stopped = 1;
            int plen = snprintf(path, sizeof(path), "/proc/%d/maps", pid);
            if (plen <= 0 || (size_t) plen >= sizeof(path))
                goto cleanup_stopped;
            fputs("{\"maps\":", stdout);
            if (file_checked(path) || libraries_checked(path))
                goto cleanup_stopped;
            plen = snprintf(path, sizeof(path), "/proc/%d/exe", pid);
            char exe_hash[65];
            if (plen <= 0 || (size_t) plen >= sizeof(path) || hash_file_checked(path, exe_hash))
                goto cleanup_stopped;
            printf(",\"exe\":\"%s\"}", exe_hash);
            if (kill(pid, SIGCONT))
                goto cleanup_stopped;
        }
        if (n >= 6000) {
            (void) kill(pid, SIGKILL);
            pid_t reaped;
            while ((reaped = waitpid(pid, &status, 0)) < 0 && errno == EINTR)
                ;
            if (reaped != pid)
                exit(2);
            break;
        }
        usleep(10000);
    }
    if (!stopped)
        fputs("null", stdout);
    trace_set("tracing_on", "0");
    unsigned char raw_err[16];
    ssize_t n = 0;
    while ((size_t) n < sizeof(raw_err)) {
        ssize_t got = read(err[0], raw_err + n, sizeof(raw_err) - (size_t) n);
        if (got < 0) {
            if (errno == EINTR)
                continue;
            exit(2);
        }
        if (!got)
            break;
        n += got;
    }
    close(err[0]);
    if (n == (ssize_t) sizeof(int)) {
        memcpy(&why, raw_err, sizeof(why));
    } else if (n == (ssize_t) sizeof(struct preexec_error)) {
        struct preexec_error pkt;
        memcpy(&pkt, raw_err, sizeof(pkt));
        why = pkt.tag == FROST_RVA23_PREEXEC_ERR_TAG ? pkt.err : -1;
    } else if (n > 0) {
        why = -1;
    }
    FILE *trace = fopen(TRACE "trace", "r");
    if (!trace)
        exit(2);
    int wlen = snprintf(wanted, sizeof(wanted), "filename=%s pid=%d ", binary, pid);
    if (wlen <= 0 || (size_t) wlen >= sizeof(wanted))
        exit(2);
    char line[1024];
    int events = 0;
    while (fgets(line, sizeof(line), trace))
        events += strstr(line, wanted) != NULL;
    fclose(trace);
    if (fseek(payload_out, 0, SEEK_END))
        exit(2);
    long payload_len = ftell(payload_out);
    if (payload_len < 0)
        exit(2);
    fclose(payload_out);
    if (fseek(diagnostic, 0, SEEK_END))
        exit(2);
    long diag_len = ftell(diagnostic);
    if (diag_len < 0)
        exit(2);
    int diag_ok = 0;
    if (expected != 2) {
        diag_ok = diag_len == 0;
    } else if (diag_len >= want_len) {
        char prefix[256];
        unsigned char last = 0;
        rewind(diagnostic);
        diag_ok = fread(prefix, 1, (size_t) want_len, diagnostic) == (size_t) want_len &&
                  !memcmp(prefix, expected_line, (size_t) want_len) &&
                  !fseek(diagnostic, -1, SEEK_END) && fread(&last, 1, 1, diagnostic) == 1 &&
                  last == '\n';
    }
    printf(",\"attempt\":[%d,%d,%d,%zd,%d,%d,", expected, pid, status, n, why, events);
    attachment(diagnostic);
    fclose(diagnostic);
    fputs("]}", stdout);
    return !WIFEXITED(status) || WEXITSTATUS(status) != (expected ? 127 : 0) ||
           n != (expected == 1 ? (ssize_t) sizeof(int) : 0) ||
           why != (expected == 1 ? ENOENT : 0) || events != (expected != 1) ||
           stopped != (expected == 0) || payload_len != 0 || !diag_ok;
cleanup_stopped:
    kill_and_reap(pid);
    exit(2);
}

static void root_file_entry(int first, const char *path, const char *hash)
{
    printf("%s[", first ? "" : ",");
    hex(path, strlen(path));
    printf(",\"%s\"]", hash);
}

static int loader_trials(unsigned i, const char *pie, int musl)
{
    char root[80], exe[128], twin[40], static_path[128], lib[160], fixture[128], loader[160];
    char ld_hash[65], libc_hash[65], fix_hash[65], pie_hash[65], twin_hash[65], restored[65];
    snprintf(root, sizeof(root), "/tmp/rva23-%u", i);
    if (mkdir(root, 0755))
        exit(2);
    snprintf(lib, sizeof(lib), "%s/lib", root);
    if (mkdir(lib, 0755))
        exit(2);
    const char *ld = musl ? "/lib/ld-musl-riscv64.so.1" : "/lib/ld-linux-riscv64-lp64d.so.1";
    snprintf(loader, sizeof(loader), "%s%s", root, ld);
    private_copy(ld, loader, ld_hash);
    if (!musl) {
        snprintf(lib, sizeof(lib), "%s/lib/libc.so.6", root);
        private_copy(!access("/lib/libc.so.6", R_OK) ? "/lib/libc.so.6"
                                                     : "/lib/riscv64-linux-gnu/libc.so.6",
                     lib,
                     libc_hash);
    }
    snprintf(fixture, sizeof(fixture), "%s/lib/libstatefixture.so", root);
    private_copy("libstatefixture.so", fixture, fix_hash);
    snprintf(exe, sizeof(exe), "%s/%s", root, pie);
    private_copy(pie, exe, pie_hash);
    cell_name(i - 1, twin);
    snprintf(static_path, sizeof(static_path), "%s/%s", root, twin);
    private_copy(twin, static_path, twin_hash);
    stamp("loader");
    printf("\"cell\":\"%s\",\"root\":", pie);
    hex(root, strlen(root));
    fputs(",\"root_files\":[", stdout);
    root_file_entry(1, ld, ld_hash);
    if (!musl)
        root_file_entry(0, "/lib/libc.so.6", libc_hash);
    root_file_entry(0, "/lib/libstatefixture.so", fix_hash);
    root_file_entry(0, exe + strlen(root), pie_hash);
    root_file_entry(0, static_path + strlen(root), twin_hash);
    fputs("],\"checks\":[", stdout);
    int failed = loader_child(root, exe + strlen(root), 0, musl);
    for (int kind = 1; kind <= 2; kind++) {
        const char *missing = kind == 1 ? loader : fixture;
        if (unlink(missing))
            exit(2);
        putchar(',');
        failed |= loader_child(root, exe + strlen(root), kind, musl);
        putchar(',');
        failed |= loader_child(root, static_path + strlen(root), 0, musl);
        private_copy(kind == 1 ? ld : "libstatefixture.so", missing, restored);
        if (strcmp(restored, kind == 1 ? ld_hash : fix_hash))
            exit(2);
        putchar(',');
        failed |= loader_child(root, exe + strlen(root), 0, musl);
    }
    puts("]}");
    return failed;
}
