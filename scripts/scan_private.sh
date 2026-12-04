#!/usr/bin/env bash
# Repo-wide grep scan: emails, phone numbers, tokens/keys, private repo and private-seat names.
# Usage: scripts/scan_private.sh [DIR]   (exit 0 = CLEAN). Private names come from privacy_terms.py (host-local deny file + hashed fallback); none are stored in this repo.
D="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
EX=(--exclude-dir=.git --exclude-dir=node_modules --exclude-dir=runs --exclude-dir=__pycache__ --exclude=scan_private.sh)
fail=0
r=$(python3 "$(dirname "$0")/privacy_terms.py" --scan "$D"); [ -n "$r" ] && { echo "PRIVATE NAMES:"; echo "$r" | cut -c1-200; fail=1; }
r=$(grep -rIoE "[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}" "${EX[@]}" "$D"); [ -n "$r" ] && { echo "EMAILS:"; echo "$r"; fail=1; }
r=$(grep -rIoE "(\+?1[ .-]?)?\(?[0-9]{3}\)?[ .-][0-9]{3}[ .-][0-9]{4}\b" "${EX[@]}" "$D" | grep -vE "[0-9]{4}-[0-9]{2}-[0-9]{2}"); [ -n "$r" ] && { echo "PHONES:"; echo "$r"; fail=1; }
r=$(grep -rIoE "ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9]{20,}|xox[abp]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|BEGIN [A-Z ]*PRIVATE KEY" "${EX[@]}" "$D"); [ -n "$r" ] && { echo "TOKENS:"; echo "$r"; fail=1; }
[ $fail = 0 ] && echo "scan: CLEAN ($D)"; exit $fail
