from sqlalchemy import inspect
from sqlalchemy.engine import Engine
from sqlalchemy.schema import CreateIndex

from app.models import TutorMessage


def migrate_tutor_message_order(engine: Engine) -> None:
    """Add positions for new exchanges without guessing historic positions."""
    with engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        existing = {column["name"] for column in inspect(connection).get_columns("tutor_messages")}
        if "position" not in existing:
            if_missing = "IF NOT EXISTS " if connection.dialect.name == "postgresql" else ""
            connection.exec_driver_sql(f"ALTER TABLE tutor_messages ADD COLUMN {if_missing}position INTEGER")

        index = next(
            item for item in TutorMessage.__table__.indexes if item.name == "uq_tutor_messages_conversation_position"
        )
        connection.execute(CreateIndex(index, if_not_exists=True))
