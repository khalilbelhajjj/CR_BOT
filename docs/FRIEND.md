# Faire les vidéos sur ton PC — CROS-Agent

Tu as un compte **maker** sur le tableau de bord CROS. Les vidéos des campagnes
que tu prends sont fabriquées **sur ton PC**, pas sur celui du boss : la
transcription, la recherche des visages, le montage et le rendu tournent chez
toi. Le programme qui fait ça s'appelle **CROS-Agent**. Il ne contient aucune
donnée du boss et ne peut rien décider : il fait les vidéos qu'on lui envoie.

## Une seule fois : installer

1. Ouvre le lien du tableau de bord que le boss t'a donné, connecte-toi.
2. Va sur la page **PCs** (en haut, dans la barre).
3. Clique **Download CROS-Agent** et dézippe le fichier où tu veux
   (par exemple `C:\CROS-Agent`). Garde tout le dossier ensemble : FFmpeg et le
   modèle des visages sont dedans.
4. Sur la même page, donne un nom à ton PC et clique **Make a key**.
   **Copie la clé tout de suite** : elle n'est montrée qu'une fois. La page
   montre aussi le lien du tableau de bord à copier.

## Chaque fois : démarrer

1. Double-clique **CROS-Agent.exe**.
2. La première fois, il demande :
   - `Link:` — colle le lien du tableau de bord ;
   - `Key:` — colle la clé.
   Il les garde dans `%APPDATA%\CROS-Agent\agent.json` ; les fois suivantes il
   démarre directement.
3. Quand la fenêtre dit **Connected to … as <ton PC>**, c'est bon. La page
   **PCs** montre ton PC *online*.
4. **Laisse la fenêtre ouverte** tant que des vidéos se font. Tu peux la
   réduire. Pour arrêter : Ctrl+C ou fermer la fenêtre.

## Faire une vidéo

1. Va sur **Make a video**.
2. Sur la ligne d'une campagne, clique **Make the video**. Si la campagne n'a
   pas encore de vidéo source, colle d'abord le lien de la vidéo (https, ou un
   lien Google Drive) dans la case.
3. La ligne dit où en est la vidéo : *On <toi>'s PC: transcribing…*, puis
   *rendering…*, puis **Ready - watch** — la vidéo se lit directement sur la
   page.

La première transcription télécharge le modèle de reconnaissance de la voix
(environ 1,5 Go, une seule fois). Elle est donc plus lente que les suivantes.

La transcription tourne sur le processeur. Si tu as une carte NVIDIA avec CUDA
installé, tu peux l'utiliser : lance `set CROS_WHISPER_DEVICE=cuda` puis
`CROS-Agent.exe` dans la même fenêtre de commande.

## Ce que dit la fenêtre

| La fenêtre dit | Ce que ça veut dire |
|---|---|
| `Connected to … as …` | Tout va bien, ton PC attend du travail. |
| `Working: transcribing the footage …` (ou *rendering*, *finding the faces*…) | Il fait une vidéo. Ne ferme pas. |
| `Done.` | Une étape finie, envoyée au tableau de bord. |
| `Cannot reach … - if the link changed, run CROS-Agent.exe --server <new link>` | Le tableau de bord ne répond pas. Il réessaie tout seul (jusqu'à une minute entre deux essais). Si le boss t'a donné un **nouveau lien**, ferme et relance avec `CROS-Agent.exe --server <nouveau lien>`. |
| `This PC's key was refused …` | La clé a été retirée ou est fausse. Fais une nouvelle clé sur la page PCs et relance avec `CROS-Agent.exe --key <nouvelle clé>`. |

## Si ton PC s'éteint au milieu

Rien n'est perdu et rien n'est fait moins bien : la vidéo attend
(*Waiting: <toi>'s PC is offline*) et **reprend toute seule** quand tu relances
CROS-Agent.

## Questions rapides

- **Ça utilise ma connexion ?** Oui : il télécharge la vidéo source une fois
  (elle reste en cache dans `%LOCALAPPDATA%\CROS-Agent\cache`) et envoie la
  vidéo finie.
- **Je peux supprimer le cache ?** Oui, quand aucune vidéo n'est en cours.
- **Changer de PC ?** Fais une clé pour le nouveau PC ; tu peux retirer
  l'ancienne avec **Revoke** sur la page PCs.
