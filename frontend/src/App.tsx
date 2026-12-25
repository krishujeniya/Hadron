import React, { Suspense, lazy, useEffect } from "react";
import { ThemeProvider } from "@/lib/themeContext";
import { SWRProvider } from "@/lib/swr";
import { GitHubProvider } from "@/features/auth/github-context";
import { Shell } from "@/components/layout/Shell";
import { RouterProvider, useRouterContext } from "@/compat/next/router-context";
import { SOLUTIONS, SolutionPageView } from "@/features/marketing/SolutionPageView";
import DashboardPage from "@/app/page";

// Lazy load secondary pages for efficient code splitting; keep "/" eager to eliminate CLS.
const ReviewsPage = lazy(() => import("@/app/reviews/page"));
const ReviewDetailPage = lazy(() => import("@/app/reviews/[id]/page"));
const HITLQueuePage = lazy(() => import("@/app/hitl/page"));
const HITLDetailPage = lazy(() => import("@/app/hitl/[id]/page"));
const RepositoriesPage = lazy(() => import("@/app/repositories/page"));
const EconomicsPage = lazy(() => import("@/app/economics/page"));
const HealthPage = lazy(() => import("@/app/health/page"));
const DocsPage = lazy(() => import("@/app/docs/page"));
const AuthCallbackPage = lazy(() => import("@/app/auth/callback/page"));
const NotFoundPage = lazy(() => import("@/app/not-found"));

function resolvePageTitle(pathname: string, framework?: string): string {
  if (pathname === "/" || pathname === "") {
    return "Hadron | Autonomous PR Review Engine · Krish Ujeniya";
  }
  if (pathname === "/reviews") return "Pull Request Reviews | Hadron";
  if (pathname.startsWith("/reviews/")) return "Review Detail | Hadron";
  if (pathname === "/hitl") return "Human Review Queue | Hadron";
  if (pathname.startsWith("/hitl/")) return "Human Review Decision | Hadron";
  if (pathname === "/repositories") return "Repositories | Hadron";
  if (pathname === "/economics") return "Usage and Cost | Hadron";
  if (pathname === "/health") return "System Health | Hadron";
  if (pathname === "/docs" || pathname.startsWith("/docs/")) return "Documentation | Hadron";
  if (pathname.startsWith("/solutions/")) {
    const slug = framework || pathname.slice("/solutions/".length);
    const solution = SOLUTIONS[slug];
    return solution ? `${solution.title} | Hadron` : "Page Not Found | Hadron";
  }
  if (pathname.includes("auth/callback") || pathname.includes("auth%2Fcallback")) {
    return "GitHub Authentication | Hadron";
  }
  return "Page Not Found | Hadron";
}

function PageRouter() {
  const { pathname, params } = useRouterContext();
  const framework = params.framework || (pathname.startsWith("/solutions/") ? pathname.slice("/solutions/".length) : undefined);

  useEffect(() => {
    if (typeof document !== "undefined") {
      document.title = resolvePageTitle(pathname, framework);
    }
  }, [pathname, framework]);

  let PageComponent = <NotFoundPage />;

  if (pathname === "/" || pathname === "") {
    PageComponent = <DashboardPage />;
  } else if (pathname === "/reviews") {
    PageComponent = <ReviewsPage />;
  } else if (pathname.startsWith("/reviews/")) {
    PageComponent = <ReviewDetailPage />;
  } else if (pathname === "/hitl") {
    PageComponent = <HITLQueuePage />;
  } else if (pathname.startsWith("/hitl/")) {
    PageComponent = <HITLDetailPage />;
  } else if (pathname === "/repositories") {
    PageComponent = <RepositoriesPage />;
  } else if (pathname === "/economics") {
    PageComponent = <EconomicsPage />;
  } else if (pathname === "/health") {
    PageComponent = <HealthPage />;
  } else if (pathname === "/docs" || pathname.startsWith("/docs/")) {
    PageComponent = <DocsPage />;
  } else if (pathname.startsWith("/solutions/")) {
    const solution = framework ? SOLUTIONS[framework] : undefined;
    PageComponent = solution ? <SolutionPageView solution={solution} /> : <NotFoundPage />;
  } else if (
    pathname === "/auth/callback" ||
    pathname.startsWith("/auth/callback") ||
    pathname.includes("auth/callback") ||
    pathname.includes("auth%2Fcallback")
  ) {
    PageComponent = <AuthCallbackPage />;
  }

  return (
    <Suspense
      fallback={
        <div className="min-h-[100dvh] flex items-center justify-center font-mono text-xs text-muted" aria-busy="true" role="status">
          Loading...
        </div>
      }
    >
      {PageComponent}
    </Suspense>
  );
}

export function App() {
  return (
    <ThemeProvider>
      <SWRProvider>
        <GitHubProvider>
          <RouterProvider>
            <Shell>
              <PageRouter />
            </Shell>
          </RouterProvider>
        </GitHubProvider>
      </SWRProvider>
    </ThemeProvider>
  );
}

export default App;
