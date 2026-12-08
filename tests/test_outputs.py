"""Check the submitted handover and new queries against private source-derived answers."""
import csv
from pathlib import Path
import json
import os
import pwd
import subprocess
import tempfile

import pytest

import verifier_ref

DATA = Path("/app/environment/data")
SUBMITTED = Path("/app/output/reconciliation.csv")
CLI = "/app/reconcile.py"
NOON = "2025-01-24T12:00:00Z"
EARLY = "2025-01-24T08:00:00Z"
LATE = "2025-01-24T16:00:00Z"
ANALYST = pwd.getpwnam("analyst")


def table(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f, strict=True)
        header = next(reader, None)
        assert header == verifier_ref.CSV_FIELDS, f"Unexpected header in {path.name}"
        rows = []
        for number, row in enumerate(reader, start=2):
            assert len(row) == len(header), f"Wrong width at record {number}"
            rows.append(row)
    return rows


def same_rows(actual, expected):
    assert len(actual) == len(expected), f"Expected {len(expected)} rows, got {len(actual)}"
    for number, (found, wanted) in enumerate(zip(actual, expected), start=2):
        for field, got, correct in zip(verifier_ref.CSV_FIELDS, found, wanted):
            assert got == correct, f"Record {number}, permit {wanted[0]}, {field}: expected {correct!r}, got {got!r}"


def answer(data, cutoff):
    with tempfile.TemporaryDirectory() as private:
        path = Path(private, "expected.csv")
        verifier_ref.run(data, cutoff, path)
        return table(path)


def run_cli(data, cutoff):
    with tempfile.TemporaryDirectory() as dest:
        os.chown(dest, ANALYST.pw_uid, ANALYST.pw_gid)
        path = Path(dest, "new", "report.csv")
        result = subprocess.run(
            ["/usr/bin/python3", "-I", CLI, str(data), cutoff, str(path)],
            cwd=dest, user=ANALYST.pw_uid, group=ANALYST.pw_gid, extra_groups=[],
            env={"PATH": "/usr/bin:/bin", "HOME": ANALYST.pw_dir, "LANG": "C.UTF-8"},
            capture_output=True, text=True, timeout=120,
        )
        assert result.returncode == 0, result.stderr[-1500:]
        return table(path)


@pytest.fixture(scope="module")
def noon_answer():
    return answer(DATA, NOON)


def test_submitted_handover(noon_answer):
    """Check the collected artifact directly against the notices at noon."""
    same_rows(table(SUBMITTED), noon_answer)


@pytest.mark.parametrize("cutoff", [NOON, "2025-01-01T00:00:00Z", "2025-01-10T07:17:00Z", "2025-01-31T23:59:59.999Z"])
def test_queries_on_real_notices(cutoff, noon_answer):
    """Check all fields and publication cutoffs across both archive months."""
    expected = noon_answer if cutoff == NOON else answer(DATA, cutoff)
    same_rows(run_cli(DATA, cutoff), expected)


def notice(ref, number, kind, published=EARLY, **body):
    stream = "SECTION_58" if kind.startswith("SECTION_58_") else "PERMIT"
    if stream == "SECTION_58":
        body["section_58_reference_number"] = ref
    else:
        body["permit_reference_number"] = ref
    return dict(object_reference=ref, event_reference=number, event_type=kind,
                event_time=published, object_type=stream, object_data=body, version=1)


def checked(notices, cutoff=NOON):
    """Compare both implementations, then expose candidate records for literal assertions."""
    with tempfile.TemporaryDirectory() as source:
        os.chmod(source, 0o755)
        Path(source, "handover.csv").write_bytes((DATA / "handover.csv").read_bytes())
        by_month = {}
        for n in notices:
            month = n["event_time"][:7].replace("-", "_")
            by_month.setdefault((n["object_type"], month), []).append(n)
        for (stream, month), entries in by_month.items():
            prefix = "permits" if stream == "PERMIT" else "section58"
            Path(source, f"{prefix}_{month}.jsonl").write_text(
                "\n".join(json.dumps(n) for n in entries), encoding="utf-8")
        expected = answer(source, cutoff)
        actual = run_cli(source, cutoff)
    same_rows(actual, expected)
    return {r[0]: dict(zip(verifier_ref.CSV_FIELDS, r)) for r in actual}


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


