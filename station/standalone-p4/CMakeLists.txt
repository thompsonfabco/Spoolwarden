cmake_minimum_required(VERSION 3.22)
set(IDF_TARGET esp32p4)
set(PROJECT_VER "0.1.0-dev")
if(NOT DEFINED ENV{ESP_USB_PATH})
    message(FATAL_ERROR "Set ESP_USB_PATH to the pinned esp-usb checkout (see README)")
endif()
set(EXTRA_COMPONENT_DIRS
    "$ENV{ESP_USB_PATH}/host/usb"
    "$ENV{ESP_USB_PATH}/host/class/hid/usb_host_hid"
    "$ENV{ESP_USB_PATH}/host/class/uvc/usb_host_uvc")
if(NOT SDKCONFIG_DEFAULTS)
    set(SDKCONFIG_DEFAULTS sdkconfig.defaults sdkconfig.radio)
endif()
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(spoolwarden_cp5)
