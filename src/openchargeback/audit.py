"""Audit logging for billing operations.

Emits structured log events that can be consumed by Splunk, Elasticsearch,
or any log aggregator that supports JSON or key=value format.

Configure via config.yaml:
    logging:
      enabled: true  # set to false to disable audit logging
      level: INFO
      format: json  # or 'splunk' for key=value format
      file: /var/log/openchargeback/audit.log  # optional

Events are automatically formatted based on config.logging.format.
"""

from typing import Any

import structlog

# Module state
_logger: structlog.BoundLogger | None = None
_enabled: bool = True


def configure(enabled: bool = True) -> None:
    """Configure the audit logger.

    Args:
        enabled: Whether audit logging is enabled.
    """
    global _enabled
    _enabled = enabled


def _get_logger() -> structlog.BoundLogger:
    """Get or create the audit logger."""
    global _logger
    if _logger is None:
        _logger = structlog.get_logger("audit")
    return _logger


def _emit(
    event_type: str,
    action: str,
    **kwargs: Any,
) -> None:
    """Emit an audit log event.

    Args:
        event_type: Category of event (import, export, statement, email, period, charge)
        action: Specific action (created, sent, approved, rejected, etc.)
        **kwargs: Additional event-specific fields
    """
    if not _enabled:
        return

    logger = _get_logger()
    logger.info(
        f"{event_type}.{action}",
        event_type=event_type,
        action=action,
        **kwargs,
    )


# Import events
def log_import(
    filename: str,
    source: str,
    period: str,
    row_count: int,
    total_cost: float,
    flagged_count: int = 0,
    user: str | None = None,
    central_rows: int = 0,
    central_cost: float = 0.0,
    rejected_rows: int = 0,
    rejected_cost: float = 0.0,
) -> None:
    """Log a data import event.

    central_* are rows paid centrally (imports.paid_centrally) and rejected_*
    are rows refused for a row-level error.  Neither is billed; both are here
    so the event accounts for the whole file, not just what landed.
    """
    _emit(
        "import",
        "completed",
        filename=filename,
        source=source,
        period=period,
        row_count=row_count,
        total_cost=round(total_cost, 2),
        flagged_count=flagged_count,
        central_rows=central_rows,
        central_cost=round(central_cost, 2),
        rejected_rows=rejected_rows,
        rejected_cost=round(rejected_cost, 2),
        user=user or "system",
    )


# Export events
def log_journal_export(
    period: str,
    format: str,
    row_count: int,
    total_cost: float,
    include_flagged: bool = False,
    user: str | None = None,
) -> None:
    """Log a journal export event."""
    _emit(
        "export",
        "journal",
        period=period,
        format=format,
        row_count=row_count,
        total_cost=round(total_cost, 2),
        include_flagged=include_flagged,
        user=user or "system",
    )


def log_close_package(
    period: str,
    filename: str,
    sha256: str,
    user: str | None = None,
) -> None:
    """Log a forensic close-package download event."""
    _emit(
        "export",
        "close_package",
        period=period,
        filename=filename,
        sha256=sha256,
        user=user or "system",
    )


# Statement events
def log_statement_generated(
    period: str,
    pi_email: str,
    total_cost: float,
    charge_count: int,
    pdf_path: str | None = None,
) -> None:
    """Log a statement generation event."""
    _emit(
        "statement",
        "generated",
        period=period,
        pi_email=pi_email,
        total_cost=round(total_cost, 2),
        charge_count=charge_count,
        pdf_path=pdf_path,
    )


def log_statement_sent(
    period: str,
    pi_email: str,
    total_cost: float,
    user: str | None = None,
) -> None:
    """Log a statement email sent event."""
    _emit(
        "statement",
        "sent",
        period=period,
        pi_email=pi_email,
        total_cost=round(total_cost, 2),
        user=user or "system",
    )


# Email events
def log_email_sent(
    recipient: str,
    subject: str,
    status: str = "sent",
    error: str | None = None,
) -> None:
    """Log an email event."""
    kwargs: dict[str, Any] = {
        "recipient": recipient,
        "subject": subject,
        "status": status,
    }
    if error:
        kwargs["error"] = error
    _emit("email", status, **kwargs)


# Charge review events
def log_charge_approved(
    charge_id: int,
    period: str,
    pi_email: str,
    amount: float,
    note: str | None = None,
    user: str | None = None,
) -> None:
    """Log a charge approval event."""
    _emit(
        "charge",
        "approved",
        charge_id=charge_id,
        period=period,
        pi_email=pi_email,
        amount=round(amount, 2),
        note=note or "",
        user=user or "system",
    )


def log_charge_rejected(
    charge_id: int,
    period: str,
    pi_email: str,
    amount: float,
    reason: str | None = None,
    user: str | None = None,
) -> None:
    """Log a charge rejection event."""
    _emit(
        "charge",
        "rejected",
        charge_id=charge_id,
        period=period,
        pi_email=pi_email,
        amount=round(amount, 2),
        reason=reason or "",
        user=user or "system",
    )


def log_charges_bulk_approved(
    period: str,
    count: int,
    total_amount: float,
    user: str | None = None,
) -> None:
    """Log a bulk charge approval event."""
    _emit(
        "charge",
        "bulk_approved",
        period=period,
        count=count,
        total_amount=round(total_amount, 2),
        user=user or "system",
    )


# Period events
def log_period_created(
    period: str,
    user: str | None = None,
) -> None:
    """Log a period creation event."""
    _emit(
        "period",
        "created",
        period=period,
        user=user or "system",
    )


