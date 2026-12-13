import unittest
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from fastapi import UploadFile
from starlette.datastructures import Headers

from app.api.v1.media import BUCKET, upload_media


class MediaUploadTests(unittest.IsolatedAsyncioTestCase):
    async def test_upload_uses_synchronous_storage_helper(self):
        file = UploadFile(filename="smoke.pdf", file=BytesIO(b"%PDF-smoke"),
                          headers=Headers({"content-type": "application/pdf"}))
        workspace_id = uuid4()
        with (
            patch("app.api.v1.media.upload_file") as upload,
            patch("app.api.v1.media.generate_presigned_url", return_value="https://storage.test/object") as presign,
        ):
            result = await upload_media(file, workspace_id, object())
        prefix, folder, _, filename = result["key"].split("/")
        self.assertEqual((prefix, folder, filename), (str(workspace_id), "uploads", "smoke.pdf"))
        upload.assert_called_once_with(BUCKET, result["key"], b"%PDF-smoke", "application/pdf")
        presign.assert_called_once_with(BUCKET, result["key"])
        self.assertEqual(result["url"], "https://storage.test/object")
