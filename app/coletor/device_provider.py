"""Collector-only online provider. Microsoft passwords/tokens never enter the PC.

Construction/status without device state creates no credential and sends no
request. New activation requires server readiness and a person's click on the
official browser page; a software key (no TPM) also needs a native yes first.
Production TLS transport has one fixed origin, no redirect/cookie/proxy support.
"""
import base64
import ctypes
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import tempfile
import threading
import time
import uuid
import webbrowser

from .institutional_access import AccessDenied, OnlineResponse, OFFICIAL_ORIGIN, unique
from .local_settings import LocalSettings, user_settings_directory
from .protected_storage import windows_question
from .windows_device_key import WindowsDeviceKey, DeviceKeyError, TPM_PROVIDER, SOFTWARE_PROVIDER

PREFIX = '/api/frequency-collector/'
POLL = 'pairings/poll'
CANCEL = 'pairings/cancel'
PATHS = {PREFIX + p for p in ('config', 'pairings', POLL, CANCEL, 'pairings/claim', 'challenge', 'access', 'revoke', 'device-status', 'frequency', 'pending')}
JSON_TYPE = 'application/json'
# 43 unpadded base64url characters (32 bytes): key thumbprints, nonces, account keys, poll tokens, request hashes.
TOKEN_PATTERN = r'[A-Za-z0-9_-]{43}'
FREQUENCY_BYTES = 16 * 1024 * 1024
FREQUENCY_ERRORS = {'invalid-request', 'not-authorized', 'unavailable', 'revision-conflict', 'lease-busy', 'lease-fenced', 'paused', 'source-invalid', 'identity-review',
                    # The server cannot confirm an unchanged diary: the collector sends it whole.
                    'payload-required',
                    # The school removed the year, or its classes did not begin.
                    'year-closed'}


