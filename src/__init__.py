"""AI-Team runtime package."""

import sys

# Direct service launches bypass the package installer’s Python check.
if sys.version_info < (3, 12):  # noqa: UP036
    raise RuntimeError(
        "AI-Team requires Python 3.12 or newer. Recreate .venv with Python 3.12 "
        "and install the project from pyproject.toml before starting a service."
    )
