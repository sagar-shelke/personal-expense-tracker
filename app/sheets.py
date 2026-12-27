
import logging
import os
import threading
import time
from functools import wraps

import gspread
from google.oauth2.service_account import Credentials
from gspread.exceptions import APIError, WorksheetNotFound
from dotenv import load_dotenv

load_dotenv()

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
]

TABLE_START_ROW = 2
TABLE_END_ROW = 501
LOW_SPACE_WARNING_THRESHOLD = 50

# Waits, in seconds, before retrying a rate-limited or transient server error.
RETRY_DELAYS = (5, 20, 45)
TRANSIENT_STATUS_CODES = {429, 500, 502, 503, 504}
PERMANENT_STATUS_CODES = {400, 401, 403, 404}

# Give up on a stalled Google request instead of waiting indefinitely.
REQUEST_TIMEOUT_SECONDS = 30

# Text starting with these could be read as a formula by Google Sheets.
FORMULA_PREFIXES = ("=", "+", "-", "@")

logger = logging.getLogger(__name__)

# Ensure only one Google Sheets write runs at a time
# within this Python process.
SHEETS_WRITE_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_WORKSHEET_CACHE = {"key": None, "worksheet": None}


def reset_worksheet_cache():
    """Clear the cached Google Sheets worksheet handle."""
    with _CACHE_LOCK:
        _WORKSHEET_CACHE["key"] = None
        _WORKSHEET_CACHE["worksheet"] = None


class TableFullError(RuntimeError):
    """Raised when the Google Sheets transaction table has no empty rows."""


def is_permanent_error(error):
    """Return True for failures that retrying automatically will not fix."""
    if isinstance(error, (TableFullError, ValueError, WorksheetNotFound)):
        return True
    if isinstance(error, APIError) and error.response is not None:
        return error.response.status_code in PERMANENT_STATUS_CODES
    return False


def serialized_write(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        with SHEETS_WRITE_LOCK:
            return function(*args, **kwargs)

    return wrapper


def get_worksheet():
    credentials_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    spreadsheet_id = os.getenv("GOOGLE_SHEET_ID")

    if not credentials_path:
        raise ValueError("Google credentials path is missing.")

    if not spreadsheet_id:
        raise ValueError("GOOGLE_SHEET_ID is missing.")

    cache_key = (credentials_path, spreadsheet_id)

    with _CACHE_LOCK:
        if (
            _WORKSHEET_CACHE["key"] == cache_key
            and _WORKSHEET_CACHE["worksheet"] is not None
        ):
            return _WORKSHEET_CACHE["worksheet"]

    credentials = Credentials.from_service_account_file(
        credentials_path,
        scopes=SCOPES,
    )

    client = gspread.authorize(credentials)
    client.set_timeout(REQUEST_TIMEOUT_SECONDS)
    spreadsheet = client.open_by_key(spreadsheet_id)
    worksheet = spreadsheet.worksheet("Add Transactions")

    with _CACHE_LOCK:
        _WORKSHEET_CACHE["key"] = cache_key
        _WORKSHEET_CACHE["worksheet"] = worksheet

    return worksheet


def as_plain_text(value):
    """Stop user-typed text from being evaluated as a formula."""
    if value.startswith(FORMULA_PREFIXES):
        return f"'{value}"
    return value


def retry_on_rate_limit(function):
    """Retry the whole save, so the duplicate ID check runs every time."""

    @wraps(function)
    def wrapper(*args, **kwargs):
        for delay in RETRY_DELAYS:
            try:
                return function(*args, **kwargs)
            except APIError as error:
                status_code = (
                    error.response.status_code
                    if error.response is not None
                    else None
                )
                if status_code not in TRANSIENT_STATUS_CODES:
                    raise
                logger.warning(
                    "Sheets temporary error (HTTP %s); retrying in %ss.",
                    status_code,
                    delay,
                )
                time.sleep(delay)

        return function(*args, **kwargs)

    return wrapper


@retry_on_rate_limit
@serialized_write
def save_transaction(transaction, transaction_id):
    """
    Save a transaction using its stable Telegram transaction ID.

    Column G stores the unique transaction ID.

    The write lock serializes calls within this Python process.
    """

    if not transaction_id:
        raise ValueError("Transaction ID is required.")

    try:
        worksheet = get_worksheet()

        row = [
            transaction["date"],
            transaction["type"],
            transaction["category"],
            transaction["amount"],
            transaction["paid_via"],
            as_plain_text(transaction["description"]),
            str(transaction_id),
        ]

        # Read all IDs and rows in one request to stay within the read quota.
        # The range has no end row so IDs below the table are checked too.
        rows = worksheet.get("A1:G")
        empty_row = None

        for row_number, cells in enumerate(rows, start=1):
            if len(cells) >= 7 and str(cells[6]).strip() == str(transaction_id):
                return {"status": "already_exists", "row": row_number}

            if (
                empty_row is None
                and TABLE_START_ROW <= row_number <= TABLE_END_ROW
                and not any(str(cell).strip() for cell in cells[:7])
            ):
                empty_row = row_number

        # The API omits trailing empty rows.
        if empty_row is None:
            next_row = max(len(rows) + 1, TABLE_START_ROW)
            if next_row <= TABLE_END_ROW:
                empty_row = next_row

        if empty_row is not None:
            worksheet.update(
                range_name=f"A{empty_row}:G{empty_row}",
                values=[row],
                value_input_option="USER_ENTERED",
            )
            result = {"status": "saved", "row": empty_row}
            rows_remaining = TABLE_END_ROW - empty_row
            if rows_remaining < LOW_SPACE_WARNING_THRESHOLD:
                result["rows_remaining"] = rows_remaining
            return result

        raise TableFullError(
            "Transaction table is full. Extend the table before saving."
        )
    except APIError as error:
        status_code = (
            error.response.status_code if error.response is not None else None
        )
        if status_code not in TRANSIENT_STATUS_CODES:
            reset_worksheet_cache()
        raise
    except (WorksheetNotFound, OSError):
        reset_worksheet_cache()
        raise
