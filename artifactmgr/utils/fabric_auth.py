import base64
import gzip
import hashlib
import json
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import cryptography
import jwt
import requests

from artifactmgr.apps.apiuser.models import ApiUser, TaskTimeoutTracker
from artifactmgr.utils import mldsa
from artifactmgr.utils.api_logger import consoleLogger


def get_oidc_sub_from_cookie(cookie: str) -> str | None:
    try:
        # get base64 encoded gzipped vouch JWT
        base64_encoded_gzip_vouch_jwt = cookie
        # decode base64
        encoded_gzip_vouch_jwt_bytes = base64.urlsafe_b64decode(base64_encoded_gzip_vouch_jwt)
        # gzip decompress
        vouch_jwt_bytes = gzip.decompress(encoded_gzip_vouch_jwt_bytes)
        # decode bytes
        vouch_jwt = vouch_jwt_bytes.decode('utf-8')
        # decode JWT using Vouch Proxy secret key (do not verify aud)
        vouch_json = jwt.decode(
            jwt=vouch_jwt,
            key=os.getenv('VOUCH_JWT_SECRET'),
            algorithms=["HS256"],
            options={"verify_aud": False}
        )
        # vouch_jwt holder for decoded JWT
        oidc_sub = vouch_json.get('CustomClaims').get('sub')
        return oidc_sub
    except Exception:
        consoleLogger.exception('fabric_auth: could not decode the Vouch cookie into an OIDC subject')
        return None


# Seconds to wait on the credential manager when reading /credmgr/certs.
CM_CERTS_TIMEOUT_SECONDS = 5

# Minimum seconds between /credmgr/certs re-reads triggered by a token naming a 'kid' the
# cache does not hold, or by the cache having timed out. An unknown kid may mean the cache
# missed a key rollover, but the kid is caller-controlled, and a timed-out cache is hit by
# every request, so without a bound each of them would cost an outbound request.
JWKS_KID_MISS_REFETCH_SECONDS = 60

# How long the cached key set may keep verifying tokens past its timeout while the credential
# manager cannot be re-read: seconds since the last successful read (the row's last_updated,
# which only a successful read moves). Past it the keys are refused and tokens fail closed.
# Override with the CM_JWKS_MAX_STALE_SECONDS environment variable.
CM_JWKS_MAX_STALE_SECONDS_DEFAULT = 7 * 24 * 3600


def _max_stale_seconds_from_env() -> int:
    """CM_JWKS_MAX_STALE_SECONDS: unset means the default; anything that is not a non-negative
    integer (empty, negative, text) logs one warning and also means the default."""
    raw = os.getenv('CM_JWKS_MAX_STALE_SECONDS')
    if raw is None:
        return CM_JWKS_MAX_STALE_SECONDS_DEFAULT
    try:
        value = int(raw)
        if value >= 0:
            return value
    except ValueError:
        pass
    consoleLogger.warning('fabric_auth: ignoring CM_JWKS_MAX_STALE_SECONDS=%r, which is not a non-negative '
                          'integer; using %s', raw, CM_JWKS_MAX_STALE_SECONDS_DEFAULT)
    return CM_JWKS_MAX_STALE_SECONDS_DEFAULT


CM_JWKS_MAX_STALE_SECONDS = _max_stale_seconds_from_env()

# Member of the cached PSK value recording when a re-read was last started (epoch
# seconds). Kept apart from last_updated so a failed re-read counts against the cooldown
# without extending the cached keys' timeout.
JWKS_KID_MISS_CLAIM = 'kid_miss_refetch_at'


# Seconds to wait on the credential manager when reading the token revocation list.
CM_TRL_TIMEOUT_SECONDS = 5

# Server-side failures that reject every bearer token repeat on every request; log each at most
# once per this many seconds per process.
LOG_THROTTLE_SECONDS = 60
_log_lock = threading.Lock()
_last_logged: dict = {}


def _log_throttled(key: str, log, message: str, *args) -> None:
    now = time.monotonic()
    with _log_lock:
        last = _last_logged.get(key)
        if last is not None and now - last < LOG_THROTTLE_SECONDS:
            return
        _last_logged[key] = now
    log(message, *args)


