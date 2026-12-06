"""Generator-safe Platform component assembly with deferred runtime services."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from relay_engine import api_compose, api_definitions, api_delivery, api_protocol
from relay_engine import api_provisioning, api_registry, api_relay_reads, api_settings, errors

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

    def terminal_registrations(self):
        def replace_top(principal, args):
            return self.provisioning.replace_top(args, principal)

        return (('seat_replace_top', replace_top, 65536),)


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


def platform_handlers(*, include_open_at: bool = False) -> Mapping[str, Callable]:
    handlers = {'console.open-at': _console_open_at} if include_open_at else {}
    for additions in (api_protocol.discovery_handlers(), api_protocol.session_handlers(),
                      api_protocol.submit_handlers(), api_relay_reads.reads_handlers(),
                      api_settings.settings_handlers(), api_delivery.delivery_handlers(),
                      api_provisioning.provisioning_handlers()):
        if handlers.keys() & additions.keys():
            raise ValueError('overlapping_handler')
        handlers.update(additions)
    return handlers


def _platform_port(context):
    from relay_engine import api_provisioning_service, api_relay_reads_service
    from relay_engine import api_sessions, api_settings_service, api_submit
    return PlatformPort(api_sessions.SessionService(context.port, context.clock,
                        delivery_store_id=context.delivery_store_id),
        api_submit.SubmitService(context),
        api_relay_reads_service.RelayReadsService(context),
        api_settings_service.SettingsService(context),
        api_delivery.DeliveryService(context.port, context.clock, context.delivery_store_id),
        api_provisioning_service.ProvisioningService(context))


def platform_component(*, include_open_at: bool = False) -> api_compose.ApiComponent:
    base = api_definitions.platform_definitions(include_open_at=include_open_at)
    reads = api_relay_reads.reads_definitions()
    settings = api_settings.settings_definitions()
    provisioning = api_provisioning.provisioning_definitions()
    definitions = replace(base, types=base.types + reads.types + settings.types + provisioning.types,
                          operations=base.operations + reads.operations + settings.operations
                          + provisioning.operations)
    return api_compose.ApiComponent('platform', definitions,
                                    platform_handlers(include_open_at=include_open_at), _platform_port)


def platform_components() -> tuple[api_compose.ApiComponent, ...]:
    from relay_engine.api_authority import authority_component
    from relay_engine.api_terminal import terminal_component
    from relay_engine.operator_queue.component import queue_component

    return (platform_component(include_open_at=True), queue_component(),
            authority_component(), terminal_component())


def build_platform() -> PlatformBuild:
    composition = api_compose.compose_components(platform_components())
    registry = api_registry.compile_registry(composition.definitions, composition.handlers,
                                             (errors.api_error_catalog(),))
    return PlatformBuild(registry, composition)
