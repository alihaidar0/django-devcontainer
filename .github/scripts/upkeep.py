#!/usr/bin/env python3
"""Upkeep: prepare the updates Dependabot cannot make, and report the rest.

Run weekly by .github/workflows/upkeep.yml. Stdlib only.

Dependabot bumps the python and uv FROM lines (Python: patch updates only), the
global CLIs in docker/requirements-tools.txt, the linters in
.github/requirements-lint.txt and the GitHub Actions; the weekly rebuild in
docker.yml picks up the apt packages. Everything else is handled here.

Prepared on a branch (deps/<name>-<version>), one commit each, made through the
GitHub API so GitHub signs it and the runner holds no git credentials:

  Starship          newest release at least 7 days old; the SHA-256 of both
                    musl archives is computed from the downloaded files and must
                    equal the digest GitHub reports for the release asset
                    (scripts/shell_setup.sh, README)
  Dockerfile syntax newest docker/dockerfile release at least 7 days old, with
                    its digest from the registry (line 1 of docker/Dockerfile.dev)
  Python minor      the newest minor Django lists on PyPI, once the python image
                    exists for the Debian in use (FROM line, tests/smoke.sh,
                    README, the documented repository description)
  PostgreSQL major  the newest released major, once PGDG publishes
                    postgresql-client-N for the Debian in use on amd64 and arm64
                    (ARG PG_MAJOR, tests/smoke.sh, README, repository description)
  Debian release    the newest Debian stable, once the python image and the PGDG
                    repository exist for it (FROM line, README)

Reported only (a workflow token cannot change them):

  Runner image      the runs-on images vs the one GitHub serves as ubuntu-latest
                    (workflow files)
  Runner labels     whether the pinned actionlint still needs the labels listed in
                    .github/actionlint.yaml
  Repository description  the GitHub "About" text vs the one documented in
                    docs/github-setup.md (repository settings)

No pull request is opened: one opened with the workflow's token would never start
Lint or Image tests. The report links each branch's "open a pull request" page;
the commit message becomes the title. A branch is recreated from the current
develop each week until its pull request is opened, and a superseded branch
without a pull request is deleted. Only branches whose head commit was made by
github-actions[bot] are ever deleted or recreated.

Usage: upkeep.py REPORT_FILE [--prepare]
  Writes a Markdown report to REPORT_FILE and, under GitHub Actions, the outputs
  attention=true|false and errors=true|false. --prepare creates the branches; it
  needs GH_TOKEN (contents: write), GH_REPO (owner/repo) and BASE_SHA (the develop
  commit the branches start from). Without it nothing is written to GitHub.
  Exits 0 unless a pin cannot be read; a source that cannot be reached is
  reported as "unknown", and a failed branch as an error in the report.
"""
from __future__ import annotations

import base64
import dataclasses
import datetime
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

DOCKERFILE = "docker/Dockerfile.dev"
SHELL_SETUP = "scripts/shell_setup.sh"
SMOKE = "tests/smoke.sh"
README = "README.md"
SETUP_GUIDE = "docs/github-setup.md"
ACTIONLINT_CONFIG = ".github/actionlint.yaml"
WORKFLOWS = ".github/workflows"

# The same 7-day cooldown that Dependabot applies to everything else.
COOLDOWN_DAYS = 7
TIMEOUT = 60
BOT_LOGIN = "github-actions[bot]"
STARSHIP_TARGETS = {"x86_64": "x86_64-unknown-linux-musl", "aarch64": "aarch64-unknown-linux-musl"}

FROM_PYTHON = re.compile(
    r"^FROM python:(?P<tag>(?P<full>(?P<minor>\d+\.\d+)\.\d+)-slim-(?P<debian>[a-z]+))@sha256:[0-9a-f]{64}$", re.M
)
PG_MAJOR = re.compile(r"^ARG PG_MAJOR=(\d+)$", re.M)
STARSHIP_PIN = re.compile(r'^starship_version="(\d+\.\d+\.\d+)"$', re.M)
SYNTAX_PIN = re.compile(r"\A# syntax=docker/dockerfile:(\d+\.\d+\.\d+)@sha256:[0-9a-f]{64}$", re.M)
DESCRIPTION_ROW = re.compile(r"^(\s*\| Description \| `)([^`]+)(` \|)$", re.M)

NETWORK_ERRORS = (urllib.error.URLError, OSError, ValueError, KeyError, IndexError, json.JSONDecodeError)


class EditError(Exception):
    """A file no longer has the format an edit expects."""


