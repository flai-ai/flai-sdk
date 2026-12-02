import json
from typing import Optional, Sequence, Union

from .base import FlaiService
from .client import _timeout


# assignee_id left out of a PATCH changes nothing, None unassigns: the two must stay apart
_UNSET = object()

POLES = 'poles'
SPANS = 'spans'
KINDS = (POLES, SPANS)


def _as_list(value, name: str) -> list:
    """A list from a list, tuple or other iterable, never from a string (list('12') is ['1', '2'])."""
    if isinstance(value, (str, bytes, dict)):
        raise TypeError(f'{name} is a list, not {type(value).__name__}: {value!r}')
    return list(value)


def _what(what) -> list:
    kinds = _as_list(what, 'what')
    if not kinds or any(k not in KINDS for k in kinds):
        raise ValueError(f"what is ['poles'], ['spans'] or ['poles', 'spans'], not {what!r}")
    return kinds


def _person(p) -> dict:
    """A user id, or {'user': id, 'parts': n} for a larger share."""
    if isinstance(p, str):
        return {'user': p}
    if isinstance(p, dict) and 'user' in p:
        return dict(p)
    raise ValueError(f"a person is a user id or {{'user': id, 'parts': n}}, not {p!r}")


def _people(people) -> Union[list, dict]:
    if isinstance(people, dict):
        unknown = set(people) - set(KINDS)
        if unknown or not people:
            raise ValueError("people is a list of people, or {'poles': [...], 'spans': [...]}; "
                             f"got the keys {sorted(people)}")
        return {kind: [_person(p) for p in _as_list(people[kind], f'people[{kind!r}]')]
                for kind in KINDS if kind in people}
    return [_person(p) for p in _as_list(people, 'people')]


class FlaiMeasurementSets(FlaiService):
    """Who works on what in a project's measurement set: its poles and spans, handed out to people.

    People are user ids: ``FlaiOrganization().get_users()`` lists the organization's people. Pole and
    span ids are the integer row ids of the set's poles and spans layers. Spans can only be handed out
    on a set that works on a flow's spans layer; on any other set ask for ``what=['poles']``.

    Every call answers with the server's JSON as a dict.
    """

    @staticmethod
    def _get_service_url(base_url: str, active_org_id: str = None) -> str:
        return f'{base_url}/organization/{active_org_id}/projects'

    def _set_url(self, project_id: str, set_id: str) -> str:
        return f'{self.service_url}/{project_id}/measurement-sets/{set_id}'

    def _post_once(self, url: str, body: dict) -> dict:
        # Sent once, never retried: a retry after the server has already done the work (a timeout,
        # a 504 while it still runs) would hand out again what is left and report that instead.
        return json.loads(self.client.post_once(url, json=body, timeout=_timeout(read_timeout=self.read_timeout)))

    def assign_work(self, project_id: str, set_id: str, people, *, what: Sequence[str],
                    split: str = None, scope: str = None, pole_ids: Sequence[int] = None,
                    span_ids: Sequence[int] = None, only_unassigned: bool = None,
                    preview: bool = False) -> dict:
        """Hand out poles and/or spans among people (``POST .../assignments``).

        Sent once and not retried: if it fails on a timeout the work may still have been handed out,
        so look (the sheet, or the same call with ``preview=True``) before running it again.

        :param people: user ids (or ``{'user': id, 'parts': 2}`` for a larger share), for all of
            ``what``; with ``split='along_lines'`` a span then goes with whoever has the pole at its
            start. Or ``{'poles': [...], 'spans': [...]}`` to split each among its own people.
        :param what: ``['poles']``, ``['spans']`` or ``['poles', 'spans']``.
        :param split: ``'along_lines'`` (the server's default: a connected stretch each) or ``'random'``.
        :param scope: ``'all'`` (the server's default) or ``'todo'``: only what is still to do.
        :param pole_ids: hand out only these poles instead of all of them. Likewise ``span_ids``;
            without ``span_ids``, ``what`` with ``'spans'`` still takes every span.
        :param only_unassigned: keep what somebody has already (the server's default: True).
        :param preview: return the plan without assigning anything.
        :return: ``{'applied', 'assigned': {'poles', 'spans'}, 'kept': {...}, 'plan': [{'assignee_id',
            'poles', 'spans', 'pole_ids', 'span_ids'}, ...]}``
        """
        body = {'what': _what(what), 'people': _people(people), 'preview': bool(preview)}
        optional = {'split': split, 'scope': scope, 'only_unassigned': only_unassigned,
                    'pole_ids': None if pole_ids is None else _as_list(pole_ids, 'pole_ids'),
                    'span_ids': None if span_ids is None else _as_list(span_ids, 'span_ids')}
        body.update({k: v for k, v in optional.items() if v is not None})
        return self._post_once(f'{self._set_url(project_id, set_id)}/assignments', body)

    def hand_over_work(self, project_id: str, set_id: str, from_user_id: Optional[str], to_user_id: Optional[str],
                       *, what: Sequence[str], statuses: Sequence[str] = None) -> dict:
        """Move what one person has not done yet to another (``POST .../assignments/hand-over``).

        Sent once and not retried, like :meth:`assign_work`.

        :param from_user_id: whose work moves; None for the work nobody has.
        :param to_user_id: who takes it; None leaves it with nobody.
        :param what: ``['poles']``, ``['spans']`` or ``['poles', 'spans']``.
        :param statuses: the work statuses that move (``todo``, ``done``, ``skipped``); the server's
            default is ``['todo']``.
        :return: ``{'updated': {'poles': n, 'spans': n}}``
        """
        body = {'what': _what(what), 'from': from_user_id, 'to': to_user_id}
        if statuses is not None:
            body['statuses'] = _as_list(statuses, 'statuses')
        return self._post_once(f'{self._set_url(project_id, set_id)}/assignments/hand-over', body)

    def update_poles(self, project_id: str, set_id: str, pole_ids: Sequence[int], assignee_id=_UNSET,
                     work_status: str = None, review: str = None) -> dict:
        """Change single poles (``PATCH .../poles``): who has them, their work status, their review.

        :param assignee_id: a user id; None unassigns. Left out, the assignee stays as it is.
        :param work_status: ``todo``, ``done`` or ``skipped``.
        :param review: ``unreviewed``, ``accepted``, ``corrected`` or ``rejected``.
        """
        body = self._changes(assignee_id, work_status, review=review)
        body['pole_ids'] = _as_list(pole_ids, 'pole_ids')
        return json.loads(self.client.patch(f'{self._set_url(project_id, set_id)}/poles', json=body))

    def update_spans(self, project_id: str, set_id: str, span_ids: Sequence[int], assignee_id=_UNSET,
                     work_status: str = None) -> dict:
        """Change single spans (``PATCH .../spans``): who has them and their work status.

        :param assignee_id: a user id; None unassigns. Left out, the assignee stays as it is.
        :param work_status: ``todo``, ``done`` or ``skipped``.
        """
        body = self._changes(assignee_id, work_status)
        body['span_ids'] = _as_list(span_ids, 'span_ids')
        return json.loads(self.client.patch(f'{self._set_url(project_id, set_id)}/spans', json=body))

    @staticmethod
    def _changes(assignee_id, work_status, **more) -> dict:
        body = {} if assignee_id is _UNSET else {'assignee_id': assignee_id}
        if work_status is not None:
            body['work_status'] = work_status
        body.update({k: v for k, v in more.items() if v is not None})
        if not body:
            raise ValueError('Nothing to change: give assignee_id, work_status or review.')
        return body
