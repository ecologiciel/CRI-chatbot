# Résumé technique Gemini

Le script `scripts/monitoring/gemini_diagnostic_summary.py` lit des lignes de journal JSON sur son entrée standard et produit uniquement des compteurs de catégories et des tranches de durée. Il n'écrit pas les questions, réponses, identifiants de trace, noms d'institution ni messages d'erreur. Exemple depuis le VPS :

La version 2 du résumé distingue les causes observées au déclenchement d'un modèle de secours (`fallback_trigger_categories`) des erreurs finales (`terminal_error_categories`). `daily_request_quota_fallbacks` compte seulement les bascules dont la réponse structurée indique explicitement un quota quotidien de requêtes ; zéro ne prouve pas que le quota quotidien était disponible. Une bascule peut se terminer par un succès : ne pas additionner ces compteurs pour estimer les échecs. Les tranches `gemini_fallback` mesurent le temps écoulé jusqu'au déclenchement du secours, pas le temps total de la requête. Les anciens événements sans code ou type connu sont classés comme inconnus ; l'absence de code ne prouve pas l'absence d'erreur fournisseur.

```bash
set -o pipefail
docker logs --since=1h --tail=20000 chatbot-demo-backend-1 2>&1 | python3 scripts/monitoring/gemini_diagnostic_summary.py
```

Les compteurs d'événements ne représentent pas un nombre de conversations : une requête peut entraîner plusieurs tentatives, un changement de modèle et un résultat final. Les catégories d'erreurs ne concernent que les événements `gemini_error` finaux comportant des champs structurés reconnaissables ; une erreur non classée est indiquée comme inconnue. Les réponses vides et incomplètes sont comptées séparément. Les durées sont réparties en tranches non cumulatives, uniquement lorsque l'événement contient une durée exploitable. Les lignes non JSON sont comptées sans être reproduites.

Le résumé ne prouve ni l'exactitude des réponses, ni la disponibilité générale du service. Il ne conserve pas les journaux : `docker logs` ne lit que le conteneur courant et la fenêtre demandée peut être tronquée par `--tail` ou la rotation. Une panne de collecte, un remplacement du conteneur ou une absence d'événement ne démontrent pas une absence d'erreur. Prévoir séparément une collecte sécurisée, sa rétention, les droits d'accès et les alertes avant toute utilisation comme surveillance continue.

## Instantanés périodiques locaux

Le service et le timer systemd peuvent enregistrer dans le journal système un résumé des 90 secondes précédentes chaque minute. Ces fenêtres se chevauchent : **il ne faut pas additionner leurs compteurs**. Chaque résultat indique que sa couverture n'est pas vérifiée ; des indicateurs signalent un redémarrage dans la fenêtre, un changement de conteneur pendant la lecture ou une possible limite de lignes. Une panne de Docker ou de collecte produit un événement d'échec générique, sans le message brut.

Ce mécanisme ne récupère pas les journaux d'un conteneur déjà supprimé et ne prouve pas l'absence d'autres pertes, notamment après interruption du timer ou rotation des journaux Docker. Le journal système est local au VPS ; sa rétention, les accès et une copie indépendante restent à établir. Aucun destinataire d'alerte n'est configuré. L'installation doit être testée isolément avant activation.

Si les unités sont installées, `systemctl status chatbot-gemini-snapshot.timer` indique si le timer est actif et `journalctl -u chatbot-gemini-snapshot.service --since '1 hour ago'` permet de consulter les résultats. Contrôler aussi que les horodatages avancent et rechercher `gemini_snapshot_failed` : un timer actif ne prouve pas que la collecte fonctionne. Pour interrompre cette collecte locale, utiliser `systemctl disable --now chatbot-gemini-snapshot.timer`.

Un contrôle local optionnel `check_gemini_snapshot.py` vérifie que le timer de collecte est actif et activé, et que le dernier résultat valide a moins de trois minutes. Les unités `chatbot-gemini-watchdog` peuvent exécuter ce contrôle toutes les deux minutes. Leur état et leurs résultats sont consultables avec `systemctl status chatbot-gemini-watchdog.timer` et `journalctl -u chatbot-gemini-watchdog.service`. Une erreur est enregistrée localement et donne un code de sortie non nul, mais aucun message n'est envoyé à un responsable. Ce contrôle partage le même VPS et ne peut pas alerter si celui-ci ou son propre timer est arrêté ; une supervision indépendante reste nécessaire. La fraîcheur d'un résumé ne prouve pas que tous les événements ont été collectés.
