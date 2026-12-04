from flask import Flask, request, jsonify, render_template, session
from datetime import datetime
from functools import wraps
import json
import os
import re
import time
import firebase_admin
from firebase_admin import credentials, db, messaging

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "freshhome-secret-key-2026")

DEFAULT_ADMIN_USERNAME = os.environ.get("PURIFIER_USER", "user")
DEFAULT_ADMIN_PASSWORD = os.environ.get("PURIFIER_PASS", "1234")
DEFAULT_ADMIN_NAME = os.environ.get("PURIFIER_ADMIN_NAME", "Quản trị viên")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATABASE_URL = os.environ.get(
    "FIREBASE_DB_URL",
    "https://long20102005-default-rtdb.firebaseio.com"
)


def build_firebase_credential():
    raw_json = os.environ.get("FIREBASE_CREDENTIALS_JSON", "").strip()
    if raw_json:
        cred_dict = json.loads(raw_json)
        # Đảm bảo private_key có ký tự xuống dòng hợp lệ nếu bị escape kép
        if isinstance(cred_dict.get("private_key"), str):
            cred_dict["private_key"] = cred_dict["private_key"].replace("\\n", "\n")
        return credentials.Certificate(cred_dict)

    cred_path = os.environ.get(
        "FIREBASE_CREDENTIALS",
        os.path.join(BASE_DIR, "serviceAccountKey.json")
    )
    return credentials.Certificate(cred_path)


if not firebase_admin._apps:
    cred = build_firebase_credential()
    firebase_admin.initialize_app(cred, {
        "databaseURL": DATABASE_URL
    })

DEVICES_REF = db.reference("/purifier/devices")
HISTORY_REF = db.reference("/purifier/history")
ADMINS_REF = db.reference("/purifier/admins")
FCM_TOKENS_REF = db.reference("/purifier/fcm_tokens")
ALERT_STATE_REF = db.reference("/purifier/alert_state")

DEFAULT_TELEMETRY = {
    "pm25": 18,
    "pm10": 32,
    "temperature": 26.5,
    "humidity": 62,
    "filter_life": 88,
    "last_updated": datetime.now().strftime("%H:%M:%S")
}

DEFAULT_CONTROL = {
    "power": True,
    "mode": "auto",
    "fan_speed": 45
}

ALERT_THRESHOLDS = {
    "pm25_moderate": 35,
    "pm25_danger": 75,
    "temperature_moderate": 30.0,
    "temperature_danger": 35.0,
    "humidity_moderate": 70,
    "humidity_danger": 80,
    "pm10_moderate": 50,
    "pm10_danger": 100,
}
ALERT_COOLDOWN_SEC = 900  # 15 phút giữa 2 thông báo cùng mức cho 1 thiết bị


def slugify_id(text, fallback="item"):
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "_", (text or "").strip().lower()).strip("_")
    return clean[:32] or fallback


def ensure_initial_admins():
    """Khởi tạo tài khoản quản trị mặc định nếu chưa có trên Firebase."""
    admins = ADMINS_REF.get()
    if not admins:
        ADMINS_REF.child(DEFAULT_ADMIN_USERNAME).set({
            "name": DEFAULT_ADMIN_NAME,
            "username": DEFAULT_ADMIN_USERNAME,
            "password": DEFAULT_ADMIN_PASSWORD,
        })


def get_admins_map():
    ensure_initial_admins()
    return ADMINS_REF.get() or {}


def verify_admin(username, password):
    admins = get_admins_map()
    for _, acc in admins.items():
        if not isinstance(acc, dict):
            continue
        if str(acc.get("username", "")).strip() == username and str(acc.get("password", "")) == password:
            return {
                "name": acc.get("name") or username,
                "username": acc.get("username") or username,
            }
    return None


def calc_auto_fan_speed(pm25):
    pm25 = max(0, int(pm25))
    if pm25 <= 35:
        return 25
    elif pm25 <= 75:
        return 60
    return 100


def resolve_fan_speed(power, mode, current_fan_speed, pm25):
    speed = max(0, min(100, int(current_fan_speed)))
    if not power:
        return speed
    if mode == "auto":
        return calc_auto_fan_speed(pm25)
    if mode == "sleep":
        return 20
    if mode == "turbo":
        return 100
    return speed


