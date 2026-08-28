"""Score the same-frame pair verdict against the icon path, and against time.

WHY (bead 6ph). `killfeed_pairs` decides kill-vs-knock by comparing two rows of ONE event seen in
ONE frame -- the upper row is the finish, because Apex lists the killfeed newest-first. That verdict
is being recorded to `events.pair_verdict` while `PAIR_VERDICT_ENABLED` is False, so it can be
measured before it is ever allowed to decide an `event_type`. This is the instrument for that.

Three things it reports, the last of which is the interesting one:

  COVERAGE   how many rows carry a verdict at all. Partial by design -- a pair needs both rows
             visible and read in the same frame.
  AGREEMENT  verdict vs the icon-derived event_type. Under the polarity inversion these should
             DISAGREE most of the time, and disagree symmetrically.
  ORIENTATION  the independent check, and currently a WEAK one. A pair is a knock followed by its
             finish, so the row the verdict calls Kill should be the LATER of the two. But
             events.timestamp is the track's LAST-SEEN time at flush, not first appearance, and both
             rows of a pair are usually on screen together and flush within the same second -- so
             most comparisons come out as a tie and the test cannot discriminate. The stronger
             signal, not yet used here, is the timestamp embedded in crop_filename
             (YYYYMMDD_HHMMSS_line{N}), which records when that line's crop was first SAVED.

    python tools/golden/pair_audit.py
    python tools/golden/pair_audit.py --since 2026-08-26
"""
import argparse
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)
os.chdir(_REPO)

DB = os.path.join(_REPO, "killfeed.db")
POLARITY_FLIP = "2026-08-27 00:17:47"   # commit e5298f5; before this the labels were inverted
PAIR_WINDOW_SECONDS = 30.0     # a knock and its finish are seconds apart, never minutes


