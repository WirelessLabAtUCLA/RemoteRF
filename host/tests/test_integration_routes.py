"""Host transports refuse integrations explicitly without touching native UHD."""
import json
from unittest.mock import Mock

import pytest

from test_native_lifetime import opened
from remoteRF_host.common.grpc import grpc_pb2
from remoteRF_host.common.utils import map_arg, unmap_arg
from remoteRF_host.server import dynamic_v2 as v2
from remoteRF_host.server import dynamic_v2_bridge as bridge
from remoterf_device_core.integrations.wire import INTEGRATION_METHODS


@pytest.fixture
def routed(opened, monkeypatch):
    manager, session, inventory = opened
    monkeypatch.setattr(v2, 'session_manager', manager)
    monkeypatch.setattr(bridge, 'session_manager', manager)
    return manager, session


def request_for(session, method, raw='{}'):
    return grpc_pb2.InvokeRequest(session_id=session.session_id, handle=session.root_handle,
        method=method, overload_id='request', args=[grpc_pb2.NamedValue(name='request',
        value=grpc_pb2.DynamicValue(json_value=raw))])


def send(request, *, route, gid):
    if route == 'local':
        return v2.DynamicControlV2Servicer().Invoke(request, None)
    results = bridge.run_bridge(operation='Invoke', gid=gid,
                               args={'wire': map_arg(request.SerializeToString())})
    return grpc_pb2.InvokeResponse.FromString(unmap_arg(results['wire']))


@pytest.mark.parametrize('method', INTEGRATION_METHODS)
@pytest.mark.parametrize('route', ['local', 'bridge'])
def test_host_refuses_every_generic_method_and_preserves_native_calls(routed, monkeypatch, route, method):
    manager, session = routed
    decoder = Mock(side_effect=AssertionError('native decoder must not run'))
    monkeypatch.setattr(v2, 'decode_value', decoder)
    response = send(request_for(session, method), route=route, gid=session.gid)
    assert response.error.code == 'RemoteRFProtocolError'
    assert json.loads(response.error.details_json)['integration_code'] == 'unsupported_host'
    decoder.assert_not_called()
    session.schema.invoke_native.assert_not_called()
    assert manager.invoke(session.session_id, session.root_handle, 'get_time_now', {})[0] == 1.5


@pytest.mark.parametrize('route', ['local', 'bridge'])
@pytest.mark.parametrize('raw', ['{"configuration":{"__uhd_type__":"TimeSpec"}}', '{"x":1,"x":2}'])
def test_host_rejects_unsafe_envelopes_before_native_decoding(routed, monkeypatch, route, raw):
    manager, session = routed
    decoder = Mock(side_effect=AssertionError('native decoder must not run'))
    monkeypatch.setattr(v2, 'decode_value', decoder)
    response = send(request_for(session, 'integration_start', raw), route=route, gid=session.gid)
    assert response.error.code == 'RemoteRFProtocolError'
    assert json.loads(response.error.details_json)['integration_code'] == 'invalid_payload'
    decoder.assert_not_called()
    session.schema.invoke_native.assert_not_called()


def test_host_bridge_rejects_another_device_session(routed):
    manager, session = routed
    response = send(request_for(session, 'integration_status'), route='bridge', gid=session.gid + 1)
    assert response.error.code == 'RemoteRFProtocolError'
    assert 'does not belong to this device' in response.error.message
    session.schema.invoke_native.assert_not_called()


