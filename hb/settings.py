"""
Harbour Hub - Django Settings (cleaned & production-ready)
"""

import os
import ssl
from pathlib import Path
from datetime import timedelta
from decouple import config, Csv  # type: ignore
from celery.schedules import crontab  # type: ignore

BASE_DIR = Path(__file__).resolve().parent.parent

# =============================================================================
# CORE SETTINGS
# =============================================================================

DEBUG = config("DEBUG", default=False, cast=bool)
ENVIRONMENT = config("ENVIRONMENT", default="development")

SECRET_KEY = config("SECRET_KEY", default="change-this-in-production")

ALLOWED_HOSTS = config(
    "ALLOWED_HOSTS", default="localhost,127.0.0.1", cast=Csv()
)

SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
USE_X_FORWARDED_HOST = True
USE_X_FORWARDED_PORT = True

SITE_URL = config("SITE_URL", default="http://localhost:8000")
# Public base URL of this API; unsubscribe links point here, not at the frontend.
API_BASE_URL = config("API_BASE_URL", default=SITE_URL)
SITE_NAME = config("SITE_NAME", default="Harbour Hub")
FRONTEND_URL = config("FRONTEND_URL", default="http://localhost:3000")

# =============================================================================
# APPLICATIONS
# =============================================================================

DJANGO_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
]

THIRD_PARTY_APPS = [
    "rest_framework",
    "rest_framework_simplejwt",
    "rest_framework_simplejwt.token_blacklist",
    "corsheaders",
    "django_filters",
    "drf_spectacular",
    "mptt",
    "django_celery_beat"
]

if DEBUG and config("ENABLE_DEBUG_TOOLBAR", default=False, cast=bool):
    THIRD_PARTY_APPS.append("debug_toolbar")

if config("ENABLE_DJANGO_EXTENSIONS", default=False, cast=bool):
    THIRD_PARTY_APPS.append("django_extensions")

if config("USE_S3", default=False, cast=bool):
    THIRD_PARTY_APPS.append("storages")

LOCAL_APPS = [
    "apps.core",
    "apps.accounts",
    "apps.listings",
    "apps.categories",
    "apps.inquiries",
    "apps.admin_panel",
    "apps.analytics",
    "apps.store",
    "apps.reviews",
    "apps.commerce",
    "apps.financials",
    "apps.notifications",
    "apps.messaging",
    "apps.support",
    "apps.compliance"
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

# =============================================================================
# MIDDLEWARE
# =============================================================================

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "posthog.integrations.django.PosthogContextMiddleware",
]

if DEBUG and config("ENABLE_DEBUG_TOOLBAR", default=False, cast=bool):
    MIDDLEWARE.append("debug_toolbar.middleware.DebugToolbarMiddleware")

# =============================================================================
# RATE LIMIT (global middleware)
# =============================================================================
if config("RATELIMIT_ENABLE", default=False, cast=bool):
    MIDDLEWARE.insert(
        0,  # add first so it runs before auth/session
        "django_ratelimit.middleware.RatelimitMiddleware"
    )
    RATELIMIT_ENABLE = True
    RATELIMIT_USE_CACHE = "default"
    RATELIMIT_IP_META_KEY = config(
        "RATELIMIT_IP_META_KEY", default="HTTP_X_FORWARDED_FOR")
else:
    RATELIMIT_ENABLE = False


ROOT_URLCONF = "hb.urls"

# =============================================================================
# TEMPLATES
# =============================================================================

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "hb.wsgi.application"

# =============================================================================
# DATABASE
# =============================================================================

DATABASE_URL = config("DATABASE_URL", default=None)

if DATABASE_URL:
    import dj_database_url  # type: ignore

    DATABASES = {"default": dj_database_url.parse(DATABASE_URL)}
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": config("DB_NAME", default="harbour_hub"),
            "USER": config("DB_USER", default="postgres"),
            "PASSWORD": config("DB_PASSWORD", default="password"),
            "HOST": config("DB_HOST", default="localhost"),
            "PORT": config("DB_PORT", default="5432"),
            "CONN_MAX_AGE": config("DB_CONN_MAX_AGE", default=600, cast=int),
        }
    }

