"""Manual Google OAuth 2.0 and OpenID Connect helpers."""

import base64
import hashlib
import json
import secrets
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction

GOOGLE_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
GOOGLE_STATE_SESSION_KEY = "google_oauth_state"
GOOGLE_STARTED_SESSION_KEY = "google_oauth_started_at"
GOOGLE_NONCE_SESSION_KEY = "google_oauth_nonce"
GOOGLE_VERIFIER_SESSION_KEY = "google_oauth_code_verifier"
GOOGLE_OAUTH_ERROR = "Не удалось завершить авторизацию через Google. Проверьте настройки и повторите попытку."


class GoogleAccountConflict(Exception):
    """The verified Google email is already owned by a local account."""


class GoogleOAuthSessionError(ValueError):
    """The callback does not match the user's current OAuth session."""


def is_google_oauth_configured():
    return all(
        (
            settings.GOOGLE_OAUTH_CLIENT_ID,
            settings.GOOGLE_OAUTH_CLIENT_SECRET,
            settings.GOOGLE_OAUTH_REDIRECT_URI,
        )
    )


def build_google_authorization_url(session):
    """Create state, nonce, and PKCE values and return Google's authorize URL."""
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")

    session[GOOGLE_STATE_SESSION_KEY] = state
    session[GOOGLE_STARTED_SESSION_KEY] = int(time.time())
    session[GOOGLE_NONCE_SESSION_KEY] = nonce
    session[GOOGLE_VERIFIER_SESSION_KEY] = verifier

    query = urlencode(
        {
            "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
            "redirect_uri": settings.GOOGLE_OAUTH_REDIRECT_URI,
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{GOOGLE_AUTHORIZE_URL}?{query}"


def _google_json_request(url, *, data=None, headers=None):
    request = Request(url, data=data, headers=headers or {}, method="POST" if data else "GET")
    with urlopen(request, timeout=10) as response:
        payload = response.read(65536)
    result = json.loads(payload.decode("utf-8"))
    if not isinstance(result, dict):
        raise ValueError("Unexpected Google response")
    return result


def _exchange_google_code(code, code_verifier):
    form = urlencode(
        {
            "code": code,
            "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
            "client_secret": settings.GOOGLE_OAUTH_CLIENT_SECRET,
            "redirect_uri": settings.GOOGLE_OAUTH_REDIRECT_URI,
            "grant_type": "authorization_code",
            "code_verifier": code_verifier,
        }
    ).encode("ascii")
    return _google_json_request(
        GOOGLE_TOKEN_URL,
        data=form,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
    )


def _verify_google_id_token(id_token, expected_nonce):
    if not isinstance(id_token, str) or len(id_token) > 16384:
        raise ValueError("Invalid Google ID token")
    parts = id_token.split(".")
    if len(parts) != 3:
        raise ValueError("Invalid Google ID token format")

    def decode_segment(segment):
        padded = segment + "=" * (-len(segment) % 4)
        return base64.b64decode(padded, altchars=b"-_", validate=True)

    try:
        header = json.loads(decode_segment(parts[0]).decode("utf-8"))
        claims = json.loads(decode_segment(parts[1]).decode("utf-8"))
        signature = decode_segment(parts[2])
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid Google ID token encoding") from exc
    if (
        not isinstance(header, dict)
        or not isinstance(claims, dict)
        or header.get("alg") != "RS256"
        or not isinstance(header.get("kid"), str)
        or not header["kid"]
        or header.get("crit")
    ):
        raise ValueError("Unsupported Google ID token")

    keys = _google_json_request(GOOGLE_JWKS_URL, headers={"Accept": "application/json"}).get("keys")
    if not isinstance(keys, list):
        raise ValueError("Invalid Google signing keys")
    jwk = next(
        (
            key
            for key in keys
            if isinstance(key, dict)
            and key.get("kid") == header.get("kid")
            and key.get("kty") == "RSA"
            and key.get("use", "sig") == "sig"
            and key.get("alg", "RS256") == "RS256"
        ),
        None,
    )
    if jwk is None:
        raise ValueError("Unknown Google signing key")
    try:
        modulus = int.from_bytes(decode_segment(jwk["n"]), "big")
        exponent = int.from_bytes(decode_segment(jwk["e"]), "big")
        signature_value = int.from_bytes(signature, "big")
        key_length = (modulus.bit_length() + 7) // 8
        if modulus.bit_length() < 2048 or exponent < 3 or exponent % 2 == 0:
            raise ValueError("Invalid Google signing key")
        if len(signature) != key_length or signature_value >= modulus:
            raise ValueError("Invalid Google ID token signature")
        encoded_message = pow(signature_value, exponent, modulus).to_bytes(key_length, "big")
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Invalid Google signing key") from exc

    digest_info = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(
        f"{parts[0]}.{parts[1]}".encode("ascii")
    ).digest()
    if len(encoded_message) < len(digest_info) + 11:
        raise ValueError("Invalid Google ID token signature")
    expected_message = b"\x00\x01" + b"\xff" * (key_length - len(digest_info) - 3) + b"\x00" + digest_info
    if not secrets.compare_digest(encoded_message, expected_message):
        raise ValueError("Invalid Google ID token signature")

    return _validate_google_claims(claims, expected_nonce)


def _validate_google_claims(claims, expected_nonce):
    audience = claims.get("aud")
    if isinstance(audience, str):
        audiences = [audience]
    elif isinstance(audience, list) and audience and all(isinstance(item, str) for item in audience):
        audiences = audience
    else:
        raise ValueError("Invalid Google token audience")
    valid_audience = settings.GOOGLE_OAUTH_CLIENT_ID in audiences
    issuer = claims.get("iss")
    if issuer not in {"accounts.google.com", "https://accounts.google.com"}:
        raise ValueError("Invalid Google token issuer")
    authorized_party = claims.get("azp")
    if (
        not valid_audience
        or (len(audiences) > 1 and authorized_party != settings.GOOGLE_OAUTH_CLIENT_ID)
        or (authorized_party is not None and authorized_party != settings.GOOGLE_OAUTH_CLIENT_ID)
    ):
        raise ValueError("Invalid Google token audience")
    nonce = claims.get("nonce")
    if (
        not isinstance(nonce, str)
        or not isinstance(expected_nonce, str)
        or not secrets.compare_digest(nonce, expected_nonce)
    ):
        raise ValueError("Invalid Google token nonce")
    expires_at = claims.get("exp")
    issued_at = claims.get("iat")
    if type(expires_at) is not int or type(issued_at) is not int:
        raise ValueError("Invalid Google token timestamps")
    now = int(time.time())
    if expires_at <= now or issued_at > now + 300 or issued_at < now - 3600 or expires_at - issued_at > 3600:
        raise ValueError("Invalid or expired Google token")
    if (
        not isinstance(claims.get("sub"), str)
        or not claims["sub"]
        or not isinstance(claims.get("email"), str)
        or not claims["email"]
        or claims.get("email_verified") is not True
    ):
        raise ValueError("Google account email is not verified")
    return claims


def _fetch_google_userinfo(access_token):
    return _google_json_request(
        GOOGLE_USERINFO_URL,
        headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
    )


def _get_or_create_google_user(profile):
    User = get_user_model()
    email = profile["email"].strip().casefold()
    first_name = profile.get("given_name", "")
    last_name = profile.get("family_name", "")
    user = User.objects.select_for_update().filter(email=email).first()
    if user:
        if user.registration_source != "google":
            raise GoogleAccountConflict
        if not user.is_active:
            raise ValueError("This account is inactive")
        user.first_name = first_name
        user.last_name = last_name
        user.save(update_fields=["first_name", "last_name"])
        return user

    user = User(
        email=email,
        first_name=first_name,
        last_name=last_name,
        registration_source="google",
        is_active=True,
    )
    user.set_unusable_password()
    user.full_clean()
    user.save()
    return user


@transaction.atomic
def _complete_google_oauth_login(profile):
    if not isinstance(profile.get("email"), str):
        raise ValueError("Invalid Google email")
    if any(
        not isinstance(profile.get(field, ""), str) or len(profile.get(field, "")) > 150
        for field in ("given_name", "family_name")
    ):
        raise ValueError("Invalid Google profile name")
    return _get_or_create_google_user(profile)


def complete_google_oauth_login(session, query_params):
    """Validate the callback and return the matching active Django user."""
    expected_state = session.pop(GOOGLE_STATE_SESSION_KEY, "")
    started_at = session.pop(GOOGLE_STARTED_SESSION_KEY, 0)
    expected_nonce = session.pop(GOOGLE_NONCE_SESSION_KEY, "")
    code_verifier = session.pop(GOOGLE_VERIFIER_SESSION_KEY, "")
    received_state = query_params.get("state", "")
    if not expected_state or not expected_nonce or not code_verifier or not received_state:
        raise GoogleOAuthSessionError("Invalid or expired Google OAuth session")
    now = time.time()
    if not isinstance(started_at, int) or now - started_at > 600 or started_at > now + 300:
        raise GoogleOAuthSessionError("Invalid or expired Google OAuth session")
    if not secrets.compare_digest(expected_state, received_state):
        raise GoogleOAuthSessionError("Invalid or expired Google OAuth session")
    if query_params.get("error"):
        raise ValueError("Google authorization was denied")

    code = query_params.get("code", "")
    if not code or not is_google_oauth_configured():
        raise ValueError("Google OAuth is not configured or the callback has no code")

    token_response = _exchange_google_code(code, code_verifier)
    id_token = token_response.get("id_token")
    access_token = token_response.get("access_token")
    if not isinstance(id_token, str) or not isinstance(access_token, str):
        raise ValueError("Google token response is incomplete")
    claims = _verify_google_id_token(id_token, expected_nonce)
    profile = _fetch_google_userinfo(access_token)
    if (
        profile.get("sub") != claims.get("sub")
        or not isinstance(profile.get("email"), str)
        or profile["email"].casefold() != claims["email"].casefold()
        or profile.get("email_verified") is not True
    ):
        raise ValueError("Google userinfo does not match the ID token")
    return _complete_google_oauth_login(profile)

