"""Terminal purposes bound to the queue's existing operator operations."""
from collections.abc import Mapping
from functools import partial

from relay_engine import jcs
from relay_engine.api_protocol import ComponentRefusal


# The item/action results hold fixed fields and bounded IDs. Dismiss-all can
# also return up to 1,000 UUIDs (39 bytes each in the JSON array).
_ALLOWS_LIMIT = 65536

_PURPOSES = (
    ('queue.allows', 'queue.allows', None, _ALLOWS_LIMIT),
    ('queue.revoke', 'queue.revoke', None, 2048),
    ('queue.answer', 'queue.answer', None, 2048),
    ('queue.open', 'queue.open', None, 2048),
    ('queue.dismiss', 'queue.dismiss', None, 2048),
    ('queue.dismiss_all', 'queue.dismiss-all', None, 40960),
    ('queue.go_ahead_without_review', 'queue.answer', 'go_ahead_without_review', 2048),
    ('queue.waive_verification', 'queue.answer', 'waive', 2048),
)
_WAIVERS = frozenset({'go_ahead_without_review', 'waive'})


def _act(dispatch, operation, required_choice, principal, args):
    if operation == 'queue.answer':
        answer = args.get('answer')
        choice = answer.get('choice') if isinstance(answer, Mapping) else None
        if ((required_choice is not None and choice != required_choice)
                or (isinstance(choice, str) and choice in _WAIVERS
                    and required_choice is None)):
            return ComponentRefusal('E_QUEUE_INVALID', 'choice_not_allowed')
    result = dispatch(operation, principal, args)
    if (operation == 'queue.allows' and isinstance(result, Mapping)
            and len(jcs.jcs_encode(dict(result))) > _ALLOWS_LIMIT):
        # The carrier's generic handler fault cannot tell the client why the read failed.
        # Refuse the whole list within this purpose, without changing the carrier.
        return ComponentRefusal('E_API_UNAVAILABLE', 'allows_too_large')
    return result


def registrations(dispatch):
    return tuple((purpose, partial(_act, dispatch, operation, choice), bound)
                 for purpose, operation, choice, bound in _PURPOSES)
