"use client";

import { createContext, useContext } from "react";

export type AppLang = "en" | "zh";

export function resolveAppLang(
  bricks?: { app?: { language?: string | null } } | null
): AppLang {
  const raw = String(bricks?.app?.language || "en")
    .trim()
    .toLowerCase();
  return raw.startsWith("zh") ? "zh" : "en";
}

export function tr(lang: AppLang, en: string, zh: string): string {
  return lang === "zh" ? zh : en;
}

export const LangContext = createContext<AppLang>("en");

export function useAppLang(): AppLang {
  return useContext(LangContext);
}
