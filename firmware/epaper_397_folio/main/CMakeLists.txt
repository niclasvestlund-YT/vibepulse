idf_component_register(SRCS "main.c" "saved.c" "motion.c" "folio_wifi.c" INCLUDE_DIRS "."
  REQUIRES nvs_flash epaper driver esp_timer esp_wifi esp_http_client esp_netif esp_event
  EMBED_FILES "p0.raw" "p1.raw" "p2.raw" "p3.raw" "codex_saved.raw" "motion.raw")
