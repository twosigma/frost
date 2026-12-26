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

"""Check that a push marked [no-rtl] changes only documentation and host tests.

A push to main whose head commit message contains [no-rtl] runs beside the
other main runs instead of waiting behind them. This check fails the run if
the push changes anything else: RTL, formal files, benches, software, scripts,
fixtures, build files or workflows. Every file is protected unless a rule
below allows it.

GitHub keeps one waiting run per group, so a marked push can replace a marked
run that had not started. A push can also start no run at all, for example
because of a [skip ci] in a commit message, because a workflow made it with
the repository's own token, or because the workflow was disabled. The check
therefore starts at the end of the last push without the marker for which
GitHub lists a CI run. The messages do not decide this: GitHub's list does. A
push that it does not list counts as unchecked, and GitHub's list of pushes
tells where such a push began. If the lists do not reach far enough, the check
fails. A listed run may be waiting, or an unmarked push may have replaced it.

Every commit since then is checked by itself, on side branches too, so a
change that a later commit takes back is found.

Before a landing, run it on the branch. It needs gh with access to GitHub:

    python3 tests/ci_landing_guard.py --before origin/main --head HEAD
"""

from __future__ import annotations

import argparse
import ast
import builtins
import contextlib
import dataclasses
import enum
import functools
import hashlib
import importlib.util
import io
import json
import operator
import random
import re
import shlex
import subprocess
import sys
import tokenize
import tomllib
import types
import weakref
from collections.abc import Callable, Container, Iterable, Iterator
from pathlib import Path, PurePosixPath
from typing import Any, NewType, NoReturn

from ci_main_runs import (
    COUNTING_JOB,
    MARKER,
    QUERY_TIMEOUT,
    RunListError,
    workflow_runs,
)

# With one of these in a commit message, a push can start no run.
SKIPPED = (
    "[skip ci]",
    "[ci skip]",
    "[no ci]",
    "[skip actions]",
    "[actions skip]",
    "skip-checks:true",
    "skip-checks: true",
)
ROOT = Path(__file__).resolve().parents[1]
DOCUMENTATION = ("docs/", "perf-modeling/docs/", "perf-modeling/results/")
# Text, figures and recorded results. No job runs a file of these types.
DOCUMENTATION_TYPES = {
    ".csv",
    ".gz",
    ".json",
    ".jsonl",
    ".md",
    ".patch",
    ".png",
    ".sha256",
    ".svg",
    ".txt",
}
# An added, a changed and a deleted regular file that is not executable.
PLAIN_MODES = {"000000", "100644"}
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

# The test files that only the host test job runs. Every other job gives pytest
# the names of its own test files (tests/test_ci_job_order.py checks this), and
# no other file uses these. A marked push may change or delete one that keeps
# to the rules of host_code. A push without the marker adds a file here, or
# takes it off if another file starts to use it.
HOST_TESTS = frozenset(
    {
        "tests/test_aplic_msi_mutations.py",
        "tests/test_asic_sram.py",
        "tests/test_attributed_net_initialisers.py",
        "tests/test_axi_bridge_roster.py",
        "tests/test_capture_program.py",
        "tests/test_ci_config.py",
        "tests/test_ci_coverage_jobs.py",
        "tests/test_ci_formal_budgets.py",
        "tests/test_ci_formal_memory.py",
        "tests/test_ci_image.py",
        "tests/test_ci_landing_guard.py",
        "tests/test_ci_ownership.py",
        "tests/test_ci_script_imports.py",
        "tests/test_ci_sim_models.py",
        "tests/test_ci_sim_plan.py",
        "tests/test_ci_transfers.py",
        "tests/test_ci_unit_budgets.py",
        "tests/test_cocotb_make.py",
        "tests/test_coherent_local_source.py",
        "tests/test_combinational_reset.py",
        "tests/test_coverage_report.py",
        "tests/test_coverage_toggle.py",
        "tests/test_ddr_timing.py",
        "tests/test_docker_entrypoint.py",
        "tests/test_fetch_pc_selection_equiv.py",
        "tests/test_formal_control_partitions.py",
        "tests/test_fp_area_references.py",
        "tests/test_fplat_probe.py",
        "tests/test_frost_script.py",
        "tests/test_fu_cdb_adapter_age.py",
        "tests/test_irq_latency_limits.py",
        "tests/test_l2tlb_request_equiv.py",
        "tests/test_near_critical.py",
        "tests/test_opensbi_smoke_make.py",
        "tests/test_perf_lookahead.py",
        "tests/test_perf_measured_ddr.py",
        "tests/test_perf_memory_service.py",
        "tests/test_perf_recall.py",
        "tests/test_perf_replay.py",
        "tests/test_perf_schedule.py",
        "tests/test_perf_service_replay.py",
        "tests/test_perf_sweep.py",
        "tests/test_pipeline_timing.py",
        "tests/test_riscv_toolchain.py",
        "tests/test_rva23_linux.py",
        "tests/test_rva23_u_edge.py",
        "tests/test_rva23_u_exec.py",
        "tests/test_rva23_u_mem.py",
        "tests/test_sby_includes.py",
        "tests/test_sby_modules.py",
        "tests/test_store_completion_projection.py",
        "tests/test_suite_guard.py",
        "tests/test_uboot_drivers.py",
        "tests/test_vcu118_flash.py",
        "tests/test_vec_admission_environment.py",
        "tests/test_vector_perf_shapes.py",
        "tests/test_verible_lint.py",
        "tests/test_x3_ecc_capture.py",
        "tests/test_x3_endpoint_physopt.py",
        "tests/test_x3_flush_guidance.py",
        "tests/test_x3_local_placement.py",
        "tests/test_x3_pd_target_pin_swaps.py",
        "tests/test_x3_post_place_gate.py",
        "tests/test_yosys_equivalence_shards.py",
    }
)
# Marks that select no job.
HOST_MARKS = {"filterwarnings", "parametrize", "skip", "skipif", "usefixtures", "xfail"}
# Ways to load or run code that the file does not import by name, and to give
# a test a mark that does not show.
DYNAMIC_MODULES = {"imp", "importlib", "pkgutil", "runpy"}
DYNAMIC_NAMES = {
    "__builtins__",
    "__dict__",
    "__import__",
    "__subclasses__",
    "__test__",
    "add_marker",
    "attrgetter",
    "compile",
    "delattr",
    "eval",
    "exec",
    "getattr",
    "globals",
    "import_module",
    "locals",
    "pytest_plugins",
    "pytestmark",
    "setattr",
    "vars",
}
# re.compile and monkeypatch.setattr only share a name with these, and a local
# variable can be called modules.
DYNAMIC_ATTRIBUTES = DYNAMIC_NAMES - {"compile", "setattr"} | {"modules"}
# The decorators that a class of a host test may have, besides those of pytest.
HOST_CLASS_DECORATORS = {"dataclass", "dataclasses.dataclass"}
# Methods that change what a class does when it is defined or searched.
HOST_FORBIDDEN = {"__init_subclass__", "__class_getitem__", "__getattr__"}
# Calls that must show their arguments one by one.
PYTEST_CALLS = ("pytest.fixture", "pytest.mark.", "pytest.param")
# pytest collects a function, a method or a class whose name starts like the
# first two, wherever it was defined. The third starts its special names.
COLLECTED = ("test", "Test")
COLLECTED_OR_SPECIAL = ("test", "Test", "pytest")

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
# The syntax of plain code, which PlainCode explains. PlainReader adds names,
# attributes, calls, definitions, comprehensions, assignments with an operator
# or an annotation, except clauses, and imports inside a function.
PLAIN_NODES = (
    *(ast.boolop, ast.cmpop, ast.expr_context, ast.operator, ast.unaryop),
    *(ast.Assert, ast.Assign, ast.Break, ast.Continue, ast.Delete, ast.Expr),
    *(ast.For, ast.If, ast.Match, ast.Pass, ast.Raise, ast.Return, ast.Try),
    *(ast.While, ast.With, ast.match_case, ast.withitem),
    *(ast.MatchAs, ast.MatchOr, ast.MatchSequence, ast.MatchSingleton),
    *(ast.MatchStar, ast.MatchValue),
    *(ast.BinOp, ast.BoolOp, ast.Compare, ast.Constant, ast.Dict),
    *(ast.FormattedValue, ast.IfExp, ast.JoinedStr, ast.List, ast.NamedExpr),
    *(ast.Set, ast.Slice, ast.Starred, ast.Subscript, ast.Tuple, ast.UnaryOp),
    *(ast.Yield, ast.YieldFrom),
)
# The names of Python that plain code may use. They compute data from their
# arguments. Used as PLAIN_USES allows, none of them leads to a module, finds an
# object by its name or writes a file.
PLAIN_NAMES = frozenset(
    f"{module}.{name}"
    for module, names in {
        "builtins": """
            ArithmeticError AssertionError AttributeError BaseException BufferError
            ChildProcessError ConnectionError EOFError Exception FileExistsError
            FileNotFoundError FloatingPointError ImportError IndexError
            InterruptedError IsADirectoryError KeyError KeyboardInterrupt
            LookupError MemoryError ModuleNotFoundError NameError
            NotADirectoryError NotImplemented NotImplementedError OSError
            OverflowError PermissionError ProcessLookupError RecursionError
            ReferenceError RuntimeError StopIteration SyntaxError SystemError
            SystemExit TimeoutError TypeError UnicodeDecodeError
            UnicodeEncodeError UnicodeError ValueError ZeroDivisionError __file__
            __name__ abs all any bin bool bytearray bytes callable chr
            classmethod dict divmod enumerate filter float format frozenset hash
            hex int isinstance issubclass iter len list map max min next object
            oct open ord pow print property range repr reversed round set slice
            sorted staticmethod str sum super tuple zip
        """,
        "collections": "Counter OrderedDict defaultdict deque",
        "contextlib": "contextmanager",
        "copy": "copy deepcopy",
        "dataclasses": "asdict astuple dataclass field replace",
        "decimal": "Decimal",
        "enum": "Enum Flag IntEnum IntFlag StrEnum auto",
        "fractions": "Fraction",
        "functools": "cache cached_property lru_cache partial reduce wraps",
        "glob": "glob",
        "hashlib": "md5 sha1 sha256 sha512",
        "itertools": """
            accumulate chain combinations count cycle groupby islice pairwise
            permutations product repeat starmap takewhile zip_longest
        """,
        "json": "dumps loads",
        "math": """
            ceil comb copysign factorial floor frexp fsum gcd inf isfinite isinf
            isnan isqrt ldexp log2 nan nextafter prod sqrt trunc ulp
        """,
        "operator": "add and_ itemgetter mul or_ sub xor",
        "os": "cpu_count fspath sep",
        "os.environ": "get",
        "os.path": "basename dirname exists isdir isfile join relpath splitext",
        "pathlib": "Path PurePath PurePosixPath",
        "random": "Random",
        "re": """
            A ASCII DOTALL I IGNORECASE M MULTILINE S VERBOSE X compile escape
            findall finditer fullmatch match search split sub
        """,
        "shlex": "join quote split",
        "shutil": "which",
        "string": "ascii_letters ascii_lowercase ascii_uppercase digits hexdigits",
        "struct": "Struct calcsize iter_unpack pack pack_into unpack unpack_from",
        "sys": """
            byteorder executable maxsize platform stdlib_module_names version_info
        """,
        "textwrap": "dedent indent",
        "tomllib": "TOMLDecodeError loads",
        "typing": "NamedTuple NewType Protocol TYPE_CHECKING TypeVar cast",
        "urllib.parse": "quote",
        "yaml": "safe_load",
        "zlib": "crc32",
    }.items()
    for name in names.split()
)
# The attributes of standard types that plain code may use. An attribute that a
# class of the repository defines is allowed too, unless a standard type has
# it. replace and copy also move and copy files, so plain code may only call
# them the way that works on text and on containers.
PLAIN_ATTRIBUTES = frozenset(
    """
    __name__ add append appendleft args as_posix bit_count bit_length capitalize
    casefold center clear copy count cwd decode default_factory deleter
    denominator difference difference_update digest discard elements encode end
    endswith exists expandtabs extend extendleft filename find findall finditer flags
    format from_bytes fromhex fromkeys fullmatch get getter glob group groupdict
    groups hex hexdigest index insert intersection intersection_update
    is_absolute is_dir is_file is_integer isalnum isalpha isascii isdecimal
    isdigit isdisjoint isidentifier islower isnumeric isprintable isspace
    issubset issuperset isupper items iterdir join joinpath keys lastgroup
    lastindex ljust lower lstrip match maxlen most_common name numerator pack
    parent parents partition parts pattern pop popitem popleft pos randint random
    randrange read read_bytes read_text readline readlines relative_to remove
    removeprefix removesuffix replace resolve reverse rfind rindex rjust rotate
    rpartition rsplit rstrip sample search setdefault setter shuffle size sort
    span split splitlines start startswith stem step stop strip sub suffix
    suffixes swapcase symmetric_difference title to_bytes total translate union
    unpack update upper value values with_name with_stem with_suffix zfill
    """.split()
)
FILE_ATTRIBUTES = {"copy", "replace"}
READING_MODES = {"r", "rb", "rt"}
# The names that Python gives a module.
FILE_NAMES = {"__file__", "__name__"}
# Attributes that a standard type has in some versions of Python. This check
# and the tests may run in different versions.
VERSION_ATTRIBUTES = frozenset(
    """
    _accessor _copy_from _copy_from_file _copy_from_symlink _delete _flavour
    _from_dir_entry _globber _info _metadata _parse_pattern co_branches copy_into
    doc evaluate_bound evaluate_constraints evaluate_default f_generator
    from_number from_uri full_match info move move_into parser resize
    """.split()
)
# The names with two leading underscores that a loaded file may bind. The
# others change how Python or pytest treats an object: __test__, __set_name__,
# __init_subclass__, __class_getitem__, __get__, __getattr__ and so on.
SPECIAL_NAMES = frozenset(
    """
    __add__ __all__ __and__ __bool__ __call__ __contains__ __enter__ __eq__
    __exit__ __ge__ __getitem__ __gt__ __hash__ __index__ __init__ __int__
    __invert__ __iter__ __le__ __len__ __lt__ __mod__ __mul__ __ne__ __neg__
    __next__ __or__ __post_init__ __radd__ __repr__ __ror__ __setitem__ __slots__
    __str__ __sub__ __version__ __xor__
    """.split()
)
# A class that is not plain has no instances while files are loaded, so it may
# also define methods that only its instances use.
INSTANCE_NAMES = frozenset(
    """
    __aenter__ __aexit__ __aiter__ __anext__ __await__ __del__ __delattr__
    __delitem__ __float__ __getattr__ __new__ __setattr__
    """.split()
)
# The types whose names start with a small letter. A name of another package
# that starts with a capital letter counts as a type too.
SMALL_TYPES = frozenset(
    f"{module}.{name}"
    for module, names in {
        "ast": "alias arg arguments comprehension expr keyword match_case stmt withitem",
        "builtins": """
            bool bytearray bytes complex dict float frozenset int list memoryview
            object range set slice str tuple type
        """,
        "collections": "defaultdict deque",
        "datetime": "date datetime time timedelta timezone",
    }.items()
    for name in names.split()
)
# Classes whose definition runs no code of a class that inherits from them.
BASES = frozenset(
    {
        *(name for name in PLAIN_NAMES if re.fullmatch(r"builtins\.[A-Z]\w+", name)),
        *("builtins.dict", "builtins.int", "builtins.list", "builtins.object"),
        *("builtins.str", "builtins.tuple"),
        *("abc.ABC", "typing.Generic", "typing.NamedTuple", "typing.Protocol"),
        *("typing.TypedDict", "unittest.TestCase"),
    }
)
# Only plain classes inherit from these, because an enumeration calls the
# methods of the class while Python defines it.
PLAIN_BASES = frozenset(
    {"enum.Enum", "enum.Flag", "enum.IntEnum", "enum.IntFlag", "enum.StrEnum"}
)
# The only uses that plain code may make of these names, as in Use, and how to
# explain them. With other arguments they write a file, set an attribute whose
# name is a text, or make a class with attributes that no class statement binds.
PLAIN_USES = {
    "builtins.open": ({"read"}, "to read a file"),
    "functools.wraps": ({"wrap"}, "as a decorator with one argument"),
    **dict.fromkeys(
        (*PLAIN_BASES, "typing.NamedTuple"),
        ({"base", "type"}, "as a base class or in isinstance"),
    ),
}
# Decorators that keep or wrap a function without calling it. If they are
# called first, they may get only data: a decorator that contextmanager or
# lru_cache makes from a function calls that function.
DECORATORS = frozenset(
    {
        *("builtins.classmethod", "builtins.property", "builtins.staticmethod"),
        *("cocotb.parametrize", "cocotb.test"),
        *("contextlib.asynccontextmanager", "contextlib.contextmanager"),
        "dataclasses.dataclass",
        *("functools.cache", "functools.cached_property", "functools.lru_cache"),
        *("pytest.hookimpl", "typing.overload"),
    }
)
# Calls that keep their arguments without using them.
STORING = frozenset({"dataclasses.field", "logging.getLogger", "pytest.param"})
# Expressions that never give a function or a class.
DATA = (ast.Constant, ast.Dict, ast.JoinedStr, ast.List, ast.Tuple)
# The one attribute of another package that a bench replaces.
PATCHED = "cocotb.handle.HierarchyObject.__getattr__"
# The name of pytest, or of the package in which it keeps its modules, in a text.
PYTEST_WORD = re.compile(r"(?<!\w)_?pytest(?!\w)")
# The methods of texts and containers. A plain function may give one such a text,
# whatever object it gets.
TEXT_METHODS = frozenset(
    """
    add append appendleft count difference difference_update discard endswith
    extend extendleft find format get index insert intersection
    intersection_update isdisjoint issubset issuperset join lstrip partition pop
    remove removeprefix removesuffix replace rfind rindex rpartition rsplit rstrip
    setdefault split startswith strip symmetric_difference union update
    """.split()
)
# The special methods that can take the place of such a method or get its text.
ACCESS_METHODS = frozenset(
    """
    __contains__ __delitem__ __eq__ __getattr__ __getattribute__ __getitem__
    __missing__ __setitem__
    """.split()
)
# The two functions in the tests that load a file by its path. A function must
# match one of them. BASE is the directory, ROOT or PERF_MODELING.
LOADERS = (
    (
        "relative name",
        """
module_path = BASE / relative
spec = importlib.util.spec_from_file_location(name, module_path)
if spec is None or spec.loader is None:
    raise RuntimeError(f"could not load {module_path}")
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
original_path = sys.path.copy()
sys.path.insert(0, str(BASE))
try:
    spec.loader.exec_module(module)
finally:
    sys.path[:] = original_path
return module
""",
    ),
    (
        "name relative_path",
        """
spec = importlib.util.spec_from_file_location(name, BASE / relative_path)
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
original = sys.path.copy()
try:
    spec.loader.exec_module(module)
finally:
    sys.path[:] = original
return module
""",
    ),
)

