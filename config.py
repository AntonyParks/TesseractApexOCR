"""Configuration file for Apex Legends killfeed OCR system."""

from pathlib import Path
import os as _os

# Auto-load .env file if present (for TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET)
_env_path = Path(__file__).parent / ".env"
if _env_path.exists():
    for _line in _env_path.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _, _v = _line.partition("=")
            _os.environ.setdefault(_k.strip(), _v.strip())

# ==================== FILE PATHS ====================
LOG_PATH         = Path("killfeed_log.csv")   # legacy CSV — kept for reference
KILLFEED_DB_PATH = Path("killfeed.db")         # primary SQLite event log

PLAYER_DB_PATH = Path("player_names.json")
LEGEND_TYPO_DB_PATH = Path("legend_typos.json")

# ==================== TESSERACT SETTINGS ====================
# Uncomment and set this if tesseract.exe is not on PATH
# TESSERACT_CMD = r"C:\Program Files\Tesseract-OCR\tesseract.exe"

# (TESSERACT_CONFIG is set at the bottom based on USE_CUSTOM_APEX_MODEL)

# ==================== STREAM CAPTURE ====================
# Streams to never watch (VOD reruns, bots, non-gameplay, etc.)
STREAM_BLOCKLIST = {
    "hiswattson247",  # VOD rerun channel
}

TWITCH_CHANNELS = {
    "faide":      "Faide",
    "sang":       "Sang",       # renamed from sang4tw
    "apryze":     "Apryze",
    "gent":       "Gent",       # renamed from gentburten
    "hiswattson": "HisWattson",
    "shivfps":    "ShivFPS",
}
STREAM_QUALITY = "best"          # streamlink quality: "best", "1080p60", "720p60"
MIN_STREAM_HEIGHT = 900          # Drop a stream outright below this vertical resolution (user call,
                                 # 2026-08-24). Previously only the squads COUNTER read was gated at
                                 # 900p while the killfeed was still OCR'd, which was poor value on
                                 # both sides of the trade. Measured over the sub-900p cohort
                                 # (7 channels, mostly 1280x720): mean victim confidence 0.387 vs
                                 # 0.529 for 900p+, i.e. BELOW the CONF_FLOOR of 0.5 that gates ELO
                                 # participation -- the average low-res row could not be rated even
                                 # when captured. Worst cases were far worse (Orioless_ 0.096 conf,
                                 # 14% of victim names with no vowel at all). They contributed just
                                 # 0.31% of all combat rows, and each cost a worker slot: median 30
                                 # combat rows per sub-900p channel against 104 for 900p+. So the
                                 # slot is worth ~3.5x more pointed at a higher-resolution stream.
                                 # Set to 0 to disable the gate and collect at any resolution.
# Decode-side frame decimation (2026-08-04): the pipeline only OCRs ~2 fps but the worker THREADS were
# decoding every 60 fps frame in-process (GIL-bound), which starved throughput to ~0.05 fps/worker
# (measured). Push an 'fps' filter into the ffmpeg subprocess so the 60->N fps decode happens OUT of
# the Python process (one ffmpeg per stream, real parallelism) and Python only ever receives N fps.
# N=2 matches FRAME_PROCESS_INTERVAL (0.5s) and the single shared-reader OCR ceiling (~13 readtext/s
# / 6 streams ~= 2/stream). Set 0 to disable (revert to `-c copy`, in-process 60 fps decode).
STREAM_DECODE_FPS = 2
FRAME_PROCESS_INTERVAL = 0.1     # seconds between processed frames per channel. Now that ffmpeg caps
                                 # delivery at STREAM_DECODE_FPS (2fps = one frame/500ms), this throttle
                                 # is redundant AND harmful at 0.5: 0.5==delivery interval aliased away
                                 # ~half the frames (a frame arriving at 499ms got rejected, next came
                                 # 500ms later). 0.1 lets every delivered frame through; supply is still
                                 # supply-capped at 2fps by ffmpeg. Was 0.5 (pre-STREAM_DECODE_FPS).
# Restored 1.0->0.5 (2026-07-15) after the GPU CRAFT detector port (EASYOCR_DETECTOR_DML, bead hy2)
# cut per-line OCR ~305->~65ms. Measured (scratchpad/throughput_harness.py, DML detector): 0.5s now
# runs peak-fight at 1.44x realtime (was 0.54x on CPU, which dropped frames in fights) -> 0.5s is
# affordable again, and 0.5s gives the full ~90% golden recall (vs ~78% at 1.0s). Finest useful
# cadence: the killfeed shows only 5 lines and a burst line can scroll off in ~1-2s, so 0.5s best
# catches fast-cycling kills. (On a non-DML machine the detector falls back to CPU torch and this
# becomes overloaded again -- lower to 1.0 there.)

# ==================== STREAMER DETECTION ====================
STREAMER_ALIASES = {
    "sang": "Sang",
    "seng": "Sang",
    "apryze": "Apryze",
    "aprize": "Apryze",
    "apryse": "Apryze",
    "faide": "Faide",
    "day 8 roller": "Faide",
    "day8roller": "Faide",
    "faide roller": "Faide",
    # Gent variations
    "gent": "Gent",
    "gentburten": "Gent",
    "twitchvgent": "Gent",
    "twitchtvgent": "Gent",
    "wwwtwitchtvgent": "Gent",
    "httpstwitchtvgent": "Gent",
    # HisWattson variations
    "hiswattson": "HisWattson",
    "hiswattson247": "HisWattson",
    "twitchvhiswattson": "HisWattson",
    "twitchtvhiswattson": "HisWattson",
    "hiswattson247twitch": "HisWattson",
    "hiswattsor": "HisWattson",
    "twitchtvhiswattsor": "HisWattson",
    "wwwtwitchtvhiswattsor": "HisWattson",
    "httpstwitchtvhiswattsor": "HisWattson",
    "hittpswwwtwitchtvhiswattsor": "HisWattson",
    # ShivFPS variations - ADD THIS
    "shivfps": "ShivFPS",
    "shiv": "ShivFPS",
    "shivfos": "ShivFPS",
    "shivfbs": "ShivFPS",
    "twitchtvshivfps": "ShivFPS",
    "twitchtvshiv": "ShivFPS",
    "wwwtwitchtvshivfps": "ShivFPS",
    "httpstwitchtvshivfps": "ShivFPS",
}

PLAYER_NAME_CORRECTIONS = {
    "shoes": "Sihess",
    "sheet": "Sihess",
    "sheess": "Sihess",
    "shes": "Sihess",
    "sheets": "Sihess",
    "shiess": "Sihess",
}



# ==================== KILLFEED COORDINATES ====================
# Killfeed coordinates per streamer
STREAMER_KILLFEED_CONFIGS = {
    "Sang": [
        {"left": 1740, "top": 332, "width": 550, "height": 41},
        {"left": 1741, "top": 375, "width": 549, "height": 33},
        {"left": 1773, "top": 410, "width": 519, "height": 40},
        {"left": 1588, "top": 451, "width": 701, "height": 37},
    ],
    "Apryze": [
        {"left": 1661, "top": 309, "width": 626, "height": 35},
        {"left": 1615, "top": 345, "width": 673, "height": 34},
        {"left": 1572, "top": 379, "width": 717, "height": 35},
        {"left": 1674, "top": 414, "width": 615, "height": 33},
    ],
    "Faide": [
        {"left": 1707, "top": 309, "width": 582, "height": 36},
        {"left": 1600, "top": 345, "width": 689, "height": 35},
        {"left": 1556, "top": 380, "width": 734, "height": 33},
        {"left": 1596, "top": 414, "width": 694, "height": 35},
    ],
    "Gent": [
        {"left": 1707, "top": 309, "width": 582, "height": 36},
        {"left": 1600, "top": 345, "width": 689, "height": 35},
        {"left": 1556, "top": 380, "width": 734, "height": 33},
        {"left": 1596, "top": 414, "width": 694, "height": 35},
    ],
    "HisWattson": [
        {"left": 1488, "top": 332, "width": 800, "height": 41},
        {"left": 1456, "top": 374, "width": 832, "height": 37},
        {"left": 1537, "top": 411, "width": 752, "height": 39},
    ],
    # ADD THIS - ShivFPS (4 lines)
    "ShivFPS": [
        {"left": 1493, "top": 333, "width": 794, "height": 38},
        {"left": 1460, "top": 372, "width": 827, "height": 38},
        {"left": 1480, "top": 410, "width": 807, "height": 38},
        {"left": 1469, "top": 449, "width": 819, "height": 40},
    ],
}
# NOTE: STREAMER_KILLFEED_CONFIGS above is never imported/used anywhere in the codebase.
# It was calibrated at 2560x1440 (right edges all land ~2287-2292px), not 1080p as the
# comment below in detect_killfeed.py once assumed. STREAMER_SEARCH_ZONES below converts
# it to resolution-independent fractions and is what detect_killfeed.py actually consumes.
# Kept here unused for reference / in case it needs re-deriving.

