import ctypes
import errno
import json
import math
import os
import re
import resource
import socket
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile, is_zipfile

import pypdfium2 as pdfium
from PIL import Image
from pypdf import PdfReader

from dtf_mcp.preview import MAX_PREVIEW_SIDE, fit_preview, save_preview


class MeasurementError(Exception):
    pass


MAX_PAGES = 200
MAX_PREVIEW_PIXELS = 100_000_000
CDR_ENTRY_POINTS = {"content/riffData.cdr", "content/root.dat"}
CDR_PAGE_NS = {"cdr": "http://namespace.corel.com/cdr/metadata/1.0/fileinfo/"}
CDR_DIMENSIONS_MM = re.compile(r"(\d+(?:[.,]\d+)?)\s*[×x]\s*(\d+(?:[.,]\d+)?)\s*mm", re.IGNORECASE)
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


def convert_cdr(path: Path) -> Path:
    cdr = path.with_suffix(".cdr")
    path.rename(cdr)
    profile = (cdr.parent / "libreoffice").as_uri()
    pdf = cdr.with_suffix(".pdf")
    try:
        result = subprocess.run(
            [
                os.getenv("SOFFICE_PATH", "soffice"), f"-env:UserInstallation={profile}",
                "--headless", "--infilter=Corel Draw Document", "--convert-to", "pdf:draw_pdf_Export",
                "--outdir", str(cdr.parent), str(cdr),
            ],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
    except FileNotFoundError as error:
        raise MeasurementError("O conversor LibreOffice Draw não está disponível.") from error
    if result.returncode != 0 or not pdf.is_file() or pdf.stat().st_size == 0:
        raise MeasurementError("O LibreOffice não conseguiu abrir este CDR. Envie um PDF exportado em escala 1:1.")
    return pdf


def read_native_cdr_page(path: Path) -> dict | None:
    # A largura e a altura do XML são globais. Em CDR com várias páginas,
    # o LibreOffice continua necessário para medir cada página separadamente.
    if not is_zipfile(path):
        return None
    try:
        with ZipFile(path) as zipped:
            metadata = next((name for name in ("META-INF/metadata.xml", "metadata/metadata.xml")
                             if name in zipped.namelist()), None)
            if metadata is None or zipped.getinfo(metadata).file_size > 256 * 1024:
                return None
            root = ElementTree.fromstring(zipped.read(metadata))
        if root.findtext(".//cdr:NumPages", namespaces=CDR_PAGE_NS) != "1":
            return None
        label = root.findtext(".//cdr:PageDimensions", default="", namespaces=CDR_PAGE_NS)
        displayed_size = CDR_DIMENSIONS_MM.fullmatch(label.strip())
        if displayed_size is None:
            return None

        width = int(root.findtext(".//cdr:PageWidth", namespaces=CDR_PAGE_NS))
        height = int(root.findtext(".//cdr:PageHeight", namespaces=CDR_PAGE_NS))
        # Confere a escala dos campos inteiros com a dimensão em milímetros gravada no próprio CDR.
        for raw, label_mm in zip((width, height), displayed_size.groups()):
            if raw <= 0 or not math.isclose(raw / 10_000, float(label_mm.replace(",", ".")), abs_tol=0.5):
                return None
        return {"pagina": 1, "largura_m": width / 10_000_000, "altura_m": height / 10_000_000}
    except (BadZipFile, ElementTree.ParseError, OSError, RuntimeError, TypeError, ValueError, OverflowError):
        return None


def render_native_cdr_preview(path: Path, measurement: dict) -> Image.Image | None:
    with ZipFile(path) as zipped:
        for name in ("previews/page1.png", "metadata/thumbnails/page1.bmp"):
            if name not in zipped.namelist() or zipped.getinfo(name).file_size > 8 * 1024 * 1024:
                continue
            try:
                with Image.open(BytesIO(zipped.read(name)), formats=("PNG", "BMP")) as image:
                    aspect = measurement["largura_m"] / measurement["altura_m"]
                    if image.width * image.height <= 16_000_000 and math.isclose(image.width / image.height, aspect, rel_tol=0.02):
                        return fit_preview(image.convert("RGBA"), aspect)
            except (BadZipFile, OSError, RuntimeError, ValueError):
                continue
    return None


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
    native_page = read_native_cdr_page(path) if file_format == "CDR" else None
    reference = {"PNG": "canvas_png", "PDF": "pagina_visivel_pdf", "CDR": "pagina_importada_libreoffice"}[file_format]
    view_path = path
    if native_page:
        pages, reference = [native_page], "pagina_nativa_cdr"
    elif file_format == "PNG":
        pages = read_png(path)
    else:
        if file_format == "CDR":
            view_path = convert_cdr(path)
        pages = read_pdf(view_path)
    output = {"formato": file_format, "paginas": pages, "referencia": reference}
    if not include_preview:
        return output
    if page_number > len(pages):
        output["aviso_previa"] = f"Página {page_number} indisponível. O arquivo tem {len(pages)} página(s)."
        return output

    # Guarda as medidas antes de renderizar para sobreviver a timeout ou falha do renderizador.
    write_result(result_file, output)
    measurement = pages[page_number - 1]
    try:
        if native_page:
            image = render_native_cdr_preview(path, measurement)
            if image is None:
                view_path = convert_cdr(path)
                imported = read_pdf(view_path)
                if len(imported) != 1 or any(
                    not math.isclose(imported[0][axis], measurement[axis], abs_tol=0.0005) for axis in ("largura_m", "altura_m")
                ):
                    raise MeasurementError("A página importada diverge das medidas gravadas no CDR. Envie um PDF em escala 1:1 para visualizar.")
                image = render_pdf(view_path, 0)
        elif file_format == "PNG":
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
