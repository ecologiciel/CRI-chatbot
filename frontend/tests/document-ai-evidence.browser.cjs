const assert = require('node:assert/strict');
const http = require('node:http');
const path = require('node:path');
const {test} = require('node:test');
const esbuild = require('esbuild');
const {chromium} = require('playwright');

test('document evidence presents unknown, recorded and unavailable states without claiming current consent', async () => {
  const entry = `import React from 'react'; import {createRoot} from 'react-dom/client'; import {DocumentTable} from './src/app/(dashboard)/kb/components/document-table'; createRoot(document.getElementById('root')).render(<DocumentTable/>);`;
  const mocks = {
    auth: `export const useAuth=()=>({admin:{role:'admin_tenant'}}); export const useApiClient=()=>({download:async()=>new Blob(['fixture file'])});`,
    documents: `const d={id:'doc-a',title:'Document A',file_path:'kb/file.txt',status:'indexed',validated_at:'2026-11-25T00:00:00Z',language:'fr',created_at:'2026-11-25T00:00:00Z',chunk_count:1}; export const useDocuments=()=>({data:{items:[d],total:1}}); export const useDocumentCategories=()=>({data:[]}); export const useDocumentAiEvidence=()=>{const x=new URLSearchParams(location.search).get('state'); return x==='error'?{isError:true}:x==='loading'?{isLoading:true}:{data:{audit_event_found:x==='recorded'}}}; export const useDocumentAiReview=()=>({data:{state:new URLSearchParams(location.search).get('state')==='recorded'?'recorded':'missing',enforcement_active:false,provider:"gemini",allow_embedding:true,allow_generation:false}}); export const useReviewDocumentAi=()=>({mutate:(value)=>{window.review=value}}); export const useRevokeDocumentAi=()=>({mutate:(value)=>{window.revoked=value}}); export const useDeleteDocument=()=>({}); export const useReindexDocument=()=>({}); export const useValidateDocument=()=>({});`,
    toast: `export const toast={success:()=>{},error:()=>{}};`,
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
    const page=await browser.newPage();
    for (const [state, expected] of [['missing','Aucune validation avec autorisation'],['recorded','ne garantit pas qu’elle couvre la version actuelle'],['error','Impossible de vérifier le journal'],['loading','Recherche d’une attestation']]) {
      await page.goto(`http://127.0.0.1:${server.address().port}/?state=${state}`);
      await page.getByRole('row').filter({hasText:'Document A'}).getByRole('button').click();
      await page.getByRole('menuitem',{name:'Voir'}).click();
      assert.match(await page.getByRole('dialog').getByRole('status').innerText(),new RegExp(expected));
      const dialog=page.getByRole('dialog');
      assert.equal(await dialog.getByText(/protection complète n’est pas encore active/).isVisible(),true);
      if (state==='missing') {
        const review=dialog.getByRole('button',{name:'Enregistrer le réexamen'});
        await dialog.getByRole('checkbox').check();
        assert.equal(await review.isDisabled(),true);
        await dialog.getByRole('button',{name:'Télécharger le fichier'}).click();
        await page.waitForFunction(()=>![...document.querySelectorAll('[role="dialog"] button')].find(b=>b.textContent.includes('Enregistrer le réexamen'))?.disabled);
        await review.click();
        assert.equal(await page.evaluate(()=>window.review.id),'doc-a');
        assert.match(await page.evaluate(()=>window.review.sha256),/^[0-9a-f]{64}$/);
      }
      if (state==='recorded') {
        const purposes = await dialog.getByText(/Fournisseur :/).innerText();
        assert.match(purposes, /gemini.*indexation/);
        assert.doesNotMatch(purposes, /réponses/);
        await dialog.getByRole('button',{name:'Retirer la décision'}).click();
        assert.equal(await page.evaluate(()=>window.revoked),'doc-a');
      }
    }
  } finally { if(browser) await browser.close(); await new Promise(resolve=>server.close(resolve)); }
});
