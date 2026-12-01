"""개별 Negative Prompt의 저장·모델별 생성·기존 평가 이력 호환성을 검증합니다."""

import copy
import json
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import ValidationError

from home_server.style_projects import ProjectSettings, encode_snapshot, snapshot_hash
from test_application import create_processing_test_app
from test_style_generation import StyleComfyClient, submit_and_wait
from test_style_voting import read_selection, statistics_by_identifier


def individual_negative_settings(workflow_identifier: str = "anima") -> dict:
    """서로 다른 Negative와 빈 성분 조합을 사용하는 두 Prompt를 준비합니다."""

    return {
        "name": "개별 Negative 검증", "pipelineIdentifier": workflow_identifier,
        "width": 64, "height": 96, "steps": 3, "cfg": 3,
        "artistMaximumCount": 0, "loraMaximumCount": 0,
        "promptCases": [
            {"identifier": "cube", "name": "정육면체", "prompt": "red cube", "negativePrompt": "blurry, bad shape"},
            {"identifier": "sphere", "name": "구", "prompt": "blue sphere", "negativePrompt": "text, watermark"},
        ],
    }


def create_negative_project(client: TestClient, settings: dict) -> dict:
    """프로젝트 API를 통해 입력 검증과 저장을 함께 수행합니다."""

    response = client.post("/api/style-projects", json={"settings": settings, "operationIdentifier": uuid.uuid4().hex})
    assert response.status_code == 201, response.text
    return response.json()


def test_legacy_negative_settings_preserve_content_without_common_field() -> None:
    """기존 공통·개별 최대 길이와 줄바꿈을 보존하며 새 Schema에는 개별 값만 둡니다."""

    legacy_settings = individual_negative_settings()
    legacy_settings["negativePrompt"] = "common\nnegative"
    legacy_settings["promptCases"][1]["negativePrompt"] = ""
    original_settings = copy.deepcopy(legacy_settings)
    normalized_settings = ProjectSettings(**legacy_settings).model_dump()
    assert "negativePrompt" not in normalized_settings
    assert "negativePrompt" not in ProjectSettings.model_json_schema()["properties"]
    assert normalized_settings["promptCases"][0]["negativePrompt"] == "common\nnegative\nblurry, bad shape"
    assert normalized_settings["promptCases"][1]["negativePrompt"] == "common\nnegative"
    assert ProjectSettings(**normalized_settings).model_dump() == normalized_settings
    assert legacy_settings == original_settings
    legacy_settings["negativePrompt"] = "a" * 3000
    legacy_settings["promptCases"][0]["negativePrompt"] = "b" * 3000
    assert len(ProjectSettings(**legacy_settings).promptCases[0].negativePrompt) == 6001
    legacy_settings["negativePrompt"] = "a" * 3001
    with pytest.raises(ValidationError):
        ProjectSettings(**legacy_settings)


@pytest.mark.parametrize("workflow_identifier", ["anima", "moss_base", "moss_sft"])
def test_individual_negatives_reach_each_model_graph_and_png(tmp_path: Path, workflow_identifier: str) -> None:
    """두 Prompt의 Negative가 저장·계획·Graph·PNG Metadata까지 각각 전달됩니다."""

    fake_client = StyleComfyClient()
    application = create_processing_test_app(tmp_path, fake_client)
    server = application.state.home_server
    fake_client.output_directory = server.config.comfy_output_directory
    settings = individual_negative_settings(workflow_identifier)
    expected_negatives = [prompt_case["negativePrompt"] for prompt_case in settings["promptCases"]]
    with TestClient(application) as client:
        client.post("/api/login", json={"password": "test"}).raise_for_status()
        project = create_negative_project(client, settings)
        assert "negativePrompt" not in project["settings"]
        plan, _, results = submit_and_wait(client, project, {
            "expectedRevision": project["revision"], "operationIdentifier": uuid.uuid4().hex,
            "combinations": [{"components": []}],
        })
        assert [prompt_case["negative"] for prompt_case in plan["cases"]] == expected_negatives
        negative_input_name = "wildcard_text" if workflow_identifier == "anima" else "value"
        assert len(fake_client.submissions) == 2
        for (graph, metadata), expected_negative in zip(fake_client.submissions, expected_negatives, strict=True):
            assert graph["4"]["inputs"][negative_input_name] == expected_negative
            assert metadata["home_server_request"]["negative"] == expected_negative
        for render, expected_negative in zip(results["candidates"][0]["renders"], expected_negatives, strict=True):
            assert render["status"] == "completed"
            relative_path = render["files"][0]["path"]
            with Image.open(server.managed_path(relative_path)) as image:
                assert json.loads(image.info["home_server_request"])["negative"] == expected_negative


