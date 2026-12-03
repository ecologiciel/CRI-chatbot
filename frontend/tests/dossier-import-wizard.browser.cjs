/* Real browser and wizard, with a synthetic HTTP API and mapping selector. */
const assert = require("node:assert/strict");
const http = require("node:http");
const path = require("node:path");
const { test } = require("node:test");
const esbuild = require("esbuild");
const { chromium } = require("playwright");

const entry = `
import React from 'react';
import {createRoot} from 'react-dom/client';
import {QueryClient,QueryClientProvider} from '@tanstack/react-query';
import {ImportWizard} from './src/app/(dashboard)/dossiers/components/import-wizard';
window.fixture={tenant:'tenant-a',actor:'actor-a',messages:[]};
const client=new QueryClient({defaultOptions:{queries:{retry:false},mutations:{retry:false}}});
createRoot(document.getElementById('root')).render(<QueryClientProvider client={client}><ImportWizard open={true} onOpenChange={()=>{}}/></QueryClientProvider>);
`;
const mocks = {
  auth: `
async function request(path, options={}) { const headers=new Headers(options.headers); headers.set('X-Fixture-Tenant',window.fixture.tenant); const response=await fetch('/fixture'+path,{...options,headers}); if(!response.ok) throw new Error('fixture error'); return response.json(); }
const api={getTenantId:()=>window.fixture.tenant,
  get:(path,params)=>request(path+(params?'?'+new URLSearchParams(Object.entries(params).filter(([,v])=>v!==undefined)) : '')),
  post:(path,body)=>request(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}),
  upload:(path,body,headers)=>request(path,{method:'POST',body,headers})};
export function useApiClient(){return api} export function useAuth(){return {admin:{id:window.fixture.actor}}}
`,
  dialog: `import React from 'react'; export function Dialog({open,children}){return open?<div>{children}</div>:null}; export const DialogContent=({children})=><div>{children}</div>; export const DialogDescription=DialogContent,DialogFooter=DialogContent,DialogHeader=DialogContent,DialogTitle=DialogContent;`,
  button: `import React from 'react'; export function Button({children,variant,size,...props}){return <button {...props}>{children}</button>}`,
  progress: `import React from 'react'; export function Progress(){return <div/>}`,
  badge: `import React from 'react'; export function Badge({children}){return <span>{children}</span>}`,
  mapping: `import React,{useEffect} from 'react'; export function ImportMappingStep({onMappingChange}){useEffect(()=>{onMappingChange({numero:'Référence externe',statut:'État personnalisé'})},[]);return <div>Mapping synthétique</div>}`,
  toast: `export const toast={success:(m)=>window.fixture.messages.push(m),error:(m)=>window.fixture.messages.push(m)}`,
};

async function bundle() {
  const aliases = {"@/hooks/use-auth":"auth", "@/components/ui/dialog":"dialog", "@/components/ui/button":"button", "@/components/ui/progress":"progress", "@/components/ui/badge":"badge", "./import-mapping-step":"mapping", "sonner":"toast"};
  const result = await esbuild.build({
    stdin:{contents:entry,resolveDir:path.join(__dirname,".."),loader:"tsx"}, bundle:true,write:false,platform:"browser",jsx:"automatic",
    nodePaths:process.env.NODE_PATH?process.env.NODE_PATH.split(path.delimiter):[],
    plugins:[{name:"mocks",setup(build){
      build.onResolve({filter:/^(sonner|@\/hooks\/use-auth|@\/components\/ui\/(dialog|button|progress|badge)|\.\/import-mapping-step)$/},(args)=>({path:aliases[args.path],namespace:"mock"}));
      build.onLoad({filter:/.*/,namespace:"mock"},(args)=>({contents:mocks[args.path],loader:"tsx",resolveDir:path.join(__dirname,"..")}));
    }}],
  });
  return result.outputFiles[0].text;
}

