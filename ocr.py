"""Apex Legends killfeed OCR — multi-channel Twitch stream capture."""

import argparse
import csv
import os
import re
import sys
import threading
import time
from collections import defaultdict, Counter, deque
from difflib import SequenceMatcher
from pathlib import Path

# Windows console defaults to cp1252; OCR output can contain arbitrary Unicode.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, 'reconfigure'):
        try:
            _stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass

import av
import cv2
import numpy as np
import pytesseract

from config import *
from calibrate_zone import (
    resolve_static_zone, attempt_calibration_from_frame,
    zones_overlap, commit_calibrated_zone, invalidate_cached_zone, BYPASS,
)
from crop_saver import CropSaver
from database import PlayerDatabase
from detect_killfeed import detect_for_stream, detect_killfeed_from_frame, detect_content_x_bounds, open_stream, _get_frame_dimensions
from detect_ranked import is_ranked_game
from detect_squads import read_squads_left
import stream_profile
from detect_game_state import read_game_state, read_end_screen, read_victory_banner
import rank_gate
import killfeed_pairs
from parsers import parse_killfeed_line

# ---------------------------------------------------------------------------
# EasyOCR lazy initialisation  (loaded once on first use, not at import time)
# ---------------------------------------------------------------------------
_easyocr_reader = None
_easyocr_lock = threading.Lock()

# Real readtext accounting (bead: throughput holes). The wrapper-level phase timers dilute ms/call
# with internal-throttle early returns (endscreen/gamestate throttle INSIDE the callee, squads at
# the call site), so cross-phase per-call comparison was unsound. This counts actual readtext
# invocations, their input megapixels and seconds, attributed to a caller-set label. THREAD-LOCAL:
# each ChannelWorker thread accumulates and drains its own stats in its own 60s print -- no lock,
# no cross-thread races. Callers set _ocr_tl.phase right before OCR work; unlabeled work (rank
# gate, calibration) lands in 'other'.
_ocr_tl = threading.local()


def _ocr_account(phase_default: str, px: float, sec: float):
    """Accumulate one readtext call into this thread's per-phase stats."""
    ph = getattr(_ocr_tl, 'phase', phase_default)
    stats = getattr(_ocr_tl, 'stats', None)
    if stats is None:
        stats = _ocr_tl.stats = defaultdict(lambda: [0, 0.0, 0.0])   # phase -> [n, Mpx, sec]
    s = stats[ph]
    s[0] += 1
    s[1] += px / 1e6
    s[2] += sec


def _get_easyocr_reader():
    """Return the shared EasyOCR Reader, creating it on first call."""
    global _easyocr_reader
    if _easyocr_reader is None:
        with _easyocr_lock:
            if _easyocr_reader is None:               # double-check under lock
                import easyocr
                import torch
                # Cap torch CPU intra-op threads to avoid N_workers*default oversubscription of cores,
                # which crushes multi-stream OCR throughput (config comment; measured ~2x). Process-wide.
                if EASYOCR_TORCH_THREADS:
                    try:
                        torch.set_num_threads(EASYOCR_TORCH_THREADS)
                    except Exception as e:
                        print(f"[EasyOCR] set_num_threads({EASYOCR_TORCH_THREADS}) failed: {e}")
                gpu = EASYOCR_GPU and torch.cuda.is_available()
                
                custom_model = None
                if EASYOCR_CUSTOM_MODEL_DIR.exists() and (EASYOCR_CUSTOM_MODEL_DIR / "apex.pth").exists():
                    custom_model = "apex"
                
                print(f"[EasyOCR] Initialising reader (languages={EASYOCR_LANGUAGES}, gpu={gpu}, custom={custom_model})…")
                if custom_model:
                    _easyocr_reader = easyocr.Reader(
                        EASYOCR_LANGUAGES,
                        gpu=gpu,
                        quantize=EASYOCR_RECOGNIZER_QUANT,
                        recog_network=custom_model,
                        user_network_directory=str(EASYOCR_CUSTOM_MODEL_DIR.absolute()),
                        model_storage_directory=str(EASYOCR_CUSTOM_MODEL_DIR.absolute())
                    )
                else:
                    _easyocr_reader = easyocr.Reader(EASYOCR_LANGUAGES, gpu=gpu,
                                                     quantize=EASYOCR_RECOGNIZER_QUANT)
                # Move the CRAFT detector to the GPU via onnxruntime-directml (bead hy2). Drop-in swap
                # of reader.detector; auto-falls back to torch CRAFT on any failure, so OCR never breaks.
                if EASYOCR_DETECTOR_DML:
                    try:
                        import craft_onnx
                        craft_onnx.install_dml_detector(_easyocr_reader, str(EASYOCR_CRAFT_ONNX))
                    except Exception as e:
                        print(f"[EasyOCR] DirectML detector unavailable, using torch CRAFT: {e}")
                print(f"[EasyOCR] Reader ready.")
    return _easyocr_reader


# ---------------------------------------------------------------------------
# Preprocessing
# ---------------------------------------------------------------------------

