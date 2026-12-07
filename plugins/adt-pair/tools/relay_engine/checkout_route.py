"""Read checkout registrations and repository names without taking a write turn."""
from collections.abc import Callable
from contextlib import closing
from typing import Literal

from relay_engine import store_layout

CheckoutRoute = store_layout.CheckoutRoute


def open_on_inode(catalogue_conn, *, dev: int, ino: int) -> CheckoutRoute | None:
    """Return the latest open route on the checkout's two filesystem keys."""
    return next((row for row in store_layout.checkout_routes(catalogue_conn, dev=dev, ino=ino)
                 if row.ended_at is None), None)


def registered(catalogue_conn, *, dev: int, ino: int,
               checkout_id: str | None) -> CheckoutRoute | None:
    """Require both filesystem identity and a matching id for registration."""
    route = open_on_inode(catalogue_conn, dev=dev, ino=ino)
    return route if route is not None and route.checkout_id == checkout_id else None


def repository_state(project: str, repository: str, *, read_ledger: Callable,
                     served: bool) -> Literal['known', 'new', 'new_unservable']:
    """Classify absence only after a successful read of the requested ledger."""
    def exists(conn):
        with closing(conn.execute('SELECT 1 FROM repositories WHERE project_id = ? AND name = ?',
                                  (project, repository))) as cursor:
            return cursor.fetchone() is not None

    if read_ledger(project, exists):
        return 'known'
    return 'new' if served else 'new_unservable'


def wire_bool(value: bool) -> str:
    return 'true' if value else 'false'


def bool_from_wire(value: str) -> bool:
    if value == 'true':
        return True
    if value == 'false':
        return False
    raise ValueError('checkout wire flag must be true or false text')
