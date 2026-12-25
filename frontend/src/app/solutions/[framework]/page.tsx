import type { Metadata } from "next";
import { notFound } from "next/navigation";
import { SOLUTIONS, SolutionPageView } from "@/features/marketing/SolutionPageView";

const BASE_URL = process.env.NEXT_PUBLIC_APP_URL || "https://hadron-pr.pages.dev";

export async function generateStaticParams() {
  return Object.keys(SOLUTIONS).map((framework) => ({
    framework,
  }));
}

export async function generateMetadata({
  params,
}: {
  params: Promise<{ framework: string }>;
}): Promise<Metadata> {
  const { framework } = await params;
  const item = SOLUTIONS[framework];
  if (!item) {
    return {
      title: "Solutions | Hadron Autonomous PR Review",
    };
  }

  return {
    title: `${item.title} | Hadron`,
    description: item.description,
    keywords: item.targetKeywords,
    alternates: {
      canonical: `${BASE_URL}/solutions/${item.slug}`,
    },
    openGraph: {
      title: `${item.title} | Hadron`,
      description: item.description,
      url: `${BASE_URL}/solutions/${item.slug}`,
      type: "article",
    },
    twitter: {
      card: "summary_large_image",
      title: `${item.title} | Hadron`,
      description: item.description,
    },
  };
}

export default async function SolutionDetailPage({
  params,
}: {
  params: Promise<{ framework: string }>;
}) {
  const { framework } = await params;
  const solution = SOLUTIONS[framework];
  if (!solution) {
    notFound();
  }

  return <SolutionPageView solution={solution} />;
}
