import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import Session

from app.core.database import Base
from app.core.tutor_message_migration import migrate_tutor_message_order
from app.models import Student, TutorConversation
from app.orchestration.student_state import StudentState
from app.services.conversation_service import get_conversation_messages, get_recent_messages, save_chat_exchange


NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)


class ConversationOrderTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        self.addCleanup(self.engine.dispose)
        self.db = self.enterContext(Session(self.engine))

    def seed_conversation(self):
        owner = Student(id="owner-id", name="Example Student", email="owner@example.test")
        self.db.add(owner)
        self.db.flush()
        self.db.add(TutorConversation(id="conversation", student_id=owner.id, document_ids=[]))
        self.db.commit()
        return owner

    def test_equal_timestamps_preserve_exchange_order_in_transcript_and_memory(self):
        Base.metadata.create_all(self.engine)
        owner = self.seed_conversation()
        # Deliberately make the random IDs sort replies before their questions.
        ids = [
            "f0000000-0000-4000-8000-000000000001",
            "a0000000-0000-4000-8000-000000000001",
            "e0000000-0000-4000-8000-000000000002",
            "b0000000-0000-4000-8000-000000000002",
        ]
        with (
            patch("app.services.conversation_service.datetime") as clock,
            patch("app.models.uuid4", side_effect=ids),
        ):
            clock.now.return_value = NOW
            save_chat_exchange(self.db, owner.id, "conversation", "First question", "First answer", [])
            save_chat_exchange(self.db, owner.id, "conversation", "Second question", "Second answer", [])

        expected = ["First question", "First answer", "Second question", "Second answer"]
        transcript = get_conversation_messages(self.db, owner.id, "conversation")
        self.assertEqual([row.content for row in transcript], expected)
        self.assertEqual([row.role for row in transcript], ["user", "assistant", "user", "assistant"])
        self.assertEqual([row.position for row in transcript], [1, 2, 3, 4])
        self.assertEqual(len({row.created_at for row in transcript}), 1)
        self.assertEqual([row.content for row in get_recent_messages(self.db, owner.id, "conversation", 3)], expected[-3:])
        conversation = self.db.get(TutorConversation, "conversation")
        memory = StudentState(self.db, owner).tutor(conversation, "Please continue.")
        self.assertEqual([turn.content for turn in memory.history], expected)

        with self.assertRaises(LookupError):
            save_chat_exchange(self.db, "another-student", "conversation", "Foreign prompt", "Foreign reply", [])
        with self.assertRaises(LookupError):
            get_recent_messages(self.db, "another-student", "conversation")
        self.assertEqual([row.content for row in get_conversation_messages(self.db, owner.id, "conversation")], expected)

    def test_additive_migration_keeps_legacy_messages_ahead_of_new_exchanges(self):
        Base.metadata.create_all(self.engine, tables=[Student.__table__, TutorConversation.__table__])
        owner = self.seed_conversation()
        owner_id = owner.id
        self.db.rollback()
        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE tutor_messages (id VARCHAR(50) PRIMARY KEY, conversation_id VARCHAR(50) NOT NULL, "
                "role VARCHAR(20) NOT NULL, content TEXT NOT NULL, sources JSON NOT NULL, created_at DATETIME NOT NULL)"
            )
            connection.exec_driver_sql(
                "INSERT INTO tutor_messages VALUES (?, 'conversation', ?, ?, '[]', '2030-01-01 00:00:00')",
                [("a-legacy", "assistant", "Legacy answer"), ("z-legacy", "user", "Legacy question")],
            )

        migrate_tutor_message_order(self.engine)
        migrate_tutor_message_order(self.engine)
        with patch("app.services.conversation_service.datetime") as clock:
            clock.now.return_value = NOW
            save_chat_exchange(self.db, owner_id, "conversation", "New question", "New answer", [])
        rows = get_conversation_messages(self.db, owner_id, "conversation")
        self.assertEqual([row.id for row in rows[:2]], ["z-legacy", "a-legacy"])
        self.assertEqual([row.content for row in rows], ["Legacy question", "Legacy answer", "New question", "New answer"])
        self.assertEqual([row.position for row in rows], [None, None, 1, 2])
        self.assertIn("uq_tutor_messages_conversation_position",
                      {item["name"] for item in inspect(self.engine).get_indexes("tutor_messages")})
