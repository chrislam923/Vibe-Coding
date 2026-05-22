"""Discord Q&A bot.

Watches the digest channel. When the webhook posts a new summary, creates a
thread on it. Inside that thread, users can ask follow-up questions about the
video and the bot answers using Claude with the full transcript as context.

On startup, also backfills threads for any existing summary messages in the
channel, fetching their transcripts on demand if not already cached.
"""
import asyncio
import os
import re
import sqlite3
import time
from pathlib import Path

import discord
from anthropic import Anthropic
from dotenv import load_dotenv

# Reuse the transcript fetcher from the digest script.
from digest import fetch_transcript_chunks

load_dotenv()

ROOT = Path(__file__).parent
DB_PATH = ROOT / "state.db"

ANTHROPIC_API_KEY = os.environ["ANTHROPIC_API_KEY"]
DISCORD_BOT_TOKEN = os.environ["DISCORD_BOT_TOKEN"]
DISCORD_CHANNEL_ID = int(os.environ["DISCORD_CHANNEL_ID"])

MODEL = "claude-sonnet-4-6"
MAX_TRANSCRIPT_CHARS = 180_000  # cap context for very long videos

QA_PROMPT = """You are answering a follow-up question about a specific YouTube video. The user has just read a summary and wants to dig deeper.

Video title: {title}
Channel: {channel}

Full transcript (timestamps in [MM:SS] format):
{transcript}

User's question: {question}

Answer concisely — a paragraph or two unless the question asks for more depth. When citing specific moments, include the [MM:SS] timestamp. If the answer isn't actually in the transcript, say so directly rather than guessing or padding.
"""

YOUTUBE_URL_RE = re.compile(r"https?://(?:www\.)?youtube\.com/watch\?v=([\w-]+)")
HANDLE_RE = re.compile(r"\*\*(@[\w-]+)\*\*")
PART_SUFFIX_RE = re.compile(r" — Part \d+/\d+$")
BACKFILL_HISTORY_LIMIT = 200

intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)
anthropic_client = Anthropic(api_key=ANTHROPIC_API_KEY)


