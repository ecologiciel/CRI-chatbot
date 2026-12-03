"use client";

import { useQuery } from "@tanstack/react-query";
import { Card, CardContent } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { useApiClient, useAuth } from "@/hooks/use-auth";

type AIUsage = {
  month: string;
  available: boolean;
  input_tokens: number | null;
  output_tokens: number | null;
  embedding_tokens: number | null;
  request_count: number | null;
};

export function AIUsageCard() {
  const api = useApiClient();
  const { admin } = useAuth();
  const allowed = admin?.role === "super_admin" || admin?.role === "admin_tenant";
  const tenant = admin?.role === "super_admin" && typeof window !== "undefined"
    ? sessionStorage.getItem("cri_selected_tenant_id") : admin?.tenant_id;
  const query = useQuery({
    queryKey: ["analytics", "ai-usage", admin?.id, tenant] as const,
    queryFn: () => api.get<AIUsage>("/dashboard/analytics/ai-usage"),
    enabled: !!allowed && !!tenant,
    staleTime: 0,
  });

  if (!allowed) return null;
  return (
    <Card>
      <CardContent className="space-y-3 p-6">
        <div>
          <h2 className="text-lg font-semibold">Utilisation IA observée</h2>
          <p className="text-sm text-muted-foreground">Compteurs indicatifs du mois en cours (UTC), pour l&apos;institution sélectionnée.</p>
        </div>
        {!tenant ? <p>Sélectionnez une institution pour consulter ses compteurs.</p> : query.isLoading ? <p>Chargement…</p> : query.isError ? (
          <div role="alert"><p>Impossible de charger les compteurs IA.</p><Button variant="outline" size="sm" onClick={() => void query.refetch()}>Réessayer</Button></div>
        ) : !query.data?.available ? (
          <p>Aucun compteur disponible pour ce mois. Cela ne prouve pas une utilisation nulle.</p>
        ) : (
          <dl className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
            {([
              ["Jetons d’entrée génération", query.data.input_tokens],
              ["Jetons de sortie génération", query.data.output_tokens],
              ["Jetons d’indexation et de recherche", query.data.embedding_tokens],
              ["Appels suivis : génération et lots", query.data.request_count],
            ] as const).map(([label, value]) => (
              <div key={label}><dt className="text-sm text-muted-foreground">{label}</dt><dd className="font-semibold">{value?.toLocaleString("fr-FR") ?? "Indisponible"}</dd></div>
            ))}
          </dl>
        )}
        <p className="text-xs text-muted-foreground">Ces compteurs ne sont pas une facture ni un montant. Certains appels ou jetons peuvent manquer ; les données peuvent expirer ou être perdues. Consultez la facturation du fournisseur pour les coûts et quotas réels.</p>
      </CardContent>
    </Card>
  );
}
