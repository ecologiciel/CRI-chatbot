# Comparaison appariée des 40 questions ONSSA

Cette analyse reprend les tentatives archivées de la comparaison précédente ;
elle ne lance aucun appel au fournisseur. Les conditions sont reliées par leur
identifiant de cas ; l'outil ne peut pas vérifier à lui seul que le texte de
chaque question, le contexte, le modèle et les documents étaient identiques.
Les observations ne sont pas une validation métier ou linguistique.

| Référence | Variante sans erreur signalée | Variante en erreur technique |
|---|---:|---:|
| Sans erreur technique signalée | 20 | 5 |
| En erreur technique | 1 | 14 |

Les 40 identifiants sont présents dans les deux conditions. Sur les 20 paires
sans erreur technique signalée dans les deux conditions et dotées des deux
durées, la médiane des écarts « variante moins référence » est de −0,195 s :
la variante est plus rapide pour 12 paires et plus lente pour 8. Ce résultat
exclut 20 paires en échec dans au moins une condition ; il ne représente ni la
latence de tous les essais ni celle des visiteurs. Les conditions n'étant pas
un essai randomisé contrôlé, il ne permet pas d'attribuer un effet au code.

Une réponse sans erreur signalée peut être inexacte, incomplète ou citer une
source inadéquate. Les résultats ne démontrent donc ni précision ni
disponibilité générale. Les causes exactes des erreurs historiques ne sont pas
reconstituables à partir de ces seules données.

Pour recalculer les agrégats sur le fichier de résultats local protégé :

```bash
python scripts/analysis/summarize-response-evaluation.py CHEMIN_RESULTATS.json \
  --baseline baseline --candidate candidate
```

Le rapport n'imprime ni réponses, ni questions, ni identifiants de cas, ni
messages d'erreur ; le fichier d'entrée peut toutefois contenir des données
sensibles et doit rester protégé. Les doublons sont refusés ; les cas absents,
non tentés ou de statut inconnu ne sont pas comptés comme réussites. Les
prochains essais doivent préserver le contexte de chaque condition, suivre les
causes et durées, et soumettre réponses et sources à une relecture compétente,
notamment arabophone.
