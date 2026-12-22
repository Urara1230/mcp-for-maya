"""T-02 regression tests: tool-layer JSON serialization + error passthrough.

The ExecClient executes the code scene_tools generates against the fake-bound
_mcp_scene module using the REAL helper result-capture transform — so these
tests exercise the full chain: arg serialization -> generated code ->
Maya-side module -> returned dict.
"""

from __future__ import annotations

import ast
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from maya_mcp_server.maya_mcp_helper import prepare_code_for_result_capture
from maya_mcp_server.scene_tools import (
    _caches,
    _injected_sessions,
    get_zone_geometry,
    register_scene_tools,
)
from maya_mcp_server.types import CommandResponse, OutputBuffer, ResultType


class ExecClient:
    """Fake client: runs generated code on the fake scene module."""

    def __init__(self, module):
        self.module = module
        self.calls = []

    async def execute_code(self, code, result_type=ResultType.NONE):
        self.calls.append(code)
        rt = getattr(result_type, "value", result_type)
        ctx = {"__builtins__": __builtins__, "_mcp_scene": self.module}
        if rt == "NONE":
            exec(compile(code, "<mcp>", "exec"), ctx)
            return CommandResponse(result=None, error=None)
        modified, was = prepare_code_for_result_capture(code)
        if not was:
            raise RuntimeError(f"result not capturable: {code}")
        ctx["_mcp_result"] = None
        exec(compile(modified, "<mcp>", "exec"), ctx)
        return CommandResponse(result=ctx["_mcp_result"], error=None)

    async def get_buffered_output(self):
        return OutputBuffer()

    def append_output(self, stdout, stderr):
        pass

    async def write_module(self, name, code, overwrite=False):
        return name


class ErrorClient(ExecClient):
    """Client whose Maya side raises — error must propagate, not vanish."""

    async def execute_code(self, code, result_type=ResultType.NONE):
        self.calls.append(code)
        return CommandResponse(
            result=None,
            error={
                "type": "builtins.RuntimeError",
                "message": "kaboom in maya",
                "traceback": "Traceback...\nRuntimeError: kaboom in maya",
            },
        )


@pytest.fixture
def tools(maya_env, monkeypatch):
    sys.modules["_mcp_scene"] = maya_env.module
    _injected_sessions.add("_default")
    _caches.clear()
    client = ExecClient(maya_env.module)
    manager = MagicMock()
    manager.get_client = AsyncMock(return_value=client)
    monkeypatch.setattr("maya_mcp_server.server.get_session_manager", lambda: manager)
    mock_mcp = MagicMock()
    fns = {}

    def capture(fn=None, **_kwargs):
        if fn is None:
            return lambda f: capture(f)
        fns[fn.__name__] = fn
        return fn

    mock_mcp.tool = capture
    register_scene_tools(mock_mcp)
    yield SimpleNamespace(fns=fns, client=client, manager=manager, env=maya_env)
    _injected_sessions.discard("_default")
    _caches.clear()
    sys.modules.pop("_mcp_scene", None)


# ------------------------------------------------------------
# JSON-serialized arguments (P0-2: injection surface removal)
# ------------------------------------------------------------


