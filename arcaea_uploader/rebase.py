"""Reapply an unbuilt review onto current resources, without editing either input."""

from base64 import b64decode, b64encode
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import shutil
from tempfile import mkdtemp

from .planner import PlanError, digest, read_json
from .private_files import copy_writable
from .publishing import (_binding, _check_hashes, _database, _download_baseline,
                         _target, _validate_review, load_preparation, tree_hashes)
from .workspaces import (ensure_plain_tree, initialize_workspace, remove_plain_tree, snapshot_workspace_settings,
                         timestamp, workspace_lock, workspace_settings, write_json)

DOCUMENTS = ('songs/songlist', 'songs/packlist', 'songs/unlocks')
ABSENT = object()


def capture_documents(assets, hashes):
    """Keep byte-exact small ancestors; binary ancestors only need their hashes."""
    result = {}
    for name in DOCUMENTS:
        if name in hashes:
            content = (Path(assets) / name).read_bytes()
            if sha256(content).hexdigest() != hashes[name]:
                raise PlanError(f'保存基线时文件发生变化：{name}')
            result[name] = b64encode(content).decode('ascii')
    return result


def _state(value):
    return {'present': value is not ABSENT, 'value': None if value is ABSENT else deepcopy(value)}


def _value(state):
    return state['value'] if state['present'] else ABSENT


def _equal(a, b):
    return a is b if a is ABSENT or b is ABSENT else a == b


def _merge(base, active, work, file, path, conflicts, choices):
    if _equal(work, base):
        return deepcopy(active) if active is not ABSENT else ABSENT
    if _equal(active, base) or _equal(active, work):
        return deepcopy(work) if work is not ABSENT else ABSENT
    if all(isinstance(v, dict) for v in (base, active, work)):
        result = {}
        for key in dict.fromkeys([*active, *work, *base]):
            value = _merge(base.get(key, ABSENT), active.get(key, ABSENT), work.get(key, ABSENT),
                           file, [*path, key], conflicts, choices)
            if value is not ABSENT:
                result[key] = value
        return result
    last = path[-1] if path and isinstance(path[-1], str) else ''
    key = {'songs': 'id', 'packs': 'id', 'difficulties': 'ratingClass'}.get(last)
    if key and all(isinstance(v, list) for v in (base, active, work)):
        maps = []
        for rows in (base, active, work):
            if any(not isinstance(row, dict) or key not in row or type(row[key]) not in (str, int) for row in rows):
                break
            mapping = {row[key]: row for row in rows}
            if len(mapping) != len(rows):
                raise PlanError(f'{file} 的 {key} 重复，无法合并。')
            maps.append(mapping)
        if len(maps) == 3:
            b, a, w = maps
            result = []
            for identity in dict.fromkeys([*a, *w, *b]):
                value = _merge(b.get(identity, ABSENT), a.get(identity, ABSENT), w.get(identity, ABSENT),
                               file, [*path, {key: identity}], conflicts, choices)
                if value is not ABSENT:
                    result.append(value)
            return result
    identity = sha256(json.dumps([file, path], ensure_ascii=True, sort_keys=True).encode()).hexdigest()
    choice = choices.get(identity)
    conflicts.append({'id': identity, 'file': file, 'path': path,
                      'base': _state(base), 'active': _state(active), 'workspace': _state(work),
                      'choice': choice, 'resolved': choice is not None})
    if choice:
        if choice['side'] == 'custom':
            return deepcopy(choice['value'])
        selected = active if choice['side'] == 'active' else work
        return deepcopy(selected) if selected is not ABSENT else ABSENT
    return deepcopy(active) if active is not ABSENT else ABSENT


def merge_document(base, active, work, choices=None, *, file='songs/songlist'):
    conflicts = []
    result = _merge(base, active, work, file, [], conflicts, choices or {})
    return result, conflicts


