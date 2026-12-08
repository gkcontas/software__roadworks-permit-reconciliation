#!/usr/bin/env python3
"""
Roadworks Permit Reconciliation — UTF‑8 CSV handover at a UTC cutoff from
DfT Street Manager permit and Section 58 notification files.

Usage: python3 reconcile.py <data_dir> <cutoff_iso> [output.csv]
"""

import sys
import json
import csv
import os
from datetime import datetime, timezone, timedelta
from collections import defaultdict
from itertools import combinations
from functools import lru_cache
from typing import NamedTuple


AUTHORITY_LABEL = {
    '20':   'Transport for London',
    '2500': 'Lincolnshire County Council',
    '2600': 'Norfolk County Council',
}

CSV_FIELDS = (
    'permit_reference_number highway_authority_swa_code highway_authority usrn '
    'street_name town work_category authorization_state authorization_effective '
    'effective_work_status matching_in_force_notice_observed section58_extent '
    'section58_duration section58_references section58_decisive_events '
    'decisive_auth_event decisive_work_event alerts proposed_start proposed_end '
    'actual_start_known actual_end_known events_known coordination_count '
    'contact_permit overlap_from overlap_until own_approval_event '
    'contact_approval_event previous_partner booked_partner '
    'booked_approval_event partner_approval_event failed_first failed_second '
    'recovery_partner recovery_approval_event recovery_partner_event own_loss_removed own_loss_added '
    'audit_previous_partner audit_partner audit_approval_event audit_partner_event audit_removed audit_added second_permit second_approval joint_partner joint_approval_event joint_partner_event joint_only_removed joint_only_added'
).split()


# ── helpers ───────────────────────────────────────────────────────────────────


def parse_dt(s):
    if s is None or s == '':
        return None
    return datetime.fromisoformat(s.replace('Z', '+00:00')).astimezone(timezone.utc)


def fmt_ts(ts_str):
    if not ts_str:
        return ''
    dt = parse_dt(ts_str)
    if dt is None:
        return ts_str
    return dt.isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def dt_to_ts(dt):
    if dt is None:
        return ''
    return dt.isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def evidence_key(event):
    er = event.get('event_reference', '?')
    et = event.get('event_type', '?')
    return f'{er}:{et}'


