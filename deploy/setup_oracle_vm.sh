#!/usr/bin/env bash
# Price Tracker - Oracle Cloud Always Free (Ubuntu 24.04, aarch64 or x86_64) provisioning.
# Usage (from the repo on the VM):
#   sudo CERTBOT_EMAIL=you@example.com bash deploy/setup_oracle_vm.sh
# Optional overrides: PUBLIC_IP=1.2.3.4  SSH_PORT=22  APP_USER=pricetracker
set -Eeuo pipefail
trap 'echo "ERROR: setup failed at line $LINENO" >&2' ERR

if [[ $EUID -ne 0 ]]; then
  exec sudo -E bash "$0" "$@"
fi

export DEBIAN_FRONTEND=noninteractive

DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(dirname "$DEPLOY_DIR")"
APP_DIR="/opt/price-tracker"
APP_USER="${APP_USER:-pricetracker}"
SSH_PORT="${SSH_PORT:-22}"
CERTBOT_EMAIL="${CERTBOT_EMAIL:-}"
WEBROOT="/var/www/certbot"
SITE_NAME="price-tracker"
SECRETS_DIR="$APP_DIR/secrets"

log() { printf '\n==> %s\n' "$*"; }

# ---------------------------------------------------------------- Public IP / domain
detect_public_ip() {
  local url ip
  for url in https://api.ipify.org https://checkip.amazonaws.com https://ifconfig.me/ip; do
    ip="$(curl -4 -fsS --max-time 10 "$url" 2>/dev/null | tr -d '[:space:]' || true)"
    if [[ "$ip" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]; then
      echo "$ip"
      return 0
    fi
  done
  return 1
}

if [[ -z "${PUBLIC_IP:-}" ]]; then
  log "Detecting public IPv4 address"
  PUBLIC_IP="$(detect_public_ip)" || { echo "Could not detect public IP. Re-run with PUBLIC_IP=x.x.x.x" >&2; exit 1; }
fi
if ! [[ "$PUBLIC_IP" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]; then
  echo "Invalid PUBLIC_IP: $PUBLIC_IP" >&2
  exit 1
fi
DOMAIN="${PUBLIC_IP//./-}.sslip.io"
echo "Public IP: $PUBLIC_IP"
echo "Domain:    $DOMAIN"

# ---------------------------------------------------------------- Packages
log "Installing packages"
apt-get update -y
apt-get install -y \
  python3 python3-venv python3-pip python3-dev build-essential \
  nginx certbot ufw rsync curl ca-certificates \
  libxml2-dev libxslt1-dev
echo iptables-persistent iptables-persistent/autosave_v4 boolean false | debconf-set-selections
echo iptables-persistent iptables-persistent/autosave_v6 boolean false | debconf-set-selections
apt-get install -y iptables-persistent netfilter-persistent

# ---------------------------------------------------------------- Firewall: iptables (Oracle default REJECT rule) then ufw
log "Configuring iptables (Oracle Ubuntu default rules)"
ipt_allow() {
  local port="$1"
  if ! iptables -C INPUT -p tcp --dport "$port" -m conntrack --ctstate NEW -j ACCEPT 2>/dev/null; then
    iptables -I INPUT 1 -p tcp --dport "$port" -m conntrack --ctstate NEW -j ACCEPT
  fi
  if command -v ip6tables >/dev/null 2>&1; then
    if ! ip6tables -C INPUT -p tcp --dport "$port" -m conntrack --ctstate NEW -j ACCEPT 2>/dev/null; then
      ip6tables -I INPUT 1 -p tcp --dport "$port" -m conntrack --ctstate NEW -j ACCEPT 2>/dev/null || true
    fi
  fi
}
ipt_allow "$SSH_PORT"
ipt_allow 80
ipt_allow 443
netfilter-persistent save

log "Configuring ufw"
ufw allow "${SSH_PORT}/tcp"
ufw allow 80/tcp
ufw allow 443/tcp
ufw --force enable

# ---------------------------------------------------------------- App user, directories, venv
log "Creating application user and directories"
if ! id "$APP_USER" >/dev/null 2>&1; then
  useradd --system --home-dir "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER"
fi
mkdir -p "$APP_DIR" "$APP_DIR/backend" "$SECRETS_DIR" "$WEBROOT"

log "Syncing backend code"
if [[ ! -d "$REPO_DIR/backend" ]]; then
  echo "Missing $REPO_DIR/backend" >&2
  exit 1
fi
rsync -a --delete --exclude '__pycache__' --exclude '*.pyc' --exclude '.venv' \
  "$REPO_DIR/backend/" "$APP_DIR/backend/"

REQ_FILE=""
for candidate in "$REPO_DIR/requirements.txt" "$REPO_DIR/backend/requirements.txt"; do
  if [[ -f "$candidate" ]]; then REQ_FILE="$candidate"; break; fi
done
if [[ -z "$REQ_FILE" ]]; then
  echo "requirements.txt not found in $REPO_DIR or $REPO_DIR/backend" >&2
  exit 1
fi
cp "$REQ_FILE" "$APP_DIR/requirements.txt"

log "Creating Python venv and installing dependencies"
if [[ ! -x "$APP_DIR/venv/bin/python" ]]; then
  python3 -m venv "$APP_DIR/venv"
fi
"$APP_DIR/venv/bin/pip" install --upgrade pip wheel setuptools
"$APP_DIR/venv/bin/pip" install -r "$APP_DIR/requirements.txt"

# ---------------------------------------------------------------- .env
if [[ ! -f "$APP_DIR/.env" ]]; then
  log "Creating $APP_DIR/.env"
  cat > "$APP_DIR/.env" <<ENVEOF
FIREBASE_CREDENTIALS=$SECRETS_DIR/firebase.json
PRIORITY_POLL_SECONDS=300
STANDARD_POLL_SECONDS=1800
POLL_JITTER_FRACTION=0.2
TIER3_CONFIRM_SECONDS=45
PRIORITY_CONCURRENCY=3
STANDARD_CONCURRENCY=3
WORKER_TICK_SECONDS=2
ENVEOF
else
  log "Keeping existing $APP_DIR/.env"
fi

chown -R "$APP_USER:$APP_USER" "$APP_DIR"
chmod 750 "$APP_DIR"
chmod 700 "$SECRETS_DIR"
chmod 600 "$APP_DIR/.env"
find "$SECRETS_DIR" -type f -exec chmod 600 {} \;

# ---------------------------------------------------------------- systemd
log "Installing systemd service"
install -m 644 "$DEPLOY_DIR/price-tracker.service" /etc/systemd/system/price-tracker.service
systemctl daemon-reload
systemctl enable price-tracker.service

# ---------------------------------------------------------------- Nginx + Certbot
log "Configuring Nginx (HTTP bootstrap for ACME)"
rm -f /etc/nginx/sites-enabled/default
cat > "/etc/nginx/sites-available/$SITE_NAME" <<NGXEOF
server {
    listen 80;
    server_name $DOMAIN;
    location /.well-known/acme-challenge/ { root $WEBROOT; }
    location / { return 404; }
}
NGXEOF
ln -sf "/etc/nginx/sites-available/$SITE_NAME" "/etc/nginx/sites-enabled/$SITE_NAME"
nginx -t
systemctl enable nginx
systemctl restart nginx

CERT_PATH="/etc/letsencrypt/live/$DOMAIN/fullchain.pem"
if [[ ! -f "$CERT_PATH" ]]; then
  log "Requesting Let's Encrypt certificate for $DOMAIN"
  CERTBOT_ARGS=(certonly --webroot -w "$WEBROOT" -d "$DOMAIN" --agree-tos --non-interactive --keep-until-expiring)
  if [[ -n "$CERTBOT_EMAIL" ]]; then
    CERTBOT_ARGS+=(--email "$CERTBOT_EMAIL")
  else
    CERTBOT_ARGS+=(--register-unsafely-without-email)
  fi
  if ! certbot "${CERTBOT_ARGS[@]}"; then
    cat >&2 <<MSG

Certbot failed. Verify that the Oracle Cloud VCN Security List / NSG allows
ingress TCP 80 and 443 from 0.0.0.0/0, then re-run this script.
MSG
    exit 1
  fi
else
  log "Certificate already present for $DOMAIN"
fi

mkdir -p /etc/letsencrypt/renewal-hooks/deploy
cat > /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh <<'HOOKEOF'
#!/usr/bin/env bash
systemctl reload nginx
HOOKEOF
chmod 755 /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh

log "Installing final HTTPS Nginx site"
sed "s/__DOMAIN__/$DOMAIN/g" "$DEPLOY_DIR/nginx_site.conf" > "/etc/nginx/sites-available/$SITE_NAME"
nginx -t
systemctl reload nginx

systemctl enable --now certbot.timer 2>/dev/null || true

# ---------------------------------------------------------------- Start service
if [[ -s "$SECRETS_DIR/firebase.json" ]]; then
  log "Starting price-tracker service"
  systemctl restart price-tracker.service
  sleep 3
  systemctl --no-pager --full status price-tracker.service || true
else
  cat <<MSG

NOTE: $SECRETS_DIR/firebase.json not found; service enabled but NOT started.
Upload your Firebase service-account key, then run:
  sudo install -o $APP_USER -g $APP_USER -m 600 firebase.json $SECRETS_DIR/firebase.json
  sudo systemctl restart price-tracker
MSG
fi

cat <<DONE

============================================================
 Deployment complete
 Base URL : https://$DOMAIN
 Health   : https://$DOMAIN/health
 Logs     : journalctl -u price-tracker -f
 Env file : $APP_DIR/.env
============================================================
DONE