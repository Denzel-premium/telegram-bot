import datetime
import json
import threading
import time
import urllib.parse
import html
import telebot

from config import ADMIN_ID, TOKEN
from db import *

bot = telebot.TeleBot(TOKEN)

# ================= STORAGE =================
temp_access = {}
sent_videos = {}
current_folder = {}
admin_states = {}
user_pending_folder = {}
all_user_ids = set()
channel_folder = "DEFAULT"

BUNDLE_ID = "ALL_ACCESS_BUNDLE"


# ================= PLANS & EXPIRY HELPERS =================
def default_plans():
    base_price = str(get_config("price") or "29")
    base_upi = str(get_config("upi_id") or "")
    return {
        "ONLINE_VIP_PLAN": {
            "name": "Main VIP",
            "price": base_price,
            "days": 30,
            "folders": [],
            "videos": [],
            "upi_id": base_upi,
            "renew_price": "",
            "renew_window_days": 0,
            "demo": {"file_id": None, "type": None, "text": ""},
        },
        BUNDLE_ID: {
            "name": "All Plan Bundle",
            "price": "199",
            "days": 30,
            "included_plans": ["ONLINE_VIP_PLAN"],
            "folders": [],
            "videos": [],
            "upi_id": base_upi,
            "renew_price": "",
            "renew_window_days": 0,
            "demo": {"file_id": None, "type": None, "text": ""},
            "is_bundle": True,
        },
    }


def load_plans():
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
                        "days": 30,
                        "folders": [],
                        "videos": [],
                        "upi_id": "",
                        "renew_price": "",
                        "renew_window_days": 0,
                        "demo": {"file_id": None, "type": None, "text": ""},
                    })
                    merged.update(pdata or {})
                    if not isinstance(merged.get("demo"), dict):
                        merged["demo"] = {"file_id": None, "type": None, "text": ""}
                    plans[pid] = merged
        except Exception as e:
            print("load_plans error:", e)
    return plans


def save_plans(plans):
    set_config("plans_registry", json.dumps(plans))


def load_user_grants(uid):
    raw = get_config(f"user_grants_{uid}")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_user_grants(uid, grants):
    set_config(f"user_grants_{uid}", json.dumps(grants))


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

    dedup_videos = []
    seen_v = set()
    for vid in target_videos:
        if vid not in seen_v:
            seen_v.add(vid)
            dedup_videos.append(vid)

    return {"plans": target_plans, "folders": target_folders, "videos": dedup_videos}


def get_active_grants(uid, now=None):
    if now is None:
        now = time.time()
    grants = load_user_grants(uid)
    active = {}
    for pid, info in grants.items():
        exp = info.get("expires_at", 0)
        if exp == 0 or float(exp) > now:
            active[pid] = info
    return active


def is_plan_active(uid, plan_id, now=None):
    if now is None:
        now = time.time()
    grants = get_active_grants(uid, now)
    if plan_id in grants:
        return True
    plans = load_plans()
    for gid in grants:
        expanded = expand_plan_targets(gid, plans)
        if plan_id in expanded["plans"]:
            return True
    if plan_id == "ONLINE_VIP_PLAN" and is_premium(uid) and "ONLINE_VIP_PLAN" not in load_user_grants(uid):
        return True
    return False


def has_any_folder_access(uid, folder, now=None):
    if is_admin(uid):
        return True
    if has_folder_access_db(uid, folder):
        return True
    plans = load_plans()
    for gid in get_active_grants(uid, now):
        expanded = expand_plan_targets(gid, plans)
        if folder in expanded["folders"]:
            return True
    return False


