"""Verification-only reconstruction from notices with SQLite temporal rankings."""
import csv
import json
from datetime import datetime, timezone, timedelta
from typing import NamedTuple
from pathlib import Path
from contextlib import closing
import sqlite3

CSV_FIELDS = (
    "permit_reference_number highway_authority_swa_code highway_authority usrn street_name town "
    "work_category authorization_state authorization_effective effective_work_status "
    "matching_in_force_notice_observed section58_extent section58_duration section58_references "
    "section58_decisive_events decisive_auth_event decisive_work_event alerts proposed_start "
    "proposed_end actual_start_known actual_end_known events_known coordination_count contact_permit "
    "overlap_from overlap_until own_approval_event contact_approval_event "
    "previous_partner booked_partner booked_approval_event partner_approval_event "
    "failed_first failed_second recovery_partner recovery_approval_event recovery_partner_event own_loss_removed own_loss_added "
    "audit_previous_partner audit_partner audit_approval_event audit_partner_event audit_removed audit_added second_permit second_approval joint_partner joint_approval_event joint_partner_event joint_only_removed joint_only_added"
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


def independent_groups(edges):
    """Calls on disconnected works cannot consume one another's capacity."""
    by_work = {}
    for edge in edges:
        for work in edge.works:
            by_work.setdefault(work, []).append(edge)
    remaining = set(by_work)
    while remaining:
        queue = [remaining.pop()]
        group = set()
        while queue:
            for edge in by_work[queue.pop()]:
                group.add(edge)
                for neighbour in edge.works:
                    if neighbour in remaining:
                        remaining.remove(neighbour)
                        queue.append(neighbour)
        yield sorted(group, key=lambda edge: edge.permits)


class Call(NamedTuple):
    permits: tuple
    works: tuple
    citations: tuple
    duration: timedelta


def best_calls(group, previous):
    """Enumerate feasible subsets of calls in alphabetical order."""
    best_score = (-1, -1, timedelta(0))
    best = []
    selected = []
    busy = set()

    def visit(first, retained, duration):
        nonlocal best, best_score
        score = (len(selected), retained, duration)
        # At a given size, increasing-index combinations arrive lexically.
        if score > best_score:
            best_score, best = score, selected.copy()
        for i in range(first, len(group)):
            if len(selected) + len(group) - i < best_score[0]:
                break
            call = group[i]
            if busy.isdisjoint(call.works):
                busy.update(call.works)
                selected.append(call)
                visit(i+1, retained + (call.permits in previous), duration + call.duration)
                selected.pop()
                busy.difference_update(call.works)

    visit(0, 0, timedelta(0))
    return best


# Cache the small set of approvals eligible at each cutoff. A dispute can change
# one permit's eligibility, street, work, dates, or evidence, including adding it.
POOL_QUERY = PAIR_CTES + """
    SELECT ref, cast(approval_swa AS TEXT), cast(approval_street AS TEXT),
           work_ref, approval, lo, hi FROM eligible
"""


def prepare_pool(db, cut):
    set_cutoff(db, cut)
    db.execute("CREATE TEMP TABLE pool (ref PRIMARY KEY, authority, street, work, citation, lo, hi)")
    db.execute("INSERT INTO pool " + POOL_QUERY, {"cut": cut})
    db.execute("CREATE INDEX pool_street ON pool(authority, street)")


def appointment_groups(db, cut):
    query = """
        SELECT a.ref, b.ref, a.work, b.work, a.citation, b.citation,
               max(a.lo,b.lo,:cut), min(a.hi,b.hi)
        FROM pool a JOIN pool b ON a.authority=b.authority AND a.street=b.street
        WHERE a.ref<b.ref AND a.work<>b.work AND max(a.lo,b.lo,:cut)<=min(a.hi,b.hi)
    """
    edges = []
    for a,b,wa,wb,ca,cb,lo,hi in db.execute(query, {"cut":cut}):
        duration = datetime.fromisoformat(hi) - datetime.fromisoformat(lo)
        edges.append(Call((a,b), (wa,wb), (ca,cb), duration))
    return independent_groups(edges)


def maximum_schedules(group):
    """List all maximum-size work-disjoint subsets, independent of their dates."""
    largest = 0
    answers = []
    def extend(index, busy, chosen):
        nonlocal largest
        if len(chosen) + len(group) - index < largest:
            return
        if index == len(group):
            if len(chosen) > largest:
                largest = len(chosen)
                answers.clear()
            if len(chosen) == largest:
                answers.append(tuple(chosen))
            return
        call = group[index]
        if busy.isdisjoint(call.works):
            extend(index + 1, busy.union(call.works), chosen + [call])
        extend(index + 1, busy, chosen)
    extend(0, set(), [])
    return answers


def resilient_group(group, yesterday):
    # Each outside group keeps ALL its bookings during a local loss. Comparing
    # deficits makes ratings comparable across components of different sizes.
    schedules = maximum_schedules(group)
    permits = {plan: frozenset(call.permits for call in plan) for plan in schedules}
    durations = {plan: sum((call.duration for call in plan), timedelta()) for plan in schedules}
    def names(plan):
        return tuple(call.permits for call in plan)

    best_key = None
    best_result = None
    for primary in schedules:
        original = permits[primary]
        size = len(primary)
        losses = []
        for call in primary:
            choices = (other for other in schedules if call.permits not in permits[other])
            recovery = min(choices, key=lambda other: (-len(original & permits[other]),
                           -durations[other], names(other)), default=None)
            if recovery is None:
                # Losing just this pair attains size-1 with every survivor kept.
                recovery = tuple(edge for edge in primary if edge != call)
            kept = sum(edge.permits in original for edge in recovery)
            losses.append(((len(recovery)-size, kept-size), call.permits, recovery))
        qualities = sorted(rating for rating, _, _ in losses)
        key = (tuple((-n,-k) for n,k in qualities), -len(original & yesterday),
               -durations[primary], names(primary))
        if best_key is None or key < best_key:
            best_key = key
            best_result = primary, losses
    return best_result


def resilient_roster(groups, yesterday):
    primary = []
    failures = []
    changes = {}
    for group in groups:
        chosen, losses = resilient_group(group, yesterday)
        rating, pair, substitute = min(losses, key=lambda loss: loss[:2])
        originals = {edge.permits for edge in chosen}
        for _, lost, replacement in losses:
            new = {edge.permits for edge in replacement}
            delta = tuple(";".join("/".join(p) for p in sorted(pairs))
                          for pairs in (originals-new, new-originals))
            for ref in lost:
                changes[ref] = delta
        primary.extend(chosen)
        failures.append((rating,pair,chosen,substitute))
    if not failures:
        return {}, ("",""), {}, {}
    _, pair, removed, substitute = min(failures, key=lambda entry: entry[:2])
    recovery = set(primary).difference(removed).union(substitute)
    return partners_for(primary), pair, partners_for(recovery), changes


def partners_for(calls):
    result = {}
    for call in calls:
        a,b = call.permits
        ca,cb = call.citations
        result[a] = (b,ca,cb)
        result[b] = (a,cb,ca)
    return result


def _build_notices(data_dir):
    notices = []
    for path in sorted(Path(data_dir).glob("*.jsonl")):
        with path.open(encoding="utf-8") as f:
            for line in f:
                if not line.strip(): continue
                v = json.loads(line)
                kind = v["event_type"]
                stream = "restriction" if kind.startswith("SECTION_58_") else "permit"
                notices.append((stream, v["object_reference"],
                               f'{v["event_reference"]}:{kind}', kind,
                               instant(v["event_time"]), json.dumps(v["object_data"])))
    return notices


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


def _format_row(r, cut, observed, old, booked, failed, recovery, changes):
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
            display(r["overlap_lo"]),display(r["overlap_hi"]),r["approval"] if r["peer"] else "",r["peer_cite"],
            old.get(r["ref"], ("",))[0], *booked.get(r["ref"], ("","","")),
            *failed, *recovery.get(r["ref"], ("","","")), *changes.get(r["ref"], ("","")))


