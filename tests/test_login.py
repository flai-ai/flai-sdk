"""CLI login (flai-be#288): only the CLI that started a login can finish it.

Runs the real loopback listener on 127.0.0.1 against a fake flai-be; a thread plays the browser.
"""
import io
import json
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import requests

from flai_sdk.api.client import FlaiApiError
from flai_sdk.api.login import MANUAL_REDIRECT, FlaiLogin, _CallbackHandler

TEMP_TOKEN = '0b5a6c0e-6f4f-4d3e-9a43-2b8f5d1c7e11|secret'
CODE = 'one-time-code'


class FakeConfig:
    CONFIG_PARAMS = ['flai_host', 'flai_access_token']

    def __init__(self):
        self.flai_host = 'https://api.flai.ai'
        self.flai_access_token = ''

    def apply_overrides(self, **kwargs):
        pass


class FakeServer:
    """flai-be's login endpoints, as far as the CLI sees them."""

    def __init__(self, knows_codes=True, exchange_works=True, expiration_seconds=30, exchange_seconds=0,
                 exchange_error=None):
        self.knows_codes = knows_codes
        self.exchange_works = exchange_works
        self.exchange_error = exchange_error  # raised by every exchange: flai-be down, busy, unreachable
        self.expiration_seconds = expiration_seconds
        self.exchange_seconds = exchange_seconds  # how long an exchange takes
        self.started = []      # redirect_uri of each login started
        self.exchanged = []    # (bearer, code) of each exchange
        self.token = ''

    def post_once(self, url, json=None, **kwargs):
        assert url.endswith('/exchange')
        self.exchanged.append((self.token, json['code']))
        time.sleep(self.exchange_seconds)
        if self.exchange_error:
            raise self.exchange_error
        if not self.exchange_works or json['code'] != CODE:
            raise FlaiApiError(404, {'message': 'Login request not found'})
        return '{"token": "real-token"}'

    def post(self, url, json=None, **kwargs):
        assert not url.endswith('/exchange'), 'An exchange is one attempt (post_once), not retried.'
        self.started.append(json['redirect_uri'])
        body = {'token': TEMP_TOKEN, 'expiration_seconds': self.expiration_seconds, 'poll_interval_seconds': 0}
        if self.knows_codes:
            body['redirect_uri'] = json['redirect_uri']
        return _json(body)

    def get(self, url, skip_check=False, **kwargs):
        return {'token': 'legacy-token'}  # an old server's poll, already claimed


def _json(body):
    return json.dumps(body)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def browser_hands_back(redirect_uri, query):
    """What the web app does after Continue: send the browser to the CLI's listener."""
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        response = opener.open(f'{redirect_uri}?{query}', timeout=5)
        return response.status, response.headers.get('Location')
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get('Location')
    except OSError:
        return 'gone', None  # the connection closed without an answer


