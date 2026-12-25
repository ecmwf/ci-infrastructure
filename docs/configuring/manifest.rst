.. SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
..
.. SPDX-License-Identifier: Apache-2.0

The Manifest
============

A repository that uses other ECMWF packages, or is used by them, describes itself in ``.ci/manifest.toml``.
The manifest is the contract across repository boundaries:
it states what the package is, what it depends on, and in which configurations it is built.
From it, :action:`resolve-deps` computes which artifacts a build needs,
and :doc:`ci-infrastructure-generate <../reference/cli/ci-infrastructure-generate>` writes the workflows for the downstream CI.
Both validate the manifest, reject unknown keys
and enforce constraints, such as the dependencies being a directed, acyclic graph.
The formal specification and complete list of fields is in :doc:`../reference/manifest`.
This page builds up ``eckit``'s manifest step by step.

The package
-----------

.. code:: toml

   [package]
   name = "eckit"
   repo = "ecmwf/eckit"
   visibility = "public"
   compiler-inputs = ["cxx-compiler"]

``name`` identifies the package in the graph.
An optional ``prefix`` starts the name of every artifact the package publishes,
and consumers use it to refer to the package; if omitted, it is ``name``.
Since it becomes part of file names and object-store keys,
it may contain only letters, digits, ``-`` and ``_``.
``compiler-inputs`` lists the fields of a build configuration that name the compilers.
It is a list because a package may compile several languages, e.g. both C++ and Fortran.
A package that compiles nothing, such as ``ecbuild``, declares ``compiler-inputs = []``.
A package whose tools its consumers' tests run lists the directories of its install tree to put on their ``PATH``,
e.g. ``add-to-path = ["bin"]`` for ``eccodes``' ``grib_ls``; by default nothing goes on ``PATH``.
Unlike ``add-to-path``, which prepends, ``set-env`` sets environment variables in its consumers' build jobs, replacing any earlier value;
``{prefix}`` in a value stands for the package's install prefix there.
An eckit plugin such as ``atlas-orca`` declares ``set-env = { PLUGINS_MANIFEST_PATH = "{prefix}/share/plugins" }``,
since each dependency is installed under its own prefix, where eckit does not look for plugin manifests.
Two dependencies of one job must not set the same variable to different values.
``PATH``, ``LD_LIBRARY_PATH``, and ``CMAKE_PREFIX_PATH`` are not allowed there:
the first has ``add-to-path``, and the CI composes the other two itself.

The required field ``visibility`` is ``"private"`` or ``"public"``.
**Declare ``"public"`` only once both the security and exposure risks are understood.**
A private repo does not need to do any checks of CI approval because it cannot be reached by outside fork code,
so code is always assumed to be approved.
A public repo shows its logs in the downstream CI of its public upstream repos,
this can expose internal logs to the public.

A public repository can run CI for approved pull requests from forks with ``fork-pull-requests = true``;
see :doc:`fork-pull-requests` before setting it.


The dependencies
----------------

.. code:: toml

   [[deps]]
   repo = "ecmwf/ecbuild"
   package = "ecbuild"
   ref = "develop"
   compiler-inputs = []

   [[deps]]
   repo = "ecmwf/stack-dependencies"
   package = "stack-deps"
   ref = "master"
   compiler-inputs = ["cxx-compiler"]

Every ``[[deps]]`` entry names an upstream repository and the ``prefix`` of its package.
``ref`` is the branch a build normally uses;
a coordinated change on a ``sync/`` or ``feature/`` branch uses the upstream's branch of the same name instead,
see :doc:`../using/feature-branches`.

``compiler-inputs`` must match the upstream's own ``[package].compiler-inputs``,
so that ``eckit`` asks for the ``stack-dependencies`` build made with the same compiler as its own.
A leg whose own platform or compiler has no upstream build asks for another one
through fields that ``platform-input`` and ``compiler-inputs`` name, such as ``upstream-platform``;
legs without those fields use their ``platform`` and the upstream's compiler fields.
Dependencies are transitive: ``eckit``'s consumers receive ``ecbuild`` and ``stack-dependencies`` without declaring them again.
Their own dependencies resolve as on the upstream's leg that builds the requested variant.
Two of the upstream's legs that publish the same variant therefore have to agree on every field its dependencies read,
such as one a ``when`` names; otherwise :action:`resolve-deps` stops and names the legs.
A variant that none of the upstream's legs publishes stops :action:`resolve-deps` at once,
instead of waiting for an upstream CI that cannot produce it.

``package`` may list several packages of one repository; they share the other fields.
``when`` limits a dependency to the legs whose fields have one of the listed values,
``unless`` excludes the legs that match it, and ``execution`` stands for the lane, ``runner`` or ``hpc-atos``.
A library the cluster provides as a module, for example, is fetched only on the runners:

