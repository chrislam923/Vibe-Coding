"""YouTube channel digest -> Claude summary -> Discord webhook."""
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

import tempfile

import requests
import yt_dlp
from anthropic import Anthropic
from dotenv import load_dotenv

load_dotenv()

ROOT = Path(__file__).parent
DB_PATH = ROOT / "state.db"
CHANNELS_FILE = ROOT / "channels.txt"

ANTHROPIC_API_KEY = os.environ["ANTHROPIC_API_KEY"]
DISCORD_WEBHOOK_URL = os.environ["DISCORD_WEBHOOK_URL"]

MODEL = "claude-sonnet-4-6"
FIRST_RUN_LIMIT = 1
CHUNK_CHARS = 80_000
# How many recent videos to look at per channel each run. Anything older than
# the most recent N is ignored. Bump if you run the script infrequently.
LATEST_N_PER_CHANNEL = 5
# Polite delay between videos to avoid YouTube rate limits.
SLEEP_BETWEEN_VIDEOS_S = 4
# Optional: pull cookies from your logged-in browser to dodge YouTube rate
# limits. Set BROWSER_COOKIES=firefox in .env (Chrome/Edge on Windows don't
# work due to App-Bound Encryption — use Firefox or a cookies.txt file instead).
BROWSER_COOKIES = os.environ.get("BROWSER_COOKIES", "").strip().lower() or None
# Alternative: path to a Netscape-format cookies.txt exported from any browser
# via an extension like "Get cookies.txt LOCALLY". Takes precedence if set.
COOKIES_FILE = os.environ.get("COOKIES_FILE", "").strip() or None

