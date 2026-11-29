/**
 * "Install app". Chrome, Edge and Android browsers announce that the site can be installed with
 * `beforeinstallprompt`; we keep that event and use it only when the person asks. iPhone and iPad
 * have no such event, so there we explain the Share menu. Nothing pops up by itself.
 */
export type InstallMode = "prompt" | "ios" | "hidden";

type PromptEvent = Event & { prompt: () => Promise<unknown>; userChoice: Promise<unknown> };

export type InstallFacts = {
  /** Running as an installed app already. */
  standalone: boolean;
  /** The browser has offered installation and we are holding the offer. */
  canPrompt: boolean;
  userAgent: string;
  maxTouchPoints: number;
};

/** The one place the browser's name has to be read: iOS offers nothing to feature-detect. */
export const isIos = (userAgent: string, maxTouchPoints: number) =>
  /iPhone|iPad|iPod/.test(userAgent) || (/Macintosh/.test(userAgent) && maxTouchPoints > 1); // iPadOS calls itself a Mac

export function installMode(f: InstallFacts): InstallMode {
  if (f.standalone) return "hidden";
  if (f.canPrompt) return "prompt";
  return isIos(f.userAgent, f.maxTouchPoints) ? "ios" : "hidden";
}

export const isStandalone = () =>
  window.matchMedia("(display-mode: standalone)").matches || (navigator as Navigator & { standalone?: boolean }).standalone === true;

let offer: PromptEvent | null = null;
let installed = false;
const listeners = new Set<() => void>();
const changed = () => listeners.forEach((listener) => listener());

// Attached when the module loads, not in an effect: the event can fire before React has started.
if (typeof window !== "undefined") {
  window.addEventListener("beforeinstallprompt", (event) => {
    event.preventDefault(); // no banner of the browser's own
    offer = event as PromptEvent;
    installed = false;
    changed();
  });
  window.addEventListener("appinstalled", () => {
    offer = null;
    installed = true;
    changed();
  });
}

export function subscribeInstall(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export const installSnapshot = (): InstallMode =>
  installMode({ standalone: installed || isStandalone(), canPrompt: offer !== null, userAgent: navigator.userAgent, maxTouchPoints: navigator.maxTouchPoints });

/** Opens the browser's own install dialog. An offer can be used only once. */
export async function promptInstall() {
  const current = offer;
  if (!current) return;
  offer = null;
  try {
    await current.prompt();
    await current.userChoice;
  } finally {
    changed();
  }
}
