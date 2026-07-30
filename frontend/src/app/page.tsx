"use client";

import { useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { api, PlayerRating } from "@/lib/api";
import { eloTier, formatKD, medal } from "@/lib/format";

type SortKey = "rank" | "elo" | "matches" | "kills" | "deaths" | "kd";
const PAGE = 50;

function kdNum(p: PlayerRating): number {
  if (p.total_deaths === 0) return p.total_kills > 0 ? Number.POSITIVE_INFINITY : 0;
  return p.total_kills / p.total_deaths;
}

export default function LeaderboardPage() {
  const [all, setAll] = useState<PlayerRating[] | null>(null);
  const [err, setErr] = useState(false);
  const [min, setMin] = useState(3);
  const [sort, setSort] = useState<SortKey>("rank");
  const [dir, setDir] = useState<"asc" | "desc">("desc");
  const [page, setPage] = useState(1);

  useEffect(() => {
    // API caps limit at 1000; ~349 rated players today, so one fetch covers all.
    api
      .rankings({ min_matches: 1, limit: 1000 })
      .then((r) => setAll(r.players))
      .catch(() => setErr(true));
  }, []);

  useEffect(() => setPage(1), [min, sort, dir]);

  const filtered = useMemo(
    () => (all ?? []).filter((p) => p.matches_played >= min),
    [all, min]
  );

  const sorted = useMemo(() => {
    if (sort === "rank") return filtered; // API order == conservative estimate (mu - 2*rd)
    const val = (p: PlayerRating) =>
      sort === "elo" ? p.elo
      : sort === "matches" ? p.matches_played
      : sort === "kills" ? p.total_kills
      : sort === "deaths" ? p.total_deaths
      : kdNum(p);
    return [...filtered].sort((a, b) => {
      const d = val(a) - val(b);
      return dir === "asc" ? d : -d;
    });
  }, [filtered, sort, dir]);

  const totalPages = Math.max(1, Math.ceil(sorted.length / PAGE));
  const rows = sorted.slice((page - 1) * PAGE, page * PAGE);

  function toggleSort(k: SortKey) {
    if (k === sort) {
      if (k === "rank") return; // rank isn't directionally sortable
      setDir((d) => (d === "asc" ? "desc" : "asc"));
    } else {
      setSort(k);
      setDir(k === "deaths" ? "asc" : "desc"); // fewer deaths is "better", so default ascending
    }
  }

  return (
    <>
      <div className="page-head">
        <h1 className="page-title">ELO Leaderboard</h1>
        <span className="page-sub num">
          {all ? filtered.length.toLocaleString() : "…"} players · min {min}{" "}
          {min === 1 ? "match" : "matches"}
        </span>
        <div className="spacer" />
        <div className="seg" role="group" aria-label="Minimum matches filter">
          {[1, 3, 5].map((m) => (
            <button key={m} onClick={() => setMin(m)} className={m === min ? "active" : ""}>
              {m}+
            </button>
          ))}
        </div>
      </div>

      {err ? (
        <div className="notice notice-err">
          Could not reach the API. The leaderboard is served from a local capture pipeline via
          tunnel — if you&apos;re seeing this, the pipeline is offline.
        </div>
      ) : !all ? (
        <div className="table-wrap" style={{ padding: "0.5rem 0.8rem" }}>
          {Array.from({ length: 12 }).map((_, i) => (
            <div key={i} className="skeleton" style={{ height: 16, margin: "0.6rem 0", opacity: 1 - i * 0.05 }} />
          ))}
        </div>
      ) : (
        <>
          <div className="table-wrap">
            <table className="data">
              <thead>
                <tr>
                  <th className="rank">#</th>
                  <th>Player</th>
                  <Th col="elo" label="ELO" sort={sort} dir={dir} onSort={toggleSort} />
                  <Th col="matches" label="Matches" sort={sort} dir={dir} onSort={toggleSort} className="hide-sm" />
                  <Th col="kills" label="Kills" sort={sort} dir={dir} onSort={toggleSort} className="hide-sm" />
                  <Th col="deaths" label="Deaths" sort={sort} dir={dir} onSort={toggleSort} className="hide-sm" />
                  <Th col="kd" label="K/D" sort={sort} dir={dir} onSort={toggleSort} />
                </tr>
              </thead>
              <tbody>
                {rows.map((p, i) => {
                  const pos = (page - 1) * PAGE + i + 1;
                  const tier = eloTier(p.elo);
                  const kd = formatKD(p.total_kills, p.total_deaths);
                  const m = sort === "rank" ? medal(pos) : null;
                  return (
                    <tr key={p.player}>
                      <td className="rank">{m ? <span className="medal">{m}</span> : pos}</td>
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
                {rows.length === 0 && (
                  <tr><td colSpan={7}><div className="empty">No players at this match threshold.</div></td></tr>
                )}
              </tbody>
            </table>
          </div>

          <nav className="pager" aria-label="Pagination">
            <button className="btn" onClick={() => setPage((p) => p - 1)} disabled={page <= 1}>← Prev</button>
            <span className="page-of num">Page {page} / {totalPages}</span>
            <button className="btn" onClick={() => setPage((p) => p + 1)} disabled={page >= totalPages}>Next →</button>
          </nav>
        </>
      )}
    </>
  );
}

function Th({
  col, label, sort, dir, onSort, className = "",
}: {
  col: SortKey;
  label: string;
  sort: SortKey;
  dir: "asc" | "desc";
  onSort: (k: SortKey) => void;
  className?: string;
}) {
  const active = sort === col;
  return (
    <th className={`r sortable ${className}`} aria-sort={active ? (dir === "asc" ? "ascending" : "descending") : "none"}>
      <button type="button" onClick={() => onSort(col)} className="th-btn">
        {label}
        <span className="sort-caret" aria-hidden="true">{active ? (dir === "asc" ? "▲" : "▼") : ""}</span>
      </button>
    </th>
  );
}
