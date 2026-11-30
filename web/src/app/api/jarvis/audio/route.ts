import { audioMeterSchema } from "@/lib/jarvis-monitor"
import { isLocalJarvis } from "@/lib/jarvis-monitor-local"

export const runtime = "nodejs"
export const dynamic = "force-dynamic"

const headers = { "Cache-Control": "private, no-store" }

export async function GET(request: Request) {
  if (!isLocalJarvis(request.headers)) return new Response(null, { status: 404, headers })
  try {
    const response = await fetch("http://127.0.0.1:18766/audio", {
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(450),
      headers: { "X-Jarvis-Monitor": "audio" },
    })
    if (response.ok) {
      const meter = audioMeterSchema.parse(await response.json())
      return Response.json(meter, { headers })
    }
  } catch {
    // 桌面端可以随时重启，轮询在下一次自动恢复。
  }
  return new Response(null, { status: 204, headers })
}
