import datetime
import html
import io
import json
import threading
import time
import traceback
import urllib.parse
import telebot
from telebot import apihelper

from config import ADMIN_ID, TOKEN
from db import *
import vault_store as vs

apihelper.CONNECT_TIMEOUT = 10
apihelper.READ_TIMEOUT = 25

bot = telebot.TeleBot(TOKEN, threaded=True, num_threads=16)

# ================= STORAGE & TTL CACHE =================
temp_access = {}
sent_videos = {}
current_folder = {}
admin_states = {}
user_pending_folder = {}
user_qr_msg_id = {}
user_demo_msg_ids = {}
user_start_msg_ids = {}
user_files_end_msg_id = {}
user_folder_offset = {}
user_dl_offset = {}
user_dl_awaiting_ss = set()
all_user_ids = set()
channel_folder = "DEFAULT"

PREMIUM_PLAN_ID = "ALL_ACCESS_BUNDLE"
BUNDLE_ID = PREMIUM_PLAN_ID
DEFAULT_PREMIUM_NAME = "Premium Plan"
DEFAULT_PREMIUM_PRICE = "199"
FOLDER_PASS_PREFIX = "FOLDER_PASS:"
FOLDER_FWD_PREFIX = "FOLDER_FWD_PASS:"
DEFAULT_DEMO_SECONDS = 300
DEFAULT_PLANS_HEADER = "<b>📦 ALL PLANS & BUNDLES</b>\n<b>Apne hisab se plan ya bundle chunein.</b>"
DEFAULT_VIP_NAME = "Main VIP"
PROTECTED_PLAN_IDS = {"ONLINE_VIP_PLAN"}

STOP_KEYWORDS = {"stop", "/stop", "cancel", "/cancel", "exit"}

USERS_PAGE_SIZE = 6
DL_BATCH_SIZE = 10
MAX_STATS_SCAN_USERS = 1000
EXPIRY_WARN_SECONDS = 48 * 3600

VIP_ALIAS_KEYS = {
    "ONLINE_VIP_PLAN",
    "ONLINE_MAIN_VIP",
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
_grants_cache = {}
_folder_vids_cache = {}
_stats_cache = {"ts": 0.0, "data": None}
_stats_bucket_keys = {}
_plan_user_keys = {}
_plan_folder_keys = {}
_folder_keys = {}
_vault_ui_keys = {}
_pay_ctx_keys = {}
_stats_computing = False
_BOT_ID_CACHE = None

active_broadcasts = {}

_PLANS_CACHE_TTL = 45.0
_FOLDERS_CACHE_TTL = 30.0
_USERS_CACHE_TTL = 60.0
_GRANTS_CACHE_TTL = 20.0
_FOLDER_VIDS_CACHE_TTL = 25.0
_STATS_CACHE_TTL = 30.0


def _get_bot_id():
    global _BOT_ID_CACHE
    if _BOT_ID_CACHE:
        return _BOT_ID_CACHE
    try:
        me = bot.get_me()
        _BOT_ID_CACHE = str(getattr(me, "id", "") or "")
    except Exception:
        _BOT_ID_CACHE = ""
    return _BOT_ID_CACHE


def is_folder_pass_id(pid):
    return isinstance(pid, str) and pid.startswith(FOLDER_PASS_PREFIX)


def is_folder_fwd_pass_id(pid):
    return isinstance(pid, str) and pid.startswith(FOLDER_FWD_PREFIX)


def is_premium_plan_id(pid):
    return str(pid or "").strip() in {PREMIUM_PLAN_ID, "PREMIUM_PLAN"}


def folder_from_pass_id(pid):
    if is_folder_fwd_pass_id(pid):
        return pid[len(FOLDER_FWD_PREFIX):].strip()
    return pid[len(FOLDER_PASS_PREFIX):].strip()


def make_folder_pass_id(folder):
    return f"{FOLDER_PASS_PREFIX}{folder.strip()}"


def make_folder_fwd_pass_id(folder):
    return f"{FOLDER_FWD_PREFIX}{folder.strip()}"


def _normalize_key(val):
    return str(val or "").strip().lower().replace("-", "_").replace(" ", "_")


def _get_default_upi():
    return str(get_config("upi_id") or get_config("upi") or "").strip()


def is_stop_command(text):
    return (text or "").strip().lower() in STOP_KEYWORDS


def clear_admin_state(admin_id):
    admin_states.pop(admin_id, None)


def _short_key(registry, value, max_items=4096):
    val = str(value)
    if val in {"ALL", "VIP", "FP", "BUYERS", "NON_BUYERS", "EXPIRING"}:
        return val
    key = f"K{abs(hash(val)) % 10000000}"
    with _lock:
        if key not in registry and len(registry) >= max_items:
            oldest = next(iter(registry))
            registry.pop(oldest, None)
        registry[key] = val
    return key


def _resolve_key(registry, key):
    k = str(key)
    if k in {"ALL", "VIP", "FP", "BUYERS", "NON_BUYERS", "EXPIRING"}:
        return k
    with _lock:
        return registry.get(k, k)


def _vkey(val):
    return _short_key(_vault_ui_keys, val)


def _vresolve(key):
    return _resolve_key(_vault_ui_keys, key)


def _pfkey(val):
    return _short_key(_plan_folder_keys, val)


def _pfresolve(key):
    return _resolve_key(_plan_folder_keys, key)


def _make_pay_cb(action, uid, pid):
    key = _short_key(_pay_ctx_keys, pid)
    return f"{action}_{int(uid)}_{key}"


def _parse_pay_cb(data, prefix):
    uid_s, key = data.replace(prefix, "", 1).split("_", 1)
    if not uid_s.isdigit():
        return None, None
    return int(uid_s), _resolve_key(_pay_ctx_keys, key)


def invalidate_plans_cache():
    with _lock:
        _plans_cache["ts"] = 0.0
        _plans_cache["data"] = None
        _stats_cache["ts"] = 0.0


def invalidate_folder_videos_cache(folder=None):
    with _lock:
        if folder:
            _folder_vids_cache.pop(folder, None)
            _folder_vids_cache.pop(str(folder).strip().lower(), None)
        else:
            _folder_vids_cache.clear()
        _folders_cache["ts"] = 0.0
        _stats_cache["ts"] = 0.0
    try:
        vs.invalidate_vault_cache()
    except Exception:
        pass


def invalidate_user_grants_cache(uid):
    with _lock:
        _grants_cache.pop(int(uid), None)
        _stats_cache["ts"] = 0.0


def _invalidate_stats_and_recompute(force_reload=True):
    global _stats_computing
    with _lock:
        _stats_cache["ts"] = 0.0
        _users_cache["ts"] = 0.0
        _folders_cache["ts"] = 0.0
        if _stats_computing:
            return
        _stats_computing = True
    threading.Thread(target=_compute_user_stats_bg, args=(force_reload,), daemon=True).start()


def _load_deleted_plan_ids():
    raw = get_config("deleted_plan_ids")
    if not raw:
        return set()
    try:
        parsed = json.loads(raw)
        return {str(x).strip() for x in parsed if str(x).strip()} if isinstance(parsed, list) else set()
    except Exception:
        return set()


def _mark_deleted_plan_id(pid):
    pid = str(pid or "").strip()
    if not pid or pid in PROTECTED_PLAN_IDS:
        return
    deleted = _load_deleted_plan_ids()
    deleted.add(pid)
    set_config("deleted_plan_ids", json.dumps(list(deleted)[-500:]))


def _load_custom_folders():
    raw = get_config("custom_folders_list")
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return [str(x).strip() for x in parsed if str(x).strip()] if isinstance(parsed, list) else []
    except Exception:
        return []


def _save_custom_folders(folders):
    set_config("custom_folders_list", json.dumps(list(dict.fromkeys(folders))))


def _load_deleted_file_ids():
    raw = get_config("vault_deleted_file_ids")
    if not raw:
        return set()
    try:
        parsed = json.loads(raw)
        return {str(x).strip() for x in parsed if str(x).strip()} if isinstance(parsed, list) else set()
    except Exception:
        return set()


def _mark_deleted_file_ids(file_ids):
    cur = _load_deleted_file_ids()
    for fid in file_ids:
        if fid:
            cur.add(str(fid).strip())
    set_config("vault_deleted_file_ids", json.dumps(list(cur)[-10000:]))


def get_cached_folders(force_reload=False):
    now = time.time()
    with _lock:
        if (
            not force_reload
            and _folders_cache["data"] is not None
            and (now - _folders_cache["ts"]) < _FOLDERS_CACHE_TTL
        ):
            return list(_folders_cache["data"])
    data = []
    try:
        vault = vs.load_vault(force_reload=force_reload)
        data = [f["name"] for f in (vault.get("folders") or {}).values() if f.get("name")]
    except Exception as e:
        print("vault get_folders error:", e)
    if not data:
        try:
            data = list(get_folders() or [])
        except Exception:
            data = list(_folders_cache["data"] or [])
    for f in _load_custom_folders():
        if f not in data:
            data.append(f)
    with _lock:
        _folders_cache["data"] = data
        _folders_cache["ts"] = time.time()
    return list(data)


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


def _normalize_folder_list(folders):
    out = []
    seen = set()
    for f in (folders or []):
        resolved = _resolve_folder_name(f)
        low = str(resolved).strip().lower()
        if resolved and low not in seen:
            seen.add(low)
            out.append(resolved)
    return out


def _plan_has_folder(plan, folder_name):
    target = str(_resolve_folder_name(folder_name)).strip().lower()
    return any(str(_resolve_folder_name(f)).strip().lower() == target for f in ((plan or {}).get("folders") or []))


def _toggle_plan_folder(pid, folder_name):
    plans = load_plans(force_reload=True)
    p = plans.setdefault(pid, {"folders": [], "videos": [], "demos": [], "deleted_demos": []})
    resolved = _resolve_folder_name(folder_name)
    target = str(resolved).strip().lower()
    cur = _normalize_folder_list(p.get("folders") or [])
    if any(str(f).strip().lower() == target for f in cur):
        p["folders"] = [f for f in cur if str(f).strip().lower() != target]
        action = "removed"
    else:
        cur.append(resolved)
        p["folders"] = cur
        action = "added"
    save_plans(plans)
    invalidate_folder_videos_cache()
    return action


def _add_all_vault_folders_to_plan(pid):
    plans = load_plans(force_reload=True)
    p = plans.setdefault(pid, {"folders": [], "videos": [], "demos": [], "deleted_demos": []})
    vault_folders = _normalize_folder_list(get_cached_folders(force_reload=True))
    cur = _normalize_folder_list(p.get("folders") or [])
    existing = {str(f).strip().lower() for f in cur}
    added = 0
    for vf in vault_folders:
        if vf.lower() not in existing:
            cur.append(vf)
            existing.add(vf.lower())
            added += 1
    p["folders"] = cur
    save_plans(plans)
    invalidate_folder_videos_cache()
    return added, len(cur)


def _folder_index(folder):
    resolved = _resolve_folder_name(folder)
    folders = get_cached_folders()
    for idx, f in enumerate(folders):
        if f == resolved:
            return idx
    return -1


def _folder_by_index(idx_str):
    if not str(idx_str).isdigit():
        return None
    idx = int(idx_str)
    folders = get_cached_folders()
    if 0 <= idx < len(folders):
        return folders[idx]
    return None


def get_folder_pass_price(folder, default="49"):
    resolved = _resolve_folder_name(folder)
    for key in (
        f"folder_price_{resolved}",
        f"folder_price_{folder}",
        f"folder_price_{resolved.lower()}",
        f"folder_price_{_normalize_key(resolved)}",
    ):
        val = str(get_config(key) or "").strip()
        if val and val.lower() not in {"none", "null"}:
            return val
    return str(default)


def get_folder_fwd_price(folder, default="99"):
    resolved = _resolve_folder_name(folder)
    for key in (
        f"folder_fwd_price_{resolved}",
        f"folder_fwd_price_{folder}",
        f"folder_fwd_price_{resolved.lower()}",
        f"folder_fwd_price_{_normalize_key(resolved)}",
    ):
        val = str(get_config(key) or "").strip()
        if val and val.lower() not in {"none", "null"}:
            return val
    return str(default)


def create_folder_safe(fname):
    clean = (fname or "").strip()
    if not clean:
        return False
    try:
        if "add_folder" in globals() and callable(globals()["add_folder"]):
            globals()["add_folder"](clean)
    except Exception:
        pass
    try:
        vs.create_vault_folder(clean)
    except Exception as e:
        print("vault create_folder error:", e)
    cur = _load_custom_folders()
    if clean not in cur:
        cur.append(clean)
        _save_custom_folders(cur)
    invalidate_folder_videos_cache()
    return True


def delete_folder_safe(fname):
    clean = _resolve_folder_name(fname)
    vids_in_folder = get_cached_folder_videos(clean, force_reload=True)
    if vids_in_folder:
        _mark_deleted_file_ids(vids_in_folder)
    try:
        if "delete_folder" in globals() and callable(globals()["delete_folder"]):
            globals()["delete_folder"](clean)
    except Exception:
        pass
    try:
        vault = vs.load_vault(True)
        fid = vs.find_vault_folder_by_name(vault, clean)
        if fid:
            v_items = [vid for vid, v in (vault.get("videos") or {}).items() if isinstance(v, dict) and v.get("folder_id") == fid]
            if v_items:
                _archive_and_remove_vault_videos(fid, v_items, folder_name=clean)
            vs.delete_vault_folder_permanent(fid)
    except Exception as e:
        print("vault delete_folder error:", e)
    cur = [f for f in _load_custom_folders() if f.lower() != clean.lower()]
    _save_custom_folders(cur)
    set_config(f"folder_videos_{clean}", "[]")
    set_config(f"folder_videos_{clean.lower()}", "[]")
    plans = load_plans(force_reload=True)
    changed = False
    for pid, p in plans.items():
        if isinstance(p, dict) and p.get("folders"):
            filtered = [f for f in p["folders"] if str(_resolve_folder_name(f)).lower() != clean.lower()]
            if len(filtered) != len(p["folders"]):
                p["folders"] = filtered
                changed = True
    if changed:
        save_plans(plans)
    for k in [k for k in list(user_folder_offset.keys()) if str(k[2]).lower() == clean.lower()]:
        user_folder_offset.pop(k, None)
    invalidate_folder_videos_cache(clean)


def add_video_to_folder_safe(folder, file_id):
    clean = _resolve_folder_name(folder)
    create_folder_safe(clean)
    deleted_ids = _load_deleted_file_ids()
    if str(file_id).strip() in deleted_ids:
        deleted_ids.discard(str(file_id).strip())
        set_config("vault_deleted_file_ids", json.dumps(list(deleted_ids)[-10000:]))
    try:
        add_video(clean, file_id)
    except Exception:
        pass
    try:
        vault = vs.load_vault(True)
        fid = vs.find_vault_folder_by_name(vault, clean) or vs.create_vault_folder(clean)
        if fid:
            vs.add_vault_video(fid, file_id)
    except Exception as e:
        print("vault add_video error:", e)
    raw = get_config(f"folder_videos_{clean}")
    vids = []
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                vids = parsed
        except Exception:
            vids = []
    if file_id not in vids:
        vids.append(file_id)
        set_config(f"folder_videos_{clean}", json.dumps(vids))
    bot_id = _get_bot_id()
    if bot_id:
        set_config(f"vid_bot_{file_id}", bot_id)
    invalidate_folder_videos_cache(clean)


def get_cached_folder_videos(folder, force_reload=False):
    now = time.time()
    with _lock:
        cached = _folder_vids_cache.get(folder)
        if not force_reload and cached and (now - cached[0]) < _FOLDER_VIDS_CACHE_TTL:
            return list(cached[1])
    deleted_ids = _load_deleted_file_ids()
    vids = []
    vault_has_folder = False
    try:
        vault = vs.load_vault(force_reload=force_reload)
        fid = vs.find_vault_folder_by_name(vault, folder)
        if fid:
            vault_has_folder = True
            vids = [
                v["file_id"]
                for v in vs.list_vault_folder_videos(vault, fid)
                if v.get("file_id") and str(v["file_id"]).strip() not in deleted_ids
            ]
    except Exception:
        vids = []
    if not vids and not vault_has_folder:
        try:
            vids = [
                v for v in (get_videos(folder) or [])
                if (v.get("file_id") if isinstance(v, dict) else v) not in deleted_ids
            ]
        except Exception:
            vids = []
    raw_extra = get_config(f"folder_videos_{folder}")
    if raw_extra:
        try:
            extra = json.loads(raw_extra)
            if isinstance(extra, list):
                existing = {v["file_id"] if isinstance(v, dict) else v for v in vids}
                for fid in extra:
                    if fid and fid not in existing and str(fid).strip() not in deleted_ids:
                        vids.append(fid)
                        existing.add(fid)
        except Exception:
            pass
    with _lock:
        if folder not in _folder_vids_cache and len(_folder_vids_cache) >= 2048:
            _folder_vids_cache.pop(next(iter(_folder_vids_cache)), None)
        _folder_vids_cache[folder] = (time.time(), vids)
    return list(vids)


def _vault_snapshot_safe(force_reload=True):
    try:
        vault = vs.load_vault(force_reload=force_reload) or {}
    except Exception as e:
        print("vault load err:", e)
        vault = {}
    folders = vault.get("folders") if isinstance(vault.get("folders"), dict) else {}
    videos = vault.get("videos") if isinstance(vault.get("videos"), dict) else {}
    return vault, folders, videos


def _save_vault_compat(vault):
    if hasattr(vs, "_save_vault_unlocked"):
        vs._save_vault_unlocked(vault)
    else:
        set_config("vault_store_json", json.dumps(vault))
    invalidate_folder_videos_cache()


def _archive_and_remove_vault_videos(folder_id, vids_to_remove, folder_name=""):
    vault, _, videos = _vault_snapshot_safe(force_reload=True)
    raw_arch = get_config("vault_deleted_archive")
    try:
        archive = json.loads(raw_arch) if raw_arch else []
        if not isinstance(archive, list):
            archive = []
    except Exception:
        archive = []

    removed = 0
    removed_fids = []
    for vid in list(vids_to_remove):
        rec = videos.pop(vid, None)
        if isinstance(rec, dict):
            rec["deleted_at"] = time.time()
            rec["folder_id"] = folder_id
            rec["folder_name"] = folder_name
            archive.append(rec)
            fid = str(rec.get("file_id") or "").strip()
            if fid:
                removed_fids.append(fid)
            if fid and folder_name:
                key = f"folder_videos_{folder_name}"
                raw_fv = get_config(key)
                if raw_fv:
                    try:
                        arr = json.loads(raw_fv)
                        if isinstance(arr, list):
                            set_config(key, json.dumps([x for x in arr if str(x) != fid]))
                    except Exception:
                        pass
            removed += 1

    if removed:
        _mark_deleted_file_ids(removed_fids)
        set_config("vault_deleted_archive", json.dumps(archive[-5000:]))
        _save_vault_compat(vault)
    return removed


def _set_vault_video_demo(vid, enabled=None, demo_type=None, start_sec=None, end_sec=None):
    vault, _, videos = _vault_snapshot_safe(force_reload=True)
    rec = videos.get(vid)
    if not isinstance(rec, dict):
        return None
    if enabled is None:
        enabled = not bool(rec.get("demo_enabled", False))
    rec["demo_enabled"] = bool(enabled)
    if demo_type is not None:
        rec["demo_type"] = demo_type
    else:
        rec["demo_type"] = "teaser" if rec["demo_enabled"] else "none"
    if start_sec is not None:
        rec["demo_start_sec"] = int(start_sec)
    if end_sec is not None:
        rec["demo_end_sec"] = int(end_sec)
    videos[vid] = rec
    vault["videos"] = videos
    _save_vault_compat(vault)
    return rec


def _set_folder_bulk_demo(fid, enabled):
    vault, _, videos = _vault_snapshot_safe(force_reload=True)
    changed = 0
    for vid, rec in videos.items():
        if isinstance(rec, dict) and rec.get("folder_id") == fid:
            rec["demo_enabled"] = bool(enabled)
            rec["demo_type"] = "teaser" if enabled else "none"
            changed += 1
    if changed:
        vault["videos"] = videos
        _save_vault_compat(vault)
    return changed


def _is_file_id_usable_by_bot(file_id):
    fid = str(file_id or "").strip()
    if not fid:
        return False
    try:
        bot.get_file(fid)
        return True
    except Exception:
        return False


# ================= BACKUP & RECOVERY HELPERS =================
def _collect_full_backup_bundle():
    folders = get_cached_folders(force_reload=True)
    folder_videos_map = {}
    for f in folders:
        raw = get_config(f"folder_videos_{f}")
        if raw:
            folder_videos_map[f] = raw

    vault, v_folders, v_videos = _vault_snapshot_safe(force_reload=True)
    raw_arch = get_config("vault_deleted_archive")
    try:
        archive = json.loads(raw_arch) if raw_arch else []
        if not isinstance(archive, list):
            archive = []
    except Exception:
        archive = []

    config_keys = [
        "upi_id",
        "price",
        "start_text",
        "start_image",
        "video_caption",
        "pass_text",
        "plans_header_text",
        "demo_delete_seconds",
        "vip_plan_name",
        "premium_plan_name",
        "premium_plan_price",
    ]
    config_snapshot = {k: get_config(k) for k in config_keys if get_config(k) is not None}

    return {
        "exported_at": time.time(),
        "bot_id": _get_bot_id(),
        "vault_store": vault,
        "folders_count": len(v_folders),
        "videos_count": len(v_videos),
        "custom_folders_list": _load_custom_folders(),
        "folder_videos_raw": folder_videos_map,
        "plans_registry": get_config("plans_registry") or "",
        "deleted_plan_ids": list(_load_deleted_plan_ids()),
        "config_snapshot": config_snapshot,
        "revenue_ledger": get_config("revenue_ledger") or "[]",
        "approval_ledger": get_config("approval_ledger") or "[]",
        "vault_deleted_archive": archive,
    }


def _restore_backup_bundle(bundle, merge=True):
    if not isinstance(bundle, dict):
        return False, "Invalid backup JSON"

    incoming_vault = bundle.get("vault_store")
    if isinstance(incoming_vault, dict):
        cur_vault, cur_folders, cur_videos = _vault_snapshot_safe(force_reload=True)
        in_folders = incoming_vault.get("folders") if isinstance(incoming_vault.get("folders"), dict) else {}
        in_videos = incoming_vault.get("videos") if isinstance(incoming_vault.get("videos"), dict) else {}
        if merge:
            cur_folders.update(in_folders)
            cur_videos.update(in_videos)
            cur_vault["folders"] = cur_folders
            cur_vault["videos"] = cur_videos
            _save_vault_compat(cur_vault)
        else:
            _save_vault_compat(incoming_vault)

    if isinstance(bundle.get("custom_folders_list"), list):
        cur = _load_custom_folders() if merge else []
        merged = list(dict.fromkeys(cur + [str(x) for x in bundle["custom_folders_list"] if str(x).strip()]))
        _save_custom_folders(merged)

    fv_map = bundle.get("folder_videos_raw")
    if isinstance(fv_map, dict):
        for fname, raw_val in fv_map.items():
            if raw_val and (not merge or not get_config(f"folder_videos_{fname}")):
                set_config(f"folder_videos_{fname}", str(raw_val))

    if isinstance(bundle.get("deleted_plan_ids"), list):
        cur_del = _load_deleted_plan_ids() if merge else set()
        cur_del.update(str(x).strip() for x in bundle["deleted_plan_ids"] if str(x).strip())
        set_config("deleted_plan_ids", json.dumps(list(cur_del)[-500:]))

    if bundle.get("plans_registry") and (not merge or not get_config("plans_registry")):
        set_config("plans_registry", str(bundle["plans_registry"]))
        invalidate_plans_cache()

    cfg_snap = bundle.get("config_snapshot")
    if isinstance(cfg_snap, dict):
        for k, v in cfg_snap.items():
            if v is not None and (not merge or not get_config(k)):
                set_config(k, str(v))

    arch = bundle.get("vault_deleted_archive")
    if isinstance(arch, list):
        raw_cur_arch = get_config("vault_deleted_archive")
        try:
            cur_arch = json.loads(raw_cur_arch) if raw_cur_arch else []
            if not isinstance(cur_arch, list):
                cur_arch = []
        except Exception:
            cur_arch = []
        combined = (cur_arch + arch)[-10000:] if merge else arch[-10000:]
        set_config("vault_deleted_archive", json.dumps(combined))

    set_config("vault_last_backup_snapshot", json.dumps(bundle))
    invalidate_folder_videos_cache()
    invalidate_plans_cache()
    return True, "Backup restored"


def _build_vault_recovery_panel():
    bundle = _collect_full_backup_bundle()
    arch_cnt = len(bundle.get("vault_deleted_archive") or [])
    plans_cnt = len(load_plans())
    text = (
        "<b>🛡 Vault Backup &amp; Recovery</b>\n"
        f"• Bot ID: <code>{html.escape(_get_bot_id() or 'N/A')}</code>\n"
        f"• Folders: <b>{bundle['folders_count']}</b> • Videos: <b>{bundle['videos_count']}</b> • Plans: <b>{plans_cnt}</b>\n"
        f"• Archive: <b>{arch_cnt}</b> entries"
    )
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        telebot.types.InlineKeyboardButton("💾 Export JSON Backup", callback_data="adm_vault_export"),
        telebot.types.InlineKeyboardButton("♻️ Restore Snapshot (Merge)", callback_data="adm_vault_restore_snap"),
        telebot.types.InlineKeyboardButton("📥 Upload JSON to Restore", callback_data="adm_vault_restore_file"),
        telebot.types.InlineKeyboardButton("📜 View Deleted Archive", callback_data="adm_vault_archive"),
        telebot.types.InlineKeyboardButton("🗄 Back to Vault Manager", callback_data="adm_vault_home"),
    )
    return text, kb


