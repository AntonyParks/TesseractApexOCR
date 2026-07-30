// Shared display helpers. Keeping ELO/K-D logic here so every page renders them
// identically (and correctly — see formatKD's deaths===0 handling).

export interface Tier {
  label: string;
  badgeClass: string; // maps to .badge-gold / -silver / -bronze / -dim
  color: string; // CSS var for numeric emphasis
}

export function eloTier(elo: number): Tier {
  if (elo >= 1400) return { label: "Gold", badgeClass: "badge-gold", color: "var(--tier-gold)" };
  if (elo >= 1200) return { label: "Silver", badgeClass: "badge-silver", color: "var(--tier-silver)" };
  if (elo >= 1050) return { label: "Bronze", badgeClass: "badge-bronze", color: "var(--tier-bronze)" };
  return { label: "Unranked", badgeClass: "badge-dim", color: "var(--text-muted)" };
}

// A 7-kill / 0-death player has no *ratio* — render "7–0", not a fake "7.00".
export function formatKD(kills: number, deaths: number): { text: string; strong: boolean } {
  if (deaths === 0) return { text: kills > 0 ? `${kills}–0` : "0", strong: kills >= 3 };
  const r = kills / deaths;
  return { text: r.toFixed(2), strong: r >= 2 };
}

export function medal(rank: number): string | null {
  return rank === 1 ? "\u{1F947}" : rank === 2 ? "\u{1F948}" : rank === 3 ? "\u{1F949}" : null;
}

export function signed(n: number): string {
  const r = Math.round(n);
  return r >= 0 ? `+${r}` : `${r}`;
}
