"""For a real web server, when Recursopoly runs inside another website:

    gunicorn -c gunicorn.conf.py hosted_wsgi:app

See hosted.py for the settings.
"""

from app import HOSTED, app, start_background_tasks

if HOSTED is None:
    raise SystemExit("Set RECURSOPOLY_LINK_KEY_FILE first (see hosted.py). To run it on its own: python app.py")

start_background_tasks()
