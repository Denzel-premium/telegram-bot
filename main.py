import datetime
import html
import json
import threading
import time
import traceback
import urllib.parse
import telebot
from telebot import apihelper

from config import ADMIN_ID, TOKEN
from db import *

apihelper.CONNECT_TIMEOUT = 10
apihelper.READ_TIMEOUT = 25

bot = telebot.TeleBot(TOKEN, threaded=True, num_threads=16)

# ================= STORAGE & TTL CACHE =================
temp_access = {}
sent_videos = {}
current_folder = {}
admin_states = {}
user_pending_folder = {}
user_qr_msg_id = {}         # {(chat_id, uid, pid): message_id}
user_demo_msg_ids = {}      # {(chat_id, uid): [message_ids]}
user_start_msg_ids = {}     # {(chat_id, uid): [message_ids]}
user_files_end_msg_id = {}  # {(chat_id, uid): message_id}
all_user_ids = set()
channel_folder = "DEFAULT"

BUNDLE_ID = "ALL_ACCESS_BUNDLE"
FOLDER_PASS_PREFIX = "FOLDER_PASS:"
DEFAULT_DEMO_SECONDS = 300
DEFAULT_PLANS_HEADER = "<b>📦 ALL PLANS & BUNDLES</b>\n<b>Apne hisab se plan ya bundle chunein.</b>"
DEFAULT_VIP_NAME = "Main VIP"

USERS_PAGE_SIZE = 7
MAX_STATS_SCAN_USERS = 1000

VIP_ALIAS_KEYS = {
    "ONLINE_VIP_PLAN",
    "VIP",
    "ONLINE_VIP",
    "MAIN_VIP",
    "PREMIUM",
    "VIP_PLAN",
    "LIFETIME_VIP",
}

_lock = threading.RLock()
_plans_cache = {"ts": 0.0, "data": None}
_folders_cache = {"ts": 0.0, "data": None}
_users_cache = {"ts": 0.0, "data": None}
_grants_cache = {}          # uid -> (ts, dict)
_folder_vids_cache = {}     # folder -> (ts, list)
_stats_cache = {"ts": 0.0, "data": None}
_stats_bucket_keys = {}     # short_key -> bucket_name
_stats_computing = False

_PLANS_CACHE_TTL = 45.0
_FOLDERS_CACHE_TTL = 30.0
_USERS_CACHE_TTL = 60.0
_GRANTS_CACHE_TTL = 20.0
_FOLDER_VIDS_CACHE_TTL = 25.0
_STATS_CACHE_TTL = 45.0


def is_folder_pass_id(pid):
    return isinstance(pid, str) and pid.startswith(FOLDER_PASS_PREFIX)


def folder_from_pass_id(pid):
    return pid[len(FOLDER_PASS_PREFIX):].strip()


def make_folder_pass_id(folder):
    return f"{FOLDER_PASS_PREFIX}{folder.strip()}"


def _normalize_key(val):
    return str(val or "").strip().lower().replace("-", "_").replace(" ", "_")


def _get_default_upi():
    return str(get_config("upi_id") or get_config("upi") or "").strip()


def _bucket_key(bucket):
    if bucket in {"ALL", "FP"}:
        return bucket
    key = f"P{abs(hash(bucket)) % 1000000}"
    with _lock:
        _stats_bucket_keys[key] = bucket
    return key


def _resolve_bucket(key):
    if key in {"ALL", "FP"}:
        return key
    with _lock:
        return _stats_bucket_keys.get(key, key)


def invalidate_plans_cache():
    with _lock:
        _plans_cache["ts"] = 0.0
        _plans_cache["data"] = None
        _stats_cache["ts"] = 0.0


def invalidate_folder_videos_cache(folder=None):
    with _lock:
        if folder:
            _folder_vids_cache.pop(folder, None)
        else:
            _folder_vids_cache.clear()
        _folders_cache["ts"] = 0.0
        _stats_cache["ts"] = 0.0


def invalidate_user_grants_cache(uid):
    with _lock:
        _grants_cache.pop(int(uid), None)
        _stats_cache["ts"] = 0.0


def get_cached_folders(force_reload=False):
    now = time.time()
    with _lock:
        if (
            not force_reload
            and _folders_cache["data"] is not None
            and (now - _folders_cache["ts"]) < _FOLDERS_CACHE_TTL
        ):
            return list(_folders_cache["data"])
    try:
        data = list(get_folders() or [])
    except Exception as e:
        print("get_folders error:", e)
        data = list(_folders_cache["data"] or [])
    with _lock:
        _folders_cache["data"] = data
        _folders_cache["ts"] = time.time()
    return list(data)


def get_cached_folder_videos(folder, force_reload=False):
    now = time.time()
    with _lock:
        cached = _folder_vids_cache.get(folder)
        if not force_reload and cached and (now - cached[0]) < _FOLDER_VIDS_CACHE_TTL:
            return list(cached[1])
    try:
        vids = list(get_videos(folder) or [])
    except Exception as e:
        print("get_videos error:", e)
        vids = list(cached[1]) if cached else []
    with _lock:
        _folder_vids_cache[folder] = (time.time(), vids)
    return list(vids)


def discover_all_user_ids_from_db():
    """Kisi bhi DB helper/source se user IDs merge karta hai; kuch delete/modify nahi karta."""
    found = set()

    try:
        for u in (get_all_users() or []):
            if str(u).isdigit():
                found.add(int(u))
    except Exception as e:
        print("discover get_all_users err:", e)

    for u in list(all_user_ids):
        if str(u).isdigit():
            found.add(int(u))

    for fn_name in (
        "get_premium_users",
        "get_all_premium_users",
        "get_vip_users",
        "get_pending",
        "get_all_grants_uids",
        "get_folder_access_uids",
    ):
        fn = globals().get(fn_name)
        if not callable(fn):
            continue
        try:
            for item in (fn() or []):
                if isinstance(item, dict):
                    raw_id = item.get("user_id") or item.get("uid") or item.get("id")
                else:
                    raw_id = item
                if raw_id is not None and str(raw_id).isdigit():
                    found.add(int(raw_id))
        except Exception:
            pass

    return sorted(found)


def get_cached_users(force_reload=False):
    now = time.time()
    with _lock:
        if (
            not force_reload
            and _users_cache["data"] is not None
            and (now - _users_cache["ts"]) < _USERS_CACHE_TTL
        ):
            return list(_users_cache["data"])
    try:
        merged = discover_all_user_ids_from_db()
    except Exception as e:
        print("discover users error:", e)
        merged = list(_users_cache["data"] or [])
    with _lock:
        _users_cache["data"] = merged
        _users_cache["ts"] = time.time()
    return list(merged)


# ================= PLANS & EXPIRY HELPERS =================
def get_plans_menu_header():
    custom = (get_config("plans_header_text") or "").strip()
    if custom:
        return f"<b>{html.escape(custom)}</b>"
    return DEFAULT_PLANS_HEADER


def collect_all_db_videos():
    vids = []
    for f in get_cached_folders():
        for v in get_cached_folder_videos(f):
            fid = v.get("file_id") if isinstance(v, dict) else v
            if fid and fid not in vids:
                vids.append(fid)
    return vids


def default_plans():
    base_price = str(get_config("price") or "29")
    base_upi = _get_default_upi()
    vip_name = (get_config("vip_plan_name") or DEFAULT_VIP_NAME).strip() or DEFAULT_VIP_NAME
    vip_days_raw = str(get_config("vip_days") or "0").strip()
    vip_days = int(vip_days_raw) if vip_days_raw.isdigit() else 0

    return {
        "ONLINE_VIP_PLAN": {
            "name": vip_name,
            "price": base_price,
            "days": vip_days,
            "folders": [],
            "videos": [],
            "display_video_count": None,
            "demos": [],
            "deleted_demos": [],
            "upi_id": base_upi,
            "renew_price": "",
            "renew_window_days": 0,
            "configured": str(get_config("vip_configured") or "1") == "1",
            "enabled": True,
            "show_videos_count": True,
            "show_folders_count": True,
            "demo": {"file_id": None, "type": None, "text": ""},
        },
        BUNDLE_ID: {
            "name": "All Plan Bundle",
            "price": "199",
            "days": 0,
            "included_plans": ["ONLINE_VIP_PLAN"],
            "folders": [],
            "videos": [],
            "display_video_count": None,
            "demos": [],
            "deleted_demos": [],
            "upi_id": base_upi,
            "renew_price": "",
            "renew_window_days": 0,
            "configured": False,
            "enabled": True,
            "show_videos_count": True,
            "show_folders_count": True,
            "demo": {"file_id": None, "type": None, "text": ""},
            "is_bundle": True,
        },
    }


def load_plans(force_reload=False):
    now = time.time()
    with _lock:
        if (
            not force_reload
            and _plans_cache["data"] is not None
            and (now - _plans_cache["ts"]) < _PLANS_CACHE_TTL
        ):
            return {k: dict(v) if isinstance(v, dict) else v for k, v in _plans_cache["data"].items()}

    raw = get_config("plans_registry")
    plans = default_plans()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for pid, pdata in parsed.items():
                    merged = plans.get(pid, {
                        "name": pid,
                        "price": "49",
                        "days": 0,
                        "folders": [],
                        "videos": [],
                        "display_video_count": None,
                        "demos": [],
                        "deleted_demos": [],
                        "upi_id": "",
                        "renew_price": "",
                        "renew_window_days": 0,
                        "configured": True,
                        "enabled": True,
                        "show_videos_count": True,
                        "show_folders_count": True,
                        "demo": {"file_id": None, "type": None, "text": ""},
                    })
                    merged.update(pdata or {})
                    if not isinstance(merged.get("demo"), dict):
                        merged["demo"] = {"file_id": None, "type": None, "text": ""}
                    if not isinstance(merged.get("demos"), list):
                        merged["demos"] = []
                    if not isinstance(merged.get("deleted_demos"), list):
                        merged["deleted_demos"] = []
                    if not isinstance(merged.get("videos"), list):
                        merged["videos"] = []
                    if not isinstance(merged.get("folders"), list):
                        merged["folders"] = []
                    plans[pid] = merged
        except Exception as e:
            print("load_plans error:", e)

    with _lock:
        _plans_cache["data"] = plans
        _plans_cache["ts"] = time.time()
    return {k: dict(v) if isinstance(v, dict) else v for k, v in plans.items()}


def save_plans(plans):
    set_config("plans_registry", json.dumps(plans))
    with _lock:
        _plans_cache["data"] = {k: dict(v) if isinstance(v, dict) else v for k, v in (plans or {}).items()}
        _plans_cache["ts"] = time.time()
        _stats_cache["ts"] = 0.0


def _get_plan_demos_list(plan):
    if not isinstance(plan, dict):
        return []
    demos = list(plan.get("demos") or [])
    if not demos and isinstance(plan.get("demo"), dict):
        d = plan["demo"]
        if d.get("file_id") or (d.get("text") or "").strip():
            demos = [dict(d)]
    return demos


def _sync_plan_demo_pointer(plan):
    demos = list(plan.get("demos") or [])
    plan["demo"] = dict(demos[-1]) if demos else {"file_id": None, "type": None, "text": ""}


def seed_existing_videos_and_folders_into_plans():
    """Sirf VIP videos sync karta hai; demos aur trash ko auto-restore/touch nahi karta."""
    try:
        plans = load_plans(force_reload=True)
        changed = False
        vip = plans.setdefault("ONLINE_VIP_PLAN", {})
        db_vids = collect_all_db_videos()
        existing_vids = list(vip.get("videos") or [])
        for fid in db_vids:
            if fid not in existing_vids:
                existing_vids.append(fid)
                changed = True
        if existing_vids != (vip.get("videos") or []):
            vip["videos"] = existing_vids
        if changed:
            vip["configured"] = True
            save_plans(plans)
    except Exception as e:
        print("seed_existing_videos_and_folders_into_plans error:", e)


def get_own_plan_demos(plan_id, plans=None):
    """Sirf explicitly set demos return karta hai; paid/DB videos ko kabhi demo me nahi daalta."""
    if plans is None:
        plans = load_plans()
    plan = (plans or {}).get(plan_id) or {}
    out = []

    if isinstance(plan.get("demos"), list):
        for d in plan["demos"]:
            if isinstance(d, dict) and (d.get("file_id") or (d.get("text") or "").strip()):
                out.append(d)

    if not out and isinstance(plan.get("demo"), dict):
        d = plan["demo"]
        if d.get("file_id") or (d.get("text") or "").strip():
            out.append(d)

    if not out and plan_id == BUNDLE_ID:
        for sub_id in plan.get("included_plans") or ["ONLINE_VIP_PLAN"]:
            sub_demos = get_own_plan_demos(sub_id, plans)
            if sub_demos:
                return sub_demos

    return out


