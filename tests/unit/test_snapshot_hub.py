import asyncio

from astrbot.core.snapshots import SnapshotHub, SnapshotScope


def test_snapshot_hub_keeps_revisions_and_scopes_isolated():
    hub = SnapshotHub()
    first_scope = SnapshotScope(scope_type="platform", scope_id="one")
    second_scope = SnapshotScope(scope_type="platform", scope_id="two")

    first = hub.publish_snapshot(
        kind="desktop_state",
        source_id="ag99live",
        scope=first_scope,
        payload={"value": 1},
    )
    second = hub.publish_snapshot(
        kind="desktop_state",
        source_id="ag99live",
        scope=first_scope,
        payload={"value": 2},
    )
    hub.publish_snapshot(
        kind="desktop_state",
        source_id="ag99live",
        scope=second_scope,
        payload={"value": 9},
    )

    assert first.revision == 1
    assert second.revision == 2
    assert hub.get_snapshot(kind="desktop_state", scope=first_scope).payload == {
        "value": 2
    }
    assert hub.get_snapshot(kind="desktop_state", scope=second_scope).payload == {
        "value": 9
    }


def test_snapshot_hub_expires_snapshots_without_invalidating_attachment_refs():
    hub = SnapshotHub()
    scope = SnapshotScope(scope_type="platform", scope_id="one")
    attachment = hub.put_attachment(
        kind="desktop_frame",
        source_id="ag99live",
        scope=scope,
        payload="frame",
    )
    hub.publish_snapshot(
        kind="desktop_state",
        source_id="ag99live",
        scope=scope,
        payload={"attachment": attachment},
        ttl=0,
    )

    assert hub.get_snapshot(kind="desktop_state", scope=scope) is None
    assert hub.get_attachment(attachment) is not None
    assert hub.delete_attachment(attachment) is True
    assert hub.get_attachment(attachment) is None


def test_snapshot_hub_coalesces_async_subscription_updates():
    async def scenario():
        hub = SnapshotHub()
        scope = SnapshotScope(scope_type="platform", scope_id="one")
        received = []
        started = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()

        async def callback(envelope):
            received.append(envelope.payload)
            started.set()
            await release.wait()
            if envelope.payload == {"value": 3}:
                finished.set()

        subscription = hub.subscribe(
            kind="desktop_state",
            source_id="ag99live",
            scope=scope,
            callback=callback,
            replay_latest=False,
        )
        hub.publish_snapshot(
            kind="desktop_state",
            source_id="ag99live",
            scope=scope,
            payload={"value": 1},
        )
        await started.wait()
        hub.publish_snapshot(
            kind="desktop_state",
            source_id="ag99live",
            scope=scope,
            payload={"value": 2},
        )
        hub.publish_snapshot(
            kind="desktop_state",
            source_id="ag99live",
            scope=scope,
            payload={"value": 3},
        )
        release.set()
        await asyncio.wait_for(finished.wait(), timeout=1)
        subscription.close()
        assert received == [{"value": 1}, {"value": 3}]

    asyncio.run(scenario())