test("wizard sends canonical mapping and retries an interrupted request with the same reference", async () => {
  const js = await bundle();
  let configPosts=0, uploadPosts=0;
  const attempts=[];
  const server=http.createServer(async(req,res)=>{
    if(!req.url.startsWith('/fixture/')){res.writeHead(200,{'Content-Type':'text/html'});return res.end(`<div id="root"></div><script>${js.replaceAll('</script','<\\/script')}</script>`)}
    if(req.method==='POST' && req.url==='/fixture/dossiers/sync-configs'){
      let raw='';for await(const chunk of req) raw+=chunk;configPosts++;const body=JSON.parse(raw);
      assert.deepEqual(body.column_mapping,{'Référence externe':'numero','État personnalisé':'statut'});
      res.writeHead(200,{'Content-Type':'application/json'});return res.end(JSON.stringify({id:'config-a'}));
    }
    if(req.method==='POST' && req.url.startsWith('/fixture/dossiers/import-requests')){
      uploadPosts++;for await(const _chunk of req){} res.writeHead(202,{'Content-Type':'application/json'});return res.end(JSON.stringify({id:'request-a',state:'queued'}));
    }
    let value={items:[],total:0,page:1,page_size:5};
    if(req.url.startsWith('/fixture/dossiers/import-capabilities')) value={durable_mode:true,intake_configured:true};
    else if(req.url.startsWith('/fixture/dossiers/sync-configs')) value=[];
    else if(req.url.startsWith('/fixture/dossiers/import-requests/')) value={id:'request-a',state:'queued'};
    res.writeHead(200,{'Content-Type':'application/json'});res.end(JSON.stringify(value));
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  let browser;
  try {
    browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH&&{executablePath:process.env.CHROME_PATH})});
    const context=await browser.newContext();const page=await context.newPage();let lost=true;
    await page.route('**/fixture/dossiers/import-requests?*',async(route)=>{
      if(route.request().method()!=='POST')return route.continue();
      attempts.push({key:route.request().headers()['idempotency-key'],url:route.request().url()});
      if(lost){lost=false;await route.fetch();return route.abort('failed')};return route.continue();
    });
    const url=`http://127.0.0.1:${server.address().port}`;
    const choose=async()=>{await page.locator('input[type=file]').setInputFiles({name:'fixture.csv',mimeType:'text/csv',buffer:Buffer.from('Référence externe,État personnalisé\nD-1,valide\n')});await page.getByText('Mapping synthétique').waitFor();await page.getByRole('button',{name:"Lancer l'import"}).waitFor({state:'visible'});};
    await page.goto(url);await choose();await page.getByRole('button',{name:"Lancer l'import"}).click();
    await page.waitForFunction(()=>window.fixture.messages.some(m=>m.includes('non confirmé')));
    assert.equal(configPosts,1);assert.equal(attempts.length,1);assert.ok(attempts[0].key);
    assert.equal(await page.evaluate(()=>Object.values(sessionStorage).some(v=>v.includes('D-1'))),false);
    await page.reload();await choose();await page.getByRole('button',{name:"Lancer l'import"}).click();
    await page.getByText('Demande en attente de traitement').waitFor({timeout:10000});
    assert.equal(configPosts,1);assert.equal(attempts.length,2);assert.equal(attempts[1].key,attempts[0].key);
    assert.ok(attempts[1].url.includes('sync_config_id=config-a'));assert.equal(uploadPosts,2);
    await context.close();
  } finally {if(browser)await browser.close();await new Promise(resolve=>server.close(resolve));}
});

