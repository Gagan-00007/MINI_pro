# usage: python dashboard.py
# Replaces (or runs alongside) server.py and serves a web dashboard on http://127.0.0.1:8080
import base64
import csv
import json
import os
import threading
import time
from collections import deque
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import paho.mqtt.client as mqtt

import femro_ai

BROKER = "192.168.0.5"
MQTT_PORT = 1883
HTTP_HOST = "127.0.0.1"
HTTP_PORT = 8080
BOT_OFFLINE_SEC = 5.0
CHARGER = (0, 0)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(BASE_DIR, "femro_log.csv")
HTML_PATH = os.path.join(BASE_DIR, "dashboard.html")

femro_ai.init_db()
warehouse_data = femro_ai.load_warehouse_data()
MAP = femro_ai.flat_map(warehouse_data)

state_lock = threading.Lock()
mqtt_connected = False
last_job_id = femro_ai.max_saved_job_id()
bots = {}       # bot_id -> {"bot_id", "x", "y", "battery", "state", "last_seen", "job_id", "step_ms", "turn_ms"}
jobs = {j["job_id"]: j for j in femro_ai.get_recent_jobs(30)}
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
                    "pickup_ms": data.get("pickup_ms"),
                    "drop_ms": data.get("drop_ms"),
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
                        "requested_by": data.get("requested_by", "system"),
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
                    femro_ai.record_job(jid, jobs[jid]["requested_by"], label, px, py, dx, dy)
                add_event("JOB", topic, f"Job #{jid} ({jobs[jid].get('requested_by', 'system')}): {coord_label(px, py)} -> {coord_label(dx, dy)}", payload)

        elif topic == "warehouse/job_claim" and isinstance(data, dict):
            jid = data.get("job_id")
            bid = data.get("bot_id")
            if isinstance(jid, int):
                last_job_id = max(last_job_id, jid)
            if jid in jobs:
                jobs[jid]["bot_id"] = bid
                jobs[jid]["status"] = "in_progress"
                femro_ai.update_job_status(jid, "in_progress", bot_id=bid)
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
                femro_ai.update_job_status(jid, "delivered", bot_id=bid, delivered_at=now)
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


def publish_job(px, py, dx, dy, label=None, requested_by="system", command_text=""):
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
            "requested_by": requested_by,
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
        femro_ai.record_job(jid, requested_by, lbl, px, py, dx, dy, "pending", command_text)
        payload = {"px": px, "py": py, "dx": dx, "dy": dy, "job_id": jid}
    mqtt_client.publish("warehouse/jobs", json.dumps(payload), qos=1)
    return jobs[jid], None


