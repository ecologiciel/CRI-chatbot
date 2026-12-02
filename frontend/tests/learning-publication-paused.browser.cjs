const assert = require('node:assert/strict');
const http = require('node:http');
const path = require('node:path');
const {test} = require('node:test');
const esbuild = require('esbuild');
const {chromium} = require('playwright');

test('learning publication pause is visible and prevents unsaved editing', async () => {
  const entry = `import React from 'react'; import {createRoot} from 'react-dom/client'; import {QuestionDetailSheet} from './src/app/(dashboard)/kb/components/question-detail-sheet'; createRoot(document.getElementById('root')).render(<QuestionDetailSheet questionId="q1" open={true} onOpenChange={()=>{}} onReject={()=>{window.rejected=true}}/>);`;
  const mocks = {
    learning: `export const useLearningQuestion=()=>({data:{id:'q1',question:'Question fictive',status:'pending',language:'fr',frequency:1,proposed_answer:'Proposition fictive',created_at:'2026-12-01T00:00:00Z',updated_at:'2026-12-01T00:00:00Z'}}); export const useGenerateProposal=()=>({mutate:()=>{},isPending:false});`,
    toast: `export const toast={success:()=>{},error:()=>{}};`,
  };
  const aliases={'@/hooks/use-learning':'learning','sonner':'toast'};
  const bundle=await esbuild.build({stdin:{contents:entry,resolveDir:path.join(__dirname,'..'),loader:'tsx'},bundle:true,write:false,platform:'browser',jsx:'automatic',tsconfig:path.join(__dirname,'../tsconfig.json'),plugins:[{name:'fixtures',setup(build){
    build.onResolve({filter:/^(sonner|@\/hooks\/use-learning)$/},args=>({path:aliases[args.path],namespace:'fixture'}));
    build.onLoad({filter:/.*/,namespace:'fixture'},args=>({contents:mocks[args.path],loader:'tsx',resolveDir:path.join(__dirname,'..')}));
  }}]});
  const js=bundle.outputFiles[0].text.replaceAll('</script','<\\/script');
  const server=http.createServer((req,res)=>{res.writeHead(200,{'Content-Type':'text/html'});res.end(`<div id="root"></div><script>${js}</script>`)});
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve)); let browser;
  try {
    browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH&&{executablePath:process.env.CHROME_PATH})});
    const page=await browser.newPage();
    await page.goto(`http://127.0.0.1:${server.address().port}/`);
    const dialog=page.getByRole('dialog');
    assert.equal(await dialog.getByText(/Publication suspendue/).isVisible(),true);
    assert.equal(await dialog.getByRole('button',{name:'Valider'}).isDisabled(),true);
    assert.equal(await dialog.getByLabel(/Réponse proposée par l.IA/).getAttribute('readonly'),'');
    assert.equal(await dialog.getByRole('button',{name:'Générer proposition IA'}).isEnabled(),true);
    await dialog.getByRole('button',{name:'Rejeter'}).click();
    assert.equal(await page.evaluate(()=>window.rejected),true);
  } finally { if(browser) await browser.close(); await new Promise(resolve=>server.close(resolve)); }
});
