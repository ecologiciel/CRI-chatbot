/* Browser exercise of real auth forms with synthetic 422 responses. */
const assert = require("node:assert/strict");
const http = require("node:http");
const path = require("node:path");
const {test} = require("node:test");
const esbuild = require("esbuild");
const {chromium} = require("playwright");

const entry = `
import React from 'react';
import {createRoot} from 'react-dom/client';
import {ChangePasswordDialog} from './src/components/layout/change-password-dialog';
import {InviteDialog} from './src/app/(dashboard)/users/components/invite-dialog';
window.fixture={toasts:[],ended:false};
createRoot(document.getElementById('root')).render(<><ChangePasswordDialog open={true} onOpenChange={()=>{}}/><InviteDialog open={true} onOpenChange={()=>{}}/></>);
`;
const mocks = {
  auth: `import {ApiClient} from '@/lib/api-client';
const api=new ApiClient({baseUrl:'',getAccessToken:()=>null,getRefreshToken:()=>null,setTokens:()=>{},onAuthFailure:()=>{}});
export function useApiClient(){return api} export function useAuth(){return {endSession:()=>{window.fixture.ended=true}}}`,
  users: `import {ApiClient} from '@/lib/api-client';
const api=new ApiClient({baseUrl:'',getAccessToken:()=>null,getRefreshToken:()=>null,setTokens:()=>{},onAuthFailure:()=>{}});
export function useCreateAdmin(){return {isPending:false,mutate:(data,options)=>api.post('/auth/admins',{...data,tenant_id:'00000000-0000-0000-0000-000000000001'}).then(options.onSuccess).catch(options.onError)}}`,
  dialog: `import React from 'react'; export function Dialog({open,children}){return open?<section>{children}</section>:null}; export const DialogContent=({children})=><div>{children}</div>; export const DialogDescription=DialogContent,DialogFooter=DialogContent,DialogHeader=DialogContent,DialogTitle=DialogContent;`,
  button: `import React from 'react'; export function Button({children,variant,size,...props}){return <button {...props}>{children}</button>}`,
  select: `import React,{createContext,useContext} from 'react';const C=createContext(()=>{});export function Select({onValueChange,children}){return <C.Provider value={onValueChange}><div>{children}</div></C.Provider>}; export function SelectTrigger({children}){return <div>{children}</div>}; export function SelectValue({placeholder}){return <span>{placeholder}</span>}; export function SelectContent({children}){return <div>{children}</div>}; export function SelectItem({children,value}){const change=useContext(C);return <button type="button" onClick={()=>change(value)}>{children}</button>}`,
  toast: `export const toast={success:(m,o)=>window.fixture.toasts.push([m,o?.description]),error:(m,o)=>window.fixture.toasts.push([m,o?.description])}`,
};

async function bundle() {
 const aliases={"@/hooks/use-auth":"auth","@/hooks/use-users":"users","@/components/ui/dialog":"dialog","@/components/ui/button":"button","@/components/ui/select":"select","sonner":"toast"};
 const built=await esbuild.build({stdin:{contents:entry,resolveDir:path.join(__dirname,".."),loader:"tsx"},bundle:true,write:false,platform:"browser",jsx:"automatic",nodePaths:process.env.NODE_PATH?[process.env.NODE_PATH]:[],plugins:[{name:"fixture",setup(build){
  build.onResolve({filter:/^(sonner|@\/hooks\/use-auth|@\/hooks\/use-users|@\/components\/ui\/(dialog|button|select))$/},args=>({path:aliases[args.path],namespace:"fixture"}));
  build.onLoad({filter:/.*/,namespace:"fixture"},args=>({contents:mocks[args.path],loader:"tsx",resolveDir:path.join(__dirname,"..")}));
 }}]});
 return built.outputFiles[0].text.replaceAll("</script","<\/script");
}

test("auth forms display safe errors from generic validation responses",async()=>{
 const js=await bundle(); const posts=[];
 const server=http.createServer(async(req,res)=>{
  if(req.url==="/"){res.writeHead(200,{"Content-Type":"text/html"});return res.end(`<div id="root"></div><script>${js}</script>`)}
  if(req.method==="POST" && req.url.startsWith("/api/v1/auth/")){let raw="";for await(const chunk of req)raw+=chunk;const body=JSON.parse(raw);posts.push({url:req.url,body});res.writeHead(422,{"Content-Type":"application/json"});return res.end(JSON.stringify({error:"ValidationError",message:body.email==="inactive@example.com"?"Institution inactive":"Données invalides"}))}
  res.writeHead(404);res.end();
 });
 await new Promise(resolve=>server.listen(0,"127.0.0.1",resolve));let browser;
 try{
  browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH&&{executablePath:process.env.CHROME_PATH})});
  const page=await browser.newPage();await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.locator("#current-password").fill("Fixture-Old-123!");
  await page.locator("#new-password").fill("Fixture-New-123!");
  await page.locator("#confirm-password").fill("Fixture-New-123!");
  await page.getByRole("button",{name:"Modifier le mot de passe"}).click();
  await page.getByRole("alert").filter({hasText:"Vérifiez le mot de passe actuel"}).waitFor();
  assert.equal(await page.evaluate(()=>window.fixture.ended),false);
  await page.locator("#email").fill("fixture@example.com");
  await page.locator("#full_name").fill("Fixture Admin");
  await page.locator("#password").fill("Fixture-Strong-123!");
  await page.getByRole("button",{name:/Admin Tenant/}).click();
  await page.getByRole("button",{name:"Inviter",exact:true}).click();
  await page.waitForFunction(()=>window.fixture.toasts.some(x=>x[0]==="Erreur"));
  assert.deepEqual(await page.evaluate(()=>window.fixture.toasts.at(-1)),["Erreur","Vérifiez les champs et réessayez."]);
  await page.locator("#email").fill("inactive@example.com");
  await page.getByRole("button",{name:"Inviter",exact:true}).click();
  await page.waitForFunction(()=>window.fixture.toasts.some(x=>x[1]==="Institution inactive"));
  assert.deepEqual(posts.map(x=>x.url),["/api/v1/auth/change-password","/api/v1/auth/admins","/api/v1/auth/admins"]);
  const text=await page.locator("body").innerText();
  assert(!text.includes("Fixture-Old-123!")&&!text.includes("Fixture-Strong-123!"));
 }finally{if(browser)await browser.close();await new Promise(resolve=>server.close(resolve))}
});