class JwksUnavailable(Exception):
    """No credential manager key set may be used right now. Not the caller's fault: the token is
    refused without a client-facing "invalid token" log."""


class RevocationListUnavailable(Exception):
    """No token revocation list has ever been read, so no bearer token can be checked."""


def _cached_jwks_keys(psk) -> list:
    """
    Read the cached credential-manager key set from the PSK row.

    Accepts the current shape (a JWK object carrying the whole set under 'keys', see
    _jwks_cache_value) and the shape written before kid selection (a bare JWK object).
    """
    try:
        cached = json.loads(psk.value)
    except (TypeError, ValueError):
        return []
    if isinstance(cached, dict) and isinstance(cached.get('keys'), list):
        return cached['keys']
    if isinstance(cached, dict) and cached:
        return [cached]
    return []


def _first_rsa_key(jwks_keys: list) -> dict | None:
    return next((k for k in jwks_keys if k.get('kty') == 'RSA'), None)


def _jwks_cache_value(jwks_keys: list, kid_miss_refetch_at: float | None = None) -> str:
    """
    Serialize the key set for the PSK row.

    The first RSA key's members stay at the top level, with the full set beside them under
    'keys' in the published order. A release from before kid selection parses the row as a
    single JWK and ignores 'keys', so a rollback keeps verifying tokens instead of failing
    until the row times out. That release cannot load a post-quantum (AKP) key, so the
    top level is the first RSA key, not the first key listed. If the set has no RSA key the
    row holds only 'keys', and a rollback to such a release is unsupported.
    """
    value = {**(_first_rsa_key(jwks_keys) or {}), 'keys': jwks_keys}
    if kid_miss_refetch_at is not None:
        value[JWKS_KID_MISS_CLAIM] = kid_miss_refetch_at
    return json.dumps(value)


def _fetch_jwks_keys(session) -> list:
    api_call = session.get(url=os.getenv('FABRIC_CREDENTIAL_MANAGER') + '/credmgr/certs',
                           timeout=CM_CERTS_TIMEOUT_SECONDS)
    api_call.raise_for_status()
    body = api_call.json()
    jwks_keys = body.get('keys') if isinstance(body, dict) else None
    if not isinstance(jwks_keys, list) or not jwks_keys or not all(isinstance(k, dict) for k in jwks_keys):
        raise ValueError('/credmgr/certs did not return a non-empty list of keys')
    kids = [k['kid'] for k in jwks_keys if isinstance(k.get('kid'), str) and k['kid']]
    if len(kids) != len(set(kids)):
        raise ValueError('/credmgr/certs lists two keys with the same kid')
    return jwks_keys


def _kid_absent(jwks_keys: list, kid: str | None) -> bool:
    return bool(kid) and not any(k.get('kid') == kid for k in jwks_keys)


def _last_jwks_read_started(psk) -> datetime:
    """The later of the last successful key read and the last kid-miss re-read claimed."""
    latest = psk.last_updated
    try:
        claimed = json.loads(psk.value).get(JWKS_KID_MISS_CLAIM)
    except (TypeError, ValueError, AttributeError):
        return latest
    if isinstance(claimed, (int, float)) and not isinstance(claimed, bool):
        latest = max(latest, datetime.fromtimestamp(claimed, timezone.utc))
    return latest


def _refetch_allowed(psk) -> bool:
    age = (datetime.now(timezone.utc) - _last_jwks_read_started(psk)).total_seconds()
    return age >= JWKS_KID_MISS_REFETCH_SECONDS


def _claim_refetch(psk, jwks_keys: list) -> bool:
    """
    Record a re-read (kid miss or timed-out cache) in the PSK row before making it.

    One compare-and-set UPDATE: of several workers holding the same row, only the first wins
    and fetches, and the claim stands even if the fetch fails, so a failing credential manager
    still sees at most one re-read per cooldown. last_updated is left alone so the
    cached keys' timeout is not extended by a re-read that may fail.
    """
    claimed = _jwks_cache_value(jwks_keys, datetime.now(timezone.utc).timestamp())
    won = TaskTimeoutTracker.objects.filter(
        pk=psk.pk, value=psk.value, last_updated=psk.last_updated).update(value=claimed)
    if won == 1:
        psk.value = claimed
    return won == 1


