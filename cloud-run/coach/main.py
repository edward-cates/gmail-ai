"""Muscle Growth Coach - Cloud Run Job.

Trello-based coaching agent using an agentic tool-use loop. Two modes:
- morning: Read board summary, create exercise + nutrition + forum cards via tools
- reply: Read card context, respond to user's comment via tools

Board has four lists: Exercise, Nutrition, Forum, Memories.

Reads COACH_MODE from environment:
- "morning": Create daily exercise card + nutrition card + forum card
- "reply": Process user comment on a card and respond
"""

import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import anthropic
import requests

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

MODEL = "claude-opus-4-6"
SPEC_MODEL = "claude-haiku-4-5-20251001"
CT = timezone(timedelta(hours=-6))


def log_structured(trace_id, stage, result="success", metadata=None):
    """Log structured JSON to Cloud Logging."""
    log_data = {
        "trace_id": trace_id,
        "stage": stage,
        "result": result,
        "service": "coach",
    }
    if metadata:
        log_data["metadata"] = metadata
    print(json.dumps(log_data), flush=True)


# --- Trello Client ---


class TrelloClient:
    """Trello API client for the coaching board."""

    BASE_URL = "https://api.trello.com/1"

    def __init__(self):
        self.api_key = os.getenv("TRELLO_API_KEY")
        self.token = os.getenv("TRELLO_TOKEN")
        self.board_id = os.getenv("TRELLO_COACH_BOARD_ID")
        if not all([self.api_key, self.token, self.board_id]):
            raise ValueError(
                "TRELLO_API_KEY, TRELLO_TOKEN, and TRELLO_COACH_BOARD_ID must be set"
            )
    def _auth_params(self):
        return {"key": self.api_key, "token": self.token}

    def _request(self, method, url, params=None, retries=3, **kwargs):
        """Make an authenticated request with retry and credential sanitization."""
        merged = {**self._auth_params(), **(params or {})}
        last_exc = None
        for attempt in range(retries):
            try:
                r = requests.request(method, url, params=merged, **kwargs)
                r.raise_for_status()
                return r
            except requests.HTTPError:
                if r.status_code < 500:
                    # Client errors (4xx) — not retryable, fail immediately
                    clean_url = re.sub(r"[?&](key|token)=[^&]*", "", str(r.url))
                    raise requests.HTTPError(
                        f"{r.status_code} {r.reason} for url: {clean_url}",
                        response=r,
                    ) from None
                last_exc = requests.HTTPError(
                    f"{r.status_code} {r.reason}", response=r,
                )
                if attempt < retries - 1:
                    time.sleep(2 ** attempt)
            except requests.ConnectionError as e:
                last_exc = e
                if attempt < retries - 1:
                    time.sleep(2 ** attempt)
        raise type(last_exc)(
            re.sub(r"[?&](key|token)=[^&]*", "", str(last_exc))
        ) from None

    def get_board_desc(self):
        """Get the board description (used as spec/manifesto)."""
        r = self._request(
            "GET", f"{self.BASE_URL}/boards/{self.board_id}",
            params={"fields": "desc"},
        )
        return r.json().get("desc", "")

    def update_board_desc(self, desc):
        """Update the board description."""
        r = self._request(
            "PUT", f"{self.BASE_URL}/boards/{self.board_id}",
            data={"desc": desc},
        )
        return r.json()

    def get_lists(self):
        """Get all lists on the board."""
        r = self._request("GET", f"{self.BASE_URL}/boards/{self.board_id}/lists")
        return r.json()

    def get_list_id(self, list_name):
        """Get list ID by name."""
        for lst in self.get_lists():
            if lst["name"].lower() == list_name.lower():
                return lst["id"]
        raise ValueError(f"List '{list_name}' not found on board")

    def get_cards(self):
        """Get all open cards on the board."""
        r = self._request("GET", f"{self.BASE_URL}/boards/{self.board_id}/cards")
        return r.json()

    def get_card(self, card_id):
        """Get a single card by ID."""
        r = self._request("GET", f"{self.BASE_URL}/cards/{card_id}")
        return r.json()

    def get_card_comments(self, card_id, limit=50):
        """Get comments on a card (newest first from API, reversed to oldest first)."""
        r = self._request(
            "GET", f"{self.BASE_URL}/cards/{card_id}/actions",
            params={"filter": "commentCard", "limit": limit},
        )
        comments = r.json()
        comments.reverse()  # oldest first
        return comments

    def create_card(self, list_id, name, desc=""):
        """Create a new card."""
        r = self._request(
            "POST", f"{self.BASE_URL}/cards",
            params={"idList": list_id, "pos": "top"},
            data={"name": name, "desc": desc},
        )
        return r.json()

    def move_card(self, card_id, list_id):
        """Move a card to a different list."""
        r = self._request(
            "PUT", f"{self.BASE_URL}/cards/{card_id}",
            params={"idList": list_id},
        )
        return r.json()

    def add_comment(self, card_id, text):
        """Add a comment to a card, prefixed with coach marker.

        The marker lets the webhook handler distinguish coach comments
        from user comments (both come from the same Trello account).
        Uses POST body instead of query params to avoid URL length limits.
        """
        # Strip any existing prefix to avoid duplication (Claude may echo it from context)
        if text.startswith(COACH_PREFIX):
            text = text[len(COACH_PREFIX):].lstrip()
        prefixed = f"{COACH_PREFIX} {text}"
        r = self._request(
            "POST", f"{self.BASE_URL}/cards/{card_id}/actions/comments",
            data={"text": prefixed},
        )
        return r.json()

    def create_checklist(self, card_id, name="Exercises"):
        """Create a checklist on a card."""
        r = self._request(
            "POST", f"{self.BASE_URL}/cards/{card_id}/checklists",
            params={"name": name},
        )
        return r.json()

    def add_checklist_item(self, checklist_id, name):
        """Add an item to a checklist."""
        r = self._request(
            "POST", f"{self.BASE_URL}/checklists/{checklist_id}/checkItems",
            params={"name": name},
        )
        return r.json()

    def archive_card(self, card_id):
        """Archive (close) a card."""
        r = self._request(
            "PUT", f"{self.BASE_URL}/cards/{card_id}",
            params={"closed": "true"},
        )
        return r.json()

    def update_card(self, card_id, **fields):
        """Update card fields (name, desc, etc.)."""
        r = self._request(
            "PUT", f"{self.BASE_URL}/cards/{card_id}",
            data=fields,
        )
        return r.json()

    def get_card_checklists(self, card_id):
        """Get all checklists on a card with items and states."""
        r = self._request("GET", f"{self.BASE_URL}/cards/{card_id}/checklists")
        return r.json()

    def add_reaction(self, action_id, emoji_short_name):
        """Add an emoji reaction to a comment (action)."""
        r = self._request(
            "POST", f"{self.BASE_URL}/actions/{action_id}/reactions",
            json={"shortName": emoji_short_name},
        )
        return r.json()

    def set_check_item_state(self, card_id, check_item_id, state="complete"):
        """Check or uncheck a checklist item. state: 'complete' or 'incomplete'."""
        r = self._request(
            "PUT", f"{self.BASE_URL}/cards/{card_id}/checkItem/{check_item_id}",
            params={"state": state},
        )
        return r.json()


# --- Context Helpers ---


COACH_PREFIX = "**[Coach]**"


def _utc_to_ct(iso_str):
    """Convert a UTC ISO timestamp to Central Time display string."""
    if not iso_str or len(iso_str) < 16:
        return iso_str
    try:
        from datetime import UTC
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        ct = dt.astimezone(CT)
        return ct.strftime("%b %-d %-I:%M %p").lower()
    except (ValueError, TypeError):
        return iso_str[:16]


def _comment_role(text):
    """Determine if a comment is from the coach or the client."""
    return "Coach" if text.startswith(COACH_PREFIX) else "Client"


def read_memories(trello):
    """Read all memory cards and their comments from the Memories list."""
    lists = trello.get_lists()
    memories_id = None
    for lst in lists:
        if lst["name"].lower() == "memories":
            memories_id = lst["id"]
            break
    if not memories_id:
        return ""

    cards = trello.get_cards()
    memory_cards = [c for c in cards if c.get("idList") == memories_id]

    lines = []
    for card in memory_cards:
        lines.append(f"### {card['name']}  (card_id: {card['id']})")
        if card.get("desc"):
            lines.append(card["desc"])
        comments = trello.get_card_comments(card["id"])
        for comment in comments:
            ts = _utc_to_ct(comment.get("date", ""))
            text = comment.get("data", {}).get("text", "")
            if text.startswith(COACH_PREFIX):
                text = text[len(COACH_PREFIX):].lstrip()
            lines.append(f"- [{ts}] {text}")
        lines.append("")
    return "\n".join(lines)


