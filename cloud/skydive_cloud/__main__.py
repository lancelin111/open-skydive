"""Allow `python3 -m skydive_cloud` invocation."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
