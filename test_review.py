"""Tests for the operator review (review.py): read-only, no network."""

import json
import tempfile
import time
import unittest
from pathlib import Path

from bot import database
from review import review

CHAT = -100123


class FakeTelegram:
    def __init__(self, statuses=None):
        self.statuses = statuses or {}
        self.calls = []

    def call(self, method, **params):
        self.calls.append((method, params))
        if method == "getChatMember":
            return {"status": self.statuses.get(params["user_id"], "member")}
        raise AssertionError(method)


def decision(db, identity, created, verdict, reason, snapshot=None, event="1"):
    with db:
        db.execute(
            "INSERT INTO decisions(chat,identity,event,created,verdict,downgrade,"
            "category,basis,model,reason,snapshot) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                CHAT,
                identity,
                event,
                created,
                verdict,
                None,
                "other",
                "message",
                "model",
                reason,
                json.dumps(snapshot) if snapshot else None,
            ),
        )


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = database(Path(self.temp.name) / "state.sqlite3")

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def observe(self, identity, sent):
        with self.db:
            self.db.execute(
                "INSERT INTO subjects(chat,identity) VALUES (?,?)", (CHAT, identity)
            )
            self.db.execute(
                "INSERT INTO observations(chat,identity,event,message,sent,counted)"
                " VALUES (?,?,?,?,?,1)",
                (CHAT, identity, "1", 1, sent),
            )

    def test_kicked_identity_without_bot_ban_is_a_miss(self):
        now = time.time()
        self.observe("user:1", now - 60)
        self.observe("user:2", now - 60)
        self.observe("user:3", now - 60)
        decision(self.db, "user:1", now - 30, "clean", "out of scope", {"message": {"text": "hi"}})
        with self.db:
            # user:1 was kicked later by a moderator, no case.
            # user:2 was banned by the bot itself.
            self.db.execute(
                "INSERT INTO cases(chat,identity,phase,source_message) VALUES (?,?,?,?)",
                (CHAT, "user:2", "banned", None),
            )
            # user:3 was kicked but is exempt (restored).
            self.db.execute("UPDATE subjects SET exempt=1 WHERE identity='user:3'")
            self.db.execute(
                "INSERT INTO cases(chat,identity,phase,reason,source_message)"
                " VALUES (?,?,?,?,?)",
                (CHAT, "user:3", "restored", "Restored", None),
            )
        tg = FakeTelegram({1: "kicked", 2: "kicked", 3: "kicked"})
        result = review(self.db, 7, tg)
        self.assertEqual([m["identity"] for m in result["misses"]], ["user:1"])
        miss = result["misses"][0]
        self.assertEqual(miss["last_decision"]["verdict"], "clean")
        self.assertEqual(miss["snapshot"]["message"]["text"], "hi")

    def test_warning_and_clean_before_ban_are_listed(self):
        now = time.time()
        self.observe("user:4", now - 100)
        self.observe("user:5", now - 100)
        decision(self.db, "user:4", now - 90, "clean", "joke reply")
        decision(self.db, "user:5", now - 90, "suspicious", "vote opened")
        with self.db:
            self.db.execute(
                "INSERT INTO cases(chat,identity,phase,reason,source_message,review_message)"
                " VALUES (?,?,?,?,?,?)",
                (CHAT, "user:5", "expired", "vote expired", 1, 77),
            )
        result = review(self.db, 7, FakeTelegram())
        self.assertEqual(len(result["warnings"]), 1)
        self.assertEqual(result["warnings"][0]["phase"], "expired")
        self.assertEqual(result["clean_before_ban"], [])


if __name__ == "__main__":
    unittest.main()