# Per-streamer killfeed search-zone override, as fractions of (content_width, frame_height).
# Converted from STREAMER_KILLFEED_CONFIGS (divide left/width by 2560, top/height by 1440),
# then padded: ~4% left margin, ~1.5% top margin, and bottom extended by one extra
# line-height's worth to allow growth to a 5th killfeed line. Verified against a fresh 1080p
# VOD for Apryze (2026-07-01) — converted y-range (0.200-0.337) matched the real observed
# killfeed rows (0.190-0.310) far better than the un-converted 1080p-assumed fractions did.
# Streamers not in this dict fall back to the generic _SEARCH_X_FRAC/_SEARCH_Y0_FRAC/
# _SEARCH_Y1_FRAC box in detect_killfeed.py (e.g. unconfigured/ad-hoc streamers).
# Apryze's y1_frac was tightened from the formula-derived 0.337 to 0.30 after live
# verification showed real killfeed content ending ~0.25 but a "SUB GOAL 0/20" webcam
# overlay widget starting to bleed in at ~0.303 — 0.30 leaves ~4-line headroom above the
# zone's y0 while staying below the confirmed contamination point.
# ShivFPS's x0_frac was pulled back from the formula-derived 0.530 (4% left pad) to 0.560
# (1% pad) after live verification showed the wider box occasionally catching a world-space
# ping/waypoint distance marker (e.g. "297M") that happened to sit at x~0.64 in one test
# frame. Unlike the squad-counter/FPS-diagnostic HUD (fixed screen position, see
# _HUD_EXCLUDE_ZONES in detect_killfeed.py), in-world ping markers move with camera angle and
# can't be excluded by a fixed mask — this residual risk is accepted and left to downstream
# OCR-text-plausibility filtering (e.g. PLAYER_NAME_MAX_DIGIT_RATIO already rejects
# digit-heavy garbage like "297M"), not something detection alone can fully solve. The
# left-clipping concern that motivated widening (Finding 2) was evidenced for Apryze
# specifically, not confirmed for ShivFPS, so less padding is justified here.
# Faide's y0_frac was corrected from the formula-derived 0.200 to 0.12 after live
# verification (2026-07-01 VOD spot-check) showed the converted-from-1440p top boundary was
# STILL wrong for this streamer specifically — real killfeed text ("pineappledude <GUN_ICON>
# [TKTK] MissKillaQueen0") measured at y~0.13, well above 0.200, meaning the zone was clipping
# the top line entirely (a false negative introduced by the conversion, not fixed by it).
# y1 generously widened to 0.30 to compensate for the uncertainty this discrepancy implies.
# Gent shares byte-identical calibration source data with Faide in STREAMER_KILLFEED_CONFIGS
# (literally the same 4 line entries) — this looks like it may have been copy-pasted rather
# than independently calibrated. The same y0/y1 correction is applied here as a reasonable
# inference, but UNVERIFIED — Gent's Twitch account (gentburten) no longer resolves via the
# Helix API (likely renamed/deleted), so this streamer cannot currently be live-spot-checked
# at all. Flag for re-verification if/when a working channel name is found.
# Sang's y0_frac was ALSO corrected from the formula-derived 0.216, for the same reason as
# Faide (2026-07-01 VOD spot-check): real content ("Ghostttt_KR pinged loot: [Hemlok Breach
# AR].") measured at y~0.19-0.21 (936p stream — Sang does not broadcast at 1080p), so the old
# boundary clipped it; the only region the old zone found there was empty background. This is
# now a confirmed PATTERN (2 of 3 empirically-tested streamers had this exact top-clipping
# issue), not a one-off — treat HisWattson's still-unverified 0.216 with real suspicion too.
STREAMER_SEARCH_ZONES = {
    "Sang":       {"x0_frac": 0.580, "x1_frac": 1.00, "y0_frac": 0.160, "y1_frac": 0.320},
    "HisWattson": {"x0_frac": 0.529, "x1_frac": 1.00, "y0_frac": 0.216, "y1_frac": 0.339},
    "ShivFPS":    {"x0_frac": 0.560, "x1_frac": 1.00, "y0_frac": 0.216, "y1_frac": 0.366},
}
# "Apryze" and "Gent" entries REMOVED 2026-07-02: a 155-crop hand-labeled audit found these
# hardcoded zones catching mostly non-killfeed content (Twitch chat overlay + promo carousel
# for Apryze, ping banners/stream title card/unrelated app UI for Gent) -- 67-82% garbage, not
# the "human-verified, safest" zones they were assumed to be earlier this session. Both now
# fall through to Gemini auto-calibration instead (calibrate_zone.py), which measured 87-100%
# real-content rate on every other streamer in the same audit, including ones where calibration
# itself failed and fell back to the generic box. "Faide" also removed pre-emptively: it shared
# these EXACT coordinates with Gent's broken zone (not a coincidence) but was offline all
# session so could not be independently verified -- treat with the same suspicion until tested.
# Re-add only after a fresh hand-verified spot-check, not a blind re-derivation.

# ==================== AUTO-CALIBRATION (CLAUDE VISION) ====================
# For streamers with no STREAMER_SEARCH_ZONES entry, run a bounded, self-verifying
# vision calibration loop (see calibrate_zone.py) instead of always falling back to
# the loose generic box in detect_killfeed.py. Grounded in real detect_for_stream() output —
# the vision model classifies candidate regions, it does not invent pixel coordinates from scratch.
# Vision runs on Claude (Anthropic): ANTHROPIC_API_KEY is read from .env. (The Gemini free tier
# it originally used was retired; only this classifier moved to Claude — the async OCR-correction
# queue in gemini_queue.py is a separate system and is unaffected.)
CALIBRATE_VISION_MODEL       = "claude-sonnet-5"  # Anthropic model for region classification
# Classify candidate killfeed regions with LOCAL free EasyOCR (bead n7r) instead of the paid Claude
# vision call: OCR each candidate region and keep the ones whose text matches killfeed signatures
# (<GUN_ICON>/<KILL_ICON> markers or event words like eliminated/knocked/bleed/shield/spotted). $0,
# no Anthropic-credit dependency (bead q1t), and grounded in actual detected killfeed content. Falls
# back to Claude only if this is False. Also tightens detection -> fewer lines hit the CPU recognizer,
# which is the multi-stream throughput bottleneck (bead hy2 / TesseractApexOCR-2st).
CALIBRATE_LOCAL_OCR          = True
# Re-enabled 2026-07-09 after adding the COVERAGE GUARD (see KILLFEED_TOP_MAX_FRAC below and
# _derive_zone_from_regions): candidate zones that anchor below the killfeed's fixed upper band
# (the facecam/HUD mislabel that used to drop kills) are now rejected, and zone height is capped.
# Cache was cleared so every zone re-derives with the guard.
AUTO_CALIBRATE_ZONES         = True    # Master toggle; False = generic-box-only behavior
# Live in-loop calibration: an unconfigured streamer starts on the generic box and fires ONE
# Claude classification roughly this often (only on frames that actually have killfeed candidates)
# until a clean killfeed is captured, then the tight zone is locked in live and polling stops.
AUTO_CALIBRATE_INTERVAL_SECONDS = 60   # Seconds between live calibration attempts while uncalibrated
AUTO_CALIBRATE_MAX_ATTEMPTS     = 10   # Give up for THIS run after this many attempts (caps cost
                                       # ~10 calls/streamer/day); stays on generic box and keeps
                                       # collecting. Not cached as a bypass — a fresh run (next day)
                                       # retries calibration from scratch.
# A single frame can mislead: on a sparse/empty feed the detected boxes can land on a facecam and
# be mislabeled 'killfeed'. So a zone is only LOCKED after TWO independent attempts (>= a minute
# apart) agree on an overlapping zone — a one-off mislabel won't reproduce and lock. Until then the
# streamer stays on the generic box.
AUTO_CALIBRATE_MIN_ZONE_HEIGHT_FRAC = 0.10  # Reject/ignore zones shorter than this (~3 killfeed
                                            # lines). _tighten_against_contaminants could collapse a
                                            # zone to y0+0.02 and lock the sliver FOREVER (75 of 295
                                            # cached zones were < 0.10 tall on 2026-08-09; Gild ran
                                            # 85% blank IN GAME on a 0.04-tall zone). A sliver is
                                            # strictly worse than the generic box. Enforced at:
                                            # derive/tighten, commit, AND the cache read path (which
                                            # auto-heals existing bad entries -- they fall back to
                                            # the generic box and live recalibration re-locks).
ZONE_HEALTH_BLANK_PCT             = 90  # Live zone-health monitor: a calibrated zone yielding this
ZONE_HEALTH_MIN_FRAMES            = 200 # %+ blank frames over this many frames, while the squads
ZONE_HEALTH_INGAME_WINDOW_SECONDS = 300 # HUD proved IN-GAME within this window, is a zone that
                                        # misses the feed (bad lock / streamer layout change) ->