def get_effective_plan_price(uid, plan_id, plan=None):
    if plan is None:
        plan = load_plans().get(plan_id, {})
    normal_price = str(plan.get("price") or get_config("price") or "29")
    renew_price = str(plan.get("renew_price") or "").strip()
    renew_days = int(plan.get("renew_window_days") or 0)

    if not renew_price or renew_days <= 0:
        return normal_price, False, 0

    grants = load_user_grants(uid)
    info = grants.get(plan_id) or {}
    expired_at = float(info.get("expired_at") or 0)
    if expired_at > 0:
        deadline = expired_at + (renew_days * 86400)
        now = time.time()
        if now <= deadline:
            rem_hours = max(1, int((deadline - now) // 3600))
            return renew_price, True, rem_hours
    return normal_price, False, 0


def format_expiry_text(expires_at):
    if not expires_at or float(expires_at) == 0:
        return "Lifetime"
    ts = float(expires_at)
    dt = datetime.datetime.fromtimestamp(ts)
    rem = ts - time.time()
    if rem <= 0:
        return f"Expired ({dt.strftime('%d %b %Y, %I:%M %p')})"
    days = int(rem // 86400)
    hours = int((rem % 86400) // 3600)
    return f"{dt.strftime('%d %b %Y, %I:%M %p')} ({days}d {hours}h left)"


def format_bold_caption(raw_text):
    clean = (raw_text or "").strip()
    if not clean:
        clean = "Video"
    clean = clean.replace("<b>", "").replace("</b>", "")
    return f"<b>{html.escape(clean)}</b>"


def get_video_caption_html(extra_note=""):
    base = get_config("video_caption")
    if base:
        text = format_bold_caption(base)
    else:
        text = "<b>Premium Video</b>"
    if extra_note:
        text += f"\n<b>{html.escape(extra_note)}</b>"
    return text


def grant_plan_access(uid, plan_id):
    plans = load_plans()
    plan = plans.get(plan_id, {"days": 30})
    days = int(plan.get("days") or 0)
    now = time.time()
    expires_at = 0 if days <= 0 else now + (days * 86400)

    grants = load_user_grants(uid)
    expanded = expand_plan_targets(plan_id, plans)

    for target_pid in expanded["plans"]:
        grants[target_pid] = {
            "granted_at": now,
            "expires_at": expires_at,
            "expired_at": 0,
            "days": days,
        }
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
    grants = load_user_grants(uid)
    plans = load_plans()
    now = time.time()

    if plan_id == "ALL":
        for pid in list(grants.keys()):
            grants[pid]["expires_at"] = now
            grants[pid]["expired_at"] = now
        save_user_grants(uid, grants)
        remove_premium(uid)
        set_config(f"vip_time_{uid}", "None")
        for f in (get_folders() or []):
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


# ================= HELPER FUNCTIONS =================
def is_admin(user_id):
    if not ADMIN_ID:
        return False
    return str(user_id).strip() == str(ADMIN_ID).strip()


def track_user(user_id):
    all_user_ids.add(user_id)
    try:
        add_user(user_id)
    except Exception:
        pass


def get_user_category(uid, folders=None):
    active = get_active_grants(uid)
    plans = load_plans()
    if folders is None:
        folders = get_folders() or []

    has_vip = is_plan_active(uid, "ONLINE_VIP_PLAN")
    unlocked_folders = [f for f in folders if has_any_folder_access(uid, f)]
    has_bundle = BUNDLE_ID in active
    has_custom = any(pid not in {"ONLINE_VIP_PLAN", BUNDLE_ID} for pid in active)

    if has_bundle:
        return "both", "💎 All Plan Bundle"
    if has_vip and (unlocked_folders or has_custom):
        return "both", f"💎 BOTH (VIP + {len(unlocked_folders) + (1 if has_custom else 0)})"
    if has_vip:
        return "vip", "👑 Main VIP"
    if unlocked_folders or has_custom:
        return "folder", f"📂 Plan/Pass ({len(unlocked_folders) + (1 if has_custom else 0)})"
    return "none", "🆓 No Plan"


# ================= EXPIRY & MESSAGE DELETE WORKER =================
def expiry_worker():
    while True:
        try:
            now = time.time()

            # 1. Delete expired media messages
            expired_msgs = get_expired(now) or []
            for item in expired_msgs:
                chat_id = item["chat_id"]
                for mid in item.get("message_ids", []):
                    try:
                        bot.delete_message(chat_id, mid)
                    except Exception:
                        pass
                delete_expiry(item["_id"])

            # 2. Check user plan expiries
            users = sorted(set(list(get_all_users() or []) + list(all_user_ids)))
            plans = load_plans()
            for uid in users:
                grants = load_user_grants(uid)
                changed = False
                for pid, info in list(grants.items()):
                    exp = float(info.get("expires_at") or 0)
                    if exp > 0 and now >= exp and float(info.get("expired_at") or 0) == 0:
                        grants[pid]["expired_at"] = now
                        changed = True
                        revoke_plan_access(uid, pid)

                        plan = plans.get(pid, {})
                        pname = plan.get("name", pid)
                        renew_price = str(plan.get("renew_price") or "").strip()
                        renew_days = int(plan.get("renew_window_days") or 0)

                        msg = f"⏳ <b>Plan Expired: {html.escape(pname)}</b>\nAapka access khatam ho gaya hai."
                        kb = telebot.types.InlineKeyboardMarkup(row_width=1)
                        if renew_price and renew_days > 0:
                            msg += (
                                f"\n\n🎁 <b>Renewal Offer:</b> Agle <b>{renew_days} din</b> ke andar "
                                f"sirf <b>₹{html.escape(renew_price)}</b> me renew karein! "
                                f"Uske baad normal price <b>₹{html.escape(str(plan.get('price', '29')))}</b> lagega."
                            )
                        kb.add(telebot.types.InlineKeyboardButton(f"🔄 Renew {pname}", callback_data=f"buy_plan_{pid}"))
                        try:
                            bot.send_message(uid, msg, reply_markup=kb, parse_mode="HTML")
                        except Exception:
                            pass
                if changed:
                    save_user_grants(uid, grants)
        except Exception as e:
            print("Expiry worker error:", e)
        time.sleep(30)


threading.Thread(target=expiry_worker, daemon=True).start()


# ================= USER PLANS & BUY UI =================
def build_plans_keyboard(user_id):
    plans = load_plans()
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)

    ordered = [BUNDLE_ID, "ONLINE_VIP_PLAN"] + [k for k in plans if k not in {BUNDLE_ID, "ONLINE_VIP_PLAN"}]
    for pid in ordered:
        if pid not in plans:
            continue
        p = plans[pid]
        price, is_offer, rem_h = get_effective_plan_price(user_id, pid, p)
        days = int(p.get("days") or 0)
        validity = "Lifetime" if days <= 0 else f"{days}d"
        active_tag = " ✅" if is_plan_active(user_id, pid) else ""
        offer_tag = f" 🔥Offer {rem_h}h" if is_offer else ""
        kb.add(
            telebot.types.InlineKeyboardButton(
                f"{'💎' if pid == BUNDLE_ID else '📦'} {p.get('name', pid)} ({validity}) • ₹{price}{offer_tag}{active_tag}",
                callback_data=f"view_plan_{pid}",
            )
        )
    kb.add(telebot.types.InlineKeyboardButton("🏠 Main Menu", callback_data="go_home"))
    return kb


def send_plan_demo(chat_id, plan_id):
    plans = load_plans()
    plan = plans.get(plan_id, {})
    demo = plan.get("demo") or {}
    file_id = demo.get("file_id") or get_config("demo_file_id")
    mtype = demo.get("type") or get_config("demo_type")
    text = demo.get("text") or get_config("demo_text") or f"{plan.get('name', plan_id)} Demo"
    caption = format_bold_caption(text)

    if mtype == "video" and file_id:
        bot.send_video(chat_id, file_id, caption=caption, parse_mode="HTML", protect_content=True)
    elif mtype == "photo" and file_id:
        bot.send_photo(chat_id, file_id, caption=caption, parse_mode="HTML")
    else:
        bot.send_message(chat_id, caption, parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data == "plans_menu")
def plans_menu_cb(call):
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass
    kb = build_plans_keyboard(call.from_user.id)
    text = "📦 <b>AVAILABLE PLANS</b>\nKisi bhi plan par click karke details, demo aur QR dekhein:"
    try:
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id, reply_markup=kb, parse_mode="HTML")
    except Exception:
        bot.send_message(call.message.chat.id, text, reply_markup=kb, parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data.startswith("view_plan_"))
def view_plan_cb(call):
    pid = call.data.replace("view_plan_", "", 1)
    plans = load_plans()
    plan = plans.get(pid)
    if not plan:
        bot.answer_callback_query(call.id, "Plan not found", show_alert=True)
        return

    uid = call.from_user.id
    price, is_offer, rem_h = get_effective_plan_price(uid, pid, plan)
    days = int(plan.get("days") or 0)
    validity = "Lifetime" if days <= 0 else f"{days} Days"
    expanded = expand_plan_targets(pid, plans)

    lines = [
        f"📦 <b>{html.escape(plan.get('name', pid))}</b>",
        f"💰 Price: <b>₹{html.escape(price)}</b>" + (f" <s>₹{html.escape(str(plan.get('price')))}</s> (Renewal Offer: {rem_h}h left)" if is_offer else ""),
        f"⏳ Validity: <b>{validity}</b>",
        f"🎬 Direct Videos: <b>{len(expanded['videos'])}</b>",
    ]

    if pid == BUNDLE_ID or plan.get("is_bundle"):
        inc_plans = [plans.get(x, {}).get("name", x) for x in (plan.get("included_plans") or [])]
        lines.append("🧩 Included Plans: " + (", ".join(f"<b>{html.escape(x)}</b>" for x in inc_plans) or "None"))

    if expanded["folders"]:
        lines.append("📂 Included Folders: " + ", ".join(f"<b>{html.escape(f)}</b>" for f in sorted(expanded["folders"])))

    renew_price = str(plan.get("renew_price") or "").strip()
    renew_days = int(plan.get("renew_window_days") or 0)
    if renew_price and renew_days > 0:
        lines.append(f"🔄 Renewal Offer: Expire ke <b>{renew_days} din</b> ke andar <b>₹{html.escape(renew_price)}</b> (baad me normal price).")

    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        telebot.types.InlineKeyboardButton(f"💳 Buy Now ₹{price}", callback_data=f"buy_plan_{pid}"),
        telebot.types.InlineKeyboardButton("👁️ Watch Plan Demo", callback_data=f"demo_plan_{pid}"),
        telebot.types.InlineKeyboardButton("🔙 All Plans", callback_data="plans_menu"),
    )

    try:
        bot.edit_message_text("\n".join(lines), call.message.chat.id, call.message.message_id, reply_markup=kb, parse_mode="HTML")
    except Exception:
        bot.send_message(call.message.chat.id, "\n".join(lines), reply_markup=kb, parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data.startswith("demo_plan_"))
def demo_plan_cb(call):
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass
    pid = call.data.replace("demo_plan_", "", 1)
    send_plan_demo(call.message.chat.id, pid)


@bot.callback_query_handler(func=lambda c: c.data.startswith("buy_plan_"))
def buy_plan_cb(call):
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass
    pid = call.data.replace("buy_plan_", "", 1)
    plans = load_plans()
    plan = plans.get(pid)
    if not plan:
        return

    uid = call.from_user.id
    price, is_offer, rem_h = get_effective_plan_price(uid, pid, plan)
    upi_id = (plan.get("upi_id") or get_config("upi_id") or "example@upi").strip()
    user_pending_folder[uid] = pid

    upi_url = f"upi://pay?pa={upi_id}&pn=Premium&am={price}&cu=INR"
    qr_api = f"https://api.qrserver.com/v1/create-qr-code/?size=250x250&margin=10&bgcolor=ffffff&color=000000&data={urllib.parse.quote(upi_url)}"

    caption = (
        f"💳 <b>{html.escape(plan.get('name', pid))}</b>\n"
        f"💰 Amount: <b>₹{html.escape(price)}</b>" + (f" <i>(Renewal Offer - {rem_h}h left)</i>" if is_offer else "") + "\n"
        f"📌 UPI ID: <code>{html.escape(upi_id)}</code>\n\n"
        f"Payment ke baad screenshot bhejein ya <b>I Have Paid</b> dabayein."
    )

    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        telebot.types.InlineKeyboardButton("👁️ Watch Plan Demo", callback_data=f"demo_plan_{pid}"),
        telebot.types.InlineKeyboardButton("💳 I Have Paid", callback_data=f"paid_plan_{pid}"),
        telebot.types.InlineKeyboardButton("🔙 Back to Plans", callback_data="plans_menu"),
    )

    try:
        bot.delete_message(call.message.chat.id, call.message.message_id)
    except Exception:
        pass
    try:
        bot.send_photo(call.message.chat.id, qr_api, caption=caption, reply_markup=kb, parse_mode="HTML")
    except Exception:
        bot.send_message(call.message.chat.id, caption, reply_markup=kb, parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data.startswith("paid_plan_"))
