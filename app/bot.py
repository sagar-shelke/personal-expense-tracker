
import asyncio
from contextlib import suppress
import logging
import os

from dotenv import load_dotenv
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from app.parser import parse_transaction
from app.sheets import is_permanent_error, save_transaction
from app.database import (
    initialize_database,
    save_pending_transaction,
    get_pending_transaction,
    mark_transaction_saving,
    mark_transaction_saved,
    mark_transaction_failed,
    mark_transaction_permanent_failed,
    get_recoverable_transactions,
    cancel_pending_transaction,
)

load_dotenv()

AUTO_RETRY_SECONDS = 300


def parse_allowed_user_id(raw):
    value = (raw or "").strip()
    if not value:
        return 0
    if not value.isdigit():
        raise ValueError("TELEGRAM_ALLOWED_USER_ID must be a numeric user ID.")
    return int(value)


TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
_RAW_ALLOWED_USER_ID = os.getenv("TELEGRAM_ALLOWED_USER_ID", "")
ALLOWED_USER_ID = (
    int(_RAW_ALLOWED_USER_ID.strip())
    if _RAW_ALLOWED_USER_ID.strip().isdigit()
    else 0
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

logger = logging.getLogger(__name__)

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def build_transaction(row):
    return {
        "date": row["transaction_date"],
        "type": row["transaction_type"],
        "category": row["category"],
        "amount": row["amount"],
        "paid_via": row["paid_via"],
        "description": row["description"],
    }


def build_transaction_id(user_id, message_id):
    return f"{user_id}-{message_id}"


async def recover_transactions(application, rows=None):
    """Recover transactions interrupted during Google Sheets synchronization.

    Returns the number of transactions recovered.
    """

    recoverable = (
        [
            row for row in get_recoverable_transactions()
            if row["status"] in ("saving", "failed")
            and row["telegram_user_id"] == ALLOWED_USER_ID
        ]
        if rows is None
        else rows
    )
    recovered = 0

    if not recoverable:
        logger.info("No interrupted transactions found.")
        return recovered

    logger.info(
        "Found %s transaction(s) requiring recovery.",
        len(recoverable),
    )

    for row in recoverable:
        user_id = row["telegram_user_id"]
        message_id = row["telegram_message_id"]

        transaction_id = build_transaction_id(user_id, message_id)
        transaction = build_transaction(row)

        try:
            # A failed transaction must return to saving before retry.
            if row["status"] in ("failed", "permanent_failed"):
                marked = mark_transaction_saving(user_id, message_id)

                if not marked:
                    logger.warning(
                        "Could not claim failed transaction %s.",
                        transaction_id,
                    )
                    continue

            # The same transaction ID prevents another row being created
            # if Google Sheets already received the original write.
            result = await asyncio.to_thread(
                save_transaction,
                transaction,
                transaction_id,
            )

            marked = mark_transaction_saved(user_id, message_id)

            if not marked:
                logger.error(
                    "Could not update SQLite after recovery: %s",
                    transaction_id,
                )
                continue

            recovered += 1

            logger.info(
                "Recovered transaction %s. Sheets status: %s, row: %s",
                transaction_id,
                result["status"],
                result["row"],
            )

        except Exception as error:
            if is_permanent_error(error):
                mark_transaction_permanent_failed(user_id, message_id)
                logger.error(
                    "Recovery stopped for transaction %s (needs attention): %s",
                    transaction_id,
                    error,
                )
            else:
                mark_transaction_failed(user_id, message_id)
                logger.exception(
                    "Recovery failed for transaction %s.",
                    transaction_id,
                )

    return recovered


async def retry_failed_periodically(application, run_initial_recovery=False):
    """Recover interrupted saves on startup and retry failed saves periodically."""

    if run_initial_recovery:
        try:
            recovered = await recover_transactions(application)
            if recovered:
                await application.bot.send_message(
                    chat_id=ALLOWED_USER_ID,
                    text=f"✅ Recovered {recovered} interrupted transaction(s).",
                )
        except Exception:
            logger.exception("Startup recovery failed.")

    while True:
        await asyncio.sleep(AUTO_RETRY_SECONDS)

        try:
            # Skip 'saving' and 'permanent_failed' rows.
            failed = [
                row for row in get_recoverable_transactions()
                if row["status"] == "failed"
                and row["telegram_user_id"] == ALLOWED_USER_ID
            ]

            if not failed:
                continue

            recovered = await recover_transactions(application, failed)

            if recovered:
                await application.bot.send_message(
                    chat_id=ALLOWED_USER_ID,
                    text=f"✅ Saved {recovered} previously failed transaction(s).",
                )

        except Exception:
            logger.exception("Automatic retry failed.")


async def on_startup(application):
    application.bot_data["retry_task"] = asyncio.create_task(
        retry_failed_periodically(application, run_initial_recovery=True)
    )


async def on_stop(application):
    task = application.bot_data.pop("retry_task", None)

    if task:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def authorize(update: Update) -> bool:
    user = update.effective_user

    if not user or user.id != ALLOWED_USER_ID:
        if update.effective_message:
            await update.effective_message.reply_text(
                "⛔ You are not authorized to use this expense tracker."
            )
        return False

    return True


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update):
        return

    await update.effective_message.reply_text(
        "👋 Welcome to your Personal Expense Tracker!\n\n"
        "Send a transaction like:\n"
        "Spent 250 on groceries using UPI\n\n"
        "I'll show you a preview before saving."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update):
        return

    await update.effective_message.reply_text(
        "📖 Available commands:\n\n"
        "/start - Start the bot\n"
        "/help - Show help\n"
        "/status - Check bot status\n"
        "/cancel - Cancel pending transaction\n"
        "/retry - Retry failed saves\n\n"
        "Examples:\n"
        "Spent 250 on groceries using UPI\n"
        "Spent 1.5k on shopping yesterday\n"
        "Bought 2 movie tickets for ₹600"
    )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update):
        return

    recoverable = get_recoverable_transactions()
    saving_count = sum(1 for row in recoverable if row["status"] == "saving")
    failed_count = sum(1 for row in recoverable if row["status"] == "failed")
    permanent_count = sum(
        1 for row in recoverable if row["status"] == "permanent_failed"
    )

    lines = [
        "✅ Telegram bot is running!",
        "ℹ️ Google Sheets is checked when you save.",
        "✅ SQLite database initialized!",
        f"⏳ Active saves: {saving_count}",
        f"🔄 Failed saves pending auto-retry: {failed_count}",
    ]
    if permanent_count:
        lines.append(
            f"🛑 Needs attention (auto-retry paused): {permanent_count}"
        )

    await update.effective_message.reply_text("\n".join(lines))