ZONE_HEALTH_COOLDOWN_SECONDS      = 1800 # drop it + recalibrate live. Cooldown stops flapping.
AUTO_CALIBRATE_MIN_KILLFEED_LINES = 2  # Min killfeed regions in one frame for that attempt to count
AUTO_CALIBRATE_CONFIRM_OVERLAP    = 0.5  # Min y-overlap fraction between two attempts to confirm
# COVERAGE GUARD: the Apex killfeed always STARTS in the upper-right band (hand-verified zones top
# out at y0=0.216). When the vision model mislabels a facecam/HUD element as killfeed on a sparse
# feed, the derived zone anchors BELOW the real killfeed (measured mis-anchors: y0 0.28-0.42) and
# silently drops kills. So reject any candidate whose topmost killfeed region starts below
# KILLFEED_TOP_MAX_FRAC, and cap total zone height at KILLFEED_MAX_SPAN_FRAC so it can't extend
# down into the facecam. Grounded in the fixed screen position of the killfeed, which no
# classification error can move.
KILLFEED_TOP_MAX_FRAC   = 0.26   # Reject calibration if killfeed appears to start below this
KILLFEED_MAX_SPAN_FRAC  = 0.24   # Max calibrated zone height (hand-verified zones span <= ~0.20)
# Generous default zone height: kills stack DOWNWARD from a fixed top, so a quiet 1-2 line catch
# must still cover a full multi-kill burst — a too-tight y1 would silently drop later lines. y1 =
# max(observed bottom, y0 + this), then pulled up only by a contaminant actually detected below.
# ~0.16 matches the hand-verified STREAMER_SEARCH_ZONES spans (Sang 0.16, ShivFPS 0.15).
AUTO_CALIBRATE_KILLFEED_HEIGHT_FRAC = 0.17
CALIBRATION_CACHE_PATH       = Path("calibration_cache.json")  # Persisted successful auto-zones
AUTO_CALIBRATE_TIME_BUDGET   = 45.0    # Hard wall-clock ceiling (seconds) per streamer, per run
AUTO_CALIBRATE_MAX_ROUNDS    = 3       # Max propose/verify rounds before giving up
AUTO_CALIBRATE_MAX_CONCURRENT = 2      # Max ChannelWorkers calibrating via Gemini simultaneously
AUTO_CALIBRATE_PAD_X_FRAC    = 0.015   # Horizontal headroom added when deriving zone from regions
AUTO_CALIBRATE_PAD_Y_FRAC    = 0.015   # Vertical headroom added when deriving zone from regions
AUTO_CALIBRATE_RANKED_WAIT_FRAMES = 30 # Frames sampled while waiting to confirm ranked gameplay
AUTO_CALIBRATE_VERIFY_SAMPLES = 2      # Extra time-spaced re-checks of a seemingly-clean zone
                                        # before trusting it — one clean frame isn't proof a
                                        # persistent overlay (e.g. a sub-goal bar, browser
                                        # watermark) won't show up in the very next sample.
                                        # If contamination persists through the full round
                                        # budget, the streamer is bypassed (not OCR'd at all)
                                        # rather than falling back to the noisy generic box —
                                        # see calibrate_zone.py's bypass cache.

# ==================== APEX LEGENDS ====================
# Canonical legend names
APEX_LEGENDS_CANONICAL = {
    "Octane", "Bangalore", "Valkyrie", "Bloodhound", "Wraith", "Pathfinder",
    "Lifeline", "Caustic", "Mirage", "Gibraltar", "Wattson", "Crypto",
    "Revenant", "Loba", "Rampart", "Horizon", "Fuse", "Seer", "Ash",
    "MadMaggie", "Newcastle", "Vantage", "Catalyst", "Ballistic", "Alter", "Conduit"
}

# Default legend typo mappings
DEFAULT_LEGEND_TYPOS = {
    "maggies": "MadMaggie",
    "maggieb": "MadMaggie",
    "maggie": "MadMaggie",
    "magie": "MadMaggie",
    "bangaiore": "Bangalore",
    "bangalare": "Bangalore",
    "valkrie": "Valkyrie",
    "bioodhound": "Bloodhound",
    "wraich": "Wraith",
    "pathfnder": "Pathfinder",
    "lifelne": "Lifeline",
    "causitc": "Caustic",
    "mriage": "Mirage",
    "gibralter": "Gibraltar",
    "watson": "Wattson",
    "crypta": "Crypto",
    "revanant": "Revenant",
    "ramprt": "Rampart",
    "horzon": "Horizon",
    "newcastie": "Newcastle",
    "vantge": "Vantage",
    "catalst": "Catalyst",
    "balistic": "Ballistic",
    "condiut": "Conduit",
}

# ==================== PLAYER NAME SETTINGS ====================
PLAYER_NAME_MIN_LENGTH = 4
PLAYER_NAME_MAX_DIGIT_RATIO = 0.4  # reject names where >40% of chars are digits
FUZZY_MATCH_THRESHOLD = 0.85
LEGEND_FUZZY_THRESHOLD = 0.80
NAME_CONFIDENCE_THRESHOLD = 3  # Need 3+ sightings to become canonical

# ==================== EVENT TRACKING ====================
EVENT_WINDOW = 6.0  # seconds to group similar events -- was 3.0, too short relative to how long
                     # killfeed banners actually stay visible (revive sequences, queued kills),
                     # causing premature flush + re-detection of the same still-visible event as
                     # "new" (confirmed: one banner produced 109 DB rows over 44s). Still a soft
                     # window, not a guarantee -- db_log.py's DEDUP_WINDOW_SECONDS is the real
                     # safety net at the DB layer.

# ---- Persistence-aware icon vote (kill/knock) — see DESIGN_persistence_aware_icon_vote.md ----
# All default OFF: the merge layer keeps the legacy per-marker split until thresholds are
# calibrated on labeled data (per-read icon distributions are not in the DB). Do NOT enable on a
# real run without the calibration step in the design doc.
ICON_VOTE_ENABLED   = False  # Layer 1: merge kill/knock reads of one line, decide label by vote
ICON_KILL_MIN_RUN   = 3      # contiguous kill-icon reads required to call a merged line a Kill
ICON_KILL_MIN_FRAC  = 0.50   # kill-icon reads as a fraction of the merged line's marker-reads
ICON_VOTE_LOG       = True   # instrument: log per-flushed-track icon tallies (safe with vote off)
STICKY_CHAIN_MERGE_TYPES = False  # Layer 2: key db_log sticky chain by name-pair, not event_type

# ---- Same-frame kill/knock pair detection (killfeed_pairs.py, bead 6ph) ----------------------
# When a KNOCK row and its later FINISH row for one attacker+victim are BOTH on screen in the same
# frame, they can be told apart with no threshold at all: the killfeed lists newest first, so the
# upper row is the kill. Every previous fix here failed because a threshold learned on one stream
# does not transfer (absolute gap 61%, per-stream Otsu 60%, even a cheating per-stream oracle 67%,
# all against a 52% baseline). Comparing two rows of ONE frame holds resolution, bitrate, UI scale
# and weapon width constant by construction, so the comparison is relative and needs no tuning.
#
# Same log-then-enable staging as the icon vote above: measure first, flip last.
PAIR_DETECT_ENABLED  = True   # run the detector (inert while PAIR_VERDICT_ENABLED is False)
PAIR_VERDICT_LOG     = True   # instrument: log each pair and whether it agrees with the icon label
# ENABLED 2026-08-28 at user direction. Measured gate BEFORE flipping: over the 24h since the
# polarity correction the verdict agreed with the icon-derived label on 90 of 99 rows (91%), up from
# 3-5% pre-flip, and BOTH orientations now appear (Kill/Kill 46, Knock/Knock 44) where previously
# only marker-differing pairs could reach the DB at all.
#
# Blast radius is small and bounded: coverage is ~4.3% of combat rows and 91% of verdicts already
# match, so at flip time only 14 of 3,423 combat rows (0.41%) actually change -- 12 Kill->Knock and
# 2 Knock->Kill. Kill->Knock REMOVES a phantom elimination from ELO; Knock->Kill adds one.
#
# CAVEAT KEPT ON THE RECORD, not resolved: the same-frame ORDER rule this applies (upper row is the
# finish, killfeed_pairs.UPPER_ROW_IS) is still unproven on its own merits -- 1 of 2 on the only
# golden data with verifiable screen order. The 91% validates the POLARITY correction, which is a
# different claim. Coverage also remains biased while SAME_FRAME_MERGE_GUARD is a no-op for
# identical-text pairs (its fallback keys the new track by the line's own text, so same-marker pairs
# still merge and self-cancel). Fixing that guard is what makes the agreement number honest.
#
# REVERT: set back to False and restart ocr.py. Stored pair_verdict values are unaffected either
# way -- the column is written regardless of this flag, so history stays auditable.
PAIR_VERDICT_ENABLED = True   # APPLY the verdict to event_type

