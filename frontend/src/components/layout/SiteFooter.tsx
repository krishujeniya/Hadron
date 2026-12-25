"use client";

import { useEffect, useRef, useState } from "react";
import Link from "next/link";

export function SiteFooter() {
  const wordmarkRef = useRef<HTMLDivElement>(null);
  const [inView, setInView] = useState(false);

  useEffect(() => {
    const el = wordmarkRef.current;
    if (!el || typeof window === "undefined") return;

    const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
    if (reduceMotion.matches) {
      setInView(true);
      return;
    }

    let rafId = 0;
    const checkPosition = () => {
      rafId = 0;
      const rect = el.getBoundingClientRect();
      const vh = window.innerHeight || 800;
      setInView(rect.top + rect.height * 0.5 <= vh);
    };

    const scheduleCheck = () => {
      if (!rafId) rafId = window.requestAnimationFrame(checkPosition);
    };

    let observer: IntersectionObserver | null = null;
    if ("IntersectionObserver" in window) {
      observer = new IntersectionObserver(scheduleCheck, { threshold: [0, 0.25, 0.5, 1] });
      observer.observe(el);
    }

    window.addEventListener("scroll", scheduleCheck, { passive: true });
    window.addEventListener("resize", scheduleCheck, { passive: true });
    checkPosition();

    return () => {
      if (observer) observer.disconnect();
      if (rafId) window.cancelAnimationFrame(rafId);
      window.removeEventListener("scroll", scheduleCheck);
      window.removeEventListener("resize", scheduleCheck);
    };
  }, []);

  const handleBackToTop = (event: React.MouseEvent<HTMLButtonElement>) => {
    event.preventDefault();
    const reduceMotion =
      typeof window !== "undefined" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    window.scrollTo({ top: 0, behavior: reduceMotion ? "auto" : "smooth" });
  };

  return (
    <footer className="site-footer">
      <div className="footer-shell">
        <div className="footer-top">
          <p className="footer-tagline">
            © 2026 Hadron — Autonomous Multi-Agent PR Review Engine
          </p>
          <nav className="footer-links" aria-label="Footer">
            <Link href="/docs">Docs</Link>
            <Link href="/solutions/python-security-audit">Python Security</Link>
            <Link href="/solutions/nextjs-pr-review">Next.js Review</Link>
            <Link href="/health">Health</Link>
            <a
              href="https://github.com/sponsors/krishujeniya"
              target="_blank"
              rel="noopener noreferrer"
            >
              Sponsor
            </a>
            <a
              href="https://github.com/krishujeniya/Hadron"
              target="_blank"
              rel="noopener noreferrer"
            >
              GitHub
            </a>
          </nav>
        </div>

        <div className="footer-banner" aria-hidden="true">
          <div
            ref={wordmarkRef}
            id="footer-wordmark"
            className={`footer-wordmark${inView ? " in-view" : ""}`}
          >
            <span className="footer-part footer-left">
              <span className="footer-letter">H</span>
              <span className="footer-letter">A</span>
              <span className="footer-letter">D</span>
            </span>
            <span className="footer-part footer-right">
              <span className="footer-letter footer-float-1">R</span>
              <span className="footer-letter footer-float-2">O</span>
              <span className="footer-letter footer-float-3">N</span>
            </span>
          </div>
        </div>

        <div className="footer-bottom">
          <div className="footer-meta">
            <span>Hadron</span>
            <span className="footer-sep" aria-hidden="true">
              /
            </span>
            <a href="https://krishujeniya.pages.dev/" rel="author">
              Built by Krish Ujeniya
            </a>
          </div>
          <button
            type="button"
            onClick={handleBackToTop}
            className="back-top"
            aria-label="Back to top"
          >
            <span>Back to top</span>
            <svg
              width="14"
              height="14"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
              aria-hidden="true"
            >
              <path d="M12 5l0 14" />
              <path d="M18 11l-6 -6" />
              <path d="M6 11l6 -6" />
            </svg>
          </button>
        </div>
      </div>
    </footer>
  );
}