class TestJsonArgSerialization:
    async def test_validate_rules_via_json(self, tools):
        tools.env.scene.add_mesh("GEO_a")
        out = await tools.fns["scene_validate"](
            rules=json.dumps([{"type": "max_objects", "value": 100}]),
            format="json",
        )
        res = json.loads(out)
        assert res["passed"] is True
        code = tools.client.calls[-1]
        assert "json.loads" in code, "rules must go through JSON"
        assert "rules_escaped" not in code
        ast.parse(code)  # generated code must always be valid python

    async def test_validate_rejects_bad_json(self, tools):
        from maya_mcp_server.security import InputValidationError

        with pytest.raises(InputValidationError):
            await tools.fns["scene_validate"](rules="not json {{{")

    async def test_injection_in_measure_args_is_inert(self, tools):
        tools.env.scene.add_mesh("GEO_a", t=(5, 0, 0))
        evil = "x'); import os; os.system('echo PWNED') #"
        out = await tools.fns["scene_measure"](
            obj_a=evil, obj_b="GEO_a", mode="center", format="json"
        )
        res = json.loads(out)
        # the hostile string arrived as DATA (object doesn't exist -> error)
        assert res["obj_a"] == evil
        assert "error" in res

    async def test_quotes_in_checkpoint_name_verbatim(self, tools):
        seen = {}

        def spy(name=None, overwrite=False):
            seen["name"] = name
            return {"ok": True, "name": name}

        tools.env.module.save_checkpoint = spy
        name = 'cp "quoted" \\ ; import os'
        await tools.fns["scene_checkpoint"](name=name)
        assert seen["name"] == name

    async def test_rollback_filename_verbatim(self, tools):
        seen = {}

        def spy(filename, discard_current_state=False):
            seen["fn"] = filename
            return {"success": True, "rolled_back_to": filename}

        tools.env.module.rollback_to_checkpoint = spy
        fn = 'cp_20250101_x"); pass #.ma'
        await tools.fns["scene_rollback"](filename=fn)
        assert seen["fn"] == fn

    async def test_checkpoint_passes_overwrite_kwarg(self, tools):
        seen = {}

        def spy(name=None, overwrite=False):
            seen["name"] = name
            seen["overwrite"] = overwrite
            return {"ok": True}

        tools.env.module.save_checkpoint = spy
        await tools.fns["scene_checkpoint"](name="v1", overwrite=True)
        assert seen == {"name": "v1", "overwrite": True}

    async def test_checkpoint_default_name_is_none(self, tools):
        seen = {}

        def spy(name=None, overwrite=False):
            seen["name"] = name
            return {"ok": True}

        tools.env.module.save_checkpoint = spy
        await tools.fns["scene_checkpoint"]()
        assert seen["name"] is None, (
            "default must reach the module as None so untitled scenes can error"
        )

    async def test_rollback_passes_discard_flag(self, tools):
        seen = {}

        def spy(filename, discard_current_state=False):
            seen["filename"] = filename
            seen["discard"] = discard_current_state
            return {"success": True}

        tools.env.module.rollback_to_checkpoint = spy
        await tools.fns["scene_rollback"](filename="cp_x.ma", discard_current_state=True)
        assert seen == {"filename": "cp_x.ma", "discard": True}

    async def test_scene_assert_expectations_json(self, tools):
        tools.env.scene.add_mesh("GEO_box", t=(1, 2, 3))
        expectations = json.dumps({"GEO_box": {"position": [1, 2, 3]}})
        out = await tools.fns["scene_assert"](expectations=expectations, format="json")
        res = json.loads(out)
        assert res["passed"] is True

    async def test_scene_inspect_target_serialized(self, tools):
        tools.env.scene.add_mesh("GEO_a", t=(7, 8, 9))
        out = await tools.fns["scene_inspect"](target="GEO_a", format="json")
        res = json.loads(out)
        assert res["object"]["name"] == "GEO_a"
        assert res["object"]["position"] == [7, 8, 9]  # not just name echo
        code = tools.client.calls[-1]
        ast.parse(code)

    async def test_camera_orbit_center_json(self, tools):
        out = await tools.fns["camera_orbit"](
            center="[10, 5, 0]", radius=100, frames=24, name="CAM_orb"
        )
        res = json.loads(out)
        assert "error" not in res
        assert res["center"] == [10, 5, 0]


# ------------------------------------------------------------
# Error passthrough (P0-1: result.error must not be dropped)
# ------------------------------------------------------------


class TestErrorPassthrough:
    async def test_scene_tool_raises_on_maya_error(self, tools, monkeypatch):
        err_client = ErrorClient(tools.env.module)
        tools.manager.get_client = AsyncMock(return_value=err_client)
        from maya_mcp_server.client import MayaExecutionError

        with pytest.raises(MayaExecutionError, match="kaboom"):
            await tools.fns["scene_snapshot"](format="json")

    async def test_server_execute_code_raises_on_error(self, monkeypatch):
        from maya_mcp_server import server
        from maya_mcp_server.client import MayaExecutionError

        client = AsyncMock()
        client.execute_code.return_value = CommandResponse(
            result=None,
            error={
                "type": "builtins.ValueError",
                "message": "bad thing happened",
                "traceback": "tb",
            },
        )
        client.get_buffered_output.return_value = OutputBuffer()
        client.append_output = MagicMock()
        manager = MagicMock()
        manager.get_client = AsyncMock(return_value=client)
        monkeypatch.setattr(server, "get_session_manager", lambda: manager)

        execute_fn = getattr(server.execute_code, "fn", server.execute_code)
        with pytest.raises(MayaExecutionError, match="bad thing happened"):
            await execute_fn(code="1+1", result_type="JSON")

    async def test_server_execute_code_ok(self, monkeypatch):
        from maya_mcp_server import server

        client = AsyncMock()
        client.execute_code.return_value = CommandResponse(result={"ok": 1}, error=None)
        client.get_buffered_output.return_value = OutputBuffer()
        client.append_output = MagicMock()  # sync def (client.py:342) — not AsyncMock
        manager = MagicMock()
        manager.get_client = AsyncMock(return_value=client)
        monkeypatch.setattr(server, "get_session_manager", lambda: manager)

        execute_fn = getattr(server.execute_code, "fn", server.execute_code)
        out = await execute_fn(code='{"a":1}', result_type="JSON")
        assert out == {"ok": 1}


