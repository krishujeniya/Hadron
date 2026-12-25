import Link from "next/link";

export default function NotFound() {
  return (
    <div className="min-h-[60vh] flex flex-col items-center justify-center px-4 sm:px-6 py-12 text-center">
      <div className="w-16 h-16 rounded-2xl bg-panel border border-border flex items-center justify-center text-2xl font-semibold text-accent mb-4 shadow-sm" aria-hidden="true">
        404
      </div>
      <h1 className="text-2xl font-bold tracking-tight text-foreground">
        Page not found
      </h1>
      <p className="mt-2 text-sm text-muted max-w-md leading-relaxed">
        The review, repository, or page you requested does not exist or may belong to a different authorized workspace.
      </p>
      <div className="mt-6 flex flex-wrap items-center justify-center gap-3">
        <Link
          href="/"
          className="inline-flex min-h-[44px] items-center justify-center px-5 py-2.5 text-sm font-semibold rounded-xl bg-primary-action text-white dark:text-black hover:opacity-90 border border-border/40 shadow-sm transition-all duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 active:scale-[0.98] whitespace-nowrap"
        >
          Return to Overview
        </Link>
        <Link
          href="/reviews"
          className="inline-flex min-h-[44px] items-center justify-center px-5 py-2.5 text-sm font-medium rounded-xl bg-panel text-foreground border border-border hover:bg-surface shadow-xs transition-all duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 active:scale-[0.98] whitespace-nowrap"
        >
          Browse Reviews
        </Link>
      </div>
    </div>
  );
}
