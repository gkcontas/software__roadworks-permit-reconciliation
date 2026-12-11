-- Replay a partially completed load with retries, lost payloads and unresolved case references.
INSERT INTO archive.delivery(envelope)
SELECT envelope FROM archive.delivery WHERE delivery_id % 47 = 0 ORDER BY delivery_id;

INSERT INTO registry.notice (object_type, object_reference, event_reference, event_type, event_time, object_data)
SELECT envelope->>'object_type', envelope->>'object_reference', (envelope->>'event_reference')::bigint,
       envelope->>'event_type', (envelope->>'event_time')::timestamptz,
       CASE WHEN delivery_id % 13 = 1 THEN NULL ELSE envelope->'object_data' END
FROM archive.delivery WHERE delivery_id % 7 <> 0 ORDER BY delivery_id;

INSERT INTO registry.entity
SELECT DISTINCT object_type, object_reference FROM registry.notice WHERE notice_id % 11 <> 0;
INSERT INTO registry.entity VALUES ('PERMIT','LEGACY-ORPHAN');
INSERT INTO registry.notice (object_type, object_reference, event_reference, event_type, event_time, object_data)
VALUES ('PERMIT','LEGACY-ORPHAN',-1,'PERMIT_SUBMITTED','2000-01-01 UTC','{}');

INSERT INTO registry.notice (object_type, object_reference, event_reference, event_type, event_time, object_data)
SELECT object_type, object_reference, event_reference, event_type, event_time, object_data
FROM registry.notice WHERE event_reference <> -1 AND notice_id % 29 = 1 ORDER BY notice_id;

INSERT INTO dispatch.flag(notice_id, reason)
SELECT max(notice_id), 'Check replayed record' FROM registry.notice
GROUP BY object_type, object_reference, event_reference, event_type HAVING count(*) > 1;
ANALYZE registry.notice;
ANALYZE archive.delivery;
