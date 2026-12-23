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

start() {
  say "Building and starting everything (three to five minutes the first time)"
  sudo docker compose up -d --build --remove-orphans
  sudo docker image prune -f >/dev/null
}

wait_until_ready() {
  local site
  say "Waiting for the site (it has to fetch its https certificate first)"
  for _ in $(seq 60); do
    for site in $(grep '^SITE_ADDRESS=' .env | cut -d= -f2 | tr ',' ' '); do
      if curl -fsS -m 10 -o /dev/null "https://$site/healthz" 2>/dev/null; then
        say "It is online: https://$site"
        echo "Your admin key (keep it private) is shown by:  grep ADMIN_TOKEN $FOLDER/.env"
        return
      fi
    done
    sleep 5
  done
  say "The site does not answer. Are ports 80 and 443 open in the server's firewall (on AWS: the security group)?"
  echo "If they are, these lines may say more:"
  sudo docker compose ps
  sudo docker compose logs --tail 15 caddy control
  exit 1
}

main() {
  make_room
  install_docker
  fetch_code
  cd "$FOLDER"
  if [ -f .env ] && [ "${1:-}" = keys ]; then ask_keys; else make_settings; fi
  start
  wait_until_ready
  say "Asking every model one small question"
  sudo docker compose run --rm -T gateway python -m tomato.tools.check
  say "A tour through everything, seen from outside"
  sudo docker compose run --rm -T gateway python -m tomato.tools.tour || true
}

# Everything is inside functions, so a half-downloaded file does nothing at all.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then main "$@"; fi
