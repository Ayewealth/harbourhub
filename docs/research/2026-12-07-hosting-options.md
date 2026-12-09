# Hosting options to replace the current EC2 setup

- **Date researched:** 2026-12-07
- **Method:** web search snippets. Prices were not checked on the live checkout pages, so confirm each one before buying.
- **Question:** what should Harbour Hub move to, for lower and more predictable cost than AWS EC2?

## What we run today (from the repo)

- **Server:** one EC2 instance (S3 region eu-north-1, Stockholm). It runs nginx, gunicorn (`harbourhub-web`), Celery worker and beat, PostgreSQL (localhost) and Redis (localhost), managed by systemd.
- **Deploy:** a GitHub Actions SSH deploy that runs `git reset`, `migrate`, then `systemctl restart`.
- **Files:** S3 bucket `harbour-hub-storage` holds static and media files. nginx proxies `/static/` to S3.
- **Needs:** 4 processes plus Postgres and Redis. 4 GB RAM is the floor; 8 GB is comfortable.

## Prices found (USD or EUR per month, list price)

| Option | Spec | Price | Billing | Source type |
|---|---|---|---|---|
| AWS Lightsail Medium | 2 vCPU, 4 GB, 80 GB SSD, 4 TB transfer | $24 | Fixed monthly | Official ([pricing](https://aws.amazon.com/lightsail/pricing), [bundles](https://docs.aws.amazon.com/lightsail/latest/userguide/amazon-lightsail-bundles.html)) |
| AWS Lightsail Large | 2 vCPU, 8 GB, 160 GB SSD, 5 TB transfer | $44 | Fixed monthly | Official (same) |
| DigitalOcean Basic Droplet | 2 vCPU, 4 GB, 80 GB SSD, 4 TB transfer | $24 | Fixed monthly, then $0.01/GB over the transfer allowance | Third-party, consistent ([BetterStack](https://betterstack.com/community/guides/web-servers/digitalocean-review/), [Infratally](https://infratally.com/articles/digitalocean-droplet-pricing-guide-2026/)); official page: [DO pricing](https://www.digitalocean.com/pricing/droplets) |
| Hostinger KVM 2 | 2 vCPU, 8 GB (confirm) | $8.79 to $8.99 prepaid, then $14.99 on renewal | 24-month prepay | Official ([hostinger.com/vps-hosting.md](https://www.hostinger.com/vps-hosting.md)) plus a [Valebyte](https://valebyte.com/en/providers/hostinger/) tracker |
| Hostinger KVM 4 | 4 vCPU, 16 GB (confirm) | $12.99 prepaid, then $28.99 on renewal | 24-month prepay | Same |
| Namecheap Pulsar | 2 cores, 2 GB | $6.88/month yearly, renews at $106.56/year | Annual | Official ([namecheap.com/hosting/vps](https://www.namecheap.com/hosting/vps.aspx)). Too small for us. |
| Namecheap Quasar | 4 cores, 6 GB (confirm) | $12.88 for year 1, then $15.88 ($190.56/year renewal) | Annual | [TechRadar](https://www.techradar.com/pro/website-hosting/is-namecheap-still-cheap), [Namecheap renewal notice](https://www.namecheap.com/blog/price-updates-for-whmcs-cpanel-and-vps-hosting-plans/) |
| Contabo Cloud VPS 10 | 4 vCPU, 8 GB, 75 GB NVMe | €3.60 to €4.50 | Monthly or term | Official EU page plus third-party pages, which conflict ([contabo.com](https://contabo.com/en/locations/europe)) |
| Hetzner CX33 | 4 vCPU, 8 GB | €8.49 (was €6.49) | Monthly | Official ([price adjustment](https://docs.hetzner.com/general/infrastructure-and-availability/price-adjustment/)). Availability limited since June 2026. |
| Hetzner CPX22 | 2 vCPU AMD | €19.49 (up about 225% on 15 Jun 2026) | Monthly | Secondary ([heise](https://heise.de/-11333037), [Bitdoze](https://www.bitdoze.com/hetzner-cloud-cost-optimized-plans/)) |
| Railway | $10/GB RAM and $20/vCPU per month, egress $0.05/GB, volumes $0.15/GB | Usage plus the $5 Hobby or $20 Pro plan fee | Per-second usage | Official ([docs](https://docs.railway.com/reference/pricing/plans)) |
| Render | Per instance: about $7 starter web or worker, about $19 for 1 GB Postgres, about $10 Key Value | One worked example totals about $86 | Fixed per instance plus a workspace fee | Third-party, conflicting ([Render pricing](https://render.com/pricing), [Activepieces](https://www.activepieces.com/blog/render-pricing-2026-free-tier-workers-total-cost.md)) |
| Lagos-based VPS | varies | varies | varies | Vendor marketing only ([Africloud](https://africloud.com/ng), [Lineserve](https://www.lineserve.net/ng/vps)) |

## Notes

- **Railway** bills by usage, so the monthly amount moves. That is the same problem as EC2, though the bill is likely smaller.
- **Render** bills by instance size, so it is predictable. Each process (web, worker, beat) and each data store is its own line item.
- **Hetzner** stopped being the obvious budget pick after the June 2026 increases and capacity limits.
- **Contabo** is often reported as oversold, with variable performance and slow support. We did not verify this here, but it is a reason to avoid it for a payments backend.
- **Self-managing a VPS** means we own off-site Postgres backups, OS patching, TLS renewal and monitoring. Today's EC2 setup already requires all of this.
