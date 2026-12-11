"""P1 structure: the full cube shape (levels, measure-group links, hierarchy structure),
no silent cut, and an honest record of rowsets the server would not answer."""
from mdx_mcp._xmla import XMLAError
from mdx_mcp.introspect import CubeIntrospector, render_skills, render_structure

ROWSETS = {
    "MDSCHEMA_MEASURES": [
        {"MEASURE_NAME": "Cost", "MEASURE_UNIQUE_NAME": "[Measures].[Cost]",
         "MEASUREGROUP_NAME": "Ledger", "DEFAULT_FORMAT_STRING": "Currency"},
        {"MEASURE_NAME": "Hours", "MEASURE_UNIQUE_NAME": "[Measures].[Hours]",
         "MEASUREGROUP_NAME": "Shifts"},
    ],
    "MDSCHEMA_DIMENSIONS": [
        {"DIMENSION_NAME": "Site", "DIMENSION_UNIQUE_NAME": "[Site]"},
        {"DIMENSION_NAME": "Ledger Line", "DIMENSION_UNIQUE_NAME": "[Ledger Line]"},
        {"DIMENSION_NAME": "Measures", "DIMENSION_UNIQUE_NAME": "[Measures]"},
    ],
    "MDSCHEMA_HIERARCHIES": [
        {"HIERARCHY_UNIQUE_NAME": "[Site].[Region Tree]", "DIMENSION_UNIQUE_NAME": "[Site]",
         "HIERARCHY_CAPTION": "Region Tree", "STRUCTURE": "0", "HIERARCHY_IS_VISIBLE": "true"},
        {"HIERARCHY_UNIQUE_NAME": "[Ledger Line].[Lines]", "DIMENSION_UNIQUE_NAME": "[Ledger Line]",
         "HIERARCHY_CAPTION": "Lines", "STRUCTURE": "2", "HIERARCHY_IS_VISIBLE": "true"},
    ],
    "MDSCHEMA_LEVELS": [
        {"LEVEL_UNIQUE_NAME": "[Site].[Region Tree].[Region]",
         "HIERARCHY_UNIQUE_NAME": "[Site].[Region Tree]", "LEVEL_NUMBER": "1",
         "LEVEL_CAPTION": "Region", "LEVEL_CARDINALITY": "4"},
        {"LEVEL_UNIQUE_NAME": "[Site].[Region Tree].[Plant]",
         "HIERARCHY_UNIQUE_NAME": "[Site].[Region Tree]", "LEVEL_NUMBER": "2",
         "LEVEL_CAPTION": "Plant", "LEVEL_CARDINALITY": "31"},
    ],
    "MDSCHEMA_MEASUREGROUP_DIMENSIONS": [
        {"MEASUREGROUP_NAME": "Ledger", "DIMENSION_UNIQUE_NAME": "[Site]",
         "DIMENSION_GRANULARITY": "[Site].[Plant]", "DIMENSION_PATH": ""},
        {"MEASUREGROUP_NAME": "Ledger", "DIMENSION_UNIQUE_NAME": "[Ledger Line]",
         "DIMENSION_PATH": "[Line Bridge]"},
    ],
}


class _FakeClient:
    def __init__(self, rowsets, refuse=()):
        self.rowsets, self.refuse, self.calls = rowsets, set(refuse), []

    def discover(self, rowset, restrictions=None):
        self.calls.append((rowset, restrictions))
        if rowset in self.refuse:
            raise XMLAError("rowset not supported")
        return self.rowsets.get(rowset, [])


def _intro(refuse=()):
    fake = _FakeClient(ROWSETS, refuse)
    return CubeIntrospector("http://unused", "Cat", "Plant Ledger", client=fake), fake


def test_structure_has_levels_links_and_hierarchy_shape():
    s = _intro()[0].structure()
    assert s["cube"] == "Plant Ledger"
    assert [m["unique_name"] for m in s["measures"]] == ["[Measures].[Cost]", "[Measures].[Hours]"]
    assert s["measures"][0]["measure_group"] == "Ledger"
    assert "[Measures]" not in [d["unique_name"] for d in s["dimensions"]]
    lines = next(h for h in s["hierarchies"] if h["unique_name"] == "[Ledger Line].[Lines]")
    assert lines["structure"] == "unbalanced"
    region = next(h for h in s["hierarchies"] if h["unique_name"] == "[Site].[Region Tree]")
    assert [lv["caption"] for lv in region["levels"]] == ["Region", "Plant"]
    assert region["levels"][1]["cardinality"] == 31
    indirect = [x for x in s["measure_group_dimensions"] if x["via"]]
    assert indirect == [{"measure_group": "Ledger", "dimension": "[Ledger Line]",
                         "granularity": None, "via": "[Line Bridge]"}]
    assert s["unavailable"] == []


def test_every_discover_is_restricted_to_the_cube():
    intro, fake = _intro()
    intro.structure()
    assert fake.calls and all(r == {"CUBE_NAME": "Plant Ledger"} for _, r in fake.calls)


def test_refused_rowset_is_recorded_not_hidden():
    intro, _ = _intro(refuse=("MDSCHEMA_MEASUREGROUP_DIMENSIONS",))
    s = intro.structure()
    assert s["measure_group_dimensions"] == []
    assert s["unavailable"] == ["MDSCHEMA_MEASUREGROUP_DIMENSIONS"]


def test_render_structure_lists_everything_and_flags_indirect_links():
    text = render_structure(_intro()[0].structure())
    for needle in ("[Measures].[Cost]", "group Ledger", "[Site].[Region Tree].[Plant]",
                   "31 members", "unbalanced", "[Ledger Line] via [Line Bridge]"):
        assert needle in text, needle


def test_render_skills_says_when_it_cut_a_list():
    measures = [{"MEASURE_NAME": f"M{i}"} for i in range(5)]
    text = render_skills("C", measures, [], [], cap=3)
    assert "[Measures].[M2]" in text and "[Measures].[M3]" not in text
    assert "2 more not shown" in text
