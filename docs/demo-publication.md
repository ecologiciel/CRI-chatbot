# Publication du chat web

Une nouvelle démonstration créée dans l’interface est privée par défaut. Après vérification des documents et des réponses, un super-administrateur peut publier ou retirer le chat depuis la liste des institutions.

Pour les intégrations, `PATCH /api/v1/tenants/{id}/demo-publication` accepte uniquement `{"enabled": true}` ou `{"enabled": false}`. La modification est tracée et ne remplace pas les autres réglages publics. Pour la publication, l’institution doit être active et ne pas présenter de création incomplète.

**Changement de compatibilité :** `PATCH /api/v1/tenants/{id}` ne peut plus modifier `public_config.web_enabled`. Une valeur différente renvoie 409 ; une configuration sans ce champ conserve l’état existant. Les clients qui publient actuellement par le PATCH générique doivent être adaptés avant la mise en service de cette version.

La publication n’est pas une validation métier et ne vérifie pas automatiquement qu’un document utilisable ou autorisé pour l’IA est présent. Ces contrôles restent à réaliser ; ne présentez pas une réponse comme validée par l’institution sans sa relecture.
