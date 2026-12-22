import json
import threading
import time
import uuid

from db import get_config, set_config

_LOCK = threading.RLock()
_CACHE = {"ts": 0.0, "data": None}
_CACHE_TTL = 15.0


def _empty_vault():
    return {"folders": {}, "videos": {}}


def _clone(data):
    return json.loads(json.dumps(data))


def invalidate_vault_cache():
    with _LOCK:
        _CACHE["ts"] = 0.0
        _CACHE["data"] = None


def _load_vault_unlocked(force_reload=False):
    now = time.time()
    if (
        not force_reload
        and _CACHE["data"] is not None
        and (now - _CACHE["ts"]) < _CACHE_TTL
    ):
        return _clone(_CACHE["data"])

    raw = get_config("vault_store_json")
    data = _empty_vault()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                folders = parsed.get("folders")
                videos = parsed.get("videos")
                data["folders"] = folders if isinstance(folders, dict) else {}
                data["videos"] = videos if isinstance(videos, dict) else {}
        except Exception as e:
            print("vault_store load error:", e)

    _CACHE["data"] = _clone(data)
    _CACHE["ts"] = now
    return data


def load_vault(force_reload=False):
    with _LOCK:
        return _load_vault_unlocked(force_reload=force_reload)


def _save_vault_unlocked(data):
    clean = {
        "folders": data.get("folders") if isinstance(data.get("folders"), dict) else {},
        "videos": data.get("videos") if isinstance(data.get("videos"), dict) else {},
    }
    set_config("vault_store_json", json.dumps(clean, separators=(",", ":")))
    _CACHE["data"] = _clone(clean)
    _CACHE["ts"] = time.time()


def find_vault_folder_by_name(vault, name):
    target = (name or "").strip().lower()
    if not target:
        return None
    for fid, fdata in ((vault or {}).get("folders") or {}).items():
        if isinstance(fdata, dict) and str(fdata.get("name") or "").strip().lower() == target:
            return fid
    return None


def create_vault_folder(name):
    clean = (name or "").strip()
    if not clean:
        return None
    with _LOCK:
        vault = _load_vault_unlocked(force_reload=True)
        existing = find_vault_folder_by_name(vault, clean)
        if existing:
            vault["folders"][existing]["name"] = clean
            _save_vault_unlocked(vault)
            return existing
        fid = f"fld_{uuid.uuid4().hex[:10]}"
        vault["folders"][fid] = {"id": fid, "name": clean, "created_at": time.time()}
        _save_vault_unlocked(vault)
        return fid


def delete_vault_folder_permanent(folder_id):
    if not folder_id:
        return False
    with _LOCK:
        vault = _load_vault_unlocked(force_reload=True)
        folders = vault.get("folders") or {}
        if folder_id not in folders:
            return False
        folders.pop(folder_id, None)
        videos = vault.get("videos") or {}
        for vid in [k for k, v in videos.items() if isinstance(v, dict) and v.get("folder_id") == folder_id]:
            videos.pop(vid, None)
        _save_vault_unlocked(vault)
        return True


def add_vault_video(folder_id, file_id):
    clean_fid = (file_id or "").strip()
    if not folder_id or not clean_fid:
        return None
    with _LOCK:
        vault = _load_vault_unlocked(force_reload=True)
        if folder_id not in (vault.get("folders") or {}):
            return None
        videos = vault.setdefault("videos", {})
        for vid, vdata in videos.items():
            if (
                isinstance(vdata, dict)
                and vdata.get("folder_id") == folder_id
                and vdata.get("file_id") == clean_fid
            ):
                return vid
        vid = f"vid_{uuid.uuid4().hex[:10]}"
        videos[vid] = {
            "id": vid,
            "folder_id": folder_id,
            "file_id": clean_fid,
            "created_at": time.time(),
        }
        _save_vault_unlocked(vault)
        return vid


def list_vault_folder_videos(vault, folder_id):
    videos = (vault or {}).get("videos") or {}
    items = [
        v for v in videos.values()
        if isinstance(v, dict) and v.get("folder_id") == folder_id
    ]
    items.sort(key=lambda x: float(x.get("created_at") or 0))
    return items


def migrate_legacy_to_vault(plans):
    migrated = 0
    now = time.time()
    with _LOCK:
        vault = _load_vault_unlocked(force_reload=True)
        folders = vault.setdefault("folders", {})
        videos = vault.setdefault("videos", {})
        existing_pairs = {
            (v.get("folder_id"), v.get("file_id"))
            for v in videos.values()
            if isinstance(v, dict)
        }

        default_fid = None
        for pdata in (plans or {}).values():
            if not isinstance(pdata, dict):
                continue
            for fname in (pdata.get("folders") or []):
                clean_name = (fname or "").strip()
                if not clean_name:
                    continue
                fid = find_vault_folder_by_name(vault, clean_name)
                if not fid:
                    fid = f"fld_{uuid.uuid4().hex[:10]}"
                    folders[fid] = {"id": fid, "name": clean_name, "created_at": now}
                    migrated += 1

            plan_vids = pdata.get("videos") or []
            if plan_vids and not default_fid:
                default_fid = find_vault_folder_by_name(vault, "DEFAULT")
                if not default_fid:
                    default_fid = f"fld_{uuid.uuid4().hex[:10]}"
                    folders[default_fid] = {"id": default_fid, "name": "DEFAULT", "created_at": now}

            for raw_vid in plan_vids:
                clean_vid = raw_vid.get("file_id") if isinstance(raw_vid, dict) else raw_vid
                clean_vid = (clean_vid or "").strip()
                if not clean_vid or (default_fid, clean_vid) in existing_pairs:
                    continue
                vid_id = f"vid_{uuid.uuid4().hex[:10]}"
                videos[vid_id] = {
                    "id": vid_id,
                    "folder_id": default_fid,
                    "file_id": clean_vid,
                    "created_at": now,
                }
                existing_pairs.add((default_fid, clean_vid))
                migrated += 1

        _save_vault_unlocked(vault)
        return _clone(vault), migrated
