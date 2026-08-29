"""Parse the capture stack's stdout log into a frame-throughput report.

WHY. `logs/live_stack.out` is the ONLY per-worker frames-per-hour record this project has, and until
now nothing parsed it. Parsing 34,750 accumulated `Frame stats` intervals is what surfaced the real
capture problem: a median of 3 frames processed per 60s per worker against ffmpeg's 120-frame
supply -- 2.5%, i.e. ~0.05 fps/worker, which is the exact figure config.py:56-58 says
STREAM_DECODE_FPS=2 was introduced to fix.

Two line kinds are read, both emitted by ChannelWorker.run() every _STATS_INTERVAL (60s):

    [<streamer>] Frame stats: N active, M skipped (P% blank)
    [<streamer>] Phase 60s wall | demux 41.2s/6 detect 12.1s/6 ... | accounted 59.5s (99%) | ...

THE QUESTION THIS ANSWERS: is the loop FRAME-STARVED or COMPUTE-BOUND? `demux` is time blocked in
next(container.demux()) waiting for bytes. If it dominates, Python is innocent and the cause is
upstream -- ffmpeg fully decodes a 1080p60 source before decimating, six copies at once. If
detect/ndarray/ocr dominate, the cause is ours. Anything unaccounted is instrumentation we forgot.

    python tools/throughput_report.py
    python tools/throughput_report.py --log logs/live_stack.out.snapshot_20260827_prethroughput

CAVEATS. The log is TRUNCATED on every stack launch (run_stack_detached.ps1 uses
-RedirectStandardOutput) and never rotated, so it only covers the current run -- snapshot it before
redeploying. ocr.py is launched without -u, so stdout is block-buffered and lines arrive in bursts;
that affects arrival time, not the recorded values. And `active` over-counts productive work: it is
incremented when a killfeed REGION is found, before the lines are validated, so a frame whose reads
all die at is_empty_line/looks_like_noise still counts as active.
"""
import argparse
import collections
import os
import re
import statistics
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_HERE)
os.chdir(_REPO)

