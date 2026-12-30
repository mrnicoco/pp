#!/usr/bin/env bash
# Renders the theme and the effects from their Offscreen projects into music/ and sfx/.
# Usage: studio/sounds.sh <path of the offscreen program>
#
# To build that program: git clone --depth 1 https://github.com/mrnicoco/offscreen
#   cmake -S offscreen/engine -B build -DCMAKE_BUILD_TYPE=Release && cmake --build build -j2 --target offscreen
set -euo pipefail
ENGINE="$(realpath "$1")"
cd "$(dirname "$0")"
TEMP="$(mktemp -d)"
trap 'rm -rf "$TEMP"' EXIT
for project in theme sons; do "$ENGINE" render "offscreen/$project.json" "$TEMP/$project.wav"; done

part() { # project start seconds file
  local fade
  fade="$(awk "BEGIN { print $3 - 0.08 }")"
  ffmpeg -v error -y -ss "$2" -t "$3" -i "$TEMP/$1.wav" -af "afade=t=out:st=$fade:d=0.08" -c:a libvorbis -q:a 9 "$4.ogg"
}
mkdir -p music sfx
part theme 0 21.5 music/generique
part theme 22 6.8 music/virgule
part theme 30 32 music/energie
part theme 64 32 music/mystere
part theme 98 22.5 music/final
part sons 0 2 sfx/passage
part sons 8 4.2 sfx/montee
part sons 16 5 sfx/impact
part sons 24 1 sfx/clic
part sons 32 2.8 sfx/donnees
part sons 40 6 sfx/horloge
part sons 48 14.5 sfx/espace
part sons 64 14 sfx/machine
part sons 80 13.8 sfx/vent
part sons 96 5 sfx/radio
part sons 104 4 sfx/coeur
part sons 112 3 sfx/idee
