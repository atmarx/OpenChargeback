"""Configuration loading and validation using Pydantic."""

import os
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator

from .patterns import pattern_problem


def expand_env_vars(value: str) -> str:
    """Expand ${VAR} style environment variables in a string."""
    pattern = re.compile(r"\$\{([^}]+)\}")

    def replacer(match: re.Match[str]) -> str:
        var_name = match.group(1)
        return os.environ.get(var_name, "")

    return pattern.sub(replacer, value)


class DatabaseConfig(BaseModel):
    """Database configuration."""

    path: Path = Field(default=Path("./instance/billing.db"))


class SmtpConfig(BaseModel):
    """SMTP server configuration."""

    host: str
    port: int = 587
    use_tls: bool = True
    username: str = ""
    password: str = ""

    @field_validator("username", "password", mode="before")
    @classmethod
    def expand_env(cls, v: str) -> str:
        """Expand environment variables in credentials."""
        if isinstance(v, str):
            return expand_env_vars(v)
        return v


class EmailConfig(BaseModel):
    """Email sending configuration."""

    from_address: str
    from_name: str = "Research Computing Billing"
    subject_template: str = "Research Computing Charges - {billing_period}"


class TagMappingConfig(BaseModel):
    """Mapping of FOCUS tag names to internal field names."""

    pi_email: str = "pi_email"
    project_id: str = "project_id"
    fund_org: str = "fund_org"
    cost_center: str = "cost_center"
    account_code: str = "account_code"  # Optional account code from charge tags
    # Custom reference fields - map to institution-specific tags
    reference_1: str = ""  # e.g., grant number, award ID
    reference_2: str = ""  # e.g., request ID, ticket number


class OutputConfig(BaseModel):
    """Output directory configuration."""

    pdf_dir: Path = Field(default=Path("./instance/output/pdfs"))
    journal_dir: Path = Field(default=Path("./instance/output/journals"))
    email_dir: Path = Field(default=Path("./instance/output/emails"))  # For dev mode
    # Retained originals of every uploaded source file, by period/source.
    # This is the forensic input layer the monthly close package draws from.
    archive_dir: Path = Field(default=Path("./instance/output/archive"))


class SyslogConfig(BaseModel):
    """Remote syslog destination.

    OpenChargeback forwards everything it emits and does not decide what is
    worth keeping — triage, retention, and forwarding to an analytics tier
    belong to whoever runs the collector.
    """

    host: str
    port: int = 514
    protocol: Literal["udp", "tcp"] = "udp"
    facility: Literal[
        "user", "daemon", "local0", "local1", "local2", "local3",
        "local4", "local5", "local6", "local7",
    ] = "local4"
    # Prefixed to every line so a shared collector can pick this app out.
    ident: str = "openchargeback"

    @field_validator("host", mode="before")
    @classmethod
    def expand_env(cls, v: str) -> str:
        """Expand environment variables so the host can come from the env."""
        if isinstance(v, str):
            return expand_env_vars(v)
        return v


class LoggingConfig(BaseModel):
    """Logging configuration."""

    enabled: bool = True
    level: Literal["DEBUG", "INFO", "WARN", "WARNING", "ERROR"] = "INFO"
    format: Literal["splunk", "json"] = "splunk"
    file: Path | None = None
    syslog: SyslogConfig | None = None


class SourceCredentials(BaseModel):
    """Credentials for a single data source (future API use)."""

    api_url: str = ""
    api_key: str = ""
    api_secret: str = ""
    tenant_id: str = ""
    client_id: str = ""
    client_secret: str = ""

    @field_validator("api_key", "api_secret", "client_secret", mode="before")
    @classmethod
    def expand_env(cls, v: str) -> str:
        """Expand environment variables in credentials."""
        if isinstance(v, str):
            return expand_env_vars(v)
        return v


class WebUserConfig(BaseModel):
    """User configuration for web authentication."""

    email: str
    display_name: str
    password_hash: str
    role: Literal["admin", "reviewer", "viewer"] = "viewer"
    recovery: bool = False  # If true, this user bypasses DB and always works for lockout recovery


