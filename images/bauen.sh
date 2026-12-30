#!/bin/sh
# Baut das Standard-Image der Werkbank, gedrosselt.
set -eu
cd "$(dirname "$0")"
nice -n 19 podman build --cpu-quota 200000 --cpu-period 100000 \
    -t localhost/werkbank-basis:f44 -f basis.Containerfile .
