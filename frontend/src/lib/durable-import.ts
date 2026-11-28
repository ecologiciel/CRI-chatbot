/** Session-scoped identity for retries; file contents are never persisted. */
export interface PendingImport {
  requestKey: string;
  syncConfigId: string | null;
}

async function sha256(data: BufferSource): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", data);
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

export async function importStorageKey(
  tenantId: string,
  adminId: string,
  file: File,
  mapping: Record<string, string>,
  selectedConfigId: string | null,
): Promise<string> {
  if (!tenantId || !adminId || !crypto.subtle || !crypto.randomUUID) {
    throw new Error("Session ou navigateur incompatible avec l'import sécurisé");
  }
  const digest = await sha256(await file.arrayBuffer());
  const canonicalMapping = Object.entries(mapping).sort(([left], [right]) => left.localeCompare(right));
  const identity = JSON.stringify([tenantId, adminId, file.name.split(".").pop()?.toLowerCase(), digest, canonicalMapping, selectedConfigId]);
  return `dossier-import:${await sha256(new TextEncoder().encode(identity))}`;
}

export function loadPendingImport(key: string): PendingImport | null {
  const raw = sessionStorage.getItem(key);
  if (raw === null) return null;
  try {
    const value: unknown = JSON.parse(raw);
    if (typeof value !== "object" || value === null) throw new Error();
    const record = value as Record<string, unknown>;
    if (typeof record.requestKey !== "string" || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(record.requestKey)) throw new Error();
    if (record.syncConfigId !== null && typeof record.syncConfigId !== "string") throw new Error();
    return { requestKey: record.requestKey, syncConfigId: record.syncConfigId };
  } catch {
    // Do not silently replace a damaged reference and risk a duplicate import.
    throw new Error("Référence d'import illisible ; contactez un administrateur");
  }
}

export function savePendingImport(key: string, record: PendingImport): void {
  sessionStorage.setItem(key, JSON.stringify(record));
}
