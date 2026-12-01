/* Two real browser tabs share localStorage; all credentials are synthetic. */
const assert = require('node:assert/strict');
const http = require('node:http');
const path = require('node:path');
const {test} = require('node:test');
const esbuild = require('esbuild');
const {chromium} = require('playwright');

const entry = `import React from 'react';import {createRoot} from 'react-dom/client';
import {AuthProvider,useAuth} from './src/lib/auth-provider';
function Screen(){const a=useAuth();return <><span>{a.admin?.email??'none'}</span><button onClick={()=>a.login({email:'a',password:'x'})}>Login A</button><button onClick={()=>a.login({email:'b',password:'x'})}>Login B</button><button onClick={()=>a.logout()}>Logout</button><button onClick={()=>a.apiClient.probe()}>Probe</button></>}
createRoot(document.getElementById('root')).render(<AuthProvider><Screen/></AuthProvider>);`;
const api = `export class ApiError extends Error{};export function clearSelectedTenant(){};
export function initApiClient(config){let email='';return {login:async c=>{email=c.email;return {access_token:'access-'+email,refresh_token:'refresh-'+email}},getMe:async()=>({email}),refreshToken:async r=>{if(location.search.includes('hold'))await new Promise(resolve=>window.fixtureRelease=resolve);email=r.slice(8);return {access_token:'access-'+email,refresh_token:r}},logout:async r=>{if(window.fixtureFail)throw Error('offline');localStorage.setItem('fixture-logout',r)},probe:()=>{if(!config.getRefreshToken())config.onAuthFailure()}}}`;
test('logging out in an older tab preserves the newer account session', async()=>{
 const built=await esbuild.build({stdin:{contents:entry,resolveDir:path.join(__dirname,'..'),loader:'tsx'},bundle:true,write:false,platform:'browser',jsx:'automatic',define:{'process.env.NEXT_PUBLIC_API_URL':'""','process.env.NEXT_PUBLIC_BASE_PATH':'""'},nodePaths:process.env.NODE_PATH?[process.env.NODE_PATH]:[],plugins:[{name:'fixture',setup(build){
  build.onResolve({filter:/^@\/lib\/api-client$/},()=>({path:'api',namespace:'fixture'}));
  build.onLoad({filter:/.*/,namespace:'fixture'},()=>({contents:api,loader:'tsx',resolveDir:path.join(__dirname,'..')}));
 }}]});
 const js=built.outputFiles[0].text.replaceAll('</script','<\\/script');
 const server=http.createServer((req,res)=>{res.writeHead(200,{'Content-Type':'text/html'});res.end(`<div id="root"></div><script>${js}</script>`)});
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));let browser;
 try{
  browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH&&{executablePath:process.env.CHROME_PATH})});
  const context=await browser.newContext(), a=await context.newPage(), b=await context.newPage();
  const url=`http://127.0.0.1:${server.address().port}`;
  await a.goto(url);await b.goto(url);
  await a.getByRole('button',{name:'Login A'}).click();await a.getByText('a',{exact:true}).waitFor();
  await b.getByRole('button',{name:'Login B'}).click();await b.getByText('b',{exact:true}).waitFor();
  await a.getByRole('button',{name:'Logout'}).click();
  await a.waitForURL('**/login');
  await a.getByText('none',{exact:true}).waitFor();
  assert.equal(await b.evaluate(()=>localStorage.getItem('cri_refresh_token')),'refresh-b');
  await a.getByRole('button',{name:'Login A'}).click();await a.getByText('a',{exact:true}).waitFor();
  await a.evaluate(()=>{window.fixtureFail=true});
  await a.getByRole('button',{name:'Logout'}).click();
  await a.waitForURL('**/login');
  await a.getByText('none',{exact:true}).waitFor();
  assert.equal(await a.evaluate(()=>sessionStorage.getItem('cri_logout_unconfirmed')),'1');
  assert.equal(await a.evaluate(()=>localStorage.getItem('cri_refresh_token')),null);
  await b.evaluate(()=>localStorage.setItem('cri_refresh_token','refresh-a'));
  const c=await context.newPage();await c.goto(`${url}/?hold`);
  await c.waitForFunction(()=>typeof window.fixtureRelease==='function');
  await b.evaluate(()=>localStorage.setItem('cri_refresh_token','refresh-b'));
  await c.evaluate(()=>window.fixtureRelease());
  await c.waitForFunction(()=>sessionStorage.getItem('cri_session_restore_blocked')==='1');
  await c.reload();await c.getByText('none',{exact:true}).waitFor();
  assert.equal(await b.evaluate(()=>localStorage.getItem('cri_refresh_token')),'refresh-b');
  assert.equal(await b.evaluate(()=>localStorage.getItem('fixture-logout')),'refresh-a');
  await a.getByRole('button',{name:'Login A'}).click();await a.getByText('a',{exact:true}).waitFor();
  await b.getByRole('button',{name:'Login B'}).click();
  await a.getByRole('button',{name:'Probe'}).click();
  await a.waitForURL('**/login');
  await a.getByText('none',{exact:true}).waitFor();
  assert.equal(await b.evaluate(()=>localStorage.getItem('cri_refresh_token')),'refresh-b');
 }finally{if(browser)await browser.close();await new Promise(resolve=>server.close(resolve))}
});