def _refresh_jwks_keys(psk, session) -> list:
    """
    Read the key set and store it, if this worker's claim is still the row's latest write.

    The store is conditional on the row still holding the claim value this worker wrote, so a
    read that finishes late cannot overwrite the result of a newer one; the keys it fetched
    are still used for the request that made it.
    """
    jwks_keys = _fetch_jwks_keys(session)
    value, now = _jwks_cache_value(jwks_keys), datetime.now(timezone.utc)
    stored = TaskTimeoutTracker.objects.filter(pk=psk.pk, value=psk.value).update(value=value, last_updated=now)
    if stored == 1:
        psk.value, psk.last_updated = value, now
    return jwks_keys


# ML-DSA parameter sets whose keys are accepted; ML-DSA-44 and -87 keys are refused. The one
# place to widen it.
MLDSA_ALGORITHMS = ("ML-DSA-65",)

_mldsa_unavailable_logged = False
_mldsa_unavailable_lock = threading.Lock()


def _signing_key_for(jwks_keys: list, kid: str | None) -> dict:
    """
    Pick the key set entry matching the token's 'kid'.

    A kid that matches nothing is rejected; it never falls back to another key, and a set
    listing the kid twice is refused as ambiguous. A token that names no kid at all uses the
    first RSA key, never a post-quantum key. The messages name no key material: the rejection
    is logged.
    """
    if kid:
        matches = [key for key in jwks_keys if key.get('kid') == kid]
        if len(matches) > 1:
            raise jwt.PyJWKError('more than one credential manager key matches the token kid')
        if not matches:
            raise jwt.PyJWKError('no credential manager signing key matches the token kid')
        return matches[0]
    key = _first_rsa_key(jwks_keys)
    if key is None:
        raise jwt.PyJWKError('the credential manager key set has no RSA key')
    return key


def _verification_key_for(jwk: dict) -> tuple:
    """
    The key to verify with and the only algorithms the token may use, from the key itself.

    The token's own 'alg' header never selects anything: jwt.decode is given this list and
    refuses a token that names another algorithm. RSA keys are RS256 only. AKP keys are
    ML-DSA, parameter sets in MLDSA_ALGORITHMS only, and only when this runtime supports
    ML-DSA. Any other key type is refused, never parsed. Messages carry no key material.
    """
    global _mldsa_unavailable_logged
    kty = jwk.get('kty')
    if kty == 'RSA':
        if jwk.get('alg', 'RS256') != 'RS256':
            raise jwt.PyJWKError('the credential manager RSA key is not an RS256 key')
        return jwt.PyJWK(jwk).key, ['RS256']
    if kty == mldsa.KTY:
        alg = jwk.get('alg')
        if alg not in MLDSA_ALGORITHMS:
            raise jwt.PyJWKError('the credential manager key named by the token kid uses an unsupported ML-DSA parameter set')
        if not mldsa.is_supported():
            with _mldsa_unavailable_lock:
                first = not _mldsa_unavailable_logged
                _mldsa_unavailable_logged = True
            if first:
                consoleLogger.warning(
                    'fabric_auth: ML-DSA is not available in this runtime (cryptography %s); '
                    'tokens signed with it are rejected, RS256 tokens are unaffected',
                    cryptography.__version__)
            raise jwt.PyJWKError('ML-DSA is not available in this runtime')
        return mldsa.from_jwk(jwk), [alg]
    raise jwt.PyJWKError('the credential manager key named by the token kid has an unsupported key type')


def _usable_cached_keys(psk, jwks_keys: list) -> list:
    """
    The cached keys, if they may still verify tokens.

    Within the timeout they always may. Past it they may for CM_JWKS_MAX_STALE_SECONDS since
    the last successful read, after which every bearer token is refused rather than checked
    against keys the credential manager may have rotated away.
    """
    if psk.timed_out():
        age = (datetime.now(timezone.utc) - psk.last_updated).total_seconds()
        if age > CM_JWKS_MAX_STALE_SECONDS:
            _log_throttled(
                'jwks-ceiling', consoleLogger.error,
                'fabric_auth: the cached credential manager keys were last read %s, more than '
                'CM_JWKS_MAX_STALE_SECONDS=%s ago, and /credmgr/certs cannot be read: rejecting every '
                'bearer token until it can', psk.last_updated.isoformat(), CM_JWKS_MAX_STALE_SECONDS)
            raise JwksUnavailable('cached credential manager keys are past the staleness ceiling')
    return jwks_keys


