"use client";

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useApiClient, useAuth } from "@/hooks/use-auth";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent,
  AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from "@/components/ui/alert-dialog";

type Action = "verify_completed" | "close_unconfirmed";
interface ReviewItem {
  id: string;
  state: "uploading" | "queued" | "processing" | "completed" | "failed" | "review" | "canceled";
  outcome_code: string | null;
  sync_log_id: string | null;
  updated_at: string;
}
interface ReviewPage { items: ReviewItem[]; total: number; page: number; page_size: number }

const reasons: Record<string, string> = {
  execution_unconfirmed: "Résultat du traitement non confirmé",
  lease_expired: "Délai du traitement expiré",
  actor_unavailable: "Droits de l'administrateur indisponibles",
};
const states: Record<ReviewItem["state"], string> = {
  uploading: "Transfert non confirmé",
  queued: "En attente de traitement",
  processing: "Traitement en cours",
  completed: "Import terminé",
  failed: "Import en échec",
  review: "Vérification nécessaire",
  canceled: "Demande clôturée",
};

export function ImportReviews() {
  const api = useApiClient();
  const { admin } = useAuth();
  const tenantId = api.getTenantId();
  const enabled = !!tenantId && (admin?.role === "admin_tenant" || admin?.role === "super_admin");
  const queryClient = useQueryClient();
  const [page, setPage] = useState(1);
  const [scope, setScope] = useState<"review" | "all">("review");
  const [choice, setChoice] = useState<{ id: string; action: Action } | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const query = useQuery({
    queryKey: ["dossier-import-reviews", tenantId, admin?.id, scope, page],
    queryFn: () => api.get<ReviewPage>("/dossiers/import-requests", { page, page_size: 10, scope }),
    enabled,
    refetchInterval: 15000,
  });
  const review = useMutation({
    mutationFn: (selected: { id: string; action: Action }) =>
      api.post(`/dossiers/import-requests/${selected.id}/review`, { action: selected.action }),
    onSuccess: (_data, selected) => {
      setNotice(selected.action === "verify_completed"
        ? "Le journal correspond à la demande : l'import est confirmé."
        : "Demande clôturée avec un résultat non confirmé ; aucun import n'a été relancé.");
      queryClient.invalidateQueries({ queryKey: ["dossier-import-reviews", tenantId, admin?.id] });
      queryClient.invalidateQueries({ queryKey: ["dossier-import-request", tenantId] });
    },
    onError: () => {
      setNotice("Décision non confirmée. Actualisez la liste avant de réessayer.");
      queryClient.invalidateQueries({ queryKey: ["dossier-import-reviews", tenantId, admin?.id] });
    },
  });
  const resume = useMutation({
    mutationFn: ({ id, file }: { id: string; file: File }) => {
      const form = new FormData();
      form.append("file", file);
      return api.upload(`/dossiers/import-requests/${id}/resume`, form);
    },
    onSuccess: () => {
      setNotice("Fichier vérifié. Consultez l'état actuel de la demande dans la liste.");
      queryClient.invalidateQueries({ queryKey: ["dossier-import-reviews", tenantId, admin?.id] });
    },
    onError: () => {
      setNotice("Reprise non confirmée. Utilisez exactement le même fichier avec le compte qui a créé la demande, puis actualisez la liste.");
      queryClient.invalidateQueries({ queryKey: ["dossier-import-reviews", tenantId, admin?.id] });
    },
  });

  if (!enabled) return null;
  return <Card><CardContent className="space-y-4 p-5">
    <h2 className="font-semibold">Suivi des imports</h2>
    <p className="text-sm text-muted-foreground">Une interruption peut laisser un résultat incertain. Vérifiez le journal avant de prendre une décision ; aucune action ici ne relance l&apos;import.</p>
    <div className="flex gap-2" role="group" aria-label="Filtrer les demandes d'import">
      <Button variant={scope === "review" ? "default" : "outline"} onClick={() => { setScope("review"); setPage(1); }}>À examiner</Button>
      <Button variant={scope === "all" ? "default" : "outline"} onClick={() => { setScope("all"); setPage(1); }}>Tous les imports</Button>
    </div>
    {notice && <p role="status" className="text-sm">{notice}</p>}
    {query.isLoading && <p>Chargement…</p>}
    {query.isError && <p role="alert">Liste indisponible. <Button variant="outline" onClick={() => query.refetch()}>Réessayer</Button></p>}
    {query.data?.total === 0 && <p className="text-sm">{scope === "review" ? "Aucun import à examiner." : "Aucun import enregistré."}</p>}
    {query.data && query.data.total > 0 && query.data.items.length === 0 && <p className="text-sm">Cette page ne contient plus de demandes. Revenez à la page précédente.</p>}
    {query.data?.items.map((item) => <div key={item.id} className="space-y-2 rounded-md border p-3 text-sm">
      <p className="font-medium">{item.outcome_code === "closed_unconfirmed" ? "Résultat non confirmé" : item.state === "review" ? (reasons[item.outcome_code ?? ""] ?? "Vérification nécessaire") : states[item.state]}</p>
      {item.state === "uploading" && <>
        <p className="text-muted-foreground">Le transfert n&apos;a pas été confirmé. Le compte qui a créé la demande peut reprendre avec exactement le même fichier.</p>
        <label className="inline-flex cursor-pointer items-center rounded-md border px-3 py-2 text-sm hover:bg-muted">
          {resume.isPending ? "Vérification…" : "Reprendre avec le même fichier"}
          <input type="file" className="sr-only" accept=".csv,.xls,.xlsx" disabled={resume.isPending} onChange={(event) => {
            const file = event.currentTarget.files?.[0];
            event.currentTarget.value = "";
            if (file) resume.mutate({ id: item.id, file });
          }} />
        </label>
      </>}
      <p className="text-muted-foreground break-all">Demande : {item.id}</p>
      <p className="text-muted-foreground break-all">Journal : {item.sync_log_id ?? "non disponible"} · Mise à jour : {new Date(item.updated_at).toLocaleString("fr-FR")}</p>
      {item.state === "review" && <div className="flex flex-wrap gap-2">
        <Button variant="outline" disabled={review.isPending || !item.sync_log_id} onClick={() => setChoice({ id: item.id, action: "verify_completed" })}>Vérifier le journal</Button>
        <Button variant="outline" disabled={review.isPending} onClick={() => setChoice({ id: item.id, action: "close_unconfirmed" })}>Clôturer sans confirmation</Button>
      </div>}
    </div>)}
    {query.data && query.data.total > 10 && <div className="flex gap-2">
      <Button variant="outline" disabled={page <= 1} onClick={() => setPage((current) => current - 1)}>Précédent</Button>
      <Button variant="outline" disabled={page * 10 >= query.data.total} onClick={() => setPage((current) => current + 1)}>Suivant</Button>
    </div>}
    {query.data && page > 1 && query.data.total <= 10 && <Button variant="outline" onClick={() => setPage(1)}>Première page</Button>}
    <AlertDialog open={choice !== null} onOpenChange={(open) => { if (!open) setChoice(null); }}>
      <AlertDialogContent><AlertDialogHeader>
        <AlertDialogTitle>{choice?.action === "verify_completed" ? "Vérifier le journal ?" : "Clôturer sans confirmation ?"}</AlertDialogTitle>
        <AlertDialogDescription>{choice?.action === "verify_completed"
          ? "La plateforme confirme l'import uniquement si le journal terminé correspond exactement à cette demande. Aucun import ne sera relancé."
          : "Le résultat restera inconnu : cette clôture ne prouve pas que l'import a échoué et ne le relance pas. La décision sera enregistrée."}</AlertDialogDescription>
      </AlertDialogHeader><AlertDialogFooter>
        <AlertDialogCancel>Annuler</AlertDialogCancel>
        <AlertDialogAction onClick={() => { if (choice) review.mutate(choice); setChoice(null); }}>Confirmer</AlertDialogAction>
      </AlertDialogFooter></AlertDialogContent>
    </AlertDialog>
  </CardContent></Card>;
}
