"use client"

import { createContext, useContext, useEffect, useState, type ReactNode } from "react"

type Lang = "zh" | "en"
const Context = createContext<{ lang: Lang; setLang: (lang: Lang) => void }>({ lang: "zh", setLang: () => {} })

export function LanguageProvider({ children }: { children: ReactNode }) {
  const [lang, update] = useState<Lang>("zh")
  useEffect(() => { update(localStorage.getItem("jarvis-language") === "en" ? "en" : "zh") }, [])
  function setLang(value: Lang) { update(value); localStorage.setItem("jarvis-language", value) }
  return <Context.Provider value={{ lang, setLang }}>{children}</Context.Provider>
}
export function useLanguage() { return useContext(Context) }