# ── Files and edits (pure: text in, text out; tested by test-upkeep.py) ──────
def read(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def sub(text, pattern, replacement, what, count=1, flags=re.M):
    """re.subn that fails when nothing matched (a format changed under the edit)."""
    new, found = re.subn(pattern, replacement, text, count=count, flags=flags)
    if not found:
        raise EditError(f"could not find {what}")
    return new


def pins(get=read):
    dockerfile = get(DOCKERFILE)
    base = FROM_PYTHON.search(dockerfile)
    pg = PG_MAJOR.search(dockerfile)
    syntax = SYNTAX_PIN.search(dockerfile)
    starship = STARSHIP_PIN.search(get(SHELL_SETUP))
    missing = [name for name, match in
               (("the python FROM line", base), ("ARG PG_MAJOR", pg), ("the syntax line", syntax),
                ("starship_version", starship)) if not match]
    if missing:
        raise EditError(f"could not read {', '.join(missing)}")
    return {
        "python_tag": base["tag"], "python_full": base["full"], "python_minor": base["minor"],
        "debian": base["debian"], "pg_major": pg[1], "syntax": syntax[1], "starship": starship[1],
    }


def set_from_python(dockerfile, tag, digest):
    return sub(dockerfile, r"^FROM python:\S+@sha256:[0-9a-f]{64}$", f"FROM python:{tag}@{digest}", "the python FROM line")


def edit_python(get, tag, digest):
    """Move the image to the Python of tag (X.Y.Z-slim-<debian>)."""
    current = pins(get)
    old_minor, old_full = current["python_minor"], current["python_full"]
    new_full = tag.split("-", 1)[0]
    new_minor = new_full.rsplit(".", 1)[0]
    readme = get(README)
    # Example tags of the current image (python-X.Y.Z.R) first, then every X.Y.
    readme = readme.replace(f"python-{old_full}.", f"python-{new_full}.")
    readme = sub(readme, rf"(?<![\w.]){re.escape(old_minor)}(?!\d)", new_minor, f"Python {old_minor} in {README}", count=0)
    smoke = sub(
        get(SMOKE),
        rf'^(tool "python ){re.escape(old_minor)}(".*\^Python ){re.escape(old_minor.replace(".", chr(92) + "."))}\\\.',
        rf"\g<1>{new_minor}\g<2>{new_minor.replace('.', chr(92) * 2 + '.')}\\.",
        f"the python {old_minor} check in {SMOKE}",
    )
    guide = sub(get(SETUP_GUIDE), rf"^(\s*\| Description \| `[^`]*Python ){re.escape(old_minor)}(?!\d)",
                rf"\g<1>{new_minor}", f"Python {old_minor} in the description row of {SETUP_GUIDE}")
    return {
        DOCKERFILE: set_from_python(get(DOCKERFILE), tag, digest),
        SMOKE: smoke,
        README: readme,
        SETUP_GUIDE: guide,
    }


def edit_postgresql(get, major):
    old = pins(get)["pg_major"]
    readme = sub(get(README), rf"PostgreSQL {old} client", f"PostgreSQL {major} client", f"'PostgreSQL {old} client' in {README}", count=0)
    readme = sub(readme, rf"PostgreSQL \*\*{old}\*\*", f"PostgreSQL **{major}**", f"'PostgreSQL **{old}**' in {README}", count=0)
    smoke = sub(
        get(SMOKE),
        rf'^(tool "psql ){old}(".*" ){old}(\\\.)',
        rf"\g<1>{major}\g<2>{major}\g<3>",
        f"the psql {old} check in {SMOKE}",
    )
    guide = sub(get(SETUP_GUIDE), rf"^(\s*\| Description \| `[^`]*Postgres ){old}(?!\d)",
                rf"\g<1>{major}", f"Postgres {old} in the description row of {SETUP_GUIDE}")
    return {
        DOCKERFILE: sub(get(DOCKERFILE), r"^ARG PG_MAJOR=\d+$", f"ARG PG_MAJOR={major}", "ARG PG_MAJOR"),
        SMOKE: smoke,
        README: readme,
        SETUP_GUIDE: guide,
    }


def edit_debian(get, tag, digest, old_number, new_number):
    """Move the base image to the Debian of tag (X.Y.Z-slim-<codename>)."""
    old = pins(get)["debian"]
    new = tag.rsplit("-slim-", 1)[1]
    readme = sub(get(README), rf"slim-{old}\b", f"slim-{new}", f"'slim-{old}' in {README}", count=0)
    readme = sub(readme, rf"\(Debian {old_number}\)", f"(Debian {new_number})", f"'(Debian {old_number})' in {README}", count=0)
    return {DOCKERFILE: set_from_python(get(DOCKERFILE), tag, digest), README: readme}


def edit_starship(get, version, sha256):
    """sha256: {"x86_64": hex, "aarch64": hex}."""
    old = pins(get)["starship"]
    script = sub(get(SHELL_SETUP), r'^starship_version="[0-9.]+"$', f'starship_version="{version}"', "starship_version")
    for arch, target in STARSHIP_TARGETS.items():
        script = sub(
            script,
            rf"(starship_target={re.escape(target)}\n\s+starship_sha=)[0-9a-f]{{64}}",
            rf"\g<1>{sha256[arch]}",
            f"the {arch} starship_sha",
            flags=0,
        )
    readme = sub(get(README), rf"\*\*Starship:\*\* pinned to {re.escape(old)}\b",
                 f"**Starship:** pinned to {version}", f"'**Starship:** pinned to {old}' in {README}")
    return {SHELL_SETUP: script, README: readme}


def edit_syntax(get, version, digest):
    dockerfile = sub(get(DOCKERFILE), r"\A# syntax=docker/dockerfile:[0-9.]+@sha256:[0-9a-f]{64}$",
                     f"# syntax=docker/dockerfile:{version}@{digest}", "the syntax line")
    return {DOCKERFILE: dockerfile}


# ── Upstream data ────────────────────────────────────────────
def request(url, method="GET", headers=None, data=None):
    headers = {"User-Agent": "upkeep", **(headers or {})}
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        headers.setdefault("Authorization", f"Bearer {token}")
        headers.setdefault("Accept", "application/vnd.github+json")
        headers.setdefault("X-GitHub-Api-Version", "2022-11-28")
    req = urllib.request.Request(url, method=method, headers=headers, data=data)
    return urllib.request.urlopen(req, timeout=TIMEOUT)


def fetch_json(url, **kwargs):
    with request(url, **kwargs) as response:
        return json.load(response)


def fetch_bytes(url):
    with request(url) as response:
        return response.read()


def now():
    return datetime.datetime.now(datetime.timezone.utc)


def parse_time(value):
    return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))


