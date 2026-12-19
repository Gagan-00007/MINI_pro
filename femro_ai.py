import csv
import difflib
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request

import openpyxl

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "femro_config.json")
DB_PATH = os.path.join(BASE_DIR, "femro.db")
WAREHOUSE_DATA_PATH = os.path.join(BASE_DIR, "warehouse_data.json")
PERSONA_PATH = os.path.join(BASE_DIR, "ai_persona.txt")

DEFAULT_CONFIG = {
    "ibm_api_key": "",
    "ibm_project_id": "",
    "ibm_url": "https://us-south.ml.cloud.ibm.com",
    "ibm_model_id": "ibm/granite-3-8b-instruct",
}

DEFAULT_WAREHOUSE = {
    "items": {
        "item a": [0, 1],
        "item b": [0, 5],
    },
    "zones": {
        "zone 1": [4, 1],
        "zone 2": [4, 3],
        "zone 3": [4, 5],
    },
    "orders": [],
    "source_file": "default",
}

_iam_cache = {"token": None, "expires_at": 0.0, "api_key": ""}


def load_config():
    """Load IBM Granite config from femro_config.json, creating it if missing."""
    if not os.path.exists(CONFIG_PATH):
        save_config(DEFAULT_CONFIG)
        return dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        merged = dict(DEFAULT_CONFIG)
        if isinstance(data, dict):
            merged.update(data)
        return merged
    except (OSError, ValueError):
        return dict(DEFAULT_CONFIG)


def save_config(cfg):
    """Persist IBM Granite config to femro_config.json."""
    merged = dict(DEFAULT_CONFIG)
    merged.update(cfg)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(merged, f, indent=2)
    return merged


def load_persona():
    """Load AI persona instructions from ai_persona.txt (reloaded live on each request)."""
    default_persona = (
        "Name: FEMRO\n"
        "Role: Smart Warehouse Fleet Assistant\n"
        "Tone: Friendly, clear, and concise (1-2 short sentences).\n"
    )
    if not os.path.exists(PERSONA_PATH):
        with open(PERSONA_PATH, "w", encoding="utf-8") as f:
            f.write(default_persona)
        return default_persona, "FEMRO"
    try:
        with open(PERSONA_PATH, "r", encoding="utf-8") as f:
            text = f.read().strip()
        m = re.search(r"^Name:\s*(.+)$", text, re.IGNORECASE | re.MULTILINE)
        ai_name = m.group(1).strip() if m else "FEMRO"
        return text or default_persona, ai_name
    except OSError:
        return default_persona, "FEMRO"