PRIOR = "2025-01-23T12:00:00Z"


def meeting(street, left, right, left_work, right_work, start=NOON, end=LATE, published=EARLY):
    """Put two permits on a street while permitting works to recur elsewhere."""
    records = [
        grant(left, ord(left), start, end, street, work=left_work),
        grant(right, ord(right), start, end, street, work=right_work),
    ]
    for record in records:
        record["event_time"] = published
    return records


def partners(rows, column):
    return {ref: row[column] for ref, row in rows.items() if row[column]}


def test_global_capacity_and_previous_pair_can_be_displaced():
    """Two calls outrank keeping one longer call even across three streets."""
    central = meeting("101","A","B","w1","w2",published=PRIOR)
    outer = (meeting("102","C","D","w1","w3",end=NOON)
             + meeting("103","E","F","w2","w4",end=NOON))
    rows = checked(list(reversed(central + outer)))
    assert partners(rows,"previous_partner") == {"A":"B","B":"A"}
    assert partners(rows,"booked_partner") == {"C":"D","D":"C","E":"F","F":"E"}
    assert rows["A"]["contact_permit"] == "B"
    assert rows["A"]["booked_approval_event"] == rows["A"]["partner_approval_event"] == ""
    assert rows["D"]["booked_approval_event"] == "68:PERMIT_GRANTED"
    assert rows["D"]["partner_approval_event"] == "67:PERMIT_GRANTED"


def test_keep_exact_permit_pair_ahead_of_duration_and_alphabet():
    """A new phase of the same work cannot inherit the old permit's priority."""
    old = meeting("1","P","Z","main","crew",end="2025-01-24T12:01:00Z",published=PRIOR)
    alternative = grant("A",171,NOON,LATE,"1",work="crew")
    # Extend the main permit only. Its old partner retains its one-minute window.
    change = grant("P",172,NOON,LATE,"1",work="main")
    change.update(event_type="PERMIT_ALTERATION_GRANTED",event_time=NOON)
    rows = checked([alternative,change,*old])
    assert rows["P"]["contact_permit"] == "A"
    assert partners(rows,"booked_partner") == partners(rows,"previous_partner") == {"P":"Z","Z":"P"}
    assert rows["Z"]["partner_approval_event"] == "172:PERMIT_ALTERATION_GRANTED"


@pytest.mark.parametrize("last_end,winner", [
    ("2025-01-24T13:59:59.999Z","cross"),
    ("2025-01-24T14:00:00.000Z","straight"),
    ("2025-01-24T14:00:00.001Z","straight"),
])
def test_total_overlap_then_sorted_pair_list(last_end, winner):
    """Compare complete plans including a one-millisecond swing and an exact tie."""
    records = (meeting("1","A","B","1","2",end="2025-01-24T16:00:00Z")
               + meeting("2","C","D","3","4",end=last_end)
               + meeting("3","E","F","1","3",end="2025-01-24T15:00:00Z")
               + meeting("4","G","H","2","4",end="2025-01-24T15:00:00Z"))
    rows = checked(records[::2] + records[1::2])
    straight = {"A":"B","B":"A","C":"D","D":"C"}
    cross = {"E":"F","F":"E","G":"H","H":"G"}
    assert partners(rows,"booked_partner") == (straight if winner == "straight" else cross)
    assert partners(rows,"previous_partner") == {}


def test_previous_handover_uses_its_own_clock_and_notices():
    """An elapsed overlap and a retroactively dated finish belong to different handovers."""
    previous = meeting("8","K","L","w1","w2",start=PRIOR,end=PRIOR,published=PRIOR)
    late_stop = notice("L",77,"WORK_STOP",EARLY,actual_end_date_time="2025-01-23T11:00:00Z")
    future = meeting("9","M","N","w1","w3",published=NOON)
    rows = checked(previous+[late_stop]+future)
    assert partners(rows,"previous_partner") == {"K":"L","L":"K"}
    assert partners(rows,"booked_partner") == {"M":"N","N":"M"}
    assert rows["K"]["coordination_count"] == "0"


