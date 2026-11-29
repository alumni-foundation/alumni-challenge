"use client";

import { Download, Share, SquarePlus } from "lucide-react";
import { useSyncExternalStore } from "react";
import { Button, Dialog } from "@/components/ui";
import { installSnapshot, subscribeInstall, type InstallMode } from "@/lib/pwa/install";

export const useInstallMode = () => useSyncExternalStore<InstallMode>(subscribeInstall, installSnapshot, () => "hidden");

/** The "Install app" line in the account menu. Draws nothing when installing is not possible or already done. */
export function InstallMenuItem({ mode, className, onSelect }: { mode: InstallMode; className: string; onSelect: (mode: InstallMode) => void }) {
  if (mode === "hidden") return null;
  return (
    <button role="menuitem" type="button" aria-haspopup={mode === "ios" ? "dialog" : undefined} onClick={() => onSelect(mode)} className={className}>
      <Download className="size-4" aria-hidden /> Install app
    </button>
  );
}

const STEPS = [
  { icon: Share, text: <>Tap <strong className="font-semibold">Share</strong> in your browser’s toolbar.</> },
  { icon: SquarePlus, text: <>Choose <strong className="font-semibold">Add to Home Screen</strong>.</> },
  { icon: Download, text: <>Tap <strong className="font-semibold">Add</strong>, then open Alumni Challenge from your Home Screen.</> },
];

/** iPhone and iPad have no install button to press, so this says where theirs is. */
export function IosInstallDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  return (
    <Dialog open={open} onClose={onClose} title="Install app" footer={<Button variant="dark" onClick={onClose}>Done</Button>}>
      <ol className="space-y-4 py-2">
        {STEPS.map(({ icon: Icon, text }, i) => (
          <li key={i} className="flex items-center gap-3 text-body">
            <span className="grid size-10 shrink-0 place-items-center rounded-full bg-sunken text-ink" aria-hidden>
              <Icon className="size-5" />
            </span>
            <span className="min-w-0">{text}</span>
          </li>
        ))}
      </ol>
    </Dialog>
  );
}
