from .base import FlaiNoAuthService
from .client import FlaiApiError
from flai_sdk.tools.utils import is_wsl

import requests
import os, sys, shutil, subprocess, webbrowser, shlex, traceback
import hmac, secrets, threading
from datetime     import datetime, timedelta
from http.server  import BaseHTTPRequestHandler, ThreadingHTTPServer
from time         import monotonic
from time         import sleep
from socket       import gethostname
from json         import loads
from typing       import Callable, Optional
from urllib.parse import parse_qs, urlsplit

# keep this tiny and surgical
STRIP_FOR_BROWSER = (
    "FONTCONFIG_FILE", "FONTCONFIG_PATH",
    "XDG_CACHE_HOME",  # avoid confusing browsers with temp caches
    "QT_QPA_PLATFORM", "QT_PLUGIN_PATH", "MPLBACKEND",
)
LD_INJECT_VARS = ("LD_LIBRARY_PATH", "LD_PRELOAD", "LD_AUDIT")

# CLI login (flai-be#288): where the browser hands the one-time code back to this CLI. Either this
# CLI's listener on 127.0.0.1 (RFC 8252 §7.3), or "manual": the page shows the code to paste here.
MANUAL_REDIRECT = 'manual'

# for a browser that can't reach this computer's 127.0.0.1: another device, or WSL2 without localhost
# forwarding. The code login works from any browser.
NO_BROWSER_HINT = '    Opened the URL on another device, or the page could not reach this computer? ' \
                  'Run the login again with --no-browser and paste a code instead.'


class _CallbackHandler(BaseHTTPRequestHandler):
    listener = None  # set on the per-listener subclass

    def do_GET(self):
        self.listener.handle(self)

    def log_message(self, format, *args):
        pass  # keep the terminal quiet