SUMMARY_PROMPT = """You are summarizing a YouTube video for a busy reader.

Video title: {title}
Channel: {channel}

Below is the video's transcript (timestamps in [MM:SS] format). Produce a summary in EXACTLY this format, using Discord-flavored markdown:

**TL;DR**
<one paragraph, 2-3 sentences, capturing the single most central idea>

**Summary**
<a concise but elaborated summary capturing the finer details and arguments. NO MORE THAN 5 paragraphs. Use plain paragraphs, no bullets in this section.>

**Key Takeaways**
- [MM:SS] <takeaway 1>
- [MM:SS] <takeaway 2>
- [MM:SS] <takeaway 3>
- (3-6 bullets total; each tied to a real timestamp from the transcript)

Do not add any preamble, sign-off, or extra sections. Do not use H1/H2 headings.

Transcript:
{transcript}
"""


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS channels (
            handle TEXT PRIMARY KEY,
            channel_id TEXT,
            initialized INTEGER DEFAULT 0
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS seen_videos (
            video_id TEXT PRIMARY KEY,
            channel_handle TEXT,
            posted_at INTEGER
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS transcripts (
            video_id TEXT PRIMARY KEY,
            channel_handle TEXT,
            title TEXT,
            video_url TEXT,
            transcript TEXT,
            created_at INTEGER
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS threads (
            thread_id INTEGER PRIMARY KEY,
            video_id TEXT,
            created_at INTEGER
        )"""
    )
    conn.commit()
    return conn


def base_ydl_opts() -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "retries": 3,
        "extractor_retries": 3,
        # Don't raise if format selection fails — we only care about captions.
        "ignore_no_formats_error": True,
        # Permissive format string; subs work even if no format actually matches.
        "format": "bestaudio/worstaudio/worst/best",
    }
    if COOKIES_FILE:
        opts["cookiefile"] = COOKIES_FILE
    elif BROWSER_COOKIES:
        opts["cookiesfrombrowser"] = (BROWSER_COOKIES,)
    return opts


def fetch_latest_videos(handle: str, n: int) -> list[dict] | None:
    """Use yt-dlp to fetch the N most recent videos from a channel."""
    url = f"https://www.youtube.com/{handle}/videos"
    opts = {
        **base_ydl_opts(),
        "extract_flat": True,
        "playlist_items": f"1-{n}",
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:
        print(f"  yt-dlp listing error for {handle}: {type(e).__name__}: {e}", file=sys.stderr)
        return None
    entries = info.get("entries") or []
    out = []
    for e in entries:
        vid = e.get("id")
        if not vid:
            continue
        out.append({
            "id": vid,
            "title": e.get("title") or "(untitled)",
            "url": e.get("url") or f"https://www.youtube.com/watch?v={vid}",
        })
    return out


def format_timestamp(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 60:02d}:{s % 60:02d}"


class CaptionRateLimited(Exception):
    """Raised when YouTube returns 429 for a caption download."""


def _parse_json3(payload: dict) -> list[dict]:
    out = []
    for ev in payload.get("events", []):
        if "segs" not in ev:
            continue
        text = "".join(s.get("utf8", "") for s in ev["segs"]).strip()
        if not text:
            continue
        out.append({"start": (ev.get("tStartMs", 0)) / 1000.0, "text": text})
    return out


def _parse_vtt(text: str) -> list[dict]:
    out = []
    block_lines = []
    start = None

    def ts_to_seconds(ts: str) -> float:
        ts = ts.replace(",", ".")
        parts = ts.split(":")
        if len(parts) == 3:
            h, m, s = parts
            return int(h) * 3600 + int(m) * 60 + float(s)
        m, s = parts
        return int(m) * 60 + float(s)

    for line in text.splitlines():
        if "-->" in line:
            if start is not None and block_lines:
                out.append({"start": start, "text": " ".join(block_lines).strip()})
            start = ts_to_seconds(line.split("-->")[0].strip().split(" ")[0])
            block_lines = []
        elif line.strip() == "":
            if start is not None and block_lines:
                out.append({"start": start, "text": " ".join(block_lines).strip()})
                start = None
                block_lines = []
        else:
            if line.strip().upper().startswith(("WEBVTT", "NOTE", "KIND:", "LANGUAGE:")):
                continue
            cleaned = re.sub(r"<[^>]+>", "", line).strip()
            if cleaned:
                block_lines.append(cleaned)
    if start is not None and block_lines:
        out.append({"start": start, "text": " ".join(block_lines).strip()})
    return out


def _pick_track(track_dict: dict) -> list | None:
    if not track_dict:
        return None
    for code in ("en", "en-US", "en-GB", "en-CA", "en-AU"):
        if code in track_dict:
            return track_dict[code]
    for code, formats in track_dict.items():
        if code.startswith("en"):
            return formats
    return None


def _pick_format(formats: list) -> tuple[str, str] | None:
    pref = ("json3", "srv3", "vtt", "srv2", "srv1", "ttml")
    by_ext = {f.get("ext"): f.get("url") for f in formats if f.get("url")}
    for ext in pref:
        if ext in by_ext:
            return by_ext[ext], ext
    if formats and formats[0].get("url"):
        return formats[0]["url"], formats[0].get("ext", "")
    return None


def fetch_transcript_chunks(video_id: str) -> list[str] | None:
    """Fetch captions via yt-dlp's metadata extraction + its cookied session.

    Bypasses ydl.download() entirely so we don't trigger video-format selection.
    Tries manually-created English first, then auto-generated.
    """
    url = f"https://www.youtube.com/watch?v={video_id}"
    opts = {**base_ydl_opts()}

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            manual = info.get("subtitles") or {}
            auto = info.get("automatic_captions") or {}

            track = _pick_track(manual)
            source = "manual"
            if not track:
                track = _pick_track(auto)
                source = "auto"
            if not track:
                print(
                    f"  no English captions for {video_id}; "
                    f"manual langs={list(manual.keys())[:8]}, auto langs={list(auto.keys())[:8]}",
                    file=sys.stderr,
                )
                return None

            picked = _pick_format(track)
            if not picked:
                print(f"  no usable caption format for {video_id}", file=sys.stderr)
                return None
            sub_url, ext = picked

            try:
                response = ydl.urlopen(sub_url)
                raw = response.read().decode("utf-8", errors="replace")
            except Exception as e:
                msg = str(e)
                if "429" in msg or "Too Many Requests" in msg.lower():
                    print(f"  rate limited fetching captions for {video_id}", file=sys.stderr)
                    raise CaptionRateLimited() from e
                print(f"  caption download error: {type(e).__name__}: {e}", file=sys.stderr)
                return None
    except Exception as e:
        print(f"  yt-dlp metadata error for {video_id}: {type(e).__name__}: {e}", file=sys.stderr)
        return None

    if ext in ("json3", "srv3"):
        try:
            import json
            entries = _parse_json3(json.loads(raw))
        except Exception as e:
            print(f"  json3 parse failed: {e}; trying vtt", file=sys.stderr)
            entries = _parse_vtt(raw)
    else:
        entries = _parse_vtt(raw)

    if not entries:
        print(f"  empty transcript for {video_id}", file=sys.stderr)
        return None

    print(f"  transcript: {source}, {len(entries)} entries")

    lines = [f"[{format_timestamp(e['start'])}] {e['text']}" for e in entries]
    chunks = []
    current = []
    current_len = 0
    for line in lines:
        if current_len + len(line) + 1 > CHUNK_CHARS and current:
            chunks.append("\n".join(current))
            current = []
            current_len = 0
        current.append(line)
        current_len += len(line) + 1
    if current:
        chunks.append("\n".join(current))
    return chunks


def summarize(
    client: Anthropic,
    title: str,
    channel: str,
    transcript: str,
    part_label: str | None = None,
) -> str:
    title_for_prompt = f"{title} ({part_label})" if part_label else title
    msg = client.messages.create(
        model=MODEL,
        max_tokens=1500,
        messages=[
            {
                "role": "user",
                "content": SUMMARY_PROMPT.format(
                    title=title_for_prompt, channel=channel, transcript=transcript
                ),
            }
        ],
    )
    return msg.content[0].text.strip()


def post_to_discord(
    channel_handle: str,
    title: str,
    video_url: str,
    summary: str,
    part_label: str | None = None,
):
    title_line = f"## {title}" + (f" — {part_label}" if part_label else "")
    header = f"{title_line}\n**{channel_handle}** — {video_url}\n\n"
    body = header + summary
    # Discord hard cap is 2000 chars per message. Split if needed.
    chunks = []
    while body:
        if len(body) <= 1900:
            chunks.append(body)
            break
        # Split at last newline before 1900
        cut = body.rfind("\n", 0, 1900)
        if cut == -1:
            cut = 1900
        chunks.append(body[:cut])
        body = body[cut:].lstrip("\n")
    for chunk in chunks:
        r = requests.post(DISCORD_WEBHOOK_URL, json={"content": chunk}, timeout=15)
        if r.status_code >= 300:
            print(f"  discord error {r.status_code}: {r.text}", file=sys.stderr)
        time.sleep(0.5)


def process_channel(conn, client: Anthropic, handle: str):
    print(f"[{handle}]")

    videos = fetch_latest_videos(handle, LATEST_N_PER_CHANNEL)
    if videos is None:
        print("  could not list videos, skipping")
        return
    if not videos:
        print("  no videos found")
        return

    # First run for THIS channel = no rows in seen_videos for it. In that case,
    # we only post the single most recent video and silently mark older ones
    # as seen so we never backfill. This makes `del state.db` always safe.
    seen_count = conn.execute(
        "SELECT COUNT(*) FROM seen_videos WHERE channel_handle = ?", (handle,)
    ).fetchone()[0]

    if seen_count == 0:
        latest = videos[0]
        for older in videos[1:]:
            conn.execute(
                "INSERT OR IGNORE INTO seen_videos VALUES (?, ?, ?)",
                (older["id"], handle, int(time.time())),
            )
        conn.commit()
        videos_to_check = [latest]
    else:
        videos_to_check = videos

    # Process oldest-first so Discord chronology reads naturally
    for v in reversed(videos_to_check):
        video_id = v["id"]
        already = conn.execute(
            "SELECT 1 FROM seen_videos WHERE video_id = ?", (video_id,)
        ).fetchone()
        if already:
            continue

        title = v["title"]
        url = v["url"]
        print(f"  new: {title}")
        time.sleep(SLEEP_BETWEEN_VIDEOS_S)

        try:
            chunks = fetch_transcript_chunks(video_id)
        except CaptionRateLimited:
            print("  rate limited; will retry on a later run (NOT marking seen)")
            continue
        if not chunks:
            print("  no transcript available, skipping")
            conn.execute(
                "INSERT OR IGNORE INTO seen_videos VALUES (?, ?, ?)",
                (video_id, handle, int(time.time())),
            )
            conn.commit()
            continue

        # Save full transcript so the Q&A bot can answer follow-up questions.
        full_transcript = "\n".join(chunks)
        conn.execute(
            "INSERT OR REPLACE INTO transcripts "
            "(video_id, channel_handle, title, video_url, transcript, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (video_id, handle, title, url, full_transcript, int(time.time())),
        )
        conn.commit()

        n = len(chunks)
        if n > 1:
            print(f"  long transcript: splitting into {n} parts")

        any_failed = False
        for i, chunk in enumerate(chunks, start=1):
            label = f"Part {i}/{n}" if n > 1 else None
            try:
                summary = summarize(client, title, handle, chunk, part_label=label)
            except Exception as e:
                print(f"  summarize error on part {i}: {e}", file=sys.stderr)
                any_failed = True
                break
            post_to_discord(handle, title, url, summary, part_label=label)

        if any_failed:
            continue

        conn.execute(
            "INSERT OR IGNORE INTO seen_videos VALUES (?, ?, ?)",
            (video_id, handle, int(time.time())),
        )
        conn.commit()


def diagnose_cookies():
    """Print whether cookies are configured and how many are loaded."""
    print("=" * 60)
    if COOKIES_FILE:
        print(f"COOKIES_FILE set to: {COOKIES_FILE}")
        if not Path(COOKIES_FILE).exists():
            print(f"  WARNING: file does not exist!")
        else:
            print(f"  file size: {Path(COOKIES_FILE).stat().st_size} bytes")
    elif BROWSER_COOKIES:
        print(f"BROWSER_COOKIES set to: {BROWSER_COOKIES}")
        try:
            from yt_dlp.cookies import extract_cookies_from_browser
            jar = extract_cookies_from_browser(BROWSER_COOKIES)
            yt_cookies = [c for c in jar if "youtube" in c.domain or "google" in c.domain]
            print(f"  total cookies loaded: {len(list(jar))}")
            print(f"  youtube/google cookies: {len(yt_cookies)}")
            authed = [c for c in yt_cookies if c.name in ("SID", "SAPISID", "__Secure-3PSID", "LOGIN_INFO")]
            print(f"  auth cookies present (SID/SAPISID/etc.): {len(authed)}")
            if not authed:
                print("  >>> NOT SIGNED IN to YouTube/Google in this browser. Sign in, close browser, retry.")
        except Exception as e:
            print(f"  cookie probe failed: {type(e).__name__}: {e}")
    else:
        print("No cookies configured. YouTube will likely rate-limit transcript downloads.")
    print("=" * 60)


def main():
    handles = [
        line.strip()
        for line in CHANNELS_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    diagnose_cookies()
    conn = db()
    client = Anthropic(api_key=ANTHROPIC_API_KEY)
    for handle in handles:
        try:
            process_channel(conn, client, handle)
        except Exception as e:
            print(f"  ERROR processing {handle}: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
