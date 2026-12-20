#!/usr/bin/env bash
# Crée un LXC Debian sur Proxmox et y installe LiveKit (serveur + outil "lk").
# À lancer en root dans le Shell du nœud Proxmox.
#
# Les réponses peuvent être passées en variables d'environnement pour éviter les questions :
#   CTID, CT_HOSTNAME, CT_IP, CT_GW, CT_BRIDGE, CT_STORAGE, TPL_STORAGE, VPS_IP, CT_PASSWORD
set -Eeuo pipefail

msg() { printf '\e[1;34m==>\e[0m %s\n' "$*"; }
ok()  { printf '\e[1;32m OK\e[0m %s\n' "$*"; }
die() { printf '\e[1;31mErreur :\e[0m %s\n' "$*" >&2; exit 1; }
trap 'die "échec à la ligne $LINENO : $BASH_COMMAND"' ERR

ask() {
  local var=$1 question=$2 default=${3:-} answer
  [[ -n ${!var:-} ]] && return 0
  read -rp "$question${default:+ [$default]} : " answer
  printf -v "$var" '%s' "${answer:-$default}"
}

[[ $EUID -eq 0 ]] || die "lance ce script en root."
command -v pct >/dev/null || die "pct introuvable : lance ce script sur l'hôte Proxmox, pas dans une VM."

# --- Questions ---------------------------------------------------------------
ask CTID        "Numéro du conteneur"              "$(pvesh get /cluster/nextid)"
ask CT_HOSTNAME "Nom du conteneur"                 "livekit"
ask CT_IP       "Adresse IP fixe du LXC (CIDR)"    "192.168.1.206/24"
ask CT_GW       "Passerelle (Livebox)"             "192.168.1.1"
ask CT_BRIDGE   "Pont réseau"                      "vmbr0"
ask CT_STORAGE  "Stockage du disque"               "local-lvm"
ask TPL_STORAGE "Stockage des modèles"             "local"
ask VPS_IP      "IP publique du VPS Pangolin"      ""
if [[ -z ${CT_PASSWORD+x} ]]; then
  read -rsp "Mot de passe root du LXC (vide = aucun, accès via 'pct enter') : " CT_PASSWORD; echo
fi

