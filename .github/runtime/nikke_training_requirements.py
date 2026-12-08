"""Generate canonical headless training requirements from repository pins."""
from pathlib import Path

ALLOWED = (b"playwright", b"gspread", b"google-auth")


def generate(source: bytes) -> bytes:
    pins = {}
    for line in source.splitlines():
        name, op, version = line.strip().partition(b"==")
        if name not in ALLOWED:
            continue
        if not op or not version or name in pins:
            raise ValueError(f"Invalid or duplicate training requirement: {name.decode()}")
        pins[name] = version
    if set(pins) != set(ALLOWED) or pins[b"playwright"] != b"1.41.2":
        raise ValueError("Unexpected training dependencies; review runtime pins")
    pins[b"playwright"] = b"1.65.3"
    return b"".join(name + b"==" + pins[name] + b"\n" for name in ALLOWED)


if __name__ == "__main__":
    Path(".github/runtime/nikke_actions_requirements.txt").write_bytes(generate(Path("requirements.txt").read_bytes()))