def _load_jwks_keys(psk, session, kid: str | None) -> list:
    """
    The key set to verify with, re-reading /credmgr/certs only when it is worth a request.

    A re-read is made when nothing is cached, when the cache has timed out, or when the token
    names a kid the cache does not hold. All three share one compare-and-set claim and one
    cooldown, so across all workers at most one re-read is made per JWKS_KID_MISS_REFETCH_SECONDS
    and everyone else keeps using the cached keys meanwhile. If a re-read of a timed-out cache
    fails, the cached keys keep verifying (see _usable_cached_keys), with one warning per failed
    re-read. A failed kid-miss re-read leaves the unknown kid rejected. With nothing cached at
    all there is nothing to fall back on: tokens are refused until a read succeeds.
    """
    jwks_keys = _cached_jwks_keys(psk)
    if not jwks_keys:
        return _first_read_of_jwks_keys(psk, session)
    expired = psk.timed_out()
    if not expired and not _kid_absent(jwks_keys, kid):
        return jwks_keys
    if not _refetch_allowed(psk):
        return _usable_cached_keys(psk, jwks_keys)
    if not _claim_refetch(psk, jwks_keys):
        # Another worker changed the row first; use whatever keys it holds now.
        psk.refresh_from_db()
        return _usable_cached_keys(psk, _cached_jwks_keys(psk) or jwks_keys)
    try:
        return _refresh_jwks_keys(psk, session)
    except Exception as exc:
        if not expired:
            raise
        consoleLogger.warning(
            'fabric_auth: could not re-read the credential manager keys (%s: %s); last successful read %s',
            type(exc).__name__, exc, psk.last_updated.isoformat())
        return _usable_cached_keys(psk, jwks_keys)


def _first_read_of_jwks_keys(psk, session) -> list:
    """No keys cached (first boot, or a row that never held a key set): same claim and cooldown."""
    if _refetch_allowed(psk) and _claim_refetch(psk, []):
        try:
            return _refresh_jwks_keys(psk, session)
        except Exception as exc:
            _log_throttled(
                'jwks-first-read', consoleLogger.error,
                'fabric_auth: no credential manager keys are cached and /credmgr/certs could not be read '
                '(%s: %s); rejecting every bearer token until it can', type(exc).__name__, exc)
            raise JwksUnavailable('no credential manager keys cached') from exc
    # Inside the cooldown, or another worker holds the claim: use what it stored, if anything.
    psk.refresh_from_db()
    jwks_keys = _cached_jwks_keys(psk)
    if not jwks_keys:
        raise JwksUnavailable('no credential manager keys cached')
    return jwks_keys


def get_oidc_sub_from_token(token: str) -> str | None:
    s = requests.Session()
    try:
        kid = jwt.get_unverified_header(token).get('kid')
        psk = TaskTimeoutTracker.objects.get(name=os.getenv('PSK_NAME'))
        jwks_keys = _load_jwks_keys(psk, s, kid)
        public_signing_key, algorithms = _verification_key_for(_signing_key_for(jwks_keys, kid))
        token_json = jwt.decode(
            jwt=token,
            key=public_signing_key,
            algorithms=algorithms,
            options={"verify_aud": False}
        )
        oidc_sub = token_json.get('sub')
    except JwksUnavailable:
        # Already logged (rate limited) where it happened; not a bad token.
        oidc_sub = None
    except jwt.PyJWTError as exc:
        # Client input (malformed, expired or wrongly signed token), not a server fault.
        consoleLogger.warning('fabric_auth: rejected a bearer token that is not a valid FABRIC JWT: %s', exc)
        oidc_sub = None
    except Exception:
        consoleLogger.exception('fabric_auth: could not decode the bearer token into an OIDC subject')
        oidc_sub = None

    s.close()
    return oidc_sub


