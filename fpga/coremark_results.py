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

"""CoreMark measurements, comparable baselines and Markdown output."""

import hashlib
import importlib
import json
import math
import re
import shlex
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

from fpga.coremark_console import CoreMarkReport
from sw.apps.coremark_report import CRCS

# The loader is also a standalone script with its own import paths.
BOARD_CONFIG = importlib.import_module("fpga.load_software.load_software").BOARD_CONFIG


@dataclass(frozen=True)
class _Label:
    """Describe a placement or compiler mode in the tables and introduction."""

    table: str
    intro: str


ENVIRONMENTS = {
    "bram": _Label("Bare metal, on-chip memory", "on bare metal from on-chip memory"),
    "ddr": _Label(
        "Bare metal, DDR with the MMU off", "on bare metal from DDR with the MMU off"
    ),
    "sv39": _Label(
        "Bare metal, DDR with the MMU on", "on bare metal from DDR with the MMU on"
    ),
    "linux": _Label("Debian Linux", "on Debian Linux"),
}
LINUX_LABELS = {"ubuntu": "Ubuntu Linux", "debian": ENVIRONMENTS["linux"].table}
MODES = {
    "pgo": _Label(
        "Tuned flags and a CoreMark profile",
        "tuned flags and a CoreMark branch profile",
    ),
    "tuned": _Label("Tuned flags, no profile", "tuned flags and no profile"),
    "o3": _Label(
        "Plain `-O3`", "plain `-O3` with the C extension disabled for CoreMark"
    ),
    "o3-rvc": _Label(
        "Plain `-O3`, compressed instructions",
        "plain `-O3` with the C extension enabled for CoreMark",
    ),
}
VARIANTS = tuple(
    f"{place}-{mode}"
    for place in ENVIRONMENTS
    for mode in MODES
    if place == "linux" or mode != "o3-rvc"
)
LOCATIONS = {"bram": "STACK", "ddr": "DDR (stack)", "sv39": "Sv39 DDR (stack)"}
BASELINE = Path("sw/apps/coremark/scores.json")


def ddr_clock_mhz(board: str) -> float:
    """Read the memory period in picoseconds from the board design."""
    design = Path(__file__).with_name("build") / f"{board}_ddr_bd.tcl"
    period = re.search(r"CONFIG\.C0\.DDR4_TimePeriod\s+\{(\d+)\}", design.read_text())
    if not period or int(period[1]) <= 0:
        raise ValueError(f"No DDR4 clock period for {board}")
    return 1e6 / int(period[1])


def gcc_version(compiler: str) -> str:
    """Both ports report GCC's version, with different target information."""
    version = re.search(r"(?<![\d.])\d+\.\d+\.\d+(?![\d.])", compiler)
    if not version or "gcc" not in compiler.lower():
        raise ValueError(f"missing GCC version in {compiler!r}")
    return version[0]


def _vector_extension(ext: str) -> bool:
    """V can follow other single-letter extensions. Vector subsets start with Zv."""
    return ext.startswith("zv") or (not ext.startswith(("z", "s", "x")) and "v" in ext)


def _check_flags(variant: str, args: list[str], extra: list[str]) -> None:
    """Reject compiler overrides that would mislabel a comparison."""
    mode = variant.split("-", 1)[1]
    plain = mode in ("o3", "o3-rvc")
    arch = "-march=rv64imafdc_" if mode == "o3-rvc" else "-march=rv64imafd_"
    combined = args + extra
    targets = [arg for arg in args if arg.startswith("-march=")]
    # Extra options follow the common flags. GCC uses the final -O setting
    # and the final explicit branch-probability setting.
    optimizations = [arg for arg in combined if arg.startswith("-O")]
    branch_options = [
        arg
        for arg in combined
        if arg in ("-fbranch-probabilities", "-fno-branch-probabilities")
    ]
    if (
        "-O3" not in args
        or optimizations[-1] != "-O3"
        or "-mabi=lp64d" not in args
        or len(targets) != 1
        or not targets[0].startswith(arch)
        or any(_vector_extension(ext) for ext in targets[0].lower().split("_")[1:])
        or any(arg.startswith("-march=") for arg in extra)
        or (variant.startswith("linux-") and "-static" not in args)
        or ("-fbranch-probabilities" in args) != (mode == "pgo")
        or (mode == "pgo" and branch_options[-1] != "-fbranch-probabilities")
        or (
            mode != "pgo"
            and any(
                arg == "-fbranch-probabilities"
                or arg.startswith(("-fprofile-", "-fauto-profile"))
                for arg in combined
            )
        )
        or any(arg == "-flto" or arg.startswith("-flto=") for arg in combined)
        or ("-mtune=generic-ooo" in args) != (not plain)
        or ("-funroll-loops" in args) != (not plain)
    ):
        raise ValueError(f"compiler flags disagree with {variant}")
    if plain and any(
        arg == "-funroll-loops"
        or arg.startswith(("-mtune", "--param", "-fira-", "-fselective-"))
        for arg in combined
    ):
        raise ValueError("unexpected tuning in plain -O3")
    aliasing = [
        arg for arg in combined if arg in ("-fstrict-aliasing", "-fno-strict-aliasing")
    ]
    if aliasing and aliasing[-1] != "-fstrict-aliasing":
        raise ValueError("strict aliasing disabled")


