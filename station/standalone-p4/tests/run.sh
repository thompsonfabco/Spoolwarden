#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p build-host
python3 tools/pairing_header.py build-host/pairing_formats.h
json=managed_components/espressif__cjson/cJSON
lv=managed_components/lvgl__lvgl
opts=(-std=gnu11 -Wall -Wextra -Werror -Imain -Ibuild-host "-I$json")
if [[ "${SANITIZE:-0}" == 1 ]]; then
    opts+=(-g -fsanitize=address,undefined -fno-sanitize-recover=all -fno-omit-frame-pointer -no-pie)
fi
compile_run() {
    local out=build-host/$1
    shift
    cc "${opts[@]}" "$@" -o "$out"
    "$out"
}
compile_run core tests/test_core.c main/protocol.c main/weigh.c "$json"/cJSON.c -lm
compile_run usb tests/test_usb.c main/usb_policy.c
compile_run network tests/net_test.c main/net_policy.c -lcrypto
python3 tests/test_update.py
bash tests/controller.sh
bash tests/render.sh
for profile in standard usb-bench; do
    flags=()
    if [[ "$profile" == usb-bench ]]; then flags+=(-DCONFIG_WS_USB_BENCH=1); fi
    compile_run "screen-$profile" -DLV_KCONFIG_IGNORE -DLV_CONF_INCLUDE_SIMPLE -Itests/render "-I$lv" \
        "${flags[@]}" tests/screen.c main/net_policy.c main/weigh.c build-render/lib/liblvgl.a -lm -lcrypto
done