# ================= USERS & STATS ENGINE =================
def discover_all_user_ids_from_db():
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
    for u in list(sent_videos.keys()):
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
                raw_id = item.get("user_id") or item.get("uid") or item.get("id") if isinstance(item, dict) else item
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


def record_revenue_entry(uid, pid, amount):
    try:
        amt = float(str(amount or 0).strip())
    except Exception:
        amt = 0.0
    if amt <= 0:
        return
    with _lock:
        raw = get_config("revenue_ledger")
        entries = []
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    entries = parsed
            except Exception:
                entries = []
        entries.append({"uid": int(uid), "pid": str(pid), "amount": amt, "ts": time.time()})
        set_config("revenue_ledger", json.dumps(entries[-5000:]))
        _stats_cache["ts"] = 0.0


def record_approval_ledger(uid, pid, expires_at=0, days=0):
    now = time.time()
    date_str = datetime.datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    with _lock:
        raw = get_config("approval_ledger")
        entries = []
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    entries = parsed
            except Exception:
                entries = []
        entries.append({
            "uid": int(uid),
            "pid": str(pid),
            "ts": now,
            "date": date_str,
            "expires_at": float(expires_at or 0),
            "days": int(days or 0),
        })
        set_config("approval_ledger", json.dumps(entries[-10000:]))


def load_approval_ledger():
    raw = get_config("approval_ledger")
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def get_total_revenue():
    raw = get_config("revenue_ledger")
    total = 0.0
    if raw:
        try:
            entries = json.loads(raw)
            if isinstance(entries, list):
                for e in entries:
                    total += float((e or {}).get("amount") or 0)
        except Exception:
            pass
    return total


# ================= PLANS & MAIN VIP HELPERS =================
def get_plans_menu_header():
    custom = (get_config("plans_header_text") or "").strip()
    if custom:
        return f"<b>{html.escape(custom)}</b>"
    return DEFAULT_PLANS_HEADER


def collect_all_db_videos():
    deleted_ids = _load_deleted_file_ids()
    vids = []
    try:
        vault = vs.load_vault()
        for v in (vault.get("videos") or {}).values():
            fid = v.get("file_id") if isinstance(v, dict) else v
            if fid and fid not in vids and str(fid).strip() not in deleted_ids:
                vids.append(fid)
    except Exception:
        pass
    for f in get_cached_folders():
        for v in get_cached_folder_videos(f):
            fid = v.get("file_id") if isinstance(v, dict) else v
            if fid and fid not in vids and str(fid).strip() not in deleted_ids:
                vids.append(fid)
    return vids


def collect_vip_download_videos():
    deleted_ids = _load_deleted_file_ids()
    plans = load_plans()
    vip = plans.get("ONLINE_VIP_PLAN") or {}
    vids = []
    for raw_v in (vip.get("videos") or []):
        fid = raw_v.get("file_id") if isinstance(raw_v, dict) else raw_v
        if fid and fid not in vids and str(fid).strip() not in deleted_ids:
            vids.append(fid)
    try:
        vault = vs.load_vault()
        v_map = vault.get("videos") or {}
        for vid in (vip.get("vault_video_ids") or []):
            item = v_map.get(vid)
            if item and item.get("file_id") and item["file_id"] not in vids and str(item["file_id"]).strip() not in deleted_ids:
                vids.append(item["file_id"])
        for fid in (vip.get("vault_folder_ids") or []):
            for item in vs.list_vault_folder_videos(vault, fid):
                if item.get("file_id") and item["file_id"] not in vids and str(item["file_id"]).strip() not in deleted_ids:
                    vids.append(item["file_id"])
    except Exception:
        pass
    for fname in (vip.get("folders") or []):
        for v in get_cached_folder_videos(fname):
            fid = v.get("file_id") if isinstance(v, dict) else v
            if fid and fid not in vids and str(fid).strip() not in deleted_ids:
                vids.append(fid)
    if not vids:
        for fid in collect_all_db_videos():
            if fid not in vids:
                vids.append(fid)
    return vids


def _default_premium_plan_dict(base_upi=""):
    all_folders = list(get_cached_folders())
    all_videos = collect_all_db_videos()
    return {
        "name": (get_config("premium_plan_name") or DEFAULT_PREMIUM_NAME).strip() or DEFAULT_PREMIUM_NAME,
        "price": str(get_config("premium_plan_price") or DEFAULT_PREMIUM_PRICE).strip() or DEFAULT_PREMIUM_PRICE,
        "days": int(str(get_config("premium_plan_days") or "0").strip() or "0"),
        "included_plans": [],
        "folders": all_folders,
        "videos": all_videos,
        "includes_all_passes": False,
        "includes_all_videos": True,
        "includes_forward": True,
        "allow_vip_inside": False,
        "demos": [],
        "deleted_demos": [],
        "upi_id": base_upi,
        "configured": True,
        "enabled": True,
        "is_bundle": True,
        "demo": {"file_id": None, "type": None, "text": ""},
    }


def default_plans():
    base_price = str(get_config("price") or "29")
    base_upi = _get_default_upi()
    vip_name = (get_config("vip_plan_name") or DEFAULT_VIP_NAME).strip() or DEFAULT_VIP_NAME
    vip_days_raw = str(get_config("vip_days") or "0").strip()
    vip_days = int(vip_days_raw) if vip_days_raw.isdigit() else 0
    deleted_ids = _load_deleted_plan_ids()

    plans = {
        "ONLINE_VIP_PLAN": {
            "name": vip_name,
            "price": base_price,
            "days": vip_days,
            "folders": [],
            "videos": [],
            "demos": [],
            "deleted_demos": [],
            "upi_id": base_upi,
            "configured": str(get_config("vip_configured") or "1") == "1",
            "enabled": True,
            "demo": {"file_id": None, "type": None, "text": ""},
        },
    }
    if PREMIUM_PLAN_ID not in deleted_ids and "PREMIUM_PLAN" not in deleted_ids:
        plans[PREMIUM_PLAN_ID] = _default_premium_plan_dict(base_upi=base_upi)
    return plans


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
    deleted_ids = _load_deleted_plan_ids()
    plans = default_plans()

    for d_id in list(deleted_ids):
        if d_id not in PROTECTED_PLAN_IDS:
            plans.pop(d_id, None)

    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for pid, pdata in parsed.items():
                    if pid in deleted_ids and pid not in PROTECTED_PLAN_IDS:
                        continue
                    merged = plans.get(pid, {
                        "name": pid,
                        "price": "49",
                        "days": 0,
                        "folders": [],
                        "videos": [],
                        "demos": [],
                        "deleted_demos": [],
                        "upi_id": "",
                        "configured": True,
                        "enabled": True,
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
                    if not isinstance(merged.get("included_plans"), list):
                        merged["included_plans"] = []
                    if pid == "ONLINE_VIP_PLAN":
                        cfg_vip = (get_config("vip_plan_name") or "").strip()
                        merged["name"] = (merged.get("name") or cfg_vip or DEFAULT_VIP_NAME).strip()
                    plans[pid] = merged
        except Exception as e:
            print("load_plans error:", e)

    with _lock:
        _plans_cache["data"] = plans
        _plans_cache["ts"] = time.time()
    return {k: dict(v) if isinstance(v, dict) else v for k, v in plans.items()}


def save_plans(plans):
    with _lock:
        set_config("plans_registry", json.dumps(plans))
        _plans_cache["data"] = {k: dict(v) if isinstance(v, dict) else v for k, v in (plans or {}).items()}
        _plans_cache["ts"] = time.time()
        _stats_cache["ts"] = 0.0


def count_active_subscribers_for_plan(pid):
    snap = _get_stats_or_start_bg(force_reload=False)
    pmap = snap.get("plan_users_map") or {}
    if pid in pmap:
        return len(pmap.get(pid) or [])
    now = time.time()
    cnt = 0
    for uid in get_cached_users()[:MAX_STATS_SCAN_USERS]:
        if is_plan_active(uid, pid, now):
            cnt += 1
    return cnt


def delete_plan_safe(pid):
    pid = str(pid or "").strip()
    if not pid or pid in PROTECTED_PLAN_IDS:
        return False, "Main VIP plan delete nahi ho sakta"
    plans = load_plans(force_reload=True)
    if pid not in plans and pid not in _load_deleted_plan_ids():
        return False, "Plan nahi mila"
    active_cnt = count_active_subscribers_for_plan(pid)
    if active_cnt > 0:
        return False, f"Active users ({active_cnt}) hain — pehle revoke/disable karein"
    plans.pop(pid, None)
    for _, p in plans.items():
        if isinstance(p, dict) and isinstance(p.get("included_plans"), list):
            p["included_plans"] = [x for x in p["included_plans"] if x != pid]
    save_plans(plans)
    _mark_deleted_plan_id(pid)
    if is_premium_plan_id(pid):
        set_config("premium_plan_name", "")
    invalidate_plans_cache()
    return True, f"Plan {pid} deleted"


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
    try:
        plans = load_plans(force_reload=True)
        changed = False
        try:
            _, migrated = vs.migrate_legacy_to_vault(plans)
            changed = changed or bool(migrated)
        except Exception as e:
            print("migrate_legacy_to_vault error:", e)
        vip = plans.setdefault("ONLINE_VIP_PLAN", {})
        expected_vip = (get_config("vip_plan_name") or DEFAULT_VIP_NAME).strip() or DEFAULT_VIP_NAME
        if not vip.get("name"):
            vip["name"] = expected_vip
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
    return out


def is_plan_configured(pid, pdata):
    if not isinstance(pdata, dict) or pdata.get("enabled") is False:
        return False
    if pid in _load_deleted_plan_ids() and pid not in PROTECTED_PLAN_IDS:
        return False
    if pid == "ONLINE_VIP_PLAN":
        return str(get_config("vip_configured") or "1") == "1"
    if is_premium_plan_id(pid):
        return True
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
        is_top = 1 if (pid == "ONLINE_VIP_PLAN" or is_premium_plan_id(pid)) else 0
        items.append((is_top, _plan_price_num(pdata), pid, pdata))
    items.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [(pid, pdata) for _, _, pid, pdata in items]


def _premium_summary_text(plan):
    plan = plan or {}
    folders = _normalize_folder_list(plan.get("folders") or [])
    vids = list(plan.get("videos") or [])
    if plan.get("includes_all_videos", True):
        vids = list(dict.fromkeys(vids + collect_all_db_videos()))
    extra_plans = [p for p in (plan.get("included_plans") or []) if p != "ONLINE_VIP_PLAN" or plan.get("allow_vip_inside")]
    parts = [f"{len(folders)} Passes", f"{len(vids)} Videos"]
    if extra_plans:
        parts.append(f"{len(extra_plans)} Plans")
    if plan.get("includes_forward", True):
        parts.append("Forward OK")
    return " • ".join(parts)


def _plan_video_count_text(pid, pdata):
    if is_premium_plan_id(pid):
        return f" • {_premium_summary_text(pdata)}"
    vids = list((pdata or {}).get("videos") or [])
    if vids:
        return f" • {len(vids)} VID"
    flds = _normalize_folder_list((pdata or {}).get("folders") or [])
    if flds:
        total = sum(len(get_cached_folder_videos(f)) for f in flds)
        return f" • {total} VID" if total else ""
    if pid == "ONLINE_VIP_PLAN":
        total = len(collect_vip_download_videos())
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
        if uid not in _grants_cache and len(_grants_cache) >= 4096:
            _grants_cache.pop(next(iter(_grants_cache)), None)
        _grants_cache[uid] = (time.time(), data)
    return dict(data)


def save_user_grants(uid, grants):
    uid = int(uid)
    with _lock:
        set_config(f"user_grants_{uid}", json.dumps(grants))
        _grants_cache[uid] = (time.time(), dict(grants or {}))
        _stats_cache["ts"] = 0.0


def _is_grant_record_valid(info, now):
    if not isinstance(info, dict):
        return False
    if info.get("revoked") is True or info.get("active") is False:
        return False
    granted_at = float(info.get("granted_at") or 0)
    expires_at = float(info.get("expires_at") or 0)
    if granted_at <= 0 and expires_at <= 0:
        return False
    if expires_at > 0 and expires_at <= now:
        return False
    return True


def get_active_grants(uid, now=None):
    if now is None:
        now = time.time()
    grants = load_user_grants(uid)
    return {
        pid: info
        for pid, info in grants.items()
        if _is_grant_record_valid(info, now)
    }


def _folder_fwd_key(uid, folder):
    fname = _normalize_key(_resolve_folder_name(folder))
    return f"folder_can_forward_{int(uid)}_{fname}"


def _folder_fwd_grant_key(folder):
    fname = _normalize_key(_resolve_folder_name(folder))
    return f"{FOLDER_FWD_PREFIX}{fname}"


def can_user_forward_folder(uid, folder, now=None):
    if is_admin(uid):
        return True
    uid = int(uid)
    resolved = _resolve_folder_name(folder)
    fname = _normalize_key(resolved)
    if not fname:
        return False
    active = get_active_grants(uid, now)
    grant_key = _folder_fwd_grant_key(resolved)
    if grant_key in active:
        return True
    for k in active:
        if _normalize_key(k) == grant_key:
            return True
    return False


def has_vip_download_access(uid, now=None):
    if is_admin(uid):
        return True
    if now is None:
        now = time.time()
    uid = int(uid)
    active = get_active_grants(uid, now)
    for pid in ("ONLINE_VIP_PLAN", PREMIUM_PLAN_ID, "PREMIUM_PLAN"):
        if pid in active:
            return True
    try:
        if is_premium(uid):
            return True
    except Exception:
        pass
    return str(get_config(f"vip_viewer_{uid}") or "") == "1"


def is_plan_active(uid, plan_id, now=None):
    if now is None:
        now = time.time()
    if is_folder_fwd_pass_id(plan_id):
        return can_user_forward_folder(uid, folder_from_pass_id(plan_id), now)
    if is_folder_pass_id(plan_id):
        return has_any_folder_access(uid, folder_from_pass_id(plan_id), now)
    if plan_id == "ONLINE_VIP_PLAN":
        return has_vip_download_access(uid, now)
    active = get_active_grants(uid, now)
    return plan_id in active


def has_any_folder_access(uid, folder, now=None):
    if is_admin(uid):
        return True
    if now is None:
        now = time.time()
    uid = int(uid)
    resolved = _resolve_folder_name(folder)
    active = get_active_grants(uid, now)
    pass_keys = {
        make_folder_pass_id(resolved),
        make_folder_pass_id(folder),
        f"{FOLDER_PASS_PREFIX}{_normalize_key(resolved)}",
        _folder_fwd_grant_key(resolved),
        _folder_fwd_grant_key(folder),
    }
    return any(k in active for k in pass_keys)


def get_effective_plan_price(uid, plan_id, plan=None):
    if is_folder_fwd_pass_id(plan_id):
        return get_folder_fwd_price(folder_from_pass_id(plan_id), "99"), False, 0
    if is_folder_pass_id(plan_id):
        return get_folder_pass_price(folder_from_pass_id(plan_id), "49"), False, 0
    if plan is None:
        plan = load_plans().get(plan_id, {})
    default_p = DEFAULT_PREMIUM_PRICE if is_premium_plan_id(plan_id) else (get_config("price") or "29")
    return str(plan.get("price") or default_p), False, 0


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


def grant_folder_pass_full_access(uid, folder):
    uid = int(uid)
    now = time.time()
    resolved = _resolve_folder_name(folder)
    fname = _normalize_key(resolved)
    grant_folder_access_db(uid, resolved)
    set_config(f"folder_time_{uid}_{resolved}", str(now))
    set_config(_folder_fwd_key(uid, resolved), "1")
    grants = load_user_grants(uid, force_reload=True)
    rec = {"granted_at": now, "expires_at": 0, "expired_at": 0, "days": 0, "folder": fname}
    grants[make_folder_pass_id(resolved)] = dict(rec)
    grants[_folder_fwd_grant_key(resolved)] = dict(rec)
    save_user_grants(uid, grants)
    record_approval_ledger(uid, make_folder_pass_id(resolved), expires_at=0, days=0)


def grant_plan_access(uid, plan_id):
    uid = int(uid)
    now = time.time()
    price, _, _ = get_effective_plan_price(uid, plan_id)
    record_revenue_entry(uid, plan_id, price)

    if is_folder_fwd_pass_id(plan_id) or is_folder_pass_id(plan_id):
        fname = _resolve_folder_name(folder_from_pass_id(plan_id))
        grant_folder_pass_full_access(uid, fname)
        return 0

    plans = load_plans()
    plan = plans.get(plan_id) or {}
    days = int(plan.get("days") or 0)
    expires_at = 0 if days <= 0 else now + (days * 86400)

    grants = load_user_grants(uid, force_reload=True)
    grants[plan_id] = {"granted_at": now, "expires_at": expires_at, "expired_at": 0, "days": days}
    if plan_id == "ONLINE_VIP_PLAN":
        add_premium(uid)
        set_config(f"vip_time_{uid}", str(now))
        set_config(f"vip_viewer_{uid}", "1")

    save_user_grants(uid, grants)
    record_approval_ledger(uid, plan_id, expires_at=expires_at, days=days)
    return expires_at


def _clear_pending_state(uid):
    uid = int(uid)
    try:
        remove_pending(uid)
    except Exception:
        pass
    set_config(f"pending_active_{uid}", "0")
    set_config(f"pending_type_{uid}", "")
    user_pending_folder.pop(uid, None)
    for key in [k for k in list(user_dl_awaiting_ss) if k[1] == uid]:
        user_dl_awaiting_ss.discard(key)


def _has_real_pending_request(uid):
    uid = int(uid)
    try:
        pending = get_pending() or []
        for item in pending:
            raw_uid = item.get("user_id") if isinstance(item, dict) else item
            if str(raw_uid).isdigit() and int(raw_uid) == uid:
                return True
    except Exception:
        pass
    if str(get_config(f"pending_active_{uid}") or "").strip() == "1":
        set_config(f"pending_active_{uid}", "0")
    return False


def _notify_user_access_revoked(uid, plan_id="ALL"):
    pname = "ALL PLANS & PASSES" if plan_id == "ALL" else get_plan_display_name(plan_id)
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    if plan_id != "ALL":
        kb.add(telebot.types.InlineKeyboardButton("💳 Renew / Buy Plan", callback_data=_make_pay_cb("buy_plan", uid, plan_id)))
    kb.add(telebot.types.InlineKeyboardButton("📦 All Plans & Bundles", callback_data="plans_menu"))
    kb.add(telebot.types.InlineKeyboardButton("🏠 Main Menu", callback_data="go_home"))
    try:
        bot.send_message(
            int(uid),
            "<b>🚫 ACCESS DENIED / REVOKED</b>\n"
            f"• <b>Status:</b> Admin ne aapka <b>{html.escape(pname)}</b> access revoke kar diya hai.\n"
            "• <i>Downloads &amp; folder access band kar diye gaye hain. Dobara access ke liye neeche se plan lein.</i>",
            reply_markup=kb,
            parse_mode="HTML",
        )
    except Exception:
        pass


def revoke_plan_access(uid, plan_id="ALL", notify_user=True):
    uid = int(uid)
    grants = load_user_grants(uid, force_reload=True)
    now = time.time()

    if plan_id == "ALL":
        for pid in list(grants.keys()):
            grants[pid]["expires_at"] = now
            grants[pid]["expired_at"] = now
            grants[pid]["revoked"] = True
        save_user_grants(uid, grants)
        remove_premium(uid)
        set_config(f"vip_time_{uid}", "None")
        set_config(f"vip_viewer_{uid}", "0")
        for f in get_cached_folders():
            revoke_folder_access_db(uid, f)
            set_config(f"folder_time_{uid}_{f}", "None")
            set_config(_folder_fwd_key(uid, f), "0")
        _clear_pending_state(uid)
        if notify_user:
            _notify_user_access_revoked(uid, "ALL")
        return

    if is_folder_fwd_pass_id(plan_id) or is_folder_pass_id(plan_id):
        resolved = _resolve_folder_name(folder_from_pass_id(plan_id))
        revoke_folder_access_db(uid, resolved)
        set_config(f"folder_time_{uid}_{resolved}", "None")
        set_config(_folder_fwd_key(uid, resolved), "0")
        for k in (
            make_folder_pass_id(resolved),
            _folder_fwd_grant_key(resolved),
            f"{FOLDER_PASS_PREFIX}{_normalize_key(resolved)}",
            plan_id,
        ):
            if k in grants:
                grants[k]["expires_at"] = now
                grants[k]["expired_at"] = now
                grants[k]["revoked"] = True
        save_user_grants(uid, grants)
        if notify_user:
            _notify_user_access_revoked(uid, plan_id)
        return

    if plan_id in grants:
        grants[plan_id]["expires_at"] = now
        grants[plan_id]["expired_at"] = now
        grants[plan_id]["revoked"] = True
    if plan_id == "ONLINE_VIP_PLAN":
        remove_premium(uid)
        set_config(f"vip_time_{uid}", "None")
        set_config(f"vip_viewer_{uid}", "0")
    save_user_grants(uid, grants)
    if notify_user:
        _notify_user_access_revoked(uid, plan_id)


def _primary_admin_id():
    if not ADMIN_ID:
        return None
    return str(ADMIN_ID).split(",")[0].strip()


def _build_admin_payment_kb(uid, pid):
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("✅ Approve Payment", callback_data=_make_pay_cb("adm_app", uid, pid)),
        telebot.types.InlineKeyboardButton("❌ Reject Payment", callback_data=_make_pay_cb("adm_rej", uid, pid)),
        telebot.types.InlineKeyboardButton("🔍 User Profile", callback_data=f"adm_ud_{int(uid)}"),
        telebot.types.InlineKeyboardButton("🚫 Revoke Access", callback_data=_make_pay_cb("adm_rev", uid, pid)),
    )
    return kb


def _mark_admin_payment_msg_status(call, status_text, uid, pid, is_final=False):
    msg = call.message
    if not msg:
        return
    base_caption = (msg.caption or "").strip()
    stamp = datetime.datetime.now().strftime("%d %b, %I:%M %p")
    status_line = f"<b>{html.escape(status_text)}</b> • <i>{html.escape(stamp)}</i>"
    new_caption = f"{base_caption}\n\n{status_line}" if base_caption else status_line

    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    if is_final:
        kb.add(
            telebot.types.InlineKeyboardButton("🔍 User Profile", callback_data=f"adm_ud_{int(uid)}"),
            telebot.types.InlineKeyboardButton("🚫 Revoke All Access", callback_data=_make_pay_cb("adm_rev", uid, "ALL")),
        )
    else:
        kb.add(
            telebot.types.InlineKeyboardButton("🔍 User Profile", callback_data=f"adm_ud_{int(uid)}"),
            telebot.types.InlineKeyboardButton("🚫 Revoke Access", callback_data=_make_pay_cb("adm_rev", uid, pid)),
        )
    try:
        bot.edit_message_caption(
            caption=new_caption,
            chat_id=msg.chat.id,
            message_id=msg.message_id,
            reply_markup=kb,
            parse_mode="HTML",
        )
    except Exception:
        try:
            bot.edit_message_reply_markup(
                chat_id=msg.chat.id,
                message_id=msg.message_id,
                reply_markup=kb,
            )
        except Exception:
            pass


def notify_admin_payment_request(uid, pid, file_id):
    target_admin = _primary_admin_id()
    if not target_admin:
        return
    price, _, _ = get_effective_plan_price(uid, pid)
    pname = get_plan_display_name(pid)
    try:
        bot.send_photo(
            target_admin,
            file_id,
            caption=(
                f"<b>📩 PAYMENT SCREENSHOT</b>\n"
                f"• <b>User:</b> {get_user_display_label(uid)}\n"
                f"• <b>Plan:</b> <b>{html.escape(pname)}</b> (<code>{html.escape(pid)}</code>)\n"
                f"• <b>Amount:</b> ₹{html.escape(str(price))}"
            ),
            reply_markup=_build_admin_payment_kb(uid, pid),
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


def build_screenshot_received_message(uid, pid, already_pending=False):
    pname = get_plan_display_name(pid)
    price, _, _ = get_effective_plan_price(uid, pid)

    if is_folder_pass_id(pid) or is_folder_fwd_pass_id(pid):
        fname = folder_from_pass_id(pid)
        access_line = (
            f"<b>Verify hote hi {html.escape(fname)} folder ka Forward &amp; Gallery Save pass unlock ho jayega.</b>"
        )
    else:
        access_line = f"<b>Verify hote hi {html.escape(pname)} ka access mil jayega.</b>"

    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(telebot.types.InlineKeyboardButton("🏠 Main Menu", callback_data="go_home"))

    if already_pending:
        text = (
            "<b>⏳ AAPKA SCREENSHOT PEHLE SE REVIEW ME HAI</b>\n"
            f"<b>📦 {html.escape(pname)} • ₹{html.escape(str(price))}</b>\n"
            "<b>Admin check kar raha hai, dubara screenshot na bhejein.</b>"
        )
    else:
        text = (
            "<b>📩 SCREENSHOT RECEIVED</b>\n"
            f"<b>📦 {html.escape(pname)} • ₹{html.escape(str(price))}</b>\n"
            "<b>Request under review hai — admin check kar raha hai.</b>\n"
            f"{access_line}"
        )
    return text, kb


def build_access_choice_message(uid, pid="ONLINE_VIP_PLAN", folder=None):
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)

    if folder:
        fname = _resolve_folder_name(folder)
        idx = _folder_index(fname)
        fprice = get_folder_pass_price(fname, "49")
        text = (
            "<b>🔒 ACCESS NAHI HAI — FOLDER LOCKED</b>\n"
            f"• <b>Folder:</b> {html.escape(fname)} • <b>Pass: ₹{html.escape(str(fprice))}</b>\n"
            "<i>Unlock karne ke liye neeche se option chunein:</i>"
        )
        if idx >= 0:
            kb.add(
                telebot.types.InlineKeyboardButton(
                    f"📂 Buy {fname} Pass (₹{fprice})",
                    callback_data=f"fp_buy_{idx}",
                )
            )
        kb.add(
            telebot.types.InlineKeyboardButton("📦 All Plans & Bundles", callback_data="plans_menu"),
            telebot.types.InlineKeyboardButton("📥 Try Download / VIP", callback_data="quick_download"),
            telebot.types.InlineKeyboardButton("🏠 Main Menu", callback_data="go_home"),
        )
        return text, kb

    pname = get_plan_display_name(pid)
    price, _, _ = get_effective_plan_price(uid, pid)
    text = (
        "<b>🔒 ACCESS NAHI HAI</b>\n"
        f"• <b>{html.escape(pname)}</b> • <b>₹{html.escape(str(price))}</b>\n"
        "<i>Aage badhne ke liye option chunein:</i>"
    )
    kb.add(
        telebot.types.InlineKeyboardButton("💳 I Have Paid (Screenshot)", callback_data="dl_i_have_paid"),
        telebot.types.InlineKeyboardButton("📦 All Plans & Bundles", callback_data="plans_menu"),
        telebot.types.InlineKeyboardButton("📂 Folder Passes", callback_data="fp_menu"),
        telebot.types.InlineKeyboardButton("🏠 Main Menu", callback_data="go_home"),
    )
    return text, kb


# ================= SAFE STARTUP SYNC & EXPIRY WORKER =================
def sync_existing_folder_passes_for_user(uid):
    uid = int(uid)
    now = time.time()
    grants = load_user_grants(uid, force_reload=True)
    changed = False
    for f in get_cached_folders():
        ft = str(get_config(f"folder_time_{uid}_{f}") or "").strip().lower()
        try:
            has_ft = float(ft) > 0
        except Exception:
            has_ft = False
        try:
            in_db = bool(has_folder_access_db(uid, f))
        except Exception:
            in_db = False
        pid = make_folder_pass_id(f)
        if (has_ft or in_db) and pid not in grants:
            grants[pid] = {"granted_at": now, "expires_at": 0, "expired_at": 0, "days": 0}
            changed = True
    if changed:
        save_user_grants(uid, grants)


def run_safe_folder_pass_cleanup_once():
    marker = "safe_folder_pass_cleanup_v3_done"
    if str(get_config(marker) or "") == "1":
        return
    now = time.time()
    users = get_cached_users(force_reload=True)
    cleaned = 0
    for uid in users[:MAX_STATS_SCAN_USERS]:
        sync_existing_folder_passes_for_user(uid)
        grants = load_user_grants(uid, force_reload=True)
        if not isinstance(grants, dict):
            grants = {}
        changed = False
        for k, info in list(grants.items()):
            if not (is_folder_pass_id(k) or is_folder_fwd_pass_id(k)):
                continue
            info = info or {}
            granted_at = float(info.get("granted_at") or 0)
            expires_at = float(info.get("expires_at") or 0)
            fname = _resolve_folder_name(folder_from_pass_id(k))
            ft = str(get_config(f"folder_time_{uid}_{fname}") or "").strip().lower()
            try:
                has_valid_ft = float(ft) > 0
            except Exception:
                has_valid_ft = False
            if granted_at <= 0 and expires_at <= 0 and not has_valid_ft:
                info["expires_at"] = now
                info["expired_at"] = now
                grants[k] = info
                changed = True
                try:
                    revoke_folder_access_db(uid, fname)
                except Exception:
                    pass
                set_config(_folder_fwd_key(uid, fname), "0")

        if changed:
            save_user_grants(uid, grants)
            cleaned += 1
    set_config(marker, "1")
    print(f"Safe folder pass cleanup v3 done: {cleaned} users synced/cleaned.")


def auto_fix_old_users_timestamp():
    global _stats_computing
    try:
        seed_existing_videos_and_folders_into_plans()
        run_safe_folder_pass_cleanup_once()
        get_cached_users(force_reload=True)
        with _lock:
            _stats_computing = True
        _compute_user_stats_bg(force_reload=True)
    except Exception as e:
        print("Auto-Fixer Error:", e)
        with _lock:
            _stats_computing = False


threading.Thread(target=auto_fix_old_users_timestamp, daemon=True).start()


def _send_auto_renew_offer(uid, pid, reason_label):
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        telebot.types.InlineKeyboardButton("💳 Buy / Renew Now", callback_data=_make_pay_cb("buy_plan", uid, pid)),
        telebot.types.InlineKeyboardButton("📦 All Plans & Bundles", callback_data="plans_menu"),
    )
    bot.send_message(
        uid,
        f"<b>⏳ {html.escape(reason_label)}</b>\n"
        f"Plan <code>{html.escape(pid)}</code> renew karne ke liye neeche button dabayein.",
        reply_markup=kb,
        parse_mode="HTML",
    )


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

            for uid in get_cached_users()[:300]:
                grants = load_user_grants(uid)
                for pid, info in (grants or {}).items():
                    exp = float((info or {}).get("expires_at") or 0)
                    if exp <= 0:
                        continue
                    rem = exp - now
                    last_warn = float(get_config(f"renew_warn_{uid}_{pid}") or 0)
                    if 0 < rem <= EXPIRY_WARN_SECONDS and (now - last_warn) > 86400:
                        try:
                            _send_auto_renew_offer(uid, pid, "PLAN EXPIRY OFFER")
                            set_config(f"renew_warn_{uid}_{pid}", str(now))
                        except Exception:
                            pass
                    elif rem <= 0 and float((info or {}).get("expired_at") or 0) == 0:
                        last_exp_msg = float(get_config(f"renew_exp_{uid}_{pid}") or 0)
                        if (now - last_exp_msg) > 86400:
                            try:
                                _send_auto_renew_offer(uid, pid, "PLAN EXPIRED — RENEW NOW")
                                set_config(f"renew_exp_{uid}_{pid}", str(now))
                            except Exception:
                                pass
        except Exception as e:
            print("Expiry worker error:", e)
        time.sleep(120)


