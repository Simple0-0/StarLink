"""Deliver into an authenticated server already owned by the enrolled client.
Never start, resume, approve, stop or change a user's interactive thread here.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import quote

import httpx
from websockets.asyncio.client import connect

from multi_agent_mcp.domain.canonical import workspace_path_compare_key
from multi_agent_mcp.domain.errors import (
    DeliveryOutcomeUnknownError,
    RuntimeDispatchYieldedError,
)
from multi_agent_mcp.domain.model.agent import RegisteredAgent
from multi_agent_mcp.domain.model.delivery import (
    DeliveryGuarantee,
    ExecutionStatus,
    NativeConnection,
    NativeExecutionTarget,
    RuntimeExecutionOutcome,
    RuntimeInputSubmission,
    RuntimeSubmitAck,
)
from multi_agent_mcp.domain.ports.driver import (
    ExecutionTransportPort,
    RuntimeEventCallbacks,
)


def _wait() -> RuntimeDispatchYieldedError:
    return RuntimeDispatchYieldedError(
        "Waiting for the authorized native input channel.", stage="external_owner"
    )


async def require_native_idle(
    transport: ExecutionTransportPort,
    agent: RegisteredAgent,
    root: str,
    external_session_id: str,
) -> None:
    """An inconclusive process probe must not turn into a blind second launch."""
    try:
        occupied = await transport.native_occupied(
            agent=agent, root=root, external_session_id=external_session_id
        )
    except Exception as exc:
        raise RuntimeDispatchYieldedError(
            "Unable to verify native ownership.", stage="external_owner"
        ) from exc
    if occupied:
        raise _wait()


BeforeInput = Callable[[], Awaitable[None]]
SendInput = Callable[[RuntimeInputSubmission, BeforeInput], Awaitable[dict[str, str]]]


def _check_directory(root: str | None, actual: object) -> None:
    if (
        not root
        or not isinstance(actual, str)
        or workspace_path_compare_key(root, is_posix=False)
        != workspace_path_compare_key(actual, is_posix=False)
    ):
        raise _wait()


_Rpc = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


@asynccontextmanager
async def _loaded_codex(
    link: NativeConnection, root: str | None
) -> AsyncIterator[tuple[_Rpc, dict[str, Any]]]:
    async with connect(
        f"ws://127.0.0.1:{link.port}",
        proxy=None,
        open_timeout=3,
        close_timeout=1,
        additional_headers={"Authorization": "Bearer " + link.secret},
        max_size=16 * 1024 * 1024,
    ) as socket:
        seq = 0

        async def rpc(method: str, params: dict[str, Any]) -> dict[str, Any]:
            nonlocal seq
            seq += 1
            await socket.send(
                json.dumps({"id": seq, "method": method, "params": params})
            )
            while True:
                frame = json.loads(await socket.recv())
                if frame.get("id") == seq and "method" not in frame:
                    return frame["result"]

        await rpc(
            "initialize", {"clientInfo": {"name": "multi_agent_mcp", "version": "1.0"}}
        )
        await socket.send(json.dumps({"method": "initialized", "params": {}}))
        sid = link.external_session_id
        cursor = None
        seen = set()
        while True:
            page = await rpc("thread/loaded/list", {"cursor": cursor, "limit": 100})
            if sid in page["data"]:
                break
            cursor = page.get("nextCursor")
            if not cursor or cursor in seen:
                raise _wait()
            seen.add(cursor)
        thread = (await rpc("thread/read", {"threadId": sid, "includeTurns": False}))[
            "thread"
        ]
        if thread["id"] != sid:
            raise _wait()
        _check_directory(root, thread["cwd"])
        yield rpc, thread["status"]


async def codex_status(target: NativeExecutionTarget) -> ExecutionStatus:
    link = target.connection
    assert link is not None
    async with _loaded_codex(link, target.workspace_root) as (_, status):
        if status["type"] == "idle":
            return ExecutionStatus.IDLE
        if status["type"] != "active":
            return ExecutionStatus.UNKNOWN
        flags = status["activeFlags"]
        if not isinstance(flags, list):
            return ExecutionStatus.UNKNOWN
        if not flags:
            return ExecutionStatus.RUNNING
        if set(flags) - {"waitingOnApproval", "waitingOnUserInput"}:
            return ExecutionStatus.UNKNOWN
        return ExecutionStatus.waiting(
            approval="waitingOnApproval" in flags,
            user_input="waitingOnUserInput" in flags,
        )


async def codex_input(
    submission: RuntimeInputSubmission, before: BeforeInput
) -> dict[str, str]:
    link = submission.native_connection
    assert link is not None
    sid = link.external_session_id
    async with _loaded_codex(link, submission.session.workspace_root) as (rpc, status):
        if status["type"] != "idle":
            raise _wait()
        await before()
        turn = (
            await rpc(
                "turn/start",
                {
                    "threadId": sid,
                    "input": [{"type": "text", "text": submission.prompt_text}],
                },
            )
        )["turn"]
        if not turn["id"] or turn["status"] not in ("inProgress", "completed"):
            raise ValueError("Unconfirmed Codex input")
        return {"turn_id": turn["id"]}


@asynccontextmanager
async def _opened_opencode(
    link: NativeConnection, root: str | None
) -> AsyncIterator[tuple[httpx.AsyncClient, str, dict[str, Any]]]:
    sid = link.external_session_id
    path = "/session/" + quote(sid, safe="")
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{link.port}",
        trust_env=False,
        auth=("opencode", link.secret),
        headers={"x-opencode-directory": quote(root or "", safe="/:\\")},
        timeout=5,
    ) as client:
        session = (await client.get(path)).raise_for_status().json()
        if session["id"] != sid:
            raise _wait()
        _check_directory(root, session["directory"])
        statuses = (await client.get("/session/status")).raise_for_status().json()
        if not isinstance(statuses, dict):
            raise _wait()
        yield client, path, statuses


async def opencode_status(target: NativeExecutionTarget) -> ExecutionStatus:
    link = target.connection
    assert link is not None
    sid = link.external_session_id
    async with _opened_opencode(link, target.workspace_root) as (client, _, statuses):

        async def pending(endpoint: str) -> bool:
            rows = (await client.get(endpoint)).raise_for_status().json()
            if not isinstance(rows, list):
                raise _wait()
            return any(item["sessionID"] == sid for item in rows)

        approval = await pending("/permission")
        question = await pending("/question")
        if approval or question:
            return ExecutionStatus.waiting(approval=approval, user_input=question)
        # Another server can read the same session and cwd with an empty activity map.
        kind = statuses.get(sid, {}).get("type")
        if kind in ("busy", "retry"):
            return ExecutionStatus.RUNNING
        return ExecutionStatus.IDLE if kind == "idle" else ExecutionStatus.UNKNOWN


async def opencode_input(
    submission: RuntimeInputSubmission, before: BeforeInput
) -> dict[str, str]:
    link = submission.native_connection
    assert link is not None
    sid = link.external_session_id
    async with _opened_opencode(link, submission.session.workspace_root) as (
        client,
        path,
        statuses,
    ):
        if sid in statuses and statuses[sid].get("type") != "idle":
            raise _wait()
        await before()
        response = await client.post(
            path + "/prompt_async",
            json={"parts": [{"type": "text", "text": submission.prompt_text}]},
        )
        if response.status_code != 204:
            raise ValueError("Unconfirmed OpenCode input")
        return {"accepted": "prompt_async"}


async def submit_connected_input(
    submission: RuntimeInputSubmission,
    callbacks: RuntimeEventCallbacks,
    send: SendInput,
) -> RuntimeSubmitAck:
    link = submission.native_connection
    if (
        not link
        or link.lease_id != submission.session.active_lease_id
        or link.external_session_id != submission.session.external_session_id
    ):
        raise _wait()
    started = None

    async def before() -> None:
        nonlocal started
        started = await callbacks.before_external_dispatch(
            session_id=submission.session.session_id,
            runtime_instance_id=submission.runtime_instance_id,
            delivery_id=submission.delivery_id,
            input_id=submission.input_id,
        )

    try:
        async with asyncio.timeout(18):
            receipt = await send(submission, before)
    except Exception as exc:
        if started is None:
            raise _wait() from exc
        raise DeliveryOutcomeUnknownError(
            "Native channel closed before confirming input."
        ) from None
    assert started is not None
    guarantee = DeliveryGuarantee.SESSION_QUEUE_ACCEPTED
    return RuntimeSubmitAck(
        runtime_instance_id=submission.runtime_instance_id,
        accepted_mid_turn=False,
        dispatch_started_at_ms=started,
        delivery_guarantee=guarantee,
        immediate_outcome=RuntimeExecutionOutcome(
            session_id=submission.session.session_id,
            runtime_instance_id=submission.runtime_instance_id,
            settled_input_ids=(submission.input_id,),
            external_session_id=link.external_session_id,
            delivery_guarantee=guarantee,
            ack_payload={"external_session_id": link.external_session_id, **receipt},
        ),
    )