ipv4='^([0-9]{1,3}\.){3}[0-9]{1,3}$'
[[ $CTID =~ ^[0-9]+$ ]]             || die "numéro de conteneur invalide : $CTID"
[[ ${CT_IP%/*} =~ $ipv4 && $CT_IP == */* ]] || die "IP invalide (format attendu 192.168.1.206/24) : $CT_IP"
[[ $CT_GW =~ $ipv4 ]]               || die "passerelle invalide : $CT_GW"
[[ $VPS_IP =~ $ipv4 ]]              || die "IP publique du VPS invalide : '$VPS_IP'"
if pct status "$CTID" &>/dev/null || qm status "$CTID" &>/dev/null; then
  die "l'ID $CTID est déjà utilisé."
fi
if ping -c1 -W1 "${CT_IP%/*}" &>/dev/null; then
  die "l'adresse ${CT_IP%/*} répond déjà sur le réseau, choisis-en une autre."
fi

# --- Modèle Debian -----------------------------------------------------------
msg "Recherche du modèle Debian"
pveam update >/dev/null
TEMPLATE=$(pveam available --section system | awk '{print $2}' \
  | grep -E '^debian-1[23]-standard_.*_amd64\.tar\.(zst|gz|xz)$' | sort -V | tail -n1 || true)
[[ -n $TEMPLATE ]] || die "aucun modèle debian-12/13-standard trouvé."
if ! pveam list "$TPL_STORAGE" | grep -q "$TEMPLATE"; then
  msg "Téléchargement de $TEMPLATE"
  pveam download "$TPL_STORAGE" "$TEMPLATE"
fi
ok "Modèle : $TEMPLATE"

# --- Création du LXC ---------------------------------------------------------
msg "Création du conteneur $CTID ($CT_HOSTNAME)"
create_args=(
  --hostname "$CT_HOSTNAME"
  --ostype debian
  --cores 2 --memory 1024 --swap 512
  --rootfs "$CT_STORAGE:8"
  --net0 "name=eth0,bridge=$CT_BRIDGE,ip=$CT_IP,gw=$CT_GW"
  --unprivileged 1 --features nesting=1
  --onboot 1
  --tags livekit
  --description "LiveKit (interphone Home Assistant)"
)
if [[ -n $CT_PASSWORD ]]; then
  create_args+=(--password "$CT_PASSWORD")
fi
pct create "$CTID" "$TPL_STORAGE:vztmpl/$TEMPLATE" "${create_args[@]}" >/dev/null
pct start "$CTID"
ok "Conteneur démarré"

msg "Attente du réseau dans le conteneur"
for _ in $(seq 1 30); do
  pct exec "$CTID" -- getent hosts deb.debian.org &>/dev/null && break
  sleep 2
done
pct exec "$CTID" -- getent hosts deb.debian.org &>/dev/null \
  || die "pas d'accès Internet depuis le conteneur (vérifie IP, passerelle et DNS)."
ok "Réseau opérationnel"

# --- Installation ------------------------------------------------------------
msg "Mise à jour de Debian et installation de curl"
pct exec "$CTID" -- env LC_ALL=C LANG=C DEBIAN_FRONTEND=noninteractive \
  bash -c 'apt-get update -qq && apt-get -y -qq upgrade && apt-get -y -qq install curl ca-certificates' >/dev/null

msg "Installation de LiveKit et de l'outil lk"
pct exec "$CTID" -- env PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
  bash -o pipefail -c 'curl -fsSL https://get.livekit.io | bash && curl -fsSL https://get.livekit.io/cli | bash'
pct exec "$CTID" -- /usr/local/bin/lk --version \
  || die "L'outil lk est introuvable ou ne fonctionne pas dans le conteneur $CTID."
pct exec "$CTID" -- bash -c 'id livekit &>/dev/null || useradd --system --no-create-home --shell /usr/sbin/nologin livekit'

API_KEY="API$(openssl rand -hex 6)"
API_SECRET="$(openssl rand -hex 24)"

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

cat >"$tmp/livekit.yaml" <<EOF
port: 7880
bind_addresses:
  - 0.0.0.0
rtc:
  tcp_port: 7881
  udp_port: 7882
  use_external_ip: false
  # IP annoncée aux clients : le VPS Pangolin fait suivre 7881/tcp et 7882/udp
  node_ip: $VPS_IP
keys:
  $API_KEY: $API_SECRET
logging:
  level: info
EOF

cat >"$tmp/livekit.service" <<'EOF'
[Unit]
Description=LiveKit server
After=network-online.target
Wants=network-online.target

[Service]
User=livekit
Group=livekit
ExecStart=/usr/local/bin/livekit-server --config /etc/livekit.yaml
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

cat >"$tmp/credentials.txt" <<EOF
LIVEKIT_API_KEY=$API_KEY
LIVEKIT_API_SECRET=$API_SECRET
EOF

pct push "$CTID" "$tmp/livekit.yaml" /etc/livekit.yaml --perms 0640
pct push "$CTID" "$tmp/livekit.service" /etc/systemd/system/livekit.service --perms 0644
pct push "$CTID" "$tmp/credentials.txt" /root/livekit-credentials.txt --perms 0600
pct exec "$CTID" -- chgrp livekit /etc/livekit.yaml

msg "Démarrage du service livekit"
pct exec "$CTID" -- systemctl daemon-reload
pct exec "$CTID" -- systemctl enable --now livekit >/dev/null 2>&1
for _ in $(seq 1 15); do
  pct exec "$CTID" -- curl -fsS http://127.0.0.1:7880 2>/dev/null | grep -q OK && break
  sleep 2
done
pct exec "$CTID" -- curl -fsS http://127.0.0.1:7880 2>/dev/null | grep -q OK \
  || die "LiveKit ne répond pas. Logs : pct exec $CTID -- journalctl -u livekit -n 50"
ok "LiveKit répond sur ${CT_IP%/*}:7880"

trap - ERR
cat <<EOF

$(printf '\e[1;32m')Installation terminée.$(printf '\e[0m')

  Conteneur      : $CTID ($CT_HOSTNAME) - ${CT_IP%/*}
  Identifiants   : /root/livekit-credentials.txt dans le conteneur
  Ne partage pas les identifiants ou les jetons d'accès.

À faire côté Pangolin :
  - Ressource HTTPS  livekit.<ton-domaine>  ->  http://${CT_IP%/*}:7880  (SSO désactivé)
  - Ressource TCP    7881                   ->  ${CT_IP%/*}:7881
  - Ressource UDP    7882                   ->  ${CT_IP%/*}:7882

Pour créer des jetons de test, entre dans le conteneur :
  pct enter $CTID
  set -a; . /root/livekit-credentials.txt; set +a
  export LIVEKIT_LEGACY_AUTH=1 LIVEKIT_URL=ws://127.0.0.1:7880
  /usr/local/bin/lk token create --join --room test --identity mehdi --valid-for 24h

Test : https://meet.livekit.io -> onglet Custom -> URL wss://livekit.<ton-domaine>
Logs :
  pct exec $CTID -- journalctl -u livekit -f
EOF
