"""The queue contract: claiming, locking, idempotency, retry, reaping."""

import threading
from datetime import timedelta

from sqlalchemy import select, text

from dispatch.models import Task
from dispatch.queue import claim_one, complete, enqueue, fail, reap_stale_locks


def _enqueue_due(session, key="t1", **kwargs):
    now = session.execute(text("SELECT now()")).scalar_one()
    task = enqueue(
        session,
        "send_email",
        {"k": "v"},
        now - timedelta(seconds=1),
        idempotency_key=key,
        **kwargs,
    )
    session.commit()
    return task


def test_two_sessions_never_claim_same_task(session_factory, session):
    _enqueue_due(session)

    s1, s2 = session_factory(), session_factory()
    try:
        # s1 claims but does NOT commit yet — s2 must skip the locked row, not block.
        first = claim_one(s1, "worker-1")
        second = claim_one(s2, "worker-2")
        assert first is not None
        assert second is None
        s1.commit()
        s2.commit()
    finally:
        s1.close()
        s2.close()


def test_concurrent_workers_no_double_claim(session_factory, session):
    n_tasks = 20
    for i in range(n_tasks):
        _enqueue_due(session, key=f"task-{i}")

    claimed: list[str] = []
    lock = threading.Lock()

    def work(worker_id: str) -> None:
        s = session_factory()
        try:
            while True:
                task = claim_one(s, worker_id)
                s.commit()
                if task is None:
                    return
                with lock:
                    claimed.append(str(task.id))
        finally:
            s.close()

    threads = [threading.Thread(target=work, args=(f"w{i}",)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(claimed) == n_tasks
    assert len(set(claimed)) == n_tasks  # no task claimed twice


def test_enqueue_duplicate_idempotency_key_is_noop(session):
    first = _enqueue_due(session, key="dup")
    second = _enqueue_due(session, key="dup")
    assert first.id == second.id
    count = session.execute(
        select(text("count(*)")).select_from(Task)
    ).scalar_one()
    assert count == 1


def test_future_task_not_claimable(session, db_now):
    enqueue(
        session, "send_email", {}, db_now() + timedelta(hours=1), idempotency_key="future"
    )
    session.commit()
    assert claim_one(session, "w") is None


def test_oldest_due_task_claimed_first(session, db_now):
    now = db_now()
    enqueue(session, "send_email", {}, now - timedelta(minutes=1), idempotency_key="newer")
    older = enqueue(
        session, "send_email", {}, now - timedelta(minutes=10), idempotency_key="older"
    )
    session.commit()
    claimed = claim_one(session, "w")
    session.commit()
    assert claimed is not None and claimed.id == older.id


def test_fail_retries_with_backoff_then_dies(session, db_now):
    task = _enqueue_due(session, key="retry", max_attempts=3)

    for attempt in range(1, 4):
        claimed = claim_one(session, "w")
        session.commit()
        assert claimed is not None and claimed.id == task.id
        assert claimed.attempts == attempt

        failed = fail(session, task.id, f"boom {attempt}")
        session.commit()

        if attempt < 3:
            assert failed.status == "pending"
            expected_delay = timedelta(minutes=2**attempt)
            actual_delay = failed.run_at - db_now()
            assert abs((actual_delay - expected_delay).total_seconds()) < 5
            # Not claimable until the backoff elapses; pull run_at back to test retry.
            session.execute(
                text("UPDATE tasks SET run_at = now() - interval '1 second' WHERE id = :id"),
                {"id": failed.id},
            )
            session.commit()
        else:
            assert failed.status == "dead"
            assert failed.last_error == "boom 3"

    assert claim_one(session, "w") is None  # dead tasks are not claimable


def test_complete_marks_done_and_clears_lock(session):
    task = _enqueue_due(session, key="ok")
    claim_one(session, "w")
    session.commit()
    complete(session, task.id)
    session.commit()
    session.expire_all()
    refreshed = session.get(Task, task.id)
    assert refreshed.status == "done"
    assert refreshed.locked_at is None and refreshed.locked_by is None


def test_stale_lock_reaper_recovers_abandoned_task(session):
    task = _enqueue_due(session, key="abandoned")
    claimed = claim_one(session, "crashed-worker")
    session.commit()
    assert claimed is not None

    # Fresh lock is left alone.
    assert reap_stale_locks(session, max_age_minutes=10) == []

    # Simulate a worker that died 11 minutes ago mid-run.
    session.execute(
        text("UPDATE tasks SET locked_at = now() - interval '11 minutes' WHERE id = :id"),
        {"id": task.id},
    )
    session.commit()

    reaped = reap_stale_locks(session, max_age_minutes=10)
    session.commit()
    assert reaped == [task.id]

    session.expire_all()
    refreshed = session.get(Task, task.id)
    assert refreshed.status == "pending"
    assert refreshed.locked_at is None and refreshed.locked_by is None

    # And it is claimable again.
    reclaimed = claim_one(session, "w2")
    session.commit()
    assert reclaimed is not None and reclaimed.id == task.id
    assert reclaimed.attempts == 2
