#!/bin/bash
# Local hardware test only. No application launch or network access.
set -eu
cd "$(dirname "$0")"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
flags=(-Wall -Werror -fobjc-arc -mmacosx-version-min=14.2
       -framework Foundation -framework AudioToolbox -framework CoreAudio)
clang "${flags[@]}" -dynamiclib omniav_queue_fixture.m -o "$work/fixture.dylib"
clang "${flags[@]}" probe_omniav_route.m "$work/fixture.dylib" -o "$work/route"

if [[ "${1:-}" == --webrtc ]]; then
  cd ..
  .venv/bin/python -m scripts.probe_omniav_webrtc "$work/route"
  exit
fi

run_probe() {
  /usr/bin/sandbox-exec -p '(version 1)(allow default)(deny network*)' "$work/route" "$@"
}

if [[ "${1:-}" == --startup-bindings ]]; then
  run_probe --startup-bindings
  exit
fi

test_control_unbound_input() {
  status=0
  run_probe --control >"$work/control" 2>&1 || status=$?
  cat "$work/control"
  test "$status" -eq 5
  grep -qx 'control: unbound queue matches BlackHole=0' "$work/control"
}

test_control_unbound_input
run_probe

test_control_unregistered_recorder() {
  run_probe --no-register
}

test_control_unregistered_recorder
run_probe --session
if [[ "${1:-}" == --tone ]]; then run_probe --tone; fi
if [[ "${1:-}" == --duplex ]]; then run_probe --duplex; fi
