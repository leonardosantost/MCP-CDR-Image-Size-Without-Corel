import ctypes
import errno
import json
import math
import os
import re
import resource
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from zipfile import BadZipFile, ZipFile

import pypdfium2 as pdfium
from PIL import Image
from pypdf import PdfReader

from dtf_mcp.preview import MAX_PREVIEW_SIDE, fit_preview, save_preview


class MeasurementError(Exception):
    pass


MAX_PAGES = 200
MAX_PREVIEW_PIXELS = 100_000_000
CDR_ENTRY_POINTS = {"content/riffData.cdr", "content/root.dat"}
CDR_FIT_MACRO = Path(__file__).with_name("cdr_fit.py")
Image.MAX_IMAGE_PIXELS = None  # O limite de decodificação da prévia é aplicado após ler os metadados.


def identify_format(path: Path) -> str:
    with path.open("rb") as source:
        header = source.read(1024)
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if b"%PDF-" in header and not header.startswith(b"PK"):
        return "PDF"
    if (header.startswith((b"RIFF", b"RIFX")) and header[8:11].upper() == b"CDR") or header.startswith(b"WL"):
        return "CDR"
    if header.startswith(b"PK\x03\x04"):
        try:
            with ZipFile(path) as zipped:
                if CDR_ENTRY_POINTS.intersection(zipped.namelist()):
                    if sum(entry.file_size for entry in zipped.infolist()) > 256 * 1024 * 1024:
                        raise MeasurementError("O conteúdo descompactado do CDR ultrapassa 256 MiB.")
                    return "CDR"
        except BadZipFile as error:
            raise MeasurementError("O arquivo compactado está corrompido.") from error
    raise MeasurementError("Formato não reconhecido. Envie o arquivo original em PNG, PDF ou CDR.")


def convert_cdr(path: Path, export_pdf: bool, on_measured) -> tuple[list[dict], Path | None]:
    # O PDF comum do LibreOffice corta na página do Corel. A macro mede a caixa de
    # todos os objetos, grava as medidas e só então ajusta a página e exporta a prévia.
    cdr = path.with_suffix(".cdr")
    path.rename(cdr)
    profile = cdr.parent / "libreoffice"
    scripts = profile / "user" / "Scripts" / "python"
    scripts.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(CDR_FIT_MACRO, scripts / CDR_FIT_MACRO.name)
    pdf, info = cdr.with_suffix(".pdf"), cdr.parent / "cdr_fit.json"
    environment = {**os.environ, "DTF_SRC": str(cdr), "DTF_PDF": str(pdf) if export_pdf else "", "DTF_INFO": str(info)}
    try:
        converter = subprocess.Popen(
            [
                os.getenv("SOFFICE_PATH", "soffice"), f"-env:UserInstallation={profile.as_uri()}",
                "--headless", "--invisible", "--norestore",
                f"vnd.sun.star.script:{CDR_FIT_MACRO.name}$fit?language=Python&location=user",
            ],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=environment,
        )
    except FileNotFoundError as error:
        raise MeasurementError("O conversor LibreOffice Draw não está disponível.") from error

    pages = None
    while True:
        finished = converter.poll() is not None
        if pages is None and info.is_file():
            details = read_fit_info(info)
            if "paginas" in details:
                pages = cdr_pages(details["paginas"])
                on_measured(pages)
        if finished:
            break
        time.sleep(0.2)
    details = read_fit_info(info)
    if pages is None:
        if "paginas" in details:
            pages = cdr_pages(details["paginas"])
        else:
            raise MeasurementError("O LibreOffice não conseguiu abrir este CDR. Envie um PDF exportado em escala 1:1.")
    ready = export_pdf and details.get("pdf") and pdf.is_file() and pdf.stat().st_size > 0
    return pages, pdf if ready else None


