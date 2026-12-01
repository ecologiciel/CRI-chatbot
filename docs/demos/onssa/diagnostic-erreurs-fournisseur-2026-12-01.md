# ONSSA — diagnostic des appels au fournisseur, 1er décembre 2026

## Périmètre et constat

Un diagnostic distinct de la comparaison principale a enregistré 12 questions et leurs appels de génération, exécutés dans un processus backend expérimental avec les données ONSSA. Il ne couvre ni l’interface web ni la totalité des 40 questions comparées précédemment. Les réponses et leurs sources n’ont pas fait l’objet d’une validation humaine.

Sur ces 12 observations, cinq comprennent au moins une réponse HTTP 429 du fournisseur ; sept n’en comprennent pas. Une observation présente une erreur interne, dans le groupe ayant reçu un 429. La médiane des durées de ces cinq observations est de 8,73 secondes, contre 2,32 secondes pour les sept autres. Les 47 appels enregistrés comprennent 14 réponses 429 et 33 appels sans statut d’erreur signalé par ce diagnostic. Plusieurs appels peuvent appartenir à une même question.

Ces chiffres décrivent un petit échantillon observationnel, sans attribution causale certaine ni mesure de disponibilité générale. Ils ne suffisent pas à expliquer les 15 et 19 échecs techniques observés dans la comparaison séparée de 40 questions par variante. Les échecs ne doivent pas être comptés comme des réponses fausses ou comme des abstentions justes.

Le même jour, un diagnostic ultérieur a identifié un quota journalier gratuit épuisé sur les deux modèles testés. La structure exacte de cette erreur, telle que conservée par l’application, reste à vérifier après réinitialisation du quota. Les changements de temporisation et de retentative déployés depuis ces observations n’ont pas encore été mesurés avec la même série.

## Vérification à reprendre après réinitialisation

1. Rejouer les mêmes questions et leurs variantes, avec des conditions et un corpus documentés, sans considérer un seul essai comme représentatif de la variabilité du modèle.
2. Conserver séparément, par tentative, succès, échec technique, non-tenté, statut fournisseur lorsqu’il est disponible sans contenu sensible, et durée ; relever les nombres ainsi que les médianes et percentiles lorsque l’échantillon le permet.
3. Comparer les résultats avant et après correction, les appels par question et les latences. Ne pas assimiler un 429 à un quota journalier sans preuve structurée.
4. Faire relire les réponses et les sources par un spécialiste et les réponses arabes par un relecteur arabophone ; ne pas attribuer cette validation à l’ONSSA sans son intervention.

Source locale du comptage : `var/evaluation-multi-institution-2026-11-30/diagnostic-mesure-20261201.json` dans l’espace de travail d’évaluation. Ce fichier contient les observations brutes ; ne pas le publier sans revue de son contenu.