threading.Thread(target=expiry_worker, daemon=True).start()


# ================= HELPER FUNCTIONS & USER NAME FALLBACK =================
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


def get_user_meta(uid):
    uid = int(uid)
    raw = get_config(f"user_meta_{uid}")
    if raw:
        try:
            meta = json.loads(raw)
            if isinstance(meta, dict):
                return meta
        except Exception:
            pass
    return {}


def get_user_username(uid):
    return (get_user_meta(uid).get("username") or "").strip().lstrip("@")


def get_user_name_label(uid):
    uid = int(uid)
    meta = get_user_meta(uid)
    uname = (meta.get("username") or "").strip().lstrip("@")
    if uname:
        return f"@{uname}"
    full_name = (meta.get("name") or "").strip()
    if full_name:
        return full_name
    return f"User#{uid}"


def get_user_chat_url(uid):
    uname = get_user_username(uid)
    if uname:
        return f"https://t.me/{uname}"
    return f"tg://user?id={int(uid)}"


def get_user_display_label(uid):
    uid = int(uid)
    label = get_user_name_label(uid)
    chat_url = get_user_chat_url(uid)
    return f"<code>{uid}</code> • <a href=\"{html.escape(chat_url)}\"><b>{html.escape(label)}</b></a>"


def get_plan_display_name(pid, plans=None):
    if plans is None:
        plans = load_plans()
    if is_folder_fwd_pass_id(pid) or is_folder_pass_id(pid):
        return f"{folder_from_pass_id(pid)} Pass"
    p = (plans or {}).get(pid) or {}
    saved_name = str(p.get("name") or "").strip()
    if saved_name:
        return saved_name
    if is_premium_plan_id(pid):
        return (get_config("premium_plan_name") or DEFAULT_PREMIUM_NAME).strip()
    if pid in {"ONLINE_VIP_PLAN", "ONLINE_MAIN_VIP", "VIP"}:
        return (get_config("vip_plan_name") or DEFAULT_VIP_NAME).strip()
    return str(pid).strip()


def _resolve_user_id_query(raw_query):
    q = (raw_query or "").strip()
    if not q:
        return None
    if q.isdigit():
        return int(q)
    target = q.lstrip("@").strip().lower()
    for uid in get_cached_users()[:MAX_STATS_SCAN_USERS]:
        meta = get_user_meta(uid)
        uname = (meta.get("username") or "").lstrip("@").strip().lower()
        name = (meta.get("name") or "").strip().lower()
        if (uname and uname == target) or (name and name == target):
            return int(uid)
    return None


