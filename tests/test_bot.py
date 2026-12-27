import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import bot, database

USER = 42
TRANSACTION = {
    "date": "2026-11-27", "type": "Expense", "category": "Groceries",
    "amount": 250.0, "paid_via": "UPI", "description": "spent 250",
}


@pytest.fixture(autouse=True)
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(bot, "ALLOWED_USER_ID", USER)
    database.initialize_database()


def make_update(user_id=USER):
    update = MagicMock()
    update.effective_user.id = user_id
    update.effective_message.reply_text = AsyncMock()
    return update


def add(message_id, failed):
    database.save_pending_transaction(USER, message_id, TRANSACTION)
    database.mark_transaction_saving(USER, message_id)
    if failed:
        database.mark_transaction_failed(USER, message_id)


def test_retry_saves_only_failed(monkeypatch):
    add(1, failed=True)
    add(2, failed=False)  # still 'saving'
    save = MagicMock(return_value={"status": "saved", "row": 2})
    monkeypatch.setattr(bot, "save_transaction", save)
    asyncio.run(bot.retry(make_update(), MagicMock()))
    assert save.call_count == 1
    assert [r["status"] for r in database.get_recoverable_transactions()] == ["saving"]


def test_failed_retry_stays_recoverable(monkeypatch):
    add(1, failed=True)
    monkeypatch.setattr(bot, "save_transaction", MagicMock(side_effect=RuntimeError))
    update = make_update()
    asyncio.run(bot.retry(update, MagicMock()))
    assert database.get_recoverable_transactions()[0]["status"] == "failed"
    assert "Not recovered: 1" in update.effective_message.reply_text.call_args.args[0]


def test_retry_rejects_other_users(monkeypatch):
    add(1, failed=True)
    save = MagicMock()
    monkeypatch.setattr(bot, "save_transaction", save)
    asyncio.run(bot.retry(make_update(user_id=7), MagicMock()))
    save.assert_not_called()


def test_automatic_retry_saves_failed_and_notifies(monkeypatch):
    add(1, failed=True)
    add(2, failed=False)  # still 'saving'
    save = MagicMock(return_value={"status": "saved", "row": 2})
    monkeypatch.setattr(bot, "save_transaction", save)
    monkeypatch.setattr(bot, "AUTO_RETRY_SECONDS", 0.01)
    application = MagicMock(bot_data={})
    application.bot.send_message = AsyncMock()

    async def run():
        task = asyncio.create_task(bot.retry_failed_periodically(application))
        await asyncio.sleep(0.2)
        task.cancel()

    asyncio.run(run())
    assert save.call_count == 1
    application.bot.send_message.assert_awaited_once()


def test_permanent_error_pauses_auto_retry_and_allows_manual_retry(monkeypatch):
    from app.sheets import TableFullError

    database.save_pending_transaction(USER, 1, TRANSACTION)
    update = make_update()
    update.effective_message.text = "YES"

    monkeypatch.setattr(
        bot,
        "save_transaction",
        MagicMock(side_effect=TableFullError("Transaction table is full.")),
    )
    asyncio.run(bot.handle_confirmation(update, MagicMock()))

    assert database.get_recoverable_transactions()[0]["status"] == "permanent_failed"
    assert "Auto-retry is paused" in update.effective_message.reply_text.call_args.args[0]

    # Auto-retry must skip permanent_failed rows.
    save = MagicMock(return_value={"status": "saved", "row": 2})
    monkeypatch.setattr(bot, "save_transaction", save)
    monkeypatch.setattr(bot, "AUTO_RETRY_SECONDS", 0.01)
    application = MagicMock(bot_data={})
    application.bot.send_message = AsyncMock()

    async def run():
        task = asyncio.create_task(bot.retry_failed_periodically(application))
        await asyncio.sleep(0.05)
        task.cancel()

    asyncio.run(run())
    save.assert_not_called()

    # Manual /retry should pick it up once the user fixes the issue.
    asyncio.run(bot.retry(make_update(), MagicMock()))
    assert save.call_count == 1
    assert database.get_recoverable_transactions() == []


def test_status_splits_counts():
    add(1, failed=False)
    add(2, failed=True)
    add(3, failed=False)
    database.mark_transaction_permanent_failed(USER, 3)

    update = make_update()
    asyncio.run(bot.status(update, MagicMock()))
    text = update.effective_message.reply_text.call_args.args[0]

    assert "Active saves: 1" in text
    assert "Failed saves pending auto-retry: 1" in text
    assert "Needs attention (auto-retry paused): 1" in text


def test_initial_recovery_runs_in_background_and_notifies(monkeypatch):
    add(1, failed=False)  # saving
    add(2, failed=True)   # failed
    save = MagicMock(return_value={"status": "saved", "row": 2})
    monkeypatch.setattr(bot, "save_transaction", save)
    monkeypatch.setattr(bot, "AUTO_RETRY_SECONDS", 10)
    application = MagicMock(bot_data={})
    application.bot.send_message = AsyncMock()

    async def run():
        await bot.on_startup(application)
        await asyncio.sleep(0.05)
        await bot.on_stop(application)

    asyncio.run(run())
    assert save.call_count == 2
    application.bot.send_message.assert_awaited_once()
    assert "Recovered 2" in application.bot.send_message.call_args.kwargs["text"]


def test_parse_allowed_user_id():
    assert bot.parse_allowed_user_id("") == 0
    assert bot.parse_allowed_user_id(" 12345 ") == 12345
    with pytest.raises(ValueError):
        bot.parse_allowed_user_id("your-numeric-telegram-user-id")


def test_low_space_warning_in_confirmation(monkeypatch):
    database.save_pending_transaction(USER, 1, TRANSACTION)
    update = make_update()
    update.effective_message.text = "YES"
    monkeypatch.setattr(
        bot,
        "save_transaction",
        MagicMock(return_value={"status": "saved", "row": 480, "rows_remaining": 21}),
    )

    asyncio.run(bot.handle_confirmation(update, MagicMock()))
    text = update.effective_message.reply_text.call_args.args[0]
    assert "21 row(s) left" in text
