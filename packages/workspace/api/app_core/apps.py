from django.apps import AppConfig


def remember_new_schema(using, plan, **kwargs):
    """Record a fresh schema before the first migration, including across process restarts."""
    from django.core.signing import Signer
    from django.db import connections, transaction

    connection = connections[using]
    initial = any(
        migration.app_label == "app_core" and migration.name == "0001_initial" and not backwards
        for migration, backwards in plan
    )
    if not initial or connection.introspection.table_names():
        return
    with transaction.atomic(using=using), connection.cursor() as cursor:
        cursor.execute("CREATE TABLE centaeris_initial_schema (proof text NOT NULL PRIMARY KEY)")
        proof = Signer(salt="centaeris.initial-schema").sign(connection.settings_dict["NAME"])
        cursor.execute("INSERT INTO centaeris_initial_schema (proof) VALUES (%s)", [proof])


def register_identity_sources(using, apps=None, **kwargs):
    """Pin deployment namespaces during migrate, before the first authorization."""
    if apps is None:
        return
    try:
        revision = apps.get_model("app_core", "IdentityProviderRevision")
        registration = apps.get_model("app_core", "IdentityProviderRegistration")
        if not hasattr(registration, "access_revision"):
            return
    except LookupError:
        return

    from django.db import router
    if not router.allow_migrate_model(using, revision):
        return

    from .identity import audit_identity, register_provider
    from .identity_contract import SsoRejected
    from .sso_config import deployment_providers

    for provider in deployment_providers():
        try:
            register_provider(provider.source, using=using)
        except SsoRejected as error:
            # One mismatched provider must not disable local login or independent providers.
            audit_identity("provider_revision_observed", provider=provider.source, reason=error.code, using=using)


class AppCoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "app_core"

    def ready(self):
        from django.conf import settings
        from django.db.models.signals import post_migrate, post_save, pre_migrate
        from .login_sessions import revoke_disabled_account
        post_save.connect(revoke_disabled_account, sender=settings.AUTH_USER_MODEL)
        post_migrate.connect(register_identity_sources, sender=self)
        pre_migrate.connect(remember_new_schema, sender=self)
        from .sso_logging import configure_oauth_logging
        configure_oauth_logging()
        from .upload_temp import initialize_upload_temp_root
        initialize_upload_temp_root()