FRAME_RE = re.compile(r"\[([^\]]+)\] Frame stats: (\d+) active, (\d+) skipped")
# (.*?) is non-greedy, so with the write.* sub-split segment present the middle group carries
# BOTH "parts | write.parts" -- PART_RE picks them all up; names with dots are the sub-splits.
PHASE_RE = re.compile(r"\[([^\]]+)\] Phase (\d+)s wall \| (.*?) \| accounted ([\d.]+)s")
PART_RE = re.compile(r"([\w.]+) ([\d.]+)s/(\d+)")
DROP_RE = re.compile(r"dropped noise=(\d+) parse=(\d+)")
# Real readtext accounting (2026-08-28): actual OCR invocations per phase label, undiluted by
# internal-throttle early returns. n/Mpx/sec per label.
OCRCALLS_RE = re.compile(r"\[([^\]]+)\] OCRcalls (.+)")
OCRPART_RE = re.compile(r"([\w.]+) (\d+)/([\d.]+)Mpx/([\d.]+)s")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--log", default=os.path.join("logs", "live_stack.out"))
    ap.add_argument("--supply-fps", type=float, default=None,
                    help="frames/sec ffmpeg delivers per stream (default: config.STREAM_DECODE_FPS)")
    args = ap.parse_args()

    if args.supply_fps is None:
        try:
            from config import STREAM_DECODE_FPS
            args.supply_fps = float(STREAM_DECODE_FPS) or 2.0
        except Exception:
            args.supply_fps = 2.0

    if not os.path.exists(args.log):
        print(f"no such log: {args.log}")
        return 1

    totals, per = [], collections.defaultdict(lambda: [0, 0, 0])
    phase_sum, phase_n = collections.Counter(), collections.Counter()
    ocr_calls = collections.defaultdict(lambda: [0, 0.0, 0.0])   # label -> [n, Mpx, sec]
    wall_sum = acct_sum = 0.0
    drops = [0, 0]
    n_phase = 0
    for line in open(args.log, encoding="utf-8", errors="replace"):
        m = FRAME_RE.search(line)
        if m:
            a, s = int(m.group(2)), int(m.group(3))
            totals.append(a + s)
            p = per[m.group(1)]
            p[0] += a; p[1] += s; p[2] += 1
        m = PHASE_RE.search(line)
        if m:
            n_phase += 1
            wall_sum += float(m.group(2))
            acct_sum += float(m.group(4))
            for name, secs, cnt in PART_RE.findall(m.group(3)):
                phase_sum[name] += float(secs)
                phase_n[name] += int(cnt)
            d = DROP_RE.search(line)
            if d:
                drops[0] += int(d.group(1)); drops[1] += int(d.group(2))
        m = OCRCALLS_RE.search(line)
        if m:
            for name, n, mpx, sec in OCRPART_RE.findall(m.group(2)):
                oc = ocr_calls[name]
                oc[0] += int(n); oc[1] += float(mpx); oc[2] += float(sec)

    if not totals:
        print(f"no 'Frame stats' lines in {args.log}")
        return 1

    supply = args.supply_fps * 60
    print(f"log: {args.log}")
    print(f"intervals: {len(totals)} (each = 60s of one worker)   supply = {supply:.0f} frames/60s\n")
    print("FRAMES PROCESSED per 60s per worker")
    print(f"   median {statistics.median(totals):.0f}   mean {statistics.mean(totals):.1f}   "
          f"p90 {sorted(totals)[int(.9 * len(totals))]}   max {max(totals)}")
    print(f"   => median throughput {100 * statistics.median(totals) / supply:.1f}% of supply")

    print("\nper-streamer (top 12 by intervals observed)")
    print(f"   {'streamer':18s} {'intervals':>9s} {'frames/60s':>11s} {'%blank':>7s}")
    for s, (a, sk, n) in sorted(per.items(), key=lambda kv: -kv[1][2])[:12]:
        print(f"   {s[:18]:18s} {n:9d} {(a + sk) / n:11.1f} {100 * sk / max(a + sk, 1):6.1f}%")

    if not n_phase:
        print("\nNo 'Phase' lines yet — deploy the phase-timing build and re-run.")
        return 0

    print(f"\nPHASE BREAKDOWN over {n_phase} intervals ({wall_sum:.0f}s wall)")
    print(f"   {'phase':14s} {'seconds':>10s} {'% of wall':>10s} {'calls':>8s} {'ms/call':>9s}")
    for name, secs in phase_sum.most_common():
        c = phase_n[name]
        nested = "   (inside write)" if name.startswith("write.") else ""
        print(f"   {name:14s} {secs:10.1f} {100 * secs / max(wall_sum, 1):9.1f}% {c:8d} "
              f"{1000 * secs / max(c, 1):9.1f}{nested}")
    print(f"   {'ACCOUNTED':14s} {acct_sum:10.1f} {100 * acct_sum / max(wall_sum, 1):9.1f}%"
          f"   (write.* excluded -- nested)")
    print(f"   {'unaccounted':14s} {wall_sum - acct_sum:10.1f} "
          f"{100 * (wall_sum - acct_sum) / max(wall_sum, 1):9.1f}%  <- instrumentation gap")

    if ocr_calls:
        tot_n = sum(v[0] for v in ocr_calls.values())
        tot_s = sum(v[2] for v in ocr_calls.values())
        print(f"\nREAL READTEXT CALLS (undiluted by throttled no-op wrapper entries)")
        print(f"   {'label':11s} {'calls':>8s} {'Mpx':>9s} {'sec':>9s} {'ms/call':>8s} "
              f"{'ms/Mpx':>8s} {'% of OCR sec':>12s}")
        for name, (n, mpx, sec) in sorted(ocr_calls.items(), key=lambda kv: -kv[1][2]):
            print(f"   {name:11s} {n:8d} {mpx:9.1f} {sec:9.1f} {1000 * sec / max(n, 1):8.0f} "
                  f"{1000 * sec / max(mpx, 0.001):8.0f} {100 * sec / max(tot_s, 0.001):11.1f}%")
        print(f"   {'TOTAL':11s} {tot_n:8d} {sum(v[1] for v in ocr_calls.values()):9.1f} {tot_s:9.1f}")

    _tops = [n for n, _ in phase_sum.most_common() if not n.startswith("write.")]
    top = _tops[0] if _tops else ""
    print("\nVERDICT")
    if top == "demux":
        print("   demux dominates => FRAME-STARVED. The loop is waiting for bytes, not working.")
        print("   Look upstream of Python: detect_killfeed.py's ffmpeg fully decodes the 1080p60")
        print("   source before decimating to STREAM_DECODE_FPS, and six copies run concurrently.")
    elif top:
        print(f"   '{top}' dominates => COMPUTE-BOUND inside our own loop. The fix is ours.")
    print(f"\nsilent drops counted: noise={drops[0]}  parse={drops[1]}")
    print("   (noise also absorbs total OCR failure: an empty readtext result is shorter than")
    print("    MIN_TEXT_LENGTH and dies as 'noise'. parse = completed events killed in _write_events.)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
