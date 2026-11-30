// 双重限制。启动命令绑定回环网卡，路由独立校验本机模式和目标地址。
export const JARVIS_ORIGIN = "http://127.0.0.1:13107"

export function isLocalJarvis(headers: Pick<Headers, "get">) {
  const origin = headers.get("origin")
  const site = headers.get("sec-fetch-site")
  return process.env.JARVIS_MONITOR_LOCAL === "1"
    && headers.get("host") === "127.0.0.1:13107"
    && (origin === null || origin === JARVIS_ORIGIN)
    && (site === null || site === "none" || site === "same-origin")
}
