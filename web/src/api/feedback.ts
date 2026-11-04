import { api } from "./http";
import type { Rating } from "./types";

export const sendFeedback = (messageId: string, rating: Rating, comment?: string) =>
  api<{ message_id: string; rating: Rating; comment: string | null }>(
    `/messages/${messageId}/feedback`,
    { method: "POST", body: { rating, comment: comment || null } },
  );
