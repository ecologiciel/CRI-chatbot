import { useQuery } from "@tanstack/react-query";
import { useApiClient } from "@/hooks/use-auth";
import { inTenant } from "../lib/tenant-query";
import type { DashboardStats } from "@/types/dashboard";

export function useDashboardStats() {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["dashboard-stats", tenant] as const,
    queryFn: () => inTenant(api, tenant, () => api.get<DashboardStats>("/dashboard/stats")),
    enabled: !!tenant,
    refetchInterval: 30_000,
  });
}
