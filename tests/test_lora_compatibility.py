"""모델 metadata에 따른 LoRA 목록·접수·스타일 후보의 경계를 검증합니다."""

import asyncio
import io
import json
import uuid
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from home_server.comfy_client import ComfyClient, ComfyHttpError
from home_server.lora_compatibility import build_lora_catalog
from test_application import FakeComfyClient, create_processing_test_app, wait_for_job_status
from test_style_generation import StyleComfyClient
from test_submission_worker import wait_for_admission


class ClassifiedLoraClient(StyleComfyClient):
    """세 모델과 미분류 파일을 함께 제공하되 GPU에는 요청하지 않습니다."""

    def __init__(self) -> None:
        """파일명에서 모델을 유추하지 못하도록 중립적인 이름과 명시적 metadata를 준비합니다."""

        super().__init__()
        self.lora_base_models = {
            "first.safetensors": "Anima", "second.safetensors": "MOSS Image",
            "third.safetensors": "MiniMax H3", "fourth.safetensors": "Unknown",
        }
        self.complete_submissions = False

    async def list_loras(self) -> list[str]:
        """서로 다른 모델용 파일을 한 폴더에 설치한 상태를 반환합니다."""

        return list(self.lora_base_models)


def test_catalog_reads_all_metadata_pages_and_keeps_relative_paths() -> None:
    """동명 파일·경로 구분자·미분류 파일과 두 MOSS Workflow의 공통 분류를 확인합니다."""

    file_names = ["first/shared.safetensors", "second\\shared.safetensors", "motion.safetensors", "unknown.safetensors"]
    requested_pages = []

    def handle_request(request: httpx.Request) -> httpx.Response:
        """실제 LoRA Manager와 같은 페이지와 상대 폴더 metadata를 제공합니다."""

        if request.url.path == "/models/loras":
            return httpx.Response(200, json=file_names)
        assert request.url.path == "/api/lm/loras/list"
        page = int(request.url.params["page"])
        requested_pages.append(page)
        items = [{"file_path": "C:/models/first/shared.safetensors", "folder": "first", "base_model": "Anima"}]
        if page == 2:
            items = [
                {"file_path": "C:/models/second/shared.safetensors", "folder": "second", "base_model": "MOSS Image"},
                {"file_path": "C:/models/motion.safetensors", "folder": "", "base_model": "MiniMax H3"},
            ]
        return httpx.Response(200, json={"items": items, "total_pages": 2})

    async def read_catalog() -> list[dict]:
        """HTTP transport만 격리한 실제 ComfyClient로 모델 분류를 읽습니다."""

        client = ComfyClient("http://comfy.test")
        await client.client.aclose()
        client.client = httpx.AsyncClient(base_url=client.endpoint, transport=httpx.MockTransport(handle_request))
        try:
            return await client.lora_catalog()
        finally:
            await client.close()

    catalog = asyncio.run(read_catalog())
    assert requested_pages == [1, 2]
    assert [entry["name"] for entry in catalog] == file_names
    assert [entry["compatible_workflows"] for entry in catalog] == [["anima"], ["moss_base", "moss_sft"], ["minimax_h3"], []]


@pytest.mark.parametrize("metadata_status", [404, 503])
def test_unavailable_metadata_never_guesses_compatibility_from_filename(metadata_status: int) -> None:
    """Metadata 미지원·장애 시에도 파일명만으로 적용을 허용하지 않습니다."""

    def handle_request(request: httpx.Request) -> httpx.Response:
        """모델명이 들어간 파일은 존재하지만 metadata API는 사용할 수 없게 합니다."""

        if request.url.path == "/models/loras":
            return httpx.Response(200, json=["Anima-style.safetensors", "MOSS-style.safetensors"])
        return httpx.Response(metadata_status, json={"detail": "metadata unavailable"})

    async def verify_unavailable_metadata() -> None:
        """미지원 API는 미분류로 반환하고 서버 장애는 목록 조회 실패로 전달합니다."""

        client = ComfyClient("http://comfy.test")
        await client.client.aclose()
        client.client = httpx.AsyncClient(base_url=client.endpoint, transport=httpx.MockTransport(handle_request))
        try:
            if metadata_status == 404:
                catalog = await client.lora_catalog()
                assert all(entry["compatible_workflows"] == [] for entry in catalog)
            else:
                with pytest.raises(ComfyHttpError):
                    await client.lora_catalog()
        finally:
            await client.close()

    asyncio.run(verify_unavailable_metadata())


