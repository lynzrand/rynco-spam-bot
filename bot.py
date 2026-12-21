"""Telegram spam moderation. Run one process per database and bot token."""

import fcntl
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
import unicodedata
from collections import deque
from pathlib import Path

from api import APIError, Classifier, Telegram, classifier_fallbacks
from media import Media

LOG = logging.getLogger("spam-bot")
UPDATES = [
    "message",
    "edited_message",
    "chat_member",
    "callback_query",
    "message_reaction",
]
ADMINS = {"creator", "administrator"}
# In-scope advertising: gambling, adult, and account trading (Rynco, 2026-11-13:
# 「卖号还是封吧」 — account/social/game/AI account sales are banned again, after a
# day of the narrower gambling+adult-only scope), plus the illegal-goods family
# (Rynco, 2026-11-29, asked for a catch-all for content no country legalises, then
# locked it to an enumeration: 「不带报价只要有宣传这些非法服务就算」 — promoting an
# enumerated illegal service is enough, no price or contact handle required).
#
# The family is a CLOSED enumeration on purpose. "Anything illegal in some country"
# is not a category the model may invent: an open-ended one turns into a
# false-positive machine (VPN/翻墙 ads, politics, copyright, scalping, drugs
# *discussion*) and the model's inference is exactly what produced the first twelve
# false bans. A category outside this set can never ban; unknown categories are
# capped at a member vote by the gate below.
ILLEGAL_CATEGORIES = {"doxx", "payments", "forged", "drugs", "leak"}
# Short-drama channel promotion joined the scope on 2026-12-16 (Rynco: 「头像和名字和简介
# 有短剧推广嫌疑就算，如果很确定是推广号就直接干死」). It needs its own category: a
# drama channel is neither gambling, adult, an account trade nor an illegal service.
SCOPE_CATEGORIES = {"gambling", "adult", "account", "drama"} | ILLEGAL_CATEGORIES
KNOWN_CATEGORIES = SCOPE_CATEGORIES | {"other"}
# How long a ban/review notice accepts "not spam"; the notice expires with it.
UNDO_WINDOW = 3 * 3600
# Distinct current members needed to decide a case. A manual /report counts its
# reporter as the first endorsement (Rynco, 2026-11-16: 三个人含举报者).
DECISIVE_VOTES = 3
# Public command menu, published on every start (setMyCommands). Only /report is a
# command; the moderation buttons are inline callbacks, not commands.
COMMANDS = [
    {
        "command": "report",
        "description": "回复一条消息举报垃圾广告（需 3 人附议）",
    },
]
# Only messages sent in the last ten minutes are deleted on a ban (Rynco, 2026-09-22):
# scraping an occasional false positive's whole posting history out of the group is far
# worse than leaving an old ad line behind. Message deletions are irreversible.
DELETE_WINDOW = 10 * 60
# Profile signals a ban may be corroborated with. Each class counts once, however many
# of its markers match, and a profile-carried ban needs the profile itself to show an
# advertisement — the model's words are never the gate (2026-09-22, case 9: the display
# name "Plus 猫猫 $270" with an ordinary message was banned on an inference from the price
# alone). Rynco's rule: spam in the sender's own message — text, caption, entities,
# attached media — bans at once; otherwise the profile text must prove an ad shape
# (see profile_ban). Both paths require an in-scope category.
FUNNEL_MARKERS = (
    "看我简介",
    "看简介",
    "见简介",
    "看我头像",
    "看头像",
    "看资料",
    "看我主页",
    "简介有",
    "简介里",
    "主页有",
    "link in bio",
    "check bio",
    "check my bio",
    "see my bio",
    "bio link",
    "see profile",
)
CONTACT_MARKERS = (
    "加v",
    "加薇",
    "加微",
    "私聊",
    "私信",
    "联系我",
    "扫码",
    "二维码",
    "pm me",
    "dm me",
    "dm for",
    "contact me",
    "msg me",
)
OFFER_MARKERS = (
    "代充",
    "代购",
    "接单",
    "接码",
    "报价",
    "出售",
    "出号",
    "出账号",
    "卖号",
    "低价出",
    "包赔",
    "带单",
    "稳赚",
    "返利",
    "刷单",
    "充值",
    "上分",
    "约炮",
    "上门服务",
    "裸聊",
    "福利群",
    "会员价",
    "for sale",
    "paid service",
    "order now",
)

TARGET_MARKERS = (
    "博彩",
    "菠菜",
    "赌场",
    "下注",
    "彩票",
    "彩金",
    "首存",
    "返水",
    "洗码",
    "真人荷官",
    "百家乐",
    "牛牛",
    "时时彩",
    "六合彩",
    "特码",
    "计划群",
    "带计划",
    "包赢",
    "包赔",
    "稳赚",
    "必中",
    "上岸",
    "回本",
    "棋牌",
    "皇冠",
    "新葡京",
    "威尼斯人",
    "注册送",
    "约炮",
    "上门服务",
    "包夜",
    "学生妹",
    "楼凤",
    "全套",
    "裸聊",
    "福利群",
    "资源群",
    "看片",
    "黄网",
    "成人视频",
    "无码",
    "casino",
    "betting",
    "bk8",
    "1xbet",
    # Account trading (in scope since 2026-11-13). Compound forms only: a bare 账号 is
    # ordinary conversation and would make the factor class meaningless.
    "卖号",
    "出号",
    "收号",
    "出账号",
    "收账号",
    "账号出售",
    "出售账号",
    "账号交易",
    "账号回收",
    "号商",
    "接码",
    "account sale",
    "selling account",
    "buy account",
    # Illegal services (in scope since 2026-11-29). Compound forms only, same reason as
    # the account markers: a bare 大麻/跑分/户籍 is ordinary talk in a technical group
    # (benchmarks, hardware, household registration), so a single generic word must not
    # carry the factor class. These feed the "target" class only — a profile ban still
    # needs a second class, and the model must also name an enumerated category.
    # Personal-data lookup / doxxing.
    "开盒",
    "查档",
    "社工库",
    "人肉搜索",
    "人肉查询",
    "查户籍",
    "户籍查询",
    "身份证查询",
    "开房记录",
    "定位找人",
    "手机号定位",
    "doxx",
    "doxing",
    # Payment channels / money laundering.
    "四件套",
    "卡池",
    "跑分平台",
    "跑分兼职",
    "代收代付",
    "水房",
    "洗钱",
    "usdt兑换",
    "trc20兑换",
    # Forged documents.
    "假证",
    "办证",
    "代办证",
    "代开发票",
    "发票代开",
    "刻章",
    "假学历",
    "假身份证",
    "学历代办",
    # Drugs.
    "冰毒",
    "麻古",
    "摇头丸",
    "氯胺酮",
    "依托咪酯",
    "上头电子烟",
    "大麻烟",
    "可卡因",
    "神仙水",
    # Stolen data / credentials.
    "拖库",
    "撞库",
    "数据库出售",
    "出售数据库",
    "数据出售",
    "账号库",
)


COMMERCIAL_PATTERN = re.compile(
    r"[¥￥$€£]\s?\d"
    r"|\d+\s*(?:元|块|刀|米|円|원)"
    r"|\bplus\b|\bpro\b|\bvip\b|\bpremium\b"
    r"|旗舰|官方|客服|工作室|商城|专营|代练|加速器|会员"
)
CONTACT_PATTERN = re.compile(
    r"t\.me/|https?://|www\."
    r"|@[A-Za-z0-9_]{4,}"
    r"|\+?\d[\d\s\-()]{7,}\d"
    r"|扫码|二维码"
)


