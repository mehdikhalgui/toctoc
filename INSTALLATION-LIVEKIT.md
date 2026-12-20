# Installer LiveKit dans un LXC Proxmox

Ce guide décrit le mode **serveur externe**. L'application HA TocToc peut également héberger LiveKit : voir [le README](README.md#serveur-livekit-intégré). Le réseau Pangolin doit toujours acheminer séparément la signalisation et les médias.

Ce guide décrit l'installation utilisée pour le projet interphone : LiveKit tourne dans un conteneur Debian séparé de Home Assistant, sur Proxmox. Pangolin donne accès au serveur depuis l'extérieur, sans ouvrir de port sur la Livebox.

Le [script d'installation](scripts/livekit-lxc.sh) crée un **nouveau** conteneur. Il ne configure pas Pangolin ni Home Assistant.

> **État du projet :** le LXC et la réponse locale de LiveKit ont été vérifiés. Après configuration et redémarrage de Pangolin, un test LiveKit Meet avec deux appareils, dont un en 4G/5G sans Wi-Fi, a confirmé l'audio et la vidéo dans les deux sens. Ce test ne vérifie pas séparément chaque transport ni le pont vers la sonnette.

LiveKit est **auto-hébergé** dans le LXC : un compte LiveKit Cloud n'est pas nécessaire pour les appels. À distance, les connexions passent par le VPS et le tunnel Pangolin/Newt existant. Le script n'installe pas Newt : il faut réutiliser le site Newt de la maison, à condition qu'il puisse joindre le LXC. Le client de test LiveKit Meet proposé plus loin est, lui, un site tiers.

**Étape suivante après l'installation :** le [guide du pont sonnette–LiveKit](prototype-pont/README.md) explique son fonctionnement, son lancement développeur sur PC, les jetons de test et les tests avec la caméra. Le pont a été testé avec deux participants, dont un en 5G : voix simultanées et départ/retour fonctionnels, délai audio estimé à 0,5 seconde.

## 1. Avant de commencer

- Accès administrateur à l'interface Proxmox et à son **Shell**, ainsi qu'au serveur VPS Pangolin et à son interface.
- Un site Pangolin/Newt déjà connecté à la maison, capable d'atteindre le réseau du LXC.
- Un Proxmox x86-64/amd64, une connexion Internet, un stockage acceptant les modèles et un stockage pour le disque du conteneur.
- Un identifiant de conteneur et une adresse IPv4 locale libres. Réserver l'adresse hors de la plage DHCP ou l'exclure de cette plage dans la Livebox : une absence de réponse au ping ne prouve pas qu'une adresse est libre.
- L'IPv4 publique du VPS Pangolin et un nom de domaine utilisable, par exemple `livekit.okyto.fr`.

Le script utilise les dernières versions disponibles au moment de son exécution : Debian 12 ou 13 et les versions publiées de LiveKit et de sa CLI. Il télécharge et exécute les installateurs officiels LiveKit : il faut donc leur faire confiance et disposer d'un accès Internet.

### Valeurs de l'installation actuelle

Ces valeurs sont des exemples à vérifier lors d'une future installation :

| Paramètre | Valeur |
|---|---|
| ID du LXC | `103` s'il est libre |
| Nom | `livekit` |
| Adresse du LXC | `192.168.1.206/24` si elle est libre |
| Passerelle | `192.168.1.1` si c'est l'adresse de la Livebox |
| Pont Proxmox | `vmbr0` |
| Stockage disque | `local-lvm` |
| Stockage des modèles | `local` |
| Nom public | `livekit.okyto.fr` |

L'IP publique demandée par le script est celle du **VPS Pangolin**, pas celle du LXC ni celle de la Livebox. La retrouver dans le panneau de l'hébergeur. `nslookup pangolin.okyto.fr` peut donner une indication, mais si le domaine utilise un proxy DNS, le résultat peut être l'IP du proxy et non celle du VPS. Saisir uniquement l'IPv4, sans `https://` ni port.

## 2. Copier le script sur Proxmox

Depuis PowerShell sur le PC Windows, remplacer `IP_PROXMOX` par l'adresse de Proxmox :

```powershell
scp C:\Users\Mehdi\Desktop\workspace\ha\toctoc\scripts\livekit-lxc.sh root@IP_PROXMOX:/root/
```

Cette commande copie la version locale du script et remplace celle éventuellement présente dans `/root` sur Proxmox. Il faut un accès SSH autorisé à Proxmox ; sinon, transférer le fichier par un autre moyen sûr. Le script doit conserver des fins de ligne Linux.

## 3. Créer le conteneur et installer LiveKit

Dans l'interface Proxmox, ouvrir **pve → Shell**, puis exécuter en root :

```bash
bash /root/livekit-lxc.sh
```

Répondre aux questions ; **Entrée** conserve la valeur entre crochets. Pour le mot de passe root du LXC, saisir un mot de passe fort et unique si l'on souhaite pouvoir se connecter via sa console ; la saisie ne s'affiche pas. Il est aussi possible de laisser vide et d'entrer depuis le Shell Proxmox avec `pct enter 103`.

Le script :

1. Vérifie que l'ID n'est pas déjà utilisé et teste si l'IP répond au ping.
2. Télécharge le modèle Debian si nécessaire et crée un LXC non privilégié : 2 cœurs, 1 Go de RAM, 512 Mo de swap, 8 Go de disque, nesting et démarrage automatique activés.
3. Met Debian à jour, installe le serveur LiveKit et la CLI `lk`, puis crée un compte de service et le service systemd.
4. Génère une clé API et un secret, configure l'IP publique du VPS et vérifie que LiveKit répond localement sur le port 7880.

À la fin, `OK LiveKit répond` confirme **uniquement la réponse locale**. Si le script échoue après création du conteneur, celui-ci peut rester présent : ne pas relancer aveuglément, vérifier son état et ses données avant toute action. Le script ne remplace ni ne supprime un conteneur existant.

## 4. Identifiants et vérification locale

Les fichiers suivants sont **dans le LXC**, pas sur l'hôte Proxmox :

| Fichier | Contenu |
|---|---|
| `/etc/livekit.yaml` | Configuration LiveKit, y compris les identifiants |
| `/root/livekit-credentials.txt` | Clé et secret API |
| `/etc/systemd/system/livekit.service` | Service systemd |

Ne pas partager les identifiants ni les jetons : ils permettent d'accéder au service. Ne pas les mettre dans Git, une capture d'écran ou une discussion. Prévoir une sauvegarde protégée du conteneur et de ses identifiants. Une nouvelle installation génère de nouveaux identifiants : tout client configuré avec les anciens devra être mis à jour.

Dans le Shell **Proxmox**, adapter `103` si nécessaire :

```bash
pct status 103
pct exec 103 -- systemctl is-active livekit
pct exec 103 -- curl -fsS http://127.0.0.1:7880
pct exec 103 -- /usr/local/bin/lk --version
```

Résultats attendus : conteneur démarré, service `active`, réponse `OK`, puis version de la CLI. Pour accéder au conteneur : `pct enter 103` ; pour revenir à Proxmox : `exit`.

## 5. Exposer LiveKit avec Pangolin

Le tableau ci-dessous utilise l'IP et le nom de l'exemple. Le site Newt choisi doit pouvoir joindre l'IP du LXC.

| Accès public | Cible dans le réseau local | Rôle |
|---|---|---|
| `https://livekit.okyto.fr` | HTTP `192.168.1.206:7880` | API et signalisation WebSocket |
| IPv4 du VPS, TCP `7881` | `192.168.1.206:7881` | Transport WebRTC TCP de secours |
| IPv4 du VPS, UDP `7882` | `192.168.1.206:7882` | Transport WebRTC UDP |

Les ports publics TCP et UDP doivent correspondre à ceux indiqués, puisque LiveKit les annonce aux clients. Le script utilise l'IPv4 du VPS comme `node_ip` : si cette IP change, adapter la configuration LiveKit et redémarrer son service.

### 5.1 Ressource HTTPS

1. Dans Pangolin, ajouter une ressource **HTTP/HTTPS** publique pour `livekit.okyto.fr` et choisir le site Newt de la maison.
2. Ajouter la cible **HTTP**, adresse `192.168.1.206`, port `7880`. Le certificat HTTPS est géré côté Pangolin ; le lien vers le LXC reste en HTTP sur le réseau privé.
3. Configurer le DNS du nom choisi vers le VPS et vérifier l'obtention du certificat. Un proxy DNS intermédiaire peut modifier le chemin réseau ; vérifier sa compatibilité.
4. Désactiver l'authentification Pangolin interactive pour **cette ressource LiveKit uniquement**, afin que les clients WebSocket puissent s'y connecter. Les accès LiveKit reposent alors sur ses clés et jetons, pas sur le SSO Pangolin.
5. Ouvrir `https://livekit.okyto.fr` : la réponse `OK` vérifie la route HTTPS, mais pas encore l'audio ou l'UDP.

### 5.2 Ressources TCP et UDP

> Les ressources brutes TCP/UDP ne bénéficient pas de l'authentification Pangolin. Elles sont accessibles depuis Internet : protéger les clés et jetons LiveKit et n'exposer que les ports nécessaires.

Contrairement à la ressource HTTPS, ces ressources utilisent l'**IP publique du VPS et un port**, pas un sous-domaine. Il n'y a donc pas de nouveau DNS à créer pour elles.

1. Dans Pangolin, créer une ressource **Raw TCP/UDP** en TCP : port public `7881`, site Newt de la maison, cible `192.168.1.206`, port `7881`. Lui donner par exemple le nom `livekit-tcp`.
2. Créer une seconde ressource, par exemple `livekit-udp`, en UDP : port public `7882`, même site, cible `192.168.1.206`, port `7882`.
3. Laisser **Proxy Protocol** désactivé pour la ressource TCP.
4. Autoriser `7881/tcp` et `7882/udp` dans le pare-feu du VPS **et** celui de son hébergeur, s'ils sont actifs. Préserver les règles existantes, notamment l'accès SSH. Vérifier également les pare-feu Proxmox/LXC et la connectivité Newt vers le conteneur. Ne pas ouvrir ces ports sur la Livebox.

### 5.3 Configuration de la pile Pangolin sur le VPS

Les indications suivantes viennent de la documentation Pangolin actuelle. L'installation utilisée lors de la discussion était en version **1.18.4** : vérifier les noms de fichiers, options et écrans applicables à la version installée avant de modifier quoi que ce soit. Les fichiers ci-dessous sont sur le **VPS**, dans le répertoire de la pile Pangolin, pas dans le LXC.

Avant modification, sauvegarder les fichiers de configuration concernés dans un emplacement protégé. Le redémarrage de la pile interrompt temporairement les services passant par Pangolin. Si les ports ou entrées existent déjà, ne pas créer de doublons et vérifier qu'ils ne servent pas à un autre service.

- Dans `config/config.yml`, vérifier l'option suivante, en l'ajoutant à la section `flags` existante si nécessaire :

  ```yaml
  flags:
    allow_raw_resources: true
  ```

  S'il existe déjà une section `flags`, ajouter seulement la ligne `allow_raw_resources` dans cette section.
- Dans `docker-compose.yml`, ajouter les ports suivants à la liste `ports` existante du service `gerbil`, sans supprimer les autres :

  ```yaml
  - "7881:7881/tcp"
  - "7882:7882/udp"
  ```

- Dans `config/traefik/traefik_config.yml`, ajouter sous `entryPoints` existant :

  ```yaml
  tcp-7881:
    address: ":7881/tcp"
  udp-7882:
    address: ":7882/udp"
  ```

Dans cette installation, Traefik utilise `network_mode: service:gerbil` : ses ports sont donc publiés sur **Gerbil**, pas sur le service Traefik. Les noms et les chemins peuvent différer sur une autre installation.

#### Pare-feu nftables du VPS

Sur le VPS utilisé lors de l'installation, la chaîne `input` de la table `inet filter` a une politique `drop` et l'interface publique s'appelle `enp0s20`. Pour une configuration identique, les règles suivantes autorisent les deux ports dans cette chaîne :

```nft
iifname "enp0s20" tcp dport 7881 accept
iifname "enp0s20" udp dport 7882 accept
```

Adapter l'interface et les règles à la configuration réelle, sans remplacer le pare-feu existant. Sauvegarder la configuration avant modification et conserver un accès SSH ou console de secours. Les ports publiés par Docker peuvent emprunter la chaîne `forward` plutôt que `input` : ces deux règles seules ne prouvent donc pas que le trafic fonctionne ou qu'il est filtré comme prévu. Vérifier aussi les règles Docker et le pare-feu de l'hébergeur.

#### Vérification et redémarrage

Vérifier l'indentation YAML et la configuration Compose :

```bash
cd /opt/pangolin
sudo docker compose config -q
```

Une absence de message indique que Compose accepte sa configuration ; cette commande ne valide pas toute la configuration Traefik.

Puis, pendant une fenêtre d'interruption acceptée, redémarrer la pile selon la [documentation Pangolin](https://docs.pangolin.net/manage/resources/public/raw-resources). L'accès distant à Home Assistant et aux autres ressources Pangolin sera temporairement interrompu :

```bash
sudo docker compose down && sudo docker compose up -d
sudo docker compose ps
```

Ne pas ajouter `-v` : cette option supprimerait aussi les volumes concernés. Si le démarrage échoue après l'arrêt, consulter l'erreur, corriger la configuration puis relancer `sudo docker compose up -d`. Les copies des fichiers permettent au besoin de rétablir leur configuration précédente avant de relancer la pile.

Vérifier que les services Pangolin, Gerbil et Traefik sont démarrés avec `docker compose ps`, que le site Newt est reconnecté dans Pangolin, puis que Home Assistant et `https://livekit.okyto.fr` répondent à nouveau. Lors de l'installation actuelle, Pangolin a redémarré et l'accès distant à Home Assistant a été confirmé ; le test média décrit ci-dessous a ensuite réussi.

## 6. Tester depuis l'extérieur

### Créer deux jetons temporaires

Dans le Shell **Proxmox**, entrer dans le LXC :

```bash
pct enter 103
set -a
. /root/livekit-credentials.txt
set +a
export LIVEKIT_LEGACY_AUTH=1
export LIVEKIT_URL=wss://livekit.okyto.fr
/usr/local/bin/lk token create --join --room test --identity participant1 --valid-for 24h
/usr/local/bin/lk token create --join --room test --identity participant2 --valid-for 24h
```

La CLI LiveKit 3 utilise par défaut l'authentification Cloud ; `LIVEKIT_LEGACY_AUTH=1` lui indique d'utiliser les clés du serveur auto-hébergé. Aucun compte Cloud n'est nécessaire.

Utiliser le jeton affiché par chaque commande, avec une identité différente pour chaque appareil. Ils sont sensibles et valables jusqu'à 24 h : ne pas les partager ni les publier. `exit` permet de quitter le LXC.

### Essai avec deux appareils

1. Sur le PC, ouvrir [LiveKit Meet](https://meet.livekit.io), onglet **Custom**, saisir l'URL `wss://livekit.okyto.fr` et le premier jeton.
2. Sur un téléphone, couper le Wi-Fi et utiliser la 4G/5G. Ouvrir la même page, avec le deuxième jeton.
3. Autoriser les micros et, pour tester la vidéo, les caméras. Vérifier que chacun entend et voit l'autre ; utiliser un casque pour éviter l'écho.

LiveKit Meet est une page hébergée par un tiers, utilisée ici uniquement pour le test : on y saisit un jeton d'accès temporaire. Si ce recours à un service externe n'est pas souhaité, utiliser un client de test auto-hébergé à la place.

Une réponse `OK` en HTTPS ne suffit pas : la connexion WebRTC et le son en 4G doivent aussi fonctionner. Ce test ne valide pas encore le pont vers la sonnette ni le mixage des voix pour son haut-parleur. Cette configuration ne met pas en place de serveur TURN ; certains réseaux restrictifs pourront nécessiter une configuration supplémentaire.

## 7. Commandes utiles

Depuis le Shell **Proxmox** :

```bash
pct exec 103 -- systemctl status livekit
pct exec 103 -- journalctl -u livekit -n 50 --no-pager
pct exec 103 -- journalctl -u livekit -f
```

Pour quitter le suivi des logs : **Ctrl+C**. Avant de partager des logs, retirer tout secret ou jeton.

## Références

- [Ports et pare-feu LiveKit](https://docs.livekit.io/transport/self-hosting/ports-firewall/)
- [Ressources TCP/UDP Pangolin](https://docs.pangolin.net/manage/resources/public/raw-resources)
- [Création de jetons avec la CLI LiveKit](https://docs.livekit.io/reference/developer-tools/livekit-cli/rooms/)
