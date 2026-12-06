# n8n Automation Plugin setup

Configure the Runtime process without placing credentials in the manifest. Local development reads `.env`; process environment variables take precedence:

- `N8N_BASE_URL`: n8n origin, for example `https://automation.example.com`
- `N8N_API_KEY`: optional API key used to read back execution status
- `N8N_WEBHOOK_SECRET`: optional shared secret sent only to the workflow webhook
- `N8N_TIMEOUT_SECONDS`: request timeout (default 30)
- `N8N_WORKFLOWS_JSON`: canonical workflow catalog

Example catalog (no credentials):

```json
[{"id":"provider-workflow-id","name":"테스트 자동화","webhook_path":"webhook/jarvis-example","active":true}]
```

The webhook response must contain `execution_id` and a terminal `status`. `SUCCESS` is accepted only after execution read-back (when an API key is configured) or the provider's typed terminal response has been retained. Keep the n8n workflow response free of secrets.

The Core policy defaults `automation.execute` to `ASK`. Approval must occur before the webhook is called.
