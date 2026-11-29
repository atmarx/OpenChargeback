"""Command-line interface for FOCUS Billing."""

from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from . import __version__
from .config import Config, load_config
from .db.repository import Charge, Database, PeriodLockedError
from .logging import configure_logging


def _cli_user() -> str:
    """Attribute CLI actions to the OS user — audit fields must never be empty."""
    import getpass

    try:
        return f"cli:{getpass.getuser()}"
    except Exception:
        return "cli:unknown"

# Create Typer app with subcommands
app = typer.Typer(
    name="openchargeback",
    help="FOCUS-format billing data processor for research computing chargebacks.",
    no_args_is_help=True,
)

# Subcommand groups
periods_app = typer.Typer(help="Manage billing periods.")
sources_app = typer.Typer(help="Manage data sources.")
review_app = typer.Typer(help="Review flagged charges.")

app.add_typer(periods_app, name="periods")
app.add_typer(sources_app, name="sources")
app.add_typer(review_app, name="review")

# Rich console for nice output
console = Console()

# Global options
ConfigOption = Annotated[
    Path | None,
    typer.Option("--config", "-c", help="Path to config file"),
]


def get_config(config_path: Path | None) -> Config:
    """Load configuration and apply its logging settings."""
    config = load_config(config_path)
    # Without this, config.logging.file/format/level are inert and CLI audit
    # events fall through to structlog's default dev console renderer.
    configure_logging(config)
    return config


def fmt_currency(value: float, config: Config) -> str:
    """Format a value with the configured currency symbol."""
    return f"{config.currency}{value:,.2f}"


def get_db(config: Config) -> Database:
    """Get database connection and ensure it's initialized."""
    # Create the DB's parent dir so a first run in a fresh directory gets a
    # clean "created instance/billing.db" instead of an OperationalError
    # traceback ("unable to open database file").
    config.database.path.parent.mkdir(parents=True, exist_ok=True)
    db = Database(config.database.path)
    db.initialize()
    return db


@app.command()
def version() -> None:
    """Show version information."""
    console.print(f"openchargeback version {__version__}")


@app.command()
def ingest(
    file: Annotated[Path, typer.Argument(help="FOCUS CSV file to import")],
    source: Annotated[str, typer.Option("--source", "-s", help="Source name (e.g., aws, azure)")],
    period: Annotated[
        str | None,
        typer.Option("--period", "-p", help="Expected billing period (YYYY-MM) for validation"),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Parse and validate without committing to database"),
    ] = False,
    config_path: ConfigOption = None,
) -> None:
    """Import billing data from a FOCUS CSV file."""
    from . import audit
    from .ingest.focus import ingest_focus_file
    from .output.close_package import archive_input_file

    config = get_config(config_path)

    if dry_run:
        console.print("[yellow]DRY RUN - no changes will be made[/yellow]")

    db = None if dry_run else get_db(config)

    try:
        result = ingest_focus_file(
            file_path=file,
            source_name=source,
            expected_period=period,
            config=config,
            db=db,
            dry_run=dry_run,
        )

        # Display results
        table = Table(title="Import Summary")
        table.add_column("Metric", style="cyan")
        table.add_column("Value", style="green")

        table.add_row("File", str(file))
        table.add_row("Source", source)
        table.add_row("Period(s)", ", ".join(result.periods))
        table.add_row("Total Rows", str(result.total_rows))
        table.add_row("Total Cost", fmt_currency(result.total_cost, config))
        table.add_row("Flagged Rows", str(result.flagged_rows))
        table.add_row("Flagged Cost", fmt_currency(result.flagged_cost, config))
        for rule, tally in result.central_by_rule.items():
            table.add_row(
                f"Paid Centrally: {rule}",
                f"{int(tally['rows'])} rows, {fmt_currency(tally['cost'], config)} (not billed)",
            )
        if result.rejected_rows:
            table.add_row(
                "Rejected Rows",
                f"{result.rejected_rows} rows, {fmt_currency(result.rejected_cost, config)} (not billed)",
            )

        console.print(table)

        if not dry_run and db and result.landed:
            # Same forensic guarantees as the web upload path: retain the
            # original source file for the close package and write the
            # audit-trail entry. A CLI-driven month must not produce a close
            # package with an empty inputs/ directory.  That holds when some
            # rows were refused, too: the rest are in the database, so the
            # file they came from belongs in the package.
            content = file.read_bytes()
            for imported_period in result.periods:
                archive_input_file(
                    content=content,
                    period=imported_period,
                    source=source,
                    filename=file.name,
                    config=config,
                )
                audit.log_import(
                    filename=file.name,
                    source=source,
                    period=imported_period,
                    row_count=result.total_rows,
                    total_cost=result.total_cost,
                    flagged_count=result.flagged_rows,
                    user=_cli_user(),
                    central_rows=result.central_rows,
                    central_cost=result.central_cost,
                    rejected_rows=result.rejected_rows,
                    rejected_cost=result.rejected_cost,
                )

        if result.errors:
            console.print(f"\n[red]Errors ({result.total_errors:,}):[/red]")
            for error in result.errors[:10]:  # Show first 10
                console.print(f"  - {error}")
            if result.total_errors > 10:
                console.print(f"  ... and {result.total_errors - 10:,} more")
            if result.landed and not dry_run:
                # The rows that passed are in. Say so, rather than let the
                # nonzero exit read as "nothing happened".
                console.print(
                    f"[yellow]The other {result.total_rows:,} row(s) were imported, "
                    "and the file is archived for the close package.[/yellow]"
                )
            # Scripted pipelines need a nonzero exit to detect a bad import.
            raise typer.Exit(1)

    finally:
        if db:
            db.close()


