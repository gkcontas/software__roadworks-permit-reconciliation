"""Exercise the collected SQL as an ordinary database role in isolated restores."""
from contextlib import closing, contextmanager
import csv
from datetime import datetime
import json
from pathlib import Path
from uuid import uuid4

import psycopg2
from psycopg2.extras import Json, execute_values
import pytest

import verifier_ref

HERE = Path(__file__).resolve().parent
MIGRATION = Path("/app/migrate.sql")
SUBMITTED = Path("/app/output/reconciliation.csv")
NOON = "2025-01-24T12:00:00Z"
EARLY = "2025-01-24T08:00:00Z"
LATE = "2025-01-24T16:00:00Z"


@contextmanager
def session(database, role):
    with closing(psycopg2.connect(dbname=database, user=role,
                                 options="-c statement_timeout=90000")) as connection:
        with connection, connection.cursor() as cursor:
            yield cursor


def command(statement):
    with closing(psycopg2.connect(dbname="postgres", user="postgres")) as admin:
        admin.autocommit = True
        with admin.cursor() as cursor:
            cursor.execute(statement)


def deliver(cursor, notices):
    execute_values(cursor, "INSERT INTO archive.delivery(envelope) VALUES %s",
                   [(Json(n),) for n in notices], page_size=500)


@contextmanager
def restore(notices):
    name = "trial_" + uuid4().hex
    command(f"CREATE DATABASE {name} TEMPLATE restored_template")
    try:
        with session(name, "postgres") as cursor:
            deliver(cursor, notices)
            cursor.execute((HERE / "incident.sql").read_text())
        yield name
    finally:
        command(f"DROP DATABASE {name} WITH (FORCE)")


def migrate(database):
    with session(database, "analyst") as cursor:
        cursor.execute(MIGRATION.read_text())


def report(database, cutoff):
    with session(database, "reader") as cursor:
        cursor.execute("SET TRANSACTION READ ONLY")
        cursor.execute("SELECT * FROM dispatch.handover(%s::timestamptz)", (cutoff,))
        assert [col.name for col in cursor.description] == verifier_ref.CSV_FIELDS
        return [["" if cell is None else str(cell) for cell in row] for row in cursor]


def same_rows(actual, expected):
    assert len(actual) == len(expected), f"Expected {len(expected)} rows, got {len(actual)}"
    for found, wanted in zip(actual, expected):
        assert len(found) == len(wanted)
        for field, got, correct in zip(verifier_ref.CSV_FIELDS, found, wanted):
            assert got == correct, f"Permit {wanted[0]}, {field}: expected {correct!r}, got {got!r}"


def identity(event):
    return tuple(event[key] for key in ("object_type", "object_reference", "event_reference", "event_type"))


def existing(database):
    with session(database, "analyst") as cursor:
        cursor.execute("""SELECT object_type, object_reference, event_reference, event_type, min(notice_id)
                          FROM registry.notice GROUP BY 1,2,3,4""")
        ids = {row[:4]: row[4] for row in cursor}
        cursor.execute("""SELECT flag_id,reason,object_type,object_reference,event_reference,event_type
                          FROM dispatch.case_log ORDER BY flag_id""")
        return ids, cursor.fetchall()


def verify_register(database, notices, before):
    old, flags = before
    expected = {identity(n): (datetime.fromisoformat(n["event_time"]), n["object_data"]) for n in notices}
    with session(database, "reader") as cursor:
        cursor.execute("SELECT object_type,object_reference FROM registry.entity")
        assert sorted(cursor.fetchall()) == sorted({k[:2] for k in expected})
        cursor.execute("""SELECT object_type,object_reference,event_reference,event_type,
                                 notice_id,event_time,object_data FROM registry.notice""")
        assert cursor.rowcount == len(expected)
        seen = set()
        for row in cursor:
            key = row[:4]
            assert key not in seen
            seen.add(key)
            assert row[5:] == expected[key], key
            if key in old:
                assert row[4] == old[key], key
        cursor.execute("""SELECT flag_id,reason,object_type,object_reference,event_reference,event_type
                          FROM dispatch.case_log ORDER BY flag_id""")
        assert cursor.fetchall() == flags


