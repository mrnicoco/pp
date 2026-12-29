#!/bin/bash
# Creates or updates the podcast. Its files are on an Always Free Oracle Cloud
# account, and its server is there too, or at Akamai Cloud (see akamai.sh).
# Run it in Oracle's Cloud Shell. See setup/README.md.

set -euo pipefail
shopt -s inherit_errexit

usage() {
  cat <<'TEXT'
Usage: setup/oracle.sh [option]

  (no option)          Create the podcast, or update it to the current code
  --check              Only create the two storage buckets and test them
  --akamai             Same as no option, but with the server at Akamai Cloud ($5 a
                       month). Only needed the first time
  --keep-trying        Same as no option, but if Oracle has no free server available,
                       try every 5 minutes
  --new-password       Also choose a new password, and sign everyone out
  --rebuild-server     Install the server again from nothing. Episodes are kept
  --server-log         Show the server's startup messages, to find a problem
  --delete-everything  Delete the podcast, its episodes and its server

To use your own domain name:  PODCAST_DOMAIN=podcast.example.com setup/oracle.sh
TEXT
}

here=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
name=podcast # of everything this script creates
public_bucket=podcast-public
private_bucket=podcast-private
free_shapes=(VM.Standard.A1.Flex VM.Standard.E2.1.Micro) # the only two that are always free
export OCI_CLI_SUPPRESS_FILE_PERMISSIONS_WARNING=True

umask 077
work=$(mktemp -d)
test_link="" test_objects=() resumable=""
# shellcheck source=setup/akamai.sh
source "$here/setup/akamai.sh"

# ---------------------------------------------------------------- messages

