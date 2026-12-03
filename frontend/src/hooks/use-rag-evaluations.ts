import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useApiClient } from "@/hooks/use-auth";
import { inTenant } from "../lib/tenant-query";
import type { RAGEvaluationCase, RAGEvaluationRun } from "@/types/kb";

export function useRAGEvaluationCases() {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["rag-evaluation-cases", tenant],
    queryFn: () => inTenant(api, tenant, () => api.get<RAGEvaluationCase[]>("/kb/evaluations/cases")),
    enabled: !!tenant,
  });
}

export function useCreateRAGEvaluationCase() {
  const api = useApiClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (data: Pick<RAGEvaluationCase, "query" | "language" | "expected_document_ids" | "expects_abstention">) =>
      api.post<RAGEvaluationCase>("/kb/evaluations/cases", data),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["rag-evaluation-cases"] }),
  });
}

export function useDeleteRAGEvaluationCase() {
  const api = useApiClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.del(`/kb/evaluations/cases/${id}`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["rag-evaluation-cases"] }),
  });
}

export function useRAGEvaluationRuns() {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["rag-evaluation-runs", tenant],
    queryFn: () => inTenant(api, tenant, () => api.get<RAGEvaluationRun[]>("/kb/evaluations/runs")),
    enabled: !!tenant,
  });
}

export function useRunRAGEvaluation() {
  const api = useApiClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<RAGEvaluationRun>("/kb/evaluations/runs"),
    // A failed HTTP request may still have started a run or persisted partial
    // results. Refresh in both cases before the operator decides to retry.
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["rag-evaluation-runs"] }),
  });
}
