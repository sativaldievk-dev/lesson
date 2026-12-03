from django.contrib import admin
from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView

from accounts.views import (
    EmailTokenObtainPairView,
    EmailTokenRefreshView,
    LoginPageView,
    SessionStorageSwaggerView,
)

urlpatterns = [
    path("login/", LoginPageView.as_view(), name="login_page"),
    path("admin/", admin.site.urls),
    path("api/", include("accounts.urls")),
    path("api/products/", include("products.urls")),
    path("api/token/", EmailTokenObtainPairView.as_view(), name="token_obtain_pair"),
    path("api/token/refresh/", EmailTokenRefreshView.as_view(), name="token_refresh"),
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    path("api/docs/", SessionStorageSwaggerView.as_view(url_name="schema"), name="swagger-ui"),
]
