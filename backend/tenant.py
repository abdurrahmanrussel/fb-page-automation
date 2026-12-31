"""
Tenant loader for the multi-tenant Facebook automation backend.

Each tenant is a YAML file in ./tenants/*.yaml. A Tenant object holds all
business-specific data (prompts, schedule, catalogue) and resolves Facebook
page credentials from environment variables (namespaced per tenant).

Groq API keys are shared globally (GROQ_API_KEY .. GROQ_API_KEY5) unless a
tenant defines its own `groq_keys_env` list.
"""
from __future__ import annotations

import glob
import logging
import os
from dataclasses import dataclass, field
from typing import Optional

import re

import yaml
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

TENANTS_DIR = os.path.join(os.path.dirname(__file__), "tenants")


def _env(name: Optional[str]) -> str:
    """Resolve an environment variable name to its value (empty string if unset)."""
    if not name:
        return ""
    return os.getenv(name, "")


def _parse_hhmm(value, source="") -> str:
    """Return "HH:MM" or "" (off). Unquoted 06:00 in YAML arrives as the int
    360 (sexagesimal), so accept that too; anything invalid is logged and
    turned off instead of crashing the bot loop."""
    if value is None or value == "":
        return ""
    if isinstance(value, int) and 0 <= value < 24 * 60:
        return f"{value // 60:02d}:{value % 60:02d}"
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(value))
    if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
        return f"{int(m.group(1)):02d}:{m.group(2)}"
    logging.getLogger(__name__).error(
        "Invalid morning_post %r in %s — morning slot disabled.", value, source)
    return ""


