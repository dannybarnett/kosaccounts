"""Output workbook (openpyxl): output/kosibah_import.xlsx.

Sheet "Purchases" (table "KosibahImport"): row 1 title ("Kosibah LLC purchases - imported"), row 3
headers (PurchaseRow.COLUMNS, columns B..Q), data from row 4, a totals row after the last data row
(Net, Sales Tax, Total summed with SUBTOTAL(109, ...) so filters work). The Excel table spans
header..last data row (totals row is outside the table, like the master's). Column Q ("Copied to
master") is human-owned: Danny fills it in by hand after pasting a row into his master accounts
spreadsheet; the pipeline round-trips it unchanged and never writes to it itself. Workbooks written
before this column existed are upgraded on load: the header cell is filled in if empty, and save()
extends the table ref / totals row / formatting to cover it.

Sheet "Bank" (table "KosibahBank"), created the first time it is needed: row 1 title ("Kosibah LLC
bank transactions - reconciliation"), row 3 headers (BankRow.COLUMNS, columns B..L), data from row
4. No totals row.

Formats: Date yyyy-mm-dd; Net/Sales Tax/Total #,##0.00; Tax rate 0.000; Processed on yyyy-mm-dd
hh:mm. Check column formula per row: =IF(ROUND(E{r}+F{r},2)=ROUND(G{r},2),"ok","!!!!").
Status == "Review" -> whole row filled amber (FFF2CC). Status == "Superseded" -> whole row filled
grey (EDEDED) with strike-through font. Status == "OK" -> no fill, normal font.
Save is atomic: write to <path>.tmp then os.replace.

CONTRACT (implement; do not change signatures):
"""

from __future__ import annotations

import os
import re
from copy import copy
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import openpyxl
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo

from kosaccounts.models import BankRow, PurchaseRow

TITLE = "Kosibah LLC purchases - imported"
HEADER_ROW = 3
FIRST_DATA_ROW = 4
FIRST_COL = 2  # column B
LAST_COL = 17  # column Q

BANK_TITLE = "Kosibah LLC bank transactions - reconciliation"
BANK_HEADER_ROW = 3
BANK_FIRST_DATA_ROW = 4
BANK_FIRST_COL = 2  # column B
BANK_LAST_COL = 12  # column L

REVIEW_FILL = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")
SUPERSEDED_FILL = PatternFill(start_color="EDEDED", end_color="EDEDED", fill_type="solid")
NO_FILL = PatternFill(fill_type=None)
SUPERSEDED_FONT = Font(strike=True, color="808080")
NORMAL_FONT = Font()

_TABLE_STYLE = TableStyleInfo(
    name="TableStyleLight1",
    showFirstColumn=False,
    showLastColumn=False,
    showRowStripes=False,
    showColumnStripes=False,
)

COLUMN_WIDTHS = {
    "B": 12,
    "C": 32,
    "D": 22,
    "E": 12,
    "F": 12,
    "G": 12,
    "H": 12,
    "I": 20,
    "J": 8,
    "K": 40,
    "L": 6,
    "M": 44,
    "N": 18,
    "O": 10,
    "P": 24,
    "Q": 18,
}

def _parse_year(value, row_date) -> int:
    """Year cell -> int; formula/text/blank -> the row date's year (else 0)."""
    if isinstance(value, bool):
        value = None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(Decimal(value.strip()))
        except (InvalidOperation, ValueError):
            pass
    return row_date.year if isinstance(row_date, date) else 0


_FORMULA = object()  # sentinel: the cell holds a formula; derive the value from the other cells


