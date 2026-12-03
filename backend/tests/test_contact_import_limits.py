"""Bound application reads and rows for synthetic contact imports."""
import io
import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from openpyxl import Workbook

from app.api.v1.contacts import MAX_CONTACT_IMPORT_BYTES, import_contacts
from app.core.exceptions import ValidationError
from app.services.contact.import_export import (
    ContactImportExportService,
    ImportResult,
    _validate_excel_archive,
)


@pytest.mark.asyncio
async def test_import_reads_at_most_limit_plus_one_and_rejects_large_file():
    upload = MagicMock(filename="fixture.csv")
    upload.read = AsyncMock(return_value=b"x" * (MAX_CONTACT_IMPORT_BYTES + 1))
    service = MagicMock()
    service.import_contacts = AsyncMock()
    with patch("app.api.v1.contacts.get_import_export_service", return_value=service):
        with pytest.raises(ValidationError, match="volumineux"):
            await import_contacts(upload, MagicMock(slug="fixture"), MagicMock(sub="fixture"))
    upload.read.assert_awaited_once_with(MAX_CONTACT_IMPORT_BYTES + 1)
    service.import_contacts.assert_not_awaited()


@pytest.mark.asyncio
async def test_valid_import_and_filename_are_not_logged():
    upload = MagicMock(filename="private-fixture.csv")
    upload.read = AsyncMock(return_value=b"phone\n")
    service = MagicMock(import_contacts=AsyncMock(return_value=ImportResult()))
    logger = MagicMock()
    with patch("app.api.v1.contacts.get_import_export_service", return_value=service), \
         patch("app.api.v1.contacts.logger", logger):
        result = await import_contacts(upload, MagicMock(slug="fixture"), MagicMock(sub="fixture"))
    assert result.created == 0
    assert "private-fixture" not in repr(logger.mock_calls)
    upload.read.assert_awaited_once_with(MAX_CONTACT_IMPORT_BYTES + 1)


@pytest.mark.parametrize("filename", ["../fixture.csv", "dir\\fixture.csv", "fixture\n.csv"])
@pytest.mark.asyncio
async def test_invalid_filename_is_rejected_before_read(filename):
    upload = MagicMock(filename=filename, read=AsyncMock())
    with pytest.raises(ValidationError):
        await import_contacts(upload, MagicMock(slug="fixture"), MagicMock(sub="fixture"))
    upload.read.assert_not_awaited()


def test_csv_row_limit_rejects_during_parse_and_accepts_boundary():
    service = ContactImportExportService()
    with patch("app.services.contact.import_export.MAX_IMPORT_ROWS", 2):
        assert len(service._parse_csv(b"phone\n1\n2\n")) == 2
        with pytest.raises(ValidationError, match="Trop de lignes"):
            service._parse_csv(b"phone\n1\n2\n3\n")
        with pytest.raises(ValidationError, match="Trop de lignes"):
            service._parse_csv(b"phone\n1\n\n\n")


def test_excel_row_limit_always_closes_workbook():
    service = ContactImportExportService()
    workbook = MagicMock()
    workbook.active.max_column = 1
    workbook.active.iter_rows.return_value = iter([("phone",), ("1",), ("2",), ("3",)])
    with patch("app.services.contact.import_export.MAX_IMPORT_ROWS", 2), \
         patch("app.services.contact.import_export.load_workbook", return_value=workbook) as load:
        with pytest.raises(ValidationError, match="Trop de lignes"):
            service._parse_excel(b"synthetic")
    workbook.close.assert_called_once()
    assert load.call_args.kwargs["keep_links"] is False


def test_excel_archive_bounds_expansion_before_loading():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "x")
        archive.writestr("xl/workbook.xml", "x")
        archive.writestr("xl/worksheets/sheet1.xml", "x" * 17)
    with patch("app.services.contact.import_export.MAX_EXCEL_MEMBER_BYTES", 16):
        with pytest.raises(ValidationError, match="décompressé trop volumineux"):
            _validate_excel_archive(buffer.getvalue())


def test_normal_excel_is_accepted_and_parsed():
    buffer = io.BytesIO()
    workbook = Workbook()
    workbook.active.append(["phone", "name"])
    workbook.active.append(["+212600000001", "Fixture"])
    workbook.save(buffer)
    workbook.close()
    _validate_excel_archive(buffer.getvalue())
    assert ContactImportExportService()._parse_excel(buffer.getvalue())[0]["name"] == "Fixture"


@pytest.mark.parametrize("name", ["../outside", "/absolute"])
def test_excel_archive_rejects_unsafe_members(name):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "x")
        archive.writestr("xl/workbook.xml", "x")
        archive.writestr(name, "x")
    with pytest.raises(ValidationError, match="structure invalide"):
        _validate_excel_archive(buffer.getvalue())


def test_excel_archive_rejects_backslash_member():
    entry = MagicMock(filename="dir\\invalid", flag_bits=0, compress_type=zipfile.ZIP_STORED)
    archive = MagicMock()
    archive.__enter__.return_value.infolist.return_value = [entry]
    with patch("app.services.contact.import_export.zipfile.ZipFile", return_value=archive):
        with pytest.raises(ValidationError, match="structure invalide"):
            _validate_excel_archive(b"synthetic")


def test_excel_archive_rejects_unreadable_input():
    with pytest.raises(ValidationError, match="invalide ou illisible"):
        _validate_excel_archive(b"not an excel file")


def test_excel_rejects_excess_columns_and_closes_workbook():
    service = ContactImportExportService()
    workbook = MagicMock()
    workbook.active.max_column = 513
    with patch("app.services.contact.import_export.load_workbook", return_value=workbook):
        with pytest.raises(ValidationError, match="trop de colonnes"):
            service._parse_excel(b"synthetic")
    workbook.close.assert_called_once()
