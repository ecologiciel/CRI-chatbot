# Questions candidates pour évaluer la démo ONSSA

Le fichier `evaluation-candidats.json` contient 50 questions proposées : 45 avec
un passage attendu dans le corpus de démonstration et 5 pour lesquelles une
absence de réponse est à vérifier. Il inclut des questions en français et en
arabe. Toutes portent le marqueur `human_reviewed: false` : elles ne constituent
pas un jeu de référence validé et ne sont pas importées automatiquement.

Pour chaque question avec réponse attendue, le fichier indique le document,
un extrait littéral de la fiche locale et l'URL officielle associée. Les fiches
sont des extraits ou synthèses de démonstration datés de novembre 2026, et ne
remplacent pas les textes officiels. L'extrait indiqué n'est pas nécessairement
la seule source correcte.

Avant d'ajouter une question à l'évaluation opérationnelle :

1. Vérifier le contenu et son actualité sur le site officiel, ainsi que les
   autres documents de l'institution qui peuvent répondre à la question.
2. Confirmer que le passage proposé suffit à répondre, ou que la réponse est
   effectivement absente du corpus pour les cinq cas négatifs.
3. Vérifier la formulation et la traduction, puis ajouter la question et le
   document attendu dans **Base de connaissances → Évaluation RAG**.
4. Examiner la réponse générée et les passages cités séparément : retrouver un
   document parmi les cinq premiers ne prouve pas qu'une réponse est correcte.

Les documents ONSSA indexés pour cette démo sont en français. Pour le chat et
l'évaluation, une recherche sans filtre de langue est tentée si aucun passage
n'existe dans la langue demandée. La langue des documents consultés apparaît
dans les sources. Six questions arabes candidates ont retrouvé leur passage
attendu dans un essai exploratoire ; les traductions et les réponses générées
doivent encore être évaluées par des personnes compétentes avant de servir
d'indicateur de performance. Les tableaux, les PDF longs et les pages précises
nécessitent également un corpus représentatif supplémentaire.

## Interprétation des mesures de recherche

Pour les nouvelles évaluations, le « taux de cas avec au moins une source attendue @5 » compte la proportion de questions pour lesquelles au moins un des documents étiquetés est représenté dans les cinq premiers passages. Les anciens champs API `source_recall_at_3` et `source_recall_at_5` conservent cette signification historique ; ils ne mesurent pas la proportion de tous les documents attendus.

La « part moyenne des sources attendues retrouvées @5 » est calculée par question : nombre de documents attendus distincts retrouvés parmi les cinq premiers passages, divisé par le nombre de documents attendus, puis moyenne de ces proportions sur les questions évaluables. Plusieurs passages du même document ne comptent qu'une fois. Les cas négatifs, les étiquettes invalides et les recherches échouées ou non tentées ne figurent pas dans ce dénominateur ; leurs nombres sont rapportés séparément. Cette seconde mesure n'est pas recalculée pour les anciennes séries.

Ces chiffres ne prouvent ni qu'une réponse a été générée, ni qu'elle est exacte ou complète, ni que les sources la justifient. Ils dépendent de la qualité des documents étiquetés et de leur pertinence ; une relecture humaine reste indispensable.

Pour résumer une série expérimentale JSON sans recopier les réponses ni les
messages d'erreur, utiliser `python scripts/analysis/summarize-response-evaluation.py chemin-vers-resultats.json`.
L'outil sépare erreurs techniques, cas non tentés, résultats incomplets et cas
sans erreur signalée ; ces derniers ne sont pas des réponses validées. Les
durées manquantes sont comptées séparément et ne sont pas traitées comme zéro.
Une comparaison entre séries suppose de vérifier les mêmes questions, corpus,
conditions et périodes ; l'outil ne démontre pas leur comparabilité ni la
correction des réponses.