def paid_plan_cb(call):
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass
    pid = call.data.replace("paid_plan_", "", 1)
    user_pending_folder[call.from_user.id] = pid
    bot.send_message(call.message.chat.id, f"📸 <b>{html.escape(pid)}</b> ka payment screenshot abhi bhejein.", parse_mode="HTML")


# ================= MAIN MENU & START =================
def build_main_menu():
    text = get_config("start_text") or "👋 Welcome"
    price = get_config("price") or "29"

    inline = telebot.types.InlineKeyboardMarkup(row_width=1)
    inline.add(
        telebot.types.InlineKeyboardButton("📥 DOWNLOAD VIDEOS", callback_data="quick_download"),
        telebot.types.InlineKeyboardButton("📦 All Plans & Bundles", callback_data="plans_menu"),
        telebot.types.InlineKeyboardButton(f"💰 Buy Main VIP ₹{price}", callback_data="buy_plan_ONLINE_VIP_PLAN"),
        telebot.types.InlineKeyboardButton("👁️ Demo", callback_data="demo_plan_ONLINE_VIP_PLAN"),
        telebot.types.InlineKeyboardButton("📂 Folder Passes", callback_data="folder_pass_menu"),
    )
    return text, inline


@bot.message_handler(commands=["start"])
def start(msg):
    track_user(msg.from_user.id)
    text, inline = build_main_menu()
    start_image = get_config("start_image")

    kb = telebot.types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add("📥 Download")

    if start_image:
        try:
            bot.send_photo(msg.chat.id, photo=start_image, caption=text, reply_markup=kb)
        except Exception:
            bot.send_message(msg.chat.id, text, reply_markup=kb)
    else:
        bot.send_message(msg.chat.id, text, reply_markup=kb)

    bot.send_message(msg.chat.id, "👇 Select Option Below:", reply_markup=inline)


