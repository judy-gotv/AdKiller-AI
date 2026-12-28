"""Universal OpenAI-compatible single-model LLM client with automatic multimodal probing & token tracking."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import sqlite3
import re
import time
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlparse

from openai import AsyncOpenAI
from PIL import Image

from .prompts import SYSTEM_PROMPT
from .ai_usage import AIBudgetExceeded

logger = logging.getLogger("adkiller.llm")


@dataclass
class SpamVerdict:
    is_spam: bool
    score: int
    reason: str
    used_vision: bool = False
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    provider_route: str = ""  # actual successful verdict route, not shared last_route


def vision_result_label(verdict: SpamVerdict, image_prepared: bool) -> str:
    route = {"primary": "主模型", "backup": "备用模型"}.get(verdict.provider_route, "模型未标明")
    if verdict.used_vision:
        mode = "裁决请求带图"
    elif image_prepared:
        mode = "仅文字裁决（已提取图片但本次裁决未带图）"
    else:
        mode = "仅文字裁决（无已提取的图像）"
    return f"{route}｜{mode}"


@dataclass
class ProbeReport:
    text_ok: bool
    vision_supported: bool
    text_detail: str
    vision_detail: str


def _make_probe_jpeg_data_url() -> str:
    """Generate a tiny 32x32 orange JPEG in memory for zero-dependency vision probing."""
    img = Image.new("RGB", (32, 32), color=(255, 140, 0))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=75)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def _extract_usage(resp: Any) -> tuple[int, int, int]:
    """Extract (prompt_tokens, completion_tokens, cached_tokens) across OpenAI & DeepSeek formats."""
    usage = getattr(resp, "usage", None)
    if not usage:
        return 0, 0, 0
    prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
    completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)

    cached_tokens = int(getattr(usage, "prompt_cache_hit_tokens", 0) or 0)
    if not cached_tokens:
        details = getattr(usage, "prompt_tokens_details", None)
        if details:
            cached_tokens = int(getattr(details, "cached_tokens", 0) or 0)
    return prompt_tokens, completion_tokens, cached_tokens


class AIReviewPolicyChanged(RuntimeError):
    """An image-bearing review lost group permission before completing."""


class AIContradiction(ValueError):
    """Model's declared label and score conflict; never punish from this response."""


def verdict_conflicts(verdict: SpamVerdict) -> bool:
    # The system prompt defines scores >=65 as state=1, 0..64 as state=0.
    return verdict.is_spam != (verdict.score >= 65)


def parse_verdict_json(raw_text: str) -> tuple[bool, int, str]:
    """Strict JSON parser: raises ValueError on empty or malformed output so caller falls back cleanly."""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("模型返回空响应")

    start_brace = text.find("{")
    end_brace = text.rfind("}")
    if start_brace == -1 or end_brace <= start_brace:
        raise ValueError("模型未返回 JSON 对象")
    text = text[start_brace : end_brace + 1]

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError("模型返回损坏 JSON") from exc

    if not isinstance(data, dict):
        raise ValueError("模型返回的 JSON 不是对象类型")
    if "state" not in data and "is_spam" not in data and "spam_score" not in data:
        raise ValueError("模型返回的 JSON 缺少必需裁决字段")

    labels = []
    for field in ("state", "is_spam"):
        if field not in data:
            continue
        val = data[field]
        if field == "state" and type(val) in (int, bool) and val in (0, 1):
            labels.append(bool(val))
        elif field == "is_spam" and type(val) is bool:
            labels.append(val)
        else:
            raise ValueError("模型返回无效裁决标签")
    if labels and any(label != labels[0] for label in labels):
        raise AIContradiction("模型裁决标签互相矛盾")
    try:
        score = int(round(float(data.get("spam_score", 100 if labels and labels[0] else 0))))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("模型返回无效 spam_score") from exc
    score = max(0, min(100, score))
    # Legacy score-only providers remain compatible; infer the missing label.
    is_spam = labels[0] if labels else score >= 65
    if labels and "spam_score" in data and is_spam != (score >= 65):
        raise AIContradiction("模型标签与风险评分矛盾")
    reason = str(data.get("spam_reason") or data.get("reason") or "AI 判定为广告").strip()[:120]
    return is_spam, score, reason


