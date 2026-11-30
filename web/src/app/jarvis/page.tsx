import { headers } from "next/headers"
import { notFound } from "next/navigation"
import { isLocalJarvis } from "@/lib/jarvis-monitor-local"
import { JarvisDashboard } from "./dashboard"

export const dynamic = "force-dynamic"
export const metadata = { title: "Jarvis · 本机监控", robots: { index: false, follow: false } }

export default async function JarvisPage({ searchParams }: {
  searchParams: Promise<{ view?: string | string[] }>
}) {
  if (!isLocalJarvis(await headers())) notFound()
  return <JarvisDashboard initialCompact={(await searchParams).view === "compact"} />
}
