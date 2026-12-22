import htmlimport json
import threading
import time

from db import get_config, get_folders, get_videos, set_config

_VAULT_LOCK = threading.RLock()
_VAULT_CACHE = {"ts": 0.0, "data": None}
_VAULT_TTL = 10.0


def _default_vault():
    return {
        "folders": {},          # fid -> {"id": fid, "name": str, "created_at": float}
        "videos": {},           # vid -> {"id": vid, "folder_id": fid, "file_id": str, "caption": str, "added_at": float}
        "passes_folders": [],   # ordered list of vault folder_ids shown in Folder Passes
        "download_folders": [], # ordered list of vault folder_ids shown in Download / Main VIP
        "migrated": False,
    }


def _gen_id(prefix, existing_keys):
    idx = len(existing_keys) + 1
    while True:
        cand = f"{prefix}_{idx}_{int(time.time()) % 10000}"
        if cand not in existing_keys:
            return cand
        idx += 1


def load_vault(force_reload=False):
    now = time.time()
    with _VAULT_LOCK:
        if not force_reload and _VAULT_CACHE["data"] is not None and (now - _VAULT_CACHE["ts"]) < _VAULT_TTL:
            return json.loads(json.dumps(_VAULT_CACHE["data"]))
        raw = get_config("media_vault_v1")
        data = _default_vault()
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    data["folders"] = parsed.get("folders") if isinstance(parsed.get("folders"), dict) else {}
                    data["videos"] = parsed.get("videos") if isinstance(parsed.get("videos"), dict) else {}
                    data["passes_folders"] = list(parsed.get("passes_folders") or [])
                    data["download_folders"] = list(parsed.get("download_folders") or [])
                    data["migrated"] = bool(parsed.get("migrated", False))
            except Exception:
                pass
        _VAULT_CACHE["data"] = data
        _VAULT_CACHE["ts"] = now
        return json.loads(json.dumps(data))


def save_vault(data):
    with _VAULT_LOCK:
        set_config("media_vault_v1", json.dumps(data))
        _VAULT_CACHE["data"] = json.loads(json.dumps(data))
        _VAULT_CACHE["ts"] = time.time()


def invalidate_vault_cache():
    with _VAULT_LOCK:
        _VAULT_CACHE["ts"] = 0.0
        _VAULT_CACHE["data"] = None


def find_vault_folder_by_name(vault, name):
    target = (name or "").strip().lower()
    if not target:
        return None
    for fid, f in (vault.get("folders") or {}).items():
        if (f.get("name") or "").strip().lower() == target:
            return fid
    return None


def create_vault_folder(name):
    clean = (name or "").strip()
    if not clean:
        return None
    with _VAULT_LOCK:
        vault = load_vault(force_reload=True)
        existing_id = find_vault_folder_by_name(vault, clean)
        if existing_id:
            return existing_id
        fid = _gen_id("vf", set(vault["folders"].keys()))
        vault["folders"][fid] = {"id": fid, "name": clean, "created_at": time.time()}
        if fid not in vault["passes_folders"]:
            vault["passes_folders"].append(fid)
        if fid not in vault["download_folders"]:
            vault["download_folders"].append(fid)
        save_vault(vault)
        return fid


def rename_vault_folder(folder_id, new_name):
    clean = (new_name or "").strip()
    if not clean:
        return False
    with _VAULT_LOCK:
        vault = load_vault(force_reload=True)
        if folder_id not in vault["folders"]:
            return False
        vault["folders"][folder_id]["name"] = clean
        save_vault(vault)
        return True


def add_vault_video(folder_id, file_id, caption=""):
    if not folder_id or not file_id:
        return None
    with _VAULT_LOCK:
        vault = load_vault(force_reload=True)
        if folder_id not in vault["folders"]:
            return None
        for vid, v in vault["videos"].items():
            if v.get("folder_id") == folder_id and v.get("file_id") == file_id:
                return vid
        vid = _gen_id("vv", set(vault["videos"].keys()))
        vault["videos"][vid] = {
            "id": vid,
            "folder_id": folder_id,
            "file_id": file_id,
            "caption": (caption or "").strip(),
            "added_at": time.time(),
        }
        save_vault(vault)
        return vid


def list_vault_folder_videos(vault, folder_id):
    vids = [v for v in (vault.get("videos") or {}).values() if v.get("folder_id") == folder_id]
    vids.sort(key=lambda x: float(x.get("added_at") or 0))
    return vids


