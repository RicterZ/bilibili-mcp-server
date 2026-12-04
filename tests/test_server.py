import asyncio
import base64
import json
import os
import socket
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from bilibili_mcp.account import Account
from bilibili_mcp.api import Bilibili, validate_bvid
from bilibili_mcp.jobs import Jobs
from bilibili_mcp.server import create_app


async def test_http(monkeypatch, tmp_path):
    monkeypatch.setenv('BILI_MCP_TOKEN', 'x' * 48)
    monkeypatch.setenv('BILI_DATA_DIR', str(tmp_path))
    async def info(self, bvid):
        validate_bvid(bvid)
        return {'bvid': bvid, 'title': 'mock', 'rights': {'download': 0},
                'pages': [{'page': 1, 'cid': 1, 'part': '第一集', 'duration': 5, 'dimension': {}}]}
    monkeypatch.setattr(Bilibili, 'info', info)
    async def hot_videos(**kwargs):
        return {'list': [{'bvid': 'BV1234567890', 'title': '热门视频', 'rights': {},
                          'owner': {'mid': 123, 'name': 'UP主', 'face': 'avatar'},
                          'stat': {'view': 0, 'like': 12, 'vv': 0}}]}
    monkeypatch.setattr('bilibili_mcp.api.hot.get_hot_videos', hot_videos)
    async def subtitles(self, bvid, part):
        if part == 3:
            raise RuntimeError('upstream unavailable')
        result = {'source': 'subtitle_untrusted', 'segments': []} if part == 2 else None
        return {'duration': 5}, {'cid': part, 'duration': 1801 if part == 4 else 5}, result
    submissions = []
    def submit(self, bvid, cid, part):
        submissions.append((bvid, cid, part))
        return {'job_id': 'mock-job', 'status': 'queued'}
    monkeypatch.setattr(Bilibili, 'subtitles', subtitles)
    monkeypatch.setattr(Jobs, 'submit', submit)
    async def frame(api, bvid, seconds, part):
        assert (bvid, seconds, part) == ('BV1234567890', 12.5, 2)
        return b'jpeg-test'
    monkeypatch.setattr('bilibili_mcp.server.video_frame', frame)
    class QR:
        def __init__(self): pass
        async def generate_qrcode(self): pass
        def get_qrcode_picture(self):
            return SimpleNamespace(content=b'png-test')
    monkeypatch.setattr('bilibili_mcp.account.QrCodeLogin', QR)
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(), log_level='critical'))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        for _ in range(200):
            if server.started: break
            await asyncio.sleep(.01)
        url = f'http://127.0.0.1:{port}'
        async with httpx.AsyncClient() as client:
            assert (await client.get(url + '/health')).status_code == 200
            for method in ('GET', 'POST', 'DELETE'):
                assert (await client.request(method, url + '/mcp')).status_code == 401
            response = await client.post(url + '/mcp', headers={'Authorization': 'Bearer ' + 'x'*48, 'Host': 'external.example', 'Content-Type': 'application/json'})
            assert response.status_code != 421
        async with streamable_http_client(url + '/mcp', http_client=httpx.AsyncClient(headers={'Authorization': 'Bearer ' + 'x'*48})) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                names = {t.name for t in (await session.list_tools()).tools}
                assert names == {
                    'post_comment', 'reply_comment', 'login_start', 'login_poll', 'login_status', 'bili_whoami',
                    'logout', 'search_videos', 'video_info', 'get_comments', 'read_video',
                    'transcription_status', 'hot_videos', 'weekly_hot', 'video_ranking',
                    'user_info', 'user_videos', 'favorite_folders', 'favorite_content', 'add_to_favorites',
                    'screenshot_video',
                }
                frame_result = await session.call_tool('screenshot_video', {
                    'bvid': 'BV1234567890', 'seconds': 12.5, 'part': 2})
                assert not frame_result.isError
                assert any(x.type == 'image' and x.mimeType == 'image/jpeg'
                           and base64.b64decode(x.data) == b'jpeg-test' for x in frame_result.content)
                result = await session.call_tool('video_info', {'bvid': 'BV1234567890'})
                assert not result.isError
                assert json.loads(result.content[0].text)['video'] == {
                    'bvid': 'BV1234567890', 'title': 'mock',
                    'pages': [{'page': 1, 'part': '第一集', 'duration': 5}],
                }
                result = await session.call_tool('hot_videos', {})
                expected = {'source': 'bilibili_untrusted', 'videos': [{
                    'bvid': 'BV1234567890', 'title': '热门视频',
                    'owner': {'mid': 123, 'name': 'UP主'}, 'stat': {'view': 0, 'like': 12},
                }]}
                assert json.loads(result.content[0].text) == expected
                assert (await session.call_tool('video_info', {'bvid': 'http://localhost'})).isError
                read_tool = next(t for t in (await session.list_tools()).tools if t.name == 'read_video')
                assert 'allow_asr' not in read_tool.inputSchema['properties']
                result = await session.call_tool('read_video', {'bvid': 'BV1234567890'})
                assert not result.isError
                assert json.loads(result.content[0].text)['job_id'] == 'mock-job'
                result = await session.call_tool('read_video', {'bvid': 'BV1234567890', 'part': 2})
                assert json.loads(result.content[0].text)['source'] == 'subtitle_untrusted'
                for part in (3, 4):
                    assert (await session.call_tool('read_video', {'bvid': 'BV1234567890', 'part': part})).isError
                assert submissions == [('BV1234567890', 1, 1)]
                qr = await session.call_tool('login_start', {})
                assert any(x.type == 'image' and base64.b64decode(x.data) == b'png-test' for x in qr.content)
    finally:
        server.should_exit = True
        await task
        sock.close()


