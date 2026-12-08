"""One browser-discovery contract for optional local and required release tests."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

CHROME = Path(
    os.environ.get(
        "BURNRATE_CHROME",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    )
)


def base_chrome_flags(
    profile: Path, width: int, height: int, budget_ms: int
) -> list[str]:
    return [
        str(CHROME),
        "--headless=new",
        "--disable-gpu",
        "--disable-gpu-sandbox",
        "--no-sandbox",
        "--hide-scrollbars",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-component-update",
        "--disable-background-networking",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
        "--disable-domain-reliability",
        "--disable-breakpad",
        "--disable-crash-reporter",
        "--no-pings",
        "--disable-sync",
        "--mute-audio",
        "--disable-dev-shm-usage",
        f"--user-data-dir={profile}",
        f"--window-size={width},{height}",
        f"--virtual-time-budget={budget_ms}",
    ]


def run_chrome_command(
    cmd: list[str], tmp: Path, *, timeout: int = 60
) -> tuple[int, str, str]:
    # Write stdout/stderr to files rather than OS pipes so Chrome helper
    # processes (e.g. crashpad/GPU) cannot hold pipe write-ends open on Windows.
    tmp.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="chrome-io-", dir=tmp))
    out_path = run_dir / "stdout.txt"
    err_path = run_dir / "stderr.txt"
    with out_path.open("wb") as out_file, err_path.open("wb") as err_file:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=out_file,
            stderr=err_file,
        )
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            else:
                proc.kill()
            proc.wait(timeout=10)
            raise
    return (
        proc.returncode,
        out_path.read_text(encoding="utf-8", errors="replace"),
        err_path.read_text(encoding="utf-8", errors="replace"),
    )


def _chrome_dump(url: str, width: int, tmp: Path, budget_ms: int = 8000) -> str:
    tmp.mkdir(parents=True, exist_ok=True)
    profile = Path(tempfile.mkdtemp(prefix=f"chrome-{width}-", dir=tmp))
    dump = tmp / f"dump-{width}.html"
    cmd = [
        *base_chrome_flags(profile, width, 1100, budget_ms),
        "--disable-features=ForcedColors,Translate,OptimizationHints,MediaRouter",
        "--dump-dom",
        url,
    ]
    returncode, html, stderr = run_chrome_command(cmd, tmp, timeout=60)
    dump.write_text(html, encoding="utf-8")
    if "PROBE:" not in html and returncode != 0:
        raise AssertionError(f"chrome dump failed rc={returncode} stderr={stderr[-2000:]}")
    return html


def _probe(html: str) -> dict:
    marker = "PROBE:"
    if marker in html:
        raw = html.split(marker, 1)[1]
        raw = raw.split("</title>", 1)[0].split("<", 1)[0]
        return json.loads(raw)
    if 'id="probe-report"' in html:
        block = html.split('id="probe-report"', 1)[1].split("</pre>", 1)[0]
        text = block.split(">", 1)[1]
        return json.loads(text)
    raise AssertionError("probe report missing from dump-dom")