_LOCAL_HTTP_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "host.docker.internal"})


def validate_ai_base_url(raw: str) -> Optional[str]:
    """Require HTTPS for all remote endpoints; allow HTTP only on explicit local loopback hosts.

    Rejects embedded userinfo, query parameters, and fragments so URLs never carry embedded secrets.
    """
    val = (raw or "").strip()
    if not val or len(val) > 300 or any(c.isspace() or ord(c) < 32 for c in val):
        return None
    try:
        parsed = urlparse(val)
        _ = parsed.port  # validates numeric port range (0..65535)
    except ValueError:
        return None
    if (
        parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or not parsed.hostname
    ):
        return None
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    if scheme == "https":
        return val
    if scheme == "http" and host in _LOCAL_HTTP_HOSTS:
        return val
    return None


def sanitize_url_for_display(raw: str) -> str:
    """Return ONLY scheme://host[:port] for logs/UI — never echoes userinfo, path, query, or fragment."""
    val = (raw or "").strip()
    if not val:
        return "(未设置)"
    try:
        parsed = urlparse(val)
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return "(格式无效的地址)"
    if not scheme or not host:
        return "(格式无效的地址)"
    host_disp = f"[{host}]" if ":" in host else host
    default_port = 443 if scheme == "https" else (80 if scheme == "http" else None)
    if port and port != default_port:
        return f"{scheme}://{host_disp}:{port}"
    return f"{scheme}://{host_disp}"


def url_origin(url: str) -> tuple[str, str, int]:
    """Return normalized (scheme, host, port) origin tuple used to bind credentials to a host."""
    try:
        parsed = urlparse((url or "").strip())
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        port = parsed.port or (443 if scheme == "https" else (80 if scheme == "http" else 0))
        return scheme, host, port
    except ValueError:
        return "", "", 0


def validate_model_name(raw: str) -> Optional[str]:
    val = (raw or "").strip()
    if not val or len(val) > 120 or any(c.isspace() or ord(c) < 32 for c in val):
        return None
    return val


def validate_api_key(raw: str) -> Optional[str]:
    val = (raw or "").strip()
    if not val or len(val) > 300 or any(c.isspace() or ord(c) < 32 for c in val):
        return None
    return val


_SAFE_REQ_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,48}$")


def format_safe_llm_error(exc: Exception) -> str:
    """Summarize an LLM/network exception using ONLY safe metadata (class, HTTP status, request_id).

    Never logs raw str(exc) so upstream provider bodies, echoed chat text, secret URLs,
    or credential fragments can never leak into logs or admin alerts.
    """
    cls_name = type(exc).__name__
    details: list[str] = []

    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and 100 <= status <= 599:
        details.append(f"HTTP {status}")

    req_id = getattr(exc, "request_id", None)
    if req_id is None:
        resp = getattr(exc, "response", None)
        headers = getattr(resp, "headers", None) if resp is not None else None
        if headers is not None and hasattr(headers, "get"):
            req_id = headers.get("x-request-id") or headers.get("request-id")
    if isinstance(req_id, str) and _SAFE_REQ_ID_RE.match(req_id.strip()):
        details.append(f"req={req_id.strip()}")

    return f"{cls_name} ({', '.join(details)})" if details else cls_name


def mask_api_key(key: str) -> str:
    """Return a safe masked preview of an API key (never exposes raw secrets)."""
    cleaned = (key or "").strip()
    if not cleaned:
        return "未配置"
    if len(cleaned) <= 8:
        return "••••"
    return f"{cleaned[:4]}••••••{cleaned[-4:]}"


