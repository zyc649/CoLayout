"""Regression tests for syncing newly introduced guard-ring boundary PINs."""
from colayout_lite.circuit.models import Terminal
from colayout_lite.guard_tools import adopt as adopt_guard, generate as generate_guard
from colayout_lite.model import MultipartPath, Object, Operation, Placement, Shape
from colayout_lite.regions.actions import RegionActions
from tests_lite.test_kernel import profile as _profile_fixture
from tests_lite.test_regions import region_editor as _region_editor_fixture
import pytest

profile = _profile_fixture
region_editor = _region_editor_fixture


@pytest.fixture
def editor(region_editor):  # noqa: F811
    return region_editor


def _fake_guard_execute(child, uid):
    def fake_execute(self, action, params, adapter=None, progress=None):
        obj = Object(
            uid=uid,
            native_id=uid,
            kind='mpp',
            observed_net='GND',
            bbox=((-500, -500), (6500, 6500)),
            placement=Placement(origin=(-500, -500)),
            mpp=MultipartPath(
                master=Shape(
                    kind='path',
                    lpp=('wire_a', 'drawing'),
                    points=((-500, -500), (6500, -500)),
                    width=400,
                )
            ),
        )
        w = self.editor.w
        r = w.local_data.regions[child]
        updated_r = r.model_copy(update={'object_uids': r.object_uids + (uid,), 'revision': r.revision + 1})
        self.editor.w = w.model_copy(
            update={
                'operations': w.operations + (Operation(action='guard', uid=uid, guard={'net_intent': 'GND'}),),
                'guard_previews': {**w.guard_previews, uid: {'objects': {uid: obj.model_dump()}, 'display': {}}},
                'local_data': w.local_data.model_copy(update={'regions': {**w.local_data.regions, child: updated_r}}),
            }
        )
        return type('Result', (), {'uid': uid})()

    return fake_execute


def test_directional_guard_generation_syncs_new_boundary_pin(editor, monkeypatch):
    e = editor
    e.w = e.w.model_copy(
        update={
            'layout_connectivity': e.w.layout_connectivity.model_copy(
                update={'ports': {**e.w.layout_connectivity.ports, 'GND': Terminal(name='GND', net='GND')}}
            )
        }
    )
    a = RegionActions(e)
    child = a.create((-1000, -1000, 7000, 7000), 'child')
    a.set_pin_mode(child, 'directional')
    e.scope_id = child
    assert all(p.net != 'GND' for p in e.w.local_data.regions[child].pins.values())

    monkeypatch.setattr('colayout_lite.guard_tools.Actions.execute', _fake_guard_execute(child, 'guard-gnd-1'))

    source = e.w
    generated = generate_guard(source, e.profile, child, None, 'create_mpp', {'net_intent': 'GND'})
    uid = adopt_guard(e, source, child, generated)
    assert uid == 'guard-gnd-1'
    assert 'GND' in {p.net for p in e.w.local_data.regions[child].pins.values()}


def test_fixed_mode_guard_generation_does_not_auto_add_boundary_pin(editor, monkeypatch):
    e = editor
    e.w = e.w.model_copy(
        update={
            'layout_connectivity': e.w.layout_connectivity.model_copy(
                update={'ports': {**e.w.layout_connectivity.ports, 'GND': Terminal(name='GND', net='GND')}}
            )
        }
    )
    a = RegionActions(e)
    child = a.create((-1000, -1000, 7000, 7000), 'child')
    a.set_pin_mode(child, 'fixed')
    e.scope_id = child
    before_pins = e.w.local_data.regions[child].pins

    monkeypatch.setattr('colayout_lite.guard_tools.Actions.execute', _fake_guard_execute(child, 'guard-gnd-2'))

    source = e.w
    generated = generate_guard(source, e.profile, child, None, 'create_mpp', {'net_intent': 'GND'})
    adopt_guard(e, source, child, generated)
    assert e.w.local_data.regions[child].pins == before_pins
