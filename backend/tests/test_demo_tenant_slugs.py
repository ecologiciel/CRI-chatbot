"""New institution identifiers must remain usable by the public demo route."""

import pytest
from pydantic import ValidationError

from app.schemas.tenant import TenantCreate


@pytest.mark.parametrize(
    "slug",
    ["admin", "api", "public", "system", "tenant", "template", "test", "login", "dashboard", "sa"],
)
def test_reserved_demo_routes_cannot_be_created(slug):
    with pytest.raises(ValidationError):
        TenantCreate(name="Institution", region="Fixture", slug=slug)


@pytest.mark.parametrize("slug", ["onssa", "a1", "x" * 50])
def test_valid_institution_slug_is_accepted(slug):
    assert TenantCreate(name="Institution", region="Fixture", slug=slug).slug == slug
