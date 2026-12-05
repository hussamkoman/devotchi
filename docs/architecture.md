# System Architecture

Devotchi is a desk/pocket device that shows what an AI coding agent is doing
and lets its owner answer the agent's permission prompts with a button.

```
                 PC                                   LAN or hosted
   +---------------------------+              +---------------------------+
   | Claude Code               |  HTTP hooks  | Server (packages/server)  |
   |   hooks  -----------------|------------->|  REST + hooks + WebSocket |
   |   MCP (devotchi mcp) -----|--- WS ------>|  SQLite                   |
   | devotchi CLI + dashboard -|--- WS/REST ->|                           |
   +---------------------------+              +-------------+-------------+
                                                            | WebSocket (ws/wss)
                                       +--------------------+-------------------+
                                       |                    |                   |
                                 +-----+------+      +------+------+     +------+------+
                                 | Device     |      | Dashboard   |     | devotchi sim|
                                 | (firmware) |      | (browser)   |     | (headless)  |
                                 +------------+      +-------------+     +-------------+
```

The wire contract between these parts is `docs/protocol.md` (protocol v2). This
document describes how each part is built.

| Part | Location | Language |
|---|---|---|
| Shared contract code | `packages/shared` | TypeScript |
| Server | `packages/server` | TypeScript (Node >= 22.13) |
| Client: CLI, MCP server, dashboard, sim | `packages/client` | TypeScript |
| Firmware | `firmware/` | C (ESP-IDF v6.0, LVGL 9) |
| Hardware and case | `hardware/`, `case/` | KiCad, CAD (reference only) |

---

## 1. Shared (`packages/shared`)

Everything two packages must agree on lives here and is unit-tested:

- `protocol.ts`: message types, the single `Mood` enum, limits, error codes.
- `validate.ts`: one validator per message type and direction (type whitelist
  per role, strict types, UTF-8 byte truncation). The server uses it for every
  inbound frame and for every message it builds; the client uses it before
  sending.
- `text.ts`: UTF-8 safe truncation, ASCII sanitising for device text.
- `tool-format.ts`: `formatToolCall(toolName, toolInput, cwd)` producing
  `{tool, summary, details, risk}` for permission cards and status lines, and
  the risk rule table.
- `pairing.ts`: pairing code alphabet, CSPRNG generator, validator.
- `api.ts`: REST request/response types exactly as in the protocol document.
- Phase 2 (section 7): `grant.ts` (`deriveGrant`, the session rule of
  protocol 14.2), `requests.ts` (question and plan eligibility, frames,
  answer strings, plan summary), `time.ts` (IANA zone validation and UTC
  offset, 14.9), `server-messages.ts` (runtime guard for frames a consumer
  receives), `petpack.ts` (pet pack codec, 7.2), `pet-render.ts`
  (`renderPetSvg`) and `pet-sheet.ts` (a pet's preview sheet).

## 2. Server (`packages/server`)

Koa HTTP server plus a `ws` WebSocket server on one port, with SQLite
persistence. One codebase serves three deployments: embedded in the client
(`devotchi start --local`), self-hosted on a LAN, and hosted multi-user.

### 2.1 Structure

```
src/
  index.ts            CLI entry: reads env, calls createServer(), handles signals
  app.ts              createServer(config) -> { url, port, close() }  (used by tests and --local)
  config.ts           env parsing and validation
  db/                 node:sqlite (DatabaseSync, WAL), migrations by PRAGMA user_version
  http/               error middleware, body limits, rate limiter, auth middleware, request log
  routes/             health, auth, tokens, pairing, devices, room, notify, hooks, account page
  rooms/              room registry: producers, consumers, peers, last status/mood, sessions
  permissions/        pending request manager (ack, heartbeat, hold, dismiss, replay)
  ws/                 upgrade auth, register, per-role message routing, heartbeat
public/account.html   minimal account page (multi-user mode)
```

`createServer(config)` has no global state: the database handle, timers and
room registry are per instance, and every timeout is injectable so tests run
in milliseconds.

The package entry point (`exports` in `package.json`) is `app.ts`: importing
`@devotchi/server` gives `createServer` and never opens a socket. `index.ts`
is only the executable (`node dist/index.js`).

### 2.2 Persistence

SQLite through the built-in `node:sqlite` module (no native build, works in a
plain Node Docker image). WAL journal, `foreign_keys=ON`, synchronous writes.
Existing sql.js database files are ordinary SQLite files and are migrated in
place. Before the first migration of a v1 file the server copies it to
`<file>.v0.bak` next to it and logs the path; the copy is never deleted.

| Table | Purpose |
|---|---|
| `tokens` | `id`, `token_hash` (unique), `room_id`, `label`, `kind` (`cli`/`device`), `user_id` (nullable), `created_at`, `last_used` |
| `devices` | Primary key (`room_id`, `id`); `token_id` (unique), `name`, `model`, `fw`, `adopt_id` (migrated rows only), `created_at`, `last_seen`, `last_hold_at`, `telemetry` (JSON), `telemetry_at` |
| `pairings` | Flow B codes: `code`, `room_id`, `expires_at`, `claimed` |
| `device_pairings` | Flow A: `code`, `secret_hash`, `device_id`, `model`, `fw`, `expires_at`, `state` (`pending`/`confirmed`/`delivered`), `room_id` and `confirmed_at` (set on confirm), `name` |
| `room_settings` | `room_id`, `mode`, `hold_ms`, `share_text`, `time_zone` |
| `pets` | Room uploads (7.1): primary key (`room_id`, `id`); `rev`, `bytes` (the pack), `created_at` |
| `users`, `sessions` | Multi-user accounts and login sessions |

Migration from the v1 schema: tokens whose label is `device` become kind
`device` and get a `devices` row with a provisional id (`dv-` + the first 6
hex of the token id, name `device`, `adopt_id` set); all other tokens become
kind `cli`. A provisional row takes the device's own id (`dv-` + MAC suffix)
the first time that device registers, so the board that was paired with the
v1 server keeps working and ends up with its real id. `last_used` is written
at most once per minute per token.

A device is identified by the registry row that owns its token, never by what
the client claims (protocol 3.2). Device ids are unique per room; pairing a
device id again in the same room replaces the old row and token.

### 2.3 Permission requests

The pending request manager implements the state machine in protocol section
8.3. The rule that shapes it: **the server never decides for the user.** It
returns `allow` or `deny` only when a human pressed a button on a consumer.
Every other outcome (no device, device did not acknowledge within 3 s, device
stopped sending heartbeats, hold time expired, device deferred, shutdown) is
the neutral hook reply, which leaves Claude Code's own permission prompt in
charge.

Claude Code does not report that a prompt was answered in the terminal, so
the manager also cancels requests when a later hook event of the same session
shows that the call is over (`PostToolUse`, `PostToolUseFailure`,
`PostToolBatch`, `Stop`, `StopFailure`, `UserPromptSubmit`, `SessionEnd`) or
when the hook's HTTP response stream closes before a reply was written.

Whether Claude Code shows its own dialog while the hook is pending is not
documented; the working assumption is that a terminal session does not, which
is why the default hold time is 30 s. The server measures it
(`diagnostics.dialogWhilePending`, protocol 8.4) and `devotchi doctor`
reports the result.

Device liveness is therefore observable: each consumer acknowledges a request
with `holding` and repeats it every 4 s while it shows the request. The server
records the last `holding` per device and exposes it (`lastHoldAt`, `holding`,
`online`, `lastSeen`) in `GET /api/devices`, `GET /api/room`, `devotchi status`,
`devotchi devices` and the dashboard.

### 2.4 Hardening

- Bind address `DEVOTCHI_HOST` (default `0.0.0.0` for the standalone server,
  `127.0.0.1` when embedded by `--local` unless `--lan` is given).
- JSON error middleware (no stack traces, no text/plain 500s); every body and
  query validated; duplicated query parameters rejected.
- Body limits (16 KB API, 2 MB hooks), per-route rate limits (protocol 7.8),
  connection limits (200 sockets per process, 8 + 8 per room), 10 s register
  deadline, unregistered sockets are reaped.
- Room-scoped pending requests with 128-bit ids; strict boolean answers.
- Device tokens are consumer-only. Tokens and devices can be listed and
  revoked.
- Pairing codes from `crypto.randomInt`; claim/confirm throttled; rows pruned.
- Structured one-line JSON logs with level and timestamp; tokens, pairing
  codes and message text are never logged.
- Graceful shutdown: pending hooks get the neutral reply, sockets close with
  1001, the database is closed; no forced 5 s exit in the normal path.
- `uncaughtException`/`unhandledRejection` are logged and exit non-zero; port
  in use and invalid config produce one-line errors.

### 2.5 Multi-user mode

`DEVOTCHI_MODE=multi-user` adds accounts. A user owns one room; API tokens
minted with a login session belong to it; anonymous token minting is closed.
Sessions are opaque random tokens stored hashed (revocable by logout).
Registration is `open`, `invite` (requires `DEVOTCHI_INVITE_CODE`) or `closed`
(`DEVOTCHI_REGISTRATION`). Login is rate limited and takes the same time for
unknown and known emails. The server serves a single static page at `/account`
for register, login, token list/revoke, device list/revoke and confirming a
device pairing code. `devotchi login` performs the same flow from the CLI.

### 2.6 Configuration

| Env var | Default | Description |
|---|---|---|
| `DEVOTCHI_HOST` | `0.0.0.0` | Bind address |
| `DEVOTCHI_PORT` | `8080` | Port |
| `DEVOTCHI_MODE` | `single-user` | `single-user` or `multi-user` |
| `DEVOTCHI_DB_PATH` | `~/.devotchi/devotchi.db` | SQLite file |
| `DEVOTCHI_CORS_ORIGINS` | none | Comma-separated allowed browser origins (default: no cross-origin access) |
| `DEVOTCHI_TRUST_PROXY` | `0` | `1` behind a TLS-terminating reverse proxy (uses `X-Forwarded-*`) |
| `DEVOTCHI_ADMIN_SECRET` | unset | Single-user: when set, required to mint tokens |
| `DEVOTCHI_REGISTRATION` | `open` | Multi-user: `open`, `invite`, `closed` |
| `DEVOTCHI_INVITE_CODE` | unset | Multi-user with `invite` |
| `DEVOTCHI_PERMISSION_HOLD_MS` / `_ACK_MS` / `_ALIVE_MS` | `30000` / `3000` / `12000` | Protocol 8.6 |
| `DEVOTCHI_LOG_LEVEL` | `info` | `debug`, `info`, `warn`, `error` |

`DEVOTCHI_JWT_SECRET` is no longer used; if set, the server logs one warning.

### 2.7 Deployment

- `Dockerfile` (multi-stage, `node:24-slim`, non-root user, `/data` volume for
  the database, `HEALTHCHECK` on `/health`) and `docker-compose.yml` with two
  services: the server and Caddy terminating TLS and proxying HTTP and
  WebSocket to it (`DEVOTCHI_TRUST_PROXY=1`).
- The server itself speaks plain HTTP/WS. TLS (`https`/`wss`) is always
  terminated by a reverse proxy. The firmware verifies `wss` against the
  ESP-IDF certificate bundle, so a hosted deployment needs a publicly trusted
  certificate (Caddy obtains one automatically).
- `docs/deploy.md` describes LAN self-hosting (plain `ws://`), the compose
  stack, backups (copy the SQLite file with the server stopped or use
  `VACUUM INTO`), and upgrading.

## 3. Client (`packages/client`)

One CLI, `devotchi`.

| Command | Purpose |
|---|---|
| `start [--local] [--lan] [--server URL] [--port N] [--no-open]` | Dashboard. `--local` embeds the real server (`createServer`) on 127.0.0.1; `--lan` binds it to all interfaces so a device can reach it |
| `mcp` | MCP server on stdio |
| `setup [--dir D] [--user] [--remove] [--check] [--share-text]` | Install, verify or remove the Claude Code hooks (protocol 8.7) |
| `pair <CODE> [--name N]` / `pair --new` | Confirm a code shown by a device / create a code for the device console |
| `devices [list] \| rename <id> <name> \| identify <id> \| rm <id>` | Device registry |
| `status [--json]` | Server reachability, token, peers, mode, device liveness, last request outcome |
| `doctor [--dir D] [--json]` | Ordered checks with a one-line fix each; non-zero exit on failure. Also reports whether Claude Code was seen showing its dialog while a request was pending (hold time advice) |
| `mode [ask\|desk]` / `hold [seconds]` | Show or set the room mode / the hold time (10..300 s) |
| `pets [list] \| add <file> \| rm <id> \| send <id> [--device D] [--use] \| use <id>` | Pet gallery: catalog and room uploads, install or select a pet on a device (7.1) |
| `notify <event> [detail] [--mood M] [--urgent]` | Send a notification from a script |
| `run [--name L] -- <cmd...>` | Run a command, notify the device when it finishes, propagate the exit code |
| `sim [--approve all\|none\|defer\|after=MS\|manual] [--answer P] [--plan P] [--decide C] [--caps L] [--name N]` | Headless virtual device speaking the real device protocol (all phase-2 caps by default, built-in pets from the catalog); prints one JSON line per event |
| `login` / `logout` | Multi-user account login; drop local credentials |
| `config [get\|set\|path]` | Show or change configuration |

### 3.1 Configuration

`~/.devotchi/config.json` (directory overridable with `DEVOTCHI_CONFIG_DIR`),
mode 0600, written atomically. Credentials are stored **per server URL**:

```json
{
  "version": 2,
  "serverUrl": "http://localhost:8080",
  "webPort": 3456,
  "servers": {
    "http://localhost:8080": { "token": "…", "roomId": "5e140e256d56" }
  }
}
```

A v1 file is migrated on first load. A file that cannot be parsed is an error;
it is never overwritten. `DEVOTCHI_SERVER_URL` and `DEVOTCHI_TOKEN` override
the file. A 401 from the server triggers re-provisioning in single-user mode
and an instruction to run `devotchi login` in multi-user mode.

### 3.2 MCP server

Starts the stdio transport first and provisions lazily, so an unreachable
server never prevents startup. Registers as one of possibly several producers.

| Tool | Arguments | Result |
|---|---|---|
| `show_status` | `msg`, `mood?` | `{ok, delivered, consumers, devices}` |
| `notify` | `event`, `mood`, `detail?`, `urgency?` | same |
| `set_mood` | `mood`, `reason?` | same |
| `get_device_state` | none | `GET /api/room` summary: mode, devices with liveness and battery, pending count |

`delivered` is true only when the message was written to an open socket and the
last `peers` message reported at least one consumer. All tools accept all 11
moods. `show_status` without a `mood` leaves the pet's mood unchanged.
Strings are truncated to the protocol byte limits before sending. The last
status and mood are resent after a reconnect.

### 3.3 Dashboard

`devotchi start` serves the web UI from `dist/web` and proxies to the server
with the CLI's token. The dashboard process does not register as a producer.

- Binds 127.0.0.1 only.
- Static files are resolved and must stay inside the web directory; GET/HEAD
  only.
- Every page load embeds a per-launch random secret; `/api/*` requires it in
  `X-Devotchi-Session` and `/ws` in the `s` query parameter. `Origin` and
  `Host` must be `localhost` or `127.0.0.1` on the dashboard port.
- `/ws` proxies to the server as a consumer of kind `dashboard` with caps
  `decide`, `ask` and `plan` (protocol 14.1; never `pets`); `/api/*` proxies
  the device, room, room settings, pairing, config and pets endpoints and
  `GET /api/room/requests/:id` (14.6a), nothing else.

Web UI (`web/src`), framework-free TypeScript, type-checked in the build:

```
ws-client.ts       connect, backoff with jitter, heartbeat
store.ts           pure reducer: protocol messages -> view state (unit-tested)
views/requests.ts  request list; one card view per kind:
  permission-card.ts, question-card.ts, plan-card.ts (card.ts, fulltext.ts)
views/pets.ts      pet gallery and per-device pets
views/             pet panel, header, devices panel, event log, settings
main.ts            wiring: wire messages, full-text loading, extend, time zone
```

The request list mirrors the device: a queue of pending requests with a
deadline-based countdown that follows `deadline`; a request leaves the list
only on `dismiss`; the tab sends `holding` only while visible (a question is
presented and held once all its frames arrived); the document title and a
browser notification signal a new request in a background tab.

- **Permission card:** the command first (mono; when `cut`, the full text
  from `GET /api/room/requests/:id`, and Allow stays off until it is shown),
  risk bars and words, the server's reason, `Claude: "…"` for Claude's
  description, Allow / Deny and a "More" menu with the device's rows (Send to
  terminal, Allow for this session with the rule and its match kind
  verbatim, Deny, ask why, Deny and stop). High-risk Allow and every wider
  grant need a second confirming click.
