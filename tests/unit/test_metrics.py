from unittest.mock import AsyncMock

import pytest

from astrbot.core.utils import metrics


@pytest.mark.asyncio
async def test_adapter_instance_id_is_local_and_stats_survive_telemetry_opt_out(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(metrics, "db_helper", temp_db)
    monkeypatch.setattr(metrics.Metric, "_is_disabled", lambda: True)

    await metrics.Metric.upload(
        adapter_id="telegram-secondary",
        adapter_name="telegram",
        msg_event_tick=1,
    )
    await metrics.Metric.upload(
        adapter_id="telegram-primary",
        adapter_name="telegram",
        msg_event_tick=1,
    )

    rows = await temp_db.get_platform_stats_history()
    assert {
        (row.platform_id, row.platform_type, row.count)
        for row in rows
    } == {
        ("telegram-secondary", "telegram", 1),
        ("telegram-primary", "telegram", 1),
    }

    queued: list[dict] = []

    async def capture_metric(payload: dict) -> None:
        queued.append(payload)

    monkeypatch.setattr(metrics.Metric, "_is_disabled", lambda: False)
    monkeypatch.setattr(
        metrics.Metric,
        "_save_platform_stats",
        AsyncMock(),
    )
    monkeypatch.setattr(metrics.Metric, "_add_pending_metrics", capture_metric)
    await metrics.Metric.upload(
        adapter_id="telegram-secondary",
        adapter_name="telegram",
        msg_event_tick=1,
    )

    assert queued == [{"adapter_name": "telegram", "msg_event_tick": 1}]