AUTH_USER_MODEL = "accounts.User"

# =============================================================================
# PASSWORD VALIDATORS
# =============================================================================

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": (
            "django.contrib.auth.password_validation."
            "UserAttributeSimilarityValidator"
        )
    },
    {
        "NAME": (
            "django.contrib.auth.password_validation."
            "MinimumLengthValidator"
        ),
        "OPTIONS": {
            "min_length": config("PASSWORD_MIN_LENGTH", default=8, cast=int)
        },
    },
    {
        "NAME": (
            "django.contrib.auth.password_validation."
            "CommonPasswordValidator"
        )
    },
    {
        "NAME": (
            "django.contrib.auth.password_validation."
            "NumericPasswordValidator"
        )
    },
]

# =============================================================================
# I18N / TZ
# =============================================================================

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

# =============================================================================
# STATIC & MEDIA (AWS S3)
# =============================================================================

USE_S3 = config("USE_S3", default=False, cast=bool)

if USE_S3:
    AWS_ACCESS_KEY_ID = config("AWS_ACCESS_KEY_ID")
    AWS_SECRET_ACCESS_KEY = config("AWS_SECRET_ACCESS_KEY")
    AWS_STORAGE_BUCKET_NAME = config("AWS_STORAGE_BUCKET_NAME")
    AWS_S3_REGION_NAME = config("AWS_S3_REGION_NAME", default="eu-north-1")
    AWS_DEFAULT_ACL = None
    AWS_QUERYSTRING_AUTH = True
    AWS_S3_FILE_OVERWRITE = False

    AWS_S3_CUSTOM_DOMAIN = config(
        "AWS_S3_CUSTOM_DOMAIN",
        default=(
            f"{AWS_STORAGE_BUCKET_NAME}.s3."
            f"{AWS_S3_REGION_NAME}.amazonaws.com"
        )
    )

    AWS_S3_OBJECT_PARAMETERS = {
        "CacheControl": "max-age=86400",
    }

    STORAGES = {
        "default": {
            "BACKEND": "storages.backends.s3.S3Storage",
            "OPTIONS": {
                "location": "media",
            },
        },
        "staticfiles": {
            "BACKEND": "storages.backends.s3.S3Storage",
            "OPTIONS": {
                "location": "static",
            },
        },
    }

    STATIC_URL = f"https://{AWS_S3_CUSTOM_DOMAIN}/static/"
    MEDIA_URL = f"https://{AWS_S3_CUSTOM_DOMAIN}/media/"

else:
    STATIC_ROOT = config(
        "STATIC_ROOT", default=os.path.join(BASE_DIR, "staticfiles"))
    MEDIA_ROOT = config("MEDIA_ROOT", default=os.path.join(BASE_DIR, "media"))
    STATIC_URL = "/static/"
    MEDIA_URL = "/media/"
# =============================================================================
# CACHE
# =============================================================================

REDIS_URL = config(
    "REDIS_URL",
)

CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": REDIS_URL,
        "TIMEOUT": config("CACHE_TIMEOUT", default=3600, cast=int),
        "KEY_PREFIX": config("CACHE_KEY_PREFIX", default="harbour_hub"),
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
            "CONNECTION_POOL_KWARGS": {
                "max_connections": 100,
                "ssl_cert_reqs": None,  # ensures no SSL warnings
            },
            "SSL": True,
        },
    }
}


# Optional (recommended): store user sessions in Redis
SESSION_ENGINE = "django.contrib.sessions.backends.cache"
SESSION_CACHE_ALIAS = "default"

# Optional: cache timeout defaults
CACHE_TTL = 60 * 15  # 15 minutes

# =============================================================================
# EMAIL
# =============================================================================

EMAIL_BACKEND = config(
    "EMAIL_BACKEND", default="django.core.mail.backends.smtp.EmailBackend")
