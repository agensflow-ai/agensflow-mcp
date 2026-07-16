"""Synthetic utility functions used by integration tests. Not real."""


def slugify(s: str) -> str:
    return s.lower().replace(" ", "-")


def humanize_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f}{unit}"
        n //= 1024
    return f"{n}TB"