.. code:: toml

   [[deps]]
   repo = "ecmwf/stack-dependencies"
   package = ["proj", "qhull"]
   ref = "master"
   compiler-inputs = ["cxx-compiler"]
   unless = { execution = "hpc-atos" }

.. note::

   A package may also declare a dependency that it already receives transitively.
   The two declarations must then agree, for example in ``ref`` and ``compiler-inputs``;
   otherwise :action:`resolve-deps` stops with an error naming both.
   Only the branch has to agree, not its commit, so a push in between is no conflict.

Supported upstream releases
^^^^^^^^^^^^^^^^^^^^^^^^^^^

``versions`` states which releases of an upstream the package works with, as a
`PEP 440 specifier <https://packaging.python.org/en/latest/specifications/version-specifiers/>`_:

.. code:: toml

   [[deps]]
   repo = "ecmwf/eckit"
   package = "eckit"
   ref = "develop"
   compiler-inputs = ["cxx-compiler"]
   versions = ">=1.28,<2"

The normal CI ignores it and keeps building against ``ref``.
Once any dependency declares ``versions``, the generator also writes ``.github/workflows/compat.yml``,
which builds the commit under test against upstream release tags instead of branches.
Its ``highest`` legs run on every push and pull request; its ``lowest`` legs run nightly,
30 minutes after ``ci.yml``, and by hand.
Each upstream in the closure gets the highest or lowest release that satisfies every ``versions`` on it,
read from this manifest and from the manifests at the chosen tags.
An upstream that nothing constrains takes its newest release, or stays at ``ref`` if it has none.
If no release satisfies all of them, :action:`resolve-deps` stops and names each constraint and where it comes from.
A release without an artifact for the leg is rebuilt at its tag, as with ``rebuild-missing``.
The results are reported as the statuses ``compat/highest`` and ``compat/lowest``;
no ruleset requires them, and the compat legs publish nothing.
Only build configurations that do not need another configuration of the same run take part.

A release is a tag that matches the upstream's ``[package].tag-pattern``, by default ``v?{version}``,
and whose commit has a manifest; ``{version}`` must parse as a PEP 440 version.
A repository with prefixed tags, such as ``training-0.18.1``, declares ``tag-pattern = "training-{version}"``.

Several packages in one repository
----------------------------------

A repository can publish further packages beside ``[package]``,
each under its own prefix in a ``[packages.<prefix>]`` table with its own ``compiler-inputs`` and ``deps``.
A dependency without ``repo`` names a package of the same repository and is built from the same commit.
Each kind lists what it publishes in ``packages``.
With ``meta = true``, ``[package]`` has no artifact of its own: a dependency on it stands for its ``[[deps]]``,
so a consumer can take the whole set or only the packages it links.
Its members resolve as if the consumer had declared them,
so a dependency on it takes no ``options``, ``options-input``, ``build-type-input``, ``platform-input``
or ``python-version-input``;
a consumer that needs them declares the members instead:

.. code:: toml

   [package]
   name = "stack-deps"
   repo = "ecmwf/stack-dependencies"
   visibility = "private"
   compiler-inputs = ["cxx-compiler"]
   meta = true

   [[deps]]
   package = ["sqlite3", "proj"]

   [packages.sqlite3]
   compiler-inputs = ["cxx-compiler"]

   [packages.proj]
   compiler-inputs = ["cxx-compiler"]
   deps = [{ package = "sqlite3" }]

   [matrix.build]
   packages = ["sqlite3", "proj"]

A kind may publish several packages: one job builds them, each after the packages of the repository it depends on,
and publishes one artifact per package.
Its recipe loops over ``ci_packages``, which lists them in that order, and installs each to ``$CI_INSTALL_ROOT/<name>``.
A kind that publishes a package also waits for the other kinds that publish packages it depends on.
On HPC the job script archives each package after the recipe, so the recipe only installs them.

The build configurations
------------------------

.. code:: toml

   [matrix.build]

   [matrix.build.defaults]
   job-script = "./.ci/build.sh.j2"
   build-type = "RelWithDebInfo"
   runs-on = "arc-runner-very-large"
   ctest-args = '-j "$(nproc)"'

   [[matrix.build.include]]
   cxx-compiler = "g++-13"
   c-compiler = "gcc-13"
   container = "eccr.ecmwf.int/public-ci-images/ubuntu24.04-gcc13-gfortran13:latest"
   platform = "ubuntu-24.04"

   [[matrix.build.include]]
   cxx-compiler = "clang++-18"
   c-compiler = "clang-18"
   container = "eccr.ecmwf.int/public-ci-images/ubuntu24.04-clang18:latest"
   platform = "ubuntu-24.04"