@app.command()
def generate(
    period: Annotated[str, typer.Option("--period", "-p", help="Billing period (YYYY-MM)")],
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Generate files but don't send emails"),
    ] = False,
    send: Annotated[
        bool,
        typer.Option("--send", help="Send emails after generating"),
    ] = False,
    config_path: ConfigOption = None,
) -> None:
    """Generate statements for a billing period."""
    from .processing.aggregator import generate_statements

    config = get_config(config_path)
    db = get_db(config)

    try:
        result = generate_statements(
            period=period,
            config=config,
            db=db,
            dry_run=dry_run,
            send_emails=send and not dry_run,
        )

        table = Table(title=f"Statement Generation - {period}")
        table.add_column("Metric", style="cyan")
        table.add_column("Value", style="green")

        table.add_row("Period", period)
        table.add_row("PIs", str(result.pi_count))
        table.add_row("Projects", str(result.project_count))
        table.add_row("Total Cost", fmt_currency(result.total_cost, config))
        table.add_row("Statements Generated", str(result.statements_generated))
        if send and not dry_run:
            table.add_row("Emails Sent", str(result.emails_sent))

        console.print(table)

        if result.excluded_cost > 0:
            console.print(
                f"\n[yellow]Note: {fmt_currency(result.excluded_cost, config)} excluded "
                f"({result.excluded_charges} charges flagged for review)[/yellow]"
            )

    finally:
        db.close()


@app.command("export-journal")
def export_journal(
    period: Annotated[str, typer.Option("--period", "-p", help="Billing period (YYYY-MM)")],
    format: Annotated[
        str,
        typer.Option(
            "--format", "-f",
            help="Export format (only 'default'; the balanced GL is in export-package)",
        ),
    ] = "default",
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Output file path"),
    ] = None,
    config_path: ConfigOption = None,
) -> None:
    """Export accounting journal for a billing period."""
    from .output.journal import export_journal_csv

    config = get_config(config_path)
    db = get_db(config)

    try:
        output_path = export_journal_csv(
            period=period,
            config=config,
            db=db,
            format_name=format,
            output_path=output,
        )
        console.print(f"[green]Journal exported to: {output_path}[/green]")
    except ValueError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1) from e
    finally:
        db.close()


@app.command("export-package")
def export_package(
    period: Annotated[str, typer.Option("--period", "-p", help="Billing period (YYYY-MM)")],
    format: Annotated[
        str, typer.Option("--format", "-f", help="Wrapper: zip or pdf (portfolio)")
    ] = "zip",
    output_dir: Annotated[
        Path | None,
        typer.Option("--output-dir", "-o", help="Directory to write the package into"),
    ] = None,
    config_path: ConfigOption = None,
) -> None:
    """Export the forensic monthly close package (zip or pdf portfolio).

    Same canonical data produces the same bytes and the same sha256 — the first
    6 chars of which are embedded in the filename for content-addressing.
    """
    from . import audit
    from .output.close_package import build_close_package

    if format not in ("zip", "pdf"):
        console.print(f"[red]Unknown format {format!r} (expected 'zip' or 'pdf')[/red]")
        raise typer.Exit(1)

    config = get_config(config_path)
    db = get_db(config)

    try:
        filename, package_bytes, sha256_hex = build_close_package(
            period, config, db, fmt=format  # type: ignore[arg-type]
        )
    except ValueError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1) from e
    finally:
        db.close()

    dest_dir = output_dir or Path.cwd()
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / filename
    dest.write_bytes(package_bytes)

    audit.log_close_package(
        period=period, filename=filename, sha256=sha256_hex, user=_cli_user()
    )

    table = Table(title=f"Close Package - {period}")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", style="green")
    table.add_row("Format", format)
    table.add_row("File", str(dest))
    table.add_row("Size", f"{len(package_bytes):,} bytes")
    table.add_row("sha256", sha256_hex)
    console.print(table)


