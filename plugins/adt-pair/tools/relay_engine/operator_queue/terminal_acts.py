"""Terminal purposes bound to the queue's existing operator operations."""
from collections.abc import Mapping
from functools import partial

from relay_engine.api_protocol import ComponentRefusal


# The item/action results hold fixed fields and bounded IDs. Dismiss-all can
# also return up to 1,000 UUIDs (39 bytes each in the JSON array).
_PURPOSES = (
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
    return dispatch(operation, principal, args)


def registrations(dispatch):
    return tuple((purpose, partial(_act, dispatch, operation, choice), bound)
                 for purpose, operation, choice, bound in _PURPOSES)
