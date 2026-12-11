-- The deployment transaction covers both the repair and the replacement function.
LOCK TABLE registry.entity, registry.notice IN SHARE ROW EXCLUSIVE MODE;
CREATE TEMP TABLE incoming ON COMMIT DROP AS
SELECT DISTINCT envelope->>'object_type' AS object_type,
       envelope->>'object_reference' AS object_reference,
       (envelope->>'event_reference')::bigint AS event_reference,
       envelope->>'event_type' AS event_type,
       (envelope->>'event_time')::timestamptz AS event_time,
       envelope->'object_data' AS object_data
FROM archive.delivery;
ALTER TABLE incoming ADD PRIMARY KEY (object_type, object_reference, event_reference, event_type);
ANALYZE incoming;

INSERT INTO registry.entity
SELECT DISTINCT object_type, object_reference FROM incoming ON CONFLICT DO NOTHING;

CREATE TEMP TABLE surviving ON COMMIT DROP AS
SELECT object_type, object_reference, event_reference, event_type, min(notice_id) AS keep_id
FROM registry.notice
GROUP BY object_type, object_reference, event_reference, event_type;

UPDATE dispatch.flag f SET notice_id = s.keep_id
FROM registry.notice n JOIN surviving s
USING (object_type, object_reference, event_reference, event_type)
WHERE f.notice_id = n.notice_id AND f.notice_id <> s.keep_id;

DELETE FROM registry.notice n WHERE NOT EXISTS (
    SELECT FROM surviving s JOIN incoming i
    USING (object_type, object_reference, event_reference, event_type)
    WHERE s.keep_id = n.notice_id
);
DELETE FROM registry.entity e WHERE NOT EXISTS (
    SELECT FROM incoming i WHERE (i.object_type, i.object_reference) = (e.object_type, e.object_reference)
);
ALTER TABLE registry.notice
    ALTER object_type SET NOT NULL, ALTER object_reference SET NOT NULL,
    ALTER event_reference SET NOT NULL, ALTER event_type SET NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS one_notice ON registry.notice
    (object_type, object_reference, event_reference, event_type);
INSERT INTO registry.notice AS n
    (object_type, object_reference, event_reference, event_type, event_time, object_data)
SELECT * FROM incoming
ON CONFLICT (object_type, object_reference, event_reference, event_type)
DO UPDATE SET event_time = excluded.event_time, object_data = excluded.object_data
WHERE (n.event_time,n.object_data) IS DISTINCT FROM (excluded.event_time,excluded.object_data);

ALTER TABLE registry.notice ALTER event_time SET NOT NULL, ALTER object_data SET NOT NULL;
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid = 'registry.notice'::regclass
                   AND conname = 'notice_entity') THEN
        ALTER TABLE registry.notice ADD CONSTRAINT notice_entity
            FOREIGN KEY (object_type, object_reference)
            REFERENCES registry.entity (object_type, object_reference);
    END IF;
END $$;