class _LoopbackListener:
    """Receives the one-time code the browser hands back to this CLI after the user clicks Continue.

    Listens on 127.0.0.1 only, on a free port. Accepts the code only together with this login's
    random ``state``, so no other page can push its own code in. Finishes the login (``finish``)
    before answering, then sends the browser to the web app's page that says how it went.
    """

    def __init__(self, state: str, finish: Callable[[str], bool], done_url: str):
        handler = type('_LoginCallbackHandler', (_CallbackHandler,), {'listener': self})
        self._server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        self._server.daemon_threads = True
        self._state = state
        self._finish = finish
        self._done_url = done_url
        self._lock = threading.Lock()
        self._handled = False
        self._finished = threading.Event()
        self.succeeded = False
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def redirect_uri(self) -> str:
        return f'http://127.0.0.1:{self._server.server_address[1]}/callback'

    def handle(self, request: BaseHTTPRequestHandler) -> None:
        url = urlsplit(request.path)
        if url.path != '/callback':
            request.send_error(404)
            return

        query = parse_qs(url.query)
        code = (query.get('code') or [''])[0]
        state = (query.get('state') or [''])[0]
        if not code or not hmac.compare_digest(state.encode(), self._state.encode()):
            request.send_error(400, 'This login was not started by this terminal.')
            return

        try:
            with self._lock:
                if not self._handled:
                    self._handled = True
                    self.succeeded = self._finish(code)
                status = 'ok' if self.succeeded else 'failed'

            request.send_response(302)
            request.send_header('Location', f'{self._done_url}?status={status}')
            request.send_header('Content-Length', '0')
            request.end_headers()
            request.wfile.flush()
        except OSError:
            pass  # the browser left before it got the answer; the terminal still says how it went
        finally:
            # only now: the CLI may close this listener once the browser has its answer (or left)
            self._finished.set()

    def wait(self, deadline: float) -> bool:
        """Wait until the browser handed a code back and the login finished, or ``deadline`` passes.

        ``deadline`` is a ``monotonic()`` time. Once the exchange has started, waits for its result
        even past the deadline (it is one bounded request), so the terminal and the browser agree on
        how the login went. Waits in short steps, so Ctrl+C works on Windows too, where an Event wait
        with a timeout can't be interrupted before Python 3.14.
        """
        while not self._finished.wait(timeout=0.2):
            if monotonic() >= deadline and not self._handled:
                return False
        return True

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class FlaiLogin(FlaiNoAuthService):
    _poll_wait_seconds = 1.    # seconds between polls !
    _code_attempts = 3         # pasted codes per login before giving up
    _deadline = monotonic()
    _usable_token = ''
    _exchange_error: Optional[str] = None  # why the last exchange failed, unless the code was wrong
    _auth_end_point = '#/cli/auth'

    @staticmethod
    def _get_service_url(base_url: str, active_org_id: str = None) -> str:
        return f'{base_url}/temporary-personal-access-tokens'
    

    @staticmethod
    def _host_from_url(url: str) -> str:
        # allow inputs without scheme (e.g., "api.flai.local/path")
        if "://" not in url:
            url = "//" + url
        return urlsplit(url).hostname  # e.g. "api.flai.local"


    @staticmethod
    def _base_domain_simple(host: str) -> str:
        # parse the app domain name
        parts = host.split(".")

        # Local devbox
        if parts[-1] == 'local':
            return '.'.join(parts[1:])
        # Prod/dev/stage
        elif parts[-1] == 'ai':
            return host.replace('api', 'app')
        # flai_host defined by custom IP
        else:
            return host


    @staticmethod
    def _is_text_script(path: str) -> bool:
        try:
            with open(path, "rb") as f:
                return f.read(2) == b"#!"
        except Exception:
            return False


    @staticmethod
    def _linux_child_env() -> dict[str, str]:
        env = os.environ.copy()

        # If you're frozen, don't leak bundled loader / GI paths into system helpers.
        # (This is the #1 cause of "xdg-open/gio/GLib weirdness" in PyInstaller builds.)
        meipass = getattr(sys, "_MEIPASS", None)

        # Strip all LD_* injections (safe for openers; avoids loading bundled libs)
        for k in list(env.keys()):
            if k.startswith("LD_"):
                env.pop(k, None)

        # Strip GI/GIO/GL-related vars if they point into the bundle
        for k in ("GI_TYPELIB_PATH", "GIO_EXTRA_MODULES", "LIBGL_DRIVERS_PATH"):
            v = env.get(k)
            if v and meipass and meipass in v:
                env.pop(k, None)

        return env


    @staticmethod
    def _spawn(args: list[str], env: dict[str, str] = None) -> None:
        subprocess.Popen(
            args,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,   # detach from your CLI session as much as possible
        )


    def open_url(self, url: str) -> bool:
        try:
            if sys.platform == "win32":
                # Uses the user's default browser via ShellExecute
                os.startfile(url)  # type: ignore[attr-defined]
                return True

            if sys.platform == "darwin":
                self._spawn(["/usr/bin/open", url])
                return True
            
            if is_wsl():
                ps = shutil.which("powershell.exe")
                
                # if powershell.exe isn't available, just fall through to Linux openers
                if ps:
                    ps_url = url.replace("'", "''")  # PowerShell single-quote escape
                    self._spawn([ps, "-NoProfile", "-Command", f"Start-Process '{ps_url}'"])
                    return True

            # Linux / other Unix
            env = self._linux_child_env() if sys.platform.startswith("linux") else None

            for cmd in (["gio", "open"], ["xdg-open"]):
                exe = shutil.which(cmd[0])
                if exe:
                    self._spawn([exe] + cmd[1:] + [url], env=env)
                    return True

            # last resort fallback (can still end up calling xdg-open internally)
            return webbrowser.open(url, new=1, autoraise=True)

        except Exception:
            return False


    def send_request_for_temporary_token_and_wait_for_real_token(self, open_browser: bool = False) -> bool:
        """Log this CLI in through the browser (flai-be#288).

        With a browser on this computer, the browser hands the login straight back to this CLI
        (RFC 8252: a listener on 127.0.0.1), so the user only clicks Continue. Without one
        (``open_browser=False``, SSH, a container), the page shows a code to paste here. Either way
        only this CLI can finish the login: a link someone else clicks gives it nothing. Servers
        from before #288 don't know this and get the old polling login.
        """
        if open_browser and self._browser_runs_on_this_computer():
            logged_in = self._login(loopback=True)
            if logged_in is not None:
                return logged_in
            print('    Could not open a browser. Log in with a code instead.')

        return bool(self._login(loopback=False))

    @staticmethod
    def _browser_runs_on_this_computer() -> bool:
        """Whether a browser we open can reach a listener on this computer's 127.0.0.1."""
        if os.environ.get('SSH_CONNECTION') or os.environ.get('SSH_TTY'):
            return False
        if sys.platform in ('win32', 'darwin') or is_wsl():
            return True
        return bool(os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'))

    def _login(self, loopback: bool) -> Optional[bool]:
        """One login attempt. None: the browser could not be opened (the caller retries with a code)."""
        state = secrets.token_urlsafe(24)
        listener = None
        try:
            if loopback:
                try:
                    listener = _LoopbackListener(state, self._exchange_code, self._app_url('cli/auth/done'))
                except OSError:
                    return None
            redirect_uri = listener.redirect_uri if listener else MANUAL_REDIRECT

            data = self._start_login(redirect_uri)
            if data is None:
                return False

            if data.get('redirect_uri') != redirect_uri:
                # a server from before flai-be#288 finishes the login when the CLI polls
                if listener:
                    listener.close()
                    listener = None
                return self._legacy_login(data, open_browser=loopback)

            url_for_auth = self._auth_url(data, state)
            if listener:
                return self._finish_in_browser(listener, url_for_auth)
            return self._finish_with_pasted_code(url_for_auth)
        finally:
            if listener:
                listener.close()
            self._forget_temporary_token()

    def _start_login(self, redirect_uri: str) -> Optional[dict]:
        try:
            response = self.client.post(f'{self.service_url}', json={'name': gethostname(), 'redirect_uri': redirect_uri})
            data = loads(response)
        except Exception:
            print('Could not send request for initial token. Is correct host set?')
            return None

        self._deadline          = monotonic() + data['expiration_seconds']
        self._poll_wait_seconds = data['poll_interval_seconds']

        # the temporary token authenticates this CLI when it finishes the login
        self.config.flai_access_token = data['token']
        self.client.token = self.config.flai_access_token
        return data

    def _finish_in_browser(self, listener: _LoopbackListener, url_for_auth: str) -> Optional[bool]:
        if not self.open_url(url_for_auth):
            return None

        print(f'    Opening your browser to log in: {url_for_auth}')
        print('    *if it did not open, open this URL in a browser on this computer.')
        print('     To log in from another device, run the login again with --no-browser.')
        print(f' You have until {self._print_deadline()} to complete authentication. If you run out of time, try again.')

        if not listener.wait(self._deadline):
            print('    The login timed out.')
            print(NO_BROWSER_HINT)
            return False
        if not listener.succeeded:
            print(f'    {self._exchange_error or "The login could not be finished. Run the login again."}')
            return False
        return True

    def _finish_with_pasted_code(self, url_for_auth: str) -> bool:
        if not sys.stdin or not sys.stdin.isatty():
            print('    Logging in without a browser needs an interactive terminal to paste a code into.')
            print('    Run the login in a terminal, or set the access token (FLAI_ACCESS_TOKEN) instead.')
            return False

        print(f'    Open this URL in any browser and log in: {url_for_auth}')
        print('    After you click Continue, the page shows a code. Paste it here.')
        print(f' You have until {self._print_deadline()} to complete authentication. If you run out of time, try again.')

        # flai-be keeps the login after a wrong code, so a typo needs no new login; its exchange
        # rate limit keeps guessing out of reach either way
        for attempt in range(1, self._code_attempts + 1):
            code = input('    Code: ').strip()
            if code and self._exchange_code(code):
                return True
            if self._exchange_error:
                # not a wrong code: asking again would spend the user's tries on a code that may be right
                print(f'    {self._exchange_error}')
                return False
            if attempt == self._code_attempts or self.is_temporary_token_expired():
                break
            print('    That code did not work. Check it and paste it again.')

        print('    That code did not work, or the login expired. Run the login again.')
        return False

    def _exchange_code(self, code: str) -> bool:
        """Finish the login with the one-time code: trade the temporary token for the real one.

        One attempt only: flai-be spends the code on the first exchange that succeeds, so a retry
        after a lost answer could only fail, and a bounded request keeps the browser waiting briefly.

        Only a client error from flai-be (404 for a wrong or spent code, 401 once the login expired,
        422 for text that can't be a code) means the code was wrong. Anything else, a 429 from the
        exchange rate limit included, sets ``_exchange_error``.
        """
        self._exchange_error = None
        try:
            response = self.client.post_once(f'{self.service_url}/exchange', json={'code': code})
            self._usable_token = loads(response)['token']
            return True
        except FlaiApiError as e:
            if e.status_code == 429:
                self._exchange_error = 'Too many tries. Wait a minute, then run the login again.'
            elif not 400 <= e.status_code < 500:
                self._exchange_error = f'Flai could not finish the login (HTTP {e.status_code}). ' \
                                       'Try again in a few minutes.'
            return False
        except requests.RequestException:
            self._exchange_error = 'Could not reach Flai to finish the login. Check your connection and run the login again.'
            return False
        except Exception:
            self._exchange_error = 'Flai sent an unexpected answer. Run the login again.'
            return False

    def _legacy_login(self, data: dict, open_browser: bool) -> bool:
        """The polling login, for servers from before flai-be#288."""
        url_for_auth = self._auth_url(data)

        # browser options and prints
        if open_browser:
            is_open = self.open_url(url_for_auth)

            # browser is detected
            if is_open:
                print(f'    Opening window with URL: {url_for_auth}')
                print(f'    *if window was accidentally closed or you do not know were it opened, manually copy and open this URL in any browser.')

            # browser problems
            else:
                print(f'    Browser could not be opened. Please open given URL in any browser: {url_for_auth}')

        else:
            # headless
            print(f'    Open given URL in any browser: {url_for_auth}')

        print(f' You have until {self._print_deadline()} to complete authentication. If you run out of time, try again.')

        # wait for final token
        return self._pull_for_token()   # authentication successful / failed

    def _host(self) -> str:
        host = self._host_from_url(self.service_url)     # "api.flai.ai"
        return self._base_domain_simple(host)            # "app.flai.ai"

    def _app_url(self, path: str) -> str:
        return f'https://{self._host()}/{path}'

    def _auth_url(self, data: dict, state: Optional[str] = None) -> str:
        url = 'https://' + self._host() + '/' + self._auth_end_point + '?' + \
            f'request-id={data["token"].partition("|")[0]}'
        if state:
            url += f'&state={state}'
        return url

    def _print_deadline(self) -> str:
        return (datetime.now() + timedelta(seconds=max(0.0, self._deadline - monotonic()))).strftime("%H:%M:%S")

    def _forget_temporary_token(self) -> None:
        self.config.flai_access_token = ''
        self.client.token = self.config.flai_access_token

    def is_temporary_token_expired(self) -> bool:
        return monotonic() >= self._deadline


    def _pull_for_token(self) -> bool:
        is_token_set = False

        # pull until time expires or break ends loop (token was successfully generated)
        while not self.is_temporary_token_expired():
            try:
                response = self.client.get(f'{self.service_url}/exchange', skip_check=True)
                self._usable_token = response['token']   # if user get `Unauthenticated.` it will throw KeyError
                is_token_set = True
                break
            except KeyError:
                pass
            except TypeError:
                pass

            sleep(self._poll_wait_seconds)

        # reset variables
        self.config.flai_access_token = ''
        self.client.token = self.config.flai_access_token

        return is_token_set
    

    def get_useable_token(self) -> str:
        output_token = self._usable_token
        self._usable_token = ''
        return output_token