def is_plan_configured(pid, pdata):
    if not isinstance(pdata, dict):
        return False
    if pdata.get("enabled") is False:
        return False
    if pid == "ONLINE_VIP_PLAN":
        return str(get_config("vip_configured") or "1") == "1" and pdata.get("enabled") is not False
    if pid == BUNDLE_ID or pdata.get("is_bundle"):
        return bool(pdata.get("configured")) and bool(
            pdata.get("included_plans") or pdata.get("folders") or pdata.get("videos")
        )
    has_price = str(pdata.get("price") or "").strip() not in {"", "0", "None"}
    has_content = bool(pdata.get("folders")) or bool(pdata.get("videos")) or bool(get_own_plan_demos(pid, {pid: pdata}))
    return bool(pdata.get("configured")) or (has_price and has_content)


def _plan_price_num(pdata):
    try:
        return float(str(pdata.get("price") or 0).strip())
    except Exception:
        return 0.0


def get_sorted_configured_plans(plans):
    items = []
    for pid, pdata in (plans or {}).items():
        if not is_plan_configured(pid, pdata):
            continue
        is_top_bundle = 1 if (pid == BUNDLE_ID or pdata.get("is_bundle")) else 0
        items.append((is_top_bundle, _plan_price_num(pdata), pid, pdata))
    items.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [(pid, pdata) for _, _, pid, pdata in items]


def _plan_video_count_text(pid, pdata):
    vids = list((pdata or {}).get("videos") or [])
    if vids:
        return f" • {len(vids)} VID"
    flds = list((pdata or {}).get("folders") or [])
    if flds:
        total = sum(len(get_cached_folder_videos(f)) for f in flds)
        return f" • {total} VID" if total else ""
    if pid == "ONLINE_VIP_PLAN":
        total = sum(len(get_cached_folder_videos(f)) for f in get_cached_folders())
        return f" • {total} VID" if total else ""
    return ""


def get_demo_delete_seconds(plan_id=None):
    plans = load_plans()
    if plan_id and plan_id in plans:
        p_sec = plans[plan_id].get("demo_delete_seconds")
        if p_sec is not None and int(p_sec) > 0:
            return int(p_sec)
    cfg = get_config("demo_delete_seconds")
    if cfg and str(cfg).isdigit() and int(cfg) > 0:
        return int(cfg)
    return DEFAULT_DEMO_SECONDS


def load_user_grants(uid, force_reload=False):
    uid = int(uid)
    now = time.time()
    with _lock:
        cached = _grants_cache.get(uid)
        if not force_reload and cached and (now - cached[0]) < _GRANTS_CACHE_TTL:
            return dict(cached[1])
    raw = get_config(f"user_grants_{uid}")
    data = {}
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                data = parsed
        except Exception:
            data = {}
    with _lock:
        _grants_cache[uid] = (time.time(), data)
    return dict(data)


def save_user_grants(uid, grants):
    uid = int(uid)
    set_config(f"user_grants_{uid}", json.dumps(grants))
    with _lock:
        _grants_cache[uid] = (time.time(), dict(grants or {}))
        _stats_cache["ts"] = 0.0


def expand_plan_targets(plan_id, plans=None, seen=None):
    if plans is None:
        plans = load_plans()
    if seen is None:
        seen = set()
    if plan_id in seen:
        return {"plans": set(), "folders": set(), "videos": []}
    seen.add(plan_id)

    plan = plans.get(plan_id, {})
    target_plans = {plan_id}
    target_folders = set(plan.get("folders") or [])
    target_videos = list(plan.get("videos") or [])

    if plan_id == BUNDLE_ID or plan.get("is_bundle"):
        for sub_id in plan.get("included_plans") or []:
            sub = expand_plan_targets(sub_id, plans, seen)
            target_plans.update(sub["plans"])
            target_folders.update(sub["folders"])
            target_videos.extend(sub["videos"])

    dedup_videos = list(dict.fromkeys(target_videos))
    return {"plans": target_plans, "folders": target_folders, "videos": dedup_videos}


def get_active_grants(uid, now=None):
    if now is None:
        now = time.time()
    grants = load_user_grants(uid)
    return {
        pid: info
        for pid, info in grants.items()
        if float(info.get("expires_at") or 0) == 0 or float(info.get("expires_at") or 0) > now
    }


def is_plan_active(uid, plan_id, now=None):
    if now is None:
        now = time.time()
    if is_folder_pass_id(plan_id):
        return has_any_folder_access(uid, folder_from_pass_id(plan_id), now)
    active = get_active_grants(uid, now)
    if plan_id in active:
        return True
    plans = load_plans()
    for gid in active:
        if plan_id in expand_plan_targets(gid, plans)["plans"]:
            return True
    if plan_id == "ONLINE_VIP_PLAN":
        try:
            if is_premium(uid) and "ONLINE_VIP_PLAN" not in load_user_grants(uid):
                return True
        except Exception:
            pass
    return False


def _resolve_folder_name(folder):
    target = (folder or "").strip()
    if not target:
        return target
    all_folders = get_cached_folders()
    if target in all_folders:
        return target
    low = target.lower()
    for f in all_folders:
        if str(f).strip().lower() == low:
            return f
    return target


def has_any_folder_access(uid, folder, now=None):
    """STRICT: Folder Pass sirf alag se kharidne par unlock hoga; VIP/Bundle se auto-unlock nahi hoga."""
    if is_admin(uid):
        return True
    resolved = _resolve_folder_name(folder)
    try:
        if has_folder_access_db(uid, resolved) or has_folder_access_db(uid, folder):
            return True
    except Exception:
        pass
    pass_key = make_folder_pass_id(resolved)
    active = get_active_grants(uid, now)
    return pass_key in active or make_folder_pass_id(folder) in active


def get_user_accessible_folders(uid, now=None):
    all_folders = get_cached_folders()
    if is_admin(uid):
        return all_folders
    return [f for f in all_folders if has_any_folder_access(uid, f, now)]


