idf_component_register(SRCS "main.c" "saved.c" "motion.c" INCLUDE_DIRS "."
  REQUIRES nvs_flash epaper driver esp_timer
  EMBED_FILES "p0.raw" "p1.raw" "p2.raw" "p3.raw" "codex_saved.raw" "motion.raw")
