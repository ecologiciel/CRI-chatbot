import { useQuery } from "@tanstack/react-query";
import { useApiClient } from "@/hooks/use-auth";
import { inTenant } from "../lib/tenant-query";
import type { PaginatedResponse } from "@/types/api";
import type { ConversationMessageRecord, ConversationRecord } from "@/types/conversation";

export function useConversations(page: number, search: string) {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["conversations", page, search, tenant],
    queryFn: () => inTenant(api, tenant, () => api.get<PaginatedResponse<ConversationRecord>>("/conversations", {
      page, page_size: 20, search: search || undefined,
    })),
    enabled: !!tenant,
    refetchInterval: 30_000,
  });
}

export function useConversation(id: string) {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["conversation", id, tenant],
    queryFn: () => inTenant(api, tenant, () => api.get<ConversationRecord>(`/conversations/${id}`)),
    enabled: !!id && !!tenant,
    refetchInterval: 30_000,
  });
}

export function useConversationMessages(id: string, page: number) {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["conversation", id, "messages", page, tenant],
    queryFn: () => inTenant(api, tenant, () => api.get<PaginatedResponse<ConversationMessageRecord>>(
      `/conversations/${id}/messages`, { page, page_size: 100 },
    )),
    enabled: !!id && !!tenant,
    refetchInterval: 30_000,
  });
}
