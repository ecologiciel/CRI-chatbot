# Préparer le tenant ONSSA pour une présentation

La commande `python -m app.scripts.prepare_onssa_presentation` supprime les
données de test du tenant `onssa` tout en préservant uniquement le corpus dont
le titre et l'URL correspondent au manifeste officiel. Elle refuse les autres
slugs, un manifeste hors domaines ONSSA, un corpus sans document officiel
indexé, les documents inattendus et une confirmation qui ne correspond plus à
l'inventaire courant.

Elle n'est à exécuter qu'au cours d'une fenêtre de maintenance annoncée, après
arrêt des writers/consommateurs et après une sauvegarde chiffrée fraîche
restaurée dans un environnement isolé. En cas d'échec, le tenant reste inactif
afin d'empêcher la reprise sur un état partiel.

## Inventaire obligatoire

Depuis le VPS, monter le manifeste en lecture seule et lancer d'abord :

```bash
cd /opt/chatbot-demo
docker compose --env-file .env.demo -f docker-compose.hostinger.yml run --rm \
  -v "$PWD/docs/demos/onssa/manifest.json:/manifest.json:ro" \
  backend python -m app.scripts.prepare_onssa_presentation --manifest /manifest.json
```

Vérifier que `safe_to_apply` vaut `true`, que les documents présents dans
`preserved_document_ids` sont les sources attendues, et conserver le champ
`digest`. Une source du manifeste absente est informative : elle ne doit pas
être importée automatiquement. Examiner les documents inattendus avant de les
retirer. Pour un document confirmé comme fiche de test, relancer l'inventaire
avec `--quarantine-document <UUID>`, puis reprendre exactement ces options
avec le nouveau digest lors de l'application. L'outil refuse les identifiants
inconnus ou correspondant à une entrée du manifeste. Le retrait exclut la fiche
de la recherche et conserve le fichier et les passages pour réexamen.

## Application contrôlée

Créer le mot de passe hors dépôt, le passer uniquement par l'environnement du
processus, puis utiliser le digest de l'inventaire qui vient d'être contrôlé :

```bash
read -r -s ONSSA_PRESENTATION_ADMIN_PASSWORD
export ONSSA_PRESENTATION_ADMIN_PASSWORD
docker compose --env-file .env.demo -f docker-compose.hostinger.yml run --rm \
  -e ONSSA_PRESENTATION_ADMIN_PASSWORD \
  -v "$PWD/docs/demos/onssa/manifest.json:/manifest.json:ro" \
  backend python -m app.scripts.prepare_onssa_presentation \
    --manifest /manifest.json --apply --confirm-plan-digest '<digest>' \
    --admin-email '<adresse-professionnelle>' --admin-full-name '<nom-affiché>'
unset ONSSA_PRESENTATION_ADMIN_PASSWORD
```

L'opération vide les conversations, contacts, campagnes, escalades,
évaluations, dossiers et files tenant ONSSA ; elle vide aussi les files
partagées attachées à ONSSA, invalide les sessions des anciens administrateurs,
désactive leurs comptes et crée un unique `admin_tenant`. Les documents,
fichiers MinIO et vecteurs du corpus officiel sont préservés. La suppression
d'objets est limitée au dossier MinIO des imports manuels de dossiers et
exclut les fichiers de la base de connaissances. La configuration WhatsApp est retirée et un événement d'audit sans
contenu sensible est écrit.

Après l'opération, vérifier le compte dans `/admin`, le corpus dans la base de
connaissances et le chat dans `/onssa`. Pour le test d'upload, utiliser un seul
document synthétique sans donnée personnelle, le valider manuellement, vérifier
son indexation et le supprimer dans le back-office avant la présentation.
