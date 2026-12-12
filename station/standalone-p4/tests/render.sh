#!/bin/sh
# Run after IDF reconfigure has populated managed_components. This script
# builds the desktop library only, with no platform or device dependencies.
set -eu
cd "$(dirname "$0")/.."
src=managed_components/lvgl__lvgl
build=build-render
if [ ! -r "$src/lvgl.h" ]; then
    echo "Missing LVGL. Run idf.py reconfigure first." >&2
    exit 1
fi

cc -std=c11 -x c -fsyntax-only -Itests/render -I"$src" \
    -DLV_KCONFIG_IGNORE -DLV_CONF_INCLUDE_SIMPLE - <<'CHECK'
#include "lvgl.h"
_Static_assert(LVGL_VERSION_MAJOR == 9 && LVGL_VERSION_MINOR == 3 && LVGL_VERSION_PATCH == 0, "Expected LVGL 9.3.0");
_Static_assert(LV_USE_STDLIB_MALLOC == LV_STDLIB_CLIB, "Use host malloc");
_Static_assert(LV_COLOR_FORMAT_NATIVE == LV_COLOR_FORMAT_RGB565, "Expected RGB565");
_Static_assert(LV_FONT_MONTSERRAT_18 && LV_FONT_MONTSERRAT_22 &&
               LV_FONT_MONTSERRAT_32 && LV_FONT_MONTSERRAT_48, "Missing station fonts");
CHECK

cmake -S "$src" -B "$build" -G Ninja \
    -DCMAKE_BUILD_TYPE=Release -DLV_BUILD_CONF_DIR="$PWD/tests/render" \
    -DCONFIG_LV_BUILD_DEMOS=OFF -DCONFIG_LV_BUILD_EXAMPLES=OFF \
    -DCONFIG_LV_USE_THORVG_INTERNAL=OFF -DBUILD_SHARED_LIBS=OFF
cmake --build "$build" --target lvgl --parallel 4
test -s "$build/lib/liblvgl.a"
