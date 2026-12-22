from youtube_transcript_api import YouTubeTranscriptApi
from youtube_transcript_api._errors import TranscriptsDisabled, NoTranscriptFound
import httpx
import os
import re


def _build_proxy_config():
    """Return a youtube-transcript-api proxy config when proxy env vars are set."""
    try:
        from youtube_transcript_api.proxies import WebshareProxyConfig, GenericProxyConfig
    except ImportError:
        return None

    ws_user = (os.getenv("WEBSHARE_PROXY_USERNAME") or "").strip()
    ws_pass = (os.getenv("WEBSHARE_PROXY_PASSWORD") or "").strip()
    if ws_user and ws_pass:
        return WebshareProxyConfig(proxy_username=ws_user, proxy_password=ws_pass)

    proxy_url = (os.getenv("PROXY_URL") or "").strip()
    if proxy_url:
        return GenericProxyConfig(http_url=proxy_url, https_url=proxy_url)

    return None


def extract_video_id(url: str) -> str | None:
    patterns = [
        r"(?:youtube\.com\/watch\?.*?v=)([a-zA-Z0-9_-]{11})",
        r"(?:youtu\.be\/)([a-zA-Z0-9_-]{11})",
        r"(?:youtube\.com\/embed\/)([a-zA-Z0-9_-]{11})",
        r"(?:youtube\.com\/shorts\/)([a-zA-Z0-9_-]{11})",
        r"(?:youtube\.com\/live\/)([a-zA-Z0-9_-]{11})",
    ]
    for pattern in patterns:
        match = re.search(pattern, url.strip())
        if match:
            return match.group(1)
    return None


async def fetch_video_meta(video_id: str) -> dict:
    url = f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={video_id}&format=json"
    async with httpx.AsyncClient() as client:
        try:
            res = await client.get(url, timeout=10)
            res.raise_for_status()
            data = res.json()
            return {
                "title": data.get("title", "Unknown"),
                "channel": data.get("author_name", "Unknown"),
            }
        except Exception:
            return {"title": "Unknown", "channel": "Unknown"}


def format_duration(seconds: float) -> str:
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {mins}m {secs}s"
    return f"{mins}m {secs}s"


def _entries_to_result(entries: list[dict], language: str = "en", is_generated: bool = False) -> dict:
    cleaned_chunks = []
    last_end = 0.0
    for entry in entries:
        text = str(entry.get("text", "")).replace("\n", " ").strip()
        if text:
            cleaned_chunks.append(text)
        start = float(entry.get("start", 0.0))
        duration = float(entry.get("duration", 0.0))
        if start + duration > last_end:
            last_end = start + duration

    full_text = re.sub(r"\s+", " ", " ".join(cleaned_chunks)).strip()
    word_count = len(full_text.split()) if full_text else 0

    return {
        "text": full_text,
        "durationSeconds": round(last_end),
        "durationLabel": format_duration(last_end) if last_end > 0 else "Unknown",
        "wordCount": word_count,
        "language": language,
        "isGenerated": is_generated,
        "available": bool(full_text),
    }


def _empty_transcript(reason: str = "") -> dict:
    return {
        "text": "",
        "durationSeconds": 0,
        "durationLabel": "Unknown",
        "wordCount": 0,
        "language": None,
        "isGenerated": False,
        "available": False,
        "reason": reason,
    }


def fetch_transcript_data(video_id: str) -> dict:
    """Fetch transcript using youtube-transcript-api v1.x (with optional proxy & v0 fallback)."""
    # v1.x API: YouTubeTranscriptApi(proxy_config=...).list() / .fetch()
    if hasattr(YouTubeTranscriptApi, "list"):
        try:
            proxy_config = _build_proxy_config()
            api = YouTubeTranscriptApi(proxy_config=proxy_config) if proxy_config else YouTubeTranscriptApi()
            transcript_list = api.list(video_id)

            chosen = None
            preferred_langs = ["en", "en-US", "en-GB", "en-IN"]

            try:
                chosen = transcript_list.find_manually_created_transcript(preferred_langs)
            except Exception:
                try:
                    chosen = transcript_list.find_generated_transcript(preferred_langs)
                except Exception:
                    # Fallback to any available transcript (useful for regional lectures/live streams)
                    available = list(transcript_list)
                    if available:
                        chosen = available[0]

            if not chosen:
                return _empty_transcript("No transcript found for this video.")

            fetched = chosen.fetch()
            entries = fetched.to_raw_data() if hasattr(fetched, "to_raw_data") else [
                {
                    "text": getattr(s, "text", ""),
                    "start": getattr(s, "start", 0.0),
                    "duration": getattr(s, "duration", 0.0),
                }
                for s in fetched
            ]
            return _entries_to_result(
                entries,
                language=getattr(chosen, "language_code", "unknown"),
                is_generated=bool(getattr(chosen, "is_generated", False)),
            )
        except TranscriptsDisabled:
            return _empty_transcript("Transcripts are disabled for this video.")
        except NoTranscriptFound:
            return _empty_transcript("No transcript found (live streams may not have captions yet).")
        except Exception as e:
            msg = str(e)
            if "blocking requests from your IP" in msg or "IpBlocked" in type(e).__name__ or "RequestBlocked" in type(e).__name__:
                return _empty_transcript(
                    "YouTube blocked this server's IP. Configure WEBSHARE_PROXY_USERNAME / WEBSHARE_PROXY_PASSWORD (or PROXY_URL) on Render."
                )
            return _empty_transcript(f"Could not fetch transcript: {msg}")

    # Legacy v0.x fallback
    try:
        entries = YouTubeTranscriptApi.get_transcript(video_id)
        return _entries_to_result(entries, language="en", is_generated=False)
    except TranscriptsDisabled:
        return _empty_transcript("Transcripts are disabled for this video.")
    except NoTranscriptFound:
        return _empty_transcript("No transcript found.")
    except Exception as e:
        return _empty_transcript(f"Could not fetch transcript: {e}")


def fetch_transcript(video_id: str) -> str:
    return fetch_transcript_data(video_id)["text"]
