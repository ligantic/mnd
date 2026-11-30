MND
========

About
-----

MND is a patient registry based on TRRF (https://github.com/eresearchqut/trrf).

During development, TRRF is installed as a git submodule.

Refer to the TRRF project for more docs.

Development container
---------------------

Initialize the TRRF submodule with ``git submodule update --init --recursive``,
then open this repository in VS Code and select **Dev Containers: Reopen in
Container**. The container uses Python 3.13 and the locked TRRF dependencies.
It starts separate PostgreSQL 16.6 databases for application and clinical data,
with persistent volumes isolated from the regular Compose stack. Neither
database is published on a host port. To use another PostgreSQL version, set
``POSTGRES_VERSION`` in the environment used to launch the devcontainer.

From a terminal inside the devcontainer, initialize a new, disposable database:

.. code-block:: sh

    python mnd/manage.py migrate
    python mnd/manage.py migrate --database=clinical
    python mnd/manage.py createcachetable
    python mnd/manage.py update_permissions
    python mnd/manage.py init DEV
    python mnd/manage.py import_registry --file /workspaces/mnd/mnd.yaml
    python mnd/manage.py shell -c 'from registry.groups.models import CustomUser, WorkingGroup; from rdrf.models.definition.models import Registry; u = CustomUser.objects.get(username="admin"); r = Registry.objects.get(code="mnd"); u.registry.add(r); u.working_groups.add(WorkingGroup.objects.get(registry=r, name="TestWG"))'

``DEV`` creates a sample registry and predictable development users, including
an ``admin`` account with email ``admin@example.com`` and password ``admin``.
The final command grants that account access to MND's ``TestWG`` working
group. Use only synthetic data and never run these commands against a
production database.
Import the MND definition only into a new local database; do not repeat it
against an existing registry without checking the impact and backing up both
databases. The two databases must be backed up together.

Start Django with ``python mnd/manage.py runserver 0.0.0.0:8000`` and open the
forwarded port in VS Code. Development emails are captured by smtp4dev at
http://localhost:8051; they are not sent to real recipients. Emails are not
preserved when the smtp4dev container is recreated.

Migrations and registry imports are deliberately not run automatically when
the container starts. The devcontainer does not require ``.env_local``.

To debug Django, reopen the repository in the devcontainer, set breakpoints,
then select **MND: Django development server** in Run and Debug and press F5.
Open the forwarded port to send requests. The debugger supports Django template
breakpoints and disables automatic reload; restart it after editing Python code.
Stop any existing server using port 8000 first.

