const assert = require('node:assert/strict');
const http = require('node:http');
const path = require('node:path');
const {test} = require('node:test');
const esbuild = require('esbuild');
const {chromium} = require('playwright');

test('document approval requires a new explicit authorization', async () => {
  const entry = `import React from 'react'; import {createRoot} from 'react-dom/client'; import {DocumentTable} from './src/app/(dashboard)/kb/components/document-table'; window.fixture={tenant:'A',changeDuringDispatch:false,delayDownload:false,downloadRelease:null,complete:null,created:0,mutations:0,errors:[],successes:[]}; URL.createObjectURL=()=>{window.fixture.created++;return 'blob:fixture'}; createRoot(document.getElementById('root')).render(<DocumentTable/>);`;
  const mocks = {
    auth: `export const useAuth=()=>({admin:{id:'actor',role:'admin_tenant'}}); export const useApiClient=()=>({getTenantId:()=>window.fixture.tenant,download:()=>window.fixture.delayDownload?new Promise(resolve=>window.fixture.downloadRelease=()=>resolve(new Blob(['fixture']))):Promise.resolve(new Blob(['fixture']))});`,
    documents: `const d={id:'doc-a',title:'Document A',file_path:'fixture.txt',status:'pending_validation',language:'fr',created_at:'2026-11-25T00:00:00Z',source_authority:'ONSSA',source_reference:'Guide',source_version:'v1',chunk_count:0}; export const useDocuments=()=>({data:{items:[d],total:1}}); export const useDocumentCategories=()=>({data:[]}); export const useDocumentAiEvidence=()=>({}); export const useDocumentAiReview=()=>({data:{state:'missing',enforcement_active:false}}); export const useReviewDocumentAi=()=>({}); export const useRevokeDocumentAi=()=>({}); const action=()=>({mutate:(value,options)=>{if(window.fixture.changeDuringDispatch)window.fixture.tenant='B';if(value.contextIsCurrent()){window.fixture.mutations++;window.fixture.complete=()=>options.onSuccess()}else window.prevented=true},isPending:false}); export const useDeleteDocument=action; export const useReindexDocument=action; export const useValidateDocument=()=>({mutate:(value,options)=>{if(window.fixture.changeDuringDispatch)window.fixture.tenant='B';if(value.contextIsCurrent()){window.approval=value;window.fixture.complete=()=>options.onSuccess()}else window.prevented=true},isPending:false});`,
    toast: `export const toast={success:(message)=>window.fixture.successes.push(message),error:(message)=>window.fixture.errors.push(message)};`,
  };
  const aliases={'@/hooks/use-documents':'documents','@/hooks/use-auth':'auth','sonner':'toast'};
  const bundle=await esbuild.build({stdin:{contents:entry,resolveDir:path.join(__dirname,'..'),loader:'tsx'},bundle:true,write:false,platform:'browser',jsx:'automatic',tsconfig:path.join(__dirname,'../tsconfig.json'),nodePaths:process.env.NODE_PATH?[process.env.NODE_PATH]:[],plugins:[{name:'fixtures',setup(build){
    build.onResolve({filter:/^(sonner|@\/hooks\/use-documents|@\/hooks\/use-auth)$/},args=>({path:aliases[args.path],namespace:'fixture'}));
    build.onLoad({filter:/.*/,namespace:'fixture'},args=>({contents:mocks[args.path],loader:'tsx',resolveDir:path.join(__dirname,'..')}));
  }}]});
  const js=bundle.outputFiles[0].text.replaceAll('</script','<\\/script');
  const server=http.createServer((req,res)=>{res.writeHead(200,{'Content-Type':'text/html'});res.end(`<div id="root"></div><script>${js}</script>`)});
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve)); let browser;
  try {
    browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH&&{executablePath:process.env.CHROME_PATH})});
    const page=await browser.newPage(); await page.goto(`http://127.0.0.1:${server.address().port}`);
    const row=page.getByRole('row').filter({hasText:'Document A'});
    await row.getByRole('button').click();
    await page.getByRole('menuitem',{name:'Valider et indexer'}).click();
    const dialog=page.getByRole('dialog'); const button=dialog.getByRole('button',{name:'Valider et indexer'});
    assert.equal(await button.isDisabled(),true);
    await dialog.getByRole('checkbox').check(); assert.equal(await button.isDisabled(),true);
    await dialog.getByRole('button',{name:'Télécharger le fichier'}).click();
    await button.waitFor({state:'visible'}); await page.waitForFunction(()=>![...document.querySelectorAll('[role="dialog"] button')].find(b=>b.textContent.includes('Valider et indexer'))?.disabled);
    assert.equal(await button.isEnabled(),true);
    await page.keyboard.press('Escape');
    await row.getByRole('button').click(); await page.getByRole('menuitem',{name:'Valider et indexer'}).click();
    assert.equal(await page.getByRole('dialog').getByRole('button',{name:'Valider et indexer'}).isDisabled(),true);
    await page.getByRole('dialog').getByRole('checkbox').check();
    assert.equal(await page.getByRole('dialog').getByRole('button',{name:'Valider et indexer'}).isDisabled(),true);
    await page.getByRole('dialog').getByRole('button',{name:'Télécharger le fichier'}).click();
    await page.waitForFunction(()=>![...document.querySelectorAll('[role="dialog"] button')].find(b=>b.textContent.includes('Valider et indexer'))?.disabled);
    await page.evaluate(()=>{window.fixture.tenant='B'});
    await page.getByRole('dialog').getByRole('button',{name:'Valider et indexer'}).click();
    assert.equal(await page.evaluate(()=>window.approval),undefined);
    await page.evaluate(()=>{window.fixture.tenant='A';window.fixture.changeDuringDispatch=true});
    await page.getByRole('dialog').getByRole('button',{name:'Valider et indexer'}).click();
    assert.equal(await page.evaluate(()=>window.prevented),true);
    assert.equal(await page.evaluate(()=>window.approval),undefined);
    await page.evaluate(()=>{window.fixture.tenant='A';window.fixture.changeDuringDispatch=false});
    await page.getByRole('dialog').getByRole('button',{name:'Valider et indexer'}).click();
    assert.equal(await page.evaluate(()=>window.approval.externalAiAuthorized),true);
    assert.equal(await page.evaluate(()=>window.approval.document.id),'doc-a');
    assert.match(await page.evaluate(()=>window.approval.reviewedFileSha256),/^[0-9a-f]{64}$/);
    const downloadsBefore=await page.evaluate(()=>window.fixture.created);
    await page.evaluate(()=>{window.fixture.delayDownload=true});
    await page.getByRole('dialog').getByRole('button',{name:'Télécharger le fichier'}).click();
    await page.waitForFunction(()=>window.fixture.downloadRelease!==null);
    await page.evaluate(()=>{window.fixture.tenant='B';window.fixture.downloadRelease()});
    await page.waitForFunction(()=>window.fixture.errors.some(x=>x.includes('pendant le téléchargement')));
    assert.equal(await page.evaluate(()=>window.fixture.created),downloadsBefore);
    await page.reload();
    await page.getByRole('row').filter({hasText:'Document A'}).getByRole('button').click();
    await page.getByRole('menuitem',{name:'Valider et indexer'}).click();
    await page.getByRole('dialog').getByRole('checkbox').check();
    await page.getByRole('dialog').getByRole('button',{name:'Télécharger le fichier'}).click();
    await page.waitForFunction(()=>![...document.querySelectorAll('[role="dialog"] button')].find(b=>b.textContent.includes('Valider et indexer'))?.disabled);
    await page.getByRole('dialog').getByRole('button',{name:'Valider et indexer'}).click();
    await page.evaluate(()=>{window.fixture.tenant='B';window.fixture.complete()});
    assert.deepEqual(await page.evaluate(()=>window.fixture.successes),["Validation terminée dans l’institution sélectionnée au départ."]);
    for (const name of ['Supprimer','Réindexer']) {
      await page.reload();
      await page.getByRole('row').filter({hasText:'Document A'}).getByRole('button').click();
      await page.evaluate(()=>{window.fixture.tenant='B'});
      await page.getByRole('menuitem',{name}).click();
      assert.equal(await page.evaluate(()=>window.fixture.mutations),0);
      await page.reload();
      await page.getByRole('row').filter({hasText:'Document A'}).getByRole('button').click();
      await page.evaluate(()=>{window.fixture.changeDuringDispatch=true});
      await page.getByRole('menuitem',{name}).click();
      assert.equal(await page.evaluate(()=>window.prevented),true);
      assert.equal(await page.evaluate(()=>window.fixture.mutations),0);
    }
  } finally { if(browser) await browser.close(); await new Promise(resolve=>server.close(resolve)); }
});
