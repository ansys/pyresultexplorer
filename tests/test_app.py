# Copyright (C) 2026 Synopsys, Inc. and ANSYS, Inc. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import json
import logging
import time
from dataclasses import asdict, replace
from pathlib import Path
from zipfile import ZipFile

import pytest

from ansys.result_explorer.core import (
    ChartDefinition,
    ChartResult,
    Client,
    Component,
    Field,
    Filter,
    IdsScoping,
    Location,
    NamedSelectionCreate,
    NamedSelectionType,
    PlotDefinition,
    ResultExplorerError,
    ResultFieldName,
    ResultType,
    models,
)

log = logging.getLogger(__name__)


def test_app(rx):
    # build info
    app_info = rx.app_info
    assert app_info.version != ""
    assert app_info.commit_hash != ""

    # get settings
    app_settings = rx.app_settings()
    log.info(f"App settings: {app_settings}")

    # update settings
    app_settings.appearance.theme = models.AppTheme.APP_THEME_DARK
    app_settings.three_d.interaction_mode = (
        models.ThreeDInteractionMode.THREE_DINTERACTION_MODE_PRESET_3
    )
    app_settings.data_processing.chunking_strategy = models.ChunkingStrategy.CHUNKING_STRATEGY_SMALL
    app_settings.three_d.color_map = models.ThreeDColorMap.THREE_DCOLOR_MAP_VIRIDIS

    original_show_mesh_edges = app_settings.three_d.show_mesh_edges_by_default
    app_settings.three_d.show_mesh_edges_by_default = not original_show_mesh_edges
    new_settings = rx.update_app_settings(app_settings)

    assert new_settings.appearance.theme == models.AppTheme.APP_THEME_DARK
    assert (
        new_settings.three_d.interaction_mode
        == models.ThreeDInteractionMode.THREE_DINTERACTION_MODE_PRESET_3
    )
    assert (
        new_settings.data_processing.chunking_strategy
        == models.ChunkingStrategy.CHUNKING_STRATEGY_SMALL
    )
    assert new_settings.three_d.color_map == models.ThreeDColorMap.THREE_DCOLOR_MAP_VIRIDIS
    assert new_settings.three_d.show_mesh_edges_by_default == (not original_show_mesh_edges)


def test_save_session(rx, tmp_path):
    """Test save_session path handling and the ZIP session manifest."""

    # Save session to a nested path to verify makedirs
    session_path = tmp_path / "nested" / "dir" / "session.rxs"
    rx.save_session(session_path)

    assert session_path.exists()

    with ZipFile(session_path) as archive:
        data = json.loads(archive.read("manifest.json"))
    assert isinstance(data, dict)

    # Test with a Path without extension - should auto-append .rxs
    session_path_no_ext = tmp_path / "session_no_ext"
    rx.save_session(session_path_no_ext)
    expected_path = Path(str(session_path_no_ext) + ".rxs")
    assert expected_path.exists()

    with ZipFile(expected_path) as archive:
        data2 = json.loads(archive.read("manifest.json"))
    assert isinstance(data2, dict)

    # Test with a string path
    session_path_str = str(tmp_path / "from_string.rxs")
    rx.save_session(session_path_str)
    assert Path(session_path_str).exists()


@pytest.mark.parametrize("workspace_count", [None, 1, 2])
def test_save_session_with_views(
    rx: Client, rst_multiple_connections: str, tmp_path: Path, workspace_count: int | None
) -> None:
    """Test that a session with solutions, workspaces, and views is saved correctly."""

    # Create a solution
    sol = rx.create_solution(
        name="Session Test Solution",
        file_path=rst_multiple_connections,
    )

    # Create workspaces with different layouts
    ws1 = rx.create_workspace("Session WS 1", rows=2, cols=1)
    ws2 = rx.create_workspace("Session WS 2", rows=1, cols=2)

    # Assign views to viewports
    views = sol.views
    displacement_view = next((v for v in views if "Displacement" in v.name), None)
    assert displacement_view is not None

    ws1.assign_view(view=displacement_view, wait=True)

    stress_view = next((v for v in views if "Stress" in v.name), None)
    if stress_view is not None:
        ws2.assign_view(view=stress_view, wait=True)

    # Save session
    session_path = tmp_path / "full_session.rxs"
    workspace_ids = None if workspace_count is None else [ws1.id, ws2.id][:workspace_count]
    expected_count = len(rx.list_workspaces()) if workspace_count is None else workspace_count
    rx.save_session(session_path, workspace_ids=workspace_ids)

    assert session_path.exists()

    with ZipFile(session_path) as archive:
        data = json.loads(archive.read("manifest.json"))
    assert isinstance(data, dict)

    # Verify session structure
    assert "app_state" in data
    assert "result_providers" in data
    app_state = data["app_state"]
    assert "solutions" in app_state
    assert "workspaces" in app_state
    assert len(app_state["solutions"]) >= 1
    assert len(app_state["workspaces"]) == expected_count

    rx.delete_workspace(ws1)
    rx.delete_workspace(ws2)
    rx.delete_solution(sol)


