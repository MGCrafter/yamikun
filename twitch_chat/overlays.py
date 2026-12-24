"""Twitch overlay settings and a bounded, replay-safe feed stored alongside the bot."""
from __future__ import annotations

import asyncio
import json
import re
import time
from copy import deepcopy
from urllib.parse import urlsplit

WIDGETS = ("alerts", "chat", "activity")
CHAT_MESSAGE = "channel.chat.message"
REWARD_EVENT = "channel.channel_points_custom_reward_redemption.add"
REWARD_SCOPE = "channel:read:redemptions"
REWARD_ID = re.compile(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}")
CLIP_ID = re.compile(r"[a-zA-Z0-9_-]{24}")
CHAT_EVENTS = {
    CHAT_MESSAGE: "message",
    "channel.chat.message_delete": "delete",
    "channel.chat.clear": "clear",
    "channel.chat.clear_user_messages": "clear_user",
}
# Twitch type, version, broadcaster grant, field used for the displayed amount.
ALERTS = {
    "follow": ("channel.follow", "2", "moderator:read:followers", None),
    "sub": ("channel.subscribe", "1", "channel:read:subscriptions", None),
    "resub": ("channel.subscription.message", "1", "channel:read:subscriptions", "cumulative_months"),
    "gift": ("channel.subscription.gift", "1", "channel:read:subscriptions", "total"),
    "cheer": ("channel.cheer", "1", "bits:read", "bits"),
    "raid": ("channel.raid", "1", None, "viewers"),
    "reward": (REWARD_EVENT, "1", REWARD_SCOPE, None),
}
ALERT_TYPES = {meta[0]: kind for kind, meta in ALERTS.items()}
OVERLAY_SCOPES = {scope for _, _, scope, _ in ALERTS.values() if scope}
DEFAULT_TITLES = {
    "follow": "Danke fürs Folgen, {name}!",
    "sub": "Danke fürs Abo, {name}!",
    "resub": "{name} ist seit {amount} Monaten dabei!",
    "gift": "{name} verschenkt {amount} Subs!",
    "cheer": "{name} feiert mit {amount} Bits!",
    "raid": "{name} raidet mit {amount} Zuschauern!",
}
SOUND_MODES = {"inherit", "off", "chime", "sparkle", "clip"}
COMMON = {
    "enabled": False, "accent": "#c4a4ff", "text_color": "#ffffff", "background": "#190e29",
    "opacity": 92, "radius": 16, "font": "sans", "font_size": 24, "animation": "slide",
    "position": "center", "width": 640, "height": 260,
}
DEFAULTS = {
    "alerts": {
        **COMMON, "duration": 5, "sound": "off", "volume": 45,
        "events": {
            kind: {"enabled": True, "title": title, "image": "", "clip": "", "sound_mode": "inherit"}
            for kind, title in DEFAULT_TITLES.items()
        },
        "rewards": {},
    },
    "chat": {
        **COMMON, "position": "bottom-left", "font_size": 18, "width": 440, "height": 550,
        "limit": 7, "duration": 45, "hide_bots": True, "hide_commands": True, "name_colors": False,
        "message_layout": "compact", "show_badges": True,
    },
    "activity": {
        **COMMON, "position": "top-left", "font_size": 16, "width": 460, "height": 260,
        "limit": 3, "types": list(DEFAULT_TITLES),
    },
}
COLORS = ("accent", "text_color", "background")
TEST_NAMES = {
    "follow": ("Mondfuchs", 1), "sub": ("Nachtpixel", 1), "resub": ("Sternfalter", 6),
    "gift": ("MochiMaus", 5), "cheer": ("Nova", 500), "raid": ("Pixelparty", 24),
}
CHAT_TTL = 600
ACTIVITY_TTL = 7 * 86400
ALERT_TTL = 90
MAX_SOUNDS = 64
MAX_SOUND_STORAGE = 16 * 1024 * 1024


def event_condition(event_type, cid, bot_id):
    if event_type in CHAT_EVENTS:
        return {"broadcaster_user_id": cid, "user_id": bot_id}
    if event_type == "channel.follow":
        return {"broadcaster_user_id": cid, "moderator_user_id": cid}
    if event_type == "channel.raid":
        return {"to_broadcaster_user_id": cid}
    return {"broadcaster_user_id": cid}


