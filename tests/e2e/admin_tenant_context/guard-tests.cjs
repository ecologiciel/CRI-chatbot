// Execute the real hook and tenant guard with synthetic API and query adapters.
// This is not a browser test and does not exercise server authorization.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { execFileSync } = require("node:child_process");

const root = path.resolve(__dirname, "../../..");
const ts = require(path.join(root, "frontend/node_modules/typescript"));

function load(file, dependencies, globals = {}, source = null) {
  const code = source ?? fs.readFileSync(path.join(root, file), "utf8");
  const compiled = ts.transpileModule(code, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText;
  const module = { exports: {} };
  const fakeRequire = (name) => {
    if (!(name in dependencies)) throw new Error(`Unexpected import: ${name}`);
    return dependencies[name];
  };
  vm.runInNewContext(compiled, { module, exports: module.exports, require: fakeRequire, Error, Promise, atob, ...globals });
  return module.exports;
}

async function main() {
  const { ApiClient } = load("frontend/src/lib/api-client.ts", {});
  let token = `x.${Buffer.from(JSON.stringify({ sub: "actor-a" })).toString("base64url")}.x`;
  const realClient = new ApiClient({ getAccessToken: () => token });
  assert.equal(realClient.getActorId(), "actor-a");
  token = `x.${Buffer.from(JSON.stringify({ sub: "actor-b" })).toString("base64url")}.x`;
  assert.equal(realClient.getActorId(), "actor-b");
  token = "invalid";
  assert.equal(realClient.getActorId(), null);

  let tenant = "tenant-a";
  let actor = "actor-a";
  const requests = [];
  let finish;
  const api = {
    getTenantId: () => tenant,
    getActorId: () => actor,
    get: () => new Promise((resolve) => { finish = resolve; }),
    post: async (...args) => { requests.push(["post", ...args]); return {}; },
    patch: async (...args) => { requests.push(["patch", ...args]); return {}; },
    del: async (...args) => { requests.push(["delete", ...args]); return {}; },
  };
  const tenantQuery = load("frontend/src/lib/tenant-query.ts", {});
  const dependencies = {
    "@tanstack/react-query": {
      useQuery: (value) => value,
      useMutation: (value) => value,
      useQueryClient: () => ({ invalidateQueries() {} }),
    },
    "@/hooks/use-auth": { useApiClient: () => api, useAuth: () => ({ admin: { id: "actor-a", role: "super_admin" } }) },
    "@/lib/tenant-query": tenantQuery,
  };
  const hooks = load("frontend/src/hooks/use-users.ts", dependencies);

  const query = hooks.useAdmins();
  assert.equal(query.enabled, true);
  const pending = query.queryFn();
  tenant = "tenant-b";
  finish({ items: [{ full_name: "fixture-private" }] });
  await assert.rejects(pending, /contexte/);

  tenant = "tenant-a";
  const makeContext = () => ({ tenantId: "tenant-a", actorId: "actor-a", isCurrent: () => true });
  const create = hooks.useCreateAdmin();
  const update = hooks.useUpdateAdmin();
  const deactivate = hooks.useDeactivateAdmin();
  const payload = { email: "fixture@example.test", password: "fixture-only", full_name: "Fixture", role: "viewer" };
  const oldSource = execFileSync("git", ["show", "792c315841197fbe1ca03ef276ee2e148d268288:frontend/src/hooks/use-users.ts"], { cwd: root, encoding: "utf8" });
  const oldHooks = load("frontend/src/hooks/use-users.ts", dependencies,
    { sessionStorage: { getItem: () => tenant } }, oldSource);
  tenant = "tenant-b";
  await oldHooks.useCreateAdmin().mutationFn(payload);
  assert.equal(requests[0][2].tenant_id, "tenant-b"); // Form opened for A, request targets B.
  requests.length = 0;
  tenant = "tenant-b";
  assert.throws(() => create.mutationFn({ data: payload, context: makeContext() }), /changé/);
  assert.throws(() => update.mutationFn({ id: "fixture", data: { role: "viewer" }, context: makeContext() }), /changé/);
  assert.throws(() => deactivate.mutationFn({ adminId: "fixture", context: makeContext() }), /changé/);
  assert.equal(requests.length, 0);

  tenant = "tenant-a";
  actor = "actor-b";
  assert.throws(() => create.mutationFn({ data: payload, context: makeContext() }), /changé/);
  actor = "actor-a";
  assert.throws(() => create.mutationFn({ data: payload, context: { ...makeContext(), isCurrent: () => false } }), /changé/);
  assert.equal(requests.length, 0);
  await create.mutationFn({ data: payload, context: makeContext() });
  assert.equal(requests.length, 1);
  assert.equal(requests[0][2].tenant_id, "tenant-a");
  await update.mutationFn({ id: "fixture", data: { role: "viewer" }, context: makeContext() });
  await deactivate.mutationFn({ adminId: "fixture", context: makeContext() });
  assert.equal(requests[1][1], "/auth/admins/fixture?expected_tenant_id=tenant-a");
  assert.equal(requests[2][1], "/auth/admins/fixture?expected_tenant_id=tenant-a");
  console.log("ADMIN_TENANT_HOOK_SCENARIOS_OK");
}

main().catch((error) => { console.error(error); process.exitCode = 1; });