- **Question card:** every question of the call on one card, radio or
  checkbox options with the original descriptions, "None of these" for
  multi-select and "No preference" for each; Send stays off until every
  question is answered. Answer in terminal, Decline. Only indexes are sent.
- **Plan card:** the whole Markdown plan as preformatted text (never HTML),
  Approve (each edit still asks), Approve and accept edits, Revise, Stop,
  Terminal. Without the full text the protocol 14.5 table for devices applies
  to the frame.
- Any click or key inside a question or plan card sends `extend` under the
  rules of protocol 14.6. Receipts in the toasts and the log state
  `dismiss.choice` in words.
- **Pets:** a gallery of `GET /api/pets` (catalog first, built-ins tagged
  "built in", room uploads tagged "this room"), each drawn as SVG by
  `renderPetSvg` from `@devotchi/shared` with a mood preview; upload of a
  `.pet` or `.pet.json`, delete of a room pet, "Send to device" (install and
  select through `POST /api/devices/:id/pet`) and, per online device that
  reports `pets`, its installed pets with "Use" and "Remove". One pet command
  runs at a time.
- Settings show the room time zone with "Use this browser's zone"; a room
  whose zone is still `""` takes the browser's once per page load.

The devices panel shows online state, last seen, last ack, battery, RSSI
and firmware, with rename, identify and unpair. The dashboard is not a pixel
simulator of the device; `devotchi sim` is the behavioural stand-in for
hardware.

### 3.4 Tests

Vitest in every package (`pnpm test` at the root). Unit tests cover the shared
validators, formatter, risk rules and reducers. Integration tests start
`createServer` on an ephemeral port with a temporary database and drive it
over real HTTP and WebSocket, including a `devotchi sim` device. Tests never
use ports 8080 or 3456 and never touch `~/.devotchi`.

---

## 4. Firmware (`firmware/`)

Plain C on ESP-IDF v6.0 for the ESP32-S3-MINI-1-N4R2 (4 MB flash, 2 MB PSRAM).
LVGL 9 draws the UI. No C++ and no C++ dependencies. Coding rules are in
`firmware/CONVENTIONS.md`.

Managed components: `lvgl/lvgl` 9.x, `espressif/esp_websocket_client`,
`espressif/button`, `espressif/network_provisioning`, `espressif/cjson`
(ESP-IDF v6 no longer ships cJSON in core; it is this managed component).

### 4.1 Board facts

The schematic is authoritative. `hardware/README.md` lists BAT_ADC on GPIO1;
that is wrong, the net is on GPIO2.