def load_warehouse_data():
    """Load persisted warehouse items, zones, and orders."""
    if not os.path.exists(WAREHOUSE_DATA_PATH):
        save_warehouse_data(DEFAULT_WAREHOUSE)
        return json.loads(json.dumps(DEFAULT_WAREHOUSE))
    try:
        with open(WAREHOUSE_DATA_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and "items" in data and "zones" in data:
            data.setdefault("orders", [])
            data.setdefault("source_file", "uploaded")
            return data
    except (OSError, ValueError):
        pass
    return json.loads(json.dumps(DEFAULT_WAREHOUSE))


def save_warehouse_data(data):
    """Persist warehouse items, zones, and orders to warehouse_data.json."""
    with open(WAREHOUSE_DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def flat_map(warehouse_data):
    """Return combined {name: (x, y)} dict for grid & command parsing."""
    combined = {}
    for name, coords in warehouse_data.get("items", {}).items():
        combined[name] = (int(coords[0]), int(coords[1]))
    for name, coords in warehouse_data.get("zones", {}).items():
        combined[name] = (int(coords[0]), int(coords[1]))
    return combined


def _db_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    """Create SQLite tables for users, sessions, job history, and AI memory."""
    with _db_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS jobs_history (
                job_id INTEGER PRIMARY KEY,
                requested_by TEXT NOT NULL,
                label TEXT NOT NULL,
                px INTEGER NOT NULL,
                py INTEGER NOT NULL,
                dx INTEGER NOT NULL,
                dy INTEGER NOT NULL,
                bot_id INTEGER,
                status TEXT NOT NULL,
                command_text TEXT,
                created_at REAL NOT NULL,
                delivered_at REAL
            );
            CREATE TABLE IF NOT EXISTS ai_memory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                action_json TEXT,
                created_at REAL NOT NULL
            );
            """
        )


def _hash_password(password, salt_hex=None):
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100_000)
    return f"{salt.hex()}${dk.hex()}"


def _verify_password(password, stored):
    try:
        salt_hex, expected_hex = stored.split("$", 1)
        candidate = _hash_password(password, salt_hex).split("$", 1)[1]
        return hmac.compare_digest(candidate, expected_hex)
    except ValueError:
        return False


def has_any_user():
    with _db_conn() as conn:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
        return row["cnt"] > 0


def register_user(username, password):
    uname = username.strip().lower()
    if len(uname) < 2 or len(password) < 3:
        return False, "Username must be >= 2 chars and password >= 3 chars"
    pw_hash = _hash_password(password)
    try:
        with _db_conn() as conn:
            conn.execute(
                "INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)",
                (uname, pw_hash, time.time()),
            )
        return True, uname
    except sqlite3.IntegrityError:
        return False, "Username already exists"


def authenticate_user(username, password):
    uname = username.strip().lower()
    with _db_conn() as conn:
        row = conn.execute(
            "SELECT username, password_hash FROM users WHERE username = ?", (uname,)
        ).fetchone()
    if not row or not _verify_password(password, row["password_hash"]):
        return None
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _db_conn() as conn:
        conn.execute(
            "INSERT INTO sessions (token, username, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token, row["username"], now, now + 86400 * 7),
        )
    return token


def get_session_user(token):
    if not token:
        return None
    now = time.time()
    with _db_conn() as conn:
        row = conn.execute(
            "SELECT username, expires_at FROM sessions WHERE token = ?", (token,)
        ).fetchone()
        if not row:
            return None
        if row["expires_at"] < now:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
            return None
        return row["username"]


def delete_session(token):
    if not token:
        return
    with _db_conn() as conn:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))


def max_saved_job_id():
    with _db_conn() as conn:
        row = conn.execute("SELECT COALESCE(MAX(job_id), 0) AS m FROM jobs_history").fetchone()
        return int(row["m"])


def record_job(job_id, requested_by, label, px, py, dx, dy, status="pending", command_text=""):
    with _db_conn() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO jobs_history
            (job_id, requested_by, label, px, py, dx, dy, bot_id, status, command_text, created_at, delivered_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, NULL)
            """,
            (job_id, requested_by, label, px, py, dx, dy, status, command_text, time.time()),
        )


def update_job_status(job_id, status, bot_id=None, delivered_at=None):
    with _db_conn() as conn:
        if bot_id is not None and delivered_at is not None:
            conn.execute(
                "UPDATE jobs_history SET status = ?, bot_id = ?, delivered_at = ? WHERE job_id = ?",
                (status, bot_id, delivered_at, job_id),
            )
        elif bot_id is not None:
            conn.execute(
                "UPDATE jobs_history SET status = ?, bot_id = ? WHERE job_id = ?",
                (status, bot_id, job_id),
            )
        else:
            conn.execute("UPDATE jobs_history SET status = ? WHERE job_id = ?", (status, job_id))


