# Pont sonnette–LiveKit

Ce programme est utilisé par l'application **TocToc** sur HA et peut être lancé sur le PC en mode développeur. Il rejoint une salle LiveKit comme participant et relie :

- la vidéo de `sonnette_sub` et l'audio de `sonnette` dans Frigate/go2rtc vers la salle ;
- les pistes audio des participants, mélangées par le programme, vers le canal de parole de `sonnette_brut`.

Il ne modifie pas la configuration de Frigate. La latence, la qualité, l'écho et la compatibilité avec d'autres équipements restent à valider sur chaque installation. Pendant un appel, le canal de parole de la sonnette peut être occupé.

> **Tests manuels confirmés les 13 et 14 décembre 2026 :** deux participants, dont un téléphone en 5G, voient la sonnette et communiquent avec la personne dehors. Les deux voix simultanées sont entendues à la sonnette ; le départ puis le retour d'un participant fonctionne. Le délai audio est estimé à environ 0,5 seconde, sans mesure instrumentée. Le niveau d'écho n'a pas été précisé.

## Comment fonctionne le script ?

LiveKit relaie les pistes audio/vidéo entre les membres d'une **salle** ; il ne réalise pas lui-même le mixage nécessaire au haut-parleur de la sonnette. Le script `bridge.py` est un participant technique, identifié ici par `bridge`, qui fait ce travail.

1. Il demande un jeton temporaire, sans l'afficher ni l'enregistrer, puis rejoint la salle autorisée par ce jeton.
2. Il lit la vidéo chez le go2rtc de Frigate en MSE (`live/mse/api/ws`, le même flux que la carte caméra de HA) et l'audio par une connexion WebRTC (`live/webrtc/api/ws`). Ces connexions s'ouvrent en parallèle de la connexion à LiveKit. Le programme ne se connecte pas directement à la caméra.
3. Il décode la vidéo, la réduit à une largeur maximale de 640 pixels, puis la réencode et la publie dans LiveKit, en une seule qualité (sans simulcast). Il convertit le son de la sonnette en audio mono à 48 kHz et le publie séparément.
4. Il reçoit les pistes audio des autres participants et additionne leurs échantillons par blocs de 20 ms. Il limite les valeurs pour éviter un débordement numérique ; des voix très fortes peuvent néanmoins saturer.
5. Il envoie ce mélange par une troisième connexion WebRTC vers le canal de parole de `sonnette_brut`. go2rtc assure ensuite la liaison avec le haut-parleur de la sonnette.
6. Avec **Ctrl+C**, il ferme ses connexions Frigate et LiveKit, ainsi que les flux vidéo permanents. Il ne supprime pas le serveur ni sa configuration. Un seul Ctrl+C suffit (arrêt mesuré en 0,2 s environ, au repos comme pendant un appel) : en mode `--serve`, si la fermeture reste bloquée, le pont s'arrête de force au bout de 10 s (`Arrêt bloqué depuis 10 s : fermeture forcée`). Pendant une sélection de texte dans le terminal, Ctrl+C copie le texte au lieu d'arrêter le pont.

En mode `--serve`, la fin d'un appel n'arrête pas le pont : `Appel … : flux audio fermés (pont toujours dans la salle)` signifie que le pont a fermé les flux audio (écoute `sonnette` et parole `sonnette_brut`, libérée pour la sonnette). Il reste dans la salle permanente de l'interphone avec la vidéo, prêt pour l'appel suivant. Seul Ctrl+C affiche `Service pont arrêté`.

```text
Sonnette -> Frigate/go2rtc -> pont sur le PC -> LiveKit -> participants
Sonnette <- Frigate/go2rtc <- mélange des voix sur le PC <- LiveKit <- participants
```

Le micro et la webcam du PC ne sont pas utilisés par le script. S'ils sont activés dans LiveKit Meet, c'est le navigateur qui les publie comme un autre participant. Pour le futur interphone, seule la sonnette partagera sa vidéo par défaut.

### Paramètres disponibles