| GPIO | Function | Level / notes |
|---|---|---|
| 2 | BAT_ADC (ADC1_CH1) | 100k/100k divider: Vbatt = 2 x Vadc; 12 dB attenuation |
| 4 | BTN_APPROVE | Low = pressed; external 10k pull-up + 100 nF; internal pulls off |
| 5 | BTN_REJECT | same |
| 6 | BTN_ACTION | same |
| 7 | not connected | The fourth switch on the PCB is the MCU reset button on EN. GPIO7 floats and is never configured as an input or wake source |
| 8 / 9 / 10 | DISP_RST / DISP_DC / DISP_CS | |
| 11 / 12 | DISP_MOSI / DISP_SCLK | SPI2, write-only, mode 0, 40 MHz |
| 13 | DISP_BL | High = on, PWM, low-side MOSFET |
| 17 | PWR_STDBY | TP4056 open drain, low = charge complete; internal pull-up required |
| 18 | PWR_CHRG | TP4056 open drain, low = charging; internal pull-up required |
| 19 / 20 | USB D- / D+ | Native USB-Serial-JTAG. Never reconfigured |
| 37 | MOTOR | High = on, PWM, low-side MOSFET from +BATT |
| 38 | LED | High = on, PWM |
| 43 / 44 | UART0 TX / RX | Test points only; unused |

Panel settings are kept exactly as in the firmware that is known to display
correctly: ST7789, 320x240, BGR element order, little-endian RGB565, colour
inversion on, `swap_xy` on, `mirror(x=false, y=true)`, no gap.

Consequences of the board design:

- There is no BOOT button. USB-Serial-JTAG auto-reset is the only way to
  reflash, so the firmware never deep-sleeps or light-sleeps while a USB host
  is connected and never within the boot grace period.
- There is no power switch and no power path: the system runs from the battery
  node, and VBUS is not visible to the MCU. External power is inferred from
  the charger status pins.
- "No battery" and "full on USB" cannot be told apart with certainty.

### 4.2 Components

```
src/
  main/              app_main.c, Kconfig.projbuild ("Devotchi" menu), idf_component.yml
  components/
    board/           board_pins.h: every pin, LEDC channel, SPI host in one header
    core/            pure C, no ESP-IDF includes; compiled on the host for unit tests
                       proto      protocol v2 parse/serialize (cJSON)
                       ws_reasm   WebSocket message reassembly and close-code capture
                       text       ASCII sanitising, UTF-8 safe truncation, wrapping helpers
                       url        server URL parsing and derivation
                       pair_code  pairing code validation
                       reqq       pending request queue
                       pet_model  mood, status, last notification
                       pet_pose   pose table per mood, interpolation
                       btn_fsm    click / long press / wake-swallow logic
                       fb_seq     feedback pattern sequencer
                       battery    filter, LiPo curve, charge state
                       power_fsm  idle stages and sleep decisions
                       backoff    reconnect delays with jitter
    storage/         NVS access (namespace devotchi), settings
    display/         esp_lcd ST7789, backlight, LVGL display port, shadow + snapshot framebuffers
    buttons/         GPIO buttons (espressif/button) -> button events
    feedback/        LED and motor PWM, pattern player
    power/           battery ADC, charger pins, panel sleep, light and deep sleep
    net/             wifi, BLE provisioning, WebSocket client, HTTP pairing, TLS config, network worker
    ui/              LVGL lock, screen manager, screens, widgets, pet view
    app/             event queue, application state machine, glue
    console/         serial debug console
host_test/           CMake project: builds src/components/core with gcc and runs Unity tests
tools/               devotchi_serial.py, mock_server.py, e2e scripts
```

`src/`, `host_test/` and `tools/` are directly under `firmware/`.

Dependency direction: `app` depends on everything; `ui` depends on `core`,
`display`; drivers depend on `board` and `core`; `core` depends on nothing but
the C library and cJSON. Drivers never call into `app` or `ui`; they post
events.

### 4.3 Tasks and ownership

| Task | Stack | Prio | Owns |
|---|---|---|---|
| `app` | 6144 | 5 | All application state. The only consumer of the app event queue (depth 32) |
| `ui` | 8192 | 4 | Runs `lv_timer_handler`. All LVGL and all `esp_lcd` panel calls happen here or under `ui_lock()` |
| `net` | 8192 | 4 | Blocking jobs: HTTP (pair start/poll/claim, health check) and stopping/destroying the WebSocket client |
| websocket client | 8192 | 5 | Socket I/O; reassembles messages and posts them to `app` |
| `pwr` | 3072 | 2 | Battery ADC every 2 s, charger pin levels every 1 s (slower while the screen is off) |
| `console` | 4096 | 3 | Reads command lines, runs handlers |
| system event loop | 4096 | | WiFi, IP and provisioning events, translated into app events |
| esp_timer | | | Button callbacks and feedback steps; they only post events or set PWM |

Rules:

- Every asynchronous input becomes an `app_event_t` posted to the app queue:
  button events, WebSocket frames and link changes, WiFi and provisioning
  events, job results, power samples, console requests, a 1 Hz tick. Only the
  `app` task changes application state, chooses the screen, starts network
  operations and plays feedback.
- The `app` task never blocks on the network. In particular it never calls
  `esp_websocket_client_stop()` or `_destroy()`: both wait without a time
  limit for the client task, which can sit in DNS, TCP connect or a TLS
  handshake. Stopping is a job on the `net` task that reports
  `APP_EV_WS_STOPPED` when it is done.
- There is at most one WebSocket client. The app keeps a small lifecycle:
  `WS_IDLE -> WS_RUNNING -> WS_STOPPING -> WS_IDLE`. A client is created only
  in `WS_IDLE`, and `WS_IDLE` is entered only by `APP_EV_WS_STOPPED` (or at
  boot). The library's auto-reconnect is disabled; every reconnect goes
  through this cycle.
- Received messages are copied into one of six 4 KB buffers from a static
  pool (PSRAM) and parsed in the `app` task. With the pool exhausted the
  `ws` task waits up to 1 s for a free buffer, which holds back the socket;
  after that the message is dropped and counted.
- A 3xx answer to the upgrade is a refused upgrade: the client never follows
  it (the token would go to the host it names), the same rule as the HTTP
  jobs.
- Sending on the WebSocket uses a 1 s timeout
  (`CONFIG_ESP_WS_CLIENT_SEPARATE_TX_LOCK=y`, so a send does not wait for a
  read in progress). Two consecutive failed sends, or a transport error
  reported by the client, are a link loss; one failed send is retried by the
  next heartbeat.
- Screens never block and never touch the network or storage. A user intent
  from a screen is posted as an app event.
- The SPI panel is driven by one task at a time: `esp_lcd` calls (draw,
  sleep, on/off) are made with `ui_lock()` held, and a flush is complete
  before the flush callback returns (it waits for the transfer-done
  interrupt), so no transfer is in flight while the lock is free.

### 4.4 Application state

```
BOOT -> PROVISIONING            no WiFi credentials, or WiFi setup requested
     -> WIFI_CONNECTING <-----> WIFI_FAILED (retrying with backoff, offers WiFi setup)
     -> PAIRING                 no token: flow A (code on screen), or console `pair`
     -> SERVER_CONNECTING       token present, not registered yet
     -> ONLINE                  register_ack received
ONLINE -> OFFLINE               link lost after having been online; pet stays on screen with a banner
any    -> PAIRING               close 4003, or confirmed revocation after repeated HTTP 401
                                (protocol 9.4): erase token + room only
```

A single HTTP 401 on the upgrade never erases the token. The device checks
`GET /health` for protocol 2, counts consecutive 401s, and gives up the token
only after three of them spread over at least 30 s; a server that does not
report protocol 2 is shown as "Incompatible server" and the token is kept.

Independent of the link state the app keeps:

- the **pet model** (mood, status text, project, last notification), updated
  by messages regardless of the visible screen;
- the **request queue** (up to 4 pending permissions with local deadlines);
- the **power stage** (section 4.8);
- persisted **settings**.

Reconnect delays come from `backoff`: WiFi 1, 2, 4 ... 30 s, WebSocket 1, 2, 4
... 60 s, each with +/-20 % jitter, reset on success.

### 4.5 Screens and buttons

The look, the page map and the button table of every screen are
`docs/design/ux-flows.md` 1 and 2 and `design-system.md` 4 and 5; the
numbers in brackets are their mockups. LVGL objects are created once per
screen and updated in place. A 20 px status bar occupies the top of every
screen except `splash`, `lowbatt`, `identify` and `clock`; screens lay out
below it. Toasts, banners, receipts and the button tabs live on the top
layer.

| Screen id | Content |
|---|---|
| `splash` | Lock-up and firmware version (01) |
| `provisioning` | Wi-Fi setup in two steps: QR code (02), then BLE service name `DEVOTCHI-XXXX` and the proof-of-possession code by hand (02b); ACTION toggles the steps |
| `wifi` | "Joining Wi-Fi", SSID, failure reason and retry countdown (03); APPROVE "Set up" after repeated failures |
| `connecting` | "Finding your server" or "Server unreachable", host, last error and retry countdown (04, 05). There is no retry action, so the offline screen has no Retry tab |
| `pairing` | Pairing code in two groups, `devotchi pair <CODE>` hint, expiry bar, server host, error line (06) |
| `pet` | Page `pet`: home (10-16), project header, animated pet, status line. Page `recent`: the last five status and notify lines with their time. Pages `about` and `credits` (Settings > About): the PCB ghost logo (`tools/gen_logo.py` from `hardware/libs/ghost_logo.kicad_mod`), the lock-up, what the device is, the firmware version, the source link and the credits. Pages `system` and `system2` (70, 71, Settings > System info): firmware, device id, IP, RSSI, server, link state, last error, uptime, reset reason, frame times |
| `approval` | Permission card (20-24) and its decision menu (25-27) |
| `question` | Question read page, card, question menu and review (30-37) |
| `plan` | Plan card and plan menu (29, 29b) |
| `settings` | Quick menu (16b), Settings lists (50, 51), value editor (52), destructive confirm (53), showcase menu and pages (80-82) |
| `picker` | Pet picker (60-62) |
| `identify` | Device name, full screen (93); any button ends it |
| `lowbatt` | "Battery empty, plug in USB-C" (92) |
| `clock` | Clock face, day and night (40-42) |
| `sleep` | Going to sleep (91) |

