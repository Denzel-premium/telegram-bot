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
DEFAULT_DEMO_SECONDS = 300
DEFAULT_PLANS_HEADER = "<b>📦 ALL PLANS & BUNDLES</b>\n<b>Apne hisab se plan ya bundle chunein.</b>"
DEFAULT_VIP_NAME = "Main VIP"
USERS_PAGE_SIZE = 7

_lock = threading.RLock()
_plans_cache = {"ts": 0.0, "data": None}
_folders_cache = {"ts": 0.0, "data": None}
_users_cache = {"ts": 0.0, "data": None}
_grants_cache = {}          # uid -> (ts, dict)
_folder_vids_cache = {}     # folder -> (ts, list)
_admin_users_view_cache = {"ts": 0.0, "rows": None}

_PLANS_CACHE_TTL = 45.0
_FOLDERS_CACHE_TTL = 30.0
_USERS_CACHE_TTL = 60.0
_GRANTS_CACHE_TTL = 20.0
_FOLDER_VIDS_CACHE_TTL = 25.0
_ADMIN_USERS_VIEW_TTL = 15.0


def invalidate_plans_cache():
    with _lock:
        _plans_cache["ts"] = 0.0
        _plans_cache["data"] = None
        _admin_users_view_cache["ts"] = 0.0


def invalidate_folder_videos_cache(folder=None):
    with _lock:
        if folder:
            _folder_vids_cache.pop(folder, None)
        else:
            _folder_vids_cache.clear()
        _folders_cache["ts"] = 0.0


def invalidate_user_grants_cache(uid):
    with _lock:
        _grants_cache.pop(int(uid), None)
        _admin_users_view_cache["ts"] = 0.0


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
        db_users = list(get_all_users() or [])
    except Exception as e:
        print("get_all_users error:", e)
        db_users = list(_users_cache["data"] or [])
    merged = sorted(set(int(u) for u in db_users if str(u).isdigit()) | {int(u) for u in all_user_ids if str(u).isdigit()})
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
    base_upi = str(get_config("upi_id") or "")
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
        _admin_users_view_cache["ts"] = 0.0


def seed_existing_videos_and_folders_into_plans():
    try:
        plans = load_plans(force_reload=True)
        vip = plans.setdefault("ONLINE_VIP_PLAN", {})
        changed = False

        db_vids = collect_all_db_videos()
        existing_vids = list(vip.get("videos") or [])
        for fid in db_vids:
            if fid not in existing_vids:
                existing_vids.append(fid)
                changed = True
        if existing_vids != (vip.get("videos") or []):
            vip["videos"] = existing_vids

        if str(get_config("vip_folders_seeded") or "") != "1":
            db_folders = get_cached_folders(force_reload=True)
            existing_folders = list(vip.get("folders") or [])
            for f in db_folders:
                if f not in existing_folders:
                    existing_folders.append(f)
                    changed = True
            vip["folders"] = existing_folders
            set_config("vip_folders_seeded", "1")
            changed = True

        if changed:
            vip["configured"] = True
            save_plans(plans)
    except Exception as e:
        print("seed_existing_videos_and_folders_into_plans error:", e)


def get_own_plan_demos(plan_id, plans=None):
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

    if not out and plan_id == "ONLINE_VIP_PLAN":
        fallback_vids = list(plan.get("videos") or []) or collect_all_db_videos()
        for idx, fid in enumerate(fallback_vids[:4], start=1):
            out.append({"file_id": fid, "type": "video", "text": f"VIP PREVIEW {idx}"})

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


def parse_duration_to_seconds(raw):
    s = (raw or "").strip().lower()
    if s.endswith("m") and s[:-1].isdigit():
        return int(s[:-1]) * 60
    if s.endswith("s") and s[:-1].isdigit():
        return int(s[:-1])
    if s.isdigit():
        val = int(s)
        return val * 60 if val <= 30 else val
    return None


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
        _admin_users_view_cache["ts"] = 0.0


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


def get_plan_video_count(pid, plan=None, plans=None, expanded=None):
    if plans is None:
        plans = load_plans()
    if plan is None:
        plan = (plans or {}).get(pid) or {}
    custom_cnt = plan.get("display_video_count")
    if custom_cnt is not None and str(custom_cnt).strip() != "":
        try:
            return max(0, int(custom_cnt))
        except Exception:
            pass
    if expanded is None:
        expanded = expand_plan_targets(pid, plans)
    return len(expanded.get("videos") or [])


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


def _has_any_active_plan_or_vip(uid, now=None):
    if is_admin(uid):
        return True
    if get_active_grants(uid, now):
        return True
    try:
        if is_premium(uid):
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
    if is_admin(uid):
        return True
    resolved = _resolve_folder_name(folder)
    try:
        if has_folder_access_db(uid, resolved) or has_folder_access_db(uid, folder):
            return True
    except Exception:
        pass

    plans = load_plans()
    active_grants = get_active_grants(uid, now)
    for gid in active_grants:
        expanded = expand_plan_targets(gid, plans)
        folders_low = {str(x).strip().lower() for x in expanded["folders"]}
        if resolved.lower() in folders_low:
            return True
        if gid == "ONLINE_VIP_PLAN":
            return True

    if is_plan_active(uid, "ONLINE_VIP_PLAN", now):
        return True

    return False


def get_user_accessible_folders(uid, now=None):
    all_folders = get_cached_folders()
    if is_admin(uid):
        return all_folders

    unlocked = []
    for f in all_folders:
        if has_any_folder_access(uid, f, now):
            unlocked.append(f)

    plans = load_plans()
    for gid in get_active_grants(uid, now):
        for f in expand_plan_targets(gid, plans)["folders"]:
            resolved = _resolve_folder_name(f)
            if resolved and resolved not in unlocked:
                unlocked.append(resolved)

    if not unlocked and _has_any_active_plan_or_vip(uid, now):
        for gid in get_active_grants(uid, now):
            for f in (plans.get(gid, {}).get("folders") or []):
                resolved = _resolve_folder_name(f)
                if resolved and resolved not in unlocked:
                    unlocked.append(resolved)
        if not unlocked:
            unlocked.extend(all_folders)

    return unlocked


def get_effective_plan_price(uid, plan_id, plan=None):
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
    plans = load_plans()
    days = int((plans.get(plan_id) or {}).get("days") or 0)
    now = time.time()
    expires_at = 0 if days <= 0 else now + (days * 86400)

    grants = load_user_grants(uid, force_reload=True)
    expanded = expand_plan_targets(plan_id, plans)
    for target_pid in expanded["plans"]:
        grants[target_pid] = {"granted_at": now, "expires_at": expires_at, "expired_at": 0, "days": days}
        if target_pid == "ONLINE_VIP_PLAN":
            add_premium(uid)
            set_config(f"vip_time_{uid}", str(now))
    for folder in expanded["folders"]:
        grant_folder_access_db(uid, folder)
        set_config(f"folder_time_{uid}_{folder}", str(now))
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

    expanded = expand_plan_targets(plan_id, plans)
    for pid in expanded["plans"]:
        if pid in grants:
            grants[pid]["expires_at"] = now
            grants[pid]["expired_at"] = now
        if pid == "ONLINE_VIP_PLAN":
            remove_premium(uid)
            set_config(f"vip_time_{uid}", "None")
    save_user_grants(uid, grants)

    remaining_folders = set()
    for active_pid in get_active_grants(uid, now):
        remaining_folders.update(expand_plan_targets(active_pid, plans)["folders"])
    for folder in expanded["folders"]:
        if folder not in remaining_folders:
            revoke_folder_access_db(uid, folder)
            set_config(f"folder_time_{uid}_{folder}", "None")


def has_pending_request(uid):
    try:
        pending = get_pending() or []
        return any(int(item.get("user_id")) == int(uid) for item in pending)
    except Exception:
        return bool(get_config(f"pending_active_{uid}") == "1")