def subscription_channel(sub, bot_id):
    event_type, condition = sub.get("type"), sub.get("condition")
    if not isinstance(condition, dict) or (event_type not in CHAT_EVENTS and event_type not in ALERT_TYPES):
        return None
    target = "to_broadcaster_user_id" if event_type == "channel.raid" else "broadcaster_user_id"
    cid = condition.get(target)
    version = ALERTS[ALERT_TYPES[event_type]][1] if event_type in ALERT_TYPES else "1"
    if not isinstance(cid, str) or not re.fullmatch(r"[0-9]{1,32}", cid) or sub.get("version", "1") != version:
        return None
    expected = event_condition(event_type, cid, bot_id)
    if event_type == REWARD_EVENT and condition.get("reward_id") is None:
        condition = {key: value for key, value in condition.items() if key != "reward_id"}
    if {key: value for key, value in condition.items() if value != ""} != expected:
        return None
    return cid


def with_sound_mode(design, previous):
    if not isinstance(design, dict):
        return design
    old_clip = previous.get("clip", "")
    clip = design.get("clip", old_clip)
    if clip == old_clip and "sound_mode" in previous:
        mode = previous["sound_mode"]
    else:
        mode = "clip" if clip else "inherit"
    return {"clip": clip, "sound_mode": mode, **design}


def validate_design(design):
    if (not isinstance(design, dict) or set(design) != {"enabled", "title", "image", "clip", "sound_mode"}
            or type(design["enabled"]) is not bool):
        raise ValueError("event")
    title, image, clip = design["title"], design["image"], design["clip"]
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 140 or any(ord(char) < 32 for char in title):
        raise ValueError("title")
    if not isinstance(image, str) or len(image) > 1024 or any(char.isspace() or ord(char) < 32 for char in image):
        raise ValueError("image")
    if image:
        url = urlsplit(image)
        if url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None:
            raise ValueError("image")
    if not isinstance(clip, str) or (clip and not CLIP_ID.fullmatch(clip)):
        raise ValueError("clip")
    mode = design["sound_mode"]
    if not isinstance(mode, str) or mode not in SOUND_MODES or (mode == "clip" and not clip):
        raise ValueError("sound_mode")


def alert_clip_ids(settings):
    return {design["clip"] for design in (*settings["events"].values(), *settings["rewards"].values()) if design.get("clip")}


def validate_test_audio(audio):
    if not isinstance(audio, dict) or set(audio) != {"mode", "clip", "volume"}:
        raise ValueError("test_audio")
    mode, clip, volume = audio["mode"], audio["clip"], audio["volume"]
    if not isinstance(mode, str) or mode not in SOUND_MODES or mode == "inherit":
        raise ValueError("test_audio_mode")
    if not isinstance(clip, str) or (mode == "clip" and not CLIP_ID.fullmatch(clip)) or (mode != "clip" and clip):
        raise ValueError("test_audio_clip")
    if type(volume) is not int or not 0 <= volume <= 100:
        raise ValueError("test_audio_volume")
    return audio


