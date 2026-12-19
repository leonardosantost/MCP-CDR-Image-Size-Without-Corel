import base64
import hmac
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore
from typing import Annotated

from anyio import to_thread
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from pydantic import Field
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from dtf_mcp.download import DownloadError, download


TOKEN = os.environ.get("MCP_TOKEN", "")
ALLOWED_HOSTS = {host.strip().lower() for host in os.environ.get("ANEXO_HOSTS", "").split(",") if host.strip()}
if len(TOKEN) < 32 or not TOKEN.isascii() or not TOKEN.isalnum():
    raise RuntimeError("Defina MCP_TOKEN como um token alfanumérico de pelo menos 32 caracteres.")
if not ALLOWED_HOSTS:
    raise RuntimeError("Defina ANEXO_HOSTS com os domínios dos anexos separados por vírgula.")

PROCESSING_SLOTS = BoundedSemaphore(2)
mcp = FastMCP("DTF — Medição de arquivos", host="0.0.0.0", stateless_http=True, json_response=True)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def medir_arquivo(
    url: Annotated[str, Field(max_length=8192, description="URL HTTPS do anexo original no Chatwoot ou storage autorizado.")],
    incluir_previa: Annotated[bool, Field(description="Retorna uma imagem JPEG com as medidas marcadas.")] = True,
    pagina_previa: Annotated[int, Field(ge=1, description="Número da página que aparece na prévia, começando em 1.")] = 1,
) -> CallToolResult:
    """Mede o canvas PNG ou as páginas PDF/CDR em metros. Retorna largura e altura por página e uma prévia opcional. PNG sem escala física devolve apenas dimensões em pixels."""
    return await to_thread.run_sync(process_file, url, incluir_previa, pagina_previa)


def process_file(url: str, include_preview: bool, page_number: int) -> CallToolResult:
    if not PROCESSING_SLOTS.acquire(blocking=False):
        return error_result("O serviço está ocupado. Tente novamente em instantes.")
    try:
        with TemporaryDirectory(prefix="dtf-") as temp:
            directory = Path(temp)
            attachment = directory / "attachment"
            try:
                download(url, attachment, ALLOWED_HOSTS)
            except DownloadError as error:
                return error_result(str(error))

            worker_problem = run_worker(attachment, page_number, include_preview)
            result_file = directory / "result.json"
            if not result_file.is_file():
                return error_result(worker_problem or "O arquivo não pôde ser processado.")
            output = json.loads(result_file.read_text(encoding="utf-8"))
            if "erro" in output:
                return error_result(output["erro"])
            if worker_problem and include_preview:
                output["aviso_previa"] = worker_problem

            content = [TextContent(type="text", text=json.dumps(output, ensure_ascii=False))]
            if "pagina_previa" in output:
                preview = base64.b64encode((directory / "preview.jpg").read_bytes()).decode("ascii")
                content.append(ImageContent(type="image", data=preview, mimeType="image/jpeg"))
            return CallToolResult(content=content, structuredContent=output)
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
            if worker.wait(timeout=60) != 0:
                return "O processamento do arquivo foi interrompido."
        except subprocess.TimeoutExpired:
            try:
                os.killpg(worker.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            worker.wait()
            return "O processamento ultrapassou 60 segundos."
    return None


def error_result(message: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=message)], isError=True)


async def health(_request):
    return JSONResponse({"status": "ok"})


class ProtectMCP:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/mcp":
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
            if scope["method"] == "GET":
                await JSONResponse({"erro": "Use POST para chamadas MCP."}, status_code=405,
                                   headers={"Allow": "POST"})(scope, receive, send)
                return
        await self.app(scope, receive, send)


app = mcp.streamable_http_app()
app.add_route("/healthz", health, methods=["GET"])
app.add_middleware(ProtectMCP)
