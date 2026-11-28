import type { ApiClient } from "@/lib/api-client";
import type {
  NotificationHistoryList,
  NotificationHistoryParams,
  NotificationStats,
  NotificationTemplateRead,
  NotificationTemplateUpdate,
  DurableNotificationRequest,
  DurableNotificationEvent,
  NotificationReviewDecision,
  NotificationRequestState,
} from "@/types/notification";

export const notificationsApi = {
  availability: (api: ApiClient) => api.get<{
    enabled: boolean; worker_seen: boolean | null; pending_requests: number | null;
    processing_requests: number | null; review_requests: number | null; oldest_pending_seconds: number | null;
    pending_transitions: number | null; review_transitions: number | null; legacy_pending: number | null;
  }>("/notifications/availability"),
  getHistory: (api: ApiClient, params?: NotificationHistoryParams) =>
    api.get<NotificationHistoryList>("/notifications", {
      page: params?.page,
      page_size: params?.page_size,
      status: params?.status,
      event_type: params?.event_type,
      date_from: params?.date_from,
      date_to: params?.date_to,
    }),

  getStats: (api: ApiClient, days: number = 30) =>
    api.get<NotificationStats>("/notifications/stats", { days }),

  createRequest: (api: ApiClient, data: DurableNotificationRequest) =>
    api.post<{ id: string; state: NotificationRequestState; created: boolean }>("/notifications/requests", data),

  listRequests: (api: ApiClient, before?: string) =>
    api.get<{ events: DurableNotificationEvent[]; has_more: boolean; next_before: string | null }>("/notifications/requests", { before }),

  reviewRequest: (api: ApiClient, id: string, action: "follow_up" | "resolve", decision?: NotificationReviewDecision) =>
    api.post<{ id: string; state: NotificationRequestState }>(`/notifications/requests/${id}/review`, { action, decision: decision ?? null }),

  listTransitions: (api: ApiClient, before?: string) =>
    api.get<{ events: { id: string; dossier_id: string; reason_code: string | null; created_at: string }[]; next_before: string | null }>("/notifications/transitions", { before }),

  reviewTransition: (api: ApiClient, id: string, action: "retry" | "dismiss") =>
    api.post<{ id: string; state: string }>(`/notifications/transitions/${id}/review`, { action }),

  getTemplates: (api: ApiClient) =>
    api.get<NotificationTemplateRead[]>("/notifications/templates"),

  updateTemplate: (
    api: ApiClient,
    eventType: string,
    data: NotificationTemplateUpdate,
  ) =>
    api.put<NotificationTemplateRead>(
      `/notifications/templates/${eventType}`,
      data,
    ),
};
