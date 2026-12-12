from decimal import Decimal
from urllib.parse import urlparse

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

JUDGE_MODEL = "claude-haiku-5-5"

# Haiku 5.5 prices in USD per million tokens, prompts up to 100k tokens.
# Source: official Anthropic pricing docs, read 2026-12-13.
HAIKU_INPUT_USD_PER_MTOK = 0.10
HAIKU_OUTPUT_USD_PER_MTOK = 0.50
HAIKU_CACHE_WRITE_5M_USD_PER_MTOK = 0.125
HAIKU_CACHE_WRITE_1H_USD_PER_MTOK = 0.20
HAIKU_CACHE_READ_USD_PER_MTOK = 0.01

# Frontier priority weights (see seedcrawl/priority.py).
W_ANCHOR = 0.45
W_PARENT = 0.25
W_INLINK = 0.20
W_HOPS = 0.10
MAX_HOPS = 4

HOST_DELAY_SECONDS = 2.0
MAX_PAGES_PER_DOMAIN = 25

MAX_SEEDS_PER_JOB = 20
MAX_PAGES_PER_JOB = 5000
MAX_USD_PER_JOB = 3.00
MAX_MINUTES_PER_JOB = 30
MAX_RUNNING_JOBS_PER_KEY = 2


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql:///seedcrawl"
    test_database_url: str = "postgresql:///seedcrawl_test"
    anthropic_api_key: SecretStr | None = None
    brave_api_key: SecretStr | None = None
    daily_usd_cap: Decimal = Decimal("10.00")
    public_base_url: str = "http://localhost:8000"
    # Where the watch page lives; empty means the API's own public URL.
    watch_base_url: str = ""
    # Comma-separated origins allowed to call the API from a browser; empty allows none.
    cors_origins: str = ""

    # Open access lets anyone start a crawl without a key, within these
    # limits; the daily spend cap still applies to every job.
    open_access: bool = False
    open_max_running_jobs: int = 2
    open_max_pages: int = 300
    open_max_usd: Decimal = Decimal("0.25")
    open_max_minutes: int = 10
    # Spend of keyless jobs created today (UTC); DAILY_USD_CAP covers everything.
    open_daily_usd_cap: Decimal = Decimal("2.00")
    # Read the client address from X-Real-IP, or else the last X-Forwarded-For
    # hop. Only behind exactly one proxy that sets them.
    trust_proxy_headers: bool = False

    # Shown on the start page when set: a finished job to look at, and the
    # README the footer links to.
    example_job: str = ""
    readme_url: str = ""

    # Concurrent event streams the API serves, in all and for any one job.
    sse_max_streams: int = 50
    sse_max_streams_per_job: int = 10

    @property
    def watch_url_base(self) -> str:
        return (self.watch_base_url or self.public_base_url).rstrip("/")

    @property
    def allowed_origins(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def user_agent(self) -> str:
        host = urlparse(self.public_base_url).hostname
        return f"seedcrawl/0.1 (+https://{host}/about)"