def ensure_initial_devices():
    """Khởi tạo thiết bị mặc định nếu nhánh /purifier/devices đang trống."""
    existing = DEVICES_REF.get()
    if not existing:
        now_str = datetime.now().strftime("%H:%M:%S")
        tel = dict(DEFAULT_TELEMETRY, last_updated=now_str)
        DEVICES_REF.child("living_room").set({
            "name": "Lọc khí Phòng khách",
            "room": "Phòng khách • ESP32 Node",
            "telemetry": tel,
            "control": dict(DEFAULT_CONTROL),
        })


def build_device_payload(device_id, raw_dev):
    raw_dev = raw_dev or {}
    tel = raw_dev.get("telemetry") or dict(DEFAULT_TELEMETRY)
    ctrl = raw_dev.get("control") or dict(DEFAULT_CONTROL)

    pm25 = int(tel.get("pm25", 0))
    power = bool(ctrl.get("power", True))
    mode = ctrl.get("mode", "auto")
    raw_fan = int(ctrl.get("fan_speed", 45))
    fan_speed = resolve_fan_speed(power, mode, raw_fan, pm25)

    if fan_speed != raw_fan:
        DEVICES_REF.child(device_id).child("control").update({"fan_speed": fan_speed})

    return {
        "id": device_id,
        "name": raw_dev.get("name", device_id),
        "room": raw_dev.get("room", "ESP32 Node"),
        "pm25": pm25,
        "pm10": int(tel.get("pm10", 0)),
        "temperature": round(float(tel.get("temperature", 0)), 1),
        "humidity": int(tel.get("humidity", 0)),
        "filter_life": int(tel.get("filter_life", 100)),
        "last_updated": tel.get("last_updated", "--:--:--"),
        "power": power,
        "mode": mode,
        "fan_speed": fan_speed,
    }


def record_history_point(device_id, tel):
    """Lưu lịch sử theo giờ và tổng hợp trung bình theo ngày."""
    if not tel or "pm25" not in tel:
        return

    now = datetime.now()
    date_key = now.strftime("%Y-%m-%d")
    hour_key = now.strftime("%H:00")

    pm25 = float(tel.get("pm25", 0))
    pm10 = float(tel.get("pm10", 0))
    temp = float(tel.get("temperature", 0))
    hum = int(tel.get("humidity", 0))

    hour_ref = HISTORY_REF.child(device_id).child("hourly").child(date_key).child(hour_key)
    current_hour = hour_ref.get() or {
        "time": hour_key,
        "date": date_key,
        "count": 0,
        "pm25_sum": 0.0,
        "pm10_sum": 0.0,
        "temp_sum": 0.0,
        "hum_sum": 0,
    }
    cnt = int(current_hour.get("count", 0)) + 1
    pm25_sum = float(current_hour.get("pm25_sum", 0.0)) + pm25
    pm10_sum = float(current_hour.get("pm10_sum", 0.0)) + pm10
    temp_sum = float(current_hour.get("temp_sum", 0.0)) + temp
    hum_sum = int(current_hour.get("hum_sum", 0)) + hum

    hour_ref.set({
        "time": hour_key,
        "date": date_key,
        "count": cnt,
        "pm25": round(pm25_sum / cnt, 1),
        "pm10": round(pm10_sum / cnt, 1),
        "temperature": round(temp_sum / cnt, 1),
        "humidity": round(hum_sum / cnt),
        "pm25_sum": round(pm25_sum, 2),
        "pm10_sum": round(pm10_sum, 2),
        "temp_sum": round(temp_sum, 2),
        "hum_sum": hum_sum,
    })

    hourly_day = (HISTORY_REF.child(device_id).child("hourly").child(date_key).get()) or {}
    if hourly_day:
        items = [x for x in hourly_day.values() if isinstance(x, dict)]
        if items:
            n = len(items)
            HISTORY_REF.child(device_id).child("daily").child(date_key).set({
                "date": date_key,
                "pm25": round(sum(float(x.get("pm25", 0)) for x in items) / n, 1),
                "pm10": round(sum(float(x.get("pm10", 0)) for x in items) / n, 1),
                "temperature": round(sum(float(x.get("temperature", 0)) for x in items) / n, 1),
                "humidity": round(sum(float(x.get("humidity", 0)) for x in items) / n),
            })


