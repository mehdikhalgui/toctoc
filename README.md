# TocToc — interphone pour Home Assistant

Intégration Home Assistant qui transforme une sonnette en interphone : un appui crée un appel LiveKit, le pont y fait entrer la sonnette (image, son et haut-parleur) et chaque utilisateur HA peut rejoindre l'appel avec un jeton temporaire.

> **État : version 0.3.0, en test.** Le pont reste un prototype qui tourne sur le PC ([prototype-pont/README.md](prototype-pont/README.md)). Les appels s'affichent dans HA : fenêtre d'appel sur toutes les pages, panneau **Interphone** et carte de tableau de bord.

## Fonctionnement

```text
Déclencheur (sonnette) -> TocToc crée la salle -> pont : sonnette <-> LiveKit
Utilisateur HA -> toctoc.join -> jeton temporaire -> rejoint la salle LiveKit
```

1. Le **déclencheur** change d'état : passage à « on » pour un capteur, nouvel appui pour une entité `event`, `button` ou `input_button`. Le bouton **Sonner** fait la même chose.
2. TocToc passe à l'état **Sonnerie**, choisit une salle `toctoc-<interphone>-<date>` et demande au pont de la rejoindre. Un nouvel appui pendant la sonnerie garde le même appel, fait sonner à nouveau partout (téléphones, et pages où l'on avait refusé) et relance le délai sans réponse. Une fois l'appel pris, les appuis sont ignorés.
3. Il interroge LiveKit toutes les 2 secondes. Le premier participant autre que le pont fait passer l'interphone à l'état **En communication**.
4. L'appel se termine quand le dernier participant part, avec **Raccrocher**, après 2 heures, ou s'il n'y a pas de réponse dans le délai configuré (appel **manqué**). La salle LiveKit est alors supprimée.

Après un redémarrage de HA, l'interphone revient à l'état inactif.

## Installation

Copier `custom_components/toctoc` dans `/config/custom_components/` de Home Assistant, puis redémarrer HA. Depuis le PC, avec la clé SSH ajoutée dans l'app **Terminal & SSH** :

```powershell
ssh root@192.168.1.201 "rm -rf /config/custom_components/toctoc"
scp -r custom_components\toctoc root@192.168.1.201:/config/custom_components/
ssh root@192.168.1.201 "ha core check && ha core restart"
```

## Configuration (dans l'interface)

1. **Paramètres → Appareils et services → Ajouter une intégration → TocToc.**
   - URL LiveKit : `wss://livekit.okyto.fr`.
   - Clé et secret API : dans `/root/livekit-credentials.txt` du LXC 103. TocToc vérifie l'accès avant d'enregistrer.
   - URL du pont (facultatif) : par exemple `http://<IP du PC>:8790`, avec le même secret que `TOCTOC_PONT_SECRET`. Sans pont, l'appel a lieu sans la sonnette.
