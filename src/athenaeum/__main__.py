# SPDX-License-Identifier: Apache-2.0
"""``python -m athenaeum`` -- the same entry point as the ``athenaeum`` console script."""

from athenaeum.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
