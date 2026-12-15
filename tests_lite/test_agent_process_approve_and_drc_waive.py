"""Guarded agent process approval and lease-scoped server DRC rule waivers."""
from threading import Event

import pytest

from colayout_lite.agent_tools.activity import ActivityFeed, label
from colayout_lite.agent_tools.jobs import Job
from colayout_lite.agent_tools.read_pool import DeferredResponse
from colayout_lite.agent_tools.session import AgentSession
from colayout_lite.drc import waivers
from colayout_lite.drc.models import DrcProfile, MimCapacitor, RemoteConfig, Rule
from colayout_lite.model import LiteError
from colayout_lite.process_agent import approve as cli_approve
from colayout_lite.process_configuration import ProcessConfiguration
from colayout_lite.process_library import ProcessLibrary, write_json
from colayout_lite.process_package import ProcessPackage
from colayout_lite.regions.actions import RegionActions
from tests_lite.test_regions import profile, region_editor


def _configured_package(profile, *, mim_status='unsupported', autoroute=False):
    profile = profile.model_copy(
        update={
            'editor_defaults': {
                'metal_stack': ['wire_a', 'wire_b'],
                'layer': ['wire_a', 'drawing'],
                'width_um': 0.4,
                'widths_um': {'wire_a': 0.4, 'wire_b': 0.45},
                'via_definition': 'JOIN',
            }
        }
    )
    mim = (
        MimCapacitor(status='unsupported', source='synthetic PDK test')
        if mim_status == 'unsupported'
        else MimCapacitor(status='unconfigured')
    )
    drc = DrcProfile(
        id='synthetic-drc',
        technology_fingerprint=profile.native_fingerprint,
        configuration_id=profile.configuration_id,
        rules=(Rule(id='M1.W.1', kind='width', layer='wire_a', value=0.2, source='deck'),),
        mim_capacitor=mim,
        remote=RemoteConfig(
            deck_path='/pdk/drc.rules',
            layer_map='/pdk/layer.map',
            calibre='/eda/calibre',
            strmout='/eda/strmout',
            environment='/eda/env.sh',
        ),
    )
    return ProcessPackage(
        technology=profile,
        drc=drc,
        report_policy=waivers.WaiverPolicy(
            technology_fingerprint=profile.native_fingerprint,
            configuration_id=profile.configuration_id,
            enabled=True,
            keywords=('BORDER',),
        ),
        agent_autoroute_enabled=autoroute,
    )


def _make_service(tmp_path, profile):
    store = ProcessLibrary(tmp_path)
    connection = tmp_path / 'config/connection.json'
    write_json(
        connection,
        {
            'bridge_env': '.env',
            'allowed_remote_root': '/workspace/design',
            'preferred_profile': profile.id,
            'profiles_directory': str((tmp_path / 'config/technologies').resolve()),
        },
    )
    return ProcessConfiguration(store, connection=lambda: connection), connection


def _submit_proposal(service, package):
    return service.submit(
        package,
        {'library': 'SampleLib', 'cell': 'sample_cell'},
        client_id='setup-agent',
        request_id='req-submit-1',
        agent_submission=True,
    )


