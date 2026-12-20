# TocToc — interphone pour Home Assistant

Intégration Home Assistant qui transforme une sonnette en interphone : un appui crée un appel LiveKit, le pont y fait entrer la sonnette (image, son et haut-parleur) et chaque utilisateur HA peut rejoindre l'appel avec un jeton temporaire.

L'icône est dérivée de [Material Design Icons « doorbell-video »](https://pictogrammers.com/library/mdi/icon/doorbell-video/) de Pictogrammers, sous [licence Apache 2.0](LICENSE-MDI-APACHE-2.0) ; sa couleur a été modifiée.

> **État : en test.** L'application Home Assistant TocToc App contient le pont et un serveur LiveKit facultatif ; le pont peut aussi être lancé sur un PC en mode développeur ([guide du pont](app/README.md)). HA lui envoie la configuration de chaque interphone et vérifie toutes les 30 s qu'il est dans sa salle LiveKit permanente. Les appels s'affichent dans HA : fenêtre d'appel sur toutes les pages, panneau **Interphone** et carte de tableau de bord.

## Fonctionnement

```text
Pont -> salle permanente toctoc-<interphone>-<id> (vidéo en continu)
Déclencheur (sonnette) -> TocToc -> pont : ouvre l'audio de la sonnette pour l'appel
Utilisateur HA -> toctoc.join -> jeton temporaire -> rejoint la salle permanente
```

Chaque interphone a une salle LiveKit fixe, `toctoc-<interphone>-<4 premiers caractères de l'id>`, où le pont reste en permanence. L'aperçu, la fenêtre d'appel et **Voir la vidéo** s'y connectent d'avance (connexion invisible, sans recevoir la vidéo tant qu'elle n'est pas affichée, fermée 30 s après que la page passe en arrière-plan) : l'image apparaît en 0,2 à 0,3 s au lieu de 0,8 à 0,9 s en 0.5.0. Aucune salle n'est créée ni supprimée par appel.

