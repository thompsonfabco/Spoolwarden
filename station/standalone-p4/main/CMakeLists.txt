idf_component_register(SRC_DIRS "."
    INCLUDE_DIRS "."
    PRIV_REQUIRES esp_timer nvs_flash esp_http_client esp_event esp_netif
        esp_wifi esp_lcd esp_driver_i2c esp_driver_gpio esp_driver_i2s
        esp_driver_jpeg esp_hal_usb esp_hw_support esp_system esp_psram
        app_update esp_partition mbedtls usb usb_host_uvc usb_host_hid
        esp_app_format spi_flash)
# The server owns the v2 hash domains. Reconfigure on protocol edits.
if(NOT CMAKE_BUILD_EARLY_EXPANSION)
    set(generator "${CMAKE_CURRENT_LIST_DIR}/../tools/pairing_header.py")
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS
        "${generator}" "${CMAKE_CURRENT_LIST_DIR}/../../../server/spoolwarden/station_requests.py")
    execute_process(COMMAND "${PYTHON}" "${generator}" "${CMAKE_CURRENT_BINARY_DIR}/pairing_formats.h"
        COMMAND_ERROR_IS_FATAL ANY)
    target_include_directories(${COMPONENT_LIB} PRIVATE "${CMAKE_CURRENT_BINARY_DIR}")
endif()
