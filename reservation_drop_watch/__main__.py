"""Module entrypoint for `python -m reservation_drop_watch`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