1. Le **déclencheur** change d'état : passage à « on » pour un capteur, nouvel appui pour une entité `event`, `button` ou `input_button`. Le bouton **Sonner** fait la même chose.
2. TocToc passe à l'état **Sonnerie**, attribue un identifiant d'appel et demande au pont d'ouvrir l'audio (écoute de la sonnette et canal de parole `sonnette_brut`, libre le reste du temps). Un nouvel appui pendant la sonnerie garde le même appel, fait sonner à nouveau partout (téléphones, et pages où l'on avait refusé) et relance le délai sans réponse. Une fois l'appel pris, les appuis sont ignorés.
3. Il interroge LiveKit toutes les 2 secondes. Le premier participant entré avec un jeton de cet appel fait passer l'interphone à l'état **En communication**.
4. L'appel se termine quand le dernier participant part, avec **Raccrocher**, après 2 heures, ou s'il n'y a pas de réponse dans le délai configuré (appel **manqué**). Le pont ferme alors l'audio et HA retire les participants de l'appel ; le pont et la vidéo restent dans la salle.

Après un redémarrage de HA, l'interphone revient à l'état inactif.

## Installation

L'intégration et l'application sont deux installations distinctes. Sur Home Assistant OS :

1. Dans **Paramètres → Applications → Installer une application**, ouvrir **⋮ → Dépôts** et ajouter `https://github.com/mehdikhalgui/toctoc`. Installer **TocToc App**, puis la démarrer. Activer au besoin **Démarrer au lancement** et **Watchdog**. Le pont est activé et le serveur LiveKit intégré désactivé par défaut : une installation existante continue ainsi à utiliser son serveur externe.
2. Depuis Home Assistant 2026.11, ouvrir **Paramètres → Marketplace → Ajouter depuis un lien** et ajouter `https://github.com/mehdikhalgui/toctoc`. Connecter GitHub si demandé et choisir le type **Intégration** si nécessaire. Ouvrir **TocToc** et l'installer. Suivre les indications de Home Assistant si un redémarrage est demandé.
3. Si la configuration ne s'ouvre pas après l'installation, aller dans **Paramètres → Appareils et services → Ajouter une intégration → TocToc**. Le Marketplace ne gère pas l'application : les deux installations et leurs mises à jour sont distinctes.

Avant Home Assistant 2026.11, utiliser HACS pour ajouter le même dépôt personnalisé comme intégration.

Pour développer une application locale sans publier le dépôt, copier le contenu nécessaire du dossier `app` (`config.yaml`, `Dockerfile`, `requirements.txt`, `bridge.py`, `app.py`, `manager.py`, `rootfs` et `translations`) dans `/local_apps/toctoc_app/` sur HA, puis actualiser le magasin d'applications. L'installation construit l'image sur HA. Le journal et les commandes de l'application se trouvent sous **Paramètres → Applications → TocToc App**.

Lors d'une mise à jour depuis une version utilisant le pont PC, arrêter d'abord celui-ci : le pont HA est sélectionné par défaut. L'ancienne adresse et son secret sont conservés comme réglages développeur.

Au premier démarrage, TocToc télécharge automatiquement dans `www/vendor/mediapipe/` la bibliothèque de détection de visage (MediaPipe, pour le recadrage de la caméra) : elle n'est pas versionnée dans le dépôt (lib externe), ce qui demande un accès internet à ce moment-là seulement. Une fois téléchargée, elle est servie par HA comme le reste de l'interface, sans CDN. Si le téléchargement échoue (pas d'internet), seul le recadrage automatique du visage est désactivé, le reste de TocToc fonctionne normalement.

## Configuration (dans l'interface)

1. **Paramètres → Appareils et services → Ajouter une intégration → TocToc.**
   - URL LiveKit : adresse accessible aux téléphones, par exemple `wss://livekit.example.com`.
   - **Utiliser un serveur LiveKit externe** : désactivé par défaut pour une nouvelle installation ; le serveur intégré est utilisé et ses identifiants sont récupérés automatiquement. Il faut d'abord activer et configurer LiveKit dans l'application. Pour utiliser un serveur externe, activer l'option et renseigner sa clé et son secret API. TocToc vérifie l'accès avant d'enregistrer.
   - **Utiliser un pont développeur externe** : désactivé par défaut pour utiliser le pont de l'application HA. Pour utiliser le pont sur PC, activer l'option et renseigner son URL et son secret. Ces réglages sont partagés par tous les interphones et conservés lors du retour au pont intégré.
2. Sur la carte TocToc, **Ajouter un interphone** :
   - nom, entité déclencheur (par exemple `binary_sensor.sonnette_visiteur`), caméra facultative (image des notifications et bouton « Voir la vidéo » au repos), délai sans réponse (5 à 300 s, 30 par défaut) ;
   - URL go2rtc `http://192.168.1.202:5000` et flux `sonnette_sub` (vidéo), `sonnette` (audio), `sonnette_brut` (parole). Si l'URL go2rtc est remplie, les trois flux sont obligatoires ;
   - **Personnes à prévenir** et, facultatif, **Téléphones** (voir [Notifications](#notifications)) ;
   - **Répondre ouvre** : la fenêtre d'appel de HA (par défaut) ou LiveKit Meet ;
   - **Sonner même en mode silencieux** (désactivé par défaut, voir [Notifications](#notifications)) ;
   - **Écran à la sonnette** (désactivé par défaut) : à cocher seulement si un écran est installé à la sonnette ; la fenêtre d'appel affiche alors un bouton caméra pour se montrer au visiteur ;
   - **Suivi de tête** : activé par défaut sur téléphone et sur PC, avec une option distincte pour chacun. Les choix déjà enregistrés sont conservés. Le cadrage suivi est au format carré 1:1. Le côté cible est la moyenne de la largeur et de la hauteur du visage avec leurs marges ; il passe ensuite dans une moyenne glissante des six dernières détections (environ 0,5 s à 12 images/s), puis dans la zone morte du zoom et le filtre PD existants. Au démarrage, seules les mesures disponibles sont moyennées, sans attendre six valeurs. L'historique est vidé au changement de visage suivi et après une absence de détection de plus de 1,75 s. Ce calcul peut resserrer le cadrage par rapport au maximum des deux dimensions utilisé auparavant ; le lissage ajoute un léger retard aux changements de zoom. À l'activation de la caméra, le premier cadrage attend la détection du visage jusqu'à 1,5 s ; sans détection, il reste centré. S'il y a plusieurs visages, celui dont le centre est le plus proche du centre de l'image totale de la caméra est choisi initialement. Le suivi change de visage seulement si un même autre visage reste le plus central pendant au moins une seconde continue ; une interruption de détection ou un changement de candidat remet ce délai à zéro. À distance égale, le visage suivi est conservé. L'association entre images utilise le recouvrement des cadres, sans reconnaissance d'identité ; les croisements et occultations peuvent être ambigus. Sans visage, le dernier cadrage est maintenu 1,75 s avant le retour progressif au centre. Le **debug du suivi** est désactivé par défaut : il superpose un cadre bleu pur (RGB 0, 0, 255) pointillé autour du visage suivi, avec un trait de 5 px vers l'intérieur (réduit pour les très petits visages) et des angles pleins. Les autres visages détectés ont un cadre vert pur (RGB 0, 255, 0) pointillé de 3 px, y compris le candidat pendant sa seconde de confirmation. La flèche de déplacement est rouge pur (RGB 255, 0, 0). Par-dessus, un grand rectangle blanc représente l'image totale de la caméra, à ses proportions natives ; le carré blanc à l'intérieur indique la position et la taille du recadrage visible, même sans visage détecté. Ce schéma n'affiche pas les pixels hors du recadrage ; les cadres des visages ne sont visibles que dans les limites de la vidéo recadrée. Ces éléments sont également visibles par le correspondant. Les changements prennent effet à la prochaine activation de la caméra ;
   - **Action rapide** et son **nom** (facultatif) : un bouton de plus dans la notification, par exemple « Ouvrir le portail » (script, scène, bouton, serrure, interrupteur ou volet) ;
   - **Rafraîchir l'image pendant la sonnerie** (désactivé par défaut, Android).

Les deux niveaux se modifient ensuite avec **Reconfigurer**.

### Basculer vers le pont PC

Dans la configuration de l'application, désactiver **Activer le pont intégré** et redémarrer l'application ; activer ensuite **Utiliser un pont développeur externe** dans **Reconfigurer**, puis lancer le pont PC avec `--dev` et le secret configuré. Pour revenir au pont HA, arrêter le script PC, réactiver le pont de l'application, redémarrer l'application et désactiver **Utiliser un pont développeur externe** dans l'intégration. Aucun basculement automatique n'est effectué si le pont sélectionné est indisponible. Arrêter un pont avant de démarrer l'autre ; le changement interrompt les appels en cours.

### Serveur LiveKit intégré

Dans **Paramètres → Applications → TocToc App → Configuration**, activer **Activer le serveur LiveKit intégré** et renseigner l'IPv4 que les clients doivent utiliser pour les médias : dans une installation Pangolin, c'est l'IPv4 publique du VPS. Les ports hôte `7880/tcp`, `7881/tcp` et `7882/udp` sont renseignés par défaut ; vérifier leur configuration dans l'onglet réseau, notamment après une mise à jour ou en cas de conflit avec une autre application. Redémarrer l'application après modification. Le pont et LiveKit peuvent être activés indépendamment, mais changer une option nécessite le redémarrage de toute l'application.

La clé et le secret LiveKit sont générés automatiquement et conservés dans les données de l'application. Ils transitent par la découverte Supervisor et sont inclus dans les sauvegardes : protéger ces sauvegardes. Une perte des données de l'application entraîne de nouveaux identifiants. Le serveur externe reste sélectionné dans l'intégration jusqu'au changement explicite dans **Reconfigurer** ; les anciens identifiants sont conservés.

Pour un accès distant via Pangolin, diriger la ressource HTTPS LiveKit vers l'IP de HA sur le port TCP `7880`, la ressource TCP brute vers `7881` et la ressource UDP brute vers `7882`, sans changer leurs ports publics annoncés. Vérifier les pare-feu, le certificat et que Newt peut atteindre HA. Garder l'ancien serveur et sa configuration jusqu'à avoir testé la bascule ; une réponse HTTP seule ne valide pas les médias. Voir [le guide réseau LiveKit](INSTALLATION-LIVEKIT.md). Pour HA Container, sans application Supervisor, utiliser un serveur et un pont externes.

## Notifications

Quand on sonne, chaque personne choisie reçoit sur l'app HA de son téléphone (Android ou iOS) une notification « On sonne : <interphone> » :

- **Image** : une capture de la caméra prise au moment de l'appui (gardée en mémoire dans HA, servie sous `/api/toctoc/capture/…` avec authentification ; les 20 dernières). Si la caméra ne répond pas en 1 s, le téléphone affiche l'image actuelle de la caméra. Avec **Rafraîchir l'image pendant la sonnerie** (Android), l'image est remplacée toutes les 5 s, sans son, tant que ça sonne. Sur iOS, appuyer longuement sur la notification montre la caméra **en direct**.
- **Boutons** : **Répondre** (ouvre l'app HA sur le panneau **Interphone**, `/toctoc?repondre=<interphone>`, et rejoint l'appel ; avec **Répondre ouvre : LiveKit Meet**, ouvre LiveKit Meet avec un jeton personnel), **Refuser** et, si configurée, l'**action rapide**. Toucher la notification ouvre le panneau Interphone sans répondre ; de même, toucher « Pris par X » ouvre le panneau sans rejoindre l'appel.
- **Refuser** vaut pour la personne : sa notification disparaît sur tous ses téléphones et sa fenêtre d'appel se ferme partout ; les autres continuent de sonner. Un nouvel appui sur la sonnette la fait sonner à nouveau. Si toutes les personnes prévenues ont refusé avant que quelqu'un réponde, l'appel se termine (événement `appel_refuse`).
- **Action rapide** : le téléphone demande d'abord à être déverrouillé (Android 12+ et iOS). L'action est lancée au nom de la personne et n'est acceptée que de quelqu'un de prévenu, pendant l'appel. Elle reste dans la notification « Pris par X ».
- **Android** : un compte à rebours jusqu'à l'appel manqué, contenu visible sur l'écran verrouillé (sauf si Android masque le contenu sensible), et retrait automatique si HA n'a pas pu la remplacer. Elle passe par le canal **Interphone** de l'app HA, qui respecte le mode silencieux : il est créé à la première sonnerie, puis sa sonnerie, sa vibration et le passage outre Ne pas déranger se règlent dans Android (**Paramètres → Applications → Home Assistant → Notifications → Interphone**). Avec **Sonner même en mode silencieux**, elle passe par le canal **d'alarme** (`alarm_stream`) et sonne sur le volume alarme, même en silencieux ou Ne pas déranger.
- **iOS** : notification « urgente » (*time-sensitive*, passe les modes Concentration si on l'autorise). Avec **Sonner même en mode silencieux**, c'est une alerte critique, qui sonne même en silencieux (à autoriser dans **Réglages → Notifications → Home Assistant**).

La notification est ensuite remplacée selon l'issue de l'appel :

| Issue | Personne qui a répondu | Autres personnes | Personnes qui ont refusé |
|---|---|---|---|
| Quelqu'un répond | Notification retirée | « Pris par X » (sans son), boutons **Rejoindre** et action rapide | Rien |
| Fin de l'appel répondu | — | Notification retirée | Rien |
| Personne ne répond dans le délai | « Appel manqué » | « Appel manqué » avec la capture, le nombre d'appuis et **Voir** (ouvre le panneau) | Rien |
| Raccroché avant réponse, ou tout le monde a refusé | Notification retirée | Notification retirée | — |

Par défaut, tous les téléphones avec l'app HA connectée au compte de la personne sont prévenus. Le champ **Téléphones** permet de restreindre : si un ou plusieurs téléphones d'une personne y sont choisis, seuls ceux-là sonnent pour elle ; les personnes dont aucun téléphone n'est choisi gardent tous les leurs. Une personne doit être liée à un utilisateur HA (**Paramètres → Personnes**).

Limites :

- Le jeton du lien LiveKit Meet est valable 10 minutes. Une notification ouverte après la fin de l'appel ne permet pas de le rejoindre.
- Le service de notification de l'app HA limite chaque téléphone à environ 500 notifications par jour ; le rafraîchissement de l'image en envoie une toutes les 5 s pendant la sonnerie.
- iOS ne remplace pas une alerte critique : avec **Sonner même en mode silencieux**, « Pris par X » et « Appel manqué » s'ajoutent à côté au lieu de la remplacer.
- Après un bouton sans ouverture de l'app (action rapide), Android retire la notification : TocToc la renvoie sans son.

## Fenêtre d'appel, panneau et carte

L'intégration charge un module sur toutes les pages de HA (servi par HA sous `/toctoc_static/`, bibliothèque LiveKit comprise, sans CDN) :

- **Fenêtre d'appel** : quand on sonne, une fenêtre apparaît en bas à droite de n'importe quelle page (plein écran en largeur sur téléphone) avec l'image, une sonnerie et des boutons ronds à icône (le nom s'affiche au survol) : **Répondre** et, à droite, **Refuser** (combiné rouge : coupe la sonnerie et ferme la fenêtre, et retire aussi la notification et les fenêtres d'appel des autres appareils de la même personne ; les autres personnes continuent de sonner, et un nouvel appui sur la sonnette rouvre la fenêtre). En communication : **Son** (haut-parleur), **Caméra** (seulement avec l'option **Écran à la sonnette**), **Micro** et **Raccrocher** ; un bouton sur fond foncé signale un son ou un micro coupé, ou une caméra montrée. Si quelqu'un d'autre a répondu : « Pris par X » et **Rejoindre**. Un appel sans réponse laisse « Appel manqué à HH:MM ».
- **Panneau Interphone** (barre latérale, visible par tous les utilisateurs) : tous les interphones, leur état, l'image et le dernier appel. Réglages propres à ce navigateur : **Fenêtre d'appel et sonnerie sur cet appareil** et **Son de l'appel activé en décrochant** (coché par défaut).
- **Carte** `custom:toctoc-card` (« Interphone TocToc » dans le sélecteur de cartes), avec le capteur **État de l'appel** de l'interphone comme entité.

Sans appel, la fenêtre montre une icône ; le bouton **Voir la vidéo** affiche la caméra configurée en direct (de préférence la caméra Frigate de la sonnette) jusqu'à **Masquer la vidéo** ou au prochain appel. Dès que ça sonne, et tant qu'un appel est en cours sans qu'on y soit, c'est la vidéo LiveKit du pont (flux vidéo go2rtc / Frigate), sans le son : la page la reçoit par un aperçu discret qui ne compte pas comme une réponse. Cette vidéo est prioritaire : la caméra Home Assistant n'est affichée à sa place que si elle n'arrive pas dans les 5 s (pont injoignable…) ou si aucun pont ni flux vidéo n'est configuré. En répondant, l'image reste affichée sans coupure.

Limites : le micro et la caméra ne sont disponibles qu'en HTTPS (sinon on écoute sans parler) ; le navigateur ne joue la sonnerie qu'après un premier clic sur la page, et peut bloquer le son de l'appel jusqu'à un appui sur le bouton **Son** ; une page web ne choisit pas entre écouteur et haut-parleur : le son sort là où le téléphone l'envoie (haut-parleur, casque, Bluetooth) ; **Raccrocher** quitte l'appel, qui se termine quand le dernier participant part.

## Entités et événements

Chaque interphone est un appareil avec :

| Entité | Rôle |
|---|---|
| Capteur **État de l'appel** | `idle`, `ringing` ou `in_call`. Attributs : salle (pendant un appel), appel (identifiant), début, qui a répondu, participants, dernier appel |
| Capteur **Vidéo du pont** (diagnostic, seulement avec un pont et un flux vidéo) | `ready`, `connecting`, `error` ou `unreachable` : état du flux vidéo et de la salle permanente du pont. Attributs `erreur`, `salle`, `etat_salle` (`connecte`, `connexion`, `erreur`) |
| Événement **Appel** | `appel_demarre`, `appel_repondu`, `appel_termine`, `appel_manque` ou `appel_refuse` (toutes les personnes prévenues ont refusé) |
| Bouton **Sonner** | Démarre un appel comme le déclencheur |
| Bouton **Raccrocher** | Termine l'appel en cours |

Les automatisations (notifications, lumière…) peuvent utiliser l'entité **Appel** avec le déclencheur `event.received`.

## Rejoindre un appel

Pendant un appel, la notification permet de répondre directement. On peut aussi, dans **Outils → Actions**, exécuter `toctoc.join` avec le capteur **État de l'appel** de l'interphone. La réponse contient `url`, `token` et `meet_url`. `meet_url` est un lien [LiveKit Meet](https://meet.livekit.io) prêt à ouvrir : il contient déjà l'URL et le jeton, il suffit de le copier dans le navigateur. LiveKit Meet est un site tiers qui reçoit le jeton. Le jeton `meet_url` est valable 10 minutes, celui de l'interface 2 minutes (il ne sert qu'à entrer), pour la salle de l'interphone uniquement, et porte l'identité de l'utilisateur HA suivie d'un suffixe par appareil (`ha-<id>-<suffixe>`), pour qu'une même personne puisse être connectée sur deux appareils. Seules les identités émises pour l'appel en cours comptent comme une réponse. Il faut rejoindre la salle avant la fin du délai de sonnerie ; sinon l'appel est classé « manqué ». L'interface utilise les commandes WebSocket `toctoc/join` (jeton), `toctoc/preview` (jeton d'aperçu de 2 minutes, aussi au repos : identité `apercu-<id>-<suffixe>`, invisible des autres participants ; HA ne le compte pas comme une réponse) et `toctoc/subscribe` (état des interphones en direct) et `toctoc/decline` (refus de l'utilisateur connecté). Depuis le tableau de bord dédié, cet aperçu reçoit aussi le son de la sonnette, et son jeton permet en plus de publier le micro (et la caméra, pour un interphone avec écran) : on peut y parler comme pendant un appel, mais cela reste un simple aperçu, invisible de la personne dehors, sans sonnerie ni historique.

Sécurité de la salle permanente (le serveur LiveKit est sur un VPS public) : le pont ne publie aucun son hors appel et son jeton se limite à la caméra et au micro dans cette salle ; les participants `ha-*` sont retirés à la fin de chaque appel et, au repos, à chaque vérification (30 s). Un spectateur d'aperçu est un utilisateur HA authentifié ; pendant un appel il pourrait techniquement recevoir aussi le son.

Les comptes système ou désactivés n'obtiennent pas de jeton. Le secret API LiveKit reste dans HA.

## Tests

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install pytest-homeassistant-custom-component PyTurboJPEG
.\.venv\Scripts\python.exe -m pytest
```

Home Assistant ne fonctionne pas sous Windows : les tests sont prévus pour Linux. Sur ce PC, ils tournent grâce à des modules factices `fcntl`/`resource` et un plugin local `win_pytest` installés dans le venv (`-p win_pytest`), hors du dépôt.
