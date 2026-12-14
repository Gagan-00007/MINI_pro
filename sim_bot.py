# usage: python sim_bot.py <bot_id> <x> <y> [battery]
import json, sys, time, threading
import paho.mqtt.client as mqtt

BOT_ID = int(sys.argv[1])
me = {"x": int(sys.argv[2]), "y": int(sys.argv[3]),
      "battery": float(sys.argv[4]) if len(sys.argv) > 4 else 100.0,
      "state": "idle"}
BROKER = "127.0.0.1"
W1, W2 = 1.0, 5.0          # score = battery*W1 - distance*W2
LOW = 10.0                 # go charge at or below this
PEER_TIMEOUT = 3.0         # seconds
CHARGER = (0, 0)
DRAIN_PER_STEP = 1.0

peers = {}                 # id -> (status dict, last_seen)
task = None                # {"job": {...}, "phase": "to_pickup" | "to_drop"}
last_job = 0
lock = threading.Lock()

def dist(ax, ay, bx, by):
    return abs(ax - bx) + abs(ay - by)

def score(batt, x, y, px, py):
    return batt * W1 - dist(x, y, px, py) * W2

def handle_job(job):
    global last_job, task
    if job["job_id"] <= last_job:
        return
    last_job = job["job_id"]
    if me["state"] != "idle" or me["battery"] <= LOW:
        return
    px, py = job["px"], job["py"]
    my = score(me["battery"], me["x"], me["y"], px, py)
    now = time.time()
    for pid, (p, seen) in peers.items():
        if now - seen > PEER_TIMEOUT or p["state"] != "idle" or p["battery"] <= LOW:
            continue
        s = score(p["battery"], p["x"], p["y"], px, py)
        if s > my or (s == my and pid < BOT_ID):
            print(f"[bot {BOT_ID}] job {job['job_id']}: bot {pid} scores higher, not bidding")
            return
    client.publish("warehouse/job_claim", json.dumps({"job_id": job["job_id"], "bot_id": BOT_ID}), qos=1)
    me["state"] = "busy"
    task = {"job": job, "phase": "to_pickup"}
    print(f"[bot {BOT_ID}] WON job {job['job_id']} (score {my:.1f})")

def on_connect(c, u, f, rc, p):
    c.subscribe([("warehouse/jobs", 1), ("warehouse/bot_status/+", 0), ("warehouse/job_claim", 1)])

def on_message(c, u, msg):
    global last_job
    try:
        d = json.loads(msg.payload)
    except ValueError:
        return
    with lock:
        if msg.topic == "warehouse/jobs":
            handle_job(d)
        elif msg.topic.startswith("warehouse/bot_status/"):
            if d["bot_id"] != BOT_ID:
                peers[d["bot_id"]] = (d, time.time())
        elif msg.topic == "warehouse/job_claim":
            if d["bot_id"] != BOT_ID and d["job_id"] > last_job:
                last_job = d["job_id"]

def step_toward(tx, ty):
    """Move one node; return True when arrived."""
    if me["x"] != tx:
        me["x"] += 1 if tx > me["x"] else -1
    elif me["y"] != ty:
        me["y"] += 1 if ty > me["y"] else -1
    me["battery"] = max(0.0, me["battery"] - DRAIN_PER_STEP)
    return (me["x"], me["y"]) == (tx, ty)

def tick():
    global task
    if task:
        job = task["job"]
        tx, ty = (job["px"], job["py"]) if task["phase"] == "to_pickup" else (job["dx"], job["dy"])
        if (me["x"], me["y"]) == (tx, ty) or step_toward(tx, ty):
            if task["phase"] == "to_pickup":
                print(f"[bot {BOT_ID}] picked up at ({tx},{ty})")
                task["phase"] = "to_drop"
            else:
                client.publish("warehouse/delivery_done",
                               json.dumps({"job_id": job["job_id"], "bot_id": BOT_ID}), qos=1)
                print(f"[bot {BOT_ID}] DELIVERED job {job['job_id']} at ({tx},{ty}), battery {me['battery']:.0f}%")
                task = None
                me["state"] = "idle"
    elif me["state"] == "idle" and me["battery"] <= LOW:
        me["state"] = "charging"
        client.publish(f"warehouse/bot_alert/{BOT_ID}",
                       json.dumps({"bot_id": BOT_ID, "alert": "low_battery", "battery": me["battery"]}))
        print(f"[bot {BOT_ID}] LOW BATTERY, heading to charger")
    elif me["state"] == "charging":
        if (me["x"], me["y"]) != CHARGER:
            step_toward(*CHARGER)
        else:
            me["battery"] = min(100.0, me["battery"] + 10.0)
            if me["battery"] >= 100.0:
                me["state"] = "idle"
                print(f"[bot {BOT_ID}] fully charged, idle")

client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"sim-bot-{BOT_ID}")
client.on_connect = on_connect
client.on_message = on_message
client.connect(BROKER, 1883, 60)
client.loop_start()

while True:
    with lock:
        tick()
        status = {"bot_id": BOT_ID, "x": me["x"], "y": me["y"],
                  "battery": round(me["battery"], 1), "state": me["state"]}
    client.publish(f"warehouse/bot_status/{BOT_ID}", json.dumps(status))
    time.sleep(1)
