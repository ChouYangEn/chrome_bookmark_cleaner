import os
from pathlib import Path


def load_dotenv(path=Path(__file__).resolve().parent / ".env"):
    """Tiny .env loader (no dependency): KEY=VALUE lines, # comments, optional quotes and
    `export ` prefix. Variables already set in the real environment win."""
    try:
        lines = Path(path).read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if key and value and key not in os.environ:  # empty value = "use the default"
            os.environ[key] = value


load_dotenv()  # must run before importing app (app.config reads os.environ at import)

from app import create_app  # noqa: E402

app = create_app()

if __name__ == "__main__":
    app.run(debug=True, host="127.0.0.1", port=5000, threaded=True)
