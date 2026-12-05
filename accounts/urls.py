from django.urls import path

from .views import (
    ConfirmRegistrationView,
    GoogleOAuthCallbackView,
    GoogleOAuthStartView,
    LoginView,
    MeView,
    RegisterView,
)

urlpatterns = [
    path("register/", RegisterView.as_view(), name="register"),
    path("register/confirm/", ConfirmRegistrationView.as_view(), name="register-confirm"),
    path("login/", LoginView.as_view(), name="login"),
    path("google/login/", GoogleOAuthStartView.as_view(), name="google_oauth_start"),
    path("google/callback/", GoogleOAuthCallbackView.as_view(), name="google_oauth_callback"),
    path("me/", MeView.as_view(), name="me"),
]
