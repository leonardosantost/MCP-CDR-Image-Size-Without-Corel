# Macro executada pelo Python embutido no LibreOffice, não pelo Python do serviço.
# Ajusta cada página ao desenho inteiro (objetos fora da página incluídos) e exporta PDF.
import json
import os

import uno
from com.sun.star.awt import Point
from com.sun.star.beans import PropertyValue


def _prop(name, value):
    item = PropertyValue()
    item.Name, item.Value = name, value
    return item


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


def fit(*_args):
    info_path = os.environ["DTF_INFO"]
    desktop = XSCRIPTCONTEXT.getDesktop()  # noqa: F821 (injetado pelo LibreOffice)
    document = None
    try:
        document = desktop.loadComponentFromURL(
            uno.systemPathToFileUrl(os.environ["DTF_SRC"]), "_blank", 0, (_prop("Hidden", True),),
        )
        if document is None or not hasattr(document, "DrawPages"):
            raise RuntimeError("documento sem páginas de desenho")
        pages = [_fit_page(document.DrawPages.getByIndex(index)) for index in range(document.DrawPages.Count)]
        document.storeToURL(
            uno.systemPathToFileUrl(os.environ["DTF_PDF"]), (_prop("FilterName", "draw_pdf_Export"),),
        )
        result = {"paginas": pages}
    except Exception as error:  # O serviço só precisa saber que a conversão falhou.
        result = {"erro": f"{type(error).__name__}: {error}"}
    finally:
        if document is not None:
            document.close(True)
    with open(info_path, "w", encoding="utf-8") as output:
        json.dump(result, output)
    desktop.terminate()


g_exportedScripts = (fit,)