@pytest.mark.parametrize(
    ("include_cached_data", "compression_level", "precision"),
    [
        (True, 0, models.GraphicsPrecision.GRAPHICS_PRECISION_FULL),
        (False, 1, models.GraphicsPrecision.GRAPHICS_PRECISION_REDUCED),
        (True, 9, models.GraphicsPrecision.GRAPHICS_PRECISION_LOW),
    ],
)
def test_open_session_round_trip(
    rx, rst_multiple_connections, tmp_path, include_cached_data, compression_level, precision
):
    """Save a session with a workspace and solution, then restore it and verify the state."""

    # delete all solutions
    for sol in rx.list_solutions():
        rx.delete_solution(sol)

    # --- build initial state ---
    sol = rx.create_solution(
        name="Round Trip Solution",
        file_path=rst_multiple_connections,
    )
    workspace_name = f"Round Trip WS - compr {compression_level} - prec {precision}"
    workspace = rx.create_workspace(workspace_name, rows=1, cols=2)
    views = sol.views
    displacement_view = next((v for v in views if "Displacement" in v.name), None)
    assert displacement_view is not None
    _ = workspace.assign_view(view=displacement_view, wait=True)

    # record what we expect to find after the round trip (IDs change on open_session)
    saved_ws_id = workspace.id
    saved_sol_name = sol.name
    saved_ws_name = workspace.name
    saved_view_name = displacement_view.name

    # --- save session ---
    session_path = tmp_path / "round_trip.rxs"
    rx.save_session(
        session_path,
        workspace_ids=[workspace.id],
        include_cached_data=include_cached_data,
        compression_level=compression_level,
        precision=precision,
    )
    assert session_path.exists()

    # --- clear state ---
    rx.delete_workspace(workspace)
    rx.delete_solution(sol)
    assert all(w.id != saved_ws_id for w in rx.list_workspaces())

    # --- restore session ---
    with pytest.raises(ValueError, match="extension"):
        rx.open_session(str(session_path).replace(".rxs", ".txt"))

    # --- restore session ---
    rx.open_session(session_path)
    time.sleep(1)  # wait for session to load

    # --- verify workspaces ---
    workspaces = rx.list_workspaces()
    restored_ws = next((w for w in workspaces if w.name == saved_ws_name), None)
    assert restored_ws is not None, f"Workspace '{saved_ws_name}' not found after open_session"
    assert len(restored_ws.viewport_ids) == 2

    # --- verify solution ---
    solutions = rx.list_solutions()
    restored_sol = next((s for s in solutions if s.name == saved_sol_name), None)
    assert restored_sol is not None, f"Solution '{saved_sol_name}' not found after open_session"

    # --- verify the viewport has the view assigned ---
    # IDs are re-generated on open_session, so match by view name instead
    restored_vps = restored_ws.viewports
    assigned_vp = next((v for v in restored_vps if v.view_id), None)
    assert assigned_vp is not None, "No viewport with an assigned view found after open_session"
    restored_view = next(
        (v for v in rx.get_solution(restored_sol.id).views if v.id == assigned_vp.view_id), None
    )
    assert restored_view is not None, "Could not resolve the assigned view"
    assert restored_view.name == saved_view_name
    assert assigned_vp.solution_id == restored_sol.id

    # --- cleanup ---
    rx.delete_workspace(restored_ws)
    rx.delete_solution(restored_sol)