@app.command()
def show(
    pi_email: Annotated[str, typer.Argument(help="PI email address")],
    period: Annotated[str, typer.Option("--period", "-p", help="Billing period (YYYY-MM)")],
    config_path: ConfigOption = None,
) -> None:
    """Show summary for a specific PI."""
    config = get_config(config_path)
    db = get_db(config)

    try:
        billing_period = db.get_period(period)
        if not billing_period:
            console.print(f"[red]Period {period} not found[/red]")
            raise typer.Exit(1)

        charges = db.get_charges_for_period(billing_period.id, include_flagged=True)
        pi_charges = [c for c in charges if c.pi_email == pi_email]

        if not pi_charges:
            console.print(f"[yellow]No charges found for {pi_email} in {period}[/yellow]")
            raise typer.Exit(0)

        # Group by project
        projects: dict[str, list[Charge]] = {}
        for charge in pi_charges:
            proj = charge.project_id or "(no project)"
            if proj not in projects:
                projects[proj] = []
            projects[proj].append(charge)

        table = Table(title=f"Charges for {pi_email} - {period}")
        table.add_column("Project", style="cyan")
        table.add_column("Charges", style="white")
        table.add_column("Cost", style="green", justify="right")
        table.add_column("Status", style="yellow")

        total = 0.0
        for proj, proj_charges in sorted(projects.items()):
            proj_cost = sum(c.billed_cost for c in proj_charges)
            total += proj_cost
            flagged = sum(1 for c in proj_charges if c.needs_review)
            status = f"{flagged} flagged" if flagged else "OK"
            table.add_row(proj, str(len(proj_charges)), fmt_currency(proj_cost, config), status)

        table.add_row("", "", "", "", end_section=True)
        table.add_row("[bold]Total[/bold]", "", f"[bold]{fmt_currency(total, config)}[/bold]", "")

        console.print(table)

    finally:
        db.close()


# Periods subcommands


@periods_app.command("list")
def periods_list(config_path: ConfigOption = None) -> None:
    """List all billing periods."""
    config = get_config(config_path)
    db = get_db(config)

    try:
        periods = db.list_periods()

        if not periods:
            console.print("[yellow]No billing periods found[/yellow]")
            raise typer.Exit(0)

        table = Table(title="Billing Periods")
        table.add_column("Period", style="cyan")
        table.add_column("Status", style="white")
        table.add_column("Opened", style="white")
        table.add_column("Closed", style="white")
        table.add_column("Notes", style="white")

        for period in periods:
            status_style = {
                "open": "green",
                "closed": "yellow",
                "finalized": "blue",
            }.get(period.status, "white")

            table.add_row(
                period.period,
                f"[{status_style}]{period.status}[/{status_style}]",
                period.opened_at[:10] if period.opened_at else "",
                period.closed_at[:10] if period.closed_at else "",
                period.notes or "",
            )

        console.print(table)

    finally:
        db.close()


@periods_app.command("open")
def periods_open(
    period: Annotated[str, typer.Argument(help="Period to open (YYYY-MM)")],
    config_path: ConfigOption = None,
) -> None:
    """Open a new billing period."""
    config = get_config(config_path)
    db = get_db(config)

    try:
        billing_period = db.get_or_create_period(period)
        if billing_period.status == "open":
            console.print(f"[green]Period {period} is open (id={billing_period.id})[/green]")
        else:
            # get_or_create_period never changes an existing period's status, so
            # claiming "now open" on a closed/finalized month was a false success
            # a cron script would trust.  The CLI has no reopen — say so.
            console.print(
                f"[yellow]Period {period} already exists and is "
                f"{billing_period.status} (id={billing_period.id}). Reopen it in "
                f"the web UI (Periods → {period} → Reopen) — the CLI "
                f"has no reopen command.[/yellow]"
            )
    finally:
        db.close()


