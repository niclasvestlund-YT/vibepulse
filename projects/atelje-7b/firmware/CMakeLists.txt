# Ateljé firmware for the Waveshare ESP32-P4-WIFI6-Touch-LCD-7B. Build with ESP-IDF v5.5.5:
#   python host/pack_usage.py      (writes main/generated/: art.bin and headers)
#   idf.py set-target esp32p4 build
cmake_minimum_required(VERSION 3.16)
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(workroom)
