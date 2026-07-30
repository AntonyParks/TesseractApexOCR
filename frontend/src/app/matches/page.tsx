import Link from "next/link";
import { api, Match } from "@/lib/api";

export const revalidate = 60;

function durationMin(start: string, end: string): number {
  const a = new Date(start.replace(" ", "T")).getTime();
  const b = new Date(end.replace(" ", "T")).getTime();
  return Math.max(0, Math.round((b - a) / 60000));
}

export default async function MatchesPage({
  searchParams,
}: {
  searchParams: { page?: string; streamer?: string };
}) {
  const page = Math.max(1, parseInt(searchParams.page ?? "1", 10));
  const streamer = searchParams.streamer;
  const limit = 50;
  const offset = (page - 1) * limit;

  let data;
  try {
    data = await api.matches({ limit, offset, streamer });
  } catch {
    return <div className="notice notice-err">Could not reach the API.</div>;
  }

  const totalPages = Math.max(1, Math.ceil(data.total / limit));
  const q = (p: number) => `/matches?page=${p}${streamer ? `&streamer=${encodeURIComponent(streamer)}` : ""}`;

  return (
    <>
      <div className="page-head">
        <h1 className="page-title">Matches</h1>
        <span className="page-sub">{data.total.toLocaleString()} sessions</span>
        {streamer && (
          <>
            <span className="spacer" />
            <span className="badge badge-dim">
              {streamer}
              <Link href="/matches" className="muted" style={{ marginLeft: 6 }} aria-label="Clear streamer filter">✕</Link>
            </span>
          </>
        )}
      </div>

      <div className="table-wrap">
        <table className="data">
          <thead>
            <tr>
              <th>Date</th>
              <th>Streamer</th>
              <th className="r hide-sm">Duration</th>
              <th className="r">Kills</th>
              <th className="r hide-sm">Players</th>
            </tr>
          </thead>
          <tbody>
            {data.matches.map((m: Match) => (
              <tr key={m.match_id}>
                <td style={{ whiteSpace: "nowrap" }}>
                  <Link href={`/matches/${encodeURIComponent(m.match_id)}`} className="link-blue">
                    {new Date(m.start_time.replace(" ", "T")).toLocaleString()}
                  </Link>
                  {m.merged_from && (
                    <span className="badge badge-gold" style={{ marginLeft: 8 }} title="Co-lobby streamers merged">
                      merged
                    </span>
                  )}
                </td>
                <td>
                  <Link href={`/matches?streamer=${encodeURIComponent(m.streamer)}`} className="link-gold">
                    {m.streamer}
                  </Link>
                </td>
                <td className="r hide-sm dim">{durationMin(m.start_time, m.end_time)}m</td>
                <td className="r">{m.kill_count}</td>
                <td className="r hide-sm dim">{m.players_observed}</td>
              </tr>
            ))}
            {data.matches.length === 0 && (
              <tr>
                <td colSpan={5}><div className="empty">No matches{streamer ? ` for ${streamer}` : ""}.</div></td>
              </tr>
            )}
          </tbody>
        </table>
      </div>

      <nav className="pager" aria-label="Pagination">
        {page > 1 ? <Link href={q(page - 1)} className="btn">← Prev</Link> : <span className="btn" aria-disabled="true">← Prev</span>}
        <span className="page-of num">Page {page} / {totalPages}</span>
        {page < totalPages ? <Link href={q(page + 1)} className="btn">Next →</Link> : <span className="btn" aria-disabled="true">Next →</span>}
      </nav>
    </>
  );
}
