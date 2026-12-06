"""The single local seat command group."""
from relay_engine.adt_cli import CommandGroup
from relay_engine.provisioning_cli import add_commands


def seat_group(*, resolver=None, confirm=None):
    def build(commands):
        seat = commands.add_parser('seat')
        add_commands(seat.add_subparsers(dest='seat_command', required=True), resolver=resolver,
                     confirm=confirm)
    return CommandGroup('seat', build)


SEAT_GROUP = seat_group()
