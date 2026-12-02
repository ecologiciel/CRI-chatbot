import asyncio
import io
import os
import uuid
from datetime import UTC, datetime
from miniopy_async import Minio
from app.core.database import get_session_factory
from app.core.tenant import TenantContext
from app.models.admin import Admin
from app.models.enums import AdminRole, KBDocumentStatus, TenantStatus
from app.models.kb import KBDocument
from app.models.tenant import Tenant
from app.services.auth.service import AuthService
from app.services.tenant.provisioning import TenantProvisioningService

async def main():
    if os.environ.get('POSTGRES_HOST') != 'fixture-db' or os.environ.get('POSTGRES_DB') != 'ragtest_ui':
        raise RuntimeError('Refusing non-fixture database')
    tenant_id = uuid.UUID('11111111-1111-4111-8111-111111111111')
    admin_id = uuid.UUID('22222222-2222-4222-8222-222222222222')
    doc_id = uuid.UUID('33333333-3333-4333-8333-333333333333')
    factory = get_session_factory()
    async with factory() as session:
        session.add(Tenant(id=tenant_id, slug='fixture', name='Institution fictive', region='fixture', status=TenantStatus.active))
        await session.flush()
        session.add(Admin(id=admin_id, email='reviewer@example.com', password_hash=AuthService.hash_password('FixturePassword123!'), full_name='Relecteur fictif', role=AdminRole.admin_tenant, tenant_id=tenant_id, is_active=True))
        await session.commit()
    await TenantProvisioningService()._create_schema('fixture')
    tenant = TenantContext(tenant_id, 'fixture', 'Institution fictive', 'active', None)
    async with tenant.db_session() as session:
        session.add(KBDocument(id=doc_id, title='Document fictif de contrôle', language='fr', file_path='kb/fixture.txt', status=KBDocumentStatus.indexed, validated_at=datetime.now(UTC), validated_by=admin_id, source_authority='Fixture', source_reference='Test', source_version='v1'))
    store = Minio('fixture-minio:9000', access_key='fixtureuser', secret_key='fixture-pass', secure=False)
    await store.make_bucket('cri-fixture')
    content = b'Fichier fictif pour test de revue'
    await store.put_object('cri-fixture', 'kb/fixture.txt', io.BytesIO(content), len(content))
    print('FIXTURE_SEEDED')
asyncio.run(main())
