"""Compare two checkouts' accounting snapshots and print every difference.

    python bench/parity/compare.py <baseline> <candidate> [--work <folder>] [--max-lines N]

Each argument is a checkout folder (its snapshot is taken now, both at once) or a
snapshot .json written earlier, for example bench/parity/baseline-7c90b0d.json.
Exit status 0 means no difference; 1 means at least one, each printed as

    <path>: <baseline value> != <candidate value>

Paths read as section.sub-section['key'][index]; "(only in baseline)" and
"(only in candidate)" mark rows or fields one side lacks.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

HERE = Path(__file__).parent


def _short(value, limit: int = 160) -> str:
    text = json.dumps(value, sort_keys=True, ensure_ascii=False)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _path(parent: str, key) -> str:
    if isinstance(key, int):
        return f"{parent}[{key}]"
    if key.replace("_", "").replace(" ", "").isalnum() and " " not in key:
        return f"{parent}.{key}" if parent else key
    return f"{parent}[{json.dumps(key, ensure_ascii=False)}]"


def differences(old, new, path: str = ""):
    """Yield (path, description) for every place the two JSON values differ."""
    if isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(set(old) | set(new)):
            here = _path(path, key)
            if key not in new:
                yield here, f"{_short(old[key])} (only in baseline)"
            elif key not in old:
                yield here, f"{_short(new[key])} (only in candidate)"
            else:
                yield from differences(old[key], new[key], here)
    elif isinstance(old, list) and isinstance(new, list):
        for index in range(max(len(old), len(new))):
            here = _path(path, index)
            if index >= len(new):
                yield here, f"{_short(old[index])} (only in baseline)"
            elif index >= len(old):
                yield here, f"{_short(new[index])} (only in candidate)"
            else:
                yield from differences(old[index], new[index], here)
    elif old != new or type(old) is not type(new):
        yield path, f"{_short(old)} != {_short(new)}"


def _start(target: str, work: Path, label: str):
    path = Path(target)
    if path.is_file():
        return None, path
    out = work / f"{label}.json"
    process = subprocess.Popen([sys.executable, str(HERE / "snapshot.py"), "--repo", target, "--out", str(out),
                                "--work", str(work / f"{label}-work")], stderr=subprocess.PIPE, text=True)
    return process, out


def main() -> int:
    # A report must never crash on a character the console cannot encode.
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("baseline", help="checkout folder or snapshot .json")
    parser.add_argument("candidate", help="checkout folder or snapshot .json")
    parser.add_argument("--work", type=Path, help="folder for the two snapshots (default: a new temporary folder)")
    parser.add_argument("--max-lines", type=int, default=0, help="print at most this many differences (0 = all)")
    args = parser.parse_args()
    work = args.work or Path(tempfile.mkdtemp(prefix="bpc-"))
    work.mkdir(parents=True, exist_ok=True)
    jobs = [_start(args.baseline, work, "baseline"), _start(args.candidate, work, "candidate")]
    for label, (process, _out) in zip(("baseline", "candidate"), jobs):
        if process is not None:
            _stdout, error = process.communicate()
            if process.returncode:
                print(f"{label} snapshot failed:\n{error}", file=sys.stderr)
                return 2
    old, new = (json.loads(out.read_text(encoding="utf-8")) for _process, out in jobs)
    found = list(differences(old, new))
    for path, description in found if not args.max_lines else found[: args.max_lines]:
        print(f"{path}: {description}")
    if found:
        by_section = Counter(path.replace("[", ".").split(".")[0] + "." + (path.replace("[", ".").split(".") + [""])[1] for path, _ in found)
        print(f"\n{len(found)} difference(s):", ", ".join(f"{name} {count}" for name, count in sorted(by_section.items())))
        return 1
    print("no differences")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