`state` and `screen` report these ids; telemetry reports `screen: "showcase"`
while the showcase is on.

Buttons follow the hold grammar of design-system 5: a click is delivered on
**release**; an ACTION hold (navigation hold, 600 ms) fires at the
threshold; a commit hold (APPROVE 1200 ms: high-risk allow, "Allow for this
session", "Approve, accept all edits", the destructive confirm) shows its
progress and fires at the end. `btn_fsm` applies, per button, the mode the
current screen asks for (`app_flow_btn_mode`), so the tabs and the logic
come from one table. In short:

| Screen | REJECT click | ACTION click | APPROVE click | ACTION hold |
|---|---|---|---|---|
| Home | Poke (dizzy after a burst of pokes) | Recent activity page | Pat | Quick menu (Settings, Showcase, Desk mode) |
| Permission card | Deny | Next page | Allow once (inactive until every page was shown; a nudge "Hold to allow" for `high`, which needs the APPROVE hold) | Decision menu: Send to terminal, Allow for this session (APPROVE hold), Deny, ask why, Deny and stop |
| Question | First question: to terminal; later: back | Next option or page | Choose / tick | Question menu |
| Plan card | Revise | Next page | Approve, manual edit approval | Plan menu (Approve, accept all edits by APPROVE hold) |
| Settings lists | Up a row (wraps); hold: Back to the parent list, Exit from the top list | Next row | Open / change | |
| Value editor | Cancel and restore | Next value, previewed live | Save | |
| `wifi`, `connecting`, `pairing`, `provisioning` | | (`pairing`: new code; `provisioning`: other step) | (`wifi` after failures: set up) | Settings |
| `clock`, `sleep`, `identify` | Any button: wake to home / stay awake / dismiss; the press does nothing else | | | |

Settings is a tree (`core/settings_menu`, host-tested). Top list: Pet,
Display (Brightness, Screen timeout, Deep sleep), Clock (Show clock, Clock
brightness, 12/24 h, Night dimming), Haptics and LED (Haptics, Button clicks, LED), Desk mode (toggles in
place), Network (Wi-Fi setup, Unpair, Factory reset), Showcase, System info, About. Unpair
and Factory reset go through the destructive confirm (APPROVE hold, coral).
Lists close after 60 s without a press, the editor cancels after 30 s, the
confirm after 10 s. Unpair erases token and room id only; Factory reset
erases the `devotchi` namespace and calls `esp_wifi_restore()`.

A pending request takes over the screen from home, the clock, Settings and
the showcase; requests are answered first-in first-out. When the queue
empties, Settings returns to its top list and the showcase is left
(ux-flows 8).

### 4.6 Networking

- **Server URL**: NVS `server_url`, falling back to
  `CONFIG_DEVOTCHI_DEFAULT_SERVER_URL`. Set from the console (`server <url>`)
  or during BLE provisioning (custom endpoint `custom-data`, payload
  `server=<url>`). Shown on the `pairing`, `connecting` and About screens.
- **WebSocket**: `esp_websocket_client` to `<base>/ws` with
  `Authorization: Bearer <token>` (the token is never placed in the URL) and
  a 4096-byte buffer. `core/ws_reasm` rebuilds messages: the library reports
  `payload_offset`/`payload_len` per WebSocket *frame*, so a message is the
  concatenation of a text frame and its continuation frames up to the frame
  with `fin` set; ping/pong frames in between are ignored. The server's close
  code arrives as a data event with opcode 8 (two bytes, big-endian) and is
  attached to the link-down event; the HTTP status of a failed upgrade comes
  from the client's error event. Messages are parsed once with cJSON and
  dispatched on `type`.
- **TLS**: one helper (`tls_cfg`) configures both the WebSocket client and
  the HTTP client: the ESP-IDF certificate bundle by default, or one extra CA
  embedded at build time (`CONFIG_DEVOTCHI_TLS_EXTRA_CA` +
  `CONFIG_DEVOTCHI_TLS_EXTRA_CA_PATH`) for a private server.
- **Pairing**: flow A by default (protocol 9.2), run as HTTP jobs on the `net`
  task; flow B from the console. Errors are shown on the pairing screen.
- **WiFi provisioning**: BLE (NimBLE) through `network_provisioning`, security
  1, service name `DEVOTCHI-` + last two MAC bytes, a random 8-character
  proof-of-possession generated per session and shown on screen. Credentials
  are written to NVS only after the station got an IP address. A failed
  attempt resets the provisioning state machine so the phone can retry.
  While provisioning runs, the provisioning manager owns WiFi connection
  attempts; the app does not schedule retries of its own.
  Bluetooth memory is released when provisioning is not running.
  Re-provisioning (Settings > WiFi setup, console `wifi-setup`) reboots into
  provisioning and keeps the old credentials until new ones work.
- If NVS could not be initialised, WiFi is started with its own NVS use
  turned off, and a WiFi init failure is an application state shown on the
  About page, not an abort.
- Secrets (token, PSK, pairing codes, proof-of-possession) are never logged.

### 4.7 NVS compatibility

Partition `nvs` at 0x9000, size 0x6000, unencrypted: unchanged. The firmware
never erases the partition; if `nvs_flash_init` fails it runs with defaults,
shows the error on the About page and reports `"nvs":"error"` in `state`.

Namespace `devotchi`:

| Key | Type | Status | Meaning |
|---|---|---|---|
| `wifi_ssid` | string | existing, kept | Station SSID |
| `wifi_psk` | string | existing, kept | Station passphrase |
| `token` | string | existing, kept | Device API token |
| `room_id` | string | existing, kept | Room id (informational) |
| `server_url` | string | existing (unused until now) | Base URL, `ws://` or `wss://` |
| `pair_code` | string | existing, legacy | Never read or written again; left in place |
| `bk_token`, `bk_room`, `bk_url` | string | new | Backup of the oldest known pairing (see below and 4.10). `bk_url` holds the raw `server_url` value; an empty string means the key was absent (Kconfig default in effect) |
| `dev_name` | string | new | Device name from the server |
| `s_bright` | u8 | new | Brightness percent, default 75 |
| `s_dim_s` | u16 | new | Screen timeout base T in seconds, 0 = never, default 30 |
| `s_deep_min` | u16 | new | Deep sleep after N minutes on battery, 0 = never, default 20 |
| `s_haptic` | u8 | new | 0 off, 1 gentle, 2 full; default 2 |
| `s_led` | u8 | new | 0/1, default 1 |
| `s_batt` | u8 | new | Battery presence: 0 auto, 1 present, 2 absent; default 0 |
| `prov_req` | u8 | new | 1 = enter provisioning on next boot; cleared when provisioning starts |
| `s_pet`, `s_clock`, `s_clk_bri`, `s_24h`, `s_night` | | phase 2 | Selected pet and the clock settings (7.3) |
| `s_clicks` | | phase 2 | Button clicks: a short buzz (`press` pattern) on every press, u8, default 1 |

Token and room id are written together, `room_id` first and `token` last.
NVS has no multi-key transaction; `room_id` is informational and never used
for authentication, so a reset between the two writes is harmless.

Automatic backup: before the firmware overwrites or erases `token`,
`room_id` **or `server_url`**, and a token exists and `bk_token` is empty, it
copies `token`, `room_id` and the raw `server_url` value to the `bk_*` keys.
`pair-restore` writes them back; when `bk_url` is empty it erases the
`server_url` key so the Kconfig default applies again. `state` reports
`serverSource` (`nvs` or `default`) so a restore can be checked.

esp_wifi keeps its own copy of the station config in its NVS namespace; that
is left as it is.

### 4.8 Idle power stages

`power_fsm` (pure C, host-tested) decides the stage from timestamps and
conditions; the `power` component executes it.

| Stage | Display | Radio / CPU |
|---|---|---|
| `active` | Backlight at the brightness setting | WiFi power save MIN_MODEM. CPU held at full speed |
| `dim` | Backlight 10 %, or the clock face at its own level (below) | same; the clock face releases the CPU lock |
| `off` | Panel in sleep (SLPIN), backlight 0, LVGL task parked | Link kept alive. CPU may scale down. On battery: WiFi MAX_MODEM and automatic light sleep; on USB: MIN_MODEM, no light sleep |
| deep sleep | Everything off | Wake on any of the three buttons (ext1, any low). Cold boot |

IDF isolates every pad in automatic light sleep. The display, backlight,
motor, LED and charger status pads are exempt (`gpio_sleep_sel_dis`) and keep
their awake levels and pull-ups. A wake from `off` runs the full panel setup
(hardware reset, SLPOUT, orientation, colours, DISPON), not SLPOUT alone.

Timeouts, with T = the Screen timeout setting (15, 30 (default), 60, 120 s
or Never; Never keeps the stage at `active`):

| Transition | On battery | On external power |
|---|---|---|
| `active` -> `dim` | T | 2 x T |
| -> `off` | 2 x T | 10 x T |
| -> deep sleep | Deep sleep setting (default 20 min, or never) | `CONFIG_DEVOTCHI_PWR_USB_DEEP_MIN` (default 0 = never) |

Resting face (ux-flows 5, `power_fsm` output `show_clock`): the clock face
(40-42) replaces home in `dim` while the agent is idle (room mood `idle` or
`sleeping`, or no agent traffic for 5 minutes), nothing is pending, no card
is visible and Show clock is not Never; with Screen timeout Never it appears
after 120 s idle in `active`. Show clock = Always on USB power keeps it in
`dim` instead of `off` on external power. Its backlight is 10 % on battery
by day, the Clock brightness setting on external power by day, and 5 % at
night (22:00 to 07:00 with Night dimming on), when it draws the night
palette. Any button wakes it to home and the press is swallowed; agent
traffic turns a lit clock into home.

Going to sleep (91) shows for the last 10 s before an idle deep sleep; any
button cancels the sleep. Low-battery toasts (90) appear once each per
discharge at 15 % and 8 %.

Activity:

- **User activity** resets all timers and returns to `active`: any button
  event, an incoming `permission`, a `notify` with urgency >= 1, `identify`,
  console `btn`/`wake`, a change of the *debounced* external-power state, and
  these link transitions only: entering PAIRING or PROVISIONING, the first
  ONLINE after boot, and ONLINE -> OFFLINE (once per outage).
- Reconnect attempts, backoff timers and every other link state change are
  **not** activity. A device whose WiFi or server is unreachable still dims,
  turns its screen off and reaches deep sleep.
- **Agent traffic** (`status`, `mood`, `notify` of any urgency) does not wake
  the screen but restarts the deep-sleep timer, so the device stays reachable
  while an agent is working.
- Telemetry, heartbeats and `peers` are not activity.

External power is debounced: it is present when CHRG or STDBY was seen low
within the last 2 s. A charger without a battery pulses CHRG; the pulses must
not look like plugging and unplugging.

CPU frequency and locks (ESP-IDF power management, DFS 40..160 MHz):

- An `ESP_PM_CPU_FREQ_MAX` lock is held in `active` and `dim`, so rendering,
  JSON parsing and the console always run at full speed and frame times are
  comparable. It is released in `off`.
- An `ESP_PM_NO_LIGHT_SLEEP` lock is held unless the stage is `off`, the
  device is on battery, no USB host is connected and
  `CONFIG_DEVOTCHI_PWR_LIGHT_SLEEP` is set.
- The buttons use the button library's power-save mode: its polling timer
  stops while no button is pressed and a GPIO level interrupt (which is also
  the light-sleep wake source) restarts it. Nothing else configures GPIO
  wake-up for the button pins.
- In `off` the `ui` task waits for a notification instead of running LVGL
  timers, and the `pwr` task samples every 10 s.

Rules:

- A button event in `dim` or `off` (and the press that woke the device from
  deep sleep) only wakes the screen. It is not delivered to the screen, and
  button events are ignored until 300 ms after the wake and until all buttons
  are released.
- While a card or one of its menus is visible the stage stays `active`;
  while the request queue is not empty the stage never goes beyond `dim`, and
  the device never deep-sleeps.
- No deep sleep and no light sleep while a USB host is connected
  (`usb_serial_jtag_is_connected()`), during provisioning, or within
  `CONFIG_DEVOTCHI_PWR_BOOT_GRACE_S` (default 60) after boot. One exception to
  the boot grace is described under low battery below.
- Before deep sleep the WebSocket stop is requested and awaited for at most
  3 s, the panel is put to sleep, and backlight, motor, display reset and
  chip select are held at their inactive levels.
- Wake from deep sleep skips the splash screen, shows the pet immediately,
  reconnects WiFi using the stored channel and BSSID, and restores state from
  the server's replay after `register_ack`. The wake cause is read with
  `esp_sleep_get_wakeup_causes()`.

Low battery protection (only when discharging and a battery is present):

| Condition | Action |
|---|---|
| Filtered voltage below `CONFIG_DEVOTCHI_BATT_LOW_MV` (3500) | Coral battery glyph, telemetry `alert: battery_low` (the toasts follow the percent, above) |
| Below `CONFIG_DEVOTCHI_BATT_CRIT_MV` (3300) for 30 s | `lowbatt` screen for 5 s, final telemetry with `alert: battery_critical`, deep sleep, and a flag in RTC memory |

A button wake from a battery-protection sleep (RTC flag set) takes a burst of
five ADC readings before WiFi starts. If the median is still below the
critical threshold and no external power is present, the device shows
`lowbatt` for 3 s and sleeps again **without** waiting for the boot grace
period; otherwise it clears the flag and boots normally. The USB-host guard
still applies, and external power always cancels it, so a device on a cable
can always be reflashed.

### 4.9 Battery

- ADC1 channel 1, 12 dB, curve-fitting calibration; 32 averaged reads after 4
  discarded; x2 divider; calibration factor `CONFIG_DEVOTCHI_BATT_CAL_PERMILLE`.
- Filter: median of 5 samples, then an exponential filter.
- Percent from a LiPo open-circuit table with linear interpolation.
- Charger pins: levels are sampled once per second. CHRG edges are counted by
  a GPIO any-edge interrupt (capped at 50 per second) into a ten-slot,
  ten-second window, because a charger without a battery can pulse CHRG faster
  than any polling rate would show. External power = CHRG or STDBY seen low
  within the last 2 s.

| State | Condition | Displayed |
|---|---|---|
| `absent` | Setting says absent, or (auto) external power and at least 3 CHRG edges in 10 s | Plug glyph, `USB`, no percent |
| `full` | STDBY low, or CHRG low with at least 4150 mV for 10 min | 100 %, bolt |
| `charging` | CHRG low | Percent that never decreases, bolt |
| `discharging` | No external power | Percent that never increases |

On the bench board (USB, battery disconnected) the charger reports CHRG low
steadily at about 4.1 V, which is indistinguishable from a nearly full battery
on charge unless CHRG is seen toggling. The battery presence setting
(`s_batt`, console `batt present`) overrides the heuristic.

### 4.10 Debug console

The console runs on the native USB-Serial-JTAG port (the board's only
connector) and exists so that automated agents can drive and observe a real
device.

Framing:

- Host to device: one command per line, terminated by `\n` (`\r` ignored), at
  most 1024 bytes. No echo, no prompt, no escape sequences.
- Device to host: every console line starts with `@@`. Log lines never do.
  All output to the port (console lines and log lines) goes through one
  writer under one mutex, a whole line at a time, so a console line never
  appears in the middle of a log line.
- Every command produces zero or more payload lines followed by exactly one
  terminator line:
  - `@@OK <command>`
  - `@@ERR <command> <code> <message>` with code `unknown_command`, `bad_args`,
    `invalid_state`, `busy` or `failed`
- Payload lines: `@@JSON <one JSON object>`, or the screenshot block.
- `@@READY fw=<version> proto=2 reset=<reason>` is printed once when the
  console starts accepting commands after boot. It is a best-effort marker:
  after a reset or a deep-sleep wake the USB port re-enumerates and the line
  is usually gone before a host has reopened it. Tools detect readiness by
  sending `version` until it is answered; `version` and `state` carry the
  reset reason and uptime.
- `@@EVT <one JSON object>` lines are emitted asynchronously on application
  state, screen, link, request queue and power stage changes, for example
  `@@EVT {"evt":"screen","id":"approval"}`.

Screenshot block (`screenshot`): the pixels last flushed to the panel,
320x240, RGB565 little-endian, row-major from the top-left. The flush
callback mirrors every flushed area into a shadow framebuffer. The command
forces a refresh, copies the shadow into a second snapshot buffer while
holding the UI lock, computes the CRC of the snapshot, releases the lock and
only then sends the snapshot. Animations that keep drawing during the
transfer therefore cannot tear the image or invalidate the CRC.

```
@@SCREENSHOT BEGIN w=320 h=240 fmt=RGB565LE enc=base64 bytes=153600 crc32=1a2b3c4d
@@D <76 base64 characters = 57 bytes>
...
@@SCREENSHOT END lines=2695
@@OK screenshot
```

`crc32` is the IEEE CRC-32 of the raw 153600 bytes (equal to Python
`zlib.crc32`), 8 lowercase hex digits. Lines that do not start with `@@D `
inside the block are not part of the image.

Commands:

| Command | Effect |
|---|---|
| `help` | List commands |
| `version` | `@@JSON {"fw","idf","proto","deviceId","model","built","reset","uptimeS"}` |
| `state` | One `@@JSON` line: app state, screen, WiFi, WebSocket, server URL, pairing, mode, request queue, pet (selected, shown, source), stored pets (partition, slots, free), clock, power stage, battery, heap, UI frame times, NVS status, settings. Never contains the token or the passphrase |
| `screen` | `@@JSON {"id","page","texts":[...],"mood","statusBar":{...},"tabs":{...},"request":{...}}`: the current screen in machine-readable form |
| `ui demo <name> [variant]` / `ui demo off` / `ui tabs` | Show any screen or widget state with constant sample data without touching the app state (`ui demo help` lists the names); the button tabs |
| `screenshot` | Screenshot block |
| `btn <approve\|reject\|action> <press\|long\|hold MS>` | Inject a click, a long press (1.3 s, past both hold thresholds) or a hold of MS through the same raw down/up path as a hardware button, including the wake rule |
| `wake` | User activity without a button |
| `msg <json>` | Handle a protocol message as if it had been received from the server |
| `pair <CODE>` | Claim a flow B code on the configured server; stores token and room on success |
| `server [<url>]` | Show, or set and persist, the server base URL (`ws://` or `wss://`), then reconnect |
| `wifi [<ssid> <pass>]` | Show WiFi status, or try credentials; they are saved only after an IP address was obtained, otherwise the previous ones are restored |
| `wifi-setup` | Reboot into BLE provisioning (old credentials are kept until new ones work) |
| `reset-pairing` | Erase token and room id only |
| `pair-backup [--force]` / `pair-restore` | Copy token, room id and server URL to / from the backup keys |
| `preview <screen>\|off` | Show a screen with sample data without changing state: `pairing`, `provisioning`, `approval-low`, `approval-high`, `identify`, `settings` |
| `set [<key> <value>]` | List or change a setting |
| `fb list` / `fb play <pattern>` / `fb stop` | Feedback patterns; each step is reported as `@@EVT {"evt":"fb",...}` |
| `pet mood\|pose\|freeze\|react\|aux\|scale\|outline ...` | Pet rig control; `freeze` stops idle animation so screenshots are reproducible (`pet help` lists the arguments) |
| `pet list` / `pet use <id>` / `pet rm <id>` / `pet install <id> <rev> <size> <crc32> [select]` | Built-in and stored pets; `install` runs the checks of a server's `pet_cmd` and fetches the pack from the configured server |
| `clock set <epoch_s> <offset_min>` / `clock show day\|night\|off` | Set the time; force the clock face |
| `showcase on\|off\|<page>` | The showcase (refused while a request is waiting) |
| `settings open top\|quick\|<list>[/<row>]` / `settings close` | Open a Settings view (`clock/clock_brightness` opens the editor, `network/factory_reset` the confirm) |
| `batt` / `batt inject <mv> <chrg> <stdby>` / `batt inject off` / `batt present auto\|yes\|no` | Battery readings and overrides |
| `power` / `power stage <active\|dim\|off>` / `power dry-run on\|off` / `power wake-test battery` / `power sleep deep <wakeS> --force` | Power stage inspection and control. With dry-run on (default while a USB host is connected) a deep sleep decision is reported instead of executed |
| `log <none\|error\|warn\|info\|debug> [tag]` | Log level |
| `tasks` | Stack high-water marks |
| `reboot` | Restart |
| `factory-reset --yes-erase-wifi-and-pairing` | The only command that erases WiFi credentials. Never used by automation |

Host tool: `firmware/tools/devotchi_serial.py` (Python standard library;
Pillow for PNG) sends commands, waits for the terminator, prints JSON, waits
for `@@EVT` conditions, and saves screenshots as PNG after checking byte
count and CRC (retrying up to three times). It opens the port with plain
`os.open` and `termios` (raw mode, HUPCL cleared) and never changes the modem
lines, because the DTR/RTS sequence a serial library applies on open resets
the chip through the USB-Serial-JTAG bridge. A deliberate reset is a separate
option.

### 4.11 Flash layout

| Name | Type | Offset | Size |
|---|---|---|---|
| `nvs` | data/nvs | 0x9000 | 0x6000 |
| `phy_init` | data/phy | 0xf000 | 0x1000 |
| `factory` | app | 0x10000 | 3 MB |
| `pets` | data/nvs | 0x3F2000 | 0xE000 |

`nvs`, `phy_init` and `factory` are where phase 1 had them; phase 2 added
the `pets` partition at the end of the flash without moving anything (7.3).
OTA is not implemented: two OTA slots in 4 MB allow at most 0x1F0000
(2 031 616 bytes) per image, and the update path, rollback and signing are
a separate project. The application is built for size and kept at or below
**0x1E0000 = 1 966 080 bytes** (`devotchi.bin`; every build checks it, see
7.3) so that a later move to `otadata + ota_0 + ota_1` (which keeps `nvs`,
`phy_init` and `pets` where they are and needs one USB flash) stays
possible.

Flashing writes the bootloader (0x0), the partition table (0x8000) and the
application (0x10000). It never touches 0x9000..0xFFFF. `erase-flash` and
`--erase-all` are never used.

### 4.12 Host tests

`firmware/host_test` is a plain CMake project that compiles `components/core`
with the host gcc and runs the tests with `ctest`. It takes cJSON from
`managed_components` and Unity from `$IDF_PATH` when they exist, and
otherwise downloads pinned releases of both with CMake `FetchContent`, so it
builds on a fresh clone and in CI without ESP-IDF. Everything with
logic and no hardware lives in `core` so it is covered there: protocol,
WebSocket reassembly, text, URL parsing, request queue, button logic,
feedback sequencing, battery maths, power stages, pet poses, backoff, and for
phase 2 the card state machine (permissions, questions, plans), the
question/plan store, the clock, the Settings tree, the showcase, pairing
codes, the pet pack validator and model, and the pet install steps.
`test_pet_pack` compares the compiled-in packs with `pets/golden`, and
`test_petpack` runs `petpack.py check` on every pet and the tool's own
tests.

---

## 5. End-to-end flows

### 5.1 Permission request

```
Claude Code is about to ask for permission to run "rm -rf dist"
  -> PermissionRequest hook: POST /hook/event
  -> server formats the tool call, creates request R, sends `permission` to all consumers
  -> device wakes its screen, vibrates, shows the card, sends holding{R} and repeats it every 4 s
  -> user presses APPROVE
  -> device sends permission_response{R, granted:true}
  -> server replies allow to the hook and sends dismiss{R, answered, allow} to all consumers
```

If no consumer acknowledges within 3 s, the device stops sending heartbeats,
the device defers, or the hold time (30 s by default) ends, the hook gets
`{}` and Claude Code's own prompt decides. If the call is settled in the
terminal first, the server notices it from the next hook event of that
session and dismisses the request on the device.

### 5.2 Status

```
PostToolUse hook -> POST /hook/event -> status{msg, mood:working, project} -> consumers
MCP show_status  -> producer WebSocket -> status -> consumers
```

The usage limit is shown as rest, not as an error (protocol 8.5):

```
StopFailure{error:rate_limit}        -> notify{usage_limit, mood:sleeping}  -> the pet yawns and sleeps
Notification quota_auto_resume_fired -> notify{usage_resumed, mood:working} -> the pet wakes up
Notification quota_auto_resume_stale -> notify{needs_input}                 -> press Enter in the terminal
```

While a session rests, its idle prompts are not forwarded. Devotchi only
reacts; Claude Code itself decides whether and when the task continues.

### 5.3 First-time setup

1. `devotchi start --local --lan` (or a running server) and `devotchi setup`.
2. Power the device; provision WiFi over BLE with the code on its screen.
3. The device shows a pairing code; run `devotchi pair <CODE>`.

---

## 6. Not built

A phone app, BLE as a message transport, OTA updates, mDNS discovery, a pixel
simulator of the device in the dashboard, activity history and auto-approval
modes are not part of the system. They are tracked in `TODO.md` / `IDEAS.md`.

---

## 7. Phase 2

Phase 2 adds questions, plans, richer decisions, a clock face, pet packs, a
showcase mode and a redesigned device UI. The look and the flows are defined
in `docs/design/` (`design-system.md`, `ux-flows.md`, `pet-animations.md`,
renders in `docs/design/renders/`); the wire format in `docs/protocol.md` 14.
This section records the engineering decisions; all of it is implemented.

### 7.1 Server and client

- `PermissionManager` handles three request kinds (`permission`, `question`,
  `plan`) with one state machine. `SKIPPED_TOOLS` becomes an eligibility check
  (protocol 14.4, 14.5). The original `tool_input` and the usable
  `permission_suggestions` entry are kept on the pending request; consumers
  send only indexes and choice names, and the reply is built from the stored
  input (`hookReply` in `routes/hooks.ts`, one pure function, pinned by tests
  that compare the exact JSON of every reply in protocol 14.3 and 14.4).
- Frames are built per consumer from its `caps` (`Conn.caps`); a request is
  replayed in the shape that fits the consumer.
- Risk rules gain a short `reason` (40 bytes); `formatToolCall` returns
  `cmd`, `desc`, `reason`, `cut` next to the phase-1 fields.
- Session grants: `deriveGrant` (pure) implements rules 1-8 of protocol 14.2.
  Prefix rules come from an allowlist of command families
  (`SESSION_PREFIX_FAMILIES`), never from a denylist alone; a `cut` request
  has no grant.
- Plans: the summariser marks every lossy frame with `cut`. A device or sim
  may approve a `cut` plan only with manual edit approval; "accept all edits"
  needs the complete plan (protocol 14.5).
- Switches: `DEVOTCHI_QUESTIONS`, `DEVOTCHI_PLANS`, `DEVOTCHI_SESSION_GRANTS`
  (all default on). Room setting `timeZone`.
- Pets: one source directory, `pets/` at the repository root, feeds both
  the firmware and the server (how to add a pet: `pets/README.md`). The
  server build runs `scripts/build-pets.mjs` after `tsc`: it encodes every
  `pets/<id>.pet.json` (names starting with `_` are skipped) with the shared
  codec into `dist/pets.json` (generated, not committed), the ids of
  `pets/builtin.txt` first in the firmware's order and flagged `builtin`. The
  Docker image copies `pets/` for this step. Room uploads live in the `pets`
  table (schema version 4). The codec (`packages/shared/src/petpack.ts`)
  validates, encodes and decodes; it must reproduce the golden vectors in
  `pets/golden/` that the firmware tool also produces, and a shared test
  checks that its pose table matches `petpack.py`'s. `renderPetSvg`
  (`pet-render.ts`) draws a pack as SVG for the dashboard and for
  `pnpm run pet-sheet`.
- Pet routes (protocol 14.8): `GET /api/pets` (catalog, then the room's),
  `GET /api/pets/:id/pack`, `POST /api/pets` (pack or JSON source),
  `DELETE /api/pets/:id`, `POST /api/devices/:id/pet` (sends `pet_cmd`).
  Re-uploading identical bytes is a no-op (200); a changed pack under a
  stored id needs a higher `rev` and does not count against the 16 per room.
  Rate limits per token: 120 reads, 30 writes and device commands per
  minute; `pets` messages 30 per minute per socket. A device's `pets` state
  is kept in memory, so `GET /api/devices` shows it while the device is
  online. The CLI's `devotchi pets` (list, add, rm, send, use) confirms
  `send` and `use` by polling `GET /api/devices`, because REST does not carry
  `pets.result`.
- `devotchi sim` declares all caps by default (`--caps` narrows them), can
  answer questions and plans (`--answer`, `--plan`, `--decide <choice>`,
  `--extend`) and installs and selects pets like a device (its built-ins are
  the catalog's `builtin` pets), so server tests and firmware-free
  end-to-end tests cover the flows.
- Dashboard: question and plan cards, the decision menu (same rows, plus the
  full text from `GET /api/room/requests/:id`), a Pets panel (catalog, room
  uploads, per-device pets, "Send to device", "Use"), the time zone setting;
  see 3.3.

### 7.2 Pet packs

A pet is data (`docs/design/pet-animations.md` 2). One binary format is used
for the compiled-in pets, the stored pets and the transfer.

**Source and tools.** `pets/<id>.pet.json` is the editable source.
`firmware/tools/petpack.py` (Python, no dependencies) and
`packages/shared/src/petpack.ts` both turn it into the binary pack; the bytes
must be identical (`pets/golden/<id>.pet` and its CRC are committed and both
test suites compare against them). The compiled-in pets are the ids of
`pets/builtin.txt`, in picker order, the first the default. They are not
committed as C: the CMake configure step (`firmware/tools/pet_builtins.cmake`,
in the IDF build and the host tests) runs `petpack.py builtins` and compiles
the generated `pet_builtins.c` / `.h` (`pet_builtins[]`, `PET_BUILTIN_COUNT`,
`PET_BUILTIN_DEFAULT`, each pack with the source's optional `tagline` for
the picker) from the build directory. `petpack.py check` validates a source,
compares it with its golden pack and lints it (contrast and mood colours).
Recipe: `pets/README.md`.

**Binary layout, format 1** (little endian; coordinates are int8 body units at
rig scale 16/16 with the body centre at 0,0; at most 2048 bytes):

| Part | Bytes | Content |
|---|---|---|
| Header | 32 | `"DPET"`, `fmt` u8 = 1, `rev` u8 (1..255), `size` u16 (whole pack with CRC), `id` char[8] (`[a-z0-9]{1,8}`, NUL padded), `name` char[12] (printable ASCII, NUL padded), `flags` u8 (bit 0: palette is base + shifts; bit 1: glow palette, the body keeps `base` and the mood colours go to the `mood` role; never both; other bits 0), `n_parts` u8 (1..28), `n_over` u8, `n_osc` u8 |
| Palette | 56 | `base`, `accent`, `cream`, `sclera` (RGB each), then 11 mood entries of 4 bytes in `proto_mood_t` order: table and glow mode `R,G,B,0`; shift mode `R,G,B,t` = mix the base towards RGB by t/255 |
| Face | 12 | `eye_style` (0 round, 1 slit, 2 dot, 3 ring), `mouth_set` (0 plain, 1 snout), `brows` (0/1), `eye_dx` (half the eye spacing), `eye_y`, `mouth_y`, `mouth_hw`, `sleep_drop` (px the head sinks asleep), `acc_mask` (bit per `pet_accessory_t` the pet replaces with its own parts), 3 reserved (0) |
| Aux poses | 44 + 20 | `int8 aux[4]` for each of the 11 moods, then for pat, poke, dizzy, wake, attention |
| Face overrides | 4 x `n_over` | `mood` u8, `channel` u8 (format-1 channel number, table below), `value` i16: replaces one channel of the shared pose table for this pet |
| Oscillators | 4 x `n_osc` | `mood` u8 (0..10; 16..20 = reactions), `aux_wave` u8 (bits 0-1 aux channel, bits 2-3 wave: 0 sine, 1 follows the bob, 2 follows the scan leg, 3 jitter), `amp` i8, `period` u8 (x 50 ms): motion added to an aux channel while that mood shows |
| Parts | variable | Back to front. `kind` u8 (bits 0-1 shape: 0 rrect, 1 line, 2 tri; bits 2-3 layer: behind, body, head, front; bits 4-6 number of drivers 0..4; bit 7 mirrored: drawn again at -x with x-moves negated), `role` u8 (bits 0-3 colour role: body, dark, light, cheek, accent, accent-dark, cream, ink, white, flame, surface, fog, yellow, mood, night; bit 4 hidden in outline mode; bit 5 has an anchor), `anchor` u8 only when bit 5 is set (index of an earlier line part; this part is translated by that part's last point), geometry (rrect: `cx, cy` i8, `w, h, r` u8; line: u8 with bits 0-2 point count 2..4 and bits 3-7 width, then the points; tri: 3 points), then 2 bytes per driver: `op` u8 (bits 0-1 aux channel; bits 2-3 op: 0 move x, 1 move y, 2 show when aux != 0, 3 show when aux == k; bits 4-6 point index, 7 = the whole part, or k) and `scale` i8 (sixteenths of a pixel per aux unit; move only) |
| Trailer | 4 | CRC-32 (IEEE, as zlib) of everything before it |

**Numbers fixed by format 1.** These are part of the wire format, not of any
C enum; they are append-only, a value outside the table makes the pack
invalid, and changing a meaning needs a new `fmt`. `core/pet_pack.h` defines
them as `PET_PACK_CH_*`, `PET_PACK_MOOD_*`, `PET_PACK_ACC_*` and
`_Static_assert`s that the firmware's own enums and the `pet_pose_t` channel
table agree (a firmware that reorders an enum must map, not renumber).

| What | Numbers |
|---|---|
| Mood | 0 happy, 1 sad, 2 excited, 3 anxious, 4 sleeping, 5 angry, 6 proud, 7 idle, 8 focused, 9 working, 10 thinking |
| Reaction (oscillator `mood`; order of the aux poses) | 16 pat, 17 poke, 18 dizzy, 19 wake, 20 attention |
| Pose channel | 0 `eye_open`, 1 `eye_size`, 2 `pupil_size`, 3 `pupil_dx`, 4 `pupil_dy`, 5 `brow_angle`, 6 `mouth_curve`, 7 `mouth_open`, 8 `bob_amp_px`, 9 `bob_period_ms`, 10 `blink_min_ms`, 11 `blink_max_ms`, 12 `jitter_px`, 13 `accessory`, 14 `glance`, 15 `lid`, 16 `brow_l`, 17 `brow_r`, 18 `brow_lift`, 19 `mouth_dx`, 20 `mouth_w` |
| Accessory (value of channel 13, bit number in `acc_mask`) | 0 none, 1 zzz, 2 sweat, 3 tear, 4 sparkles, 5 dots, 6 tongue |
| Colour role | 0 body, 1 dark, 2 light, 3 cheek, 4 accent, 5 accent-dark, 6 cream, 7 ink, 8 white, 9 flame, 10 surface, 11 fog, 12 yellow, 13 mood, 14 night |
| Eye style | 0 round, 1 slit, 2 dot, 3 ring |
| Palette mode (`flags` bits 0-1) | 0 table, 1 shift, 2 glow |

**Glow palette, `mood` and `night` roles, ring eyes** (appended to format 1 with Devo
rev 3; `fmt` stays 1 because no existing number changed its meaning). In a
table or shift palette the body takes the mood colour and `mood` is the same
colour as `body`. In a glow palette the body, and with it `dark`, `light`,
`cheek` and the lids, keeps `base` in every mood, and only `mood` parts take
the mood's table colour (Devo's antenna ball and chip light). A ring
eye is a round eye with an ink ring 1/7 of the eye size wide inside the
sclera, a pupil of 60 % of a round eye's radius and no glint. A `night`
part has no fill colour: it is left out of the filled pet and drawn only in
outline mode (the night clock), so a pet whose overlapping shapes would
show inner lines there marks them `outline: false` and traces its silhouette
with `night` lines, at no cost to a normal frame. Not a format number but
a rule of the rig every renderer follows: on a body whose luma
(54 R + 183 G + 19 B) / 256 is under 64, the face lines (mouth, brows,
closed, `^` and spiral eyes, dot pupils) take the pack's `cream` instead of
pet ink, and the lid edge is the `light` shade instead of `dark`
(`pet_pack_dark()`); no body colour of Mochi, Ember or Sprout is that dark.
A device whose
firmware predates these numbers refuses such a pack with `format`, as it
does for any number outside its tables.

`pet_pack_validate()` (`core`, host-tested with truncated, oversized and
random input) checks magic, `fmt`, `size`, CRC, every count and every offset
before anything is read, rejects non-zero reserved bits, and never trusts a
length it has not checked. The face (eyes, lids, brows, mouth, blink, glance,
scan, accessories, the five reactions) is drawn by the shared rig for every
pet. Small bitmaps are not part of format 1; a later format number adds them,
and a device rejects formats it does not know (`error: "format"`).

A change to this table changes the Python tool, the TypeScript codec and
the golden vectors in the same commit.

This replaces the storage note in `pet-animations.md` 2 (four slots as blobs
in the main NVS, 1.4 kB per pack, one protocol frame): packs travel over
HTTP, may be 2048 bytes, and live in their own partition.

**Which pets a device has.** Devo (the ghost, signature pet and default),
Mochi (the square pet with an antenna) and Ember (a small dragon) are
compiled in (524, 344 and 546 bytes); Sprout is a catalog pet a dashboard
can send. Up to **8 more** live in the `pets`
partition; the server offers its catalog plus up to 16 uploads per room, and
the dashboard sends one with "Send to device" (protocol 14.8). Settings > Pet lists built-ins, stored pets and a "More
pets" page that points to the dashboard. The selected id is the NVS key
`s_pet` (string, default `PET_BUILTIN_DEFAULT`, `devo`); a stored pet that
fails validation at boot is skipped and the default is used.

**Install order (crash safety).** 1) download into RAM and run every check of
protocol 14.8; 2) write the blob (`nvs_set_blob` + `nvs_commit`; NVS keeps the
old value of the key until the new one is complete, so a reset here leaves
either the old pack or the new one); 3) read the blob back and validate it
again; 4) only then write `s_pet` when the command asked to select. If step 3
or 4 fails the store goes back to how it was (a fresh id is removed, an
existing pack is written back from a copy taken before step 2) and the device
reports `storage`, so a failed install changes nothing. A reset between
2 and 4 leaves the new pet installed and the old selection in force. `s_pet`
never names a pack that was not read back successfully. A `pets` partition
that fails `nvs_flash_init_partition` (for example random bytes) is erased by
label once and initialised again; the main `nvs` is not touched and the
device runs with the built-in pets if the second attempt fails too.

