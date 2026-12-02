# Publication du chat web

Toute nouvelle institution créée par l’API est privée à la création ; une demande de création avec publication active est refusée. Après vérification des documents et des réponses, un super-administrateur peut publier ou retirer le chat depuis la liste des institutions.

Pour les intégrations, `PATCH /api/v1/tenants/{id}/demo-publication` accepte uniquement `{"enabled": true}` ou `{"enabled": false}`. La modification est tracée et ne remplace pas les autres réglages publics. Pour la publication, l’institution doit être active et ne pas présenter de création incomplète.

**Changement de compatibilité :** `PATCH /api/v1/tenants/{id}` ne peut plus modifier `public_config.web_enabled`. Une valeur différente renvoie 409 ; une configuration sans ce champ conserve l’état existant. Les clients qui publient actuellement par le PATCH générique doivent être adaptés avant la mise en service de cette version.

Dans la version candidate incluant les autorisations par document, la publication exige au moins un document validé avec un passage de sa version active, les métadonnées de provenance requises et une autorisation de génération liée à cet index. Le système vérifie aussi ponctuellement la présence d’un vecteur de dimension attendue dans la collection de cette institution. Si cette vérification est indisponible ou dépasse cinq secondes, la publication est refusée et peut être réessayée. Cette vérification ponctuelle ne prouve ni la qualité des réponses, ni l’autorisation de transmettre les questions des utilisateurs, ni la protection de tous les flux ; un document ou son vecteur peut devenir inutilisable après la publication. Ne présentez pas une réponse comme validée par l’institution sans sa relecture.
