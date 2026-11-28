const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const ts = require("typescript");
const { webcrypto } = require("node:crypto");
const { TextEncoder } = require("node:util");

const source = fs.readFileSync(path.join(__dirname, "../src/lib/durable-import.ts"), "utf8");
const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText;
const entries = new Map();
const context = {
  exports: {}, crypto: webcrypto, TextEncoder, Uint8Array,
  sessionStorage: {
    getItem: (key) => entries.get(key) ?? null,
    setItem: (key, value) => entries.set(key, value),
  },
};
vm.runInNewContext(code, context);
const { importStorageKey, loadPendingImport, savePendingImport } = context.exports;
const file = (content) => ({ name: "dossiers.csv", arrayBuffer: async () => new TextEncoder().encode(content).buffer });

test("file identity is stable and scoped to institution, actor, file and mapping", async () => {
  const base = await importStorageKey("tenant-a", "admin-a", file("test"), { numero: "N", statut: "S" }, null);
  assert.equal(base, await importStorageKey("tenant-a", "admin-a", file("test"), { statut: "S", numero: "N" }, null));
  assert.notEqual(base, await importStorageKey("tenant-b", "admin-a", file("test"), { numero: "N", statut: "S" }, null));
  assert.notEqual(base, await importStorageKey("tenant-a", "admin-b", file("test"), { numero: "N", statut: "S" }, null));
  assert.notEqual(base, await importStorageKey("tenant-a", "admin-a", file("other"), { numero: "N", statut: "S" }, null));
  assert.notEqual(base, await importStorageKey("tenant-a", "admin-a", file("test"), { numero: "Autre" }, null));
  assert.ok(!base.includes("test"));
});

test("pending reference persists and malformed data fails closed", () => {
  const key = "pending-test";
  assert.equal(loadPendingImport(key), null);
  const reference = { requestKey: "12345678-1234-4234-8234-123456789abc", syncConfigId: null };
  savePendingImport(key, reference);
  assert.equal(loadPendingImport(key).requestKey, reference.requestKey);
  entries.set(key, "broken");
  assert.throws(() => loadPendingImport(key));
});
