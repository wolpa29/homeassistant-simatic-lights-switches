#!/usr/bin/env bash
# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

# No network, HA instance, devices or credentials are passed into these tests.
set -euo pipefail
repo=$(cd -- "$(dirname -- "$0")/.." && pwd)
components=${COMPONENTS:-"$repo/custom_components"}
modules=${MODULES:-"$repo/.test-modules"}
image=${HA_IMAGE:-ghcr.io/home-assistant/home-assistant:2026.12.2}
test -d "$modules/python_snap7-3.9.1.dist-info" || {
  echo "Set MODULES to the directory containing python-snap7 3.9.1." >&2
  exit 2
}
if (( $# == 0 )); then
  set -- test_position.py test_transport.py test_loopback.py test_cover.py test_ha.py test_target_ha.py test_scan_ha.py test_external_ha.py test_bad_address_ha.py test_language_ha.py test_light_ha.py test_areas_ha.py
fi
for test_file in "$@"; do
  [[ "$test_file" =~ ^test_[a-z_]+\.py$ && -f "$repo/tests/$test_file" ]] || exit 2
  echo "== $test_file =="
  docker run --rm --pull=never --network none --user "$(id -u):$(id -g)" \
    --cap-drop=ALL --security-opt=no-new-privileges \
    --tmpfs /config:rw,nosuid,nodev,mode=1777 --tmpfs /tmp:rw,nosuid,nodev \
    --mount "type=bind,source=$components,destination=/src/custom_components,readonly" \
    --mount "type=bind,source=$modules,destination=/opt/modules,readonly" \
    --mount "type=bind,source=$repo/tests,destination=/tests,readonly" \
    -e PYTHONPATH=/opt/modules:/src -e PYTHONDONTWRITEBYTECODE=1 -e HOME=/tmp \
    --entrypoint python3 "$image" -u "/tests/$test_file"
done