# ------------------------------------------------------------
# Issue #79: a registered validator reaches the scene_review MCP tool
# ------------------------------------------------------------


class TestSceneReviewCustomValidators:
    async def test_builtin_shape_and_score_when_nothing_registered(self, tools):
        tools.env.scene.add_mesh("GEO_box")
        res = json.loads(await tools.fns["scene_review"](format="json"))

        assert "custom" not in res, "the section is omitted, not empty"
        assert set(res) == {
            "checks",
            "issues",
            "score",
            "total_issues",
            "errors",
            "warnings",
            "standards",
        }
        assert res == json.loads(json.dumps(tools.env.module.scene_review()))

    async def test_registered_validator_reaches_the_tool_answer(self, tools):
        tools.env.scene.add_mesh("GEO_box")
        before = json.loads(await tools.fns["scene_review"](format="json"))

        tools.env.module.register_validator(
            "no_free_roots",
            lambda: (False, "GEO_box sits at the scene root"),
            severity="warning",
            family="studio",
        )
        res = json.loads(await tools.fns["scene_review"](format="json"))

        assert res["custom"]["issues"][0]["name"] == "no_free_roots"
        assert res["custom"]["score"] == 0.0
        for key in ("score", "errors", "warnings", "total_issues", "checks"):
            assert res[key] == before[key], f"built-in {key} moved with a validator registered"
        assert "scene_review_with_validators" in tools.client.calls[-1]

    async def test_cos_view_keeps_its_own_line(self, tools):
        tools.env.module.register_validator("harsh", lambda: False, message="rule broken")
        out = await tools.fns["scene_review"](format="cos")

        assert "CUSTOM: score=0.0/1.0 | validators=1 | failing=1 | check_error=0" in out
        assert "[ERROR] harsh: rule broken" in out

    async def test_cos_separates_a_broken_rule_from_a_violated_one(self, tools):
        tools.env.module.register_validator("broken", lambda: 1 / 0)
        tools.env.module.register_validator("violated", lambda: False)
        out = await tools.fns["scene_review"](format="cos")

        assert "failing=1 | check_error=1" in out, "one number must not mix the two"

    async def test_no_issue_row_prints_none(self, tools):
        tools.env.module.register_validator("silent", lambda: False)
        out = await tools.fns["scene_review"](format="cos")

        assert "silent: None" not in out
        assert "[ERROR] silent: silent failed" in out


# ------------------------------------------------------------
# Issue #120: the `checks` argument shape the card documents
# ------------------------------------------------------------


class TestChecksArgumentShape:
    """`checks` is a comma-separated string at the MCP boundary and a Python
    list at the Maya side; the tool splits it itself. The scene-review card
    carries the call shape and `skills/` sits outside check_doc_claims.py's
    surfaces, so nothing else pins it — this pins the behaviour the card
    describes, not the card's wording.

    Bounds, stated because a pin that cannot fail is worse than none. The spy
    reads what the generated code hands to `scene_review_with_validators`, so
    both failure modes are covered: a tool that stopped splitting hands the
    string through, and one that renamed the Maya-side entry point never calls
    the spy at all. What it does NOT cover is the card's prose — reverting the
    card to the list form leaves this green, because the ticket scopes the pin
    to the tool boundary.
    """

    async def test_two_names_reach_the_maya_side_call_as_a_list(self, tools):
        seen = {}

        def spy(checks=None):
            seen["checks"] = checks
            return {"checks": {}, "issues": [], "score": 0}

        tools.env.module.scene_review_with_validators = spy
        await tools.fns["scene_review"](checks="overlaps,conflicts", format="json")

        assert "checks" in seen, "the Maya-side entry point was never called - re-aim this pin"
        assert seen["checks"] == ["overlaps", "conflicts"]