def _parse_decimal(value, where: str):
    """Cell value -> Decimal, None (blank) or _FORMULA. Raises ValueError naming `where`."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{where}: cannot read {value!r} as a number")
    if isinstance(value, (int, float, Decimal)):
        return Decimal(str(value))
    text = str(value).strip()
    if text.startswith("="):
        return _FORMULA
    cleaned = text.replace("$", "").replace(",", "").replace(" ", "")
    if cleaned == "":
        return None
    negative = cleaned.startswith("(") and cleaned.endswith(")")
    if negative:
        cleaned = cleaned[1:-1]
    try:
        d = Decimal(cleaned)
    except InvalidOperation:
        raise ValueError(f"{where}: cannot read {value!r} as a number") from None
    if not d.is_finite():
        raise ValueError(f"{where}: cannot read {value!r} as a number")
    return -d if negative else d


def _derive_money(net, tax, total, tax_rate, sheet: str, r: int):
    """Resolve formula sentinels among net/sales tax/total/tax rate; blanks become 0."""
    forms = [n for n, v in (("E", net), ("F", tax), ("G", total)) if v is _FORMULA]
    if len(forms) > 1:
        cells = ", ".join(f"{sheet}!{c}{r}" for c in forms)
        raise ValueError(f"{cells}: cannot derive values, more than one of Net/Sales Tax/Total is a formula")
    zero = Decimal("0")
    if net is _FORMULA:
        net = (total or zero) - (tax or zero)
    elif tax is _FORMULA:
        tax = (total or zero) - (net or zero)
    elif total is _FORMULA:
        total = (net or zero) + (tax or zero)
    if tax_rate is _FORMULA:
        tax_rate = zero
    return (
        net if net is not None else zero,
        tax if tax is not None else zero,
        total if total is not None else zero,
        tax_rate if tax_rate is not None else zero,
    )


_RANGE_RE = re.compile(r"(\$?[A-Z]{1,3})(\$?)(\d+):(\$?[A-Z]{1,3})(\$?)(\d+)")


def _shift_total_formula(formula: str, new_last: int) -> str:
    """Rewrite A1:B1 ranges that start at FIRST_DATA_ROW so they end at `new_last`."""

    def repl(m: re.Match) -> str:
        if int(m.group(3)) != FIRST_DATA_ROW:
            return m.group(0)
        return f"{m.group(1)}{m.group(2)}{m.group(3)}:{m.group(4)}{m.group(5)}{new_last}"

    return _RANGE_RE.sub(repl, formula)


def _check_formula(r: int) -> str:
    return f'=IF(ROUND(E{r}+F{r},2)=ROUND(G{r},2),"ok","!!!!")'


class OutputWorkbook:
    def __init__(self, path: Path) -> None:
        """Open if exists, else create in memory (file written on save())."""
        self.path = Path(path)
        if self.path.exists():
            self.wb = openpyxl.load_workbook(self.path, data_only=False)
            self.ws = self.wb[PurchaseRow.SHEET_NAME]
            self._upgrade_headers()
            self._last_data_row = self._find_last_data_row()
            if BankRow.SHEET_NAME in self.wb.sheetnames:
                self.ws_bank = self.wb[BankRow.SHEET_NAME]
                self._last_bank_row = self._find_last_bank_row()
            else:
                self.ws_bank = None
                self._last_bank_row = None
        else:
            self.wb = openpyxl.Workbook()
            default_sheet = self.wb.active
            self.ws = self.wb.create_sheet(PurchaseRow.SHEET_NAME)
            if default_sheet.title != self.ws.title:
                self.wb.remove(default_sheet)
            self.ws.cell(row=1, column=FIRST_COL, value=TITLE)
            for i, header in enumerate(PurchaseRow.COLUMNS):
                self.ws.cell(row=HEADER_ROW, column=FIRST_COL + i, value=header)
            self._last_data_row = HEADER_ROW  # no data rows yet
            self.ws_bank = None
            self._last_bank_row = None

    # ------------------------------------------------------------------
    # Purchases sheet
    # ------------------------------------------------------------------

    def _upgrade_headers(self) -> None:
        """Workbooks written before a column existed on PurchaseRow.COLUMNS are missing its header
        cell; fill it in so rows()/save() treat the column as present. Never touches a header cell
        that already has a value."""
        for i, header in enumerate(PurchaseRow.COLUMNS):
            cell = self.ws.cell(row=HEADER_ROW, column=FIRST_COL + i)
            if cell.value is None or str(cell.value).strip() == "":
                cell.value = header

    def _find_last_data_row(self) -> int:
        """Row 4 down to the row before "Total" in column B, or the last non-empty B."""
        row = FIRST_DATA_ROW
        last = HEADER_ROW  # no data rows sentinel
        while True:
            val = self.ws.cell(row=row, column=FIRST_COL).value
            if val is None:
                break
            if isinstance(val, str) and val.strip() == "Total":
                break
            last = row
            row += 1
        return last

    def _has_data(self) -> bool:
        return self._last_data_row >= FIRST_DATA_ROW

    def rows(self) -> list[PurchaseRow]:
        """All data rows, with sheet_row set."""
        result: list[PurchaseRow] = []
        if not self._has_data():
            return result
        for r in range(FIRST_DATA_ROW, self._last_data_row + 1):
            row_date = self.ws.cell(row=r, column=2).value
            if isinstance(row_date, datetime):
                row_date = row_date.date()
            company = self.ws.cell(row=r, column=3).value or ""
            category = self.ws.cell(row=r, column=4).value or ""
            sh = PurchaseRow.SHEET_NAME
            net, sales_tax, total, tax_rate = _derive_money(
                _parse_decimal(self.ws.cell(row=r, column=5).value, f"{sh}!E{r}"),
                _parse_decimal(self.ws.cell(row=r, column=6).value, f"{sh}!F{r}"),
                _parse_decimal(self.ws.cell(row=r, column=7).value, f"{sh}!G{r}"),
                _parse_decimal(self.ws.cell(row=r, column=8).value, f"{sh}!H{r}"),
                sh,
                r,
            )
            payment_method = self.ws.cell(row=r, column=9).value or ""
            notes = self.ws.cell(row=r, column=11).value or ""
            year = self.ws.cell(row=r, column=12).value
            source_file = self.ws.cell(row=r, column=13).value or ""
            processed_on = self.ws.cell(row=r, column=14).value
            status = self.ws.cell(row=r, column=15).value or "OK"
            bank_ref = self.ws.cell(row=r, column=16).value
            if bank_ref is None:
                bank_ref = ""
            copied_to_master = self.ws.cell(row=r, column=17).value
            copied_to_master = "" if copied_to_master is None else str(copied_to_master).strip()

            row = PurchaseRow(
                date=row_date,
                company=str(company),
                category=str(category),
                net=net,
                sales_tax=sales_tax,
                total=total,
                tax_rate=tax_rate,
                payment_method=str(payment_method),
                notes=str(notes),
                year=_parse_year(year, row_date),
                source_file=str(source_file),
                processed_on=processed_on,
                status=status,
                bank_ref=str(bank_ref),
                copied_to_master=copied_to_master,
                sheet_row=r,
            )
            result.append(row)
        return result

    def _write_row(self, r: int, row: PurchaseRow) -> None:
        self.ws.cell(row=r, column=2, value=row.date)
        self.ws.cell(row=r, column=3, value=row.company)
        self.ws.cell(row=r, column=4, value=row.category)
        self.ws.cell(row=r, column=5, value=float(round(Decimal(row.net), 2)))
        self.ws.cell(row=r, column=6, value=float(round(Decimal(row.sales_tax), 2)))
        self.ws.cell(row=r, column=7, value=float(round(Decimal(row.total), 2)))
        self.ws.cell(row=r, column=8, value=float(row.tax_rate))
        self.ws.cell(row=r, column=9, value=row.payment_method)
        self.ws.cell(row=r, column=10, value=_check_formula(r))
        self.ws.cell(row=r, column=11, value=row.notes)
        self.ws.cell(row=r, column=12, value=row.year)
        self.ws.cell(row=r, column=13, value=row.source_file)
        self.ws.cell(row=r, column=14, value=row.processed_on)
        self.ws.cell(row=r, column=15, value=row.status)
        self.ws.cell(row=r, column=16, value=row.bank_ref)
        self.ws.cell(row=r, column=17, value=row.copied_to_master)
        row.sheet_row = r

    def _total_row_below_data(self) -> bool:
        """True when a hand-added/saved "Total" row sits directly after the data."""
        if not self._has_data():
            return False
        val = self.ws.cell(row=self._last_data_row + 1, column=FIRST_COL).value
        return isinstance(val, str) and val.strip() == "Total"

    def append(self, rows: list[PurchaseRow]) -> None:
        """Append after the last data row; sets each row.sheet_row. A Total row directly below the
        data is preserved: it is moved below the new rows and its ranges extended."""
        start = self._last_data_row + 1 if self._has_data() else FIRST_DATA_ROW
        saved = None
        if self._total_row_below_data():
            old_total = start
            saved = []
            for c in range(FIRST_COL, LAST_COL + 1):
                cell = self.ws.cell(row=old_total, column=c)
                saved.append((cell.value, copy(cell._style)))
                cell.value = None
        r = start
        for row in rows:
            self._write_row(r, row)
            r += 1
        self._last_data_row = r - 1
        if saved is not None:
            for i, (value, style) in enumerate(saved):
                cell = self.ws.cell(row=r, column=FIRST_COL + i)
                if isinstance(value, str) and value.startswith("="):
                    value = _shift_total_formula(value, self._last_data_row)
                cell.value = value
                cell._style = style

    def update(self, rows: list[PurchaseRow]) -> None:
        """Rewrite rows in place by sheet_row (used by reconcile for bank_ref/notes/status)."""
        for row in rows:
            if row.sheet_row is None:
                raise ValueError("update() requires row.sheet_row to be set")
            self._write_row(row.sheet_row, row)

    # ------------------------------------------------------------------
    # Bank sheet
    # ------------------------------------------------------------------

    def _find_last_bank_row(self) -> int:
        row = BANK_FIRST_DATA_ROW
        last = BANK_HEADER_ROW
        while True:
            val = self.ws_bank.cell(row=row, column=BANK_FIRST_COL).value
            if val is None:
                break
            last = row
            row += 1
        return last

    def _has_bank_data(self) -> bool:
        return self._last_bank_row is not None and self._last_bank_row >= BANK_FIRST_DATA_ROW

    def _ensure_bank_sheet(self) -> None:
        if self.ws_bank is not None:
            return
        self.ws_bank = self.wb.create_sheet(BankRow.SHEET_NAME)
        self.ws_bank.cell(row=1, column=BANK_FIRST_COL, value=BANK_TITLE)
        for i, header in enumerate(BankRow.COLUMNS):
            self.ws_bank.cell(row=BANK_HEADER_ROW, column=BANK_FIRST_COL + i, value=header)
        self._last_bank_row = BANK_HEADER_ROW

    def bank_rows(self) -> list[BankRow]:
        """All Bank-sheet data rows, with sheet_row set. Empty list if the sheet doesn't exist yet."""
        result: list[BankRow] = []
        if self.ws_bank is None or not self._has_bank_data():
            return result
        for r in range(BANK_FIRST_DATA_ROW, self._last_bank_row + 1):
            ws = self.ws_bank
            row_date = ws.cell(row=r, column=2).value
            if isinstance(row_date, datetime):
                row_date = row_date.date()
            description = ws.cell(row=r, column=3).value or ""
            amount = ws.cell(row=r, column=4).value
            direction = ws.cell(row=r, column=5).value or "debit"
            status = ws.cell(row=r, column=6).value or "No receipt"
            matched_source = ws.cell(row=r, column=7).value or ""
            ref = ws.cell(row=r, column=8).value or ""
            statement_file = ws.cell(row=r, column=9).value or ""
            statement_start = ws.cell(row=r, column=10).value
            if isinstance(statement_start, datetime):
                statement_start = statement_start.date()
            statement_end = ws.cell(row=r, column=11).value
            if isinstance(statement_end, datetime):
                statement_end = statement_end.date()
            processed_on = ws.cell(row=r, column=12).value

            result.append(
                BankRow(
                    date=row_date,
                    description=str(description),
                    amount=Decimal(str(amount)) if amount is not None else Decimal("0"),
                    direction=direction,
                    status=status,
                    matched_source=str(matched_source),
                    ref=str(ref),
                    statement_file=str(statement_file),
                    statement_start=statement_start,
                    statement_end=statement_end,
                    processed_on=processed_on,
                    sheet_row=r,
                )
            )
        return result

    def _write_bank_row(self, r: int, row: BankRow) -> None:
        ws = self.ws_bank
        ws.cell(row=r, column=2, value=row.date)
        ws.cell(row=r, column=3, value=row.description)
        ws.cell(row=r, column=4, value=float(round(Decimal(row.amount), 2)))
        ws.cell(row=r, column=5, value=row.direction)
        ws.cell(row=r, column=6, value=row.status)
        ws.cell(row=r, column=7, value=row.matched_source)
        ws.cell(row=r, column=8, value=row.ref)
        ws.cell(row=r, column=9, value=row.statement_file)
        ws.cell(row=r, column=10, value=row.statement_start)
        ws.cell(row=r, column=11, value=row.statement_end)
        ws.cell(row=r, column=12, value=row.processed_on)
        row.sheet_row = r

    def append_bank(self, rows: list[BankRow]) -> None:
        """Append after the last Bank-sheet data row (creating the sheet if needed); sets each
        row.sheet_row."""
        self._ensure_bank_sheet()
        r = self._last_bank_row + 1 if self._has_bank_data() else BANK_FIRST_DATA_ROW
        for row in rows:
            self._write_bank_row(r, row)
            r += 1
        self._last_bank_row = r - 1

    def update_bank(self, rows: list[BankRow]) -> None:
        """Rewrite Bank-sheet rows in place by sheet_row."""
        self._ensure_bank_sheet()
        for row in rows:
            if row.sheet_row is None:
                raise ValueError("update_bank() requires row.sheet_row to be set")
            self._write_bank_row(row.sheet_row, row)

    # ------------------------------------------------------------------
    # Save
    # ------------------------------------------------------------------

    def save(self) -> None:
        """Re-apply formats, fills, Check formulas, table range and totals row over ALL rows (all
        sheets), then write atomically."""
        self._save_purchases_sheet()
        if self.ws_bank is not None:
            self._save_bank_sheet()

        # Atomic write
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".xlsx.tmp")
        self.wb.save(tmp_path)
        os.replace(tmp_path, self.path)

    def _save_purchases_sheet(self) -> None:
        ws = self.ws

        # Header row bold
        for i in range(len(PurchaseRow.COLUMNS)):
            ws.cell(row=HEADER_ROW, column=FIRST_COL + i).font = Font(bold=True)

        has_data = self._has_data()
        last = self._last_data_row

        if has_data:
            for r in range(FIRST_DATA_ROW, last + 1):
                ws.cell(row=r, column=2).number_format = "yyyy-mm-dd"
                ws.cell(row=r, column=5).number_format = "#,##0.00"
                ws.cell(row=r, column=6).number_format = "#,##0.00"
                ws.cell(row=r, column=7).number_format = "#,##0.00"
                ws.cell(row=r, column=8).number_format = "0.000"
                ws.cell(row=r, column=14).number_format = "yyyy-mm-dd hh:mm"
                ws.cell(row=r, column=10, value=_check_formula(r))

                status = ws.cell(row=r, column=15).value
                if status == "Review":
                    fill = REVIEW_FILL
                    font = NORMAL_FONT
                elif status == "Superseded":
                    fill = SUPERSEDED_FILL
                    font = SUPERSEDED_FONT
                else:
                    fill = NO_FILL
                    font = NORMAL_FONT
                for c in range(FIRST_COL, LAST_COL + 1):
                    cell = ws.cell(row=r, column=c)
                    cell.fill = fill
                    cell.font = font

        # Column widths
        for col_letter, width in COLUMN_WIDTHS.items():
            ws.column_dimensions[col_letter].width = width

        # Table
        table_name = PurchaseRow.TABLE_NAME
        if table_name in ws.tables:
            del ws.tables[table_name]

        last_col_letter = get_column_letter(LAST_COL)
        if has_data:
            table_ref = f"B{HEADER_ROW}:{last_col_letter}{last}"
        else:
            # openpyxl needs at least one data row; use a blank row, skip totals.
            table_ref = f"B{HEADER_ROW}:{last_col_letter}{FIRST_DATA_ROW}"

        table = Table(displayName=table_name, ref=table_ref)
        table.tableStyleInfo = _TABLE_STYLE
        ws.add_table(table)

        # Totals row (skip when zero data rows). An existing "Total" row directly below the data
        # (ours, or hand-edited by the owner) is left exactly as it is: append() already moved it
        # and extended its ranges. Only create the default one when none is there.
        if has_data and not self._total_row_below_data():
            totals_row = last + 1
            ws.cell(row=totals_row, column=2, value="Total")
            for c in range(3, 5):
                ws.cell(row=totals_row, column=c, value=None)
            ws.cell(row=totals_row, column=5, value=f"=SUBTOTAL(109,E{FIRST_DATA_ROW}:E{last})")
            ws.cell(row=totals_row, column=6, value=f"=SUBTOTAL(109,F{FIRST_DATA_ROW}:F{last})")
            ws.cell(row=totals_row, column=7, value=f"=SUBTOTAL(109,G{FIRST_DATA_ROW}:G{last})")
            ws.cell(row=totals_row, column=5).number_format = "#,##0.00"
            ws.cell(row=totals_row, column=6).number_format = "#,##0.00"
            ws.cell(row=totals_row, column=7).number_format = "#,##0.00"
            for c in range(8, LAST_COL + 1):
                ws.cell(row=totals_row, column=c, value=None)

        ws.freeze_panes = "B4"

    def _save_bank_sheet(self) -> None:
        ws = self.ws_bank

        for i in range(len(BankRow.COLUMNS)):
            ws.cell(row=BANK_HEADER_ROW, column=BANK_FIRST_COL + i).font = Font(bold=True)

        has_data = self._has_bank_data()
        last = self._last_bank_row

        if has_data:
            for r in range(BANK_FIRST_DATA_ROW, last + 1):
                ws.cell(row=r, column=2).number_format = "yyyy-mm-dd"
                ws.cell(row=r, column=4).number_format = "#,##0.00"
                ws.cell(row=r, column=10).number_format = "yyyy-mm-dd"
                ws.cell(row=r, column=11).number_format = "yyyy-mm-dd"
                ws.cell(row=r, column=12).number_format = "yyyy-mm-dd hh:mm"

                status = ws.cell(row=r, column=6).value
                if status == "No receipt":
                    fill = REVIEW_FILL
                elif status == "Ignored":
                    fill = SUPERSEDED_FILL
                else:
                    fill = NO_FILL
                for c in range(BANK_FIRST_COL, BANK_LAST_COL + 1):
                    ws.cell(row=r, column=c).fill = fill

        table_name = BankRow.TABLE_NAME
        if table_name in ws.tables:
            del ws.tables[table_name]

        if has_data:
            table_ref = f"B{BANK_HEADER_ROW}:L{last}"
        else:
            table_ref = f"B{BANK_HEADER_ROW}:L{BANK_FIRST_DATA_ROW}"

        table = Table(displayName=table_name, ref=table_ref)
        table.tableStyleInfo = _TABLE_STYLE
        ws.add_table(table)

        ws.freeze_panes = "B4"

