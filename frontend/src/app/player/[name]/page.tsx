import Link from "next/link";
import type { Metadata } from "next";
import { api, MatchHistory } from "@/lib/api";
import { eloTier, formatKD, signed } from "@/lib/format";
import { notFound } from "next/navigation";

export const revalidate = 60;

export async function generateMetadata({
  params,
}: {
  params: { name: string };
}): Promise<Metadata> {
  return { title: decodeURIComponent(params.name) };
}

export default async function PlayerPage({ params }: { params: { name: string } }) {
  const name = decodeURIComponent(params.name);

  let data;
  try {
    data = await api.player(name);
  } catch (e: unknown) {
    if (e instanceof Error && e.message.startsWith("404")) notFound();
    return <div className="notice notice-err">Could not reach the API.</div>;
  }

  const p = data.player;
  const tier = eloTier(p.elo);
  const kd = formatKD(p.total_kills, p.total_deaths);
  // match_history is newest-first; chart wants chronological.
  const eloSeries = [...data.match_history].reverse().map((m) => m.elo_after);

  return (
    <>
      <Link href="/" className="backlink">← Leaderboard</Link>

      <div style={{ display: "flex", alignItems: "center", gap: "0.75rem", flexWrap: "wrap", margin: "0.75rem 0 0.25rem" }}>
        <h1 className="page-title" style={{ fontSize: "1.6rem" }}>{p.player}</h1>
        <span className={`badge ${tier.badgeClass}`}>{tier.label}</span>
      </div>

      <div className="stat-row" style={{ margin: "1rem 0" }}>
        <Stat label="ELO" value={Math.round(p.elo)} color={tier.color}
              sub={p.rd != null ? `±${Math.round(p.rd)}` : undefined} />
        <Stat label="Peak" value={Math.round(p.peak_elo)} />
        <Stat label="Matches" value={p.matches_played} />
        <Stat label="Kills" value={p.total_kills} />
        <Stat label="Deaths" value={p.total_deaths} />
        <Stat label="K/D" value={kd.text} color={kd.strong ? "var(--blue)" : undefined} />
      </div>

      {eloSeries.length >= 2 && (
        <div className="card card-pad" style={{ marginBottom: "1.5rem" }}>
          <div className="stat-lbl" style={{ textAlign: "left", marginBottom: "0.5rem" }}>
            ELO over {eloSeries.length} matches
          </div>
          <Sparkline points={eloSeries} />
        </div>
      )}

      <h2 className="page-sub" style={{ fontSize: "0.8rem", textTransform: "uppercase", letterSpacing: "0.05em", marginBottom: "0.6rem" }}>
        Match History
      </h2>
      {data.match_history.length === 0 ? (
        <div className="empty">No matches recorded.</div>
      ) : (
        <div className="table-wrap">
          <table className="data">
            <thead>
              <tr>
                <th>Date</th>
                <th className="hide-sm">Streamer</th>
                <th className="r">Kills</th>
                <th className="r">ELO Δ</th>
                <th className="r">ELO After</th>
              </tr>
            </thead>
            <tbody>
              {data.match_history.map((m: MatchHistory) => (
                <tr key={m.match_id}>
                  <td>
                    <Link href={`/matches/${encodeURIComponent(m.match_id)}`} className="link-blue">
                      {new Date(m.start_time).toLocaleDateString()}
                    </Link>
                  </td>
                  <td className="hide-sm dim">{m.streamer}</td>
                  <td className="r">{m.kill_count}</td>
                  <td className={`r ${m.elo_change >= 0 ? "delta-pos" : "delta-neg"}`}>
                    {signed(m.elo_change)}
                  </td>
                  <td className="r" style={{ fontWeight: 600 }}>{Math.round(m.elo_after)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}

function Stat({ label, value, color, sub }: { label: string; value: string | number; color?: string; sub?: string }) {
  return (
    <div className="stat">
      <div className="stat-val num" style={color ? { color } : undefined}>
        {value}
        {sub && <span className="faint" style={{ fontSize: "0.7rem", marginLeft: 4 }}>{sub}</span>}
      </div>
      <div className="stat-lbl">{label}</div>
    </div>
  );
}

// Server-rendered inline SVG — no client JS, no chart library.
function Sparkline({ points }: { points: number[] }) {
  const w = 640, h = 60, pad = 6;
  const min = Math.min(...points);
  const max = Math.max(...points);
  const range = max - min || 1;
  const step = (w - pad * 2) / (points.length - 1);
  const xy = points.map((v, i) => [
    pad + i * step,
    h - pad - ((v - min) / range) * (h - pad * 2),
  ]);
  const line = xy.map((c, i) => `${i ? "L" : "M"}${c[0].toFixed(1)} ${c[1].toFixed(1)}`).join(" ");
  const area = `${line} L${xy[xy.length - 1][0].toFixed(1)} ${h} L${xy[0][0].toFixed(1)} ${h} Z`;
  const last = xy[xy.length - 1];
  return (
    <svg viewBox={`0 0 ${w} ${h}`} preserveAspectRatio="none" width="100%" height="60"
         role="img" aria-label={`ELO trend from ${Math.round(points[0])} to ${Math.round(points[points.length - 1])}`}>
      <defs>
        <linearGradient id="elofill" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="var(--gold)" stopOpacity="0.28" />
          <stop offset="100%" stopColor="var(--gold)" stopOpacity="0" />
        </linearGradient>
      </defs>
      <path d={area} fill="url(#elofill)" />
      <path d={line} fill="none" stroke="var(--gold)" strokeWidth="1.6" vectorEffect="non-scaling-stroke" />
      <circle cx={last[0]} cy={last[1]} r="2.6" fill="var(--gold)" />
    </svg>
  );
}
