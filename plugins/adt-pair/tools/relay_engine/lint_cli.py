"""Store-free Engine draft lint."""

from relay_engine import errors, header, refs, strings, submit
from relay_engine.adt_cli import CommandGroup, read_draft


def _parse_references(data, draft):
    lines = submit._Lines(data, draft.header_bytes)
    for index, text in enumerate(draft.refs):
        try:
            refs.parse_ref(text)
        except errors.EngineError as refusal:
            raise submit._at(lines.of("REF", index), refusal)


def _lint(args):
    data = read_draft(args.draft)
    try:
        draft = header.parse(data)
        _parse_references(data, draft)
    except errors.EngineError as refusal:
        strings.emit('stderr', 'adt-lint-refusal', result=strings.machine_result({
            'engine_code': refusal.code,
            'line': refusal.params.get('line', getattr(refusal, 'refusal_line', None)),
        }))
        return 1
    return 0


def _build(commands):
    lint = commands.add_parser(
        'lint', description='Exit 0 means no draft-only refusal. It does not mean submit will accept the draft.',
    )
    lint.add_argument('draft')
    lint.set_defaults(handler=_lint)


LINT_GROUP = CommandGroup('lint', _build)
