"""Per-delivery diagnostics shared by the stream processor and dispatcher."""

import asyncio
import sys
from contextvars import ContextVar
from dataclasses import dataclass
from types import TracebackType
from typing import Any


@dataclass
class DiagnosticContext:
    stream: str
    group: str
    message_id: str
    event_type: str | None
    correlation_id: str | None
    owner_task_id: int | None
    payload_id: int | None
    processor_frame_id: int | None
    phase: str = "callback"
    active: bool = True
    recorded_exception: BaseException | None = None
    recorded_traceback: TracebackType | None = None
    propagation_frames: tuple[int, ...] = ()

    def record_failure(self, error: BaseException) -> None:
        """Remember only the active propagation route back to the processor."""
        self.recorded_exception = error
        self.recorded_traceback = sys.exc_info()[2]
        frames = []
        frame = sys._getframe(1).f_back
        while frame is not None:
            frames.append(id(frame))
            if id(frame) == self.processor_frame_id:
                break
            frame = frame.f_back
        self.propagation_frames = tuple(reversed(frames))

    def is_recorded_failure(self, error: BaseException) -> bool:
        if self.recorded_exception is not error or self.recorded_traceback is None:
            return False
        frames = []
        traceback = sys.exc_info()[2]
        while traceback is not None and traceback is not self.recorded_traceback:
            frames.append(id(traceback.tb_frame))
            traceback = traceback.tb_next
        return traceback is self.recorded_traceback and tuple(frames) == self.propagation_frames

    def clear_failure(self) -> None:
        self.recorded_exception = None
        self.recorded_traceback = None
        self.propagation_frames = ()

    def extras(self) -> dict[str, Any]:
        return {
            "stream": self.stream,
            "group": self.group,
            "message_id": self.message_id,
            "event_type": self.event_type,
            "correlation_id": self.correlation_id,
        }


current_diagnostic_context: ContextVar[DiagnosticContext | None] = ContextVar("stream_diagnostic_context", default=None)


def owned_context() -> DiagnosticContext | None:
    context = current_diagnostic_context.get()
    task = asyncio.current_task()
    if context is None or not context.active or task is None or context.owner_task_id != id(task):
        return None
    return context


def identifier(value: Any) -> str | None:
    """Accept only string identifiers, never arbitrary object representations."""
    return value if isinstance(value, str) else None
