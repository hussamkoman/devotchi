#include "app.h"

#include "app_priv.h"
#include "app_tasks.h"
#include "battery.h"
#include "buttons.h"
#include "console.h"
#include "fb_seq.h"
#include "feedback.h"
#include "power.h"
#include "storage.h"
#include "ui.h"

#include "esp_app_desc.h"
#include "esp_check.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

#include <stdatomic.h>
#include <stdio.h>
#include <string.h>

static const char *TAG = "app";

#define POST_TIMEOUT_MS      10
#define SNAPSHOT_TIMEOUT_MS  100
#define TICK_PERIOD_US       1000000
#define SETTING_TIMEOUT_MS   500
/* APP_EV_SETTING_CHANGED: the setting id in the low byte, the request's sequence number above it. */
#define SETTING_ID_MASK      0xFFu
#define SETTING_SEQ_SHIFT    8
_Static_assert(STORAGE_SETTING_COUNT <= SETTING_ID_MASK + 1, "a setting id fits the low byte");

static QueueHandle_t s_queue;
static SemaphoreHandle_t s_snapshot_lock;
static esp_timer_handle_t s_tick_timer;
static esp_timer_handle_t s_btn_timer;
static SemaphoreHandle_t s_setting_applied;
/* The sequence number of the last setting change the app task applied; app_setting_changed numbers them. */
static atomic_uint s_setting_applied_seq;
/* Console task only. */
static uint32_t s_setting_seq;

typedef enum {
    REQUEST_FREE,
    REQUEST_PENDING,
    REQUEST_DONE,
    /** The console stopped waiting; the app task frees the slot when it completes the request. */
    REQUEST_ABANDONED,
} request_phase_t;

/* One request from the console task to the app task. s_request_phase is guarded by s_snapshot_lock. */
static app_request_t s_request;
static request_phase_t s_request_phase;
static SemaphoreHandle_t s_request_done;

/* Written by the app task under s_snapshot_lock; other tasks read it through app_get_snapshot(). */
static app_snapshot_t s_snapshot;

/* App task only. */
static btn_fsm_t s_btn;
static bool s_fb_playing;
static uint32_t s_fb_start_ms;

const char *app_state_name(app_state_t state)
{
    switch (state) {
    case APP_STATE_BOOT:
        return "boot";
    case APP_STATE_PROVISIONING:
        return "provisioning";
    case APP_STATE_WIFI_CONNECTING:
        return "wifi_connecting";
    case APP_STATE_WIFI_FAILED:
        return "wifi_failed";
    case APP_STATE_PAIRING:
        return "pairing";
    case APP_STATE_SERVER_CONNECTING:
        return "server_connecting";
    case APP_STATE_ONLINE:
        return "online";
    case APP_STATE_OFFLINE:
        return "offline";
    }
    return "";
}

const char *app_wifi_state_name(app_wifi_state_t state)
{
    switch (state) {
    case APP_WIFI_OFF:
        return "off";
    case APP_WIFI_INIT_FAILED:
        return "init_failed";
    case APP_WIFI_NO_CREDENTIALS:
        return "no_credentials";
    case APP_WIFI_PROVISIONING:
        return "provisioning";
    case APP_WIFI_CONNECTING:
        return "connecting";
    case APP_WIFI_FAILED:
        return "failed";
    case APP_WIFI_CONNECTED:
        return "connected";
    }
    return "";
}

const char *app_ws_state_name(app_ws_state_t state)
{
    switch (state) {
    case APP_WS_DOWN:
        return "down";
    case APP_WS_CONNECTING:
        return "connecting";
    case APP_WS_CONNECTED:
        return "connected";
    case APP_WS_REGISTERED:
        return "registered";
    }
    return "";
}

