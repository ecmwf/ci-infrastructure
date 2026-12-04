.. SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
..
.. SPDX-License-Identifier: Apache-2.0

Deploy to the HPC
=================

A repository with an HPC build (see :doc:`hpc`) may copy what a green ``CI`` run built and tested to the cluster.
The deployment takes the very artifacts that run tested, the package's own and those of its dependencies,
and pushes them to a fresh directory, which nothing removes, so that it can be inspected and used.

The manifest
------------

A ``[deploy]`` table names the legs to deploy:

.. code:: toml

   [deploy]
   legs = [{cxx-compiler = "icpx-2025.3.1"}]

Each entry of ``legs`` selects one leg of the kind ``kind`` (``build-hpc`` by default) by its fields,
in the same way as ``when``; a field may list several values.
Each selector must match exactly one leg, otherwise the generator stops,
and a selector that cannot tell two legs apart needs another field.
The remaining keys rarely need setting:

* ``remote-dir`` is the base directory on the cluster, ``$SCRATCH/ci-deploy`` by default;
* ``site`` overrides the leg's own troika site;
* ``container`` is the image the deployment runs in, the ``atos-deployer`` one by default.

All keys are listed in :doc:`../reference/manifest`.

What the generator makes
------------------------

``ci.yml`` gains a job ``deploy-dry-run`` after the HPC legs.
It plans the deployment from the run's own resolved matrix, checks that every artifact is in the artifact store,
and writes the plan to the job summary.
It holds no key, checks nothing out, and counts towards ``ci-result/hpc-atos``,
so a pull request that would break the deployment shows it before the merge.

The workflow ``deploy-hpc.yml`` is dispatched by hand, on the default branch only, with an optional ``run-id``.
Empty, it deploys the latest successful ``CI`` run of a push or the nightly build on the default branch;
a given run must be such a run too, a pull request's never.
Its ``plan`` job resolves the selected legs again, pinned to the commits that run recorded as ``resolved-pins``
(see :action:`resolve-deps`), and so arrives at the artifacts it tested.
The ``deploy`` job then fetches them with :action:`fetch-deps`,
adds a ``deploy.json`` that names the run, the commit, and every artifact,
and pushes the tree with :action:`push-hpc-tree` to ``<remote-dir>/<repo>/<run-id>/<leg>``.
Every package lies there in its own directory, as under ``$RUNNER_TEMP/install`` during the build.
The scratch purge is the only cleanup.

A run from before the deployment was set up recorded no pins for a push; deploy a newer one.

Setting up a repository
-----------------------

The deployment pushes as the ``atos-deployer`` user rather than ``citester``,
so its image pull key must reach no job that runs code under test (see :doc:`ci-yml`).
An organisation admin, once per repository:

#. creates the `deployment environment <https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments>`__
   ``hpc-deploy``, whose branch policy admits only the default branch;
#. adds the environment secrets ``ECCR_PULL_ATOS_DEPLOYER_NAME`` and ``ECCR_PULL_ATOS_DEPLOYER_TOKEN``,
   the pull robot of ``private-ci-images-atos-deployer``, and no repository or organisation secret of the same name;
#. makes sure the repository may use the runner group ``hpc`` (see :doc:`../reference/runners`).
