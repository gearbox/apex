"""Tool completion events preserve result counts while excluding seeded user text."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from uuid import uuid4

from litestar_mcp.mcp.executor import MCPToolErrorResult
from structlog.testing import capture_logs

from src.api.dependencies.mcp import get_studio_catalog_service
from src.api.mcp.hooks import log_tool_call
from src.api.mcp.principal import PRINCIPAL_STATE_KEY, McpPrincipal
from src.api.schemas.studio import ArtistCreate, MemoryCreate
from src.studio.services.memory import MemoryService
from tests.studio_support import make_lyrics, make_plan

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from tests.studio_world import StudioWorld


async def test_tool_logs_metadata_and_counts_without_catalog_text(
    studio: StudioWorld, db_session: AsyncSession
) -> None:
    world = studio
    sentinel = f"MCPLOG_{uuid4().hex}"
    artist = await world.artists.create(
        world.user_id, world.product_id, ArtistCreate(name=f"{sentinel} artist")
    )
    await world.enable(artist_id=artist.id)
    track_id = await world.new_track(f"{sentinel} track")
    plan_document = make_plan()
    plan, _ = await world.plan(track_id, plan_document)
    await world.lyrics(
        track_id,
        make_lyrics((plan_document.sections[0].id, [f"{sentinel} lyric line"])),
        plan.version.id,
    )
    await MemoryService(db_session).create(
        artist.id,
        world.user_id,
        world.product_id,
        MemoryCreate(title="Private memory", body=f"{sentinel} memory body"),
    )
    await db_session.commit()

    principal = McpPrincipal(
        user_id=world.user_id,
        product_id=world.product_id,
        client_id="test-client",
        grant_id=uuid4(),
        scopes=("studio:read",),
    )
    service = await get_studio_catalog_service(db_session)
    result = await service.search_studio(principal, sentinel)
    request = SimpleNamespace(state={PRINCIPAL_STATE_KEY: principal})
    refusal = MCPToolErrorResult(
        {"error": "not_found", "message": "Not found", "status_code": 404},
        status_code=404,
    )
    with capture_logs() as logs:
        await log_tool_call(
            "search_studio",
            {"query": sentinel},
            request,  # type: ignore[arg-type]
            result=result,
            exception=None,
            duration=0.02,
        )
        await log_tool_call(
            "get_track",
            {"track_id": str(track_id)},
            request,  # type: ignore[arg-type]
            result=None,
            exception=refusal,
            duration=0.01,
        )

    events = [event for event in logs if event["event"] == "mcp.tool.completed"]
    assert len(events) == 2
    assert events[0]["tool"] == "search_studio"
    assert events[0]["outcome"] == "ok"
    assert events[0]["result_count"] == len(result.hits)
    assert events[1]["tool"] == "get_track"
    assert events[1]["outcome"] == "error"
    assert events[1]["error"] == "not_found"
    assert all(
        str(value) not in repr(logs)
        for value in (sentinel, f"{sentinel} memory body", f"{sentinel} lyric line", str(track_id))
    )
