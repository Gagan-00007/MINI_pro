# usage: python dashboard.py
# Replaces (or runs alongside) server.py and serves a web dashboard on http://127.0.0.1:8080
import csv
import json
import os
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import paho.mqtt.client as mqtt

BROKER = "192.168.0.5"
MQTT_PORT = 1883
HTTP_HOST = "127.0.0.1"
HTTP_PORT = 8080
BOT_OFFLINE_SEC = 5.0
CHARGER = (0, 0)

# Warehouse map: names -> node coordinates. Edit to match your track.
MAP = {
    "item a": (0, 1),
    "item b": (0, 5),
    "zone 1": (4, 1),
    "zone 2": (4, 3),
    "zone 3": (4, 5),
}

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(BASE_DIR, "femro_log.csv")
HTML_PATH = os.path.join(BASE_DIR, "dashboard.html")

state_lock = threading.Lock()
mqtt_connected = False
last_job_id = 0
bots = {}       # bot_id -> {"bot_id", "x", "y", "battery", "state", "last_seen", "job_id"}
jobs = {}       # job_id -> {"job_id", "px", "py", "dx", "dy", "bot_id", "status", "created_at", "delivered_at", "label"}
events = deque(maxlen=150)

logfile = open(LOG_PATH, "a", newline="", encoding="utf-8")
log_writer = csv.writer(logfile)


def coord_label(x, y):
    for name, coords in MAP.items():
        if coords == (x, y):
            return name
    return f"({x}, {y})"


def add_event(kind, topic, message, raw_payload=""):
    events.appendleft({
        "ts": time.time(),
        "time_str": time.strftime("%H:%M:%S"),
        "kind": kind,
        "topic": topic,
        "message": message,
        "payload": raw_payload,
    })


def parse_command(text):
    """Rule-based parser: 'send item a to zone 3'."""
    t = text.strip().lower()
    if not t.startswith("send ") or " to " not in t:
        return None
    item, zone = t[5:].split(" to ", 1)
    item, zone = item.strip(), zone.strip()
    if item in MAP and zone in MAP:
        (px, py), (dx, dy) = MAP[item], MAP[zone]
        return {"px": px, "py": py, "dx": dx, "dy": dy, "label": f"{item} -> {zone}"}
    return None


def on_connect(client, userdata, flags, reason_code, properties):
    global mqtt_connected
    with state_lock:
        mqtt_connected = not reason_code.is_failure
    if mqtt_connected:
        client.subscribe("warehouse/#")
        with state_lock:
            add_event("SYSTEM", "mqtt", f"Connected to broker {BROKER}:{MQTT_PORT}")
        print(f"[dashboard] Connected to MQTT broker {BROKER}:{MQTT_PORT}")
    else:
        print(f"[dashboard] MQTT connection failed: {reason_code}")


def on_disconnect(client, userdata, disconnect_flags, reason_code, properties):
    global mqtt_connected
    with state_lock:
        mqtt_connected = False
        add_event("ALERT", "mqtt", f"Disconnected from broker ({reason_code})")


