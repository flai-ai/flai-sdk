import json
import unittest
import uuid
from unittest import mock

from flai_sdk.tools.utils_api import start_and_check_file_processing


def _response():
    return mock.Mock(status_code=200, text=json.dumps('row-id'), content=b'"row-id"', headers={})


def _start(**kwargs):
    with mock.patch('flai_sdk.api.client.requests.request', return_value=_response()) as request:
        start_and_check_file_processing(
            filename='tile.laz',
            status='processing',
            flow_node_execution_id=str(uuid.uuid4()),
            task_name='Task',
            access_token='token',
            api_url='https://api.test/api/v1',
            organization_id=str(uuid.uuid4()),
            **kwargs,
        )
    return request.call_args.kwargs['json']


class FileAttemptIdTests(unittest.TestCase):
    """The per-file start carries the caller's attempt id, so flai-be counts a file's runs by attempt
    and not by delivery (flai-be#356)."""

    def test_attempt_id_goes_on_the_wire(self):
        self.assertEqual('attempt-a', _start(attempt_id='attempt-a')['attempt_id'])

    def test_without_an_attempt_id_the_body_is_unchanged(self):
        self.assertNotIn('attempt_id', _start())


if __name__ == '__main__':
    unittest.main()
