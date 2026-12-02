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
    fixtures = [
        ('fixture', '11111111-1111-4111-8111-111111111111', '22222222-2222-4222-8222-222222222222', '33333333-3333-4333-8333-333333333333', 'reviewer@example.com', 'Document fictif de contrôle', b'Fichier fictif pour test de revue'),
        ('fixtureb', '44444444-4444-4444-8444-444444444444', '55555555-5555-4555-8555-555555555555', '66666666-6666-4666-8666-666666666666', 'reviewerb@example.com', 'Document fictif institution B', b'Fichier prive de institution B'),
    ]
    factory = get_session_factory()
    store = Minio('fixture-minio:9000', access_key='fixtureuser', secret_key='fixture-pass', secure=False)
    for slug, tid, aid, did, email, title, content in fixtures:
        tenant_id, admin_id, doc_id = map(uuid.UUID, (tid, aid, did))
        async with factory() as session:
            session.add(Tenant(id=tenant_id, slug=slug, name=f'Institution fictive {slug}', region='fixture', status=TenantStatus.active))
            await session.flush()
            session.add(Admin(id=admin_id, email=email, password_hash=AuthService.hash_password('FixturePassword123!'), full_name='Relecteur fictif', role=AdminRole.admin_tenant, tenant_id=tenant_id, is_active=True))
            await session.commit()
        await TenantProvisioningService()._create_schema(slug)
        tenant = TenantContext(tenant_id, slug, f'Institution fictive {slug}', 'active', None)
        async with tenant.db_session() as session:
            session.add(KBDocument(id=doc_id, title=title, language='fr', file_path='kb/fixture.txt', status=KBDocumentStatus.indexed, validated_at=datetime.now(UTC), validated_by=admin_id, source_authority='Fixture', source_reference='Test', source_version='v1'))
        await store.make_bucket(f'cri-{slug}')
        await store.put_object(f'cri-{slug}', 'kb/fixture.txt', io.BytesIO(content), len(content))
    print('TWO_FIXTURES_SEEDED')
asyncio.run(main())