def _build_admin_payment_kb(uid, pid):
    kb = telebot.types.InlineKeyboardMarkup(row_width=3)
    kb.add(
        telebot.types.InlineKeyboardButton("✅ APPROVE", callback_data=f"adm_app_{uid}_{pid}"),
        telebot.types.InlineKeyboardButton("❌ REJECT", callback_data=f"adm_rej_{uid}_{pid}"),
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
                f"<b>📦 PLAN:</b> <code>{html.escape(pid)}</code>\n"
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
        users = get_cached_users(force_reload=True)
        curr_time = str(time.time())
        folders = get_cached_folders(force_reload=True)
        for uid in users:
            if is_premium(uid):
                v_t = get_config(f"vip_time_{uid}")
                if not v_t or str(v_t).strip() in ["None", "N/A", ""]:
                    set_config(f"vip_time_{uid}", curr_time)
            for f in folders:
                if has_folder_access_db(uid, f):
                    f_t = get_config(f"folder_time_{uid}_{f}")
                    if not f_t or str(f_t).strip() in ["None", "N/A", ""]:
                        set_config(f"folder_time_{uid}_{f}", curr_time)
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

            users = get_cached_users()
            plans = load_plans()
            for uid in users:
                grants = load_user_grants(uid)
                if not grants:
                    continue
                changed = False
                for pid, info in list(grants.items()):
                    exp = float(info.get("expires_at") or 0)
                    if exp > 0 and now >= exp and float(info.get("expired_at") or 0) == 0:
                        grants[pid]["expired_at"] = now
                        changed = True
                        revoke_plan_access(uid, pid)
                        p = plans.get(pid, {})
                        pname = (p.get("name") or pid).upper()
                        rprice = str(p.get("renew_price") or "").strip()
                        rdays = int(p.get("renew_window_days") or 0)
                        msg = f"<b>⏳ PLAN EXPIRED: {html.escape(pname)}</b>"
                        if rprice and rdays > 0:
                            msg += (
                                f"\n<b>🎁 RENEWAL OFFER: {rdays} DIN KE ANDAR ₹{html.escape(rprice)} "
                                f"(BAAD ME ₹{html.escape(str(p.get('price', '29')))})</b>"
                            )
                        kb = telebot.types.InlineKeyboardMarkup()
                        kb.add(telebot.types.InlineKeyboardButton(f"🔄 RENEW {pname}", callback_data=f"buy_plan_{pid}"))
                        try:
                            bot.send_message(uid, msg, reply_markup=kb, parse_mode="HTML")
                        except Exception:
                            pass
                if changed:
                    save_user_grants(uid, grants)
        except Exception as e:
            print("Expiry worker error:", e)
        time.sleep(60)


threading.Thread(target=expiry_worker, daemon=True).start()


# ================= HELPER FUNCTIONS =================
def is_admin(user_id):
    if not ADMIN_ID:
        return False
    return str(user_id).strip() == str(ADMIN_ID).strip()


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
    for uid in get_cached_users():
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


def get_user_category(uid, folders=None):
    active = get_active_grants(uid)
    if folders is None:
        folders = get_cached_folders()
    has_vip = is_plan_active(uid, "ONLINE_VIP_PLAN")
    unlocked_folders = [f for f in folders if has_any_folder_access(uid, f)]
    has_bundle = BUNDLE_ID in active
    has_custom = any(pid not in {"ONLINE_VIP_PLAN", BUNDLE_ID} for pid in active)

    if has_bundle:
        return "both", "ALL PLAN BUNDLE"
    if has_vip and (unlocked_folders or has_custom):
        return "both", "BOTH (VIP + PASS)"
    if has_vip:
        return "vip", "MAIN VIP"
    if unlocked_folders or has_custom:
        return "folder", "FOLDER/PLAN PASS"
    return "none", "NO PLAN"


def format_user_plan_summary(uid, folders=None):
    now = time.time()
    cat, badge = get_user_category(uid, folders)
    grants = load_user_grants(uid)
    active_grants = get_active_grants(uid, now)

    if active_grants:
        parts = []
        for pid, info in active_grants.items():
            exp = float(info.get("expires_at") or 0)
            granted_at = float(info.get("granted_at") or 0)
            if granted_at <= 0 and pid == "ONLINE_VIP_PLAN":
                vt = get_config(f"vip_time_{uid}")
                if vt and str(vt).replace(".", "", 1).isdigit():
                    granted_at = float(vt)
            exp_txt = "LIFETIME" if exp == 0 else format_expiry_text(exp)
            tenure_txt = _format_tenure(granted_at, now)
            parts.append(f"{html.escape(pid)}: <b>{html.escape(exp_txt)}</b> ({html.escape(tenure_txt)})")
        return cat, badge, " | ".join(parts)

    if grants:
        last_pid, last_info = next(iter(grants.items()))
        granted_at = float(last_info.get("granted_at") or 0)
        return cat, badge, f"EXPIRED ({html.escape(last_pid)} • {_format_tenure(granted_at, now)})"

    return cat, badge, "No active plan"


def _build_admin_users_snapshot(force_reload=False):
    now = time.time()
    with _lock:
        if (
            not force_reload
            and _admin_users_view_cache["rows"] is not None
            and (now - _admin_users_view_cache["ts"]) < _ADMIN_USERS_VIEW_TTL
        ):
            return list(_admin_users_view_cache["rows"])

    users = get_cached_users()
    folders = get_cached_folders()
    rows = []
    for u in users:
        cat, badge, summary = format_user_plan_summary(u, folders)
        rows.append((u, cat, badge, summary))

    with _lock:
        _admin_users_view_cache["rows"] = rows
        _admin_users_view_cache["ts"] = time.time()
    return list(rows)


def _build_user_detail_card(uid):
    uid = int(uid)
    now = time.time()
    folders = get_cached_folders()
    plans = load_plans()
    cat, badge, summary = format_user_plan_summary(uid, folders)
    grants = load_user_grants(uid)
    active_grants = get_active_grants(uid, now)

    lines = [
        "<b>🔍 USER FULL DETAILS</b>",
        f"• <b>User:</b> {get_user_display_label(uid)}",
        f"• <b>Category:</b> <b>{html.escape(badge)}</b> (<code>{cat}</code>)",
        f"• <b>Status:</b> {summary}",
        "",
        "<b>📦 ACTIVE PLANS</b>",
    ]

    if active_grants:
        for pid, info in active_grants.items():
            exp = float(info.get("expires_at") or 0)
            granted_at = float(info.get("granted_at") or 0)
            if granted_at <= 0 and pid == "ONLINE_VIP_PLAN":
                vt = get_config(f"vip_time_{uid}")
                if vt and str(vt).replace(".", "", 1).isdigit():
                    granted_at = float(vt)
            pname = (plans.get(pid, {}).get("name") or pid).strip()
            exp_txt = "LIFETIME" if exp == 0 else format_expiry_text(exp)
            tenure_txt = _format_tenure(granted_at, now)
            lines.append(
                f"  - <b>{html.escape(pname)}</b> (<code>{html.escape(pid)}</code>)\n"
                f"    ⏳ Expiry: <b>{html.escape(exp_txt)}</b>\n"
                f"    🗓 Kitne din se: <b>{html.escape(tenure_txt)}</b>"
            )
    else:
        lines.append("  - <i>Koi active plan nahi liya hai.</i>")

    expired_items = [
        (pid, info)
        for pid, info in grants.items()
        if float(info.get("expires_at") or 0) > 0 and float(info.get("expires_at") or 0) <= now
    ]
    if expired_items:
        lines.append("")
        lines.append("<b>⌛ EXPIRED HISTORY</b>")
        for pid, info in expired_items:
            granted_at = float(info.get("granted_at") or 0)
            exp = float(info.get("expires_at") or 0)
            lines.append(
                f"  - <code>{html.escape(pid)}</code> • {html.escape(_format_tenure(granted_at, now))} • "
                f"{html.escape(format_expiry_text(exp))}"
            )

    unlocked = [f for f in folders if has_any_folder_access(uid, f, now)]
    if unlocked:
        lines.append("")
        lines.append("<b>📂 UNLOCKED FOLDERS:</b> " + ", ".join(f"<code>{html.escape(f)}</code>" for f in unlocked))

    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("✏️ EDIT PLAN", callback_data=f"adm_edit_{uid}"),
        telebot.types.InlineKeyboardButton("🚫 REVOKE ALL", callback_data=f"adm_rev_{uid}_ALL"),
    )
    kb.add(telebot.types.InlineKeyboardButton("📋 BACK TO USERS", callback_data="adm_users_all_0"))
    return "\n".join(lines), kb


def _build_plan_stats_view(plans=None, users=None, now=None):
    if plans is None:
        plans = load_plans()
    if users is None:
        users = get_cached_users()
    if now is None:
        now = time.time()

    total_users = len(users)
    lines = [f"<b>📊 PLAN-WISE USER COUNTS</b> (Total Users: <b>{total_users}</b>)", ""]
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)

    for pid, pdata in plans.items():
        pname = (pdata.get("name") or pid).strip()
        active_cnt = sum(1 for uid in users if is_plan_active(uid, pid, now))
        not_taken_cnt = max(0, total_users - active_cnt)
        lines.append(
            f"• <b>{html.escape(pname)}</b> (<code>{html.escape(pid)}</code>)\n"
            f"   ✅ Liya: <b>{active_cnt}</b> | ❌ Nahi liya: <b>{not_taken_cnt}</b>"
        )
        kb.add(
            telebot.types.InlineKeyboardButton(
                f"👥 {pname[:22]} ({active_cnt} ✅ / {not_taken_cnt} ❌)",
                callback_data=f"adm_plan_users_{pid}_0",
            )
        )

    kb.add(telebot.types.InlineKeyboardButton("📋 BACK TO USERS", callback_data="adm_users_all_0"))
    return "\n".join(lines), kb


def _build_plan_users_page(pid, page=0, force_reload=False):
    users = get_cached_users(force_reload=force_reload)
    plans = load_plans(force_reload=force_reload)
    now = time.time()
    pdata = plans.get(pid) or {}
    pname = (pdata.get("name") or pid).strip()

    matched = [uid for uid in users if is_plan_active(uid, pid, now)]
    total = len(matched)
    total_pages = max(1, (total + USERS_PAGE_SIZE - 1) // USERS_PAGE_SIZE)
    page = max(0, min(int(page), total_pages - 1))

    start = page * USERS_PAGE_SIZE
    chunk = matched[start : start + USERS_PAGE_SIZE]

    lines = [
        f"<b>👥 {html.escape(pname)}</b> (<code>{html.escape(pid)}</code>)",
        f"Active: <b>{total}</b> | Page <b>{page + 1}/{total_pages}</b>",
        "",
    ]

    kb = telebot.types.InlineKeyboardMarkup(row_width=4)
    if not chunk:
        lines.append("<i>Is plan me koi active user nahi hai.</i>")
    else:
        user_btns = []
        for idx, uid in enumerate(chunk, start=start + 1):
            info = load_user_grants(uid).get(pid) or {}
            exp = float(info.get("expires_at") or 0)
            granted_at = float(info.get("granted_at") or 0)
            if granted_at <= 0 and pid == "ONLINE_VIP_PLAN":
                vt = get_config(f"vip_time_{uid}")
                if vt and str(vt).replace(".", "", 1).isdigit():
                    granted_at = float(vt)
            exp_txt = "LIFETIME" if exp == 0 else format_expiry_text(exp)
            tenure_txt = _format_tenure(granted_at, now)
            lines.append(
                f"{idx}. {get_user_display_label(uid)}\n"
                f"   └ ⏳ {html.escape(exp_txt)} • 🗓 {html.escape(tenure_txt)}"
            )
            user_btns.append(telebot.types.InlineKeyboardButton(f"👤 #{idx}", callback_data=f"adm_ud_{uid}"))
        kb.row(*user_btns[:4])
        if len(user_btns) > 4:
            kb.row(*user_btns[4:7])

    nav = []
    if page > 0:
        nav.append(telebot.types.InlineKeyboardButton("⏮️ 1", callback_data=f"adm_plan_users_{pid}_0"))
        nav.append(telebot.types.InlineKeyboardButton("◀️ PREV", callback_data=f"adm_plan_users_{pid}_{page - 1}"))
    nav.append(telebot.types.InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data="noop"))
    if page + 1 < total_pages:
        nav.append(telebot.types.InlineKeyboardButton("NEXT ▶️", callback_data=f"adm_plan_users_{pid}_{page + 1}"))
        nav.append(telebot.types.InlineKeyboardButton(f"⏭️ {total_pages}", callback_data=f"adm_plan_users_{pid}_{total_pages - 1}"))
    kb.row(*nav)

    kb.row(
        telebot.types.InlineKeyboardButton("📊 ALL PLANS", callback_data="adm_plan_stats_btn"),
        telebot.types.InlineKeyboardButton("📋 ALL USERS", callback_data="adm_users_all_0"),
    )
    return "\n".join(lines), kb


