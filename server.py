# pip install paho-mqtt
import json, time, csv, threading
import paho.mqtt.client as mqtt

BROKER = "127.0.0.1"

# Warehouse map: names -> node coordinates. Edit to match your track.
MAP = {
    "item a": (0, 1), "item b": (0, 5),
    "zone 1": (4, 1), "zone 2": (4, 3), "zone 3": (4, 5),
}

job_id = 0
logfile = open("femro_log.csv", "a", newline="")
log = csv.writer(logfile)

def parse_command(text):
    """Rule-based parser: 'send item a to zone 3'. The LLM can go in front of this later."""
    t = text.strip().lower()
    if not t.startswith("send ") or " to " not in t:
        return None
    item, zone = t[5:].split(" to ", 1)
    if item.strip() in MAP and zone.strip() in MAP:
        (px, py), (dx, dy) = MAP[item.strip()], MAP[zone.strip()]
        return {"px": px, "py": py, "dx": dx, "dy": dy}
    return None

def on_connect(client, userdata, flags, reason_code, properties):
    client.subscribe("warehouse/#")
    print("Connected. Type e.g.: send item a to zone 3")

def on_message(client, userdata, msg):
    payload = msg.payload.decode(errors="replace")
    kind = "DELIVERED" if msg.topic == "warehouse/delivery_done" else "MSG"
    print(f"[{time.strftime('%H:%M:%S')}] {kind} {msg.topic} {payload}")
    log.writerow([time.time(), kind, msg.topic, payload])
    logfile.flush()

client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="femro-server")
client.on_connect = on_connect
client.on_message = on_message
client.connect(BROKER, 1883, 60)
threading.Thread(target=client.loop_forever, daemon=True).start()

while True:
    job = parse_command(input())
    if job is None:
        print("Could not understand. Try: send item a to zone 3")
        continue
    job_id += 1
    job["job_id"] = job_id
    client.publish("warehouse/jobs", json.dumps(job), qos=1)