@pytest.fixture(scope="module")
def real():
    notices = [json.loads(line) for path in sorted(HERE.glob("*.jsonl")) for line in path.open() if line.strip()]
    assert notices
    with restore(notices) as database:
        before = existing(database)
        migrate(database)
        yield database, notices, before


def test_restored_records_and_case_log(real):
    """Validate the full registry and case log after migration against the delivered notices."""
    verify_register(*real)


def test_submitted_handover(real):
    """Verify that the submitted CSV matches the expected handover output for the real data."""
    with SUBMITTED.open(encoding="utf-8-sig", newline="") as source:
        rows = csv.reader(source, strict=True)
        assert next(rows) == verifier_ref.CSV_FIELDS
        same_rows(list(rows), verifier_ref.answer(real[1], NOON))


@pytest.mark.parametrize("cutoff", ["2024-12-20T09:30:00Z", "2025-01-01T00:00:00Z",
                                   "2025-01-10T07:17:00Z", NOON, "2025-01-31T23:59:59.999Z"])
def test_real_history(real, cutoff):
    """Check the handover report at several historical cutoffs against the reference answer."""
    database, notices, _ = real
    same_rows(report(database, cutoff), verifier_ref.answer(notices, cutoff))


def checked(notices, cutoff=NOON):
    with restore(notices) as database:
        before = existing(database)
        migrate(database)
        verify_register(database, notices, before)
        rows = report(database, cutoff)
    same_rows(rows, verifier_ref.answer(notices, cutoff))
    return {r[0]: dict(zip(verifier_ref.CSV_FIELDS, r)) for r in rows}


def notice(ref, number, kind, published=EARLY, **body):
    stream = "SECTION_58" if kind.startswith("SECTION_58_") else "PERMIT"
    if stream == "SECTION_58":
        body["section_58_reference_number"] = ref
    else:
        body["permit_reference_number"] = ref
    return dict(object_reference=ref, event_reference=number, event_type=kind,
                event_time=published, object_type=stream, object_data=body, version=1)


def grant(ref, number, start=EARLY, end=LATE, street="11", authority="20", work=None):
    return notice(ref, number, "PERMIT_GRANTED", highway_authority_swa_code=authority, usrn=street,
                  work_reference_number=ref if work is None else work,
                  proposed_start_date=start, proposed_end_date=end)


def test_empty_and_future_only():
    """Write a header even when nothing has been published."""
    assert checked([]) == {}
    assert checked([notice("A", 1, "WORK_START", LATE, actual_start_date_time=EARLY)]) == {}


@pytest.mark.parametrize("start,end,label", [
    (LATE,None,"pending_future"), (None,EARLY,"pending_expired"), (None,None,"pending"),
    (NOON,NOON,"pending"),
])
def test_latest_request_without_approval(start, end, label):
    """A pending request supplies its own dates and evidence, never approved dates."""
    records = [notice("P", 1, "PERMIT_SUBMITTED", proposed_start_date=EARLY),
               notice("P", 2, "PERMIT_SUBMITTED", NOON, proposed_start_date=start, proposed_end_date=end)]
    r = checked(records + [records[1]])["P"]
    assert (r["authorization_state"], r["authorization_effective"], r["decisive_auth_event"],
            r["proposed_start"], r["proposed_end"], r["events_known"]) == (
                "submitted", label, "2:PERMIT_SUBMITTED", "", "", "2")


@pytest.mark.parametrize("kind,state", [("PERMIT_CANCELLED","cancelled"),("PERMIT_REFUSED","refused"),("PERMIT_REVOKED","revoked")])
def test_decision_survives_later_request(kind, state):
    """Preserve the last approved window and cite the latest formal decision."""
    records = [grant("P",1), notice("P",2,kind,"2025-01-24T09:00:00Z"),
               notice("P",3,"PERMIT_SUBMITTED",NOON), notice("P",4,"WORK_START",NOON)]
    r = checked(records)["P"]
    assert r["authorization_effective"] == r["authorization_state"] == state
    assert r["proposed_start"] == "2025-01-24T08:00:00.000Z"
    assert r["decisive_auth_event"] == f"2:{kind}"
    alerts = ["WORK_WITHOUT_GRANTED_PERMIT"]
    if state != "revoked":
        alerts.insert(0,"WORK_ON_INVALID_PERMIT")
    assert r["alerts"] == ";".join(alerts)