def test_open_session_read_only(rx: Client, rst_multiple_connections: str, tmp_path: Path) -> None:
    solution = rx.create_solution(
        name="Read-only Session Solution", file_path=rst_multiple_connections
    )
    assert solution.read_only is False

    selection_definition = NamedSelectionCreate(
        name="Element Selection",
        type=NamedSelectionType.ELEMENT,
        solver_named_selections=[],
        bodies=[],
        node_ids=[],
        element_ids=[IdsScoping(values=[1, 2, 3])],
    )
    selection = solution.create_named_selection(selection_definition)
    definition = PlotDefinition(
        result_type=ResultType.displacement,
        location=Location.nodal,
        name="Disp",
        named_selection_id=selection.id,
        fields=[
            Field(
                ResultFieldName.displacement,
                components=[Component.X, Component.Y, Component.Z],
            )
        ],
    )
    plot = solution.create_plot(definition)
    chart_definition = ChartDefinition(
        name="Displacement Chart",
        all_sets=True,
        results=[
            ChartResult(
                result_type=ResultType.displacement,
                name="Displacement",
                location="Nodal",
                fields=definition.fields,
                filters=[Filter.max],
            )
        ],
    )
    chart = solution.create_chart(chart_definition)
    workspace = rx.create_workspace("Test Workspace", rows=1, cols=2)
    workspace.assign_view(view=plot, wait=True)
    workspace.viewports[1].set_view(chart, wait=True)

    session_path = tmp_path / "read_only.rxs"
    rx.save_session(session_path, workspace_ids=[workspace.id])

    rx.delete_workspace(workspace)
    rx.delete_solution(solution)

    time.sleep(0.5)
    rx.open_session(session_path, read_only=True)
    time.sleep(0.5)

    restored_solution = next(s for s in rx.list_solutions() if s.name == solution.name)

    assert restored_solution.read_only is True

    log.info("Restored solution: %s", restored_solution)
    restored_workspace = next(w for w in rx.list_workspaces() if w.name == workspace.name)
    original_plots = restored_solution.plots
    restored_plot = next(p for p in original_plots if p.name == definition.name)
    original_charts = restored_solution.charts
    restored_chart = next(c for c in original_charts if c.name == chart_definition.name)
    original_selections = restored_solution.named_selections
    restored_selection = next(
        ns for ns in original_selections if ns.name == selection_definition.name
    )

    with pytest.raises(ResultExplorerError, match=r"read-only"):
        restored_solution.create_plot(replace(definition, name="New Displacement"))

    with pytest.raises(ResultExplorerError, match=r"read-only"):
        restored_solution.update_plot(replace(restored_plot, name="Renamed Displacement"))

    with pytest.raises(ResultExplorerError, match=r"read-only"):
        restored_solution.create_chart(replace(chart_definition, name="New Chart"))

    with pytest.raises(ResultExplorerError, match=r"read-only"):
        restored_solution.update_chart(replace(restored_chart, name="Renamed Chart"))

    with pytest.raises(ResultExplorerError, match=r"read-only"):
        restored_solution.create_named_selection(
            replace(selection_definition, name="New Selection")
        )

    with pytest.raises(ResultExplorerError, match=r"read-only"):
        restored_solution.update_named_selection(
            replace(restored_selection, name="Renamed Selection")
        )

    unchanged_solution = rx.get_solution(restored_solution.id)
    assert unchanged_solution.plots == original_plots
    assert [asdict(c) for c in unchanged_solution.charts] == [asdict(c) for c in original_charts]
    assert [asdict(ns) for ns in unchanged_solution.named_selections] == [
        asdict(ns) for ns in original_selections
    ]

    rx.delete_workspace(restored_workspace)
    rx.delete_solution(restored_solution)

    assert not any(s.name == solution.name for s in rx.list_solutions())
    assert not any(w.name == workspace.name for w in rx.list_workspaces())


def test_snapshot_right_after_open_session(
    rx: Client,
    rst_cp_transient: str,
    tmp_path: Path,
    snapshot_settings: models.SnapshotSettings,
) -> None:
    """Take a snapshot of a restored plot viewport while its 3D scene may still be initializing.

    A snapshot requested before the 3D scene of the viewport was initialized used to be dropped
    by the web UI, so the request never returned. Restoring several views makes the scene
    initialization slower. The race depends on timing, so the session is opened several times.
    """
    solution = rx.create_solution(name="Snapshot After Open Solution", file_path=rst_cp_transient)
    workspace = rx.create_workspace("Snapshot After Open Workspace", rows=2, cols=2)
    views = [
        next(v for v in solution.plot_views if "Displacement" in v.name),
        solution.logs_view,
        next(iter(solution.chart_views)),
        solution.convergence_trackers_view,
    ]
    for viewport, view in zip(workspace.viewports, views, strict=True):
        viewport.set_view(view, wait=True)

    session_path = tmp_path / "snapshot_after_open.rxs"
    rx.save_session(session_path, workspace_ids=[workspace.id], include_cached_data=True)
    rx.delete_workspace(workspace)
    rx.delete_solution(solution)

    for _ in range(3):
        rx.open_session(session_path, read_only=True)
        restored_workspace = next(w for w in rx.list_workspaces() if w.name == workspace.name)

        image = restored_workspace.viewports[0].take_snapshot(snapshot_settings)

        assert image.startswith(b"\x89PNG")
        rx.delete_workspace(restored_workspace)
        rx.delete_solution(next(s for s in rx.list_solutions() if s.name == solution.name))
