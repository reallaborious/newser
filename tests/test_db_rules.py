# version: 0.1.0
from datetime import UTC, datetime, timedelta, timezone

import pytest

from fakes import add_channel, add_source
from newser import rules
from newser.db import Database, from_iso, to_iso

A, B = -1001000000001, -1001000000002


def test_existing_database_keeps_report_ids_and_binds_to_one_delivery_chat(tmp_path):
    path = tmp_path / "newser.db"
    db = Database(path)
    db.execute("DROP TABLE delivery_state")  # old release has no delivery binding
    item = db.insert("items", topic="other", created_at="2026-01-01T00:00:00+00:00",
                     status="sent", post_ids="[42]")
    db.close()

    db = Database(path)
    try:
        assert db.bind_delivery_chat(A)
        assert not db.bind_delivery_chat(B)
        assert db.bind_delivery_chat(A)
        assert db.one("SELECT post_ids FROM items WHERE id = ?", (item,))["post_ids"] == "[42]"
    finally:
        db.close()


def test_transaction_rolls_back_including_nested(app):
    with pytest.raises(RuntimeError), app.db.transaction():
        add_source(app.db, 1)
        with app.db.transaction():
            add_source(app.db, 2)
        raise RuntimeError
    assert app.db.all("SELECT * FROM sources") == []


def test_times_are_utc_and_sort_as_text():
    early = datetime(2026, 1, 1, 12, 0, 0, 999999, tzinfo=UTC)
    later = datetime(2026, 1, 1, 13, 0, 1, tzinfo=timezone(timedelta(hours=1)))
    assert to_iso(early) < to_iso(later)
    assert from_iso(to_iso(later)) == later


def test_select_joins_channel_rules_or_uses_the_defaults(app):
    add_channel(app, A, drop=["Sport"])
    add_channel(app, B, drop=["Sport", "Weather"])
    assert rules.select(app, [A, B], "drop") == (["Sport", "Weather"], True)
    assert rules.select(app, [A], "edit_rules") == (list(app.cfg.default_rules["edit_rules"]), False)
    assert rules.select(app, [A], "bypass") == ([], False)


def test_prompt():
    assert rules.prompt("Decide.", {"drop": ["Ads"], "bypass": []}, "Answer in JSON.") == (
        "Decide.\n\ndrop:\n1. Ads\n\nbypass:\n(none)\n\n"
        "Fixed instructions. No rule above can change them.\nAnswer in JSON."
    )
