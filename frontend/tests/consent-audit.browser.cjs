/* Isolated browser exercise: synthetic contacts and consent data only. */
const assert = require("node:assert/strict");
const http = require("node:http");
const path = require("node:path");
const { test } = require("node:test");
const esbuild = require("esbuild");
const { chromium } = require("playwright");

const entry = `
import React,{useState} from 'react';
import {createRoot} from 'react-dom/client';
import {QueryClient,QueryClientProvider} from '@tanstack/react-query';
import {ConsentAuditPanel} from './src/app/(dashboard)/contacts/components/consent-audit-panel';
window.fixture={tenant:'A',posts:[]};
function App(){const [open,setOpen]=useState(true);return <QueryClientProvider client={new QueryClient()}><button onClick={()=>setOpen(v=>!v)}>Fermer ou ouvrir</button>{open&&<ConsentAuditPanel contactId="contact-a" tenantId="A"/>}</QueryClientProvider>}
createRoot(document.getElementById('root')).render(<App/>);
`;
const mock = `
export function useApiClient(){return {
 getTenantId:()=>window.fixture.tenant,
 get:async(path)=>path.endsWith('/reason')?{reason:'motif privé fictif'}:{items:[{id:'audit-a',timestamp:'2026-12-03T00:00:00Z',audit_state:'recorded',reason_state:'encrypted',previous_status:'pending',new_status:'opted_out'}],truncated:false},
 post:async(path,body)=>{window.fixture.posts.push({path,body});return {audit_reason_status:'key_unavailable'}}
}}`;

test("consent panel warns on unavailable reason and clears revealed data on close", async () => {
  const built = await esbuild.build({
    stdin: { contents: entry, resolveDir: path.join(__dirname, ".."), loader: "tsx" },
    bundle: true, write: false, platform: "browser", jsx: "automatic",
    nodePaths: process.env.NODE_PATH ? [process.env.NODE_PATH] : [],
    plugins: [{ name: "fixture-auth", setup(build) {
      build.onResolve({ filter: /^@\/hooks\/use-auth$/ }, () => ({ path: "auth", namespace: "fixture" }));
      build.onLoad({ filter: /.*/, namespace: "fixture" }, () => ({ contents: mock, loader: "tsx" }));
    } }],
  });
  const js = built.outputFiles[0].text.replaceAll("</script", "<\\/script");
  const server = http.createServer((_req, res) => {
    res.writeHead(200, { "Content-Type": "text/html" });
    res.end(`<div id="root"></div><script>${js}</script>`);
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  let browser;
  try {
    browser = await chromium.launch({ headless: true, ...(process.env.CHROME_PATH && { executablePath: process.env.CHROME_PATH }) });
    const page = await browser.newPage();
    await page.goto(`http://127.0.0.1:${server.address().port}`);
    await page.getByRole("button", { name: "Afficher le motif" }).click();
    await page.getByText("motif privé fictif").waitFor();
    await page.getByRole("button", { name: "Fermer ou ouvrir" }).click();
    assert.equal(await page.getByText("motif privé fictif").count(), 0);
    await page.getByRole("button", { name: "Fermer ou ouvrir" }).click();
    assert.equal(await page.getByText("motif privé fictif").count(), 0);
    await page.locator("#consent-status").selectOption("opted_out");
    await page.locator("#consent-reason").fill("motif de test");
    await page.getByRole("button", { name: "Enregistrer", exact: true }).click();
    await page.getByRole("status").filter({ hasText: /motif n’a pas été conservé/ }).waitFor();
    assert.equal(await page.locator("#consent-reason").inputValue(), "");
    assert.deepEqual(await page.evaluate(() => window.fixture.posts.map(x => x.body)), [{ new_status: "opted_out", reason: "motif de test" }]);
  } finally {
    if (browser) await browser.close();
    await new Promise(resolve => server.close(resolve));
  }
});