def _build_users_page(cat="all", page=0, force_reload=False):
    cat = (cat or "all").lower()
    if cat not in {"all", "vip", "folder", "both", "none"}:
        cat = "all"

    rows = _build_admin_users_snapshot(force_reload=force_reload)
    filtered = [(u, badge, summary) for (u, c, badge, summary) in rows if cat == "all" or c == cat]

    plans = load_plans()
    now = time.time()
    plan_counts_inline = [
        f"{html.escape(str(pdata.get('name') or pid))}: <b>{sum(1 for (u, _, _, _) in rows if is_plan_active(u, pid, now))}</b>"
        for pid, pdata in list(plans.items())[:4]
    ]

    total = len(filtered)
    total_pages = max(1, (total + USERS_PAGE_SIZE - 1) // USERS_PAGE_SIZE)
    page = max(0, min(int(page), total_pages - 1))

    start = page * USERS_PAGE_SIZE
    chunk = filtered[start : start + USERS_PAGE_SIZE]

    lines = [
        f"<b>📋 USERS ({cat.upper()})</b> — Page <b>{page + 1}/{total_pages}</b> (Total: <b>{total}</b>)",
        "📊 " + (" | ".join(plan_counts_inline) if plan_counts_inline else "No plans"),
        "",
    ]

    kb = telebot.types.InlineKeyboardMarkup(row_width=4)
    if not chunk:
        lines.append("<i>Is category me koi user nahi mila.</i>")
    else:
        user_btns = []
        for idx, (u, badge, summary) in enumerate(chunk, start=start + 1):
            lines.append(
                f"{idx}. {get_user_display_label(u)} — <b>{html.escape(badge)}</b>\n"
                f"   └ {summary}"
            )
            user_btns.append(telebot.types.InlineKeyboardButton(f"👤 #{idx}", callback_data=f"adm_ud_{u}"))
        kb.row(*user_btns[:4])
        if len(user_btns) > 4:
            kb.row(*user_btns[4:7])

    kb.row(
        *[
            telebot.types.InlineKeyboardButton(
                f"{'• ' if c == cat else ''}{c.upper()}",
                callback_data=f"adm_users_{c}_0",
            )
            for c in ("all", "vip", "folder", "both", "none")
        ]
    )

    nav = []
    if page > 0:
        nav.append(telebot.types.InlineKeyboardButton("⏮️ 1", callback_data=f"adm_users_{cat}_0"))
        nav.append(telebot.types.InlineKeyboardButton("◀️ PREV", callback_data=f"adm_users_{cat}_{page - 1}"))
    nav.append(telebot.types.InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data="noop"))
    if page + 1 < total_pages:
        nav.append(telebot.types.InlineKeyboardButton("NEXT ▶️", callback_data=f"adm_users_{cat}_{page + 1}"))
        nav.append(telebot.types.InlineKeyboardButton(f"⏭️ {total_pages}", callback_data=f"adm_users_{cat}_{total_pages - 1}"))
    kb.row(*nav)

    jump_row = []
    if page - 5 >= 0:
        jump_row.append(telebot.types.InlineKeyboardButton("-5", callback_data=f"adm_users_{cat}_{page - 5}"))
    jump_row.append(telebot.types.InlineKeyboardButton("🔢 GOTO PAGE", callback_data=f"adm_goto_{cat}"))
    jump_row.append(telebot.types.InlineKeyboardButton("🔄 REFRESH", callback_data=f"adm_users_rf_{cat}_{page}"))
    if page + 5 < total_pages:
        jump_row.append(telebot.types.InlineKeyboardButton("+5", callback_data=f"adm_users_{cat}_{page + 5}"))
    kb.row(*jump_row)

    kb.row(
        telebot.types.InlineKeyboardButton("🔍 FIND USER", callback_data="adm_find_user_btn"),
        telebot.types.InlineKeyboardButton("📊 PLAN STATS", callback_data="adm_plan_stats_btn"),
    )
    kb.row(telebot.types.InlineKeyboardButton("🛠 ADMIN PANEL", callback_data="adm_panel_home"))
    return "\n".join(lines), kb


def _build_admin_panel_fallback_kb():
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("📋 USERS (7/PAGE)", callback_data="adm_users_all_0"),
        telebot.types.InlineKeyboardButton("🔍 FIND USER", callback_data="adm_find_user_btn"),
        telebot.types.InlineKeyboardButton("📊 PLAN STATS", callback_data="adm_plan_stats_btn"),
        telebot.types.InlineKeyboardButton("📩 REQUESTS", callback_data="adm_panel_requests"),
        telebot.types.InlineKeyboardButton("📦 PLANS LIST", callback_data="adm_panel_plans"),
        telebot.types.InlineKeyboardButton("📂 FOLDERS", callback_data="adm_panel_folders"),
    )
    kb.row(telebot.types.InlineKeyboardButton("🔄 SYNC VIP VIDEOS", callback_data="adm_panel_sync"))
    return kb


def _build_admin_panel_menu():
    rows = _build_admin_users_snapshot()
    folders = get_cached_folders()
    plans = load_plans()
    text = (
        f"<b>🛠 ADMIN CONTROL PANEL</b>\n"
        f"• Total Users: <b>{len(rows)}</b> | Plans: <b>{len(plans)}</b> | Folders: <b>{len(folders)}</b>\n"
        f"• Neeche buttons se users, plans, requests aur commands manage karein:"
    )
    return text, _build_admin_panel_fallback_kb()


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


# ================= USER DOWNLOAD (ONLY FILES + BACK TO MENU) =================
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
        kb.add(telebot.types.InlineKeyboardButton("💳 I HAVE PAID", callback_data="paid_main"))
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
        "<b>📥 YOUR FILES / FOLDERS</b>\n<b>Jis file/folder par click karoge, uske videos milenge:</b>"
        if count
        else "<b>❌ KOI ACTIVE PLAN YA UNLOCKED FILE NAHI HAI.</b>"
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
        safe_answer_cb(call, "Locked / Expired", alert=True)
        return
    safe_answer_cb(call, f"Sending {folder}...")

    _clear_user_files_end_bar(chat_id, uid)

    vids = get_cached_folder_videos(folder)
    if not vids:
        kb = telebot.types.InlineKeyboardMarkup(row_width=1)
        kb.add(telebot.types.InlineKeyboardButton("🏠 BACK TO MENU", callback_data="go_home"))
        m = bot.send_message(
            chat_id,
            f"<b>📂 {html.escape(folder.upper())} ME ABHI KOI VIDEO NAHI HAI.</b>",
            reply_markup=kb,
            parse_mode="HTML",
        )
        user_files_end_msg_id[(chat_id, uid)] = m.message_id
        return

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
    end_msg = bot.send_message(
        chat_id,
        f"<b>✅ {html.escape(folder.upper())} VIDEOS SENT.</b>",
        reply_markup=kb_back,
        parse_mode="HTML",
    )
    user_files_end_msg_id[(chat_id, uid)] = end_msg.message_id


# ================= PLANS & DEMO =================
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
        offer_tag = f" • OFFER {rem_h}H" if is_offer else ""
        active_tag = " ✅" if is_plan_active(uid, pid) else ""

        expanded = expand_plan_targets(pid, plans)
        meta = []
        if p.get("show_videos_count", True):
            vid_count = get_plan_video_count(pid, p, plans, expanded)
            meta.append(f"{vid_count} VID")
        if p.get("show_folders_count", True):
            meta.append(f"{len(expanded['folders'])} FLD")
        meta_str = f" [{' • '.join(meta)}]" if meta else ""

        icon = "💎" if (pid == BUNDLE_ID or p.get("is_bundle")) else ("👑" if pid == "ONLINE_VIP_PLAN" else "📦")
        kb.add(
            telebot.types.InlineKeyboardButton(
                f"{icon} {pname} ({validity}) • ₹{price}{meta_str}{offer_tag}{active_tag}",
                callback_data=f"view_plan_{pid}",
            )
        )

    kb.add(telebot.types.InlineKeyboardButton("📂 FOLDER PASSES", callback_data="folder_pass_menu"))
    kb.row(telebot.types.InlineKeyboardButton("🏠 BACK TO MENU", callback_data="go_home"))

    text = get_plans_menu_header() if sorted_plans else "<b>📦 ABHI KOI PLAN SET NAHI HUA HAI.</b>"
    _edit_or_replace_menu(chat_id, msg.message_id, text, kb, getattr(msg, "content_type", None), msg=msg)


def _build_qr_payload(uid, pid, plan):
    price, is_offer, rem_h = get_effective_plan_price(uid, pid, plan)
    upi_id = (plan.get("upi_id") or get_config("upi_id") or "example@upi").strip()
    days = int(plan.get("days") or 0)
    validity = "LIFETIME" if days <= 0 else f"{days} DAYS"

    upi_url = f"upi://pay?pa={upi_id}&pn=Premium&am={price}&cu=INR"
    qr_api = (
        f"https://api.qrserver.com/v1/create-qr-code/"
        f"?size=250x250&margin=10&bgcolor=ffffff&color=000000&data={urllib.parse.quote(upi_url)}"
    )

    caption = (
        f"<b>💳 {(plan.get('name') or pid).upper()}</b>\n"
        f"<b>⏳ VALIDITY: {validity}</b>\n"
        f"<b>💰 AMOUNT: ₹{html.escape(str(price))}</b>"
        + (f" <s>₹{html.escape(str(plan.get('price')))}</s> <b>(OFFER: {rem_h}H)</b>" if is_offer else "")
        + f"\n<b>📌 UPI:</b> <code>{html.escape(upi_id)}</code>\n"
        "<b>PAYMENT KE BAAD SCREENSHOT BHEJEIN.</b>"
    )
    return price, qr_api, caption


def _build_plan_card_markup(uid, pid, demos, next_idx=0, demo_opened=False, plan=None):
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    if not demo_opened:
        if demos:
            kb.add(telebot.types.InlineKeyboardButton("👁️ WATCH DEMO", callback_data=f"vip_next_{pid}_0"))
        kb.add(telebot.types.InlineKeyboardButton("💳 I HAVE PAID", callback_data=f"paid_plan_{pid}"))
    else:
        if len(demos or []) > 1:
            kb.add(
                telebot.types.InlineKeyboardButton(
                    f"⏭️ NEXT DEMO ({next_idx + 1}/{len(demos)})",
                    callback_data=f"vip_next_{pid}_{next_idx}",
                )
            )
        kb.add(telebot.types.InlineKeyboardButton("💳 I HAVE PAID", callback_data=f"paid_plan_{pid}"))

    kb.add(telebot.types.InlineKeyboardButton("📦 ALL PLANS & BUNDLES", callback_data="plans_menu"))
    kb.add(telebot.types.InlineKeyboardButton("📂 FOLDER PASSES", callback_data="folder_pass_menu"))
    kb.row(telebot.types.InlineKeyboardButton("🏠 BACK TO MENU", callback_data="go_home"))
    return kb


def send_plan_card_with_qr(chat_id, uid, pid, old_message_id=None, old_msg=None):
    plans = load_plans()
    plan = plans.get(pid)
    if not plan:
        return
    user_pending_folder[uid] = pid
    demos = get_own_plan_demos(pid, plans)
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
    demos = get_own_plan_demos(pid, plans)
    if not demos:
        return

    prev_demo_ids = user_demo_msg_ids.pop((chat_id, uid), [])
    qr_mid = user_qr_msg_id.get((chat_id, uid, pid)) or old_message_id

    if qr_mid:
        try:
            bot.edit_message_reply_markup(chat_id, qr_mid, reply_markup=None)
        except Exception:
            pass
        user_qr_msg_id[(chat_id, uid, pid)] = qr_mid
    else:
        _, qr_api, caption = _build_qr_payload(uid, pid, plan)
        try:
            qr_msg = bot.send_photo(chat_id, qr_api, caption=caption, parse_mode="HTML")
        except Exception:
            qr_msg = bot.send_message(chat_id, caption, parse_mode="HTML")
        qr_mid = qr_msg.message_id
        user_qr_msg_id[(chat_id, uid, pid)] = qr_mid

    _delete_ids_quietly(chat_id, [m for m in prev_demo_ids if m != qr_mid])

    sec = get_demo_delete_seconds(pid)
    batch_size = min(2, len(demos))
    total = len(demos)
    start_idx = start_idx % total

    media_group = []
    batch_demos = []
    for offset in range(batch_size):
        d = demos[(start_idx + offset) % total]
        batch_demos.append(d)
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
            for d in batch_demos:
                try:
                    if d.get("type") == "video" and d.get("file_id"):
                        m = bot.send_video(chat_id, d["file_id"], parse_mode="HTML", protect_content=True)
                        sent_demo_ids.append(m.message_id)
                    elif d.get("type") == "photo" and d.get("file_id"):
                        m = bot.send_photo(chat_id, d["file_id"], parse_mode="HTML")
                        sent_demo_ids.append(m.message_id)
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


