#!/usr/bin/env bash
# Turns a fresh Ubuntu server into the Tomato AI Platform. Run it again to install a new version:
# it fetches the newest code and keeps your keys and your data.
#
#   curl -fsSL https://raw.githubusercontent.com/SuppaTessta/tomato-ai-platform/main/deploy/setup.sh -o setup.sh && bash setup.sh
#
# It asks for the keys of the AI companies. What you paste is not shown, and it is stored in one
# file on this server (.env) that only you can read. Never put keys into a chat or on GitHub.
# Pasted a wrong key, or have a new one?   bash setup.sh keys   asks again and keeps the rest.

set -euo pipefail                # stop at the first problem instead of stumbling on
REPO=https://github.com/SuppaTessta/tomato-ai-platform
FOLDER=$HOME/tomato-ai-platform

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
secret() { openssl rand -hex 24; }

make_room() {                    # 2 GB of memory are just enough; swap is a safety cushion on the disk
  if [ ! -f /swapfile ]; then
    say "Adding 2 GB of swap"
    sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile >/dev/null && sudo swapon /swapfile
    echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
  fi
}

apt_get() {                      # a new server is often busy with its own updates, so wait for our turn
  sudo env DEBIAN_FRONTEND=noninteractive apt-get -q -o DPkg::Lock::Timeout=600 "$@" >/dev/null
}

install_docker() {
  if docker compose version >/dev/null 2>&1; then return; fi
  say "Installing Docker (about a minute)"
  local try
  for try in $(seq 30); do
    if apt_get update; then break; fi
    echo "The server is still busy with its own updates. Attempt $try of 30, please wait."
    sleep 10
  done
  apt_get install -y docker.io docker-compose-v2 docker-buildx git curl openssl
}

fit_packets() {
  # Google's network carries slightly smaller packets (1460 bytes) than Docker expects (1500). Then
  # calls from inside the containers can hang. So Docker gets the size that this server really uses.
  local card size
  card=$(ip route show default | awk '{print $5; exit}')
  size=$(cat "/sys/class/net/$card/mtu")
  if [ "$size" -ge 1500 ] || [ -e /etc/docker/daemon.json ]; then return; fi
  sudo mkdir -p /etc/docker
  printf '{"mtu": %s, "default-network-opts": {"bridge": {"com.docker.network.driver.mtu": "%s"}}}\n' "$size" "$size" |
    sudo tee /etc/docker/daemon.json >/dev/null
  sudo systemctl restart docker
}

fetch_code() {
  say "Fetching the newest code"
  if [ -d "$FOLDER/.git" ]; then git -C "$FOLDER" pull --ff-only; else git clone --quiet "$REPO" "$FOLDER"; fi
}

ask_key() {                      # ask_key NAME "Question"   -> writes NAME=... into .env
  local value
  read -rsp "$2 (or just press Enter): " value </dev/tty
  value=$(printf '%s' "$value" | tr -d '[:space:]')
  if [ -n "$value" ]; then
    set_value "$1" "$value"
    echo "got it, ${#value} characters"
  else
    echo "left as it was"
  fi
}

ask_keys() {
  say "The keys of the AI companies. What you paste stays invisible."
  ask_key ANTHROPIC_API_KEY "Anthropic key"
  ask_key GEMINI_API_KEY "Gemini key"
  ask_key OPENROUTER_API_KEY "OpenRouter key"
}

set_value() {                    # replaces the line NAME=... in .env, or adds it
  local rest
  rest=$(grep -v "^$1=" .env || true)
  printf '%s\n%s=%s\n' "$rest" "$1" "$2" > .env
}

make_settings() {
  if [ -f .env ]; then return; fi
  say "Making the settings file"
  (umask 077 && cp .env.example .env) # umask: only you may read it
  chmod 600 .env
  set_value POSTGRES_PASSWORD "$(secret)"
  set_value ADMIN_TOKEN "$(secret)"
  set_value VIEWER_TOKEN "look-$(openssl rand -hex 8)"
  set_value TESTER_TOKEN "try-$(openssl rand -hex 8)"
  set_value GUEST_LOGIN true
  local ip name
  ip=$(curl -fsS https://checkip.amazonaws.com | tr -d '[:space:]')
  # Two free services lead the name 1-2-3-4.sslip.io (or .nip.io) to the address 1.2.3.4. With a real
  # name, Caddy gets a free certificate, and the site has https. We take both names, because only so
  # many certificates per week are given out for each service, and now and then one is used up.
  name=${ip//./-}
  set_value SITE_ADDRESS "${SITE_ADDRESS:-$name.sslip.io, $name.nip.io}"
  ask_keys
}

# Somebody deleted our folder, and with it the settings, but the database is still there? Then it
# only knows the old password. We tell it the new one, and all data stays.
adopt_old_database() {
  say "There is a database from an earlier installation. Keeping it."
  sudo docker compose up -d --wait postgres
  printf "ALTER USER tomato PASSWORD '%s';" "$(grep '^POSTGRES_PASSWORD=' .env | cut -d= -f2)" |
    sudo docker compose exec -T postgres psql -q -U tomato
}

start() {
  say "Building and starting everything (three to five minutes the first time)"
  sudo docker compose up -d --build --remove-orphans
  sudo docker image prune -f >/dev/null
}

# We ask on the server itself, because not every cloud lets a server call its own public address.
# That is enough: the certificate is only given out after somebody has reached us from outside.
wait_until_ready() {
  local site
  say "Waiting for the site (it has to fetch its https certificate first)"
  for _ in $(seq 60); do
    for site in $(grep '^SITE_ADDRESS=' .env | cut -d= -f2 | tr ',' ' '); do
      if curl -fsS -m 10 --resolve "$site:443:127.0.0.1" -o /dev/null "https://$site/healthz" 2>/dev/null; then
        SITE=$site
        say "It is online: https://$site"
        echo "Your admin key (keep it private) is shown by:  grep ADMIN_TOKEN $FOLDER/.env"
        return
      fi
    done
    sleep 5
  done
  say "The site does not answer. Does the server's firewall allow HTTP and HTTPS (ports 80 and 443)?"
  echo "If they are, these lines may say more:"
  sudo docker compose ps
  sudo docker compose logs --tail 15 caddy control
  exit 1
}

main() {
  make_room
  install_docker
  fit_packets
  fetch_code
  cd "$FOLDER"
  if [ ! -f .env ]; then
    make_settings
    if sudo docker volume inspect tomato-ai-platform_pgdata >/dev/null 2>&1; then adopt_old_database; fi
  elif [ "${1:-}" = keys ]; then
    ask_keys
  fi
  start
  wait_until_ready
  say "Asking every model one small question"
  sudo docker compose run --rm -T gateway python -m tomato.tools.check
  say "A tour through everything, through the front door"
  sudo docker run --rm --network host --add-host "$SITE:127.0.0.1" tomato-ai-platform \
    python -m tomato.tools.tour "https://$SITE" || true
}

# Everything is inside functions, so a half-downloaded file does nothing at all.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then main "$@"; fi
