import Link from "next/link";
import type { Metadata } from "next";
import { api, cropUrl, AuditMatch, AuditKill } from "@/lib/api";
import { signed } from "@/lib/format";

export const revalidate = 30;
export const metadata: Metadata = { title: "Audit" };

// Power-user audit surface: trace a player's ELO back to the source killfeed reads and crops.
// No auth — the whole site is open (read-only API); this is a diagnostic view, not a privileged one.
export default async function AuditPage({
  searchParams,
}: {
  searchParams: { player?: string };
}) {
  const player = (searchParams.player ?? "").trim();

  return (
    <>
      <div className="page-head" style={{ marginBottom: "0.3rem" }}>
        <h1 className="page-title">Audit</h1>
        <span className="page-sub">OCR → ELO traceability</span>
      </div>
      <p className="page-sub" style={{ marginBottom: 0 }}>
        Trace a player&apos;s rating back to the exact killfeed reads that produced it — raw OCR vs.
        canonical name, the kill/knock icon vote, how many reads collapsed into each event, and the
        source crop image.
      </p>

      <form method="get" className="form-row">
        <input
          type="text"
          name="player"
          defaultValue={player}
          className="input"
          placeholder="Exact player name (from the leaderboard)"
          aria-label="Player name"
        />
        <button type="submit" className="btn" style={{ color: "var(--gold)" }}>Trace</button>
      </form>

      {player ? (
        <PlayerTrace player={player} />
      ) : (
        <div className="empty">Enter a player name above to load their audit trace.</div>
      )}
    </>
  );
}

async function PlayerTrace({ player }: { player: string }) {
  let data;
  try {
    data = await api.auditPlayer(player);
  } catch (e) {
    const msg = e instanceof Error ? e.message : String(e);
    return (
      <div className="notice notice-err">
        {msg.startsWith("404") ? `No rated player named “${player}”.` : "Could not reach the API."}
      </div>
    );
  }

  const p = data.player;
  return (
    <>
      <div style={{ display: "flex", gap: "1rem", alignItems: "baseline", flexWrap: "wrap",
                    marginBottom: "1rem", borderBottom: "1px solid var(--border)", paddingBottom: "0.6rem" }}>
        <Link href={`/player/${encodeURIComponent(p.player)}`} className="link-gold"
              style={{ fontSize: "1.15rem", fontWeight: 600 }}>
          {p.player}
        </Link>
        <span style={{ color: "var(--blue)" }} className="num">ELO {Math.round(p.elo)}</span>
        <span className="page-sub num">
          {p.matches_played} matches · {p.total_kills} K / {p.total_deaths} D · peak {Math.round(p.peak_elo)}
        </span>
      </div>

      {data.matches.length === 0 && (
        <div className="empty">No match placements recorded for this player.</div>
      )}
      {data.matches.map((m) => <MatchCard key={m.match_id} m={m} player={player} />)}
    </>
  );
}

function MatchCard({ m, player }: { m: AuditMatch; player: string }) {
  return (
    <div className="card" style={{ marginBottom: "1rem" }}>
      <div style={{ display: "flex", gap: "0.5rem 1rem", alignItems: "baseline", flexWrap: "wrap",
                    background: "var(--bg-elev-2)", padding: "0.5rem 0.8rem", borderBottom: "1px solid var(--border)" }}>
        <Link href={`/matches/${encodeURIComponent(m.match_id)}`} className="link-blue" style={{ fontSize: "0.85rem" }}>
          {new Date(m.start_time.replace(" ", "T")).toLocaleString()}
        </Link>
        <span style={{ color: "var(--gold)", fontSize: "0.85rem" }}>{m.streamer}</span>
        <span className="page-sub">
          {m.survived ? "survived (floor)" : "eliminated"} @ order {m.kill_order_out} of {m.kill_count}
        </span>
        <span className="spacer num" style={{ fontSize: "0.85rem" }}>
          <span className="dim">{Math.round(m.elo_before)} → {Math.round(m.elo_after)}</span>{" "}
          <span className={m.elo_change >= 0 ? "delta-pos" : "delta-neg"} style={{ fontWeight: 600 }}>
            ({signed(m.elo_change)})
          </span>
        </span>
      </div>
      {m.kills.length === 0 ? (
        <p className="page-sub" style={{ padding: "0.5rem 0.8rem", margin: 0 }}>
          No contributing kills involving this player in this match.
        </p>
      ) : (
        m.kills.map((k, i) => <KillRow key={i} k={k} player={player} />)
      )}
    </div>
  );
}

function KillRow({ k, player }: { k: AuditKill; player: string }) {
  const isAttacker = k.attacker === player;
  const crop = k.crop_streamer && k.crop_filename ? cropUrl(k.crop_streamer, k.crop_filename) : null;
  const nameMismatch = k.raw_text != null && k.canonical != null && k.raw_text !== k.canonical;
  return (
    <div style={{ display: "flex", gap: "0.9rem", padding: "0.6rem 0.8rem", flexWrap: "wrap",
                  borderTop: "1px solid var(--border-subtle)", alignItems: "flex-start", fontSize: "0.82rem" }}>
      <div style={{ flex: "0 0 auto", width: "min(340px, 100%)" }}>
        {crop ? (
          // eslint-disable-next-line @next/next/no-img-element
          <img src={crop} alt="source killfeed crop" style={{ width: "100%", maxHeight: 96, objectFit: "contain",
                 borderRadius: 3, border: "1px solid var(--border-strong)", display: "block", background: "#000",
                 imageRendering: "pixelated" }} />
        ) : (
          <span className="faint" style={{ fontStyle: "italic" }}>no crop</span>
        )}
      </div>
      <div style={{ flex: "1 1 220px", minWidth: 0 }}>
        <div className="dim">
          <span style={{ color: isAttacker ? "var(--green)" : "var(--text-dim)", fontWeight: isAttacker ? 600 : 400 }}>
            {k.attacker || "—"}
          </span>
          <span className="faint"> ▸ </span>
          <span style={{ color: !isAttacker ? "var(--red)" : "var(--text-dim)", fontWeight: !isAttacker ? 600 : 400 }}>
            {k.victim || "—"}
          </span>
          <span className="faint num" style={{ marginLeft: 8 }}>#{k.kill_order}</span>
        </div>
        {k.raw_text != null ? (
          <div className="muted" style={{ marginTop: 3 }}>
            raw: <code className="code">{k.raw_text}</code>
            {nameMismatch && <> · canon: <code className="code" style={{ color: "#9cf" }}>{k.canonical}</code></>}
          </div>
        ) : (
          <div className="faint" style={{ marginTop: 3, fontStyle: "italic" }}>
            no source event linked (pre-backlink row)
          </div>
        )}
      </div>
      <div style={{ flex: "0 0 auto", textAlign: "right", whiteSpace: "nowrap" }}>
        {k.event_type && <span className="badge badge-dim" style={{ marginLeft: 6 }}>{k.event_type}</span>}
        {k.icon_vote && (
          <span className="badge" style={{ marginLeft: 6,
                 color: k.icon_vote === "kill" ? "var(--red)" : "var(--blue)",
                 borderColor: "var(--border-strong)" }}>
            vote:{k.icon_vote}
          </span>
        )}
        {k.read_count != null && k.read_count > 1 && (
          <span className="badge badge-dim" style={{ marginLeft: 6 }}>×{k.read_count} reads</span>
        )}
        <div className="faint num" style={{ marginTop: 4 }}>
          conf {k.attacker_conf.toFixed(2)}/{k.victim_conf.toFixed(2)}
        </div>
      </div>
    </div>
  );
}
