"""Split the test files into balanced shards for the Windows CI job.

    python .github/scripts/shard_tests.py <shard> <total>      print one shard's test files, one per line
    python .github/scripts/shard_tests.py --weights-from a.xml [b.xml ...]
                                                                rewrite the weights from JUnit reports

Every test file lands in exactly one shard whatever the weights say, so a stale or missing weight
can only make the shards uneven. It can never drop a test. Shards are 1-based.

The Windows suite takes about 23 minutes on one runner with two workers, and more workers on the
same runner only make antivirus scanning thrash. Running the same two workers on several runners is
what cuts the wall-clock time.
"""

from __future__ import annotations

import json
import statistics
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TESTS = "tests_spend"
WEIGHTS = Path(__file__).with_name("shard_weights.json")
# Collected by their own gates, never by the cross-platform job. Mirrors the --ignore flags in ci.yml.
IGNORED = (
    "tests_spend/test_s01_real_db.py",
    "tests_spend/test_s02_real_db.py",
    "tests_spend/test_s03_real_db.py",
)


def test_files(root: Path = ROOT) -> list[str]:
    """Every file pytest collects under tests_spend, as repo-relative posix paths, sorted."""
    folder = root / TESTS
    found = {
        path.relative_to(root).as_posix()
        for pattern in ("test_*.py", "*_test.py")
        for path in folder.rglob(pattern)
    }
    return sorted(found - set(IGNORED))


def load_weights(path: Path = WEIGHTS) -> dict[str, float]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {
        str(name): float(seconds)
        for name, seconds in raw.items()
        if isinstance(seconds, (int, float))
    }


def partition(
    files: list[str], weights: dict[str, float], total: int
) -> list[list[str]]:
    """Greedy split: heaviest file first, each into the lightest shard so far. Deterministic."""
    if total < 1:
        raise ValueError("total must be at least 1")
    known = [weights[name] for name in files if name in weights]
    default = statistics.median(known) if known else 1.0
    shards: list[list[str]] = [[] for _ in range(total)]
    loads = [0.0] * total
    for name in sorted(files, key=lambda item: (-weights.get(item, default), item)):
        lightest = min(range(total), key=lambda index: (loads[index], index))
        shards[lightest].append(name)
        loads[lightest] += weights.get(name, default)
    return [sorted(shard) for shard in shards]


def weights_from_reports(reports: list[Path], files: list[str]) -> dict[str, float]:
    """Seconds per test file, summed over the test cases in the given JUnit reports."""
    by_module = {name[: -len(".py")].replace("/", "."): name for name in files}
    totals: dict[str, float] = {name: 0.0 for name in files}
    for report in reports:
        for case in ET.parse(report).iter("testcase"):
            module = case.get("classname", "")
            # A test inside a class reports "package.module.Class": walk up to the module.
            while module and module not in by_module:
                module = module.rpartition(".")[0]
            if module:
                name = by_module[module]
                totals[name] = totals.get(name, 0.0) + float(case.get("time") or 0.0)
    return {name: round(seconds, 2) for name, seconds in sorted(totals.items())}


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "--weights-from":
        weights = weights_from_reports([Path(item) for item in argv[1:]], test_files())
        WEIGHTS.write_text(
            json.dumps(weights, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        print(f"wrote {len(weights)} weights to {WEIGHTS.name}")
        return 0
    try:
        shard, total = int(argv[0]), int(argv[1])
    except (IndexError, ValueError):
        print(__doc__, file=sys.stderr)
        return 2
    if not 1 <= shard <= total:
        print(f"shard must be between 1 and {total}", file=sys.stderr)
        return 2
    print("\n".join(partition(test_files(), load_weights(), total)[shard - 1]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
