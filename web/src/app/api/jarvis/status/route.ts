import { open } from "node:fs/promises"
import { resolve } from "node:path"
import { z } from "zod"
import { roundSchema, snapshotSchema, type MonitorStatus } from "@/lib/jarvis-monitor"
import { isLocalJarvis } from "@/lib/jarvis-monitor-local"

export const runtime = "nodejs"
export const dynamic = "force-dynamic"

const headers = { "Cache-Control": "private, no-store" }
const maxBytes = 256 * 1024
const acceptanceSchema = z.object({ version: z.literal(1), rounds: z.array(roundSchema).max(180) })

async function readLocalFile(name: string): Promise<unknown> {
  const root = process.env.JARVIS_DATA_DIR ?? resolve(process.cwd(), "../data")
  const file = await open(resolve(root, name), "r")
  try {
    const stat = await file.stat()
    if (!stat.isFile() || stat.size > maxBytes) throw new Error("监控文件不符合大小限制")
    const buffer = Buffer.alloc(stat.size)
    const { bytesRead } = await file.read(buffer, 0, buffer.length, 0)
    return JSON.parse(buffer.toString("utf8", 0, bytesRead).replace(/^\uFEFF/, ""))
  } finally {
    await file.close()
  }
}

function missing(error: unknown) {
  return error instanceof Error && "code" in error && error.code === "ENOENT"
}

export async function GET(request: Request) {
  if (!isLocalJarvis(request.headers)) return new Response(null, { status: 404, headers })

  const status: MonitorStatus = { health: "missing", snapshot: null, acceptance: [], acceptanceError: false }
  const [snapshot, acceptance] = await Promise.allSettled([
    readLocalFile("monitor-status.json").then(value => snapshotSchema.parse(value)),
    readLocalFile("monitor-acceptance.json").then(value => acceptanceSchema.parse(value)),
  ])
  if (snapshot.status === "fulfilled") {
    status.snapshot = snapshot.value
    const age = Date.now() - Date.parse(snapshot.value.at)
    status.health = (age > 6000 || age < -6000) ? "stale" : "online"
  } else if (!missing(snapshot.reason)) {
    status.health = "error"
  }
  if (acceptance.status === "fulfilled") {
    status.acceptance = acceptance.value.rounds
  } else if (!missing(acceptance.reason)) {
    status.acceptanceError = true
  }
  return Response.json(status, { headers })
}
