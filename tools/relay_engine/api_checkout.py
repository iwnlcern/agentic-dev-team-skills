"""Unsigned, read-only checkout registration routes."""
from contextlib import closing
from dataclasses import dataclass
import os

from relay_engine import api_compose, api_definitions as d, errors
from relay_engine.api_protocol import ComponentRefusal

_ROUTE = 'checkout.route'
_NOT_READY = ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')


@dataclass(frozen=True)
class _CatalogueSnapshot:
    registered: bool
    project_id: str | None
    project_name: str | None
    repository_id: str | None
    pending: bool
    requested_project_id: str | None


def _snapshot(conn, dev, ino, checkout_id, requested_project):
    from relay_engine import store_layout

    rows = store_layout.checkout_routes(conn, dev=dev, ino=ino)
    route = next((row for row in rows if row.ended_at is None), None)
    open_project_id = route.project_id if route is not None else None
    open_name = None
    if open_project_id is not None:
        with closing(conn.execute('SELECT name FROM project_routes WHERE project_id = ?',
                                  (open_project_id,))) as cursor:
            found = cursor.fetchone()
        open_name = found[0] if found is not None else None
    requested_project_id = None
    if requested_project is not None:
        with closing(conn.execute('SELECT project_id FROM project_routes WHERE name = ?',
                                  (requested_project,))) as cursor:
            found = cursor.fetchone()
        requested_project_id = found[0] if found is not None else None
    return _CatalogueSnapshot(
        route is not None and route.checkout_id == checkout_id, open_project_id, open_name,
        route.repository_id if route is not None else None,
        any(row.ledger_synced_at is None for row in rows), requested_project_id)


def _checkout_keys(directory):
    from relay_engine import checkout_lock

    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        info = os.fstat(fd)
        checkout_id = checkout_lock.read_checkout_id(checkout_lock.HeldCheckout(fd, info.st_dev, info.st_ino))
        return info.st_dev, info.st_ino, checkout_id
    finally:
        os.close(fd)


def _refused_read(error):
    return not isinstance(error, errors.EngineError) or error.code == 'E-SCHEMA-MISMATCH'


def _route(args, _principal, port):
    from relay_engine import api_writer, checkout_route, store_layout, store_steps

    refusals = (api_writer.WriterUnavailable, store_layout.LayoutFault,
                api_writer.UndeclaredFile, errors.EngineError)
    try:
        dev, ino, checkout_id = _checkout_keys(args['git_common_dir'])
    except OSError:
        return _NOT_READY
    requested_project = args.get('project')
    requested_repository = args.get('repository')
    both_present = requested_project is not None and requested_repository is not None
    try:
        catalogue = port.read_catalogue(
            lambda conn: _snapshot(conn, dev, ino, checkout_id, requested_project if both_present else None))
    except refusals as error:
        if not _refused_read(error):
            raise
        return _NOT_READY

    # Leave the catalogue callback before either guarded ledger read.
    def read_ledger(project, fn):
        declaration = store_steps.Declared(None, {project: 'read'})
        return port.read_declared(declaration, lambda connections: fn(connections[project]))

    repository_name = None
    name_unread = False
    if catalogue.project_id is not None:
        def read_name(conn):
            with closing(conn.execute('SELECT name FROM repositories WHERE id = ?',
                                      (catalogue.repository_id,))) as cursor:
                row = cursor.fetchone()
            return row[0] if row is not None else None

        try:
            repository_name = read_ledger(catalogue.project_id, read_name)
        except refusals as error:
            if not _refused_read(error):
                raise
            name_unread = True

    state = None
    if both_present and (catalogue.project_id is None
                         or catalogue.project_id == catalogue.requested_project_id):
        asked = catalogue.requested_project_id
        if asked is None:
            return ComponentRefusal('E_API_NOT_FOUND', 'project_unknown')
        try:
            served = asked in port.served_projects()
            state = checkout_route.repository_state(
                asked, requested_repository, read_ledger=read_ledger, served=served)
        except refusals as error:
            if not _refused_read(error):
                raise
            return _NOT_READY

    return {'registered': checkout_route.wire_bool(catalogue.registered),
            'open_on_inode': checkout_route.wire_bool(catalogue.project_id is not None),
            'project': catalogue.project_name, 'repository': repository_name,
            'repository_id': catalogue.repository_id if catalogue.registered else None,
            'pending': checkout_route.wire_bool(catalogue.pending),
            'repository_name_unread': checkout_route.wire_bool(name_unread),
            'repository_state': state}


def checkout_component() -> api_compose.ApiComponent:
    ref = d.TypeRef

    def fields(*specs):
        return d.Record(tuple(d.FieldDef(name, ref(type_name), *extra)
                              for name, type_name, *extra in specs))

    types = (
        d.TypeDef('CheckoutOptionalText', d.Nullable(ref('Utf8'))),
        d.TypeDef('CheckoutOptionalRepositoryId', d.Nullable(ref('OpaqueId'))),
        d.TypeDef('CheckoutRouteFlag', d.LiteralSet(('true', 'false'))),
        d.TypeDef('CheckoutRepositoryState', d.LiteralSet(('known', 'new', 'new_unservable'))),
        d.TypeDef('CheckoutOptionalRepositoryState', d.Nullable(ref('CheckoutRepositoryState'))),
        d.TypeDef('CheckoutRouteArgs', fields(
            ('git_common_dir', 'Utf8'), ('project', 'CheckoutOptionalText', True),
            ('repository', 'CheckoutOptionalText', True))),
        d.TypeDef('CheckoutRouteResult', fields(
            ('registered', 'CheckoutRouteFlag'), ('open_on_inode', 'CheckoutRouteFlag'),
            ('project', 'CheckoutOptionalText'), ('repository', 'CheckoutOptionalText'),
            ('repository_id', 'CheckoutOptionalRepositoryId'),
            ('pending', 'CheckoutRouteFlag'), ('repository_name_unread', 'CheckoutRouteFlag'),
            ('repository_state', 'CheckoutOptionalRepositoryState'))),
    )
    error = ref('ApiError')
    operation = d.OperationDef(_ROUTE, ref('CheckoutRouteArgs'), ref('CheckoutRouteResult'),
                               error, 'unsigned', 'pure_observation', 'read_repeat', 'none')
    return api_compose.ApiComponent('checkout', d.DefinitionGraph(types, (operation,), error),
                                    {_ROUTE: _route}, lambda context: context.port)