def delete_vault_video_permanent(video_id):
    with _VAULT_LOCK:
        vault = load_vault(force_reload=True)
        removed = vault["videos"].pop(video_id, None)
        if not removed:
            return None
        save_vault(vault)
        return removed


def delete_vault_folder_permanent(folder_id):
    with _VAULT_LOCK:
        vault = load_vault(force_reload=True)
        removed_folder = vault["folders"].pop(folder_id, None)
        if not removed_folder:
            return None
        vault["videos"] = {k: v for k, v in vault["videos"].items() if v.get("folder_id") != folder_id}
        vault["passes_folders"] = [x for x in vault["passes_folders"] if x != folder_id]
        vault["download_folders"] = [x for x in vault["download_folders"] if x != folder_id]
        save_vault(vault)
        return removed_folder


def toggle_folder_in_list(list_key, folder_id):
    with _VAULT_LOCK:
        vault = load_vault(force_reload=True)
        if folder_id not in vault["folders"]:
            return False
        arr = list(vault.get(list_key) or [])
        if folder_id in arr:
            arr.remove(folder_id)
            active = False
        else:
            arr.append(folder_id)
            active = True
        vault[list_key] = arr
        save_vault(vault)
        return active


def get_folder_usage(vault, plans, folder_id):
    used_plans = []
    for pid, pdata in (plans or {}).items():
        if not isinstance(pdata, dict):
            continue
        f_ids = list(pdata.get("vault_folder_ids") or [])
        v_ids = set(pdata.get("vault_video_ids") or [])
        folder_vids = {v["id"] for v in (vault.get("videos") or {}).values() if v.get("folder_id") == folder_id}
        if folder_id in f_ids or (folder_vids and folder_vids.intersection(v_ids)):
            used_plans.append(pid)
    in_passes = folder_id in (vault.get("passes_folders") or [])
    in_download = folder_id in (vault.get("download_folders") or [])
    return {"plans": used_plans, "in_passes": in_passes, "in_download": in_download}


def get_video_usage(plans, video_id):
    used_plans = []
    for pid, pdata in (plans or {}).items():
        if not isinstance(pdata, dict):
            continue
        if video_id in (pdata.get("vault_video_ids") or []):
            used_plans.append(pid)
    return used_plans


def migrate_legacy_to_vault(plans):
    """Purane folders, folder_videos_*, aur plans[pid]['videos'] ko Vault me copy karta hai."""
    with _VAULT_LOCK:
        vault = load_vault(force_reload=True)
        changed = False

        # 1. DB folders + extra custom folders
        legacy_folders = []
        try:
            legacy_folders.extend(list(get_folders() or []))
        except Exception:
            pass
        raw_custom = get_config("custom_folders_list")
        if raw_custom:
            try:
                parsed = json.loads(raw_custom)
                if isinstance(parsed, list):
                    legacy_folders.extend(parsed)
            except Exception:
                pass

        for fname in legacy_folders:
            clean = str(fname or "").strip()
            if not clean:
                continue
            fid = find_vault_folder_by_name(vault, clean)
            if not fid:
                fid = _gen_id("vf", set(vault["folders"].keys()))
                vault["folders"][fid] = {"id": fid, "name": clean, "created_at": time.time()}
                changed = True
            if fid not in vault["passes_folders"]:
                vault["passes_folders"].append(fid)
                changed = True
            if fid not in vault["download_folders"]:
                vault["download_folders"].append(fid)
                changed = True

            # Folder videos
            vids = []
            try:
                vids.extend(list(get_videos(clean) or []))
            except Exception:
                pass
            raw_extra = get_config(f"folder_videos_{clean}")
            if raw_extra:
                try:
                    ex = json.loads(raw_extra)
                    if isinstance(ex, list):
                        vids.extend(ex)
                except Exception:
                    pass
            existing_fids = {v.get("file_id") for v in vault["videos"].values() if v.get("folder_id") == fid}
            for item in vids:
                file_id = item.get("file_id") if isinstance(item, dict) else item
                if file_id and file_id not in existing_fids:
                    vid = _gen_id("vv", set(vault["videos"].keys()))
                    vault["videos"][vid] = {
                        "id": vid,
                        "folder_id": fid,
                        "file_id": file_id,
                        "caption": "",
                        "added_at": time.time(),
                    }
                    existing_fids.add(file_id)
                    changed = True

        # 2. Plan-level videos & folders ko vault pointers me link karein
        uncat_fid = find_vault_folder_by_name(vault, "Imported Videos")
        for pid, pdata in (plans or {}).items():
            if not isinstance(pdata, dict):
                continue
            pdata.setdefault("vault_folder_ids", [])
            pdata.setdefault("vault_video_ids", [])

            for fname in list(pdata.get("folders") or []):
                fid = find_vault_folder_by_name(vault, fname)
                if fid and fid not in pdata["vault_folder_ids"]:
                    pdata["vault_folder_ids"].append(fid)
                    changed = True

            for item in list(pdata.get("videos") or []):
                file_id = item.get("file_id") if isinstance(item, dict) else item
                if not file_id:
                    continue
                matched_vid = None
                for vid, v in vault["videos"].items():
                    if v.get("file_id") == file_id:
                        matched_vid = vid
                        break
                if not matched_vid:
                    if not uncat_fid:
                        uncat_fid = _gen_id("vf", set(vault["folders"].keys()))
                        vault["folders"][uncat_fid] = {"id": uncat_fid, "name": "Imported Videos", "created_at": time.time()}
                    matched_vid = _gen_id("vv", set(vault["videos"].keys()))
                    vault["videos"][matched_vid] = {
                        "id": matched_vid,
                        "folder_id": uncat_fid,
                        "file_id": file_id,
                        "caption": "",
                        "added_at": time.time(),
                    }
                if matched_vid not in pdata["vault_video_ids"]:
                    pdata["vault_video_ids"].append(matched_vid)
                    changed = True

        if not vault.get("migrated"):
            vault["migrated"] = True
            changed = True
        if changed:
            save_vault(vault)
        return vault, changed

