WITH mine AS MATERIALIZED (
    SELECT c.chat_id, c.chat_kind, m.session_id AS viewer, CASE WHEN c.history_visibility='since_join' THEN m.joined_after_sequence ELSE 0 END AS floor
    FROM chat_member m JOIN chat c ON c.chat_id=m.chat_id
    WHERE m.session_id=? AND m.status='active' AND c.status IN ('active','closed')
), group_last AS (
    SELECT v.chat_id, x.sender_member_id, MAX(x.event_sequence) AS seq
    FROM mine v CROSS JOIN chat_message x ON x.chat_id=v.chat_id AND x.event_sequence>v.floor
    WHERE v.chat_kind='group'
    GROUP BY v.chat_id,x.sender_member_id
), positions AS (
    SELECT v.chat_id, p.session_id AS peer,
        (SELECT max(x.event_sequence) FROM chat_message x WHERE x.chat_id=v.chat_id AND x.event_sequence>v.floor) AS seq
    FROM mine v JOIN chat_member p ON p.chat_id=v.chat_id AND p.session_id<>v.viewer
    WHERE v.chat_kind='direct'
    UNION ALL
    SELECT g.chat_id,p.session_id,g.seq
    FROM group_last g JOIN mine v ON v.chat_id=g.chat_id
    JOIN chat_member p ON p.member_id=g.sender_member_id AND p.chat_id=g.chat_id
    WHERE p.status='active' AND p.session_id<>v.viewer
), ranked AS (
    SELECT p.peer,x.sent_at_ms AS last_ms,x.message_id AS last_id,
        row_number() OVER (PARTITION BY p.peer ORDER BY x.sent_at_ms DESC,x.message_id DESC) AS rn
    FROM positions p JOIN chat_message x ON x.chat_id=p.chat_id AND x.event_sequence=p.seq
)
SELECT peer,last_ms,last_id FROM ranked WHERE rn=1
