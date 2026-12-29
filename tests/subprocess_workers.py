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


def bounded_subprocess_workers(limit: int) -> int:
    """Bound parallel subprocesses by their slot allocation or checkout CPU cap."""
    raw = os.environ.get(INNER_WORKERS_ENV, "").strip()
    if raw.isdigit() and int(raw) >= 1:
        return min(limit, int(raw))
    cpus = os.cpu_count() or 1
    env_cores = os.environ.get("NUMBER_OF_CPU_CORES", "").strip()
    if env_cores.isdigit() and int(env_cores) >= 1:
        cpus = min(cpus, int(env_cores))
    return max(1, min(limit, cpus))