import json
import threading
import time
import telebot

from db import add_video, get_config, get_folders, get_videos, set_config

VAULT_KEY = "storage_vault_v1"
VAULT_MIGRATED_KEY = "storage_vault_migrated_v1"
ALLOC_KEY = "vault_allocations_v1"

SURFACES = (
    ("MAIN_VIP", "Main VIP Plan"),
    ("PREMIUM_PLAN", "Premium Plan"),
    ("FOLDER_PASSES", "Folder Passes"),
    ("DOWNLOADS", "Downloads"),
    ("CUSTOM_PLANS", "New Plans (Default)"),
)

_vault_lock = threading.RLock()
_key_map = {}


def _reg_key(prefix, value):
    val = str(value)
    key = f"{prefix}{abs(hash(val)) % 10000000}"
    with _vault_lock:
        _key_map[key] = val
    return key


def _resolve_key(key):
    with _vault_lock:
        return _key_map.get(str(key), str(key))


def _load_json(cfg_key, default):
    raw = get_config(cfg_key)
    if not raw:
        return default
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, type(default)) else default
    except Exception:
        return default


def _save_json(cfg_key, data):
    set_config(cfg_key, json.dumps(data))


def default_vault():
    return {
        "folders": {},       # {folder_name: {"videos": [file_id, ...], "created_at": ts}}
        "videos_meta": {},   # {file_id: {"folder": folder_name, "added_at": ts}}
    }


def default_allocations():
    base_surface = {
        "mode": "ALL",          # "ALL" or "SELECTED"
        "folders": [],          # selected folder names when mode == "SELECTED"
        "folder_limit": 0,      # 0 = all allowed folders, >0 = max folders shown
        "video_limit": 10,      # videos/files per batch or view (0 = all)
    }
    return {
        "surfaces": {k: dict(base_surface, folders=[]) for k, _ in SURFACES},
        "plans": {},            # {plan_id: {"folder_limit": 0, "video_limit": 10, "folders": []}}
    }


def load_vault():
    with _vault_lock:
        vault = _load_json(VAULT_KEY, default_vault())
        if not isinstance(vault.get("folders"), dict):
            vault["folders"] = {}
        if not isinstance(vault.get("videos_meta"), dict):
            vault["videos_meta"] = {}
        return vault


def save_vault(vault):
    with _vault_lock:
        _save_json(VAULT_KEY, vault)


def load_allocations():
    with _vault_lock:
        alloc = _load_json(ALLOC_KEY, default_allocations())
        defaults = default_allocations()
        surfaces = alloc.setdefault("surfaces", {})
        for k, d in defaults["surfaces"].items():
            cur = surfaces.setdefault(k, dict(d))
            cur.setdefault("mode", "ALL")
            cur.setdefault("folders", [])
            cur.setdefault("folder_limit", 0)
            cur.setdefault("video_limit", 10)
        alloc.setdefault("plans", {})
        return alloc


