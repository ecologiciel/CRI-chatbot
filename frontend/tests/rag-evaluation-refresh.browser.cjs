/* Exercise the real query hook when a run's HTTP outcome is unknown. */
const assert = require('node:assert/strict');
const http = require('node:http');
const path = require('node:path');
const {test} = require('node:test');
const esbuild = require('esbuild');
const {chromium} = require('playwright');

const entry = `import React from 'react';
import {createRoot} from 'react-dom/client';
import {QueryClient,QueryClientProvider} from '@tanstack/react-query';
import {useRAGEvaluationRuns,useRunRAGEvaluation} from './src/hooks/use-rag-evaluations';
window.fixture={gets:0,posts:0};
function Screen(){const q=useRAGEvaluationRuns(), m=useRunRAGEvaluation();return <><button onClick={()=>m.mutate()}>Run</button><span>{q.data?.[0]?.metrics?.status??'none'}</span></>};
createRoot(document.getElementById('root')).render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false},mutations:{retry:false}}})}><Screen/></QueryClientProvider>);`;
const auth = `const api={get:async()=>{window.fixture.gets++;return window.fixture.posts?[{metrics:{status:'running'}}]:[]},post:async()=>{window.fixture.posts++;throw Error('synthetic connection lost')}};export const useApiClient=()=>api;`;

test('refreshes persisted run after an unknown POST outcome',async()=>{
 const built=await esbuild.build({stdin:{contents:entry,resolveDir:path.join(__dirname,'..'),loader:'tsx'},bundle:true,write:false,platform:'browser',jsx:'automatic',nodePaths:process.env.NODE_PATH?[process.env.NODE_PATH]:[],plugins:[{name:'fixture',setup(build){
  build.onResolve({filter:/^@\/hooks\/use-auth$/},()=>({path:'auth',namespace:'fixture'}));
  build.onLoad({filter:/.*/,namespace:'fixture'},()=>({contents:auth,loader:'tsx',resolveDir:path.join(__dirname,'..')}));
 }}]});
 const js=built.outputFiles[0].text.replaceAll('</script','<\\/script');
 const server=http.createServer((req,res)=>{res.writeHead(200,{'Content-Type':'text/html'});res.end(`<div id="root"></div><script>${js}</script>`)});
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve)); let browser;
 try {
  browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH&&{executablePath:process.env.CHROME_PATH})});
  const page=await browser.newPage(); await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.waitForFunction(()=>window.fixture.gets===1);
  await page.getByRole('button',{name:'Run'}).click();
  await page.getByText('running',{exact:true}).waitFor();
  assert.deepEqual(await page.evaluate(()=>window.fixture),{gets:2,posts:1});
 } finally {if(browser)await browser.close();await new Promise(resolve=>server.close(resolve))}
});