def plan_yesterday(groups):
    return partners_for(call for group in groups for call in best_calls(group, set()))


def permit_pairs(partners):
    return {(ref, values[0]) for ref, values in partners.items() if ref < values[0]}


def revised_groups(snapshot, revised_history, affected, cut):
    """Replace disputed histories together, collect eligible calls, then restore the pool."""
    set_cutoff(revised_history, cut)
    eligibility = revised_history.execute(POOL_QUERY, {"cut": cut}).fetchall()
    snapshot.execute("SAVEPOINT dispute")
    try:
        snapshot.executemany("DELETE FROM pool WHERE ref=?", ((ref,) for ref in affected))
        snapshot.executemany("INSERT INTO pool VALUES (?,?,?,?,?,?,?)", eligibility)
        return list(appointment_groups(snapshot, cut))
    finally:
        snapshot.execute("ROLLBACK TO dispute")
        snapshot.execute("RELEASE dispute")


def run(data_dir, cutoff_str, output_path):
    cut = instant(cutoff_str)
    prior_cut = (datetime.fromisoformat(cut) - timedelta(days=1)).isoformat(timespec="microseconds")
    notices = _build_notices(data_dir)
    with closing(_make_db(notices)) as prior, closing(_make_db(notices)) as today:
        prepare_pool(prior, prior_cut)
        prepare_pool(today, cut)
        old = plan_yesterday(appointment_groups(prior, prior_cut))
        booked, failed, recovery, changes = resilient_roster(appointment_groups(today, cut), permit_pairs(old))
        original = permit_pairs(booked)
        observed = _restrictions(today, cut)
        audits = {}
        def reconsider(notices_to_remove):
            affected = {ref for ref, _ in notices_to_remove}
            history = []
            for ref in affected:
                for notice in today.execute("SELECT * FROM notices WHERE stream='permit' AND ref=?", (ref,)):
                    if (ref, notice["cite"]) not in notices_to_remove:
                        history.append(notice)
            with closing(_make_db(history)) as revised:
                yesterday = plan_yesterday(revised_groups(prior, revised, affected, prior_cut))
                groups = revised_groups(today, revised, affected, cut)
                current = resilient_roster(groups, permit_pairs(yesterday))[0]
            return yesterday, current

        def names(pairs):
            return ";".join("/".join(pair) for pair in sorted(pairs))

        # A control is needed for the second document in isolation as well.
        singles = {}
        def single(document):
            if document not in singles:
                singles[document] = reconsider({document})
            return singles[document]

        for ref, (_, approval, _) in booked.items():
            first = ref, approval
            amended_old, amended = single(first)
            after = permit_pairs(amended)
            candidates = []
            for peer, (_, citation, _) in amended.items():
                if peer in booked and booked[peer][1] == citation:
                    continue
                second = peer, citation
                alone = permit_pairs(single(second)[1])
                joint = reconsider({first, second})[1]
                joint_pairs = permit_pairs(joint)
                # Classify each call by its presence in the four complete rosters.
                removed = {p for p in original if p in after and p in alone and p not in joint_pairs}
                added = {p for p in joint_pairs if p not in original and p not in after and p not in alone}
                rank = (-len(removed), len(joint_pairs), -len(added), peer)
                fields = (peer, citation, *joint.get(ref, ("", "", "")), names(removed), names(added))
                candidates.append((rank, fields))
            escalation = min(candidates)[1] if candidates else ("",) * 7
            audits[ref] = (amended_old.get(ref, ("",))[0], *amended.get(ref, ("", "", "")),
                           names(original - after), names(after - original), *escalation)

        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, "w", encoding="utf-8", newline="") as dest:
            writer = csv.writer(dest)
            writer.writerow(CSV_FIELDS)
            count = 0
            for row in today.execute(QUERY, {"cut": cut}):
                main = _format_row(row, cut, observed, old, booked, failed, recovery, changes)
                writer.writerow((*main, *audits.get(row["ref"], ("",) * 13)))
                count += 1
    return count
