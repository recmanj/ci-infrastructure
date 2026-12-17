# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""``ci-infrastructure-release``: the commands the release actions run."""

from __future__ import annotations

import click

from . import bundle, conda, gate, nexus, record, source_deps


@click.group(help=__doc__)
def main() -> None:
    pass


main.add_command(gate.main)
main.add_command(source_deps.main)
main.add_command(bundle.create_cmd)
main.add_command(bundle.unpack_cmd)
main.add_command(nexus.main)
main.add_command(conda.main)
main.add_command(record.main)


if __name__ == "__main__":
    main()
