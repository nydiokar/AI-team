"""Write the .env of a new install from its preset. An existing file is never changed.

    python scripts/write_install_config.py --role standalone --out <file> NAME=VALUE ...

The CLI passes only the answers that a preset cannot know. Fixed values, new secrets and
the rules come from src/core/install_check.py, so they are defined once.
"""

import argparse
import os
import re
import secrets
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
# Always first: a PYTHONPATH from the shell may point to another copy.
sys.path.insert(0, str(_ROOT))

from src.core.install_check import PRESETS, Role, validate_config  # noqa: E402

# Characters that Compose and python-dotenv would not read back the same way.
_UNSAFE = re.compile(r"[\"'`$\\#\r\n]|^\s|\s$")


def render(role: Role, answers: dict[str, str]) -> str:
    preset = PRESETS[role]
    if missing := [name for name in preset.required if not answers.get(name)]:
        raise SystemExit(f"Missing: {', '.join(missing)}")
    if unsafe := [name for name, value in answers.items() if _UNSAFE.search(value)]:
        raise SystemExit(
            f"Quotes, $, #, backslashes and new lines are not supported in: {', '.join(unsafe)}"
        )
    values = {
        **preset.fixed,
        **{name: secrets.token_hex(32) for name in preset.secrets},
        **answers,
    }
    if problems := [c.message for c in validate_config(values, role) if c.status == "fail"]:
        raise SystemExit("\n".join(problems))
    return "".join(f"{name}={value}\n" for name, value in values.items())


def main() -> None:
    parser = argparse.ArgumentParser(description="Write the .env of a new install.")
    parser.add_argument("--role", required=True, choices=list(PRESETS))
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("answers", nargs="*", metavar="NAME=VALUE")
    args = parser.parse_args()
    if bad := [item for item in args.answers if "=" not in item]:
        parser.error(f"expected NAME=VALUE: {bad[0]}")
    content = render(args.role, dict(item.split("=", 1) for item in args.answers))
    # Complete before it is visible: a half-written file would be kept forever.
    draft = args.out.with_name(f"{args.out.name}.{os.getpid()}.new")
    descriptor = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(content)
        try:
            os.link(draft, args.out)
        except FileExistsError:
            raise SystemExit(f"{args.out} already exists and was not changed.") from None
    finally:
        draft.unlink()


if __name__ == "__main__":
    main()
