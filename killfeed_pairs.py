"""Decide kill-vs-knock by comparing two killfeed rows of the SAME event in ONE frame.

WHY THIS EXISTS (2026-08-26, bead 6ph). `event_type` decides who is booked as ELIMINATED, and the
elimination order is what Glicko rates. Today it comes from `ocr.detect_kill_skull` finding a small
red glyph in the icon gap, and that classifier is not reliable: 74% of killfeed lines were read BOTH
ways across reads of the same line (75 of 101 distinct lines in a 20-minute replay), and against the
repo's own vision ground truth (`tools/golden/data/vision_reads.jsonl`) it scores 69.7% versus a
51.2% majority baseline.

WHAT WAS TRIED AND REJECTED -- do not retry any of these:

  gun-edge gap as an ABSOLUTE threshold      61%  (52% baseline, 260 general-traffic crops)
  per-stream threshold, unsupervised (Otsu)  60%  -- no better than one global constant
  per-stream threshold, oracle (cheating)    67%  -- even the ceiling is only 8pts over baseline
  red-arrow colour alone                     36.5% arrow recall

THE INSIGHT THAT MAKES THIS WORK. Every one of those failures is the same failure: a threshold
learned on one stream does not transfer, because resolution, bitrate, UI scale and weapon-icon width
all vary per channel. But when a KNOCK row and its later FINISH row for the same attacker+victim are
BOTH on screen in one frame, all of those are held constant BY CONSTRUCTION -- same stream, same
frame, same weapon -- and the comparison becomes relative instead of absolute. Measured that way the
signal is strong: on 40 such pairs the geometric gap measure and the row-order rule agreed 90% in
both directions despite sharing no machinery.

So this module compares rows to EACH OTHER and never against a learned constant. The one threshold
it does use -- name similarity, to decide "these two rows are the same event" -- was measured to
separate cleanly with no per-stream tuning: same-event pairs score 0.64-1.00, different events
0.00-0.55, an empty gap between.

DELIBERATELY PARTIAL RECALL. A pair needs both rows visible and read in one frame, so this covers a
minority of events (~9% with exact matching, more with fuzzy). That is fine and intended: it is the
HIGH-PRECISION tier of an evidence cascade, not a complete classifier. `Signal`/`resolve` below is
the seam future sources plug into -- cross-frame pairs, bleed-out backfill, squad-wipe arithmetic --
without this module changing.

Leaf module: imports `parsers` + stdlib only, never `ocr` (ocr.py is `__main__`; importing it back
deadlocks at startup). Mirrors detect_squads / rank_gate / stream_profile / detect_badge.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from parsers import split_by_gun_icon

# Two rows are the same event at or above this name similarity. Measured separation (see module
# docstring) leaves an empty band between 0.55 and 0.64, so 0.60 sits in the gap and needs no
# per-stream tuning -- which is the entire point, given every tuned threshold tried has failed.
PAIR_NAME_SIM = 0.60

# Minimum characters in a normalised name before it can anchor a pair. Below this, similarity between
# two short garbled reads is meaningless and would manufacture pairs.
MIN_NAME_CHARS = 3

# ORIENTATION. Apex's killfeed lists newest at the TOP, so of two rows for one event the upper is the
# later one -- the finish. Supporting readings: user-labelled screenshots (2026-08-24) where the upper
# row measured 0 red pixels and the lower 186-262; and the golden game, where the detector marked the
# upper row KILL in 0 of 6 pairs and the lower row in 4 of 6, i.e. the red arrow rides the LOWER row.
#
# These VALUES ARE UNCHANGED by the 2026-08-27 polarity correction, and must stay that way -- they
# were derived from row ORDER, independently of what the glyph means, so the correction to
# detect_kill_skull's polarity leaves them exactly right. Flipping them "to match" is the most likely
# over-correction here. (The stale clause that used to sit here, saying the arrow reading was "the
# opposite of what detect_kill_skull assumes", is now simply resolved: see parsers.py's last-icon
# test and tools/golden/bleedout_polarity.py.)
#
# SEPARATELY: this rule is still UNPROVEN. Scored against the only data with verifiable screen order
# it is 1 correct of 2, and the bleed-out control gives n=94 with zero events -- too small either way.
# It is recorded but not applied (PAIR_VERDICT_ENABLED = False). Do not promote it on the strength of
# the polarity result; that result says nothing about row order.
UPPER_ROW_IS = "Kill"
LOWER_ROW_IS = "Knock"

# Lines that can never be half of a knock/finish pair. Mirrors the banner guard at parsers.py:255.
# Without this, "Enemy Shield Broken <ICON> victim" or a "[Bleed Out]" row can pair with a real kill
# row and yield a CONFIDENT wrong verdict -- the precision of the whole signal rests on this filter.
_BANNER = re.compile(
    r"bleed\s*out|shield\s*broken|revealed|location|supply|spotted|reviv|looted|"
    r"care\s*package|entered|abilit|squad|landed|eliminat|kill\s*leader|respawn|champion",
    re.I,
)
_ICON = re.compile(r"<\s*(?:KILL|GUN)_ICON\s*>", re.I)
_NON_ALNUM = re.compile(r"[^a-z0-9]")


def _norm(s: str) -> str:
    return _NON_ALNUM.sub("", (s or "").lower())


def _sim(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


@dataclass(frozen=True)
class LineRead:
    """One killfeed row as read in one frame.

    `order` is whatever puts rows in top-to-bottom screen order: production passes the region box's
    `top`, the offline harness passes the region index `ri`. Ascending means higher on screen. It is
    a bare scalar rather than a box because the committed golden reads carry only `ri` -- keeping the
    abstraction here means the harness and production run identical code.
    """
    ref: object          # opaque caller handle (production: line_idx; harness: ri)
    order: float
    text: str


@dataclass(frozen=True)
class Signal:
    """One piece of evidence about a line's true type. The seam future sources plug into."""
    source: str          # 'same_frame_pair' | 'cross_frame_pair' | 'bleedout_backfill' | ...
    verdict: str         # 'Kill' | 'Knock'
    confidence: float
    meta: dict = field(default_factory=dict)


