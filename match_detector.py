"""Group killfeed Kill events into match sessions.

Supports both CSV (legacy) and SQLite (primary) sources.
A gap of >GAP_SECONDS between consecutive Kill events from the same streamer
signals a new match. Within a match, kill_order is assigned chronologically.
"""

import bisect
import csv
import os
import sqlite3
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from statistics import median
from typing import Optional

GAP_SECONDS = 180       # 3 minutes between matches (FALLBACK only: used where no observed game-state
                        # boundary exists -- sub-900p streams, unread windows. See _build_matches / bead
                        # 0ef. It over-splits but never wrongly MERGES two games, the safe failure.)
                        # Raised 90->180 on 2026-08-08: measured on the clean 2fps window it restitched
                        # ~21 same-streamer fragments (158->137 matches, solo median players 7->9) with
                        # ZERO >62 over-merge. Observed game-state boundaries still cut inside the gap,
                        # so the larger fallback only stitches signal-less lulls.
MIN_KILLS = 3           # discard matches shorter than this
CONF_FLOOR = 0.5        # minimum victim_conf to participate in ELO
LEGACY_CONF = 0.5       # assigned to rows without a confidence column

# Kill-rate WATCH thresholds -- observability ONLY, nothing is dropped on rate. History: born
# 2026-08-21 as a drop cap ("one viewpoint cannot sustain >=4.5 kills/min"), demoted the SAME
# day on user correction: Apex fights resolve in PARALLEL across POIs, so the killfeed can
# legitimately show five squads dying inside a minute at a contested drop -- no short-window
# kills/min bound is defensible. These thresholds only choose which matches get a [rate-watch]
# log line in _build_matches, keeping odd footage (sped-up VODs, observer co-streams, Mixtape
# leaking past the badge gate) visible for manual review. See the log site for the coverage
# gap this deliberately leaves open.
MATCH_RATE_WATCH_KILLS_PER_MIN = 5.5
MATCH_RATE_WATCH_MIN_KILLS     = 15  # rate is only meaningful over enough kills; short endgame
                                     # collapse fragments (10 kills in 2min) stay exempt

# Observed match-boundary segmentation (bead 0ef, C5). ocr.py persists OCR'd game-state signals to
# killfeed.db match_boundaries; here they OVERRIDE the blunt time-gap: cut at a game_begin (the
# pre-drop screen, validated to precede the new match's first kill), and SUPPRESS a gap cut when the
# squads-left HUD ran continuously across a lull (one game with a kill-lull). Only game_begin is used
# as a cut -- squads_reset fires ~86s into the new match (would mis-place first kills) so it is NOT a
# cut signal. All additive: no boundaries for a streamer/window -> pure GAP_SECONDS, unchanged.
BOUNDARY_CONT_EDGE_SECONDS  = 90    # a squads_read must sit within this of BOTH lull edges to bridge it
BOUNDARY_CONT_MAX_INTERREAD = 120   # and consecutive in-lull reads must be no further apart than this

# Same-streamer squads-corridor stitch (death->spectate->respawn / kill-lull fragmentation fix,
# 2026-08-09). A dead-then-resurrected streamer (or a long quiet phase with the HUD hidden behind
# map/inventory/recap overlays) leaves a 400s+ hole in the continuity trail, so the gap cut fires
# mid-game: 22 of 52 same-streamer 180-600s-gap pairs in the clean window were ONE game split in
# two (squads resumed 18->13, 17->17, 19->19...). Stitch fragments back when the squads counter
# resumes CONSISTENTLY across the cut and nothing proves a new game started in between.
STITCH_MAX_GAP_SECONDS    = 600  # beyond this, a requeue fits in the hole -> don't stitch
STITCH_MAX_RESUME_SQUADS  = 15   # B's first read must be <= this: a NEW game's first persisted
                                 # read is ~never <=15 (that needs 5+ min of failed reads from 20),
                                 # while a mid-game continuation usually is. Kills the false-stitch
                                 # corridor where a 17->20 requeue is invisible to the reset
                                 # detector (jumps <5 are ignored) and B's early reads are missed.
STITCH_EDGE_SECONDS       = 45   # how far past a fragment edge the corridor values may sit
STITCH_MAX_MATCH_SECONDS  = 1500 # stitched span may not exceed a real game (~25min; same bound as
                                 # _split_chunk_recursive max_duration). Without this, chains of
                                 # individually-plausible links compounded into 27-45min "matches"
                                 # spanning two games whose begin/reset rows were missed.

# Cross-streamer merge: two streamers in the same lobby each produce a match record of the
# same real game (their feeds overlap wherever the same kills were visible to both). Merge
# criteria below; confirmed real example: Zuni & Matafe_ 2026-07-02 09:38-09:44, same kills
# in both feeds with 0-30s skew from differing Twitch delays.
MERGE_MAX_SKEW_SECONDS = 300   # max CONSISTENT clock offset between two streams of one lobby.
                               # Twitch delay differs per stream: the two real co-lobby pairs the
                               # old +/-60s window missed aligned at 200s and 260s (2026-08-08 scan
                               # of 262 overlapping pairs). Offset consistency is enforced via
                               # MERGE_SKEW_BIN_SECONDS voting, so widening this does NOT loosen
                               # matching -- see _shared_event_pairs.
MERGE_SKEW_BIN_SECONDS = 20    # shared events must agree on the clock offset within this bin
MERGE_MIN_SHARED = 3           # shared kills required before two matches merge
MERGE_NAME_SIM = 0.75          # SequenceMatcher threshold on "attacker|victim" (OCR garbles)
MERGE_DUP_RESIDUAL_TOL = 10    # post-merge duplicate sweep: aligned-clock window in which a
                               # secondary kill matching a primary kill at the LOOSE sim below is
                               # the same killfeed line seen twice (union double-count guard)
MERGE_DUP_NAME_SIM = 0.60      # loose duplicate-sweep threshold: same kill garbled differently on
                               # two streams usually stays above this; two DIFFERENT kills within
                               # 10s virtually never do
MERGE_MAX_UNION_PLAYERS = 62   # reject a pair-merge whose union exceeds a physical lobby (60 + a
                               # little garble headroom): an impossible union means name-garble
                               # inflation or a glued fragment chain compounding (the observed
                               # failure: 3 fragments chaining into one 86-"player" record).
                               # Keeping the two separate views is the safe failure.
                               # OVERRIDDEN by MERGE_STRONG_EVIDENCE below -- measured 2026-08-24,
                               # this ceiling was rejecting genuine co-lobby merges: two views of
                               # ONE lobby produce ~76-86 distinct name STRINGS because OCR garbles
                               # the same player differently in each feed (axle5950 / axle98b8,
                               # pathfinder3819 / pathfinder7059), and clustering near-duplicates
                               # only recovers ~7 of them. 18 same-lobby pairs were being refused.
MERGE_STRONG_EVIDENCE = 8      # shared events (kills + fingerprints, at ONE consistent skew) above
                               # which the players ceiling is ignored. Calibrated against a control
                               # of 393 random unrelated cross-channel match pairs: their shared-
                               # event count maxed out at ZERO -- the fingerprint has no measurable
                               # false-positive rate, so 8 agreeing events is overwhelming proof of
                               # a shared lobby and must outrank a name-count heuristic. The chained-
                               # fragments failure this ceiling was built for CANNOT reach 8 (kills
                               # from different games share nothing), and the SPAN cap remains the
                               # real chaining guard. Kills and span caps still apply unconditionally.
