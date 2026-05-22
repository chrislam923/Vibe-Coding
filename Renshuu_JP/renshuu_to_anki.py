"""
Renshuu -> Claude -> Anki pipeline (file-based input).

Reads new search terms from new_terms.txt (one per line), generates a 7-field
dictionary entry per term using the Claude API, and pushes notes into the
"Renshuu JP" deck via the AnkiConnect add-on.

Run with: python renshuu_to_anki.py
Anki must be open with AnkiConnect installed (add-on code: 2055492159).

To populate new_terms.txt:
  - Ask the assistant in your Claude Code session to refresh it from renshuu, OR
  - Open renshuu's Recent Searches and paste terms into new_terms.txt
    (one term per line; lines starting with # are ignored).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import anthropic
import requests

# --- Config -----------------------------------------------------------------

SCRIPT_DIR = Path(__file__).parent
INPUT_FILE = SCRIPT_DIR / "new_terms.txt"
SEEN_FILE = SCRIPT_DIR / "seen.json"

DECK_NAME = "Renshuu JP"
NOTE_TYPE = "Renshuu JP"
ANKI_URL = "http://127.0.0.1:8765"

CLAUDE_MODEL = "claude-sonnet-4-6"

ENTRY_PROMPT = """You are a Japanese-to-English dictionary entry generator.

For the search term provided, output a JSON object with exactly these fields:

- term: the standard kanji/kana form (e.g. "暫く" not "しばらく" if kanji form is normal)
- reading: the hiragana/katakana reading (empty string if the term is already kana-only or English)
- pos: part of speech (e.g. "noun", "い-adjective", "transitive godan verb",
       "adverb", "expression", "proper noun (surname)", "noun (English)")
- definition: concise English definition. If multiple senses, number them "1) ... 2) ..."
- examples: 2-3 example sentences in Japanese with English translations.
            Format: "<JP sentence> — <EN translation>" separated by "<br>"
            (literal HTML break, since Anki renders HTML).
- similar: 3-5 similar/related Japanese words, comma-separated. Use kanji form
           with reading in parens if non-obvious, e.g. "騙す (だます), 偽る (いつわる)"

Special cases:
- If the term looks like a typo of a real word (e.g. "とずれる" -> "訪れる"),
  use the corrected form for `term` and note the typo at the end of `definition`.
- If the term is English (e.g. "vigor"), set reading="" and pos="noun (English)"
  and provide Japanese equivalents in the definition.
- If it's a proper noun / surname, mark pos accordingly.

Term to look up: {term}