def evaluate_telemetry_alert(tel):
    """Đánh giá mức cảnh báo từ dữ liệu cảm biến."""
    tel = tel or {}
    pm25 = float(tel.get("pm25", 0))
    pm10 = float(tel.get("pm10", 0))
    temp = float(tel.get("temperature", 0))
    hum = float(tel.get("humidity", 0))

    danger_reasons = []
    moderate_reasons = []

    if pm25 > ALERT_THRESHOLDS["pm25_danger"]:
        danger_reasons.append(f"PM2.5 {int(pm25)} µg/m³")
    elif pm25 > ALERT_THRESHOLDS["pm25_moderate"]:
        moderate_reasons.append(f"PM2.5 {int(pm25)} µg/m³")

    if pm10 > ALERT_THRESHOLDS["pm10_danger"]:
        danger_reasons.append(f"PM10 {int(pm10)}")
    elif pm10 > ALERT_THRESHOLDS["pm10_moderate"]:
        moderate_reasons.append(f"PM10 {int(pm10)}")

    if temp > ALERT_THRESHOLDS["temperature_danger"]:
        danger_reasons.append(f"Nhiệt độ {temp:.1f}°C")
    elif temp > ALERT_THRESHOLDS["temperature_moderate"]:
        moderate_reasons.append(f"Nhiệt độ {temp:.1f}°C")

    if hum > ALERT_THRESHOLDS["humidity_danger"]:
        danger_reasons.append(f"Độ ẩm {int(hum)}%")
    elif hum > ALERT_THRESHOLDS["humidity_moderate"]:
        moderate_reasons.append(f"Độ ẩm {int(hum)}%")

    if danger_reasons:
        return "danger", danger_reasons
    if moderate_reasons:
        return "moderate", moderate_reasons
    return "ok", []


def send_fcm_push(title, body, data_payload=None):
    """Gửi thông báo đẩy FCM tới tất cả token đã đăng ký."""
    tokens_map = FCM_TOKENS_REF.get() or {}
    tokens = []
    for _, item in tokens_map.items():
        if isinstance(item, dict) and item.get("token"):
            tokens.append(str(item["token"]).strip())
        elif isinstance(item, str) and item.strip():
            tokens.append(item.strip())

    tokens = list(dict.fromkeys(tokens))
    if not tokens:
        return

    safe_data = {str(k): str(v) for k, v in (data_payload or {}).items()}
    invalid_tokens = []

    for tok in tokens:
        msg = messaging.Message(
            notification=messaging.Notification(title=title, body=body),
            data=safe_data,
            token=tok,
            android=messaging.AndroidConfig(
                priority="high",
                notification=messaging.AndroidNotification(
                    channel_id="freshhome_alerts",
                    sound="default"
                )
            )
        )
        try:
            messaging.send(msg)
        except Exception as exc:
            err_text = str(exc).lower()
            if "registration-token-not-registered" in err_text or "invalid-argument" in err_text:
                invalid_tokens.append(tok)
            else:
                app.logger.warning(f"FCM send failed for token: {exc}")

    if invalid_tokens:
        current_map = FCM_TOKENS_REF.get() or {}
        for key, item in current_map.items():
            tok_val = item.get("token") if isinstance(item, dict) else item
            if tok_val in invalid_tokens:
                FCM_TOKENS_REF.child(key).delete()


def maybe_notify_alert(device_id, raw_dev):
    """Kiểm tra ngưỡng và bắn FCM nếu vượt ngưỡng, có chống spam."""
    raw_dev = raw_dev or {}
    tel = raw_dev.get("telemetry") or {}
    if "pm25" not in tel:
        return

    level, reasons = evaluate_telemetry_alert(tel)
    state_ref = ALERT_STATE_REF.child(device_id)
    prev_state = state_ref.get() or {}
    prev_level = prev_state.get("level", "ok")
    last_sent_ts = float(prev_state.get("last_sent_ts", 0))
    now_ts = time.time()

    if level == "ok":
        if prev_level != "ok":
            state_ref.update({"level": "ok"})
        return

    severity_rank = {"ok": 0, "moderate": 1, "danger": 2}
    escalated = severity_rank.get(level, 0) > severity_rank.get(prev_level, 0)
    cooldown_expired = (now_ts - last_sent_ts) >= ALERT_COOLDOWN_SEC

    if escalated or cooldown_expired:
        dev_name = raw_dev.get("name") or device_id
        prefix = "Cảnh báo ô nhiễm cao" if level == "danger" else "Cảnh báo chất lượng không khí"
        title = f"{prefix} • {dev_name}"
        body = "Vượt ngưỡng: " + ", ".join(reasons)
        send_fcm_push(title, body, {
            "device_id": device_id,
            "level": level,
            "url": f"/device/{device_id}"
        })
        state_ref.set({
            "level": level,
            "last_sent_ts": now_ts,
            "reasons": reasons,
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        })