# Two killfeed lines detected in ONE frame are two different events and must never share a track.
# find_recent_match keys the tracker on text alone, so a knock and its own finish -- which read
# near-identically, differing only by the icon marker -- silently collapse into one event. The
# marker check at ocr.py:481 is a partial guard, but it leans on the very icon signal measured to
# flip on 74% of lines, so it fails often and in both directions (it also SPLITS one physical row
# into two tracks when the marker flickers). Separate kill switch from PAIR_VERDICT_ENABLED because
# this changes track IDENTITY (and so read_count and dedup), not classification.
#
# ENABLED 2026-08-26. Turning this on is a PREREQUISITE for measuring the pair verdict at all, not a
# follow-up: with it off, two same-frame rows whose markers agree merge into one track, both of the
# pair's signals land on that single track, killfeed_pairs.resolve sees Kill and Knock together and
# abstains -- so the only pairs that ever reach the DB are the marker-DIFFERING ones, which disagree
# with the icon by construction. That made the first agreement reading (0 of 45) structurally
# guaranteed rather than evidence. Blast radius measured on the golden game: 281 tracks -> 294 with
# all 1110 reads still accounted for; of 19 new tracks 15 are ShieldBroken banners, 3 are real
# killfeed lines previously absorbed into a neighbour's track (the bug), 1 other.
#
# FALLBACK COLLISION FIXED 2026-08-28. As first shipped the guard was a NO-OP for the very case it
# was built for. A line whose best track was claimed opens its own track keyed by its OWN TEXT -- so
# two IDENTICAL-text lines in one frame (a knock and its finish, which read the same whenever the
# detector gives both rows the same marker, i.e. on the ~40% of knocks where it misses the glyph)
# both fell through to the same key and merged straight back. Proven synthetically: guard ON still
# produced ONE track for an identical-text pair. That is why pair coverage sat at ~4% and why
# verdicts only ever appeared where the marker already differed -- exactly where the icon was
# already working, and never where it failed.
# The fallback now disambiguates against keys already taken THIS FRAME with a zero-width-space
# suffix (tracker identity only; emitted text comes from pick_best_variant, so it never reaches
# raw_text or the DB). Re-measured on the golden game: 294 -> 295 tracks, 1110 reads still fully
# accounted for, nothing lost. The single new track is an identical-text ShieldBroken pair.
SAME_FRAME_MERGE_GUARD = True
# Stem-aware multikill guard: when sticky suppression would drop an ELO row, KEEP it if its victim
# shares a kept victim's alpha-stem but has clearly different digits (a default-name multikill like
# gibraltar2127 vs gibraltar1619 -- one attacker beaming two different default-named players fast).
# Measured (scratch/measure, 2026-07-10): re-admits only 3 rows on run2 (keeps 99.7% of
# sticky-catching) while protecting the genuine multikill. Off by default: plain cap=2 is the
# validated baseline; residual risk is a number-garbling sticky whose victim-digits jitter (leaks
# ~1 row per distinct garble). See db_log._distinct_default_name_victim.
SAME_VICTIM_GUARD = False

# ---- Line identity: screen position + first appearance (bead 8a8) ----------------------------
# Nothing in the pipeline could tell "a genuinely NEW killfeed line appeared" from "the same line
# was read again": event_tracker stores only (time, text), and events.timestamp is the track's
# LAST-seen time at flush, so both cases look identical. That is why the user's 8-second repeat
# rule ("a second line for the same pair within 8s is the finish") measured as pure noise -- the
# true-finish marker shape occurred on 44.6% of victims who were NEVER finished vs 43.0% of those
# who were, and backwards marker transitions were as common as forwards ones. What the window was
# actually picking up is marker flicker on ONE line.
#
# The missing primitive is position. Apex lists the killfeed newest-at-TOP and pushes existing rows
# DOWN, so for one physical line the region top is NON-DECREASING over its life. That gives three
# threshold-free tests once the data exists: a re-read keeps its slot; a new line appears ABOVE a
# still-live one; and top_min < top_first is proof the tracker merged two different lines.
#
# This stage only RECORDS. It changes no classification, no track identity, no row count and no
# read_count -- replay_tracker --compare must print IDENTICAL. The rule that consumes it lands
# separately, with its own enable flag, once there is data to test it against.
LINE_POSITION_TRACK = True   # carry per-track position + first-seen to the flush and persist them
LINE_POSITION_LOG   = True   # ANOMALY-ONLY: log merged tracks (top_min < top_first). Gated like the
                             # icon-vote log so it costs a few lines per worker-hour, not per flush.

# ---- ELO rebuild window (bead 6ph) -----------------------------------------------------------
# killfeed.db spans the 2026-08-27 kill/knock POLARITY FLIP. Rows written before it used the
# inverted mapping: their 'Kill' rows are predominantly KNOCKS (on the provable subset ~63% of
# knocks were typed Kill) and their real kills sit in 'Knock', which never reaches ELO. Rating the
# whole DB therefore rates a corpus built largely on knocks.
#
# Re-labelling history from raw_text IS deterministic -- 100% of pre-flip rows still carry their
# marker token -- but it cannot undo suppression that already ran under the old labels: db_log caps
# sticky chains at STICKY_ELO_CHAIN_MAX_ROWS=2 for Kill/BleedOut and STICKY_CHAIN_HARD_CAP=8 for
# everything else, so pre-flip real kills were collected under the LENIENT cap. Re-labelling them
# would admit rows the strict cap would have suppressed: measured 2,159 same-pair chains over cap
# carrying 3,388 excess rows, a ~8.9% inflation of the Kill population. Suppressed rows were never
# written, so no offline pass can reconstruct them.
#
# So the window is cut instead: a single-polarity, correctly-suppressed corpus, at the cost of
# discarding history. Per the standing preference -- fix forward, delete old data once the new
# collection is trusted -- the old rows are to be purged later rather than re-labelled.
#
# Set to "" to rate the entire DB again (the pre-2026-08-27 behaviour).
ELO_REBUILD_SINCE = "2026-08-27 00:17:47"   # the flip boundary; commit e5298f5

SAVE_INTERVAL = 30  # Save database every 30 seconds
STREAMER_CHECK_INTERVAL = 60  # Check streamer name every 60 seconds

# ==================== OCR PREPROCESSING ====================
BRIGHTNESS_THRESHOLD = 180  # Threshold for isolating bright text
EMPTY_LINE_VARIANCE = 50  # Variance threshold for empty lines
MIN_TEXT_LENGTH = 8  # Minimum text length to not be noise
MIN_ALPHA_RATIO = 0.6  # Minimum alphanumeric ratio

# ==================== COMMON WORDS ====================
# Words to filter out from player names
COMMON_WORDS = [
    "spotted", "pinged", "enemy", "reviving", "care", "package",
    "broken", "bleed", "out", "shield", "dibs", "extended", "light",
    "mag", "level", "suggested", "location", "canceled", "ping",
    "revealed", "enemies", "map", "audio", "here", "you", "the", "ring",
    "word", "meow", "containing", "eliminated", "leader", "kill", "new",
    "with", "kills", "looted", "that", "contained", "has", "been", "champion",
    "are", "and", "guy", "looking", "people", "compromise", "compromised",
    "lacation", "focation", "area", "over", "defend", "avoid", "this",
    "looting", "from", "full", "beam", "for", "ane", "tee", "ees", "since", "ram",
    # ADD THESE:
    "fridge", "samsung", "subscribe", "crafting", "ready",
    "fall", "spotted", "akimbo", "heavy", "rounds", "elevator", "music",
    "connoisseur", "connnissaiir", "lonnolsseur",  # Typos
    "upgrades", "upgrade", "materials", "items", "supply",
    "directly", "clearly", "getting", "gettingt", "pushed",
    # Game notifications that slip through as player names
    "killer", "lvl", "knocked", "finisher", "squad", "teammate",
    # Ping misparse artifacts
    "shit", "haqqn", "haqqq",
    # Ping notification words ("Attack here", "Defend here", etc.)
    "attack", "hitted", "defend", "watch",
    # OCR noise fragments (not valid player names)
    "tion", "elem", "epher", "headshot", "unreadable", "stream", "gettingshotun",
]

