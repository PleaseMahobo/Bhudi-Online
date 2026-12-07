import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))


# SQLite does not implement PostgreSQL's now() server function. Register an
# equivalent only on SQLite test connections so all model defaults behave
# consistently across the suite without changing production model defaults.
from datetime import datetime, timezone

from sqlalchemy import event
from sqlalchemy.engine import Engine


@event.listens_for(Engine, "connect")
def _register_sqlite_now(dbapi_connection, _connection_record):
    if dbapi_connection.__class__.__module__.split(".", 1)[0] == "sqlite3":
        dbapi_connection.create_function(
            "now",
            0,
            lambda: datetime.now(timezone.utc).replace(tzinfo=None).isoformat(" "),
        )
