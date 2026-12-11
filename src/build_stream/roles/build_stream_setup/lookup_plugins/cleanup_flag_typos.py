# Copyright 2026 Dell Inc. or its subsidiaries. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# pylint: disable=import-error,invalid-name
"""Lookup that finds extra-vars which look like a misspelled cleanup flag.

Ansible silently ignores an unknown extra-var, so ``-e postgres_bakup=false``
leaves the default ``postgres_backup=true`` in force and PostgreSQL data is
preserved when the user meant to delete it. ``lookup('cleanup_flag_typos',
'postgres_backup', 'cleanup_credentials')`` returns the command-line extra-var
names that are not a supported flag but are one or two edits away from one, or
a truncated form of one. Other extra-vars (``postgres_image``, ...) are never
reported.
"""

from __future__ import absolute_import, division, print_function

__metaclass__ = type  # pylint: disable=invalid-name

DOCUMENTATION = r"""
name: cleanup_flag_typos
short_description: Extra-var names that look like a misspelled cleanup flag
description:
  - Returns the names of the extra-vars given on the command line that are
    not one of the supported flags but are within two edits of one, or a
    prefix (at least 8 characters) of one. Comparison is case-insensitive.
options:
  _terms:
    description: The supported flag names.
    required: true
"""

RETURN = r"""
_list:
  description: Suspicious extra-var names, sorted.
  type: list
  elements: str
"""

from ansible.plugins.lookup import LookupBase
from ansible.utils.vars import load_extra_vars

MAX_EDITS = 2
MIN_PREFIX = 8


def _edits(left, right):
    """Return the Levenshtein distance between two strings."""
    previous = list(range(len(right) + 1))
    for i, char_l in enumerate(left, 1):
        current = [i]
        for j, char_r in enumerate(right, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1,
                               previous[j - 1] + (char_l != char_r)))
        previous = current
    return previous[-1]


def looks_like_typo(name, supported):
    """Return whether ``name`` is an unsupported near-miss of a supported flag."""
    lowered = name.lower()
    if name in supported:
        return False
    return any(_edits(lowered, flag.lower()) <= MAX_EDITS
               or (len(lowered) >= MIN_PREFIX and flag.lower().startswith(lowered))
               for flag in supported)


class LookupModule(LookupBase):
    """Report extra-var names that resemble, but are not, a supported flag."""

    def run(self, terms, variables=None, **kwargs):
        """Return the sorted suspicious extra-var names."""
        supported = [str(term) for term in terms]
        names = load_extra_vars(self._loader)
        return sorted(name for name in names if looks_like_typo(name, supported))