const char *app_ws_phase_name(app_ws_phase_t phase)
{
    switch (phase) {
    case APP_WS_PHASE_IDLE:
        return "idle";
    case APP_WS_PHASE_RUNNING:
        return "running";
    case APP_WS_PHASE_STOPPING:
        return "stopping";
    }
    return "";
}

const char *app_reset_reason(void)
{
    switch (esp_reset_reason()) {
    case ESP_RST_POWERON:
        return "poweron";
    case ESP_RST_SW:
        return "sw";
    case ESP_RST_PANIC:
        return "panic";
    case ESP_RST_INT_WDT:
    case ESP_RST_TASK_WDT:
    case ESP_RST_WDT:
        return "wdt";
    case ESP_RST_BROWNOUT:
        return "brownout";
    case ESP_RST_DEEPSLEEP:
        return "deepsleep";
    case ESP_RST_USB:
        return "usb";
    default:
        return "other";
    }
}

void app_get_device_id(char id[APP_DEVICE_ID_SIZE])
{
    uint8_t mac[6] = {0};
    esp_efuse_mac_get_default(mac);
    snprintf(id, APP_DEVICE_ID_SIZE, "dv-%02x%02x%02x", mac[3], mac[4], mac[5]);
}

uint32_t app_uptime_s(void)
{
    return (uint32_t)(esp_timer_get_time() / 1000000);
}

uint32_t app_now_ms(void)
{
    return (uint32_t)(esp_timer_get_time() / 1000);
}

bool app_post(const app_event_t *ev)
{
    if (xQueueSend(s_queue, ev, pdMS_TO_TICKS(POST_TIMEOUT_MS)) == pdTRUE) {
        return true;
    }
    if (xSemaphoreTake(s_snapshot_lock, pdMS_TO_TICKS(POST_TIMEOUT_MS)) == pdTRUE) {
        s_snapshot.events_dropped++;
        xSemaphoreGive(s_snapshot_lock);
    }
    return false;
}

bool app_post_from_isr(const app_event_t *ev)
{
    BaseType_t woken = pdFALSE;
    const bool ok = xQueueSendFromISR(s_queue, ev, &woken) == pdTRUE;
    portYIELD_FROM_ISR(woken);
    return ok;
}

void app_get_snapshot(app_snapshot_t *out)
{
    *out = (app_snapshot_t){0};
    if (xSemaphoreTake(s_snapshot_lock, pdMS_TO_TICKS(SNAPSHOT_TIMEOUT_MS)) == pdTRUE) {
        *out = s_snapshot;
        xSemaphoreGive(s_snapshot_lock);
    }
}

void app_show_screen(ui_screen_id_t id)
{
    if (ui_show_screen(id) != ESP_OK) {
        ESP_LOGE(TAG, "screen %s unavailable", ui_screen_name(id));
        return;
    }
    char evt[64];
    snprintf(evt, sizeof(evt), "{\"evt\":\"screen\",\"id\":\"%s\"}", ui_screen_name(id));
    console_evt(evt);
}

static bool snapshot_lock(void)
{
    return xSemaphoreTake(s_snapshot_lock, pdMS_TO_TICKS(SNAPSHOT_TIMEOUT_MS)) == pdTRUE;
}

void app_set_state(app_state_t state)
{
    if (!snapshot_lock()) {
        return;
    }
    const bool changed = s_snapshot.state != state;
    s_snapshot.state = state;
    xSemaphoreGive(s_snapshot_lock);
    if (changed) {
        ESP_LOGI(TAG, "state %s", app_state_name(state));
        char evt[64];
        snprintf(evt, sizeof(evt), "{\"evt\":\"app\",\"state\":\"%s\"}", app_state_name(state));
        console_evt(evt);
    }
}

