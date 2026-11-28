const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const ts = require("typescript");

test("token refresh retries the original tenant and preserves the import reference", async () => {
  const source = fs.readFileSync(path.join(__dirname, "../src/lib/api-client.ts"), "utf8");
  const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText;
  const token = `x.${Buffer.from(JSON.stringify({ role: "super_admin" })).toString("base64url")}.x`;
  let selected = "tenant-a";
  let calls = 0;
  const seen = [];
  const context = {
    exports: {}, Headers, FormData, URLSearchParams, Response,
    atob: (value) => Buffer.from(value, "base64").toString("binary"),
    window: {}, sessionStorage: { getItem: () => selected },
    fetch: async (url, options) => {
      calls += 1;
      if (url.endsWith("/auth/refresh")) {
        selected = "tenant-b";
        return Response.json({ access_token: token, refresh_token: "next" });
      }
      seen.push({ tenant: options.headers.get("X-Tenant-ID"), key: options.headers.get("Idempotency-Key") });
      return calls === 1 ? new Response("", { status: 401 }) : Response.json({ id: "ok" });
    },
  };
  vm.runInNewContext(code, context);
  const client = new context.exports.ApiClient({
    baseUrl: "https://fixture.test", getAccessToken: () => token, getRefreshToken: () => "refresh",
    setTokens: () => {}, onAuthFailure: () => { throw new Error("unexpected logout"); },
  });
  await client.upload("/dossiers/import-requests", new FormData(), { "Idempotency-Key": "reference" });
  assert.equal(seen.length, 2);
  assert.equal(seen[0].tenant, "tenant-a");
  assert.equal(seen[1].tenant, "tenant-a");
  assert.equal(seen[1].key, "reference");
});
