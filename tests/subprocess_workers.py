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

"""Worker slot limits for tests that launch independent subprocesses."""

import os

INNER_WORKERS_ENV = "FROST_FAST_PYTHON_INNER_WORKERS"


def environment_worker_count(name: str) -> int:
    """Read an optional ASCII decimal count, using zero for invalid settings."""
    value = os.environ.get(name, "").strip()
    if value.isascii() and value.isdecimal():
        try:
            return int(value)
        except ValueError:
            return 0
    return 0


def bounded_subprocess_workers(limit: int) -> int:
    """Use the slot allocation or CPU cap, with at least one worker."""
    slots = environment_worker_count(INNER_WORKERS_ENV)
    if slots:
        return max(1, min(limit, slots))
    cpus = os.cpu_count() or 1
    env_cores = environment_worker_count("NUMBER_OF_CPU_CORES")
    if env_cores:
        cpus = min(cpus, env_cores)
    return max(1, min(limit, cpus))
