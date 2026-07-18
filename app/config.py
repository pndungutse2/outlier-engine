"""Central configuration. All settings come from environment variables (.env locally,
host-provided env vars in production). Never hardcode secrets.
"""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"  # development | production

    # Railway/Render inject DATABASE_URL automatically when you attach Postgres.
    # Locally, docker-compose supplies it (see docker-compose.yml).
    database_url: str = "postgresql+asyncpg://outlier:outlier@localhost:5432/outlier"

    # Milestone 1: YouTube ingestion.
    youtube_api_key: str = ""  # YouTube Data API v3 key (Google Cloud Console)

    # Transcript pipeline tier 3 fallback (app/transcribe.py). Empty = Whisper
    # disabled; the captions-only tiers (1-2) still work without this.
    openai_api_key: str = ""

    # Raw contents of a Netscape-format cookies.txt (export from a real,
    # dedicated-for-this Google account logged into youtube.com — NOT your
    # main account, to bound the blast radius if YouTube ever flags it).
    # yt-dlp's audio download (tier 3, app/transcribe.py) gets blocked by
    # YouTube's bot-check from Railway's datacenter IP without this. Empty =
    # unauthenticated downloads, same as today.
    yt_dlp_cookies: str = ""

    # Base URL of the bgutil-ytdlp-pot-provider companion service (a
    # separate Railway service running brainicism/bgutil-ytdlp-pot-provider)
    # — YouTube requires a PO (Proof-of-Origin) Token for format/stream
    # requests, cookies or not; yt-dlp queries this service to generate one
    # per video instead of implementing the attestation crypto itself.
    # Empty = no PO Token sent, which surfaces as yt-dlp's "Requested format
    # is not available" error.
    yt_dlp_pot_provider_url: str = ""

    # Explainer paywall (app/billing.py). Empty secret key = billing
    # endpoints disabled, same graceful-degradation pattern as OpenAI/SMTP.
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    stripe_price_id: str = ""  # the $9/month recurring Price, created in the Stripe dashboard

    # Operator access: HTTP Basic Auth guarding /jobs/*, /admin/*, and the
    # /settings page itself. Empty password = admin access always refused.
    admin_username: str = "admin"
    admin_password: str = ""

    # Scheduler: periodic refresh + rescore. Off by default (local/CI); enable in prod.
    scheduler_enabled: bool = False
    refresh_interval_hours: int = 6

    # Signup notifications: SMTP creds for a mailbox (e.g. Hostinger) that sends
    # a "someone subscribed" email. Empty host = notifications silently skipped.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""  # defaults to smtp_user if unset
    notify_email: str = ""  # where signup notifications are sent

    # Instagram Graph API (app/instagram.py) — posts the carousel built by
    # app/social.py. A long-lived token for an Instagram Business/Creator
    # account (Meta Developer App, instagram_business_content_publish
    # permission) and that account's numeric ID. Empty token = posting
    # disabled, same graceful-degradation pattern as Stripe/OpenAI/SMTP —
    # set once Meta finishes verifying the account.
    instagram_access_token: str = ""
    instagram_business_account_id: str = ""

    # YouTube Shorts upload (app/youtube_upload.py) — a different auth model
    # from youtube_api_key above: that's a read-only API key for the public
    # Data API (search/channels/videos.list); uploading a video needs OAuth
    # 2.0 user consent for the channel itself. client_id/secret come from a
    # Google Cloud OAuth client (Console -> APIs & Services -> Credentials);
    # refresh_token comes from a one-time consent flow for that channel's
    # Google account. Empty client_id = uploads disabled, same
    # graceful-degradation pattern as everywhere else in this app.
    youtube_oauth_client_id: str = ""
    youtube_oauth_client_secret: str = ""
    youtube_oauth_refresh_token: str = ""

    # Web push (app/push.py) — standing AlertSubscription matches
    # (app/alerts.py) push to a subscribed browser/device, not just email.
    # A VAPID keypair identifies this server to push services (FCM, Mozilla
    # Push, etc.); generate once with `uv run vapid --gen` (py-vapid, a
    # pywebpush dependency) and set on the host. Empty private key = push
    # silently disabled, same graceful-degradation pattern as everywhere
    # else in this app. The public key isn't secret — it's handed to the
    # browser via GET /push/vapid-public-key for PushManager.subscribe().
    vapid_private_key: str = ""
    vapid_public_key: str = ""
    vapid_claims_email: str = ""  # contact address push services may use to reach the operator


settings = Settings()

# Railway provides postgres:// URLs; SQLAlchemy async needs postgresql+asyncpg://
for _prefix in ("postgres://", "postgresql://"):
    if settings.database_url.startswith(_prefix):
        settings.database_url = settings.database_url.replace(_prefix, "postgresql+asyncpg://", 1)
        break
