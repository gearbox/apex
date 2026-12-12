#!/usr/bin/env bash
set -euo pipefail
API=${API:-http://localhost:8000}
: "${EMAIL:?set EMAIL}" "${PASS:?set PASS}"
H=(-H 'X-Product-Id: synthara' -H 'Content-Type: application/json')

call() {  # METHOD PATH [JSON] -> body on stdout, status on stderr, exit on non-2xx
  local out code
  out=$(curl -s -w $'\n%{http_code}' -X "$1" "$API$2" "${H[@]}" ${3:+-d "$3"})
  code=${out##*$'\n'}; out=${out%$'\n'*}
  echo "$1 $2 -> $code" >&2
  [[ $code == 2* ]] || { echo "$out" >&2; exit 1; }
  printf '%s' "$out"
}

TOKEN=$(call POST /v1/auth/login "{\"email\":\"$EMAIL\",\"password\":\"$PASS\"}" | jq -r .access_token)
H+=(-H "Authorization: Bearer $TOKEN")

ARTIST=$(call POST /v1/studio/artists '{"name":"Hollow Pythoness","persona":"Spike test persona: a singer who lives by the sea.","style_tags":["industrial breakbeat","cello"],"global_avoid":["synth pads"]}' | jq -r .id)
PROJECT=$(call POST /v1/library/projects '{"name":"Whales and stars (spike)"}' | jq -r .id)
call PUT "/v1/studio/projects/$PROJECT" "{\"release_kind\":\"album\",\"artist_id\":\"$ARTIST\",\"concept\":\"Spike test album\"}" | jq -c '{name,release_kind,artist_id}'
for t in "My Dying Whale" "Starfall"; do
  call POST "/v1/studio/projects/$PROJECT/tracks" "{\"title\":\"$t\"}" | jq -c '{position,title}'
done