def test_baseline_does_not_inherit_from_two_days_ago():
    """The previous plan uses its own duration and alphabetical priorities."""
    earlier = "2025-01-22T12:00:00Z"
    short = meeting("3","Q","Z","w1","w2",end="2025-01-24T13:00:00Z",published=earlier)
    long = meeting("7","A","B","w1","w3",published=PRIOR)
    rows = checked(short+long)
    assert partners(rows,"previous_partner") == {"A":"B","B":"A"}
    assert partners(rows,"booked_partner") == {"A":"B","B":"A"}


def test_retention_compares_number_of_pairs_before_total_duration():
    """Prefer two retained calls to one, even when the replacement would last longer."""
    old = meeting("3","A","B","w1","w2",end=NOON,published=PRIOR)
    old += meeting("4","C","D","w3","w4",end=NOON,published=PRIOR)
    extra = meeting("7","E","F","w3","w5")
    rows = checked(old+extra)
    assert partners(rows,"booked_partner") == {"A":"B","B":"A","C":"D","D":"C"}


def test_work_can_appear_on_either_side_of_an_odd_cycle():
    """One outside appointment forces the only full booking in a triangle."""
    records = (meeting("5","A","B","red","blue")
               + meeting("6","C","D","blue","gold")
               + meeting("7","E","F","gold","red")
               + meeting("8","G","H","neutral","red",end=NOON))
    rows = checked(records)
    assert partners(rows,"booked_partner") == {"C":"D","D":"C","G":"H","H":"G"}


def booking_pairs(rows, column):
    return {(ref, row[column]) for ref, row in rows.items() if row[column] and ref < row[column]}


@pytest.mark.parametrize("isolated", [False, True])
def test_resilience_before_retention_and_later_loss_ratings(isolated):
    """A preferred old pair must give way when another schedule absorbs losses better."""
    # Works form the path 1-2-3-4-5. The two outer edges have a one-pair repair for either loss.
    data = (meeting("11","A","B","1","2",published=PRIOR)
            + meeting("12","C","D","2","3")
            + meeting("13","E","F","3","4",published=PRIOR)
            + meeting("14","G","H","4","5",end=NOON))
    extra = {("X","Y")} if isolated else set()
    if isolated:
        # An unavoidable loss is now the worst for *every* primary schedule.
        data += meeting("15","X","Y","x","y")
    rows = checked(data[::-1])
    assert booking_pairs(rows,"previous_partner") == {("A","B"),("E","F")}
    assert booking_pairs(rows,"booked_partner") == {("A","B"),("G","H")} | extra
    failed = ("X","Y") if isolated else ("A","B")
    assert {(r["failed_first"],r["failed_second"]) for r in rows.values()} == {failed}
    expected = {("A","B"),("G","H")} if isolated else {("C","D"),("G","H")}
    assert booking_pairs(rows,"recovery_partner") == expected
    assert rows["A"]["own_loss_added"] == "C/D" and rows["H"]["own_loss_added"] == "E/F"
    if isolated:
        assert rows["X"]["own_loss_removed"] == "X/Y" and rows["X"]["own_loss_added"] == ""


def test_ratings_and_failure_are_global_not_local():
    """A failed square edge moves two calls, whereas the smaller group moves one."""
    data = (meeting("1","A","B","w","x")+meeting("2","C","D","w","x")
            +meeting("3","E","F","1","2")+meeting("4","G","H","3","4")
            +meeting("5","I","J","1","3")+meeting("6","K","L","2","4"))
    rows=checked(data)
    assert booking_pairs(rows,"booked_partner")=={("A","B"),("E","F"),("G","H")}
    assert {(r["failed_first"],r["failed_second"]) for r in rows.values()} == {("E","F")}
    assert booking_pairs(rows,"recovery_partner")=={("A","B"),("I","J"),("K","L")}
    assert (rows["E"]["own_loss_removed"], rows["F"]["own_loss_added"]) == ("E/F;G/H", "I/J;K/L")
    assert (rows["A"]["own_loss_removed"], rows["B"]["own_loss_added"]) == ("A/B", "C/D")
    assert rows["I"]["own_loss_removed"] == rows["I"]["own_loss_added"] == ""
    assert rows["J"]["recovery_approval_event"] == "74:PERMIT_GRANTED"
    assert rows["J"]["recovery_partner_event"] == "73:PERMIT_GRANTED"
    assert not any(rows["E"][key] for key in ("recovery_partner","recovery_approval_event","recovery_partner_event"))