EMAIL_HOST = config("EMAIL_HOST", default="localhost")
EMAIL_PORT = config("EMAIL_PORT", default=587, cast=int)
EMAIL_USE_TLS = config("EMAIL_USE_TLS", default=True, cast=bool)
EMAIL_USE_SSL = config("EMAIL_USE_SSL", default=False, cast=bool)
EMAIL_HOST_USER = config("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = config("EMAIL_HOST_PASSWORD", default="")

DEFAULT_FROM_EMAIL = config(
    "DEFAULT_FROM_EMAIL", default="noreply@harbourhub.com")
SERVER_EMAIL = config("SERVER_EMAIL", default="server@harbourhub.com")
ADMIN_EMAIL = config("ADMIN_EMAIL", default="admin@harbourhub.com")
SUPPORT_EMAIL = config("SUPPORT_EMAIL", default="support@harbourhubglobal.com")
SECURITY_EMAIL = config("SECURITY_EMAIL", default="security@harbourhub.com")
SEND_WELCOME_EMAIL = config("SEND_WELCOME_EMAIL", default=True, cast=bool)
SEND_INQUIRY_NOTIFICATIONS = config(
    "SEND_INQUIRY_NOTIFICATIONS", default=True, cast=bool
)
# Sample data seeding is opt-in. `create_sample_data` refuses to run unless this
# is true (or it is called with --force), so it can never fire in production.
SEED_SAMPLE_DATA = config("SEED_SAMPLE_DATA", default=False, cast=bool)

# Notification channels. Every one is optional; empty means the adapter no-ops.
SMS_PROVIDER = config("SMS_PROVIDER", default="")
TERMII_API_KEY = config("TERMII_API_KEY", default="")
TERMII_SENDER_ID = config("TERMII_SENDER_ID", default="HarbourHub")
VAPID_PUBLIC_KEY = config("VAPID_PUBLIC_KEY", default="")
VAPID_PRIVATE_KEY = config("VAPID_PRIVATE_KEY", default="")
VAPID_SUBJECT = config(
    "VAPID_SUBJECT", default="mailto:support@harbourhubglobal.com"
)
OPS_WEBHOOK_URL = config("OPS_WEBHOOK_URL", default="")
# DRF
# =============================================================================

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_PAGINATION_CLASS": (
        "rest_framework.pagination.PageNumberPagination"
    ),
    "PAGE_SIZE": config("DEFAULT_PAGE_SIZE", default=20, cast=int),
    "DEFAULT_FILTER_BACKENDS": [
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.AnonRateThrottle",
        "rest_framework.throttling.UserRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "anon": config("API_RATE_LIMIT", default="100/hour"),
        "user": config("API_RATE_LIMIT", default="1000/hour"),
        "burst": config("API_BURST_LIMIT", default="100/minute"),
    },
}

