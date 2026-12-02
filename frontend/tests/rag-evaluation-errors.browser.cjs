/* Exercise real evaluation display with synthetic API hook data. */
const assert = require('node:assert/strict');
const http = require('node:http');
const path = require('node:path');
const {test} = require('node:test');
const esbuild = require('esbuild');
const {chromium} = require('playwright');

const entry = `import React from 'react';
import {createRoot} from 'react-dom/client';
import {RAGEvaluationTab} from './src/app/(dashboard)/kb/components/rag-evaluation-tab';
createRoot(document.getElementById('root')).render(<RAGEvaluationTab/>);`;
const mocks = {
  evaluations: `const cases=['failed','unattempted','invalid'].map(id=>({id,query:'Question '+id}));
const results=[{case_id:'failed',skipped_reason:'retrieval_error'},
 {case_id:'unattempted',skipped_reason:'retrieval_failure_limit'},
 {case_id:'invalid',skipped_reason:'invalid_or_unavailable_labels'}];
export const useRAGEvaluationCases=()=>({data:cases});
export const useRAGEvaluationRuns=()=>({data:[{metrics:location.search==='?incomplete'?{status:'running',processed_cases:1,case_results:results.slice(0,1)}:{skipped_cases:3,invalid_label_cases:1,retrieval_failed_cases:1,not_attempted_cases:1,case_results:results,source_recall_at_5:1,...(location.search==='?legacy'?{}:{source_hit_rate_at_5:1,source_document_recall_at_5:0.75})}}]});
export const useCreateRAGEvaluationCase=()=>({}); export const useDeleteRAGEvaluationCase=()=>({}); export const useRunRAGEvaluation=()=>({});`,
  documents: `export const useDocuments=()=>({data:{items:[],total:0}})`,
  button: `import React from 'react'; export function Button({children,size,variant,...props}){return <button {...props}>{children}</button>}`,
  api: `export class ApiError extends Error {}`,
  toast: `export const toast={success:()=>{},error:()=>{}}`,
};

test('evaluation separates failures, unattempted cases and invalid labels', async()=>{
 const aliases={'@/hooks/use-rag-evaluations':'evaluations','@/hooks/use-documents':'documents','@/components/ui/button':'button','@/lib/api-client':'api','sonner':'toast'};
 const bundle=await esbuild.build({stdin:{contents:entry,resolveDir:path.join(__dirname,'..'),loader:'tsx'},bundle:true,write:false,platform:'browser',jsx:'automatic',nodePaths:process.env.NODE_PATH?[process.env.NODE_PATH]:[],plugins:[{name:'fixtures',setup(build){
  build.onResolve({filter:/^(sonner|@\/hooks\/use-rag-evaluations|@\/hooks\/use-documents|@\/components\/ui\/button|@\/lib\/api-client)$/},args=>({path:aliases[args.path],namespace:'fixture'}));
  build.onLoad({filter:/.*/,namespace:'fixture'},args=>({contents:mocks[args.path],loader:'tsx',resolveDir:path.join(__dirname,'..')}));
 }}]});
 const js=bundle.outputFiles[0].text.replaceAll('</script','<\\/script');
 const server=http.createServer((req,res)=>{res.writeHead(200,{'Content-Type':'text/html'});res.end(`<div id="root"></div><script>${js}</script>`)});
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve)); let browser;
 try {
  browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH&&{executablePath:process.env.CHROME_PATH})});
  const page=await browser.newPage(); await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.getByText('Recherche en erreur : question non évaluée').waitFor();
  const content=await page.locator('body').innerText();
  assert.match(content,/1 question\(s\) non évaluée\(s\)/);
  assert.match(content,/1 question\(s\) non tentée\(s\)/);
  assert.match(content,/1 question\(s\) ignorée\(s\)/);
  assert.match(content,/Question non tentée après plusieurs erreurs de recherche/);
  assert.match(content,/Question ignorée : étiquette invalide/);
  assert.match(content,/Cas avec au moins une source attendue @5/);
  assert.match(content,/Part moyenne des sources attendues retrouvées @5/);
  assert.match(content,/100 %/);
  assert.match(content,/75 %/);
  assert(!content.includes('3 question(s) ignorée(s)'));
  await page.goto(`http://127.0.0.1:${server.address().port}/?legacy`);
  const legacy=await page.locator('body').innerText();
  assert.match(legacy,/100 %/);
  assert(!legacy.includes('75 %'));
  await page.goto(`http://127.0.0.1:${server.address().port}/?incomplete`);
  await page.getByText(/Évaluation en cours ou interrompue/).waitFor();
  const partial=await page.locator('body').innerText();
  assert.match(partial,/1 question\(s\) enregistrée\(s\)/);
  assert.match(partial,/Les résultats sont incomplets/);
 } finally { if(browser) await browser.close(); await new Promise(resolve=>server.close(resolve)); }
});