REGULAR_MODES = {"100644", "100755"}
# With one of these attributes, Git checks out another text than the commit has.
CHANGING_ATTRIBUTES = re.compile(rb"\b(filter|ident|working-tree-encoding)\b")
# Python loads these files instead of the source next to them.
COMPILED = (".pyc", ".pyd", ".pyo", ".so")
# The modules of Python that a file may load. A module inside a package has its
# own entry, because it could be a program: unittest.__main__ runs the tests that
# the command line of pytest names.
STANDARD_MODULES = frozenset(
    """
    __future__ abc argparse array ast asyncio base64 binascii bisect builtins
    collections collections.abc concurrent concurrent.futures configparser
    contextlib copy csv ctypes dataclasses datetime decimal difflib enum errno
    fcntl fnmatch fractions functools getpass glob graphlib gzip hashlib heapq
    html http http.client importlib importlib.metadata importlib.util inspect io ipaddress
    itertools json logging lzma math mmap multiprocessing numbers operator os
    os.path pathlib pickle platform pprint pty queue random re resource runpy
    secrets select shlex shutil signal socket socketserver sqlite3 ssl stat
    statistics string struct subprocess sys sysconfig tarfile tempfile termios
    textwrap threading time timeit tokenize tomllib traceback types typing
    unittest unittest.mock urllib urllib.error urllib.parse urllib.request uuid
    warnings weakref xml xml.etree xml.etree.ElementTree zipfile zlib
    """.split()
)
# The modules of installed packages that a file may load.
PACKAGE_MODULES = frozenset(
    """
    _pytest.mark.expression cocotb cocotb.clock cocotb.handle cocotb.triggers
    pytest yaml
    """.split()
)
# Python and pytest load modules of these names by themselves, some of them
# only while tests are collected. No file of the repository may have such a
# name, because it could take the place of the module.
RESERVED = (
    STANDARD_MODULES
    | sys.stdlib_module_names
    | frozenset(
        """
        _distutils_hack _pytest annotationlib attr attrs cocotb cocotb_tools colorama
        compression coverage exceptiongroup find_libpython iniconfig packaging
        pkg_resources platformdirs pluggy py pygments pytest pytest_cov setuptools
        sitecustomize tomli typing_extensions usercustomize yaml
        """.split()
    )
)
# The fixtures of pytest, with the fixtures that each of them requests.
PYTEST_FIXTURES: dict[str, tuple[str, ...]] = {
    **dict.fromkeys(
        """
        cache capfd capfdbinary caplog capsys capsysbinary capteesys doctest_namespace
        monkeypatch pytestconfig record_property record_testsuite_property
        record_xml_attribute recwarn request subtests tmp_path_factory
        """.split(),
        (),
    ),
    "tmp_path": ("tmp_path_factory",),
    "tmpdir": ("tmp_path",),
    "tmpdir_factory": ("tmp_path_factory",),
}
# pytest reads these lists from a conftest.py while it collects tests, and calls
# a method of each thing in them.
IGNORE_LISTS = {"collect_ignore", "collect_ignore_glob"}
PYTEST_CONFIG_FILES = (
    "pytest.toml",
    ".pytest.toml",
    "pytest.ini",
    ".pytest.ini",
    "pyproject.toml",
    "tox.ini",
    "setup.cfg",
)
# The pytest options that a configuration file may set.
PYTEST_OPTIONS = frozenset(
    """
    addopts console_output_style markers minversion pythonpath strict_config
    strict_markers testpaths xfail_strict
    """.split()
)
# The command-line options that it may add, each spelled exactly like this.
ADDOPTS = re.compile(
    r"--doctest-modules|--tb=(auto|long|short|line|native|no)|-v|-vv|-q|-qq|-l"
    r"|-r[a-zA-Z]+|--strict-markers|--strict-config|--showlocals|--no-header"
    r"|--no-summary|--color=(yes|no|auto)|--durations=[0-9]+"
)


class GuardError(Exception):
    """The push cannot be checked."""


def git(root: Path, *arguments: str, allowed: tuple[int, ...] = (0,)) -> str:
    """Return the output of a Git command, or raise GuardError.

    A replaced object or a setting that hides submodules would hide a change.
    """
    options = ("--no-replace-objects", "-c", "diff.ignoreSubmodules=none")
    result = subprocess.run(
        ["git", *options, "-C", str(root), *arguments], capture_output=True, text=True
    )
    if result.returncode not in allowed:
        raise GuardError(f"git {arguments[0]} failed: {result.stderr.strip()}")
    return result.stdout


def contents(root: Path, names: dict[str, str]) -> dict[str, bytes]:
    """Return the content of files, given the Git object name of each path."""
    command = ["git", "--no-replace-objects", "-C", str(root), "cat-file", "--batch"]
    asked = "".join(f"{name}\n" for name in names.values()).encode()
    result = subprocess.run(command, input=asked, capture_output=True)
    if result.returncode:
        raise GuardError(f"git cat-file failed: {result.stderr.decode().strip()}")
    found: dict[str, bytes] = {}
    stream = io.BytesIO(result.stdout)
    for path in names:
        # A line with the name, the type and the size comes before the content.
        header = stream.readline().split()
        if len(header) != 3:
            raise GuardError(f"git cannot read {path}")
        found[path] = stream.read(int(header[2]))
        stream.read(1)
    return found


def pushes(root: Path) -> dict[str, str]:
    """Return the commit before each recent push to main, by the pushed commit.

    A commit that two pushes ended at has no single commit before it, so it is
    left out.
    """
    command = ["gh", "api", "repos/{owner}/{repo}/activity?ref=refs/heads/main"]
    command[-1] += "&per_page=100"
    try:
        result = subprocess.run(
            command, cwd=root, capture_output=True, text=True, timeout=QUERY_TIMEOUT
        )
        listed = json.loads(result.stdout) if result.returncode == 0 else None
        if not isinstance(listed, list):
            raise ValueError(result.stderr.strip() or "unexpected answer")
        ends = [push["after"] for push in listed]
        return {p["after"]: p["before"] for p in listed if ends.count(p["after"]) == 1}
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as error:
        raise GuardError(f"GitHub does not list the pushes: {error}") from error


def started(root: Path) -> set[str]:
    """Return the pushed commits for which GitHub lists a run of the CI workflow."""
    try:
        runs = list(workflow_runs(COUNTING_JOB, root).values())
    except RunListError as error:
        raise GuardError(str(error)) from error
    if len({run.id for run in runs}) != len(runs):
        raise GuardError("GitHub lists a CI run ID more than once")
    return {run.commit for run in runs if run.push}


def unchecked(root: Path, before: str, after: str) -> str:
    """Explain why a push that GitHub lists no run for may have started none."""
    for line in git(root, "rev-list", f"{before}..{after}").splitlines():
        message = git(root, "log", "-1", "--format=%B", line).lower()
        if found := [text for text in SKIPPED if text in message]:
            return f"{line[:10]} contains {found[0]}"
    return "no commit message explains it"


def last_checked(root: Path, before: str, head: str) -> str:
    """Return the end of the last push that started a run without the marker.

    before must be the end of the push before this one, and an ancestor of head
    along first parents, as in a push that adds commits. GitHub compares
    messages without regard to case.
    """
    name = git(root, "rev-parse", "--verify", "--quiet", f"{before}^{{commit}}").strip()
    history = set(git(root, "rev-list", "--first-parent", head).split())
    ran = started(root)
    starts: dict[str, str] | None = None
    while True:
        if name not in history:
            raise GuardError(f"{name} is not a first-parent ancestor of {head}")
        marked = MARKER in git(root, "log", "-1", "--format=%B", name).lower()
        if name in ran and not marked:
            return name
        if starts is None:
            starts = pushes(root)
        if name not in starts:
            raise GuardError(f"GitHub lists no single push to main that ends at {name}")
        begin = starts[name]
        reason = f"it is marked {MARKER}" if marked else "GitHub lists no CI run for it"
        history.discard(name)
        if begin in history and not marked:
            reason += f" ({unchecked(root, begin, name)})"
        print(f"Also checking the push that ended at {name[:10]}: {reason}")
        name = begin


class RuleError(Exception):
    """Code or configuration that the rules for host tests do not allow."""


def reach(start: Iterable[Any], step: Callable[[Any], Iterable[Any]]) -> list[Any]:
    """Return a start and all that steps lead to from it, each thing once.

    Every search through the code is one of these. So its cost grows with the
    code that it reads, and not with the number of ways that lead there.
    """
    found = dict.fromkeys(start)
    pending = list(found)
    while pending:
        for each in step(pending.pop()):
            if each not in found:
                found[each] = None
                pending.append(each)
    return list(found)


def _split(node: ast.AST) -> tuple[ast.AST, tuple[str, ...]]:
    """Return the code that attributes are read from, and the attributes."""
    attributes: list[str] = []
    while isinstance(node, ast.Attribute):
        attributes.append(node.attr)
        node = node.value
    return node, tuple(reversed(attributes))


def _dotted(node: ast.AST) -> str:
    """Return the text of a name with attributes, or nothing for other code."""
    base, attributes = _split(node)
    return ".".join((base.id, *attributes)) if isinstance(base, ast.Name) else ""


def _function(node: ast.expr) -> ast.expr:
    """Return the function of a call, or the node itself."""
    return node.func if isinstance(node, ast.Call) else node


def _keywords(node: ast.AST) -> dict[str, ast.expr]:
    """Return the named arguments of a call."""
    keywords = node.keywords if isinstance(node, ast.Call) else []
    return {each.arg or "**": each.value for each in keywords}


def _body(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.stmt]:
    """Return the statements of a function without its docstring."""
    return node.body[1:] if ast.get_docstring(node) is not None else node.body


def _is_main_guard(node: ast.stmt) -> bool:
    """Return whether a statement is `if __name__ == "__main__":` without else.

    No file that the check allows gives __name__ another value.
    """
    if not isinstance(node, ast.If) or node.orelse:
        return False
    test = ast.unparse(node.test)
    return test in {"__name__ == '__main__'", "'__main__' == __name__"}


def _iter_scope_statements(statements: Iterable[ast.stmt]) -> Iterator[ast.stmt]:
    """Yield every statement that a module or class body can run.

    That includes the blocks of compound statements, but not the body of a
    function or a class, or what runs only if the file is the main program.
    """
    for node in statements:
        if _is_main_guard(node):
            continue
        yield node
        if isinstance(node, (*FUNCTIONS, ast.ClassDef)):
            continue
        for part in ast.iter_child_nodes(node):
            if isinstance(part, ast.stmt):
                yield from _iter_scope_statements([part])
            elif isinstance(part, (ast.ExceptHandler, ast.match_case)):
                yield from _iter_scope_statements(part.body)


def _headers(node: ast.stmt) -> list[ast.AST]:
    """Return what a compound statement evaluates besides its blocks."""
    parts: list[ast.AST | None] = []
    if isinstance(node, ast.For):
        parts = [node.target, node.iter]
    elif isinstance(node, ast.While):
        parts = [node.test]
    elif isinstance(node, ast.With):
        parts = [*node.items]
    elif isinstance(node, ast.Try):
        parts = [handler.type for handler in node.handlers]
    elif isinstance(node, ast.Match):
        parts = [node.subject]
        for case in node.cases:
            parts += [case.pattern, case.guard]
    return [part for part in parts if part is not None]


def _added(node: ast.AST) -> tuple[str, list[ast.expr]] | None:
    """Return the list that a statement adds to, and what it adds."""
    if (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Attribute)
        and isinstance(node.value.func.value, ast.Name)
        and node.value.func.attr in {"append", "extend", "insert"}
        and not node.value.keywords
    ):
        return node.value.func.value.id, node.value.args
    return None


def _has_member(node: ast.ClassDef, scope: Scope) -> bool:
    """Return whether a class has a member for sure if it is an enumeration."""
    return "_ignore_" not in scope.sites and any(
        isinstance(each, ast.Assign)
        and isinstance(each.value, ast.Constant)
        and isinstance(each.targets[0], ast.Name)
        and not each.targets[0].id.startswith("_")
        for each in node.body
    )


def _outer_parts(node: ast.AST) -> Iterator[ast.expr]:
    """Yield what a function, lambda or class evaluates where it is defined.

    Annotations are left out: _annotations returns them.
    """
    if isinstance(node, ast.ClassDef):
        yield from (*node.decorator_list, *node.bases)
        yield from (keyword.value for keyword in node.keywords)
        return
    if isinstance(node, FUNCTIONS):
        yield from node.decorator_list
    if isinstance(node, (*FUNCTIONS, ast.Lambda)):
        yield from node.args.defaults
        yield from (each for each in node.args.kw_defaults if each is not None)


def _arguments(node: ast.arguments) -> list[ast.arg]:
    """Return every parameter of a function."""
    starred = [each for each in (node.vararg, node.kwarg) if each is not None]
    return [*node.posonlyargs, *node.args, *node.kwonlyargs, *starred]


def _annotations(node: ast.AST) -> list[ast.expr]:
    """Return the annotations of a function."""
    if not isinstance(node, FUNCTIONS):
        return []
    found = [each.annotation for each in _arguments(node.args)]
    return [each for each in (*found, node.returns) if each is not None]


def _elements(node: ast.expr) -> list[ast.expr]:
    """Return what a comprehension computes for each item."""
    if isinstance(node, ast.DictComp):
        return [node.key, node.value]
    if isinstance(node, (ast.GeneratorExp, ast.ListComp, ast.SetComp)):
        return [node.elt]
    return []


def _is_pytest(name: str) -> bool:
    """Return whether a name is that of pytest or of a module in it."""
    return name.partition(".")[0] in {"pytest", "_pytest"}


def _has_pytest(node: ast.AST) -> bool:
    """Return whether code is a text with the name of pytest in it."""
    text = node.value if isinstance(node, ast.Constant) else None
    if isinstance(text, bytes):
        text = text.decode("latin-1")
    return isinstance(text, str) and PYTEST_WORD.search(text) is not None


def _mark_name(name: str) -> str:
    """Return what follows pytest.mark. in a name, or nothing."""
    parts = name.split(".", 2)
    return parts[2] if parts[:2] == ["pytest", "mark"] and len(parts) > 2 else ""


def _names(target: ast.AST) -> Iterator[str]:
    """Yield the names that an assignment or a del statement changes."""
    for node in ast.walk(target):
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            yield node.id


def _identifiers(node: ast.AST) -> Iterator[str]:
    """Yield the names that stand in a node itself, and not in its parts."""
    for _, value in () if isinstance(node, ast.Constant) else ast.iter_fields(node):
        for each in value if isinstance(value, list) else [value]:
            if isinstance(each, str):
                yield each


# The rules work on the names that code uses. Source finds where each name can
# come from by the scope rules of Python (section 4.2.2 of its reference). It
# does not follow the order of execution: a name stands for everything that is
# ever bound to it. It does not know how Python changes private names in a
# class, so parsed refuses those.


@dataclasses.dataclass(frozen=True, eq=False)
class Site:
    """One place that binds a name, and the code that its value comes from."""

    # import, from, def, class, value, shared, part, added, alias, declared,
    # deleted, parameter or other. A shared value has another name too. A part
    # is an item, a loop value or a context of node. An added value goes into
    # the list that the name stands for.
    kind: str
    node: ast.AST
    # The scope that node is evaluated in.
    scope: Scope
    # For from, the name in the other module.
    origin: str = ""


# The sites whose value comes from the code of node.
VALUES = {"value", "shared", "part", "added"}


@dataclasses.dataclass(frozen=True, eq=False)
class Scope:
    """The names that a module, class, function or comprehension binds."""

    kind: str
    parent: Scope | None
    sites: dict[str, list[Site]] = dataclasses.field(default_factory=dict)
    # What kinds returned for each name.
    known: dict[str, set[str]] = dataclasses.field(default_factory=dict)

    def kinds(self, name: str) -> set[str]:
        """Return the kinds of the sites of a name, after Source found them all.

        A name can have a site for each of its uses, so they are read only once.
        """
        if name not in self.known:
            self.known[name] = {site.kind for site in self.sites[name]}
        return self.known[name]

    def outside(self) -> Iterator[Scope]:
        """Yield this scope and those around it."""
        scope: Scope | None = self
        while scope is not None:
            yield scope
            scope = scope.parent

    def owners(self, name: str) -> tuple[Scope, ...]:
        """Return the scopes that a name used here can come from.

        A class body looks a name that it binds up in the class and then in
        the module. The functions and comprehensions in it do not see the names
        of the class. No scope means a builtin or an unknown name.
        """
        *inner, module = self.outside()
        outer = (module,) if name in module.sites else ()
        if self.kind == "class" and name in self.sites:
            return (self, *outer)
        for scope in inner:
            if scope.kind != "class" and name in scope.sites:
                return (scope,)
        return outer


