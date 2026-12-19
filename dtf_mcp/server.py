import base64
import hmac
import json
import os
import signal
import subprocess
import sys
from logging import getLogger
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore
from typing import Annotated

from anyio import fail_after, to_thread
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from pydantic import Field
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from dtf_mcp.download import MAX_FILE_BYTES, DownloadError, download


TOKEN = os.environ.get("MCP_TOKEN", "")
ALLOWED_HOSTS = {host.strip().lower() for host in os.environ.get("ANEXO_HOSTS", "").split(",") if host.strip()}
if len(TOKEN) < 32 or not TOKEN.isascii() or not TOKEN.isalnum():
    raise RuntimeError("Defina MCP_TOKEN como um token alfanumérico de pelo menos 32 caracteres.")
PROCESSING_SLOTS = BoundedSemaphore(2)
WORKER_TIMEOUT = int(os.environ.get("WORKER_TIMEOUT", "90"))
LOGGER = getLogger("uvicorn.error")
mcp = FastMCP("DTF — Medição de arquivos", host="0.0.0.0", stateless_http=True, json_response=True)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def medir_arquivo(
    url: Annotated[str, Field(max_length=8192, description="URL HTTPS do anexo original no Chatwoot ou storage autorizado.")],
    incluir_previa: Annotated[bool, Field(description="Retorna uma imagem JPEG com as medidas marcadas.")] = True,
    pagina_previa: Annotated[int, Field(ge=1, description="Número da página que aparece na prévia, começando em 1.")] = 1,
) -> CallToolResult:
    """Mede o canvas PNG, as páginas PDF ou o desenho inteiro de cada página CDR (inclusive objetos fora da página) em metros. Retorna largura e altura por página e uma prévia opcional. PNG sem escala física devolve apenas dimensões em pixels."""
    return await to_thread.run_sync(process_file, url, incluir_previa, pagina_previa)


def process_file(url: str, include_preview: bool, page_number: int) -> CallToolResult:
    if not ALLOWED_HOSTS:
        return error_result("Defina ANEXO_HOSTS para medir por URL ou envie o arquivo diretamente.")
    if not PROCESSING_SLOTS.acquire(blocking=False):
        return error_result("O serviço está ocupado. Tente novamente em instantes.")
    try:
        with TemporaryDirectory(prefix="dtf-", ignore_cleanup_errors=True) as temp:
            directory = Path(temp)
            attachment = directory / "attachment"
            try:
                download(url, attachment, ALLOWED_HOSTS)
            except DownloadError as error:
                return error_result(str(error))

            return measure_attachment(attachment, include_preview, page_number)
    finally:
        PROCESSING_SLOTS.release()


def measure_attachment(attachment: Path, include_preview: bool, page_number: int) -> CallToolResult:
    worker_problem = run_worker(attachment, page_number, include_preview)
    result_file = attachment.parent / "result.json"
    if not result_file.is_file():
        return error_result(worker_problem or "O arquivo não pôde ser processado.")
    output = json.loads(result_file.read_text(encoding="utf-8"))
    if "erro" in output:
        return error_result(output["erro"])
    if worker_problem and include_preview:
        output["aviso_previa"] = f"As medidas foram lidas, mas a prévia não ficou pronta. {worker_problem}"

    content = [TextContent(type="text", text=json.dumps(output, ensure_ascii=False))]
    if "pagina_previa" in output:
        preview = base64.b64encode((attachment.parent / "preview.jpg").read_bytes()).decode("ascii")
        content.append(ImageContent(type="image", data=preview, mimeType="image/jpeg"))
    return CallToolResult(content=content, structuredContent=output)


