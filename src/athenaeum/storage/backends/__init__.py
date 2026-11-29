# SPDX-License-Identifier: Apache-2.0
"""Storage backends (storage epic athenaeum#3221).

A backend implements :class:`athenaeum.storage.backend.Backend`. This package
imports nothing at module scope: ``memory`` and ``files`` are separate
modules, each importing only the standard library and
:mod:`athenaeum.storage.backend`.
"""
