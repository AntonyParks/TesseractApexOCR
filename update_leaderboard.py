"""Refresh apex_ranked_leaderboard.csv from apexlegendsstatus.com's live ranked leaderboard.

The site sits behind Cloudflare's JS challenge, so plain HTTP clients get 403 -- a real
browser engine is required. This drives a HEADED Edge (preinstalled on Windows) via
Selenium against a PERSISTENT profile (edge_profile/), waits for the table to render, and
extracts (rank, player, RP) rows.

    ==> Cloudflare cannot be defeated by a bot; it is PASSED by a human ONCE. <==
The persistent profile stores the cf_clearance cookie earned by a manual Turnstile solve,
so later runs sail through automatically until that cookie expires. When it expires the
automated run can no longer clear the challenge -- that is not a bug to code around, it is
the design. Re-seed the cookie with a human in the loop via --seed.

OFFICIAL API (investigated 2026-08-30): api.mozambiquehe.re/leaderboard with
legend=Global&key=rankScore&platform=PC returns exactly the ladder we need (top 500 by RP)
-- but that endpoint is "currently unavailable to new users" per its own docs, and no key
exists in .env. The live site page itself has NO data XHR (the table is server-rendered
into the Cloudflare-protected HTML; verified by resource-timing enumeration), so there is
no side-door either. The browser path therefore STAYS. If a working key is ever obtained,
put it in .env as ALS_API_KEY=... and the API path below activates automatically (tried
first, browser fallback); validate it once with --api.

Usage:
    python update_leaderboard.py                # refresh if CSV older than MAX_AGE_HOURS
    python update_leaderboard.py --force        # refresh regardless of age
    python update_leaderboard.py --check        # exit 0 if fresh, 1 if stale (no scrape)
    python update_leaderboard.py --seed         # RE-SEED: open the window and wait for a
                                                #   human to solve the Turnstile, then write.
    python update_leaderboard.py --timeout 90   # override the table-wait (seconds)
    python update_leaderboard.py --api          # API only (needs ALS_API_KEY): validate the
                                                #   key + response shape, no browser fallback

An automated run that times out on the challenge exits 2 (distinct from a hard failure,
exit 1) and prints the --seed instruction, so a scheduler can detect "cookie expired,
needs a human" specifically.

The CSV feeds database.py::load_top_players, which seeds every listed name as a
protected 'pro' entry so OCR fuzzy-matching never merges garbles INTO a pro name.
Refreshing only ever ADDS names to the player DB -- names that fell off the board stay
protected (historical matches reference them).
"""

import argparse
import csv
import re
import sys
import time
from datetime import datetime
from pathlib import Path

URL = "https://apexlegendsstatus.com/live-ranked-leaderboards/Battle_Royale/PC"
CSV_PATH = Path("apex_ranked_leaderboard.csv")
MIN_ROWS_SANE = 200   # refuse to overwrite the CSV with a suspiciously short scrape

# Table-wait defaults (seconds). AUTO is what an unattended/scheduled run allows the
# already-seeded cookie to clear in; if the challenge comes back it will not clear at all,
# so a longer AUTO wait only delays the inevitable --seed. SEED is the human-in-the-loop
# budget: long enough to walk over and click the checkbox.
WAIT_AUTO = 75
WAIT_SEED = 240

# Persistent Edge profile so a manually-solved Cloudflare Turnstile challenge's
# cf_clearance cookie survives across runs -- without this every run looks like a
# brand-new browser and Cloudflare re-challenges every time (verified 2026-07-10).
EDGE_PROFILE_DIR = Path("edge_profile").resolve()


class ChallengeNotCleared(Exception):
    """The ranked table never rendered within the wait budget -- i.e. the Cloudflare
    challenge was not passed. Distinct from a genuine scrape/driver failure so main() can
    exit 2 ('cookie expired, a human must --seed') rather than 1 ('something broke')."""

try:
    from config import LEADERBOARD_MAX_AGE_HOURS as MAX_AGE_HOURS
except Exception:
    MAX_AGE_HOURS = 24

# Windows console UTF-8 (player names include CJK/Cyrillic)
for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def csv_age_hours() -> float:
    if not CSV_PATH.exists():
        return float("inf")
    return (time.time() - CSV_PATH.stat().st_mtime) / 3600.0


# ---- Official API path (dormant until a key exists) ---------------------------------------------
API_URL = ("https://api.mozambiquehe.re/leaderboard"
           "?legend=Global&key=rankScore&platform=PC")
