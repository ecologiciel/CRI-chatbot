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

test('public chat preserves uncertain submissions and restores confirmed rejections', async () => {
  const built = await esbuild.build({ stdin: {
    contents: `import React from 'react'; import {createRoot} from 'react-dom/client'; import {DemoChat} from './src/components/public/demo-chat'; createRoot(document.getElementById('root')).render(<DemoChat tenantSlug="fixture"/>);`,
    resolveDir: path.join(__dirname, '..'), loader: 'tsx',
  }, bundle: true, write: false, platform: 'browser', jsx: 'automatic' });
  const javascript = built.outputFiles[0].text.replaceAll('</script', '<\\/script');
  let count = 0;
  const server = http.createServer((request, response) => {
    if (request.url === '/') return response.end(`<div id="root"></div><script>${javascript}</script>`);
    response.setHeader('content-type', 'application/json');
    if (request.url.endsWith('/session')) return response.end(JSON.stringify({tenant_name:'Fixture'}));
    if (request.url.endsWith('/messages')) {
      count++;
      if (count === 1) { response.statusCode = 409; return response.end(JSON.stringify({detail:'Une réponse est déjà en cours pour cette conversation.'})); }
      if (count === 2) { response.statusCode = 429; return response.end(JSON.stringify({detail:'Veuillez patienter une minute avant d’envoyer un nouveau message.'})); }
      if (count === 3) { response.statusCode = 429; return response.end(JSON.stringify({detail:'La démonstration est très sollicitée. Réessayez dans une minute.'})); }
      if (count === 4) { response.statusCode = 503; return response.end(JSON.stringify({detail:'La démonstration est occupée. Réessayez dans un instant.'})); }
      if (count === 5) { response.statusCode = 429; return response.end(JSON.stringify({detail:'unknown upstream rate limit'})); }
      response.statusCode = 504; return response.end(JSON.stringify({detail:'timeout'}));
    }
    response.statusCode = 404; response.end('{}');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  let browser;
  try {
    browser = await chromium.launch({headless:true, ...(process.env.CHROME_PATH && {executablePath:process.env.CHROME_PATH})});
    const page = await browser.newPage();
    await page.goto(`http://127.0.0.1:${server.address().port}`);
    const question = page.getByLabel('Votre question');
    await question.fill('Question en cours');
    await page.getByRole('button', {name:'Envoyer'}).click();
    await page.getByText('Une réponse est déjà en cours pour cette conversation.').waitFor();
    assert.equal(await question.inputValue(), 'Question en cours');
    await question.fill('Question limitée');
    await page.getByRole('button', {name:'Envoyer'}).click();
    await page.getByText('Veuillez patienter une minute avant d’envoyer un nouveau message.').waitFor();
    assert.equal(await question.inputValue(), 'Question limitée');
    assert.equal(await page.getByText('Question limitée', {exact:true}).count(), 0);
    await question.fill('Question globale');
    await page.getByRole('button', {name:'Envoyer'}).click();
    await page.getByText('La démonstration est très sollicitée. Réessayez dans une minute.').waitFor();
    assert.equal(await question.inputValue(), 'Question globale');
    await question.fill('Question en attente');
    await page.getByRole('button', {name:'Envoyer'}).click();
    await page.getByText('La démonstration est occupée. Réessayez dans un instant.').waitFor();
    assert.equal(await question.inputValue(), 'Question en attente');
    await question.fill('Question incertaine');
    await page.getByRole('button', {name:'Envoyer'}).click();
    await page.getByText(/Le résultat est inconnu/).waitFor();
    assert.equal(await question.inputValue(), '');
    assert.equal(await page.getByText('Question incertaine', {exact:true}).count(), 1);
    await question.fill('Question expirée');
    await page.getByRole('button', {name:'Envoyer'}).click();
    await page.getByText(/Le résultat est inconnu/).waitFor();
    assert.equal(await question.inputValue(), '');
    assert.equal(await page.getByText('Question expirée', {exact:true}).count(), 1);
    assert.equal(count, 6);
  } finally {
    if (browser) await browser.close();
    await new Promise(resolve => server.close(resolve));
  }
});
