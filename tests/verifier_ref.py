"""Verification-only reconstruction from notices with SQLite temporal rankings."""
import json
from datetime import datetime, timezone
from contextlib import closing
import sqlite3

CSV_FIELDS = (
    "permit_reference_number highway_authority_swa_code highway_authority usrn street_name town "
    "work_category authorization_state authorization_effective effective_work_status "
    "matching_in_force_notice_observed section58_extent section58_duration section58_references "
    "section58_decisive_events decisive_auth_event decisive_work_event alerts proposed_start "
    "proposed_end actual_start_known actual_end_known events_known coordination_count contact_permit "
    "overlap_from overlap_until own_approval_event contact_approval_event "
).split()

def instant(value):
    if value:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat(timespec="microseconds")

def display(value):
    return value[:23] + "Z" if value else ""

# For each object, rank notices separately for description, decision, request,
# approval, effective work and each reported time. The first qualifying row
# for each role supplies the evidence, regardless of physical file order.
RANK_NOTICES = """
CREATE TEMP TABLE latest AS WITH
known AS (
  SELECT DISTINCT stream, ref, cite, kind, published, body FROM notices WHERE published <= :cut
),
p AS (
  SELECT *, json_extract(body,'$.highway_authority_swa_code') AS swa,
         json_extract(body,'$.usrn') AS street, json_extract(body,'$.work_reference_number') AS work,
         instant(json_extract(body,'$.proposed_start_date')) AS lo,
         instant(json_extract(body,'$.proposed_end_date')) AS hi,
         instant(json_extract(body,'$.actual_start_date_time')) AS started,
         instant(json_extract(body,'$.actual_end_date_time')) AS ended
  FROM known WHERE stream='permit'
),
roles AS (
  SELECT *, 'description' AS role FROM p UNION ALL
  SELECT *, 'decision' FROM p WHERE kind IN ('PERMIT_GRANTED','PERMIT_ALTERATION_GRANTED','PERMIT_CANCELLED','PERMIT_REFUSED','PERMIT_REVOKED') UNION ALL
  SELECT *, 'request' FROM p WHERE kind='PERMIT_SUBMITTED' UNION ALL
  SELECT *, 'approval' FROM p WHERE kind IN ('PERMIT_GRANTED','PERMIT_ALTERATION_GRANTED') UNION ALL
  SELECT *, 'work' FROM p WHERE kind IN ('WORK_START_REVERTED','WORK_STOP_REVERTED')
    OR (kind='WORK_START' AND coalesce(started,published)<=:cut)
    OR (kind='WORK_STOP' AND coalesce(ended,published)<=:cut) UNION ALL
  SELECT *, 'start' FROM p WHERE started<=:cut UNION ALL
  SELECT *, 'end' FROM p WHERE ended<=:cut
),
ranked AS (
  SELECT *, row_number() OVER(PARTITION BY ref,role ORDER BY published DESC,cite DESC) AS pos,
            count(*) OVER(PARTITION BY ref,role) AS n FROM roles
),
top AS (SELECT * FROM ranked WHERE pos=1)
SELECT * FROM top
"""

PAIR_CTES = """
WITH summary AS (
  SELECT d.ref, cast(d.swa AS TEXT) AS swa, cast(d.street AS TEXT) AS street, d.body,
     CASE f.kind WHEN 'PERMIT_GRANTED' THEN 'granted' WHEN 'PERMIT_ALTERATION_GRANTED' THEN 'granted'
       WHEN 'PERMIT_REFUSED' THEN 'refused' WHEN 'PERMIT_CANCELLED' THEN 'cancelled'
       WHEN 'PERMIT_REVOKED' THEN 'revoked' ELSE CASE WHEN q.ref IS NULL THEN 'no_event' ELSE 'submitted' END END AS auth,
     coalesce(f.cite,q.cite) AS auth_cite,
     CASE w.kind WHEN 'WORK_STOP' THEN 'completed' WHEN 'WORK_STOP_REVERTED' THEN 'in_progress'
       WHEN 'WORK_START' THEN 'in_progress' ELSE 'not_started' END AS work_state, w.cite AS work_cite,
     a.lo,a.hi,a.cite AS approval,a.swa AS approval_swa,a.street AS approval_street,a.work AS work_ref,
     q.lo AS request_lo,q.hi AS request_hi,s.started,e.ended,d.n
  FROM latest d
  LEFT JOIN latest f ON f.ref=d.ref AND f.role='decision'
  LEFT JOIN latest q ON q.ref=d.ref AND q.role='request'
  LEFT JOIN latest a ON a.ref=d.ref AND a.role='approval'
  LEFT JOIN latest w ON w.ref=d.ref AND w.role='work'
  LEFT JOIN latest s ON s.ref=d.ref AND s.role='start'
  LEFT JOIN latest e ON e.ref=d.ref AND e.role='end'
  WHERE d.role='description'
),
eligible AS (
  SELECT * FROM summary WHERE auth='granted' AND work_state!='completed' AND lo IS NOT NULL AND hi>=:cut
    AND nullif(approval_swa,'') IS NOT NULL AND nullif(approval_street,'') IS NOT NULL AND nullif(work_ref,'') IS NOT NULL
),
pairs AS (
  SELECT a.ref,b.ref AS peer,b.approval AS peer_cite,a.approval AS own_cite,a.work_ref AS own_work,b.work_ref AS peer_work,
         max(a.lo,b.lo,:cut) AS overlap_lo,min(a.hi,b.hi) AS overlap_hi
  FROM eligible a JOIN eligible b ON cast(a.approval_swa AS TEXT)=cast(b.approval_swa AS TEXT)
    AND cast(a.approval_street AS TEXT)=cast(b.approval_street AS TEXT) AND a.work_ref<>b.work_ref AND a.ref<>b.ref
)
"""

