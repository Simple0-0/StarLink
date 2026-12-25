"""Write one native interaction frame under the caller's exclusive process slot."""

from __future__ import annotations

import asyncio

from multi_agent_mcp.domain.canonical import canonical_json_str
from multi_agent_mcp.domain.errors import (
    DeliveryOutcomeUnknownError,
    DriverExecutionError,
)
from multi_agent_mcp.domain.model.runtime_interaction import WritePurpose, WriteResult
from multi_agent_mcp.domain.ports.driver import InteractionHandle, ProcessWriteSlot


async def write_interaction_frame(
    writer: ProcessWriteSlot,
    interaction: InteractionHandle,
    *,
    frame: dict[str, object],
    purpose: WritePurpose,
) -> None:
    # The transport performs all preconditions synchronously, then writes before
    # its first await (drain). Cancellation there cannot prove non-delivery.
    result = WriteResult.NOT_WRITTEN
    try:
        line = canonical_json_str(frame)
        timeout = 15.0 if purpose is WritePurpose.HUMAN_RESPONSE else 10.0
        await writer.write_line(line, timeout=timeout)
        result = WriteResult.WRITTEN
    except asyncio.CancelledError:
        result = WriteResult.UNKNOWN
        raise
    except DeliveryOutcomeUnknownError:
        result = WriteResult.UNKNOWN
    except DriverExecutionError:
        result = WriteResult.NOT_WRITTEN
    finally:
        await interaction.finish_write(purpose=purpose, result=result)