def sync_history_from_telemetry_if_needed(device_id, raw_dev):
    """Tự động ghi lịch sử và kiểm tra cảnh báo khi dữ liệu telemetry thay đổi trên Firebase."""
    tel = (raw_dev or {}).get("telemetry") or {}
    if "pm25" not in tel:
        return

    sig = f"{tel.get('last_updated', '')}|{tel.get('pm25', '')}|{tel.get('pm10', '')}|{tel.get('temperature', '')}|{tel.get('humidity', '')}"
    if sig != session.get(f"telemetry_sig_{device_id}"):
        record_history_point(device_id, tel)
        maybe_notify_alert(device_id, raw_dev)
        session[f"telemetry_sig_{device_id}"] = sig


def api_login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("logged_in"):
            return jsonify({"status": "unauthorized", "message": "Vui lòng đăng nhập"}), 401
        return f(*args, **kwargs)
    return decorated


ensure_initial_admins()
ensure_initial_devices()


@app.route('/')
def index():
    return render_template(
        'index.html',
        logged_in=bool(session.get("logged_in")),
        username=session.get("username", ""),
        admin_name=session.get("admin_name", "")
    )


@app.route('/device/<device_id>')
def device_detail(device_id):
    return render_template(
        'device.html',
        device_id=device_id,
        logged_in=bool(session.get("logged_in")),
        username=session.get("username", "")
    )


@app.route('/api/login', methods=['POST'])
def login():
    data = request.get_json(silent=True) or {}
    username = str(data.get("username", "")).strip()
    password = str(data.get("password", ""))

    acc = verify_admin(username, password)
    if acc:
        session["logged_in"] = True
        session["username"] = acc["username"]
        session["admin_name"] = acc["name"]
        return jsonify({
            "status": "success",
            "username": acc["username"],
            "admin_name": acc["name"]
        }), 200

    return jsonify({"status": "error", "message": "Sai tài khoản hoặc mật khẩu"}), 401


@app.route('/api/logout', methods=['POST'])
def logout():
    session.clear()
    return jsonify({"status": "success"}), 200


@app.route('/api/admins', methods=['GET'])
@api_login_required
def list_admins():
    admins = get_admins_map()
    items = []
    for key, acc in admins.items():
        if isinstance(acc, dict):
            uname = acc.get("username") or key
            items.append({
                "username": uname,
                "name": acc.get("name") or uname,
            })
    return jsonify({
        "status": "success",
        "current_username": session.get("username", ""),
        "current_name": session.get("admin_name", ""),
        "admins": items
    }), 200


@app.route('/api/admins', methods=['POST'])
@api_login_required
def add_admin():
    data = request.get_json(silent=True) or {}
    admin_name = str(data.get("name", "")).strip()
    username = str(data.get("username", "")).strip()
    password = str(data.get("password", "")).strip()

    if not admin_name or not username or not password:
        return jsonify({
            "status": "error",
            "message": "Vui lòng nhập đủ tên người quản trị, tài khoản và mật khẩu"
        }), 400

    admins = get_admins_map()
    for _, acc in admins.items():
        if isinstance(acc, dict) and str(acc.get("username", "")).strip() == username:
            return jsonify({"status": "error", "message": "Tài khoản này đã tồn tại"}), 400

    node_key = slugify_id(username, "admin")
    while ADMINS_REF.child(node_key).get() is not None:
        node_key = f"{slugify_id(username, 'admin')}_{datetime.now().strftime('%H%M%S')}"

    ADMINS_REF.child(node_key).set({
        "name": admin_name,
        "username": username,
        "password": password,
    })

    return jsonify({
        "status": "success",
        "admin": {"name": admin_name, "username": username}
    }), 201


