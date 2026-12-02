import email.utils
import pickle
import time
import tenacity
import unittest
from unittest import mock

from flai_sdk.api import client as client_module
from flai_sdk.api.client import Client, FlaiApiError
from flai_sdk.config import Config


def _client():
    config = Config()
    config.flai_access_token = 'token'
    return Client(config)


def _response(status_code, text='{}', headers=None):
    response = mock.Mock(status_code=status_code, text=text, content=text.encode(), headers=headers or {})
    response.json.return_value = {}
    return response


class Retry429Tests(unittest.TestCase):
    """A 429 (too many requests) is retried after the server's Retry-After; other 4xx are not.

    Before, every 4xx was final, so a busy server failed the step: a remap on an 8-GPU self-hosted CORE
    reported more files per minute than its limit allowed and stopped with [429] Too Many Attempts.
    """

    def test_429_waits_what_retry_after_asks_then_succeeds(self):
        responses = [_response(429, '{"message": "Too Many Attempts."}', {'Retry-After': '7'}), _response(200, 'ok')]
        with mock.patch('flai_sdk.api.client.requests.request', side_effect=responses) as request, \
                mock.patch('time.sleep') as sleep:
            body = _client().post('https://api.test/flow-node-execution-files/check-processing', json={})

        self.assertEqual('ok', body)
        self.assertEqual(2, request.call_count)
        waited = sleep.call_args.args[0]
        self.assertGreaterEqual(waited, 7)
        self.assertLessEqual(waited, 7 + client_module.RETRY_AFTER_SPREAD_SECONDS)

    def test_429_without_retry_after_backs_off_and_retries(self):
        responses = [_response(429), _response(200, 'ok')]
        with mock.patch('flai_sdk.api.client.requests.request', side_effect=responses) as request, \
                mock.patch('time.sleep') as sleep:
            self.assertEqual('ok', _client().post('https://api.test/x', json={}))

        self.assertEqual(2, request.call_count)
        self.assertGreaterEqual(sleep.call_args.args[0], 5)

    def test_retry_after_is_capped(self):
        responses = [_response(429, headers={'Retry-After': '3600'}), _response(200, 'ok')]
        with mock.patch('flai_sdk.api.client.requests.request', side_effect=responses), \
                mock.patch('time.sleep') as sleep:
            _client().post('https://api.test/x', json={})

        self.assertLessEqual(sleep.call_args.args[0],
                             client_module.MAX_RETRY_AFTER_SECONDS + client_module.RETRY_AFTER_SPREAD_SECONDS)

    def test_a_429_that_never_clears_still_fails_after_the_attempts(self):
        with mock.patch('flai_sdk.api.client.requests.request',
                        return_value=_response(429, '{"message": "Too Many Attempts."}', {'Retry-After': '1'})) as request, \
                mock.patch('time.sleep'):
            # like every retried failure that never clears (a 5xx, a timeout): tenacity's RetryError,
            # carrying the last attempt's error
            with self.assertRaises(tenacity.RetryError) as raised:
                _client().post('https://api.test/x', json={})

        self.assertEqual(client_module.MAX_ATTEMPTS, request.call_count)
        last = raised.exception.last_attempt.exception()
        self.assertIsInstance(last, FlaiApiError)
        self.assertEqual((429, 1.0), (last.status_code, last.retry_after))

    def test_other_4xx_are_still_final(self):
        with mock.patch('flai_sdk.api.client.requests.request', return_value=_response(404)) as request, \
                mock.patch('time.sleep') as sleep:
            with self.assertRaises(FlaiApiError) as raised:
                _client().get('https://api.test/x')

        self.assertEqual(1, request.call_count)
        sleep.assert_not_called()
        self.assertIsNone(raised.exception.retry_after)

    def test_retry_after_as_an_http_date(self):
        in_30_s = email.utils.formatdate(time.time() + 30, usegmt=True)
        seconds = client_module._retry_after_seconds(_response(429, headers={'Retry-After': in_30_s}))
        self.assertTrue(25 <= seconds <= 31, seconds)
        self.assertIsNone(client_module._retry_after_seconds(_response(429, headers={'Retry-After': 'soon'})))
        self.assertIsNone(client_module._retry_after_seconds(_response(429)))

    def test_the_error_keeps_retry_after_through_pickling(self):
        # Ray carries exceptions between processes by pickling them
        error = pickle.loads(pickle.dumps(FlaiApiError(429, {'message': 'Too Many Attempts.'}, 12.0)))
        self.assertEqual((429, 12.0), (error.status_code, error.retry_after))
        self.assertIsNone(pickle.loads(pickle.dumps(FlaiApiError(404, 'gone'))).retry_after)


if __name__ == '__main__':
    unittest.main()
