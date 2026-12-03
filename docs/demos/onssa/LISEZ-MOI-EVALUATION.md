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

### Vérification préalable des contextes déclarés

L'outil expérimental `scripts/analysis/check-evaluation-context.py` compare
deux manifestes JSON locaux, l'un pour la référence et l'autre pour la
variante :

```bash
python scripts/analysis/check-evaluation-context.py reference.json variante.json
```

Chaque objet doit contenir `schema_version` (entier 1), `questions_sha256`,
`corpus_sha256`, `retrieval_config_sha256` (empreintes SHA-256 en minuscules),
`tenant`, `channel`, `generation_model` et `embedding_model` (chaînes non
vides). L'outil ne publie que les noms de champs manquants, invalides ou
différents, pas leurs valeurs ; son code de sortie est 0 si les champs déclarés
correspondent, 1 en cas d'écart et 2 si un fichier ne peut pas être lu.

Les empreintes doivent être capturées de façon reproductible à partir des
questions exactes, d'un inventaire complet du corpus réellement interrogeable
et de la configuration effective de recherche. Un outil local optionnel peut
calculer les empreintes des **octets exacts** de trois fichiers fournis et
créer un manifeste sans écraser un fichier existant :

```bash
python scripts/analysis/create-evaluation-context.py \
  --questions questions.json --corpus-inventory inventaire.json \
  --retrieval-config recherche.json --tenant institution --channel web \
  --generation-model modele-generation --embedding-model modele-embeddings \
  --output contexte.json
```

L'inventaire et la configuration doivent être capturés, sans secrets, depuis
l'environnement réellement utilisé ; ces outils ne réalisent pas cette capture.
Deux déclarations identiques peuvent être fausses ou incomplètes. La moindre
différence d'octets, même un espace, change l'empreinte. Le contrôle ne vérifie
pas non plus l'état du fournisseur ou des modèles,
l'ordre des appels, les temps, les réponses ou les sources. Un changement de
code ou de prompt est parfois l'objet même de la comparaison et doit être
documenté séparément. Ne conserver aucun secret dans les manifestes et les
protéger comme les données d'évaluation. La relecture humaine demeure requise.

### Comparaison expérimentale de deux exécutions protégées

Le lanceur expérimental `app.scripts.guarded_onssa_web_evaluation` fonctionne
à blanc par défaut et ne lance des conversations qu'avec `--execute`. Il
calcule des empreintes des cas, des passages publiés et vecteurs, de certains
paramètres et des fichiers Python présents dans l'application. Il arrête le
lot si un changement est observé entre deux questions ou après une erreur
technique. Le résultat créé est sensible et doit rester privé.

Pour chaque question réellement tentée, le lanceur expérimental peut compter
les événements structurés explicitement autorisés : appels de génération
réussis, retentatives, bascules, erreurs et codes fournisseur reconnus, ainsi
que les tokens déclarés sur les appels réussis. Aucun texte libre de journal
n'est enregistré dans cette télémétrie. Un événement n'est pas nécessairement
un appel unique, une absence d'événement ne prouve pas l'absence d'erreur, et
ces compteurs ne constituent pas une facture ni une mesure de disponibilité.

Le paramètre `--condition candidate` est une étiquette : il n'installe ni
n'active aucune correction. Il faut préparer et identifier séparément l'image
candidate et limiter les essais à des données autorisées. Les fichiers sources
relevés ne prouvent pas le code déjà chargé en mémoire ou l'image réellement
exécutée. Ces contrôles ne figent pas l'index et peuvent manquer un changement
transitoire entre deux lectures.

Sur deux fichiers de résultats protégés issus du lanceur :

```bash
python scripts/analysis/compare-guarded-evaluations.py reference.json variante.json
```

La comparaison refuse les questions, institutions, passages, vecteurs ou
paramètres relevés différents ou manquants ; elle signale séparément si les
fichiers sources correspondent. Les paramètres capturés ne sont pas exhaustifs
et le modèle du fournisseur peut varier. Les erreurs et cas non tentés restent
distincts des réponses sans erreur signalée, lesquelles ne sont pas pour autant
correctes ni validées par l'ONSSA.
