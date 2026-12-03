import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useApiClient, useAuth } from "@/hooks/use-auth";
import { inTenant } from "../lib/tenant-query";
import type { KBDocument, KBDocumentStatus } from "@/types/kb";
import type { PaginatedResponse } from "@/types/api";

// ---------------------------------------------------------------------------
// Query params
// ---------------------------------------------------------------------------

interface DocumentsParams {
  page?: number;
  page_size?: number;
  status?: KBDocumentStatus;
  category?: string;
  search?: string;
}

// ---------------------------------------------------------------------------
// Queries
// ---------------------------------------------------------------------------

export function useDocuments(params?: DocumentsParams) {
  const api = useApiClient();
  const tenantId = api.getTenantId();
  return useQuery({
    queryKey: ["documents", params, tenantId] as const,
    queryFn: () =>
      inTenant(api, tenantId, () => api.get<PaginatedResponse<KBDocument>>("/kb/documents", {
        page: params?.page,
        page_size: params?.page_size,
        status: params?.status,
        category: params?.category,
        search: params?.search,
      })),
    enabled: !!tenantId,
    refetchInterval: (query) => query.state.data?.items.some(
      (document) => document.status === "pending" || document.status === "indexing",
    ) ? 15_000 : false,
  });
}

export function useDocumentCategories() {
  const api = useApiClient();
  const tenantId = api.getTenantId();
  return useQuery({
    queryKey: ["documents", "categories", tenantId] as const,
    queryFn: () => inTenant(api, tenantId, () => api.get<string[]>("/kb/documents/categories")),
    enabled: !!tenantId,
  });
}

export function useDocument(documentId: string | null) {
  const api = useApiClient();
  const tenantId = api.getTenantId();
  return useQuery({
    queryKey: ["documents", documentId, tenantId] as const,
    queryFn: () => inTenant(api, tenantId, () => api.get<KBDocument>(`/kb/documents/${documentId}`)),
    enabled: !!documentId && !!tenantId,
  });
}

export function useDocumentAiEvidence(documentId: string | null) {
  const api = useApiClient();
  const { admin } = useAuth();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["documents", "ai-evidence", admin?.id, tenant, documentId] as const,
    queryFn: () => inTenant(api, tenant, () => api.get<{ audit_event_found: boolean }>(`/kb/documents/${documentId}/ai-authorization-evidence`)),
    enabled: !!documentId && !!tenant && !!admin,
    staleTime: 0,
  });
}

export function useDocumentAiReview(documentId: string | null) {
  const api = useApiClient();
  const { admin } = useAuth();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["documents", "ai-review", admin?.id, tenant, documentId] as const,
    queryFn: () => inTenant(api, tenant, () => api.get<{ state: "missing" | "recorded" | "revoked"; enforcement_active: boolean; search_metadata_eligible: boolean }>(`/kb/documents/${documentId}/ai-review`)),
    enabled: !!documentId && !!tenant && !!admin,
    staleTime: 0,
  });
}

export function useReviewDocumentAi() {
  const api = useApiClient();
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ id, sha256, contextIsCurrent }: { id: string; sha256: string; contextIsCurrent: () => boolean }) => {
      if (!contextIsCurrent()) throw new Error("La session ou l'institution a changé");
      return api.post<{ recorded: boolean; enforcement_active: boolean }>(
        `/kb/documents/${id}/ai-review`,
        { confirmed: true, file_sha256: sha256, provider: "gemini", allow_embedding: true, allow_generation: true },
      );
    },
    onSuccess: () => client.invalidateQueries({ queryKey: ["documents"] }),
  });
}

export function useRevokeDocumentAi() {
  const api = useApiClient();
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ id, contextIsCurrent }: { id: string; contextIsCurrent: () => boolean }) => {
      if (!contextIsCurrent()) throw new Error("La session ou l'institution a changé");
      return api.post<{ revoked: boolean; enforcement_active: boolean }>(`/kb/documents/${id}/ai-review/revoke`, {});
    },
    onSuccess: () => client.invalidateQueries({ queryKey: ["documents"] }),
  });
}

// ---------------------------------------------------------------------------
// Mutations
// ---------------------------------------------------------------------------

interface UploadDocumentParams {
  file: File;
  title: string;
  contextIsCurrent: () => boolean;
  category?: string;
  language?: string;
  source_url?: string;
  source_authority?: string;
  source_reference?: string;
  source_version?: string;
  published_at?: string;
  expires_at?: string;
}

export function useUploadDocument() {
  const api = useApiClient();
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ file, title, contextIsCurrent, category, language, source_url, source_authority, source_reference, source_version, published_at, expires_at }: UploadDocumentParams) => {
      if (!contextIsCurrent()) throw new Error("La session ou l'institution a changé");
      const formData = new FormData();
      formData.append("file", file);
      formData.append("title", title);
      if (category) formData.append("category", category);
      if (language) formData.append("language", language);
      if (source_url) formData.append("source_url", source_url);
      if (source_authority) formData.append("source_authority", source_authority);
      if (source_reference) formData.append("source_reference", source_reference);
      if (source_version) formData.append("source_version", source_version);
      if (published_at) formData.append("published_at", published_at);
      if (expires_at) formData.append("expires_at", expires_at);
      return api.upload<KBDocument>("/kb/documents", formData);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["documents"] });
    },
  });
}

export function useValidateDocument() {
  const api = useApiClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ document, externalAiAuthorized, reviewedFileSha256, contextIsCurrent }: { document: KBDocument; externalAiAuthorized: boolean; reviewedFileSha256: string; contextIsCurrent: () => boolean }) => {
      if (!contextIsCurrent()) throw new Error("La session ou l'institution a changé");
      return api.post<KBDocument>(`/kb/documents/${document.id}/validate`, {
        external_ai_authorized: externalAiAuthorized,
        reviewed_file_sha256: reviewedFileSha256,
        source_authority: document.source_authority,
        source_reference: document.source_reference,
        source_version: document.source_version,
        source_url: document.source_url,
        published_at: document.published_at,
        expires_at: document.expires_at,
      });
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["documents"] }),
  });
}

export function useDeleteDocument() {
  const api = useApiClient();
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ documentId, contextIsCurrent }: { documentId: string; contextIsCurrent: () => boolean }) => {
      if (!contextIsCurrent()) throw new Error("La session ou l'institution a changé");
      return api.del(`/kb/documents/${documentId}`);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["documents"] });
    },
  });
}

export function useReindexDocument() {
  const api = useApiClient();
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ documentId, contextIsCurrent }: { documentId: string; contextIsCurrent: () => boolean }) => {
      if (!contextIsCurrent()) throw new Error("La session ou l'institution a changé");
      return api.post<KBDocument>(`/kb/documents/${documentId}/reindex`);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["documents"] });
    },
  });
}