Respond with ONLY the JSON object, no preamble or code fences."""


# --- Input file -------------------------------------------------------------

def read_input_terms() -> list[str]:
    if not INPUT_FILE.exists():
        # Bootstrap an empty file with instructions
        INPUT_FILE.write_text(
            "# Add new renshuu search terms below, one per line.\n"
            "# Lines starting with # are ignored. Blank lines are ignored.\n",
            encoding="utf-8",
        )
        return []
    terms: list[str] = []
    for raw in INPUT_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        terms.append(line)
    return terms


# --- Seen-terms persistence -------------------------------------------------

def load_seen() -> set[str]:
    if not SEEN_FILE.exists():
        return set()
    return set(json.loads(SEEN_FILE.read_text(encoding="utf-8")))


def save_seen(seen: set[str]) -> None:
    SEEN_FILE.write_text(
        json.dumps(sorted(seen), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


# --- Claude entry generation ------------------------------------------------

def generate_entry(client: anthropic.Anthropic, term: str) -> dict | None:
    """Returns a 7-field dict or None on failure."""
    try:
        resp = client.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=2048,
            messages=[{"role": "user", "content": ENTRY_PROMPT.format(term=term)}],
        )
        text = next(b.text for b in resp.content if b.type == "text").strip()
        # Strip code fences if Claude added them despite instructions
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
            text = text.strip()
        data = json.loads(text)
        # Build POS-based tags
        pos = data.get("pos", "").lower()
        tags = ["source::renshuu"]
        for keyword, tag in [
            ("noun", "pos::noun"), ("verb", "pos::verb"),
            ("adverb", "pos::adverb"), ("adjective", "pos::adjective"),
            ("conjunction", "pos::conjunction"), ("particle", "pos::particle"),
            ("expression", "pos::expression"), ("suffix", "pos::suffix"),
            ("proper noun", "pos::proper-noun"), ("mimetic", "pos::mimetic"),
            ("idiom", "pos::idiom"), ("slang", "pos::slang"),
            ("godan", "pos::godan"), ("ichidan", "pos::ichidan"),
            ("い-adjective", "pos::i-adjective"), ("な-adjective", "pos::na-adjective"),
        ]:
            if keyword in pos and tag not in tags:
                tags.append(tag)
        data["_tags"] = tags
        return data
    except Exception as e:
        print(f"    ! Claude error for '{term}': {e}")
        return None


# --- AnkiConnect ------------------------------------------------------------

def anki_invoke(action: str, **params) -> object:
    payload = {"action": action, "version": 6, "params": params}
    r = requests.post(ANKI_URL, json=payload, timeout=10)
    r.raise_for_status()
    res = r.json()
    if res.get("error"):
        raise RuntimeError(f"AnkiConnect error: {res['error']}")
    return res.get("result")


def fetch_existing_terms_in_deck() -> set[str]:
    """Return the set of Term-field values already present in the Anki deck."""
    note_ids = anki_invoke("findNotes", query=f'deck:"{DECK_NAME}"')
    if not note_ids:
        return set()
    infos = anki_invoke("notesInfo", notes=note_ids)
    existing = set()
    for info in infos or []:
        fields = info.get("fields", {})
        term = fields.get("Term", {}).get("value", "")
        if term:
            existing.add(term)
        # Also index by Reading, since we sometimes input kana that Claude
        # converts to kanji form (e.g., "つまみ" -> "摘み")
        reading = fields.get("Reading", {}).get("value", "")
        if reading:
            existing.add(reading)
    return existing


def push_to_anki(entry: dict) -> str:
    """Returns 'added', 'duplicate', or 'error'."""
    note = {
        "deckName": DECK_NAME,
        "modelName": NOTE_TYPE,
        "fields": {
            "Term": entry.get("term", ""),
            "Reading": entry.get("reading", ""),
            "POS": entry.get("pos", ""),
            "Definition": entry.get("definition", ""),
            "Examples": entry.get("examples", ""),
            "Similar": entry.get("similar", ""),
        },
        "tags": entry.get("_tags", ["source::renshuu"]),
        "options": {"allowDuplicate": False},
    }
    try:
        anki_invoke("addNote", note=note)
        return "added"
    except RuntimeError as e:
        if "duplicate" in str(e).lower():
            return "duplicate"
        print(f"    ! Anki error: {e}")
        return "error"
    except Exception as e:
        print(f"    ! Anki error: {e}")
        return "error"


# --- Main -------------------------------------------------------------------

def main() -> int:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ERROR: ANTHROPIC_API_KEY env var not set.")
        return 1

    # Sanity-check AnkiConnect
    try:
        anki_invoke("version")
    except Exception as e:
        print(f"ERROR: can't reach AnkiConnect at {ANKI_URL}.")
        print("  Make sure Anki is open and the AnkiConnect add-on is installed.")
        print(f"  Details: {e}")
        return 1

    input_terms = read_input_terms()
    if not input_terms:
        print(f"No terms in {INPUT_FILE.name}.")
        print("  Add search terms to that file (one per line) and re-run.")
        return 0

    seen = load_seen()

    # Sync seen.json with what's actually in the Anki deck. Anything already
    # in the deck (by Term or Reading) gets marked as seen so we don't waste
    # a Claude call only to have AnkiConnect reject it as a duplicate.
    print("Syncing with Anki deck...")
    try:
        existing = fetch_existing_terms_in_deck()
        before = len(seen)
        seen.update(t for t in input_terms if t in existing)
        if len(seen) > before:
            save_seen(seen)
            print(f"  marked {len(seen) - before} input term(s) as already-in-deck.")
    except Exception as e:
        print(f"  (warning: couldn't query Anki deck: {e})")

    new_terms = [t for t in input_terms if t not in seen]

    if not new_terms:
        print(f"\nNo new terms. ({len(input_terms)} terms in {INPUT_FILE.name}, "
              f"all already in seen.json or in deck.)")
        return 0

    print(f"Processing {len(new_terms)} new term(s):")
    for t in new_terms:
        print(f"  - {t}")
    print()

    client = anthropic.Anthropic()
    added = 0
    duplicates = 0
    failed: list[str] = []
    for term in new_terms:
        print(f"  '{term}'... ", end="", flush=True)
        entry = generate_entry(client, term)
        if entry is None:
            failed.append(term)
            print("(skipped)")
            continue
        result = push_to_anki(entry)
        if result == "added":
            added += 1
            seen.add(term)
            save_seen(seen)
            print("added")
        elif result == "duplicate":
            duplicates += 1
            seen.add(term)  # already in deck — don't retry
            save_seen(seen)
            print("already in deck (skipped)")
        else:
            failed.append(term)

    # Sync Anki at the end
    try:
        anki_invoke("sync")
        print("\nSynced to AnkiWeb.")
    except Exception as e:
        print(f"\n(sync failed, but notes are saved locally: {e})")

    print(f"\nDone. {added} added, {duplicates} already-existed, "
          f"{len(failed)} failed (out of {len(new_terms)}).")
    if failed:
        print(f"Failed: {', '.join(failed)}")
        print("(These were NOT marked as seen, so they'll retry on the next run.)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
