import type { Metadata, Viewport } from "next";
import NavBar from "@/components/NavBar";
import "./globals.css";

export const metadata: Metadata = {
  title: {
    default: "Apex OCR — Killfeed ELO Leaderboard",
    template: "%s · Apex OCR",
  },
  description:
    "Live Apex Legends ELO leaderboard reconstructed from streamers' killfeeds by OCR. Player ratings, match history, and full read-level provenance.",
  metadataBase: new URL("https://apex-elo.com"),
  openGraph: {
    title: "Apex OCR — Killfeed ELO Leaderboard",
    description:
      "Live Apex Legends ELO leaderboard reconstructed from streamers' killfeeds by OCR.",
    type: "website",
  },
};

export const viewport: Viewport = {
  themeColor: "#0a0a0a",
  width: "device-width",
  initialScale: 1,
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body>
        <NavBar />
        <main className="container">{children}</main>
        <footer className="footer">
          <span>Apex OCR</span>
          <span className="dot">·</span>
          <span>ELO reconstructed from streamer killfeeds via OCR</span>
          <span className="dot">·</span>
          <a href="/audit" className="muted">provenance</a>
        </footer>
      </body>
    </html>
  );
}