def auth_user_by_cookie(cookie: str) -> ApiUser:
    """
    Use cookie to authorize user
    - get user uuid from core-api using cookie
    - with user uuid populate user information from core-api /people/{uuid}?as_self=true
    """
    s = requests.Session()
    try:
        s.cookies.set(os.getenv('VOUCH_COOKIE_NAME'), cookie)
        whoami = s.get(url=os.getenv('FABRIC_CORE_API') + '/whoami')
        api_user_uuid = whoami.json().get('results', [])[0].get('uuid', os.getenv('API_USER_ANON_UUID'))
        if api_user_uuid and api_user_uuid != os.getenv('API_USER_ANON_UUID'):
            api_user = ApiUser.objects.filter(uuid=api_user_uuid).first()
            if not api_user:
                api_user = ApiUser()
            api_user.uuid = api_user_uuid
            fab_person = s.get(url=os.getenv('FABRIC_CORE_API') + '/people/{0}?as_self=true'.format(api_user.uuid))
            api_user.affiliation = fab_person.json().get('results', [])[0].get('affiliation')
            api_user.email = fab_person.json().get('results', [])[0].get('email')
            api_user.name = fab_person.json().get('results', [])[0].get('name')
            api_user.cilogon_id = fab_person.json().get('results', [])[0].get('cilogon_id')
            api_user.access_type = ApiUser.COOKIE
            projects = []
            fabric_roles = []
            for r in fab_person.json().get('results', [])[0].get('roles'):
                if is_valid_uuid(r.get('name')[:-3]):
                    projects.append(r.get('name')[:-3])
                    continue
                else:
                    fabric_roles.append(r.get('name'))

            api_user.projects = list(set(projects))
            api_user.fabric_roles = list(set(fabric_roles))
        else:
            api_user = ApiUser.objects.filter(uuid=os.getenv('API_USER_ANON_UUID')).first()
    except Exception:
        consoleLogger.exception('fabric_auth: cookie authentication failed; falling back to the anonymous user')
        api_user = ApiUser.objects.filter(uuid=os.getenv('API_USER_ANON_UUID')).first()
    s.close()
    return api_user


def auth_user_by_token(token):
    """
    Use token to authorize user
    - get user uuid from core-api using cookie
    - with user uuid populate user information from core-api /people/{uuid}?as_self=true
    """
    s = requests.Session()
    try:
        s.headers['Authorization'] = 'Bearer {0}'.format(token)
        whoami = s.get(url=os.getenv('FABRIC_CORE_API') + '/whoami')
        api_user_uuid = whoami.json().get('results', [])[0].get('uuid', os.getenv('API_USER_ANON_UUID'))
        if api_user_uuid and api_user_uuid != os.getenv('API_USER_ANON_UUID'):
            api_user = ApiUser.objects.filter(uuid=api_user_uuid).first()
            if not api_user:
                api_user = ApiUser()
            api_user.uuid = api_user_uuid
            fab_person = s.get(url=os.getenv('FABRIC_CORE_API') + '/people/{0}?as_self=true'.format(api_user.uuid))
            api_user.affiliation = fab_person.json().get('results', [])[0].get('affiliation')
            api_user.email = fab_person.json().get('results', [])[0].get('email')
            api_user.name = fab_person.json().get('results', [])[0].get('name')
            api_user.cilogon_id = fab_person.json().get('results', [])[0].get('cilogon_id')
            api_user.access_type = ApiUser.TOKEN
            projects = []
            fabric_roles = []
            for r in fab_person.json().get('results', [])[0].get('roles'):
                if is_valid_uuid(r.get('name')[:-3]):
                    projects.append(r.get('name')[:-3])
                    continue
                else:
                    fabric_roles.append(r.get('name'))

            api_user.projects = list(set(projects))
            api_user.fabric_roles = list(set(fabric_roles))
        else:
            api_user = ApiUser.objects.filter(uuid=os.getenv('API_USER_ANON_UUID')).first()
    except Exception:
        consoleLogger.exception('fabric_auth: token authentication failed; falling back to the anonymous user')
        api_user = ApiUser.objects.filter(uuid=os.getenv('API_USER_ANON_UUID')).first()
    s.close()
    return api_user


