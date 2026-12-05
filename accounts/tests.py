import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from unittest import skipUnless
from unittest.mock import patch

from django.core import mail
from django.core.exceptions import ValidationError
from django.contrib.auth import get_user_model
from django.conf import settings
from django.core.management import call_command
from django.db import IntegrityError, connection
from django.test import TestCase, override_settings
from rest_framework.test import APIClient
import yaml
from rest_framework_simplejwt.tokens import AccessToken
from urllib.parse import parse_qs, urlparse

from .admin import AdminUserCreationForm
from .confirmation import consume_confirmation_code, get_redis_client
from .serializers import RegisterSerializer

User = get_user_model()


class FakeRedis:
    def __init__(self):
        self.values = {}
        self.expirations = {}

    def set(self, key, value, ex):
        self.values[key] = value
        self.expirations[key] = ex
        return True

    def eval(self, script, number_of_keys, key, candidate):
        if self.values.get(key) == candidate:
            del self.values[key]
            self.expirations.pop(key, None)
            return 1
        return 0

    def delete(self, key):
        existed = key in self.values
        self.values.pop(key, None)
        self.expirations.pop(key, None)
        return int(existed)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class RegistrationAndLoginTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.password = "M0untain-River-2026!"
        self.redis = FakeRedis()
        self.redis_patcher = patch("accounts.confirmation.get_redis_client", return_value=self.redis)
        self.redis_patcher.start()
        self.addCleanup(self.redis_patcher.stop)
        mail.get_connection()
        mail.outbox.clear()

    def _last_confirmation_code(self):
        match = re.search(r"Ваш код подтверждения: (\d{6})", mail.outbox[-1].body)
        self.assertIsNotNone(match, mail.outbox[-1].body)
        return match.group(1)

    def _confirm_latest_registration(self, email):
        response = self.client.post(
            "/api/register/confirm/",
            {"email": email, "code": self._last_confirmation_code()},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response

    def _register(self, email="aliya@example.com"):
        return self.client.post(
            "/api/register/",
            {
                "email": email,
                "password": self.password,
                "password_confirm": self.password,
            },
            format="json",
        )

    def test_registration_stores_code_with_300_second_ttl_and_emails_it(self):
        response = self._register()

        self.assertEqual(response.status_code, 201, response.data)
        user = User.objects.get(email="aliya@example.com")
        self.assertFalse(user.is_active)
        key = f"accounts:registration-confirmation:{user.pk}"
        self.assertEqual(self.redis.expirations[key], 300)
        self.assertEqual(self.redis.values[key], self._last_confirmation_code())
        self.assertNotIn("code", response.data)

    def test_confirmation_activates_user_and_deletes_code(self):
        self._register()
        user = User.objects.get(email="aliya@example.com")
        key = f"accounts:registration-confirmation:{user.pk}"

        response = self._confirm_latest_registration(user.email)

        self.assertEqual(response.data["email"], user.email)
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertNotIn(key, self.redis.values)

    def test_confirmation_code_cannot_be_reused(self):
        self._register()
        user = User.objects.get(email="aliya@example.com")
        code = self._last_confirmation_code()
        self._confirm_latest_registration(user.email)

        response = self.client.post(
            "/api/register/confirm/", {"email": user.email, "code": code}, format="json"
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["detail"], "Неверный или истекший код подтверждения.")

    def test_wrong_code_is_rejected_without_consuming_valid_code(self):
        self._register()
        user = User.objects.get(email="aliya@example.com")
        valid_code = self._last_confirmation_code()
        wrong_code = "000000" if valid_code != "000000" else "000001"
        key = f"accounts:registration-confirmation:{user.pk}"

        response = self.client.post(
            "/api/register/confirm/", {"email": user.email, "code": wrong_code}, format="json"
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["detail"], "Неверный или истекший код подтверждения.")
        self.assertIn(key, self.redis.values)
        user.refresh_from_db()
        self.assertFalse(user.is_active)

    def test_expired_code_is_rejected(self):
        self._register()
        user = User.objects.get(email="aliya@example.com")
        code = self._last_confirmation_code()
        self.redis.delete(f"accounts:registration-confirmation:{user.pk}")

        response = self.client.post(
            "/api/register/confirm/", {"email": user.email, "code": code}, format="json"
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["detail"], "Неверный или истекший код подтверждения.")
        user.refresh_from_db()
        self.assertFalse(user.is_active)

    def test_code_belongs_to_the_requested_user(self):
        with patch("accounts.confirmation.secrets.randbelow", side_effect=[111111, 222222]):
            self._register("first@example.com")
            first_code = self._last_confirmation_code()
            self._register("second@example.com")
        second_user = User.objects.get(email="second@example.com")

        response = self.client.post(
            "/api/register/confirm/",
            {"email": second_user.email, "code": first_code},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(f"accounts:registration-confirmation:{second_user.pk}", self.redis.values)

    def test_registration_without_phone_and_email_login(self):
        response = self._register()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["email"], "aliya@example.com")
        self.assertEqual(response.data["phone_number"], "")

        user = User.objects.get(email="aliya@example.com")
        self.assertTrue(user.check_password(self.password))
        self.assertFalse(user.is_staff)
        self.assertEqual(user.registration_source, "local")
        self.assertFalse(user.is_active)

        unconfirmed_login = self.client.post(
            "/api/login/",
            {"email": "ALIYA@example.com", "password": self.password},
            format="json",
        )
        self.assertEqual(unconfirmed_login.status_code, 400)
        unconfirmed_token = self.client.post(
            "/api/token/",
            {"email": "ALIYA@example.com", "password": self.password},
            format="json",
        )
        self.assertNotEqual(unconfirmed_token.status_code, 200)
        self._confirm_latest_registration(user.email)

        response = self.client.post(
            "/api/login/",
            {"email": "ALIYA@example.com", "password": self.password},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn("access", response.data)
        self.assertIn("refresh", response.data)
        user.refresh_from_db()
        self.assertIsNotNone(user.last_login)

    def test_registration_accepts_birthdate_and_login_token_contains_it(self):
        birthdate = "2000-03-14"
        registered = self.client.post(
            "/api/register/",
            {
                "email": "born@example.com",
                "birthdate": birthdate,
                "password": self.password,
                "password_confirm": self.password,
            },
            format="json",
        )
        self.assertEqual(registered.status_code, 201, registered.data)
        self.assertEqual(registered.data["birthdate"], birthdate)
        self._confirm_latest_registration("born@example.com")

        login = self.client.post(
            "/api/login/",
            {"email": "born@example.com", "password": self.password},
            format="json",
        )
        self.assertEqual(login.status_code, 200, login.data)
        self.assertEqual(AccessToken(login.data["access"])["birthdate"], birthdate)

        pair = self.client.post(
            "/api/token/",
            {"email": "born@example.com", "password": self.password},
            format="json",
        )
        self.assertEqual(pair.status_code, 200, pair.data)
        self.assertEqual(AccessToken(pair.data["access"])["birthdate"], birthdate)

        refreshed = self.client.post(
            "/api/token/refresh/",
            {"refresh": pair.data["refresh"]},
            format="json",
        )
        self.assertEqual(refreshed.status_code, 200, refreshed.data)
        self.assertEqual(AccessToken(refreshed.data["access"])["birthdate"], birthdate)

    def test_registration_rejects_duplicate_email_and_password_mismatch(self):
        User.objects.create_user(email="aliya@example.com", password=self.password)
        duplicate = self.client.post(
            "/api/register/",
            {
                "email": "ALIYA@example.com",
                "password": self.password,
                "password_confirm": self.password,
            },
            format="json",
        )
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn("email", duplicate.data)

        mismatch = self.client.post(
            "/api/register/",
            {
                "email": "other@example.com",
                "password": self.password,
                "password_confirm": "Different-Pass123!",
            },
            format="json",
        )
        self.assertEqual(mismatch.status_code, 400)
        self.assertIn("password_confirm", mismatch.data)

    def test_login_rejects_invalid_credentials(self):
        response = self.client.post(
            "/api/login/",
            {"email": "missing@example.com", "password": "incorrect"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("detail", response.data)

    def test_invalid_phone_is_rejected_by_registration_api(self):
        response = self.client.post(
            "/api/register/",
            {
                "email": "bad-phone@example.com",
                "phone_number": "+99655512345",
                "password": self.password,
                "password_confirm": self.password,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("phone_number", response.data)


@skipUnless(os.getenv("RUN_REDIS_INTEGRATION_TESTS") == "1", "requires a live Redis server")
@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class LiveRedisRegistrationIntegrationTests(TestCase):
    """End-to-end confirmation checks against the Redis server configured by REDIS_URL."""

    password = "M0untain-River-2026!"

    def setUp(self):
        self.client = APIClient()
        self.redis = get_redis_client()
        self.assertTrue(self.redis.ping())
        self.redis_keys = []
        mail.get_connection()
        mail.outbox.clear()

    def tearDown(self):
        if self.redis_keys:
            self.redis.delete(*self.redis_keys)
        self.redis.close()
        super().tearDown()

    def register(self, email):
        response = self.client.post(
            "/api/register/",
            {
                "email": email,
                "password": self.password,
                "password_confirm": self.password,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        user = User.objects.get(email=email)
        key = f"accounts:registration-confirmation:{user.pk}"
        self.redis_keys.append(key)
        code_match = re.search(r"Ваш код подтверждения: (\d{6})", mail.outbox[-1].body)
        self.assertIsNotNone(code_match, mail.outbox[-1].body)
        self.assertEqual(mail.outbox[-1].to, [email])
        return user, code_match.group(1), key

    def test_registration_confirmation_and_security_against_live_redis(self):
        first_email = f"redis-live-{time.time_ns()}@example.com"
        second_email = f"redis-live-secondary-{time.time_ns()}@example.com"
        first_user, first_code, first_key = self.register(first_email)
        second_user, second_code, second_key = self.register(second_email)

        self.assertEqual(self.redis.get(first_key), first_code)
        self.assertIn(self.redis.ttl(first_key), (299, 300))
        self.assertFalse(first_user.is_active)
        self.assertNotIn("accounts_confirmationcode", connection.introspection.table_names())

        wrong_owner = self.client.post(
            "/api/register/confirm/",
            {"email": second_email, "code": first_code},
            format="json",
        )
        self.assertEqual(wrong_owner.status_code, 400)
        self.assertEqual(self.redis.get(second_key), second_code)

        wrong_code = "000000" if first_code != "000000" else "000001"
        wrong_response = self.client.post(
            "/api/register/confirm/",
            {"email": first_email, "code": wrong_code},
            format="json",
        )
        self.assertEqual(wrong_response.status_code, 400)
        self.assertEqual(self.redis.get(first_key), first_code)

        before_confirmation = self.client.post(
            "/api/login/",
            {"email": first_email, "password": self.password},
            format="json",
        )
        self.assertEqual(before_confirmation.status_code, 400)
        token_before_confirmation = self.client.post(
            "/api/token/",
            {"email": first_email, "password": self.password},
            format="json",
        )
        self.assertNotEqual(token_before_confirmation.status_code, 200)

        confirmed = self.client.post(
            "/api/register/confirm/",
            {"email": first_email, "code": first_code},
            format="json",
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        first_user.refresh_from_db()
        self.assertTrue(first_user.is_active)
        self.assertFalse(self.redis.exists(first_key))

        repeated = self.client.post(
            "/api/register/confirm/",
            {"email": first_email, "code": first_code},
            format="json",
        )
        self.assertEqual(repeated.status_code, 400)

        after_confirmation = self.client.post(
            "/api/login/",
            {"email": first_email, "password": self.password},
            format="json",
        )
        self.assertEqual(after_confirmation.status_code, 200, after_confirmation.data)
        self.assertIn("access", after_confirmation.data)
        self.assertIn("refresh", after_confirmation.data)
        token_after_confirmation = self.client.post(
            "/api/token/",
            {"email": first_email, "password": self.password},
            format="json",
        )
        self.assertEqual(token_after_confirmation.status_code, 200, token_after_confirmation.data)

        self.redis.pexpire(second_key, 100)
        time.sleep(0.2)
        expired = self.client.post(
            "/api/register/confirm/",
            {"email": second_email, "code": second_code},
            format="json",
        )
        self.assertEqual(expired.status_code, 400)
        second_user.refresh_from_db()
        self.assertFalse(second_user.is_active)
        self.assertFalse(self.redis.exists(second_key))

        atomic_user, atomic_code, atomic_key = self.register(
            f"redis-atomic-{time.time_ns()}@example.com"
        )
        self.assertEqual(self.redis.get(atomic_key), atomic_code)
        with ThreadPoolExecutor(max_workers=2) as pool:
            consumed = list(
                pool.map(
                    lambda _: consume_confirmation_code(atomic_user, atomic_code),
                    range(2),
                )
            )
        self.assertEqual(sum(consumed), 1)
        self.assertFalse(self.redis.exists(atomic_key))


class PhoneAndSuperuserTests(TestCase):
    def test_kyrgyz_phone_format_and_digit_count(self):
        valid = RegisterSerializer(
            data={
                "email": "valid@example.com",
                "phone_number": "+996555123456",
                "password": "M0untain-River-2026!",
                "password_confirm": "M0untain-River-2026!",
            }
        )
        self.assertTrue(valid.is_valid(), valid.errors)

        for phone in ("0555123456", "+99655512345", "+9965551234567", "+99655A123456"):
            with self.subTest(phone=phone):
                serializer = RegisterSerializer(
                    data={
                        "email": "bad-phone@example.com",
                        "phone_number": phone,
                        "password": "M0untain-River-2026!",
                        "password_confirm": "M0untain-River-2026!",
                    }
                )
                self.assertFalse(serializer.is_valid())
                self.assertIn("phone_number", serializer.errors)

    def test_superuser_requires_valid_phone(self):
        with self.assertRaisesMessage(ValueError, "обязательно"):
            User.objects.create_superuser(
                email="admin@example.com",
                password="M0untain-River-2026!",
            )

        with self.assertRaises(ValidationError):
            User.objects.create_superuser(
                email="bad-admin@example.com",
                password="M0untain-River-2026!",
                phone_number="+996123",
            )

        admin_user = User.objects.create_superuser(
            email="admin@example.com",
            password="M0untain-River-2026!",
            phone_number="+996555123456",
        )
        self.assertTrue(admin_user.is_superuser)
        self.assertTrue(admin_user.is_staff)
        self.assertEqual(admin_user.phone_number, "+996555123456")

    def test_database_rejects_superuser_without_phone(self):
        with self.assertRaises(IntegrityError):
            User.objects.create(
                email="direct-admin@example.com",
                password="hashed-value",
                is_staff=True,
                is_superuser=True,
                phone_number="",
            )

    def test_createsuperuser_command_prompts_for_required_phone_field(self):
        password = "M0untain-River-2026!"
        output = StringIO()
        with patch.dict(os.environ, {"DJANGO_SUPERUSER_PASSWORD": password}):
            call_command(
                "createsuperuser",
                email="cli-admin@example.com",
                phone_number="+996555123456",
                interactive=False,
                stdout=output,
            )

        admin_user = User.objects.get(email="cli-admin@example.com")
        self.assertTrue(admin_user.is_superuser)
        self.assertEqual(admin_user.phone_number, "+996555123456")

    def test_admin_can_create_superuser_and_requires_phone(self):
        data = {
            "email": "admin@example.com",
            "phone_number": "",
            "password1": "M0untain-River-2026!",
            "password2": "M0untain-River-2026!",
            "is_active": True,
            "is_staff": True,
            "is_superuser": True,
        }
        form = AdminUserCreationForm(data=data)
        self.assertFalse(form.is_valid())
        self.assertIn("phone_number", form.errors)

        data["phone_number"] = "+996555123456"
        form = AdminUserCreationForm(data=data)
        self.assertTrue(form.is_valid(), form.errors)
        created = form.save()
        self.assertTrue(created.is_superuser)
        self.assertTrue(created.check_password(data["password1"]))


class JwtAndSwaggerTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.password = "M0untain-River-2026!"
        User.objects.create_user(email="aliya@example.com", password=self.password)

    def test_jwt_obtain_refresh_and_protected_api_authentication(self):
        unauthenticated = self.client.get("/api/me/")
        self.assertEqual(unauthenticated.status_code, 401)

        response = self.client.post(
            "/api/token/",
            {"email": "aliya@example.com", "password": self.password},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn("access", response.data)
        self.assertIn("refresh", response.data)

        refresh_response = self.client.post(
            "/api/token/refresh/", {"refresh": response.data["refresh"]}, format="json"
        )
        self.assertEqual(refresh_response.status_code, 200, refresh_response.data)
        self.assertIn("access", refresh_response.data)

        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {refresh_response.data['access']}")
        protected = self.client.get("/api/me/")
        self.assertEqual(protected.status_code, 200)
        self.assertEqual(protected.data["email"], "aliya@example.com")
        user = User.objects.get(email="aliya@example.com")
        self.assertIsNotNone(user.last_login)

    def test_swagger_and_openapi_schema_include_auth_routes(self):
        docs = self.client.get("/api/docs/")
        self.assertEqual(docs.status_code, 200)
        self.assertContains(docs, "swagger-ui")
        self.assertContains(docs, 'sessionStorage.getItem("access")')
        self.assertContains(docs, "preauthorizeApiKey")
        self.assertContains(docs, 'spec.paths?.["/api/me/"]?.get')
        self.assertContains(docs, 'requestUrl.pathname === "/api/me/"')
        self.assertContains(docs, 'request.headers.Authorization = `Bearer ${accessToken}`')
        self.assertNotContains(docs, 'sessionStorage.getItem("refresh")')
        self.assertContains(docs, "access token available in this tab and origin")
        self.assertContains(docs, "Boolean(accessToken)")
        self.assertContains(docs, "Bearer authorization active")
        self.assertContains(docs, "GET /api/me/ Authorization header attached")
        self.assertContains(docs, "Swagger авторизован access JWT")
        self.assertContains(docs, "Access JWT не найден в этой вкладке")

        schema = self.client.get("/api/schema/")
        self.assertEqual(schema.status_code, 200)
        schema_data = yaml.safe_load(schema.content)
        bearer_schemes = {
            name
            for name, scheme in schema_data["components"]["securitySchemes"].items()
            if scheme.get("type") == "http" and scheme.get("scheme") == "bearer"
        }
        me_security = schema_data["paths"]["/api/me/"]["get"]["security"]
        me_required_schemes = {name for requirement in me_security for name in requirement}
        self.assertEqual(bearer_schemes & me_required_schemes, {"jwtAuth"})
        for route in (
            "/api/register/",
            "/api/login/",
            "/api/google/login/",
            "/api/google/callback/",
            "/api/me/",
            "/api/token/",
            "/api/token/refresh/",
        ):
            self.assertIn(route, schema_data["paths"])

        start_operation = schema_data["paths"]["/api/google/login/"]["get"]
        start_response_schema = start_operation["responses"]["200"]["content"]["application/json"]["schema"]
        if "$ref" in start_response_schema:
            component_name = start_response_schema["$ref"].rsplit("/", 1)[-1]
            start_response_schema = schema_data["components"]["schemas"][component_name]
        self.assertIn(
            "authorization_url",
            start_response_schema["properties"],
        )
        callback_operation = schema_data["paths"]["/api/google/callback/"]["get"]
        self.assertEqual(
            {parameter["name"] for parameter in callback_operation["parameters"]},
            {"code", "state", "error", "error_description"},
        )
        self.assertIn("application/json", callback_operation["responses"]["400"]["content"])
        self.assertIn("/login/", callback_operation["description"])


class GoogleOAuthTests(TestCase):
    client_id = "test-google-client-id"
    client_secret = "test-google-client-secret"
    redirect_uri = "http://testserver/api/google/callback/"

    def setUp(self):
        self.settings_override = override_settings(
            GOOGLE_OAUTH_CLIENT_ID=self.client_id,
            GOOGLE_OAUTH_CLIENT_SECRET=self.client_secret,
            GOOGLE_OAUTH_REDIRECT_URI=self.redirect_uri,
        )
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.client = APIClient()

    def _start_oauth(self):
        response = self.client.get("/api/google/login/")
        self.assertEqual(response.status_code, 200, response.data)
        session_cookie = response.cookies.get(settings.SESSION_COOKIE_NAME)
        self.assertIsNotNone(session_cookie)
        self.assertTrue(session_cookie["httponly"])
        self.assertEqual(session_cookie["samesite"], "Lax")
        authorization = urlparse(response.data["authorization_url"])
        query = parse_qs(authorization.query)
        self.assertEqual(query["client_id"], [self.client_id])
        self.assertEqual(query["redirect_uri"], [self.redirect_uri])
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(query["scope"], ["openid email profile"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        session = self.client.session
        self.assertEqual(query["state"][0], session["google_oauth_state"])
        self.assertEqual(query["nonce"][0], session["google_oauth_nonce"])
        return query["state"][0], session["google_oauth_nonce"]

    def test_login_page_has_google_sign_in_button_and_local_form(self):
        response = self.client.get("/login/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Войти через Google")
        self.assertContains(response, 'id="local-login"')
        self.assertContains(response, "/api/google/login/")
        self.assertContains(response, '"Authorization": `Bearer ${accessToken}`')
        self.assertContains(response, "/api/docs/")

    @override_settings(GOOGLE_OAUTH_REDIRECT_URI="http://localhost:8000/api/google/callback/")
    def test_login_page_redirects_to_canonical_oauth_host(self):
        response = self.client.get("/login/", HTTP_HOST="127.0.0.1:8000")

        self.assertRedirects(response, "http://localhost:8000/login/", fetch_redirect_response=False)

    @override_settings(GOOGLE_OAUTH_REDIRECT_URI="http://localhost:8000/api/google/callback/")
    @patch("accounts.views.build_google_authorization_url")
    def test_google_start_rejects_a_different_host(self, build_authorization_url):
        response = self.client.get("/api/google/login/", HTTP_HOST="127.0.0.1:8000")

        self.assertEqual(response.status_code, 400)
        self.assertIn("http://localhost:8000/login/", response.data["detail"])
        build_authorization_url.assert_not_called()

    @patch("accounts.google_oauth._fetch_google_userinfo")
    @patch("accounts.google_oauth._verify_google_id_token")
    @patch("accounts.google_oauth._exchange_google_code")
    def test_browser_google_callback_returns_page_that_stores_tokens(
        self, exchange_code, verify_id_token, fetch_userinfo
    ):
        state, nonce = self._start_oauth()
        exchange_code.return_value = {"id_token": "verified-id-token", "access_token": "access-token"}
        verify_id_token.return_value = {
            "sub": "google-sub-browser",
            "email": "browser@example.com",
            "email_verified": True,
            "nonce": nonce,
        }
        fetch_userinfo.return_value = {
            "sub": "google-sub-browser",
            "email": "browser@example.com",
            "email_verified": True,
            "given_name": "Айдана",
            "family_name": "Осмонова",
        }

        response = self.client.get(
            "/api/google/callback/",
            {"code": "one-time-code", "state": state},
            HTTP_ACCEPT="text/html",
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "oauth-tokens")
        self.assertContains(response, 'sessionStorage.setItem("access", tokens.access)')
        self.assertContains(response, "/login/?google=success")

    @override_settings(
        GOOGLE_OAUTH_CLIENT_ID="",
        GOOGLE_OAUTH_CLIENT_SECRET="",
        GOOGLE_OAUTH_REDIRECT_URI="",
    )
    def test_google_start_endpoint_reports_missing_configuration(self):
        response = self.client.get("/api/google/login/")

        self.assertEqual(response.status_code, 503)

    @patch("accounts.google_oauth._fetch_google_userinfo")
    @patch("accounts.google_oauth._verify_google_id_token")
    @patch("accounts.google_oauth._exchange_google_code")
    def test_google_callback_registers_user_and_returns_jwt(
        self, exchange_code, verify_id_token, fetch_userinfo
    ):
        state, nonce = self._start_oauth()
        code_verifier = self.client.session["google_oauth_code_verifier"]
        exchange_code.return_value = {"id_token": "verified-id-token", "access_token": "access-token"}
        verify_id_token.return_value = {
            "sub": "google-sub-123",
            "email": "sara@example.com",
            "email_verified": True,
            "nonce": nonce,
        }
        fetch_userinfo.return_value = {
            "sub": "google-sub-123",
            "email": "sara@example.com",
            "email_verified": True,
            "given_name": "Сара",
            "family_name": "Ибраимова",
        }

        response = self.client.get("/api/google/callback/", {"code": "one-time-code", "state": state})

        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn("access", response.data)
        self.assertIn("refresh", response.data)
        user = User.objects.get(email="sara@example.com")
        self.assertEqual(user.first_name, "Сара")
        self.assertEqual(user.last_name, "Ибраимова")
        self.assertEqual(user.registration_source, "google")
        self.assertTrue(user.is_active)
        self.assertIsNotNone(user.last_login)
        exchange_code.assert_called_once_with("one-time-code", code_verifier)
        verify_id_token.assert_called_once_with("verified-id-token", nonce)

        me_response = self.client.get(
            "/api/me/", HTTP_AUTHORIZATION=f"Bearer {response.data['access']}"
        )
        self.assertEqual(me_response.status_code, 200, me_response.data)
        self.assertEqual(me_response.data["email"], "sara@example.com")

    @patch("accounts.google_oauth._exchange_google_code")
    def test_google_callback_rejects_invalid_state_before_token_exchange(self, exchange_code):
        state, _ = self._start_oauth()

        response = self.client.get(
            "/api/google/callback/", {"code": "one-time-code", "state": f"{state}-tampered"}
        )

        self.assertEqual(response.status_code, 400)
        exchange_code.assert_not_called()

    @patch("accounts.google_oauth._fetch_google_userinfo")
    @patch("accounts.google_oauth._verify_google_id_token")
    @patch("accounts.google_oauth._exchange_google_code")
    def test_google_callback_does_not_link_existing_local_account(
        self, exchange_code, verify_id_token, fetch_userinfo
    ):
        User.objects.create_user(email="local@example.com", password="M0untain-River-2026!")
        state, nonce = self._start_oauth()
        exchange_code.return_value = {"id_token": "verified-id-token", "access_token": "access-token"}
        verify_id_token.return_value = {
            "sub": "google-sub-local",
            "email": "local@example.com",
            "email_verified": True,
            "nonce": nonce,
        }
        fetch_userinfo.return_value = {
            "sub": "google-sub-local",
            "email": "local@example.com",
            "email_verified": True,
        }

        response = self.client.get("/api/google/callback/", {"code": "one-time-code", "state": state})

        self.assertEqual(response.status_code, 409)
        self.assertEqual(User.objects.get(email="local@example.com").registration_source, "local")

    def test_google_id_token_verification_checks_audience_issuer_expiration_and_nonce(self):
        from accounts.google_oauth import _validate_google_claims

        claims = {
            "aud": self.client_id,
            "iss": "https://accounts.google.com",
            "exp": int(time.time()) + 3000,
            "iat": int(time.time()),
            "nonce": "expected-nonce",
            "sub": "google-sub-verified",
            "email": "verified@example.com",
            "email_verified": True,
        }
        self.assertEqual(_validate_google_claims(claims, "expected-nonce"), claims)

        for field, invalid in (
            ("aud", "wrong-client"),
            ("aud", [self.client_id, "another-client"]),
            ("iss", "https://attacker.example"),
            ("exp", "1"),
            ("nonce", "wrong-nonce"),
            ("email_verified", "true"),
        ):
            with self.subTest(field=field):
                tampered = dict(claims, **{field: invalid})
                with self.assertRaises(ValueError):
                    _validate_google_claims(tampered, "expected-nonce")

        multi_audience = dict(claims, aud=[self.client_id, "another-client"], azp=self.client_id)
        self.assertEqual(_validate_google_claims(multi_audience, "expected-nonce"), multi_audience)

    @patch("accounts.google_oauth.time.time", return_value=1700000001)
    @patch("accounts.google_oauth._google_json_request")
    def test_google_id_token_verifies_rs256_signature_with_google_public_key(self, google_request, _now):
        from accounts.google_oauth import _verify_google_id_token

        token = (
            "eyJhbGciOiJSUzI1NiIsImtpZCI6InRlc3QtZ29vZ2xlLWtleSJ9."
            "eyJhdWQiOiJ0ZXN0LWdvb2dsZS1jbGllbnQtaWQiLCJpc3MiOiJodHRwczovL2FjY291bnRzLmdvb2dsZS5jb20iLCJleHAiOjE3MDAwMDM2MDAsImlhdCI6MTcwMDAwMDAwMCwibm9uY2UiOiJleHBlY3RlZC1ub25jZSIsInN1YiI6Imdvb2dsZS1zdWItdmVyaWZpZWQiLCJlbWFpbCI6InZlcmlmaWVkQGV4YW1wbGUuY29tIiwiZW1haWxfdmVyaWZpZWQiOnRydWV9."
            "Fph1GvVDYNYIgJsDFn5D4wxM9zcO1YJtOEAoCbux4taF5lER1r1P--9Dpl96ZtmgOyWDaSn3qWBqxEdhVJppFn66fXTaJBl4yPAJ-SJvX3IxEdDKduk8a0YAKALzc0B2dPvTMErAKKZBs7lZuLn0HHcfZxXZ12cryrilSJjnyXUXxOcGInCKHeN-JBOIsPaXWnY99Clg7OfBLYG9T2S_SDefFacVIBYwUS3MZXf3WnARsi6mw8MVj5iDNKvXqBZWjmjw-tcQD3uu5P4sHkWd3Zfp0TosEKp7b_rUrtbEUoSBgSzyFE_Q7g90IrvkJj8tpVivnTTtV3jSHtLGZmYoJw"
        )
        google_request.return_value = {
            "keys": [
                {
                    "kid": "test-google-key",
                    "kty": "RSA",
                    "use": "sig",
                    "alg": "RS256",
                    "n": "qe3hypX2mir_5DH453xQPgHys6DfGvpK0EXpkA_0T_LC9OJ0Wsbq6ffU8daYPdaKB7I4Fl2OUJ2PFu4NF5KOtm9CWIUamTjKu6NHdGWSJpHsYiTKyGQBD0xFu_h3bZ0aNRId7CrSoNVPZAv-4ldU-TsERV5u0nzlrQY21d_PqbDOyhZf7Cog_doCOe4BtsYN3-4Y09QwKIJ0JuEtTeQQY-p0bpgxjJGHbeoEEO6YZPvLskdrVyefj0f0D1O0iv_wFGwU6K5Zt40eRctxnZkjBVQl4fxAHzXiDuu04JIQsxmFC_EJE_WX8V2Gc4Pm7uvkF0VhUZqA_cvK58-nlW0PtQ",
                    "e": "AQAB",
                }
            ]
        }

        claims = _verify_google_id_token(token, "expected-nonce")
        self.assertEqual(claims["email"], "verified@example.com")

        forged = token.replace(".Fph1", ".Vph1", 1)
        with self.assertRaises(ValueError):
            _verify_google_id_token(forged, "expected-nonce")
