# Autorisation de traitement par un fournisseur d’IA

Ce document décrit une règle d'exploitation pour les démonstrations. Elle doit
être adaptée et approuvée par chaque institution avant l'utilisation de données
réelles ; elle ne constitue pas une validation juridique ou contractuelle.

## Périmètre par défaut d'une démonstration

- Utiliser des documents publics, actuels et dont la réutilisation a été
  vérifiée, ou des jeux de données entièrement fictifs. Noter pour chaque
  document son origine, sa version et la personne qui l'a approuvé.
- Ne pas importer de dossiers personnels, pièces d'identité, secrets, données
  confidentielles ou soumises à restriction sans une décision écrite propre à
  l'institution, une analyse de risque et les accords nécessaires avec le
  fournisseur et l'hébergeur.
- Ne pas saisir de données réelles confidentielles ou personnelles dans les
  questions de démonstration. Les utilisateurs doivent en être informés.
- Avant d'élargir ce périmètre, déterminer les données, fournisseurs et modèles
  réellement utilisés, les lieux de traitement, la durée de conservation, les
  sous-traitants et les mesures de protection applicables. La configuration du
  compte et le contrat doivent être vérifiés ; ne pas déduire ces points du
  nom du fournisseur.

## Fonctionnement actuel et limites

L'import place un nouveau document en attente de validation. Un utilisateur
habilité doit confirmer sa provenance et autoriser explicitement sa transmission
au fournisseur d'IA avant que l'API ne lance l'indexation ; la décision est
journalisée. Cette confirmation est une déclaration humaine, pas une détection
ou une garantie d'absence de données personnelles. Elle ne couvre pas
rétroactivement les documents déjà approuvés, ni toutes les réindexations et
ni le contenu des questions et conversations. Les filtres de masquage peuvent
manquer des données ou en masquer excessivement : ils ne constituent pas une
anonymisation garantie.

Avant une démonstration, l'opérateur contrôle manuellement les documents déjà
publiés, les réponses et les sources, ainsi que le texte présenté aux usagers.
En cas de doute sur le droit de transmettre un document, ne pas le valider et
solliciter le responsable de l'institution. Les modèles de politique de
confidentialité du dépôt sont des brouillons et ne doivent pas être publiés en
l'état.

## Médias WhatsApp

Dans les versions où cette mesure est déployée, le traitement des images et
messages audio par le modèle multimodal est neutralisé : les nouveaux médias ne
sont ni téléchargés ni transmis à Gemini par ce parcours ; l'utilisateur est
invité à envoyer une question écrite. Cela ne supprime pas les médias déjà
stockés ni ceux conservés par Meta. Le canal WhatsApp n'a pas été validé de bout
 en bout. Sa réactivation multimodale exige notamment une politique propre à
l'institution, l'information des utilisateurs, des autorisations vérifiables et
des tests de bout en bout. Les messages textuels restent soumis à leur propre
politique de traitement.
