"""Low-cardinality queue diagnostic snapshots, independent of admission decisions."""

import logging

from .generation_service import rows

LOG = logging.getLogger(__name__)


async def log_queue_snapshot(db):
    async with db.transaction() as c:
        values = await rows(
            c,
            """SELECT CASE WHEN j.source_type='text' THEN 'text' ELSE 'image_video' END AS source,
          count(*) FILTER(WHERE e.admitted_at IS NOT NULL AND e.released_at IS NULL) active,
          count(*) FILTER(WHERE e.admitted_at IS NOT NULL AND e.released_at IS NULL AND e.execution_id IS NULL) provisional,
          count(*) FILTER(WHERE e.admitted_at IS NOT NULL AND e.released_at IS NULL AND e.execution_id IS NOT NULL) granted,
          count(*) FILTER(WHERE e.callback_receipt ? 'delivering' AND e.state NOT IN ('succeeded','failed')) delivering,
          count(*) FILTER(WHERE e.state='verifying') verifying,
          count(*) FILTER(WHERE e.state='queued') queued,
          coalesce(max(extract(epoch FROM clock_timestamp()-e.created_at)) FILTER(WHERE e.state='queued'),0)::bigint oldest_queued_seconds,
          coalesce(max(extract(epoch FROM clock_timestamp()-e.claimed_at)) FILTER(WHERE e.execution_id IS NOT NULL AND e.state NOT IN ('succeeded','failed')),0)::bigint oldest_unresolved_seconds
          FROM workbench.job_execute_log e JOIN workbench.generation_jobs j ON j.id=e.job_id
          WHERE e.state NOT IN ('succeeded','failed') GROUP BY 1""",
        )
    by_source = {r["source"]: r for r in values}
    for source in ("image_video", "text"):
        r = by_source.get(source, {})
        LOG.info(
            "generation_queue_snapshot source=%s active=%s provisional=%s granted=%s delivering=%s verifying=%s queued=%s oldest_queued_seconds=%s oldest_unresolved_seconds=%s",
            source,
            *(
                r.get(k, 0)
                for k in (
                    "active",
                    "provisional",
                    "granted",
                    "delivering",
                    "verifying",
                    "queued",
                    "oldest_queued_seconds",
                    "oldest_unresolved_seconds",
                )
            ),
        )