| Option | Valeur par défaut | Utilité |
|---|---|---|
| `--frigate-url` | `http://192.168.1.202:5000` | Adresse locale de Frigate |
| `--video-stream` | `sonnette_sub` | Flux go2rtc utilisé pour l'image |
| `--audio-stream` | `sonnette` | Flux utilisé pour écouter dehors |
| `--talk-stream` | `sonnette_brut` | Flux possédant le canal vers le haut-parleur |
| `--livekit-url` | `wss://livekit.okyto.fr` | Adresse de signalisation LiveKit |
| `--probe` | désactivé | Vérification de réception uniquement, sans jeton LiveKit ni canal de parole |
| `--dev` | désactivé | Lance le service externe destiné à TocToc ; `--serve` reste un alias |
| `--logs-webrtc` | désactivé | Affiche les messages internes de libwebrtc (STUN, SDP, codecs), masqués par défaut car très nombreux et presque toujours bénins. Affiche aussi chaque `failed to decode H264 frame` d'aiortc : par défaut, ces erreurs sont seulement comptées dans un résumé `Vidéo : N images illisibles ignorées` au plus une fois par minute. Une image incomplète (paquet perdu) est jetée et une image clé est redemandée : au pire, l'aperçu saccade brièvement |

Le nom de la salle n'est pas un argument du script : il est contenu dans le jeton. L'URL LiveKit sert à établir la connexion ; les adresses utilisées ensuite pour les médias sont annoncées par le serveur. Utiliser une URL locale ne garantit donc pas que les médias contourneront le VPS.

## Préparation

Sur le PC Windows, dans PowerShell :

```powershell
cd C:\Users\Mehdi\Desktop\workspace\ha\toctoc\app
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Le PC doit être allumé et avoir accès à Frigate sur le réseau local et à LiveKit. Les adresses et noms des flux correspondent à l'installation actuelle ; `.\.venv\Scripts\python.exe .\bridge.py --help` indique comment les modifier.

Pour vérifier seulement la réception de la sonnette, sans envoyer de son au haut-parleur :

```powershell
.\.venv\Scripts\python.exe .\bridge.py --probe
```

Le programme doit annoncer une première trame audio et une première trame vidéo. Des avertissements de décodage vidéo peuvent apparaître avant l'arrivée d'une image complète ; un délai dépassé est en revanche un échec.

## Jetons temporaires

Créer trois jetons distincts pour une même salle : un pour le pont et un pour chacun des deux appareils LiveKit Meet. Sur le Shell **Proxmox**, entrer dans le LXC LiveKit et exécuter :

```bash
pct enter 103
set -a
. /root/livekit-credentials.txt
set +a
export LIVEKIT_LEGACY_AUTH=1
export LIVEKIT_URL=wss://livekit.okyto.fr
/usr/local/bin/lk token create --join --room test-bridge --identity bridge --valid-for 1h
/usr/local/bin/lk token create --join --room test-bridge --identity participant1 --valid-for 1h
/usr/local/bin/lk token create --join --room test-bridge --identity participant2 --valid-for 1h
exit
```

Chaque commande affiche un jeton : copier chacun dans un endroit privé et utiliser celui correspondant à l'identité indiquée. Ne pas partager les jetons ni les identifiants API. Ils expirent après une heure ; en générer de nouveaux si nécessaire.

| Utilisation | Identité du jeton | Salle |
|---|---|---|
| Script sur le PC | `bridge` | `test-bridge` |
| Premier navigateur ou téléphone | `participant1` | `test-bridge` |
| Second navigateur ou téléphone | `participant2` | `test-bridge` |

Ne pas réutiliser le jeton du pont dans Meet : deux connexions avec la même identité dans une salle peuvent se remplacer. Les trois jetons doivent autoriser la même salle ; un jeton pour `test` ne rejoint pas `test-bridge`.

## Lancer le test

1. Dans PowerShell sur le PC, dans ce dossier :

   ```powershell
   .\.venv\Scripts\python.exe .\bridge.py
   ```

2. À l'invite, coller le jeton **bridge** et appuyer sur Entrée. La saisie est masquée. Garder la fenêtre ouverte : `Pont actif` indique que les connexions ont été établies, pas que le son est déjà vérifié.
3. Sur deux appareils, ouvrir [LiveKit Meet](https://meet.livekit.io), choisir **Custom**, saisir `wss://livekit.okyto.fr`, puis utiliser un jeton participant différent par appareil. Pour tester l'extérieur, désactiver le Wi-Fi de l'un des téléphones et utiliser la 4G/5G. LiveKit Meet est un site tiers qui reçoit le jeton saisi.
4. Avec une personne près de la sonnette, vérifier la vidéo et la voix depuis l'extérieur vers les deux participants, puis la voix de chaque participant vers le haut-parleur. Tester aussi les deux participants qui parlent en même temps et le départ puis le retour de l'un d'eux. Utiliser des casques pour limiter l'écho et mesurer la latence.
5. Arrêter le programme avec **Ctrl+C**. Vérifier ensuite que les fonctions habituelles de la sonnette sont revenues.

