# Amorçage des comptes de démonstration

La version candidate exige un mot de passe distinct pour créer automatiquement le compte administrateur ONSSA : `DEMO_TENANT_ADMIN_PASSWORD` doit être renseigné et différent de `DEMO_ADMIN_PASSWORD` (qui provient ici de `SEED_ADMIN_PASSWORD`). Une absence ou une réutilisation bloque la création du compte ; si l'institution n'existe pas encore, la vérification est effectuée avant sa création. Si le compte existe déjà, son mot de passe n'est ni lu ni modifié par cette vérification.

Cette modification ne corrige pas les comptes existants. Chaque titulaire doit changer son propre mot de passe exposé, avec une valeur unique, et les sessions doivent être révoquées selon la procédure d'authentification. Ne transmettez pas de mot de passe par conversation, ticket ou commande enregistrée dans l'historique. Les sauvegardes peuvent toujours contenir d'anciens secrets : leur accès et la révocation des secrets restent à gérer séparément.

Pour le déploiement avec l'override local Hostinger, le service `demo-bootstrap` utilise sa propre image ; les scripts de déploiement la construisent explicitement. L'image doit contenir cette version du script avant de lancer l'amorçage. Les autres modes de déploiement doivent vérifier séparément l'image utilisée : la modification du fichier Compose seul ne met pas à jour le code d'une image existante.

La création initiale demande une configuration sécurisée distincte. Après changement du mot de passe d'un compte existant, la valeur historique d'amorçage ne permet plus nécessairement au script d'import de se connecter ; ne remettez pas l'ancien mot de passe en service pour contourner cet échec. Prévoyez une procédure de réexécution utilisant des identifiants appropriés et protégés.
