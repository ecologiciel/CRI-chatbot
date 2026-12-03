/* Synthetic document uploads across tenant changes. */
const assert=require("node:assert/strict"),http=require("node:http"),path=require("node:path");
const {test}=require("node:test"),esbuild=require("esbuild"),{chromium}=require("playwright");
const entry=`
import React from 'react';import {createRoot} from 'react-dom/client';import {QueryClient,QueryClientProvider} from '@tanstack/react-query';
import {UploadModal} from './src/app/(dashboard)/kb/components/upload-modal';
window.fixture={tenant:'A',actor:'actor',messages:[],uploads:[],closeCount:0,release:null,switchAtCheck:false};
const client=new QueryClient({defaultOptions:{queries:{retry:false},mutations:{retry:false}}});
createRoot(document.getElementById('root')).render(<QueryClientProvider client={client}><UploadModal open={true} onOpenChange={()=>window.fixture.closeCount++}/></QueryClientProvider>);
`;
const mocks={
 auth:`const api={getTenantId:()=>{const result=window.fixture.tenant;if(window.fixture.switchAtCheck){window.fixture.switchAtCheck=false;window.fixture.tenant='B'}return result},
 get:async()=>[],upload:async(_path,form)=>{window.fixture.uploads.push({tenant:window.fixture.tenant,title:form.get('title')});await new Promise(r=>window.fixture.release=r);return {id:'doc'}}};
 export function useApiClient(){return api} export function useAuth(){return {admin:{id:window.fixture.actor}}}`,
 dialog:`import React from 'react';export function Dialog({open,children}){return open?<section>{children}</section>:null};export const DialogContent=({children})=><div>{children}</div>;export const DialogDescription=DialogContent,DialogFooter=DialogContent,DialogHeader=DialogContent,DialogTitle=DialogContent;`,
 button:`import React from 'react';export function Button({children,variant,size,...props}){return <button {...props}>{children}</button>}`,
 input:`import React from 'react';export function Input(props){return <input {...props}/>};`,
 label:`import React from 'react';export function Label({children,...props}){return <label {...props}>{children}</label>};`,
 select:`import React from 'react';export const Select=({children})=><div>{children}</div>;export const SelectContent=Select,SelectTrigger=Select;export const SelectValue=({placeholder})=><span>{placeholder}</span>;export const SelectItem=({children})=><span>{children}</span>;`,
 notice:`import React from 'react';export function DocumentAiNotice(){return <p>notice</p>}`,
 toast:`export const toast={success:(m)=>window.fixture.messages.push(m),error:(m)=>window.fixture.messages.push(m)}`,
};
async function bundle(){
 const aliases={"@/hooks/use-auth":"auth","@/components/ui/dialog":"dialog","@/components/ui/button":"button","@/components/ui/input":"input","@/components/ui/label":"label","@/components/ui/select":"select","./document-ai-notice":"notice","sonner":"toast"};
 const result=await esbuild.build({stdin:{contents:entry,resolveDir:path.join(__dirname,".."),loader:"tsx"},bundle:true,write:false,platform:"browser",jsx:"automatic",nodePaths:process.env.NODE_PATH?process.env.NODE_PATH.split(path.delimiter):[],plugins:[{name:"mock",setup(build){
  build.onResolve({filter:/^(sonner|@\/hooks\/use-auth|@\/components\/ui\/(dialog|button|input|label|select)|\.\/document-ai-notice)$/},args=>({path:aliases[args.path],namespace:"mock"}));
  build.onLoad({filter:/.*/,namespace:"mock"},args=>({contents:mocks[args.path],loader:"tsx",resolveDir:path.join(__dirname,"..")}));
 }}]});return result.outputFiles[0].text;
}
for(const scenario of ["before-submit","before-dispatch","during-upload"]){
 test(`document upload preserves the selected tenant: ${scenario}`,async()=>{
  if(process.env.EXPECT_BASELINE_LEAK==="1" && scenario!=="before-submit") return;
  const js=await bundle();const server=http.createServer((_req,res)=>{res.writeHead(200,{"Content-Type":"text/html"});res.end(`<div id="root"></div><script>${js.replaceAll('</script','<\\/script')}</script>`)});
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));let browser;
  try{
   browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH&&{executablePath:process.env.CHROME_PATH})});
   const page=await browser.newPage();await page.goto(`http://127.0.0.1:${server.address().port}`);
   await page.locator('input[type=file]').setInputFiles({name:'fixture.txt',mimeType:'text/plain',buffer:Buffer.from('public fixture')});
   await page.getByPlaceholder('Organisme émetteur').fill('Fixture');
   await page.getByPlaceholder('Référence officielle').fill('Reference');
   await page.getByPlaceholder('Version').fill('1');
   await page.getByLabel('Date de publication si connue').fill('2026-01-01');
   if(scenario==="before-submit")await page.evaluate(()=>{window.fixture.tenant='B'});
   if(scenario==="before-dispatch")await page.evaluate(()=>{window.fixture.switchAtCheck=true});
   await page.getByRole('button',{name:'Importer',exact:true}).click();
   if(process.env.EXPECT_BASELINE_LEAK==="1"){
    await page.waitForFunction(()=>window.fixture.release!==null);
    assert.deepEqual(await page.evaluate(()=>window.fixture.uploads),[{tenant:'B',title:'fixture'}]);
    await page.evaluate(()=>window.fixture.release());
    return;
   }
   if(scenario==="during-upload"){
    await page.waitForFunction(()=>window.fixture.release!==null);
    await page.evaluate(()=>{window.fixture.tenant='B';window.fixture.release()});
    await page.waitForFunction(()=>window.fixture.messages.some(m=>m.includes('institution sélectionnée au départ')));
    assert.deepEqual(await page.evaluate(()=>window.fixture.uploads),[{tenant:'A',title:'fixture'}]);
   }else{
    await page.waitForFunction(()=>window.fixture.messages.length>0);
    assert.equal(await page.evaluate(()=>window.fixture.uploads.length),0);
   }
  }finally{if(browser)await browser.close();await new Promise(resolve=>server.close(resolve))}
 });
}