@bot.callback_query_handler(func=lambda c: c.data == "view_plan_ONLINE_VIP_PLAN")
def view_vip_direct_cb(call):
    safe_answer_cb(call)
    send_plan_card_with_qr(
        chat_id=call.message.chat.id,
        uid=call.from_user.id,
        pid="ONLINE_VIP_PLAN",
        old_message_id=call.message.message_id,
        old_msg=call.message,
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("vip_next_"))
def vip_next_demo_cb(call):
    safe_answer_cb(call)
    rest = call.data.replace("vip_next_", "", 1)
    if "_" in rest:
        pid, idx_s = rest.rsplit("_", 1)
        idx = int(idx_s) if idx_s.isdigit() else 0
    else:
        pid, idx = rest, 0
    send_plan_demo_batch_only(
        chat_id=call.message.chat.id,
        uid=call.from_user.id,
        pid=pid,
        start_idx=idx,
        old_message_id=call.message.message_id,
        old_msg=call.message,
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("view_plan_"))
def view_plan_cb(call):
    pid = call.data.replace("view_plan_", "", 1)
    plans = load_plans()
    plan = plans.get(pid)
    if not plan:
        safe_answer_cb(call, "Plan not found", alert=True)
        return
    safe_answer_cb(call)

    uid = call.from_user.id
    msg = call.message
    _clear_user_demo_and_qr(msg.chat.id, uid, keep_qr_msg_id=msg.message_id)
    _clear_user_files_end_bar(msg.chat.id, uid, keep_msg_id=msg.message_id)

    price, is_offer, rem_h = get_effective_plan_price(uid, pid, plan)
    days = int(plan.get("days") or 0)
    validity = "LIFETIME" if days <= 0 else f"{days} DAYS"
    expanded = expand_plan_targets(pid, plans)
    vid_count = get_plan_video_count(pid, plan, plans, expanded)

    lines = [
        f"<b>📦 {html.escape((plan.get('name') or pid).upper())}</b>",
        f"<b>💰 PRICE: ₹{html.escape(str(price))}</b>" + (f" <s>₹{html.escape(str(plan.get('price')))}</s> <b>(OFFER: {rem_h}H)</b>" if is_offer else ""),
        f"<b>⏳ VALIDITY: {validity}</b>",
    ]
    if plan.get("show_videos_count", True):
        lines.append(f"<b>🎬 VIDEOS: {vid_count}</b>")
    if plan.get("show_folders_count", True):
        lines.append(f"<b>📂 FOLDERS: {len(expanded['folders'])}</b>")
    if pid == BUNDLE_ID or plan.get("is_bundle"):
        inc = [plans.get(x, {}).get("name", x).upper() for x in (plan.get("included_plans") or [])]
        lines.append("<b>🧩 INCLUDED:</b> " + (", ".join(f"<b>{html.escape(x)}</b>" for x in inc) or "<b>NONE</b>"))

    demos = get_own_plan_demos(pid, plans)
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(telebot.types.InlineKeyboardButton(f"💳 BUY {(plan.get('name') or pid).upper()} ₹{price}", callback_data=f"buy_plan_{pid}"))
    if demos:
        kb.add(telebot.types.InlineKeyboardButton("👁️ WATCH DEMO", callback_data=f"vip_next_{pid}_0"))
    kb.add(telebot.types.InlineKeyboardButton("📦 ALL PLANS & BUNDLES", callback_data="plans_menu"))
    kb.add(telebot.types.InlineKeyboardButton("📂 FOLDER PASSES", callback_data="folder_pass_menu"))
    kb.row(telebot.types.InlineKeyboardButton("🏠 BACK TO MENU", callback_data="go_home"))

    _edit_or_replace_menu(msg.chat.id, msg.message_id, "\n".join(lines), kb, getattr(msg, "content_type", None), msg=msg)


@bot.callback_query_handler(func=lambda c: c.data.startswith("buy_plan_"))
def buy_plan_cb(call):
    safe_answer_cb(call)
    pid = call.data.replace("buy_plan_", "", 1)
    send_plan_card_with_qr(
        chat_id=call.message.chat.id,
        uid=call.from_user.id,
        pid=pid,
        old_message_id=call.message.message_id,
        old_msg=call.message,
    )


@bot.callback_query_handler(func=lambda c: c.data == "paid_main")
def paid_main_cb(call):
    safe_answer_cb(call)
    pid = user_pending_folder.get(call.from_user.id, "ONLINE_VIP_PLAN")
    bot.send_message(call.message.chat.id, f"<b>📸 {html.escape(pid)} KA PAYMENT SCREENSHOT BHEJEIN.</b>", parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data.startswith("paid_plan_"))
def paid_plan_cb(call):
    safe_answer_cb(call)
    pid = call.data.replace("paid_plan_", "", 1)
    user_pending_folder[call.from_user.id] = pid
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
        status = "✅" if has_any_folder_access(uid, f) else f"🔒 ₹{price}"
        kb.add(
            telebot.types.InlineKeyboardButton(
                f"📂 {f.upper()} ({vid_count} VID) • {status}",
                callback_data=f"quick_open_{f}",
            )
        )

    kb.add(telebot.types.InlineKeyboardButton("📦 ALL PLANS & BUNDLES", callback_data="plans_menu"))
    kb.row(telebot.types.InlineKeyboardButton("🏠 BACK TO MENU", callback_data="go_home"))

    text = "<b>📁 FOLDER PASSES</b>\n<b>Apna folder chunein:</b>"
    _edit_or_replace_menu(msg.chat.id, msg.message_id, text, kb, getattr(msg, "content_type", None), msg=msg)


# ================= ADMIN INLINE CALLBACKS =================
def _approve_user_plan(uid, pid):
    remove_pending(uid)
    set_config(f"pending_active_{uid}", "0")
    exp = grant_plan_access(uid, pid)

    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(telebot.types.InlineKeyboardButton("📥 OPEN MY FILES", callback_data="quick_download"))
    try:
        bot.send_message(
            uid,
            f"<b>🎊 {html.escape(pid)} APPROVED!</b>\n<b>⏳ EXPIRY: {format_expiry_text(exp)}</b>\n<b>Neeche button se apni files open karein:</b>",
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
    try:
        text, kb = _build_admin_panel_menu()
    except Exception as e:
        print("ADM_PANEL_HOME_ERR:", repr(e))
        text = f"<b>🛠 ADMIN PANEL (SAFE MODE)</b>\n<code>{html.escape(str(e))}</code>"
        kb = _build_admin_panel_fallback_kb()
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data == "adm_panel_requests")
def adm_panel_requests_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    safe_answer_cb(call)
    pending = get_pending() or []
    if not pending:
        kb = telebot.types.InlineKeyboardMarkup()
        kb.add(telebot.types.InlineKeyboardButton("🛠 BACK TO PANEL", callback_data="adm_panel_home"))
        _edit_or_replace_menu(
            call.message.chat.id,
            call.message.message_id,
            "<b>❌ NO PENDING REQUESTS</b>",
            kb,
            getattr(call.message, "content_type", None),
            msg=call.message,
        )
        return
    for d in pending:
        uid = d["user_id"]
        pid = get_config(f"pending_type_{uid}") or "ONLINE_VIP_PLAN"
        price, _, _ = get_effective_plan_price(uid, pid)
        bot.send_photo(
            call.message.chat.id,
            d["file_id"],
            caption=(
                f"<b>📩 USER:</b> <code>{uid}</code> • <code>{html.escape(pid)}</code> • ₹{price}\n"
                f"<b>APPROVE:</b> <code>/approve {uid} {html.escape(pid)}</code>\n"
                f"<b>REJECT:</b> <code>/reject {uid}</code>\n"
                f"<b>REVOKE:</b> <code>/revoke {uid} {html.escape(pid)}</code>"
            ),
            reply_markup=_build_admin_payment_kb(uid, pid),
            parse_mode="HTML",
        )


@bot.callback_query_handler(func=lambda c: c.data == "adm_panel_plans")
def adm_panel_plans_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    plans = load_plans()
    lines = ["<b>📦 ALL PLAN IDS & DEMOS</b>"]
    for pid, p in plans.items():
        vids = len(p.get("videos") or [])
        demos = len(get_own_plan_demos(pid, plans))
        lines.append(
            f"• <code>{html.escape(pid)}</code> — <b>{html.escape(str(p.get('name') or pid))}</b> "
            f"(₹{html.escape(str(p.get('price') or '0'))}, {int(p.get('days') or 0)}d, {vids} vids, {demos} demos)"
        )
    kb = telebot.types.InlineKeyboardMarkup()
    kb.add(telebot.types.InlineKeyboardButton("🛠 BACK TO PANEL", callback_data="adm_panel_home"))
    safe_answer_cb(call)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, "\n".join(lines), kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data == "adm_panel_folders")
