# shellcheck shell=bash
# shellcheck disable=SC2034,SC2154 # shared with oracle.sh, which loads this file
#
# The podcast's server at Akamai Cloud (formerly Linode). The files stay in
# Oracle's storage, where the server signs in as a user that can do nothing
# else. The token for Akamai is asked for when it's needed, and never saved.

akamai_type=g6-nanode-1 # the smallest one: 1 GB of memory, $5 a month
akamai_image=linode/ubuntu24.04
akamai_regions=(fr-par nl-ams eu-central it-mil) # in order of preference
akamai_firewall=podcast-web
akamai_record=server/akamai.json # in the private bucket: {"id", "ip", "setup"}
oracle_user=podcast-publisher    # also the name of its group
token="" host=oracle

# Runs a request and keeps the status in $http and the answer in $work/body.
akamai() { # method, path, more curl options
  local method=$1 path=$2 try
  shift 2
  for try in 1 2 3; do
    request -X "$method" -H @<(printf 'Authorization: Bearer %s\n' "$token") -H 'Content-Type: application/json' \
      "$@" "https://api.linode.com/v4/$path"
    # Repeating anything else could do it twice.
    if [[ $method != GET || ! $http =~ ^(000|429|5..)$ ]]; then break; fi
    sleep $((try * 5))
  done
  [[ $http == 200 ]]
}

akamai_error() {
  if [[ $http == 000 ]]; then
    tail -n 1 "$work/curl-error"
  else
    echo "  status $http"
    jq -r '.errors[]? | "  \(.reason)\(if .field then " (\(.field))" else "" end)"' "$work/body" 2>/dev/null || true
  fi
}

akamai_refused() { die "Akamai refused to $1." "$(akamai_error)" "${@:2}"; }

# ---------------------------------------------------------------- which server

read_host() { # the list of files that server_files returns
  host=oracle akamai_id="" ip="" akamai_setup=""
  if [[ $(jq --arg f "$akamai_record" 'has($f)' <<<"$1") == true ]]; then
    cloud os object get -ns "$namespace" -bn "$private_bucket" --name "$akamai_record" --file "$work/record" >/dev/null
    host=akamai
    akamai_id=$(jq -r .id "$work/record")
    ip=$(jq -r .ip "$work/record")
    akamai_setup=$(jq -r .setup "$work/record")
  elif [[ $mode == --akamai ]]; then
    find_server
    [[ -z $server ]] || die "The podcast already has a free server at Oracle, so it doesn't need one at Akamai."
    host=akamai
  fi
}

save_record() {
  jq -n --arg id "$akamai_id" --arg ip "$ip" --arg setup "$akamai_setup" '$ARGS.named' >"$work/record"
  put_object "$private_bucket" "$akamai_record" "$work/record" application/json
}