def on_message(client, userdata, msg):
    global last_job_id
    payload = msg.payload.decode(errors="replace")
    topic = msg.topic
    kind = "DELIVERED" if topic == "warehouse/delivery_done" else "MSG"

    try:
        data = json.loads(payload)
    except ValueError:
        data = None

    with state_lock:
        log_writer.writerow([time.time(), kind, topic, payload])
        logfile.flush()

        now = time.time()
        if topic.startswith("warehouse/bot_status/") and isinstance(data, dict):
            bid = data.get("bot_id")
            if bid is not None:
                prev = bots.get(bid, {})
                bots[bid] = {
                    "bot_id": bid,
                    "x": data.get("x", 0),
                    "y": data.get("y", 0),
                    "battery": data.get("battery", 0.0),
                    "state": data.get("state", "unknown"),
                    "last_seen": now,
                    "job_id": prev.get("job_id") if data.get("state") == "busy" else None,
                    "step_ms": data.get("step_ms"),
                    "turn_ms": data.get("turn_ms"),
                }

        elif topic == "warehouse/jobs" and isinstance(data, dict):
            jid = data.get("job_id")
            if isinstance(jid, int):
                last_job_id = max(last_job_id, jid)
                px, py = data.get("px"), data.get("py")
                dx, dy = data.get("dx"), data.get("dy")
                if jid not in jobs:
                    label = f"{coord_label(px, py)} -> {coord_label(dx, dy)}"
                    jobs[jid] = {
                        "job_id": jid,
                        "px": px,
                        "py": py,
                        "dx": dx,
                        "dy": dy,
                        "bot_id": None,
                        "status": "pending",
                        "created_at": now,
                        "delivered_at": None,
                        "label": label,
                    }
                add_event("JOB", topic, f"Job #{jid}: {coord_label(px, py)} -> {coord_label(dx, dy)}", payload)

        elif topic == "warehouse/job_claim" and isinstance(data, dict):
            jid = data.get("job_id")
            bid = data.get("bot_id")
            if isinstance(jid, int):
                last_job_id = max(last_job_id, jid)
            if jid in jobs:
                jobs[jid]["bot_id"] = bid
                jobs[jid]["status"] = "in_progress"
            if bid in bots:
                bots[bid]["job_id"] = jid
            add_event("CLAIM", topic, f"Bot {bid} claimed Job #{jid}", payload)

        elif topic == "warehouse/delivery_done" and isinstance(data, dict):
            jid = data.get("job_id")
            bid = data.get("bot_id")
            if jid in jobs:
                jobs[jid]["status"] = "delivered"
                jobs[jid]["delivered_at"] = now
                jobs[jid]["bot_id"] = bid
            if bid in bots:
                bots[bid]["job_id"] = None
            add_event("DELIVERED", topic, f"Bot {bid} delivered Job #{jid}", payload)

        elif topic.startswith("warehouse/bot_alert/") and isinstance(data, dict):
            bid = data.get("bot_id")
            alert = data.get("alert", "alert")
            batt = data.get("battery")
            add_event("ALERT", topic, f"Bot {bid}: {alert} (battery {batt}%)", payload)

        else:
            add_event("MSG", topic, payload, payload)


mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="femro-dashboard")
mqtt_client.on_connect = on_connect
mqtt_client.on_disconnect = on_disconnect
mqtt_client.on_message = on_message


