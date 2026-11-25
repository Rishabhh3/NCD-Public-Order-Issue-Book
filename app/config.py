"""All settings come from environment variables."""
import os


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://ncd:ncd@localhost:5432/ncd")
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
JWT_SECRET = os.environ.get("JWT_SECRET", "")
TOKEN_TTL_SECONDS = _int("TOKEN_TTL_SECONDS", 24 * 3600)
DB_POOL_MIN = _int("DB_POOL_MIN", 2)
DB_POOL_MAX = _int("DB_POOL_MAX", 20)
