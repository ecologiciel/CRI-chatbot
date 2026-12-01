# Suivi de l'usage des modèles d'IA

Les compteurs Redis par institution et mois UTC sont des **indicateurs techniques**, pas une facture, une limite budgétaire ni une preuve de la consommation totale. Vérifier la consommation et les éventuels frais dans la console du fournisseur et dans le contrat applicable. Définir les alertes et limites de facturation auprès du fournisseur avant une utilisation payante.

Pour les traitements d'indexation, les nouveaux compteurs enregistrent chaque lot d'embeddings terminé avant de lancer le suivant : l'échec d'un lot ultérieur n'efface pas les lots déjà enregistrés. À partir de cette modification, `request_count` augmente une fois par lot d'embeddings terminé ; avant, il augmentait une fois pour toute la demande d'embeddings. Il inclut également des appels de génération : les périodes historiques et nouvelles ne sont donc pas directement comparables. Si l'écriture Redis échoue après une réponse du fournisseur, le traitement est arrêté, mais il peut rester une consommation non enregistrée.

Le déploiement est progressif : le worker d'apprentissage peut encore utiliser l'ancien comptage tant que son image n'a pas été remplacée avec une possibilité de retour arrière vérifiée. Les totaux d'un même mois peuvent donc mélanger les deux méthodes.

Les tokens d'embedding peuvent être estimés lorsque le fournisseur ne communique pas de métadonnées. Pour la génération, des métadonnées manquantes peuvent actuellement apparaître comme zéro. Les erreurs, délais dépassés, réponses inutilisables ou interruptions peuvent aussi correspondre à des opérations facturables non enregistrées. Les compteurs ne distinguent pas encore tous les modèles ou composantes tarifaires et ne produisent aucun montant fiable. Les clés mensuelles expirent au bout d'environ 90 jours : ne pas les utiliser comme registre financier ou historique durable.

Le système doit encore intégrer une comptabilisation durable, marquer les usages inconnus ou estimés, rapprocher les données de facturation et surveiller des budgets par institution avant de présenter le suivi des coûts comme prêt pour la production.