def _format_tenure(granted_at, now=None):
    if now is None:
        now = time.time()
    ts = float(granted_at or 0)
    if ts <= 0:
        return "N/A"
    elapsed = max(0.0, now - ts)
    days = int(elapsed // 86400)
    hours = int((elapsed % 86400) // 3600)
    return f"{days}d {hours}h"


def _build_user_detail_card(uid):
    uid = int(uid)
    now = time.time()
    folders = get_cached_folders()
    plans = load_plans()
    active_grants = get_active_grants(uid, now)

    lines = [
        "<b>🔍 User Profile</b>",
        f"• <b>User:</b> {get_user_display_label(uid)}",
        f"• <b>Chat:</b> <a href=\"{html.escape(get_user_chat_url(uid))}\">Open DM</a>",
        "",
        "<b>📦 Active Plans &amp; Passes</b>",
    ]
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    if active_grants:
        for pid, info in active_grants.items():
            exp = float(info.get("expires_at") or 0)
            granted_at = float(info.get("granted_at") or 0)
            pname = get_plan_display_name(pid, plans)
            grant_date = (
                datetime.datetime.fromtimestamp(granted_at).strftime("%d %b %Y, %I:%M %p")
                if granted_at > 0
                else "N/A"
            )
            exp_txt = "LIFETIME" if exp == 0 else format_expiry_text(exp)
            lines.append(
                f"  • <b>{html.escape(pname)}</b> (<code>{html.escape(pid)}</code>)\n"
                f"    Granted: <b>{html.escape(grant_date)}</b> • Tenure: <b>{html.escape(_format_tenure(granted_at, now))}</b>\n"
                f"    Expiry: <b>{html.escape(exp_txt)}</b>"
            )
            kb.add(telebot.types.InlineKeyboardButton(f"🚫 Revoke {pname[:16]}", callback_data=_make_pay_cb("adm_rev", uid, pid)))
    else:
        lines.append("  • <i>Koi active plan nahi hai.</i>")

    unlocked = [f for f in folders if has_any_folder_access(uid, f, now)]
    if unlocked:
        lines.append("")
        lines.append("<b>📂 Unlocked Folders:</b> " + ", ".join(f"<code>{html.escape(f)}</code>" for f in unlocked))

    kb.add(
        telebot.types.InlineKeyboardButton("🔍 Find Another User", callback_data="adm_fu_home"),
        telebot.types.InlineKeyboardButton("🚫 Revoke All Access", callback_data=_make_pay_cb("adm_rev", uid, "ALL")),
    )
    kb.add(telebot.types.InlineKeyboardButton("📊 User Stats & Revenue", callback_data="adm_plan_stats_btn"))
    return "\n".join(lines), kb


# ================= STATS & PLAN USERS ENGINE =================
def _grant_is_active(info, now):
    if info is None:
        return False
    if isinstance(info, bool):
        return info
    if isinstance(info, (int, float)):
        return float(info) == 0 or float(info) > now
    if isinstance(info, dict):
        return _is_grant_record_valid(info, now)
    return False


def _collect_user_access_signals(uid, now, folders):
    uid = int(uid)
    grants = load_user_grants(uid)
    active_keys = set()
    for k, info in (grants or {}).items():
        if _grant_is_active(info, now):
            active_keys.add(str(k))

    is_vip_29 = has_vip_download_access(uid, now)

    fp_folders = set()
    for k in list(active_keys):
        if is_folder_fwd_pass_id(k) or is_folder_pass_id(k):
            fp_folders.add(_resolve_folder_name(folder_from_pass_id(k)))
        elif _normalize_key(k).startswith("folder_pass_"):
            fp_folders.add(_resolve_folder_name(k.split("_", 2)[-1]))

    for f in folders:
        resolved = _resolve_folder_name(f)
        if has_any_folder_access(uid, resolved, now):
            fp_folders.add(resolved)

    expiring_soon = False
    for k, info in (grants or {}).items():
        if isinstance(info, dict):
            exp = float(info.get("expires_at") or 0)
            if 0 < (exp - now) <= EXPIRY_WARN_SECONDS:
                expiring_soon = True
                break

    plan_members = {}
    if is_vip_29:
        plan_members.setdefault("ONLINE_VIP_PLAN", set()).add(uid)

    for k in active_keys:
        norm_k = _normalize_key(k)
        if norm_k in {_normalize_key(x) for x in VIP_ALIAS_KEYS}:
            plan_members.setdefault("ONLINE_VIP_PLAN", set()).add(uid)
        elif is_folder_fwd_pass_id(k) or is_folder_pass_id(k):
            fname = _resolve_folder_name(folder_from_pass_id(k))
            plan_members.setdefault(make_folder_pass_id(fname), set()).add(uid)
        else:
            plan_members.setdefault(k, set()).add(uid)

    for fn in fp_folders:
        plan_members.setdefault(make_folder_pass_id(fn), set()).add(uid)

    return is_vip_29, fp_folders, expiring_soon, plan_members


def _compute_user_stats_bg(force_reload=False):
    global _stats_computing
    try:
        now = time.time()
        users = get_cached_users(force_reload=force_reload)
        folders = get_cached_folders(force_reload=False)
        scanned = users[:MAX_STATS_SCAN_USERS]

        vip_users = set()
        folder_pass_users = set()
        folder_breakdown = {}
        buyers = set()
        non_buyers = set()
        expiring_users = set()
        plan_users_map = {}
        total_active_plans = 0

        for uid in scanned:
            is_vip_29, fp_folders, expiring_soon, plan_members = _collect_user_access_signals(uid, now, folders)
            has_any = is_vip_29 or bool(fp_folders) or bool(plan_members)
            if is_vip_29:
                vip_users.add(uid)
            if fp_folders:
                folder_pass_users.add(uid)
                for fn in fp_folders:
                    folder_breakdown.setdefault(fn, set()).add(uid)
            if expiring_soon:
                expiring_users.add(uid)
            if has_any:
                buyers.add(uid)
            else:
                non_buyers.add(uid)
            for pid, p_uids in plan_members.items():
                plan_users_map.setdefault(pid, set()).update(p_uids)
                total_active_plans += len(p_uids)

        ledger = load_approval_ledger()
        date_counts = {}
        for entry in ledger:
            d = str((entry or {}).get("date") or "")
            if d:
                date_counts[d] = date_counts.get(d, 0) + 1

        revenue = get_total_revenue()
        if revenue <= 0:
            vip_price = float(str(get_config("price") or "29").strip() or "29")
            fp_price = float(str(get_config("folder_price_default") or "49").strip() or "49")
            revenue = (len(vip_users) * vip_price) + (sum(len(v) for v in folder_breakdown.values()) * fp_price)

        snap = {
            "total_users": len(users),
            "scanned_users": len(scanned),
            "all_users": users,
            "buyers": sorted(buyers),
            "non_buyers": sorted(non_buyers),
            "expiring_users": sorted(expiring_users),
            "vip_users": sorted(vip_users),
            "folder_pass_users": sorted(folder_pass_users),
            "folder_breakdown": {k: sorted(v) for k, v in folder_breakdown.items()},
            "plan_users_map": {k: sorted(v) for k, v in plan_users_map.items()},
            "total_active_plans": total_active_plans,
            "total_approvals_logged": len(ledger),
            "date_counts": dict(sorted(date_counts.items(), reverse=True)[:7]),
            "revenue": revenue,
            "ready": True,
        }
        with _lock:
            _stats_cache["data"] = snap
            _stats_cache["ts"] = time.time()
    except Exception as e:
        print("STATS_BG_ERR:", repr(e))
        traceback.print_exc()
    finally:
        with _lock:
            _stats_computing = False


def _get_stats_or_start_bg(force_reload=False):
    global _stats_computing
    now = time.time()
    with _lock:
        data = _stats_cache.get("data")
        fresh = data is not None and (now - _stats_cache["ts"]) < _STATS_CACHE_TTL
        should_spawn = False
        if data and not force_reload:
            if not fresh and not _stats_computing:
                _stats_computing = True
                should_spawn = True
        elif not _stats_computing:
            _stats_computing = True
            should_spawn = True

    if should_spawn:
        threading.Thread(target=_compute_user_stats_bg, args=(force_reload,), daemon=True).start()

    if data and not force_reload:
        return data

    users = get_cached_users(force_reload=False)
    return {
        "total_users": len(users),
        "scanned_users": 0,
        "all_users": users,
        "buyers": [],
        "non_buyers": [],
        "expiring_users": [],
        "vip_users": [],
        "folder_pass_users": [],
        "folder_breakdown": {},
        "plan_users_map": {},
        "total_active_plans": 0,
        "total_approvals_logged": len(load_approval_ledger()),
        "date_counts": {},
        "revenue": get_total_revenue(),
        "ready": False,
    }


def _build_user_stats_home(force_reload=False):
    snap = _get_stats_or_start_bg(force_reload=force_reload)
    total = snap["total_users"]
    buyers = snap["buyers"]
    non_buyers = snap["non_buyers"]
    expiring = snap["expiring_users"]
    vip_users = snap["vip_users"]
    fp_users = snap["folder_pass_users"]
    folder_breakdown = snap.get("folder_breakdown") or {}
    date_counts = snap.get("date_counts") or {}
    revenue = snap.get("revenue", 0.0)
    ready = snap.get("ready", False)

    fp_detail = ""
    if folder_breakdown:
        parts = [f"<code>{html.escape(k)}</code>: <b>{len(v)}</b>" for k, v in sorted(folder_breakdown.items())]
        fp_detail = "\n• Passes: " + ", ".join(parts)

    date_detail = ""
    if date_counts:
        d_parts = [f"<code>{html.escape(d)}</code>: <b>{c}</b>" for d, c in list(date_counts.items())[:4]]
        date_detail = "\n• Approvals: " + ", ".join(d_parts)

    vip_label = get_plan_display_name("ONLINE_VIP_PLAN")
    lines = [
        "<b>📊 User Stats &amp; Revenue</b>",
        f"• Users: <b>{total}</b> • Buyers: <b>{len(buyers) if ready else '…'}</b> • Non-Buyers: <b>{len(non_buyers) if ready else '…'}</b>",
        f"• Active Grants: <b>{snap.get('total_active_plans', 0)}</b> • Logs: <b>{snap.get('total_approvals_logged', 0)}</b>",
        f"• {html.escape(vip_label)}: <b>{len(vip_users)}</b> • Folder Passes: <b>{len(fp_users)}</b> • Expiring: <b>{len(expiring)}</b>",
        f"• Revenue: <b>₹{revenue:,.0f}</b>{fp_detail}{date_detail}",
    ]
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton(f"👥 All Users ({total})", callback_data=f"adm_st_list_{_short_key(_stats_bucket_keys, 'ALL')}_0"),
        telebot.types.InlineKeyboardButton(f"✅ Buyers ({len(buyers)})", callback_data=f"adm_st_list_{_short_key(_stats_bucket_keys, 'BUYERS')}_0"),
        telebot.types.InlineKeyboardButton(f"❌ Non-Buyers ({len(non_buyers)})", callback_data=f"adm_st_list_{_short_key(_stats_bucket_keys, 'NON_BUYERS')}_0"),
        telebot.types.InlineKeyboardButton(f"📂 Folder Passes ({len(fp_users)})", callback_data=f"adm_st_list_{_short_key(_stats_bucket_keys, 'FP')}_0"),
        telebot.types.InlineKeyboardButton(f"👑 {vip_label} ({len(vip_users)})", callback_data=f"adm_st_list_{_short_key(_stats_bucket_keys, 'VIP')}_0"),
        telebot.types.InlineKeyboardButton(f"⏳ Expiring ({len(expiring)})", callback_data=f"adm_st_list_{_short_key(_stats_bucket_keys, 'EXPIRING')}_0"),
    )
    kb.row(
        telebot.types.InlineKeyboardButton("📦 Plan Users & Subscribers", callback_data="adm_pu_home"),
        telebot.types.InlineKeyboardButton("🔍 Find User Profile", callback_data="adm_fu_home"),
    )
    kb.row(
        telebot.types.InlineKeyboardButton("🔄 Sync Stats", callback_data="adm_stats_rf"),
        telebot.types.InlineKeyboardButton("🛠 Admin Panel", callback_data="adm_panel_home"),
    )
    return "\n".join(lines), kb


def _build_stats_user_page(bucket, page=0, force_reload=False):
    snap = _get_stats_or_start_bg(force_reload=force_reload)
    plans = load_plans()
    vip_label = get_plan_display_name("ONLINE_VIP_PLAN", plans).upper()
    mapping = {
        "ALL": ("👥 ALL USERS", snap["all_users"]),
        "BUYERS": ("✅ BUYERS", snap["buyers"]),
        "NON_BUYERS": ("❌ NON-BUYERS", snap["non_buyers"]),
        "EXPIRING": ("⏳ EXPIRING SOON", snap["expiring_users"]),
        "VIP": (f"👑 {vip_label}", snap["vip_users"]),
        "FP": ("📂 FOLDER PASSES", snap["folder_pass_users"]),
    }
    title, uid_list = mapping.get(bucket, ("👥 ALL USERS", snap["all_users"]))

    total = len(uid_list)
    total_pages = max(1, (total + USERS_PAGE_SIZE - 1) // USERS_PAGE_SIZE)
    page = max(0, min(int(page), total_pages - 1))
    start = page * USERS_PAGE_SIZE
    chunk = uid_list[start : start + USERS_PAGE_SIZE]

    lines = [f"<b>{html.escape(title)}</b> • Page <b>{page + 1}/{total_pages}</b> (<b>{total}</b>)", ""]
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    if not chunk:
        lines.append("<i>Is list me koi user nahi hai.</i>")
    else:
        for idx, u in enumerate(chunk, start=start + 1):
            active_grants = get_active_grants(u)
            names = [get_plan_display_name(p, plans) for p in list(active_grants.keys())[:3]]
            plans_txt = ", ".join(names) if names else "None"
            dates = [
                datetime.datetime.fromtimestamp(float(v.get("granted_at") or 0)).strftime("%d %b")
                for v in active_grants.values()
                if float((v or {}).get("granted_at") or 0) > 0
            ]
            date_txt = f" • {', '.join(dates[:2])}" if dates else ""
            lines.append(f"{idx}. {get_user_display_label(u)}\n   <code>{html.escape(plans_txt)}{html.escape(date_txt)}</code>")
            kb.add(
                telebot.types.InlineKeyboardButton(f"🔍 Profile #{idx}", callback_data=f"adm_ud_{u}"),
                telebot.types.InlineKeyboardButton(f"🚫 Revoke #{idx}", callback_data=_make_pay_cb("adm_rev", u, "ALL")),
            )

    bkey = _short_key(_stats_bucket_keys, bucket)
    nav = []
    if page > 0:
        nav.append(telebot.types.InlineKeyboardButton("◀️ Prev Page", callback_data=f"adm_st_list_{bkey}_{page - 1}"))
    nav.append(telebot.types.InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
    if page + 1 < total_pages:
        nav.append(telebot.types.InlineKeyboardButton("Next Page ▶️", callback_data=f"adm_st_list_{bkey}_{page + 1}"))
    kb.row(*nav)
    kb.row(
        telebot.types.InlineKeyboardButton("📊 User Stats", callback_data="adm_plan_stats_btn"),
        telebot.types.InlineKeyboardButton("🛠 Admin Panel", callback_data="adm_panel_home"),
    )
    return "\n".join(lines), kb


def _build_plan_users_home(force_reload=False):
    snap = _get_stats_or_start_bg(force_reload=force_reload)
    plans = load_plans()
    plan_users_map = snap.get("plan_users_map") or {}
    folder_breakdown = snap.get("folder_breakdown") or {}
    date_counts = snap.get("date_counts") or {}

    buyers_cnt = len(snap.get("buyers") or [])
    non_buyers_cnt = len(snap.get("non_buyers") or [])
    fp_total_cnt = len(snap.get("folder_pass_users") or [])
    active_plan_rows = sum(1 for v in plan_users_map.values() if len(v) > 0)

    date_line = ""
    if date_counts:
        d_txt = ", ".join(f"{d} ({c})" for d, c in list(date_counts.items())[:3])
        date_line = f"\n• Recent: <b>{html.escape(d_txt)}</b>"

    lines = [
        "<b>📦 Plan Users &amp; Subscribers</b>",
        f"• Total: <b>{snap['total_users']}</b> • Buyers: <b>{buyers_cnt}</b> • Non-Buyers: <b>{non_buyers_cnt}</b>",
        f"• Active Plans: <b>{active_plan_rows}</b> • Pass Users: <b>{fp_total_cnt}</b>{date_line}",
    ]
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton(f"👥 All Users ({snap['total_users']})", callback_data=f"adm_st_list_{_short_key(_stats_bucket_keys, 'ALL')}_0"),
        telebot.types.InlineKeyboardButton(f"✅ Buyers ({buyers_cnt})", callback_data=f"adm_st_list_{_short_key(_stats_bucket_keys, 'BUYERS')}_0"),
        telebot.types.InlineKeyboardButton(f"❌ Non-Buyers ({non_buyers_cnt})", callback_data=f"adm_st_list_{_short_key(_stats_bucket_keys, 'NON_BUYERS')}_0"),
        telebot.types.InlineKeyboardButton(f"📂 Folder Passes ({fp_total_cnt})", callback_data=f"adm_st_list_{_short_key(_stats_bucket_keys, 'FP')}_0"),
    )

    ordered_pids = ["ONLINE_VIP_PLAN"]
    for pid in plans.keys():
        if pid not in ordered_pids:
            ordered_pids.append(pid)
    for fname in sorted(folder_breakdown.keys()):
        fpid = make_folder_pass_id(fname)
        if fpid not in ordered_pids:
            ordered_pids.append(fpid)
    for pid in plan_users_map.keys():
        if pid not in ordered_pids:
            ordered_pids.append(pid)

    for pid in ordered_pids:
        cnt = len(plan_users_map.get(pid) or [])
        if pid not in plans and not is_folder_pass_id(pid) and cnt == 0:
            continue
        pname = get_plan_display_name(pid, plans)
        pkey = _short_key(_plan_user_keys, pid)
        icon = "📂" if (is_folder_pass_id(pid) or is_folder_fwd_pass_id(pid)) else "📦"
        kb.add(telebot.types.InlineKeyboardButton(f"{icon} {pname} ({cnt})", callback_data=f"adm_pu_plan_{pkey}_0"))

    kb.row(
        telebot.types.InlineKeyboardButton("🔄 Sync Subscribers", callback_data="adm_pu_sync"),
        telebot.types.InlineKeyboardButton("🛠 Admin Panel", callback_data="adm_panel_home"),
    )
    return "\n".join(lines), kb


def _build_plan_users_page(pid, page=0, force_reload=False):
    snap = _get_stats_or_start_bg(force_reload=force_reload)
    plans = load_plans()
    uid_list = list((snap.get("plan_users_map") or {}).get(pid) or [])
    pname = get_plan_display_name(pid, plans)

    total = len(uid_list)
    total_pages = max(1, (total + USERS_PAGE_SIZE - 1) // USERS_PAGE_SIZE)
    page = max(0, min(int(page), total_pages - 1))
    start = page * USERS_PAGE_SIZE
    chunk = uid_list[start : start + USERS_PAGE_SIZE]

    lines = [f"<b>📦 {html.escape(pname)}</b> • Page <b>{page + 1}/{total_pages}</b> (<b>{total}</b>)", ""]
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    for idx, u in enumerate(chunk, start=start + 1):
        grants = load_user_grants(u)
        info = grants.get(pid) or {}
        granted_at = float(info.get("granted_at") or 0)
        exp = float(info.get("expires_at") or 0)
        grant_txt = datetime.datetime.fromtimestamp(granted_at).strftime("%d %b %Y") if granted_at > 0 else "N/A"
        exp_txt = "LIFETIME" if exp == 0 else format_expiry_text(exp)
        lines.append(f"{idx}. {get_user_display_label(u)}\n   <code>{grant_txt} • {exp_txt}</code>")
        kb.add(
            telebot.types.InlineKeyboardButton(f"🔍 Profile #{idx}", callback_data=f"adm_ud_{u}"),
            telebot.types.InlineKeyboardButton(f"🚫 Revoke #{idx}", callback_data=_make_pay_cb("adm_rev", u, pid)),
        )
    if not chunk:
        lines.append("<i>Is plan me koi active user nahi hai.</i>")

    pkey = _short_key(_plan_user_keys, pid)
    nav = []
    if page > 0:
        nav.append(telebot.types.InlineKeyboardButton("◀️ Prev Page", callback_data=f"adm_pu_plan_{pkey}_{page - 1}"))
    nav.append(telebot.types.InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
    if page + 1 < total_pages:
        nav.append(telebot.types.InlineKeyboardButton("Next Page ▶️", callback_data=f"adm_pu_plan_{pkey}_{page + 1}"))
    kb.row(*nav)
    kb.row(
        telebot.types.InlineKeyboardButton("📦 Plan Users", callback_data="adm_pu_home"),
        telebot.types.InlineKeyboardButton("📊 User Stats", callback_data="adm_plan_stats_btn"),
    )
    return "\n".join(lines), kb


# ================= FULL ADMIN PANEL & VAULT MANAGER =================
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
    pending_cnt = 0
    try:
        pending_cnt = len(get_pending() or [])
    except Exception:
        pass
    req_label = f"📩 Pending Requests ({pending_cnt})" if pending_cnt else "📩 Pending Requests"

    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        telebot.types.InlineKeyboardButton("📊 User Stats & Revenue", callback_data="adm_plan_stats_btn"),
        telebot.types.InlineKeyboardButton("📦 Plan Users & Subscribers", callback_data="adm_pu_home"),
        telebot.types.InlineKeyboardButton("🔍 Find User Profile", callback_data="adm_fu_home"),
        telebot.types.InlineKeyboardButton("📢 Broadcast Center", callback_data="adm_bc_home"),
        telebot.types.InlineKeyboardButton("🗄 Vault & Media Manager", callback_data="adm_vault_home"),
        telebot.types.InlineKeyboardButton("📂 Folder & Pass Manager", callback_data="adm_folders_menu"),
        telebot.types.InlineKeyboardButton("🛠 Plans & Pricing Manager", callback_data="adm_plans_menu"),
        telebot.types.InlineKeyboardButton(req_label, callback_data="adm_panel_requests"),
        telebot.types.InlineKeyboardButton("🛡 Backup & Recovery", callback_data="adm_vault_recovery"),
        telebot.types.InlineKeyboardButton("⚙️ Bot & UPI Settings", callback_data="adm_settings_menu"),
    )
    return kb


def _build_admin_panel_menu():
    users_cnt, plans_cnt, folders_cnt = _safe_admin_counts()
    revenue = get_total_revenue()
    pending_cnt = 0
    try:
        pending_cnt = len(get_pending() or [])
    except Exception:
        pass
    text = (
        "<b>🛠 Admin Control Panel</b>\n"
        f"• Users: <b>{users_cnt}</b> • Revenue: <b>₹{revenue:,.0f}</b>\n"
        f"• Plans: <b>{plans_cnt}</b> • Folders: <b>{folders_cnt}</b> • Pending: <b>{pending_cnt}</b>"
    )
    return text, _build_admin_panel_kb()


def send_admin_prompt(chat_id, admin_id, text, back_callback="adm_panel_home", back_label="🛠 Back to Admin Panel"):
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        telebot.types.InlineKeyboardButton("⏹ Stop / Cancel", callback_data="adm_stop_state"),
        telebot.types.InlineKeyboardButton(back_label, callback_data=back_callback),
    )
    msg = bot.send_message(
        chat_id,
        f"{text}\n\n<i>Cancel: <b>⏹ Stop / Cancel</b> ya <code>/stop</code></i>",
        reply_markup=kb,
        parse_mode="HTML",
    )
    state = admin_states.get(admin_id)
    if isinstance(state, dict):
        state["prompt_msg_id"] = msg.message_id
    return msg


def _build_vault_home_panel(force_reload=True):
    _, folders, videos = _vault_snapshot_safe(force_reload=force_reload)
    raw_arch = get_config("vault_deleted_archive")
    try:
        arch_len = len(json.loads(raw_arch)) if raw_arch else 0
    except Exception:
        arch_len = 0

    all_folder_names = _normalize_folder_list(
        [str((fdata or {}).get("name") or fid) for fid, fdata in folders.items()] + get_cached_folders(force_reload=False)
    )
    demo_vids_cnt = sum(1 for v in videos.values() if isinstance(v, dict) and v.get("demo_enabled"))

    lines = [
        "<b>🗄 Vault &amp; Media Manager</b>",
        f"• Folders: <b>{len(all_folder_names)}</b> • Videos: <b>{len(videos)}</b> • Demos ON: <b>{demo_vids_cnt}</b> • Archive: <b>{arch_len}</b>",
    ]
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for fname in sorted(all_folder_names, key=lambda s: s.lower())[:24]:
        fid = vs.find_vault_folder_by_name({"folders": folders}, fname) if hasattr(vs, "find_vault_folder_by_name") else None
        vcnt = len(get_cached_folder_videos(fname))
        target_cb = f"adm_vault_open_{_vkey(fid)}" if fid else f"adm_vault_open_name_{_vkey(fname)}"
        kb.add(telebot.types.InlineKeyboardButton(f"📂 {fname} ({vcnt} Videos)", callback_data=target_cb))
    kb.row(
        telebot.types.InlineKeyboardButton("➕ Create Folder", callback_data="adm_vault_add_folder"),
        telebot.types.InlineKeyboardButton("📜 Deleted Archive", callback_data="adm_vault_archive"),
    )
    kb.row(
        telebot.types.InlineKeyboardButton("🛡 Backup & Recovery", callback_data="adm_vault_recovery"),
        telebot.types.InlineKeyboardButton("🛠 Admin Panel", callback_data="adm_panel_home"),
    )
    return "\n".join(lines), kb


def _build_vault_archive_panel():
    raw_arch = get_config("vault_deleted_archive")
    try:
        archive = json.loads(raw_arch) if raw_arch else []
        if not isinstance(archive, list):
            archive = []
    except Exception:
        archive = []

    recent = list(reversed(archive))[:15]
    lines = ["<b>📜 Vault Deleted Archive</b>", f"Total: <b>{len(archive)}</b>", ""]
    for i, item in enumerate(recent, 1):
        fname = str((item or {}).get("folder_name") or "DEFAULT")
        fid = str((item or {}).get("file_id") or "")[:18]
        lines.append(f"{i}. <b>{html.escape(fname)}</b> • <code>{html.escape(fid)}…</code>")
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(telebot.types.InlineKeyboardButton("🗄 Back to Vault Manager", callback_data="adm_vault_home"))
    return "\n".join(lines), kb


def _build_vault_folder_panel(fid, page=0, force_reload=True):
    vault, folders, videos = _vault_snapshot_safe(force_reload=force_reload)
    fdata = folders.get(fid)
    if not isinstance(fdata, dict):
        return _build_vault_home_panel(force_reload=True)
    fname = str(fdata.get("name") or fid)
    v_items = [(vid, v) for vid, v in videos.items() if isinstance(v, dict) and v.get("folder_id") == fid]
    v_items.sort(key=lambda kv: float((kv[1] or {}).get("created_at") or 0))

    plans = load_plans()
    assigned_plans = [pid for pid, p in plans.items() if isinstance(p, dict) and _plan_has_folder(p, fname)]

    page_size = 5
    total_pages = max(1, (len(v_items) + page_size - 1) // page_size)
    page = max(0, min(int(page), total_pages - 1))
    chunk = v_items[page * page_size : (page + 1) * page_size]
    dead_map = _vault_ui_keys.get(f"dead_{fid}") or {}

    lines = [
        f"<b>📂 {html.escape(fname)}</b>",
        f"• Videos: <b>{len(v_items)}</b> • Page <b>{page + 1}/{total_pages}</b>",
        f"• Assigned Plans: <code>{html.escape(', '.join(assigned_plans) or 'NONE')}</code>",
    ]
    for i, (vid, v) in enumerate(chunk, start=page * page_size + 1):
        st = dead_map.get(vid, "?")
        badge = "✅" if st == "OK" else ("❌DEAD" if st == "DEAD" else "❔")
        demo_flag = "🎬ON" if v.get("demo_enabled") else "OFF"
        clip_txt = f" {v.get('demo_start_sec',0)}-{v.get('demo_end_sec',15)}s" if v.get("demo_type") == "clip" else ""
        lines.append(f"{i}. {badge} [{demo_flag}{clip_txt}] <code>{html.escape(vid)}</code>")

    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("📥 Add Video", callback_data=f"adm_vault_addvid_{_vkey(fid)}"),
        telebot.types.InlineKeyboardButton("🔗 Assign Plans", callback_data=f"adm_vault_assign_{_vkey(fid)}"),
        telebot.types.InlineKeyboardButton("🎬 Bulk Demo ON", callback_data=f"adm_vault_bdon_{_vkey(fid)}"),
        telebot.types.InlineKeyboardButton("🚫 Bulk Demo OFF", callback_data=f"adm_vault_bdoff_{_vkey(fid)}"),
        telebot.types.InlineKeyboardButton("🧪 Check Page", callback_data=f"adm_vault_chk_{_vkey(fid)}_{page}"),
        telebot.types.InlineKeyboardButton("🗑 Delete Dead", callback_data=f"adm_vault_deldead_{_vkey(fid)}"),
    )
    for i, (vid, v) in enumerate(chunk, start=page * page_size + 1):
        demo_lbl = "Demo OFF" if v.get("demo_enabled") else "Demo ON"
        kb.add(
            telebot.types.InlineKeyboardButton(f"👁️ Preview #{i}", callback_data=f"adm_vault_prev_{_vkey(vid)}"),
            telebot.types.InlineKeyboardButton(f"{demo_lbl} #{i}", callback_data=f"adm_vault_tdemo_{_vkey(fid)}_{page}_{_vkey(vid)}"),
            telebot.types.InlineKeyboardButton(f"Clip 0-15s #{i}", callback_data=f"adm_vault_clip_{_vkey(fid)}_{page}_{_vkey(vid)}"),
            telebot.types.InlineKeyboardButton(f"🗑 Delete #{i}", callback_data=f"adm_vault_delvid_{_vkey(fid)}_{_vkey(vid)}"),
        )
    nav = []
    if page > 0:
        nav.append(telebot.types.InlineKeyboardButton("◀️ Prev Page", callback_data=f"adm_vault_page_{_vkey(fid)}_{page - 1}"))
    nav.append(telebot.types.InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
    if page + 1 < total_pages:
        nav.append(telebot.types.InlineKeyboardButton("Next Page ▶️", callback_data=f"adm_vault_page_{_vkey(fid)}_{page + 1}"))
    kb.row(*nav)
    kb.row(
        telebot.types.InlineKeyboardButton("🗑 Delete Folder", callback_data=f"adm_vault_delf_{_vkey(fid)}"),
        telebot.types.InlineKeyboardButton("🗄 Vault Manager", callback_data="adm_vault_home"),
    )
    return "\n".join(lines), kb


def _build_vault_assign_panel(fid):
    _, folders, _ = _vault_snapshot_safe(force_reload=False)
    fname = str((folders.get(fid) or {}).get("name") or fid)
    plans = load_plans()
    targets = [(pid, get_plan_display_name(pid, plans)) for pid in plans.keys()]
    seen = {pid for pid, _ in targets}
    for f in get_cached_folders():
        fpid = make_folder_pass_id(f)
        if fpid not in seen:
            targets.append((fpid, f"📂 {f} Pass"))
            seen.add(fpid)
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for pid, label in targets:
        linked = _plan_has_folder(plans.get(pid) or {}, fname)
        mark = "✅" if linked else "➕"
        kb.add(telebot.types.InlineKeyboardButton(f"{mark} {label}", callback_data=f"adm_vault_togplan_{_vkey(fid)}_{_vkey(pid)}"))
    kb.add(telebot.types.InlineKeyboardButton("📂 Back to Folder", callback_data=f"adm_vault_open_{_vkey(fid)}"))
    return f"<b>🔗 Assign Plans: {html.escape(fname)}</b>", kb


@bot.callback_query_handler(func=lambda c: c.data == "adm_vault_home")
def adm_vault_home_cb(call):
    if not is_admin(call.from_user.id):
        return
    clear_admin_state(call.from_user.id)
    safe_answer_cb(call)
    text, kb = _build_vault_home_panel(force_reload=True)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data == "adm_vault_archive")
def adm_vault_archive_cb(call):
    if not is_admin(call.from_user.id):
        return
    safe_answer_cb(call)
    text, kb = _build_vault_archive_panel()
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data == "adm_vault_recovery")
def adm_vault_recovery_cb(call):
    if not is_admin(call.from_user.id):
        return
    safe_answer_cb(call)
    text, kb = _build_vault_recovery_panel()
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data == "adm_vault_export")
def adm_vault_export_cb(call):
    if not is_admin(call.from_user.id):
        return
    safe_answer_cb(call, "Preparing backup...")
    bundle = _collect_full_backup_bundle()
    set_config("vault_last_backup_snapshot", json.dumps(bundle))
    payload = json.dumps(bundle, indent=2).encode("utf-8")
    fname = f"vault_backup_{int(time.time())}.json"
    bot.send_document(
        call.message.chat.id,
        telebot.types.InputFile(io.BytesIO(payload), file_name=fname),
        caption=(
            "<b>💾 Vault + Plans + Config + Archive Backup</b>\n"
            f"Folders: <b>{bundle['folders_count']}</b> • Videos: <b>{bundle['videos_count']}</b>"
        ),
        parse_mode="HTML",
    )


@bot.callback_query_handler(func=lambda c: c.data == "adm_vault_restore_snap")
def adm_vault_restore_snap_cb(call):
    if not is_admin(call.from_user.id):
        return
    raw = get_config("vault_last_backup_snapshot")
    if not raw:
        safe_answer_cb(call, "Saved snapshot nahi mila", alert=True)
        return
    try:
        bundle = json.loads(raw)
    except Exception:
        safe_answer_cb(call, "Snapshot corrupt hai", alert=True)
        return
    ok, msg = _restore_backup_bundle(bundle, merge=True)
    safe_answer_cb(call, msg if ok else "Restore failed", alert=True)
    text, kb = _build_vault_recovery_panel()
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data == "adm_vault_restore_file")
def adm_vault_restore_file_cb(call):
    if not is_admin(call.from_user.id):
        return
    admin_states[call.from_user.id] = {"mode": "adm_vault_restore_json"}
    safe_answer_cb(call)
    send_admin_prompt(
        call.message.chat.id,
        call.from_user.id,
        "<b>📥 Backup <code>.json</code> file bhejein (merge restore hoga):</b>",
        "adm_vault_recovery",
        "🛡 Back to Backup & Recovery",
    )


@bot.callback_query_handler(func=lambda c: c.data == "adm_vault_add_folder")
def adm_vault_add_folder_cb(call):
    if not is_admin(call.from_user.id):
        return
    admin_states[call.from_user.id] = {"mode": "adm_vault_create_folder"}
    safe_answer_cb(call)
    send_admin_prompt(call.message.chat.id, call.from_user.id, "<b>➕ Naye folder ka naam bhejein:</b>", "adm_vault_home", "🗄 Back to Vault Manager")


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_vault_open_name_"))
def adm_vault_open_name_cb(call):
    if not is_admin(call.from_user.id):
        return
    fname = _vresolve(call.data.replace("adm_vault_open_name_", "", 1))
    create_folder_safe(fname)
    vault, _, _ = _vault_snapshot_safe(force_reload=True)
    fid = vs.find_vault_folder_by_name(vault, fname) if hasattr(vs, "find_vault_folder_by_name") else None
    safe_answer_cb(call)
    if fid:
        text, kb = _build_vault_folder_panel(fid, page=0, force_reload=True)
    else:
        text, kb = _build_vault_home_panel(force_reload=True)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_vault_open_"))
def adm_vault_open_cb(call):
    if not is_admin(call.from_user.id):
        return
    fid = _vresolve(call.data.replace("adm_vault_open_", "", 1))
    safe_answer_cb(call)
    text, kb = _build_vault_folder_panel(fid, page=0, force_reload=True)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_vault_page_"))
def adm_vault_page_cb(call):
    if not is_admin(call.from_user.id):
        return
    rest = call.data.replace("adm_vault_page_", "", 1)
    fkey, page_s = rest.rsplit("_", 1)
    fid = _vresolve(fkey)
    page = int(page_s) if page_s.isdigit() else 0
    safe_answer_cb(call)
    text, kb = _build_vault_folder_panel(fid, page=page, force_reload=False)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_vault_bdon_") or c.data.startswith("adm_vault_bdoff_"))