class PasswordRequirements(BaseModel):
    """Password policy configuration."""

    min_length: int = 8
    require_uppercase: bool = False
    require_lowercase: bool = False
    require_numbers: bool = False
    require_special_chars: bool = False

    def get_requirements_text(self) -> str:
        """Generate human-readable password requirements."""
        parts = [f"at least {self.min_length} characters"]
        if self.require_uppercase:
            parts.append("one uppercase letter")
        if self.require_lowercase:
            parts.append("one lowercase letter")
        if self.require_numbers:
            parts.append("one number")
        if self.require_special_chars:
            parts.append("one special character (!@#$%^&*)")
        if len(parts) == 1:
            return f"Password must be {parts[0]}."
        return f"Password must contain {', '.join(parts[:-1])}, and {parts[-1]}."

    def validate_password(self, password: str) -> tuple[bool, str | None]:
        """Validate password against requirements.

        Returns:
            Tuple of (is_valid, error_message). error_message is None if valid.
        """
        if len(password) < self.min_length:
            return False, f"Password must be at least {self.min_length} characters."
        if self.require_uppercase and not any(c.isupper() for c in password):
            return False, "Password must contain at least one uppercase letter."
        if self.require_lowercase and not any(c.islower() for c in password):
            return False, "Password must contain at least one lowercase letter."
        if self.require_numbers and not any(c.isdigit() for c in password):
            return False, "Password must contain at least one number."
        if self.require_special_chars:
            special = set("!@#$%^&*()_+-=[]{}|;:,.<>?")
            if not any(c in special for c in password):
                return False, "Password must contain at least one special character."
        return True, None


class ReviewConfig(BaseModel):
    """Configuration for automatic charge flagging and validation."""

    # Regex patterns that trigger review if matched in any charge field
    flag_patterns: list[str] = Field(default_factory=list)
    # Regex patterns that fund/org codes must match (flagged if no match)
    fund_org_patterns: list[str] = Field(default_factory=list)

    @field_validator("flag_patterns", "fund_org_patterns")
    @classmethod
    def patterns_compile(cls, v: list[str]) -> list[str]:
        """Refuse a pattern at startup, not on the first import that hits it."""
        for pattern in v:
            problem = pattern_problem(pattern)
            if problem:
                raise ValueError(f"review pattern {problem}")
        return v


class KnownSourceConfig(BaseModel):
    """Configuration for a known import data source."""

    name: str
    pattern: str = ""  # Optional filename pattern for auto-selection
    fund_org: str = ""  # Fund/org code for journal credits (source receives funds)
    account_code: str = ""  # Default account code for this source


class PaidCentrallyRule(BaseModel):
    """Charges the institution pays for directly, outside chargeback.

    A row matching any rule is never billed, never flagged and never an error.
    It is counted and totaled under the rule's name instead, so the bill and
    the import still add up.  A row that matches is central even if it carries
    tags: something else (an almanac-style FOCUS export, say) bills that spend
    to PIs, and billing it here as well would charge it twice.

    The pattern is a case-insensitive regex searched in the named FOCUS column.
    """

    name: str
    column: Literal["ResourceId", "ResourceName", "ServiceName"]
    pattern: str

    @field_validator("pattern")
    @classmethod
    def pattern_compiles(cls, v: str) -> str:
        """Refuse a bad regex at startup, not on the first import that hits it."""
        if not v:
            raise ValueError("a paid_centrally pattern can't be empty: it would match every row")
        problem = pattern_problem(v)
        if problem:
            raise ValueError(f"paid_centrally pattern {problem}")
        return v


class JournalConfig(BaseModel):
    """Configuration for journal/GL export."""

    # Regex with named capture groups to parse fund_org into components
    # Example: "^(?P<fund>\\d{6})-(?P<orgn>\\d{4})$" for "123456-1234"
    # Example: "^(?P<orgn>[^-]+)-(?P<fund>.+)$" for "DEPT-PROJECT-2024"
    fund_org_regex: str = "^(?P<orgn>[^-]+)-(?P<fund>.+)$"

    @field_validator("fund_org_regex")
    @classmethod
    def fund_org_regex_compiles(cls, v: str) -> str:
        """Run against every charge in a GL export, so refused at startup."""
        if v:
            problem = pattern_problem(v)
            if problem:
                raise ValueError(f"journal.fund_org_regex {problem}")
        return v

    # Regex to validate account codes (optional)
    account_code_regex: str = ""

    # Template file name (in templates/ directory)
    template: str = "journal_gl.csv"

    # Default account code if not specified on charge or source
    default_account: str = ""

    # Where a source with no configured fund_org is credited, so the journal
    # still balances instead of silently dropping the credit. Empty falls back
    # to a visible "CLEARING-<source>" placeholder that both balances the entry
    # and flags that the source needs a real fund_org.
    clearing_fund_org: str = ""

    # Description template for journal entries
    # Available variables: {source}, {period}, {fund_org}, {pi_email}, {project_id}
    debit_description: str = "{source} {period} Research Computing Charges"
    credit_description: str = "{source} {period} Research Computing Charges"


