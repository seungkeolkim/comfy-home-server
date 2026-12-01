"""ComfyUI HTTP API와 통신합니다."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx

from .lora_compatibility import build_lora_catalog


class ComfyHttpError(RuntimeError):
    """확정적인 HTTP 거부와 접수 여부가 모호한 연결 오류를 구분합니다."""

    def __init__(self, status_code: int, message: str) -> None:
        """응답 상태와 기존 오류 메시지를 함께 보관합니다."""

        self.status_code = status_code
        super().__init__(message)


def encode_json_payload(payload: Any) -> bytes:
    """큰 Workflow JSON의 직렬화와 UTF-8 변환을 Worker에서 완료합니다."""

    return json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def queue_from_response(response: httpx.Response) -> dict[str, Any]:
    """ComfyUI JSON 해석과 대기·실행 ID 목록 구성을 Worker에서 수행합니다."""

    running_requests = []
    pending_requests = []
    for job in response.json()["jobs"]:
        if job["status"] == "in_progress":
            running_requests.append([0, job["id"]])
        elif job["status"] == "pending":
            pending_requests.append([0, job["id"]])
    return {"queue_running": running_requests, "queue_pending": pending_requests}


class ComfyClient:
    """ComfyUI의 queue, wildcard, model 목록을 호출합니다."""

    def __init__(self, endpoint: str) -> None:
        """ComfyUI 주소를 보관하고 HTTP client를 생성합니다."""

        self.endpoint = endpoint
        self.client = httpx.AsyncClient(base_url=endpoint, timeout=120)

    async def close(self) -> None:
        """HTTP 연결을 종료합니다."""

        await self.client.aclose()

    async def request_json(self, method: str, path: str, **kwargs: Any) -> Any:
        """HTTP 통신은 비동기로 수행하고 요청·응답 JSON 변환은 Worker로 옮깁니다."""

        if "json" in kwargs:
            kwargs["content"] = await asyncio.to_thread(encode_json_payload, kwargs.pop("json"))
            request_headers = httpx.Headers(kwargs.pop("headers", None))
            request_headers.setdefault("Content-Type", "application/json")
            kwargs["headers"] = request_headers
        response = await self.client.request(method, path, **kwargs)
        if response.is_error:
            raise ComfyHttpError(response.status_code, f"ComfyUI {path}: HTTP {response.status_code} {response.text[:1000]}")
        return await asyncio.to_thread(response.json)

    async def list_loras(self) -> list[str]:
        """ComfyUI가 인식하는 LoRA 이름을 조회합니다."""

        result = await self.request_json("GET", "/models/loras")
        return [str(name) for name in result]

    async def refresh_loras(self) -> None:
        """LoRA Manager의 파일 재검색이 끝날 때까지 기다립니다."""

        response = await self.client.get("/api/lm/loras/scan")
        # LoRA Manager가 없으면 뒤이은 기본 목록 조회에서 디렉터리 변경을 확인합니다.
        if response.status_code in {404, 405}:
            return
        response.raise_for_status()
        result = await asyncio.to_thread(response.json)
        if result.get("status") != "success":
            raise RuntimeError(f"ComfyUI LoRA 목록 재검색 실패: {result.get('message') or result}")

    async def lora_metadata(self, file_names: list[str]) -> dict[str, dict]:
        """LoRA Manager의 모든 페이지에서 요청한 상대 경로의 metadata만 읽습니다."""

        metadata_by_name = {}
        requested_names = {name.replace("\\", "/") for name in file_names}
        page_number = 1
        try:
            while requested_names - metadata_by_name.keys():
                response = await self.request_json("GET", "/api/lm/loras/list", params={"page": page_number, "page_size": 100})
                for item in response.get("items", []):
                    base_name = str(item.get("file_path", "")).replace("\\", "/").rsplit("/", 1)[-1]
                    folder_name = str(item.get("folder", "")).replace("\\", "/").strip("/")
                    relative_name = f"{folder_name}/{base_name}" if folder_name else base_name
                    if relative_name in requested_names:
                        metadata_by_name[relative_name] = item
                if page_number >= response.get("total_pages", 1):
                    break
                page_number += 1
        except ComfyHttpError as exception:
            if exception.status_code not in {404, 405}:
                raise
        return metadata_by_name

    async def lora_catalog(self) -> list[dict]:
        """설치 목록과 모델 metadata를 결합하며 미분류 파일은 적용 대상으로 허용하지 않습니다."""

        file_names = await self.list_loras()
        metadata_by_name = await self.lora_metadata(file_names)
        return build_lora_catalog(file_names, metadata_by_name)

    async def lora_identities(self, file_names: list[str]) -> dict[str, dict]:
        """LoRA Manager가 제공하는 파일 Hash·크기·수정 시각을 출처와 함께 읽습니다."""

        try:
            metadata_by_name = await self.lora_metadata(file_names)
        except (RuntimeError, httpx.HTTPError):
            return {}
        identities = {}
        for file_name, item in metadata_by_name.items():
            identities[file_name] = {
                "sha256": item.get("sha256"), "file_size": item.get("file_size"),
                "modified": item.get("modified"), "source": "lora-manager-metadata",
            }
        return identities

    async def populate_wildcards(self, text: str, seed: int) -> str:
        """설치된 Impact Pack으로 Prompt wildcard를 확장합니다."""

        if "{" not in text and "__" not in text:
            return text
        result = await self.request_json("POST", "/impact/wildcards", json={"text": text, "seed": seed})
        return str(result["text"])

    async def upload_image(self, image_path: Path, file_name: str) -> str:
        """MiniMax 입력 이미지를 ComfyUI input에 업로드합니다."""

        image_bytes = await asyncio.to_thread(image_path.read_bytes)
        response = await self.client.post(
            "/upload/image",
            files={"image": (file_name, image_bytes)},
            data={"type": "input", "subfolder": "from_home_server", "overwrite": "false"},
        )
        if response.is_error:
            raise RuntimeError(f"이미지 업로드 실패: HTTP {response.status_code} {response.text[:500]}")
        result = await asyncio.to_thread(response.json)
        name = str(result["name"])
        subfolder = str(result.get("subfolder", "")).strip("/\\")
        return f"{subfolder}/{name}" if subfolder else name

    async def submit(self, workflow: dict[str, Any], metadata: dict[str, Any]) -> str:
        """Workflow를 queue에 제출하고 접수된 prompt ID를 반환합니다."""

        result = await self.request_json(
            "POST", "/prompt",
            json={"prompt": workflow, "extra_data": {"extra_pnginfo": metadata}},
        )
        prompt_id = result.get("prompt_id")
        if not prompt_id:
            raise RuntimeError(f"ComfyUI가 prompt_id를 반환하지 않았습니다: {result}")
        return str(prompt_id)

    async def queue(self) -> dict[str, Any]:
        """Workflow 본문을 포함하지 않는 ComfyUI 상태 목록을 queue 형태로 반환합니다."""

        response = await self.client.get("/api/jobs", params={"status": "pending,in_progress"}, timeout=15)
        if response.status_code in {404, 405}:
            return await self.request_json("GET", "/queue")
        response.raise_for_status()
        return await asyncio.to_thread(queue_from_response, response)

    async def history(self, prompt_id: str) -> dict[str, Any]:
        """한 요청의 완료 기록을 조회합니다."""

        return await self.request_json("GET", f"/history/{prompt_id}", timeout=15)

    async def find_request_prompt(self, request_identifier: str) -> str | None:
        """응답 유실 시 Queue와 최근 History의 CHS Metadata에서 접수 ID를 찾습니다."""

        matching_identifiers: set[str] = set()
        queue = await self.request_json("GET", "/queue", timeout=15)
        prompt_records = list(queue.get("queue_running", [])) + list(queue.get("queue_pending", []))
        history = await self.request_json("GET", "/history", params={"max_items": 200}, timeout=15)
        prompt_records.extend(record.get("prompt", []) for record in history.values() if isinstance(record, dict))
        for prompt_record in prompt_records:
            if not isinstance(prompt_record, (list, tuple)) or len(prompt_record) < 4:
                continue
            extra_data = prompt_record[3]
            if not isinstance(extra_data, dict):
                continue
            metadata = extra_data.get("extra_pnginfo", {}).get("home_server_request", {})
            if metadata.get("request_id") == request_identifier:
                matching_identifiers.add(str(prompt_record[1]))
        if len(matching_identifiers) > 1:
            raise RuntimeError("같은 CHS 요청에 여러 ComfyUI 접수 ID가 있습니다: " + request_identifier)
        return next(iter(matching_identifiers), None)

    async def free_memory(self) -> None:
        """Model unload와 execution cache 해제를 요청하고 빈 성공 응답을 처리합니다."""

        response = await self.client.post(
            "/free", json={"unload_models": True, "free_memory": True}, timeout=15,
        )
        response.raise_for_status()

    async def system_resources(self) -> dict[str, Any]:
        """설치된 DaSiWa API에서 Docker가 아닌 ComfyUI host의 자원 상태를 읽습니다."""

        return await self.request_json("GET", "/dasiwa/system-monitor", timeout=2)

    async def cancel_prompt(self, prompt_id: str) -> bool:
        """ComfyUI에서 지정한 대기·실행 요청만 취소합니다."""

        result = await self.request_json("POST", f"/api/jobs/{prompt_id}/cancel", timeout=15)
        return bool(result.get("cancelled"))

    async def cancel_prompts(self, prompt_ids: list[str]) -> None:
        """선택한 대기 ID만 한 번에 제거한 뒤 실행으로 넘어간 ID만 원자적으로 취소합니다."""

        selected_ids = set(prompt_ids)
        queue = await self.queue()
        pending_ids = [str(item[1]) for item in queue.get("queue_pending", []) if str(item[1]) in selected_ids]
        if pending_ids:
            request_bytes = await asyncio.to_thread(encode_json_payload, {"delete": pending_ids})
            response = await self.client.post(
                "/queue", content=request_bytes, headers={"Content-Type": "application/json"}, timeout=15,
            )
            response.raise_for_status()
            # 대기열 조회 후 실행으로 넘어간 요청도 ID 기준으로 다시 확인합니다.
            queue = await self.queue()
        running_ids = [str(item[1]) for item in queue.get("queue_running", []) if str(item[1]) in selected_ids]
        for prompt_id in running_ids:
            await self.cancel_prompt(prompt_id)