# =============================================================================
# SPECTACULAR (API Docs)
# =============================================================================
SPECTACULAR_SETTINGS = {
    "TITLE": config("API_TITLE", default="Harbour Hub API"),
    "DESCRIPTION": config(
        "API_DESCRIPTION",
        default=(
            "Harbour Hub is an oil & gas / marine equipment marketplace. This "
            "schema is the source of truth for the REST API used by the web and "
            "mobile clients.\n\n"
            "**Authentication.** Send `Authorization: Bearer <access_token>`. "
            "Obtain tokens from `POST /auth/login/` (or the OTP flow), and rotate "
            "them with `POST /auth/refresh/`. Logout blacklists the refresh token.\n\n"
            "**Money.** Every stored amount is Decimal NGN. Buyers pay the item "
            "subtotal plus delivery only; there is no buyer-side platform fee. The "
            "platform earns a seller commission snapshot at payment time. Foreign "
            "listing prices are converted once at checkout and the rate is stored "
            "on the order item. Display conversion never mutates stored money.\n\n"
            "**Pagination.** List endpoints use page-number pagination with "
            "`?page=` and a configurable `PAGE_SIZE` (default 20). Responses "
            "contain `count`, `next`, `previous`, and `results`.\n\n"
            "**Errors.** Validation failures return `400` with DRF field errors "
            "(`{\"field\": [\"message\"]}`). Business-rule failures return "
            "`{\"error\": \"...\"}` with `400`, `403`, or `404`. Gateway "
            "failures return `502`/`503`. See `docs/api/messages.md` for the "
            "complete catalogue.\n\n"
            "**Ids.** Integer `id` values are the API keys. `order_number`, "
            "`reference`, and slugs are display-only unless an endpoint explicitly "
            "accepts them.\n\n"
            "The human-readable reference lives in `docs/api/`."
        ),
    ),
    "VERSION": config("API_VERSION", default="1.0.0"),
    "SERVE_INCLUDE_SCHEMA": False,
    "COMPONENT_SPLIT_REQUEST": True,
    "POSTPROCESSING_HOOKS": [
        "drf_spectacular.hooks.postprocess_schema_enums",
        "apps.core.schema_hooks.mark_deprecated_fields",
    ],
    "CONTACT": {
        "name": "Harbour Hub",
        "url": "https://harbourhubglobal.com",
    },
    "LICENSE": {"name": "Proprietary"},
    "SERVERS": [
        {"url": "https://api.harbourhubglobal.com", "description": "Production"},
        {"url": "http://localhost:8000", "description": "Local development"},
    ],
    "TAGS": [
        {"name": "auth", "description": "Registration, login, OTP, 2FA, password, sessions, onboarding, profile, delivery addresses."},
        {"name": "listings", "description": "Listing CRUD, images, publish/pause/archive, saved items."},
        {"name": "stores", "description": "Public store directory, store profile, store analytics, shipping profiles."},
        {"name": "categories", "description": "Public category tree and admin category management."},
        {"name": "commerce", "description": "Cart, checkout, payments, orders, rentals, disputes, and admin marketplace reporting."},
        {"name": "quotes", "description": "Quote requests, vendor responses, and conversion to cart."},
        {"name": "financials", "description": "Bank accounts, vendor wallets, earnings, and payouts."},
        {"name": "notifications", "description": "In-app notifications and per-user channel preferences."},
        {"name": "messages", "description": "Conversations and messages attached to listings and quotes."},
        {"name": "inquiries", "description": "Listing inquiries, replies, spam, and close actions."},
        {"name": "reviews", "description": "Listing and store reviews with rating aggregates."},
        {"name": "admin-panel", "description": "Staff dashboard: vendors, listings, orders, payments, users, roles, settings, reports, careers."},
        {"name": "analytics", "description": "Admin analytics and exports."},
        {"name": "compliance", "description": "Compliance documents and status."},
        {"name": "support", "description": "Support tickets and ticket messages."},
        {"name": "search", "description": "Global search, suggestions, history, and feedback."},
        {"name": "careers", "description": "Public job openings."},
    ],
    # Shows enum values in description
    "ENUM_GENERATE_CHOICE_DESCRIPTION": True,
    "ENUM_ADD_EXPLICIT_BLANK_NULL_CHOICE": False,
    "ENUM_NAME_OVERRIDES": {
        "OrderStatusEnum": "apps.commerce.models.Order.Status",
        "QuoteRequestStatusEnum": "apps.commerce.models.QuoteRequest.Status",
        "PaymentStatusEnum": "apps.commerce.models.Payment.Status",
        "SupportTicketStatusEnum": "apps.support.models.SupportTicket.Status",
        "DisputeStatusEnum": "apps.commerce.models.Dispute.Status",
        "ListingStatusEnum": "apps.listings.models.Listing.Status",
        "RaisedByRoleEnum": "apps.support.models.SupportTicket.RaisedBy",
        "QuoteRequestPurchaseTypeEnum": "apps.commerce.models.QuoteRequest.PurchaseType",
        "CartItemPurchaseTypeEnum": "apps.commerce.models.CartItem.PurchaseType",
        "VerificationRequestStatusEnum": "apps.accounts.models.VerificationRequest.Status",
        "ReportedContentStatusEnum": "apps.admin_panel.models.ReportedContent.Status",
        "InquiryStatusEnum": "apps.inquiries.models.Inquiry.Status",
        "VendorEarningStatusEnum": "apps.financials.models.VendorEarning.Status",
        "PayoutStatusEnum": "apps.financials.models.Payout.Status",
        "ComplianceStatusEnum": "apps.compliance.models.ComplianceDocument.Status",
    },
}