def _ts(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--since", default="", help="only rows at or after this timestamp")
    ap.add_argument("--db", default=DB)
    args = ap.parse_args()

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    where = "WHERE event_type IN ('Kill','Knock')"
    params = []
    if args.since:
        where += " AND timestamp >= ?"
        params.append(args.since)
    rows = conn.execute(
        f"SELECT id, streamer, timestamp, event_type, pair_verdict, icon_vote, raw_text, "
        f"attacker, victim, read_count FROM events {where} ORDER BY timestamp", params).fetchall()
    conn.close()

    verdicted = [r for r in rows if r["pair_verdict"]]
    print(f"combat rows examined : {len(rows)}")
    if not rows:
        return 0
    print(f"rows with a verdict  : {len(verdicted)} "
          f"({100*len(verdicted)/len(rows):.2f}%)   <- partial by design")
    if not verdicted:
        print("\nno verdicts yet -- pairs need both rows visible and read in one frame.")
        return 0

    print("")
    print("=== AGREEMENT with the ICON-derived label (rebuilt from raw_text, NOT event_type) ===")
    # Rebuilt from raw_text, NEVER read from event_type. Once PAIR_VERDICT_ENABLED is True,
    # _write_events SETS event_type FROM pair_verdict, so comparing those two compares a value with
    # itself and trends to 100% for a trivial reason. raw_text stores the OCR line verbatim,
    # markers included, and no override rewrites it -- so the icon channel is recoverable from it.
    #
    # NOT icon_vote, which looks like the obvious column and is wrong: it holds the persistence
    # VOTE (ocr._icon_vote), which needs ICON_KILL_MIN_RUN=3 sustained glyph reads before it will
    # say 'kill'. About 70% of events are read exactly once, so it defaults to 'gun' on most rows
    # and understates the glyph badly -- scoring against it reported 59% where the true icon
    # channel reports 91%.
    #
    # Same LAST-icon rule parsers.py types from, and the CURRENT polarity (corrected 2026-08-27):
    # glyph => Knock. Rows before that boundary carry the opposite event_type for the same marker,
    # which is why --since matters; see the warning below.
    _ICONS_RE = re.compile(r"<\s*(kill|gun)[_\s]*icon\s*>|\b(kill|gun)icon\b")

    def _icon_label(r):
        icons = _ICONS_RE.findall((r["raw_text"] or "").lower())
        last = next((a or b for a, b in reversed(icons)), None)
        return "Knock" if last == "kill" else ("Kill" if last == "gun" else None)

    scored = [r for r in verdicted if _icon_label(r) is not None]
    unscored = len(verdicted) - len(scored)
    if args.since and args.since < POLARITY_FLIP:
        print(f"  !! --since ({args.since}) predates the polarity flip ({POLARITY_FLIP}).")
        print("     Rows before it were labelled under the inverted mapping, so this comparison")
        print("     mixes two eras and is NOT meaningful. Re-run with a later --since.")
    if not scored:
        print("  no rows carry an icon_vote marker class -- nothing to score.")
        return 0
    agree = Counter((_icon_label(r), r["pair_verdict"]) for r in scored)
    print(f"  {'icon':>6} {'pair':>6}   n")
    for (e, p), n in agree.most_common():
        print(f"  {e:>6} {p:>6} {n:4d}{'' if e == p else '   <- disagree'}")
    same = sum(n for (e, p), n in agree.items() if e == p)
    print("")
    print(f"  agree {same}/{len(scored)} ({100*same/len(scored):.0f}%)"
          + (f"   ({unscored} rows had no marker class, skipped)" if unscored else ""))
    print("""
  HOW TO READ THIS. The two channels are independent: the pair verdict comes from ROW ORDER (the
  killfeed lists newest first, so the upper row is the finish), icon_vote from COLOUR (was the red
  glyph detected). High agreement means the glyph rides the LOWER row of a pair.

  That alone is SYMMETRIC -- it would look identical if BOTH the order rule and the polarity were
  inverted -- so it cannot anchor either on its own. What anchors polarity is the bleed-out
  mechanic (tools/golden/bleedout_polarity.py), which needs no ordering assumption at all. GIVEN
  that anchor, high agreement here DOES support the order rule: glyph => knock, glyph rides the
  lower row, therefore the upper row is the finish.

  STILL BIASED, though not in a way that flips the sign: coverage is only ~4% of combat rows.
  Same-frame rows with the SAME marker have identical text and still collapse into one track --
  SAME_FRAME_MERGE_GUARD's fallback keys the new track by the line's OWN TEXT, so it is a no-op for
  exactly that case -- and resolve() then abstains on the contradiction. The censored pairs are the
  ones where the detector MISSED the glyph, so the verdict is present where the icon already works
  and absent where it fails. Fixing that guard is what widens this to the informative cases.""")
    print("\n=== ORIENTATION: is the Kill row the LATER of its pair? ===")
    print("  (timestamps only -- shares no machinery with the geometry or the colour test)")
    by_pair = defaultdict(list)
    for r in verdicted:
        key = (r["streamer"], (r["attacker"] or "").lower(), (r["victim"] or "").lower())
        by_pair[key].append(r)
    later = earlier = tie = unmatched = 0
    examples = []
    for key, group in by_pair.items():
        kills = [r for r in group if r["pair_verdict"] == "Kill"]
        knocks = [r for r in group if r["pair_verdict"] == "Knock"]
        for kr in kills:
            kt = _ts(kr["timestamp"])
            best = None
            for nr in knocks:
                nt = _ts(nr["timestamp"])
                if kt is None or nt is None:
                    continue
                if abs((kt - nt).total_seconds()) <= PAIR_WINDOW_SECONDS:
                    if best is None or abs((kt - _ts(best["timestamp"])).total_seconds()) > \
                            abs((kt - nt).total_seconds()):
                        best = nr
            if best is None:
                unmatched += 1
                continue
            d = (kt - _ts(best["timestamp"])).total_seconds()
            if d > 0:
                later += 1
            elif d < 0:
                earlier += 1
            else:
                tie += 1
            if len(examples) < 6:
                examples.append((kr["streamer"], kr["timestamp"], best["timestamp"], d,
                                 kr["attacker"], kr["victim"]))
    total = later + earlier + tie
    if total:
        print(f"  Kill row LATER than its Knock  : {later:4d} ({100*later/total:.0f}%)  <- expected")
        print(f"  Kill row EARLIER               : {earlier:4d} ({100*earlier/total:.0f}%)")
        print(f"  same second                    : {tie:4d}")
        print(f"  Kill verdicts with no matched Knock within {PAIR_WINDOW_SECONDS:.0f}s: {unmatched}")
        print("\n  examples (kill_ts, knock_ts, delta seconds):")
        for st, kt, nt, d, a, v in examples:
            print(f"    {st[:14]:14s} {kt[11:]} vs {nt[11:]}  {d:+.0f}s   {a} -> {v}")
    else:
        print(f"  no Kill/Knock verdict pairs matched within {PAIR_WINDOW_SECONDS:.0f}s "
              f"({unmatched} unmatched Kill verdicts)")

    print("\n=== per-streamer coverage ===")
    per = Counter(r["streamer"] for r in verdicted)
    for st, n in per.most_common(8):
        tot = sum(1 for r in rows if r["streamer"] == st)
        print(f"  {st[:20]:20s} {n:4d} verdicts of {tot:5d} rows ({100*n/max(tot,1):.1f}%)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
