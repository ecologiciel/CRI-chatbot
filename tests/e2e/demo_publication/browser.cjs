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
    const page=await browser.newPage();
    const errors=[]; let createdBody; let tenantId;
    page.on('response', async r => {
      const path=new URL(r.url()).pathname;
      if(path.startsWith('/api/') && r.status()>=500) errors.push(path);
      if(path==='/api/v1/tenants/' && r.request().method()==='POST' && r.status()===201) tenantId=(await r.json()).id;
    });
    page.on('request', r=>{if(new URL(r.url()).pathname==='/api/v1/tenants/' && r.method()==='POST') createdBody=r.postDataJSON();});
    await page.goto('http://127.0.0.1:8080/admin/login');
    await page.getByLabel('Email').fill('fixture@example.com');
    await page.getByLabel('Mot de passe').fill('FixturePassword123!');
    await page.getByRole('button',{name:'Se connecter'}).click();
    await page.waitForURL(/\/admin\/sa\/tenants$/, {timeout:30000});
    await page.getByRole('link',{name:'Créer une démonstration'}).click();
    await page.getByLabel('Nom de l’institution').fill('Institution fictive');
    await page.getByRole('button',{name:'Créer la démonstration'}).click();
    await page.waitForURL(/\/admin\/sa\/tenants$/, {timeout:60000});
    const row=page.getByRole('row').filter({hasText:'Institution fictive'});
    await row.waitFor({timeout:30000});
    assert.equal(createdBody.public_config.web_enabled,false);
    assert.equal(await row.getByRole('link',{name:'Ouvrir le chatbot'}).count(),0);
    const check = async expected => assert.equal((await page.request.post('http://127.0.0.1:8080/api/v1/public/institutionfictive/session')).status(), expected);
    await check(404);
    const published=page.waitForResponse(r=>r.url().endsWith('/demo-publication')&&r.request().method()==='PATCH');
    await row.getByRole('button',{name:'Publier le chat web'}).click();
    assert.equal((await published).status(),200);
    await row.getByRole('link',{name:'Ouvrir le chatbot'}).waitFor();
    await check(200);
    const removed=page.waitForResponse(r=>r.url().endsWith('/demo-publication')&&r.request().method()==='PATCH');
    await row.getByRole('button',{name:'Retirer le chat web'}).click();
    assert.equal((await removed).status(),200);
    await row.getByRole('button',{name:'Publier le chat web'}).waitFor();
    await check(404);
    assert(tenantId); assert.deepEqual(errors,[]);
    console.log('PUBLICATION_BROWSER_REAL_SERVICES_OK');
  } finally {await browser.close(); server.close();}
})().catch(error=>{console.error(error.stack);server.close();process.exitCode=1;});