# ------------------------------------------------------------
# Issue #176: internal zone-geometry host helper, no new MCP tool
# ------------------------------------------------------------


class TestZoneGeometryHostHelper:
    async def test_helper_reads_fresh_geometry_through_the_scene_module(self, tools):
        tools.env.scene.add_mesh("GEO_shelf_a", bbox_min=(0, 0, 0), bbox_max=(4, 2, 1), t=(0, 0, 0))

        first = await get_zone_geometry(tools.client)
        tools.env.cmds.move(10, 0, 0, "GEO_shelf_a")
        second = await get_zone_geometry(tools.client)

        assert first["zones"][0]["bbox_min"] == [0, 0, 0]
        assert second["zones"][0]["bbox_min"] == [10, 0, 0]
        assert second["zones"][0]["size"] == [4, 2, 1]
        assert "get_zone_geometry" in tools.client.calls[-1]
        assert not _caches, "geometry must not be cached by this helper"

    async def test_helper_passes_domain_errors_through(self, tools, monkeypatch):
        error = {"error": {"code": "query_failed", "message": "bbox unreadable"}}
        monkeypatch.setattr(tools.env.module, "get_zone_geometry", lambda: error)

        assert await get_zone_geometry(tools.client) == error

    async def test_helper_raises_on_maya_execution_error(self, tools):
        from maya_mcp_server.client import MayaExecutionError

        with pytest.raises(MayaExecutionError, match="kaboom"):
            await get_zone_geometry(ErrorClient(tools.env.module))

    @pytest.mark.parametrize("format", ["json", "cos"])
    async def test_default_scene_plan_bytes_do_not_use_the_helper(self, tools, monkeypatch, format):
        tools.env.scene.add_mesh("GEO_shelf_a", t=(10, 0, 0))
        tools.env.scene.add_mesh("GEO_door_a", t=(0, 0, 10))
        expected = await tools.fns["scene_plan"](format=format)

        def should_not_run():
            raise AssertionError("scene_plan's default path must not read zone geometry")

        monkeypatch.setattr(tools.env.module, "get_zone_geometry", should_not_run)
        actual = await tools.fns["scene_plan"](format=format)

        assert actual.encode("utf-8") == expected.encode("utf-8")
        assert "get_zone_geometry" not in tools.client.calls[-1]
        assert "scene_plan" in tools.client.calls[-1]


# ------------------------------------------------------------
# Issue #206: the unsaved-changes flag is reported, read fresh, never cached
# ------------------------------------------------------------


class TestSceneModifiedFlag:
    """Tool-facing contract only: the field exists, its value is right, and
    the object-list cache can never hide a later change."""

    async def test_json_flag_is_false_on_a_clean_scene(self, tools):
        tools.env.scene.add_mesh("GEO_a")
        tools.env.scene.modified = False  # a save would clear it in real Maya

        out = await tools.fns["scene_snapshot"](format="json")

        assert json.loads(out)["scene_modified"] is False

    async def test_json_flag_is_true_after_the_scene_changes(self, tools):
        tools.env.scene.modified = False
        await tools.fns["scene_snapshot"](format="json")
        tools.env.scene.modified = True

        out = await tools.fns["scene_snapshot"](format="json")

        assert json.loads(out)["scene_modified"] is True

    async def test_cos_header_writes_the_flag_in_both_states(self, tools):
        tools.env.scene.modified = False
        clean = await tools.fns["scene_snapshot"]()
        tools.env.scene.modified = True
        changed = await tools.fns["scene_snapshot"]()

        assert clean.splitlines()[0].endswith("MODIFIED=n")
        assert changed.splitlines()[0].endswith("MODIFIED=y")

    async def test_cached_object_list_does_not_hide_a_later_change(self, tools):
        tools.env.scene.add_mesh("GEO_a")
        tools.env.scene.modified = False
        await tools.fns["scene_snapshot"](format="json")  # object list now cached

        tools.env.scene.modified = True
        out = await tools.fns["scene_snapshot"](format="json")

        assert json.loads(out)["scene_modified"] is True
        graph_calls = [code for code in tools.client.calls if "get_scene_graph" in code]
        assert len(graph_calls) == 1, "the object list should still come from the cache"

    async def test_an_unreadable_flag_is_not_reported_as_clean(self, tools, monkeypatch):
        def unreadable():
            raise RuntimeError("flag unreadable")

        monkeypatch.setattr(tools.env.module, "get_scene_modified", unreadable)

        with pytest.raises(RuntimeError, match="flag unreadable"):
            await tools.fns["scene_snapshot"](format="json")

    async def test_a_payload_without_the_flag_is_not_reported_as_clean(self, tools, monkeypatch):
        monkeypatch.setattr(tools.env.module, "get_scene_modified", lambda: {})

        with pytest.raises(RuntimeError, match="unsaved-changes flag"):
            await tools.fns["scene_snapshot"](format="json")


