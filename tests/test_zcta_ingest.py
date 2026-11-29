from election_atlas.ingest import zcta


def test_block_zcta_shares(tmp_path, monkeypatch):
    """A block split between two ZCTAs is shared by land area; a block wholly in one ZCTA counts fully."""
    monkeypatch.setattr(zcta, "SPLIT_DIR", tmp_path)
    (tmp_path / "34.csv").write_text(
        "340130001001000,07102,1000,1000\n"
        "340130001001001,07102,300,1000\n"
        "340130001001001,07103,700,1000\n"
        "340130001001002,07104,0,0\n")
    out = zcta._block_zctas("34")
    assert out["340130001001000"] == [("07102", 1.0)]
    assert out["340130001001001"] == [("07102", 0.3), ("07103", 0.7)]
    assert out["340130001001002"] == [("07104", 1.0)]     # water-only block: equal split
    assert zcta._block_zctas("99") == {}


def test_connecticut_blocks_move_to_current_towns_and_regions():
    """2020 CT blocks name the old counties; the town code carries over to the planning region."""
    towns = {"33620": ("us:county_subdivision:0919033620", "us:county:09190")}
    known = {"us:county:09190", "us:county_subdivision:0919033620"}
    a = {"county": "us:county:09001", "county_subdivision": "us:county_subdivision:0900133620"}
    zcta._repair_units(a, known, towns)
    assert a == {"county": "us:county:09190", "county_subdivision": "us:county_subdivision:0919033620"}
    b = {"county": "us:county:09190", "county_subdivision": "us:county_subdivision:0919033620"}
    zcta._repair_units(b, known, towns)   # already current: untouched
    assert b["county"] == "us:county:09190"