@app.route('/api/fcm/register', methods=['POST'])
def register_fcm_token():
    data = request.get_json(silent=True) or {}
    token = str(data.get("token", "")).strip()
    platform = str(data.get("platform", "android")).strip() or "android"
    if not token:
        return jsonify({"status": "error", "message": "Thiếu FCM token"}), 400

    token_key = re.sub(r"[^a-zA-Z0-9_-]+", "_", token)[-64:] or "device_token"
    FCM_TOKENS_REF.child(token_key).set({
        "token": token,
        "platform": platform,
        "username": session.get("username", ""),
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    })
    return jsonify({"status": "success"}), 200


@app.route('/api/devices', methods=['GET'])
@api_login_required
def list_devices():
    raw_all = DEVICES_REF.get() or {}
    devices = [build_device_payload(dev_id, raw_all[dev_id]) for dev_id in raw_all]
    return jsonify({"status": "success", "devices": devices}), 200


@app.route('/api/devices', methods=['POST'])
@api_login_required
def add_device():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    room = str(data.get("room", "ESP32 Node")).strip() or "ESP32 Node"
    if not name:
        return jsonify({"status": "error", "message": "Vui lòng nhập tên máy lọc"}), 400

    base_id = slugify_id(data.get("id") or name, "device")
    existing = DEVICES_REF.get() or {}
    dev_id = base_id
    idx = 2
    while dev_id in existing:
        dev_id = f"{base_id}_{idx}"
        idx += 1

    tel = dict(DEFAULT_TELEMETRY, last_updated=datetime.now().strftime("%H:%M:%S"))
    new_dev = {
        "name": name,
        "room": room,
        "telemetry": tel,
        "control": dict(DEFAULT_CONTROL),
    }
    DEVICES_REF.child(dev_id).set(new_dev)
    record_history_point(dev_id, tel)
    return jsonify({"status": "success", "device": build_device_payload(dev_id, new_dev)}), 201


@app.route('/api/devices/<device_id>/rename', methods=['POST'])
@api_login_required
def rename_device(device_id):
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    room = data.get("room")
    if not name:
        return jsonify({"status": "error", "message": "Tên máy không được để trống"}), 400

    dev_ref = DEVICES_REF.child(device_id)
    if dev_ref.get() is None:
        return jsonify({"status": "error", "message": "Không tìm thấy thiết bị"}), 404

    upd = {"name": name}
    if room is not None and str(room).strip():
        upd["room"] = str(room).strip()

    dev_ref.update(upd)
    return jsonify({"status": "success", "device": build_device_payload(device_id, dev_ref.get())}), 200


@app.route('/api/devices/<device_id>', methods=['DELETE'])
@api_login_required
def delete_device(device_id):
    dev_ref = DEVICES_REF.child(device_id)
    if dev_ref.get() is None:
        return jsonify({"status": "error", "message": "Không tìm thấy thiết bị"}), 404

    dev_ref.delete()
    HISTORY_REF.child(device_id).delete()
    ALERT_STATE_REF.child(device_id).delete()
    return jsonify({"status": "success", "deleted_id": device_id}), 200


@app.route('/api/esp/update', methods=['POST'])
def esp_update():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"status": "error", "message": "Dữ liệu JSON không hợp lệ"}), 400

    device_id = slugify_id(data.get("device_id", "living_room"), "living_room")
    dev_ref = DEVICES_REF.child(device_id)
    current_dev = dev_ref.get()
    if current_dev is None:
        current_dev = {
            "name": f"Máy {device_id}",
            "room": "ESP32 Node",
            "telemetry": dict(DEFAULT_TELEMETRY),
            "control": dict(DEFAULT_CONTROL),
        }
        dev_ref.set(current_dev)

    tel_update = {}
    if "pm25" in data:
        tel_update["pm25"] = int(data["pm25"])
    if "pm10" in data:
        tel_update["pm10"] = int(data["pm10"])
    if "temperature" in data:
        tel_update["temperature"] = round(float(data["temperature"]), 1)
    if "humidity" in data:
        tel_update["humidity"] = int(data["humidity"])
    if "filter_life" in data:
        tel_update["filter_life"] = int(data["filter_life"])

    tel_update["last_updated"] = datetime.now().strftime("%H:%M:%S")
    dev_ref.child("telemetry").update(tel_update)

    updated_raw = dev_ref.get() or {}
    updated_tel = updated_raw.get("telemetry") or dict(DEFAULT_TELEMETRY)
    record_history_point(device_id, updated_tel)
    maybe_notify_alert(device_id, updated_raw)

    payload = build_device_payload(device_id, updated_raw)
    return jsonify({
        "status": "success",
        "device_id": device_id,
        "power": payload["power"],
        "mode": payload["mode"],
        "fan_speed": payload["fan_speed"]
    }), 200