void app_publish_link(const app_link_info_t *info)
{
    if (!snapshot_lock()) {
        return;
    }
    const bool changed = s_snapshot.link.wifi != info->wifi || s_snapshot.link.ws != info->ws ||
                         s_snapshot.link.ws_phase != info->ws_phase;
    s_snapshot.link = *info;
    xSemaphoreGive(s_snapshot_lock);
    if (changed) {
        char evt[112];
        snprintf(evt, sizeof(evt), "{\"evt\":\"link\",\"wifi\":\"%s\",\"ws\":\"%s\",\"wsPhase\":\"%s\"}",
                 app_wifi_state_name(info->wifi), app_ws_state_name(info->ws), app_ws_phase_name(info->ws_phase));
        console_evt(evt);
    }
}

app_request_rc_t app_request(app_request_kind_t kind, const char *text, const char *arg, uint32_t timeout_ms,
                             bool *ok, char message[APP_REQUEST_MESSAGE_SIZE])
{
    *ok = false;
    message[0] = '\0';
    if (!snapshot_lock()) {
        return APP_REQUEST_BUSY;
    }
    if (s_request_phase != REQUEST_FREE) {
        xSemaphoreGive(s_snapshot_lock);
        return APP_REQUEST_BUSY;
    }
    memset(&s_request, 0, sizeof(s_request));
    s_request.kind = kind;
    strlcpy(s_request.text, text != NULL ? text : "", sizeof(s_request.text));
    strlcpy(s_request.arg, arg != NULL ? arg : "", sizeof(s_request.arg));
    s_request_phase = REQUEST_PENDING;
    xSemaphoreTake(s_request_done, 0);
    xSemaphoreGive(s_snapshot_lock);

    const app_event_t ev = {.id = APP_EV_REQUEST};
    const bool posted = app_post(&ev);
    const bool done = posted && xSemaphoreTake(s_request_done, pdMS_TO_TICKS(timeout_ms)) == pdTRUE;

    app_request_rc_t rc = APP_REQUEST_TIMEOUT;
    /* The slot must be released or abandoned whatever happens, so this wait is retried. */
    while (!snapshot_lock()) {
    }
    if (done || s_request_phase == REQUEST_DONE) {
        *ok = s_request.ok;
        strlcpy(message, s_request.message, APP_REQUEST_MESSAGE_SIZE);
        s_request_phase = REQUEST_FREE;
        rc = APP_REQUEST_DONE;
    } else if (!posted) {
        s_request_phase = REQUEST_FREE;
        rc = APP_REQUEST_BUSY;
    } else {
        s_request_phase = REQUEST_ABANDONED;
    }
    /* Secrets (a WiFi passphrase) do not stay in the slot after the command. */
    if (s_request_phase == REQUEST_FREE) {
        memset(&s_request, 0, sizeof(s_request));
    }
    xSemaphoreGive(s_snapshot_lock);
    return rc;
}

app_request_t *app_request_current(void)
{
    app_request_t *req = NULL;
    if (snapshot_lock()) {
        if (s_request_phase == REQUEST_PENDING || s_request_phase == REQUEST_ABANDONED) {
            req = &s_request;
        }
        xSemaphoreGive(s_snapshot_lock);
    }
    return req;
}

void app_request_complete(bool ok, const char *message)
{
    if (!snapshot_lock()) {
        return;
    }
    if (s_request_phase == REQUEST_PENDING) {
        s_request.ok = ok;
        strlcpy(s_request.message, message != NULL ? message : "", sizeof(s_request.message));
        s_request_phase = REQUEST_DONE;
        xSemaphoreGive(s_request_done);
    } else if (s_request_phase == REQUEST_ABANDONED) {
        memset(&s_request, 0, sizeof(s_request));
        s_request_phase = REQUEST_FREE;
    }
    xSemaphoreGive(s_snapshot_lock);
}

void app_get_activity(app_activity_t *out)
{
    *out = (app_activity_t){0};
    if (snapshot_lock()) {
        *out = (app_activity_t){
            .state = s_snapshot.state,
            .last_user_ms = s_snapshot.last_user_ms,
            .last_agent_ms = s_snapshot.last_agent_ms,
        };
        xSemaphoreGive(s_snapshot_lock);
    }
}