def profile_text(profile):
    return unicodedata.normalize(
        "NFKC", " ".join(str(v) for v in profile.values() if isinstance(v, str))
    ).lower()


# Manual mode (2026-11-16): a member replies to a message with /report and the group
# votes it out. The reporter's command is the first of three endorsements, so the
# classifier is not consulted at all — this is the members' judgment, not the model's.
REPORT_COMMAND = re.compile(
    r"^/report(?:@[A-Za-z0-9_]{3,})?(?:\s+(?P<note>.+))?$",
    re.IGNORECASE | re.DOTALL,
)


# A message whose entire content is a bot deep link carrying a referral payload
# ("t.me/SomeBot?start=458338") is an invite-farming ad with nothing to read: no text,
# no media, so the classifier can only answer clean/other and the ad never surfaces
# (2026-11-13: a stranger's only message was @Honey_FarmBot's referral link). The shape
# is decidable in code, so it opens a member vote and can never ban on its own.
REFERRAL_LINK = re.compile(
    r"(?:https?://)?(?:www\.)?t(?:elegram)?\.me/(?P<name>[A-Za-z][A-Za-z0-9_]{3,31})"
    r"(?:\?start=(?P<start>[A-Za-z0-9_-]{1,64}))?/?",
    re.IGNORECASE,
)


def referral_funnel(text):
    """True when the whole message is bot deep links, at least one with ?start=."""
    if not text:
        return False
    cleaned = "".join(
        ch
        for ch in text
        if unicodedata.category(ch) not in ("Cf", "Cs", "So", "Sk", "Mn")
    )
    tokens = cleaned.split()
    if not 1 <= len(tokens) <= 5:
        return False
    payload = False
    for token in tokens:
        link = REFERRAL_LINK.fullmatch(token)
        if not link:
            return False
        if link.group("start") and link.group("name").lower().endswith("bot"):
            payload = True
    return payload


# A private-channel invite in a profile (t.me/+code or t.me/joinchat/code). The code is
# case-sensitive, so it is scanned from the raw text, never from the normalised one.
INVITE_LINK = re.compile(
    r"(?:https?://)?(?:www\.)?t(?:elegram)?\.me/(?:\+|joinchat/)([A-Za-z0-9_-]{8,64})",
    re.IGNORECASE,
)
INVITE_PREVIEW_LIMIT = 2


# A private-contact invitation is itself the promotional element (Rynco's scope lock
# counts an invite alongside a handle, link, QR or price), so a profile that only says
# "write to me in private" is ad-shaped even when it names no product. It is one factor
# among several, never a verdict on its own.
INVITE_MARKERS = (
    "write to me",
    "message me",
    "text me",
    "in private",
    "in dm",
    "in dms",
    "私信我",
    "私聊我",
    "私我",
    "写信给我",
    "来私信",
)

# Short-drama channel promotion (Rynco, 2026-12-16: 「头像和名字和简介有短剧推广嫌疑就算，
# 如果很确定是推广号就直接干死」). The promo shape is the drama wording itself
# (短剧 / 剧荒 / 追剧) plus a way to reach the channel (电报搜 X, 追《…》, 免费看全集,
# a handle in the bio or the avatar). The wording is a class of its own, so a
# profile-carried drama verdict can ban with one other class and no message content.
DRAMA_MARKERS = (
    "短剧",
    "短劇",
    "剧荒",
    "劇荒",
    "追剧",
    "追劇",
    "看剧",
    "看劇",
    "爽剧",
    "热播剧",
)
DRAMA_FUNNEL_PATTERN = re.compile(
    r"电报搜|电报搜索|tg\s*搜|telegram\s*搜|搜\s*.{1,12}?追|追\s*[《〈「【]"
    r"|免费看|看全集|全集免费|全集在线|短剧频道"
)
# A profile that is an ad by itself (Rynco, 2026-12-16: a gambling-promo account whose
# display name is ordinary, avatar "KK8.to 注册即送1888U", bio "官网 kk8.to 领取豪华礼品，
# 你敢来我敢送"). The model still names the category by what the site/claim is; the
# code verifies the ad shape: a site address beside promo wording, or a claim/giveaway
# phrase only an advertisement uses. A bare domain or a generic word proves nothing.
SITE_PATTERN = re.compile(
    r"(?:https?://|www\.)\S+"
    r"|\b[a-z0-9][a-z0-9-]{1,30}\."
    r"(?:com|net|org|to|vip|cc|top|xyz|app|io|co|me|site|online|club|live|fun|win)\b",
    re.IGNORECASE,
)
PROMO_PATTERN = re.compile(
    r"领取.{0,6}(?:礼品|豪礼|奖励|福利|红包|彩金)"
    r"|豪华礼品|豪礼|领豪礼|注册即送|注册送|即送\s*\d|首存|彩金|返水|返利"
    r"|免费领|免费送|抽奖|送\s*\d+\s*(?:[uU]|元|块)"
)

def profile_factors(profile):
    """Independent profile signals a ban may be corroborated with."""
    text = profile_text(profile)
    factors = set()
    if any(marker in text for marker in FUNNEL_MARKERS):
        factors.add("funnel")
    if any(marker in text for marker in OFFER_MARKERS):
        factors.add("offer")
    if any(marker in text for marker in CONTACT_MARKERS) or CONTACT_PATTERN.search(text):
        factors.add("contact")
    if any(marker in text for marker in TARGET_MARKERS):
        factors.add("target")
    if any(marker in text for marker in INVITE_MARKERS):
        factors.add("invite")
    if COMMERCIAL_PATTERN.search(text):
        factors.add("commercial")
    if any(marker in text for marker in DRAMA_MARKERS):
        factors.add("drama")
    if DRAMA_FUNNEL_PATTERN.search(text):
        factors.add("funnel")
    if SITE_PATTERN.search(text):
        factors.add("site")
    if PROMO_PATTERN.search(text):
        factors.add("promo")
    return factors


def profile_signals(evidence, avatar_text=""):
    """The profile text the factor gate checks, invite previews and avatar included.

    An invite link in the bio is opaque to the text gate; the public channel
    preview fetched for the classifier is the very promotion the profile points
    at, so its title/description counts as profile wording too (2026-12-20: the
    "Eva | Exclusive Sanctuary" adult-funnel profiles carried only an invite
    link, and the preview's "VIP Access" plus a site address proves the ad
    shape).

    ``avatar_text`` is the literal text the model read off the sender's profile
    photo and reported with confidence "high" (Rynco, 2026-12-21: 「如果模型对
    头像已经很确定，那么也可以直接封」). It enters the same deterministic gate as
    bio text — the model only supplies the words, the code still decides — and
    an empty string leaves the gate exactly as it was.
    """
    signals = dict(evidence["profile"])
    previews = evidence.get("invite_previews")
    if previews:
        signals["invite_preview"] = " ".join(
            f"{item.get('title', '')} {item.get('description', '')}"
            for item in previews
        )
    if avatar_text:
        signals["avatar_text"] = avatar_text
    return signals


def avatar_evidence(result):
    """The avatar text the model quoted, only when it reported high confidence."""
    if str(result.get("avatar_confidence") or "").lower() != "high":
        return ""
    text = result.get("avatar_text")
    return text if isinstance(text, str) else ""