def get_recent_jobs(limit=25):
    with _db_conn() as conn:
        rows = conn.execute(
            """
            SELECT job_id, requested_by, label, px, py, dx, dy, bot_id, status, command_text, created_at, delivered_at
            FROM jobs_history
            ORDER BY job_id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def add_ai_memory(username, role, content, action_obj=None):
    action_json = json.dumps(action_obj) if action_obj is not None else None
    with _db_conn() as conn:
        conn.execute(
            "INSERT INTO ai_memory (username, role, content, action_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (username, role, content, action_json, time.time()),
        )


def get_ai_memory(limit=15):
    with _db_conn() as conn:
        rows = conn.execute(
            """
            SELECT username, role, content, action_json, created_at
            FROM ai_memory
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        result = [dict(r) for r in reversed(rows)]
        return result


def parse_warehouse_file(filename, raw_bytes):
    """Parse .xlsx or .csv into items, zones, and orders."""
    ext = os.path.splitext(filename.lower())[1]
    rows = []
    if ext == ".csv":
        text = raw_bytes.decode("utf-8-sig", errors="replace")
        reader = csv.reader(io.StringIO(text))
        rows = [r for r in reader if any(str(c).strip() for c in r)]
    elif ext in (".xlsx", ".xlsm"):
        wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True)
        for sheet in wb.worksheets:
            sheet_rows = [[cell for cell in row] for row in sheet.iter_rows(values_only=True)]
            sheet_rows = [r for r in sheet_rows if any(c is not None and str(c).strip() for c in r)]
            if sheet_rows:
                rows.extend(_rows_with_sheet_header(sheet_rows))
        return _build_warehouse_dict(rows, filename)
    else:
        raise ValueError("Unsupported file type. Upload .xlsx or .csv")

    if not rows:
        raise ValueError("File is empty")
    return _build_warehouse_dict(_rows_with_sheet_header(rows), filename)


def _rows_with_sheet_header(rows):
    headers = [str(h or "").strip().lower() for h in rows[0]]
    parsed = []
    for r in rows[1:]:
        row_dict = {}
        for idx, val in enumerate(r):
            if idx < len(headers) and headers[idx]:
                row_dict[headers[idx]] = val
        if row_dict:
            parsed.append(row_dict)
    return parsed


def _cell_str(val):
    return "" if val is None else str(val).strip()


def _build_warehouse_dict(records, filename):
    items = {}
    zones = {}
    orders = []

    for rec in records:
        rtype = _cell_str(rec.get("type")).lower()
        name = _cell_str(rec.get("name")).lower()
        order_id = _cell_str(rec.get("order_id", rec.get("order")))
        item_col = _cell_str(rec.get("item")).lower()
        dest_col = _cell_str(rec.get("destination", rec.get("zone", rec.get("gate")))).lower()

        if order_id or rtype == "order" or (item_col and dest_col):
            orders.append({
                "order_id": order_id or f"ORD-{len(orders) + 1}",
                "item": item_col or name,
                "destination": dest_col,
            })
            # Also register coordinates if present on the order row
            if item_col and rec.get("px") is not None and rec.get("py") is not None:
                items[item_col] = [int(float(rec["px"])), int(float(rec["py"]))]
            if dest_col and rec.get("dx") is not None and rec.get("dy") is not None:
                zones[dest_col] = [int(float(rec["dx"])), int(float(rec["dy"]))]
            continue

        if not name:
            continue
        x_val = rec.get("x")
        y_val = rec.get("y")
        if x_val is None or y_val is None:
            continue
        coords = [int(float(x_val)), int(float(y_val))]
        if rtype in ("zone", "gate", "dropoff", "drop"):
            zones[name] = coords
        elif rtype in ("item", "pickup", "product"):
            items[name] = coords
        elif "zone" in name or "gate" in name:
            zones[name] = coords
        else:
            items[name] = coords

    if not items and not zones and not orders:
        raise ValueError("No valid rows found. Expected columns: name, type (item/zone), x, y")

    return {
        "items": items,
        "zones": zones,
        "orders": orders,
        "source_file": filename,
    }


