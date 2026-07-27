"""memory_doctor.py - lint the agent memory store for rot (idea mined from ECC's `memory doctor`).

Memory is unreviewed context that ages: a memory can name a file, function, or path that has
since been renamed or deleted, and a stale claim recalled with false confidence is worse than no
memory. This walks both memory stores this project uses and checks every reference against the
CURRENT repo:

  1. Beads memories        - `bd memories --json` ({key: content})
  2. File-based memories   - ~/.claude/projects/<slug>/memory/*.md (+ MEMORY.md index)

For each memory it extracts and verifies:
  - FILE references   (foo.py, tools/x.json, labels/*.csv, elo.db, path:line)  -> must exist
  - SYMBOL references (module.attr, where module.py is a repo file)             -> attr must exist in code

FILE misses are high-confidence and gate (exit 1). To stay low-noise, a bare basename counts as
present if a file of that name exists ANYWHERE in the tracked tree, file-memory links resolve
against the memory dir, and only `module.attr` where `module.py` is a real repo file is symbol-
checked (external libs like shutil/easyocr are ignored). SYMBOL misses are review-only, never gate.

Usage:
    python tools/memory_doctor.py                 # check bd + file memories
    python tools/memory_doctor.py --no-symbols    # file references only
    python tools/memory_doctor.py --file-memory-dir "C:/path/to/memory"
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

# Huge/generated dirs to skip when indexing present-but-untracked files (crops is ~140k images).
_PRUNE_DIRS = {".git", "crops", "test_crops", "noise_crops", "node_modules", ".venv",
               "__pycache__", ".next", ".beads", ".mypy_cache", ".pytest_cache"}

REPO = Path(__file__).resolve().parents[1]
_BD = shutil.which("bd") or "bd"   # resolve the Windows shim (bd.cmd/bd.exe); bare "bd" won't spawn

# A token is a FILE reference if it carries one of these extensions (png excluded: crop images are
# generated/ephemeral and memories reference them as naming conventions, e.g. "{stem}_raw.png").
_FILE_EXTS = "py|json|db|ps1|psm1|csv|md|pth|txt|yml|yaml|sql|onnx|jsonl|ini|cfg|toml"
_FILE_RE = re.compile(r"(?<![\w./-])([\w][\w./\\-]*\.(?:" + _FILE_EXTS + r"))(?::(\d+))?")
# Dotted reference module.attr (both identifier-shaped). We only symbol-check when module is a repo file.
_DOTTED_RE = re.compile(r"(?<![\w.])([A-Za-z_]\w+)\.([A-Za-z_]\w+)(?![\w.])")
_EXT_SET = set(_FILE_EXTS.split("|"))


def _run(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, cwd=str(REPO), capture_output=True, text=True, timeout=60).stdout
    except Exception:
        return ""


@lru_cache(maxsize=1)
def _tracked() -> tuple[frozenset[str], frozenset[str]]:
    """(all basenames present, python module stems). Tracked files (git) define modules; the
    basename set also includes present-but-untracked files (e.g. git-ignored model .pth) via a
    disk walk that prunes the huge/generated dirs, so a memory naming a real gitignored file
    isn't flagged as stale."""
    paths = [p for p in _run(["git", "ls-files"]).splitlines() if p]
    basenames = {p.rsplit("/", 1)[-1] for p in paths}
    modules = {b[:-3] for b in basenames if b.endswith(".py")}
    for root, dirs, files in os.walk(REPO):
        dirs[:] = [d for d in dirs if d not in _PRUNE_DIRS]
        basenames.update(files)
    return frozenset(basenames), frozenset(modules)


def load_bd_memories() -> dict[str, str]:
    out = _run([_BD, "memories", "--json"])
    if not out.strip():
        return {}
    try:
        d = json.loads(out)
    except json.JSONDecodeError:
        return {}
    return {k: v for k, v in d.items() if isinstance(v, str) and k != "schema_version"}


def _repo_slug() -> str:
    """Claude encodes the memory dir as the full repo path with a lowercased drive letter and every
    ':' '\\' '/' turned into '-'  (g:\\PycharmProjects\\X -> g--PycharmProjects-X)."""
    s = str(REPO)
    s = s[0].lower() + s[1:]
    for ch in (":", "\\", "/"):
        s = s.replace(ch, "-")
    return s


def _default_file_memory_dir() -> Path | None:
    base = Path.home() / ".claude" / "projects"
    if not base.exists():
        return None
    exact = base / _repo_slug() / "memory"   # exact slug first: avoids a stale old-drive dir
    if exact.is_dir():
        return exact
    for cand in base.glob(f"*{REPO.name}*/memory"):
        if cand.is_dir():
            return cand
    return None


def load_file_memories(mem_dir: Path | None) -> dict[str, str]:
    if mem_dir is None or not mem_dir.exists():
        return {}
    mems: dict[str, str] = {}
    for md in sorted(mem_dir.glob("*.md")):
        text = md.read_text(encoding="utf-8", errors="replace")
        if text.startswith("---"):                       # strip YAML frontmatter, keep the claim body
            parts = text.split("---", 2)
            body = parts[2] if len(parts) == 3 else text
        else:
            body = text
        mems[md.name] = body
    return mems


def _one_exists(tok: str, extra_base: Path | None, basenames: frozenset[str]) -> bool:
    tok = tok.replace("\\", "/").strip().rstrip(".,)")
    if not tok:
        return True
    if "*" in tok or "?" in tok:
        try:
            return any(REPO.glob(tok))
        except (ValueError, OSError):
            return False
    if (REPO / tok).exists():
        return True
    if extra_base and (extra_base / tok).exists():       # file-memory internal links (MEMORY.md -> sibling)
        return True
    return tok.rsplit("/", 1)[-1] in basenames           # bare basename present anywhere in tracked tree


