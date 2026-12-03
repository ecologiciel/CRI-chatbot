// Real AdminsTable rendered in jsdom with synthetic hooks and controls.
// Requires the existing local test dependencies; not a browser or server test.
const path = require("node:path");
const Module = require("node:module");
const assert = require("node:assert/strict");

const root = path.resolve(__dirname, "../../..");
const deps = process.env.ADMIN_UI_TEST_DEPS;
if (!deps) throw new Error("Set ADMIN_UI_TEST_DEPS to the local test dependency directory");
const requireTest = Module.createRequire(path.join(deps, "test.cjs"));
const { JSDOM } = requireTest("jsdom");
const dom = new JSDOM("<!doctype html><html><body></body></html>", { url: "https://fixture.example/" });
global.window = dom.window;
global.document = dom.window.document;
global.HTMLElement = dom.window.HTMLElement;
Object.defineProperty(global, "navigator", { value: dom.window.navigator, configurable: true });
const React = requireTest("react");
const { build } = requireTest("esbuild");
const { render, fireEvent, screen, act, cleanup } = requireTest("@testing-library/react");

async function main() {
  const result = await build({
    entryPoints: [path.join(root, "frontend/src/app/(dashboard)/users/components/admins-table.tsx")],
    bundle: true, write: false, platform: "node", format: "cjs", jsx: "automatic",
    external: ["react", "react/jsx-runtime"],
    plugins: [{ name: "fixtures", setup(b) {
      b.onResolve({ filter: /^(lucide-react|sonner|@\/components\/ui\/.*|@\/hooks\/use-users|@\/hooks\/use-auth|\.\/role-badge)$/ },
        (args) => ({ path: args.path, namespace: "fixture" }));
      b.onLoad({ filter: /.*/, namespace: "fixture" }, (args) => {
        let contents;
        if (args.path === "lucide-react") {
          contents = "for (const k of ['Search','MoreHorizontal','Loader2','AlertCircle','RefreshCw','UserX','UserCheck','ShieldCheck']) exports[k]=()=>null;";
        } else if (args.path === "sonner") {
          contents = "exports.toast={success:(...x)=>globalThis.fixture.toasts.push(x),error:(...x)=>globalThis.fixture.errors.push(x)};";
        } else if (args.path === "@/hooks/use-auth") {
          contents = "exports.useApiClient=()=>globalThis.fixture.api; exports.useAuth=()=>({admin:{id:'actor-a'}});";
        } else if (args.path === "@/hooks/use-users") {
          contents = "exports.useAdmins=()=>({data:{items:[globalThis.fixture.target],total:1}}); for(const k of ['useUpdateAdmin','useDeactivateAdmin']) exports[k]=()=>({isPending:false,mutate:(v,c)=>globalThis.fixture.mutations.push({v,c})});";
        } else if (args.path === "./role-badge") {
          contents = "exports.RoleBadge=()=>null;";
        } else {
          const names = {
            input: ["Input"], badge: ["Badge"], button: ["Button"],
            select: ["Select", "SelectContent", "SelectItem", "SelectTrigger", "SelectValue"],
            table: ["Table", "TableBody", "TableCell", "TableHead", "TableHeader", "TableRow"],
            "dropdown-menu": ["DropdownMenu", "DropdownMenuContent", "DropdownMenuItem", "DropdownMenuSeparator", "DropdownMenuTrigger"],
          }[args.path.split("/").pop()];
          if (!names) throw new Error(`Unknown fixture ${args.path}`);
          contents = "const R=require('react');\n" + names.map((name) => {
            const tag = name === "DropdownMenuItem" || name === "Button" ? "button" : name === "Input" ? "input" : "div";
            return `exports.${name}=({children,onClick,disabled,placeholder,value,onChange})=>R.createElement('${tag}',{onClick,disabled,placeholder,value,onChange},children);`;
          }).join("\n");
        }
        return { contents, loader: "js" };
      });
    }}],
  });
  const compiled = new Module(path.join(deps, "admin-table-fixture.cjs"));
  compiled.filename = path.join(deps, "admin-table-fixture.cjs");
  compiled.paths = Module._nodeModulePaths(deps);
  compiled._compile(result.outputFiles[0].text, compiled.filename);
  const { AdminsTable } = compiled.exports;

  let tenant = "tenant-a";
  let actor = "actor-a";
  global.fixture = {
    api: { getTenantId: () => tenant, getActorId: () => actor },
    target: { id: "fixture-id", tenant_id: "tenant-a", full_name: "PRIVATE FIXTURE", email: "fixture@example.test",
              role: "viewer", is_active: true, last_login: null },
    errors: [], toasts: [], mutations: [],
  };
  render(React.createElement(AdminsTable));
  tenant = "tenant-b";
  fireEvent.click(screen.getByRole("button", { name: "Désactiver" }));
  assert.equal(global.fixture.mutations.length, 0);
  assert.equal(global.fixture.errors.length, 1);
  tenant = "tenant-a";
  actor = "actor-b";
  fireEvent.click(screen.getByRole("button", { name: "Désactiver" }));
  assert.equal(global.fixture.mutations.length, 0);
  actor = "actor-a";
  fireEvent.click(screen.getByRole("button", { name: "Désactiver" }));
  assert.equal(global.fixture.mutations.length, 1);
  tenant = "tenant-b";
  act(() => global.fixture.mutations[0].c.onSuccess());
  assert(!JSON.stringify(global.fixture.toasts).includes("PRIVATE FIXTURE"));
  cleanup();
  tenant = "tenant-a";
  global.fixture.target.tenant_id = "tenant-b";
  global.fixture.mutations = [];
  render(React.createElement(AdminsTable));
  fireEvent.click(screen.getByRole("button", { name: "Désactiver" }));
  assert.equal(global.fixture.mutations.length, 0);
  cleanup();
  console.log("ADMIN_TABLE_CONTEXT_UI_FIXTURES_OK");
}

main().catch((error) => { console.error(error); process.exitCode = 1; });
