import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useApiClient } from "@/hooks/use-auth";
import { inTenant } from "../lib/tenant-query";
import { notificationsApi } from "@/lib/api/notifications";
import type {
  NotificationHistoryParams,
  NotificationTemplateUpdate,
  DurableNotificationRequest,
} from "@/types/notification";

// ---------------------------------------------------------------------------
// Queries
// ---------------------------------------------------------------------------

export function useNotificationHistory(params?: NotificationHistoryParams) {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["notifications", params, tenant] as const,
    queryFn: () => inTenant(api, tenant, () => notificationsApi.getHistory(api, params)),
    enabled: !!tenant,
  });
}

export function useCreateNotificationRequest() {
  const api = useApiClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (data: DurableNotificationRequest) => notificationsApi.createRequest(api, data),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["notification-requests"] }),
  });
}

export function useNotificationStats(days: number = 30) {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["notifications", "stats", days, tenant] as const,
    queryFn: () => inTenant(api, tenant, () => notificationsApi.getStats(api, days)),
    enabled: !!tenant,
  });
}

export function useNotificationTemplates() {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["notifications", "templates", tenant] as const,
    queryFn: () => inTenant(api, tenant, () => notificationsApi.getTemplates(api)),
    enabled: !!tenant,
  });
}

// ---------------------------------------------------------------------------
// Mutations
// ---------------------------------------------------------------------------

export function useUpdateTemplate() {
  const api = useApiClient();
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({
      eventType,
      data,
    }: {
      eventType: string;
      data: NotificationTemplateUpdate;
    }) => notificationsApi.updateTemplate(api, eventType, data),
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ["notifications", "templates"],
      });
    },
  });
}