def is_token_revoked(token: str) -> bool:
    """
    Check all incoming tokens against a token revocation list (TRL)

    Fails closed: if no list has ever been read, or the token cannot be hashed, it counts as revoked.
    """
    try:
        revocation_list = get_token_revocation_list()
    except RevocationListUnavailable:
        return True
    try:
        token_hash = hashlib.new('sha256')
        token_hash.update(token.encode())
        if token_hash.hexdigest() in revocation_list:
            return True
    except Exception:
        consoleLogger.exception(
            'fabric_auth: token revocation check failed; failing CLOSED - treating the token as revoked')
        return True
    return False


def _cached_revocation_list(trl):
    """The list in the TRL row, or None if the row has never held one."""
    try:
        cached = json.loads(trl.value)
    except (TypeError, ValueError):
        return None
    return cached if isinstance(cached, list) else None


def _revocation_list_due(trl, cached) -> bool:
    """
    Whether the list should be read now.

    A row holding a list is due once it has timed out. A row holding none is due unless a read
    is in flight or just failed, which _claim_revocation_list_read marks by moving last_updated
    into the future; a row that never held a list but has a fresh last_updated (v1.16.5 writes
    the JSON `null` with a fresh timestamp when the credential manager answers without data)
    is due at once.
    """
    if cached is None:
        return trl.last_updated <= datetime.now(timezone.utc)
    return trl.timed_out()


def _claim_revocation_list_read(trl, cached=None) -> bool:
    """
    One compare-and-set UPDATE that starts the cooldown for a read of the list.

    Of several workers holding the same row only one wins. Only last_updated moves, so the
    stored value keeps the plain list shape an older release reads and the last-known list stays
    in use. With a list in the row, last_updated is set so that the row times out again
    JWKS_KID_MISS_REFETCH_SECONDS from now whatever TRL_TIMEOUT_IN_SECONDS is (it may lie in the
    future when that is shorter); with none, it is set that far into the future.
    """
    now = datetime.now(timezone.utc)
    cooldown = timedelta(seconds=JWKS_KID_MISS_REFETCH_SECONDS)
    claimed_at = now + cooldown if cached is None else now + cooldown - timedelta(seconds=int(trl.timeout_in_seconds))
    won = TaskTimeoutTracker.objects.filter(
        pk=trl.pk, value=trl.value, last_updated=trl.last_updated).update(last_updated=claimed_at)
    if won == 1:
        trl.last_updated = claimed_at
    return won == 1


def _revocation_read_marker(trl_name):
    return {'uuid': str(uuid.uuid5(uuid.NAMESPACE_URL, 'artifact-manager:' + trl_name + ':last-read')),
            'name': trl_name + '.last_read'}


def _record_revocation_list_read(trl, when) -> None:
    """Remember the time of the last successful read in a row of its own: last_updated of the list
    row is the claim clock, and its value must stay a bare list."""
    marker = _revocation_read_marker(trl.name)
    TaskTimeoutTracker.objects.update_or_create(uuid=marker['uuid'], defaults={
        'name': marker['name'], 'description': 'Last successful read of the token revocation list',
        'timeout_in_seconds': 0, 'last_updated': when, 'value': None})


def _revocation_list_age(trl) -> str:
    marker = TaskTimeoutTracker.objects.filter(uuid=_revocation_read_marker(trl.name)['uuid']).first()
    if marker is None:
        return 'of unknown age (read before this was recorded)'
    return 'read %s ago' % timedelta(seconds=int((datetime.now(timezone.utc) - marker.last_updated).total_seconds()))


def _fetch_revocation_list(session) -> list:
    api_call = session.get(url=os.getenv('FABRIC_CREDENTIAL_MANAGER') + '/credmgr/tokens/revoke_list',
                           timeout=CM_TRL_TIMEOUT_SECONDS)
    api_call.raise_for_status()
    body = api_call.json()
    data = body.get('data') if isinstance(body, dict) else None
    if not isinstance(data, list) or not all(isinstance(h, str) for h in data):
        raise ValueError('/credmgr/tokens/revoke_list did not return a list of token hashes')
    return data


