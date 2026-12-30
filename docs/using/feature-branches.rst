.. SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
..
.. SPDX-License-Identifier: Apache-2.0

Coordinated changes across repositories
=======================================

Some changes span several repositories, e.g. a changed ``eckit`` interface that ``eccodes`` starts to use.
Tested one by one, both sides fail:
``eckit``'s :doc:`downstream CI <downstream-ci>` builds ``eccodes``' ``develop``, which does not use the changed interface yet,
and ``eccodes``' own CI builds against ``eckit``'s ``develop``, which does not have it yet.

Such changes go on special branches starting with ``sync/``.
Whenever a branch with this prefix exists in two repos, each with an open pull request,
the CI tests these branches automatically against each other.


.. figure:: feature-branches.svg
   :alt: Two chains ecbuild, eckit, eccodes. Top: only eckit is on a branch, fix-leak; the others are on develop.
         Bottom: eckit and eccodes are both on sync/api-change and are built together; ecbuild is on develop.
   :width: 100%

On such a branch, :action:`resolve-deps` resolves every upstream that has a branch of the same name with an open pull request at that branch,
and all others at their ``ref`` from :doc:`../configuring/manifest`.
In a :doc:`downstream <../configuring/downstream>` run, :action:`pick-ref` likewise checks out each consumer's branch of that name,
where it has an open pull request.
In the example, ``eccodes``' ``sync/api-change`` is therefore always built against ``eckit``'s,
while ``ecbuild`` stays on ``develop``.
Any other branch, such as ``fix-leak``, or such a branch that exists in one repository only,
keeps testing against ``ref`` from :doc:`../configuring/manifest`.
So does a sync branch whose pull request is closed or not yet opened:
a green run must not depend on upstream changes that are not on their way to being merged.

Stacked pull requests
---------------------

A change that is one pull request in ``eckit`` may take several in ``eccodes``.
These go on branches below the name of the first:

.. code:: text

   eckit     sync/api-change
   eccodes   sync/api-change/decoder
             sync/api-change/encoder

Where an upstream or consumer has no branch of exactly the same name with an open pull request,
the last part of the name is dropped until one matches, but never down to ``sync`` alone.
Both ``eccodes`` branches are therefore built against ``eckit``'s ``sync/api-change``,
and a branch ``sync/api-change/decoder`` in ``multio`` against that of ``eccodes`` and ``sync/api-change`` of ``eckit``.

Two consequences are worth knowing:

- Names are only shortened, never extended:
  the downstream CI of ``eckit``'s ``sync/api-change`` does not find the branches below it, and builds ``eccodes``' ``develop``.
  Request the downstream CI on the ``eccodes`` pull requests instead, see :doc:`downstream-ci`.
- Git allows no branch below another one, so ``sync/api-change`` and ``sync/api-change/decoder`` cannot exist in the same repository.
  A stack within one repository needs siblings, e.g. ``sync/api-change/1-decoder`` and ``sync/api-change/2-encoder``.

Merging
-------

If all synchronised pull requests are ready, they shall be merged in rapid succession from upstream to downstream,
``eckit`` before ``eccodes`` in this example.

That order is listed at the end of each pull request's description.
Whenever a pull request from such a branch opens, reopens or closes, :action:`sync-branch-prs` rewrites the list in all of them:
the open and merged pull requests from ``sync/<name>`` and all branches below it, upstream first, each once.

.. code:: markdown

   <!-- SYNC-BRANCH_BEGIN -->
   Synchronised rollout:

   - https://github.com/ecmwf/eckit/pull/386
   - https://github.com/ecmwf/eccodes/pull/611
   <!-- SYNC-BRANCH_END -->

The block comes after the Contributor Declaration, where :action:`check-pr-declaration` ignores it;
do not edit it, as the next run replaces it.
It needs at least two pull requests.
In a public repository, a pull request of a private one is listed without its URL, e.g. as ``PR in pgen (private)``.
The generator writes the workflow as ``pr-sync-branch.yml`` into every repository with a manifest.

This does not work for pull requests from forks: a fork's branch name is never matched,
and its pull request is always built against the ``ref`` of the other repositories, see :doc:`fork-pull-requests`.
A coordinated change therefore needs its branches in the repositories themselves.
