"""HTTP API for migration status."""

from __future__ import annotations

import csv
import hmac
import io
import os
from typing import Literal

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response

from .repo_status import FIELDS as REPO_STATUS_FIELDS
from .repo_status import load as load_repo_status

load_dotenv()

app = FastAPI(
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


def require_api_key(
    x_api_key: str | None = Header(default=None),
    api_key: str | None = Query(default=None),
) -> None:
    expected = os.getenv("API_KEY", "")
    provided_keys = [key for key in (x_api_key, api_key) if key]
    if not expected or not any(hmac.compare_digest(key, expected) for key in provided_keys):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


@app.get("/status")
def status() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/repo_status", dependencies=[Depends(require_api_key)], response_model=None)
def repo_status(format: Literal["json", "csv"] = Query(default="json")) -> list[dict[str, str]] | Response:
    rows = load_repo_status()
    if format == "csv":
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=REPO_STATUS_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        return Response(
            content=stream.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="repo_status.csv"'},
        )
    return rows
