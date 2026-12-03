import type { ApiClient } from "./api-client";

/** Do not put an in-flight response into a query created for another tenant. */
export async function inTenant<T>(
  api: Pick<ApiClient, "getTenantId">,
  tenantId: string | null,
  request: () => Promise<T>,
): Promise<T> {
  if (!tenantId || api.getTenantId() !== tenantId) {
    throw new Error("Le contexte de l’institution a changé");
  }
  const result = await request();
  if (api.getTenantId() !== tenantId) {
    throw new Error("Le contexte de l’institution a changé");
  }
  return result;
}