async def retry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update):
        return

    user_id = update.effective_user.id

    # Retry failed and needs-attention saves; a 'saving' one may still be active.
    failed = [
        row for row in get_recoverable_transactions()
        if row["status"] in ("failed", "permanent_failed")
        and row["telegram_user_id"] == user_id
    ]

    if not failed:
        await update.effective_message.reply_text(
            "There are no failed transactions to retry."
        )
        return

    await update.effective_message.reply_text(
        f"🔄 Retrying {len(failed)} transaction(s)..."
    )

    recovered = await recover_transactions(context.application, failed)
    target_ids = {row["telegram_message_id"] for row in failed}
    still_permanent = sum(
        1
        for row in get_recoverable_transactions()
        if row["telegram_user_id"] == user_id
        and row["telegram_message_id"] in target_ids
        and row["status"] == "permanent_failed"
    )

    lines = [
        f"✅ Recovered: {recovered}",
        f"⚠️ Not recovered: {len(failed) - recovered}",
    ]
    if still_permanent:
        lines.append(
            f"🛑 Needs attention (auto-retry paused): {still_permanent}"
        )

    await update.effective_message.reply_text("\n".join(lines))


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update):
        return

    user_id = update.effective_user.id
    pending = get_pending_transaction(user_id)

    if not pending:
        await update.effective_message.reply_text(
            "There is no pending transaction to cancel."
        )
        return

    cancelled = cancel_pending_transaction(
        user_id,
        pending["telegram_message_id"],
    )

    if not cancelled:
        await update.effective_message.reply_text(
            "This transaction is already being processed."
        )
        return

    await update.effective_message.reply_text(
        "❌ Pending transaction cancelled."
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update):
        return

    user_id = update.effective_user.id
    message = update.effective_message.text.strip()

    existing = get_pending_transaction(user_id)

    if existing:
        await update.effective_message.reply_text(
            "You already have a pending transaction.\n"
            "Reply YES to save it or NO to cancel it."
        )
        return

    transaction = parse_transaction(message)

    if "error" in transaction:
        await update.effective_message.reply_text(transaction["error"])
        return

    message_id = update.effective_message.message_id

    inserted = save_pending_transaction(
        user_id,
        message_id,
        transaction,
    )

    if not inserted:
        await update.effective_message.reply_text(
            "This transaction message has already been processed."
        )
        return

    preview = (
        "🧾 Transaction Preview\n\n"
        f"📅 Date: {transaction['date']}\n"
        f"📌 Type: {transaction['type']}\n"
        f"📂 Category: {transaction['category']}\n"
        f"💰 Amount: ₹{transaction['amount']:,.2f}\n"
        f"💳 Paid Via: {transaction['paid_via']}\n"
        f"📝 Description: {transaction['description']}\n\n"
        "Reply YES to save or NO to cancel."
    )

    await update.effective_message.reply_text(preview)