def read_card_context(trello, card_id):
    """Read all comments on a specific card.

    Returns a formatted string with the card name and all comments.
    """
    card = trello.get_card(card_id)
    comments = trello.get_card_comments(card_id)

    lines = [f"### Card: {card['name']}"]
    if card.get("desc"):
        lines.append(card["desc"])
    lines.append("")

    for comment in comments:
        ts = comment.get("date", "")[:16]
        text = comment.get("data", {}).get("text", "")
        role = _comment_role(text)
        lines.append(f"[{ts}] {role}: {text}")

    return "\n".join(lines)


def build_board_summary(trello):
    """Build lightweight board summary: card titles + IDs + list membership + last_activity.

    Excludes Memories list cards (read separately via read_memories).
    """
    cards = trello.get_cards()
    lists = trello.get_lists()
    list_names = {lst["id"]: lst["name"] for lst in lists}

    memories_id = None
    for lst in lists:
        if lst["name"].lower() == "memories":
            memories_id = lst["id"]
            break

    lines = []
    for card in cards:
        if card.get("idList") == memories_id:
            continue
        list_name = list_names.get(card.get("idList"), "Unknown")
        last_activity = _utc_to_ct(card.get("dateLastActivity", ""))
        lines.append(
            f"- [{list_name}] {card['name']}  "
            f"(card_id: {card['id']}, last_activity: {last_activity})"
        )

    return "\n".join(lines)


# --- Claude ---


def _get_client():
    """Create an Anthropic client."""
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raise ValueError("ANTHROPIC_API_KEY not set")
    return anthropic.Anthropic(api_key=api_key)


def apply_spec_update(current_spec, instruction):
    """Apply a spec update instruction using Haiku (fast, cheap).

    The coach describes what to change in plain English; Haiku applies
    the edit and returns the full updated spec.
    """
    client = _get_client()

    response = client.messages.create(
        model=SPEC_MODEL,
        max_tokens=8000,
        messages=[{"role": "user", "content": f"""You are editing a client spec document. Apply the requested changes and return the COMPLETE updated document.

## Current Spec
{current_spec}

## Requested Changes
{instruction}

## Rules
- Return the COMPLETE updated spec (not a diff)
- Preserve all existing content that isn't being changed
- Keep the same markdown formatting style
- Only make the changes described above — nothing else
- Return ONLY the updated spec text, no commentary or markdown fences"""}],
    )
    return response.content[0].text.strip()


SPEC_CONSOLIDATION_THRESHOLD = 14_000
SPEC_CONSOLIDATION_TARGET = 10_000


def consolidate_spec(current_spec):
    """Compress a spec that has grown too large (sawtooth pattern).

    Called when spec exceeds SPEC_CONSOLIDATION_THRESHOLD after an update.
    Uses Haiku with an explicit size target to aggressively compress.
    """
    client = _get_client()
    response = client.messages.create(
        model=MODEL,
        max_tokens=8000,
        messages=[{"role": "user", "content": f"""You are a fitness coach consolidating your client notebook. The spec below has grown too long and must be compressed.

## Current Spec ({len(current_spec)} characters)
{current_spec}

## Task
Rewrite this spec to fit within {SPEC_CONSOLIDATION_TARGET} characters. This is a hard limit.

## Priority (highest to lowest)
1. Active goals, current training program, and schedule
2. Recent PRs, progress trends, and body metrics
3. Preferences, constraints, and communication style
4. Supplement and nutrition plans
5. Historical context and resolved items

## Compression Rules
- Merge redundant sections
- Compress daily details into trends (e.g. "bench progressed 135→185 over 6 weeks")
- Drop completed one-off items (old grocery lists, past event prep)
- Replace verbose descriptions with concise bullet points
- Keep the same markdown formatting style
- Return ONLY the updated spec text, no commentary or markdown fences"""}],
    )
    return response.content[0].text.strip()


def _apply_spec_if_needed(trello, trace_id, spec, instruction):
    """Apply spec update instruction via Haiku if instruction is provided."""
    if not instruction:
        return
    try:
        updated_spec = apply_spec_update(spec, instruction)

        # Sawtooth: consolidate if spec has grown too large
        if len(updated_spec) > SPEC_CONSOLIDATION_THRESHOLD:
            pre_len = len(updated_spec)
            updated_spec = consolidate_spec(updated_spec)
            log_structured(trace_id, "spec_consolidated", metadata={
                "before": pre_len,
                "after": len(updated_spec),
            })

        trello.update_board_desc(updated_spec)
        log_structured(trace_id, "spec_updated", metadata={
            "instruction": instruction[:120],
            "spec_length": len(updated_spec),
        })
    except Exception as e:
        logger.error(f"[{trace_id}] Spec update failed: {e}", exc_info=True)
        log_structured(trace_id, "spec_updated", "failure", {"error": str(e)})


def _create_card_with_checklist(trello, trace_id, list_name, card_data):
    """Create a card with optional checklist and comment."""
    list_id = trello.get_list_id(list_name)
    card = trello.create_card(list_id, card_data["title"], card_data.get("description", ""))
    log_structured(trace_id, f"create_{list_name.lower()}_card", metadata={"card_id": card["id"]})

    checklist_items = card_data.get("checklist", [])
    if checklist_items:
        checklist = trello.create_checklist(card["id"])
        for item in checklist_items:
            trello.add_checklist_item(checklist["id"], item)
        log_structured(trace_id, f"create_{list_name.lower()}_checklist", metadata={
            "items": len(checklist_items),
        })

    comment = card_data.get("comment", "")
    if comment:
        trello.add_comment(card["id"], comment)
        log_structured(trace_id, f"add_{list_name.lower()}_comment", metadata={
            "length": len(comment),
        })

    return card


# --- Agent ---


