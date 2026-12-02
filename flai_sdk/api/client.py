import email.utils
import logging
import os
import random
import time
import requests
import json as json_lib
from requests.packages.urllib3.exceptions import InsecureRequestWarning
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential_jitter
requests.packages.urllib3.disable_warnings(InsecureRequestWarning)

LOGGER = logging.getLogger(__name__)

DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_READ_TIMEOUT = 300.0
# Uploads are read-unbounded on purpose. After the body is sent the server stays silent until it has
# ingested the whole thing, and that silence scales with the data — no fixed figure covers a
# multi-GB point cloud, and aborting a customer's upload part-way is worse than the hang it bounds.
# Connect stays bounded, so an unreachable host still fails fast. Set the env var to impose a limit.
DEFAULT_UPLOAD_READ_TIMEOUT = None


def _env_float(name, default):
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _env_int(name, default):
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default

MAX_ATTEMPTS = _env_int('FLAI_HTTP_MAX_ATTEMPTS', 5)

# A 429 (too many requests) is the one 4xx worth retrying: the request itself was fine, the server only
# wants fewer per minute. The wait is what its Retry-After header asks (flai-be sends the seconds until
# its limit resets), capped, plus a random spread so many workers refused in the same second do not all
# come back in the same second either.
MAX_RETRY_AFTER_SECONDS = 120.0
RETRY_AFTER_SPREAD_SECONDS = 5.0


def _timeout(has_files=False, read_timeout=None):
    """The (connect, read) pair for one request.

    `read_timeout` lets a caller bound a specific call more tightly than the process-wide default.
    It exists because the read timeout is what a caller has to reason about when the server accepts
    the connection and then goes silent: `requests` measures it as the gap between bytes, so no
    answer at all costs the full timeout on EVERY one of the MAX_ATTEMPTS attempts. A caller that
    does not read the response body for anything but an acknowledgement (a status callback, say)
    has no use for the generous default and every reason to fail fast. Explicit beats the env var,
    which stays the way to move the default for everything at once.
    """
    connect = _env_float('FLAI_HTTP_CONNECT_TIMEOUT', DEFAULT_CONNECT_TIMEOUT)
    if read_timeout is not None:
        return (connect, read_timeout)
    if has_files:
        return (connect, _env_float('FLAI_HTTP_UPLOAD_READ_TIMEOUT', DEFAULT_UPLOAD_READ_TIMEOUT))
    return (connect, _env_float('FLAI_HTTP_READ_TIMEOUT', DEFAULT_READ_TIMEOUT))


class FlaiApiError(Exception):
    """Exception raised for API errors. Carries the HTTP status code and response body."""

    def __init__(self, status_code, response_body, retry_after=None):
        self.status_code = status_code
        self.response_body = response_body
        # seconds the server asked to wait before trying again (its Retry-After header), if it said
        self.retry_after = retry_after
        super().__init__(f"[{status_code}] {response_body}")

    def __reduce__(self):
        return self.__class__, (self.status_code, self.response_body), self.__dict__


def _should_retry(exception):
    """Retry on all exceptions except 4xx API errors (client errors are permanent), apart from 429:
    too many requests passes once the server's limit resets."""
    if isinstance(exception, FlaiApiError) and 400 <= exception.status_code < 500:
        return exception.status_code == 429
    return True


_backoff = wait_exponential_jitter(initial=5, jitter=3)


def _wait(retry_state):
    """Exponential backoff, except after a 429 that says how long to wait (Retry-After)."""
    exception = retry_state.outcome.exception() if retry_state.outcome is not None else None
    retry_after = exception.retry_after if isinstance(exception, FlaiApiError) else None
    if retry_after is not None:
        return min(retry_after, MAX_RETRY_AFTER_SECONDS) + random.uniform(0, RETRY_AFTER_SPREAD_SECONDS)
    return _backoff(retry_state)


