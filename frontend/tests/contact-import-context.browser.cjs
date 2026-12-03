/* Synthetic contact imports with delayed tenant changes. */
const assert=require("node:assert/strict"),http=require("node:http"),path=require("node:path");
const {test}=require("node:test"),esbuild=require("esbuild"),{chromium}=require("playwright");
const entry=`
import React,{useState} from 'react';import {createRoot} from 'react-dom/client';import {QueryClient,QueryClientProvider} from '@tanstack/react-query';
import {ImportWizard} from './src/app/(dashboard)/contacts/components/import-wizard';
window.fixture={tenant:'A',actor:'actor',messages:[],uploads:[],release:null,switchAtCheck:false};
const client=new QueryClient({defaultOptions:{queries:{retry:false},mutations:{retry:false}}});
function App(){const [open,setOpen]=useState(true);return <QueryClientProvider client={client}><button onClick={()=>setOpen(true)}>Ouvrir</button><ImportWizard open={open} onOpenChange={setOpen}/></QueryClientProvider>}
createRoot(document.getElementById('root')).render(<App/>);`;
const mocks={
 auth:`const api={getTenantId:()=>{const result=window.fixture.tenant;if(window.fixture.switchAtCheck){window.fixture.switchAtCheck=false;window.fixture.tenant='B'}return result},
 upload:async(_path,form)=>{window.fixture.uploads.push({tenant:window.fixture.tenant,name:form.get('file').name});await new Promise(r=>window.fixture.release=r);return {created:1,skipped:0,errors:[{row:1,phone:'fixture-private-phone',error:'fixture'}]}}};
 export function useApiClient(){return api} export function useAuth(){return {admin:{id:window.fixture.actor}}}`,
 dialog:`import React from 'react';export function Dialog({open,children}){return open?<section>{children}</section>:null};export const DialogContent=({children})=><div>{children}</div>;export const DialogDescription=DialogContent,DialogFooter=DialogContent,DialogHeader=DialogContent,DialogTitle=DialogContent;`,
 button:`import React from 'react';export function Button({children,variant,size,...props}){return <button {...props}>{children}</button>}`,
 badge:`import React from 'react';export function Badge({children}){return <span>{children}</span>}`,
 table:`import React from 'react';export const Table=({children})=><table>{children}</table>;export const TableBody=({children})=><tbody>{children}</tbody>,TableCell=({children})=><td>{children}</td>,TableHead=({children})=><th>{children}</th>,TableHeader=({children})=><thead>{children}</thead>,TableRow=({children})=><tr>{children}</tr>;`,
 scroll:`import React from 'react';export const ScrollArea=({children})=><div>{children}</div>`,
 toast:`export const toast={success:(m)=>window.fixture.messages.push(m),error:(m)=>window.fixture.messages.push(m)}`,
};
async function bundle(){
 const aliases={"@/hooks/use-auth":"auth","@/components/ui/dialog":"dialog","@/components/ui/button":"button","@/components/ui/badge":"badge","@/components/ui/table":"table","@/components/ui/scroll-area":"scroll","sonner":"toast"};
 const result=await esbuild.build({stdin:{contents:entry,resolveDir:path.join(__dirname,".."),loader:"tsx"},bundle:true,write:false,platform:"browser",jsx:"automatic",nodePaths:process.env.NODE_PATH?process.env.NODE_PATH.split(path.delimiter):[],plugins:[{name:"mock",setup(build){
  build.onResolve({filter:/^(sonner|@\/hooks\/use-auth|@\/components\/ui\/(dialog|button|badge|table|scroll-area))$/},args=>({path:aliases[args.path],namespace:"mock"}));
  build.onLoad({filter:/.*/,namespace:"mock"},args=>({contents:mocks[args.path],loader:"tsx",resolveDir:path.join(__dirname,"..")}));
 }}]});return result.outputFiles[0].text;
}
test('oversized contact import is rejected before upload',async()=>{
 const js=await bundle();const server=http.createServer((_req,res)=>{res.writeHead(200,{'Content-Type':'text/html'});res.end(`<div id="root"></div><script>${js.replaceAll('</script','<\\/script')}</script>`)});
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));let browser;
 try{
  browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH&&{executablePath:process.env.CHROME_PATH})});
  const page=await browser.newPage();await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.locator('input[type=file]').setInputFiles({name:'large.csv',mimeType:'text/csv',buffer:Buffer.alloc(10*1024*1024+1,65)});
  await page.waitForFunction(()=>window.fixture.messages.some(m=>m.includes('maximum 10 Mo')));
  assert.equal(await page.getByText("Confirmer l'import").count(),0);
  assert.equal(await page.evaluate(()=>window.fixture.uploads.length),0);
  await page.locator('input[type=file]').setInputFiles({name:'small.csv',mimeType:'text/csv',buffer:Buffer.from('phone\n')});
  await page.getByText("Confirmer l'import").waitFor();
 }finally{if(browser)await browser.close();await new Promise(resolve=>server.close(resolve))}
});
for(const scenario of ["before-submit","before-dispatch","during-upload"]){
 test(`contact import retains its original context: ${scenario}`,async()=>{
  if(process.env.EXPECT_BASELINE_LEAK==="1"&&scenario!=="before-submit") return;
  const js=await bundle();const server=http.createServer((_req,res)=>{res.writeHead(200,{"Content-Type":"text/html"});res.end(`<div id="root"></div><script>${js.replaceAll('</script','<\\/script')}</script>`)});
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));let browser;
  try{
   browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH&&{executablePath:process.env.CHROME_PATH})});
   const page=await browser.newPage();await page.goto(`http://127.0.0.1:${server.address().port}`);
   await page.locator('input[type=file]').setInputFiles({name:'fixture.csv',mimeType:'text/csv',buffer:Buffer.from('phone\n000\n')});
   await page.getByText("Confirmer l'import").waitFor();
   if(scenario==="before-submit")await page.evaluate(()=>{window.fixture.tenant='B'});
   if(scenario==="before-dispatch")await page.evaluate(()=>{window.fixture.switchAtCheck=true});
   await page.getByRole('button',{name:"Lancer l'import",exact:true}).click();
   if(process.env.EXPECT_BASELINE_LEAK==="1"&&scenario==="before-submit"){
    await page.waitForFunction(()=>window.fixture.release!==null);
    assert.deepEqual(await page.evaluate(()=>window.fixture.uploads),[{tenant:'B',name:'fixture.csv'}]);
    await page.evaluate(()=>window.fixture.release());return;
   }
   if(scenario==="during-upload"){
    await page.waitForFunction(()=>window.fixture.release!==null);
    await page.evaluate(()=>{window.fixture.tenant='B';window.fixture.release()});
    await page.waitForFunction(()=>window.fixture.messages.some(m=>m.includes('institution sélectionnée au départ')));
    assert.deepEqual(await page.evaluate(()=>window.fixture.uploads),[{tenant:'A',name:'fixture.csv'}]);
    assert.equal(await page.getByText('fixture-private-phone').count(),0);
   }else{
    await page.waitForFunction(()=>window.fixture.messages.length>0);
    assert.equal(await page.evaluate(()=>window.fixture.uploads.length),0);
   }
  }finally{if(browser)await browser.close();await new Promise(resolve=>server.close(resolve))}
 });
}
