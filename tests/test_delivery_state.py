import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from report_page import DeliveryStore  # noqa: E402


def reserve(store, run_id, target, plan_date="2026-12-09", timezone="UTC+08:00 · test"):
    return store.reserve_delivery(
        run_id=run_id,
        plan_date=plan_date,
        timezone=timezone,
        target=target,
        target_label="QQ · 目标 …0001",
        platform="qq",
    )


def test_unknown_is_persisted_before_send_and_blocks_reload(tmp_path):
    database = tmp_path / "delivery.sqlite3"
    first = DeliveryStore(database)
    first_run = first.begin_run(
        plan_date="2026-12-09",
        timezone="UTC+08:00 · test",
        scheduled_for="2026-12-09T08:00:00+08:00",
    )
    reservation = reserve(first, first_run, "10001")
    assert reservation["action"] == "send"
    assert first.latest_for_target("UTC+08:00 · test", "10001")["status"] == "unknown"

    reloaded = DeliveryStore(database)
    second_run = reloaded.begin_run(
        plan_date="2026-12-09",
        timezone="UTC+08:00 · test",
        scheduled_for="2026-12-09T08:00:00+08:00",
    )
    skipped = reserve(reloaded, second_run, "10001")
    assert skipped["action"] == "skip"
    assert skipped["previous_status"] == "unknown"
    assert reloaded.latest_for_target("UTC+08:00 · test", "10001")["status"] == "skipped"


def test_failed_target_can_retry_but_submitted_target_does_not(tmp_path):
    store = DeliveryStore(tmp_path / "delivery.sqlite3")
    timezone = "UTC+08:00 · test"
    run = store.begin_run(plan_date="2026-12-09", timezone=timezone, scheduled_for=None)
    first = reserve(store, run, "10001")
    store.set_delivery(first["delivery_id"], "failed", "明确失败")

    retry = reserve(store, run, "10001")
    assert retry["action"] == "send"
    store.set_delivery(retry["delivery_id"], "submitted", "已接受")

    reloaded = DeliveryStore(store.path)
    new_run = reloaded.begin_run(
        plan_date="2026-12-09",
        timezone=timezone,
        scheduled_for=None,
    )
    skipped = reserve(reloaded, new_run, "10001")
    assert skipped["action"] == "skip"
    assert skipped["previous_status"] == "submitted"


def test_cross_midnight_is_a_new_plan_date(tmp_path):
    store = DeliveryStore(tmp_path / "delivery.sqlite3")
    timezone = "UTC+08:00 · test"
    first_run = store.begin_run(
        plan_date="2026-12-09",
        timezone=timezone,
        scheduled_for=None,
    )
    assert reserve(store, first_run, "10001", "2026-12-09")["action"] == "send"

    next_run = store.begin_run(
        plan_date="2026-12-10",
        timezone=timezone,
        scheduled_for=None,
    )
    assert reserve(store, next_run, "10001", "2026-12-10")["action"] == "send"


def test_history_contains_only_restricted_fields(tmp_path):
    store = DeliveryStore(tmp_path / "delivery.sqlite3")
    timezone = "UTC+08:00 · test"
    run = store.begin_run(plan_date="2026-12-09", timezone=timezone, scheduled_for=None)
    reservation = reserve(store, run, "secret-10001")
    store.set_delivery(reservation["delivery_id"], "submitted")
    store.finish_run(run, "succeeded")

    history = store.recent_history()
    assert history[0]["status"] == "submitted"
    assert "secret-10001" not in repr(history)


def test_parallel_process_style_instances_reserve_target_once(tmp_path):
    database = tmp_path / "delivery.sqlite3"
    DeliveryStore(database)
    barrier = Barrier(2)

    def reserve_from_instance(run_number):
        store = DeliveryStore(database)
        run_id = store.begin_run(
            plan_date="2026-12-09",
            timezone="UTC+08:00 · test",
            scheduled_for=f"run-{run_number}",
        )
        barrier.wait()
        return reserve(store, run_id, "10001")["action"]

    with ThreadPoolExecutor(max_workers=2) as executor:
        actions = sorted(executor.map(reserve_from_instance, (1, 2)))

    assert actions == ["send", "skip"]