def get_effective_plan_price(uid, plan_id, plan=None):
    if is_folder_pass_id(plan_id):
        fname = folder_from_pass_id(plan_id)
        price = str(get_config(f"folder_price_{fname}") or "49")
        return price, False, 0
    if plan is None:
        plan = load_plans().get(plan_id, {})
    normal_price = str(plan.get("price") or get_config("price") or "29")
    renew_price = str(plan.get("renew_price") or "").strip()
    renew_days = int(plan.get("renew_window_days") or 0)

    if renew_price and renew_days > 0:
        info = load_user_grants(uid).get(plan_id) or {}
        expired_at = float(info.get("expired_at") or 0)
        if expired_at > 0:
            deadline = expired_at + (renew_days * 86400)
            now = time.time()
            if now <= deadline:
                return renew_price, True, max(1, int((deadline - now) // 3600))
    return normal_price, False, 0


def format_expiry_text(expires_at):
    if not expires_at or float(expires_at) == 0:
        return "LIFETIME"
    ts = float(expires_at)
    dt = datetime.datetime.fromtimestamp(ts)
    rem = ts - time.time()
    if rem <= 0:
        return f"EXPIRED ({dt.strftime('%d %b %Y, %I:%M %p')})"
    days = int(rem // 86400)
    hours = int((rem % 86400) // 3600)
    return f"{dt.strftime('%d %b %Y, %I:%M %p')} ({days}d {hours}h left)"


def format_bold_caption(raw_text):
    clean = (raw_text or "").strip().replace("<b>", "").replace("</b>", "")
    return f"<b>{html.escape(clean or 'VIDEO')}</b>"


def get_video_caption_html(extra_note=""):
    base = get_config("video_caption")
    text = format_bold_caption(base or "PREMIUM VIDEO")
    if extra_note:
        text += f"\n<b>{html.escape(extra_note)}</b>"
    return text


def grant_plan_access(uid, plan_id):
    uid = int(uid)
    now = time.time()

    if is_folder_pass_id(plan_id):
        fname = _resolve_folder_name(folder_from_pass_id(plan_id))
        grant_folder_access_db(uid, fname)
        set_config(f"folder_time_{uid}_{fname}", str(now))
        grants = load_user_grants(uid, force_reload=True)
        grants[make_folder_pass_id(fname)] = {"granted_at": now, "expires_at": 0, "expired_at": 0, "days": 0}
        save_user_grants(uid, grants)
        return 0

    plans = load_plans()
    days = int((plans.get(plan_id) or {}).get("days") or 0)
    expires_at = 0 if days <= 0 else now + (days * 86400)

    grants = load_user_grants(uid, force_reload=True)
    expanded = expand_plan_targets(plan_id, plans)
    for target_pid in expanded["plans"]:
        grants[target_pid] = {"granted_at": now, "expires_at": expires_at, "expired_at": 0, "days": days}
        if target_pid == "ONLINE_VIP_PLAN":
            add_premium(uid)
            set_config(f"vip_time_{uid}", str(now))
    save_user_grants(uid, grants)
    return expires_at


def revoke_plan_access(uid, plan_id="ALL"):
    uid = int(uid)
    grants = load_user_grants(uid, force_reload=True)
    plans = load_plans()
    now = time.time()

    if plan_id == "ALL":
        for pid in list(grants.keys()):
            grants[pid]["expires_at"] = now
            grants[pid]["expired_at"] = now
        save_user_grants(uid, grants)
        remove_premium(uid)
        set_config(f"vip_time_{uid}", "None")
        for f in get_cached_folders():
            revoke_folder_access_db(uid, f)
            set_config(f"folder_time_{uid}_{f}", "None")
        return

    if is_folder_pass_id(plan_id):
        fname = _resolve_folder_name(folder_from_pass_id(plan_id))
        revoke_folder_access_db(uid, fname)
        set_config(f"folder_time_{uid}_{fname}", "None")
        if plan_id in grants:
            grants[plan_id]["expires_at"] = now
            grants[plan_id]["expired_at"] = now
            save_user_grants(uid, grants)
        return

    expanded = expand_plan_targets(plan_id, plans)
    for pid in expanded["plans"]:
        if pid in grants:
            grants[pid]["expires_at"] = now
            grants[pid]["expired_at"] = now
        if pid == "ONLINE_VIP_PLAN":
            remove_premium(uid)
            set_config(f"vip_time_{uid}", "None")
    save_user_grants(uid, grants)


def has_pending_request(uid):
    try:
        pending = get_pending() or []
        return any(int(item.get("user_id")) == int(uid) for item in pending)
    except Exception:
        return bool(get_config(f"pending_active_{uid}") == "1")


def _build_admin_payment_kb(uid, pid):
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("✅ APPROVE", callback_data=f"adm_app_{uid}_{pid}"),
        telebot.types.InlineKeyboardButton("❌ REJECT", callback_data=f"adm_rej_{uid}_{pid}"),
        telebot.types.InlineKeyboardButton("✏️ EDIT PLAN", callback_data=f"adm_edit_{uid}"),
        telebot.types.InlineKeyboardButton("🚫 REVOKE", callback_data=f"adm_rev_{uid}_{pid}"),
    )
    return kb


def notify_admin_payment_request(uid, pid, file_id):
    if not ADMIN_ID:
        return
    price, _, _ = get_effective_plan_price(uid, pid)
    kb = _build_admin_payment_kb(uid, pid)
    try:
        bot.send_photo(
            ADMIN_ID,
            file_id,
            caption=(
                f"<b>📩 NEW PAYMENT SCREENSHOT</b>\n"
                f"<b>👤 USER:</b> <code>{uid}</code>\n"
                f"<b>📦 PLAN/PASS:</b> <code>{html.escape(pid)}</code>\n"
                f"<b>💰 PRICE:</b> ₹{html.escape(str(price))}"
            ),
            reply_markup=kb,
            parse_mode="HTML",
        )
    except Exception as e:
        print("Admin notify error:", e)


def safe_answer_cb(call, text=None, alert=False):
    try:
        bot.answer_callback_query(call.id, text=text, show_alert=alert)
    except Exception as e:
        print("answer_callback_query error:", e)


def _is_photo_message(msg):
    return bool(getattr(msg, "photo", None)) or getattr(msg, "content_type", None) == "photo"


def _delete_ids_quietly(chat_id, msg_ids, keep_ids=None):
    keep = set(keep_ids or [])
    for mid in set(msg_ids or []):
        if not mid or mid in keep:
            continue
        try:
            bot.delete_message(chat_id, mid)
        except Exception:
            pass


def _clear_user_start_messages(chat_id, uid, keep_msg_id=None):
    mids = user_start_msg_ids.pop((chat_id, uid), [])
    _delete_ids_quietly(chat_id, mids, keep_ids={keep_msg_id} if keep_msg_id else None)


def _clear_user_demos_only(chat_id, uid, keep_msg_ids=None):
    demo_ids = user_demo_msg_ids.pop((chat_id, uid), [])
    _delete_ids_quietly(chat_id, demo_ids, keep_ids=keep_msg_ids)


def _clear_user_qr_only(chat_id, uid, keep_msg_id=None):
    keys_to_del = [k for k in user_qr_msg_id if k[0] == chat_id and k[1] == uid]
    for k in keys_to_del:
        qr_mid = user_qr_msg_id.pop(k, None)
        if qr_mid and qr_mid != keep_msg_id:
            try:
                bot.delete_message(chat_id, qr_mid)
            except Exception:
                pass


def _clear_user_demo_and_qr(chat_id, uid, keep_qr_msg_id=None):
    _clear_user_demos_only(chat_id, uid)
    _clear_user_qr_only(chat_id, uid, keep_msg_id=keep_qr_msg_id)


def _clear_user_files_end_bar(chat_id, uid, keep_msg_id=None):
    mid = user_files_end_msg_id.pop((chat_id, uid), None)
    if mid and mid != keep_msg_id:
        _delete_ids_quietly(chat_id, [mid])


def _edit_or_replace_menu(chat_id, message_id, text, reply_markup, content_type=None, msg=None):
    if msg is not None and _is_photo_message(msg):
        try:
            bot.delete_message(chat_id, message_id)
        except Exception:
            pass
        bot.send_message(chat_id, text, reply_markup=reply_markup, parse_mode="HTML")
        return

    if content_type == "photo":
        try:
            bot.edit_message_caption(text, chat_id, message_id, reply_markup=reply_markup, parse_mode="HTML")
            return
        except Exception:
            pass
    try:
        bot.edit_message_text(text, chat_id, message_id, reply_markup=reply_markup, parse_mode="HTML")
        return
    except Exception:
        pass
    try:
        bot.edit_message_reply_markup(chat_id, message_id, reply_markup=reply_markup)
    except Exception:
        bot.send_message(chat_id, text, reply_markup=reply_markup, parse_mode="HTML")


# ================= STARTUP FIXERS & EXPIRY WORKER =================
def auto_fix_old_users_timestamp():
    try:
        seed_existing_videos_and_folders_into_plans()
        get_cached_users(force_reload=True)
    except Exception as e:
        print("Auto-Fixer Error:", e)


threading.Thread(target=auto_fix_old_users_timestamp, daemon=True).start()


def expiry_worker():
    while True:
        try:
            now = time.time()
            for item in (get_expired(now) or []):
                for mid in item.get("message_ids", []):
                    try:
                        bot.delete_message(item["chat_id"], mid)
                    except Exception:
                        pass
                delete_expiry(item["_id"])
        except Exception as e:
            print("Expiry worker error:", e)
        time.sleep(60)


threading.Thread(target=expiry_worker, daemon=True).start()


# ================= HELPER FUNCTIONS =================
def is_admin(user_id):
    if not ADMIN_ID:
        return False
    uid_str = str(user_id).strip()
    admin_vals = [x.strip() for x in str(ADMIN_ID).split(",") if x.strip()]
    return uid_str in admin_vals


def _save_user_meta(user):
    if not user:
        return
    uid = int(user.id)
    username = (getattr(user, "username", None) or "").strip()
    full_name = " ".join(
        x for x in [getattr(user, "first_name", None), getattr(user, "last_name", None)] if x
    ).strip()
    raw = get_config(f"user_meta_{uid}")
    meta = {}
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                meta = parsed
        except Exception:
            meta = {}
    if username:
        meta["username"] = username
    if full_name:
        meta["name"] = full_name
    set_config(f"user_meta_{uid}", json.dumps(meta))


def track_user(user_id, user_obj=None):
    all_user_ids.add(user_id)
    try:
        add_user(user_id)
    except Exception:
        pass
    if user_obj is not None:
        try:
            _save_user_meta(user_obj)
        except Exception:
            pass


def get_user_display_label(uid):
    uid = int(uid)
    username = ""
    raw = get_config(f"user_meta_{uid}")
    if raw:
        try:
            meta = json.loads(raw)
            if isinstance(meta, dict):
                username = (meta.get("username") or "").strip()
        except Exception:
            pass
    uname_txt = f"@{username.lstrip('@')}" if username else "No username"
    return f"<code>{uid}</code> • <b>{html.escape(uname_txt)}</b>"


def _resolve_user_id_query(raw_query):
    q = (raw_query or "").strip()
    if not q:
        return None
    if q.isdigit():
        return int(q)
    target = q.lstrip("@").strip().lower()
    for uid in get_cached_users()[:MAX_STATS_SCAN_USERS]:
        raw_meta = get_config(f"user_meta_{uid}")
        if not raw_meta:
            continue
        try:
            meta = json.loads(raw_meta)
            if isinstance(meta, dict):
                uname = (meta.get("username") or "").lstrip("@").strip().lower()
                if uname and uname == target:
                    return int(uid)
        except Exception:
            pass
    return None


def _format_tenure(granted_at, now=None):
    if now is None:
        now = time.time()
    ts = float(granted_at or 0)
    if ts <= 0:
        return "Days N/A"
    elapsed = max(0.0, now - ts)
    days = int(elapsed // 86400)
    hours = int((elapsed % 86400) // 3600)
    return f"{days}d {hours}h se liya"


def _get_user_grant_date_text(uid, pid=None):
    grants = load_user_grants(uid)
    info = None
    if pid and pid in grants:
        info = grants[pid]
    elif grants:
        info = max(grants.values(), key=lambda x: float((x or {}).get("granted_at") or 0))

    ts = float((info or {}).get("granted_at") or 0)
    if ts <= 0 and pid == "ONLINE_VIP_PLAN":
        raw_t = get_config(f"vip_time_{uid}")
        if raw_t and str(raw_t).replace(".", "", 1).isdigit():
            ts = float(raw_t)

    if ts <= 0:
        return "Date N/A"
    dt = datetime.datetime.fromtimestamp(ts)
    days = max(0, int((time.time() - ts) // 86400))
    return f"{dt.strftime('%d %b %Y')} ({days}d)"


def _primary_plan_tag(uid):
    active = get_active_grants(uid)
    if not active:
        return "NO_PLAN"
    for key in active.keys():
        if not is_folder_pass_id(key):
            return key
    return next(iter(active.keys()))


def _build_user_detail_card(uid):
    uid = int(uid)
    now = time.time()
    folders = get_cached_folders()
    plans = load_plans()
    active_grants = get_active_grants(uid, now)

    lines = [
        "<b>🔍 USER FULL DETAILS</b>",
        f"• <b>User:</b> {get_user_display_label(uid)}",
        "",
        "<b>📦 ACTIVE PLANS</b>",
    ]

    if active_grants:
        for pid, info in active_grants.items():
            exp = float(info.get("expires_at") or 0)
            granted_at = float(info.get("granted_at") or 0)
            pname = (
                f"{folder_from_pass_id(pid)} Pass"
                if is_folder_pass_id(pid)
                else (plans.get(pid, {}).get("name") or pid).strip()
            )
            grant_date = (
                datetime.datetime.fromtimestamp(granted_at).strftime("%d %b %Y, %I:%M %p")
                if granted_at > 0
                else "Date N/A"
            )
            exp_txt = "LIFETIME" if exp == 0 else format_expiry_text(exp)
            tenure_txt = _format_tenure(granted_at, now)
            lines.append(
                f"  - <b>{html.escape(pname)}</b> (<code>{html.escape(pid)}</code>)\n"
                f"    📅 Liya: <b>{html.escape(grant_date)}</b>\n"
                f"    ⏳ Expiry: <b>{html.escape(exp_txt)}</b>\n"
                f"    🗓 Tenure: <b>{html.escape(tenure_txt)}</b>"
            )
    else:
        lines.append("  - <i>Koi active plan nahi liya hai.</i>")

    unlocked = [f for f in folders if has_any_folder_access(uid, f, now)]
    if unlocked:
        lines.append("")
        lines.append("<b>📂 UNLOCKED FOLDER PASSES:</b> " + ", ".join(f"<code>{html.escape(f)}</code>" for f in unlocked))

    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("✏️ EDIT PLAN", callback_data=f"adm_edit_{uid}"),
        telebot.types.InlineKeyboardButton("🚫 REVOKE ALL", callback_data=f"adm_rev_{uid}_ALL"),
    )
    kb.add(telebot.types.InlineKeyboardButton("📊 USER STATS", callback_data="adm_plan_stats_btn"))
    return "\n".join(lines), kb


# ================= USER STATS ENGINE (ALIAS + FOLDER PASS + SCAN) =================
def _grant_is_active(info, now):
    if info is None:
        return False
    if isinstance(info, bool):
        return info
    if isinstance(info, (int, float)):
        return float(info) == 0 or float(info) > now
    if isinstance(info, dict):
        if info.get("revoked") is True or info.get("active") is False:
            return False
        exp = info.get("expires_at")
        if exp is None or str(exp).strip() == "":
            return True
        try:
            exp_f = float(exp)
            return exp_f == 0 or exp_f > now
        except Exception:
            return True
    return True


def _collect_user_access_signals(uid, now, folders):
    grants = load_user_grants(uid)
    active_keys = set()
    for k, info in (grants or {}).items():
        if _grant_is_active(info, now):
            active_keys.add(str(k))

    has_legacy_vip = False
    try:
        if is_premium(uid):
            has_legacy_vip = True
    except Exception:
        pass
    if not has_legacy_vip:
        vt = str(get_config(f"vip_time_{uid}") or "").strip().lower()
        if vt and vt not in {"none", "null", "0", "false"}:
            has_legacy_vip = True

    fp_folders = set()
    for k in list(active_keys):
        if is_folder_pass_id(k):
            fp_folders.add(_normalize_key(folder_from_pass_id(k)))
        elif _normalize_key(k).startswith("folder_pass_"):
            fp_folders.add(_normalize_key(k.split("_", 2)[-1]))

    for f in folders:
        try:
            if has_folder_access_db(uid, f):
                fp_folders.add(_normalize_key(f))
        except Exception:
            pass
        ft = str(get_config(f"folder_time_{uid}_{f}") or "").strip().lower()
        if ft and ft not in {"none", "null", "0", "false"}:
            fp_folders.add(_normalize_key(f))

    return grants, active_keys, has_legacy_vip, fp_folders


def _user_matches_plan(pid, pdata, active_keys, has_legacy_vip, plans, grants_map=None):
    norm_keys = {_normalize_key(k) for k in active_keys}
    pid_norm = _normalize_key(pid)

    if pid in active_keys or pid_norm in norm_keys:
        return True

    try:
        expanded = expand_plan_targets(pid, plans)
        for t in expanded.get("plans") or ():
            if t in active_keys or _normalize_key(t) in norm_keys:
                return True
    except Exception:
        pass

    if isinstance(grants_map, dict):
        for gk, ginfo in grants_map.items():
            if not isinstance(ginfo, dict):
                continue
            g_pid = _normalize_key(ginfo.get("plan_id") or gk)
            if g_pid == pid_norm:
                return True

    vip_norms = {_normalize_key(x) for x in VIP_ALIAS_KEYS}
    if pid == "ONLINE_VIP_PLAN" or pid_norm in vip_norms:
        if has_legacy_vip or (norm_keys & vip_norms):
            return True

    return False


def scan_real_db_access_sources():
    """Purane DB me vip / grants / folder pass (jaise golder) ke real sources dhoondhta hai (read-only)."""
    now = time.time()
    vip_users = set()
    folder_passes = {}
    matched_keys_sample = []

    candidate_uids = set(discover_all_user_ids_from_db())
    for fn_name in ("get_premium_users", "get_all_premium_users", "get_vip_users"):
        fn = globals().get(fn_name)
        if callable(fn):
            try:
                for x in (fn() or []):
                    raw = x.get("user_id") if isinstance(x, dict) else x
                    if str(raw).isdigit():
                        candidate_uids.add(int(raw))
                        vip_users.add(int(raw))
            except Exception:
                pass

    conn = globals().get("conn") or globals().get("db_conn")
    if conn is not None and hasattr(conn, "execute"):
        try:
            tables = [
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
            for tbl in tables:
                cols = [c[1] for c in conn.execute(f"PRAGMA table_info({tbl})").fetchall()]
                col_set = {c.lower() for c in cols}
                if {"key", "value"} <= col_set or {"k", "v"} <= col_set:
                    kcol = "key" if "key" in col_set else "k"
                    vcol = "value" if "value" in col_set else "v"
                    rows = conn.execute(f"SELECT {kcol}, {vcol} FROM {tbl}").fetchall()
                    for k, v in rows:
                        ks = str(k or "")
                        ksl = ks.lower()
                        vs = str(v or "")
                        digits = "".join(ch if ch.isdigit() else " " for ch in ks).split()
                        uid_guess = int(digits[-1]) if digits and digits[-1].isdigit() else None

                        if "vip" in ksl and vs not in {"", "None", "none", "0", "false"}:
                            if uid_guess:
                                vip_users.add(uid_guess)
                                candidate_uids.add(uid_guess)
                            if len(matched_keys_sample) < 25:
                                matched_keys_sample.append(f"{ks}={vs[:30]}")

                        if any(tag in ksl for tag in ("golder", "folder_pass", "folder_time", "folder_access")):
                            if vs not in {"", "None", "none", "0", "false"}:
                                fname = "golder" if "golder" in ksl else _normalize_key(ks.split("_")[-1])
                                if uid_guess:
                                    candidate_uids.add(uid_guess)
                                    folder_passes.setdefault(fname, set()).add(uid_guess)
                                if len(matched_keys_sample) < 25:
                                    matched_keys_sample.append(f"{ks}={vs[:30]}")
        except Exception as e:
            print("DB_SCAN_ERR:", repr(e))

    folders = get_cached_folders()
    for uid in sorted(candidate_uids)[:MAX_STATS_SCAN_USERS]:
        grants = load_user_grants(uid)
        for gk, ginfo in (grants or {}).items():
            gkl = _normalize_key(gk)
            if any(a in gkl for a in ("vip", "online_vip", "main_vip", "premium")):
                if _grant_is_active(ginfo, now):
                    vip_users.add(uid)
            if "golder" in gkl or is_folder_pass_id(gk):
                fname = "golder" if "golder" in gkl else _normalize_key(folder_from_pass_id(gk))
                folder_passes.setdefault(fname, set()).add(uid)
        for f in folders:
            fl = _normalize_key(f)
            try:
                if has_folder_access_db(uid, f):
                    folder_passes.setdefault(fl, set()).add(uid)
            except Exception:
                pass

    return {
        "candidates": len(candidate_uids),
        "vip_users": sorted(vip_users),
        "folder_passes": {k: sorted(v) for k, v in folder_passes.items()},
        "sample_keys": matched_keys_sample,
    }


def _compute_user_stats_bg(force_reload=False):
    global _stats_computing
    try:
        now = time.time()
        users = get_cached_users(force_reload=force_reload)
        plans = load_plans(force_reload=force_reload)
        folders = get_cached_folders(force_reload=force_reload)

        plan_users = {pid: set() for pid in plans.keys()}
        folder_pass_users = set()
        folder_breakdown = {}
        scanned = users[:MAX_STATS_SCAN_USERS]

        for uid in scanned:
            grants_map, active_keys, has_legacy_vip, fp_folders = _collect_user_access_signals(uid, now, folders)

            for pid, pdata in plans.items():
                if _user_matches_plan(pid, pdata, active_keys, has_legacy_vip, plans, grants_map=grants_map):
                    plan_users[pid].add(uid)

            if fp_folders:
                folder_pass_users.add(uid)
                for fn in fp_folders:
                    folder_breakdown.setdefault(fn, set()).add(uid)

        scanned_set = set(scanned)
        probe = scan_real_db_access_sources()
        if "ONLINE_VIP_PLAN" in plan_users:
            for u in probe["vip_users"]:
                if u in scanned_set:
                    plan_users["ONLINE_VIP_PLAN"].add(u)
        for fname, f_uids in probe["folder_passes"].items():
            for u in f_uids:
                if u in scanned_set:
                    folder_pass_users.add(u)
                    folder_breakdown.setdefault(fname, set()).add(u)

        snap = {
            "total_users": len(users),
            "scanned_users": len(scanned),
            "all_users": users,
            "plan_users": {k: sorted(v) for k, v in plan_users.items()},
            "folder_pass_users": sorted(folder_pass_users),
            "folder_breakdown": {k: sorted(v) for k, v in folder_breakdown.items()},
            "plans": plans,
            "ready": True,
        }
        with _lock:
            _stats_cache["data"] = snap
            _stats_cache["ts"] = time.time()
    except Exception as e:
        print("STATS_BG_ERR:", repr(e))
        traceback.print_exc()
    finally:
        _stats_computing = False


def _get_stats_or_start_bg(force_reload=False):
    global _stats_computing
    now = time.time()
    with _lock:
        data = _stats_cache.get("data")
        fresh = data is not None and (now - _stats_cache["ts"]) < _STATS_CACHE_TTL
    if data and not force_reload:
        if not fresh and not _stats_computing:
            _stats_computing = True
            threading.Thread(target=_compute_user_stats_bg, args=(False,), daemon=True).start()
        return data

    if not _stats_computing:
        _stats_computing = True
        threading.Thread(target=_compute_user_stats_bg, args=(force_reload,), daemon=True).start()

    users = get_cached_users(force_reload=False)
    plans = load_plans(force_reload=False)
    return {
        "total_users": len(users),
        "scanned_users": 0,
        "all_users": users,
        "plan_users": {pid: [] for pid in plans.keys()},
        "folder_pass_users": [],
        "folder_breakdown": {},
        "plans": plans,
        "ready": False,
    }


def _build_user_stats_home(force_reload=False):
    snap = _get_stats_or_start_bg(force_reload=force_reload)
    total = snap["total_users"]
    plans = snap["plans"]
    plan_users = snap["plan_users"]
    fp_users = snap["folder_pass_users"]
    ready = snap.get("ready", False)

    lines = [
        "<b>📊 USER STATS</b>",
        f"• Total Users: <b>{total}</b>",
        f"• Folder Pass Users: <b>{len(fp_users)}</b>" if ready else "• Folder Pass Users: <i>calculating...</i>",
        "" if ready else "<i>⏳ Background me plan counts calculate ho rahe hain, REFRESH dabayein.</i>\n",
    ]
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        telebot.types.InlineKeyboardButton(
            f"👥 ALL USERS ({total})",
            callback_data=f"adm_stats_list_{_bucket_key('ALL')}_0",
        )
    )
    kb.add(
        telebot.types.InlineKeyboardButton(
            f"📂 FOLDER PASS USERS ({len(fp_users)})",
            callback_data=f"adm_stats_list_{_bucket_key('FP')}_0",
        )
    )
    for fname, f_uids in sorted((snap.get("folder_breakdown") or {}).items()):
        kb.add(
            telebot.types.InlineKeyboardButton(
                f"📁 {fname[:20]} ({len(f_uids)})",
                callback_data=f"adm_stats_list_{_bucket_key(f'FP_FLD:{fname}')}_0",
            )
        )

    for pid, pdata in plans.items():
        pname = str(pdata.get("name") or pid)
        cnt = len(plan_users.get(pid) or [])
        lines.append(f"• <b>{html.escape(pname)}</b>: <b>{cnt}</b> users")
        kb.add(
            telebot.types.InlineKeyboardButton(
                f"📦 {pname[:24]} ({cnt})",
                callback_data=f"adm_stats_list_{_bucket_key(pid)}_0",
            )
        )

    kb.row(
        telebot.types.InlineKeyboardButton("🔄 REFRESH", callback_data="adm_stats_rf"),
        telebot.types.InlineKeyboardButton("🛠 ADMIN PANEL", callback_data="adm_panel_home"),
    )
    return "\n".join(lines), kb


def _build_stats_user_page(bucket, page=0, force_reload=False):
    snap = _get_stats_or_start_bg(force_reload=force_reload)

    if bucket == "ALL":
        title = "👥 ALL USERS"
        uid_list = snap["all_users"]
    elif bucket == "FP":
        title = "📂 FOLDER PASS USERS"
        uid_list = snap["folder_pass_users"]
    elif str(bucket).startswith("FP_FLD:"):
        fname = str(bucket).split(":", 1)[1]
        title = f"📁 PASS: {fname.upper()}"
        uid_list = (snap.get("folder_breakdown") or {}).get(fname) or []
    else:
        pname = (snap["plans"].get(bucket) or {}).get("name") or bucket
        title = f"📦 {pname}"
        uid_list = snap["plan_users"].get(bucket) or []

    total = len(uid_list)
    total_pages = max(1, (total + USERS_PAGE_SIZE - 1) // USERS_PAGE_SIZE)
    page = max(0, min(int(page), total_pages - 1))

    start = page * USERS_PAGE_SIZE
    chunk = uid_list[start : start + USERS_PAGE_SIZE]

    lines = [
        f"<b>{html.escape(title)}</b> — Page <b>{page + 1}/{total_pages}</b> (Total: <b>{total}</b>)",
        "<i>Step: User ke button par tap karke full date/plan dekhein.</i>",
        "",
    ]
    kb = telebot.types.InlineKeyboardMarkup(row_width=4)

    if not chunk:
        lines.append("<i>Is list me koi user nahi mila.</i>")
    else:
        btns = []
        for idx, u in enumerate(chunk, start=start + 1):
            plan_tag = "FOLDER_PASS" if bucket in {"FP"} or str(bucket).startswith("FP_FLD:") else (
                bucket if bucket != "ALL" else _primary_plan_tag(u)
            )
            date_txt = _get_user_grant_date_text(u, None if bucket in {"ALL", "FP"} or str(bucket).startswith("FP_FLD:") else bucket)
            lines.append(
                f"{idx}. {get_user_display_label(u)}\n"
                f"    📦 <code>{html.escape(str(plan_tag)[:24])}</code> • 📅 <b>{html.escape(date_txt)}</b>"
            )
            btns.append(telebot.types.InlineKeyboardButton(f"#{idx}", callback_data=f"adm_ud_{u}"))
        kb.row(*btns[:4])
        if len(btns) > 4:
            kb.row(*btns[4:7])

    bkey = _bucket_key(bucket)
    nav = []
    if page > 0:
        nav.append(telebot.types.InlineKeyboardButton("◀️ PREV", callback_data=f"adm_stats_list_{bkey}_{page - 1}"))
    nav.append(telebot.types.InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data="noop"))
    if page + 1 < total_pages:
        nav.append(telebot.types.InlineKeyboardButton("NEXT ▶️", callback_data=f"adm_stats_list_{bkey}_{page + 1}"))
    kb.row(*nav)

    jump_btns = []
    for target_p in (3, 4):
        if target_p < total_pages and target_p != page:
            jump_btns.append(
                telebot.types.InlineKeyboardButton(f"P{target_p + 1}", callback_data=f"adm_stats_list_{bkey}_{target_p}")
            )
    jump_btns.append(telebot.types.InlineKeyboardButton("🔢 GOTO PAGE", callback_data=f"adm_stats_goto_{bkey}"))
    kb.row(*jump_btns)

    kb.row(
        telebot.types.InlineKeyboardButton("📊 USER STATS", callback_data="adm_plan_stats_btn"),
        telebot.types.InlineKeyboardButton("🛠 ADMIN PANEL", callback_data="adm_panel_home"),
    )
    return "\n".join(lines), kb


def _safe_admin_counts():
    users_cnt = folders_cnt = plans_cnt = 0
    try:
        users_cnt = len(get_cached_users())
    except Exception:
        pass
    try:
        folders_cnt = len(get_cached_folders())
    except Exception:
        pass
    try:
        plans_cnt = len(load_plans())
    except Exception:
        pass
    return users_cnt, plans_cnt, folders_cnt


def _build_admin_panel_kb():
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("📊 USER STATS", callback_data="adm_plan_stats_btn"),
        telebot.types.InlineKeyboardButton("🔍 FIND USER", callback_data="adm_find_user_btn"),
        telebot.types.InlineKeyboardButton("📩 REQUESTS", callback_data="adm_panel_requests"),
        telebot.types.InlineKeyboardButton("📦 PLANS MANAGER", callback_data="adm_plans_menu"),
        telebot.types.InlineKeyboardButton("📂 FOLDERS MANAGER", callback_data="adm_folders_menu"),
        telebot.types.InlineKeyboardButton("📣 BROADCAST / OFFER", callback_data="adm_comms_menu"),
        telebot.types.InlineKeyboardButton("⚙️ SETTINGS & SYNC", callback_data="adm_settings_menu"),
    )
    return kb


def _build_admin_panel_menu():
    users_cnt, plans_cnt, folders_cnt = _safe_admin_counts()
    text = (
        "<b>🛠 ADMIN CONTROL PANEL</b>\n"
        f"• Users: <b>{users_cnt}</b> | Plans: <b>{plans_cnt}</b> | Folders: <b>{folders_cnt}</b>\n"
        "• Sab kaam neeche buttons se karein:"
    )
    return text, _build_admin_panel_kb()


def _build_plan_demos_manager(pid):
    plans = load_plans()
    p = plans.get(pid)
    if not p:
        return "<b>❌ PLAN NOT FOUND</b>", telebot.types.InlineKeyboardMarkup().add(
            telebot.types.InlineKeyboardButton("📦 BACK TO PLANS", callback_data="adm_plans_menu")
        )

    demos = _get_plan_demos_list(p)
    trash = list(p.get("deleted_demos") or [])
    pname = str(p.get("name") or pid)

    lines = [
        f"<b>🎬 {html.escape(pname)} — DEMOS MANAGER</b>",
        f"• Active Demos: <b>{len(demos)}</b> | Trash (Restore): <b>{len(trash)}</b>",
        "",
    ]
    if demos:
        lines.append("<b>Active Demos:</b>")
        for idx, d in enumerate(demos):
            dtype = (d.get("type") or "media").upper()
            cap = (d.get("text") or "").strip() or "No caption"
            lines.append(f"  {idx + 1}. [{dtype}] <b>{html.escape(cap[:36])}</b>")
    else:
        lines.append("<i>Is plan me koi active demo nahi hai.</i>")

    if trash:
        lines.append("")
        lines.append("<b>🗑 Deleted (Restore ke liye ready):</b>")
        for idx, d in enumerate(trash):
            dtype = (d.get("type") or "media").upper()
            cap = (d.get("text") or "").strip() or "No caption"
            lines.append(f"  R{idx + 1}. [{dtype}] <b>{html.escape(cap[:36])}</b>")

    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    for idx in range(len(demos)):
        kb.add(
            telebot.types.InlineKeyboardButton(f"👁️ PREVIEW #{idx + 1}", callback_data=f"adm_p_prevdemo_{pid}_{idx}"),
            telebot.types.InlineKeyboardButton(f"🗑 DEL #{idx + 1}", callback_data=f"adm_p_deldemoi_{pid}_{idx}"),
        )
    for idx in range(len(trash)):
        kb.add(
            telebot.types.InlineKeyboardButton(f"♻️ RESTORE #{idx + 1}", callback_data=f"adm_p_restoredemo_{pid}_{idx}"),
        )
    kb.row(
        telebot.types.InlineKeyboardButton("➕ ADD DEMO", callback_data=f"adm_p_adddemo_{pid}"),
        telebot.types.InlineKeyboardButton("📦 BACK TO PLAN", callback_data=f"adm_p_open_{pid}"),
    )
    return "\n".join(lines), kb


def _build_plan_detail_panel(pid):
    plans = load_plans()
    p = plans.get(pid)
    if not p:
        return "<b>❌ PLAN NOT FOUND</b>", telebot.types.InlineKeyboardMarkup().add(
            telebot.types.InlineKeyboardButton("📦 BACK TO PLANS", callback_data="adm_plans_menu")
        )
    pname = str(p.get("name") or pid)
    price = str(p.get("price") or "0")
    days = int(p.get("days") or 0)
    vids_cnt = len(p.get("videos") or [])
    demos = _get_plan_demos_list(p)
    trash_cnt = len(p.get("deleted_demos") or [])
    folders_list = list(p.get("folders") or [])
    text = (
        f"<b>📦 {html.escape(pname)}</b> (<code>{html.escape(pid)}</code>)\n"
        f"• Price: <b>₹{html.escape(price)}</b> | Days: <b>{'LIFETIME' if days <= 0 else days}</b>\n"
        f"• Videos: <b>{vids_cnt}</b> | Demos: <b>{len(demos)}</b> (Trash: <b>{trash_cnt}</b>)\n"
        f"• Linked Folders: <b>{', '.join(html.escape(f) for f in folders_list) or 'None'}</b>"
    )
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("💰 SET PRICE", callback_data=f"adm_p_price_{pid}"),
        telebot.types.InlineKeyboardButton("⏳ SET DAYS", callback_data=f"adm_p_days_{pid}"),
        telebot.types.InlineKeyboardButton("🎬 ADD DEMO", callback_data=f"adm_p_adddemo_{pid}"),
        telebot.types.InlineKeyboardButton(f"🗑 MANAGE DEMOS ({len(demos)})", callback_data=f"adm_p_demos_{pid}"),
        telebot.types.InlineKeyboardButton("📥 ADD VIDEO", callback_data=f"adm_p_addvid_{pid}"),
        telebot.types.InlineKeyboardButton("➖ POP LAST VID", callback_data=f"adm_p_remvid_{pid}"),
        telebot.types.InlineKeyboardButton("📂 LINK FOLDER", callback_data=f"adm_p_linkfld_{pid}"),
        telebot.types.InlineKeyboardButton("✏️ RENAME", callback_data=f"adm_p_rename_{pid}"),
    )
    kb.row(telebot.types.InlineKeyboardButton("📦 BACK TO PLANS", callback_data="adm_plans_menu"))
    return text, kb


# ================= USER INLINE MENU & START =================
def build_main_menu_markup():
    inline = telebot.types.InlineKeyboardMarkup(row_width=1)
    inline.add(
        telebot.types.InlineKeyboardButton("📥 DOWNLOAD VIDEOS", callback_data="quick_download"),
        telebot.types.InlineKeyboardButton("📦 ALL PLANS & BUNDLES", callback_data="plans_menu"),
        telebot.types.InlineKeyboardButton("📂 FOLDER PASSES", callback_data="folder_pass_menu"),
    )
    return inline


def build_main_menu():
    text = get_config("start_text") or "Welcome"
    return f"<b>{html.escape(text)}</b>", build_main_menu_markup()


def send_start_response(chat_id, uid=None):
    if uid is not None:
        _clear_user_start_messages(chat_id, uid)

    text, inline = build_main_menu()
    start_image = get_config("start_image")
    kb = telebot.types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add("📥 Download")
    sent_ids = []

    if start_image:
        try:
            pm = bot.send_photo(chat_id, photo=start_image, caption=text, reply_markup=kb, parse_mode="HTML")
            sent_ids.append(pm.message_id)
        except Exception:
            mm = bot.send_message(chat_id, text, reply_markup=kb, parse_mode="HTML")
            sent_ids.append(mm.message_id)
    else:
        mm = bot.send_message(chat_id, text, reply_markup=kb, parse_mode="HTML")
        sent_ids.append(mm.message_id)

    om = bot.send_message(chat_id, "<b>SELECT OPTION BELOW:</b>", reply_markup=inline, parse_mode="HTML")
    sent_ids.append(om.message_id)

    if uid is not None:
        user_start_msg_ids[(chat_id, uid)] = sent_ids


@bot.message_handler(commands=["start"])
def start(msg):
    uid = msg.from_user.id
    track_user(uid, msg.from_user)
    send_start_response(msg.chat.id, uid=uid)


@bot.callback_query_handler(func=lambda c: c.data == "go_home")
def go_home_cb(call):
    safe_answer_cb(call)
    uid = call.from_user.id
    msg = call.message
    chat_id = msg.chat.id

    _clear_user_demo_and_qr(chat_id, uid)
    _clear_user_files_end_bar(chat_id, uid, keep_msg_id=msg.message_id)
    _clear_user_start_messages(chat_id, uid, keep_msg_id=msg.message_id)
    _delete_ids_quietly(chat_id, [msg.message_id])

    send_start_response(chat_id, uid=uid)


# ================= USER DOWNLOAD (STRICT FOLDER PASS CHECK) =================
def _build_unlocked_files_markup(uid):
    unlocked_folders = get_user_accessible_folders(uid)
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for f in unlocked_folders:
        vid_count = len(get_cached_folder_videos(f))
        kb.add(
            telebot.types.InlineKeyboardButton(
                f"📂 {f.upper()} ({vid_count} VID) ✅",
                callback_data=f"quick_open_{f}",
            )
        )
    if not unlocked_folders:
        kb.add(telebot.types.InlineKeyboardButton("📂 BUY FOLDER PASS", callback_data="folder_pass_menu"))
    kb.add(telebot.types.InlineKeyboardButton("🏠 BACK TO MENU", callback_data="go_home"))
    return kb, len(unlocked_folders)


@bot.callback_query_handler(func=lambda c: c.data == "quick_download")
def quick_download_cb(call):
    safe_answer_cb(call)
    uid = call.from_user.id
    msg = call.message
    chat_id = msg.chat.id

    _clear_user_demo_and_qr(chat_id, uid)
    _clear_user_files_end_bar(chat_id, uid)
    _clear_user_start_messages(chat_id, uid, keep_msg_id=msg.message_id)

    kb, count = _build_unlocked_files_markup(uid)
    text = (
        "<b>📥 YOUR UNLOCKED FOLDER PASSES</b>\n<b>Jis file/folder par click karoge, uske videos milenge:</b>"
        if count
        else "<b>❌ KOI FOLDER PASS UNLOCK NAHI HAI.</b>\n<b>Folder Passes se alag se payment karke unlock karein.</b>"
    )

    _delete_ids_quietly(chat_id, [msg.message_id])
    m = bot.send_message(chat_id, text, reply_markup=kb, parse_mode="HTML")
    user_files_end_msg_id[(chat_id, uid)] = m.message_id


@bot.callback_query_handler(func=lambda c: c.data.startswith("quick_open_"))
def quick_open_cb(call):
    uid = call.from_user.id
    msg = call.message
    chat_id = msg.chat.id
    folder = _resolve_folder_name(call.data.replace("quick_open_", "", 1).strip())
    if not has_any_folder_access(uid, folder):
        safe_answer_cb(call, "Folder locked! Pehle pass lein.", alert=True)
        return
    safe_answer_cb(call, f"Sending {folder}...")

    _clear_user_files_end_bar(chat_id, uid)
    vids = get_cached_folder_videos(folder)
    cap = get_video_caption_html(f"{folder} • Auto-delete 25m")
    sent_ids = []
    for v in vids:
        fid = v["file_id"] if isinstance(v, dict) else v
        try:
            m = bot.send_video(chat_id, fid, caption=cap, parse_mode="HTML", protect_content=True)
            sent_ids.append(m.message_id)
        except Exception:
            pass
    if sent_ids:
        set_expiry(uid, sent_ids, chat_id, time.time() + 1500)

    kb_back = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb_back.add(telebot.types.InlineKeyboardButton("🏠 BACK TO MENU", callback_data="go_home"))
    end_msg = bot.send_message(chat_id, f"<b>✅ {html.escape(folder.upper())} VIDEOS SENT.</b>", reply_markup=kb_back, parse_mode="HTML")
    user_files_end_msg_id[(chat_id, uid)] = end_msg.message_id


# ================= PLANS (DIRECT QR + VIDEO COUNT, NO FOLDER PASSES) =================
@bot.callback_query_handler(func=lambda c: c.data == "plans_menu")
def plans_menu_cb(call):
    safe_answer_cb(call)
    uid = call.from_user.id
    msg = call.message
    chat_id = msg.chat.id

    _clear_user_demo_and_qr(chat_id, uid, keep_qr_msg_id=msg.message_id)
    _clear_user_files_end_bar(chat_id, uid, keep_msg_id=msg.message_id)
    _clear_user_start_messages(chat_id, uid, keep_msg_id=msg.message_id)

    plans = load_plans()
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    sorted_plans = get_sorted_configured_plans(plans)

    for pid, p in sorted_plans:
        pname = (p.get("name") or pid).upper()
        price, is_offer, rem_h = get_effective_plan_price(uid, pid, p)
        days = int(p.get("days") or 0)
        validity = "LIFETIME" if days <= 0 else f"{days}D"
        vid_tag = _plan_video_count_text(pid, p)
        offer_tag = f" • OFFER {rem_h}H" if is_offer else ""
        active_tag = " ✅" if is_plan_active(uid, pid) else ""
        icon = "💎" if (pid == BUNDLE_ID or p.get("is_bundle")) else ("👑" if pid == "ONLINE_VIP_PLAN" else "📦")
        kb.add(
            telebot.types.InlineKeyboardButton(
                f"{icon} {pname} ({validity}) • ₹{price}{vid_tag}{offer_tag}{active_tag}",
                callback_data=f"buy_plan_{pid}",
            )
        )

    kb.row(telebot.types.InlineKeyboardButton("🏠 BACK TO MENU", callback_data="go_home"))

    text = get_plans_menu_header() if sorted_plans else "<b>📦 ABHI KOI PLAN SET NAHI HUA HAI.</b>"
    _edit_or_replace_menu(chat_id, msg.message_id, text, kb, getattr(msg, "content_type", None), msg=msg)


def _build_qr_payload(uid, pid, plan=None):
    price, is_offer, rem_h = get_effective_plan_price(uid, pid, plan)
    upi_id = ((plan or {}).get("upi_id") or _get_default_upi() or "example@upi").strip()
    if is_folder_pass_id(pid):
        fname = folder_from_pass_id(pid)
        title = f"FOLDER PASS: {fname.upper()}"
        validity = "FOLDER UNLOCK"
    else:
        title = ((plan or {}).get("name") or pid).upper()
        days = int((plan or {}).get("days") or 0)
        validity = "LIFETIME" if days <= 0 else f"{days} DAYS"

    upi_url = f"upi://pay?pa={upi_id}&pn=Premium&am={price}&cu=INR"
    qr_api = (
        f"https://api.qrserver.com/v1/create-qr-code/"
        f"?size=250x250&margin=10&bgcolor=ffffff&color=000000&data={urllib.parse.quote(upi_url)}"
    )
    caption = (
        f"<b>💳 {html.escape(title)}</b>\n"
        f"<b>⏳ VALIDITY: {validity}</b>\n"
        f"<b>💰 AMOUNT: ₹{html.escape(str(price))}</b>"
        + (f" <s>₹{html.escape(str((plan or {}).get('price')))}</s> <b>(OFFER: {rem_h}H)</b>" if is_offer else "")
        + f"\n<b>📌 UPI:</b> <code>{html.escape(upi_id)}</code>\n"
        "<b>PAYMENT KE BAAD SCREENSHOT BHEJEIN.</b>"
    )
    return price, qr_api, caption


def _build_plan_card_markup(uid, pid, demos, next_idx=0, demo_opened=False, plan=None):
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    if not is_folder_pass_id(pid):
        if not demo_opened:
            if demos:
                kb.add(telebot.types.InlineKeyboardButton("👁️ WATCH DEMO", callback_data=f"vip_next_{pid}_0"))
        elif len(demos or []) > 1:
            kb.add(
                telebot.types.InlineKeyboardButton(
                    f"⏭️ NEXT DEMO ({next_idx + 1}/{len(demos)})",
                    callback_data=f"vip_next_{pid}_{next_idx}",
                )
            )
    kb.add(telebot.types.InlineKeyboardButton("💳 I HAVE PAID", callback_data=f"paid_plan_{pid}"))
    kb.row(telebot.types.InlineKeyboardButton("🏠 BACK TO MENU", callback_data="go_home"))
    return kb


def send_plan_card_with_qr(chat_id, uid, pid, old_message_id=None, old_msg=None):
    plans = load_plans()
    plan = plans.get(pid) if not is_folder_pass_id(pid) else {}
    if not is_folder_pass_id(pid) and not plan:
        return
    user_pending_folder[uid] = pid
    set_config(f"pending_type_{uid}", pid)
    demos = [] if is_folder_pass_id(pid) else get_own_plan_demos(pid, plans)
    _, qr_api, caption = _build_qr_payload(uid, pid, plan)
    kb = _build_plan_card_markup(uid, pid, demos, next_idx=0, demo_opened=False, plan=plan)

    _clear_user_demos_only(chat_id, uid)
    old_qr_id = user_qr_msg_id.pop((chat_id, uid, pid), None)
    _delete_ids_quietly(chat_id, [old_message_id, old_qr_id])

    try:
        m = bot.send_photo(chat_id, qr_api, caption=caption, reply_markup=kb, parse_mode="HTML")
    except Exception:
        m = bot.send_message(chat_id, caption, reply_markup=kb, parse_mode="HTML")
    user_qr_msg_id[(chat_id, uid, pid)] = m.message_id


def send_plan_demo_batch_only(chat_id, uid, pid, start_idx=0, old_message_id=None, old_msg=None):
    plans = load_plans()
    plan = plans.get(pid)
    if not plan:
        return
    user_pending_folder[uid] = pid
    set_config(f"pending_type_{uid}", pid)
    demos = get_own_plan_demos(pid, plans)

    prev_demo_ids = user_demo_msg_ids.pop((chat_id, uid), [])
    qr_mid = user_qr_msg_id.get((chat_id, uid, pid)) or old_message_id

    if qr_mid:
        try:
            bot.edit_message_reply_markup(chat_id, qr_mid, reply_markup=None)
        except Exception:
            pass
        user_qr_msg_id[(chat_id, uid, pid)] = qr_mid

    _delete_ids_quietly(chat_id, [m for m in prev_demo_ids if m != qr_mid])

    if not demos:
        kb = _build_plan_card_markup(uid, pid, [], next_idx=0, demo_opened=True, plan=plan)
        bar_msg = bot.send_message(
            chat_id,
            "<b>ℹ️ Is plan ka demo set nahi hai.</b>",
            reply_markup=kb,
            parse_mode="HTML",
        )
        user_demo_msg_ids[(chat_id, uid)] = [bar_msg.message_id]
        return

    sec = get_demo_delete_seconds(pid)
    batch_size = min(2, len(demos))
    total = len(demos)
    start_idx = start_idx % total

    media_group = []
    for offset in range(batch_size):
        d = demos[(start_idx + offset) % total]
        cap = (
            f"<b>{html.escape(d.get('text') or f'DEMO {((start_idx + offset) % total) + 1}/{total}')}</b>\n"
            f"<b>Auto-delete: {sec}s</b>"
        )
        if d.get("type") == "video" and d.get("file_id"):
            media_group.append(telebot.types.InputMediaVideo(d["file_id"], caption=cap, parse_mode="HTML"))
        elif d.get("type") == "photo" and d.get("file_id"):
            media_group.append(telebot.types.InputMediaPhoto(d["file_id"], caption=cap, parse_mode="HTML"))

    sent_demo_ids = []
    if media_group:
        try:
            msgs = bot.send_media_group(chat_id, media_group)
            sent_demo_ids = [m.message_id for m in msgs]
        except Exception:
            pass
    if sent_demo_ids:
        set_expiry(uid, sent_demo_ids, chat_id, time.time() + sec)

    next_idx = (start_idx + batch_size) % total
    kb = _build_plan_card_markup(uid, pid, demos, next_idx=next_idx, demo_opened=True, plan=plan)
    bar_msg = bot.send_message(
        chat_id,
        f"<b>🎬 {(plan.get('name') or pid).upper()} DEMOS ({start_idx + 1}/{total})</b>",
        reply_markup=kb,
        parse_mode="HTML",
    )
    user_demo_msg_ids[(chat_id, uid)] = list(sent_demo_ids) + [bar_msg.message_id]


@bot.callback_query_handler(func=lambda c: c.data.startswith("vip_next_"))
def vip_next_demo_cb(call):
    safe_answer_cb(call)
    rest = call.data.replace("vip_next_", "", 1)
    pid, idx_s = rest.rsplit("_", 1) if "_" in rest else (rest, "0")
    send_plan_demo_batch_only(call.message.chat.id, call.from_user.id, pid, int(idx_s) if idx_s.isdigit() else 0, call.message.message_id, call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("view_plan_"))
def view_plan_cb(call):
    safe_answer_cb(call)
    pid = call.data.replace("view_plan_", "", 1)
    send_plan_card_with_qr(call.message.chat.id, call.from_user.id, pid, call.message.message_id, call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("buy_plan_"))
def buy_plan_cb(call):
    safe_answer_cb(call)
    pid = call.data.replace("buy_plan_", "", 1)
    send_plan_card_with_qr(call.message.chat.id, call.from_user.id, pid, call.message.message_id, call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("paid_plan_"))
def paid_plan_cb(call):
    safe_answer_cb(call)
    pid = call.data.replace("paid_plan_", "", 1)
    uid = call.from_user.id
    user_pending_folder[uid] = pid
    set_config(f"pending_type_{uid}", pid)
    bot.send_message(call.message.chat.id, f"<b>📸 {html.escape(pid)} KA PAYMENT SCREENSHOT BHEJEIN.</b>", parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data == "folder_pass_menu")
def folder_pass_menu(call):
    folders = get_cached_folders()
    if not folders:
        safe_answer_cb(call, "No folders", alert=True)
        return
    safe_answer_cb(call)
    uid = call.from_user.id
    msg = call.message
    _clear_user_demo_and_qr(msg.chat.id, uid, keep_qr_msg_id=msg.message_id)
    _clear_user_files_end_bar(msg.chat.id, uid, keep_msg_id=msg.message_id)
    _clear_user_start_messages(msg.chat.id, uid, keep_msg_id=msg.message_id)

    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for f in folders:
        price = get_config(f"folder_price_{f}") or "49"
        vid_count = len(get_cached_folder_videos(f))
        if has_any_folder_access(uid, f):
            kb.add(telebot.types.InlineKeyboardButton(f"📂 {f.upper()} ({vid_count} VID) ✅ OPEN", callback_data=f"quick_open_{f}"))
        else:
            kb.add(telebot.types.InlineKeyboardButton(f"🔒 {f.upper()} ({vid_count} VID) • BUY ₹{price}", callback_data=f"buy_folder_{f}"))

    kb.row(telebot.types.InlineKeyboardButton("🏠 BACK TO MENU", callback_data="go_home"))
    _edit_or_replace_menu(msg.chat.id, msg.message_id, "<b>📁 FOLDER PASSES (LOCKED UNTIL PAID)</b>", kb, getattr(msg, "content_type", None), msg=msg)


@bot.callback_query_handler(func=lambda c: c.data.startswith("buy_folder_"))
def buy_folder_cb(call):
    safe_answer_cb(call)
    fname = call.data.replace("buy_folder_", "", 1).strip()
    pid = make_folder_pass_id(fname)
    send_plan_card_with_qr(call.message.chat.id, call.from_user.id, pid, call.message.message_id, call.message)


# ================= ADMIN FULL BUTTON FLOW =================
def _approve_user_plan(uid, pid):
    remove_pending(uid)
    set_config(f"pending_active_{uid}", "0")
    exp = grant_plan_access(uid, pid)
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(telebot.types.InlineKeyboardButton("📥 OPEN MY FILES", callback_data="quick_download"))
    try:
        bot.send_message(
            uid,
            f"<b>🎊 {html.escape(pid)} APPROVED!</b>\n<b>⏳ EXPIRY: {format_expiry_text(exp)}</b>",
            reply_markup=kb,
            parse_mode="HTML",
        )
    except Exception:
        pass
    return exp


def _reject_user_request(uid):
    remove_pending(uid)
    set_config(f"pending_active_{uid}", "0")
    try:
        bot.send_message(uid, "<b>❌ PAYMENT REQUEST REJECTED</b>", parse_mode="HTML")
    except Exception:
        pass


@bot.callback_query_handler(func=lambda c: c.data == "adm_panel_home")
def adm_panel_home_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    safe_answer_cb(call)
    text, kb = _build_admin_panel_menu()
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data == "adm_panel_requests")
def adm_panel_requests_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    safe_answer_cb(call)
    pending = get_pending() or []
    if not pending:
        kb = telebot.types.InlineKeyboardMarkup().add(telebot.types.InlineKeyboardButton("🛠 BACK TO PANEL", callback_data="adm_panel_home"))
        _edit_or_replace_menu(call.message.chat.id, call.message.message_id, "<b>❌ NO PENDING REQUESTS</b>", kb, getattr(call.message, "content_type", None), msg=call.message)
        return
    for d in pending:
        uid = d["user_id"]
        pid = get_config(f"pending_type_{uid}") or "ONLINE_VIP_PLAN"
        price, _, _ = get_effective_plan_price(uid, pid)
        bot.send_photo(
            call.message.chat.id,
            d["file_id"],
            caption=f"<b>📩 USER:</b> <code>{uid}</code> • <code>{html.escape(pid)}</code> • ₹{price}",
            reply_markup=_build_admin_payment_kb(uid, pid),
            parse_mode="HTML",
        )


@bot.callback_query_handler(func=lambda c: c.data == "adm_plans_menu")
def adm_plans_menu_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    safe_answer_cb(call)
    plans = load_plans()
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for pid, p in plans.items():
        kb.add(telebot.types.InlineKeyboardButton(f"📦 {p.get('name') or pid} • ₹{p.get('price') or '0'}", callback_data=f"adm_p_open_{pid}"))
    kb.add(telebot.types.InlineKeyboardButton("➕ CREATE NEW PLAN", callback_data="adm_p_create"))
    kb.add(telebot.types.InlineKeyboardButton("🛠 BACK TO PANEL", callback_data="adm_panel_home"))
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, "<b>📦 PLANS MANAGER</b>", kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_open_"))
def adm_plan_open_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    safe_answer_cb(call)
    pid = call.data.replace("adm_p_open_", "", 1)
    text, kb = _build_plan_detail_panel(pid)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data == "adm_p_create")
def adm_plan_create_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    admin_states[call.from_user.id] = {"mode": "adm_create_plan"}
    safe_answer_cb(call)
    bot.send_message(call.message.chat.id, "<b>➕ Naya plan bhejein:</b> <code>ID|Name|Price|Days</code>", parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_demos_"))
def adm_plan_demos_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    safe_answer_cb(call)
    pid = call.data.replace("adm_p_demos_", "", 1)
    text, kb = _build_plan_demos_manager(pid)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_prevdemo_"))
def adm_plan_prevdemo_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    rest = call.data.replace("adm_p_prevdemo_", "", 1)
    pid, idx_s = rest.rsplit("_", 1)
    idx = int(idx_s) if idx_s.isdigit() else 0
    plans = load_plans()
    demos = _get_plan_demos_list(plans.get(pid) or {})
    if idx >= len(demos):
        safe_answer_cb(call, "Demo not found", alert=True)
        return
    d = demos[idx]
    safe_answer_cb(call)
    cap = f"<b>PREVIEW #{idx + 1}:</b> {html.escape((d.get('text') or 'No caption'))}"
    try:
        if d.get("type") == "video" and d.get("file_id"):
            bot.send_video(call.message.chat.id, d["file_id"], caption=cap, parse_mode="HTML")
        elif d.get("type") == "photo" and d.get("file_id"):
            bot.send_photo(call.message.chat.id, d["file_id"], caption=cap, parse_mode="HTML")
        else:
            bot.send_message(call.message.chat.id, cap, parse_mode="HTML")
    except Exception as e:
        bot.send_message(call.message.chat.id, f"Preview error: {html.escape(str(e))}", parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_deldemoi_"))
def adm_plan_deldemoi_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    rest = call.data.replace("adm_p_deldemoi_", "", 1)
    pid, idx_s = rest.rsplit("_", 1)
    idx = int(idx_s) if idx_s.isdigit() else -1
    plans = load_plans()
    p = plans.get(pid)
    demos = _get_plan_demos_list(p or {})
    if not p or idx < 0 or idx >= len(demos):
        safe_answer_cb(call, "Demo not found", alert=True)
        return
    removed = demos.pop(idx)
    trash = list(p.get("deleted_demos") or [])
    trash.append(removed)
    p["demos"] = demos
    p["deleted_demos"] = trash
    _sync_plan_demo_pointer(p)
    save_plans(plans)
    safe_answer_cb(call, f"Demo #{idx + 1} trash me gaya", alert=True)
    text, kb = _build_plan_demos_manager(pid)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_restoredemo_"))
def adm_plan_restoredemo_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    rest = call.data.replace("adm_p_restoredemo_", "", 1)
    pid, idx_s = rest.rsplit("_", 1)
    idx = int(idx_s) if idx_s.isdigit() else -1
    plans = load_plans()
    p = plans.get(pid)
    trash = list((p or {}).get("deleted_demos") or [])
    if not p or idx < 0 or idx >= len(trash):
        safe_answer_cb(call, "Trash item not found", alert=True)
        return
    restored = trash.pop(idx)
    demos = _get_plan_demos_list(p)
    demos.append(restored)
    p["demos"] = demos
    p["deleted_demos"] = trash
    _sync_plan_demo_pointer(p)
    save_plans(plans)
    safe_answer_cb(call, "Demo restore ho gaya!", alert=True)
    text, kb = _build_plan_demos_manager(pid)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_"))
def adm_plan_action_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    data = call.data
    uid = call.from_user.id
    plans = load_plans()
    for prefix, mode, prompt in [
        ("adm_p_price_", "adm_plan_price", "<b>💰 Naya price bhejein:</b>"),
        ("adm_p_days_", "adm_plan_days", "<b>⏳ Validity days bhejein (0 = LIFETIME):</b>"),
        ("adm_p_adddemo_", "set_plan_demo", "<b>🎬 Demo video/photo + caption bhejein:</b>"),
        ("adm_p_addvid_", "add_plan_video", "<b>📥 Plan me add karne ke liye video bhejein:</b>"),
        ("adm_p_linkfld_", "adm_plan_linkfld", "<b>📂 Folder ka naam bhejein:</b>"),
        ("adm_p_rename_", "adm_plan_rename", "<b>✏️ Naya plan naam bhejein:</b>"),
    ]:
        if data.startswith(prefix):
            pid = data.replace(prefix, "", 1)
            admin_states[uid] = {"mode": mode, "plan_id": pid}
            safe_answer_cb(call)
            bot.send_message(call.message.chat.id, prompt, parse_mode="HTML")
            return
    if data.startswith("adm_p_remvid_"):
        pid = data.replace("adm_p_remvid_", "", 1)
        p = plans.get(pid)
        if p and p.get("videos"):
            p["videos"].pop()
            save_plans(plans)
            safe_answer_cb(call, "Last video removed", alert=True)
        text, kb = _build_plan_detail_panel(pid)
        _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data == "adm_folders_menu")
def adm_folders_menu_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    safe_answer_cb(call)
    folders = get_cached_folders()
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for f in folders:
        price = get_config(f"folder_price_{f}") or "49"
        cnt = len(get_cached_folder_videos(f))
        kb.add(telebot.types.InlineKeyboardButton(f"📂 {f} ({cnt} vid • ₹{price})", callback_data=f"adm_f_open_{f}"))
    kb.add(telebot.types.InlineKeyboardButton("➕ SET ACTIVE UPLOAD FOLDER", callback_data="adm_f_setactive"))
    kb.add(telebot.types.InlineKeyboardButton("🛠 BACK TO PANEL", callback_data="adm_panel_home"))
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, "<b>📂 FOLDERS MANAGER</b>", kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_f_open_"))
def adm_folder_open_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    safe_answer_cb(call)
    fname = call.data.replace("adm_f_open_", "", 1)
    price = get_config(f"folder_price_{fname}") or "49"
    cnt = len(get_cached_folder_videos(fname))
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("📌 USE FOR UPLOAD", callback_data=f"adm_f_use_{fname}"),
        telebot.types.InlineKeyboardButton("💰 SET PRICE", callback_data=f"adm_f_price_{fname}"),
        telebot.types.InlineKeyboardButton("🗑 DELETE FOLDER", callback_data=f"adm_f_del_{fname}"),
    )
    kb.add(telebot.types.InlineKeyboardButton("📂 BACK TO FOLDERS", callback_data="adm_folders_menu"))
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, f"<b>📂 {html.escape(fname)}</b>\nVideos: <b>{cnt}</b> | Price: <b>₹{html.escape(price)}</b>", kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data == "adm_f_setactive")
def adm_f_setactive_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    admin_states[call.from_user.id] = {"mode": "adm_set_folder"}
    safe_answer_cb(call)
    bot.send_message(call.message.chat.id, "<b>📂 Active upload folder ka naam bhejein:</b>", parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_f_use_"))
def adm_f_use_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    fname = call.data.replace("adm_f_use_", "", 1)
    current_folder[call.from_user.id] = fname
    safe_answer_cb(call, f"Active folder: {fname}", alert=True)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_f_price_"))
def adm_f_price_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    fname = call.data.replace("adm_f_price_", "", 1)
    admin_states[call.from_user.id] = {"mode": "adm_folder_price", "folder": fname}
    safe_answer_cb(call)
    bot.send_message(call.message.chat.id, f"<b>💰 {html.escape(fname)} ka naya price bhejein:</b>", parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_f_del_"))
def adm_f_del_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    fname = call.data.replace("adm_f_del_", "", 1)
    delete_folder(fname)
    invalidate_folder_videos_cache(fname)
    get_cached_folders(force_reload=True)
    safe_answer_cb(call, "Folder deleted", alert=True)
    adm_folders_menu_cb(call)


@bot.callback_query_handler(func=lambda c: c.data == "adm_comms_menu")
def adm_comms_menu_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    safe_answer_cb(call)
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        telebot.types.InlineKeyboardButton("📣 BROADCAST ALL USERS", callback_data="adm_do_broadcast"),
        telebot.types.InlineKeyboardButton("🎁 SEND OFFER TO NON-BUYERS", callback_data="adm_do_offer"),
        telebot.types.InlineKeyboardButton("🛠 BACK TO PANEL", callback_data="adm_panel_home"),
    )
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, "<b>📣 BROADCAST & OFFERS</b>", kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data == "adm_do_broadcast")
def adm_do_broadcast_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    admin_states[call.from_user.id] = {"mode": "adm_broadcast"}
    safe_answer_cb(call)
    bot.send_message(call.message.chat.id, "<b>📣 Broadcast message text bhejein:</b>", parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data == "adm_do_offer")
def adm_do_offer_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    admin_states[call.from_user.id] = {"mode": "adm_offer_send"}
    safe_answer_cb(call)
    bot.send_message(call.message.chat.id, "<b>🎁 Offer message text bhejein:</b>", parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data == "adm_settings_menu")
def adm_settings_menu_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    safe_answer_cb(call)
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("📌 SET UPI", callback_data="adm_s_upi"),
        telebot.types.InlineKeyboardButton("📝 SET START TEXT", callback_data="adm_s_start"),
        telebot.types.InlineKeyboardButton("🖼 SET START BANNER", callback_data="adm_s_banner"),
        telebot.types.InlineKeyboardButton("🔄 SYNC VIP VIDEOS", callback_data="adm_panel_sync"),
    )
    kb.add(telebot.types.InlineKeyboardButton("🛠 BACK TO PANEL", callback_data="adm_panel_home"))
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, "<b>⚙️ SETTINGS & SYNC</b>", kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_s_"))
def adm_settings_action_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    uid = call.from_user.id
    safe_answer_cb(call)
    if call.data == "adm_s_upi":
        admin_states[uid] = {"mode": "adm_set_upi"}
        bot.send_message(call.message.chat.id, "<b>📌 Naya UPI ID bhejein:</b>", parse_mode="HTML")
    elif call.data == "adm_s_start":
        admin_states[uid] = {"mode": "adm_set_start"}
        bot.send_message(call.message.chat.id, "<b>📝 Naya start text bhejein:</b>", parse_mode="HTML")
    elif call.data == "adm_s_banner":
        admin_states[uid] = {"mode": "set_start_image"}
        bot.send_message(call.message.chat.id, "<b>🖼 Naya start banner photo bhejein:</b>", parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data == "adm_panel_sync")
