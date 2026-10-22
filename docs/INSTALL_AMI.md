# Installer CROS sur le PC d'un ami

Chaque ami a **son propre CROS complet** sur son PC : sa base de données, ses
modèles (sur sa carte graphique), ses comptes YouTube/TikTok, son tableau de
bord. Rien n'est partagé avec le PC du boss pour l'instant : c'est l'étape 1 du
plan. Les étapes suivantes ajouteront le flux de campagnes envoyé par le boss,
puis la remontée des résultats.

Compter **1 h** la première fois, surtout du téléchargement.

---

## 0. Côté boss : donner l'accès

Le dépôt GitHub est privé. Sur
https://github.com/khalilbelhajjj/CR_BOT → **Settings → Collaborators → Add
people**, ajouter le compte GitHub de l'ami. Retirer l'accès plus tard se fait
au même endroit.

**Ne jamais envoyer ton `.env`** à un ami : il contient tes mots de passe et
les jetons de tes comptes. Le script en crée un neuf, avec ses propres secrets.

## 1. Ce qu'il faut sur le PC de l'ami

| | Minimum | Pourquoi |
|---|---|---|
| Windows 10/11 | 64 bits | |
| RAM | 16 Go | le modèle local prend ~6 Go en plus de Docker |
| Disque libre | 30 Go | images Docker, modèle, vidéos |
| Carte NVIDIA | conseillée | sans elle tout marche, mais le modèle est lent |

À installer, dans cet ordre :

1. **Git** : https://git-scm.com/download/win (options par défaut).
2. **Docker Desktop** : https://www.docker.com/products/docker-desktop/ - accepter
   WSL 2 quand il le demande, redémarrer, puis lancer Docker Desktop une fois.
3. **Ollama** : https://ollama.com/download (le modèle local, gratuit).
4. **uv** (pour la transcription), dans PowerShell :
   `powershell -ExecutionPolicy Bypass -c "irm https://astral.sh/uv/install.ps1 | iex"`
5. **Pilote NVIDIA à jour** si l'ami a une carte NVIDIA :
   https://www.nvidia.com/Download/index.aspx. Avec un vieux pilote, ollama
   n'utilise **pas** la carte, sans aucun message d'erreur - c'était le cas
   sur le PC du boss (pilote 442.23 de 2020). Le script vérifie la version.

## 2. Télécharger CROS

Dans PowerShell :

```powershell
git clone https://github.com/khalilbelhajjj/CR_BOT C:\CROS
cd C:\CROS
```

Git ouvre une fenêtre de connexion GitHub la première fois : se connecter avec
le compte que le boss a invité.

## 3. Lancer l'installation

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_station.ps1 -Name sami
```

Remplacer `sami` par le prénom de l'ami (minuscules, sans espace). Le script :

- vérifie le PC (RAM, disque, pilote NVIDIA) et prévient s'il manque quelque chose ;
- crée un `.env` avec **des mots de passe neufs**, propres à ce PC ;
- télécharge le modèle `llama3.1` (~5 Go) ;
- construit et démarre CROS (10-20 min la première fois) ;
- installe la transcription si `uv` est présent ;
- ouvre le tableau de bord : **http://127.0.0.1:8000/board**.

On peut le relancer sans risque : il ne touche jamais à un `.env` existant.

## 4. Brancher sa chaîne YouTube

Chaque ami publie sur **sa propre chaîne**, jamais sur celle d'un autre.

1. Le boss donne à l'ami l'**ID client** et le **secret client** OAuth du projet
   Google Cloud (type "Application de bureau"), et ajoute l'adresse Gmail de
   l'ami dans **Écran de consentement OAuth → Utilisateurs test**.
2. L'ami les met dans son `.env` :
   ```
   CROS_YOUTUBE_CLIENT_ID=...
   CROS_YOUTUBE_CLIENT_SECRET=...
   ```
3. Puis, connecté dans le navigateur avec le compte Google de sa chaîne :
   ```powershell
   .venv\Scripts\python.exe -m cros.cli.youtube --authorize
   ```
   Copier le jeton affiché dans `.env` à la ligne `CROS_YOUTUBE_REFRESH_TOKEN=`.
4. Recharger et vérifier :
   ```powershell
   docker compose up -d
   .venv\Scripts\python.exe -m cros.cli.youtube --check
   ```
   `--check` affiche **le nom de la chaîne** : vérifier que c'est la bonne avant
   de publier quoi que ce soit.

⚠️ Tant que l'application Google est en mode **"Test"**, Google fait expirer le
jeton au bout de **7 jours** : il faut refaire l'étape 3. Passer l'application
en **"Production"** dans la console Google Cloud évite ça.

Les vidéos sont publiées en **privé** par défaut (`CROS_YOUTUBE_PRIVACY_STATUS=private`).
Passer à `public` seulement après avoir regardé ce que la station publie.

## 5. Au quotidien

- **Tableau de bord** : http://127.0.0.1:8000/board - Board (décider), Montage,
  Clips (regarder et valider), Earnings, Accounts.
- **Laisser le PC allumé et le capot ouvert** pendant que CROS travaille : une
  mise en veille peut bloquer la file. Si elle ne bouge plus :
  `docker compose restart worker`.
- **Transcription** : la page Montage indique la commande exacte quand une vidéo
  attend d'être transcrite sur le PC :
  `.venv\Scripts\python.exe -m cros.cli.assets --advance <id>`.

## 6. Mettre à jour

Quand le boss annonce une nouvelle version :

```powershell
cd C:\CROS
git pull
docker compose up -d --build
```

## 7. Les règles, pour tout le monde

- Un compte de plateforme = une personne. On ne partage pas, on n'emprunte pas.
- Pas d'API payante : tout tourne en local et gratuitement.
- Le `.env` ne sort jamais du PC où il a été créé.
- CROS demande toujours une validation humaine avant de publier : c'est voulu.
