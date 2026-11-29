"""The public demo's banner and sample files (config: ``demo``).

Nothing here resets anything.  The deployment wipes the instance on a wall-
clock schedule (deploy/demo/entrypoint.sh); this module only tells visitors
when that happens, using the same arithmetic, and hands them FOCUS files to
import.
"""

from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from starlette.responses import FileResponse

from openchargeback.config import DemoConfig

router = APIRouter(prefix="/demo", tags=["demo"])


def minutes_until_reset(reset_minutes: int, now: datetime | None = None) -> int:
    """Whole minutes until the next reset, counted from midnight UTC.

    With the default 60 that's the top of every hour.  Rounds up, so the
    banner says "1 minute" in the last minute rather than "0".
    """
    now = now or datetime.now(timezone.utc)
    elapsed = now.hour * 3600 + now.minute * 60 + now.second
    period = reset_minutes * 60
    remaining = period - (elapsed % period)
    return max(1, -(-remaining // 60))


def list_samples(demo: DemoConfig) -> list[str]:
    """The sample files on offer: *.csv directly inside samples_dir, sorted."""
    if not demo.enabled or demo.samples_dir is None or not demo.samples_dir.is_dir():
        return []
    return sorted(
        p.name for p in demo.samples_dir.iterdir()
        if p.suffix == ".csv" and p.is_file()
    )


@router.get("/samples/{name}")
async def sample_file(name: str, request: Request) -> FileResponse:
    """Download one sample.  Public: these files are in the repo anyway.

    Served only if the name is in the listing, so a crafted name can't reach
    anything outside samples_dir.
    """
    demo: DemoConfig = request.app.state.config.demo
    if name not in list_samples(demo):
        raise HTTPException(status_code=404)
    assert demo.samples_dir is not None
    path: Path = demo.samples_dir / name
    return FileResponse(path, media_type="text/csv", filename=name)