API_KEY_ENV = "ALS_API_KEY"


def _api_key() -> str:
    """ALS_API_KEY from the environment; importing config loads .env into os.environ."""
    import os
    try:
        import config  # noqa: F401  (side effect: .env -> os.environ)
    except Exception:
        pass
    return (os.environ.get(API_KEY_ENV) or "").strip()


def fetch_api(key: str) -> list[tuple[int, str, int]]:
    """Fetch the ranked ladder from the official API (top 500 by rankScore).

    UNVALIDATED SHAPE: docs promise entries of (UID, name, platform, value) but no working
    key has ever been available to observe a real payload, so this parses defensively --
    entries may arrive as a list or under a wrapper key, ranked either by explicit field or
    by order. Fails loudly with a payload snippet on anything unrecognized so the first
    --api run with a real key is diagnostic rather than silently wrong.
    """
    import json
    import urllib.request

    # Python-urllib's default UA trips Cloudflare's bot filter (error 1010) before the app
    # layer ever sees the key; a plain client UA reaches the API proper (curl does too).
    req = urllib.request.Request(API_URL, headers={"Authorization": key,
                                                   "User-Agent": "curl/8.4.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        # The API puts its diagnosis in the error body ("API key doesn't exist !",
        # "unavailable for your API key", ...) -- surface it, not just the status.
        detail = e.read().decode("utf-8", errors="replace")[:200]
        raise RuntimeError(f"API HTTP {e.code}: {detail!r}") from None
    if body.lstrip()[:1] not in "[{":
        raise RuntimeError(f"API returned non-JSON: {body[:200]!r}")
    data = json.loads(body)
    if isinstance(data, dict):
        if "Error" in data:
            raise RuntimeError(f"API error: {data['Error']!r}")
        # unwrap a single-list wrapper ({"leaderboard": [...]} or similar)
        lists = [v for v in data.values() if isinstance(v, list) and v]
        if len(lists) != 1:
            raise RuntimeError(f"unrecognized API payload shape: {body[:300]!r}")
        data = lists[0]
    if not isinstance(data, list):
        raise RuntimeError(f"unrecognized API payload shape: {body[:300]!r}")

    players: list[tuple[int, str, int]] = []
    for i, e in enumerate(data):
        if not isinstance(e, dict):
            raise RuntimeError(f"unrecognized API entry: {e!r}")
        name = next((str(e[k]).strip() for k in ("name", "playerName", "player") if e.get(k)), "")
        val = next((e[k] for k in ("value", "rankScore", "rp", "score") if k in e), None)
        rank = next((e[k] for k in ("rank", "position", "pos") if k in e), i + 1)
        try:
            rp = int(str(val).replace(",", ""))
            rank = int(rank)
        except (TypeError, ValueError):
            raise RuntimeError(f"unparseable API entry: {e!r}")
        if name:
            players.append((rank, name, rp))
    players.sort(key=lambda p: p[0])
    return players


def _row_count(driver) -> int:
    from selenium.webdriver.common.by import By
    try:
        return len(driver.find_elements(By.CSS_SELECTOR, "#liveTable tbody tr"))
    except Exception:
        return 0


def _extract_rows(driver) -> list[tuple[int, str, int]]:
    """Read (rank, player, RP) from the rendered #liveTable. Assumes the table is present.

    Page structure (verified): #liveTable rows with cells
      [avatar] [#rank (+rank-change)] [name \n status lines...] [RP \n RP-change]
    """
    from selenium.webdriver.common.by import By

    # The table is a client-side DataTable paginated at 50/page with ALL rows in its data
    # model -- switch it to show everything. Guarded: if the DataTable JS API isn't present
    # (site rewrite, partial load) we still read whichever rows ARE in the DOM rather than
    # crashing, and MIN_ROWS_SANE downstream rejects a too-short read.
    try:
        driver.execute_script("$('#liveTable').DataTable().page.len(-1).draw(false);")
        _deadline = time.time() + 20
        while time.time() < _deadline and _row_count(driver) <= 100:
            time.sleep(1)
    except Exception as e:
        print(f"  (DataTable expand skipped: {type(e).__name__}; reading rows present)", flush=True)

    # Read via DOM textContent, NOT Selenium's .text: .text returns only RENDERED-visible text, and
    # the 2026-10 site redesign (v2-lb-* markup) plus a cookie-consent overlay left every row past
    # the first screen reading as "" (6 of 800 parsed). textContent is independent of visibility.
    raw = driver.execute_script("""
        return Array.from(document.querySelectorAll('#liveTable tbody tr')).map(tr => {
            const c = tr.cells;
            if (!c || c.length < 4) return null;
            const nameEl = c[2].querySelector('.v2-lb-player__name');
            const rpEl = c[3].querySelector('.v2-lb-score__value');
            // .v2-lb-rank only: the cell's whole textContent glues the rank-change digits on
            // ("#201" + down 9 -> "#2019"), corrupting rank order and the dedup key.
            const rankEl = c[1].querySelector('.v2-lb-rank');
            return [rankEl ? rankEl.textContent : (c[1].innerText || '').split('\\n')[0],
                    nameEl ? nameEl.textContent : (c[2].innerText || '').split('\\n')[0],
                    rpEl ? rpEl.textContent : (c[3].innerText || '').split('\\n')[0]];
        });""")
    players: list[tuple[int, str, int]] = []
    seen_ranks: set[int] = set()
    for item in raw:
        if not item:
            continue
        rank_txt, name, rp_txt = item
        m_rank = re.search(r"#\s*(\d+)", rank_txt or "")
        if not m_rank:
            continue
        rank = int(m_rank.group(1))
        if rank in seen_ranks:
            continue
        name = (name or "").strip()
        rp_digits = re.sub(r"[^\d]", "", rp_txt or "")
        if not name or not rp_digits:
            continue
        # The redesigned site truncates some names to a bare stream prefix ("twitch.tv/"). Seeded
        # as a protected pro name, that would attract every stream-tagged OCR read -- skip it.
        if re.fullmatch(r"(?i)(twitch(\.tv)?|ttv|yt|youtube|kick)\s*/?", name):
            continue
        seen_ranks.add(rank)
        players.append((rank, name, int(rp_digits)))

    players.sort(key=lambda p: p[0])
    return players


def scrape(wait_secs: int = WAIT_AUTO, interactive: bool = False) -> list[tuple[int, str, int]]:
    """Drive a HEADED Edge window (Cloudflare's challenge never clears in headless mode,
    verified 2026-07-05) against the persistent profile, wait up to wait_secs for the ranked
    table, then extract rows.

    interactive=True prints "click the checkbox" guidance and is used by --seed to let a
    human pass the Turnstile; the extraction is identical either way. Raises
    ChallengeNotCleared if the table never appears within wait_secs (challenge not passed).
    """
    from selenium import webdriver
    from selenium.webdriver.edge.options import Options

    EDGE_PROFILE_DIR.mkdir(parents=True, exist_ok=True)

    opts = Options()
    opts.add_argument("--window-size=1400,900")
    opts.add_argument(f"--user-data-dir={EDGE_PROFILE_DIR}")
    # Cloudflare fingerprints obvious automation markers; these keep Edge looking normal.
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])

    driver = webdriver.Edge(options=opts)
    try:
        driver.set_page_load_timeout(90)
        # A challenge/slow page can make .get() itself time out; that's fine -- the page is
        # still loading in the window, so swallow it and poll the DOM for the table instead.
        try:
            driver.get(URL)
        except Exception as e:
            print(f"  (initial page load slow: {type(e).__name__}; polling for table)", flush=True)

        if interactive:
            print(">>> If a Cloudflare 'Verify you are human' checkbox appears, CLICK IT. <<<", flush=True)
        print(f"  waiting up to {wait_secs}s for the ranked table...", flush=True)

        deadline = time.time() + wait_secs
        n = 0
        while time.time() < deadline:
            n = _row_count(driver)
            if n > 10:
                break
            time.sleep(3)
        if n <= 10:
            raise ChallengeNotCleared(
                f"table not present after {wait_secs}s (Cloudflare challenge not cleared)")

        print(f"  table detected ({n} rows); expanding + reading...", flush=True)
        return _extract_rows(driver)
    finally:
        driver.quit()