Si une étape échoue, noter laquelle et les messages affichés, sans copier de jeton ou de clé. Le test de réception, le succès de la connexion ou celui d'un seul appareil ne valident pas à eux seuls le mixage ni le son réellement émis à la sonnette.

## Si le pont semble absent

1. Vérifier les jetons : expiration, salle commune et identités distinctes comme dans le tableau ci-dessus.
2. Chercher `Connecté à la salle LiveKit`, les messages de publication audio/vidéo et `Pont actif` dans le terminal.
3. Relancer avec `--logs-webrtc` pour voir les messages de libwebrtc. Un warning `Failed to send STUN ping` mentionnant VirtualBox décrit l'échec d'un chemin réseau candidat. Il ne prouve pas à lui seul que toute la connexion échoue : un autre chemin peut fonctionner. Ne pas désactiver une interface ni modifier le pare-feu sur ce seul indice.
4. Au besoin, consulter les événements du serveur depuis le Shell Proxmox :

   ```bash
   pct exec 103 -- journalctl -u livekit --since "5 minutes ago" -n 80 --no-pager
   ```

   Un événement `participant active` pour `bridge` confirme son arrivée ; `mediaTrack published` confirme la publication d'une piste, pas le son réellement entendu. `CLIENT_REQUEST_LEAVE` indique un départ demandé côté client, qui peut notamment correspondre à un Ctrl+C.
5. Un message `Pont figé pendant N s` signifie que le pont n'a rien traité pendant ce temps (requêtes de HA, son, vidéo). Sous Windows, une sélection de texte dans la fenêtre du terminal met en pause le programme qui y écrit : le pont désactive l'édition rapide au démarrage en mode `--serve`, mais si le titre de la fenêtre commence par « Sélectionner », appuyer sur Échap.

Retirer les jetons, secrets et informations sensibles avant de partager un journal.

## Mode service pour l'intégration TocToc

Désactiver d'abord le pont intégré dans les options de l'application TocToc et redémarrer l'application, puis activer **Utiliser un pont développeur externe** dans la reconfiguration de l'intégration. Le serveur LiveKit intégré peut rester activé. Avec `--dev`, le pont attend les appels envoyés par Home Assistant ([README](../README.md)) et rejoint chaque salle avec un jeton créé par HA.

```powershell
$env:TOCTOC_BRIDGE_SECRET = "<secret partagé avec HA>"
.\.venv\Scripts\python.exe .\bridge.py --dev
```

Sans la variable, le secret est demandé à l'invite avec une saisie masquée. Choisir un secret long et aléatoire, et saisir le même dans la configuration développeur de TocToc (URL `http://<IP du PC>:8790`). Le port se change avec `--port`. `--serve` reste un alias. Pour revenir au pont HA, arrêter le script, réactiver le pont dans l'application, redémarrer celle-ci et désactiver **Utiliser un pont développeur externe** dans l'intégration.

HA doit pouvoir joindre le PC : autoriser le port 8790 en entrée dans le pare-feu Windows (PowerShell administrateur), sur le réseau privé uniquement :

```powershell
New-NetFirewallRule -DisplayName "TocToc pont" -Direction Inbound -Protocol TCP -LocalPort 8790 -Profile Private -Action Allow
```

