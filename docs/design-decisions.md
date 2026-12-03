# Design decisions

Why this repository works the way it does. Each entry says what was decided, why, what was rejected and where it lives, so a later change starts from the reasons and not from guesswork. Operations (how to run it) are in [`.github/CONTRIBUTING.md`](../.github/CONTRIBUTING.md); setup and recovery are in [`github-setup.md`](github-setup.md); what the image contains is in the [README](../README.md).

- [The image](#the-image)
- [Supply chain and releases](#supply-chain-and-releases)
- [Branches and automation](#branches-and-automation)
- [Keeping the documentation true](#keeping-the-documentation-true)
- [Deliberately not done](#deliberately-not-done)

## The image

### 1. One job: build and publish the shared development image

- **Decision:** the repository builds, tests and publishes `alihaidar199527/django-devcontainer`, and nothing else. No Django files, no `pyproject.toml`, no Node.js, no application CI.
- **Why:** every project generated from `django-template` pulls this image, so a change here upgrades all of them. Anything about how a project is structured or deployed belongs in the template.
- **Where:** [README](../README.md), `docker/Dockerfile.dev`.

### 2. Pulled, never built, on a developer's machine

- **Decision:** CI builds the image once and publishes it; projects only pull it.
- **Why:** building a full Django environment takes 20–30 minutes and drifts between machines. A pull is seconds and identical everywhere.

### 3. Python follows Django

- **Decision:** the image uses the newest Python minor that Django officially supports (from the [Django FAQ](https://docs.djangoproject.com/en/stable/faq/install/) and the classifiers Django publishes on PyPI), on the latest patch. Dependabot proposes Python **patch** updates only; once Django lists a newer minor, the weekly Upkeep run prepares the move on a branch (decision 15).
- **Why:** a project inherits the image's Python, so a Python Django does not support would put every new project outside what Django tests. Python 3.15 was released in October 2026 and the image waited for Django 6.1.3, the first release to list it.
- **Rejected:** following the newest Python released (a release candidate was once merged that way); a Dependabot `versions` range (its Docker range syntax is only loosely documented, `update-types` is explicit).
- **Where:** `docker/Dockerfile.dev` (the `FROM python:` line and its comment), the `ignore` rule in `.github/dependabot.yml`, `.github/scripts/upkeep.py`, the Python check in `tests/smoke.sh`.

### 4. uv is the installer; the image has no pip and almost no global tools

- **Decision:** only `pre-commit` and `watchfiles` are installed globally, each in its own `uv tool` environment. pip is removed. Everything else (ruff, mypy, pytest, Celery, Flower, IPython, pgcli, HTTPie) is project-level, pinned in the project's `uv.lock`; ad-hoc tools run with `uvx`.
- **Why:** `django-template` needs `pre-commit` before any virtual environment exists (its post-create step) and `watchfiles` for its Celery service. A global copy of anything else would drift from the version a project locks, and its own tool environments would bring pip along with vendored copies of `urllib3` and `msgpack` that scanners flag and no pip release fixes.
- **Rejected:** keeping the tools "for convenience"; patching or ignoring pip's vendored findings.
- **Where:** `docker/Dockerfile.dev` (tools block), `docker/requirements-tools.txt`, the "Left out on purpose" checks in `tests/smoke.sh`.

### 5. System packages: only what every Django project needs

- **Decision:** build-essential and `libpq-dev` (the one source build in a Django stack, `psycopg[c]`), the PostgreSQL client, redis-cli, GNU gettext, git, GitHub CLI, ssh, gnupg and a few shell and network utilities. No `-dev` headers for libraries that ship wheels (Pillow, lxml, cffi, `psycopg[binary]`), no `git-lfs`, no Docker CLI, no ripgrep, fzf, direnv or graphviz.
- **Why:** Pillow, lxml, cryptography, cffi and `psycopg[binary]` publish `cp314` wheels for amd64 and arm64, so their headers are dead weight and attack surface. gettext is required by Django's `makemessages` and `compilemessages`, which otherwise silently create empty files. A project that needs more installs it with `sudo apt-get`.
- **Where:** the apt block in `docker/Dockerfile.dev`; `Lint` fails when an installed package is not documented in the README.

### 6. A non-root user, and the project's environment wins

- **Decision:** user `dev` (UID/GID 1000, passwordless sudo). `/workspace/.venv/bin` is first on `PATH` in every shell, login shells included.
- **Why:** files created in the bind-mounted workspace keep sane ownership; after `uv sync` a project's own tools win with no activation step, and VS Code (which probes the environment with a login shell) sees the same `PATH`.
- **Where:** `docker/Dockerfile.dev`, `scripts/shell_setup.sh` (the profile script), the "Project venv precedence" section of `tests/smoke.sh`.

### 7. Aliases only for tools the image has

- **Decision:** Django (`pm`, `pmr`, …), uv, Git and a few `ls` aliases. No Celery or Docker aliases, no Starship Docker module.
- **Why:** an alias for a missing tool only fails. The eight Django aliases are also part of the contract that `django-template` reads.
- **Where:** `scripts/shell_setup.sh`, the "Shell aliases" table in the README, `tests/smoke.sh`.

### 8. Starship is pinned, with checksums kept in the repository

- **Decision:** `scripts/shell_setup.sh` names one Starship version and the SHA-256 of each architecture's release tarball, and the build fails if a download does not match. The weekly Upkeep run prepares each release that is at least 7 days old on a branch: it computes both checksums from the downloaded tarballs, requires them to equal the digests GitHub reports for the release assets, and changes the version, both checksums and the README; the merge is a reviewed pull request.
- **Why:** running a downloaded install script as root is the pattern supply-chain guidance warns against, and the Dockerfile already avoids it for uv. A checksum published next to the tarball would vouch for a tampered release too, so the checksums live here, where a change needs a review. The weekly rebuild used to publish whatever the newest release was, with no review and no cooldown, while every other dependency waits 7 days; this gives Starship the same treatment.
- **Rejected:** the earlier design (newest release on every build, checked against the checksum published with it), which left a compromised release one weekly rebuild away from `latest`. The cost of pinning is one pull request per Starship release.
- **Where:** `scripts/shell_setup.sh`, `.github/scripts/upkeep.py` (`check_starship`), the `Starship` line of the README (`Lint` checks the version).

### 9. `apt-get upgrade` on every build

- **Decision:** the base image is pinned by digest, and the build upgrades every Debian package on top of it. hadolint's rule against `apt-get upgrade` is ignored, with the reason written next to it. No build uses the layer cache, so the upgrade really runs every time.
- **Why:** a digest-pinned base freezes its packages at that day. Without an upgrade, a rebuild would change nothing, and security fixes (OpenSSL, the kernel headers, Redis) would wait for the next base-image bump. A cached layer has the same effect: the `RUN` step is not executed, so the image keeps the packages of the day the cache was written (the weekly rebuild once published such an image, and later failed the vulnerability gate on a fix Debian already shipped). The cost is that a rebuild is not bit-for-bit reproducible and takes a minute or two longer; every revision is kept for rollback.
- **Where:** `docker/Dockerfile.dev`, `.hadolint.yaml`, the `no-cache` and `cache` inputs in `docker.yml`.

## Supply chain and releases

### 10. Tags: `python-X.Y.Z.R`, `python-X.Y`, `latest`

- **Decision:** `python-X.Y.Z.R` is immutable (Python `X.Y.Z`, image revision `R`); `python-X.Y` and `latest` move to the newest image. A new Python starts at revision 1 (for example `python-3.15.3.1`); any other change takes the next revision and moves the two moving tags. The git tag is created before anything is pushed, and every push-triggered publish (and the first image of a new Python) gets a GitHub Release with the same name.
- **Why:** the image is defined by its Python, as the official `python` images are. Reserving the git tag first keeps the image, tag and release from ever disagreeing, and skips names that release immutability has burned. The dotted numeric form lets Dependabot in a consuming repository order and bump the tag.
- **Rejected:** date and `sha-` tags (the commit is in the image label and the job summary); overwriting a tag.
- **Where:** `docker.yml` (`reserve-tag`, `publish`, `release`), `.github/scripts/reserve-tag.sh` and its tests, `.github/workflows/release.yml`, the `protect-tags` ruleset.

### 11. Release notes are the titles of the merged PRs

- **Decision:** the notes of a release list the PRs merged since the previous release, read from their merge commits (the PR title is the subject, or the first line of the body with GitHub's default message), grouped by Conventional Commit type. The `develop` → `main` merge itself is left out. `Lint` rejects a PR title that is not a Conventional Commit.
- **Why:** a PR is the unit of change, and its title is the only line a reviewer wrote on purpose. GitHub's generated notes are organised by label, which this repository does not maintain.
- **Where:** `.github/scripts/release-notes.sh` and its tests, the PR-title step in `lint.yml`.

### 12. Build and test what is published

- **Decision:** a PR is tested before it merges into `develop`, and the release run on `main` builds and tests the image again right before publishing. The Trivy gate (a CRITICAL finding that already has a fix fails the job) runs in the same test job.
- **Why:** because every build upgrades Debian packages (decision 9), the image published days or weeks after `develop` was tested contains newer packages than the tested one. Testing at publish time means the published image is one that was tested.
- **Where:** `docker.yml` (`test`, `reserve-tag`), `tests/smoke.sh`.

### 13. SBOM, signed provenance, and three scans

- **Decision:** publishing uses Docker's reusable builder (native amd64 and arm64 runners, no emulation, SBOM, keyless Sigstore-signed provenance). The gate before publishing fails on CRITICAL findings with a fix; the scan after publishing is informational and feeds the Security tab with HIGH and CRITICAL findings that have a fix. Every Monday a third scan runs the same gate as the first on the `latest` that is on Docker Hub, and a failure opens the tracking issue (decision 14).
- **Why:** a development image deliberately carries compilers, so a blocking scan of everything would block every release; a blocking scan of the worst findings that can be fixed does not. The weekly scan exists because the other two look at an image once, on the day it is built: a vulnerability disclosed later in something a rebuild cannot fix (`gh`, uv and Starship are Go and Rust binaries) would otherwise stay unnoticed until the next release.
- **Accepted findings:** `.github/vex.openvex.json` (one package version each, with the reason) and `.github/trivy-ignore.rego` (the kernel-headers package, which a container never runs, with the reason).
- **Workflows and build inputs are audited and pinned:** `Lint` runs zizmor (`--offline --min-severity medium`) over the workflow files, which catches an injection or an over-broad permission in a future change. Line 1 of the Dockerfile pins the build frontend (`# syntax=docker/dockerfile:X.Y.Z@sha256:…`) instead of a moving `:1` tag, so a frontend release reaches the build only through a pull request. zizmor and actionlint are pinned in `.github/requirements-lint.txt`, which Dependabot bumps; the frontend is invisible to Dependabot, so the weekly Upkeep run prepares its updates (decision 15).
- **Where:** `docker.yml` (`publish`, `scan`, `scan-published`), `lint.yml` (zizmor step), `.github/requirements-lint.txt`, `docker/Dockerfile.dev` (line 1).

### 14. The weekly rebuild check, and why it dispatches

- **Decision:** every Monday a job on `develop` simulates `apt-get upgrade` inside the published `latest`. If any package is newer, it starts the normal Docker run on `main`; otherwise nothing happens. Starship is not part of this check: it is pinned (decision 8) and moves through a pull request.
- **Why:** Debian, the GitHub CLI and PostgreSQL publish fixes continuously, and a monthly release would leave the image stale in between. Scheduled workflows always run from the default branch (`develop`), which never publishes, so the build itself runs on `main` as an ordinary manual publish.
- **Failures:** these runs are started by the schedule and by `github-actions[bot]`, so GitHub's failure notification reaches nobody. The `report-failure` job keeps one open issue (label `bug`) instead, and each new failure comments on it.
- **Alternative:** delete the dispatch job and the check only reports; every publish is then a human merge. That is the choice made by repositories that publish only on release.
- **Where:** `docker.yml` (`rebuild-check`, `scan-published`, `dispatch-build`, `report-failure`), `.github/scripts/check-rebuild.sh` and its tests.

### 15. What Dependabot cannot update is prepared on a branch every week

- **Decision:** every pin is updated by a bot. Dependabot covers the actions, the python and uv images, the image's CLIs and the linters (`.github/requirements-lint.txt`, moved out of `lint.yml` for this). The weekly **Upkeep** run (`upkeep.yml`) covers the rest: Starship and the Dockerfile syntax frontend (releases at least 7 days old), the Python minor (once Django lists it), the PostgreSQL major (once PGDG ships its client) and the Debian release (once the python image and PGDG support it). For each it makes the edits on a `deps/<name>-<version>` branch, in one commit signed by GitHub, and keeps one issue with a link per branch; the owner opens the pull request, CI checks it, and it merges with the monthly Dependabot pass. What a workflow token cannot change (workflow files, repository settings) is reported in the same issue: a newer image behind `ubuntu-latest`, the actionlint runner-label workaround, and the repository description.
- **Why:** an issue that asks for a hand edit means checksums, digests and README lines typed by hand, months apart, from instructions; a script that makes the edit, tested on every PR (`test-upkeep.py` runs the README sync on each automated edit), makes the same change every time. The pull request stays a human step because one opened with the workflow token never starts `Lint` or `Image tests`, and enabling "Allow GitHub Actions to create and approve pull requests" would widen what every workflow token can do.
- **Rejected:** Renovate, whose regex managers could bump the Starship version but not compute its checksums, and which would run a second update bot next to Dependabot; a GitHub App token to open the pull requests (another secret to rotate, for one click a month); the previous report-only drift issue.
- **Where:** `.github/workflows/upkeep.yml`, `.github/scripts/upkeep.py`, `.github/scripts/test-upkeep.py`, `.github/requirements-lint.txt`.

## Branches and automation

### 16. `develop` is the default branch; nobody pushes to `develop` or `main`

- **Decision:** work goes on a topic branch and reaches `develop` through a PR with `Lint` and `Image tests` green and the branch up to date; Dependabot opens PRs the same way. `main` takes only a PR from `develop`, opened and merged by hand, and every merge into `main` is a release. Every PR is merged with a merge commit.
- **Why:** the model is the one used by the sibling Flutter image repository. Merge commits keep `main` and `develop` from diverging (a squash or rebase into `main` would give it commits `develop` lacks) and let the release notes read PR titles. `main` does not require "up to date": after each release it holds one merge commit `develop` does not.
- **Rejected:** squash merging into `develop` (one commit per PR, but it breaks the rule above for `main` and invites mixed methods); direct pushes to `develop`.
- **Where:** the three ruleset files in `.github/rulesets/`, `.github/workflows/branch-policy.yml` (the `PR source` check, because rulesets cannot restrict a PR's source branch).

### 17. Dependabot: everything, into `develop`, reviewed monthly

- **Decision:** GitHub Actions, the python and uv images and the tool pins are checked weekly after a 7-day cooldown, with no version ignored except Python minors and majors (decision 3). Each ecosystem is grouped; majors arrive alone; up to 10 PRs stay open. Dependabot security updates are on.
- **Why:** the cooldown lets a compromised or broken release be pulled upstream before it reaches a PR. With `develop` as the default branch, security PRs also land on `develop`, so every update is tested before it reaches `main`. A monthly review matches the monthly release.
- **uv comes from Docker Hub:** Dependabot reads publication dates only from Docker Hub, so the cooldown applies to the uv image only when it is pulled from there (`FROM astral/uv:…`, Astral's own image; the digest equals the one on `ghcr.io`).
- **Rejected:** pulling uv from `ghcr.io` with a separate pull-request check for the release age: Dependabot still logged "Cooldown was not applied" and proposed releases at once, and an advisory check does not hold a pull request back.
- **Where:** `.github/dependabot.yml`, the `FROM` lines of `docker/Dockerfile.dev`.

### 18. Rulesets, secrets and labels

- **Decision:** the rulesets are stored as importable JSON; required checks are `PR source`, `Lint` and `Image tests` (never the per-architecture jobs, because a skipped matrix job reports an unexpanded name). The Docker Hub credentials are repository secrets, not an environment: `DOCKERHUB_USERNAME` and one token, `DOCKERHUB_TOKEN`, used by `docker.yml` to publish and by `dockerhub-description.yml` to update the Docker Hub page. Labels are limited to those something uses, are synced from `develop` (the default branch), and `pr-labels.yml` adds them to each PR from its Conventional Commit title; it only adds, and is not a required check.
- **Why:** the JSON files make a recreated repository a matter of importing three files. A job that calls a reusable workflow cannot declare an environment, so repository secrets are the only option for the publish job.
- **Where:** `.github/rulesets/`, `.github/labels.yml` and its two workflows (`labels.yml`, `pr-labels.yml`), [`github-setup.md`](github-setup.md).

## Keeping the documentation true

### 19. Documentation is checked, not trusted

- **Decision:** `Lint` fails when the README disagrees with the code: aliases, pinned tools, apt packages, the Python, PostgreSQL and Debian versions, the formats `django-template` parses, the workflow list, and the size of the Docker Hub page (it truncates at 25 000 bytes). That page is the README without its maintainer sections (repository structure, updating the image), built by `dockerhub-readme.sh`, so the full README on GitHub can grow while the page stays complete. The scripts that carry logic have tests that need only bash.
- **Why:** the README is also the public Docker Hub page, and a stale table there is a public bug.
- **Where:** `.github/scripts/check-readme-sync.sh`, `.github/scripts/dockerhub-readme.sh` (also run by `dockerhub-description.yml`) and the `test-*.sh` scripts, run by `lint.yml`.

### 20. The contract with `django-template`

- **Decision:** four formats are read by the template's weekly check and are part of the runtime contract: `ARG PG_MAJOR=NN`, the first `FROM python:X.Y.Z…`, `FROM astral/uv:X.Y.Z@…`, and one `alias name=` per line. Changing one needs a matching change in the template in the same release; removing a tool or alias is a breaking change (`feat!:`).
- **Where:** the "Parsed by django-template" table in the README, enforced by `check-readme-sync.sh`.

## Deliberately not done

| Not done | Why |
| --- | --- |
| Global ruff, mypy, Celery, Flower, IPython, pgcli, HTTPie | Project-level; each project pins its own (decision 4) |
| ripgrep, fzf, direnv, graphviz, a Docker CLI | Not needed by every project; VS Code ships its own search, and the Docker CLI is useless without a mounted socket |
| `-dev` headers for Pillow, lxml, cffi | Wheels exist for both architectures (decision 5) |
| Python 3.16 | Not yet supported by any Django release (decision 3) |
| Renovate | Dependabot covers every pin |
| A `docker-hub` environment | A reusable-workflow caller cannot declare one (decision 18) |
| Required reviewers | There is one maintainer, and an author cannot approve their own PR; raise the count when a second maintainer joins |
| OpenSSF Scorecard and a dependency-review workflow | Optional extras; Dependabot alerts, CodeQL, secret scanning and the Trivy gate already cover the same ground |
| Letting a weekly rebuild move Starship to its newest release | A binary from outside the repository would reach `latest` with no review and no cooldown; it is pinned instead (decision 8) |