@pytest.mark.parametrize("b_end,c_end,winner", [
    (LATE,LATE,"B"), (NOON,LATE,"C")
])
def test_loss_bans_only_the_permit_pair_and_recovery_breaks_ties(b_end,c_end,winner):
    """Other phases of the same work remain bookable; use duration then pair order."""
    data=meeting("2","A","Z","left","right",published=PRIOR)
    data += [grant("B",502,NOON,b_end,"2",work="right"),grant("C",503,NOON,c_end,"2",work="right")]
    rows=checked(data)
    assert booking_pairs(rows,"booked_partner") == {("A","Z")}
    assert booking_pairs(rows,"recovery_partner") == {("A",winner)}
    assert rows["A"]["failed_first"] == "A" and rows["A"]["failed_second"] == "Z"


def test_no_calls_no_failure_fields():
    """An announced but isolated permit has no cancellation to report."""
    row=checked([grant("Q",1)])["Q"]
    assert all(row[col]=="" for col in verifier_ref.CSV_FIELDS[33:])


def test_many_streets_share_one_cancellation_scenario():
    """All groups except the critical one keep their primary bookings."""
    data=[]
    for group in range(24):
        tag = f"S{group:02}"
        for i,(a,b) in enumerate(((0,1),(2,3),(0,2),(1,3))):
            for side,work in enumerate((a,b)):
                data.append(grant(f"{tag}-{i}{side}", 1000*group+10*i+side,
                                  street=f"{tag}/{i}", work=f"{tag}-work-{work}"))
    rows=checked(data[::2]+data[1::2])
    primary=booking_pairs(rows,"booked_partner")
    recovery=booking_pairs(rows,"recovery_partner")
    assert len(primary)==len(recovery)==48
    assert {(r["failed_first"],r["failed_second"]) for r in rows.values()} == {("S00-00","S00-01")}
    assert primary-recovery == {("S00-00","S00-01"),("S00-10","S00-11")}
    assert recovery-primary == {("S00-20","S00-21"),("S00-30","S00-31")}


def test_real_street_handover_changes_partners_after_a_loss():
    """Audit a Street Manager street where another permit actually takes the missed call."""
    notices = []
    for path in DATA.glob("permits*.jsonl"):
        with path.open(encoding="utf-8") as source:
            notices.extend(json.loads(line) for line in source if line.strip())
    refs = {n["object_reference"] for n in notices if str(n["object_data"].get("usrn")) == "35831679"}
    street_history = [n for n in notices if n["object_reference"] in refs]
    rows = checked(street_history)
    original = booking_pairs(rows, "booked_partner")
    assert original, "The real-street fixture should contain bookings at noon"
    for ref, row in rows.items():
        if not row["booked_partner"]:
            continue
        disputed = row["booked_approval_event"]
        remaining = [n for n in street_history if n["object_reference"] != ref
                     or f"{n['event_reference']}:{n['event_type']}" != disputed]
        # Physically remove the disputed documents, then independently replay the handover.
        replay = checked(remaining)
        revised_pairs = booking_pairs(replay, "booked_partner")
        revised = replay.get(ref, {})
        assert row["audit_previous_partner"] == revised.get("previous_partner", "")
        assert row["audit_partner"] == revised.get("booked_partner", "")
        assert row["audit_approval_event"] == revised.get("booked_approval_event", "")
        assert row["audit_partner_event"] == revised.get("partner_approval_event", "")
        assert row["audit_removed"] == ";".join("/".join(pair) for pair in sorted(original - revised_pairs))
        assert row["audit_added"] == ";".join("/".join(pair) for pair in sorted(revised_pairs - original))


