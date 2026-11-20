"""Report labels written as 中文名(缩写) must still map to ledger points (lab report seen on the lab: all items unmapped)."""
from superline.appapi.lab_items import point_for


def test_bracketed_labels_map_to_points():
    assert point_for("总前列腺特异性抗原(tPSA)") == "x_tpsa"
    assert point_for("睾酮(T)") == "x_testosterone"
    assert point_for("谷丙转氨酶（ALT）") == "point_278"
    assert point_for("肌酐(Cr)") == "point_288"
    assert point_for("tPSA") == "x_tpsa"


def test_conflicting_or_unknown_labels_stay_unmapped():
    assert point_for("血红蛋白(Hb)") is None or point_for("血红蛋白(Hb)") != "x_tpsa"
    assert point_for("谷丙转氨酶(AST)") is None
    assert point_for("某未知项目") is None
