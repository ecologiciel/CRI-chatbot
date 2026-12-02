const { chromium } = require('playwright-core');
const http = require('http');
const assert = require('assert');
const server = http.createServer((req,res) => {
  const isApi = req.url.startsWith('/api/');
  const upstream = http.request({hostname: isApi ? 'fixture-api' : 'fixture-admin',port: isApi ? 8000 : 3000,path:req.url,method:req.method,headers:req.headers}, r => {res.writeHead(r.statusCode,r.headers); r.pipe(res);});
  upstream.on('error', () => { if (!res.headersSent) res.writeHead(502); res.end(); });
  req.pipe(upstream);
});
(async () => {
  await new Promise(resolve=>server.listen(8080,'127.0.0.1',resolve));
  const browser=await chromium.launch({executablePath:'/usr/bin/chromium-browser',headless:true,args:['--no-sandbox','--disable-dev-shm-usage']});
  try {
    const page=await browser.newPage({acceptDownloads:true});
    const serverErrors=[];
    page.on('requestfailed', r => console.log('REQUEST_FAILED', new URL(r.url()).pathname, r.failure()?.errorText));
    page.on('response', r => { if (new URL(r.url()).pathname.startsWith('/api/')) { console.log('API_STATUS', new URL(r.url()).pathname, r.status()); if (r.status()>=500) serverErrors.push(new URL(r.url()).pathname); } });
    await page.goto('http://127.0.0.1:8080/admin/login');
    await page.getByLabel('Email').fill('reviewer@example.com');
    await page.getByLabel('Mot de passe').fill('FixturePassword123!');
    await page.getByRole('button',{name:'Se connecter'}).click();
    try { await page.waitForURL(/\/admin\/(dashboard|kb)/,{timeout:30000}); } catch (error) { console.log('LOGIN_DIAGNOSTIC', page.url(), (await page.locator('body').innerText()).slice(0,1000)); throw error; }
    await page.goto('http://127.0.0.1:8080/admin/kb');
    const row=page.getByRole('row').filter({hasText:'Document fictif de contrôle'});
    await row.waitFor({timeout:30000});
    await row.getByRole('button').click();
    await page.getByRole('menuitem',{name:'Voir'}).click();
    const dialog=page.getByRole('dialog');
    await dialog.getByText('Aucune décision liée au fichier n’est enregistrée.').waitFor();
    await dialog.getByText(/protection complète n’est pas encore active/).waitFor();
    const button=dialog.getByRole('button',{name:'Enregistrer le réexamen'});
    assert(await button.isDisabled());
    await dialog.getByRole('checkbox').check();
    assert(await button.isDisabled());
    await dialog.getByRole('button',{name:'Télécharger le fichier'}).click();
    await page.waitForFunction(()=>![...document.querySelectorAll('[role="dialog"] button')].find(b=>b.textContent.includes('Enregistrer le réexamen'))?.disabled);
    const record=page.waitForResponse(r=>r.url().endsWith('/ai-review')&&r.request().method()==='POST');
    await button.click();
    const result=await record; assert.equal(result.status(),200);
    assert.deepEqual(await result.json(),{recorded:true,enforcement_active:false});
    await dialog.getByText(/Fournisseur : gemini/).waitFor();
    const text=await dialog.getByText(/Fournisseur : gemini/).innerText();
    assert.match(text,/indexation/); assert.match(text,/réponses/);
    const revoke=page.waitForResponse(r=>r.url().endsWith('/ai-review/revoke')&&r.request().method()==='POST');
    await dialog.getByRole('button',{name:'Retirer la décision'}).click();
    assert.equal((await revoke).status(),200);
    await dialog.getByText('La décision a été retirée.').waitFor();
    assert.deepEqual(serverErrors,[], 'API returned server errors');
    console.log('AUTHENTICATED_UI_API_REVIEW_AND_REVOKE_OK');
  } finally {await browser.close(); server.close();}
})().catch(error=>{console.error(error.stack); server.close(); process.exitCode=1;});
