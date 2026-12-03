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
  for(const [name,slug] of [['Institution Alpha','institutalpha'],['Institution Beta','institutbeta']]){
   await page.getByRole('link',{name:'Créer une démonstration'}).click();
   await page.getByLabel('Nom de l’institution').fill(name);
   await page.getByLabel('Code de la démonstration').fill(slug);
   await page.getByRole('button',{name:'Créer la démonstration'}).click();
   await page.waitForURL(/\/admin\/sa\/tenants$/, {timeout:60000});
   await page.getByRole('row').filter({hasText:name}).waitFor({timeout:30000});
   assert.equal((await page.request.post(`http://127.0.0.1:8080/api/v1/public/${slug}/session`)).status(),404);
  }
  for(const [name,slug,marker] of [['Institution Alpha','institutalpha','POMME_ALPHA'],['Institution Beta','institutbeta','POIRE_BETA']]){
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
   await doc.getByRole('button').click();
   await page.getByRole('menuitem',{name:'Valider et indexer'}).click();
   const dialog=page.getByRole('dialog');
   await dialog.getByRole('checkbox').check();
   await dialog.getByRole('button',{name:'Télécharger le fichier'}).click();
   await page.waitForFunction(()=>![...document.querySelectorAll('[role="dialog"] button')].find(b=>b.textContent.includes('Valider et indexer'))?.disabled);
   await dialog.getByRole('button',{name:'Valider et indexer'}).click();
   await dialog.waitFor({state:'hidden',timeout:30000});
   await doc.getByText('Indexé',{exact:true}).waitFor({timeout:90000});
    if (slug === 'institutalpha') {
     await doc.getByRole('button',{name:'Actions'}).click();
     await page.getByRole('menuitem',{name:'Voir',exact:true}).click();
     const reviewed=page.getByRole('dialog');
     await reviewed.getByText('Les conditions documentaires de recherche sont remplies', {exact:false}).waitFor({timeout:30000});
     const revoke=page.waitForResponse(r=>r.url().endsWith('/ai-review/revoke')&&r.request().method()==='POST');
     await reviewed.getByRole('button',{name:'Retirer la décision'}).click();
     assert.equal((await revoke).status(),200);
     await reviewed.getByText('La décision a été retirée.',{exact:false}).waitFor({timeout:30000});
     await reviewed.getByText('Les conditions documentaires de recherche ne sont pas toutes remplies.',{exact:false}).waitFor({timeout:30000});
     await reviewed.getByRole('button',{name:'Télécharger le fichier'}).click();
     await reviewed.getByRole('checkbox').check();
     const review=page.waitForResponse(r=>r.url().endsWith('/ai-review')&&r.request().method()==='POST');
     await reviewed.getByRole('button',{name:'Enregistrer le réexamen'}).click();
     assert.equal((await review).status(),200);
     await reviewed.getByText('Une décision liée à un fichier est enregistrée.',{exact:false}).waitFor({timeout:30000});
     await reviewed.getByText('Les conditions documentaires de recherche ne sont pas toutes remplies.',{exact:false}).waitFor({timeout:30000});
     await page.keyboard.press('Escape');
     await reviewed.waitFor({state:'hidden'});
     await doc.getByRole('button',{name:'Actions'}).click();
     const reindex=page.waitForResponse(r=>r.url().endsWith('/reindex')&&r.request().method()==='POST');
     await page.getByRole('menuitem',{name:'Réindexer'}).click();
     assert.equal((await reindex).status(),202);
     await doc.getByText('Indexé',{exact:true}).waitFor({timeout:90000});
    }
   await page.goto('http://127.0.0.1:8080/admin/sa/tenants');
   const row=page.getByRole('row').filter({hasText:name});
   const request=page.waitForResponse(r=>r.url().endsWith('/demo-publication')&&r.request().method()==='PATCH');
   await row.getByRole('button',{name:'Publier le chat web'}).click();
   assert.equal((await request).status(),200);
   await row.getByRole('button',{name:'Retirer le chat web'}).waitFor();
  }
  for(const [slug,own,other] of [['institutalpha','POMME_ALPHA','POIRE_BETA'],['institutbeta','POIRE_BETA','POMME_ALPHA']]){
   const session=await page.request.post(`http://127.0.0.1:8080/api/v1/public/${slug}/session`);
   assert.equal(session.status(),200);
   const cookie=session.headers()['set-cookie']?.split(';')[0];assert(cookie);
   const response=await page.request.post(`http://127.0.0.1:8080/api/v1/public/${slug}/messages`,{headers:{cookie},data:{message:'Quel est le produit de démonstration ?',language:'fr'}});
   assert.equal(response.status(),200);
   const body=await response.json();
   assert(body.answer.includes(own));assert(!body.answer.includes(other));
   assert(body.sources.length>0);
   assert(body.sources.every(source=>!JSON.stringify(source).includes(other)));
  }
  await page.goto('http://127.0.0.1:8080/admin/sa/tenants');
  const alpha=page.getByRole('row').filter({hasText:'Institution Alpha'});
  const withdrawn=page.waitForResponse(r=>r.url().endsWith('/demo-publication')&&r.request().method()==='PATCH');
  await alpha.getByRole('button',{name:'Retirer le chat web'}).click();assert.equal((await withdrawn).status(),200);
  assert.equal((await page.request.post('http://127.0.0.1:8080/api/v1/public/institutalpha/session')).status(),404);
  assert.equal((await page.request.post('http://127.0.0.1:8080/api/v1/public/institutbeta/session')).status(),200);
  assert.deepEqual(errors,[]);
  console.log('MULTI_INSTITUTION_SYNTHETIC_E2E_OK');
 }finally{await browser.close();proxy.close()}
})().catch(e=>{console.error(e.stack);proxy.close();process.exitCode=1});