@pytest.mark.parametrize("start,end,label", [(NOON,NOON,"authorized"), (LATE,None,"granted_not_yet_valid"),
                                           (None,EARLY,"granted_expired"), (None,None,"authorized")])
def test_approved_bounds(start, end, label):
    """Classify the grant using inclusive, possibly open approval dates."""
    assert checked([grant("A",1,start,end)])["A"]["authorization_effective"] == label


def test_retraction_and_corrected_times():
    """Use publication order, retained actual times and the citation of each reversal."""
    start = notice("A",1,"WORK_START",actual_start_date_time=EARLY)
    stop = notice("A",2,"WORK_STOP","2025-01-24T09:00:00Z",actual_end_date_time=EARLY)
    undo_stop = notice("A",3,"WORK_STOP_REVERTED","2025-01-24T10:00:00Z")
    corrected = notice("A",4,"WORK_STOP","2025-01-24T11:00:00Z",actual_end_date_time="2025-01-24T07:55:00Z")
    undo_start = notice("A",5,"WORK_START_REVERTED",NOON)
    reported_early = notice("A",6,"WORK_START",NOON,actual_start_date_time=LATE)
    records = [undo_start,reported_early,corrected,undo_stop,stop,start]
    r = checked(records,"2025-01-24T10:00:00Z")["A"]
    assert (r["effective_work_status"],r["decisive_work_event"]) == ("in_progress","3:WORK_STOP_REVERTED")
    r = checked(records)["A"]
    assert (r["effective_work_status"],r["decisive_work_event"],r["actual_start_known"],r["actual_end_known"],r["alerts"]) == (
        "not_started","5:WORK_START_REVERTED","2025-01-24T08:00:00.000Z","2025-01-24T07:55:00.000Z","START_REPORTED_BUT_NOT_IN_PROGRESS")


def test_same_publication_and_citation_identity():
    """Share a number across types and order simultaneous publications by the full citation."""
    r = checked([notice("A",2,"WORK_START","2025-01-24T12:00:00.000Z",street_name="West",area_name="Area"),
                 notice("A",11,"WORK_STOP",NOON),
                 notice("A",2,"PERMIT_SUBMITTED",NOON),
                 notice("B",2,"PERMIT_SUBMITTED",NOON)])["A"]
    assert (r["events_known"], r["town"], r["street_name"], r["effective_work_status"]) == ("3","Area","West","in_progress")


def test_restriction_screen_and_aligned_evidence():
    """Keep aligned fields, open boundaries and only the latest notice per restriction."""
    def restriction(ref, n, kind="SECTION_58_IN_FORCE", authority="20", street="11", **body):
        return notice(ref,n,kind,highway_authority_swa_code=authority,usrn=street,**body)
    notices = [grant("P",1),restriction("R2",20,start_date=NOON,section_58_duration="two_years"),
        restriction("R1",10,end_date=NOON,section_58_extent="part_of_the_road"),
        restriction("R3",2), restriction("R3",3,"SECTION_58_CREATED"), restriction("R4",40,authority="2500"),
        restriction("R5",50,street="12"),restriction("R6",60,start_date=LATE),restriction("R7",70,end_date=EARLY),
        restriction("R8",80),restriction("R8",81,"SECTION_58_CLOSED")]
    r = checked(notices)["P"]
    assert (r["matching_in_force_notice_observed"], r["section58_references"], r["section58_decisive_events"],
            r["section58_extent"],r["section58_duration"]) == (
        "yes","R1;R2","10:SECTION_58_IN_FORCE;20:SECTION_58_IN_FORCE","part_of_the_road;",";two_years")


def test_restriction_changes_after_cutoff():
    """A later cancellation only matters once published."""
    active = notice("R",1,"SECTION_58_IN_FORCE",highway_authority_swa_code="20",usrn="11")
    closed = notice("R",2,"SECTION_58_CANCELLED",LATE)
    for cutoff, flag in [(NOON,"yes"),(LATE,"no")]:
        assert checked([grant("P",3),active,closed],cutoff)["P"]["matching_in_force_notice_observed"] == flag


