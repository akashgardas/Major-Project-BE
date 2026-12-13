from sqlalchemy import inspect
from sqlalchemy.engine import Engine
from sqlalchemy.schema import CreateColumn

from app.models import Student


PROFILE_COLUMNS = (
    "educational_level", "interests", "learning_goals",
    "preferred_difficulty", "daily_learning_target",
)


def migrate_student_profile(engine: Engine) -> None:
    """Add nullable columns to existing PostgreSQL and SQLite student tables."""
    with engine.begin() as connection:
        dialect = connection.dialect
        if dialect.name == "sqlite":
            # Serialize inspection and DDL across SQLite startup workers.
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        existing = {column["name"] for column in inspect(connection).get_columns("students")}
        for name in PROFILE_COLUMNS:
            if name not in existing:
                definition = CreateColumn(Student.__table__.c[name]).compile(dialect=dialect)
                # Another PostgreSQL worker may have added the column after inspection.
                if_missing = "IF NOT EXISTS " if dialect.name == "postgresql" else ""
                connection.exec_driver_sql(f"ALTER TABLE students ADD COLUMN {if_missing}{definition}")