class Source:
    """A parsed Python file and the scope of each part of it."""

    def __init__(self, code: ast.Module | bytes) -> None:
        """Read every scope of a file."""
        self.tree = code if isinstance(code, ast.Module) else ast.parse(code)
        self.scope = Scope("module", None)
        self.scopes: dict[ast.AST, Scope] = {self.tree: self.scope}
        # What PlainReader found in each piece of code.
        self.plain: dict[ast.AST, Plain] = {}
        # The names that a class of the file binds or that it gives an object.
        self.attributes: set[str] = set()
        # Whether an import statement anywhere in the file loads pytest.
        self.imports_pytest = False
        # The calls and class statements with the name of pytest in a text between
        # their parentheses, and whether each is outside of all others.
        self.named_pytest: dict[tuple[Scope, ast.Call | ast.ClassDef], bool] = {}
        # Those whose parentheses _visit is in.
        self._calls: list[tuple[Scope, ast.Call | ast.ClassDef]] = []
        # The names of outer scopes that a function binds, and which are global.
        self._outer: dict[tuple[Scope, str], bool] = {}
        additions: list[tuple[Scope, str, list[ast.expr]]] = []
        for statement in self.tree.body:
            self._visit(statement, self.scope, additions)
        for scope, name in self._outer:
            self._share(scope, name)
        # What a list gets later counts like what it starts with.
        for scope, name, values in additions:
            for owner in scope.owners(name):
                owner.sites[name] += [Site("added", each, scope) for each in values]
        for scope in self.scopes.values():
            if scope.kind == "class":
                self.attributes.update(scope.sites)

    @functools.cached_property
    def test_classes(self) -> set[str]:
        """Return the names of the test classes and of all their base classes."""
        bases: dict[str, list[str]] = {}
        for node in self.scopes:
            if isinstance(node, ast.ClassDef):
                bases.setdefault(node.name, []).extend(map(_dotted, node.bases))
        named = [name for name in bases if name.startswith(COLLECTED)]
        return {*reach(named, lambda name: bases.get(name, []))}

    @functools.cached_property
    def private(self) -> str:
        """Return where a class first has a private name, such as __load.

        In class Late, Python reads that name as _Late__load. Other code and pytest
        can use it under this name, which the text of the file does not show.
        """
        for node, scope in self.scopes.items():
            around = [each.kind for each in scope.outside()]
            # The outermost classes contain all others.
            if around[0] == "class" and around.count("class") == 1:
                for part in ast.walk(node):
                    for name in _identifiers(part):
                        if name.startswith("__") and not name.endswith("__"):
                            line = getattr(part, "lineno", "?")
                            return f"line {line}: a class has the private name {name}"
        return ""

    @functools.cached_property
    def nodes(self) -> dict[Scope, ast.AST]:
        """Return the code that each scope belongs to."""
        return {scope: node for node, scope in self.scopes.items()}

    @functools.cached_property
    def arguments(self) -> set[str]:
        """Return the names that calls give their arguments."""
        return {
            node.arg
            for node in ast.walk(self.tree)
            if isinstance(node, ast.keyword) and node.arg
        }

    def _open(self, node: ast.AST, kind: str, parent: Scope) -> Scope:
        """Start the scope of a class, function or comprehension."""
        self.scopes[node] = Scope(kind, parent)
        return self.scopes[node]

    def _bind(
        self, scope: Scope, name: str, kind: str, node: ast.AST, origin: str = ""
    ) -> None:
        """Record that a name gets a value."""
        scope.sites.setdefault(name, []).append(Site(kind, node, scope, origin))

    def _share(self, scope: Scope, name: str) -> None:
        """Add the values that a function gives a name to the scope that owns it."""
        values = [
            site
            for site in scope.sites[name]
            if not isinstance(site.node, (ast.Global, ast.Nonlocal))
        ]
        if self._outer[scope, name]:
            # The module itself may have no value for the name, or a builtin.
            if values:
                self.scope.sites.setdefault(name, []).extend(values)
            return
        for owner in scope.outside():
            if (
                owner.kind == "function"
                and (owner, name) not in self._outer
                and name in owner.sites
            ):
                owner.sites[name] += values
                return

    def _visit(self, node: ast.AST, scope: Scope, additions: list[Any]) -> None:
        """Record the names that a node binds, and those of its parts."""
        part: ast.AST
        if isinstance(node, (*FUNCTIONS, ast.Lambda, ast.ClassDef)):
            if not isinstance(node, ast.Lambda):
                kind = "class" if isinstance(node, ast.ClassDef) else "def"
                self._bind(scope, node.name, kind, node)
                for part in node.type_params:
                    self._visit(part, scope, additions)
            if isinstance(node, ast.ClassDef):
                for part in node.decorator_list:
                    self._visit(part, scope, additions)
                self._given(node, [*node.bases, *node.keywords], scope, additions)
                inner = self._open(node, "class", scope)
            else:
                for part in (*_outer_parts(node), *_annotations(node)):
                    self._visit(part, scope, additions)
                inner = self._open(node, "function", scope)
                for argument in _arguments(node.args):
                    self._bind(inner, argument.arg, "parameter", argument)
            for part in [node.body] if isinstance(node, ast.Lambda) else node.body:
                self._visit(part, inner, additions)
            return
        if isinstance(node, COMPREHENSIONS):
            inner = self._open(node, "comprehension", scope)
            for index, generator in enumerate(node.generators):
                # The first iterable belongs to the scope around it.
                origin = inner if index else scope
                self._visit(generator.iter, origin, additions)
                for name in _names(generator.target):
                    site = Site("part", generator.iter, origin)
                    inner.sites.setdefault(name, []).append(site)
                for part in (generator.target, *generator.ifs):
                    self._visit(part, inner, additions)
            for part in _elements(node):
                self._visit(part, inner, additions)
            return
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            self.attributes.add(node.attr)
        if self._calls and _has_pytest(node):
            for call in self._calls:
                self.named_pytest[call] = call is self._calls[0]
        self._bindings(node, scope)
        if scope.kind != "function" and (added := _added(node)) is not None:
            additions.append((scope, *added))
        if isinstance(node, ast.Call):
            self._visit(node.func, scope, additions)
            self._given(node, [*node.args, *node.keywords], scope, additions)
            return
        for part in ast.iter_child_nodes(node):
            self._visit(part, scope, additions)

    def _given(
        self,
        node: ast.Call | ast.ClassDef,
        parts: list[ast.expr | ast.keyword],
        scope: Scope,
        additions: list[Any],
    ) -> None:
        """Visit what stands between the parentheses of a call or class statement."""
        self._calls.append((scope, node))
        for part in parts:
            self._visit(part, scope, additions)
        self._calls.pop()

    def _bindings(self, node: ast.AST, scope: Scope) -> None:
        """Record the names that a simple statement or expression binds."""
        parts: list[tuple[ast.AST | None, ast.AST]] = []
        target: ast.AST | None
        value: ast.AST
        if isinstance(node, ast.Import):
            for alias in node.names:
                self._imports(alias.name)
                name = alias.asname or alias.name.partition(".")[0]
                origin = alias.name if alias.asname else ""
                self._bind(scope, name, "import", node, origin)
        elif isinstance(node, ast.ImportFrom):
            self._imports("" if node.level else node.module or "")
            for alias in node.names:
                name = alias.asname or alias.name
                self._bind(scope, name, "from", node, alias.name)
        elif isinstance(node, ast.Assign):
            kind = "value" if len(node.targets) == 1 else "shared"
            for target in node.targets:
                if isinstance(target, ast.Name):
                    self._bind(scope, target.id, kind, node.value)
                else:
                    parts.append((target, node.value))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            # Without a value, a name in parentheses does not belong to this scope.
            if node.value or node.simple:
                kind = "value" if node.value else "declared"
                self._bind(scope, node.target.id, kind, node.value or node)
        elif isinstance(node, ast.NamedExpr):
            # The name belongs to the scope around the comprehensions.
            owner = next(e for e in scope.outside() if e.kind != "comprehension")
            site = Site("shared", node.value, scope)
            owner.sites.setdefault(node.target.id, []).append(site)
        elif isinstance(node, ast.TypeAlias):
            self._bind(scope, node.name.id, "alias", node.value)
        elif isinstance(node, (ast.AugAssign, ast.For, ast.AsyncFor)):
            value = node.value if isinstance(node, ast.AugAssign) else node.iter
            parts.append((node.target, value))
        elif isinstance(node, ast.withitem):
            parts.append((node.optional_vars, node.context_expr))
        elif isinstance(node, ast.Match):
            for part in (p for case in node.cases for p in ast.walk(case.pattern)):
                if isinstance(part, (ast.MatchAs, ast.MatchStar)) and part.name:
                    self._bind(scope, part.name, "part", node.subject)
                elif isinstance(part, ast.MatchMapping) and part.rest:
                    self._bind(scope, part.rest, "part", node.subject)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            self._bind(scope, node.name, "other", node)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            for name in node.names:
                self._outer[scope, name] = isinstance(node, ast.Global)
                self._bind(scope, name, "other", node)
        elif isinstance(node, ast.Delete):
            parts += [(target, node) for target in node.targets]
        for target, value in parts:
            for name in _names(target) if target is not None else ():
                kind = "deleted" if value is node else "part"
                self._bind(scope, name, kind, value)

    def _imports(self, name: str) -> None:
        """Record whether an import loads pytest."""
        if _is_pytest(name):
            self.imports_pytest = True


# What the text of a host test shows by itself.


def _is_pytest_decorator(node: ast.expr) -> bool:
    """Return whether a decorator is pytest.<name>, other than a hook."""
    outer, _, name = _dotted(_function(node)).partition(".")
    return outer == "pytest" and name not in {"", "hookimpl"}


def _fixture_name(node: ast.AST) -> str | None:
    """Return the name that @pytest.fixture gives a function.

    It is empty if code computes it. None means that this is no fixture.
    """
    for decorator in node.decorator_list if isinstance(node, FUNCTIONS) else []:
        if _dotted(_function(decorator)) == "pytest.fixture":
            values = _keywords(decorator)
            label = values.get("name", ast.Constant(None))
            if "**" in values or not isinstance(label, ast.Constant):
                return ""
            return str(label.value or node.name) if isinstance(node, FUNCTIONS) else ""
    return None


def _own_fixtures(scope: Scope, body: list[ast.stmt]) -> set[str]:
    """Return the fixtures of a module or class that hide those of a conftest.py.

    Such a fixture is defined directly in the body, under a name that nothing
    else there binds.
    """
    return {
        name
        for node in body
        if isinstance(node, FUNCTIONS) and (name := _fixture_name(node))
        if len(node.decorator_list) == 1 == len(scope.sites[node.name])
    }


def _parametrized(decorators: Iterable[ast.expr]) -> tuple[set[str], set[str]]:
    """Return the parameters that parametrize sets without a fixture.

    The second set has those of them that it sets together with a parameter for
    a fixture. Some versions of pytest still look for fixtures with their names.
    """
    names: set[str] = set()
    beside: set[str] = set()
    for decorator in decorators:
        if _dotted(_function(decorator)) != "pytest.mark.parametrize":
            continue
        if not isinstance(decorator, ast.Call):
            continue
        values = _keywords(decorator)
        values.update(zip(("argnames", "", "indirect"), decorator.args, strict=False))
        try:
            given = ast.literal_eval(values.get("argnames", ast.Constant("")))
            indirect = ast.literal_eval(values.get("indirect", ast.Constant(False)))
        except (TypeError, ValueError):
            continue
        if isinstance(given, str):
            given = [name.strip() for name in given.split(",")]
        if isinstance(given, (list, tuple)) and (
            indirect is False or isinstance(indirect, (list, tuple))
        ):
            fixtures = indirect or ()
            direct = {e for e in given if isinstance(e, str) and e not in fixtures}
            names |= direct
            beside |= direct if fixtures else set()
    return names, beside


def _usefixtures(decorators: Iterable[ast.expr]) -> set[str] | None:
    """Return the names in usefixtures marks, or None if code computes one."""
    names: set[str] = set()
    for decorator in decorators:
        if _dotted(_function(decorator)) != "pytest.mark.usefixtures":
            continue
        for node in decorator.args if isinstance(decorator, ast.Call) else ():
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                return None
            names.add(node.value)
    return names


def _requested_fixtures(tree: ast.Module) -> tuple[set[str], set[str]] | None:
    """Return the fixtures of other files that a test file may get.

    The names in the second set count only if pytest or another file has such a
    fixture.

    A request is left out only if a test makes it and a fixture of the file or
    class always answers it. The request of a fixture counts: while pytest sets
    up a fixture, its name stands for the one that it replaces, for all other
    fixtures on the way too. If another class inherits from a class, its
    fixtures answer no request, because the other class can take them away.
    Return None if a usefixtures mark computes its names.
    """
    source = Source(tree)
    classes = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]
    inherited = {_dotted(base) for node in classes for base in node.bases}
    requested: set[str] = set()
    beside: set[str] = set()

    def read(
        node: ast.Module | ast.ClassDef, marks: list[ast.expr], hidden: set[str]
    ) -> bool:
        """Add the requests of a module or class."""
        scope = source.scopes[node]
        if isinstance(node, ast.Module) or node.name not in inherited:
            hidden = hidden | _own_fixtures(scope, node.body)
        # The marks of a class also count for the tests that it inherits.
        used = _usefixtures(marks)
        if used is None:
            return False
        requested.update(used - hidden)
        for site in (site for sites in scope.sites.values() for site in sites):
            item = site.node
            if site.kind == "class" and isinstance(item, ast.ClassDef):
                if not read(item, [*marks, *item.decorator_list], hidden):
                    return False
            elif site.kind == "def" and isinstance(item, FUNCTIONS):
                names = [each.arg for each in _arguments(item.args)]
                if scope.kind == "class" and names[:1] in (["self"], ["cls"]):
                    names = names[1:]
                if _fixture_name(item) is not None:
                    requested.update(names)
                elif item.name.startswith(COLLECTED):
                    used = _usefixtures(item.decorator_list)
                    if used is None:
                        return False
                    given, others = _parametrized([*marks, *item.decorator_list])
                    requested.update({*names, *used} - given - hidden)
                    beside.update(others - hidden)
        return True

    return (requested, beside) if read(tree, [], set()) else None


def _runs_on_import(scope: Scope) -> bool:
    """Return whether a scope is not inside a function."""
    return all(each.kind != "function" for each in scope.outside())


def _is_own_class(node: ast.expr, scope: Scope) -> bool:
    """Return whether code can only stand for a class of the file or a builtin."""
    if not isinstance(node, ast.Name):
        return False
    owners = scope.owners(node.id)
    kinds = {site.kind for owner in owners for site in owner.sites[node.id]}
    return kinds == {"class"} or (not kinds and hasattr(builtins, node.id))


def own_tests(tree: ast.Module) -> bool:
    """Return whether a test file defines all its tests and shows their marks.

    A test that it imports, assigns or inherits has the marks that it got
    elsewhere. A decorator that does not come from pytest, a pytest_* hook and a
    metaclass can add marks too. A special method of a test class, such as
    __getattribute__, can run while pytest collects the tests. The name pytest
    must stand for pytest everywhere in the file.
    """
    source = Source(tree)
    for scope in source.scopes.values():
        if "pytest" in scope.sites:
            for site in scope.sites["pytest"]:
                if site.kind != "import" or site.origin:
                    return False
    bound: list[str] = []
    for scope in filter(_runs_on_import, source.scopes.values()):
        for name, sites in scope.sites.items():
            if {site.kind for site in sites} - {"class", "def", "import"}:
                bound.append(name)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Load):
            bound.append(node.attr)
        elif isinstance(node, ast.Global):
            bound += node.names
        elif isinstance(node, ast.Import):
            bound += [alias.asname for alias in node.names if alias.asname]
        elif isinstance(node, ast.ImportFrom):
            bound += [alias.asname or alias.name for alias in node.names]
        elif isinstance(node, ast.ClassDef):
            inner = source.scopes[node]
            special = any(name.startswith("__") for name in inner.sites)
            if special and node.name in source.test_classes:
                return False
            around = inner.parent or source.scope
            if node.keywords or not all(_is_own_class(e, around) for e in node.bases):
                return False
        if isinstance(node, (*FUNCTIONS, ast.ClassDef)):
            known = [_is_pytest_decorator(item) for item in node.decorator_list]
            fixture = _fixture_name(node) is not None
            if (node.name.startswith(COLLECTED) or fixture) and not all(known):
                return False
            if fixture and len(known) > 1:
                return False
            if isinstance(node, ast.ClassDef):
                if not all(
                    each or _dotted(_function(item)) in HOST_CLASS_DECORATORS
                    for each, item in zip(known, node.decorator_list, strict=True)
                ):
                    return False
            elif node.name in HOST_FORBIDDEN:
                return False
            if node.name[:6] == "pytest":
                return False
    if _requested_fixtures(tree) is None:
        return False
    return not any(name.startswith(COLLECTED_OR_SPECIAL) for name in bound)


def host_code(source: str | bytes) -> bool:
    """Return whether a test file shows all it loads, its tests and their marks.

    It imports pytest and other modules under their own names, uses only marks
    that select no job, defines no pytest hook, and runs no code that it builds
    or finds by name. This looks at one file. host_test also checks what the
    file loads.
    """
    try:
        tree = ast.parse(source)
        if not own_tests(tree):
            return False
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    bases = {
        id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Attribute)
    }
    # Calls of getattr that spell out a harmless name.
    lookups = {
        id(node.func)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and len(node.args) > 1
        and isinstance(node.args[1], ast.Constant)
        and node.args[1].value not in {*DYNAMIC_ATTRIBUTES, "mark", "hookimpl"}
    }
    marks = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr in HOST_MARKS
    }
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            origin = getattr(node, "module", None) or ""
            for alias in node.names:
                name = alias.name if isinstance(node, ast.Import) else origin
                if name.partition(".")[0] in DYNAMIC_MODULES:
                    return False
                if {alias.name, alias.asname} & {*DYNAMIC_NAMES, "modules", "*"}:
                    return False
                if name.partition(".")[0] in {"pytest", "_pytest"} and (
                    isinstance(node, ast.ImportFrom) or alias.asname
                ):
                    return False
        elif isinstance(node, ast.Call):
            if _dotted(node.func).startswith(PYTEST_CALLS):
                if any(isinstance(each, ast.Starred) for each in node.args) or any(
                    each.arg is None for each in node.keywords
                ):
                    return False
        elif isinstance(node, ast.Name):
            if node.id in DYNAMIC_NAMES and not (
                node.id == "getattr" and id(node) in lookups
            ):
                return False
            # pytest is used only as pytest.<name>, so that no other name can
            # stand for its marks.
            if node.id == "pytest" and id(node) not in bases:
                return False
        elif isinstance(node, ast.Attribute):
            if node.attr in DYNAMIC_ATTRIBUTES or node.attr == "hookimpl":
                return False
            if node.attr == "mark" and id(node) not in marks:
                return False
    return True


# What the names in a file stand for, through the imports of the whole commit.