def validate(widget, settings, previous=None):
    default = DEFAULTS[widget]
    if widget == "chat" and isinstance(settings, dict):
        previous = previous or default
        settings = {**{key: previous[key] for key in ("message_layout", "show_badges")}, **settings}
    if widget == "alerts" and isinstance(settings, dict):
        previous = previous or default
        # An editor tab opened before the upgrade may omit these settings.
        settings = {"rewards": previous["rewards"], **settings}
        if isinstance(settings.get("events"), dict):
            settings["events"] = {
                kind: with_sound_mode(design, previous["events"].get(kind, {}))
                for kind, design in settings["events"].items()
            }
        if isinstance(settings["rewards"], dict):
            settings["rewards"] = {
                rid: with_sound_mode(design, previous["rewards"].get(rid, {}))
                for rid, design in settings["rewards"].items()
            }
    if not isinstance(settings, dict) or set(settings) != set(default):
        raise ValueError("fields")
    if any(type(value) is not type(default[key]) for key, value in settings.items()):
        raise ValueError("types")
    if any(not re.fullmatch(r"#[a-fA-F0-9]{6}", settings[key]) for key in COLORS):
        raise ValueError("colors")
    choices = {
        "font": {"sans", "serif", "mono", "rounded"},
        "animation": {"none", "fade", "slide", "pop"},
        "position": {"top-left", "top", "top-right", "left", "center", "right", "bottom-left", "bottom", "bottom-right"},
        "sound": {"off", "chime", "sparkle"},
        "message_layout": {"compact", "block"},
    }
    if any(settings[key] not in allowed for key, allowed in choices.items() if key in settings):
        raise ValueError("choice")
    bounds = {
        "font_size": (12, 72), "opacity": (0, 100), "radius": (0, 40), "width": (240, 1920), "height": (100, 1080),
        "duration": (2, 15) if widget == "alerts" else (5, 180),
        "limit": (1, 15) if widget == "chat" else (1, 6), "volume": (0, 100),
    }
    if any(not low <= settings[key] <= high for key, (low, high) in bounds.items() if key in settings):
        raise ValueError("range")
    if widget == "activity":
        kinds = settings["types"]
        if not kinds or any(not isinstance(kind, str) or kind not in DEFAULT_TITLES for kind in kinds) or len(set(kinds)) != len(kinds):
            raise ValueError("activity_types")
    if widget == "alerts":
        events = settings["events"]
        if set(events) != set(DEFAULT_TITLES):
            raise ValueError("events")
        for event in events.values():
            validate_design(event)
        rewards = settings["rewards"]
        if len(rewards) > 50:
            raise ValueError("rewards")
        for rid, reward in rewards.items():
            if not REWARD_ID.fullmatch(rid) or not isinstance(reward, dict):
                raise ValueError("reward")
            label, cost = reward.get("label"), reward.get("cost")
            if not isinstance(label, str) or not 1 <= len(label.strip()) <= 45 or any(ord(char) < 32 for char in label):
                raise ValueError("reward_label")
            if type(cost) is not int or not 1 <= cost <= 1_000_000_000:
                raise ValueError("reward_cost")
            validate_design({key: value for key, value in reward.items() if key not in {"label", "cost"}})
        if settings["enabled"] and not any(item["enabled"] for item in (*events.values(), *rewards.values())):
            raise ValueError("events")
    return settings


def event_types(widget, settings):
    if not settings["enabled"]:
        return set()
    if widget == "chat":
        return set(CHAT_EVENTS)
    if widget == "activity":
        kinds = settings["types"]
    else:
        kinds = [kind for kind, event in settings["events"].items() if event["enabled"]]
        if any(reward["enabled"] for reward in settings["rewards"].values()):
            kinds.append("reward")
    return {ALERTS[kind][0] for kind in kinds}


def alert_payload(kind, event):
    if kind == "sub" and event.get("is_gift") is True:
        return None
    _, _, _, amount_field = ALERTS[kind]
    name = event.get("from_broadcaster_user_name") if kind == "raid" else event.get("user_name")
    if event.get("is_anonymous") is True:
        name = "Anonym"
    if not isinstance(name, str) or not name.strip():
        return None
    amount = event.get(amount_field, 1)
    if type(amount) is not int or not 1 <= amount <= 2_147_483_647:
        return None
    return {"kind": kind, "name": name[:64], "amount": amount}


def reward_payload(event):
    rid, reward = event.get("id"), event.get("reward")
    if not isinstance(rid, str) or not REWARD_ID.fullmatch(rid) or not isinstance(reward, dict):
        return None
    reward_id, title, cost = reward.get("id"), reward.get("title"), reward.get("cost")
    name = event.get("user_name")
    if (event.get("status") == "canceled" or not isinstance(reward_id, str) or not REWARD_ID.fullmatch(reward_id)
            or not isinstance(title, str) or not title.strip() or not isinstance(name, str) or not name.strip()
            or type(cost) is not int or not 1 <= cost <= 1_000_000_000):
        return None
    return {"kind": "reward", "reward_id": reward_id, "reward": title[:45], "name": name[:64], "amount": cost}


def badge_key(set_id, version):
    if all(isinstance(value, str) and 0 < len(value) <= 128 and value.isprintable() for value in (set_id, version)):
        return set_id, version
    return None


