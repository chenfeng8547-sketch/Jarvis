"use client"

import { useQuery } from "@tanstack/react-query"
import {
  Activity, AppWindow, AudioLines, ChartNoAxesColumn, ChevronDown, ClipboardList, LayoutDashboard,
  Languages, Mic, Minus, RefreshCw, Smartphone, Square, type LucideIcon,
} from "lucide-react"
import { useEffect, useState } from "react"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import type { MonitorStatus, Snapshot, VoiceRound } from "@/lib/jarvis-monitor"
import { useJarvisCopy } from "./copy"
import { LiveWaveform } from "./waveform"

const routes = ["desktop", "mobile_connected", "mobile_offline"] as const
const voiceEvents: Record<string, [string, string]> = {
  speech_end_estimated: ["估算说话结束", "Estimated speech end"],
  capture_end: ["收音结束", "Capture ended"], asr_done: ["识别完成", "Transcription ready"],
  asr_no_text: ["识别没有文字", "No transcript"], asr_error: ["识别失败", "ASR failed"],
  dispatch: ["触发回复", "Reply dispatched"], model_request: ["请求模型", "Model requested"],
  model_first_text: ["模型首字", "First model text"], model_done: ["文字生成结束", "Text completed"],
  tool_begin: ["工具开始", "Tool started"], tool_end: ["工具结束", "Tool ended"],
  tool_timeout: ["工具超时", "Tool timed out"], permission_denied: ["权限不足", "Permission denied"],
  tts_submit: ["开始合成", "Synthesis submitted"], first_audio: ["首段音频到达", "First audio received"],
  playback_started: ["设备开始播放", "Playback clock started"], stop_submitted: ["提交停播", "Stop submitted"],
}
const chartStages = ["tail_ms", "asr_ms", "model_ms", "tts_ms"] as const
const nav = [
  { label: "overview", anchor: "#overview", icon: LayoutDashboard },
  { label: "tasks", anchor: "#tasks", icon: ClipboardList },
  { label: "acceptance", anchor: "#voice-acceptance", icon: ChartNoAxesColumn },
] as const

function dateTime(at: string, locale: string) {
  const timestamp = new Date(at.includes("T") ? at : at.replace(" ", "T") + "Z")
  return new Intl.DateTimeFormat(locale, {
    month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
  }).format(timestamp)
}

function duration(ms: number, seconds: string) {
  return ms < 1000 ? ms + " ms" : (ms / 1000).toFixed(2) + " " + seconds
}

function stats(rounds: VoiceRound[], key: keyof VoiceRound["timings"], seconds: string) {
  const values = rounds.flatMap(round => round.timings[key] ?? []).sort((a, b) => a - b)
  if (!values.length) return null
  const mid = Math.floor(values.length / 2)
  const median = values.length % 2 ? values[mid] : (values[mid - 1] + values[mid]) / 2
  return {
    count: values.length,
    median: duration(Math.round(median), seconds),
    p95: values.length >= 20 ? duration(values[Math.ceil(values.length * 0.95) - 1], seconds) : null,
  }
}

function StatCard({ title, value, detail, icon: Icon, tone }: {
  title: string; value: string; detail?: string; icon: LucideIcon; tone?: "active" | "error"
}) {
  return (
    <Card size="sm" className="gap-0 rounded-xl bg-linear-to-br from-cyan-950/45 to-card ring-cyan-200/12">
      <CardContent className="min-w-0">
        <div className="flex items-center justify-between gap-2">
          <p className="text-xs text-muted-foreground">{title}</p>
          <Icon className="size-4 shrink-0 text-cyan-300/85" aria-hidden="true" />
        </div>
        <p className={`mt-2 text-lg font-semibold leading-tight ${tone === "error" ? "text-rose-300" :
          tone === "active" ? "text-cyan-200" : ""}`}>{value}</p>
        {detail && <p className="mt-1.5 text-xs text-muted-foreground">{detail}</p>}
      </CardContent>
    </Card>
  )
}

