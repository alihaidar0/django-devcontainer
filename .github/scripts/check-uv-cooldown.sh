#!/usr/bin/env bash
# =============================================================
#  check-uv-cooldown.sh — is the pinned uv image old enough?
#
#  Dependabot applies a 7-day cooldown to every dependency whose registry
#  reports a publication date. ghcr.io (where the uv image is pulled from) does
#  not, so Dependabot proposes uv releases at once and warns "Cooldown was not
#  applied". Astral publishes the same image, with the same digest, on Docker
#  Hub, which does report when a tag was pushed; this script reads the age from
#  there and warns while the release is younger than the cooldown, with the
#  exact UTC time from which it may be merged.
#
#  Usage:   check-uv-cooldown.sh [Dockerfile] [min_days]
#           defaults: docker/Dockerfile.dev, 7
#  Output:  a Markdown line on $GITHUB_STEP_SUMMARY when it is set; a GitHub
#           Actions warning annotation while the release is too young.
#  Exit:    0 old enough, or too young (a warning: the check is advisory and
#           must not turn a PR red) · 1 when the age could not be determined
#           (a check that cannot tell must not pass silently).
# =============================================================
set -euo pipefail

dockerfile="${1:-docker/Dockerfile.dev}"
min_days="${2:-7}"
summary="${GITHUB_STEP_SUMMARY:-/dev/null}"

warn() {
  echo "::warning title=uv cooldown::$1"
  echo "⚠️ $1"
  echo "⚠️ uv cooldown: $1" >> "${summary}"
}

fail() {
  echo "❌ $1"
  echo "❌ uv cooldown: $1" >> "${summary}"
  exit 1
}

version="$(grep -oE '^FROM ghcr\.io/astral-sh/uv:[0-9]+\.[0-9]+\.[0-9]+' "${dockerfile}" | head -1 | grep -oE '[0-9.]+$' || true)"
[ -n "${version}" ] || fail "no 'FROM ghcr.io/astral-sh/uv:X.Y.Z@…' line found in ${dockerfile}."

tag_json="$(curl -fsS --retry 3 --max-time 30 \
  "https://hub.docker.com/v2/repositories/astral/uv/tags/${version}")" \
  || fail "could not read astral/uv:${version} from Docker Hub (not published there yet, or Docker Hub is unreachable); re-run the check later."

pushed="$(sed -n 's/.*"tag_last_pushed": *"\([^"]*\)".*/\1/p' <<< "${tag_json}")"
[ -n "${pushed}" ] || fail "Docker Hub gave no push date for astral/uv:${version}."

pushed_epoch="$(date -u -d "${pushed}" +%s)"
ready_epoch=$((pushed_epoch + min_days * 86400))
now_epoch="$(date -u +%s)"
age_days=$(((now_epoch - pushed_epoch) / 86400))
pushed_at="$(date -u -d "@${pushed_epoch}" '+%Y-%m-%d %H:%M UTC')"
ready_at="$(date -u -d "@${ready_epoch}" '+%Y-%m-%d %H:%M UTC')"

if [ "${now_epoch}" -lt "${ready_epoch}" ]; then
  warn "uv ${version} was published ${pushed_at} (${age_days} day(s) ago), inside the ${min_days}-day cooldown. Merge it after ${ready_at}."
  exit 0
fi

echo "✅ uv ${version} is ${age_days} days old, published ${pushed_at} (cooldown: ${min_days} days)."
echo "✅ uv cooldown: \`${version}\` is ${age_days} days old, published ${pushed_at} (cooldown: ${min_days} days)" >> "${summary}"
