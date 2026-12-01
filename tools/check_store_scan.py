#!/usr/bin/env python3
"""Run the QGIS plugin repository's automatic security scan on a built zip, the way plugins.qgis.org runs it.

    python tools/check_store_scan.py [dist-dir-or-zip] [--python python3.13] [--venv DIR] [--fresh]

The scan tools are installed in their own virtual environment (default ``build/store-scan-venv``, created on first use;
the system Python is never touched).  The zip is extracted to a temporary folder and scanned with the same commands,
arguments and rule selection as the repository's scanner (qgis/QGIS-Plugins-Website, commit bc21077:
``qgis-app/plugins/security_scanner.py``; enabled rules from
``qgis-app/plugins/management/commands/data/{bandit,secrets,flake8}_rules.json``).  The repository runs Python 3.13
and installs ``bandit~=1.9``, ``detect-secrets~=1.5``, ``flake8~=7.3`` and ``flake8-json~=24.4``; the exact versions
below are the ones those ranges resolved to when this check was written.

Unlike the repository's scanner, this check fails closed: a tool that crashes, prints nothing or prints something that
is not JSON is a failure.  Exit status 1 on any Bandit or detect-secrets finding or tool failure; flake8 findings are
informational (as on the repository) and only counted.
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ("bandit==1.9.4", "detect-secrets==1.5.0", "flake8==7.5.0", "flake8-json==24.4.0")

BANDIT_ENABLED = (
    "B101,B102,B103,B104,B105,B106,B107,B108,B110,B111,B112,B113,B201,B202,B301,B302,B303,B304,B305,B306,B307,B308,"
    "B310,B311,B312,B313,B314,B315,B316,B317,B318,B319,B320,B321,B323,B324,B401,B402,B403,B405,B406,B407,B408,B409,"
    "B412,B413,B501,B502,B503,B504,B505,B506,B507,B508,B509,B601,B602,B603,B604,B605,B606,B607,B608,B609,B610,B611,"
    "B612,B613,B614,B615,B701,B702,B703,B704")
SECRETS_DISABLED = ("IPPublicDetector",)
FLAKE8_ENABLED = ("E101,E711,E712,E713,E714,E721,E722,E731,E741,E742,E743,E901,E902,E999,W605,F402,F403,F404,F405,"
                  "F811,F821,F822,F823,F831,F901,C901")
CONFIG_FILES = (".bandit", ".secrets.baseline", ".flake8")
SUSPICIOUS = (".exe", ".dll", ".so", ".dylib", ".bat", ".sh", ".ps1", ".cmd")


def bin_dir(env: Path) -> Path:
    return env / ("Scripts" if os.name == "nt" else "bin")


def tool(env: Path, name: str) -> str:
    exe = bin_dir(env) / (name + (".exe" if os.name == "nt" else ""))
    return str(exe)


def ensure_env(env: Path, python: str, fresh: bool) -> None:
    marker = env / "store-scan-tools.txt"
    if not fresh and marker.is_file() and marker.read_text(encoding="utf-8").split() == list(TOOLS):
        return
    if env.is_dir() and any(env.iterdir()):
        if not (marker.is_file() and (env / "pyvenv.cfg").is_file()):
            raise ValueError(f"Choose an empty directory or an existing store-scan environment: {env}")
        shutil.rmtree(env)
    print(f"creating {env} with {python}")
    subprocess.run([python, "-m", "venv", str(env)], check=True)
    py = bin_dir(env) / ("python.exe" if os.name == "nt" else "python")
    subprocess.run([str(py), "-m", "pip", "install", "--quiet", "--disable-pip-version-check", *TOOLS], check=True)
    marker.write_text("\n".join(TOOLS) + "\n", encoding="utf-8")


def run(cmd, cwd=None):
    return subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=600)


def as_json(label: str, res, failures: list, allowed_exit_codes=(0,)):
    if res.returncode not in allowed_exit_codes:
        failures.append(f"{label}: exit {res.returncode}: {res.stderr.strip()[:300]}")
        return None
    if not res.stdout.strip():
        failures.append(f"{label}: no output (exit {res.returncode}): {res.stderr.strip()[:300]}")
        return None
    try:
        return json.loads(res.stdout)
    except ValueError:
        failures.append(f"{label}: output is not JSON: {res.stdout[:200]}")
        return None


def python_files(top: Path):
    out = []
    for root, _dirs, names in os.walk(top):
        out += [os.path.join(root, n) for n in names if n.endswith(".py")]
    return out


def check_bandit(env: Path, top: Path, failures: list) -> dict:
    found = {}
    for label, extra in (("bandit -t <enabled rules>", ["-t", BANDIT_ENABLED]), ("bandit -ll", ["-ll"])):
        res = run([tool(env, "bandit"), "-r", str(top), "-f", "json", "--quiet", *extra])
        report = as_json(label, res, failures, (0, 1))
        if report is None:
            continue
        for err in report.get("errors", []):
            failures.append(f"{label}: could not scan {err.get('filename', '?')}: {err.get('reason', '')}")
        results = report.get("results", [])
        found[label] = len(results)
        nosec = report.get("metrics", {}).get("_totals", {}).get("skipped_tests", 0)
        print(f"{label}: {len(results)} finding(s), {nosec} skipped by line-level nosec")
        for r in results:
            name = r.get("filename", "").replace(str(top), "").lstrip("/\\")
            print(f"  {r.get('test_id')} {name}:{r.get('line_number')} {r.get('issue_text')}")
    return found


def check_secrets(env: Path, top: Path, failures: list) -> int:
    base = [tool(env, "detect-secrets"), "scan", "--all-files", "--exclude-files", r"metadata\.txt",
            "--exclude-files", r"\.secrets\.baseline"]
    disable = [a for p in SECRETS_DISABLED for a in ("--disable-plugin", p)]
    baselines = sorted(p for p in top.rglob(".secrets.baseline"))
    if baselines:
        print(f"detect-secrets: {baselines[0].relative_to(top)} is in the zip; with --baseline the repository's "
              "command prints nothing (every result passes), so it is scanned here without the baseline")
    res = run(base + disable + ["."], cwd=top)
    report = as_json("detect-secrets", res, failures)
    if report is None:
        return 0
    results = report.get("results", {})
    found = sum(len(v) for v in results.values())
    print(f"detect-secrets: {found} finding(s)")
    for name, items in sorted(results.items()):
        for item in items:
            print(f"  {item.get('type')} {name}:{item.get('line_number')}")
    return found


def check_flake8(env: Path, top: Path, failures: list) -> int:
    files = python_files(top)
    cmd = [tool(env, "flake8"), "--format=json", "--max-line-length=120"]
    cfg = top / ".flake8"
    if not cfg.is_file():
        cfg = next((Path(e.path) / ".flake8" for e in os.scandir(top)
                    if e.is_dir() and (Path(e.path) / ".flake8").is_file()), None)
    if cfg:
        cmd += ["--config", str(cfg)]
    res = run(cmd + ["--select", FLAKE8_ENABLED] + files)
    report = as_json("flake8", res, failures, (0, 1))
    if report is None:
        return 0
    codes = collections.Counter(i.get("code") for issues in report.values() for i in issues)
    total = sum(codes.values())
    print(f"flake8 (informational): {total} finding(s)" + (f" {dict(sorted(codes.items()))}" if codes else ""))
    for name, issues in sorted(report.items()):
        rel = name.replace(str(top), "").lstrip("/\\")
        for i in issues:
            print(f"  {i.get('code')} {rel}:{i.get('line_number')} {i.get('text')}")
    return total


def check_files(zpath: Path) -> None:
    with zipfile.ZipFile(zpath) as zf:
        infos = zf.infolist()
    executable = [i.filename for i in infos if i.filename.endswith(".py") and (i.external_attr >> 16) & 0o111]
    suspicious = [i.filename for i in infos if i.filename.lower().endswith(SUSPICIOUS)]
    hidden = [i.filename for i in infos if os.path.basename(i.filename).startswith(".")
              and os.path.basename(i.filename) not in (".gitignore", ".gitattributes") + CONFIG_FILES]
    config = sorted({os.path.basename(i.filename) for i in infos} & set(CONFIG_FILES))
    print(f"files: {len(executable)} executable .py, {len(suspicious)} suspicious, {len(hidden)} hidden, "
          f"config files: {', '.join(config) or 'none'}")
    for n in executable + suspicious + hidden:
        print(f"  {n}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("zip", nargs="?", default=str(ROOT / "dist"))
    ap.add_argument("--python", default=sys.executable, help="interpreter for the tools' environment (3.13 matches)")
    ap.add_argument("--venv", default=str(ROOT / "build" / "store-scan-venv"))
    ap.add_argument("--fresh", action="store_true", help="recreate the tools' environment")
    args = ap.parse_args(argv)
    arg = Path(args.zip)
    zips = sorted(arg.glob("terrabyte_roads-*.zip")) if arg.is_dir() else [arg]
    if len(zips) != 1:
        print(f"expected exactly one zip, found {zips}")
        return 1
    env = Path(args.venv)
    ensure_env(env, args.python, args.fresh)
    ver = run([str(bin_dir(env) / ("python.exe" if os.name == "nt" else "python")), "--version"]).stdout.strip()
    print(f"{zips[0].name}: scanning with {', '.join(TOOLS)} on {ver}")
    failures: list = []
    bandit_n, secrets_n = {}, 0
    top = Path(tempfile.mkdtemp(prefix="store-scan-"))
    try:
        with zipfile.ZipFile(zips[0]) as zf:
            zf.extractall(top)
        bandit_n = check_bandit(env, top, failures)
        secrets_n = check_secrets(env, top, failures)
        check_flake8(env, top, failures)
        check_files(zips[0])
    finally:
        shutil.rmtree(top, ignore_errors=True)
    for f in failures:
        print(f"FAILED {f}")
    ok = not failures and not any(bandit_n.values()) and secrets_n == 0
    print(f"store scan: {', '.join(f'{k} {v}' for k, v in bandit_n.items())}, detect-secrets {secrets_n}, "
          f"tool failures {len(failures)}: " + ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
