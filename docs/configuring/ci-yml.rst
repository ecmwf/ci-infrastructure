.. SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
..
.. SPDX-License-Identifier: Apache-2.0

Write your ci.yml
=================

First and foremost, a repository can always simply write its own CI.
``ci-infrastructure`` does not replace GitHub Actions, it only adds building blocks to it;
especially for reusing other artifacts from the ECMWF stack.
If GitHub Actions is new to you, start with
`Understanding GitHub Actions <https://docs.github.com/en/actions/get-started/understand-github-actions>`__
and keep the
`workflow syntax <https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax>`__
at hand.

Generated or your own
---------------------

A repository with a ``.ci/manifest.toml`` gets its ``ci.yml`` from
:doc:`ci-infrastructure-generate <../reference/cli/ci-infrastructure-generate>`, like its downstream workflows:
the approval gate, ``pre-commit``, ``resolve``, one job per ``[matrix.<kind>]``, and the ``ci-result`` jobs.
The jobs that run the code under test hold only the reader App's key and the S3 key,
and a missing upstream artifact is rebuilt from a job without a checkout, see `Keys in jobs that run code`_.
A change to how ``ci.yml`` should look then reaches every such repository with the next regeneration.
Build steps live in the recipes (:doc:`job-scripts`), legs and images in the manifest (:doc:`manifest`).

Some ``[package]`` keys shape the file:
``ci-schedule`` (see :ref:`nightly-builds`),
``ci-pre-commit = false`` drops the ``pre-commit`` job,
``full-history = true`` checks out the whole history, e.g. for setuptools-scm,
``ci-paths-ignore`` sets ``paths-ignore`` on ``push`` and ``pull_request``,
and ``fork-pull-requests`` (:doc:`fork-pull-requests`).
A kind that only another workflow runs, such as publishing, sets ``ci = false``.

``ci-yml = "custom"`` leaves ``ci.yml`` to the repository; the generator never touches it again.
``ci-infrastructure-generate --print-ci-yml`` prints the generated one as a start.
A custom ``ci.yml`` is held to the same pre-commit hooks as the generated one:
``check-ci-approval``, ``check-ci-result``, and ``check-ci-credentials``.
The rest of this page is about writing one.

A minimal example
-----------------

A small Python project could test itself with the following ``.github/workflows/ci.yml``:

.. code:: yaml

   name: CI

   on:
     push:
       branches: [main]
     pull_request:

   permissions:
     contents: read

   jobs:
     pre-commit:
       runs-on: ubuntu-latest
       steps:
         - uses: actions/checkout@v6
         - uses: ecmwf/ci-infrastructure/actions/pre-commit@main

     test:
       needs: pre-commit
       runs-on: arc-runner-normal
       container:
         image: eccr.ecmwf.int/public-ci-images/ubuntu24.04-base:latest
       steps:
         - uses: ecmwf/ci-infrastructure/actions/announce-image@main
         - uses: actions/checkout@v6
         - run: |
             python3 -m venv .venv
             .venv/bin/pip install . pytest
             .venv/bin/python -m pytest

The jobs run in sequence, and the tests start only if :action:`pre-commit` succeeded.
It rejects formatting and lint errors cheaply,
on a GitHub-hosted runner,
before the actual tests occupy a larger runner.
A public repository uses ``ubuntu-latest``, which is free there and has four CPUs;
elsewhere the single-CPU ``ubuntu-slim`` costs less.
The tests run on the self-hosted ``arc-runner-normal`` group inside one of the official images;
the runner groups and images to choose from are listed in :doc:`../reference/runners`.
:action:`announce-image` comes first in every job with a ``container:``,
so that the log states which image the job ran in.
The virtual environment keeps the project's packages apart from ``ci-infrastructure``,
which is installed into the same interpreter.

The workflow's name matters
---------------------------

The name ``CI`` is not arbitrary.
Downstream CI starts once a workflow named exactly ``CI`` has completed successfully,
so a repository that wants to use the downstream CI has to use that name.
A repository that does not take part is free to name its workflows as it likes.

The required check
------------------

The default branch requires a single check, ``ci-result``,
so that renaming a job or a matrix leg never touches the branch rules.
It is a commit status that :action:`ci-result` posts from the last job of ``ci.yml``:

.. code:: yaml

   jobs:
     # ... pre-commit, test, ...

     ci-result:
       name: collect results
       if: always()
       needs: [test]
       runs-on: ubuntu-latest
       permissions:
         statuses: write
       steps:
         - uses: ecmwf/ci-infrastructure/actions/ci-result@main
           with:
             needs: ${{ toJSON(needs) }}

