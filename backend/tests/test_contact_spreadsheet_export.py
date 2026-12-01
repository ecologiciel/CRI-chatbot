"""Exported contact values must not become spreadsheet formulas."""

import csv
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from openpyxl import load_workbook

from app.services.contact.import_export import ContactImportExportService


@pytest.mark.asyncio
async def test_csv_and_xlsx_export_untrusted_values_as_inert_text():
    values = ["=1+1", "+1+2", "-1+2", "@SUM(1)", "  =1+1", "\t=1+1", "\ufeff=1+1", 'Safe, "name"']
    contacts = [
        SimpleNamespace(
            phone="+212612345678",
            name=value,
            language=None,
            cin=None,
            opt_in_status=None,
            tags=[value],
            source=None,
            created_at=None,
        )
        for value in values
    ]
    rows = MagicMock()
    rows.scalars.return_value.all.return_value = contacts
    session = AsyncMock()
    session.execute.return_value = rows
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=session)
    context.__aexit__ = AsyncMock(return_value=None)
    tenant = MagicMock()
    tenant.db_session.return_value = context
    service = ContactImportExportService()

    csv_rows = list(csv.reader(io.StringIO(await service.export_to_csv(tenant))))
    for index, value in enumerate(values, start=1):
        expected = "'" + value if index < len(values) else value
        assert csv_rows[index][0] == "'+212612345678"
        assert csv_rows[index][1] == expected
        assert csv_rows[index][5] == expected

    workbook = load_workbook(io.BytesIO(await service.export_to_xlsx(tenant)), data_only=False)
    sheet = workbook.active
    for index, value in enumerate(values, start=2):
        assert sheet.cell(index, 2).value == value
        assert sheet.cell(index, 2).data_type == "s"
        assert sheet.cell(index, 6).value == value
        assert sheet.cell(index, 6).data_type == "s"
    workbook.close()


@pytest.mark.asyncio
async def test_safe_csv_phone_can_be_imported_back():
    existing = MagicMock()
    existing.all.return_value = []
    inserted = MagicMock()
    inserted.scalars.return_value.all.return_value = ["fixture"]
    session = AsyncMock()
    session.execute.side_effect = [existing, inserted]
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=session)
    context.__aexit__ = AsyncMock(return_value=None)
    tenant = MagicMock(slug="fixture")
    tenant.db_session.return_value = context
    result = await ContactImportExportService().import_contacts(
        tenant, b"phone,name\n'+212612345678,Fixture\n", "fixture.csv"
    )
    assert result.created == 1
    assert not result.errors