def test_legacy_project_save_preserves_frozen_contract_and_ratings(tmp_path: Path) -> None:
    """기존 공통 값을 개별 값으로 저장해도 평가 ID·Snapshot·Elo를 유지합니다."""

    fake_client = StyleComfyClient()
    application = create_processing_test_app(tmp_path, fake_client)
    server = application.state.home_server
    fake_client.output_directory = server.config.comfy_output_directory
    with TestClient(application) as client:
        client.post("/api/login", json={"password": "test"}).raise_for_status()
        project = create_negative_project(client, individual_negative_settings())
        legacy_settings = copy.deepcopy(project["settings"])
        legacy_settings["negativePrompt"] = "low quality"
        endpoint = f"/api/style-projects/{project['identifier']}"
        evaluation_identifier = project["evaluationIdentifier"]
        with server.database._connect() as connection:
            legacy_contract = json.loads(connection.execute(
                "SELECT contract_json FROM style_evaluation_revisions WHERE evaluation_id=?", (evaluation_identifier,),
            ).fetchone()[0])
            legacy_contract["negative_prompt"] = legacy_settings["negativePrompt"]
            connection.execute("UPDATE style_projects SET settings_json=? WHERE project_id=?",
                               (encode_snapshot(legacy_settings), project["identifier"]))
            legacy_contract_json = encode_snapshot(legacy_contract)
            legacy_condition_hash = snapshot_hash(legacy_contract)
            connection.execute("UPDATE style_evaluation_revisions SET contract_json=?,condition_hash=? WHERE evaluation_id=?",
                               (legacy_contract_json, legacy_condition_hash, evaluation_identifier))
        restored_project = client.get(endpoint).json()
        expected_negatives = ["low quality\nblurry, bad shape", "low quality\ntext, watermark"]
        assert "negativePrompt" not in restored_project["settings"]
        assert [prompt_case["negativePrompt"] for prompt_case in restored_project["settings"]["promptCases"]] == expected_negatives
        plan, _, _ = submit_and_wait(client, restored_project, {
            "expectedRevision": restored_project["revision"], "operationIdentifier": uuid.uuid4().hex,
            "combinations": [{"components": []}],
        })
        assert [prompt_case["negative"] for prompt_case in plan["cases"]] == expected_negatives
        assert [metadata["home_server_request"]["negative"] for _, metadata in fake_client.submissions] == expected_negatives
        read_selection(client, restored_project)
        with server.database._connect() as connection:
            arena = json.loads(connection.execute("SELECT state_json FROM style_voting_arenas WHERE evaluation_id=?",
                                                  (evaluation_identifier,)).fetchone()[0])
            for statistics in arena["statistics"].values():
                statistics.update(rating=10321, matches=7, wins=4, placed=True)
            connection.execute("UPDATE style_voting_arenas SET state_json=? WHERE evaluation_id=?",
                               (encode_snapshot(arena), evaluation_identifier))
        previous_statistics = statistics_by_identifier(read_selection(client, restored_project))
        save_response = client.put(endpoint, json={
            "settings": restored_project["settings"], "expectedRevision": restored_project["revision"],
            "operationIdentifier": uuid.uuid4().hex,
        })
        assert save_response.status_code == 200, save_response.text
        saved_project = save_response.json()
        assert saved_project["evaluationIdentifier"] == evaluation_identifier
        assert statistics_by_identifier(read_selection(client, saved_project)) == previous_statistics
        with server.database._connect() as connection:
            frozen_row = connection.execute("SELECT contract_json,condition_hash FROM style_evaluation_revisions WHERE evaluation_id=?",
                                            (evaluation_identifier,)).fetchone()
            assert tuple(frozen_row) == (legacy_contract_json, legacy_condition_hash)
            assert connection.execute("SELECT COUNT(*) FROM style_evaluation_revisions WHERE project_id=?",
                                      (project["identifier"],)).fetchone()[0] == 1
            stored_settings = json.loads(connection.execute("SELECT settings_json FROM style_projects WHERE project_id=?",
                                                            (project["identifier"],)).fetchone()[0])
            assert "negativePrompt" not in stored_settings
        changed_settings = copy.deepcopy(saved_project["settings"])
        changed_settings["promptCases"][1]["negativePrompt"] = ""
        changed_response = client.put(endpoint, json={
            "settings": changed_settings, "expectedRevision": saved_project["revision"],
            "operationIdentifier": uuid.uuid4().hex,
        })
        assert changed_response.status_code == 200, changed_response.text
        changed_project = changed_response.json()
        assert changed_project["evaluationIdentifier"] != evaluation_identifier
        assert changed_project["settings"]["promptCases"][1]["negativePrompt"] == ""
        assert changed_project["settings"]["promptCases"][0]["negativePrompt"] == expected_negatives[0]
        assert statistics_by_identifier(read_selection(client, saved_project)) == previous_statistics