def adm_vault_bulk_demo_cb(call):
    if not is_admin(call.from_user.id):
        return
    enabled = call.data.startswith("adm_vault_bdon_")
    raw_k = call.data.replace("adm_vault_bdon_" if enabled else "adm_vault_bdoff_", "", 1)
    fid = _vresolve(raw_k)
    cnt = _set_folder_bulk_demo(fid, enabled)
    safe_answer_cb(call, f"Demo {'ON' if enabled else 'OFF'} for {cnt} videos", alert=True)
    text, kb = _build_vault_folder_panel(fid, page=0, force_reload=True)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_vault_tdemo_"))
def adm_vault_toggle_demo_cb(call):
    if not is_admin(call.from_user.id):
        return
    rest = call.data.replace("adm_vault_tdemo_", "", 1)
    fkey, page_s, vkey = rest.rsplit("_", 2)
    fid = _vresolve(fkey)
    vid = _vresolve(vkey)
    page = int(page_s) if page_s.isdigit() else 0
    rec = _set_vault_video_demo(vid)
    state_txt = "ON" if (rec or {}).get("demo_enabled") else "OFF"
    safe_answer_cb(call, f"Demo {state_txt}", alert=False)
    text, kb = _build_vault_folder_panel(fid, page=page, force_reload=True)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_vault_clip_"))
def adm_vault_clip_demo_cb(call):
    if not is_admin(call.from_user.id):
        return
    rest = call.data.replace("adm_vault_clip_", "", 1)
    fkey, page_s, vkey = rest.rsplit("_", 2)
    fid = _vresolve(fkey)
    vid = _vresolve(vkey)
    page = int(page_s) if page_s.isdigit() else 0
    _set_vault_video_demo(vid, enabled=True, demo_type="clip", start_sec=0, end_sec=15)
    safe_answer_cb(call, "Clip 0-15s set", alert=False)
    text, kb = _build_vault_folder_panel(fid, page=page, force_reload=True)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_vault_chk_"))
def adm_vault_chk_cb(call):
    if not is_admin(call.from_user.id):
        return
    rest = call.data.replace("adm_vault_chk_", "", 1)
    fkey, page_s = rest.rsplit("_", 1)
    fid = _vresolve(fkey)
    page = int(page_s) if page_s.isdigit() else 0
    _, _, videos = _vault_snapshot_safe(force_reload=False)
    v_items = [(vid, v) for vid, v in videos.items() if isinstance(v, dict) and v.get("folder_id") == fid]
    v_items.sort(key=lambda kv: float((kv[1] or {}).get("created_at") or 0))
    chunk = v_items[page * 5 : (page + 1) * 5]
    dead_map = dict(_vault_ui_keys.get(f"dead_{fid}") or {})
    ok_c = dead_c = 0
    for vid, v in chunk:
        if _is_file_id_usable_by_bot(v.get("file_id")):
            dead_map[vid] = "OK"
            ok_c += 1
        else:
            dead_map[vid] = "DEAD"
            dead_c += 1
    _vault_ui_keys[f"dead_{fid}"] = dead_map
    safe_answer_cb(call, f"OK: {ok_c} | DEAD: {dead_c}", alert=True)
    text, kb = _build_vault_folder_panel(fid, page=page, force_reload=False)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_vault_deldead_"))
def adm_vault_deldead_cb(call):
    if not is_admin(call.from_user.id):
        return
    fid = _vresolve(call.data.replace("adm_vault_deldead_", "", 1))
    dead_map = dict(_vault_ui_keys.get(f"dead_{fid}") or {})
    dead_vids = [vid for vid, st in dead_map.items() if st == "DEAD"]
    if not dead_vids:
        safe_answer_cb(call, "Pehle Check Page karein", alert=True)
        return
    _, folders, _ = _vault_snapshot_safe(force_reload=True)
    fname = str((folders.get(fid) or {}).get("name") or "")
    removed = _archive_and_remove_vault_videos(fid, dead_vids, folder_name=fname)
    _vault_ui_keys[f"dead_{fid}"] = {}
    safe_answer_cb(call, f"Archived & deleted {removed}", alert=True)
    text, kb = _build_vault_folder_panel(fid, page=0, force_reload=True)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_vault_addvid_"))