@pytest.mark.parametrize("workflow_name, file_name, accepted", [
    ("anima", "first.safetensors", True),
    ("moss_base", "second.safetensors", True),
    ("moss_sft", "second.safetensors", True),
    ("minimax_h3", "third.safetensors", True),
    ("anima", "second.safetensors", False),
    ("moss_base", "first.safetensors", False),
    ("moss_sft", "third.safetensors", False),
    ("minimax_h3", "first.safetensors", False),
    ("anima", "fourth.safetensors", False),
    ("anima", "missing.safetensors", False),
])
def test_generation_accepts_only_the_workflow_lora_family(tmp_path: Path, workflow_name: str, file_name: str, accepted: bool) -> None:
    """API로 직접 제출해도 다른 모델·미분류·누락 파일을 저장 전에 거부합니다."""

    fake_comfy = ClassifiedLoraClient()
    application = create_processing_test_app(tmp_path, fake_comfy)
    with TestClient(application) as client:
        client.post("/api/login", json={"password": "test"}).raise_for_status()
        payload = {"workflow": workflow_name, "body": {"prompt": "still_life"}, "loras": [{"name": file_name, "strength": 0.6}]}
        if workflow_name == "minimax_h3":
            image_bytes = io.BytesIO()
            Image.new("RGB", (64, 96)).save(image_bytes, format="PNG")
            upload = client.post("/api/uploads", files={"file": ("input.png", image_bytes.getvalue(), "image/png")})
            upload.raise_for_status()
            payload["upload_ids"] = [upload.json()["upload_id"]]
        response = client.post("/api/batches", json=payload)
        assert response.status_code == (200 if accepted else 422), response.text
        if accepted:
            job = wait_for_admission(client, response.json()["job_id"])
            assert job["status_counts"] == {"pending": 1}
            assert len(fake_comfy.submissions) == 1
        else:
            assert client.get("/api/jobs").json()["total"] == 0
            assert fake_comfy.submissions == []


def test_catalog_and_profiles_use_metadata_and_share_moss_family(tmp_path: Path) -> None:
    """일반 화면에 모델 분류를 제공하고 두 MOSS 모델은 같은 LoRA를 허용합니다."""

    application = create_processing_test_app(tmp_path, ClassifiedLoraClient())
    with TestClient(application) as client:
        client.post("/api/login", json={"password": "test"}).raise_for_status()
        catalog = client.get("/api/loras").json()
        assert len(catalog["files"]) == 4
        assert catalog["catalog"][1]["compatible_workflows"] == ["moss_base", "moss_sft"]
        for workflow in ("moss_base", "moss_sft"):
            response = client.post("/api/loras/profiles", json={"workflow": workflow, "name": "second.safetensors", "strength": 0.4})
            assert response.status_code == 200, response.text
        assert client.post("/api/loras/profiles", json={"workflow": "anima", "name": "second.safetensors"}).status_code == 422