step() { printf '\n== %s\n' "$*"; }
note() { printf '   %s\n' "$*"; }
die() {
  printf '\nSTOPPED: %s\n' "$1" >&2
  shift
  if (($#)); then printf '%s\n' "$@" >&2; fi
  exit 1
}

finish() {
  local status=$?
  set +e
  clean_test_files
  rm -rf "$work"
  if ((status)) && [[ -n $resumable ]]; then
    printf '\nNothing is lost: you can run the script again, and it continues where it stopped.\n' >&2
  fi
  exit "$status"
}

# ---------------------------------------------------------------- Oracle commands

oracle_error() {
  # The useful lines of the command's error report.
  local lines
  lines=$(grep -E '"(code|message|status)":' "$work/error" | sed 's/^ */  /' || true)
  if [[ -z $lines ]]; then lines=$(tail -n 5 "$work/error"); fi
  printf '%s\n' "$lines"
}

try_cloud() { oci "$@" 2>"$work/error"; }
said() { grep -Eiq "$1" "$work/error"; }

# Oracle takes a while to know new things everywhere, and until then can answer
# "not found" at any moment, even just after it answered normally.
settled() {
  local attempt
  for attempt in {1..30}; do
    if try_cloud "$@"; then return; fi
    said 'NotAuthorizedOrNotFound|BucketNotFound|InsufficientServicePermissions|does not exist|not found' || return 1
    if ((attempt == 1)); then note "Waiting for Oracle to finish a previous step..." >&2; fi
    sleep 10
  done
  return 1
}

cloud() {
  settled "$@" || die "Oracle refused a request (oci $1 $2 ${3:-})." "$(oracle_error)"
}

first_id() { jq -r '[.data[]? | select((."lifecycle-state" // "") | test("TERMINAT|DELET") | not)][0].id // empty'; }

# ---------------------------------------------------------------- where things are

connect() {
  local tool
  for tool in oci jq curl openssl python3; do
    command -v "$tool" >/dev/null || die "The '$tool' command is missing. Run this script in Oracle's Cloud Shell."
  done
  python3 -c 'import hashlib; hashlib.scrypt' 2>/dev/null ||
    die "This version of Python is too old." "In Cloud Shell, run 'csruntimectl python list', then choose the newest."
  step "Connecting to your Oracle account"
  tenancy=$(cloud iam availability-domain list | jq -r '.data[0]."compartment-id"')
  # Free servers and storage only exist in the home region.
  region=$(cloud iam region-subscription list | jq -r '.data[] | select(."is-home-region") | ."region-name"')
  [[ -n $tenancy && -n $region ]] || die "Your account's home region couldn't be found."
  export OCI_CLI_REGION=$region
  namespace=$(cloud os ns get | jq -r .data)
  storage=https://objectstorage.$region.oraclecloud.com
  public_url=$storage/n/$namespace/b/$public_bucket/o
  note "Home region: $region"
}

find_compartment() {
  compartment=$(cloud iam compartment list --compartment-id "$tenancy" --name "$name" --lifecycle-state ACTIVE --all | first_id)
}

make_compartment() {
  step "Folder for everything ('$name' compartment)"
  find_compartment
  if [[ -n $compartment ]]; then
    note "Already there."
    return
  fi
  compartment=$(cloud iam compartment create --compartment-id "$tenancy" --name "$name" \
    --description "Podcast: storage and server" | jq -r .data.id)
  note "Created."
}

# ---------------------------------------------------------------- storage

make_bucket() {
  local bucket=$1 access=$2 found owner current attempt created=""
  # Oracle can create a bucket, yet answer "not found" or "already exists" for
  # a moment, above all in a new compartment. So look again after each answer.
  for attempt in {1..30}; do
    if found=$(try_cloud os bucket get -ns "$namespace" -bn "$bucket"); then
      owner=$(jq -r '.data."compartment-id"' <<<"$found")
      [[ $owner == "$compartment" ]] ||
        die "A bucket named '$bucket' already exists elsewhere in your account." "Rename or delete it, then run this again."
      current=$(jq -r '.data."public-access-type"' <<<"$found")
      if [[ $current != "$access" ]]; then
        cloud os bucket update -ns "$namespace" -bn "$bucket" --public-access-type "$access" >/dev/null
      fi
      note "$bucket: ${created:-already there}."
      return
    fi
    said 'BucketNotFound|NotAuthorizedOrNotFound|"status": 404' || die "The storage couldn't be read." "$(oracle_error)"
    if try_cloud os bucket create -ns "$namespace" --name "$bucket" --compartment-id "$compartment" \
      --public-access-type "$access" --storage-tier Standard >/dev/null; then
      created=created
      continue
    fi
    said 'BucketAlreadyExists|NotAuthorizedOrNotFound|InsufficientServicePermissions|"status": 404' || break
    if ((attempt == 1)); then note "Waiting for Oracle to finish the previous step..."; fi
    sleep 10
  done
  die "Oracle refused to create the bucket '$bucket'." "$(oracle_error)"
}

make_buckets() {
  step "Storage"
  # Anyone can download a file they know the address of, but not list the files.
  make_bucket "$public_bucket" ObjectReadWithoutList
  make_bucket "$private_bucket" NoPublicAccess
}

put_object() {
  local bucket=$1 key=$2 file=$3 type=$4
  shift 4
  cloud os object put -ns "$namespace" -bn "$bucket" --name "$key" --file "$file" --content-type "$type" \
    --force --no-multipart "$@" >/dev/null
}

server_files() {
  # Checksums of the files the server fetches: {"server/app.tar.gz": "...", ...}
  cloud os object list -ns "$namespace" -bn "$private_bucket" --prefix server/ --fields name,md5 --all |
    jq -s '[.[].data[]? | {(.name): .md5}] | add // {}'
}

# ---------------------------------------------------------------- streaming check

clean_test_files() {
  local item
  if [[ -n $test_link ]]; then
    try_cloud os preauth-request delete -ns "$namespace" -bn "$private_bucket" --par-id "$test_link" --force >/dev/null || true
    test_link=""
  fi
  for item in ${test_objects[@]+"${test_objects[@]}"}; do
    try_cloud os object delete -ns "$namespace" -bn "${item%%:*}" --object-name "${item#*:}" --force >/dev/null || true
  done
  test_objects=()
}

# Runs curl and keeps the status in $http and the headers in $work/headers.
request() {
  : >"$work/headers"
  http=$(curl -sS -m 60 -o "$work/body" -D "$work/headers" -w '%{http_code}' "$@" 2>"$work/curl-error") || true
}
header() { tr -d '\r' <"$work/headers" | awk -v n="$1" 'BEGIN {FS=": *"} tolower($1) == n {sub(/^[^:]*: */, ""); v=$0} END {print v}'; }

check() {
  local label=$1 detail=$2
  shift 2
  if "$@"; then
    printf 'PASS  %s (%s)\n' "$label" "$detail"
  else
    printf 'FAIL  %s (%s)\n' "$label" "$detail"
    problems=$((problems + 1))
  fi >>"$work/report"
}

same_bytes() { cmp -s "$work/body" <(tail -c +1001 "$work/test" | head -c 1000); }
allows() { [[ ,${1// /}, == *",$2,"* || $1 == "*" ]]; }

check_streaming() {
  step "Testing the storage (streaming and uploads)"
  local key=streaming-check.m4a origin=https://example.com size=200000 link expires url upload=uploads/streaming-check.wav
  local allowed methods headers type range
  problems=0
  : >"$work/report"
  head -c "$size" /dev/urandom >"$work/test"

  test_objects+=("$public_bucket:$key")
  put_object "$public_bucket" "$key" "$work/test" audio/x-m4a
  for _ in {1..6}; do # A new bucket can take a moment to become public.
    request -I "$public_url/$key"
    if [[ $http == 200 ]]; then break; fi
    sleep 5
  done
  if [[ $http == 000 ]]; then
    die "Cloud Shell can't reach Oracle's storage." "$(cat "$work/curl-error")"
  fi
  type=$(header content-type)
  check "Public file" "status $http, type $type" test "$http $type" = "200 audio/x-m4a"
  check "File size" "content-length: $(header content-length)" test "$(header content-length)" = "$size"
  check "Streaming is announced" "accept-ranges: $(header accept-ranges)" test "$(header accept-ranges)" = bytes

  request -H 'Range: bytes=1000-1999' "$public_url/$key"
  range=$(header content-range)
  check "Part of a file" "status $http, content-range: $range" test "$http $range" = "206 bytes 1000-1999/$size"
  check "The part is the right one" "1000 bytes" same_bytes

  request "$public_url"
  check "Strangers can't list the files" "status $http" test "$http" -ge 400

  expires=$(python3 -c 'import datetime as d; print((d.datetime.now(d.timezone.utc) + d.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))')
  test_objects+=("$private_bucket:$upload")
  link=$(cloud os preauth-request create -ns "$namespace" -bn "$private_bucket" --name streaming-check \
    --access-type ObjectWrite --object-name "$upload" --time-expires "$expires")
  test_link=$(jq -r .data.id <<<"$link")
  url=$storage$(jq -r '.data."access-uri"' <<<"$link")

  # What a browser asks before the upload page may send a file.
  request -X OPTIONS -H "Origin: $origin" -H 'Access-Control-Request-Method: PUT' \
    -H 'Access-Control-Request-Headers: content-type' "$url"
  allowed=$(header access-control-allow-origin)
  methods=$(header access-control-allow-methods)
  headers=$(header access-control-allow-headers | tr '[:upper:]' '[:lower:]')
  check "Browser question before an upload" "status $http" test "${http:0:1}" = 2
  check "Any website may ask" "allow-origin: $allowed" allows "$allowed" "$origin"
  check "Uploading is allowed" "allow-methods: $methods" allows "$methods" PUT
  check "The file type may be sent" "allow-headers: $headers" allows "$headers" content-type

  request -X PUT -H "Origin: $origin" -H 'Content-Type: audio/wav' -T "$work/test" "$url"
  allowed=$(header access-control-allow-origin)
  check "Upload from a browser" "status $http, allow-origin: $allowed" allows "$allowed" "$origin"
  check "Upload accepted" "status $http" test "$http" = 200

  request "$storage/n/$namespace/b/$private_bucket/o/${upload//\//%2F}"
  check "Private files stay private" "status $http" test "$http" -ge 400

  clean_test_files
  printf '\n----- Result: copy from here -----\n'
  printf 'Storage test in %s, %s\n' "$region" "$(date -u +%Y-%m-%dT%H:%MZ)"
  cat "$work/report"
  if ((problems)); then printf 'RESULT: %s problem(s)\n' "$problems"; else printf 'RESULT: everything works\n'; fi
  printf -- '----- to here -----\n'
  if ((problems)); then
    die "The storage doesn't behave as the podcast needs." "Paste the result above to Claude. No server was created by this run."
  fi
}

# ---------------------------------------------------------------- permissions

make_permissions() {
  step "Permissions (the server can only use these two buckets)"
  local rule group who statements policy current
  if [[ $host == akamai ]]; then
    make_oracle_user
    who="group $oracle_user"
  else
    who="dynamic-group $name-server"
    rule="instance.compartment.id = '$compartment'"
    group=$(cloud iam dynamic-group list --compartment-id "$tenancy" --name "$name-server" --all)
    if [[ -z $(first_id <<<"$group") ]]; then
      cloud iam dynamic-group create --compartment-id "$tenancy" --name "$name-server" \
        --description "The podcast server" --matching-rule "$rule" >/dev/null
    elif [[ $(jq -r '.data[0]."matching-rule"' <<<"$group") != "$rule" ]]; then
      cloud iam dynamic-group update --dynamic-group-id "$(first_id <<<"$group")" --matching-rule "$rule" --force >/dev/null
    fi
  fi

  # In order: read the buckets' details, manage their files, create temporary
  # links (private bucket only), and let Oracle delete old files by itself.
  statements=$(jq -n --arg who "Allow $who to manage" --arg where "in compartment id $compartment" \
    --arg public "$public_bucket" --arg private "$private_bucket" --arg region "$region" '
    def can(p): "any {" + (p | map("request.permission = \u0027\(.)\u0027") | join(", ")) + "}";
    "any {target.bucket.name = \u0027\($public)\u0027, target.bucket.name = \u0027\($private)\u0027}" as $both |
    [
      "\($who) buckets \($where) where all {\($both), \(can(["BUCKET_INSPECT", "BUCKET_READ"]))}",
      "\($who) objects \($where) where all {\($both), \(can(["OBJECT_INSPECT", "OBJECT_READ", "OBJECT_CREATE", "OBJECT_OVERWRITE", "OBJECT_DELETE"]))}",
      "\($who) buckets \($where) where all {target.bucket.name = \u0027\($private)\u0027, request.permission = \u0027PAR_MANAGE\u0027}",
      "Allow service objectstorage-\($region) to manage object-family \($where) where \(can(["BUCKET_INSPECT", "BUCKET_READ", "OBJECT_INSPECT", "OBJECT_UPDATE_TIER", "OBJECT_DELETE", "OBJECT_VERSION_DELETE"]))"
    ]')
  policy=$(cloud iam policy list --compartment-id "$tenancy" --name "$name" --all)
  if [[ -z $(first_id <<<"$policy") ]]; then
    cloud iam policy create --compartment-id "$tenancy" --name "$name" \
      --description "What the podcast server may do" --statements "$statements" >/dev/null
  else
    current=$(jq -c '.data[0].statements' <<<"$policy")
    if [[ $current != "$(jq -c . <<<"$statements")" ]]; then
      cloud iam policy update --policy-id "$(first_id <<<"$policy")" --statements "$statements" --version-date "" \
        --force >/dev/null
    fi
  fi

  cloud os object-lifecycle-policy put -ns "$namespace" -bn "$private_bucket" --force --items '[
    {"name": "delete-old-uploads", "action": "DELETE", "isEnabled": true, "target": "objects",
     "timeAmount": 7, "timeUnit": "DAYS", "objectNameFilter": {"inclusionPrefixes": ["uploads/"]}},
    {"name": "delete-used-codes", "action": "DELETE", "isEnabled": true, "target": "objects",
     "timeAmount": 100, "timeUnit": "DAYS", "objectNameFilter": {"inclusionPrefixes": ["used/"]}}
  ]' >/dev/null
  note "Ready."
}

# ---------------------------------------------------------------- settings and app

ask_password() {
  local again
  while true; do
    printf '\nChoose the password for publishing episodes (at least 12 characters).\n'
    printf 'Nothing shows while you type.\n'
    IFS= read -rsp 'Password: ' password || die "No password was given."
    echo
    if ((${#password} < 12)); then
      note "That's shorter than 12 characters."
      continue
    fi
    IFS= read -rsp 'Same password again: ' again || die "No password was given."
    echo
    if [[ $password == "$again" ]]; then return; fi
    note "The two passwords are different."
  done
}

read_settings() {
  password="" old_address=""
  local found
  found=$(server_files)
  if [[ $(jq 'has("server/settings.env")' <<<"$found") == true ]]; then
    cloud os object get -ns "$namespace" -bn "$private_bucket" --name server/settings.env --file "$work/old.env" >/dev/null
    old_address=$(sed -n 's/^ADDRESS=//p' "$work/old.env")
  fi
  read_host "$found"
  if [[ ! -e $work/old.env || $mode == --new-password ]]; then ask_password; fi
}

# The password arrives through a pipe, so it never appears in a list of
# running programs. The app's own function turns it into a hash.
write_settings='
import secrets, sys, types
root, old, new, *public = sys.argv[1:]
storage = types.ModuleType("app.storage")  # the real one needs packages that Cloud Shell may not have
storage.AlreadyExists = Exception
sys.path.insert(0, root)
import app
sys.modules["app.storage"] = storage
from app.auth import hash_password
password = sys.stdin.buffer.read().decode()
settings = dict(item.split("=", 1) for item in public)
if password:
    settings["SIGNING_KEY"] = secrets.token_urlsafe(48)
    settings["PASSWORD_HASH"] = hash_password(password)
else:
    with open(old) as lines:
        kept = dict(line.rstrip("\n").split("=", 1) for line in lines if "=" in line)
    for key in ("SIGNING_KEY", "PASSWORD_HASH"):
        settings[key] = kept[key]
with open(new, "w") as out:
    out.writelines(f"{key}={value}\n" for key, value in settings.items())
'

# The same code always gives the same file, so that running the script again
# without changes doesn't restart the app. show.json is only there for that:
# changing it must restart the app, which then rebuilds the feed.
pack_app='
import gzip, pathlib, sys, tarfile
root, target = pathlib.Path(sys.argv[1]), sys.argv[2]
files = [p for p in (root / "app").rglob("*") if p.is_file() and "__pycache__" not in p.parts]
def plain(item):
    item.mtime = item.uid = item.gid = 0
    item.uname = item.gname = ""
    item.mode = 0o644
    return item
with open(target, "wb") as raw, gzip.GzipFile("", "wb", fileobj=raw, mtime=0) as packed:
    with tarfile.open(fileobj=packed, mode="w") as archive:
        for path in sorted(files + [root / "requirements.txt", root / "show.json"]):
            archive.add(str(path), str(path.relative_to(root)), filter=plain)
'

checksum() { python3 -c 'import base64, hashlib, sys; print(base64.b64encode(hashlib.md5(open(sys.argv[1], "rb").read()).digest()).decode())' "$1"; }

check_files() {
  local file
  for file in app/server.py requirements.txt show.json setup/server.yaml; do
    [[ -s $here/$file ]] || die "$file is missing from the project."
  done
  [[ -s $here/setup/cover.jpg ]] || die "setup/cover.jpg is missing." "It is the podcast's cover: a square JPG of 1400 to 3000 pixels."
  jq -e '.title and .max_storage_gb' "$here/show.json" >/dev/null 2>&1 || die "show.json isn't valid."
}

upload_show() {
  step "Podcast details and cover"
  put_object "$private_bucket" show.json "$here/show.json" application/json
  put_object "$public_bucket" cover.jpg "$here/setup/cover.jpg" image/jpeg --cache-control max-age=300
  note "Uploaded."
}

upload_app() {
  step "App and settings"
  python3 -B -c "$pack_app" "$here" "$work/app.tar.gz"
  printf '%s' "$password" | python3 -B -c "$write_settings" "$here" "$work/old.env" "$work/settings.env" \
    "NAMESPACE=$namespace" "REGION=$region" "PUBLIC_BUCKET=$public_bucket" "PRIVATE_BUCKET=$private_bucket" "ADDRESS=$address"
  password=""
  put_object "$private_bucket" server/settings.env "$work/settings.env" text/plain
  put_object "$private_bucket" server/app.tar.gz "$work/app.tar.gz" application/gzip
  note "Uploaded to the private bucket."
}

# ---------------------------------------------------------------- network

find_network() { # kind
  local in_vcn=()
  if [[ $1 != vcn ]]; then in_vcn=(--vcn-id "$vcn"); fi
  cloud network "$1" list --compartment-id "$compartment" --display-name "$name" ${in_vcn[@]+"${in_vcn[@]}"} --all | first_id
}

make_network_part() { # kind, options to create it
  local kind=$1 id
  shift
  id=$(find_network "$kind")
  if [[ -z $id ]]; then
    id=$(cloud network "$kind" create --compartment-id "$compartment" --display-name "$name" "$@" \
      --wait-for-state AVAILABLE | jq -r .data.id)
  fi
  printf '%s' "$id"
}

make_network() {
  step "Network (only web traffic can enter)"
  local gateway routes firewall
  vcn=$(make_network_part vcn --cidr-block 10.0.0.0/16)
  gateway=$(make_network_part internet-gateway --vcn-id "$vcn" --is-enabled true)
  routes=$(make_network_part route-table --vcn-id "$vcn" --route-rules \
    "[{\"destination\": \"0.0.0.0/0\", \"destinationType\": \"CIDR_BLOCK\", \"networkEntityId\": \"$gateway\"}]")
  # Protocol 6 is TCP and 17 is UDP, which newer browsers use for HTTPS.
  firewall=$(make_network_part security-list --vcn-id "$vcn" \
    --egress-security-rules '[{"destination": "0.0.0.0/0", "protocol": "all"}]' \
    --ingress-security-rules '[
      {"source": "0.0.0.0/0", "protocol": "6", "tcpOptions": {"destinationPortRange": {"min": 80, "max": 80}}},
      {"source": "0.0.0.0/0", "protocol": "6", "tcpOptions": {"destinationPortRange": {"min": 443, "max": 443}}},
      {"source": "0.0.0.0/0", "protocol": "17", "udpOptions": {"destinationPortRange": {"min": 443, "max": 443}}}
    ]')
  subnet=$(make_network_part subnet --vcn-id "$vcn" --cidr-block 10.0.0.0/24 --route-table-id "$routes" \
    --security-list-ids "[\"$firewall\"]")
  note "Ready."
}

# ---------------------------------------------------------------- server

find_server() {
  cloud compute instance list --compartment-id "$compartment" --display-name "$name" --all >"$work/server.json"
  server=$(first_id <"$work/server.json")
}

server_state() { cloud compute instance get --instance-id "$server" | jq -r '.data."lifecycle-state"'; }

wait_running() {
  local state
  for _ in {1..90}; do
    state=$(server_state)
    case $state in
      RUNNING) return ;;
      STOPPED)
        note "It was stopped. Starting it..."
        cloud compute instance action --instance-id "$server" --action START >/dev/null
        ;;
      TERMINATING | TERMINATED) die "Oracle removed the server while it was starting." "Run the script again to create another one." ;;
    esac
    sleep 10
  done
  die "The server is still '$state' after 15 minutes." "Wait a little, then run the script again."
}

launch() { # shape: tries each availability domain
  local shape=$1 zone image size=()
  # Never anything that could cost money, even if this script is changed by mistake.
  case $shape in
    VM.Standard.A1.Flex) size=(--shape-config '{"ocpus": 1, "memoryInGBs": 6}') ;;
    VM.Standard.E2.1.Micro) ;;
    *) die "$shape isn't free." ;;
  esac
  image=$(cloud compute image list --compartment-id "$tenancy" --operating-system "Canonical Ubuntu" \
    --operating-system-version 24.04 --shape "$shape" --lifecycle-state AVAILABLE \
    --sort-by TIMECREATED --sort-order DESC --all | first_id) || exit 1
  if [[ -z $image ]]; then
    note "$shape: no Ubuntu 24.04 image is offered for it."
    return 1
  fi
  for zone in "${zones[@]}"; do
    note "Trying $shape in $zone..."
    if settled --no-retry compute instance launch --compartment-id "$compartment" --availability-domain "$zone" \
      --display-name "$name" --shape "$shape" ${size[@]+"${size[@]}"} --image-id "$image" --subnet-id "$subnet" \
      --assign-public-ip false --user-data-file "$work/server.yaml" \
      --instance-options '{"areLegacyImdsEndpointsDisabled": true}' \
      --freeform-tags "{\"setup\": \"$setup_version\"}" >"$work/launched.json"; then
      server=$(jq -r .data.id "$work/launched.json")
      return
    fi
    said 'out of (host )?capacity|LimitExceeded|QuotaExceeded|TooManyRequests|shape' ||
      die "Oracle refused to create the server." "$(oracle_error)"
    note "Not available: $(grep -m1 '"message":' "$work/error" | sed 's/^ *"message": *//; s/,$//' || true)"
  done
  return 1
}

# Writes the new server's setup file. An Oracle server needs no key.
write_server_setup() { # user, fingerprint, key file
  local key=""
  if [[ -n ${3-} ]]; then key=$(base64 -w0 "$3"); fi
  sed -e "s|@REGION@|$region|g" -e "s|@NAMESPACE@|$namespace|g" -e "s|@PRIVATE_BUCKET@|$private_bucket|g" \
    -e "s|@TENANCY@|$tenancy|g" -e "s|@USER@|${1-}|g" -e "s|@FINGERPRINT@|${2-}|g" \
    -e "s|@KEY@|$key|g" "$here/setup/server.yaml" >"$work/server.yaml"
}

template_version() { python3 -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest()[:12])' "$here/setup/server.yaml"; }

note_old_setup() {
  note "Its base setup (setup/server.yaml) has changed since it was created."
  note "To apply that too, run: setup/oracle.sh --rebuild-server"
}

forget_status() {
  # The report in the bucket describes the previous server.
  try_cloud os object delete -ns "$namespace" -bn "$private_bucket" --object-name server/status.json --force >/dev/null || true
}

make_server() {
  step "Server"
  local shape list found
  write_server_setup
  find_server
  setup_version=$(template_version)
  new_server=""
  if [[ -n $server ]]; then
    note "Already there."
    if [[ $(jq -r --arg id "$server" '.data[] | select(.id == $id) | ."freeform-tags".setup // ""' "$work/server.json") != "$setup_version" ]]; then
      note_old_setup
    fi
  else
    list=$(cloud iam availability-domain list --compartment-id "$tenancy" | jq -r '.data[].name')
    mapfile -t zones <<<"$list"
    for shape in "${free_shapes[@]}"; do
      if launch "$shape"; then break; fi
    done
    if [[ -z $server && $mode == --keep-trying ]]; then
      note "Trying again every 5 minutes. Keep this window open, or press Ctrl+C to stop."
      while [[ -z $server ]]; do
        sleep 300
        for shape in "${free_shapes[@]}"; do
          if launch "$shape" >/dev/null; then break; fi
        done
        if [[ -z $server ]]; then note "$(date -u +%H:%M) UTC: still no free server."; fi
      done
    fi
    if [[ -z $server ]]; then
      die "Oracle has no free server available right now." \
        "This is common, and nothing is wrong with your account. Everything else is ready." \
        "Run the script again in a few hours, or let it keep trying: setup/oracle.sh --keep-trying" \
        "Or use a small server at Akamai Cloud, for \$5 a month: setup/oracle.sh --akamai"
    fi
    note "Created: $shape. Waiting for it to start..."
    forget_status
  fi
  found=$(server_files)
  if [[ $(jq 'has("server/status.json")' <<<"$found") == false ]]; then new_server=yes; fi
  wait_running
  note "Running."
}

vnic_field() {
  cloud compute instance list-vnics --compartment-id "$compartment" --instance-id "$server" | jq -r --arg f "$1" '.data[0] // {} | .[$f] // empty'
}

make_address() {
  step "Internet address"
  local vnic private reserved
  ip=$(vnic_field public-ip)
  if [[ -z $ip ]]; then
    vnic=$(vnic_field id)
    [[ -n $vnic ]] || die "The server has no network connection yet." "Run the script again in a minute."
    private=$(cloud network private-ip list --vnic-id "$vnic" --all | jq -r '[.data[] | select(."is-primary")][0].id // empty')
    # A reserved address stays the same when the server is replaced.
    reserved=$(cloud network public-ip list --compartment-id "$compartment" --scope REGION --lifetime RESERVED --all |
      jq -r --arg n "$name" '[.data[]? | select(."display-name" == $n)][0].id // empty')
    if [[ -n $reserved ]]; then
      cloud network public-ip update --public-ip-id "$reserved" --private-ip-id "$private" --force >/dev/null
    elif ! settled network public-ip create --compartment-id "$compartment" --lifetime RESERVED \
      --display-name "$name" --private-ip-id "$private" >/dev/null; then
      said 'LimitExceeded|QuotaExceeded' || die "Oracle refused to create the internet address." "$(oracle_error)"
      note "Your account can't reserve an address, so this one will change if the server is replaced."
      cloud network public-ip create --compartment-id "$compartment" --lifetime EPHEMERAL \
        --display-name "$name" --private-ip-id "$private" >/dev/null
    fi
    for _ in {1..30}; do
      ip=$(vnic_field public-ip)
      if [[ -n $ip ]]; then break; fi
      sleep 5
    done
    [[ -n $ip ]] || die "The internet address isn't connected to the server yet." "Run the script again in a minute."
  fi

  choose_address
}

choose_address() {
  local domain site
  # An own domain is remembered. PODCAST_DOMAIN= (empty) goes back to the free name.
  domain=${PODCAST_DOMAIN-}
  if [[ -z ${PODCAST_DOMAIN+set} && -n $old_address && $old_address != *.sslip.io ]]; then
    domain=${old_address#https://}
  fi
  site=${domain:-${ip//./-}.sslip.io}
  address=https://$site
  note "$address (server $ip)"
  if [[ -n $domain ]]; then
    note "At your domain's provider, $domain needs an 'A' record with the value $ip."
  fi
}

check_domain() {
  local domain=${PODCAST_DOMAIN-}
  [[ -z $domain || $domain =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$ ]] ||
    die "PODCAST_DOMAIN must be a name such as podcast.example.com, in lower case and without https://."
}

# ---------------------------------------------------------------- waiting for the result

wait_for_app() {
  step "Waiting for the server to run this version"
  if [[ -n $new_server ]]; then
    note "A new server usually needs 10 to 20 minutes. Oracle can take up to an hour to give it access."
  else
    note "The server looks for a new version every 5 minutes."
  fi
  local app settings state="" polls=60
  if [[ -n $new_server ]]; then polls=225; fi # 20 seconds each: 20 or 75 minutes
  app=$(checksum "$work/app.tar.gz")
  settings=$(checksum "$work/settings.env")
  while ((polls--)); do
    if try_cloud os object get -ns "$namespace" -bn "$private_bucket" --name server/status.json --file "$work/status.json" >/dev/null; then
      state=$(jq -r --arg a "$app" --arg s "$settings" 'select(.app == $a and .settings == $s) | .state' "$work/status.json")
    fi
    if [[ $state == running ]]; then
      echo
      note "It is running."
      return
    fi
    # A new server keeps trying, because its permissions may still be on their way.
    if [[ $state == failed && -z $new_server ]]; then
      echo
      jq -r .detail "$work/status.json" >&2
      die "The new version doesn't work on the server, so the previous one was kept, if there was one." \
        "The server tries again every hour, in case the problem was temporary." "Paste the messages above to Claude."
    fi
    printf '.'
    sleep 20
  done
  echo
  if [[ $state == failed ]]; then jq -r .detail "$work/status.json" >&2; fi
  die "The server hasn't reported back yet." \
    "Run the script again in 30 minutes. If it still doesn't work, run 'setup/oracle.sh --server-log'" \
    "and paste the end of what it shows to Claude."
}

wait_for_page() {
  step "Opening $address/studio"
  local polls=30
  while ((polls--)); do
    request "$address/studio"
    if [[ $http == 200 ]]; then
      note "It answers."
      return
    fi
    printf '.'
    sleep 10
  done
  echo
  note "The app is running, but this Cloud Shell couldn't open the page: $(tail -n 1 "$work/curl-error")"
  note "Open $address/studio in your own browser."
  note "If it works there, all is well: Cloud Shell just isn't connected to the internet."
  note "If not, wait 10 minutes for its HTTPS certificate. With your own domain, check its 'A' record too."
  page_unsure=yes
}

show_addresses() {
  step "$([[ -n $page_unsure ]] && echo "Finished, but check the upload page yourself" || echo "Your podcast is ready")"
  cat <<TEXT

Podcast feed (for Apple Podcasts):
  $public_url/feed.xml

Upload page:
  $address/studio

Connector address (for Claude):
  $address/mcp
TEXT
  if [[ -n $old_address && $old_address != "$address" ]]; then
    printf '\nThe address has changed. In Claude, remove the old connector and add this one.\n'
  elif [[ $mode == --new-password ]]; then
    printf '\nEveryone was signed out. Reconnect the connector in Claude with the new password.\n'
  fi
}

# ---------------------------------------------------------------- other options

need_compartment() {
  find_compartment
  [[ -n $compartment ]] || die "There is no podcast in this account yet." "To create it, run: setup/oracle.sh"
}

remove_server() {
  find_server
  if [[ -z $server ]]; then return; fi
  note "Deleting the server. This takes a few minutes..."
  cloud compute instance terminate --instance-id "$server" --preserve-boot-volume false --force >/dev/null
  local state
  for _ in {1..60}; do
    state=$(server_state)
    if [[ $state == TERMINATED ]]; then return; fi
    sleep 10
  done
  die "The server is still being deleted." "Run the same command again in a few minutes."
}

replace_server() {
  step "Replacing the server"
  find_server
  if [[ -z $server ]]; then return; fi
  note "Episodes stay online. But if Oracle has no free server left right now, you"
  note "can't publish until you get one, which can take hours or days."
  local answer
  read -rp '   To continue, type: yes > ' answer || true
  [[ $answer == yes ]] || die "The server was not replaced."
  remove_server
}

show_server_log() {
  need_compartment
  read_host "$(server_files)"
  if [[ $host == akamai ]]; then
    show_akamai_log
    return
  fi
  find_server
  [[ -n $server ]] || die "There is no server."
  step "Server messages"
  local history
  history=$(cloud compute console-history capture --instance-id "$server" --wait-for-state SUCCEEDED | jq -r .data.id)
  cloud compute console-history get-content --instance-console-history-id "$history" --file "$work/console" --length 1000000
  tail -n 120 "$work/console"
}

delete_everything() {
  need_compartment
  printf '\nThis deletes the server, every episode, the feed and all settings. It can'\''t be undone.\n'
  local answer kind id option bucket
  read -rp 'To continue, type: delete everything > ' answer || true
  [[ $answer == "delete everything" ]] || die "Nothing was deleted."

  try_cloud os bucket get -ns "$namespace" -bn "$private_bucket" >/dev/null && read_host "$(server_files)"
  if [[ ${host-} == akamai ]]; then
    ask_token
    step "Server at Akamai"
    delete_akamai_server
  fi

  step "Server and network"
  remove_server
  id=$(cloud network public-ip list --compartment-id "$compartment" --scope REGION --lifetime RESERVED --all |
    jq -r --arg n "$name" '[.data[]? | select(."display-name" == $n)][0].id // empty')
  if [[ -n $id ]]; then cloud network public-ip delete --public-ip-id "$id" --force; fi
  vcn=$(find_network vcn)
  if [[ -n $vcn ]]; then
    for kind in subnet security-list route-table internet-gateway vcn; do
      id=$(find_network "$kind")
      case $kind in
        route-table) option=--rt-id ;;
        internet-gateway) option=--ig-id ;;
        *) option=--$kind-id ;;
      esac
      if [[ -n $id ]]; then cloud network "$kind" delete "$option" "$id" --force --wait-for-state TERMINATED >/dev/null; fi
    done
  fi

  step "Storage"
  for bucket in "$public_bucket" "$private_bucket"; do
    if ! id=$(try_cloud os bucket get -ns "$namespace" -bn "$bucket" | jq -r '.data."compartment-id"'); then
      said 'BucketNotFound|NotAuthorizedOrNotFound|"status": 404' || die "The storage couldn't be read." "$(oracle_error)"
    elif [[ $id == "$compartment" ]]; then
      cloud os bucket delete -ns "$namespace" -bn "$bucket" --empty --force >/dev/null
    fi
  done

  step "Permissions"
  id=$(cloud iam policy list --compartment-id "$tenancy" --name "$name" --all | first_id)
  if [[ -n $id ]]; then cloud iam policy delete --policy-id "$id" --force; fi
  id=$(cloud iam dynamic-group list --compartment-id "$tenancy" --name "$name-server" --all | first_id)
  if [[ -n $id ]]; then cloud iam dynamic-group delete --dynamic-group-id "$id" --force; fi
  delete_oracle_user
  cloud iam compartment delete --compartment-id "$compartment" --force >/dev/null
  note "Everything is deleted. Oracle removes the empty '$name' compartment within a few hours."
}

# ---------------------------------------------------------------- main

main() {
  trap finish EXIT
  mode=${1-}
  page_unsure=""
  case $mode in
    "" | --check | --akamai | --keep-trying | --new-password | --rebuild-server | --server-log | --delete-everything) ;;
    -h | --help)
      usage
      return
      ;;
    *)
      usage >&2
      exit 2
      ;;
  esac
  (($# < 2)) || die "Use one option at a time."
  if [[ $mode != --check && $mode != --server-log && $mode != --delete-everything ]]; then
    check_files
    check_domain
  fi
  connect
  case $mode in
    --server-log)
      show_server_log
      return
      ;;
    --delete-everything)
      delete_everything
      return
      ;;
  esac

  resumable=yes
  make_compartment
  make_buckets
  check_streaming
  if [[ $mode == --check ]]; then return; fi
  read_settings
  if [[ $host == akamai ]]; then prepare_akamai; fi
  make_permissions
  upload_show
  if [[ $host == akamai ]]; then
    make_akamai_server
    choose_address
  else
    make_network
    if [[ $mode == --rebuild-server ]]; then replace_server; fi
    make_server
    make_address
  fi
  upload_app
  wait_for_app
  wait_for_page
  show_addresses
}

main "$@"
