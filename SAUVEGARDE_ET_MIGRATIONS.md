# Sauvegarde, migrations et retour arrière

Ce guide s’applique à chaque mise à jour de ZIDLY qui touche la base de données.

## 1. Comment la base évolue

- Le schéma est défini dans `migrations.py` sous forme de migrations numérotées. La table `schema_migrations` indique celles qui sont déjà appliquées, avec leur date.
- Au démarrage, l’application applique les migrations manquantes, dans l’ordre. Chacune s’exécute dans **sa propre transaction** : en cas d’erreur, rien n’est appliqué ni inscrit, et l’application ne démarre pas.
- Deux instances qui démarrent en même temps ne peuvent pas appliquer deux fois la même migration (verrou d’écriture SQLite, verrou consultatif PostgreSQL).
- Si la base a été migrée par une version **plus récente** du code, l’application refuse de démarrer, au lieu de fonctionner sur un schéma qu’elle ne connaît pas.

| N° | Migration | Effet sur une base existante |
| --- | --- | --- |
| 1 | Schéma ZIDLY 1.1 | Aucun : la base de production 1.1 est simplement enregistrée |
| 2 | ZIDLY 1.2 : produits, ventes, idempotence | Ajoute des colonnes à `dishes` et `ledger`, la table `ledger_items` et deux index. Aucune donnée modifiée |
| 3 | Registre v2 | Ajoute les soldes avant/après (`ledger`, `reversals`), vides pour l’historique existant, et des déclencheurs : `ledger`, `ledger_items` et `reversals` ne peuvent plus être modifiés ni supprimés, même directement en base. Aucune donnée modifiée |
| 4 | Journal d’audit | Ajoute la table `audit_log`, non modifiable et non supprimable (déclencheurs). Aucune donnée modifiée |

**Conséquence de la migration 3 :** une correction de points ne se fait plus jamais en modifiant le registre. On enregistre une opération compensatrice (annulation, ou nouvelle opération). Supprimer un client ou un commerce qui a des opérations est désormais refusé par la base. Une future fonction de suppression de compte (loi 09-08) devra anonymiser le client au lieu d’effacer son historique de points.

## Contrôle des soldes

`python app.py --reconcile` compare chaque solde au registre, sans rien modifier. Code de sortie 0 si tout correspond, 1 sinon : la commande peut être planifiée et surveillée. La même vérification est visible par l’administrateur sur la page **Contrôle des soldes**. Un écart signifie qu’un solde a été modifié en dehors de l’application : identifiez la cause avant toute correction.

Voir l’état sans rien modifier :

```powershell
.\.venv\Scripts\python.exe app.py --migrations
```

## 2. Règles pour écrire une migration

1. Ajouter une fonction et une ligne **à la fin** de `MIGRATIONS`. Ne jamais modifier ni renuméroter une migration déjà publiée.
2. Ajouts uniquement : tables, colonnes facultatives ou avec valeur par défaut, index. L’ancienne version du code continue alors de fonctionner sur la base migrée.
3. Écrire chaque instruction pour qu’elle puisse être rejouée (`IF NOT EXISTS`, `add_column`).
4. Toute migration **destructive** (suppression ou renommage de colonne, changement de type, réécriture de données) exige l’accord du propriétaire, une sauvegarde vérifiée et un plan de retour écrit à l’avance.
5. Ajouter un test dans `tests/test_migrations.py`, puis lancer le contrôle PostgreSQL (`tests/postgres_smoke.py`) sur une base de test.

## 3. Avant chaque déploiement

1. **Sauvegarder la base de production.**
   - Avec Neon : créez une branche de la base de production nommée par exemple `avant-deploiement-AAAAMMJJ`. C’est une copie instantanée, qui sert aussi de point de restauration.
   - Et/ou un export complet, avec les outils clients PostgreSQL de la même version majeure que le serveur, depuis un poste de confiance :

     ```powershell
     pg_dump --format=custom --no-owner --file "zidly-AAAAMMJJ.dump" "<URL de la base de production>"
     ```

     Ne collez jamais l’URL dans un ticket, un e-mail ou un dépôt. Rangez le fichier dans un espace chiffré, accessible aux seules personnes autorisées.
2. **Essayer la migration sur une copie.** Pointez une instance de test sur la branche Neon de copie, démarrez-la, puis vérifiez `--migrations` et les écrans principaux.
3. Noter le numéro du déploiement Render en cours : c’est la version vers laquelle revenir.
4. Déployer, puis vérifier `/ready`, les journaux (événement `db.migrated`) et une opération de points sur le commerce de recette.

## 4. Retour arrière

| Situation | Action |
| --- | --- |
| Le nouveau code pose problème, la migration était additive | Redéployer la version précédente depuis Render (bouton *Rollback*). La base reste telle quelle : l’ancien code ignore les colonnes ajoutées. |
| La migration a échoué au démarrage | Rien n’a été appliqué (transaction annulée). Redéployer la version précédente, corriger, réessayer. |
| Les données sont endommagées | Arrêter le service, restaurer la sauvegarde de l’étape 3 (branche Neon ou `pg_restore`), redéployer la version de code correspondante. Les opérations faites entre la sauvegarde et la restauration sont perdues : relevez-les avant. |
| Après un retour, l’ancienne version refuse de démarrer (« base plus récente ») | Cela ne concerne que les versions qui contiennent ce contrôle. Redéployer la version la plus récente, ou restaurer la sauvegarde d’avant la migration. |

Restauration d’un export dans une base **vide de test** :

```powershell
pg_restore --no-owner --clean --if-exists --dbname "<URL de la base de test>" "zidly-AAAAMMJJ.dump"
```

## 5. Test de restauration (une fois par mois, et avant l’ouverture commerciale)

1. Restaurer la dernière sauvegarde dans une base de test, jamais dans la production.
2. Démarrer une instance sur cette base et vérifier : connexion d’un compte de recette, nombre de commerces, de clients et d’opérations, soldes d’un client témoin.
3. Noter la date, la sauvegarde utilisée, la durée de la restauration et les écarts constatés.

Une sauvegarde qui n’a jamais été restaurée n’est pas une sauvegarde fiable.

## 6. Base locale SQLite

`python backup.py` crée une copie cohérente de la base de démonstration, même pendant son utilisation, et vérifie son intégrité. Pour restaurer, arrêtez l’application et remplacez `instance/zidly.sqlite3` par la copie.

## 7. Points à décider avant l’exploitation commerciale

- **Fenêtre de restauration Neon :** l’offre retenue doit couvrir au moins quelques jours. À vérifier dans les conditions de l’offre.
- **Sauvegardes externes automatiques :** un `pg_dump` planifié, stocké chiffré hors de Neon.
- **Qui fait quoi :** qui déclenche une restauration, et qui prévient les commerces en cas d’incident.
