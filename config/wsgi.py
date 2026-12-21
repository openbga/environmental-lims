import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
# A packaged deployment can give the pre-deploy migration command the owner
# login and serve requests with an independent PostgreSQL role.
if "WEB_DATABASE_URL" in os.environ:
    os.environ["DATABASE_URL"] = os.environ.pop("WEB_DATABASE_URL")
application = get_wsgi_application()