### 7.3 Flash layout (partition decision)

| Name | Type | Offset | Size | |
|---|---|---|---|---|
| `nvs` | data/nvs | 0x9000 | 0x6000 | unchanged, never erased |
| `phy_init` | data/phy | 0xf000 | 0x1000 | unchanged |
| `factory` | app | 0x10000 | 0x300000 | unchanged |
| (free) | | 0x310000 | 0xE0000 | |
| (reserved for `otadata`) | | 0x3F0000 | 0x2000 | not in the table |
| `pets` | data/nvs | 0x3F2000 | 0xE000 | new: second NVS partition, namespace `pets`, one blob per stored pet (key = pet id) |

Decisions:

- **Stored pets get their own partition.** The main `nvs` has six 4 kB pages
  for WiFi, PHY calibration, the pairing and the settings, and it may never be
  erased; pet blobs there would compete with the pairing for space and could
  not be recovered from corruption. The `pets` partition can be erased by the
  firmware (`nvs_flash_erase_partition("pets")`, by label, only when its own
  init fails) without touching anything else. Losing it loses downloaded
  pets, nothing more.
- **NVS, not a file system.** Blobs of at most 2 kB with a CRC of their own
  need no directory tree; NVS brings wear levelling and atomic replace and
  adds no component. 0xE000 is 14 pages (13 usable, about 50 kB): eight packs
  of 2 kB use a third of it.
