const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const ts = require("typescript");

const source = fs.readFileSync(path.join(__dirname, "../src/lib/dossier-column-mapping.ts"), "utf8");
const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText;
const context = { exports: {} };
vm.runInNewContext(code, context);
const { assertUniqueHeaders, toSourceMapping, fromSourceMapping } = context.exports;
const fields = new Set(["numero", "statut"]);

test("mapping is sent source-to-target and restored target-to-source", () => {
  const api = toSourceMapping({ numero: "Référence externe", statut: "État" });
  assert.equal(JSON.stringify(api), JSON.stringify({ "Référence externe": "numero", "État": "statut" }));
  const ui = fromSourceMapping(api, ["Référence externe", "État"], fields);
  assert.equal(ui.numero, "Référence externe");
  assert.equal(ui.statut, "État");
});

test("missing, duplicated and legacy-inverted mappings are rejected", () => {
  assert.throws(() => assertUniqueHeaders(["Référence", " référence "]));
  assert.throws(() => toSourceMapping({ numero: "Identifiant", statut: " identifiant " }));
  assert.throws(() => toSourceMapping({ statut: "État" }));
  assert.throws(() => fromSourceMapping({ numero: "Référence externe" }, ["Référence externe"], fields));
  assert.throws(() => fromSourceMapping({ "Référence externe": "numero", "Autre": "numero" }, ["Référence externe", "Autre"], fields));
});
