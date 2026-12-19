import io
import re
from urllib.parse import unquote, urlparse

import cloudinary.uploader


def upload_image(file):
    result = cloudinary.uploader.upload(
        file,
        folder="my-project"
    )

    return {
        "url": result["secure_url"],
        "public_id": result["public_id"]
    }


def upload_pdf(file_bytes: bytes, filename: str):
    file_obj = io.BytesIO(file_bytes)

    if not filename.lower().endswith(".pdf"):
        filename = f"{filename}.pdf"

    result = cloudinary.uploader.upload(
        file_obj,
        folder="vetscanner-reports",
        resource_type="raw",
        public_id=filename,
        overwrite=True,
    )

    return {
        "url": result["secure_url"],
        "public_id": result["public_id"]
    }


def delete_image(public_id: str):
    return cloudinary.uploader.destroy(public_id)


def pdf_public_id(url: str) -> str:
    # .../raw/upload/v123/vetscanner-reports/report.pdf -> vetscanner-reports/report.pdf
    # Raw files keep their extension, and Thai names are encoded in the url
    path = urlparse(url).path.split("/upload/", 1)[1]
    return unquote(re.sub(r"^v\d+/", "", path))


def delete_pdf(url: str):
    result = cloudinary.uploader.destroy(pdf_public_id(url), resource_type="raw", invalidate=True)

    # "not found" means it's already gone, so a retry can continue
    if result.get("result") not in ("ok", "not found"):
        raise RuntimeError(f"Cloudinary could not delete the report: {result}")

    return result