def _compiler_options(flags: str) -> list[str]:
    """Split build options, joining defines and parameters and omitting paths."""
    options = []
    args = iter(shlex.split(flags))
    for arg in args:
        if arg in ("-I", "-T"):
            if not next(args, None):
                raise ValueError(f"missing path after {arg}")
        elif arg.startswith("-D"):
            define = (arg[2:] if len(arg) > 2 else next(args, "")).lstrip()
            if not define:
                raise ValueError("missing define after -D")
            options.append(f"-D{define}")
        elif arg == "--param":
            parameter = next(args, "")
            if not parameter:
                raise ValueError("missing parameter after --param")
            options.append(f"--param={parameter}")
        elif not arg.startswith(("-I", "-T")):
            options.append(arg)
    return options


def _check_defines(
    variant: str, dataset: str, iterations: int, options: list[str]
) -> None:
    """Reject compiler defines that contradict the measurement metadata."""
    place = variant.split("-", 1)[0]
    run_selector = f"-D{dataset.upper()}_RUN"
    seed_selectors: dict[str, str] = {}
    for arg in options:
        name, equal, value = arg.partition("=")
        if not equal:
            value = "1"
        if name == "-DITERATIONS":
            allowed = {str(iterations)}
            if place != "linux":
                allowed.add("0")
            if value not in allowed:
                raise ValueError(f"compiler iteration count disagrees with {variant}")
        if name == "-DMEM_METHOD" and value != "MEM_STACK":
            raise ValueError(f"compiler memory method disagrees with {variant}")
        if name in ("-DPERFORMANCE_RUN", "-DVALIDATION_RUN"):
            if value != "0" and (name != run_selector or value != "1"):
                raise ValueError(f"compiler run selector disagrees with {dataset}")
            seed_selectors[name] = value
        if name == "-DCOREMARK_SV39" and place != "sv39":
            raise ValueError(f"compiler options enable Sv39 on {variant}")
        if name == "-DMULTITHREAD" and value != "1":
            raise ValueError(f"compiler thread count disagrees with {variant}")
    if place != "linux" and seed_selectors and seed_selectors.get(run_selector) != "1":
        raise ValueError(
            f"missing active compiler run selector for {variant} {dataset}"
        )


def _image_names(variant: str) -> tuple[str, ...]:
    if variant.startswith("linux-"):
        return ("elf",)
    if variant.startswith("bram-"):
        return ("sw.txt",)
    return ("sw.txt", "sw_ddr.txt")


