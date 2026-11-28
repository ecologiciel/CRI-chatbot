/* Browser rendering with a synthetic API; no production session or provider. */
const assert = require('node:assert/strict');
const http = require('node:http');
const path = require('node:path');
const { test } = require('node:test');
const esbuild = require('esbuild');
const { chromium } = require('playwright');

test('public chat shows the disclaimer and makes only safe source URLs clickable', async () => {
  const built = await esbuild.build({
    stdin: {
      contents: `import React from 'react'; import {createRoot} from 'react-dom/client'; import {DemoChat} from './src/components/public/demo-chat'; createRoot(document.getElementById('root')).render(<DemoChat tenantSlug="fixture"/>);`,
      resolveDir: path.join(__dirname, '..'), loader: 'tsx',
    }, bundle: true, write: false, platform: 'browser', jsx: 'automatic',
  });
  const javascript = built.outputFiles[0].text.replaceAll('</script', '<\\/script');
  const server = http.createServer(async (request, response) => {
    if (request.url === '/') return response.end(`<div id="root"></div><script>${javascript}</script>`);
    response.setHeader('content-type', 'application/json');
    if (request.url.endsWith('/session')) return response.end(JSON.stringify({tenant_name:'Fixture'}));
    if (request.url.endsWith('/messages')) return response.end(JSON.stringify({
      answer: 'Réponse de test', disclaimer: 'Vérifiez auprès de la source.', sources: [
        {title:'Source valide',url:'https://example.org/source'},
        {title:'Lien dangereux',url:'javascript:alert(1)'},
        {url:null},
      ],
    }));
    response.statusCode = 404; response.end('{}');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  let browser;
  try {
    browser = await chromium.launch({headless:true, ...(process.env.CHROME_PATH && {executablePath:process.env.CHROME_PATH})});
    const page = await browser.newPage();
    await page.goto(`http://127.0.0.1:${server.address().port}`);
    await page.getByLabel('Votre question').fill('Question de test');
    await page.getByRole('button', {name:'Envoyer'}).click();
    await page.getByText('Vérifiez auprès de la source.').waitFor();
    assert.equal(await page.getByRole('link', {name:'Source valide'}).count(), 1);
    assert.equal(await page.getByRole('link', {name:'Lien dangereux'}).count(), 0);
    assert.equal(await page.getByText('Document sans titre').count(), 1);
  } finally {
    if (browser) await browser.close();
    await new Promise(resolve => server.close(resolve));
  }
});