- **The factory partition is not shrunk and nothing moves.** A new partition
  table is written by a normal `idf.py flash` (0x8000); the application stays
  at 0x10000 and `nvs`/`phy_init` are neither moved nor erased. A device still
  running the old table has no `pets` partition: the firmware then reports
  `slots: 0` and offers the built-in pets only.
- **OTA stays possible.** The `pets` partition sits at the very end, with
  0x2000 left free in front of it. A later OTA layout replaces `factory` by
  `ota_0` 0x10000 + 0x1F0000 and `ota_1` 0x200000 + 0x1F0000 and adds
  `otadata` at 0x3F0000; `nvs`, `phy_init` and `pets` keep their offsets. The
  price is the one already stated in 4.11: the application must fit a
  0x1F0000 slot (2 031 616 bytes), and the switch needs one USB flash.
- **Size limit, enforced.** `DEVOTCHI_APP_MAX_BYTES` = 0x1E0000 =
  **1 966 080 bytes** (64 kB of headroom under the slot). A post-build step
  of the firmware project (`firmware/tools/check_app_size.cmake`, run by a
  custom target `check_app_size` in `ALL` that depends on
  `gen_project_binary`) compares the size of `build/devotchi.bin` with it, prints both numbers and
  fails the build above the limit.

Other NVS keys added in namespace `devotchi` (all optional, defaults apply
when absent): `s_pet` (string), `s_clock` (u8: 0 when resting, 1 always on
USB power, 2 never; default 0), `s_clk_bri` (u8 percent, default 30),
`s_24h` (u8, default 1), `s_night` (u8, default 1).

