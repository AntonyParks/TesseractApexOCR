import Link from "next/link";
import type { Metadata } from "next";
import { api, MatchKill, MatchPlacement } from "@/lib/api";
import { signed } from "@/lib/format";
import { notFound } from "next/navigation";

export const revalidate = 60;

export const metadata: Metadata = { title: "Match" };

function durationMin(start: string, end: string): number {
  const a = new Date(start.replace(" ", "T")).getTime();
  const b = new Date(end.replace(" ", "T")).getTime();
  return Math.max(0, Math.round((b - a) / 60000));
}

export default async function MatchDetailPage({ params }: { params: { id: string } }) {
  const id = decodeURIComponent(params.id);

  let data;
  try {
    data = await api.match(id);
  } catch (e: unknown) {
    if (e instanceof Error && e.message.startsWith("404")) notFound();
    return <div className="notice notice-err">Could not reach the API.</div>;
  }

  const m = data.match;

  return (
    <>
      <Link href="/matches" className="backlink">← Matches</Link>

      <div style={{ display: "flex", alignItems: "center", gap: "0.6rem", flexWrap: "wrap", margin: "0.75rem 0 0.25rem" }}>
        <h1 className="page-title" style={{ fontSize: "1.4rem" }}>{m.streamer}</h1>
        {m.merged_from && <span className="badge badge-gold" title="Co-lobby streamers merged">merged</span>}
      </div>
      <p className="page-sub">
        {new Date(m.start_time.replace(" ", "T")).toLocaleString()} · {durationMin(m.start_time, m.end_time)} min ·{" "}
        {m.kill_count} kills · {m.players_observed} players
      </p>
      {m.merged_from && (
        <p className="page-sub" style={{ color: "var(--gold)", marginTop: 4 }}>
          Combined view — also includes {m.merged_from.split(",").length} co-lobby record(s).
        </p>
      )}

      <div className="stack-sm" style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "1.5rem", marginTop: "1.5rem" }}>
        {/* ELO changes */}
        <section>
          <h2 className="stat-lbl" style={{ textAlign: "left", marginBottom: "0.5rem" }}>ELO Changes</h2>
          <div className="table-wrap">
            <table className="data">
              <thead>
                <tr>
                  <th>Player</th>
                  <th className="r">Δ</th>
                  <th className="r">After</th>
                </tr>
              </thead>
              <tbody>
                {[...data.placements]
                  .sort((a, b) => b.elo_change - a.elo_change)
                  .map((pl: MatchPlacement) => (
                    <tr key={pl.player}>
                      <td>
                        <Link href={`/player/${encodeURIComponent(pl.player)}`} className="link-gold">
                          {pl.player}
                        </Link>
                      </td>
                      <td className={`r ${pl.elo_change >= 0 ? "delta-pos" : "delta-neg"}`}>{signed(pl.elo_change)}</td>
                      <td className="r" style={{ fontWeight: 600 }}>{Math.round(pl.elo_after)}</td>
                    </tr>
                  ))}
                {data.placements.length === 0 && (
                  <tr><td colSpan={3}><div className="empty">No placements.</div></td></tr>
                )}
              </tbody>
            </table>
          </div>
        </section>

        {/* Kill feed */}
        <section>
          <h2 className="stat-lbl" style={{ textAlign: "left", marginBottom: "0.5rem" }}>
            Kill Feed <span className="faint num">({data.kills.length})</span>
          </h2>
          <div className="table-wrap" style={{ maxHeight: 520, overflowY: "auto" }}>
            <table className="data">
              <thead>
                <tr>
                  <th className="hide-sm">Time</th>
                  <th>Attacker</th>
                  <th>Victim</th>
                </tr>
              </thead>
              <tbody>
                {data.kills.map((k: MatchKill) => (
                  <tr key={k.kill_order}>
                    <td className="faint hide-sm num" style={{ whiteSpace: "nowrap" }}>
                      {new Date(k.timestamp.replace(" ", "T")).toLocaleTimeString()}
                    </td>
                    <td>
                      <Link href={`/player/${encodeURIComponent(k.attacker)}`} className="link-blue">{k.attacker || "—"}</Link>
                    </td>
                    <td>
                      <Link href={`/player/${encodeURIComponent(k.victim)}`} className="link-red">{k.victim || "—"}</Link>
                    </td>
                  </tr>
                ))}
                {data.kills.length === 0 && (
                  <tr><td colSpan={3}><div className="empty">No kills recorded.</div></td></tr>
                )}
              </tbody>
            </table>
          </div>
        </section>
      </div>
    </>
  );
}
