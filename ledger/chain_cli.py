#!/usr/bin/env python3
"""Agents & Backlog append-only action ledger (Cosmos-style, SHA-256 hash-chained).

Fleet convention: same block shape as the other bot ledgers (one dated sentence per block).

Zero dependencies. Python 3.9+.

Every real action (Edgar's or an agent's) becomes ONE block holding ONE dated
sentence. Blocks are never edited or removed; verification recomputes every
hash and every prev_hash link from genesis (height 0).

This is a local, append-only hash chain with a Cosmos-SDK-shaped export. It is
NOT a running Cosmos validator and is NOT broadcast to any public chain.

Usage:
  chain_cli.py init                                   # create genesis if absent
  chain_cli.py append --actor edgar --source-type text_message \
      --sentence "Edgar asked ..." [--files a b] [--source-ref t3669u]
  chain_cli.py verify                                 # exit 0 = VALID
  chain_cli.py tip                                    # latest height + hash
  chain_cli.py show [--last N]
  chain_cli.py export-cosmos [--out FILE]             # Cosmos-style blocks/txs JSON
"""
import argparse
import datetime as _dt
import hashlib
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CHAIN_PATH = os.environ.get("AB_CHAIN_PATH", os.path.join(HERE, "cosmos_chain.jsonl"))
CHAIN_ID = "agents-backlog-ledger-1"
SCHEMA = "agents-backlog.ledger.block.v1"
GENESIS_PREV = "0" * 64
ACTORS = ("edgar", "agent", "system")
SOURCE_TYPES = (
    "genesis", "text_message", "call", "voice_memo", "document", "email",
    "action", "file_update", "mirror_sync", "verification", "config_update",
)


def _et_zone():
    try:
        from zoneinfo import ZoneInfo  # py3.9+
        return ZoneInfo("America/Detroit")
    except Exception:
        return _dt.timezone(_dt.timedelta(hours=-5), "ET")


def now_pair(at_utc=None):
    utc = at_utc or _dt.datetime.now(_dt.timezone.utc)
    utc = utc.replace(microsecond=0)
    et = utc.astimezone(_et_zone())
    return et.isoformat(), utc.isoformat().replace("+00:00", "Z")


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def block_hash(block):
    body = {k: v for k, v in block.items() if k != "hash"}
    return hashlib.sha256(canonical(body).encode("utf-8")).hexdigest()


