# ZIDLY 1.2 (branche zidly-1.2, non déployée)

- **Produits** : catalogue par commerce (nom, description, prix en DH, photo, points par unité, actif ou désactivé). Les anciens « points par plat » sont repris tels quels, avec un prix à compléter.
- **Scanner QR** : page dédiée pour le propriétaire et les caissiers. Caméra activable et désactivable, retour visuel et vibration, puis solutions sans caméra : douchette USB, saisie du code, photo du QR.
- **Vente par produits** : choix des produits et des quantités, récapitulatif calculé par le serveur (client, solde actuel, points gagnés, nouveau solde), puis confirmation. Le crédit est atomique, et une clé d’idempotence empêche tout double crédit. Le ticket est facultatif, mais unique s’il est saisi.
- **Historique** : produits, quantités, total payé, employé ; filtres par date et par client ; export CSV avec les mêmes filtres. L’annulation reste réservée au responsable et refusée si les points ont déjà été dépensés.
- **Espace client** : historique par carte avec les produits, et solde mis à jour en direct avec une confirmation « +N points chez … ».
- Le formulaire « Créditer les plats » du Mode caisse passe par le même récapitulatif. Le crédit au montant est inchangé.

**Sécurité — lot A**
- Limites de connexion fiables derrière Render : l’adresse du visiteur est celle ajoutée par le proxy (`ZIDLY_PROXY_HOPS=1`), plus celle qu’il peut écrire lui-même. Nouvelle limite par compte, quelle que soit l’adresse : 20 essais par tranche de 10 minutes. Le changement de mot de passe est limité à 5 essais.
- Échange de récompense : un double clic ou un renvoi ne débite qu’une fois (clé d’idempotence), et le nom de la récompense est conservé dans l’historique même si elle est renommée.
- Journal JSON (une ligne par requête, sans paramètres ni donnée personnelle) et événements de sécurité. Chaque réponse porte un `X-Request-ID`. Les erreurs inattendues affichent une page propre avec une référence à communiquer au support.
- Accessibilité : animations coupées si l’appareil le demande, contour de saisie bien visible, libellé et confirmation pour l’annulation, formulaires de points protégés contre le double envoi.

Après le déploiement, consultez dans les journaux l’événement `auth.login` : `forwarded_hops` doit valoir 1 pour un visiteur ordinaire. S’il vaut 2, réglez `ZIDLY_PROXY_HOPS=2`.

**Comptes et sessions — lot E**
- Mots de passe hachés en Argon2id (`argon2-cffi`). Les anciens hachages PBKDF2 sont remplacés automatiquement à la connexion suivante.
- Règle unique : 12 caractères minimum (256 maximum) partout. Les comptes existants gardent leur mot de passe actuel.
- Sessions côté serveur (migration 5) : déconnexion effective immédiatement, « Déconnecter mes autres appareils », fermeture de toutes les sessions au changement de mot de passe. Expiration : 7 jours d’inactivité, 30 jours au maximum.
- **Au déploiement, tous les utilisateurs devront se reconnecter une fois.**
- Caissiers : le propriétaire crée une invitation (lien à usage unique, 72 h) ; le caissier choisit lui-même son mot de passe. « Nouveau lien » en cas d’expiration ou d’oubli.

**Journal d’audit — lot D**
- Chaque action sensible est inscrite dans un journal : connexions (réussies, échouées sur un compte existant), déconnexions, mots de passe, créations de comptes et de cartes, points (crédit, vente, échange, annulation avec motif), récompenses, produits, caissiers, paramètres, identité visuelle, exports CSV, commerces et abonnements.
- L’action et son entrée d’audit sont enregistrées ensemble ou pas du tout.
- Le journal ne peut être ni modifié ni supprimé, même directement en base.
- Aucun mot de passe, email, téléphone, code de liaison ni adresse IP n’y figure : seulement des identifiants et des valeurs métier, plus une référence qui le relie aux journaux techniques.
- Consultation : le propriétaire voit le journal de son commerce (menu Gestion), l’administrateur voit tout le journal, filtrable par commerce. Les caissiers n’y ont pas accès.

**Registre des points — lot C**
- Chaque achat, échange et annulation enregistre le solde avant et après. L’historique d’un client affiche le solde après chaque opération.
- Une annulation est une opération compensatrice chiffrée : l’opération d’origine reste intacte.
- Le registre (`ledger`, `ledger_items`, `reversals`) ne peut plus être modifié ni supprimé, même directement en base. La base refuse aussi une opération dont le client ou le produit appartient à un autre commerce, ou dont le solde est incohérent.
- Tous les mouvements de points passent par une seule fonction (`move_points`).
- Contrôle des soldes : page administrateur et commande `python app.py --reconcile`, en lecture seule.
- Les opérations antérieures à cette version n’ont pas de solde avant/après (affiché « — »).

**Base de données — lot B**
- Migrations numérotées (`migrations.py`), chacune dans sa transaction et inscrite dans la nouvelle table `schema_migrations`. Une base 1.1 existante est reprise telle quelle (migration 1), puis complétée (migration 2).
- L’application refuse de démarrer sur une base migrée par une version plus récente du code.
- `python app.py --migrations` affiche l’état sans rien modifier. Procédure de sauvegarde, d’essai et de retour arrière : [SAUVEGARDE_ET_MIGRATIONS.md](SAUVEGARDE_ET_MIGRATIONS.md).

Migration additive au démarrage : nouvelles colonnes dans `dishes` et `ledger` (dont `reward_name`), nouvelle table `ledger_items`, deux index. Aucune donnée existante n’est modifiée. Sauvegardez la base Neon avant le déploiement.

# ZIDLY 1.1.0

- Accueil commercial avec adresse de contact configurable et scénario de démonstration.
- Répertoire clients filtrable et paginé par commerce. Écran de personnalisation corrigé.
- Scanner QR fourni avec sa licence Apache 2.0. La lecture d’une image fonctionne sans téléchargement complémentaire.
- Connexions PostgreSQL réutilisées, opérations bloquantes exécutées dans les threads du serveur et portefeuille chargé en deux requêtes. Index ajoutés pour les consultations courantes.
- Formulaires bornés, limitation des connexions partagée par la base, en-têtes de navigateur renforcés et contrôle d’accès au domaine en production.
- Requête de statistiques adaptée à PostgreSQL, changements de mot de passe atomiques et points vérifiés sous concurrence.
- Configuration Docker, guide de déploiement Render/Neon et contrôle PostgreSQL reproductible.

La mise à jour ajoute les index et la table de limitation au démarrage. Sauvegardez la base avant toute mise à jour d’un environnement existant. Déployez et testez la configuration cible avant d’ouvrir les inscriptions.
