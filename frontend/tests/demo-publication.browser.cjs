const { chromium } = require(process.env.PLAYWRIGHT_CORE_PATH || 'playwright-core');
const assert = require('node:assert/strict');
const base = 'http://127.0.0.1:34571';
const id = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
const tenant = { id, name: 'Institution fictive', slug: 'institutionfictive', region: 'National', status: 'active', public_config: { web_enabled: false, disclaimer: 'Fixture notice' }, is_demo: true, conversation_retention_days: 7 };
let created = false;
let failUpdate = false;
let noSource = true;
let writes = [];
(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH, headless: true, args: ['--no-sandbox'] });
  try {
    const page = await browser.newPage();
    await page.route('**/*', async route => {
      const req = route.request(); const url = new URL(req.url());
      if (url.origin !== base) return route.abort();
      if (!url.pathname.startsWith('/api/')) return route.continue();
      const path = url.pathname;
      const respond = (body, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
      if (path === '/api/v1/auth/login') return respond({ access_token: 'fixture-access', refresh_token: 'fixture-refresh', token_type: 'bearer' });
      if (path === '/api/v1/auth/me') return respond({ id, email: 'fixture@example.com', full_name: 'Fixture', role: 'super_admin', is_active: true });
      if (path === '/api/v1/tenants/' && req.method() === 'GET') return respond({ items: created ? [tenant] : [], total: created ? 1 : 0, page: 1, page_size: 100 });
      if (path === '/api/v1/tenants/' && req.method() === 'POST') {
        const body = req.postDataJSON();
        assert.equal(body.public_config.web_enabled, false, 'creation must be private');
        assert.equal(body.name, 'Institution fictive');
        tenant.public_config = body.public_config; created = true;
        return respond(tenant, 201);
      }
      if (path === `/api/v1/tenants/${id}/demo-publication` && req.method() === 'PATCH') {
        const body = req.postDataJSON(); writes.push(body);
        assert.deepEqual(Object.keys(body), ['enabled']);
        if (failUpdate) return respond({ detail: 'synthetic error' }, 503);
        if (body.enabled && noSource) return respond({ error: 'TenantLifecycleBusyError', message: 'source missing' }, 409);
        tenant.public_config = { ...tenant.public_config, web_enabled: body.enabled };
        return respond(tenant);
      }
      if (path.startsWith('/api/v1/')) return respond({ items: [], total: 0, page: 1, page_size: 20 });
      return route.abort();
    });
    await page.goto(`${base}/login`);
    await page.getByLabel('Email').fill('fixture@example.com');
    await page.getByLabel('Mot de passe').fill('FixturePassword123!');
    await page.getByRole('button', {name: 'Se connecter'}).click();
    await page.waitForURL(/\/sa\/tenants$/, {timeout: 30000});
    await page.getByRole('link', {name: 'Créer une démonstration'}).click();
    await page.getByLabel('Nom de l’institution').fill('Institution fictive');
    await page.getByRole('button', {name: 'Créer la démonstration'}).click();
    await page.waitForURL(/\/sa\/tenants$/, {timeout: 30000});
    const row = page.getByRole('row').filter({hasText: 'Institution fictive'});
    await row.waitFor();
    assert.equal(await row.getByRole('link', {name:'Ouvrir le chatbot'}).count(), 0);
    await row.getByRole('button', {name:'Publier le chat web'}).click();
    await page.getByText(/Vérifiez que l’institution est active/).waitFor();
    assert.equal(await row.getByRole('link', {name:'Ouvrir le chatbot'}).count(), 0);
    noSource = false;
    await row.getByRole('button', {name:'Publier le chat web'}).click();
    await row.getByRole('link', {name:'Ouvrir le chatbot'}).waitFor();
    assert.equal(tenant.public_config.disclaimer.includes('Prototype'), true);
    await row.getByRole('button', {name:'Retirer le chat web'}).click();
    await row.getByRole('button', {name:'Publier le chat web'}).waitFor();
    assert.equal(await row.getByRole('link', {name:'Ouvrir le chatbot'}).count(), 0);
    failUpdate = true;
    await row.getByRole('button', {name:'Publier le chat web'}).click();
    await page.getByText('Impossible de modifier la publication').waitFor();
    assert.equal(await row.getByRole('link', {name:'Ouvrir le chatbot'}).count(), 0);
    assert.deepEqual(writes, [{enabled:true},{enabled:true},{enabled:false},{enabled:true}]);
    console.log('DEMO_PUBLICATION_BROWSER_FIXTURE_OK');
  } finally { await browser.close(); }
})().catch(error => { console.error(error.stack); process.exitCode = 1; });