def save_allocations(alloc):
    with _vault_lock:
        _save_json(ALLOC_KEY, alloc)


def vault_add_folder(folder_name):
    clean = (folder_name or "").strip()
    if not clean:
        return False
    with _vault_lock:
        vault = load_vault()
        if clean not in vault["folders"]:
            vault["folders"][clean] = {"videos": [], "created_at": time.time()}
            save_vault(vault)
        try:
            if "add_folder" in globals() and callable(globals()["add_folder"]):
                globals()["add_folder"](clean)
        except Exception:
            pass
    return True


def vault_add_video(folder_name, file_id):
    clean = (folder_name or "DEFAULT").strip() or "DEFAULT"
    fid = (file_id or "").strip()
    if not fid:
        return False
    with _vault_lock:
        vault = load_vault()
        f_entry = vault["folders"].setdefault(clean, {"videos": [], "created_at": time.time()})
        if fid not in f_entry["videos"]:
            f_entry["videos"].append(fid)
        vault["videos_meta"][fid] = {"folder": clean, "added_at": time.time()}
        save_vault(vault)
        try:
            add_video(clean, fid)
        except Exception:
            pass
    return True


def vault_delete_video(folder_name, file_id):
    """Permanent delete ONLY from Storage Vault."""
    clean = (folder_name or "").strip()
    fid = (file_id or "").strip()
    with _vault_lock:
        vault = load_vault()
        f_entry = vault["folders"].get(clean)
        if f_entry and fid in f_entry.get("videos", []):
            f_entry["videos"] = [x for x in f_entry["videos"] if x != fid]
        vault["videos_meta"].pop(fid, None)
        save_vault(vault)


def vault_delete_folder(folder_name):
    """Permanent delete ONLY from Storage Vault."""
    clean = (folder_name or "").strip()
    with _vault_lock:
        vault = load_vault()
        f_entry = vault["folders"].pop(clean, None) or {}
        for fid in f_entry.get("videos", []):
            vault["videos_meta"].pop(fid, None)
        save_vault(vault)

        alloc = load_allocations()
        for s in alloc.get("surfaces", {}).values():
            s["folders"] = [f for f in s.get("folders", []) if f != clean]
        for p in alloc.get("plans", {}).values():
            p["folders"] = [f for f in p.get("folders", []) if f != clean]
        save_allocations(alloc)


def vault_folder_videos(folder_name):
    vault = load_vault()
    entry = vault["folders"].get(folder_name) or {}
    return list(entry.get("videos") or [])


def vault_list_folders():
    vault = load_vault()
    return list(vault["folders"].keys())


def migrate_existing_to_vault(plans_loader=None, force=False):
    """Import existing DB/config folders, videos, and plan links into Storage Vault."""
    with _vault_lock:
        if not force and str(get_config(VAULT_MIGRATED_KEY) or "") == "1":
            return load_vault()

        vault = load_vault()

        # 1. Custom folders list
        raw_custom = get_config("custom_folders_list")
        if raw_custom:
            try:
                for f in json.loads(raw_custom):
                    name = str(f).strip()
                    if name:
                        vault["folders"].setdefault(name, {"videos": [], "created_at": time.time()})
            except Exception:
                pass

        # 2. DB folders + videos
        try:
            db_folders = list(get_folders() or [])
        except Exception:
            db_folders = []

        for f in db_folders:
            name = str(f).strip()
            if not name:
                continue
            entry = vault["folders"].setdefault(name, {"videos": [], "created_at": time.time()})
            try:
                vids = list(get_videos(name) or [])
            except Exception:
                vids = []
            for v in vids:
                fid = v.get("file_id") if isinstance(v, dict) else v
                if fid and fid not in entry["videos"]:
                    entry["videos"].append(fid)
                    vault["videos_meta"].setdefault(fid, {"folder": name, "added_at": time.time()})

            raw_extra = get_config(f"folder_videos_{name}")
            if raw_extra:
                try:
                    for fid in json.loads(raw_extra):
                        if fid and fid not in entry["videos"]:
                            entry["videos"].append(fid)
                            vault["videos_meta"].setdefault(fid, {"folder": name, "added_at": time.time()})
                except Exception:
                    pass

        # 3. Existing plans' folders & videos
        if callable(plans_loader):
            try:
                plans = plans_loader() or {}
                for pid, pdata in plans.items():
                    if not isinstance(pdata, dict):
                        continue
                    for f in pdata.get("folders") or []:
                        name = str(f).strip()
                        if name:
                            vault["folders"].setdefault(name, {"videos": [], "created_at": time.time()})
                    bucket = f"PLAN_{pid}"
                    for v in pdata.get("videos") or []:
                        fid = v.get("file_id") if isinstance(v, dict) else v
                        if fid and fid not in vault["videos_meta"]:
                            entry = vault["folders"].setdefault(bucket, {"videos": [], "created_at": time.time()})
                            if fid not in entry["videos"]:
                                entry["videos"].append(fid)
                            vault["videos_meta"][fid] = {"folder": bucket, "added_at": time.time()}
            except Exception:
                pass

        save_vault(vault)
        set_config(VAULT_MIGRATED_KEY, "1")
        return vault