def adm_vault_addvid_cb(call):
    if not is_admin(call.from_user.id):
        return
    fid = _vresolve(call.data.replace("adm_vault_addvid_", "", 1))
    _, folders, _ = _vault_snapshot_safe(force_reload=False)
    fname = str((folders.get(fid) or {}).get("name") or fid)
    admin_states[call.from_user.id] = {"mode": "adm_vault_add_video", "vault_folder_id": fid, "folder": fname}
    safe_answer_cb(call)
    send_admin_prompt(call.message.chat.id, call.from_user.id, f"<b>📥 {html.escape(fname)} me dalne ke liye video bhejein:</b>", f"adm_vault_open_{_vkey(fid)}", "📂 Back to Folder")


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_vault_prev_"))
def adm_vault_prev_cb(call):
    if not is_admin(call.from_user.id):
        return
    vid = _vresolve(call.data.replace("adm_vault_prev_", "", 1))
    _, _, videos = _vault_snapshot_safe(force_reload=False)
    v = videos.get(vid) or {}
    file_id = v.get("file_id")
    if not file_id:
        safe_answer_cb(call, "Video not found", alert=True)
        return
    safe_answer_cb(call)
    try:
        bot.send_video(call.message.chat.id, file_id, caption=f"<b>Vault Video:</b> <code>{html.escape(vid)}</code>", parse_mode="HTML", protect_content=True)
    except Exception as e:
        bot.send_message(call.message.chat.id, f"<b>Preview error:</b> <code>{html.escape(str(e))}</code>", parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_vault_delvid_"))
def adm_vault_delvid_cb(call):
    if not is_admin(call.from_user.id):
        return
    rest = call.data.replace("adm_vault_delvid_", "", 1)
    fkey, vkey = rest.rsplit("_", 1)
    fid = _vresolve(fkey)
    vid = _vresolve(vkey)
    _, folders, _ = _vault_snapshot_safe(force_reload=True)
    fname = str((folders.get(fid) or {}).get("name") or "")
    removed = _archive_and_remove_vault_videos(fid, [vid], folder_name=fname)
    safe_answer_cb(call, "Archived & deleted" if removed else "Already deleted", alert=True)
    text, kb = _build_vault_folder_panel(fid, page=0, force_reload=True)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_vault_delf_"))
def adm_vault_delf_cb(call):
    if not is_admin(call.from_user.id):
        return
    fid = _vresolve(call.data.replace("adm_vault_delf_", "", 1))
    _, folders, _ = _vault_snapshot_safe(force_reload=True)
    fname = str((folders.get(fid) or {}).get("name") or fid)
    delete_folder_safe(fname)
    safe_answer_cb(call, f"Deleted {fname}", alert=True)
    text, kb = _build_vault_home_panel(force_reload=True)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_vault_assign_"))
def adm_vault_assign_cb(call):
    if not is_admin(call.from_user.id):
        return
    fid = _vresolve(call.data.replace("adm_vault_assign_", "", 1))
    text, kb = _build_vault_assign_panel(fid)
    safe_answer_cb(call)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_vault_togplan_"))
def adm_vault_togplan_cb(call):
    if not is_admin(call.from_user.id):
        return
    rest = call.data.replace("adm_vault_togplan_", "", 1)
    fkey, pkey = rest.rsplit("_", 1)
    fid = _vresolve(fkey)
    pid = _vresolve(pkey)
    _, folders, _ = _vault_snapshot_safe(force_reload=False)
    fname = str((folders.get(fid) or {}).get("name") or fid)
    action = _toggle_plan_folder(pid, fname)
    safe_answer_cb(call, f"{action.title()} {fname}", alert=False)
    text, kb = _build_vault_assign_panel(fid)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


def _build_plan_demos_manager(pid):
    plans = load_plans()
    p = plans.get(pid) or {}
    demos = _get_plan_demos_list(p)
    trash = list(p.get("deleted_demos") or [])
    pname = get_plan_display_name(pid, plans)
    lines = [f"<b>🎬 {html.escape(pname)} — Demos Manager</b>", f"Active: <b>{len(demos)}</b> • Trash: <b>{len(trash)}</b>"]
    for idx, d in enumerate(demos):
        cur_txt = (d.get("text") or "").strip() or "<i>(No text)</i>"
        lines.append(f"#{idx + 1}: <b>{html.escape(cur_txt)}</b>")
    kb = telebot.types.InlineKeyboardMarkup(row_width=3)
    for idx in range(len(demos)):
        kb.add(
            telebot.types.InlineKeyboardButton(f"👁️ Preview #{idx + 1}", callback_data=f"adm_p_prevdemo_{pid}_{idx}"),
            telebot.types.InlineKeyboardButton(f"✏️ Edit Text #{idx + 1}", callback_data=f"adm_p_editdemot_{pid}_{idx}"),
            telebot.types.InlineKeyboardButton(f"🗑 Trash #{idx + 1}", callback_data=f"adm_p_deldemoi_{pid}_{idx}"),
        )
    for idx in range(len(trash)):
        kb.add(telebot.types.InlineKeyboardButton(f"♻️ Restore Demo #{idx + 1}", callback_data=f"adm_p_restoredemo_{pid}_{idx}"))
    kb.row(
        telebot.types.InlineKeyboardButton("➕ Add Demo", callback_data=f"adm_p_adddemo_{pid}"),
        telebot.types.InlineKeyboardButton("📦 Back to Plan", callback_data=f"adm_p_open_{pid}"),
    )
    return "\n".join(lines), kb


def _build_plan_folders_manage_panel(pid):
    plans = load_plans(force_reload=True)
    p = plans.get(pid) or {}
    pname = get_plan_display_name(pid, plans)
    folders = _normalize_folder_list(p.get("folders") or [])

    lines = [f"<b>📂 {html.escape(pname)} — Assigned Folders</b>", f"Count: <b>{len(folders)}</b>", ""]
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    if not folders:
        lines.append("<i>Koi folder add nahi hai.</i>")
    else:
        for i, f in enumerate(folders, 1):
            vcnt = len(get_cached_folder_videos(f))
            lines.append(f"{i}. <b>{html.escape(f)}</b> ({vcnt} videos)")
            kb.add(telebot.types.InlineKeyboardButton(f"❌ Remove {f}", callback_data=f"adm_p_rmf_{pid}_{_pfkey(f)}"))
    kb.row(
        telebot.types.InlineKeyboardButton("📥 Add From Vault", callback_data=f"adm_p_vf_{pid}_0"),
        telebot.types.InlineKeyboardButton("➕ Link Manual Folder", callback_data=f"adm_p_linkfld_{pid}"),
    )
    kb.add(telebot.types.InlineKeyboardButton("📦 Back to Plan", callback_data=f"adm_p_open_{pid}"))
    return "\n".join(lines), kb


def _build_plan_vault_picker_panel(pid, page=0):
    plans = load_plans(force_reload=True)
    p = plans.get(pid) or {}
    pname = get_plan_display_name(pid, plans)
    vault_folders = _normalize_folder_list(get_cached_folders(force_reload=True))

    page_size = 8
    total_pages = max(1, (len(vault_folders) + page_size - 1) // page_size)
    page = max(0, min(int(page), total_pages - 1))
    chunk = vault_folders[page * page_size : (page + 1) * page_size]

    lines = [f"<b>🗄 Vault → {html.escape(pname)}</b>", f"Page <b>{page + 1}/{total_pages}</b> • Total: <b>{len(vault_folders)}</b>"]
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for f in chunk:
        vcnt = len(get_cached_folder_videos(f))
        linked = _plan_has_folder(p, f)
        icon = "✅" if linked else "➕"
        kb.add(telebot.types.InlineKeyboardButton(f"{icon} {f} ({vcnt} videos)", callback_data=f"adm_p_tvf_{pid}_{page}_{_pfkey(f)}"))
    if vault_folders:
        kb.add(telebot.types.InlineKeyboardButton(f"⚡ Add All Vault Folders ({len(vault_folders)})", callback_data=f"adm_p_allvf_{pid}_{page}"))
    nav = []
    if page > 0:
        nav.append(telebot.types.InlineKeyboardButton("◀️ Prev Page", callback_data=f"adm_p_vf_{pid}_{page - 1}"))
    nav.append(telebot.types.InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
    if page + 1 < total_pages:
        nav.append(telebot.types.InlineKeyboardButton("Next Page ▶️", callback_data=f"adm_p_vf_{pid}_{page + 1}"))
    if len(nav) > 1:
        kb.row(*nav)
    kb.row(
        telebot.types.InlineKeyboardButton("📂 Added Folders", callback_data=f"adm_p_fmanage_{pid}"),
        telebot.types.InlineKeyboardButton("📦 Back to Plan", callback_data=f"adm_p_open_{pid}"),
    )
    return "\n".join(lines), kb


def _build_subplan_picker_panel(pid):
    plans = load_plans()
    p = plans.get(pid) or {}
    current_subs = list(p.get("included_plans") or [])
    pname = get_plan_display_name(pid, plans)

    lines = [f"<b>➕ Sub-Plans → {html.escape(pname)}</b>", "<i>Neeche se plan/pass toggle karein:</i>"]
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for cand_pid, cand_p in plans.items():
        if cand_pid == pid:
            continue
        cname = get_plan_display_name(cand_pid, plans)
        mark = "✅" if cand_pid in current_subs else "➕"
        kb.add(telebot.types.InlineKeyboardButton(f"{mark} {cname} (₹{cand_p.get('price') or '0'})", callback_data=f"adm_p_subtog_{pid}_{_vkey(cand_pid)}"))
    for f in get_cached_folders():
        fpid = make_folder_pass_id(f)
        mark = "✅" if fpid in current_subs else "➕"
        kb.add(telebot.types.InlineKeyboardButton(f"{mark} 📂 {f} Pass", callback_data=f"adm_p_subtog_{pid}_{_vkey(fpid)}"))
    kb.add(telebot.types.InlineKeyboardButton("⌨️ Enter Manual PLAN_ID", callback_data=f"adm_p_subman_{pid}"))
    kb.add(telebot.types.InlineKeyboardButton("📦 Back to Plan", callback_data=f"adm_p_open_{pid}"))
    return "\n".join(lines), kb


def _build_plan_detail_panel(pid):
    plans = load_plans()
    p = plans.get(pid)
    if not p:
        return "<b>❌ PLAN NOT FOUND</b>", telebot.types.InlineKeyboardMarkup().add(
            telebot.types.InlineKeyboardButton("📦 Back to Plans Manager", callback_data="adm_plans_menu")
        )
    pname = get_plan_display_name(pid, plans)
    price = str(p.get("price") or "0")
    days = int(p.get("days") or 0)
    vids_cnt = len(p.get("videos") or [])
    demos = _get_plan_demos_list(p)
    folders_list = _normalize_folder_list(p.get("folders") or [])
    vault_folders = _normalize_folder_list(get_cached_folders())
    subs_list = list(p.get("included_plans") or [])

    folder_lines = (
        "\n".join(f"  • <code>{html.escape(f)}</code> ({len(get_cached_folder_videos(f))})" for f in folders_list)
        if folders_list
        else "  • <i>NONE</i>"
    )
    extra_txt = f"\n• Summary: <b>{html.escape(_premium_summary_text(p))}</b>" if is_premium_plan_id(pid) else ""
    subs_txt = f"\n• Sub-Plans: <code>{html.escape(', '.join(subs_list) or 'NONE')}</code>"

    text = (
        f"<b>📦 {html.escape(pname)}</b> (<code>{html.escape(pid)}</code>)\n"
        f"• Price: <b>₹{html.escape(price)}</b> • Validity: <b>{'LIFETIME' if days <= 0 else f'{days}D'}</b>\n"
        f"• Videos: <b>{vids_cnt}</b> • Demos: <b>{len(demos)}</b>{subs_txt}\n"
        f"• Folders ({len(folders_list)}/{len(vault_folders)}):\n{folder_lines}"
        f"{extra_txt}"
    )

    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("💰 Edit Price", callback_data=f"adm_p_price_{pid}"),
        telebot.types.InlineKeyboardButton("⏳ Edit Validity Days", callback_data=f"adm_p_days_{pid}"),
        telebot.types.InlineKeyboardButton("🎬 Add Demo Media", callback_data=f"adm_p_adddemo_{pid}"),
        telebot.types.InlineKeyboardButton(f"🗑 Manage Demos ({len(demos)})", callback_data=f"adm_p_demos_{pid}"),
        telebot.types.InlineKeyboardButton("📥 Add Plan Video", callback_data=f"adm_p_addvid_{pid}"),
        telebot.types.InlineKeyboardButton(f"📂 Vault Picker ({len(vault_folders)})", callback_data=f"adm_p_vf_{pid}_0"),
        telebot.types.InlineKeyboardButton("📂 Assigned Folders", callback_data=f"adm_p_fmanage_{pid}"),
        telebot.types.InlineKeyboardButton("➕ Sub-Plans", callback_data=f"adm_p_addsub_{pid}"),
        telebot.types.InlineKeyboardButton("✏️ Rename Plan", callback_data=f"adm_p_rename_{pid}"),
    )
    if pid not in PROTECTED_PLAN_IDS:
        kb.add(telebot.types.InlineKeyboardButton("🗑 Delete Plan", callback_data=f"adm_p_delask_{pid}"))
    else:
        kb.add(telebot.types.InlineKeyboardButton("🔒 Core Plan (Protected)", callback_data="noop"))
    if is_premium_plan_id(pid):
        fwd_lbl = "📤 Forward: ON ✅" if p.get("includes_forward", True) else "📤 Forward: OFF 🔒"
        kb.add(telebot.types.InlineKeyboardButton(fwd_lbl, callback_data=f"adm_p_togfwd_{pid}"))
    kb.row(telebot.types.InlineKeyboardButton("📦 Back to Plans Manager", callback_data="adm_plans_menu"))
    return text, kb


# ================= USER START & MENUS =================
def build_main_menu_markup():
    inline = telebot.types.InlineKeyboardMarkup(row_width=1)
    inline.add(
        telebot.types.InlineKeyboardButton("📥 DOWNLOAD VIDEOS", callback_data="quick_download"),
        telebot.types.InlineKeyboardButton("📦 ALL PLANS & BUNDLES", callback_data="plans_menu"),
        telebot.types.InlineKeyboardButton("📂 FOLDER PASSES", callback_data="fp_menu"),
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
    track_user(uid, call.from_user)
    msg = call.message
    chat_id = msg.chat.id
    _clear_user_demo_and_qr(chat_id, uid)
    _clear_user_files_end_bar(chat_id, uid, keep_msg_id=msg.message_id)
    _clear_user_start_messages(chat_id, uid, keep_msg_id=msg.message_id)
    _delete_ids_quietly(chat_id, [msg.message_id])
    send_start_response(chat_id, uid=uid)


# ================= DOWNLOAD VIDEOS (MAIN VIP CATEGORIES • 10/BATCH • PROTECTED) =================
def _get_vip_download_categories():
    plans = load_plans()
    vip = plans.get("ONLINE_VIP_PLAN") or {}
    cats = []
    seen = set()

    for f in (vip.get("folders") or []):
        resolved = _resolve_folder_name(f)
        if resolved and resolved.lower() not in seen:
            seen.add(resolved.lower())
            cats.append((resolved, get_cached_folder_videos(resolved)))

    all_vids = collect_vip_download_videos()
    vip_name = get_plan_display_name("ONLINE_VIP_PLAN", plans)
    if all_vids or not cats:
        cats.insert(0, (f"All {vip_name}", all_vids))
    return cats


def _build_vip_categories_markup():
    cats = _get_vip_download_categories()
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for idx, (cname, vids) in enumerate(cats):
        kb.add(telebot.types.InlineKeyboardButton(f"📁 {cname} ({len(vids)} Vids)", callback_data=f"vip_cat_{idx}_0"))
    kb.add(telebot.types.InlineKeyboardButton("🏠 Back to Menu", callback_data="go_home"))
    return kb, len(cats)


def _send_vip_category_batch(chat_id, uid, cat_idx=0, offset=0):
    if not has_vip_download_access(uid):
        send_plan_card_with_qr(chat_id, uid, "ONLINE_VIP_PLAN", start_idx=0, demo_opened=True, denied_notice=False)
        return

    cats = _get_vip_download_categories()
    if not cats:
        bot.send_message(chat_id, "<b>📂 Download categories me abhi koi video nahi hai.</b>", parse_mode="HTML")
        return

    cat_idx = max(0, min(int(cat_idx), len(cats) - 1))
    cname, vids = cats[cat_idx]
    total = len(vids)
    if total == 0:
        kb = telebot.types.InlineKeyboardMarkup(row_width=1)
        kb.add(telebot.types.InlineKeyboardButton("🔙 Categories", callback_data="vip_cat_menu"))
        kb.add(telebot.types.InlineKeyboardButton("🏠 Back to Menu", callback_data="go_home"))
        bot.send_message(chat_id, f"<b>📁 {html.escape(cname)} me abhi koi video nahi hai.</b>", reply_markup=kb, parse_mode="HTML")
        return

    start = max(0, int(offset))
    if start >= total:
        start = 0
    batch = vids[start : start + DL_BATCH_SIZE]
    next_offset = start + len(batch)

    vip_name = get_plan_display_name("ONLINE_VIP_PLAN")
    cap = get_video_caption_html(f"{vip_name} • {cname}")
    sent_ids = []
    failed_cnt = 0
    for v in batch:
        fid = v["file_id"] if isinstance(v, dict) else v
        try:
            m = bot.send_video(chat_id, fid, caption=cap, parse_mode="HTML", protect_content=True)
            sent_ids.append(m.message_id)
            sent_videos.setdefault(uid, []).append(fid)
            sent_videos[uid] = sent_videos[uid][-500:]
        except Exception:
            failed_cnt += 1
    if sent_ids:
        set_expiry(uid, sent_ids, chat_id, time.time() + 1500)

    user_dl_offset[(chat_id, uid, f"VIP_CAT_{cat_idx}")] = next_offset
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    if next_offset < total:
        rem = total - next_offset
        kb.add(telebot.types.InlineKeyboardButton(f"⏭️ Next {min(DL_BATCH_SIZE, rem)} ({next_offset}/{total})", callback_data=f"vip_cat_{cat_idx}_{next_offset}"))
    kb.add(telebot.types.InlineKeyboardButton("🔙 Categories", callback_data="vip_cat_menu"))
    kb.add(telebot.types.InlineKeyboardButton("🏠 Back to Menu", callback_data="go_home"))

    _clear_user_files_end_bar(chat_id, uid)
    fail_note = f"\n<i>⚠️ {failed_cnt} video send nahi ho paye.</i>" if failed_cnt else ""
    end_msg = bot.send_message(
        chat_id,
        f"<b>📁 {html.escape(cname)} — {start + 1} to {start + len(batch)} / {total} videos</b>{fail_note}",
        reply_markup=kb,
        parse_mode="HTML",
    )
    user_files_end_msg_id[(chat_id, uid)] = end_msg.message_id


@bot.callback_query_handler(func=lambda c: c.data == "vip_cat_menu")
def vip_cat_menu_cb(call):
    uid = call.from_user.id
    if not has_vip_download_access(uid):
        safe_answer_cb(call, "Access nahi hai", alert=True)
        return
    safe_answer_cb(call)
    kb, _ = _build_vip_categories_markup()
    vip_name = get_plan_display_name("ONLINE_VIP_PLAN")
    _edit_or_replace_menu(
        call.message.chat.id,
        call.message.message_id,
        f"<b>📥 {html.escape(vip_name)} — CATEGORIES</b>\n<b>Category chunein, 10-10 videos aayengi.</b>",
        kb,
        getattr(call.message, "content_type", None),
        msg=call.message,
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("vip_cat_") and c.data != "vip_cat_menu")
def vip_cat_fetch_cb(call):
    uid = call.from_user.id
    if not has_vip_download_access(uid):
        safe_answer_cb(call, "Access nahi hai", alert=True)
        return
    raw = call.data.replace("vip_cat_", "", 1)
    idx_s, off_s = raw.split("_", 1) if "_" in raw else (raw, "0")
    cat_idx = int(idx_s) if idx_s.isdigit() else 0
    offset = int(off_s) if off_s.isdigit() else 0
    safe_answer_cb(call, "Sending videos...")
    _send_vip_category_batch(call.message.chat.id, uid, cat_idx=cat_idx, offset=offset)


@bot.callback_query_handler(func=lambda c: c.data == "quick_download")
def quick_download_cb(call):
    uid = call.from_user.id
    track_user(uid, call.from_user)
    msg = call.message
    chat_id = msg.chat.id

    if has_vip_download_access(uid):
        safe_answer_cb(call)
        _clear_user_demo_and_qr(chat_id, uid)
        _clear_user_files_end_bar(chat_id, uid)
        _clear_user_start_messages(chat_id, uid, keep_msg_id=msg.message_id)
        _delete_ids_quietly(chat_id, [msg.message_id])
        kb, _ = _build_vip_categories_markup()
        vip_name = get_plan_display_name("ONLINE_VIP_PLAN")
        m = bot.send_message(
            chat_id,
            f"<b>📥 {html.escape(vip_name)} — CATEGORIES</b>\n<b>Jis category ki file dekhni hai uspe click karein.</b>",
            reply_markup=kb,
            parse_mode="HTML",
        )
        user_files_end_msg_id[(chat_id, uid)] = m.message_id
        return

    safe_answer_cb(call, "🔒 Access nahi hai!", alert=True)
    send_plan_card_with_qr(
        chat_id,
        uid,
        "ONLINE_VIP_PLAN",
        old_message_id=msg.message_id,
        old_msg=msg,
        start_idx=0,
        demo_opened=True,
        denied_notice=False,
    )


@bot.callback_query_handler(func=lambda c: c.data == "dl_i_have_paid")
def dl_i_have_paid_cb(call):
    safe_answer_cb(call)
    uid = call.from_user.id
    chat_id = call.message.chat.id
    if _has_real_pending_request(uid):
        bot.send_message(chat_id, "<b>⏳ Request pehle se pending hai.</b>", parse_mode="HTML")
        return
    user_pending_folder[uid] = "ONLINE_VIP_PLAN"
    set_config(f"pending_type_{uid}", "ONLINE_VIP_PLAN")
    bot.send_message(chat_id, "<b>📸 Payment ka screenshot bhejein.</b>", parse_mode="HTML")


# ================= PLANS: DEMOS PEHLE -> QR -> BUTTONS NICHE =================
@bot.callback_query_handler(func=lambda c: c.data == "plans_menu")
def plans_menu_cb(call):
    safe_answer_cb(call)
    uid = call.from_user.id
    track_user(uid, call.from_user)
    msg = call.message
    chat_id = msg.chat.id
    _clear_user_demo_and_qr(chat_id, uid, keep_qr_msg_id=msg.message_id)
    _clear_user_files_end_bar(chat_id, uid, keep_msg_id=msg.message_id)
    _clear_user_start_messages(chat_id, uid, keep_msg_id=msg.message_id)
    plans = load_plans(force_reload=True)
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    sorted_plans = get_sorted_configured_plans(plans)
    for pid, p in sorted_plans:
        pname = get_plan_display_name(pid, plans).upper()
        price, _, _ = get_effective_plan_price(uid, pid, p)
        days = int(p.get("days") or 0)
        validity = "LIFETIME" if days <= 0 else f"{days}D"
        vid_tag = _plan_video_count_text(pid, p)
        active_tag = " ✅" if is_plan_active(uid, pid) else ""
        icon = "💎" if is_premium_plan_id(pid) else ("👑" if pid == "ONLINE_VIP_PLAN" else "📦")
        kb.add(telebot.types.InlineKeyboardButton(f"{icon} {pname} ({validity}) • ₹{price}{vid_tag}{active_tag}", callback_data=_make_pay_cb("buy_plan", uid, pid)))
    kb.row(telebot.types.InlineKeyboardButton("🏠 Back to Menu", callback_data="go_home"))
    text = get_plans_menu_header() if sorted_plans else "<b>📦 ABHI KOI PLAN SET NAHI HUA HAI.</b>"
    _edit_or_replace_menu(chat_id, msg.message_id, text, kb, getattr(msg, "content_type", None), msg=msg)


def _build_qr_payload(uid, pid, plan=None, denied_notice=False):
    price, _, _ = get_effective_plan_price(uid, pid, plan)
    upi_id = ((plan or {}).get("upi_id") or _get_default_upi() or "example@upi").strip()
    if is_folder_fwd_pass_id(pid):
        title = f"SHARE/FWD PASS: {folder_from_pass_id(pid)}"
    elif is_folder_pass_id(pid):
        title = f"FOLDER PASS: {folder_from_pass_id(pid)}"
    else:
        title = get_plan_display_name(pid).upper()

    extra_line = ""
    if is_premium_plan_id(pid):
        vip_lbl = get_plan_display_name("ONLINE_VIP_PLAN")
        extra_line = (
            f"\n<b>🎁 INCLUDED:</b> {html.escape(_premium_summary_text(plan or {}))}"
            f"\n<b>ℹ️ Note:</b> {html.escape(vip_lbl)} isme shamil nahi hai (alag plan hai)."
        )

    upi_url = f"upi://pay?pa={upi_id}&pn=Premium&am={price}&cu=INR"
    qr_api = f"https://api.qrserver.com/v1/create-qr-code/?size=250x250&margin=10&bgcolor=ffffff&color=000000&data={urllib.parse.quote(upi_url)}"
    caption = (
        f"<b>💳 {html.escape(title)}</b>\n"
        f"<b>💰 AMOUNT: ₹{html.escape(str(price))}</b>"
        f"{extra_line}\n"
        f"<b>📌 UPI:</b> <code>{html.escape(upi_id)}</code>\n"
        "<b>PAYMENT KE BAAD SCREENSHOT BHEJEIN.</b>"
    )
    return price, qr_api, caption


def _build_vip_and_extra_markup(uid, pid, demos, next_idx=0, demo_opened=False, plan=None):
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    if not is_folder_pass_id(pid) and not is_folder_fwd_pass_id(pid):
        if demos:
            if not demo_opened:
                kb.add(telebot.types.InlineKeyboardButton("👁️ WATCH DEMO", callback_data=_make_pay_cb("vip_next", uid, f"{pid}_0")))
            elif len(demos) > 2:
                kb.add(telebot.types.InlineKeyboardButton(f"⏭️ NEXT DEMO ({next_idx + 1}/{len(demos)})", callback_data=_make_pay_cb("vip_next", uid, f"{pid}_{next_idx}")))

    kb.add(telebot.types.InlineKeyboardButton("💳 I HAVE PAID", callback_data=_make_pay_cb("paid_plan", uid, pid)))

    plans = load_plans()
    for other_pid, pdata in get_sorted_configured_plans(plans):
        if other_pid == pid:
            continue
        pname = get_plan_display_name(other_pid, plans).upper()
        price, _, _ = get_effective_plan_price(uid, other_pid, pdata)
        icon = "💎" if is_premium_plan_id(other_pid) else ("👑" if other_pid == "ONLINE_VIP_PLAN" else "📦")
        kb.add(telebot.types.InlineKeyboardButton(f"{icon} {pname} • ₹{price}", callback_data=_make_pay_cb("buy_plan", uid, other_pid)))

    kb.add(telebot.types.InlineKeyboardButton("📂 FOLDER PASSES", callback_data="fp_menu"))
    kb.row(telebot.types.InlineKeyboardButton("🏠 Back to Menu", callback_data="go_home"))
    return kb


def _send_demo_messages_only(chat_id, uid, pid, start_idx=0):
    plans = load_plans()
    demos = [] if (is_folder_pass_id(pid) or is_folder_fwd_pass_id(pid)) else get_own_plan_demos(pid, plans)
    if not demos:
        return [], 0
    sec = get_demo_delete_seconds(pid)
    batch_size = min(2, len(demos))
    total = len(demos)
    start_idx = start_idx % total
    media_group = []
    for offset in range(batch_size):
        d = demos[(start_idx + offset) % total]
        cap = f"<b>{html.escape(d.get('text') or f'DEMO {((start_idx + offset) % total) + 1}/{total}')}</b>\n<b>Auto-delete: {sec}s</b>"
        if d.get("type") == "video" and d.get("file_id"):
            media_group.append(telebot.types.InputMediaVideo(d["file_id"], caption=cap, parse_mode="HTML"))
        elif d.get("type") == "photo" and d.get("file_id"):
            media_group.append(telebot.types.InputMediaPhoto(d["file_id"], caption=cap, parse_mode="HTML"))
    sent_ids = []
    if media_group:
        try:
            msgs = bot.send_media_group(chat_id, media_group)
            sent_ids = [m.message_id for m in msgs]
        except Exception:
            pass
    if sent_ids:
        set_expiry(uid, sent_ids, chat_id, time.time() + sec)
    return sent_ids, (start_idx + batch_size) % total


def send_plan_card_with_qr(chat_id, uid, pid, old_message_id=None, old_msg=None, start_idx=0, demo_opened=True, denied_notice=False):
    plans = load_plans()
    is_fp = is_folder_pass_id(pid) or is_folder_fwd_pass_id(pid)
    plan = {} if is_fp else plans.get(pid)
    if not is_fp and not plan:
        return

    user_pending_folder[uid] = pid
    set_config(f"pending_type_{uid}", pid)

    _clear_user_demo_and_qr(chat_id, uid)
    _delete_ids_quietly(chat_id, [old_message_id])

    demos = [] if is_fp else get_own_plan_demos(pid, plans)
    sent_demo_ids, next_idx = ([], 0)
    if demos and demo_opened:
        sent_demo_ids, next_idx = _send_demo_messages_only(chat_id, uid, pid, start_idx=start_idx)

    _, qr_api, caption = _build_qr_payload(uid, pid, plan, denied_notice=False)
    kb = _build_vip_and_extra_markup(uid, pid, demos, next_idx=next_idx, demo_opened=bool(demos and demo_opened), plan=plan)
    try:
        qr_msg = bot.send_photo(chat_id, qr_api, caption=caption, reply_markup=kb, parse_mode="HTML")
    except Exception:
        qr_msg = bot.send_message(chat_id, caption, reply_markup=kb, parse_mode="HTML")

    user_qr_msg_id[(chat_id, uid, pid)] = qr_msg.message_id
    user_demo_msg_ids[(chat_id, uid)] = list(sent_demo_ids)


@bot.callback_query_handler(func=lambda c: c.data.startswith("vip_next_"))
def vip_next_demo_cb(call):
    safe_answer_cb(call)
    uid, payload = _parse_pay_cb(call.data, "vip_next_")
    if uid is None or not payload:
        return
    pid, idx_s = payload.rsplit("_", 1) if "_" in payload else (payload, "0")
    idx = int(idx_s) if idx_s.isdigit() else 0
    send_plan_card_with_qr(call.message.chat.id, uid, pid, call.message.message_id, call.message, start_idx=idx, demo_opened=True)


@bot.callback_query_handler(func=lambda c: c.data.startswith("buy_plan_"))
def buy_plan_cb(call):
    safe_answer_cb(call)
    uid, pid = _parse_pay_cb(call.data, "buy_plan_")
    if uid is None or not pid:
        pid = call.data.replace("buy_plan_", "", 1)
        uid = call.from_user.id
    send_plan_card_with_qr(call.message.chat.id, uid, pid, call.message.message_id, call.message, start_idx=0, demo_opened=True)


@bot.callback_query_handler(func=lambda c: c.data.startswith("paid_plan_"))
def paid_plan_cb(call):
    safe_answer_cb(call)
    uid, pid = _parse_pay_cb(call.data, "paid_plan_")
    if uid is None or not pid:
        pid = call.data.replace("paid_plan_", "", 1)
        uid = call.from_user.id
    if _has_real_pending_request(uid):
        bot.send_message(call.message.chat.id, "<b>⏳ Request pehle se pending hai.</b>", parse_mode="HTML")
        return
    user_pending_folder[uid] = pid
    set_config(f"pending_type_{uid}", pid)
    bot.send_message(call.message.chat.id, "<b>📸 Payment ka screenshot bhejein.</b>", parse_mode="HTML")


# ================= FOLDER PASSES =================
def _send_folder_pass_batch(chat_id, uid, folder, offset=0):
    folder = _resolve_folder_name(folder)
    if not has_any_folder_access(uid, folder):
        text, kb = build_access_choice_message(uid, make_folder_pass_id(folder), folder=folder)
        bot.send_message(chat_id, text, reply_markup=kb, parse_mode="HTML")
        return
    vids = get_cached_folder_videos(folder)
    total = len(vids)
    if total == 0:
        bot.send_message(chat_id, f"<b>📂 {html.escape(folder)} me abhi koi video nahi hai.</b>", parse_mode="HTML")
        return

    start = max(0, int(offset))
    if start >= total:
        start = 0
    batch = vids[start : start + DL_BATCH_SIZE]
    next_offset = start + len(batch)

    cap = get_video_caption_html(f"{folder} (Forward & Save Enabled)")
    sent_ids = []
    failed_cnt = 0
    for v in batch:
        fid = v["file_id"] if isinstance(v, dict) else v
        try:
            m = bot.send_video(chat_id, fid, caption=cap, parse_mode="HTML", protect_content=False)
            sent_ids.append(m.message_id)
        except Exception:
            failed_cnt += 1
    if sent_ids:
        set_expiry(uid, sent_ids, chat_id, time.time() + 1500)

    user_folder_offset[(chat_id, uid, folder)] = next_offset
    idx = _folder_index(folder)
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    if next_offset < total:
        rem = total - next_offset
        kb.add(telebot.types.InlineKeyboardButton(f"⏭️ Next {min(DL_BATCH_SIZE, rem)} ({next_offset}/{total})", callback_data=f"fp_next_{idx}_{next_offset}"))
    kb.add(telebot.types.InlineKeyboardButton("📂 Folder Passes", callback_data="fp_menu"))
    kb.add(telebot.types.InlineKeyboardButton("🏠 Back to Menu", callback_data="go_home"))

    _clear_user_files_end_bar(chat_id, uid)
    fail_note = f"\n<i>⚠️ {failed_cnt} video send nahi ho paye.</i>" if failed_cnt else ""
    end_msg = bot.send_message(
        chat_id,
        f"<b>📂 {html.escape(folder)} — {start + 1} to {start + len(batch)} / {total} videos</b>{fail_note}",
        reply_markup=kb,
        parse_mode="HTML",
    )
    user_files_end_msg_id[(chat_id, uid)] = end_msg.message_id


@bot.callback_query_handler(func=lambda c: c.data == "fp_menu")
def fp_menu_cb(call):
    folders = get_cached_folders()
    if not folders:
        safe_answer_cb(call, "No folders available", alert=True)
        return
    safe_answer_cb(call)
    uid = call.from_user.id
    track_user(uid, call.from_user)
    msg = call.message
    _clear_user_demo_and_qr(msg.chat.id, uid, keep_qr_msg_id=msg.message_id)
    _clear_user_files_end_bar(msg.chat.id, uid, keep_msg_id=msg.message_id)
    _clear_user_start_messages(msg.chat.id, uid, keep_msg_id=msg.message_id)

    pass_instruction = (get_config("pass_text") or "").strip()
    text = (
        f"<b>{html.escape(pass_instruction)}</b>"
        if pass_instruction
        else "<b>📁 FOLDER PASSES</b>\n\n<i>Kisi bhi folder par click karein — locked ho to direct QR aayega, unlocked ho to save/forward videos.</i>"
    )

    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for idx, f in enumerate(folders):
        price = get_folder_pass_price(f, "49")
        v_count = len(get_cached_folder_videos(f))
        unlocked = has_any_folder_access(uid, f)
        badge = "✅ Unlocked (Save/Fwd)" if unlocked else f"🔒 Locked • ₹{price}"
        kb.add(telebot.types.InlineKeyboardButton(f"📂 {f} ({v_count} Vids) — {badge}", callback_data=f"fp_open_{idx}"))
    kb.add(telebot.types.InlineKeyboardButton("🏠 Main Menu", callback_data="go_home"))
    _edit_or_replace_menu(msg.chat.id, msg.message_id, text, kb, getattr(msg, "content_type", None), msg=msg)


@bot.callback_query_handler(func=lambda c: c.data.startswith("fp_open_"))
def fp_open_cb(call):
    uid = call.from_user.id
    idx_s = call.data.replace("fp_open_", "", 1).strip()
    folder = _folder_by_index(idx_s)
    if not folder:
        safe_answer_cb(call, "Folder not found", alert=True)
        return
    if has_any_folder_access(uid, folder):
        safe_answer_cb(call, f"Sending {folder}...")
        _send_folder_pass_batch(call.message.chat.id, uid, folder, offset=0)
        return
    call.data = f"fp_buy_{idx_s}"
    fp_buy_cb(call)


@bot.callback_query_handler(func=lambda c: c.data.startswith("fp_buy_"))
def fp_buy_cb(call):
    safe_answer_cb(call, "Access nahi hai", alert=True)
    uid = call.from_user.id
    idx_s = call.data.replace("fp_buy_", "", 1).strip()
    folder = _folder_by_index(idx_s)
    if not folder:
        return
    idx = int(idx_s)
    pid = make_folder_pass_id(folder)
    price = get_folder_pass_price(folder, "49")
    upi_id = (_get_default_upi() or "example@upi").strip()

    user_pending_folder[uid] = pid
    set_config(f"pending_type_{uid}", pid)

    _clear_user_demo_and_qr(call.message.chat.id, uid)
    _delete_ids_quietly(call.message.chat.id, [call.message.message_id])

    upi_url = f"upi://pay?pa={upi_id}&pn=Premium&am={price}&cu=INR"
    qr_api = f"https://api.qrserver.com/v1/create-qr-code/?size=250x250&margin=10&bgcolor=ffffff&color=000000&data={urllib.parse.quote(upi_url)}"
    caption = (
        f"<b>📂 FOLDER PASS:</b> <code>{html.escape(folder)}</code>\n"
        f"<b>💰 Amount:</b> ₹{html.escape(str(price))}\n"
        f"<b>📌 UPI ID:</b> <code>{html.escape(upi_id)}</code>\n"
        "<b>✅ Approve ke baad Forward &amp; Gallery Save open hoga.</b>\n\n"
        "👉 Payment ke baad <b>💳 I Have Paid</b> dabayein ya direct Screenshot bhej dein."
    )
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        telebot.types.InlineKeyboardButton("💳 I Have Paid", callback_data=f"fp_paid_{idx}"),
        telebot.types.InlineKeyboardButton("🔙 Back to Folder Passes", callback_data="fp_menu"),
        telebot.types.InlineKeyboardButton("🏠 Main Menu", callback_data="go_home"),
    )
    try:
        qr_msg = bot.send_photo(call.message.chat.id, qr_api, caption=caption, reply_markup=kb, parse_mode="HTML")
    except Exception:
        qr_msg = bot.send_message(call.message.chat.id, caption, reply_markup=kb, parse_mode="HTML")
    user_qr_msg_id[(call.message.chat.id, uid, pid)] = qr_msg.message_id


@bot.callback_query_handler(func=lambda c: c.data.startswith("fp_paid_"))
def fp_paid_cb(call):
    safe_answer_cb(call)
    uid = call.from_user.id
    idx_s = call.data.replace("fp_paid_", "", 1).strip()
    folder = _folder_by_index(idx_s)
    if not folder:
        return
    pid = make_folder_pass_id(folder)
    if _has_real_pending_request(uid):
        bot.send_message(call.message.chat.id, "<b>⏳ Request pehle se pending hai.</b>", parse_mode="HTML")
        return
    user_pending_folder[uid] = pid
    set_config(f"pending_type_{uid}", pid)
    kb = telebot.types.InlineKeyboardMarkup()
    kb.add(telebot.types.InlineKeyboardButton("🏠 Main Menu", callback_data="go_home"))
    _delete_ids_quietly(call.message.chat.id, [call.message.message_id])
    bot.send_message(call.message.chat.id, "<b>📸 Payment ka screenshot bhejein.</b>", reply_markup=kb, parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data.startswith("fp_next_"))
def fp_next_cb(call):
    uid = call.from_user.id
    rest = call.data.replace("fp_next_", "", 1)
    idx_s, off_s = rest.rsplit("_", 1)
    folder = _folder_by_index(idx_s)
    if not folder or not has_any_folder_access(uid, folder):
        safe_answer_cb(call, "Access nahi hai", alert=True)
        return
    offset = int(off_s) if off_s.isdigit() else 0
    safe_answer_cb(call, "Sending next 10...")
    _send_folder_pass_batch(call.message.chat.id, uid, folder, offset=offset)


@bot.callback_query_handler(func=lambda c: c.data.startswith("fp_fetch_"))
def fp_fetch_cb(call):
    uid = call.from_user.id
    idx_s = call.data.replace("fp_fetch_", "", 1).strip()
    folder = _folder_by_index(idx_s)
    if not folder or not has_any_folder_access(uid, folder):
        safe_answer_cb(call, "Access nahi hai", alert=True)
        return
    safe_answer_cb(call, f"Sending {folder}...")
    _send_folder_pass_batch(call.message.chat.id, uid, folder, offset=0)


# ================= ADMIN HANDLERS =================
def _approve_user_plan(uid, pid):
    _clear_pending_state(uid)
    exp = grant_plan_access(uid, pid)
    invalidate_user_grants_cache(uid)
    _invalidate_stats_and_recompute(force_reload=True)
    pname = get_plan_display_name(pid)
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)

    if is_folder_pass_id(pid) or is_folder_fwd_pass_id(pid):
        fname = _resolve_folder_name(folder_from_pass_id(pid))
        idx = _folder_index(fname)
        if idx >= 0:
            kb.add(telebot.types.InlineKeyboardButton(f"📂 Open {fname} (Save/Fwd)", callback_data=f"fp_fetch_{idx}"))
        kb.add(telebot.types.InlineKeyboardButton("📂 Folder Passes", callback_data="fp_menu"))
        note = "<b>Sirf isi folder ka Forward &amp; Gallery Save pass unlock hua hai!</b>"
    else:
        kb.add(telebot.types.InlineKeyboardButton("📥 Download Videos", callback_data="quick_download"))
        note = "<b>📥 DOWNLOAD VIDEOS button dabayein.</b>"

    try:
        bot.send_message(
            uid,
            f"<b>🎊 {html.escape(pname)} APPROVED!</b>\n"
            f"<b>⏳ EXPIRY: {format_expiry_text(exp)}</b>\n"
            f"{note}",
            reply_markup=kb,
            parse_mode="HTML",
        )
    except Exception:
        pass
    return exp


def _reject_user_request(uid):
    _clear_pending_state(uid)
    try:
        bot.send_message(
            uid,
            "<b>❌ PAYMENT REQUEST REJECTED</b>\n<b>Aap dubara screenshot bhej sakte hain.</b>",
            parse_mode="HTML",
        )
    except Exception:
        pass


@bot.callback_query_handler(func=lambda c: c.data == "adm_stop_state")
def adm_stop_state_cb(call):
    if not is_admin(call.from_user.id):
        return
    admin_id = call.from_user.id
    bc = active_broadcasts.get(admin_id)
    if bc:
        bc["stop"] = True
    state = admin_states.get(admin_id) or {}
    pid = state.get("plan_id")
    clear_admin_state(admin_id)
    safe_answer_cb(call, "Stopped")
    text, kb = _build_plan_detail_panel(pid) if pid else _build_admin_panel_menu()
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, f"<b>⏹ STOPPED</b>\n\n{text}", kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data == "adm_bc_stop")
def adm_bc_stop_cb(call):
    if not is_admin(call.from_user.id):
        return
    bc = active_broadcasts.get(call.from_user.id)
    if bc:
        bc["stop"] = True
    safe_answer_cb(call, "Broadcast stopping...", alert=True)


