# Vérification navigateur de publication

`run.sh` crée un réseau interne et des services PostgreSQL, Redis, MinIO et Qdrant jetables ; il construit l'interface candidate et monte les deux fichiers API candidats dans une copie de l'image API active. Il nécessite les images Docker indiquées dans le script, dont `codex-fixture-browser:1.56.1`. Les identifiants sont fictifs. Le scénario crée et publie une institution fictive puis la retire ; aucun fournisseur IA n'est appelé. Il ne mesure pas la pertinence des réponses ni le parcours d'import des documents.