# =============================================================================
# JWT
# =============================================================================

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(
        hours=config("JWT_ACCESS_TOKEN_LIFETIME_HOURS", default=24, cast=int)
    ),
    "REFRESH_TOKEN_LIFETIME": timedelta(
        days=config("JWT_REFRESH_TOKEN_LIFETIME_DAYS", default=7, cast=int)
    ),
    "ROTATE_REFRESH_TOKENS": config(
        "JWT_ROTATE_REFRESH_TOKENS", default=True, cast=bool
    ),
    "BLACKLIST_AFTER_ROTATION": True,
    "UPDATE_LAST_LOGIN": True,
    "ALGORITHM": "HS256",
    "SIGNING_KEY": SECRET_KEY,
    "AUTH_HEADER_TYPES": ("Bearer",),
}

# =============================================================================
# CORS & CSRF
# =============================================================================

CORS_ALLOWED_ORIGINS = config(
    "CORS_ALLOWED_ORIGINS",
    default="http://localhost:3000,http://127.0.0.1:3000",
    cast=Csv(),
)
CORS_ALLOW_CREDENTIALS = True
CORS_ALLOW_ALL_ORIGINS = DEBUG and config(
    "CORS_ALLOW_ALL_ORIGINS", default=False, cast=bool)

CSRF_TRUSTED_ORIGINS = config(
    "CSRF_TRUSTED_ORIGINS",
    default="http://localhost:3000,http://127.0.0.1:3000",
    cast=Csv(),
)

# =============================================================================
# SECURITY HEADERS
# =============================================================================
SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"


# =============================================================================
# LOGGING
# =============================================================================

LOG_LEVEL = config("LOG_LEVEL", default="INFO")
LOG_FILE_PATH = config("LOG_FILE_PATH", default="logs/harbour_hub.log")
os.makedirs(os.path.dirname(LOG_FILE_PATH), exist_ok=True)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {module} {message}",
            "style": "{",
        },
        "simple": {
            "format": "{levelname} {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
        "file": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": LOG_FILE_PATH,
            "maxBytes": config(
                "LOG_MAX_SIZE_MB", default=100, cast=int
            ) * 1024 * 1024,
            "backupCount": config("LOG_BACKUP_COUNT", default=5, cast=int),
            "formatter": "verbose",
        },
    },
    "root": {
        "handlers": ["console", "file"],
        "level": LOG_LEVEL,
    },
    "loggers": {
        "django": {
            "handlers": ["console", "file"],
            "level": LOG_LEVEL,
            "propagate": False,
        },
        "harbour_hub": {
            "handlers": ["console", "file"],
            "level": LOG_LEVEL,
            "propagate": False,
        },
    },
}

# =============================================================================
# SENTRY
# =============================================================================

SENTRY_DSN = config("SENTRY_DSN", default=None)
if SENTRY_DSN:
    import sentry_sdk
    from sentry_sdk.integrations.django import DjangoIntegration
    from sentry_sdk.integrations.celery import CeleryIntegration

    sentry_sdk.init(
        dsn=SENTRY_DSN,
        integrations=[DjangoIntegration(), CeleryIntegration()],
        traces_sample_rate=0.1,
        send_default_pii=True,
        environment=ENVIRONMENT,
    )

# =============================================================================
# CELERY
# =============================================================================

CELERY_BROKER_URL = config("CELERY_BROKER_URL", default=f"{REDIS_URL}/1")
CELERY_RESULT_BACKEND = config(
    "CELERY_RESULT_BACKEND", default=f"{REDIS_URL}/2")
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = TIME_ZONE
CELERY_BEAT_SCHEDULER = "django_celery_beat.schedulers:DatabaseScheduler"

# Secure Redis SSL (important for Aiven)
CELERY_BROKER_USE_SSL = {
    'ssl_cert_reqs': ssl.CERT_NONE
}
CELERY_REDIS_BACKEND_USE_SSL = {
    'ssl_cert_reqs': ssl.CERT_NONE
}