def get_surface_folders_and_limits(surface_key, plan_id=None, fallback_folders=None):
    alloc = load_allocations()
    surf = alloc["surfaces"].get(surface_key) or {
        "mode": "ALL",
        "folders": [],
        "folder_limit": 0,
        "video_limit": 10,
    }
    all_vault_folders = vault_list_folders() or list(fallback_folders or [])

    if plan_id and plan_id in alloc.get("plans", {}):
        p_cfg = alloc["plans"][plan_id]
        folders = list(p_cfg.get("folders") or []) if p_cfg.get("folders") else list(all_vault_folders)
        f_lim = int(p_cfg.get("folder_limit") or 0)
        v_lim = int(p_cfg.get("video_limit") or 0)
    else:
        if surf.get("mode") == "SELECTED":
            folders = [f for f in (surf.get("folders") or []) if f in all_vault_folders]
        else:
            folders = list(all_vault_folders)
        f_lim = int(surf.get("folder_limit") or 0)
        v_lim = int(surf.get("video_limit") or 0)

    if f_lim > 0:
        folders = folders[:f_lim]
    return folders, v_lim


def unlink_folder_from_plan(plans, pid, folder_name):
    """Remove folder reference from plan ONLY; Storage Vault stays untouched."""
    p = plans.get(pid)
    if not isinstance(p, dict):
        return False
    p["folders"] = [f for f in (p.get("folders") or []) if f != folder_name]
    alloc = load_allocations()
    if pid in alloc.get("plans", {}):
        alloc["plans"][pid]["folders"] = [f for f in alloc["plans"][pid].get("folders", []) if f != folder_name]
        save_allocations(alloc)
    return True


def unlink_video_from_plan(plans, pid, file_id):
    """Remove video reference from plan ONLY; Storage Vault stays untouched."""
    p = plans.get(pid)
    if not isinstance(p, dict):
        return False
    p["videos"] = [v for v in (p.get("videos") or []) if (v.get("file_id") if isinstance(v, dict) else v) != file_id]
    return True


def link_vault_folder_to_plan(plans, pid, folder_name):
    p = plans.setdefault(pid, {"folders": [], "videos": []})
    flds = list(p.get("folders") or [])
    if folder_name not in flds:
        flds.append(folder_name)
    p["folders"] = flds
    alloc = load_allocations()
    p_cfg = alloc["plans"].setdefault(pid, {"folders": [], "folder_limit": 0, "video_limit": 10})
    if folder_name not in p_cfg["folders"]:
        p_cfg["folders"].append(folder_name)
    save_allocations(alloc)


def build_storage_menu(vault=None):
    vault = vault or load_vault()
    folders = list(vault["folders"].keys())
    total_vids = sum(len(v.get("videos") or []) for v in vault["folders"].values())
    text = (
        "<b>🗄 CENTRAL STORAGE VAULT</b>\n"
        f"• Folders: <b>{len(folders)}</b> | Total Videos: <b>{total_vids}</b>\n"
        "<i>Yahan se delete karne par permanent delete hoga. Plans se hatane par yahan safe rahega.</i>"
    )
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for f in folders:
        cnt = len((vault["folders"].get(f) or {}).get("videos") or [])
        k = _reg_key("SF", f)
        kb.add(telebot.types.InlineKeyboardButton(f"📂 {f} ({cnt} vids)", callback_data=f"sv_open_{k}"))
    kb.add(
        telebot.types.InlineKeyboardButton("➕ NEW STORAGE FOLDER", callback_data="sv_add_folder"),
        telebot.types.InlineKeyboardButton("🎯 FOLDER & VIDEO LIMITS", callback_data="sv_alloc_menu"),
        telebot.types.InlineKeyboardButton("🛠 BACK TO PANEL", callback_data="adm_panel_home"),
    )
    return text, kb