### 7.4 UI implementation in LVGL

- **Theme module** `ui/ui_theme.{h,c}`: the palette of design-system 2 as
  named colours (`UI_C_INK`, `UI_C_CREAM`, ...), the four text styles, radii
  and spacing as constants, and shared `lv_style_t` objects created once
  (surface, well, row, focused row, chip, tab). Screens use only these. The
  phase-1 colours and fonts are removed in the same change.
- **Fonts** are generated with `lv_font_conv` (`npx lv_font_conv@1.5.3`, run
  by `firmware/tools/gen_fonts.sh`, not by the build) from the TTFs in
  `docs/design/fonts` and committed as C files in `ui/fonts/`:
  `display` Figtree Bold 64 (digits, colon, the pairing letters; 2 bpp if 4
  bpp passes 20 kB), `title` Figtree Bold 24 (ASCII), `body` Figtree Medium
  18, `small` Figtree Medium 14 and `mono` JetBrains Mono Medium 14 (the
  device charset of protocol 14.1), all 4 bpp. Text that did not come from
  the firmware itself (questions, plan titles, project names, device names)
  is never set in `title` or `display`, which lack the Latin-1 glyphs; it uses
  `body`, `small` or `mono`. No compression, with kerning
  for Figtree. Budget: 100 kB for all fonts; Montserrat 14/18/28, Unscii 16
  and `ui_font_mono_13` are dropped. Icons are drawn with `lv_line`/`lv_arc`
  or come from one small symbol font (design-system 7), never from images.
