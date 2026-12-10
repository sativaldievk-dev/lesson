from smtplib import SMTPException
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import update_last_login
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.views.generic import TemplateView
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiExample, OpenApiParameter, OpenApiResponse, extend_schema
from drf_spectacular.views import SpectacularSwaggerView
from rest_framework import generics, status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView
from redis.exceptions import RedisError
from kombu.exceptions import OperationalError

from .confirmation import consume_confirmation_code, create_confirmation_code, discard_confirmation_code

from .google_oauth import (
    GOOGLE_OAUTH_ERROR,
    GoogleAccountConflict,
    GoogleOAuthSessionError,
    build_google_authorization_url,
    complete_google_oauth_login,
    is_google_oauth_configured,
)
from .serializers import (
    ConfirmRegistrationSerializer,
    CustomTokenObtainPairSerializer,
    GoogleOAuthStartResponseSerializer,
    LoginResponseSerializer,
    LoginSerializer,
    NotificationCreateSerializer,
    OAuthErrorResponseSerializer,
    RegisterSerializer,
    UserReadSerializer,
    ValidationErrorSerializer,
)
from .tasks import create_user_notification


class SessionStorageSwaggerView(SpectacularSwaggerView):
    """Initialize Swagger bearer auth from the current tab's access token."""

    template_name_js = "accounts/swagger_ui.js"


def _google_oauth_origin():
    """Return the configured OAuth callback origin when it is a valid HTTP URL."""
    try:
        parsed = urlsplit(settings.GOOGLE_OAUTH_REDIRECT_URI)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return None
        if parsed.username is not None or parsed.password is not None:
            return None
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return None
    return parsed, (parsed.scheme.casefold(), parsed.hostname.casefold(), port)


def _request_has_google_oauth_origin(request):
    configured = _google_oauth_origin()
    if configured is None:
        return False
    try:
        current = urlsplit(request.build_absolute_uri("/"))
        current_port = current.port or (443 if current.scheme == "https" else 80)
    except ValueError:
        return False
    _, expected_origin = configured
    current_origin = (current.scheme.casefold(), (current.hostname or "").casefold(), current_port)
    return current_origin == expected_origin


class LoginPageView(TemplateView):
    template_name = "accounts/login.html"

    def dispatch(self, request, *args, **kwargs):
        configured = _google_oauth_origin()
        if configured is not None and not _request_has_google_oauth_origin(request):
            parsed, _ = configured
            canonical_origin = f"{parsed.scheme}://{parsed.netloc}"
            return HttpResponseRedirect(f"{canonical_origin}{request.get_full_path()}")
        return super().dispatch(request, *args, **kwargs)


