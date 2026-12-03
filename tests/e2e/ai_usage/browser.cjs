// Browser rendering check with a synthetic, intercepted API on an isolated network.
const { chromium } = require('playwright-core');
const assert = require('assert');

const tenant = '11111111-1111-4111-8111-111111111111';
const adminId = '22222222-2222-4222-8222-222222222222';
const response = (route, status, json) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(json) });

async function scenario(browser, mode, role) {
  const context = await browser.newContext();
  const page = await context.newPage();
  let usageRequests = 0;
  const payload = Buffer.from(JSON.stringify({sub: adminId, role, tenant_id: tenant})).toString('base64url');
  const token = `e30.${payload}.fixture`;
  await page.route('**/api/v1/**', async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === '/api/v1/auth/login' || path === '/api/v1/auth/refresh') {
      return response(route, 200, {access_token: token, refresh_token: 'fixture-refresh', token_type: 'bearer'});
    }
    if (path === '/api/v1/auth/me') {
      return response(route, 200, {id: adminId, email: 'fixture@example.invalid', full_name: 'Fixture', role, tenant_id: tenant, is_active: true});
    }
    if (path === '/api/v1/dashboard/analytics/ai-usage') {
      usageRequests++;
      assert.equal(request.headers()['x-tenant-id'], tenant);
      if (mode === 'error') return response(route, 503, {detail:'fixture unavailable'});
      if (mode === 'missing') return response(route, 200, {month:'2026-12',available:false,input_tokens:null,output_tokens:null,embedding_tokens:null,request_count:null});
      return response(route, 200, {month:'2026-12',available:true,input_tokens:120,output_tokens:8,embedding_tokens:45,request_count:2});
    }
    return response(route, 404, {detail:'not used by this rendering test'});
  });
  try {
    await page.goto('http://fixture-admin:3000/admin/login');
    await page.getByLabel('Email').fill('fixture@example.invalid');
    await page.getByLabel('Mot de passe').fill('fixture-password');
    await page.getByRole('button',{name:'Se connecter'}).click();
    await page.waitForURL(/\/admin\/dashboard$/, {timeout:30000});
    await page.goto('http://fixture-admin:3000/admin/analytics');
    if (role === 'viewer') {
      await page.getByRole('heading',{name:'Analytics'}).waitFor();
      assert.equal(await page.getByRole('heading',{name:'Utilisation IA observée'}).count(),0);
      assert.equal(usageRequests,0);
      return;
    }
    const heading = page.getByRole('heading',{name:'Utilisation IA observée'});
    await heading.waitFor();
    const card = heading.locator('xpath=../..');
    await card.getByText('Ces compteurs ne sont pas une facture ni un montant.', {exact:false}).waitFor();
    if (mode === 'ok') {
      await card.getByText('Jetons d’entrée génération').waitFor();
      assert.equal(await card.getByText('120',{exact:true}).count(),1);
    } else if (mode === 'missing') {
      await card.getByText('Aucun compteur disponible pour ce mois. Cela ne prouve pas une utilisation nulle.').waitFor();
    } else {
      await card.getByText('Impossible de charger les compteurs IA.').waitFor();
      await card.getByRole('button',{name:'Réessayer'}).click();
      await page.waitForTimeout(300);
      assert(usageRequests >= 2);
    }
  } finally { await context.close(); }
}

(async () => {
  const browser = await chromium.launch({executablePath:'/usr/bin/chromium-browser',headless:true,args:['--no-sandbox','--disable-dev-shm-usage']});
  try {
    for (const mode of ['ok','missing','error']) await scenario(browser, mode, 'admin_tenant');
    await scenario(browser, 'ok', 'viewer');
    console.log('AI_USAGE_BROWSER_MOCK_API_OK');
  } finally { await browser.close(); }
})().catch(error=>{console.error(error.stack);process.exitCode=1;});