def version_tuple(version):
    return tuple(int(part) for part in version.split("."))


def registry_digest(repository, tag):
    """Digest of the multi-platform index of a Docker Hub image tag (registry HEAD)."""
    scope = urllib.parse.quote(f"repository:{repository}:pull")
    token = fetch_json(f"https://auth.docker.io/token?service=registry.docker.io&scope={scope}")["token"]
    accept = ", ".join((
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ))
    with request(f"https://registry-1.docker.io/v2/{repository}/manifests/{tag}", method="HEAD",
                 headers={"Authorization": f"Bearer {token}", "Accept": accept}) as response:
        digest = response.headers.get("Docker-Content-Digest", "")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError(f"no digest for {repository}:{tag}")
    return digest


def hub_tags(repository, name_filter):
    """Every tag record of a Docker Hub repository whose name contains name_filter."""
    url = (f"https://hub.docker.com/v2/repositories/{repository}/tags"
           f"?page_size=100&name={urllib.parse.quote(name_filter)}")
    results = []
    for _ in range(30):
        page = fetch_json(url)
        results += page["results"]
        url = page.get("next")
        if not url:
            break
    return results


def newest_python_tag(minor, codename):
    """Newest X.Y.Z-slim-<codename> tag of the official python image, or None."""
    pattern = re.compile(rf"{re.escape(minor)}\.(\d+)-slim-{re.escape(codename)}")
    patches = [int(m[1]) for t in hub_tags("library/python", f"{minor}.") if (m := pattern.fullmatch(t["name"]))]
    return f"{minor}.{max(patches)}-slim-{codename}" if patches else None


_pgdg = {}


def pgdg_has_client(codename, major):
    """True when PGDG publishes postgresql-client-<major> for <codename> on amd64 and arm64."""
    for arch in ("amd64", "arm64"):
        key = (codename, arch)
        if key not in _pgdg:
            url = f"https://apt.postgresql.org/pub/repos/apt/dists/{codename}-pgdg/main/binary-{arch}/Packages.gz"
            try:
                text = gzip.decompress(fetch_bytes(url)).decode("utf-8", "replace")
            except urllib.error.HTTPError as error:
                if error.code != 404:
                    raise
                text = ""  # no repository for this release (yet)
            _pgdg[key] = set(re.findall(r"^Package: postgresql-client-(\d+)$", text, re.M))
        if str(major) not in _pgdg[key]:
            return False
    return True