MERGE_MAX_UNION_KILLS = 90     # junk backstop only (70->90 per user: heavy respawn cycling
                               # can push real games past 70 death events; the SPAN cap is
                               # the real chained-games guard -- ring timeline hard-limits
                               # one game, so game+queue+game cannot fit in 25min); and
MERGE_MAX_UNION_SPAN_SECONDS = 1500  # one game runs <= ~25min. Transitive merges could chain a
                               # lobby's CONSECUTIVE games into one record (observed 2026-08-21:
                               # a 93-kill/34-min merged monster) -- the players cap alone missed
                               # it because respawn re-kills and dedup misses inflate kills faster
                               # than distinct names. The per-streamer splitter and stitcher
                               # enforce the same PLAYERS and SPAN bounds (62 / 1500s); the
                               # kills<=90 backstop exists ONLY here on merges.
MERGE_WINDOW_SLOP = 360        # extra seconds of window overlap tolerance (must exceed
                               # MERGE_MAX_SKEW_SECONDS or skewed co-lobby pairs never meet)


@dataclass
class KillEvent:
    timestamp: datetime
    attacker: Optional[str]
    victim: Optional[str]
    attacker_conf: float
    victim_conf: float
    kill_order: int = 0
    # Provenance back-link to the source killfeed.db events row and its crop. Populated only on the
    # DB rebuild path (detect_matches_from_db); the legacy CSV path leaves the defaults.
    source_event_id: Optional[int] = None
    crop_filename: str = ""


@dataclass
class Match:
    match_id: str
    streamer: str
    start_time: datetime
    end_time: datetime
    kills: list[KillEvent] = field(default_factory=list)
    # match_ids of other streamers' match records merged into this one (same real lobby)
    merged_from: list[str] = field(default_factory=list)
    # Corroborating events (Knock, KillUnverified) within this match's time window. Used
    # ONLY as extra evidence when fingerprinting whether two streamers watched the same
    # lobby -- never fed into ELO and never persisted. Knocks are ideal for this: both
    # streams render the same knock lines, and there are far more of them than finishes.
    fingerprints: list[KillEvent] = field(default_factory=list)

    @property
    def kill_count(self) -> int:
        return len(self.kills)

    @property
    def players_observed(self) -> int:
        seen = set()
        for k in self.kills:
            if k.attacker:
                seen.add(k.attacker)
            if k.victim:
                seen.add(k.victim)
        return len(seen)


