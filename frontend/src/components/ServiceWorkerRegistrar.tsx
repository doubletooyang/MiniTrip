"use client";

import { useEffect } from "react";

export default function ServiceWorkerRegistrar() {
  useEffect(() => {
    if (typeof window !== "undefined" && "serviceWorker" in navigator) {
      const basePath = (process.env.NEXT_PUBLIC_BASE_PATH || "").replace(/\/$/, "");
      navigator.serviceWorker.register(`${basePath}/sw.js`).catch(() => {
        // Ignore registration errors in restricted browser sandboxes
      });
    }
  }, []);
  return null;
}
