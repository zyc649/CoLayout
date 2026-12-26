"""Guard display DBU serialization against IEEE-754 float64 ULP noise."""
from pathlib import Path
from shapely.geometry import Polygon
from colayout_lite.guard_qualification import _require_reproduction
from colayout_lite.materials import polygon_from_figure
from colayout_lite.paths import ROOT


def test_display_skill_snaps_sub_millionth_dbu_float_noise():
    source = (ROOT / 'colayout_lite/skill/display.il').read_text(encoding='utf8')
    assert 'procedure(lbRN(x)' in source
    assert 'abs(n-atof(text))<0.000001' in source
    assert 'sprintf(nil "%.17g" n)' in source


def test_integer_dbu_rect_reproduction_stays_exact_after_translation():
    src = polygon_from_figure({'kind': 'rect', 'bbox': [[5770.0, -35110.0], [5990.0, -34890.0]]})
    act = polygon_from_figure({'kind': 'rect', 'bbox': [[256470.0, 99890.0], [256690.0, 100110.0]]})
    assert isinstance(src, Polygon) and isinstance(act, Polygon)
    _require_reproduction(
        {('CT', 'drawing'): src},
        {('CT', 'drawing'): 1},
        {('CT', 'drawing'): act},
        {('CT', 'drawing'): 1},
        250700,
        135000,
    )
