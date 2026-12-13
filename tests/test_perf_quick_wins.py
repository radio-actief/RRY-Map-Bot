"""Every page and file of the site goes out compressed when the browser accepts it, and the stats
page's data is built once per database change instead of on every visit."""

import gzip
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import backend.api.app as app_module  # noqa: E402

GZ = {'Accept-Encoding': 'gzip, deflate, br'}
ROOT = os.path.join(os.path.dirname(__file__), '..')


@pytest.fixture
def client():
    app_module._gzip_cache.clear()
    app_module._stats_data_cache.clear()
    app_module._stats_data_building.clear()
    return app_module.app.test_client()


@pytest.mark.parametrize('path, source', [
    ('/src/map.js', 'src/map.js'),
    ('/lib/leaflet.js', 'lib/leaflet.js'),
    ('/src/shared/bemesh-shell.css', 'src/shared/bemesh-shell.css'),
    ('/stats', 'stats.html'),
    ('/', 'index.html'),
])
def test_pages_scripts_and_styles_are_gzipped_and_revalidate(client, path, source):
    raw = open(os.path.join(ROOT, source), 'rb').read()
    r = client.get(path, headers=GZ)
    assert r.status_code == 200
    assert r.headers['Content-Encoding'] == 'gzip'
    assert 'Accept-Encoding' in r.headers['Vary']
    body = gzip.decompress(r.data)
    if path in ('/src/map.js', '/lib/leaflet.js', '/src/shared/bemesh-shell.css'):
        assert body == raw
    assert len(r.data) < len(body) / 2
    again = client.get(path, headers={**GZ, 'If-None-Match': r.headers['ETag']})
    assert again.status_code == 304


def test_a_browser_without_gzip_still_gets_the_plain_file(client):
    raw = open(os.path.join(ROOT, 'src/map.js'), 'rb').read()
    r = client.get('/src/map.js')
    assert 'Content-Encoding' not in r.headers
    assert r.data == raw


def test_the_gzip_cache_is_bounded_by_size(client, monkeypatch):
    monkeypatch.setattr(app_module, 'GZIP_CACHE_MAX_BYTES', 60_000)
    for path in ('/src/map.js', '/lib/leaflet.js', '/lib/vue.runtime.esm-browser.prod.js', '/src/stats.js'):
        client.get(path, headers=GZ)
    assert sum(len(v) for v in app_module._gzip_cache.values()) <= 60_000


CHANGES = [{'public_key': f'{i:064x}', 'lat': 50.0, 'lon': 4.0, 'name': f'N{i}', 'change_date': '2026-11-01'}
           for i in range(400)]
HISTORY = [{'sync_date': '2026-11-01', 'nodes_added': i} for i in range(300)]


@pytest.fixture
def counted(monkeypatch):
    calls = {'changes': 0, 'history': 0}

    def changes(**kw):
        calls['changes'] += 1
        return CHANGES

    def history(**kw):
        calls['history'] += 1
        return HISTORY

    monkeypatch.setattr(app_module, 'get_node_changes_since', changes)
    monkeypatch.setattr(app_module, 'get_sync_history', history)
    stamp = {'v': (1, 0)}
    monkeypatch.setattr(app_module, '_db_stamp', lambda: stamp['v'])
    return calls, stamp


@pytest.mark.parametrize('path, key, data', [
    ('/api/v1/node-changes?limit=15000', 'changes', CHANGES),
    ('/api/v1/sync-history?limit=500', 'history', HISTORY),
])
def test_stats_data_is_built_once_per_database_change(client, counted, later, path, key, data):
    calls, stamp = counted
    first = client.get(path, headers=GZ)
    assert first.status_code == 200
    assert json.loads(gzip.decompress(first.data)) == data
    assert first.headers['Cache-Control'] == 'no-cache'
    client.get(path, headers=GZ)
    assert client.get(path, headers={**GZ, 'If-None-Match': first.headers['ETag']}).status_code == 304
    assert calls[key] == 1
    stamp['v'] = (2, 0)  # the sync wrote to the database
    client.get(path, headers=GZ)
    later.pop()()  # the new answer is built in the background
    assert calls[key] == 2
    client.get(path, headers=GZ)
    assert calls[key] == 2


@pytest.fixture
def later(monkeypatch):
    """Background rebuilds wait in a list until the test runs them."""
    jobs = []
    monkeypatch.setattr(app_module, '_in_background', jobs.append)
    return jobs


def _body(r):
    return json.loads(gzip.decompress(r.data) if r.headers.get('Content-Encoding') == 'gzip' else r.data)