def load_jsonl(path):
    entries = []
    with open(path, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return entries


def _town(obj_data):
    return obj_data.get('town') or obj_data.get('area_name') or ''


# ── Section 58 ───────────────────────────────────────────────────────────────


def build_s58_map(s58_entries, cutoff_dt):
    """Return dict: (swa_code, USRN) -> list of in‑force dicts sorted by ref."""

    by_ref = defaultdict(list)
    for e in s58_entries:
        by_ref[e['object_reference']].append(e)

    s58_map = defaultdict(list)

    for ref, events in by_ref.items():
        events.sort(key=lambda x: (parse_dt(x['event_time']), evidence_key(x)))

        in_force = False
        current_od = None
        decisive_ev = None

        for ev in events:
            et = parse_dt(ev['event_time'])
            if et is None or et > cutoff_dt:
                continue
            etype = ev.get('event_type', '')
            if etype == 'SECTION_58_IN_FORCE':
                in_force = True
                current_od = ev['object_data']
                decisive_ev = ev
            else:
                in_force = False
                current_od = None
                decisive_ev = None

        if in_force and current_od and decisive_ev:
            sd = parse_dt(current_od.get('start_date'))
            ed = parse_dt(current_od.get('end_date'))
            ok = True
            if sd and cutoff_dt < sd:
                ok = False
            if ed and cutoff_dt > ed:
                ok = False
            if ok:
                swa = str(current_od.get('highway_authority_swa_code') or '')
                usrn = str(current_od.get('usrn') or '')
                if swa and usrn:
                    s58_map[(swa, usrn)].append({
                        'ref': ref,
                        'extent': current_od.get('section_58_extent') or '',
                        'duration': current_od.get('section_58_duration') or '',
                        'decisive_event': evidence_key(decisive_ev),
                    })

    for k in s58_map:
        s58_map[k].sort(key=lambda x: x['ref'])
    return s58_map


# ── single‑permit reconciliation ─────────────────────────────────────────────


def reconcile_one(events, cutoff_dt, s58_map):
    events.sort(key=lambda x: (parse_dt(x['event_time']), evidence_key(x)))

    known = []
    seen = set()
    for e in events:
        et = parse_dt(e['event_time'])
        cite = evidence_key(e)
        if et is not None and et <= cutoff_dt and cite not in seen:
            seen.add(cite)
            known.append(e)

    if not known:
        return None

    n_known = len(known)
    latest = known[-1]
    lod = latest['object_data']

    permit_ref = latest['object_reference']
    swa = str(lod.get('highway_authority_swa_code') or '')
    usrn = str(lod.get('usrn') or '')
    street_name = lod.get('street_name') or ''
    town = _town(lod)
    work_category = lod.get('work_category') or ''
    highway_authority = AUTHORITY_LABEL.get(swa, lod.get('highway_authority') or '')

    auth_state = 'no_event'
    decisive_auth_event = ''
    grant_start = ''
    grant_end = ''

    approval_swa = ''
    approval_usrn = ''
    approval_work_ref = ''

    request_start = ''
    request_end = ''

    work_state = 'not_started'
    decisive_work_event = ''

    actual_start_known = ''
    actual_end_known = ''

    for ev in known:
        etype = ev['event_type']
        od = ev['object_data']

        ast = od.get('actual_start_date_time')
        if ast:
            adt = parse_dt(ast)
            if adt and adt <= cutoff_dt:
                actual_start_known = ast
        aet = od.get('actual_end_date_time')
        if aet:
            aedt = parse_dt(aet)
            if aedt and aedt <= cutoff_dt:
                actual_end_known = aet

        if etype in ('PERMIT_GRANTED', 'PERMIT_ALTERATION_GRANTED'):
            auth_state = 'granted'
            decisive_auth_event = evidence_key(ev)
            grant_start = od.get('proposed_start_date') or ''
            grant_end = od.get('proposed_end_date') or ''
            approval_swa = str(od.get('highway_authority_swa_code') or '')
            approval_usrn = str(od.get('usrn') or '')
            approval_work_ref = od.get('work_reference_number') or ''
        elif etype == 'PERMIT_REFUSED':
            auth_state = 'refused'
            decisive_auth_event = evidence_key(ev)
        elif etype == 'PERMIT_CANCELLED':
            auth_state = 'cancelled'
            decisive_auth_event = evidence_key(ev)
        elif etype == 'PERMIT_REVOKED':
            auth_state = 'revoked'
            decisive_auth_event = evidence_key(ev)
        elif etype == 'PERMIT_SUBMITTED':
            request_start = od.get('proposed_start_date') or ''
            request_end = od.get('proposed_end_date') or ''
            if auth_state not in ('granted', 'refused', 'cancelled', 'revoked'):
                auth_state = 'submitted'
                decisive_auth_event = evidence_key(ev)

        if etype == 'WORK_START':
            actual = parse_dt(od.get('actual_start_date_time'))
            if actual is not None:
                if actual <= cutoff_dt:
                    work_state = 'in_progress'
                    decisive_work_event = evidence_key(ev)
            else:
                work_state = 'in_progress'
                decisive_work_event = evidence_key(ev)
        elif etype == 'WORK_STOP':
            actual = parse_dt(od.get('actual_end_date_time'))
            if actual is not None:
                if actual <= cutoff_dt:
                    work_state = 'completed'
                    decisive_work_event = evidence_key(ev)
            else:
                work_state = 'completed'
                decisive_work_event = evidence_key(ev)
        elif etype == 'WORK_START_REVERTED':
            work_state = 'not_started'
            decisive_work_event = evidence_key(ev)
        elif etype == 'WORK_STOP_REVERTED':
            work_state = 'in_progress'
            decisive_work_event = evidence_key(ev)

    auth_eff = _auth_effective(auth_state, grant_start, grant_end,
                                request_start, request_end, cutoff_dt)

    alerts = []
    if work_state == 'not_started' and actual_start_known:
        adt = parse_dt(actual_start_known)
        if adt and adt <= cutoff_dt:
            alerts.append('START_REPORTED_BUT_NOT_IN_PROGRESS')
    if work_state != 'not_started' and auth_state in ('cancelled', 'refused'):
        alerts.append('WORK_ON_INVALID_PERMIT')
    if work_state == 'in_progress' and auth_state != 'granted':
        alerts.append('WORK_WITHOUT_GRANTED_PERMIT')
    alerts.sort()

    s58_key = (swa, usrn)
    s58_entries = s58_map.get(s58_key, [])
    s58_observed = 'yes' if s58_entries else 'no'

    return {
        'permit_reference_number': permit_ref,
        'highway_authority_swa_code': swa,
        'highway_authority': highway_authority,
        'usrn': usrn,
        'street_name': street_name,
        'town': town,
        'work_category': work_category,
        'authorization_state': auth_state,
        'authorization_effective': auth_eff,
        'effective_work_status': work_state,
        'matching_in_force_notice_observed': s58_observed,
        'section58_extent': ';'.join(e['extent'] for e in s58_entries),
        'section58_duration': ';'.join(e['duration'] for e in s58_entries),
        'section58_references': ';'.join(e['ref'] for e in s58_entries),
        'section58_decisive_events': ';'.join(e['decisive_event'] for e in s58_entries),
        'decisive_auth_event': decisive_auth_event,
        'decisive_work_event': decisive_work_event,
        'alerts': ';'.join(alerts),
        'proposed_start': fmt_ts(grant_start),
        'proposed_end': fmt_ts(grant_end),
        'actual_start_known': fmt_ts(actual_start_known),
        'actual_end_known': fmt_ts(actual_end_known),
        'events_known': n_known,
        '_grant_start_raw': grant_start,
        '_grant_end_raw': grant_end,
        '_approval_swa': approval_swa,
        '_approval_usrn': approval_usrn,
        '_approval_work_ref': approval_work_ref,
        'coordination_count': 0,
        'contact_permit': '',
        'overlap_from': '',
        'overlap_until': '',
        'own_approval_event': '',
        'contact_approval_event': '',
        'previous_partner': '',
        'booked_partner': '',
        'booked_approval_event': '',
        'partner_approval_event': '',
        'audit_previous_partner': '',
        'audit_partner': '',
        'audit_approval_event': '',
        'audit_partner_event': '',
        'audit_removed': '',
        'audit_added': '',
    }


def _auth_effective(auth_state, grant_s, grant_e, request_s, request_e, cutoff_dt):
    def _cl(start_str, end_str, before, during, after):
        ps = parse_dt(start_str)
        pe = parse_dt(end_str)
        if ps and cutoff_dt < ps:
            return before
        if pe and cutoff_dt > pe:
            return after
        return during

    if auth_state == 'granted':
        return _cl(grant_s, grant_e,
                   'granted_not_yet_valid', 'authorized', 'granted_expired')
    elif auth_state == 'submitted':
        return _cl(request_s, request_e,
                   'pending_future', 'pending', 'pending_expired')
    elif auth_state == 'cancelled':
        return 'cancelled'
    elif auth_state == 'revoked':
        return 'revoked'
    elif auth_state == 'refused':
        return 'refused'
    elif auth_state == 'no_event':
        return 'no_event'
    return 'unknown'


# ── coordination (local contact) ──────────────────────────────────────────────


class Appointment(NamedTuple):
    permits: tuple
    works: tuple
    approvals: tuple
    start: datetime
    end: datetime


def eligible_calls(rows, cutoff):
    streets = defaultdict(list)
    for row in rows:
        if row['authorization_state'] != 'granted' or row['effective_work_status'] == 'completed':
            continue
        authority, street, work = (row['_approval_swa'], row['_approval_usrn'], row['_approval_work_ref'])
        start, end = parse_dt(row['_grant_start_raw']), parse_dt(row['_grant_end_raw'])
        if authority and street and work and start and end and end >= cutoff:
            streets[authority, street].append((row['permit_reference_number'], work,
                                               row['decisive_auth_event'], max(start, cutoff), end))
    for permits in streets.values():
        for left, right in combinations(sorted(permits), 2):
            start, end = max(left[3], right[3]), min(left[4], right[4])
            if left[1] != right[1] and start <= end:
                yield Appointment((left[0], right[0]), (left[1], right[1]),
                                  (left[2], right[2]), start, end)


def local_contacts(rows, calls):
    options = defaultdict(list)
    for call in calls:
        for i, ref in enumerate(call.permits):
            options[ref].append((call.start, call.end, call.permits[1-i],
                                 call.approvals[i], call.approvals[1-i]))
    for row in rows:
        choices = options.get(row['permit_reference_number'])
        if choices:
            start, end, peer, own, other = min(choices, key=lambda v: (v[0], -(v[1]-v[0]), v[2]))
            row.update(coordination_count=len(choices), contact_permit=peer,
                       overlap_from=dt_to_ts(start), overlap_until=dt_to_ts(end),
                       own_approval_event=own, contact_approval_event=other)


def optimal_pairs(component, by_work, previous, forbidden=None):
    """For each work, compare leaving it free with each available booking."""
    @lru_cache(maxsize=None)
    def choose(free):
        if not free:
            return (0, 0, timedelta(), ())
        pivot = min(free)
        others = free - {pivot}
        best = choose(others)
        for partner, call in by_work[pivot]:
            if partner not in others or call.permits == forbidden:
                continue
            count, retained, duration, pairs = choose(others - {partner})
            # Minimize this tuple: the three numeric objectives have reversed signs.
            proposal = (count - 1, retained - (call.permits in previous),
                        duration - (call.end - call.start), tuple(sorted((*pairs, call.permits))))
            best = min(best, proposal)
        return best
    return choose(frozenset(component))[3]


def contingency_group(component, choices, yesterday, by_pair):
    """Enumerate maximum matchings by works. Optimize each replacement independently."""
    available = frozenset(component)

    @lru_cache(None)
    def capacity(free):
        if not free:
            return 0
        pivot = min(free)
        others = free - {pivot}
        best = capacity(others)
        for partner, _ in choices[pivot]:
            if partner in others:
                best = max(best, 1 + capacity(others - {partner}))
        return best

    def finalists(free):
        if not free:
            yield ()
            return
        pivot = min(free)
        others = free - {pivot}
        target = capacity(free)
        if capacity(others) == target:
            yield from finalists(others)
        for partner, call in choices[pivot]:
            if partner in others and 1 + capacity(others - {partner}) == target:
                for rest in finalists(others - {partner}):
                    yield (call.permits,) + rest

    best_key = None
    for candidate in finalists(available):
        ordered = tuple(sorted(candidate))
        original = frozenset(ordered)
        ratings = []
        actions = {}
        size = len(candidate)
        for lost in ordered:
            replacement = optimal_pairs(component, choices, original, forbidden=lost)
            actions[lost] = replacement
            ratings.append(((len(replacement) - size, len(original.intersection(replacement)) - size), lost))
        ratings.sort()
        # Outside groups keep their original plan. Deficits can be compared
        # globally by adding the same total booking count to each coordinate.
        risk_key = tuple((-n,-retained) for (n,retained),_ in ratings)
        duration = sum((by_pair[p].end - by_pair[p].start for p in ordered), timedelta())
        key = (risk_key, -len(original.intersection(yesterday)), -duration, ordered)
        if best_key is None or key < best_key:
            best_key = key
            winner = ordered, ratings[0], actions
    return winner


def work_groups(calls):
    by_work = defaultdict(list)
    for call in calls:
        left,right = call.works
        by_work[left].append((right,call))
        by_work[right].append((left,call))
    remaining = set(by_work)
    while remaining:
        root = remaining.pop()
        group = {root}
        todo = [root]
        while todo:
            for partner, _ in by_work[todo.pop()]:
                if partner in remaining:
                    group.add(partner)
                    remaining.remove(partner)
                    todo.append(partner)
        yield group, by_work


def booking_details(pairs, by_pair):
    details = {}
    for pair in pairs:
        call = by_pair[pair]
        for i, ref in enumerate(pair):
            details[ref] = (pair[1-i], call.approvals[i], call.approvals[1-i])
    return details


def shift_plans(calls, yesterday=None):
    by_pair = {call.permits:call for call in calls}
    primary = set()
    worst = None
    alterations = {}
    critical_remove = set()
    critical_add = set()
    for group, choices in work_groups(by_pair.values()):
        if yesterday is None:
            primary.update(optimal_pairs(group, choices, ()))
            continue
        chosen, most_serious, actions = contingency_group(group, choices, yesterday, by_pair)
        primary.update(chosen)
        booked = set(chosen)
        for pair, replacements in actions.items():
            substitute = set(replacements)
            removed, added = booked - substitute, substitute - booked
            change = tuple(';'.join('/'.join(p) for p in sorted(side)) for side in (removed,added))
            for ref in pair:
                alterations[ref] = change
            if pair == most_serious[1] and (worst is None or most_serious < worst):
                worst, critical_remove, critical_add = most_serious, removed, added
    return (booking_details(primary,by_pair), worst[1] if worst else ('',''),
            booking_details(primary-critical_remove | critical_add,by_pair), alterations)


# ── CSV output ────────────────────────────────────────────────────────────────


def write_csv(results, output_path):
    os.makedirs(os.path.dirname(output_path) or '.', exist_ok=True)
    with open(output_path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction='ignore')
        writer.writeheader()
        for row in results:
            writer.writerow(row)


# ── Main ──────────────────────────────────────────────────────────────────────


def main():
    if len(sys.argv) < 3:
        print('Usage: python3 reconcile.py <data_dir> <cutoff_iso> [output.csv]',
              file=sys.stderr)
        sys.exit(1)

    data_dir = sys.argv[1]
    cutoff_str = sys.argv[2]
    output_path = sys.argv[3] if len(sys.argv) > 3 else '/app/output/reconciliation.csv'

    cutoff_dt = parse_dt(cutoff_str)
    if cutoff_dt is None:
        print(f'Error: invalid cutoff: {cutoff_str}', file=sys.stderr)
        sys.exit(1)

    all_s58 = []
    all_permits = []

    for fname in sorted(os.listdir(data_dir)):
        if not fname.endswith('.jsonl'):
            continue
        fpath = os.path.join(data_dir, fname)
        entries = load_jsonl(fpath)
        if 'section58' in fname.lower():
            all_s58.extend(entries)
        elif 'permits' in fname.lower():
            all_permits.extend(entries)

    by_permit = defaultdict(list)
    for e in all_permits:
        ore = e.get('object_reference', '')
        if not ore:
            continue
        by_permit[ore].append(e)

    def snapshot(at):
        restrictions = build_s58_map(all_s58, at)
        rows = []
        for ref in sorted(by_permit):
            row = reconcile_one(by_permit[ref], at, restrictions)
            if row is not None:
                rows.append(row)
        return rows

    previous_cutoff = cutoff_dt - timedelta(days=1)

    previous_snapshot_raw = snapshot(previous_cutoff)
    previous_roster, _, _, _ = shift_plans(eligible_calls(previous_snapshot_raw, previous_cutoff))
    previous_pairs = {(a, v[0]) for a, v in previous_roster.items() if a < v[0]}
    previous_cache = {r['permit_reference_number']: r for r in previous_snapshot_raw}

    results = snapshot(cutoff_dt)
    current_cache = {r['permit_reference_number']: r for r in results}
    calls = list(eligible_calls(results, cutoff_dt))
    local_contacts(results, calls)
    current_roster, failed, recovery, changes = shift_plans(calls, previous_pairs)

    for row in results:
        ref = row['permit_reference_number']

        prev = previous_roster.get(ref, ('', '', ''))
        curr = current_roster.get(ref, ('', '', ''))

        row['previous_partner'] = prev[0]
        row['booked_partner'] = curr[0]
        row['booked_approval_event'] = curr[1]
        row['partner_approval_event'] = curr[2]
        row['failed_first'], row['failed_second'] = failed
        row['recovery_partner'], row['recovery_approval_event'], row['recovery_partner_event'] = recovery.get(ref, ('','',''))
        row['own_loss_removed'], row['own_loss_added'] = changes.get(ref, ('',''))

    original_roster_pairs = {(r, v[0]) for r, v in current_roster.items() if r < v[0]}

    def audit_calls(disputes, snapshot_rows, at):
        affected = {ref for ref, _ in disputes}
        rows = [row for ref, row in snapshot_rows.items() if ref not in affected]
        for ref in affected:
            remaining = [event for event in by_permit[ref] if (ref, evidence_key(event)) not in disputes]
            revised = reconcile_one(remaining, at, {})
            if revised is not None:
                rows.append(revised)
        return eligible_calls(rows, at)

    @lru_cache(maxsize=None)
    def replay(disputes):
        prior, _, _, _ = shift_plans(audit_calls(disputes, previous_cache, previous_cutoff))
        retained = {(a, v[0]) for a, v in prior.items() if a < v[0]}
        roster, _, _, _ = shift_plans(audit_calls(disputes, current_cache, cutoff_dt), retained)
        pairs = {(a, v[0]) for a, v in roster.items() if a < v[0]}
        return prior, roster, pairs

    def pair_list(pairs):
        return ';'.join('/'.join(pair) for pair in sorted(pairs))

    original_evidence = {(ref, v[1]) for ref, v in current_roster.items()}
    for row in results:
        ref = row['permit_reference_number']
        if ref not in current_roster:
            continue

        first = (ref, current_roster[ref][1])
        prior, amended, first_pairs = replay(frozenset([first]))
        row['audit_previous_partner'] = prior.get(ref, ('',))[0]
        row['audit_partner'], row['audit_approval_event'], row['audit_partner_event'] = amended.get(ref, ('', '', ''))
        row['audit_removed'] = pair_list(original_roster_pairs - first_pairs)
        row['audit_added'] = pair_list(first_pairs - original_roster_pairs)

        best = None
        for permit, details in amended.items():
            second = (permit, details[1])
            if second in original_evidence:
                continue
            _, _, second_pairs = replay(frozenset([second]))
            _, joint, together = replay(frozenset([first, second]))
            lost = (original_roster_pairs & first_pairs & second_pairs) - together
            gained = together - original_roster_pairs - first_pairs - second_pairs
            order = (-len(lost), len(together), -len(gained), permit)
            if best is None or order < best:
                best = order
                row['second_permit'], row['second_approval'] = second
                row['joint_partner'], row['joint_approval_event'], row['joint_partner_event'] = joint.get(ref, ('', '', ''))
                row['joint_only_removed'] = pair_list(lost)
                row['joint_only_added'] = pair_list(gained)

    write_csv(results, output_path)


if __name__ == '__main__':
    main()
