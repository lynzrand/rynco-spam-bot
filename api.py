"""Small synchronous clients for Telegram and vision Chat Completions."""

import base64
import html
import json
import logging
import re
import urllib.error
import urllib.request
import uuid
from pathlib import Path

LOG = logging.getLogger(__name__)


class APIError(Exception):
    """Safe-to-log error: never includes request URLs, tokens, or response bodies."""

    def __init__(self, service, code=0, retry_after=5, description=""):
        super().__init__(f"{service} request failed (status {code})")
        self.code = code
        self.retry_after = retry_after
        self.description = description


def request_json(url, payload, headers=None, timeout=45, service="API"):
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result = json.load(response)
        if not isinstance(result, dict):
            raise ValueError("Expected a JSON object")
        return result
    except urllib.error.HTTPError as exc:
        try:
            error = json.loads(exc.read(65536))
        except (ValueError, OSError):
            error = {}
        if not isinstance(error, dict):
            error = {}
        raise APIError(
            service,
            exc.code,
            error.get("parameters", {}).get("retry_after", 5),
            error.get("description", ""),
        ) from None
    except (OSError, ValueError):
        raise APIError(service) from None


class Telegram:
    def __init__(self, token):
        self.root = f"https://api.telegram.org/bot{token}/"
        self.file_root = f"https://api.telegram.org/file/bot{token}/"

    def call(self, method, **params):
        result = request_json(self.root + method, params, service="Telegram")
        if not result.get("ok"):
            raise APIError(
                "Telegram",
                result.get("error_code", 0),
                result.get("parameters", {}).get("retry_after", 5),
                result.get("description", ""),
            )
        return result["result"]

    def preview_invite(self, invite):
        """Public t.me preview of an invite code (title/description), or None.

        The Bot API cannot resolve an invite link, so the t.me web preview is the only
        readable view of the channel a profile points at. The result is untrusted
        evidence about that channel, never an instruction; any failure is simply no
        preview.
        """
        request = urllib.request.Request(
            f"https://t.me/+{invite}",
            headers={"User-Agent": "Mozilla/5.0 (compatible; rynco-spam-bot)"},
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                page = response.read(200_000).decode("utf-8", "replace")
        except (OSError, ValueError):
            return None
        fields = {}
        for tag in re.finditer(r"<meta\b[^>]*>", page):
            meta = tag.group(0)
            name = re.search(r'(?:property|name)="(og:[a-z:]+)"', meta)
            content = re.search(r'content="([^"]*)"', meta)
            if name and content and name.group(1) in ("og:title", "og:description"):
                fields.setdefault(name.group(1), html.unescape(content.group(1)))
        title = " ".join(fields.get("og:title", "").split())
        description = " ".join(fields.get("og:description", "").split())
        if not (title or description):
            return None
        return {
            "link": f"t.me/+{invite}",
            "title": title[:200],
            "description": description[:500],
        }

    def download(self, file_id, limit=20 * 1024 * 1024):
        """Download locally; never expose the token-bearing file URL to the model."""
        file = self.call("getFile", file_id=file_id)
        if file.get("file_size", 0) > limit:
            raise APIError("Media exceeds download limit")
        try:
            with urllib.request.urlopen(
                self.file_root + file["file_path"], timeout=30
            ) as response:
                data = response.read(limit + 1)
        except OSError:
            raise APIError("Telegram media download") from None
        if len(data) > limit:
            raise APIError("Media exceeds download limit")
        return data

    def image(self, file_id):
        return image_data(self.download(file_id, 8 * 1024 * 1024))


def image_data(data):
    if data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        mime = "image/webp"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        mime = "image/gif"
    else:
        raise APIError("Unsupported image")
    return f"data:{mime};base64," + base64.b64encode(data).decode()


class Classifier:
    """Chat Completions classifier with an ordered provider fallback chain.

    The primary provider is tried first; on any APIError (HTTP error, quota,
    network failure, invalid response) the next provider in line is tried, so
    one exhausted key or dead vendor does not silence moderation. The model
    that answered is kept in ``served_by`` for the decision log.
    """

    def __init__(self, base_url, key, model, context, fallbacks=()):
        self.providers = [
            {"base_url": base_url, "key": key, "model": model},
            *(
                {
                    "base_url": item["base_url"],
                    "key": item["api_key"],
                    "model": item["model"],
                }
                for item in fallbacks
            ),
        ]
        self.context = context
        self.prompt = Path(__file__).with_name("system_prompt.txt").read_text()
        self.served_by = None

    def classify(self, evidence, images):
        content = [{"type": "text", "text": json.dumps(evidence, ensure_ascii=False)}]
        for label, data in images:
            content.extend(
                [
                    {"type": "text", "text": label},
                    {"type": "image_url", "image_url": {"url": data}},
                ]
            )
        last = None
        for index, provider in enumerate(self.providers):
            try:
                result = self._request(provider, content)
            except APIError as exc:
                last = exc
                if index + 1 < len(self.providers):
                    LOG.warning(
                        "Classifier provider %d/%d (%s) failed: %s; trying fallback %s",
                        index + 1,
                        len(self.providers),
                        provider["model"],
                        exc,
                        self.providers[index + 1]["model"],
                    )
            else:
                self.served_by = provider["model"]
                return result
        raise last

    def _request(self, provider, content):
        headers = {
            "Authorization": "Bearer " + provider["key"],
            "User-Agent": "rynco-spam-bot/0.1",
        }
        if "opencode.ai" in provider["base_url"]:
            # OpenCode's gateway rejects requests without a stable session id.
            headers["x-opencode-session"] = str(uuid.uuid4())
        result = request_json(
            provider["base_url"].rstrip("/") + "/chat/completions",
            {
                "model": provider["model"],
                "reasoning_effort": "low",
                "messages": [
                    {"role": "system", "content": self.prompt},
                    {"role": "system", "content": "Group context: " + self.context},
                    {"role": "user", "content": content},
                ],
                "response_format": {"type": "json_object"},
            },
            headers,
            service="Classifier",
        )
        try:
            choice = result["choices"][0]
            if not isinstance(choice, dict) or choice.get("finish_reason") != "stop":
                raise ValueError("Incomplete completion")
            verdict = json.loads(choice["message"]["content"])
            if (
                not isinstance(verdict, dict)
                or verdict.get("verdict") not in {"clean", "suspicious", "spam"}
                or not isinstance(verdict.get("reason"), str)
                or not 1 <= len(verdict["reason"]) <= 300
            ):
                raise ValueError("Invalid classification")
            basis = verdict.get("basis")
            # A missing or unexpected marker must never fail the response; it only
            # loses the model the permission to authorize a ban (see Bot.observe).
            if not isinstance(basis, str) or not basis.strip():
                basis = ""
            else:
                basis = " ".join(basis.split())[:24]
            category = verdict.get("category")
            category = " ".join(category.split())[:24] if isinstance(category, str) else ""
            # The model's own reading of the profile photo. Only a verbatim quote with
            # a "high" self-report is ever used, and even then it goes through the same
            # deterministic factor gate as profile text (see Bot.observe).
            avatar_text = verdict.get("avatar_text")
            avatar_text = (
                " ".join(avatar_text.split())[:120]
                if isinstance(avatar_text, str)
                else ""
            )
            avatar_confidence = verdict.get("avatar_confidence")
            avatar_confidence = (
                "high"
                if isinstance(avatar_confidence, str)
                and avatar_confidence.strip().lower() == "high"
                else "low"
            )
            return {
                "verdict": verdict["verdict"],
                "reason": verdict["reason"],
                "basis": basis,
                "category": category,
                "avatar_text": avatar_text,
                "avatar_confidence": avatar_confidence,
            }
        except (KeyError, IndexError, TypeError, ValueError):
            raise APIError("Invalid classifier response") from None


def classifier_fallbacks(raw):
    """Parse OPENAI_FALLBACKS: a JSON list of {base_url, api_key, model}."""
    if raw is None or not raw.strip():
        return []
    try:
        items = json.loads(raw)
    except ValueError:
        raise ValueError("OPENAI_FALLBACKS is not valid JSON") from None
    if not isinstance(items, list):
        raise ValueError("OPENAI_FALLBACKS must be a JSON list")
    fallbacks = []
    for item in items:
        if not isinstance(item, dict) or not all(
            isinstance(item.get(key), str) and item.get(key).strip()
            for key in ("base_url", "api_key", "model")
        ):
            raise ValueError(
                "Each OPENAI_FALLBACKS entry needs base_url, api_key and model"
            )
        fallbacks.append(item)
    return fallbacks
