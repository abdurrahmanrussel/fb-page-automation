"""
Per-tenant Facebook poller.

One TenantBot instance handles a single Facebook page: polls comments and
inbox every `POLL_INTERVAL` seconds and runs the tenant's auto-post schedule.
Multiple TenantBot instances run in parallel threads (see server.py) so one
hosting can serve many pages.
"""
from __future__ import annotations

import base64
import logging
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timezone, timedelta


import requests
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaInMemoryUpload

import memory
from ai_engine import TenantAI
from catalog import catalog_context
from pricing import detect_operators, fetch_pricing, format_pricing_context, is_pricing_relevant
from tenant import Tenant

memory.init_db()

logger = logging.getLogger(__name__)

GRAPH = "https://graph.facebook.com/v25.0"
# The Reels AI label (is_ai_generated) is documented for v27.0.
GRAPH_REELS = "https://graph.facebook.com/v27.0"
REELS_UPLOAD = "https://rupload.facebook.com/video-upload/v27.0"
# TikTok (through Buffer) takes no cover image, only a frame of the video:
# the frame this many milliseconds in becomes the cover.
TIKTOK_COVER_MS = 1070
THREADS = "https://graph.threads.com/v1.0"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
BUFFER_API = "https://api.buffer.com"
BUFFER_UPLOADS = "https://uploads.buffer.com/uploads/url"
POLL_INTERVAL = 5  # seconds
COMMENT_WINDOW = timedelta(hours=24)  # answer comments written this recently
POST_WINDOW = timedelta(days=7)  # ...on posts published this recently
COMMENT_CHECK_SEC = 30  # comments are checked less often than the inbox
BD_TZ = timedelta(hours=6)  # Bangladesh = UTC+6

_BN_DIGITS = str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")
_BN_MONTHS = [
    "জানুয়ারি", "ফেব্রুয়ারি", "মার্চ", "এপ্রিল", "মে", "জুন",
    "জুলাই", "আগস্ট", "সেপ্টেম্বর", "অক্টোবর", "নভেম্বর", "ডিসেম্বর",
]
_OPERATOR_LABELS = {
    "grameenphone": "Grameenphone (GP)",
    "banglalink": "Banglalink",
    "robi": "Robi",
    "airtel": "Airtel",
    "ryze": "Ryze",
}


def _bangla_date(dt) -> str:
    day = str(dt.day).translate(_BN_DIGITS)
    month = _BN_MONTHS[dt.month - 1]
    year = str(dt.year).translate(_BN_DIGITS)
    return f"{day} {month}, {year}"


def _fix_image_url(url: str) -> str:
    """Convert Google Drive share links to direct download URLs."""
    if not url:
        return url
    match = re.search(r"/d/([a-zA-Z0-9_-]+)", url)
    if match:
        return f"https://drive.google.com/uc?export=download&id={match.group(1)}"
    return url


def _download_image(url: str) -> bytes:
    """Download a thumbnail image; return b"" when it isn't an image."""
    resp = requests.get(url, timeout=60)
    resp.raise_for_status()
    if not resp.headers.get("Content-Type", "").startswith("image/"):
        return b""
    return resp.content


