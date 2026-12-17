from election_atlas.ingest.canada_wards import CITIES, ward_code, wards


def _sq(x):
    return {"type": "Polygon", "coordinates": [[[x, 0], [x + 1, 0], [x + 1, 1], [x, 1], [x, 0]]]}


def test_wards_dissolve_parts_and_name_them():
    toronto = next(c for c in CITIES if c["key"] == "toronto")
    data = {"features": [
        {"properties": {"AREA_SHORT_CODE": "02", "AREA_NAME": "Etobicoke Centre"}, "geometry": _sq(1)},
        {"properties": {"AREA_SHORT_CODE": "01", "AREA_NAME": "Etobicoke North"}, "geometry": _sq(0)},
        {"properties": {"AREA_SHORT_CODE": "02", "AREA_NAME": "Etobicoke Centre"}, "geometry": _sq(2)},
        {"properties": {"AREA_SHORT_CODE": None}, "geometry": _sq(5)},
    ]}
    ws = wards(toronto, data)
    assert [w["code"] for w in ws] == ["1", "2"]
    assert ws[0]["name"] == "Ward 1 (Etobicoke North)"
    assert round(ws[1]["shape"].area) == 2


def test_montreal_districts_keep_their_borough():
    mtl = next(c for c in CITIES if c["key"] == "montreal")
    data = {"features": [{"properties": {"NO_DISTRICT": 92, "NOM_DISTRICT": "Claude-Ryan", "NOM_ARR": "Outremont"},
                          "geometry": _sq(0)}]}
    (w,) = wards(mtl, data)
    assert (w["code"], w["name"], w["borough"]) == ("92", "Claude-Ryan", "Outremont")
    assert ward_code(" 007 ") == "7"


def test_ward_codes_from_labels_and_names():
    assert ward_code("WARD 5") == "5" and ward_code("Ward 07") == "7"
    assert ward_code("O-day'min") == "o-day-min" and ward_code("Métis") == "metis"


def test_named_wards_keep_their_own_name():
    edm = next(c for c in CITIES if c["key"] == "edmonton")
    data = {"features": [{"properties": {"name_1": "papastew", "name_2": "papastew Ward"}, "geometry": _sq(0)}]}
    (w,) = wards(edm, data)
    assert (w["code"], w["name"]) == ("papastew", "papastew Ward")
