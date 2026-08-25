"""validate_ground_truth.py - score the leaderboard against the real Apex predator ladder.

WHY THIS EXISTS. Every quality signal this project had was INTERNAL: kill counts, confidence
scores, placement coverage. None of them can distinguish a board that measures skill from one that
measures how often we happened to be watching someone. An external ladder can, because it was
produced without reference to anything we do.

WHAT IT MEASURES. Spearman rho between our Glicko rating and the player's real RP, over the players
who appear in both. The load-bearing number is not rho on its own -- it is rho against the EXPOSURE
CONTROL, rho(matches_played, RP). If our rating tracks RP better than raw watch-time does, the board
is measuring something real. First run, 2026-08-25: rho(elo, RP) = +0.291 against
rho(matches_played, RP) = -0.092 on 48 players with 5+ matches. (bead aby)

NO SCRAPING. apexlegendsstatus.com serves this ladder behind bot protection, and working around
that is not something this tool does. It consumes the site's own CSV/XLSX export, dropped in by
hand. That is not a downgrade: snapshots are DATED and ARCHIVED, so repeated exports build a
longitudinal series and you can see whether a pipeline change moved agreement with ground truth.
A live feed would have to archive anyway to answer that question.

CAVEAT ON THE YARDSTICK. RP is itself partly a grind metric -- time played inflates it independently
of skill -- so it is a noisy proxy and any rho here is a FLOOR on true agreement, not a ceiling.
The list is also PC-only.

Usage:
    python tools/validate_ground_truth.py --import ~/Downloads/apex_predator_leaderboard_PC.csv
    python tools/validate_ground_truth.py                 # score the newest snapshot
    python tools/validate_ground_truth.py --series        # rho over every snapshot, oldest first
    python tools/validate_ground_truth.py --misses 20     # widen the disagreement list
"""
import argparse
import csv
import json
import random
import shutil
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SNAP_DIR = Path(__file__).resolve().parent / "ground_truth"
HISTORY = SNAP_DIR / "history.jsonl"
ELO_DB = REPO / "elo.db"

# Match thresholds to report. Low-match players are mostly noise; the 5+ row is the headline.
COHORTS = (1, 3, 5, 10, 15)
PERM_TRIALS = 20000
PERM_SEED = 20260825


def norm(s: str) -> str:
    """Fold a gamertag for comparison. Deliberately NOT tag-stripping: a leading 'Twitch.tv/' is
    part of the real gamertag (rank 1 on the ladder is literally 'twitch.tv/tkaimz'), and our
    killfeed reads it that way too, so the full normalised form is what matches."""
    return "".join(ch for ch in (s or "").lower() if ch.isalnum())


# --------------------------------------------------------------------------- stats (no deps)

