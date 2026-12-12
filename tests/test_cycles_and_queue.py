import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

import twitter_digest as tw
import youtube_monitor as yt
from ingestion_queue import PendingInputs


def test_queue_survives_restart_and_dry_run(tmp_path):
    path = tmp_path/'summary.json'
    q = PendingInputs(path, 'id')
    q.add([{'id': 'old', 'text': 'payload'}])
    other = PendingInputs(path, 'id', dry_run=True)
    other.acknowledge(['old'])
    assert PendingInputs(path, 'id').rows['old']['text'] == 'payload'
    q.acknowledge(['old'])
    assert PendingInputs(path, 'id').rows == {}


def test_pagination_continues_past_seen_pinned_post(monkeypatch):
    feed = next(iter(tw.FEEDS.values()))
    pages = iter([{'tweets': [{'id': '1'}, {'id': '3'}], 'has_more': True, 'next_cursor': 'next'},
                  {'tweets': [{'id': '2'}], 'has_more': False}])
    monkeypatch.setattr(tw, '_getxapi_get_retry', lambda _: next(pages))
    raw, calls = tw.fetch_posts(feed, {'1'})
    assert calls == 2 and {x['id'] for x in raw} == {'1', '2', '3'}


def _capped_feed(monkeypatch, ids, seen):
    feed = tw.Feed(**{**tw.FEEDS['ki_young_ju'].__dict__, 'max_fetch': len(ids)})
    monkeypatch.setattr(tw, '_getxapi_get_retry',
                        lambda _: {'tweets': [{'id': i} for i in ids], 'has_more': True, 'next_cursor': 'n'})
    tw.fetch_posts(feed, seen)


def test_cap_warning_only_when_window_misses_newest_known_post(monkeypatch, capsys):
    _capped_feed(monkeypatch, ['300', '200', '100'], {'150'})       # reached back past 150: normal
    assert 'fetch cap' not in capsys.readouterr().err
    _capped_feed(monkeypatch, ['300', '200', '100'], set())         # first seed: nothing to overlap
    assert 'fetch cap' not in capsys.readouterr().err
    _capped_feed(monkeypatch, ['300', '200', '160'], {'150'})       # window ends above newest known: gap
    assert 'fetch cap' in capsys.readouterr().err


def test_poll_reads_exactly_one_page(monkeypatch):
    feed = next(iter(tw.FEEDS.values()))
    calls = []
    def page(_):
        calls.append(1)
        return {'tweets': [{'id': str(len(calls))}], 'has_more': True, 'next_cursor': f'c{len(calls)}'}
    monkeypatch.setattr(tw, '_getxapi_get_retry', page)
    raw, n = tw.fetch_posts(feed, set(), max_pages=1)
    assert n == 1 and len(calls) == 1 and len(raw) == 1


def _snowflake(age_h):
    import time
    return str(((int(time.time() * 1000) - int(age_h * 3_600_000)) - tw._TWITTER_EPOCH_MS) << 22)


def test_poll_run_skips_stale_posts_and_current_view(tmp_path, monkeypatch):
    feed = replace(next(f for f in tw.FEEDS.values() if not f.is_search),
                   summaries_file=str(tmp_path/'x.json'))
    args = SimpleNamespace(force=None, limit=None, dry_run=False, no_vision=True, poll=True)
    fresh = {'id': _snowflake(2), 'text': 'new', 'created_at': '2026-12-06'}
    stale = {'id': _snowflake(30), 'text': 'old', 'created_at': '2026-12-05'}
    seen_kw = []
    def fetch(feed_, seen, **kw):
        seen_kw.append(kw)
        return [fresh, stale], 1
    monkeypatch.setattr(tw, 'fetch_posts', fetch)
    monkeypatch.setattr(tw, 'select_candidates', lambda raw, seen, *a: [r for r in raw if r['id'] not in seen])
    done = []
    def process(todo, *a, **kw):
        done.append([t['id'] for t in todo])
        return ([dict(tweet_id=t['id'], created_at=t['created_at']) for t in todo], 0, 0)
    monkeypatch.setattr(tw, 'process', process)
    def no_view(*a):
        raise AssertionError('poll must not synthesize a current view')
    monkeypatch.setattr(tw, 'refresh_current_view', no_view)
    tw.run_feed(feed, None, args)
    assert seen_kw == [{'max_pages': 1}] and done == [[fresh['id']]]
    assert [r['tweet_id'] for r in json.loads((tmp_path/'x.json').read_text())] == [fresh['id']]


