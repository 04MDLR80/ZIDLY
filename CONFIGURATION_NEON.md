# Mettre ZIDLY en ligne

## Préparer PostgreSQL

1. Sur Neon, créez une base réservée à ZIDLY. Prévoyez une seconde base pour la préproduction.
2. Dans le dossier ZIDLY, installez les dépendances, puis lancez `python tester_neon.py`. Collez la chaîne de connexion **directe** (saisie masquée) depuis Neon. Le script initialise le schéma et vous propose de créer le premier administrateur si la base ne contient aucun compte.
3. Conservez la chaîne TLS fournie par Neon et le mot de passe dans un gestionnaire de secrets. ZIDLY réutilise jusqu’à huit connexions PostgreSQL par processus.

[Connexion PostgreSQL depuis Neon](https://neon.com/docs/connect/connect-from-any-app)

## Créer le service Render

Créez un **Web Service** à partir de votre dépôt. Choisissez Python 3.13 pour le service natif et indiquez les paramètres ci-dessous.

| Paramètre | Valeur |
| --- | --- |
| Build | `python -m pip install -r requirements.txt` |
| Start | `python -m uvicorn app:app --host 0.0.0.0 --port $PORT --no-access-log` |
| Health Check Path | `/ready` |

Le `Dockerfile` fourni est également disponible pour un déploiement Docker. Il exécute l’application avec un utilisateur dédié et lit le port `PORT` si l’hébergeur le définit. Il requiert un proxy HTTPS en production.

| Variable | Valeur |
| --- | --- |
| `ZIDLY_ENV` | `production` |
| `ZIDLY_HTTPS` | `1` |
| `DATABASE_URL` | Chaîne de connexion Neon conservée comme secret |
| `ZIDLY_SECRET_KEY` | Secret à générer sur votre machine avec `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `ZIDLY_PUBLIC_URL` | URL HTTPS publique, sans sous-chemin. Render fournit son URL par défaut si cette variable est absente. |
| `ZIDLY_CONTACT_EMAIL` | Adresse commerciale active pour les demandes de démo |
| `ZIDLY_PRIVACY_URL` | URL HTTPS de votre politique de confidentialité, affichée dans le pied de page |
| `ZIDLY_PROXY_HOPS` | `1` sur Render (déjà défini dans `render.yaml`) : nombre de proxys de confiance qui ajoutent l’adresse du visiteur à `X-Forwarded-For`. L’application lit l’adresse placée par ce proxy, en partant de la droite ; ce que le visiteur écrit lui-même est ignoré. `0` (par défaut) si l’application est jointe directement. Ne définissez pas `FORWARDED_ALLOW_IPS=*` : uvicorn prendrait alors l’adresse la plus à gauche, que le visiteur peut inventer. |

Utilisez le même secret pour toutes les répliques de cet environnement. Une rotation invalide les sessions. Avec un domaine personnalisé, configurez aussi `ZIDLY_PUBLIC_URL` et vérifiez que le QR du commerce pointe vers ce domaine. Render peut utiliser son domaine vérifié pour le contrôle d’état.

[Déployer FastAPI sur Render](https://render.com/docs/deploy-fastapi) · [Contrôles d’état Render](https://render.com/docs/health-checks)

## Recette avant ouverture

- Connectez-vous en administrateur. Créez un commerce de recette et un caissier. Depuis deux téléphones, vérifiez le QR public, le crédit d’un achat, le refus d’un ticket en double, la récompense, l’annulation et l’export.
- Vérifiez le domaine, la réception des demandes de démo, le lecteur de caisse physique et le comportement de la caméra sur les appareils prévus.
- Définissez avec l’exploitant les informations communiquées aux clients et les règles de conservation et de traitement des données. Publiez les informations propres à votre service avant toute collecte réelle.
- Configurez les alertes sur les erreurs serveur et `/ready`, les sauvegardes et une procédure de restauration. Testez la restauration dans un environnement séparé.
- Pour une base existante, sauvegardez-la et vérifiez l’initialisation des nouveaux index sur une copie. Démarrez avec un commerce pilote et relevez les temps de réponse sur l’hébergement réel. Le verrou transactionnel de PostgreSQL sérialise encore les opérations d’écriture en plusieurs étapes, y compris entre commerces.
- Conservez l’image ou la révision précédemment validée pour pouvoir revenir en arrière. Préservez les bases et leurs sauvegardes pendant tout retour de version. Une migration de données SQLite vers PostgreSQL demande une opération distincte.

Les comptes fictifs sont réservés à la démo. Les intégrations Wallet exigent des identifiants et essais dédiés. Les paiements restent un suivi manuel, sans encaissement en ligne.