def get_token_revocation_list() -> [str]:
    """
    The token revocation list (TRL), re-read from the credential manager at an interval.

    A re-read goes through the compare-and-set claim and the 60 second cooldown, with a 5 second
    timeout, and a response that is not a list of strings never replaces the cached list. If a
    re-read fails the last-known list keeps being used, with a warning giving its real age. If no
    list has ever been read (an empty row, or a stored `null` or object), raises
    RevocationListUnavailable: bearer tokens are refused rather than accepted unchecked.
    """
    trl = TaskTimeoutTracker.objects.get(name=os.getenv('TRL_NAME'))
    cached = _cached_revocation_list(trl)
    if not _revocation_list_due(trl, cached):
        # Fresh, or inside the cooldown of a read that failed or is in flight.
        if cached is None:
            raise RevocationListUnavailable('no token revocation list has been read')
        return list(cached)
    s = requests.Session()
    try:
        if _claim_revocation_list_read(trl, cached):
            try:
                revocation_list = _fetch_revocation_list(s)
                now = datetime.now(timezone.utc)
                # Fresh for max(timeout, cooldown): a timeout under the cooldown must not let every
                # request read. Conditional on the row still holding this worker's claim, so a read
                # that finishes late cannot overwrite a newer one.
                fresh_at = now + max(timedelta(seconds=JWKS_KID_MISS_REFETCH_SECONDS)
                                     - timedelta(seconds=int(trl.timeout_in_seconds)), timedelta(0))
                stored = TaskTimeoutTracker.objects.filter(
                    pk=trl.pk, value=trl.value, last_updated=trl.last_updated).update(
                    value=json.dumps(revocation_list), last_updated=fresh_at)
                if stored == 1:
                    _record_revocation_list_read(trl, now)
                return list(revocation_list)
            except Exception as exc:
                if cached is not None:
                    consoleLogger.warning(
                        'fabric_auth: could not re-read the token revocation list (%s: %s); '
                        'using the last-known list, %s', type(exc).__name__, exc, _revocation_list_age(trl))
                else:
                    _log_throttled(
                        'trl-never-read', consoleLogger.error,
                        'fabric_auth: no token revocation list has ever been read and it cannot be read now '
                        '(%s: %s); rejecting every bearer token until it can', type(exc).__name__, exc)
        else:
            # Another worker holds the claim; use whatever list the row holds now.
            trl.refresh_from_db()
            cached = _cached_revocation_list(trl)
    finally:
        s.close()
    if cached is None:
        raise RevocationListUnavailable('no token revocation list has been read')
    return list(cached)


def is_valid_uuid(val) -> bool:
    try:
        uuid.UUID(str(val))
        return True
    except ValueError:
        return False


def get_api_user(request) -> ApiUser:
    """
    Get API user
    - check for recent access to artifact-manager
    - if recent access not found, check for token and/or cookie settings
    - if found - use against core-api to get user details
    - store user details for short-term access (API_USER_REFRESH_CHECK_MINUTES)
    - if not found - return anonymous api_user object
    """
    try:
        api_user = ApiUser.objects.filter(uuid=os.getenv('API_USER_ANON_UUID')).first()
        cookie = request.COOKIES.get(os.getenv('VOUCH_COOKIE_NAME'), None)
        token = request.headers.get('authorization', 'Bearer ').replace('Bearer ', '')
        now = datetime.now(timezone.utc)
        if token and not is_token_revoked(token=token):
            oidc_sub = get_oidc_sub_from_token(token=token)
            if oidc_sub:
                api_user = ApiUser.objects.filter(cilogon_id=oidc_sub).first()
                if api_user and api_user.access_expires > now:
                        return api_user
                api_user = auth_user_by_token(token=token)
                api_user.access_expires = now + timedelta(minutes=int(os.getenv('API_USER_REFRESH_CHECK_MINUTES')))
                api_user.save()
        if cookie:
            oidc_sub = get_oidc_sub_from_cookie(cookie=cookie)
            if oidc_sub:
                api_user = ApiUser.objects.filter(cilogon_id=oidc_sub).first()
                if api_user and api_user.access_expires > now:
                        return api_user
                api_user = auth_user_by_cookie(cookie=cookie)
                api_user.access_expires = now + timedelta(minutes=int(os.getenv('API_USER_REFRESH_CHECK_MINUTES')))
                api_user.save()
    except Exception:
        consoleLogger.exception('fabric_auth: get_api_user failed; falling back to the anonymous user')
        api_user = ApiUser.objects.filter(uuid=os.getenv('API_USER_ANON_UUID')).first()
    # return api user
    return api_user
