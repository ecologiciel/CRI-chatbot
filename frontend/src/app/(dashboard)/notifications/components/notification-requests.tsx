"use client";

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useApiClient, useAuth } from "@/hooks/use-auth";
import { notificationsApi } from "@/lib/api/notifications";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent,
  AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import type { NotificationReviewDecision, NotificationRequestState } from "@/types/notification";

const labels: Record<NotificationRequestState, string> = {
  pending: "En attente", processing: "En cours", accepted: "Acceptée par WhatsApp",
  uncertain: "À examiner", follow_up: "À suivre", resolved: "Examen clôturé", canceled: "Annulée",
};
const decisions: Record<NotificationReviewDecision, string> = {
  confirmed_delivered: "Livraison confirmée après vérification",
  confirmed_not_sent: "Envoi non effectué après vérification",
  unknown_no_retry: "Résultat inconnu, ne pas renvoyer",
};

export function NotificationRequests() {
  const api = useApiClient();
  const { admin } = useAuth();
  const tenantId = api.getTenantId();
  const queryClient = useQueryClient();
  const [selected, setSelected] = useState<{ id: string; action: "follow_up" | "resolve"; decision?: NotificationReviewDecision } | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const before = cursors[cursors.length - 1];
  const availability = useQuery({
    queryKey: ["notification-availability", tenantId],
    queryFn: () => notificationsApi.availability(api),
    enabled: !!tenantId,
    refetchInterval: 15000,
  });
  const legacyHead = useQuery({
    queryKey: ["notification-legacy-head", tenantId, admin?.id],
    queryFn: () => api.get<{ status: string }>("/notifications/legacy-head"),
    enabled: false,
  });
  const diagnostics: Record<string, string> = {
    empty: "La file est vide au moment du contrôle.",
    invalid: "Le premier événement est invalide ou incomplet ; il reste dans la file.",
    missing_history: "Aucun historique d'import terminé ne correspond ; l'événement reste dans la file.",
    ambiguous_history: "Plusieurs historiques correspondent ; l'événement reste dans la file.",
    conflict: "Un traitement existe déjà pour cet événement ; une vérification est nécessaire.",
    ready: "Le premier événement correspond à un historique. Un contrôle humain reste nécessaire avant tout envoi.",
  };
  const requests = useQuery({
    queryKey: ["notification-requests", tenantId, before],
    queryFn: () => notificationsApi.listRequests(api, before),
    enabled: !!tenantId,
    refetchInterval: 15000,
  });
  const review = useMutation({
    mutationFn: (choice: NonNullable<typeof selected>) =>
      notificationsApi.reviewRequest(api, choice.id, choice.action, choice.decision),
    onSuccess: () => {
      setNotice("Décision enregistrée. Aucun message n’a été renvoyé.");
      queryClient.invalidateQueries({ queryKey: ["notification-requests", tenantId] });
    },
    onError: () => setNotice("Décision non enregistrée. Actualisez la liste avant de réessayer."),
  });

  return (
    <Card><CardContent className="space-y-4 p-5">
      <div>
        <h2 className="font-semibold">Demandes de notification</h2>
        <p className="text-sm text-muted-foreground">Une acceptation par WhatsApp ne confirme pas la livraison. Les décisions d’examen sont journalisées et ne déclenchent aucun renvoi.</p>
      </div>
      {availability.isError && <p role="alert">Impossible de vérifier la disponibilité du traitement.</p>}
      {availability.data && !availability.data.enabled && <p role="status">Les notifications durables sont désactivées.</p>}
      {availability.data && availability.data.legacy_pending === null && <p role="alert">Impossible de vérifier la file historique des notifications.</p>}
      {availability.data && availability.data.legacy_pending !== null && availability.data.legacy_pending > 0 && <p role="alert">{availability.data.legacy_pending} notification(s) historique(s) en attente. Leur transfert vers le nouveau traitement n&apos;est pas encore effectué ; leur envoi n&apos;est pas confirmé.</p>}
      {availability.data && availability.data.legacy_pending !== null && availability.data.legacy_pending > 0 && (admin?.role === "super_admin" || admin?.role === "admin_tenant") && <div className="space-y-2 text-sm">
        <Button variant="outline" disabled={legacyHead.isFetching} onClick={() => legacyHead.refetch()}>Diagnostiquer le premier événement</Button>
        <p className="text-muted-foreground">Résultat ponctuel : la file peut changer après le contrôle.</p>
        {legacyHead.isError && <p role="alert">Diagnostic indisponible ; aucun événement n&apos;a été déplacé.</p>}
        {legacyHead.data && !legacyHead.isError && <p role="status">{diagnostics[legacyHead.data.status] ?? "Diagnostic inconnu ; aucun événement n'a été déplacé."}</p>}
      </div>}
      {availability.data?.enabled && <div className="space-y-1 rounded-md border p-3 text-sm">
        {availability.data.worker_seen === false && <p role="alert">Aucun worker détecté récemment : les demandes peuvent rester en attente.</p>}
        {availability.data.worker_seen === null && <p role="alert">Présence du worker impossible à vérifier.</p>}
        {availability.data.worker_seen === true && <p>Un worker a signalé sa présence récemment.</p>}
        <p>Demandes en attente : {availability.data.pending_requests ?? "—"} · en cours : {availability.data.processing_requests ?? "—"} · à examiner : {availability.data.review_requests ?? "—"}</p>
        <p>Changements en attente : {availability.data.pending_transitions ?? "—"} · à examiner : {availability.data.review_transitions ?? "—"}</p>
        {availability.data.oldest_pending_seconds !== null && <p>Plus ancienne demande en attente : {Math.floor(availability.data.oldest_pending_seconds / 60)} min</p>}
        <p className="text-muted-foreground">Ce signal ne confirme ni le traitement ni la livraison par WhatsApp.</p>
      </div>}
      {notice && <p role="status">{notice}</p>}
      {!tenantId && <p role="alert">Sélectionnez une institution.</p>}
      {requests.isLoading && <p>Chargement…</p>}
      {requests.isError && <p role="alert">Les demandes sont indisponibles. <Button variant="outline" onClick={() => requests.refetch()}>Réessayer</Button></p>}
      {requests.data?.events.length === 0 && <p>Aucune demande.</p>}
      {requests.data?.events.map((event) => (
        <div key={event.id} className="space-y-2 rounded-md border p-3 text-sm">
          <p className="font-medium">{labels[event.state] ?? "État inconnu"} · {event.event_type}</p>
          {event.outcome_code === "legacy_backlog" && <p role="alert">Envoi suspendu avant transmission : des notifications historiques attendent un examen pour cette institution.</p>}
          {event.outcome_code === "legacy_queue_unavailable" && <p role="alert">Envoi suspendu avant transmission : la file historique ne pouvait pas être vérifiée.</p>}
          <p className="text-muted-foreground">Dossier : {event.dossier_id} · {new Date(event.created_at).toLocaleString("fr-FR")}</p>
          {(event.state === "uncertain" || event.state === "follow_up") && <div className="flex flex-wrap gap-2">
            {event.state === "uncertain" && <Button variant="outline" disabled={review.isPending} onClick={() => setSelected({ id: event.id, action: "follow_up" })}>À suivre</Button>}
            {(Object.keys(decisions) as NotificationReviewDecision[]).map((decision) => (
              <Button key={decision} variant="outline" disabled={review.isPending} onClick={() => setSelected({ id: event.id, action: "resolve", decision })}>{decisions[decision]}</Button>
            ))}
          </div>}
        </div>
      ))}
      <div className="flex gap-2">
        <Button variant="outline" disabled={cursors.length === 1} onClick={() => setCursors((current) => current.slice(0, -1))}>Précédent</Button>
        <Button variant="outline" disabled={!requests.data?.next_before} onClick={() => { if (requests.data?.next_before) setCursors((current) => [...current, requests.data!.next_before!]); }}>Suivant</Button>
      </div>
      <AlertDialog open={selected !== null} onOpenChange={(open) => { if (!open) setSelected(null); }}>
        <AlertDialogContent><AlertDialogHeader>
          <AlertDialogTitle>{selected?.decision ? decisions[selected.decision] : "Placer en suivi ?"}</AlertDialogTitle>
          <AlertDialogDescription>Vérifiez les éléments disponibles avant de déclarer une livraison ou une absence d’envoi. Votre déclaration sera auditée ; elle ne provoque aucun renvoi.</AlertDialogDescription>
        </AlertDialogHeader><AlertDialogFooter>
          <AlertDialogCancel>Annuler</AlertDialogCancel>
          <AlertDialogAction onClick={() => { if (selected) review.mutate(selected); setSelected(null); }}>Enregistrer</AlertDialogAction>
        </AlertDialogFooter></AlertDialogContent>
      </AlertDialog>
    </CardContent></Card>
  );
}