2. Sur la carte TocToc, **Ajouter un interphone** :
   - nom, entité déclencheur (par exemple `binary_sensor.sonnette_visiteur`), caméra facultative, délai sans réponse (5 à 300 s, 30 par défaut) ;
   - URL go2rtc `http://192.168.1.202:5000` et flux `sonnette_sub` (vidéo), `sonnette` (audio), `sonnette_brut` (parole). Si l'URL go2rtc est remplie, les trois flux sont obligatoires ;
   - **Personnes à prévenir** et, facultatif, **Téléphones** (voir [Notifications](#notifications)) ;
   - **Répondre ouvre** : la fenêtre d'appel de HA (par défaut) ou LiveKit Meet ;
   - **Sonner même en mode silencieux** (désactivé par défaut, voir [Notifications](#notifications)) ;
   - **Écran à la sonnette** (désactivé par défaut) : à cocher seulement si un écran est installé à la sonnette ; la fenêtre d'appel affiche alors un bouton caméra pour se montrer au visiteur.

Les deux niveaux se modifient ensuite avec **Reconfigurer**.

## Notifications

Quand on sonne, chaque personne choisie reçoit sur l'app HA de son téléphone (Android pour l'instant) :

- une notification prioritaire sur le canal Android **Interphone** de l'app HA : elle respecte le mode silencieux. Ce canal est créé sur le téléphone à la première sonnerie ; ensuite, sa sonnerie, sa vibration et le passage outre Ne pas déranger se règlent dans Android (**Paramètres → Applications → Home Assistant → Notifications → Interphone**). Avec l'option **Sonner même en mode silencieux**, la notification passe par le canal **d'alarme** (`alarm_stream`) et sonne sur le volume alarme, même en mode silencieux ou Ne pas déranger. Elle affiche l'image de la caméra de l'interphone, si une caméra est configurée ;
- un bouton **Répondre**, qui ouvre l'app HA sur le panneau **Interphone** (`/toctoc?repondre=<interphone>`) et rejoint l'appel. Avec l'option **Répondre ouvre : LiveKit Meet**, il ouvre LiveKit Meet avec un jeton personnel déjà inclus. Toucher la notification fait la même chose.

La notification est ensuite remplacée selon l'issue de l'appel :

| Issue | Personne qui a répondu | Autres personnes |
|---|---|---|
| Quelqu'un répond | Notification retirée | « Pris par X » (sans son) |
| Personne ne répond dans le délai | « Appel manqué » | « Appel manqué » |
| Raccroché avant réponse | Notification retirée | Notification retirée |

Par défaut, tous les téléphones avec l'app HA connectée au compte de la personne sont prévenus. Le champ **Téléphones** permet de restreindre : si un ou plusieurs téléphones d'une personne y sont choisis, seuls ceux-là sonnent pour elle ; les personnes dont aucun téléphone n'est choisi gardent tous les leurs. Une personne doit être liée à un utilisateur HA (**Paramètres → Personnes**).

Le jeton du lien LiveKit Meet est valable 10 minutes. Une notification ouverte après la fin de l'appel ne permet pas de le rejoindre.

## Fenêtre d'appel, panneau et carte

L'intégration charge un module sur toutes les pages de HA (servi par HA sous `/toctoc_static/`, bibliothèque LiveKit comprise, sans CDN) :

- **Fenêtre d'appel** : quand on sonne, une fenêtre apparaît en bas à droite de n'importe quelle page (plein écran en largeur sur téléphone) avec l'image, une sonnerie et des boutons ronds à icône (le nom s'affiche au survol) : **Répondre** et, à droite, **Refuser sur cet appareil** (combiné rouge : coupe la sonnerie et ferme la fenêtre ici seulement, les autres appareils continuent de sonner ; l'appel continue jusqu'au délai sans réponse, et un nouvel appui sur la sonnette rouvre la fenêtre). En communication : **Son** (haut-parleur), **Caméra** (seulement avec l'option **Écran à la sonnette**), **Micro** et **Raccrocher** ; un bouton sur fond foncé signale un son ou un micro coupé, ou une caméra montrée. Si quelqu'un d'autre a répondu : « Pris par X » et **Rejoindre**. Un appel sans réponse laisse « Appel manqué à HH:MM ».
- **Panneau Interphone** (barre latérale, visible par tous les utilisateurs) : tous les interphones, leur état, l'image et le dernier appel. Réglages propres à ce navigateur : **Fenêtre d'appel et sonnerie sur cet appareil** et **Son de l'appel activé en décrochant** (coché par défaut).
- **Carte** `custom:toctoc-card` (« Interphone TocToc » dans le sélecteur de cartes), avec le capteur **État de l'appel** de l'interphone comme entité.

Sans appel, l'image est celle de la caméra configurée (sinon une icône). Dès que ça sonne, et tant qu'un appel est en cours sans qu'on y soit, c'est la vidéo LiveKit du pont, sans le son : la page la reçoit par un aperçu discret qui ne compte pas comme une réponse. En répondant, l'image reste affichée sans coupure.

Limites : le micro et la caméra ne sont disponibles qu'en HTTPS (sinon on écoute sans parler) ; le navigateur ne joue la sonnerie qu'après un premier clic sur la page, et peut bloquer le son de l'appel jusqu'à un appui sur le bouton **Son** ; une page web ne choisit pas entre écouteur et haut-parleur : le son sort là où le téléphone l'envoie (haut-parleur, casque, Bluetooth) ; **Raccrocher** quitte l'appel, qui se termine quand le dernier participant part.

## Entités et événements

Chaque interphone est un appareil avec :

| Entité | Rôle |
|---|---|
| Capteur **État de l'appel** | `idle`, `ringing` ou `in_call`. Attributs : salle, début, qui a répondu, participants, dernier appel |
| Événement **Appel** | `appel_demarre`, `appel_repondu`, `appel_termine` ou `appel_manque` |
| Bouton **Sonner** | Démarre un appel comme le déclencheur |
| Bouton **Raccrocher** | Termine l'appel en cours |

Les automatisations (notifications, lumière…) peuvent utiliser l'entité **Appel** avec le déclencheur `event.received`.

## Rejoindre un appel

Pendant un appel, la notification permet de répondre directement. On peut aussi, dans **Outils → Actions**, exécuter `toctoc.join` avec le capteur **État de l'appel** de l'interphone. La réponse contient `url`, `token` et `meet_url`. `meet_url` est un lien [LiveKit Meet](https://meet.livekit.io) prêt à ouvrir : il contient déjà l'URL et le jeton, il suffit de le copier dans le navigateur. LiveKit Meet est un site tiers qui reçoit le jeton. Le jeton est valable 10 minutes, pour cette salle uniquement, et porte l'identité de l'utilisateur HA suivie d'un suffixe par appareil (`ha-<id>-<suffixe>`), pour qu'une même personne puisse être connectée sur deux appareils. Il faut rejoindre la salle avant la fin du délai de sonnerie ; sinon l'appel est classé « manqué » et la salle est fermée. L'interface utilise les commandes WebSocket `toctoc/join` (jeton), `toctoc/preview` (jeton d'aperçu : identité `apercu-<id>-<suffixe>`, réception seule, invisible des autres participants ; HA ne le compte pas comme une réponse) et `toctoc/subscribe` (état des interphones en direct).

Les comptes système ou désactivés n'obtiennent pas de jeton. Le secret API LiveKit reste dans HA.

## Tests

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install pytest-homeassistant-custom-component
.\.venv\Scripts\python.exe -m pytest
```

Home Assistant ne fonctionne pas sous Windows : les tests sont prévus pour Linux. Sur ce PC, ils tournent grâce à des modules factices `fcntl`/`resource` et un plugin local `win_pytest` installés dans le venv (`-p win_pytest`), hors du dépôt.