def adm_panel_sync_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    seed_existing_videos_and_folders_into_plans()
    cnt = len(load_plans().get("ONLINE_VIP_PLAN", {}).get("videos") or [])
    safe_answer_cb(call, f"Synced! VIP videos: {cnt}", alert=True)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_app_"))
def adm_approve_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    payload = call.data.replace("adm_app_", "", 1)
    uid_s, pid = payload.split("_", 1)
    uid = int(uid_s)
    _approve_user_plan(uid, pid)
    invalidate_user_grants_cache(uid)
    safe_answer_cb(call, f"Approved {uid}")
    kb_rev = telebot.types.InlineKeyboardMarkup().add(telebot.types.InlineKeyboardButton("🚫 REVOKE", callback_data=f"adm_rev_{uid}_{pid}"))
    try:
        bot.edit_message_caption(f"<b>✅ APPROVED {uid} ({html.escape(pid)})</b>", call.message.chat.id, call.message.message_id, reply_markup=kb_rev, parse_mode="HTML")
    except Exception:
        pass


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_rej_"))
def adm_reject_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    payload = call.data.replace("adm_rej_", "", 1)
    uid_s, pid = payload.split("_", 1) if "_" in payload else (payload, "ONLINE_VIP_PLAN")
    uid = int(uid_s)
    _reject_user_request(uid)
    safe_answer_cb(call, f"Rejected {uid}")
    try:
        bot.edit_message_caption(f"<b>❌ REJECTED {uid}</b>", call.message.chat.id, call.message.message_id, reply_markup=_build_admin_payment_kb(uid, pid), parse_mode="HTML")
    except Exception:
        pass


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_edit_"))
def adm_edit_plan_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    uid = int(call.data.replace("adm_edit_", "", 1).strip())
    admin_states[call.from_user.id] = {"mode": "edit_user_plan", "target_uid": uid}
    safe_answer_cb(call)
    bot.send_message(call.message.chat.id, f"<b>✏️ User <code>{uid}</code> ke liye PLAN_ID ya <code>FOLDER_PASS:NAME</code> bhejein:</b>", parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_rev_"))
def adm_revoke_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    payload = call.data.replace("adm_rev_", "", 1)
    uid_s, pid = payload.split("_", 1)
    uid = int(uid_s)
    revoke_plan_access(uid, pid)
    invalidate_user_grants_cache(uid)
    safe_answer_cb(call, f"Revoked {uid}")
    try:
        bot.send_message(uid, f"<b>⚠️ ACCESS REVOKED: {html.escape(pid)}</b>", parse_mode="HTML")
    except Exception:
        pass


@bot.callback_query_handler(func=lambda c: c.data == "adm_find_user_btn")
def adm_find_user_btn_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    admin_states[call.from_user.id] = {"mode": "find_user_query"}
    safe_answer_cb(call)
    bot.send_message(call.message.chat.id, "<b>🔍 USER ID ya @username bhejein:</b>", parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data in {"adm_plan_stats_btn", "adm_stats_rf"})
def adm_stats_home_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    force = call.data == "adm_stats_rf"
    safe_answer_cb(call, "Refreshed" if force else None)
    try:
        text, kb = _build_user_stats_home(force_reload=force)
    except Exception as e:
        print("ADM_STATS_HOME_ERR:", repr(e))
        traceback.print_exc()
        text = "<b>📊 USER STATS</b>\n<i>Stats load nahi ho paaye.</i>"
        kb = telebot.types.InlineKeyboardMarkup().add(
            telebot.types.InlineKeyboardButton("🛠 ADMIN PANEL", callback_data="adm_panel_home")
        )
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_stats_list_"))
def adm_stats_list_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    raw = call.data.replace("adm_stats_list_", "", 1)
    bkey, page_s = raw.rsplit("_", 1)
    bucket = _resolve_bucket(bkey)
    page = int(page_s) if page_s.isdigit() else 0
    safe_answer_cb(call)
    try:
        text, kb = _build_stats_user_page(bucket=bucket, page=page, force_reload=False)
    except Exception as e:
        print("ADM_STATS_LIST_ERR:", repr(e))
        traceback.print_exc()
        text = "<b>📊 USER STATS</b>\n<i>Page load nahi ho paaya.</i>"
        kb = telebot.types.InlineKeyboardMarkup().add(
            telebot.types.InlineKeyboardButton("📊 USER STATS", callback_data="adm_plan_stats_btn")
        )
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_stats_goto_"))
def adm_stats_goto_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    bkey = call.data.replace("adm_stats_goto_", "", 1).strip() or "ALL"
    bucket = _resolve_bucket(bkey)
    admin_states[call.from_user.id] = {"mode": "stats_goto_page", "bucket": bucket}
    safe_answer_cb(call)
    bot.send_message(
        call.message.chat.id,
        f"<b>🔢 <code>{html.escape(bucket)}</code> ke liye page number bhejein (jaise <code>4</code> ya <code>5</code>):</b>",
        parse_mode="HTML",
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_ud_"))
def adm_user_detail_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    uid = int(call.data.replace("adm_ud_", "", 1).strip())
    safe_answer_cb(call)
    text, kb = _build_user_detail_card(uid)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data == "noop")
def noop_cb(call):
    safe_answer_cb(call)


# ================= CHANNEL AUTO SAVE =================
@bot.channel_post_handler(content_types=["video"])
def auto_save_channel(msg):
    add_video(channel_folder, msg.video.file_id)
    invalidate_folder_videos_cache(channel_folder)
    plans = load_plans()
    vip = plans.setdefault("ONLINE_VIP_PLAN", {})
    vids = list(vip.get("videos") or [])
    if msg.video.file_id not in vids:
        vids.append(msg.video.file_id)
        vip["videos"] = vids
        save_plans(plans)


# ================= ADMIN ENTRY & DEBUG =================
@bot.message_handler(commands=["admin"])
def admin_panel(msg):
    if not is_admin(msg.from_user.id):
        return
    try:
        text, kb = _build_admin_panel_menu()
        bot.send_message(msg.chat.id, text, reply_markup=kb, parse_mode="HTML")
    except Exception as e:
        print("ADMIN_PANEL_ERROR:", repr(e))
        traceback.print_exc()
        bot.send_message(msg.chat.id, "<b>🛠 ADMIN CONTROL PANEL</b>", reply_markup=_build_admin_panel_kb(), parse_mode="HTML")


@bot.message_handler(commands=["statsdebug"])
def stats_debug_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    res = scan_real_db_access_sources()
    fp_lines = [f"• {k}: {len(v)}" for k, v in sorted(res["folder_passes"].items())]
    sample = "\n".join(html.escape(x) for x in res["sample_keys"][:12]) or "none"
    text = (
        "<b>🔎 DB ACCESS SCAN (READ-ONLY)</b>\n"
        f"• Candidate UIDs: <b>{res['candidates']}</b>\n"
        f"• VIP matched: <b>{len(res['vip_users'])}</b>\n"
        + ("\n".join(fp_lines) + "\n" if fp_lines else "")
        + f"<b>Sample keys:</b>\n<code>{sample}</code>"
    )
    bot.send_message(msg.chat.id, text, parse_mode="HTML")


# ================= MEDIA & SCREENSHOT HANDLER =================
@bot.message_handler(content_types=["photo", "video"])
def handle_media(msg):
    track_user(msg.from_user.id, msg.from_user)
    uid = msg.from_user.id
    state = admin_states.get(uid)

    if is_admin(uid) and isinstance(state, dict):
        mode = state.get("mode")
        pid = state.get("plan_id")
        if mode == "set_start_image" and msg.content_type == "photo":
            set_config("start_image", msg.photo[-1].file_id)
            admin_states[uid] = None
            bot.reply_to(msg, "<b>✅ START BANNER UPDATED</b>", parse_mode="HTML")
            return
        if mode == "set_plan_demo" and pid:
            plans = load_plans()
            p = plans.setdefault(pid, {"videos": [], "demos": [], "deleted_demos": [], "folders": []})
            mtype = "video" if msg.content_type == "video" else "photo"
            fid = msg.video.file_id if mtype == "video" else msg.photo[-1].file_id
            demos = list(p.get("demos") or [])
            demos.append({"file_id": fid, "type": mtype, "text": (msg.caption or "").strip()})
            p["demos"] = demos
            _sync_plan_demo_pointer(p)
            save_plans(plans)
            admin_states[uid] = None
            bot.reply_to(msg, f"<b>✅ DEMO ADDED TO {html.escape(pid)}</b>", parse_mode="HTML")
            return
        if mode == "add_plan_video" and pid and msg.content_type == "video":
            plans = load_plans()
            vids = plans.setdefault(pid, {}).setdefault("videos", [])
            if msg.video.file_id not in vids:
                vids.append(msg.video.file_id)
                save_plans(plans)
            bot.reply_to(msg, f"<b>✅ VIDEO ADDED TO {html.escape(pid)}</b>", parse_mode="HTML")
            return

    if is_admin(uid) and msg.content_type == "video" and uid in current_folder:
        folder_name = current_folder[uid]
        add_video(folder_name, msg.video.file_id)
        invalidate_folder_videos_cache(folder_name)
        bot.reply_to(msg, f"<b>✅ SAVED IN {html.escape(folder_name)}</b>", parse_mode="HTML")
        return

    if msg.content_type == "photo":
        if has_pending_request(uid):
            bot.send_message(msg.chat.id, "<b>⏳ AAPKA PURANA SCREENSHOT ABHI REVIEW ME HAI.</b>", parse_mode="HTML")
            return
        pid = user_pending_folder.get(uid) or get_config(f"pending_type_{uid}") or "ONLINE_VIP_PLAN"
        file_id = msg.photo[-1].file_id
        add_pending(uid, file_id)
        set_config(f"pending_type_{uid}", pid)
        set_config(f"pending_active_{uid}", "1")
        notify_admin_payment_request(uid, pid, file_id)
        bot.send_message(msg.chat.id, f"<b>⏳ SCREENSHOT RECEIVED FOR {html.escape(pid)}!</b>", parse_mode="HTML")


@bot.message_handler(func=lambda m: is_admin(m.from_user.id) and isinstance(admin_states.get(m.from_user.id), dict))
def admin_state_text_handler(msg):
    admin_id = msg.from_user.id
    state = admin_states.get(admin_id) or {}
    mode = state.get("mode")
    raw = (msg.text or "").strip()
    if not raw:
        return

    if mode == "stats_goto_page":
        if not raw.isdigit() or int(raw) <= 0:
            bot.reply_to(msg, "<b>Valid page number bhejein (jaise 4 ya 5).</b>", parse_mode="HTML")
            return
        bucket = state.get("bucket") or "ALL"
        admin_states[admin_id] = None
        text, kb = _build_stats_user_page(bucket=bucket, page=int(raw) - 1, force_reload=False)
        bot.send_message(msg.chat.id, text, reply_markup=kb, parse_mode="HTML")
    elif mode == "find_user_query":
        uid = _resolve_user_id_query(raw)
        if not uid:
            bot.reply_to(msg, "<b>❌ USER NOT FOUND.</b>", parse_mode="HTML")
            return
        admin_states[admin_id] = None
        text, kb = _build_user_detail_card(uid)
        bot.send_message(msg.chat.id, text, reply_markup=kb, parse_mode="HTML")
    elif mode == "edit_user_plan":
        target_uid = state.get("target_uid")
        user_pending_folder[target_uid] = raw
        set_config(f"pending_type_{target_uid}", raw)
        admin_states[admin_id] = None
        kb = telebot.types.InlineKeyboardMarkup().add(telebot.types.InlineKeyboardButton(f"✅ APPROVE {raw}", callback_data=f"adm_app_{target_uid}_{raw}"))
        bot.reply_to(msg, f"<b>✅ Updated: <code>{html.escape(raw)}</code></b>", reply_markup=kb, parse_mode="HTML")
    elif mode == "adm_create_plan":
        parts = [x.strip() for x in raw.split("|")]
        if len(parts) < 4 or not parts[3].isdigit():
            return
        pid, name, price, days = parts[0], parts[1], parts[2], int(parts[3])
        plans = load_plans()
        plans[pid] = {"name": name, "price": price, "days": days, "folders": [], "videos": [], "demos": [], "deleted_demos": [], "configured": True, "enabled": True}
        save_plans(plans)
        admin_states[admin_id] = None
        text, kb = _build_plan_detail_panel(pid)
        bot.send_message(msg.chat.id, text, reply_markup=kb, parse_mode="HTML")
    elif mode == "adm_plan_price":
        pid = state.get("plan_id")
        plans = load_plans()
        plans.setdefault(pid, {})["price"] = raw
        save_plans(plans)
        admin_states[admin_id] = None
        text, kb = _build_plan_detail_panel(pid)
        bot.send_message(msg.chat.id, text, reply_markup=kb, parse_mode="HTML")
    elif mode == "adm_plan_days" and raw.isdigit():
        pid = state.get("plan_id")
        plans = load_plans()
        plans.setdefault(pid, {})["days"] = int(raw)
        save_plans(plans)
        admin_states[admin_id] = None
        text, kb = _build_plan_detail_panel(pid)
        bot.send_message(msg.chat.id, text, reply_markup=kb, parse_mode="HTML")
    elif mode == "adm_plan_linkfld":
        pid = state.get("plan_id")
        plans = load_plans()
        flds = list(plans.setdefault(pid, {}).get("folders") or [])
        if raw not in flds:
            flds.append(raw)
        plans[pid]["folders"] = flds
        save_plans(plans)
        admin_states[admin_id] = None
        text, kb = _build_plan_detail_panel(pid)
        bot.send_message(msg.chat.id, text, reply_markup=kb, parse_mode="HTML")
    elif mode == "adm_plan_rename":
        pid = state.get("plan_id")
        plans = load_plans()
        plans.setdefault(pid, {})["name"] = raw
        save_plans(plans)
        admin_states[admin_id] = None
        text, kb = _build_plan_detail_panel(pid)
        bot.send_message(msg.chat.id, text, reply_markup=kb, parse_mode="HTML")
    elif mode == "adm_set_folder":
        current_folder[admin_id] = raw
        admin_states[admin_id] = None
        bot.reply_to(msg, f"<b>✅ Active folder: {html.escape(raw)}</b>", parse_mode="HTML")
    elif mode == "adm_folder_price":
        fname = state.get("folder")
        set_config(f"folder_price_{fname}", raw)
        admin_states[admin_id] = None
        bot.reply_to(msg, f"<b>✅ {html.escape(fname)} price: ₹{html.escape(raw)}</b>", parse_mode="HTML")
    elif mode == "adm_broadcast":
        admin_states[admin_id] = None
        sent = 0
        for u in get_cached_users():
            try:
                bot.send_message(u, f"<b>{html.escape(raw)}</b>", parse_mode="HTML")
                sent += 1
            except Exception:
                pass
        bot.reply_to(msg, f"<b>✅ Broadcast sent to {sent} users</b>", parse_mode="HTML")
    elif mode == "adm_offer_send":
        admin_states[admin_id] = None
        kb = telebot.types.InlineKeyboardMarkup().add(telebot.types.InlineKeyboardButton("📦 ALL PLANS & BUNDLES", callback_data="plans_menu"))
        sent = 0
        for u in get_cached_users():
            try:
                bot.send_message(u, f"<b>🎁 {html.escape(raw)}</b>", reply_markup=kb, parse_mode="HTML")
                sent += 1
            except Exception:
                pass
        bot.reply_to(msg, f"<b>✅ Offer sent to {sent} users</b>", parse_mode="HTML")
    elif mode == "adm_set_upi":
        set_config("upi_id", raw)
        admin_states[admin_id] = None
        bot.reply_to(msg, f"<b>✅ UPI updated: {html.escape(raw)}</b>", parse_mode="HTML")
    elif mode == "adm_set_start":
        set_config("start_text", raw)
        admin_states[admin_id] = None
        bot.reply_to(msg, "<b>✅ Start text updated</b>", parse_mode="HTML")


@bot.message_handler(func=lambda m: m.text == "📥 Download")
def reply_download_btn(msg):
    uid = msg.from_user.id
    track_user(uid, msg.from_user)
    unlocked = get_user_accessible_folders(uid)
    if not unlocked:
        kb_empty = telebot.types.InlineKeyboardMarkup(row_width=1)
        kb_empty.add(telebot.types.InlineKeyboardButton("📂 BUY FOLDER PASS", callback_data="folder_pass_menu"))
        kb_empty.add(telebot.types.InlineKeyboardButton("🏠 BACK TO MENU", callback_data="go_home"))
        bot.send_message(msg.chat.id, "<b>❌ KOI FOLDER PASS UNLOCK NAHI HAI.</b>", reply_markup=kb_empty, parse_mode="HTML")
        return

    kb_reply = telebot.types.ReplyKeyboardMarkup(resize_keyboard=True)
    for f in unlocked:
        kb_reply.add(f"📂 {f}")
    kb_reply.add("🏠 Menu")
    bot.send_message(msg.chat.id, "<b>📥 YOUR UNLOCKED FOLDERS:</b>", reply_markup=kb_reply, parse_mode="HTML")


@bot.message_handler(func=lambda m: m.text == "🏠 Menu")
def reply_menu_btn(msg):
    uid = msg.from_user.id
    track_user(uid, msg.from_user)
    send_start_response(msg.chat.id, uid=uid)


@bot.message_handler(func=lambda m: m.text and m.text.startswith("📂 "))
def reply_open_folder(msg):
    folder = _resolve_folder_name(msg.text.replace("📂 ", "", 1).strip())
    if not has_any_folder_access(msg.from_user.id, folder):
        bot.send_message(msg.chat.id, "<b>🔒 FOLDER LOCKED — FOLDER PASS LEIN.</b>", parse_mode="HTML")
        return
    vids = get_cached_folder_videos(folder)
    cap = get_video_caption_html(f"{folder} • Auto-delete 25m")
    sent_ids = []
    for v in vids:
        fid = v["file_id"] if isinstance(v, dict) else v
        m = bot.send_video(msg.chat.id, fid, caption=cap, parse_mode="HTML", protect_content=True)
        sent_ids.append(m.message_id)
    if sent_ids:
        set_expiry(msg.from_user.id, sent_ids, msg.chat.id, time.time() + 1500)


print("Bot Running...")
bot.infinity_polling(skip_pending=True, timeout=25, long_polling_timeout=25)
