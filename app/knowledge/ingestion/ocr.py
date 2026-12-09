"""Shared OCR helpers delegating to the existing PyMuPDF + Tesseract OCR pipeline."""
from app.modules.knowledge.ingestion.parsers import _is_ocr_enabled, _ocr_pdf_page

__all__ = ["_is_ocr_enabled", "_ocr_pdf_page"]