@app.route('/api/status', methods=['GET'])
@api_login_required
def get_status():
    device_id = request.args.get("device_id", "living_room")
    raw_dev = DEVICES_REF.child(device_id).get()
    if raw_dev is None:
        return jsonify({"status": "error", "message": "Không tìm thấy thiết bị"}), 404

    sync_history_from_telemetry_if_needed(device_id, raw_dev)
    return jsonify(build_device_payload(device_id, raw_dev)), 200


@app.route('/api/control', methods=['POST'])
@api_login_required
def control_device():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"status": "error"}), 400

    device_id = data.get("device_id", "living_room")
    dev_ref = DEVICES_REF.child(device_id)
    current_dev = dev_ref.get()
    if current_dev is None:
        return jsonify({"status": "error", "message": "Không tìm thấy thiết bị"}), 404

    current_ctrl = current_dev.get("control") or dict(DEFAULT_CONTROL)
    current_tel = current_dev.get("telemetry") or dict(DEFAULT_TELEMETRY)

    power = bool(data["power"]) if "power" in data else bool(current_ctrl.get("power", True))
    mode = data["mode"] if "mode" in data else current_ctrl.get("mode", "auto")
    pm25 = int(current_tel.get("pm25", 0))

    ctrl_update = {}
    if "power" in data:
        ctrl_update["power"] = power

    if "fan_speed" in data:
        fan_speed = max(0, min(100, int(data["fan_speed"])))
        mode = "manual"
        ctrl_update["fan_speed"] = fan_speed
        ctrl_update["mode"] = mode
    elif "mode" in data or "power" in data:
        fan_speed = resolve_fan_speed(power, mode, current_ctrl.get("fan_speed", 45), pm25)
        ctrl_update["mode"] = mode
        ctrl_update["fan_speed"] = fan_speed

    if ctrl_update:
        dev_ref.child("control").update(ctrl_update)

    return jsonify({"status": "success", "state": build_device_payload(device_id, dev_ref.get())}), 200


@app.route('/api/history/<device_id>', methods=['GET'])
@api_login_required
def get_history(device_id):
    period = request.args.get("period", "hourly")
    dev_hist = HISTORY_REF.child(device_id).get() or {}
    raw_dev = DEVICES_REF.child(device_id).get() or {}
    tel = raw_dev.get("telemetry") or {}

    if period == "daily":
        daily_map = dev_hist.get("daily") or {}
        rows = sorted(
            [v for v in daily_map.values() if isinstance(v, dict) and "pm25" in v],
            key=lambda x: x.get("date", "")
        )
        if not rows and "pm25" in tel:
            record_history_point(device_id, tel)
            rows = [{
                "date": datetime.now().strftime("%Y-%m-%d"),
                "pm25": float(tel.get("pm25", 0)),
                "pm10": float(tel.get("pm10", 0)),
                "temperature": float(tel.get("temperature", 0)),
                "humidity": int(tel.get("humidity", 0)),
            }]
        return jsonify({"status": "success", "period": "daily", "rows": rows}), 200

    hourly_map = dev_hist.get("hourly") or {}
    flat_rows = []
    for date_key in sorted(hourly_map.keys()):
        day_hours = hourly_map[date_key] or {}
        if not isinstance(day_hours, dict):
            continue
        for h_key in sorted(day_hours.keys()):
            raw_item = day_hours[h_key]
            if isinstance(raw_item, dict) and "pm25" in raw_item:
                item = dict(raw_item)
                item["label"] = f"{date_key[5:]} {h_key}"
                flat_rows.append(item)

    if not flat_rows and "pm25" in tel:
        record_history_point(device_id, tel)
        now = datetime.now()
        flat_rows = [{
            "time": now.strftime("%H:00"),
            "label": now.strftime("%H:%M"),
            "pm25": float(tel.get("pm25", 0)),
            "pm10": float(tel.get("pm10", 0)),
            "temperature": float(tel.get("temperature", 0)),
            "humidity": int(tel.get("humidity", 0)),
        }]

    return jsonify({"status": "success", "period": "hourly", "rows": flat_rows[-24:]}), 200


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)