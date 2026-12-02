"use client";

import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { useDemoPublication, useTenants, useToggleTenant } from "@/hooks/use-super-admin";
import { ApiError, selectTenant } from "@/lib/api-client";
import { WhatsAppChannelDialog } from "@/components/super-admin/whatsapp-channel-dialog";

const statusLabels: Record<string, string> = {
  active: "Actif", inactive: "Inactif", suspended: "Suspendu", provisioning: "En cours",
};

export function TenantsTable() {
  const { data: tenants, isLoading, isError, refetch } = useTenants();
  const toggle = useToggleTenant();
  const publication = useDemoPublication();

  if (isLoading) return <p>Chargement des institutions…</p>;
  if (isError) return <div><p>Impossible de charger les institutions.</p><Button variant="outline" onClick={() => refetch()}>Réessayer</Button></div>;
  if (!tenants?.length) return <p>Aucune institution. Créez une démonstration pour commencer.</p>;

  return (
    <Card><CardContent className="p-0"><Table>
      <TableHeader><TableRow><TableHead>Institution</TableHead><TableHead>Code</TableHead><TableHead>Zone</TableHead><TableHead>Statut</TableHead><TableHead>Actions</TableHead></TableRow></TableHeader>
      <TableBody>{tenants.map((tenant) => (
        <TableRow key={tenant.id}>
          <TableCell className="font-medium">{tenant.name}</TableCell>
          <TableCell>{tenant.slug}</TableCell>
          <TableCell>{tenant.region}</TableCell>
          <TableCell>{statusLabels[tenant.status] ?? tenant.status}{Object.prototype.hasOwnProperty.call(tenant.public_config ?? {}, "_provisioning_failed") && <p className="text-sm text-destructive">Création incomplète : vérification technique requise</p>}</TableCell>
          <TableCell><div className="flex flex-wrap gap-2">
            <WhatsAppChannelDialog tenant={tenant} />
            <Button variant="outline" size="sm" disabled={tenant.status !== "active"} onClick={() => {
              selectTenant(tenant.id, tenant.name);
              // A full reload clears cached data belonging to the previous institution.
              // eslint-disable-next-line @next/next/no-location-assign-relative-destination
              window.location.assign(`${process.env.NEXT_PUBLIC_BASE_PATH || ""}/kb`);
            }}>Gérer les documents</Button>
            <Button variant="outline" size="sm" disabled={publication.isPending || tenant.status !== "active"} onClick={() => {
              const enabled = tenant.public_config?.web_enabled !== true;
              publication.mutate({ id: tenant.id, enabled }, {
                onSuccess: () => toast.success(enabled ? "Chat web publié" : "Chat web retiré"),
                onError: (error) => toast.error(
                  enabled && error instanceof ApiError && error.status === 409
                    ? "Vérifiez que l’institution est active et qu’au moins un document validé est indexé avec ses sources."
                    : "Impossible de modifier la publication",
                ),
              });
            }}>{tenant.public_config?.web_enabled === true ? "Retirer le chat web" : "Publier le chat web"}</Button>
            {tenant.status === "active" && tenant.public_config?.web_enabled === true && (
              <Button variant="outline" size="sm" asChild><a href={`/${tenant.slug}`} target="_blank" rel="noreferrer">Ouvrir le chatbot</a></Button>
            )}
            <Button variant="ghost" size="sm" disabled={toggle.isPending || !["active", "inactive"].includes(tenant.status) || (tenant.status === "inactive" && Object.prototype.hasOwnProperty.call(tenant.public_config ?? {}, "_provisioning_failed"))} onClick={() => {
              toggle.mutate({ id: tenant.id, active: tenant.status !== "active" }, {
                onSuccess: () => toast.success("Statut mis à jour"),
                onError: () => toast.error("Impossible de modifier le statut"),
              });
            }}>{tenant.status === "active" ? "Désactiver" : "Activer"}</Button>
          </div></TableCell>
        </TableRow>
      ))}</TableBody>
    </Table></CardContent></Card>
  );
}