def test_agent_process_approve_guardrails_and_async_publish(region_editor, tmp_path, monkeypatch):
    e = region_editor
    p = e.profile
    rid = RegionActions(e).create((-1000, -1000, 7000, 7000), 'region')
    service, _ = _make_service(tmp_path, p)

    # 1. Proposal with unconfigured MIM cannot be approved via API.
    unconfigured = _configured_package(p, mim_status='unconfigured')
    pending_mim = _submit_proposal(service, unconfigured)

    session = AgentSession(e, None, tmp_path / 'agent', process_configuration=service)
    try:
        claim = session.invoke('claim_region', {'region_id': rid, 'agent_name': 'layout'}, client_id='layout-1')
        token = claim['result']['session_token']

        # Active region blocks API approval.
        blocked = session.invoke(
            'process_configuration',
            {'action': 'approve', 'proposal_id': pending_mim['proposal_id'], 'review_digest': pending_mim['review_digest']},
            client_id='setup-agent',
        )
        assert not blocked['ok'] and blocked['error']['code'] == 'ACTIVE_REGIONS_PRESENT'

        # Release region -> now MIM guardrail triggers.
        assert session.invoke('release_region', {'session_token': token, 'outcome': 'cancelled'}, client_id='layout-1')['ok']
        mim_err = session.invoke(
            'process_configuration',
            {'action': 'approve', 'proposal_id': pending_mim['proposal_id'], 'review_digest': pending_mim['review_digest']},
            client_id='setup-agent',
        )
        assert not mim_err['ok'] and mim_err['error']['code'] == 'MIM_CONFIRMATION_REQUIRED'
        assert service.proposal(pending_mim['proposal_id'])[1]['status'] == 'pending_review'

        # Stale review_digest rejected.
        stale = session.invoke(
            'process_configuration',
            {'action': 'approve', 'proposal_id': pending_mim['proposal_id'], 'review_digest': 'deadbeef'},
            client_id='setup-agent',
        )
        assert not stale['ok'] and stale['error']['code'] == 'PROCESS_PROPOSAL_CHANGED'

        # 2. Complete proposal with resolved MIM approved via async HTTP path.
        ready_pkg = _configured_package(p, mim_status='unsupported')
        submitted = service.submit(
            ready_pkg,
            {'library': 'SampleLib', 'cell': 'sample_cell'},
            client_id='setup-agent',
            request_id='req-submit-2',
            agent_submission=True,
        )
        entered = Event()
        allow_finish = Event()

        def fake_validate(package, connection, source, folder, progress=lambda s: None):
            entered.set()
            assert allow_finish.wait(timeout=5)
            proof = {
                'version': 'colayout-process-native-validation-v1',
                'status': 'passed',
                'kind': 'sample_qualification',
                'drc_checked': False,
            }
            return package, proof

        monkeypatch.setattr('colayout_lite.process_review.validate', fake_validate)

        deferred = session.invoke_async(
            'process_configuration',
            {'action': 'approve', 'proposal_id': submitted['proposal_id'], 'review_digest': submitted['review_digest']},
            client_id='setup-agent',
            request_id='req-approve-async',
        )
        assert isinstance(deferred, DeferredResponse)
        assert entered.wait(timeout=5)

        # While approval is in flight, claiming a region and concurrent approve are blocked.
        busy_claim = session.invoke('claim_region', {'region_id': rid, 'agent_name': 'layout'}, client_id='layout-1')
        assert not busy_claim['ok'] and busy_claim['error']['code'] == 'WORKSPACE_BUSY'
        busy_approve = session.invoke(
            'process_configuration',
            {'action': 'approve', 'proposal_id': submitted['proposal_id'], 'review_digest': submitted['review_digest']},
            client_id='setup-agent',
            request_id='req-approve-dup',
        )
        assert not busy_approve['ok'] and busy_approve['error']['code'] == 'WORKSPACE_BUSY'

        allow_finish.set()
        deferred.future.result(timeout=5)
        approved = deferred.finish()
        assert approved['ok']
        assert approved['result']['status'] == 'confirmed'
        assert approved['result']['approval_actor'] == 'agent'
        assert approved['result']['approved_by'] == 'setup-agent'
        assert approved['result']['technology_key'] == p.key

        published = service.load(p.key)
        assert published.technology.validation['status'] == 'agent-confirmed'
        assert published.technology.validation['approved_by'] == 'setup-agent'
        assert not published.agent_autoroute_enabled
        assert not service.agent_autoroute_enabled(published.technology)

        # Once finished, regions can be claimed normally again.
        claim2 = session.invoke('claim_region', {'region_id': rid, 'agent_name': 'layout'}, client_id='layout-1')
        assert claim2['ok']
    finally:
        session.close()


def test_agent_approve_cannot_flip_autoroute_permission(tmp_path, profile):
    service, _ = _make_service(tmp_path, profile)
    pkg = _configured_package(profile, mim_status='unsupported')
    submitted = _submit_proposal(service, pkg)
    path, data = service.proposal(submitted['proposal_id'])
    # Even if a tampered proposal tried to enable autoroute, actor='agent' rejects it.
    data['package']['agent_autoroute_enabled'] = True
    write_json(path, data)

    from colayout_lite.process_review import approve as review_approve

    with pytest.raises(LiteError, match='AGENT_PERMISSION_UI_ONLY'):
        review_approve(service, submitted['proposal_id'], submitted['review_digest'], data['package'], actor='agent', approved_by='setup-agent')
    assert not service.agent_autoroute_enabled(profile)