# ==================== OCR TYPO CORRECTIONS ====================
TYPO_MAP = {
    "shiald": "shield",
    "shieid": "shield",
    "shietd": "shield",
    "shiiald": "shield",
    "shigi": "shield",
    "shisit": "shield",
    "shigld": "shield",
    "brpken": "broken",
    "braken": "broken",
    "brnken": "broken",
    "brokan": "broken",
    "enpmy": "enemy",
    "enomy": "enemy",
    "ehemy": "enemy",
    "enamy": "enemy",
    "anenemy": "an enemy",
    "ananemy": "an enemy",
    "ansnemy": "an enemy",
    "aneriemy": "an enemy",
    "spottedansnemy": "spotted an enemy",
    "spottedan enemy": "spotted an enemy",
    "spottedanenery": "spotted an enemy",
    "spottedanenen": "spotted an enemy",
    "spottedanenamy": "spotted an enemy",
    "spottedaneriemy": "spotted an enemy",
    "spottedananemy": "spotted an enemy",
    "spottedanenem": "spotted an enemy",
    "spatted": "spotted",
    "spottad": "spotted",
    "pingedtoot": "pinged loot",
    "pingedloot": "pinged loot",
    "suggestedalocation": "suggested a location",
    "suggesteda location": "suggested a location",
    "suggestedalacation": "suggested a location",
    "suggestedalecation": "suggested a location",
    "suggestedalocatian": "suggested a location",
    "suggestedalocatiom": "suggested a location",
    "suggasteda": "suggested a",
    "sugdsted": "suggested",
    "suiggesteda": "suggested a",
    "donotreviveme": "do not revive me",
    "donctreviveme": "do not revive me",
    "itisnotsafe": "it is not safe",
    "itisnot safe": "it is not safe",
    "bleedqut": "bleed out",
    "bleedgut": "bleed out",
    "bleeddut": "bleed out",
    "bleeddout": "bleed out",
    "blaedout": "bleed out",
    "bieedout": "bleed out",
    "blsedout": "bleed out",
    "ieleed": "bleed",
    "revealedenemies": "revealed enemies",
    "enemyaudio": "enemy audio",
    "enemyaudiohere": "enemy audio here",
    "reviwing": "reviving",
    "pingedloot": "pinged loot",
    "pingedtoot": "pinged loot",
    "pingedtont": "pinged loot",
    "pingedioont": "pinged loot",
    "pingedlant": "pinged loot",
    "pingedlook": "pinged loot",
    "pingedfoat": "pinged loot",
    "pingedioat": "pinged loot",
    # "upgrades" OCR variants (crafting notification leaking as attacker name)
    "upgaoes": "upgrades",
    "upgr40es": "upgrades",
    "urga0e5": "upgrades",
    "upgr4065": "upgrades",
    "urga1065": "upgrades",
    "uffgaoes": "upgrades",
    "upgr4oes": "upgrades",
    # "spotted" OCR variants
    "skyted": "spotted",
    "skyed": "spotted",

}

# ==================== TEMPORAL CLUSTERING ====================
TEMPORAL_WINDOW = 10.0  # seconds - names within this window get higher tolerance
TEMPORAL_THRESHOLD = 0.70  # Lower threshold for recent names (vs 0.85 default)

# ==================== CUSTOM TESSERACT MODEL ====================
USE_CUSTOM_APEX_MODEL = False

if USE_CUSTOM_APEX_MODEL:
    TESSERACT_CONFIG = "--oem 3 --psm 7 -l apex"
else:
    TESSERACT_CONFIG = "--oem 3 --psm 7 -l eng"

# ==================== SQUADS-LEFT / OBSERVED PLACEMENT (bead hmz) ====================
# Read the top-right 'N SQUADS LEFT' HUD to observe placement directly instead of inferring it from
# kill-order (match_detector.get_player_survival). Reader validated 6/6 on fresh frames (detect_squads).
# Currently LOG-ONLY: it tracks the per-stream squads-left time series so the monotonic-decrease
# behavior and killfeed correlation can be validated live before wiring placement into the ELO engine
# (that step also needs the squad-wipe boundary from bead 0ef).
SQUADS_TRACK_ENABLED          = True
SQUADS_TRACK_INTERVAL_SECONDS = 8        # per-stream cadence; bounds the extra OCR cost
SQUADS_MIN_FRAME_HEIGHT       = 900      # skip squads reads below this vertical res (720p etc.): the
                                         # small HUD counter OCRs too poorly on low-res streams to trust
                                         # (verified: a 720p 'N SQUADS LEFT' reads as '81sobs LeRT'),
                                         # and a false decrement corrupts an ELO placement.

# Observed match-boundary detection via screen-text (detect_game_state, bead 0ef). Piggybacks the
# squads-left read: ONLY when read_squads_left returns None (i.e. between matches -- no in-match HUD)
# does ocr.py run the screen-text 'begin' detector, so active-match frames pay zero extra OCR. When
# a pre-drop screen ('SQUAD RANK DISTRIBUTION' / 'NOW SELECTING') is confirmed for
# GAME_STATE_BEGIN_MIN_READS consecutive reads, a game_begin boundary is persisted to
# killfeed.db match_boundaries. Log/persist-only for now; match_detector consumes it later (C5).
GAME_STATE_TRACK_ENABLED       = True
GAME_STATE_BEGIN_MIN_READS     = 2       # consecutive confirmations before committing a begin boundary
                                         # (real begin screens persist minutes; kills a 1-frame blip)
GAME_STATE_LOBBY_MIN_READS     = 1       # lobby commits on ONE read (review 2026-08-21): at the 45s
                                         # cadence a 45-70s fast-requeue lobby sit usually fails a
                                         # 2-read confirm (an unknown read resets the counter, so the
                                         # first read must land in the visit's first ~15s), silently
                                         # losing the lobby cut AND the anti-stitch veto -- letting
                                         # consecutive games glue back together. Same precedent as
                                         # GAME_STATE_END_MIN_READS=1: the lobby detector needs >=2
                                         # anchors incl. a strong one (CHALLENGES/LOCKER/STORE),
                                         # ~never OCR'd mid-game, and the _in_lobby latch dedups.
GAME_STATE_TRACK_INTERVAL_SECONDS = 45   # own cadence for the begin/lobby screen OCR (independent of
                                         # the 8s squads cadence). Begin screens persist minutes, so
                                         # 45s confirms in ~90s worst-case at BEGIN_MIN_READS=2 while
                                         # staying cheap over a long select screen (20 min would be
                                         # ~600 reads at the 8s squads cadence). Short LOBBY visits
                                         # are covered by GAME_STATE_LOBBY_MIN_READS=1 above.
GAME_STATE_END_INTERVAL_SECONDS = 10     # cadence for the post-match SUMMARY end-screen OCR. Runs
                                         # INDEPENDENTLY of the squads gate (the end screen appears while
                                         # the streamer may still be spectating, squads readable) so it
                                         # needs its own throttle. Tighter than the begin cadence:
                                         # a fast requeue can leave the summary up only a few seconds.
GAME_STATE_END_MIN_READS       = 1       # confirmations before persisting a game_end. 1 is safe here:
                                         # the two-stage read (bottom-bar gate + >=2 of 6 anchors) is a
                                         # 5-anchor-strong signal on the real screen and 0 mid-game, and
                                         # the _in_end latch prevents duplicates. Waiting for 2 reads
                                         # (~20s at the 10s cadence) would miss fast-requeue wins -- the
                                         # exact case this work targets. Latch still needs 2 ABSENT reads
                                         # to clear, so a single dropped read can't cause a re-emit.
WORKER_MAX_UPTIME_SECONDS         = 86400  # daily self-restart. The worker process degrades with
                                           # uptime: after 4 days it held 171 threads (rotation churn
                                           # leaves lingering dead-worker threads) and frame
                                           # throughput had HALVED hour-for-hour. Clean exit ->
                                           # supervisor respawns in 10s -> startup reaper collects
                                           # the orphaned rebuilder. Bounds any slow leak.
WORKER_RESTART_DEFER_MAX_SECONDS  = 1800   # the daily restart DEFERS while any worker's endgame
                                           # window is armed (<=5 squads left: a CHAMPION banner
                                           # could air during the ~2min respawn blackout and the
                                           # win would be missed) -- but never beyond this extra
                                           # allowance, so the recycle always happens.
RANKED_RECHECK_INTERVAL_SECONDS   = 90   # mid-session ranked-badge recheck cadence. The startup gate
                                         # never re-ran, so a streamer switching to Mixtape/TDM kept
                                         # feeding respawn kills into the BR survival ELO (measured
                                         # 5.1% of era kills, 2026-08-10). Sampled ONLY on kill-active
                                         # frames (in-game HUD present; lobby/menu frames prove
                                         # nothing about mode).
RANKED_RECHECK_FAILS_TO_DROP      = 3    # consecutive failed rechecks (>=3min of unranked-looking
                                         # active play) -> drop this streamer and rotate to another.
                                         # One occluded/odd frame never drops; success resets.
RANKED_MODE_DROP_COOLDOWN_SECONDS = 1800 # don't re-pick a mode-dropped streamer for this long (they
                                         # usually run several Mixtape games; re-check in 30min).
