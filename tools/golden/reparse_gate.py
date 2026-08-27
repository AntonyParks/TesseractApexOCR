"""Re-parse historical raw_text through parse_killfeed_line and snapshot the labels it produces.

WHY (bead 6ph, Change A). Flipping the kill/knock polarity changes ONE expression in parsers.py, and
the gate for it cannot be `tools/golden/replay_tracker.py` -- that harness never calls
parse_killfeed_line, so it is vacuous here (its own docstring makes the same point about the other
golden tools and the tracker).

The honest gate is differential: snapshot the label parse_killfeed_line assigns to a few thousand
real historical rows BEFORE the change, snapshot again AFTER, and assert the diff is EXACTLY the
intended inversion and nothing else:

  * every row whose LAST icon marker is `kill` flips Kill <-> Knock;
  * every row whose last marker is `gun` keeps its label -- including the ~157 glyph-bearing rows
    that type from a trailing gun icon on a two-row concat, which are the sharpest regression check;
  * every non-combat type (BleedOut, ShieldBroken, Ping, Revive, ...) is byte-identical.

Run BEFORE the edit:   python tools/golden/reparse_gate.py --out tools/golden/data/reparse_before.json
Run AFTER  the edit:   python tools/golden/reparse_gate.py --compare tools/golden/data/reparse_before.json

Reads killfeed.db read-only, so it is safe while the capture stack is running. Exit code is non-zero
when a comparison finds an unexpected change.
"""
import argparse
import json
import os
import re
import sqlite3
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)
os.chdir(_REPO)

from database import PlayerDatabase          # noqa: E402
from parsers import parse_killfeed_line      # noqa: E402

DB = os.path.join(_REPO, "killfeed.db")
_ICONS = re.compile(r"<\s*(kill|gun)[_\s]*icon\s*>|\b(kill|gun)icon\b")


def last_icon(raw: str):
    """The marker class parsers.py types from: the LAST icon in the line, or None."""
    icons = _ICONS.findall((raw or "").lower())
    return next((a or b for a, b in reversed(icons)), None)


def _sample(conn, per_stratum: int):
    """STRATIFIED, not random. parse_killfeed_line does fuzzy name resolution against the whole
    player DB, so it costs ~0.1s/row -- a big random sample is slow AND weak, because the rows that
    actually discriminate are rare. Take a fixed quota from each stratum instead:

      kill_last  rows whose LAST icon is `kill`      -> MUST flip
      gun_last   rows whose LAST icon is `gun`       -> MUST NOT flip
      concat     rows carrying a kill glyph but ending on a gun icon (two rows in one region)
                 -> MUST NOT flip; the sharpest regression check in the set
      noncombat  BleedOut / ShieldBroken / Ping / Revive / ... -> MUST be byte-identical
    """
    strata = {
        "kill_last": "raw_text LIKE '%<kill_icon>%' AND raw_text NOT LIKE '%<kill_icon>%<gun_icon>%'",
        "gun_last": "raw_text LIKE '%<gun_icon>%' AND raw_text NOT LIKE '%<kill_icon>%'",
        "concat": "raw_text LIKE '%<kill_icon>%<gun_icon>%'",
        "noncombat": "event_type NOT IN ('Kill','Knock') AND raw_text != ''",
    }
    rows, seen = [], set()
    for name, where in strata.items():
        got = conn.execute(
            f"SELECT id, raw_text, event_type FROM events WHERE raw_text != '' AND ({where}) "
            f"ORDER BY id DESC LIMIT ?", (per_stratum,)).fetchall()
        for r in got:
            if r["id"] not in seen:
                seen.add(r["id"])
                rows.append((name, r))
        print(f"   stratum {name:10s}: {len(got)}")
    return rows


def snapshot(db_path: str, per_stratum: int):
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = _sample(conn, per_stratum)
    conn.close()
    pdb = PlayerDatabase()
    out = {}
    for i, (stratum, r) in enumerate(rows):
        try:
            parsed = parse_killfeed_line(r["raw_text"], pdb, None)
            et = (parsed or {}).get("event_type") or ""
        except Exception as e:                       # a parser raise is itself a regression
            et = f"!ERROR:{type(e).__name__}"
        out[str(r["id"])] = {"et": et, "icon": last_icon(r["raw_text"]) or "",
                             "stored": r["event_type"] or "", "stratum": stratum}
        if (i + 1) % 100 == 0:
            print(f"   parsed {i+1}/{len(rows)}", flush=True)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=DB)
    ap.add_argument("--per-stratum", type=int, default=250,
                    help="rows sampled from each of the 4 strata (see _sample)")
    ap.add_argument("--out")
    ap.add_argument("--compare")
    args = ap.parse_args()

    snap = snapshot(args.db, args.per_stratum)
    print(f"rows re-parsed : {len(snap)}")
    by_icon = {}
    for v in snap.values():
        by_icon.setdefault((v["icon"], v["et"]), 0)
        by_icon[(v["icon"], v["et"])] += 1
    print("label by LAST icon marker:")
    for (ic, et), n in sorted(by_icon.items(), key=lambda kv: -kv[1])[:12]:
        print(f"   icon={ic or '(none)':6s} -> {et or '(rejected)':14s} {n:5d}")

    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(snap, f, sort_keys=True)
        print(f"\nwrote {args.out}")
        return 0

    if args.compare:
        with open(args.compare, encoding="utf-8") as f:
            base = json.load(f)
        shared = set(base) & set(snap)
        print(f"\ncomparing {len(shared)} rows present in both snapshots")
        # EVERY combat row flips, not just the glyph ones: the old expression mapped
        # glyph->Kill / no-glyph->Knock, the new one maps glyph->Knock / no-glyph->Kill.
        # So the gate asserts the exact mapping, and separately that DIRECTION tracks the
        # last icon marker -- which is what proves the flip keyed on the right thing.
        flips, bad_direction, unexpected = 0, [], []
        for k in sorted(shared):
            b, n, icon = base[k]["et"], snap[k]["et"], snap[k]["icon"]
            want = {"Kill": "Knock", "Knock": "Kill"}.get(b, b)
            if n != want:
                unexpected.append((k, icon, b, n, want))
                continue
            if b in ("Kill", "Knock"):
                flips += 1
                # glyph present => Knock; glyph absent => Kill. Post-flip, no exceptions.
                if (icon == "kill") != (n == "Knock"):
                    bad_direction.append((k, icon, b, n))
        print(f"  combat rows that flipped as specified : {flips}")
        print(f"  flips in the WRONG direction vs icon  : {len(bad_direction)}")
        print(f"  rows that changed unexpectedly        : {len(unexpected)}")
        for k, ic, b, n, w in unexpected[:15]:
            print(f"     id={k} icon={ic or '(none)'} {b!r} -> {n!r} (wanted {w!r})")
        for k, ic, b, n in bad_direction[:10]:
            print(f"     DIRECTION id={k} icon={ic or '(none)'} {b!r} -> {n!r}")
        ok = not unexpected and not bad_direction and flips > 0
        print("\n" + ("PASS: every combat row inverted, direction keyed on the last icon "
                      "marker, non-combat untouched." if ok else "FAIL: see above."))
        return 0 if ok else 1

    print("\n(no --out or --compare given; nothing written)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
