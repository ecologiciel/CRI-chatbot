# Isolated document AI review browser test

This disposable fixture uses the exact staged API and admin images, a new internal Docker network, fresh PostgreSQL, Redis, MinIO and Qdrant containers, and a test-only Chromium image. It contains no production data and makes no external AI calls. It tests two actual synthetic logins, scoped file downloads, cross-tenant denial in both directions, forged tenant-header denial, grant recording and revocation through the built administration UI and API. A synthetic non-secret API key is present solely to initialize the Gemini client.

Build the browser fixture with `docker build -f tests/e2e/document_ai_review/Dockerfile.browser -t codex-fixture-browser:1.56.1 tests/e2e/document_ai_review`. Ensure candidate images `chatbot-demo-api:doc-review-stage-5827326` and `chatbot-admin:doc-review-stage-c7625a2` exist locally, then run `bash tests/e2e/document_ai_review/run.sh`. The runner deletes only the uniquely named temporary containers, network and directory it creates. The seed script refuses any PostgreSQL host or database other than the fixture values.

A successful test does not establish that AI authorization is enforced: the staged API explicitly returns `enforcement_active: false`. It does not validate production data, disaster recovery, chatbot answer quality or real WhatsApp delivery.