@bot.message_handler(commands=["stop", "cancel"])
def admin_stop_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    admin_id = msg.from_user.id
    bc = active_broadcasts.get(admin_id)
    if bc:
        bc["stop"] = True
    state = admin_states.get(admin_id) or {}
    pid = state.get("plan_id")
    clear_admin_state(admin_id)
    text, kb = _build_plan_detail_panel(pid) if pid else _build_admin_panel_menu()
    bot.send_message(msg.chat.id, f"<b>⏹ STOPPED</b>\n\n{text}", reply_markup=kb, parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data == "adm_panel_home")
def adm_panel_home_cb(call):
    if not is_admin(call.from_user.id):
        return
    clear_admin_state(call.from_user.id)
    safe_answer_cb(call)
    text, kb = _build_admin_panel_menu()
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data == "adm_panel_requests")
def adm_panel_requests_cb(call):
    if not is_admin(call.from_user.id):
        return
    safe_answer_cb(call)
    pending = get_pending() or []
    if not pending:
        kb = telebot.types.InlineKeyboardMarkup().add(telebot.types.InlineKeyboardButton("🛠 Back to Admin Panel", callback_data="adm_panel_home"))
        _edit_or_replace_menu(call.message.chat.id, call.message.message_id, "<b>❌ NO PENDING REQUESTS</b>", kb, getattr(call.message, "content_type", None), msg=call.message)
        return
    for d in pending:
        uid = d["user_id"]
        pid = get_config(f"pending_type_{uid}") or "ONLINE_VIP_PLAN"
        price, _, _ = get_effective_plan_price(uid, pid)
        pname = get_plan_display_name(pid)
        bot.send_photo(
            call.message.chat.id,
            d["file_id"],
            caption=f"<b>📩 USER:</b> {get_user_display_label(uid)}\n<b>📦 PLAN:</b> <b>{html.escape(pname)}</b> • ₹{price}",
            reply_markup=_build_admin_payment_kb(uid, pid),
            parse_mode="HTML",
        )


# --- BROADCAST CENTER (TARGETS + LIVE % + STOP) ---
@bot.callback_query_handler(func=lambda c: c.data == "adm_bc_home")
def adm_bc_home_cb(call):
    if not is_admin(call.from_user.id):
        return
    clear_admin_state(call.from_user.id)
    safe_answer_cb(call)
    snap = _get_stats_or_start_bg(force_reload=False)
    vip_lbl = get_plan_display_name("ONLINE_VIP_PLAN")
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        telebot.types.InlineKeyboardButton(f"📢 All Users ({len(snap.get('all_users') or [])})", callback_data="adm_bc_mode_ALL"),
        telebot.types.InlineKeyboardButton(f"✅ Buyers ({len(snap.get('buyers') or [])})", callback_data="adm_bc_mode_BUYERS"),
        telebot.types.InlineKeyboardButton(f"❌ Non-Buyers ({len(snap.get('non_buyers') or [])})", callback_data="adm_bc_mode_NON_BUYERS"),
        telebot.types.InlineKeyboardButton(f"👑 {vip_lbl} ({len(snap.get('vip_users') or [])})", callback_data="adm_bc_mode_VIP"),
        telebot.types.InlineKeyboardButton(f"📂 Folder Passes ({len(snap.get('folder_pass_users') or [])})", callback_data="adm_bc_mode_FOLDER_PASS"),
        telebot.types.InlineKeyboardButton(f"⏳ Expiring Soon ({len(snap.get('expiring_users') or [])})", callback_data="adm_bc_mode_EXPIRING"),
        telebot.types.InlineKeyboardButton("🛠 Back to Admin Panel", callback_data="adm_panel_home"),
    )
    _edit_or_replace_menu(
        call.message.chat.id,
        call.message.message_id,
        "<b>📢 Broadcast Center</b>\n<i>Target chunein aur Text, Photo ya Video bhejein (live % tracking + 429 retry).</i>",
        kb,
        getattr(call.message, "content_type", None),
        msg=call.message,
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_bc_mode_"))
def adm_bc_mode_cb(call):
    if not is_admin(call.from_user.id):
        return
    target = call.data.replace("adm_bc_mode_", "", 1)
    admin_states[call.from_user.id] = {"mode": "adm_broadcast", "bc_target": target}
    safe_answer_cb(call)
    send_admin_prompt(
        call.message.chat.id,
        call.from_user.id,
        f"<b>📢 Content bhejein ({html.escape(target)}):</b>\nText, Photo ya Video.",
        "adm_bc_home",
        "📢 Back to Broadcast Center",
    )


def _send_broadcast_item(uid, payload, kb):
    kind = payload.get("kind")
    text = payload.get("text") or ""
    file_id = payload.get("file_id")
    if kind == "photo" and file_id:
        cap = f"<b>📢 OFFER / UPDATE</b>\n\n{html.escape(text)}" if text else "<b>📢 OFFER / UPDATE</b>"
        bot.send_photo(uid, file_id, caption=cap, reply_markup=kb, parse_mode="HTML")
    elif kind == "video" and file_id:
        cap = f"<b>📢 OFFER / UPDATE</b>\n\n{html.escape(text)}" if text else "<b>📢 OFFER / UPDATE</b>"
        bot.send_video(uid, file_id, caption=cap, reply_markup=kb, parse_mode="HTML")
    else:
        bot.send_message(uid, f"<b>📢 OFFER / UPDATE</b>\n\n{html.escape(text)}", reply_markup=kb, parse_mode="HTML")


def _run_slow_broadcast(admin_id, admin_chat_id, target, payload):
    snap = _get_stats_or_start_bg(force_reload=True)
    if target == "BUYERS":
        uids = list(snap.get("buyers") or [])
    elif target == "NON_BUYERS":
        uids = list(snap.get("non_buyers") or [])
    elif target == "VIP":
        uids = list(snap.get("vip_users") or [])
    elif target == "FOLDER_PASS":
        uids = list(snap.get("folder_pass_users") or [])
    elif target == "EXPIRING":
        uids = list(snap.get("expiring_users") or [])
    else:
        uids = list(snap.get("all_users") or [])

    total = len(uids)
    tracker = {"stop": False, "sent": 0, "failed": 0, "total": total, "target": target}
    active_broadcasts[admin_id] = tracker

    stop_kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    stop_kb.add(telebot.types.InlineKeyboardButton("⏹ Stop Broadcast", callback_data="adm_bc_stop"))
    prog_msg = bot.send_message(
        admin_chat_id,
        f"<b>📢 Broadcast ({html.escape(target)}) • 0%</b>\nTotal: <b>{total}</b> • Sent: <b>0</b> • Failed: <b>0</b>",
        reply_markup=stop_kb,
        parse_mode="HTML",
    )

    user_kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    user_kb.add(telebot.types.InlineKeyboardButton("📦 All Plans & Bundles", callback_data="plans_menu"))

    for idx, u in enumerate(uids, start=1):
        if tracker["stop"]:
            break
        try:
            _send_broadcast_item(u, payload, user_kb)
            tracker["sent"] += 1
        except Exception as e:
            err = str(e)
            if "429" in err or "Too Many Requests" in err:
                retry_s = 5
                for tok in err.replace(":", " ").split():
                    if tok.isdigit():
                        retry_s = max(2, min(30, int(tok)))
                        break
                time.sleep(retry_s)
                try:
                    _send_broadcast_item(u, payload, user_kb)
                    tracker["sent"] += 1
                except Exception:
                    tracker["failed"] += 1
            else:
                tracker["failed"] += 1

        if idx % 10 == 0 or idx == total:
            rem = total - idx
            pct = int((idx * 100) / total) if total else 100
            try:
                bot.edit_message_text(
                    f"<b>📢 Broadcast ({html.escape(target)}) • {pct}%</b>\n"
                    f"• Sent: <b>{tracker['sent']}</b> • Failed: <b>{tracker['failed']}</b> • Left: <b>{rem}</b>",
                    admin_chat_id,
                    prog_msg.message_id,
                    reply_markup=stop_kb if rem > 0 and not tracker["stop"] else None,
                    parse_mode="HTML",
                )
            except Exception:
                pass
        time.sleep(0.08)

    pct_done = int(((tracker["sent"] + tracker["failed"]) * 100) / total) if total else 100
    status_lbl = "⏹ STOPPED" if tracker["stop"] else "✅ COMPLETED"
    active_broadcasts.pop(admin_id, None)
    try:
        bot.edit_message_text(
            f"<b>{status_lbl} ({html.escape(target)}) • {pct_done}%</b>\n"
            f"• Total: <b>{total}</b> • Sent: <b>{tracker['sent']}</b> • Failed: <b>{tracker['failed']}</b>",
            admin_chat_id,
            prog_msg.message_id,
            parse_mode="HTML",
        )
    except Exception:
        pass


# --- PLAN USERS & FIND USER ---
@bot.callback_query_handler(func=lambda c: c.data == "adm_pu_home")
def adm_pu_home_cb(call):
    if not is_admin(call.from_user.id):
        return
    safe_answer_cb(call)
    text, kb = _build_plan_users_home(force_reload=False)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data == "adm_pu_sync")
def adm_pu_sync_cb(call):
    if not is_admin(call.from_user.id):
        return
    _invalidate_stats_and_recompute(force_reload=True)
    safe_answer_cb(call, "Sync started", alert=True)
    text, kb = _build_plan_users_home(force_reload=False)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_pu_plan_"))
def adm_pu_plan_cb(call):
    if not is_admin(call.from_user.id):
        return
    raw = call.data.replace("adm_pu_plan_", "", 1)
    pkey, page_s = raw.rsplit("_", 1)
    pid = _resolve_key(_plan_user_keys, pkey)
    page = int(page_s) if page_s.isdigit() else 0
    safe_answer_cb(call)
    text, kb = _build_plan_users_page(pid, page=page, force_reload=False)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data == "adm_fu_home")
def adm_fu_home_cb(call):
    if not is_admin(call.from_user.id):
        return
    admin_states[call.from_user.id] = {"mode": "adm_find_user"}
    safe_answer_cb(call)
    send_admin_prompt(call.message.chat.id, call.from_user.id, "<b>🔍 ID, @username ya Name bhejein:</b>", "adm_panel_home", "🛠 Back to Admin Panel")


# --- FOLDERS & VIDEO ADD / DELETE ---
@bot.callback_query_handler(func=lambda c: c.data == "adm_folders_menu")
def adm_folders_menu_cb(call):
    if not is_admin(call.from_user.id):
        return
    clear_admin_state(call.from_user.id)
    safe_answer_cb(call)
    folders = get_cached_folders()
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for f in folders:
        price = get_folder_pass_price(f, "49")
        fwd_price = get_folder_fwd_price(f, "99")
        cnt = len(get_cached_folder_videos(f))
        fkey = _short_key(_folder_keys, f)
        kb.add(telebot.types.InlineKeyboardButton(f"📂 {f} ({cnt} Vids • ₹{price} • FWD ₹{fwd_price})", callback_data=f"adm_f_open_{fkey}"))
    kb.row(
        telebot.types.InlineKeyboardButton("➕ Create Folder", callback_data="adm_f_create"),
        telebot.types.InlineKeyboardButton("🛠 Admin Panel", callback_data="adm_panel_home"),
    )
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, "<b>📂 Folder &amp; Pass Manager</b>", kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data == "adm_f_create")
def adm_f_create_cb(call):
    if not is_admin(call.from_user.id):
        return
    admin_states[call.from_user.id] = {"mode": "adm_create_folder"}
    safe_answer_cb(call)
    send_admin_prompt(call.message.chat.id, call.from_user.id, "<b>➕ Naye folder ka naam bhejein:</b>", "adm_folders_menu", "📂 Back to Folders")


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_f_open_"))
def adm_folder_open_cb(call):
    if not is_admin(call.from_user.id):
        return
    clear_admin_state(call.from_user.id)
    safe_answer_cb(call)
    fkey = call.data.replace("adm_f_open_", "", 1)
    fname = _resolve_key(_folder_keys, fkey)
    price = get_folder_pass_price(fname, "49")
    fwd_price = get_folder_fwd_price(fname, "99")
    cnt = len(get_cached_folder_videos(fname))
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("📥 Add Video", callback_data=f"adm_f_addvid_{fkey}"),
        telebot.types.InlineKeyboardButton("🗑 Delete Folder", callback_data=f"adm_f_del_{fkey}"),
        telebot.types.InlineKeyboardButton("💰 Pass Price ₹", callback_data=f"adm_f_price_{fkey}"),
        telebot.types.InlineKeyboardButton("📤 FWD Price ₹", callback_data=f"adm_f_fwdprice_{fkey}"),
    )
    kb.add(telebot.types.InlineKeyboardButton("📂 Back to Folders", callback_data="adm_folders_menu"))
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, f"<b>📂 {html.escape(fname)}</b> • {cnt} vids\nPass: ₹{price} • FWD: ₹{fwd_price}", kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_f_addvid_"))
def adm_f_addvid_cb(call):
    if not is_admin(call.from_user.id):
        return
    fkey = call.data.replace("adm_f_addvid_", "", 1)
    fname = _resolve_key(_folder_keys, fkey)
    admin_states[call.from_user.id] = {"mode": "adm_folder_add_video", "folder": fname}
    safe_answer_cb(call)
    send_admin_prompt(call.message.chat.id, call.from_user.id, f"<b>📥 {html.escape(fname)} me video bhejein:</b>", f"adm_f_open_{fkey}", "📂 Back to Folder")


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_f_del_"))
def adm_f_del_cb(call):
    if not is_admin(call.from_user.id):
        return
    fkey = call.data.replace("adm_f_del_", "", 1)
    fname = _resolve_key(_folder_keys, fkey)
    delete_folder_safe(fname)
    safe_answer_cb(call, f"Deleted {fname} & synced user side", alert=True)
    adm_folders_menu_cb(call)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_f_price_"))
def adm_f_price_cb(call):
    if not is_admin(call.from_user.id):
        return
    fkey = call.data.replace("adm_f_price_", "", 1)
    fname = _resolve_key(_folder_keys, fkey)
    admin_states[call.from_user.id] = {"mode": "adm_folder_price", "folder": fname}
    safe_answer_cb(call)
    send_admin_prompt(call.message.chat.id, call.from_user.id, f"<b>💰 {html.escape(fname)} pass price bhejein:</b>", f"adm_f_open_{fkey}", "📂 Back to Folder")


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_f_fwdprice_"))
def adm_f_fwdprice_cb(call):
    if not is_admin(call.from_user.id):
        return
    fkey = call.data.replace("adm_f_fwdprice_", "", 1)
    fname = _resolve_key(_folder_keys, fkey)
    admin_states[call.from_user.id] = {"mode": "adm_folder_fwd_price", "folder": fname}
    safe_answer_cb(call)
    send_admin_prompt(call.message.chat.id, call.from_user.id, f"<b>📤 {html.escape(fname)} FWD price bhejein:</b>", f"adm_f_open_{fkey}", "📂 Back to Folder")


# --- PLANS, DELETE & SUB-PLAN PICKER ---
@bot.callback_query_handler(func=lambda c: c.data == "adm_plans_menu")
def adm_plans_menu_cb(call):
    if not is_admin(call.from_user.id):
        return
    clear_admin_state(call.from_user.id)
    safe_answer_cb(call)
    plans = load_plans(force_reload=True)
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for pid, p in plans.items():
        pname = get_plan_display_name(pid, plans)
        kb.add(telebot.types.InlineKeyboardButton(f"📦 {pname} • ₹{p.get('price') or '0'}", callback_data=f"adm_p_open_{pid}"))
    kb.row(
        telebot.types.InlineKeyboardButton("➕ Create New Plan", callback_data="adm_p_create"),
        telebot.types.InlineKeyboardButton("🛠 Admin Panel", callback_data="adm_panel_home"),
    )
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, "<b>🛠 Plans &amp; Pricing Manager</b>", kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_open_"))
def adm_plan_open_cb(call):
    if not is_admin(call.from_user.id):
        return
    clear_admin_state(call.from_user.id)
    safe_answer_cb(call)
    pid = call.data.replace("adm_p_open_", "", 1)
    text, kb = _build_plan_detail_panel(pid)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_delask_"))
def adm_plan_delask_cb(call):
    if not is_admin(call.from_user.id):
        return
    pid = call.data.replace("adm_p_delask_", "", 1)
    safe_answer_cb(call)
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("🗑 Yes, Delete Plan", callback_data=f"adm_p_delok_{pid}"),
        telebot.types.InlineKeyboardButton("❌ Cancel", callback_data=f"adm_p_open_{pid}"),
    )
    _edit_or_replace_menu(
        call.message.chat.id,
        call.message.message_id,
        f"<b>⚠️ Confirm Delete Plan:</b> <code>{html.escape(pid)}</code>?",
        kb,
        getattr(call.message, "content_type", None),
        msg=call.message,
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_delok_"))
def adm_plan_delok_cb(call):
    if not is_admin(call.from_user.id):
        return
    pid = call.data.replace("adm_p_delok_", "", 1)
    ok, msg = delete_plan_safe(pid)
    safe_answer_cb(call, msg, alert=True)
    if ok:
        adm_plans_menu_cb(call)
    else:
        text, kb = _build_plan_detail_panel(pid)
        _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_subtog_"))
def adm_plan_subtog_cb(call):
    if not is_admin(call.from_user.id):
        return
    rest = call.data.replace("adm_p_subtog_", "", 1)
    pid, sub_key = rest.rsplit("_", 1)
    sub_pid = _vresolve(sub_key)
    plans = load_plans(force_reload=True)
    p = plans.setdefault(pid, {})
    subs = list(p.get("included_plans") or [])
    if sub_pid in subs:
        subs = [x for x in subs if x != sub_pid]
        action = "Removed"
    else:
        subs.append(sub_pid)
        action = "Added"
    p["included_plans"] = subs
    if sub_pid == "ONLINE_VIP_PLAN":
        p["allow_vip_inside"] = "ONLINE_VIP_PLAN" in subs
    save_plans(plans)
    safe_answer_cb(call, f"{action} {sub_pid}", alert=False)
    text, kb = _build_subplan_picker_panel(pid)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_subman_"))
def adm_plan_subman_cb(call):
    if not is_admin(call.from_user.id):
        return
    pid = call.data.replace("adm_p_subman_", "", 1)
    admin_states[call.from_user.id] = {"mode": "adm_plan_addsub", "plan_id": pid}
    safe_answer_cb(call)
    send_admin_prompt(call.message.chat.id, call.from_user.id, "<b>➕ Manual PLAN_ID bhejein:</b>", f"adm_p_addsub_{pid}", "🔙 Back to Sub-Plans Picker")


@bot.callback_query_handler(func=lambda c: c.data == "adm_p_create")
def adm_plan_create_cb(call):
    if not is_admin(call.from_user.id):
        return
    admin_states[call.from_user.id] = {"mode": "adm_create_plan"}
    safe_answer_cb(call)
    send_admin_prompt(call.message.chat.id, call.from_user.id, "<b>➕ Plan format:</b> <code>ID|Name|Price|Days</code>", "adm_plans_menu", "📦 Back to Plans Manager")


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_fmanage_"))
def adm_plan_fmanage_cb(call):
    if not is_admin(call.from_user.id):
        return
    pid = call.data.replace("adm_p_fmanage_", "", 1)
    safe_answer_cb(call)
    text, kb = _build_plan_folders_manage_panel(pid)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_rmf_"))
def adm_plan_rmf_cb(call):
    if not is_admin(call.from_user.id):
        return
    rest = call.data.replace("adm_p_rmf_", "", 1)
    pid, fkey = rest.rsplit("_", 1)
    fname = _pfresolve(fkey)
    action = _toggle_plan_folder(pid, fname)
    safe_answer_cb(call, f"{fname} {action}", alert=False)
    text, kb = _build_plan_folders_manage_panel(pid)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_vf_"))
def adm_plan_vf_cb(call):
    if not is_admin(call.from_user.id):
        return
    rest = call.data.replace("adm_p_vf_", "", 1)
    pid, page_s = rest.rsplit("_", 1)
    page = int(page_s) if page_s.isdigit() else 0
    safe_answer_cb(call)
    text, kb = _build_plan_vault_picker_panel(pid, page=page)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_tvf_"))
def adm_plan_tvf_cb(call):
    if not is_admin(call.from_user.id):
        return
    rest = call.data.replace("adm_p_tvf_", "", 1)
    pid, page_s, fkey = rest.rsplit("_", 2)
    page = int(page_s) if page_s.isdigit() else 0
    fname = _pfresolve(fkey)
    action = _toggle_plan_folder(pid, fname)
    safe_answer_cb(call, f"{fname} {action}", alert=False)
    text, kb = _build_plan_vault_picker_panel(pid, page=page)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_allvf_"))
def adm_plan_allvf_cb(call):
    if not is_admin(call.from_user.id):
        return
    rest = call.data.replace("adm_p_allvf_", "", 1)
    pid, page_s = rest.rsplit("_", 1)
    page = int(page_s) if page_s.isdigit() else 0
    added, total = _add_all_vault_folders_to_plan(pid)
    safe_answer_cb(call, f"Added {added} (Total: {total})", alert=True)
    text, kb = _build_plan_vault_picker_panel(pid, page=page)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_demos_"))
def adm_plan_demos_cb(call):
    if not is_admin(call.from_user.id):
        return
    safe_answer_cb(call)
    pid = call.data.replace("adm_p_demos_", "", 1)
    text, kb = _build_plan_demos_manager(pid)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_editdemot_"))
def adm_plan_editdemot_cb(call):
    if not is_admin(call.from_user.id):
        return
    rest = call.data.replace("adm_p_editdemot_", "", 1)
    pid, idx_s = rest.rsplit("_", 1)
    idx = int(idx_s) if idx_s.isdigit() else 0
    demos = _get_plan_demos_list(load_plans().get(pid) or {})
    cur_text = (demos[idx].get("text") if 0 <= idx < len(demos) else "") or ""
    admin_states[call.from_user.id] = {"mode": "adm_edit_demo_text", "plan_id": pid, "demo_idx": idx}
    safe_answer_cb(call)
    cur_block = f"\n<b>Current:</b> <code>{html.escape(cur_text)}</code>" if cur_text else ""
    send_admin_prompt(call.message.chat.id, call.from_user.id, f"<b>✏️ Demo #{idx + 1} text bhejein:</b>{cur_block}", f"adm_p_demos_{pid}", "🎬 Back to Demos")


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_prevdemo_"))
def adm_plan_prevdemo_cb(call):
    if not is_admin(call.from_user.id):
        return
    rest = call.data.replace("adm_p_prevdemo_", "", 1)
    pid, idx_s = rest.rsplit("_", 1)
    idx = int(idx_s) if idx_s.isdigit() else 0
    demos = _get_plan_demos_list(load_plans().get(pid) or {})
    if idx >= len(demos):
        safe_answer_cb(call, "Demo not found", alert=True)
        return
    d = demos[idx]
    safe_answer_cb(call)
    cap = f"<b>DEMO #{idx + 1}</b>\n{html.escape(d.get('text') or '')}"
    if d.get("type") == "video" and d.get("file_id"):
        bot.send_video(call.message.chat.id, d["file_id"], caption=cap, parse_mode="HTML", protect_content=True)
    elif d.get("type") == "photo" and d.get("file_id"):
        bot.send_photo(call.message.chat.id, d["file_id"], caption=cap, parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_deldemoi_"))
def adm_plan_deldemoi_cb(call):
    if not is_admin(call.from_user.id):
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
    p["demos"] = demos
    p["deleted_demos"] = list(p.get("deleted_demos") or []) + [removed]
    _sync_plan_demo_pointer(p)
    save_plans(plans)
    safe_answer_cb(call, f"Demo #{idx + 1} trash me gaya", alert=True)
    text, kb = _build_plan_demos_manager(pid)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_restoredemo_"))
def adm_plan_restoredemo_cb(call):
    if not is_admin(call.from_user.id):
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
    p["demos"] = _get_plan_demos_list(p) + [restored]
    p["deleted_demos"] = trash
    _sync_plan_demo_pointer(p)
    save_plans(plans)
    safe_answer_cb(call, "Demo restored", alert=True)
    text, kb = _build_plan_demos_manager(pid)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_togfwd_"))
def adm_plan_togfwd_cb(call):
    if not is_admin(call.from_user.id):
        return
    pid = call.data.replace("adm_p_togfwd_", "", 1)
    plans = load_plans()
    p = plans.setdefault(pid, {})
    p["includes_forward"] = not p.get("includes_forward", True)
    save_plans(plans)
    safe_answer_cb(call, f"Forward: {'ON' if p['includes_forward'] else 'OFF'}", alert=True)
    text, kb = _build_plan_detail_panel(pid)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_addsub_"))
def adm_plan_addsub_cb(call):
    if not is_admin(call.from_user.id):
        return
    pid = call.data.replace("adm_p_addsub_", "", 1)
    safe_answer_cb(call)
    text, kb = _build_subplan_picker_panel(pid)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_p_"))
def adm_plan_action_cb(call):
    if not is_admin(call.from_user.id):
        return
    data = call.data
    uid = call.from_user.id
    for prefix, mode, prompt in [
        ("adm_p_price_", "adm_plan_price", "<b>💰 Naya price bhejein:</b>"),
        ("adm_p_days_", "adm_plan_days", "<b>⏳ Validity days (0 = LIFETIME):</b>"),
        ("adm_p_adddemo_", "set_plan_demo", "<b>🎬 Demo video/photo + caption bhejein:</b>"),
        ("adm_p_addvid_", "add_plan_video", "<b>📥 Plan me video bhejein:</b>"),
        ("adm_p_linkfld_", "adm_plan_linkfld", "<b>📂 Folder ka naam bhejein:</b>"),
        ("adm_p_rename_", "adm_plan_rename", "<b>✏️ Naya naam bhejein:</b>"),
    ]:
        if data.startswith(prefix):
            pid = data.replace(prefix, "", 1)
            admin_states[uid] = {"mode": mode, "plan_id": pid}
            safe_answer_cb(call)
            send_admin_prompt(call.message.chat.id, uid, prompt, f"adm_p_open_{pid}", "📦 Back to Plan")
            return


@bot.callback_query_handler(func=lambda c: c.data == "adm_settings_menu")
def adm_settings_menu_cb(call):
    if not is_admin(call.from_user.id):
        return
    clear_admin_state(call.from_user.id)
    safe_answer_cb(call)
    upi = _get_default_upi() or "Not set"
    has_img = "Yes" if get_config("start_image") else "No"
    text = f"<b>⚙️ Bot &amp; UPI Settings</b>\n• UPI: <code>{html.escape(upi)}</code>\n• Start Image: <b>{has_img}</b>"
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        telebot.types.InlineKeyboardButton("📌 Set Default UPI ID", callback_data="adm_s_upi"),
        telebot.types.InlineKeyboardButton("🖼 Update Start Image", callback_data="adm_s_img"),
        telebot.types.InlineKeyboardButton("✏️ Update Start Text", callback_data="adm_s_text"),
        telebot.types.InlineKeyboardButton("🔄 Sync VIP & Stats", callback_data="adm_panel_sync"),
        telebot.types.InlineKeyboardButton("🛠 Back to Admin Panel", callback_data="adm_panel_home"),
    )
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data == "adm_s_upi")
def adm_s_upi_cb(call):
    if not is_admin(call.from_user.id):
        return
    admin_states[call.from_user.id] = {"mode": "adm_set_upi"}
    safe_answer_cb(call)
    send_admin_prompt(call.message.chat.id, call.from_user.id, "<b>📌 Naya UPI ID bhejein:</b>", "adm_settings_menu", "⚙️ Back to Settings")