async def test_weekly_and_comment_summaries(monkeypatch):
    api = Bilibili(SimpleNamespace(credential=lambda: None))

    async def weekly_list():
        return {'list': [{'number': 42, 'name': '第42期', 'subject': '本周主题', 'status': 1}]}

    async def weekly_detail(week):
        assert week == 42
        return {'config': {'number': week, 'subject': '本周主题', 'status': 1},
                'list': [{'bvid': 'BV1234567890', 'title': '每周必看', 'dimension': {}}]}

    async def info(bvid):
        return {'aid': 123}

    async def comments(**kwargs):
        assert (kwargs['oid'], kwargs['page_index']) == (123, 2)
        return {'replies': [{'rpid': 50, 'rpid_str': '50', 'root': 0, 'parent': 0, 'member': {'mid': '1', 'uname': '作者', 'vip': {}},
                             'content': {'message': '顶层评论', 'emote': {}},
                             'replies': [{'rpid': 51, 'root': 50, 'parent': 50,
                                          'content': {'message': '回复'}}]}]}

    monkeypatch.setattr('bilibili_mcp.api.hot.get_weekly_hot_videos_list', weekly_list)
    monkeypatch.setattr('bilibili_mcp.api.hot.get_weekly_hot_videos', weekly_detail)
    monkeypatch.setattr('bilibili_mcp.api.comment.get_comments', comments)
    monkeypatch.setattr(api, 'info', info)
    assert await api.weekly_hot(0) == {'list': [{'number': 42, 'subject': '本周主题'}]}
    assert await api.weekly_hot(42) == {
        'config': {'number': 42, 'subject': '本周主题'},
        'list': [{'bvid': 'BV1234567890', 'title': '每周必看'}],
    }
    assert await api.comments('BV1234567890', 2) == {
        'source': 'bilibili_comments_untrusted', 'page': 2,
        'comments': [{'rpid': 50, 'member': {'mid': '1', 'uname': '作者'},
                      'content': {'message': '顶层评论'},
                      'replies': [{'rpid': 51, 'root': 50, 'parent': 50,
                                   'content': {'message': '回复'}}]}],
    }


async def test_search_normalizes_listed_videos(monkeypatch):
    api = Bilibili(SimpleNamespace(credential=lambda: None))

    async def search_by_type(**kwargs):
        return {'result': [{'bvid': 'BV1234567890', 'aid': 1, 'pic': '//cover',
                            'title': '<em class="keyword">关键</em>词', 'duration': '1:02:03',
                            'description': 'x' * 150, 'play': 9, 'video_review': 3}]}

    monkeypatch.setattr('bilibili_mcp.api.search.search_by_type', search_by_type)
    result = await api.search('关键', 1, 10, 'totalrank')
    assert result['videos'] == [{'bvid': 'BV1234567890', 'title': '关键词', 'duration': 3723,
                                 'desc': 'x' * 100 + '…', 'view': 9, 'danmaku': 3}]


