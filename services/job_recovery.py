"""Recover interrupted work without replaying potentially billable image requests."""

from __future__ import annotations

import time


def reconcile(store):
    # Even when history is disabled, keep a minimal reservation journal with no prompts or paths.
    with store.pending_transaction() as db:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS generation_reservations (job_id TEXT PRIMARY KEY, submitted INTEGER NOT NULL)")
        jobs = dict(db.execute("SELECT job_id,status='running' FROM generation_jobs WHERE status IN ('queued','running')"))
        jobs.update(db.execute("SELECT job_id,submitted FROM generation_reservations"))
        for jid, submitted in jobs.items():
            row = db.execute("SELECT status,output_paths_json FROM generation_jobs WHERE job_id=?", (jid,)).fetchone()
            if row and row[0] in {"completed", "failed"}:
                continue
            if row and store.loads_json(row[1], []):
                state, error = "completed", ""
            elif submitted:
                state, error = "failed", "任务中断，后端结果未知，保留已提交的额度记录。"
            else:
                state, error = "failed", "任务在提交前中断，已释放预留额度。"
                db.execute("DELETE FROM quota_usage WHERE job_id=?", (jid,))
            db.execute("UPDATE generation_jobs SET status=?,error=?,updated_at=? WHERE job_id=?", (state, error, time.time(), jid))
        db.execute("DELETE FROM generation_reservations")