@dataclasses.dataclass(frozen=True)
class Code:
    """A statement or an expression, with its file and the scope it runs in."""

    path: str
    scope: Scope
    node: ast.AST

    def part(self, node: ast.AST, scope: Scope | None = None) -> Code:
        """Return another piece of code of the same file."""
        return Code(self.path, scope or self.scope, node)


@dataclasses.dataclass(frozen=True)
class Place:
    """A file or a directory that an import could load."""

    file: str = ""
    directory: str = ""

    @property
    def stem(self) -> str:
        """Return the path of the module without a suffix."""
        if self.directory:
            return self.directory
        path = PurePosixPath(self.file)
        return path.with_name(path.name.partition(".")[0]).as_posix()


@dataclasses.dataclass(frozen=True)
class External:
    """A name of Python or of an installed package, such as os.path.join."""

    name: str


@dataclasses.dataclass(frozen=True)
class Module:
    """A module or package of the repository, and the attributes read from it."""

    places: tuple[Place, ...]
    name: str = dataclasses.field(default="", compare=False)
    attributes: tuple[str, ...] = ()
    # What has the name of a package around it.
    around: tuple[Place, ...] = ()

    @property
    def files(self) -> list[str]:
        """Return the files that loading it can run."""
        return [each.file for each in (*self.around, *self.places) if each.file]


@dataclasses.dataclass(frozen=True)
class Binding:
    """One place that binds a name, and the attributes read from its value."""

    path: str
    name: str
    site: Site
    attributes: tuple[str, ...] = ()

    @property
    def code(self) -> Code:
        """Return the code that the value comes from."""
        return Code(self.path, self.site.scope, self.site.node)


Meaning = External | Module | Binding


@functools.cache
def parsed_files() -> weakref.WeakValueDictionary[bytes, Source]:
    """Return the parsed files by their content.

    Commits share them. A file goes when the last commit that uses it goes, so
    a long history needs no more memory than a short one.
    """
    return weakref.WeakValueDictionary()


def parsed(data: bytes) -> Source:
    """Parse one Python file of the repository."""
    source = parsed_files().get(data)
    if source is None:
        try:
            # Python also ends a line at a carriage return.
            lines = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            encoding, _ = tokenize.detect_encoding(io.BytesIO(lines).readline)
            if encoding not in {"utf-8", "utf-8-sig"}:
                raise RuleError(f"is not UTF-8 but {encoding}")
            source = parsed_files()[data] = Source(data)
        except (SyntaxError, ValueError, MemoryError) as error:
            raise RuleError(f"cannot be parsed: {error}") from error
    if source.private:
        raise RuleError(source.private)
    return source


@functools.lru_cache(maxsize=2048)
def attributes_of(data: bytes) -> frozenset[str]:
    """Return the attributes that the code of a file defines."""
    try:
        return frozenset(Source(data).attributes)
    except (SyntaxError, ValueError, MemoryError, RecursionError):
        return frozenset()


@functools.cache
def loader_forms() -> list[tuple[list[str], str, list[str]]]:
    """Return the parameters, the directory and the code of each loader."""
    return [
        (names.split(), base, [ast.dump(e) for e in ast.parse(form).body])
        for names, text in LOADERS
        for base in ("ROOT", "PERF_MODELING")
        for form in [text.replace("BASE", base)]
    ]


class Tree:
    """The files of a commit."""

    def __init__(self, root: Path, commit: str) -> None:
        """List the files, and read the Python and pytest ones."""
        # The mode of each file.
        self.modes: dict[str, str] = {}
        # What an import could load, by the last part of the module's name.
        self.places: dict[str, set[Place]] = {}
        self.sources: dict[str, Source] = {}
        names: dict[str, str] = {}
        listing = git(root, "ls-tree", "-r", "-z", "--full-tree", commit)
        for entry in listing.split("\0")[:-1]:
            description, path = entry.split("\t", 1)
            mode, _, name = description.split()
            self.modes[path] = mode
            self._locate(path, mode)
            read = (".py", ".gitattributes", *PYTEST_CONFIG_FILES)
            if path.endswith(read) and mode in REGULAR_MODES:
                names[path] = name
        self.contents = contents(root, names)
        # Why the files do not show all that Python could load, if that is so.
        self.hidden = self._hidden()

    def _locate(self, path: str, mode: str) -> None:
        """Record the modules that a file, a link or a submodule could provide."""
        place = PurePosixPath(path)
        name = place.name.partition(".")[0]
        importable = place.suffix in {*COMPILED, ".py"}
        if name == "__init__" and importable:
            found = Place(path, place.parent.as_posix())
            self.places.setdefault(place.parent.name, set()).add(found)
        elif importable or (mode not in REGULAR_MODES and not place.suffix):
            self.places.setdefault(name, set()).add(Place(path))
        for directory in place.parents if importable else ():
            found = Place("", directory.as_posix())
            self.places.setdefault(directory.name, set()).add(found)

    def _hidden(self) -> str:
        """Name a file because of which Python could load what no import shows."""
        for path in self.modes:
            if path.endswith(COMPILED) or "__pycache__/" in path:
                return f"{path} is compiled Python"
            if re.search(r"(?i)\.(dist-info|egg-info|egg)(/|$)", path):
                return f"{path} describes an installed package"
            if PurePosixPath(path).name == ".gitattributes":
                if path not in self.contents:
                    return f"{path} is not a regular file"
                lines = re.sub(rb"(?m)^[ \t]*#.*", b"", self.contents[path])
                if found := CHANGING_ATTRIBUTES.search(lines):
                    return f"{path} sets {found[0].decode()}, which can change files"
        for name in sorted(RESERVED.intersection(self.places)):
            for file in Module((*self.places[name],)).files:
                return f"{file} could take the place of the module {name}"
        return ""

    def source(self, path: str) -> Source:
        """Return a parsed Python file."""
        if path not in self.sources:
            if path not in self.contents or not path.endswith(".py"):
                raise RuleError(f"{path} is not a regular Python file")
            try:
                self.sources[path] = parsed(self.contents[path])
            except RuleError as error:
                raise RuleError(f"{path} {error}") from error
        return self.sources[path]

    def defines(self, attribute: str) -> bool:
        """Return whether a Python file of the repository defines an attribute."""
        if any(attribute in each.attributes for each in self.sources.values()):
            return True
        return any(
            attribute.encode() in data and attribute in attributes_of(data)
            for path, data in self.contents.items()
            if path.endswith(".py")
        )

    def above(self, name: str, path: str) -> list[str]:
        """Return the files of this name in the directories above a file."""
        places = [parent / name for parent in PurePosixPath(path).parents]
        return [each.as_posix() for each in places if each.as_posix() in self.modes]

    def is_directory(self, path: str) -> bool:
        """Return whether a directory holds Python files of the repository."""
        known = self.places.get(PurePosixPath(path).name, ())
        return any(each.directory == path for each in known)

    def module(self, path: str, name: str, level: int = 0) -> Module | External:
        """Return what an import statement of a file loads.

        A name without a dot in front can come from any directory, because the
        entries of sys.path are not known. So can one with a dot if its package
        has no __init__.py: Python then merges all directories with that name.
        """
        parts = name.split(".") if name else []
        start: PurePosixPath | None = None
        if level:
            start = PurePosixPath(path).parents[0]
            for _ in range(level - 1):
                start = start.parent
            if (start / "__init__.py").as_posix() not in self.modes:
                parts.insert(0, start.name)
                start = None
        elif name in STANDARD_MODULES or name in PACKAGE_MODULES:
            # No file of the repository takes the place of these: see _hidden.
            return External(name)
        places = self._named(start, parts)
        # Python itself loads __main__ and other modules with such names.
        if not places or any(part.startswith("__") for part in parts):
            raise RuleError(f"imports {'.' * level}{name}, which is not on the list")
        # For a.b, Python runs the first a that it finds, with or without a b.
        outer = [self._named(start, parts[:end]) for end in range(1, len(parts))]
        return Module(places, name, around=tuple(each for e in outer for each in e))

    def _named(
        self, start: PurePosixPath | None, parts: list[str]
    ) -> tuple[Place, ...]:
        """Return what has the name of a module, in one directory or in any."""
        if start is not None:
            stem = start.joinpath(*parts)
            known = self.places.get(stem.name, ())
            found = [each for each in known if each.stem == stem.as_posix()]
        else:
            known = self.places.get(parts[-1] if parts else "/", ())
            tail = "/".join(("", *parts))
            found = [each for each in known if f"/{each.stem}".endswith(tail)]
        return tuple(sorted(found, key=lambda each: (each.file, each.directory)))


class Names(Tree):
    """What the names in the Python files of a commit stand for."""

    def __init__(self, root: Path, commit: str) -> None:
        """Start without any known name."""
        super().__init__(root, commit)
        self.known: dict[tuple[object, ...], tuple[Meaning, ...]] = {}

    def stands_for(self, code: Code, calls: bool = True) -> tuple[Meaning, ...]:
        """Return everything that a name with attributes can stand for.

        Other code gives nothing. Without calls, a name for a file that a call
        loads is not followed into the file.
        """
        node, attributes = _split(code.node)
        if not isinstance(node, ast.Name):
            return ()
        owners = code.scope.owners(node.id)
        return self.lookup(code.path, owners, node.id, attributes, calls)

    def read_from(self, code: Code) -> tuple[Meaning, ...]:
        """Return what a name can stand for, or an attribute of a loaded file.

        The caller makes sure that the file which a call loads is checked.
        """
        node, attributes = _split(code.node)
        if isinstance(node, ast.Call):
            module = self.loaded(code.part(node))
            if module is not None:
                return self._follow([self._read(module, attributes)], True)
        return self.stands_for(code)

    def lookup(
        self,
        path: str,
        owners: tuple[Scope, ...],
        name: str,
        attributes: tuple[str, ...] = (),
        calls: bool = True,
    ) -> tuple[Meaning, ...]:
        """Return everything that a name can stand for, given Scope.owners."""
        key = (path, owners, name, attributes, calls)
        if key not in self.known:
            # Python itself gives names such as __class__ and __loader__ a value.
            if name.startswith("__") and name not in {*SPECIAL_NAMES, *FILE_NAMES}:
                raise RuleError(f"uses the name {name}")
            found: list[Meaning] = []
            if hasattr(builtins, name) or name in FILE_NAMES:
                # A module or a class can use a builtin before it binds the name.
                if all(owner.kind in {"class", "module"} for owner in owners):
                    found = [External(".".join(("builtins", name, *attributes)))]
            elif not owners:
                raise RuleError(f"uses the unknown name {name}")
            for owner in owners:
                found += self._sites(path, owner, name, attributes, calls)
            self.known[key] = self._follow(found, calls)
        return self.known[key]

    def member(self, module: Module | External, name: str) -> tuple[Meaning, ...]:
        """Return everything that a name imported from a module can stand for."""
        if isinstance(module, External) and is_inner_module(f"{module.name}.{name}"):
            raise RuleError(f"imports {module.name}.{name}, which is not on the list")
        return self._follow([self._read(module, (name,))], True)

    def _read(
        self, module: Module | External, attributes: tuple[str, ...]
    ) -> Module | External:
        """Return a module with the attributes that code reads from it."""
        if isinstance(module, External):
            return External(".".join((module.name, *attributes)))
        return dataclasses.replace(module, attributes=attributes)

    def _follow(self, start: list[Meaning], calls: bool) -> tuple[Meaning, ...]:
        """Read attributes of modules until only what they stand for is left."""

        def step(each: Meaning) -> list[Meaning]:
            if isinstance(each, Module) and each.attributes:
                return self._attribute(each, calls)
            return []

        return tuple(
            each
            for each in reach(start, step)
            if not isinstance(each, Module) or not each.attributes
        )

    def _attribute(self, module: Module, calls: bool) -> list[Meaning]:
        """Return what the first attribute read from a module can be."""
        first, *rest = module.attributes
        found: list[Meaning] = []
        inner: list[Place] = []
        for place in module.places:
            if place.file:
                scope = self.source(place.file).scope
                if first in scope.sites:
                    found += self._sites(place.file, scope, first, tuple(rest), calls)
            if place.directory:
                stem = PurePosixPath(place.directory, first).as_posix()
                known = self.places.get(first, ())
                inner += [each for each in known if each.stem == stem]
        if inner:
            inner.sort(key=lambda each: (each.file, each.directory))
            name = f"{module.name}.{first}"
            found.append(Module(tuple(dict.fromkeys(inner)), name, tuple(rest)))
        if not found:
            raise RuleError(f"{module.name or 'the package'} has no {first}")
        return found

    def _sites(
        self,
        path: str,
        owner: Scope,
        name: str,
        attributes: tuple[str, ...],
        calls: bool,
    ) -> list[Meaning]:
        """Return the values that a scope gives a name, or where they come from."""
        found: list[Meaning] = []
        for site in owner.sites[name]:
            module: Module | External | None = None
            if isinstance(site.node, ast.ImportFrom):
                module = self.module(path, site.node.module or "", site.node.level)
            elif site.kind == "import":
                module = self.module(path, site.origin or name)
            elif calls and site.kind in {"value", "shared"}:
                module = self.loaded(Code(path, site.scope, site.node))
            if module is None:
                found.append(Binding(path, name, site, attributes))
            else:
                origin = (site.origin,) if site.kind == "from" else ()
                found.append(self._read(module, (*origin, *attributes)))
        return found

    def dotted(self, code: Code, calls: bool = True) -> str:
        """Return the outside name that code stands for, or nothing."""
        found = self.stands_for(code, calls)
        if len(found) == 1 and isinstance(found[0], External):
            return found[0].name
        return ""

    def loaded(self, code: Code) -> Module | External | None:
        """Return the module that a call loads by a name in the source, if any."""
        node = code.node
        if not isinstance(node, ast.Call) or node.keywords or not node.args:
            return None
        texts = [
            each.value
            for each in node.args
            if isinstance(each, ast.Constant) and isinstance(each.value, str)
        ]
        if len(texts) != len(node.args):
            return None
        found = self.stands_for(code.part(node.func), calls=False)
        if len(found) != 1:
            return None
        if found[0] == External("importlib.import_module") and len(texts) == 1:
            return self.module(code.path, texts[0])
        place = self._loader(found[0])
        if place is None or len(texts) != 2:
            return None
        base, first = place
        file = PurePosixPath(base, texts[first]).as_posix()
        name = texts[1 - first]
        if ".." in file or file not in self.modes:
            raise RuleError(f"loads {file}, which is not a file of the repository")
        # A file with the name __main__ would also run its main program.
        if not re.fullmatch(r"[a-z]\w*", name) or name in {*self.places, *RESERVED}:
            raise RuleError(f"loads {file} under the name {name!r}")
        return Module((Place(file),), name)

    def _loader(self, found: Meaning) -> tuple[str, int] | None:
        """Return the directory that a loader function reads from, if it is one.

        The function must match one of LOADERS word for word, apart from its
        name and docstring, and the names in it must have their usual meaning.
        The number tells which argument is the file.
        """
        if not isinstance(found, Binding) or found.attributes:
            return None
        node = found.site.node
        if not isinstance(node, ast.FunctionDef):
            return None
        parameters = [each.arg for each in node.args.args]
        if len(_arguments(node.args)) != len(parameters):
            return None
        body = [ast.dump(each) for each in _body(node)]
        for names, base, form in loader_forms():
            if (parameters, body) != (names, form):
                continue
            code = Code(found.path, self.source(found.path).scope, node)
            usual = ("importlib", "sys", "builtins.str", "builtins.RuntimeError")
            if node.decorator_list or node.args.defaults:
                return None
            for each in usual:
                name = ast.Name(each.rpartition(".")[2], ast.Load())
                if self.dotted(code.part(name), calls=False) != each:
                    return None
            place = self.directory(code.part(ast.Name(base, ast.Load())))
            return None if place is None else (place, names.index("name") ^ 1)
        return None

    def directory(self, code: Code) -> str | None:
        """Return the path in the repository that code computes from __file__."""
        # What is done to the path of the file, in reverse.
        changes: list[str | int] = []
        seen: set[Code] = set()
        while code not in seen:
            seen.add(code)
            node = code.node
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                name = node.right
                if not isinstance(name, ast.Constant) or not isinstance(
                    name.value, str
                ):
                    return None
                changes.append(name.value)
                code = code.part(node.left)
            elif isinstance(node, ast.Subscript) and isinstance(
                node.slice, ast.Constant
            ):
                parents, index = node.value, node.slice.value
                if not isinstance(parents, ast.Attribute) or parents.attr != "parents":
                    return None
                if not isinstance(index, int):
                    return None
                changes.append(index)
                code = code.part(parents.value)
            elif isinstance(node, ast.Attribute) and node.attr == "parent":
                changes.append(0)
                code = code.part(node.value)
            elif isinstance(node, ast.Call):
                function = node.func
                if isinstance(function, ast.Attribute) and function.attr == "resolve":
                    code = code.part(function.value)
                elif self.dotted(code.part(function), calls=False) != "pathlib.Path":
                    return None
                elif [ast.unparse(each) for each in node.args] != ["__file__"]:
                    return None
                else:
                    return self._changed(PurePosixPath(code.path), changes)
            else:
                found = self.stands_for(code, calls=False)
                if len(found) != 1 or not isinstance(found[0], Binding):
                    return None
                if found[0].attributes or found[0].site.kind != "value":
                    return None
                code = found[0].code
        return None

    def _changed(self, place: PurePosixPath, changes: list[str | int]) -> str | None:
        """Return the path that is left after going up and down directories."""
        for each in reversed(changes):
            if isinstance(each, str):
                place = place / each
            elif each in range(len(place.parents)):
                place = place.parents[each]
            else:
                return None
        return None if place.is_absolute() or ".." in place.parts else str(place)

    def directories(self, code: Code) -> list[str | None]:
        """Return each directory that an entry of sys.path can stand for."""
        node = code.node
        if isinstance(node, ast.Call) and len(node.args) == 1:
            if self.dotted(code.part(node.func)) == "builtins.str":
                code = code.part(node.args[0])
        found = self.stands_for(code)
        if len(found) == 1 and isinstance(found[0], Binding):
            each = found[0].code
            if found[0].site.kind == "part" and isinstance(
                each.node, (ast.List, ast.Tuple)
            ):
                return [self.directory(each.part(part)) for part in each.node.elts]
        return [self.directory(code)]