class UniversalAIClient:
    """Model-agnostic OpenAI-compatible client: configure ONE model, auto-detect Vision.

    When api_key or model is empty, runs cleanly in disabled mode so basic local rules stay active.
    Supports live hot-reload via reconfigure() without restarting the process.
    """

    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        *,
        timeout: float = 15.0,
        concurrency: int = 5,
    ):
        self.timeout = timeout
        self.sem = asyncio.Semaphore(concurrency)
        self.client: Any = None
        self.api_key: str = ""
        self.base_url: str = ""
        self.model: str = ""
        self.is_configured: bool = False
        self.text_ready: bool = False
        self.vision_supported: bool = False
        self.vision_note: str = ""
        self.config_warning: str = ""
        self.usage_store = None
        self.vision_permission = None  # bound by GuardEngine for actual group media
        self.backup = None
        self.backup_enabled = False
        self._primary_until = 0.0
        self._primary_probe_busy = False
        self._backup_until = 0.0
        self.last_route = "primary"
        self.apply_sync(api_key=api_key, base_url=base_url, model=model)

    def apply_sync(
        self,
        *,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
    ) -> Any:
        """Synchronously validate & rebuild internal OpenAI client; returns previous client for optional closing.

        Refuses to construct an API client for any non-compliant base_url (e.g. remote plaintext HTTP),
        falling back cleanly to pure local defense mode with a visible admin warning.
        """
        if api_key is not None:
            self.api_key = api_key.strip()
        if base_url is not None:
            self.base_url = base_url.strip() or "https://api.deepseek.com/v1"
        if model is not None:
            self.model = model.strip()

        old_client = self.client
        self._primary_until = 0.0
        self._primary_probe_busy = False
        self.config_warning = ""
        valid_url = validate_ai_base_url(self.base_url)

        if self.api_key and not valid_url:
            safe_host = sanitize_url_for_display(self.base_url)
            self.config_warning = (
                f"⚠️ 检测到不合规的 AI 接口地址（{safe_host}）：远程接口必须使用 https://"
                "（仅本机回环地址允许 http://，且不可含账号密码或查询参数）。已自动退回纯本地基础防护模式！"
            )
            logger.warning("%s", self.config_warning)
            self.is_configured = False
            self.client = None
        else:
            self.is_configured = bool(self.api_key and self.model and valid_url)
            self.client = (
                AsyncOpenAI(api_key=self.api_key, base_url=valid_url, max_retries=0)
                if self.is_configured
                else None
            )

        self.text_ready = False
        self.vision_supported = False
        if self.config_warning:
            self.vision_note = self.config_warning
        else:
            self.vision_note = (
                "未配置大模型（纯本地基础防护模式）" if not self.is_configured else "尚未检测"
            )
        return old_client

    async def reconfigure(
        self,
        *,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
    ) -> None:
        """Hot-reload API credentials/endpoint/model at runtime and gracefully close previous HTTP pool."""
        old_client = self.apply_sync(api_key=api_key, base_url=base_url, model=model)
        if old_client is not None and hasattr(old_client, "close"):
            try:
                await old_client.close()
            except Exception:
                pass

    async def set_backup(self, client, enabled=False):
        old = self.backup
        self.backup = client
        self.backup_enabled = bool(enabled and client and client.is_configured)
        self._primary_until = self._backup_until = 0.0
        self._primary_probe_busy = False
        self.last_route = "primary"
        if old and old is not client:
            await old.close()

    @property
    def backup_vision_supported(self) -> bool:
        # Standby capability alone is not permission to use it.
        return bool(self.is_configured and self.client is not None and self.backup_enabled
                    and self.backup and self.backup.is_configured
                    and self.backup.client is not None and self.backup.vision_supported)

    @property
    def review_vision_supported(self) -> bool:
        """Prepare locally if either permitted route can use an image, including first failover."""
        return bool(self.is_configured and self.client is not None
                    and (self.vision_supported or self.backup_vision_supported))

    @property
    def active_vision_supported(self) -> bool:
        """Capability of the currently preferred route; never use this for media preparation."""
        if not self.is_configured or self.client is None:
            return False
        if self.backup_enabled and self.backup and (
                self._primary_until > time.monotonic() or self._primary_probe_busy):
            return self.backup_vision_supported and self._backup_until <= time.monotonic()
        return self.vision_supported

    def vision_status(self) -> str:
        primary = "已通过识图自检" if self.is_configured and self.vision_supported else "未验证识图／纯文字"
        if not self.is_configured:
            return "未配置主模型；识图暂停"
        standby = "已通过识图自检" if self.backup_vision_supported else "未验证识图／纯文字"
        if not self.backup_enabled:
            standby = "未授权接管"
        return f"主模型：{primary}；备用：{standby}；{self.backup_status()}"

    def backup_status(self):
        if not self.backup_enabled or not self.backup or not self.backup.is_configured:
            return "关闭"
        if not self.is_configured:
            return "暂停（主模型未配置）"
        if self._backup_until > time.monotonic():
            return "备用暂不可用（冷却中）"
        if self._primary_until > time.monotonic():
            return "备用接管中"
        return "主模型优先（备用待命）"

    async def close(self) -> None:
        if self.backup:
            await self.backup.close()
            self.backup = None
        old_client = self.client
        self.client = None
        if old_client is not None and hasattr(old_client, "close"):
            try:
                await old_client.close()
            except Exception:
                pass

    async def _request(self, client, model, messages, chat_id):
        try:
            reservation = self.usage_store.reserve(chat_id,messages) if (
                self.usage_store and chat_id is not None) else None
        except sqlite3.Error as exc:
            raise AIBudgetExceeded("无法核实本群额度") from exc
        resp = await client.chat.completions.create(model=model,messages=messages,timeout=self.timeout)
        usage = _extract_usage(resp)
        if reservation:
            try:
                self.usage_store.settle(reservation,max(0,usage[0])+max(0,usage[1]))
            except sqlite3.Error:
                # Reservation was already durably counted. Do not make another billable
                # request merely because settlement failed; retain the estimated charge.
                logger.warning("AI 用量结算保存失败，保留该尝试的预留额度")
        return resp,usage

    async def probe_capabilities(self, *, chat_id: int | None = None) -> ProbeReport:
        """Auto-probe text connectivity & multimodal vision support at startup or on demand."""
        client = self.client
        model = self.model
        if not self.is_configured or client is None:
            self.text_ready = False
            self.vision_supported = False
            if self.config_warning:
                self.vision_note = self.config_warning
                return ProbeReport(
                    text_ok=False,
                    vision_supported=False,
                    text_detail=self.config_warning,
                    vision_detail=self.config_warning,
                )
            self.vision_note = "未配置 AI_API_KEY，当前以「纯本地基础防护模式」运行（可在私聊 /start 点按钮配置）"
            return ProbeReport(
                text_ok=False,
                vision_supported=False,
                text_detail="未配置 AI_API_KEY，已启用纯本地基础防护引擎",
                vision_detail=self.vision_note,
            )

        text_ok = False
        text_detail = ""
        try:
            resp, _ = await self._request(client, model,
                [{"role":"user","content":'Return only JSON: {"state":0,"spam_score":10}'}],chat_id)
            content = (resp.choices[0].message.content or "").strip() if resp.choices else ""
            if parse_verdict_json(content)[:2] != (False, 10):
                raise ValueError("模型未按要求返回测试结果")
            data = json.loads(content[content.find("{"):content.rfind("}") + 1])
            if type(data.get("state")) is not int or data["state"] != 0 or data.get("spam_score") != 10:
                raise ValueError("模型未按要求返回测试结果")
            text_ok = True
            text_detail = "连接正常，审核 JSON 解析通过"
        except AIBudgetExceeded:
            return ProbeReport(False, False, "本群 AI 预算不足，跳过自检（全局状态不变）",
                               "本群 AI 预算不足，跳过自检")
        except Exception as exc:
            text_ok = False
            text_detail = f"文本模型测试失败: {format_safe_llm_error(exc)}"

        vision_ok = False
        vision_detail = ""
        if not text_ok:
            vision_detail = "跳过识图探测（文本接口未连通）"
        else:
            probe_img = _make_probe_jpeg_data_url()
            try:
                resp, _ = await self._request(client, model, [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "Name the dominant color in the image. Reply with one English word."},
                                {"type": "image_url", "image_url": {"url": probe_img}},
                            ],
                        }
                    ], chat_id)
                color = (resp.choices[0].message.content or "").strip() if resp.choices else ""
                if color.casefold().strip(" .!。") not in {"orange", "橙色", "橘色"}:
                    raise ValueError("图片颜色校验未通过")
                vision_ok = True
                vision_detail = f"模型 {model} 支持多模态识图，群内识图策略允许时可用于图片/贴纸/二维码广告审核"
            except AIBudgetExceeded:
                return ProbeReport(True, False, text_detail, "本群 AI 预算不足，跳过识图探测（全局状态不变）")
            except Exception as exc:
                vision_ok = False
                err_short = format_safe_llm_error(exc)
                vision_detail = (
                    f"模型 {model} 图片自检未通过（{err_short}），"
                    "此模型暂使用纯文本模式（其他独立防护不受影响）"
                )

        # Only write back probe results if config wasn't replaced concurrently
        if self.client is client and self.model == model:
            self.text_ready = text_ok
            self.vision_supported = vision_ok
            self.vision_note = vision_detail
        return ProbeReport(
            text_ok=text_ok,
            vision_supported=vision_ok,
            text_detail=text_detail,
            vision_detail=vision_detail,
        )

    async def classify(
        self, *, summary_text: str, group_topic: str = "",
        image_data_url: Optional[str] = None, allow_vision: bool = True,
        chat_id: int | None = None,
    ) -> SpamVerdict:
        full_user_text = summary_text
        if group_topic.strip():
            full_user_text = f"【本群主题】: {group_topic.strip()}\n{summary_text}"

        # All attempts from both providers share a single concurrency gate.
        async with self.sem:
            primary = self.client
            backup = self.backup if self.backup_enabled and self.is_configured else None
            if primary is None:
                raise RuntimeError("AI 客户端当前未配置")
            now = time.monotonic()
            primary_probe = bool(backup and self._primary_until and now >= self._primary_until
                                 and not self._primary_probe_busy)
            use_primary = not backup or (
                now >= self._primary_until and not self._primary_probe_busy)
            if primary_probe:
                self._primary_probe_busy = True
            # Primary recovery uses one actual request, not separate billable probes.
            try:
                if use_primary:
                    try:
                        result = await self._classify_backend(
                            self, full_user_text, image_data_url, allow_vision, chat_id,
                            retries=0 if backup else 1)
                        if self.client is primary:
                            self._primary_until = 0.0
                            self.last_route = "primary"
                        return result
                    except (AIContradiction, AIBudgetExceeded, AIReviewPolicyChanged):
                        # Contradictions must go to human review, never switch models or carrier.
                        raise
                    except Exception as exc:
                        if not backup or not self.backup_enabled or self.backup is not backup or self.client is not primary:
                            raise
                        self._primary_until = time.monotonic() + self._cooldown(exc)
                        logger.warning("主模型暂不可用（%s），按主人授权切换备用模型", format_safe_llm_error(exc))
                if not backup or self.backup is not backup or not self.backup_enabled or self.client is not primary:
                    raise RuntimeError("模型设置已变更")
                if self._backup_until > time.monotonic():
                    raise RuntimeError("备用模型暂不可用（冷却中）")
                try:
                    result = await self._classify_backend(
                        backup, full_user_text, image_data_url, allow_vision, chat_id, retries=0)
                    self.last_route = "backup"
                    return result
                except (AIContradiction, AIBudgetExceeded, AIReviewPolicyChanged):
                    raise
                except Exception as exc:
                    self._backup_until = time.monotonic() + self._cooldown(exc)
                    raise
            finally:
                if primary_probe:
                    self._primary_probe_busy = False

    @staticmethod
    def _cooldown(exc):
        # Auth/balance/rate-limit failures should not be hammered on every message.
        code = getattr(exc, "status_code", None)
        return 300 if isinstance(code, int) and 400 <= code < 500 else 60

    def _assert_vision_permission(self, chat_id):
        if chat_id is not None and self.vision_permission is not None:
            try:
                allowed = self.vision_permission(chat_id)
            except sqlite3.Error as exc:
                raise AIReviewPolicyChanged("无法核实本群识图授权") from exc
            if not allowed:
                raise AIReviewPolicyChanged("本群识图授权已关闭；停止本次带图审核")

    async def _classify_backend(self, backend, full_user_text, image_data_url, allow_vision,
                                chat_id, *, retries):
        if image_data_url and allow_vision:
            self._assert_vision_permission(chat_id)
        use_vision = bool(image_data_url and allow_vision and backend.vision_supported)
        def payload(vision):
            transport = ("【本次实际发送】：包含图像附件。"
                         if vision else "【本次实际发送】：仅文字，无图像附件。")
            text = transport + "\n" + full_user_text
            user = ([{"type": "text", "text": text},
                     {"type":"image_url", "image_url":{"url":image_data_url}}]
                    if vision else text)
            return [{"role":"system", "content":SYSTEM_PROMPT}, {"role":"user", "content":user}]

        try:
            decision, usage = await self._call_with_retry(payload(use_vision), retries=retries,
                                                          backend=backend, chat_id=chat_id)
        except (AIContradiction, AIBudgetExceeded, AIReviewPolicyChanged):
            raise
        except Exception as exc:
            code = getattr(exc, "status_code", None)
            if not use_vision or code in {401,402,403,429}:
                raise
            # With explicit standby enabled, a primary transport/outage error
            # routes to standby rather than charging additional primary text retries.
            if self.backup_enabled and self.backup and code not in {400,415,422}:
                raise
            logger.warning("多模态识图调用失败（%s），自动降级为纯文本审核本次消息",
                           format_safe_llm_error(exc))
            use_vision = False
            decision, usage = await self._call_with_retry(payload(False), retries=0,
                                                          backend=backend, chat_id=chat_id)
        label, score, reason = decision
        p_tok, c_tok, hit_tok = usage
        return SpamVerdict(label, score, reason, use_vision, p_tok, c_tok, hit_tok,
                           provider_route="primary" if backend is self else "backup")

    async def _call_with_retry(
        self, messages: list[dict[str, Any]], retries: int = 1, *, backend=None,
        chat_id: int | None = None,
    ) -> tuple[tuple[bool, int, str], tuple[int, int, int]]:
        backend = backend or self
        client = backend.client
        model = backend.model
        if client is None or not model:
            raise RuntimeError("AI 客户端当前未配置")
        includes_image = any(isinstance(msg["content"], list) and any(
            item.get("type") == "image_url" for item in msg["content"]) for msg in messages)
        saw_conflict = False
        attempt = 0
        # A single contradictory verdict gets one identical retry even during a recovery
        # probe or on standby. If it remains contradictory/unavailable, fail closed.
        while True:
            try:
                if backend.client is not client or (
                    backend is not self and (self.backup is not backend or not self.backup_enabled)
                ):
                    raise RuntimeError("AI 设置已变更")
                if includes_image:
                    self._assert_vision_permission(chat_id)
                resp,usage = await self._request(client,model,messages,chat_id)
                if includes_image:
                    self._assert_vision_permission(chat_id)
                if backend.client is not client or (
                    backend is not self and (self.backup is not backend or not self.backup_enabled)
                ):
                    raise RuntimeError("AI 设置已变更")
                content = (resp.choices[0].message.content or "") if resp.choices else ""
                return parse_verdict_json(content), usage
            except AIReviewPolicyChanged:
                raise
            except AIContradiction as exc:
                if saw_conflict:
                    raise
                saw_conflict = True
            except Exception as exc:
                if saw_conflict:
                    raise AIContradiction("矛盾裁决复核未通过") from exc
                if isinstance(exc, AIBudgetExceeded):
                    raise
                status = getattr(exc, "status_code", None)
                if isinstance(status, int) and 400 <= status < 500:
                    raise
                if attempt >= retries:
                    raise
            attempt += 1
            await asyncio.sleep(0.5 * attempt)
