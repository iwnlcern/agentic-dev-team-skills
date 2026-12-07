"""Generator-safe Platform component assembly with deferred runtime services."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from functools import partial
import os
import re
from typing import TYPE_CHECKING

from relay_engine import api_compose, api_definitions, api_delivery, api_protocol
from relay_engine import api_lifecycle, api_provisioning, api_registry, api_relay_reads, api_settings, errors

if TYPE_CHECKING:
    from relay_engine.api_settings_service import SettingsPort


@dataclass(frozen=True)
class PlatformPort:
    sessions: api_protocol.SessionPort
    submit: api_protocol.SubmitPort
    reads: api_relay_reads.RelayReadsPort
    settings: SettingsPort
    delivery: api_delivery.DeliveryService
    provisioning: api_provisioning.ProvisioningPort
    open_at: Callable[[str], str] | None = None
    lifecycle: api_lifecycle.LifecycleService | None = None

    def terminal_registrations(self):
        def replace_top(principal, args):
            return self.provisioning.replace_top(args, principal)

        provisioning = (('seat_replace_top', replace_top, 65536),)
        lifecycle = () if self.lifecycle is None else self.lifecycle.terminal_registrations()
        return provisioning + lifecycle


@dataclass(frozen=True)
class PlatformBuild:
    registry: api_registry.FrozenApiRegistry
    composition: api_compose.Composition


def _console_open_at(args, _principal, port: PlatformPort):
    if port.open_at is not None:
        try:
            return {'path': port.open_at(args['item_id'])}
        except (OSError, ValueError):
            pass
    return api_protocol.ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')


def stop_time_text(stored: str) -> str:
    if re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+00:00', stored):
        return stored[:-6] + 'Z'
    return stored


def service_projects(routes, stops, served) -> list:
    """Project the authoritative routes without changing their order."""
    stopped = {row.project_id: row.stopped_at for row in stops if row.scope == 'project'}
    return [
        {'project_id': route.project_id, 'name': route.name,
         'state': ('stopped' if route.project_id in stopped else
                   'served' if route.project_id in served else 'not_served_yet'),
         'stopped_since': (stop_time_text(stopped[route.project_id])
                           if route.project_id in stopped else None)}
        for route in routes if route.state == 'active'
    ]


def _engine_status(_args, _principal, port: PlatformPort):
    from relay_engine import lifecycle_state, store_layout, store_steps, supervision
    from relay_engine.api_writer import WriterUnavailable

    def snapshot(conns):
        db = conns['catalogue']
        return store_layout.project_routes(db), store_layout.open_stops(db)

    store = port.lifecycle.store
    try:
        routes, stops = store.read_declared(store_steps.Declared('read', {}), snapshot)
        projects = service_projects(routes, stops, store.served_projects())
        view = supervision.view_for(store.store_id())
    except WriterUnavailable:
        return api_protocol.ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')
    observation = lifecycle_state.EngineState(
        state='running', build_id=None, pid=os.getpid(), store_state='serving',
        held_causes=(), stopped_since=None, holder=None, projects=(), lines=(),
        workers=() if view is None else tuple(asdict(worker) for worker in view.status().workers if worker.started),
        stopped_by=None, mode='normal', normal_ready_path=None, down_reason=None,
        restore_observation=lifecycle_state.RestoreNotChecked())
    answer = lifecycle_state.state_json(observation)
    answer['projects'] = projects
    return answer


def platform_handlers(*, include_open_at: bool = False, include_lifecycle: bool = False) -> Mapping[str, Callable]:
    handlers = {'console.open-at': _console_open_at} if include_open_at else {}
    for additions in (api_protocol.discovery_handlers(), api_protocol.session_handlers(),
                      api_protocol.submit_handlers(), api_relay_reads.reads_handlers(),
                      api_settings.settings_handlers(), api_delivery.delivery_handlers(),
                      api_provisioning.provisioning_handlers()):
        if handlers.keys() & additions.keys():
            raise ValueError('overlapping_handler')
        handlers.update(additions)
    if include_lifecycle:
        handlers.update(api_lifecycle.page_handlers())
        handlers['engine.status'] = _engine_status
    return handlers


def _platform_port(context, *, include_lifecycle):
    from relay_engine import api_provisioning_service, api_relay_reads_service
    from relay_engine import api_sessions, api_settings_service, api_submit
    return PlatformPort(api_sessions.SessionService(context.port, context.clock,
                        delivery_store_id=context.delivery_store_id),
        api_submit.SubmitService(context),
        api_relay_reads_service.RelayReadsService(context),
        api_settings_service.SettingsService(context),
        api_delivery.DeliveryService(context.port, context.clock, context.delivery_store_id),
        api_provisioning_service.ProvisioningService(context),
        lifecycle=(api_lifecycle.LifecycleService(context.port, getattr(context, 'arm_lifecycle_stop', None))
                   if include_lifecycle else None))


def platform_component(*, include_open_at: bool = False, include_lifecycle: bool = False) -> api_compose.ApiComponent:
    base = api_definitions.platform_definitions(include_open_at=include_open_at)
    reads = api_relay_reads.reads_definitions()
    settings = api_settings.settings_definitions()
    provisioning = api_provisioning.provisioning_definitions()
    definitions = replace(base, types=base.types + reads.types + settings.types + provisioning.types,
                          operations=base.operations + reads.operations + settings.operations
                          + provisioning.operations)
    if include_lifecycle:
        lifecycle = api_definitions.lifecycle_definitions()
        definitions = replace(definitions, types=definitions.types + lifecycle.types,
                              operations=definitions.operations + lifecycle.operations)
    return api_compose.ApiComponent('platform', definitions,
                                    platform_handlers(include_open_at=include_open_at,
                                                      include_lifecycle=include_lifecycle),
                                    partial(_platform_port, include_lifecycle=include_lifecycle))


def platform_components() -> tuple[api_compose.ApiComponent, ...]:
    from relay_engine.api_act import act_component
    from relay_engine.api_authority import authority_component
    from relay_engine.api_checkout import checkout_component
    from relay_engine.api_terminal import terminal_component
    from relay_engine.operator_queue.component import queue_component

    return (platform_component(include_open_at=True, include_lifecycle=True), queue_component(),
            authority_component(), terminal_component(), act_component(), checkout_component())


def build_platform() -> PlatformBuild:
    composition = api_compose.compose_components(platform_components())
    registry = api_registry.compile_registry(composition.definitions, composition.handlers,
                                             (errors.api_error_catalog(),))
    return PlatformBuild(registry, composition)
