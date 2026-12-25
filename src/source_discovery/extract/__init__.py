"""Text from documents and archives: PDF, Office, OpenDocument, EPUB, RTF, zip, gzip, tar …

Documents are parsed in a separate, resource-limited process
(:func:`~source_discovery.extract.runner.extract_isolated`), where the scanned pages of
a PDF without a text layer are read with Tesseract (:mod:`source_discovery.extract.ocr`);
archives are read by byte ranges (:class:`~source_discovery.extract.remote.RemoteFile`),
so a large archive is listed and sampled without being downloaded.
"""

from source_discovery.extract.archives import (
    ZipMember,
    decompress_prefix,
    list_zip,
    read_zip_member,
    stream_kind,
    tar_members,
)
from source_discovery.extract.documents import Extracted, document_kind, extract_document, pdf_supported
from source_discovery.extract.ocr import OcrPlan, ocr_plan
from source_discovery.extract.remote import RangeNotSupported, RemoteError, RemoteFile
from source_discovery.extract.runner import extract_isolated

__all__ = [
    "Extracted",
    "OcrPlan",
    "RangeNotSupported",
    "RemoteError",
    "RemoteFile",
    "ZipMember",
    "decompress_prefix",
    "document_kind",
    "extract_document",
    "extract_isolated",
    "list_zip",
    "ocr_plan",
    "pdf_supported",
    "read_zip_member",
    "stream_kind",
    "tar_members",
]
