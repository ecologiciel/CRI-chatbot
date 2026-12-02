# Résumé technique Gemini

Le script `scripts/monitoring/gemini_diagnostic_summary.py` lit des lignes de journal JSON sur son entrée standard et produit uniquement des compteurs de catégories et des tranches de durée. Il n'écrit pas les questions, réponses, identifiants de trace, noms d'institution ni messages d'erreur. Exemple depuis le VPS :

```bash
set -o pipefail
docker logs --since=1h --tail=20000 chatbot-demo-backend-1 2>&1 | python3 scripts/monitoring/gemini_diagnostic_summary.py
```

Les compteurs d'événements ne représentent pas un nombre de conversations : une requête peut entraîner plusieurs tentatives, un changement de modèle et un résultat final. Les catégories d'erreurs ne concernent que les événements `gemini_error` finaux comportant des champs structurés reconnaissables ; une erreur non classée est indiquée comme inconnue. Les réponses vides et incomplètes sont comptées séparément. Les durées sont réparties en tranches non cumulatives, uniquement lorsque l'événement contient une durée exploitable. Les lignes non JSON sont comptées sans être reproduites.

Le résumé ne prouve ni l'exactitude des réponses, ni la disponibilité générale du service. Il ne conserve pas les journaux : `docker logs` ne lit que le conteneur courant et la fenêtre demandée peut être tronquée par `--tail` ou la rotation. Une panne de collecte, un remplacement du conteneur ou une absence d'événement ne démontrent pas une absence d'erreur. Prévoir séparément une collecte sécurisée, sa rétention, les droits d'accès et les alertes avant toute utilisation comme surveillance continue.