class TestRollbackSceneModifiedBefore:
    """scene_rollback reports the state from before the scene was switched,
    and the copy written just before the switch is still a real file."""

    async def _scene_with_one_checkpoint(self, tools, tmp_path):
        """Real .ma on disk, plus a scene that has moved on since."""
        tools.env.scene.scene_path = str(tmp_path / "shot.ma")
        tools.env.scene.add_mesh("GEO_a")
        saved = json.loads(await tools.fns["scene_checkpoint"](name="v1"))
        assert "error" not in saved, saved

    async def test_clean_scene_reports_false(self, tools, tmp_path):
        await self._scene_with_one_checkpoint(tools, tmp_path)
        tools.env.scene.modified = False  # what a save would leave behind

        res = json.loads(await tools.fns["scene_rollback"](filename="cp_v1.ma"))

        assert res["success"] is True, res
        assert res["scene_modified_before"] is False

    async def test_changed_scene_reports_true_and_writes_the_copy(self, tools, tmp_path):
        await self._scene_with_one_checkpoint(tools, tmp_path)
        tools.env.scene.add_mesh("GEO_wip")

        res = json.loads(await tools.fns["scene_rollback"](filename="cp_v1.ma"))

        assert res["success"] is True, res
        assert res["scene_modified_before"] is True
        assert os.path.exists(res["safety_snapshot"]), (
            f"the copy taken before the switch must be on disk: {res['safety_snapshot']}"
        )

    async def test_the_object_cache_never_hides_a_later_change(self, tools, tmp_path):
        await self._scene_with_one_checkpoint(tools, tmp_path)
        tools.env.scene.modified = False
        await tools.fns["scene_snapshot"](format="json")  # fills the scene caches

        tools.env.scene.modified = True
        res = json.loads(await tools.fns["scene_rollback"](filename="cp_v1.ma"))

        assert res["scene_modified_before"] is True

    async def test_discard_flag_does_not_move_the_reported_state(self, tools, tmp_path):
        await self._scene_with_one_checkpoint(tools, tmp_path)
        tools.env.scene.add_mesh("GEO_wip")

        res = json.loads(
            await tools.fns["scene_rollback"](filename="cp_v1.ma", discard_current_state=True)
        )

        assert res["success"] is True, res
        assert res["scene_modified_before"] is True
        assert res["safety_snapshot"] != "skipped_by_user", (
            "discard_current_state keeps its old meaning: the save still happens"
        )
        assert "warning" in res

    async def test_an_unreadable_flag_stops_before_anything_opens(self, tools, monkeypatch):
        opened = []
        monkeypatch.setattr(
            tools.env.module,
            "rollback_to_checkpoint",
            lambda *args, **kwargs: opened.append(args) or {"success": True},
        )
        monkeypatch.setattr(tools.env.module, "get_scene_modified", lambda: {})

        with pytest.raises(RuntimeError, match="unsaved-changes flag"):
            await tools.fns["scene_rollback"](filename="cp_x.ma")

        assert opened == [], "a flag nobody could read must not be guessed at, and must stop first"


# ------------------------------------------------------------
# #271: tool payloads declare the working unit, so every length
# they report has to leave OpenMaya's internal centimetres.
# ------------------------------------------------------------