async def test_account(monkeypatch, tmp_path):
    account = Account(tmp_path)
    account.path.write_text('{broken')
    assert account.credential() is None
    cred = SimpleNamespace(sessdata='secret', bili_jct='csrf', buvid3=None, dedeuserid='123', ac_time_value=None)
    account.save(cred)
    assert account.path.stat().st_mode & 0o777 == 0o600
    assert account.credential().sessdata == 'secret'
    assert Account(tmp_path).credential().sessdata == 'secret'
    account.session = object()
    account.login_id = 'id'
    account.expires = 0
    assert (await account.poll('id'))['status'] == 'expired'
    assert (await account.poll('wrong'))['status'] == 'unknown_or_replaced'
    await account.logout()
    assert not account.path.exists()


def test_account_does_not_chmod_existing_data_directory(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, 'chmod', lambda *args, **kwargs: pytest.fail('must not chmod another owner mount'))
    Account(tmp_path)


async def test_jobs(monkeypatch, tmp_path):
    jobs = Jobs(Account(tmp_path))
    async def fake_run(*args):
        await asyncio.sleep(10)
    monkeypatch.setattr(jobs, 'run', fake_run)
    first = jobs.submit('BV1234567890', 1, 1)
    assert jobs.submit('BV1234567890', 1, 1) == first
    jobs.submit('BV1234567890', 2, 2)
    jobs.submit('BV1234567890', 3, 3)
    with pytest.raises(ValueError):
        jobs.submit('BV1234567890', 4, 4)
    assert jobs.status('missing')['status'].startswith('unknown')
    await jobs.close()


async def test_subtitle_no_fallback(monkeypatch, tmp_path):
    api = Bilibili(Account(tmp_path))
    class V:
        async def get_info(self): return {'pages': [{'cid': 1, 'duration': 5}]}
        async def get_subtitle(self, cid): raise RuntimeError('upstream failure')
    monkeypatch.setattr(api, 'video', lambda _: V())
    with pytest.raises(RuntimeError):
        await api.subtitles('BV1234567890', 1)
    with pytest.raises(ValueError):
        await api.subtitles('BV1234567890', 0)


async def test_subtitle_reads_full_chunked_json(monkeypatch, tmp_path):
    payload = json.dumps({'body': [{'from': 1, 'to': 2, 'content': 'hello'}]}).encode()

    class Content:
        def __init__(self): self.chunks = [payload[:7], payload[7:19], payload[19:]]
        async def read(self, size): return self.chunks.pop(0) if self.chunks else b''

    class Response:
        status = 200
        content = Content()
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def raise_for_status(self): pass

    class Session:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def get(self, *args, **kwargs): return Response()

    class V:
        async def get_info(self): return {'pages': [{'cid': 1, 'duration': 5}]}
        async def get_subtitle(self, cid):
            return {'subtitles': [{'lan': 'zh-CN', 'subtitle_url': 'https://subtitle.hdslb.com/test'}]}

    monkeypatch.setattr('bilibili_mcp.api.aiohttp.ClientSession', Session)
    api = Bilibili(Account(tmp_path))
    monkeypatch.setattr(api, 'video', lambda _: V())
    _, _, result = await api.subtitles('BV1234567890', 1)
    assert result['segments'] == [{'start': 1, 'end': 2, 'text': 'hello'}]


def test_token_required(monkeypatch):
    monkeypatch.delenv('BILI_MCP_TOKEN', raising=False)
    with pytest.raises(ValueError): create_app()


async def test_login_states_and_atomic_completion(monkeypatch, tmp_path):
    account = Account(tmp_path)
    calls = []

    class Response:
        class Headers:
            def getall(self, key, default):
                return ['SESSDATA=secret; Path=/; HttpOnly', 'bili_jct=csrf; Path=/']
        headers = Headers()
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def json(self):
            calls.append(1)
            await asyncio.sleep(.01)
            return {'data': {'code': 0}}

    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def get(self, *args, **kwargs): return Response()

    monkeypatch.setattr('bilibili_mcp.account.aiohttp.ClientSession', Client)

    class QR:
        _QrCodeLogin__qr_key = 'test-key'
        async def generate_qrcode(self): pass
        def get_qrcode_picture(self): return SimpleNamespace(content=b'png')
    monkeypatch.setattr('bilibili_mcp.account.QrCodeLogin', QR)
    await account.start()
    old = account.login_id
    await account.start()
    assert (await account.poll(old))['status'] == 'unknown_or_replaced'
    results = await asyncio.gather(account.poll(account.login_id), account.poll(account.login_id))
    assert len(calls) == 1
    assert {r['status'] for r in results} == {'done', 'unknown_or_replaced'}