def endoflife(product):
    """Released cycles of an endoflife.date product, newest release first."""
    today = datetime.date.today().isoformat()
    cycles = [c for c in fetch_json(f"https://endoflife.date/api/{product}.json")
              if c.get("releaseDate") and c["releaseDate"] <= today]
    if not cycles:
        raise ValueError(f"no released cycle for {product}")
    return sorted(cycles, key=lambda c: c["releaseDate"], reverse=True)


def django_pythons():
    """(newest Django release, sorted Python minors it declares support for)."""
    info = fetch_json("https://pypi.org/pypi/django/json")["info"]
    minors = sorted(
        (int(m[1]), int(m[2]))
        for c in info["classifiers"]
        if (m := re.fullmatch(r"Programming Language :: Python :: (3)\.(\d+)", c))
    )
    if not minors:
        raise ValueError("Django declares no Python 3.x classifiers")
    return info["version"], [f"{a}.{b}" for a, b in minors]


def github_releases(repo):
    """Stable X.Y.Z releases of repo: [(version, published, release)], newest version first."""
    found = []
    for release in fetch_json(f"https://api.github.com/repos/{repo}/releases?per_page=30"):
        version = release["tag_name"].lstrip("v")
        if release.get("draft") or release.get("prerelease") or not re.fullmatch(r"\d+\.\d+\.\d+", version):
            continue
        found.append((version, parse_time(release["published_at"]), release))
    if not found:
        raise ValueError(f"no stable release of {repo}")
    return sorted(found, key=lambda r: version_tuple(r[0]), reverse=True)


def aged(releases):
    """(newest release at least COOLDOWN_DAYS old or None, newest release) from github_releases-like tuples."""
    cutoff = now() - datetime.timedelta(days=COOLDOWN_DAYS)
    old_enough = [r for r in releases if r[1] <= cutoff]
    return (old_enough[0] if old_enough else None), releases[0]


def starship_checksums(release):
    """{arch: sha256} computed from the downloaded archives, each checked against GitHub's asset digest."""
    assets = {asset["name"]: asset for asset in release["assets"]}
    sums = {}
    for arch, target in STARSHIP_TARGETS.items():
        asset = assets.get(f"starship-{target}.tar.gz")
        if not asset:
            raise ValueError(f"the release has no starship-{target}.tar.gz")
        github = (asset.get("digest") or "").removeprefix("sha256:")
        if not re.fullmatch(r"[0-9a-f]{64}", github):
            raise ValueError(f"GitHub reports no SHA-256 digest for starship-{target}.tar.gz")
        computed = hashlib.sha256(fetch_bytes(asset["browser_download_url"])).hexdigest()
        if computed != github:
            raise ValueError(f"starship-{target}.tar.gz: computed {computed}, GitHub reports {github}")
        sums[arch] = computed
    return sums


# ── Report rows ──────────────────────────────────────────────
@dataclasses.dataclass
class Update:
    slug: str          # the branch is deps/<slug>-<version>
    version: str
    subject: str       # Conventional Commit: it becomes the pull request title
    body: str
    files: dict

    @property
    def branch(self):
        return f"deps/{self.slug}-{self.version}"


@dataclasses.dataclass
class Row:
    component: str
    pinned: str
    newest: str
    status: str        # current | ready | waiting | action | unknown | error
    note: str = ""
    update: Update | None = None
    link: str = ""


def unknown(component, pinned, error):
    return Row(component, pinned, "unknown", "unknown", f"Could not check ({type(error).__name__}: {error}).")


def check_starship(p):
    name = "Starship (prompt binary)"
    try:
        ready, newest = aged(github_releases("starship/starship"))
        note = ""
        if newest[0] != (ready[0] if ready else None) and version_tuple(newest[0]) > version_tuple(p["starship"]):
            note = f"Starship {newest[0]} is less than {COOLDOWN_DAYS} days old: it is proposed once it is."
        if not ready or version_tuple(ready[0]) <= version_tuple(p["starship"]):
            return Row(name, p["starship"], newest[0], "waiting" if note else "current", note)
        version = ready[0]
        sums = starship_checksums(ready[2])
    except NETWORK_ERRORS as error:
        return unknown(name, p["starship"], error)
    body = (f"Starship {version} is at least {COOLDOWN_DAYS} days old. Both SHA-256 values were computed from the "
            "downloaded musl archives (x86_64 and aarch64) and are equal to the digests GitHub reports for the "
            "release assets; the .sha256 files of the release are not used. The README names the new version.")
    update = Update("starship", version, f"build(deps): bump Starship from {p['starship']} to {version}", body,
                    edit_starship(read, version, sums))
    return Row(name, p["starship"], version, "ready", note, update)