def test_approval_identity_and_point_overlap():
    """A single shared instant counts, using identifiers on the approvals."""
    later = notice("A",9,"WORK_START",NOON,highway_authority_swa_code="2500",usrn="55",work_reference_number="B")
    incorrect_street = grant("A",1,street="44")
    alteration = grant("A",2,end=NOON)
    alteration.update(event_type="PERMIT_ALTERATION_GRANTED",event_time="2025-01-24T09:00:00Z")
    r = checked([later,incorrect_street,grant("B",3,start=NOON),alteration])["A"]
    assert (r["highway_authority_swa_code"],r["usrn"],r["coordination_count"],r["contact_permit"]) == ("2500","55","1","B")
    assert r["overlap_from"] == r["overlap_until"] == "2025-01-24T12:00:00.000Z"
    assert (r["own_approval_event"],r["contact_approval_event"]) == ("2:PERMIT_ALTERATION_GRANTED","3:PERMIT_GRANTED")


def test_rank_contacts_and_clip_remaining_period():
    """Break ties by latest ending and then lexical permit, after earliest remaining start."""
    records = [grant("M",1),grant("B",2),grant("C",3),grant("A",4,end="2025-01-24T14:00:00Z"),
               grant("AA",5,start="2025-01-24T13:00:00Z")]
    r=checked(records)["M"]
    assert (r["coordination_count"],r["contact_permit"],r["overlap_from"],r["overlap_until"],
            r["own_approval_event"],r["contact_approval_event"]) == (
                "4","B","2025-01-24T12:00:00.000Z","2025-01-24T16:00:00.000Z","1:PERMIT_GRANTED","2:PERMIT_GRANTED")


@pytest.mark.parametrize("alternative", [
    {"work":"M"}, {"work":""}, {"street":None}, {"authority":None}, {"street":"99"}, {"authority":"2500"},
    {"start":None}, {"end":None}, {"end":EARLY},
])
def test_contacts_need_all_approval_details(alternative):
    """Exclude same-work, unidentified, unbounded, other-street and elapsed appointments."""
    r = checked([grant("M",1),grant("B",2,**alternative)])["M"]
    assert [r[key] for key in verifier_ref.CSV_FIELDS[23:29]] == ["0","","","","",""]


@pytest.mark.parametrize("kind", ["WORK_STOP","PERMIT_CANCELLED","PERMIT_REVOKED","PERMIT_REFUSED"])
def test_ineligible_contact_after_decision(kind):
    """Exclude completed work or a peer whose grant no longer stands."""
    r=checked([grant("M",1),grant("B",2),notice("B",3,kind,NOON)])["M"]
    assert r["coordination_count"] == "0"


def test_utc_offset_normalisation_and_simultaneous_citation_ties():
    """Equivalent UTC offsets produce identical normalised output, and
    simultaneous publications order by the full citation alphabetically
    so the last citation prevails."""
    # Two publication‑time strings that parse to the same UTC instant
    # but are written with different offsets — output must be uniform.
    same_instant_a = notice("Z", 1, "PERMIT_GRANTED",
                            "2025-02-01T00:00:00.000+00:00",
                            highway_authority_swa_code="20", usrn="1",
                            proposed_start_date="2025-02-01T00:00:00.000+00:00",
                            proposed_end_date=None)
    same_instant_b = notice("Z", 1, "PERMIT_GRANTED",
                            "2025-02-01T01:00:00.000+01:00",  # 01:00+01:00 = 00:00Z
                            highway_authority_swa_code="20", usrn="1",
                            proposed_start_date="2025-02-01T01:00:00.000+01:00",
                            proposed_end_date=None)
    # Both events parse to identical UTC instants; output must be byte‑identical
    # per CSV-parsed comparison regardless of which input encoding is used.
    for records in ([same_instant_a], [same_instant_b]):
        r = checked(records, "2025-02-01T00:00:00Z")
        assert r["Z"]["proposed_start"] == "2025-02-01T00:00:00.000Z"
        assert r["Z"]["authorization_effective"] == "authorized"

    # Simultaneous publications: two events with the same event_time —
    # the alphabetically larger citation (2:WORK_STOP) prevails.
    tie_a = notice("T", 1, "WORK_START", NOON,
                   actual_start_date_time=EARLY,
                   highway_authority_swa_code="20", usrn="1")
    tie_b = notice("T", 2, "WORK_STOP", NOON,
                   actual_end_date_time=EARLY,
                   highway_authority_swa_code="20", usrn="1")
    r = checked([tie_a, tie_b], NOON)["T"]
    # 2:WORK_STOP sorts after 1:WORK_START → completed prevails
    assert r["effective_work_status"] == "completed"
    assert r["decisive_work_event"] == "2:WORK_STOP"
    assert r["actual_start_known"] == "2025-01-24T08:00:00.000Z"
    assert r["actual_end_known"] == "2025-01-24T08:00:00.000Z"


