const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const ts = require("typescript");
const {execFileSync} = require("node:child_process");

test("token refresh retries the original tenant and preserves the import reference", async () => {
  const source = fs.readFileSync(path.join(__dirname, "../src/lib/api-client.ts"), "utf8");
  const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText;
  const token = `x.${Buffer.from(JSON.stringify({ sub: "admin-a", role: "super_admin" })).toString("base64url")}.x`;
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

test("refresh never retries under a different identity or a replaced refresh token", async () => {
  const source = fs.readFileSync(path.join(__dirname, "../src/lib/api-client.ts"), "utf8");
  const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText;
  const token = (sub) => `x.${Buffer.from(JSON.stringify({sub, role: "admin_tenant", tenant_id: "tenant-a"})).toString("base64url")}.x`;
  for (const mode of ["different-user", "replaced-refresh", "replaced-access"]) {
    let currentAccess = token("admin-a"), currentRefresh = "refresh-a", loggedOut = false, writes = 0, protectedCalls = 0;
    const context = {exports: {}, Headers, FormData, URLSearchParams, Response,
      atob: (value) => Buffer.from(value, "base64").toString("binary"), window: {},
      sessionStorage: {getItem: () => null},
      fetch: async (url) => {
        if (url.endsWith("/auth/refresh")) {
          if (mode === "replaced-refresh") currentRefresh = "other-tab";
          if (mode === "replaced-access") currentAccess = token("admin-b");
          return Response.json({access_token: token(mode === "different-user" ? "admin-b" : "admin-a"), refresh_token: "next"});
        }
        protectedCalls++;
        return new Response("", {status: 401});
      }};
    vm.runInNewContext(code, context);
    const client = new context.exports.ApiClient({baseUrl: "", getAccessToken: () => currentAccess,
      getRefreshToken: () => currentRefresh, setTokens: (access) => {writes++; currentAccess=access;},
      onAuthFailure: () => {loggedOut=true;}});
    await assert.rejects(client.get("/contacts"), error => error.status === 401);
    assert.equal(protectedCalls, 1);
    assert.equal(writes, 0);
    assert.equal(loggedOut, mode !== "replaced-access");
  }
});

test("refresh accepts compatible JWTs produced by the backend token issuer", async () => {
  const script = `import json,uuid\nfrom app.services.auth.jwt import JWTManager\na=uuid.UUID('12345678-1234-1234-1234-123456789abc')\nt=uuid.UUID('abcdefab-cdef-abcd-efab-cdefabcdefab')\nprint(json.dumps([JWTManager.create_access_token(a,'admin_tenant',t)[0],JWTManager.create_access_token(a,'admin_tenant',t)[0]]))`;
  const tokens = JSON.parse(execFileSync("python", ["-c", script], {
    cwd: path.join(__dirname,"../../backend"), encoding: "utf8",
    env: {...process.env, POSTGRES_PASSWORD:"fixture", REDIS_PASSWORD:"fixture", MINIO_ROOT_PASSWORD:"fixture", JWT_SECRET_KEY:"fixture-signing-key-for-tests-only"},
  }));
  const source = fs.readFileSync(path.join(__dirname,"../src/lib/api-client.ts"),"utf8");
  const code = ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.CommonJS}}).outputText;
  let access=tokens[0], calls=0;
  const context={exports:{},Headers,FormData,URLSearchParams,Response,atob:value=>Buffer.from(value,"base64").toString("binary"),window:{},sessionStorage:{getItem:()=>null},
    fetch:async url=>url.endsWith('/auth/refresh')?Response.json({access_token:tokens[1],refresh_token:'rotated'}):(++calls===1?new Response('',{status:401}):Response.json({ok:true}))};
  vm.runInNewContext(code,context);
  const client=new context.exports.ApiClient({baseUrl:'',getAccessToken:()=>access,getRefreshToken:()=> 'fixture-refresh',setTokens:a=>{access=a},onAuthFailure:()=>{throw Error('unexpected logout')}});
  const result=await client.get('/contacts');
  assert.equal(result.ok,true);assert.equal(calls,2);assert.equal(access,tokens[1]);
});