test("completed durable import displays rejected rows instead of a success-only result", async () => {
  const js = await bundle();
  const server = http.createServer(async (req, res) => {
    if (!req.url.startsWith('/fixture/')) {
      res.writeHead(200, {'Content-Type':'text/html'});
      return res.end(`<div id="root"></div><script>${js.replaceAll('</script','<\\/script')}</script>`);
    }
    let value = {items:[],total:0,page:1,page_size:5};
    if (req.method === 'POST' && req.url === '/fixture/dossiers/sync-configs') {
      for await (const _ of req) {} value = {id:'config-a'};
    } else if (req.method === 'POST' && req.url.startsWith('/fixture/dossiers/import-requests')) {
      for await (const _ of req) {} value = {id:'request-a',state:'queued'};
    } else if (req.url.startsWith('/fixture/dossiers/import-capabilities')) {
      value = {durable_mode:true,intake_configured:true};
    } else if (req.url.startsWith('/fixture/dossiers/sync-configs')) {
      value = [];
    } else if (req.url.startsWith('/fixture/dossiers/import-requests/')) {
      value = {id:'request-a',state:'completed',outcome_code:'imported',sync_log_id:'log-a'};
    } else if (req.url === '/fixture/dossiers/sync-logs/log-a') {
      value = {id:'log-a',status:'completed',rows_total:2,rows_imported:1,rows_updated:0,rows_errored:1,
        error_details:{errors:[{row:3,field:'phone',error:'Numéro de téléphone invalide'}]}};
    }
    res.writeHead(200, {'Content-Type':'application/json'}); res.end(JSON.stringify(value));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  let browser;
  try {
    browser = await chromium.launch({headless:true,...(process.env.CHROME_PATH && {executablePath:process.env.CHROME_PATH})});
    const page = await browser.newPage();
    await page.goto(`http://127.0.0.1:${server.address().port}`);
    await page.locator('input[type=file]').setInputFiles({name:'fixture.csv',mimeType:'text/csv',buffer:Buffer.from('Référence externe,État personnalisé\nD-1,valide\n')});
    await page.getByText('Mapping synthétique').waitFor();
    await page.getByRole('button',{name:"Lancer l'import"}).click();
    await page.getByText('Import terminé avec des erreurs').waitFor({timeout:10000});
    await page.getByText('Ligne 3 : Numéro de téléphone invalide').waitFor();
    assert.equal(await page.getByText("Vérifiez les lignes signalées avant toute nouvelle tentative.").count(), 1);
  } finally { if (browser) await browser.close(); await new Promise(resolve => server.close(resolve)); }
});

for (const durable of [false, true]) {
  for (const switchPoint of ["before-submit", "during-config"]) {
    test(`wizard blocks a ${durable ? "durable" : "legacy"} import when tenant changes ${switchPoint}`, async () => {
      const js = await bundle();
      let configPosts = 0, uploadPosts = 0, uploadTenant, releaseConfig;
      const server = http.createServer(async (req, res) => {
        if (!req.url.startsWith('/fixture/')) {
          res.writeHead(200, {'Content-Type':'text/html'});
          return res.end(`<div id="root"></div><script>${js.replaceAll('</script','<\\/script')}</script>`);
        }
        let value = {items:[],total:0,page:1,page_size:5};
        if (req.method === 'POST' && req.url === '/fixture/dossiers/sync-configs') {
          for await (const _ of req) {}
          configPosts++;
          await new Promise(resolve => { releaseConfig = resolve; });
          value = {id:'config-a'};
        } else if (req.method === 'POST' && req.url.startsWith('/fixture/dossiers/import')) {
          uploadPosts++; uploadTenant=req.headers['x-fixture-tenant']; for await (const _ of req) {}
          value = {id:'request-a',state:'queued',file_path:'fixture.csv'};
        } else if (req.url.startsWith('/fixture/dossiers/import-capabilities')) {
          value = {durable_mode:durable,intake_configured:true};
        } else if (req.url.startsWith('/fixture/dossiers/sync-configs')) value = [];
        res.writeHead(200, {'Content-Type':'application/json'}); res.end(JSON.stringify(value));
      });
      await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));let browser;
      try {
        browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH&&{executablePath:process.env.CHROME_PATH})});
        const page=await browser.newPage();
        await page.goto(`http://127.0.0.1:${server.address().port}`);
        await page.locator('input[type=file]').setInputFiles({name:'fixture.csv',mimeType:'text/csv',buffer:Buffer.from('a,b\n1,2\n')});
        await page.getByText('Mapping synthétique').waitFor();
        if (switchPoint === 'before-submit') await page.evaluate(()=>{window.fixture.tenant='tenant-b'});
        await page.getByRole('button',{name:"Lancer l'import"}).click();
        const expectOldUpload = process.env.EXPECT_BASELINE_LEAK === "1" && (switchPoint === "before-submit" || !durable);
        if (switchPoint === 'during-config' || expectOldUpload) {
          await new Promise((resolve,reject)=>{
            const deadline=Date.now()+5000;
            const check=()=>{if(releaseConfig)return resolve();if(Date.now()>deadline)return reject(new Error('No config request'));setTimeout(check,25)};
            check();
          });
          if (switchPoint === 'during-config') await page.evaluate(()=>{window.fixture.tenant='tenant-b'});
          releaseConfig();
        }
        if (expectOldUpload) {
          await new Promise((resolve,reject)=>{
            const deadline=Date.now()+5000;
            const check=()=>{if(uploadPosts)return resolve();if(Date.now()>deadline)return reject(new Error('No baseline upload'));setTimeout(check,25)};
            check();
          });
          assert.equal(uploadTenant,'tenant-b');
          return;
        }
        await page.waitForFunction(()=>window.fixture.messages.some(m=>m.includes('non confirmé')||m.includes('institution a changé')));
        assert.equal(uploadPosts,0);
        assert.equal(configPosts,switchPoint==='before-submit'?0:1);
      } finally {
        if (releaseConfig) releaseConfig();
        if(browser)await browser.close();
        await new Promise(resolve=>server.close(resolve));
      }
    });
  }
}
