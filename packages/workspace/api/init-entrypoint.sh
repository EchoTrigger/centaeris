#!/bin/sh
set -eu

python manage.py check_artifact_storage
python manage.py initialize_plugin_catalog
python manage.py migrate --noinput
python manage.py prepare_workspace_worker
python manage.py backfill_material_blocks
python manage.py initialize_material_search
if [ "${CENTAERIS_INSTALL_MODE:-automation}" != web ]; then
    python manage.py bootstrap_superadmin --if-needed
fi