def _parse_ts(ts_str: str) -> Optional[datetime]:
    try:
        return datetime.strptime(ts_str.strip(), "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None


def _make_match_id(streamer: str, start_time: datetime) -> str:
    return f"{streamer}_{int(start_time.timestamp())}"


def _same_garbled_victim(v1: str, v2: str) -> bool:
    """Are two victim strings plausibly the SAME name garbled by two independent OCR reads?

    Used by the cross-type Kill/BleedOut collapse. The similarity bar reuses
    MERGE_DUP_NAME_SIM -- the established "same killfeed line garbled differently" threshold.
    Digit guard: anonymized names are <legend><4 digits>, and two DIFFERENT anon players of
    one legend (octane1728 vs octane5812) clear the name bar on the shared legend prefix
    alone -- but a garble mangles at most a digit or two, so the digit runs of a true pair
    still broadly agree (measured: 57436/5743 = 0.89, 8289/8189 = 0.75, 1728/5812 = 0.50).
    """
    if v1 == v2:
        return True
    if SequenceMatcher(None, v1, v2).ratio() < MERGE_DUP_NAME_SIM:
        return False
    d1 = "".join(ch for ch in v1 if ch.isdigit())
    d2 = "".join(ch for ch in v2 if ch.isdigit())
    if d1 and d2 and SequenceMatcher(None, d1, d2).ratio() < 0.6:
        return False
    return True


def _resolve_survival_order(kills: list[KillEvent]) -> dict[str, int]:
    """Compute each player's true elimination order within a match.

    Returns: {player_name: kill_order_of_elimination}

    Rules:
    - Only players who appear as victims can have a definitive elimination order.
    - If a player appears as attacker at order K2 AFTER appearing as victim at order K1
      (K2 > K1), they were revived — the K1 victim entry is invalidated.
    - Final elimination = last valid victim appearance.
    """
    # Track the latest attacker order seen per player
    last_attacker_order: dict[str, int] = {}
    for kill in kills:
        if kill.attacker:
            last_attacker_order[kill.attacker] = max(
                last_attacker_order.get(kill.attacker, 0), kill.kill_order
            )

    # For each player who appears as victim, find the true elimination
    # (their last victim appearance where no attacker appearance comes after it)
    victim_appearances: dict[str, list[int]] = {}
    for kill in kills:
        if kill.victim:
            victim_appearances.setdefault(kill.victim, []).append(kill.kill_order)

    elimination_order: dict[str, int] = {}
    for player, orders in victim_appearances.items():
        last_victim_order = max(orders)
        attacker_floor = last_attacker_order.get(player, 0)

        if attacker_floor > last_victim_order:
            # Player appeared as attacker after last victim entry → revived,
            # then survived beyond our data. No definitive elimination this match.
            continue

        elimination_order[player] = last_victim_order

    return elimination_order


def _compute_last_alive_order(kills: list[KillEvent]) -> dict[str, int]:
    """Survival floor for every player who appears in the match (as attacker OR victim).

    Rule (rma decision #5): a player we never observe dying is assumed to have outlasted the WHOLE
    observed field, so their floor is the match's LAST observed kill-order, not their own last
    action. The caller drops anyone with a definitive elimination, leaving true survivors — each
    then credited (positively) against ALL confirmed-dead, and never compared to other survivors,
    so a streamer dying early can only help or leave a survivor flat, never punish them. Extending
    "seen" to victim appearances (not just attacker kills) means revived/knocked players who never
    finally die also get their survivor floor."""
    if not kills:
        return {}
    match_end = max(k.kill_order for k in kills)
    seen: set[str] = set()
    for kill in kills:
        if kill.attacker:
            seen.add(kill.attacker)
        if kill.victim:
            seen.add(kill.victim)
    return {player: match_end for player in seen}
def _split_chunk_recursive(kills_chunk: list[tuple[datetime, dict]], max_players: int = 62, max_duration: float = 1500.0) -> list[list[tuple[datetime, dict]]]:
    """Recursively split a grouped kills chunk if it exceeds unique player or duration bounds."""
    if len(kills_chunk) < 2:
        return [kills_chunk]

    # Count unique players observed
    seen_players = set()
    for _, d in kills_chunk:
        if d.get("attacker"):
            seen_players.add(d["attacker"])
        if d.get("victim"):
            seen_players.add(d["victim"])

    duration_sec = (kills_chunk[-1][0] - kills_chunk[0][0]).total_seconds()

    # If within bounds, no further splitting needed
    if len(seen_players) < max_players and duration_sec < max_duration:
        return [kills_chunk]

    # Find the largest internal time gap
    max_gap = -1.0
    split_idx = -1
    for i in range(len(kills_chunk) - 1):
        gap = (kills_chunk[i + 1][0] - kills_chunk[i][0]).total_seconds()
        if gap > max_gap:
            max_gap = gap
            split_idx = i + 1

    if split_idx == -1:
        return [kills_chunk]

    # Split into left and right sub-chunks and recurse
    left = kills_chunk[:split_idx]
    right = kills_chunk[split_idx:]
    
    return (
        _split_chunk_recursive(left, max_players, max_duration) +
        _split_chunk_recursive(right, max_players, max_duration)
    )


def detect_matches(
    csv_path: Path,
    gap_seconds: int = GAP_SECONDS,
    min_kills: int = MIN_KILLS,
) -> list[Match]:
    """Read killfeed_log.csv and group Kill events into match sessions.

    Returns a list of Match objects, sorted chronologically by start_time.
    """
    if not csv_path.exists():
        return []

    # Read only Kill events, grouped by streamer
    by_streamer: dict[str, list[tuple[datetime, dict]]] = {}

    with csv_path.open(encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or []
        has_conf = "attacker_conf" in fieldnames

        for row in reader:
            etype = (row.get("event_type") or "").strip()
            attacker = row.get("attacker") or None
            victim = row.get("victim") or None
            # A Kill needs a VICTIM (a death drives survival-order placement); the ATTACKER is optional
            # -- a real kill whose attacker OCR dropped/garbled still tells us the victim died at this
            # kill_order, and it credits no one (elo_engine's stat loop guards on k.attacker). But an
            # empty-VICTIM "Kill" means nobody died: a persistent HUD/sticky line OCR'd as a kill
            # (measured: 10.7% of Kill rows, 16% of credited leaderboard kills, whole players fabricated
            # -- bead o1o) -> drop it. BleedOut still needs BOTH: a single-sided bleed-out name is
            # ambiguous which side (the lone name may be the victim sitting in the attacker field).
            if not ((etype == "Kill" and victim) or (etype == "BleedOut" and attacker and victim)):
                continue

            ts = _parse_ts(row.get("timestamp", ""))
            if not ts:
                continue

            if not attacker and not victim:
                continue

            if has_conf:
                try:
                    a_conf = float(row.get("attacker_conf") or LEGACY_CONF)
                except ValueError:
                    a_conf = LEGACY_CONF
                try:
                    v_conf = float(row.get("victim_conf") or LEGACY_CONF)
                except ValueError:
                    v_conf = LEGACY_CONF
            else:
                a_conf = LEGACY_CONF
                v_conf = LEGACY_CONF

            streamer = row.get("streamer", "unknown").strip()
            by_streamer.setdefault(streamer, []).append((ts, {
                "attacker": attacker,
                "victim": victim,
                "attacker_conf": a_conf,
                "victim_conf": v_conf,
            }))

    matches: list[Match] = []

    for streamer, events in by_streamer.items():
        events.sort(key=lambda x: x[0])

        current_kills: list[tuple[datetime, dict]] = []

        def _flush(kills_chunk: list[tuple[datetime, dict]]) -> None:
            if len(kills_chunk) < min_kills:
                return
            
            # Apply recursive stitch splitter
            split_chunks = _split_chunk_recursive(kills_chunk, max_players=62, max_duration=1500.0)
            
            for chunk in split_chunks:
                if len(chunk) < min_kills:
                    continue
                start = chunk[0][0]
                end = chunk[-1][0]
                match_id = _make_match_id(streamer, start)

                kill_events = []
                for order, (ts, data) in enumerate(chunk, start=1):
                    kill_events.append(KillEvent(
                        timestamp=ts,
                        attacker=data["attacker"],
                        victim=data["victim"],
                        attacker_conf=data["attacker_conf"],
                        victim_conf=data["victim_conf"],
                        kill_order=order,
                    ))

                matches.append(Match(
                    match_id=match_id,
                    streamer=streamer,
                    start_time=start,
                    end_time=end,
                    kills=kill_events,
                ))

        for ts, data in events:
            if current_kills:
                gap = (ts - current_kills[-1][0]).total_seconds()
                if gap > gap_seconds:
                    _flush(current_kills)
                    current_kills = []
            current_kills.append((ts, data))

        _flush(current_kills)

    matches.sort(key=lambda m: m.start_time)
    return matches


def get_player_survival(match: Match) -> tuple[dict[str, int], dict[str, int]]:
    """Return (elimination_order, last_alive_order) for a match.

    elimination_order: {player: kill_order} — players with definitive eliminations.
    last_alive_order:  {player: kill_order} — minimum survival floor for all players.
    """
    elimination_order = _resolve_survival_order(match.kills)
    last_alive_order = _compute_last_alive_order(match.kills)
    return elimination_order, last_alive_order


def detect_matches_from_db(
    db_path: Path,
    gap_seconds: int = GAP_SECONDS,
    min_kills: int = MIN_KILLS,
    use_boundaries: bool = True,
    since: str = "",
) -> list[Match]:
    """Read Kill events from killfeed.db and group into match sessions.

    Only reads source='trocr' rows so Gemini corrections aren't double-counted.
    Returns a list of Match objects sorted chronologically by start_time.

    use_boundaries=True (default) segments by observed game-state boundaries from match_boundaries
    (bead 0ef) where they exist, falling back to GAP_SECONDS elsewhere. use_boundaries=False forces
    pure gap segmentation (identical to the pre-0ef behavior) -- used to A/B the boundary mechanism.

    `since` ("%Y-%m-%d %H:%M:%S", empty = no filter) drops every event and boundary older than that
    instant. It exists because killfeed.db spans the 2026-08-27 kill/knock POLARITY FLIP: rows
    written before it used the inverted mapping, so their 'Kill' rows are mostly knocks and their
    real kills are filed as 'Knock' and never rated. Re-labelling history from raw_text is
    deterministic BUT cannot undo suppression that already ran under the old labels -- db_log caps
    sticky chains at 2 rows for Kill/BleedOut and 8 for everything else, so pre-flip kills were
    collected under the lenient cap and re-labelling them inflates the Kill population by ~8.9%
    (measured: 2,159 chains over cap, 3,388 excess rows). Cutting the window instead gives a
    single-polarity, correctly-suppressed corpus at the cost of discarding history. See
    config.ELO_REBUILD_SINCE.
    """
    if not db_path.exists():
        return []

    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    # BleedOut lines are kill-equivalents ("Knocker [Bleed Out] Victim"). A BleedOut with a VICTIM is
    # counted like a Kill (the victim died at this order; the attacker is optional for survival-order
    # ELO). DEFAULT relaxed to victim-only 2026-08-05 to close the capture-vs-count gap: after the ~30x
    # sampling fix, victim-only BleedOuts scored HIGHER quality than the already-counted Kill-victim-
    # only rows (39% vs 26% confirmed-real), and a board A/B recovered +11% kills with no over-merge
    # (max players 57->59, <62) and only +4% players (not a phantom flood). The empty-VICTIM guard
    # (below) still drops the actual fabrication source (bead o1o). Set env BLEEDOUT_REQUIRE_ATTACKER=1
    # to restore the old both-names strictness.
    _bo_require_atk = os.environ.get("BLEEDOUT_REQUIRE_ATTACKER", "0") != "0"
    _bo_clause = (
        "event_type = 'BleedOut' AND attacker IS NOT NULL AND TRIM(attacker) != '' "
        "AND victim IS NOT NULL AND TRIM(victim) != ''"
        if _bo_require_atk else
        "event_type = 'BleedOut' AND victim IS NOT NULL AND TRIM(victim) != ''"
    )
    _since_sql = " AND timestamp >= ?" if since else ""
    _since_arg = (since,) if since else ()
    rows = conn.execute(
        f"""
        SELECT id, streamer, timestamp, attacker, victim, attacker_conf, victim_conf, crop_filename,
               event_type
        FROM events
        WHERE ((event_type = 'Kill' AND victim IS NOT NULL AND TRIM(victim) != '')
               OR ({_bo_clause}))
          AND source IN ('trocr', 'easyocr'){_since_sql}
        ORDER BY timestamp ASC
        """, _since_arg
    ).fetchall()

    # Cross-TYPE duplicate collapse (2026-08-21): a 'Kill' line (NO red glyph -- the glyph marks a
    # KNOCK, polarity corrected 2026-08-27) and a 'BleedOut'
    # line (literal [Bleed Out] text) for the SAME victim within seconds are one death -- a
    # bleed-out and a finish are mutually exclusive ends of one knock. Text-canonical dedup in
    # db_log can never merge them (different canonical texts) and the cadence sticky-chain only
    # suppresses long junk runs, so dense-fight captures double-counted deaths (observed: ~11
    # Kill+BleedOut same-victim pairs inside one 60-row match). Collapse window is SHORT (45s)
    # so legitimate revive->re-kill repeats minutes later (killfeed-mechanics rule: never pair-
    # dedup over a long window) are untouched; same-type repeats are untouched entirely.
    # Review 2026-08-21: the victim comparison is FUZZY (_same_garbled_victim) -- the two lines
    # are independent OCR reads and an exact key missed ~24% of true pairs (169 escapes vs 529
    # catches measured on the live DB). And when the copies differ in richness, the ATTACKER
    # survives: a victim-only BleedOut arriving first must not eat the attacker-bearing Kill's
    # credit (measured 4/529 collapses), so the attacker is grafted onto the kept row.
    _CROSSTYPE_DEDUP_SECONDS = 45
    kill_rows: list[tuple[datetime, tuple]] = []  # (parsed_ts, row) -- parsed ONCE, reused below
    _recent: dict[str, list] = {}  # streamer -> [(ts, etype, victim_lower, kill_rows idx), ...]
    _dropped_dups = 0
    _grafted = 0
    for row in rows:
        ts = _parse_ts(row[2])
        if ts is None:
            continue  # timestamps are written by time.strftime (never OCR'd); drop defensively
        vic = (row[4] or "").strip().lower()
        etype = row[8]
        recent = _recent.setdefault(row[1], [])
        while recent and (ts - recent[0][0]).total_seconds() > _CROSSTYPE_DEDUP_SECONDS:
            recent.pop(0)
        kept_idx = next((idx for r_ts, r_etype, r_vic, idx in recent
                         if r_etype != etype and _same_garbled_victim(r_vic, vic)), None)
        if kept_idx is not None:
            # Same victim, other line type, within seconds -> same death. The FIRST-seen row
            # stays, and stays the window anchor (a dropped echo must not bridge two real
            # deaths); but if only the dropped copy carried the attacker, graft it on so the
            # kill credit survives.
            _dropped_dups += 1
            kept_ts, kept = kill_rows[kept_idx]
            if (row[3] or "").strip() and not (kept[3] or "").strip():
                kill_rows[kept_idx] = (kept_ts,
                                       kept[:3] + (row[3],) + kept[4:5] + (row[5],) + kept[6:])
                _grafted += 1
            continue
        recent.append((ts, etype, vic, len(kill_rows)))
        kill_rows.append((ts, row))
    if _dropped_dups:
        _g = f" ({_grafted} attacker(s) grafted onto the kept copy)" if _grafted else ""
        print(f"  [dedup] collapsed {_dropped_dups} cross-type Kill/BleedOut duplicate death(s){_g}")

    # Corroborating events for cross-streamer lobby fingerprinting only (never ELO):
    # knocks and unverified kills render identically on every stream watching the lobby,
    # and are far more numerous than confirmed finishes.
    fp_rows = conn.execute(
        f"""
        SELECT streamer, timestamp, attacker, victim
        FROM events
        WHERE event_type IN ('Knock', 'KillUnverified')
          AND attacker != '' AND victim != ''
          AND source IN ('trocr', 'easyocr'){_since_sql}
        ORDER BY timestamp ASC
        """, _since_arg
    ).fetchall()
    boundaries = _load_boundaries(conn, since) if use_boundaries else None
    conn.close()

    by_streamer: dict[str, list[tuple[datetime, dict]]] = {}
    for ts, (event_id, streamer, ts_str, attacker, victim, a_conf, v_conf, crop_filename,
             _etype) in kill_rows:
        if not attacker and not victim:
            continue
        try:
            a_conf = float(a_conf or LEGACY_CONF)
        except (TypeError, ValueError):
            a_conf = LEGACY_CONF
        try:
            v_conf = float(v_conf or LEGACY_CONF)
        except (TypeError, ValueError):
            v_conf = LEGACY_CONF
        by_streamer.setdefault(streamer, []).append((ts, {
            "attacker": attacker or None,
            "victim":   victim   or None,
            "attacker_conf": a_conf,
            "victim_conf":   v_conf,
            "source_event_id": event_id,
            "crop_filename":   crop_filename or "",
        }))

    # Glue events join the same per-streamer stream, flagged with '_fp'. They hold match
    # windows together (confirmed finishes are sparse -- 90s without a FINISH is common in
    # a real game, knocks fill the gaps) and serve as cross-streamer fingerprints, but are
    # never part of Match.kills / ELO.
    for (streamer, ts_str, attacker, victim) in fp_rows:
        ts = _parse_ts(ts_str)
        if not ts:
            continue
        by_streamer.setdefault(streamer, []).append((ts, {
            "attacker": attacker or None,
            "victim":   victim   or None,
            "attacker_conf": LEGACY_CONF,
            "victim_conf":   LEGACY_CONF,
            "_fp": True,
        }))

    return _build_matches(by_streamer, gap_seconds, min_kills, boundaries=boundaries)


def _load_boundaries(conn: sqlite3.Connection, since: str = "") -> dict:
    """Read observed game-state signals from match_boundaries (bead 0ef, C5).

    Returns {streamer: {'cuts': [datetime], 'rt': [datetime], 'rv': [int|None],
                        'vetoes': [datetime], 'spect': [datetime]}} where:
      cuts   = game_begin + lobby timestamps -- validated new-match boundaries (a lobby screen
               between two kill groups separates games even when the skipped RP summary was
               never caught; streamers leave the end screen in seconds but SIT in the lobby).
      rt/rv  = squads_read/squad_wipe continuity trail (times + squads-left values) proving the
               HUD was present.
      vetoes = cuts + squads_reset times: any of these between two fragments proves a NEW game
               started -- used to refuse the same-streamer corridor stitch.
      spect  = spectate heartbeat times: the stream was dead-spectating its own lobby = still
               inside ONE game (supports stitching/bridging a kill lull).
    Table absent (pre-0ef DB) -> {} so the caller falls back to pure GAP_SECONDS.

    `since` must match the event filter in detect_matches_from_db: a boundary older than the first
    event would cut a window it cannot see into, producing empty leading fragments.
    """
    out: dict = {}
    try:
        rows = conn.execute(
            "SELECT streamer, timestamp, kind, squads_after, placement FROM match_boundaries "
            "WHERE kind IN ('game_begin', 'lobby', 'squads_read', 'squad_wipe', "
            "               'squads_reset', 'spectate', 'game_end')"
            + (" AND timestamp >= ?" if since else "")
            + " ORDER BY timestamp ASC",
            (since,) if since else ()
        ).fetchall()
    except sqlite3.OperationalError:
        return out
    for streamer, ts_str, kind, sq, placement in rows:
        t = _parse_ts(ts_str)
        if not t:
            continue
        d = out.setdefault(streamer, {"cuts": [], "rt": [], "rv": [],
                                      "vetoes": [], "spect": [], "ends": []})
        if kind in ("game_begin", "lobby"):
            d["cuts"].append(t)
            d["vetoes"].append(t)
        elif kind == "squads_reset":
            d["vetoes"].append(t)
        elif kind == "spectate":
            d["spect"].append(t)
        elif kind == "game_end":
            # End-signal semantics differ by WHO the end applies to (2026-08-10):
            #   placement=1 (victory banner / CHAMPIONS summary): the WIN ends the game for the
            #     ENTIRE lobby -- no later kill can belong to this game. Hard cut + hard veto.
            #   otherwise (squad-eliminated summary / transient death banner): only THIS
            #     STREAMER's run ended. The lobby's game continues, and if they spectate we
            #     rightly keep logging its kills -- so it must NOT hard-cut. It still vetoes
            #     the squads-corridor stitch (soft veto): kills on both sides of a non-win end
            #     with no spectate proof are two different games.
            if placement == 1:
                d["cuts"].append(t)
                d["vetoes"].append(t)
            else:
                d["ends"].append(t)
        else:  # squads_read / squad_wipe
            d["rt"].append(t)
            d["rv"].append(sq)
    return out


# ---------------------------------------------------------------------------
# Observed placement from squads-left squad-wipe correlation (bead hmz)
# ---------------------------------------------------------------------------
_WIPE_ELIM_LOOKBACK  = 12   # the squads-left decrement commits a few s AFTER its causing elim(s)
_WIPE_ELIM_LOOKAHEAD = 8


def load_squad_wipes(db_path: Path) -> dict:
    """{streamer: sorted [(datetime, squads_before, drop)]} from match_boundaries squad_wipe rows
    (bead hmz). A squad wiped when N squads remained placed ~#N (= squads_before). Empty dict when
    the table or rows are absent (pre-0ef DB) so callers no-op."""
    out: dict = {}
    if not db_path.exists():
        return out
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT streamer, timestamp, squads_before, squads_after FROM match_boundaries "
            "WHERE kind='squad_wipe' AND squads_before IS NOT NULL AND squads_after IS NOT NULL "
            "ORDER BY timestamp ASC"
        ).fetchall()
    except sqlite3.OperationalError:
        conn.close()
        return out
    conn.close()
    for streamer, ts_str, sb, sa in rows:
        t = _parse_ts(ts_str)
        if t and sb > sa:
            out.setdefault(streamer, []).append((t, sb, sb - sa))
    return out


def correlate_placements(match: "Match", wipes: list) -> dict:
    """Attribute OBSERVED squad placement (#N of ~20) to a match's victims from squads-left squad-wipe
    boundaries (bead hmz). A wipe of `drop` squads at time T when `squads_before`=N remained means
    those squads placed ~#N..#(N-drop+1); attribute #N to the victims eliminated just before T.

    wipes: this streamer's sorted [(datetime, squads_before, drop)] (from load_squad_wipes).
    Precision guards (advisor): SKIP drop>=3 (a big jump is missed reads, not a real simultaneous
    wipe -- unattributable); cap attributed victims at drop*3 (a squad is 3 players), nearest the
    wipe. Returns {victim_name: placement}. This is OPPONENT-facing ground-truth DATA -- callers
    persist it for display/analysis; it does NOT feed ELO scoring (measured: no within-match lever,
    victims are already ordered by kill_order -- see bd memory placement-into-elo-no-lever).
    """
    out: dict = {}
    if not wipes:
        return out
    lo = match.start_time - timedelta(seconds=30)
    hi = match.end_time + timedelta(seconds=30)
    for wt, sb, drop in wipes:
        if wt < lo or wt > hi or drop >= 3:
            continue
        # elims nearest the wipe, in the [LOOKAHEAD after .. LOOKBACK before] window (elims precede
        # the visible squads decrement), capped at drop*3 players.
        near = sorted(
            (((wt - k.timestamp).total_seconds(), k) for k in match.kills if k.victim),
            key=lambda x: abs(x[0]),
        )
        cnt = 0
        for dt, k in near:
            if -_WIPE_ELIM_LOOKAHEAD <= dt <= _WIPE_ELIM_LOOKBACK:
                out.setdefault(k.victim, sb)   # nearest wipe wins; don't overwrite
                cnt += 1
                if cnt >= drop * 3:
                    break
    return out


def _game_begin_between(cuts: list, prev: datetime, ts: datetime) -> bool:
    """True if an observed game_begin falls in (prev, ts] -- a new match started here."""
    if not cuts:
        return False
    i = bisect.bisect_right(cuts, prev)
    return i < len(cuts) and cuts[i] <= ts


def _squads_span_continuous(rt: list, rv: list, prev: datetime, ts: datetime) -> bool:
    """True if squads_read rows show the squads HUD was CONTINUOUSLY present across the lull (prev, ts)
    -- i.e. the stream was in ONE active match through a kill-lull, so a gap cut should be suppressed.

    Guards against a false merge (one stray heartbeat read spanning a real between-match gap): requires
    reads to reach BOTH lull edges (within BOUNDARY_CONT_EDGE_SECONDS), be densely spaced
    (<= BOUNDARY_CONT_MAX_INTERREAD apart), and be non-increasing (squads-left only drops within a
    match; a tiny +1 OCR up-jitter is tolerated). A single mid-lull read proves nothing -> no suppress.
    """
    if not rt:
        return False
    i = bisect.bisect_right(rt, prev)
    it, iv = [], []
    while i < len(rt) and rt[i] < ts:
        it.append(rt[i]); iv.append(rv[i]); i += 1
    if len(it) < 2:
        return False
    if (it[0] - prev).total_seconds() > BOUNDARY_CONT_EDGE_SECONDS:
        return False
    if (ts - it[-1]).total_seconds() > BOUNDARY_CONT_EDGE_SECONDS:
        return False
    for k in range(1, len(it)):
        if (it[k] - it[k - 1]).total_seconds() > BOUNDARY_CONT_MAX_INTERREAD:
            return False
        if iv[k] is not None and iv[k - 1] is not None and iv[k] > iv[k - 1] + 1:
            return False
    return True


def _concat_same_streamer(a: Match, b: Match) -> Match:
    """Rejoin two fragments of ONE game from the SAME stream (same clock -- no skew shift)."""
    kills = sorted(a.kills + b.kills, key=lambda k: k.timestamp)
    for order, k in enumerate(kills, start=1):
        k.kill_order = order
    return Match(
        match_id=a.match_id, streamer=a.streamer,
        start_time=kills[0].timestamp, end_time=kills[-1].timestamp,
        kills=kills, merged_from=a.merged_from + b.merged_from,
        fingerprints=a.fingerprints + b.fingerprints,
    )


def _squads_corridor_stitch(mts: list[Match], b: Optional[dict]) -> list[Match]:
    """Stitch same-streamer fragments split by a kill lull the continuity trail couldn't bridge
    (dead-spectate gates squads reads; map/inventory/recap overlays fail them -> 400s+ holes).

    Two adjacent fragments are ONE game when:
      * the gap is <= STITCH_MAX_GAP_SECONDS,
      * no game_begin / lobby / squads_reset / WIN row sits between them (hard veto = an
        observed new game or a whole-lobby game end),
      * EITHER a spectate heartbeat sits in the gap (dead-spectating = still in this game;
        this also overrides a non-win game_end in the gap -- the streamer's own run ended
        but they kept watching THIS lobby's game),
        OR the squads corridor is consistent (B's first read <= min(A's last + 1,
        STITCH_MAX_RESUME_SQUADS)) AND no non-win game_end sits in the gap (soft veto:
        an observed streamer-end with no spectate proof means the sides are two games).
    """
    if not b or len(mts) < 2:
        return mts
    rt, rv = b["rt"], b["rv"]
    vetoes = sorted(b.get("vetoes", []))
    ends = sorted(b.get("ends", []))
    spect = b.get("spect", [])
    edge = timedelta(seconds=STITCH_EDGE_SECONDS)

    def _val_before(t0, t1):
        """last non-None squads value in [t0, t1]"""
        i = bisect.bisect_right(rt, t1) - 1
        while i >= 0 and rt[i] >= t0:
            if rv[i] is not None:
                return rv[i]
            i -= 1
        return None

    def _val_after(t0, t1):
        """first non-None squads value in [t0, t1]"""
        i = bisect.bisect_left(rt, t0)
        while i < len(rt) and rt[i] <= t1:
            if rv[i] is not None:
                return rv[i]
            i += 1
        return None

    out = [mts[0]]
    for nxt in mts[1:]:
        cur = out[-1]
        gap = (nxt.start_time - cur.end_time).total_seconds()
        ok = False
        if (0 <= gap <= STITCH_MAX_GAP_SECONDS
                and (nxt.end_time - cur.start_time).total_seconds() <= STITCH_MAX_MATCH_SECONDS):
            i = bisect.bisect_right(vetoes, cur.end_time)
            vetoed = i < len(vetoes) and vetoes[i] <= nxt.start_time
            if not vetoed:
                j = bisect.bisect_right(spect, cur.end_time)
                if j < len(spect) and spect[j] <= nxt.start_time:
                    ok = True   # observed dead-spectate inside the lull = same game
                else:
                    k = bisect.bisect_right(ends, cur.end_time)
                    end_in_gap = k < len(ends) and ends[k] <= nxt.start_time
                    last_a = _val_before(cur.start_time - edge, cur.end_time + edge)
                    first_b = _val_after(nxt.start_time - edge, nxt.end_time + edge)
                    if (not end_in_gap
                            and last_a is not None and first_b is not None
                            and first_b <= min(last_a + 1, STITCH_MAX_RESUME_SQUADS)):
                        ok = True
        if ok:
            joined = _concat_same_streamer(cur, nxt)
            # Same plausibility cap as cross-streamer merging: a union beyond a physical lobby
            # means the stream itself is anomalous (e.g. an observer/restream view racking up
            # 60+ kills in minutes) -- keep the fragments split, exactly as before the stitcher.
            if joined.players_observed > MERGE_MAX_UNION_PLAYERS:
                out.append(nxt)
            else:
                out[-1] = joined
        else:
            out.append(nxt)
    return out


def _build_matches(
    by_streamer: dict,
    gap_seconds: int,
    min_kills: int,
    boundaries: Optional[dict] = None,
) -> list[Match]:
    """Shared match-building logic from a by_streamer dict.

    Entries flagged with '_fp' (knocks, unverified kills) participate in gap grouping and
    the stitch splitter -- they define the game's temporal continuity -- but end up in
    Match.fingerprints rather than Match.kills, so they never touch ELO.

    The min_kills floor is applied AFTER cross-streamer merging: a thin single-stream view
    of a lobby (1-2 confirmed finishes) survives if another streamer's view of the same
    lobby corroborates and merges with it; standalone fragments below the floor are still
    discarded.
    """
    matches: list[Match] = []

    for streamer, events in by_streamer.items():
        events.sort(key=lambda x: x[0])
        b = (boundaries or {}).get(streamer)
        cuts = b["cuts"] if b else []          # observed game_begin/lobby boundaries for this streamer
        rt   = b["rt"]   if b else []          # squads_read continuity times
        rv   = b["rv"]   if b else []          # squads_read continuity values
        current_events: list[tuple[datetime, dict]] = []
        streamer_matches: list[Match] = []

        def _flush(event_chunk: list[tuple[datetime, dict]]) -> None:
            # Apply recursive stitch splitter
            split_chunks = _split_chunk_recursive(event_chunk, max_players=62, max_duration=1500.0)

            for chunk in split_chunks:
                kill_entries = [(ts, d) for ts, d in chunk if not d.get("_fp")]
                if not kill_entries:
                    continue
                start = kill_entries[0][0]
                end   = kill_entries[-1][0]
                match_id = _make_match_id(streamer, start)
                kill_events = [
                    KillEvent(
                        timestamp=ts, attacker=d["attacker"], victim=d["victim"],
                        attacker_conf=d["attacker_conf"], victim_conf=d["victim_conf"],
                        kill_order=order,
                        source_event_id=d.get("source_event_id"),
                        crop_filename=d.get("crop_filename", ""),
                    )
                    for order, (ts, d) in enumerate(kill_entries, start=1)
                ]
                fingerprints = [
                    KillEvent(
                        timestamp=ts, attacker=d["attacker"], victim=d["victim"],
                        attacker_conf=d["attacker_conf"], victim_conf=d["victim_conf"],
                    )
                    for ts, d in chunk if d.get("_fp")
                ]
                streamer_matches.append(Match(
                    match_id=match_id, streamer=streamer,
                    start_time=start, end_time=end, kills=kill_events,
                    fingerprints=fingerprints,
                ))

        for ts, data in events:
            if current_events:
                prev = current_events[-1][0]
                if _game_begin_between(cuts, prev, ts):
                    # Observed new-match boundary -> cut here even if the gap didn't fire (splits
                    # two back-to-back games the gap would have merged).
                    _flush(current_events)
                    current_events = []
                elif (ts - prev).total_seconds() > gap_seconds:
                    # The blunt gap wants to cut. Suppress it only if the squads HUD ran continuously
                    # across the lull (one game with a kill-lull); otherwise fall back to the gap cut.
                    if not _squads_span_continuous(rt, rv, prev, ts):
                        _flush(current_events)
                        current_events = []
            current_events.append((ts, data))
        _flush(current_events)
        # Rejoin fragments of one game the gap cut split (dead-spectate / HUD-hidden kill
        # lulls) before the cross-streamer merge sees them.
        streamer_matches.sort(key=lambda m: m.start_time)
        matches.extend(_squads_corridor_stitch(streamer_matches, b))

    matches = merge_cross_streamer_matches(matches)
    matches = [m for m in matches if m.kill_count >= min_kills]
    # Kill-rate OBSERVABILITY (2026-08-21, demoted from a drop-filter per user correction):
    # Apex fights run in PARALLEL -- multiple squads resolve simultaneously across POIs, so the
    # global killfeed can legitimately show 5 squads dying inside a minute at a contested drop,
    # and no kills/min bound over a short window separates that from junk. KNOWN OPEN GAP: the
    # enforced invariants (players<=62 and span<=25min per match; kills<=90 on MERGES only --
    # no per-streamer kill cap exists) do NOT block observer/all-lobby feeds or replay junk
    # (e.g. 60 kills/9min clears every bound), so such records reach ELO and this log line is
    # their only trace. The eventual fix is a mode/feed signal, not a rate bound.
    for mt in matches:
        dur_min = max((mt.end_time - mt.start_time).total_seconds() / 60.0, 0.5)
        rate = mt.kill_count / dur_min
        if mt.kill_count >= MATCH_RATE_WATCH_MIN_KILLS and rate >= MATCH_RATE_WATCH_KILLS_PER_MIN:
            print(f"  [rate-watch] {mt.match_id}: {mt.kill_count} kills in {dur_min:.1f}min "
                  f"({rate:.1f}/min) -- unusually hot; kept (parallel fights make this possible).")
    matches.sort(key=lambda m: m.start_time)
    return matches


# ---------------------------------------------------------------------------
# Cross-streamer merging (same real lobby observed by multiple streamers)
# ---------------------------------------------------------------------------

def _rateable_players(m: "Match") -> int:
    """Distinct NON-anonymized identities in a match.

    players_observed counts raw name STRINGS, which badly overstates a lobby: anonymized
    Legend#### labels are 20% of all names seen and the same legend spawns many suffixes
    (pathfinder3819 / pathfinder7059 are two labels, not two identities we can rate), and they
    are excluded from ratings anyway. Counting only rateable names makes MERGE_MAX_UNION_PLAYERS
    mean what it claims -- real players against a 60-slot lobby. Measured 2026-08-24: 3 matches
    exceed 62 on raw names, only 2 on rateable ones.

    elo_engine imports this module, so the detector is imported lazily at call time to avoid the
    circular import; if it is unavailable we fall back to the raw count (the conservative answer).
    """
    try:
        from elo_engine import _is_anonymized_player as _anon
    except Exception:
        return m.players_observed
    seen: set[str] = set()
    for k in m.kills:
        for n in (k.attacker, k.victim):
            n = (n or "").strip()
            if not n:
                continue
            try:
                if _anon(n):
                    continue
            except Exception:
                pass
            seen.add(n.lower())
    return len(seen)


def _shared_event_pairs(events1: list[KillEvent], events2: list[KillEvent]) -> list[tuple[KillEvent, KillEvent]]:
    """Pair up events that appear in BOTH lists at ONE consistent clock offset.

    Two streams of the same lobby disagree by a roughly CONSTANT delay (Twitch latency
    differs per stream; measured real co-lobby skews of 200-260s), so fuzzy candidate
    pairs (same 'attacker|victim' up to OCR garbling, within MERGE_MAX_SKEW_SECONDS)
    first VOTE on the offset; only candidates within MERGE_SKEW_BIN_SECONDS of the
    winning offset are greedily 1-1 matched. This is simultaneously WIDER than the old
    flat +/-60s window (real skews up to 300s are reachable) and STRICTER (pairs at
    mutually inconsistent offsets no longer accumulate toward MERGE_MIN_SHARED)."""
    cands = []  # (i, j, dt, ratio)
    for i, k1 in enumerate(events1):
        if not (k1.attacker and k1.victim):
            continue
        sig1 = f"{k1.attacker}|{k1.victim}".lower()
        for j, k2 in enumerate(events2):
            if not (k2.attacker and k2.victim):
                continue
            dt = (k2.timestamp - k1.timestamp).total_seconds()
            if abs(dt) > MERGE_MAX_SKEW_SECONDS:
                continue
            ratio = SequenceMatcher(None, sig1, f"{k2.attacker}|{k2.victim}".lower()).ratio()
            if ratio >= MERGE_NAME_SIM:
                cands.append((i, j, dt, ratio))
    if not cands:
        return []
    # vote: the offset supported by the most candidates wins
    best_off, best_n = 0.0, 0
    for _, _, dt0, _ in cands:
        n = sum(1 for _, _, dt, _ in cands if abs(dt - dt0) <= MERGE_SKEW_BIN_SECONDS)
        if n > best_n:
            best_n, best_off = n, dt0
    # greedy 1-1 matching among offset-consistent candidates, best ratio first
    sel = sorted((c for c in cands if abs(c[2] - best_off) <= MERGE_SKEW_BIN_SECONDS),
                 key=lambda c: -c[3])
    used1, used2 = set(), set()
    pairs = []
    for i, j, _, _ in sel:
        if i in used1 or j in used2:
            continue
        used1.add(i)
        used2.add(j)
        pairs.append((events1[i], events2[j]))
    return pairs


def _merge_pair(primary: Match, secondary: Match,
                all_pairs: list[tuple[KillEvent, KillEvent]],
                kill_pairs: list[tuple[KillEvent, KillEvent]]) -> Match:
    """Merge secondary's view of the lobby into primary's.

    The two streams disagree on wall-clock time (Twitch delay differs per stream), so the
    median offset over ALL shared events (kills + fingerprints) is used to shift the
    secondary's unshared events onto the primary's clock before interleaving. Shared kills
    keep the primary's copy but take the max confidence per side (observed by two
    independent streams = corroborated).
    """
    skew = median((k2.timestamp - k1.timestamp).total_seconds() for k1, k2 in all_pairs)
    matched_secondary = {id(k2) for _, k2 in kill_pairs}

    merged_kills = []
    conf_boost = {id(k1): k2 for k1, k2 in kill_pairs}
    for k in primary.kills:
        other = conf_boost.get(id(k))
        if other is not None:
            k = KillEvent(
                timestamp=k.timestamp, attacker=k.attacker, victim=k.victim,
                attacker_conf=max(k.attacker_conf, other.attacker_conf),
                victim_conf=max(k.victim_conf, other.victim_conf),
                # keep the primary stream's provenance back-link (its copy is retained)
                source_event_id=k.source_event_id, crop_filename=k.crop_filename,
            )
        else:
            # Copy, never alias: the kill_order renumber below must not touch primary's
            # original KillEvents -- the caller may still REJECT this merge (union caps),
            # keeping primary on the board (review 2026-08-21: rejected merges corrupted
            # the surviving match's kill_order through these shared references).
            k = replace(k)
        merged_kills.append(k)
    for k in secondary.kills:
        if id(k) in matched_secondary:
            continue
        # Loose duplicate sweep (union double-count guard): the strict pairing above only
        # matches at sim>=MERGE_NAME_SIM. A cross-stream copy of the SAME kill garbled below
        # that bar would otherwise be unioned as a second kill (and its garbled names as
        # phantom players) -- with 3-4 streams of one lobby this compounded to impossible
        # 80+ kill matches. On the aligned clock, a near-simultaneous primary kill with
        # LOOSELY similar names is the same killfeed line: drop the copy. Victim-only
        # comparison when either side lacks an attacker (BleedOut rows never strict-pair).
        aligned = k.timestamp - timedelta(seconds=skew)
        dup = False
        for p in primary.kills:
            if abs((p.timestamp - aligned).total_seconds()) > MERGE_DUP_RESIDUAL_TOL:
                continue
            if k.attacker and p.attacker:
                sim = SequenceMatcher(None, f"{k.attacker}|{k.victim}".lower(),
                                      f"{p.attacker}|{p.victim}".lower()).ratio()
            else:
                sim = SequenceMatcher(None, (k.victim or "").lower(),
                                      (p.victim or "").lower()).ratio()
            if sim >= MERGE_DUP_NAME_SIM:
                dup = True
                break
        if dup:
            continue
        merged_kills.append(KillEvent(
            timestamp=aligned,
            attacker=k.attacker, victim=k.victim,
            attacker_conf=k.attacker_conf, victim_conf=k.victim_conf,
            source_event_id=k.source_event_id, crop_filename=k.crop_filename,
        ))

    merged_kills.sort(key=lambda k: k.timestamp)
    for order, k in enumerate(merged_kills, start=1):
        k.kill_order = order

    merged_fp = primary.fingerprints + [
        KillEvent(timestamp=k.timestamp - timedelta(seconds=skew),
                  attacker=k.attacker, victim=k.victim,
                  attacker_conf=k.attacker_conf, victim_conf=k.victim_conf)
        for k in secondary.fingerprints
    ]

    return Match(
        match_id=primary.match_id,
        streamer=primary.streamer,
        start_time=merged_kills[0].timestamp,
        end_time=merged_kills[-1].timestamp,
        kills=merged_kills,
        merged_from=primary.merged_from + secondary.merged_from + [secondary.match_id],
        fingerprints=merged_fp,
    )


def merge_cross_streamer_matches(matches: list[Match]) -> list[Match]:
    """Collapse match records that are the same real lobby seen from different streams.

    Without this, a lobby watched by two tracked streamers produces two match records and
    every shared kill is rated twice. Merging also widens lobby coverage: each stream only
    shows kills near its player, so the union observes more of the (up to 60) participants.
    Transitive merges (A~B, B~C) are handled by rescanning until stable.
    """
    matches = list(matches)
    slop = timedelta(seconds=MERGE_WINDOW_SLOP)
    changed = True
    while changed:
        changed = False
        for i in range(len(matches)):
            for j in range(i + 1, len(matches)):
                a, b = matches[i], matches[j]
                if a.streamer == b.streamer:
                    continue
                if a.start_time - slop > b.end_time or b.start_time - slop > a.end_time:
                    continue
                primary, secondary = (a, b) if (a.kill_count, b.start_time) >= (b.kill_count, a.start_time) else (b, a)
                # Fingerprint on kills AND corroborating events (knocks etc.) -- the same
                # lobby is identifiable long before both streams have 3 shared FINISHES.
                all_pairs = _shared_event_pairs(
                    primary.kills + primary.fingerprints,
                    secondary.kills + secondary.fingerprints,
                )
                if len(all_pairs) < MERGE_MIN_SHARED:
                    continue
                kill_pairs = _shared_event_pairs(primary.kills, secondary.kills)
                merged = _merge_pair(primary, secondary, all_pairs, kill_pairs)
                # Overwhelming shared-event evidence outranks the name-count ceiling: the union
                # being "too many players" is usually OCR garble inflating one lobby's name list,
                # not two lobbies glued together (see MERGE_STRONG_EVIDENCE). Kills and span stay
                # unconditional -- those are physical bounds (respawn ceiling, ring timeline).
                _strong = len(all_pairs) >= MERGE_STRONG_EVIDENCE
                # Cheap raw check first; only pay the rateable-identity recount when it trips.
                _over_players = merged.players_observed > MERGE_MAX_UNION_PLAYERS
                _rateable = None
                if _over_players:
                    _rateable = _rateable_players(merged)
                    _over_players = _rateable > MERGE_MAX_UNION_PLAYERS
                if ((_over_players and not _strong)
                        or merged.kill_count > MERGE_MAX_UNION_KILLS
                        or (merged.end_time - merged.start_time).total_seconds()
                            > MERGE_MAX_UNION_SPAN_SECONDS):
                    # Impossible union (players, kills, or span beyond one physical game) ->
                    # refuse to chain further; both views stay on the board (the same
                    # conservative outcome as never having merged this pair).
                    continue
                if _over_players:
                    print(f"  [merge] union has {_rateable} rateable identities "
                          f"(> {MERGE_MAX_UNION_PLAYERS}) but {len(all_pairs)} shared events "
                          f"prove one lobby — merging anyway.")
                print(f"  [merge] {secondary.match_id} ({secondary.kill_count} kills) merged into "
                      f"{merged.match_id} -> {merged.kill_count} kills, "
                      f"{merged.players_observed} players "
                      f"({len(all_pairs)} shared events, {len(kill_pairs)} shared kills)")
                matches[i] = merged
                del matches[j]
                changed = True
                break
            if changed:
                break
    return matches


if __name__ == "__main__":
    import argparse
    from config import KILLFEED_DB_PATH, LOG_PATH

    parser = argparse.ArgumentParser(description="Detect match sessions from killfeed DB / CSV")
    parser.add_argument("--gap",       type=int, default=GAP_SECONDS, help="Gap in seconds between matches")
    parser.add_argument("--min-kills", type=int, default=MIN_KILLS,   help="Minimum kills per match")
    parser.add_argument("--csv",       action="store_true",            help="Force CSV source (legacy)")
    args = parser.parse_args()

    if not args.csv and KILLFEED_DB_PATH.exists():
        print(f"Reading from SQLite: {KILLFEED_DB_PATH}")
        matches = detect_matches_from_db(KILLFEED_DB_PATH, gap_seconds=args.gap, min_kills=args.min_kills)
        src = KILLFEED_DB_PATH
    else:
        print(f"Reading from CSV: {LOG_PATH}")
        matches = detect_matches(LOG_PATH, gap_seconds=args.gap, min_kills=args.min_kills)
        src = LOG_PATH

    print(f"\nDetected {len(matches)} matches from {src}\n")
    total_players = 0
    for m in matches:
        elim, _ = get_player_survival(m)
        print(
            f"  [{m.match_id}] {m.streamer:15s} | "
            f"{m.start_time.strftime('%Y-%m-%d %H:%M')} -> {m.end_time.strftime('%H:%M')} | "
            f"{m.kill_count:3d} kills | {m.players_observed:3d} players | "
            f"{len(elim):3d} with definitive placement"
        )
        total_players += m.players_observed
    print(f"\nTotal player appearances: {total_players}")