Every needed job must succeed; skipped counts as failed.
A failure therefore propagates: the jobs after it are skipped, and ``ci-result`` fails.
So ``needs:`` may list just the end jobs, the ones no other job needs.
Only a job with ``if: always()``, ``!cancelled()`` or ``failure()`` runs despite a failure before it;
list what it needs as well if that should count.
Without ``if: always()`` on the job itself, a failed job would skip it, and nothing would be posted.

The job's own check run is named ``collect results``, never ``ci-result``, so that only the status counts.
A fork's own ``pull_request`` run posts nothing.
In a repository with ``ci-fork.yml``, its call of ``ci.yml`` posts ``ci-result`` onto the fork's commit;
elsewhere the check stays expected until a maintainer merges, bypassing the rule.

The ``check-ci-result`` pre-commit hook checks that the job exists, runs ``if: always()``
with ``statuses: write`` and ``name: collect results``, needs at least one job,
and passes ``toJSON(needs)`` to the action.

.. code:: yaml

   # .pre-commit-config.yaml
   - repo: https://github.com/ecmwf/ci-infrastructure
     rev: <commit>
     hooks:
       - id: check-ci-result

The regenerate bot pins this ``rev`` to the commit of the generator that wrote the workflows.
Alternatively, the gate runs both checks in CI (see `Fork pull requests`_):

.. code:: yaml

   - uses: ecmwf/ci-infrastructure/actions/require-ci-approval@main
     with:
       check-workflows: 'true'

With this input, the hook block is optional, and with it the bot's pinning:
a ``.pre-commit-config.yaml`` without the ci-infrastructure repo is left as it is.
This suits a repository whose ``.pre-commit-config.yaml`` is synced from elsewhere.

HPC legs
--------

Legs that build on the HPC (see :doc:`hpc`) are scarce, so a pull request runs them only once it carries the label ``run-hpc-ci``,
or waives them with ``hpc-ci-not-needed``, just as ``downstream-ci-not-needed`` waives the downstream CI.
They report a second status, ``ci-result/hpc-atos``, which a repository with HPC legs also requires before merge.
:action:`hpc-gate` decides whether they run, and a second :action:`ci-result` job collects them:

.. code:: yaml

   jobs:
     hpc-gate:
       needs: ci-approval
       runs-on: ubuntu-latest
       permissions:
         pull-requests: read
       outputs:
         run: ${{ steps.gate.outputs.run }}
       steps:
         - id: gate
           uses: ecmwf/ci-infrastructure/actions/hpc-gate@main

     wait-build-hpc:
       needs: [ci-approval, resolve, hpc-gate]
       if: needs.hpc-gate.outputs.run == 'true'
       # ...

     build-hpc:
       needs: [resolve, wait-build-hpc]
       # ...

     ci-result:
       needs: [hpc-gate, test]  # no HPC job
       # ...

     collect-result-hpc:
       name: collect HPC results
       if: always() && needs.hpc-gate.outputs.run == 'true'
       needs: [hpc-gate, wait-build-hpc, build-hpc]
       runs-on: ubuntu-latest
       permissions:
         statuses: write
       steps:
         - uses: ecmwf/ci-infrastructure/actions/ci-result@main
           with:
             needs: ${{ toJSON(needs) }}
             context: ci-result/hpc-atos

Outside a pull request the HPC legs always run.
On a pull request :action:`hpc-gate` lets them run only with ``run-hpc-ci``, and ``collect-result-hpc`` posts their result as ``ci-result/hpc-atos``.
:action:`hpc-label-decision` (below) sets it to success for ``hpc-ci-not-needed`` alone.
Until then nothing posts it, so, like the downstream statuses, the required check blocks the merge as *Expected*.
The HPC legs never count towards ``ci-result``.

Adding ``run-hpc-ci`` later starts the HPC legs by itself, without running the rest of ``CI`` again.
The generator writes ``pr-label-hpc-ci.yml`` into every repository with HPC legs,
which runs :action:`hpc-label-decision` on a change of either label and whenever ``CI`` completes.
If the pull request's ``CI`` finished with its HPC legs skipped, it re-runs the job ``hpc-gate``,
and with it every job that needs it: the HPC legs, ``collect-result-hpc`` and ``ci-result``.
If ``CI`` is still running, it does so once ``CI`` has completed.
The gate reads the labels anew, since a re-run keeps the event of the run it repeats.
The downstream CI follows the re-run's completion; its ``runner`` lane skips such an attempt, whose runner legs did not run again.
Removing a label never resets the result of HPC legs that ran.

``check-ci-result`` also checks ``collect-result-hpc`` if it exists:
an ``if:`` with ``always()``, ``name: collect HPC results``, ``statuses: write``, at least one needed job,
and ``toJSON(needs)`` and ``context: ci-result/hpc-atos`` passed to the action.