# Plain code computes data and touches nothing else. Every name in it stands
# for plain code of this repository or for a name in PLAIN_NAMES. So whatever
# it calls and however it is called, it can only reach and change plain data.
# It cannot reach a mark, a fixture, a collected test, a hook or a module.


@functools.cache
def standard(name: str) -> object:
    """Return the object of Python that a name in PLAIN_NAMES stands for.

    Return None if its package is not installed.
    """
    parts = name.split(".")
    for end in range(len(parts) - 1, 0, -1):
        with contextlib.suppress(ImportError):
            module = importlib.import_module(".".join(parts[:end]))
            return operator.attrgetter(".".join(parts[end:]))(module)
    return None


@functools.cache
def is_inner_module(name: str) -> bool:
    """Return whether importing a name can load an outside module without an entry.

    The installed packages may be missing where this check runs. So a name in one
    counts as a module, unless it is a class or these rules know it.
    """
    outer, _, last = name.rpartition(".")
    if name in STANDARD_MODULES | PACKAGE_MODULES:
        return False
    if outer in PACKAGE_MODULES:
        known = PLAIN_NAMES | DECORATORS | STORING | {"pytest.fixture", "pytest.mark"}
        return not last[0].isupper() and name not in known
    if last.startswith("_"):
        return True
    with contextlib.suppress(ImportError):
        return importlib.util.find_spec(name) is not None
    return False


@functools.cache
def exposed_attributes() -> frozenset[str]:
    """Return the attributes of standard types that plain code may not use.

    Among them are those that lead from a function, a generator, a traceback or
    a path to the names of a module, and those that change a file.
    """
    values = [*vars(builtins).values(), *vars(types).values()]
    values += [standard(name) for name in sorted(PLAIN_NAMES - {"builtins.__file__"})]
    # What the listed functions return.
    values += [re.Pattern, re.Match, dataclasses.Field, type(hashlib.sha256())]
    values += [type(functools.cache(len)), contextlib._GeneratorContextManager]
    values += [io.TextIOWrapper, io.BufferedReader, io.FileIO, enum.EnumType]
    kinds = [each if isinstance(each, type) else type(each) for each in values]
    found = {name for kind in kinds for name in dir(kind)}
    # An enumeration does not show all of its attributes to dir.
    found.update(type.__dir__(enum.IntFlag))
    # Some objects have more attributes than their type.
    made: list[Any] = [functools.cached_property(len), functools.cache(len)]
    made += [contextlib.contextmanager(iter)(()), NewType("Made", int), re.ASCII]
    made += [enum.auto(), random.Random(0), json.JSONDecodeError("", "", 0)]
    found |= {name for each in made for name in vars(each)} | VERSION_ATTRIBUTES
    return frozenset(found - PLAIN_ATTRIBUTES - SPECIAL_NAMES)


def check_listed(name: str, use: str) -> tuple[str, ...]:
    """Check how plain code uses an outside name.

    Return the attributes that it reads from the listed object.
    """
    parts = name.split(".")
    ends = [
        end for end in range(2, len(parts) + 1) if ".".join(parts[:end]) in PLAIN_NAMES
    ]
    if not ends:
        raise RuleError(f"uses {name}, which is not plain")
    known, rest = ".".join(parts[: ends[-1]]), parts[ends[-1] :]
    uses, how = PLAIN_USES.get(known, ({use}, ""))
    if use not in uses or (how and rest):
        raise RuleError(f"may use {known} only {how}")
    # Another name for a class of Python could be used to change the class.
    renamed = use == "value" and not rest and parts[0] != "builtins"
    if (
        use == "store"
        or (renamed and isinstance(standard(known), type))
        # copy.copy and dataclasses.replace use no file. Path.replace does.
        or (rest and (use == "rename" or FILE_ATTRIBUTES & {*rest}))
        or (use == "base" and (rest or known not in BASES | PLAIN_BASES))
    ):
        raise RuleError(f"may not use {name} like this")
    return tuple(rest)


@dataclasses.dataclass(frozen=True)
class Use:
    """A name that plain code uses, with the scopes that it can come from."""

    path: str
    owners: tuple[Scope, ...]
    name: str
    attributes: tuple[str, ...]
    # value, type, base, store, or a call: read could open a file only to read
    # it, wrap is a decorator that is called with one value, rename could move
    # a file, and call is any other one.
    kind: str


@dataclasses.dataclass(eq=False)
class Plain:
    """What a piece of code uses, as far as its own text shows."""

    # The first thing in it that is never plain.
    problem: str = ""
    # The names from outside the code, as in Use, in the order of the text.
    uses: dict[tuple[tuple[Scope, ...], str, tuple[str, ...], str], None] = (
        dataclasses.field(default_factory=dict)
    )
    annotations: list[tuple[Scope, ast.expr]] = dataclasses.field(default_factory=list)
    # Its classes, and whether each has a member if it is an enumeration.
    classes: list[tuple[Scope, ast.ClassDef, bool]] = dataclasses.field(
        default_factory=list
    )
    # The attributes that it uses on values.
    attributes: set[str] = dataclasses.field(default_factory=set)
    # Whether a function in it has an import statement.
    imports: bool = False


class PlainReader:
    """Read a piece of code against the rules for plain code."""

    def __init__(self, source: Source, node: ast.AST, scope: Scope) -> None:
        """Read the code."""
        self.source = source
        self.found = Plain()
        # The scopes of the functions, classes and comprehensions in it.
        self.inside: set[Scope] = set()
        # The scopes of __init__ methods that set up an object of their class.
        self.starting: set[Scope] = set()
        self._visit(node, scope)

    def _refuse(self, node: ast.AST, reason: str) -> None:
        """Keep the first reason why the code is not plain."""
        if not self.found.problem:
            self.found.problem = f"line {getattr(node, 'lineno', '?')}: {reason}"

    def _visit(self, node: ast.AST, scope: Scope, use: str = "value") -> None:
        """Read one statement or expression."""
        part: ast.AST | None
        if isinstance(node, (ast.Name, ast.Attribute)):
            self._name(node, scope, use)
        elif isinstance(node, ast.Call):
            self._call(node, scope, use)
        elif isinstance(node, (ast.FunctionDef, ast.Lambda, ast.ClassDef)):
            self._definition(node, scope)
        elif isinstance(node, COMPREHENSIONS):
            self._comprehension(node, scope)
        elif isinstance(node, ast.AnnAssign):
            self.found.annotations.append((scope, node.annotation))
            for part in (node.target, node.value):
                if part is not None:
                    self._visit(part, scope)
        elif isinstance(node, ast.AugAssign):
            if isinstance(node.target, ast.Name):
                self._use(node.target.id, (), scope, "value", node)
            self._visit(node.target, scope)
            self._visit(node.value, scope)
        elif isinstance(node, ast.ExceptHandler):
            self._binds(node, node.name)
            for part in self._options(node.type):
                self._visit(part, scope, "type")
            for part in node.body:
                self._visit(part, scope)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            # Loading checks what a function imports when it runs.
            self.found.imports = True
            if scope.kind != "function" or node.names[0].name == "*":
                self._refuse(node, "an import outside a function is not plain")
        elif isinstance(node, PLAIN_NODES):
            if isinstance(node, (ast.MatchAs, ast.MatchStar)):
                self._binds(node, node.name)
            for part in ast.iter_child_nodes(node):
                self._visit(part, scope)
        else:
            self._refuse(node, f"{type(node).__name__} is not plain code")

    def _options(self, node: ast.expr | None) -> list[ast.expr]:
        """Return the types in an except clause or in a call of isinstance."""
        if isinstance(node, ast.Tuple):
            return node.elts
        return [] if node is None else [node]

    def _binds(self, node: ast.AST, name: str | None) -> None:
        """Refuse a name that changes how Python or pytest treats an object."""
        if name and name.startswith("__") and name not in SPECIAL_NAMES:
            self._refuse(node, f"binds {name}")

    def _use(
        self,
        name: str,
        attributes: tuple[str, ...],
        scope: Scope,
        use: str,
        node: ast.AST,
    ) -> None:
        """Record a name, unless its value is made inside the code."""
        owners = scope.owners(name)
        kinds = {kind for owner in owners for kind in owner.kinds(name)}
        # A class body can read a builtin before it binds the name.
        builtin = scope in owners and scope.kind == "class" and hasattr(builtins, name)
        if (
            kinds
            and self.inside.issuperset(owners)
            and not kinds & {"from", "import"}
            and not builtin
        ):
            if name.startswith("__") and name not in SPECIAL_NAMES:
                self._refuse(node, f"{name} is not plain")
            if use == "rename":
                self._refuse(node, f"may use a file: {ast.unparse(node)}")
            self.found.attributes.update(attributes)
        else:
            self.found.uses[owners, name, attributes, use] = None

    def _name(
        self, node: ast.Name | ast.Attribute, scope: Scope, use: str = "value"
    ) -> None:
        """Read a name and the attributes that follow it."""
        base, attributes = _split(node)
        for name in attributes:
            if name.startswith("__") and name not in PLAIN_ATTRIBUTES | SPECIAL_NAMES:
                self._refuse(node, f"the attribute {name} is not plain")
        # Called in another way, __init__ sets the attributes of any object.
        if "__init__" in attributes and not (
            scope in self.starting
            and ast.unparse(node) == "super().__init__"
            and not scope.owners("super")
        ):
            self._refuse(node, "uses __init__ of an object that exists")
        called = use in {"call", "read", "wrap"}
        if not isinstance(node.ctx, ast.Load):
            use = "store"
            # Python makes code from the name of a dataclass field.
            if attributes[-1:] == ("name",):
                self._refuse(node, "sets the attribute name")
        elif FILE_ATTRIBUTES & {*attributes[: -1 if called else None]}:
            use = "rename"
        if not isinstance(base, ast.Name):
            if use == "rename":
                self._refuse(node, f"may use a file: {ast.unparse(node)}")
            self._visit(base, scope)
            self.found.attributes.update(attributes)
        elif use == "store" and not attributes:
            self._binds(node, base.id)
        else:
            self._use(base.id, attributes, scope, use, node)

    def _call(self, node: ast.Call, scope: Scope, place: str) -> None:
        """Read a call. The kind of its use tells what its arguments allow."""
        function = node.func
        name = getattr(function, "attr", getattr(function, "id", ""))
        use = "call"
        starred = any(isinstance(each, ast.Starred) for each in node.args)
        modes = [each.value for each in node.keywords if each.arg in {"mode", None}]
        modes += node.args[1:2]
        if name == "replace" and (starred or len(node.args) < 2):
            use = "rename"
        elif name == "copy" and (node.args or node.keywords):
            use = "rename"
        elif place == "call":
            single = len(node.args) == 1 and not starred and not node.keywords
            use = "wrap" if single else "call"
        elif not starred and all(
            isinstance(mode, ast.Constant) and mode.value in READING_MODES
            for mode in modes
        ):
            use = "read"
        if isinstance(function, (ast.Name, ast.Attribute)):
            self._name(function, scope, use)
        else:
            self._visit(function, scope)
        tests_type = isinstance(function, ast.Name) and not scope.owners(name)
        tests_type = tests_type and name in {"isinstance", "issubclass"}
        for index, argument in enumerate(node.args):
            if tests_type and index == 1:
                for part in self._options(argument):
                    self._visit(part, scope, "type")
            else:
                self._visit(argument, scope)
        for keyword in node.keywords:
            self._visit(keyword.value, scope)

    def _definition(
        self, node: ast.FunctionDef | ast.Lambda | ast.ClassDef, scope: Scope
    ) -> None:
        """Read a function or a class with everything in it."""
        part: ast.AST
        inner = self.source.scopes[node]
        self.inside.add(inner)
        if isinstance(node, ast.Lambda):
            for part in _outer_parts(node):
                self._visit(part, scope)
            self._visit(node.body, inner)
            return
        self._binds(node, node.name)
        if node.type_params or getattr(node, "keywords", None):
            self._refuse(node, "type parameters and class keywords are not plain")
        for part in node.decorator_list:
            self._visit(part, scope, "call")
        if isinstance(node, ast.ClassDef):
            self.found.classes.append((scope, node, _has_member(node, inner)))
            for part in node.bases:
                self._visit(part, scope, "base")
        else:
            first = [each.arg for each in (*node.args.posonlyargs, *node.args.args)][:1]
            if node.name == "__init__" and scope.kind == "class" and first:
                # The method gets only new objects if nothing else can call it.
                if not node.decorator_list and len(inner.sites[first[0]]) == 1:
                    self.starting.add(inner)
            for part in _outer_parts(node):
                if part not in node.decorator_list:
                    self._visit(part, scope)
            self.found.annotations += [(scope, each) for each in _annotations(node)]
        for part in node.body:
            self._visit(part, inner)

    def _comprehension(self, node: ast.expr, scope: Scope) -> None:
        """Read a comprehension; its first iterable belongs to the scope around it."""
        inner = self.source.scopes[node]
        self.inside.add(inner)
        for index, generator in enumerate(getattr(node, "generators", ())):
            if generator.is_async:
                self._refuse(node, "asynchronous code is not plain")
            self._visit(generator.iter, inner if index else scope)
            for part in (generator.target, *generator.ifs):
                self._visit(part, inner)
        for part in _elements(node):
            self._visit(part, inner)


class PlainCode(Names):
    """Which code of a commit is plain."""

    def __init__(self, root: Path, commit: str) -> None:
        """Start without any known code."""
        super().__init__(root, commit)
        # Why code is not plain, or an empty string if it is.
        self.problems: dict[Code | Use, str] = {}
        # The names that plain code uses, and the code that each stands for.
        self.needs: dict[Code | Use, list[Code | Use]] = {}
        # The attributes that code uses on values.
        self.attributes: dict[Code | Use, set[str]] = {}
        self.types: set[tuple[Code, bool]] = set()

    def problem(self, code: Code | Use) -> str:
        """Explain why code is not plain, or return an empty string.

        Code is plain if its own text is, and all code that it names is. That
        takes in the constructor, methods, properties, defaults and decorators
        of a class or function it names, so it does not matter which of them
        run, or when.
        """
        if code in self.problems:
            return self.problems[code]
        users: dict[Code | Use, list[Code | Use]] = {}
        failed: list[Code | Use] = []

        def step(each: Code | Use) -> list[Code | Use]:
            if each not in self.problems:
                try:
                    if isinstance(each, Code):
                        self.needs[each] = self._read_code(each)
                    else:
                        self.needs[each] = self._read_use(each)
                except RuleError as error:
                    self.problems[each] = f"{each.path} {error}"
                else:
                    for part in self.needs[each]:
                        users.setdefault(part, []).append(each)
                    return self.needs[each]
            if self.problems[each]:
                failed.append(each)
            return []

        explored = reach([code], step)
        self._spread(failed, users)
        # The attributes come last, because that can read many more files.
        for each in explored:
            if each not in self.problems:
                try:
                    self._check_attributes(self.attributes[each])
                except RuleError as error:
                    self.problems[each] = f"{each.path} {error}"
                    failed.append(each)
        self._spread(failed, users)
        for each in explored:
            self.problems.setdefault(each, "")
        return self.problems[code]

    def _spread(
        self, failed: list[Code | Use], users: dict[Code | Use, list[Code | Use]]
    ) -> None:
        """Mark what relies on code that is not plain: it is not plain either."""
        while failed:
            part = failed.pop()
            for user in users.get(part, ()):
                if not self.problems.get(user):
                    self.problems[user] = self.problems[part]
                    failed.append(user)

    def _read_code(self, code: Code) -> list[Code | Use]:
        """Return the names that plain code uses, or refuse its own text."""
        source = self.source(code.path)
        if code.node not in source.plain:
            reader = PlainReader(source, code.node, code.scope)
            source.plain[code.node] = reader.found
        plain = source.plain[code.node]
        if plain.problem:
            raise RuleError(plain.problem)
        self.attributes[code] = plain.attributes
        for scope, node, member in plain.classes:
            self._check_class(code.part(node, scope), member)
        annotations = [code.part(node, scope) for scope, node in plain.annotations]
        return [
            *(Use(code.path, *use) for use in plain.uses),
            *(each for each in annotations if not self.is_annotation(each)),
        ]

    def _read_use(self, use: Use) -> list[Code | Use]:
        """Return the code that a name stands for, or refuse how it is used."""
        needs: list[Code | Use] = []
        attributes: set[str] = set()
        for found in self.lookup(use.path, use.owners, use.name, use.attributes):
            if isinstance(found, External):
                attributes.update(check_listed(found.name, use.kind))
                continue
            if isinstance(found, Module):
                raise RuleError(f"uses the module {use.name}")
            kind = found.site.kind
            if kind not in {*VALUES, "def", "class", "declared", "deleted"}:
                raise RuleError(f"uses {use.name}, which is not plain")
            if self.is_collected(found):
                reason = "which pytest collects"
                raise RuleError(f"uses {use.name}, {reason}")
            if self.is_hook(found):
                raise RuleError(f"uses the hook {found.name}")
            # The first rebinds a name of a module. The second may move a file,
            # unless a function of the repository has that name.
            if (use.kind == "store" and not found.attributes) or (
                use.kind == "rename" and found.attributes
            ):
                raise RuleError(f"may change {'.'.join((use.name, *use.attributes))}")
            attributes.update(found.attributes)
            if kind not in {"declared", "deleted"}:
                needs.append(found.code)
        self.attributes[use] = attributes
        return needs

    def _check_class(self, code: Code, member: bool) -> None:
        """Refuse an enumeration that makes a new class when it is called.

        Python does that if the enumeration has no members, and the caller names
        the attributes of the new class by a text.
        """
        bases = self.bases(code)
        own = [each for each in bases if not isinstance(each, External)]
        for each in own:
            if not isinstance(each, Binding) or each.site.kind != "class":
                raise RuleError("inherits from a class without a class statement")
        roots = {getattr(e, "name", "") for each in bases for e in self.bases_of(each)}
        if "unknown" in roots or any(getattr(each, "attributes", ()) for each in own):
            raise RuleError("inherits from a class without a class statement")
        if roots & PLAIN_BASES and (own or not member):
            raise RuleError("has an enumeration without a constant or with other bases")

    def bases(self, code: Code) -> list[Meaning]:
        """Return what the base classes in a class statement stand for."""
        found: list[Meaning] = []
        for base in getattr(code.node, "bases", ()):
            part = base.value if isinstance(base, ast.Subscript) else base
            found += self.stands_for(code.part(part)) or [External("unknown")]
        return found

    def bases_of(self, found: Meaning) -> list[Meaning]:
        """Return a class and everything that it inherits from."""

        def step(each: Meaning) -> list[Meaning]:
            return self.bases(each.code) if isinstance(each, Binding) else []

        return reach([found], step)

    def is_collected(self, found: Binding) -> bool:
        """Return whether pytest collects a function or class of a host test.

        So does a class that a test class inherits from. Plain code could give
        one a new signature or a pytest_generate_tests method.
        """
        if found.path not in HOST_TESTS or found.site.kind not in {"class", "def"}:
            return False
        classes = self.source(found.path).test_classes
        return found.name.startswith(COLLECTED) or found.name in classes

    def is_hook(self, found: Binding) -> bool:
        """Return whether pytest calls a function of a conftest.py as a hook.

        Plain code could give one the options that Hook refuses in a decorator.
        """
        file = PurePosixPath(found.path).name
        return file == "conftest.py" and found.name.startswith("pytest_")

    def _check_attributes(self, attributes: set[str]) -> None:
        """Refuse an attribute that plain code may not use on a value."""
        for each in sorted(attributes - PLAIN_ATTRIBUTES - SPECIAL_NAMES):
            if each in exposed_attributes() or not self.defines(each):
                raise RuleError(f"uses the attribute {each}, which is not plain")

    def files_of(self, code: Code) -> set[str]:
        """Return the files whose code plain code relies on."""
        found = reach([code], lambda each: self.needs.get(each, []))
        return {each.path for each in found}

    def is_annotation(self, code: Code) -> bool:
        """Return whether an annotation runs no code of the repository."""
        return bool(self.stands_for(code)) or self.is_type(code)

    def is_type(self, code: Code) -> bool:
        """Return whether code only names and combines types."""

        def step(item: tuple[Code, bool]) -> list[tuple[Code, bool]]:
            if item in self.types:
                return []
            # Only the arguments of a type may be a list or a tuple.
            part, argument = item
            node = part.node
            if isinstance(node, ast.Constant):
                return []
            if isinstance(node, (ast.Tuple, ast.List)) and argument:
                return [(part.part(each), True) for each in node.elts]
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
                return [(part.part(each), False) for each in (node.left, node.right)]
            if isinstance(node, ast.Subscript) and _dotted(node.value):
                return [(part.part(node.value), False), (part.part(node.slice), True)]
            found = self.stands_for(part)
            if not found:
                raise RuleError("is not a type")
            return [each for name in found for each in self._type_of(name)]

        try:
            self.types.update(reach([(code, False)], step))
        except RuleError:
            return False
        return True

    def _type_of(self, found: Meaning) -> list[tuple[Code, bool]]:
        """Return the code that makes a name a type, or refuse another name."""
        if isinstance(found, External):
            if found.name.rpartition(".")[2][0].isupper() or found.name in SMALL_TYPES:
                return []
        elif isinstance(found, Binding) and not found.attributes:
            if found.site.kind == "class":
                return []
            if found.site.kind in {"value", "alias"}:
                return [(found.code, False)]
        raise RuleError("is not a type")