def test_process_agent_cli_approve_fetches_digest():
    calls = []

    class FakeClient:
        def call(self, tool, args, wait_seconds=0):
            calls.append((tool, args))
            if args['action'] == 'status':
                return {'proposal_id': args['proposal_id'], 'review_digest': 'abc123'}
            return {'status': 'confirmed', 'approval_actor': 'agent'}

    result = cli_approve(FakeClient(), 'p' * 32)
    assert result['status'] == 'confirmed'
    assert calls == [
        ('process_configuration', {'action': 'status', 'proposal_id': 'p' * 32}),
        ('process_configuration', {'action': 'approve', 'proposal_id': 'p' * 32, 'review_digest': 'abc123'}),
    ]


def _make_server_drc_result(profile, region_id, bbox_um, markers, *, truncated=False, status='completed'):
    return {
        'engine': 'calibre',
        'coordinates': 'workspace_absolute_um',
        'axis': 'x_right_y_up',
        'completion_eligible': True,
        'check_scope': 'region',
        'region_id': region_id,
        'bounds_um': list(bbox_um),
        'source_revision': 0,
        'passed': False,
        'engine_status': status,
        'technology_fingerprint': profile.native_fingerprint,
        'configuration_id': profile.configuration_id,
        'checked_snapshot': 'current_local_layout_in_private_server_copy',
        'source_layout_modified': False,
        'coverage': {
            'rule_checks_executed': 10,
            'truncated': truncated,
            'warnings': [],
        },
        'markers': markers,
        'note': 'synthetic server DRC report',
    }


def _marker(ident, rule_id, desc='Top-level chip rule'):
    return {
        'id': ident,
        'rule_id': rule_id,
        'description': desc,
        'severity': 'error',
        'layers': ['M1'],
        'bbox_um': [0.0, 0.0, 1.0, 1.0],
        'geometry': {'kind': 'box', 'points_um': [], 'edges_um': []},
        'required_um': None,
        'measured_um': None,
        'object_candidates': [],
        'outside_scope_candidate_count': 0,
        'suppression_categories': [],
        'guidance': 'check',
    }


def _attach_completed_job(session, lease, kind, result, job_id):
    folder = session.folder / 'jobs' / job_id
    folder.mkdir(parents=True, exist_ok=True)
    job = Job(job_id, lease, kind, lease.editor.w, lease.editor.profile, session.drc_source(), folder, Event())
    job.state = 'completed'
    job.message = '检查完成'
    job.result = result
    session.tasks.jobs[job_id] = job
    return job