def test_after_a_change_the_kept_answer_goes_out_while_the_new_one_is_built(client, counted, later, monkeypatch):
    calls, stamp = counted
    path = '/api/v1/node-changes?limit=15000'
    assert _body(client.get(path, headers=GZ)) == CHANGES
    newer = CHANGES[:5]
    monkeypatch.setattr(app_module, 'get_node_changes_since', lambda **kw: newer)
    stamp['v'] = (2, 0)
    assert _body(client.get(path, headers=GZ)) == CHANGES  # no wait for the build
    assert _body(client.get(path, headers=GZ)) == CHANGES
    assert len(later) == 1  # one build per answer, however many visits meanwhile
    later.pop()()
    assert _body(client.get(path, headers=GZ)) == newer
    assert later == []


def test_an_old_kept_answer_is_rebuilt_before_answering(client, counted, later, monkeypatch):
    calls, stamp = counted
    path = '/api/v1/node-changes?limit=15000'
    client.get(path, headers=GZ)
    key = next(iter(app_module._stats_data_cache))
    st, body, _ = app_module._stats_data_cache[key]
    app_module._stats_data_cache[key] = (st, body, -app_module._STATS_DATA_STALE_S)
    newer = CHANGES[:3]
    monkeypatch.setattr(app_module, 'get_node_changes_since', lambda **kw: newer)
    stamp['v'] = (2, 0)
    assert _body(client.get(path, headers=GZ)) == newer
    assert later == []


def test_a_failed_background_build_keeps_the_answer(client, counted, later, monkeypatch):
    calls, stamp = counted
    path = '/api/v1/node-changes?limit=15000'
    client.get(path, headers=GZ)

    def failing(**kw):
        raise RuntimeError('db locked')

    monkeypatch.setattr(app_module, 'get_node_changes_since', failing)
    stamp['v'] = (2, 0)
    assert _body(client.get(path, headers=GZ)) == CHANGES
    later.pop()()
    assert app_module._stats_data_building == set()
    assert _body(client.get(path, headers=GZ)) == CHANGES
    assert len(later) == 1  # the next visit tries again


def test_each_filter_keeps_its_own_answer(client, counted):
    calls, _ = counted
    client.get('/api/v1/node-changes?limit=15000', headers=GZ)
    client.get('/api/v1/node-changes?limit=15000&frequency_preset=EU/UK%20(Narrow)', headers=GZ)
    client.get('/api/v1/node-changes?limit=15000', headers=GZ)
    assert calls['changes'] == 2


def test_a_failed_build_is_not_kept(client, monkeypatch):
    monkeypatch.setattr(app_module, '_db_stamp', lambda: (1, 0))
    boom = {'n': 0}

    def failing(**kw):
        boom['n'] += 1
        raise RuntimeError('db locked')

    monkeypatch.setattr(app_module, 'get_node_changes_since', failing)
    assert client.get('/api/v1/node-changes').status_code == 500
    assert client.get('/api/v1/node-changes').status_code == 500
    assert boom['n'] == 2


def test_the_database_stamp_follows_writes(tmp_path, monkeypatch):
    db = tmp_path / 'x.db'
    db.write_bytes(b'a')
    monkeypatch.setattr(app_module, 'DATABASE_PATH', str(db))
    before = app_module._db_stamp()
    os.utime(db, ns=(1, before[0] + 10_000_000))
    assert app_module._db_stamp() != before
    wal = tmp_path / 'x.db-wal'
    wal.write_bytes(b'w')
    assert app_module._db_stamp()[1] != 0


@pytest.mark.parametrize('path, policy', [
    ('/lib/apexcharts-3.45.1.min.js', 'public, max-age=31536000, immutable'),
    ('/lib/qrcode-1.5.4.mjs', 'public, max-age=31536000, immutable'),
    ('/img/node_types/2.svg', 'public, max-age=86400'),
    ('/img/loader.svg', 'public, max-age=86400'),
])
def test_versioned_libraries_are_kept_for_good_and_pictures_for_a_day(client, path, policy):
    r = client.get(path, headers=GZ)
    assert r.status_code == 200
    assert r.headers['Cache-Control'] == policy


@pytest.mark.parametrize('path', ['/lib/leaflet.js', '/lib/maplibre-gl.mjs', '/lib/vue.runtime.esm-browser.prod.js'])
def test_a_library_without_its_version_in_the_name_still_revalidates(client, path):
    r = client.get(path, headers=GZ)
    assert r.status_code == 200
    assert 'immutable' not in r.headers.get('Cache-Control', '')


def test_a_missing_versioned_name_is_not_kept(client):
    r = client.get('/lib/apexcharts-9.9.9.min.js')
    assert r.status_code == 404
    assert 'immutable' not in r.headers.get('Cache-Control', '')


def test_the_pages_load_the_libraries_under_their_versioned_names():
    for name in os.listdir(os.path.join(ROOT, 'lib')):
        if name.endswith(('.js', '.mjs')) and app_module._VERSIONED_LIB.match('/lib/' + name):
            used = any(('/lib/' + name) in open(os.path.join(ROOT, 'src', f)).read() for f in ('map.js', 'stats.js'))
            assert used, name
    assert not os.path.exists(os.path.join(ROOT, 'lib', 'Helpers.ts'))
