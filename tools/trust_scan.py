"""trust_scan.py - a lean agent trust-surface scan (idea mined from ECC's AgentShield).

An AI agent working in this repo can read your files, run shells, and reach the network. That makes
a handful of things "attack surface": secrets committed to the repo, what the agent is allowed to
run without asking, what scripts fire automatically (hooks), and which MCP servers are wired in.
This reports all of that so you can eyeball it before trusting a new tool or sharing the repo.

Checks:
  1. SECRETS in tracked files - tokens/keys committed to git   (HIGH - gates, exit 1)
  2. .env / credential hygiene - .env untracked + gitignored, *.pem / tunnel creds ignored
  3. Hooks - commands that run automatically outside model review (.claude/settings*.json)
  4. Permissions - broad/destructive grants in permissions.allow (informational)
  5. MCP servers - what's wired in and can act on your behalf (.mcp.json / settings)

Only git-TRACKED files are scanned for secrets (an untracked .env is fine - that's the point).
Matched secret values are redacted in output.

Usage:
    python tools/trust_scan.py            # full scan
    python tools/trust_scan.py --quiet    # findings only (skip the OK lines)
"""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SELF = Path(__file__).name

# (label, compiled pattern). Ordered most-specific first. Generic assignment last.
_SECRET_PATTERNS = [
    ("Vercel token", re.compile(r"\bv(?:cp|ck)_[A-Za-z0-9]{20,}")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
    ("OpenAI/Anthropic key", re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}")),
    ("Private key block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----")),
    ("Secret assignment", re.compile(
        r"(?i)(?:api[_-]?key|secret|token|passwd|password|private[_-]?key|access[_-]?key|"
        r"client[_-]?secret|deploy[_-]?hook)\s*[:=]\s*['\"]([A-Za-z0-9_\-./]{16,})['\"]")),
]
_BIN_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".pth", ".onnx", ".db", ".zip", ".gz",
             ".exe", ".dll", ".woff", ".woff2", ".ttf", ".mp4", ".pdf", ".lmdb", ".pyc"}


def _run(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, cwd=str(REPO), capture_output=True, text=True, timeout=60).stdout
    except Exception:
        return ""


def _redact(s: str) -> str:
    s = s.strip().strip("'\"")
    return (s[:4] + "…REDACTED") if len(s) > 6 else "…REDACTED"


def _placeholder(val: str) -> bool:
    """Skip obvious non-secrets: env-var refs, templates, fillers, and plain code identifiers
    (a real token has entropy - a digit or mixed case - not `clean_token_value`)."""
    v = val.lower()
    if (val.startswith("$") or "${" in val or val in ("", "true", "false", "none", "null")
            or any(t in v for t in ("your_", "example", "changeme", "placeholder", "xxxx", "<", "redacted"))):
        return True
    return bool(re.fullmatch(r"[a-z][a-z_]*", val))   # pure lowercase identifier -> variable, not a secret


def scan_secrets(quiet: bool) -> int:
    tracked = [p for p in _run(["git", "ls-files"]).splitlines() if p]
    hits = 0
    for rel in tracked:
        if rel == f"tools/{SELF}":
            continue                       # don't match our own pattern list
        path = REPO / rel
        if path.suffix.lower() in _BIN_EXTS:
            continue
        try:
            raw = path.read_bytes()
            if b"\x00" in raw[:2048] or len(raw) > 2_000_000:
                continue
            text = raw.decode("utf-8", errors="replace")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if len(line) > 500:
                continue
            for label, pat in _SECRET_PATTERNS:
                m = pat.search(line)
                if not m:
                    continue
                val = m.group(1) if m.lastindex else m.group(0)
                if _placeholder(val):
                    continue
                print(f"  [SECRET] {rel}:{lineno}  {label} -> {_redact(val)}")
                hits += 1
                break
    if hits == 0 and not quiet:
        print("  OK - no secrets found in tracked files")
    return hits


def _gitignored(name: str) -> bool:
    r = subprocess.run(["git", "check-ignore", "-q", name], cwd=str(REPO))
    return r.returncode == 0


def _tracked(name: str) -> bool:
    r = subprocess.run(["git", "ls-files", "--error-unmatch", name],
                       cwd=str(REPO), capture_output=True)
    return r.returncode == 0


def scan_env_hygiene(quiet: bool) -> int:
    issues = 0
    if (REPO / ".env").exists():
        if _tracked(".env"):
            print("  [HIGH] .env is TRACKED by git - secrets are in history"); issues += 1
        elif not _gitignored(".env"):
            print("  [WARN] .env exists but is not gitignored (risk of accidental commit)"); issues += 1
        elif not quiet:
            print("  OK - .env present, untracked, and gitignored")
    gi = (REPO / ".gitignore")
    body = gi.read_text(encoding="utf-8", errors="replace") if gi.exists() else ""
    for pat, why in [("*.pem", "TLS/cloudflared cert"), (".cloudflared", "named-tunnel credentials"),
                     ("*credentials*.json", "service-account creds")]:
        if pat not in body and not quiet:
            print(f"  [note] .gitignore has no '{pat}' rule ({why}) - add before that file appears")
    return issues