async def measure_upload(request):
    if request.headers.get("content-type") != "application/octet-stream":
        return JSONResponse({"erro": "Envie o arquivo no corpo com Content-Type application/octet-stream."}, status_code=415)
    include_preview = request.query_params.get("incluir_previa", "true")
    try:
        page_number = int(request.query_params.get("pagina_previa", "1"))
        size = int(request.headers.get("content-length", "0"))
    except ValueError:
        return JSONResponse({"erro": "Página ou tamanho do envio inválido."}, status_code=400)
    if page_number < 1 or include_preview not in ("true", "false") or size < 0:
        return JSONResponse({"erro": "Parâmetros de envio inválidos."}, status_code=400)
    if size > MAX_FILE_BYTES:
        return JSONResponse({"erro": "O anexo ultrapassa o limite de 50 MiB."}, status_code=413)
    if not PROCESSING_SLOTS.acquire(blocking=False):
        return JSONResponse({"erro": "O serviço está ocupado. Tente novamente em instantes."}, status_code=503)

    try:
        with TemporaryDirectory(prefix="dtf-", ignore_cleanup_errors=True) as temp:
            attachment = Path(temp) / "attachment"
            received = 0
            try:
                with fail_after(30), attachment.open("wb") as output:
                    async for chunk in request.stream():
                        received += len(chunk)
                        if received > MAX_FILE_BYTES:
                            return JSONResponse({"erro": "O anexo ultrapassa o limite de 50 MiB."}, status_code=413)
                        output.write(chunk)
            except TimeoutError:
                return JSONResponse({"erro": "O envio do anexo ultrapassou 30 segundos."}, status_code=408)
            if received == 0:
                return JSONResponse({"erro": "O corpo da requisição precisa conter o arquivo original."}, status_code=400)
            result = await to_thread.run_sync(measure_attachment, attachment, include_preview == "true", page_number)
            return JSONResponse(result.model_dump(mode="json", by_alias=True, exclude_none=True),
                                status_code=422 if result.isError else 200)
    finally:
        PROCESSING_SLOTS.release()


def run_worker(attachment: Path, page: int, preview: bool) -> str | None:
    environment = {"PATH": os.defpath, "HOME": str(attachment.parent), "TMPDIR": str(attachment.parent), "LANG": "C.UTF-8"}
    for name in ("PATH", "SOFFICE_PATH"):
        if name in os.environ:
            environment[name] = os.environ[name]
    command = [sys.executable, "-m", "dtf_mcp.measure", str(attachment), str(page), str(int(preview))]
    with subprocess.Popen(
        command, env=environment, start_new_session=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ) as worker:
        try:
            status = worker.wait(timeout=WORKER_TIMEOUT)
            if status != 0:
                LOGGER.warning("Worker de medição encerrado com código %s.", status)
                return "O processamento do arquivo foi interrompido."
        except subprocess.TimeoutExpired:
            LOGGER.warning("Worker de medição excedeu o limite de %s segundos.", WORKER_TIMEOUT)
            try:
                os.killpg(worker.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            worker.wait()
            return f"O processamento ultrapassou {WORKER_TIMEOUT} segundos."
    return None


def error_result(message: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=message)], isError=True)


async def health(_request):
    return JSONResponse({"status": "ok"})


class ProtectMCP:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] in ("/mcp", "/measure"):
            headers = Headers(scope=scope)
            origin = headers.get("origin")
            if origin is not None and origin != f"https://{headers.get('host')}":
                await JSONResponse({"erro": "Origem não autorizada."}, status_code=403)(scope, receive, send)
                return
            authorization = headers.get("authorization", "")
            scheme, _, value = authorization.partition(" ")
            if scheme.lower() != "bearer" or not hmac.compare_digest(value.encode(), TOKEN.encode()):
                response = JSONResponse(
                    {"erro": "Token MCP ausente ou inválido."}, status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return
            if scope["path"] == "/mcp" and scope["method"] == "GET":
                await JSONResponse({"erro": "Use POST para chamadas MCP."}, status_code=405,
                                   headers={"Allow": "POST"})(scope, receive, send)
                return
        await self.app(scope, receive, send)


app = mcp.streamable_http_app()
app.add_route("/healthz", health, methods=["GET"])
app.add_route("/measure", measure_upload, methods=["POST"])
app.add_middleware(ProtectMCP)