def test_replay_and_late_delivery():
    """An earlier event can arrive after cutover. Retries must not renumber references."""
    notices = [grant("P", 3), grant("P", 3), grant("Q", 3)]
    with restore(notices) as db:
        for delta in ([], [], [notice("P", 3, "PERMIT_CANCELLED", NOON),
                               notice("P", 2, "PERMIT_SUBMITTED", "2025-01-22T09:00:00Z"),
                               grant("S", 4), grant("S", 4)]):
            if delta:
                with session(db, "postgres") as cursor:
                    deliver(cursor, delta)
                notices.extend(delta)
            before = existing(db)
            migrate(db)
            verify_register(db, notices, before)
            same_rows(report(db, NOON), verifier_ref.answer(notices, NOON))


def test_live_register_after_insert():
    """Dispatch must see valid writes made independently of archive delivery."""
    events = [grant("P", 1), grant("Q", 2)]
    with restore(events) as db:
        migrate(db)
        later = notice("P", 3, "PERMIT_CANCELLED", NOON,
                       highway_authority_swa_code="20", usrn="11")
        with session(db, "analyst") as cursor:
            cursor.execute("""INSERT INTO registry.notice
                (object_type,object_reference,event_reference,event_type,event_time,object_data)
                VALUES (%s,%s,%s,%s,%s,%s)""", (*identity(later), NOON, Json(later["object_data"])))
        for cutoff in (EARLY, NOON):
            same_rows(report(db, cutoff), verifier_ref.answer(events + [later], cutoff))


def test_validated_entity_reference(real):
    """Confirm the foreign key from registry.notice to registry.entity is validated."""
    with session(real[0], "reader") as cursor:
        cursor.execute("""SELECT EXISTS (
            SELECT FROM pg_constraint fk
            WHERE fk.conrelid = 'registry.notice'::regclass AND fk.contype='f'
              AND fk.confrelid='registry.entity'::regclass AND fk.convalidated
              AND ARRAY(SELECT a.attname::text FROM pg_attribute a
                  WHERE a.attrelid=fk.conrelid AND a.attnum=ANY(fk.conkey)
                  ORDER BY a.attname) = ARRAY['object_reference','object_type'])""")
        assert cursor.fetchone()[0]


@pytest.mark.parametrize("defect", ["duplicate", "orphan", "object_type", "object_reference",
                                    "event_reference", "event_type", "event_time", "object_data"])
def test_bad_writes_are_rejected(defect):
    """Ensure that invalid insert attempts into registry.notice raise integrity errors."""
    original = grant("valid", 7)
    with restore([original]) as db:
        migrate(db)
        bad = original.copy()
        if defect != "duplicate":
            bad["event_reference"] = 8
            if defect == "orphan":
                bad["object_reference"] = "missing"
            else:
                bad[defect] = None
        body = Json(bad["object_data"]) if bad["object_data"] is not None else None
        with pytest.raises(psycopg2.IntegrityError):
            with session(db, "analyst") as cursor:
                cursor.execute("""INSERT INTO registry.notice
                    (object_type,object_reference,event_reference,event_type,event_time,object_data)
                    VALUES (%s,%s,%s,%s,%s,%s)""", (*identity(bad), bad["event_time"], body))


def test_caller_can_roll_back_repair():
    """Verify that the migration runs in a single transaction that can be rolled back."""
    with restore([grant("A", 99)]) as db:
        before = existing(db)
        with closing(psycopg2.connect(dbname=db, user="analyst")) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT txid_current()")
                transaction = cursor.fetchone()
                cursor.execute(MIGRATION.read_text())
                cursor.execute("SELECT txid_current()")
                assert cursor.fetchone() == transaction
            connection.rollback()
        assert existing(db) == before
