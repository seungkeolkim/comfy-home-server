"""긴 일반 생성 Prompt의 Preset 저장·미리보기·작업 제출에서 원문 보존을 검증합니다."""

from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from test_application import FakeComfyClient, create_processing_test_app
from test_submission_worker import wait_for_admission


@pytest.mark.parametrize("workflow", ["anima", "minimax_h3"])
def test_long_generation_prompts_survive_presets_previews_and_submission(tmp_path: Path, workflow: str) -> None:
    """16,000자를 넘는 원문과 Negative가 API·SQLite·실행 Graph를 거치며 잘리지 않습니다."""

    fake_client = FakeComfyClient()
    application = create_processing_test_app(tmp_path, fake_client)
    prompt_text = "긴 장면 묘사와 캐릭터의 행동, " * 10_000
    negative_text = "undesired details, " * 10_000 if workflow == "anima" else ""
    expected_prompts = [prompt_text]
    if workflow == "anima":
        expected_prompts = [prompt_text + "cooking", prompt_text + "eating"]
    body = {"prompt": "\n-----\n".join(expected_prompts)}
    if workflow == "anima":
        body["negative"] = negative_text
    with TestClient(application) as client:
        client.post("/api/login", json={"password": "test"}).raise_for_status()
        preset_response = client.post("/api/presets", json={"workflow": workflow, "name": "긴 Prompt", "body": body})
        assert preset_response.status_code == 200, preset_response.text
        assert preset_response.json()["body"] == body
        assert client.get("/api/presets").json()[0]["body"] == body
        preview_response = client.post("/api/prompts/preview", json={"workflow": workflow, "body": body, "count": 1})
        assert preview_response.status_code == 200, preview_response.text
        assert [example["prompt"] for example in preview_response.json()["examples"]] == expected_prompts
        assert all(example["negative"] == negative_text for example in preview_response.json()["examples"])
        submission_payload = {"workflow": workflow, "body": body, "count": 1}
        if workflow == "minimax_h3":
            image_bytes = BytesIO()
            Image.new("RGB", (64, 96)).save(image_bytes, format="PNG")
            upload_response = client.post("/api/uploads", files={"file": ("input.png", image_bytes.getvalue(), "image/png")})
            upload_response.raise_for_status()
            submission_payload["upload_ids"] = [upload_response.json()["upload_id"]]
        submission_response = client.post("/api/batches", json=submission_payload)
        assert submission_response.status_code == 200, submission_response.text
        registered_jobs = submission_response.json()["jobs"]
        assert len(registered_jobs) == len(expected_prompts)
        for registered_job, expected_prompt in zip(registered_jobs, expected_prompts, strict=True):
            job = wait_for_admission(client, registered_job["job_id"])
            assert job["status_counts"] == {"pending": 1}
            job_inputs = client.get(f"/api/jobs/{job['job_id']}/inputs").json()["inputs"]
            assert job_inputs["body"]["prompt"] == expected_prompt
            assert job_inputs["body"].get("negative", "") == negative_text
            assert job["requests"][0]["result"]["prompt"] == expected_prompt
            assert job["requests"][0]["result"]["negative"] == negative_text
        assert len(fake_client.submissions) == len(expected_prompts)
        for (request_graph, metadata), expected_prompt in zip(fake_client.submissions, expected_prompts, strict=True):
            assert metadata["home_server_request"]["prompt"] == expected_prompt
            assert metadata["home_server_request"]["negative"] == negative_text
            if workflow == "anima":
                assert request_graph["3"]["inputs"]["populated_text"] == expected_prompt
                assert request_graph["4"]["inputs"]["populated_text"] == negative_text
            else:
                assert request_graph["2730"]["inputs"]["prompt"] == expected_prompt