class GoogleOAuthStartView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        summary="Начать вход через Google",
        description=(
            "Создает OAuth-сессию в cookie браузера и возвращает URL авторизации Google с `state`, `nonce` и PKCE. "
            "Начинайте вход с того же протокола, хоста и порта, которые указаны в Redirect URI. "
            "Для браузерного входа откройте `/login/`; страница перенаправит на канонический адрес."
        ),
        responses={
            200: GoogleOAuthStartResponseSerializer,
            400: OpenApiResponse(response=OAuthErrorResponseSerializer, description="Запрос пришел с другого origin."),
            503: OpenApiResponse(response=OAuthErrorResponseSerializer, description="OAuth не настроен."),
        },
        tags=["Аутентификация"],
    )
    def get(self, request):
        if not is_google_oauth_configured():
            return Response({"detail": "Google OAuth не настроен."}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        configured = _google_oauth_origin()
        if configured is None:
            return Response(
                {"detail": "Google Redirect URI должен быть абсолютным HTTP(S) URL."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        if not _request_has_google_oauth_origin(request):
            parsed, _ = configured
            canonical_login_url = f"{parsed.scheme}://{parsed.netloc}/login/"
            return Response(
                {"detail": f"Откройте страницу входа по адресу {canonical_login_url}."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        authorization_url = build_google_authorization_url(request.session)
        return Response({"authorization_url": authorization_url})


class GoogleOAuthCallbackView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        summary="Завершить вход через Google",
        description=(
            "Callback, который Google вызывает после согласия пользователя. Не запускайте его вручную из Swagger: "
            "для браузерного теста откройте `/login/` и нажмите «Войти через Google». После callback JSON-клиент "
            "получает JWT, а браузерная страница сохраняет токены в sessionStorage текущей вкладки."
        ),
        parameters=[
            OpenApiParameter(
                name="code",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Одноразовый authorization code, который Google присылает при успешном согласии.",
            ),
            OpenApiParameter(
                name="state",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=True,
                description="Значение state из текущей OAuth-сессии; проверяется по session cookie.",
            ),
            OpenApiParameter(
                name="error",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Код отказа Google, если пользователь отменил вход.",
            ),
            OpenApiParameter(
                name="error_description",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Текст отказа Google; callback не возвращает его дословно клиенту.",
            ),
        ],
        responses={
            200: OpenApiResponse(
                response=LoginResponseSerializer,
                description="Пара JWT и данные пользователя. При browser Accept: text/html отображается страница завершения входа.",
            ),
            400: OpenApiResponse(response=OAuthErrorResponseSerializer, description="Ошибка или истекшая OAuth-сессия."),
            409: OpenApiResponse(
                response=OAuthErrorResponseSerializer,
                description="Email уже используется локальной учетной записью или произошел конфликт создания.",
            ),
        },
        tags=["Аутентификация"],
    )
    def get(self, request):
        try:
            user = complete_google_oauth_login(request.session, request.query_params)
        except GoogleOAuthSessionError:
            return Response({"detail": "Недействительная или истекшая OAuth-сессия."}, status=status.HTTP_400_BAD_REQUEST)
        except GoogleAccountConflict:
            return Response(
                {"detail": "Этот email уже используется локальной учетной записью. Войдите обычным способом."},
                status=status.HTTP_409_CONFLICT,
            )
        except IntegrityError:
            return Response({"detail": "Не удалось создать учетную запись Google."}, status=status.HTTP_409_CONFLICT)
        except (OSError, ValueError, KeyError, TypeError, ValidationError):
            return Response({"detail": GOOGLE_OAUTH_ERROR}, status=status.HTTP_400_BAD_REQUEST)

        request.session.cycle_key()
        update_last_login(None, user)
        refresh = CustomTokenObtainPairSerializer.get_token(user)
        response_data = {
            "refresh": str(refresh),
            "access": str(refresh.access_token),
            "user": UserReadSerializer(user).data,
        }
        if "text/html" in request.headers.get("Accept", "").lower():
            return render(request._request, "accounts/oauth_complete.html", {"tokens": response_data})
        return Response(response_data, status=status.HTTP_200_OK)


class RegisterView(generics.GenericAPIView):
    serializer_class = RegisterSerializer
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        summary="Регистрация по email",
        description=(
            "Обычный пользователь может не передавать `phone_number`. Если номер указан, "
            "он должен иметь формат +996 и ровно 9 цифр после кода страны. "
            "Поле `birthdate` принимается в формате YYYY-MM-DD и нужно для создания продуктов. "
            "После регистрации на email отправляется код; для входа подтвердите адрес через `/api/register/confirm/`."
        ),
        request=RegisterSerializer,
        responses={
            201: UserReadSerializer,
            400: OpenApiResponse(
                response=ValidationErrorSerializer,
                description="Ошибки email, пароля или номера телефона.",
            ),
            503: OpenApiResponse(response=OAuthErrorResponseSerializer, description="Redis или email временно недоступен."),
        },
        examples=[
            OpenApiExample(
                "Регистрация без телефона",
                value={
                    "email": "aliya@example.com",
                    "birthdate": "1997-01-15",
                    "password": "<your password>",
                    "password_confirm": "<your password>",
                },
                request_only=True,
            ),
            OpenApiExample(
                "Регистрация с телефоном",
                value={
                    "email": "aliya@example.com",
                    "phone_number": "+996555123456",
                    "password": "<your password>",
                    "password_confirm": "<your password>",
                },
                request_only=True,
            ),
            OpenApiExample(
                "Созданный пользователь",
                value={
                    "id": 1,
                    "email": "aliya@example.com",
                    "first_name": "Алия",
                    "last_name": "Садыкова",
                    "registration_source": "local",
                    "phone_number": "",
                    "birthdate": "1997-01-15",
                },
                response_only=True,
                status_codes=["201"],
            ),
            OpenApiExample(
                "Неверный номер телефона",
                value={
                    "phone_number": [
                        "Введите номер в формате +996XXXXXXXXX: после +996 должно быть ровно 9 цифр."
                    ]
                },
                response_only=True,
                status_codes=["400"],
            ),
            OpenApiExample(
                "Пароли не совпадают",
                value={"password_confirm": ["Пароли не совпадают."]},
                response_only=True,
                status_codes=["400"],
            ),
        ],
        tags=["Аутентификация"],
    )
    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = None
        try:
            with transaction.atomic():
                user = serializer.save()
                code = create_confirmation_code(user)
                send_mail(
                    subject="Подтверждение регистрации",
                    message=(
                        f"Ваш код подтверждения: {code}\n"
                        "Код действует 5 минут. Если вы не регистрировались, проигнорируйте это письмо."
                    ),
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[user.email],
                )
        except (RedisError, OSError, SMTPException):
            if user is not None:
                try:
                    discard_confirmation_code(user)
                except RedisError:
                    pass
            return Response(
                {"detail": "Не удалось отправить код подтверждения. Попробуйте позже."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response(UserReadSerializer(user).data, status=status.HTTP_201_CREATED)


class ConfirmRegistrationView(generics.GenericAPIView):
    serializer_class = ConfirmRegistrationSerializer
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        summary="Подтвердить регистрацию",
        description="Проверяет одноразовый код из email и активирует пользователя. Код действует 5 минут.",
        request=ConfirmRegistrationSerializer,
        responses={
            200: UserReadSerializer,
            400: OpenApiResponse(response=OAuthErrorResponseSerializer, description="Неверный или истекший код."),
            503: OpenApiResponse(response=OAuthErrorResponseSerializer, description="Redis временно недоступен."),
        },
        tags=["Аутентификация"],
    )
    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"]
        code = serializer.validated_data["code"]
        user = get_user_model().objects.filter(email=email, is_active=False).first()

        try:
            is_valid = user is not None and consume_confirmation_code(user, code)
        except RedisError:
            return Response(
                {"detail": "Сервис подтверждения временно недоступен."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        if not is_valid:
            return Response(
                {"detail": "Неверный или истекший код подтверждения."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        get_user_model().objects.filter(pk=user.pk, is_active=False).update(is_active=True)
        user.refresh_from_db(fields=["is_active"])
        return Response(UserReadSerializer(user).data, status=status.HTTP_200_OK)


class NotificationCreateView(APIView):
    """Queue a notification for the authenticated user."""

    @extend_schema(
        summary="Создать уведомление",
        description="Ставит сохранение уведомления текущего пользователя в очередь Celery.",
        request=NotificationCreateSerializer,
        responses={
            202: OpenApiResponse(description="Задача сохранения уведомления поставлена в очередь."),
            400: OpenApiResponse(description="Некорректное сообщение."),
            503: OpenApiResponse(description="Redis или Celery broker временно недоступен."),
        },
        tags=["Уведомления"],
    )
    def post(self, request):
        serializer = NotificationCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            task = create_user_notification.delay(request.user.pk, serializer.validated_data["message"])
        except OperationalError:
            return Response(
                {"detail": "Очередь уведомлений временно недоступна."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response({"task_id": task.id}, status=status.HTTP_202_ACCEPTED)


class LoginView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        summary="Вход по email и паролю",
        description="Проверяет учетные данные и возвращает пару JWT access/refresh.",
        request=LoginSerializer,
        responses={
            200: LoginResponseSerializer,
            400: OpenApiResponse(
                response=ValidationErrorSerializer,
                description="Неверный email или пароль.",
            ),
        },
        examples=[
            OpenApiExample(
                "Учетные данные",
                value={"email": "aliya@example.com", "password": "<your password>"},
                request_only=True,
            ),
            OpenApiExample(
                "Успешный вход",
                value={
                    "refresh": "<refresh token>",
                    "access": "<access token>",
                    "user": {
                        "id": 1,
                        "email": "aliya@example.com",
                        "first_name": "Алия",
                        "last_name": "Садыкова",
                        "registration_source": "local",
                        "phone_number": "",
                        "birthdate": None,
                    },
                },
                response_only=True,
                status_codes=["200"],
            ),
            OpenApiExample(
                "Ошибка входа",
                value={"detail": "Неверный email или пароль."},
                response_only=True,
                status_codes=["400"],
            ),
        ],
        tags=["Аутентификация"],
    )
    def post(self, request):
        serializer = LoginSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        user = serializer.validated_data["user"]
        update_last_login(None, user)
        refresh = CustomTokenObtainPairSerializer.get_token(user)
        return Response(
            {
                "refresh": str(refresh),
                "access": str(refresh.access_token),
                "user": UserReadSerializer(user).data,
            },
            status=status.HTTP_200_OK,
        )


class EmailTokenObtainPairView(TokenObtainPairView):
    serializer_class = CustomTokenObtainPairSerializer
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        summary="Получение JWT по email и паролю",
        description="Стандартная пара Simple JWT; поле `email` является полем входа.",
        examples=[
            OpenApiExample(
                "Вход для получения токена",
                value={"email": "aliya@example.com", "password": "<your password>"},
                request_only=True,
            ),
            OpenApiExample(
                "JWT-токены",
                value={"refresh": "<refresh token>", "access": "<access token>"},
                response_only=True,
                status_codes=["200"],
            ),
        ],
        tags=["JWT"],
    )
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)


class EmailTokenRefreshView(TokenRefreshView):
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        summary="Обновление access JWT",
        description="Принимает действующий refresh-токен и возвращает новый access-токен.",
        examples=[
            OpenApiExample(
                "Refresh запрос",
                value={"refresh": "<refresh token>"},
                request_only=True,
            ),
            OpenApiExample(
                "Обновленный access",
                value={"access": "<access token>"},
                response_only=True,
                status_codes=["200"],
            ),
        ],
        tags=["JWT"],
    )
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)


class MeView(APIView):
    """Return the authenticated user's public account details."""

    @extend_schema(
        summary="Данные текущего пользователя",
        description="Доступно только с заголовком Authorization: Bearer <access token>.",
        responses={
            200: UserReadSerializer,
            401: OpenApiResponse(description="Не передан действующий access JWT."),
        },
        tags=["Аутентификация"],
    )
    def get(self, request):
        return Response(UserReadSerializer(request.user).data)