def bare_build(
    app: Path, variant: str, report: CoreMarkReport
) -> tuple[dict[str, str], str]:
    """Check the loader's build stamp and hash the actual BRAM and DDR word files."""
    stamp = (app / ".frost-build-config.bin").read_text().strip()
    config = dict(item.split("=", 1) for item in stamp.split("|"))
    ddr = not variant.startswith("bram-")
    cflags = shlex.split(config["CFLAGS"])
    link = shlex.split(config["LDFLAGS"])
    if (
        config["MEM_CONFIG"] != ("ddr" if ddr else "bram")
        or ('-DCOMPILER_FLAGS="' + report.flags + '"') not in cflags
        or ('-DCOMPILER_VERSION="' + report.compiler + '"') not in cflags
        or f"-DFPGA_CPU_CLK_FREQ={report.clock_hz}" not in cflags
        or f"-D{report.seed_set.upper()}_RUN=1" not in cflags
        or "-DMEM_METHOD=MEM_STACK" not in cflags
        or f'-DMEM_LOCATION="{report.memory_location}"' not in cflags
        or ("-DCOREMARK_SV39" in cflags) != variant.startswith("sv39-")
        or not {"-DITERATIONS=0", f"-DITERATIONS={report.iterations}"}.intersection(
            cflags
        )
        or ("-Wl,--wrap=main" in link) != variant.startswith("sv39-")
        or any(arg.startswith("-Wl,--defsym=__frost_ddr_stack_bytes=") for arg in link)
        != ddr
    ):
        raise ValueError(f"CoreMark build stamp disagrees with {variant} or UART")
    # The report and record carry the compiler, optimization flags and clock
    # separately. Keep the rest of the compilation and link options as well.
    extra = [
        arg
        for arg in cflags
        if arg.startswith(("-I", "-D"))
        and not arg.startswith(("-DCOMPILER_", "-DFPGA_CPU_CLK_FREQ="))
    ]
    extra.extend(link[link.index("-T") :])
    hashes = {
        name: hashlib.sha256((app / name).read_bytes()).hexdigest()
        for name in _image_names(variant)
    }
    return hashes, shlex.join(extra)


@dataclass(frozen=True)
class Measurement:
    """One data set, including the inputs to the score calculation."""

    variant: str
    dataset: str
    compiler: str
    flags: str
    extra_flags: str
    sha256: dict[str, str]
    iterations: int
    ticks: int | None
    seconds: float
    crc_valid: bool
    crcs: list[str]
    final_crc: str
    coremark_per_mhz: float
    round: int | None = None
    image_sha256: str | None = None
    linux_system: str | None = None

    @property
    def system(self) -> str | None:
        """Legacy Linux measurements belong to Debian."""
        if self.variant.startswith("linux-"):
            return self.linux_system or "debian"
        return None

    def extra_options(self) -> list[str]:
        """Read one line of build options, omitting include paths and linker scripts."""
        if self.extra_flags.splitlines() != [self.extra_flags]:
            raise ValueError("expected one line of extra compiler flags")
        return _compiler_options(self.extra_flags)

    def common_options(self) -> list[str]:
        """Return the normalized common compiler options reported by the port."""
        return _compiler_options(self.flags)

    def check(self, cpu_mhz: float) -> None:
        """Fail closed on invalid or internally inconsistent evidence."""
        if self.variant not in VARIANTS or self.dataset not in CRCS:
            raise ValueError("unknown CoreMark variant or data set")
        if self.linux_system is not None and (
            not isinstance(self.linux_system, str)
            or self.linux_system not in LINUX_LABELS
            or self.system is None
        ):
            raise ValueError("invalid Linux system for CoreMark measurement")
        if (
            not self.compiler
            or not self.extra_flags
            or self.compiler.splitlines() != [self.compiler]
            or self.flags.splitlines() != [self.flags]
            or set(self.sha256) != set(_image_names(self.variant))
            or not all(
                re.fullmatch("[0-9a-f]{64}", digest) for digest in self.sha256.values()
            )
        ):
            raise ValueError("missing CoreMark build identity")
        extra = self.extra_options()
        args = _compiler_options(self.flags)
        _check_flags(self.variant, args, extra)
        _check_defines(
            self.variant,
            self.dataset,
            self.iterations,
            args + extra,
        )
        if (
            self.crc_valid is not True
            or tuple(self.crcs) != CRCS[self.dataset]
            or not re.fullmatch("[0-9a-f]{4}", self.final_crc)
        ):
            raise ValueError("invalid CoreMark CRC evidence")
        if (
            type(self.iterations) is not int
            or self.iterations < 1
            or not math.isfinite(self.seconds)
            or self.seconds < 10
        ):
            raise ValueError("invalid CoreMark duration or iteration count")
        if self.round is not None or self.image_sha256 is not None:
            if (
                type(self.round) is not int
                or not 1 <= self.round <= RECORD_RUNS
                or not valid_image_digest(self.image_sha256)
            ):
                raise ValueError("invalid CoreMark round or image digest")
        if self.variant.startswith("linux-"):
            if self.round is None:
                if self.ticks is not None:
                    raise ValueError("legacy Linux evidence stores elapsed time")
            elif type(self.ticks) is not int or not math.isclose(
                self.seconds * 1000, self.ticks, rel_tol=1e-12
            ):
                raise ValueError("CoreMark POSIX ticks disagree with elapsed time")
        elif type(self.ticks) is not int or not math.isclose(
            self.seconds * cpu_mhz * 1e6, self.ticks, rel_tol=1e-12
        ):
            raise ValueError("CoreMark CPU ticks disagree with elapsed time")
        if not math.isclose(
            self.coremark_per_mhz,
            self.iterations / self.seconds / cpu_mhz,
            rel_tol=1e-12,
        ):
            raise ValueError("CoreMark/MHz disagrees with elapsed time")