@dataclasses.dataclass
class Stored:
    """What values hold besides plain data."""

    marks: set[str] = dataclasses.field(default_factory=set)
    # Whether one is a function, class, module or mark, or holds one.
    foreign: bool = False
    # The files that they load by their path.
    loads: set[str] = dataclasses.field(default_factory=set)
    # The files whose code computes the plain data in them.
    sources: set[str] = dataclasses.field(default_factory=set)


class Commit(PlainCode):
    """What loading and collecting a host test of a commit can run."""

    def __init__(self, root: Path, commit: str) -> None:
        """Start without any checked file."""
        super().__init__(root, commit)
        # The files that were checked, and why some were refused.
        self.loads: dict[str, Loading] = {}
        self.refusals: dict[str, str] = {}

    def stored(self, codes: Iterable[Code], use: str = "kept") -> Stored:
        """Read values that are evaluated while a file is loaded.

        Each value is plain, or it holds marks, parameters or names of other
        code in new lists, tuples and dictionaries. Making it runs no code
        that is not plain, gives no such object to plain code and changes no
        object that has another name.

        The use is kept if the file only stores the value, value if pytest gets
        it as a parameter, and marks if it is the marks argument of a
        parameter. The last two also follow the names in the value.
        """
        found = Stored()
        start = [(code, use) for code in codes]
        reach(start, lambda each: self._read_value(each[0], each[1], found))
        return found

    def _read_value(
        self, code: Code, use: str, found: Stored
    ) -> list[tuple[Code, str]]:
        """Read one part of a value, and return the parts to read next."""
        problem = self.problem(code)
        if not problem:
            if use != "kept":
                found.sources |= self.files_of(code)
            return []
        node = code.node
        if isinstance(node, (ast.Name, ast.Attribute)):
            names = self.read_from(code)
            if not names:
                raise RuleError(problem)
            base = code.part(_split(node)[0])
            further = [(base, "kept")] if isinstance(base.node, ast.Call) else []
            for name in names:
                further += self._read_name(name, use, found, problem)
            return further
        if isinstance(node, ast.Call):
            return self._read_call(code, node, use, found, problem)
        if isinstance(node, (ast.List, ast.Tuple)):
            return [(code.part(each), use) for each in node.elts]
        if isinstance(node, ast.Dict) and use != "marks":
            keys = [code.part(each) for each in node.keys if each is not None]
            if len(keys) < len(node.keys) or any(map(self.problem, keys)):
                raise RuleError(problem)
            return [(code.part(each), use) for each in node.values]
        if isinstance(node, ast.Starred) and self.is_list(code.part(node.value)):
            return [(code.part(node.value), use)]
        if isinstance(node, ast.BinOp) and self.is_list(code):
            return [(code.part(node.left), use), (code.part(node.right), use)]
        if isinstance(node, ast.IfExp):
            self.check_plain([code.part(node.test)])
            return [(code.part(node.body), use), (code.part(node.orelse), use)]
        if isinstance(node, (ast.ListComp, ast.GeneratorExp)):
            inner = self.source(code.path).scopes[node]
            for index, each in enumerate(node.generators):
                self.check_plain([code.part(each.iter, inner if index else code.scope)])
                self.check_plain(code.part(e, inner) for e in (each.target, *each.ifs))
            return [(code.part(node.elt, inner), use)]
        if use != "marks" and (isinstance(node, ast.Lambda) or self.is_type(code)):
            found.foreign = True
            return [(code.part(each), "kept") for each in _outer_parts(node)]
        raise RuleError(problem)

    def _read_name(
        self, name: Meaning, use: str, found: Stored, problem: str
    ) -> list[tuple[Code, str]]:
        """Read what a name in a value stands for."""
        if isinstance(name, External) and (mark := _mark_name(name.name)):
            if "." in mark:
                raise RuleError(problem)
            found.marks.add(mark)
            found.foreign |= use != "marks"
            return []
        if isinstance(name, Binding):
            kind = name.site.kind
            if name.attributes or kind in {"parameter", "other"}:
                raise RuleError(problem)
            if kind in {"declared", "deleted"} or (kind in VALUES and use == "kept"):
                return []
            if kind in VALUES:
                return [(name.code, use)]
        if use == "marks":
            raise RuleError(problem)
        found.foreign = True
        return []

    def _read_call(
        self, code: Code, node: ast.Call, use: str, found: Stored, problem: str
    ) -> list[tuple[Code, str]]:
        """Read a call that only stores its arguments, or that loads a file."""
        name = self.dotted(code.part(node.func))
        keywords = _keywords(node)
        if "**" in keywords or any(isinstance(e, ast.Starred) for e in node.args):
            raise RuleError(problem)
        values = [code.part(each) for each in (*node.args, *keywords.values())]
        if (mark := _mark_name(name)) and "." not in mark:
            # A mark that is called with one function marks the function.
            if len(values) == len(node.args) == 1 and not isinstance(
                node.args[0], DATA
            ):
                raise RuleError(f"may mark {ast.unparse(node.args[0])}")
            found.marks.add(mark)
            found.foreign |= use != "marks"
            return [(each, "kept") for each in values]
        if name == "builtins.getattr" and len(values) == len(node.args) == 2:
            # A mark whose name is computed counts as one that no host test has.
            if self.dotted(values[0]) == "pytest.mark":
                found.marks.add(ast.unparse(node))
                found.foreign |= use != "marks"
                return [(values[1], "kept")]
        if use == "marks":
            raise RuleError(problem)
        if name == "pytest.param" and use == "value":
            given = [(code.part(each), "value") for each in node.args]
            named = {"marks": "marks"}
            return given + [
                (code.part(each), named.get(key, "kept"))
                for key, each in keywords.items()
            ]
        if (module := self.loaded(code)) is not None:
            found.loads.update(module.files if isinstance(module, Module) else ())
            values = []
        elif name not in STORING:
            raise RuleError(problem)
        found.foreign = True
        return [(each, "kept") for each in values]

    def check_plain(self, codes: Iterable[Code]) -> None:
        """Refuse code that is not plain."""
        for code in codes:
            if problem := self.problem(code):
                raise RuleError(problem)

    def parameters(self, values: Iterable[Code], names: Iterable[Code]) -> Stored:
        """Check the parameters of a test or a fixture, and what names them."""
        found = self.stored(values, "value")
        if hidden := sorted(found.marks - HOST_MARKS):
            raise RuleError(f"brings the marks {', '.join(hidden)}")
        for code in names:
            self.check_plain([code])
            # pytest gives each value to a function that names them.
            if found.foreign and not isinstance(code.node, DATA):
                raise RuleError("names parameters that are not plain by a function")
        return found

    def is_list(self, code: Code) -> bool:
        """Return whether code always gives a list or a tuple of Python."""

        def step(part: Code) -> list[Code]:
            node = part.node
            if isinstance(node, (ast.List, ast.ListComp, ast.Tuple)):
                return []
            if isinstance(node, ast.IfExp):
                return [part.part(node.body), part.part(node.orelse)]
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                return [part.part(node.left), part.part(node.right)]
            values: list[Code] = []
            for each in self.stands_for(part):
                if not isinstance(each, Binding) or each.attributes:
                    raise RuleError("is not a list")
                if each.site.kind == "value":
                    values.append(each.code)
                elif each.site.kind != "added":
                    raise RuleError("is not a list")
            if not values:
                raise RuleError("is not a list")
            return values

        try:
            reach([code], step)
        except RuleError:
            return False
        return True

    def objects(self, start: Meaning) -> list[Meaning]:
        """Return what a name stands for, through every other name for it."""

        def step(each: Meaning) -> list[Meaning]:
            if not isinstance(each, Binding) or each.attributes:
                return []
            if each.site.kind not in {"value", "shared"}:
                return []
            parts = [each.code]
            for part in parts:
                if isinstance(part.node, ast.IfExp):
                    parts += [part.part(part.node.body), part.part(part.node.orelse)]
            return [found for part in parts for found in self.read_from(part)]

        return reach([start], step)

    def fixture(self, found: Meaning) -> Code | None:
        """Return the decorator that makes a function a fixture, if any."""
        if not isinstance(found, Binding) or not isinstance(found.site.node, FUNCTIONS):
            return None
        for decorator in found.site.node.decorator_list:
            code = found.code.part(decorator)
            if self.dotted(code.part(_function(decorator))) == "pytest.fixture":
                if len(found.site.node.decorator_list) > 1:
                    raise RuleError(f"{found.path} decorates the fixture {found.name}")
                return code
        return None

    def is_base(self, found: Meaning) -> bool:
        """Return whether inheriting from a class runs no code of it."""
        return all(
            each.name in BASES
            if isinstance(each, External)
            else isinstance(each, Binding)
            and each.site.kind == "class"
            and not each.attributes
            for each in self.bases_of(found)
        )

    def check_brought(self, name: Meaning) -> None:
        """Refuse a name that gives a host test a fixture or tests from elsewhere."""
        for found in self.objects(name):
            if self.fixture(found) is not None:
                raise RuleError("binds a fixture of another file")
            for each in self.bases_of(found):
                # pytest collects a test case whatever its name is.
                if isinstance(each, External) and re.match(
                    r"unittest\.(?!mock)", each.name
                ):
                    raise RuleError("binds a test case")
            if isinstance(found, Binding) and (
                found.attributes or found.site.kind not in {*VALUES, "def", "class"}
            ):
                self.check_plain([found.code])

    def is_mark(self, found: Meaning) -> bool:
        """Return whether a name stands for a mark."""
        if not isinstance(found, Binding) or found.site.kind != "value":
            return False
        node = found.site.node
        function = node.func if isinstance(node, ast.Call) else node
        mark = _mark_name(self.dotted(found.code.part(function)))
        return not found.attributes and mark.isidentifier()

    def is_wrapper(self, found: Meaning, called: bool) -> bool:
        """Return whether a decorator only defines and returns a function.

        A decorator that is called first returns such a function in turn.
        """
        if not isinstance(found, Binding):
            return False
        node = found.site.node
        if not isinstance(node, ast.FunctionDef):
            return False
        if found.attributes:
            # @name.setter of a property only keeps the function.
            known = [f"{node.name}.{each}" for each in ("deleter", "getter", "setter")]
            return ".".join((node.name, *found.attributes)) in known and all(
                _dotted(each) in known
                or self.dotted(found.code.part(each)) == "builtins.property"
                for each in node.decorator_list or [ast.Constant(None)]
            )
        for level in range(1 + called):
            scope = self.source(found.path).scopes[node]
            *definitions, last = _body(node) or [ast.Pass()]
            inner = {
                each.name: each for each in definitions if isinstance(each, FUNCTIONS)
            }
            result = last.value if isinstance(last, ast.Return) else None
            if (
                node.decorator_list
                or len(inner) != len(definitions)
                or not isinstance(result, ast.Name)
                or result.id not in inner
                or not all(
                    self._wraps(found.code.part(e, scope), e) for e in inner.values()
                )
            ):
                return False
            following = inner[result.id]
            if level < called:
                if not isinstance(following, ast.FunctionDef):
                    return False
                node = following
        return True

    def _wraps(self, code: Code, node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        """Return whether defining a function runs only functools.wraps."""
        return (
            list(_outer_parts(node)) == node.decorator_list
            and all(self.is_annotation(code.part(each)) for each in _annotations(node))
            and all(
                isinstance(each, ast.Call)
                and self.dotted(code.part(each.func)) == "functools.wraps"
                and [isinstance(argument, ast.Name) for argument in each.args] == [True]
                and not each.keywords
                for each in node.decorator_list
            )
        )

    def loaded_by(self, files: Iterable[str]) -> list[str]:
        """Check files and everything that they load, and return all of them."""

        def step(path: str) -> list[str]:
            if path not in self.loads and path not in self.refusals:
                try:
                    self.loads[path] = Loading(self, path)
                except RuleError as error:
                    self.refusals[path] = str(error)
            if path in self.refusals:
                raise RuleError(self.refusals[path])
            return [*sorted(self.loads[path].files), *self.above("__init__.py", path)]

        return reach(sorted(files), step)

    def uses_pytest(self, path: str, files: Iterable[str] = ()) -> bool:
        """Return whether a file loads pytest anywhere, also in code that never runs.

        It can do so by an import statement, or by a call that gets the name in a
        text. The files are all that are loaded together with this one. Without
        them, only the file itself and what it loads count.
        """
        source = self.source(path)
        try:
            if source.named_pytest:
                Calls(self, files or self.loaded_by([path])).check(path)
        except RuleError:
            return True
        return source.imports_pytest

    def check_sources(self, path: str, sources: Iterable[str]) -> None:
        """Refuse parameters from another file that has to do with pytest.

        Neither that file nor a file that it loads may load pytest anywhere.
        """
        for source in sorted({*sources} - {path}):
            files = self.loaded_by([source])
            for each in files:
                if self.uses_pytest(each, files):
                    reason = f"{each} uses pytest"
                    raise RuleError(f"{path} takes data from {source}: {reason}")

    def check_fixtures(
        self, path: str, requested: set[str], beside: set[str], own: set[str]
    ) -> None:
        """Check the conftest.py files above a test and the fixtures that it gets.

        The first two sets come from _requested_fixtures. own names the fixtures
        of the test file. They do not hide what the fixtures of a conftest.py
        request.
        """
        fixtures: dict[str, list[tuple[Meaning, Code]]] = {}
        wanted = set(requested)
        for file in self.above("conftest.py", path):
            source = self.source(file)
            for name in source.scope.sites:
                if name in IGNORE_LISTS:
                    raise RuleError(f"{file} sets {name}")
                if name.startswith("pytest_"):
                    Hook(self, file, name).check()
                elif name in SPECIAL_NAMES or not name.startswith("__"):
                    for found in self.lookup(file, (source.scope,), name):
                        for each in self.objects(found):
                            if (decorator := self.fixture(each)) is not None:
                                label, auto = self._registered(name, decorator)
                                fixtures.setdefault(label, []).append((each, decorator))
                                wanted |= {label} if auto else set()

        known = {*PYTEST_FIXTURES, *fixtures}

        def step(name: str) -> list[str]:
            if name not in known | own:
                raise RuleError(f"no fixture {name} is known")
            needs = [*PYTEST_FIXTURES.get(name, ())]
            for found, decorator in fixtures.get(name, ()):
                values = _keywords(decorator.node)
                params, ids = (
                    [
                        decorator.part(each)
                        for key, each in values.items()
                        if key == kind
                    ]
                    for kind in ("params", "ids")
                )
                try:
                    sources = self.parameters(params, ids).sources
                except RuleError as error:
                    raise RuleError(f"the fixture {name} {error}") from error
                self.check_sources(decorator.path, sources)
                if isinstance(found, Binding) and isinstance(
                    found.site.node, FUNCTIONS
                ):
                    needs += [each.arg for each in _arguments(found.site.node.args)]
            return needs

        reach(sorted(wanted | (beside & known)), step)

    def _registered(self, name: str, decorator: Code) -> tuple[str, bool]:
        """Return the name of a fixture, and whether every test gets it.

        Loading made sure that these arguments of pytest.fixture are constants.
        """
        given = {
            key: value.value
            for key, value in _keywords(decorator.node).items()
            if isinstance(value, ast.Constant)
        }
        return str(given.get("name") or name), bool(given.get("autouse"))

    def host_problem(self, path: str) -> str:
        """Explain why a test file is outside the rules, or return an empty string."""
        try:
            if self.hidden:
                raise RuleError(self.hidden)
            tree = self.source(path).tree
            # Not the text: a line in the file can tell Python how to decode it.
            if not host_code(self.contents[path]):
                raise RuleError(f"{path} hides what it loads, its tests or their marks")
            check_configuration(self, path)
            host = Loading(self, path, host=True)
            above = [*self.above("conftest.py", path), *self.above("__init__.py", path)]
            self.loaded_by([*host.files, *above])
            self.check_sources(path, host.sources)
            requests = _requested_fixtures(tree)
            if requests is None:
                raise RuleError(f"{path} computes the fixtures that it uses")
            own = {_fixture_name(node) or "" for node in ast.walk(tree)}
            self.check_fixtures(path, *requests, own)
        except (RuleError, RecursionError) as error:
            return str(error) or type(error).__name__
        return ""


class Loading:
    """Check what loading one file runs, and list the files that it loads.

    Only the forms below are allowed. Everything else, new syntax included, is
    refused.
    """

    def __init__(self, commit: Commit, path: str, host: bool = False) -> None:
        """Check the file."""
        self.commit = commit
        self.path = path
        # The rules are stricter for the host test itself.
        self.host = host
        self.source = commit.source(path)
        self.files: set[str] = set()
        # The files whose data goes to the tests of a host test as parameters.
        self.sources: set[str] = set()
        # The classes that it defines.
        self.classes: set[ast.AST] = set()
        # The names of a host test that were checked.
        self.brought: set[tuple[tuple[Scope, ...], str]] = set()
        self._block(self.source.tree.body, self.source.scope)

    def _block(self, statements: list[ast.stmt], scope: Scope) -> None:
        """Check every statement that a module or a class body can run."""
        for node in _iter_scope_statements(statements):
            try:
                self._statement(Code(self.path, scope, node))
            except RuleError as error:
                reason = str(error).removeprefix(f"{self.path} ")
                if not reason.startswith("line "):
                    reason = f"line {node.lineno}: {reason}"
                raise RuleError(f"{self.path} {reason}") from error

    def _statement(self, code: Code) -> None:
        """Check one statement without the blocks in it."""
        node = code.node
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if node.names[0].name == "*":
                raise RuleError("imports every name")
            self._load(node)
            for alias in node.names:
                self._bound(code, alias.asname or alias.name.partition(".")[0])
        elif isinstance(node, FUNCTIONS):
            self._function(code, node)
        elif isinstance(node, ast.ClassDef):
            self._class(code, node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            self._assignment(code, node)
        elif isinstance(node, ast.TypeAlias) and not node.type_params:
            self._bound(code, node.name.id)
            self._annotation(code.part(node.value))
        elif isinstance(node, ast.If):
            self._condition(code.part(node.test))
        elif isinstance(node, ast.Expr):
            self._expression(code.part(node.value), _added(node))
        elif isinstance(node, (ast.For, ast.Match, ast.Try, ast.While, ast.With)):
            self.commit.check_plain(code.part(each) for each in _headers(node))
            for handler in getattr(node, "handlers", ()):
                self._bound(code, handler.name or "")
        else:
            self.commit.check_plain([code])

    def _store(self, codes: Iterable[Code]) -> None:
        """Check values that the file stores."""
        self.files |= self.commit.stored(codes).loads

    def _parameters(self, values: Iterable[Code], names: Iterable[Code]) -> None:
        """Check the parameters of a test or fixture in the host test."""
        found = self.commit.parameters(values, names)
        self.files |= found.loads
        self.sources |= found.sources

    def _annotation(self, code: Code) -> None:
        """Check an annotation, which can run code when Python reads it."""
        if not self.commit.is_annotation(code):
            self.commit.check_plain([code])

    def _bound(self, code: Code, name: str) -> None:
        """Check a name that a statement binds."""
        node = code.node
        allowed = set(SPECIAL_NAMES)
        if isinstance(node, FUNCTIONS) and code.scope.kind == "class":
            allowed |= INSTANCE_NAMES
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            allowed |= {"__test__"} if node.value.value is False else set()
        if name.startswith("__") and name not in allowed:
            raise RuleError(f"binds {name}")
        makes_new = (*FUNCTIONS, ast.ClassDef, ast.TypeAlias)
        if self.host and name and not isinstance(node, makes_new):
            owners = code.scope.owners(name)
            if (owners, name) not in self.brought:
                self.brought.add((owners, name))
                for found in self.commit.lookup(self.path, owners, name):
                    self.commit.check_brought(found)

    def _load(self, node: ast.Import | ast.ImportFrom) -> None:
        """Add the files that an import loads."""
        for alias in node.names:
            found: list[Meaning] = []
            if isinstance(node, ast.Import):
                found.append(self.commit.module(self.path, alias.name))
            else:
                module = self.commit.module(self.path, node.module or "", node.level)
                found += [module, *self.commit.member(module, alias.name)]
            for each in found:
                self.files.update(each.files if isinstance(each, Module) else ())

    def _inner_imports(self, code: Code) -> None:
        """Add what the functions of plain code import when they run."""
        for each in ast.walk(code.node):
            if isinstance(each, (ast.Import, ast.ImportFrom)):
                if self.commit.problem(code):
                    return
                self._load(each)

    def _function(
        self, code: Code, node: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> None:
        """Check what defining a function runs: not its body."""
        self._bound(code, node.name)
        self._inner_imports(code)
        try:
            for each in node.decorator_list:
                self._decorator(code.part(each))
        except RuleError:
            # Another decorator may call the function, if both are plain.
            if self.commit.problem(code):
                raise
            return
        if node.type_params:
            raise RuleError(f"{node.name} has type parameters")
        defaults = [*node.args.defaults, *node.args.kw_defaults]
        self._store(code.part(each) for each in defaults if each is not None)
        for each in _annotations(node):
            self._annotation(code.part(each))

    def _class(self, code: Code, node: ast.ClassDef) -> None:
        """Check what defining a class runs."""
        self._bound(code, node.name)
        self._inner_imports(code)
        self.classes.add(node)
        # Each part of a test class counts by itself, because a decorator or a
        # statement in it could change the class or a test.
        test = self.host and node.name in self.source.test_classes
        problem = self.commit.problem(code)
        if not test and not problem:
            return
        if node.keywords or node.type_params:
            raise RuleError(f"the class {node.name} has keywords or type parameters")
        for each in node.decorator_list:
            self._decorator(code.part(each))
        for base in node.bases:
            part = base.value if isinstance(base, ast.Subscript) else base
            found = self.commit.stands_for(code.part(part))
            if not found or not all(map(self.commit.is_base, found)):
                reason = f"{node.name} inherits from {ast.unparse(base)}"
                raise RuleError(f"{reason}: {problem}" if problem else reason)
            self._annotation(code.part(base))
        self._block(node.body, self.source.scopes[node])

    def _decorator(self, code: Code) -> None:
        """Check a decorator: it stores or wraps the function without calling it."""
        node = code.node
        call = node if isinstance(node, ast.Call) else None
        function = code.part(node if call is None else call.func)
        name = self.commit.dotted(function)
        found = self.commit.stands_for(function)
        values = [] if call is None else [*call.args, *_keywords(call).values()]
        if name == "pytest.fixture":
            self._fixture(code, call)
        elif _mark_name(name):
            self._mark(code, call)
        elif found and all(self.commit.is_mark(each) for each in found) and not call:
            pass
        elif self._keeps(name, call) or (
            found and all(self.commit.is_wrapper(e, call is not None) for e in found)
        ):
            self._store(map(code.part, values))
        else:
            raise RuleError(f"has the decorator {ast.unparse(node)}")

    def _keeps(self, name: str, call: ast.Call | None) -> bool:
        """Return whether an outside decorator only keeps what it gets."""
        if call is None or name not in DECORATORS:
            return name in DECORATORS
        options = _keywords(call)
        values = [*call.args, *options.values()]
        # cocotb keeps the options that it gets by their names.
        checked = call.args if name.startswith("cocotb.") else values
        return "**" not in options and all(isinstance(each, DATA) for each in checked)

    def _mark(self, code: Code, call: ast.Call | None) -> None:
        """Check a mark, and the parameters that it gives a host test."""
        self._store([code])
        if self.host and call is not None:
            ids = [each.value for each in call.keywords if each.arg == "ids"]
            ids += call.args[3:4]
            values = [*call.args, *_keywords(call).values()]
            others = [code.part(each) for each in values if each not in ids]
            self._parameters(others, map(code.part, ids))

    def _fixture(self, code: Code, call: ast.Call | None) -> None:
        """Check the arguments of pytest.fixture."""
        if call is None:
            return
        values = _keywords(call)
        if call.args or "**" in values:
            raise RuleError("gives pytest.fixture arguments without names")
        params = [code.part(each) for key, each in values.items() if key == "params"]
        ids = [code.part(each) for key, each in values.items() if key == "ids"]
        if self.host:
            self._parameters(params, ids)
        self._store([*params, *ids])
        others = [each for key, each in values.items() if key not in {"params", "ids"}]
        if not all(isinstance(each, ast.Constant) for each in others):
            raise RuleError("computes the arguments of pytest.fixture")
        name = getattr(values.get("name"), "value", None)
        if name is not None and not isinstance(name, str):
            # pytest keeps such a name as it is, so "1" is another fixture than 1.
            raise RuleError(f"gives a fixture the name {name!r}, which is no text")

    def _assignment(self, code: Code, node: ast.Assign | ast.AnnAssign) -> None:
        """Check an assignment to names, or a plain assignment."""
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if isinstance(node, ast.AnnAssign):
            self._annotation(code.part(node.annotation))
        patched = isinstance(targets[0], ast.Attribute) and len(targets) == 1
        if all(isinstance(target, ast.Name) for target in targets) or (
            patched and self.commit.dotted(code.part(targets[0])) == PATCHED
        ):
            self._store([code.part(node.value)] if node.value is not None else [])
        else:
            self.commit.check_plain([code])
        for name in (name for target in targets for name in _names(target)):
            self._bound(code, name)

    def _condition(self, code: Code) -> None:
        """Check the condition of an if statement."""
        test = code.node
        if isinstance(test, ast.Compare) and len(test.ops) == 1:
            left, right = code.part(test.left), code.part(test.comparators[0])
            if isinstance(test.ops[0], (ast.Is, ast.IsNot)):
                # Comparing identity runs no code.
                self._store([left, right])
                return
            if isinstance(test.ops[0], (ast.In, ast.NotIn)):
                if self.commit.dotted(right) == "sys.path":
                    code = left
        self.commit.check_plain([code])

    def _expression(self, code: Code, added: tuple[str, list[ast.expr]] | None) -> None:
        """Check a call that adds to a list or to sys.path, or a plain expression."""
        problem = self.commit.problem(code)
        if not problem:
            return
        node = code.node
        if isinstance(node, ast.Call) and not node.keywords:
            name = self.commit.dotted(code.part(node.func))
            *others, last = map(code.part, node.args or [node])
            if name in {f"sys.path.{e}" for e in ("append", "insert", "remove")}:
                places = self.commit.directories(last)
                if all(each and self.commit.is_directory(each) for each in places):
                    self.commit.check_plain(others)
                    return
            if name == "sys.path.pop":
                self.commit.check_plain(code.part(each) for each in node.args)
                return
        if added is not None:
            name, values = added
            sites = [s for owner in code.scope.owners(name) for s in owner.sites[name]]
            lists = [
                isinstance(each.node, (ast.List, ast.ListComp))
                for each in sites
                if each.kind == "value"
            ]
            if lists and all(lists) and {s.kind for s in sites} <= {"value", "added"}:
                self._store(map(code.part, values))
                return
        raise RuleError(problem)


class Calls:
    """Check the calls that get the name of pytest in a text.

    Such a call counts like an import of pytest, also in code that never runs,
    unless it is clear that it loads nothing. The files are loaded together, and
    Loading made sure that each name in them has only the values that Source finds.
    """

    def __init__(self, commit: Commit, files: Iterable[str]) -> None:
        """Start without any known code."""
        self.commit = commit
        self.files = {*files}
        # What is_closed returned.
        self.closed: dict[Code | Use, bool] = {}

    def _is_checked_class(self, found: Meaning) -> bool:
        """Return whether a name stands for a class that Loading checked.

        It has no metaclass, so using the class in an annotation runs no code. A
        decorator other than dataclass could give the name to something else.
        """
        return (
            isinstance(found, Binding)
            and not found.attributes
            and found.path in self.files
            and found.site.node in self.commit.loads[found.path].classes
            and all(
                self.commit.dotted(found.code.part(_function(each)))
                == "dataclasses.dataclass"
                and not getattr(each, "args", ())
                for each in getattr(found.site.node, "decorator_list", ())
            )
        )

    def _annotated(self, code: Code) -> Iterator[Use]:
        """Yield the names in annotations that have to stand for closed code.

        Python and decorators such as dataclass use the objects in annotations, and
        that can run code of their classes. While files are loaded, all objects come
        from plain code. A function that has not run yet can make others.
        """
        outside = {*code.scope.outside()}
        plain = self.commit.source(code.path).plain[code.node]
        for scope, annotation in plain.annotations:
            parts: list[ast.AST] = [annotation]
            for part in parts:
                base, attributes = _split(part)
                if not isinstance(base, ast.Name):
                    parts += ast.iter_child_nodes(base)
                    continue
                owners = scope.owners(base.id)
                if not outside.isdisjoint(owners) and not all(
                    isinstance(each, External) or self._is_checked_class(each)
                    for each in self.commit.stands_for(code.part(part, scope))
                ):
                    yield Use(code.path, owners, base.id, attributes, "type")

    def is_closed(self, code: Code) -> bool:
        """Return whether code is plain, stands in the files and imports nothing.

        The same holds for all code that it can run.
        """
        users: dict[Code | Use, list[Code | Use]] = {}
        # What is not closed by itself.
        failed: list[Code | Use] = []

        def step(each: Code | Use) -> list[Code | Use]:
            if each in self.closed or self.commit.problem(each):
                if not self.closed.get(each, False):
                    failed.append(each)
                return []
            needs = [*self.commit.needs[each]]
            if isinstance(each, Code):
                needs += self._annotated(each)
                known = not self.commit.source(each.path).plain[each.node].imports
            else:
                values = self.commit.lookup(
                    each.path, each.owners, each.name, each.attributes
                )
                known = all(
                    value.path in self.files
                    for value in values
                    if isinstance(value, Binding)
                )
            if not known:
                failed.append(each)
            for part in needs:
                users.setdefault(part, []).append(each)
            return needs

        if code not in self.closed:
            self.closed.update(dict.fromkeys(reach([code], step), True))
            # What relies on code that is not closed is not closed either.
            open_code = reach(failed, lambda each: users.get(each, []))
            self.closed.update(dict.fromkeys(open_code, False))
        return self.closed[code]

    def _around(self, code: Code) -> Iterator[Code]:
        """Yield the functions, classes and comprehensions around code, outer first."""
        nodes = self.commit.source(code.path).nodes
        *inner, _ = code.scope.outside()
        for scope in reversed(inner):
            yield code.part(nodes[scope], scope.parent)

    def is_in_closed(self, code: Code) -> bool:
        """Return whether code is part of closed code that is in no other class.

        A method can use everything that its class inherits.
        """
        for each in self._around(code):
            if self.is_closed(each):
                return True
            if isinstance(each.node, ast.ClassDef):
                return False
        return False

    def is_usual(self, code: Code) -> bool:
        """Return whether the names in code have only the values that Source finds.

        In the body of a class, a metaclass could give them others. Plain code has
        none, and Loading refuses one in the classes that it checks.
        """
        around = [*self._around(code)]
        return (
            code.scope.kind != "class"
            or around[-1].node in self.commit.loads[code.path].classes
            or not all(map(self.commit.problem, around))
        )

    def called(self, calls: Iterable[Code]) -> set[str]:
        """Return the methods that calls can run, and "" for functions and classes.

        Refuse a class statement, and a call if names do not show everything that
        it can run. They do not show a parameter, an item of a list or the result
        of another call.
        """
        ends: dict[Use | Meaning, str] = {}
        users: dict[Use | Meaning, list[Use | Meaning]] = {}
        # Declarations and del statements, which give a name no value.
        empty: set[Use | Meaning] = set()

        def name(code: Code) -> Use | External:
            """Return the name in the code, or the type of a text, with attributes."""
            base, attributes = _split(code.node)
            if isinstance(base, ast.Constant):
                kind = type(base.value).__name__
                return External(".".join(("builtins", kind, *attributes)))
            if not isinstance(base, ast.Name):
                raise RuleError(f"calls {ast.unparse(code.node)}")
            owners = code.scope.owners(base.id)
            return Use(code.path, owners, base.id, attributes, "call")

        def step(each: Use | Meaning) -> Iterable[Use | Meaning]:
            """Return what a name gets its values from."""
            parts: Iterable[Use | Meaning] = ()
            if isinstance(each, Use):
                parts = self.commit.lookup(
                    each.path, each.owners, each.name, each.attributes
                )
            elif not isinstance(each, Binding):
                ends[each] = ""
            elif each.attributes:
                ends[each] = each.attributes[-1]
            elif each.site.kind in {"class", "def"}:
                ends[each] = ""
            elif each.site.kind in {"declared", "deleted"}:
                empty.add(each)
            elif each.site.kind not in {"shared", "value"}:
                raise RuleError(f"calls {each.name}")
            elif isinstance(each.site.node, ast.Lambda):
                ends[each] = ""
            else:
                parts = [name(each.code)]
            for part in parts:
                users.setdefault(part, []).append(each)
            return parts

        functions = [each.part(getattr(each.node, "func", each.node)) for each in calls]
        found = {*reach(map(name, functions), step)} - empty
        # Names that get their values only from each other show nothing.
        if found.difference(reach(ends, lambda each: users.get(each, []))):
            raise RuleError("calls a name without a value")
        return {*ends.values()}

    def methods(self, calls: dict[Code, bool]) -> set[str]:
        """Return the methods that calls run, if it is clear that they load nothing.

        That is so if names show everything that a call can run and the call is
        closed. Closed code may also call a method of texts and containers on any
        object, with closed arguments. Refuse every other call. Only a call outside
        of all others needs this check, because all code in closed code is closed.
        """

        def arguments(call: Code) -> list[Code]:
            """Return the values between the parentheses of a call."""
            named = [each.value for each in getattr(call.node, "keywords", ())]
            values = [*getattr(call.node, "args", ()), *named]
            return [call.part(each) for each in values]

        found = self.called(calls)
        outer = [each for each, is_outer in calls.items() if is_outer]
        others = [each for each in outer if not self.is_closed(each)]
        if not (
            all(map(self.is_usual, outer))
            and self.called(others) <= TEXT_METHODS
            and all(map(self.is_in_closed, others))
            and all(self.is_closed(part) for each in others for part in arguments(each))
        ):
            raise RuleError("may load a module")
        return found - {""}

    def check(self, path: str) -> None:
        """Refuse a file with a call that could load pytest."""
        source = self.commit.source(path)
        # Loading does not check what a file does as the main program.
        if "*" in source.scope.sites:
            raise RuleError("imports every name")
        calls = {
            Code(path, scope, node): outer
            for (scope, node), outer in source.named_pytest.items()
        }
        methods = self.methods(calls)
        # No object of these files may have a method of its own with such a name.
        names = methods | ACCESS_METHODS if methods else methods
        for each in map(self.commit.source, self.files):
            if names & each.attributes or names & each.arguments:
                raise RuleError("may call another method")


class Hook:
    """Check a hook of a conftest.py file.

    A hook may register marks, or read the collected tests without changing
    them. Only a run with FROST_STARTUP_SWEEP=1 may call other code from it.
    """

    def __init__(self, commit: Commit, path: str, name: str) -> None:
        """Find the function that is the hook."""
        source = commit.source(path)
        site, *others = source.scope.sites[name]
        node = site.node
        if others or not isinstance(node, ast.FunctionDef):
            raise RuleError(f"{path} has another kind of {name}")
        self.commit = commit
        self.node = node
        self.outer = Code(path, source.scope, node)
        self.code = Code(path, source.scopes[node], node)
        # What each local name holds: tests, test, callspec, list, data or
        # function.
        self.kinds: dict[str, str] = {}

    def _refuse(self, node: ast.AST) -> NoReturn:
        """Refuse the hook."""
        line = getattr(node, "lineno", self.node.lineno)
        # The decorators of a function come before its first line.
        lines = ast.unparse(node).splitlines()
        text = next(each for each in lines if not each.startswith("@"))
        raise RuleError(f"{self.code.path} line {line}: a hook may not use: {text}")

    def check(self) -> None:
        """Refuse a hook that is not one of the two known forms."""
        # The two options only change the order in which pytest calls the hooks.
        for decorator in self.node.decorator_list:
            name = self.commit.dotted(self.outer.part(_function(decorator)))
            values = _keywords(decorator)
            if (
                name != "pytest.hookimpl"
                or getattr(decorator, "args", None)
                or not {*values} <= {"tryfirst", "trylast"}
                or not all(isinstance(each, ast.Constant) for each in values.values())
            ):
                self._refuse(decorator)
        body = _body(self.node)
        if self.node.name == "pytest_configure" and self._takes("config"):
            for each in body:
                self._registration(each)
        elif self.node.name == "pytest_collection_modifyitems" and self._takes("items"):
            self.kinds["items"] = "tests"
            self._block(body, bool(body) and self._is_gate(body[0]))
        else:
            self._refuse(self.node)

    def _takes(self, name: str) -> bool:
        """Return whether the hook has one parameter, and pytest always gives it.

        pytest never gives a hook a keyword-only parameter, and in some versions
        none that has a default. The hook would then work on the default, and
        its methods can be any code.
        """
        given = self.node.args
        others = (given.posonlyargs, given.kwonlyargs, given.vararg, given.kwarg)
        defaults = (given.defaults, given.kw_defaults)
        ordinary = [each.arg for each in given.args]
        return ordinary == [name] and not any((*others, *defaults))

    def _registration(self, node: ast.stmt) -> None:
        """Check a statement that registers a mark."""
        call = node.value if isinstance(node, ast.Expr) else None
        if (
            not isinstance(call, ast.Call)
            or _dotted(call.func) != "config.addinivalue_line"
            or call.keywords
            or not all(isinstance(each, ast.Constant) for each in call.args)
            or [ast.unparse(each) for each in call.args[:-1]] != ["'markers'"]
        ):
            self._refuse(node)

    def _is_gate(self, node: ast.stmt) -> bool:
        """Return whether a statement ends the hook in an ordinary run."""
        return (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Compare)
            and self._is_environment(node.test.left, "FROST_STARTUP_SWEEP")
            and ast.unparse(node).splitlines()[1:] == ["    return"]
            and [type(each) for each in node.test.ops] == [ast.NotEq]
            and [ast.unparse(each) for each in node.test.comparators] == ["'1'"]
        )

    def _is_environment(self, node: ast.expr, name: str = "") -> bool:
        """Return whether code reads an environment variable."""
        return (
            isinstance(node, ast.Call)
            and self.commit.dotted(self.code.part(node.func)) == "os.environ.get"
            and len(node.args) == 1
            and not node.keywords
            and isinstance(node.args[0], ast.Constant)
            and name in {"", node.args[0].value}
        )

    def _block(self, statements: list[ast.stmt], sweep: bool) -> None:
        """Check statements. In a sweep they may import and call other code."""
        for node in statements:
            if isinstance(node, (ast.Pass, ast.Continue, ast.Break)):
                continue
            if isinstance(node, ast.Return) and node.value is None:
                continue
            if isinstance(node, ast.If):
                self._read(node.test)
                self._block([*node.body, *node.orelse], sweep)
            elif isinstance(node, ast.For) and isinstance(node.target, ast.Name):
                kinds = {"tests": "test", "list": "data", "data": "data"}
                kind = kinds.get(self._read(node.iter), "")
                self._name(node, node.target.id, kind)
                self._block([*node.body, *node.orelse], sweep)
            elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
                kind = self._read(node.value)
                if len(node.targets) > 1 or kind in {"tests", "test"}:
                    self._refuse(node)
                self._name(node, node.targets[0].id, kind)
            elif isinstance(node, ast.ImportFrom) and sweep:
                for alias in node.names:
                    self._name(node, alias.asname or alias.name, "function")
            elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                self._call(node.value, sweep)
            else:
                self._refuse(node)

    def _name(self, node: ast.AST, name: str, kind: str) -> None:
        """Give a local name its only kind."""
        if not kind or name == "items" or self.kinds.setdefault(name, kind) != kind:
            self._refuse(node)

    def _call(self, node: ast.Call, sweep: bool) -> None:
        """Check a statement that adds to a new list or calls imported code."""
        function = node.func
        if node.keywords or any(
            self._read(e) not in {"data", "list"} for e in node.args
        ):
            self._refuse(node)
        if isinstance(function, ast.Attribute) and isinstance(function.value, ast.Name):
            if (
                function.attr == "append"
                and self.kinds.get(function.value.id) == "list"
            ):
                return
        elif isinstance(function, ast.Name) and sweep:
            if self.kinds.get(function.id) == "function":
                return
        self._refuse(node)

    def _read(self, node: ast.expr) -> str:
        """Return what an expression gives, if it only reads the tests."""
        if isinstance(node, ast.Constant) or self._is_environment(node):
            return "data"
        if isinstance(node, ast.List) and not node.elts:
            return "list"
        if isinstance(node, ast.Name) and node.id in self.kinds:
            return self.kinds[node.id]
        if isinstance(node, (ast.BoolOp, ast.UnaryOp, ast.Compare)):
            for part in ast.iter_child_nodes(node):
                if isinstance(part, (ast.USub, ast.UAdd, ast.Invert)):
                    self._refuse(node)
                if isinstance(part, ast.expr) and self._read(part) in {"tests", "test"}:
                    self._refuse(node)
            return "data"
        if isinstance(node, ast.IfExp):
            self._read(node.test)
            if {self._read(node.body), self._read(node.orelse)} == {"data"}:
                return "data"
        if isinstance(node, ast.Attribute) and node.attr in {"name", "nodeid"}:
            if self._read(node.value) == "test":
                return "data"
        if isinstance(node, ast.Call) and not node.keywords:
            function = node.func
            constants = [ast.unparse(each) for each in node.args[1:]]
            if self.commit.dotted(self.code.part(function)) == "builtins.getattr":
                if constants == ["'callspec'", "None"]:
                    if self._read(node.args[0]) == "test":
                        return "callspec"
            elif (
                isinstance(function, ast.Attribute)
                and function.attr == "get"
                and isinstance(function.value, ast.Attribute)
                and function.value.attr == "params"
                and all(isinstance(each, ast.Constant) for each in node.args)
                and self._read(function.value.value) == "callspec"
            ):
                return "data"
        self._refuse(node)


def _ini_options(text: str) -> Iterator[tuple[str, str, str]]:
    """Yield the section, name and value of each option of an INI file.

    Only plain lines are read, because programs disagree about the others.
    """
    section = name = ""
    lines: list[str] = []
    for line in (*text.split("\n"), "[]"):
        stripped = line.strip()
        if line[:1] in {" ", "\t"} and stripped and name:
            lines.append(stripped)
            continue
        if not stripped or line[:1] in {"#", ";"}:
            continue
        if name:
            yield section, name, "\n".join(lines).strip()
            name = ""
        if match := re.fullmatch(r"\[([\w.: -]*)\]", line.rstrip()):
            section = match[1].strip()
        elif section and (match := re.fullmatch(r"([\w.-]+)[ \t]*[=:](.*)", line)):
            name, lines = match[1], [match[2].strip()]
        else:
            raise RuleError(f"has the line {line!r}")


def _check_options(options: dict[str, object], tree: Tree) -> None:
    """Refuse pytest options that load code, rename tests or give them fixtures."""
    for name, value in options.items():
        if name in {"required_plugins", "usefixtures"} and value in ("", []):
            continue
        if name not in PYTEST_OPTIONS:
            raise RuleError(f"sets {name}")
        if name == "pythonpath":
            places = value.split() if isinstance(value, str) else value
            if not isinstance(places, list) or not all(
                isinstance(each, str) and tree.is_directory(each) for each in places
            ):
                raise RuleError(f"sets pythonpath to {value!r}")
        if name == "addopts":
            words = shlex.split(value) if isinstance(value, str) else value
            if not isinstance(words, list):
                raise RuleError(f"sets addopts to {value!r}")
            pair = ["-p", "no:cacheprovider"]
            while words:
                if words[:2] == pair:
                    words = words[2:]
                elif isinstance(words[0], str) and ADDOPTS.fullmatch(words[0]):
                    words = words[1:]
                else:
                    raise RuleError(f"adds the option {words[0]!r}")


def check_configuration(tree: Tree, path: str) -> None:
    """Check every pytest configuration file above a test, used or not."""
    for name in (*PYTEST_CONFIG_FILES, "setup.py"):
        for file in tree.above(name, path):
            try:
                if file not in tree.contents:
                    raise RuleError("is not a regular file")
                text = tree.contents[file].decode()
                # Some programs end a line at a form feed, for example.
                if not re.sub(r"[\t\n]", "", text).isprintable():
                    raise RuleError("has a character that does not print")
                data = tomllib.loads(text) if name.endswith(".toml") else {}
                if "pytest11" in f"{text} {data}":
                    raise RuleError("names the entry point pytest11")
                if name.endswith(".toml"):
                    tool = data.get("tool", {})
                    tool = tool.get("pytest", {})
                    options = {k: v for k, v in tool.items() if k != "ini_options"}
                    for each in (data.get("pytest", {}), tool.get("ini_options", {})):
                        _check_options(each, tree)
                    _check_options(options, tree)
                elif not name.endswith(".py"):
                    for section, option, value in _ini_options(text):
                        if section in {"pytest", "tool:pytest"}:
                            _check_options({option: value}, tree)
            except (RuleError, AttributeError, ValueError) as error:
                raise RuleError(f"{file} {error}") from error


@functools.lru_cache(maxsize=2)
def snapshot(root: Path, tree: str) -> Commit:
    """Return the files of a Git tree. Two are in use: before and after a change."""
    return Commit(root, tree)


def host_test_problem(root: Path, path: str, commit: str) -> str:
    """Explain why not only the host test job can run a test file of a commit.

    Return an empty string if only that job can.
    """
    if path not in HOST_TESTS:
        return f"{path} is not a listed host test"
    tree = git(root, "rev-parse", "--verify", f"{commit}^{{tree}}").strip()
    return _tree_problem(root, path, tree)


@functools.lru_cache(maxsize=4)
def _host_stem_candidates(
    root: Path, tree: str, stems: frozenset[str]
) -> frozenset[str] | None:
    """Find every non-markdown, non-guard file in tree naming any listed stem.

    Returns ``None`` if Git emits an unexpected output format so callers fall
    back to the per-file ``git grep`` lookup.
    """
    if not stems:
        return frozenset()
    patterns: list[str] = []
    for stem in sorted(stems):
        patterns.extend(("-e", stem))
    others = (":(top)", ":(top,exclude)*.md", ":(top,exclude)tests/ci_landing_guard.py")
    output = git(root, "grep", "-lwF", *patterns, tree, "--", *others, allowed=(0, 1))
    prefix = f"{tree}:"
    found: set[str] = set()
    for line in output.splitlines():
        if not line.startswith(prefix):
            return None
        found.add(line.removeprefix(prefix))
    return frozenset(found)


@functools.lru_cache(maxsize=4096)
def _tree_problem(root: Path, path: str, tree: str) -> str:
    """Answer for host_test_problem. A tree never changes."""
    if not git(root, "ls-tree", tree, "--", f":(top,literal){path}"):
        return ""
    stem = Path(path).stem
    candidates: frozenset[str] | None = None
    if len(HOST_TESTS) > 10 and path in HOST_TESTS:
        stems = frozenset(Path(entry).stem for entry in HOST_TESTS)
        candidates = _host_stem_candidates(root, tree, stems)
    if candidates is not None:
        other_files = sorted(candidates - {path})
        if other_files:
            users = git(
                root,
                "grep",
                "-lwF",
                "-e",
                stem,
                tree,
                "--",
                *(f":(top,literal){name}" for name in other_files),
                allowed=(0, 1),
            )
            if users:
                user = users.splitlines()[0].partition(":")[2]
                return f"{user} names {stem}"
    else:
        others = (
            ":(top)",
            ":(top,exclude)*.md",
            f":(top,exclude,literal){path}",
            ":(top,exclude,literal)tests/ci_landing_guard.py",
        )
        # Another file that names it can import it or select it for another job.
        search = ("grep", "-lwF", "-e", stem, tree, "--", *others)
        if users := git(root, *search, allowed=(0, 1)):
            user = users.splitlines()[0].partition(":")[2]
            return f"{user} names {stem}"
    return snapshot(root, tree).host_problem(path)


def host_test(root: Path, path: str, commit: str) -> bool:
    """Return whether only the host test job can run a test file of a commit."""
    return not host_test_problem(root, path, commit)


def documentation(path: str) -> bool:
    """Return whether a file of this name holds text or data that no job runs."""
    suffix = Path(path).suffix
    if path.startswith(DOCUMENTATION):
        return suffix in DOCUMENTATION_TYPES
    return suffix == ".md"


def changes(root: Path, base: str, commit: str) -> dict[str, set[str]]:
    """Return the files that differ between two commits, with their modes."""
    options = ("--raw", "--no-renames", "--ignore-submodules=none", "-z")
    fields = git(root, "diff-tree", "-r", *options, base, commit).split("\0")
    return {
        path: set(description.lstrip(":").split()[:2])
        for description, path in zip(fields[0:-1:2], fields[1::2], strict=True)
    }


def protected_changes(
    root: Path, base: str, commit: str, paths: Container[str] | None = None
) -> set[str]:
    """Return the files that a marked push may not change in this way.

    Only the given paths count, if there are any.
    """
    return {
        path
        for path, modes in changes(root, base, commit).items()
        if paths is None or path in paths
        if not modes <= PLAIN_MODES
        or not (
            documentation(path)
            or (host_test(root, path, base) and host_test(root, path, commit))
        )
    }


def protected_history(root: Path, base: str, head: str) -> list[tuple[str, str]]:
    """Return each protected change since a commit, and the commit that made it.

    A merge of two branches changes only the files that differ from every
    parent. A landing is also compared with the state of main before it.
    """
    found = []
    landings = set(git(root, "rev-list", "--first-parent", f"{base}..{head}").split())
    listing = git(root, "rev-list", "--reverse", "--parents", f"{base}..{head}")
    for line in listing.splitlines():
        commit, *parents = line.split()
        parents = parents or [EMPTY_TREE]
        changed = [changes(root, parent, commit).keys() for parent in parents]
        common = set(changed[0]).intersection(*changed[1:])
        protected = set.intersection(
            *(protected_changes(root, parent, commit, common) for parent in parents)
        )
        if commit in landings:
            protected |= protected_changes(root, parents[0], commit)
        found += [(commit, path) for path in sorted(protected)]
    return found


def explained(root: Path, commit: str, path: str) -> str:
    """Name a protected change, with the rule that a listed test file breaks."""
    if path in HOST_TESTS:
        for name in git(root, "rev-list", "-2", "--first-parent", commit).split():
            if problem := host_test_problem(root, path, name):
                return f"{commit[:10]} {path}: {problem}"
    return f"{commit[:10]} {path}"


def main(argv: Iterable[str] | None = None) -> int:
    """Check a push and explain a failure."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--before", required=True, help="main before the push")
    parser.add_argument("--head", required=True, help="the pushed commit")
    parser.add_argument("--root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    arguments = parser.parse_args(None if argv is None else list(argv))
    try:
        base = last_checked(arguments.root, arguments.before, arguments.head)
        protected = protected_history(arguments.root, base, arguments.head)
        lines = [explained(arguments.root, *each) for each in protected]
    except GuardError as error:
        print(f"::error::The {MARKER} push cannot be checked: {error}")
        return 1
    if protected:
        print(
            f"::error::This push is marked {MARKER} but {len(protected)} protected "
            f"changes landed since {base[:10]}. Push again without the marker."
        )
        print("\n".join(lines))
        return 1
    print(f"No protected file changed since {base[:10]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
