from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.models import update_last_login
from django.contrib.auth.password_validation import validate_password
from rest_framework import serializers
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer

User = get_user_model()


class UserReadSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = (
            "id",
            "email",
            "first_name",
            "last_name",
            "registration_source",
            "phone_number",
            "birthdate",
        )
        read_only_fields = fields


class ValidationErrorSerializer(serializers.Serializer):
    detail = serializers.CharField(required=False)
    email = serializers.ListField(child=serializers.CharField(), required=False)
    code = serializers.ListField(child=serializers.CharField(), required=False)
    phone_number = serializers.ListField(child=serializers.CharField(), required=False)
    password = serializers.ListField(child=serializers.CharField(), required=False)
    password_confirm = serializers.ListField(child=serializers.CharField(), required=False)


class LoginResponseSerializer(serializers.Serializer):
    refresh = serializers.CharField()
    access = serializers.CharField()
    user = UserReadSerializer()


class GoogleOAuthStartResponseSerializer(serializers.Serializer):
    authorization_url = serializers.URLField(
        help_text="Откройте URL в том же браузере или нажмите «Войти через Google» на странице /login/."
    )


class OAuthErrorResponseSerializer(serializers.Serializer):
    detail = serializers.CharField(help_text="Описание ошибки авторизации.")


class RegisterSerializer(serializers.ModelSerializer):
    email = serializers.EmailField(help_text="Уникальный email для входа.")
    birthdate = serializers.DateField(required=False, allow_null=True)
    phone_number = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Необязательный номер Кыргызстана в формате +996XXXXXXXXX.",
    )
    password = serializers.CharField(
        write_only=True,
        style={"input_type": "password"},
        help_text="Пароль должен пройти настроенные валидаторы Django.",
    )
    password_confirm = serializers.CharField(
        write_only=True,
        style={"input_type": "password"},
        help_text="Повторите пароль для проверки.",
    )

    class Meta:
        model = User
        fields = ("email", "phone_number", "birthdate", "password", "password_confirm")

    def validate_email(self, value):
        email = value.strip().casefold()
        if User.objects.filter(email__iexact=email).exists():
            raise serializers.ValidationError("Пользователь с таким email уже зарегистрирован.")
        return email

    def validate_phone_number(self, value):
        if value:
            from accounts.validators import kyrgyz_phone_validator

            kyrgyz_phone_validator(value)
        return value

    def validate(self, attrs):
        if attrs["password"] != attrs["password_confirm"]:
            raise serializers.ValidationError({"password_confirm": "Пароли не совпадают."})
        validate_password(attrs["password"], user=User(email=attrs["email"]))
        return attrs

    def create(self, validated_data):
        validated_data.pop("password_confirm")
        password = validated_data.pop("password")
        return User.objects.create_user(password=password, is_active=False, **validated_data)


class ConfirmRegistrationSerializer(serializers.Serializer):
    email = serializers.EmailField()
    code = serializers.RegexField(regex=r"^\d{6}$")

    def validate_email(self, value):
        return value.strip().casefold()


class NotificationCreateSerializer(serializers.Serializer):
    message = serializers.CharField(max_length=1000)


class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField(help_text="Email, использованный при регистрации.")
    password = serializers.CharField(style={"input_type": "password"})

    def validate(self, attrs):
        email = attrs["email"].strip().casefold()
        user = authenticate(
            request=self.context.get("request"),
            email=email,
            password=attrs["password"],
        )
        if user is None:
            raise serializers.ValidationError({"detail": "Неверный email или пароль."})
        attrs["user"] = user
        return attrs


class CustomTokenObtainPairSerializer(TokenObtainPairSerializer):
    """Issue Simple JWT tokens with the user's birthdate claim."""

    @classmethod
    def get_token(cls, user):
        token = super().get_token(user)
        token["birthdate"] = user.birthdate.isoformat() if user.birthdate else None
        return token

    def validate(self, attrs):
        data = super().validate(attrs)
        update_last_login(None, self.user)
        return data
