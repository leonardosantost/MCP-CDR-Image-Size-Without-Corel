import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import NameObject, NumberObject, RectangleObject

from dtf_mcp.measure import MeasurementError, measure
from dtf_mcp.preview import dimension_label


class MeasurementTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.attachment = self.root / "attachment"
        self.result = self.root / "result.json"

    def test_png_with_physical_density_and_annotated_jpeg(self):
        image = Image.new("RGBA", (560, 1200), "#dcff4466")
        image.save(self.attachment, format="PNG", dpi=(25.4, 25.4))
        result = measure(self.attachment, self.result, 1, True)
        self.assertEqual(result["referencia"], "canvas_png")
        page = result["paginas"][0]
        self.assertAlmostEqual(page["largura_m"], 0.56)
        self.assertAlmostEqual(page["altura_m"], 1.2)
        self.assertEqual(dimension_label(page, "largura"), "0,56 m")
        self.assertEqual(result["pagina_previa"], 1)
        with Image.open(self.root / "preview.jpg") as preview:
            self.assertEqual(preview.format, "JPEG")
            self.assertGreater(preview.height, preview.width)
            preview.verify()

    def test_png_without_density_reports_only_pixels(self):
        Image.new("RGB", (480, 300)).save(self.attachment, format="PNG")
        result = measure(self.attachment, self.result, 1, False)
        page = result["paginas"][0]
        self.assertIsNone(page["largura_m"])
        self.assertIsNone(page["altura_m"])
        self.assertEqual(page["largura_px"], 480)
        self.assertEqual(dimension_label(page, "altura"), "300 px")
        self.assertFalse((self.root / "preview.jpg").exists())

    def test_transparent_palette_background_is_white_and_black_art_is_preserved(self):
        image = Image.new("P", (160, 160), 0)
        image.putpalette([0, 0, 0, 0, 0, 0])
        image.paste(1, (50, 50, 110, 110))
        image.save(self.attachment, format="PNG", transparency=0, dpi=(25.4, 25.4))

        result = measure(self.attachment, self.result, 1, True)
        self.assertEqual(result["pagina_previa"], 1)
        with Image.open(self.root / "preview.jpg") as preview:
            width, height = preview.size
            self.assertTrue(all(channel > 245 for channel in preview.getpixel((width // 4, height // 4))))
            self.assertTrue(all(channel < 10 for channel in preview.getpixel((width // 2, height // 2))))
            # A faixa no topo, acima da régua, precisa conter texto legível em miniatura.
            blue_channel = preview.getchannel("B")
            text_rows = sum(blue_channel.crop((0, y, width, y + 1)).getextrema()[0] < 170 for y in range(66))
            self.assertGreaterEqual(text_rows, 30)

    def test_pdf_measures_all_pages_and_previews_selected_rotated_cropbox(self):
        writer = PdfWriter()
        writer.add_blank_page(72, 72)
        page = writer.add_blank_page(432, 576)
        page.cropbox = RectangleObject((0, 0, 144, 288))
        page[NameObject("/UserUnit")] = NumberObject(2)
        page.rotate(90)
        writer.write(self.attachment)

        result = measure(self.attachment, self.result, 2, True)
        self.assertEqual(len(result["paginas"]), 2)
        self.assertAlmostEqual(result["paginas"][0]["altura_m"], 0.0254)
        self.assertAlmostEqual(result["paginas"][1]["largura_m"], 0.2032)
        self.assertAlmostEqual(result["paginas"][1]["altura_m"], 0.1016)
        self.assertEqual(result["pagina_previa"], 2)
        with Image.open(self.root / "preview.jpg") as preview:
            self.assertGreater(preview.width, preview.height)
            self.assertTrue(all(channel > 245 for channel in preview.getpixel((preview.width // 2, preview.height // 2))))

    def test_invalid_preview_page_keeps_measurements(self):
        Image.new("RGB", (10, 10)).save(self.attachment, format="PNG")
        result = measure(self.attachment, self.result, 2, True)
        self.assertEqual(len(result["paginas"]), 1)
        self.assertIn("aviso_previa", result)
        self.assertNotIn("pagina_previa", result)

    def write_cdr_stub(self):
        with ZipFile(self.attachment, "w") as zipped:
            zipped.writestr("content/root.dat", b"stub for CDR format detection")

    def fake_conversion(self, width_pt, height_pt, fitted, with_pdf=True):
        def convert(path, export_pdf, on_measured):
            from dtf_mcp.measure import cdr_pages
            pages = cdr_pages(fitted)
            on_measured(pages)
            if not (export_pdf and with_pdf):
                return pages, None
            pdf = path.with_suffix(".pdf")
            writer = PdfWriter()
            writer.add_blank_page(width_pt, height_pt)
            writer.write(pdf)
            return pages, pdf
        return convert

    def test_cdr_measurements_survive_missing_preview(self):
        self.write_cdr_stub()
        fitted = [{"pagina_documento": {"largura": 30000, "altura": 29700},
                   "desenho": {"largura": 30000, "altura": 284000}}]
        with patch("dtf_mcp.measure.convert_cdr", side_effect=self.fake_conversion(1, 1, fitted, with_pdf=False)):
            result = measure(self.attachment, self.result, 1, True)
        self.assertAlmostEqual(result["paginas"][0]["altura_m"], 2.84)
        self.assertIn("aviso_previa", result)
        self.assertNotIn("pagina_previa", result)

    def test_cdr_measures_whole_drawing_beyond_page(self):
        # Página A4-like de 300 x 297 mm com arte que desce até 2,84 m.
        self.write_cdr_stub()
        fitted = [{"pagina_documento": {"largura": 30000, "altura": 29700},
                   "desenho": {"largura": 30000, "altura": 284000}}]
        with patch("dtf_mcp.measure.convert_cdr", side_effect=self.fake_conversion(0.3 / 0.0254 * 72, 2.84 / 0.0254 * 72, fitted)):
            result = measure(self.attachment, self.result, 1, True)
        self.assertEqual(result["referencia"], "desenho_completo_cdr")
        page = result["paginas"][0]
        self.assertAlmostEqual(page["largura_m"], 0.3)
        self.assertAlmostEqual(page["altura_m"], 2.84)
        self.assertAlmostEqual(page["pagina_documento_altura_m"], 0.297)
        self.assertEqual(dimension_label(page, "altura"), "2,84 m")
        self.assertEqual(result["pagina_previa"], 1)

    def test_cdr_empty_page_keeps_document_page_with_warning(self):
        self.write_cdr_stub()
        fitted = [{"pagina_documento": {"largura": 21000, "altura": 29700}, "desenho": None}]
        with patch("dtf_mcp.measure.convert_cdr", side_effect=self.fake_conversion(595.28, 841.89, fitted)):
            result = measure(self.attachment, self.result, 1, False)
        self.assertIn("aviso", result["paginas"][0])

    def test_cdr_conversion_failure_is_reported(self):
        self.write_cdr_stub()
        with patch("dtf_mcp.measure.convert_cdr", side_effect=MeasurementError("conversão falhou")):
            with self.assertRaisesRegex(MeasurementError, "conversão falhou"):
                measure(self.attachment, self.result, 1, False)

    def test_unrecognized_format_is_rejected(self):
        self.attachment.write_text("<!doctype html><html>Login</html>")
        with self.assertRaises(MeasurementError):
            measure(self.attachment, self.result, 1, True)


if __name__ == "__main__":
    unittest.main()