def test_server_drc_lease_waive_unwaive_audit_and_boundaries(region_editor, tmp_path, monkeypatch):
    monkeypatch.setattr(waivers, 'ROOT', tmp_path)
    e = region_editor
    rid = RegionActions(e).create((-1000, -1000, 7000, 7000), 'region')
    drc = DrcProfile(
        id='drc',
        technology_fingerprint=e.profile.native_fingerprint,
        configuration_id=e.profile.configuration_id,
    )
    session = AgentSession(e, drc, tmp_path / 'agent')
    try:
        token = session.invoke('claim_region', {'region_id': rid, 'agent_name': 'layout'}, client_id='layout-1')['result']['session_token']
        lease = session.leases[token]

        # Validation: empty reason or empty rule_ids rejected by schema.
        bad_reason = session.invoke(
            'server_drc_region',
            {'session_token': token, 'action': 'waive', 'rule_ids': ['TOP.SEAL.1'], 'reason': '   '},
            client_id='layout-1',
        )
        assert not bad_reason['ok'] and bad_reason['error']['code'] == 'INVALID_ARGUMENTS'

        # Validation: cannot waive before a server DRC report exists.
        no_job = session.invoke(
            'server_drc_region',
            {'session_token': token, 'action': 'waive', 'rule_ids': ['TOP.SEAL.1'], 'reason': 'module only'},
            client_id='layout-1',
        )
        assert not no_job['ok'] and no_job['error']['code'] == 'SERVER_DRC_REQUIRED'

        # Attach passing local check and failing server DRC with 2 top-level noise rules.
        _attach_completed_job(
            session,
            lease,
            'check',
            {'passed': True, 'completion_eligible': True, 'summary': '连通性与本地 DRC 均通过'},
            'local-1',
        )
        server_result = _make_server_drc_result(
            e.profile,
            rid,
            [-0.5, -0.5, 3.5, 3.5],
            [_marker('m1', 'TOP.SEAL.1', 'Chip seal ring required'), _marker('m2', 'TOP.DENSITY.2', 'Full-chip M1 density')],
        )
        _attach_completed_job(session, lease, 'server_drc', server_result, 'srv-1')

        # Before waive: done is blocked.
        blocked_done = session.invoke('release_region', {'session_token': token, 'outcome': 'done'}, client_id='layout-1')
        assert not blocked_done['ok'] and blocked_done['error']['code'] == 'REGION_NOT_VERIFIED'

        # Unknown / fuzzy rule ID rejected (must be exact rule_id present in report).
        fuzzy = session.invoke(
            'server_drc_region',
            {'session_token': token, 'action': 'waive', 'rule_ids': ['SEAL'], 'reason': 'fuzzy test'},
            client_id='layout-1',
        )
        assert not fuzzy['ok'] and fuzzy['error']['code'] == 'DRC_RULE_NOT_IN_REPORT'

        # Waive first rule (case-insensitive exact match normalizes to canonical rule_id).
        w1 = session.invoke(
            'server_drc_region',
            {
                'session_token': token,
                'action': 'waive',
                'rule_ids': ['top.seal.1'],
                'reason': 'Submodule layout; chip-level seal ring is added at top integration.',
                'include_waived': True,
            },
            client_id='layout-1',
        )
        assert w1['ok']
        assert w1['result']['waived_rule_ids'] == ['TOP.SEAL.1']
        assert not w1['result']['passed']
        assert w1['result']['result']['active_marker_count'] == 1
        assert w1['result']['result']['agent_waived_marker_count'] == 1
        assert w1['result']['result']['agent_waivers'][0]['rule_id'] == 'TOP.SEAL.1'
        waived_markers = [m for m in w1['result']['result']['markers'] if m['waived']]
        assert len(waived_markers) == 1 and 'agent_waive:TOP.SEAL.1' in waived_markers[0]['waiver_reasons']

        # Still cannot complete with 1 active marker remaining.
        still_blocked = session.invoke('release_region', {'session_token': token, 'outcome': 'done'}, client_id='layout-1')
        assert not still_blocked['ok'] and still_blocked['error']['code'] == 'REGION_NOT_VERIFIED'

        # Waive second rule -> immediately passes without rerunning Calibre.
        w2 = session.invoke(
            'server_drc_region',
            {
                'session_token': token,
                'action': 'waive',
                'rule_ids': ['TOP.DENSITY.2'],
                'reason': 'Submodule density is filled at full-chip dummy fill stage.',
            },
            client_id='layout-1',
        )
        assert w2['ok'] and w2['result']['passed']
        assert w2['result']['result']['active_marker_count'] == 0
        assert w2['result']['verification']['state'] == 'passed'

        # Global waiver policy files were never created or modified.
        assert not (tmp_path / 'config/drc-waivers').exists()

        # Unwaive one rule immediately re-exposes it and blocks completion again.
        uw1 = session.invoke(
            'server_drc_region',
            {'session_token': token, 'action': 'unwaive', 'rule_ids': ['TOP.DENSITY.2']},
            client_id='layout-1',
        )
        assert uw1['ok'] and not uw1['result']['passed']
        assert uw1['result']['removed_rule_ids'] == ['TOP.DENSITY.2']
        assert uw1['result']['result']['active_marker_count'] == 1

        # clear_all removes remaining waivers.
        uw_all = session.invoke(
            'server_drc_region',
            {'session_token': token, 'action': 'unwaive', 'clear_all': True},
            client_id='layout-1',
        )
        assert uw_all['ok'] and uw_all['result']['removed_rule_ids'] == ['TOP.SEAL.1']
        assert uw_all['result']['result']['active_marker_count'] == 2

        # Re-waive both rules and complete release_region(done) -> audit evidence records waivers.
        assert session.invoke(
            'server_drc_region',
            {
                'session_token': token,
                'action': 'waive',
                'rule_ids': ['TOP.SEAL.1', 'TOP.DENSITY.2'],
                'reason': 'Module-level layout; seal ring and full-chip density belong to top-level tapeout.',
            },
            client_id='layout-1',
        )['result']['passed']
        done = session.invoke('release_region', {'session_token': token, 'outcome': 'done'}, client_id='layout-1')
        assert done['ok'] and done['result']['released']
        server_ev = done['result']['verification']['server']
        assert server_ev['agent_waived_marker_count'] == 2
        assert {item['rule_id'] for item in server_ev['agent_waivers']} == {'TOP.SEAL.1', 'TOP.DENSITY.2'}

        # Fresh lease starts with zero waivers (strictly session-scoped).
        token2 = session.invoke('claim_region', {'region_id': rid, 'agent_name': 'layout'}, client_id='layout-1')['result']['session_token']
        assert session.leases[token2].server_drc_waivers == {}
    finally:
        session.close()