SPECTATE_ZONE_Y1_EXTEND        = 0.15    # while dead-spectating, extend the killfeed search zone's
                                         # BOTTOM edge by this fraction of frame height (capped at
                                         # the generic box's 0.52). The spectate chrome (LIVE/
                                         # SUMMARY + SPECTATE/SQUAD bars) pushes the killfeed down
                                         # ~0.10-0.12; tight calibrated zones (232/298 cached have
                                         # y1 < 0.40) otherwise clip most spectated kills -- which
                                         # are REAL same-lobby kills that belong in the match.
VICTORY_CHECK_INTERVAL_SECONDS = 2       # cadence of the CHAMPION victory-banner check while the
                                         # endgame window is armed (squads <= ENDGAME_BURST_SQUADS_
                                         # THRESH). The banner shows ~5-10s on the winner's screen
                                         # at the winning kill -- BEFORE the skippable RP summary,
                                         # which is why summary-based win detection caught ~1 in 20
                                         # wins (5 CHAMPIONS rows in 6 days across ~25 pred streams).
                                         # Single-read latch with no retry, so 2s guarantees >=2
                                         # attempts on the shortest banner (the 4s throughput trim
                                         # left worst-case ONE -- reverted, review 2026-08-21).
                                         # Endgame-gated, so the OCR cost stays bounded.
SPECTATE_HEARTBEAT_SECONDS     = 30      # while dead-spectating, persist a 'spectate' continuity row
                                         # to match_boundaries this often. Spectating = still INSIDE
                                         # the current game, but the squads state machine is gated
                                         # during spectate, so without these rows a death->spectate->
                                         # respawn cycle leaves a 400s+ hole in the continuity trail
                                         # and the gap cut fires mid-game (2026-08-09: 22 of 52
                                         # same-streamer 180-600s-gap pairs were ONE game split in
                                         # two). match_detector's corridor stitcher bridges lulls
                                         # spanned by spectate rows. 30s beats the stitcher's needs
                                         # (the end-screen check runs every 10s while spectating).
GAME_STATE_MIN_FRAME_HEIGHT = 720        # min height for the begin/end SCREEN-text reads. Much lower
                                         # than SQUADS_MIN_FRAME_HEIGHT (900): the squads COUNTER is a
                                         # tiny HUD glyph that needs 900p, but the begin/end BANNERS
                                         # ('SQUAD RANK DISTRIBUTION', 'NOW SELECTING') are large and
                                         # OCR cleanly well below it (validated: crisp text + correct
                                         # 'unknown' on a 1536x864 menu). Extends boundary coverage to
                                         # the ~19% of streams that are sub-900p (which otherwise have
                                         # NO signal and stay on the gap-90 fallback).
# Continuity heartbeat: even when the squads-left value doesn't CHANGE (steady at N for minutes),
# persist a squads_read row this often so match_detector can distinguish "counter held across this
# kill-lull -> ONE game" from "no reads at all". Without it the continuity trail has holes exactly
# where segmentation needs it.
SQUADS_READ_HEARTBEAT_SECONDS  = 60

# ==================== V2 CONFIG ====================
SAVE_CROPS = True                        # Enable crop saving during live capture
CROP_OUTPUT_DIR = Path("crops")           # Root dir; streamer subdirs created automatically
CROP_DEDUP_WINDOW = 30.0                  # Seconds within which duplicate crops are suppressed
CROP_PHASH_THRESHOLD = 8                  # Max Hamming distance to consider two crops identical

# ==================== MATCH-BOUNDARY FRAME CAPTURE (data collection) ====================
# Matches are currently segmented purely by a kill-event time gap (see match_detector.GAP_SECONDS),
# which over-fragments real games during long lulls (looting/rotating with no kills). The plan is
# to instead detect actual game-UI state transitions -- "YOUR SQUAD HAS BEEN ELIMINATED", the
# post-match placement/summary screen, the main lobby/menu -- as ground-truth match boundaries.
# No classifier exists for these yet; this is step 1, collecting raw full-frame examples to look at
# before designing one (OCR keyword search vs extending calibrate_zone.py's Claude vision
# classifier -- undecided, see KNOWN_ISSUES.md / bd issue for match-boundary detection).
SAVE_BOUNDARY_FRAMES = False                      # Master toggle for this capture step
# Re-enabled 2026-07-31 (bead 0ef end-screen work): collecting END / placement-summary screen
# exemplars, which the earlier runs never caught (they're transient) -- needed to tune+validate the
# end/placement detector in detect_game_state. TEMPORARY: disable + restart once enough are captured.
BOUNDARY_FRAME_INTERVAL_SECONDS = 20              # Per-streamer cadence; keeps disk/volume bounded
BOUNDARY_FRAME_DIR = Path("boundary_frames")      # Root dir; streamer subdirs created automatically

# ==================== ENDGAME BURST FRAME CAPTURE (win-screen collection, bead 0ef) ====================
# The end/Victory/placement screen is nearly never captured (4 game_end rows vs 207 squads_reset = 2%)
# because _process_game_state only runs when the squads HUD read FAILS, self-gates to 30s, and its
# anchors were tuned on a LOSS exemplar. Before we can detect the WIN screen we need real exemplars of
# what it OCRs as through the killfeed model -- which we have zero of. So: when the squads counter is
# read low (<=THRESH, i.e. the final fight), burst-save full frames every few seconds for a short
# window to catch the 2->1 wipe, the Victory/Champion banner, and whether the counter is even readable
# at the end. TEMPORARY collection toggle (like SAVE_BOUNDARY_FRAMES): disable + restart once enough
# win screens are captured and the detector is tuned on them.
SAVE_ENDGAME_BURST_FRAMES       = False            # Master toggle for the low-squads burst capture.
                                                   # OFF 2026-08-12: exemplar collection served its
                                                   # purpose (5.5k frames; win detector built+validated
                                                   # from them). The endgame WINDOW still arms (it gates
                                                   # the CHAMPION victory check) -- this only stops disk.
ENDGAME_BURST_SQUADS_THRESH     = 5                 # arm the endgame window when a squads read is <= this.
                                                    # 3->5 (2026-08-12): endgame squads commits are flaky
                                                    # (fights/overlays), and 2 of the 3 known wins had NO
                                                    # <=3 read in the prior 150s -- the window never armed
                                                    # and the CHAMPION check never ran. <=5 arms minutes
                                                    # earlier; re-arms keep it alive to the final kill.
ENDGAME_BURST_SECONDS           = 180              # window length after each triggering low read
                                                   # (120->180: from 5 squads to the win can run minutes;
                                                   # each new low read re-arms, this bridges read droughts).
ENDGAME_BURST_INTERVAL_SECONDS  = 2.5              # per-frame cadence within the burst (catch transients)
ENDGAME_BURST_DIR = Path("endgame_frames")         # Root dir; streamer subdirs created automatically

# Save the exact frame when the SUMMARY end-screen detector fires (bead 0ef). The death-recap/summary
# screen carries the streamer's OWN placement + K/A/RP for EVERY game (win or loss), but it's shown
# only briefly before the streamer flips to the LIVE/spectate tab, so the low-squads burst usually
# misses it. Capturing at detection time guarantees a real recap frame per game_end -- needed to
# validate/tune the MATCH PLACEMENT read region (often webcam-occluded on the right). TEMPORARY
# collection toggle; disable once the placement region is validated across streamers.
SAVE_END_SCREEN_FRAMES = False   # OFF 2026-08-12: recap exemplar collection served its purpose.
END_SCREEN_FRAME_DIR = Path("endgame_frames/_recap")  # flat dir: <streamer>_<epoch>.jpg

# ==================== EASYOCR ====================
USE_EASYOCR = True                       # Use EasyOCR (CRAFT + CRNN) as the primary local OCR engine
EASYOCR_LANGUAGES = ['en']               # Languages for EasyOCR reader (add 'ko', 'ja' if needed)
EASYOCR_GPU = True                       # Use GPU if available; auto-falls back to CPU
EASYOCR_GAP_THRESHOLD = 80               # Horizontal pixel gap to insert <GUN_ICON> between words
EASYOCR_CUSTOM_MODEL_DIR = Path("models/easyocr_custom")  # Path to user_network_directory containing apex.pth
# Run the CRAFT text DETECTOR (87% of per-line OCR cost) on the GPU via onnxruntime-directml instead
# of CPU torch (bead hy2). Measured 13-26x on the detector / ~6-7x per line, numerically identical to
# torch (1.8e-07). Auto-falls back to the stock torch CRAFT if DirectML or the onnx model is
# unavailable (see craft_onnx.install_dml_detector) -- so it's safe to leave True on non-DML machines.
EASYOCR_DETECTOR_DML = True
EASYOCR_CRAFT_ONNX = EASYOCR_CUSTOM_MODEL_DIR / "craft.onnx"  # generated at first run; models/ gitignored
# EasyOCR dynamic-int8-quantizes the recognizer (VGG+BiLSTM+CTC) by default. MEASURED on this AMD CPU:
# int8 is ~2-3x SLOWER than fp32 (its fbgemm int8 kernels are Intel-VNNI-oriented; the quantized LSTM
# especially regresses on Zen), for equal-or-better accuracy (golden recall/prec identical, attacker
# +1). So we DISABLE quantization: fp32 recognizer = ~2.1x faster per line (96->45ms), the biggest
# lever on the multi-stream (CPU-recognizer-bound) throughput ceiling. Set True only if a future
# CPU/backend actually accelerates int8 (re-measure with scratchpad/recog_quant_validate.py).
EASYOCR_RECOGNIZER_QUANT = False
# Cap torch CPU intra-op threads. Torch's default (= physical cores, 8 here) means each of N concurrent
# stream-worker threads spawns 8 -> N*8 threads oversubscribe 16 cores and CRUSH multi-stream OCR
# throughput. MEASURED (scratchpad/concurrency_threads.py): aggregate lines/s at default-8 vs 2 =
# 27->61 (6 workers, 2.25x) / 33->54 (4 workers, 1.66x). 2 is the sweet spot across 4-6 workers
# (near-optimal multi-stream; single-stream cost trivial 48->53ms, and single-stream isn't the
# bottleneck). Set 0 to leave torch's default. Applied once at reader init.
EASYOCR_TORCH_THREADS = 2

