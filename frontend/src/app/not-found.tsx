import Link from "next/link";

export default function NotFound() {
  return (
    <div className="empty" style={{ paddingTop: "4rem" }}>
      <div style={{ fontSize: "2rem", fontWeight: 700, color: "var(--gold)", marginBottom: "0.5rem" }}>
        Not found
      </div>
      <p className="muted" style={{ maxWidth: 420, margin: "0 auto 1.25rem" }}>
        That page or player doesn&apos;t exist. Player lookups are exact — check the spelling
        against the leaderboard.
      </p>
      <Link href="/" className="btn">← Back to leaderboard</Link>
    </div>
  );
}