def adm_panel_folders_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    data = get_cached_folders()
    lines = ["<b>📂 FOLDERS</b>"]
    for f in data:
        lines.append(f"• <code>{html.escape(f)}</code> ({len(get_cached_folder_videos(f))} vids) • ₹{get_config(f'folder_price_{f}') or '49'}")
    kb = telebot.types.InlineKeyboardMarkup()
    kb.add(telebot.types.InlineKeyboardButton("🛠 BACK TO PANEL", callback_data="adm_panel_home"))
    safe_answer_cb(call)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, "\n".join(lines), kb, getattr(call.message, "content_type", None), msg=call.message)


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
    if not uid_s.isdigit():
        safe_answer_cb(call, "Invalid user", alert=True)
        return
    uid = int(uid_s)
    exp = _approve_user_plan(uid, pid)
    safe_answer_cb(call, f"Approved {uid}")
    kb_rev = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb_rev.add(telebot.types.InlineKeyboardButton("🚫 REVOKE", callback_data=f"adm_rev_{uid}_{pid}"))
    try:
        bot.edit_message_caption(
            f"<b>✅ APPROVED {uid} ({html.escape(pid)})</b>\n<b>⏳ EXPIRY: {format_expiry_text(exp)}</b>",
            call.message.chat.id,
            call.message.message_id,
            reply_markup=kb_rev,
            parse_mode="HTML",
        )
    except Exception:
        pass


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_rej_"))
def adm_reject_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    payload = call.data.replace("adm_rej_", "", 1)
    if "_" in payload:
        uid_s, pid = payload.split("_", 1)
    else:
        uid_s, pid = payload.strip(), (get_config(f"pending_type_{payload.strip()}") or "ONLINE_VIP_PLAN")
    if not uid_s.isdigit():
        safe_answer_cb(call, "Invalid user", alert=True)
        return
    uid = int(uid_s)
    _reject_user_request(uid)
    safe_answer_cb(call, f"Rejected {uid}")

    kb_fix = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb_fix.add(
        telebot.types.InlineKeyboardButton("🔄 RE-UPDATE / APPROVE", callback_data=f"adm_app_{uid}_{pid}"),
        telebot.types.InlineKeyboardButton("✏️ UPDATE PLAN", callback_data=f"adm_edit_{uid}"),
        telebot.types.InlineKeyboardButton("🚫 REVOKE", callback_data=f"adm_rev_{uid}_{pid}"),
    )
    try:
        bot.edit_message_caption(
            f"<b>❌ REJECTED {uid}</b>\n<b>Plan:</b> <code>{html.escape(pid)}</code>",
            call.message.chat.id,
            call.message.message_id,
            reply_markup=kb_fix,
            parse_mode="HTML",
        )
    except Exception:
        pass


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_edit_"))
def adm_edit_plan_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    uid_s = call.data.replace("adm_edit_", "", 1).strip()
    if not uid_s.isdigit():
        safe_answer_cb(call, "Invalid user", alert=True)
        return
    uid = int(uid_s)
    admin_states[call.from_user.id] = {"mode": "edit_user_plan", "target_uid": uid}
    safe_answer_cb(call, "Plan ID bhejein")
    bot.send_message(
        call.message.chat.id,
        f"<b>✏️ User <code>{uid}</code> ke liye naya PLAN_ID bhejein</b> (jaise <code>ONLINE_VIP_PLAN</code> ya <code>ALL_ACCESS_BUNDLE</code>):",
        parse_mode="HTML",
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_rev_"))
def adm_revoke_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    payload = call.data.replace("adm_rev_", "", 1)
    uid_s, pid = payload.split("_", 1)
    if not uid_s.isdigit():
        safe_answer_cb(call, "Invalid user", alert=True)
        return
    uid = int(uid_s)
    revoke_plan_access(uid, pid)
    safe_answer_cb(call, f"Revoked {uid}")
    try:
        bot.send_message(uid, f"<b>⚠️ ACCESS REVOKED: {html.escape(pid)}</b>", parse_mode="HTML")
    except Exception:
        pass
    try:
        bot.edit_message_caption(
            f"<b>🚫 REVOKED {html.escape(pid)} FOR {uid}</b>",
            call.message.chat.id,
            call.message.message_id,
            parse_mode="HTML",
        )
    except Exception:
        pass


@bot.callback_query_handler(func=lambda c: c.data == "adm_find_user_btn")
def adm_find_user_btn_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    admin_states[call.from_user.id] = {"mode": "find_user_query"}
    safe_answer_cb(call, "User ID ya @username bhejein")
    bot.send_message(
        call.message.chat.id,
        "<b>🔍 Jis user ko find karna hai uska USER ID ya @username bhejein:</b>",
        parse_mode="HTML",
    )


@bot.callback_query_handler(func=lambda c: c.data == "adm_plan_stats_btn")
def adm_plan_stats_btn_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    text, kb = _build_plan_stats_view()
    safe_answer_cb(call)
    _edit_or_replace_menu(
        call.message.chat.id,
        call.message.message_id,
        text,
        kb,
        getattr(call.message, "content_type", None),
        msg=call.message,
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_plan_users_"))
def adm_plan_users_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    raw = call.data.replace("adm_plan_users_", "", 1)
    pid, page_s = raw.rsplit("_", 1)
    page = int(page_s) if page_s.isdigit() else 0
    text, kb = _build_plan_users_page(pid=pid, page=page)
    safe_answer_cb(call)
    _edit_or_replace_menu(
        call.message.chat.id,
        call.message.message_id,
        text,
        kb,
        getattr(call.message, "content_type", None),
        msg=call.message,
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_ud_"))
def adm_user_detail_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    uid_s = call.data.replace("adm_ud_", "", 1).strip()
    if not uid_s.isdigit():
        safe_answer_cb(call, "Invalid user", alert=True)
        return
    text, kb = _build_user_detail_card(int(uid_s))
    safe_answer_cb(call)
    _edit_or_replace_menu(
        call.message.chat.id,
        call.message.message_id,
        text,
        kb,
        getattr(call.message, "content_type", None),
        msg=call.message,
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_users_"))
def adm_users_page_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    raw = call.data.replace("adm_users_", "", 1)
    force_reload = False
    if raw.startswith("rf_"):
        force_reload = True
        raw = raw[3:]
    parts = raw.rsplit("_", 1)
    cat = parts[0] if len(parts) == 2 else "all"
    page = int(parts[1]) if len(parts) == 2 and parts[1].isdigit() else 0
    text, kb = _build_users_page(cat=cat, page=page, force_reload=force_reload)
    safe_answer_cb(call, "Refreshed" if force_reload else None)
    _edit_or_replace_menu(
        call.message.chat.id,
        call.message.message_id,
        text,
        kb,
        getattr(call.message, "content_type", None),
        msg=call.message,
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_goto_"))
def adm_goto_cb(call):
    if not is_admin(call.from_user.id):
        safe_answer_cb(call, "Admin only", alert=True)
        return
    cat = call.data.replace("adm_goto_", "", 1).strip() or "all"
    admin_states[call.from_user.id] = {"mode": "users_goto_page", "cat": cat}
    safe_answer_cb(call, "Page number bhejein")
    bot.send_message(
        call.message.chat.id,
        f"<b>🔢 <code>{html.escape(cat.upper())}</code> ke liye page number bhejein (jaise <code>4</code>):</b>",
        parse_mode="HTML",
    )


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


# ================= ADMIN PANEL (BUTTONS + COMMANDS) =================
@bot.message_handler(commands=["admin"])
def admin_panel(msg):
    uid = msg.from_user.id
    if not is_admin(uid):
        return
    try:
        text, kb = _build_admin_panel_menu()
        bot.send_message(msg.chat.id, text, reply_markup=kb, parse_mode="HTML")
    except Exception as e:
        print("ADMIN_PANEL_ERROR:", repr(e))
        traceback.print_exc()
        bot.send_message(
            msg.chat.id,
            f"<b>🛠 ADMIN PANEL (SAFE MODE)</b>\n<code>{html.escape(str(e))}</code>",
            reply_markup=_build_admin_panel_fallback_kb(),
            parse_mode="HTML",
        )


@bot.message_handler(commands=["plans", "planids"])
def plans_list_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    plans = load_plans()
    lines = ["<b>📦 ALL PLAN IDS & DEMOS</b>"]
    for pid, p in plans.items():
        vids = len(p.get("videos") or [])
        demos = len(get_own_plan_demos(pid, plans))
        lines.append(
            f"• <code>{html.escape(pid)}</code> — <b>{html.escape(str(p.get('name') or pid))}</b> "
            f"(₹{html.escape(str(p.get('price') or '0'))}, {int(p.get('days') or 0)}d, {vids} vids, {demos} demos)"
        )
    bot.send_message(msg.chat.id, "\n".join(lines), parse_mode="HTML")


@bot.message_handler(commands=["planstats"])
def planstats_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    text, kb = _build_plan_stats_view()
    bot.send_message(msg.chat.id, text, reply_markup=kb, parse_mode="HTML")


@bot.message_handler(commands=["planvideos"])
def planvideos_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split()
    if len(parts) < 2:
        bot.reply_to(msg, "<b>USAGE:</b> <code>/planvideos PLAN_ID</code>", parse_mode="HTML")
        return
    pid = parts[1].strip()
    plans = load_plans()
    p = plans.get(pid)
    if not p:
        bot.reply_to(msg, "<b>PLAN NOT FOUND.</b>", parse_mode="HTML")
        return
    vids = list(p.get("videos") or [])
    if not vids:
        bot.reply_to(msg, f"<b>{html.escape(pid)} me koi video nahi hai.</b>", parse_mode="HTML")
        return
    lines = [f"<b>🎬 {html.escape(pid)} VIDEOS ({len(vids)})</b>"]
    for i, fid in enumerate(vids[:30]):
        lines.append(f"<code>{i}</code> — <code>{html.escape(str(fid)[-10:])}</code>")
    if len(vids) > 30:
        lines.append(f"<i>...aur {len(vids) - 30} videos</i>")
    lines.append(f"\nDelete: <code>/removeplanvideo {html.escape(pid)} INDEX|LAST|ALL</code>")
    bot.send_message(msg.chat.id, "\n".join(lines), parse_mode="HTML")


@bot.message_handler(commands=["foldervideos"])
def foldervideos_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split(maxsplit=1)
    folder = parts[1].strip() if len(parts) > 1 else current_folder.get(msg.from_user.id, "")
    if not folder:
        bot.reply_to(msg, "<b>USAGE:</b> <code>/foldervideos FOLDER_NAME</code>", parse_mode="HTML")
        return
    vids = get_cached_folder_videos(folder)
    if not vids:
        bot.reply_to(msg, f"<b>{html.escape(folder)} me koi video nahi hai.</b>", parse_mode="HTML")
        return
    lines = [f"<b>📂 {html.escape(folder)} VIDEOS ({len(vids)})</b>"]
    for i, v in enumerate(vids[:30]):
        fid = v.get("file_id") if isinstance(v, dict) else v
        lines.append(f"<code>{i}</code> — <code>{html.escape(str(fid)[-10:])}</code>")
    lines.append(f"\nDelete: <code>/delvideo INDEX|LAST|ALL {html.escape(folder)}</code>")
    bot.send_message(msg.chat.id, "\n".join(lines), parse_mode="HTML")


@bot.message_handler(commands=["demos"])
def demos_list_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split()
    if len(parts) < 2:
        bot.reply_to(msg, "<b>USAGE:</b> <code>/demos PLAN_ID</code>", parse_mode="HTML")
        return
    pid = parts[1].strip()
    plans = load_plans()
    demos = get_own_plan_demos(pid, plans)
    if not demos:
        bot.reply_to(msg, f"<b>{html.escape(pid)} me koi demo nahi hai.</b>", parse_mode="HTML")
        return
    lines = [f"<b>🎬 {html.escape(pid)} DEMOS ({len(demos)})</b>"]
    for i, d in enumerate(demos):
        cap = (d.get("text") or "No caption").strip()
        lines.append(f"<code>{i}</code> [{html.escape(str(d.get('type') or 'media'))}] — {html.escape(cap[:40])}")
    lines.append(f"\nDelete: <code>/deldemo {html.escape(pid)} INDEX|LAST|ALL</code>")
    bot.send_message(msg.chat.id, "\n".join(lines), parse_mode="HTML")


@bot.message_handler(commands=["deldemo"])
def deldemo_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split()
    if len(parts) < 3:
        bot.reply_to(msg, "<b>USAGE:</b> <code>/deldemo PLAN_ID INDEX|LAST|ALL</code>", parse_mode="HTML")
        return
    pid, target = parts[1].strip(), parts[2].strip().lower()
    plans = load_plans()
    p = plans.get(pid)
    if not p:
        bot.reply_to(msg, "<b>PLAN NOT FOUND.</b>", parse_mode="HTML")
        return
    demos = list(p.get("demos") or [])
    if not demos:
        bot.reply_to(msg, "<b>IS PLAN ME KOI DEMO NAHI HAI.</b>", parse_mode="HTML")
        return
    if target == "all":
        demos = []
    elif target == "last":
        demos.pop()
    elif target.isdigit():
        idx = int(target)
        if 0 <= idx < len(demos):
            demos.pop(idx)
        else:
            bot.reply_to(msg, f"<b>INVALID INDEX (0-{len(demos) - 1}).</b>", parse_mode="HTML")
            return
    else:
        bot.reply_to(msg, "<b>INDEX, LAST YA ALL LIKHEIN.</b>", parse_mode="HTML")
        return
    p["demos"] = demos
    p["demo"] = demos[-1] if demos else {"file_id": None, "type": None, "text": ""}
    save_plans(plans)
    bot.reply_to(msg, f"<b>✅ UPDATED {html.escape(pid)} DEMOS: {len(demos)}</b>", parse_mode="HTML")


@bot.message_handler(commands=["syncplanvideos"])
def syncplanvideos_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    seed_existing_videos_and_folders_into_plans()
    cnt = len(load_plans().get("ONLINE_VIP_PLAN", {}).get("videos") or [])
    bot.reply_to(msg, f"<b>✅ SYNCED! Main VIP Videos: {cnt}</b>", parse_mode="HTML")


@bot.message_handler(commands=["removeplanvideo"])
def removeplanvideo_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split()
    if len(parts) < 3:
        bot.reply_to(msg, "<b>USAGE:</b> <code>/removeplanvideo PLAN_ID INDEX|LAST|ALL</code>", parse_mode="HTML")
        return
    pid, target = parts[1].strip(), parts[2].strip().lower()
    plans = load_plans()
    p = plans.get(pid)
    if not p:
        bot.reply_to(msg, "<b>PLAN NOT FOUND.</b>", parse_mode="HTML")
        return
    vids = list(p.get("videos") or [])
    if not vids:
        bot.reply_to(msg, "<b>IS PLAN ME KOI VIDEO NAHI HAI.</b>", parse_mode="HTML")
        return
    if target == "all":
        vids = []
    elif target == "last":
        vids.pop()
    elif target.isdigit():
        idx = int(target)
        if 0 <= idx < len(vids):
            vids.pop(idx)
        else:
            bot.reply_to(msg, f"<b>INVALID INDEX (0-{len(vids)-1}).</b>", parse_mode="HTML")
            return
    else:
        bot.reply_to(msg, "<b>INDEX, LAST YA ALL LIKHEIN.</b>", parse_mode="HTML")
        return
    p["videos"] = vids
    save_plans(plans)
    bot.reply_to(msg, f"<b>✅ UPDATED {html.escape(pid)} VIDEOS: {len(vids)}</b>", parse_mode="HTML")


@bot.message_handler(commands=["addplanfolder"])
def addplanfolder_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split(maxsplit=2)
    if len(parts) < 3:
        bot.reply_to(msg, "<b>USAGE:</b> <code>/addplanfolder PLAN_ID FOLDER_NAME</code>", parse_mode="HTML")
        return
    pid, fname = parts[1].strip(), parts[2].strip()
    plans = load_plans()
    p = plans.setdefault(pid, {"videos": [], "demos": [], "folders": [], "days": 0, "configured": True, "enabled": True})
    folders = list(p.get("folders") or [])
    if fname not in folders:
        folders.append(fname)
    p["folders"] = folders
    save_plans(plans)
    bot.reply_to(msg, f"<b>✅ {html.escape(pid)} FOLDERS: {len(folders)}</b>", parse_mode="HTML")


@bot.message_handler(commands=["removeplanfolder"])
def removeplanfolder_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split(maxsplit=2)
    if len(parts) < 3:
        bot.reply_to(msg, "<b>USAGE:</b> <code>/removeplanfolder PLAN_ID FOLDER_NAME|ALL</code>", parse_mode="HTML")
        return
    pid, fname = parts[1].strip(), parts[2].strip()
    plans = load_plans()
    p = plans.get(pid)
    if not p:
        bot.reply_to(msg, "<b>PLAN NOT FOUND.</b>", parse_mode="HTML")
        return
    if fname.lower() == "all":
        p["folders"] = []
    else:
        p["folders"] = [f for f in (p.get("folders") or []) if f != fname]
    save_plans(plans)
    bot.reply_to(msg, f"<b>✅ {html.escape(pid)} FOLDERS: {len(p['folders'])}</b>", parse_mode="HTML")


@bot.message_handler(commands=["setchannelfolder"])
def set_channel_folder(msg):
    global channel_folder
    if is_admin(msg.from_user.id):
        channel_folder = msg.text.replace("/setchannelfolder", "", 1).strip() or "DEFAULT"
        bot.reply_to(msg, f"<b>✅ CHANNEL FOLDER: {html.escape(channel_folder)}</b>", parse_mode="HTML")


@bot.message_handler(commands=["setstart"])
def setstart_cmd(msg):
    if is_admin(msg.from_user.id):
        set_config("start_text", msg.text.replace("/setstart", "", 1).strip())
        bot.reply_to(msg, "<b>✅ START TEXT UPDATED</b>", parse_mode="HTML")


@bot.message_handler(commands=["setplanstext"])
def setplanstext_cmd(msg):
    if is_admin(msg.from_user.id):
        txt = msg.text.replace("/setplanstext", "", 1).strip()
        set_config("plans_header_text", txt)
        bot.reply_to(msg, "<b>✅ PLANS MENU TEXT UPDATED</b>", parse_mode="HTML")


@bot.message_handler(commands=["setplanname"])
def setplanname_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split(maxsplit=2)
    if len(parts) < 3:
        bot.reply_to(msg, "<b>USAGE:</b> <code>/setplanname PLAN_ID NEW_NAME</code>", parse_mode="HTML")
        return
    pid, new_name = parts[1].strip(), parts[2].strip()
    plans = load_plans()
    p = plans.setdefault(pid, {"videos": [], "demos": [], "folders": [], "days": 0, "configured": True, "enabled": True})
    p["name"] = new_name
    save_plans(plans)
    if pid == "ONLINE_VIP_PLAN":
        set_config("vip_plan_name", new_name)
    bot.reply_to(msg, f"<b>✅ {html.escape(pid)} NAME: {html.escape(new_name)}</b>", parse_mode="HTML")


@bot.message_handler(commands=["setvideocount"])
def setvideocount_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split()
    if len(parts) < 3:
        bot.reply_to(msg, "<b>USAGE:</b> <code>/setvideocount PLAN_ID NUMBER|AUTO</code>", parse_mode="HTML")
        return
    pid, raw_cnt = parts[1].strip(), parts[2].strip().lower()
    plans = load_plans()
    p = plans.setdefault(pid, {"videos": [], "demos": [], "folders": [], "days": 0, "configured": True, "enabled": True})
    if raw_cnt == "auto":
        p["display_video_count"] = None
    elif raw_cnt.isdigit():
        p["display_video_count"] = int(raw_cnt)
    else:
        bot.reply_to(msg, "<b>NUMBER YA AUTO LIKHEIN.</b>", parse_mode="HTML")
        return
    save_plans(plans)
    bot.reply_to(msg, f"<b>✅ {html.escape(pid)} VIDEO COUNT: {html.escape(raw_cnt.upper())}</b>", parse_mode="HTML")


@bot.message_handler(commands=["setprice"])
def setprice_cmd(msg):
    if is_admin(msg.from_user.id):
        val = msg.text.replace("/setprice", "", 1).strip()
        if val:
            set_config("price", val)
            plans = load_plans()
            plans.setdefault("ONLINE_VIP_PLAN", {})["price"] = val
            plans["ONLINE_VIP_PLAN"]["configured"] = True
            save_plans(plans)
            set_config("vip_configured", "1")
            bot.reply_to(msg, f"<b>✅ MAIN VIP PRICE: ₹{html.escape(val)}</b>", parse_mode="HTML")


@bot.message_handler(commands=["setupi"])
def setupi_cmd(msg):
    if is_admin(msg.from_user.id):
        val = msg.text.replace("/setupi", "", 1).strip()
        if val:
            set_config("upi_id", val)
            bot.reply_to(msg, f"<b>✅ UPI: {html.escape(val)}</b>", parse_mode="HTML")


@bot.message_handler(commands=["setfolderprice"])
def setfolderprice_cmd(msg):
    if is_admin(msg.from_user.id):
        parts = msg.text.split(" ", 2)
        if len(parts) >= 3:
            set_config(f"folder_price_{parts[1].strip()}", parts[2].strip())
            bot.reply_to(msg, "<b>✅ FOLDER PRICE UPDATED</b>", parse_mode="HTML")


@bot.message_handler(commands=["setpasstext"])
def setpasstext_cmd(msg):
    if is_admin(msg.from_user.id):
        set_config("pass_text", msg.text.replace("/setpasstext", "", 1).strip())
        bot.reply_to(msg, "<b>✅ PASS TEXT UPDATED</b>", parse_mode="HTML")


@bot.message_handler(commands=["setimage"])
def setimage_cmd(msg):
    if is_admin(msg.from_user.id):
        admin_states[msg.from_user.id] = {"mode": "set_start_image"}
        bot.reply_to(msg, "<b>📸 START BANNER PHOTO BHEJEIN</b>", parse_mode="HTML")


@bot.message_handler(commands=["setdemo"])
def setdemo_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split(maxsplit=1)
    if len(parts) < 2:
        bot.reply_to(msg, "<b>USAGE:</b> <code>/setdemo PLAN_ID</code>", parse_mode="HTML")
        return
    pid = parts[1].strip()
    admin_states[msg.from_user.id] = {"mode": "set_plan_demo", "plan_id": pid}
    bot.reply_to(msg, f"<b>🎬 {html.escape(pid)} KE LIYE VIDEO/PHOTO + CAPTION BHEJEIN</b>", parse_mode="HTML")


@bot.message_handler(commands=["addplanvideo"])
def addplanvideo_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split(maxsplit=1)
    if len(parts) < 2:
        bot.reply_to(msg, "<b>USAGE:</b> <code>/addplanvideo PLAN_ID</code>", parse_mode="HTML")
        return
    pid = parts[1].strip()
    admin_states[msg.from_user.id] = {"mode": "add_plan_video", "plan_id": pid}
    bot.reply_to(msg, f"<b>📥 {html.escape(pid)} ME ADD KARNE KE LIYE VIDEOS BHEJEIN</b>", parse_mode="HTML")


@bot.message_handler(commands=["broadcast"])
def broadcast_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    txt = msg.text.replace("/broadcast", "", 1).strip()
    users = get_cached_users()
    sent = 0
    for u in users:
        try:
            bot.send_message(u, f"<b>{html.escape(txt)}</b>", parse_mode="HTML")
            sent += 1
            time.sleep(0.03)
        except Exception:
            pass
    bot.reply_to(msg, f"<b>✅ SENT TO {sent} USERS</b>", parse_mode="HTML")


@bot.message_handler(commands=["stats"])
def stats_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    rows = _build_admin_users_snapshot()
    folders = get_cached_folders()
    counts = {"vip": 0, "folder": 0, "both": 0, "none": 0}
    for _, c, _, _ in rows:
        counts[c] += 1
    bot.send_message(
        msg.chat.id,
        f"<b>📊 STATS</b>\nTotal: {len(rows)} | VIP: {counts['vip']} | Pass: {counts['folder']} | Both: {counts['both']} | None: {counts['none']} | Folders: {len(folders)}",
        parse_mode="HTML",
    )


@bot.message_handler(commands=["setfolder"])
def setfolder_cmd(msg):
    if is_admin(msg.from_user.id):
        name = msg.text.replace("/setfolder", "", 1).strip()
        if name:
            current_folder[msg.from_user.id] = name
            bot.reply_to(msg, f"<b>📂 ACTIVE FOLDER: {html.escape(name)}</b>", parse_mode="HTML")


@bot.message_handler(commands=["folders"])
def folders_cmd(msg):
    data = get_cached_folders()
    lines = ["<b>📂 FOLDERS</b>"]
    for f in data:
        lines.append(f"• <code>{html.escape(f)}</code> ({len(get_cached_folder_videos(f))} vids) • ₹{get_config(f'folder_price_{f}') or '49'}")
    bot.send_message(msg.chat.id, "\n".join(lines), parse_mode="HTML")


@bot.message_handler(commands=["delfolder"])
def delfolder_cmd(msg):
    if is_admin(msg.from_user.id):
        folder_name = msg.text.replace("/delfolder", "", 1).strip()
        delete_folder(folder_name)
        invalidate_plans_cache()
        invalidate_folder_videos_cache(folder_name)
        get_cached_folders(force_reload=True)
        bot.reply_to(msg, "<b>🗑 FOLDER DELETED</b>", parse_mode="HTML")


@bot.message_handler(commands=["delvideo"])
def delvideo_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split()
    if len(parts) < 2:
        bot.reply_to(
            msg,
            "<b>USAGE:</b> <code>/delvideo INDEX|LAST|ALL [FOLDER_NAME]</code>",
            parse_mode="HTML",
        )
        return

    target = parts[1].strip().lower()
    folder_name = " ".join(parts[2:]).strip() if len(parts) > 2 else current_folder.get(msg.from_user.id, "")
    if not folder_name:
        bot.reply_to(msg, "<b>❌ Pehle <code>/setfolder NAME</code> karein ya folder naam saath dein.</b>", parse_mode="HTML")
        return

    resolved_folder = _resolve_folder_name(folder_name)
    vids = get_cached_folder_videos(resolved_folder, force_reload=True)
    if not vids:
        bot.reply_to(msg, f"<b>❌ {html.escape(resolved_folder)} me koi video nahi hai.</b>", parse_mode="HTML")
        return

    removed_file_ids = []
    if target == "all":
        for v in vids:
            fid = v.get("file_id") if isinstance(v, dict) else v
            if fid:
                removed_file_ids.append(fid)
        for idx in range(len(vids) - 1, -1, -1):
            delete_video(resolved_folder, idx)
    elif target == "last":
        idx = len(vids) - 1
        last_v = vids[idx]
        fid = last_v.get("file_id") if isinstance(last_v, dict) else last_v
        if fid:
            removed_file_ids.append(fid)
        delete_video(resolved_folder, idx)
    elif target.isdigit():
        idx = int(target)
        if not (0 <= idx < len(vids)):
            bot.reply_to(msg, f"<b>❌ INVALID INDEX (0-{len(vids) - 1}).</b>", parse_mode="HTML")
            return
        v = vids[idx]
        fid = v.get("file_id") if isinstance(v, dict) else v
        if fid:
            removed_file_ids.append(fid)
        delete_video(resolved_folder, idx)
    else:
        bot.reply_to(msg, "<b>❌ INDEX, LAST ya ALL likhein.</b>", parse_mode="HTML")
        return

    if removed_file_ids:
        plans = load_plans()
        vip = plans.get("ONLINE_VIP_PLAN")
        if isinstance(vip, dict) and isinstance(vip.get("videos"), list):
            remove_set = set(removed_file_ids)
            vip["videos"] = [fid for fid in vip["videos"] if fid not in remove_set]
            save_plans(plans)

    invalidate_folder_videos_cache(resolved_folder)
    invalidate_plans_cache()
    remaining = len(get_cached_folder_videos(resolved_folder, force_reload=True))
    bot.reply_to(
        msg,
        f"<b>🗑 DELETED ({html.escape(target.upper())}) from <code>{html.escape(resolved_folder)}</code>. Remaining: {remaining}</b>",
        parse_mode="HTML",
    )


@bot.message_handler(commands=["setvideotext"])
def set_videotext_cmd(msg):
    if is_admin(msg.from_user.id):
        txt = msg.text.replace("/setvideotext", "", 1).strip()
        set_config("video_caption", txt)
        bot.reply_to(msg, f"<b>✅ SAVED:</b> {format_bold_caption(txt)}", parse_mode="HTML")


@bot.message_handler(commands=["addplan"])
def addplan_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = [x.strip() for x in msg.text.replace("/addplan", "", 1).split("|")]
    if len(parts) < 4 or not parts[3].isdigit():
        bot.reply_to(msg, "Usage: <code>/addplan ID|Name|Price|Days|UPI</code>", parse_mode="HTML")
        return
    pid, name, price, days = parts[0], parts[1], parts[2], int(parts[3])
    upi = parts[4] if len(parts) > 4 else (get_config("upi_id") or "")
    plans = load_plans()
    p = plans.get(pid, {"videos": [], "demos": [], "folders": [], "demo": {"file_id": None, "type": None, "text": ""}})
    p.update({"name": name, "price": price, "days": days, "upi_id": upi, "configured": True, "enabled": True})
    plans[pid] = p
    save_plans(plans)
    bot.reply_to(msg, f"<b>✅ PLAN SAVED: {html.escape(name.upper())}</b>", parse_mode="HTML")


@bot.message_handler(commands=["setexpiry"])
def setexpiry_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split()
    if len(parts) >= 3 and parts[2].isdigit():
        plans = load_plans()
        plans.setdefault(parts[1], {})["days"] = int(parts[2])
        save_plans(plans)
        bot.reply_to(msg, "<b>✅ EXPIRY UPDATED</b>", parse_mode="HTML")


@bot.message_handler(commands=["setrenew"])
def setrenew_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split()
    if len(parts) >= 4 and parts[3].isdigit():
        plans = load_plans()
        p = plans.setdefault(parts[1], {})
        p["renew_price"] = parts[2]
        p["renew_window_days"] = int(parts[3])
        save_plans(plans)
        bot.reply_to(msg, "<b>✅ RENEWAL OFFER UPDATED</b>", parse_mode="HTML")


@bot.message_handler(commands=["setdemoexpiry"])
def setdemoexpiry_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split()
    if len(parts) >= 3:
        sec = parse_duration_to_seconds(parts[2])
        if sec:
            plans = load_plans()
            plans.setdefault(parts[1], {})["demo_delete_seconds"] = sec
            save_plans(plans)
            bot.reply_to(msg, f"<b>✅ {html.escape(parts[1])} DEMO EXPIRY: {sec}S</b>", parse_mode="HTML")
    elif len(parts) == 2:
        sec = parse_duration_to_seconds(parts[1])
        if sec:
            set_config("demo_delete_seconds", str(sec))
            bot.reply_to(msg, f"<b>✅ GLOBAL DEMO EXPIRY: {sec}S</b>", parse_mode="HTML")


@bot.message_handler(commands=["toggleplanmeta"])
def toggleplanmeta_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split()
    if len(parts) >= 3 and parts[2].lower() in {"videos", "folders"}:
        key = "show_videos_count" if parts[2].lower() == "videos" else "show_folders_count"
        plans = load_plans()
        p = plans.setdefault(parts[1], {})
        p[key] = not bool(p.get(key, True))
        save_plans(plans)
        bot.reply_to(msg, f"<b>✅ {key.upper()}: {'ON' if p[key] else 'OFF'}</b>", parse_mode="HTML")


@bot.message_handler(commands=["users"])
def users_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    try:
        bot.send_chat_action(msg.chat.id, "typing")
    except Exception:
        pass
    parts = msg.text.strip().split()
    cat = parts[1].lower() if len(parts) > 1 else "all"
    page = (int(parts[2]) - 1) if len(parts) > 2 and parts[2].isdigit() and int(parts[2]) > 0 else 0
    text, kb = _build_users_page(cat=cat, page=page, force_reload=False)
    bot.send_message(msg.chat.id, text, reply_markup=kb, parse_mode="HTML")


@bot.message_handler(commands=["finduser"])
def finduser_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split(maxsplit=1)
    if len(parts) < 2:
        bot.reply_to(msg, "<b>USAGE:</b> <code>/finduser USER_ID_OR_@USERNAME</code>", parse_mode="HTML")
        return
    uid = _resolve_user_id_query(parts[1])
    if not uid:
        bot.reply_to(msg, "<b>❌ USER NOT FOUND.</b>", parse_mode="HTML")
        return
    text, kb = _build_user_detail_card(uid)
    bot.send_message(msg.chat.id, text, reply_markup=kb, parse_mode="HTML")


@bot.message_handler(commands=["revoke"])
def revoke_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split()
    if len(parts) < 2 or not parts[1].isdigit():
        return
    uid = int(parts[1])
    pid = parts[2] if len(parts) > 2 else "ALL"
    revoke_plan_access(uid, pid)
    bot.reply_to(msg, f"<b>🚫 REVOKED {html.escape(pid)} FOR {uid}</b>", parse_mode="HTML")
    try:
        bot.send_message(uid, f"<b>⚠️ ACCESS REVOKED: {html.escape(pid)}</b>", parse_mode="HTML")
    except Exception:
        pass


@bot.message_handler(commands=["offer"])
def offer_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    txt = msg.text.replace("/offer", "", 1).strip()
    if not txt:
        bot.reply_to(msg, "<b>USAGE:</b> <code>/offer TEXT</code>", parse_mode="HTML")
        return
    set_config("offer_text", txt)
    bot.reply_to(msg, "<b>✅ OFFER SAVED.</b> Use <code>/sendoffer</code>", parse_mode="HTML")


@bot.message_handler(commands=["sendoffer"])
def sendoffer_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    rows = _build_admin_users_snapshot()
    targets = [u for (u, c, _, _) in rows if c == "none"]
    offer_txt = get_config("offer_text") or "Special offer! Plans check karein."
    kb = telebot.types.InlineKeyboardMarkup()
    kb.add(telebot.types.InlineKeyboardButton("📦 ALL PLANS & BUNDLES", callback_data="plans_menu"))
    sent = 0
    for u in targets:
        try:
            bot.send_message(u, f"<b>🎁 {html.escape(offer_txt)}</b>", reply_markup=kb, parse_mode="HTML")
            sent += 1
            time.sleep(0.03)
        except Exception:
            pass
    bot.reply_to(msg, f"<b>✅ OFFER SENT TO {sent}/{len(targets)} NON-BUYERS</b>", parse_mode="HTML")


@bot.message_handler(commands=["requests"])
def requests_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    pending = get_pending() or []
    if not pending:
        bot.send_message(msg.chat.id, "<b>❌ NO PENDING REQUESTS</b>", parse_mode="HTML")
        return
    for d in pending:
        uid = d["user_id"]
        pid = get_config(f"pending_type_{uid}") or "ONLINE_VIP_PLAN"
        price, _, _ = get_effective_plan_price(uid, pid)
        bot.send_photo(
            msg.chat.id,
            d["file_id"],
            caption=(
                f"<b>📩 USER:</b> <code>{uid}</code> • <code>{html.escape(pid)}</code> • ₹{price}\n"
                f"<b>APPROVE:</b> <code>/approve {uid} {html.escape(pid)}</code>\n"
                f"<b>REJECT:</b> <code>/reject {uid}</code>\n"
                f"<b>REVOKE:</b> <code>/revoke {uid} {html.escape(pid)}</code>"
            ),
            reply_markup=_build_admin_payment_kb(uid, pid),
            parse_mode="HTML",
        )


@bot.message_handler(commands=["approve"])
def approve_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split()
    if len(parts) < 2 or not parts[1].isdigit():
        bot.reply_to(msg, "<b>USAGE:</b> <code>/approve USER_ID [PLAN_ID]</code>", parse_mode="HTML")
        return
    uid = int(parts[1])
    pid = parts[2].strip() if len(parts) > 2 else (get_config(f"pending_type_{uid}") or "ONLINE_VIP_PLAN")
    _approve_user_plan(uid, pid)
    bot.reply_to(msg, f"<b>✅ APPROVED {uid} ({html.escape(pid)})</b>", parse_mode="HTML")


@bot.message_handler(commands=["reject"])
def reject_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split()
    if len(parts) < 2 or not parts[1].isdigit():
        bot.reply_to(msg, "<b>USAGE:</b> <code>/reject USER_ID</code>", parse_mode="HTML")
        return
    uid = int(parts[1])
    _reject_user_request(uid)
    bot.reply_to(msg, f"<b>❌ REJECTED {uid}</b>", parse_mode="HTML")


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
            p = plans.setdefault(pid, {"videos": [], "demos": [], "folders": []})
            mtype = "video" if msg.content_type == "video" else "photo"
            fid = msg.video.file_id if mtype == "video" else msg.photo[-1].file_id
            demos = list(p.get("demos") or [])
            demos.append({"file_id": fid, "type": mtype, "text": (msg.caption or "").strip()})
            p["demos"] = demos
            p["demo"] = demos[-1]
            save_plans(plans)
            admin_states[uid] = None
            bot.reply_to(msg, f"<b>✅ DEMO ADDED TO {html.escape(pid)} (Total: {len(demos)})</b>", parse_mode="HTML")
            return
        if mode == "add_plan_video" and pid and msg.content_type == "video":
            plans = load_plans()
            vids = plans.setdefault(pid, {}).setdefault("videos", [])
            if msg.video.file_id not in vids:
                vids.append(msg.video.file_id)
                save_plans(plans)
            bot.reply_to(msg, f"<b>✅ VIDEO ADDED TO {html.escape(pid)} (Total: {len(vids)})</b>", parse_mode="HTML")
            return

    if is_admin(uid) and msg.content_type == "video" and uid in current_folder:
        folder_name = current_folder[uid]
        add_video(folder_name, msg.video.file_id)
        invalidate_folder_videos_cache(folder_name)
        plans = load_plans()
        vip = plans.setdefault("ONLINE_VIP_PLAN", {})
        vids = list(vip.get("videos") or [])
        if msg.video.file_id not in vids:
            vids.append(msg.video.file_id)
            vip["videos"] = vids
            save_plans(plans)
        bot.reply_to(msg, f"<b>✅ SAVED IN {html.escape(folder_name)} & MAIN VIP</b>", parse_mode="HTML")
        return

    if msg.content_type == "photo":
        if has_pending_request(uid):
            bot.send_message(
                msg.chat.id,
                "<b>⏳ AAPKA PURANA SCREENSHOT ABHI REVIEW ME HAI.</b>\n"
                "<b>JAB TAK ADMIN APPROVE YA REJECT NA KARE, DUSRA SCREENSHOT NAHI BHEJ SAKTE.</b>",
                parse_mode="HTML",
            )
            return

        pid = user_pending_folder.get(uid, "ONLINE_VIP_PLAN")
        file_id = msg.photo[-1].file_id
        add_pending(uid, file_id)
        set_config(f"pending_type_{uid}", pid)
        set_config(f"pending_active_{uid}", "1")
        notify_admin_payment_request(uid, pid, file_id)
        bot.send_message(
            msg.chat.id,
            f"<b>⏳ SCREENSHOT RECEIVED FOR {html.escape(pid)}!</b>\n"
            "<b>ADMIN KO BHEJ DIYA GAYA HAI, APPROVAL KA WAIT KAREIN.</b>",
            parse_mode="HTML",
        )


@bot.message_handler(
    func=lambda m: is_admin(m.from_user.id)
    and isinstance(admin_states.get(m.from_user.id), dict)
    and admin_states[m.from_user.id].get("mode") in {"users_goto_page", "edit_user_plan", "find_user_query"}
)
def admin_state_text_handler(msg):
    admin_id = msg.from_user.id
    state = admin_states.get(admin_id) or {}
    mode = state.get("mode")
    raw = (msg.text or "").strip()

    if mode == "users_goto_page":
        if not raw.isdigit() or int(raw) <= 0:
            bot.reply_to(msg, "<b>Valid page number bhejein (jaise <code>4</code>).</b>", parse_mode="HTML")
            return
        cat = state.get("cat") or "all"
        admin_states[admin_id] = None
        text, kb = _build_users_page(cat=cat, page=int(raw) - 1, force_reload=False)
        bot.send_message(msg.chat.id, text, reply_markup=kb, parse_mode="HTML")
        return

    if mode == "find_user_query":
        uid = _resolve_user_id_query(raw)
        if not uid:
            bot.reply_to(msg, "<b>❌ USER NOT FOUND. Valid USER_ID ya @username bhejein.</b>", parse_mode="HTML")
            return
        admin_states[admin_id] = None
        text, kb = _build_user_detail_card(uid)
        bot.send_message(msg.chat.id, text, reply_markup=kb, parse_mode="HTML")
        return

    if mode == "edit_user_plan":
        target_uid = state.get("target_uid")
        if not target_uid or not raw:
            bot.reply_to(msg, "<b>Valid PLAN_ID bhejein.</b>", parse_mode="HTML")
            return
        user_pending_folder[target_uid] = raw
        set_config(f"pending_type_{target_uid}", raw)
        admin_states[admin_id] = None
        kb = telebot.types.InlineKeyboardMarkup(row_width=1)
        kb.add(telebot.types.InlineKeyboardButton(f"✅ APPROVE {raw}", callback_data=f"adm_app_{target_uid}_{raw}"))
        bot.reply_to(
            msg,
            f"<b>✅ Updated! User <code>{target_uid}</code> ka plan ab <code>{html.escape(raw)}</code> hai.</b>",
            reply_markup=kb,
            parse_mode="HTML",
        )


@bot.message_handler(func=lambda m: m.text == "📥 Download")
def reply_download_btn(msg):
    uid = msg.from_user.id
    track_user(uid, msg.from_user)
    unlocked = get_user_accessible_folders(uid)

    if not unlocked:
        kb_empty = telebot.types.InlineKeyboardMarkup(row_width=1)
        kb_empty.add(telebot.types.InlineKeyboardButton("🏠 BACK TO MENU", callback_data="go_home"))
        bot.send_message(
            msg.chat.id,
            "<b>❌ KOI ACTIVE PLAN YA UNLOCKED FILE NAHI HAI.</b>",
            reply_markup=kb_empty,
            parse_mode="HTML",
        )
        return

    kb_reply = telebot.types.ReplyKeyboardMarkup(resize_keyboard=True)
    for f in unlocked:
        kb_reply.add(f"📂 {f}")
    kb_reply.add("🏠 Menu")

    kb_inline = telebot.types.InlineKeyboardMarkup(row_width=1)
    for f in unlocked:
        vid_count = len(get_cached_folder_videos(f))
        kb_inline.add(
            telebot.types.InlineKeyboardButton(
                f"📂 {f.upper()} ({vid_count} VID) ✅",
                callback_data=f"quick_open_{f}",
            )
        )
    kb_inline.add(telebot.types.InlineKeyboardButton("🏠 BACK TO MENU", callback_data="go_home"))

    bot.send_message(msg.chat.id, "<b>📥 YOUR FILES / FOLDERS:</b>", reply_markup=kb_reply, parse_mode="HTML")
    bot.send_message(msg.chat.id, "<b>Kisi bhi file/folder par tap karein:</b>", reply_markup=kb_inline, parse_mode="HTML")


@bot.message_handler(func=lambda m: m.text == "🏠 Menu")
def reply_menu_btn(msg):
    uid = msg.from_user.id
    track_user(uid, msg.from_user)
    send_start_response(msg.chat.id, uid=uid)


@bot.message_handler(func=lambda m: m.text and m.text.startswith("📂 "))
def reply_open_folder(msg):
    folder = _resolve_folder_name(msg.text.replace("📂 ", "", 1).strip())
    if not has_any_folder_access(msg.from_user.id, folder):
        bot.send_message(msg.chat.id, "<b>🔒 LOCKED / EXPIRED</b>", parse_mode="HTML")
        return
    vids = get_cached_folder_videos(folder)
    if not vids:
        bot.send_message(msg.chat.id, f"<b>📂 {html.escape(folder.upper())} ME ABHI KOI VIDEO NAHI HAI.</b>", parse_mode="HTML")
        return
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
