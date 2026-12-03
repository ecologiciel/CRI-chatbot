"use client";

import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useApiClient } from "@/hooks/use-auth";
import type { OptInStatus } from "@/types/contact";

type AuditItem = {
  id: string;
  timestamp: string;
  audit_state: "pending" | "recorded";
  reason_state: "encrypted" | "key_unavailable" | "unavailable";
  previous_status: OptInStatus | null;
  new_status: OptInStatus | null;
};

const labels: Record<OptInStatus, string> = {
  pending: "En attente",
  opted_in: "Consentement actif",
  opted_out: "Opposition",
};

/** Motifs intentionally live only in component state, never the query cache. */
export function ConsentAuditPanel({ contactId, tenantId }: { contactId: string; tenantId: string }) {
  const api = useApiClient();
  const queryClient = useQueryClient();
  const mounted = useRef(false);
  const revealVersion = useRef(0);
  const [status, setStatus] = useState<OptInStatus>("pending");
  const [reason, setReason] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [revealed, setRevealed] = useState<{ id: string; reason: string } | null>(null);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const list = useQuery({
    queryKey: ["consent-audits", tenantId, contactId],
    queryFn: async () => {
      if (api.getTenantId() !== tenantId) throw new Error("Institution modifiée");
      const result = await api.get<{ items: AuditItem[]; truncated: boolean }>(`/contacts/${contactId}/consent-audits`);
      if (api.getTenantId() !== tenantId) throw new Error("Institution modifiée");
      return result;
    },
  });

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!reason.trim() || busy || api.getTenantId() !== tenantId) return;
    setBusy(true);
    setNotice("");
    try {
      const result = await api.post<{ audit_reason_status: string }>(`/contacts/${contactId}/opt-in`, {
        new_status: status, reason: reason.trim(),
      });
      if (!mounted.current || api.getTenantId() !== tenantId) return;
      setReason("");
      setNotice(result.audit_reason_status === "key_unavailable"
        ? "Opposition enregistrée, mais le motif n’a pas été conservé : le chiffrement est indisponible."
        : result.audit_reason_status === "not_recorded_no_change"
          ? "Le statut n’a pas changé ; aucun motif n’a été enregistré."
          : result.audit_reason_status === "encrypted"
            ? "Changement enregistré. L’historique peut prendre quelques instants à apparaître."
            : "Résultat inattendu. Actualisez le contact et son historique avant de réessayer.");
    } catch {
      if (mounted.current && api.getTenantId() === tenantId)
        setNotice("Impossible de confirmer le changement. Actualisez le contact et son historique avant de réessayer.");
    } finally {
      if (mounted.current) {
        setBusy(false);
        void queryClient.invalidateQueries({ queryKey: ["contacts"] });
        void queryClient.invalidateQueries({ queryKey: ["consent-audits", tenantId, contactId] });
      }
    }
  }

  async function reveal(id: string) {
    const version = ++revealVersion.current;
    setRevealed(null);
    if (api.getTenantId() !== tenantId) return;
    try {
      const result = await api.get<{ reason: string }>(`/contacts/${contactId}/consent-audits/${id}/reason`);
      if (mounted.current && version === revealVersion.current && api.getTenantId() === tenantId) setRevealed({ id, reason: result.reason });
    } catch {
      if (mounted.current && api.getTenantId() === tenantId) setNotice("Impossible de consulter ce motif.");
    }
  }

  return (
    <section className="space-y-3 border-t pt-4">
      <h4 className="font-medium">Gestion du consentement</h4>
      <form className="space-y-2" onSubmit={submit}>
        <label className="block text-sm" htmlFor="consent-status">Nouveau statut</label>
        <select id="consent-status" className="w-full rounded border bg-background p-2 text-sm" value={status} onChange={(e) => setStatus(e.target.value as OptInStatus)}>
          <option value="pending">En attente</option>
          <option value="opted_in">Consentement actif</option>
          <option value="opted_out">Opposition</option>
        </select>
        <label className="block text-sm" htmlFor="consent-reason">Motif obligatoire</label>
        <textarea id="consent-reason" className="w-full rounded border bg-background p-2 text-sm" maxLength={500} required value={reason} onChange={(e) => setReason(e.target.value)} />
        <button className="rounded border px-3 py-2 text-sm disabled:opacity-50" disabled={busy || !reason.trim()} type="submit">Enregistrer</button>
      </form>
      {notice && <p role="status" className="text-sm">{notice}</p>}
      <h5 className="text-sm font-medium">Historique récent</h5>
      {list.isLoading && <p className="text-sm">Chargement…</p>}
      {list.isError && <p className="text-sm">Historique indisponible. <button className="underline" onClick={() => void list.refetch()}>Réessayer</button></p>}
      {list.data?.items.length === 0 && <p className="text-sm text-muted-foreground">Aucun événement récent consultable.</p>}
      <ul className="space-y-2 text-sm">
        {list.data?.items.map((item) => <li key={item.id} className="rounded border p-2">
          <p>{new Date(item.timestamp).toLocaleString("fr-FR")} — {item.previous_status ? labels[item.previous_status] : "Inconnu"} → {item.new_status ? labels[item.new_status] : "Inconnu"}</p>
          <p>{item.audit_state === "pending" ? "Audit en attente" : "Audit enregistré"}</p>
          {item.reason_state === "key_unavailable" && <p>Motif non conservé : chiffrement indisponible.</p>}
          {item.audit_state === "recorded" && item.reason_state === "encrypted" && (revealed?.id === item.id
            ? <><p className="whitespace-pre-wrap">{revealed.reason}</p><button className="underline" onClick={() => { revealVersion.current++; setRevealed(null); }}>Masquer le motif</button></>
            : <button className="underline" onClick={() => void reveal(item.id)}>Afficher le motif</button>)}
        </li>)}
      </ul>
      {list.data?.truncated && <p className="text-sm">Seuls les 50 événements les plus récents sont affichés.</p>}
      <p className="text-xs text-muted-foreground">La consultation d’un motif est enregistrée. Les anciens événements peuvent ne pas apparaître.</p>
    </section>
  );
}