class LoginTest(unittest.TestCase):

    def setUp(self):
        self.login = FlaiLogin(config=FakeConfig())
        self.out = io.StringIO()

    def use(self, server):
        self.login.client = server
        return server

    def run_login(self, open_browser=True):
        with redirect_stdout(self.out):
            return self.login.send_request_for_temporary_token_and_wait_for_real_token(open_browser=open_browser)

    def browser(self, server, results, query_for=None):
        """Patch open_url with a browser that clicks Continue and gets sent back to the CLI."""
        def open_url(url):
            state = parse_qs(urlsplit(url).fragment.partition('?')[2])['state'][0]
            query = query_for(state) if query_for else f'code={CODE}&state={state}'

            def click():
                results.append(browser_hands_back(server.started[-1], query))
            threading.Thread(target=click, daemon=True).start()
            return True
        return mock.patch.object(self.login, 'open_url', side_effect=open_url)

    def test_browser_on_this_computer_hands_the_code_back(self):
        server = self.use(FakeServer())
        results = []
        with mock.patch.object(FlaiLogin, '_browser_runs_on_this_computer', return_value=True), \
                self.browser(server, results):
            self.assertTrue(self.run_login())

        self.assertRegex(server.started[0], r'^http://127\.0\.0\.1:\d+/callback$')
        self.assertEqual([(TEMP_TOKEN, CODE)], server.exchanged)
        self.assertEqual([(302, 'https://app.flai.ai/cli/auth/done?status=ok')], results)
        self.assertEqual('real-token', self.login.get_useable_token())
        self.assertEqual('', self.login.config.flai_access_token, 'The temporary token was left in the config.')

    def test_a_code_without_this_logins_state_is_refused(self):
        server = self.use(FakeServer(expiration_seconds=1))
        results = []
        with mock.patch.object(FlaiLogin, '_browser_runs_on_this_computer', return_value=True), \
                self.browser(server, results, query_for=lambda state: f'code={CODE}&state=someone-elses'):
            self.assertFalse(self.run_login())

        self.assertEqual([], server.exchanged)
        self.assertEqual(400, results[0][0])
        self.assertIn('timed out', self.out.getvalue())
        self.assertIn('--no-browser', self.out.getvalue().rpartition('timed out')[2],
                      'A timeout should say how to log in when the browser cannot reach this computer.')

    def test_a_failed_exchange_is_reported_in_the_browser_and_the_terminal(self):
        server = self.use(FakeServer(exchange_works=False))
        results = []
        with mock.patch.object(FlaiLogin, '_browser_runs_on_this_computer', return_value=True), \
                self.browser(server, results):
            self.assertFalse(self.run_login())

        self.assertEqual([(302, 'https://app.flai.ai/cli/auth/done?status=failed')], results)
        self.assertIn('could not be finished', self.out.getvalue())

    def test_an_unreachable_flai_is_reported_as_such_after_the_browser_login(self):
        server = self.use(FakeServer(exchange_error=requests.ConnectionError('connection refused')))
        results = []
        with mock.patch.object(FlaiLogin, '_browser_runs_on_this_computer', return_value=True), \
                self.browser(server, results):
            self.assertFalse(self.run_login())

        self.assertEqual([(302, 'https://app.flai.ai/cli/auth/done?status=failed')], results)
        self.assertIn('Could not reach Flai', self.out.getvalue())

    def test_an_exchange_still_running_at_the_deadline_is_waited_for(self):
        server = self.use(FakeServer(expiration_seconds=1, exchange_seconds=1.5))
        results = []
        with mock.patch.object(FlaiLogin, '_browser_runs_on_this_computer', return_value=True), \
                self.browser(server, results):
            self.assertTrue(self.run_login())

        self.assertEqual([(302, 'https://app.flai.ai/cli/auth/done?status=ok')], results)
        self.assertNotIn('timed out', self.out.getvalue())
        self.assertEqual('real-token', self.login.get_useable_token())

    def test_a_browser_that_leaves_before_the_answer_still_ends_the_wait(self):
        server = self.use(FakeServer())
        results = []
        errors = io.StringIO()
        started = time.monotonic()
        with mock.patch.object(FlaiLogin, '_browser_runs_on_this_computer', return_value=True), \
                mock.patch.object(_CallbackHandler, 'send_response', side_effect=BrokenPipeError), \
                self.browser(server, results), redirect_stderr(errors):
            self.assertTrue(self.run_login())

        self.assertLess(time.monotonic() - started, 10, 'The CLI waited for the deadline.')
        self.assertEqual('', errors.getvalue(), 'A traceback was printed.')
        self.assertEqual('real-token', self.login.get_useable_token())

    def test_without_a_browser_the_user_pastes_the_code(self):
        server = self.use(FakeServer())
        with mock.patch('sys.stdin') as stdin, mock.patch('builtins.input', return_value=f'  {CODE}\n'):
            stdin.isatty.return_value = True
            self.assertTrue(self.run_login(open_browser=False))

        self.assertEqual([MANUAL_REDIRECT], server.started)
        self.assertEqual([(TEMP_TOKEN, CODE)], server.exchanged)
        self.assertIn('state=', self.out.getvalue())
        self.assertEqual('real-token', self.login.get_useable_token())

    def test_a_wrong_pasted_code_fails(self):
        server = self.use(FakeServer())
        with mock.patch('sys.stdin') as stdin, mock.patch('builtins.input', return_value='nope'):
            stdin.isatty.return_value = True
            self.assertFalse(self.run_login(open_browser=False))

        self.assertEqual(3, len(server.exchanged), 'It should ask for the code 3 times.')
        self.assertIn('Run the login again', self.out.getvalue())

    def test_a_mistyped_code_can_be_pasted_again(self):
        server = self.use(FakeServer())
        with mock.patch('sys.stdin') as stdin, mock.patch('builtins.input', side_effect=['BCDF-GHJK', CODE]):
            stdin.isatty.return_value = True
            self.assertTrue(self.run_login(open_browser=False))

        self.assertEqual([(TEMP_TOKEN, 'BCDF-GHJK'), (TEMP_TOKEN, CODE)], server.exchanged)
        self.assertEqual(1, len(server.started), 'A mistyped code should not need a new login.')
        self.assertIn('paste it again', self.out.getvalue())
        self.assertEqual('real-token', self.login.get_useable_token())

    def test_a_failure_that_is_not_a_wrong_code_stops_asking(self):
        cases = [
            (requests.ConnectionError('connection refused'), 'Could not reach Flai'),
            (requests.ReadTimeout('read timed out'), 'Could not reach Flai'),
            (FlaiApiError(429, {'message': 'Too Many Attempts.'}), 'Too many tries'),
            (FlaiApiError(502, 'Bad Gateway'), 'HTTP 502'),
        ]
        for error, said in cases:
            with self.subTest(error=repr(error)):
                self.setUp()
                server = self.use(FakeServer(exchange_error=error))
                with mock.patch('sys.stdin') as stdin, mock.patch('builtins.input', return_value=CODE):
                    stdin.isatty.return_value = True
                    self.assertFalse(self.run_login(open_browser=False))

                self.assertEqual(1, len(server.exchanged), 'A code that may be right was asked for again.')
                self.assertIn(said, self.out.getvalue())
                self.assertNotIn('did not work', self.out.getvalue())

    def test_an_expired_login_stops_asking_for_the_code(self):
        server = self.use(FakeServer(expiration_seconds=0))
        with mock.patch('sys.stdin') as stdin, mock.patch('builtins.input', return_value='nope'):
            stdin.isatty.return_value = True
            self.assertFalse(self.run_login(open_browser=False))

        self.assertEqual(1, len(server.exchanged))
        self.assertIn('Run the login again', self.out.getvalue())

    def test_pasting_needs_an_interactive_terminal(self):
        server = self.use(FakeServer())
        with mock.patch('sys.stdin') as stdin, mock.patch('builtins.input') as typed:
            stdin.isatty.return_value = False
            self.assertFalse(self.run_login(open_browser=False))

        typed.assert_not_called()
        self.assertEqual([], server.exchanged)

    def test_ssh_sessions_paste_a_code(self):
        server = self.use(FakeServer())
        with mock.patch.dict('os.environ', {'SSH_CONNECTION': '1 2 3 4', 'DISPLAY': ':0'}), \
                mock.patch('sys.stdin') as stdin, mock.patch('builtins.input', return_value=CODE):
            stdin.isatty.return_value = True
            self.assertTrue(self.run_login())

        self.assertEqual([MANUAL_REDIRECT], server.started)

    def test_a_browser_that_cannot_open_falls_back_to_a_code(self):
        server = self.use(FakeServer())
        with mock.patch.object(FlaiLogin, '_browser_runs_on_this_computer', return_value=True), \
                mock.patch.object(self.login, 'open_url', return_value=False), \
                mock.patch('sys.stdin') as stdin, mock.patch('builtins.input', return_value=CODE):
            stdin.isatty.return_value = True
            self.assertTrue(self.run_login())

        self.assertEqual(MANUAL_REDIRECT, server.started[-1])
        self.assertEqual(2, len(server.started))

    def test_a_server_from_before_the_change_gets_the_polling_login(self):
        server = self.use(FakeServer(knows_codes=False))
        with mock.patch.object(FlaiLogin, '_browser_runs_on_this_computer', return_value=True), \
                mock.patch.object(self.login, 'open_url', return_value=True):
            self.assertTrue(self.run_login())

        self.assertEqual([], server.exchanged)
        self.assertEqual('legacy-token', self.login.get_useable_token())


if __name__ == '__main__':
    unittest.main()