void app_user_activity(uint32_t now)
{
    if (snapshot_lock()) {
        s_snapshot.last_user_ms = now;
        xSemaphoreGive(s_snapshot_lock);
    }
}

void app_agent_activity(uint32_t now)
{
    if (snapshot_lock()) {
        s_snapshot.last_agent_ms = now;
        xSemaphoreGive(s_snapshot_lock);
    }
}

static void on_button(const btn_fsm_out_t *out, uint32_t now_ms)
{
    /* Progress arrives every tick of a hold; the snapshot and the log keep the outcomes. */
    if (out->kind != BTN_PROGRESS) {
        if (snapshot_lock()) {
            s_snapshot.has_last_btn = true;
            s_snapshot.last_btn = *out;
            s_snapshot.last_btn_ms = now_ms;
            xSemaphoreGive(s_snapshot_lock);
        }
        char evt[112];
        snprintf(evt, sizeof(evt),
                 "{\"evt\":\"btn\",\"id\":\"%s\",\"kind\":\"%s\",\"permille\":%u,\"swallowed\":%s}",
                 btn_id_name(out->id), btn_kind_name(out->kind), out->permille, out->swallowed ? "true" : "false");
        console_evt(evt);
    }
    if (!out->swallowed) {
        /* Every press the user means to count gets a buzz; a richer pattern the press triggers overrides it. */
        if ((out->kind == BTN_CLICK || out->kind == BTN_HOLD || out->kind == BTN_COMMIT) &&
            storage_get_setting(STORAGE_SETTING_CLICKS) != 0) {
            feedback_play(FB_SEQ_PRESS);
        }
        app_link_on_button(out);
    }
}

void app_btn_arm(uint32_t now, uint32_t delay_ms)
{
    btn_fsm_arm(&s_btn, now, delay_ms);
}

bool app_btn_armed(uint32_t now)
{
    return !btn_fsm_swallowing(&s_btn, now);
}

bool app_btn_arm_end(uint32_t *out)
{
    return btn_fsm_swallowing(&s_btn, app_now_ms()) && btn_fsm_armed_until(&s_btn, out);
}

/* A press while the screen is dim, off or resting on the clock only wakes it (architecture 4.8). */
static void wake_press(uint32_t now)
{
    /* The clock face is a resting screen even in the active stage (Screen timeout = Never). */
    if (app_power_stage() != POWER_STAGE_ACTIVE || app_flow_clock_visible()) {
        btn_fsm_arm(&s_btn, now, BTN_FSM_WAKE_GUARD_MS);
    }
    app_user_activity(now);
}

/* The tick runs only while a button is down, so an idle device keeps no periodic timer for the buttons. */
static void btn_timer_update(void)
{
    const bool down = btn_fsm_any_down(&s_btn);
    if (down && !esp_timer_is_active(s_btn_timer)) {
        esp_timer_start_periodic(s_btn_timer, BTN_FSM_TICK_MS * 1000);
    } else if (!down && esp_timer_is_active(s_btn_timer)) {
        esp_timer_stop(s_btn_timer);
    }
}

static void handle_btn_raw(const app_event_t *ev)
{
    const btn_id_t id = (btn_id_t)ev->arg.u8[0];
    const btn_raw_t raw = (btn_raw_t)ev->arg.u8[1];
    if (id >= BTN_COUNT) {
        return;
    }
    btn_fsm_out_t out;
    bool has;
    if (raw == BTN_RAW_DOWN) {
        wake_press(ev->t_ms);
        const btn_mode_t mode = app_link_btn_mode(id, ev->t_ms);
        ESP_LOGD(TAG, "down %s %s", btn_id_name(id), btn_mode_name(mode));
        has = btn_fsm_down(&s_btn, id, mode, ev->t_ms, &out);
    } else {
        has = btn_fsm_up(&s_btn, id, ev->t_ms, &out);
    }
    btn_timer_update();
    if (has) {
        on_button(&out, ev->t_ms);
    }
}

