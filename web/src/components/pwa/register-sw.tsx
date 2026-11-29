"use client";

import { useEffect } from "react";
// Imported for its side effect: it must be listening for `beforeinstallprompt` as early as possible.
import "@/lib/pwa/install";

/** Registers the service worker in production builds only: in `next dev` it would serve stale code. */
export function RegisterServiceWorker() {
  useEffect(() => {
    if (process.env.NODE_ENV !== "production" || !("serviceWorker" in navigator)) return;
    // The build id in the address makes each deploy a new worker. A failure only means no offline page.
    navigator.serviceWorker
      .register(`/sw.js?v=${process.env.NEXT_PUBLIC_BUILD_ID}`, { scope: "/", updateViaCache: "none" })
      .catch((error) => console.warn("Service worker not registered", error));
  }, []);
  return null;
}
