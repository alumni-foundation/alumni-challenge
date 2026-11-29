"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Alert, ErrorState, Skeleton } from "@/components/ui";
import { Switch } from "@/components/ui/controls";
import { api } from "@/lib/api/client";
import { useMe } from "@/lib/api/hooks";
import { friendlyError } from "@/lib/api/messages";
import { disablePush, enablePush, readPushState, type PushConfig, type PushState } from "@/lib/pwa/push";

const EXPLAIN: Partial<Record<PushState, string>> = {
  unavailable: "Notifications aren’t available yet.",
  "ios-install": "On iPhone and iPad, notifications work after you add Alumni Challenge to your Home Screen: tap Share, then Add to Home Screen. Open it from there and turn this on.",
  unsupported: "This browser can’t show notifications.",
  blocked: "Your browser is blocking notifications from this site. To allow them, open the site settings from the icon beside the address (or your phone’s notification settings for the app), set Notifications to Allow, then reload this page.",
};

/** The Notifications switch in Settings. The browser's permission question appears only when it is turned on. */
export function NotificationsSetting() {
  const me = useMe();
  const userId = me.data?.id;
  const qc = useQueryClient();
  const config = useQuery({ queryKey: ["push-config"], queryFn: () => api<PushConfig>("push/config") });
  const enabled = config.data?.enabled;
  const key = ["push-state", userId, enabled];
  // Read from the browser every time the page opens: the person may have changed its settings.
  const state = useQuery({ queryKey: key, enabled: userId !== undefined && enabled !== undefined, queryFn: () => readPushState(userId!, enabled!), staleTime: 0, gcTime: 0 });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (config.isError || state.isError) return <ErrorState onRetry={() => void (config.isError ? config.refetch() : state.refetch())} />;
  const current = state.data;
  if (current === undefined) return <Skeleton className="h-12" />;

  async function change(on: boolean) {
    if (busy || !userId) return;
    setBusy(true);
    setError(null);
    try {
      let next: PushState = "off";
      if (on) next = await enablePush(userId, config.data!.public_key!);
      else await disablePush();
      qc.setQueryData(key, next);
    } catch (e) {
      setError(on ? `We couldn’t turn notifications on. ${friendlyError(e)}` : friendlyError(e));
      await state.refetch();
    } finally {
      setBusy(false);
    }
  }

  const switchable = current === "on" || current === "off";
  return (
    <div className="space-y-3">
      <Switch
        label="New messages"
        hint="Shows who wrote, never what they wrote. This device only."
        checked={current === "on"}
        disabled={!switchable || busy}
        onChange={(on) => void change(on)}
      />
      {EXPLAIN[current] && <Alert tone={current === "blocked" ? "warn" : "info"}>{EXPLAIN[current]}</Alert>}
      {error && <Alert>{error}</Alert>}
    </div>
  );
}
