idf_component_register(SRC_DIRS "."
    INCLUDE_DIRS "."
    PRIV_REQUIRES esp_timer nvs_flash esp_http_client esp_event esp_netif
        esp_wifi esp_lcd esp_driver_i2c esp_driver_gpio esp_driver_i2s
        esp_driver_jpeg esp_hal_usb esp_hw_support esp_system esp_psram
        app_update esp_partition mbedtls usb usb_host_uvc usb_host_hid
        esp_app_format spi_flash)