def check_syntax(p):
    name = "Dockerfile syntax (frontend)"
    try:
        # The frontend is released from moby/buildkit as dockerfile/X.Y.Z (also
        # published as the docker/dockerfile:X.Y.Z image).
        releases = []
        for release in fetch_json("https://api.github.com/repos/moby/buildkit/releases?per_page=100"):
            match = re.fullmatch(r"dockerfile/(\d+\.\d+\.\d+)", release["tag_name"])
            if match and not release.get("draft") and not release.get("prerelease"):
                releases.append((match[1], parse_time(release["published_at"]), release))
        if not releases:
            raise ValueError("no dockerfile/X.Y.Z release of moby/buildkit")
        old_enough, latest = aged(sorted(releases, key=lambda r: version_tuple(r[0]), reverse=True))
        newest = latest[0]
        ready = old_enough[0] if old_enough else None
        note = ""
        if newest != ready and version_tuple(newest) > version_tuple(p["syntax"]):
            note = f"docker/dockerfile {newest} is less than {COOLDOWN_DAYS} days old: it is proposed once it is."
        if not ready or version_tuple(ready) <= version_tuple(p["syntax"]):
            return Row(name, p["syntax"], newest, "waiting" if note else "current", note)
        digest = registry_digest("docker/dockerfile", ready)
    except NETWORK_ERRORS as error:
        return unknown(name, p["syntax"], error)
    body = (f"docker/dockerfile {ready} is at least {COOLDOWN_DAYS} days old; the digest is the one the registry "
            "serves for the tag. Dependabot does not update the syntax line.")
    update = Update("dockerfile-syntax", ready,
                    f"build(deps): bump the Dockerfile syntax frontend from {p['syntax']} to {ready}", body,
                    edit_syntax(read, ready, digest))
    return Row(name, p["syntax"], ready, "ready", note, update)


def check_python(p):
    name = "Python minor (newest Django supports)"
    minor = p["python_minor"]
    try:
        django, minors = django_pythons()
        target = minors[-1]
        if version_tuple(minor) > version_tuple(target):
            return Row(name, minor, target, "action",
                       f"The image runs Python {minor}, which Django {django} does not list "
                       f"({', '.join(minors)}). Move back, or confirm Django supports it before the next release.")
        if version_tuple(minor) == version_tuple(target):
            note = ""
            try:
                released = endoflife("python")[0]["cycle"]
                if version_tuple(released) > version_tuple(minor):
                    note = (f"Python {released} is released but Django {django} does not list it yet: staying on "
                            f"{minor} is deliberate.")
            except NETWORK_ERRORS:
                pass
            return Row(name, minor, target, "current", note)
        tag = newest_python_tag(target, p["debian"])
        if not tag:
            return Row(name, minor, target, "waiting",
                       f"Django {django} supports Python {target}, but there is no python:{target}.Z-slim-{p['debian']} "
                       "image yet.")
        digest = registry_digest("library/python", tag)
    except NETWORK_ERRORS as error:
        return unknown(name, minor, error)
    body = (f"Django {django} lists Python {target}, and the image follows the newest Python Django supports. "
            f"Moves the FROM line to python:{tag} (digest from the registry), the Python check in {SMOKE}, the "
            f"README and the documented repository description. The first image of Python {target} is published "
            f"as python-{tag.split('-')[0]}.1 and starts the python-{target} tag; projects on python-{minor} keep "
            f"that line until they change their tag. After the merge, set the repository description as "
            f"{SETUP_GUIDE} shows.")
    update = Update("python", target, f"feat: update the image to Python {target}", body,
                    edit_python(read, tag, digest))
    return Row(name, minor, target, "ready", "", update)


def check_postgresql(p):
    name = "PostgreSQL client major (PG_MAJOR)"
    pinned = p["pg_major"]
    try:
        newest = endoflife("postgresql")[0]["cycle"]
        if int(newest) <= int(pinned):
            return Row(name, pinned, newest, "current")
        if not pgdg_has_client(p["debian"], newest):
            return Row(name, pinned, newest, "waiting",
                       f"PostgreSQL {newest} is released, but PGDG does not publish postgresql-client-{newest} for "
                       f"{p['debian']} on amd64 and arm64 yet.")
    except NETWORK_ERRORS as error:
        return unknown(name, pinned, error)
    body = (f"PostgreSQL {newest} is released and PGDG publishes postgresql-client-{newest} for {p['debian']} on "
            f"amd64 and arm64. A client reads every older server, so this is safe before django-template moves its "
            f"server; its weekly contract check then asks it to follow. Updates {SMOKE}, the README and the "
            f"documented repository description; after the merge, set the repository description as "
            f"{SETUP_GUIDE} shows.")
    update = Update("postgresql", newest, f"build(deps): move the PostgreSQL client to {newest}", body,
                    edit_postgresql(read, newest))
    return Row(name, pinned, newest, "ready", "", update)


