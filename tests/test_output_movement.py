"""작업·선택 결과물 이동의 파일 경계, 부분 실패와 DB 경로 보존을 검증합니다."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from test_application import FakeComfyClient, create_processing_test_app
from test_output_catalog import add_catalog_test_request, read_history_json


def test_job_movement_includes_all_pages_current_paths_and_protected_outputs(tmp_path: Path) -> None:
    """종료 작업의 이미지·영상·이동 파일을 모두 옮기고 원래 JSON과 보호 상태를 보존합니다."""

    application = create_processing_test_app(tmp_path, FakeComfyClient())
    server = application.state.home_server
    request_id = add_catalog_test_request(server.database)
    image_paths = [f"anima/image-{image_number:03d}.png" for image_number in range(65)]
    for relative_path in image_paths:
        image_path = server.config.managed_output_directory / relative_path
        image_path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (32, 48)).save(image_path)
    (server.config.managed_output_directory / "anima/movie.mp4").write_bytes(b"video")
    server.database.complete_request(request_id, [*image_paths, "anima/movie.mp4", "anima/missing.png"])
    server.database.set_job_deletion_protection("catalog-job", True)
    original_history = read_history_json(server.database.database_path)
    with TestClient(application) as client:
        client.post("/api/login", json={"password": "test"})
        client.post("/api/outputs/sync")
        selection = client.get("/api/outputs/selection-candidates", params={"job_id": "catalog-job"}).json()
        assert len(selection["output_ids"]) == 66
        assert selection["deletable_output_ids"] == []
        assert client.post("/api/outputs/move", json={
            "source": image_paths[0], "destination_folder": "already-moved",
        }).status_code == 200
        old_preview_path = "already-moved/image-000.png"
        assert client.get(f"/api/outputs/preview/{old_preview_path}").status_code == 200
        movement_response = client.post("/api/jobs/catalog-job/outputs/move", json={"destination_folder": "archive"})
        assert movement_response.status_code == 200
        movement = movement_response.json()
        assert movement["moved_count"] == 66
        assert movement["skipped_count"] == 0
        assert movement["failures"] == []
        assert len(client.get("/api/outputs", params={"job_id": "catalog-job"}).json()["files"]) == 64
        listing = client.get("/api/outputs", params={"request_id": request_id, "page_size": 100}).json()
        assert listing["total"] == 66
        assert all(output_file["path"].startswith("archive/") and output_file["deletion_protected"] for output_file in listing["files"])
        assert (server.config.managed_output_directory / "archive/image-000.png").is_file()
        assert not (server.config.managed_output_directory / old_preview_path).exists()
        assert client.get(f"/api/outputs/preview/{old_preview_path}").status_code == 404
        assert not any(cache_key[0].name == "image-000.png" for cache_key in server.thumbnail_cache._cached_thumbnails)
        assert read_history_json(server.database.database_path) == original_history
        repeated = client.post("/api/jobs/catalog-job/outputs/move", json={"destination_folder": "archive"}).json()
        assert repeated["moved_count"] == 0
        assert repeated["skipped_count"] == 66
        assert repeated["failures"] == []
    with sqlite3.connect(server.database.database_path) as connection:
        assert connection.execute(
            "SELECT original_relative_path,relative_path,request_id,job_id FROM output_files "
            "WHERE original_relative_path=?", (image_paths[0],),
        ).fetchone() == (image_paths[0], "archive/image-000.png", request_id, "catalog-job")
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_bulk_movement_reports_partial_failures_without_overwriting_files(tmp_path: Path) -> None:
    """중복 ID·동일 폴더는 한 번 처리하고 충돌·누락·삭제된 파일의 실패만 별도 반환합니다."""

    application = create_processing_test_app(tmp_path, FakeComfyClient())
    server = application.state.home_server
    request_id = add_catalog_test_request(server.database)
    recorded_paths = ["anima/good.png", "anima/collision.png", "anima/missing.png", "anima/deleted.png", "sorted/same.png"]
    for relative_path in ["anima/good.png", "anima/collision.png", "sorted/same.png", "sorted/collision.png"]:
        output_path = server.config.managed_output_directory / relative_path
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(relative_path.encode())
    server.database.complete_request(request_id, recorded_paths)
    with sqlite3.connect(server.database.database_path) as connection:
        connection.execute("UPDATE output_files SET is_deleted=1,is_available=0 WHERE relative_path='anima/deleted.png'")
        output_ids = dict(connection.execute("SELECT relative_path,output_id FROM output_files"))
    selected_ids = [output_ids[relative_path] for relative_path in recorded_paths]
    with TestClient(application) as client:
        assert client.post("/api/outputs/move-batch", json={"output_ids": selected_ids, "destination_folder": "sorted"}).status_code == 401
        client.post("/api/login", json={"password": "test"})
        movement = client.post("/api/outputs/move-batch", json={
            "output_ids": [*selected_ids, selected_ids[0], 999999], "destination_folder": "sorted",
        }).json()
        assert movement["moved_output_ids"] == [output_ids["anima/good.png"]]
        assert movement["skipped_output_ids"] == [output_ids["sorted/same.png"]]
        assert len(movement["failures"]) == 4
        assert {failure["output_id"] for failure in movement["failures"]} == {
            output_ids["anima/collision.png"], output_ids["anima/missing.png"], output_ids["anima/deleted.png"], 999999,
        }
        assert (server.config.managed_output_directory / "sorted/collision.png").read_bytes() == b"sorted/collision.png"
        assert (server.config.managed_output_directory / "anima/collision.png").read_bytes() == b"anima/collision.png"
        assert (server.config.managed_output_directory / "sorted/good.png").read_bytes() == b"anima/good.png"
        assert server.output_catalog.is_deleted("anima/deleted.png")


@pytest.mark.parametrize("failure_mode", ["database", "filesystem"])
def test_movement_failure_preserves_original_path_and_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_mode: str) -> None:
    """DB 변경 또는 실제 이동에 실패하면 원래 파일과 catalog 경로를 유지합니다."""

    application = create_processing_test_app(tmp_path, FakeComfyClient())
    server = application.state.home_server
    request_id = add_catalog_test_request(server.database)
    image_path = server.config.managed_output_directory / "image.png"
    image_path.write_bytes(b"preserved image")
    server.database.complete_request(request_id, ["image.png"])
    output_id = server.output_catalog.list_files(1, 64)["files"][0]["output_id"]
    if failure_mode == "database":
        with sqlite3.connect(server.database.database_path) as connection:
            connection.execute(
                "CREATE TRIGGER reject_movement BEFORE UPDATE OF relative_path ON output_files "
                "BEGIN SELECT RAISE(ABORT, 'database failure'); END"
            )
    else:
        def reject_physical_movement(*arguments, **keyword_arguments) -> None:
            """파일이 열려 있어 OS가 이동을 거부하는 상황을 재현합니다."""

            raise PermissionError("image is open")

        monkeypatch.setattr("home_server.application.shutil.move", reject_physical_movement)
    with TestClient(application) as client:
        client.post("/api/login", json={"password": "test"})
        result = client.post("/api/outputs/move-batch", json={"output_ids": [output_id], "destination_folder": "sorted"}).json()
        assert result["moved_count"] == 0
        assert len(result["failures"]) == 1
        assert image_path.read_bytes() == b"preserved image"
        assert server.output_catalog.get_output_path_for_move(output_id) == "image.png"
        assert not (server.config.managed_output_directory / "sorted/image.png").exists()


def test_movement_validates_job_status_destination_ids_and_stale_paths(tmp_path: Path) -> None:
    """진행 중 작업·잘못된 목적지·ID·경합으로 바뀐 경로는 파일 이동 전에 거부합니다."""

    application = create_processing_test_app(tmp_path, FakeComfyClient())
    server = application.state.home_server
    request_id = add_catalog_test_request(server.database)
    image_path = server.config.managed_output_directory / "image.png"
    image_path.write_bytes(b"image")
    with TestClient(application) as client:
        client.post("/api/login", json={"password": "test"})
        assert client.post("/api/jobs/missing/outputs/move", json={"destination_folder": "sorted"}).status_code == 404
        assert client.post("/api/jobs/catalog-job/outputs/move", json={"destination_folder": "sorted"}).status_code == 409
        server.database.complete_request(request_id, ["image.png"])
        output_id = server.output_catalog.list_files(1, 64)["files"][0]["output_id"]
        assert client.post("/api/outputs/move-batch", json={"output_ids": [], "destination_folder": "sorted"}).status_code == 422
        assert client.post("/api/outputs/move-batch", json={"output_ids": [-1], "destination_folder": "sorted"}).status_code == 422
        assert client.post("/api/outputs/move-batch", json={"output_ids": [output_id], "destination_folder": "../outside"}).status_code == 422

        def reject_unexpected_movement() -> None:
            """현재 경로의 ID가 다르면 FS callback을 호출하지 않아야 합니다."""

            raise AssertionError("stale path must not move a file")

        with pytest.raises(ValueError, match="경로가 변경"):
            server.output_catalog.move_file("image.png", "sorted/image.png", reject_unexpected_movement, expected_output_id=output_id + 1)
        assert image_path.is_file()
        assert server.output_catalog.get_output_path_for_move(output_id) == "image.png"


def test_selected_jobs_move_all_outputs_and_preserve_history(tmp_path: Path) -> None:
    """여러 페이지의 작업·영상·보호 파일을 현재 경로에서 옮기고 이력과 분류를 유지합니다."""

    application = create_processing_test_app(tmp_path, FakeComfyClient())
    server = application.state.home_server
    output_root = server.config.managed_output_directory
    folder_identifier = server.database.job_folders.save_folder("작업 분류 유지", None)
    job_identifiers = []
    for job_number in range(12):
        job_identifier = f"selected-job-{job_number}"
        job_identifiers.append(job_identifier)
        request_identifier = add_catalog_test_request(server.database, job_identifier)
        relative_paths = [f"original/{job_identifier}-{image_number}.png" for image_number in range(6)]
        relative_paths.append(f"original/{job_identifier}.mp4")
        for relative_path in relative_paths:
            output_path = output_root / relative_path
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(relative_path.encode())
        server.database.complete_request(request_identifier, relative_paths)
    server.database.set_job_deletion_protection(job_identifiers[0], True)
    server.database.job_folders.move_jobs(job_identifiers, folder_identifier)
    outside_request_identifier = add_catalog_test_request(server.database, "outside-job")
    (output_root / "outside.png").write_bytes(b"unselected output")
    server.database.complete_request(outside_request_identifier, ["outside.png"])
    original_history = read_history_json(server.database.database_path)
    payload = {"job_ids": [*job_identifiers, job_identifiers[0]], "destination_folder": "archive"}
    with TestClient(application) as client:
        assert client.post("/api/jobs/outputs/move-batch", json=payload).status_code == 401
        client.post("/api/login", json={"password": "test"})
        assert client.post("/api/outputs/move", json={
            "source": "original/selected-job-0-0.png", "destination_folder": "previous-move",
        }).status_code == 200
        response = client.post("/api/jobs/outputs/move-batch", json=payload)
        assert response.status_code == 200
        movement = response.json()
        assert movement["completed_job_ids"] == job_identifiers
        assert movement["moved_count"] == 84
        assert movement["skipped_count"] == 0
        assert movement["job_failures"] == []
        assert movement["failures"] == []
        for job_identifier in job_identifiers:
            listing = client.get("/api/outputs", params={"job_id": job_identifier}).json()
            assert listing["total"] == 7
            assert all(output["path"].startswith("archive/") for output in listing["files"])
            assert server.database.get_job(job_identifier)["folder_id"] == folder_identifier
        assert not (output_root / "previous-move/selected-job-0-0.png").exists()
        assert (output_root / "archive/selected-job-0-0.png").read_bytes() == b"original/selected-job-0-0.png"
        assert (output_root / "outside.png").read_bytes() == b"unselected output"
        assert server.database.get_job(job_identifiers[0])["deletion_protected"]
        repeated_movement = client.post("/api/jobs/outputs/move-batch", json=payload).json()
        assert repeated_movement["moved_count"] == 0
        assert repeated_movement["skipped_count"] == 84
        assert repeated_movement["completed_job_ids"] == job_identifiers
        assert read_history_json(server.database.database_path) == original_history
    with sqlite3.connect(server.database.database_path) as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_selected_job_movement_reports_failures_and_retries_remaining_files(tmp_path: Path) -> None:
    """충돌·누락·활성·삭제된 작업은 따로 알리고 성공한 이동과 보호 파일을 보존합니다."""

    application = create_processing_test_app(tmp_path, FakeComfyClient())
    server = application.state.home_server
    output_root = server.config.managed_output_directory
    for job_identifier, relative_paths in {
        "successful-job": ["original/successful.png"],
        "partial-job": ["original/good.png", "original/collision.png", "original/missing.png", "original/deleted.png"],
        "empty-job": [],
        "style-job": ["original/style.png"],
    }.items():
        request_identifier = add_catalog_test_request(server.database, job_identifier)
        for relative_path in relative_paths:
            output_path = output_root / relative_path
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(relative_path.encode())
        server.database.complete_request(request_identifier, relative_paths)
    server.database.set_job_deletion_protection("partial-job", True)
    (output_root / "original/missing.png").unlink()
    destination_directory = output_root / "archive"
    destination_directory.mkdir()
    collision_path = destination_directory / "collision.png"
    collision_path.write_bytes(b"preserve destination")
    active_job_identifiers = []
    for request_status in ["submitting", "pending", "running", "cancelling"]:
        job_identifier = f"{request_status}-job"
        active_job_identifiers.append(job_identifier)
        request_identifier = add_catalog_test_request(server.database, job_identifier)
        server.database.update_request(request_identifier, request_status)
    with sqlite3.connect(server.database.database_path) as connection:
        connection.execute("UPDATE jobs SET origin='style' WHERE job_id='style-job'")
        connection.execute("UPDATE output_files SET is_deleted=1,is_available=0 WHERE relative_path='original/deleted.png'")
    with TestClient(application) as client:
        client.post("/api/login", json={"password": "test"})
        candidates = client.get("/api/jobs/selection-candidates", params={"include_style": True}).json()
        assert "partial-job" in candidates["movable_job_ids"]
        assert "partial-job" not in candidates["deletable_job_ids"]
        assert "style-job" not in candidates["movable_job_ids"]
        assert not set(active_job_identifiers).intersection(candidates["movable_job_ids"])
        job_identifiers = ["successful-job", "partial-job", *active_job_identifiers, "missing-job", "style-job", "empty-job"]
        movement = client.post("/api/jobs/outputs/move-batch", json={
            "job_ids": job_identifiers, "destination_folder": "archive",
        }).json()
        assert movement["completed_job_ids"] == ["successful-job", "empty-job"]
        assert movement["moved_count"] == 2
        assert {failure["job_id"] for failure in movement["job_failures"]} == {
            "partial-job", *active_job_identifiers, "missing-job", "style-job",
        }
        assert len(movement["failures"]) == 2
        assert all(failure["job_id"] == "partial-job" for failure in movement["failures"])
        assert collision_path.read_bytes() == b"preserve destination"
        assert (output_root / "original/collision.png").read_bytes() == b"original/collision.png"
        assert (output_root / "original/style.png").is_file()
        assert (output_root / "original/deleted.png").is_file()
        assert (output_root / "archive/good.png").is_file()
        collision_path.unlink()
        (output_root / "original/missing.png").write_bytes(b"restored file")
        retry = client.post("/api/jobs/outputs/move-batch", json={
            "job_ids": ["partial-job"], "destination_folder": "archive",
        }).json()
        assert retry["completed_job_ids"] == ["partial-job"]
        assert retry["moved_count"] == 2
        assert retry["skipped_count"] == 1
        assert retry["job_failures"] == []
        assert retry["failures"] == []
        assert server.database.get_job("partial-job")["deletion_protected"]


def test_selected_job_movement_rejects_invalid_input_before_moving_files(tmp_path: Path) -> None:
    """잘못된 ID 목록과 관리 폴더 밖 목적지는 첫 파일 이동 전에 거부합니다."""

    application = create_processing_test_app(tmp_path, FakeComfyClient())
    server = application.state.home_server
    request_identifier = add_catalog_test_request(server.database)
    output_path = server.config.managed_output_directory / "preserved.png"
    output_path.write_bytes(b"preserved")
    server.database.complete_request(request_identifier, ["preserved.png"])
    with TestClient(application) as client:
        client.post("/api/login", json={"password": "test"})
        for invalid_identifiers in [[], [""], ["  "], ["x" * 65], ["catalog-job"] * 10001]:
            assert client.post("/api/jobs/outputs/move-batch", json={
                "job_ids": invalid_identifiers, "destination_folder": "archive",
            }).status_code == 422
        assert client.post("/api/jobs/outputs/move-batch", json={
            "job_ids": ["catalog-job"], "destination_folder": "../outside",
        }).status_code == 422
        assert output_path.read_bytes() == b"preserved"
        assert not (server.config.managed_output_directory / "archive").exists()