@periods_app.command("close")
def periods_close(
    period: Annotated[str, typer.Argument(help="Period to close (YYYY-MM)")],
    notes: Annotated[str | None, typer.Option("--notes", "-n", help="Notes")] = None,
    config_path: ConfigOption = None,
) -> None:
    """Close a billing period (no more imports allowed)."""
    config = get_config(config_path)
    db = get_db(config)

    try:
        result = db.update_period_status(
            period, "closed", notes, performed_by=_cli_user()
        )
        if result:
            console.print(f"[green]Period {period} is now closed[/green]")
        else:
            console.print(f"[red]Period {period} not found[/red]")
            raise typer.Exit(1)
    except ValueError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1) from e
    finally:
        db.close()


@periods_app.command("finalize")
def periods_finalize(
    period: Annotated[str, typer.Argument(help="Period to finalize (YYYY-MM)")],
    notes: Annotated[str | None, typer.Option("--notes", "-n", help="Notes")] = None,
    config_path: ConfigOption = None,
) -> None:
    """Finalize a billing period (sent to accounting)."""
    config = get_config(config_path)
    db = get_db(config)

    try:
        result = db.update_period_status(
            period, "finalized", notes, performed_by=_cli_user()
        )
        if result:
            console.print(f"[green]Period {period} is now finalized[/green]")
        else:
            console.print(f"[red]Period {period} not found[/red]")
            raise typer.Exit(1)
    except ValueError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1) from e
    finally:
        db.close()


# Sources subcommands


@sources_app.command("list")
def sources_list(config_path: ConfigOption = None) -> None:
    """List all data sources."""
    config = get_config(config_path)
    db = get_db(config)

    try:
        sources = db.list_sources()

        if not sources:
            console.print("[yellow]No sources found[/yellow]")
            raise typer.Exit(0)

        table = Table(title="Data Sources")
        table.add_column("Name", style="cyan")
        table.add_column("Display Name", style="white")
        table.add_column("Type", style="white")
        table.add_column("Enabled", style="white")
        table.add_column("Last Sync", style="white")
        table.add_column("Status", style="white")

        for source in sources:
            enabled = "[green]Yes[/green]" if source.enabled else "[red]No[/red]"
            status_style = {
                "success": "green",
                "error": "red",
            }.get(source.last_sync_status or "", "white")

            table.add_row(
                source.name,
                source.display_name or "",
                source.source_type,
                enabled,
                source.last_sync_at[:16] if source.last_sync_at else "Never",
                f"[{status_style}]{source.last_sync_status or 'N/A'}[/{status_style}]",
            )

        console.print(table)

    finally:
        db.close()


@sources_app.command("add")
def sources_add(
    name: Annotated[str, typer.Argument(help="Source name (e.g., aws, azure)")],
    display_name: Annotated[
        str | None,
        typer.Option("--display-name", "-d", help="Display name"),
    ] = None,
    source_type: Annotated[
        str,
        typer.Option("--type", "-t", help="Source type (file or api)"),
    ] = "file",
    config_path: ConfigOption = None,
) -> None:
    """Add a new data source."""
    config = get_config(config_path)
    db = get_db(config)

    try:
        source = db.get_or_create_source(name, source_type, display_name)
        console.print(f"[green]Source '{source.name}' created (id={source.id})[/green]")
    finally:
        db.close()


@sources_app.command("sync-status")
def sources_sync_status(config_path: ConfigOption = None) -> None:
    """Show sync status for all sources."""
    # Same as list but focused on sync info
    sources_list(config_path)


# Review subcommands


@review_app.command("list")
def review_list(
    period: Annotated[
        str | None,
        typer.Option("--period", "-p", help="Filter by billing period (YYYY-MM)"),
    ] = None,
    config_path: ConfigOption = None,
) -> None:
    """List charges flagged for review."""
    config = get_config(config_path)
    db = get_db(config)

    try:
        billing_period_id = None
        if period:
            bp = db.get_period(period)
            if not bp:
                console.print(f"[red]Period {period} not found[/red]")
                raise typer.Exit(1)
            billing_period_id = bp.id

        charges = db.get_flagged_charges(billing_period_id)

        if not charges:
            console.print("[green]No charges flagged for review[/green]")
            raise typer.Exit(0)

        table = Table(title="Charges Flagged for Review")
        table.add_column("ID", style="cyan")
        table.add_column("PI", style="white")
        table.add_column("Resource", style="white")
        table.add_column("Cost", style="green", justify="right")
        table.add_column("Reason", style="yellow")

        for charge in charges:
            table.add_row(
                str(charge.id),
                charge.pi_email,
                charge.resource_name or charge.resource_id or "N/A",
                fmt_currency(charge.billed_cost, config),
                charge.review_reason or "Unknown",
            )

        console.print(table)
        console.print(f"\nTotal: {len(charges)} charges, {fmt_currency(sum(c.billed_cost for c in charges), config)}")

    finally:
        db.close()


