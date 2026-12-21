"""Allow ``python -m leanblueprint.webview`` without importing the Lakefile CLI."""

from . import main


if __name__ == "__main__":
    raise SystemExit(main())
