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


def test_nl_rows_read_the_assembly_script():
    from election_atlas.ingest.canada_officials import nl_rows, norm
    js = """var members = [
    {
        name: '<a href="/Members/YourMember/ODriscollLoyola.aspx">O\\'Driscoll, Loyola</a>',
        district: 'Ferryland',
        party: 'Progressive Conservative',
        phone: '(709) 432-2211',
        email: '<a href="mailto:MHALoyolaODriscoll@assembly.nl.ca">MHALoyolaODriscoll@assembly.nl.ca</a>'
    },
    {
        name: '<a href="/Members/YourMember/DempsterLisa.aspx">Dempster, Lisa</a>',
        district: 'Cartwright - L\\'Anse au Clair',
        party: 'Liberal',
        phone: '',
        email: ''
    }];"""
    peds = {("NL", norm("Ferryland")): "ca:ped:fer", ("NL", norm("Cartwright - L'Anse aux Clair")): "ca:ped:car"}
    rows, problems = nl_rows(js, peds, "2026-12-17")
    assert [(r["geo_id"], r["name"]) for r in rows] == [("ca:ped:fer", "Loyola O'Driscoll"), ("ca:ped:car", "Lisa Dempster")]
    assert rows[0]["contact_url"] == "mailto:MHALoyolaODriscoll@assembly.nl.ca" and rows[1]["contact_url"] == ""
    assert problems == ["NL: 2 members matched, expected 40"]
