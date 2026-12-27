from unittest.mock import MagicMock

import pytest
from gspread.exceptions import APIError

from app import sheets

TRANSACTION = {
    "date": "2026-11-27", "type": "Expense", "category": "Groceries",
    "amount": 250.0, "paid_via": "UPI", "description": "spent 250",
}
HEADER = ["Date", "Type", "Category", "Amount", "Paid Via", "Description", "ID"]
FILLED = ["x"] * 6


@pytest.fixture
def worksheet(monkeypatch):
    fake = MagicMock()
    fake.get.return_value = [HEADER]
    monkeypatch.setattr(sheets, "get_worksheet", lambda: fake)
    monkeypatch.setattr(sheets.time, "sleep", lambda seconds: None)
    return fake


def api_error(code):
    response = MagicMock(status_code=code)
    response.json.return_value = {
        "error": {"code": code, "message": "x", "status": "x"}
    }
    return APIError(response)


@pytest.mark.parametrize("rows, expected", [
    ([], 2),
    ([HEADER], 2),
    ([HEADER, FILLED, [], FILLED], 3),
    ([HEADER] + [FILLED] * 200, 202),
])
def test_uses_first_empty_row_with_one_read(worksheet, rows, expected):
    worksheet.get.return_value = rows
    assert sheets.save_transaction(TRANSACTION, "1-1") == {
        "status": "saved", "row": expected,
    }
    assert worksheet.get.call_count == 1
    worksheet.row_values.assert_not_called()


@pytest.mark.parametrize("rows, expected", [
    ([HEADER, [], FILLED + ["1-1"]], 3),
    ([HEADER] + [[]] * 600 + [FILLED + ["1-1"]], 602),
])
def test_does_not_write_duplicates(worksheet, rows, expected):
    worksheet.get.return_value = rows
    assert sheets.save_transaction(TRANSACTION, "1-1") == {
        "status": "already_exists", "row": expected,
    }
    worksheet.update.assert_not_called()


def test_full_table(worksheet):
    worksheet.get.return_value = [HEADER] + [FILLED] * 500
    with pytest.raises(RuntimeError):
        sheets.save_transaction(TRANSACTION, "1-1")


@pytest.mark.parametrize("text", ["=1+1 spent", "+250 food", "-x 250", "@a 250"])
def test_formulas_are_escaped(worksheet, text):
    sheets.save_transaction({**TRANSACTION, "description": text}, "1-1")
    assert worksheet.update.call_args.kwargs["values"][0][5] == "'" + text


def test_retries_rate_limit(worksheet):
    worksheet.get.side_effect = [api_error(429), [HEADER]]
    assert sheets.save_transaction(TRANSACTION, "1-1")["status"] == "saved"


def test_retry_after_uncertain_write_finds_existing_row(worksheet):
    worksheet.get.side_effect = [[HEADER], [HEADER, FILLED + ["1-1"]]]
    worksheet.update.side_effect = api_error(429)
    assert sheets.save_transaction(TRANSACTION, "1-1")["status"] == "already_exists"
    assert worksheet.update.call_count == 1


@pytest.mark.parametrize("code, attempts", [(429, 4), (503, 4), (403, 1)])
def test_gives_up(worksheet, code, attempts):
    worksheet.get.side_effect = api_error(code)
    with pytest.raises(APIError):
        sheets.save_transaction(TRANSACTION, "1-1")
    assert worksheet.get.call_count == attempts


def test_is_permanent_error():
    from gspread.exceptions import WorksheetNotFound

    assert sheets.is_permanent_error(sheets.TableFullError("Table full"))
    assert sheets.is_permanent_error(ValueError("Missing ID"))
    assert sheets.is_permanent_error(WorksheetNotFound("Add Transactions"))
    assert sheets.is_permanent_error(api_error(403))
    assert sheets.is_permanent_error(api_error(404))
    assert not sheets.is_permanent_error(RuntimeError("transient error"))
    assert not sheets.is_permanent_error(api_error(429))
    assert not sheets.is_permanent_error(api_error(503))
    assert not sheets.is_permanent_error(TimeoutError("timed out"))


def test_low_space_warning(worksheet):
    worksheet.get.return_value = [HEADER] + [FILLED] * 460
    result = sheets.save_transaction(TRANSACTION, "1-1")
    assert result == {"status": "saved", "row": 462, "rows_remaining": 39}


def test_worksheet_cache_reuses_and_resets(monkeypatch):
    sheets.reset_worksheet_cache()
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/tmp/fake.json")
    monkeypatch.setenv("GOOGLE_SHEET_ID", "sheet-1")

    fake_ws = MagicMock()
    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws
    authorize = MagicMock(return_value=fake_client)
    from_file = MagicMock(return_value="creds")
    monkeypatch.setattr(sheets.Credentials, "from_service_account_file", from_file)
    monkeypatch.setattr(sheets.gspread, "authorize", authorize)

    try:
        assert sheets.get_worksheet() is fake_ws
        assert sheets.get_worksheet() is fake_ws
        assert from_file.call_count == 1
        assert authorize.call_count == 1

        sheets.reset_worksheet_cache()
        assert sheets.get_worksheet() is fake_ws
        assert from_file.call_count == 2
    finally:
        sheets.reset_worksheet_cache()
