# FEMRO — Decentralized Multi-Bot Warehouse & ESP32 Control System

A decentralized warehouse robot fleet system built on **MQTT**, a **Python Web Dashboard**, **Simulated Bots**, and a real **ESP32 + L298N 4-Wheel Robot**. Bots autonomously bid on pickup/dropoff jobs using battery level and Manhattan distance, track fleet health, and support live manual driving and over-the-air grid calibration from the browser.

---

## Features

- **Decentralized Job Bidding:** Bots hear jobs on `warehouse/jobs`, score themselves (`battery * 1.0 - distance * 5.0`), skip jobs if a healthy peer scores higher, and claim work on `warehouse/job_claim`.
- **Automatic Fault Takeover & Low-Battery Return:** Bots with battery `<= 10%` stop bidding, emit a `low_battery` alert, and return to the charger at `(0, 0)`. Peer heartbeats time out after `3.0 s`.
- **Live Web Dashboard (`http://127.0.0.1:8080`):**
  - **Interactive Warehouse Grid:** Live SVG map showing Charger `(0, 0)`, pickup items, dropoff zones, active job routes, and all online/offline bots.
  - **Flexible Job Dispatch:** Send jobs via dropdowns (`item a/b` → `zone 1/2/3`), **custom coordinates** `(px, py) → (dx, dy)`, or text commands (`send item a to zone 3`).
  - **Game-Style Manual Motor Test:**
    - **Keyboard (`W/A/S/D`):** Hold to drive continuously (with a `1500 ms` safety watchdog); release to stop immediately.
    - **Smooth Combo Turns:** Hold `W+D` / `W+A` / `S+D` / `S+A` for smooth arc turns (inner wheels stop), or `A` / `D` alone to spin in place.
    - **PWM Speed Control:** Adjust speed (`80–255`) with `↑` / `↓` arrow keys or the Speed box; `Space` stops immediately.
    - **On-Screen D-Pad:** Separate `F/B` and `L/R` duration (`ms`) boxes for timed button pulses.
  - **Learn Grid Step & Turn (OTA Calibration):** Hold **`Hold: Drive (0,0) → (0,1)`** or **`Hold: Turn 90°`** on the dashboard to teach the ESP32 exact timing for 1 grid cell and 90° turns. Saved in ESP32 flash (`Preferences`) so it persists across reboots.
  - **Filtered Event Log & CSV History:** Live UI log without `bot_status` heartbeat spam, plus full MQTT logging to `femro_log.csv`.
- **Hybrid Real + Simulated Fleet:** Run real ESP32 robots alongside `sim_bot.py` instances on the same MQTT broker.

---

## Project Structure

| File | Purpose |
| :--- | :--- |
| [dashboard.py](dashboard.py) | Local HTTP server (`127.0.0.1:8080`) + MQTT bridge + `femro_log.csv` logger |
| [dashboard.html](dashboard.html) | Browser UI for fleet map, job dispatch, manual driving, and calibration |
| [esp32_bot/esp32_bot.ino](esp32_bot/esp32_bot.ino) | ESP32 firmware (Wi-Fi, MQTT, bidding, L298N PWM motor control, flash calibration) |
| [sim_bot.py](sim_bot.py) | Python simulated bot for multi-bot testing without extra hardware |
| [server.py](server.py) | Minimal CLI-only job dispatcher and CSV logger (alternative to `dashboard.py`) |
| [femro.conf](femro.conf) | Mosquitto broker config (`listener 1883`, `allow_anonymous true`) |
| `femro_log.csv` | Auto-generated timestamped log of all MQTT events |

---

## Warehouse Map & Bidding Logic

Default map coordinates in [dashboard.py](dashboard.py) and [server.py](server.py):

| Name | Coordinates | Role |
| :--- | :--- | :--- |
| `charger` | `(0, 0)` | Charging station |
| `item a` | `(0, 1)` | Pickup node |
| `item b` | `(0, 5)` | Pickup node |
| `zone 1` | `(4, 1)` | Dropoff zone |
| `zone 2` | `(4, 3)` | Dropoff zone |
| `zone 3` | `(4, 5)` | Dropoff zone |

- **Score formula:** `score = battery * 1.0 - (|x - px| + |y - py|) * 5.0`
- **Tie-breaker:** Lower `bot_id` wins if scores are equal.

---

## MQTT Topics

| Topic | Direction | Payload Example |
| :--- | :--- | :--- |
| `warehouse/jobs` | Dashboard/Server → Bots | `{"px": 0, "py": 1, "dx": 4, "dy": 3, "job_id": 1}` |
| `warehouse/job_claim` | Bot → All | `{"job_id": 1, "bot_id": 3}` |
| `warehouse/delivery_done` | Bot → All | `{"job_id": 1, "bot_id": 3}` |
| `warehouse/bot_status/<id>` | Bot → All (1 Hz) | `{"bot_id": 3, "x": 0, "y": 1, "battery": 98.0, "state": "idle", "step_ms": 800, "turn_ms": 450}` |
| `warehouse/bot_alert/<id>` | Bot → Dashboard | `{"bot_id": 3, "alert": "low_battery", "battery": 10.0}` |
| `warehouse/manual` | Dashboard → Bot | `{"cmd": "F"|"B"|"L"|"R"|"FL"|"FR"|"BL"|"BR"|"S"|"SPEED", "bot_id": 3, "ms": 800, "speed": 255}` |
| `warehouse/calibrate` | Dashboard → Bot | `{"action": "start_forward"|"stop_save_step"|"start_turn"|"stop_save_turn"|"test_step"|"test_turn"|"set"|"set_pose", "bot_id": 3}` |

