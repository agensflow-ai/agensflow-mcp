"""Synthetic Flask-style entry point used by integration tests. Not real."""


def make_app():
    return {"name": "synthetic", "routes": ["/health", "/echo"]}


def handle_health():
    return {"status": "ok"}


def handle_echo(payload):
    return {"echo": payload}
