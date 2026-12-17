def test_bc_rows_match_districts_and_drop_free_mail():
    from election_atlas.ingest.canada_officials import bc_rows, norm
    peds = {("BC", norm("Vancouver-Little Mountain")): "ca:provincial_electoral_district:59-1"}
    nodes = [{"memberByMemberId": {"firstName": "Ann", "lastName": "Lee"}, "legislativeEmail": "ann@hotmail.com",
              "officePhone": None, "partyByPartyId": {"name": "Conservative Party of British Columbia"},
              "constituencyByConstituencyId": {"name": "Vancouver-Little Mountain"}},
             {"memberByMemberId": {"firstName": "Bo", "lastName": "Ng"}, "legislativeEmail": None, "officePhone": None,
              "partyByPartyId": None, "constituencyByConstituencyId": {"name": "Nowhere"}}]
    rows, problems = bc_rows(nodes, peds, "2026-12-17")
    assert [(r["geo_id"], r["name"], r["contact_url"]) for r in rows] == [
        ("ca:provincial_electoral_district:59-1", "Ann Lee", "")]
    assert any("Nowhere" in p for p in problems) and any("expected 93" in p for p in problems)
