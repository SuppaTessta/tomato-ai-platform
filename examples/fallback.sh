#!/bin/bash
# An AI company fails, and the customer still gets an answer.
#
#   bash examples/fallback.sh
#
# Another address:  TOMATO_URL=https://<live link> bash examples/fallback.sh
set -euo pipefail

SITE=${TOMATO_URL:-http://localhost}
KEY=$(curl -fsS -X POST "$SITE/api/eval/team" | cut -d '"' -f 4) # a small test team: {"api_key":"tmt_..."}

ask() { # asks our question and prints who answered. What stands behind "ask" are more options for curl
  curl -fsS -o /dev/null -D - "$SITE/v1/chat/completions" "$@" \
    -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
    -d '{"model": "auto", "messages": [{"role": "user", "content": "Say hello."}]}' |
    tr -d '\r' | awk 'tolower($1) ~ /^x-tomato-(provider|model|fallback):$/ { print "  " tolower($1), $2 }'
}

echo "Normally:"
who=$(ask)
echo "$who"

company=$(awk '/provider/ { print $2 }' <<< "$who")
echo "The same question, but $company doesn't answer:"
ask -H "X-Tomato-Chaos: fail-provider=$company"