@review_app.command("approve")
def review_approve(
    period: Annotated[
        str | None,
        typer.Option("--period", "-p", help="Approve all in billing period"),
    ] = None,
    charge_id: Annotated[
        int | None,
        typer.Option("--id", help="Approve specific charge ID"),
    ] = None,
    config_path: ConfigOption = None,
) -> None:
    """Approve flagged charges."""
    if not period and not charge_id:
        console.print("[red]Must specify --period or --id[/red]")
        raise typer.Exit(1)

    config = get_config(config_path)
    db = get_db(config)

    try:
        if charge_id:
            charge = db.get_charge_by_id(charge_id)
            if db.approve_charge(charge_id, performed_by=_cli_user()):
                if charge:
                    db.log_review_action(
                        billing_period_id=charge.billing_period_id,
                        charge_id=charge_id,
                        action="approved",
                        pi_email=charge.pi_email,
                        amount=charge.billed_cost,
                        resource_id=charge.resource_id,
                        service_name=charge.service_name,
                        performed_by=_cli_user(),
                    )
                console.print(f"[green]Charge {charge_id} approved[/green]")
            else:
                console.print(f"[red]Charge {charge_id} not found or not flagged[/red]")
                raise typer.Exit(1)
        elif period:
            bp = db.get_period(period)
            if not bp:
                console.print(f"[red]Period {period} not found[/red]")
                raise typer.Exit(1)
            # approve_all_charges now writes the per-charge review_logs itself
            # (same transaction), so both interfaces produce an honest audit.
            count = db.approve_all_charges(bp.id, performed_by=_cli_user())
            console.print(f"[green]{count} charges approved for {period}[/green]")
    except PeriodLockedError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1) from e
    finally:
        db.close()


@review_app.command("reject")
def review_reject(
    charge_id: Annotated[int, typer.Option("--id", help="Charge ID to reject")],
    config_path: ConfigOption = None,
) -> None:
    """Reject (remove) a flagged charge."""
    config = get_config(config_path)
    db = get_db(config)

    try:
        charge = db.get_charge_by_id(charge_id)
        if db.reject_charge(charge_id, performed_by=_cli_user()):
            if charge:
                db.log_review_action(
                    billing_period_id=charge.billing_period_id,
                    charge_id=charge_id,
                    action="rejected",
                    pi_email=charge.pi_email,
                    amount=charge.billed_cost,
                    resource_id=charge.resource_id,
                    service_name=charge.service_name,
                    performed_by=_cli_user(),
                )
            console.print(f"[green]Charge {charge_id} removed[/green]")
        else:
            console.print(f"[red]Charge {charge_id} not found or not flagged[/red]")
            raise typer.Exit(1)
    except PeriodLockedError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1) from e
    finally:
        db.close()


# Web server command


@app.command()
def serve(
    host: Annotated[
        str | None,
        typer.Option("--host", "-h", help="Host to bind to"),
    ] = None,
    port: Annotated[
        int | None,
        typer.Option("--port", "-p", help="Port to bind to"),
    ] = None,
    reload: Annotated[
        bool,
        typer.Option("--reload", help="Enable auto-reload for development"),
    ] = False,
    config_path: ConfigOption = None,
) -> None:
    """Start the web server."""
    import os

    import uvicorn

    from .web import create_app

    config = get_config(config_path)

    # Use config values if not overridden by CLI
    server_host = host or config.web.host or "127.0.0.1"
    server_port = port or config.web.port or 8000

    console.print("[cyan]Starting OpenChargeback web server...[/cyan]")
    console.print(f"  Host: {server_host}")
    console.print(f"  Port: {server_port}")
    console.print(f"  Config: {config_path or 'config.yaml'}")

    if not config.web.users:
        console.print(
            "\n[yellow]Warning: No users configured. "
            "Add users to config.yaml under web.users to enable login.[/yellow]"
        )

    console.print(f"\n[green]Open http://{server_host}:{server_port} in your browser[/green]\n")

    if reload:
        # Reload mode requires import string; pass config via env var
        if config_path:
            os.environ["FOCUS_BILLING_CONFIG"] = str(config_path)
        uvicorn.run(
            "openchargeback.web:create_app",
            factory=True,
            host=server_host,
            port=server_port,
            reload=reload,
        )
    else:
        # Non-reload mode can use app instance directly
        app_instance = create_app(config_path)
        uvicorn.run(
            app_instance,
            host=server_host,
            port=server_port,
        )


if __name__ == "__main__":
    app()