def test_server_drc_waive_never_bypasses_truncated_coverage_stale_job_or_local_errors(region_editor, tmp_path, monkeypatch):
    monkeypatch.setattr(waivers, 'ROOT', tmp_path)
    e = region_editor
    rid = RegionActions(e).create((-1000, -1000, 7000, 7000), 'region')
    drc = DrcProfile(
        id='drc',
        technology_fingerprint=e.profile.native_fingerprint,
        configuration_id=e.profile.configuration_id,
    )
    session = AgentSession(e, drc, tmp_path / 'agent')
    try:
        token = session.invoke('claim_region', {'region_id': rid, 'agent_name': 'layout'}, client_id='layout-1')['result']['session_token']
        lease = session.leases[token]

        # 1. Local check failed -> waiving server DRC still cannot pass done.
        _attach_completed_job(
            session,
            lease,
            'check',
            {'passed': False, 'completion_eligible': True, 'summary': '本地 DRC 失败'},
            'local-fail',
        )
        _attach_completed_job(
            session,
            lease,
            'server_drc',
            _make_server_drc_result(e.profile, rid, [-0.5, -0.5, 3.5, 3.5], [_marker('m1', 'TOP.SEAL.1')]),
            'srv-ok',
        )
        w = session.invoke(
            'server_drc_region',
            {'session_token': token, 'action': 'waive', 'rule_ids': ['TOP.SEAL.1'], 'reason': 'top level only'},
            client_id='layout-1',
        )
        assert w['ok'] and w['result']['passed']
        assert w['result']['verification']['state'] == 'not_passed'
        assert not session.invoke('release_region', {'session_token': token, 'outcome': 'done'}, client_id='layout-1')['ok']

        # 2. Fix local check, but server DRC report is truncated -> waiving every marker still stays passed=False!
        _attach_completed_job(
            session,
            lease,
            'check',
            {'passed': True, 'completion_eligible': True, 'summary': 'ok'},
            'local-pass',
        )
        trunc = _attach_completed_job(
            session,
            lease,
            'server_drc',
            _make_server_drc_result(e.profile, rid, [-0.5, -0.5, 3.5, 3.5], [_marker('m1', 'TOP.SEAL.1')], truncated=True),
            'srv-trunc',
        )
        trunc.started += 10
        w_trunc = session.invoke(
            'server_drc_region',
            {'session_token': token, 'action': 'waive', 'job_id': 'srv-trunc', 'rule_ids': ['TOP.SEAL.1'], 'reason': 'top level'},
            client_id='layout-1',
        )
        assert w_trunc['ok'] and not w_trunc['result']['passed']
        assert not w_trunc['result']['result']['coverage_complete']
        assert not session.invoke('release_region', {'session_token': token, 'outcome': 'done'}, client_id='layout-1')['ok']

        # 3. Editing the layout makes the server DRC job stale -> waive is rejected with SERVER_DRC_NOT_CURRENT.
        rev = e.w.revision
        edited = session.invoke(
            'edit_region',
            {
                'session_token': token,
                'expected_revision': rev,
                'operations': [{'action': 'create_rect', 'params': {'lpp': ['wire_a', 'drawing'], 'x': 0.0, 'y': 0.0, 'width': 0.5, 'height': 0.5}}],
            },
            client_id='layout-1',
        )
        assert edited['ok']
        stale_waive = session.invoke(
            'server_drc_region',
            {'session_token': token, 'action': 'waive', 'job_id': 'srv-trunc', 'rule_ids': ['TOP.SEAL.1'], 'reason': 'stale'},
            client_id='layout-1',
        )
        assert not stale_waive['ok'] and stale_waive['error']['code'] == 'SERVER_DRC_NOT_CURRENT'
    finally:
        session.close()


