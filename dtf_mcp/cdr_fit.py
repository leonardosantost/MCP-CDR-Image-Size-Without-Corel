# Macro executada pelo Python embutido no LibreOffice, não pelo Python do serviço.
# Mede o desenho inteiro de cada página (objetos fora da página incluídos), grava as
# medidas e só depois exporta o PDF da prévia, que é a etapa mais lenta.
import json
import os

import uno
from com.sun.star.awt import Point
from com.sun.star.beans import PropertyValue


def _prop(name, value):
    item = PropertyValue()
    item.Name, item.Value = name, value
    return item


def _write(path, data):
    pending = path + ".tmp"
    with open(pending, "w", encoding="utf-8") as output:
        json.dump(data, output)
    os.replace(pending, path)


def _fit_page(page):
    original = {"largura": page.Width, "altura": page.Height}
    shapes = [page.getByIndex(index) for index in range(page.Count)]
    rects = [shape.BoundRect for shape in shapes]
    rects = [rect for rect in rects if rect.Width > 0 or rect.Height > 0]
    if not rects:
        return {"pagina_documento": original, "desenho": None}

    left = min(rect.X for rect in rects)
    top = min(rect.Y for rect in rects)
    right = max(rect.X + rect.Width for rect in rects)
    bottom = max(rect.Y + rect.Height for rect in rects)
    for name in ("BorderLeft", "BorderRight", "BorderTop", "BorderBottom"):
        setattr(page, name, 0)
    page.Width, page.Height = max(1, right - left), max(1, bottom - top)
    for shape in shapes:
        position = shape.Position
        shape.Position = Point(position.X - left, position.Y - top)
    return {"pagina_documento": original, "desenho": {"largura": right - left, "altura": bottom - top}}


def _export_pdf(document, path):
    # A prévia tem no máximo 1280 px: imagens em 150 dpi bastam e aceleram a exportação.
    options = uno.Any("[]com.sun.star.beans.PropertyValue", (
        _prop("ReduceImageResolution", True), _prop("MaxImageResolution", 150),
        _prop("UseLosslessCompression", False), _prop("Quality", 80),
    ))
    uno.invoke(document, "storeToURL", (uno.systemPathToFileUrl(path), (
        _prop("FilterName", "draw_pdf_Export"), _prop("FilterData", options),
    )))


def fit(*_args):
    info_path, pdf_path = os.environ["DTF_INFO"], os.environ.get("DTF_PDF", "")
    desktop = XSCRIPTCONTEXT.getDesktop()  # noqa: F821 (injetado pelo LibreOffice)
    document, result = None, {}
    try:
        document = desktop.loadComponentFromURL(
            uno.systemPathToFileUrl(os.environ["DTF_SRC"]), "_blank", 0, (_prop("Hidden", True),),
        )
        if document is None or not hasattr(document, "DrawPages"):
            raise RuntimeError("documento sem páginas de desenho")
        result["paginas"] = [_fit_page(document.DrawPages.getByIndex(index)) for index in range(document.DrawPages.Count)]
        _write(info_path, result)
        if pdf_path:
            _export_pdf(document, pdf_path)
            result["pdf"] = True
    except Exception as error:  # O serviço só precisa saber em que etapa a conversão falhou.
        result["erro"] = f"{type(error).__name__}: {error}"
    finally:
        if document is not None:
            document.close(True)
    _write(info_path, result)
    desktop.terminate()


g_exportedScripts = (fit,)
