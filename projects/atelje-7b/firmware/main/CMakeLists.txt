set(generated "${CMAKE_CURRENT_LIST_DIR}/generated")
set(art_bin "${generated}/art.bin")
set(art_s "${CMAKE_CURRENT_BINARY_DIR}/art.S")

if(NOT CMAKE_BUILD_EARLY_EXPANSION)
    if(NOT EXISTS "${art_bin}")
        message(FATAL_ERROR "Missing ${art_bin}. Run: python host/pack_usage.py (see docs/firmware.md)")
    endif()
    # The packed JPEG pages and photo-motion frames are linked in as one read-only symbol, `art`.
    file(WRITE "${art_s}" ".section .rodata.workroom,\"a\"\n.balign 16\n.global art\nart:\n.incbin \"${art_bin}\"\n")
endif()

idf_component_register(
    SRCS "workroom.c" "${art_s}"
    INCLUDE_DIRS "." "${generated}"
    REQUIRES esp32_p4_wifi6_touch_lcd_7b lvgl__lvgl esp_new_jpeg
             esp_driver_usb_serial_jtag nvs_flash esp_psram esp_timer)

if(NOT CMAKE_BUILD_EARLY_EXPANSION)
    set_source_files_properties("${art_s}" PROPERTIES OBJECT_DEPENDS "${art_bin}")
endif()
