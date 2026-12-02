import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useApiClient } from "@/hooks/use-auth";
import { superAdminApi } from "@/lib/api/super-admin";
import type { AuditLogFilters, TenantCreateData } from "@/types/super-admin";

// ---------------------------------------------------------------------------
// Queries
// ---------------------------------------------------------------------------

export function useTenants() {
  const api = useApiClient();
  return useQuery({
    queryKey: ["sa-tenants"] as const,
    queryFn: () => superAdminApi.listTenants(api),
  });
}

export function useTenantsHealth(page: number) {
  const api = useApiClient();
  return useQuery({
    queryKey: ["sa-tenants-health", page] as const,
    queryFn: () => superAdminApi.getTenantsHealth(api, page),
    refetchInterval: 30_000, // auto-refresh every 30s
  });
}

export function useAuditLogs(filters: AuditLogFilters) {
  const api = useApiClient();
  return useQuery({
    queryKey: ["sa-audit-logs", filters] as const,
    queryFn: () => superAdminApi.getAuditLogs(api, filters),
  });
}

// ---------------------------------------------------------------------------
// Mutations
// ---------------------------------------------------------------------------

export function useCreateTenant() {
  const api = useApiClient();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (data: TenantCreateData) =>
      superAdminApi.createTenant(api, data),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["sa-tenants"] });
      qc.invalidateQueries({ queryKey: ["sa-tenants-health"] });
    },
  });
}

export function useToggleTenant() {
  const api = useApiClient();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, active }: { id: string; active: boolean }) =>
      superAdminApi.toggleTenant(api, id, active),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["sa-tenants"] });
      qc.invalidateQueries({ queryKey: ["sa-tenants-health"] });
    },
  });
}

export function useDemoPublication() {
  const api = useApiClient();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, enabled }: { id: string; enabled: boolean }) =>
      superAdminApi.setDemoPublication(api, id, enabled),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["sa-tenants"] });
      qc.invalidateQueries({ queryKey: ["sa-tenants-health"] });
    },
  });
}