@bot.callback_query_handler(func=lambda c: c.data == "go_home")
def go_home_cb(call):
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass
    text, inline = build_main_menu()
    try:
        bot.delete_message(call.message.chat.id, call.message.message_id)
    except Exception:
        pass
    bot.send_message(call.message.chat.id, text, reply_markup=inline)


# ================= DOWNLOAD & FOLDERS =================
@bot.callback_query_handler(func=lambda c: c.data == "quick_download")
def quick_download_cb(call):
    uid = call.from_user.id
    chat_id = call.message.chat.id
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass

    plans = load_plans()
    active_grants = get_active_grants(uid)
    direct_videos = []
    for pid in active_grants:
        direct_videos.extend(expand_plan_targets(pid, plans)["videos"])
    if is_admin(uid):
        for p in plans.values():
            direct_videos.extend(p.get("videos") or [])
    direct_videos = list(dict.fromkeys(direct_videos))

    folders = get_folders() or []
    unlocked_folders = [f for f in folders if has_any_folder_access(uid, f)]

    if not direct_videos and not unlocked_folders and not is_admin(uid):
        bot.send_message(chat_id, "❌ Koi active plan ya folder pass nahi hai.", reply_markup=build_plans_keyboard(uid))
        return

    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    if direct_videos:
        kb.add(telebot.types.InlineKeyboardButton(f"🎬 Plan Videos ({len(direct_videos)})", callback_data="send_plan_videos"))
    for f in unlocked_folders:
        kb.add(telebot.types.InlineKeyboardButton(f"📂 {f} ✅", callback_data=f"quick_open_{f}"))
    kb.add(telebot.types.InlineKeyboardButton("🏠 Main Menu", callback_data="go_home"))
    bot.send_message(chat_id, "📥 <b>YOUR UNLOCKED CONTENT</b>", reply_markup=kb, parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data == "send_plan_videos")
def send_plan_videos_cb(call):
    uid = call.from_user.id
    chat_id = call.message.chat.id
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass

    plans = load_plans()
    vids = []
    if is_admin(uid):
        for p in plans.values():
            vids.extend(p.get("videos") or [])
    else:
        for pid in get_active_grants(uid):
            vids.extend(expand_plan_targets(pid, plans)["videos"])
    vids = list(dict.fromkeys(vids))

    if not vids:
        bot.send_message(chat_id, "❌ Is plan me abhi videos nahi hain.")
        return

    cap = get_video_caption_html("Auto-delete in 25 min")
    sent_ids = []
    for vid in vids:
        try:
            m = bot.send_video(chat_id, vid, caption=cap, parse_mode="HTML", protect_content=True)
            sent_ids.append(m.message_id)
        except Exception as e:
            print("send_plan_videos error:", e)
    if sent_ids:
        set_expiry(uid, sent_ids, chat_id, time.time() + 1500)


@bot.callback_query_handler(func=lambda c: c.data.startswith("quick_open_"))
def quick_open_cb(call):
    uid = call.from_user.id
    chat_id = call.message.chat.id
    folder = call.data.replace("quick_open_", "", 1).strip()
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass

    if not has_any_folder_access(uid, folder):
        bot.send_message(chat_id, "🔒 Access expire ho chuka hai ya locked hai.")
        return

    vids = get_videos(folder) or []
    if not vids:
        bot.send_message(chat_id, "❌ Is folder me videos nahi hain.")
        return

    cap = get_video_caption_html(f"{folder} • Auto-delete 25m")
    sent_ids = []
    for v in vids:
        try:
            m = bot.send_video(chat_id, v["file_id"], caption=cap, parse_mode="HTML", protect_content=True)
            sent_ids.append(m.message_id)
        except Exception as e:
            print("quick_open error:", e)
    if sent_ids:
        set_expiry(uid, sent_ids, chat_id, time.time() + 1500)


