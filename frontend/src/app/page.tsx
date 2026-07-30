import Link from "next/link";
import { api, PlayerRating } from "@/lib/api";
import { eloTier, formatKD, medal } from "@/lib/format";

export const revalidate = 60;

export default async function LeaderboardPage({
  searchParams,
}: {
  searchParams: { page?: string; min?: string };
}) {
  const page = Math.max(1, parseInt(searchParams.page ?? "1", 10));
  const min = parseInt(searchParams.min ?? "3", 10);
  const limit = 50;
  const offset = (page - 1) * limit;

  let data;
  try {
    data = await api.rankings({ min_matches: min, limit, offset });
  } catch {
    return (
      <div className="notice notice-err">
        Could not reach the API. The leaderboard is served from a local capture pipeline via
        tunnel — if you&apos;re seeing this, the pipeline is offline.
      </div>
    );
  }

  const totalPages = Math.max(1, Math.ceil(data.total / limit));

  return (
    <>
      <div className="page-head">
        <h1 className="page-title">ELO Leaderboard</h1>
        <span className="page-sub">
          {data.total.toLocaleString()} players · min {min} {min === 1 ? "match" : "matches"}
        </span>
        <div className="spacer" />
        <div className="seg" role="group" aria-label="Minimum matches filter">
          {[1, 3, 5].map((m) => (
            <Link key={m} href={`/?min=${m}`} className={m === min ? "active" : ""}>
              {m}+
            </Link>
          ))}
        </div>
      </div>

      <p className="page-sub" style={{ marginTop: "-0.5rem", marginBottom: "1rem" }}>
        Glicko-2 ratings from streamers&apos; killfeeds, ranked by conservative estimate
        (ELO − 2×uncertainty). A higher but less-proven ELO (bigger ±) can rank below a lower,
        more-certain one — more games shrink the ±.
      </p>

      <div className="table-wrap">
        <table className="data">
          <thead>
            <tr>
              <th className="rank">#</th>
              <th>Player</th>
              <th className="r">ELO</th>
              <th className="r hide-sm">Matches</th>
              <th className="r hide-sm">Kills</th>
              <th className="r hide-sm">Deaths</th>
              <th className="r">K/D</th>
            </tr>
          </thead>
          <tbody>
            {data.players.map((p: PlayerRating, i: number) => {
              const rank = offset + i + 1;
              const tier = eloTier(p.elo);
              const kd = formatKD(p.total_kills, p.total_deaths);
              const m = medal(rank);
              return (
                <tr key={p.player}>
                  <td className="rank">{m ? <span className="medal">{m}</span> : rank}</td>
                  <td>
                    <Link href={`/player/${encodeURIComponent(p.player)}`} className="link-gold">
                      {p.player}
                    </Link>
                  </td>
                  <td className="r">
                    <span style={{ fontWeight: 600, color: tier.color }}>{Math.round(p.elo)}</span>
                    {p.rd != null && (
                      <span className="faint num" style={{ fontSize: "0.7rem", marginLeft: 5 }}>
                        ±{Math.round(p.rd)}
                      </span>
                    )}
                  </td>
                  <td className="r hide-sm dim">{p.matches_played}</td>
                  <td className="r hide-sm">{p.total_kills}</td>
                  <td className="r hide-sm">{p.total_deaths}</td>
                  <td className="r" style={{ color: kd.strong ? "var(--blue)" : "var(--text)" }}>
                    {kd.text}
                  </td>
                </tr>
              );
            })}
            {data.players.length === 0 && (
              <tr>
                <td colSpan={7}>
                  <div className="empty">No players at this match threshold yet.</div>
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>

      <nav className="pager" aria-label="Pagination">
        {page > 1 ? (
          <Link href={`/?page=${page - 1}&min=${min}`} className="btn">
            ← Prev
          </Link>
        ) : (
          <span className="btn" aria-disabled="true">← Prev</span>
        )}
        <span className="page-of num">
          Page {page} / {totalPages}
        </span>
        {page < totalPages ? (
          <Link href={`/?page=${page + 1}&min=${min}`} className="btn">
            Next →
          </Link>
        ) : (
          <span className="btn" aria-disabled="true">Next →</span>
        )}
      </nav>
    </>
  );
}
