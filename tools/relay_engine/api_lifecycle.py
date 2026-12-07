"""Running lifecycle acts shared by the confirmed terminal and the guarded page."""
from functools import partial

from relay_engine.api_definitions import ENGINE_PROJECT_START_RESULTS, ENGINE_PROJECT_STOP_RESULTS, MAX_OPAQUE_ID_BYTES
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.api_protocol import ComponentRefusal

_PURPOSES = ('engine_stop', 'engine_start', 'project_stop', 'project_start')
_FORMS = (('engine.stop', 'engine_stop'), ('engine.project-stop', 'project_stop'),
          ('engine.project-start', 'project_start'))
_NOT_READY = ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')
_PROJECT_UNKNOWN = ComponentRefusal('E_API_NOT_FOUND', 'project_unknown')
_NOT_SIGNED_IN = ComponentRefusal('E_API_AUTH', 'not_signed_in')
_INVALID_ARGS = ComponentRefusal('E_API_PROTOCOL', 'invalid_args')
_HANDLER_FAULT = ComponentRefusal('E_API_INTERNAL', 'handler_fault')


def make_by(purpose: str, surface: str) -> str:
    if purpose not in _PURPOSES or surface not in ('page', 'terminal'):
        raise ValueError('invalid lifecycle actor')
    return f'{purpose}|{surface}'


class LifecycleService:
    def __init__(self, store, arm_stop):
        self.store = store
        self.arm_stop = arm_stop

    def stop_engine(self, by: str) -> None:
        import sqlite3

        from relay_engine import store_layout, store_steps
        from relay_engine.api_writer import DeclaredJob, JobOutcome, UndeclaredFile, WriterUnavailable

        if self.arm_stop is None:
            raise WriterUnavailable('runtime_not_ready')

        def record(conns):
            event = store_layout.record_stop(conns['catalogue'], 'store', None, by)
            return JobOutcome(True, event)

        try:
            outcome = self.store.submit_declared(DeclaredJob(store_steps.Declared('written', {}), record))
        except sqlite3.IntegrityError as error:
            if (getattr(error, 'sqlite_errorcode', None) != sqlite3.SQLITE_CONSTRAINT_UNIQUE
                    or "index 'engine_stops_one_open'" not in str(error)):
                raise
        else:
            if not outcome.indeterminate:
                if not outcome.commit or outcome.fault is not None:
                    raise WriterUnavailable('stop_not_committed')
                self.arm_stop()
                return

        # A duplicate or an unknown commit can only authorize draining once
        # a durable, still-open whole-store stop is visible.
        def open_store_stop(conn):
            return any(row.scope == 'store' and row.project_id is None
                       for row in store_layout.open_stops(conn))

        try:
            confirmed = self.store.read_catalogue(open_store_stop)
        except (OSError, sqlite3.Error, WriterUnavailable, UndeclaredFile, store_layout.LayoutFault) as error:
            raise WriterUnavailable('stop_not_confirmed') from error
        if not confirmed:
            raise WriterUnavailable('stop_not_confirmed')
        self.arm_stop()

    def stop_project(self, project_id: str, by: str) -> str:
        return self.store.request_project_stop(project_id, by)

    def start_project(self, project_id: str, by: str) -> str:
        return self.store.request_project_start(project_id, by)

    def _active(self, project_id):
        from relay_engine import store_layout

        def active(conn):
            try:
                return store_layout.route(conn, project_id=project_id).state == 'active'
            except (ValueError, store_layout.RouteUnavailable):
                return False

        return self.store.read_catalogue(active)

    def _act(self, purpose, surface, args):
        import sqlite3

        from relay_engine.api_writer import UndeclaredFile, WriterUnavailable
        from relay_engine.store_layout import LayoutFault

        by = make_by(purpose, surface)
        try:
            if purpose == 'engine_stop':
                self.stop_engine(by)
                return {'result': 'stopping'}
            project_id = args['project_id']
            if not self._active(project_id):
                return _PROJECT_UNKNOWN
            if purpose == 'project_stop':
                value, allowed = self.stop_project(project_id, by), ENGINE_PROJECT_STOP_RESULTS
            else:
                value, allowed = self.start_project(project_id, by), ENGINE_PROJECT_START_RESULTS
            return {'result': value} if value in allowed else _HANDLER_FAULT
        except (WriterUnavailable, UndeclaredFile, LayoutFault):
            return _NOT_READY
        except (OSError, sqlite3.Error):
            return _HANDLER_FAULT

    def _terminal_act(self, purpose, principal, args):
        if type(principal) is not OperatorPrincipal or principal.surface != 'terminal':
            return _NOT_SIGNED_IN
        if purpose == 'engine_stop':
            if args:
                return _INVALID_ARGS
        else:
            if args.keys() != {'project_id'}:
                return _INVALID_ARGS
            project_id = args['project_id']
            if (type(project_id) is not str or not project_id or '\x00' in project_id
                    or len(project_id.encode('utf-8')) > MAX_OPAQUE_ID_BYTES):
                return _INVALID_ARGS
        return self._act(purpose, 'terminal', args)

    def terminal_registrations(self):
        return tuple((purpose, partial(self._terminal_act, purpose), 256) for _, purpose in _FORMS)


def _page_act(purpose, args, principal, port):
    if type(principal) is not OperatorPrincipal or principal.surface != 'page':
        return _NOT_SIGNED_IN
    return port.lifecycle._act(purpose, 'page', args)


_PAGE_HANDLERS = {operation: partial(_page_act, purpose) for operation, purpose in _FORMS}


def page_handlers():
    return dict(_PAGE_HANDLERS)