@bot.callback_query_handler(func=lambda c: c.data == "folder_pass_menu")
def folder_pass_menu(call):
    folders = get_folders() or []
    if not folders:
        bot.answer_callback_query(call.id, "❌ No folders available", show_alert=True)
        return
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for f in folders:
        price = get_config(f"folder_price_{f}") or "49"
        unlocked = " ✅" if has_any_folder_access(call.from_user.id, f) else f" 🔒 ₹{price}"
        kb.add(telebot.types.InlineKeyboardButton(f"📂 {f}{unlocked}", callback_data=f"quick_open_{f}"))
    kb.add(telebot.types.InlineKeyboardButton("🏠 Main Menu", callback_data="go_home"))
    bot.send_message(call.message.chat.id, "📁 <b>FOLDER PASSES</b>", reply_markup=kb, parse_mode="HTML")


# ================= ADMIN PANEL & BUILDERS =================
@bot.message_handler(commands=["admin"])
def admin_panel(msg):
    if not is_admin(msg.from_user.id):
        return

    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        telebot.types.InlineKeyboardButton("🎁 Offer to Non-Buyers", callback_data="adm_offer_menu"),
        telebot.types.InlineKeyboardButton("✏️ Edit Video Text (Always Bold)", callback_data="adm_set_vtext"),
        telebot.types.InlineKeyboardButton("➕ Add / Edit Plan", callback_data="adm_plans_list"),
        telebot.types.InlineKeyboardButton("🧩 All Plan Bundle Builder", callback_data="adm_bundle_builder"),
        telebot.types.InlineKeyboardButton("🎬 Set Plan Demo (One-Shot)", callback_data="adm_demo_select"),
        telebot.types.InlineKeyboardButton("📥 Add Video to Plan", callback_data="adm_vid_select"),
        telebot.types.InlineKeyboardButton("👥 Segmented User List", callback_data="ulist_all_1"),
    )

    text = (
        "🛠 <b>ADMIN PANEL</b>\n"
        "• <code>/addplan ID|Name|Price|Days|UPI</code>\n"
        "• <code>/setexpiry PLAN_ID DAYS</code>\n"
        "• <code>/setrenew PLAN_ID RENEW_PRICE WINDOW_DAYS</code>\n"
        "• <code>/setvideotext BOLD_TEXT</code>\n"
        "• <code>/finduser USER_ID</code> | <code>/revoke USER_ID [PLAN_ID|ALL]</code>"
    )
    bot.send_message(msg.chat.id, text, reply_markup=kb, parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data == "adm_offer_menu")
def adm_offer_menu(call):
    if not is_admin(call.from_user.id):
        return
    users = sorted(set(list(get_all_users() or []) + list(all_user_ids)))
    folders = get_folders() or []
    non_buyers = [u for u in users if get_user_category(u, folders)[0] == "none"]
    curr_offer = get_config("offer_text") or "Special offer! Abhi join karein."

    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        telebot.types.InlineKeyboardButton("✏️ Set Offer Text", callback_data="adm_set_offer"),
        telebot.types.InlineKeyboardButton(f"🚀 Send Offer to {len(non_buyers)} Non-Buyers", callback_data="send_offer_none"),
    )
    bot.send_message(call.message.chat.id, f"🎁 <b>Current Offer:</b>\n{html.escape(curr_offer)}", reply_markup=kb, parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data == "adm_set_offer")
def adm_set_offer(call):
    if not is_admin(call.from_user.id):
        return
    admin_states[call.from_user.id] = {"mode": "set_offer"}
    bot.send_message(call.message.chat.id, "✏️ Offer message bhejein:")


@bot.callback_query_handler(func=lambda c: c.data == "adm_set_vtext")
def adm_set_vtext(call):
    if not is_admin(call.from_user.id):
        return
    admin_states[call.from_user.id] = {"mode": "set_video_text"}
    bot.send_message(call.message.chat.id, "✏️ Video caption text bhejein (automatically <b>BOLD</b> me save hoga):")


@bot.message_handler(commands=["setvideotext"])
def set_videotext_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    txt = msg.text.replace("/setvideotext", "", 1).strip()
    if not txt:
        bot.reply_to(msg, "Usage: /setvideotext Your Bold Text")
        return
    set_config("video_caption", txt)
    bot.reply_to(msg, f"✅ Saved: {format_bold_caption(txt)}", parse_mode="HTML")


@bot.message_handler(commands=["addplan"])
def addplan_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    raw = msg.text.replace("/addplan", "", 1).strip()
    parts = [x.strip() for x in raw.split("|")]
    if len(parts) < 4:
        bot.reply_to(msg, "Usage: <code>/addplan PLAN_ID|Name|Price|Days|UPI_OPTIONAL</code>", parse_mode="HTML")
        return
    pid, name, price, days = parts[0], parts[1], parts[2], int(parts[3])
    upi = parts[4] if len(parts) > 4 else (get_config("upi_id") or "")

    plans = load_plans()
    plan = plans.get(pid, {"videos": [], "folders": [], "demo": {"file_id": None, "type": None, "text": ""}})
    plan.update({"name": name, "price": price, "days": days, "upi_id": upi})
    plans[pid] = plan
    save_plans(plans)
    bot.reply_to(msg, f"✅ Plan <b>{html.escape(name)}</b> ({days}d, ₹{price}) saved!", parse_mode="HTML")


@bot.message_handler(commands=["setexpiry"])
def setexpiry_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split()
    if len(parts) < 3:
        bot.reply_to(msg, "Usage: <code>/setexpiry PLAN_ID DAYS</code> (0 = lifetime)", parse_mode="HTML")
        return
    pid, days = parts[1], int(parts[2])
    plans = load_plans()
    if pid not in plans:
        bot.reply_to(msg, "❌ Plan not found")
        return
    plans[pid]["days"] = days
    save_plans(plans)
    bot.reply_to(msg, f"✅ Expiry for <b>{html.escape(pid)}</b> set to <b>{days}</b> days.", parse_mode="HTML")