def check_debian(p):
    name = "Debian (python image tag)"
    pinned = p["debian"]
    try:
        cycles = endoflife("debian")
        by_codename = {c.get("codename", "").lower(): c for c in cycles}
        if pinned not in by_codename:
            raise ValueError(f"endoflife.date does not list Debian '{pinned}'")
        newest = cycles[0]
        codename = newest["codename"].lower()
        if codename == pinned or version_tuple(str(newest["cycle"])) <= version_tuple(str(by_codename[pinned]["cycle"])):
            return Row(name, pinned, codename, "current")
        tag = newest_python_tag(p["python_minor"], codename)
        missing = []
        if not tag:
            missing.append(f"python:{p['python_minor']}.Z-slim-{codename}")
        if not pgdg_has_client(codename, p["pg_major"]):
            missing.append(f"postgresql-client-{p['pg_major']} in {codename}-pgdg (amd64 and arm64)")
        if missing:
            return Row(name, pinned, codename, "waiting",
                       f"Debian {newest['cycle']} ({codename}) is released; waiting for {' and '.join(missing)}.")
        digest = registry_digest("library/python", tag)
    except NETWORK_ERRORS as error:
        return unknown(name, pinned, error)
    body = (f"Debian {newest['cycle']} ({codename}) is the newest stable release, and both the python image and the "
            f"PGDG repository exist for it. Moves the FROM line to python:{tag} (digest from the registry) and the "
            "README. Image tests build it on amd64 and arm64: a renamed or removed package fails there, so read its "
            "log before merging.")
    update = Update("debian", codename, f"feat: move the image to Debian {newest['cycle']} ({codename})", body,
                    edit_debian(read, tag, digest, by_codename[pinned]["cycle"], newest["cycle"]))
    return Row(name, pinned, codename, "ready", "", update)


def check_runner_image():
    name = "Runner image (runs-on)"
    used = set()
    for entry in sorted(os.listdir(WORKFLOWS)):
        if entry.endswith((".yml", ".yaml")):
            used |= set(re.findall(r"ubuntu-(\d+\.\d+)", read(os.path.join(WORKFLOWS, entry))))
    if not used:
        return Row(name, "none", "n/a", "current", "No workflow names an ubuntu-NN.NN image.")
    current = max(used, key=version_tuple)
    try:
        readme = fetch_bytes("https://raw.githubusercontent.com/actions/runner-images/main/README.md").decode()
        match = re.search(r"`ubuntu-latest` or `ubuntu-(\d+\.\d+)`", readme)
        if not match:
            raise ValueError("the runner-images README names no ubuntu-latest image")
        latest = match[1]
    except NETWORK_ERRORS as error:
        return unknown(name, f"ubuntu-{current}", error)
    if version_tuple(latest) > version_tuple(current):
        return Row(name, f"ubuntu-{current}", f"ubuntu-{latest}", "action",
                   f"GitHub serves ubuntu-{latest} as ubuntu-latest. Move every runs-on (and the runner list of "
                   f"docker.yml) to ubuntu-{latest} / ubuntu-{latest}-arm on a topic branch; a workflow token may not "
                   "edit workflow files, so this cannot be prepared here.")
    return Row(name, f"ubuntu-{current}", f"ubuntu-{latest}", "current")


