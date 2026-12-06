#!/usr/bin/env bash
# Secret/identifier scan of the working tree and (if present) full Git history.
# Optional: URF_FORBIDDEN_REGEX (e.g. supplied from a private CI secret) adds
# operator-specific identifiers (production hostnames, callsigns, IPs) that must
# never appear in the distribution. Matches are reported by file/commit only;
# matched text is never printed.
set -euo pipefail
cd "$(dirname "$0")/.."
PATTERNS='-----BEGIN [A-Z ]*PRIVATE KEY-----|gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{40,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,}|sk-[A-Za-z0-9]{32,}|AIza[0-9A-Za-z_-]{35}'
# Secret-looking assignments in INI-style files (generated configs must never be committed).
INI_PAT='^[[:space:]]*(Password|Passphrase|Secret|Token)[[:space:]]*=[[:space:]]*[^[:space:]<{$]'
fail=0
report() { echo "[FAIL] $1"; fail=1; }

tree_hits=$(grep -rIlE --exclude-dir=.git --exclude=secret_scan.sh -e "$PATTERNS" . || true)
[ -z "$tree_hits" ] || report "credential pattern in working tree: $(echo $tree_hits)"
ini_hits=$(grep -rIlE --exclude-dir=.git --include='*.ini' --include='*.conf' -e "$INI_PAT" . || true)
[ -z "$ini_hits" ] || report "secret-like assignment in config file: $(echo $ini_hits)"
if [ -n "${URF_FORBIDDEN_REGEX:-}" ]; then
  f=$(grep -rIliE --exclude-dir=.git -e "$URF_FORBIDDEN_REGEX" . || true)
  [ -z "$f" ] || report "forbidden operator identifier in working tree: $(echo $f)"
fi
for f in $(git ls-files 2>/dev/null | grep -E '(^|/)(urfd\.ini|tcd\.ini|.*\.pem|.*\.key|health-policy\.json|install-manifest\.json)$' || true); do
  report "generated/secret file tracked: $f"
done

if git rev-parse --git-dir >/dev/null 2>&1; then
  n=$(git rev-list --all | wc -l)
  hist=$(git log --all -p --no-color -G"$PATTERNS" --pretty=format:'%h' -- . ':!tests/secret_scan.sh' | grep -E '^[0-9a-f]{7,}$' | sort -u || true)
  [ -z "$hist" ] || report "credential pattern in history commits: $(echo $hist)"
  if [ -n "${URF_FORBIDDEN_REGEX:-}" ]; then
    hist=$(git log --all -p --no-color -i -G"$URF_FORBIDDEN_REGEX" --pretty=format:'%h' | grep -E '^[0-9a-f]{7,}$' | sort -u || true)
    [ -z "$hist" ] || report "forbidden identifier in history commits: $(echo $hist)"
  fi
  echo "[INFO] scanned $n commits"
else
  echo "[INFO] no Git metadata; history not scanned"
fi
[ $fail = 0 ] && echo "[PASS] secret/identifier scan" || exit 1