@bot.message_handler(commands=["setrenew"])
def setrenew_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split()
    if len(parts) < 4:
        bot.reply_to(msg, "Usage: <code>/setrenew PLAN_ID RENEW_PRICE WINDOW_DAYS</code>", parse_mode="HTML")
        return
    pid, rprice, rdays = parts[1], parts[2], int(parts[3])
    plans = load_plans()
    if pid not in plans:
        bot.reply_to(msg, "❌ Plan not found")
        return
    plans[pid]["renew_price"] = rprice
    plans[pid]["renew_window_days"] = rdays
    save_plans(plans)
    bot.reply_to(msg, f"✅ Renewal offer for <b>{html.escape(pid)}</b>: ₹{rprice} within {rdays} days.", parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data == "adm_bundle_builder")
def adm_bundle_builder(call):
    if not is_admin(call.from_user.id):
        return
    plans = load_plans()
    bundle = plans.get(BUNDLE_ID, {})
    selected = set(bundle.get("included_plans") or [])

    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for pid, p in plans.items():
        if pid == BUNDLE_ID:
            continue
        mark = "☑️" if pid in selected else "⬜"
        kb.add(telebot.types.InlineKeyboardButton(f"{mark} {p.get('name', pid)} (₹{p.get('price')})", callback_data=f"btoggle_{pid}"))
    kb.add(telebot.types.InlineKeyboardButton("💰 Set Bundle Price", callback_data="bset_price"))

    text = f"🧩 <b>ALL PLAN BUNDLE BUILDER</b>\nCurrent Price: <b>₹{bundle.get('price', '199')}</b>"
    try:
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id, reply_markup=kb, parse_mode="HTML")
    except Exception:
        bot.send_message(call.message.chat.id, text, reply_markup=kb, parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data.startswith("btoggle_"))
def btoggle_cb(call):
    if not is_admin(call.from_user.id):
        return
    pid = call.data.replace("btoggle_", "", 1)
    plans = load_plans()
    bundle = plans.setdefault(BUNDLE_ID, {"name": "All Plan Bundle", "price": "199", "days": 30, "included_plans": [], "is_bundle": True})
    inc = set(bundle.get("included_plans") or [])
    if pid in inc:
        inc.remove(pid)
    else:
        inc.add(pid)
    bundle["included_plans"] = sorted(inc)
    save_plans(plans)
    adm_bundle_builder(call)


@bot.callback_query_handler(func=lambda c: c.data == "bset_price")
def bset_price_cb(call):
    if not is_admin(call.from_user.id):
        return
    admin_states[call.from_user.id] = {"mode": "set_bundle_price"}
    bot.send_message(call.message.chat.id, "💰 All Plan Bundle ka naya price likhein (e.g. 199):")


@bot.callback_query_handler(func=lambda c: c.data in {"adm_demo_select", "adm_vid_select", "adm_plans_list"})
def adm_plan_action_list(call):
    if not is_admin(call.from_user.id):
        return
    mode = "set_demo" if call.data == "adm_demo_select" else ("add_vid" if call.data == "adm_vid_select" else "view")
    plans = load_plans()
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for pid, p in plans.items():
        kb.add(telebot.types.InlineKeyboardButton(f"{p.get('name', pid)} ({pid})", callback_data=f"psel_{mode}_{pid}"))
    bot.send_message(call.message.chat.id, "Plan select karein:", reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data.startswith("psel_"))
def psel_cb(call):
    if not is_admin(call.from_user.id):
        return
    _, mode, pid = call.data.split("_", 2)
    if mode == "set_demo":
        admin_states[call.from_user.id] = {"mode": "set_plan_demo", "plan_id": pid}
        bot.send_message(call.message.chat.id, f"🎬 <b>{html.escape(pid)}</b> ke liye ek hi message me Video/Photo + Caption bhejein:", parse_mode="HTML")
    elif mode == "add_vid":
        admin_states[call.from_user.id] = {"mode": "add_plan_video", "plan_id": pid}
        bot.send_message(call.message.chat.id, f"📥 <b>{html.escape(pid)}</b> me add karne ke liye videos bhejein:", parse_mode="HTML")
    else:
        p = load_plans().get(pid, {})
        bot.send_message(
            call.message.chat.id,
            f"📦 <b>{html.escape(pid)}</b>\nPrice: ₹{p.get('price')} | Days: {p.get('days')} | Renew: ₹{p.get('renew_price') or '-'} ({p.get('renew_window_days') or 0}d)\nVideos: {len(p.get('videos') or [])}",
            parse_mode="HTML",
        )