ask_token() {
  if [[ -n $token ]]; then return; fi
  cat <<'TEXT'

Akamai needs a token to let this script manage the server. To create one:
  1. Open https://cloud.linode.com/profile/tokens
  2. Choose "Create a Personal Access Token", with the shortest expiry.
  3. Choose "No Access" for everything, then "Read/Write" for Linodes and Firewalls.
Paste it here, and nowhere else. Nothing shows while you paste, and it isn't saved.
TEXT
  while true; do
    IFS= read -rsp 'Token: ' token || die "No token was given."
    echo
    token=${token//[[:space:]]/}
    if [[ ! $token =~ ^[A-Za-z0-9._-]+$ ]]; then
      note "That isn't a token."
      continue
    fi
    if akamai GET linode/instances && akamai GET networking/firewalls; then return; fi
    [[ $http == 401 || $http == 403 ]] || akamai_refused "answer"
    note "Akamai doesn't accept this token, or it lacks the rights in step 3."
  done
}

# Asks everything at the start, so that the rest can run alone.
prepare_akamai() {
  local answer
  if [[ -n $akamai_id && $mode != --rebuild-server ]]; then return; fi
  step "Server at Akamai"
  if [[ -n $akamai_id ]]; then
    note "The server is erased and installed again. Episodes and the address are kept."
  else
    note "This creates a server that costs \$5 a month, before tax. Akamai takes it from your"
    note "credit first. When the credit is used up or expires, Akamai charges your payment method."
    note "See the credit and its end date: https://cloud.linode.com/account/billing"
  fi
  read -rp '   To continue, type: yes > ' answer || true
  [[ $answer == yes ]] || die "Nothing was changed at Akamai."
  ask_token
}

# ---------------------------------------------------------------- the server's Oracle user

find_oracle_user() {
  user_id=$(cloud iam user list --compartment-id "$tenancy" --name "$oracle_user" --all | first_id)
  group_id=$(cloud iam group list --compartment-id "$tenancy" --name "$oracle_user" --all | first_id)
}

make_oracle_user() {
  local email member
  find_oracle_user
  if [[ -z $group_id ]]; then
    group_id=$(cloud iam group create --compartment-id "$tenancy" --name "$oracle_user" \
      --description "The podcast server at Akamai" | jq -r .data.id)
  fi
  if [[ -z $user_id ]]; then
    if ! user_id=$(settled iam user create --compartment-id "$tenancy" --name "$oracle_user" \
      --description "The podcast server at Akamai" | jq -r .data.id); then
      said email || die "Oracle refused to create the server's user." "$(oracle_error)"
      note "Oracle wants an email address for the user that the server signs in as."
      note "Yours is fine. Oracle may send a message to it, which you can ignore."
      read -rp '   Email address: ' email || true
      [[ $email == *?@?*.?* ]] || die "That isn't an email address."
      user_id=$(cloud iam user create --compartment-id "$tenancy" --name "$oracle_user" \
        --description "The podcast server at Akamai" --email "$email" | jq -r .data.id)
    fi
  fi
  member=$(cloud iam user list-groups --compartment-id "$tenancy" --user-id "$user_id" --all |
    jq -r --arg g "$group_id" '[.data[]? | select(.id == $g)][0].id // empty')
  if [[ -z $member ]]; then
    cloud iam group add-user --user-id "$user_id" --group-id "$group_id" >/dev/null
  fi
}

delete_oracle_keys() { # except this one
  local fingerprint
  for fingerprint in $(cloud iam user api-key list --user-id "$user_id" --all | jq -r '.data[]?.fingerprint'); do
    if [[ $fingerprint != "${1-}" ]]; then
      cloud iam user api-key delete --user-id "$user_id" --fingerprint "$fingerprint" --force >/dev/null
    fi
  done
}

delete_oracle_user() {
  find_oracle_user
  if [[ -n $user_id ]]; then
    delete_oracle_keys
    if [[ -n $group_id ]]; then
      try_cloud iam group remove-user --compartment-id "$tenancy" --user-id "$user_id" --group-id "$group_id" --force >/dev/null || true
    fi
    cloud iam user delete --user-id "$user_id" --force >/dev/null
  fi
  if [[ -n $group_id ]]; then cloud iam group delete --group-id "$group_id" --force >/dev/null; fi
}

# ---------------------------------------------------------------- the server

make_akamai_firewall() {
  local rules='{
    "inbound_policy": "DROP", "outbound_policy": "ACCEPT", "outbound": [],
    "inbound": [
      {"action": "ACCEPT", "protocol": "TCP", "ports": "80, 443", "label": "web",
       "addresses": {"ipv4": ["0.0.0.0/0"], "ipv6": ["::/0"]}},
      {"action": "ACCEPT", "protocol": "UDP", "ports": "443", "label": "web-http3",
       "addresses": {"ipv4": ["0.0.0.0/0"], "ipv6": ["::/0"]}}
    ]}'
  find_akamai_firewall
  if [[ -n $firewall_id ]]; then
    akamai PUT "networking/firewalls/$firewall_id/rules" -d "$rules" || akamai_refused "update the firewall"
  else
    akamai POST networking/firewalls -d "{\"label\": \"$akamai_firewall\", \"rules\": $rules}" ||
      akamai_refused "create the firewall"
    firewall_id=$(jq -r .id "$work/body")
  fi
}

find_akamai_firewall() {
  akamai GET networking/firewalls -H "X-Filter: {\"label\": \"$akamai_firewall\"}" || akamai_refused "list the firewalls"
  firewall_id=$(jq -r '.data[0].id // empty' "$work/body")
}

# Writes what a new server and one that is installed again have in common. Its
# main password is thrown away, because nobody ever signs in to it.
write_akamai_setup() {
  openssl genrsa -out "$work/server.pem" 2048 2>/dev/null
  openssl rsa -in "$work/server.pem" -pubout -out "$work/server.pub" 2>/dev/null
  oracle_key=$(cloud iam user api-key upload --user-id "$user_id" --key-file "$work/server.pub" | jq -r .data.fingerprint)
  write_server_setup "$user_id" "$oracle_key" "$work/server.pem"
  # Akamai accepts at most 16 KB. The new server unpacks it by itself.
  gzip -9nc "$work/server.yaml" | base64 -w0 >"$work/server.packed"
  jq -n --arg image "$akamai_image" --rawfile setup "$work/server.packed" --arg pass "Aa1-$(openssl rand -hex 24)" \
    '{image: $image, root_pass: $pass, booted: true, metadata: {user_data: $setup}}' >"$work/setup.json"
}