def _ancestor(batch, record, relative, active, database):
    expected = record['baseline'].get(relative)
    if expected is None:
        return ABSENT
    encoded = record.get('baseline_documents', {}).get(relative)
    if encoded:
        content = b64decode(encoded, validate=True)
        if sha256(content).hexdigest() != expected:
            raise PlanError(f'工作区基线副本校验失败：{relative}')
        return json.loads(content.decode('utf-8-sig'))
    for path in (active / relative, batch / 'prepared/active' / relative):
        if path.is_file() and digest(path) == expected:
            return read_json(path)
    # Older workspaces only saved hashes. Read just the matching byte range;
    # a bundle's version or filename alone is never accepted as evidence.
    folder = database / 'bundle'
    if folder.is_dir():
        for metadata in sorted(folder.glob('*.json'), reverse=True):
            try:
                entries = read_json(metadata).get('added', [])
                for entry in entries:
                    if entry.get('path') != relative:
                        continue
                    if b64decode(entry['sha256HashBase64Encoded'], validate=True).hex() != expected:
                        continue
                    offset, length = entry['byteOffset'], entry['length']
                    if type(offset) is not int or type(length) is not int or offset < 0 or not 0 < length <= 32 * 1024 * 1024:
                        continue
                    with metadata.with_suffix('.cb').open('rb') as stream:
                        stream.seek(offset)
                        content = stream.read(length)
                    if sha256(content).hexdigest() == expected:
                        return json.loads(content.decode('utf-8-sig'))
            except (OSError, ValueError, KeyError, TypeError):
                continue
    return None  # Unknown ancestor: require an explicit whole-document decision.


def _eligible(record):
    if (record.get('state') != 'review' or record.get('build') or record.get('pending_append')
            or record.get('rebased_to')):
        raise PlanError('仅未打包、无待处理追加的 01 审核工作区可以更新基线；已迁移的旧工作区仅供参照。')


def _task_fingerprint(batch):
    path = batch / 'server-task.json'
    if not path.is_file():
        return None
    task = read_json(path)
    # Opening the manager saves the current editor and advances its revision,
    # even when no content changed. That must not discard saved resolutions.
    for key in ('revision', 'updated_at'):
        task.pop(key, None)
    return sha256(json.dumps(task, ensure_ascii=True, sort_keys=True).encode()).hexdigest()


def _refresh(session):
    conflicts = []
    for item in session['files']:
        file = item['area'] + ':' + item['path']
        if item['kind'] == 'document':
            document = session['documents'][item['path']]
            if document['base'] is None:
                # Deliberately treat an unavailable ancestor as opaque.
                base = '（原始基线不可用，请选择整个文档或手动合并）'
                active, work = _value(document['active']), _value(document['workspace'])
                result = _merge(base, active, work, file, [], conflicts, session['choices'])
                # Do not recursively merge dictionaries against invented content.
                if not any(c['file'] == file for c in conflicts):
                    raise PlanError('缺少原始基线，不能自动合并此文档。')
            else:
                result = _merge(_value(document['base']), _value(document['active']),
                                _value(document['workspace']), file, [], conflicts, session['choices'])
            document['result'] = _state(result)
        elif item['kind'] == 'conflict':
            _merge(*(v if v is not None else ABSENT for v in (item['base'], item['active'], item['workspace'])),
                   file, [], conflicts, session['choices'])
    session['conflicts'] = conflicts
    session['unresolved'] = sum(not c['resolved'] for c in conflicts)
    return session


