# coding=utf-8
"""Exercise the scheduler projection through the authenticated config route."""
import json

from medusa.schedulers.utils import all_schedulers
from medusa.server.api.v2 import config

from mock.mock import Mock

import pytest


@pytest.mark.gen_test
async def test_scoped_schedulers(http_client, create_url, monkeypatch, tmp_path, app_config):
    app_config('DATA_DIR', str(tmp_path))
    disk = Mock(wraps=config.generate_location_disk_space)
    monkeypatch.setattr(config, 'generate_location_disk_space', disk)
    probe = Mock(return_value='test')
    monkeypatch.setattr(config.FfMpeg, 'get_ffprobe_version', probe)
    url = create_url('/config/system/schedulers')
    unauthorized = await http_client.fetch(url.split('?')[0], raise_error=False)
    assert unauthorized.code == 401

    expected = [{'key': key, 'name': name} for key, name, _ in all_schedulers]
    response = await http_client.fetch(url)
    assert json.loads(response.body) == expected
    assert (disk.call_count, probe.call_count) == (0, 0)

    system = json.loads((await http_client.fetch(create_url('/config/system'))).body)
    assert system['schedulers'] == expected
    assert system['ffprobeVersion'] == 'test'
    assert (disk.call_count, probe.call_count) == (1, 1)
    for path, code in [('/config/system/scheduler', 400), ('/config/missing/schedulers', 404),
                       ('/config/main/schedulers', 400)]:
        response = await http_client.fetch(create_url(path), raise_error=False)
        assert response.code == code