def profile_ban(factors):
    """Profile text that proves an advertisement, given the model named the category.

    The baseline (2026-09-22) is in-scope wording plus a second class. Added
    2026-12-16: short-drama wording is in-scope wording of its own (with a second
    class), and a claim/giveaway phrase only an ad uses (「领取豪华礼品」) or a site
    address beside promo wording proves the ad without a keyword in scope.
    """
    if "target" in factors and len(factors) >= 2:
        return True
    if "drama" in factors and len(factors) >= 2:
        return True
    if "promo" in factors:
        return True
    return "site" in factors and bool(
        factors & {"commercial", "offer", "contact", "funnel", "promo"}
    )


def database(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value INTEGER);
        INSERT OR IGNORE INTO settings VALUES ('offset', 0);
        CREATE TABLE IF NOT EXISTS inbox (
            id INTEGER PRIMARY KEY, payload TEXT NOT NULL, retry_at REAL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS subjects (
            chat INTEGER, identity TEXT, exempt INTEGER DEFAULT 0,
            PRIMARY KEY (chat, identity)
        );
        CREATE TABLE IF NOT EXISTS observations (
            id INTEGER PRIMARY KEY, chat INTEGER, identity TEXT, event TEXT,
            message INTEGER, sent REAL, checked TEXT, counted INTEGER NOT NULL DEFAULT 0,
            UNIQUE(chat, identity, event)
        );
        CREATE INDEX IF NOT EXISTS subject_observations
            ON observations(chat, identity, message);
        CREATE TABLE IF NOT EXISTS cases (
            id INTEGER PRIMARY KEY, chat INTEGER, identity TEXT, reason TEXT,
            display_name TEXT, source_message INTEGER,
            manual INTEGER NOT NULL DEFAULT 0,
            phase TEXT, review_message INTEGER, ban_message INTEGER,
            expires REAL, deleted INTEGER DEFAULT 0, retry_at REAL DEFAULT 0,
            dirty INTEGER DEFAULT 1, review_expires REAL
        );
        CREATE INDEX IF NOT EXISTS subject_cases ON cases(chat, identity, phase);
        CREATE TABLE IF NOT EXISTS votes (
            case_id INTEGER, voter INTEGER, choice TEXT,
            PRIMARY KEY(case_id, voter)
        );
        CREATE TABLE IF NOT EXISTS decisions (
            id INTEGER PRIMARY KEY, chat INTEGER, identity TEXT, event TEXT,
            created REAL, verdict TEXT, downgrade TEXT, category TEXT, basis TEXT,
            model TEXT, reason TEXT, snapshot TEXT
        );
        CREATE INDEX IF NOT EXISTS decision_identity
            ON decisions(chat, identity, created);
    """)
    # Preserve the existing message budget when upgrading the deployed database.
    if "counted" not in {
        row[1] for row in db.execute("PRAGMA table_info(observations)")
    }:
        with db:
            db.execute(
                "ALTER TABLE observations ADD COLUMN counted INTEGER NOT NULL DEFAULT 0"
            )
            db.execute("UPDATE observations SET counted=1 WHERE event!='join'")
    if "manual" not in {row[1] for row in db.execute("PRAGMA table_info(cases)")}:
        with db:
            db.execute(
                "ALTER TABLE cases ADD COLUMN manual INTEGER NOT NULL DEFAULT 0"
            )
    if "review_expires" not in {
        row[1] for row in db.execute("PRAGMA table_info(cases)")
    }:
        with db:
            db.execute("ALTER TABLE cases ADD COLUMN review_expires REAL")
    return db


def identity(message):
    """sender_chat takes precedence over Telegram's fake fallback sender user."""
    if message.get("is_automatic_forward"):
        return None
    sender = message.get("sender_chat")
    if sender:
        if sender["id"] == message["chat"]["id"]:
            return None  # Anonymous administrators represent the group itself.
        return "chat:" + str(sender["id"]), sender
    sender = message.get("from")
    if sender and not sender.get("is_bot"):
        return "user:" + str(sender["id"]), sender
    return None


def is_member(member):
    return member["status"] in ADMINS | {"member"} or (
        member["status"] == "restricted" and member.get("is_member", False)
    )


def is_moderator(member):
    """The same people who may undo: a creator, or an admin who can restrict."""
    return member["status"] == "creator" or (
        member["status"] == "administrator"
        and bool(member.get("can_restrict_members"))
    )


# Context window handed to the classifier (Rynco, 2026-11-15): a verdict on one message
# is easier with a short stretch of what was being said around it — whether the sender's
# own words are addressed to the group or dropped cold into it. Bounded twice, by count
# and by age, and kept in memory only: the transcript is never written to disk.
CONTEXT_MESSAGES = 30
CONTEXT_SPAN = 3600
CONTEXT_TEXT_CHARS = 160


class Bot:
    def __init__(self, db, telegram, classifier, chats, first_messages=10):
        self.db, self.tg, self.classifier = db, telegram, classifier
        self.chats, self.first_messages = set(chats), first_messages
        self.media = Media(telegram)
        self.recent = {}  # chat -> deque of {date, identity, name, kind, text}
        self.invite_cache = {}  # invite code -> preview dict or None (process lifetime)

    def member(self, chat, user):
        return self.tg.call("getChatMember", chat_id=chat, user_id=user)

    def own_notice(self, chat, message):
        """The bot's notice messages are moderation UI, not member content."""
        return (
            self.db.execute(
                "SELECT 1 FROM cases WHERE chat=? AND (review_message=? OR ban_message=?) LIMIT 1",
                (chat, message, message),
            ).fetchone()
            is not None
        )

    def evidence(self, chat, subject, sender, message):
        kind, target = subject.split(":")
        profile = {
            k: sender[k]
            for k in ("first_name", "last_name", "title", "username")
            if k in sender
        }
        profile.update(description=None, photo_status="unknown")
        images = []
        missing_media = []
        media_evidence = []
        try:
            info = self.tg.call("getChat", chat_id=int(target))
            profile["description"] = info.get("bio", info.get("description"))
        except APIError:
            info = {}  # User bios are not generally available to a group bot.
        try:
            if kind == "user":
                photos = self.tg.call(
                    "getUserProfilePhotos", user_id=int(target), limit=1
                )
                file_id = (
                    photos["photos"][0][-1]["file_id"] if photos["photos"] else None
                )
            else:
                file_id = info.get("photo", {}).get("big_file_id")
            if file_id:
                profile["photo_status"] = "visible"
                images.append(("Sender profile photo", self.tg.image(file_id)))
            elif kind == "user" or info:
                profile["photo_status"] = "no_visible_photo"
        except APIError as exc:
            if profile["photo_status"] == "visible":
                missing_media.append("profile image unavailable")
                LOG.warning("Profile image could not be inspected: %s", exc)

        if message:
            photo = message.get("photo")
            file_id = photo[-1]["file_id"] if photo else None
            if file_id:
                try:
                    images.append(("Message image", self.tg.image(file_id)))
                except APIError as exc:
                    missing_media.append("message image unavailable")
                    LOG.warning("Message photo could not be inspected: %s", exc)
            for media in (
                "document",
                "sticker",
                "video",
                "animation",
                "video_note",
                "voice",
                "audio",
            ):
                if media in message:
                    item = message[media]
                    try:
                        inspected = self.media.inspect(media, item)
                        images.extend(inspected.images)
                        media_evidence.append(
                            {
                                "kind": media,
                                "text": inspected.text,
                                "notes": inspected.notes,
                                "filename": item.get("file_name"),
                                "emoji": item.get("emoji"),
                            }
                        )
                    except APIError as exc:
                        missing_media.append(f"{media}: {exc}")
                        LOG.warning("%s could not be inspected: %s", media, exc)
        fields = (
            "text",
            "caption",
            "entities",
            "caption_entities",
            "contact",
            "poll",
            "quote",
        )
        evidence = {
            "profile": profile,
            "event": "message" if message else "join",
            "message": (
                {k: message[k] for k in fields if k in message} if message else {}
            ),
            "recent_conversation": self.transcript(chat),
            "missing_media": missing_media,
            "media": media_evidence,
        }
        if message and message.get("reply_to_message"):
            reply = message["reply_to_message"]
            evidence["reply_context"] = {
                k: reply[k] for k in ("text", "caption") if k in reply
            }
        previews = self.invite_previews(profile)
        if previews:
            evidence["invite_previews"] = previews
        return evidence, images

    def invite_previews(self, profile):
        """Public t.me preview of invite links found in the profile text.

        A profile that points at a private channel says nothing readable on its own;
        the t.me preview is the only view of what that channel is. Cached per code so
        the first ten messages cost one lookup, not ten.
        """
        raw = unicodedata.normalize(
            "NFKC", " ".join(str(v) for v in profile.values() if isinstance(v, str))
        )
        previews = []
        seen = set()
        for match in INVITE_LINK.finditer(raw):
            code = match.group(1)
            if code in seen:
                continue
            seen.add(code)
            if len(seen) > INVITE_PREVIEW_LIMIT:
                break
            if code not in self.invite_cache:
                self.invite_cache[code] = self.tg.preview_invite(code)
            if self.invite_cache[code]:
                previews.append(self.invite_cache[code])
        return previews

    def trusted(self, chat, subject):
        exempt = self.db.execute(
            "SELECT exempt FROM subjects WHERE chat=? AND identity=?", (chat, subject)
        ).fetchone()
        if exempt and exempt[0]:
            return True
        checked = self.db.execute(
            "SELECT count(*) FROM observations WHERE chat=? AND identity=? AND counted=1 AND checked IS NOT NULL",
            (chat, subject),
        ).fetchone()[0]
        pending = self.db.execute(
            "SELECT 1 FROM cases WHERE chat=? AND identity=? AND phase IN ('review','ban','banned','restore') LIMIT 1",
            (chat, subject),
        ).fetchone()
        return checked >= self.first_messages and not pending

    def record(self, chat, subject, sender, message=None, kind="message"):
        """Append this group's live traffic to the in-memory context window."""
        name = " ".join(
            str(sender.get(k) or "") for k in ("first_name", "last_name")
        ).strip() or str(sender.get("title") or sender.get("username") or "member")
        text = ""
        if message:
            text = " ".join(
                str(message.get("text") or message.get("caption") or "").split()
            )
            for marker in (
                "photo",
                "sticker",
                "video",
                "animation",
                "voice",
                "audio",
                "document",
            ):
                if marker in message:
                    kind = marker
                    break
        self.recent.setdefault(chat, deque(maxlen=CONTEXT_MESSAGES)).append(
            {
                "date": message["date"] if message else time.time(),
                "identity": subject,
                "name": " ".join(name.split())[:40],
                "kind": kind,
                "text": text[:CONTEXT_TEXT_CHARS],
            }
        )

    def transcript(self, chat):
        """The bounded window handed to the classifier, oldest first."""
        now = time.time()
        return [
            {
                "time": time.strftime("%H:%M", time.localtime(entry["date"])),
                "from": f"{entry['name']} <{entry['identity']}>",
                "kind": entry["kind"],
                "text": entry["text"],
            }
            for entry in self.recent.get(chat, ())
            if now - entry["date"] <= CONTEXT_SPAN
        ]

    def observe(
        self, chat, subject, sender, event, message=None, *, edited=False, reaction=None
    ):
        kind, target = subject.split(":")
        if sender.get("is_bot"):
            return
        if kind == "user" and self.member(chat, int(target))["status"] in ADMINS:
            return
        if reaction and self.trusted(chat, subject):
            return
        counted = bool(message and event != "join" and not edited)
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO subjects(chat,identity) VALUES (?,?)",
                (chat, subject),
            )
            self.db.execute(
                "INSERT OR IGNORE INTO observations(chat,identity,event,message,sent,counted) VALUES (?,?,?,?,?,?)",
                (
                    chat,
                    subject,
                    event,
                    message["message_id"] if message else None,
                    message["date"] if message else time.time(),
                    counted,
                ),
            )
            if event == "join" and message:
                self.db.execute(
                    "UPDATE observations SET message=?,sent=? WHERE chat=? AND identity=? AND event='join'",
                    (message["message_id"], message["date"], chat, subject),
                )
        if self.db.execute(
            "SELECT exempt FROM subjects WHERE chat=? AND identity=?", (chat, subject)
        ).fetchone()[0]:
            return
        case = self.db.execute(
            "SELECT * FROM cases WHERE chat=? AND identity=? AND phase IN ('ban','banned','restore') ORDER BY id DESC LIMIT 1",
            (chat, subject),
        ).fetchone()
        if case:
            if message and case["phase"] != "restore":
                self.delete(chat, message["message_id"])
            return
        observation = self.db.execute(
            "SELECT * FROM observations WHERE chat=? AND identity=? AND event=?",
            (chat, subject, event),
        ).fetchone()
        # Edits of even unseen old messages are checked only inside the initial
        # observation window. They never consume an original-message slot.
        if (
            edited
            and self.db.execute(
                "SELECT count(*) FROM observations WHERE chat=? AND identity=? AND counted=1",
                (chat, subject),
            ).fetchone()[0]
            >= self.first_messages
        ):
            return
        if counted:
            ordinal = self.db.execute(
                "SELECT count(*) FROM observations WHERE chat=? AND identity=? AND counted=1 AND id<=?",
                (chat, subject, observation["id"]),
            ).fetchone()[0]
            if ordinal > self.first_messages:
                return
        digest = hashlib.sha256(
            json.dumps(
                reaction or (message if event != "join" else sender), sort_keys=True
            ).encode()
        ).hexdigest()
        if observation["checked"] == digest:
            return
        missing_media = []
        downgrade = None
        basis = None
        avatar_text = ""
        category = ""
        evidence = None
        try:
            evidence, images = self.evidence(
                chat, subject, sender, message if event != "join" else None
            )
            missing_media = evidence["missing_media"]
            if reaction:
                evidence["event"] = "reaction"
                evidence["reaction"] = reaction["new_reaction"]
                evidence["context"] = (
                    "Check the reacting identity, not the author of the reacted-to message."
                )
            elif edited:
                evidence["event"] = "edited_message"
            result = self.classifier.classify(evidence, images)
            avatar_text = avatar_evidence(result)
            basis = result.get("basis")
            category = str(result.get("category") or "").strip().lower()
            # Code-level guardrails: the model cannot authorize a ban on its own. Spam in
            # the sender's own message bans at once; a profile-carried verdict needs two
            # independent profile signals, including in-scope wording. Both
            # paths require an in-scope category; other advertising passes silently.
            if reaction is not None or event == "join":
                basis = "profile"  # no message content to carry a verdict
            if (
                result["verdict"] == "spam"
                and basis not in ("message", "profile")
                and profile_ban(profile_factors(profile_signals(evidence, avatar_text)))
            ):
                # The model omitted or mistyped basis. When the profile itself passes
                # the deterministic profile gate the same evidence would be authorised
                # with basis=profile, so recover the marker instead of letting a
                # missing field turn a ban into a vote (case 28: a drama-promo profile
                # voted, expired, and the same account had to be caught again a day
                # later on its next message).
                basis = "profile"
                downgrade = "basis=profile-inferred"
            factors = (
                profile_factors(profile_signals(evidence, avatar_text))
                if basis == "profile"
                else set()
            )
            if referral_funnel(evidence["message"].get("text")):
                # Deterministic shape rule, checked before the scope gate: a bare
                # referral deep link has no category to judge, so the model's
                # clean/other cannot bury it. Members vote; nothing is banned here.
                downgrade = "referral-funnel"
                result = {
                    "verdict": "suspicious",
                    "reason": (
                        "The whole message is a bot referral link and nothing else "
                        "(invite farming). Members decide. " + result["reason"]
                    )[:300],
                }
            elif (
                (reaction is not None or event == "join")
                and not factors
                and result["verdict"] != "clean"
            ):
                downgrade = "profile-factors=0"
                result = {
                    "verdict": "clean",
                    "reason": (
                        "No message content and no profile signal: not enough evidence "
                        "for a vote. " + result["reason"]
                    )[:300],
                }
            elif category in KNOWN_CATEGORIES and category not in SCOPE_CATEGORIES:
                downgrade = "category=other"
                result = {
                    "verdict": "clean",
                    "reason": (
                        "Out of scope: only gambling, adult, account-trading and "
                        "the enumerated illegal-service advertising (data lookup, "
                        "payment channels, forged documents, drugs, stolen data) "
                        "is acted on. "
                        + result["reason"]
                    )[:300],
                }
            elif category not in KNOWN_CATEGORIES and result["verdict"] != "clean":
                downgrade = "category=missing"
                result = {
                    "verdict": "suspicious",
                    "reason": (
                        "Unrecognised category; a member vote at most. " + result["reason"]
                    )[:300],
                }
            elif result["verdict"] == "spam" and not (
                basis == "message"
                or (basis == "profile" and profile_ban(factors))
            ):
                downgrade = (
                    "profile-factors=%d" % len(factors)
                    if basis == "profile"
                    else f"basis={basis or 'missing'}"
                )
                result = {
                    "verdict": "suspicious",
                    "reason": (
                        "An automatic ban needs solicitation in the sender's own "
                        "message, or a profile that itself advertises something "
                        "(in-scope wording, a short-drama promo, or a site/claim "
                        "ad); this evidence only flags a vote. " + result["reason"]
                    )[:300],
                }
            # An inspection gap is not evidence: content nobody could fetch or decode
            # must not open a review either.
            elif result["verdict"] == "suspicious" and missing_media:
                downgrade = "uninspectable"
                result = {
                    "verdict": "clean",
                    "reason": (
                        "Inspection gap treated as neutral, no visible indicator: "
                        + result["reason"]
                    )[:300],
                }
        except APIError as exc:
            # A transient provider failure is not evidence either: pass rather than
            # open a review the members cannot act on, and leave the reason in the log.
            LOG.warning("Classification unavailable, passing as clean: %s", exc)
            downgrade = "unavailable"
            result = {"verdict": "clean", "reason": "Classification unavailable."}
        with self.db:
            active = self.db.execute(
                "SELECT id FROM cases WHERE chat=? AND identity=? AND phase='review'",
                (chat, subject),
            ).fetchone()
            case_id = active[0] if active else None
            if result["verdict"] != "clean":
                phase = "ban" if result["verdict"] == "spam" else "review"
                if active and phase == "ban":
                    # Review votes must not count toward undoing new spam evidence.
                    self.db.execute("DELETE FROM votes WHERE case_id=?", (active[0],))
                    self.db.execute(
                        "UPDATE cases SET phase='ban',reason=?,dirty=1 WHERE id=?",
                        (result["reason"], active[0]),
                    )
                elif not active:
                    name = sender.get("title") or " ".join(
                        sender.get(k, "") for k in ("first_name", "last_name")
                    )
                    case_id = self.db.execute(
                        "INSERT INTO cases(chat,identity,reason,phase,display_name,source_message) VALUES (?,?,?,?,?,?)",
                        (
                            chat,
                            subject,
                            result["reason"],
                            phase,
                            " ".join(name.split())[:80],
                            (
                                message["message_id"]
                                if message
                                else reaction["message_id"] if reaction else None
                            ),
                        ),
                    ).lastrowid
            self.db.execute(
                "UPDATE observations SET checked=? WHERE id=?",
                (digest, observation["id"]),
            )
            snapshot = None
            if evidence is not None:
                snapshot = json.dumps(
                    {
                        "event": evidence["event"],
                        "profile": {
                            k: (v[:400] if isinstance(v, str) else v)
                            for k, v in evidence["profile"].items()
                        },
                        "message": {
                            k: (v[:800] if isinstance(v, str) else v)
                            for k, v in (evidence.get("message") or {}).items()
                            if k not in ("entities", "caption_entities")
                        },
                        "media": [
                            {
                                k: (v[:400] if isinstance(v, str) else v)
                                for k, v in item.items()
                            }
                            for item in (evidence.get("media") or [])[:3]
                        ],
                        "missing_media": evidence.get("missing_media"),
                        "invite_previews": evidence.get("invite_previews"),
                        "reply_context": evidence.get("reply_context"),
                        "avatar": {
                            "text": avatar_text or None,
                            "confidence": result.get("avatar_confidence"),
                        },
                    },
                    ensure_ascii=False,
                )
            self.db.execute(
                "INSERT INTO decisions(chat,identity,event,created,verdict,downgrade,category,basis,model,reason,snapshot) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    chat,
                    subject,
                    event,
                    time.time(),
                    result["verdict"],
                    downgrade,
                    category or None,
                    basis or None,
                    getattr(self.classifier, "served_by", None),
                    " ".join(result["reason"].split()),
                    snapshot,
                ),
            )
        # One line per classification: the group-visible reason a case exists or not.
        LOG.info(
            "Decision case=%s chat=%s identity=%s event=%s verdict=%s%s basis=%s category=%s media=%s avatar=%s model=%s reason=%s",
            case_id or "-",
            chat,
            subject,
            event,
            result["verdict"],
            f" ({downgrade})" if downgrade else "",
            basis or "-",
            category or "-",
            ",".join(missing_media) or "-",
            avatar_text or "-",
            getattr(self.classifier, "served_by", None) or "-",
            " ".join(result["reason"].split()),
        )

    def update(self, update):
        if "callback_query" in update:
            self.vote(update["callback_query"])
            return
        reaction = update.get("message_reaction")
        if reaction:
            chat = reaction["chat"]["id"]
            if chat not in self.chats or not any(
                item not in reaction["old_reaction"]
                for item in reaction["new_reaction"]
            ):
                return
            if self.own_notice(chat, reaction["message_id"]):
                return  # Reactions to moderation UI are not member content.
            actor = identity(
                {
                    "chat": reaction["chat"],
                    "sender_chat": reaction.get("actor_chat"),
                    "from": reaction.get("user"),
                }
            )
            if actor:
                self.observe(
                    chat,
                    *actor,
                    f"reaction:{reaction['message_id']}:{update['update_id']}",
                    reaction=reaction,
                )
            return
        member = update.get("chat_member")
        if member:
            chat = member["chat"]["id"]
            if (
                chat in self.chats
                and not is_member(member["old_chat_member"])
                and is_member(member["new_chat_member"])
            ):
                sender = member["new_chat_member"]["user"]
                # Both chat_member and new_chat_members may describe the same join.
                self.record(chat, "user:" + str(sender["id"]), sender, kind="join")
                self.observe(chat, "user:" + str(sender["id"]), sender, "join")
            return
        message = update.get("message", update.get("edited_message"))
        if not message or message["chat"]["id"] not in self.chats:
            return
        chat = message["chat"]["id"]
        if message.get("new_chat_members"):
            for sender in message["new_chat_members"]:
                self.record(
                    chat, "user:" + str(sender["id"]), sender, message, kind="join"
                )
                self.observe(chat, "user:" + str(sender["id"]), sender, "join", message)
            return  # The inviter is not the subject of a join service message.
        if message.get("left_chat_member") or not message.get("message_id"):
            return
        command = (
            REPORT_COMMAND.match(message.get("text") or "")
            if "message" in update
            else None
        )
        if command:
            self.report(chat, message, (command.group("note") or "").strip())
            return
        subject = identity(message)
        if subject:
            edited = "edited_message" in update
            if not edited:
                self.record(chat, subject[0], subject[1], message)
            self.observe(
                chat,
                *subject,
                (
                    f"edit:{message['message_id']}"
                    if edited
                    else str(message["message_id"])
                ),
                message,
                edited=edited,
            )

    def vote(self, query):
        """One immutable vote per current member; one moderator click to restore."""

        def answer(text):
            try:
                self.tg.call(
                    "answerCallbackQuery", callback_query_id=query["id"], text=text
                )
            except APIError:
                pass  # A delayed callback may have expired; durable vote still counts.

        parts = query.get("data", "").split(":")
        if (
            len(parts) != 3
            or parts[0] != "case"
            or not parts[1].isdigit()
            or parts[2] not in {"spam", "clean", "undo"}
        ):
            answer("Invalid button.")
            return
        case = self.db.execute(
            "SELECT * FROM cases WHERE id=?", (int(parts[1]),)
        ).fetchone()
        message = query.get("message", {})
        choice = parts[2]
        expected = (
            case[
                (
                    "ban_message"
                    if choice == "undo" or case["phase"] == "banned"
                    else "review_message"
                )
            ]
            if case
            else None
        )
        if (
            not case
            or case["chat"] not in self.chats
            or message.get("chat", {}).get("id") != case["chat"]
            or message.get("message_id") != expected
        ):
            answer("This button is not valid here.")
            return
        voter = query["from"]
        if voter.get("is_bot") or case["identity"] == "user:" + str(voter["id"]):
            answer("You cannot vote on your own case.")
            return
        membership = self.member(case["chat"], voter["id"])
        if choice == "undo":
            if not is_moderator(membership):
                answer("A moderator with ban permissions must undo this decision.")
                return
            if (
                case["phase"] != "banned"
                or not case["expires"]
                or case["expires"] <= time.time()
            ):
                answer("The undo window has closed.")
                return
            with self.db:
                self.db.execute(
                    "UPDATE cases SET phase='restore',retry_at=0 WHERE id=?",
                    (case["id"],),
                )
            answer("Restoration queued. The notice will confirm success.")
            return
        if not is_member(membership):
            answer("Only current group members can vote.")
            return
        if case["phase"] != "review" and not (
            case["phase"] == "banned" and choice == "clean"
        ):
            answer("This vote has closed.")
            return
        if case["phase"] == "banned" and (
            not case["expires"] or case["expires"] <= time.time()
        ):
            answer("The undo window has closed.")
            return
        inserted, _ = self.cast(
            case, voter["id"], choice, is_moderator(membership)
        )
        answer("Vote recorded." if inserted else "You have already voted.")

    def cast(self, case, voter, choice, decisive=False):
        """One immutable vote per member; the third decides, a moderator decides."""
        with self.db:
            inserted = self.db.execute(
                "INSERT OR IGNORE INTO votes VALUES (?,?,?)",
                (case["id"], voter, choice),
            ).rowcount
            count = self.db.execute(
                "SELECT count(*) FROM votes WHERE case_id=? AND choice=?",
                (case["id"], choice),
            ).fetchone()[0]
            phase = case["phase"]
            if decisive or count >= DECISIVE_VOTES:
                phase = (
                    "restore"
                    if case["phase"] == "banned"
                    else "ban" if choice == "spam" else "clean"
                )
            self.db.execute(
                "UPDATE cases SET phase=?,dirty=1,retry_at=0 WHERE id=?",
                (phase, case["id"]),
            )
        return bool(inserted), count

    def tell(self, chat, message, text):
        """Answer a member's command in the group; the bot cannot open a DM."""
        try:
            self.tg.call(
                "sendMessage",
                chat_id=chat,
                text=text,
                reply_parameters={
                    "message_id": message,
                    "allow_sending_without_reply": True,
                },
                link_preview_options={"is_disabled": True},
            )
        except APIError as exc:
            LOG.warning("Reply to a report command failed: %s", exc)

    def report(self, chat, message, note=""):
        """Manual mode: /report as a reply; three endorsements including the reporter."""
        reporter = message.get("from") or {}
        if not reporter.get("id") or reporter.get("is_bot"):
            return
        command = message["message_id"]
        target = message.get("reply_to_message")
        if not target:
            self.tell(
                chat,
                command,
                "Reply to the message you want to report, then send /report.",
            )
            return
        reported = identity(target)
        if not reported:
            self.tell(chat, command, "That message cannot be reported.")
            return
        subject, sender = reported
        kind, numeric = subject.split(":")
        if subject == "user:" + str(reporter["id"]):
            self.tell(chat, command, "You cannot report your own message.")
            return
        membership = self.member(chat, reporter["id"])
        if not is_member(membership):
            self.tell(chat, command, "Only current group members can report.")
            return
        if kind == "user":
            try:
                status = self.member(chat, int(numeric))["status"]
            except APIError:
                status = None  # They left; the report still stands.
            if status in ADMINS:
                self.tell(chat, command, "Administrators are not moderated here.")
                return
        handled = self.db.execute(
            "SELECT * FROM cases WHERE chat=? AND identity=? AND phase IN ('ban','banned','restore') ORDER BY id DESC LIMIT 1",
            (chat, subject),
        ).fetchone()
        if handled:
            self.tell(
                chat,
                command,
                f"Already handled: case {handled['id']} ({handled['phase']}).",
            )
            return
        case = self.db.execute(
            "SELECT * FROM cases WHERE chat=? AND identity=? AND phase='review' ORDER BY id DESC LIMIT 1",
            (chat, subject),
        ).fetchone()
        if not case:
            name = " ".join(
                str(sender.get(k) or "") for k in ("first_name", "last_name")
            ).strip() or str(sender.get("title") or sender.get("username") or "")
            who = " ".join(
                str(reporter.get(k) or "") for k in ("first_name", "last_name")
            ).strip() or str(reporter["id"])
            reason = f"Manual report by {who}" + (f": {note}" if note else ".")
            with self.db:
                case_id = self.db.execute(
                    "INSERT INTO cases(chat,identity,reason,phase,display_name,source_message,manual) VALUES (?,?,?,?,?,?,1)",
                    (
                        chat,
                        subject,
                        " ".join(reason.split())[:280],
                        "review",
                        " ".join(name.split())[:80],
                        target["message_id"],
                    ),
                ).lastrowid
                # The reported message must be reachable by the ban path's deletion
                # query even when this identity was never observed (trusted, or older
                # than the ten-message budget). counted=0 keeps the budget untouched.
                self.db.execute(
                    "INSERT OR IGNORE INTO observations(chat,identity,event,message,sent,counted) VALUES (?,?,?,?,?,0)",
                    (
                        chat,
                        subject,
                        str(target["message_id"]),
                        target["message_id"],
                        target.get("date") or time.time(),
                    ),
                )
            case = self.db.execute(
                "SELECT * FROM cases WHERE id=?", (case_id,)
            ).fetchone()
        inserted, count = self.cast(
            case, reporter["id"], "spam", is_moderator(membership)
        )
        if not inserted:
            self.tell(chat, command, "You have already endorsed this case.")
            return
        if is_moderator(membership):
            note = "reported by a moderator; enforced at once."
        else:
            note = f"{count} of {DECISIVE_VOTES} endorsements."
        self.tell(
            chat,
            command,
            f"Report filed against {subject} (case {case['id']}): {note}",
        )

    def menu(self):
        """Publish the command menu; a failure here must never stop moderation."""
        self.tg.call("setMyCommands", commands=COMMANDS)

    def startup_menu(self):
        try:
            self.menu()
        except APIError as exc:
            LOG.warning("Command menu not registered: %s", exc)

    def delete(self, chat, message):
        try:
            self.tg.call("deleteMessage", chat_id=chat, message_id=message)
        except APIError as exc:
            if (
                exc.code == 400
                and "message to delete not found" in exc.description.lower()
            ):
                return
            raise

    def notice(self, case, text, buttons, field):
        params = {
            "chat_id": case["chat"],
            "text": text,
            "reply_markup": {"inline_keyboard": buttons},
            "link_preview_options": {"is_disabled": True},
        }
        if case[field]:
            try:
                self.tg.call("editMessageText", message_id=case[field], **params)
            except APIError as exc:
                if (
                    exc.code == 400
                    and "message is not modified" in exc.description.lower()
                ):
                    if field == "review_message":
                        with self.db:
                            self.db.execute(
                                "UPDATE cases SET review_expires=? WHERE id=?",
                                (time.time() + UNDO_WINDOW, case["id"]),
                            )
                    return
                if (
                    exc.code == 400
                    and "message to edit not found" in exc.description.lower()
                ):
                    if field == "review_message" and case["phase"] == "review":
                        self.notice({**dict(case), field: None}, text, buttons, field)
                    return
                raise
            if field == "review_message":
                with self.db:
                    self.db.execute(
                        "UPDATE cases SET review_expires=? WHERE id=?",
                        (time.time() + UNDO_WINDOW, case["id"]),
                    )
        else:
            if field == "review_message" and case["source_message"]:
                params["reply_parameters"] = {
                    "message_id": case["source_message"],
                    "allow_sending_without_reply": True,
                }
            sent = self.tg.call("sendMessage", **params)
            with self.db:
                if field == "ban_message":
                    self.db.execute(
                        "UPDATE cases SET ban_message=?,expires=? WHERE id=?",
                        (sent["message_id"], time.time() + UNDO_WINDOW, case["id"]),
                    )
                else:
                    self.db.execute(
                        "UPDATE cases SET review_message=?,review_expires=? WHERE id=?",
                        (sent["message_id"], time.time() + UNDO_WINDOW, case["id"]),
                    )

    def advance(self, case):
        """Persist intent before API mutations; retry unfinished work after restart."""
        case_id, chat = case["id"], case["chat"]
        kind, target = case["identity"].split(":")
        target = int(target)
        phase = case["phase"]
        if phase == "expired":
            with self.db:
                self.db.execute("UPDATE cases SET dirty=0 WHERE id=?", (case_id,))
            return
        if phase == "ban":
            if kind == "user" and self.member(chat, target)["status"] in ADMINS:
                with self.db:
                    self.db.execute(
                        "UPDATE cases SET phase='clean',dirty=1 WHERE id=?", (case_id,)
                    )
                return
            if kind == "user":
                # No revoke_messages: that wipes the user's entire history in the group.
                self.tg.call("banChatMember", chat_id=chat, user_id=target)
            else:
                self.tg.call("banChatSenderChat", chat_id=chat, sender_chat_id=target)
            with self.db:
                self.db.execute(
                    "UPDATE cases SET phase='banned',dirty=1 WHERE id=?", (case_id,)
                )
            phase = "banned"
        if phase == "restore":
            if kind == "user":
                self.tg.call(
                    "unbanChatMember", chat_id=chat, user_id=target, only_if_banned=True
                )
            else:
                self.tg.call("unbanChatSenderChat", chat_id=chat, sender_chat_id=target)
            with self.db:
                self.db.execute(
                    "UPDATE subjects SET exempt=1 WHERE chat=? AND identity=?",
                    (chat, case["identity"]),
                )
                self.db.execute(
                    "UPDATE cases SET phase='restored',dirty=1 WHERE id=?", (case_id,)
                )
            phase = "restored"
        label = f"{case['display_name']} — {case['identity']} (case {case_id})"

        def button(text, action):
            return {"text": text, "callback_data": f"case:{case_id}:{action}"}

        if phase == "review" and case["dirty"]:
            counts = dict(
                self.db.execute(
                    "SELECT choice,count(*) FROM votes WHERE case_id=? GROUP BY choice",
                    (case_id,),
                ).fetchall()
            )
            if case["manual"]:
                text = (
                    f"Reported by a member: {label}\n{case['reason']}\n"
                    f"The report counts as the first of {DECISIVE_VOTES} endorsements; "
                    f"{DECISIVE_VOTES} ban this identity and a moderator can undo within "
                    f"{UNDO_WINDOW // 3600} hours. A moderator's vote decides at once.\n"
                    f"agree: {counts.get('spam', 0)} | not spam: {counts.get('clean', 0)}"
                )
                buttons = [[button("agree", "spam"), button("not spam", "clean")]]
            else:
                text = (
                    f"Suspected spam: {label}\n{case['reason']}\n"
                    f"First to {DECISIVE_VOTES} distinct member votes wins; "
                    f"a moderator's vote decides at once.\n"
                    f"spam: {counts.get('spam', 0)} | not spam: {counts.get('clean', 0)}"
                )
                buttons = [[button("spam", "spam"), button("not spam", "clean")]]
            self.notice(case, text, buttons, "review_message")
        elif phase in {"banned", "clean", "restored"}:
            if phase == "banned" and not case["ban_message"]:
                self.notice(
                    case,
                    f"Banned for spam: {label}\n{case['reason']}\nA moderator can select undo within {UNDO_WINDOW // 3600} hours to unban and exempt this identity; three member votes for not spam do the same. Deleted messages cannot be restored.",
                    [[button("not spam", "clean"), button("undo (moderator)", "undo")]],
                    "ban_message",
                )
            if phase == "restored" and case["ban_message"] and case["dirty"]:
                self.notice(
                    case,
                    f"Unbanned and exempt in this group: {label}\nThey may rejoin. Deleted messages cannot be restored.",
                    [],
                    "ban_message",
                )
            if phase == "banned" and not case["deleted"]:
                # Only the recent messages of the spam run go; older ones stay, and a case
                # escalated to a ban long after the fact deletes nothing. Sender chats
                # have no server-side history revocation, so this is their only cleanup.
                cutoff = time.time() - DELETE_WINDOW
                messages = self.db.execute(
                    "SELECT message FROM observations WHERE chat=? AND identity=? AND message IS NOT NULL AND sent>?",
                    (chat, case["identity"], cutoff),
                ).fetchall()
                for message in messages:
                    self.delete(chat, message[0])
                kept = self.db.execute(
                    "SELECT count(*) FROM observations WHERE chat=? AND identity=? AND message IS NOT NULL AND sent<=?",
                    (chat, case["identity"], cutoff),
                ).fetchone()[0]
                if kept:
                    LOG.info(
                        "Kept %d older message(s) from case %s outside the %d minute deletion window",
                        kept,
                        case_id,
                        DELETE_WINDOW // 60,
                    )
                self.tg.call(
                    "deleteAllMessageReactions",
                    chat_id=chat,
                    **{"user_id" if kind == "user" else "actor_chat_id": target},
                )
                with self.db:
                    self.db.execute("UPDATE cases SET deleted=1 WHERE id=?", (case_id,))
            if case["review_message"] and case["dirty"]:
                self.notice(
                    case,
                    f"Review closed: {label}\nDecision: {phase}.",
                    [],
                    "review_message",
                )
                with self.db:
                    self.db.execute(
                        "UPDATE cases SET review_expires=? WHERE id=?",
                        (time.time() + UNDO_WINDOW, case_id),
                    )
        with self.db:
            self.db.execute("UPDATE cases SET dirty=0 WHERE id=?", (case_id,))

    def maintain(self):
        # Notice expiry is independent of history-deletion or notice-edit failures.
        for case in self.db.execute(
            "SELECT * FROM cases WHERE expires<=? AND retry_at<=?",
            (time.time(), time.time()),
        ).fetchall():
            if case["chat"] not in self.chats:
                continue
            try:
                self.delete(case["chat"], case["ban_message"])
                with self.db:
                    # Keep the ID to distinguish an expired notice from one not sent.
                    self.db.execute(
                        "UPDATE cases SET expires=NULL WHERE id=?", (case["id"],)
                    )
            except APIError as exc:
                LOG.warning("Notice for case %s could not expire: %s", case["id"], exc)
                with self.db:
                    self.db.execute(
                        "UPDATE cases SET retry_at=? WHERE id=?",
                        (time.time() + max(10, exc.retry_after), case["id"]),
                    )
        for case in self.db.execute(
            "SELECT * FROM cases WHERE review_expires<=? AND retry_at<=?",
            (time.time(), time.time()),
        ).fetchall():
            if case["chat"] not in self.chats:
                continue
            if not case["review_message"]:
                continue
            try:
                self.delete(case["chat"], case["review_message"])
                with self.db:
                    if case["phase"] == "review":
                        self.db.execute(
                            "UPDATE cases SET review_expires=NULL,phase='expired' WHERE id=?",
                            (case["id"],),
                        )
                    else:
                        self.db.execute(
                            "UPDATE cases SET review_expires=NULL WHERE id=?",
                            (case["id"],),
                        )
            except APIError as exc:
                LOG.warning(
                    "Review notice for case %s could not expire: %s", case["id"], exc
                )
                with self.db:
                    self.db.execute(
                        "UPDATE cases SET retry_at=? WHERE id=?",
                        (time.time() + max(10, exc.retry_after), case["id"]),
                    )
        for case in self.db.execute(
            "SELECT * FROM cases WHERE retry_at<=? AND (dirty=1 OR phase IN ('ban','restore') OR (phase='banned' AND (ban_message IS NULL OR deleted=0)))",
            (time.time(),),
        ).fetchall():
            if case["chat"] not in self.chats:
                continue
            try:
                self.advance(case)
            except APIError as exc:
                LOG.warning("Case %s remains pending: %s", case["id"], exc)
                with self.db:
                    self.db.execute(
                        "UPDATE cases SET retry_at=? WHERE id=?",
                        (time.time() + max(10, exc.retry_after), case["id"]),
                    )

    def receive(self, updates):
        """Durably save updates before acknowledging their offset to Telegram."""
        with self.db:
            for update in updates:
                self.db.execute(
                    "INSERT OR IGNORE INTO inbox(id,payload) VALUES (?,?)",
                    (update["update_id"], json.dumps(update)),
                )
            if updates:
                self.db.execute(
                    "UPDATE settings SET value=? WHERE key='offset'",
                    (max(u["update_id"] for u in updates) + 1,),
                )

    def drain(self):
        # Serial processing makes the third vote decisive and keeps SQLite simple.
        for item in self.db.execute(
            "SELECT * FROM inbox WHERE retry_at<=? ORDER BY id LIMIT 20", (time.time(),)
        ).fetchall():
            try:
                self.update(json.loads(item["payload"]))
                with self.db:
                    self.db.execute("DELETE FROM inbox WHERE id=?", (item["id"],))
            except APIError as exc:
                LOG.warning("Update %s remains pending: %s", item["id"], exc)
                with self.db:
                    self.db.execute(
                        "UPDATE inbox SET retry_at=? WHERE id=?",
                        (time.time() + max(10, exc.retry_after), item["id"]),
                    )
            self.maintain()

    def run(self):
        me = self.tg.call("getMe")
        if self.tg.call("getWebhookInfo").get("url"):
            raise SystemExit(
                "This bot has a webhook. Use a dedicated bot with polling enabled."
            )
        for chat in self.chats:
            info = self.tg.call("getChat", chat_id=chat)
            member = self.member(chat, me["id"])
            if (
                info["type"] != "supergroup"
                or member["status"] != "administrator"
                or not all(
                    member.get(right)
                    for right in ("can_delete_messages", "can_restrict_members")
                )
            ):
                raise SystemExit(
                    f"Chat {chat} must be a supergroup; grant the bot delete and ban permissions."
                )
        self.startup_menu()
        LOG.info("Polling %d supergroup(s)", len(self.chats))
        while True:
            self.drain()
            self.maintain()
            offset = self.db.execute(
                "SELECT value FROM settings WHERE key='offset'"
            ).fetchone()[0]
            pending = self.db.execute(
                "SELECT 1 FROM inbox WHERE retry_at<=? LIMIT 1", (time.time(),)
            ).fetchone()
            try:
                self.receive(
                    self.tg.call(
                        "getUpdates",
                        offset=offset,
                        timeout=0 if pending else 10,
                        allowed_updates=UPDATES,
                    )
                )
            except APIError as exc:
                LOG.warning("Polling failed: %s", exc)
                time.sleep(max(1, min(exc.retry_after, 60)))


