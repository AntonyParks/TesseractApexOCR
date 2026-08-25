"""Per-streamer ranked-play history: learn who is worth attaching to.

WHY THIS EXISTS (2026-08-24). Attaching to a channel is expensive -- streamlink+ffmpeg handshake,
model warm-up, killfeed detection and zone calibration all run before a single row is produced. The
dead-air audit measured a cohort that burned 41.8% of its wall time on warm-up versus 3.4% for stable
workers, and one channel (Slottingss) spent 209 wall minutes to yield 66 decode minutes across 5
attach cycles, every one of which ended in "not ranked". Nothing remembered that, so rotation kept
re-picking the same channel.

WHY NOT A CHEAPER PRE-CHECK. Two cheaper signals already exist and are already used:
  * twitch_api._title_suggests_ranked filters the top-N list by stream TITLE keywords, and
  * rank_gate caches the Master/Pred TIER per streamer per day.
Neither answers "are they playing ranked RIGHT NOW" -- and the only signal that does is the in-game
badge, which needs decoded frames, i.e. exactly the attach cost we are trying to avoid. So rather
than scouting ahead (which pays the same price), this module REMEMBERS what each attach discovered.
The early-bail path is what generates the evidence; this is what stops us repeating it.

Two horizons are kept per streamer:
  * TODAY  -- attempts/hits since midnight. Drives the hard skip: a channel that has been tried
              STREAM_PROFILE_DAILY_MISSES times today with zero ranked hits is not playing ranked
              today, so stop trying until tomorrow. Resets daily because game-mode choice is a
              per-session habit -- a Mixtape afternoon says nothing about tomorrow's grind.
  * LIFETIME -- decayed attempts/hits used only for ORDERING candidates, never to exclude. A
              channel with a long history of ranked play is tried before an unknown one.

Leaf module: imports nothing from ocr.py (ocr.py is __main__; importing it back deadlocks at
startup), mirroring rank_gate/detect_squads.
"""
import datetime
import json
import os

_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stream_profile.json")

# Outcomes recorded per attach attempt.
RANKED     = "ranked"       # killfeed found while the ranked/master-pred gate was satisfied
NOT_RANKED = "not_ranked"   # gate never passed: wait cycles exhausted, or a mid-session mode drop
NO_INGAME  = "no_ingame"    # repeated rank-gate samples saw ZERO in-game frames (lobby-sitter)
LOW_RES    = "low_res"      # broadcast below MIN_STREAM_HEIGHT -- killfeed OCR not worth a slot

# Attempts today with zero ranked hits before we stop re-picking this channel until tomorrow.
STREAM_PROFILE_DAILY_MISSES = 3
# Lifetime counts decay by this factor each new day the streamer is seen, so a channel that stopped
# playing ranked months ago fades out of the ordering instead of being trusted forever.
_DECAY = 0.9


def _today() -> str:
    return datetime.date.today().isoformat()


def _load() -> dict:
    try:
        with open(_PATH, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save(d: dict) -> None:
    tmp = _PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=0, sort_keys=True)
        os.replace(tmp, _PATH)
    except OSError:
        pass


def _entry(d: dict, key: str) -> dict:
    e = d.get(key)
    if not isinstance(e, dict):
        e = {}
    today = _today()
    if e.get("day") != today:
        # New day: roll today's counters, decaying the lifetime ones first.
        e = {
            "day": today,
            "day_attempts": 0,
            "day_ranked": 0,
            "life_attempts": round(float(e.get("life_attempts", 0.0)) * _DECAY, 3),
            "life_ranked":   round(float(e.get("life_ranked", 0.0)) * _DECAY, 3),
        }
    return e


def record(streamer: str, outcome: str) -> None:
    """Record the result of one attach attempt. Safe to call from worker threads."""
    key = (streamer or "").lower()
    if not key:
        return
    d = _load()
    e = _entry(d, key)
    e["day_attempts"] = int(e.get("day_attempts", 0)) + 1
    e["life_attempts"] = round(float(e.get("life_attempts", 0.0)) + 1.0, 3)
    if outcome == RANKED:
        e["day_ranked"] = int(e.get("day_ranked", 0)) + 1
        e["life_ranked"] = round(float(e.get("life_ranked", 0.0)) + 1.0, 3)
    e["last"] = outcome
    d[key] = e
    _save(d)


def should_skip(streamer: str) -> bool:
    """True when this channel is not worth attaching to again TODAY. Never permanent: the daily roll
    in _entry clears it, so a streamer who changes mode -- or upgrades their broadcast -- returns."""
    e = _load().get((streamer or "").lower())
    if not isinstance(e, dict) or e.get("day") != _today():
        return False
    # Resolution is a STABLE property of the broadcast, so one observation settles it for the day --
    # unlike game mode, which needs repeated misses before we conclude anything.
    if e.get("last") == LOW_RES:
        return True
    return (int(e.get("day_attempts", 0)) >= STREAM_PROFILE_DAILY_MISSES
            and int(e.get("day_ranked", 0)) == 0)


def hit_rate(streamer: str) -> float:
    """Decayed lifetime share of attaches that found ranked play. Unknown channels return 0.5 so they
    sort between proven ones and known-bad ones -- an unknown is worth trying, a known miss is not."""
    e = _load().get((streamer or "").lower())
    if not isinstance(e, dict):
        return 0.5
    att = float(e.get("life_attempts", 0.0))
    if att < 1.0:
        return 0.5
    return float(e.get("life_ranked", 0.0)) / att


def rank_candidates(usernames: list) -> list:
    """Drop channels ruled out for today, then order the rest best-first by lifetime hit rate.

    Ordering is STABLE within equal hit rates, so the caller's own preference (Twitch viewer rank)
    is preserved among equally-promising channels.
    """
    live = [u for u in usernames if not should_skip(u)]
    return sorted(live, key=lambda u: -hit_rate(u))


def summary(streamer: str) -> str:
    """One-line human-readable state, for log lines."""
    e = _load().get((streamer or "").lower())
    if not isinstance(e, dict):
        return "unseen"
    return (f"today {int(e.get('day_ranked', 0))}/{int(e.get('day_attempts', 0))} ranked, "
            f"lifetime {hit_rate(streamer):.0%}, last={e.get('last', '?')}")
