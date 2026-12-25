"use client";

import { useEffect, useRef, useState, Suspense } from "react";
import { useSearchParams, useRouter } from "next/navigation";
import { api } from "@/lib/api";
import { useGitHubAccount } from "@/features/auth/github-context";

function CallbackHandler() {
  const searchParams = useSearchParams();
  const router = useRouter();
  const { selectAccount } = useGitHubAccount();

  const exchangeRef = useRef<Promise<import("@/lib/types").AccountProfile> | null>(null);

  const [statusText, setStatusText] = useState("Authenticating with GitHub...");
  const [errorText, setErrorText] = useState<string | null>(null);

  useEffect(() => {
    let code = searchParams.get("code");
    let state = searchParams.get("state");

    // Resilient fallback extraction for GitHub Pages SPA redirects
    if ((!code || !state) && typeof window !== "undefined") {
      try {
        const urlObj = new URL(window.location.href);
        code = code || urlObj.searchParams.get("code");
        state = state || urlObj.searchParams.get("state");

        if (!code || !state) {
          const rawSearch = window.location.search || window.location.hash;
          if (rawSearch) {
            const normalized = rawSearch.replace(/~and~/g, "&");
            const codeMatch = normalized.match(/[?&#]code=([^&#]+)/);
            const stateMatch = normalized.match(/[?&#]state=([^&#]+)/);
            if (codeMatch) code = decodeURIComponent(codeMatch[1]);
            if (stateMatch) state = decodeURIComponent(stateMatch[1]);
          }
        }
      } catch {}
    }

    if (!code || !state) {
      setErrorText("Missing GitHub authorization code or security state. Please sign in again.");
      return;
    }

    let active = true;
    // Reuse the in-flight exchange during StrictMode's effect replay.
    if (!exchangeRef.current) {
      exchangeRef.current = api.auth.callback(code!, state!);
    }
    exchangeRef.current.then((profile) => {
      if (!active) return;
      selectAccount(profile);
      setStatusText(`Authenticated as @${profile.login}. Redirecting...`);
      router.replace("/");
    }).catch((err: unknown) => {
      if (active) setErrorText(err instanceof Error ? err.message : "Authentication failed");
    });
    return () => { active = false; };
  }, [searchParams, router, selectAccount]);

  return (
    <div className="min-h-[60vh] flex items-center justify-center px-4 py-12">
      <div className="bg-panel border border-border rounded-2xl p-6 sm:p-8 max-w-md w-full text-center space-y-4 shadow-sm">
        {errorText ? (
          <div role="alert" className="space-y-4">
            <div className="w-12 h-12 rounded-full bg-err/15 text-err flex items-center justify-center mx-auto" aria-hidden="true">
              <svg className="w-6 h-6 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <line x1="18" y1="6" x2="6" y2="18" />
                <line x1="6" y1="6" x2="18" y2="18" />
              </svg>
            </div>
            <h1 className="text-xl font-semibold text-foreground">Sign-in failed</h1>
            <p className="text-sm text-muted leading-relaxed">{errorText}</p>
            <button
              type="button"
              onClick={() => router.push("/")}
              className="mt-2 inline-flex min-h-[44px] items-center justify-center px-5 py-2.5 bg-primary-action text-white dark:text-black text-sm font-semibold rounded-xl hover:opacity-90 whitespace-nowrap transition-opacity focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2"
            >
              Return to dashboard
            </button>
          </div>
        ) : (
          <div role="status" className="space-y-4">
            <div className="w-10 h-10 border-2 border-accent border-t-transparent rounded-full animate-spin mx-auto" aria-hidden="true" />
            <h1 className="text-xl font-semibold text-foreground">GitHub authentication</h1>
            <p className="text-sm text-muted">{statusText}</p>
          </div>
        )}
      </div>
    </div>
  );
}

export default function AuthCallbackPage() {
  return (
    <Suspense fallback={<div role="status" className="p-8 text-center text-muted">Processing GitHub login...</div>}>
      <CallbackHandler />
    </Suspense>
  );
}
