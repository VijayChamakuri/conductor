#!/usr/bin/env bash
# Download one seed's official grading report from the swebench-grade workflow:
#   scripts/swebench-download.sh RUN_ID CAMPAIGN/seed-N
# CAMPAIGN is one folder name under evals/swebench (dots allowed, as in
# gemini-3.1-flash-lite). It may not be "." or "..", contain "..", or contain
# a slash, so the report always lands inside evals/swebench/CAMPAIGN.
set -euo pipefail
cd "$(dirname "$0")/.."
usage() {
  echo "Usage: scripts/swebench-download.sh RUN_ID CAMPAIGN/seed-N" >&2
  exit 2
}
[[ $# -eq 2 ]] || usage
[[ $1 =~ ^[0-9]+$ ]] || usage
[[ $2 =~ ^[A-Za-z0-9][A-Za-z0-9._-]*/seed-[1-3]$ ]] || usage
[[ $2 != *..* ]] || usage
gh run download "$1" --repo VijayChamakuri/conductor --name swebench-report \
  --dir "evals/swebench/$2/report"
