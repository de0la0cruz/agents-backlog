"""Shared privacy deny-list for agents-backlog (stdlib only).

This public file holds NO private names. Two sources are used together:
  1. A host-local, never-committed deny file: one case-insensitive regex per line
     ("#" comments allowed). Path: $AB_PRIVATE_DENY, else ~/.git-mesh/private-deny.txt.
     See private-deny.example.txt (placeholders only).
  2. A built-in fallback of SHA-256 hashes of lowercased, hyphen-joined terms. Text is
     tokenised into [a-z0-9]+ words; every window of 1-4 words (and its prefixes at the
     known term lengths) is hashed and compared. Hashes cannot be read back into names.
Run `python3 scripts/privacy_terms.py --scan DIR` to scan a tree with both sources.
"""
import hashlib
import os
import re
import sys

_HASHES = frozenset([
    "098630a4745619dc64501780878d1e24119a0041357bad87040d00c7be1b16ed",
    "0ec72a4fe0921dd32ef5a0faba0d22290a50699dd726b43b3cad8a6dc3b8734d",
    "21a7f61c15cef4ddedae076d6b7393f1d3d4a9b5c870df60ca0c59b195ef1602",
    "365cdec9744938ce39ba33640c303a764be5958cf15d81b9cbe24f4d0325a5e9",
    "71f1f3240b282d87424666afdc21e4ba146092d81e203f63a67afbf1a03fe444",
    "74bbbe0957dff13978b4ded48bbed8805447416a649809c11750b4ecb7f04b46",
    "96acc6b64c74f9d87277e0efd7c7bb3138af2a0871feb2efb414fe810e9f0f0e",
    "a06868f203cd2e0aa6cac6218534a4d5b1cada8705d0658bf5a6360993136e96",
    "a259e614f1c6b7b56a994b2ace0f566e923935022ec8e525e87e19642e25b9d8",
    "aa039b72a18e95912cbd98cb0f83c31c244bf0b094e1140f7958f70a84e9da29",
    "cbd2af8c386e14c968553fddf9815c10d35af4b2ef9f947e20a79f7ed827300e",
    "e599dbe7d74273762b3b23cc0f9203fb5556c8a99d964b59f8429e629417ed25",
    "fe35a9b3eecd3c5c3abe136ed69e4b6e0536ce1918399200d4bd59ee836859b2",
])
_LENS = (6, 7, 8, 9, 10, 11, 12, 15, 16, 19, 21)
_WORD = re.compile(r"[a-z0-9]+")
_EXTERNAL = None


def _external_patterns():
    global _EXTERNAL
    if _EXTERNAL is None:
        pats = []
        path = os.environ.get("AB_PRIVATE_DENY") or os.path.expanduser("~/.git-mesh/private-deny.txt")
        try:
            for line in open(path, encoding="utf-8"):
                line = line.strip()
                if line and not line.startswith("#"):
                    try:
                        pats.append(re.compile(line, re.I))
                    except re.error:
                        pats.append(re.compile(re.escape(line), re.I))
        except OSError:
            pass
        _EXTERNAL = pats
    return _EXTERNAL


def _reload_external():
    global _EXTERNAL
    _EXTERNAL = None


def _hash_hit(text):
    words = _WORD.findall((text or "").lower())
    seen = set()
    for i in range(len(words)):
        for n in range(1, 5):
            if i + n > len(words):
                break
            joined = "-".join(words[i:i + n])
            for ln in _LENS:
                if ln > len(joined):
                    break
                cand = joined[:ln]
                if cand in seen:
                    continue
                seen.add(cand)
                if hashlib.sha256(cand.encode()).hexdigest() in _HASHES:
                    return True
    return False


def has_private(text):
    t = text or ""
    return any(p.search(t) for p in _external_patterns()) or _hash_hit(t)


# Task titles carrying any of these words are dropped from the public import
# (accounts, credentials, payments, holds, personal items). Private names are
# handled separately by has_private().
TASK_DENY_WORDS = [
    "pat", "pats", "token", "tokens", "sign-in", "signin", "password", "account", "accounts",
    "payment", "payments", "crypto", "card", "shopify", "private", "secret", "secrets",
    "leaked", "key", "keys", "credential", "credentials", "iphone", "iphones", "family",
    "court", "personal", "ag-ng-2", "agng2", "hold", "held", "lawyer", "medical", "bank",
]

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?<![\w.])(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?![\w.])")
TOKEN_RE = re.compile(r"(ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9]{20,}|xox[abp]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----)")


def deny_task(title):
    t = (title or "").lower()
    if has_private(title) or EMAIL_RE.search(title or "") or PHONE_RE.search(title or ""):
        return True
    words = set(re.findall(r"[a-z0-9-]+", t))
    return any(w in words for w in TASK_DENY_WORDS if " " not in w) or any(w in t for w in TASK_DENY_WORDS if " " in w)


def scan_tree(root):
    hits = []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in (".git", "node_modules", "runs", "__pycache__")]
        for f in fns:
            fp = os.path.join(dp, f)
            try:
                txt = open(fp, encoding="utf-8").read()
            except (OSError, UnicodeDecodeError):
                continue
            if has_private(txt):
                hits.append(os.path.relpath(fp, root))
    return hits


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--scan":
        h = scan_tree(sys.argv[2])
        for x in h:
            print("PRIVATE NAME HIT in", x)
        sys.exit(1 if h else 0)
    print(__doc__)