function SectionLinks({ mobile = false }: { mobile?: boolean }) {
  const { copy } = useJarvisCopy()
  return (
    <nav aria-label={copy.navigation} className={mobile ? "flex flex-wrap gap-1" : "flex flex-col gap-1.5"}>
      {nav.map(({ label, anchor, icon: Icon }) => (
        <a key={anchor} href={anchor} className="flex items-center gap-2.5 rounded-lg px-3 py-2 text-sm
          text-muted-foreground hover:bg-cyan-300/10 hover:text-cyan-100 focus-visible:ring-2 focus-visible:ring-cyan-300">
          <Icon className="size-4 text-cyan-300/85" aria-hidden="true" />
          {copy[label]}
        </a>
      ))}
    </nav>
  )
}

function LatencyBreakdown({ rounds, route, onChange }: {
  rounds: VoiceRound[]; route: VoiceRound["route"]; onChange: (route: VoiceRound["route"]) => void
}) {
  const { copy, locale, lang } = useJarvisCopy()
  const latest = rounds.find(round => round.route === route &&
    (round.events?.some(([event]) => event === "dispatch") || round.timings.reply_ms !== undefined))
    ?? rounds.find(round => round.route === route)
  const measures = chartStages.flatMap(key => {
    const ms = latest?.timings[key]
    return ms === undefined ? [] : [{ key, label: copy.stages[key], ms }]
  })
  const peak = Math.max(1, ...measures.map(item => item.ms))
  const flags = latest ? [copy.evidence[latest.evidence], copy[latest.input], dateTime(latest.at, locale)] : []
  return (
    <Card className="min-w-0 ring-cyan-200/12">
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <ChartNoAxesColumn className="size-4 text-cyan-300" aria-hidden="true" />
          {copy.durations}
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-4">
        <div role="group" aria-label={copy.route} className="flex flex-wrap gap-1.5">
          {routes.map(key => (
            <Button key={key} aria-pressed={route === key} size="sm" variant="ghost" onClick={() => onChange(key)}
              className={route === key ? "border-cyan-400/30 bg-cyan-400/12 text-cyan-100" : "text-muted-foreground"}>
              {copy.routes[key]}
            </Button>
          ))}
        </div>
        <div className="min-h-35 rounded-lg border border-border bg-background/30 p-3 sm:p-4">
          {latest ? (
            <>
              <div className="mb-3 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
                <span>{flags.join(" · ")}</span>
                {latest.timings.reply_ms !== undefined && <span className="font-medium text-cyan-200">
                  {copy.firstAudio} {duration(latest.timings.reply_ms, copy.seconds)}
                </span>}
              </div>
              {measures.length ? (
                <dl aria-label={copy.breakdown} className="space-y-3">
                  {measures.map(({ key, label, ms }) => (
                    <div key={key} className="grid grid-cols-[5em_minmax(0,1fr)] items-center gap-2 text-xs sm:text-sm">
                      <dt className="text-muted-foreground">{label}</dt>
                      <dd className="grid grid-cols-[minmax(0,1fr)_4.5em] items-center gap-2 text-right tabular-nums">
                        <span aria-hidden="true" className="h-2 overflow-hidden rounded-full bg-cyan-100/8">
                          <span className={`block h-full rounded-full ${ms === peak ? "bg-cyan-300" : "bg-cyan-600"}`}
                            style={{ width: `${ms / peak * 100}%` }} />
                        </span>
                        <span>{duration(ms, copy.seconds)}</span>
                      </dd>
                    </div>
                  ))}
                </dl>
              ) : <p className="my-6 text-sm text-muted-foreground">{copy.noStages}</p>}
              {!!latest.events?.length && (
                <ol aria-label={lang === "en" ? "Voice events" : "语音事件时间线"}
                  className="mt-4 space-y-1.5 border-t border-border pt-3 text-xs tabular-nums">
                  {latest.events.filter(([name]) => voiceEvents[name]).map(([name, stamp], index) => {
                    const origin = latest.events?.find(([event]) => event === "speech_end_estimated")?.[1]
                      ?? latest.events![0][1]
                    return <li key={index} className="flex justify-between gap-3">
                      <span>{voiceEvents[name][lang === "en" ? 1 : 0]}</span>
                      <span>{duration(stamp - origin, copy.seconds)}</span>
                    </li>
                  })}
                </ol>
              )}
            </>
          ) : (
            <div className="flex min-h-26 items-center justify-center gap-2 text-center text-sm text-muted-foreground">
              <Activity className="size-4 shrink-0 text-cyan-400" aria-hidden="true" />
              {route === "mobile_offline" ? copy.noOffline : copy.noTiming}
            </div>
          )}
        </div>
      </CardContent>
    </Card>
  )
}

