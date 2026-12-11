# ZIDLY 1.1 — Fidélité en boutique

ZIDLY réunit les cartes de fidélité QR, les points, les récompenses et les statistiques de chaque commerce. L’application fonctionne dans un navigateur. L’équipe peut identifier une carte par scanner USB, saisie, image ou caméra compatible.

## Démo Windows

1. Extrayez l’archive dans un dossier de votre choix.
2. Installez Python 3.13, puis lancez **installer_et_demarrer_windows.bat**. L’installation initiale des dépendances utilise Internet.
3. Ouvrez **http://127.0.0.1:8000**. Le scanner QR est inclus.
4. Utilisez le mot de passe fictif **DemoZidly2026!** avec l’un de ces comptes.

| Espace | Compte de démonstration |
| --- | --- |
| Commerçant | snack@demo.zidly.local |
| Caisse | caisse@demo.zidly.local |
| Carte client | amina@demo.zidly.local |
| Administration | admin@demo.zidly.local |

L’application conserve la base locale dans `instance/`. Pour une démo neuve sans effacer une base existante, définissez `ZIDLY_DB_PATH` sur un fichier SQLite distinct, puis exécutez les commandes ci-dessous.

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe app.py --seed-demo
.\.venv\Scripts\python.exe -m uvicorn app:app --host 127.0.0.1 --port 8000
```

## Préparer un véritable commerce

[Suivre le guide Render et Neon](CONFIGURATION_NEON.md). Le fichier `.env.example` liste les variables. `ZIDLY_CONTACT_EMAIL` active la demande de démonstration sur l’accueil. Le [scénario de démonstration](DEMO_COMMERCIALE.md) tient en cinq minutes.

Les paiements d’abonnement sont enregistrés manuellement. Le code QR et la carte web fonctionnent indépendamment d’Apple Wallet et de Google Wallet. Ces services optionnels requièrent leurs propres comptes et clés.

## Vérifier et exploiter

```powershell
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
```

Pour le test PostgreSQL, définissez `ZIDLY_TEST_DATABASE_URL` sur une base **de test** avec droit de créer un schéma, puis lancez `python tests/postgres_smoke.py`. Le script crée son propre schéma, le vérifie, puis le supprime. Il teste notamment la connexion en mode production, l’isolement des commerces et la concurrence de deux enregistrements du même ticket.

- `/health` vérifie que le serveur HTTP répond. `/ready` vérifie que l’application peut interroger la base.
- En local, `python backup.py` crée une sauvegarde SQLite cohérente. Le cloud nécessite une sauvegarde PostgreSQL et un essai de restauration séparé.
- Le schéma évolue par migrations numérotées (`migrations.py`), appliquées au démarrage. `python app.py --migrations` affiche leur état sans rien modifier. `python app.py --reconcile` vérifie que chaque solde correspond au registre des points. Avant tout déploiement, suivez [SAUVEGARDE_ET_MIGRATIONS.md](SAUVEGARDE_ET_MIGRATIONS.md) : sauvegarde, essai sur une copie et retour arrière.
- Une réinitialisation opérateur est possible avec `python app.py --reset-password`. Elle révoque les sessions du compte. Vérifiez l’identité du demandeur avant de l’exécuter.
- La connexion directe au serveur et la documentation API interactive sont réservées aux configurations appropriées. Configurez un proxy HTTPS avec sa liste d’adresses de confiance.

Le fichier [CONFIGURATION_NEON.md](CONFIGURATION_NEON.md) précise les opérations à vérifier sur l’hébergement de destination. L’application utilise une base PostgreSQL vide pour un premier déploiement. Les données SQLite d’une démo restent locales.
