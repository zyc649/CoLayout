"""Regression tests for add_child_pin/add_region_pin and delete_child_pin/delete_region_pin."""
import pytest
from colayout_lite.agent_tools.child_regions import execute as execute_child
from colayout_lite.agent_tools.inspection import layout as inspect_layout
from colayout_lite.document import load_document, save_document
from colayout_lite.model import LiteError
from colayout_lite.regions.actions import RegionActions
from tests_lite.test_kernel import profile as _profile_fixture
from tests_lite.test_regions import region_editor as _region_editor_fixture

profile = _profile_fixture
region_editor = _region_editor_fixture


@pytest.fixture
def editor(region_editor):  # noqa: F811
    return region_editor


def test_add_copy_and_delete_child_and_own_pins(editor, tmp_path):
    e = editor
    a = RegionActions(e)
    child = a.create((-1000, -1000, 7000, 7000), 'child')
    parent = a.create((-2000, -2000, 21000, 9000), 'parent')
    e.scope_id = parent

    view = inspect_layout(e.w, e.profile, parent)
    assert {'add_region_pin', 'delete_region_pin'} <= set(view['region_actions'])
    child_row = next(row for row in view['children'] if row['region_id'] == child)
    assert {'add_child_pin', 'delete_child_pin'} <= set(child_row['actions'])

    native_n = next(p for p in e.w.local_data.regions[child].pins.values() if p.net == 'N')
    with pytest.raises(LiteError, match='CANNOT_DELETE_LAST_PIN'):
        execute_child(e, 'delete_child_pin', {'pin_id': native_n.id}, child)

    copied = execute_child(e, 'copy_child_pin', {'pin_id': native_n.id, 'x': 5.0, 'y': 7.0}, child)
    assert copied['net'] == 'N'
    deleted = execute_child(e, 'delete_child_pin', {'pin_id': copied['pin_id']}, child)
    assert deleted['deleted_pin_ids'] == [copied['pin_id']]
    assert native_n.id in e.w.local_data.regions[child].pins

    g1 = execute_child(
        e,
        'add_child_pin',
        {'net': 'GND', 'x': 1.0, 'y': 7.0, 'layer': 'wire_a', 'width': 0.4, 'height': 0.4},
        child,
    )
    g2 = execute_child(
        e,
        'add_child_pin',
        {'net': 'GND', 'x': 3.0, 'y': 7.0, 'layer': 'wire_a', 'width': 0.4, 'height': 0.4},
        child,
    )
    pins = e.w.local_data.regions[child].pins
    assert pins[g1['pin_id']].evidence == ('人工补充',)
    assert pins[g1['pin_id']].layer_mode == 'single'
    assert pins[g2['pin_id']].access_group == g1['pin_id']

    own_pin = execute_child(
        e,
        'add_region_pin',
        {'net': 'GND', 'x': 10.0, 'y': 9.0, 'layer': 'wire_b', 'width': 0.4, 'height': 0.4},
        None,
    )
    assert own_pin['pin_id'] in e.w.local_data.regions[parent].pins

    doc_path = tmp_path / 'pins.colayout.json'
    save_document(doc_path, e.w, e.profile)
    loaded, _ = load_document(doc_path)
    assert loaded.local_data == e.w.local_data

    execute_child(e, 'delete_region_pin', {'pin_id': own_pin['pin_id']}, None)
    execute_child(e, 'delete_child_pin', {'pin_id': g2['pin_id']}, child)
    execute_child(e, 'delete_child_pin', {'pin_id': g1['pin_id']}, child)
    assert all(p.net != 'GND' for p in e.w.local_data.regions[child].pins.values())


@pytest.mark.parametrize('bad_net', ['   ', 'GND\nVDD', 'GND\x00'])
def test_add_pin_rejects_invalid_net_name(editor, bad_net):
    e = editor
    child = RegionActions(e).create((-1000, -1000, 7000, 7000), 'child')
    with pytest.raises(LiteError, match='PIN_NET_REQUIRED'):
        RegionActions(e).add_pin(child, bad_net, x=-1000, y=1000, layer='wire_a')