static void handle_btn_tick(const app_event_t *ev)
{
    btn_fsm_out_t out[BTN_COUNT];
    const size_t n = btn_fsm_tick(&s_btn, ev->t_ms, out);
    btn_timer_update();
    for (size_t i = 0; i < n; i++) {
        on_button(&out[i], ev->t_ms);
    }
}

static void handle_fb_step(const app_event_t *ev)
{
    const fb_seq_pattern_t *p = fb_seq_pattern((fb_seq_id_t)ev->arg.u8[0]);
    if (p == NULL) {
        return;
    }
    const uint8_t step = ev->arg.u8[1];
    /* A looping pattern passes step 0 again; only the first step after an end starts the clock. */
    if (!s_fb_playing) {
        s_fb_start_ms = ev->t_ms;
    }
    s_fb_playing = step != FEEDBACK_STEP_END;
    if (step == FEEDBACK_STEP_END) {
        app_flow_on_feedback_end();
    }
    const uint32_t t = ev->t_ms - s_fb_start_ms;
    char evt[128];
    if (step == FEEDBACK_STEP_END) {
        snprintf(evt, sizeof(evt), "{\"evt\":\"fb\",\"pattern\":\"%s\",\"end\":true,\"t\":%lu}", p->name,
                 (unsigned long)t);
    } else if (step < p->count) {
        snprintf(evt, sizeof(evt),
                 "{\"evt\":\"fb\",\"pattern\":\"%s\",\"step\":%u,\"led\":%u,\"motor\":%u,\"ms\":%u,\"t\":%lu}",
                 p->name, step, ev->arg.u8[2], ev->arg.u8[3], p->steps[step].ms, (unsigned long)t);
    } else {
        return;
    }
    console_evt(evt);
}

static void handle_power(const app_event_t *ev)
{
    if (ev->arg.u32 != 0) {
        app_user_activity(ev->t_ms);
    }
    power_battery_t b;
    power_get_battery(&b);

    char evt[192];
    snprintf(evt, sizeof(evt),
             "{\"evt\":\"power\",\"battery\":{\"state\":\"%s\",\"pct\":%d,\"mv\":%ld,\"extPower\":%s,"
             "\"extPowerChanged\":%s,\"low\":%s,\"critical\":%s}}",
             battery_state_name(b.state), b.pct, (long)b.mv, b.ext_power ? "true" : "false",
             ev->arg.u32 != 0 ? "true" : "false", b.low ? "true" : "false", b.critical ? "true" : "false");
    console_evt(evt);
    app_telemetry_tick(app_now_ms());
}

void app_apply_setting(storage_setting_t id)
{
    switch (id) {
    case STORAGE_SETTING_BRIGHTNESS:
    case STORAGE_SETTING_DIM_S:
    case STORAGE_SETTING_DEEP_MIN:
        app_power_on_setting(id);
        break;
    case STORAGE_SETTING_HAPTIC:
    case STORAGE_SETTING_LED:
    case STORAGE_SETTING_CLICKS:
        feedback_reload_settings();
        break;
    case STORAGE_SETTING_BATT:
        power_reload_settings();
        break;
    case STORAGE_SETTING_CLOCK:
    case STORAGE_SETTING_CLOCK_BRI:
    case STORAGE_SETTING_H24:
    case STORAGE_SETTING_NIGHT:
        app_clock_reload_settings();
        break;
    case STORAGE_SETTING_COUNT:
        break;
    }
}

