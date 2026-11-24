"""Test for OAuth modules"""

import json
import re
from unittest import mock
from urllib.parse import urlparse

import pytest

from ..builder import BuildHandler
from ..oauth.orm import OAuthAccessToken
from .utils import async_requests


@pytest.fixture
def use_session():
    # setup
    async_requests.set_session()
    yield "run the test function"
    # teardown
    async_requests.delete_session()


async def get_access_token(app):
    url = f'{app.url}/api/oauth2/authorize?client_id=AAAA&response_type=code'
    r = await async_requests.get(url, allow_redirects=False)
    code = re.search(r'code=([^=&]+)', r.headers['Location']).group(1)
    r = await async_requests.post(f'{app.url}/api/oauth2/token', data={
        'grant_type': 'authorization_code',
        'client_id': 'AAAA',
        'client_secret': 'BBBB',
        'code': code,
        'redirect_uri': 'http://192.168.168.167:5000/project/binderhub/callback',
    })
    return r.json()['access_token']


async def build_events(url):
    r = await async_requests.get(url, stream=True, headers={'Accept': 'text/event-stream'})
    events = []
    async for line in async_requests.iter_lines(r):
        line = line.decode('utf8', 'replace')
        if line.startswith('data:'):
            events.append(json.loads(line.split(':', 1)[1]))
    return events


async def test_oauth_flow(app, use_session):
    url = f'{app.url}/api/oauth2/authorize?client_id=AAAA&response_type=code'
    r = await async_requests.get(url, allow_redirects=False)
    location_pattern = re.compile(r'http\:\/\/192\.168\.168\.167\:5000\/project\/binderhub\/callback\?code=([^=&]+)')
    assert r.status_code == 302 and location_pattern.match(r.headers['Location']), f"{r.status_code} {url}"

    code = location_pattern.match(r.headers['Location']).group(1)
    url = f'{app.url}/api/oauth2/token'
    payload = {
        'grant_type': 'authorization_code',
        'client_id': 'AAAA',
        'client_secret': 'BBBB',
        'code': code,
        'redirect_uri': 'http://192.168.168.167:5000/project/binderhub/callback',
    }
    r = await async_requests.post(url, data=payload)
    assert r.status_code == 200, f"{r.status_code} {url}"
    assert r.json()['token_type'] == 'Bearer'
    assert r.json()['scope'] == 'identify'
    assert r.json()['expires_in'] == 3600
    assert 'access_token' in r.json()

    url = f'{app.url}/api/services'
    access_token = r.json()['access_token']
    r = await async_requests.get(url, headers={
        'Authorization': 'Bearer {}'.format(access_token),
    })
    assert r.status_code == 200, f"{r.status_code} {url}"
    services = r.json()
    assert len(services) == 1 and services[0]['type'] == 'jupyterhub' \
        and services[0]['url'] is not None

@pytest.mark.parametrize(
    'app,path',
    [
        (True, '/api/services'),
    ],
    indirect=['app']  # send param True to app fixture, so that it loads authentication configuration
)
async def test_api_not_authenticated(app, path, use_session):
    url = f'{app.url}{path}'
    r = await async_requests.get(url, allow_redirects=False)
    assert r.status_code == 403, f"{r.status_code} {url}"


@pytest.mark.parametrize(
    'query',
    [
        'useropt.rdm_node=https%3A%2F%2Frdm.example%2F',
        'repo_token=attacker-token',
    ],
)
async def test_build_params_require_oauth_token(app, use_session, query):
    slug = 'gh/binderhub-ci-repos/cached-minimal-dockerfile/HEAD'
    events = await build_events(f'{app.url}/build/{slug}?{query}')
    assert events == [{
        'phase': 'failed',
        'message': 'useropt.* and repo_token require an OAuth2 access token of BinderHub\n',
    }]


async def test_build_user_options_not_allowed(app, use_session):
    access_token = await get_access_token(app)
    slug = 'gh/binderhub-ci-repos/cached-minimal-dockerfile/HEAD'
    events = await build_events(
        f'{app.url}/build/{slug}?token={access_token}&useropt.image=attacker%2Fimage'
    )
    assert events == [{
        'phase': 'failed',
        'message': 'User options not allowed: image\n',
    }]


async def test_expired_access_token(app, use_session):
    access_token = await get_access_token(app)
    expired = OAuthAccessToken.now() + 3601
    with mock.patch.object(OAuthAccessToken, 'now', return_value=expired):
        r = await async_requests.get(f'{app.url}/api/services', headers={
            'Authorization': 'Bearer {}'.format(access_token),
        })
    assert r.status_code == 403


@pytest.mark.parametrize(
    'token_authenticated,hub_user,expected',
    [
        # the hub cookie of another user must not override the token's user
        (True, {'name': 'cookie-user'}, 'token-user'),
        (True, None, 'token-user'),
        (False, {'name': 'cookie-user'}, 'cookie-user'),
    ],
)
async def test_launch_as_oauth_token_user(token_authenticated, hub_user, expected):
    launcher = mock.Mock(retries=1, retry_delay=0, allow_named_servers=False)
    launcher.launch = mock.AsyncMock(return_value={'url': 'http://hub.example/user/x/'})
    handler = mock.Mock(
        settings={'auth_enabled': True, 'launcher': launcher},
        oauth2_token_authenticated=token_authenticated,
        user_options={},
        repo_metric_labels={'provider': 'gh', 'repo': 'test/launch-user'},
    )
    handler.check_quota = mock.AsyncMock(return_value=None)
    handler.emit = mock.AsyncMock()
    handler.hub_auth.get_user.return_value = hub_user
    handler.get_current_user.return_value = (
        {'kind': 'user', 'name': 'token-user'} if token_authenticated else hub_user
    )

    await BuildHandler.launch(handler, mock.Mock())

    assert launcher.launch.call_args.kwargs['username'] == expected
