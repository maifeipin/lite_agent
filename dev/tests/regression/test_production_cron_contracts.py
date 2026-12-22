"""Offline regressions for the five production cron compatibility gaps."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lite_agent.app.bootstrap import create_app
from lite_agent.core.skill_engine import SkillEngine
from lite_agent.cli import _register_configured_cron_jobs
from lite_agent.services.cron import CronService


def run_job(app, name):
    return next(j.func for j in app.cron_service.jobs.values() if j.name == name)()


def bare_app(tools=None):
    return SimpleNamespace(cron_service=CronService(), skill_engine=SkillEngine(tools=tools or {}, auto_load=False))


def test_comment_metadata_does_not_hide_a_valid_job():
    app = bare_app({'probe': {'func': lambda: 'called'}})
    _register_configured_cron_jobs(app, None, {'cron_jobs': [
        {'_comment': 'placeholder'},
        {'name': 'real', '_comment': 'description', 'time': '04:30', 'skill': 'probe'},
    ]})
    assert run_job(app, 'real') == 'called'


@pytest.mark.parametrize('job', [
    {'name': 'bad', '_comment': 'description', 'skill': 'probe'},
    {'name': 'bad', '_comment': 'description', 'time': '04:30'},
])
def test_comment_does_not_suppress_invalid_job_errors(job):
    with pytest.raises(ValueError):
        _register_configured_cron_jobs(bare_app(), None, {'cron_jobs': [job]})


@pytest.mark.parametrize('push,text,color', [
    (False, 'result', None), (None, 'result', None),
    (True, '', None), (True, '✅ done', None), (True, '(no result)', None),
    (True, 'actual output', 'blue'), (True, '❌ failed', 'red'),
    (True, '⚠️ warning', 'red'), (True, '✉️ mail', 'red'),
    (True, 'Error: failed', 'red'),
])
def test_generic_output_delivery_rules_and_return_value(monkeypatch, push, text, color):
    send = Mock(return_value=True)
    monkeypatch.setattr('lite_agent.services.owner_delivery.send_owner_response', send)
    fn = Mock(return_value=text)
    app = bare_app({'probe': {'func': fn}})
    agent = SimpleNamespace(channels=['host-channel'])
    job = {'name': 'report', 'time': '07:00', 'skill': 'legacy::probe', 'kwargs': {'limit': 3}}
    if push is not None:
        job['push_on_output'] = push
    cfg = {'channels': {'wechat': {'admin_wxid': 'test-owner'}}, 'cron_jobs': [job]}
    _register_configured_cron_jobs(app, agent, cfg)
    assert run_job(app, 'report') == text
    fn.assert_called_once_with(limit=3)
    if color:
        send.assert_called_once()
        channels, channel_config, response = send.call_args.args
        assert channels == agent.channels and channel_config == cfg['channels']
        assert response.text == text and response.title == 'report' and response.color == color
    else:
        send.assert_not_called()


ENRICH_NOOP = '📋 待处理 pending 邮件: 0 封 (限量 30)\n\n🏁 处理完成: ✅成功 0, 🔕降噪 0, ❌失败 0, ⏭️跳过 0'


@pytest.mark.parametrize('skill,text,expect_push', [
    # 纯空转：不推送（每小时一条“0 封”卡片属噪音）
    ('legacy::mail_llm_enrich', ENRICH_NOOP, False),
    # 空转结构后附带异常诊断：必须推送（异常通知不得被吞）
    ('legacy::mail_llm_enrich', ENRICH_NOOP + '\nError: database unavailable', True),
    # 有实际处理结果（含非零失败）：必须推送
    ('legacy::mail_llm_enrich',
     '📋 待处理 pending 邮件: 2 封 (限量 30)\n\n🏁 处理完成: ✅成功 1, 🔕降噪 0, ❌失败 1, ⏭️跳过 0', True),
    # 数值边界：❌失败 01 不等于失败 0
    ('legacy::mail_llm_enrich',
     '📋 待处理 pending 邮件: 0 封 (限量 30)\n\n🏁 处理完成: ✅成功 0, 🔕降噪 0, ❌失败 01, ⏭️跳过 0', True),
    # 其他任务输出同样的文本：不受此规则抑制
    ('legacy::probe', ENRICH_NOOP, True),
])
def test_enrich_noop_push_suppression_scoped_to_full_structure(monkeypatch, skill, text, expect_push):
    send = Mock(return_value=True)
    monkeypatch.setattr('lite_agent.services.owner_delivery.send_owner_response', send)
    fn_name = skill.split('::')[-1]
    app = bare_app({fn_name: {'func': Mock(return_value=text)}})
    agent = SimpleNamespace(channels=['host-channel'])
    _register_configured_cron_jobs(app, agent, {
        'channels': {'wechat': {'admin_wxid': 'test-owner'}},
        'cron_jobs': [{'name': 'report', 'time': '07:00', 'skill': skill, 'push_on_output': True}],
    })
    assert run_job(app, 'report') == text
    assert send.called == expect_push


def test_job_output_options_are_bound_per_job_and_errors_propagate(monkeypatch):
    send = Mock(return_value=True)
    monkeypatch.setattr('lite_agent.services.owner_delivery.send_owner_response', send)
    app = bare_app({'probe': {'func': lambda: 'output'}, 'broken': {'func': Mock(side_effect=RuntimeError('broken'))}})
    _register_configured_cron_jobs(app, SimpleNamespace(channels=[]), {'cron_jobs': [
        {'name': 'first', 'time': '07:00', 'skill': 'probe', 'push_on_output': True},
        {'name': 'second', 'time': '08:00', 'skill': 'probe', 'push_on_output': False},
        {'name': 'broken', 'time': '09:00', 'skill': 'broken', 'push_on_output': True},
    ]})
    run_job(app, 'first'); run_job(app, 'second')
    assert send.call_count == 1 and send.call_args.args[2].title == 'first'
    with pytest.raises(RuntimeError, match='broken'):
        run_job(app, 'broken')
    assert send.call_count == 1


def test_mail_cron_resolves_with_current_host_and_no_second_push(monkeypatch):
    fn = Mock(return_value='✉️ already delivered')
    monkeypatch.setattr('lite_agent.features.mail_ops.reader_service.mail_fetch_cron', fn)
    generic_send = Mock()
    monkeypatch.setattr('lite_agent.services.owner_delivery.send_owner_response', generic_send)
    hosts = [SimpleNamespace(channels=[]), SimpleNamespace(channels=[])]
    apps = [create_app(mode='full', agent=h) for h in hosts]
    try:
        for app, host in zip(apps, hosts):
            app.plugin_loader.load_plugin_by_entry('lite_agent.features.mail_ops', 'mail_ops')
            _register_configured_cron_jobs(app, host, {'cron_jobs': [
                {'name': 'mail', 'time': '*/20 * * * *', 'skill': 'ops_mail_reader::mail_fetch_cron',
                 'kwargs': {'months': 2}, 'push_on_output': True},
            ]})
            assert run_job(app, 'mail') == '✉️ already delivered'
            assert fn.call_args.kwargs == {'agent': host, 'months': 2}
        assert fn.call_count == 2
        generic_send.assert_not_called()
    finally:
        for app in apps:
            app.shutdown()


def test_rerun_same_definition_preserves_job_object_and_execution_state():
    """Stage 3 提交4: 重复执行注册, 相同定义保留原 CronJob 对象与执行状态。"""
    app = bare_app({'probe': {'func': lambda: 'ok'}})
    cfg = {'cron_jobs': [{'name': 'job', 'time': '04:30', 'skill': 'probe'}]}
    _register_configured_cron_jobs(app, None, cfg)
    job = next(j for j in app.cron_service.jobs.values() if j.name == 'job')
    job._last_run_minute = '2026-11-06 04:30'  # 模拟已执行状态
    job_id_before = job.id
    _register_configured_cron_jobs(app, None, cfg)
    after = next(j for j in app.cron_service.jobs.values() if j.name == 'job')
    assert after is job and after.id == job_id_before
    assert after._last_run_minute == '2026-11-06 04:30'


def test_same_name_non_config_origin_conflicts():
    """Stage 3 提交4: 配置任务与插件/手动登记的同名任务冲突即报错。"""
    app = bare_app({'probe': {'func': lambda: 'ok'}})
    app.cron_service.add_job('plugin_owned', '04:30', lambda: 'plugin')
    with pytest.raises(ValueError, match='同名定义冲突'):
        _register_configured_cron_jobs(app, None, {'cron_jobs': [
            {'name': 'plugin_owned', 'time': '04:30', 'skill': 'probe'},
        ]})
    # 既有任务原样保留
    job = next(j for j in app.cron_service.jobs.values() if j.name == 'plugin_owned')
    assert job.func() == 'plugin'


def test_batch_failure_rolls_back_only_new_jobs():
    """Stage 3 提交4: 批内失败回滚本批新增, 不触碰既有任务。"""
    app = bare_app({'probe': {'func': lambda: 'ok'}})
    app.cron_service.add_job('pre_existing', '01:00', lambda: 'keep')
    cfg = {'cron_jobs': [
        {'name': 'new_one', 'time': '02:00', 'skill': 'probe'},
        {'name': 'pre_existing', 'time': '03:00', 'skill': 'probe'},  # 撞名触发失败
    ]}
    with pytest.raises(ValueError, match='同名定义冲突'):
        _register_configured_cron_jobs(app, None, cfg)
    names = {j.name for j in app.cron_service.jobs.values()}
    assert 'new_one' not in names, '本批新增未回滚'
    assert 'pre_existing' in names, '既有任务被误删'
    # 回滚后可重新以合法配置注册 (无残留锁状态)
    _register_configured_cron_jobs(app, None, {'cron_jobs': [
        {'name': 'new_one', 'time': '02:00', 'skill': 'probe'},
    ]})
    assert 'new_one' in {j.name for j in app.cron_service.jobs.values()}


def test_missing_expected_job_blocks_startup(monkeypatch):
    """Stage 3 提交4: 注册后预期清单缺失即抛出, 阻止启动。"""
    app = bare_app({'probe': {'func': lambda: 'ok'}})
    real_add = app.cron_service.add_job

    def flaky_add(name, expr, func, enabled=True):
        # 静默改名: 调用方不报错, 但预期名称缺失
        return real_add(name if name != 'vanished' else 'vanished#mangled', expr, func, enabled)

    monkeypatch.setattr(app.cron_service, 'add_job', flaky_add)
    with pytest.raises(RuntimeError, match='缺失'):
        _register_configured_cron_jobs(app, None, {'cron_jobs': [
            {'name': 'kept', 'time': '02:00', 'skill': 'probe'},
            {'name': 'vanished', 'time': '03:00', 'skill': 'probe'},
        ]})


def test_cron_service_log_callback_is_wired_to_stdout():
    """回归：cron 引擎的执行日志必须落到 stdout（journald 采集）。

    2026-10-18 布局迁移后 `CronService()` 以默认静默回调实例化，所有
    “正在自动执行定时任务/执行完毕”日志丢失，线上任务变成黑盒。
    """
    app = create_app(mode='core')
    try:
        assert app.cron_service._log_callback is print
    finally:
        app.shutdown()


@pytest.mark.parametrize('text,expected', [('✅ clean', False), ('⚠️ risk', True), ('[HIGH] risk', True), ('High: 1', True)])
def test_sentinel_preserves_risk_delivery_and_kwargs(monkeypatch, text, expected):
    fn = Mock(return_value=text)
    monkeypatch.setattr('lite_agent.features.sys_ops.security_service.sentinel_scan', fn)
    send = Mock(return_value=True)
    monkeypatch.setattr('lite_agent.services.owner_delivery.send_owner_response', send)
    host = SimpleNamespace(channels=[])
    app = create_app(mode='full', agent=host)
    try:
        app.plugin_loader.load_plugin_by_entry('lite_agent.features.sys_ops', 'sys_ops')
        _register_configured_cron_jobs(app, host, {'cron_jobs': [
            {'name': 'security', '_comment': 'real task', 'time': '04:30',
             'skill': 'ops_sentinel::sentinel_scan', 'kwargs': {'mode': 'quick'}, 'push_on_output': True},
        ]})
        assert run_job(app, 'security') == text
        fn.assert_called_once_with(mode='quick')
        assert send.call_count == int(expected)
        if expected:
            response = send.call_args.args[2]
            assert response.title == '🛡️ Sentinel 安全告警' and response.color == 'red'
    finally:
        app.shutdown()


@pytest.mark.parametrize('text,expected', [('✅ healthy', False), ('🔴 missing', True)])
def test_edge_configured_and_builtin_jobs_share_alert_wrapper(monkeypatch, text, expected):
    fn = Mock(return_value=text)
    monkeypatch.setattr('lite_agent.features.network_ops.edge_service.edge_health', fn)
    push = Mock(return_value=True)
    monkeypatch.setattr('lite_agent.core.alerts.push_alert', push)
    monkeypatch.setattr('time.time', lambda: 1200)
    host = SimpleNamespace(channels=[])
    app = create_app(mode='full', agent=host, config={'network_ops': {'failover_enabled': False}})
    try:
        app.plugin_loader.load_plugin_by_entry('lite_agent.features.network_ops', 'network_ops')
        assert run_job(app, 'edge_health') == text
        assert push.call_count == int(expected)
        if expected:
            assert push.call_args.args == (host, text)
            assert push.call_args.kwargs == {'title': '🛡️ Edge 失联告警', 'color': 'red', 'dedup_key': 'stale_batch:2'}
        handler = app.cron_service.get_handler('ops_edge_health::edge_health')
        builtin = next(j.func for j in app.cron_service.jobs.values() if j.name == 'edge_health')
        assert handler is builtin
        app.cron_service.remove_job_by_name('edge_health')
        _register_configured_cron_jobs(app, host, {'cron_jobs': [
            {'name': 'edge_health_sweep', 'time': '*/10 * * * *', 'skill': 'ops_edge_health::edge_health', 'push_on_output': True},
        ]})
        assert run_job(app, 'edge_health_sweep') == text
        assert push.call_count == 2 * int(expected)
    finally:
        app.shutdown()


@pytest.mark.parametrize('text,drill,expected', [
    ('✅ 备份成功！\n- 总大小: `10.00 MB`', '0', False),
    ('⚠️ 备份完成（存在降级、缺失或失败项）\n- hedgedoc_db: ⚠️ Failed', '0', True),
    ('❌ 备份失败（未生成任何归档文件）', '0', True),
    ('✅ 备份成功！\n\n📤 百度网盘同步: ⚠️ 后台上传启动失败: boom', '0', True),
    ('⚠️ 备份完成（存在降级、缺失或失败项）', '1', False),
])
def test_ops_backup_cloud_cron_alerts_only_on_abnormal_outside_drill_mode(monkeypatch, text, drill, expected):
    from lite_agent.features.sys_ops import backup_service
    monkeypatch.setenv('DRILL_MODE', drill)
    monkeypatch.setattr(backup_service, 'do_backup_and_sync', lambda: text)
    send = Mock(return_value=True)
    monkeypatch.setattr('lite_agent.services.owner_delivery.send_owner_response', send)
    host = SimpleNamespace(channels=[])
    app = create_app(mode='full', agent=host)
    try:
        app.plugin_loader.load_plugin_by_entry('lite_agent.features.sys_ops', 'sys_ops')
        job = next(j for j in app.cron_service.jobs.values() if j.name == 'ops_backup_cloud')
        assert job.cron_expr == '03:00'
        assert job.func() == text
        assert send.call_count == int(expected)
        if expected:
            resp = send.call_args.args[2]
            assert resp.title == '⚠️ 云端备份告警' and resp.color == 'red' and resp.text == text
    finally:
        app.shutdown()
