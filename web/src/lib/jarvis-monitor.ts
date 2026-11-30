import { z } from "zod"

const taskState = z.enum([
  "pending", "approved", "running", "paused", "needs_review", "failed", "completed", "interrupted", "unknown",
])
const phase = z.enum([
  "approval", "workspace", "implementation", "checks", "review", "review_failed",
  "merge", "delivered", "paused", "failed", "publishing", "published", "publish_review", "unknown",
])
const release = z.enum(["unconfigured", "prepared", "running", "unknown", "published_unverified", "published"])
const role = z.enum(["frontend", "backend", "implementation", "deployment"])
const iso = z.iso.datetime({ offset: true })
const sqliteDate = z.string().regex(/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/)
const id = z.number().int().positive()
const ms = z.number().int().min(0).max(300_000).optional()

export const audioMeterSchema = z.object({
  input: z.array(z.number().int().min(0).max(20)).max(24),
  output: z.array(z.number().int().min(0).max(20)).max(24),
  verification: z.enum(["none", "matched", "unmatched", "unverified"]),
})
export type AudioMeter = z.infer<typeof audioMeterSchema>

export const roundSchema = z.object({
  id: z.string().regex(/^[a-f0-9]{32}$/),
  at: iso,
  route: z.enum(["desktop", "mobile_connected", "mobile_offline"]),
  input: z.enum(["voice", "text"]),
  evidence: z.enum(["device", "loopback", "simulated", "unverified"]),
  events: z.array(z.tuple([
    z.enum(["speech_end_estimated", "capture_end", "semantic", "pause_limit", "capture_limit", "no_voice",
      "asr_done", "asr_no_text", "asr_error", "wake_unmatched", "input_rejected", "speaker_matched",
      "speaker_unmatched", "speaker_unverified", "dispatch", "route_chat", "route_desktop", "route_origin",
      "route_project", "route_memory", "model_request", "model_first_text", "model_done", "model_error",
      "tool_begin", "tool_end", "tool_timeout", "permission_denied", "tts_submit", "first_audio",
      "playback_started", "stop_submitted"]),
    z.number().int().nonnegative(),
  ])).max(48).optional(),
  timings: z.object({
    tail_ms: ms,
    asr_ms: ms,
    model_ms: ms,
    tts_ms: ms,
    server_audio_ms: ms,
    reply_ms: ms,
    ack_ms: ms,
    interrupt_ms: ms,
    stop_submit_ms: ms,
  }),
})

export const snapshotSchema = z.object({
  version: z.literal(1),
  at: iso,
  mic: z.enum(["off", "preparing", "standby", "listening", "recording", "transcribing", "error"]),
  activity: z.enum(["idle", "answering", "synthesizing", "playing", "interrupting", "operating"]),
  clone: z.enum(["off", "preparing", "ready", "error"]),
  voiceprintEnrolled: z.boolean().optional(),
  mobileServing: z.boolean(),
  mobileSessions: z.number().int().nonnegative(),
  tasks: z.array(z.object({
    id,
    state: taskState,
    phase,
    release: release.nullable(),
    steps: z.array(z.object({
      id, role, attempt: z.number().int().nonnegative(), state: taskState,
      started: sqliteDate, finished: sqliteDate.nullable(),
    })).max(12),
    events: z.array(z.object({ id, phase, at: sqliteDate })).max(12),
  })).max(10).nullable(),
  rounds: z.array(roundSchema).max(120),
  desktopReceipts: z.array(z.object({
    id, app: z.string().max(80),
    action: z.enum(["open", "open_login", "open_installed", "feedback"]),
    entry: z.enum(["text", "local_voice", "duplex"]),
    stage: z.enum(["recognized", "requested", "window", "foreground", "no_dispatch", "unknown"]),
    result: z.enum(["unverified", "starting", "confirmed", "login_confirmed", "login_unverified",
      "ambiguous", "not_found", "cancelled", "busy", "timeout", "permission_denied", "failed", "reported"]),
    feedback: z.union([z.literal(0), z.literal(1)]),
    at: iso,
  })).max(10).nullable().optional(),
})

export type VoiceRound = z.infer<typeof roundSchema>
export type Snapshot = z.infer<typeof snapshotSchema>
export type MonitorStatus = {
  health: "online" | "stale" | "missing" | "error"
  snapshot: Snapshot | null
  acceptance: VoiceRound[]
  acceptanceError: boolean
}
