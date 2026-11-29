#include "folio_wifi.h"
#include <stdio.h>
#include <string.h>
#include "esp_event.h"
#include "esp_http_client.h"
#include "esp_netif.h"
#include "esp_rom_crc.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "lwip/inet.h"
#include "nvs.h"

static wifi_pair_t settings;
static TaskHandle_t worker;
static EventGroupHandle_t events;
static QueueHandle_t snapshots;
enum { ONLINE = 1, FAILED = 2 };

static bool valid_pair(const wifi_pair_t *p) {
    struct in_addr ip;
    size_t ssid = strnlen(p->ssid, sizeof(p->ssid));
    size_t password = strnlen(p->password, sizeof(p->password));
    if (!ssid || ssid > 32 || password < 8 || password > 63 ||
        !memchr(p->host, 0, sizeof(p->host)) || inet_pton(AF_INET, p->host, &ip) != 1) return false;
    uint32_t a = ntohl(ip.s_addr);
    return (a >> 24) == 10 || (a >> 20) == 0xac1 || (a >> 16) == 0xc0a8;
}

bool folio_pair(const wifi_pair_t *p) {
    nvs_handle_t h;
    if (!valid_pair(p) || nvs_open("folio_wifi", NVS_READWRITE, &h) != ESP_OK) return false;
    bool ok = nvs_set_blob(h, "pair", p, sizeof(*p)) == ESP_OK && nvs_commit(h) == ESP_OK;
    nvs_close(h);
    return ok;
}

static void event(void *arg, esp_event_base_t base, int32_t id, void *data) {
    xEventGroupSetBits(events, base == IP_EVENT ? ONLINE : FAILED);
}

static bool fetch(wifi_snapshot_t *result) {
    char url[64];
    snprintf(url, sizeof(url), "http://%s:8738/folio/v2", settings.host);
    esp_http_client_config_t cfg = {.url=url, .timeout_ms=5000, .disable_auto_redirect=true};
    esp_http_client_handle_t client = esp_http_client_init(&cfg);
    if (!client) return false;
    bool ok = esp_http_client_open(client, 0) == ESP_OK &&
        esp_http_client_fetch_headers(client) == sizeof(*result) &&
        esp_http_client_get_status_code(client) == 200 &&
        esp_http_client_read_response(client, (char *)result, sizeof(*result)) == sizeof(*result) &&
        memcmp(result->magic, "FOL2", 4) == 0 && result->now > 0 &&
        esp_rom_crc32_le(0, (uint8_t *)result, sizeof(*result)-4) == result->crc;
    esp_http_client_cleanup(client);
    return ok;
}

static void sync_task(void *unused) {
    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    if (esp_netif_init() != ESP_OK || esp_event_loop_create_default() != ESP_OK ||
        !esp_netif_create_default_wifi_sta() || esp_wifi_init(&init) != ESP_OK ||
        esp_wifi_set_storage(WIFI_STORAGE_RAM) != ESP_OK ||
        esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, event, NULL) != ESP_OK ||
        esp_event_handler_register(WIFI_EVENT, WIFI_EVENT_STA_DISCONNECTED, event, NULL) != ESP_OK)
        goto unavailable;
    wifi_config_t station = {0};
    memcpy(station.sta.ssid, settings.ssid, strlen(settings.ssid));
    memcpy(station.sta.password, settings.password, strlen(settings.password));
    station.sta.threshold.authmode = WIFI_AUTH_WPA2_PSK;
    if (esp_wifi_set_mode(WIFI_MODE_STA) != ESP_OK ||
        esp_wifi_set_config(WIFI_IF_STA, &station) != ESP_OK) goto unavailable;
    for (;;) {
        wifi_snapshot_t result = {0};
        bool ok = false;
        xEventGroupClearBits(events, ONLINE | FAILED);
        if (esp_wifi_start() == ESP_OK) {
            if (esp_wifi_connect() == ESP_OK &&
                (xEventGroupWaitBits(events, ONLINE | FAILED, pdTRUE, pdFALSE,
                                     pdMS_TO_TICKS(15000)) & ONLINE)) ok = fetch(&result);
            esp_wifi_stop();
        }
        if (!ok) memset(&result, 0, sizeof(result));
        xQueueOverwrite(snapshots, &result);
        ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(300000));
    }
unavailable:
    for (;;) {
        wifi_snapshot_t failed = {0};
        xQueueOverwrite(snapshots, &failed);
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
    }
}

void folio_wifi_start(void) {
    nvs_handle_t h;
    size_t len = sizeof(settings);
    if (nvs_open("folio_wifi", NVS_READONLY, &h) != ESP_OK) return;
    esp_err_t err = nvs_get_blob(h, "pair", &settings, &len);
    nvs_close(h);
    if (err != ESP_OK || len != sizeof(settings) || !valid_pair(&settings)) return;
    snapshots = xQueueCreate(1, sizeof(wifi_snapshot_t));
    events = xEventGroupCreate();
    if (events && snapshots) xTaskCreate(sync_task, "folio_sync", 6144, NULL, 2, &worker);
}

bool folio_wifi_now(void) {
    if (!worker) return false;
    xTaskNotifyGive(worker);
    return true;
}
unsigned folio_wifi_stack_free(void) {
    return worker ? uxTaskGetStackHighWaterMark(worker) : 0;
}
bool folio_unpair(void) {
    nvs_handle_t h;
    esp_err_t err = nvs_open("folio_wifi", NVS_READWRITE, &h);
    if (err != ESP_OK) return false;
    err = nvs_erase_key(h, "pair");
    bool ok = (err == ESP_OK || err == ESP_ERR_NVS_NOT_FOUND) && nvs_commit(h) == ESP_OK;
    nvs_close(h);
    return ok;
}
bool folio_wifi_receive(wifi_snapshot_t *out) {
    return snapshots && xQueueReceive(snapshots, out, 0) == pdTRUE;
}