def _snapshot_bots_locked(now):
    bot_list = []
    for bid in sorted(bots):
        b = dict(bots[bid])
        age = now - b["last_seen"]
        b["online"] = age <= BOT_OFFLINE_SEC
        b["age_sec"] = round(age, 1)
        bot_list.append(b)
    return bot_list


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _get_token(self):
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return None
        cookie = SimpleCookie()
        cookie.load(raw_cookie)
        m = cookie.get("femro_session")
        return m.value if m else None

    def _current_user(self):
        return femro_ai.get_session_user(self._get_token())

    def _send_json(self, code, obj, extra_headers=None):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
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

        if path == "/api/auth/me":
            user = self._current_user()
            self._send_json(200, {
                "authenticated": user is not None,
                "username": user,
                "has_users": femro_ai.has_any_user(),
            })
            return

        user = self._current_user()
        if not user:
            self._send_json(401, {"error": "Authentication required"})
            return

        if path == "/api/template":
            xlsx_bytes = femro_ai.generate_sample_xlsx()
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            self.send_header("Content-Disposition", 'attachment; filename="warehouse_template.xlsx"')
            self.send_header("Content-Length", str(len(xlsx_bytes)))
            self.end_headers()
            self.wfile.write(xlsx_bytes)
            return

        if path == "/api/ai/config":
            cfg = femro_ai.load_config()
            self._send_json(200, {
                "configured": bool(cfg.get("ibm_api_key") and cfg.get("ibm_project_id")),
                "has_api_key": bool(cfg.get("ibm_api_key")),
                "ibm_project_id": cfg.get("ibm_project_id", ""),
                "ibm_url": cfg.get("ibm_url", "https://us-south.ml.cloud.ibm.com"),
                "ibm_model_id": cfg.get("ibm_model_id", "ibm/granite-3-8b-instruct"),
            })
            return

        if path == "/api/state":
            now = time.time()
            cfg = femro_ai.load_config()
            with state_lock:
                bot_list = _snapshot_bots_locked(now)
                job_list = [dict(jobs[jid]) for jid in sorted(jobs, reverse=True)[:30]]
                snapshot = {
                    "username": user,
                    "mqtt_connected": mqtt_connected,
                    "broker": f"{BROKER}:{MQTT_PORT}",
                    "charger": CHARGER,
                    "map": MAP,
                    "warehouse": warehouse_data,
                    "ai_configured": bool(cfg.get("ibm_api_key") and cfg.get("ibm_project_id")),
                    "ai_memory": femro_ai.get_ai_memory(15),
                    "bots": bot_list,
                    "jobs": job_list,
                    "events": list(events),
                    "server_time": now,
                }
            self._send_json(200, snapshot)
            return

        self.send_error(404, "Not found")

    def do_POST(self):
        global warehouse_data, MAP
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            self._send_json(400, {"error": "Invalid JSON"})
            return

        if path == "/api/login":
            uname = str(body.get("username", ""))
            pw = str(body.get("password", ""))
            token = femro_ai.authenticate_user(uname, pw)
            if not token:
                self._send_json(401, {"error": "Invalid username or password"})
                return
            self._send_json(
                200,
                {"ok": True, "username": uname.strip().lower()},
                [("Set-Cookie", f"femro_session={token}; Path=/; HttpOnly; SameSite=Lax")],
            )
            return

        if path == "/api/register":
            uname = str(body.get("username", ""))
            pw = str(body.get("password", ""))
            ok, res = femro_ai.register_user(uname, pw)
            if not ok:
                self._send_json(400, {"error": res})
                return
            token = femro_ai.authenticate_user(uname, pw)
            self._send_json(
                200,
                {"ok": True, "username": res},
                [("Set-Cookie", f"femro_session={token}; Path=/; HttpOnly; SameSite=Lax")],
            )
            return

        if path == "/api/logout":
            femro_ai.delete_session(self._get_token())
            self._send_json(
                200,
                {"ok": True},
                [("Set-Cookie", "femro_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")],
            )
            return

        user = self._current_user()
        if not user:
            self._send_json(401, {"error": "Authentication required"})
            return

        if path == "/api/job":
            command = body.get("command")
            if isinstance(command, str) and command.strip():
                parsed = parse_command(command)
                if not parsed:
                    self._send_json(400, {"error": "Could not understand. Try: send item a to zone 3"})
                    return
                job, err = publish_job(
                    parsed["px"], parsed["py"], parsed["dx"], parsed["dy"],
                    parsed["label"], requested_by=user, command_text=command.strip(),
                )
            else:
                try:
                    px, py = int(body["px"]), int(body["py"])
                    dx, dy = int(body["dx"]), int(body["dy"])
                except (KeyError, TypeError, ValueError):
                    self._send_json(400, {"error": "Provide 'command' or integer px, py, dx, dy"})
                    return
                lbl = body.get("label")
                job, err = publish_job(
                    px, py, dx, dy, label=lbl, requested_by=user,
                    command_text=str(body.get("command_text", "")),
                )

            if err:
                self._send_json(503, {"error": err})
            else:
                self._send_json(200, {"ok": True, "job": job})
            return

        if path == "/api/upload":
            filename = str(body.get("filename", "warehouse.xlsx"))
            data_b64 = str(body.get("data_b64", ""))
            if not data_b64:
                self._send_json(400, {"error": "No file data received"})
                return
            try:
                raw_bytes = base64.b64decode(data_b64)
                parsed = femro_ai.parse_warehouse_file(filename, raw_bytes)
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})
                return
            with state_lock:
                warehouse_data = parsed
                MAP = femro_ai.flat_map(warehouse_data)
                femro_ai.save_warehouse_data(warehouse_data)
                add_event("SYSTEM", "warehouse/upload", f"{user} loaded {filename} ({len(parsed['items'])} items, {len(parsed['zones'])} zones, {len(parsed['orders'])} orders)")
            self._send_json(200, {"ok": True, "warehouse": warehouse_data, "map": MAP})
            return

        if path == "/api/ai/config":
            cfg = femro_ai.load_config()
            if str(body.get("ibm_api_key", "")).strip():
                cfg["ibm_api_key"] = str(body["ibm_api_key"]).strip()
            if str(body.get("ibm_project_id", "")).strip():
                cfg["ibm_project_id"] = str(body["ibm_project_id"]).strip()
            if str(body.get("ibm_url", "")).strip():
                cfg["ibm_url"] = str(body["ibm_url"]).strip()
            if str(body.get("ibm_model_id", "")).strip():
                cfg["ibm_model_id"] = str(body["ibm_model_id"]).strip()
            saved = femro_ai.save_config(cfg)
            self._send_json(200, {
                "ok": True,
                "configured": bool(saved.get("ibm_api_key") and saved.get("ibm_project_id")),
            })
            return

        if path == "/api/ai":
            text = str(body.get("text", "")).strip()
            if not text:
                self._send_json(400, {"error": "Empty command"})
                return
            now = time.time()
            with state_lock:
                bot_list = _snapshot_bots_locked(now)
                wdata = json.loads(json.dumps(warehouse_data))
            recent_jobs = femro_ai.get_recent_jobs(15)
            chat_mem = femro_ai.get_ai_memory(12)

            result = femro_ai.ask_ai(text, user, wdata, bot_list, recent_jobs, chat_mem)
            femro_ai.add_ai_memory(user, "user", text)
            femro_ai.add_ai_memory(user, "assistant", result.get("reply", ""), result)

            if result.get("action") == "stop_all":
                with state_lock:
                    if mqtt_connected:
                        add_event("ALERT", "warehouse/manual", f"AI emergency stop by {user}")
                mqtt_client.publish("warehouse/manual", json.dumps({"cmd": "S", "bot_id": 0}), qos=1)

            self._send_json(200, result)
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
                    add_event("SYSTEM", "warehouse/manual", f"{user} set speed: {speed}/255 (bot {bot_id or 'all'})")
                else:
                    add_event("SYSTEM", "warehouse/manual", f"{user} manual: {cmd} {ms}ms @ {speed} (bot {bot_id or 'all'})")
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
                    add_event("SYSTEM", "warehouse/calibrate", f"{user} calibrate {action} (bot {bot_id or 'all'})")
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