function DesktopReceipts({ receipts }: { receipts: Snapshot["desktopReceipts"] }) {
  const { copy } = useJarvisCopy()
  if (!receipts?.length) return null
  return (
    <details className="mt-4 border-t border-border pt-3">
      <summary className="cursor-pointer text-sm font-medium">{copy.desktopReceipts}</summary>
      <ul className="mt-2 divide-y divide-border text-sm">
        {receipts.map(row => (
          <li key={row.id} className="flex flex-wrap items-baseline gap-x-2 py-2">
            <strong>#{row.id} {row.app === "其他应用" ? copy.otherApp : row.app}</strong>
            <span>{copy.desktopAction[row.action]}</span>
            <span>{copy.desktopStage[row.stage]} · {copy.desktopResult[row.result]}</span>
            {row.feedback === 1 && <Badge variant="outline">{copy.desktopFeedback}</Badge>}
            <time dateTime={row.at} className="text-xs text-muted-foreground">
              {copy.desktopEntry[row.entry]} · {new Date(row.at).toLocaleString()}
            </time>
          </li>
        ))}
      </ul>
    </details>
  )
}

function TaskTimeline({ tasks }: { tasks: Snapshot["tasks"] | undefined }) {
  const { copy, locale } = useJarvisCopy()
  if (!tasks?.length) {
    return <p className="text-sm text-muted-foreground">{tasks === null ? copy.taskUnreadable :
      tasks === undefined ? copy.taskWaiting : copy.noTasks}</p>
  }
  return (
    <div className="divide-y divide-border">
      {tasks.map(task => (
        <details key={task.id} className="py-3 first:pt-0 last:pb-0">
          <summary className="cursor-pointer rounded-lg bg-background/35 px-2.5 py-2
            hover:bg-cyan-950/55 focus-visible:outline-2 focus-visible:outline-cyan-300">
            <span className="ml-2 font-medium">{copy.task} #{task.id}</span>
            <Badge variant={task.state === "failed" || task.state === "needs_review" ? "destructive" : "secondary"} className="ml-3">
              {copy.states[task.state]}
            </Badge>
            <span className="ml-3 text-muted-foreground">{task.state === "approved" && task.phase === "approval"
              ? copy.waitingToStart : copy.phases[task.phase]}</span>
            {task.release && <Badge variant="outline" className="ml-2">{copy.releases[task.release]}</Badge>}
          </summary>
          <div className="mt-3 grid gap-4 pl-5 sm:grid-cols-2 xl:grid-cols-1 2xl:grid-cols-2">
            <div>
              <h3 className="mb-2 text-xs font-medium text-muted-foreground">{copy.steps}</h3>
              {task.steps.length > 0 ? (
                <ul className="space-y-2">
                  {task.steps.map(step => (
                    <li key={step.id} className="flex flex-wrap items-center gap-x-2 text-sm">
                      {copy.roles[step.role]} · {copy.attempt(step.attempt + 1)}
                      <Badge variant="outline">{copy.states[step.state]}</Badge>
                      <time className="text-xs text-muted-foreground">{dateTime(step.finished ?? step.started, locale)}</time>
                    </li>
                  ))}
                </ul>
              ) : <p className="text-sm text-muted-foreground">{copy.noSteps}</p>}
            </div>
            <div>
              <h3 className="mb-2 text-xs font-medium text-muted-foreground">{copy.timeline}</h3>
              {task.events.length > 0 ? (
                <ol className="space-y-2 border-l border-border pl-3 text-sm">
                  {task.events.map(event => (
                    <li key={event.id}>
                      <time className="mr-2 text-xs tabular-nums text-muted-foreground">{dateTime(event.at, locale)}</time>
                      <span>{copy.phases[event.phase]}</span>
                    </li>
                  ))}
                </ol>
              ) : <p className="text-sm text-muted-foreground">{copy.noEvents}</p>}
            </div>
          </div>
        </details>
      ))}
    </div>
  )
}

