/* Browser fixture for in-flight tenant changes; no real institutions or API. */
const assert=require("node:assert/strict");
const http=require("node:http");
const path=require("node:path");
const {test}=require("node:test");
const esbuild=require("esbuild");
const {chromium}=require("playwright");

const entry=`
import React,{useState} from 'react';
import {createRoot} from 'react-dom/client';
import {QueryClient,QueryClientProvider} from '@tanstack/react-query';
import {useDocuments,useDocumentCategories,useDocument,useDocumentAiEvidence} from './src/hooks/use-documents';
import {useConversations,useConversation,useConversationMessages} from './src/hooks/use-conversations';
import {useEscalations,useEscalation,useEscalationStats,useEscalationConversation} from './src/hooks/use-escalations';
window.fixture={tenant:'A',release:[],calls:[]};
const client=new QueryClient({defaultOptions:{queries:{retry:false}}}); window.fixture.client=client;
function Page(){const [tenant,setTenant]=useState('A');
 const d=useDocuments(),dc=useDocumentCategories(),dd=useDocument('same'),de=useDocumentAiEvidence('same');
 const c=useConversations(1,''),cd=useConversation('same'),cm=useConversationMessages('same',1);
 const e=useEscalations(),ed=useEscalation('same'),es=useEscalationStats(),ec=useEscalationConversation('same');
 const values=[d.data?.items[0]?.id,dc.data?.[0],dd.data?.id,String(de.data?.audit_event_found),
 c.data?.items[0]?.id,cd.data?.id,cm.data?.items[0]?.id,e.data?.items[0]?.id,ed.data?.id,es.data?.marker,ec.data?.pages[0]?.[0]?.id];
 return <><button onClick={()=>{window.fixture.tenant='B';setTenant('B')}}>Switch</button><p id="tenant">{tenant}</p>
 <output id="data">{JSON.stringify(values)}</output></>}
createRoot(document.getElementById('root')).render(<QueryClientProvider client={client}><Page/></QueryClientProvider>);
`;
const mock=`
export function useAuth(){return {admin:{id:'admin',role:'super_admin'}}}
export function useApiClient(){return {getTenantId:()=>window.fixture.tenant,get:async(path)=>{
 const tenant=window.fixture.tenant;window.fixture.calls.push({path,tenant});
 if(tenant==='A')await new Promise(resolve=>window.fixture.release.push(resolve));
 if(path.endsWith('/categories'))return ['category-'+tenant];
 if(path.endsWith('/ai-authorization-evidence'))return {audit_event_found:tenant==='B'};
 if(path.endsWith('/conversation'))return [{id:'escalation-message-'+tenant}];
 if(path.endsWith('/stats'))return {marker:'stats-'+tenant};
 if(path==='/kb/documents'||path==='/conversations'||path==='/escalations'||path.endsWith('/messages'))
   return {items:[{id:'list-'+tenant,status:'indexed'}]};
 return {id:'detail-'+tenant};
}}}
`;

test("documents, conversations and escalation queries retain tenant separation",async()=>{
 const built=await esbuild.build({stdin:{contents:entry,resolveDir:path.join(__dirname,".."),loader:"tsx"},bundle:true,write:false,platform:"browser",jsx:"automatic",nodePaths:process.env.NODE_PATH?[process.env.NODE_PATH]:[],plugins:[{name:"fixture",setup(build){
   build.onResolve({filter:/^@\/hooks\/use-auth$/},()=>({path:"auth",namespace:"fixture"}));
   build.onLoad({filter:/.*/,namespace:"fixture"},()=>({contents:mock,loader:"tsx"}));
 }}]});
 const js=built.outputFiles[0].text.replaceAll("</script","<\\/script");
 const server=http.createServer((_req,res)=>{res.writeHead(200,{"Content-Type":"text/html"});res.end(`<div id="root"></div><script>${js}</script>`)});
 await new Promise(resolve=>server.listen(0,"127.0.0.1",resolve));let browser;
 try{
  browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH&&{executablePath:process.env.CHROME_PATH})});
  const page=await browser.newPage();await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.waitForFunction(()=>window.fixture.release.length===11);
  await page.getByRole("button",{name:"Switch"}).click();
  await page.getByText("B",{exact:true}).waitFor();
  await page.evaluate(()=>window.fixture.release.forEach(resolve=>resolve()));
  if(process.env.EXPECT_BASELINE_LEAK==="1"){
   await page.waitForFunction(()=>document.querySelector('#data').textContent.includes('-A'));
   assert.equal(await page.locator("#tenant").innerText(),"B");
   return;
  }
  await page.waitForFunction(()=>{
   const value=JSON.parse(document.querySelector('#data').textContent);
   return value.length===11&&value.every(x=>typeof x==='string'&&x!=='undefined')&&value.every(x=>!x.endsWith('-A'));
  });
  const values=JSON.parse(await page.locator("#data").innerText());
  assert.deepEqual(values,["list-B","category-B","detail-B","true","list-B","detail-B","list-B","list-B","detail-B","stats-B","escalation-message-B"]);
  await page.evaluate(()=>window.fixture.client.invalidateQueries({queryKey:["escalations","same","conversation"]}));
  await page.waitForFunction(()=>window.fixture.calls.filter(x=>x.path==="/escalations/same/conversation"&&x.tenant==="B").length>=2);
 }finally{if(browser)await browser.close();await new Promise(resolve=>server.close(resolve))}
});