def read_fit_info(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def cdr_pages(fitted: list[dict]) -> list[dict]:
    if not 1 <= len(fitted) <= MAX_PAGES:
        raise MeasurementError(f"O documento precisa ter entre 1 e {MAX_PAGES} páginas.")
    pages = []
    for index, detail in enumerate(fitted, start=1):
        # Unidades do LibreOffice: centésimos de milímetro.
        original = detail.get("pagina_documento") or {}
        drawing = detail.get("desenho") or original
        width, height = drawing.get("largura"), drawing.get("altura")
        if not width or not height or width <= 0 or height <= 0:
            raise MeasurementError(f"A página {index} tem dimensões inválidas.")
        page = {"pagina": index, "largura_m": width / 100_000, "altura_m": height / 100_000}
        if original.get("largura") and original.get("altura"):
            # Mantém a página do Corel como referência, porque a arte pode estar fora dela.
            page["pagina_documento_largura_m"] = original["largura"] / 100_000
            page["pagina_documento_altura_m"] = original["altura"] / 100_000
        if detail.get("desenho") is None:
            page["aviso"] = "Página sem objetos. A medida é a da página do documento."
        pages.append(page)
    return pages


def read_png(path: Path) -> list[dict]:
    try:
        with Image.open(path, formats=("PNG",)) as image:
            width, height = image.size
            dpi = image.info.get("dpi")
            width_m, height_m = (None, None)
            if dpi and dpi[0] > 0 and dpi[1] > 0:
                width_m, height_m = width * 0.0254 / dpi[0], height * 0.0254 / dpi[1]
            return [{
                "pagina": 1, "largura_m": width_m, "altura_m": height_m,
                "largura_px": width, "altura_px": height,
            }]
    except (OSError, SyntaxError, ValueError) as error:
        raise MeasurementError("Não foi possível ler o PNG.") from error


def read_pdf(path: Path) -> list[dict]:
    try:
        with path.open("rb") as source:
            pdf = PdfReader(source)
            if pdf.is_encrypted:
                raise MeasurementError("Envie uma cópia do PDF sem senha ou criptografia.")
            if not 1 <= len(pdf.pages) <= MAX_PAGES:
                raise MeasurementError(f"O documento precisa ter entre 1 e {MAX_PAGES} páginas.")
            return [pdf_page_size(page, index) for index, page in enumerate(pdf.pages, start=1)]
    except MeasurementError:
        raise
    except Exception as error:
        raise MeasurementError("Não foi possível ler as dimensões das páginas do PDF.") from error


def pdf_page_size(page, index: int) -> dict:
    media, crop = page.mediabox, page.cropbox
    width = min(crop.right, media.right) - max(crop.left, media.left)
    height = min(crop.top, media.top) - max(crop.bottom, media.bottom)
    # O PDF guarda os retângulos antes da rotação aplicada na visualização.
    if page.rotation % 180 == 90:
        width, height = height, width
    elif page.rotation % 90:
        raise MeasurementError(f"A página {index} tem rotação inválida.")
    factor = float(page.user_unit) * 0.0254 / 72
    width_m, height_m = float(width) * factor, float(height) * factor
    if any(not math.isfinite(value) or value <= 0 for value in (factor, width_m, height_m)):
        raise MeasurementError(f"A página {index} tem dimensões inválidas.")
    return {"pagina": index, "largura_m": float(f"{width_m:.12g}"), "altura_m": float(f"{height_m:.12g}")}


def render_png(path: Path, measurement: dict) -> Image.Image:
    with Image.open(path, formats=("PNG",)) as image:
        if image.width * image.height > MAX_PREVIEW_PIXELS:
            raise MeasurementError("O PNG ultrapassa 100 megapixels para renderização da prévia.")
        width = measurement["largura_m"] or image.width
        height = measurement["altura_m"] or image.height
        if "transparency" in image.info:
            image = image.convert("RGBA")
        image.thumbnail((MAX_PREVIEW_SIDE, MAX_PREVIEW_SIDE), Image.Resampling.LANCZOS)
        return fit_preview(image.convert("RGBA"), width / height)


def render_pdf(path: Path, page_index: int) -> Image.Image:
    with pdfium.PdfDocument(path) as document:
        page = document[page_index]
        scale = MAX_PREVIEW_SIDE / max(page.get_size())
        bitmap = page.render(
            scale=scale, fill_color=(255, 255, 255, 255),
            force_bitmap_format=pdfium.raw.FPDFBitmap_BGRA,
        )
        return bitmap.to_pil().copy()


def measure(path: Path, result_file: Path, page_number: int, include_preview: bool) -> dict:
    file_format = identify_format(path)
    reference = {"PNG": "canvas_png", "PDF": "pagina_visivel_pdf", "CDR": "desenho_completo_cdr"}[file_format]
    view_path = path
    if file_format == "PNG":
        pages = read_png(path)
    elif file_format == "CDR":
        # Guarda as medidas assim que saem, antes da exportação lenta da prévia.
        def save_measurements(measured):
            write_result(result_file, {"formato": file_format, "paginas": measured, "referencia": reference})
        pages, view_path = convert_cdr(path, include_preview and page_number >= 1, save_measurements)
    else:
        pages = read_pdf(view_path)
    output = {"formato": file_format, "paginas": pages, "referencia": reference}
    if not include_preview:
        return output
    if page_number > len(pages):
        output["aviso_previa"] = f"Página {page_number} indisponível. O arquivo tem {len(pages)} página(s)."
        return output
    if view_path is None:
        output["aviso_previa"] = "As dimensões foram lidas, mas a prévia não pôde ser gerada."
        return output

    # Guarda as medidas antes de renderizar para sobreviver a timeout ou falha do renderizador.
    write_result(result_file, output)
    measurement = pages[page_number - 1]
    try:
        if file_format == "PNG":
            image = render_png(path, measurement)
        else:
            image = render_pdf(view_path, page_number - 1)
        save_preview(image, measurement, path.parent / "preview.jpg")
    except MeasurementError as error:
        output["aviso_previa"] = str(error)
    except Exception:
        output["aviso_previa"] = "As dimensões foram lidas, mas a prévia não pôde ser gerada."
    else:
        output["pagina_previa"] = page_number
    return output


def write_result(path: Path, output: dict) -> None:
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(output, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    pending.replace(path)


def disable_worker_network() -> None:
    # LibreOffice e os renderizadores processam conteúdo recebido de clientes.
    # No Linux, a restrição também vale para os subprocessos do conversor.
    if sys.platform != "linux":
        return

    class ArgumentComparison(ctypes.Structure):
        _fields_ = [
            ("arg", ctypes.c_uint), ("op", ctypes.c_int),
            ("datum_a", ctypes.c_uint64), ("datum_b", ctypes.c_uint64),
        ]

    seccomp = ctypes.CDLL("libseccomp.so.2")
    seccomp.seccomp_init.argtypes = [ctypes.c_uint32]
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_release.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    seccomp.seccomp_rule_add_array.argtypes = [
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint, ctypes.POINTER(ArgumentComparison),
    ]
    seccomp.seccomp_load.argtypes = [ctypes.c_void_p]
    context = seccomp.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not context:
        raise RuntimeError("Falha ao inicializar a restrição de rede.")
    try:
        deny = 0x00050000 | errno.EPERM  # SCMP_ACT_ERRNO
        socket_call = seccomp.seccomp_syscall_resolve_name(b"socket")
        for family in (socket.AF_INET, socket.AF_INET6):
            comparison = ArgumentComparison(0, 4, family, 0)  # SCMP_CMP_EQ
            if seccomp.seccomp_rule_add_array(context, deny, socket_call, 1, ctypes.byref(comparison)) != 0:
                raise RuntimeError("Falha ao bloquear sockets IP.")
        if seccomp.seccomp_load(context) != 0:
            raise RuntimeError("Falha ao ativar a restrição de rede.")
    finally:
        seccomp.seccomp_release(context)


def main() -> None:
    attachment = Path(sys.argv[1])
    result_file = attachment.parent / "result.json"
    try:
        disable_worker_network()
        byte_limit = 128 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_FSIZE, (byte_limit, byte_limit))
        output = measure(attachment, result_file, int(sys.argv[2]), sys.argv[3] == "1")
    except MeasurementError as error:
        output = {"erro": str(error)}
    write_result(result_file, output)


if __name__ == "__main__":
    main()