def load(path=CHAIN_PATH):
    blocks = []
    if not os.path.exists(path):
        return blocks
    with open(path, "r", encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                blocks.append(json.loads(line))
            except ValueError:
                raise SystemExit("ledger line %d is not valid JSON" % n)
    return blocks


def verify(blocks):
    """Return (ok, problems)."""
    problems = []
    prev = GENESIS_PREV
    for i, b in enumerate(blocks):
        if b.get("height") != i:
            problems.append("height %r at index %d" % (b.get("height"), i))
        if b.get("prev_hash") != prev:
            problems.append("prev_hash break at height %d" % i)
        if block_hash(b) != b.get("hash"):
            problems.append("hash mismatch at height %d" % i)
        if not isinstance(b.get("sentence"), str) or not b["sentence"].strip():
            problems.append("empty sentence at height %d" % i)
        prev = b.get("hash")
    return (not problems), problems


def single_sentence(text):
    s = " ".join(str(text).split())
    if not s:
        raise SystemExit("sentence must not be empty")
    if s[-1] not in ".!?":
        s += "."
    return s


def _write_line(path, block):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(canonical(block) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def make_block(height, prev_hash, actor, source_type, sentence, files=None,
               source_ref=None, host=None, at_utc=None):
    et, utc = now_pair(at_utc)
    block = {
        "schema": SCHEMA,
        "chain_id": CHAIN_ID,
        "height": height,
        "timestamp_et": et,
        "timestamp_utc": utc,
        "actor": actor,
        "source_type": source_type,
        "sentence": single_sentence(sentence),
        "files_touched": sorted(set(files or [])),
        "source_ref": source_ref,
        "host": host or os.environ.get("AB_HOST", "unknown"),
        "prev_hash": prev_hash,
    }
    block["hash"] = block_hash(block)
    return block


def init(path=CHAIN_PATH, at_utc=None):
    blocks = load(path)
    if blocks:
        return blocks[0]
    g = make_block(0, GENESIS_PREV, "system", "genesis",
                   "Genesis: the Agents & Backlog append-only action ledger agents-backlog-ledger-1 was opened on the Linux box, GbotAR0 single writer, with Mac Studio, Mac Mini and MacBook Air as mirrors",
                   files=["ledger/cosmos_chain.jsonl"], source_ref="edgar-2026-12-04-1439-et",
                   host="box", at_utc=at_utc)
    _write_line(path, g)
    return g


def append(actor, source_type, sentence, files=None, source_ref=None, host=None,
           path=CHAIN_PATH, at_utc=None):
    if actor not in ACTORS:
        raise SystemExit("actor must be one of %s" % (ACTORS,))
    if source_type not in SOURCE_TYPES:
        raise SystemExit("source_type must be one of %s" % (SOURCE_TYPES,))
    blocks = load(path)
    if not blocks:
        init(path)
        blocks = load(path)
    ok, problems = verify(blocks)
    if not ok:
        raise SystemExit("refusing to append to a broken chain: %s" % "; ".join(problems[:5]))
    tip = blocks[-1]
    b = make_block(tip["height"] + 1, tip["hash"], actor, source_type, sentence,
                   files, source_ref, host, at_utc)
    _write_line(path, b)
    return b


def export_cosmos(blocks):
    """Cosmos-SDK-shaped view: one block per action, one tx per block."""
    out = []
    for b in blocks:
        msg = {
            "@type": "/agentsbacklog.ledger.v1.MsgRecordAction",
            "actor": b["actor"],
            "source_type": b["source_type"],
            "sentence": b["sentence"],
            "files_touched": b.get("files_touched", []),
            "source_ref": b.get("source_ref"),
        }
        tx = {"body": {"messages": [msg], "memo": b["sentence"], "timeout_height": "0"},
              "auth_info": {"signer_infos": [], "fee": {"amount": [], "gas_limit": "0"}},
              "signatures": []}
        tx_hash = hashlib.sha256(canonical(tx).encode("utf-8")).hexdigest().upper()
        out.append({
            "block_id": {"hash": b["hash"].upper()},
            "block": {
                "header": {"chain_id": b["chain_id"], "height": str(b["height"]),
                           "time": b["timestamp_utc"],
                           "last_block_id": {"hash": b["prev_hash"].upper()},
                           "proposer_address": b.get("host", "unknown")},
                "data": {"txs": [tx]},
            },
            "tx_hash": tx_hash,
        })
    return {"chain_id": CHAIN_ID, "note": "local append-only ledger; not broadcast to any public Cosmos chain",
            "blocks": out}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--chain", default=CHAIN_PATH)
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("init")
    a = sub.add_parser("append")
    a.add_argument("--actor", required=True, choices=ACTORS)
    a.add_argument("--source-type", required=True, choices=SOURCE_TYPES)
    a.add_argument("--sentence", required=True)
    a.add_argument("--files", nargs="*", default=[])
    a.add_argument("--source-ref")
    a.add_argument("--host")
    sub.add_parser("verify")
    sub.add_parser("tip")
    s = sub.add_parser("show")
    s.add_argument("--last", type=int, default=10)
    e = sub.add_parser("export-cosmos")
    e.add_argument("--out")
    args = p.parse_args(argv)
    path = args.chain
    if args.cmd == "init":
        print(canonical(init(path)))
    elif args.cmd == "append":
        print(canonical(append(args.actor, args.source_type, args.sentence, args.files,
                               args.source_ref, args.host, path)))
    elif args.cmd == "verify":
        blocks = load(path)
        ok, problems = verify(blocks)
        tip = blocks[-1] if blocks else None
        print(json.dumps({"status": "VALID" if ok and blocks else "INVALID",
                          "blocks": len(blocks),
                          "tip_height": tip["height"] if tip else None,
                          "tip_hash": tip["hash"] if tip else None,
                          "problems": problems}, indent=2))
        return 0 if ok and blocks else 1
    elif args.cmd == "tip":
        blocks = load(path)
        print(canonical(blocks[-1]) if blocks else "{}")
    elif args.cmd == "show":
        for b in load(path)[-args.last:]:
            print("#%d %s [%s/%s] %s" % (b["height"], b["timestamp_et"], b["actor"], b["source_type"], b["sentence"]))
    elif args.cmd == "export-cosmos":
        data = json.dumps(export_cosmos(load(path)), indent=2)
        if args.out:
            with open(args.out, "w", encoding="utf-8") as fh:
                fh.write(data + "\n")
            print(args.out)
        else:
            print(data)
    else:
        p.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
