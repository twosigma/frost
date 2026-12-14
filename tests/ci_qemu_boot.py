#    Copyright 2026 Two Sigma Open Source, LLC
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

"""Verify the console log of one QEMU Linux boot."""

import argparse
import re
from pathlib import Path

FAILURE = re.compile(rb"Kernel panic|FROST_[A-Z0-9_]+_FAIL", re.IGNORECASE)
HIGH_MEMORY = (
    "NODE_DATA above 4 GiB",
    rb"(?:\[[0-9. ]+\] )?NODE_DATA\(0\) allocated "
    rb"\[mem 0x1[0-9a-fA-F]{8,}-0x1[0-9a-fA-F]{8,}\]",
)
# The module loaders run from rcS. BusyBox then runs inittab's probes in
# order before starting getty.
BOOT_RECORDS = (
    ("FROST_NET10G_MODULE_PASS", rb"FROST_NET10G_MODULE_PASS [\w.+-]+"),
    ("FROST_MEMERR_MODULE_PASS", rb"FROST_MEMERR_MODULE_PASS [\w.+-]+"),
    ("FROST_SIGPROBE: starting", rb"FROST_SIGPROBE: starting"),
    *(
        (f"FROST_SIGPROBE v{v} ...: ok", rb"FROST_SIGPROBE v%d [\w-]+: ok" % v)
        for v in range(11)
    ),
    ("FROST_SIGPROBE: done", rb"FROST_SIGPROBE: done"),
    ("FROST_USERSPACE_STRESS_PASS", rb"FROST_USERSPACE_STRESS_PASS"),
    ("FROST_SUPM_PROBE_PASS", rb"FROST_SUPM_PROBE_PASS"),
    ("buildroot login:", rb"buildroot login:(?: .*)?"),
)


def verify_boot(log: Path, *, high_memory: bool) -> None:
    """Require ordered guest records and scan for failures through end of log."""
    records = iter((HIGH_MEMORY, *BOOT_RECORDS) if high_memory else BOOT_RECORDS)
    expected = next(records, None)
    with log.open("rb") as console:
        for number, raw in enumerate(console, 1):
            line = raw.strip(b"\r\n")
            if FAILURE.search(line):
                raise ValueError(f"line {number}: {line.decode(errors='replace')}")

            # Getty can leave the prompt unterminated or followed by QEMU's
            # timeout message on the same line. Guest verdicts end with LF.
            login = line.startswith(b"buildroot login:")
            if expected is not None:
                description, pattern = expected
                if (login or raw.endswith(b"\n")) and re.fullmatch(pattern, line):
                    expected = next(records, None)
                    continue
                if login:
                    raise ValueError(
                        f"line {number}: expected {description} before login"
                    )

            if line.startswith(b"FROST_SIGPROBE"):
                description = expected[0] if expected else "end of boot"
                raise ValueError(
                    f"line {number}: expected {description}, got {line.decode(errors='replace')}"
                )

    if expected is not None:
        raise ValueError(f"missing {expected[0]}")


def main() -> None:
    """Check one transcript and identify the log if verification fails."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--high-memory", action="store_true")
    args = parser.parse_args()
    try:
        verify_boot(args.log, high_memory=args.high_memory)
    except (OSError, ValueError) as error:
        raise SystemExit(f"{args.log}: {error}") from error


if __name__ == "__main__":
    main()