class TenantBot:
    """Polling-based Facebook auto-reply + auto-post bot for one tenant."""

    def __init__(self, tenant: Tenant):
        self.t = tenant
        self.ai = TenantAI(tenant)
        self.slug = tenant.slug

        # Schedule state
        self._posted_today: set = set()
        self._last_post_date = None

        # Morning video slot state (see check_morning_post)
        self._morning_done_date = None
        self._morning_next_check = 0.0
        self._morning_running = False

        # Reply tracking — preloaded from sqlite so a restart mid-conversation
        # can't cause a double-reply (previously in-memory only, reset on
        # every restart, relying solely on the startup backlog-seed pass).
        self.replied_comments: set = memory.load_replied_ids(self.slug, "comment")
        self.replied_messages: set = memory.load_replied_ids(self.slug, "message")

        self._stop = False
        self._next_comment_check = 0.0
        self._own_comment_ids: set = set()   # replies/first comments we posted
        self._comment_failures: dict = {}    # comment id -> failed reply attempts

        # Instagram user ID cache (resolved from FB page on first use)
        self._ig_user_id: str = ""

        # YouTube OAuth credentials cache. Built lazily from the stored refresh
        # token (access tokens live ~1 hour and are refreshed automatically by
        # the google-auth library).
        self._yt_creds: Credentials | None = None

    # ── Logging helpers ────────────────────────────────────────────────────────

    def _log(self, level, msg, *args):
        getattr(logger, level)("[%s] " + msg, self.slug, *args)

    def _pricing_context_for(self, text: str) -> str:
        """Only attach the live pricing sheet when the message is actually
        about pricing, and only the named operator(s) — not all 5 every
        time. format_pricing_context() ships ~12-13KB of Bangla text; most
        comments/messages aren't pricing questions at all, so this was
        pure waste on every single reply for the 3 reseller tenants."""
        products = catalog_context(self.t.catalog_url)
        if not self.t.pricing_sheet_url or not is_pricing_relevant(text):
            return products
        operators = detect_operators(text)
        pricing = format_pricing_context(self.t.pricing_sheet_url, operators or None)
        return "\n\n".join(p for p in (pricing, products) if p)

    # ── Comment polling ────────────────────────────────────────────────────────

    def _get_recent_posts(self):
        """Page posts from the last POST_WINDOW, each with its comment
        threads (top-level comments and their replies), in one request."""
        since = int((datetime.now(timezone.utc) - POST_WINDOW).timestamp())
        resp = requests.get(
            f"{GRAPH}/{self.t.page_id}/posts",
            params={
                "access_token": self.t.page_access_token,
                "since": since,
                "limit": 70,
                "fields": "id,message,story,created_time,"
                          "comments.filter(toplevel).limit(100){id,from,message,created_time,"
                          "comments.limit(50){id,from,message,created_time}}",
            },
            timeout=30,
        )
        if not resp.ok:
            self._log("error", "Failed to fetch posts: %s", resp.text[:300])
            return []
        return resp.json().get("data", [])

    def _reply_to_comment(self, comment_id, message):
        resp = requests.post(
            f"{GRAPH}/{comment_id}/comments",
            data={"message": message, "access_token": self.t.page_access_token},
            timeout=15,
        )
        if resp.ok:
            self._own_comment_ids.add(resp.json().get("id", ""))
            self._log("info", "Replied to comment %s", comment_id)
            return True
        self._log("error", "Failed comment reply %s: %s", comment_id, resp.text[:300])
        return False

    def _reply_to_ig_comment(self, comment_id, message):
        resp = requests.post(
            f"{GRAPH}/{comment_id}/replies",
            data={"message": message, "access_token": self.t.page_access_token},
            timeout=15,
        )
        if resp.ok:
            self._own_comment_ids.add(resp.json().get("id", ""))
            self._log("info", "Replied to Instagram comment %s", comment_id)
            return True
        self._log("error", "Failed Instagram comment reply %s: %s", comment_id, resp.text[:300])
        return False

    @staticmethod
    def _last_unanswered(thread, is_own):
        """The newest comment in a thread, if it isn't ours. A thread whose
        newest item is our own reply is already answered. Checking the page
        itself (not only local memory) means comments that arrived while the
        bot was restarting still get answered."""
        items = sorted(thread, key=lambda c: c.get("created_time") or c.get("timestamp") or "")
        if not items or is_own(items[-1]):
            return None
        return items[-1]

    def _is_ours(self, comment):
        """A comment this bot posted since it started (reply or first comment)."""
        return comment.get("id") in self._own_comment_ids

    def _answer_comment(self, comment, thread_id, post_text, platform):
        cid = comment["id"]
        if cid in self.replied_comments:
            return
        created = comment.get("created_time") or comment.get("timestamp") or ""
        try:
            if datetime.strptime(created, "%Y-%m-%dT%H:%M:%S%z") < datetime.now(timezone.utc) - COMMENT_WINDOW:
                return
        except ValueError:
            return
        self.replied_comments.add(cid)
        memory.mark_replied(self.slug, "comment", cid)
        text = (comment.get("message") or comment.get("text") or "").strip()
        if not text:
            # Photo, sticker or GIF only: nothing we can read, so stay silent.
            self._log("info", "Skipping %s comment %s — no text", platform, cid)
            return
        ai_reply = self.ai.generate_comment_reply(text, post_text, self._pricing_context_for(text))
        if ai_reply.strip() == "NO_REPLY_NEEDED":
            self._log("info", "Skipping %s comment %s — no reply needed", platform, cid)
            return
        # Reply on the top-level comment, so the answer stays in its thread.
        try:
            if platform == "instagram":
                ok = self._reply_to_ig_comment(thread_id, ai_reply + self.t.comment_suffix)
            else:
                ok = self._reply_to_comment(thread_id, ai_reply + self.t.comment_suffix)
        except Exception as e:
            self._log("error", "Comment reply %s error: %s", cid, type(e).__name__)
            ok = False
        if not ok:
            # Try again on a later check, at most 3 times in all.
            self._comment_failures[cid] = self._comment_failures.get(cid, 0) + 1
            if self._comment_failures[cid] < 3:
                self.replied_comments.discard(cid)

    def check_comments(self):
        """Answer comments from the last COMMENT_WINDOW on Facebook (and
        Instagram) posts from the last POST_WINDOW. Runs every
        COMMENT_CHECK_SEC, not on every 5s poll."""
        if time.time() < self._next_comment_check:
            return
        self._next_comment_check = time.time() + COMMENT_CHECK_SEC

        def is_page(c):
            return (c.get("from") or {}).get("id") == self.t.page_id or self._is_ours(c)

        for post in self._get_recent_posts():
            post_text = post.get("message") or post.get("story") or ""
            for top in (post.get("comments") or {}).get("data", []):
                replies = (top.get("comments") or {}).get("data", [])
                last = self._last_unanswered([top, *replies], is_page)
                if last:
                    self._answer_comment(last, top["id"], post_text, "facebook")

        if self.t.instagram_enabled:
            try:
                self._check_instagram_comments()
            except Exception as e:
                self._log("error", "Instagram comment check error: %s", type(e).__name__)

    def _check_instagram_comments(self):
        ig_id = self.t.instagram_user_id or self._get_instagram_user_id()
        if not ig_id:
            return
        resp = requests.get(
            f"{GRAPH}/{ig_id}/media",
            params={
                "access_token": self.t.page_access_token,
                "limit": 60,
                "fields": "id,caption,timestamp,username,"
                          "comments.limit(100){id,text,from,username,timestamp,"
                          "replies.limit(50){id,text,from,username,timestamp}}",
            },
            timeout=30,
        )
        if not resp.ok:
            self._log("error", "Failed to fetch Instagram comments: %s", resp.text[:300])
            return
        cutoff = (datetime.now(timezone.utc) - POST_WINDOW).strftime("%Y-%m-%dT%H:%M:%S")
        for media in resp.json().get("data", []):
            if (media.get("timestamp") or "") < cutoff:
                continue
            own_name = media.get("username") or ""

            def is_own(c, own_name=own_name):
                return ((c.get("from") or {}).get("id") == ig_id
                        or (own_name and c.get("username") == own_name)
                        or self._is_ours(c))

            for top in (media.get("comments") or {}).get("data", []):
                replies = (top.get("replies") or {}).get("data", [])
                last = self._last_unanswered([top, *replies], is_own)
                if last:
                    self._answer_comment(last, top["id"], media.get("caption") or "", "instagram")

    # ── Messenger polling ──────────────────────────────────────────────────────

    def _download_attachment(self, url: str) -> bytes | None:
        try:
            resp = requests.get(url, timeout=20)
            if resp.ok:
                return resp.content
            self._log("warning", "Attachment download failed (%s): %s", resp.status_code, url[:80])
        except Exception as e:
            self._log("warning", "Attachment download error: %s", e)
        return None

    def _send_message(self, recipient_id, message):
        resp = requests.post(
            f"{GRAPH}/me/messages",
            json={
                "recipient": {"id": recipient_id},
                "message": {"text": message},
            },
            params={"access_token": self.t.page_access_token},
            timeout=10,
        )
        if resp.ok:
            self._log("info", "Sent DM to %s", recipient_id)
        else:
            self._log("error", "Failed DM to %s: %s", recipient_id, resp.text)

    def _get_conversations(self):
        resp = requests.get(
            f"{GRAPH}/{self.t.page_id}/conversations",
            params={"access_token": self.t.page_access_token, "limit": 10},
            timeout=10,
        )
        if not resp.ok:
            self._log("warning", "Cannot fetch conversations: %s", resp.text)
            return []
        return resp.json().get("data", [])

    def _get_messages_in_conversation(self, conv_id):
        resp = requests.get(
            f"{GRAPH}/{conv_id}/messages",
            params={
                "access_token": self.t.page_access_token,
                "fields": "id,from,message,sticker,created_time,attachments",
                "limit": 10,
            },
            timeout=10,
        )
        if not resp.ok:
            return []
        return list(reversed(resp.json().get("data", [])))

    def check_inbox(self, reply=True):
        if not self.t.inbox_replies:
            return
        conversations = self._get_conversations()

        if not reply:
            for conv in conversations:
                for msg in self._get_messages_in_conversation(conv["id"]):
                    mid = msg.get("id")
                    sender_id = msg.get("from", {}).get("id", "")
                    if mid and sender_id != self.t.page_id:
                        self.replied_messages.add(mid)
                        memory.mark_replied(self.slug, "message", mid)
            return

        candidates = []
        conv_messages_map = {}
        for conv in conversations:
            messages = self._get_messages_in_conversation(conv["id"])
            conv_messages_map[conv["id"]] = messages

            last_msg = messages[-1] if messages else None
            if last_msg and last_msg.get("from", {}).get("id") == self.t.page_id:
                continue

            for msg in reversed(messages):
                mid = msg.get("id")
                sender_id = msg.get("from", {}).get("id", "")
                if not mid or sender_id == self.t.page_id:
                    continue
                if mid in self.replied_messages:
                    continue
                text = msg.get("message", "")
                attachments = msg.get("attachments", {}).get("data", [])
                if not text and not attachments:
                    continue
                candidates.append((msg, conv["id"]))
                break

        if not candidates:
            return

        candidates.sort(key=lambda x: x[0].get("created_time", ""), reverse=True)
        latest_user_msg, conv_id = candidates[0]
        messages = conv_messages_map[conv_id]

        mid = latest_user_msg["id"]
        sender_id = latest_user_msg.get("from", {}).get("id", "")
        self.replied_messages.add(mid)
        memory.mark_replied(self.slug, "message", mid)

        user_text = latest_user_msg.get("message", "")
        attachments = latest_user_msg.get("attachments", {}).get("data", [])

        # Facebook returns "mime_type" (e.g. "image/jpeg", "audio/mp4"), not a
        # "type" field — classify off that instead. Anything we can't read
        # (video, file, link, a voice note or image that fails) gets no reply.
        # A sticker arrives as an image attachment plus a "sticker" field.
        image_atts = []
        audio_att = None
        is_sticker = bool(latest_user_msg.get("sticker"))
        for a in attachments:
            mime = a.get("mime_type", "")
            if is_sticker:
                continue
            if mime.startswith("image/"):
                image_atts.append(a)
            elif mime.startswith("audio/") and audio_att is None:
                audio_att = a
            else:
                self._log("info", "Skipping message from %s — attachment we can't read (%s)",
                          sender_id, mime or "unknown")
                return
        if not user_text and not image_atts and not audio_att:
            self._log("info", "Skipping message from %s — sticker only", sender_id)
            return

        if audio_att:
            url = (
                audio_att.get("video_data", {}).get("url")
                or audio_att.get("image_data", {}).get("url")
                or audio_att.get("file_url")
            )
            audio_bytes = self._download_attachment(url) if url else None
            transcribed = self.ai.transcribe_audio(audio_bytes) if audio_bytes else ""
            if transcribed:
                self._log("info", "Transcribed voice message: %.60s...", transcribed)
                user_text = transcribed
            else:
                self._log("info", "Skipping message from %s — voice message not understood", sender_id)
                return

        if len(image_atts) > 3:
            self._log("info", "Skipping message from %s — too many images to read", sender_id)
            return
        descriptions = []
        for image_att in image_atts:
            url = image_att.get("image_data", {}).get("url")
            img_bytes = self._download_attachment(url) if url else None
            description = ""
            if img_bytes:
                b64 = base64.b64encode(img_bytes).decode()
                mime = image_att.get("mime_type", "image/jpeg")
                description = self.ai.describe_image(
                    b64,
                    mime,
                    "এটা একজন গ্রাহকের পাঠানো ছবি, কাস্টমার সার্ভিস কনভারসেশনে। ছবিতে কী "
                    "আছে সংক্ষেপে বাংলায় বর্ণনা করো (যেমন: পেমেন্ট/লেনদেনের স্ক্রিনশট, "
                    "প্রোডাক্টের ছবি, কোনো সমস্যার ছবি, স্ক্রিনশট, ইত্যাদি)। ছবিটা "
                    "পরিষ্কার বোঝা না গেলে বা কী আছে নিশ্চিত না হলে অন্য কিছু না লিখে শুধু "
                    "UNCLEAR লিখবে।",
                ).strip()
            if not description or "UNCLEAR" in description:
                self._log("info", "Skipping message from %s — image not understood", sender_id)
                return
            descriptions.append(description)
        if descriptions:
            seen = " | ".join(descriptions)
            if user_text:
                user_text = f"{user_text}\n[সাথে পাঠানো ছবিতে যা আছে: {seen}]"
            else:
                user_text = f"[গ্রাহক শুধু ছবি পাঠিয়েছেন। ছবিতে যা আছে: {seen}]"

        # Pricing/list request → raw canned response (no AI, no hallucination)
        if self.t.is_list_request(user_text):
            self._send_message(sender_id, self.t.list_response)
            return

        history = []
        for m in messages:
            if m["id"] == mid:
                break
            role = "assistant" if m.get("from", {}).get("id") == self.t.page_id else "user"
            if m.get("message"):
                history.append({"role": role, "content": m["message"]})

        # Facebook's own thread window (limit 10, sliced further to last 4 in
        # ai_engine) drops older context fast — a customer who asked about GP
        # pricing two days ago and sends one short message today may get a
        # window containing only that one message. The durable sqlite log
        # doesn't have that limit, so prefer it once it has caught up (it
        # will, after this exchange saves below); fall back to the raw FB
        # parse for a customer's very first exchange, before anything's
        # logged yet.
        db_history = memory.get_recent_history(self.slug, sender_id, limit=8)
        if len(db_history) >= len(history):
            history = db_history

        pricing_ctx = self._pricing_context_for(user_text)
        memory.save_message(self.slug, sender_id, "user", user_text)
        ai_reply = self.ai.generate_inbox_reply(user_text, history, pricing_ctx)
        if ai_reply.strip() == "NO_REPLY_NEEDED":
            self._log("info", "Skipping message from %s — no reply needed", sender_id)
            return
        self._send_message(sender_id, ai_reply)
        memory.save_message(self.slug, sender_id, "assistant", ai_reply)

    # ── Scheduled daily posts ──────────────────────────────────────────────────

    def _post_to_page(self, message: str, image_url: str = None, video_url: str = None, ai_generated: bool = True,
                      thumbnail_url: str = None):
        if video_url:
            return self._post_fb_video(message, video_url, ai_generated, thumbnail_url)
        elif image_url:
            resp = requests.post(
                f"{GRAPH}/{self.t.page_id}/photos",
                data={"url": image_url, "message": message, "access_token": self.t.page_access_token},
                timeout=15,
            )
        else:
            resp = requests.post(
                f"{GRAPH}/{self.t.page_id}/feed",
                data={"message": message, "access_token": self.t.page_access_token},
                timeout=15,
            )
        if resp.ok:
            post_id = resp.json().get("post_id") or resp.json().get("id")
            self._log("info", "Auto-post published. ID: %s", post_id)
            return str(post_id) if post_id else True
        self._log("error", "Auto-post failed: %s", resp.text)
        return False

    def _set_fb_thumbnail(self, video_id: str, thumbnail_url: str):
        """Set the reel's cover image before it is published. A failure only
        logs: the reel then goes out with Facebook's own cover."""
        try:
            image = _download_image(thumbnail_url)
            if not image:
                self._log("warning", "FB thumbnail skipped: the link is not an image.")
                return
            resp = requests.post(
                f"{GRAPH}/{video_id}/thumbnails",
                data={"is_preferred": "true", "access_token": self.t.page_access_token},
                files={"source": ("thumbnail.jpg", image, "image/jpeg")},
                timeout=60,
            )
            if resp.ok:
                self._log("info", "FB thumbnail set.")
            else:
                self._log("warning", "FB thumbnail failed: %s", resp.text[:300])
        except Exception as e:
            self._log("warning", "FB thumbnail error: %s", type(e).__name__)

    def _poll_fb_reel(self, video_id: str, max_wait: int = 300, interval: int = 10) -> str:
        """Wait for a finished reel to go live: "published", "error" or "timeout"."""
        deadline = time.time() + max_wait
        while time.time() < deadline:
            try:
                resp = requests.get(
                    f"{GRAPH_REELS}/{video_id}",
                    params={"fields": "status", "access_token": self.t.page_access_token},
                    timeout=15,
                )
                if resp.ok:
                    st = resp.json().get("status") or {}
                    phases = [st.get(k) or {} for k in ("uploading_phase", "processing_phase", "publishing_phase")]
                    if phases[2].get("status") == "complete":
                        return "published"
                    if st.get("video_status") == "error" or any(
                            ph.get("status") == "error" or ph.get("error") for ph in phases):
                        self._log("error", "FB Reel processing error: %s", st)
                        return "error"
            except Exception as e:
                self._log("warning", "FB Reel status poll error: %s", type(e).__name__)
            time.sleep(interval)
        return "timeout"

    def _post_fb_video(self, message: str, video_url: str, ai_generated: bool,
                       thumbnail_url: str = None) -> bool:
        """Publish a video to the Facebook Page as a Reel.

        Uses the Reels flow (start, upload, finish) because `is_ai_generated` is
        only accepted there, on the finish step. The bytes are uploaded directly:
        Meta refuses links to hosts whose robots.txt blocks it, as Drive's does.

        Falls back to `/{page-id}/videos` (no AI flag) only when the reel
        definitely wasn't published, so a video is never posted twice.
        """
        token = self.t.page_access_token
        edge = f"{GRAPH_REELS}/{self.t.page_id}/video_reels"
        finishing = False
        try:
            video = requests.get(video_url, timeout=120)
            video.raise_for_status()
            if not video.headers.get("Content-Type", "").startswith("video/"):
                raise RuntimeError("Drive did not return a video file")

            resp = requests.post(edge, data={"upload_phase": "start", "access_token": token}, timeout=60)
            video_id = resp.json().get("video_id") if resp.ok else None
            if not video_id:
                raise RuntimeError(f"start failed: {resp.text[:300]}")

            resp = requests.post(
                f"{REELS_UPLOAD}/{video_id}",
                headers={
                    "Authorization": f"OAuth {token}",
                    "Content-Type": "application/octet-stream",
                    "offset": "0",
                    "file_size": str(len(video.content)),
                },
                data=video.content,
                timeout=300,
            )
            if not (resp.ok and resp.json().get("success")):
                raise RuntimeError(f"upload failed: {resp.text[:300]}")

            if thumbnail_url:
                self._set_fb_thumbnail(video_id, thumbnail_url)

            finishing = True
            resp = requests.post(
                edge,
                data={
                    "upload_phase": "finish",
                    "video_id": video_id,
                    "video_state": "PUBLISHED",
                    "description": message,
                    "is_ai_generated": "true" if ai_generated else "false",
                    "access_token": token,
                },
                timeout=60,
            )
            if 400 <= resp.status_code < 500:
                finishing = False
                raise RuntimeError(f"publish failed: {resp.text[:300]}")

            state = self._poll_fb_reel(video_id)
            if state == "published":
                self._log("info", "FB Reel published (ai=%s). ID: %s", ai_generated, video_id)
                return str(video_id)
            if state == "timeout":
                self._log("warning", "FB Reel still processing after 5 minutes, check the page. ID: %s", video_id)
                return False
        except Exception as e:
            # Network errors can contain the request URL, so log only their type.
            detail = e if isinstance(e, RuntimeError) else type(e).__name__
            self._log("warning", "FB Reel error: %s", detail)
            if finishing:
                self._log("warning", "FB Reel may already be live, so not posting it again.")
                return False

        # ── Fallback: long-form videos edge (no AI flag) ───────────────────────
        self._log("info", "FB: falling back to long-form /videos edge (no AI flag).")
        try:
            resp = requests.post(
                f"{GRAPH}/{self.t.page_id}/videos",
                data={
                    "file_url": video_url,
                    "description": message,
                    "access_token": self.t.page_access_token,
                },
                timeout=60,
            )
            if resp.ok:
                vid = resp.json().get("id") or resp.json().get("post_id")
                self._log("info", "FB long-form video published. ID: %s", vid)
                return str(vid) if vid else True
            self._log("error", "FB long-form video failed: %s", resp.text)
        except Exception as e:
            self._log("error", "FB long-form video error: %s", e)
        return False

    def _poll_container(
        self,
        container_id: str,
        base_url: str,
        token: str,
        status_field: str,
        label: str,
        max_wait: int = 300,
        interval: int = 10,
    ) -> bool:
        """Wait for an async media container (IG Reel / Threads video) to finish
        processing before publishing. Returns True once status == FINISHED.

        `status_field` is `status_code` for Instagram and `status` for Threads.
        """
        deadline = time.time() + max_wait
        while time.time() < deadline:
            try:
                resp = requests.get(
                    f"{base_url}/{container_id}",
                    params={"fields": status_field, "access_token": token},
                    timeout=15,
                )
                if resp.ok:
                    body = resp.json()
                    status = body.get(status_field, "")
                    if status == "FINISHED":
                        return True
                    if status in ("ERROR", "EXPIRED"):
                        self._log("error", "%s processing %s: %s", label, status, body.get("error_message", ""))
                        return False
                    # IN_PROGRESS (or PUBLISHED before ready) → keep polling
            except Exception as e:
                self._log("warning", "%s status poll error: %s", label, e)
            time.sleep(interval)
        self._log("error", "%s processing timed out after %ss.", label, max_wait)
        return False

    def _get_instagram_user_id(self) -> str:
        """Resolve the Instagram Business Account ID linked to this FB page.
        Cached after first successful lookup."""
        if self._ig_user_id:
            return self._ig_user_id
        try:
            resp = requests.get(
                f"{GRAPH}/{self.t.page_id}",
                params={
                    "fields": "instagram_business_account",
                    "access_token": self.t.page_access_token,
                },
                timeout=10,
            )
            if resp.ok:
                ig_data = resp.json().get("instagram_business_account", {})
                ig_id = ig_data.get("id", "")
                if ig_id:
                    self._ig_user_id = ig_id
                    self._log("info", "Resolved Instagram user ID: %s", ig_id)
                    return ig_id
            self._log("warning", "No Instagram Business Account linked to page %s", self.t.page_id)
        except Exception as e:
            self._log("error", "Failed to resolve Instagram user ID: %s", e)
        return ""

    def _post_to_instagram(self, message: str, image_url: str = None, video_url: str = None, ai_generated: bool = True,
                           thumbnail_url: str = None):
        """Cross-post to Instagram. Requires media (IG has no text-only posts):
        an image becomes a single-image post, a video becomes a Reel."""
        if not image_url and not video_url:
            self._log("info", "Skipping Instagram — no media for this post.")
            return False

        ig_user_id = self.t.instagram_user_id or self._get_instagram_user_id()
        if not ig_user_id:
            self._log("warning", "Skipping Instagram — no IG Business Account found.")
            return False

        # Step 1: Create media container (REELS for video, image_url otherwise)
        try:
            data = {"caption": message, "access_token": self.t.page_access_token}
            if ai_generated:
                data["is_ai_generated"] = "true"
            if video_url:
                data["media_type"] = "REELS"
                data["video_url"] = video_url
                if thumbnail_url:
                    data["cover_url"] = thumbnail_url
            else:
                data["image_url"] = image_url
            resp = requests.post(
                f"{GRAPH}/{ig_user_id}/media",
                data=data,
                timeout=60,
            )
            if not resp.ok:
                self._log("error", "IG media creation failed: %s", resp.text)
                return False
            container_id = resp.json().get("id", "")
            if not container_id:
                self._log("error", "IG media creation returned no container ID.")
                return False
        except Exception as e:
            self._log("error", "IG media creation error: %s", e)
            return False

        # Step 2 (video only): Reels are processed async — wait for FINISHED
        if video_url:
            if not self._poll_container(container_id, GRAPH, self.t.page_access_token, "status_code", "IG reel"):
                return False

        # Step 3: Publish the media container
        try:
            resp = requests.post(
                f"{GRAPH}/{ig_user_id}/media_publish",
                data={
                    "creation_id": container_id,
                    "access_token": self.t.page_access_token,
                },
                timeout=15,
            )
            if resp.ok:
                media_id = resp.json().get("id", "")
                self._log("info", "Instagram post published. ID: %s", media_id)
                return str(media_id) if media_id else True
            else:
                self._log("error", "IG publish failed: %s", resp.text)
                return False
        except Exception as e:
            self._log("error", "IG publish error: %s", e)
            return False

    # ── Threads cross-posting ──────────────────────────────────────────────────

    def _post_to_threads(self, message: str, image_url: str = None, video_url: str = None, ai_generated: bool = True):
        """Cross-post to Threads (graph.threads.com).

        Two-step publish (mirrors Instagram's container→publish flow):
          1. POST /{threads_user_id}/threads  → create a media container
             (TEXT / IMAGE / VIDEO)
          2. POST /{threads_user_id}/threads_publish?creation_id=... → publish

        Video containers are processed async, so the container's `status` is
        polled until FINISHED before publishing. Text posts are capped at 500
        chars by the API, so the caption is truncated before sending. A single
        IMAGE/VIDEO post may carry the text as an optional caption (no carousel
        needed). Requires a separate Threads access token (not the FB page
        token) + App Review for `threads_content_publish`.
        """
        token = self.t.threads_access_token
        uid = self.t.threads_user_id
        if not token or not uid:
            self._log("warning", "Skipping Threads — no threads user ID / access token configured.")
            return False

        # Threads caps text at 500 chars (emojis counted as UTF-8 bytes).
        text = (message or "")[:500]

        # Step 1: create media container
        try:
            data = {"access_token": token}
            if ai_generated:
                data["is_made_with_ai"] = "true"
            if video_url:
                data["media_type"] = "VIDEO"
                data["video_url"] = video_url
                if text:
                    data["text"] = text
            elif image_url:
                data["media_type"] = "IMAGE"
                data["image_url"] = image_url
                if text:
                    data["text"] = text
            else:
                data["media_type"] = "TEXT"
                data["text"] = text
            resp = requests.post(f"{THREADS}/{uid}/threads", data=data, timeout=60)
            if not resp.ok:
                self._log("error", "Threads media creation failed: %s", resp.text)
                return False
            container_id = resp.json().get("id", "")
            if not container_id:
                self._log("error", "Threads media creation returned no container ID.")
                return False
        except Exception as e:
            self._log("error", "Threads media creation error: %s", e)
            return False

        # Step 2 (video only): wait for async video processing to finish
        if video_url:
            if not self._poll_container(container_id, THREADS, token, "status", "Threads video"):
                return False

        # Step 3: publish the media container
        try:
            resp = requests.post(
                f"{THREADS}/{uid}/threads_publish",
                data={"creation_id": container_id, "access_token": token},
                timeout=15,
            )
            if resp.ok:
                self._log("info", "Threads post published. ID: %s", resp.json().get("id", ""))
                return True
            self._log("error", "Threads publish failed: %s", resp.text)
            return False
        except Exception as e:
            self._log("error", "Threads publish error: %s", e)
            return False

    # ── YouTube cross-posting ───────────────────────────────────────────────────

    def _youtube_service(self):
        """Return an authenticated YouTube Data API v3 service, or None when
        YouTube credentials aren't configured.

        A `google.oauth2.credentials.Credentials` object is built once from the
        tenant's stored refresh token (env-var resolved in `Tenant`) and cached.
        The google-auth library refreshes the 1-hour access tokens from that
        refresh token automatically — no browser is ever needed in production.
        """
        if not (self.t.youtube_client_id and self.t.youtube_client_secret
                and self.t.youtube_refresh_token):
            return None
        if self._yt_creds is None:
            self._yt_creds = Credentials(
                token=None,
                refresh_token=self.t.youtube_refresh_token,
                token_uri=GOOGLE_TOKEN_URL,
                client_id=self.t.youtube_client_id,
                client_secret=self.t.youtube_client_secret,
                scopes=["https://www.googleapis.com/auth/youtube.upload"],
            )
        if not self._yt_creds.valid:
            try:
                self._yt_creds.refresh(GoogleAuthRequest())
            except Exception as e:
                self._log("error", "YouTube token refresh error: %s", e)
                return None
        return build("youtube", "v3", credentials=self._yt_creds,
                     cache_discovery=False)

    def _set_youtube_thumbnail(self, youtube, video_id: str, thumbnail_url: str):
        """Set a custom thumbnail (the channel must be phone-verified; the
        image must be JPG or PNG under 2 MB). A failure only logs."""
        try:
            image = _download_image(thumbnail_url)
            if not image:
                self._log("warning", "YouTube thumbnail skipped: the link is not an image.")
                return
            mime = "image/png" if image[:4] == b"\x89PNG" else "image/jpeg"
            youtube.thumbnails().set(
                videoId=video_id, media_body=MediaInMemoryUpload(image, mimetype=mime),
            ).execute()
            self._log("info", "YouTube thumbnail set.")
        except Exception as e:
            self._log("warning", "YouTube thumbnail failed: %s", e)

    def _post_to_youtube(self, message: str, video_url: str = None, ai_generated: bool = True,
                         thumbnail_url: str = None):
        """Cross-post a video to YouTube (YouTube Data API v3).

        Unlike FB/IG/Threads (which fetch a public file_url themselves), YouTube
        requires the actual video bytes to be uploaded, so the Drive file is
        downloaded first then uploaded via a chunked resumable upload. The
        official googleapiclient handles 8 MB chunks and automatic retries
        (mirrors the standalone `upload_to_youtube.py` helper). Images and
        text-only posts are skipped — YouTube has no image post type. The first
        sentence of the caption becomes the title (capped at 100 chars) and the
        remainder becomes the description. Videos are published as public.

        Requires Google OAuth credentials (client id/secret + a one-time refresh
        token obtained via `youtube_oauth.py`). The `youtube.upload` scope is
        sensitive — until the app passes Google's verification, the authorizing
        Google account must be listed as a Test User in the Cloud Console.
        """
        if not video_url:
            self._log("info", "Skipping YouTube — no video for this post.")
            return False

        youtube = self._youtube_service()
        if youtube is None:
            self._log("warning", "Skipping YouTube — missing OAuth credentials.")
            return False

        # Derive title (max 100 chars) + description from the caption.
        # First sentence → title; the remainder → description. A sentence ends at
        # the first of . ! ? or the Bengali danda (।) followed by whitespace.
        # When the caption has no such terminator, fall back to the first line as
        # the title and the rest (if any) as the description.
        caption = (message or "").strip() or "Prime Seed BD"
        m = re.match(r"^(.*?[.!?।])\s+", caption, re.DOTALL)
        if m:
            title = re.sub(r"\s+", " ", m.group(1)).strip()[:100]
            description = caption[m.end():].strip()
        else:
            parts = caption.split("\n", 1)
            title = parts[0].strip()[:100]
            description = parts[1].strip() if len(parts) > 1 else ""
        if not title:
            title = caption[:100]
        # Mark it as a Short: "#Shorts" at the end of the title, within 100 chars.
        if "#shorts" not in title.lower():
            title = title[:92].rstrip() + " #Shorts"
        # Add the tenant's hashtags that the description doesn't have yet.
        missing = [h for h in self.t.youtube_hashtags.split()
                   if h.lower() not in description.lower()]
        if missing:
            description = (description + "\n\n" + " ".join(missing)).strip()

        tmp_path = None
        try:
            # Step 1: download the video from Drive to a temp file.
            resp = requests.get(video_url, stream=True, timeout=60)
            if not resp.ok:
                self._log("error", "YouTube: video download failed (%s): %s",
                          resp.status_code, resp.text[:200])
                return False
            fd, tmp_path = tempfile.mkstemp(suffix=".mp4")
            os.close(fd)
            with open(tmp_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1 << 20):
                    if chunk:
                        f.write(chunk)
            size = os.path.getsize(tmp_path)
            if not size:
                self._log("error", "YouTube: downloaded video is empty.")
                return False
            self._log("info", "YouTube: downloaded %.1f MB from Drive.", size / 1e6)

            # Step 2: chunked resumable upload via the official client.
            body = {
                "snippet": {
                    "title": title,
                    "description": description,
                    "categoryId": "22",  # People & Blogs
                    "tags": self.t.youtube_tags,
                },
                "status": {
                    "privacyStatus": "public",
                    "selfDeclaredMadeForKids": False,
                    "containsSyntheticMedia": ai_generated,
                },
            }
            media = MediaFileUpload(tmp_path, chunksize=8 * 1024 * 1024,
                                    resumable=True)
            request = youtube.videos().insert(part="snippet,status",
                                               body=body, media_body=media)
            response = None
            while response is None:
                status, response = request.next_chunk()
                if status:
                    self._log("info", "YouTube uploading... %d%%",
                              int(status.progress() * 100))
            vid = response.get("id", "")
            self._log("info", "YouTube video published. ID: %s", vid)
            if thumbnail_url and vid:
                self._set_youtube_thumbnail(youtube, vid, thumbnail_url)
            return True
        except HttpError as e:
            self._log("error", "YouTube API error: %s", e)
            return False
        except Exception as e:
            self._log("error", "YouTube upload error: %s", e)
            return False
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    # ── TikTok cross-posting (through Buffer) ───────────────────────────────────

    def _buffer_query(self, query: str, variables: dict) -> dict:
        """Run one Buffer GraphQL request and return its `data`."""
        resp = requests.post(
            BUFFER_API,
            headers={"Authorization": f"Bearer {self.t.buffer_api_key}"},
            json={"query": query, "variables": variables},
            timeout=60,
        )
        resp.raise_for_status()
        body = resp.json()
        if body.get("errors"):
            raise RuntimeError(body["errors"][0].get("message", "unknown Buffer error"))
        return body["data"]

    def _buffer_upload(self, video_url: str) -> str:
        """Store a public video in Buffer and return its asset ID ("" on failure).
        Uploading alone publishes nothing, so it is safe to retry."""
        for attempt in range(3):
            if attempt:
                time.sleep(15)
            try:
                resp = requests.post(
                    BUFFER_UPLOADS,
                    headers={"Authorization": f"Bearer {self.t.buffer_api_key}", "Prefer": "wait=60"},
                    json={"url": video_url, "metadata": {
                        "name": "video.mp4",
                        "organizationId": self.t.buffer_organization_id,
                    }},
                    timeout=120,
                )
                if not resp.ok:
                    self._log("warning", "TikTok: Buffer upload failed (%s): %s", resp.status_code, resp.text[:300])
                    continue
                asset = resp.json()
                for wait in (5, 10, 20, 40, 60, 60):
                    if asset["status"] != "processing":
                        break
                    time.sleep(wait)
                    edges = self._buffer_query(
                        "query($input: AssetsInput!) { assets(input: $input) { edges { node { id status } } } }",
                        {"input": {"organizationId": self.t.buffer_organization_id, "ids": [asset["id"]]}},
                    )["assets"]["edges"]
                    asset = edges[0]["node"] if edges else {"status": "failed"}
                if asset["status"] == "ready":
                    return asset["id"]
                self._log("warning", "TikTok: Buffer could not store the video (%s).", asset["status"])
            except Exception as e:
                self._log("warning", "TikTok: Buffer upload error: %s", e)
        self._log("error", "TikTok: video upload to Buffer failed, not posted.")
        return ""

    def _post_to_tiktok(self, message: str, video_url: str = None, ai_generated: bool = True):
        """Cross-post a video to TikTok through Buffer.

        Hands Buffer the video's Drive link, publishes it with `shareNow`, then
        waits for the result so a TikTok rejection shows up in the logs.
        createPost is never retried, so a video can't be posted twice.
        """
        if not video_url:
            self._log("info", "Skipping TikTok — no video for this post.")
            return False
        if not (self.t.buffer_api_key and self.t.buffer_organization_id
                and self.t.buffer_tiktok_channel_id):
            self._log("warning", "Skipping TikTok — missing Buffer API key / organization / channel.")
            return False

        try:
            # Step 1: Buffer fetches the video from its public Drive link.
            asset_id = self._buffer_upload(video_url)
            if not asset_id:
                return False

            # Step 2: publish now. TikTok video captions are capped at 2200 chars.
            result = self._buffer_query(
                """mutation($input: CreatePostInput!) {
                  createPost(input: $input) {
                    ... on PostActionSuccess { post { id } }
                    ... on MutationError { message }
                  }
                }""",
                {"input": {
                    "channelId": self.t.buffer_tiktok_channel_id,
                    "text": (message or "")[:2200],
                    "assets": [{"video": {"id": asset_id,
                                          "metadata": {"thumbnailOffset": TIKTOK_COVER_MS}}}],
                    "mode": "shareNow",
                    "schedulingType": "automatic",
                    "needsApproval": False,
                    "metadata": {"tiktok": {"isAiGenerated": ai_generated}},
                }},
            )["createPost"]
            if not result.get("post"):
                self._log("error", "TikTok: Buffer rejected the post: %s", result.get("message", result))
                return False
            post_id = result["post"]["id"]

            # Step 3: wait for TikTok to accept it.
            for _ in range(20):
                time.sleep(15)
                post = self._buffer_query(
                    "query($input: PostInput!) { post(input: $input) "
                    "{ status externalLink error { message } } }",
                    {"input": {"id": post_id}},
                )["post"]
                if post["status"] == "sent":
                    self._log("info", "TikTok video published. %s", post.get("externalLink") or post_id)
                    return True
                if post["status"] == "error":
                    self._log("error", "TikTok publish failed: %s", (post.get("error") or {}).get("message", ""))
                    return False
            self._log("warning", "TikTok: no result after 5 minutes, check Buffer (post %s).", post_id)
        except Exception as e:
            self._log("error", "TikTok error: %s", e)
        return False

    def _get_next_post(self):
        """Fetch next queued post from the tenant's Google Sheet queue.

        Returns (post, image_url, video_url, ai_generated, first_comment, thumbnail_url).
        `first_comment` (column D, optional) is posted as the page's own first
        comment on Facebook and Instagram right after publishing.
        `thumbnail_url` (column E, optional, videos only) is the cover image on
        Facebook, Instagram and YouTube; Threads and TikTok go without it. The Apps Script
        inspects the media filename in column B and returns `image` for image
        files or `video` for video files (e.g. a generated .mp4 reel uploaded
        to the Drive folder); exactly one of the two is set. `ai_generated`
        comes from the sheet's "AI_Made?" column (column C): it defaults
        to True (yes) when blank and is False only when the cell is "no".
        """
        if not self.t.google_script_url:
            self._log("error", "GOOGLE_SCRIPT_URL env var not set for tenant.")
            return None, None, None, True, None, None
        try:
            resp = requests.get(self.t.google_script_url, timeout=20)
            resp.raise_for_status()
            data = resp.json()
            post = data.get("post") or None
            image = _fix_image_url(data.get("image") or "") or None
            video = _fix_image_url(data.get("video") or "") or None
            # AI_Made? column — default to True (yes) unless explicitly "no".
            ai_raw = data.get("ai_generated")
            if ai_raw is None:
                ai_generated = True
            elif isinstance(ai_raw, bool):
                ai_generated = ai_raw
            else:
                ai_generated = str(ai_raw).strip().lower() != "no"
            first_comment = str(data.get("first_comment") or "").strip() or None
            thumbnail = _fix_image_url(data.get("thumbnail") or "") or None
            if not video:
                thumbnail = None
            if post:
                kind = "video" if video else ("image" if image else "text")
                self._log("info", "Got post from sheet (%s, ai=%s, first comment=%s, thumbnail=%s): %.60s...",
                          kind, ai_generated, "yes" if first_comment else "no",
                          "yes" if thumbnail else "no", post)
            else:
                self._log("info", "Sheet empty — no post to publish.")
            return post, image, video, ai_generated, first_comment, thumbnail
        except Exception as e:
            self._log("error", "Sheet fetch failed: %s", e)
            return None, None, None, True, None, None

    def _get_next_ai_post(self):
        """Fetch a random Drive topic+image, then AI-generate the caption from the topic name."""
        if not self.t.google_script_url:
            self._log("error", "GOOGLE_SCRIPT_URL env var not set for tenant.")
            return None, None, None
        try:
            resp = requests.get(self.t.google_script_url, timeout=20)
            resp.raise_for_status()
            data = resp.json()
            topic = data.get("topic") or None
            image = _fix_image_url(data.get("image") or "") or None
            if not topic:
                self._log("info", "No topic/image available from Drive — skipping.")
                return None, None, None
            caption = self.ai.generate_post_from_topic(topic)
            if not caption:
                self._log("error", "AI returned empty caption for topic '%s'", topic)
                return None, None, None
            self._log("info", "Generated post for topic '%s': %.60s...", topic, caption)
            return caption, image, None
        except Exception as e:
            self._log("error", "Drive topic fetch failed: %s", e)
            return None, None, None

    def _get_topic_post(self, post_time: str):
        """AI-generate a caption for a rotating topic. No script/queue needed.

        Topic is chosen by day-of-year (+ slot position, for multi-slot
        schedules) so it varies day to day instead of always picking the
        same fixed topic when there are fewer slots than topics.
        """
        if not self.t.post_topics:
            self._log("error", "No post_topics configured for slot %s", post_time)
            return None, None, None
        try:
            slot_idx = self.t.auto_posts.index(post_time)
        except ValueError:
            slot_idx = 0
        day_of_year = datetime.now(timezone.utc).timetuple().tm_yday
        topic = self.t.post_topics[(day_of_year + slot_idx) % len(self.t.post_topics)]
        caption = self.ai.generate_post_from_topic(topic)
        if not caption:
            self._log("error", "AI returned empty caption for topic '%s'", topic)
            return None, None, None
        self._log("info", "Generated post for topic '%s': %.60s...", topic, caption)
        return caption, None, None

    def _get_planned_post(self, post_time: str):
        """AI post from a fixed per-slot plan (operator hook+static list, or emotional). No script/queue needed."""
        try:
            idx = self.t.auto_posts.index(post_time)
            plan = self.t.post_plan[idx]
        except (ValueError, IndexError):
            self._log("error", "No post_plan entry for slot %s", post_time)
            return None, None, None
        kind = plan.get("kind")
        topic = plan.get("topic", "")
        if kind == "emotional":
            caption = self.ai.generate_emotional_post(topic)
            if not caption:
                self._log("error", "AI returned empty emotional post for slot %s", post_time)
                return None, None, None
            return caption, None, None
        if kind == "story":
            caption = self.ai.generate_story_post(topic)
            if not caption:
                self._log("error", "AI returned empty story post for slot %s", post_time)
                return None, None, None
            return caption, None, None
        if kind == "viral":
            caption = self.ai.generate_viral_post(topic)
            if not caption:
                self._log("error", "AI returned empty viral post for slot %s", post_time)
                return None, None, None
            return caption, None, None
        if kind == "full_list":
            operators = plan.get("operators") or ([plan["operator"]] if plan.get("operator") else [])
            if not operators:
                self._log("error", "full_list slot has no operator(s) configured for %s", post_time)
                return None, None, None
            day_of_year = datetime.now(timezone.utc).timetuple().tm_yday
            operator = operators[day_of_year % len(operators)]
            if not self.t.pricing_sheet_url:
                self._log("error", "full_list slot but no pricing_sheet_url set for %s", post_time)
                return None, None, None
            data = fetch_pricing(self.t.pricing_sheet_url)
            raw = data.get(operator, "")
            if not raw:
                self._log("error", "No live pricing data for operator '%s' at slot %s", operator, post_time)
                return None, None, None
            body = self.ai.generate_full_list_post(operator, raw)
            if not body:
                self._log("error", "AI returned empty full-list post for %s at slot %s", operator, post_time)
                return None, None, None
            now_bd = datetime.now(timezone.utc) + BD_TZ
            label = _OPERATOR_LABELS.get(operator, operator)
            header = f"📅 {_bangla_date(now_bd)} — আজকের {label} সব অফার দেখুন একটা লিস্টে! 👇\n\n"
            return header + body, None, None
        hook = self.ai.generate_post_from_topic(topic)
        if not hook:
            self._log("error", "AI returned empty hook for topic '%s'", topic)
            return None, None, None
        static = plan.get("static", "")
        text = f"{hook}\n\n{static}" if static else hook
        self._log("info", "Generated planned post (%s/%s): %.60s...", kind, topic, text)
        return text, None, None

    def check_scheduled_post(self):
        now = datetime.now(timezone.utc) + BD_TZ
        today = now.date()

        if self._last_post_date != today:
            self._posted_today = set()
            self._last_post_date = today

        now_minutes = now.hour * 60 + now.minute

        weekday = now.strftime("%a").lower()  # "fri"
        for post_time in self.t.auto_posts:
            if post_time in self._posted_today:
                continue
            # A slot may name days: "14:10 fri" runs only on Friday,
            # "13:45 not fri" runs every day except Friday.
            hhmm, *days = post_time.split()
            if days:
                skip = days[0] == "not"
                names = days[1:] if skip else days
                if (weekday in names) == skip:
                    continue
            ph, pm = map(int, hhmm.split(":"))
            slot_minutes = ph * 60 + pm
            diff = now_minutes - slot_minutes
            # only fire within a 10-minute window after scheduled time
            if not (0 <= diff < 10):
                continue
            self._posted_today.add(post_time)

            first_comment = thumbnail_url = None
            if self.t.post_plan:
                post_text, image_url, video_url = self._get_planned_post(post_time)
                ai_generated = True  # bot-authored captions are AI-generated
            elif self.t.post_prompt and self.t.post_topics:
                post_text, image_url, video_url = self._get_topic_post(post_time)
                ai_generated = True  # bot-authored captions are AI-generated
            elif self.t.post_prompt:
                post_text, image_url, video_url = self._get_next_ai_post()
                ai_generated = True  # bot-authored captions are AI-generated
            else:
                post_text, image_url, video_url, ai_generated, first_comment, thumbnail_url = self._get_next_post()
            if not post_text:
                self._log("info", "No post available for %s — skipping.", post_time)
                continue
            self._publish_everywhere(post_text, image_url, video_url, ai_generated, first_comment,
                                     thumbnail_url)
            self._log("info", "Auto-post done at %s.", post_time)

    def _post_fb_story(self, video_bytes: bytes):
        """Share a video to the Facebook Page's Story (start, upload, finish).
        The bytes are uploaded directly, as for Reels, because Meta can't fetch
        Drive links."""
        token = self.t.page_access_token
        edge = f"{GRAPH_REELS}/{self.t.page_id}/video_stories"
        try:
            resp = requests.post(edge, data={"upload_phase": "start", "access_token": token}, timeout=60)
            body = resp.json() if resp.ok else {}
            video_id = body.get("video_id")
            if not video_id:
                self._log("error", "FB Story start failed: %s", resp.text[:300])
                return False
            upload_url = body.get("upload_url") or f"{REELS_UPLOAD}/{video_id}"
            resp = requests.post(
                upload_url,
                headers={
                    "Authorization": f"OAuth {token}",
                    "Content-Type": "application/octet-stream",
                    "offset": "0",
                    "file_size": str(len(video_bytes)),
                },
                data=video_bytes,
                timeout=300,
            )
            if not (resp.ok and resp.json().get("success")):
                self._log("error", "FB Story upload failed: %s", resp.text[:300])
                return False
            resp = requests.post(
                edge,
                data={"upload_phase": "finish", "video_id": video_id, "access_token": token},
                timeout=60,
            )
            if resp.ok and resp.json().get("success"):
                self._log("info", "FB Story published. ID: %s", resp.json().get("post_id", video_id))
                return True
            self._log("error", "FB Story finish failed: %s", resp.text[:300])
        except Exception as e:
            self._log("error", "FB Story error: %s", type(e).__name__)
        return False

    def _post_ig_story(self, video_url: str):
        """Share a video to the Instagram Story (container, wait, publish)."""
        ig_user_id = self.t.instagram_user_id or self._get_instagram_user_id()
        if not ig_user_id:
            return False
        token = self.t.page_access_token
        try:
            resp = requests.post(
                f"{GRAPH}/{ig_user_id}/media",
                data={"media_type": "STORIES", "video_url": video_url, "access_token": token},
                timeout=60,
            )
            container_id = resp.json().get("id", "") if resp.ok else ""
            if not container_id:
                self._log("error", "IG Story container failed: %s", resp.text[:300])
                return False
            if not self._poll_container(container_id, GRAPH, token, "status_code", "IG story"):
                return False
            resp = requests.post(
                f"{GRAPH}/{ig_user_id}/media_publish",
                data={"creation_id": container_id, "access_token": token},
                timeout=30,
            )
            if resp.ok:
                self._log("info", "IG Story published. ID: %s", resp.json().get("id", ""))
                return True
            self._log("error", "IG Story publish failed: %s", resp.text[:300])
        except Exception as e:
            self._log("error", "IG Story error: %s", type(e).__name__)
        return False

    def _post_stories(self, video_url: str):
        """Share the post's video as a Story on Facebook and Instagram."""
        try:
            video = requests.get(video_url, timeout=120)
            video.raise_for_status()
            if not video.headers.get("Content-Type", "").startswith("video/"):
                raise RuntimeError("Drive did not return a video file")
        except Exception as e:
            self._log("error", "Story skipped, video download failed: %s", type(e).__name__)
            return
        self._post_fb_story(video.content)
        if self.t.instagram_enabled:
            self._post_ig_story(video_url)

    def _post_first_comment(self, label, object_id, edge, message):
        """Add the page's own first comment under a post it just published."""
        try:
            resp = requests.post(
                f"{GRAPH}/{object_id}/{edge}",
                data={"message": message, "access_token": self.t.page_access_token},
                timeout=30,
            )
            if resp.ok:
                self._own_comment_ids.add(resp.json().get("id", ""))
                self._log("info", "%s first comment added. ID: %s", label, resp.json().get("id", ""))
            else:
                self._log("error", "%s first comment failed: %s", label, resp.text[:300])
        except Exception as e:
            self._log("error", "%s first comment error: %s", label, type(e).__name__)

    def _publish_everywhere(self, post_text, image_url, video_url, ai_generated, first_comment=None,
                            thumbnail_url=None):
        """Post to the FB page and every enabled cross-post platform.
        `thumbnail_url` (optional) is the cover on Facebook, Instagram and YouTube."""
        fb_id = self._post_to_page(post_text, image_url, video_url, ai_generated, thumbnail_url)
        if first_comment and isinstance(fb_id, str):
            self._post_first_comment("Facebook", fb_id, "comments", first_comment)
        if self.t.instagram_enabled:
            ig_id = self._post_to_instagram(post_text, image_url, video_url, ai_generated, thumbnail_url)
            if first_comment and isinstance(ig_id, str):
                self._post_first_comment("Instagram", ig_id, "comments", first_comment)
        if self.t.threads_enabled:
            self._post_to_threads(post_text, image_url, video_url, ai_generated)
        if self.t.youtube_enabled:
            # YouTube's chunked resumable upload can take minutes for large
            # videos; run it in a background daemon thread so it never
            # blocks the 5s comment/inbox poll loop.
            threading.Thread(
                target=self._post_to_youtube,
                args=(post_text, video_url, ai_generated, thumbnail_url),
                daemon=True,
            ).start()
        if self.t.stories_enabled and video_url:
            # Same video as a Story on Facebook and Instagram, off the poll loop.
            threading.Thread(target=self._post_stories, args=(video_url,), daemon=True).start()
        if self.t.tiktok_enabled:
            # Upload + publish can take minutes, so keep it off the poll loop.
            threading.Thread(
                target=self._post_to_tiktok,
                args=(post_text, video_url, ai_generated),
                daemon=True,
            ).start()

    # How long after morning_post the bot keeps looking for today's video
    # (the video service renders on a slow free CPU and may be late).
    MORNING_WINDOW_MIN = 240
    MORNING_RETRY_SEC = 300

    def check_morning_post(self):
        """Post today's morning video once, from the Sheet's "Morning" tab.

        From morning_post until MORNING_WINDOW_MIN later, every
        MORNING_RETRY_SEC seconds, start a background run (so comment and
        inbox polling never wait on video uploads) that:
          1. asks the Apps Script for today's row (action=morning, read only),
          2. publishes it everywhere,
          3. confirms (action=morning_done), which removes the row.
        If anything fails before step 3, the row stays and the next retry
        posts it. A missed day is dropped by the script, never posted late.
        """
        if not self.t.morning_post or not self.t.google_script_url:
            return
        now = datetime.now(timezone.utc) + BD_TZ
        if self._morning_done_date == now.date() or self._morning_running:
            return
        mh, mm = map(int, self.t.morning_post.split(":"))
        diff = (now.hour * 60 + now.minute) - (mh * 60 + mm)
        if not (0 <= diff < self.MORNING_WINDOW_MIN):
            return
        if time.time() < self._morning_next_check:
            return
        self._morning_next_check = time.time() + self.MORNING_RETRY_SEC
        self._morning_running = True
        threading.Thread(target=self._run_morning_post, args=(now.date(),),
                         daemon=True).start()

    def _run_morning_post(self, day):
        try:
            resp = requests.get(self.t.google_script_url,
                                params={"action": "morning"}, timeout=60)
            resp.raise_for_status()
            data = resp.json()
            post = data.get("post") or None
            video = _fix_image_url(data.get("video") or "") or None
            name = data.get("name") or ""
            if not post or not video or not name:
                self._log("info", "Morning video not ready yet — will retry.")
                return
            ai_raw = data.get("ai_generated")
            ai_generated = True if ai_raw is None else (
                ai_raw if isinstance(ai_raw, bool)
                else str(ai_raw).strip().lower() != "no")
            self._log("info", "Posting morning video %s: %.60s...", name, post)
            self._publish_everywhere(post, None, video, ai_generated)
            # Published: never post it again today, even if the ack fails.
            self._morning_done_date = day
            try:
                requests.get(self.t.google_script_url,
                             params={"action": "morning_done", "name": name},
                             timeout=60)
            except Exception as e:
                self._log("warning", "Morning ack failed (row stays, "
                          "dropped tomorrow): %s", e)
            self._log("info", "Morning post done.")
        except Exception as e:
            self._log("error", "Morning post failed, will retry: %s", e)
        finally:
            self._morning_running = False

    # ── Main loop ──────────────────────────────────────────────────────────────

    def seed(self):
        """Mark existing comments/messages as replied so we don't reply to old ones."""
        # Comments need no seeding: check_comments looks at the page itself
        # and only answers threads whose newest comment isn't ours.
        self._log("info", "Seeding existing messages...")
        try:
            self.check_inbox(reply=False)
        except Exception as e:
            self._log("error", "Seeding error: %s", e)
        self._log(
            "info",
            "Seeded %d comment(s) and %d message(s). Watching for NEW ones...",
            len(self.replied_comments),
            len(self.replied_messages),
        )

    def run(self):
        """Main poll loop. Runs until stop() is called."""
        self._log("info", "%s — FB Bot starting...", self.t.name)
        self.seed()
        schedule = (
            f"{self.t.auto_posts[0]} → {self.t.auto_posts[-1]} ({len(self.t.auto_posts)} slots)"
            if len(self.t.auto_posts) > 1
            else (self.t.auto_posts[0] if self.t.auto_posts else "(none)")
        )
        self._log("info", "Polling every %ds. Auto-post schedule: %s BD time.", POLL_INTERVAL, schedule)

        while not self._stop:
            time.sleep(POLL_INTERVAL)
            try:
                self.check_scheduled_post()
                try:
                    self.check_morning_post()
                except Exception as e:
                    self._log("error", "Morning check error: %s", e)
            except Exception as e:
                self._log("error", "Unexpected error: %s", e)
            # Separately, so a Facebook timeout in one doesn't skip the other.
            for check in (self.check_comments, self.check_inbox):
                try:
                    check()
                except Exception as e:
                    self._log("error", "%s error: %s", check.__name__, type(e).__name__)

        self._log("info", "Bot stopped.")

    def stop(self):
        self._stop = True