def main():
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    required = (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_IDS",
        "OPENAI_BASE_URL",
        "OPENAI_API_KEY",
        "OPENAI_MODEL",
    )
    missing = [
        key
        for key in required
        if not os.environ.get(key) or os.environ[key] == "replace-me"
    ]
    if missing:
        raise SystemExit("Configure: " + ", ".join(missing))
    chats = {int(value.strip()) for value in os.environ["TELEGRAM_CHAT_IDS"].split(",")}
    first_messages = int(os.getenv("FIRST_MESSAGES", "10"))
    if first_messages < 1:
        raise SystemExit("FIRST_MESSAGES must be positive")
    path = Path(os.getenv("DATABASE_PATH", "spam-bot.sqlite3"))
    os.umask(0o077)
    with open(str(path) + ".lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Another process is using this database") from None
        db = database(path)
        try:
            try:
                fallbacks = classifier_fallbacks(os.getenv("OPENAI_FALLBACKS", ""))
            except ValueError as exc:
                raise SystemExit(str(exc)) from None
            Bot(
                db,
                Telegram(os.environ["TELEGRAM_BOT_TOKEN"]),
                Classifier(
                    os.environ["OPENAI_BASE_URL"],
                    os.environ["OPENAI_API_KEY"],
                    os.environ["OPENAI_MODEL"],
                    os.getenv(
                        "GROUP_CONTEXT",
                        "General discussion; unsolicited advertising is not permitted.",
                    ),
                    fallbacks=fallbacks,
                ),
                chats,
                first_messages,
            ).run()
        except KeyboardInterrupt:
            LOG.info("Stopped")
        except APIError as exc:
            raise SystemExit(str(exc)) from None
        finally:
            db.close()


if __name__ == "__main__":
    main()
