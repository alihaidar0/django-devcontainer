#!/usr/bin/env python3
"""Offline test of the file edits made by upkeep.py (run by Lint).

Each update the weekly Upkeep run can prepare (Python minor, PostgreSQL major,
Debian release, Starship, Dockerfile syntax) is applied with made-up versions to
a throwaway copy of the repository; the test then checks the edited lines and
runs .github/scripts/check-readme-sync.sh in the copy, so a README or Dockerfile
change that would break an automated update fails here, in the pull request that
makes it, and not months later in the weekly run. No network, no GitHub API.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True).stdout.strip()
sys.path.insert(0, os.path.join(ROOT, ".github", "scripts"))
import upkeep  # noqa: E402

DIGEST = "sha256:" + "a" * 64
failures = []


def check(condition, message):
    if not condition:
        failures.append(message)


def copy_repository(target):
    files = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                           cwd=ROOT, capture_output=True, text=True, check=True).stdout.split("\0")
    for path in filter(None, files):
        source = os.path.join(ROOT, path)
        if os.path.isfile(source):
            os.makedirs(os.path.dirname(os.path.join(target, path)) or target, exist_ok=True)
            shutil.copyfile(source, os.path.join(target, path))
    subprocess.run(["git", "init", "-q", target], check=True)


def run_case(name, make_edit, expectations):
    with tempfile.TemporaryDirectory() as copy:
        copy_repository(copy)

        def get(path):
            with open(os.path.join(copy, path), encoding="utf-8") as handle:
                return handle.read()

        try:
            changes = make_edit(get)
        except upkeep.EditError as error:
            failures.append(f"{name}: {error}")
            return
        for path, text in changes.items():
            check(text != get(path), f"{name}: {path} is listed as changed but is identical")
            with open(os.path.join(copy, path), "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
        for path, pattern, present in expectations:
            found = re.search(pattern, get(path), re.M) is not None
            check(found == present, f"{name}: {path} {'lacks' if present else 'still has'} /{pattern}/")
        sync = subprocess.run(["bash", ".github/scripts/check-readme-sync.sh"], cwd=copy, capture_output=True, text=True)
        check(sync.returncode == 0, f"{name}: README sync fails after the edit:\n{sync.stdout}{sync.stderr}")
        print(f"ok  {name}: {', '.join(sorted(changes))}")


def main():
    pins = upkeep.pins(lambda path: upkeep.read(os.path.join(ROOT, path)))
    py_minor, py_full, pg, debian = pins["python_minor"], pins["python_full"], pins["pg_major"], pins["debian"]
    major, minor = py_minor.split(".")
    new_minor = f"{major}.{int(minor) + 1}"
    new_pg = str(int(pg) + 1)

    run_case(
        f"Python {py_minor} -> {new_minor}",
        lambda get: upkeep.edit_python(get, f"{new_minor}.0-slim-{debian}", DIGEST),
        [
            (upkeep.DOCKERFILE, rf"^FROM python:{re.escape(new_minor)}\.0-slim-{debian}@{DIGEST}$", True),
            (upkeep.SMOKE, rf'^tool "python {re.escape(new_minor)}".*\^Python {re.escape(new_minor.replace(".", chr(92) + "."))}\\\.', True),
            (upkeep.README, rf"(?<![\w.]){re.escape(py_minor)}(?!\d)", False),
            (upkeep.README, rf"python-{re.escape(py_full)}\.", False),
            (upkeep.SETUP_GUIDE, rf"\| Description \| `[^`]*Python {re.escape(new_minor)},", True),
        ],
    )
    run_case(
        f"PostgreSQL {pg} -> {new_pg}",
        lambda get: upkeep.edit_postgresql(get, new_pg),
        [
            (upkeep.DOCKERFILE, rf"^ARG PG_MAJOR={new_pg}$", True),
            (upkeep.SMOKE, rf'^tool "psql {new_pg}".*" {new_pg}\\\.', True),
            (upkeep.README, rf"PostgreSQL \*\*{pg}\*\*|PostgreSQL {pg} client", False),
            (upkeep.SETUP_GUIDE, rf"\| Description \| `[^`]*Postgres {new_pg} client", True),
        ],
    )
    run_case(
        f"Debian {debian} -> duke",
        lambda get: upkeep.edit_debian(get, f"{py_full}-slim-duke", DIGEST, "13", "99"),
        [
            (upkeep.DOCKERFILE, rf"^FROM python:{re.escape(py_full)}-slim-duke@{DIGEST}$", True),
            (upkeep.README, rf"slim-{debian}\b", False),
            (upkeep.README, r"\(Debian 99\)", True),
        ],
    )
    sums = {"x86_64": "b" * 64, "aarch64": "c" * 64}
    run_case(
        "Starship -> 99.0.0",
        lambda get: upkeep.edit_starship(get, "99.0.0", sums),
        [
            (upkeep.SHELL_SETUP, r'^starship_version="99\.0\.0"$', True),
            (upkeep.SHELL_SETUP, r"x86_64-unknown-linux-musl\n\s+starship_sha=b{64}$", True),
            (upkeep.SHELL_SETUP, r"aarch64-unknown-linux-musl\n\s+starship_sha=c{64}$", True),
            (upkeep.README, r"\*\*Starship:\*\* pinned to 99\.0\.0", True),
        ],
    )
    run_case(
        "Dockerfile syntax -> 99.0.0",
        lambda get: upkeep.edit_syntax(get, "99.0.0", DIGEST),
        [(upkeep.DOCKERFILE, rf"\A# syntax=docker/dockerfile:99\.0\.0@{DIGEST}$", True)],
    )

    if failures:
        print("\n".join(f"FAIL {failure}" for failure in failures))
        sys.exit(1)
    print("All upkeep edits apply cleanly and keep the README in sync.")


if __name__ == "__main__":
    main()
