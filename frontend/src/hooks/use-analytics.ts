import { useQuery } from "@tanstack/react-query";
import { useApiClient } from "@/hooks/use-auth";
import { analyticsApi } from "@/lib/api/analytics";
import { inTenant } from "../lib/tenant-query";

export function useAnalyticsOverview(
  period: string,
  start?: string,
  end?: string,
) {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["analytics", "overview", period, start, end, tenant] as const,
    queryFn: () => inTenant(api, tenant, () => analyticsApi.getOverview(api, { period, start, end })),
    enabled: !!tenant,
  });
}

export function useAnalyticsTimeSeries(
  period: string,
  start?: string,
  end?: string,
) {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["analytics", "timeseries", period, start, end, tenant] as const,
    queryFn: () => inTenant(api, tenant, () => analyticsApi.getTimeSeries(api, { period, start, end })),
    enabled: !!tenant,
  });
}

export function useAnalyticsLanguages(
  period: string,
  start?: string,
  end?: string,
) {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["analytics", "languages", period, start, end, tenant] as const,
    queryFn: () => inTenant(api, tenant, () => analyticsApi.getLanguages(api, { period, start, end })),
    enabled: !!tenant,
  });
}

export function useAnalyticsQuestionTypes(
  period: string,
  start?: string,
  end?: string,
) {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["analytics", "question-types", period, start, end, tenant] as const,
    queryFn: () => inTenant(api, tenant, () => analyticsApi.getQuestionTypes(api, { period, start, end })),
    enabled: !!tenant,
  });
}

export function useAnalyticsTopQuestions(
  period: string,
  start?: string,
  end?: string,
  limit: number = 10,
) {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["analytics", "top-questions", period, start, end, limit, tenant] as const,
    queryFn: () =>
      inTenant(api, tenant, () => analyticsApi.getTopQuestions(api, { period, start, end, limit })),
    enabled: !!tenant,
  });
}
