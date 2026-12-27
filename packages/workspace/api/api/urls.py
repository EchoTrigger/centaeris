from django.urls import path

from app_core.http.scim import scim

from api.ninja_api import api


urlpatterns = [
    path("api/scim/v2", scim),
    path("api/scim/v2/", scim),
    path("api/scim/v2/<path:path>", scim),
    path("", api.urls),
]