def launch_system_browser(url, new=2, *, platform=None, shell_execute=None):
    """Open a fixed-origin collector page using the Windows URL association.

    Python's webbrowser registry is unreliable in embedded pythonw.exe builds.
    ShellExecuteW uses the configured Windows HTTPS association directly.
    The native OS result proves dispatch, not that a page has loaded.
    """
    if (not isinstance(url, str)
            or not url.startswith(OFFICIAL_ORIGIN + '/frequency-collector/')):
        return False
    if (os.name if platform is None else platform) != 'nt':
        try:
            return bool(webbrowser.open(url, new=new))
        except (OSError, RuntimeError):
            return False
    try:
        shell = shell_execute
        if shell is None:
            shell = ctypes.windll.shell32.ShellExecuteW
            shell.restype = ctypes.c_void_p
        result = shell(None, 'open', url, None, None, 1)
        return result is not None and int(result) > 32
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def canonical_frequency(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


class FrequencyError(AccessDenied):
    """A sanitized operational code, never a backend exception or source data."""
    pass


def compact(value):
    return json.dumps(value, separators=(',', ':'), ensure_ascii=True).encode('ascii')


def decode(response):
    if not isinstance(response, OnlineResponse) or response.status != 200 or len(response.body) > 8192:
        raise AccessDenied('ACCESS_UNAVAILABLE')
    try:
        value = json.loads(response.body, object_pairs_hook=unique)
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except (ValueError, RecursionError):
        raise AccessDenied('INVALID_ACCESS_RESPONSE') from None


def thumbprint(public):
    raw = compact({name: public[name] for name in ('crv', 'kty', 'x', 'y')})
    return base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode('ascii').rstrip('=')


_TLS = None


def tls_context():
    """One verified TLS context for the program: building it reads the Windows certificate stores."""
    global _TLS
    if _TLS is None: _TLS = ssl.create_default_context()
    return _TLS


# A connection is used again only this soon after its last complete answer. The requests of a
# collection come in bursts (the online check, the status, the concession: a challenge and a signed
# request each), and every one opened its own TCP and TLS connection: about 270 per run. Within a
# burst the connection that has just answered is certainly alive; after a pause (a diary being
# read) a new one is opened, so a connection the network dropped meanwhile is never tried.
KEEP_SECONDS = 3


def _refused(reply, frequency, length, limit):
    """Anything but a bounded, uncompressed JSON answer with a status this request accepts."""
    return ((reply.status != 200 and not (frequency and reply.status in {400, 401, 403, 409, 503}))
            or reply.getheader('Content-Encoding') not in (None, 'identity')
            or not (reply.getheader('Content-Type') or '').lower().startswith(JSON_TYPE)
            or length is not None and (not length.isdigit() or int(length) > limit))


def _small_json(reply):
    """A refused answer's body when it is JSON of at most 8 KiB, else None."""
    raw_error = reply.read(8193)
    if len(raw_error) > 8192:
        return None
    try:
        return json.loads(raw_error, object_pairs_hook=unique)
    except (ValueError, TypeError, RecursionError):
        return None


def _not_configured(problem):
    """The official answer that collector access is not configured on the server."""
    return (isinstance(problem, dict) and set(problem) == {'error', 'code'}
            and problem['error'] == 'Collector access unavailable'
            and problem['code'] == 'ACCESS_NOT_CONFIGURED')


def _retired_pairing(reply, length):
    """The bounded JSON answer of a poll for a pairing the server no longer has."""
    return (reply.getheader('Content-Encoding') in (None, 'identity')
            and (reply.getheader('Content-Type') or '').lower().startswith(JSON_TYPE)
            and (length is None or length.isdigit() and int(length) <= 8192)
            and _small_json(reply) == {'error': 'Pairing unavailable'})


def _refusal_code(reply, path, length):
    """The code a refused answer is reported with."""
    # A specific, bounded, official 503 JSON response distinguishes
    # disabled server configuration from ordinary unavailability.
    if path == PREFIX + 'config' and reply.status == 503 and _not_configured(_small_json(reply)):
        return 'ACCESS_NOT_CONFIGURED'
    if path == PREFIX + POLL and reply.status == 403 and _retired_pairing(reply, length):
        return 'PAIRING_RETIRED'
    # http.client never follows redirects; no other origin contacted.
    if reply.status >= 500 or reply.status in {408, 429}:
        return 'ACCESS_UNAVAILABLE'
    if path == PREFIX + 'config' and reply.status == 404:
        return 'ACCESS_NOT_CONFIGURED'
    return 'ACCESS_REQUIRED'


class OfficialTransport:
    def __init__(self, *, connection=None, monotonic=time.monotonic):
        self._connection, self._monotonic = connection, monotonic
        self._guard = threading.Lock()
        self._kept, self._kept_at = None, 0.0

    def request(self, method, path, value=None):
        if path not in PATHS or method not in {'GET', 'POST'} or (method == 'GET') != (path == PREFIX + 'config'):
            raise AccessDenied('INVALID_ACCESS_REQUEST')
        frequency = path == PREFIX + 'frequency'
        limit = FREQUENCY_BYTES if frequency else 8192
        if frequency:
            payload = canonical_frequency(value)
        elif value is not None:
            payload = compact(value)
        else:
            payload = None
        if payload is not None and len(payload) > (FREQUENCY_BYTES if frequency else 2048):
            raise AccessDenied('INVALID_ACCESS_REQUEST')
        with self._guard:
            return self._exchange(method, path, payload, frequency, limit)

    def _connection_now(self):
        """The kept connection while it is recent, else a new one (the old one closed)."""
        connection, self._kept = self._kept, None
        if connection is not None and self._monotonic() - self._kept_at > KEEP_SECONDS:
            connection.close()
            connection = None
        if connection is None:
            connection = (self._connection or (lambda: http.client.HTTPSConnection(
                'admin.escolaieda.com', 443, timeout=10, context=tls_context())))()
        return connection

    def _exchange(self, method, path, payload, frequency, limit):
        connection = self._connection_now()
        keep = False
        try:
            connection.request(method, path, body=payload,
                               headers={'Accept': JSON_TYPE, 'Content-Type': JSON_TYPE, 'Cache-Control': 'no-store'})
            reply = connection.getresponse()
            length = reply.getheader('Content-Length')
            if _refused(reply, frequency, length, limit):
                raise AccessDenied(_refusal_code(reply, path, length))
            raw = reply.read(limit + 1)
            if len(raw) > limit:
                raise AccessDenied('INVALID_ACCESS_RESPONSE')
            # Only after a whole 200 answer the server did not close: anything else starts afresh.
            keep = reply.status == 200 and reply.isclosed() is True and reply.will_close is False
            return OnlineResponse(reply.status, OFFICIAL_ORIGIN + path, raw)
        except AccessDenied:
            raise
        except Exception:
            raise AccessDenied('ACCESS_UNAVAILABLE') from None
        finally:
            if keep:
                self._kept, self._kept_at = connection, self._monotonic()
            else:
                connection.close()


class DeviceMetadata:
    def __init__(self, directory=None):
        self.directory = Path(directory) if directory is not None else user_settings_directory()
        self.path = self.directory / 'device.json'
        self._settings = LocalSettings(self.directory)

    def read(self):
        try:
            with self.path.open('rb') as file:
                raw = file.read(2049)
        except FileNotFoundError:
            return None
        try:
            if len(raw) > 2048:
                raise ValueError()
            value = json.loads(raw, object_pairs_hook=unique)
            fields = {'version', 'state', 'deviceId', 'keyThumbprint', 'provider'}
            if value.get('state') in {'deletePending', 'revokedLocally'}:
                fields.add('serverRevoked')
                if type(value.get('serverRevoked')) is not bool:
                    raise ValueError()
            if (set(value) != fields
                    or type(value['version']) is not int or value['version'] != 1
                    or value['state'] not in {'active', 'unpaired', 'deletePending', 'revokedLocally'}
                    or value['provider'] not in {TPM_PROVIDER, SOFTWARE_PROVIDER}
                    or not isinstance(value['keyThumbprint'], str) or not re.fullmatch(TOKEN_PATTERN, value['keyThumbprint'])):
                raise ValueError()
            if value['state'] == 'unpaired' or value['state'] == 'deletePending' and value['deviceId'] is None:
                if value['deviceId'] is not None:
                    raise ValueError()
            elif str(uuid.UUID(value['deviceId'])) != value['deviceId']:
                raise ValueError()
            return value
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            raise AccessDenied('DEVICE_STATE_INVALID') from None

    def save(self, value):
        raw = compact(value)
        with self._settings._process_lock():
            handle, name = tempfile.mkstemp(prefix='.device-', suffix='.tmp', dir=self.directory)
            temporary = Path(name)
            try:
                with os.fdopen(handle, 'wb') as file:
                    file.write(raw)
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(temporary, self.path)
            finally:
                temporary.unlink(missing_ok=True)

    def remove(self):
        with self._settings._process_lock():
            self.path.unlink(missing_ok=True)


def software_key_confirmation():
    """The only question before the browser, and only on a computer whose Windows offers no key in
    the TPM: the software store is never used without a person's yes (docs/DEVICE_AUTH_DECISION.md).
    With a TPM key the authorization is the click in the Ecossistema alone (owner request 17/11/2026)."""
    return windows_question(
        'Este computador não tem o chip de segurança (TPM) disponível para guardar a chave do Coletor.\n\n'
        'Guardar a chave protegida pelo Windows, neste usuário?\n\n'
        'Depois do Sim, o navegador abre para você autorizar este computador no Ecossistema.',
        'Autorizar este computador — Coletor')


def _challenge_path(purpose):
    """The request a device challenge of this purpose signs."""
    if purpose == 'collector-frequency':
        return PREFIX + 'frequency'
    if purpose == 'collector-access':
        return PREFIX + 'access'
    return PREFIX + 'revoke'


class DeviceProvider:
    def __init__(self, directory=None, *, transport=None, key_factory=WindowsDeviceKey,
                 consent=software_key_confirmation, browser=launch_system_browser, clock=time.time):
        self._metadata = DeviceMetadata(directory)
        self._transport = transport or OfficialTransport()
        self._key_factory, self._consent, self._browser, self._clock = key_factory, consent, browser, clock
        self._key = self._state = self._pending = None
        self._lock = threading.RLock()
        self._closed = False

    def _request(self, suffix, value=None):
        response = self._transport.request('GET' if suffix == 'config' else 'POST', PREFIX + suffix, value)
        if response.url != OFFICIAL_ORIGIN + PREFIX + suffix:
            raise AccessDenied('INVALID_ACCESS_RESPONSE')
        return response

    def _load(self):
        if self._state is None:
            self._state = self._metadata.read()
        if self._state is None:
            raise AccessDenied('ACCESS_REQUIRED')
        if self._key is None:
            key = self._key_factory(provider=self._state['provider'])
            try:
                public = key.load()
                if thumbprint(public) != self._state['keyThumbprint']:
                    raise AccessDenied('DEVICE_STATE_INVALID')
                self._key = key
            except Exception:
                key.close()
                raise AccessDenied('DEVICE_KEY_UNAVAILABLE') from None
        return self._key

    def _proof(self, purpose, request_hash=None):
        key = self._load()
        request = {'deviceId': self._state['deviceId'], 'purpose': purpose}
        if purpose == 'collector-frequency':
            if not isinstance(request_hash, str) or not re.fullmatch(TOKEN_PATTERN, request_hash):
                raise AccessDenied('INVALID_ACCESS_REQUEST')
            request['requestHash'] = request_hash
        elif request_hash is not None:
            raise AccessDenied('INVALID_ACCESS_REQUEST')
        value = decode(self._request('challenge', request))
        expected = {'deviceId', 'generation', 'accountKey', 'keyThumbprint', 'nonce', 'audience', 'method', 'path', 'purpose', 'issuedAt', 'expiresAt'}
        if purpose == 'collector-frequency': expected.add('requestHash')
        if (set(value) != expected or value['deviceId'] != self._state['deviceId'] or value['keyThumbprint'] != self._state['keyThumbprint']
                or value['audience'] != OFFICIAL_ORIGIN or value['method'] != 'POST' or value['purpose'] != purpose
                or value['path'] != _challenge_path(purpose)
                or purpose == 'collector-frequency' and value.get('requestHash') != request_hash
                or type(value['generation']) is not int or value['generation'] < 1
                or any(type(value[n]) is not int for n in ('issuedAt', 'expiresAt'))
                or value['expiresAt'] - value['issuedAt'] != 60_000
                or value['issuedAt'] <= 0 or value['expiresAt'] <= value['issuedAt']
                or any(not isinstance(value[n], str) or not re.fullmatch(TOKEN_PATTERN, value[n]) for n in ('nonce', 'accountKey'))):
            raise AccessDenied('INVALID_DEVICE_CHALLENGE')
        # The server clock is authoritative for the 60-second nonce; local wall-clock
        # skew must never reject a newly issued HTTPS challenge. Server verifies TTL.
        fields = ('deviceId', 'generation', 'accountKey', 'keyThumbprint', 'nonce', 'audience', 'method', 'path', 'purpose', 'issuedAt', 'expiresAt')
        if purpose == 'collector-frequency': fields += ('requestHash',)
        content = compact([value[n] for n in fields])
        self._device_generation = value['generation']
        return {'deviceId': value['deviceId'], 'nonce': value['nonce'], 'signature': key.sign_challenge(content)}

    def storage_binding(self):
        """Private Python consumer only; a fresh challenge supplies generation."""
        with self._lock:
            self._load()
            if not getattr(self, '_device_generation', None):
                raise AccessDenied('ACCESS_REQUIRED')
            return self._state['deviceId'], self._device_generation

    def frequency_request(self, payload):
        with self._lock:
            if self._closed or not isinstance(payload, dict):
                raise AccessDenied('ACCESS_REQUIRED')
            raw = canonical_frequency(payload)
            if len(raw) > FREQUENCY_BYTES - 1024:
                raise FrequencyError('invalid-request')
            request_hash = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode('ascii').rstrip('=')
            proof = self._proof('collector-frequency', request_hash)
            response = self._request('frequency', {'proof': proof, 'payload': payload})
            try:
                if not isinstance(response.body, bytes) or len(response.body) > FREQUENCY_BYTES:
                    raise ValueError()
                value = json.loads(response.body, object_pairs_hook=unique)
                if not isinstance(value, dict) or value.get('contractVersion') != 2:
                    raise ValueError()
                if response.status != 200:
                    code = value.get('state')
                    raise FrequencyError(code if code in FREQUENCY_ERRORS else 'unavailable')
                if value.get('state') not in {'ready', 'committed'}:
                    raise ValueError()
                return value
            except FrequencyError:
                raise
            except (ValueError, TypeError, RecursionError):
                raise FrequencyError('unavailable') from None

    def collection_waiting(self, ticket):
        """Whether the Centro asked for a reading ("Coletar agora"): the short question of every
        minute, which the Ecossistema answers without its database. The ticket came with the last
        status, so the device signs nothing. No answer is a no: the next status brings the request."""
        try: return decode(self._request('pending', {'ticket': ticket})).get('pending') is True
        except AccessDenied: return False

    def public_status(self):
        with self._lock:
            return {'pairingCode': self._pending['displayCode']} if self._pending else {}

    def verify_online(self):
        with self._lock:
            if self._closed:
                raise AccessDenied('ACCESS_REQUIRED')
            if self._state is None:
                self._state = self._metadata.read()
            if self._state and self._state['state'] in {'deletePending', 'revokedLocally'}:
                # Status polling must be read-only for a checkpointed device.
                # Only explicit login/logout, protected by DesktopApi's queue
                # preflight, may resume the previously authorized removal.
                raise AccessDenied('ACCESS_CLEANUP_PENDING' if self._state['state'] == 'deletePending'
                                   else 'SERVER_REVOCATION_PENDING')
            if self._pending:
                self._poll_pairing()
            self._load()
            if self._state['state'] != 'active':
                raise AccessDenied('ACCESS_REQUIRED')
            return self._request('access', self._proof('collector-access'))

    def _poll_pairing(self):
        """Poll the pending pairing: claim it once a person completed it, else raise its state."""
        result = decode(self._request(POLL, {n: self._pending[n] for n in ('id', 'pollToken')}))
        if set(result) == {'contractVersion', 'state', 'deviceId'} and result['contractVersion'] == 1 and result['state'] == 'completed':
            try:
                device_id = str(uuid.UUID(result['deviceId']))
            except (ValueError, TypeError, AttributeError):
                raise AccessDenied('INVALID_ACCESS_RESPONSE') from None
            self._state = {**self._state, 'state': 'active', 'deviceId': device_id}
            self._metadata.save(self._state)
            if decode(self._request('pairings/claim', {n: self._pending[n] for n in ('id', 'pollToken')})) != {'claimed': True}:
                raise AccessDenied('PAIRING_PENDING')
            self._pending = None
        elif set(result) == {'contractVersion', 'state'} and result['contractVersion'] == 1 and result['state'] in {'pending', 'confirmed', 'exchanging'}:
            raise AccessDenied('PAIRING_PENDING')
        else:
            self._pending = None
            raise AccessDenied('ACCESS_REQUIRED')

    def _server_ready(self):
        ready = decode(self._request('config'))
        if (set(ready) != {'contractVersion', 'ready', 'serverTime'} or ready['contractVersion'] != 1
                or ready['ready'] is not True or type(ready['serverTime']) is not int):
            raise AccessDenied('ACCESS_NOT_CONFIGURED')
        return ready

    def open_official_login(self):
        with self._lock:
            if self._pending and self._reopen_pending():
                return
            # The server must be ready before any key exists. The decision itself is the click on
            # "Autorizar este computador" in the browser: a key the Ecossistema never accepted
            # authorizes nothing.
            ready = self._server_ready()
            self._state = self._metadata.read()
            if self._state and self._state['state'] in {'deletePending', 'revokedLocally'}:
                # A previous *explicit* removal already checkpointed this
                # device's deletion. Resume it instead of trapping login
                # forever. DesktopApi has checked the protected queue before
                # allowing this path. An unconfirmed server revocation or
                # a Windows key failure must still fail closed.
                self.close()
                self._state = self._metadata.read()
                if self._state is not None:
                    raise AccessDenied('ACCESS_CLEANUP_PENDING')
            if self._state:
                public = self._load().public_jwk()
                if self._state['state'] == 'active':
                    self._confirm_old_device_revoked()
            else:
                public, ready = self._new_key(ready)
            self._state = {**self._state, 'state': 'unpaired', 'deviceId': None}
            self._metadata.save(self._state)
            self._request_pairing(public, ready)

    def _reopen_pending(self):
        """True when the pending pairing was reopened or claimed; False once it is discarded."""
        # A failed browser dispatch must not strand an already-created
        # pairing or force device logout/key removal. Reopen the same
        # validated official URL, with no new consent or private data
        # exposed to JavaScript. Discard expired/rejected requests only
        # after the server's own poll says they are no longer pending.
        try:
            status = decode(self._request(POLL, {
                n: self._pending[n] for n in ('id', 'pollToken')}))
        except AccessDenied as error:
            # The live service returns 403 for an expired/retired
            # pairing instead of an explicit expired state. Only this
            # explicit login action may start afresh; outages retain
            # the request, and the new pairing still needs browser auth.
            if error.code != 'PAIRING_RETIRED':
                raise
            status = None
        if (status is not None and set(status) == {'contractVersion', 'state'}
                and status['contractVersion'] == 1
                and status['state'] in {'pending', 'confirmed', 'exchanging'}):
            url = (OFFICIAL_ORIGIN + '/frequency-collector/connect?pairing='
                   + self._pending['id'])
            if not self._browser(url, new=2):
                raise AccessDenied('LOGIN_UNAVAILABLE')
            return True
        if (status is not None and set(status) == {'contractVersion', 'state', 'deviceId'}
                and status['contractVersion'] == 1
                and status['state'] == 'completed'):
            self.verify_online()  # Claim once, without issuing a new key.
            return True
        if status is not None and (set(status) != {'contractVersion', 'state'}
                or status['contractVersion'] != 1
                or status['state'] not in {'expired', 'cancelled', 'denied'}):
            raise AccessDenied('INVALID_ACCESS_RESPONSE')
        self._pending = None
        return False

    def _confirm_old_device_revoked(self):
        # An earlier revocation can have reached the server even
        # when its acknowledgement was lost. Never assume success:
        # confirm the exact old device/key on the official server.
        try:
            revoked = decode(self._request('revoke', self._proof('collector-revoke'))) == {'revoked': True}
        except AccessDenied:
            revoked = False
        if not revoked:
            status = decode(self._request('device-status', {
                'deviceId': self._state['deviceId'],
                'keyThumbprint': self._state['keyThumbprint']}))
            if status != {'revoked': True}:
                raise AccessDenied('SERVER_REVOCATION_PENDING')

    def _new_key(self, ready):
        """A new device key, in the TPM or, after a person's yes, in the software store.
        Returns its public key and the server readiness its pairing request carries."""
        provider = TPM_PROVIDER
        key = self._key_factory(provider=provider)
        try:
            try:
                public = key.load()
            except DeviceKeyError:
                public = key.create(activation_authorized=True)
        except DeviceKeyError:
            key.close()
            if not self._consent():
                raise AccessDenied('DEVICE_KEY_UNAVAILABLE') from None
            # The request carries the server's time: read it again after a person's answer.
            ready = self._server_ready()
            provider = SOFTWARE_PROVIDER
            key = self._key_factory(provider=provider)
            # As in the TPM: a key this Windows user already has there is used again. Its record
            # (device.json) may be gone, a cleared data folder for instance, and creating another
            # under the same name fails: this computer could then never be authorized again.
            try:
                public = key.load()
            except DeviceKeyError:
                public = key.create(activation_authorized=True)
        self._key = key
        self._state = {'version': 1, 'state': 'unpaired', 'deviceId': None, 'keyThumbprint': thumbprint(public), 'provider': provider}
        return public, ready

    def _request_pairing(self, public, ready):
        """Ask the official server to pair this key, then open its page for a person to authorize."""
        pair_id, nonce, issued = str(uuid.uuid4()), secrets.token_urlsafe(32), ready['serverTime']
        body = compact([pair_id, thumbprint(public), nonce, OFFICIAL_ORIGIN, 'POST', PREFIX+'pairings', 'collector-pairing', issued, issued+120_000])
        request = {'id': pair_id, 'publicKey': public, 'nonce': nonce, 'issuedAt': issued, 'expiresAt': issued+120_000,
                   'signature': self._key.sign_challenge(body)}
        result = decode(self._request('pairings', request))
        expected_url = OFFICIAL_ORIGIN + '/frequency-collector/connect?pairing=' + pair_id
        if (set(result) != {'contractVersion', 'id', 'pollToken', 'displayCode', 'browserUrl'} or result['contractVersion'] != 1
                or result['id'] != pair_id or result['browserUrl'] != expected_url
                or not isinstance(result['pollToken'], str) or not re.fullmatch(TOKEN_PATTERN, result['pollToken'])
                or not isinstance(result['displayCode'], str) or not re.fullmatch(r'\d{6}', result['displayCode'], re.ASCII)):
            raise AccessDenied('INVALID_ACCESS_RESPONSE')
        self._pending = {n: result[n] for n in ('id', 'pollToken', 'displayCode')}
        self._closed = False
        if not self._browser(expected_url, new=2):
            raise AccessDenied('LOGIN_UNAVAILABLE')

    def _stored_key(self):
        """The device's key opened from Windows for its removal, or None when Windows no longer has it."""
        key = self._key_factory(provider=self._state['provider'])
        try:
            public = key.load()
            if thumbprint(public) != self._state['keyThumbprint']:
                raise AccessDenied('DEVICE_STATE_INVALID')
        except DeviceKeyError as error:
            key.close()
            if error.code != 'DEVICE_KEY_MISSING':
                raise AccessDenied('ACCESS_CLEANUP_PENDING') from None
            return None  # Checkpointed deletion is idempotent; no generic-error fallback.
        return key

    def _delete_local(self):
        key = self._key
        if key is None:
            key = self._stored_key()
        if key is not None:
            if thumbprint(key.public_jwk()) != self._state['keyThumbprint']:
                raise AccessDenied('DEVICE_STATE_INVALID')
            try:
                key.forget(removal_authorized=True)
            except DeviceKeyError:
                raise AccessDenied('ACCESS_CLEANUP_PENDING') from None
        self._key = None
        if self._state['serverRevoked'] or self._state['deviceId'] is None:
            self._metadata.remove()
            self._state = None
        else:
            self._state = {**self._state, 'state': 'revokedLocally'}
            self._metadata.save(self._state)
            raise AccessDenied('SERVER_REVOCATION_PENDING')

    def removal_status(self):
        """Read only public cleanup metadata; never open/create a key or contact a service."""
        with self._lock:
            state = self._metadata.read()
            return {} if state is None else {name: state[name] for name in ('state', 'deviceId')}

    def close(self):
        with self._lock:
            self._closed = True
            if self._state is None:
                self._state = self._metadata.read()
            if self._state is None:
                return
            if self._state['state'] == 'deletePending':
                self._delete_local()
                return
            if self._state['state'] == 'revokedLocally':
                result = decode(self._request('device-status', {'deviceId': self._state['deviceId'], 'keyThumbprint': self._state['keyThumbprint']}))
                if set(result) == {'revoked'} and result['revoked'] is True:
                    self._metadata.remove()
                    self._state = None
                    return
                self._browser(OFFICIAL_ORIGIN+'/frequency-collector/revoke?device='+self._state['deviceId'], new=2)
                raise AccessDenied('SERVER_REVOCATION_PENDING')
            confirmed = self._state['deviceId'] is None
            if self._pending:
                pending, self._pending = self._pending, None
                try:
                    result = decode(self._request(CANCEL, {n: pending[n] for n in ('id', 'pollToken')}))
                    confirmed = set(result) == {'cancelled'} and result['cancelled'] is True
                except Exception:
                    pass
            if self._state['deviceId'] is not None:
                try:
                    result = decode(self._request('revoke', self._proof('collector-revoke')))
                    confirmed = set(result) == {'revoked'} and result['revoked'] is True
                except Exception:
                    pass  # Offline logout must still delete the local key.
            self._state = {**self._state, 'state': 'deletePending', 'serverRevoked': confirmed}
            self._metadata.save(self._state)  # Durable checkpoint precedes NCryptDeleteKey.
            self._delete_local()

    def release(self):
        with self._lock:
            # Closing the program retains its authorized device. Pending polling
            # secrets never persist; a pending row expires in ten minutes.
            if self._key is not None:
                self._key.close()
                self._key = None
            if self._pending:
                try:
                    if decode(self._request(CANCEL, {n: self._pending[n] for n in ('id', 'pollToken')})) == {'cancelled': True} and self._state:
                        self._state = {**self._state, 'state': 'unpaired', 'deviceId': None}
                        self._metadata.save(self._state)
                except Exception:
                    pass  # An unclaimed device cannot authorize an operation.
            self._pending = None