def check_file_ref(token: str, extra_base: Path | None, basenames: frozenset[str]) -> bool:
    if _one_exists(token, extra_base, basenames):
        return True
    # Prose slash-join like "killfeed.db/elo.db" -> accept if each extension-bearing part resolves.
    parts = [p for p in token.split("/") if "." in p and p.rsplit(".", 1)[-1] in _EXT_SET]
    return len(parts) > 1 and all(_one_exists(p, extra_base, basenames) for p in parts)


def _symbol_exists(sym: str, cache: dict[str, bool]) -> bool:
    if sym not in cache:
        out = _run(["git", "grep", "-l", "-E", rf"(def|class)\s+{re.escape(sym)}\b|{re.escape(sym)}\s*="])
        cache[sym] = bool(out.strip())
    return cache[sym]


def audit(mems: dict[str, str], bases: dict[str, Path | None],
          check_symbols: bool) -> dict[str, tuple[list[str], list[str]]]:
    """Return {memory_name: (stale_file_refs, review_symbols)} for memories with any finding."""
    basenames, modules = _tracked()
    sym_cache: dict[str, bool] = {}
    out: dict[str, tuple[list[str], list[str]]] = {}
    for name, body in mems.items():
        base = bases.get(name)
        stale_files, stale_syms = [], []

        seen = set()
        for m in _FILE_RE.finditer(body):
            tok = m.group(1)
            if tok in seen:
                continue
            seen.add(tok)
            if not check_file_ref(tok, base, basenames):
                stale_files.append(tok + (f":{m.group(2)}" if m.group(2) else ""))

        if check_symbols:
            attrs: set[str] = set()
            for m in _DOTTED_RE.finditer(body):
                mod, attr = m.group(1), m.group(2)
                if mod in modules and attr not in _EXT_SET and len(attr) >= 3:
                    attrs.add(attr)                       # only repo-module attributes; external libs ignored
            for sym in sorted(attrs):
                if not _symbol_exists(sym, sym_cache):
                    stale_syms.append(sym)

        if stale_files or stale_syms:
            out[name] = (stale_files, stale_syms)
    return out


_BASELINE = REPO / "tools" / "memory_doctor_baseline.json"


def _load_baseline(path: Path) -> dict[str, list[str]]:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--file-memory-dir", default=None, help="override the ~/.claude/projects/<slug>/memory path")
    ap.add_argument("--no-symbols", action="store_true", help="check file references only (skip symbol grep)")
    ap.add_argument("--bd-only", action="store_true", help="only audit beads memories")
    ap.add_argument("--files-only", action="store_true", help="only audit file-based memories")
    ap.add_argument("--baseline", default=str(_BASELINE), help="accepted-stale baseline JSON (gate only on NEW rot)")
    ap.add_argument("--update-baseline", action="store_true",
                    help="record current stale FILE refs as accepted (born-green gate); exits 0")
    ap.add_argument("--strict", action="store_true", help="ignore the baseline; gate on ALL stale file refs")
    args = ap.parse_args()

    mems: dict[str, str] = {}
    bases: dict[str, Path | None] = {}
    if not args.files_only:
        bd = load_bd_memories()
        print(f"beads memories: {len(bd)}")
        for k, v in bd.items():
            mems[f"bd:{k}"] = v
            bases[f"bd:{k}"] = None
    if not args.bd_only:
        mem_dir = Path(args.file_memory_dir) if args.file_memory_dir else _default_file_memory_dir()
        fm = load_file_memories(mem_dir)
        print(f"file memories:  {len(fm)}" + (f"  ({mem_dir})" if mem_dir else "  (dir not found)"))
        for k, v in fm.items():
            mems[f"file:{k}"] = v
            bases[f"file:{k}"] = mem_dir

    if not mems:
        print("no memories found to audit")
        return 0

    findings = audit(mems, bases, check_symbols=not args.no_symbols)

    if args.update_baseline:
        new_baseline = {name: files for name, (files, _syms) in findings.items() if files}
        Path(args.baseline).write_text(json.dumps(new_baseline, indent=2, sort_keys=True), encoding="utf-8")
        total = sum(len(v) for v in new_baseline.values())
        print(f"baseline updated: {total} accepted-stale file ref(s) across {len(new_baseline)} memories "
              f"-> {args.baseline}")
        return 0

    baseline = {} if args.strict else _load_baseline(Path(args.baseline))
    print("\n--- findings (NEW = not in baseline; known = pre-existing/accepted) ---")
    new_misses = symbol_count = 0
    for name in sorted(findings):
        files, syms = findings[name]
        accepted = set(baseline.get(name, []))
        new_files = [f for f in files if f not in accepted]
        known_files = [f for f in files if f in accepted]
        if not (new_files or known_files or syms):
            continue
        print(f"\n  {name}")
        for f in new_files:
            print(f"    [NEW: FILE MISSING] {f}")
        for f in known_files:
            print(f"    [known-stale]       {f}")
        for s in syms:
            print(f"    [symbol? review]    {s}")
        new_misses += len(new_files)
        symbol_count += len(syms)

    total_stale = sum(len(f) for f, _ in findings.values())
    print(f"\nsummary: {new_misses} NEW stale FILE ref(s), {total_stale - new_misses} known-stale (baselined), "
          f"{symbol_count} symbol(s) to review across {len(mems)} memories")
    if new_misses:
        print("FAIL: NEW stale file reference(s) - a memory points at a path that no longer exists.")
        print("      (if these are expected, run --update-baseline to accept them.)")
    return 1 if new_misses else 0


if __name__ == "__main__":
    sys.exit(main())