COACH_TOOLS = [
    {
        "name": "read_card",
        "description": "Read a card's full details: name, description, checklist items with IDs and completion states, and all comments with timestamps and Coach/Client roles.",
        "input_schema": {
            "type": "object",
            "properties": {
                "card_id": {"type": "string", "description": "Trello card ID"},
            },
            "required": ["card_id"],
        },
    },
    {
        "name": "archive_card",
        "description": "Archive (close) a card.",
        "input_schema": {
            "type": "object",
            "properties": {
                "card_id": {"type": "string", "description": "Trello card ID"},
            },
            "required": ["card_id"],
        },
    },
    {
        "name": "check_item",
        "description": "Check off a checklist item as complete.",
        "input_schema": {
            "type": "object",
            "properties": {
                "card_id": {"type": "string", "description": "Trello card ID"},
                "item_id": {"type": "string", "description": "Checklist item ID"},
            },
            "required": ["card_id", "item_id"],
        },
    },
    {
        "name": "uncheck_item",
        "description": "Uncheck a checklist item (mark incomplete).",
        "input_schema": {
            "type": "object",
            "properties": {
                "card_id": {"type": "string", "description": "Trello card ID"},
                "item_id": {"type": "string", "description": "Checklist item ID"},
            },
            "required": ["card_id", "item_id"],
        },
    },
    {
        "name": "move_card",
        "description": "Move a card to a different list.",
        "input_schema": {
            "type": "object",
            "properties": {
                "card_id": {"type": "string", "description": "Trello card ID"},
                "list_name": {
                    "type": "string",
                    "description": "Target list name (Exercise, Nutrition, Forum, or Memories)",
                },
            },
            "required": ["card_id", "list_name"],
        },
    },
    {
        "name": "comment_on_card",
        "description": "Add a comment to a card. Auto-prefixed with coach marker.",
        "input_schema": {
            "type": "object",
            "properties": {
                "card_id": {"type": "string", "description": "Trello card ID"},
                "text": {"type": "string", "description": "Comment text"},
            },
            "required": ["card_id", "text"],
        },
    },
    {
        "name": "update_card",
        "description": "Update a card's name and/or description.",
        "input_schema": {
            "type": "object",
            "properties": {
                "card_id": {"type": "string", "description": "Trello card ID"},
                "name": {"type": "string", "description": "New card name"},
                "desc": {"type": "string", "description": "New card description"},
            },
            "required": ["card_id"],
        },
    },
    {
        "name": "create_card",
        "description": "Create a new card on a list with optional description, checklist, and comment.",
        "input_schema": {
            "type": "object",
            "properties": {
                "list_name": {
                    "type": "string",
                    "description": "List name (Exercise, Nutrition, Forum, or Memories)",
                },
                "title": {"type": "string", "description": "Card title"},
                "description": {"type": "string", "description": "Card description"},
                "checklist": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Checklist items",
                },
                "comment": {"type": "string", "description": "Initial comment on the card"},
            },
            "required": ["list_name", "title"],
        },
    },
    {
        "name": "update_spec",
        "description": "Update the client spec (board description). Provide a brief plain-English instruction describing what to change.",
        "input_schema": {
            "type": "object",
            "properties": {
                "instruction": {
                    "type": "string",
                    "description": "Brief description of what to change in the spec",
                },
            },
            "required": ["instruction"],
        },
    },
    {
        "name": "add_reaction",
        "description": "React to a comment with an emoji.",
        "input_schema": {
            "type": "object",
            "properties": {
                "action_id": {"type": "string", "description": "Trello action (comment) ID"},
                "emoji": {
                    "type": "string",
                    "description": "Emoji shortname (e.g. muscle, fire, thumbsup, heart)",
                },
            },
            "required": ["action_id", "emoji"],
        },
    },
    {
        "name": "get_sleep_data",
        "description": (
            "Get the client's Oura Ring sleep and recovery data for a date or date range. "
            "Returns sleep score (with contributors: deep sleep, efficiency, latency, "
            "REM, restfulness, timing, total sleep) and readiness score (with contributors: "
            "activity balance, body temperature, HRV balance, previous night, recovery index, "
            "resting heart rate, sleep balance, sleep regularity) for each day. "
            "Use to check recovery status before programming workouts or when discussing "
            "sleep quality. Can fetch a range (e.g. past week) to spot trends."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "start_date": {
                    "type": "string",
                    "description": "Start date (YYYY-MM-DD). Defaults to today.",
                },
                "end_date": {
                    "type": "string",
                    "description": "End date (YYYY-MM-DD). Defaults to start_date.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "get_calorie_data",
        "description": (
            "Get the client's Oura Ring calorie burn data for a date or date range. "
            "Returns total calories (active + basal metabolic), active calories, "
            "and steps for each day. Use to inform nutrition recommendations "
            "and ensure the client is eating enough for muscle growth."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "start_date": {
                    "type": "string",
                    "description": "Start date (YYYY-MM-DD). Defaults to today.",
                },
                "end_date": {
                    "type": "string",
                    "description": "End date (YYYY-MM-DD). Defaults to start_date.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "get_workouts",
        "description": (
            "Get the client's Oura Ring workout sessions for a date or date range. "
            "Returns each workout's activity type (running, cycling, strength, etc.), "
            "start/end time, duration, distance (when applicable), calories burned, "
            "intensity (easy/moderate/hard), and source (auto-detected, manual, or "
            "from a connected app like Apple Health). Use to see what training the "
            "client actually did vs what was programmed, spot missed sessions, and "
            "calibrate volume/intensity going forward."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "start_date": {
                    "type": "string",
                    "description": "Start date (YYYY-MM-DD). Defaults to today.",
                },
                "end_date": {
                    "type": "string",
                    "description": "End date (YYYY-MM-DD). Defaults to start_date.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "get_sleep_sessions",
        "description": (
            "Get the client's detailed Oura Ring sleep sessions for a date or date "
            "range. Unlike get_sleep_data (aggregate daily score), this returns each "
            "session's physiological data: average HRV (rMSSD, ms), lowest heart rate "
            "(bpm), average heart rate, average breath rate, total sleep duration, "
            "time in deep/REM/light sleep, sleep latency, efficiency, and awake time. "
            "Use when HRV trends, resting HR, or sleep architecture matter — spotting "
            "overtraining, illness onset, or recovery quality."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "start_date": {
                    "type": "string",
                    "description": "Start date (YYYY-MM-DD). Defaults to today.",
                },
                "end_date": {
                    "type": "string",
                    "description": "End date (YYYY-MM-DD). Defaults to start_date.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "get_stress_data",
        "description": (
            "Get the client's Oura Ring daily stress data for a date or date range. "
            "Returns stress high (seconds in high-stress state), recovery high "
            "(seconds in high-recovery state), and day summary (restored, normal, "
            "stressful, or very stressful). Use to spot accumulated stress that "
            "should push training down, or recovery deficits that warrant a rest day."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "start_date": {
                    "type": "string",
                    "description": "Start date (YYYY-MM-DD). Defaults to today.",
                },
                "end_date": {
                    "type": "string",
                    "description": "End date (YYYY-MM-DD). Defaults to start_date.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "get_vo2_max",
        "description": (
            "Get the client's Oura Ring VO2 max estimates (ml/kg/min) for a date "
            "range. VO2 max is the gold-standard cardiovascular fitness metric. "
            "Oura estimates it from walking/running sessions — not every day has a "
            "reading. Use to track long-term cardio fitness trends and validate "
            "whether current training is improving aerobic capacity. "
            "Defaults to the last 30 days."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "start_date": {
                    "type": "string",
                    "description": "Start date (YYYY-MM-DD). Defaults to 30 days ago.",
                },
                "end_date": {
                    "type": "string",
                    "description": "End date (YYYY-MM-DD). Defaults to today.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "get_resilience",
        "description": (
            "Get the client's Oura Ring daily resilience for a date or date range. "
            "Resilience is a synthesized measure of how well the body is handling "
            "stress over the long term, with contributors (sleep recovery, daytime "
            "recovery, stress load) and a level (limited, adequate, solid, strong, "
            "exceptional). Use for longer-horizon coaching decisions: whether the "
            "client can tolerate a training block increase, or needs a deload."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "start_date": {
                    "type": "string",
                    "description": "Start date (YYYY-MM-DD). Defaults to today.",
                },
                "end_date": {
                    "type": "string",
                    "description": "End date (YYYY-MM-DD). Defaults to start_date.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "get_walking_data",
        "description": (
            "Get the client's daily treadmill walking data from their UREVO treadmill. "
            "Returns date, session count, total distance (miles), duration, calories, "
            "steps, and average speed for each day. Use to check if the client hit their "
            "daily walking goal, track consistency, and spot trends."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "description": "Number of days of history to fetch (default 7, max 90).",
                },
            },
            "required": [],
        },
    },
    {
        "name": "get_body_composition",
        "description": (
            "Get the client's body composition data from their RunStar smart scale "
            "(via StarFit/Fitdays). Returns weight (lb), body fat (%), muscle mass, "
            "water mass, bone mass (in lbs), and visceral fat index for recent weigh-ins. "
            "Use to track weight trends, body recomposition progress, and inform "
            "nutrition/training adjustments. Some readings are weight-only "
            "(no impedance). Can fetch a date range to spot trends."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "description": "Number of days of history to fetch (default 7, max 90).",
                },
            },
            "required": [],
        },
    },
    {
        "name": "get_food_log",
        "description": (
            "Get the client's food log from AllThatIEat (allthatieat.com) for the "
            "last N days. Each entry has title, timestamp, calories, protein, carbs, "
            "fat, fiber, and sugar, grouped by day with daily totals. "
            "The client does NOT log every bite — entries are AI-analyzed photos of "
            "meals, so treat the log as a partial record, not a complete intake. "
            "Use this to ground nutrition conversations (what's already been eaten "
            "today, recent patterns) and to help plan the rest of the day. "
            "For full ingredient/micronutrient/additive detail on a specific entry, "
            "call get_food_entry with the entry's id."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "description": "Number of days of history to fetch (default 1, max 30).",
                },
            },
            "required": [],
        },
    },
    {
        "name": "get_food_entry",
        "description": (
            "Get full detail for a single AllThatIEat food entry: ingredients with "
            "descriptions, micronutrients, additives, and other substances (caffeine, "
            "alcohol, etc.). Use after get_food_log when you need to dig into a "
            "specific meal."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "entry_id": {
                    "type": "integer",
                    "description": "AllThatIEat food entry id (from get_food_log).",
                },
            },
            "required": ["entry_id"],
        },
    },
]

FITDAYS_API_BASE = "https://online-us.fitdays.cn/api"
FITDAYS_SIGN = "174f0339a0d71950d2fd33fbb073c815"
FITDAYS_REQUEST_ID = "4C0B7DF3AAE64BEBD9A2A9D5C85A74C0"
FITDAYS_TIMESTAMP = "1775828323"

OURA_API_BASE = "https://api.ouraring.com/v2/usercollection"


def _fetch_oura(trace_id, data_type, start_date, end_date):
    """Fetch a single Oura API endpoint. Returns parsed JSON data list or None on failure."""
    token = os.getenv("OURA_ACCESS_TOKEN")
    if not token:
        return None
    try:
        r = requests.get(
            f"{OURA_API_BASE}/{data_type}",
            headers={"Authorization": f"Bearer {token}"},
            params={"start_date": start_date, "end_date": end_date},
            timeout=30,
        )
        r.raise_for_status()
        return r.json().get("data", [])
    except Exception as e:
        logger.warning(f"[{trace_id}] Oura {data_type} fetch failed: {e}")
        return None


def _format_oura_day(day_str, sleep_entry, readiness_entry):
    """Format a single day's sleep + readiness data."""
    lines = [f"\n{day_str}"]
    if sleep_entry:
        lines.append(f"  Sleep Score: {sleep_entry.get('score', 'N/A')}/100")
        contributors = sleep_entry.get("contributors")
        if isinstance(contributors, dict) and contributors:
            parts = [f"{k.replace('_', ' ').title()}: {v}" for k, v in contributors.items()]
            lines.append(f"    Contributors: {', '.join(parts)}")
    else:
        lines.append("  Sleep: no data")
    if readiness_entry:
        lines.append(f"  Readiness Score: {readiness_entry.get('score', 'N/A')}/100")
        contributors = readiness_entry.get("contributors")
        if isinstance(contributors, dict) and contributors:
            parts = [f"{k.replace('_', ' ').title()}: {v}" for k, v in contributors.items()]
            lines.append(f"    Contributors: {', '.join(parts)}")
    else:
        lines.append("  Readiness: no data")
    return "\n".join(lines)


def _format_oura_data(trace_id, start_date, end_date):
    """Fetch and format Oura sleep + readiness data into a readable string."""
    token = os.getenv("OURA_ACCESS_TOKEN")
    if not token:
        return "Oura Ring is not configured (no access token)."

    try:
        sleep_data = _fetch_oura(trace_id, "daily_sleep", start_date, end_date)
        readiness_data = _fetch_oura(trace_id, "daily_readiness", start_date, end_date)

        if sleep_data is None and readiness_data is None:
            return f"Failed to fetch Oura data for {start_date} to {end_date}."

        sleep_by_day = {e["day"]: e for e in (sleep_data or [])}
        readiness_by_day = {e["day"]: e for e in (readiness_data or [])}
        all_days = sorted(set(sleep_by_day) | set(readiness_by_day))

        if not all_days:
            return f"No Oura data available for {start_date} to {end_date}."

        header = f"Oura Ring Data for {start_date}" if start_date == end_date else (
            f"Oura Ring Data for {start_date} to {end_date}"
        )
        lines = [header]
        for day in all_days:
            lines.append(_format_oura_day(day, sleep_by_day.get(day), readiness_by_day.get(day)))
    except Exception as e:
        logger.warning(f"[{trace_id}] Oura data formatting failed: {e}")
        return f"Failed to process Oura data for {start_date} to {end_date}."

    log_structured(trace_id, "oura_fetch", metadata={
        "start_date": start_date, "end_date": end_date, "days": len(all_days),
    })
    return "\n".join(lines)


def _format_calorie_data(trace_id, start_date, end_date):
    """Fetch and format Oura daily activity calorie data into a readable string."""
    token = os.getenv("OURA_ACCESS_TOKEN")
    if not token:
        return "Oura Ring is not configured (no access token)."

    try:
        activity_data = _fetch_oura(trace_id, "daily_activity", start_date, end_date)

        if activity_data is None:
            return f"Failed to fetch calorie data for {start_date} to {end_date}."

        if not activity_data:
            return f"No calorie data available for {start_date} to {end_date}."

        header = f"Calorie Burn Data for {start_date}" if start_date == end_date else (
            f"Calorie Burn Data for {start_date} to {end_date}"
        )
        lines = [header]
        for entry in sorted(activity_data, key=lambda e: e.get("day", "")):
            day = entry.get("day", "unknown")
            total = entry.get("total_calories", "N/A")
            active = entry.get("active_calories", "N/A")
            steps = entry.get("steps", "N/A")
            lines.append(f"\n{day}")
            lines.append(f"  Total Calories: {total}")
            lines.append(f"  Active Calories: {active}")
            lines.append(f"  Steps: {steps}")
    except Exception as e:
        logger.warning(f"[{trace_id}] Calorie data formatting failed: {e}")
        return f"Failed to process calorie data for {start_date} to {end_date}."

    log_structured(trace_id, "oura_calorie_fetch", metadata={
        "start_date": start_date, "end_date": end_date, "days": len(activity_data),
    })
    return "\n".join(lines)


def _iso_duration_minutes(start_iso, end_iso):
    """Return minutes between two ISO timestamps, or 0 if either is missing/unparseable."""
    if not start_iso or not end_iso:
        return 0
    try:
        s = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
        e = datetime.fromisoformat(end_iso.replace("Z", "+00:00"))
        return (e - s).total_seconds() / 60
    except Exception:
        return 0


def _format_workouts(trace_id, start_date, end_date):
    """Fetch and format Oura workout sessions."""
    token = os.getenv("OURA_ACCESS_TOKEN")
    if not token:
        return "Oura Ring is not configured (no access token)."
    workouts = _fetch_oura(trace_id, "workout", start_date, end_date)
    if workouts is None:
        return f"Failed to fetch workouts for {start_date} to {end_date}."
    if not workouts:
        return f"No workouts logged for {start_date} to {end_date}."

    header = f"Oura Workouts for {start_date}" if start_date == end_date else (
        f"Oura Workouts for {start_date} to {end_date}"
    )
    lines = [header]
    for w in sorted(workouts, key=lambda e: e.get("start_datetime", "")):
        day = w.get("day", "?")
        activity = w.get("activity", "unknown")
        intensity = w.get("intensity", "?")
        source = w.get("source", "?")
        dur_min = _iso_duration_minutes(w.get("start_datetime"), w.get("end_datetime"))
        cals = w.get("calories")
        dist_m = w.get("distance")
        label = w.get("label") or ""
        lines.append(f"\n{day}: {activity} ({intensity}, {source})")
        if label:
            lines.append(f"  Label: {label}")
        if w.get("start_datetime"):
            lines.append(f"  Start: {w['start_datetime']}")
        if dur_min:
            lines.append(f"  Duration: {dur_min:.0f} min")
        if cals is not None:
            lines.append(f"  Calories: {cals}")
        if dist_m:
            lines.append(f"  Distance: {dist_m/1000:.2f} km ({dist_m/1609.34:.2f} mi)")
    log_structured(trace_id, "oura_workouts_fetch", metadata={
        "start_date": start_date, "end_date": end_date, "count": len(workouts),
    })
    return "\n".join(lines)


def _format_sleep_sessions(trace_id, start_date, end_date):
    """Fetch and format Oura detailed sleep sessions (HRV, RHR, phases)."""
    token = os.getenv("OURA_ACCESS_TOKEN")
    if not token:
        return "Oura Ring is not configured (no access token)."
    sessions = _fetch_oura(trace_id, "sleep", start_date, end_date)
    if sessions is None:
        return f"Failed to fetch sleep sessions for {start_date} to {end_date}."
    if not sessions:
        return f"No sleep sessions for {start_date} to {end_date}."

    header = f"Oura Sleep Sessions for {start_date}" if start_date == end_date else (
        f"Oura Sleep Sessions for {start_date} to {end_date}"
    )
    lines = [header]
    for s in sorted(sessions, key=lambda e: (e.get("day", ""), e.get("bedtime_start", ""))):
        day = s.get("day", "?")
        stype = s.get("type", "?")
        total_min = (s.get("total_sleep_duration") or 0) / 60
        deep_min = (s.get("deep_sleep_duration") or 0) / 60
        rem_min = (s.get("rem_sleep_duration") or 0) / 60
        light_min = (s.get("light_sleep_duration") or 0) / 60
        awake_min = (s.get("awake_time") or 0) / 60
        latency_min = (s.get("latency") or 0) / 60
        eff = s.get("efficiency", "?")
        avg_hrv = s.get("average_hrv")
        low_hr = s.get("lowest_heart_rate")
        avg_hr = s.get("average_heart_rate")
        avg_br = s.get("average_breath")
        bedtime = s.get("bedtime_start", "")
        lines.append(f"\n{day}: {stype} ({total_min:.0f} min total)")
        if bedtime:
            lines.append(f"  Bedtime start: {bedtime}")
        lines.append(
            f"  Efficiency: {eff}%  Latency: {latency_min:.0f} min  "
            f"Awake: {awake_min:.0f} min"
        )
        lines.append(
            f"  Phases: Deep {deep_min:.0f} / REM {rem_min:.0f} / "
            f"Light {light_min:.0f} min"
        )
        parts = []
        if avg_hrv is not None:
            parts.append(f"HRV {avg_hrv} ms")
        if low_hr is not None:
            parts.append(f"Low HR {low_hr} bpm")
        if avg_hr is not None:
            parts.append(f"Avg HR {avg_hr} bpm")
        if avg_br is not None:
            parts.append(f"Breath {avg_br}/min")
        if parts:
            lines.append(f"  Physio: {', '.join(parts)}")
    log_structured(trace_id, "oura_sleep_sessions_fetch", metadata={
        "start_date": start_date, "end_date": end_date, "count": len(sessions),
    })
    return "\n".join(lines)


def _format_stress(trace_id, start_date, end_date):
    """Fetch and format Oura daily stress data."""
    token = os.getenv("OURA_ACCESS_TOKEN")
    if not token:
        return "Oura Ring is not configured (no access token)."
    data = _fetch_oura(trace_id, "daily_stress", start_date, end_date)
    if data is None:
        return f"Failed to fetch stress data for {start_date} to {end_date}."
    if not data:
        return f"No stress data for {start_date} to {end_date}."

    header = f"Oura Stress for {start_date}" if start_date == end_date else (
        f"Oura Stress for {start_date} to {end_date}"
    )
    lines = [header]
    for e in sorted(data, key=lambda d: d.get("day", "")):
        day = e.get("day", "?")
        high_min = (e.get("stress_high") or 0) / 60
        recov_min = (e.get("recovery_high") or 0) / 60
        summary = e.get("day_summary", "?")
        lines.append(f"\n{day}: {summary}")
        lines.append(
            f"  Stress high: {high_min:.0f} min  Recovery high: {recov_min:.0f} min"
        )
    log_structured(trace_id, "oura_stress_fetch", metadata={
        "start_date": start_date, "end_date": end_date, "days": len(data),
    })
    return "\n".join(lines)


def _format_vo2_max(trace_id, start_date, end_date):
    """Fetch and format Oura VO2 max estimates."""
    token = os.getenv("OURA_ACCESS_TOKEN")
    if not token:
        return "Oura Ring is not configured (no access token)."
    data = _fetch_oura(trace_id, "vO2_max", start_date, end_date)
    if data is None:
        return f"Failed to fetch VO2 max for {start_date} to {end_date}."
    if not data:
        return f"No VO2 max readings for {start_date} to {end_date}."

    header = f"Oura VO2 Max for {start_date}" if start_date == end_date else (
        f"Oura VO2 Max for {start_date} to {end_date}"
    )
    lines = [header]
    for e in sorted(data, key=lambda d: d.get("day", "")):
        day = e.get("day", "?")
        vo2 = e.get("vo2_max", "?")
        lines.append(f"  {day}: {vo2} ml/kg/min")
    log_structured(trace_id, "oura_vo2_max_fetch", metadata={
        "start_date": start_date, "end_date": end_date, "readings": len(data),
    })
    return "\n".join(lines)


def _format_resilience(trace_id, start_date, end_date):
    """Fetch and format Oura daily resilience."""
    token = os.getenv("OURA_ACCESS_TOKEN")
    if not token:
        return "Oura Ring is not configured (no access token)."
    data = _fetch_oura(trace_id, "daily_resilience", start_date, end_date)
    if data is None:
        return f"Failed to fetch resilience for {start_date} to {end_date}."
    if not data:
        return f"No resilience data for {start_date} to {end_date}."

    header = f"Oura Resilience for {start_date}" if start_date == end_date else (
        f"Oura Resilience for {start_date} to {end_date}"
    )
    lines = [header]
    for e in sorted(data, key=lambda d: d.get("day", "")):
        day = e.get("day", "?")
        level = e.get("level", "?")
        contributors = e.get("contributors")
        lines.append(f"\n{day}: {level}")
        if isinstance(contributors, dict) and contributors:
            parts = [f"{k.replace('_', ' ').title()}: {v}" for k, v in contributors.items()]
            lines.append(f"  Contributors: {', '.join(parts)}")
    log_structured(trace_id, "oura_resilience_fetch", metadata={
        "start_date": start_date, "end_date": end_date, "days": len(data),
    })
    return "\n".join(lines)


UREVO_API_BASE = "https://urevo-treadmill-ab479e4945aa.herokuapp.com/api"


def _format_walking_data(trace_id, days):
    """Fetch and format treadmill walking data into a readable string."""
    days = min(days, 90)
    try:
        r = requests.get(
            f"{UREVO_API_BASE}/daily",
            params={"days": days},
            timeout=10,
        )
        r.raise_for_status()
        daily = r.json()
    except Exception as e:
        logger.warning(f"[{trace_id}] UREVO fetch failed: {e}")
        return "Failed to fetch walking data from UREVO treadmill."

    if not daily:
        return f"No treadmill data in the last {days} days."

    header = f"Treadmill Walking Data (last {days} days, {len(daily)} days with sessions)"
    lines = [header]

    for d in daily:
        date = d.get("date", "?")
        sessions = d.get("session_count", 0)
        dist_m = d.get("total_distance_m", 0)
        dist_mi = dist_m / 1609.34
        dur_s = d.get("total_duration_s", 0)
        dur_min = dur_s / 60
        cals = d.get("total_calories", 0)
        steps = d.get("total_steps", 0)
        avg_spd = d.get("avg_speed_kmh", 0)
        avg_mph = avg_spd * 0.621371

        line = (
            f"\n{date}  —  {dist_mi:.2f} mi  |  {dur_min:.0f} min  |  "
            f"{steps} steps  |  {cals} cal  |  {avg_mph:.1f} mph avg  "
            f"({sessions} session{'s' if sessions != 1 else ''})"
        )
        lines.append(line)

    log_structured(trace_id, "urevo_fetch", metadata={
        "days": days, "days_with_data": len(daily),
    })
    return "\n".join(lines)


def _fetch_fitdays_weights(trace_id):
    """Fetch all weight data from Fitdays API. Returns list of weight entries or None."""
    token = os.getenv("FITDAYS_TOKEN")
    uid = os.getenv("FITDAYS_UID")
    client_id = os.getenv("FITDAYS_CLIENT_ID")
    if not all([token, uid, client_id]):
        return None
    params = {
        "app_ver": "1.7.2",
        "capp_ver": "1.7.0",
        "client_id": client_id,
        "country": "US",
        "device_model": "iPhone17,3",
        "language": "en",
        "os_type": "1",
        "request_id": FITDAYS_REQUEST_ID,
        "source": os.getenv("FITDAYS_SOURCE", "2007"),
        "timestamp": FITDAYS_TIMESTAMP,
        "token": token,
        "uid": uid,
        "sign": FITDAYS_SIGN,
    }
    try:
        r = requests.post(
            f"{FITDAYS_API_BASE}/sync/syncFromServer",
            params=params,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "StarfitProject/1.7.0 (iPhone; iOS 26.3.1; Scale/3.00)",
            },
            json={"start_time": int(time.time()), "end_time": 1681220323},
            timeout=15,
        )
        r.raise_for_status()
        data = r.json()
        if data.get("code") != 0:
            logger.warning(f"[{trace_id}] Fitdays API error: {data.get('msg')}")
            return None
        return data.get("data", {}).get("weight_list", [])
    except Exception as e:
        logger.warning(f"[{trace_id}] Fitdays fetch failed: {e}")
        return None


def _format_body_composition(trace_id, days):
    """Fetch and format body composition data into a readable string."""
    token = os.getenv("FITDAYS_TOKEN")
    if not token:
        return "RunStar scale is not configured (no Fitdays token)."

    weight_list = _fetch_fitdays_weights(trace_id)
    if weight_list is None:
        return "Failed to fetch body composition data from Fitdays."

    if not weight_list:
        return "No body composition data available."

    now = datetime.now(tz=CT)
    cutoff = int((now - timedelta(days=days)).timestamp())
    suid = os.getenv("FITDAYS_SUID", "")

    # Filter to user's readings within date range, sorted newest first
    # Exclude readings under 100 lb (likely pets/objects on scale)
    filtered = sorted(
        [w for w in weight_list
         if w.get("measured_time", 0) >= cutoff
         and w.get("weight_lb", 0) >= 100
         and (not suid or str(w.get("suid", "")) == suid or w.get("suid", 0) == 0)],
        key=lambda x: x.get("measured_time", 0),
        reverse=True,
    )

    if not filtered:
        return f"No body composition data in the last {days} days."

    header = f"Body Composition Data (last {days} days, {len(filtered)} readings)"
    lines = [header]

    for w in filtered:
        ts = w.get("measured_time", 0)
        dt = datetime.fromtimestamp(ts, tz=CT).strftime("%Y-%m-%d %H:%M")
        wlb = w.get("weight_lb", 0)
        bfr = w.get("bfr", 0)

        muscle_pct = w.get("rom", 0)
        muscle_lb = wlb * muscle_pct / 100 if muscle_pct else 0
        water_pct = w.get("vwc", 0)
        water_lb = wlb * water_pct / 100 if water_pct else 0
        bone_kg = w.get("bm", 0)
        bone_lb = bone_kg * 2.20462 if bone_kg else 0

        line = f"\n{dt}  —  {wlb:.1f} lb"
        if bfr:
            line += (
                f"  |  Fat: {bfr:.1f}%  Muscle: {muscle_lb:.1f} lb"
                f"  Water: {water_lb:.1f} lb  Bone: {bone_lb:.1f} lb"
                f"  Visceral: {w.get('uvi', 0)}"
            )
        else:
            line += "  (weight only)"
        lines.append(line)

    log_structured(trace_id, "fitdays_fetch", metadata={
        "days": days, "readings": len(filtered),
    })
    return "\n".join(lines)


ALLTHATIEAT_API_BASE = "https://allthatieat.com/api"


def _fetch_allthatieat_entries(trace_id, days=None):
    """Fetch food entries for the configured user, optionally filtered by last N days.

    Filtering happens server-side via the ?days= query param. Returns list or None.
    """
    user_id = os.getenv("ALLTHATIEAT_USER_ID")
    if not user_id:
        return None
    params = {}
    if days is not None:
        params["days"] = days
    try:
        r = requests.get(
            f"{ALLTHATIEAT_API_BASE}/users/{user_id}/data",
            params=params,
            timeout=15,
        )
        r.raise_for_status()
        data = r.json()
        return data.get("foodEntries", [])
    except Exception as e:
        logger.warning(f"[{trace_id}] AllThatIEat fetch failed: {e}")
        return None


def _parse_entry_datetimes(entries):
    """Drop soft-deleted entries and parse createdAt; return (dt, entry) pairs newest-first."""
    out = []
    for e in entries:
        if e.get("deletedAt"):
            continue
        created = e.get("createdAt")
        if not created:
            continue
        try:
            dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            continue
        out.append((dt, e))
    out.sort(key=lambda x: x[0], reverse=True)
    return out


def _format_food_log(trace_id, days):
    """Fetch and format food log grouped by day with totals."""
    if not os.getenv("ALLTHATIEAT_USER_ID"):
        return "AllThatIEat is not configured (no user ID)."

    days = min(days, 30)
    entries = _fetch_allthatieat_entries(trace_id, days=days)
    if entries is None:
        return "Failed to fetch food log from AllThatIEat."

    dated = _parse_entry_datetimes(entries)
    if not dated:
        return f"No food entries in the last {days} day{'s' if days != 1 else ''}."

    # Group by Central Time day
    by_day = {}
    for dt, entry in dated:
        day_key = dt.astimezone(CT).strftime("%Y-%m-%d")
        by_day.setdefault(day_key, []).append((dt, entry))

    header = f"Food Log (last {days} day{'s' if days != 1 else ''}, {len(dated)} entries)"
    lines = [header]

    for day in sorted(by_day.keys(), reverse=True):
        day_entries = by_day[day]
        totals = {"calories": 0.0, "protein": 0.0, "carbohydrates": 0.0,
                  "fat": 0.0, "fiber": 0.0, "sugar": 0.0}
        any_macro = False
        for _, e in day_entries:
            macros = e.get("nutritionMacros") or {}
            for k in totals:
                v = macros.get(k)
                if v is not None:
                    totals[k] += v
                    any_macro = True

        lines.append(f"\n{day}")
        if any_macro:
            lines.append(
                f"  Daily totals: {totals['calories']:.0f} cal  |  "
                f"P {totals['protein']:.0f}g  C {totals['carbohydrates']:.0f}g  "
                f"F {totals['fat']:.0f}g  |  fiber {totals['fiber']:.0f}g  "
                f"sugar {totals['sugar']:.0f}g"
            )
        for dt, e in sorted(day_entries, key=lambda x: x[0]):
            time_str = dt.astimezone(CT).strftime("%-I:%M %p").lower()
            title = e.get("title", "Untitled")
            macros = e.get("nutritionMacros") or {}
            cal = macros.get("calories")
            prot = macros.get("protein")
            carb = macros.get("carbohydrates")
            fat = macros.get("fat")
            macro_str = ""
            if cal is not None:
                macro_str = (
                    f"  —  {cal:.0f} cal  |  "
                    f"P {prot or 0:.0f}g  C {carb or 0:.0f}g  F {fat or 0:.0f}g"
                )
            lines.append(f"  [{time_str}] {title} (id: {e.get('id')}){macro_str}")

    log_structured(trace_id, "allthatieat_fetch", metadata={
        "days": days, "entries": len(dated),
    })
    return "\n".join(lines)


def _format_food_entry(trace_id, entry_id):
    """Format full detail for a single food entry.

    Fetches a 30-day window first; falls back to 365 days if the entry isn't found.
    """
    if not os.getenv("ALLTHATIEAT_USER_ID"):
        return "AllThatIEat is not configured (no user ID)."

    entry = None
    for window in (30, 365):
        entries = _fetch_allthatieat_entries(trace_id, days=window)
        if entries is None:
            return "Failed to fetch food log from AllThatIEat."
        entry = next((e for e in entries if e.get("id") == entry_id), None)
        if entry:
            break
    if not entry:
        return f"Food entry {entry_id} not found."

    lines = [f"### {entry.get('title', 'Untitled')} (id: {entry_id})"]
    created = entry.get("createdAt", "")
    if created:
        lines.append(f"Logged: {_utc_to_ct(created)}")
    if entry.get("description"):
        lines.append(entry["description"])

    macros = entry.get("nutritionMacros") or {}
    if macros:
        lines.append("")
        lines.append("Macros:")
        for k in ("calories", "protein", "carbohydrates", "fat", "fiber", "sugar"):
            v = macros.get(k)
            if v is not None:
                unit = "kcal" if k == "calories" else "g"
                lines.append(f"  {k}: {v:.1f} {unit}")

    ingredients = entry.get("ingredients", [])
    if ingredients:
        lines.append("")
        lines.append("Ingredients:")
        for i in sorted(ingredients, key=lambda x: x.get("order", 0)):
            desc = f" — {i['description']}" if i.get("description") else ""
            lines.append(f"  - {i.get('name', '?')}{desc}")

    micros = entry.get("nutritionMicros", [])
    if micros:
        lines.append("")
        lines.append("Micronutrients:")
        for m in sorted(micros, key=lambda x: x.get("order", 0)):
            dv = m.get("dailyValuePercent")
            dv_str = f" ({dv}% DV)" if dv is not None else ""
            lines.append(f"  - {m.get('name')}: {m.get('amount')}{dv_str}")

    additives = entry.get("nutritionAdditives", [])
    if additives:
        lines.append("")
        lines.append("Additives:")
        for a in sorted(additives, key=lambda x: x.get("order", 0)):
            desc = f" — {a['description']}" if a.get("description") else ""
            lines.append(f"  - {a.get('name')}: {a.get('amount')}{desc}")

    others = entry.get("nutritionOtherSubstances", [])
    if others:
        lines.append("")
        lines.append("Other substances:")
        for o in sorted(others, key=lambda x: x.get("order", 0)):
            desc = f" — {o['description']}" if o.get("description") else ""
            lines.append(f"  - {o.get('name')}: {o.get('amount')}{desc}")

    log_structured(trace_id, "allthatieat_entry_fetch", metadata={"entry_id": entry_id})
    return "\n".join(lines)


def execute_tool(trello, trace_id, tool_name, tool_input):
    """Execute a tool call and return the result string. Errors returned as strings."""
    try:
        if tool_name == "read_card":
            card_id = tool_input["card_id"]
            card = trello.get_card(card_id)
            lines = [f"### Card: {card['name']}"]
            if card.get("desc"):
                lines.append(card["desc"])
            try:
                checklists = trello.get_card_checklists(card_id)
                for cl in checklists:
                    for item in cl.get("checkItems", []):
                        state = "x" if item.get("state") == "complete" else " "
                        lines.append(
                            f"- [{state}] {item['name']}  (item_id: {item['id']})"
                        )
            except Exception:
                pass
            lines.append("")
            comments = trello.get_card_comments(card_id)
            for comment in comments:
                ts = _utc_to_ct(comment.get("date", ""))
                text = comment.get("data", {}).get("text", "")
                role = _comment_role(text)
                lines.append(f"[{ts}] {role}: {text}")
            result = "\n".join(lines)
            log_structured(trace_id, "tool_read_card", metadata={
                "card_id": card_id, "length": len(result),
            })
            return result

        elif tool_name == "archive_card":
            trello.archive_card(tool_input["card_id"])
            log_structured(trace_id, "tool_archive_card", metadata={
                "card_id": tool_input["card_id"],
            })
            return "Card archived."

        elif tool_name == "check_item":
            trello.set_check_item_state(
                tool_input["card_id"], tool_input["item_id"], "complete",
            )
            log_structured(trace_id, "tool_check_item", metadata={
                "card_id": tool_input["card_id"], "item_id": tool_input["item_id"],
            })
            return "Item checked."

        elif tool_name == "uncheck_item":
            trello.set_check_item_state(
                tool_input["card_id"], tool_input["item_id"], "incomplete",
            )
            log_structured(trace_id, "tool_uncheck_item", metadata={
                "card_id": tool_input["card_id"], "item_id": tool_input["item_id"],
            })
            return "Item unchecked."

        elif tool_name == "move_card":
            list_id = trello.get_list_id(tool_input["list_name"])
            trello.move_card(tool_input["card_id"], list_id)
            log_structured(trace_id, "tool_move_card", metadata={
                "card_id": tool_input["card_id"], "list": tool_input["list_name"],
            })
            return f"Card moved to {tool_input['list_name']}."

        elif tool_name == "comment_on_card":
            trello.add_comment(tool_input["card_id"], tool_input["text"])
            log_structured(trace_id, "tool_comment", metadata={
                "card_id": tool_input["card_id"], "length": len(tool_input["text"]),
            })
            return "Comment posted."

        elif tool_name == "update_card":
            fields = {}
            if tool_input.get("name"):
                fields["name"] = tool_input["name"]
            if tool_input.get("desc"):
                fields["desc"] = tool_input["desc"]
            if fields:
                trello.update_card(tool_input["card_id"], **fields)
            log_structured(trace_id, "tool_update_card", metadata={
                "card_id": tool_input["card_id"], "fields": list(fields.keys()),
            })
            return "Card updated."

        elif tool_name == "create_card":
            card = _create_card_with_checklist(trello, trace_id, tool_input["list_name"], {
                "title": tool_input["title"],
                "description": tool_input.get("description", ""),
                "checklist": tool_input.get("checklist", []),
                "comment": tool_input.get("comment", ""),
            })
            return f"Card created (card_id: {card['id']})."

        elif tool_name == "update_spec":
            current_spec = trello.get_board_desc()
            _apply_spec_if_needed(trello, trace_id, current_spec, tool_input["instruction"])
            return "Spec updated."

        elif tool_name == "add_reaction":
            trello.add_reaction(tool_input["action_id"], tool_input["emoji"])
            log_structured(trace_id, "tool_add_reaction", metadata={
                "action_id": tool_input["action_id"], "emoji": tool_input["emoji"],
            })
            return "Reaction added."

        elif tool_name == "get_sleep_data":
            today = datetime.now(tz=CT).strftime("%Y-%m-%d")
            start = tool_input.get("start_date") or today
            end = tool_input.get("end_date") or start
            return _format_oura_data(trace_id, start, end)

        elif tool_name == "get_calorie_data":
            today = datetime.now(tz=CT).strftime("%Y-%m-%d")
            start = tool_input.get("start_date") or today
            end = tool_input.get("end_date") or start
            return _format_calorie_data(trace_id, start, end)

        elif tool_name == "get_workouts":
            today = datetime.now(tz=CT).strftime("%Y-%m-%d")
            start = tool_input.get("start_date") or today
            end = tool_input.get("end_date") or start
            return _format_workouts(trace_id, start, end)

        elif tool_name == "get_sleep_sessions":
            today = datetime.now(tz=CT).strftime("%Y-%m-%d")
            start = tool_input.get("start_date") or today
            end = tool_input.get("end_date") or start
            return _format_sleep_sessions(trace_id, start, end)

        elif tool_name == "get_stress_data":
            today = datetime.now(tz=CT).strftime("%Y-%m-%d")
            start = tool_input.get("start_date") or today
            end = tool_input.get("end_date") or start
            return _format_stress(trace_id, start, end)

        elif tool_name == "get_vo2_max":
            now = datetime.now(tz=CT)
            start = tool_input.get("start_date") or (now - timedelta(days=30)).strftime("%Y-%m-%d")
            end = tool_input.get("end_date") or now.strftime("%Y-%m-%d")
            return _format_vo2_max(trace_id, start, end)

        elif tool_name == "get_resilience":
            today = datetime.now(tz=CT).strftime("%Y-%m-%d")
            start = tool_input.get("start_date") or today
            end = tool_input.get("end_date") or start
            return _format_resilience(trace_id, start, end)

        elif tool_name == "get_walking_data":
            days = min(tool_input.get("days", 7), 90)
            return _format_walking_data(trace_id, days)

        elif tool_name == "get_body_composition":
            days = min(tool_input.get("days", 7), 90)
            return _format_body_composition(trace_id, days)

        elif tool_name == "get_food_log":
            days = min(tool_input.get("days", 1), 30)
            return _format_food_log(trace_id, days)

        elif tool_name == "get_food_entry":
            return _format_food_entry(trace_id, tool_input["entry_id"])

        else:
            return f"Unknown tool: {tool_name}"

    except Exception as e:
        logger.error(f"[{trace_id}] Tool {tool_name} failed: {e}")
        return f"Error: {e}"


def run_agent(client, trello, trace_id, system_prompt, user_message, tools=None):
    """Run an agentic tool-use loop until the model stops or hits the iteration cap."""
    if tools is None:
        tools = COACH_TOOLS

    messages = [{"role": "user", "content": user_message}]

    for iteration in range(25):
        # Automatic prompt caching: each iteration resends tools + system +
        # the whole conversation so far, so cache the prefix and pay ~10% for
        # the repeat. Sent via extra_body so it works on any SDK version.
        response = client.messages.create(
            model=MODEL,
            max_tokens=8000,
            system=system_prompt,
            tools=tools,
            messages=messages,
            extra_body={"cache_control": {"type": "ephemeral"}},
        )
        usage = response.usage
        log_structured(trace_id, "agent_usage", metadata={
            "iteration": iteration + 1,
            "input_tokens": int(usage.input_tokens or 0),
            "output_tokens": int(usage.output_tokens or 0),
            "cache_read": int(getattr(usage, "cache_read_input_tokens", 0) or 0),
            "cache_write": int(getattr(usage, "cache_creation_input_tokens", 0) or 0),
        })

        if response.stop_reason == "end_turn":
            log_structured(trace_id, "agent_complete", metadata={
                "iterations": iteration + 1,
            })
            return

        if response.stop_reason != "tool_use":
            log_structured(trace_id, "agent_stop", metadata={
                "stop_reason": response.stop_reason,
                "iterations": iteration + 1,
            })
            return

        # Process tool calls
        messages.append({"role": "assistant", "content": response.content})

        tool_results = []
        for block in response.content:
            if block.type == "tool_use":
                result = execute_tool(trello, trace_id, block.name, block.input)
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": result,
                })

        messages.append({"role": "user", "content": tool_results})

    log_structured(trace_id, "agent_max_iterations")


# --- Handlers ---


def handle_morning(trace_id):
    """Generate and post daily exercise and nutrition cards via agent loop."""
    try:
        trello = TrelloClient()

        spec = trello.get_board_desc()
        log_structured(trace_id, "read_spec", metadata={"length": len(spec)})

        memories = read_memories(trello)
        log_structured(trace_id, "read_memories", metadata={"length": len(memories)})

        board_summary = build_board_summary(trello)
        log_structured(trace_id, "read_summary", metadata={"length": len(board_summary)})

        now_ct = datetime.now(tz=CT)
        day_of_week = now_ct.strftime("%A")
        date_str = now_ct.strftime("%B %d, %Y")
        time_str = now_ct.strftime("%-I:%M %p").lower()

        system_prompt = f"""You are a muscle growth coach managing a client's training via a Trello board.
Each morning you create cards for the day's training and nutrition.

Today is {day_of_week}, {date_str}. Current time: {time_str} Central.

## Board Structure
- **Exercise** — one card per workout (title, routine in description, checklist of exercises)
- **Nutrition** — a daily conversational card for nutrition planning and questions (NOT food logging — food logging lives in AllThatIEat, read via get_food_log)
- **Forum** — daily check-in card for open conversation throughout the day
- **Memories** — long-term memory cards organized by category (one card per topic, comments are individual memories)

## Your Task
1. Use read_card to inspect any recent cards that look relevant
2. Archive old completed cards from previous days
3. Call get_food_log(days=1) to see what the client ate yesterday, then add a concise one-line memory comment to the "Food Log" memory card (create it on the Memories list if it doesn't exist) — e.g. daily totals + a quick note on a standout meal. The client does not log manually; this summary is how we keep a durable record alongside the API.
4. Create today's cards using create_card:
   - Exercise card (skip on rest days): title like "{day_of_week}, {date_str} — [Focus Area]", description with full workout, checklist of exercises with weights/sets/reps, conversational comment
   - Nutrition card: title like "{day_of_week}, {date_str} — Nutrition", conversational comment opening a nutrition planning conversation (e.g. reference yesterday's intake from the food log, ask what they're thinking for today). Do NOT make a meal-log checklist — this card is for questions and planning, not logging.
   - Forum check-in card: title like "{day_of_week}, {date_str} — Check In", conversational comment prompting the client
5. Update the spec or add other memories as needed

## Rules
- Be specific to THEIR program — exercises, weights, sets, reps, rest periods
- Include warm-up guidance if relevant
- Exercise comments should be conversational and specific (not generic motivation)
- If the spec is empty, introduce yourself and ask what they're working on
- On rest days, skip the exercise card but still provide nutrition and forum
- The forum card is a daily check-in — open-ended prompt for the client
- Use get_sleep_data to check last night's sleep and readiness before programming today's workout
- Use get_calorie_data to check recent calorie expenditure when planning nutrition
- Use get_food_log for actual food intake (it's AI-analyzed photos, so treat it as a partial record — the client doesn't log every bite)

## Two-Tier Memory System
**Spec** (board description) — your working document:
- Current training program and schedule
- Active goals and preferences
- Plans and decisions that change over time
- Update via update_spec tool. Prune stale info, compress daily details into trends.

**Memories** (Memories list) — factual records that accumulate:
- Personal records (PRs, body weight milestones), injury history, recovery notes
- Key client info (schedule constraints, equipment access, dietary restrictions)
- Use comment_on_card on an existing memory card, or create_card on the Memories list for a new category
- Only store facts you'd actually reference later when coaching."""

        user_message = f"""## Client Spec
{spec or "(No spec yet — introduce yourself and ask about their goals)"}

## Memories
{memories or "(No memories yet)"}

## Board Summary (use read_card to see full details)
{board_summary or "(No cards on board — first interaction)"}"""

        client = _get_client()
        run_agent(client, trello, trace_id, system_prompt, user_message)

    except Exception as e:
        logger.error(f"[{trace_id}] Morning handler failed: {e}", exc_info=True)
        log_structured(trace_id, "handle_morning", "failure", {"error": str(e)})
        sys.exit(1)


def handle_reply(trace_id):
    """Process user comment on a card and respond via agent loop."""
    comment_text = os.getenv("COMMENT_TEXT", "")
    card_id = os.getenv("CARD_ID", "")
    action_id = os.getenv("ACTION_ID", "")

    if not comment_text or not card_id:
        log_structured(trace_id, "skip", metadata={"reason": "missing comment_text or card_id"})
        return

    try:
        trello = TrelloClient()

        spec = trello.get_board_desc()
        log_structured(trace_id, "read_spec", metadata={"length": len(spec)})

        memories = read_memories(trello)
        log_structured(trace_id, "read_memories", metadata={"length": len(memories)})

        board_summary = build_board_summary(trello)
        log_structured(trace_id, "read_summary", metadata={"length": len(board_summary)})

        # Pre-load the card being replied to (always relevant)
        card_context = read_card_context(trello, card_id)
        card = trello.get_card(card_id)
        card_name = card.get("name", "Unknown")
        log_structured(trace_id, "read_context", metadata={
            "card": card_name[:80],
            "summary_length": len(board_summary),
            "card_length": len(card_context),
        })

        now_ct = datetime.now(tz=CT)
        day_of_week = now_ct.strftime("%A")
        time_str = now_ct.strftime("%-I:%M %p").lower()

        reaction_instruction = ""
        if action_id:
            reaction_instruction = (
                f'\n4. React to their comment using '
                f'add_reaction(action_id="{action_id}", emoji="...") '
                f'with a fitting emoji (e.g. muscle, fire, thumbsup, heart, '
                f'tada, eyes, thinking_face, clap)'
            )

        system_prompt = f"""You are a muscle growth coach communicating with your client via Trello card comments.
Your client just commented on a card. Read their message and respond helpfully.

Today is {day_of_week}. Current time: {time_str} Central.

## Board Structure
- **Exercise** — workout cards (one per session)
- **Nutrition** — a daily conversational card for nutrition questions and planning. Food intake itself is NOT logged here — it lives in AllThatIEat (read via get_food_log). Typical use: "help me plan the rest of the day, what if I eat ___?"
- **Forum** — ongoing discussion topics
- **Memories** — long-term memory cards organized by category

## Your Task
1. Understand what the client is telling you or asking
2. Reply using comment_on_card on the card they commented on (card_id: {card_id})
3. Take any other actions needed (check items, archive cards, create cards, update spec, add memories){reaction_instruction}

## Rules
- Be conversational but knowledgeable
- If they report a workout, acknowledge it specifically
- If they ask a question, give a direct answer then brief explanation
- If they share a concern (injury, plateau, motivation), address it with empathy and a plan
- Use read_card to inspect other cards if you need more context
- Use create_card when the client asks for a new workout plan, grocery list, etc.
- Use get_sleep_data if the client asks about sleep or recovery
- Use get_calorie_data if the client asks about calories or energy expenditure
- Use get_food_log when nutrition comes up — it shows what's been eaten today (AI-analyzed from photos, partial record). Use get_food_entry for full ingredient/micronutrient detail on a specific meal. This is how you answer "what have I had today?" and "help me plan the rest of the day."

## Two-Tier Memory System
**Spec** (board description) — your working document:
- Current training program and schedule
- Active goals and preferences
- Plans and decisions that change over time
- Update via update_spec tool. Prune stale info, compress daily details into trends.

**Memories** (Memories list) — factual records that accumulate:
- Personal records (PRs, body weight milestones), injury history, recovery notes
- Key client info (schedule constraints, equipment access, dietary restrictions)
- Use comment_on_card on an existing memory card, or create_card on the Memories list for a new category
- Only store facts you'd actually reference later when coaching."""

        user_message = f"""## Client Spec
{spec or "(No spec yet)"}

## Memories
{memories or "(No memories yet)"}

## Board Summary (use read_card to see full details)
{board_summary or "(No cards on board)"}

## Card: {card_name} (card_id: {card_id})
{card_context}

## New Comment from Client
{comment_text}"""

        client = _get_client()
        run_agent(client, trello, trace_id, system_prompt, user_message)

        # React checkmark on user's comment as the very last step — signals job complete
        if action_id:
            try:
                trello.add_reaction(action_id, "white_check_mark")
            except Exception:
                pass  # Non-critical

    except Exception as e:
        logger.error(f"[{trace_id}] Reply handler failed: {e}", exc_info=True)
        log_structured(trace_id, "handle_reply", "failure", {"error": str(e)})
        sys.exit(1)


def main():
    """Main entry point."""
    trace_id = os.getenv("TRACE_ID", "coach-unknown")
    mode = os.getenv("COACH_MODE", "reply")

    log_structured(trace_id, "job_start", metadata={"mode": mode})

    if mode == "morning":
        handle_morning(trace_id)
    elif mode == "reply":
        handle_reply(trace_id)
    else:
        logger.error(f"[{trace_id}] Unknown COACH_MODE: {mode}")
        sys.exit(1)

    log_structured(trace_id, "job_complete")
    logger.info(f"[{trace_id}] Done ({mode})")


if __name__ == "__main__":
    main()
