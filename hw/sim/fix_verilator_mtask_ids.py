#!/usr/bin/env python3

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

"""Shift Verilator's 0-based mtask IDs to 1-based in generated C++ sources.

Verilator 5.054 emits ``Verilated::mtaskId(0);`` inside ``*_mtask0`` functions
while ``VerilatedThreadMsgQueue::post()`` reserves ``mtaskId() == 0`` for code
running outside any mtask. Any ``VL_STOP_MT`` (such as an assertion failure),
``VL_FATAL_MT``, ``VL_FINISH_MT``, ``VL_WARN_MT``, or ``VL_PRINTF_MT`` inside
``*_mtask0`` therefore executes synchronously on the worker thread instead of
queueing for ``evalEnd()`` on the main thread. When ``fatalOnError`` is enabled
(Verilator's default, and what cocotb's harness uses), ``vl_stop()`` reaches
``vl_fatal()``, causing a Python GIL deadlock in ``Verilated::runExitCallbacks()``
under cocotb and a self-join ``std::system_error`` abort in
``VerilatedContext::threadPoolShutdown()`` under a plain C++ harness.
``hw/sim/native/main.cpp`` calls ``fatalOnError(false)`` so it is not exposed
to the ``vl_fatal()`` abort or deadlock; ``hw/sim/native/Makefile`` still runs
this pass so both multithreaded flows handle ``mtask0`` uniformly and remain
safe if that setting changes.

Shifting each 0-based execution graph's ``*_mtaskK`` IDs from ``K`` to
``K + 1`` restores the 1-based contract expected by the runtime while
preserving deterministic message ordering in ``VerilatedEvalMsgQueue`` and
leaving the post-graph ``Verilated::mtaskId(0);`` reset in ``runExecGraph_*``
untouched. Any ``Verilated::mtaskId(`` call outside a recognized ``*_mtaskK``
or ``runExecGraph_*`` function fails the build loudly so a Verilator upgrade
that changes generated function signatures cannot silently reintroduce the bug.
If Verilator already emits 1-based IDs (or the directory was already patched),
the pass is a no-op.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
import re
import sys

MTASK_FUNC_RE = re.compile(
    r"^(?:[A-Za-z0-9_]+\s+)*void\s+([A-Za-z0-9_]+?)_mtask(\d+)\s*\([^)]*\)\s*\{",
    re.MULTILINE,
)
EXEC_GRAPH_FUNC_RE = re.compile(
    r"^(?:[A-Za-z0-9_]+\s+)*void\s+[A-Za-z0-9_:]+runExecGraph_[A-Za-z0-9_]+\s*\([^)]*\)\s*\{",
    re.MULTILINE,
)
MTASK_ID_CALL_RE = re.compile(r"((?:::)?Verilated::mtaskId\()(\d+)(\);)")
ANY_MTASK_ID_RE = re.compile(r"(?:::)?Verilated::mtaskId\(")


@dataclass(frozen=True)
class MTaskCall:
    """One ``Verilated::mtaskId(...)`` call inside a generated mtask function."""

    path: Path
    graph: str
    mtask_index: int
    current_id: int
    prefix: str
    suffix: str
    start: int
    end: int


def fix_verilator_mtask_ids(directory: Path) -> tuple[int, int]:
    """Shift 0-based mtask IDs to 1-based under ``directory``.

    Returns ``(files_updated, mtasks_updated)``.
    """
    if not directory.is_dir():
        raise FileNotFoundError(
            f"Verilator build directory does not exist: {directory}"
        )

    file_texts: dict[Path, str] = {}
    graphs: dict[str, list[MTaskCall]] = defaultdict(list)

    for path in sorted(directory.glob("*.cpp")):
        text = path.read_text(encoding="utf-8")
        if "_mtask" not in text and "Verilated::mtaskId(" not in text:
            continue
        file_texts[path] = text
        accounted_starts: set[int] = set()
        for func_match in MTASK_FUNC_RE.finditer(text):
            graph = func_match.group(1)
            mtask_index = int(func_match.group(2))
            body_end = text.find("\n}", func_match.end())
            if body_end == -1:
                raise ValueError(
                    f"{path}: unterminated mtask function {graph}_mtask{mtask_index}"
                )
            calls = list(MTASK_ID_CALL_RE.finditer(text, func_match.end(), body_end))
            if len(calls) != 1:
                raise ValueError(
                    f"{path}: expected 1 Verilated::mtaskId call in "
                    f"{graph}_mtask{mtask_index}, found {len(calls)}"
                )
            call = calls[0]
            accounted_starts.add(call.start())
            graphs[graph].append(
                MTaskCall(
                    path=path,
                    graph=graph,
                    mtask_index=mtask_index,
                    current_id=int(call.group(2)),
                    prefix=call.group(1),
                    suffix=call.group(3),
                    start=call.start(),
                    end=call.end(),
                )
            )

        for graph_match in EXEC_GRAPH_FUNC_RE.finditer(text):
            body_end = text.find("\n}", graph_match.end())
            if body_end == -1:
                raise ValueError(
                    f"{path}: unterminated runExecGraph function at line "
                    f"{text.count(chr(10), 0, graph_match.start()) + 1}"
                )
            resets = list(MTASK_ID_CALL_RE.finditer(text, graph_match.end(), body_end))
            if len(resets) > 1:
                raise ValueError(
                    f"{path}: expected at most 1 Verilated::mtaskId(0) reset in "
                    f"runExecGraph function, found {len(resets)}"
                )
            if resets:
                reset = resets[0]
                if int(reset.group(2)) != 0 or text[reset.end() : body_end].strip():
                    raise ValueError(
                        f"{path}: expected trailing Verilated::mtaskId(0); reset in "
                        f"runExecGraph function at line "
                        f"{text.count(chr(10), 0, reset.start()) + 1}"
                    )
                accounted_starts.add(reset.start())

        for any_call in ANY_MTASK_ID_RE.finditer(text):
            if any_call.start() not in accounted_starts:
                line_no = text.count("\n", 0, any_call.start()) + 1
                raise ValueError(
                    f"{path}:{line_no}: unrecognized Verilated::mtaskId( call "
                    "outside recognized *_mtaskK or runExecGraph_* function"
                )

    updates_by_file: dict[Path, list[MTaskCall]] = defaultdict(list)
    for graph, calls in graphs.items():
        by_index: dict[int, MTaskCall] = {}
        for call in calls:
            if call.mtask_index in by_index:
                raise ValueError(
                    f"{call.path}: duplicate definition of {graph}_mtask{call.mtask_index}"
                )
            by_index[call.mtask_index] = call

        if 0 not in by_index:
            zero_calls = [call for call in calls if call.current_id == 0]
            if zero_calls:
                raise ValueError(
                    f"{zero_calls[0].path}: unexpected mtaskId(0) in "
                    f"{graph}_mtask{zero_calls[0].mtask_index} without {graph}_mtask0"
                )
            continue

        mtask0_id = by_index[0].current_id
        if mtask0_id == 0:
            for call in calls:
                if call.current_id != call.mtask_index:
                    raise ValueError(
                        f"{call.path}: expected Verilated::mtaskId({call.mtask_index}) "
                        f"in {graph}_mtask{call.mtask_index}, found {call.current_id}"
                    )
                updates_by_file[call.path].append(call)
        elif mtask0_id == 1:
            for call in calls:
                if call.current_id != call.mtask_index + 1:
                    raise ValueError(
                        f"{call.path}: expected 1-based Verilated::mtaskId({call.mtask_index + 1}) "
                        f"in {graph}_mtask{call.mtask_index}, found {call.current_id}"
                    )
        else:
            raise ValueError(
                f"{by_index[0].path}: unexpected Verilated::mtaskId({mtask0_id}) in {graph}_mtask0"
            )

    mtasks_updated = 0
    for path, file_updates in updates_by_file.items():
        text = file_texts[path]
        for call in sorted(file_updates, key=lambda item: item.start, reverse=True):
            replacement = f"{call.prefix}{call.mtask_index + 1}{call.suffix}"
            text = text[: call.start] + replacement + text[call.end :]
            mtasks_updated += 1
        path.write_text(text, encoding="utf-8")

    return len(updates_by_file), mtasks_updated


def main(argv: list[str] | None = None) -> int:
    """Fix Verilator mtask IDs in the directory passed on the command line."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print(
            "usage: fix_verilator_mtask_ids.py <verilator-mdir>",
            file=sys.stderr,
        )
        return 2
    fix_verilator_mtask_ids(Path(args[0]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
