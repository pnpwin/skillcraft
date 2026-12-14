"""Preview or recover selected missing pairs from a local Codex Desktop rollout."""
import os
from pathlib import Path

from scripts import learning, learning_desktop as desktop


def recover(project, transcript, session, turns, *, save=False):
    """Use the hook's scope and source checks, including the enrollment cutoff."""
    root = Path(project).resolve(strict=True)
    profile = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex').expanduser().resolve()
    selected = set(turns)
    if (not desktop.UUID.fullmatch(session) or not 1 <= len(selected) <= 128
            or len(selected) != len(turns) or not all(desktop.UUID.fullmatch(t) for t in selected)):
        raise ValueError('Specify one session and 1–128 distinct turn IDs')
    if os.environ.get(learning.INTERNAL) == '1':
        raise ValueError('Recovery requires an owner invocation')
    config = desktop._policy(str(root), profile)
    if not config:
        raise ValueError('This project has no approved Desktop recovery policy')
    stamp = desktop._approval_stamp(config)
    matched = {}
    progress = {}
    targets = {}
    with desktop._native_rollout({'transcript_path': str(transcript)}, session, str(root), profile,
                                 allow_archive=True) as (stream, size, _):
        offset, latest = stream.tell(), None
        while offset < size:
            previous = offset
            offset, latest, pairs, _, more = desktop._scan(
                stream, size, offset, latest, stamp, session, str(root), None, progress=progress,
                targets=targets)
            for identity, prompt, answer, attached in pairs:
                if identity in selected:
                    if identity in matched:
                        raise ValueError('Ambiguous turn in the selected transcript')
                    matched[identity] = (prompt, answer, attached)
            if not more:
                break
            if offset <= previous:
                raise ValueError('Incomplete transcript scan')
    result = {'requested': len(turns), 'eligible': len(matched), 'missing': len(selected - matched.keys()),
              'attachments': sum(x[2] for x in matched.values()), 'recovered': 0, 'preview': not save}
    if not save:
        return result
    if len(matched) != len(selected):
        raise ValueError('Not all selected turns are eligible. Preview the completed turns separately.')
    with learning.connection(config) as db:
        db.execute('BEGIN IMMEDIATE')
        current = desktop._policy(str(root), profile)
        if (not current or current['fingerprint'] != config['fingerprint']
                or desktop._approval_stamp(current) != stamp):
            raise ValueError('Desktop recovery approval changed')
        for identity, (prompt, answer, attached) in matched.items():
            if desktop._insert_pair(db, config, session, identity, prompt, answer, allow_partial=True,
                                    prior=targets.get(identity)):
                result['recovered'] += 1
        desktop._record_order(db, session, {k: v for k, v in targets.items() if k in selected or v in selected})
    return result