static void handle_event(const app_event_t *ev)
{
    switch (ev->id) {
    case APP_EV_TICK:
    case APP_EV_WIFI_UP:
    case APP_EV_WIFI_DOWN:
    case APP_EV_PROV:
    case APP_EV_WS_UP:
    case APP_EV_WS_MSG:
    case APP_EV_WS_DOWN:
    case APP_EV_WS_STOPPED:
    case APP_EV_NET_JOB:
    case APP_EV_LINK_TIMER:
    case APP_EV_REQUEST:
    case APP_EV_FLOW_TIMER:
        app_link_handle_event(ev);
        break;
    case APP_EV_BTN_RAW:
        handle_btn_raw(ev);
        break;
    case APP_EV_BTN_TICK:
        handle_btn_tick(ev);
        break;
    case APP_EV_USER_ACTIVITY:
        app_user_activity(ev->t_ms);
        break;
    case APP_EV_FB_STEP:
        handle_fb_step(ev);
        break;
    case APP_EV_POWER:
        handle_power(ev);
        break;
    case APP_EV_SETTING_CHANGED:
        app_apply_setting((storage_setting_t)(ev->arg.u32 & SETTING_ID_MASK));
        atomic_store(&s_setting_applied_seq, ev->arg.u32 >> SETTING_SEQ_SHIFT);
        xSemaphoreGive(s_setting_applied);
        break;
    }
}

bool app_wait_link_idle(uint32_t timeout_ms)
{
    const uint32_t start = app_now_ms();
    while (!app_link_ws_idle()) {
        const uint32_t waited = app_now_ms() - start;
        if (waited >= timeout_ms) {
            return false;
        }
        app_event_t ev;
        if (xQueueReceive(s_queue, &ev, pdMS_TO_TICKS(timeout_ms - waited)) == pdTRUE) {
            /* Anything that is not a link event no longer matters to a device about to sleep. */
            app_link_handle_event(&ev);
        }
    }
    return true;
}

static void app_task(void *arg)
{
    (void)arg;
    app_power_boot_check();
    app_link_start();
    app_power_update(app_now_ms());
    for (;;) {
        app_event_t ev;
        if (xQueueReceive(s_queue, &ev, portMAX_DELAY) == pdTRUE) {
            handle_event(&ev);
            app_power_update(app_now_ms());
        }
    }
}

bool app_setting_changed(storage_setting_t id)
{
    /*
     * An earlier request whose wait timed out still signals when the app task
     * gets to it; only the signal that carries this request's number answers it.
     */
    s_setting_seq = (s_setting_seq + 1) & (UINT32_MAX >> SETTING_SEQ_SHIFT);
    const uint32_t seq = s_setting_seq;
    const app_event_t ev = {.id = APP_EV_SETTING_CHANGED, .arg.u32 = (seq << SETTING_SEQ_SHIFT) | (uint32_t)id};
    if (!app_post(&ev)) {
        return false;
    }
    const TickType_t start = xTaskGetTickCount();
    const TickType_t limit = pdMS_TO_TICKS(SETTING_TIMEOUT_MS);
    for (;;) {
        const TickType_t waited = xTaskGetTickCount() - start;
        if (waited >= limit || xSemaphoreTake(s_setting_applied, limit - waited) != pdTRUE) {
            return false;
        }
        if (atomic_load(&s_setting_applied_seq) == seq) {
            return true;
        }
    }
}

static void tick_cb(void *arg)
{
    (void)arg;
    const app_event_t ev = {.id = APP_EV_TICK};
    app_post(&ev);
}

static void btn_tick_cb(void *arg)
{
    (void)arg;
    const app_event_t ev = {.id = APP_EV_BTN_TICK, .t_ms = app_now_ms()};
    app_post(&ev);
}

static void on_button_raw(btn_id_t id, btn_raw_t raw, uint32_t now_ms)
{
    const app_event_t ev = {.id = APP_EV_BTN_RAW, .t_ms = now_ms, .arg.u8 = {(uint8_t)id, (uint8_t)raw}};
    /*
     * An edge is never dropped: a lost UP leaves btn_fsm holding the button,
     * and its tick would then commit a hold nobody made. Each try already
     * waits POST_TIMEOUT_MS for the app task to make room.
     */
    while (!app_post(&ev)) {
    }
}