def analyze_rebase(root, batch, current, origin, *, on_host_key=None, on_diagnostic=None, transport_factory=None, _database_root=None):
    """Save a resumable review, not a new publication and never an upload."""
    batch = Path(batch).resolve()
    from .deployment import mode, baseline_database
    settings = workspace_settings(root, batch, current, origin)
    if mode(settings) == 'remote' and _database_root is None:
        ids = load_preparation(root, batch)['ids']
        with baseline_database(settings, ids, on_host_key=on_host_key, on_diagnostic=on_diagnostic,
                               transport_factory=transport_factory) as database:
            return analyze_rebase(root, batch, current, origin, _database_root=database)
    with workspace_lock(root, batch):
        record = load_preparation(root, batch)
        _eligible(record)
        _check_hashes(batch / 'songs', record['normalized_sha256'])
        settings = workspace_settings(root, batch, current, origin)
        assets, database = Path(settings['local']['assets_root']), _database_root or _database(settings)
        active = tree_hashes(assets)
        work = tree_hashes(batch / 'prepared/active')
        downloads = _download_baseline(database, record['ids'])
        work_downloads = tree_hashes(batch / 'prepared/database')
        source = {'record': digest(batch / 'publish.json'), 'plan': digest(batch / 'plan.json'),
                  'assets': work, 'database': work_downloads, 'songs': tree_hashes(batch / 'songs'),
                  'task': _task_fingerprint(batch)}
        session = {'owner': 'Arcaea-Uploader/rebase', 'schema_version': 1, 'batch': str(batch),
                   'created_at': timestamp(), 'assets_root': str(assets), 'source': source,
                   'baseline': active, 'database_baseline': downloads, 'choices': {},
                   'files': [], 'documents': {}}
        for area, before, new, reviewed in (('assets', record['baseline'], active, work),
                                            ('database', record['database_baseline'], downloads, work_downloads)):
            for name in sorted(before.keys() | new.keys() | reviewed.keys()):
                b, n, w = before.get(name), new.get(name), reviewed.get(name)
                if b == n == w:
                    continue
                item = {'area': area, 'path': name, 'base': b, 'active': n, 'workspace': w}
                if area == 'assets' and name == 'metadata.oldjson':
                    item['kind'] = 'active'
                elif w == n:
                    item['kind'] = 'same'
                elif w == b:
                    item['kind'] = 'active'
                elif n == b:
                    item['kind'] = 'workspace'
                elif area == 'assets' and name in DOCUMENTS:
                    ancestor = _ancestor(batch, record, name, assets, database)
                    session['documents'][name] = {'base': None if ancestor is None else _state(ancestor),
                        'active': _state(read_json(assets / name) if n is not None else ABSENT),
                        'workspace': _state(read_json(batch / 'prepared/active' / name) if w is not None else ABSENT)}
                    item['kind'] = 'document'
                else:
                    item['kind'] = 'conflict'
                session['files'].append(item)
        path = batch / 'rebase.json'
        if path.is_file():
            previous = read_json(path)
            if (previous.get('owner') == session['owner'] and previous.get('source') == source
                    and previous.get('baseline') == active and previous.get('database_baseline') == downloads):
                session['choices'] = previous.get('choices', {})
        _refresh(session)
        if mode(settings) == 'remote':
            cache = batch / 'rebase-remote/database'
            ensure_plain_tree(batch)
            for item in session['files']:
                if item['area'] == 'database' and item['active'] is not None:
                    destination = _target(cache, item['path'])
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    copy_writable(_target(database, item['path']), destination)
            session['remote_database_root'] = str(cache)
        _check_hashes(assets, active)
        _check_hashes(batch / 'prepared/active', work)
        write_json(path, session)
        return session


def save_choice(root, batch, identity, side, value=None):
    if side not in {'active', 'workspace', 'custom'}:
        raise PlanError('无效的合并选择。')
    with workspace_lock(root, batch):
        session = read_json(Path(batch) / 'rebase.json')
        conflict = next((c for c in session['conflicts'] if c['id'] == identity), None)
        if conflict is None:
            raise PlanError('冲突不存在，请重新分析。')
        if side == 'custom' and conflict['file'].split(':', 1)[1] not in session['documents']:
            raise PlanError('二进制资源请选择一个文件版本。')
        session['choices'][identity] = {'side': side, **({'value': value} if side == 'custom' else {})}
        _refresh(session)
        write_json(Path(batch) / 'rebase.json', session)
        return session


def _relocate(value, old, new):
    if isinstance(value, dict):
        return {k: _relocate(v, old, new) for k, v in value.items()}
    if isinstance(value, list):
        return [_relocate(v, old, new) for v in value]
    if isinstance(value, str):
        for separator in ('/', '\\'):
            prefix = str(old) + separator
            if value.startswith(prefix):
                return str(new) + value[len(str(old)):]
        if value == str(old):
            return str(new)
    return value


