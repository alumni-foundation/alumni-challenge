import { UserRound } from "lucide-react";
import { Avatar } from "@/components/ui";
import type { Conversation } from "@/lib/api/types";
import { DELETED_ACCOUNT } from "@/lib/messaging/format";

/** What to say aloud for an account the API returns with no name (a suspended one, for instance). */
export const UNNAMED = "Account with no name";

/** The other person's photo, or a plain grey avatar when the account is deleted or has no name. */
export function PersonAvatar({ conversation, size }: { conversation: Conversation; size: number }) {
  const { other_full_name: name, other_avatar_url: src, other_user_id: id } = conversation;
  if (!name || name === DELETED_ACCOUNT) {
    return (
      <span aria-hidden className="inline-flex shrink-0 items-center justify-center rounded-full bg-sunken text-muted ring-2 ring-surface" style={{ width: size, height: size }}>
        <UserRound className="size-1/2" />
      </span>
    );
  }
  return <Avatar name={name} id={id} size={size} src={src} />;
}