RECORD_RUNS = 3


def valid_image_digest(digest: str | None) -> bool:
    """Check the spelling of an image SHA-256 digest."""
    return isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest) is not None


def spread_limit_pct(variant: str) -> float:
    """Return the maximum allowed score spread for this variant."""
    return 2.0 if variant.startswith("linux-") else 1.0


@dataclass
class Repetitions:
    """Measurements indexed by run number and data set."""

    runs: list[dict[str, Measurement]] = field(default_factory=list)

    def select(
        self, variant: str, image_sha256: str | None = None
    ) -> tuple[int, dict[str, Measurement]]:
        """Select the middle performance run and its paired validation."""
        if len(self.runs) != RECORD_RUNS:
            raise ValueError(
                f"{variant}: expected {RECORD_RUNS} rounds, found {len(self.runs)}"
            )
        for number, run in enumerate(self.runs, 1):
            if set(run) != set(CRCS):
                raise ValueError(
                    f"{variant} round {number}: expected performance and validation"
                )
            for dataset, measured in run.items():
                if (measured.variant, measured.dataset) != (variant, dataset):
                    raise ValueError(
                        f"{variant} round {number}: unexpected variant or data set"
                    )
                expected_round = number if image_sha256 is not None else None
                if (measured.round, measured.image_sha256) != (
                    expected_round,
                    image_sha256,
                ):
                    raise ValueError(
                        f"{variant} {dataset} round {number}: "
                        "round number or image digest differs from the record"
                    )
                first = self.runs[0][dataset]
                if (measured.sha256, measured.iterations) != (
                    first.sha256,
                    first.iterations,
                ):
                    raise ValueError(
                        f"{variant} {dataset} round {number}: "
                        "program or iterations changed between runs"
                    )
                if measured.final_crc != first.final_crc:
                    raise ValueError(
                        f"{variant} {dataset} round {number}: final CRC changed between runs"
                    )
        ordered = sorted(
            enumerate(self.runs, 1),
            key=lambda entry: entry[1]["performance"].coremark_per_mhz,
        )
        return ordered[RECORD_RUNS // 2]

    def describe(self, dataset: str) -> str:
        """List the three expected observations, including missing evidence."""
        notes = []
        for index in range(RECORD_RUNS):
            row = self.runs[index].get(dataset) if index < len(self.runs) else None
            score = f"{row.coremark_per_mhz:.6f}" if row is not None else "missing"
            notes.append(f"round {index + 1}={score}")
        return ", ".join(notes)

    def spread_pct(self) -> dict[str, float]:
        """Measure how far the slowest score lies below the fastest."""
        result = {}
        for dataset in CRCS:
            scores = [
                run[dataset].coremark_per_mhz for run in self.runs if dataset in run
            ]
            if len(scores) > 1:
                fastest = max(scores)
                result[dataset] = 100 * (fastest - min(scores)) / fastest
        return result

    def unstable(self, variant: str) -> dict[str, float]:
        """Report rows beyond the limit, allowing for floating-point rounding."""
        limit = spread_limit_pct(variant)
        return {
            dataset: spread
            for dataset, spread in self.spread_pct().items()
            if spread > limit
            and not math.isclose(spread, limit, rel_tol=0, abs_tol=1e-12)
        }


@dataclass
class Record:
    """The measured table for one Linux system, with optional repeat evidence."""

    commit: str
    board: str
    vector: bool
    cpu_mhz: float
    ddr_mhz: float
    measurements: list[Measurement] = field(default_factory=list)
    complete: bool = False
    repetitions: dict[str, Repetitions] | None = None
    image_sha256: str | None = None
    linux_system: str = "debian"

    def _check_measurement(self, measurement: Measurement) -> None:
        measurement.check(self.cpu_mhz)
        if measurement.system is not None and measurement.system != self.linux_system:
            raise ValueError(
                f"{measurement.variant}: Linux system differs from the CoreMark record"
            )

    def measure(
        self,
        variant: str,
        report: CoreMarkReport,
        hashes: dict[str, str],
        extra_flags: str,
        *,
        round_number: int | None = None,
    ) -> Measurement:
        """Convert a validated report from the port's timer into CoreMark/MHz."""
        if "-mcmodel=medany" not in shlex.split(report.flags):
            raise ValueError(f"unexpected code model for {variant}")
        seconds = report.ticks / report.clock_hz
        measurement = Measurement(
            variant=variant,
            dataset=report.seed_set,
            compiler=report.compiler,
            flags=report.flags,
            extra_flags=extra_flags,
            sha256=hashes,
            iterations=report.iterations,
            ticks=(
                report.ticks
                if round_number is not None or not variant.startswith("linux-")
                else None
            ),
            seconds=seconds,
            crc_valid=True,
            crcs=list(report.crcs),
            final_crc=report.final_crc,
            coremark_per_mhz=report.iterations / seconds / self.cpu_mhz,
            round=round_number,
            image_sha256=self.image_sha256,
            linux_system=self.linux_system if variant.startswith("linux-") else None,
        )
        self._check_measurement(measurement)
        return measurement

    def add(
        self,
        variant: str,
        report: CoreMarkReport,
        hashes: dict[str, str],
        extra_flags: str,
    ) -> Measurement:
        """Add one verified measurement to the record."""
        measurement = self.measure(variant, report, hashes, extra_flags)
        self.measurements.append(measurement)
        return measurement

    def check_complete(self) -> None:
        """Require exactly one verified pair per variant and consistent settings."""
        if (
            self.complete is not True
            or type(self.vector) is not bool
            or not re.fullmatch("[0-9a-f]{40}", self.commit)
            or self.board not in BOARD_CONFIG
            or not math.isfinite(self.ddr_mhz)
            or self.ddr_mhz <= 0
            or not math.isfinite(self.cpu_mhz)
            or self.cpu_mhz <= 0
        ):
            raise ValueError("invalid or incomplete CoreMark record")
        if self.image_sha256 is not None and (
            not valid_image_digest(self.image_sha256) or self.repetitions is None
        ):
            raise ValueError("invalid image digest or missing CoreMark rounds")
        if (
            not isinstance(self.linux_system, str)
            or self.linux_system not in LINUX_LABELS
        ):
            raise ValueError("invalid Linux system in CoreMark record")
        pairs = {(m.variant, m.dataset): m for m in self.measurements}
        if self.repetitions is not None:
            if self.repetitions.keys() - set(VARIANTS):
                raise ValueError("unexpected variant in CoreMark rounds")
            for variant in VARIANTS:
                repeats = self.repetitions.get(variant)
                if repeats is None:
                    raise ValueError(f"{variant}: missing all CoreMark rounds")
                _, selected = repeats.select(variant, self.image_sha256)
                for run in repeats.runs:
                    for measurement in run.values():
                        self._check_measurement(measurement)
                if any(selected[d] != pairs.get((variant, d)) for d in CRCS):
                    raise ValueError(
                        f"{variant} record disagrees with the selected run"
                    )
                if repeats.unstable(variant):
                    raise ValueError(f"{variant} has unstable CoreMark measurements")
        if len(pairs) != len(self.measurements) or set(pairs) != {
            (v, d) for v in VARIANTS for d in CRCS
        }:
            raise ValueError(
                "expected one performance and validation result per variant"
            )
        for measurement in self.measurements:
            self._check_measurement(measurement)
            if measurement.image_sha256 != self.image_sha256:
                raise ValueError(
                    f"{measurement.variant}: inconsistent record image digest"
                )
        if len({gcc_version(m.compiler) for m in self.measurements}) != 1:
            raise ValueError("CoreMark measurements use different GCC versions")
        for variant in VARIANTS:
            a, b = (pairs[variant, seed] for seed in CRCS)
            if (a.compiler, a.flags) != (b.compiler, b.flags) or (
                variant.startswith("linux-") and a.sha256 != b.sha256
            ):
                raise ValueError(f"{variant} changes builds between data sets")
        finals = {(m.dataset, m.iterations, m.final_crc) for m in self.measurements}
        if len(finals) != len({(dataset, count) for dataset, count, _ in finals}):
            raise ValueError("equal CoreMark runs end in different final CRCs")
        for place in ENVIRONMENTS:
            profiled = pairs[f"{place}-pgo", "performance"]
            tuned = pairs[f"{place}-tuned", "performance"]
            profile_flags = {
                "-fbranch-probabilities",
                "-fprofile-correction",
                "-Wno-missing-profile",
                "-Wno-error=coverage-mismatch",
            }
            if [
                f for f in shlex.split(profiled.flags) if f not in profile_flags
            ] != shlex.split(tuned.flags):
                raise ValueError(f"{place} changes tuning along with profiles")

    @classmethod
    def read(cls, path: Path) -> "Record":
        """Only a complete, consistent record can supply baselines."""
        data = json.loads(path.read_text())
        data["measurements"] = [Measurement(**row) for row in data["measurements"]]
        spreads = {}
        if "repetitions" in data:
            evidence = data["repetitions"]
            if not isinstance(evidence, dict):
                raise ValueError("expected CoreMark repeat evidence by variant")
            data["repetitions"] = {
                variant: Repetitions(
                    [
                        {d: Measurement(**m) for d, m in run.items()}
                        for run in repeats["runs"]
                    ]
                )
                for variant, repeats in evidence.items()
            }
            spreads = {v: repeats["spread_pct"] for v, repeats in evidence.items()}
        record = cls(**data)
        record.check_complete()
        if record.repetitions is not None and spreads != {
            variant: repeats.spread_pct()
            for variant, repeats in record.repetitions.items()
        }:
            raise ValueError("CoreMark spreads disagree with the measured runs")
        return record

    def write(self, path: Path, *, success: bool) -> Path:
        """Atomically publish a complete run or replace its partial sibling."""
        self.complete = success and (
            self.repetitions is not None
            or len(self.measurements) == len(VARIANTS) * len(CRCS)
        )
        if self.complete:
            self.check_complete()
        else:
            path = path.with_name(f"{path.stem}.partial.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            dir=path.parent, prefix=f".{path.name}."
        ) as work:
            temp = Path(work) / path.name
            data = asdict(
                self,
                dict_factory=lambda fields: {
                    key: value
                    for key, value in fields
                    if value is not None
                    or key
                    not in {"round", "image_sha256", "repetitions", "linux_system"}
                },
            )
            if self.repetitions is not None:
                for variant, repeats in self.repetitions.items():
                    data["repetitions"][variant]["spread_pct"] = repeats.spread_pct()
            temp.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
            temp.chmod(0o644)
            return temp.replace(path)

    def same_clocks(self, cpu_mhz: float, ddr_mhz: float) -> bool:
        """Allow rounding of clock values reported to whole hertz."""
        return math.isclose(self.cpu_mhz, cpu_mhz, rel_tol=1e-6) and math.isclose(
            self.ddr_mhz, ddr_mhz, rel_tol=1e-6
        )

    def ranked(self) -> list[Measurement]:
        """Rank the performance runs by unrounded score, then by variant."""
        return sorted(
            (m for m in self.measurements if m.dataset == "performance"),
            key=lambda m: (-m.coremark_per_mhz, m.variant),
        )

    def table(self, *, summary: bool = False) -> str:
        """Render a grid of the scores or a ranked list of both data sets."""
        self.check_complete()
        scores = {(m.variant, m.dataset): m.coremark_per_mhz for m in self.measurements}
        ranked = [m.variant.split("-", 1) for m in self.ranked()]
        labels = {place: label.table for place, label in ENVIRONMENTS.items()}
        labels["linux"] = LINUX_LABELS[self.linux_system]
        if summary:
            # Rows and columns follow their best scores, so the leader comes first.
            places = list(dict.fromkeys(place for place, _ in ranked))
            modes = list(dict.fromkeys(mode for _, mode in ranked))
            rows = [["CoreMark/MHz", *(MODES[mode].table for mode in modes)]]
            rows.append(["---", *("---:" for _ in modes)])
            for place in places:
                cells = (
                    scores.get((f"{place}-{mode}", "performance")) for mode in modes
                )
                rows.append(
                    [
                        labels[place],
                        *("-" if cell is None else f"{cell:.2f}" for cell in cells),
                    ]
                )
            return "\n".join(f"| {' | '.join(row)} |" for row in rows)
        lines = [
            "| Where it runs | How it is compiled | CoreMark/MHz | Validation iterations/s/MHz |",
            "| --- | --- | ---: | ---: |",
        ]
        for place, mode in ranked:
            performance = scores[f"{place}-{mode}", "performance"]
            validation = scores[f"{place}-{mode}", "validation"]
            lines.append(
                f"| {labels[place]} | {MODES[mode].table} | "
                f"{performance:.2f} | {validation:.2f} |"
            )
        return "\n".join(lines)

    def compare(
        self, measurement: Measurement, baseline: "Record", tolerance: float
    ) -> tuple[bool, str]:
        """Gate each data set against its own result on comparable hardware."""
        # On-chip RAM and CPU run in lockstep. DDR latency in CPU cycles can
        # vary with the clock ratio for cached DDR, Sv39 and Linux. Linux
        # also includes scheduler and interrupt time in its elapsed seconds.
        score = measurement.coremark_per_mhz
        units = (
            "CoreMark/MHz"
            if measurement.dataset == "performance"
            else "iterations/s/MHz"
        )
        note = f"{score:.4f} {units}"
        system = measurement.system
        if system is not None:
            if system != self.linux_system:
                raise ValueError(
                    "measurement names a different Linux system from its record"
                )
            if system != baseline.linux_system:
                return True, f"{note}, no baseline for {LINUX_LABELS[system]}"
        published = next(
            m
            for m in baseline.measurements
            if (m.variant, m.dataset) == (measurement.variant, measurement.dataset)
        )
        sample = published
        source = "single-run baseline"
        allowance = 1 - tolerance / 100
        floor = published.coremark_per_mhz * allowance
        if baseline.repetitions is not None:
            repeats = baseline.repetitions[measurement.variant]
            number, slowest = min(
                (
                    (i, run[measurement.dataset])
                    for i, run in enumerate(repeats.runs, 1)
                ),
                key=lambda entry: entry[1].coremark_per_mhz,
            )
            if self.repetitions is None or slowest.coremark_per_mhz <= floor:
                sample = slowest
                kind = "round" if sample.round is not None else "run"
                source = f"slowest kept baseline {kind} {number}"
                floor = sample.coremark_per_mhz
                if self.repetitions is None:
                    floor *= allowance
            else:
                source = "published baseline"
                if published.round is not None:
                    source += f" round {published.round}"
        if sample.sha256 != measurement.sha256:
            note += ", program differs from the baseline"
        if sample.compiler != measurement.compiler:
            note += ", compiler differs from the baseline"
        if (self.board, self.vector) != (baseline.board, baseline.vector):
            return True, f"{note}, no baseline for this board configuration"
        if not measurement.variant.startswith("bram-") and not self.same_clocks(
            baseline.cpu_mhz, baseline.ddr_mhz
        ):
            return True, f"{note}, no baseline at these CPU and DDR clocks"
        if (
            sample.iterations == measurement.iterations
            and sample.final_crc != measurement.final_crc
        ):
            return (
                False,
                f"{note}, final CRC disagrees with {source} at {sample.iterations} iterations",
            )
        reference = sample.coremark_per_mhz
        passed = score >= floor
        if not passed:
            both = measurement.ticks is not None and sample.ticks is not None
            timing = ", ".join(
                f"{label} {row.ticks} ticks"
                if both
                else f"{label} elapsed {row.seconds:.12g}s"
                for label, row in (("measured", measurement), ("reference", sample))
            )
            note += f", {timing}"
        return (
            passed,
            f"{note}, {source} {reference:.6f} ({(score / reference - 1) * 100:+.2f}%, "
            f"tolerance {tolerance:g}%, floor {floor:.6f})",
        )