def db_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS threads (
            thread_id INTEGER PRIMARY KEY,
            video_id TEXT,
            created_at INTEGER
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
    conn.commit()
    return conn


def get_transcript_row(video_id: str):
    conn = db_conn()
    try:
        return conn.execute(
            "SELECT title, channel_handle, transcript FROM transcripts WHERE video_id = ?",
            (video_id,),
        ).fetchone()
    finally:
        conn.close()


def get_video_for_thread(thread_id: int) -> str | None:
    conn = db_conn()
    try:
        row = conn.execute(
            "SELECT video_id FROM threads WHERE thread_id = ?", (thread_id,)
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def thread_exists_for_video(video_id: str) -> bool:
    conn = db_conn()
    try:
        row = conn.execute(
            "SELECT 1 FROM threads WHERE video_id = ? LIMIT 1", (video_id,)
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def save_thread(thread_id: int, video_id: str):
    conn = db_conn()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO threads (thread_id, video_id, created_at) VALUES (?, ?, ?)",
            (thread_id, video_id, int(time.time())),
        )
        conn.commit()
    finally:
        conn.close()


def save_transcript(video_id: str, handle: str, title: str, transcript: str):
    conn = db_conn()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO transcripts "
            "(video_id, channel_handle, title, video_url, transcript, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                video_id,
                handle,
                title,
                f"https://www.youtube.com/watch?v={video_id}",
                transcript,
                int(time.time()),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def parse_title_from_summary(content: str) -> str:
    first_line = content.split("\n", 1)[0]
    title = first_line.removeprefix("## ").strip()
    title = PART_SUFFIX_RE.sub("", title)
    return title


def split_for_discord(text: str, limit: int = 1900) -> list[str]:
    out = []
    while text:
        if len(text) <= limit:
            out.append(text)
            break
        cut = text.rfind("\n", 0, limit)
        if cut == -1:
            cut = text.rfind(" ", 0, limit)
        if cut == -1:
            cut = limit
        out.append(text[:cut])
        text = text[cut:].lstrip("\n ")
    return out


async def answer_question(channel: discord.abc.Messageable, video_id: str, question: str):
    row = get_transcript_row(video_id)
    if not row:
        await channel.send(
            "Sorry, I don't have the transcript for this video stored anymore."
        )
        return
    title, handle, transcript = row
    if len(transcript) > MAX_TRANSCRIPT_CHARS:
        transcript = transcript[:MAX_TRANSCRIPT_CHARS] + "\n[...transcript truncated]"

    async with channel.typing():
        try:
            msg = anthropic_client.messages.create(
                model=MODEL,
                max_tokens=1500,
                messages=[
                    {
                        "role": "user",
                        "content": QA_PROMPT.format(
                            title=title,
                            channel=handle,
                            transcript=transcript,
                            question=question,
                        ),
                    }
                ],
            )
            answer = msg.content[0].text.strip()
        except Exception as e:
            await channel.send(f"Error calling Claude: {e}")
            return

    for chunk in split_for_discord(answer):
        await channel.send(chunk)


async def backfill_existing_summaries(channel: discord.TextChannel):
    """Scan recent messages, create threads for summary posts that lack one,
    and fetch transcripts on demand for videos not yet in the DB.
    """
    print("Backfilling threads for existing summaries...")
    candidates = []
    async for message in channel.history(limit=BACKFILL_HISTORY_LIMIT, oldest_first=True):
        if message.webhook_id is None:
            continue
        if not message.content.startswith("## "):
            continue
        m = YOUTUBE_URL_RE.search(message.content)
        if not m:
            continue
        candidates.append((message, m.group(1)))

    print(f"  found {len(candidates)} summary message(s) to consider")

    seen_in_run: set[str] = set()
    created = 0
    for message, video_id in candidates:
        if video_id in seen_in_run:
            continue
        seen_in_run.add(video_id)

        if thread_exists_for_video(video_id):
            continue
        # If Discord already has a thread on this message (e.g. from a prior
        # bot run that didn't write to our DB), record it and move on.
        if message.thread is not None:
            save_thread(message.thread.id, video_id)
            continue

        title = parse_title_from_summary(message.content) or video_id
        handle_match = HANDLE_RE.search(message.content)
        handle = handle_match.group(1) if handle_match else "@unknown"

        # Make sure the transcript is in the DB; fetch it if not.
        if get_transcript_row(video_id) is None:
            print(f"  fetching transcript for backfill: {title!r}")
            try:
                chunks = await asyncio.to_thread(fetch_transcript_chunks, video_id)
            except Exception as e:
                print(f"  transcript fetch error: {e}")
                chunks = None
            if not chunks:
                print(f"  could not fetch transcript for {video_id}; skipping")
                continue
            save_transcript(video_id, handle, title, "\n".join(chunks))
            await asyncio.sleep(3)  # be polite to YouTube

        thread_name = f"Q&A: {title}"[:100]
        try:
            thread = await message.create_thread(name=thread_name)
        except discord.HTTPException as e:
            print(f"  failed to create thread for {video_id}: {e}")
            continue
        save_thread(thread.id, video_id)
        try:
            await thread.send(
                "Ask me anything about this video — I'll answer using the full transcript."
            )
        except discord.HTTPException:
            pass
        created += 1

    print(f"Backfill done: {created} new thread(s) created.")


@client.event
async def on_ready():
    print(f"Bot online as {client.user} (id={client.user.id})")
    print(f"Watching channel id {DISCORD_CHANNEL_ID}")
    channel = client.get_channel(DISCORD_CHANNEL_ID)
    if channel is None:
        try:
            channel = await client.fetch_channel(DISCORD_CHANNEL_ID)
        except Exception as e:
            print(f"Couldn't access target channel: {e}")
            return
    try:
        await backfill_existing_summaries(channel)
    except Exception as e:
        print(f"Backfill error: {e}")


@client.event
async def on_message(message: discord.Message):
    if message.author.id == (client.user.id if client.user else 0):
        return

    # Q&A inside an existing thread we created
    if isinstance(message.channel, discord.Thread):
        video_id = get_video_for_thread(message.channel.id)
        if not video_id:
            return  # thread we don't know about
        await answer_question(message.channel, video_id, message.content)
        return

    # New summary from the webhook → create a Q&A thread
    if message.channel.id != DISCORD_CHANNEL_ID:
        return
    if message.webhook_id is None:
        return  # only react to webhook messages
    if not message.content.startswith("## "):
        return
    m = YOUTUBE_URL_RE.search(message.content)
    if not m:
        return
    video_id = m.group(1)
    if thread_exists_for_video(video_id):
        return  # part 2+ of a multi-part summary; don't make another thread

    title = parse_title_from_summary(message.content) or video_id
    thread_name = f"Q&A: {title}"[:100]
    try:
        thread = await message.create_thread(name=thread_name)
    except discord.HTTPException as e:
        print(f"Failed to create thread for {video_id}: {e}")
        return
    save_thread(thread.id, video_id)
    print(f"Created thread {thread.id} for video {video_id} ({title!r})")
    try:
        await thread.send(
            "Ask me anything about this video — I'll answer using the full transcript."
        )
    except discord.HTTPException:
        pass


if __name__ == "__main__":
    client.run(DISCORD_BOT_TOKEN)
