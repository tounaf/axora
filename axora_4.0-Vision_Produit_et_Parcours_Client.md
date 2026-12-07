# Axora — v4.0 : Vision produit et parcours client

**Statut :** Cadrage produit et scénario de validation  
**Périmètre :** Parcours conversationnels sur des données existantes ou dans un espace géré par Axora

## 1. Vision

Axora est un agent qui permet à un client d'accomplir des tâches sur ses données en dialoguant en langage naturel, sans devoir faire développer une fonctionnalité spécifique pour chaque besoin.

Le client peut :

1. **connecter** des données existantes — par exemple une base d'entreprise ou une plateforme e-commerce — et interagir avec elles ;
2. **commencer sans base de données**, décrire son activité et laisser Axora créer et gérer l'espace de données nécessaire à son usage personnel ou professionnel ;
3. combiner ces deux modes si son activité le requiert.

Le client exprime son besoin ; Axora transforme cette intention en actions et en données compréhensibles, lui demande les précisions nécessaires et rend les résultats consultables. La complexité technique de la structure ne doit pas être imposée au client.

### Promesse produit

> Décrire ce que l'on veut gérer ou comprendre, puis le faire avec Axora — sur ses données existantes ou dans un espace créé pour soi — sans développement spécifique.

## 2. Principe directeur

Axora doit être une **plateforme générique pilotée par conversation**, et non un catalogue de fonctionnalités métier à développer au cas par cas.

Les connecteurs, outils, interfaces et mécanismes de persistance sont des composants nécessaires s'ils permettent à l'agent de prendre en charge davantage de besoins différents sans code propre à chaque client. Chaque nouvelle capacité doit être évaluée par cette question :

> Permet-elle à un client d'accomplir davantage par conversation, sans développement spécifique ni administration technique ?

Une fonctionnalité qui ne renforce pas cette capacité doit être justifiée par une raison distincte avant d'être priorisée.

## 3. Deux modes, une même expérience

| Mode | Point de départ | Rôle d'Axora |
|---|---|---|
| **Connecter** | Le client dispose déjà de données ou d'une base. | Se connecter avec les droits autorisés, comprendre le modèle et répondre ou agir selon les permissions accordées. |
| **Créer** | Le client n'a pas de base adaptée à son besoin. | Proposer et gérer un espace Axora, structurer les informations progressivement et permettre de les consulter ou modifier par conversation. |

Ce sont deux parcours du même produit, pas deux agents distincts. Axora peut aussi relier ces usages si le client veut gérer certaines activités dans son espace Axora et consulter une source externe.

## 4. Scénario de validation prioritaire : gérer des projets dans un espace neuf

### 4.1 Contexte

Un client ouvre Axora sans connecter de base de données et demande :

> « Aide-moi à gérer mes projets et les tâches associées. »

Il ne connaît pas les termes de schéma, de table ou de relation et ne doit pas avoir à les apprendre.

### 4.2 Parcours attendu

1. **Comprendre le besoin**  
   Axora confirme le type de suivi souhaité et pose des questions courtes seulement lorsque les réponses changent réellement la structure ou les règles de gestion.

2. **Proposer un espace compréhensible**  
   Axora présente les informations qu'il propose de suivre — par exemple projets, objectifs, échéances, statuts et tâches — en langage métier, sans exposer de SQL ou de détail d'implémentation.

3. **Obtenir l'accord avant la création**  
   Axora résume ce qui sera créé et demande confirmation avant de mettre en place l'espace et ses premières règles.

4. **Créer et utiliser l'espace**  
   Après accord, le client peut créer un projet et des tâches en langage naturel, demander la liste des projets ou retrouver les tâches en retard. Axora confirme les changements et signale clairement les informations qu'il ne connaît pas.

5. **Faire évoluer l'espace par conversation**  
   Le client peut demander d'ajouter une information ou d'adapter son suivi. Axora explique l'impact de l'évolution et demande confirmation si elle touche des données existantes ou peut entraîner une perte.

6. **Retrouver ses données plus tard**  
   Après une nouvelle session ou un redémarrage d'Axora, le client retrouve son espace, ses projets et son historique conformément à son identité et à ses droits.

### 4.3 Résultat attendu

Le client a un espace de gestion personnel ou professionnel utilisable, créé sans écrire de code, sans concevoir manuellement une base et sans connecter une source externe. Il réalise des opérations utiles uniquement par conversation.

## 5. Parcours complémentaire : connecter des données existantes

Un client disposant déjà de données peut connecter une source qu'il est autorisé à utiliser, par exemple une base d'entreprise ou des données e-commerce.

Axora doit :

