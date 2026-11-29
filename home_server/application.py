"""Comfy Home Server의 HTTP API와 작업 실행을 제공합니다."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import random
import re
import secrets
import shutil
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager, nullcontext
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, Field, field_validator, model_validator

from .comfy_client import ComfyClient, ComfyHttpError
from .anima_prompt_sections import split_anima_prompt_sections
from .administration import AdministrationMaintenance, AdministrationStore, create_administration_router
from .configuration import AppConfig, PROJECT_DIRECTORY, load_config
from .database import Database, current_timestamp
from .image_dimension_cache import ImageDimensionCache
from .logging_setup import configure_application_logging, shutdown_application_logging
from .minimax_inputs import inspect_input_images, prepare_input_canvas, remove_input_snapshots, snapshot_input_images
from .output_catalog import OutputCatalog
from .output_directories import create_output_directory, list_output_directories, resolve_output_directory
from .output_listing import MEDIA_EXTENSIONS, VIDEO_OUTPUT_EXTENSIONS
from .output_timing import OutputTimingRecorder, measure_output_step
from .system_resources import RESOURCE_POLL_INTERVAL_SECONDS, SystemResourceMonitor
from .style_preview import create_style_preview_router
from .style_project_routes import create_style_project_router
from .style_generation import StyleGenerationService
from .submission_worker import SubmissionAttempt, SubmissionBatch, SubmissionWorker
from .background_tasks import BackgroundTaskSupervisor, complete_thread_call
from .style_voting import StyleVotingService
from .style_evolution import StyleEvolutionService
from .style_candidate_deletion import StyleCandidateDeletionService
from .style_evolution_routes import create_style_evolution_router
from .style_voting_routes import create_style_voting_router
from .output_roots import STYLE_OUTPUT_PREFIX, STYLE_OUTPUT_ROOT_NAME, resolve_managed_file
from .tag_builder import (
    MAX_SELECTED_TAGS, anima_negative_prompt, anima_prompt,
    resolve_anima_prompts, resolve_tag_text, validate_tag_selection,
)
from .tag_transfer import TagImportInput
from .thumbnail_cache import PREVIEW_IMAGE_EXTENSIONS, PREVIEW_SIZE, ThumbnailCache, ThumbnailTooLargeError
from .video_encoding import VideoEncodingError
from .video_preview_cache import VideoPreviewCache, VideoPreviewQueueFull
from .workflows import (
    WORKFLOW_OUTPUT_NAMES, load_workflows, minimax_execution_settings, prepare_anima,
    prepare_minimax, validate_minimax_loras,
)


IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
LOGGER = logging.getLogger(__name__)
CANCEL_CONFIRMATION_SECONDS = 15
MISSING_REQUEST_GRACE_SECONDS = 30
IMAGE_DIMENSION_CACHE = ImageDimensionCache()


class VideoPreviewInput(BaseModel):
    """명시적 재시도와 일반 미리보기 접수를 구분합니다."""

    retry: bool = False


def image_dimensions(image_path: Path) -> tuple[int, int] | None:
    """이미지 전체를 디코딩하지 않고 표시 방향에 맞는 크기를 읽습니다."""

    try:
        with Image.open(image_path) as source_image:
            width, height = source_image.size
            if source_image.getexif().get(274) in {5, 6, 7, 8}:
                width, height = height, width
            return width, height
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
        return None


def cached_image_dimensions(image_path: Path) -> tuple[int, int] | None:
    """stat 없이 실제 이미지 크기를 시간 만료 없는 경로별 LRU Cache로 재사용합니다."""

    return IMAGE_DIMENSION_CACHE.get_dimensions(image_path, image_dimensions)


def selected_tag_definitions(
    database: Database, selected_tag_ids: list[str], prompt_text: str, negative_text: str = "",
) -> list[dict[str, Any]]:
    """그룹의 현재 참조 태그를 선택 항목에 복사하여 제출 시점의 정의를 검증합니다."""

    if len(selected_tag_ids) != len(set(selected_tag_ids)):
        raise ValueError("같은 태그 항목을 중복 선택할 수 없습니다.")
    if len(selected_tag_ids) > MAX_SELECTED_TAGS:
        raise ValueError(f"태그 항목은 최대 {MAX_SELECTED_TAGS}개 선택할 수 있습니다.")
    definitions = database.get_selected_tag_definitions(selected_tag_ids)
    available_tags = {definition["tag_id"]: definition for definition in definitions}
    missing_tag_ids = [tag_id for tag_id in selected_tag_ids if tag_id not in available_tags]
    if missing_tag_ids:
        raise ValueError("삭제되거나 찾을 수 없는 태그 항목이 선택되었습니다. 목록을 새로고침해 주세요.")
    selected_tags = [available_tags[tag_id] for tag_id in selected_tag_ids]
    validate_tag_selection("\n".join([prompt_text, negative_text]), selected_tags)
    return selected_tags


def selected_anima_prompt_section_tags(
    database: Database, selected_tag_ids: list[str], prompt_sections: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """태그 후보를 한 번 복사하고 모든 Prompt와 공통 Negative의 참조를 검증합니다."""

    selected_tags = selected_tag_definitions(database, selected_tag_ids, "")
    for section_index, section_body in enumerate(prompt_sections, start=1):
        try:
            validate_tag_selection("\n".join([section_body["prompt"], section_body.get("negative", "")]), selected_tags)
        except ValueError as exception:
            raise ValueError(f"Prompt {section_index}: {exception}") from exception
    return selected_tags


def minimax_prompt_template(body: dict[str, Any]) -> str:
    """태그 치환 전 MiniMax Prompt의 타입과 필수 입력 여부를 검사하고 원문을 반환합니다."""

    prompt_text = body.get("prompt")
    if not isinstance(prompt_text, str) or not prompt_text.strip():
        raise ValueError("MiniMax Prompt를 입력해 주세요.")
    return prompt_text


class LoginInput(BaseModel):
    """로그인 비밀번호를 검증할 요청 형식입니다."""

    password: str


class PresetInput(BaseModel):
    """버전으로 저장할 Prompt preset입니다."""

    preset_id: str | None = None
    name: str = Field(min_length=1, max_length=120)
    workflow: str
    body: dict[str, Any]


class PreviewInput(BaseModel):
    """Prompt 확장 미리보기 요청입니다."""

    workflow: str = "anima"
    body: dict[str, Any]
    selected_tag_ids: list[str] = Field(default_factory=list)
    count: int = Field(default=5, ge=1, le=20)


def normalize_job_description(value: str) -> str:
    """생성·수정에서 같은 한 줄 설명과 앞뒤 공백 정리 규칙을 적용합니다."""

    if "\n" in value or "\r" in value:
        raise ValueError("작업 설명은 한 줄로 입력해 주세요.")
    return value.strip()


class BatchInput(BaseModel):
    """ComfyUI에 제출할 Batch의 공통 옵션입니다."""

    workflow: str
    description: str = Field(default="", max_length=200)
    folder_id: str | None = Field(default=None, min_length=1, max_length=64)
    body: dict[str, Any]
    selected_tag_ids: list[str] = Field(default_factory=list)
    count: int = Field(default=1, ge=1, le=100)
    settings: dict[str, Any] = Field(default_factory=dict)
    loras: list[dict[str, Any]] = Field(default_factory=list)
    prompt_preset_id: str | None = Field(default=None, max_length=64)
    lora_preset_id: str | None = Field(default=None, max_length=64)
    lora_preset_name: str | None = Field(default=None, max_length=120)
    upload_ids: list[str] = Field(default_factory=list)
    output_ids: list[int] = Field(default_factory=list, max_length=100)
    input_scope: Literal["single", "folder", "job"] | None = None
    input_directory: str | None = None
    input_job_id: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def validate_job_input(self) -> BatchInput:
        """작업 입력 출처를 MiniMax 서버 이미지 선택과 함께 명시적으로 전달하게 합니다."""

        if self.input_scope == "job":
            if self.workflow != "minimax_h3" or not self.input_job_id or not self.output_ids or self.upload_ids:
                raise ValueError("작업 결과 입력에는 원본 작업과 서버 이미지 1~100장을 선택해 주세요.")
        elif self.input_job_id is not None:
            raise ValueError("작업 결과 선택에서만 원본 작업을 지정할 수 있습니다.")
        return self

    @field_validator("description")
    @classmethod
    def validate_description(cls, value: str) -> str:
        """작업 설명의 공백을 정리하고 여러 줄 입력을 거부합니다."""

        return normalize_job_description(value)


class JobDescriptionInput(BaseModel):
    """이미 제출된 작업의 표시용 설명만 수정합니다."""

    description: str = Field(max_length=200)

    @field_validator("description")
    @classmethod
    def validate_description(cls, value: str) -> str:
        """작업 생성과 같은 설명 검증을 재사용합니다."""

        return normalize_job_description(value)


class FavoriteBatchInput(BatchInput):
    """즐겨찾기 한 요청을 확정 입력 또는 보관된 원본 후보로 다시 제출합니다."""

    restore_mode: Literal["exact", "source"] = "exact"


class JobFolderInput(BaseModel):
    """작업 분류 분류의 이름과 부모를 입력받습니다."""

    name: str = Field(min_length=1, max_length=80)
    parent_id: str | None = Field(default=None, min_length=1, max_length=64)


class JobFolderAssignmentInput(BaseModel):
    """선택한 작업들을 한 분류 또는 미분류로 이동합니다."""

    job_ids: list[str] = Field(min_length=1, max_length=10000)
    folder_id: str | None = Field(default=None, min_length=1, max_length=64)


class InputImageInspection(BaseModel):
    """실제 해상도를 확인할 서버 이미지 ID를 제한합니다."""

    output_ids: list[int] = Field(min_length=1, max_length=100)
    input_job_id: str | None = Field(default=None, min_length=1, max_length=64)


class JobProtectionInput(BaseModel):
    """상위 작업의 삭제 보호 설정입니다."""

    deletion_protected: bool


class TagGroupInput(BaseModel):
    """태그 그룹의 공통 참조 태그와 표시 설정을 검증합니다."""

    name: str = Field(min_length=1, max_length=120)
    tag_key: str = Field(pattern=r"^[A-Z][A-Z0-9_]*$", max_length=64)
    default_expanded: bool = True

    @field_validator("name")
    @classmethod
    def trim_group_name(cls, value: str) -> str:
        """그룹 이름 바깥 공백을 제거하고 빈 이름을 거부합니다."""

        normalized = value.strip()
        if not normalized:
            raise ValueError("그룹 이름을 입력해 주세요.")
        return normalized


class TagEntryInput(BaseModel):
    """참조 태그의 선택지와 치환할 본문을 검증합니다."""

    group_id: str
    name: str = Field(min_length=1, max_length=120)
    content: str = Field(min_length=1, max_length=8000)
    weight: float = Field(default=1, gt=0, allow_inf_nan=False)

    @field_validator("name", "content")
    @classmethod
    def trim_tag_text(cls, value: str) -> str:
        """태그 이름과 본문의 바깥 공백을 정리합니다."""

        normalized = value.strip()
        if not normalized:
            raise ValueError("태그 이름과 본문을 입력해 주세요.")
        return normalized


class MoveInput(BaseModel):
    """관리 폴더 안에서 파일을 이동할 요청입니다."""

    source: str
    destination_folder: str


class MoveDestinationInput(BaseModel):
    """여러 결과물을 이동할 관리 폴더 안의 목적지를 검증합니다."""

    destination_folder: str


class DirectoryCreationInput(BaseModel):
    """결과물 루트 기준 부모 경로와 새 폴더 이름 하나를 전달받습니다."""

    parent_path: str
    name: str = Field(min_length=1, max_length=255)


class BulkMoveInput(MoveDestinationInput):
    """다중 이동할 결과물 ID를 전달받고 비어 있거나 잘못된 ID를 거부합니다."""

    output_ids: list[int] = Field(min_length=1, max_length=10000)

    @field_validator("output_ids")
    @classmethod
    def validate_output_ids(cls, output_ids: list[int]) -> list[int]:
        """양수 ID만 허용하고 중복 선택은 입력 순서를 유지하여 한 번만 이동합니다."""

        if any(output_id <= 0 for output_id in output_ids):
            raise ValueError("결과물 ID는 양수여야 합니다.")
        return list(dict.fromkeys(output_ids))


class BulkJobOutputMoveInput(MoveDestinationInput):
    """여러 작업의 현재 결과물을 같은 폴더로 이동할 작업 ID를 검증합니다."""

    job_ids: list[str] = Field(min_length=1, max_length=10000)

    @field_validator("job_ids")
    @classmethod
    def validate_job_identifiers(cls, job_identifiers: list[str]) -> list[str]:
        """빈 작업 ID와 과도한 길이를 거부하고 중복 작업은 한 번만 처리합니다."""

        for job_identifier in job_identifiers:
            if not job_identifier.strip() or len(job_identifier) > 64:
                raise ValueError("작업 ID는 1~64자로 입력해 주세요.")
        return list(dict.fromkeys(job_identifiers))


class LoraProfileInput(BaseModel):
    """Workflow별 LoRA 기본 강도 설정입니다."""

    name: str
    workflow: str
    strength: float = 1
    clip_strength: float = 1
    video_strength: float = 1
    audio_strength: float = 1

    @model_validator(mode="after")
    def validate_modality_weights(self) -> LoraProfileInput:
        """MiniMax의 개별 기본값도 실제 loader의 weight 범위 안에서 저장합니다."""

        if self.workflow == "minimax_h3":
            validate_minimax_loras([self.model_dump()])
        return self


class LoraPresetSelectionInput(BaseModel):
    """조합에 포함할 LoRA 파일과 유한한 강도 값을 검증합니다."""

    name: str = Field(min_length=1, max_length=1024)
    strength: float = Field(default=1, allow_inf_nan=False)
    clip_strength: float = Field(default=1, allow_inf_nan=False)
    video_strength: float = Field(default=1, allow_inf_nan=False)
    audio_strength: float = Field(default=1, allow_inf_nan=False)

    @field_validator("name", mode="before")
    @classmethod
    def trim_file_name(cls, value: Any) -> Any:
        """파일명의 바깥 공백을 제거해 빈 이름을 거부합니다."""

        return value.strip() if isinstance(value, str) else value


class LoraPresetInput(BaseModel):
    """Workflow별 LoRA 조합 preset의 이름과 구성 항목을 검증합니다."""

    name: str = Field(min_length=1, max_length=120)
    workflow: Literal["anima", "minimax_h3"]
    loras: list[LoraPresetSelectionInput] = Field(min_length=1, max_length=100)

    @field_validator("name", mode="before")
    @classmethod
    def trim_preset_name(cls, value: Any) -> Any:
        """Preset 이름의 바깥 공백을 제거해 빈 이름을 거부합니다."""

        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def validate_combination(self) -> LoraPresetInput:
        """중복 파일과 MiniMax의 LoRA 개수 제한을 검증합니다."""

        selected_names = set()
        for selected_lora in self.loras:
            if selected_lora.name in selected_names:
                raise ValueError("같은 LoRA를 한 조합에 중복 저장할 수 없습니다.")
            selected_names.add(selected_lora.name)
        if self.workflow == "minimax_h3":
            validate_minimax_loras([selected_lora.model_dump() for selected_lora in self.loras])
        return self

    def selected_loras_snapshot(self) -> list[dict[str, Any]]:
        """해당 workflow에서 사용하는 강도만 저장할 snapshot으로 반환합니다."""

        included_fields = {"name", "strength"}
        if self.workflow == "anima":
            included_fields.add("clip_strength")
        else:
            included_fields.update({"video_strength", "audio_strength"})
        return [selected_lora.model_dump(include=included_fields) for selected_lora in self.loras]


class HomeServer:
    """설정, DB, 세션, ComfyUI 연결을 묶습니다."""

    def __init__(self, config: AppConfig) -> None:
        """프로젝트 내부 runtime과 관리 output 폴더를 준비합니다."""

        self.config = config
        self.thumbnail_cache = ThumbnailCache(config.thumbnail_cache_max_entries)
        config.runtime_directory.mkdir(parents=True, exist_ok=True)
        config.managed_output_directory.mkdir(parents=True, exist_ok=True)
        self.upload_directory = config.runtime_directory / "uploads"
        self.upload_directory.mkdir(parents=True, exist_ok=True)
        for stale_upload in self.upload_directory.iterdir():
            if stale_upload.is_file() and time.time() - stale_upload.stat().st_mtime > 24 * 3600:
                stale_upload.unlink()
        self.database = Database(config.runtime_directory / "home_server.sqlite3")
        self.administration = AdministrationStore(self.database.database_path)
        self.administration_maintenance = AdministrationMaintenance()
        self.output_catalog = OutputCatalog(self.database.database_path)
        self.style_output_directory = config.style_output_directory
        self.style_output_directory.mkdir(parents=True, exist_ok=True)
        self.style_generation = StyleGenerationService(self)
        self.style_voting = StyleVotingService(self)
        self.style_evolution = StyleEvolutionService(self)
        self.style_evolution.migrate_pending_placements()
        self.style_candidate_deletion = StyleCandidateDeletionService(self)
        self.style_generation.recover_renames()
        self.output_catalog.synchronize(config.managed_output_directory, self.style_output_directory)
        self.video_previews = VideoPreviewCache(config, self.output_catalog)
        self.comfy = ComfyClient(config.comfy_endpoint)
        self.system_resources = SystemResourceMonitor()
        self.sessions: dict[str, float] = {}
        self.login_failures: dict[str, list[float]] = {}
        self.comfy_queue_available: bool | None = None
        self.background_tasks = BackgroundTaskSupervisor()
        self.submission_worker = SubmissionWorker(self)
        self.request_refresh_lock = asyncio.Lock()
        self.missing_request_since: dict[str, float] = {}
        self.cancellation_retry_after: dict[str, float] = {}
        self.cancellation_wakeup = asyncio.Event()
        self.background_tasks.register("comfy-submission-worker", "ComfyUI 작업 제출", self.submission_worker.run)
        self.background_tasks.register("request-monitor", "작업 상태 확인", self.monitor_requests)
        self.background_tasks.register("cancellation-monitor", "취소 요청 전달", self.monitor_cancellations)
        self.background_tasks.register("resource-monitor", "시스템 리소스 수집", self.monitor_system_resources, timeout_seconds=15)
        self._mark_interrupted_submissions()
        self.style_candidate_deletion.recover_pending_deletions()

    async def monitor_requests(self) -> None:
        """공통 Supervisor에서 작업 상태 감시를 실행합니다."""

        await _monitor_requests(self)

    async def monitor_cancellations(self) -> None:
        """공통 Supervisor에서 취소 전달 감시를 실행합니다."""

        await _monitor_cancellations(self)

    async def monitor_system_resources(self) -> None:
        """공통 Supervisor에서 시스템 리소스 수집을 실행합니다."""

        await _monitor_system_resources(self)

    def record_comfy_connection(self, connected: bool, error_type: str | None = None) -> None:
        """ComfyUI 연결 상태가 바뀔 때만 로그를 남깁니다."""

        if self.comfy_queue_available == connected:
            return
        self.comfy_queue_available = connected
        if connected:
            LOGGER.info("ComfyUI 연결 확인")
        else:
            LOGGER.warning("ComfyUI 연결 실패: error_type=%s", error_type)

    def ensure_restore_idle(self) -> None:
        """진행 중인 생성이나 제출 Task가 있으면 DB 복원을 거절합니다."""

        if self.submission_worker.busy or self.database.list_active_requests(limit=1):
            raise RuntimeError("진행 중인 생성·제출·취소 작업이 있어 복원할 수 없습니다. 작업 종료 후 다시 시도해 주세요.")

    def _mark_interrupted_submissions(self) -> None:
        """이전 실행에서 제출되지 못한 작업을 자동 재실행 없이 표시합니다."""

        for request in self.database.list_active_requests():
            if request["status"] == "submitting":
                self.database.update_request(request["request_id"], "stopped", "앱 재시작으로 제출 여부를 확인하지 못했습니다.")
            elif request["status"] == "cancelling" and not request["prompt_id"]:
                self.database.update_request(
                    request["request_id"], "stopped", "앱 재시작으로 제출 중 취소 요청의 접수 여부를 확인하지 못했습니다.",
                )

    def managed_path(self, relative_path: str, must_exist: bool = False) -> Path:
        """관리 output 밖으로 나가는 경로와 symlink를 거부합니다."""

        normalized = relative_path.replace("\\", "/").strip("/")
        if normalized == STYLE_OUTPUT_ROOT_NAME:
            return self.style_output_directory
        return resolve_managed_file(self.config.managed_output_directory, self.style_output_directory, normalized, must_exist)

    def expected_managed_path(self, relative_path: str) -> Path:
        """검증한 상대 경로의 링크 해석 전 위치를 삭제·이동 경계 검사에 제공합니다."""

        if relative_path.startswith(STYLE_OUTPUT_PREFIX):
            return self.style_output_directory / relative_path[len(STYLE_OUTPUT_PREFIX):]
        return self.config.managed_output_directory / relative_path



def move_managed_output(
    server: HomeServer, source_relative_path: str, destination_folder: str,
    expected_output_id: int | None = None,
) -> dict[str, Any]:
    """단건·작업·다중 이동에 공통으로 파일 경계와 충돌을 검사하고 FS·DB 경로를 변경합니다."""

    if source_relative_path.startswith(STYLE_OUTPUT_PREFIX) or destination_folder.startswith(STYLE_OUTPUT_ROOT_NAME):
        raise HTTPException(422, "스타일 구성 이미지의 출력 폴더는 이동할 수 없습니다.")
    try:
        source_path = server.managed_path(source_relative_path, must_exist=True)
        destination_directory = resolve_output_directory(server.config.managed_output_directory, destination_folder, must_exist=False)
    except (ValueError, FileNotFoundError) as exception:
        raise HTTPException(422, str(exception)) from exception
    except OSError as exception:
        raise HTTPException(409, "결과물 또는 목적지 폴더에 접근할 수 없습니다.") from exception
    normalized_source = source_relative_path.replace("\\", "/")
    if source_path != server.config.managed_output_directory / normalized_source:
        raise HTTPException(422, "symlink 경로의 결과물은 이동할 수 없습니다.")
    if not source_path.is_file() or source_path.suffix.lower() not in MEDIA_EXTENSIONS:
        raise HTTPException(422, "이동할 결과물 파일이 아닙니다.")
    destination_path = destination_directory / source_path.name
    source_relative_path = source_path.relative_to(server.config.managed_output_directory).as_posix()
    destination_relative_path = destination_path.relative_to(server.config.managed_output_directory).as_posix()
    file_was_moved = False

    def move_physical_output() -> None:
        """DB 잠금 안에서 목적지 충돌을 다시 확인하고 실제 파일을 이동합니다."""

        nonlocal file_was_moved
        resolve_output_directory(server.config.managed_output_directory, destination_folder, must_exist=False)
        if destination_path.exists():
            raise HTTPException(409, "목적지에 같은 이름의 파일이 있습니다.")
        destination_directory.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source_path), str(destination_path))
        file_was_moved = True

    try:
        server.output_catalog.move_file(
            source_relative_path, destination_relative_path, move_physical_output,
            expected_output_id=expected_output_id,
        )
    except sqlite3.Error as exception:
        if file_was_moved:
            shutil.move(str(destination_path), str(source_path))
        raise HTTPException(409, "결과물 경로를 DB에 반영하지 못했습니다.") from exception
    except (OSError, ValueError) as exception:
        raise HTTPException(409, f"파일을 이동할 수 없습니다: {exception}") from exception
    if file_was_moved:
        for changed_path in (source_path, destination_path):
            IMAGE_DIMENSION_CACHE.invalidate(changed_path)
            server.thumbnail_cache.invalidate(changed_path)
    LOGGER.info("결과물 이동: source=%s destination=%s moved=%s", source_relative_path, destination_relative_path, file_was_moved)
    return {"path": destination_relative_path, "moved": file_was_moved}


def validate_output_move_destination(server: HomeServer, destination_folder: str) -> None:
    """파일 이동을 시작하기 전에 목적지의 관리 폴더 경계와 접근 가능 여부를 검사합니다."""

    try:
        resolve_output_directory(server.config.managed_output_directory, destination_folder, must_exist=False)
    except ValueError as exception:
        raise HTTPException(422, str(exception)) from exception
    except OSError as exception:
        raise HTTPException(409, "목적지 폴더에 접근할 수 없습니다.") from exception


def move_recorded_outputs(server: HomeServer, output_ids: list[int], destination_folder: str) -> dict[str, Any]:
    """결과물별로 현재 경로에서 이동하고 충돌·누락 등 일부 실패를 성공한 이동과 구분합니다."""

    validate_output_move_destination(server, destination_folder)
    if server.output_catalog.contains_style_outputs(output_ids):
        raise HTTPException(422, "스타일 구성 이미지가 포함된 일괄 이동은 수행할 수 없습니다.")
    moved_output_ids = []
    skipped_output_ids = []
    failures = []
    for output_id in output_ids:
        try:
            source_relative_path = server.output_catalog.get_output_path_for_move(output_id)
            movement = move_managed_output(server, source_relative_path, destination_folder, output_id)
            if movement["moved"]:
                moved_output_ids.append(output_id)
            else:
                skipped_output_ids.append(output_id)
        except (LookupError, ValueError) as exception:
            failures.append({"output_id": output_id, "detail": str(exception)})
        except HTTPException as exception:
            failures.append({"output_id": output_id, "detail": exception.detail})
        except sqlite3.Error:
            LOGGER.exception("결과물 이동 DB 조회 실패: output_id=%s", output_id)
            failures.append({"output_id": output_id, "detail": "결과물의 현재 경로를 DB에서 읽지 못했습니다."})
    return {
        "moved_count": len(moved_output_ids), "skipped_count": len(skipped_output_ids),
        "moved_output_ids": moved_output_ids, "skipped_output_ids": skipped_output_ids, "failures": failures,
    }


def move_recorded_job_outputs(server: HomeServer, job_identifiers: list[str], destination_folder: str) -> dict[str, Any]:
    """종료된 작업별 결과물을 이동하고 재시도할 작업과 파일 실패를 함께 반환합니다."""

    validate_output_move_destination(server, destination_folder)
    moved_output_ids = []
    skipped_output_ids = []
    completed_job_ids = []
    job_failures = []
    output_failures = []
    for job_identifier in job_identifiers:
        try:
            output_identifiers = server.output_catalog.list_job_output_ids_for_move(job_identifier)
            movement = move_recorded_outputs(server, output_identifiers, destination_folder)
        except (LookupError, ValueError) as exception:
            job_failures.append({"job_id": job_identifier, "detail": str(exception)})
            continue
        except HTTPException as exception:
            job_failures.append({"job_id": job_identifier, "detail": exception.detail})
            continue
        except sqlite3.Error:
            LOGGER.exception("작업 결과물 이동 DB 조회 실패: job_id=%s", job_identifier)
            job_failures.append({"job_id": job_identifier, "detail": "작업의 결과물을 DB에서 읽지 못했습니다."})
            continue
        moved_output_ids.extend(movement["moved_output_ids"])
        skipped_output_ids.extend(movement["skipped_output_ids"])
        if movement["failures"]:
            job_failures.append({"job_id": job_identifier, "detail": movement["failures"][0]["detail"]})
            for output_failure in movement["failures"]:
                output_failures.append({**output_failure, "job_id": job_identifier})
        else:
            completed_job_ids.append(job_identifier)
    return {
        "moved_count": len(moved_output_ids), "skipped_count": len(skipped_output_ids),
        "moved_output_ids": moved_output_ids, "skipped_output_ids": skipped_output_ids,
        "completed_job_ids": completed_job_ids, "job_failures": job_failures, "failures": output_failures,
    }


def prepare_batch_requests(
    server: HomeServer, payload: BatchInput, selected_tags: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """입력 이미지를 확인하고 아직 DB에 저장하지 않은 요청과 임시 Snapshot을 구성합니다."""

    upload_ids = payload.upload_ids if payload.workflow == "minimax_h3" else [None] * payload.count
    if len(upload_ids) > 100:
        raise HTTPException(422, "한 Batch의 요청은 최대 100개입니다.")
    for upload_id in payload.upload_ids:
        if not any(server.upload_directory.glob(f"{upload_id}.*")):
            raise HTTPException(422, f"업로드 파일이 없습니다: {upload_id}")

    image_snapshots = []
    try:
        request_settings = dict(payload.settings)
        if payload.output_ids:
            image_snapshots = snapshot_input_images(
                server.config.managed_output_directory, server.output_catalog, server.upload_directory,
                payload.output_ids, payload.input_scope, payload.input_directory, payload.input_job_id,
            )
            upload_ids = [image_record["upload_id"] for image_record in image_snapshots]
            reference_image = image_snapshots[0]
            request_settings.update({
                "input_scope": payload.input_scope, "input_directory": payload.input_directory,
                "resolution_reference": {key: reference_image[key] for key in ("output_id", "path", "width", "height")},
                "resize_policy": "fit_pad",
            })
            if payload.input_scope == "job":
                request_settings["input_job_id"] = payload.input_job_id
                request_settings["input_output_ids"] = [image_record["output_id"] for image_record in image_snapshots]
            resolution_mode = request_settings.get("resolution_mode", "automatic")
            if resolution_mode not in {"automatic", "manual"}:
                raise ValueError("해상도 설정은 자동 또는 직접 입력이어야 합니다.")
            request_settings["resolution_mode"] = resolution_mode
            if resolution_mode == "automatic":
                request_settings.update({"width": reference_image["width"], "height": reference_image["height"]})
        if payload.workflow == "anima":
            request_settings.pop("batch_size", None)
        else:
            minimax_execution_settings(request_settings)
        job_id = uuid.uuid4().hex[:12]
        submitted_requests = []
        for image_index, upload_id in enumerate(upload_ids):
            request_id = uuid.uuid4().hex[:12]
            output_stem = f"{server.config.managed_output_directory.name}/{payload.workflow}/{WORKFLOW_OUTPUT_NAMES[payload.workflow]}"
            initial_result = {}
            if image_snapshots:
                initial_result["source_image"] = {
                    key: image_snapshots[image_index][key] for key in ("output_id", "path", "name", "width", "height")
                }
                if payload.input_scope == "job":
                    initial_result["source_image"]["job_id"] = payload.input_job_id
            request = {
                "request_id": request_id, "job_id": job_id, "workflow": payload.workflow,
                "status": "submitting", "output_stem": output_stem,
                "detail": {"upload_id": upload_id, "body": payload.body, "selected_tags": selected_tags,
                           "settings": request_settings, "loras": payload.loras, "resolved": initial_result,
                           "prompt_preset_id": payload.prompt_preset_id,
                           "lora_preset_id": payload.lora_preset_id if payload.loras else None,
                           "lora_preset_name": payload.lora_preset_name if payload.loras else None},
            }
            submitted_requests.append(request)
        return job_id, submitted_requests, image_snapshots
    except Exception:
        remove_input_snapshots(image_snapshots)
        raise


def store_batch_requests(
    server: HomeServer, payload: BatchInput, selected_tags: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    """단일 작업을 저장하고 저장 실패 시 이번에 만든 입력 Snapshot만 정리합니다."""

    job_identifier, submitted_requests, image_snapshots = prepare_batch_requests(server, payload, selected_tags)
    try:
        server.database.add_job(job_identifier, payload.workflow, payload.description, submitted_requests, payload.folder_id)
    except Exception:
        remove_input_snapshots(image_snapshots)
        raise
    return job_identifier, submitted_requests


def store_anima_prompt_section_requests(
    server: HomeServer, payload: BatchInput, selected_tags: list[dict[str, Any]],
    prompt_sections: list[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """Prompt별 독립 작업을 구성한 뒤 하나의 Transaction으로 전체를 저장합니다."""

    submission_identifier = uuid.uuid4().hex
    request_batches = []
    for section_index, section_body in enumerate(prompt_sections, start=1):
        section_payload = payload.model_copy(update={"body": section_body})
        _, submitted_requests, _ = prepare_batch_requests(server, section_payload, selected_tags)
        section_details = {
            "submission_identifier": submission_identifier,
            "section_index": section_index, "section_count": len(prompt_sections),
        }
        for submitted_request in submitted_requests:
            submitted_request["detail"]["prompt_section"] = section_details
        request_batches.append(submitted_requests)
    server.database.add_job_batches(payload.workflow, payload.description, request_batches, payload.folder_id)
    return request_batches


def find_uploaded_image(upload_directory: Path, upload_id: str) -> Path:
    """Worker에서 업로드 파일을 찾고 이미 사라진 입력을 명시적으로 표시합니다."""

    for upload_path in upload_directory.glob(f"{upload_id}.*"):
        if upload_path.is_symlink() or upload_path.is_junction():
            raise ValueError("업로드 입력 이미지는 링크 파일로 사용할 수 없습니다.")
        if upload_path.is_file():
            return upload_path
    raise ValueError("업로드 입력 이미지를 찾을 수 없습니다.")


def store_favorite_request(server: HomeServer, favorite: dict[str, Any], payload: FavoriteBatchInput) -> tuple[str, list[dict[str, Any]]]:
    """보관된 태그·Seed·입력을 사용해 원본 Batch 크기와 무관한 단건 작업을 저장합니다."""

    if payload.workflow != favorite["workflow"]:
        raise ValueError("즐겨찾기와 같은 Workflow로 복원해 주세요.")
    selected_identifiers = set(payload.selected_tag_ids)
    candidates = favorite["selected_tags"]
    if "selected_tag_ids" in payload.model_fields_set:
        if selected_identifiers - {tag["tag_id"] for tag in candidates}:
            raise ValueError("보관된 태그 후보에서 선택해 주세요.")
        candidates = [tag for tag in candidates if tag["tag_id"] in selected_identifiers]
    prompt_text = anima_prompt(payload.body) if payload.workflow == "anima" else minimax_prompt_template(payload.body)
    negative_text = anima_negative_prompt(payload.body) if payload.workflow == "anima" else ""
    if payload.restore_mode == "source":
        validate_tag_selection(prompt_text + "\n" + negative_text, candidates)
    settings = {**favorite["resolved"]["settings"], **payload.settings}
    settings["seed"] = int(favorite["resolved"]["settings"]["seed"])
    settings["resolution_mode"] = "manual"
    upload_ids = []
    if payload.workflow == "minimax_h3":
        upload_ids = [server.database.favorites.copy_input_for_submission(favorite, server.upload_directory)]
    restored_payload = payload.model_copy(update={"count": 1, "settings": settings, "upload_ids": upload_ids,
                                                 "output_ids": [], "input_scope": None, "input_job_id": None})
    try:
        job_id, requests = store_batch_requests(server, restored_payload, candidates)
        request = requests[0]
        request["detail"]["favorite_restore"] = {"mode": payload.restore_mode, "resolved": favorite["resolved"]}
        request["detail"]["favorite_seed"] = settings["seed"]
        request["detail"]["resolved"]["source_image"] = favorite["resolved"].get("source_image")
        return job_id, requests
    except Exception:
        clear_batch_uploads(server.upload_directory, [{"detail": {"upload_id": upload_id}} for upload_id in upload_ids])
        raise


def clear_batch_uploads(upload_directory: Path, requests: list[dict[str, Any]]) -> None:
    """Batch가 끝난 뒤 임시 입력 파일의 탐색·삭제를 Worker에서 수행합니다."""

    for request in requests:
        upload_id = request["detail"].get("upload_id")
        if upload_id:
            for upload_path in upload_directory.glob(f"{upload_id}.*"):
                upload_path.unlink(missing_ok=True)


async def cleanup_submission_uploads(server: HomeServer, requests: list[dict[str, Any]]) -> None:
    """다른 대기 요청이 참조하는 입력은 보존하고 더 이상 필요 없는 임시 파일만 정리합니다."""

    protected_upload_identifiers = await complete_thread_call(server.database.list_unsubmitted_upload_identifiers)
    releasable_requests = [request for request in requests
                          if request["detail"].get("upload_id") not in protected_upload_identifiers]
    await complete_thread_call(clear_batch_uploads, server.upload_directory, releasable_requests)


def delete_recorded_output(server: HomeServer, output_id: int) -> dict:
    """CHS의 경로·삭제 보호·Catalog·Cache 처리를 단건과 조합 삭제에서 재사용합니다."""

    def remove_output_file(relative_path: str) -> bool:
        """관리 폴더의 이미지·영상 파일만 삭제하며 이미 없으면 삭제 표시만 남깁니다."""

        try:
            output_path = server.managed_path(relative_path)
        except ValueError as exception:
            raise HTTPException(422, str(exception)) from exception
        if output_path != server.expected_managed_path(relative_path):
            raise HTTPException(422, "symlink 경로의 결과물은 삭제할 수 없습니다.")
        if output_path.suffix.lower() not in MEDIA_EXTENSIONS:
            raise HTTPException(422, "지원하는 이미지·영상 결과물만 삭제할 수 있습니다.")
        try:
            output_path.unlink()
        except FileNotFoundError:
            return False
        except OSError as exception:
            raise HTTPException(409, "결과물 파일을 삭제할 수 없습니다.") from exception
        return True

    try:
        deletion_result = server.output_catalog.delete_file(output_id, remove_output_file)
    except LookupError as exception:
        raise HTTPException(404, str(exception)) from exception
    except ValueError as exception:
        raise HTTPException(409, str(exception)) from exception
    except sqlite3.Error as exception:
        LOGGER.exception("결과물 삭제 DB 오류: output_id=%s", output_id)
        raise HTTPException(409, "결과물 삭제 상태를 DB에 반영하지 못했습니다.") from exception
    output_path = server.managed_path(deletion_result["path"])
    IMAGE_DIMENSION_CACHE.invalidate(output_path)
    server.thumbnail_cache.invalidate(output_path)
    if output_path.suffix.lower() in VIDEO_OUTPUT_EXTENSIONS:
        server.video_previews.invalidate_missing()
    LOGGER.info("결과물 삭제: output_id=%s path=%s deleted_files=%s", output_id,
                deletion_result["path"], deletion_result["deleted_files"])
    return deletion_result


def create_app(config: AppConfig | None = None) -> FastAPI:
    """앱 서버와 API route를 구성합니다."""

    server = HomeServer(config or load_config())

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        """서버 종료 시 HTTP 연결과 제출 task를 정리합니다."""

        log_path = configure_application_logging(server.config.runtime_directory)
        LOGGER.info("서버 시작: 로그 파일=%s", log_path)
        if server.config.thumbnail_cache_warmup_enabled:
            server.thumbnail_cache.start_warmup(server.config.managed_output_directory)
        server.video_previews.start()
        server.submission_worker.start()
        server.background_tasks.start()
        try:
            yield
        finally:
            await server.background_tasks.stop()
            await server.submission_worker.stop()
            await asyncio.to_thread(server.video_previews.stop)
            await server.comfy.close()
            await asyncio.to_thread(server.thumbnail_cache.stop_warmup)
            LOGGER.info("서버 종료")
            await asyncio.to_thread(shutdown_application_logging)

    app = FastAPI(title="Comfy Home Server", lifespan=lifespan)
    app.state.home_server = server
    app.include_router(create_administration_router(server))
    app.include_router(create_style_preview_router())
    app.include_router(create_style_project_router(server))
    app.include_router(create_style_voting_router(server))
    app.include_router(create_style_evolution_router(server))

    @app.middleware("http")
    async def require_authentication(request: Request, call_next):
        """API와 결과물 조회에 session 및 동일 출처 요청을 적용합니다."""

        request_path = request.url.path
        if (request_path.startswith("/api/") and request_path not in {"/api/login", "/api/session"}) or request_path.startswith("/media/"):
            session_token = request.cookies.get("home_session", "")
            expires_at = server.sessions.get(session_token, 0)
            if expires_at < time.time():
                return JSONResponse({"detail": "로그인이 필요합니다."}, status_code=401)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            origin = request.headers.get("origin")
            if origin and origin != f"{request.url.scheme}://{request.headers.get('host', '')}":
                return JSONResponse({"detail": "허용되지 않은 요청 출처입니다."}, status_code=403)
        is_restore_request = request_path.startswith("/api/administration/backups/") and request_path.endswith("/restore")
        tracks_database_access = request_path.startswith(("/api/", "/media/")) and request_path != "/api/session" and not is_restore_request
        if tracks_database_access and server.administration_maintenance.restoring:
            return JSONResponse({"detail": "DB 복원 중입니다. 잠시 후 다시 시도해 주세요."}, status_code=503)
        output_timing = None
        if request_path == "/api/outputs" or request_path.startswith("/api/outputs/"):
            output_timing = OutputTimingRecorder(request_path)
            request.state.output_timing = output_timing
        try:
            with server.administration_maintenance.operation() if tracks_database_access else nullcontext():
                with measure_output_step(output_timing, "http_dispatch", emit=True):
                    response = await call_next(request)
        except Exception:
            if output_timing is not None:
                output_timing.finish(500)
            LOGGER.exception("HTTP 요청 처리 실패: %s %s", request.method, request.url.path)
            raise
        if output_timing is not None:
            response.headers["X-Output-Timing-Id"] = output_timing.identifier
            output_timing.finish(response.status_code)
        if response.status_code >= 500:
            LOGGER.error("HTTP 요청 실패: %s %s status=%s", request.method, request.url.path, response.status_code)
        return response

    @app.get("/")
    async def home_page(reload_assets: bool = False):
        """화면 파일 버전을 포함한 HTML을 제공하고 명시적 다시 받기는 캐시를 우회합니다."""

        web_directory = PROJECT_DIRECTORY / "web"
        if reload_assets:
            asset_version = secrets.token_hex(16)
        else:
            modified_timestamps = []
            for file_name in (
                "index.html", "app.js", "app.css", "favicon.svg", "workflow-options.js", "image-preview.js",
                "workspace-shell.css", "workspace-shell.js",
            ):
                modified_timestamps.append((web_directory / file_name).stat().st_mtime_ns)
            asset_version = str(max(modified_timestamps))
        page_content = (web_directory / "index.html").read_text(encoding="utf-8")
        for asset_name in (
            "app.js", "app.css", "favicon.svg", "workflow-options.js", "image-preview.js",
            "workspace-shell.css", "workspace-shell.js",
        ):
            page_content = page_content.replace(f'"/{asset_name}"', f'"/{asset_name}?v={asset_version}"')
        return Response(page_content, media_type="text/html", headers={"Cache-Control": "no-cache"})

    @app.get("/favicon.svg")
    async def browser_tab_icon():
        """로그인 전후에 브라우저 탭 아이콘을 제공합니다."""

        return FileResponse(PROJECT_DIRECTORY / "web" / "favicon.svg", media_type="image/svg+xml",
                            headers={"Cache-Control": "no-cache"})

    @app.get("/app.css")
    async def style_sheet():
        """웹 앱 CSS를 제공합니다."""

        return FileResponse(PROJECT_DIRECTORY / "web" / "app.css", media_type="text/css",
                            headers={"Cache-Control": "no-cache"})

    @app.get("/app.js")
    async def javascript():
        """웹 앱 JavaScript를 제공합니다."""

        return FileResponse(PROJECT_DIRECTORY / "web" / "app.js", media_type="text/javascript",
                            headers={"Cache-Control": "no-cache"})

    @app.get("/workflow-options.js")
    async def workflow_options_javascript():
        """일반 생성과 스타일 구성이 공유하는 Workflow 옵션 정의를 제공합니다."""

        return FileResponse(PROJECT_DIRECTORY / "web" / "workflow-options.js", media_type="text/javascript",
                            headers={"Cache-Control": "no-cache"})

    @app.get("/image-preview.js")
    async def shared_image_preview_javascript():
        """일반 결과물과 스타일 구성이 공유하는 기존 이미지 Viewer 동작을 제공합니다."""

        return FileResponse(PROJECT_DIRECTORY / "web" / "image-preview.js", media_type="text/javascript",
                            headers={"Cache-Control": "no-cache"})

    @app.get("/workspace-shell.css")
    async def shared_workspace_shell_stylesheet():
        """일반 생성과 스타일 구성의 공통 Header·Navigation 스타일을 제공합니다."""

        return FileResponse(PROJECT_DIRECTORY / "web" / "workspace-shell.css", media_type="text/css",
                            headers={"Cache-Control": "no-cache"})

    @app.get("/workspace-shell.js")
    async def shared_workspace_shell_javascript():
        """두 모드가 같은 로그인과 복귀 경로를 사용하도록 공통 동작을 제공합니다."""

        return FileResponse(PROJECT_DIRECTORY / "web" / "workspace-shell.js", media_type="text/javascript",
                            headers={"Cache-Control": "no-cache"})

    @app.post("/api/login")
    async def login(request: Request, payload: LoginInput):
        """설정 비밀번호로 로그인하고 HttpOnly cookie를 발급합니다."""

        remote_address = request.client.host if request.client else "unknown"
        recent_failures = [attempt for attempt in server.login_failures.get(remote_address, []) if time.time() - attempt < 60]
        if len(recent_failures) >= 10:
            LOGGER.warning("로그인 시도 제한: address=%s", remote_address)
            raise HTTPException(429, "잠시 후 다시 시도해 주세요.")
        if not hmac.compare_digest(payload.password, server.config.password):
            recent_failures.append(time.time())
            server.login_failures[remote_address] = recent_failures
            LOGGER.warning("로그인 실패: address=%s", remote_address)
            raise HTTPException(401, "비밀번호가 맞지 않습니다.")
        server.login_failures.pop(remote_address, None)
        session_token = secrets.token_urlsafe(32)
        server.sessions[session_token] = time.time() + 7 * 24 * 3600
        LOGGER.info("로그인 성공: address=%s", remote_address)
        response = JSONResponse({"authenticated": True})
        response.set_cookie("home_session", session_token, httponly=True, samesite="strict", max_age=7 * 24 * 3600)
        return response

    @app.get("/api/session")
    async def session(request: Request):
        """현재 브라우저의 로그인 여부를 알려줍니다."""

        session_token = request.cookies.get("home_session", "")
        return {"authenticated": server.sessions.get(session_token, 0) > time.time()}

    @app.post("/api/logout")
    async def logout(request: Request):
        """현재 session을 삭제합니다."""

        session_token = request.cookies.get("home_session", "")
        server.sessions.pop(session_token, None)
        response = JSONResponse({"authenticated": False})
        response.delete_cookie("home_session")
        return response

    @app.get("/api/status")
    async def status():
        """ComfyUI 연결과 앱의 경로 설정을 확인합니다."""

        try:
            queue = await server.comfy.queue()
            connected = True
            queue_count = len(queue.get("queue_pending", []))
            server.record_comfy_connection(True)
        except Exception as exception:
            connected = False
            queue_count = None
            server.record_comfy_connection(False, type(exception).__name__)
        return {"comfy_connected": connected, "queue_pending": queue_count, "output_directory": str(server.config.managed_output_directory)}

    @app.get("/api/system-resources")
    async def system_resources():
        """2초 간격의 공통 Snapshot을 반환하며 브라우저 조회마다 추가 수집하지 않습니다."""

        return JSONResponse(server.system_resources.snapshot, headers={"Cache-Control": "no-store"})

    @app.get("/api/background-tasks")
    async def background_task_status():
        """인증된 운영 조회에 공통 Supervisor와 제출 Queue 상태를 제공합니다."""

        return JSONResponse({**server.background_tasks.snapshot(), "submission": server.submission_worker.snapshot()},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/comfy/free-memory")
    async def free_comfy_memory():
        """인증된 사용자의 요청으로 ComfyUI model과 cache 해제를 접수합니다."""

        try:
            await server.comfy.free_memory()
        except (httpx.HTTPError, RuntimeError) as exception:
            LOGGER.warning("ComfyUI VRAM 해제 요청 실패: %s", type(exception).__name__)
            raise HTTPException(502, "ComfyUI에 VRAM 비우기를 요청하지 못했습니다. 연결 상태를 확인하고 다시 시도해 주세요.") from exception
        LOGGER.info("ComfyUI model 및 cache 해제 요청 접수")
        return {"accepted": True}

    @app.get("/api/presets")
    def presets():
        """저장된 Prompt preset을 조회합니다."""

        return JSONResponse(server.database.list_presets())

    @app.post("/api/presets")
    def save_preset(payload: PresetInput):
        """Prompt preset의 새 버전을 저장합니다."""

        if payload.workflow not in {"anima", "minimax_h3"}:
            raise HTTPException(422, "지원하지 않는 workflow입니다.")
        body = dict(payload.body)
        try:
            if payload.workflow == "minimax_h3":
                minimax_prompt_template(body)
            else:
                split_anima_prompt_sections(body)
                body = {"prompt": body["prompt"], "negative": body.get("negative", "")}
        except ValueError as exception:
            raise HTTPException(422, str(exception)) from exception
        preset_id = payload.preset_id or uuid.uuid4().hex
        return JSONResponse(server.database.save_preset(preset_id, payload.name.strip(), payload.workflow, body))

    @app.delete("/api/presets/{preset_id}")
    def delete_prompt_preset(preset_id: str):
        """저장된 Prompt와 해당 버전 기록만 삭제합니다."""

        try:
            deleted = server.database.delete_preset(preset_id)
        except sqlite3.Error as exception:
            LOGGER.exception("Prompt 삭제 실패: preset_id=%s", preset_id)
            raise HTTPException(409, "Prompt를 삭제하지 못했습니다. 잠시 후 다시 시도해 주세요.") from exception
        if not deleted:
            raise HTTPException(404, "삭제할 Prompt를 찾을 수 없습니다.")
        return {"deleted": True}

    @app.get("/api/presets/{preset_id}/versions")
    def preset_versions(preset_id: str):
        """저장된 Prompt의 이전 버전을 보여줍니다."""

        return JSONResponse(server.database.list_preset_versions(preset_id))

    @app.get("/api/tags")
    def list_tags():
        """두 Workflow가 공유하는 태그 항목과 표시 그룹을 반환합니다."""

        return JSONResponse({"groups": server.database.list_tag_groups(), "entries": server.database.list_tag_entries()})

    @app.get("/api/tags/export")
    def export_tag_definitions():
        """전체 태그 그룹과 원본 본문을 UTF-8 JSON 파일로 내려받습니다."""

        exported_definitions = server.database.export_tag_definitions()
        exported_timestamp = datetime.fromisoformat(exported_definitions["exported_at"])
        export_filename = f"tags_{exported_timestamp.strftime('%Y%m%dT%H%M%SZ')}.json"
        return Response(
            content=json.dumps(exported_definitions, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
            media_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="{export_filename}"',
                "Cache-Control": "no-store",
            },
        )

    @app.post("/api/tags/import")
    def import_tag_definitions(payload: TagImportInput):
        """검증한 JSON을 DB 백업 후 추가하거나 태그 정의 전체를 교체합니다."""

        try:
            imported_groups = [group.model_dump() for group in payload.data.groups]
            return JSONResponse(server.database.import_tag_definitions(imported_groups, payload.mode))
        except ValueError as exception:
            raise HTTPException(409, str(exception)) from exception
        except (OSError, sqlite3.Error, RuntimeError) as exception:
            LOGGER.exception("태그 Import 실패: mode=%s", payload.mode)
            raise HTTPException(500, "DB 백업 또는 Import에 실패했습니다. 태그 변경은 반영되지 않았습니다.") from exception

    @app.post("/api/tags/groups", status_code=201)
    def create_tag_group(payload: TagGroupInput):
        """기본 펼침 상태를 포함한 태그 표시 그룹을 만듭니다."""

        created_tag_group = server.database.save_tag_group(
            uuid.uuid4().hex, payload.name, payload.tag_key, payload.default_expanded,
        )
        return JSONResponse(created_tag_group, status_code=201)

    @app.put("/api/tags/groups/{group_id}")
    def update_tag_group(group_id: str, payload: TagGroupInput):
        """존재하는 그룹의 이름과 기본 펼침 상태를 수정합니다."""

        if server.database.get_tag_group(group_id) is None:
            raise HTTPException(404, "태그 그룹을 찾을 수 없습니다.")
        return JSONResponse(server.database.save_tag_group(group_id, payload.name, payload.tag_key, payload.default_expanded))

    @app.delete("/api/tags/groups/{group_id}")
    def delete_tag_group(group_id: str):
        """선택한 그룹과 내부 태그 항목을 함께 삭제합니다."""

        deleted = server.database.delete_tag_group(group_id)
        if not deleted:
            raise HTTPException(404, "태그 그룹을 찾을 수 없습니다.")
        return JSONResponse({"deleted": True})

    @app.post("/api/tags/entries", status_code=201)
    def create_tag_entry(payload: TagEntryInput):
        """그룹 안에 새 태그 선택지를 저장합니다."""

        if server.database.get_tag_group(payload.group_id) is None:
            raise HTTPException(422, "태그 그룹을 찾을 수 없습니다.")
        return JSONResponse(server.database.save_tag_entry(uuid.uuid4().hex, payload.model_dump()), status_code=201)

    @app.put("/api/tags/entries/{tag_id}")
    def update_tag_entry(tag_id: str, payload: TagEntryInput):
        """안정적인 ID를 유지하며 기존 태그 항목을 수정합니다."""

        if server.database.get_tag_entry(tag_id) is None:
            raise HTTPException(404, "태그 항목을 찾을 수 없습니다.")
        if server.database.get_tag_group(payload.group_id) is None:
            raise HTTPException(422, "태그 그룹을 찾을 수 없습니다.")
        return JSONResponse(server.database.save_tag_entry(tag_id, payload.model_dump()))

    @app.delete("/api/tags/entries/{tag_id}")
    def delete_tag_entry(tag_id: str):
        """현재 태그 정의를 삭제하고 과거 작업 snapshot은 보존합니다."""

        if not server.database.delete_tag_entry(tag_id):
            raise HTTPException(404, "태그 항목을 찾을 수 없습니다.")
        return JSONResponse({"deleted": True})

    @app.post("/api/prompts/preview")
    async def preview(payload: PreviewInput):
        """Anima의 Prompt별 예시를 묶고 각 예시의 태그와 wildcard를 독립 추첨합니다."""

        if payload.workflow not in {"anima", "minimax_h3"}:
            raise HTTPException(422, "지원하지 않는 workflow입니다.")
        try:
            if payload.workflow == "anima":
                prompt_sections = split_anima_prompt_sections(payload.body)
                selected_tags = await asyncio.to_thread(
                    selected_anima_prompt_section_tags, server.database, payload.selected_tag_ids, prompt_sections,
                )
            else:
                prompt_text = minimax_prompt_template(payload.body)
                prompt_sections = [payload.body]
                selected_tags = await asyncio.to_thread(
                    selected_tag_definitions, server.database, payload.selected_tag_ids, prompt_text,
                )
            examples = []
            section_previews = []
            for section_index, section_body in enumerate(prompt_sections, start=1):
                section_examples = []
                for example_index in range(payload.count):
                    prompt_seed = secrets.randbelow(2**31)
                    if payload.workflow == "anima":
                        template, negative_template, selected_path, negative_selected_path = await asyncio.to_thread(
                            resolve_anima_prompts, section_body, selected_tags, prompt_seed,
                        )
                        resolved = await server.comfy.populate_wildcards(template, prompt_seed)
                        resolved_negative = await server.comfy.populate_wildcards(negative_template, prompt_seed)
                    else:
                        resolved, selected_path = await asyncio.to_thread(
                            resolve_tag_text, prompt_text, selected_tags, random.Random(prompt_seed),
                        )
                        resolved_negative = ""
                        negative_selected_path = []
                    section_examples.append({
                        "index": example_index + 1, "seed": prompt_seed,
                        "prompt": resolved, "negative": resolved_negative, "selected_path": selected_path,
                        "negative_selected_path": negative_selected_path,
                    })
                examples.extend(section_examples)
                section_previews.append({"section_index": section_index, "prompt": section_body["prompt"], "examples": section_examples})
        except ValueError as exception:
            raise HTTPException(422, str(exception)) from exception
        except Exception as exception:
            raise HTTPException(502, str(exception)) from exception
        combined_prompt = examples[0]["prompt"] if payload.workflow == "minimax_h3" else None
        return await asyncio.to_thread(JSONResponse, {
            "combined_prompt": combined_prompt, "examples": examples, "prompt_sections": section_previews,
        })

    @app.get("/api/loras")
    async def loras():
        """ComfyUI에서 현재 확인되는 LoRA 파일 목록을 제공합니다."""

        try:
            available_files = await server.comfy.list_loras()
            profiles = await asyncio.to_thread(server.database.list_lora_profiles)
            return await asyncio.to_thread(JSONResponse, {"files": available_files, "profiles": profiles})
        except Exception as exception:
            raise HTTPException(502, str(exception)) from exception

    @app.post("/api/loras/refresh")
    async def refresh_lora_catalog():
        """ComfyUI의 LoRA 재검색을 완료한 뒤 최신 파일과 기본 강도를 제공합니다."""

        try:
            await server.comfy.refresh_loras()
        except Exception as exception:
            raise HTTPException(502, str(exception)) from exception
        return await loras()

    @app.post("/api/loras/profiles")
    async def save_lora_profile(payload: LoraProfileInput):
        """선택한 LoRA의 workflow별 기본 강도를 저장합니다."""

        if payload.workflow not in {"anima", "minimax_h3"}:
            raise HTTPException(422, "지원하지 않는 workflow입니다.")
        available_loras = await server.comfy.list_loras()
        if payload.name not in available_loras:
            raise HTTPException(422, "ComfyUI에서 LoRA 파일을 찾을 수 없습니다.")
        settings = payload.model_dump(include={"strength", "clip_strength", "video_strength", "audio_strength"})
        await asyncio.to_thread(server.database.save_lora_profile, payload.name, payload.workflow, settings)
        return {"saved": True}

    @app.get("/api/loras/presets")
    def list_lora_presets():
        """ComfyUI 연결 여부와 관계없이 저장된 LoRA 조합을 조회합니다."""

        return JSONResponse(server.database.list_lora_presets())

    @app.post("/api/loras/presets", status_code=201)
    def create_lora_preset(payload: LoraPresetInput):
        """현재 조합을 새 preset으로 저장합니다."""

        return JSONResponse(server.database.create_lora_preset(
            uuid.uuid4().hex, payload.name, payload.workflow, payload.selected_loras_snapshot(),
        ), status_code=201)

    @app.put("/api/loras/presets/{preset_id}")
    def update_lora_preset(preset_id: str, payload: LoraPresetInput):
        """사용자가 저장한 기존 LoRA 조합을 명시적으로 갱신합니다."""

        updated_preset = server.database.update_lora_preset(
            preset_id, payload.name, payload.workflow, payload.selected_loras_snapshot(),
        )
        if updated_preset is None:
            raise HTTPException(404, "LoRA preset을 찾을 수 없습니다.")
        return JSONResponse(updated_preset)

    @app.delete("/api/loras/presets/{preset_id}")
    def delete_lora_preset(preset_id: str):
        """선택한 LoRA 조합 preset을 삭제합니다."""

        if not server.database.delete_lora_preset(preset_id):
            raise HTTPException(404, "LoRA preset을 찾을 수 없습니다.")
        return JSONResponse({"deleted": True})

    @app.post("/api/uploads")
    def upload(file: UploadFile = File(...)):
        """Mobile 또는 desktop 입력 이미지를 제출 전 임시 저장합니다."""

        original_name = Path(file.filename or "image").name
        extension = Path(original_name).suffix.lower()
        if extension not in IMAGE_EXTENSIONS:
            raise HTTPException(422, "지원하지 않는 이미지 형식입니다.")
        upload_id = uuid.uuid4().hex
        upload_path = server.upload_directory / f"{upload_id}{extension}"
        total_bytes = 0
        try:
            with upload_path.open("wb") as output_file:
                while chunk := file.file.read(1024 * 1024):
                    total_bytes += len(chunk)
                    if total_bytes > MAX_UPLOAD_BYTES:
                        raise HTTPException(413, "입력 이미지가 50 MB를 초과합니다.")
                    output_file.write(chunk)
        except Exception:
            upload_path.unlink(missing_ok=True)
            raise
        return JSONResponse({"upload_id": upload_id, "name": original_name, "size": total_bytes})

    @app.post("/api/batches")
    async def submit_batch(payload: BatchInput):
        """작업을 기록하고 ComfyUI 제출을 백그라운드에서 시작합니다."""

        try:
            server.submission_worker.ensure_accepting()
        except RuntimeError as exception:
            raise HTTPException(503, str(exception)) from exception
        if payload.workflow not in {"anima", "minimax_h3"}:
            raise HTTPException(422, "지원하지 않는 workflow입니다.")
        if payload.workflow == "minimax_h3" and not (payload.upload_ids or payload.output_ids):
            raise HTTPException(422, "MiniMax에는 입력 이미지가 필요합니다.")
        if payload.workflow == "anima" and (payload.upload_ids or payload.output_ids):
            raise HTTPException(422, "Anima는 현재 입력 이미지를 사용하지 않습니다.")
        if payload.upload_ids and payload.output_ids:
            raise HTTPException(422, "업로드 입력과 서버 이미지 입력은 함께 제출할 수 없습니다.")
        if any(not re.fullmatch(r"[0-9a-f]{32}", upload_id) for upload_id in payload.upload_ids):
            raise HTTPException(422, "업로드 식별자 형식이 올바르지 않습니다.")
        selected_tags: list[dict[str, Any]] = []
        prompt_sections = [payload.body]
        try:
            if payload.workflow == "minimax_h3":
                prompt_text = minimax_prompt_template(payload.body)
                selected_tags = await asyncio.to_thread(
                    selected_tag_definitions, server.database, payload.selected_tag_ids, prompt_text,
                )
                minimax_execution_settings(payload.settings)
                validate_minimax_loras(payload.loras)
            else:
                prompt_sections = split_anima_prompt_sections(payload.body)
                selected_tags = await asyncio.to_thread(
                    selected_anima_prompt_section_tags, server.database, payload.selected_tag_ids, prompt_sections,
                )
            available_loras = set(await server.comfy.list_loras()) if payload.loras else set()
            missing_loras = [selected_lora.get("name") for selected_lora in payload.loras if selected_lora.get("name") not in available_loras]
            if missing_loras:
                raise ValueError(f"ComfyUI에서 LoRA를 찾을 수 없습니다: {', '.join(str(name) for name in missing_loras)}")
            await asyncio.to_thread(load_workflows, server.config.workflow_directory, payload.workflow)
        except ValueError as exception:
            raise HTTPException(422, str(exception)) from exception
        except Exception as exception:
            raise HTTPException(502, str(exception)) from exception

        try:
            if len(prompt_sections) > 1:
                request_batches = await asyncio.to_thread(
                    store_anima_prompt_section_requests, server, payload, selected_tags, prompt_sections,
                )
            else:
                single_payload = payload.model_copy(update={"body": prompt_sections[0]})
                _, submitted_requests = await asyncio.to_thread(store_batch_requests, server, single_payload, selected_tags)
                request_batches = [submitted_requests]
        except ValueError as exception:
            raise HTTPException(422, str(exception)) from exception
        except (OSError, UnidentifiedImageError, Image.DecompressionBombError) as exception:
            raise HTTPException(422, "입력 이미지를 읽거나 임시 저장할 수 없습니다. 다시 선택해 주세요.") from exception
        try:
            if len(request_batches) > 1:
                await server.submission_worker.enqueue_saved_batches(request_batches)
            else:
                await server.submission_worker.enqueue_saved(request_batches[0])
        except RuntimeError as exception:
            raise HTTPException(503, str(exception)) from exception
        jobs = []
        request_identifiers = []
        for section_index, requests in enumerate(request_batches, start=1):
            section_request_identifiers = [request["request_id"] for request in requests]
            request_identifiers.extend(section_request_identifiers)
            jobs.append({"job_id": requests[0]["job_id"], "request_ids": section_request_identifiers, "section_index": section_index})
        LOGGER.info("Batch 생성: job_ids=%s workflow=%s count=%s", [job["job_id"] for job in jobs], payload.workflow, len(request_identifiers))
        response = {
            "jobs": jobs, "job_count": len(jobs), "request_ids": request_identifiers, "request_count": len(request_identifiers),
        }
        if len(jobs) == 1:
            response["job_id"] = jobs[0]["job_id"]
        return response

    @app.get("/api/jobs")
    async def jobs(
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=10, ge=1, le=50),
        job_id: str = "",
        refresh: bool = False,
        summary: bool = False,
        folder_id: str = Query(default="", max_length=64),
        search: str = Query(default="", max_length=200),
        include_style: bool = False,
    ):
        """작업 이력을 페이지 단위로 반환하고 필요하면 요청 상태를 갱신합니다."""

        if refresh:
            await _refresh_requests(server)
        read_jobs = server.database.list_job_summaries if summary else server.database.list_jobs

        def read_job_page_response() -> JSONResponse:
            """목록 조회부터 최종 JSON 직렬화까지 같은 Worker에서 완료합니다."""

            try:
                response = read_jobs(page=page, page_size=page_size, job_id=job_id, folder_id=folder_id, search=search, include_style=include_style)
            except LookupError as exception:
                raise HTTPException(404, str(exception)) from exception
            response["server_time"] = current_timestamp()
            return JSONResponse(response)

        return await asyncio.to_thread(read_job_page_response)

    @app.get("/api/jobs/deletion-candidates")
    def job_deletion_candidates(job_id: str = "", folder_id: str = "", search: str = "", include_style: bool = False):
        """현재 목록의 모든 페이지에서 삭제 가능한 작업 ID만 반환합니다."""

        return job_folder_operation(lambda: {"job_ids": server.database.list_deletable_job_ids(job_id, folder_id, search, include_style=include_style)})

    def job_folder_operation(operation: Callable[[], Any], status_code: int = 200) -> JSONResponse:
        """분류 오류를 사용자에게 보이는 404·422 응답으로 변환합니다."""

        try:
            return JSONResponse(operation(), status_code=status_code)
        except LookupError as exception:
            raise HTTPException(404, str(exception)) from exception
        except ValueError as exception:
            raise HTTPException(422, str(exception)) from exception

    @app.get("/api/job-folders")
    def job_folders(include_style: bool = False):
        """분류 트리와 하위 포함 작업 수를 조회합니다."""

        return JSONResponse(server.database.job_folders.list_folders(include_style=include_style))

    @app.post("/api/job-folders", status_code=201)
    def create_job_folder(payload: JobFolderInput):
        """현재 위치 아래에 깊이를 검증한 작업 분류를 만듭니다."""

        return job_folder_operation(lambda: {
            "folder_id": server.database.job_folders.save_folder(payload.name, payload.parent_id),
        }, status_code=201)

    @app.put("/api/job-folders/{folder_id}")
    def update_job_folder(folder_id: str, payload: JobFolderInput):
        """분류 이름 또는 부모를 하위 트리 전체의 깊이와 함께 변경합니다."""

        return job_folder_operation(lambda: {
            "folder_id": server.database.job_folders.save_folder(payload.name, payload.parent_id, folder_id),
        })

    @app.delete("/api/job-folders/{folder_id}")
    def delete_job_folder(folder_id: str):
        """하위 분류도 제거하고 소속 작업들은 미분류로 돌립니다."""

        return job_folder_operation(lambda: server.database.job_folders.delete_folder(folder_id))

    @app.get("/api/jobs/selection-candidates")
    def job_selection_candidates(job_id: str = "", folder_id: str = "", search: str = "", include_style: bool = False):
        """현재 분류·검색의 전체 이동 후보와 삭제 후보를 분리해 반환합니다."""

        return job_folder_operation(lambda: server.database.list_job_selection_candidates(job_id, folder_id, search, include_style=include_style))

    @app.post("/api/jobs/folder")
    def move_jobs_to_folder(payload: JobFolderAssignmentInput):
        """선택 작업들의 소속만 원자적으로 변경합니다."""

        return job_folder_operation(lambda: server.database.job_folders.move_jobs(payload.job_ids, payload.folder_id))

    @app.get("/api/jobs/activity")
    def jobs_activity():
        """다른 탭에서는 하위 요청을 읽지 않고 활성 작업 수만 반환합니다."""

        return JSONResponse({"active_count": server.database.count_active_jobs()})

    @app.get("/api/jobs/{job_id}/input-images")
    def job_input_images(job_id: str):
        """작업의 현재 이미지 후보와 작은 출처 요약만 제공하며 원본 Prompt는 복원하지 않습니다."""

        try:
            return server.output_catalog.list_job_input_images(job_id)
        except LookupError as exception:
            raise HTTPException(404, str(exception)) from exception

    @app.get("/api/jobs/{job_id}/inputs")
    def job_inputs(job_id: str):
        """생성 탭 복원에 필요한 작업 공통 입력을 반환합니다."""

        job = server.database.get_job_inputs(job_id)
        if job is None:
            raise HTTPException(404, "작업을 찾을 수 없습니다.")
        return JSONResponse(job)

    @app.get("/api/jobs/{job_id}")
    def job_details(job_id: str):
        """사용자가 펼친 작업의 하위 요청 상세를 반환합니다."""

        job = server.database.get_job(job_id)
        if job is None:
            raise HTTPException(404, "작업을 찾을 수 없습니다.")
        job["server_time"] = current_timestamp()
        return JSONResponse(job)

    @app.patch("/api/jobs/{job_id}/description")
    def update_job_description(job_id: str, payload: JobDescriptionInput):
        """작업 상태·삭제 보호와 무관하게 설명만 변경하고 생성 입력과 요청은 유지합니다."""

        if not server.database.update_job_description(job_id, payload.description):
            raise HTTPException(404, "작업을 찾을 수 없습니다.")
        return {"job_id": job_id, "description": payload.description}

    @app.patch("/api/jobs/{job_id}/protection")
    def update_job_protection(job_id: str, payload: JobProtectionInput):
        """작업의 삭제 보호를 켜거나 해제합니다."""

        if not server.database.set_job_deletion_protection(job_id, payload.deletion_protected):
            raise HTTPException(404, "작업을 찾을 수 없습니다.")
        return JSONResponse({"job_id": job_id, "deletion_protected": payload.deletion_protected})

    @app.post("/api/requests/{request_id}/cancel")
    async def cancel_request(request_id: str):
        """하위 요청의 취소 의도를 기록하고 전송 완료를 기다리지 않고 응답합니다."""

        request = await asyncio.to_thread(server.database.get_submission_state, request_id)
        if request is None:
            raise HTTPException(404, "요청을 찾을 수 없습니다.")
        if request["status"] not in {"submitting", "pending", "running", "cancelling"}:
            raise HTTPException(409, "진행 중인 요청만 취소할 수 있습니다.")
        if not await asyncio.to_thread(server.database.mark_request_cancelling, request_id):
            raise HTTPException(409, "요청이 이미 종료되었습니다.")
        waiting_request_identifiers = server.submission_worker.cancel_waiting_requests(request["job_id"], request_id)
        if waiting_request_identifiers:
            await asyncio.to_thread(server.database.cancel_unsubmitted_requests, waiting_request_identifiers)
        server.cancellation_retry_after.pop(request_id, None)
        server.cancellation_wakeup.set()
        return {"status": "cancelling"}

    @app.post("/api/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str):
        """아직 제출 중인 요청까지 작업 단위 취소를 기록하고 즉시 접수 결과를 반환합니다."""

        requested_count = await asyncio.to_thread(server.database.request_job_cancellation, job_id)
        if requested_count is None:
            raise HTTPException(404, "작업을 찾을 수 없습니다.")
        if not requested_count:
            raise HTTPException(409, "취소할 수 있는 요청이 없습니다.")
        waiting_request_identifiers = server.submission_worker.cancel_waiting_requests(job_id)
        if waiting_request_identifiers:
            await asyncio.to_thread(server.database.cancel_unsubmitted_requests, waiting_request_identifiers)
        active_requests = await asyncio.to_thread(server.database.list_active_requests, job_id=job_id)
        for request in active_requests:
            server.cancellation_retry_after.pop(request["request_id"], None)
        server.cancellation_wakeup.set()
        LOGGER.info("작업 취소 접수: job_id=%s requested_count=%s", job_id, requested_count)
        return {"status": "cancelling", "requested_count": requested_count}

    @app.post("/api/jobs/outputs/move-batch")
    def move_selected_job_outputs(payload: BulkJobOutputMoveInput):
        """선택한 여러 작업의 결과물을 한 폴더로 이동하고 일부 실패는 작업별로 알립니다."""

        return JSONResponse(move_recorded_job_outputs(server, payload.job_ids, payload.destination_folder))

    @app.post("/api/jobs/{job_id}/outputs/move")
    def move_job_outputs(job_id: str, payload: MoveDestinationInput):
        """생성이 끝난 작업의 남아 있는 결과물을 현재 경로에서 목적지 폴더로 이동합니다."""

        try:
            output_ids = server.output_catalog.list_job_output_ids_for_move(job_id)
        except LookupError as exception:
            raise HTTPException(404, str(exception)) from exception
        except ValueError as exception:
            raise HTTPException(409, str(exception)) from exception
        return JSONResponse(move_recorded_outputs(server, output_ids, payload.destination_folder))

    @app.delete("/api/jobs/{job_id}")
    def delete_job(job_id: str, delete_outputs: bool = False):
        """완료된 작업 이력과 선택한 경우 원래 위치의 결과물을 삭제합니다."""

        job = server.database.get_job(job_id)
        if job is None:
            raise HTTPException(404, "작업을 찾을 수 없습니다.")
        if job["deletion_protected"]:
            raise HTTPException(409, "삭제 보호된 작업입니다. 보호를 해제한 뒤 삭제해 주세요.")
        if any(request["status"] in {"submitting", "pending", "running", "cancelling"} for request in job["requests"]):
            raise HTTPException(409, "진행 중인 작업은 삭제할 수 없습니다.")
        deleted_files = 0
        missing_files = 0

        def delete_recorded_outputs() -> list[str]:
            """DB 잠금으로 삭제 보호 변경을 막은 동안 원래 위치의 결과물만 삭제합니다."""

            nonlocal deleted_files, missing_files
            removed_paths = []
            output_paths = {
                path
                for request in job["requests"]
                for path in request["result"].get("output_paths", [])
            }
            for relative_path in sorted(output_paths):
                try:
                    output_path = server.managed_path(relative_path)
                except ValueError:
                    LOGGER.warning("결과물 삭제 경로 제외: job_id=%s path=%s", job_id, relative_path)
                    continue
                original_path = server.expected_managed_path(relative_path)
                if output_path != original_path or output_path.suffix.lower() not in MEDIA_EXTENSIONS:
                    LOGGER.warning("결과물 삭제 경로 제외: job_id=%s path=%s", job_id, relative_path)
                    continue
                if not output_path.is_file():
                    missing_files += 1
                    removed_paths.append(relative_path)
                    LOGGER.info("원래 위치에 결과물 없음: job_id=%s path=%s", job_id, relative_path)
                    continue
                try:
                    output_path.unlink()
                    removed_paths.append(relative_path)
                except OSError as exception:
                    raise HTTPException(409, f"결과물을 삭제할 수 없습니다: {relative_path}") from exception
                deleted_files += 1
            return removed_paths
        try:
            deleted = server.database.delete_job(job_id, before_deletion=delete_recorded_outputs if delete_outputs else None)
        except ValueError as exception:
            raise HTTPException(409, str(exception)) from exception
        if not deleted:
            raise HTTPException(404, "작업을 찾을 수 없습니다.")
        if delete_outputs:
            server.video_previews.invalidate_missing()
        LOGGER.info("작업 이력 삭제: job_id=%s delete_outputs=%s deleted_files=%s missing_files=%s", job_id, delete_outputs, deleted_files, missing_files)
        return JSONResponse({"deleted": True, "deleted_files": deleted_files, "missing_files": missing_files})

    @app.get("/api/outputs")
    def outputs(
        request: Request,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=64, ge=1, le=100),
        prefix: str = "",
        job_id: str = "",
        request_id: str = "",
        folder_id: str = "",
        include_style: bool = False,
    ):
        """작업 분류·작업·요청 범위의 결과물을 index에서 페이지 조회합니다."""

        output_timing = request.state.output_timing
        handler_started_at = time.perf_counter()
        output_timing.record("worker_dispatch", output_timing.started_at, emit=True)
        LOGGER.info(
            "OUTPUT_TIMING id=%s event=parameters page=%s page_size=%s job_id=%s request_id=%s",
            output_timing.identifier, page, page_size, job_id or "-", request_id or "-",
        )
        normalized_prefix = prefix.replace("\\", "/")
        if job_id and request_id:
            raise HTTPException(422, "작업과 요청 필터를 동시에 사용할 수 없습니다.")
        if normalized_prefix:
            try:
                server.managed_path(normalized_prefix)
            except ValueError as exception:
                raise HTTPException(422, str(exception)) from exception
        try:
            with measure_output_step(output_timing, "catalog_listing", emit=True):
                listing = server.output_catalog.list_files(
                    page, page_size, normalized_prefix, job_id, request_id, output_timing, folder_id=folder_id, include_style=include_style,
                )
        except LookupError as exception:
            raise HTTPException(404, str(exception)) from exception
        with measure_output_step(output_timing, "page_enrichment", emit=True):
            for output_file in listing["files"]:
                if output_file["dimensions_source"] is not None or output_file["kind"] != "image":
                    continue
                file_path = server.expected_managed_path(output_file["path"])
                with measure_output_step(output_timing, "image_dimensions_fallback", output_file["path"], emit=True):
                    dimensions = cached_image_dimensions(file_path)
                if dimensions:
                    output_file["width"], output_file["height"] = dimensions
                    output_file["dimensions_source"] = "file"
        with measure_output_step(output_timing, "json_response", emit=True):
            response = JSONResponse(listing)
        output_timing.record("handler_total", handler_started_at, emit=True)
        return response

    @app.put("/api/outputs/{output_id}/favorite")
    def save_output_favorite(output_id: int):
        """결과물이 속한 하위 요청 한 건을 즐겨찾기에 저장합니다."""

        try:
            return JSONResponse(server.database.favorites.save_output(output_id, server.config.managed_output_directory))
        except LookupError as exception:
            raise HTTPException(404, str(exception)) from exception
        except (ValueError, OSError) as exception:
            raise HTTPException(422, str(exception)) from exception

    @app.get("/api/favorites")
    def output_favorites(
        page: int = Query(default=1, ge=1), page_size: int = Query(default=64, ge=1, le=100),
        folder_id: str = "", job_id: str = "", request_id: str = "", include_style: bool = False,
    ):
        """분류에 맞는 즐겨찾기를 요청당 한 건씩 반환합니다."""

        return job_folder_operation(lambda: server.database.favorites.list_favorites(page, page_size, folder_id, job_id, request_id, include_style=include_style))

    @app.get("/api/favorites/{favorite_id}")
    def favorite_details(favorite_id: str):
        """현재 태그 정의와 무관한 원본 후보와 확정 결과를 반환하며 Seed는 decimal 문자열로 전달합니다."""

        def read_favorite() -> dict[str, Any]:
            """JSON 직렬화까지 Worker에서 처리하고 큰 Seed를 Browser에서 반올림하지 않게 합니다."""

            favorite = server.database.favorites.get(favorite_id)
            favorite.pop("snapshot_json", None)
            favorite["resolved"]["settings"]["seed"] = str(favorite["resolved"]["settings"]["seed"])
            return favorite

        return job_folder_operation(read_favorite)

    @app.delete("/api/favorites/{favorite_id}")
    def delete_favorite(favorite_id: str):
        """원본 이력·파일은 유지하며 즐겨찾기만 해제합니다."""

        return job_folder_operation(lambda: server.database.favorites.delete(favorite_id))

    @app.post("/api/favorites/{favorite_id}/batches")
    async def submit_favorite(favorite_id: str, payload: FavoriteBatchInput):
        """사용자가 생성 버튼을 눌렀을 때만 고정 Seed로 요청 한 건을 접수합니다."""

        try:
            server.submission_worker.ensure_accepting()
        except RuntimeError as exception:
            raise HTTPException(503, str(exception)) from exception
        try:
            favorite = await asyncio.to_thread(server.database.favorites.get, favorite_id)
            if payload.workflow != favorite["workflow"]:
                raise ValueError("즐겨찾기와 같은 Workflow로 복원해 주세요.")
            if "loras" not in payload.model_fields_set:
                payload = payload.model_copy(update={"loras": favorite["inputs"].get("loras", [])})
            available_loras = set(await server.comfy.list_loras()) if payload.loras else set()
            if any(lora.get("name") not in available_loras for lora in payload.loras):
                raise ValueError("복원한 LoRA 파일을 ComfyUI에서 찾을 수 없습니다.")
            if payload.workflow == "minimax_h3":
                validate_minimax_loras(payload.loras)
            await asyncio.to_thread(load_workflows, server.config.workflow_directory, payload.workflow)
            job_id, requests = await asyncio.to_thread(store_favorite_request, server, favorite, payload)
        except LookupError as exception:
            raise HTTPException(404, str(exception)) from exception
        except (ValueError, OSError) as exception:
            raise HTTPException(422, str(exception)) from exception
        except Exception as exception:
            raise HTTPException(502, str(exception)) from exception
        try:
            await server.submission_worker.enqueue_saved(requests)
        except RuntimeError as exception:
            raise HTTPException(503, str(exception)) from exception
        return {"job_id": job_id, "request_ids": [request["request_id"] for request in requests]}

    @app.get("/api/outputs/{output_id}/neighbors")
    def output_neighbors(
        output_id: int, job_id: str = "", request_id: str = "", prefix: str = "", folder_id: str = "",
        favorite_id: str = "", include_style: bool = False,
    ):
        """미리보기 현재 파일의 삭제 보호 상태와 같은 범위의 이전·다음 파일을 반환합니다."""

        if job_id and request_id:
            raise HTTPException(422, "작업과 요청 필터를 동시에 사용할 수 없습니다.")
        normalized_prefix = prefix.replace("\\", "/")
        if normalized_prefix:
            try:
                server.managed_path(normalized_prefix)
            except ValueError as exception:
                raise HTTPException(422, str(exception)) from exception
        try:
            return server.output_catalog.get_file_neighbors(output_id, job_id, request_id, normalized_prefix, folder_id, favorite_id, include_style=include_style)
        except LookupError as exception:
            raise HTTPException(404, str(exception)) from exception

    @app.get("/api/outputs/deletion-candidates")
    def output_deletion_candidates(job_id: str = "", request_id: str = "", folder_id: str = "", include_style: bool = False):
        """현재 작업 분류·작업·요청 범위에서 삭제 보호되지 않은 전체 결과물 ID를 반환합니다."""

        if job_id and request_id:
            raise HTTPException(422, "작업과 요청 필터를 동시에 사용할 수 없습니다.")
        try:
            output_ids = server.output_catalog.list_deletable_output_ids(job_id, request_id, folder_id, include_style=include_style)
        except LookupError as exception:
            raise HTTPException(404, str(exception)) from exception
        return JSONResponse({"output_ids": output_ids})

    @app.get("/api/outputs/selection-candidates")
    def output_selection_candidates(job_id: str = "", request_id: str = "", folder_id: str = "", include_style: bool = False):
        """현재 필터의 전체 선택용 ID와 삭제 가능한 ID를 함께 반환합니다."""

        if job_id and request_id:
            raise HTTPException(422, "작업과 요청 필터를 동시에 사용할 수 없습니다.")
        try:
            candidates = server.output_catalog.list_selection_candidates(job_id, request_id, folder_id, include_style=include_style)
        except LookupError as exception:
            raise HTTPException(404, str(exception)) from exception
        return JSONResponse(candidates)

    @app.get("/api/outputs/directories")
    def output_directories(path: str = ""):
        """인증된 사용자에게 결과물 루트 안의 직하위 폴더만 반환합니다."""

        try:
            return list_output_directories(server.config.managed_output_directory, path)
        except FileNotFoundError as exception:
            raise HTTPException(404, "폴더를 찾을 수 없습니다.") from exception
        except ValueError as exception:
            raise HTTPException(422, str(exception)) from exception
        except OSError as exception:
            raise HTTPException(403, "폴더 목록을 읽을 수 없습니다. 서버의 접근 권한을 확인해 주세요.") from exception

    @app.post("/api/outputs/directories", status_code=201)
    def create_output_subdirectory(payload: DirectoryCreationInput):
        """현재 폴더 안에 새 폴더 하나를 만들며 catalog와 생성 이력은 변경하지 않습니다."""

        try:
            return create_output_directory(server.config.managed_output_directory, payload.parent_path, payload.name)
        except FileNotFoundError as exception:
            raise HTTPException(404, "부모 폴더를 찾을 수 없습니다.") from exception
        except FileExistsError as exception:
            raise HTTPException(409, "같은 이름의 폴더 또는 파일이 이미 있습니다.") from exception
        except ValueError as exception:
            raise HTTPException(422, str(exception)) from exception
        except OSError as exception:
            raise HTTPException(403, "폴더를 만들 수 없습니다. 서버의 접근 권한을 확인해 주세요.") from exception

    @app.get("/api/outputs/input-images")
    def input_image_candidates(path: str = ""):
        """관리 루트의 현재 폴더에 속한 전체 이미지 후보를 반환하고 전체 동기화는 하지 않습니다."""

        try:
            directory_path = resolve_output_directory(server.config.managed_output_directory, path)
            relative_path = directory_path.relative_to(server.config.managed_output_directory).as_posix()
            return {"files": server.output_catalog.list_input_images("" if relative_path == "." else relative_path)}
        except (ValueError, OSError) as exception:
            raise HTTPException(422, "입력 폴더를 읽을 수 없습니다. 다시 선택해 주세요.") from exception

    @app.get("/api/outputs/input-jobs")
    def input_image_jobs(page: int = Query(default=1, ge=1), page_size: int = Query(default=10, ge=1, le=100)):
        """사용 가능한 이미지 결과물이 있는 작업을 페이지별로 반환합니다."""

        return server.output_catalog.list_input_jobs(page, page_size)

    @app.post("/api/outputs/input-images/inspect")
    def inspect_input_image_selection(payload: InputImageInspection):
        """선택한 이미지의 실제 크기를 표시 방향에 맞춰 확인합니다."""

        try:
            return {"files": inspect_input_images(
                server.config.managed_output_directory, server.output_catalog, payload.output_ids, payload.input_job_id,
            )}
        except (ValueError, OSError) as exception:
            raise HTTPException(422, str(exception) if isinstance(exception, ValueError) else "입력 이미지를 확인할 수 없습니다.") from exception

    @app.post("/api/outputs/sync")
    def synchronize_outputs(request: Request):
        """수동 새로고침에서 현재 파일 목록만 대조하고 실제 크기·해상도는 수집하지 않습니다."""

        output_timing = getattr(request.state, "output_timing", None)
        with measure_output_step(output_timing, "catalog_sync", emit=True):
            result = server.output_catalog.synchronize(server.config.managed_output_directory, server.style_output_directory)
        server.video_previews.invalidate_missing()
        if server.config.video_preview_warmup_enabled:
            server.video_previews.request_scan(priority=2, cleanup=True)
        return result

    def video_preview_source(output_id: int):
        """미리보기 API에서 동일한 현재 원본 검증과 HTTP 오류를 사용합니다."""

        try:
            return server.video_previews.source(output_id)
        except FileNotFoundError as exception:
            server.video_previews.invalidate_missing()
            raise HTTPException(404, "원본 영상을 찾을 수 없습니다.") from exception
        except (ValueError, OSError) as exception:
            raise HTTPException(422, "영상 경로나 접근 권한을 확인해 주세요.") from exception

    @app.post("/api/outputs/{output_id}/video-preview")
    def request_video_preview(output_id: int, payload: VideoPreviewInput):
        """Cache·공유 Task를 반환하며 클릭 종료와 독립된 변환을 접수합니다."""

        video_preview_source(output_id)
        try:
            return server.video_previews.enqueue(output_id, retry=payload.retry)
        except VideoPreviewQueueFull as exception:
            raise HTTPException(429, "영상 변환 대기열이 가득 찼습니다. 잠시 후 다시 시도해 주세요.") from exception
        except VideoEncodingError as exception:
            raise HTTPException(503, str(exception)) from exception
        except (OSError, ValueError) as exception:
            raise HTTPException(422, "미리보기 저장소에 접근할 수 없습니다.") from exception

    @app.get("/api/outputs/{output_id}/video-preview")
    def video_preview_status(output_id: int):
        """진행 상태만 확인하고 실패 제한이나 재시도 대기를 초기화하지 않습니다."""

        return server.video_previews.describe(video_preview_source(output_id))

    @app.get("/api/outputs/{output_id}/video-preview/stream")
    def stream_video_preview(output_id: int, request: Request, version: str):
        """완료본에는 Range를, 진행 중 출력에는 독립적인 점진 Streaming을 제공합니다."""

        source = video_preview_source(output_id)
        if version != source.identifier:
            raise HTTPException(409, "원본 영상이 변경되었습니다. 미리보기를 다시 열어 주세요.")
        complete_path = server.video_previews.complete_file(source)
        if complete_path is not None:
            preview_stat = complete_path.stat()
            headers = {"Cache-Control": "private, max-age=0, must-revalidate",
                       "ETag": f'"{source.identifier}-{preview_stat.st_mtime_ns:x}-{preview_stat.st_size:x}"'}
            if request.headers.get("if-none-match") == headers["ETag"]:
                return Response(status_code=304, headers=headers)
            return FileResponse(complete_path, media_type="video/mp4", headers=headers)
        state = server.video_previews.describe(source)
        if state["state"] != "converting":
            raise HTTPException(409, "미리보기 변환이 아직 준비되지 않았습니다.")
        return StreamingResponse(server.video_previews.stream(source), media_type="video/mp4",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @app.get("/api/outputs/preview/{relative_path:path}")
    def output_preview(relative_path: str, request: Request):
        """현재 파일 버전의 압축된 WebP 썸네일을 LRU Cache에서 제공합니다."""

        output_timing = request.state.output_timing
        output_timing.record("worker_dispatch", output_timing.started_at, emit=True)
        try:
            with measure_output_step(output_timing, "preview_path_resolve", relative_path, emit=True):
                file_path = server.managed_path(relative_path)
        except (ValueError, FileNotFoundError) as exception:
            raise HTTPException(404, str(exception)) from exception
        if server.output_catalog.is_deleted(relative_path.replace("\\", "/")):
            raise HTTPException(404, "삭제된 결과물입니다.")
        if file_path.suffix.lower() in VIDEO_OUTPUT_EXTENSIONS:
            try:
                output_id = server.output_catalog.video_output_id(relative_path)
                source = server.video_previews.source(output_id)
                etag = f'"video-poster-{source.identifier}"'
                cache_headers = {"Cache-Control": "private, max-age=0, must-revalidate", "ETag": etag}
                if request.headers.get("if-none-match") == etag:
                    return Response(status_code=304, headers=cache_headers)
                thumbnail_bytes, _ = server.video_previews.thumbnail(output_id)
                return Response(thumbnail_bytes, media_type="image/webp", headers=cache_headers)
            except FileNotFoundError as exception:
                server.video_previews.invalidate_missing()
                raise HTTPException(404, "원본 영상을 찾을 수 없습니다.") from exception
            except VideoEncodingError as exception:
                raise HTTPException(422, str(exception)) from exception
            except (OSError, ValueError) as exception:
                LOGGER.warning("VIDEO_PREVIEW event=thumbnail_access_failed path=%s error=%r", relative_path, exception)
                raise HTTPException(422, "영상 Thumbnail을 만들 수 없습니다.") from exception
        with measure_output_step(output_timing, "preview_file_type_check", relative_path, emit=True):
            is_preview_image = file_path.is_file() and file_path.suffix.lower() in PREVIEW_IMAGE_EXTENSIONS
        if not is_preview_image:
            raise HTTPException(404, "미리보기를 지원하지 않는 결과물입니다.")
        try:
            with measure_output_step(output_timing, "preview_file_stat", relative_path, emit=True):
                file_stat = file_path.stat()
        except OSError as exception:
            raise HTTPException(404, "결과물을 찾을 수 없습니다.") from exception
        etag = f'W/"{file_stat.st_mtime_ns:x}-{file_stat.st_size:x}-{PREVIEW_SIZE:x}"'
        cache_headers = {"Cache-Control": "private, max-age=0, must-revalidate", "ETag": etag}
        if request.headers.get("if-none-match") == etag:
            LOGGER.info("OUTPUT_TIMING id=%s event=thumbnail_cache state=not_modified", output_timing.identifier)
            return Response(status_code=304, headers=cache_headers)
        try:
            with measure_output_step(output_timing, "thumbnail_cache_get", relative_path, emit=True):
                thumbnail_bytes = server.thumbnail_cache.get_or_create(
                    file_path, file_stat.st_mtime_ns, file_stat.st_size, output_timing=output_timing,
                )
        except ThumbnailTooLargeError as exception:
            raise HTTPException(413, str(exception)) from exception
        except FileNotFoundError as exception:
            raise HTTPException(404, "결과물을 찾을 수 없습니다.") from exception
        except (OSError, UnidentifiedImageError, Image.DecompressionBombError) as exception:
            LOGGER.warning("결과물 미리보기 생성 실패: path=%s error_type=%s", relative_path, type(exception).__name__)
            raise HTTPException(422, "결과물 미리보기를 만들 수 없습니다.") from exception
        with measure_output_step(output_timing, "preview_response", relative_path, emit=True):
            return Response(content=thumbnail_bytes, media_type="image/webp", headers=cache_headers)

    @app.get("/media/{relative_path:path}")
    def media(relative_path: str):
        """인증된 브라우저에 관리 폴더 안의 생성물을 제공합니다."""

        try:
            file_path = server.managed_path(relative_path)
        except (ValueError, FileNotFoundError) as exception:
            raise HTTPException(404, str(exception)) from exception
        if server.output_catalog.is_deleted(relative_path.replace("\\", "/")):
            raise HTTPException(404, "삭제된 결과물입니다.")
        if not file_path.is_file() or file_path.suffix.lower() not in MEDIA_EXTENSIONS:
            raise HTTPException(404, "지원하지 않는 결과물입니다.")
        return FileResponse(file_path)

    @app.delete("/api/outputs/{output_id}")
    def delete_output(output_id: int):
        """작업 이력은 유지하고 CHS의 공통 삭제 경로로 결과물을 제거합니다."""

        return JSONResponse(delete_recorded_output(server, output_id))

    @app.post("/api/outputs/move")
    def move_output(payload: MoveInput):
        """결과물 하나를 관리 폴더 안의 다른 폴더로 이동합니다."""

        return JSONResponse(move_managed_output(server, payload.source, payload.destination_folder))

    @app.post("/api/outputs/move-batch")
    def move_selected_outputs(payload: BulkMoveInput):
        """선택한 결과물들을 이동하고 성공·동일 폴더·실패 항목을 구분하여 반환합니다."""

        return JSONResponse(move_recorded_outputs(server, payload.output_ids, payload.destination_folder))

    return app


async def _monitor_cancellations(server: HomeServer) -> None:
    """취소된 작업의 접수 ID만 묶어 전송하고 실패 시 간격을 두고 재시도합니다."""

    registration = server.background_tasks.registrations["cancellation-monitor"]
    while True:
        registration.progress("sending_cancellations", timeout_seconds=300)
        try:
            if not server.administration_maintenance.restoring:
                with server.administration_maintenance.operation():
                    await _send_pending_cancellations(server)
        except Exception:
            LOGGER.exception("취소 요청 처리 중 오류가 발생했습니다.")
        registration.progress("waiting_for_cancellation", timeout_seconds=15)
        try:
            await asyncio.wait_for(server.cancellation_wakeup.wait(), timeout=1)
        except TimeoutError:
            pass
        server.cancellation_wakeup.clear()


async def _send_pending_cancellations(server: HomeServer) -> None:
    """복원 Gate 안에서 활성 취소 요청을 읽고 ComfyUI에 전달합니다."""

    active_requests = await complete_thread_call(server.database.list_active_requests)
    active_request_ids = {request["request_id"] for request in active_requests}
    server.cancellation_retry_after = {
        request_id: retry_after for request_id, retry_after in server.cancellation_retry_after.items()
        if request_id in active_request_ids
    }
    cancellation_requests = []
    for request in active_requests:
        if request["status"] != "cancelling" or not request["prompt_id"]:
            continue
        if time.monotonic() < server.cancellation_retry_after.get(request["request_id"], 0):
            continue
        cancellation_requests.append(request)
    for first_index in range(0, len(cancellation_requests), 100):
        server.background_tasks.registrations["cancellation-monitor"].progress("sending_cancellations", timeout_seconds=300)
        request_batch = cancellation_requests[first_index:first_index + 100]
        request_ids = [request["request_id"] for request in request_batch]
        cancellation_error = None
        try:
            await server.comfy.cancel_prompts([request["prompt_id"] for request in request_batch])
            LOGGER.info("ComfyUI 취소 전송: count=%s", len(request_batch))
        except Exception as exception:
            cancellation_error = "ComfyUI 취소 전송 실패. 자동 재시도 중입니다."
            LOGGER.warning("ComfyUI 취소 전송 실패: count=%s error_type=%s", len(request_batch), type(exception).__name__)
        for request_id in request_ids:
            server.cancellation_retry_after[request_id] = time.monotonic() + 5
        await complete_thread_call(server.database.record_cancellation_error, request_ids, cancellation_error)


async def _skip_cancelled_submission(server: HomeServer, request_id: str) -> bool:
    """네트워크 전송 직전 취소를 재확인하고 미접수 요청을 취소 완료로 만듭니다."""

    submission_state = await complete_thread_call(server.database.get_submission_state, request_id)
    if submission_state is None or submission_state["status"] != "submitting":
        if submission_state is None:
            LOGGER.info("삭제된 제출 요청 건너뜀: request_id=%s", request_id)
        if submission_state and submission_state["status"] == "cancelling" and not submission_state["prompt_id"]:
            await complete_thread_call(server.database.cancel_unsubmitted_request, request_id)
        return True
    return False


async def record_submission_failure(server: HomeServer, request_id: str, exception: Exception,
                                    submission_started: bool, prompt_id: str | None) -> None:
    """참조 유실을 요청별로 기록하고 삭제된 요청에 뒤늦게 접수된 Prompt는 개별 중단합니다."""

    submission_state = await complete_thread_call(server.database.get_submission_state, request_id)
    if prompt_id is not None and (submission_state is None or submission_state["prompt_id"] != prompt_id):
        try:
            await server.comfy.cancel_prompt(prompt_id)
            LOGGER.warning("저장되지 않은 접수 개별 취소: request_id=%s prompt_id=%s", request_id, prompt_id)
        except Exception:
            LOGGER.exception("저장되지 않은 접수 개별 취소 실패: request_id=%s prompt_id=%s", request_id, prompt_id)
    rejected_before_acceptance = isinstance(exception, ComfyHttpError) and 400 <= exception.status_code < 500
    acceptance_unknown = submission_started and not rejected_before_acceptance
    message = "ComfyUI 접수 여부가 미확인입니다. 자동 재시도하지 않습니다." if acceptance_unknown else str(exception)
    if prompt_id is not None:
        message = "ComfyUI 접수 후 상태 저장에 실패해 개별 취소를 시도했습니다. Prompt ID: " + prompt_id
    await complete_thread_call(server.database.record_submission_failure, request_id, message, acceptance_unknown=acceptance_unknown)


async def _submit_requests(server: HomeServer, batch: SubmissionBatch) -> None:
    """ComfyUI에 요청을 순서대로 접수하고 요청별 복구 위치를 보존합니다."""

    workflow_templates: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    available_loras: set[str] | None = None
    for request_index in range(batch.next_request_index, len(batch.requests)):
        request = batch.requests[request_index]
        request_id = request["request_id"]
        detail = request["detail"]
        attempt = SubmissionAttempt(request_id)
        batch.attempt = attempt
        request_finished = False
        server.submission_worker.progress("preparing_request", timeout_seconds=300)
        submission_started = False
        prompt_id = None
        try:
            if await _skip_cancelled_submission(server, request_id):
                request_finished = True
                continue
            style_prepared = None
            if detail.get("style_plan_identifier"):
                style_prepared = await complete_thread_call(server.style_generation.prepare_request, request)
            favorite_restore = detail.get("favorite_restore")
            if style_prepared:
                prompt_text = style_prepared["prompt"]
                negative_text = style_prepared["negative"]
                selected_path = negative_selected_path = []
                wildcard_seed = style_prepared["wildcard_seed"]
                tag_seed = style_prepared["tag_seed"]
            elif favorite_restore and favorite_restore["mode"] == "exact":
                prompt_text = detail["body"]["prompt"]
                negative_text = detail["body"].get("negative", "")
                saved_resolved = favorite_restore["resolved"]
                selected_path = saved_resolved.get("selected_path", [])
                negative_selected_path = saved_resolved.get("negative_selected_path", [])
                wildcard_seed = saved_resolved.get("wildcard_seed")
                tag_seed = saved_resolved.get("tag_seed")
            elif request["workflow"] == "anima":
                wildcard_seed = secrets.randbelow(2**31)
                tag_seed = wildcard_seed
                prompt_template, negative_template, selected_path, negative_selected_path = await complete_thread_call(
                    resolve_anima_prompts,
                    detail["body"], detail["selected_tags"], wildcard_seed,
                )
                server.submission_worker.progress("resolving_wildcards", timeout_seconds=300)
                prompt_text = await server.comfy.populate_wildcards(prompt_template, wildcard_seed)
                negative_text = await server.comfy.populate_wildcards(
                    negative_template, wildcard_seed,
                )
            else:
                wildcard_seed = None
                tag_seed = secrets.randbelow(2**31)
                prompt_text, selected_path = await complete_thread_call(
                    resolve_tag_text, minimax_prompt_template(detail["body"]), detail["selected_tags"], random.Random(tag_seed),
                )
                negative_selected_path = []
                negative_text = ""
            if not style_prepared and request["workflow"] not in workflow_templates:
                workflow_templates[request["workflow"]] = await complete_thread_call(
                    load_workflows, server.config.workflow_directory, request["workflow"],
                )
            if style_prepared:
                request_workflow = style_prepared["prepared_graph"]
                metadata_workflow = style_prepared["metadata_workflow"]
                request_settings = style_prepared["settings"]
            elif request["workflow"] == "anima":
                api_workflow, ui_workflow = workflow_templates[request["workflow"]]
                request_settings = dict(detail["settings"])
                request_settings["seed"] = detail["favorite_seed"] if "favorite_seed" in detail else secrets.randbelow(2**31)
                request_workflow, metadata_workflow = await complete_thread_call(
                    prepare_anima,
                    api_workflow, ui_workflow, prompt_text, negative_text,
                    request_settings, detail["loras"], request["output_stem"],
                )
            else:
                api_workflow, ui_workflow = workflow_templates[request["workflow"]]
                request_settings = minimax_execution_settings(detail["settings"])
                upload_id = detail["upload_id"]
                upload_path = await complete_thread_call(find_uploaded_image, server.upload_directory, upload_id)
                if detail.get("resolved", {}).get("source_image"):
                    upload_path = await complete_thread_call(
                        prepare_input_canvas, upload_path, request_settings["width"], request_settings["height"],
                    )
                uploaded_name = f"{request_id}_{upload_path.name}"
                server.submission_worker.progress("uploading_input", timeout_seconds=300)
                uploaded_reference = await server.comfy.upload_image(upload_path, uploaded_name)
                request_workflow, metadata_workflow = await complete_thread_call(
                    prepare_minimax,
                    api_workflow, ui_workflow, uploaded_reference, prompt_text,
                    request_settings, detail["loras"], request["output_stem"],
                )
            metadata = {
                "workflow": metadata_workflow,
                "home_server_request": {
                    "request_id": request_id, "job_id": request["job_id"],
                    "prompt": prompt_text, "negative": negative_text,
                    "selected_path": selected_path,
                    "negative_selected_path": negative_selected_path,
                    "wildcard_seed": wildcard_seed, "tag_seed": tag_seed, "settings": request_settings,
                    "loras": style_prepared["loras"] if style_prepared else detail["loras"],
                    "source_image": detail.get("resolved", {}).get("source_image"),
                },
            }
            if detail.get("prompt_section"):
                metadata["home_server_request"]["prompt_section"] = detail["prompt_section"]
            if style_prepared:
                metadata["home_server_request"]["style_context"] = style_prepared["style_context"]
            selected_loras = metadata["home_server_request"]["loras"]
            if selected_loras:
                server.submission_worker.progress("checking_loras", timeout_seconds=300)
                if available_loras is None:
                    available_loras = set(await server.comfy.list_loras())
                missing_loras = [lora["name"] for lora in selected_loras if lora["name"] not in available_loras]
                if missing_loras:
                    raise ValueError("제출 대기 중 LoRA 파일이 삭제됐거나 사용할 수 없습니다: " + ", ".join(missing_loras))
            if await _skip_cancelled_submission(server, request_id):
                request_finished = True
                continue
            attempt.resolved_result = {
                **detail.get("resolved", {}), **(style_prepared or {}), "prompt": prompt_text, "negative": negative_text,
                "selected_path": selected_path, "negative_selected_path": negative_selected_path,
                "wildcard_seed": wildcard_seed, "tag_seed": tag_seed, "settings": request_settings,
            }
            submission_started = attempt.submission_started = True
            server.submission_worker.progress("submitting_prompt", timeout_seconds=300)
            prompt_id = await server.comfy.submit(request_workflow, metadata)
            attempt.prompt_identifier = prompt_id
            server.submission_worker.progress("recording_acceptance")
            await complete_thread_call(server.database.set_request_accepted, request_id, prompt_id, attempt.resolved_result)
            server.cancellation_wakeup.set()
            LOGGER.info("요청 접수: request_id=%s prompt_id=%s", request_id, prompt_id)
            request_finished = True
        except Exception as exception:
            try:
                await record_submission_failure(server, request_id, exception, submission_started, prompt_id)
            except Exception:
                LOGGER.exception("제출 오류 상태 기록 실패: request_id=%s", request_id)
                raise
            LOGGER.error("요청 제출 실패: request_id=%s error_type=%s", request_id, type(exception).__name__)
            request_finished = True
        finally:
            if request_finished:
                batch.next_request_index = request_index + 1
                batch.attempt = None


async def _monitor_system_resources(server: HomeServer) -> None:
    """접속자 수·작업 상태에 관계없이 2초 간격으로 한 번씩 순차 수집합니다."""

    registration = server.background_tasks.registrations["resource-monitor"]
    while True:
        registration.progress("collecting_resources", timeout_seconds=15)
        collection_started = time.monotonic()
        await server.system_resources.refresh(server.comfy)
        elapsed_seconds = time.monotonic() - collection_started
        registration.progress("waiting_for_resource_poll", timeout_seconds=15)
        await asyncio.sleep(max(0, RESOURCE_POLL_INTERVAL_SECONDS - elapsed_seconds))


def comfy_execution_started_at(status_info: dict[str, Any]) -> str | None:
    """ComfyUI 실행 시작의 millisecond Timestamp를 timezone이 명시된 UTC 시각으로 변환합니다."""

    for message in status_info.get("messages", []):
        if not isinstance(message, (list, tuple)) or len(message) < 2 or message[0] != "execution_start":
            continue
        if not isinstance(message[1], dict):
            continue
        timestamp_milliseconds = message[1].get("timestamp")
        if isinstance(timestamp_milliseconds, bool) or not isinstance(timestamp_milliseconds, (int, float)):
            continue
        try:
            return datetime.fromtimestamp(timestamp_milliseconds / 1000, timezone.utc).isoformat(timespec="seconds")
        except (ValueError, OverflowError, OSError):
            continue
    return None


def comfy_execution_error(status_info: dict[str, Any]) -> str:
    """실제 실패 Node와 오류를 표시하고 모든 LoRA를 원인으로 단정하지 않습니다."""

    for message in status_info.get("messages", []):
        if isinstance(message, (list, tuple)) and len(message) >= 2 and message[0] == "execution_error" and isinstance(message[1], dict):
            failure = message[1]
            return f"{failure.get('node_type', 'Node')} {failure.get('node_id', '')}: {str(failure.get('exception_message', '실행 실패'))[:2000]}"
    return str(status_info.get("status_str", "실행 실패"))


async def _refresh_requests(server: HomeServer) -> None:
    """중복 감시를 막고 작은 상태 조회와 묶음 DB 갱신으로 진행 상태를 확인합니다."""

    if server.administration_maintenance.restoring:
        return
    with server.administration_maintenance.operation():
        await _refresh_requests_before_restore(server)


async def _refresh_requests_before_restore(server: HomeServer) -> None:
    """복원 Gate 안에서 ComfyUI 상태를 조회하고 DB에 반영합니다."""

    async with server.request_refresh_lock:
        registration = server.background_tasks.registrations["request-monitor"]
        registration.progress("reading_request_states", timeout_seconds=180)
        active_requests = await complete_thread_call(server.database.list_active_requests)
        accepted_requests = [request for request in active_requests if request["prompt_id"]]
        active_request_ids = {request["request_id"] for request in active_requests}
        server.missing_request_since = {
            request_id: missing_since for request_id, missing_since in server.missing_request_since.items()
            if request_id in active_request_ids
        }
        if not accepted_requests:
            return
        try:
            registration.progress("reading_comfy_queue", timeout_seconds=180)
            queue = await server.comfy.queue()
            server.record_comfy_connection(True)
        except Exception as exception:
            server.record_comfy_connection(False, type(exception).__name__)
            server.missing_request_since.clear()
            return
        running_ids = {str(item[1]) for item in queue.get("queue_running", [])}
        pending_ids = {str(item[1]) for item in queue.get("queue_pending", [])}
        updates = []
        history_requests = []
        for request in accepted_requests:
            if request["prompt_id"] in running_ids or request["prompt_id"] in pending_ids:
                server.missing_request_since.pop(request["request_id"], None)
                next_status = "running" if request["prompt_id"] in running_ids else "pending"
                started_at = current_timestamp() if next_status == "running" and not request["started_at"] else None
                if request["status"] not in {next_status, "cancelling"} or started_at:
                    updates.append({"request_id": request["request_id"], "status": next_status, "started_at": started_at})
            else:
                history_requests.append(request)
        history_semaphore = asyncio.Semaphore(4)

        async def read_history_state(request: dict[str, Any]) -> dict[str, Any] | None:
            """이력 읽기 동시 수를 제한하고 실패한 조회를 유실 판정에 사용하지 않습니다."""

            async with history_semaphore:
                try:
                    history = await server.comfy.history(request["prompt_id"])
                except Exception:
                    server.missing_request_since.pop(request["request_id"], None)
                    return None
                finally:
                    registration.progress("reading_comfy_history", timeout_seconds=180)
            record = history.get(request["prompt_id"])
            if not record:
                missing_since = server.missing_request_since.setdefault(request["request_id"], time.monotonic())
                grace_seconds = CANCEL_CONFIRMATION_SECONDS if request["status"] == "cancelling" else MISSING_REQUEST_GRACE_SECONDS
                if time.monotonic() - missing_since < grace_seconds:
                    return None
                next_status = "cancelled" if request["status"] == "cancelling" else "stopped"
                error_message = None if next_status == "cancelled" else "ComfyUI 대기열과 완료 이력에서 요청을 확인할 수 없어 추적을 중단했습니다."
                return {"request_id": request["request_id"], "status": next_status, "error_message": error_message}
            server.missing_request_since.pop(request["request_id"], None)
            status_info = record.get("status", {})
            started_at = comfy_execution_started_at(status_info)
            status_name = str(status_info.get("status_str", ""))
            if status_name == "success":
                output_paths = await complete_thread_call(_history_output_paths, server, record, request["workflow"])
                return {"request_id": request["request_id"], "status": "completed", "output_paths": output_paths,
                        "started_at": started_at}
            interruption_recorded = any(
                isinstance(message, (list, tuple)) and message and message[0] == "execution_interrupted"
                for message in status_info.get("messages", [])
            )
            if status_name in {"error", "interrupted"}:
                next_status = "cancelled" if status_name == "interrupted" or interruption_recorded else "failed"
                return {"request_id": request["request_id"], "status": next_status,
                        "started_at": started_at,
                        "error_message": None if next_status == "cancelled" else comfy_execution_error(status_info)}
            return None

        history_updates = await asyncio.gather(*(read_history_state(request) for request in history_requests))
        updates.extend(update for update in history_updates if update is not None)
        registration.progress("recording_request_states", timeout_seconds=180)
        applied_updates = await complete_thread_call(server.database.apply_request_states, updates)
        for update in applied_updates:
            LOGGER.info("요청 상태 갱신: request_id=%s status=%s", update["request_id"], update["status"])
            if update["status"] == "completed":
                try:
                    await complete_thread_call(server.video_previews.completed_request, update["request_id"])
                except Exception:
                    LOGGER.exception("영상 미리보기 접수 실패: request_id=%s", update["request_id"])
                    server.video_previews.request_scan()


async def _monitor_requests(server: HomeServer) -> None:
    """브라우저 접속 여부와 관계없이 활성 작업의 완료 상태를 확인합니다."""

    registration = server.background_tasks.registrations["request-monitor"]
    while True:
        registration.progress("refreshing_requests", timeout_seconds=180)
        try:
            await _refresh_requests(server)
        except Exception:
            LOGGER.exception("작업 상태 확인 중 오류가 발생했습니다.")
        registration.progress("waiting_for_request_poll", timeout_seconds=15)
        await asyncio.sleep(1)


def _history_output_paths(server: HomeServer, record: dict[str, Any], workflow: str) -> list[str]:
    """Saver의 실제 출력 경로를 history에서 읽고 관리 폴더 내부인지 검증합니다."""

    saver_identifier = "13" if workflow == "anima" else "2568"
    saver_outputs = record.get("outputs", {}).get(saver_identifier, {})
    output_paths = []
    managed_folder_name = server.config.managed_output_directory.name
    for output_kind in ("images", "gifs"):
        for output_asset in saver_outputs.get(output_kind, []):
            if output_asset.get("type") != "output":
                continue
            subfolder = str(output_asset.get("subfolder", "")).replace("\\", "/")
            if subfolder.startswith(STYLE_OUTPUT_PREFIX):
                relative_folder = subfolder
            elif subfolder.startswith(f"{managed_folder_name}/"):
                relative_folder = subfolder[len(managed_folder_name) + 1:]
            else:
                continue
            filename = str(output_asset.get("filename", ""))
            if not filename or "/" in filename or "\\" in filename:
                continue
            relative_path = f"{relative_folder}/{filename}"
            try:
                output_path = server.managed_path(relative_path)
            except ValueError:
                continue
            if output_path.suffix.lower() in MEDIA_EXTENSIONS and relative_path not in output_paths:
                output_paths.append(relative_path)
    return output_paths