function VoiceCard({ label, rounds, route }: {
  label: string; rounds: VoiceRound[]; route: VoiceRound["route"]
}) {
  const { copy, locale } = useJarvisCopy()
  const stages = Object.keys(copy.stages) as (keyof typeof copy.stages)[]
  const deviceVoice = rounds.filter(round => round.evidence === "device" && round.input === "voice")
  const first = stats(deviceVoice, "reply_ms", copy.seconds)
  const interrupt = stats(deviceVoice, "interrupt_ms", copy.seconds)
  const latest = rounds[0]
  const slowest = latest && chartStages.filter(key => latest.timings[key] !== undefined)
    .sort((a, b) => (latest.timings[b] ?? 0) - (latest.timings[a] ?? 0))[0]
  return (
    <Card className="min-w-0 ring-cyan-200/12">
      <CardHeader>
        <CardTitle className="flex items-center justify-between gap-2">
          {label}
          <Badge variant={deviceVoice.length ? "secondary" : "outline"}>
            {deviceVoice.length ? `${deviceVoice.length} ${copy.realRounds}` : copy.devicePending}
          </Badge>
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="grid grid-cols-2 gap-3">
          {([[copy.replyAudio, first], [copy.interrupt, interrupt]] as const).map(([name, values]) => (
            <div key={name} className="rounded-md bg-muted/50 p-3">
              <p className="text-xs text-muted-foreground">{name}</p>
              <p className="mt-1 font-semibold tabular-nums">{values?.median ?? copy.pending}</p>
              {values && <p className="mt-1 text-xs text-muted-foreground">
                {copy.median} · {values.count} {copy.rounds}{values.p95 && " · P95 " + values.p95}
              </p>}
            </div>
          ))}
        </div>
        {!latest ? <p className="text-sm text-muted-foreground">{route === "mobile_offline"
          ? copy.noOffline : copy.noTiming}</p> : (
          <>
            <p className="text-xs text-muted-foreground">
              {copy.recentRecord} {dateTime(latest.at, locale)}
              {slowest && ` · ${copy.longest} · ${copy.stages[slowest]}`}
            </p>
            <div className="divide-y divide-border">
              {rounds.slice(0, 10).map(round => (
                <details key={round.id} className="py-2">
                  <summary className="cursor-pointer rounded-sm focus-visible:outline-2 focus-visible:outline-cyan-300">
                    <span className="ml-1 tabular-nums">{dateTime(round.at, locale)}</span>
                    <Badge variant="outline" className="ml-2">{copy.evidence[round.evidence]}</Badge>
                    <span className="ml-2 text-xs text-muted-foreground">{copy[round.input]}</span>
                  </summary>
                  <dl className="mt-2 space-y-1.5 pl-4 text-sm">
                    {stages.flatMap(stage => {
                      const value = round.timings[stage]
                      return value === undefined ? [] : [
                        <div key={stage} className="flex justify-between gap-2">
                          <dt className="text-muted-foreground">{copy.stages[stage]}</dt>
                          <dd className="shrink-0 tabular-nums">{duration(value, copy.seconds)}</dd>
                        </div>,
                      ]
                    })}
                  </dl>
                </details>
              ))}
            </div>
          </>
        )}
      </CardContent>
    </Card>
  )
}

