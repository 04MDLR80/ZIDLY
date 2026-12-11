# ZIDLY 1.2 (branche zidly-1.2, non déployée)

- **Produits** : catalogue par commerce (nom, description, prix en DH, photo, points par unité, actif ou désactivé). Les anciens « points par plat » sont repris tels quels, avec un prix à compléter.
- **Scanner QR** : page dédiée pour le propriétaire et les caissiers. Caméra activable et désactivable, retour visuel et vibration, puis solutions sans caméra : douchette USB, saisie du code, photo du QR.
- **Vente par produits** : choix des produits et des quantités, récapitulatif calculé par le serveur (client, solde actuel, points gagnés, nouveau solde), puis confirmation. Le crédit est atomique, et une clé d’idempotence empêche tout double crédit. Le ticket est facultatif, mais unique s’il est saisi.
- **Historique** : produits, quantités, total payé, employé ; filtres par date et par client ; export CSV avec les mêmes filtres. L’annulation reste réservée au responsable et refusée si les points ont déjà été dépensés.
- **Espace client** : historique par carte avec les produits, et solde mis à jour en direct avec une confirmation « +N points chez … ».
- Le formulaire « Créditer les plats » du Mode caisse passe par le même récapitulatif. Le crédit au montant est inchangé.

Migration additive au démarrage : nouvelles colonnes dans `dishes` et `ledger`, nouvelle table `ledger_items`, deux index. Aucune donnée existante n’est modifiée. Sauvegardez la base Neon avant le déploiement.

# ZIDLY 1.1.0

- Accueil commercial avec adresse de contact configurable et scénario de démonstration.
- Répertoire clients filtrable et paginé par commerce. Écran de personnalisation corrigé.
- Scanner QR fourni avec sa licence Apache 2.0. La lecture d’une image fonctionne sans téléchargement complémentaire.
- Connexions PostgreSQL réutilisées, opérations bloquantes exécutées dans les threads du serveur et portefeuille chargé en deux requêtes. Index ajoutés pour les consultations courantes.
- Formulaires bornés, limitation des connexions partagée par la base, en-têtes de navigateur renforcés et contrôle d’accès au domaine en production.
- Requête de statistiques adaptée à PostgreSQL, changements de mot de passe atomiques et points vérifiés sous concurrence.
- Configuration Docker, guide de déploiement Render/Neon et contrôle PostgreSQL reproductible.

La mise à jour ajoute les index et la table de limitation au démarrage. Sauvegardez la base avant toute mise à jour d’un environnement existant. Déployez et testez la configuration cible avant d’ouvrir les inscriptions.