def badge_images(data):
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise ValueError("invalid_badges_response")
    images = {}
    for group in data["data"]:
        if not isinstance(group, dict) or not isinstance(group.get("versions"), list):
            continue
        for version in group["versions"]:
            if not isinstance(version, dict):
                continue
            key = badge_key(group.get("set_id"), version.get("id"))
            url = version.get("image_url_4x") or version.get("image_url_2x") or version.get("image_url_1x")
            if not key or not isinstance(url, str) or not url.startswith("https://") or len(url) > 1024:
                continue
            title = version.get("title")
            images[key] = {"url": url, "title": title[:100] if isinstance(title, str) and title else key[0]}
    return images


def chat_payload(event, bot_id, prefix):
    text = event["message"]["text"]
    stripped = text.lstrip()
    if re.match(r"^[!?.$]{1,3}link\s+", stripped, re.IGNORECASE):
        return None
    parts = []
    fragments = event["message"].get("fragments")
    # Twitch limits messages to 500 characters. Spaces between emotes are separate fragments.
    if isinstance(fragments, list) and 0 < len(fragments) <= 500:
        for fragment in fragments:
            if not isinstance(fragment, dict) or not isinstance(fragment.get("text"), str):
                continue
            emote = fragment.get("emote")
            emote_id = emote.get("id") if isinstance(emote, dict) else None
            part = {"text": fragment["text"][:500]}
            if fragment.get("type") == "emote" and isinstance(emote_id, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", emote_id):
                part["emote"] = emote_id
            parts.append(part)
    color = event.get("color")
    name = event.get("chatter_user_name")
    badges = event.get("badges")
    badge_ids = []
    if isinstance(badges, list):
        for badge in badges[:16]:
            if isinstance(badge, dict):
                key = badge_key(badge.get("set_id"), badge.get("id"))
                if key and key not in badge_ids:
                    badge_ids.append(key)
    return {
        "name": (name if isinstance(name, str) and name else event["chatter_user_login"])[:64],
        "color": color if isinstance(color, str) and re.fullmatch(r"#[a-fA-F0-9]{6}", color) else None,
        "parts": parts or [{"text": text[:500]}],
        "badge_ids": badge_ids,
        "bot": event["chatter_user_id"] == bot_id,
        "command": stripped.startswith(prefix),
    }


class OverlayStore:
    def __init__(self, conn):
        self.conn = conn
        self.waiters: dict[tuple[str, str], set[asyncio.Event]] = {}
        self.badges: dict[str, tuple[float, dict]] = {}
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS twitch_overlay_widgets (
                channel_id TEXT NOT NULL, widget TEXT NOT NULL, enabled INTEGER NOT NULL,
                settings TEXT NOT NULL, token_hash TEXT UNIQUE NOT NULL, token TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 1, enabled_since REAL NOT NULL,
                PRIMARY KEY (channel_id, widget)
            );
            CREATE TABLE IF NOT EXISTS twitch_overlay_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, channel_id TEXT NOT NULL, stream TEXT NOT NULL,
                kind TEXT NOT NULL, reference TEXT NOT NULL, actor TEXT NOT NULL,
                created REAL NOT NULL, payload TEXT NOT NULL,
                UNIQUE (channel_id, stream, reference)
            );
            CREATE INDEX IF NOT EXISTS twitch_overlay_stream ON twitch_overlay_events(channel_id, stream, seq);
            CREATE INDEX IF NOT EXISTS twitch_overlay_expiry ON twitch_overlay_events(stream, created);
            CREATE TABLE IF NOT EXISTS twitch_overlay_receipts (
                channel_id TEXT NOT NULL, stream TEXT NOT NULL, reference TEXT NOT NULL, expires REAL NOT NULL,
                PRIMARY KEY (channel_id,stream,reference)
            );
            CREATE INDEX IF NOT EXISTS twitch_overlay_receipt_expiry ON twitch_overlay_receipts(expires);
            CREATE TABLE IF NOT EXISTS twitch_overlay_sounds (
                channel_id TEXT NOT NULL, id TEXT NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL,
                content BLOB NOT NULL, created REAL NOT NULL, PRIMARY KEY (channel_id,id)
            );
            CREATE INDEX IF NOT EXISTS twitch_overlay_sound_expiry ON twitch_overlay_sounds(created);
        """)

    def widget(self, cid, widget):
        return self.conn.execute(
            "SELECT * FROM twitch_overlay_widgets WHERE channel_id=? AND widget=?", (cid, widget)
        ).fetchone()

    @staticmethod
    def settings(widget, row=None):
        config = deepcopy(DEFAULTS[widget])
        if row:
            saved = json.loads(row["settings"])
            config.update(saved)
            if widget == "chat":
                # Sources from before badges existed keep their look until the streamer enables them.
                config["show_badges"] = saved.get("show_badges", False)
            if widget == "alerts":
                for group in ("events", "rewards"):
                    config[group] = {key: with_sound_mode(design, {}) for key, design in config[group].items()}
        return config

    def sound_names(self, cid):
        return dict(self.conn.execute("SELECT id,name FROM twitch_overlay_sounds WHERE channel_id=?", (cid,)).fetchall())

    def save_sound(self, cid, clip_id, name, mime, content, keep=()):
        """Store an upload. Unused ones make room for it, the oldest first; `keep` are those the open editor needs."""
        with self.conn:
            sounds = self.conn.execute("""
                SELECT id, length(content) FROM twitch_overlay_sounds WHERE channel_id=? ORDER BY created, rowid
                """, (cid,)).fetchall()
            needed = alert_clip_ids(self.settings("alerts", self.widget(cid, "alerts"))) | self.test_clip_ids(cid) | set(keep)
            count, total, dropped = len(sounds) + 1, sum(size for _, size in sounds) + len(content), []
            for clip, size in sounds:
                if count <= MAX_SOUNDS and total <= MAX_SOUND_STORAGE:
                    break
                if clip not in needed:
                    dropped.append((cid, clip))
                    count, total = count - 1, total - size
            if count > MAX_SOUNDS or total > MAX_SOUND_STORAGE:
                return False
            self.conn.executemany("DELETE FROM twitch_overlay_sounds WHERE channel_id=? AND id=?", dropped)
            self.conn.execute("INSERT INTO twitch_overlay_sounds VALUES (?,?,?,?,?,?)",
                              (cid, clip_id, name, mime, content, time.time()))
        return True

    def sound(self, cid, clip_id):
        return self.conn.execute("SELECT mime,content FROM twitch_overlay_sounds WHERE channel_id=? AND id=?",
                                 (cid, clip_id)).fetchone()

    def test_clip_ids(self, cid):
        return {row[0] for row in self.conn.execute("""
            SELECT json_extract(payload, '$.test_audio.clip') FROM twitch_overlay_events
            WHERE channel_id=? AND stream='test' AND created>=?
            """, (cid, time.time() - ALERT_TTL)) if row[0]}

    def enabled_widgets(self, cid=None):
        if cid is None:
            return self.conn.execute("SELECT * FROM twitch_overlay_widgets WHERE enabled=1").fetchall()
        return self.conn.execute("SELECT * FROM twitch_overlay_widgets WHERE enabled=1 AND channel_id=?", (cid,)).fetchall()

    def save(self, cid, widget, config, token_hash, token):
        with self.conn:
            previous = self.settings(widget, self.widget(cid, widget)) if widget == "alerts" else None
            self.conn.execute("""
                INSERT INTO twitch_overlay_widgets (channel_id,widget,enabled,settings,token_hash,token,enabled_since)
                VALUES (?,?,?,?,?,?,?) ON CONFLICT(channel_id,widget) DO UPDATE SET
                    enabled=excluded.enabled, settings=excluded.settings, revision=revision+1,
                    enabled_since=CASE WHEN enabled=excluded.enabled THEN enabled_since ELSE excluded.enabled_since END
                """, (cid, widget, config["enabled"], json.dumps(config), token_hash, token, time.time()))
            if widget == "chat" and not config["enabled"]:
                self.conn.execute("DELETE FROM twitch_overlay_events WHERE channel_id=? AND stream='chat'", (cid,))
            if previous:
                replaced = alert_clip_ids(previous) - alert_clip_ids(config)
                if replaced:
                    replaced -= self.test_clip_ids(cid)
                self.conn.executemany("DELETE FROM twitch_overlay_sounds WHERE channel_id=? AND id=?",
                                      [(cid, clip) for clip in replaced])
        self.notify(cid, widget)

    def rotate(self, cid, widget, token_hash, token):
        with self.conn:
            self.conn.execute("""
                UPDATE twitch_overlay_widgets SET token_hash=?, token=?, revision=revision+1 WHERE channel_id=? AND widget=?
                """, (token_hash, token, cid, widget))
        self.notify(cid, widget)

    def notify(self, cid, widget):
        for waiter in self.waiters.get((cid, widget), ()):
            waiter.set()

    def notify_badges(self, channels):
        with self.conn:
            self.conn.executemany("""
                UPDATE twitch_overlay_widgets SET revision=revision+1 WHERE channel_id=? AND widget='chat' AND enabled=1
                """, [(cid,) for cid in channels])
        for cid in channels:
            self.notify(cid, "chat")

    def append(self, cid, stream, kind, reference, actor, created, payload, widgets):
        # Keep each stream bounded individually, so a busy chat cannot evict alerts.
        cap = {"chat": 250, "activity": 120, "reward": 120, "test": 15}[stream]
        with self.conn:
            if stream != "test" and not self.conn.execute("""
                INSERT OR IGNORE INTO twitch_overlay_receipts VALUES (?,?,?,?)
                """, (cid, stream, reference, time.time() + 720)).rowcount:
                return False
            if stream == "activity" and kind in {"sub", "resub"} and actor:
                other = "sub" if kind == "resub" else "resub"
                if self.conn.execute("""
                    SELECT 1 FROM twitch_overlay_events WHERE channel_id=? AND stream='activity' AND actor=? AND kind=?
                    AND created BETWEEN ? AND ? LIMIT 1
                    """, (cid, actor, other, created - 15, created + 15)).fetchone():
                    return False
            inserted = self.conn.execute("""
                INSERT OR IGNORE INTO twitch_overlay_events (channel_id,stream,kind,reference,actor,created,payload)
                VALUES (?,?,?,?,?,?,?)
                """, (cid, stream, kind, reference, actor, created, json.dumps(payload))).rowcount
            if not inserted:
                return False
            self.conn.execute("""
                DELETE FROM twitch_overlay_events WHERE channel_id=? AND stream=? AND seq <= COALESCE((
                    SELECT seq FROM twitch_overlay_events WHERE channel_id=? AND stream=?
                    ORDER BY seq DESC LIMIT 1 OFFSET ?
                ), 0)
                """, (cid, stream, cid, stream, cap))
            for widget in widgets:
                self.conn.execute("""
                    UPDATE twitch_overlay_widgets SET revision=revision+1 WHERE channel_id=? AND widget=? AND enabled=1
                    """, (cid, widget))
        for widget in widgets:
            self.notify(cid, widget)
        return True

    def ingest(self, cid, event_type, event, message_id, created, bot_id, prefix):
        if event_type == REWARD_EVENT:
            row = self.widget(cid, "alerts")
            if not row or not row["enabled"] or created < row["enabled_since"]:
                return
            payload = reward_payload(event)
            if payload and self.settings("alerts", row)["rewards"].get(payload["reward_id"], {}).get("enabled"):
                self.append(cid, "reward", "reward", event["id"], "", created, payload, ("alerts",))
            return
        widgets = {
            row["widget"] for row in self.enabled_widgets(cid)
            if event_type in event_types(row["widget"], self.settings(row["widget"], row))
            and created >= row["enabled_since"]
        }
        if not widgets:
            return
        if event_type in ALERT_TYPES:
            kind = ALERT_TYPES[event_type]
            payload = alert_payload(kind, event)
            if payload:
                actor = event.get("user_id")
                self.append(cid, "activity", kind, message_id, actor if isinstance(actor, str) else "", created, payload, widgets)
            return
        kind = CHAT_EVENTS[event_type]
        if kind == "message":
            if event.get("source_broadcaster_user_id") not in (None, "", cid):
                return
            payload = chat_payload(event, bot_id, prefix)
            if payload:
                self.append(cid, "chat", kind, event["message_id"], event["chatter_user_id"], created, payload, widgets)
            return
        target = event.get("message_id" if kind == "delete" else "target_user_id")
        if kind != "clear" and (not isinstance(target, str) or not target or len(target) > 150):
            raise ValueError("target")
        self.append(cid, "chat", kind, "moderation:" + message_id, "", created, {"target": target}, widgets)

    @staticmethod
    def event(row):
        return {**json.loads(row["payload"]), "id": row["seq"], "created": row["created"]}

    def chat(self, cid, cfg, now):
        rows = self.conn.execute("""
            SELECT * FROM twitch_overlay_events WHERE channel_id=? AND stream='chat' AND created>=? ORDER BY seq
            """, (cid, now - CHAT_TTL)).fetchall()
        deleted, user_clears, clear_at = set(), {}, 0
        for row in rows:
            if row["kind"] == "delete":
                deleted.add(json.loads(row["payload"])["target"])
            elif row["kind"] == "clear_user":
                user = json.loads(row["payload"])["target"]
                user_clears[user] = max(user_clears.get(user, 0), row["created"])
            elif row["kind"] == "clear":
                clear_at = max(clear_at, row["created"])
        messages = []
        for row in rows:
            if (row["kind"] != "message" or row["reference"] in deleted
                    or row["created"] <= max(clear_at, user_clears.get(row["actor"], 0))
                    or row["created"] <= now - cfg["duration"]):
                continue
            item = self.event(row)
            bot, command = item.pop("bot"), item.pop("command")
            if (cfg["hide_bots"] and bot) or (cfg["hide_commands"] and command):
                continue
            messages.append(item)
        messages = messages[-cfg["limit"]:]
        channel_badges = self.badges.get(cid, (0, {}))[1]
        global_badges = self.badges.get("", (0, {}))[1]
        for item in messages:
            badge_ids = item.pop("badge_ids", [])
            if cfg["show_badges"]:
                for badge_id in badge_ids:
                    key = tuple(badge_id)
                    badge = channel_badges.get(key) or global_badges.get(key)
                    if badge:
                        item.setdefault("badges", []).append(badge)
        return messages

    def snapshot(self, row, after, now):
        cid, widget = row["channel_id"], row["widget"]
        cfg = self.settings(widget, row)
        result = {"settings": cfg, "revision": row["revision"], "events": [], "cursor": 0, "server_time": now}
        if not row["enabled"]:
            return result
        if widget == "chat":
            result["events"] = self.chat(cid, cfg, now)
            return result
        if widget == "activity":
            rows = self.conn.execute("""
                SELECT * FROM twitch_overlay_events WHERE channel_id=? AND stream='activity' AND created>=? ORDER BY seq DESC
                """, (cid, now - ACTIVITY_TTL)).fetchall()
            result["events"] = [self.event(item) for item in rows if item["kind"] in cfg["types"]][:cfg["limit"]]
            return result
        rows = self.conn.execute("""
            SELECT * FROM twitch_overlay_events WHERE channel_id=? AND stream IN ('activity','reward','test') AND created>=?
            ORDER BY seq DESC
            """, (cid, max(now - ALERT_TTL, row["enabled_since"]))).fetchall()
        result["cursor"] = rows[0]["seq"] if rows else 0
        if after is not None:
            result["cursor"] = max(result["cursor"], after)
            # No extra limit: append() already bounds the streams, and the source shows alerts one by one.
            items = []
            for item in rows:
                if item["seq"] <= after:
                    break
                event = self.event(item)
                if item["kind"] == "reward":
                    design = cfg["rewards"].get(event["reward_id"], {})
                else:
                    design = cfg["events"][item["kind"]]
                if design.get("enabled") or (item["stream"] == "test" and design):
                    items.append(event)
            result["events"] = list(reversed(items))
        return result

    def cleanup(self):
        now = time.time()
        with self.conn:
            self.conn.executemany("DELETE FROM twitch_overlay_events WHERE stream=? AND created<?", [
                ("chat", now - CHAT_TTL), ("activity", now - ACTIVITY_TTL), ("test", now - ALERT_TTL), ("reward", now - ALERT_TTL),
            ])
            self.conn.execute("DELETE FROM twitch_overlay_receipts WHERE expires<?", (now,))
            self.conn.execute("""
                DELETE FROM twitch_overlay_sounds AS sound WHERE sound.created < ? AND NOT EXISTS (
                    SELECT 1 FROM twitch_overlay_widgets AS widget,
                    json_each(widget.settings, '$.events') AS event
                    WHERE widget.channel_id=sound.channel_id AND widget.widget='alerts'
                      AND json_extract(event.value, '$.clip')=sound.id
                    UNION ALL
                    SELECT 1 FROM twitch_overlay_widgets AS widget,
                    json_each(widget.settings, '$.rewards') AS reward
                    WHERE widget.channel_id=sound.channel_id AND widget.widget='alerts'
                      AND json_extract(reward.value, '$.clip')=sound.id
                )
                """, (now - 3600,))