def _load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _settings_files() -> list[Path]:
    return [p for p in (REPO / ".claude" / "settings.json", REPO / ".claude" / "settings.local.json",
                        REPO / ".mcp.json") if p.exists()]


def scan_hooks(quiet: bool) -> None:
    found = False
    for sf in _settings_files():
        hooks = _load_json(sf).get("hooks", {})
        for event, entries in hooks.items():
            for entry in entries:
                for h in entry.get("hooks", []):
                    cmd = h.get("command", "")
                    if cmd:
                        print(f"  {event}: `{cmd}`  ({sf.name})")
                        found = True
    if not found and not quiet:
        print("  OK - no auto-run hooks configured")


# Only the grants that actually widen the trust surface. Benign tools (ls, grep, find, mkdir, git,
# npm, ffmpeg...) end in ':*' too but aren't reported - that was pure noise.
_EXEC = {"powershell", "powershell.exe", "cmd", "cmd.exe", "bash", "sh", "python", "python3",
         "python.exe", "python3.exe", "node", "node.exe", "wsl"}
_DESTRUCTIVE = {"rm", "del", "rmdir", "remove-item", "taskkill", "mv"}
_NETWORK = {"curl", "wget", "iwr", "invoke-webrequest", "invoke-restmethod"}


def _grant_tool(grant: str) -> str:
    """Bash(.venv/Scripts/python.exe:*) -> 'python.exe'  ;  Bash(rm:*) -> 'rm'."""
    m = re.match(r"\w+\((.*)\)$", grant)
    inner = (m.group(1) if m else grant).split(":", 1)[0].strip().strip('"')
    return inner.replace("\\", "/").rsplit("/", 1)[-1].lower()


def scan_permissions(quiet: bool) -> None:
    cats: dict[str, list[str]] = {
        "arbitrary-exec (can run ANYTHING - makes the rest of the allowlist advisory)": [],
        "destructive (delete/overwrite without asking)": [],
        "network (can reach out / exfiltrate)": [],
        "broad file read (outside the repo)": [],
    }
    for sf in _settings_files():
        for grant in _load_json(sf).get("permissions", {}).get("allow", []):
            tool = _grant_tool(grant)
            if grant.startswith("Read(") and re.search(r"Users/[^/]+|//c/Users|/\*\*", grant):
                cats["broad file read (outside the repo)"].append(grant)
            elif tool in _EXEC:
                cats["arbitrary-exec (can run ANYTHING - makes the rest of the allowlist advisory)"].append(grant)
            elif tool in _DESTRUCTIVE:
                cats["destructive (delete/overwrite without asking)"].append(grant)
            elif tool in _NETWORK:
                cats["network (can reach out / exfiltrate)"].append(grant)
    total = sum(len(v) for v in cats.values())
    for label, grants in cats.items():
        if grants:
            print(f"  {label}:")
            for g in grants:
                print(f"    - {g}")
    if total == 0 and not quiet:
        print("  OK - no arbitrary-exec / destructive / network / broad-read grants")
    elif total:
        print("  (these are fine if intentional - just know the agent can do the above without a prompt)")


def scan_mcp(quiet: bool) -> None:
    found = False
    for sf in _settings_files():
        servers = _load_json(sf).get("mcpServers", {})
        for name, cfg in servers.items():
            target = cfg.get("url") or cfg.get("command") or json.dumps(cfg)
            target = re.sub(r"(?i)(token|key|secret)=[^&\s]+", r"\1=…REDACTED", str(target))
            print(f"  {name}: {target}  ({sf.name})")
            found = True
    if not found and not quiet:
        print("  OK - no MCP servers wired in repo config "
              "(account-level integrations like Gmail/Drive are separate)")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--quiet", action="store_true", help="print findings only (skip OK lines)")
    args = ap.parse_args()

    print("=== 1. Secrets in tracked files ===")
    secrets = scan_secrets(args.quiet)
    print("\n=== 2. .env / credential hygiene ===")
    env_issues = scan_env_hygiene(args.quiet)
    print("\n=== 3. Auto-run hooks (execute outside model review) ===")
    scan_hooks(args.quiet)
    print("\n=== 4. Broad permission grants ===")
    scan_permissions(args.quiet)
    print("\n=== 5. MCP servers ===")
    scan_mcp(args.quiet)

    gating = secrets + env_issues
    print(f"\nsummary: {secrets} secret(s) in tracked files, {env_issues} env-hygiene issue(s)")
    if gating:
        print("FAIL: high-severity trust issue(s) - resolve before committing/sharing.")
    return 1 if gating else 0


if __name__ == "__main__":
    sys.exit(main())
