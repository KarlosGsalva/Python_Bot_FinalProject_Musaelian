import subprocess
import sys
from textwrap import dedent


def test_notification_import_is_isolated() -> None:
    probe = dedent(
        """
        import sys

        import notification

        assert notification.__file__ is not None
        forbidden = {
            "marketplace", "telegram_gateway", "aiogram", "aiogram_dialog",
            "fastapi", "sqlalchemy", "psycopg", "redis", "httpx", "structlog", "loguru",
        }
        unexpected = forbidden.intersection(sys.modules)
        assert not unexpected, unexpected
        """
    )
    subprocess.run([sys.executable, "-I", "-B", "-c", probe], check=True)
