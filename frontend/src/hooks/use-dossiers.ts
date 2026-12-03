import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useApiClient } from "@/hooks/use-auth";
import { inTenant } from "../lib/tenant-query";
import type {
  Dossier,
  DossierDetail,
  DossierStats,
  DossierStatut,
  SyncLog,
  SyncConfig,
  SyncConfigCreatePayload,
  SyncStatus,
} from "@/types/dossier";
import type { PaginatedResponse } from "@/types/api";

// ---------------------------------------------------------------------------
// Query params
// ---------------------------------------------------------------------------

interface DossiersParams {
  page?: number;
  page_size?: number;
  statut?: DossierStatut;
  type_projet?: string;
  date_depot_from?: string;
  date_depot_to?: string;
  search?: string;
}

interface SyncLogsParams {
  page?: number;
  page_size?: number;
  status?: SyncStatus;
}

export interface DurableImportRequest {
  id: string;
  state: "uploading" | "queued" | "processing" | "completed" | "failed" | "review" | "canceled";
  outcome_code?: string | null;
  sync_log_id?: string | null;
}

export function useImportCapabilities() {
  const api = useApiClient();
  const tenantId = api.getTenantId();
  return useQuery({
    queryKey: ["dossier-import-capabilities", tenantId],
    queryFn: () => inTenant(api, tenantId, () => api.get<{ durable_mode: boolean; intake_configured: boolean }>("/dossiers/import-capabilities")),
    enabled: !!tenantId,
    staleTime: 0,
  });
}

export function useDurableImportRequest(requestId: string | null) {
  const api = useApiClient();
  const tenantId = api.getTenantId();
  return useQuery({
    queryKey: ["dossier-import-request", tenantId, requestId],
    queryFn: () => inTenant(api, tenantId, () => api.get<DurableImportRequest>(`/dossiers/import-requests/${requestId}`)),
    enabled: !!tenantId && !!requestId,
    refetchInterval: (query) =>
      ["completed", "failed", "review", "canceled"].includes(query.state.data?.state ?? "") ? false : 3000,
  });
}

export function useCreateDurableImport() {
  const api = useApiClient();
  return useMutation({
    mutationFn: ({ file, requestKey, syncConfigId }: { file: File; requestKey: string; syncConfigId?: string }) => {
      const formData = new FormData();
      formData.append("file", file);
      const params = syncConfigId ? `?sync_config_id=${encodeURIComponent(syncConfigId)}` : "";
      return api.upload<DurableImportRequest>(`/dossiers/import-requests${params}`, formData, {
        "Idempotency-Key": requestKey,
      });
    },
  });
}

// ---------------------------------------------------------------------------
// Queries
// ---------------------------------------------------------------------------

export function useDossiers(params?: DossiersParams) {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["dossiers", params, tenant] as const,
    queryFn: () =>
      inTenant(api, tenant, () => api.get<PaginatedResponse<Dossier>>("/dossiers", {
        page: params?.page,
        page_size: params?.page_size,
        statut: params?.statut,
        type_projet: params?.type_projet || undefined,
        date_depot_from: params?.date_depot_from || undefined,
        date_depot_to: params?.date_depot_to || undefined,
        search: params?.search || undefined,
      })),
    enabled: !!tenant,
  });
}

export function useDossier(dossierId: string | null) {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["dossiers", "detail", dossierId, tenant] as const,
    queryFn: () => inTenant(api, tenant, () => api.get<DossierDetail>(`/dossiers/${dossierId}`)),
    enabled: !!dossierId && !!tenant,
  });
}

export function useDossierStats() {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["dossier-stats", tenant] as const,
    queryFn: () => inTenant(api, tenant, () => api.get<DossierStats>("/dossiers/stats")),
    enabled: !!tenant,
    refetchInterval: 30_000,
  });
}

export function useSyncLogs(params?: SyncLogsParams) {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["sync-logs", params, tenant] as const,
    queryFn: () =>
      inTenant(api, tenant, () => api.get<PaginatedResponse<SyncLog>>("/dossiers/sync-logs", {
        page: params?.page,
        page_size: params?.page_size,
        status: params?.status || undefined,
      })),
    enabled: !!tenant,
  });
}

export function useSyncLog(syncLogId: string | null) {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["sync-logs", "detail", syncLogId, tenant] as const,
    queryFn: () => inTenant(api, tenant, () => api.get<SyncLog>(`/dossiers/sync-logs/${syncLogId}`)),
    enabled: !!syncLogId && !!tenant,
  });
}

export function useSyncConfigs() {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["sync-configs", tenant] as const,
    queryFn: () => inTenant(api, tenant, () => api.get<SyncConfig[]>("/dossiers/sync-configs")),
    enabled: !!tenant,
  });
}

// ---------------------------------------------------------------------------
// Mutations
// ---------------------------------------------------------------------------

export function useImportDossiers() {
  const api = useApiClient();
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({
      file,
      syncConfigId,
    }: {
      file: File;
      syncConfigId?: string;
    }) => {
      const formData = new FormData();
      formData.append("file", file);
      const qs = syncConfigId ? `?sync_config_id=${syncConfigId}` : "";
      return api.upload<{ message: string; file_path: string }>(
        `/dossiers/import${qs}`,
        formData,
      );
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["dossiers"] });
      queryClient.invalidateQueries({ queryKey: ["dossier-stats"] });
      queryClient.invalidateQueries({ queryKey: ["sync-logs"] });
    },
  });
}

export function useCreateSyncConfig() {
  const api = useApiClient();
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (data: SyncConfigCreatePayload) =>
      api.post<SyncConfig>("/dossiers/sync-configs", data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["sync-configs"] });
    },
  });
}

export function useUpdateSyncConfig() {
  const api = useApiClient();
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({
      id,
      data,
    }: {
      id: string;
      data: Partial<SyncConfigCreatePayload>;
    }) => api.put<SyncConfig>(`/dossiers/sync-configs/${id}`, data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["sync-configs"] });
    },
  });
}
