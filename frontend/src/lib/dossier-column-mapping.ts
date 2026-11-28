/** UI maps target fields to source headers; the API uses the reverse. */
const normalizeHeader = (header: string) => header.trim().toLowerCase().replace(/ /g, "_");

export function assertUniqueHeaders(headers: string[]): void {
  const seen = new Set<string>();
  for (const header of headers) {
    const key = normalizeHeader(header);
    if (!key) continue;
    if (seen.has(key)) throw new Error("Les noms de colonnes doivent être uniques.");
    seen.add(key);
  }
}

export function toSourceMapping(mapping: Record<string, string>): Record<string, string> {
  const result: Record<string, string> = Object.create(null);
  const seen = new Set<string>();
  for (const [field, header] of Object.entries(mapping)) {
    const key = normalizeHeader(header);
    if (!key || seen.has(key)) throw new Error("Une colonne ne peut être utilisée qu'une seule fois.");
    seen.add(key);
    result[header] = field;
  }
  if (!mapping.numero) throw new Error("La colonne du numéro de dossier est obligatoire.");
  return result;
}

export function fromSourceMapping(
  stored: Record<string, string>, headers: string[], fields: ReadonlySet<string>,
): Record<string, string> {
  const result: Record<string, string> = Object.create(null);
  for (const [header, field] of Object.entries(stored)) {
    const actualHeader = headers.find((value) => normalizeHeader(value) === normalizeHeader(header));
    if (!fields.has(field) || !actualHeader || result[field]) {
      throw new Error("Ce mapping enregistré ne correspond pas au fichier. Choisissez un nouveau mapping.");
    }
    result[field] = actualHeader;
  }
  if (!result.numero) throw new Error("Ce mapping ne contient pas le numéro de dossier.");
  return result;
}
