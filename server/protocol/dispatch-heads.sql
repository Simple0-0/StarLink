WITH occupied(session_id) AS (
    SELECT session_id FROM session_runtime_lease WHERE lease_expires_at_ms > ?1
    UNION ALL
    SELECT target_session_id FROM delivery_task WHERE status='claimed'
), ranked AS (
    SELECT d.*,
        row_number() OVER (
            PARTITION BY d.target_session_id, d.delivery_kind,
                CASE WHEN d.delivery_kind='approval_result' THEN d.approval_request_id ELSE CAST(d.chat_id AS TEXT) END
            ORDER BY d.batch_end_sequence IS NULL, coalesce(d.batch_origin_sequence,d.from_sequence,0),
                coalesce(d.from_sequence,0), coalesce(d.through_sequence,0), d.created_at_ms, d.delivery_id
        ) AS position
    FROM delivery_task d
    JOIN agent_session s ON s.session_id=d.target_session_id
    JOIN registered_agent a ON a.agent_id=s.agent_id
    WHERE d.status IN ('pending','retry_wait') AND (
        (a.wakeup_mode='http_push' AND d.target_session_id NOT IN (SELECT session_id FROM occupied))
        OR (?4 AND a.wakeup_mode='sdk_driver'
        AND d.target_session_id NOT IN(SELECT value FROM json_each(?5))
        AND (s.active_lease_id IS NULL OR coalesce(s.active_lease_expires_at_ms,0)<=?1
            OR d.target_session_id IN (SELECT value FROM json_each(?6)))
        AND NOT EXISTS (SELECT 1 FROM delivery_task t WHERE t.target_session_id=d.target_session_id AND t.status='claimed' AND t.dispatch_phase='not_started'))
    )
), heads AS (
    SELECT * FROM ranked WHERE position=1
)