class ImportConfig(BaseModel):
    """Configuration for data imports."""

    known_sources: list[KnownSourceConfig] = Field(default_factory=lambda: [
        KnownSourceConfig(name="AWS", pattern="aws"),
        KnownSourceConfig(name="Azure", pattern="azure"),
        KnownSourceConfig(name="GCP", pattern="gcp"),
        KnownSourceConfig(name="HPC", pattern="hpc"),
        KnownSourceConfig(name="Storage", pattern="storage"),
    ])

    # Bounds for the web import path.  A 15 MB vendor export is roughly 80k
    # FOCUS rows; without a ceiling the request simply runs until the gateway
    # gives up, and the operator gets an opaque 502 instead of a number they
    # can act on.  These make the limit a stated policy rather than whatever
    # the proxy happened to tolerate that day.
    #
    # max_upload_mb bounds the whole POST body, so it covers a multi-file
    # upload as well as a single large one.
    max_upload_mb: int = 64
    max_rows_per_file: int = 1_000_000

    # Where an upload is spooled and staged while it is being parsed.
    #
    # This is not a detail.  A multipart upload is written to disk by the ASGI
    # layer before the route ever sees it, and hardened container platforms
    # routinely mount /tmp as a small tmpfs -- 128 MB is a common figure.  The
    # request then dies inside the multipart parser on ENOSPC, well upstream of
    # any handler that could explain itself, and the browser gets a bare 500.
    # Defaulting to the instance directory puts uploads on the volume the
    # deployment already had to provision for the database and the archive,
    # rather than on whatever the platform decided /tmp should be.
    #
    # Falls back to the system temp directory, loudly, if this is not writable.
    temp_dir: Path = Field(default=Path("./instance/tmp"))
    # Per-row errors are worth reporting, but a systematically bad file (every
    # row missing pi_email, say) would otherwise build one string per row.
    max_errors_reported: int = 100

    # Resources the institution pays for itself, e.g. an AI platform whose
    # usage another system bills to PIs.  See PaidCentrallyRule.
    paid_centrally: list[PaidCentrallyRule] = Field(default_factory=list)


class WebConfig(BaseModel):
    """Web server configuration."""

    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8000
    secret_key: str = ""
    session_lifetime_hours: int = 8
    users: dict[str, WebUserConfig] = Field(default_factory=dict)
    password_requirements: PasswordRequirements = Field(default_factory=PasswordRequirements)
    # Other origins allowed to send state-changing requests, beyond the host
    # the request names.  Only needed when a proxy rewrites the Host header so
    # the app sees a different name than the browser used.  Exact origins:
    # scheme, host and optional port; no wildcards, no paths.
    trusted_origins: list[str] = Field(default_factory=list)

    @field_validator("trusted_origins")
    @classmethod
    def exact_origins_only(cls, v: list[str]) -> list[str]:
        """A wildcard here would quietly turn the CSRF check off."""
        for origin in v:
            if not re.fullmatch(r"https?://[a-z0-9.-]+(:[0-9]+)?", origin):
                raise ValueError(
                    f"web.trusted_origins entries must be exact origins like "
                    f"https://chargeback.example.edu, not {origin!r}"
                )
        return v

    @field_validator("secret_key", mode="before")
    @classmethod
    def expand_env(cls, v: str) -> str:
        """Expand environment variables in secret key."""
        if isinstance(v, str):
            return expand_env_vars(v)
        return v


