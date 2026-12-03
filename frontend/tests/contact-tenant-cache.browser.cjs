/* Verify tenant changes while contact requests are in flight; synthetic data. */
const assert = require("node:assert/strict");
const http = require("node:http");
const path = require("node:path");
const {test} = require("node:test");
const esbuild = require("esbuild");
const {chromium} = require("playwright");

const entry = `
import React,{useState} from 'react';
import {createRoot} from 'react-dom/client';
import {QueryClient,QueryClientProvider} from '@tanstack/react-query';
import {useContacts,useContact} from './src/hooks/use-contacts';
window.fixture={tenant:'A',release:[]};
const queryClient=new QueryClient({defaultOptions:{queries:{retry:false}}});
window.fixture.client=queryClient;
function Contacts(){const [tenant,setTenant]=useState('A');const list=useContacts();const detail=useContact('same-id');
 return <><button onClick={()=>{window.fixture.tenant='B';setTenant('B')}}>Switch</button>
 <p id="tenant">{tenant}</p><p id="list">{list.data?.items[0]?.name||'loading'}</p>
 <p id="detail">{detail.data?.name||'loading'}</p></>}
createRoot(document.getElementById('root')).render(<QueryClientProvider client={queryClient}><Contacts/></QueryClientProvider>);
`;
const mock = `
export function useApiClient(){return {
 getTenantId:()=>window.fixture.tenant,
 get:async(path)=>{const tenant=window.fixture.tenant;
   if(tenant==='A') await new Promise(resolve=>window.fixture.release.push(resolve));
   return path==='/contacts'?{items:[{name:'list-'+tenant}]}:{name:'detail-'+tenant};
 }
}}`;

test("in-flight responses cannot populate the wrong institution's contact view", async()=>{
  const built=await esbuild.build({
    stdin:{contents:entry,resolveDir:path.join(__dirname,".."),loader:"tsx"},
    bundle:true,write:false,platform:"browser",jsx:"automatic",
    nodePaths:process.env.NODE_PATH?[process.env.NODE_PATH]:[],
    plugins:[{name:"fixture-auth",setup(build){
      build.onResolve({filter:/^@\/hooks\/use-auth$/},()=>({path:"auth",namespace:"fixture"}));
      build.onLoad({filter:/.*/,namespace:"fixture"},()=>({contents:mock,loader:"tsx"}));
    }}],
  });
  const js=built.outputFiles[0].text.replaceAll("</script","<\\/script");
  const server=http.createServer((_req,res)=>{res.writeHead(200,{"Content-Type":"text/html"});res.end(`<div id="root"></div><script>${js}</script>`)});
  await new Promise(resolve=>server.listen(0,"127.0.0.1",resolve));
  let browser;
  try{
    browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH&&{executablePath:process.env.CHROME_PATH})});
    const page=await browser.newPage();
    await page.goto(`http://127.0.0.1:${server.address().port}`);
    await page.waitForFunction(()=>window.fixture.release.length===2);
    await page.getByRole("button",{name:"Switch"}).click();
    await page.getByText("B",{exact:true}).waitFor();
    await page.evaluate(()=>window.fixture.release.forEach(resolve=>resolve()));
    if(process.env.EXPECT_BASELINE_LEAK==="1"){
      await page.getByText("list-A",{exact:true}).waitFor({timeout:5000});
      await page.getByText("detail-A",{exact:true}).waitFor({timeout:5000});
      assert.equal(await page.locator("#tenant").innerText(),"B");
      return;
    }
    await page.getByText("list-B",{exact:true}).waitFor({timeout:5000});
    await page.getByText("detail-B",{exact:true}).waitFor({timeout:5000});
    await page.waitForFunction(()=>window.fixture.client.getQueryCache().findAll({queryKey:["contacts"]}).every(q=>q.state.fetchStatus==="idle"));
    assert.equal(await page.locator("#list").innerText(),"list-B");
    assert.equal(await page.locator("#detail").innerText(),"detail-B");
    const cached=await page.evaluate(()=>window.fixture.client.getQueryData(["contacts","detail","A","same-id"]));
    assert.equal(cached,undefined);
  } finally {
    if(browser)await browser.close();
    await new Promise(resolve=>server.close(resolve));
  }
});
