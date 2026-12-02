import asyncio
import os
import uuid
from app.core.database import get_session_factory
from app.models.admin import Admin
from app.models.enums import AdminRole
from app.services.auth.service import AuthService

async def main():
    if os.environ.get('POSTGRES_HOST') != 'fixture-db' or os.environ.get('POSTGRES_DB') != 'ragtest_ui':
        raise RuntimeError('Refusing non-fixture database')
    async with get_session_factory()() as session:
        session.add(Admin(id=uuid.uuid4(), email='fixture@example.com',
            password_hash=AuthService.hash_password('FixturePassword123!'),
            full_name='Fixture', role=AdminRole.super_admin, tenant_id=None, is_active=True))
        await session.commit()
    print('SUPER_ADMIN_FIXTURE_READY')

asyncio.run(main())