# ==================== PREDATOR LEADERBOARD REFRESH ====================
# apex_ranked_leaderboard.csv (ground truth of current Predator names, seeded as protected
# 'pro' entries at pipeline start) is refreshed from apexlegendsstatus.com by
# update_leaderboard.py. The site sits behind Cloudflare, which permanently blocks headless
# browsers -- the refresh drives a HEADED Edge window for ~10-15s. With auto-refresh on,
# ocr.py runs the (age-gated) refresh at startup, right before pro seeding; a stale or
# failed scrape falls back to the existing CSV and never blocks the pipeline.
LEADERBOARD_AUTO_REFRESH   = True
LEADERBOARD_MAX_AGE_HOURS  = 24     # refresh only when the CSV is older than this

# Auto-rebuild elo.db from killfeed.db on a timer while the pipeline captures (elo_autorebuild.py).
# Launched as a child subprocess at startup and terminated on shutdown. Hybrid cadence: a fast
# cached-merge rebuild every ELO_AUTOREBUILD_INTERVAL seconds, a full dedupe re-cluster every
# ELO_AUTOREBUILD_CLEAN_EVERY cycles (~hourly at 600s). Each rebuild atomically swaps into elo.db
# so the API never serves an empty board.
ELO_AUTOREBUILD            = True
ELO_AUTOREBUILD_INTERVAL   = 600    # seconds between rebuild starts
ELO_AUTOREBUILD_CLEAN_EVERY = 6     # every Nth cycle is a full dedupe re-cluster

# Knock vs kill distinction. POLARITY CORRECTED 2026-08-27 (commit a8b8fca): the small RED glyph
# in the icon gap marks a KNOCK -- it is the down-arrow, not an elimination skull. The 2026-07-04
# reading was backwards, and the crops KNOWN_ISSUES.md cited for it are falsified there.
# (A separate ORANGE circular badge marks the kill leader on either line type -- not a kill
# signal, and detect_kill_skull already rejects it.) When the EasyOCR path has the original color
# crop, it checks each icon gap for that glyph and emits <KILL_ICON> instead of <GUN_ICON>. The
# TOKEN NAME IS HISTORICAL and deliberately NOT renamed: it appears in live OCR output, committed
# golden JSONL, crops/, and months of events.raw_text.
#
# With this flag on, parsers.py maps GLYPH lines to event_type='Knock' and PLAIN gap lines to
# 'Kill'; match_detector/elo consume only 'Kill'/'BleedOut'.
#
# Proof (tools/golden/bleedout_polarity.py, no labels involved -- a player who bleeds out was
# knocked and never finished, so the earlier line for that victim is a knock by definition):
# 782 rows proven to be knocks carry the glyph 63.3% of the time vs a 33.1% base rate over 60,512
# combat rows; the matched control (same bleed-outs, non-matching victim, same streamer + window,
# n=5520) lands at 29.5%, i.e. the base rate.
#
# CAUTION: detect_kill_skull's fail-safe bails to "no glyph" on ambiguity. That used to mean
# 'Knock' (harmless, never fed ELO); it now means 'Kill' and DOES feed ELO, so detector misses
# manufacture phantom eliminations. See the notes at ocr.py:detect_kill_skull.
#
# Only meaningful for the EasyOCR path -- TrOCR/Tesseract paths never emit <KILL_ICON>, so leave
# this False if reverting to those engines or every kill would be classified as a knock.
KNOCK_KILL_DISTINCTION = True

# ==================== TROCR (DISABLED) ====================
USE_TROCR = False                        # Use fine-tuned TrOCR instead of Tesseract (DISABLED)
TROCR_MODEL_PATH = Path("models/trocr_apex")  # Path to saved fine-tuned model + processor
TROCR_CONF_THRESHOLD = 0.30              # Min mean per-token confidence to accept TrOCR output (0–1)
SAVE_NOISE_CROPS = True                  # Save noise/low-conf crops for negative training examples
NOISE_CROP_OUTPUT_DIR = Path("crops_noise")  # Root dir for noise crops

# ==================== KILLFEED DETECTION ====================
DETECT_N_FRAMES          = 60    # Frames to sample per detection attempt (~1s at 60fps)
DETECT_BRIGHTNESS_THRESH = 190   # Pixel grayscale value to count as "bright text" (0-255)
DETECT_MIN_LINES         = 1     # Minimum detected lines to consider detection successful
DETECT_MAX_ATTEMPTS      = 50    # Hard cap on detection attempts before giving up and rotating

# ==================== RANKED DETECTION ====================
RANKED_ONLY_CROPS        = True   # Only save crops when a ranked badge is detected
RANKED_MIN_SAT_FRAC      = 0.05   # Min fraction of badge region with saturated pixels
RANKED_STREAMS_ONLY      = True   # Skip OCR while streamer is not in a ranked game
RANKED_CHECK_FRAMES      = 3      # Frames sampled per ranked check during detection
RANKED_NOT_RANKED_WAIT   = 120    # Seconds to wait when not in ranked before retrying
RANKED_NOT_RANKED_STREAK = 3      # Consecutive not-ranked checks before waiting
RANKED_MAX_WAIT_CYCLES   = 5      # Max wait cycles before giving up and rotating to next streamer
NOT_INGAME_DROP_STREAK   = 3      # Consecutive rank-gate samples that found ZERO in-game frames before
                                  # dropping this streamer immediately (2026-08-24). Distinct from the
                                  # not-ranked streak above: zero in-game frames means the streamer is
                                  # not in a MATCH at all (sat in lobby/menus the whole sample), which
                                  # the slow streak+wait path only resolves after RANKED_NOT_RANKED_WAIT
                                  # x RANKED_MAX_WAIT_CYCLES = 10 min of paid decode. Measured: the
                                  # 10 dead-air streamers burned 41.8% of wall time warming up vs 3.4%
                                  # for healthy ones; Slottingss spent 209 wall min for 66 decode min.

# Master/Predator-only collection (bead 2mo). When True, the ranked-stream gate additionally requires
# the streamer to be MASTER or PREDATOR (badge colour: purple / red -- see rank_gate.py), classified
# ONCE per day per streamer from IN-GAME frames and cached (rank_cache.json). Below-Master streamers
# are re-checked the next day (they may rank up). Requires RANKED_STREAMS_ONLY.
MASTER_PRED_ONLY         = True   # Only collect Master/Predator streamers
MASTER_PRED_MAX_FRAMES   = 40     # Frames to sample per daily classification before giving up
MASTER_PRED_MIN_INGAME   = 3      # In-game frames (squads-HUD present) needed to decide a tier
# Debug: save each classified streamer's badge crop + red/purple fractions to rank_samples/ (incl. the
# OTHER bucket -> Diamond/Plat/Gold), so a collection run passively builds a labelled cross-rank set to
# validate the purple/blue boundary. Turn off once the boundary is confirmed.
RANK_GATE_SAMPLE_LOG     = True

# ==================== GEMINI VALIDATION ====================
GEMINI_VALIDATE           = False  # DISABLED 2026-07-09: Gemini free tier is dead (429s); leaving
                                   # it on just hammers a dead API and spams errors every kill. The
                                   # calibration classifier uses Claude separately (CALIBRATE_VISION_MODEL).

# Async queue settings
GEMINI_QUEUE_COOLDOWN    = 12.0   # Seconds between API calls (5 RPM free tier, confirmed via
                                   # AI Studio dashboard 2026-07-02 -- NOT 15 RPM as previously
                                   # assumed here. Free tier is also capped at 20 RPD; this
                                   # cooldown alone does not enforce that daily cap.