def preprocess_for_easyocr(img, stretch_x: float = 1.0, stretch_y: float = 1.0, scale: int = 2):
    """Simple inverted grayscale preprocessing optimized for EasyOCR.

    scale: upscale factor before OCR. The default 2x is calibrated for ~14px killfeed text and
    must stay for the killfeed path. HUD banner text (squads counter, end-screen tabs, begin/lobby
    screens) is already large -- those callers pass HUD_OCR_SCALE (config) so they don't pay 4x the
    pixels for text that doesn't need it (bead: HUD upscale, 61% of loop wall).
    NOTE: stretch_x/stretch_y are accepted but UNUSED here (only preprocess() uses them) -- a
    separate latent bug, tracked in beads; do not overload them for scaling.
    """
    if img.shape[2] == 4:
        bgr = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
    else:
        bgr = img.copy()
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    inverted = cv2.bitwise_not(gray)
    if scale != 1:
        inverted = cv2.resize(inverted, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    padded = cv2.copyMakeBorder(inverted, 15, 15, 15, 15, cv2.BORDER_CONSTANT, value=255)
    return padded, 0, []


def detect_kill_skull(color_img, x0: int, x1: int) -> bool:
    """Check an icon-gap region of the ORIGINAL color crop for the small red glyph.

    POLARITY CORRECTED 2026-08-27 (commit a8b8fca): that glyph marks a KNOCK, not an
    elimination. It is the red down-arrow; there is no skull. The function name, and the
    <KILL_ICON> token it drives, are HISTORICAL and deliberately kept -- renaming would
    touch live OCR output, committed golden JSONL, crops/, and months of events.raw_text.
    Read a True return as "this line is a KNOCK". See config.KNOCK_KILL_DISTINCTION for the
    proof (782 proven knocks, 63.3% vs a 33.1% base rate, matched control at 29.5%).

    Two look-alikes must be rejected: the orange circular kill-leader badge (mostly-orange
    disc whose dark-red rim can cross into a red mask; appears on both line types and means
    nothing) and saturated game-world background bleeding through the semi-transparent strip.

    !! FAIL-SAFE NOW POINTS THE OTHER WAY. Every bail-out below returns False = "no glyph",
    which after the polarity correction means KILL -- and Kill feeds ELO. Under the old
    reading a miss produced a harmless Knock; now a miss manufactures a phantom elimination.
    The thresholds were calibrated under the old assumption and are NOT retuned here; the
    pair / line-identity evidence (bead 6ph) is the intended fix, not a threshold change.

    Args:
        color_img: original (un-preprocessed) BGR/BGRA crop of the killfeed line.
        x0, x1:    horizontal bounds of the gap in *original* crop coordinates.
    """
    if color_img is None:
        return False
    if color_img.ndim == 3 and color_img.shape[2] == 4:
        color_img = cv2.cvtColor(color_img, cv2.COLOR_BGRA2BGR)
    H, W = color_img.shape[:2]
    x0 = max(0, int(x0) - 3)
    x1 = min(W, int(x1) + 3)
    if x1 - x0 < 6:
        return False
    region = color_img[:, x0:x1]
    regW = region.shape[1]
    hsv = cv2.cvtColor(region, cv2.COLOR_BGR2HSV)
    red = cv2.inRange(hsv, (0, 120, 80), (9, 255, 255)) | \
          cv2.inRange(hsv, (171, 120, 80), (180, 255, 255))
    orange = cv2.inRange(hsv, (10, 100, 80), (26, 255, 255))
    # A transient red flash behind the translucent strip (damage flash, red banner) floods
    # the whole gap red and makes the glyph unrecoverable by color in THIS frame. Bail out
    # (post-correction this reads as KILL for this read, and Kill feeds ELO -- see the
    # fail-safe note in the docstring): the same line is OCR'd many times over its ~10s
    # visibility and the event tracker votes across reads, so unflashed frames decide.
    if cv2.countNonZero(red) > 0.45 * red.size:
        return False
    red = cv2.morphologyEx(red, cv2.MORPH_CLOSE, np.ones((2, 2), np.uint8))
    n, _, stats, cents = cv2.connectedComponentsWithStats(red, 8)
    # Thresholds calibrated on labeled crops (2026-07-04): true skulls measured
    # area 47-180, aspect 0.50-1.00, fill 0.60-0.81, center at 0.84-0.88 of gap width.
    # Rejected look-alikes: kill-leader badge rim arc (posx 0.96, aspect 0.41), solid
    # red UI bar (fill 0.88), weapon-icon red tints (positioned left/middle of gap).
    for i in range(1, n):
        cx, cy, cw, ch, area = stats[i]
        if not (40 <= area <= 450):
            continue
        if not (0.45 <= cw / max(ch, 1) <= 1.8):
            continue
        if not (7 <= ch <= 30):
            continue
        if not (0.10 * H <= cents[i][1] <= 0.90 * H):
            continue
        fill = area / (cw * ch)
        if not (0.45 <= fill <= 0.92):
            continue  # scraggly tints too hollow; only a fully-solid bar/disc exceeds this, and
            #           those are already caught by the size/aspect/orange/context gates below.
            #           Upper bound raised 0.84->0.92 (2026-07-14): at 936p the skull renders more
            #           solid (measured fill 0.88 on a confirmed kill incl. the game-winning kill,
            #           validated vs the vision ground truth) than the 1080p 0.60-0.81 calibration.
        posx = (cx + cw / 2) / regW
        if not (0.50 <= posx <= 0.93):
            continue  # skull sits just left of the victim name at the gap's right end;
            #           weapon tints sit left/middle, badge arcs clip at the very edge
        # Kill-leader badge (orange disc): its red rim candidate carries orange inside
        # its own bbox. True skulls measured <= 0.19 interior orange.
        box_orange = int(cv2.countNonZero(orange[cy:cy + ch, cx:cx + cw]))
        if box_orange > 0.45 * (cw * ch):
            continue
        # Background bleed-through: on the dark strip the skull's surroundings are
        # low-saturation; a colorful context means game world showing through.
        pad = 8
        bx0, by0 = max(0, cx - pad), max(0, cy - pad)
        bx1, by1 = min(regW, cx + cw + pad), min(H, cy + ch + pad)
        ctx_hsv = hsv[by0:by1, bx0:bx1]
        n_ctx = (by1 - by0) * (bx1 - bx0)
        sat = cv2.inRange(ctx_hsv, (0, 100, 60), (180, 255, 255))
        other_sat = cv2.countNonZero(sat) - cv2.countNonZero(red[by0:by1, bx0:bx1]) \
            - cv2.countNonZero(orange[by0:by1, bx0:bx1])
        if other_sat > 0.45 * n_ctx:
            continue  # colorful surroundings = game world bleeding through the translucent strip.
            #           Raised 0.25->0.45 (2026-07-14): a real skull on a BRIGHT map (sky behind the
            #           strip) measured ctx_sat 0.42 (the game-winning kill), dropped as a knock. The
            #           skull-specific shape/size/pos/orange gates above carry the precision; validated
            #           recall-up / precision-flat on the vision ground truth via _score_ocr.
        return True
    return False


def preprocess_for_trocr(img, stretch_x: float = 1.0, stretch_y: float = 1.0):
    """HSV Value channel and Bilateral + Otsu binarization preprocessing optimized for parallel TrOCR batching."""
    if img.shape[2] == 4:
        bgr = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
    else:
        bgr = img.copy()
        
    # Pipeline 1: HSV Value Channel (Anti-aliased)
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    _, _, v_chan = cv2.split(hsv)
    inverted_v = cv2.bitwise_not(v_chan)
    upscaled_v = cv2.resize(inverted_v, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    padded_v = cv2.copyMakeBorder(upscaled_v, 15, 15, 15, 15, cv2.BORDER_CONSTANT, value=255)
    
    # Pipeline 2: Bilateral Smooth + Otsu Threshold (High-contrast binary)
    smoothed = cv2.bilateralFilter(bgr, 9, 75, 75)
    gray_smooth = cv2.cvtColor(smoothed, cv2.COLOR_BGR2GRAY)
    _, otsu = cv2.threshold(gray_smooth, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    if np.mean(otsu) < 127:
        otsu = cv2.bitwise_not(otsu)
    upscaled_otsu = cv2.resize(otsu, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    padded_otsu = cv2.copyMakeBorder(upscaled_otsu, 15, 15, 15, 15, cv2.BORDER_CONSTANT, value=255)
    
    # Return both preprocessed images in a list
    return [padded_v, padded_otsu], 0, []


def preprocess(img, stretch_x: float = 1.0, stretch_y: float = 1.0):
    """Invert colors, remove gun icons, upscale 2x.

    Args:
        stretch_x: Horizontal stretch factor relative to 1080p native (e.g. 1920/1440 = 1.333
                   for a 4:3 game stretched to fill a 16:9 broadcast, or frame_w/content_w for
                   black-bar streams).  Scales gun-icon width and aspect-ratio filters.
        stretch_y: Vertical scale factor relative to 1080p (e.g. 1440/1080 = 1.333 for a 1440p
                   stream).  Scales gun-icon height filter.

    Returns: (processed_image, icons_removed, gun_icon_positions)
    """
    if img.shape[2] == 4:
        bgr = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
    else:
        bgr = img.copy()
        
    if USE_EASYOCR:
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        inverted = cv2.bitwise_not(gray)
        upscaled = cv2.resize(inverted, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        padded = cv2.copyMakeBorder(upscaled, 15, 15, 15, 15, cv2.BORDER_CONSTANT, value=255)
        return padded, 0, []
        
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    
    # White Mask (high value, low saturation)
    lower_white = np.array([0, 0, 160])
    upper_white = np.array([180, 45, 255])
    
    # Yellow Mask (teammate names)
    lower_yellow = np.array([15, 60, 140])
    upper_yellow = np.array([35, 255, 255])
    
    # Red Mask (enemy names)
    lower_red1 = np.array([0, 60, 120])
    upper_red1 = np.array([12, 255, 255])
    lower_red2 = np.array([168, 60, 120])
    upper_red2 = np.array([180, 255, 255])
    
    mask_white = cv2.inRange(hsv, lower_white, upper_white)
    mask_yellow = cv2.inRange(hsv, lower_yellow, upper_yellow)
    mask_red1 = cv2.inRange(hsv, lower_red1, upper_red1)
    mask_red2 = cv2.inRange(hsv, lower_red2, upper_red2)
    
    combined_mask = mask_white | mask_yellow | mask_red1 | mask_red2
    inverted = cv2.bitwise_not(combined_mask)

    # Existing gun icon removal logic
    dark_mask = cv2.bitwise_not(inverted)
    contours, _ = cv2.findContours(dark_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    gun_icon_positions = []
    icons_removed = 0
    temp_inverted = inverted.copy()

    _icon_min_h  = int(15  * stretch_y)
    _icon_max_h  = int(40  * stretch_y)
    _icon_max_w  = int(100 * stretch_x)
    _icon_max_ar = 6.0 * stretch_x

    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        aspect_ratio = w / h if h > 0 else 0
        if 2.0 < aspect_ratio < _icon_max_ar and _icon_min_h < h < _icon_max_h and 40 < w < _icon_max_w:
            cv2.rectangle(temp_inverted, (x, y), (x + w, y + h), (255, 255, 255), -1)
            gun_icon_positions.append(x + w // 2)
            icons_removed += 1

    upscaled = cv2.resize(temp_inverted, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    
    # Add a 15px white padding all around (quiet zone) so Tesseract doesn't merge text boundaries with image edges
    padded = cv2.copyMakeBorder(
        upscaled, 15, 15, 15, 15,
        cv2.BORDER_CONSTANT, value=255
    )
    
    # Adjust gun icon positions for the 15px left padding
    gun_icon_positions = [pos * 2 + 15 for pos in gun_icon_positions]

    return padded, icons_removed, gun_icon_positions


# ---------------------------------------------------------------------------
# OCR
# ---------------------------------------------------------------------------

def ocr_with_easyocr(processed_img, color_img=None):
    """Run EasyOCR and insert <GUN_ICON>/<KILL_ICON> tokens at large horizontal gaps.

    Args:
        processed_img: Preprocessed greyscale image (already inverted / padded).
        color_img:     Optional ORIGINAL color crop the processed image was derived from.
                       When provided, each icon gap is checked for the red glyph (see
                       detect_kill_skull -- historical name; the glyph marks a KNOCK) and
                       emits <KILL_ICON> instead of <GUN_ICON> if found. Callers without
                       color (benchmarks, evaluator) get the legacy <GUN_ICON>-only
                       behavior, i.e. every line types as Kill.

    Returns:
        Transcribed text string with gap markers between word bounding boxes.
    """
    reader = _get_easyocr_reader()
    # detail=1 returns (bbox, text, confidence) per word
    _rt0 = time.perf_counter()
    results = reader.readtext(processed_img, detail=1, paragraph=False)
    _ocr_account('other', float(processed_img.shape[0]) * processed_img.shape[1],
                 time.perf_counter() - _rt0)
    if not results:
        return ""

    # Sort word boxes by the left edge of the bounding box (top-left x)
    results.sort(key=lambda r: min(pt[0] for pt in r[0]))

    text_parts = []
    prev_right = 0
    for bbox, word, _conf in results:
        if not word.strip():
            continue
        x_left = min(pt[0] for pt in bbox)
        x_right = max(pt[0] for pt in bbox)
        if prev_right > 0:
            gap = x_left - prev_right
            if gap > EASYOCR_GAP_THRESHOLD:
                marker = " <GUN_ICON> "
                if color_img is not None:
                    # Map gap bounds from processed coords back to the original crop:
                    # preprocess_for_easyocr does 2x upscale then a 15px border pad.
                    ox0 = (prev_right - 15) / 2
                    ox1 = (x_left - 15) / 2
                    if detect_kill_skull(color_img, ox0, ox1):
                        marker = " <KILL_ICON> "
                text_parts.append(marker)
            elif gap > 5:
                text_parts.append(" ")
        text_parts.append(word)
        prev_right = x_right
    return ''.join(text_parts)


def ocr_with_positions(processed_img, config):
    """Run Tesseract and insert <GUN_ICON> tokens at detected gaps."""
    try:
        data = pytesseract.image_to_data(processed_img, config=config, output_type=pytesseract.Output.DICT)
        text_parts = []
        prev_right = 0
        for i, word in enumerate(data['text']):
            if not word.strip():
                continue
            left = data['left'][i]
            if prev_right > 0:
                gap_size = left - prev_right
                if gap_size > 80:
                    text_parts.append(" <GUN_ICON> ")
                elif gap_size > 10:
                    text_parts.append(" ")
            text_parts.append(word)
            prev_right = left + data['width'][i]
        return ''.join(text_parts)
    except Exception:
        return pytesseract.image_to_string(processed_img, config=config).strip()


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------

def is_empty_line(line_img) -> bool:
    return line_img.var() < EMPTY_LINE_VARIANCE


def looks_like_noise(text: str) -> bool:
    if len(text) < MIN_TEXT_LENGTH:
        return True
    alpha_ratio = sum(c.isalnum() or c == ' ' for c in text) / len(text)
    if alpha_ratio < MIN_ALPHA_RATIO:
        return True
    if re.match(r'^[0-9\-\[\]\(\)]+$', text):
        return True
    if text.count('—') > 3 or text.count('|') > 3 or text.count('-') > 5:
        return True
    if len(set(text)) < len(text) / 3:
        return True
    if re.match(r'^[a-z]{1,2}\s', text):
        return True
    return False


# ---------------------------------------------------------------------------
# Event deduplication / voting
# ---------------------------------------------------------------------------

def _gap_marker_class(text: str):
    """'kill' / 'gun' / None depending on which icon-gap marker the text carries.

    These are MARKER CLASSES, not event types. Since the 2026-08-27 polarity correction the
    'kill' class means the red glyph was detected, which means the line is a KNOCK. Callers
    that only compare two classes for equality (best_recent_match's split guard) are
    polarity-agnostic and were not touched.
    """
    tl = text.lower()
    if '<kill_icon>' in tl:
        return 'kill'
    if '<gun_icon>' in tl:
        return 'gun'
    return None


# Matches any icon-gap marker token, including forms mangled by char-level voting
# (<gun_icon>, <kill_icon>, <gil_icon>, gunicon, killicon).
_ICON_TOKEN_RE = re.compile(r'<[^>]*icon[^>]*>|\b(?:gun|kill)icon\b', re.IGNORECASE)


def _neutralize_marker(text: str) -> str:
    """Collapse kill/gun markers to one neutral token so two reads of the same physical line
    match regardless of which icon the noisy skull detector emitted (ICON_VOTE_ENABLED path)."""
    return _ICON_TOKEN_RE.sub('<ICON>', text)


def _icon_vote(variants):
    """Persistence-aware marker decision over one merged line's reads. Returns
    (decision, stats). A genuine glyph shows a SUSTAINED run of kill-class reads (it is present
    the whole ~6s); a detector false positive is sparse/isolated. So require both a contiguous
    kill-run AND a minimum kill fraction, else default to the 'gun' class.

    !! LANDMINE: ICON_VOTE_ENABLED is NOT safe to flip on without its own polarity pass. This
    function's reasoning was written as "a sustained kill-icon run means a true ELIMINATION",
    which the 2026-08-27 correction inverts -- a sustained run now means a KNOCK. The logic is
    deliberately left unchanged because it is log-only today (ICON_VOTE_ENABLED = False,
    ICON_VOTE_LOG = True); the returned class is still a correct MARKER class either way, and
    only its interpretation as an event type moved. Anyone enabling the vote must revisit
    DESIGN_persistence_aware_icon_vote.md first.
    """
    seq = [m for (_, txt) in sorted(variants, key=lambda v: v[0]) if (m := _gap_marker_class(txt))]
    n = len(seq)
    n_kill = seq.count('kill')
    longest = cur = 0
    for m in seq:
        cur = cur + 1 if m == 'kill' else 0
        longest = max(longest, cur)
    is_kill = n > 0 and longest >= ICON_KILL_MIN_RUN and n_kill >= ICON_KILL_MIN_FRAC * n
    return ('kill' if is_kill else 'gun',
            {'reads': len(variants), 'marked': n, 'kill': n_kill, 'gun': seq.count('gun'), 'kill_run': longest})


def _apply_icon_decision(text: str, decision: str) -> str:
    """Force the merged line's marker to match the vote so the downstream last-icon test yields
    the right event_type. That test only needs one marker token present.

    Note post-2026-08-27: injecting <KILL_ICON> here now yields 'Knock' downstream, not 'Kill'.
    Left unchanged on purpose -- it writes a MARKER, and the marker's meaning is what moved.
    Inert today (ICON_VOTE_ENABLED = False); see the landmine note on _icon_vote.
    """
    out = _ICON_TOKEN_RE.sub('<GUN_ICON>', text)
    if decision == 'kill':
        out = out.replace('<GUN_ICON>', '<KILL_ICON>', 1)
    return out


def best_recent_match(text: str, event_tracker: dict, now: float, threshold: float = 0.75,
                      exclude=None):
    """(canonical_text, ratio) of the best live track this read could join, or (None, 0.0).

    `exclude` is a set of track keys already claimed by ANOTHER line of the SAME frame. Two lines
    detected in one frame are by definition two different events -- most often a knock and its own
    finish, which read near-identically -- so they must never collapse into one track (bead 6ph).
    Returning the ratio lets the caller assign frame-wide by descending confidence instead of by
    dispatch order, which matters: lines are dispatched top-to-bottom, and the upper row is the
    NEWER one, so first-come assignment lets a just-appeared finish steal the track its own knock
    has been feeding for seconds.
    """
    best_match = None
    best_ratio = 0
    text_marker = _gap_marker_class(text)
    cmp_text = _neutralize_marker(text).lower() if ICON_VOTE_ENABLED else text.lower()
    for canonical_text, variants in event_tracker.items():
        if not variants:
            continue
        if exclude and canonical_text in exclude:
            continue
        last_seen = max(v[0] for v in variants)
        if now - last_seen > EVENT_WINDOW:
            continue
        # A knockdown line and its later elimination line read near-identically except for the
        # gap marker (<GUN_ICON> vs <KILL_ICON>). Legacy: track them separately (DIFFERENT game
        # events). With ICON_VOTE_ENABLED we intentionally MERGE them so a persistence-aware vote
        # (_icon_vote at flush) can reject icon-detector false positives -- the kill/knock label
        # is decided from the full read population, not a single noisy frame.
        if ICON_VOTE_ENABLED:
            ratio = SequenceMatcher(None, cmp_text, _neutralize_marker(canonical_text).lower()).ratio()
        else:
            cand_marker = _gap_marker_class(canonical_text)
            if text_marker and cand_marker and text_marker != cand_marker:
                continue
            ratio = SequenceMatcher(None, text.lower(), canonical_text.lower()).ratio()
        if ratio > best_ratio and ratio >= threshold:
            best_ratio = ratio
            best_match = canonical_text
    return best_match, best_ratio


def find_recent_match(text: str, event_tracker: dict, now: float, threshold: float = 0.75) -> str:
    """Canonical key this read should join, or the read itself when it opens a new track."""
    best_match, _ = best_recent_match(text, event_tracker, now, threshold)
    return best_match if best_match else text


def find_best_alignment(texts):
    if len(texts) < 2:
        return {i: [c] for i, c in enumerate(texts[0])} if texts else {}
    reference = texts[0]
    alignments = defaultdict(list)
    for text in texts:
        matcher = SequenceMatcher(None, reference, text)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == 'equal':
                for k in range(i2 - i1):
                    alignments[i1 + k].append(text[j1 + k])
            elif tag == 'replace':
                for k in range(min(i2 - i1, j2 - j1)):
                    alignments[i1 + k].append(text[j1 + k])
    return alignments


def vote_on_aligned_positions(alignments):
    consensus = []
    for pos in sorted(alignments.keys()):
        chars = alignments[pos]
        valid_chars = [c for c in chars if c.isprintable()]
        if not valid_chars:
            continue
        counter = Counter(valid_chars)
        most_common_char, count = counter.most_common(1)[0]
        if count >= len(chars) * 0.4:
            consensus.append(most_common_char)
    return ''.join(consensus)


def align_and_vote(variants):
    if not variants:
        return None
    if len(variants) == 1:
        return variants[0][1]
    texts = [v[1].lower() for v in variants]
    cleaned_texts = []
    for text in texts:
        # Only strip leading noise like hyphens, underscores, pipes
        cleaned = re.sub(r'^[-_|.=+*]+', '', text).strip()
        if cleaned:
            cleaned_texts.append(cleaned)
    if not cleaned_texts:
        return variants[0][1]
    reference = max(cleaned_texts, key=lambda t: sum(c.isalnum() for c in t))
    alignments = find_best_alignment([reference] + [t for t in cleaned_texts if t != reference])
    consensus = vote_on_aligned_positions(alignments)
    consensus = re.sub(r'\s+', ' ', consensus).strip()
    return consensus


def pick_best_variant(variants):
    if not variants:
        return None
    if len(variants) < 3:
        from parsers import normalize_common_phrases
        normalized_counts = Counter()
        for timestamp, text in variants:
            canonical = normalize_common_phrases(text)
            normalized_counts[canonical] += 1
        if not normalized_counts:
            return variants[0][1]
        best = max(normalized_counts.items(), key=lambda x: (x[1], len(x[0])))
        return best[0]
    consensus = align_and_vote(variants)
    from parsers import normalize_common_phrases
    normalized = normalize_common_phrases(consensus)
    return normalized if normalized else consensus


def _note_line_position(event_pos: dict, key: str, now: float, top) -> None:
    """Record where on screen this track's line was seen, and when it first appeared (bead 8a8).

    Apex lists the killfeed newest-at-TOP and pushes existing rows DOWN, so for ONE physical line
    `top` is non-decreasing over its life. That single invariant is what makes "a genuinely new line
    appeared" separable from "the same line was read again" -- a distinction nothing in the pipeline
    could make before, which is why an 8-second repeat rule measured as pure noise (the true-finish
    marker shape occurred on 44.6% of victims who were never finished vs 43.0% of those who were).

    Kept in a PARALLEL dict rather than widened into event_tracker's (now, text) tuples: _icon_vote
    unpacks exactly 2 on every flush (ICON_VOTE_LOG is True) and pick_best_variant unpacks 2 on its
    <3 branch, so a third element would raise ValueError in every worker thread.
    """
    if top is None:
        return
    top = int(top)
    p = event_pos.get(key)
    if p is None:
        event_pos[key] = {"first": now, "last": now, "top_first": top,
                          "top_last": top, "top_min": top, "top_max": top}
        return
    p["last"] = now
    p["top_last"] = top
    if top < p["top_min"]:
        p["top_min"] = top
    if top > p["top_max"]:
        p["top_max"] = top


def flush_old_events(event_tracker, now, event_crops=None, streamer="", event_evidence=None,
                     event_pos=None):
    to_write = []
    to_delete = []
    for canonical_text, variants in event_tracker.items():
        if not variants:
            continue
        last_seen = max(v[0] for v in variants)
        if now - last_seen > EVENT_WINDOW:
            best_text = pick_best_variant(variants)
            if best_text:
                # Persistence-aware kill/knock vote: decide the merged line's label from the full
                # read population instead of trusting whichever icon the last frame happened to
                # read. ICON_VOTE_LOG instruments the decision even when the vote is disabled, so
                # thresholds can be calibrated before ICON_VOTE_ENABLED is flipped on.
                # icon_vote is persisted for audit regardless of whether the vote is applied.
                icon_vote = ''
                if (ICON_VOTE_ENABLED or ICON_VOTE_LOG):
                    decision, st = _icon_vote(variants)
                    icon_vote = decision
                    if ICON_VOTE_LOG and st['kill'] > 0:
                        print(f"[IconVote:{streamer}] '{best_text[:48]}' reads={st['reads']} "
                              f"kill={st['kill']} gun={st['gun']} kill_run={st['kill_run']} "
                              f"-> {decision}" + ("" if ICON_VOTE_ENABLED else " (log-only)"))
                    if ICON_VOTE_ENABLED:
                        best_text = _apply_icon_decision(best_text, decision)
                else:
                    icon_vote = _gap_marker_class(best_text) or ''
                crop_tuple = event_crops.pop(canonical_text, None) if event_crops is not None else None
                crop = crop_tuple[0] if crop_tuple else None
                crop_filename = crop_tuple[1] if crop_tuple else ""
                # len(variants) = OCR reads that merged into this event during its on-screen life;
                # persisted as read_count so a single-read (shaky) event is distinguishable from a
                # line seen dozens of times, and sticky re-emissions accumulate onto the kept row.
                evidence = (event_evidence or {}).get(canonical_text, [])
                # READ pos here, never pop: a track whose best_text is falsy still reaches
                # to_delete below, so popping in this branch would leak those entries.
                pos = (event_pos or {}).get(canonical_text)
                to_write.append((last_seen, best_text, crop, crop_filename, icon_vote,
                                 len(variants), evidence, pos))
            to_delete.append(canonical_text)
    for canonical_text in to_delete:
        del event_tracker[canonical_text]
        if event_crops is not None:
            event_crops.pop(canonical_text, None)
        # Must pop alongside event_crops or a worker running for hours leaks one list per track.
        if event_evidence is not None:
            event_evidence.pop(canonical_text, None)
        # Same leak, and it also matters for correctness: a canonical text that recurs later must
        # start a FRESH "first" rather than inheriting the previous track's first-seen time.
        if event_pos is not None:
            event_pos.pop(canonical_text, None)
    return to_write


# ---------------------------------------------------------------------------
# ChannelWorker
# ---------------------------------------------------------------------------

def _parse_channel_arg(raw: str) -> str:
    """Strip URL prefix and return lowercase Twitch username."""
    raw = raw.strip().lower()
    for prefix in ("https://www.twitch.tv/", "https://twitch.tv/",
                   "http://www.twitch.tv/", "http://twitch.tv/", "twitch.tv/"):
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
    return raw.rstrip("/")


def _display_name(username: str) -> str:
    """Resolve a Twitch username to a display name via TWITCH_CHANNELS, else title-case it."""
    return TWITCH_CHANNELS.get(username, username.title())


# ---------------------------------------------------------------------------
# Crop-quality helpers
# ---------------------------------------------------------------------------

# Keywords that appear in Apex killfeed lines but NOT in tournament overlays or lobby screens.
# NOTE: 'kill_icon'/'killicon' are as essential as the gun forms — ocr_with_easyocr emits
# <KILL_ICON> *instead of* <GUN_ICON> when the red elimination skull is detected, so a clean kill
# line carries only the kill token. Omitting them made the crop-save gate reject 98% of kills,
# leaving Kill events (the ones that feed ELO) with no source crop to audit against.
_KILLFEED_KEYWORDS = frozenset({
    'gun_icon', 'gunicon', 'kill_icon', 'killicon',
    'reviving', 'bleed', 'spotted',
    'shield', 'pinged', 'scan', 'audio', 'eliminated',
})


def _has_killfeed_content(text: str) -> bool:
    """Return True if OCR text looks like it came from the Apex killfeed.

    Filters out tournament bracket overlays ("TEAM 6 [ALLIANCE]"),
    lobby screens ("YOUR TEAM"), and other non-gameplay content that
    passes is_empty_line() but contains no killfeed markers.
    """
    low = text.lower()
    return any(kw in low for kw in _KILLFEED_KEYWORDS)


def _has_non_latin_script(text: str) -> bool:
    """Return True if text contains CJK, Cyrillic, or other non-Latin characters.

    Used to detect streams where the game UI is in a non-Latin language
    (e.g. Japanese, Korean, Russian).  Romance languages (Italian, French,
    Portuguese) use Latin script and are NOT flagged.
    """
    for ch in text:
        cp = ord(ch)
        if (0x4E00 <= cp <= 0x9FFF    # CJK Unified Ideographs
                or 0x3040 <= cp <= 0x30FF  # Hiragana / Katakana
                or 0x0400 <= cp <= 0x04FF  # Cyrillic
                or 0x0370 <= cp <= 0x03FF  # Greek
                or 0x0600 <= cp <= 0x06FF  # Arabic
                or 0x0E00 <= cp <= 0x0E7F):  # Thai
            return True
    return False


# Mode-drop cooldown: usernames dropped mid-session for playing an UNRANKED mode (Mixtape/TDM),
# with the epoch until which rotation must not re-pick them. Without this, the dead-worker
# rotation would re-select the same streamer immediately (they stay in the ranked top-N list)
# and burn a worker slot re-discovering the same Mixtape session.
_MODE_DROP_UNTIL: dict[str, float] = {}


class ChannelWorker(threading.Thread):
    """Watches one Twitch channel: auto-detects killfeed, then OCRs and writes to SQLite."""

    def __init__(self, twitch_username: str,
                 db: PlayerDatabase, db_lock: threading.Lock):
        display = _display_name(twitch_username)
        super().__init__(daemon=True, name=f"worker-{display}")
        self.username = twitch_username
        self.streamer = display          # used for logging
        # Per-streamer killfeed search-zone override (None falls back to the generic
        # global search box in detect_killfeed.py, e.g. for unconfigured/ad-hoc streamers)
        self._search_zone = STREAMER_SEARCH_ZONES.get(display)
        self.db = db
        self.db_lock = db_lock
        self._stop = threading.Event()
        self.crop_saver = CropSaver(display)
        self.noise_crop_saver = CropSaver(display, base_dir=NOISE_CROP_OUTPUT_DIR)
        # Set once per stream connection; used to handle black bars and stretched resolutions
        self._content_x0: int = 0
        self._content_x1: int | None = None
        self._stretch_x: float = 1.0   # horizontal stretch (1920/1440 = 1.333 for 4:3→16:9)
        self._stretch_y: float = 1.0   # vertical scale relative to 1080p baseline
        self._procs: list = []           # [sl_proc, ff_proc]
        self._non_latin_streak: int = 0
        self._non_english_warned: bool = False
        # Live auto-calibration state: while _calib_needed, the OCR loop fires one Claude vision
        # classification roughly every AUTO_CALIBRATE_INTERVAL_SECONDS (on frames that actually
        # have killfeed candidates) until a clean killfeed is captured and a tight zone is locked.
        self._calib_needed: bool = False
        self._last_calib_attempt: float = 0.0
        self._calib_attempts: int = 0
        self._calib_candidate: dict | None = None   # first-strike zone, awaiting confirmation
        # Match-boundary frame capture (data collection for future squad-eliminated/placement/
        # lobby screen detection; see config.SAVE_BOUNDARY_FRAMES). Independent of killfeed
        # detection -- these screens replace the killfeed entirely, so capture unconditionally.
        self._last_boundary_capture: float = 0.0
        # Endgame burst capture (bead 0ef win-screen collection): when a squads read is <=THRESH the
        # final fight is on; burst-save frames until this wall-clock to catch the Victory/placement screen.
        self._endgame_burst_until: float = 0.0
        self._last_endgame_burst_frame: float = 0.0
        # Squads-left observed-placement tracking (bead hmz, log-only). Monotonic non-increasing over
        # a match; a LARGE jump UP (e.g. 3 -> 18) means a new match. Small ups (16->18) are OCR digit
        # misreads (6<->8) -- smoothed out by requiring a value to repeat before committing.
        self._last_squads_read: float = 0.0
        self._squads_left: int | None = None
        self._squads_pending: int | None = None
        self._squads_pending_n: int = 0   # consecutive confirming reads for the pending candidate
        self._squads_pending_ts: float = 0.0  # wall-clock when the current decrease candidate was FIRST
                                               # seen -- the real wipe is ~here, not at (lagged) commit
        # Placement correlation (bead hmz): a squads-left DECREMENT means a squad in this lobby was
        # wiped (placing Nth). Correlate it with the killfeed elimination(s) that caused it. FIRST
        # goal per advisor -- TEST COVERAGE: do decrements coincide with captured elims at all (the
        # feed is comprehensive but our OCR capture of it is not)? Log-only; attribution/ELO later.
        self._recent_elims: deque = deque(maxlen=60)   # (epoch_ts, victim) for Kill/BleedOut
        self._decr_total: int = 0
        self._decr_with_elims: int = 0
        # A committed decrement is correlated LATER, not at commit: an elim only enters _recent_elims
        # when flush_old_events fires (EVENT_WINDOW=6s after its last read), but a decrement can commit
        # ~1-4s after the wipe, BEFORE its causing elims have flushed in. So queue the decrement and
        # evaluate coverage once the elims have matured. Each entry: (anchor_ts, drop, placed_from, to).
        self._pending_placements: list = []
        # Event-triggered squads re-read: an elimination makes a squads-left decrement likely, so read
        # the counter right after one (min 1s apart) instead of only every SQUADS_TRACK_INTERVAL_SECONDS.
        # Cheaper than a uniform fast grid (fires only when kills happen) and pins the read ~1s from the
        # finishing kill, tightening the decrement<->elim correlation window. Killfeed OCR already runs
        # ~2x/s/stream, so one extra squads read per kill-cluster is marginal cost.
        self._squads_read_asap: bool = False
        # Completed events killed by the parse gate in _write_events. An INSTANCE counter because
        # that gate is in another method; run()'s stats print drains it. Previously the single
        # largest identified per-event loss with no counter anywhere.
        self._dropped_parse: int = 0
        # write-phase attribution (bead: throughput holes). 'write' was ONE timer over three
        # unrelated mechanisms; these split it. INSTANCE dicts for the same reason as
        # _dropped_parse: the timed code is in _write_events, run()'s stats print drains them.
        #   write.lockwait -- blocked acquiring the worker-shared db_lock
        #   write.parse    -- parse_killfeed_line itself (fuzzy name matching, under db_lock)
        #   write.pairs    -- killfeed_pairs.resolve
        #   write.db       -- db_log.insert_event (module _write_lock + sqlite + sticky chains)
        self._wr_phase = defaultdict(float)
        self._wr_phase_n = defaultdict(int)
        self._squads_lowres_logged: bool = False   # one-time notice when a sub-900p stream is skipped
        # Observed match-boundary detection (bead 0ef). When read_squads_left returns None (between
        # matches) we run detect_game_state on the same frame to catch the pre-drop 'begin' screen,
        # which precedes the new game's first kill -> a precise boundary. Debounced so ONE game_begin
        # is emitted per begin span (the screen persists minutes): _in_begin latches on emit and only
        # clears when an in-match squads read proves the match actually started.
        self._gs_pending: str = ""          # candidate state awaiting confirmation
        self._gs_pending_n: int = 0         # consecutive confirming reads
        self._gs_pending_ts: float = 0.0    # wall-clock when the current candidate state was FIRST seen
        self._in_begin: bool = False        # currently inside an emitted begin span (debounce latch)
        self._gs_unknown_n: int = 0         # consecutive non-begin reads; clears _in_begin for streams
                                            # with no squads signal (sub-900p) once the begin screen ends
        self._last_gamestate_read: float = 0.0   # throttle for the begin-screen OCR (own interval)
        # Post-match SUMMARY end-screen detection (bead 0ef). Runs regardless of the squads gate (the
        # end screen shows while the streamer may still be spectating). One game_end per end span:
        # _in_end latches on emit; cleared when active play resumes (a squads DECREASE / new match) or
        # the end screen has been gone for a couple reads.
        self._last_endscreen_read: float = 0.0   # throttle for the end-screen OCR (own interval)
        self._end_pending_n: int = 0             # consecutive end-screen confirmations
        self._end_pending_ts: float = 0.0        # wall-clock when the end screen was FIRST seen
        self._in_end: bool = False               # inside an emitted end span (debounce latch)
        self._end_absent_n: int = 0              # consecutive non-end reads; clears _in_end
        # Spectate/death: while dead-spectating, the killfeed KEEPS being logged (same-lobby kills
        # that belong in this match -- see _write_events) but the SQUADS state machine is gated
        # (its wipes/placement would mis-attribute). Cleared after a couple non-spectate reads
        # (revive back to gameplay, or the next game).
        self._spectating: bool = False
        self._spectate_absent_n: int = 0
        self._last_squads_persist: float = 0.0   # throttle for the squads_read continuity heartbeat
        self._last_spectate_persist: float = 0.0 # throttle for the 'spectate' continuity heartbeat
        self._in_lobby: bool = False             # debounce latch: one 'lobby' boundary per lobby visit
        self._last_zone_drop: float = 0.0        # zone-health monitor cooldown (survives reconnects)
        self._last_ranked_recheck: float = 0.0   # mid-session ranked-badge recheck throttle
        self._ranked_recheck_fails: int = 0      # consecutive failed rechecks (success resets)
        self._last_victory_check: float = 0.0    # CHAMPION banner check throttle (endgame window only)
        self._won_this_game: bool = False        # latch: one victory game_end per game (cleared on
                                                 # the next game's squads_reset / game_begin)
        self._last_event_ts: float = 0.0         # wall-clock of the last killfeed row we wrote. Proves
                                                 # this worker is productive, so the periodic top-N
                                                 # refresh won't evict it mid-game (see main()).
        self._last_frame_ts: float = 0.0         # wall-clock of the last DECODED frame. Pipe-health
                                                 # heartbeat for the stall watchdog in main(): unlike
                                                 # _last_event_ts it is content-independent, so a game
                                                 # with no kills still ticks it. Stays 0.0 until the
                                                 # first frame arrives, which is what keeps a worker
                                                 # that is merely still warming up from being killed.
        self._gate_no_ingame: bool = False        # last rank-gate sample saw ZERO in-game frames
        self._no_ingame_streak: int = 0           # consecutive such samples -> drop early, don't
                                                  # burn the full not-ranked wait cycle on a lobby-sitter
        self._profile_logged: bool = False        # one stream_profile outcome per attach, not per check
        self._squad_eliminated: bool = False      # squad is OUT (SQUAD ELIMINATED / placement read).
                                                  # Until this latches, a spectating streamer is still
                                                  # watching their OWN squad's game -- see _check_end_screen.

    def stop(self):
        self._stop.set()
        for p in self._procs:
            p.terminate()

    # ------------------------------------------------------------------
    def _open_stream(self):
        try:
            container, procs = open_stream(self.username)
            self._procs = procs
            return container
        except Exception as e:
            print(f"[{self.streamer}] ERROR opening stream: {e}")
            return None

    def _sample_is_ranked(self, container: av.container.Container) -> bool:
        """Read a few frames and return True if any shows a ranked badge."""
        checked = 0
        for packet in container.demux(video=0):
            if checked >= RANKED_CHECK_FRAMES:
                break
            try:
                for frame in packet.decode():
                    arr = frame.to_ndarray(format='bgra')
                    if is_ranked_game(arr, arr.shape[1], arr.shape[0]):
                        return True
                    checked += 1
                    break
            except Exception:
                pass
        return False

    def _sample_is_master_pred(self, container: av.container.Container) -> bool:
        """Master/Predator daily gate (bead 2mo). Classify this streamer's rank ONCE per day from
        IN-GAME frames -- the rank badge only renders during a live match; menus/lobbies lack it and
        their red UI would false-trigger Predator. Cache the tier for the day; a below-Master streamer
        is re-checked the next day (they may have ranked up). Colour-only (rank_gate), no OCR of the
        badge -- the only OCR here is the squads-HUD read that confirms the frame is in-game."""
        cached = rank_gate.cached_tier(self.streamer)
        if cached is not None:
            self._gate_no_ingame = False
            return rank_gate.should_collect(cached)

        def ocr_region(reg):
            proc = preprocess_for_easyocr(reg)[0]
            return ocr_with_easyocr(proc, color_img=reg)

        votes: list[str] = []
        checked = 0
        last_badge = None                           # (crop, red, pur) of the last in-game frame, for sampling
        for packet in container.demux(video=0):
            if checked >= MASTER_PRED_MAX_FRAMES or len(votes) >= MASTER_PRED_MIN_INGAME:
                break
            try:
                for frame in packet.decode():
                    checked += 1
                    arr = frame.to_ndarray(format='bgra')
                    squads, _, _ = read_squads_left(arr, ocr_region)
                    if squads is None:
                        break                       # not in-game -> don't classify off a lobby/menu frame
                    bgr = cv2.cvtColor(arr, cv2.COLOR_BGRA2BGR)
                    badge = rank_gate._crop_badge(bgr)
                    red, pur = rank_gate._band_fracs(badge)
                    votes.append(rank_gate.classify_from_bands(red, pur))
                    last_badge = (badge, red, pur)
                    break                           # one frame per packet
            except Exception:
                pass

        tier = rank_gate.aggregate(votes, min_votes=MASTER_PRED_MIN_INGAME)
        if tier is None:
            # too few in-game frames (streamer still in lobby) -> undecided; do NOT cache, retry later.
            # ZERO in-game frames is a stronger signal than "too few": the streamer isn't in a match at
            # all. _detect_killfeed counts those to drop early instead of paying the full wait cycle.
            self._gate_no_ingame = (len(votes) == 0)
            print(f"[{self.streamer}] Master/Pred check: only {len(votes)} in-game frame(s) — retrying.")
            return False
        self._gate_no_ingame = False
        rank_gate.set_tier(self.streamer, tier)
        if RANK_GATE_SAMPLE_LOG and last_badge is not None:  # passive cross-rank sample capture (incl. Diamond in OTHER)
            rank_gate.record_sample(self.streamer, tier, last_badge[1], last_badge[2], last_badge[0])
        keep = rank_gate.should_collect(tier)
        print(f"[{self.streamer}] Rank classified {tier} (cached today) — "
              f"{'collecting' if keep else 'skipping (re-check tomorrow)'}.")
        return keep

    def _detect_killfeed(self, container: av.container.Container,
                         fw: int, fh: int) -> list[dict]:
        """Keep sampling frames until >= DETECT_MIN_LINES regions are found."""
        attempt = 0
        not_ranked_streak = 0
        wait_cycles = 0

        def _profile(outcome: str) -> None:
            """Record ONE outcome per attach attempt (see stream_profile: this is the evidence that
            stops rotation re-picking a channel that isn't playing ranked today)."""
            if self._profile_logged:
                return
            self._profile_logged = True
            try:
                stream_profile.record(self.username, outcome)
            except Exception:
                pass

        while not self._stop.is_set():
            attempt += 1
            if attempt > DETECT_MAX_ATTEMPTS:
                print(f"[{self.streamer}] No killfeed found after {DETECT_MAX_ATTEMPTS} attempts — dropping, rotating to next streamer.")
                _profile(stream_profile.NOT_RANKED)
                return []
            regions, n_read = detect_for_stream(
                container, fw, fh,
                content_x0=self._content_x0,
                content_x1=self._content_x1,
                search_zone=self._search_zone,
            )
            if len(regions) >= DETECT_MIN_LINES:
                coords = [(r['left'], r['top'], r['width'], r['height']) for r in regions]
                print(f"[{self.streamer}] Detected {len(regions)} killfeed lines "
                      f"(attempt {attempt}, {n_read} frames): {coords}")
                # Deliberately NOT recorded as a ranked hit: a killfeed only proves they are in a
                # MATCH, and Mixtape has one too. The positive is recorded when the mid-session
                # badge recheck confirms ranked (see _check_ranked_mode), so the profile counts
                # confirmed ranked sessions rather than "was playing something".
                return regions

            if RANKED_STREAMS_ONLY:
                gate_ok = (self._sample_is_master_pred(container) if MASTER_PRED_ONLY
                           else self._sample_is_ranked(container))
                if gate_ok:
                    not_ranked_streak = 0
                    self._no_ingame_streak = 0
                    print(f"[{self.streamer}] Detection attempt {attempt}: "
                          f"only {len(regions)} line(s) found — "
                          f"{'master/pred' if MASTER_PRED_ONLY else 'ranked'} game active, retrying...")
                else:
                    # Zero in-game frames repeatedly = not in a match at all (lobby/menus/offline
                    # scene). Drop now rather than paying RANKED_NOT_RANKED_WAIT x
                    # RANKED_MAX_WAIT_CYCLES (~10 min) of decode to reach the same conclusion.
                    if self._gate_no_ingame:
                        self._no_ingame_streak += 1
                        if self._no_ingame_streak >= NOT_INGAME_DROP_STREAK:
                            print(f"[{self.streamer}] No in-game frames in "
                                  f"{self._no_ingame_streak} consecutive rank-gate samples — "
                                  f"not playing; dropping early, rotating to next streamer.")
                            _profile(stream_profile.NO_INGAME)
                            return []
                    else:
                        self._no_ingame_streak = 0
                    not_ranked_streak += 1
                    if not_ranked_streak >= RANKED_NOT_RANKED_STREAK:
                        wait_cycles += 1
                        if wait_cycles >= RANKED_MAX_WAIT_CYCLES:
                            print(f"[{self.streamer}] Not in ranked after "
                                  f"{wait_cycles} wait cycles — dropping, rotating to next streamer.")
                            _profile(stream_profile.NOT_RANKED)
                            return []
                        print(f"[{self.streamer}] Not in ranked game — "
                              f"waiting {RANKED_NOT_RANKED_WAIT}s before retry "
                              f"({wait_cycles}/{RANKED_MAX_WAIT_CYCLES})...")
                        self._stop.wait(RANKED_NOT_RANKED_WAIT)
                        not_ranked_streak = 0
                    else:
                        print(f"[{self.streamer}] Detection attempt {attempt}: "
                              f"only {len(regions)} line(s) found — not ranked ({not_ranked_streak}/{RANKED_NOT_RANKED_STREAK})...")
            else:
                print(f"[{self.streamer}] Detection attempt {attempt}: "
                      f"only {len(regions)} line(s) found — waiting for gameplay...")
        return []

    # ------------------------------------------------------------------
    def run(self):
        print(f"[{self.streamer}] Connecting to twitch.tv/{self.username}...")
        container = self._open_stream()
        if container is None:
            return

        # A stream can open but expose no video track (observed live on 'Notworkinmd', 2026-07-10):
        # container.demux(video=0) then raises IndexError from the for-statement's iterator setup,
        # BEFORE any try/except below, crashing the worker thread ungracefully. Guard it here so a
        # no-video stream degrades exactly like an unopenable one — return and let the parent's
        # worker-died rotation handle it. (bd TesseractApexOCR-rba)
        if not container.streams.video:
            print(f"[{self.streamer}] ERROR: stream has no video track — dropping, rotating.")
            return

        print(f"[{self.streamer}] Stream opened. Detecting killfeed regions...")

        # Get frame dimensions from stream metadata
        fw, fh = _get_frame_dimensions(container)

        # Resolution gate: below MIN_STREAM_HEIGHT the killfeed OCRs too poorly to be worth a worker
        # slot (see the config note -- mean victim confidence there sits under CONF_FLOOR, so the
        # average row cannot enter ELO anyway). Checked HERE, before killfeed detection and zone
        # calibration, so a low-res stream costs one handshake rather than a full attach. Recorded to
        # stream_profile so rotation stops re-picking it today; resolution is a stable property, but
        # the daily reset still lets a streamer who upgrades their broadcast come back tomorrow.
        if MIN_STREAM_HEIGHT and fh and fh < MIN_STREAM_HEIGHT:
            print(f"[{self.streamer}] {fw}x{fh} is below {MIN_STREAM_HEIGHT}p — killfeed OCR too "
                  f"unreliable to be worth a slot; dropping, rotating to next streamer.")
            try:
                stream_profile.record(self.username, stream_profile.LOW_RES)
            except Exception:
                pass
            return

        # Detect black bars and stretch factors from the first available frame
        for packet in container.demux(video=0):
            try:
                for frame in packet.decode():
                    arr = frame.to_ndarray(format='bgra')
                    self._content_x0, self._content_x1 = detect_content_x_bounds(arr)
                    break
            except Exception:
                pass
            break

        content_w = (self._content_x1 or fw) - self._content_x0
        self._stretch_x = fw / content_w if content_w > 0 else 1.0
        self._stretch_y = fh / 1080.0

        if self._content_x0 > fw * 0.02:
            print(f"[{self.streamer}] Black bars detected: game content "
                  f"x={self._content_x0}–{self._content_x1} ({content_w}px / {fw}px), "
                  f"stretch_x={self._stretch_x:.3f}")
        if abs(self._stretch_y - 1.0) > 0.05:
            print(f"[{self.streamer}] Non-1080p stream: {fw}×{fh}, stretch_y={self._stretch_y:.3f}")

        # Resolve any INSTANT zone (hardcoded STREAMER_SEARCH_ZONES / previously-cached / prior
        # bypass) — no network, no blocking. If none exists, the streamer starts on the generic
        # box and is calibrated LIVE in the OCR loop below: one Claude vision classification
        # roughly once a minute (only on frames that have killfeed candidates) until a clean
        # killfeed is captured, then the tight zone is locked in live and polling stops.
        if self._search_zone is None and AUTO_CALIBRATE_ZONES:
            static = resolve_static_zone(self.streamer)
            if static == BYPASS:
                print(f"[{self.streamer}] Bypassed (cached) — killfeed overlay could not be "
                      f"reliably isolated for this streamer. Not OCR-ing. Rotating to next streamer.")
                container.close()
                return
            elif static is not None:
                self._search_zone = static
                print(f"[{self.streamer}] Using cached calibrated zone: {static}")
            else:
                self._calib_needed = True

        # Phase 1: detect killfeed line positions
        killfeed_lines = self._detect_killfeed(container, fw, fh)
        if not killfeed_lines:
            container.close()
            return

        max_width = max(line["width"] for line in killfeed_lines)
        max_width_upscaled = max_width * 2
        event_tracker = defaultdict(list)
        event_crops: dict[str, np.ndarray] = {}
        # Pair verdicts ride to the flush in a PARALLEL dict keyed the same way as event_crops --
        # deliberately NOT by widening event_tracker's (timestamp, text) tuples. _icon_vote (`for
        # (_, txt) in ...`) and pick_best_variant (`for timestamp, text in ...`) both unpack exactly
        # two, and _icon_vote runs on every flush because ICON_VOTE_LOG is True, so a third element
        # would raise ValueError on the first flushed track in every worker. (bead 6ph)
        event_evidence: dict[str, list] = {}
        # Screen position + first-seen per track, same parallel-dict pattern and for the same
        # reason (bead 8a8). See _note_line_position for what the position is FOR.
        event_pos: dict[str, dict] = {}
        last_process    = 0.0
        _frames_active  = 0      # frames where killfeed was visible → OCR ran
        _frames_skipped = 0      # frames where killfeed was blank   → OCR skipped
        _last_stats_ts  = time.time()
        _STATS_INTERVAL = 60     # seconds between stats log lines
        # Per-phase wall time inside the frame loop (bead: 2.5%-of-supply throughput). There is no
        # timing anywhere else in the capture path, so the loop's 40x deficit could not be localised.
        # The load-bearing phase is `demux`: time BLOCKED waiting for bytes means we are
        # frame-STARVED and the cause is upstream (ffmpeg fully decodes 1080p60 before decimating to
        # STREAM_DECODE_FPS, six copies at once); time in detect/ndarray/ocr means we are
        # COMPUTE-bound and the cause is ours. Everything else here exists to answer that.
        _phase   = defaultdict(float)   # phase -> seconds accumulated this interval
        _phase_n = defaultdict(int)     # phase -> times entered
        _dropped_noise = 0   # lines killed by looks_like_noise (also absorbs total OCR failure:
                             # ocr_with_easyocr returns "" -> len 0 < MIN_TEXT_LENGTH)
        _dropped_parse = 0   # completed events killed by the parse gate in _write_events
        _zh_active = _zh_skipped = 0   # zone-health rolling window (accumulates across stats
                                       # intervals; reset on each health evaluation)

        # Phase 2: OCR loop — continues on the same container
        try:
            _demux_it = container.demux(video=0)
            while True:
                if self._stop.is_set():
                    break
                # THE DISCRIMINATOR. next() blocks until ffmpeg hands over a packet, so this is
                # exactly "time spent waiting for frames" as opposed to "time spent working".
                _t0 = time.perf_counter()
                try:
                    packet = next(_demux_it)
                except StopIteration:
                    break
                finally:
                    _phase['demux'] += time.perf_counter() - _t0
                    _phase_n['demux'] += 1
                _t0 = time.perf_counter()
                try:
                    frames = packet.decode()
                except Exception:
                    continue
                finally:
                    _phase['decode'] += time.perf_counter() - _t0
                    _phase_n['decode'] += 1

                for frame in frames:
                    if self._stop.is_set():
                        break

                    # Reset the readtext-attribution label each frame so OCR from unlabeled paths
                    # (zone recalibration etc.) lands in 'other' instead of the previous label.
                    _ocr_tl.phase = 'other'
                    now = time.time()
                    # Pipe-health heartbeat: stamped on EVERY decoded frame, deliberately BEFORE the
                    # FRAME_PROCESS_INTERVAL gate below, so it measures whether the stream is still
                    # delivering rather than whether we chose to process this frame (bead 0cg).
                    self._last_frame_ts = now
                    if now - last_process < FRAME_PROCESS_INTERVAL:
                        continue
                    last_process = now

                    # Drain matured placement decrements (bead hmz): evaluate coverage once the causing
                    # elims have had time to flush into _recent_elims (EVENT_WINDOW + margin after the
                    # wipe). The window is time-anchored, so a late evaluation is exact.
                    if self._pending_placements:
                        _mature = EVENT_WINDOW + 3
                        _still = []
                        for anchor, drop, pfrom, pto in self._pending_placements:
                            if now - anchor < _mature:
                                _still.append((anchor, drop, pfrom, pto))
                                continue
                            lead = SQUADS_TRACK_INTERVAL_SECONDS + 2   # wipe precedes the visible drop
                            vics = [v for (t, v) in self._recent_elims if t >= anchor - lead]
                            self._decr_total += 1
                            if vics:
                                self._decr_with_elims += 1
                            cov = f"{self._decr_with_elims}/{self._decr_total}"
                            print(f"[Placement:{self.streamer}] {drop} squad(s) wiped "
                                  f"(placed ~{pfrom}..{pto + 1}); {len(vics)} elim(s) in "
                                  f"~{now - (anchor - lead):.0f}s window: {vics[-4:]}  "
                                  f"[decr-coverage {cov}]")
                        self._pending_placements = _still

                    _t0 = time.perf_counter()
                    frame_bgra = frame.to_ndarray(format='bgra')
                    _phase['ndarray'] += time.perf_counter() - _t0
                    _phase_n['ndarray'] += 1
                    fh_cur, fw_cur = frame_bgra.shape[:2]

                    if SAVE_BOUNDARY_FRAMES and now - self._last_boundary_capture >= BOUNDARY_FRAME_INTERVAL_SECONDS:
                        self._last_boundary_capture = now
                        boundary_dir = BOUNDARY_FRAME_DIR / self.streamer
                        boundary_dir.mkdir(parents=True, exist_ok=True)
                        cv2.imwrite(
                            str(boundary_dir / f"{int(now)}.jpg"),
                            cv2.cvtColor(frame_bgra, cv2.COLOR_BGRA2BGR),
                        )

                    # Endgame burst capture: while inside a low-squads window (set below when a read is
                    # <=THRESH), save frames fast to catch the transient Victory/placement screen.
                    if (SAVE_ENDGAME_BURST_FRAMES and now < self._endgame_burst_until
                            and now - self._last_endgame_burst_frame >= ENDGAME_BURST_INTERVAL_SECONDS):
                        self._last_endgame_burst_frame = now
                        eg_dir = ENDGAME_BURST_DIR / self.streamer
                        eg_dir.mkdir(parents=True, exist_ok=True)
                        cv2.imwrite(
                            str(eg_dir / f"{int(now)}.jpg"),
                            cv2.cvtColor(frame_bgra, cv2.COLOR_BGRA2BGR),
                        )

                    # Post-match SUMMARY end-screen detection (bead 0ef). Runs INDEPENDENTLY of the
                    # squads gate below: the end screen appears while the streamer may still be in a
                    # death-spectate (squads counter readable), which is exactly when the squads-gated
                    # begin/end path is skipped. Self-throttled to GAME_STATE_END_INTERVAL_SECONDS.
                    if GAME_STATE_TRACK_ENABLED and fh_cur >= GAME_STATE_MIN_FRAME_HEIGHT:
                        _ocr_tl.phase = 'endscreen'
                        _t0 = time.perf_counter()
                        self._check_end_screen(frame_bgra, now)
                        _phase['endscreen'] += time.perf_counter() - _t0
                        _phase_n['endscreen'] += 1
                        # CHAMPION victory banner (2026-08-10): the winner's screen shows a huge
                        # red CHAMPION strip for ~5-10s at the winning kill -- BEFORE the RP
                        # summary streamers skip in seconds. Only checked while the endgame
                        # window is armed (a squads read <= ENDGAME_BURST_SQUADS_THRESH), which
                        # also excludes the game-start 'champion squad' intro (20 squads alive).
                        if (now < self._endgame_burst_until and not self._won_this_game
                                and now - self._last_victory_check >= VICTORY_CHECK_INTERVAL_SECONDS):
                            self._last_victory_check = now
                            _ocr_tl.phase = 'victory'
                            _t0 = time.perf_counter()
                            try:
                                # scale=2 REQUIRED (hud_recall gate 2026-08-28): victory shares the
                                # end-screen family; the de-upscale lost/corrupted detections there.
                                _won, _vraw = read_victory_banner(
                                    frame_bgra,
                                    lambda reg: ocr_with_easyocr(preprocess_for_easyocr(reg)[0]),
                                )
                            except Exception as _e:
                                _won, _vraw = False, ""
                                if os.environ.get("SQUADS_DEBUG"):
                                    print(f"[SqDbg:{self.streamer}] victory check error: {_e}")
                            # Previously untimed: sat AFTER the endscreen timer closed, hiding a
                            # 583k-px OCR on a 2s armed-window cadence in accounted-vs-wall slack.
                            _phase['victory'] += time.perf_counter() - _t0
                            _phase_n['victory'] += 1
                            if _won:
                                self._won_this_game = True
                                print(f"[GameState:{self.streamer}] CHAMPION victory banner -> "
                                      f"WON GAME (placement 1)")
                                try:
                                    import db_log
                                    db_log.insert_boundary(self.streamer,
                                        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
                                        "game_end", source="victory_banner", raw=_vraw,
                                        placement=1)
                                except Exception as _e:
                                    if os.environ.get("SQUADS_DEBUG"):
                                        print(f"[SqDbg:{self.streamer}] victory persist error: {_e}")

                    # Squads-left observed-placement tracking (bead hmz, log-only). Read the top-right
                    # 'N SQUADS LEFT' HUD ~every SQUADS_TRACK_INTERVAL_SECONDS and log transitions.
                    _since_squads = now - self._last_squads_read
                    _squads_due = _since_squads >= SQUADS_TRACK_INTERVAL_SECONDS          # slow baseline
                    _squads_evt = self._squads_read_asap and _since_squads >= 1.0         # after a kill, min 1s
                    _squads_lowres = fh_cur < SQUADS_MIN_FRAME_HEIGHT   # counter OCRs too poorly below ~900p
                    if SQUADS_TRACK_ENABLED and _squads_lowres and not self._squads_lowres_logged:
                        print(f"[Squads:{self.streamer}] skipping squads reads — "
                              f"{fw_cur}x{fh_cur} below {SQUADS_MIN_FRAME_HEIGHT}p (HUD counter unreliable)")
                        self._squads_lowres_logged = True
                    if (SQUADS_TRACK_ENABLED and not _squads_lowres
                            and not (self._spectating and self._squad_eliminated)
                            and (_squads_due or _squads_evt)):
                        # Gate narrowed 2026-08-24 (was: any spectate). A dead streamer whose SQUAD is
                        # still alive is spectating a TEAMMATE -- the counter on screen is their own
                        # squad's game, and Apex placement is TEAM-based (a dead streamer whose team
                        # wins placed #1), so those reads are legitimately theirs and must keep
                        # flowing. Gating on ANY spectate is what made endgames invisible: reads
                        # stopped at a median of 13 squads left while 739 more kill rows were still
                        # captured, so 'deepest squads seen' measured when the STREAMER died rather
                        # than how the SQUAD placed, and only 4% of matches ever reached <=3 squads.
                        # Once the squad is actually out (_squad_eliminated, latched by the SQUAD
                        # ELIMINATED banner / end screen) the remaining drain belongs to other squads,
                        # so tracking stops there and cur re-syncs at the next game's reset.
                        # (The killfeed IS logged throughout -- those are real opponent kills.)
                        self._last_squads_read = now
                        _evt_read = self._squads_read_asap
                        self._squads_read_asap = False
                        _ocr_tl.phase = 'squads'
                        _t0 = time.perf_counter()
                        # scale=2 REQUIRED (hud_recall gate 2026-08-28): the squads counter is SMALL
                        # HUD text; scale=1 lost 21/80 detections and misread 2 values outright.
                        sq, pl, _raw = read_squads_left(
                            frame_bgra,
                            lambda reg: ocr_with_easyocr(preprocess_for_easyocr(reg)[0]),
                        )
                        _phase['squads'] += time.perf_counter() - _t0
                        _phase_n['squads'] += 1
                        if os.environ.get("SQUADS_DEBUG"):
                            print(f"[SqDbg:{self.streamer}] t={now:.1f} sq={sq} pl={pl} "
                                  f"cur={self._squads_left} pend={self._squads_pending} "
                                  f"evt={int(_evt_read)} raw={_raw!r}")
                        if sq is not None:
                            # Endgame burst arm: a low squads read means the final fight is on. Open a
                            # capture window so the next frames catch the 2->1 wipe + Victory/placement
                            # screen (raw-exemplar collection to tune the win detector; see config).
                            # Arm the endgame window on any low read. The frame SAVER is gated
                            # separately by SAVE_ENDGAME_BURST_FRAMES (temp collection toggle);
                            # the window itself also gates the CHAMPION victory-banner check, so
                            # it must arm regardless of the saver toggle.
                            if sq <= ENDGAME_BURST_SQUADS_THRESH:
                                self._endgame_burst_until = now + ENDGAME_BURST_SECONDS
                            # A readable squads HUD proves an ACTIVE match -> any begin span is over.
                            # Clear the begin latch + game-state candidate so the NEXT begin re-fires.
                            self._in_begin = False
                            self._in_lobby = False
                            self._gs_pending = ""
                            self._gs_pending_n = 0
                            self._gs_unknown_n = 0
                            cur = self._squads_left
                            # Smoothing that survives event-triggered fast reads. squads-left is
                            # monotonically non-increasing within a match, so:
                            #   * DECREASE (sq < cur): accumulate consecutive below-cur, non-increasing
                            #     reads and commit once enough agree. A lone digit misread-down
                            #     (18->16) bounces back up next read (-> 18 == cur), resetting the
                            #     count, so it never commits; a real decline (10->9->8) keeps reading
                            #     lower and commits. GRADUATED confirmation: a small drop needs 2
                            #     reads, a large drop needs 3-4 -- this kills tens-digit misreads
                            #     (11->1, drop 10) without hard-rejecting a genuine big drop after a
                            #     menu/None gap (which would strand cur at a stale high value forever).
                            #   * INCREASE (sq > cur): only a LARGE jump (>=5) is a new match, confirmed
                            #     by two identical reads; small increases are OCR misreads, ignored.
                            committed = False
                            new_match = False
                            if cur is None:
                                committed = True
                            elif sq == cur:
                                self._squads_pending = None
                                self._squads_pending_n = 0
                                # Continuity heartbeat: a STEADY counter never commits, but C5 still
                                # needs periodic squads_read rows to prove the HUD held across this
                                # lull (one game) vs. simply having no reads. Throttled.
                                if now - self._last_squads_persist >= SQUADS_READ_HEARTBEAT_SECONDS:
                                    try:
                                        import db_log
                                        db_log.insert_boundary(self.streamer,
                                            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
                                            "squads_read", squads_before=cur, squads_after=sq,
                                            players_left=pl, source="squads")
                                        self._last_squads_persist = now
                                    except Exception as _e:
                                        if os.environ.get("SQUADS_DEBUG"):
                                            print(f"[SqDbg:{self.streamer}] heartbeat persist error: {_e}")
                            elif sq < cur:
                                # Tens-digit misread guard (batch #2): "11 SQUADS LEFT" OCR'd as "1"
                                # (common on the death-spectate screen) reads as a single digit equal to
                                # cur's tens OR units digit, implying an impossible 10+ squad drop in one
                                # ~30s read. A real drop from 11-19 to a lone 1-9 never happens (squads
                                # fall ~1 at a time). Reject it so it can't fabricate a squad_wipe/deep
                                # placement -- cur re-syncs at the next real read or the next squads_reset.
                                _tens_misread = (cur >= 11 and sq < 10 and (cur - sq) > 4
                                                 and (sq == cur % 10 or sq == cur // 10))
                                if not _tens_misread:
                                    if self._squads_pending is not None and sq <= self._squads_pending:
                                        self._squads_pending_n += 1
                                    else:
                                        self._squads_pending_n = 1
                                        self._squads_pending_ts = now   # first sight of THIS drop ~= wipe time
                                    self._squads_pending = sq       # track the latest (lowest) candidate
                                    drop = cur - self._squads_pending
                                    need = 2 if drop <= 4 else (3 if drop <= 7 else 4)
                                    if self._squads_pending_n >= need:
                                        committed = True
                            else:  # sq > cur
                                if sq - cur >= 5:
                                    if self._squads_pending == sq:
                                        committed = True
                                        new_match = True
                                    else:
                                        self._squads_pending = sq
                                        self._squads_pending_n = 1
                                # small increase -> OCR misread, ignore
                            if committed:
                                print(f"[Squads:{self.streamer}] {cur} -> {sq} squads left"
                                      f"{f', {pl} players' if pl else ''}"
                                      f"{' (new match)' if new_match else ''}")
                                # Placement-correlation (bead hmz): a DECREASE means cur-sq squad(s)
                                # were wiped, placing ~cur..sq+1. Queue it; coverage is evaluated later
                                # (see the drain above) once the causing elims have flushed into
                                # _recent_elims. Anchor at when the drop was FIRST seen (~the wipe), not
                                # this (lagged) commit.
                                if cur is not None and sq < cur:
                                    anchor = self._squads_pending_ts or now
                                    self._pending_placements.append((anchor, cur - sq, cur, sq))
                                # Persist observed boundary signals (bead 0ef) for match_detector (C5)
                                # to segment on. squads_read is the CONTINUITY trail (a non-increasing
                                # run with no reset -> one game, suppress a gap cut); squads_reset
                                # corroborates a new-match boundary; squad_wipe is the observed
                                # placement (bead hmz). All in events.timestamp's local-time format.
                                try:
                                    import db_log
                                    _bts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
                                    if new_match:
                                        self._won_this_game = False   # next game -> victory latch resets
                                        self._squad_eliminated = False  # ...and the squad is alive again
                                        db_log.insert_boundary(self.streamer, _bts, "squads_reset",
                                            squads_before=cur, squads_after=sq, players_left=pl, source="squads")
                                    elif cur is not None and sq < cur:
                                        _wts = time.strftime("%Y-%m-%d %H:%M:%S",
                                                             time.localtime(self._squads_pending_ts or now))
                                        db_log.insert_boundary(self.streamer, _wts, "squad_wipe",
                                            squads_before=cur, squads_after=sq, players_left=pl, source="squads")
                                    db_log.insert_boundary(self.streamer, _bts, "squads_read",
                                        squads_before=cur, squads_after=sq, players_left=pl, source="squads")
                                    self._last_squads_persist = now
                                except Exception as _e:
                                    if os.environ.get("SQUADS_DEBUG"):
                                        print(f"[SqDbg:{self.streamer}] boundary persist error: {_e}")
                                self._squads_left = sq
                                self._squads_pending = None
                                self._squads_pending_n = 0
                                self._squads_pending_ts = 0.0
                        elif GAME_STATE_TRACK_ENABLED:
                            # squads HUD absent -> BETWEEN matches (for a >=900p stream). Look for the
                            # pre-drop 'begin' screen (see _process_game_state; self-gated to ~30s).
                            _ocr_tl.phase = 'gamestate'
                            _t0g = time.perf_counter()
                            self._process_game_state(frame_bgra, now)
                            _phase['gamestate'] += time.perf_counter() - _t0g
                            _phase_n['gamestate'] += 1
                    elif (GAME_STATE_TRACK_ENABLED and _squads_lowres
                          and fh_cur >= GAME_STATE_MIN_FRAME_HEIGHT):
                        # Sub-900p widening (bead 0ef): the squads COUNTER is unreadable here so the
                        # block above is skipped, but the large begin/end BANNERS still OCR fine -> run
                        # the screen-text boundary detector anyway. No squads read to tell us in-match
                        # vs between, so it runs every ~30s regardless; harmless during play (returns
                        # 'unknown') and the sustained-unknown latch clear lets the NEXT begin re-fire.
                        # Timed since 2026-08-28: this sub-900p path was invisible to phase timing.
                        _ocr_tl.phase = 'gamestate'
                        _t0g = time.perf_counter()
                        self._process_game_state(frame_bgra, now)
                        _phase['gamestate'] += time.perf_counter() - _t0g
                        _phase_n['gamestate'] += 1

                    # Re-detect killfeed position on this frame
                    _t0 = time.perf_counter()
                    new_regions = detect_killfeed_from_frame(
                        frame_bgra, fw_cur, fh_cur,
                        content_x0=self._content_x0,
                        content_x1=self._content_x1,
                        search_zone=self._active_search_zone(),
                    )
                    _phase['detect'] += time.perf_counter() - _t0
                    _phase_n['detect'] += 1
                    if not new_regions:
                        # Killfeed region is blank — nothing to OCR this frame
                        _frames_skipped += 1
                    else:
                        killfeed_lines     = new_regions
                        max_width_upscaled = max(r["width"] for r in killfeed_lines) * 2
                        _frames_active    += 1
                        # Mid-session ranked-mode recheck (2026-08-10): the startup badge gate
                        # never re-runs, so a streamer switching to Mixtape/TDM kept feeding
                        # respawn kills into the BR survival ELO (5.1% of era kills). Sample the
                        # badge ONLY on kill-active frames (in-game HUD present -- a lobby/menu
                        # frame lacks the badge legitimately and must not count). Sustained
                        # absence -> unranked mode -> drop & rotate; cooldown stops rotation
                        # from re-picking the same streamer's Mixtape session.
                        if (RANKED_STREAMS_ONLY and not self._spectating
                                and now - self._last_ranked_recheck >= RANKED_RECHECK_INTERVAL_SECONDS):
                            # not self._spectating (2026-08-11): during dead-spectate the green
                            # 'Queued with Party' matchmaking box renders EXACTLY over the badge
                            # region while spectated kills keep frames kill-active -- 74 drops in
                            # the first day were dominated by ranked pred grinders (Gdolphn x5,
                            # Prodigyacess x6) hit mid-spectate, truncating their endgames.
                            self._last_ranked_recheck = now
                            # NOTE (user-corrected 2026-08-11): the squads HUD proves BR, NOT
                            # ranked -- unranked pubs ALSO show 'N SQUADS LEFT'. A brief
                            # squads-read auto-pass here would have made ranked->pubs switches
                            # invisible forever. The badge is the only ranked discriminator;
                            # the spectate skip above already removes the queue-box occlusion
                            # that caused the day-1 false drops, and transient occlusions
                            # (kill-leader banners) can't survive 3 fails spaced 90s apart.
                            try:
                                _rk_ok = is_ranked_game(frame_bgra, fw_cur, fh_cur)
                            except Exception:
                                _rk_ok = True   # a failed read is not evidence of a mode switch
                            if _rk_ok:
                                self._ranked_recheck_fails = 0
                                # Confirmed ranked play this session -> the profile's positive
                                # evidence (latched to once per attach by _profile_logged).
                                if not self._profile_logged:
                                    self._profile_logged = True
                                    try:
                                        stream_profile.record(self.username, stream_profile.RANKED)
                                    except Exception:
                                        pass
                            else:
                                self._ranked_recheck_fails += 1
                                print(f"[{self.streamer}] ranked-badge recheck: absent on a "
                                      f"kill-active frame "
                                      f"({self._ranked_recheck_fails}/{RANKED_RECHECK_FAILS_TO_DROP})")
                                if self._ranked_recheck_fails >= RANKED_RECHECK_FAILS_TO_DROP:
                                    print(f"[{self.streamer}] No ranked badge across "
                                          f"{self._ranked_recheck_fails} consecutive in-game checks "
                                          f"-> unranked mode (Mixtape/TDM). Dropping, rotating to "
                                          f"another streamer; cooldown "
                                          f"{RANKED_MODE_DROP_COOLDOWN_SECONDS // 60}min.")
                                    _MODE_DROP_UNTIL[self.username] = (
                                        time.time() + RANKED_MODE_DROP_COOLDOWN_SECONDS)
                                    # Persistent counterpart to the in-memory cooldown above, which
                                    # is lost on every daily restart: after enough unranked sessions
                                    # today, rotation stops re-picking this channel entirely.
                                    try:
                                        stream_profile.record(self.username,
                                                              stream_profile.NOT_RANKED)
                                    except Exception:
                                        pass
                                    try:
                                        container.close()
                                    except Exception:
                                        pass
                                    return

                    # Live auto-calibration: while this streamer has no zone yet, fire one Claude
                    # classification on the current candidate regions ~once a minute (only when
                    # regions are actually present). A single frame can mislead (a facecam on a
                    # sparse feed can be mislabeled killfeed), so a zone is only LOCKED once TWO
                    # independent attempts agree (zones_overlap); until then the streamer stays on
                    # the generic box. The ~2-3s vision call briefly stalls this worker's demux
                    # once a minute — a negligible, self-correcting buffer — and stops once locked.
                    if (self._calib_needed and new_regions
                            and now - self._last_calib_attempt >= AUTO_CALIBRATE_INTERVAL_SECONDS):
                        self._last_calib_attempt = now
                        self._calib_attempts += 1
                        zone = attempt_calibration_from_frame(
                            self.streamer, frame_bgra, new_regions,
                            self._content_x0, self._content_x1 or fw_cur, fh_cur,
                        )
                        if zone is not None:
                            if self._calib_candidate is None:
                                self._calib_candidate = zone
                                print(f"[{self.streamer}] Calibration candidate (awaiting a "
                                      f"second agreeing frame to confirm): {zone}")
                            elif zones_overlap(self._calib_candidate, zone):
                                self._search_zone = zone
                                self._calib_needed = False
                                commit_calibrated_zone(self.streamer, zone, fw_cur, fh_cur)
                                print(f"[{self.streamer}] Live-calibrated killfeed zone: {zone}")
                            else:
                                # Disagreement — the earlier candidate was likely a one-off
                                # mislabel; replace it and keep looking.
                                self._calib_candidate = zone
                                print(f"[{self.streamer}] Calibration candidate replaced "
                                      f"(previous did not reproduce): {zone}")
                        if self._calib_needed and self._calib_attempts >= AUTO_CALIBRATE_MAX_ATTEMPTS:
                            self._calib_needed = False
                            print(f"[{self.streamer}] Auto-calibration gave up after "
                                  f"{self._calib_attempts} attempts — staying on generic box.")

                    if new_regions:
                        is_ranked = (not RANKED_ONLY_CROPS) or is_ranked_game(
                            frame_bgra, fw_cur, fh_cur
                        )

                    # This frame's surviving line reads, collected BEFORE any of them is dispatched
                    # to the event tracker. Collecting first is what makes a same-frame comparison
                    # possible at all -- previously each line was tracked the moment it was read, so
                    # two rows of one event were never in scope together (bead 6ph). Each entry is
                    # (line_idx, region_top, text, saving_img, crop_filename); every `continue` below
                    # simply means the line contributes nothing here, exactly as it contributed
                    # nothing before.
                    frame_lines = []

                    for line_idx, line_crop in enumerate(killfeed_lines if new_regions else []):
                        l = line_crop["left"]
                        t = line_crop["top"]
                        w = line_crop["width"]
                        h = line_crop["height"]

                        if t + h > fh_cur or l + w > fw_cur:
                            continue

                        # Small vertical padding for descenders (g, p, y tails).
                        # Kept at 2px to avoid bleeding into adjacent killfeed lines.
                        _PAD = 2
                        t0 = max(0, t - _PAD)
                        t1 = min(fh_cur, t + h + _PAD)
                        # Horizontal padding: killfeed_lines here comes from a single-frame
                        # snapshot (detect_killfeed_from_frame), not the multi-frame average
                        # used at initial calibration. A trailing name/word can still be
                        # rendering in and not yet bright enough to clear the column-projection
                        # threshold when this exact frame was sampled, truncating the crop with
                        # no margin (confirmed: "Enemy Shield Broken -" captured with the legend
                        # name entirely missing, 2026-07-01). Pad both sides defensively.
                        _PAD_X = 25
                        l0 = max(0, l - _PAD_X)
                        l1 = min(fw_cur, l + w + _PAD_X)
                        img = frame_bgra[t0:t1, l0:l1]
                        if USE_EASYOCR:
                            processed, _, gun_positions = preprocess_for_easyocr(
                                img,
                                stretch_x=self._stretch_x,
                                stretch_y=self._stretch_y,
                            )
                        elif USE_TROCR:
                            processed, _, gun_positions = preprocess_for_trocr(
                                img,
                                stretch_x=self._stretch_x,
                                stretch_y=self._stretch_y,
                            )
                        else:
                            processed, _, gun_positions = preprocess(
                                img,
                                stretch_x=self._stretch_x,
                                stretch_y=self._stretch_y,
                            )

                        if isinstance(processed, list):
                            for i in range(len(processed)):
                                if processed[i].shape[1] < max_width_upscaled:
                                    pad = max_width_upscaled - processed[i].shape[1]
                                    processed[i] = cv2.copyMakeBorder(
                                        processed[i], 0, 0, 0, pad,
                                        cv2.BORDER_CONSTANT, value=255
                                    )
                            if is_empty_line(processed[0]):
                                continue
                        else:
                            if processed.shape[1] < max_width_upscaled:
                                pad = max_width_upscaled - processed.shape[1]
                                processed = cv2.copyMakeBorder(
                                    processed, 0, 0, 0, pad,
                                    cv2.BORDER_CONSTANT, value=255
                                )
                            if is_empty_line(processed):
                                continue

                        saving_img = processed[0] if isinstance(processed, list) else processed

                        # --- OCR inference: EasyOCR → TrOCR → Tesseract ---
                        if USE_EASYOCR:
                            # img = original color crop; enables red-glyph knock/kill
                            # classification of icon gaps (see detect_kill_skull -- the
                            # glyph marks a KNOCK, polarity corrected 2026-08-27).
                            _ocr_tl.phase = 'killfeed'
                            _t0 = time.perf_counter()
                            text = ocr_with_easyocr(saving_img, color_img=img)
                            _phase['ocr'] += time.perf_counter() - _t0
                            _phase_n['ocr'] += 1
                        elif USE_TROCR:
                            try:
                                from trocr_inference import ocr_with_trocr
                                text, trocr_conf = ocr_with_trocr(processed, gun_positions, TROCR_MODEL_PATH)
                                if trocr_conf < TROCR_CONF_THRESHOLD:
                                    if SAVE_NOISE_CROPS and is_ranked:
                                        self.noise_crop_saver.maybe_save(saving_img, line_idx, now)
                                    continue
                            except Exception as e:
                                print(f"[{self.streamer}] TrOCR error, falling back to Tesseract: {e}")
                                text = ocr_with_positions(saving_img, TESSERACT_CONFIG)
                        else:
                            text = ocr_with_positions(processed, TESSERACT_CONFIG)

                        if looks_like_noise(text):
                            _dropped_noise += 1
                            if SAVE_NOISE_CROPS and is_ranked:
                                self.noise_crop_saver.maybe_save(saving_img, line_idx, now)
                            continue

                        # Non-Latin script detection (CJK, Cyrillic, etc.)
                        if NON_ENGLISH_DETECTION:
                            if _has_non_latin_script(text):
                                self._non_latin_streak += 1
                                if (self._non_latin_streak >= NON_ENGLISH_THRESHOLD
                                        and not self._non_english_warned):
                                    print(f"[{self.streamer}] WARNING: Non-Latin script "
                                          f"detected — suppressing crop saves for this channel")
                                    self._non_english_warned = True
                            else:
                                if (self._non_english_warned
                                        and self._non_latin_streak >= NON_ENGLISH_THRESHOLD):
                                    print(f"[{self.streamer}] Latin text resumed "
                                          f"— re-enabling crop saves")
                                self._non_latin_streak = 0
                                self._non_english_warned = False

                        crop_filename = ""
                        # Save crop only after OCR confirms killfeed content
                        if (SAVE_CROPS and is_ranked
                                and _has_killfeed_content(text)
                                and not (SKIP_NON_ENGLISH_CROPS and self._non_english_warned)):
                            res = self.crop_saver.maybe_save(saving_img, line_idx, now, raw_img=img)
                            if res:
                                crop_filename = res

                        frame_lines.append((line_idx, t, text, saving_img, crop_filename))

                    # --- Same-frame kill/knock pairing (bead 6ph, log-only until enabled) -------
                    # Two rows of ONE event visible together are separable with no threshold: the
                    # killfeed lists newest first, so the upper row is the finish. Costs no OCR --
                    # it only re-reads text this frame already produced. Wrapped defensively because
                    # an unhandled raise here reaches the worker's outer handler and would KILL the
                    # worker; a pairing failure must never cost capture.
                    pair_signals = {}
                    if PAIR_DETECT_ENABLED and len(frame_lines) >= 2:
                        try:
                            for pv in killfeed_pairs.find_pairs([
                                    killfeed_pairs.LineRead(ref=li, order=top, text=txt)
                                    for li, top, txt, _, _ in frame_lines]):
                                pair_signals.update(pv.signals())
                                if PAIR_VERDICT_LOG:
                                    print(f"[Pair:{self.streamer}] sim={pv.similarity:.2f} "
                                          f"upper->{killfeed_pairs.UPPER_ROW_IS} "
                                          f"'{pv.upper.text[:38]}' | "
                                          f"lower->{killfeed_pairs.LOWER_ROW_IS} "
                                          f"'{pv.lower.text[:38]}'")
                        except Exception as e:
                            print(f"[{self.streamer}] pair detect failed: {type(e).__name__}: {e}")

                    # Assign this frame's reads to tracks by DESCENDING match confidence rather than
                    # by dispatch order, claiming each track at most once (bead 6ph). Two lines in
                    # one frame are two different events -- typically a knock and its own finish,
                    # which read near-identically -- and dispatch is top-to-bottom, so first-come
                    # assignment lets the upper (newer) finish steal the track its own knock has
                    # been feeding. Same asymptotic cost: find_recent_match already scanned every
                    # live track per line; this just collects the scores instead of discarding them.
                    _assign = {}
                    if SAME_FRAME_MERGE_GUARD and len(frame_lines) >= 2:
                        _cands = []
                        for _li, _tp, _tx, _si, _cf in frame_lines:
                            _k, _r = best_recent_match(_tx, event_tracker, now)
                            if _k is not None:
                                _cands.append((_r, _li, _k))
                        _claimed = set()
                        for _r, _li, _k in sorted(_cands, key=lambda c: -c[0]):
                            if _li in _assign or _k in _claimed:
                                continue
                            _assign[_li] = _k
                            _claimed.add(_k)
                        # Every line must be resolved HERE. A line whose best track was claimed by a
                        # higher-scoring line does NOT fall back to find_recent_match -- that would
                        # rediscover the very track just claimed and undo the guard. It opens its own
                        # track instead, which is correct: it is a different event.
                        #
                        # ...but the obvious fallback key -- the line's OWN TEXT -- collides for the
                        # exact case this guard exists for. A knock and its finish read IDENTICALLY
                        # when the detector gives both rows the same marker (it misses the glyph on
                        # ~40% of knocks), so both lines fall through to the same key and merge right
                        # back into one track. Measured before the fix: guard ON still produced ONE
                        # track for an identical-text pair, i.e. a no-op for same-marker pairs, which
                        # is why pair coverage sat at ~4% -- verdicts appeared only where the marker
                        # already differed, i.e. where the icon was already working.
                        #
                        # So disambiguate against keys ALREADY TAKEN THIS FRAME. Deliberately narrow:
                        # it does not consider live tracks nobody claimed, to keep every other path
                        # byte-identical. The suffix is a ZERO-WIDTH SPACE, invisible if ever printed
                        # and cheap for SequenceMatcher (one char on a ~40-char key moves the ratio
                        # by ~2%, far inside the 0.75 join threshold), and it sits at the END so
                        # _gap_marker_class still sees the marker token. The key is a tracker
                        # IDENTITY only -- emitted text comes from pick_best_variant over variants --
                        # so the suffix never reaches raw_text or the DB.
                        _used = set(_claimed)
                        for _li, _tp, _tx, _si, _cf in frame_lines:
                            if _li in _assign:
                                continue
                            _key, _n = _tx, 0
                            while _key in _used:
                                _n += 1
                                _key = _tx + (chr(0x200B) * _n)
                            _assign[_li] = _key
                            _used.add(_key)

                    _opened = []   # tracks that came into existence on THIS frame
                    for line_idx, region_top, text, saving_img, crop_filename in frame_lines:
                        canonical_text = _assign.get(line_idx)
                        if canonical_text is None:
                            canonical_text = find_recent_match(text, event_tracker, now)
                        if canonical_text not in event_tracker or not event_tracker[canonical_text]:
                            _opened.append((canonical_text, region_top))
                        event_tracker[canonical_text].append((now, text))

                        existing_crop, existing_fn = event_crops.get(canonical_text, (None, ""))
                        event_crops[canonical_text] = (saving_img, crop_filename or existing_fn)
                        _sig = pair_signals.get(line_idx)
                        if _sig is not None:
                            event_evidence.setdefault(canonical_text, []).append(_sig)
                        if LINE_POSITION_TRACK:
                            # Wrapped: an unhandled raise here reaches the worker's outer handler
                            # and terminates capture for this channel (bead 8a8).
                            try:
                                _note_line_position(event_pos, canonical_text, now, region_top)
                            except Exception as _e:
                                print(f"[{self.streamer}] line-position note failed: "
                                      f"{type(_e).__name__}: {_e}")

                    # CROSS-FRAME PAIR (source 3). A second line for the same attacker+victim
                    # within ~8s is the finish; the first was the knock. Runs only for tracks that
                    # OPENED this frame, against tracks still live, so it is a few comparisons per
                    # frame at most. Needs first-appearance time and screen position -- which is
                    # exactly why it could not be built before those were recorded, and why the
                    # timestamp-only version of this rule measured pure noise.
                    if (CROSS_FRAME_PAIR_ENABLED or CROSS_FRAME_PAIR_LOG) and _opened:
                        try:
                            _live = [killfeed_pairs.TrackView(key=_k, text=_k,
                                                              first_seen=_p["first"],
                                                              top=_p["top_last"])
                                     for _k, _p in event_pos.items()]
                            for _nk, _ntop in _opened:
                                _sigs = killfeed_pairs.cross_frame_signals(
                                    killfeed_pairs.TrackView(key=_nk, text=_nk, first_seen=now,
                                                             top=_ntop), _live)
                                if not _sigs:
                                    continue
                                if CROSS_FRAME_PAIR_LOG:
                                    print(f"[XPair:{self.streamer}] "
                                          f"'{_nk[:38]}' -> {killfeed_pairs.LATER_IS_KILL}"
                                          + ("" if CROSS_FRAME_PAIR_ENABLED else " (log-only)"))
                                if CROSS_FRAME_PAIR_ENABLED:
                                    for _k, _sig in _sigs.items():
                                        event_evidence.setdefault(_k, []).append(_sig)
                        except Exception as _e:
                            print(f"[{self.streamer}] cross-frame pair failed: "
                                  f"{type(_e).__name__}: {_e}")

                    completed = flush_old_events(event_tracker, now, event_crops, self.streamer,
                                                 event_evidence, event_pos)
                    if completed:
                        _t0 = time.perf_counter()
                        self._write_events(completed)
                        _phase['write'] += time.perf_counter() - _t0
                        _phase_n['write'] += 1

                    if now - _last_stats_ts >= _STATS_INTERVAL:
                        total = _frames_active + _frames_skipped
                        pct   = int(100 * _frames_skipped / total) if total else 0
                        print(f"[{self.streamer}] Frame stats: "
                              f"{_frames_active} active, {_frames_skipped} skipped "
                              f"({pct}% blank)")
                        if PHASE_TIMING_LOG:
                            _wall = now - _last_stats_ts
                            _acct = sum(_phase.values())
                            _parts = " ".join(
                                f"{k} {_phase[k]:.1f}s/{_phase_n[k]}"
                                for k in sorted(_phase, key=lambda k: -_phase[k]) if _phase[k] >= 0.05)
                            # write.* sub-splits are INSIDE 'write' -- printed for attribution,
                            # excluded from accounted (they would double-count).
                            _wsub = " ".join(
                                f"{k} {self._wr_phase[k]:.1f}s/{self._wr_phase_n[k]}"
                                for k in sorted(self._wr_phase, key=lambda k: -self._wr_phase[k])
                                if self._wr_phase[k] >= 0.05)
                            self._wr_phase.clear()
                            self._wr_phase_n.clear()
                            _dp = self._dropped_parse
                            self._dropped_parse = 0
                            print(f"[{self.streamer}] Phase {_wall:.0f}s wall | {_parts} | "
                                  + (f"{_wsub} | " if _wsub else "")
                                  + f"accounted {_acct:.1f}s "
                                  f"({int(100 * _acct / _wall) if _wall else 0}%) | "
                                  f"dropped noise={_dropped_noise} parse={_dp}")
                            # Real readtext accounting: actual OCR invocations per phase label,
                            # undiluted by internal-throttle early returns (this thread's own
                            # accumulator -- see _ocr_account). n/Mpx/sec per phase.
                            _rt = getattr(_ocr_tl, 'stats', None)
                            if _rt:
                                _rt_parts = " ".join(
                                    f"{k} {v[0]}/{v[1]:.1f}Mpx/{v[2]:.1f}s"
                                    for k, v in sorted(_rt.items(), key=lambda kv: -kv[1][2]))
                                _rt.clear()
                                print(f"[{self.streamer}] OCRcalls {_rt_parts}")
                        # Zone-health monitor (2026-08-09): a calibrated zone yielding ~all-blank
                        # frames while the squads HUD proves this stream is IN GAME is a zone that
                        # misses the feed (a sliver lock, or the streamer moved their layout).
                        # Cached zones were previously trusted FOREVER -- Gild ran 85% blank in
                        # game for days on a 0.04-tall zone. Drop the zone, fall back to the
                        # generic box, and let live recalibration re-lock a correct one (the
                        # two-agreement lock + sliver guards prevent a bad re-lock).
                        _zh_active += _frames_active
                        _zh_skipped += _frames_skipped
                        if _zh_active + _zh_skipped >= ZONE_HEALTH_MIN_FRAMES:
                            _zh_total = _zh_active + _zh_skipped
                            _zh_blank = 100.0 * _zh_skipped / _zh_total
                            _in_game = (self._last_squads_persist > 0
                                        and now - self._last_squads_persist
                                        <= ZONE_HEALTH_INGAME_WINDOW_SECONDS)
                            if (isinstance(self._search_zone, dict) and _in_game
                                    and _zh_blank >= ZONE_HEALTH_BLANK_PCT
                                    and now - self._last_zone_drop >= ZONE_HEALTH_COOLDOWN_SECONDS):
                                print(f"[ZoneHealth:{self.streamer}] {_zh_blank:.0f}% blank over "
                                      f"{_zh_total} frames while IN GAME -> zone "
                                      f"{self._search_zone} misses the feed. Dropping to the "
                                      f"generic box and recalibrating.")
                                try:
                                    invalidate_cached_zone(self.streamer)
                                except Exception as _e:
                                    print(f"[ZoneHealth:{self.streamer}] invalidate error: {_e}")
                                self._search_zone = None
                                self._calib_needed = True
                                self._calib_attempts = 0
                                self._calib_candidate = None
                                self._last_zone_drop = now
                            _zh_active = _zh_skipped = 0
                        _frames_active = _frames_skipped = 0
                        _phase.clear(); _phase_n.clear()
                        _dropped_noise = 0
                        _last_stats_ts = now

        except Exception as e:
            if not self._stop.is_set():
                print(f"[{self.streamer}] Stream error: {e}")
        finally:
            try:
                container.close()
            except Exception:
                pass
            for p in self._procs:
                p.terminate()
            print(f"[{self.streamer}] Worker stopped. "
                  f"Crops saved: {self.crop_saver.saved}, skipped: {self.crop_saver.skipped} | Noise crops saved: {self.noise_crop_saver.saved}")

    def _active_search_zone(self):
        """The killfeed search zone for the CURRENT screen state.

        The spectate view inserts chrome above the game (LIVE/SUMMARY tabs, SPECTATE/SQUAD
        bar) that pushes the killfeed DOWN ~0.10-0.12 of frame height. Calibrated zones are
        deliberately tight bands (~0.10 tall, to keep webcam/chat overlays out), so during
        dead-spectate they clip most of the feed: measured 2026-08-09, 232 of 298 cached
        zones have y1 < 0.40 while the spectate feed sits at ~0.26-0.40 (a real spectate
        exemplar caught 1 of 5 visible lines). While _spectating, extend the zone's BOTTOM
        edge so the shifted feed stays inside; the top stays put for the transition frames.
        Streams on the generic box (zone None) already reach y 0.52 -- no change needed.
        """
        z = self._search_zone
        if not self._spectating or not isinstance(z, dict):
            return z
        z2 = dict(z)
        z2["y1_frac"] = min(z.get("y1_frac", 0.52) + SPECTATE_ZONE_Y1_EXTEND, 0.52)
        return z2

    def _process_game_state(self, frame_bgra, now):
        """Read the begin/end screen-text state (detect_game_state) and persist match boundaries
        (bead 0ef). Self-gated to GAME_STATE_TRACK_INTERVAL_SECONDS. Called both for >=900p streams
        when the squads read returned None (between matches) AND for sub-900p streams (no readable
        squads counter) where the large begin/end banners are still legible.

        Debounce: emit ONE game_begin per begin span. _in_begin latches on emit and clears either on
        an in-match squads read (>=900p path, in the squads block) OR -- the only path for streams
        with no squads signal -- after GAME_STATE_BEGIN_MIN_READS consecutive non-begin reads (the
        begin screen has ended, so the match started and the NEXT begin should re-fire)."""
        if now - self._last_gamestate_read < GAME_STATE_TRACK_INTERVAL_SECONDS:
            return
        self._last_gamestate_read = now
        try:
            gstate, gconf, graw = read_game_state(
                frame_bgra,
                lambda reg: ocr_with_easyocr(preprocess_for_easyocr(reg, scale=HUD_OCR_SCALE)[0]),
            )
        except Exception as _e:
            gstate, gconf, graw = "unknown", 0, ""
            if os.environ.get("SQUADS_DEBUG"):
                print(f"[SqDbg:{self.streamer}] game_state error: {_e}")

        # Sustained-unknown latch clear: once the begin screen has been gone for a couple reads the
        # match has started -> allow the NEXT begin to re-fire (the only latch-clear for sub-900p).
        if gstate == "unknown":
            self._gs_unknown_n += 1
            if self._gs_unknown_n >= GAME_STATE_BEGIN_MIN_READS:
                self._in_begin = False
        else:
            self._gs_unknown_n = 0

        # Confirmation smoothing: require GAME_STATE_BEGIN_MIN_READS consecutive same non-unknown reads
        # (a 1-frame anchor blip won't commit; a real begin persists minutes). Anchor at FIRST sight.
        if gstate != "unknown" and gstate == self._gs_pending:
            self._gs_pending_n += 1
        elif gstate != "unknown":
            self._gs_pending = gstate
            self._gs_pending_n = 1
            self._gs_pending_ts = now
        else:
            self._gs_pending = ""
            self._gs_pending_n = 0
        # Lobby commits on ONE read (review 2026-08-21): fast-requeue lobby sits (~45-70s) are
        # shorter than a 2-read confirm at this cadence, and a missed lobby row loses both the
        # cut and the anti-stitch veto. The multi-anchor detector + _in_lobby latch carry the
        # precision (same precedent as GAME_STATE_END_MIN_READS=1). Begin keeps 2 reads.
        _need_reads = (GAME_STATE_LOBBY_MIN_READS if self._gs_pending == "lobby"
                       else GAME_STATE_BEGIN_MIN_READS)
        if self._gs_pending_n >= _need_reads:
            _gts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self._gs_pending_ts or now))
            if self._gs_pending == "begin" and not self._in_begin:
                self._in_begin = True   # latch: one game_begin per begin span
                self._in_lobby = False  # entering the next game -> allow the NEXT lobby to re-fire
                self._won_this_game = False  # next game -> victory latch resets
                self._squad_eliminated = False  # ...and the squad is alive again
                print(f"[GameState:{self.streamer}] begin screen -> new match boundary (conf={gconf})")
                try:
                    import db_log
                    db_log.insert_boundary(self.streamer, _gts, "game_begin",
                                           source="screen_text", raw=graw)
                except Exception as _e:
                    if os.environ.get("SQUADS_DEBUG"):
                        print(f"[SqDbg:{self.streamer}] game_begin persist error: {_e}")
            elif self._gs_pending == "lobby" and not self._in_lobby:
                # Main-lobby screen (2026-08-09): the reliable "previous game is over" cut.
                # Streamers skip the RP summary in seconds (often requeueing straight from
                # spectate), so game_end rows are sparse -- but between games they SIT here
                # through queue time. match_detector uses lobby rows as cuts AND as vetoes
                # against the same-streamer corridor stitch. One row per lobby visit
                # (_in_lobby latch; cleared by an in-match squads read or the next begin).
                self._in_lobby = True
                print(f"[GameState:{self.streamer}] lobby screen -> previous game over (conf={gconf})")
                try:
                    import db_log
                    db_log.insert_boundary(self.streamer, _gts, "lobby",
                                           source="screen_text", raw=graw)
                except Exception as _e:
                    if os.environ.get("SQUADS_DEBUG"):
                        print(f"[SqDbg:{self.streamer}] lobby persist error: {_e}")
            # NOTE: end detection moved OUT of this method to _check_end_screen (bead 0ef, 2026-08-04):
            # the real end screen is the post-match SUMMARY/EXPERIENCE screen, which appears while the
            # squads counter is still readable (death-spectate), so it can't be gated behind sq-is-None.

    def _check_end_screen(self, frame_bgra, now):
        """Detect the post-match SUMMARY/EXPERIENCE end screen (detect_game_state.read_end_screen) and
        persist a game_end boundary + observed placement (bead 0ef). Runs INDEPENDENTLY of the squads
        gate: the summary screen shows while the streamer may still be spectating (squads readable),
        exactly when the squads-gated begin/end path is skipped. Debounced -- one game_end per end span
        (_in_end latch), cleared once the screen has been gone GAME_STATE_END_MIN_READS reads. Self-
        throttled to GAME_STATE_END_INTERVAL_SECONDS."""
        if now - self._last_endscreen_read < GAME_STATE_END_INTERVAL_SECONDS:
            return
        self._last_endscreen_read = now
        try:
            # scale=2 REQUIRED (hud_recall gate 2026-08-28): scale=1 lost 8/50 placements and
            # misread two (16->18), and flipped spectate detections both ways (4 lost, 3 gained).
            state, hits, raw, placement = read_end_screen(
                frame_bgra,
                lambda reg: ocr_with_easyocr(preprocess_for_easyocr(reg)[0]),
            )
        except Exception as _e:
            state, hits, raw, placement = None, 0, "", None
            if os.environ.get("SQUADS_DEBUG"):
                print(f"[SqDbg:{self.streamer}] end_screen error: {_e}")

        # Spectate/death latch (batch #1): set on a spectate read, clear after 2 non-spectate reads
        # (revive back into gameplay, or the next game). Gates killfeed logging in _write_events.
        if state == "spectate":
            self._spectate_absent_n = 0
            if not self._spectating:
                self._spectating = True
                print(f"[GameState:{self.streamer}] spectate/death -> gating squads reads")
            # Continuity heartbeat (2026-08-09): dead-spectating = still INSIDE this game, but the
            # squads machine is gated during spectate, so the boundary trail goes dark for the whole
            # death->spectate->respawn cycle and the gap cut fires mid-game (22 wrongful splits
            # measured). Persist a 'spectate' row so match_detector's corridor stitcher can bridge
            # the lull. This check runs every GAME_STATE_END_INTERVAL_SECONDS while spectating.
            if now - self._last_spectate_persist >= SPECTATE_HEARTBEAT_SECONDS:
                try:
                    import db_log
                    db_log.insert_boundary(self.streamer,
                        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
                        "spectate", source="screen_text")
                    self._last_spectate_persist = now
                except Exception as _e:
                    if os.environ.get("SQUADS_DEBUG"):
                        print(f"[SqDbg:{self.streamer}] spectate persist error: {_e}")
        else:
            self._spectate_absent_n += 1
            if self._spectating and self._spectate_absent_n >= 2:
                self._spectating = False
                print(f"[GameState:{self.streamer}] spectate ended -> resuming killfeed logging")

        if state != "end":
            self._end_absent_n += 1
            if self._end_absent_n >= 2:      # require 2 absent reads to clear (a single dropped read
                self._in_end = False         # must not clear the latch and let a re-emit through)
                self._end_pending_n = 0
            return

        # An end screen is present. Confirm over MIN_READS to reject a 1-frame blip; anchor at first sight.
        self._end_absent_n = 0
        # The squad is OUT (this screen is the SQUAD ELIMINATED banner or the post-match summary).
        # From here the squads counter's remaining drain belongs to OTHER squads, so this latch closes
        # the spectate gate; before it, a spectating streamer is still watching their own squad's game
        # and their reads keep flowing. Cleared at the next game's begin/squads_reset.
        self._squad_eliminated = True
        # Save the recap frame for placement-region validation (the summary screen is up right now).
        if SAVE_END_SCREEN_FRAMES:
            try:
                END_SCREEN_FRAME_DIR.mkdir(parents=True, exist_ok=True)
                cv2.imwrite(str(END_SCREEN_FRAME_DIR / f"{self.streamer}_{int(now)}.jpg"),
                            cv2.cvtColor(frame_bgra, cv2.COLOR_BGRA2BGR))
            except Exception:
                pass
        if self._end_pending_n == 0:
            self._end_pending_ts = now
        self._end_pending_n += 1
        if self._end_pending_n >= GAME_STATE_END_MIN_READS and not self._in_end:
            self._in_end = True             # latch: one game_end per end span
            _ets = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self._end_pending_ts or now))
            print(f"[GameState:{self.streamer}] SUMMARY end screen"
                  f"{f' -> PLACED #{placement}' if placement else ''} (hits={hits})")
            try:
                import db_log
                db_log.insert_boundary(self.streamer, _ets, "game_end",
                                       source="screen_text", raw=raw, placement=placement)
            except Exception as _e:
                if os.environ.get("SQUADS_DEBUG"):
                    print(f"[SqDbg:{self.streamer}] game_end persist error: {_e}")

    def _write_events(self, completed_events: list):
        # NOTE: killfeed logging is NOT suppressed during spectate. A dead streamer spectates their OWN
        # squad, so the killfeed is the SAME lobby's later eliminations -- real kills between the
        # remaining opponents that belong in this match and let those players be rated. The streamer
        # themself is scored correctly by their own captured death (victim -> definitive elimination
        # order); the spectate-specific corruption is the SQUADS counter, which is gated separately.
        import db_log
        for (event_time, best_text, crop, crop_filename, icon_vote, read_count,
             evidence, pos) in completed_events:
            _t0 = time.perf_counter()
            with self.db_lock:
                _t1 = time.perf_counter()
                self._wr_phase['write.lockwait'] += _t1 - _t0
                self._wr_phase_n['write.lockwait'] += 1
                parsed = parse_killfeed_line(best_text, self.db, event_time)
                self._wr_phase['write.parse'] += time.perf_counter() - _t1
                self._wr_phase_n['write.parse'] += 1
            if not parsed['event_type']:
                # Counted, not changed (bead: throughput). Four paths reach here -- banner filter,
                # self-kill after normalisation, name-validity rejection, and plain fall-through on a
                # truncated line -- and each discards a completed event with its crop, read_count and
                # evidence. run()'s stats print drains this.
                self._dropped_parse += 1
                continue

            # --- Same-frame pair verdict (bead 6ph) -----------------------------------------
            # Applied AFTER the event_type gate above, so a line the parser rejected (self-kill,
            # banner, invalid name) is never resurrected, and only over Kill/Knock so BleedOut,
            # ShieldBroken and the rest are untouched. Deliberately carries an explicit
            # "Kill"/"Knock" rather than rewriting the icon marker: _apply_icon_decision rewrites
            # the FIRST marker while parsers types from the LAST, and the marker channel's polarity
            # was itself corrected on 2026-08-27 -- the explicit verdict survived that fix unchanged,
            # which is exactly why it was built this way.
            pair_verdict = ""
            if evidence:
                _t0 = time.perf_counter()
                _v, _reason, _ = killfeed_pairs.resolve(evidence)
                self._wr_phase['write.pairs'] += time.perf_counter() - _t0
                self._wr_phase_n['write.pairs'] += 1
                if _v and parsed['event_type'] in ('Kill', 'Knock'):
                    pair_verdict = _v
                    if PAIR_VERDICT_LOG and _v != parsed['event_type']:
                        print(f"[Pair:{self.streamer}] '{best_text[:44]}' "
                              f"icon={parsed['event_type']} pair={_v} ({_reason})"
                              + ("" if PAIR_VERDICT_ENABLED else " (log-only)"))
                    if PAIR_VERDICT_ENABLED:
                        parsed['event_type'] = _v
            self._last_event_ts = time.time()   # productivity signal: the top-N refresh won't evict
                                                # a worker that is actively producing killfeed rows

            # Async Gemini validation — enqueued non-blocking, processed in background
            if GEMINI_VALIDATE and crop is not None and parsed.get("event_type") == "Kill":
                try:
                    from gemini_queue import get_queue
                    get_queue().enqueue(crop, best_text, self.streamer, event_time)
                except Exception as e:
                    print(f"[{self.streamer}] Gemini enqueue error: {e}")

            # Buffer eliminations for placement correlation (bead hmz). A squad wipe -> squads-left
            # decrement is triggered by an elimination; keep a short rolling window to match against.
            if parsed["event_type"] in ("Kill", "BleedOut") and (parsed["victim"] or "").strip():
                self._recent_elims.append((event_time, parsed["victim"].strip()))
                self._squads_read_asap = True   # re-read squads-left soon (a decrement is likely)

            timestamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(event_time))

            # Line identity (bead 8a8). `timestamp` above is the track's LAST-seen time at flush;
            # first_seen is when it OPENED. Same format so the two columns join. Guarded: pos is
            # None whenever LINE_POSITION_TRACK was off or the region had no usable top, and
            # strftime(None) raises.
            first_seen = ""
            line_top = line_top_last = line_top_min = line_top_max = None
            if pos:
                try:
                    first_seen = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(pos["first"]))
                    line_top, line_top_last = int(pos["top_first"]), int(pos["top_last"])
                    line_top_min, line_top_max = int(pos["top_min"]), int(pos["top_max"])
                    if LINE_POSITION_LOG and line_top_min < line_top:
                        # A later read landed ABOVE where the track opened. Impossible for one
                        # physical line, so the tracker merged two -- the residual SAME_FRAME_MERGE_GUARD
                        # miss, now directly observable instead of inferred.
                        print(f"[LinePos:{self.streamer}] MERGED TRACK '{best_text[:40]}' "
                              f"top {line_top}->{line_top_last} (min {line_top_min}) "
                              f"reads={read_count}")
                except Exception as _e:
                    print(f"[{self.streamer}] line-position derive failed: {type(_e).__name__}: {_e}")

            print(
                f"[{self.streamer}] [{timestamp}] {parsed['canonical']}  "
                f"(event={parsed['event_type']}, atk={parsed['attacker']}, vic={parsed['victim']})"
            )
            _t0 = time.perf_counter()
            try:
                db_log.insert_event(
                    streamer=self.streamer,
                    timestamp=timestamp,
                    raw_text=parsed["raw_line"],
                    canonical=parsed["canonical"],
                    event_type=parsed["event_type"],
                    attacker=parsed["attacker"] or "",
                    victim=parsed["victim"] or "",
                    attacker_conf=parsed.get("attacker_conf", 1.0),
                    victim_conf=parsed.get("victim_conf", 1.0),
                    source="easyocr" if USE_EASYOCR else ("trocr" if USE_TROCR else "tesseract"),
                    gemini_corrected=0,
                    crop_filename=crop_filename,
                    icon_vote=icon_vote,
                    read_count=read_count,
                    pair_verdict=pair_verdict,
                    first_seen=first_seen,
                    line_top=line_top,
                    line_top_last=line_top_last,
                    line_top_min=line_top_min,
                    line_top_max=line_top_max,
                )
            except Exception as e:
                print(f"[{self.streamer}] DB write error: {e}")
            finally:
                # Timed even on error: a slow FAILING write is exactly the case worth seeing.
                self._wr_phase['write.db'] += time.perf_counter() - _t0
                self._wr_phase_n['write.db'] += 1



# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Apex killfeed OCR — watch any live Twitch stream",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python ocr.py --channel faide\n"
            "  python ocr.py --channel https://twitch.tv/faide\n"
            "  python ocr.py --channel faide,sang4tw,apryze\n"
            "  python ocr.py                    # uses TWITCH_CHANNELS from config.py"
        ),
    )
    parser.add_argument(
        "--channel",
        help="Twitch username(s) or URL(s), comma-separated. "
             "Accepts any Apex stream — no pre-configuration needed.",
    )
    parser.add_argument(
        "--top", type=int, default=None, metavar="N",
        help="Auto-watch top N Apex streams by viewer count "
             "(requires TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET env vars).",
    )
    args = parser.parse_args()

    # Resolve usernames
    if args.top:
        from twitch_api import get_top_apex_streams  # noqa: F401 (used in loop too)
        top_n_resolved = args.top
        print(f"Fetching top {top_n_resolved} Apex streams from Twitch API"
              f"{' (ranked titles only)' if RANKED_STREAMS_ONLY else ''}...")
        usernames = get_top_apex_streams(top_n_resolved, ranked_only=RANKED_STREAMS_ONLY)
        print(f"  -> {usernames}")
    elif args.channel:
        top_n_resolved = None
        usernames = [_parse_channel_arg(c) for c in args.channel.split(",") if c.strip()]
    else:
        # Default: auto-watch top streamers via Twitch API
        from twitch_api import get_top_apex_streams  # noqa: F401 (used in loop too)
        top_n_resolved = TOP_STREAMS_COUNT
        print(f"No channels specified — auto-watching top {top_n_resolved} Apex streams"
              f"{' (ranked titles only)' if RANKED_STREAMS_ONLY else ''}...")
        usernames = get_top_apex_streams(top_n_resolved, ranked_only=RANKED_STREAMS_ONLY)
        print(f"  -> {usernames}")

    if not usernames:
        print("No streams found. Check your Twitch API credentials in .env or pass --channel.")
        return

    # Refresh the Predator ground-truth list before pro seeding (age-gated: no-op unless
    # apex_ranked_leaderboard.csv is older than LEADERBOARD_MAX_AGE_HOURS). Opens a brief
    # headed Edge window when it actually scrapes (Cloudflare blocks headless). Any failure
    # falls back to the existing CSV.
    if LEADERBOARD_AUTO_REFRESH:
        import subprocess
        try:
            subprocess.run(
                [sys.executable, "update_leaderboard.py"],
                timeout=180, check=False,
            )
        except Exception as e:
            print(f"[main] Leaderboard refresh skipped ({e}) — using existing CSV.")

    # Shared resources
    db = PlayerDatabase()
    db.load_databases()
    db_lock = threading.Lock()

    # Initialise SQLite killfeed log (auto-imports legacy CSV if DB is new)
    import db_log
    from config import KILLFEED_DB_PATH
    db_log.init_db(KILLFEED_DB_PATH, csv_path=LOG_PATH)

    # Register player DB with Gemini queue so it can re-parse corrections
    if GEMINI_VALIDATE:
        try:
            from gemini_queue import get_queue
            get_queue().set_player_db(db, db_lock)
        except Exception as e:
            print(f"[main] Gemini queue init warning: {e}")

    # Spawn one worker per channel
    workers: list[ChannelWorker] = []
    for username in usernames:
        w = ChannelWorker(username, db, db_lock)
        workers.append(w)
        w.start()
        print(f"[{w.streamer}] Worker started -> twitch.tv/{username}")


    # Auto-rebuild elo.db from killfeed.db on a timer while we capture (child process; terminated
    # on shutdown below). It builds to a temp DB and atomically swaps so the leaderboard API never
    # serves an empty board mid-rebuild. See elo_autorebuild.py / config.ELO_AUTOREBUILD.
    elo_rebuilder = None
    if ELO_AUTOREBUILD:
        import subprocess
        # Orphan reaper (2026-08-10): the rebuilder is our CHILD, terminated on graceful shutdown
        # -- but a force-killed ocr.py (deploys, crashes) orphans it on Windows, and the respawned
        # ocr.py then spawns ANOTHER. Four accumulated rebuilders were caught racing on the same
        # elo.db.rebuilding temp file ("no such table" crashes + 4x rebuild CPU). ocr.py is the
        # sole legitimate spawner, so ANY pre-existing elo_autorebuild process at our startup is
        # an orphan: kill them before spawning ours.
        try:
            _reap = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
                 "Where-Object { $_.CommandLine -match 'elo_autorebuild' } | "
                 "ForEach-Object { Stop-Process -Id $_.ProcessId -Force; $_.ProcessId }"],
                capture_output=True, text=True, timeout=30,
            )
            _reaped = [p for p in (_reap.stdout or "").split() if p.strip().isdigit()]
            if _reaped:
                print(f"[main] reaped {len(_reaped)} orphaned elo_autorebuild process(es): "
                      f"pids {', '.join(_reaped)}")
        except Exception as e:
            print(f"[main] orphan-rebuilder reap failed ({e}) — continuing")
        try:
            elo_rebuilder = subprocess.Popen(
                [sys.executable, "-u", "elo_autorebuild.py",
                 "--interval", str(ELO_AUTOREBUILD_INTERVAL),
                 "--clean-every", str(ELO_AUTOREBUILD_CLEAN_EVERY)],
                cwd=os.path.dirname(os.path.abspath(__file__)) or None,
            )
            print(f"[main] elo auto-rebuild started (pid {elo_rebuilder.pid}, "
                  f"every {ELO_AUTOREBUILD_INTERVAL}s, clean every {ELO_AUTOREBUILD_CLEAN_EVERY})")
        except Exception as e:
            print(f"[main] elo auto-rebuild failed to start ({e}) — leaderboard won't auto-refresh")

    top_n = top_n_resolved  # None only when --channel is used explicitly
    _last_refresh = time.time()  # track last periodic top-stream refresh
    _last_liveness_check = time.time()  # track last periodic liveness sweep
    _process_started = time.time()      # daily self-restart clock (see WORKER_MAX_UPTIME_SECONDS)

    print(f"\nWatching {len(workers)} channel(s). Press Ctrl+C to stop.\n")

    try:
        while True:
            time.sleep(5)

            # --- Daily self-restart (2026-08-16): the worker process degrades with uptime --
            # after 4 days it had accumulated 171 threads (rotation churn leaves lingering
            # dead-worker threads) and frame throughput had HALVED hour-for-hour vs day 1
            # (108 vs 283 events/hr; frame stats 1-35/interval vs 100+). A clean exit is free:
            # the supervisor respawns us in 10s and the startup reaper collects the rebuilder
            # child, so a daily recycle bounds any slow leak. Graceful path (not os._exit) so
            # the finally block terminates children/rebuilder cleanly. DEFERRAL (review
            # 2026-08-21): don't black out all streams while any worker's endgame window is
            # armed (<=5 squads -- a CHAMPION banner airing during the ~2min respawn blackout
            # is a missed win); defer up to WORKER_RESTART_DEFER_MAX_SECONDS, then go anyway.
            _uptime = time.time() - _process_started
            if _uptime >= WORKER_MAX_UPTIME_SECONDS:
                _endgame_armed = any(
                    w.is_alive() and getattr(w, "_endgame_burst_until", 0.0) > time.time()
                    for w in workers
                )
                if (not _endgame_armed
                        or _uptime >= WORKER_MAX_UPTIME_SECONDS + WORKER_RESTART_DEFER_MAX_SECONDS):
                    print(f"[main] uptime {int(_uptime/3600)}h >= "
                          f"{WORKER_MAX_UPTIME_SECONDS//3600}h — daily self-restart (supervisor "
                          f"respawns in 10s; reaper collects the rebuilder).")
                    break
                print(f"[main] daily self-restart due, but an endgame window is armed — "
                      f"deferring (max {WORKER_RESTART_DEFER_MAX_SECONDS//60}min).")

            # --- Periodic top-stream refresh (--top mode only) ---
            if top_n and (time.time() - _last_refresh) >= STREAM_REFRESH_INTERVAL:
                _last_refresh = time.time()
                try:
                    fresh = get_top_apex_streams(top_n + 10, ranked_only=RANKED_STREAMS_ONLY)
                    active_names = {ww.username for ww in workers if ww.is_alive()}
                    # Desired set: top top_n from fresh list, minus blocklist, minus streamers on the
                    # unranked-mode cooldown. The worker-death rotation already filters _MODE_DROP_UNTIL;
                    # this path did NOT, so a streamer just dropped for playing Mixtape could be
                    # re-attached by the very next refresh and dropped again (2026-08-24).
                    _now_r = time.time()
                    desired = [u for u in fresh
                               if u not in STREAM_BLOCKLIST
                               and _MODE_DROP_UNTIL.get(u, 0.0) < _now_r][:top_n]
                    desired_set = set(desired)
                    # A LIVE worker is never evicted for falling out of the top N (user call,
                    # 2026-08-24). Once collection has started on a stream we keep it until the
                    # stream ends or one of the real drop gates fires (not-ranked / unranked-mode
                    # drop / no killfeed found / offline liveness sweep). Rationale: re-attaching
                    # costs a stream handshake, model warm-up, killfeed detection and zone
                    # calibration before a single row is produced -- the churned cohort lost 41.8%
                    # of wall time to warm-up versus 3.4% for stable workers -- and a viewership
                    # dip says nothing about whether the stream is still producing good ranked
                    # data. The refresh therefore only FILLS slots whose worker has died; the
                    # rotation block below owns replacement, and it already picks from the fresh
                    # top-N list with the same cooldown filter.
                    alive = [ww.username for ww in workers if ww.is_alive()]
                    _out = [u for u in alive if u not in desired_set]
                    print(f"[refresh] Watching: {alive}"
                          + (f" (outside top {top_n}, kept: {_out})" if _out else ""))
                except Exception as e:
                    print(f"[refresh] Twitch API error during periodic refresh: {e}")

            # --- Periodic liveness sweep (all modes) — a demux loop that never raises
            # StopIteration/an exception when the source stream truly ends will keep a
            # worker "alive" forever, silently re-decoding/OCR-ing stale buffered frames
            # (e.g. a frozen post-match screen) instead of dying and being restarted by
            # the block below. Cross-check against Twitch directly and force a restart.
            if (time.time() - _last_liveness_check) >= LIVENESS_CHECK_INTERVAL:
                _last_liveness_check = time.time()
                try:
                    from twitch_api import is_streams_live
                    live_workers = [w for w in workers if w.is_alive() and not w._stop.is_set()]
                    live_status = is_streams_live([w.username for w in live_workers])
                    for i, w in enumerate(workers):
                        if w not in live_workers:
                            continue
                        _still_live = live_status.get(w.username, True)
                        if not _still_live:
                            print(f"[{w.streamer}] Stream confirmed offline via Twitch API — "
                                  f"stopping stale worker (was still decoding after stream end).")
                            w.stop()
                            new_w = ChannelWorker(w.username, db, db_lock)
                            workers[i] = new_w
                            new_w.start()
                            continue
                        # --- Stall watchdog: attached to a LIVE stream but decoding nothing ---
                        # The offline check above cannot see this: Twitch says the channel is up, so
                        # the worker is left alone no matter how long it has been silent. Only fires
                        # once frames have actually flowed (_last_frame_ts > 0), so a worker still in
                        # warm-up -- streamlink handshake, killfeed detection, zone calibration -- is
                        # never killed and cannot restart-loop. See bead 0cg for the ten-minute
                        # blackout that motivated this.
                        _stall = WORKER_STALL_RESTART_SECONDS
                        if not _stall or w._last_frame_ts <= 0.0:
                            continue
                        _silent = time.time() - w._last_frame_ts
                        if _silent >= _stall:
                            print(f"[{w.streamer}] STALLED — no decoded frame for {_silent:.0f}s "
                                  f"while Twitch reports the stream LIVE. Forcing a restart "
                                  f"(last killfeed row {time.time() - w._last_event_ts:.0f}s ago).")
                            w.stop()
                            new_w = ChannelWorker(w.username, db, db_lock)
                            workers[i] = new_w
                            new_w.start()
                except Exception as e:
                    print(f"[liveness] Twitch API error during liveness check: {e}")

            # --- Restart any dead workers (stream went offline, etc.) ---
            for i, w in enumerate(workers):
                if not w.is_alive() and not w._stop.is_set():
                    replacement = w.username  # default: retry same channel
                    if top_n:
                        # Re-query top streams and pick the highest-ranked one
                        # not already being watched
                        try:
                            active = {ww.username for ww in workers if ww.is_alive()}
                            fresh = get_top_apex_streams(top_n + 10, ranked_only=RANKED_STREAMS_ONLY)
                            # Skip streamers recently dropped for playing an unranked mode
                            # (Mixtape/TDM) -- re-picking them just re-discovers the same session.
                            # stream_profile adds the PERSISTENT layer the in-memory cooldown can't:
                            # it drops channels already proven non-ranked TODAY (surviving restarts)
                            # and orders the rest by their lifetime ranked hit rate, so rotation
                            # tries proven grinders before unknowns and unknowns before known misses.
                            _now = time.time()
                            _cands = [u for u in fresh
                                      if u not in active and _MODE_DROP_UNTIL.get(u, 0.0) < _now]
                            try:
                                _cands = stream_profile.rank_candidates(_cands)
                            except Exception:
                                pass
                            replacement = next(iter(_cands), w.username)
                        except Exception as e:
                            print(f"[rotation] Twitch API error: {e} — retrying {w.username}")

                    if replacement != w.username:
                        print(f"[{w.streamer}] Worker died — rotating to {replacement} in 30s...")
                    else:
                        print(f"[{w.streamer}] Worker died — restarting in 30s...")
                    time.sleep(30)
                    new_w = ChannelWorker(replacement, db, db_lock)
                    workers[i] = new_w
                    new_w.start()
    except KeyboardInterrupt:
        print("\nStopping all workers...")
    finally:
        # Runs on the daily-restart break, Ctrl+C, AND unexpected exceptions (which still
        # propagate afterwards). Without the finally, a crash orphaned the rebuilder child
        # and workers kept writing to killfeed.db until the startup reaper collected them
        # (review 2026-08-21: this block was plain fall-through, skipped on any exception).
        if elo_rebuilder is not None and elo_rebuilder.poll() is None:
            print("Stopping elo auto-rebuild...")
            elo_rebuilder.terminate()
            try:
                elo_rebuilder.wait(timeout=10)
            except Exception:
                elo_rebuilder.kill()

        for w in workers:
            w.stop()
        for w in workers:
            w.join(timeout=10)

        db.save_player_database()
        db.save_legend_typo_database()
        print("Done.")


if __name__ == "__main__":
    main()