# ================= USER LIST, FINDUSER, REVOKE & OFFER =================
def render_user_list(chat_id, cat="all", page=1, message_id=None):
    users = sorted(set(list(get_all_users() or []) + list(all_user_ids)))
    folders = get_folders() or []
    counts = {"all": len(users), "vip": 0, "folder": 0, "both": 0, "none": 0}
    meta = {}
    for u in users:
        c, badge = get_user_category(u, folders)
        counts[c] += 1
        meta[u] = (c, badge)

    filtered = users if cat == "all" else [u for u in users if meta[u][0] == cat]
    per_page = 10
    total_pages = max(1, (len(filtered) + per_page - 1) // per_page)
    page = max(1, min(page, total_pages))
    batch = filtered[(page - 1) * per_page : page * per_page]

    lines = [f"📋 <b>USERS ({cat.upper()})</b> Page {page}/{total_pages}"]
    for u in batch:
        _, badge = meta[u]
        grants = get_active_grants(u)
        exp_str = ", ".join(f"{k}:{format_expiry_text(v.get('expires_at'))}" for k, v in grants.items()) or "No active plan"
        lines.append(f"• <code>{u}</code> — <b>{badge}</b>\n  <i>{html.escape(exp_str)}</i>")

    kb = telebot.types.InlineKeyboardMarkup(row_width=3)
    kb.add(
        telebot.types.InlineKeyboardButton(f"All ({counts['all']})", callback_data="ulist_all_1"),
        telebot.types.InlineKeyboardButton(f"VIP ({counts['vip']})", callback_data="ulist_vip_1"),
        telebot.types.InlineKeyboardButton(f"Pass ({counts['folder']})", callback_data="ulist_folder_1"),
    )
    kb.add(
        telebot.types.InlineKeyboardButton(f"Both ({counts['both']})", callback_data="ulist_both_1"),
        telebot.types.InlineKeyboardButton(f"None ({counts['none']})", callback_data="ulist_none_1"),
    )
    if cat == "none" and counts["none"] > 0:
        kb.add(telebot.types.InlineKeyboardButton(f"🎁 Offer {counts['none']} Non-Buyers", callback_data="send_offer_none"))

    txt = "\n".join(lines)
    if message_id:
        try:
            bot.edit_message_text(txt, chat_id, message_id, reply_markup=kb, parse_mode="HTML")
            return
        except Exception:
            pass
    bot.send_message(chat_id, txt, reply_markup=kb, parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data.startswith("ulist_"))
def ulist_cb(call):
    if not is_admin(call.from_user.id):
        return
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass
    _, cat, page = call.data.split("_", 2)
    render_user_list(call.message.chat.id, cat, int(page), call.message.message_id)


@bot.callback_query_handler(func=lambda c: c.data == "send_offer_none")
def send_offer_none_cb(call):
    if not is_admin(call.from_user.id):
        return
    try:
        bot.answer_callback_query(call.id, "🎁 Sending offer...")
    except Exception:
        pass
    users = sorted(set(list(get_all_users() or []) + list(all_user_ids)))
    folders = get_folders() or []
    targets = [u for u in users if get_user_category(u, folders)[0] == "none"]
    offer_txt = get_config("offer_text") or "🎁 Special offer! Abhi plans check karein."
    sent = 0
    for u in targets:
        try:
            bot.send_message(u, f"<b>{html.escape(offer_txt)}</b>", reply_markup=build_plans_keyboard(u), parse_mode="HTML")
            sent += 1
            time.sleep(0.04)
        except Exception:
            pass
    bot.send_message(call.message.chat.id, f"✅ Offer sent to {sent}/{len(targets)} non-buyers.")


@bot.message_handler(commands=["finduser"])
def finduser_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    parts = msg.text.strip().split()
    if len(parts) < 2 or not parts[1].isdigit():
        return
    uid = int(parts[1])
    grants = get_active_grants(uid)
    lines = [f"🔍 <b>User:</b> <code>{uid}</code>"]
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for pid, info in grants.items():
        lines.append(f"• <b>{pid}</b>: {format_expiry_text(info.get('expires_at'))}")
        kb.add(telebot.types.InlineKeyboardButton(f"🚫 Revoke {pid}", callback_data=f"btnrevoke_{uid}_{pid}"))
    if len(grants) > 1:
        kb.add(telebot.types.InlineKeyboardButton("⛔ Revoke ALL", callback_data=f"btnrevoke_{uid}_ALL"))
    bot.send_message(msg.chat.id, "\n".join(lines), reply_markup=kb, parse_mode="HTML")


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
    bot.reply_to(msg, f"🚫 Revoked {pid} for {uid}")


# ================= MEDIA & STATE HANDLER =================
@bot.message_handler(content_types=["photo", "video"])
def handle_media(msg):
    track_user(msg.from_user.id)
    uid = msg.from_user.id
    state = admin_states.get(uid)

    if is_admin(uid) and isinstance(state, dict):
        mode = state.get("mode")
        pid = state.get("plan_id")
        if mode == "set_plan_demo" and pid:
            plans = load_plans()
            mtype = "video" if msg.content_type == "video" else "photo"
            fid = msg.video.file_id if mtype == "video" else msg.photo[-1].file_id
            plans.setdefault(pid, {})["demo"] = {
                "file_id": fid,
                "type": mtype,
                "text": (msg.caption or "").strip(),
            }
            save_plans(plans)
            admin_states[uid] = None
            bot.reply_to(msg, f"✅ One-shot demo saved for <b>{html.escape(pid)}</b>!", parse_mode="HTML")
            return
        if mode == "add_plan_video" and pid and msg.content_type == "video":
            plans = load_plans()
            vids = plans.setdefault(pid, {}).setdefault("videos", [])
            if msg.video.file_id not in vids:
                vids.append(msg.video.file_id)
                save_plans(plans)
            bot.reply_to(msg, f"✅ Video added to <b>{html.escape(pid)}</b> (Total: {len(vids)})", parse_mode="HTML")
            return

    if is_admin(uid) and msg.content_type == "video" and uid in current_folder:
        add_video(current_folder[uid], msg.video.file_id)
        bot.reply_to(msg, f"✅ Saved in {current_folder[uid]}")
        return

    if msg.content_type == "photo":
        pid = user_pending_folder.get(uid, "ONLINE_VIP_PLAN")
        add_pending(uid, msg.photo[-1].file_id)
        set_config(f"pending_type_{uid}", pid)
        bot.send_message(msg.chat.id, f"⏳ Screenshot received for <b>{html.escape(pid)}</b>.", parse_mode="HTML")


@bot.message_handler(func=lambda m: is_admin(m.from_user.id) and isinstance(admin_states.get(m.from_user.id), dict))
def handle_admin_text_state(msg):
    uid = msg.from_user.id
    state = admin_states.get(uid) or {}
    mode = state.get("mode")

    if mode == "set_offer":
        set_config("offer_text", msg.text.strip())
        admin_states[uid] = None
        bot.reply_to(msg, "✅ Offer text updated!")
    elif mode == "set_video_text":
        set_config("video_caption", msg.text.strip())
        admin_states[uid] = None
        bot.reply_to(msg, f"✅ Video text saved: {format_bold_caption(msg.text)}", parse_mode="HTML")
    elif mode == "set_bundle_price":
        plans = load_plans()
        plans.setdefault(BUNDLE_ID, {"name": "All Plan Bundle", "days": 30, "included_plans": [], "is_bundle": True})["price"] = msg.text.strip()
        save_plans(plans)
        admin_states[uid] = None
        bot.reply_to(msg, f"✅ Bundle price set to ₹{msg.text.strip()}")


# ================= APPROVALS & REVOKE =================
@bot.message_handler(commands=["requests"])
def requests_cmd(msg):
    if not is_admin(msg.from_user.id):
        return
    pending = get_pending() or []
    if not pending:
        bot.send_message(msg.chat.id, "❌ No pending requests")
        return
    for d in pending:
        uid = d["user_id"]
        pid = get_config(f"pending_type_{uid}") or "ONLINE_VIP_PLAN"
        price, _, _ = get_effective_plan_price(uid, pid)
        kb = telebot.types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            telebot.types.InlineKeyboardButton(f"✅ Approve ({pid})", callback_data=f"apv_{uid}_{pid}"),
            telebot.types.InlineKeyboardButton("❌ Reject", callback_data=f"rej_{uid}"),
        )
        bot.send_photo(msg.chat.id, d["file_id"], caption=f"📩 User <code>{uid}</code> • <b>{html.escape(pid)}</b> • ₹{price}", reply_markup=kb, parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data.startswith("apv_"))