static void on_feedback_step(const feedback_step_t *step)
{
    const app_event_t ev = {
        .id = APP_EV_FB_STEP,
        .t_ms = step->now_ms,
        .arg.u8 = {(uint8_t)step->pattern, step->step, step->led_pct, step->motor_pct},
    };
    app_post(&ev);
}

static void on_power(bool ext_power_changed)
{
    const app_event_t ev = {.id = APP_EV_POWER, .t_ms = app_now_ms(), .arg.u32 = ext_power_changed ? 1 : 0};
    app_post(&ev);
}

esp_err_t app_init(void)
{
    s_queue = xQueueCreate(APP_EVENT_QUEUE_DEPTH, sizeof(app_event_t));
    s_snapshot_lock = xSemaphoreCreateMutex();
    s_setting_applied = xSemaphoreCreateBinary();
    s_request_done = xSemaphoreCreateBinary();
    ESP_RETURN_ON_FALSE(s_queue != NULL && s_snapshot_lock != NULL && s_setting_applied != NULL &&
                            s_request_done != NULL,
                        ESP_ERR_NO_MEM, TAG, "queue");
    s_snapshot.state = APP_STATE_BOOT;
    btn_fsm_init(&s_btn);
    /* The press that woke the device from deep sleep only wakes it. */
    if (esp_reset_reason() == ESP_RST_DEEPSLEEP) {
        btn_fsm_arm(&s_btn, app_now_ms(), BTN_FSM_WAKE_GUARD_MS);
    }
    const esp_timer_create_args_t btn_tick = {
        .callback = btn_tick_cb,
        .name = "btn_tick",
        .skip_unhandled_events = true,
    };
    ESP_RETURN_ON_ERROR(esp_timer_create(&btn_tick, &s_btn_timer), TAG, "button timer");

    /* Buttons first: in power-save mode the button library installs the GPIO ISR service itself. */
    ESP_RETURN_ON_ERROR(buttons_init(on_button_raw), TAG, "buttons");
    ESP_RETURN_ON_ERROR(feedback_init(on_feedback_step), TAG, "feedback");
    ESP_RETURN_ON_ERROR(power_init(on_power), TAG, "power");
    app_pets_init();
    app_clock_init();
    ESP_RETURN_ON_ERROR(app_flow_init(), TAG, "flow");
    ESP_RETURN_ON_ERROR(app_link_init(), TAG, "link");
    ESP_RETURN_ON_ERROR(app_power_init(), TAG, "power stages");
    /* Host tools poll `version` to detect readiness, so it is registered after every other command. */
    ESP_RETURN_ON_ERROR(app_cmds_io_register(), TAG, "io commands");
    ESP_RETURN_ON_ERROR(app_cmds_net_register(), TAG, "net commands");
    return app_cmds_register();
}

esp_err_t app_start(void)
{
    const app_task_cfg_t cfg = APP_TASK_APP;
    const BaseType_t ok = xTaskCreate(app_task, cfg.name, cfg.stack, NULL, cfg.prio, NULL);
    ESP_RETURN_ON_FALSE(ok == pdPASS, ESP_ERR_NO_MEM, TAG, "task");
    const app_task_cfg_t pwr = APP_TASK_PWR;
    ESP_RETURN_ON_ERROR(power_start(pwr.name, pwr.stack, pwr.prio), TAG, "pwr task");

    const esp_timer_create_args_t tick = {
        .callback = tick_cb,
        .name = "app_tick",
        .skip_unhandled_events = true,
    };
    ESP_RETURN_ON_ERROR(esp_timer_create(&tick, &s_tick_timer), TAG, "tick timer");
    return esp_timer_start_periodic(s_tick_timer, TICK_PERIOD_US);
}