class DemoConfig(BaseModel):
    """A public demo instance: say so on every page, and hand visitors files.

    Off by default.  When on, every page (the login page too) carries a banner
    with the shared sign-in, how long until the instance resets, and a list of
    sample FOCUS files to import.  The reset itself is the deployment's job
    (deploy/demo/entrypoint.sh wipes the instance on the hour); this block only
    tells people it's coming.

    The password here is shown to anyone who loads the page.  That's the point
    of a demo login, and it's why this is never a real account's password: the
    matching user in web.users should exist only on a demo instance.
    """

    enabled: bool = False
    username: str = ""
    password: str = ""
    # Minutes between resets, counted from the top of the hour (UTC), so the
    # banner and the entrypoint's loop agree without talking to each other.
    reset_minutes: int = Field(default=60, ge=1, le=1440)
    # CSV files offered for download at /demo/samples/<name>.  Only *.csv
    # directly inside this directory are listed or served.
    samples_dir: Path | None = None
    # Origins added to the CSP's script-src, for a host that injects its own
    # script (projects.xram.net's shared site bar).  Each must be an https
    # origin: no keywords, no wildcards, no paths.
    script_src: list[str] = Field(default_factory=list)

    @field_validator("script_src")
    @classmethod
    def https_origins_only(cls, v: list[str]) -> list[str]:
        """A source list is easy to widen by accident ('*', 'unsafe-eval')."""
        for origin in v:
            if not re.fullmatch(r"https://[a-z0-9.-]+(:[0-9]+)?", origin):
                raise ValueError(
                    f"demo.script_src entries must be https origins like "
                    f"https://xram.net, not {origin!r}"
                )
        return v

    @field_validator("reset_minutes")
    @classmethod
    def divides_a_day(cls, v: int) -> int:
        """The entrypoint counts from the epoch, the banner from midnight UTC.

        They agree only when the period divides a day evenly.
        """
        if 1440 % v:
            raise ValueError("demo.reset_minutes must divide 1440 (a day) evenly")
        return v


class Config(BaseModel):
    """Root configuration model."""

    dev_mode: bool = False  # When true, emails go to files instead of SMTP
    currency: str = "$"  # Currency symbol for display (e.g., "$", "€", "£")
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    smtp: SmtpConfig | None = None
    email: EmailConfig | None = None
    tag_mapping: TagMappingConfig = Field(default_factory=TagMappingConfig)
    output: OutputConfig = Field(default_factory=OutputConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    sources: dict[str, SourceCredentials] = Field(default_factory=dict)
    web: WebConfig = Field(default_factory=WebConfig)
    review: ReviewConfig = Field(default_factory=ReviewConfig)
    imports: ImportConfig = Field(default_factory=ImportConfig)
    journal: JournalConfig = Field(default_factory=JournalConfig)
    demo: DemoConfig = Field(default_factory=DemoConfig)


def config_location(config_path: Path | None = None) -> tuple[Path, bool]:
    """Which config file a load would read, and whether it was named explicitly.

    An operator can point at the config via env (the container sets
    CONFIG_PATH); FOCUS_BILLING_CONFIG is the historical name.  A path named
    either way is meant to exist, so it counts as explicit.  Otherwise the
    implicit default, instance/config.yaml.
    """
    if config_path is not None:
        return config_path, True
    env_path = os.environ.get("CONFIG_PATH") or os.environ.get("FOCUS_BILLING_CONFIG")
    if env_path:
        return Path(env_path), True
    return Path("instance/config.yaml"), False


def load_config(config_path: Path | None = None) -> Config:
    """Load configuration from YAML file.

    Args:
        config_path: Path to config file. If None, looks for config.yaml
                    in current directory.

    Returns:
        Validated Config object.

    Raises:
        FileNotFoundError: If config file doesn't exist.
        ValidationError: If config is invalid.
    """
    config_path, explicit = config_location(config_path)

    if not config_path.exists():
        # A path the caller explicitly named (via --config or an env var) that
        # doesn't exist is an error: silently falling back to a fresh default
        # config writes to the wrong ledger with a success exit code.  Only the
        # implicit default location gets the first-run convenience fallback.
        if explicit:
            raise FileNotFoundError(f"Config file not found: {config_path}")
        return Config()

    with open(config_path) as f:
        raw_config = yaml.safe_load(f) or {}

    return Config(**raw_config)


def ensure_directories(config: Config) -> None:
    """Create output directories if they don't exist."""
    config.output.pdf_dir.mkdir(parents=True, exist_ok=True)
    config.output.journal_dir.mkdir(parents=True, exist_ok=True)
    config.output.archive_dir.mkdir(parents=True, exist_ok=True)

    # Create email output dir in dev mode
    if config.dev_mode:
        config.output.email_dir.mkdir(parents=True, exist_ok=True)

    if config.logging.file:
        config.logging.file.parent.mkdir(parents=True, exist_ok=True)
