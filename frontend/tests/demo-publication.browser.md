# Test navigateur local de publication

Ce test utilise uniquement une API simulée et refuse les requêtes extérieures. Il ne vérifie pas le serveur API ni la qualité des documents.

1. Dans `frontend`, construire l'interface avec `NEXT_PUBLIC_API_URL=http://127.0.0.1:34571` et `NEXT_PUBLIC_BASE_PATH` vide.
2. Démarrer `next start -H 127.0.0.1 -p 34571` depuis ce même répertoire.
3. Renseigner `CHROME_PATH` avec le chemin de Chrome et, si nécessaire, `PLAYWRIGHT_CORE_PATH` avec celui du module `playwright-core`, puis exécuter `node tests/demo-publication.browser.cjs`.
4. Arrêter le serveur de test. Ne pas réutiliser une instance reliée à une API réelle.