@pytest.mark.parametrize('method', INTEGRATION_METHODS)
def test_host_pluto_root_refuses_integrations_with_unsupported_host(monkeypatch, method):
    from remoterf_device_core.manifest import stub_missing_libraries

    stub_missing_libraries()
    from remoterf_device_core.drivers.adalm_pluto.pluto_schema import build_pluto_schema_v2

    manager = v2.SessionManager()
    schema_v2 = build_pluto_schema_v2()
    live = Mock()
    live.device = Mock()
    live.build_session_metadata_v2.return_value = {'device_type': 'adalm_pluto', 'driver_version': '0.0.5'}
    live.close_native_device.side_effect = lambda: None
    inv = Mock()
    inv.device = None
    inv._freq_limits = None
    inv.get_idl_v2.return_value = schema_v2
    inv.create_session_schema.return_value = live
    monkeypatch.setattr(v2, 'resolve_gid_for_token', lambda token: 101)
    monkeypatch.setattr(v2, 'token_matches_device', lambda *args: True)
    monkeypatch.setattr(v2, 'get_local_device_context', lambda gid: {'schema': inv, 'dtype': 'adalm_pluto'})
    monkeypatch.setattr(v2, 'session_manager', manager)

    # Unconfigured host Pluto is refused at open before touching hardware (D1).
    with pytest.raises(v2.RemoteRFProtocolError, match='does not publish schema v2'):
        manager.open('pluto-host-token')
    inv.create_session_schema.assert_not_called()

    # Even if a synthetic unconfigured session existed with wildcard grants, invoke fails closed.
    from remoteRF_host.server.dynamic_v2 import DeviceSession, HandleEntry
    session = DeviceSession(
        session_id='synth-pluto',
        token='pluto-host-token',
        gid=101,
        schema=live,
        schema_v2=schema_v2,
        root_handle='h1',
        capabilities={},
        handles={'h1': HandleEntry('h1', 'adi.Pluto', live.device, None, 1)},
        granted_tags=('*',),
    )
    manager._sessions[session.session_id] = session
    try:
        response = send(request_for(session, method), route='local', gid=session.gid)
        assert response.error.code == 'RemoteRFProtocolError'
        assert json.loads(response.error.details_json)['integration_code'] == 'unsupported_host'
    finally:
        manager._sessions.pop(session.session_id, None)


@pytest.mark.parametrize('route', ['local', 'bridge'])
@pytest.mark.parametrize('method', INTEGRATION_METHODS)
def test_host_pluto_root_enforces_sidecar_blocked_tag_except_stop(tmp_path, monkeypatch, route, method):
    from remoterf_device_core.hardware_access import AccessTable
    from remoterf_device_core.integrations.controller import Controller
    from remoterf_device_core.integrations.deployment import Configuration
    from remoterf_device_core.integrations.ownership import Journal
    from remoterf_device_core.manifest import stub_missing_libraries

    stub_missing_libraries()
    from remoterf_device_core.drivers.adalm_pluto.pluto_schema import build_pluto_schema_v2

    serial = '104473b80a160019efff2c005a01be9b75'
    init = {'serial': serial, 'poe': True, 'ip': '192.168.4.114', 'poe_port': 'ether2'}
    access = AccessTable()
    journal = Journal(tmp_path / 'journal')
    access.configure({101: f'adalm_pluto:serial:{serial}'}, journal)

    manager = v2.SessionManager()
    manager.integrations = Controller(
        Configuration(
            enabled=True,
            devices={101: {'device_type': 'adalm_pluto', 'serial': serial, 'physical_id': f'adalm_pluto:serial:{serial}'}},
        ),
        state_dir=tmp_path / 'state',
        journal=journal,
    )
    schema_v2 = build_pluto_schema_v2()
    live = Mock()
    live.device = Mock()
    live._inventory = dict(init)
    live.build_session_metadata_v2.return_value = {'device_type': 'adalm_pluto', 'driver_version': '0.0.5'}
    live.close_native_device.side_effect = lambda: None
    inv = Mock()
    inv.device = None
    inv._inventory = dict(init)
    inv._freq_limits = None
    inv.get_idl_v2.return_value = schema_v2
    inv.create_session_schema.return_value = live
    context = {'schema': inv, 'dtype': 'adalm_pluto', 'blocked_tags': (), 'granted_tags': ()}
    monkeypatch.setattr(v2, 'hardware_access', access)
    monkeypatch.setattr(v2, 'resolve_gid_for_token', lambda token: 101)
    monkeypatch.setattr(v2, 'token_matches_device', lambda *args: True)
    monkeypatch.setattr(v2, 'get_local_device_context', lambda gid: context)
    monkeypatch.setattr(v2, 'session_manager', manager)
    monkeypatch.setattr(bridge, 'session_manager', manager)

    session = manager.open('pluto-host-token')
    try:
        assert session.handles[session.root_handle].type_id == 'adi.Pluto'
        response = send(request_for(session, method), route=route, gid=session.gid)
        if method == 'integration_stop':
            assert response.error.code == 'RemoteRFProtocolError'
            assert json.loads(response.error.details_json)['integration_code'] == 'invalid_request'
        else:
            assert response.error.code == 'RemoteRFPolicyError'
            assert response.error.message == (
                f'{method} is blocked for your user groups on this device (tag +SIDECAR)'
            )
    finally:
        manager.close_all()
        journal.close()
