#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
json=managed_components/espressif__cjson/cJSON
if [[ ! -f "$json/cJSON.c" ]]; then
    echo 'Run idf.py reconfigure to install the firmware dependencies first.' >&2
    exit 1
fi
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
# Include station.c unchanged. Empty SDK include paths let a single host shim
# supply the minimal single-threaded environment, without altering driver headers.
mkdir "$tmp/freertos"
python3 tools/pairing_header.py "$tmp/pairing_formats.h"
touch "$tmp"/freertos/{FreeRTOS,queue,semphr}.h "$tmp"/esp_{err,random,heap_caps,timer,app_desc,log}.h "$tmp/nvs_flash.h"
flags=()
if [[ "${SANITIZE:-0}" == 1 ]]; then
    flags+=(-g -fsanitize=address,undefined -fno-sanitize-recover=all -fno-omit-frame-pointer -no-pie)
fi
cc -std=c11 -O1 -Wall -Wextra -Werror -Wno-unused-parameter "${flags[@]}" \
    -ffunction-sections -fdata-sections -I"$tmp" -Imain -I"$json" \
    tests/controller/test.c main/weigh.c main/protocol.c main/net_policy.c \
    "$json/cJSON.c" -Wl,--gc-sections -lm -lcrypto -o "$tmp/controller"
"$tmp/controller"