async def handle_confirmation(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    if not await authorize(update):
        return

    user_id = update.effective_user.id
    message = update.effective_message.text.strip().lower()

    pending = get_pending_transaction(user_id)

    if not pending:
        await update.effective_message.reply_text(
            "No pending transaction found. Send a new transaction first."
        )
        return

    if message in ["yes", "confirm", "save"]:

        message_id = pending["telegram_message_id"]

        # Claim the transaction before making the external API call.
        marked = mark_transaction_saving(user_id, message_id)

        if not marked:
            await update.effective_message.reply_text(
                "⚠️ This transaction is already being processed. "
                "Please wait."
            )
            return

        transaction = build_transaction(pending)
        transaction_id = build_transaction_id(user_id, message_id)

        try:
            result = await asyncio.to_thread(
                save_transaction,
                transaction,
                transaction_id,
            )

            saved = mark_transaction_saved(user_id, message_id)

            if not saved:
                await update.effective_message.reply_text(
                    "⚠️ Google Sheets contains the transaction, "
                    "but SQLite could not confirm the save. "
                    "It will be checked during recovery."
                )
                return

            if result["status"] == "already_exists":
                message_text = (
                    "✅ Transaction was already present in Google Sheets."
                )
            else:
                message_text = (
                    "✅ Transaction saved successfully to Google Sheets!"
                )

            reply_lines = [
                message_text,
                f"📊 Google Sheets row: {result['row']}",
                f"🆔 Transaction ID: {transaction_id}",
            ]
            if "rows_remaining" in result:
                reply_lines.append(
                    f"⚠️ Only {result['rows_remaining']} row(s) left before the table limit."
                )

            await update.effective_message.reply_text("\n".join(reply_lines))

        except Exception as error:
            if is_permanent_error(error):
                mark_transaction_permanent_failed(user_id, message_id)
                logger.error(
                    "Permanent failure saving transaction %s: %s",
                    transaction_id,
                    error,
                )
                await update.effective_message.reply_text(
                    "🛑 Could not save to Google Sheets:\n"
                    f"{error}\n\n"
                    "Auto-retry is paused for this transaction. "
                    "Once fixed, send /retry."
                )
                return

            mark_transaction_failed(user_id, message_id)

            logger.exception(
                "Failed to save transaction %s",
                transaction_id,
            )

            await update.effective_message.reply_text(
                "⚠️ Could not confirm the Google Sheets write.\n"
                "Your transaction has been marked for recovery.\n"
                "It will be retried automatically every few minutes. "
                "You can also send /retry."
            )

    elif message in ["no", "cancel"]:
        cancelled = cancel_pending_transaction(user_id, pending["telegram_message_id"])

        if cancelled:
            await update.effective_message.reply_text(
                "❌ Transaction cancelled."
            )
        else:
            await update.effective_message.reply_text(
                "This transaction is already being processed."
            )

    else:
        await update.effective_message.reply_text(
            "Please reply YES to save or NO to cancel."
        )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update):
        return

    message = update.effective_message.text.strip().lower()

    if message in ["yes", "confirm", "save", "no", "cancel"]:
        await handle_confirmation(update, context)
    else:
        await handle_message(update, context)


def main():
    global ALLOWED_USER_ID

    if not TOKEN:
        raise ValueError("TELEGRAM_BOT_TOKEN is missing from .env")

    ALLOWED_USER_ID = parse_allowed_user_id(
        os.getenv("TELEGRAM_ALLOWED_USER_ID")
    )

    if ALLOWED_USER_ID == 0:
        raise ValueError("TELEGRAM_ALLOWED_USER_ID is missing from .env")

    initialize_database()

    application = (
        Application.builder()
        .token(TOKEN)
        .concurrent_updates(True)
        .post_init(on_startup)
        .post_stop(on_stop)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("status", status))
    application.add_handler(CommandHandler("cancel", cancel))
    application.add_handler(CommandHandler("retry", retry))

    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            handle_text,
        )
    )

    logger.info("Starting Expense Tracker Bot...")

    application.run_polling()


if __name__ == "__main__":
    main()