def _verify(session, batch, record, assets, database):
    source = session['source']
    if (digest(batch / 'publish.json') != source['record'] or digest(batch / 'plan.json') != source['plan']
            or _task_fingerprint(batch) != source['task']):
        raise PlanError('工作区记录或 03 草稿已改变，请重新分析基线。')
    for path, expected in ((assets, session['baseline']), (batch / 'prepared/active', source['assets']),
                            (batch / 'prepared/database', source['database']), (batch / 'songs', source['songs'])):
        _check_hashes(path, expected)
    if _download_baseline(database, record['ids']) != session['database_baseline']:
        raise PlanError('本地下载资源在分析后发生变化，请重新分析。')


def finish_rebase(root, batch, current, origin, *, on_host_key=None, on_diagnostic=None, transport_factory=None, _database_root=None):
    batch, root = Path(batch).resolve(), Path(root).resolve()
    from .deployment import mode, baseline_database
    settings = workspace_settings(root, batch, current, origin)
    if mode(settings) == 'remote' and _database_root is None:
        ids = load_preparation(root, batch)['ids']
        with baseline_database(settings, ids, on_host_key=on_host_key, on_diagnostic=on_diagnostic,
                               transport_factory=transport_factory) as database:
            return finish_rebase(root, batch, current, origin, _database_root=database)
    with workspace_lock(root, batch):
        record = load_preparation(root, batch)
        _eligible(record)
        session = _refresh(read_json(batch / 'rebase.json'))
        if session.get('owner') != 'Arcaea-Uploader/rebase' or session.get('batch') != str(batch):
            raise PlanError('无效的基线迁移记录。')
        if session['unresolved']:
            raise PlanError(f"还有 {session['unresolved']} 个冲突待解决。")
        settings = workspace_settings(root, batch, current, origin)
        assets, database = Path(settings['local']['assets_root']), _database_root or _database(settings)
        if str(assets) != session['assets_root']:
            raise PlanError('active 路径已变化，请重新分析。')
        _verify(session, batch, record, assets, database)
        new = Path(mkdtemp(prefix='preprocessed-', dir=root))
        try:
            initialize_workspace(new, settings['local']['input_root'], settings['import']['version'])
            marker = read_json(new / 'workspace.json')
            marker['rebase_pending'] = str(batch)
            write_json(new / 'workspace.json', marker)
            report = _relocate(read_json(batch / 'report.json'), batch, new)
            write_json(new / 'report.json', report)
            shutil.copytree(batch / 'songs', new / 'songs', copy_function=copy_writable)
            stage = new / 'prepared/active'
            shutil.copytree(assets, stage, copy_function=copy_writable)
            downloads = new / 'prepared/database'
            downloads.mkdir()
            for name in session['database_baseline']:
                destination = _target(downloads, name)
                destination.parent.mkdir(parents=True, exist_ok=True)
                copy_writable(_target(database, name), destination)
            updated = _relocate(deepcopy(record), batch, new)
            updated.update(batch_id=new.name, created_at=timestamp(), state='review',
                binding=_binding(settings), baseline=session['baseline'],
                baseline_documents=capture_documents(assets, session['baseline']),
                database_baseline=session['database_baseline'])
            for item in session['files']:
                area, name, kind = item['area'], item['path'], item['kind']
                destination = _target(stage if area == 'assets' else downloads, name)
                if kind == 'document':
                    result = session['documents'][name]['result']
                    if not result['present']:
                        destination.unlink(missing_ok=True)
                    else:
                        write_json(destination, result['value'])
                    continue
                side = kind
                if kind == 'conflict':
                    conflict = next(c for c in session['conflicts'] if c['file'] == area + ':' + name)
                    side = conflict['choice']['side']
                if side != 'workspace':
                    continue
                if item['workspace'] is None:
                    destination.unlink(missing_ok=True)
                else:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    copy_writable(_target(batch / ('prepared/active' if area == 'assets' else 'prepared/database'), name), destination)
            from .import_rules import actual_chart_classes, enforce_remote_layout
            from .metadata import order_song_fields
            from .review_merge import _changes
            from .diagnostics import emit, summarize
            document = read_json(stage / 'songs/songlist')
            current_rows = {row['id']: row for row in read_json(assets / 'songs/songlist')['songs']}
            old_draft = {row['id']: row for row in read_json(batch / 'plan.json')['merged_songlist']['songs']}
            old_review = {row['id']: row for row in read_json(batch / 'prepared/active/songs/songlist')['songs']}
            # Newly imported IDs may now collide with idx values added to active.
            occupied = {row['idx'] for row in current_rows.values()}
            next_index = max(occupied, default=-1) + 1
            for row in document['songs']:
                if row['id'] not in current_rows and row['idx'] in occupied:
                    row['idx'] = next_index
                    next_index += 1
                occupied.add(row['idx'])
                next_index = max(next_index, row['idx'] + 1)
            enforce_remote_layout(document, stage, lambda *_: None)
            for row in document['songs']:
                order_song_fields(row)
            write_json(stage / 'songs/songlist', document)
            updated['actual'] = {sid: sorted(actual_chart_classes(downloads / 'songs' / sid)) for sid in record['ids']}
            updated['review_protected_paths'] = {}
            for row in document['songs']:
                sid = row['id']
                if (sid in record['ids'] or sid in record.get('review_protected_paths', {})
                        or old_draft.get(sid) != old_review.get(sid)
                        or current_rows.get(sid) != row):
                    paths = [tuple(p) for p in record.get('review_protected_paths', {}).get(sid, [])]
                    paths += list(_changes(old_draft.get(sid, {}), old_review.get(sid, {})))
                    paths += list(_changes(current_rows.get(sid, {}), row))
                    updated['review_protected_paths'][sid] = list({json.dumps(p, ensure_ascii=True): list(p) for p in paths}.values())
            updated['manual_asset_paths'] = sorted(set(record.get('manual_asset_paths', [])) | {
                item['path'] for item in session['files'] if item['area'] == 'assets' and item['kind'] != 'active'})
            updated.update(prepared_assets=tree_hashes(stage), prepared_database=tree_hashes(downloads),
                           normalized_sha256=tree_hashes(new / 'songs'), rebase_from=str(batch))
            plan = _relocate(read_json(batch / 'plan.json'), batch, new)
            plan.update(merged_songlist=document, actual=updated['actual'],
                        songs=[{'id': sid, 'idx': next(r['idx'] for r in document['songs'] if r['id'] == sid),
                                'kind': 'incremental' if sid in current_rows else 'new'} for sid in record['ids']])
            emit(plan['diagnostics'], 'info', 'workspace.rebased', f'已从 {batch.name} 迁移到当前 active；原工作区保留供参照。')
            summarize(plan)
            write_json(new / 'plan.json', plan)
            write_json(new / 'publish.json', updated)
            _validate_review(new, updated, document, lambda *_: None)
            for name in DOCUMENTS:
                read_json(stage / name)
            snapshot_workspace_settings(new, settings)
            from .server_tasks import make_task, read_reviewed, save_task
            previous = read_json(batch / 'server-task.json') if (batch / 'server-task.json').is_file() else None
            if previous:
                previous = deepcopy(previous)
                previous['id'] = new.name
                for key in ('progress', 'managed_purchases'):
                    previous[key] = {}
                for key in ('archive', 'followup', 'completion_signature'):
                    previous.pop(key, None)
                previous.update(state='draft', source=None, publication=None, purchase_skip_confirmation=None)
            task = make_task(new.name, document, updated['actual'], previous)
            task = read_reviewed(task, stage / 'songs/songlist')
            save_task(new / 'server-task.json', task, workspace_locked=True)
            _verify(session, batch, record, assets, database)
            write_json(new / 'rebase-origin.json', {'source': str(batch), 'created_at': timestamp(),
                                                   'choices': session['choices']})
            marker = read_json(new / 'workspace.json')
            marker.pop('rebase_pending', None)
            write_json(new / 'workspace.json', marker)
        except BaseException:
            # Only this freshly created, verified child is discarded on failure.
            if new.resolve().parent == root and new.name.startswith('preprocessed-'):
                remove_plain_tree(new)
            raise
        record['rebased_to'] = str(new)
        write_json(batch / 'publish.json', record)
        session['completed_batch'] = str(new)
        write_json(batch / 'rebase.json', session)
        return str(new)
