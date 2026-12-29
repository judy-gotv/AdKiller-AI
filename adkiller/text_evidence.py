"""Opt-in local text evidence. Candidates only, never AI-score or punishment inputs."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import re
import time
import unicodedata
from urllib.parse import urlsplit

from .xray import _safe_slice_utf16

WINDOW = 60
MAX_ACTORS = 2048
MAX_FRAGMENTS = 4
MAX_FRAGMENT = 180
FLAGS = ("split_ads", "masked_links", "obfuscated_ads")
LABELS = {"split_ads": "拆分式广告", "masked_links": "伪装链接", "obfuscated_ads": "变形广告"}

# Narrow, independent pitch + conversion indicators. A normal discussion about
# a subject alone is insufficient. Deliberately not a universal slang lexicon.
_PITCH = re.compile(r"预付开工|帮发消息|秒结算|兼职日结|日入\d+|日赚\d+|招代发|低价开会员|飞机号批发|棋牌代理|博彩招代理|稳赚包赢|成人福利群|资源群|代收代付")
_FUNNEL = re.compile(r"私聊我|私信我|加微|加微信|联系我|点我头像|看我主页|看主页|看简介|进群领|t\.me/(?:\+|joinchat/)")
_WARNING = re.compile(r"谨防|别信|不要信|骗局|反诈|防骗|小心被骗|举报|不要加|别加")
_INVIS = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\u00ad\u034f]")
_SEP = re.compile(r"(?<=[\u3400-\u9fff])[\s·•・★☆*_.、|/\\+~\-🔥💰]{1,4}(?=[\u3400-\u9fff])")
_ALIASES = {"私聊窝":"私聊我", "私信窝":"私信我", "加薇":"加微", "加威":"加微", "曰入":"日入", "曰赚":"日赚", "看主叶":"看主页", "看简界":"看简介", "曰结":"日结"}
_ALIAS_RE = re.compile("|".join(map(re.escape, _ALIASES)))
_DOMAIN_DISPLAY = re.compile(r"(?:https?://)?(?:[\w\-]+\.)+[\w\-]{2,63}(?::\d{1,5})?(?:[/\?#].*)?\Z", re.IGNORECASE)
_CONFUSABLE = str.maketrans("аеорсхуіјѕΑΒΕΖΗΙΚΜΝΟΡΤΥΧ", "aeopcxyijsABEZHIKMNOPTYX")
_BRANDS = {"t.me", "telegram.org", "telegram.me", "github.com", "google.com", "microsoft.com", "apple.com", "paypal.com"}
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


def normalize_text(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    text = _INVIS.sub("", text)
    text = _SEP.sub("", text)
    return _ALIAS_RE.sub(lambda m: _ALIASES[m[0]], text)


def pitch_and_funnel(text):
    return bool(not _WARNING.search(text) and _PITCH.search(text) and _FUNNEL.search(text))


def obfuscated(text):
    raw = text.casefold()
    normalized = normalize_text(text)
    if raw == normalized or _WARNING.search(normalized):
        return False
    # Newly exposed phrase, not merely decorative punctuation near ordinary
    # links, names or an already visible advert.
    new_pitch = set(_PITCH.findall(normalized)) - set(_PITCH.findall(raw))
    new_funnel = set(_FUNNEL.findall(normalized)) - set(_FUNNEL.findall(raw))
    return bool((new_pitch or new_funnel) and pitch_and_funnel(normalized))


def _host(value, *, displayed=False):
    value = value.strip()
    if len(value) > 2048 or not value:
        return None, False
    if displayed and not _DOMAIN_DISPLAY.fullmatch(value.removeprefix("https://").removeprefix("http://")):
        return None, False
    if displayed and "://" not in value:
        value = "https://" + value
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return None, False
        host = parsed.hostname.rstrip(".").lower()
        ascii_host = host.encode("idna").decode("ascii")
        if len(ascii_host) > 253 or not all(_HOST_LABEL.fullmatch(label) for label in ascii_host.split(".")):
            return None, False
        # accessing port validates invalid ports
        _ = parsed.port
        return ascii_host.removeprefix("www."), bool(parsed.username is not None or parsed.password is not None)
    except (UnicodeError, ValueError):
        return None, False


def _lookalike(host):
    try:
        original = host.encode("ascii").decode("idna")
    except UnicodeError:
        original = host
    skeleton = original.translate(_CONFUSABLE).casefold()
    return ((skeleton != original and skeleton in _BRANDS)
            or any(host.startswith(brand + ".") for brand in _BRANDS))


def link_risk(msg):
    """Inspect only declared link targets/labels, never fetch or resolve them."""
    pairs = []
    for text, entities in ((getattr(msg, "text", "") or "", getattr(msg, "entities", ()) or ()),
                           (getattr(msg, "caption", "") or "", getattr(msg, "caption_entities", ()) or ())):
        for ent in entities[:100]:
            if getattr(ent, "type", "") not in {"text_link", "url"}:
                continue
            label = _safe_slice_utf16(text, ent.offset, ent.length)
            pairs.append((label, getattr(ent, "url", None) or label))
    for row in getattr(getattr(msg, "reply_markup", None), "inline_keyboard", ()) or ():
        for btn in row:
            target = getattr(btn, "url", None) or getattr(getattr(btn, "web_app", None), "url", None)
            if target:
                pairs.append((getattr(btn, "text", "") or "", target))
    for label, target in pairs[:100]:
        if not isinstance(target, str):
            continue
        # Bot API plain URL entities can omit scheme.
        if "://" not in target and _DOMAIN_DISPLAY.fullmatch(target):
            target = "https://" + target
        actual, credentials = _host(target)
        display, _ = _host(label, displayed=True)
        if actual and (credentials or (display and display != actual) or _lookalike(actual)):
            return True
    return False


@dataclass(frozen=True)
class Fragment:
    token: object
    stamp: float
    text: str


class TextEvidence:
    """Transient own-sender fragments, scoped to thread/session/policy/mode.

    No raw fragment is written to SQLite or sent to an AI. Candidate logs use
    fixed reasons; existing workbench may retain only the *current* original
    as it normally does. Eviction makes the feature fail quiet, never punitive.
    """
    def __init__(self, current):
        self.current = current
        self.fragments = OrderedDict()
        self._expiry_handle = None

    def _expire(self):
        self._expiry_handle = None
        now = time.time()
        for key, entries in list(self.fragments.items()):
            remaining = tuple(f for f in entries if now - f.stamp < WINDOW)
            if remaining:
                self.fragments[key] = remaining
            else:
                self.fragments.pop(key, None)
        self._schedule_expiry()

    def _schedule_expiry(self):
        if self._expiry_handle or not self.fragments:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        deadline = min(f.stamp for entries in self.fragments.values() for f in entries) + WINDOW
        self._expiry_handle = loop.call_later(max(0.01, deadline - time.time()), self._expire)

    def clear(self, cid):
        for key in list(self.fragments):
            if key[0] == cid:
                self.fragments.pop(key, None)
        if not self.fragments and self._expiry_handle:
            self._expiry_handle.cancel()
            self._expiry_handle = None

    def inspect(self, msg, token, policy, trial, opts, *, edited=False, now=None):
        now = time.time() if now is None else now
        if not token or not self.current(token):
            return ()
        try:
            stamp = msg.date.timestamp()
        except (AttributeError, ValueError, OSError, TypeError):
            return ()
        if not 0 <= now - stamp <= WINDOW:
            return ()
        raw = getattr(msg, "text", None) or getattr(msg, "caption", None) or ""
        hits = []
        if opts.get("masked_links") and link_risk(msg):
            hits.append(("masked_links", "显示域名与目标不一致、可疑域名伪装或含 URL 用户信息；仅复核"))
        if opts.get("obfuscated_ads") and obfuscated(raw[:4096]):
            hits.append(("obfuscated_ads", "文本规范化后出现新的招揽与引流线索；仅复核"))
        # Ignore channel posts, forwarded/quoted/replied material and anonymous
        # identities for split analysis. Edited originals cannot seed or match
        # subsequent messages; stale tokens are revalidated each time.
        uid = getattr(getattr(msg, "from_user", None), "id", 0)
        if (not opts.get("split_ads") or not uid or uid != token.actor_id
                or getattr(msg, "sender_chat", None) or edited
                or any(getattr(msg, attr, None) for attr in ("forward_origin", "external_reply", "quote", "reply_to_message"))
                or not getattr(msg, "text", None) or len(raw) > MAX_FRAGMENT):
            return tuple(hits)
        key = (token.chat_id, uid, getattr(msg, "message_thread_id", None),
               token.session_generation, policy, bool(trial))
        normalized = normalize_text(raw)
        if not normalized:
            return tuple(hits)
        prev = self.fragments.pop(key, ())
        prev = tuple(f for f in prev if 0 <= stamp - f.stamp <= WINDOW
                     and f.token.message_id < token.message_id and self.current(f.token))
        # Require a new combined signal at the latest message, not a hit in
        # either standalone component. Compare joined and space joined forms.
        if prev and not pitch_and_funnel(normalized):
            for n in range(1, len(prev) + 1):
                prior = prev[-n:]
                texts = [f.text for f in prior]
                if pitch_and_funnel("".join(texts)) or pitch_and_funnel(" ".join(texts)):
                    continue
                if any(pitch_and_funnel(join.join(texts + [normalized])) for join in ("", " ")):
                    ids = "、".join(f"#{f.token.message_id}" for f in prior)
                    hits.append(("split_ads", f"同一成员、话题、60秒内片段 {ids} 与当前消息形成招揽及引流线索；仅复核"))
                    break
        self.fragments[key] = (*prev, Fragment(token, stamp, normalized))[-MAX_FRAGMENTS:]
        while len(self.fragments) > MAX_ACTORS:
            self.fragments.popitem(last=False)
        # The single expiry timer clears memory even during idle periods.
        # Existing timer may be earlier/later after an out-of-order observation;
        # re-arm only when necessary. There is never one timer per fragment.
        if self._expiry_handle:
            self._expiry_handle.cancel()
            self._expiry_handle = None
        self._schedule_expiry()
        return tuple(hits)