A ``[matrix.<kind>]`` describes one kind of job, here ``build``,
and each ``[[matrix.<kind>.include]]`` adds one configuration of it, a *leg*.
``[matrix.<kind>.defaults]`` holds the fields every leg shares, and a leg's own field wins.
The kind's fields describe how the job runs and are checked against a fixed schema,
whereas everything that may differ between legs is a leg field.
A leg is otherwise free-form, with one required field, ``platform``,
which names the binary-compatibility class.
It is the developer's responsibility to specify matching platforms.
The ``ci.yml`` receives these legs through :action:`resolve-deps` as the matrix of its build job,
each enriched with the resolved dependencies and the name of its own artifact.

Not every field has the same weight.
``platform``, ``build-type``, ``python-version``, ``options`` and the ``compiler-inputs`` fields
distinguish one build from another and enter the artifact name,
whereas ``runs-on`` and ``container`` only decide where a job runs.
Moving a leg to a larger runner therefore reuses its artifacts,
while changing its compiler builds everything below it anew.
That is why ``platform`` is not automatically deduced from ``runs-on`` and ``container``.

``job-script`` names the recipe that builds and tests the package.
Together with ``ctest-args`` this is what the generated workflows need
to build the package on behalf of an upstream change, the subject of :doc:`downstream`.
Since the ``ci.yml`` runs the same recipe, the build is described once for both.

A leg builds through sccache when the runner has a bucket for it;
``sccache = false`` turns it off for a compiler it breaks,
such as NVHPC's ``nvc``, which rejects the ``-fdiagnostics-color=always`` sccache passes it.

The job script
----------------

The recipe that does the actual build and test
is a `Jinja <https://jinja.palletsprojects.com/>`__ template in the repository,
rendered against the leg from the manifrest that runs it into a shell script.
:action:`run-job-script` renders and runs it, in the ``ci.yml`` as well as in the generated workflows,
which use it to rebuild a missing artifact and to build the package in a downstream run.
It is possible to write your own template, but it's recommended
to extend a template shipped with ``ci-infrastructure`` and override only the blocks in which they differ;
``eckit``'s ``.ci/build.sh.j2`` extends one and changes nothing:

.. code:: jinja

   {% extends "ci-infrastructure/cmake-all-lanes.sh.j2" %}

The templates and their blocks are described in :doc:`job-scripts`.

From the manifest to the ci.yml
-------------------------------

The ``ci.yml`` does not read the manifest itself.
A ``resolve`` job hands it to :action:`resolve-deps`,
which returns the legs of each requested kind as a JSON matrix,
and the build job runs once per leg.
Condensed from ``eckit``'s ``ci.yml``:

.. code:: yaml

   env:
     ARTIFACT_S3_ENDPOINT: ${{ secrets.ARTIFACT_S3_ENDPOINT }}
     ARTIFACT_S3_BUCKET: ${{ secrets.ARTIFACT_S3_BUCKET }}
     AWS_ACCESS_KEY_ID: ${{ secrets.AWS_ACCESS_KEY_ID }}
     AWS_SECRET_ACCESS_KEY: ${{ secrets.AWS_SECRET_ACCESS_KEY }}

   jobs:
     resolve:
       runs-on: arc-runner-normal
       container:
         image: eccr.ecmwf.int/public-ci-images/ubuntu24.04-base:latest
       outputs:
         build-matrix: ${{ steps.r.outputs.matrix-build }}
       steps:
         - uses: actions/checkout@v6
         - id: r
           uses: ecmwf/ci-infrastructure/actions/resolve-deps@main
           with:
             matrix: build

     build:
       needs: resolve
       name: build+test (${{ matrix._resolved['job-name'] }})
       runs-on: ${{ matrix['runs-on'] }}
       container:
         image: ${{ matrix.container }}
       strategy:
         fail-fast: false
         matrix: ${{ fromJSON(needs.resolve.outputs.build-matrix) }}
       steps:
         - uses: actions/checkout@v6
         - id: deps
           uses: ecmwf/ci-infrastructure/actions/fetch-deps@main
           with:
             deps-json: ${{ toJSON(matrix._resolved.deps) }}
         - id: build
           uses: ecmwf/ci-infrastructure/actions/run-job-script@main
           with:
             job-script: ${{ matrix.job-script }}
             matrix-leg: ${{ toJSON(matrix) }}
             package: eckit
             cmake-prefix-path: ${{ steps.deps.outputs.cmake-prefix-path }}
         - uses: ecmwf/ci-infrastructure/actions/publish-artifact@main
           with:
             install-path: ${{ steps.build.outputs.install-path }}
             artifact-name: ${{ matrix._resolved.own-artifact-name }}

Each leg arrives with its own fields unchanged,
so ``matrix.runs-on``, ``matrix.container`` and ``matrix.cxx-compiler``
are what the manifest declares, with ``defaults`` filled in.
In addition, :action:`resolve-deps` attaches a ``_resolved`` object to every leg:

