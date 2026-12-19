"""What this computer last sent, to skip a send when nothing changed (owner decision 22/10/2026).

The hashes are the Ecossistema's own (frequencyContentHashV2 and frequencyScheduleHashV2 in
shared/attendance-contracts/frequency-v2.ts): canonical JSON, SHA-256, base64url without padding.
The same reference values are pinned on both sides (tests/attendance/content-hash-v2.test.ts there,
tests/test_local_copy.py here). The local copy only decides whether to try the short message; the
server still compares with what it holds and asks for the whole diary when anything differs.

The year's incidents are compared here too (owner decision 19/12/2026): one hash per incident, so
only the new and the edited ones go.
"""
import base64
import hashlib

from .device_provider import canonical_frequency

# The fields of a `collect` the server's content hash covers, in its own terms.
CONTENT_FIELDS = ('classId', 'sourceClassId', 'sourceClassLabel', 'rosterComplete', 'records', 'coverage', 'marks')
# A `collect` without coverage and marks is the short message's body.
UNCHANGED_FIELDS = ('academicYear', 'fencingToken', 'classId', 'expectedRevision', 'sourceVersion', 'sourceClassId',
                    'sourceClassLabel', 'observedAt', 'rosterComplete', 'records')


def payload_hash(value):
    """frequencyPayloadHashV2: the same bytes in Python and JavaScript."""
    return base64.urlsafe_b64encode(hashlib.sha256(canonical_frequency(value)).digest()).decode('ascii').rstrip('=')


def content_hash(payload):
    """frequencyContentHashV2 of a `collect` payload: the class's diary, not when or by whom it was read."""
    return payload_hash({field: payload[field] for field in CONTENT_FIELDS})


def schedule_hash(item):
    """frequencyScheduleHashV2 of one class's weekly grid; the lessons' order does not matter."""
    lessons = sorted(item['lessons'], key=lambda lesson: (lesson['weekday'], lesson['slot']))
    return payload_hash({'classId': item['classId'], 'sourceClassId': item['sourceClassId'],
                         'sourceClassLabel': item['sourceClassLabel'], 'lessons': lessons})


def unchanged_payload(payload, digest, request_id):
    """The short message for an unchanged diary: every guard of the collection, no coverage or marks."""
    return {'operation': 'collect-unchanged', 'requestId': request_id,
            **{field: payload[field] for field in UNCHANGED_FIELDS}, 'contentHash': digest}


def incident_keys(students):
    """{Smecel incident id: hash} of each incident as it goes: its content and the student it goes
    with. A student's name or class linked in the Centro changing makes the student's incidents new
    again, since the Ecossistema links each one through them."""
    keys = {}
    for student in students:
        identity = {field: student[field] for field in ('sourceStudentId', 'name', 'classId', 'sourceClassLabel')}
        for incident in student['incidents']:
            keys[incident['sourceIncidentId']] = payload_hash({'student': identity, 'incident': incident})
    return keys


def incident_changes(copy, students, keys, complete, year, today):
    """The students to send with only their new or edited incidents (owner decision 19/12/2026); an
    empty list when nothing has to go. None when the whole year must go, as before:

    - there is no usable copy, or the whole year was not confirmed today (once a day it still goes
      in full, the same safety net as a class's diary);
    - the Ecossistema left a student without a link at the last send: only a whole year gives it the
      chance to link that student, and the copy cannot tell which one it is;
    - this reading is complete and the last whole year was not, or an incident of the copy is gone
      from the Smecel: only a complete whole year lets the Ecossistema mark a record as removed.

    An incident missing from an incomplete reading says nothing: it stays in the copy."""
    if (not isinstance(copy, dict) or copy.get('year') != year or copy.get('fullOn') != today
            or not isinstance(copy.get('items'), dict) or copy.get('unresolved') != 0):
        return None
    if complete and (copy.get('complete') is not True or any(known not in keys for known in copy['items'])):
        return None
    changed = []
    for student in students:
        incidents = [i for i in student['incidents'] if copy['items'].get(i['sourceIncidentId']) != keys[i['sourceIncidentId']]]
        if incidents:
            changed.append({**student, 'incidents': incidents})
    return changed


def is_current(copy, payload, digest, today):
    """The short message is tried only for the same class and content, and only after a whole diary
    of this class was confirmed today: once a day every class still goes in full, a safety net
    should the copy and the server ever disagree without the server noticing."""
    return (isinstance(copy, dict) and copy.get('classId') == payload['classId']
            and copy.get('sourceClassId') == payload['sourceClassId']
            and copy.get('contentHash') == digest and copy.get('fullOn') == today)
