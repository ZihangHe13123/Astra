"""The HTTP adapter shared by the agent API and the webhook-only listener."""

import asyncio
import re
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from agent.runtime.jobs.store import JobStore
from agent.runtime.jobs.webhooks import MAX_BODY_BYTES, WebhookError

WEBHOOK_PATH = "/v1/jobs/{job_id}/webhook"


async def receive(request: Request, home: Path) -> JSONResponse:
    job_id = request.path_params["job_id"]
    signature = request.headers.get("x-hub-signature-256", "")
    if not re.fullmatch(r"sha256=[0-9a-f]{64}", signature):
        return JSONResponse({"error": "Invalid webhook signature."}, status_code=401)
    if not re.fullmatch(r"[0-9a-f]{32}", job_id) or not (home / "jobs" / "jobs.sqlite3").is_file():
        return JSONResponse({"error": "Unknown webhook."}, status_code=404)
    try:
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BODY_BYTES:
                raise WebhookError(413, "Webhook payload is too large.")
            data.extend(chunk)

        def enqueue() -> str:
            return JobStore(home).receive_webhook(
                job_id,
                signature,
                bytes(data),
                github_event=request.headers.get("x-github-event"),
                github_id=request.headers.get("x-github-delivery"),
            )

        status = await asyncio.to_thread(enqueue)
    except WebhookError as exc:
        return JSONResponse({"error": str(exc)}, status_code=exc.status)
    return JSONResponse({"status": status}, status_code=202 if status == "queued" else 200)


def listen(home: Path, host: str, port: int) -> None:
    import uvicorn

    if not 1 <= port <= 65535:
        raise ValueError("Choose a port from 1 to 65535.")

    async def accept(request: Request) -> JSONResponse:
        return await receive(request, home)

    uvicorn.run(Starlette(routes=[Route(WEBHOOK_PATH, accept, methods=["POST"])]), host=host, port=port)