def test_youtube_failed_video_retried_after_leaving_rss(tmp_path, monkeypatch):
    channel = replace(next(iter(yt.CHANNELS.values())), summaries_file=str(tmp_path/'yt.json'))
    args = SimpleNamespace(force=None, limit=None, dry_run=False)
    v = dict(video_id='old', title='Video', published='2026-09-01', url='https://www.youtube.com/watch?v=old')
    feeds = iter([[v], []])
    monkeypatch.setattr(yt, 'fetch_feed', lambda _: next(feeds))
    calls = []
    def process(todo, *_):
        calls.append(todo)
        return ([], 0, 0) if len(calls) == 1 else ([v], 0, 0)
    monkeypatch.setattr(yt, 'process', process)
    monkeypatch.setattr(yt, 'refresh_current_view', lambda *a: None)
    yt.run_channel(channel, None, args)
    yt.run_channel(channel, None, args)
    assert calls == [[v], [v]]
    assert json.loads((tmp_path/'yt.json').read_text()) == [v]
    assert PendingInputs(channel.summaries_file, 'video_id').rows == {}


def test_x_failed_post_retried_after_leaving_window(tmp_path, monkeypatch):
    feed = replace(next(iter(tw.FEEDS.values())),
                   summaries_file=str(tmp_path/'x.json'))
    args = SimpleNamespace(force=None, limit=None, dry_run=False, no_vision=True)
    raw = {'id': 'old', 'text': 'Market update', 'created_at': '2026-09-01'}
    batches = iter([([raw], 1), ([], 1)])
    monkeypatch.setattr(tw, 'fetch_posts', lambda *a: next(batches))
    monkeypatch.setattr(tw, 'select_candidates', lambda raw, seen, *a: [r for r in raw if r['id'] not in seen])
    calls = []
    def process(todo, *a, **kw):
        calls.append(todo)
        return ([], 0, 0) if len(calls) == 1 else ([dict(tweet_id='old', created_at='2026-09-01')], 0, 0)
    monkeypatch.setattr(tw, 'process', process)
    monkeypatch.setattr(tw, 'refresh_current_view', lambda *a: None)
    tw.run_feed(feed, None, args)
    tw.run_feed(feed, None, args)
    assert calls == [[raw], [raw]]
    assert PendingInputs(feed.summaries_file, 'id').rows == {}


def test_rss_outage_still_processes_pending_and_reports_failure(tmp_path, monkeypatch):
    channel = replace(next(iter(yt.CHANNELS.values())), summaries_file=str(tmp_path/'yt.json'))
    args = SimpleNamespace(force=None, limit=None, dry_run=False)
    row = dict(video_id='old', title='Saved video', published='2026-09-01', url='https://www.youtube.com/watch?v=old')
    PendingInputs(channel.summaries_file, 'video_id').add([row])
    def fail(*a):
        raise OSError('RSS offline')
    monkeypatch.setattr(yt, 'fetch_feed', fail)
    monkeypatch.setattr(yt, 'process', lambda todo, *a: (todo, 0, 0))
    monkeypatch.setattr(yt, 'refresh_current_view', lambda *a: None)
    with pytest.raises(RuntimeError, match='Discovery failed'):
        yt.run_channel(channel, None, args)
    assert json.loads((tmp_path/'yt.json').read_text()) == [row]
    assert PendingInputs(channel.summaries_file, 'video_id').rows == {}


def test_current_view_input_carries_levels_and_text():
    line = tw._current_view_entry_text({
        'created_at': '2026-09-18T10:00:00+00:00', 'overall_sentiment': 'bullish',
        'market_view': 'x', 'key_levels': ['ETF cost basis $85k'],
        'text': 'the corporate treasury cost basis around $80k and ' + 'y' * 400})
    assert '[levels: ETF cost basis $85k]' in line and 'cost basis around $80k' in line
    assert len(line) < 500                       # post text is trimmed
    video = yt._current_view_entry_text({'published': '2026-09-15', 'btc_outlook': 'o',
                                         'key_price_levels': ['BTC ~$70,000 célzóna']})
    assert video.endswith('[levels: BTC ~$70,000 célzóna]')
    assert 'btc_levels' in tw.CURRENT_VIEW_SCHEMA['required']
    assert 'btc_levels' in yt.CURRENT_VIEW_SCHEMA['required']