def check_runner_labels():
    """Does the pinned actionlint (on PATH) still need the labels in .github/actionlint.yaml?"""
    name = "actionlint runner labels"
    try:
        config = read(ACTIONLINT_CONFIG)
    except FileNotFoundError:
        return None
    block = re.search(r"^self-hosted-runner:\n((?:[ \t]+.*\n?|\n)*)", config, re.M)
    labels = re.findall(r"^[ \t]+-[ \t]*([A-Za-z0-9._-]+)", block[1], re.M) if block else []
    if not labels:
        return None
    actionlint = shutil.which("actionlint")
    if not actionlint:
        return Row(name, ", ".join(labels), "unknown", "unknown", "actionlint is not on PATH (install .github/requirements-lint.txt).")
    with tempfile.TemporaryDirectory() as probe:
        os.makedirs(os.path.join(probe, ".github", "workflows"))
        jobs = "".join(f"  job-{i}:\n    runs-on: {label}\n    steps:\n      - run: \"true\"\n" for i, label in enumerate(labels))
        with open(os.path.join(probe, ".github", "workflows", "probe.yml"), "w", encoding="utf-8") as handle:
            handle.write(f"on: push\njobs:\n{jobs}")
        with open(os.path.join(probe, "empty.yaml"), "w", encoding="utf-8") as handle:
            handle.write("{}\n")
        subprocess.run(["git", "init", "-q", probe], check=False)
        result = subprocess.run(
            [actionlint, "-config-file", "empty.yaml", "-shellcheck=", "-pyflakes=", "-no-color", "-oneline"],
            cwd=probe, capture_output=True, text=True, check=False,
        )
        version = subprocess.run([actionlint, "-version"], capture_output=True, text=True, check=False).stdout.split("\n")[0]
    if result.returncode > 1:
        return Row(name, ", ".join(labels), "unknown", "unknown", f"actionlint failed: {result.stderr.strip()}")
    if "[runner-label]" in result.stdout:
        return Row(name, ", ".join(labels), f"actionlint {version}", "current",
                   f"actionlint {version} does not know them yet, so {ACTIONLINT_CONFIG} keeps listing them.")
    return Row(name, ", ".join(labels), f"actionlint {version}", "action",
               f"actionlint {version} knows these labels: delete the self-hosted-runner block from {ACTIONLINT_CONFIG} "
               "(the file, if nothing else is left) and its mentions in the docs, on a topic branch.")


def check_description():
    name = "Repository description (About)"
    repo = os.environ.get("GH_REPO") or os.environ.get("GITHUB_REPOSITORY")
    match = DESCRIPTION_ROW.search(read(SETUP_GUIDE))
    if not repo or not match:
        return None
    documented = match[2]
    try:
        actual = fetch_json(f"https://api.github.com/repos/{repo}").get("description") or ""
    except NETWORK_ERRORS as error:
        return unknown(name, "-", error)
    if actual == documented:
        return Row(name, "matches the docs", "-", "current")
    return Row(name, "differs", "-", "action",
               f"Set the repository description (gear next to About, on the repository page) to `{documented}`, as "
               f"{SETUP_GUIDE} documents; Docker Hub copies it on the next README sync. A workflow token cannot change "
               "repository settings.")