def test_activity_feed_displays_approve_and_waive_actions():
    assert label('process_configuration', {'action': 'approve'}) == '工艺库配置 · 审核启用'
    assert label('server_drc_region', {'action': 'waive'}) == '服务器 DRC · 临时豁免规则'
    assert label('server_drc_region', {'action': 'unwaive'}) == '服务器 DRC · 取消临时豁免'

    feed = ActivityFeed(lambda rid: rid)
    feed.add({
        'event': 'request',
        'request_id': 'r-start',
        'client_id': 'c1',
        'document_id': 'doc',
        'region_id': 'reg',
        'tool': 'server_drc_region',
        'arguments': {'action': 'start'},
        'timestamp': '2026-01-01T00:00:00+00:00',
    })
    feed.add({
        'event': 'response',
        'request_id': 'r-start',
        'response': {'ok': True, 'result': {'job_id': 'j1', 'state': 'completed', 'kind': 'server_drc', 'passed': False}},
    })
    feed.add({
        'event': 'request',
        'request_id': 'r-waive',
        'client_id': 'c1',
        'document_id': 'doc',
        'region_id': 'reg',
        'tool': 'server_drc_region',
        'arguments': {'action': 'waive', 'job_id': 'j1', 'rule_ids': ['TOP.SEAL.1'], 'reason': 'module only'},
        'timestamp': '2026-01-01T00:00:05+00:00',
    })
    # waive must appear as its own visible audit row (not collapsed into status polls).
    visible = feed.visible('doc', 'reg')
    assert len(visible) == 2
    assert visible[0].arguments['action'] == 'waive'


def test_http_qt_dispatcher_runs_agent_approve_without_blocking_event_loop(region_editor, tmp_path, monkeypatch):
    from threading import Thread
    from PySide6.QtCore import QEventLoop, QMetaObject, Qt, QTimer
    from PySide6.QtWidgets import QApplication
    from colayout_lite.agent_tools.client import AgentClient
    from colayout_lite.agent_tools.http_api import AgentHTTPServer, QtDispatcher

    QApplication.instance() or QApplication([])
    e = region_editor
    p = e.profile
    service, _ = _make_service(tmp_path, p)
    submitted = _submit_proposal(service, _configured_package(p, mim_status='unsupported'))

    def fake_validate(package, connection, source, folder, progress=lambda s: None):
        return package, {'version': 'colayout-process-native-validation-v1', 'status': 'passed', 'drc_checked': False}

    monkeypatch.setattr('colayout_lite.process_review.validate', fake_validate)

    session = AgentSession(e, None, tmp_path / 'agent', process_configuration=service)
    dispatcher = QtDispatcher(session.invoke, invoke_async=session.invoke_async)
    conn_file = tmp_path / 'agent-connection.json'
    server = AgentHTTPServer(dispatcher, conn_file)
    outcome = {}
    loop = QEventLoop()

    def worker():
        try:
            client = AgentClient(conn_file)
            client.client_id = 'http-setup-agent'
            outcome['result'] = cli_approve(client, submitted['proposal_id'])
        except Exception as exc:
            outcome['error'] = exc
        finally:
            QMetaObject.invokeMethod(loop, 'quit', Qt.ConnectionType.QueuedConnection)

    try:
        t = Thread(target=worker, daemon=True)
        t.start()
        QTimer.singleShot(10000, loop.quit)
        loop.exec()
        t.join(timeout=5)
        assert 'error' not in outcome, outcome.get('error')
        assert outcome['result']['status'] == 'confirmed'
        assert outcome['result']['approval_actor'] == 'agent'
        assert outcome['result']['approved_by'] == 'http-setup-agent'
    finally:
        server.close()
        dispatcher.close()
        session.close()