@dataclass
class Tenant:
    """A single Facebook page/client configuration."""

    slug: str
    name: str
    raw: dict

    # Master on/off switch — set `enabled: false` in a tenant YAML to pause
    # that page without deleting its config or credentials.
    enabled: bool = True

    # Facebook credentials (resolved from env)
    page_id: str = ""
    page_access_token: str = ""
    app_id: str = ""
    app_secret: str = ""
    verify_token: str = ""

    # Instagram cross-posting (optional)
    instagram_enabled: bool = False
    instagram_user_id: str = ""

    # Threads cross-posting (optional). Uses a SEPARATE Threads access token
    # (graph.threads.com), unlike Instagram which reuses the FB page token.
    threads_enabled: bool = False
    threads_user_id: str = ""
    threads_access_token: str = ""

    # YouTube cross-posting (optional). Uses the YouTube Data API v3 with a
    # one-time OAuth refresh token (obtained locally via youtube_oauth.py). The
    # google-auth library refreshes the 1-hour access tokens from that refresh
    # token automatically — no browser is ever needed in production.
    youtube_enabled: bool = False
    youtube_client_id: str = ""
    youtube_client_secret: str = ""
    youtube_refresh_token: str = ""
    # Shorts metadata: tags sent with every upload, and hashtags added to the
    # end of the description when the caption doesn't already have them.
    youtube_tags: list = field(default_factory=list)
    youtube_hashtags: str = ""

    # TikTok cross-posting (optional), sent through Buffer: TikTok keeps posts
    # private when they come from an API app it hasn't audited.
    tiktok_enabled: bool = False
    buffer_api_key: str = ""
    buffer_organization_id: str = ""
    buffer_tiktok_channel_id: str = ""

    # Share each video post as a Facebook and Instagram Story too.
    stories_enabled: bool = False

    # Google Sheets content queue
    google_script_url: str = ""
    # Live operator pricing sheet (public CSV export, no auth) — injected as
    # extra AI context per reply for reseller tenants. Not a secret, kept in
    # the yaml directly rather than an env var.
    pricing_sheet_url: str = ""
    # Public product catalogue CSV (Meta catalog export). Its product list is
    # given to the AI for every comment and inbox reply (see catalog.py).
    catalog_url: str = ""
    # Check each AI reply once more (spelling, facts, tone) before sending.
    review_replies: bool = False
    # Answer Messenger inbox messages. Off: the bot never reads or answers the
    # inbox; comment replies and posts are not affected.
    inbox_replies: bool = True

    # Business identity
    contact_number: str = ""
    email: str = ""
    location: str = ""
    website: str = ""
    payment: str = ""

    # Schedule
    auto_posts: list = field(default_factory=list)
    # Optional daily morning video slot ("HH:MM" BD time). Posts today's row
    # from the Sheet's "Morning" tab (filled by the separate daily-calendar
    # service). Empty = off. Independent of auto_posts and its queue.
    morning_post: str = ""
    # If set, must be same length as auto_posts — pairs each slot with a fixed
    # topic; the AI generates the caption at post time, no queue/script needed.
    post_topics: list = field(default_factory=list)

    # AI settings
    model: str = "llama-3.3-70b-versatile"
    comment_max_tokens: int = 100
    inbox_max_tokens: int = 500
    temperature: float = 0.7
    groq_keys: list = field(default_factory=list)

    # Behaviour content
    list_response: str = ""
    list_keywords: list = field(default_factory=list)
    base_prompt: str = ""
    comment_prompt: str = ""
    post_prompt: str = ""
    emotional_prompt: str = ""
    viral_prompt: str = ""
    full_list_prompt: str = ""
    story_prompt: str = ""
    # Parallel to auto_posts: [{kind: "operator", topic, static} | {kind: "emotional", topic}]
    post_plan: list = field(default_factory=list)
    comment_suffix: str = ""
    comment_fallback: str = ""
    inbox_fallback: str = ""
    voice_message_reply: str = "ভয়েস মেসেজ পড়তে পারি না। দয়া করে টেক্সটে লিখুন। 🙏"

    @property
    def is_configured(self) -> bool:
        """True when this tenant has the minimum credentials to run."""
        return bool(self.page_id and self.page_access_token)

    @classmethod
    def from_dict(cls, data: dict) -> "Tenant":
        ai = data.get("ai", {}) or {}

        # Resolve groq keys: per-tenant list, else fall back to global keys
        groq_env_names = data.get("groq_keys_env") or []
        if groq_env_names:
            groq_keys = [k for k in (_env(n) for n in groq_env_names) if k]
        else:
            groq_keys = [
                os.getenv(f"GROQ_API_KEY{i if i > 1 else ''}", "")
                for i in range(1, 6)
            ]
            groq_keys = [k for k in groq_keys if k]

        t = cls(
            slug=data.get("slug", "unknown"),
            name=data.get("name", "Unknown"),
            raw=data,
            enabled=data.get("enabled", True),
            page_id=_env(data.get("page_id_env")),
            page_access_token=_env(data.get("page_access_token_env")),
            app_id=_env(data.get("app_id_env")),
            app_secret=_env(data.get("app_secret_env")),
            verify_token=_env(data.get("verify_token_env")),
            google_script_url=_env(data.get("google_script_url_env")),
            instagram_enabled=data.get("instagram_enabled", False),
            instagram_user_id=_env(data.get("instagram_user_id_env")),
            threads_enabled=data.get("threads_enabled", False),
            threads_user_id=_env(data.get("threads_user_id_env")),
            threads_access_token=_env(data.get("threads_access_token_env")),
            youtube_enabled=data.get("youtube_enabled", False),
            youtube_client_id=_env(data.get("youtube_client_id_env")),
            youtube_client_secret=_env(data.get("youtube_client_secret_env")),
            youtube_refresh_token=_env(data.get("youtube_refresh_token_env")),
            youtube_tags=data.get("youtube_tags", []) or [],
            youtube_hashtags=data.get("youtube_hashtags", "") or "",
            tiktok_enabled=data.get("tiktok_enabled", False),
            stories_enabled=data.get("stories_enabled", False),
            buffer_api_key=_env(data.get("buffer_api_key_env")),
            buffer_organization_id=data.get("buffer_organization_id", ""),
            buffer_tiktok_channel_id=data.get("buffer_tiktok_channel_id", ""),
            pricing_sheet_url=data.get("pricing_sheet_url", ""),
            catalog_url=data.get("catalog_url", ""),
            review_replies=bool(data.get("review_replies", False)),
            inbox_replies=bool(data.get("inbox_replies", True)),
            contact_number=data.get("contact_number", ""),
            email=data.get("email", ""),
            location=data.get("location", ""),
            website=data.get("website", ""),
            payment=data.get("payment", ""),
            auto_posts=list(data.get("auto_posts", [])),
            morning_post=_parse_hhmm(data.get("morning_post"), data.get("slug", "")),
            post_topics=list(data.get("post_topics", [])),
            model=ai.get("model", "llama-3.3-70b-versatile"),
            comment_max_tokens=int(ai.get("comment_max_tokens", 100)),
            inbox_max_tokens=int(ai.get("inbox_max_tokens", 500)),
            temperature=float(ai.get("temperature", 0.7)),
            groq_keys=groq_keys,
            list_response=data.get("list_response", ""),
            list_keywords=list(data.get("list_keywords", [])),
            base_prompt=data.get("base_prompt", ""),
            comment_prompt=data.get("comment_prompt", ""),
            post_prompt=data.get("post_prompt", ""),
            emotional_prompt=data.get("emotional_prompt", ""),
            viral_prompt=data.get("viral_prompt", ""),
            full_list_prompt=data.get("full_list_prompt", ""),
            story_prompt=data.get("story_prompt", ""),
            post_plan=list(data.get("post_plan", [])),
            comment_suffix=data.get("comment_suffix", ""),
            comment_fallback=data.get("comment_fallback", ""),
            inbox_fallback=data.get("inbox_fallback", ""),
            voice_message_reply=data.get(
                "voice_message_reply",
                "ভয়েস মেসেজ পড়তে পারি না। দয়া করে টেক্সটে লিখুন। 🙏",
            ),
        )
        return t

    def is_list_request(self, text: str) -> bool:
        text_lower = text.lower()
        return any(kw in text_lower for kw in self.list_keywords)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Tenant {self.slug} ({self.name}) configured={self.is_configured}>"


def load_all_tenants() -> list[Tenant]:
    """Load every YAML in ./tenants/, sorted by slug for deterministic ordering."""
    tenants: list[Tenant] = []
    for path in sorted(glob.glob(os.path.join(TENANTS_DIR, "*.yaml"))):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f)
            if not data:
                continue
            t = Tenant.from_dict(data)
            if not t.enabled:
                logger.info("Skipping tenant %s — disabled (enabled: false).", t.slug)
                continue
            if t.is_configured:
                tenants.append(t)
                logger.info("Loaded tenant: %s (%s)", t.slug, t.name)
            else:
                logger.warning(
                    "Skipping tenant %s — missing PAGE_ID or PAGE_ACCESS_TOKEN env vars.",
                    t.slug,
                )
        except Exception as e:
            logger.error("Failed to load tenant config %s: %s", path, e)
    return tenants


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    for t in load_all_tenants():
        print(t)