| Requête (avec `Authorization: Bearer <secret>`) | Effet |
|---|---|
| `PUT /interphones/{id}` | Garde ouvert en permanence le flux vidéo (`go2rtc_url`, `video_stream`) et rejoint la salle permanente (`livekit_url`, `room`, `token`). Répond 201 si la configuration change, 200 sinon ; `reconnecter: true` force une nouvelle connexion. Un nouveau jeton pour la même salle est gardé pour la prochaine reconnexion |
| `DELETE /interphones/{id}` | Quitte la salle permanente et ferme le flux vidéo |
| `PUT /interphones/{id}/appel` | Début d'appel (`appel`, `audio_stream`, `talk_stream`) : ouvre l'écoute de la sonnette, la publie dans la salle et ouvre le canal de parole. 409 si l'interphone n'est pas configuré |
| `DELETE /interphones/{id}/appel` | Fin d'appel : ferme les flux audio et libère le canal de parole ; le pont reste dans la salle |
| `GET /sante` | État de chaque interphone : flux vidéo (`connexion`, `pret`, `erreur`), `salle` (`nom`, `etat` `connexion`/`connecte`/`erreur`, `erreur`, `jeton_restant` en s) et `appel` en cours |

### Salle permanente (0.6.0)

Chaque interphone a une salle LiveKit fixe `toctoc-<interphone>-<4 caractères de l'id>`. Le pont la rejoint dès la configuration et n'en sort plus : si LiveKit coupe, il se reconnecte seul (nouvel essai après 1 à 30 s), et HA vérifie toutes les 30 s qu'il y est encore (sinon `reconnecter`). Le flux vidéo n'est envoyé à LiveKit que si quelqu'un le regarde (dynacast) : au repos sans spectateur, environ 2 % d'un cœur.

L'audio n'existe que pendant un appel : en dehors, le pont ne publie aucun son et `sonnette_brut` reste libre pour la sonnette. Son jeton ne permet de publier que caméra et micro dans cette seule salle, sans messages de données ; il dure 1 h et HA le renouvelle à mi-vie.

Ctrl+C quitte la salle et arrête le service en moins de 0,5 s (code 0).

Les flux go2rtc sont envoyés par HA ; les options `--frigate-url` et `--*-stream` ne servent qu'au mode manuel.

### Flux vidéo toujours ouvert

HA interroge `/sante` au démarrage puis toutes les 30 s, et envoie `PUT /interphones/{id}` pour chaque interphone absent ou modifié. Un pont relancé à la main reçoit donc sa configuration en moins de 30 s, sans rien faire côté HA.

Le pont lit alors la vidéo en continu, se reconnecte seul si go2rtc coupe (nouvel essai après 1 à 30 s), et garde les images depuis la dernière image clé. À l'arrivée d'un appel, il publie immédiatement la première image, sans attendre la caméra. Un appel qui arrive avant la configuration ouvre son propre flux vidéo, fermé à la fin de l'appel (`flux vidéo ouvert pour l'appel` dans le journal).

Mesures du 15 décembre 2026 (appel qui rejoint une salle déjà active) :

| Étape | Avant | Après |
|---|---|---|
| Première image envoyée à LiveKit après `POST /appels` | 0,4 à 1,1 s | 0,35 s |
| Première image reçue par un spectateur Python | 0,67 s | 0,4 à 0,5 s |
| Première image décodée dans le navigateur après connexion | – | 0,5 à 0,6 s |

La vidéo est réencodée plutôt que transmise telle quelle : LiveKit peut ainsi fournir une image clé à chaque nouvel arrivant sans attendre celle de la caméra (environ toutes les secondes). Un essai de transmission directe du H.264 de la caméra n'a affiché aucune image chez les spectateurs.

`DELETE` répond en 5 s au plus, même si LiveKit tarde à fermer les flux : le nettoyage continue en arrière-plan. Une connexion à LiveKit en cours n'est jamais interrompue (le SDK LiveKit arrête le processus dans ce cas) ; elle est limitée à 15 s.