export function JarvisDashboard({ initialCompact = false }: { initialCompact?: boolean }) {
  const { copy, lang, setLang, locale } = useJarvisCopy()
  const [compact, setCompact] = useState(initialCompact)
  const [route, setRoute] = useState<VoiceRound["route"]>("desktop")
  useEffect(() => {
    document.title = copy.title
  }, [copy.title])
  const query = useQuery({
    queryKey: ["jarvis-monitor"],
    queryFn: async ({ signal }): Promise<MonitorStatus> => {
      const response = await fetch("/api/jarvis/status", { cache: "no-store", signal })
      if (!response.ok) throw new Error("无法读取本机监控接口")
      return response.json()
    },
    staleTime: 0,
    refetchInterval: 2000,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
    retry: false,
  })
  const data = query.data
  const snapshot = data?.snapshot
  const health = query.isError ? "error" : data?.health
  const live = health === "online" ? snapshot : null
  const currentTask = snapshot?.tasks?.[0]
  const rounds = [...(snapshot?.rounds ?? []), ...(data?.acceptance ?? [])]
    .filter((round, index, all) => all.findIndex(item => item.id === round.id) === index)
    .sort((a, b) => Date.parse(b.at) - Date.parse(a.at))
  const lastReply = rounds.find(round => round.input === "voice" && round.timings.reply_ms !== undefined)
  const lastReplyMs = lastReply?.timings.reply_ms

  function openCompactWindow() {
    const popup = window.open("/jarvis?view=compact", "_blank", "popup,width=448,height=520")
    if (popup) {
      popup.opener = null
      popup.focus()
    } else {
      setCompact(true)
    }
  }

  return (
    <div lang={locale} className="dark min-h-svh bg-[#0b111b] text-foreground
      [--background:#0b111b] [--card:#121d2c] [--muted:#192638] [--muted-foreground:#a8b8cc] [--border:#26374b]">
      <div className={compact ? "mx-auto max-w-lg" : "mx-auto flex max-w-420"}>
        {!compact && <aside className="sticky top-0 hidden h-svh w-49 shrink-0 border-r border-border bg-[#0d1724] px-3 py-5 lg:block">
          <div className="mb-7 flex items-center gap-2.5 px-2 text-sm font-semibold">
            <span className="rounded-lg bg-cyan-400/14 p-2 text-cyan-200">
              <Activity className="size-4" aria-hidden="true" />
            </span>
            Jarvis
          </div>
          <SectionLinks />
        </aside>}
        <main className="min-w-0 flex-1">
          <header className="sticky top-0 z-10 border-b border-border bg-[#0d1724]/95 backdrop-blur">
            <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-3 sm:px-6">
              <h1 className="flex items-center gap-2 text-lg font-semibold tracking-tight sm:text-xl">
                <Activity className="size-4 text-cyan-300" aria-hidden="true" />
                {copy.title}
              </h1>
              <div className="flex items-center gap-1.5">
                <Button variant="outline" aria-label={lang === "zh" ? "Switch to English" : "切换到中文"}
                  title={lang === "zh" ? "Switch to English" : "切换到中文"}
                  onClick={() => setLang(lang === "zh" ? "en" : "zh")}>
                  <Languages aria-hidden="true" /><span>{lang === "zh" ? "EN" : "中文"}</span>
                </Button>
                <Button variant="ghost" size="icon" aria-label={copy.refresh} title={copy.refresh}
                  disabled={query.isFetching} onClick={() => void query.refetch()}>
                  <RefreshCw aria-hidden="true" />
                </Button>
                {!initialCompact && !compact && (
                  <Button variant="outline" aria-label={copy.openPopup} title={copy.openPopup} onClick={openCompactWindow}>
                    <AppWindow aria-hidden="true" /><span>{copy.popup}</span>
                  </Button>
                )}
                <Button variant={compact ? "outline" : "ghost"} size={compact ? "default" : "icon"}
                  aria-label={compact ? copy.expandPanel : copy.collapse} title={compact ? copy.expandPanel : copy.collapse}
                  aria-expanded={!compact} onClick={() => setCompact(value => !value)}>
                  {compact ? <Square aria-hidden="true" /> : <Minus aria-hidden="true" />}
                  {compact && <span>{copy.expand}</span>}
                </Button>
              </div>
            </div>
            {!compact && <div className="px-3 pb-2 sm:px-5 lg:hidden"><SectionLinks mobile /></div>}
          </header>
          <div className="flex flex-col gap-5 px-4 py-4 sm:gap-6 sm:px-6 sm:py-5">
            <section id="overview" aria-label={copy.status}
              className={`grid scroll-mt-32 grid-cols-2 gap-2.5 sm:gap-3 ${compact ? "" : "md:grid-cols-4"}`}>
              <StatCard title={copy.assistant} value={health ? copy.health[health] : copy.connecting} icon={Activity}
                detail={snapshot ? copy.updated + " " + dateTime(snapshot.at, locale) : undefined}
                tone={health === "online" ? "active" : health === "stale" || health === "error" ? "error" : undefined} />
              <StatCard title={copy.microphone} value={live ? copy.mic[live.mic] : "—"} icon={Mic}
                detail={live ? copy.activity[live.activity] : undefined}
                tone={live?.mic === "error" ? "error" : live && live.mic !== "off" ? "active" : undefined} />
              <StatCard title={copy.cloneVoice} value={live ? copy.clone[live.clone] : "—"} icon={AudioLines}
                tone={live?.clone === "error" ? "error" : live?.clone === "ready" ? "active" : undefined} />
              <StatCard title={copy.mobile} value={!live ? "—" : live.mobileSessions > 0 ? copy.connected :
                live.mobileServing ? copy.waiting : copy.serverOff} icon={Smartphone}
                detail={live?.mobileSessions ? `${live.mobileSessions} ${copy.paired}` : undefined}
                tone={live?.mobileSessions ? "active" : undefined} />
            </section>
            <LiveWaveform online={!!live} enrolled={live?.voiceprintEnrolled} compact={compact} />
            {compact ? (
              <Card size="sm" className="ring-cyan-200/12">
                <CardContent>
                  <dl className="divide-y divide-border">
                    <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1 pb-2.5">
                      <dt className="text-muted-foreground">{copy.tasks}{snapshot && !live ? " · " + copy.lastRecord : ""}</dt>
                      <dd>{currentTask ? `#${currentTask.id} · ${copy.states[currentTask.state]}` :
                        snapshot?.tasks === null ? copy.taskUnreadable : snapshot ? copy.noTasks : copy.waitingConnection}</dd>
                    </div>
                    <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1 pt-2.5">
                      <dt className="text-muted-foreground">{copy.latestAudio}</dt>
                      <dd className="tabular-nums">{lastReply && lastReplyMs !== undefined ?
                        `${duration(lastReplyMs, copy.seconds)} · ${copy.evidence[lastReply.evidence]}` : copy.pending}</dd>
                    </div>
                  </dl>
                </CardContent>
              </Card>
            ) : (
              <>
                <div className="grid items-start gap-4 xl:grid-cols-[minmax(0,1.25fr)_minmax(0,1fr)]">
                  <LatencyBreakdown rounds={rounds} route={route} onChange={setRoute} />
                  <section id="tasks" aria-labelledby="task-heading" className="min-w-0 scroll-mt-32">
                    <Card className="ring-cyan-200/12">
                      <CardHeader>
                        <CardTitle id="task-heading" className="flex items-center gap-2">
                          <ClipboardList className="size-4 text-cyan-300" aria-hidden="true" />
                          {copy.tasks}{snapshot && !live ? " · " + copy.lastRecord : ""}
                        </CardTitle>
                      </CardHeader>
                      <CardContent>
                        <TaskTimeline tasks={snapshot?.tasks} />
                        <DesktopReceipts receipts={snapshot?.desktopReceipts} />
                      </CardContent>
                    </Card>
                  </section>
                </div>
                <section id="voice-acceptance" aria-labelledby="voice-heading" className="scroll-mt-32 space-y-3">
                  <h2 id="voice-heading" className="flex items-center gap-2 text-base font-semibold">
                    <ChevronDown className="size-4 text-cyan-300" aria-hidden="true" />
                    {copy.acceptance}
                  </h2>
                  <p className="text-sm text-muted-foreground">{copy.timingNote}</p>
                  {data?.acceptanceError && <p role="status" className="text-sm text-destructive">{copy.acceptanceError}</p>}
                  <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
                    {routes.map(key => (
                      <VoiceCard key={key} label={copy.routes[key]} route={key} rounds={rounds.filter(round => round.route === key)} />
                    ))}
                  </div>
                </section>
              </>
            )}
          </div>
        </main>
      </div>
    </div>
  )
}
