/* Real login page with a simulated authentication service. */
const assert = require('node:assert/strict');
const http = require('node:http');
const path = require('node:path');
const {test} = require('node:test');
const esbuild = require('esbuild');
const {chromium} = require('playwright');

const entry = `import React from 'react'; import {createRoot} from 'react-dom/client';
import LoginPage from './src/app/(auth)/login/page';
createRoot(document.getElementById('root')).render(<LoginPage/>);`;
const mocks = {
  navigation: `export function useRouter(){return {push:()=>{},replace:()=>{}}}`,
  auth: `export class ApiError extends Error{}; export function useAuth(){return {isLoading:false,isAuthenticated:false,admin:null,login:async()=>{if(window.failLogin)throw Error('offline');return {role:'admin_tenant'}}}}`,
  toast: `export const toast={error:()=>{}}`,
  button: `import React from 'react'; export function Button({children,...props}){return <button {...props}>{children}</button>}`,
  input: `import React from 'react'; export const Input=React.forwardRef((props,ref)=><input {...props} ref={ref}/>);`,
  label: `import React from 'react'; export function Label({children,...props}){return <label {...props}>{children}</label>}`,
  card: `import React from 'react'; export function Card({children,...props}){return <div {...props}>{children}</div>} export const CardContent=Card,CardFooter=Card,CardHeader=Card;`,
};

test('unconfirmed logout warning survives reload and failed login until successful login', async()=>{
 const aliases={'next/navigation':'navigation','@/lib/auth-provider':'auth','sonner':'toast','@/components/ui/button':'button','@/components/ui/input':'input','@/components/ui/label':'label','@/components/ui/card':'card'};
 const built=await esbuild.build({stdin:{contents:entry,resolveDir:path.join(__dirname,'..'),loader:'tsx'},bundle:true,write:false,platform:'browser',jsx:'automatic',nodePaths:process.env.NODE_PATH?[process.env.NODE_PATH]:[],plugins:[{name:'fixture',setup(build){
  build.onResolve({filter:/^(next\/navigation|@\/lib\/auth-provider|sonner|@\/components\/ui\/(button|input|label|card))$/},args=>({path:aliases[args.path],namespace:'fixture'}));
  build.onLoad({filter:/.*/,namespace:'fixture'},args=>({contents:mocks[args.path],loader:'tsx',resolveDir:path.join(__dirname,'..')}));
 }}]});
 const js=built.outputFiles[0].text.replaceAll('</script','<\\/script');
 const server=http.createServer((req,res)=>{res.writeHead(200,{'Content-Type':'text/html'});res.end(`<div id="root"></div><script>${js}</script>`)});
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve)); let browser;
 try {
  browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH&&{executablePath:process.env.CHROME_PATH})});
  const page=await browser.newPage(); const url=`http://127.0.0.1:${server.address().port}/`;
  await page.goto(url); assert.equal(await page.getByRole('alert').count(),0);
  await page.evaluate(()=>sessionStorage.setItem('cri_logout_unconfirmed','1'));
  await page.reload(); await page.getByRole('alert').filter({hasText:'serveur n’a pas confirmé'}).waitFor();
  await page.reload(); await page.getByRole('alert').filter({hasText:'serveur n’a pas confirmé'}).waitFor();
  await page.locator('#email').fill('fixture@example.com'); await page.locator('#password').fill('test');
  await page.evaluate(()=>window.failLogin=true); await page.getByRole('button',{name:'Se connecter'}).click();
  await page.waitForTimeout(100); assert.equal(await page.evaluate(()=>sessionStorage.getItem('cri_logout_unconfirmed')),'1');
  await page.evaluate(()=>window.failLogin=false); await page.getByRole('button',{name:'Se connecter'}).click();
  await page.waitForFunction(()=>sessionStorage.getItem('cri_logout_unconfirmed')===null);
 } finally {if(browser)await browser.close();await new Promise(resolve=>server.close(resolve));}
});