def _retry_after_seconds(response):
    """The Retry-After header of a response in seconds (it may be a number or an HTTP date), or None."""
    headers = getattr(response, 'headers', None) or {}
    value = headers.get('Retry-After')
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        return max(0.0, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


class Client():

    def __init__(self, config):
        self.config = config
        self.token = self.config.flai_access_token

    def _get_headers(self) -> dict:
        return {
            'Accept': 'application/json',
            'Authorization': self._get_authorization()
        }

    def _get_authorization(self):
        return f'Bearer {self.token}'

    @retry(retry=retry_if_exception(_should_retry), stop=stop_after_attempt(MAX_ATTEMPTS), wait=_wait)
    def get(self, url, data=None, json=None, skip_check=False, read_timeout=None):
        # TODO remove verify (needed just for debugging on local env)
        response = requests.request("GET", url, headers=self._get_headers(), data=data, json=json, files={},
                                    verify=False, timeout=_timeout(read_timeout=read_timeout))
        if not skip_check:
            self.check(response)
        return response.json()

    @retry(retry=retry_if_exception(_should_retry), stop=stop_after_attempt(MAX_ATTEMPTS), wait=_wait)
    def get_content(self, url, read_timeout=None):
        response = requests.request("GET", url, headers=self._get_headers(), data={}, files={}, verify=False,
                                    timeout=_timeout(read_timeout=read_timeout))
        self.check(response)
        return response.content

    @retry(retry=retry_if_exception(_should_retry), stop=stop_after_attempt(MAX_ATTEMPTS), wait=_wait)
    def post(self, url, data=None, json=None, files=[], read_timeout=None):
        # TODO remove verify (needed just for debugging on local env)
        response = requests.request("POST", url, headers=self._get_headers(), json=json, data=data, files=files,
                                    verify=False, timeout=_timeout(has_files=bool(files), read_timeout=read_timeout))
        self.check(response)
        return response.text

    def post_once(self, url, data=None, json=None, files=[], timeout=(5, 15)):
        """Single-attempt POST for callers that own their retry loop (e.g. the
        cortex log flusher): no tenacity backoff (a 5-attempt exponential wait
        would pin the caller's flush thread for minutes during an outage) and
        explicit timeouts so a hung connection can't block it either. Connect is
        short (unreachable should fail fast; retry is side-effect-free), read is
        longer on purpose: a read timeout after the server already committed the
        batch makes the caller resend it, so impatience here manufactures
        duplicates under exactly the load that makes responses slow.

        Also for a POST that must not be sent twice (handing out work): such a
        caller passes a longer ``timeout`` (connect, read) for a slow answer."""
        # TODO remove verify (needed just for debugging on local env)
        response = requests.request("POST", url, headers=self._get_headers(), json=json, data=data, files=files,
                                    verify=False, timeout=timeout)
        self.check(response)
        return response.text

    @retry(retry=retry_if_exception(_should_retry), stop=stop_after_attempt(MAX_ATTEMPTS), wait=_wait)
    def patch(self, url, data=None, json=None, files=[], read_timeout=None):
        # TODO remove verify (needed just for debugging on local env)
        response = requests.request("PATCH", url, headers=self._get_headers(), json=json, data=data, files=files,
                                    verify=False, timeout=_timeout(has_files=bool(files), read_timeout=read_timeout))
        self.check(response)
        return response.text

    @retry(retry=retry_if_exception(_should_retry), stop=stop_after_attempt(MAX_ATTEMPTS), wait=_wait)
    def put(self, url, data=None, json=None, files=[], read_timeout=None):
        # TODO remove verify (needed just for debugging on local env)
        response = requests.request("PUT", url, headers=self._get_headers(), json=json, data=data, files=files,
                                    verify=False, timeout=_timeout(has_files=bool(files), read_timeout=read_timeout))
        self.check(response)
        return response.text

    @staticmethod
    def check(response):

        if not 200 <= response.status_code < 300:
            response_body = Client.parse_response(response)
            # DEBUG, not WARNING: the FlaiApiError below carries status and body, and the caller
            # decides whether the user sees anything (many errors are handled, e.g. retried).
            LOGGER.debug("flai-be returned HTTP %s for %s", response.status_code,
                         getattr(response, "url", "<unknown url>"))
            LOGGER.debug("flai-be response body: %s", response_body)
            retry_after = _retry_after_seconds(response) if response.status_code == 429 else None
            raise FlaiApiError(response.status_code, response_body, retry_after)

    @staticmethod
    def parse_response(response):
        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except (ValueError, json_lib.JSONDecodeError):
            return response.text

    @staticmethod
    def parse_response_from_text(body):
        if body is None or body == '':
            return None
        if isinstance(body, (dict, list)):
            return body
        return json_lib.loads(body)
