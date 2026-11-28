"use client";

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useApiClient } from "@/hooks/use-auth";
import { notificationsApi } from "@/lib/api/notifications";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent,
  AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from "@/components/ui/alert-dialog";

const reasons: Record<string, string> = {
  invalid_status: "Statut invalide", recipient_unavailable: "Destinataire indisponible",
  recipient_changed: "Destinataire modifié", status_history_ambiguous: "Historique du statut ambigu",
  consent_missing: "Consentement explicite manquant", existing_notification: "Notification existante à examiner",
  channel_unavailable: "Canal indisponible", processing_failed: "Traitement en échec",
  legacy_delivery_unknown: "Événement historique : envoi antérieur inconnu",
};

export function TransitionReview() {
  const api = useApiClient();
  const tenantId = api.getTenantId();
  const queryClient = useQueryClient();
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const before = cursors[cursors.length - 1];
  const [selected, setSelected] = useState<{ id: string; action: "retry" | "dismiss"; reason?: string | null } | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const query = useQuery({
    queryKey: ["notification-transitions", tenantId, before],
    queryFn: () => notificationsApi.listTransitions(api, before),
    enabled: !!tenantId,
    refetchInterval: 15000,
  });
  const review = useMutation({
    mutationFn: (choice: NonNullable<typeof selected>) => notificationsApi.reviewTransition(api, choice.id, choice.action),
    onSuccess: (_result, choice) => {
      setNotice(choice.action === "retry" ? "Le traitement sera réexaminé et pourra envoyer une notification si toutes les conditions sont remplies." : "Événement écarté sans envoi.");
      queryClient.invalidateQueries({ queryKey: ["notification-transitions", tenantId] });
      queryClient.invalidateQueries({ queryKey: ["notification-requests", tenantId] });
    },
    onError: () => setNotice("Décision non enregistrée. Actualisez la liste avant de réessayer."),
  });
  return <Card><CardContent className="space-y-4 p-5">
    <h2 className="font-semibold">Changements de dossier à examiner</h2>
    <p className="text-sm text-muted-foreground">Ces changements n’ont pas encore créé de notification. Une relance peut entraîner un envoi après les vérifications nécessaires.</p>
    {notice && <p role="status">{notice}</p>}
    {query.isLoading && <p>Chargement…</p>}
    {query.isError && <p role="alert">Examen indisponible. <Button variant="outline" onClick={() => query.refetch()}>Réessayer</Button></p>}
    {query.data?.events.length === 0 && <p>Aucun changement à examiner.</p>}
    {query.data?.events.map((event) => <div key={event.id} className="space-y-2 rounded-md border p-3 text-sm">
      <p>{reasons[event.reason_code ?? ""] ?? "Vérification nécessaire"}</p>
      <p className="text-muted-foreground">Dossier : {event.dossier_id} · {new Date(event.created_at).toLocaleString("fr-FR")}</p>
      <div className="flex gap-2"><Button variant="outline" disabled={review.isPending} onClick={() => setSelected({ id: event.id, action: "retry", reason: event.reason_code })}>Relancer le traitement</Button><Button variant="outline" disabled={review.isPending} onClick={() => setSelected({ id: event.id, action: "dismiss", reason: event.reason_code })}>Écarter</Button></div>
    </div>)}
    <div className="flex gap-2"><Button variant="outline" disabled={cursors.length === 1} onClick={() => setCursors((current) => current.slice(0, -1))}>Précédent</Button><Button variant="outline" disabled={!query.data?.next_before} onClick={() => { if (query.data?.next_before) setCursors((current) => [...current, query.data!.next_before!]); }}>Suivant</Button></div>
    <AlertDialog open={selected !== null} onOpenChange={(open) => { if (!open) setSelected(null); }}><AlertDialogContent><AlertDialogHeader>
      <AlertDialogTitle>{selected?.action === "retry" ? "Relancer ce traitement ?" : "Écarter cet événement ?"}</AlertDialogTitle>
      <AlertDialogDescription>{selected?.action === "retry" ? (selected.reason === "legacy_delivery_unknown" ? "Cet événement a pu être envoyé par l'ancien système. Vérifiez son historique auprès du fournisseur avant de relancer : la relance peut envoyer un doublon. La décision sera journalisée." : "La relance peut entraîner l’envoi d’une notification si le dossier, le consentement et le canal sont valides. La décision sera journalisée.") : "Aucune notification ne sera créée pour cet événement. La décision sera journalisée."}</AlertDialogDescription>
    </AlertDialogHeader><AlertDialogFooter><AlertDialogCancel>Annuler</AlertDialogCancel><AlertDialogAction onClick={() => { if (selected) review.mutate(selected); setSelected(null); }}>Enregistrer</AlertDialogAction></AlertDialogFooter></AlertDialogContent></AlertDialog>
  </CardContent></Card>;
}
