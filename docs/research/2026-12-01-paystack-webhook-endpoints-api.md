# Research: can Paystack webhook URLs be registered through the API?

**Retrieved:** 2026-12-01. **Question:** `apps/commerce/paystack.py::register_webhook` calls
`POST {PAYSTACK_BASE_URL}/webhook`. Does Paystack expose an endpoint that does this?

| Claim | Source | Type | Confidence |
|---|---|---|---|
| Paystack has a **Webhook Endpoints API**. It sends events to multiple URLs and lets you choose the events per URL. | [paystack.com/docs/api/webhook-endpoints](https://paystack.com/docs/api/webhook-endpoints/) (search snippet only; the page returned HTTP 403 to automated fetch) | Official | Medium |
| The API includes fetching an endpoint by `webhook_url_code`, deleting one, and a signed test "ping" (limited to 10 pings per 60 s per environment). The response wording includes "Webhook endpoint created" with a `webhook_url` field. | same page (search snippet) | Official | Medium |
| The exact HTTP method and path for **create** were **not** visible. | n/a | n/a | Unknown |
| The documented primary method is the Dashboard: Developers → API configuration → save the webhook URL. Test and live modes have separate URLs. | [paystack.com/docs/payments/webhooks](https://paystack.com/docs/payments/webhooks/), [hookdeck.com/webhooks/paystack](https://hookdeck.com/webhooks/paystack) | Official + unofficial | High |
| The webhook signing secret is generated, rotated and revoked in the Dashboard. The signature arrives in the `Paystack-Signature` header. | v2 webhooks docs (search snippet) | Official | Medium |

## Conclusion
An endpoints API appears to exist, but this repository's `POST /webhook` path is **unverified**.
The Dashboard remains the authoritative way to set the URL. Do not rely on the owner-only
registration endpoint until one sandbox call (with a test key) confirms the path and response
shape. A human should read the docs page in a browser, because it blocks automated fetching.