def test_worker_rechecks_model_metadata_before_comfy_submission(tmp_path: Path) -> None:
    """접수 후 모델 분류가 바뀌면 GPU 제출 전에 실패 처리합니다."""

    fake_comfy = FakeComfyClient()
    catalog_read_count = 0

    async def changing_catalog() -> list[dict]:
        """접수 검사에는 Anima를, Worker 검사에는 MOSS로 변경된 metadata를 반환합니다."""

        nonlocal catalog_read_count
        catalog_read_count += 1
        base_model = "Anima" if catalog_read_count == 1 else "MOSS Image"
        return build_lora_catalog(["example.safetensors"], {"example.safetensors": {"base_model": base_model}})

    fake_comfy.lora_catalog = changing_catalog
    application = create_processing_test_app(tmp_path, fake_comfy)
    with TestClient(application) as client:
        client.post("/api/login", json={"password": "test"}).raise_for_status()
        response = client.post("/api/batches", json={"workflow": "anima", "body": {"prompt": "still_life"}, "loras": [{"name": "example.safetensors"}]})
        response.raise_for_status()
        job = wait_for_job_status(client, response.json()["job_id"], "failed")
        assert "모델이 다릅니다" in job["requests"][0]["error_message"]
        assert fake_comfy.submissions == []


def test_style_workspace_and_plans_exclude_other_model_loras(tmp_path: Path) -> None:
    """스타일 선택·설정 저장·수동·자동 계획·최종 제출에서 같은 모델 기준을 적용합니다."""

    fake_comfy = ClassifiedLoraClient()
    application = create_processing_test_app(tmp_path, fake_comfy)
    server = application.state.home_server
    with TestClient(application) as client:
        client.post("/api/login", json={"password": "test"}).raise_for_status()
        workspace = client.get("/api/style-workspace").json()
        assert [component["identifier"] for component in workspace["components"]] == ["lora:first.safetensors", "lora:second.safetensors"]
        settings = {
            "name": "Model filtering", "pipelineIdentifier": "anima", "width": 64, "height": 96,
            "promptCases": [{"identifier": "still-life", "name": "정물", "prompt": "still_life"}],
            "artistMaximumCount": 0, "loraMinimumCount": 1, "loraMaximumCount": 1,
            "componentPolicies": {"lora:second.safetensors": {"enabled": True, "minimumStrength": 0.4, "maximumStrength": 0.8}},
        }
        rejected = client.post("/api/style-projects", json={"settings": settings, "operationIdentifier": uuid.uuid4().hex})
        assert rejected.status_code == 422, rejected.text
        settings["componentPolicies"]["lora:second.safetensors"]["enabled"] = False
        settings["componentPolicies"]["lora:first.safetensors"] = {"enabled": True, "minimumStrength": 0.4, "maximumStrength": 0.8}
        created = client.post("/api/style-projects", json={"settings": settings, "operationIdentifier": uuid.uuid4().hex})
        created.raise_for_status()
        project = created.json()
        settings["componentPolicies"]["lora:second.safetensors"]["enabled"] = True
        with server.database._connect() as connection:
            connection.execute("UPDATE style_projects SET settings_json=? WHERE project_id=?", (json.dumps(settings), project["identifier"]))
        endpoint = f"/api/style-projects/{project['identifier']}"
        options = client.get(endpoint + "/generation-options").json()
        assert options["settings"]["componentPolicies"]["lora:second.safetensors"]["enabled"] is False
        manual_plan = client.post(endpoint + "/generation-plans", json={
            "expectedRevision": project["revision"], "operationIdentifier": uuid.uuid4().hex,
            "combinations": [{"components": [{"identifier": "lora:second.safetensors", "strength": 0.5}]}],
        })
        assert manual_plan.status_code == 422, manual_plan.text
        random_plan = client.post(endpoint + "/random-generation-plans", json={
            "expectedRevision": project["revision"], "operationIdentifier": uuid.uuid4().hex, "combinationCount": 1,
        })
        assert random_plan.status_code == 201, random_plan.text
        plan = random_plan.json()
        assert all(component["identifier"] == "lora:first.safetensors" for candidate in plan["candidates"] for component in candidate["components"])
        fake_comfy.lora_base_models["first.safetensors"] = "MOSS Image"
        submit = client.post(endpoint + f"/generation-plans/{plan['planIdentifier']}/submit", json={"operationIdentifier": uuid.uuid4().hex})
        assert submit.status_code == 422, submit.text
        assert fake_comfy.submissions == []