def build_storage_folder_view(folder_name, page=0):
    vids = vault_folder_videos(folder_name)
    page_size = 6
    total_pages = max(1, (len(vids) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    chunk = vids[page * page_size : (page + 1) * page_size]
    fkey = _reg_key("SF", folder_name)

    text = (
        f"<b>📂 VAULT FOLDER: {html.escape(folder_name)}</b>\n"
        f"Videos: <b>{len(vids)}</b> • Page <b>{page + 1}/{total_pages}</b>"
    )
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    for i, fid in enumerate(chunk, start=page * page_size + 1):
        vkey = _reg_key("SV", f"{folder_name}::{fid}")
        kb.add(
            telebot.types.InlineKeyboardButton(f"▶️ VID #{i}", callback_data=f"sv_prev_{vkey}"),
            telebot.types.InlineKeyboardButton(f"🗑 DEL #{i}", callback_data=f"sv_delv_{vkey}"),
        )
    kb.row(
        telebot.types.InlineKeyboardButton("📥 ADD VIDEO", callback_data=f"sv_addv_{fkey}"),
        telebot.types.InlineKeyboardButton("🗑 DEL FOLDER", callback_data=f"sv_delf_ask_{fkey}"),
    )
    kb.add(telebot.types.InlineKeyboardButton("🔙 STORAGE", callback_data="sv_home"))
    return text, kb


def build_alloc_menu():
    alloc = load_allocations()
    lines = ["<b>🎯 FOLDER & VIDEO LIMITS (ALL SURFACES)</b>", ""]
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for skey, label in SURFACES:
        cfg = alloc["surfaces"][skey]
        mode = cfg.get("mode", "ALL")
        f_cnt = len(vault_list_folders()) if mode == "ALL" else len(cfg.get("folders") or [])
        f_lim = cfg.get("folder_limit") or "ALL"
        v_lim = cfg.get("video_limit") or "ALL"
        lines.append(f"• <b>{label}</b>: {mode} ({f_cnt}f) • F-Limit: <b>{f_lim}</b> • V-Limit: <b>{v_lim}</b>")
        kb.add(telebot.types.InlineKeyboardButton(f"⚙️ {label}", callback_data=f"sv_surf_{skey}"))
    kb.add(telebot.types.InlineKeyboardButton("🗄 BACK TO STORAGE", callback_data="sv_home"))
    return "\n".join(lines), kb


def build_surface_config_view(surface_key):
    alloc = load_allocations()
    cfg = alloc["surfaces"].get(surface_key) or {}
    all_folders = vault_list_folders()
    selected = set(cfg.get("folders") or [])
    mode = cfg.get("mode", "ALL")

    text = (
        f"<b>⚙️ SURFACE: {html.escape(surface_key)}</b>\n"
        f"Mode: <b>{mode}</b> | Folder Limit: <b>{cfg.get('folder_limit') or 'ALL'}</b> | Video Limit: <b>{cfg.get('video_limit') or 'ALL'}</b>\n"
        "<i>Neeche se ALL ya ek-ek folder toggle karein:</i>"
    )
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("🌐 ALL FOLDERS", callback_data=f"sv_smode_{surface_key}_ALL"),
        telebot.types.InlineKeyboardButton("✋ SELECTED ONLY", callback_data=f"sv_smode_{surface_key}_SEL"),
        telebot.types.InlineKeyboardButton("📁 SET F-LIMIT", callback_data=f"sv_sflim_{surface_key}"),
        telebot.types.InlineKeyboardButton("🎬 SET V-LIMIT", callback_data=f"sv_svlim_{surface_key}"),
    )
    for f in all_folders:
        mark = "✅" if (mode == "ALL" or f in selected) else "⬜"
        fkey = _reg_key("SF", f)
        kb.add(telebot.types.InlineKeyboardButton(f"{mark} {f}", callback_data=f"sv_stog_{surface_key}_{fkey}"))
    kb.add(telebot.types.InlineKeyboardButton("🔙 LIMITS MENU", callback_data="sv_alloc_menu"))
    return text, kb
