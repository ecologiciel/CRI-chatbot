# Alertmanager receiver

`POST /api/v1/internal/alerts` is disabled unless an independent
`ALERTMANAGER_WEBHOOK_SECRET` is configured on the API. It accepts the normal
Alertmanager object containing an `alerts` array and requires an Authorization
header using the Bearer scheme. Use a randomly generated secret of at least 32
bytes, stored outside source control. Limit the webhook network path to trusted
monitoring components. Do not reuse the reverse-proxy or WhatsApp secrets.

Configure Alertmanager `webhook_configs.http_config.authorization` with
`type: Bearer` and `credentials_file` pointing to a protected file inside the
Alertmanager container. Mount that file from a secret manager or protected host
file; do not put the value into the YAML. Update both ends together and test a
firing and a resolved alert after rotation. This receiver logs selected bounded
labels only: it does not deliver email, create dashboard notifications or
provide durable alert storage. The Hostinger demo does not currently deploy a
Prometheus/Alertmanager stack; configuring this endpoint alone does not create
monitoring or paging.
