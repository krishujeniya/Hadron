"use client";

import React from "react";
import Link from "next/link";

interface HadronLogoProps {
  size?: "sm" | "md" | "lg";
  /** Retained for backwards compatibility. Brand marks do not animate. */
  animated?: boolean;
  withLink?: boolean;
  showSubtitle?: boolean;
  className?: string;
}

export function HadronLogo({
  size = "md",
  withLink = true,
  showSubtitle = false,
  className = "",
}: HadronLogoProps) {
  const iconSize = {
    sm: 28,
    md: 32,
    lg: 40,
  }[size];

  const textSize = {
    sm: "text-[16px]",
    md: "text-[18px]",
    lg: "text-[22px]",
  }[size];

  const content = (
    <span className={`inline-flex items-center gap-2 min-w-0 select-none ${className}`}>
      <img
        src="/ulogo-logo.svg"
        alt="Hadron"
        width={iconSize}
        height={iconSize}
        className="block dark:hidden shrink-0 object-contain"
        style={{ width: iconSize, height: iconSize }}
      />
      <img
        src="/ulogo-logo-dark.svg"
        alt="Hadron"
        width={iconSize}
        height={iconSize}
        className="hidden dark:block shrink-0 object-contain"
        style={{ width: iconSize, height: iconSize }}
      />
      <span className={`${textSize} font-bold tracking-[-0.04em] text-foreground leading-none whitespace-nowrap`}>
        Hadron
      </span>
      {showSubtitle && (
        <span className="text-[9px] font-medium uppercase tracking-[0.1em] text-muted">
          Multi-agent pull request review
        </span>
      )}
    </span>
  );

  return withLink ? (
    <Link href="/" className="inline-flex items-center" title="Hadron — pull request review" aria-label="Hadron home">
      {content}
    </Link>
  ) : content;
}