async def test_login_does_not_save_empty_session(monkeypatch, tmp_path):
    account = Account(tmp_path)

    class Response:
        class Headers:
            def getall(self, key, default): return []
        headers = Headers()
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def json(self): return {'data': {'code': 0}}

    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def get(self, *args, **kwargs): return Response()

    monkeypatch.setattr('bilibili_mcp.account.aiohttp.ClientSession', Client)

    class QR:
        _QrCodeLogin__qr_key = 'test-key'
        async def generate_qrcode(self): pass
        def get_qrcode_picture(self): return SimpleNamespace(content=b'png')

    monkeypatch.setattr('bilibili_mcp.account.QrCodeLogin', QR)
    await account.start()
    assert (await account.poll(account.login_id))['status'] == 'credential_missing'
    assert not account.path.exists()


async def test_worker_timeout_and_cleanup(monkeypatch, tmp_path):
    import sys
    from pathlib import Path
    real_spawn = asyncio.create_subprocess_exec
    roots = []
    processes = []
    async def spawn(*args, **kwargs):
        roots.append(Path(args[-1]).parent)
        proc = await real_spawn(sys.executable, '-c', 'import time; time.sleep(30)', **kwargs)
        processes.append(proc)
        return proc
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    jobs = Jobs(Account(tmp_path), timeout=.05)
    job = jobs.submit('BV1234567890', 1, 1)
    await asyncio.gather(*jobs.tasks)
    assert jobs.status(job['job_id']) == {'status': 'error', 'error': 'timeout'}
    assert all(p.returncode is not None for p in processes)
    assert all(not p.exists() for p in roots)


async def test_worker_error(monkeypatch, tmp_path):
    import sys
    real_spawn = asyncio.create_subprocess_exec
    async def spawn(*args, **kwargs):
        return await real_spawn(sys.executable, '-c', 'raise SystemExit(1)', **kwargs)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    jobs = Jobs(Account(tmp_path))
    job = jobs.submit('BV1234567890', 1, 1)
    await asyncio.gather(*jobs.tasks)
    assert jobs.status(job['job_id'])['error'] == 'download_or_transcription_failed'


async def test_post_comment(monkeypatch, tmp_path):
    account = Account(tmp_path)
    api = Bilibili(account)
    calls = []
    async def info(bvid):
        validate_bvid(bvid)
        return {'aid': 123}
    async def send(**kwargs):
        calls.append(kwargs)
        return {'rpid': 456}
    monkeypatch.setattr(api, 'info', info)
    monkeypatch.setattr('bilibili_mcp.api.comment.send_comment', send)
    with pytest.raises(ValueError):
        await api.post_comment('BV1234567890', 'hello')
    monkeypatch.setattr(account, 'credential', lambda: object())
    for text in (' ', 'x' * 1001):
        with pytest.raises(ValueError):
            await api.post_comment('BV1234567890', text)
    result = await api.post_comment('BV1234567890', 'hello')
    assert result['rpid'] == '456'
    assert len(calls) == 1 and calls[0]['oid'] == 123


async def test_reply_comment_uses_rpid_and_root(monkeypatch, tmp_path):
    import bilibili_mcp.server as server_module
    from mcp.server.fastmcp import FastMCP

    monkeypatch.setenv('BILI_MCP_TOKEN', 'x' * 48)
    monkeypatch.setenv('BILI_DATA_DIR', str(tmp_path))
    captured = []
    monkeypatch.setattr(Bilibili, 'info', lambda self, bvid: asyncio.sleep(0, result={'aid': 1}))
    monkeypatch.setattr(server_module, 'comment', SimpleNamespace(
        CommentResourceType=SimpleNamespace(VIDEO='video'),
        send_comment=lambda **kwargs: asyncio.sleep(0, result=captured.append(kwargs) or {'rpid': 2})))
    monkeypatch.setattr(Account, 'credential', lambda self: object())
    original = FastMCP.streamable_http_app
    app_tools = {}
    def capture_app(self):
        app_tools.update(self._tool_manager._tools)
        return original(self)
    monkeypatch.setattr(FastMCP, 'streamable_http_app', capture_app)
    create_app()
    result = await app_tools['reply_comment'].fn('BV1234567890', 'reply', 123, 456)
    assert result['rpid'] == '2'
    assert captured[0]['root'] == 456 and captured[0]['parent'] == 123
