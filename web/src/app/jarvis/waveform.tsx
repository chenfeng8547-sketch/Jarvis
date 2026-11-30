"use client"

import { useQuery } from "@tanstack/react-query"
import { AudioLines } from "lucide-react"
import { Badge } from "@/components/ui/badge"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import type { AudioMeter } from "@/lib/jarvis-monitor"
import { useJarvisCopy } from "./copy"

const ticks = Array.from({ length: 24 }, (_, index) => index)

function Meter({ label, levels = [], output = false }: { label: string; levels?: number[]; output?: boolean }) {
  const { copy } = useJarvisCopy()
  const active = levels.some(level => level > 0)
  return (
    <div className="min-w-0 rounded-lg border border-border bg-background/35 px-3 py-2">
      <div className="flex flex-wrap items-center justify-between gap-x-2 text-xs text-muted-foreground">
        <span>{label}</span>
        {!active && <span>{copy.noLevel}</span>}
      </div>
      <div aria-hidden="true" className="mt-1.5 flex h-9 items-center gap-0.5 sm:gap-1">
        {ticks.map(index => {
          const level = levels[index + levels.length - ticks.length] ?? 0
          return <span key={index} className={`min-w-0 flex-1 rounded-full motion-safe:transition-[height,opacity]
            motion-safe:duration-150 ${output ? "bg-violet-300" : "bg-cyan-300"}`}
            style={{ height: `${6 + level * 4.7}%`, opacity: level > 0 ? 0.9 : 0.24 }} />
        })}
      </div>
    </div>
  )
}

export function LiveWaveform({ online, enrolled, compact }: {
  online: boolean; enrolled?: boolean; compact: boolean
}) {
  const { copy } = useJarvisCopy()
  const { data, isError } = useQuery({
    queryKey: ["jarvis-audio-levels"],
    enabled: online,
    queryFn: async ({ signal }): Promise<AudioMeter | null> => {
      const response = await fetch("/api/jarvis/audio", { cache: "no-store", signal })
      if (response.status === 204) return null
      if (!response.ok) throw new Error("Audio monitor unavailable")
      return response.json()
    },
    refetchInterval: 200,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
    retry: false,
  })
  const frame = online && !isError ? data : null
  return (
    <Card size={compact ? "sm" : "default"} className="gap-2.5 ring-cyan-200/12">
      <CardHeader>
        <CardTitle className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <span className="flex items-center gap-2">
            <AudioLines className="size-4 text-cyan-300" aria-hidden="true" /> {copy.waveform}
          </span>
          {online && enrolled !== undefined && <Badge variant="outline">
            {copy.voiceprint} · {enrolled ? copy.enrolled : copy.notEnrolled}
          </Badge>}
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-2">
        <div className="grid min-w-0 grid-cols-2 gap-2 sm:gap-3">
          <Meter label={copy.inputLevels} levels={frame?.input} />
          <Meter label={copy.outputLevels} levels={frame?.output} output />
        </div>
        <p className="text-xs text-muted-foreground">
          {!online || frame === null ? copy.waveformOffline : frame && frame.verification !== "none" ?
            `${copy.lastVerification} · ${copy.verification[frame.verification]}` : compact ? "" : copy.levelNote}
        </p>
      </CardContent>
    </Card>
  )
}
