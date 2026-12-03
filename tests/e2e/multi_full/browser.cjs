/* Full synthetic multi-institution flow; all endpoints are fixture-local. */
const {chromium}=require('playwright-core');
const http=require('http'),assert=require('assert/strict');
const proxy=http.createServer((req,res)=>{
  const isApi=req.url.startsWith('/api/');
  const upstream=http.request({hostname:isApi?'fixture-api':'fixture-admin',port:isApi?8000:3000,path:req.url,method:req.method,headers:req.headers},r=>{res.writeHead(r.statusCode,r.headers);r.pipe(res)});
  upstream.on('error',()=>{if(!res.headersSent)res.writeHead(502);res.end()});req.pipe(upstream);
});
(async()=>{
 await new Promise(resolve=>proxy.listen(8080,'127.0.0.1',resolve));
 const browser=await chromium.launch({executablePath:'/usr/bin/chromium-browser',headless:true,args:['--no-sandbox','--disable-dev-shm-usage']});
 try{
  const page=await browser.newPage({acceptDownloads:true,viewport:{width:1280,height:720}});
  const errors=[];page.on('response',r=>{if(new URL(r.url()).pathname.startsWith('/api/')&&r.status()>=500)errors.push(new URL(r.url()).pathname)});
  await page.goto('http://127.0.0.1:8080/admin/login');
  await page.getByLabel('Email').fill('fixture@example.com');
  await page.getByLabel('Mot de passe').fill('FixturePassword123!');
  await page.getByRole('button',{name:'Se connecter'}).click();
  await page.waitForURL(/\/admin\/sa\/tenants$/, {timeout:30000});
  for(const [name,slug] of [['Institution Alpha','institutalpha']]){
   await page.getByRole('link',{name:'Créer une démonstration'}).click();
   await page.getByLabel('Nom de l’institution').fill(name);
   await page.getByLabel('Code de la démonstration').fill(slug);
   await page.getByRole('button',{name:'Créer la démonstration'}).click();
   await page.waitForURL(/\/admin\/sa\/tenants$/, {timeout:60000});
   await page.getByRole('row').filter({hasText:name}).waitFor({timeout:30000});
   assert.equal((await page.request.post(`http://127.0.0.1:8080/api/v1/public/${slug}/session`)).status(),404);
  }
  for(const [name,slug,marker] of [['Institution Alpha','institutalpha','POMME_ALPHA']]){
   await page.goto('http://127.0.0.1:8080/admin/sa/tenants');
   const tenant=page.getByRole('row').filter({hasText:name});
   await tenant.getByRole('button',{name:'Gérer les documents'}).click();
   await page.waitForURL(/\/admin\/kb$/, {timeout:30000});
   await page.getByRole('button',{name:'Ajouter un document'}).click();
   const upload=page.getByRole('dialog');
   await upload.locator('input[type=file]').setInputFiles({name:`${slug}.txt`,mimeType:'text/plain',buffer:Buffer.from(`# Données fictives\nLe produit de démonstration est ${marker}.\n`)});
   await upload.getByPlaceholder('Organisme émetteur').fill(name);
   await upload.getByPlaceholder('Référence officielle').fill('Référence fictive');
   await upload.getByPlaceholder('Version').fill('1');
   await upload.getByLabel('Date de publication si connue').fill('2026-01-01');
   await upload.getByRole('button',{name:'Importer',exact:true}).click();
   await upload.waitFor({state:'hidden',timeout:30000});
   const doc=page.getByRole('row').filter({hasText:slug});
   await doc.waitFor({timeout:30000});
   assert.deepEqual(errors,[]);
   console.log('UPLOAD_VIEWPORT_720_OK');
  }
 }finally{await browser.close();proxy.close()}
})().catch(e=>{console.error(e.stack);proxy.close();process.exitCode=1});