def write_csv(players: list[tuple[int, str, int]]) -> None:
    if CSV_PATH.exists():
        backup = CSV_PATH.with_suffix(f".csv.bak_{datetime.now():%Y%m%d}")
        backup.write_bytes(CSV_PATH.read_bytes())
    with CSV_PATH.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Rank", "Player", "RP"])
        for rank, name, rp in players:
            # commas inside names are csv-quoted automatically; database.py handles both
            w.writerow([rank, name, rp])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--force", action="store_true", help="refresh regardless of CSV age")
    ap.add_argument("--check", action="store_true", help="only report freshness, no scrape")
    ap.add_argument("--seed", "--interactive", dest="seed", action="store_true",
                    help="RE-SEED the cf_clearance cookie: open the window and wait "
                         f"{WAIT_SEED}s for a human to solve the Turnstile, then write. "
                         "Implies --force.")
    ap.add_argument("--timeout", type=int, default=None,
                    help="override the table-wait in seconds "
                         f"(default {WAIT_AUTO} auto / {WAIT_SEED} with --seed)")
    ap.add_argument("--api", action="store_true",
                    help=f"official-API only (needs {API_KEY_ENV} in .env): validate the key "
                         "and response shape, no browser fallback. Implies --force.")
    args = ap.parse_args()

    age = csv_age_hours()
    if args.check:
        fresh = age <= MAX_AGE_HOURS
        print(f"CSV age: {age:.1f}h ({'fresh' if fresh else 'stale'}, max {MAX_AGE_HOURS}h)")
        return 0 if fresh else 1

    if not (args.force or args.seed or args.api) and age <= MAX_AGE_HOURS:
        print(f"CSV is {age:.1f}h old (max {MAX_AGE_HOURS}h) -- nothing to do. Use --force to refresh anyway.")
        return 0

    # Official API first whenever a key exists (or --api demands it); browser otherwise.
    # --seed skips the API try: its whole purpose is refreshing the browser cookie.
    key = _api_key()
    players = None
    if args.api or (key and not args.seed):
        if not key:
            print(f"--api requires {API_KEY_ENV} in .env -- none found. "
                  "Register at apexlegendsapi.com (note: the leaderboard endpoint is "
                  "closed to new users as of 2026-08-30).")
            return 1
        print(f"Fetching official API ({API_URL.split('?')[0]}) ...", flush=True)
        try:
            players = fetch_api(key)
            print(f"  API returned {len(players)} rows.", flush=True)
        except Exception as e:
            print(f"  API path failed: {e}")
            if args.api:
                return 1
            print("  Falling back to the browser scrape.", flush=True)
            players = None

    if players is None:
        wait = args.timeout if args.timeout is not None else (WAIT_SEED if args.seed else WAIT_AUTO)
        print(f"{'Re-seeding via' if args.seed else 'Scraping'} {URL}", flush=True)
        try:
            players = scrape(wait_secs=wait, interactive=args.seed)
        except ChallengeNotCleared as e:
            # Cookie expired / challenge returned -- a human must pass it. Distinct exit code so a
            # scheduler can alert "needs a --seed" rather than treating it as a generic crash.
            print(f"Cloudflare challenge NOT cleared ({e}). The saved cookie has likely expired.")
            if not args.seed:
                print("  Re-seed it with a human in the loop:  python update_leaderboard.py --seed")
            print("  Keeping the existing CSV.")
            return 2
        except Exception as e:
            print(f"Scrape FAILED ({type(e).__name__}: {e}) -- keeping the existing CSV.")
            return 1

    if len(players) < MIN_ROWS_SANE:
        print(f"Returned only {len(players)} rows (< {MIN_ROWS_SANE}) -- keeping the existing CSV.")
        return 1

    # A ladder is sorted by RP: if RP ever RISES in rank order, ranks were mis-parsed (the
    # 2026-10 "#201"+"9" -> 2019 bug passed the row-count floor). Small inversions happen live
    # (RP moves between page render and rank assignment), so tolerate a handful.
    inversions = sum(1 for a, b in zip(players, players[1:]) if b[2] > a[2])
    if inversions > max(5, len(players) // 100):
        print(f"RP rises in rank order {inversions} times -- ranks mis-parsed; keeping the existing CSV.")
        return 1

    old_names: set[str] = set()
    if CSV_PATH.exists():
        with CSV_PATH.open(encoding="utf-8") as f:
            next(f, None)
            for line in f:
                parts = line.rstrip("\n").split(",")
                if len(parts) >= 2:
                    old_names.add(",".join(parts[1:-1]) if len(parts) > 3 else parts[1])

    write_csv(players)
    new_names = {name for _, name, _ in players} - old_names
    print(f"Wrote {len(players)} players to {CSV_PATH} ({len(new_names)} names not in previous list).")
    if new_names:
        sample = sorted(new_names)[:10]
        print("  new e.g.:", ", ".join(sample))
    if args.seed:
        print("cf_clearance re-seeded in edge_profile/ -- automated runs should clear again.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