What comes next
---------------

Whatever a repository does in its ``ci.yml`` is up to it.
Only a repository that uses other ECMWF packages, or is used by them,
has to declare its contents and dependencies; this is the subject of :doc:`manifest`.
A change that spans several such repositories is tested with :doc:`../using/feature-branches`.

Fork pull requests
------------------

A pull request from a fork runs this workflow as well, only without access to secrets.
On a self-hosted runner this means outside code on our hardware,
so :action:`require-ci-approval` stops it unless a maintainer approved it.
Even then it cannot build anything without the secrets.

A repository with ``fork-pull-requests = true`` (see :doc:`fork-pull-requests`)
runs an approved fork commit through ``ci-fork.yml``, which calls this workflow.
For that, ``ci.yml`` needs three changes:

.. code:: yaml

   on:
     # ... the existing triggers, unchanged ...
     workflow_call:

   jobs:
     ci-approval:
       # A fork's own pull_request run does nothing; ci-fork.yml runs this workflow instead.
       if: github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository
       runs-on: ubuntu-latest
       permissions:
         pull-requests: write
       steps:
         - uses: ecmwf/ci-infrastructure/actions/require-ci-approval@main

     build:
       needs: [ci-approval, resolve]
       steps:
         # Not actions/checkout: under pull_request_target that is the base branch.
         - uses: ecmwf/ci-infrastructure/actions/checkout-under-test@main
           with:
             allow-unsafe-pr-checkout: ${{ github.event_name == 'pull_request_target' }}

- ``on:`` also has ``workflow_call``.
- The gate job is called ``ci-approval`` and skips a fork's ``pull_request`` run.
- Every checkout of the repository itself uses :action:`checkout-under-test` with exactly this ``allow-unsafe-pr-checkout``;
  checkouts of other repositories (with ``repository:``) may stay ``actions/checkout``.

The ``check-ci-approval`` pre-commit hook checks all three.

With ``check-workflows: 'true'``, :action:`require-ci-approval` runs ``check-ci-approval`` and ``check-ci-result``
itself, with the same ci-infrastructure package as the other actions, once the gate passed, so a repository may drop the hooks.
It checks the workflows of the commit under test, the one :action:`checkout-under-test` checks out,
from a sparse checkout of ``.github`` and ``.ci`` into a directory of its own, removed afterwards.
That is a fork's code under ``pull_request_target``, approved by then; it is only parsed, never run or imported.
A failure there is titled ``Workflow check``, never ``CI approval``.
The gate job then needs ``contents: read`` as well.

Keys in jobs that run code
--------------------------

A job that checks the repository out, builds, fetches deps, or runs a local action runs code under test:
a pull request's, or, downstream, the code of an upstream pull request that the job links against.
Whatever key that job holds, the code can read.
Only the reader App's key (``CI_READER_APP_*``) and the S3 key (``ARTIFACT_S3_*``, ``AWS_*``, and ``SCCACHE_*``) may sit there;
an HPC leg, i.e. a job using :action:`build-on-hpc`, may also hold its image pull (``ECCR_PULL_*``) and HPC user (``HPC_CI_*``).
Any other key belongs in a job without a checkout, e.g. the one that reports or dispatches.
Only ``schedule``, and ``push`` to ``main``, ``master``, or ``develop`` or of tags, never run code under test.

A job that needs another key anyway, e.g. to publish a release, names a
`deployment environment <https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments>`__
whose branch policy admits only the default branch and tags, and holds the key as a secret of that environment:

.. code:: yaml

   publish:
     environment: crates-io
     steps:
       - uses: actions/checkout@<sha>
       - run: cargo publish
         env:
           CARGO_REGISTRY_TOKEN: ${{ secrets.CARGO_REGISTRY_TOKEN }}

GitHub then withholds the secret from a run on any other ref, so the hook does not check such a job.
The environment must be named literally, not by an expression.
A repository or organisation secret of the same name would still reach the job from any ref,
so the key must exist only in the environment.
The generated ``deploy-hpc.yml`` holds its image pull key this way, in the environment ``hpc-deploy`` (see :doc:`deploy`).

The ``check-ci-credentials`` pre-commit hook checks this, and two more rules:
a token is minted with ``actions/mint-token``, never with ``actions/create-github-app-token`` itself,
and no secret is handed to every job, through the workflow's ``env:``, ``toJSON(secrets)``, or ``secrets: inherit`` into another owner's workflow.
A job it should not check goes under ``credentials:`` in ``.github/ci-approval-allowlist.yml``, with a reason:

.. code:: yaml

   credentials:
     - workflow: publish-crates.yml
       jobs: [publish]
       reason: Runs only on tags; the crates.io token cannot be split from the build.
