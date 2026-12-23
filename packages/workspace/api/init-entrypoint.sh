#!/bin/sh
set -eu

python manage.py check_artifact_storage
python manage.py initialize_plugin_catalog
python manage.py migrate --noinput
python manage.py backfill_material_blocks
python manage.py initialize_material_search
python manage.py bootstrap_superadmin
