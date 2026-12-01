#!/usr/bin/env python3
"""Copy the public Veriql Forecast record into data/. Standard library only.

Seal day files are append-only here: every seal already copied must come back
unchanged. If one changes, or a day goes missing, the old copy stays, the run
reports it and exits 1.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone

BASE = "https://forecast.veriql.app/v1"
HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.normpath(os.path.join(HERE, "..", "data"))
UA = "veriql-forecast-record/1 (+https://github.com/josephtossi/veriql-forecast-record)"
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}\.json$")


def fetch(path):
    for attempt in (1, 2, 3):
        try:
            req = urllib.request.Request(BASE + path, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.load(resp)
        except Exception as exc:  # network or 5xx: try again, then give up
            if attempt == 3:
                raise
            print(f"retry {path}: {exc}", file=sys.stderr)
            time.sleep(15 * attempt)


def read(rel):
    path = os.path.join(DATA, rel)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_text(rel, text):
    path = os.path.join(DATA, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    old = None
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            old = f.read()
    if old != text:
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        print("updated", rel)


def write_json(rel, obj):
    write_text(rel, json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def without_time(obj):
    return {k: v for k, v in obj.items() if k != "generated_at"}


def snapshot(path, rel):
    """Keep a snapshot; a new generated_at alone is not a change."""
    new = fetch(path)
    old = read(rel)
    if old is None or without_time(old) != without_time(new):
        write_json(rel, new)


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def main():
    problems = []
    latest = fetch("/seals")
    days = latest["days"]

    seal_dir = os.path.join(DATA, "seals")
    if os.path.isdir(seal_dir):
        for name in sorted(os.listdir(seal_dir)):
            if DAY.match(name) and name[:-5] not in days:
                problems.append(f"{name[:-5]}: copied here earlier, no longer listed by /v1/seals")

    for day in days:
        rel = f"seals/{day}.json"
        new = fetch(f"/seals/{day}")
        old = read(rel)
        if old is not None and new["seals"][: len(old["seals"])] != old["seals"]:
            problems.append(f"{day}: a seal already copied here came back different; the old copy is kept")
            continue
        write_json(rel, new)
    write_json("seals/latest.json", latest)

    files = sorted(os.path.join(seal_dir, n) for n in os.listdir(seal_dir) if DAY.match(n))
    lines = ["seq\tsealed_at_utc\tstamped\thead"]
    for path in files:
        with open(path, encoding="utf-8") as f:
            for s in json.load(f)["seals"]:
                lines.append(f'{s["seq"]}\t{utc(s["sealed_at"])}\t{s["stamped"]}\t{s["head"]}')
    write_text("heads.tsv", "\n".join(lines) + "\n")

    with tempfile.TemporaryDirectory() as tmp:  # the check script saves .tsr files in its working folder
        check = subprocess.run(
            [sys.executable, "-I", os.path.join(HERE, "check_seals.py"), *files],
            cwd=tmp, capture_output=True, text=True,
        )
    broken = [l for l in check.stdout.splitlines() if "BROKEN" in l]
    if check.returncode != 0:
        problems.append("check_seals.py: " + ("; ".join(broken) or check.stderr.strip() or "failed"))
    else:
        print(f"chain ok: {len(lines) - 1} seals, newest head {latest['head']}")

    snapshot("/scorecard", "scorecard.json")
    snapshot("/record", "record.json")
    snapshot("/evolution", "evolution.json")

    for p in problems:
        print("PROBLEM", p, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