---

## Hardware Wiring (DOIT ESP32 DEVKIT V1 + L298N)

### 1. ESP32 → L298N Control Pins

| ESP32 Pin | L298N Pin | Function |
| :--- | :--- | :--- |
| **`D25`** | **`ENA`** | Left motors PWM speed (outer signal pin) |
| **`D18`** | **`IN1`** | Left motors direction A |
| **`D19`** | **`IN2`** | Left motors direction B |
| **`D21`** | **`IN3`** | Right motors direction A |
| **`D22`** | **`IN4`** | Right motors direction B *(skip `RX0` and `TX0` between `D21` and `D22`)* |
| **`D26`** | **`ENB`** | Right motors PWM speed (outer signal pin) |
| **`GND`** | **`GND`** | **Common ground (required)** |

### 2. Motors → L298N (4-Wheel Car)
- **Left Front + Left Rear** (wired in parallel) → `OUT1`, `OUT2`
- **Right Front + Right Rear** (wired in parallel) → `OUT3`, `OUT4`

### 3. Power Supply
- **Motor Battery:** `7.4V – 11.1V` Li-ion pack (2S or 3S, **with BMS recommended**, `≥ 2A`) → L298N `12V (VMS)` and `GND`. Keep the `5V_EN` jumper ON.
- **Untethered ESP32 Power (without PC USB):**
  - *Easiest:* Power ESP32 via a **USB power bank** (keep `ESP32 GND ↔ L298N GND` connected).
  - *Single battery:* Use a **5V buck converter** (battery → buck `5V` → `ESP32 VIN`), or L298N `5V → ESP32 VIN` with a **470 µF – 1000 µF capacitor** across `VIN` and `GND` to prevent Wi-Fi brownouts. *(Unplug `VIN` before flashing via USB.)*

---

## Setup & Quick Start

### 1. Prerequisites
- **Python 3.10+** and `paho-mqtt`:
  ```powershell
  pip install paho-mqtt
  ```
- **Eclipse Mosquitto** installed (e.g., `winget install EclipseFoundation.Mosquitto`).
- **Arduino IDE 2.x** with:
  - Board package: **`esp32` by Espressif Systems** (`DOIT ESP32 DEVKIT V1`)
  - Libraries: **`PubSubClient`** (Nick O'Leary) and **`ArduinoJson`** (v7+, Benoit Blanchon)

### 2. Network & Firewall (One-Time on Windows)
1. Connect your PC and ESP32 to the same **2.4 GHz** Wi-Fi network.
2. Find your PC's Wi-Fi IPv4 address with `ipconfig`.
3. Allow TCP port `1883` in Windows Firewall (Administrator PowerShell):
   ```powershell
   New-NetFirewallRule -DisplayName "Mosquitto MQTT 1883" -Direction Inbound -Protocol TCP -LocalPort 1883 -Action Allow
   ```
4. If Mosquitto's Windows background service is running on `127.0.0.1:1883`, stop it (Administrator PowerShell):
   ```powershell
   net stop mosquitto
   ```

### 3. Configure & Flash the ESP32
1. Open [esp32_bot/esp32_bot.ino](esp32_bot/esp32_bot.ino) in Arduino IDE.
2. Update `WIFI_SSID`, `WIFI_PASSWORD`, `MQTT_BROKER` (your PC's IPv4), and `BOT_ID`.
3. Select **Board:** `DOIT ESP32 DEVKIT V1`, select your `COM` port, and click **Upload**.

### 4. Run the System
Open separate terminals in this folder:

1. **Start MQTT Broker:**
   ```powershell
   mosquitto -c femro.conf -v
   ```
2. **Start Dashboard** *(make sure `BROKER` in [dashboard.py](dashboard.py) matches your PC's IPv4 or `127.0.0.1`)*:
   ```powershell
   python dashboard.py
   ```
3. *(Optional)* **Start Simulated Bots:**
   ```powershell
   python sim_bot.py 1 0 3
   python sim_bot.py 2 0 7
   ```
4. Open **http://127.0.0.1:8080** in your browser.

---

## Troubleshooting

- **ESP32 stuck at `Connecting to WiFi...`:** ESP32 only supports **2.4 GHz** Wi-Fi (not 5 GHz). Use WPA2-Personal and avoid special characters/curly apostrophes in the SSID.
- **`MQTT failed (rc=-2)`:** Check that `MQTT_BROKER` matches `ipconfig` Wi-Fi IPv4, `mosquitto -c femro.conf -v` is running, and port `1883` is allowed in Windows Firewall.
- **ESP32 connects in Mosquitto but doesn't show on Dashboard:** Stop the background Windows `mosquitto` service (`net stop mosquitto`) or point `BROKER` in [dashboard.py](dashboard.py) to the same IP as the ESP32.
- **Motors spin immediately when idle:** Check that `IN4` isn't plugged into `RX0` or `TX0` (skip both between `D21` and `D22`) and `ESP32 GND` is wired to `L298N GND`.
- **`W/A/S/D` highlights text instead of driving:** Click an empty dark area of the dashboard (not inside an input box), press `Esc` to close any Find bar, and in Firefox disable *"Search for text when you start typing"*.