QUERY = PAIR_CTES + """, contacts AS (
  SELECT *,row_number() OVER(PARTITION BY ref ORDER BY overlap_lo,overlap_hi DESC,peer) AS priority,
     count(*) OVER(PARTITION BY ref) AS total FROM pairs WHERE overlap_lo<=overlap_hi
)
SELECT s.*,c.peer,c.peer_cite,c.overlap_lo,c.overlap_hi,coalesce(c.total,0) AS total
FROM summary s LEFT JOIN contacts c ON c.ref=s.ref AND c.priority=1 ORDER BY s.ref
"""

RESTRICTIONS = """
WITH ranked AS (
 SELECT *,row_number() OVER(PARTITION BY ref ORDER BY published DESC,cite DESC) AS pos
 FROM notices WHERE stream='restriction' AND published<=:cut
)
SELECT ref,cite,body FROM ranked WHERE pos=1 AND kind='SECTION_58_IN_FORCE'
 AND coalesce(instant(json_extract(body,'$.start_date')),:cut)<=:cut
 AND coalesce(instant(json_extract(body,'$.end_date')),:cut)>=:cut ORDER BY ref
"""

def set_cutoff(db, cut):
    db.execute("DROP TABLE IF EXISTS latest")
    db.execute(RANK_NOTICES, {"cut": cut})
    db.execute("CREATE UNIQUE INDEX latest_by_role ON latest(ref,role)")


def _make_db(notices):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.create_function("instant", 1, instant, deterministic=True)
    db.execute("CREATE TABLE notices (stream,ref,cite,kind,published,body,PRIMARY KEY(stream,ref,cite))")
    db.executemany("INSERT OR IGNORE INTO notices VALUES (?,?,?,?,?,?)", notices)
    return db


def _restrictions(db, cut):
    observed = {}
    for r in db.execute(RESTRICTIONS, {"cut":cut}):
        b = json.loads(r["body"])
        key = tuple(str(b.get(k) or "") for k in ("highway_authority_swa_code","usrn"))
        if all(key):
            observed.setdefault(key,[]).append((r["ref"], r["cite"], b.get("section_58_extent") or "", b.get("section_58_duration") or ""))
    return observed


def _format_row(r, cut, observed):
    b = json.loads(r["body"])
    auth, work = r["auth"], r["work_state"]
    effective = auth
    if auth == "granted":
        effective = "granted_not_yet_valid" if r["lo"] and cut < r["lo"] else "granted_expired" if r["hi"] and r["hi"] < cut else "authorized"
    if auth == "submitted":
        effective = "pending_future" if r["request_lo"] and cut < r["request_lo"] else "pending_expired" if r["request_hi"] and r["request_hi"] < cut else "pending"
    matches = observed.get((r["swa"],r["street"]),[])
    alerts = []
    if work == "not_started" and r["started"]: alerts.append("START_REPORTED_BUT_NOT_IN_PROGRESS")
    if work != "not_started" and auth in ("cancelled","refused"): alerts.append("WORK_ON_INVALID_PERMIT")
    if work == "in_progress" and auth != "granted": alerts.append("WORK_WITHOUT_GRANTED_PERMIT")
    authorities = {"20":"Transport for London","2500":"Lincolnshire County Council","2600":"Norfolk County Council"}
    return (r["ref"],r["swa"],authorities.get(r["swa"],b.get("highway_authority")),r["street"],b.get("street_name"),
            b.get("town") or b.get("area_name"),b.get("work_category"),auth,effective,work,"yes" if matches else "no",
            *(";".join(m[i] for m in matches) for i in (2,3,0,1)),r["auth_cite"],r["work_cite"],";".join(alerts),
            display(r["lo"]),display(r["hi"]),display(r["started"]),display(r["ended"]),r["n"],r["total"],r["peer"],
            display(r["overlap_lo"]),display(r["overlap_hi"]),r["approval"] if r["peer"] else "",r["peer_cite"])


def answer(envelopes, cutoff):
    notices = []
    for event in envelopes:
        kind = event["event_type"]
        stream = "restriction" if event["object_type"] == "SECTION_58" else "permit"
        citation = f'{event["event_reference"]}:{kind}'
        notices.append((stream, event["object_reference"], citation, kind,
                        instant(event["event_time"]), json.dumps(event["object_data"])))
    cut = instant(cutoff)
    with closing(_make_db(notices)) as db:
        set_cutoff(db, cut)
        observed = _restrictions(db, cut)
        return [["" if value is None else str(value) for value in _format_row(row, cut, observed)]
                for row in db.execute(QUERY, {"cut": cut})]
