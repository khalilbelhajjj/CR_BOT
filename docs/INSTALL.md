# Installer CROS sur un autre PC

Tout CROS (le site, la base, le découpage et le montage) tourne sur le nouveau
PC. L'ancien ne garde rien : on le vide seulement **après** avoir vu le
nouveau marcher.

Deux scripts font tout :

- `scripts\move_out.ps1`, sur l'**ancien** PC, prépare un dossier `CROS-move` ;
- `scripts\install.ps1`, sur le **nouveau** PC, installe depuis ce dossier et
  vérifie que tout répond.

---

## 1. Sur le nouveau PC, avant tout

| Il faut | Comment |
|---|---|
| Windows 10 ou 11, 16 Go de mémoire, **40 Go libres** | images ~10 Go, vidéos ~9 Go, modèle ~5 Go |
| **Docker Desktop**, lancé | https://www.docker.com/products/docker-desktop/ - à l'installation, garder « WSL 2 ». Attendre qu'il dise *Engine running*. |
| **Git** | https://git-scm.com/download/win |
| **Ollama**, lancé | https://ollama.com/download - il tourne dans la barre des tâches. Le script télécharge le modèle s'il manque. |
| Internet | le dépôt est public depuis le 30/11/2026 : le clone ne demande aucune connexion. |

## 2. Sur l'ancien PC : préparer le dossier

Dans PowerShell, dans `C:\CR_BOT` :

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\move_out.ps1
```

Il crée `C:\Users\<toi>\CROS-move` (~9 Go) : la base complète, les vidéos et
les clips, le `.env` et `CROS-Agent.zip`. **Le `.env` contient tes clés** :
copie ce dossier sur une clé USB ou un disque externe, pas dans un endroit
partagé. CROS est ensuite arrêté sur l'ancien PC ; rien n'y est supprimé.

## 3. Sur le nouveau PC : installer

Dans PowerShell :

```powershell
git clone -b maker-pc https://github.com/khalilbelhajjj/CR_BOT C:\CR_BOT
cd C:\CR_BOT
powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1 -From E:\CROS-move
```

- `-b maker-pc` est **obligatoire** : c'est la branche qui contient tout
  (Make a video, les PCs, Approve qui lance la vidéo). Sans lui, Git prend une
  version plus ancienne.
- `-ExecutionPolicy Bypass` : Windows bloque les scripts par défaut.
- `E:\CROS-move` : là où tu as mis le dossier.

La première fois, la construction prend **15 à 40 minutes** selon internet. Le
script peut être relancé : ce qui est déjà fait est vérifié, pas refait.

### Ce que le script vérifie avant de dire « installé »

1. Docker tourne, Ollama répond, le modèle de `.env` est là.
2. La base est restaurée **avant** que le site ou un worker démarre, et elle a
   autant de campagnes que le dossier en annonce ; idem pour les fichiers vidéo.
3. Le site répond sur http://127.0.0.1:8000.
4. La base est à la dernière migration.
5. Le worker (découpage, montage) répond.
6. Le worker atteint Ollama **depuis l'intérieur de Docker**, comme le font les
   vérifications et le choix des moments forts.

Ensuite : ouvre http://127.0.0.1:8000 et connecte-toi avec **les mêmes email et
mot de passe** qu'avant (les comptes sont dans la base).

### Si le script s'arrête sur ÉCHEC

Le message dit quoi faire. Les cas connus :

| Message | Quoi faire |
|---|---|
| Docker est installé mais ne tourne pas | lancer Docker Desktop, attendre *Engine running*, relancer |
| Ollama ne répond pas | lancer Ollama, relancer |
| le port 8000 est déjà pris | fermer le programme qui l'utilise, relancer |
| la base a N campagnes, le dossier en annonce M | relancer avec `-ResetData` (restauration arrêtée au milieu) |
| le worker n'atteint pas Ollama | Ollama doit tourner sur ce PC ; relancer |
| le site ne répond pas après 3 minutes | `docker compose logs api` et m'envoyer la fin |

## 4. Ton ami

Il ne reçoit jamais le code. Pour qu'il accède au site depuis chez lui :

```powershell
docker compose --profile public up -d tunnel
docker compose logs tunnel
```

L'adresse `https://....trycloudflare.com` est dans ces lignes ; elle **change à
chaque démarrage du tunnel**. Envoie-la-lui avec `docs\FRIEND.md` : il se
connecte, télécharge CROS-Agent depuis la page **PCs**, et ses vidéos se font
sur son PC.

## 5. Vider l'ancien PC - seulement après

Quand le nouveau PC marche (tu t'es connecté, tu vois tes campagnes, une vidéo
s'est faite), on supprime sur l'ancien : `C:\CR_BOT`, les volumes et images
Docker `cros`, le dossier `CROS-move`. Garde jusque-là
`C:\Users\MSI\CR_BOT_local_20261017.zip` : c'est la seule autre copie du `.env`.
