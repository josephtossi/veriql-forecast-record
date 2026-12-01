# python3 scripts/check_seals.py data/seals/20*.json
# From "How to check the record" at https://forecast.veriql.app/api (standard library only).
# Give the day files oldest first. Prints one line per seal: ok, or BROKEN for a seal that
# does not fit the one before it. Saves each FreeTSA time-stamp as <seq>.tsr in the current folder.
import base64, hashlib, json, struct, sys

if len(sys.argv) < 2:
    sys.exit("give the day files, oldest first")
prev_head, prev_seq, f_to, o_to, r_to, w_to, fmt, broken = bytes(32), 0, 0, 0, 0, 0, 1, False
for path in sys.argv[1:]:
    for s in json.load(open(path))["seals"]:
        leaves = bytes.fromhex(s["leaves_hex"])
        digest = hashlib.sha256(leaves).digest()
        head = hashlib.sha256(bytes.fromhex(s["prev_head"]) + digest + struct.pack(">QQ", s["seq"], s["sealed_at"])).hexdigest()
        # a seal of format 1 has no idea ranges: they are empty and start at 1 (r_to = w_to = 0 before them)
        r_from, r_end, w_from, w_end = (s.get(k, d) for k, d in (("r_from", r_to + 1), ("r_to", r_to), ("w_from", w_to + 1), ("w_to", w_to)))
        rows = (s["f_to"] - s["f_from"] + 1) + (s["o_to"] - s["o_from"] + 1) + (r_end - r_from + 1) + (w_end - w_from + 1)
        ok = (
            s["seq"] == prev_seq + 1
            and s["format"] >= fmt
            and s["prev_head"] == prev_head.hex()
            and s["rows_digest"] == digest.hex()
            and s["head"] == head
            and s["f_from"] == f_to + 1 and s["o_from"] == o_to + 1
            and s["f_to"] >= s["f_from"] - 1 and s["o_to"] >= s["o_from"] - 1
            and r_from == r_to + 1 and w_from == w_to + 1 and r_end >= r_from - 1 and w_end >= w_from - 1
            and (s["format"] < 2 or all(k in s for k in ("r_from", "r_to", "w_from", "w_to")))
            and s["n"] == rows and len(leaves) == 32 * rows
        )
        line = f'{s["seq"]} {"ok" if ok else "BROKEN"}'
        if s["stamped"] == 1:
            open(f'{s["seq"]}.tsr', "wb").write(base64.b64decode(s["tsr_b64"]))
            line += f'  head {s["head"]}  time-stamp saved as {s["seq"]}.tsr'
        print(line)
        broken = broken or not ok
        prev_seq, prev_head, f_to, o_to, r_to, w_to, fmt = s["seq"], bytes.fromhex(s["head"]), s["f_to"], s["o_to"], r_end, w_end, s["format"]
sys.exit(1 if broken else 0)
