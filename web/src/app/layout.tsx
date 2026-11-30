import type { ReactNode } from "react"
import { Providers } from "./providers"
import "./globals.css"

export default function Layout({ children }: { children: ReactNode }) {
  return <html lang="zh-CN" className="dark"><body><Providers>{children}</Providers></body></html>
}