- ``_resolved.deps``: the resolved dependencies, which :action:`fetch-deps` downloads
- ``_resolved.own-artifact-name``: the name under which :action:`publish-artifact` stores the result
- ``_resolved.job-name``: a readable title for the leg

A composite action can only return outputs it names in advance,
so ``matrix-<kind>`` exists for the common kinds such as ``build`` and ``build-hpc``.
Every requested kind is in the ``json`` output under its name,
which is how a ``ci.yml`` reads a kind of its own:

.. code:: yaml

   outputs:
     fortran-matrix: ${{ toJSON(fromJSON(steps.r.outputs.json).fortran) }}
     fortran-hpc-matrix: ${{ toJSON(fromJSON(steps.r.outputs.json)['fortran-hpc']) }}

Both jobs run in an official image, which has ``ci-infrastructure`` baked in,
so its actions start without installing it first.
The environment variables point the actions at the artifact store.
``eckit`` additionally mints a GitHub App token for :action:`resolve-deps` and :action:`fetch-deps`,
which raises the API rate limit and gives access to private repositories.

To rebuild a missing upstream artifact instead of failing the legs that need it,
``resolve`` sets ``rebuild-missing: true``,
and a job without a checkout starts the rebuilds with :action:`dispatch-producers`,
as it holds the dispatcher App's key.
The condition sits on the step, not on the job,
so the job passes at once when nothing was missing, and the build job after it needs no ``if:``;
a skipped job would skip every job after it
(`jobs.<job_id>.needs <https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_idneeds>`__):

.. code:: yaml

   rebuild-producers:
     needs: resolve
     runs-on: ubuntu-latest
     steps:
       - if: needs.resolve.outputs.dispatch-plans != '[]'
         uses: ecmwf/ci-infrastructure/actions/dispatch-producers@main
         with:
           dispatch-plans: ${{ needs.resolve.outputs.dispatch-plans }}
           repositories: ecbuild
           client-id: ${{ vars.CI_DISPATCHER_APP_CLIENT_ID }}
           app-private-key: ${{ secrets.CI_DISPATCHER_APP_PRIVATE_KEY }}

   build:
     needs: [resolve, rebuild-producers]

``resolve`` passes ``dispatch-plans: ${{ steps.r.outputs.dispatch-plans }}`` on as a job output;
``repositories`` lists the upstream repositories a rebuild may start in.

Waiting for upstream builds
^^^^^^^^^^^^^^^^^^^^^^^^^^^

A dep that is not in the store yet, because its upstream is still building it,
is waited for by :action:`fetch-deps`, on the leg's own runner.
When several repositories of a :doc:`sync branch <../using/feature-branches>` run at once,
those waiting legs can hold the runners the upstream needs to build at all.
One ``wait-<kind>`` job per kind therefore waits in a small pod with :action:`wait-for-deps`,
and the legs start only after it:

.. code:: yaml

   wait-build:
     needs: resolve
     runs-on: arc-runner-normal
     container:
       image: eccr.ecmwf.int/public-ci-images/ubuntu24.04-base:latest
     steps:
       - uses: ecmwf/ci-infrastructure/actions/wait-for-deps@main
         with:
           matrix: ${{ needs.resolve.outputs.build-matrix }}

   build:
     needs: [resolve, wait-build]

A job per kind keeps the runner legs from waiting for an upstream's slower HPC legs.
:action:`fetch-deps` still waits for anything that is missing after all.
The generated ``cross-repo-trigger`` workflows wait the same way on a ``rebuild-request``, in ``rebuild-producers``;
a downstream run does not have to, as it starts once its upstreams are built.

Repositories the build fetches over git
---------------------------------------

The job script fetches from GitHub over ``https``, anonymously;
an ``ssh://git@github.com/`` URL is rewritten to it.
A build that fetches a private repository itself, such as a cargo git dependency,
lists it in ``[package]``:

.. code:: toml

   [package]
   git-read = ["ecmwf/bindman"]

The generated workflows then mint a second token for the job script, read-only and on these repositories alone,
because the script runs the pull request's code.
A ``ci.yml`` does the same before its build step:

.. code:: yaml

   - id: git-read
     uses: ecmwf/ci-infrastructure/actions/mint-token@main
     with:
       client-id: ${{ vars.CI_READER_APP_CLIENT_ID }}
       private-key: ${{ secrets.CI_READER_APP_PRIVATE_KEY }}
       repositories: bindman
       permissions: contents:read
   - id: build
     uses: ecmwf/ci-infrastructure/actions/run-job-script@main
     with:
       # ... as above
       git-token: ${{ steps.git-read.outputs.token }}

The reader App must be installed on the listed repositories.