# Retry connection on startup to avoid race conditions
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True

CELERY_BEAT_SCHEDULE = {
    # run expire_listings_task every hour
    "expire-listings-every-hour": {
        "task": "apps.listings.tasks.expire_listings_task",
        "schedule": crontab(minute=0, hour="*/1"),
    },

    # Analytics snapshot updater – runs every 10 minutes
    "compute-analytics-snapshot": {
        "task": "apps.analytics.tasks.compute_and_cache_analytics",
        "schedule": crontab(minute="*/10"),  # every 10 minutes
    },

    "send-rental-reminders-daily": {
        "task": "apps.notifications.tasks.send_rental_reminders_task",
        "schedule": crontab(hour=8, minute=0),  # 8am daily
    },
    "release-pending-earnings-every-hour": {
        "task": "apps.financials.tasks.release_pending_earnings_task",
        "schedule": crontab(minute=0, hour="*/1"),
    },
    "advance-rental-order-statuses-every-hour": {
        "task": "apps.commerce.tasks.advance_rental_order_statuses_task",
        "schedule": crontab(minute=0, hour="*/1"),
    },
    "reconcile-pending-payments-every-five-minutes": {
        "task": "apps.commerce.tasks.reconcile_pending_payments_task",
        "schedule": crontab(minute="*/5"),
    },
    "expire-checkout-sessions-every-minute": {
        "task": "apps.commerce.tasks.expire_checkout_sessions_task",
        "schedule": crontab(minute="*"),
    },
    "update-compliance-statuses-daily": {
        "task": "apps.compliance.tasks.update_compliance_statuses_task",
        "schedule": crontab(hour=1, minute=0),
    },
}

# =============================================================================
# HTTPS / HSTS (only in production)
# =============================================================================
if not DEBUG:
    # Use cast=bool so "False" in .env becomes a real False in Python
    SECURE_SSL_REDIRECT = config(
        "SECURE_SSL_REDIRECT", default=False, cast=bool)

    # Disable HSTS for now since we don't have a domain/SSL
    SECURE_HSTS_SECONDS = config(
        "SECURE_HSTS_SECONDS", default=0)
    SECURE_HSTS_INCLUDE_SUBDOMAINS = config(
        "SECURE_HSTS_INCLUDE_SUBDOMAINS", default=False, cast=bool)
    SECURE_HSTS_PRELOAD = config(
        "SECURE_HSTS_PRELOAD", default=False, cast=bool)

# =============================================================================
# PAYSTACK
# =============================================================================
PAYSTACK_SECRET_KEY = config("PAYSTACK_SECRET_KEY", default="")
PAYSTACK_PUBLIC_KEY = config("PAYSTACK_PUBLIC_KEY", default="")
PAYSTACK_CALLBACK_URL = config(
    "PAYSTACK_CALLBACK_URL",
    default="http://localhost:3000/payment/callback"
)
PAYSTACK_WEBHOOK_URL = config(
    "PAYSTACK_WEBHOOK_URL",
    default="https://api.harbourhubglobal.com/commerce/webhooks/paystack/",
)
# Paystack's per-transaction ceiling. Raise this only after Paystack has
# approved a higher limit for the business.
PAYSTACK_MAX_TRANSACTION_NGN = config(
    "PAYSTACK_MAX_TRANSACTION_NGN", default=10_000_000, cast=int
)
PAYOUT_DISPATCH_MODE = config("PAYOUT_DISPATCH_MODE", default="manual")

# =============================================================================
# SOCIAL LOGIN
# =============================================================================
GOOGLE_CLIENT_ID = config("GOOGLE_CLIENT_ID", default="")
APPLE_CLIENT_ID = config("APPLE_CLIENT_ID", default="")

# =============================================================================
# POSTHOG
# =============================================================================
POSTHOG_PROJECT_API_KEY = config("POSTHOG_PROJECT_API_KEY", default="")
POSTHOG_HOST = config("POSTHOG_HOST", default="https://eu.i.posthog.com")