@bot.callback_query_handler(func=lambda c: c.data == "adm_s_img")
def adm_s_img_cb(call):
    if not is_admin(call.from_user.id):
        return
    admin_states[call.from_user.id] = {"mode": "adm_set_start_img"}
    safe_answer_cb(call)
    send_admin_prompt(call.message.chat.id, call.from_user.id, "<b>🖼 Naya Start Image photo bhejein:</b>", "adm_settings_menu", "⚙️ Back to Settings")


@bot.callback_query_handler(func=lambda c: c.data == "adm_s_text")
def adm_s_text_cb(call):
    if not is_admin(call.from_user.id):
        return
    admin_states[call.from_user.id] = {"mode": "adm_set_start_text"}
    safe_answer_cb(call)
    send_admin_prompt(call.message.chat.id, call.from_user.id, "<b>✏️ Naya Start Message text bhejein:</b>", "adm_settings_menu", "⚙️ Back to Settings")


@bot.callback_query_handler(func=lambda c: c.data == "adm_panel_sync")
def adm_panel_sync_cb(call):
    if not is_admin(call.from_user.id):
        return
    seed_existing_videos_and_folders_into_plans()
    invalidate_folder_videos_cache()
    invalidate_plans_cache()
    _invalidate_stats_and_recompute(force_reload=True)
    safe_answer_cb(call, "Synced!", alert=True)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_app_"))
def adm_approve_cb(call):
    if not is_admin(call.from_user.id):
        return
    cap = (call.message.caption or "") if call.message else ""
    if "APPROVED" in cap or "REJECTED" in cap:
        safe_answer_cb(call, "Already processed", alert=True)
        return
    uid, pid = _parse_pay_cb(call.data, "adm_app_")
    if uid is None or not pid:
        safe_answer_cb(call, "Invalid user ID", alert=True)
        return
    exp = _approve_user_plan(uid, pid)
    _mark_admin_payment_msg_status(call, f"✅ APPROVED ({pid}) • {format_expiry_text(exp)}", uid, pid, is_final=True)
    safe_answer_cb(call, f"Approved {uid}", alert=False)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_rej_"))
def adm_reject_cb(call):
    if not is_admin(call.from_user.id):
        return
    cap = (call.message.caption or "") if call.message else ""
    if "APPROVED" in cap or "REJECTED" in cap:
        safe_answer_cb(call, "Already processed", alert=True)
        return
    uid, pid = _parse_pay_cb(call.data, "adm_rej_")
    if uid is None:
        safe_answer_cb(call, "Invalid user ID", alert=True)
        return
    pid = pid or "ONLINE_VIP_PLAN"
    _reject_user_request(uid)
    _mark_admin_payment_msg_status(call, f"❌ REJECTED ({pid})", uid, pid, is_final=True)
    safe_answer_cb(call, f"Rejected {uid}", alert=False)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_rev_"))
def adm_revoke_cb(call):
    if not is_admin(call.from_user.id):
        return
    uid, pid = _parse_pay_cb(call.data, "adm_rev_")
    if uid is None or not pid:
        safe_answer_cb(call, "Invalid user ID", alert=True)
        return
    revoke_plan_access(uid, pid, notify_user=True)
    invalidate_user_grants_cache(uid)
    _invalidate_stats_and_recompute(force_reload=True)
    safe_answer_cb(call, f"Revoked {pid} & notified {uid}", alert=True)

    if getattr(call.message, "photo", None):
        _mark_admin_payment_msg_status(call, f"🚫 REVOKED ({pid})", uid, pid, is_final=(pid == "ALL"))
    else:
        text, kb = _build_user_detail_card(uid)
        _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data in {"adm_plan_stats_btn", "adm_stats_rf"})
def adm_stats_home_cb(call):
    if not is_admin(call.from_user.id):
        return
    force = call.data == "adm_stats_rf"
    if force:
        _invalidate_stats_and_recompute(force_reload=True)
    safe_answer_cb(call, "Syncing..." if force else None)
    text, kb = _build_user_stats_home(force_reload=False)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_st_list_"))
def adm_stats_list_cb(call):
    if not is_admin(call.from_user.id):
        return
    raw = call.data.replace("adm_st_list_", "", 1)
    bkey, page_s = raw.rsplit("_", 1)
    bucket = _resolve_key(_stats_bucket_keys, bkey)
    page = int(page_s) if page_s.isdigit() else 0
    safe_answer_cb(call)
    text, kb = _build_stats_user_page(bucket=bucket, page=page, force_reload=False)
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_ud_"))
def adm_user_detail_cb(call):
    if not is_admin(call.from_user.id):
        return
    uid_s = call.data.replace("adm_ud_", "", 1).strip()
    if not uid_s.isdigit():
        safe_answer_cb(call, "Invalid user ID", alert=True)
        return
    safe_answer_cb(call)
    text, kb = _build_user_detail_card(int(uid_s))
    _edit_or_replace_menu(call.message.chat.id, call.message.message_id, text, kb, getattr(call.message, "content_type", None), msg=call.message)


@bot.callback_query_handler(func=lambda c: c.data == "noop")
def noop_cb(call):
    safe_answer_cb(call)


# ================= CHANNEL, DOCUMENT & MEDIA =================
@bot.channel_post_handler(content_types=["video", "document"])
def auto_save_channel(msg):
    file_id = None
    if msg.content_type == "video" and msg.video:
        file_id = msg.video.file_id
    elif msg.content_type == "document" and msg.document:
        mime = (msg.document.mime_type or "").lower()
        if mime.startswith("video/"):
            file_id = msg.document.file_id
    if not file_id:
        return
    target_folder = channel_folder
    cap = (msg.caption or "").strip()
    if cap.startswith("#"):
        tag = cap.split()[0].lstrip("#").strip()
        if tag:
            target_folder = tag
    add_video_to_folder_safe(target_folder, file_id)
    invalidate_folder_videos_cache(target_folder)


@bot.message_handler(content_types=["document"])
def handle_backup_doc(msg):
    if not is_admin(msg.from_user.id):
        return
    state = admin_states.get(msg.from_user.id) or {}
    if state.get("mode") != "adm_vault_restore_json":
        return
    doc = msg.document
    if not doc or not (doc.file_name or "").lower().endswith(".json"):
        bot.reply_to(msg, "<b>❌ Valid .json backup file bhejein.</b>", parse_mode="HTML")
        return
    try:
        file_info = bot.get_file(doc.file_id)
        data = bot.download_file(file_info.file_path)
        bundle = json.loads(data.decode("utf-8"))
        ok, res = _restore_backup_bundle(bundle, merge=True)
        clear_admin_state(msg.from_user.id)
        bot.reply_to(msg, f"<b>{'✅' if ok else '❌'} {html.escape(res)}</b>", parse_mode="HTML")
    except Exception as e:
        bot.reply_to(msg, f"<b>❌ Restore error:</b> <code>{html.escape(str(e))}</code>", parse_mode="HTML")


@bot.message_handler(commands=["admin"])
def admin_panel(msg):
    if not is_admin(msg.from_user.id):
        return
    clear_admin_state(msg.from_user.id)
    text, kb = _build_admin_panel_menu()
    bot.send_message(msg.chat.id, text, reply_markup=kb, parse_mode="HTML")


@bot.message_handler(content_types=["photo", "video"])
def handle_media(msg):
    track_user(msg.from_user.id, msg.from_user)
    uid = msg.from_user.id
    state = admin_states.get(uid)
    if is_admin(uid) and isinstance(state, dict):
        if is_stop_command(msg.caption):
            pid = state.get("plan_id")
            clear_admin_state(uid)
            text, kb = _build_plan_detail_panel(pid) if pid else _build_admin_panel_menu()
            bot.reply_to(msg, f"<b>⏹ STOPPED</b>\n\n{text}", reply_markup=kb, parse_mode="HTML")
            return
        mode = state.get("mode")
        pid = state.get("plan_id")
        if mode == "adm_set_start_img" and msg.content_type == "photo":
            fid = msg.photo[-1].file_id
            set_config("start_image", fid)
            clear_admin_state(uid)
            bot.reply_to(msg, "<b>✅ Start Image updated.</b>", parse_mode="HTML")
            return
        if mode == "adm_broadcast":
            target = state.get("bc_target") or "ALL"
            clear_admin_state(uid)
            mtype = "video" if msg.content_type == "video" else "photo"
            fid = msg.video.file_id if mtype == "video" else msg.photo[-1].file_id
            payload = {"kind": mtype, "file_id": fid, "text": (msg.caption or "").strip()}
            threading.Thread(target=_run_slow_broadcast, args=(uid, msg.chat.id, target, payload), daemon=True).start()
            return
        if mode == "adm_vault_add_video" and msg.content_type == "video":
            vfid = state.get("vault_folder_id")
            fname = state.get("folder") or "DEFAULT"
            if vfid:
                vs.add_vault_video(vfid, msg.video.file_id)
            add_video_to_folder_safe(fname, msg.video.file_id)
            bot.reply_to(msg, f"<b>✅ Added to {html.escape(fname)}</b> <i>(/stop to exit)</i>", parse_mode="HTML")
            return
        if mode == "adm_folder_add_video" and msg.content_type == "video":
            fname = state.get("folder") or "DEFAULT"
            add_video_to_folder_safe(fname, msg.video.file_id)
            clear_admin_state(uid)
            bot.reply_to(msg, f"<b>✅ Added to {html.escape(fname)}</b>", parse_mode="HTML")
            return
        if mode == "set_plan_demo" and pid:
            plans = load_plans(force_reload=True)
            p = plans.setdefault(pid, {"videos": [], "demos": [], "deleted_demos": [], "folders": []})
            mtype = "video" if msg.content_type == "video" else "photo"
            fid = msg.video.file_id if mtype == "video" else msg.photo[-1].file_id
            p["demos"] = list(p.get("demos") or []) + [{"file_id": fid, "type": mtype, "text": (msg.caption or "").strip()}]
            _sync_plan_demo_pointer(p)
            save_plans(plans)
            clear_admin_state(uid)
            text, kb = _build_plan_detail_panel(pid)
            bot.reply_to(msg, f"<b>✅ DEMO ADDED</b>\n\n{text}", reply_markup=kb, parse_mode="HTML")
            return
        if mode == "add_plan_video" and pid and msg.content_type == "video":
            plans = load_plans(force_reload=True)
            vids = plans.setdefault(pid, {}).setdefault("videos", [])
            if msg.video.file_id not in vids:
                vids.append(msg.video.file_id)
                save_plans(plans)
            clear_admin_state(uid)
            bot.reply_to(msg, f"<b>✅ VIDEO ADDED TO {html.escape(pid)}</b>", parse_mode="HTML")
            return

    if msg.content_type == "photo":
        pid = user_pending_folder.get(uid) or get_config(f"pending_type_{uid}") or "ONLINE_VIP_PLAN"
        if _has_real_pending_request(uid):
            text, kb = build_screenshot_received_message(uid, pid, already_pending=True)
            bot.send_message(msg.chat.id, text, reply_markup=kb, parse_mode="HTML")
            return
        file_id = msg.photo[-1].file_id
        add_pending(uid, file_id)
        set_config(f"pending_type_{uid}", pid)
        set_config(f"pending_active_{uid}", "1")
        user_dl_awaiting_ss.discard((msg.chat.id, uid))
        notify_admin_payment_request(uid, pid, file_id)
        text, kb = build_screenshot_received_message(uid, pid, already_pending=False)
        bot.send_message(msg.chat.id, text, reply_markup=kb, parse_mode="HTML")


@bot.message_handler(func=lambda m: is_admin(m.from_user.id) and isinstance(admin_states.get(m.from_user.id), dict))
def admin_state_text_handler(msg):
    admin_id = msg.from_user.id
    state = admin_states.get(admin_id) or {}
    mode = state.get("mode")
    raw = (msg.text or "").strip()
    if not raw:
        return

    if is_stop_command(raw):
        pid = state.get("plan_id")
        clear_admin_state(admin_id)
        text, kb = _build_plan_detail_panel(pid) if pid else _build_admin_panel_menu()
        bot.send_message(msg.chat.id, f"<b>⏹ STOPPED</b>\n\n{text}", reply_markup=kb, parse_mode="HTML")
        return

    if mode == "adm_broadcast":
        target = state.get("bc_target") or "ALL"
        clear_admin_state(admin_id)
        payload = {"kind": "text", "text": raw}
        threading.Thread(target=_run_slow_broadcast, args=(admin_id, msg.chat.id, target, payload), daemon=True).start()
    elif mode == "adm_vault_create_folder":
        create_folder_safe(raw)
        clear_admin_state(admin_id)
        text, kb = _build_vault_home_panel(force_reload=True)
        bot.send_message(msg.chat.id, f"<b>✅ Folder created: {html.escape(raw)}</b>\n\n{text}", reply_markup=kb, parse_mode="HTML")
    elif mode == "adm_create_folder":
        create_folder_safe(raw)
        clear_admin_state(admin_id)
        bot.send_message(msg.chat.id, f"<b>✅ Folder created: {html.escape(raw)}</b>", parse_mode="HTML")
    elif mode == "adm_find_user":
        target_uid = _resolve_user_id_query(raw)
        clear_admin_state(admin_id)
        if not target_uid:
            bot.send_message(msg.chat.id, "<b>❌ User nahi mila.</b>", parse_mode="HTML")
            return
        text, kb = _build_user_detail_card(target_uid)
        bot.send_message(msg.chat.id, text, reply_markup=kb, parse_mode="HTML")
    elif mode == "adm_edit_demo_text":
        pid = state.get("plan_id")
        idx = int(state.get("demo_idx") or 0)
        plans = load_plans(force_reload=True)
        p = plans.get(pid)
        demos = _get_plan_demos_list(p or {})
        if p and 0 <= idx < len(demos):
            demos[idx]["text"] = raw
            p["demos"] = demos
            _sync_plan_demo_pointer(p)
            save_plans(plans)
            clear_admin_state(admin_id)
            text, kb = _build_plan_demos_manager(pid)
            bot.send_message(msg.chat.id, f"<b>✅ Demo #{idx + 1} updated.</b>\n\n{text}", reply_markup=kb, parse_mode="HTML")
    elif mode == "adm_create_plan":
        parts = [x.strip() for x in raw.split("|")]
        if len(parts) >= 4 and parts[3].isdigit():
            pid, name, price, days = parts[0], parts[1], parts[2], int(parts[3])
            deleted = _load_deleted_plan_ids()
            if pid in deleted:
                deleted.discard(pid)
                set_config("deleted_plan_ids", json.dumps(list(deleted)[-500:]))
            plans = load_plans(force_reload=True)
            plans[pid] = {"name": name, "price": price, "days": days, "folders": [], "videos": [], "demos": [], "deleted_demos": [], "configured": True, "enabled": True}
            save_plans(plans)
            invalidate_plans_cache()
            clear_admin_state(admin_id)
            text, kb = _build_plan_detail_panel(pid)
            bot.send_message(msg.chat.id, text, reply_markup=kb, parse_mode="HTML")
        else:
            bot.reply_to(msg, "<b>❌ Format:</b> <code>ID|Name|Price|Days</code>", parse_mode="HTML")
    elif mode == "adm_plan_price":
        pid = state.get("plan_id")
        plans = load_plans(force_reload=True)
        plans.setdefault(pid, {})["price"] = raw
        if pid == "ONLINE_VIP_PLAN":
            set_config("price", raw)
        elif is_premium_plan_id(pid):
            set_config("premium_plan_price", raw)
        save_plans(plans)
        invalidate_plans_cache()
        clear_admin_state(admin_id)
        text, kb = _build_plan_detail_panel(pid)
        bot.send_message(msg.chat.id, f"<b>✅ Price updated to ₹{html.escape(raw)}</b>\n\n{text}", reply_markup=kb, parse_mode="HTML")
    elif mode == "adm_plan_days" and raw.isdigit():
        pid = state.get("plan_id")
        days = int(raw)
        plans = load_plans(force_reload=True)
        plans.setdefault(pid, {})["days"] = days
        if pid == "ONLINE_VIP_PLAN":
            set_config("vip_days", str(days))
        elif is_premium_plan_id(pid):
            set_config("premium_plan_days", str(days))
        save_plans(plans)
        invalidate_plans_cache()
        clear_admin_state(admin_id)
        text, kb = _build_plan_detail_panel(pid)
        bot.send_message(msg.chat.id, f"<b>✅ Validity updated: {days}d</b>\n\n{text}", reply_markup=kb, parse_mode="HTML")
    elif mode == "adm_plan_rename":
        pid = state.get("plan_id")
        plans = load_plans(force_reload=True)
        plans.setdefault(pid, {})["name"] = raw
        if pid == "ONLINE_VIP_PLAN":
            set_config("vip_plan_name", raw)
        elif is_premium_plan_id(pid):
            set_config("premium_plan_name", raw)
        save_plans(plans)
        invalidate_plans_cache()
        clear_admin_state(admin_id)
        text, kb = _build_plan_detail_panel(pid)
        bot.send_message(msg.chat.id, f"<b>✅ Renamed to {html.escape(raw)}</b>\n\n{text}", reply_markup=kb, parse_mode="HTML")
    elif mode == "adm_plan_linkfld":
        pid = state.get("plan_id")
        create_folder_safe(raw)
        plans = load_plans(force_reload=True)
        fl = plans.setdefault(pid, {}).setdefault("folders", [])
        if raw not in fl:
            fl.append(raw)
        save_plans(plans)
        invalidate_plans_cache()
        clear_admin_state(admin_id)
        text, kb = _build_plan_detail_panel(pid)
        bot.send_message(msg.chat.id, f"<b>✅ Folder linked: {html.escape(raw)}</b>\n\n{text}", reply_markup=kb, parse_mode="HTML")
    elif mode == "adm_plan_addsub":
        pid = state.get("plan_id")
        plans = load_plans(force_reload=True)
        subs = plans.setdefault(pid, {}).setdefault("included_plans", [])
        if raw not in subs:
            subs.append(raw)
        save_plans(plans)
        invalidate_plans_cache()
        clear_admin_state(admin_id)
        text, kb = _build_plan_detail_panel(pid)
        bot.send_message(msg.chat.id, f"<b>✅ Added sub-plan {html.escape(raw)}</b>\n\n{text}", reply_markup=kb, parse_mode="HTML")
    elif mode == "adm_folder_price":
        fname = state.get("folder")
        set_config(f"folder_price_{fname}", raw)
        clear_admin_state(admin_id)
        bot.send_message(msg.chat.id, f"<b>✅ {html.escape(fname)} pass price: ₹{html.escape(raw)}</b>", parse_mode="HTML")
    elif mode == "adm_folder_fwd_price":
        fname = state.get("folder")
        set_config(f"folder_fwd_price_{fname}", raw)
        clear_admin_state(admin_id)
        bot.send_message(msg.chat.id, f"<b>✅ {html.escape(fname)} FWD price: ₹{html.escape(raw)}</b>", parse_mode="HTML")
    elif mode == "adm_set_upi":
        set_config("upi_id", raw)
        invalidate_plans_cache()
        clear_admin_state(admin_id)
        bot.send_message(msg.chat.id, f"<b>✅ UPI updated:</b> <code>{html.escape(raw)}</code>", parse_mode="HTML")
    elif mode == "adm_set_start_text":
        set_config("start_text", raw)
        clear_admin_state(admin_id)
        bot.send_message(msg.chat.id, "<b>✅ Start text updated.</b>", parse_mode="HTML")


@bot.message_handler(func=lambda m: True)
def handle_text(msg):
    uid = msg.from_user.id
    track_user(uid, msg.from_user)
    text = (msg.text or "").strip()
    if text == "📥 Download":
        if has_vip_download_access(uid):
            kb, _ = _build_vip_categories_markup()
            vip_name = get_plan_display_name("ONLINE_VIP_PLAN")
            m = bot.send_message(msg.chat.id, f"<b>📥 {html.escape(vip_name)} — CATEGORIES</b>", reply_markup=kb, parse_mode="HTML")
            user_files_end_msg_id[(msg.chat.id, uid)] = m.message_id
        else:
            bot.send_message(msg.chat.id, "<b>🔒 Access nahi hai!</b>", parse_mode="HTML")
            send_plan_card_with_qr(msg.chat.id, uid, "ONLINE_VIP_PLAN", start_idx=0, demo_opened=True, denied_notice=False)
        return
    if text.startswith("/"):
        send_start_response(msg.chat.id, uid=uid)


def run_polling_forever():
    try:
        bot.delete_webhook(drop_pending_updates=False)
    except Exception:
        pass
    while True:
        try:
            bot.infinity_polling(
                skip_pending=False,
                timeout=30,
                long_polling_timeout=25,
                allowed_updates=["message", "callback_query", "channel_post"],
            )
        except Exception as e:
            print("Polling error:", e)
            time.sleep(3)


if __name__ == "__main__":
    run_polling_forever()
