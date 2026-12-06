"""Stream logging ownership across the actual dispatcher, processor and consumer."""

import asyncio
import contextlib
import logging

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from codex_platform.streams import StreamConsumer, StreamDispatcher, StreamProcessor

pytestmark = pytest.mark.unit


class FakeRedis:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    async def xack(self, *args):
        self.calls.append(args)
        if self.fail:
            raise RedisConnectionError("private redis details")
        return 1


class Scheduler:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    async def schedule_retry(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("private retry details")


def setup_processor(dispatcher=None, redis=None):
    redis = redis or FakeRedis()
    consumer = StreamConsumer(redis, "stream", "group", "consumer")
    processor = StreamProcessor(consumer, "stream", "group", "consumer")
    if dispatcher:
        processor.set_callback(dispatcher.process)
    return processor, redis


def errors(caplog):
    return [record for record in caplog.records if record.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_ack_success_single_debug(caplog):
    caplog.set_level(logging.DEBUG)
    processor, redis = setup_processor()
    await processor._process_one("1-0", {"type": "event"})
    assert redis.calls == [("stream", "group", "1-0")]
    assert len([r for r in caplog.records if r.getMessage() == "StreamMessageAcknowledged"]) == 1


@pytest.mark.asyncio
async def test_custom_storage_and_direct_consumer_each_trace_ack(caplog):
    caplog.set_level(logging.DEBUG)

    class Storage:
        async def ack_event(self, stream, group, message_id):
            pass

    processor = StreamProcessor(Storage(), "stream", "group", "consumer")
    await processor._process_one("custom", {"type": "event"})
    assert len([r for r in caplog.records if r.getMessage() == "StreamMessageAcknowledged"]) == 1
    caplog.clear()
    consumer = StreamConsumer(FakeRedis(), "stream", "group", "consumer")
    await consumer.ack("direct")
    assert len([r for r in caplog.records if r.getMessage() == "StreamMessageAcknowledged"]) == 1


@pytest.mark.asyncio
async def test_callback_ack_other_message_retains_independent_trace(caplog):
    caplog.set_level(logging.DEBUG)
    processor, redis = setup_processor()
    consumer = processor.storage

    async def callback(data):
        await consumer.ack("other")

    processor.set_callback(callback)
    await processor._process_one("primary", {"type": "event"})
    ack_records = [r for r in caplog.records if r.getMessage() == "StreamMessageAcknowledged"]
    assert len(redis.calls) == 2
    assert len(ack_records) == 2
    assert {r.message_id for r in ack_records} == {"other", "primary"}
    assert all(r.stream == "stream" and r.group == "group" for r in ack_records)


@pytest.mark.asyncio
async def test_callback_ack_same_message_is_an_independent_operation(caplog):
    caplog.set_level(logging.DEBUG)
    processor, redis = setup_processor()

    async def callback(data):
        await processor.storage.ack("primary")

    processor.set_callback(callback)
    await processor._process_one("primary", {"type": "event"})
    assert len(redis.calls) == 2
    assert len([r for r in caplog.records if r.getMessage() == "StreamMessageAcknowledged"]) == 2


@pytest.mark.asyncio
async def test_ack_failure_has_one_error(caplog):
    caplog.set_level(logging.DEBUG)
    processor, redis = setup_processor(redis=FakeRedis(fail=True))
    await processor._process_one("1-0", {"type": "event", "correlation_id": "corr"})
    assert len(redis.calls) == 1
    assert len(errors(caplog)) == 1
    assert not any(r.getMessage() == "StreamMessageAcknowledged" for r in caplog.records)
    record = errors(caplog)[0]
    assert (record.stream, record.group, record.message_id, record.event_type, record.correlation_id) == (
        "stream",
        "group",
        "1-0",
        "event",
        "corr",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduler_state, expected_errors, expected_ack", [(None, 1, 0), (False, 1, 1), (True, 2, 0)])
async def test_handler_failure_retry_boundaries(caplog, scheduler_state, expected_errors, expected_ack):
    scheduler = None if scheduler_state is None else Scheduler(fail=scheduler_state)
    dispatcher = StreamDispatcher(retry_scheduler=scheduler)

    @dispatcher.on("event")
    async def handler(payload):
        raise ValueError("private handler details")

    processor, redis = setup_processor(dispatcher)
    await processor._process_one("1-0", {"type": "event", "correlation_id": "corr", "secret": "hidden"})
    records = errors(caplog)
    assert len(records) == expected_errors
    assert len(redis.calls) == expected_ack
    record = records[0]
    assert (record.stream, record.group, record.message_id, record.event_type, record.correlation_id) == (
        "stream",
        "group",
        "1-0",
        "event",
        "corr",
    )
    assert record.exc_info[0] is ValueError
    assert "private handler details" not in record.getMessage()
    if scheduler:
        assert scheduler.calls[0]["delay"] == 60
    if scheduler_state:
        assert records[1].exc_info[0] is RuntimeError


@pytest.mark.asyncio
async def test_direct_and_filter_failure(caplog):
    dispatcher = StreamDispatcher()

    def bad_filter(payload):
        raise ValueError("filter")

    @dispatcher.on("event", filter_func=bad_filter)
    async def handler(payload):
        pytest.fail("filter should have failed")

    with pytest.raises(ValueError, match="filter"):
        await dispatcher.process({"type": "event"})
    assert len(errors(caplog)) == 1
    caplog.clear()
    processor, redis = setup_processor(dispatcher)
    await processor._process_one("2-0", {"type": "event"})
    assert not redis.calls
    assert len(errors(caplog)) == 1


@pytest.mark.asyncio
async def test_callback_and_ack_failure_after_retry(caplog):
    dispatcher = StreamDispatcher(retry_scheduler=Scheduler())

    @dispatcher.on("event")
    async def handler(payload):
        raise ValueError("handler")

    processor, redis = setup_processor(dispatcher, FakeRedis(fail=True))
    await processor._process_one("3-0", {"type": "event"})
    assert len(redis.calls) == 1
    assert len(errors(caplog)) == 2
    caplog.clear()

    async def callback(payload):
        raise LookupError("callback")

    processor.set_callback(callback)
    await processor._process_one("4-0", {"type": "event"})
    assert len(errors(caplog)) == 1
    assert errors(caplog)[0].message_id == "4-0"


@pytest.mark.asyncio
async def test_retry_success_then_ack_raises_same_exception_instance(caplog):
    from codex_platform.streams._logging import current_diagnostic_context

    original = RuntimeError("reused")
    scheduler = Scheduler()
    dispatcher = StreamDispatcher(retry_scheduler=scheduler)

    @dispatcher.on("event")
    async def handler(payload):
        raise original

    class SameExceptionRedis(FakeRedis):
        async def xack(self, *args):
            self.calls.append(args)
            raise original

    processor, redis = setup_processor(dispatcher, SameExceptionRedis())
    await processor._process_one("5-0", {"type": "event"})
    assert len(scheduler.calls) == 1
    assert len(redis.calls) == 1
    assert [record.getMessage() for record in errors(caplog)] == ["StreamHandlerFailed", "StreamProcessingFailed"]
    assert current_diagnostic_context.get() is None


@pytest.mark.asyncio
async def test_callback_raises_same_exception_after_successful_schedule(caplog):
    original = ValueError("reused")
    dispatcher = StreamDispatcher(retry_scheduler=Scheduler())

    @dispatcher.on("event")
    async def handler(payload):
        raise original

    processor, redis = setup_processor()

    async def callback(data):
        await dispatcher.process(data)
        raise original

    processor.set_callback(callback)
    await processor._process_one("5-0", {"type": "event"})
    assert not redis.calls
    assert [r.getMessage() for r in errors(caplog)] == ["StreamHandlerFailed", "StreamProcessingFailed"]


@pytest.mark.asyncio
async def test_parallel_nested_context_is_restored(caplog):
    from codex_platform.streams._logging import current_diagnostic_context

    dispatcher = StreamDispatcher()
    processor, _ = setup_processor(dispatcher)
    entered = asyncio.Event()
    resume = asyncio.Event()
    contexts = []

    @dispatcher.on("event")
    async def handler(payload):
        contexts.append(current_diagnostic_context.get())
        if payload["which"] == "outer":
            await processor._process_one("nested", {"type": "event", "which": "nested"})
            entered.set()
            await resume.wait()
        raise ValueError(payload["which"])

    outer = asyncio.create_task(processor._process_one("outer", {"type": "event", "which": "outer"}))
    await entered.wait()
    await processor._process_one("parallel", {"type": "event", "which": "parallel"})
    resume.set()
    await outer
    assert {r.message_id for r in errors(caplog)} == {"nested", "outer", "parallel"}
    assert len(errors(caplog)) == 3
    assert current_diagnostic_context.get() is None
    assert all(context.recorded_exception is None for context in contexts)


@pytest.mark.asyncio
async def test_child_task_cannot_reuse_completed_parent_context(caplog):
    from codex_platform.streams._logging import current_diagnostic_context

    dispatcher = StreamDispatcher()
    processor, _ = setup_processor(dispatcher)
    release = asyncio.Event()
    children = []
    contexts = []

    @dispatcher.on("outer")
    async def outer(payload):
        contexts.append(current_diagnostic_context.get())

        async def child():
            await release.wait()
            with pytest.raises(ValueError):
                await dispatcher.process({"type": "inner", "correlation_id": "other"})

        children.append(asyncio.create_task(child()))

    @dispatcher.on("inner")
    async def inner(payload):
        raise ValueError("inner")

    await processor._process_one("parent", {"type": "outer", "correlation_id": "parent-corr"})
    release.set()
    await children[0]
    record = errors(caplog)[0]
    assert record.event_type == "inner" and record.correlation_id == "other"
    assert not hasattr(record, "message_id")
    assert contexts[0].recorded_exception is None and not contexts[0].active


@pytest.mark.asyncio
async def test_active_child_and_nested_different_payload_do_not_claim_parent(caplog):
    dispatcher = StreamDispatcher()
    processor, _ = setup_processor(dispatcher)

    @dispatcher.on("outer")
    async def outer(payload):
        async def child():
            with pytest.raises(ValueError):
                await dispatcher.process({"type": "outer", "correlation_id": "same", "child": True})

        if payload.get("child"):
            raise ValueError("child")
        await asyncio.create_task(child())
        with pytest.raises(ValueError):
            await dispatcher.process({"type": "inner", "correlation_id": "inner-corr"})

    @dispatcher.on("inner")
    async def inner(payload):
        raise ValueError("inner")

    await processor._process_one("parent", {"type": "outer", "correlation_id": "same"})
    assert len(errors(caplog)) == 2
    assert [(r.event_type, r.correlation_id) for r in errors(caplog)] == [("outer", "same"), ("inner", "inner-corr")]
    assert all(not hasattr(record, "message_id") for record in errors(caplog))


@pytest.mark.asyncio
async def test_nested_direct_dispatch_same_fields_different_payload_has_no_parent_context(caplog):
    dispatcher = StreamDispatcher()
    processor, _ = setup_processor(dispatcher)

    @dispatcher.on("event")
    async def handler(payload):
        if payload.get("nested"):
            raise ValueError("nested")
        with pytest.raises(ValueError):
            await dispatcher.process({"type": "event", "correlation_id": "same", "nested": True})

    await processor._process_one("parent", {"type": "event", "correlation_id": "same"})
    assert len(errors(caplog)) == 1
    assert not hasattr(errors(caplog)[0], "message_id")


@pytest.mark.asyncio
async def test_failed_schedule_reraises_original_for_direct_call(caplog):
    dispatcher = StreamDispatcher(retry_scheduler=Scheduler(fail=True))
    original = ValueError("original")

    @dispatcher.on("event")
    async def handler(payload):
        raise original

    with pytest.raises(ValueError) as caught:
        await dispatcher.process({"type": "event"})
    assert caught.value is original
    assert len(errors(caplog)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("separate_operation", [False, True])
async def test_caught_dispatch_failure_then_reused_exception_is_independent(caplog, separate_operation):
    original = ValueError("reused after caught dispatch")
    dispatcher = StreamDispatcher()

    @dispatcher.on("event")
    async def handler(payload):
        raise original

    async def independent_operation():
        raise original

    async def callback(data):
        with contextlib.suppress(ValueError):
            await dispatcher.process(data)
        if separate_operation:
            await independent_operation()
        raise original

    processor, redis = setup_processor()
    processor.set_callback(callback)
    await processor._process_one("reuse", {"type": "event"})
    assert not redis.calls
    assert [r.getMessage() for r in errors(caplog)] == ["StreamHandlerFailed", "StreamProcessingFailed"]


@pytest.mark.asyncio
async def test_suspended_wrapper_bare_reraise_keeps_one_primary_error(caplog):
    dispatcher = StreamDispatcher()

    @dispatcher.on("event")
    async def handler(payload):
        await asyncio.sleep(0)
        raise ValueError("handler")

    async def wrapper(data):
        await asyncio.sleep(0)
        try:
            await dispatcher.process(data)
        except ValueError:
            await asyncio.sleep(0)
            raise

    processor, redis = setup_processor()
    processor.set_callback(wrapper)
    await processor._process_one("wrapper", {"type": "event"})
    assert not redis.calls
    assert [r.getMessage() for r in errors(caplog)] == ["StreamHandlerFailed"]


@pytest.mark.asyncio
async def test_custom_exception_traceback_descriptor_does_not_replace_failure(caplog):
    class CustomError(Exception):
        @property
        def __traceback__(self):
            raise RuntimeError("descriptor must not be accessed")

    original = CustomError("handler")
    dispatcher = StreamDispatcher()

    @dispatcher.on("event")
    async def handler(payload):
        raise original

    processor, redis = setup_processor(dispatcher)
    await processor._process_one("custom-error", {"type": "event"})
    assert not redis.calls
    assert [r.getMessage() for r in errors(caplog)] == ["StreamHandlerFailed"]
    assert errors(caplog)[0].exc_info[1] is original
    with pytest.raises(CustomError) as raised:
        await dispatcher.process({"type": "event"})
    assert raised.value is original