def test_second_worst_rating_breaks_a_tie_inside_one_group():
    """Yesterday's three pairs lose to a roster with the same worst but better later outcomes."""
    graph = [(0,4),(0,5),(1,2),(1,3),(1,5),(2,3),(2,4),(3,5)]
    records = []
    for i,(a,b) in enumerate(graph):
        records += meeting(str(100+i), chr(65+2*i), chr(66+2*i),
                           f"work-{a}", f"work-{b}", published=PRIOR if i in (1,3,6) else EARLY)
    rows = checked(records[::-1])
    assert booking_pairs(rows,"previous_partner") == {("C","D"),("G","H"),("M","N")}
    assert booking_pairs(rows,"booked_partner") == {("A","B"),("E","F"),("O","P")}
    survivors = []
    for ref in ("A","E","O"):
        removed = rows[ref]["own_loss_removed"].split(";")
        added = rows[ref]["own_loss_added"].split(";")
        assert len(removed) == len(added)
        survivors.append(3-len(removed))
    assert sorted(survivors) == [0,1,1]


# ── records‑dispute audit tests ────────────────────────────────────────────




def test_disputed_approval_changes_yesterdays_tiebreak_today():
    """Withdrawing an approval changes the prior-day tie-break while preserving today's pool."""
    first = "2025-01-22T12:00:00Z"
    later = "2025-01-23T09:00:00Z"
    b_end = "2025-01-24T13:00:00Z"
    c_end = "2025-01-24T14:00:00Z"
    backup = grant("A", 10, NOON, LATE, work="left")
    correction = grant("A", 20, PRIOR, LATE, work="left")
    b = grant("B", 30, PRIOR, b_end, work="right")
    c = grant("C", 20, NOON, c_end, work="right")
    for item in (backup, b, c):
        item["event_time"] = first
    correction["event_time"] = later
    rows = checked([c, correction, b, backup, correction])
    a = rows["A"]
    assert (a["previous_partner"], a["booked_partner"]) == ("B", "B")
    assert (a["audit_previous_partner"], a["audit_partner"]) == ("C", "C")
    assert (a["audit_approval_event"], a["audit_partner_event"]) == ("10:PERMIT_GRANTED", "20:PERMIT_GRANTED")
    assert (a["audit_removed"], a["audit_added"]) == ("A/B", "A/C")
    assert all(value == "" for key, value in rows["C"].items() if key.startswith("audit_"))

def test_dispute_changes_citations_without_changing_the_booking():
    """A retained booking needs fresh evidence even when its pair list stays the same."""
    first = grant("P", 11, work="one")
    change = grant("P", 12, work="one")
    change.update(event_type="PERMIT_ALTERATION_GRANTED", event_time=NOON)
    other = grant("Q", 20, work="two")
    late = notice("P", 21, "PERMIT_CANCELLED", LATE)
    rows = checked([late, change, other, first, change])
    assert rows["P"]["booked_approval_event"] == "12:PERMIT_ALTERATION_GRANTED"
    assert (rows["P"]["audit_partner"], rows["P"]["audit_approval_event"],
            rows["P"]["audit_partner_event"]) == ("Q", "11:PERMIT_GRANTED", "20:PERMIT_GRANTED")
    assert (rows["P"]["audit_removed"], rows["P"]["audit_added"]) == ("", "")
    assert (rows["Q"]["audit_partner"], rows["Q"]["audit_removed"], rows["Q"]["audit_added"]) == ("", "P/Q", "")


def test_dispute_exposes_cancellation_and_releases_work_on_another_street():
    """A reinstatement under dispute reveals a cancellation and frees a work on a second street."""
    records = [grant("A", 1, street="1", work="shared"), grant("B", 2, street="1", work="blue"),
               grant("C", 3, street="2", work="shared"), grant("D", 4, street="2", work="green"),
               notice("A", 5, "PERMIT_CANCELLED", "2025-01-24T09:00:00Z")]
    restored = grant("A", 6, street="1", work="shared")
    restored["event_time"] = NOON
    rows = checked([restored, *records])
    assert booking_pairs(rows, "booked_partner") == {("A", "B")}
    assert (rows["A"]["audit_partner"], rows["A"]["audit_approval_event"]) == ("", "")
    assert (rows["A"]["audit_removed"], rows["A"]["audit_added"]) == ("A/B", "C/D")
    assert all(v == "" for k, v in rows["C"].items() if k.startswith("audit_"))


