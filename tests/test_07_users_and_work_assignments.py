"""flai-be#361: list the organization's people and hand the poles and spans of a measurement set out to them."""
import json
import unittest

from flai_sdk.api.client import DEFAULT_READ_TIMEOUT
from flai_sdk.api.measurement_sets import FlaiMeasurementSets
from flai_sdk.api.organizations import FlaiOrganization

API = 'https://api.example/api/v1'
SET = f'{API}/organization/org-1/projects/proj-1/measurement-sets/set-1'
ANA = '11111111-1111-1111-1111-111111111111'
BOR = '22222222-2222-2222-2222-222222222222'


class RecordingClient:
    """Captures each call instead of sending it; answers like the real client (get: parsed JSON, the rest: text).

    It has no retrying ``post``: handing out work must go through ``post_once``.
    """

    def __init__(self, answer=None):
        self.calls = []
        self.answer = {} if answer is None else answer

    def get(self, url, **kwargs):
        self.calls.append(('GET', url, kwargs))
        return self.answer

    def post_once(self, url, **kwargs):
        self.calls.append(('POST', url, kwargs))
        return json.dumps(self.answer)

    def patch(self, url, **kwargs):
        self.calls.append(('PATCH', url, kwargs))
        return json.dumps(self.answer)


def make(cls, answer=None):
    """Built without __init__: the real one looks the active organization up over HTTP."""
    service = object.__new__(cls)
    service.client = RecordingClient(answer)
    service.active_org_id = 'org-1'
    service.read_timeout = None
    service.service_url = cls._get_service_url(API, 'org-1')
    return service


class UsersTests(unittest.TestCase):

    def test_users_of_the_active_organization(self):
        people = [{'id': ANA, 'first_name': 'Ana', 'last_name': None, 'email': 'ana@example.com', 'status': 'active'}]
        service = make(FlaiOrganization, people)

        self.assertEqual(people, service.get_users())
        self.assertEqual(('GET', f'{API}/organization/org-1/users', {}), service.client.calls[0])

    def test_users_of_a_named_organization(self):
        service = make(FlaiOrganization, [])
        service.get_users('org-2')

        self.assertEqual(f'{API}/organization/org-2/users', service.client.calls[0][1])


class AssignWorkTests(unittest.TestCase):

    def test_people_as_ids_hand_out_poles_and_spans(self):
        answer = {'applied': True, 'assigned': {'poles': 3, 'spans': 2}, 'kept': {'poles': 0, 'spans': 0}, 'plan': []}
        service = make(FlaiMeasurementSets, answer)

        self.assertEqual(answer, service.assign_work('proj-1', 'set-1', [ANA, {'user': BOR, 'parts': 2}],
                                                     what=['poles', 'spans']))

        method, url, kwargs = service.client.calls[0]
        self.assertEqual(('POST', f'{SET}/assignments'), (method, url))
        # only what was given: the server keeps its own defaults for the rest
        self.assertEqual({'what': ['poles', 'spans'], 'people': [{'user': ANA}, {'user': BOR, 'parts': 2}], 'preview': False},
                         kwargs['json'])

    def test_sent_once_with_the_long_read_timeout(self):
        service = make(FlaiMeasurementSets)
        service.assign_work('proj-1', 'set-1', [ANA], what=['poles'])

        self.assertEqual(DEFAULT_READ_TIMEOUT, service.client.calls[0][2]['timeout'][1])

    def test_people_for_each_kind_and_a_selection(self):
        service = make(FlaiMeasurementSets)
        service.assign_work('proj-1', 'set-1', people={'poles': [ANA], 'spans': [BOR]}, what=('poles', 'spans'),
                            split='random', scope='todo', pole_ids=(4, 5), span_ids=[7], only_unassigned=False,
                            preview=True)

        self.assertEqual({
            'what': ['poles', 'spans'],
            'people': {'poles': [{'user': ANA}], 'spans': [{'user': BOR}]},
            'preview': True, 'split': 'random', 'scope': 'todo', 'only_unassigned': False,
            'pole_ids': [4, 5], 'span_ids': [7],
        }, service.client.calls[0][2]['json'])

    def test_what_has_no_default(self):
        # spans exist only on sets with a flow spans layer: the caller says what it hands out
        with self.assertRaises(TypeError):
            make(FlaiMeasurementSets).assign_work('proj-1', 'set-1', [ANA])

    def test_refused_before_any_call(self):
        service = make(FlaiMeasurementSets)
        cases = [
            dict(people=[{'id': ANA}], what=['poles']),                 # a person without 'user'
            dict(people={'user': ANA, 'parts': 2}, what=['poles']),     # one person given as the per-kind map
            dict(people={'pole': [ANA]}, what=['poles']),               # a misspelled kind
            dict(people=[ANA], what=[]),
            dict(people=[ANA], what=['towers']),
        ]
        for case in cases:
            with self.subTest(case=case), self.assertRaises(ValueError):
                service.assign_work('proj-1', 'set-1', **case)
        self.assertEqual([], service.client.calls)

    def test_a_string_is_never_split_into_characters(self):
        service = make(FlaiMeasurementSets)
        cases = [
            dict(people=[ANA], what='poles'),
            dict(people=ANA, what=['poles']),
            dict(people=[ANA], what=['poles'], pole_ids='12'),
            dict(people=[ANA], what=['spans'], span_ids='40'),
        ]
        for case in cases:
            with self.subTest(case=case), self.assertRaises(TypeError):
                service.assign_work('proj-1', 'set-1', **case)
        self.assertEqual([], service.client.calls)