# Older accounts use one kind of network connection, and newer ones another.
create_in() { # region
  local common
  common=$(jq -n --arg region "$1" --arg type "$akamai_type" --arg label "$name" '$ARGS.named')
  jq --argjson common "$common" --argjson firewall "$firewall_id" \
    '. + $common + {interface_generation: "legacy_config", firewall_id: $firewall}' "$work/setup.json" >"$work/create.json"
  if akamai POST linode/instances --data-binary "@$work/create.json"; then return; fi
  if [[ $http != 400 ]] || ! akamai_error | grep -qi interface; then return 1; fi
  jq --argjson common "$common" --argjson firewall "$firewall_id" '. + $common + {interface_generation: "linode",
    interfaces: [{firewall_id: $firewall, default_route: {ipv4: true, ipv6: true}, public: {}}]}' \
    "$work/setup.json" >"$work/create.json"
  akamai POST linode/instances --data-binary "@$work/create.json"
}

create_akamai_server() {
  local region_id
  for region_id in "${akamai_regions[@]}"; do
    note "Trying $region_id..."
    if create_in "$region_id"; then return; fi
    if [[ $http != 400 ]] || ! akamai_error | grep -Eqi 'region|capacity|available|plan'; then return 1; fi
    note "Not available there."
  done
  return 1
}

wait_akamai() {
  local state=""
  for _ in {1..60}; do
    if akamai GET "linode/instances/$akamai_id"; then state=$(jq -r .status "$work/body"); fi
    if [[ $state == running ]]; then return; fi
    sleep 10
  done
  die "The server is still '$state' after 10 minutes." "Look at it on https://cloud.linode.com/linodes/$akamai_id"
}

make_akamai_server() {
  step "Server at Akamai"
  local kept=""
  new_server=""
  if [[ -n $akamai_id && $mode != --rebuild-server ]]; then
    note "Already there."
    if [[ $akamai_setup != "$(template_version)" ]]; then note_old_setup; fi
    if [[ $(jq 'has("server/status.json")' <<<"$(server_files)") == false ]]; then new_server=yes; fi
    return
  fi

  if [[ -n $akamai_id ]]; then
    if akamai GET "linode/instances/$akamai_id"; then
      kept=yes
    elif [[ $http != 404 ]]; then
      akamai_refused "show the server"
    else
      note "The previous server no longer exists, so this creates another one."
    fi
  fi
  if [[ -z $kept ]]; then
    # A server that this script doesn't know, for example from an interrupted run.
    akamai GET linode/instances -H "X-Filter: {\"label\": \"$name\"}" || akamai_refused "list the servers"
    [[ $(jq '.data | length' "$work/body") == 0 ]] ||
      die "Your Akamai account already has another server named '$name'." \
        "If you don't need it, delete it on https://cloud.linode.com/linodes, then run this again."
  fi

  make_akamai_firewall
  write_akamai_setup
  if [[ -n $kept ]]; then
    akamai POST "linode/instances/$akamai_id/rebuild" --data-binary "@$work/setup.json"
  else
    create_akamai_server
  fi || {
    cloud iam user api-key delete --user-id "$user_id" --fingerprint "$oracle_key" --force >/dev/null
    akamai_refused "create the server"
  }
  akamai_id=$(jq -r .id "$work/body")
  ip=$(jq -r '.ipv4[0]' "$work/body")
  akamai_setup=$(template_version)
  if [[ $(jq -r '.backups.enabled // false' "$work/body") == true ]]; then
    note "Your account adds backups to every server, which costs extra. This one doesn't need them."
  fi
  save_record
  forget_status
  delete_oracle_keys "$oracle_key"
  new_server=yes
  note "Waiting for it to start..."
  wait_akamai
  note "Running. You can now delete the token: https://cloud.linode.com/profile/tokens"
}

show_akamai_log() {
  [[ -n $akamai_id ]] || die "There is no server."
  step "Server messages"
  note "Akamai shows them on its website:"
  note "  1. Open https://cloud.linode.com/linodes/$akamai_id"
  note "  2. Choose 'Launch LISH Console'."
  note "  3. Copy the last lines to Claude. You don't need to sign in to the server."
}

delete_akamai_server() {
  akamai DELETE "linode/instances/$akamai_id" || [[ $http == 404 ]] || akamai_refused "delete the server"
  find_akamai_firewall
  if [[ -n $firewall_id ]]; then
    akamai DELETE "networking/firewalls/$firewall_id" || akamai_refused "delete the firewall"
  fi
}