def log_period_closed(
    period: str,
    total_cost: float,
    charge_count: int,
    user: str | None = None,
) -> None:
    """Log a period close event."""
    _emit(
        "period",
        "closed",
        period=period,
        total_cost=round(total_cost, 2),
        charge_count=charge_count,
        user=user or "system",
    )


def log_period_finalized(
    period: str,
    total_cost: float,
    statement_count: int,
    user: str | None = None,
) -> None:
    """Log a period finalization event."""
    _emit(
        "period",
        "finalized",
        period=period,
        total_cost=round(total_cost, 2),
        statement_count=statement_count,
        user=user or "system",
    )


def log_period_reopened(
    period: str,
    reason: str,
    user: str | None = None,
) -> None:
    """Log a period reopen event."""
    _emit(
        "period",
        "reopened",
        period=period,
        reason=reason,
        user=user or "system",
    )


# User events
def log_user_created(
    username: str,
    email: str,
    role: str,
    created_by: str | None = None,
) -> None:
    """Log a user creation event."""
    _emit(
        "user",
        "created",
        username=username,
        email=email,
        role=role,
        created_by=created_by or "system",
    )


def log_user_updated(
    username: str,
    changes: str,
    user: str | None = None,
) -> None:
    """Log a user update event."""
    _emit(
        "user",
        "updated",
        username=username,
        changes=changes,
        user=user or "system",
    )


def log_user_deleted(
    username: str,
    user: str | None = None,
) -> None:
    """Log a user deletion event."""
    _emit(
        "user",
        "deleted",
        username=username,
        user=user or "system",
    )


def log_user_password_reset(
    username: str,
    user: str | None = None,
) -> None:
    """Log an admin password reset event."""
    _emit(
        "user",
        "password_reset",
        username=username,
        user=user or "system",
    )


def log_user_password_changed(
    username: str,
) -> None:
    """Log a self-service password change event."""
    _emit(
        "user",
        "password_changed",
        username=username,
    )


# Authentication events
#
# These are emitted for the collector's benefit, not ours.  OpenChargeback does
# not decide which of them matter -- every authentication action produces a line
# and triage happens downstream.
def log_login(
    username: str,
    role: str,
    method: str,
    source_ip: str | None = None,
) -> None:
    """Log a successful login.

    Args:
        username: The account that authenticated.
        role: The role it authenticated as.
        method: Which credential store answered -- database, config, or
            recovery.  A recovery login bypasses the database entirely and is
            the one worth alerting on.
        source_ip: Peer address, or the reverse proxy's if OCB sits behind one.
    """
    _emit(
        "auth",
        "login",
        username=username,
        role=role,
        method=method,
        source_ip=source_ip or "unknown",
        user=username,
    )


def log_login_failed(
    username: str,
    reason: str = "invalid_credentials",
    source_ip: str | None = None,
) -> None:
    """Log a failed login attempt."""
    _emit(
        "auth",
        "login_failed",
        username=username,
        reason=reason,
        source_ip=source_ip or "unknown",
        user=username,
    )


def log_logout(
    username: str,
    source_ip: str | None = None,
) -> None:
    """Log an explicit logout."""
    _emit(
        "auth",
        "logout",
        username=username,
        source_ip=source_ip or "unknown",
        user=username,
    )


def log_session_invalidated(
    user_id: str,
    reason: str = "user_no_longer_exists",
    source_ip: str | None = None,
) -> None:
    """Log a validly signed session that OCB refused, and why.

    This is not session *expiry* -- an expired cookie is rejected by the session
    middleware without the application ever seeing it, so there is nothing to
    emit.  This fires when a cookie with a good signature is presented after
    the session it carries stopped counting.  ``reason`` is one of:

    - ``user_no_longer_exists`` -- deleted, or removed from config.yaml
    - ``logged_out`` -- that login was ended; someone presented a copy
    - ``password_changed`` -- the account's password changed since login
    - ``unbound_session`` -- issued before sessions were bound to a login
    """
    _emit(
        "auth",
        "session_invalidated",
        username=user_id,
        reason=reason,
        source_ip=source_ip or "unknown",
        user=user_id,
    )


def log_password_change_failed(
    username: str,
    reason: str,
) -> None:
    """Log a rejected self-service password change."""
    _emit(
        "auth",
        "password_change_failed",
        username=username,
        reason=reason,
        user=username,
    )



def log_cross_origin_refused(
    method: str,
    path: str,
    origin: str,
    host: str,
    source_ip: str | None = None,
) -> None:
    """Log a state-changing request refused because it came from another site.

    The browser names the page that sent a form in its Origin (or Referer)
    header.  One that doesn't match this host is a cross-site request forgery
    attempt, or a proxy rewriting Host that web.trusted_origins should name.
    """
    _emit(
        "auth",
        "cross_origin_refused",
        method=method,
        path=path,
        origin=origin,
        host=host,
        source_ip=source_ip or "unknown",
    )

# Settings events
def log_settings_changed(
    setting: str,
    detail: str,
    user: str | None = None,
) -> None:
    """Log a change to runtime settings.

    Args:
        setting: Which setting group changed (e.g. review_patterns).
        detail: Human-readable summary of the change.
        user: Who made it.
    """
    _emit(
        "settings",
        "changed",
        setting=setting,
        detail=detail,
        user=user or "system",
    )


def log_data_reset(
    tables: str,
    user: str | None = None,
) -> None:
    """Log a destructive dev-mode data reset."""
    _emit(
        "settings",
        "data_reset",
        tables=tables,
        user=user or "system",
    )
