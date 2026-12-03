/* Ensure real mutation hook checks the context before sending authorization. */
const assert=require("node:assert/strict"),http=require("node:http"),path=require("node:path");
const {test}=require("node:test"),esbuild=require("esbuild"),{chromium}=require("playwright");
const entry=`
import React from 'react';import {createRoot} from 'react-dom/client';import {QueryClient,QueryClientProvider} from '@tanstack/react-query';
import {useValidateDocument} from './src/hooks/use-documents';
window.fixture={allowed:false,posts:0,errors:0};
function Page(){const m=useValidateDocument();return <button onClick={()=>m.mutate({document:{id:'same'},externalAiAuthorized:true,contextIsCurrent:()=>window.fixture.allowed},{onError:()=>window.fixture.errors++})}>Validate</button>}
createRoot(document.getElementById('root')).render(<QueryClientProvider client={new QueryClient({defaultOptions:{mutations:{retry:false}}})}><Page/></QueryClientProvider>);`;
const mock=`export function useApiClient(){return {post:async()=>{window.fixture.posts++;return {id:'same'}}}} export function useAuth(){return {admin:{id:'actor'}}}`;
test("a stale authorization cannot be sent by the real mutation hook",async()=>{
 const built=await esbuild.build({stdin:{contents:entry,resolveDir:path.join(__dirname,".."),loader:"tsx"},bundle:true,write:false,platform:"browser",jsx:"automatic",nodePaths:process.env.NODE_PATH?[process.env.NODE_PATH]:[],plugins:[{name:"auth",setup(build){
  build.onResolve({filter:/^@\/hooks\/use-auth$/},()=>({path:"auth",namespace:"fixture"}));build.onLoad({filter:/.*/,namespace:"fixture"},()=>({contents:mock,loader:"tsx"}));
 }}]});
 const js=built.outputFiles[0].text.replaceAll("</script","<\\/script");
 const server=http.createServer((_req,res)=>{res.writeHead(200,{"Content-Type":"text/html"});res.end(`<div id="root"></div><script>${js}</script>`)});
 await new Promise(resolve=>server.listen(0,"127.0.0.1",resolve));let browser;
 try{
  browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH&&{executablePath:process.env.CHROME_PATH})});
  const page=await browser.newPage();await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.getByRole("button",{name:"Validate"}).click();
  if(process.env.EXPECT_BASELINE_LEAK==="1"){
    await page.waitForFunction(()=>window.fixture.posts===1);return;
  }
  await page.waitForFunction(()=>window.fixture.errors===1);
  assert.equal(await page.evaluate(()=>window.fixture.posts),0);
  await page.evaluate(()=>{window.fixture.allowed=true});
  await page.getByRole("button",{name:"Validate"}).click();await page.waitForFunction(()=>window.fixture.posts===1);
 }finally{if(browser)await browser.close();await new Promise(resolve=>server.close(resolve))}
});