GEMINI_QUEUE_MAX_SIZE    = 200    # Max pending crops before dropping (workers never block)
GEMINI_AGREE_THRESHOLD   = 0.85  # SequenceMatcher ratio to count TrOCR + Gemini as "agreed"
GEMINI_CORRECTION_DIR    = Path("labels/gemini_corrections")  # Crops where Gemini disagrees
GEMINI_CONFIRMED_DIR     = Path("labels/gemini_confirmed")    # Crops where both agree

# ==================== LANGUAGE DETECTION ====================
# Restrict auto-discovery to a single Twitch broadcaster language at the SOURCE (Helix /streams
# `language` filter, BCP-47 code e.g. "en"). Set to None/"" to watch all languages. Chosen "en"
# 2026-07-10: non-English clients render game-UI banners in that language (e.g. Japanese
# "敵を11回スキャン"), which breaks OCR-keyword match-boundary detection and pollutes the
# leaderboard with non-EN-region play. This gates stream SELECTION only; the reactive
# NON_ENGLISH_DETECTION below is a second line of defense for killfeed CONTENT that slips through
# (a broadcaster tagged "en" can still have CJK/Cyrillic player names in the feed).
STREAM_LANGUAGE        = "en"  # Twitch broadcaster_language filter for --top discovery; None = all
NON_ENGLISH_DETECTION  = True  # Detect streams with non-Latin script (CJK, Cyrillic, etc.)
NON_ENGLISH_THRESHOLD  = 5     # Consecutive non-Latin OCR lines before flagging channel
SKIP_NON_ENGLISH_CROPS = True  # Suppress crop saving for flagged channels

# ==================== AUTO-DISCOVERY ====================
STREAM_REFRESH_INTERVAL = 1800  # Seconds between periodic top-stream re-queries (--top mode). The
                                # refresh NEVER evicts a live worker for falling out of the top N
                                # (user call, 2026-08-24): once collection starts on a stream we keep
                                # it until the stream ends or a real drop gate fires (not-ranked,
                                # unranked-mode drop, no killfeed found, offline liveness sweep).
                                # Re-attaching costs a handshake + model warm-up + detection +
                                # calibration before a single row appears -- the churned cohort lost
                                # 41.8% of wall time to warm-up vs 3.4% for stable workers -- and a
                                # viewership dip says nothing about data quality. Replacement is the
                                # rotation block's job, on actual worker death.
TOP_STREAMS_COUNT       = 6     # Default number of top Apex streams to watch when no channels specified.
# Set to 6 (2026-07-15), LIVE-VERIFIED @ 0.5s (scratchpad/live_probe.py): all 6 streams kept up, worst
# lag 0.9s. Three throughput fixes this session lifted the multi-stream ceiling from 3 -> 6: (1) DML
# CRAFT detector (EASYOCR_DETECTOR_DML, bead hy2); (2) fp32 recognizer (EASYOCR_RECOGNIZER_QUANT=False,
# int8 default is ~2x SLOWER on this AMD CPU); (3) torch thread cap (EASYOCR_TORCH_THREADS=2, avoids
# N_workers*8 core oversubscription -- the final ~2x). Progression at 6 streams: int8+default=227s
# backlog; fp32+default=56s; full stack=0.9s. This was under the GENERIC over-detecting box, so local
# calibration (CALIBRATE_LOCAL_OCR, bead n7r) adds headroom -> ~8 likely fine; verify before raising.
LIVENESS_CHECK_INTERVAL = 120   # Seconds between liveness sweeps (all modes) — catches streams that
                                 # ended mid-session without the demux loop raising, which otherwise
                                 # silently freezes OCR on the last on-screen content indefinitely
                                 # (confirmed 2026-07-01: Apryze's worker stayed "alive" and kept
                                 # OCR-ing/parsing a stale post-match results screen for 25+ minutes
                                 # after Twitch confirmed the stream had actually ended).

WORKER_STALL_RESTART_SECONDS = 120  # Force-restart a worker that is attached to a still-LIVE stream
                                    # but has decoded no frames for this long. The liveness sweep
                                    # above only catches "stream ENDED, worker still chewing"; it asks
                                    # Twitch whether the channel is offline and does nothing when the
                                    # answer is no. The opposite failure has no detector at all:
                                    # 2026-08-24 16:33:17-16:43:23 Sweetdreams' worker produced ZERO
                                    # rows of any kind -- no events AND no squads_read heartbeats --
                                    # for ten minutes while four other channels logged normally, and
                                    # a replay of that exact footage yields 1,503 reads including a
                                    # complete won ranked game (bead 0cg). Frames-decoded is the right
                                    # signal because it is CONTENT-INDEPENDENT: a quiet game still
                                    # decodes at FRAME_PROCESS_INTERVAL, a wedged pipe decodes nothing,
                                    # whereas _last_event_ts would make a kill-free game look dead.
                                    # At 2fps this is ~240 missed frames, far beyond any normal hiccup.
                                    # Set 0 to disable.

# ---- Frame-loop phase timing (bead: 2.5%-of-supply throughput) --------------------------------
# The capture path had NO timing of any kind, so a measured ~40x frame-throughput deficit (median 3
# frames processed per 60s against a 120-frame ffmpeg supply) could not be localised. This logs a
# per-phase breakdown on the existing 60s Frame-stats line.
#
# The load-bearing phase is `demux` -- time BLOCKED in next(container.demux()) waiting for bytes.
# Dominant demux means we are frame-STARVED and the cause is upstream of Python (ffmpeg fully
# decodes a 1080p60 source before decimating to STREAM_DECODE_FPS, six copies concurrently); time in
# detect/ndarray/ocr means we are COMPUTE-bound and the cause is ours. `accounted` vs wall exposes
# any phase this instrumentation forgot.
#
# Accumulation is unconditional (a few perf_counter calls per frame); only the PRINT is gated, so
# turning this off never changes control flow.
PHASE_TIMING_LOG = True

# ---- HUD OCR scale (bead: HUD upscale is 61% of loop wall) -------------------------------------
# preprocess_for_easyocr's 2x INTER_CUBIC upscale is calibrated for ~14px killfeed text; the HUD
# readers pay 4x the pixels through the same function -- measured at 61% of worker wall vs the
# killfeed path's 11% (phase timing, 5,272 combat intervals, 2026-08-28).
#
# GATE RESULT (tools/golden/hud_recall.py, 300 frames, 2026-08-28): the de-upscale is SAFE ONLY for
# the begin/lobby game-state reader (27/27 detections, zero drift). It is UNSAFE for the others --
# squads lost 21/80 and misread 2 values, placement lost 8/50 and misread 2 (16->18), end-screen
# flipped spectate both ways. Those three call sites are therefore hardcoded back to scale 2 in
# ocr.py; the squads counter and recap strip are SMALL text, not banner text.
#
# So this flag now feeds ONLY the read_game_state call site (gamestate: 23.1% of combat wall,
# 14.9s/call -- the single largest HUD phase). 1 = no upscale there; 2 = old behaviour (revert
# switch, no code edit needed). Killfeed OCR has its own scale=2 and is untouched throughout.
# GATED AND FLIPPED 2026-08-28: the 900-frame gamestate-only gate passed 111/111 (84 lobby, 27
# begin) with zero lost/gained/changed, on top of the first gate's 27/27 -- 138 verified
# detections, zero drift. Pre-registered prediction at deploy: gamestate ms/call falls ~3-4x
# (was 14.9s/call); if it doesn't move, the cost is not pixel-bound -- revert to 2 and go to the
# contention hypothesis.
HUD_OCR_SCALE = 1

# ---- Cross-frame kill/knock pairing (source 3; killfeed_pairs.cross_frame_signals) -------------
# The user's rule from game knowledge: a SECOND killfeed line for the same attacker+victim within
# ~8s is the finish, because the first was the knock.
#
# Scored on events.timestamp this rule was pure noise -- the true-finish marker shape occurred on
# 44.6% of victims who were NEVER finished vs 43.0% of those who were. events.timestamp is the
# track's LAST-seen time at flush, so "a second line appeared" and "the same line was read again"
# were indistinguishable and the window was measuring marker flicker. It becomes testable only now
# that first_seen (when the track OPENED) and line_top are recorded: the killfeed pushes rows DOWN,
# so a line opening ABOVE a still-live row for the same players is BY CONSTRUCTION a new line.
#
# Shipped LOG-ONLY. Unlike the same-frame source, this one has never been validated against data,
# and PAIR_VERDICT_ENABLED is now True -- so an unvalidated signal reaching event_evidence would
# change ELO immediately. Measure the [XPair:...] log rate first, then enable.
CROSS_FRAME_PAIR_LOG     = True    # log candidate cross-frame pairs; costs nothing, changes nothing
CROSS_FRAME_PAIR_ENABLED = False   # feed the signal to resolve() -- flip only after measurement
