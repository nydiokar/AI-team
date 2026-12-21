#!/usr/bin/env python3
"""Redirect Claude's direct edits of the notes projections and boot handoffs."""

import json
import re
import sys
from pathlib import Path

START = "<!-- RECENT NOTES:"
END = "<!-- END RECENT NOTES -->"
PROJECTION = re.compile(re.escape(START) + r".*?" + re.escape(END), re.DOTALL)
SHIFT_HEADING = re.compile(r"^\s*#{1,6}\s+.*\bshift[ -]notes?\b", re.IGNORECASE | re.MULTILINE)


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        tool_input = payload["tool_input"]
        path = Path(tool_input["file_path"])
        if path.name != "NOTES_INDEX_GENERATED.md":
            if path.parts[-2:] != (".ai", "CONTEXT.md"):
                return 0
            before = path.read_text(encoding="utf-8")
            after = tool_input.get("content", before)
            for edit in tool_input.get("edits", [tool_input]):
                if old := edit.get("old_string"):
                    after = after.replace(
                        old, edit["new_string"], -1 if edit.get("replace_all") else 1
                    )
                elif SHIFT_HEADING.search(edit.get("new_string", "")):
                    after += "\n" + edit["new_string"]
            if not SHIFT_HEADING.search(after) and PROJECTION.findall(before) == PROJECTION.findall(
                after
            ):
                return 0
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return 0

    print(  # noqa: T203 — Claude hook response
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": (
                        "Use the notes skill to write handoffs in .ai/notes/. "
                        "Run uv run --locked python scripts/notes/notes_tool.py --render "
                        "to update the generated views."
                    ),
                }
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