# ── Branches (GitHub API) ────────────────────────────────────
def api(path, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if data else {}
    with request(f"https://api.github.com/{path}", method=method, headers=headers, data=data) as response:
        raw = response.read()
    return json.loads(raw) if raw else None


def prepare(row, repo, base_sha):
    """Create (or keep) the branch of row.update and set row.link; superseded bot branches go away."""
    update = row.update
    owner = repo.split("/")[0]

    def open_pull(branch):
        pulls = api(f"repos/{repo}/pulls?state=open&head={urllib.parse.quote(f'{owner}:{branch}')}")
        return pulls[0] if pulls else None

    def head(sha):
        return api(f"repos/{repo}/commits/{sha}")

    def made_by_bot(commit):
        return (commit.get("author") or {}).get("login") == BOT_LOGIN

    refs = api(f"repos/{repo}/git/matching-refs/heads/deps/{update.slug}-") or []
    for ref in refs:
        branch = ref["ref"].removeprefix("refs/heads/")
        pull = open_pull(branch)
        commit = head(ref["object"]["sha"])
        if branch == update.branch:
            if pull:
                row.link = pull["html_url"]
                row.note = (row.note + f" Pull request #{pull['number']} is open.").strip()
                return
            if not made_by_bot(commit):
                row.link = f"https://github.com/{repo}/compare/develop...{update.branch}?expand=1"
                row.note = (row.note + f" {update.branch} exists but was not made by this run; it is left as it is.").strip()
                return
            if [parent["sha"] for parent in commit.get("parents", [])] == [base_sha]:
                row.link = f"https://github.com/{repo}/compare/develop...{update.branch}?expand=1"
                return  # already made from the current develop
            api(f"repos/{repo}/git/refs/heads/{urllib.parse.quote(branch)}", method="DELETE")
        elif pull is None and made_by_bot(commit):
            api(f"repos/{repo}/git/refs/heads/{urllib.parse.quote(branch)}", method="DELETE")
            print(f"Deleted the superseded branch {branch}", file=sys.stderr)

    api(f"repos/{repo}/git/refs", method="POST", body={"ref": f"refs/heads/{update.branch}", "sha": base_sha})
    additions = [{"path": path, "contents": base64.b64encode(text.encode("utf-8")).decode("ascii")}
                 for path, text in sorted(update.files.items())]
    query = ("mutation($input: CreateCommitOnBranchInput!) "
             "{ createCommitOnBranch(input: $input) { commit { oid } } }")
    variables = {"input": {
        "branch": {"repositoryNameWithOwner": repo, "branchName": update.branch},
        "message": {"headline": update.subject, "body": update.body},
        "fileChanges": {"additions": additions},
        "expectedHeadOid": base_sha,
    }}
    try:
        result = api("graphql", method="POST", body={"query": query, "variables": variables})
        if result.get("errors"):
            raise ValueError(json.dumps(result["errors"]))
    except (urllib.error.URLError, ValueError):
        # Never leave a branch without its commit behind.
        api(f"repos/{repo}/git/refs/heads/{urllib.parse.quote(update.branch)}", method="DELETE")
        raise
    row.link = f"https://github.com/{repo}/compare/develop...{update.branch}?expand=1"
    print(f"Created {update.branch}: {update.subject}", file=sys.stderr)


# ── Report ───────────────────────────────────────────────────
STATUS_TEXT = {
    "current": "current",
    "ready": "**update ready**",
    "waiting": "waiting",
    "action": "**action needed**",
    "unknown": "unknown",
    "error": "**error**",
}


def render(rows, prepared):
    lines = [
        "Weekly upkeep of what Dependabot cannot update. Ready updates are prepared on their own branch: open the "
        "pull request from the link (its title comes from the branch's single commit), let `Lint` and `Image tests` "
        "run, and merge it with your Dependabot pull requests.",
        "",
        "| Component | Pinned | Newest | Status |",
        "| --- | --- | --- | --- |",
    ]
    for row in rows:
        status = STATUS_TEXT[row.status]
        if row.link:
            status += f": [open the pull request]({row.link})" if "/compare/" in row.link else f": [pull request]({row.link})"
        lines.append(f"| {row.component} | `{row.pinned}` | `{row.newest}` | {status} |")
    notes = [f"- **{row.component}:** {row.note}" for row in rows if row.note]
    if any(row.status == "ready" and not row.link for row in rows) and not prepared:
        notes.append("- Report-only run (not on `develop`, or without `--prepare`): no branch was created.")
    if notes:
        lines += ["", *notes]
    lines += [
        "",
        "Dependabot covers the python (patch updates) and uv `FROM` lines, `docker/requirements-tools.txt`, "
        "`.github/requirements-lint.txt` and the GitHub Actions; the weekly rebuild covers the apt packages.",
        "",
        "Kept by the **Upkeep** workflow (`.github/workflows/upkeep.yml`): one issue while something needs a pull "
        "request or an action, closed once nothing does.",
    ]
    return "\n".join(lines) + "\n"


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    flags = {a for a in argv if a.startswith("--")}
    if len(args) != 1 or flags - {"--prepare"}:
        sys.exit(__doc__)
    prepared = "--prepare" in flags
    repo = os.environ.get("GH_REPO", "")
    base_sha = os.environ.get("BASE_SHA", "")
    if prepared and not (os.environ.get("GH_TOKEN") and repo and base_sha):
        sys.exit("--prepare needs GH_TOKEN, GH_REPO and BASE_SHA")

    try:
        current = pins()
    except EditError as error:
        sys.exit(f"upkeep: {error}")

    rows = []
    for check in (check_python, check_postgresql, check_debian, check_starship, check_syntax):
        try:
            rows.append(check(current))
        except EditError as error:
            rows.append(Row(check.__name__.removeprefix("check_"), "-", "-", "error", f"Could not edit the files: {error}."))
    for check in (check_runner_image, check_runner_labels, check_description):
        row = check()
        if row:
            rows.append(row)

    if prepared:
        for row in rows:
            if row.status == "ready" and row.update:
                try:
                    prepare(row, repo, base_sha)
                except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError) as error:
                    detail = error.read().decode("utf-8", "replace")[:300] if isinstance(error, urllib.error.HTTPError) else ""
                    row.status = "error"
                    row.note = (row.note + f" Could not prepare {row.update.branch}: {error} {detail}").strip()

    report = render(rows, prepared)
    with open(args[0], "w", encoding="utf-8", newline="\n") as handle:
        handle.write(report)
    print(report)

    attention = any(row.status in ("ready", "action", "error") for row in rows)
    errors = any(row.status == "error" for row in rows)
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"attention={'true' if attention else 'false'}\nerrors={'true' if errors else 'false'}\n")


if __name__ == "__main__":
    main(sys.argv[1:])
