"""Environment configuration. Secrets come ONLY from environment variables (.env)."""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader (no external dependency). Existing env vars win."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


_load_dotenv(BASE_DIR / ".env")


def _bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "")
    DATABASE_PATH = os.environ.get("DATABASE_PATH", str(BASE_DIR / "data" / "pumpera_leads.db"))
    BACKUP_DIR = os.environ.get("BACKUP_DIR", str(BASE_DIR / "backups"))
    SCREENSHOT_DIR = os.environ.get("SCREENSHOT_DIR", str(BASE_DIR / "data" / "screenshots"))

    GOOGLE_PLACES_API_KEY = os.environ.get("GOOGLE_PLACES_API_KEY", "")
    PAGESPEED_API_KEY = os.environ.get("PAGESPEED_API_KEY", "")
    GOOGLE_ROUTES_API_KEY = os.environ.get("GOOGLE_ROUTES_API_KEY", "")
    ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

    # Identify our crawler honestly. Set a real contact URL.
    CRAWLER_USER_AGENT = os.environ.get(
        "CRAWLER_USER_AGENT", "PumperaLeadsBot/1.0 (+https://www.pumpera.com/bot)"
    )

    RUN_WORKER_IN_APP = _bool("RUN_WORKER_IN_APP", True)
    SESSION_COOKIE_SECURE = _bool("SESSION_COOKIE_SECURE", False)
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    PERMANENT_SESSION_LIFETIME = 60 * 60 * 12  # 12 hours

    # Only for automated tests: lets the auditor reach a local test server.
    ALLOW_PRIVATE_NETWORK = _bool("ALLOW_PRIVATE_NETWORK_FOR_TESTS", False)
    TESTING = False


def integration_status(cfg) -> dict:
    """Which external services are configured (never returns the keys themselves)."""
    return {
        "google_places": bool(cfg.get("GOOGLE_PLACES_API_KEY")),
        "pagespeed": bool(cfg.get("PAGESPEED_API_KEY")),
        "google_routes": bool(cfg.get("GOOGLE_ROUTES_API_KEY")),
        "anthropic": bool(cfg.get("ANTHROPIC_API_KEY")),
    }
