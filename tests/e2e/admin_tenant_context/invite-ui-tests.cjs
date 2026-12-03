// Real invitation form in jsdom with synthetic controls, hook and identity.
// No server, browser, credentials or real users are involved.
const path = require("node:path");
const Module = require("node:module");
const assert = require("node:assert/strict");
const root = path.resolve(__dirname, "../../..");
const deps = process.env.ADMIN_UI_TEST_DEPS;
if (!deps) throw new Error("Set ADMIN_UI_TEST_DEPS to local test dependencies");
const requireTest = Module.createRequire(path.join(deps, "test.cjs"));
const { JSDOM } = requireTest("jsdom");
const dom = new JSDOM("<!doctype html><html><body></body></html>", { url: "https://fixture.example/" });
global.window = dom.window;
global.document = dom.window.document;
global.HTMLElement = dom.window.HTMLElement;
global.HTMLInputElement = dom.window.HTMLInputElement;
global.Event = dom.window.Event;
Object.defineProperty(global, "navigator", { value: dom.window.navigator, configurable: true });
const React = requireTest("react");
const { build } = requireTest("esbuild");
const { render, fireEvent, screen, waitFor, act, cleanup } = requireTest("@testing-library/react");

async function main() {
  const result = await build({
    entryPoints: [path.join(root, "frontend/src/app/(dashboard)/users/components/invite-dialog.tsx")],
    bundle: true, write: false, platform: "node", format: "cjs", jsx: "automatic",
    external: ["react", "react/jsx-runtime"],
    plugins: [{ name: "fixtures", setup(b) {
      b.onResolve({ filter: /^(lucide-react|sonner|@\/components\/ui\/.*|@\/hooks\/use-users|@\/hooks\/use-auth|@\/lib\/api-client)$/ },
        (args) => ({ path: args.path, namespace: "fixture" }));
      b.onLoad({ filter: /.*/, namespace: "fixture" }, (args) => {
        let contents;
        if (args.path === "lucide-react") contents = "exports.Loader2=()=>null;";
        else if (args.path === "sonner") contents = "exports.toast={success:(...x)=>globalThis.fixture.toasts.push(x),error:(...x)=>globalThis.fixture.errors.push(x)};";
        else if (args.path === "@/hooks/use-auth") contents = "exports.useApiClient=()=>globalThis.fixture.api;exports.useAuth=()=>({admin:{id:'actor-a'}});";
        else if (args.path === "@/hooks/use-users") contents = "exports.useCreateAdmin=()=>({isPending:false,mutate:(v,c)=>globalThis.fixture.mutations.push({v,c})});";
        else if (args.path === "@/lib/api-client") contents = "exports.ApiError=class ApiError extends Error {};";
        else {
          const name = args.path.split("/").pop();
          const names = {
            button: ["Button"], input: ["Input"], label: ["Label"],
            dialog: ["Dialog", "DialogContent", "DialogDescription", "DialogFooter", "DialogHeader", "DialogTitle"],
            select: ["Select", "SelectContent", "SelectItem", "SelectTrigger", "SelectValue"],
          }[name];
          if (!names) throw new Error(`Unknown fixture ${args.path}`);
          contents = "const R=require('react');\n" + names.map((n) => {
            if (n === "Input") return "exports.Input=R.forwardRef((p,ref)=>R.createElement('input',{...p,ref}));";
            if (n === "Select") return "exports.Select=({children,onValueChange})=>R.createElement('div',null,children,R.createElement('button',{type:'button',onClick:()=>onValueChange('viewer')},'Choisir rôle test'));";
            if (n === "Dialog") return "exports.Dialog=({open,children})=>open?R.createElement('div',null,children):null;";
            const tag = n === "Button" ? "button" : n === "Label" ? "label" : "div";
            return `exports.${n}=({children,onClick,type,disabled,htmlFor})=>R.createElement('${tag}',{onClick,type,disabled,htmlFor},children);`;
          }).join("\n");
        }
        return { contents, loader: "js" };
      });
    }}],
  });
  const compiled = new Module(path.join(deps, "admin-invite-fixture.cjs"));
  compiled.filename = path.join(deps, "admin-invite-fixture.cjs");
  compiled.paths = Module._nodeModulePaths(deps);
  compiled._compile(result.outputFiles[0].text, compiled.filename);
  const { InviteDialog } = compiled.exports;

  let tenant = "tenant-a";
  let actor = "actor-a";
  global.fixture = { api: { getTenantId: () => tenant, getActorId: () => actor },
                     toasts: [], errors: [], mutations: [], closes: [] };
  const onOpenChange = (value) => global.fixture.closes.push(value);
  const context = { tenantId: "tenant-a", actorId: "actor-a" };
  const component = render(React.createElement(InviteDialog, { open: true, onOpenChange, context }));
  fireEvent.change(screen.getByLabelText("Email"), { target: { value: "fixture@example.test" } });
  fireEvent.change(screen.getByLabelText("Nom complet"), { target: { value: "Fixture" } });
  fireEvent.change(screen.getByLabelText("Mot de passe initial"), { target: { value: "FixtureOnly123!" } });
  fireEvent.click(screen.getByRole("button", { name: "Choisir rôle test" }));
  tenant = "tenant-b";
  fireEvent.click(screen.getByRole("button", { name: "Inviter" }));
  await waitFor(() => assert.equal(global.fixture.errors.length, 1));
  assert.equal(global.fixture.mutations.length, 0);
  tenant = "tenant-a";
  actor = "actor-b";
  fireEvent.click(screen.getByRole("button", { name: "Inviter" }));
  await waitFor(() => assert.equal(global.fixture.errors.length, 2));
  assert.equal(global.fixture.mutations.length, 0);
  actor = "actor-a";
  fireEvent.click(screen.getByRole("button", { name: "Inviter" }));
  await waitFor(() => assert.equal(global.fixture.mutations.length, 1));
  assert.equal(global.fixture.mutations[0].v.context.tenantId, "tenant-a");
  tenant = "tenant-b";
  act(() => global.fixture.mutations[0].c.onSuccess());
  assert(!JSON.stringify(global.fixture.toasts).includes("fixture@example.test"));
  assert.equal(global.fixture.closes.length, 0);
  component.rerender(React.createElement(InviteDialog, { open: true, onOpenChange,
                                                      context: { tenantId: "tenant-b", actorId: "actor-a" } }));
  await waitFor(() => assert.equal(screen.getByLabelText("Email").value, ""));
  cleanup();
  console.log("ADMIN_INVITATION_CONTEXT_UI_FIXTURES_OK");
}

main().catch((error) => { console.error(error); process.exitCode = 1; });
