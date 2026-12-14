# TocToc — interphone pour Home Assistant

Intégration Home Assistant qui transforme une sonnette en interphone : un appui crée un appel LiveKit, le pont y fait entrer la sonnette (image, son et haut-parleur) et chaque utilisateur HA peut rejoindre l'appel avec un jeton temporaire.

> **État : version 0.2.0, en test.** Le pont reste un prototype qui tourne sur le PC ([prototype-pont/README.md](prototype-pont/README.md)). Il n'y a pas encore de fenêtre d'appel : le bouton **Répondre** des notifications ouvre LiveKit Meet.

## Fonctionnement

```text
Déclencheur (sonnette) -> TocToc crée la salle -> pont : sonnette <-> LiveKit
Utilisateur HA -> toctoc.join -> jeton temporaire -> rejoint la salle LiveKit
```

1. Le **déclencheur** change d'état : passage à « on » pour un capteur, nouvel appui pour une entité `event`, `button` ou `input_button`. Le bouton **Sonner** fait la même chose.
2. TocToc passe à l'état **Sonnerie**, choisit une salle `toctoc-<interphone>-<date>` et demande au pont de la rejoindre.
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
   - **Personnes à prévenir** et, facultatif, **Téléphones** (voir [Notifications](#notifications)).

Les deux niveaux se modifient ensuite avec **Reconfigurer**.

## Notifications

Quand on sonne, chaque personne choisie reçoit sur l'app HA de son téléphone (Android pour l'instant) :

- une notification sur le canal **d'alarme** Android (`alarm_stream`) : elle sonne même en mode silencieux ou Ne pas déranger. Elle affiche l'image de la caméra de l'interphone, si une caméra est configurée ;
- un bouton **Répondre**, qui ouvre LiveKit Meet avec un jeton personnel déjà inclus. Toucher la notification fait la même chose.

La notification est ensuite remplacée selon l'issue de l'appel :

| Issue | Personne qui a répondu | Autres personnes |
|---|---|---|
| Quelqu'un répond | Notification retirée | « Pris par X » (sans son) |
| Personne ne répond dans le délai | « Appel manqué » | « Appel manqué » |
| Raccroché avant réponse | Notification retirée | Notification retirée |

Par défaut, tous les téléphones avec l'app HA connectée au compte de la personne sont prévenus. Le champ **Téléphones** permet de restreindre : si un ou plusieurs téléphones d'une personne y sont choisis, seuls ceux-là sonnent pour elle ; les personnes dont aucun téléphone n'est choisi gardent tous les leurs. Une personne doit être liée à un utilisateur HA (**Paramètres → Personnes**).

Le jeton du lien est valable 10 minutes. Une notification ouverte après la fin de l'appel ne permet pas de le rejoindre.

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

Pendant un appel, la notification permet de répondre directement. On peut aussi, dans **Outils → Actions**, exécuter `toctoc.join` avec le capteur **État de l'appel** de l'interphone. La réponse contient `url`, `token` et `meet_url`. `meet_url` est un lien [LiveKit Meet](https://meet.livekit.io) prêt à ouvrir : il contient déjà l'URL et le jeton, il suffit de le copier dans le navigateur. LiveKit Meet est un site tiers qui reçoit le jeton. Le jeton est valable 10 minutes, pour cette salle uniquement, et porte l'identité de l'utilisateur HA (`ha-<id>`). Il faut rejoindre la salle avant la fin du délai de sonnerie ; sinon l'appel est classé « manqué » et la salle est fermée. Une commande WebSocket `toctoc/join` fournit la même chose à la future interface.

Les comptes système ou désactivés n'obtiennent pas de jeton. Le secret API LiveKit reste dans HA.

## Tests

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install pytest-homeassistant-custom-component
.\.venv\Scripts\python.exe -m pytest
```

Home Assistant ne fonctionne pas sous Windows : les tests sont prévus pour Linux. Sur ce PC, ils tournent grâce à des modules factices `fcntl`/`resource` et un plugin local `win_pytest` installés dans le venv (`-p win_pytest`), hors du dépôt.