def generate_sample_xlsx():
    """Return bytes of a sample warehouse_template.xlsx file."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Warehouse"
    ws.append(["name", "type", "x", "y", "order_id", "item", "destination"])
    ws.append(["apples", "item", 0, 1, "", "", ""])
    ws.append(["bananas", "item", 0, 3, "", "", ""])
    ws.append(["oranges", "item", 0, 5, "", "", ""])
    ws.append(["gate 1", "zone", 4, 1, "", "", ""])
    ws.append(["gate 2", "zone", 4, 3, "", "", ""])
    ws.append(["gate 3", "zone", 4, 5, "", "", ""])
    ws.append(["", "order", "", "", "101", "apples", "gate 2"])
    ws.append(["", "order", "", "", "102", "oranges", "gate 1"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _get_iam_token(api_key):
    now = time.time()
    if _iam_cache["token"] and _iam_cache["api_key"] == api_key and now < _iam_cache["expires_at"] - 120:
        return _iam_cache["token"]

    body = urllib.parse.urlencode({
        "grant_type": "urn:ibm:params:oauth:grant-type:apikey",
        "apikey": api_key,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://iam.cloud.ibm.com/identity/token",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    token = data["access_token"]
    expires_in = int(data.get("expires_in", 3600))
    _iam_cache["token"] = token
    _iam_cache["expires_at"] = now + expires_in
    _iam_cache["api_key"] = api_key
    return token


def _extract_json(text):
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL)
    if fence:
        cleaned = fence.group(1)
    else:
        brace = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if brace:
            cleaned = brace.group(0)
    return json.loads(cleaned)


def _fuzzy_lookup(query, candidates):
    if not candidates:
        return None
    q = query.strip().lower()
    if q in candidates:
        return q
    matches = difflib.get_close_matches(q, list(candidates.keys()), n=1, cutoff=0.55)
    return matches[0] if matches else None


def fallback_parse(user_text, username, warehouse_data, bots, recent_jobs):
    """Offline fuzzy/rule-based parser when IBM Granite is unconfigured or unreachable."""
    t = user_text.strip().lower()
    items = warehouse_data.get("items", {})
    zones = warehouse_data.get("zones", {})
    orders = warehouse_data.get("orders", [])

    if any(w in t for w in ("stop all", "emergency stop", "halt")):
        return {"reply": "Stopping all bots right away.", "action": "stop_all"}

    if "who" in t and ("job" in t or "sent" in t or "order" in t or "deliver" in t):
        if not recent_jobs:
            return {"reply": "No jobs have been sent yet.", "action": "none"}
        j = recent_jobs[0]
        return {
            "reply": f"Job {j['job_id']} ({j['label']}) was requested by {j['requested_by']} and is currently {j['status']}.",
            "action": "none",
        }

    if "where" in t or "battery" in t or "status" in t:
        if not bots:
            return {"reply": "No bots are currently online.", "action": "none"}
        parts = [f"Bot {b['bot_id']} is at ({b['x']}, {b['y']}), {b['state']}, battery {b['battery']} percent" for b in bots]
        return {"reply": ". ".join(parts) + ".", "action": "none"}

    # Check order IDs
    m_ord = re.search(r"order\s*#?\s*([a-z0-9_-]+)", t)
    if m_ord:
        oid = m_ord.group(1)
        for o in orders:
            if o["order_id"].lower() == oid:
                iname = _fuzzy_lookup(o["item"], items)
                zname = _fuzzy_lookup(o["destination"], zones)
                if iname and zname:
                    px, py = items[iname]
                    dx, dy = zones[zname]
                    return {
                        "reply": f"Order {o['order_id']}: deliver {iname} at ({px}, {py}) to {zname} at ({dx}, {dy}). Should I proceed?",
                        "action": "propose_job",
                        "job": {"px": px, "py": py, "dx": dx, "dy": dy, "label": f"{iname} -> {zname}"},
                    }

    # Try matching "<item> to <zone>" or finding both an item & zone in the sentence
    found_item = None
    found_zone = None
    if " to " in t:
        left, right = t.rsplit(" to ", 1)
        for word in re.findall(r"[a-z0-9 ]+", left):
            w = word.strip()
            for token in [w] + w.split():
                cand = _fuzzy_lookup(token, items)
                if cand:
                    found_item = cand
        for tok in [right.strip()] + right.strip().split():
            cand = _fuzzy_lookup(tok, zones)
            if cand:
                found_zone = cand
                break

    if not found_item:
        words = t.split()
        for size in (2, 1):
            for i in range(len(words) - size + 1):
                phrase = " ".join(words[i:i + size])
                cand = _fuzzy_lookup(phrase, items)
                if cand:
                    found_item = cand
                    break
            if found_item:
                break

    if not found_zone:
        words = t.split()
        for size in (2, 1):
            for i in range(len(words) - size + 1):
                phrase = " ".join(words[i:i + size])
                cand = _fuzzy_lookup(phrase, zones)
                if cand:
                    found_zone = cand
                    break
            if found_zone:
                break

    if found_item and found_zone:
        px, py = items[found_item]
        dx, dy = zones[found_zone]
        return {
            "reply": f"Deliver {found_item} at ({px}, {py}) to {found_zone} at ({dx}, {dy}). Should I proceed?",
            "action": "propose_job",
            "job": {"px": px, "py": py, "dx": dx, "dy": dy, "label": f"{found_item} -> {found_zone}"},
        }

    return {
        "reply": f"Sorry {username}, I could not match both a pickup item and a destination gate from your warehouse sheet.",
        "action": "none",
    }


def ask_ai(user_text, username, warehouse_data, bots, recent_jobs, chat_memory):
    """Query IBM Granite (watsonx.ai) if configured; otherwise fall back to offline fuzzy parser."""
    cfg = load_config()
    persona_text, ai_name = load_persona()
    api_key = cfg.get("ibm_api_key", "").strip()
    project_id = cfg.get("ibm_project_id", "").strip()
    base_url = cfg.get("ibm_url", "https://us-south.ml.cloud.ibm.com").rstrip("/")
    model_id = cfg.get("ibm_model_id", "ibm/granite-3-8b-instruct").strip()

    if not api_key or not project_id:
        res = fallback_parse(user_text, username, warehouse_data, bots, recent_jobs)
        res["engine"] = "offline-fuzzy"
        res["ai_name"] = ai_name
        return res

    system_prompt = (
        f"=== PERSONA ===\n{persona_text}\n===============\n\n"
        "You MUST reply ONLY with a valid JSON object (no markdown, no extra text) with keys:\n"
        '  "reply": short natural sentence to speak aloud following your Persona,\n'
        '  "action": "none" | "propose_job" | "stop_all",\n'
        '  "job": {"px": int, "py": int, "dx": int, "dy": int, "label": "item -> zone"} (only if action=="propose_job").\n'
        "Technical Rules:\n"
        "- Match spoken item/gate names to the Warehouse Map even if misspelled (e.g. 'appels' -> 'apples').\n"
        "- When proposing a delivery job, end reply with 'Should I proceed?'.\n"
        "- Use Job History & Memory to answer questions about who requested jobs.\n\n"
        f"Current user: {username}\n"
        f"Warehouse Map: {json.dumps({'items': warehouse_data.get('items', {}), 'zones': warehouse_data.get('zones', {}), 'orders': warehouse_data.get('orders', [])[:20]})}\n"
        f"Live Bots: {json.dumps([{'bot_id': b['bot_id'], 'x': b['x'], 'y': b['y'], 'battery': b['battery'], 'state': b['state'], 'online': b.get('online', True)} for b in bots])}\n"
        f"Recent Jobs (newest first): {json.dumps(recent_jobs[:10])}\n"
    )

    messages = [{"role": "system", "content": system_prompt}]
    for mem in chat_memory[-6:]:
        messages.append({
            "role": "user" if mem["role"] == "user" else "assistant",
            "content": f"[{mem['username']}] {mem['content']}" if mem["role"] == "user" else mem["content"],
        })
    messages.append({"role": "user", "content": user_text})

    try:
        token = _get_iam_token(api_key)
        payload = json.dumps({
            "model_id": model_id,
            "project_id": project_id,
            "messages": messages,
            "temperature": 0.1,
            "max_tokens": 280,
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}/ml/v1/text/chat?version=2024-05-31",
            data=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=18) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        content = raw["choices"][0]["message"]["content"]
        parsed = _extract_json(content)
        parsed.setdefault("reply", "Done.")
        parsed.setdefault("action", "none")
        parsed["engine"] = "ibm-granite"
        parsed["ai_name"] = ai_name
        return parsed
    except Exception as exc:
        res = fallback_parse(user_text, username, warehouse_data, bots, recent_jobs)
        res["engine"] = f"offline-fallback ({type(exc).__name__})"
        res["ai_name"] = ai_name
        return res