class TestToolWorkingUnitOutput:
    async def test_scene_snapshot_json_uses_working_unit(self, tools):
        scene = tools.env.scene
        scene.linear_unit = "m"
        scene.add_mesh("GEO_door", bbox_min=(-65, -110, -6), bbox_max=(65, 110, 6))
        scene.add_mesh("GEO_door_b", bbox_min=(-65, -110, -6), bbox_max=(65, 110, 6), t=(200, 0, 0))

        res = json.loads(await tools.fns["scene_snapshot"](format="json"))
        door = next(obj for obj in res["scene"]["objects"] if obj["n"] == "GEO_door")
        door_b = next(obj for obj in res["scene"]["objects"] if obj["n"] == "GEO_door_b")
        entrance = next(zone for zone in res["zones"] if zone["name"] == "entrance")

        assert res["scene"]["unit"] == "m"
        assert door["p"] == pytest.approx([0.0, 0.0, 0.0])
        assert door["b"] == pytest.approx([-0.65, -1.1, -0.06, 0.65, 1.1, 0.06])
        assert door_b["p"] == pytest.approx([2.0, 0.0, 0.0])
        assert door_b["b"] == pytest.approx([1.35, -1.1, -0.06, 2.65, 1.1, 0.06])
        assert entrance["center"] == pytest.approx([1.0, 0.0, 0.0])

    async def test_scene_inspect_json_uses_working_unit(self, tools):
        scene = tools.env.scene
        scene.linear_unit = "m"
        scene.add_mesh("GEO_door", bbox_min=(-65, -110, -6), bbox_max=(65, 110, 6))
        scene.add_mesh("GEO_other", bbox_min=(0, 0, 0), bbox_max=(10, 10, 10), t=(100, 0, 0))

        res = json.loads(
            await tools.fns["scene_inspect"](
                target="GEO_door", include_neighbors=True, format="json"
            )
        )
        obj = res["object"]

        assert obj["unit"] == "m"
        assert obj["position"] == pytest.approx([0.0, 0.0, 0.0])
        assert obj["bbox"]["min"] == pytest.approx([-0.65, -1.1, -0.06])
        assert obj["bbox"]["max"] == pytest.approx([0.65, 1.1, 0.06])
        assert obj["size"] == pytest.approx([1.3, 2.2, 0.12])
        neighbor = next(item for item in res["neighbors"] if item["name"] == "GEO_other")
        assert neighbor["distance"] == pytest.approx(1.0)

        other = json.loads(await tools.fns["scene_inspect"](target="GEO_other", format="json"))
        assert other["object"]["position"] == pytest.approx([1.0, 0.0, 0.0])

    async def test_scene_inspect_rebuilds_neighbor_distances_after_a_unit_change(self, tools):
        scene = tools.env.scene
        scene.linear_unit = "m"
        scene.add_mesh("GEO_door", bbox_min=(0, 0, 0), bbox_max=(50, 50, 50))
        scene.add_mesh("GEO_other", bbox_min=(0, 0, 0), bbox_max=(50, 50, 50), t=(100, 0, 0))

        metre = json.loads(
            await tools.fns["scene_inspect"](
                target="GEO_door", include_neighbors=True, format="json"
            )
        )
        scene.linear_unit = "cm"
        centimetre = json.loads(
            await tools.fns["scene_inspect"](
                target="GEO_door", include_neighbors=True, format="json"
            )
        )

        metre_neighbor = next(item for item in metre["neighbors"] if item["name"] == "GEO_other")
        cm_neighbor = next(item for item in centimetre["neighbors"] if item["name"] == "GEO_other")
        assert metre_neighbor["distance"] == pytest.approx(1.0)
        assert cm_neighbor["distance"] == pytest.approx(100.0)

    async def test_scene_inspect_zone_json_uses_working_unit(self, tools):
        scene = tools.env.scene
        scene.linear_unit = "m"
        scene.add_mesh("GEO_door", bbox_min=(0, 0, 0), bbox_max=(100, 100, 100), t=(200, 0, 0))

        res = json.loads(await tools.fns["scene_inspect"](target="entrance", format="json"))

        assert res["zone"]["center"] == pytest.approx([2.5, 0.5, 0.5])
        assert res["zone"]["bbox_min"] == pytest.approx([2.0, 0.0, 0.0])
        assert res["zone"]["bbox_max"] == pytest.approx([3.0, 1.0, 1.0])
        assert res["zone"]["unit"] == "m"

    async def test_scene_inspect_cos_names_a_converted_unit(self, tools):
        scene = tools.env.scene
        scene.linear_unit = "m"
        scene.add_mesh("GEO_aisle", bbox_min=(0, 0, 0), bbox_max=(100, 100, 100))

        obj_text = await tools.fns["scene_inspect"](target="GEO_aisle", include_neighbors=False)
        zone_text = await tools.fns["scene_inspect"](target="path")

        assert "UNIT=m" in obj_text
        assert "UNIT=m" in zone_text