def approve_cb(call):
    if not is_admin(call.from_user.id):
        return
    _, rest = call.data.split("_", 1)
    uid_s, pid = rest.split("_", 1)
    uid = int(uid_s)
    remove_pending(uid)
    exp = grant_plan_access(uid, pid)

    try:
        bot.answer_callback_query(call.id, f"✅ Approved {pid}", show_alert=True)
    except Exception:
        pass
    try:
        bot.send_message(uid, f"🎊 <b>{html.escape(pid)}</b> approved!\n⏳ Expiry: <b>{format_expiry_text(exp)}</b>", parse_mode="HTML")
    except Exception:
        pass

    kb = telebot.types.InlineKeyboardMarkup()
    kb.add(telebot.types.InlineKeyboardButton(f"🚫 Revoke {pid}", callback_data=f"btnrevoke_{uid}_{pid}"))
    try:
        bot.edit_message_caption(f"✅ Approved <code>{uid}</code> ({pid})", call.message.chat.id, call.message.message_id, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass


@bot.callback_query_handler(func=lambda c: c.data.startswith("btnrevoke_"))
def btnrevoke_cb(call):
    if not is_admin(call.from_user.id):
        return
    _, rest = call.data.split("_", 1)
    uid_s, pid = rest.split("_", 1)
    uid = int(uid_s)
    revoke_plan_access(uid, pid)
    try:
        bot.answer_callback_query(call.id, f"🚫 Revoked {pid}", show_alert=True)
    except Exception:
        pass
    try:
        bot.send_message(uid, f"⚠️ Aapka <b>{html.escape(pid)}</b> access revoke kar diya gaya hai.", parse_mode="HTML")
    except Exception:
        pass


@bot.callback_query_handler(func=lambda c: c.data.startswith("rej_"))
def rej_cb(call):
    if not is_admin(call.from_user.id):
        return
    uid = int(call.data.split("_", 1)[1])
    remove_pending(uid)
    try:
        bot.answer_callback_query(call.id, "❌ Rejected", show_alert=True)
        bot.send_message(uid, "❌ Payment request rejected.")
    except Exception:
        pass


@bot.message_handler(func=lambda m: m.text == "📥 Download")
def reply_download_btn(msg):
    track_user(msg.from_user.id)
    uid = msg.from_user.id
    folders = get_folders() or []
    unlocked = [f for f in folders if has_any_folder_access(uid, f)]
    if not unlocked and not get_active_grants(uid) and not is_admin(uid):
        bot.send_message(msg.chat.id, "❌ Active plan required.", reply_markup=build_plans_keyboard(uid))
        return
    kb = telebot.types.ReplyKeyboardMarkup(resize_keyboard=True)
    for f in unlocked:
        kb.add(f"📂 {f}")
    bot.send_message(msg.chat.id, "Select folder:", reply_markup=kb)


@bot.message_handler(func=lambda m: m.text and m.text.startswith("📂 "))
def reply_open_folder(msg):
    folder = msg.text.replace("📂 ", "", 1).strip()
    if not has_any_folder_access(msg.from_user.id, folder):
        bot.send_message(msg.chat.id, "🔒 Locked / Expired.")
        return
    vids = get_videos(folder) or []
    cap = get_video_caption_html(f"{folder} • Auto-delete 25m")
    sent_ids = []
    for v in vids:
        m = bot.send_video(msg.chat.id, v["file_id"], caption=cap, parse_mode="HTML", protect_content=True)
        sent_ids.append(m.message_id)
    if sent_ids:
        set_expiry(msg.from_user.id, sent_ids, msg.chat.id, time.time() + 1500)


print("Bot Running...")
bot.infinity_polling(skip_pending=True)
