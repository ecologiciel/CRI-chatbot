# Surveillance des workers depuis Windows

`scripts/monitoring/check-worker-containers.ps1` interroge la liste des conteneurs du projet Hostinger et examine sept workers nommés. Un état arrêté, manquant ou explicitement `unhealthy` déclenche une alerte après deux contrôles consécutifs ; une erreur d'accès à Hostinger est indiquée séparément comme contrôle indisponible. Le journal ne contient ni sortie brute de l'API ni identifiants.

Sur le poste de démonstration, la tâche Windows « Chatbot surveillance workers » exécute le contrôle toutes les dix minutes en session interactive. Le script et le CLI sont installés dans `%LOCALAPPDATA%\ChatbotDemoMonitor`. Le fichier `workers\state.json` contient le dernier résultat et `workers\events.log` les transitions d'alerte. L'icône de notification dépend de la session graphique.

Le contrôle observe le statut des conteneurs et non leur capacité à traiter une tâche : un worker bloqué peut rester `running`. Il dépend de ce PC, de sa connexion et des identifiants Hostinger ; il ne fonctionne pas lorsque le PC ou la session est arrêté. Une alerte indépendante et une surveillance de l'âge des tâches restent nécessaires pour une exploitation institutionnelle.

Les essais synthétiques peuvent être exécutés avec `powershell.exe -NoProfile -File scripts/monitoring/test-worker-containers.ps1`. Ils n'arrêtent aucun service et ne prouvent pas l'affichage d'une notification réelle.