def test_dispute_reopens_a_different_street_under_the_prior_approval():
    """The preceding approval returns a permit to a street absent from its current bookings."""
    old = grant("A", 1, street="8", work="old-work")
    moved = grant("A", 2, street="9", work="new-work")
    moved.update(event_type="PERMIT_ALTERATION_GRANTED", event_time=NOON)
    rows = checked([moved, grant("B", 3, street="9"), old, grant("C", 4, street="8")])
    assert rows["A"]["booked_partner"] == "B"
    assert (rows["A"]["audit_partner"], rows["A"]["audit_approval_event"],
            rows["A"]["audit_partner_event"]) == ("C", "1:PERMIT_GRANTED", "4:PERMIT_GRANTED")
    assert (rows["A"]["audit_removed"], rows["A"]["audit_added"]) == ("A/B", "A/C")


def test_follow_the_document_even_when_the_booking_survives():
    """A restored approval can itself be challenged; a peer may own the same citation."""
    first = grant("A", 1)
    middle = grant("A", 2)
    newest = grant("A", 3)
    middle["event_time"] = "2025-01-24T09:00:00Z"
    newest["event_time"] = NOON
    peer = grant("B", 2)
    late = notice("A", 8, "PERMIT_CANCELLED", LATE)
    rows = checked([newest, middle, peer, first, newest, late, middle])
    a = rows["A"]
    assert (a["second_permit"], a["second_approval"]) == ("A", "2:PERMIT_GRANTED")
    assert (a["joint_partner"], a["joint_approval_event"], a["joint_partner_event"]) == (
        "B", "1:PERMIT_GRANTED", "2:PERMIT_GRANTED")
    assert a["joint_only_removed"] == a["joint_only_added"] == ""
    assert all(rows["B"][col] == "" for col in verifier_ref.CSV_FIELDS[-7:])


@pytest.mark.parametrize("edges,hours,anchor,second,removed,added", [
    # Removing the reserve approval alone changes the original roster's resilience.
    ([(2,3),(4,5),(2,6),(4,6),(3,4),(2,5),(3,5),(0,6),(1,2),(1,5)],
     [1,1,1,2,1,1,3,2,1,3], "O", "G", "", "E/F"),
    # A joint-only loss takes priority over the alphabetical tie-break.
    ([(0,3),(3,5),(5,6),(2,4),(0,1),(1,3),(0,5),(0,2),(4,6),(1,4)],
     [1,2,2,3,2,3,2,2,3,1], "G", "Q", "K/L", "S/T"),
    # Neither option has joint-only losses. The smaller surviving roster wins.
    ([(0,3),(1,4),(3,4),(0,1),(2,4)], [1,3,3,1,3], "A", "G", "", ""),
    # Equal losses and roster sizes leave the joint-only addition decisive.
    ([(1,4),(3,4),(0,2),(1,2),(1,3),(0,1),(0,3)], [3,3,2,3,1,3,1], "G", "E", "", "K/L"),
], ids=["second-alone", "joint-loss", "surviving-calls", "joint-addition"])
def test_rank_followup_challenges_across_streets(edges, hours, anchor, second, removed, added):
    """Compare competing reserve documents from different streets against both single disputes."""
    notices = []
    for i, ((left, right), duration) in enumerate(zip(edges, hours)):
        end = f"2025-01-24T{12+duration:02d}:00:00Z"
        notices.extend(meeting(str(800+i), chr(65+2*i), chr(66+2*i),
                               str(left), str(right), end=end))
    row = checked(notices[::-1])[anchor]
    assert (row["second_permit"], row["second_approval"]) == (second, f"{ord(second)}:PERMIT_GRANTED")
    assert (row["joint_only_removed"], row["joint_only_added"]) == (removed, added)


def test_blank_form_contains_only_the_declared_columns():
    """The clerk's blank form supplies the header for real, empty and alternate inputs."""
    assert table(DATA / "handover.csv") == []