@dataclass(frozen=True)
class PairVerdict:
    upper: LineRead
    lower: LineRead
    similarity: float

    def signals(self) -> dict:
        """{line ref -> Signal} for both rows of the pair."""
        meta = {"sim": round(self.similarity, 3),
                "partner_upper": repr(self.upper.ref), "partner_lower": repr(self.lower.ref)}
        return {
            self.upper.ref: Signal("same_frame_pair", UPPER_ROW_IS, 1.0, dict(meta, row="upper")),
            self.lower.ref: Signal("same_frame_pair", LOWER_ROW_IS, 1.0, dict(meta, row="lower")),
        }


# Strongest first. A source lower in this list never overrides one above it.
PRECEDENCE = ("same_frame_pair", "cross_frame_pair", "bleedout_backfill", "squad_wipe")


def names_of(text: str) -> tuple[str, str] | None:
    """Normalised (attacker, victim), or None when this line cannot anchor a pair.

    Rejects, in order:
      1. anything but EXACTLY one icon marker -- two markers means two killfeed rows landed in one
         detected region, and `split_by_gun_icon` silently drops the top row in that case
         (parsers.py:274-281, bead q6e), so the pair rule cannot be applied to it;
      2. banner vocabulary (see _BANNER);
      3. lines where either name is missing or too short to compare meaningfully.
    """
    t = str(text or "")
    if len(_ICON.findall(t)) != 1:
        return None
    if _BANNER.search(t):
        return None
    attacker, victim = split_by_gun_icon(t)
    a, v = _norm(attacker), _norm(victim)
    if len(a) < MIN_NAME_CHARS or len(v) < MIN_NAME_CHARS:
        return None
    return a, v


def is_pairable(text: str) -> bool:
    return names_of(text) is not None


def find_pairs(lines) -> list:
    """Pairs among ONE frame's rows. Each row joins at most one pair.

    Sorts by `order` internally rather than trusting the caller: detect_killfeed documents
    top-to-bottom output (detect_killfeed.py:274) but never actually sorts, so the guarantee is by
    construction only. With at most ~5 rows per frame the all-pairs comparison is trivial.

    When a row is a candidate in two pairs the higher-scoring pair wins and the other is dropped --
    a genuine three-row same-event set does not occur, so ambiguity means abstain rather than guess.
    """
    named = []
    for ln in lines:
        n = names_of(ln.text)
        if n is not None:
            named.append((ln, n))
    if len(named) < 2:
        return []
    named.sort(key=lambda x: x[0].order)

    scored = []
    for i in range(len(named)):
        for j in range(i + 1, len(named)):
            (l1, (a1, v1)), (l2, (a2, v2)) = named[i], named[j]
            if l1.ref == l2.ref:
                continue
            s = min(_sim(a1, a2), _sim(v1, v2))
            if s >= PAIR_NAME_SIM:
                scored.append((s, l1, l2))

    out, used = [], set()
    for s, l1, l2 in sorted(scored, key=lambda x: -x[0]):
        if l1.ref in used or l2.ref in used:
            continue
        used.add(l1.ref); used.add(l2.ref)
        upper, lower = (l1, l2) if l1.order <= l2.order else (l2, l1)
        out.append(PairVerdict(upper=upper, lower=lower, similarity=s))
    return out


def resolve(signals) -> tuple:
    """(verdict|None, reason, ordered_signals) from an event's accumulated evidence.

    Pure: takes a list, returns a decision. It reads no tracker, no database and no clock, which is
    what lets an offline reconciler replay stored evidence through the exact same logic that ran
    live. The highest-precedence source that has signals decides; a contradiction WITHIN that source
    abstains (returns None) so the existing icon path stays in charge rather than a coin flip.
    """
    sigs = [s for s in (signals or []) if isinstance(s, Signal)]
    if not sigs:
        return None, "no_evidence", []
    ordered = sorted(sigs, key=lambda s: (PRECEDENCE.index(s.source)
                                          if s.source in PRECEDENCE else len(PRECEDENCE),
                                          -s.confidence))
    top = ordered[0].source
    verdicts = {s.verdict for s in ordered if s.source == top}
    if len(verdicts) != 1:
        return None, f"{top}_contradiction", ordered
    return ordered[0].verdict, top, ordered


class PairTracker:
    """Frame-to-frame wrapper around find_pairs.

    `window_seconds=0.0` is same-frame only and holds exactly one frame. Raising it enables the
    cross-frame source -- but note that source's rule is DIFFERENT and weaker: once the feed scrolls,
    "higher on screen" no longer implies "later", so cross-frame must decide by first-appearance
    time instead. That is why it gets its own source name and a lower precedence tier rather than
    being folded in as a wider window on this rule.
    """

    def __init__(self, window_seconds: float = 0.0):
        self.window_seconds = float(window_seconds)
        self._frames: list = []

    def observe(self, t: float, lines) -> list:
        """Feed one frame's rows; return this frame's pairs."""
        self._frames.append((t, list(lines)))
        cutoff = t - self.window_seconds
        self._frames = [(ft, fl) for ft, fl in self._frames if ft >= cutoff]
        return find_pairs(self._frames[-1][1])
