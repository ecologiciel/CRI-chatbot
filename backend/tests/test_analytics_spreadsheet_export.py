"""Analytics exports must preserve visitor data without spreadsheet formulas."""

from unittest.mock import AsyncMock

import pytest
from openpyxl import load_workbook

from app.services.analytics.service import AnalyticsService


@pytest.mark.asyncio
async def test_analytics_excel_uses_literal_text_for_untrusted_values():
    service = AnalyticsService()
    service.get_overview = AsyncMock(
        return_value={
            "conversations_total": 7,
            "conversations_trend": 2.5,
            "messages_total": 10,
            "messages_trend": 0,
            "resolution_rate": 42.5,
            "resolution_trend": -1,
            "csat_average": 4.5,
            "csat_trend": 1,
        }
    )
    service.get_timeseries = AsyncMock(
        return_value=[
            {
                "date": "=1+1",
                "conversations": 3,
                "messages": 4,
                "escalations": 1,
            }
        ]
    )
    service.get_languages = AsyncMock(
        return_value=[
            {
                "label": '=HYPERLINK("https://example.test")',
                "count": 5,
                "percentage": 50.0,
            }
        ]
    )
    samples = [
        "=1+1",
        "+1+2",
        "-1+2",
        "@SUM(1)",
        "  =1+1",
        "\t=1+1",
        "\ufeff=1+1",
        "Question ordinaire",
    ]
    service.get_top_questions = AsyncMock(
        return_value=[
            {
                "question": value,
                "count": index + 1,
                "status": "uncovered",
            }
            for index, value in enumerate(samples)
        ]
    )

    buffer = await service.export_excel(object(), "30d")
    workbook = load_workbook(buffer, data_only=False)
    sheet = workbook["Questions fréquentes"]
    for index, value in enumerate(samples, start=2):
        assert sheet.cell(index, 1).value == value
        assert sheet.cell(index, 1).data_type == "s"
        assert sheet.cell(index, 2).value == index - 1
        assert sheet.cell(index, 2).data_type == "n"
    assert workbook["Séries temporelles"]["A2"].value == "=1+1"
    assert workbook["Séries temporelles"]["A2"].data_type == "s"
    assert workbook["Langues"]["A2"].data_type == "s"
    assert workbook["Vue d'ensemble"]["B2"].value == 7
    assert all(cell.data_type != "f" for ws in workbook for row in ws for cell in row)
    workbook.close()
