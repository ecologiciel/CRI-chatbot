import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useApiClient, useAuth } from "@/hooks/use-auth";
import { inTenant } from "@/lib/tenant-query";
import type { Admin, AdminRole } from "@/types";
import type { PaginatedResponse } from "@/types/api";

// ---------------------------------------------------------------------------
// Params & payloads
// ---------------------------------------------------------------------------

interface AdminsParams {
  page?: number;
  page_size?: number;
  search?: string;
  is_active?: boolean;
}

export interface AdminCreatePayload {
  email: string;
  password: string;
  full_name: string;
  role: AdminRole;
}

export interface AdminUpdatePayload {
  full_name?: string;
  role?: AdminRole;
  is_active?: boolean;
}

export interface AdminActionContext {
  tenantId: string;
  actorId: string;
  isCurrent: () => boolean;
}

function assertActionContext(api: ReturnType<typeof useApiClient>, context: AdminActionContext) {
  if (!context.tenantId || !context.actorId || !context.isCurrent() ||
      api.getTenantId() !== context.tenantId || api.getActorId() !== context.actorId) {
    throw new Error("La session ou l'institution a changé ; actualisez la liste.");
  }
}

// ---------------------------------------------------------------------------
// Queries
// ---------------------------------------------------------------------------

export function useAdmins(params?: AdminsParams) {
  const api = useApiClient();
  const { admin } = useAuth();
  const selectedTenantId = api.getTenantId();
  const actorId = admin?.id ?? null;
  return useQuery({
    queryKey: ["admins", selectedTenantId, actorId, params] as const,
    queryFn: async () => {
      if (!actorId || api.getActorId() !== actorId) throw new Error("La session a changé");
      const result = await inTenant(api, selectedTenantId, () => api.get<PaginatedResponse<Admin>>("/auth/admins", {
        page: params?.page,
        page_size: params?.page_size,
        search: params?.search || undefined,
        is_active:
          params?.is_active !== undefined
            ? String(params.is_active)
            : undefined,
        tenant_id: admin?.role === "super_admin" ? selectedTenantId || undefined : undefined,
      }));
      if (api.getActorId() !== actorId) throw new Error("La session a changé");
      return result;
    },
    enabled: !!selectedTenantId && !!actorId,
  });
}

// ---------------------------------------------------------------------------
// Mutations
// ---------------------------------------------------------------------------

export function useCreateAdmin() {
  const api = useApiClient();
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ data, context }: { data: AdminCreatePayload; context: AdminActionContext }) => {
      assertActionContext(api, context);
      return api.post<Admin>("/auth/admins", { ...data, tenant_id: context.tenantId });
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admins"] });
    },
  });
}

export function useUpdateAdmin() {
  const api = useApiClient();
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ id, data, context }: { id: string; data: AdminUpdatePayload; context: AdminActionContext }) => {
      assertActionContext(api, context);
      return api.patch<Admin>(`/auth/admins/${id}?expected_tenant_id=${encodeURIComponent(context.tenantId)}`, data);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admins"] });
    },
  });
}

export function useDeactivateAdmin() {
  const api = useApiClient();
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ adminId, context }: { adminId: string; context: AdminActionContext }) => {
      assertActionContext(api, context);
      return api.del(`/auth/admins/${adminId}?expected_tenant_id=${encodeURIComponent(context.tenantId)}`);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admins"] });
    },
  });
}