CREATE OR REPLACE FUNCTION dispatch.handover(timestamptz)
RETURNS SETOF dispatch.handover_row LANGUAGE sql STABLE SET timezone = 'UTC' AS $report$
WITH known AS (
    SELECT object_type, object_reference AS ref, event_type AS kind, event_time AS published,
           event_reference::text || ':' || event_type AS cite,
           object_data AS body, object_data->>'highway_authority_swa_code' AS swa,
           object_data->>'usrn' AS street, object_data->>'work_reference_number' AS work,
           nullif(object_data->>'proposed_start_date','')::timestamptz AS lo,
           nullif(object_data->>'proposed_end_date','')::timestamptz AS hi,
           nullif(object_data->>'actual_start_date_time','')::timestamptz AS started,
           nullif(object_data->>'actual_end_date_time','')::timestamptz AS ended
    FROM registry.notice WHERE event_time <= $1
), restrictions AS (
    SELECT DISTINCT ON (ref) * FROM known WHERE object_type = 'SECTION_58'
    ORDER BY ref, published DESC, cite DESC
), screen AS (
    SELECT swa, street,
           string_agg(coalesce(body->>'section_58_extent',''), ';' ORDER BY ref) AS extent,
           string_agg(coalesce(body->>'section_58_duration',''), ';' ORDER BY ref) AS duration,
           string_agg(ref, ';' ORDER BY ref) AS refs, string_agg(cite, ';' ORDER BY ref) AS evidence
    FROM restrictions WHERE kind = 'SECTION_58_IN_FORCE'
      AND nullif(swa,'') IS NOT NULL AND nullif(street,'') IS NOT NULL
      AND coalesce(nullif(body->>'start_date','')::timestamptz,$1) <= $1
      AND coalesce(nullif(body->>'end_date','')::timestamptz,$1) >= $1
    GROUP BY swa, street
), permits AS (
    SELECT *, CASE kind
        WHEN 'PERMIT_GRANTED' THEN 'granted' WHEN 'PERMIT_ALTERATION_GRANTED' THEN 'granted'
        WHEN 'PERMIT_CANCELLED' THEN 'cancelled' WHEN 'PERMIT_REFUSED' THEN 'refused'
        WHEN 'PERMIT_REVOKED' THEN 'revoked' END AS decision,
      CASE WHEN kind = 'WORK_START_REVERTED' THEN 'not_started'
           WHEN kind = 'WORK_STOP_REVERTED' THEN 'in_progress'
           WHEN kind = 'WORK_START' AND coalesce(started,published) <= $1 THEN 'in_progress'
           WHEN kind = 'WORK_STOP' AND coalesce(ended,published) <= $1 THEN 'completed' END AS stage
    FROM known WHERE object_type = 'PERMIT'
), summary AS (
    SELECT ref, count(*)::text AS total,
        (array_agg(body ORDER BY published DESC,cite DESC))[1] AS description,
        (array_agg(decision ORDER BY published DESC,cite DESC) FILTER (WHERE decision IS NOT NULL))[1] AS decision,
        (array_agg(cite ORDER BY published DESC,cite DESC) FILTER (WHERE decision IS NOT NULL))[1] AS decision_id,
        (array_agg(cite ORDER BY published DESC,cite DESC) FILTER (WHERE kind='PERMIT_SUBMITTED'))[1] AS request_id,
        (array_agg(stage ORDER BY published DESC,cite DESC) FILTER (WHERE stage IS NOT NULL))[1] AS stage,
        (array_agg(cite ORDER BY published DESC,cite DESC) FILTER (WHERE stage IS NOT NULL))[1] AS stage_id,
        (array_agg(started ORDER BY published DESC,cite DESC) FILTER (WHERE started <= $1))[1] AS actual_start,
        (array_agg(ended ORDER BY published DESC,cite DESC) FILTER (WHERE ended <= $1))[1] AS actual_end
    FROM permits GROUP BY ref
), approvals AS (
    SELECT DISTINCT ON (ref) * FROM permits WHERE decision='granted' ORDER BY ref,published DESC,cite DESC
), state AS (
    SELECT s.*, s.description->>'highway_authority_swa_code' AS authority,
        s.description->>'usrn' AS usrn,
        coalesce(s.decision, CASE WHEN s.request_id IS NOT NULL THEN 'submitted' ELSE 'no_event' END) AS auth,
        coalesce(s.stage,'not_started') AS status, a.lo, a.hi, q.lo AS asked_lo, q.hi AS asked_hi
    FROM summary s LEFT JOIN approvals a USING (ref)
    LEFT JOIN permits q ON q.ref=s.ref AND q.cite=s.request_id
), eligible AS (
    SELECT a.* FROM approvals a JOIN state s USING (ref)
    WHERE s.auth='granted' AND s.status <> 'completed' AND a.lo IS NOT NULL AND a.hi >= $1
      AND a.work <> '' AND a.swa <> '' AND a.street <> ''
), pairs AS (
    SELECT a.ref,b.ref AS peer,a.cite,b.cite AS peer_cite,
           greatest(a.lo,b.lo,$1) AS first_at, least(a.hi,b.hi) AS last_at
    FROM eligible a JOIN eligible b USING (swa, street)
    WHERE a.work <> b.work AND greatest(a.lo,b.lo,$1) <= least(a.hi,b.hi)
), contacts AS (
    SELECT DISTINCT ON (ref) *, count(*) OVER (PARTITION BY ref) AS peers
    FROM pairs ORDER BY ref,first_at,last_at DESC,peer
)
SELECT s.ref, s.authority, CASE s.authority WHEN '20' THEN 'Transport for London'
    WHEN '2500' THEN 'Lincolnshire County Council' WHEN '2600' THEN 'Norfolk County Council'
    ELSE s.description->>'highway_authority' END,
    s.usrn, s.description->>'street_name', coalesce(nullif(s.description->>'town',''),s.description->>'area_name'),
    s.description->>'work_category', s.auth,
    CASE WHEN auth='granted' THEN CASE WHEN lo>$1 THEN 'granted_not_yet_valid'
         WHEN hi<$1 THEN 'granted_expired' ELSE 'authorized' END
         WHEN auth='submitted' THEN CASE WHEN asked_lo>$1 THEN 'pending_future'
         WHEN asked_hi<$1 THEN 'pending_expired' ELSE 'pending' END ELSE auth END,
    status, CASE WHEN r.refs IS NULL THEN 'no' ELSE 'yes' END,
    r.extent,r.duration,r.refs,r.evidence,coalesce(s.decision_id,s.request_id),s.stage_id,
    concat_ws(';',
        CASE WHEN status='not_started' AND actual_start IS NOT NULL THEN 'START_REPORTED_BUT_NOT_IN_PROGRESS' END,
        CASE WHEN status<>'not_started' AND auth IN ('cancelled','refused') THEN 'WORK_ON_INVALID_PERMIT' END,
        CASE WHEN status='in_progress' AND auth<>'granted' THEN 'WORK_WITHOUT_GRANTED_PERMIT' END),
    to_char(lo,'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"'), to_char(hi,'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"'),
    to_char(actual_start,'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"'), to_char(actual_end,'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"'),
    s.total,coalesce(c.peers,0)::text,c.peer,
    to_char(c.first_at,'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"'), to_char(c.last_at,'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"'),
    c.cite,c.peer_cite
FROM state s LEFT JOIN screen r ON (s.authority,s.usrn)=(r.swa,r.street)
LEFT JOIN contacts c ON s.ref=c.ref ORDER BY s.ref
$report$;