def _ranks(v: list) -> list:
    """Average ranks, ties shared -- required for Spearman on RP values that can repeat."""
    order = sorted(range(len(v)), key=lambda i: v[i])
    out = [0.0] * len(v)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and v[order[j + 1]] == v[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for t in range(i, j + 1):
            out[order[t]] = avg
        i = j + 1
    return out


def _pearson(xs: list, ys: list) -> float:
    n = len(xs)
    if n < 3:
        return 0.0
    mx, my = sum(xs) / n, sum(ys) / n
    num = sum((a - mx) * (b - my) for a, b in zip(xs, ys))
    den = (sum((a - mx) ** 2 for a in xs) * sum((b - my) ** 2 for b in ys)) ** 0.5
    return num / den if den else 0.0


def spearman(xs: list, ys: list) -> float:
    return _pearson(_ranks(xs), _ranks(ys))


def perm_p(xs: list, ys: list, observed: float) -> float:
    """Two-sided permutation p-value. Beats a t-approximation at these sample sizes (n often < 50)
    and needs no scipy. Seeded, so a rerun on the same snapshot reproduces exactly."""
    if len(xs) < 5:
        return 1.0
    rng = random.Random(PERM_SEED)
    ry = _ranks(ys)
    rx = _ranks(xs)
    hits = 0
    for _ in range(PERM_TRIALS):
        rng.shuffle(ry)
        if abs(_pearson(rx, ry)) >= abs(observed):
            hits += 1
    return (hits + 1) / (PERM_TRIALS + 1)


# --------------------------------------------------------------------------- data

def load_snapshot(path: Path) -> dict:
    """normalised IGN -> (display name, ladder rank, RP, uid). Later rows lose to earlier ones so a
    duplicated gamertag keeps its best-ranked holder."""
    out = {}
    with open(path, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            nm = (row.get("player_name") or "").strip()
            if not nm:
                continue
            try:
                rank, rp = int(row["rank"]), int(row["rp"])
            except (KeyError, TypeError, ValueError):
                continue
            out.setdefault(norm(nm), (nm, rank, rp, (row.get("uid") or "").strip()))
    return out


def load_ratings() -> list:
    if not ELO_DB.exists():
        sys.exit(f"elo.db not found at {ELO_DB}")
    # read-only: the rebuilder writes this database every 600s and must not be blocked
    conn = sqlite3.connect(f"file:{ELO_DB.as_posix()}?mode=ro", uri=True)
    try:
        return conn.execute("SELECT player, elo, rd, matches_played FROM player_ratings").fetchall()
    finally:
        conn.close()


def snapshots() -> list:
    return sorted(SNAP_DIR.glob("apex_predator_*.csv"))


def snapshot_date(path: Path) -> str:
    stem = path.stem.rsplit("_", 1)[-1]
    try:
        datetime.strptime(stem, "%Y-%m-%d")
        return stem
    except ValueError:
        return date.fromtimestamp(path.stat().st_mtime).isoformat()


# --------------------------------------------------------------------------- report

def score(preds: dict, ratings: list, min_matches: int) -> dict:
    pairs = [(el, el - 2 * rd, mt, preds[norm(p)][2], p, preds[norm(p)])
             for p, el, rd, mt in ratings
             if mt >= min_matches and norm(p) in preds]
    if len(pairs) < 5:
        return {"n": len(pairs)}
    rp = [x[3] for x in pairs]
    rho = spearman([x[0] for x in pairs], rp)
    return {
        "n": len(pairs),
        "rho_elo": rho,
        "rho_conservative": spearman([x[1] for x in pairs], rp),
        "rho_exposure": spearman([float(x[2]) for x in pairs], rp),
        "p": perm_p([x[0] for x in pairs], rp, rho),
        "pairs": pairs,
    }


def report(path: Path, ratings: list, n_misses: int) -> dict:
    preds = load_snapshot(path)
    day = snapshot_date(path)
    print(f"\nsnapshot {path.name}  ({len(preds)} distinct ladder IGNs, dated {day})")
    print(f"  elo.db: {len(ratings)} rated players\n")
    print(f"  {'cohort':>12} {'n':>4} {'rho(elo,RP)':>12} {'p':>7} "
          f"{'EXPOSURE ctl':>13} {'rho(elo-2rd)':>13}")
    rows = {}
    for m in COHORTS:
        s = score(preds, ratings, m)
        rows[m] = s
        if s["n"] < 5:
            print(f"  {f'{m}+ matches':>12} {s['n']:>4}   (too few to score)")
            continue
        print(f"  {f'{m}+ matches':>12} {s['n']:>4} {s['rho_elo']:>12.3f} {s['p']:>7.3f} "
              f"{s['rho_exposure']:>13.3f} {s['rho_conservative']:>13.3f}")

    head = rows.get(5) or rows.get(3) or rows.get(1)
    if head and head["n"] >= 5:
        verdict = ("rating beats raw exposure -- the board tracks something real"
                   if head["rho_elo"] > head["rho_exposure"] else
                   "WARNING: exposure explains RP as well as our rating does")
        print(f"\n  {verdict}")
        print("  (rho(elo-2rd) is NOT evidence about the leaderboard sort: this cohort is "
              "predators only,\n   so rd carries no skill signal inside it and subtracting it "
              "can only add noise -- see bead aby)")

        if n_misses > 0:
            pairs = sorted(head["pairs"], key=lambda x: x[5][1])  # by real ladder rank, best first
            print(f"\n  biggest disagreements (real elite we rate low), {n_misses} shown:")
            print(f"    {'player':26s} {'our elo':>8} {'games':>6} {'real rank':>10} {'RP':>8}")
            for el, _c, mt, _rp, p, (nm, rank, rpv, _uid) in pairs[:n_misses]:
                print(f"    {p[:26]:26s} {el:>8.0f} {mt:>6} {rank:>10} {rpv:>8}")

    return {"snapshot": path.name, "date": day, "ladder_size": len(preds),
            "rated_players": len(ratings),
            "cohorts": {str(m): {k: v for k, v in rows[m].items() if k != "pairs"}
                        for m in COHORTS}}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--import", dest="imp", metavar="CSV",
                    help="archive a fresh ladder export into tools/ground_truth/ and score it")
    ap.add_argument("--date", help="date for --import (default: the file's mtime)")
    ap.add_argument("--series", action="store_true", help="score every archived snapshot")
    ap.add_argument("--misses", type=int, default=10, help="how many disagreements to list")
    ap.add_argument("--no-history", action="store_true", help="do not append to history.jsonl")
    args = ap.parse_args()

    SNAP_DIR.mkdir(parents=True, exist_ok=True)

    if args.imp:
        src = Path(args.imp).expanduser()
        if not src.exists():
            sys.exit(f"no such file: {src}")
        day = args.date or date.fromtimestamp(src.stat().st_mtime).isoformat()
        dst = SNAP_DIR / f"apex_predator_PC_{day}.csv"
        if dst.exists():
            print(f"note: {dst.name} already archived; overwriting with the newer export")
        shutil.copy2(src, dst)
        print(f"archived -> {dst.relative_to(REPO)}")

    snaps = snapshots()
    if not snaps:
        sys.exit(f"no snapshots in {SNAP_DIR}. Export the ladder from apexlegendsstatus.com "
                 f"and run with --import <file.csv>.")

    ratings = load_ratings()
    targets = snaps if args.series else [snaps[-1]]
    results = [report(p, ratings, args.misses) for p in targets]

    if args.series and len(results) > 1:
        print("\n  series (5+ matches cohort):")
        print(f"    {'date':12s} {'n':>4} {'rho(elo,RP)':>12} {'exposure ctl':>13}")
        for r in results:
            c = r["cohorts"].get("5", {})
            if c.get("n", 0) >= 5:
                print(f"    {r['date']:12s} {c['n']:>4} {c['rho_elo']:>12.3f} "
                      f"{c['rho_exposure']:>13.3f}")

    if not args.no_history:
        with open(HISTORY, "a", encoding="utf-8") as f:
            for r in results:
                f.write(json.dumps({"run": datetime.now().isoformat(timespec="seconds"), **r}) + "\n")
        print(f"\nappended {len(results)} run(s) to {HISTORY.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