- expliquer les accès nécessaires et leur portée ;
- découvrir et présenter les données qu'il sait exploiter ;
- permettre des questions en langage naturel ;
- n'effectuer des écritures que si elles sont prises en charge et explicitement autorisées ;
- distinguer les données lues de la source des données créées dans un espace Axora.

Le parcours « connecter » ne doit pas être artificiellement bloqué par l'existence du parcours « créer », et inversement.

## 6. Frontières des données

L'architecture doit distinguer clairement :

1. **les données de contrôle Axora** : comptes, identité, conversations, configuration et informations nécessaires au fonctionnement du service ;
2. **les données gérées par Axora pour le client** : projets, tâches et autres informations créées dans son espace ;
3. **les données des sources connectées** : données détenues et administrées dans les systèmes externes du client.

Ces catégories peuvent avoir des propriétaires, des permissions, des politiques de sauvegarde et des règles de conservation différentes. Elles ne doivent pas être confondues dans un schéma métier commun par commodité.

La persistance des conversations et des utilisateurs reste importante pour rattacher l'historique à l'utilisateur courant et assurer la continuité entre sessions. C'est une capacité de plateforme au service de la vision, pas la définition de la vision Axora à elle seule.

## 7. Principes de comportement et de confiance

- **Clarifier plutôt que deviner** lorsqu'une ambiguïté peut mener à une structure ou une action incorrecte.
- **Montrer l'intention et l'impact** avant de créer un espace ou de modifier significativement des données.
- **Respecter les droits d'accès** des données connectées et isoler les espaces des différents utilisateurs.
- **Rendre les opérations visibles** : ce qui a été fait, ce qui a échoué et ce qui reste à confirmer.
- **Éviter la complexité technique côté client** : ne pas exiger de code, SQL ou administration de schéma pour les opérations courantes.
- **Préserver le contrôle du client** sur l'accès, l'export et la suppression de ses données, selon les capacités définies pour le produit.

## 8. Critères de réussite du scénario

Le parcours prioritaire sera considéré valide si un utilisateur peut :

1. démarrer sans connecter de base externe ;
2. expliquer son besoin en langage courant et obtenir une proposition compréhensible ;
3. confirmer puis créer son espace sans intervention de développement ;
4. créer, consulter et mettre à jour des projets et tâches par conversation ;
5. retrouver les informations après une nouvelle session ou un redémarrage ;
6. distinguer les données de son espace Axora des sources externes ;
7. voir Axora demander confirmation avant une création structurante ou une modification potentiellement destructive ;
8. terminer le parcours sans devoir comprendre ou manipuler une base de données.

Les essais doivent utiliser des demandes réalistes et mesurer les étapes nécessitant une intervention humaine, les erreurs de compréhension, les actions non confirmées et la capacité à retrouver les données. Une simple démonstration de chat sans persistance des changements ne suffit pas.

## 9. Conséquences pour les choix d'architecture

- L'espace géré par Axora est une capacité produit centrale, distincte de la persistance technique de l'historique.
- Une base interne Axora pour les comptes et conversations peut être nécessaire, mais ne doit pas absorber implicitement les données métier des clients.
- Le client ne devrait pas avoir à choisir ou administrer le moteur de données de son espace géré.
- Le modèle interne doit pouvoir évoluer à partir des besoins exprimés, avec des migrations et une politique de compatibilité appropriées.
- Les données connectées restent sous le contrôle de leur source ; Axora ne doit pas les copier dans son espace sans besoin explicite et règle claire.
- Les connecteurs et mécanismes de découverte restent essentiels au mode « connecter », mais ne remplacent pas le parcours « créer ».

## 10. Étapes suivantes

1. Valider le scénario projets/tâches avec quelques demandes concrètes et cas ambigus.
2. Parcourir le dépôt pour distinguer ce qui est déjà réutilisable de ce qui manque pour exécuter ce parcours de bout en bout.
3. Définir les limites de la première version : types de données initialement pris en charge, actions autorisées, confirmations, export et suppression.
4. Choisir le stockage géré Axora sur la base de ces exigences, en le séparant des données de contrôle et des sources connectées.
5. Implémenter et tester le parcours complet avant d'étendre le catalogue de cas d'usage.

## 11. Conclusion

La vocation d'Axora est de permettre au client de gérer et d'exploiter ses données en conversant, qu'elles existent déjà dans un système externe ou qu'elles soient créées dans un espace Axora. Le scénario de gestion de projets dans un espace neuf constitue le premier test de cette promesse.

La priorité n'est donc pas « ajouter une base de données » isolément. Elle est de démontrer qu'Axora peut créer un espace compréhensible, y enregistrer des données utiles, les retrouver et les faire évoluer par chat, sans développement spécifique.