class HandOverTests(unittest.TestCase):

    def test_from_one_person_to_another(self):
        service = make(FlaiMeasurementSets, {'updated': {'poles': 2, 'spans': 1}})

        self.assertEqual({'updated': {'poles': 2, 'spans': 1}},
                         service.hand_over_work('proj-1', 'set-1', ANA, BOR, what=['poles', 'spans']))
        method, url, kwargs = service.client.calls[0]
        self.assertEqual(('POST', f'{SET}/assignments/hand-over'), (method, url))
        self.assertEqual({'what': ['poles', 'spans'], 'from': ANA, 'to': BOR}, kwargs['json'])

    def test_the_unassigned_work_with_statuses(self):
        service = make(FlaiMeasurementSets)
        service.hand_over_work('proj-1', 'set-1', None, ANA, what=['spans'], statuses=['todo', 'skipped'])

        # from and to are always sent: null is "nobody", and the server needs both present
        self.assertEqual({'what': ['spans'], 'from': None, 'to': ANA, 'statuses': ['todo', 'skipped']},
                         service.client.calls[0][2]['json'])

    def test_what_and_statuses_must_be_lists(self):
        service = make(FlaiMeasurementSets)
        with self.assertRaises(TypeError):
            service.hand_over_work('proj-1', 'set-1', ANA, BOR)
        with self.assertRaises(TypeError):
            service.hand_over_work('proj-1', 'set-1', ANA, BOR, what=['poles'], statuses='todo')
        self.assertEqual([], service.client.calls)


class UpdatePolesAndSpansTests(unittest.TestCase):

    def test_assign_poles(self):
        service = make(FlaiMeasurementSets, {'updated': 2})
        service.update_poles('proj-1', 'set-1', [1, 2], assignee_id=ANA)

        method, url, kwargs = service.client.calls[0]
        self.assertEqual(('PATCH', f'{SET}/poles'), (method, url))
        self.assertEqual({'assignee_id': ANA, 'pole_ids': [1, 2]}, kwargs['json'])

    def test_none_unassigns_and_leaving_it_out_keeps_the_assignee(self):
        service = make(FlaiMeasurementSets)
        service.update_poles('proj-1', 'set-1', [1], assignee_id=None)
        service.update_poles('proj-1', 'set-1', [1], work_status='done', review='accepted')

        self.assertEqual({'assignee_id': None, 'pole_ids': [1]}, service.client.calls[0][2]['json'])
        self.assertEqual({'work_status': 'done', 'review': 'accepted', 'pole_ids': [1]}, service.client.calls[1][2]['json'])

    def test_assign_spans(self):
        service = make(FlaiMeasurementSets)
        service.update_spans('proj-1', 'set-1', (8, 9), assignee_id=BOR, work_status='todo')

        method, url, kwargs = service.client.calls[0]
        self.assertEqual(('PATCH', f'{SET}/spans'), (method, url))
        self.assertEqual({'assignee_id': BOR, 'work_status': 'todo', 'span_ids': [8, 9]}, kwargs['json'])

    def test_refused_before_any_call(self):
        service = make(FlaiMeasurementSets)
        with self.assertRaises(ValueError):
            service.update_spans('proj-1', 'set-1', [8])              # nothing to change
        with self.assertRaises(TypeError):
            service.update_poles('proj-1', 'set-1', '12', assignee_id=ANA)   # '12' is not poles 1 and 2
        self.assertEqual([], service.client.calls)


if __name__ == '__main__':
    unittest.main()
