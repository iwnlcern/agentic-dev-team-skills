"""Store-owned project join checks."""
from relay_engine import restore_cancel, store_items
from relay_engine.api_writer import JoinPort, ProjectHeld


class Row11Unbound(Exception):
    """The row 11 checks are not yet connected."""


def row_11(port: JoinPort, project_id: str) -> None:
    raise Row11Unbound(project_id)


def project_join(port: JoinPort, project_id: str) -> None:
    if port.read(lambda conn: restore_cancel.held(conn, project_id)) is not None:
        raise ProjectHeld(project_id, 'other', 'restore_held')
    report = port.read_catalogue(lambda cat: store_items.lowest_unended_raise(
        cat, kind='report_awaiting_confirmation', project_id=project_id))
    if report is not None:
        raise ProjectHeld(project_id, 'other', f'report_unconfirmed:{report}')
    row_11(port, project_id)
