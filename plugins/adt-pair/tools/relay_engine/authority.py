"""Check current authority for a v3 act and read its artifacts."""
import hashlib
import os

from relay_engine.paths import Root, _parts, _read_regular_at, _open_parent


def read_artifact(root, locator):
    """Resolve a root/sprint artifact, reading a regular file without FIFO waits."""
    _parts(locator)
    snapshots = []
    for base in dict.fromkeys((root, root.parent.parent)):
        # Root paths are canonical daemon roots; every artifact component is
        # opened relative to a held descriptor, with no symlink following.
        with Root(base) as directory:
            try:
                parent, name = _open_parent(directory.dirfd, locator)
                try:
                    snapshots.append(_read_regular_at(parent, name))
                finally:
                    os.close(parent)
            except FileNotFoundError:
                continue
    if not snapshots:
        raise FileNotFoundError(locator)
    if any(data != snapshots[0] for data in snapshots[1:]):
        raise OSError('artifact locations disagree')
    return snapshots[0]


_GIT_BLOB_HASHES = {'git-sha1': hashlib.sha1, 'git-sha256': hashlib.sha256}


def working_copy_digest(path, algorithm='sha256'):
    """Digest the current regular working copy, holding on missing or unreadable bytes.

    One read under the regular-file rule (F6): the last path component is never
    followed as a symbolic link, and a directory, FIFO or device answers None
    without being read, since the caller holds the store's write lock.
    `algorithm` is `sha256`, or `git-sha1` or `git-sha256` for a Git blob id of the
    bytes (erratum 4 r2 R3). A tuple of those names returns their digests in
    order from the same read; an unknown name raises ValueError before reading.
    """
    algorithms = algorithm if isinstance(algorithm, tuple) else (algorithm,)
    if any(name != 'sha256' and name not in _GIT_BLOB_HASHES for name in algorithms):
        raise ValueError('unknown working-copy digest algorithm')
    try:
        parent = os.open(os.path.dirname(path) or '.', os.O_RDONLY | os.O_DIRECTORY)
        try:
            data = _read_regular_at(parent, os.path.basename(path))
        finally:
            os.close(parent)
    except OSError:
        return None
    def hashed(name):
        if name == 'sha256':
            return hashlib.sha256(data).hexdigest()
        return _GIT_BLOB_HASHES[name](b'blob %d\0' % len(data) + data).hexdigest()
    values = tuple(hashed(name) for name in algorithms)
    return values if isinstance(algorithm, tuple) else values[0]


def act_entry(conn, seat_id, effect, now_ms):
    """Isolate act's writes while keeping the caller's write transaction open."""
    if not conn.in_transaction:
        raise ValueError('act_entry needs an open transaction')
    from relay_engine import approvals, slips, strings, submit
    from relay_engine.seal_types import SealUnusable

    def binding():
        return conn.execute(
            'SELECT seat_id, bundle_id FROM branch_bindings WHERE repository_id = ? AND branch = ?',
            (effect.repository_id, effect.ref)).fetchone()

    opened = False
    project_id = None
    folder_fault = None
    try:
        conn.execute('SAVEPOINT authority_act')
        opened = True
        with submit.read_guard(conn):
            seat = slips._seat(conn, seat_id)
            if seat is not None:
                project_id = seat[1]
                try:
                    approvals._check_act(conn, project_id)
                except SealUnusable as fault:
                    folder_fault = fault
                except approvals.RecordsFault as fault:
                    conn.execute('RELEASE authority_act')
                    if fault.cause == 'authority.reservation-unresolved':
                        return slips._answer(
                            'reservation-unresolved', strings.render(
                                'error-authority-reservation-unresolved-cause', project=project_id),
                            'operator')
                    return slips._answer(
                        'store-reverted', strings.render(
                            'error-authority-store-reverted-cause', project=project_id), 'operator')
            before = binding() if effect.kind == 'commit' else None
            answer = slips.act(conn, seat_id, effect, now_ms, digest=working_copy_digest)
            after = (binding() if effect.kind == 'commit' and before is None
                     and answer.outcome == 'allow' else None)
        if after is not None and folder_fault is not None:
            # An approval record cannot be reserved in this turn. Undo the
            # speculative bind without entering the post-release record path.
            raise folder_fault
        if answer.outcome == 'held' and answer.code == 'authority.check-unavailable':
            conn.execute('ROLLBACK TO authority_act')
        conn.execute('RELEASE authority_act')
        opened = False
        if after is not None:
            try:
                approvals.record(conn, project_id, 'branch-bound', {
                    'repository_id': effect.repository_id, 'branch': effect.ref,
                    'seat_id': after[0], 'bundle_id': after[1], 'slip_id': answer.slip_id,
                })
            except Exception:
                turn = approvals._current_turn(conn)
                if turn is None:
                    turn = approvals._new_turn(conn, project_id,
                                               approvals._current_chain(conn, project_id))
                turn.unable = True
                raise
        return answer
    except Exception:
        pass
    # Erratum 4 r3 R5: the cleanup runs after the except clause, so an error here escapes
    # with nothing of the first fault attached, for the caller to roll back (F5).  A callee
    # that ended the caller's transaction took the savepoint with it (F4): nothing to undo.
    if opened and conn.in_transaction:
        conn.execute('ROLLBACK TO authority_act')
        conn.execute('RELEASE authority_act')
    return slips.Answer('held', 'authority.check-unavailable',
                        strings.render('authority-fault'), 'operator', None, None)