def publish_job(px, py, dx, dy, label=None):
    global last_job_id
    with state_lock:
        if not mqtt_connected:
            return None, "Not connected to MQTT broker"
        last_job_id += 1
        jid = last_job_id
        now = time.time()
        lbl = label or f"{coord_label(px, py)} -> {coord_label(dx, dy)}"
        jobs[jid] = {
            "job_id": jid,
            "px": px,
            "py": py,
            "dx": dx,
            "dy": dy,
            "bot_id": None,
            "status": "pending",
            "created_at": now,
            "delivered_at": None,
            "label": lbl,
        }
        payload = {"px": px, "py": py, "dx": dx, "dy": dy, "job_id": jid}
    mqtt_client.publish("warehouse/jobs", json.dumps(payload), qos=1)
    return payload, None


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # Suppress per-request HTTP polling logs to keep terminal clean
        return

    def _send_json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/" or path == "/index.html":
            try:
                with open(HTML_PATH, "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
            except FileNotFoundError:
                self.send_error(404, "dashboard.html not found")
            return

        if path == "/api/state":
            now = time.time()
            with state_lock:
                bot_list = []
                for bid in sorted(bots):
                    b = dict(bots[bid])
                    age = now - b["last_seen"]
                    b["online"] = age <= BOT_OFFLINE_SEC
                    b["age_sec"] = round(age, 1)
                    bot_list.append(b)

                job_list = [dict(jobs[jid]) for jid in sorted(jobs, reverse=True)[:30]]
                snapshot = {
                    "mqtt_connected": mqtt_connected,
                    "broker": f"{BROKER}:{MQTT_PORT}",
                    "charger": CHARGER,
                    "map": MAP,
                    "bots": bot_list,
                    "jobs": job_list,
                    "events": list(events),
                    "server_time": now,
                }
            self._send_json(200, snapshot)
            return

        self.send_error(404, "Not found")

    def do_POST(self):
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            self._send_json(400, {"error": "Invalid JSON"})
            return

        if path == "/api/job":
            command = body.get("command")
            if isinstance(command, str) and command.strip():
                parsed = parse_command(command)
                if not parsed:
                    self._send_json(400, {"error": "Could not understand. Try: send item a to zone 3"})
                    return
                job, err = publish_job(parsed["px"], parsed["py"], parsed["dx"], parsed["dy"], parsed["label"])
            else:
                try:
                    px, py = int(body["px"]), int(body["py"])
                    dx, dy = int(body["dx"]), int(body["dy"])
                except (KeyError, TypeError, ValueError):
                    self._send_json(400, {"error": "Provide 'command' or integer px, py, dx, dy"})
                    return
                job, err = publish_job(px, py, dx, dy)

            if err:
                self._send_json(503, {"error": err})
            else:
                self._send_json(200, {"ok": True, "job": job})
            return

        if path == "/api/manual":
            cmd = str(body.get("cmd", "")).strip().upper()
            if cmd not in ("F", "B", "L", "R", "FL", "FR", "BL", "BR", "S", "SPEED"):
                self._send_json(400, {"error": "Invalid manual cmd"})
                return
            try:
                bot_id = int(body.get("bot_id", 0))
            except (TypeError, ValueError):
                bot_id = 0
            try:
                ms = max(50, min(10000, int(body.get("ms", 600))))
            except (TypeError, ValueError):
                ms = 600
            try:
                speed = max(0, min(255, int(body.get("speed", 255))))
            except (TypeError, ValueError):
                speed = 255
            with state_lock:
                if not mqtt_connected:
                    self._send_json(503, {"error": "Not connected to MQTT broker"})
                    return
                if cmd == "SPEED":
                    add_event("SYSTEM", "warehouse/manual", f"Set speed: {speed}/255 (bot {bot_id or 'all'})")
                else:
                    add_event("SYSTEM", "warehouse/manual", f"Manual test: {cmd} {ms}ms @ {speed} (bot {bot_id or 'all'})")
            mqtt_client.publish("warehouse/manual", json.dumps({"cmd": cmd, "bot_id": bot_id, "ms": ms, "speed": speed}), qos=1)
            self._send_json(200, {"ok": True, "cmd": cmd, "bot_id": bot_id, "ms": ms, "speed": speed})
            return

        if path == "/api/calibrate":
            action = str(body.get("action", "")).strip()
            if not action:
                self._send_json(400, {"error": "Missing action"})
                return
            try:
                bot_id = int(body.get("bot_id", 0))
            except (TypeError, ValueError):
                bot_id = 0
            payload = dict(body)
            payload["bot_id"] = bot_id
            with state_lock:
                if not mqtt_connected:
                    self._send_json(503, {"error": "Not connected to MQTT broker"})
                    return
                if not action.startswith("start_"):
                    add_event("SYSTEM", "warehouse/calibrate", f"Calibrate {action} (bot {bot_id or 'all'})")
            mqtt_client.publish("warehouse/calibrate", json.dumps(payload), qos=1)
            self._send_json(200, {"ok": True})
            return

        if path == "/api/events/clear":
            with state_lock:
                events.clear()
            self._send_json(200, {"ok": True})
            return

        self.send_error(404, "Not found")


def main():
    try:
        mqtt_client.connect(BROKER, MQTT_PORT, 60)
    except OSError as exc:
        print(f"[dashboard] Warning: could not connect to {BROKER}:{MQTT_PORT} yet ({exc}).")
        print("[dashboard] Make sure Mosquitto is running: mosquitto -c femro.conf -v")
    mqtt_client.loop_start()

    httpd = ThreadingHTTPServer((HTTP_HOST, HTTP_PORT), DashboardHandler)
    print(f"[dashboard] Open http://{HTTP_HOST}:{HTTP_PORT} in your browser")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[dashboard] Shutting down...")
    finally:
        httpd.server_close()
        mqtt_client.loop_stop()
        mqtt_client.disconnect()
        logfile.close()


if __name__ == "__main__":
    main()