- **Text** shown on screen passes `text_sanitize_device()` (device charset,
  UTF-8 in and out) instead of `text_sanitize_ascii()`.
- **Shared widgets** (`ui/widgets/`): status bar, button tabs with the hold
  grammar (three objects on the top layer, set per screen from a table),
  list with a moving focus bar, code well with pages, countdown bar, chip
  with risk bars, toast / receipt strip. Screens are ported one mockup at a
  time and compared with the render of the same name.
- **Screens stay "create once, update in place"** (CONVENTIONS, LVGL). No
  screen transition animations; only tabs, toasts and the focus bar move.
- **Buttons.** `btn_fsm` takes raw down/up and a tick and applies the
  threshold the current screen asked for per button: none, navigation hold
  (600 ms, fires at the threshold) or commit hold (1200 ms, reports progress,
  fires at the end, `BTN_CANCELLED` on early release). The driver's fixed
  long-press event is no longer used. Arming delays reuse the swallow logic
  ("armed when all buttons are up and N ms passed").
- **Frame budget.** Two DMA draw buffers of 40 lines so LVGL renders during
  the flush; per-part invalidation in the pet; at most 170x170 px invalidated
  per frame at 30 fps; the About diagnostics page and `ui_get_stats()` report
  frame time. A rounded fill costs a masked blend per row, so the pet does
  not draw the rows of a shape that a later plain fill covers from edge to
  edge (the lower arc of Devo's domes under its skirts; the pixels are the
  same). Target: average frame under 20 ms on home with Devo, under
  33 ms with Ember (else its wing flap runs at 15 fps). LVGL heap stays at
  64 kB; the internal heap low-water mark must not fall below 40 kB with all
  screens created.
- **Pet rig.** `pet_view` draws from a decoded pack: every part is an item
  (filled or ringed rounded rect, polyline, triangle) drawn back to front in
  the draw event of one object per pet; each frame rebuilds the item list
  from the pack, the pose and the aux channels and invalidates only the
  items that changed, as at most a few merged rectangles. One object per pet
  instead of one per part keeps Ember (about 60 shapes) inside the LVGL heap
  and lets outline mode restyle every shape. Geometry is multiplied by the
  rig scale n/16 (15 home, 12 picker, 10 going to sleep, 9 clock); outline
  mode for the night clock.
  The pose table, tween, blink, glance and scan stay in `core/pet_pose`,
  extended by the channels of pet-animations 1 and the per-pet overrides.

### 7.5 Requests on the device

- `reqq` keeps its four entries; an entry has a kind. Question and plan
  bodies live in a separate static store with two slots (PSRAM, allocated at
  init); a third is not named in `holding`.
- Card rules (ux-flows 3.4) live in `core` as a pure state machine
  (`card_fsm`: pages seen, arming, hold, menu cursor, question answers,
  review) with host tests for every row of the button table; the screens only
  draw its state.
- While a card or one of its menus is visible `power_fsm` holds the stage at
  `active` (new input `card_visible`).
- Receipts come from the device's own choice or from `dismiss`
  (`reason`, `by`, `choice`).

### 7.6 Clock face and time

- Time: `register_ack`/`time` set the system clock (`settimeofday`, UTC) and
  the offset; the RTC keeps it through deep sleep, a power-on has no time
  until the first registration. `core/clock` (pure) turns epoch + offset into
  the strings and decides day or night (22:00 to 07:00 when Night dimming is
  on). Without a valid time the clock face shows the sleeping pet and no
  digits.
- The clock is the face of the `dim` stage (ux-flows 5): shown when the stage
  is `dim`, nothing is pending and the agent is idle (room mood `idle` or
  `sleeping`, or no agent traffic for 5 minutes), unless Show clock is Never.
  `power_fsm` gains the inputs for the dim levels (battery 10 % day / 5 %
  night; external power: Clock brightness day / 5 % night) and "keep `dim`
  instead of `off` on external power" (Show clock = Always on USB power).
  Deep-sleep rules do not change.
- The clock screen runs the pet at 9/16 scale and 10 fps; the night face
  draws five glyphs and the outline pet only.

### 7.7 Showcase

A local mode of `app_flow` (protocol 14.7): its own menu and pages, sample
cards rendered by the real card screens from constant data with the id
`sample`, a `sample` flag that routes every card outcome to a receipt instead
of the link. The showcase cannot be entered while `reqq` holds a real request.
A real request ends the showcase before it is shown and sets the
10 s guard of ux-flows 8. Nothing is stored.
